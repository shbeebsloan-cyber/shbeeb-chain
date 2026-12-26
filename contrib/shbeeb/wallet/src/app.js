// Shbeeb Wallet: the web page (coin site /coin/wallet/) and the desktop app run this same file (bundled to web/wallet.js).
// Keys come from one 12-word phrase, encrypted with the user's password and kept only on this device (localStorage).
import QRCode from 'qrcode';
import { hex } from '@scure/base';
import { accounts, newPhrase, validPhrase, normalize, encryptPhrase, encryptSecret, decryptPhrase, parseNodeKey, parseNodeKeys, nodeKeys, SHBC_NETS, BTC_NETS, LTC_NETS } from './keys.js';
import { UtxoWallet, validAddress } from './utxo.js';
import { ShbeebApi, EsploraApi } from './backends.js';
import { EvmWallet, TokenWallet, evmAdapter, tokenAdapter, rpcUrls } from './evm.js';
import { TronApi, TronWallet, TronTokenWallet, tronAdapter } from './tron.js';
import { LegacyWallet, BitcoreApi, validLegacy, legacyAddress } from './legacy.js';
import { coinIcon } from './icons.js';
import { market as marketOf, COINS as COIN_INFO } from './coins.js';
import { SolWallet, validSolAddress } from './sol.js';
import { tronToHex20, p2wpkhAddress } from './keys.js';
import { estimateShbcUsd, escrowTrades, escrowOffers } from './price.js';
import { SwapEngine, utxoAdapter } from './swap.js';
import { roles, SYMBOL, UNITS, toUnits } from './swapmsg.js';
import { isAddress, Contract, BrowserProvider } from 'ethers';
import { ABI as WSHBC_ABI } from './wshbcContract.js';

// ------------------------------------------------------------------ settings & storage
const DESKTOP = !!globalThis.shbeebDesktop;
const COIN_SITE = 'https://shbeebcoin.com';
const sitePath = location.pathname.match(/^(.*)\/wallet\//)?.[1];          // served by a seed site at <site>/wallet/
const onCoinSite = location.protocol.startsWith('http') && sitePath != null;
const DEFAULTS = {
  network: 'main',
  shbcApi: onCoinSite ? location.origin + sitePath : COIN_SITE,
  btcApi: 'https://mempool.space/api',
  ethRpc: 'https://ethereum-rpc.publicnode.com https://1rpc.io/eth https://eth.drpc.org',
  bnbRpc: 'https://bsc-rpc.publicnode.com https://1rpc.io/bnb https://bsc-dataseed.bnbchain.org',
  ltcApi: 'https://litecoinspace.org/api',
  polRpc: 'https://polygon-bor-rpc.publicnode.com https://1rpc.io/matic https://polygon.drpc.org',
  priceApi: 'https://api.coingecko.com/api/v3',
  tronApi: 'https://api.trongrid.io',
  solRpc: 'https://solana-rpc.publicnode.com https://solana.publicnode.com',
  bitcoreApi: 'https://api.bitcore.io/api',
  baseRpc: 'https://base-rpc.publicnode.com https://mainnet.base.org https://base.drpc.org',
  bridgeApi: '',                // wSHBC bridge; blank = <Shbeeb Coin server>/api/b
  // ShbeebSwap addresses (native coins), and ShbeebTokenSwap addresses for USDC (usdc = on Ethereum, usdcpol = on Polygon)
  contracts: { eth: '', bnb: '', tron: '', pol: '0x3DA1435A9608c9b54E1119c518f6E34aed70b17F', usdc: '', usdcpol: '',
    wshbc: '0x2d2b3Abb2B4B4Aa88CfE76b138aA002a29A98B4a' },   // wSHBC token on Base (WRAPPED.md)
};
const store = {
  get: k => { try { return JSON.parse(localStorage.getItem('shbx.' + k)); } catch { return null; } },
  set: (k, v) => localStorage.setItem('shbx.' + k, JSON.stringify(v)),
  del: k => localStorage.removeItem('shbx.' + k),
};
const settings = () => {
  const s = { ...DEFAULTS, ...(store.get('settings') || {}) };
  // Saved before backup RPCs existed: a saved single old default means "the default", which now has backups.
  const OLD_RPC = { ethRpc: 'https://ethereum-rpc.publicnode.com', bnbRpc: 'https://bsc-rpc.publicnode.com',
    polRpc: 'https://polygon-bor-rpc.publicnode.com', solRpc: 'https://solana-rpc.publicnode.com' };
  for (const [k, v] of Object.entries(OLD_RPC)) if (s[k] === v) s[k] = DEFAULTS[k];
  s.contracts = { ...DEFAULTS.contracts, ...Object.fromEntries(Object.entries(s.contracts || {}).filter(([, v]) => v)) };   // a blank saved value keeps the default
  for (const [k, v] of new URLSearchParams(location.search)) if (k in DEFAULTS && k !== 'contracts') s[k] = v;   // dev overrides
  // the wSHBC contract can come from the address bar only on regtest: on main a link could point people at a fake token
  if (s.network === 'regtest' && new URLSearchParams(location.search).get('wshbc')) s.contracts.wshbc = new URLSearchParams(location.search).get('wshbc');
  return s;
};

const COINS = ['shbc', 'wshbc', 'btc', 'ltc', 'doge', 'bch', 'eth', 'usdc', 'usdt', 'base', 'pol', 'usdcpol', 'bnb', 'sol', 'tron', 'usdttrx'];
const NAMES = { shbc: 'Shbeeb Coin', btc: 'Bitcoin', ltc: 'Litecoin', doge: 'Dogecoin', bch: 'Bitcoin Cash', eth: 'Ethereum', usdc: 'USD Coin on Ethereum',
  usdt: 'Tether on Ethereum', pol: 'Polygon', usdcpol: 'USD Coin on Polygon', bnb: 'BNB Smart Chain', tron: 'TRON', usdttrx: 'Tether on TRON', sol: 'Solana',
  wshbc: 'Wrapped SHBC on Base', base: 'Ethereum on Base' };
const DECIMALS = { shbc: 8, btc: 8, ltc: 8, doge: 8, bch: 8, eth: 18, usdc: 6, usdt: 6, pol: 18, usdcpol: 6, bnb: 18, tron: 6, usdttrx: 6, sol: 9, wshbc: 8, base: 18 };   // base unit of each balance
// Token contracts. Sends need a little of the chain's own coin (ETH / POL / TRX) for the network fee.
const USDC = { usdc: '0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48', usdcpol: '0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359', usdt: '0xdAC17F958D2ee523a2206206994597C13D831ec7' };
const USDT_TRON = 'TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t';
const GAS_COIN = { usdc: 'eth', usdt: 'eth', usdcpol: 'pol', usdttrx: 'tron', wshbc: 'base' };
const LABEL = c => c === 'base' ? 'ETH (Base)' : (SYMBOL[c] === 'USDC' || SYMBOL[c] === 'USDT') ? `${SYMBOL[c]} (${{ usdc: 'ETH', usdt: 'ETH', usdcpol: 'Polygon', usdttrx: 'TRON' }[c]})` : SYMBOL[c];
const EVM_NATIVE = ['eth', 'bnb', 'pol', 'base'];                                          // amounts sent as ether strings
// CoinGecko ids for the USD prices shown next to balances and on the exchange (SHBC's comes from its own trades).
const PRICE_IDS = { btc: 'bitcoin', ltc: 'litecoin', doge: 'dogecoin', bch: 'bitcoin-cash', eth: 'ethereum', usdc: 'usd-coin', usdcpol: 'usd-coin',
  usdt: 'tether', usdttrx: 'tether', pol: 'polygon-ecosystem-token', bnb: 'binancecoin', tron: 'tron', sol: 'solana', base: 'ethereum' };
const usd = v => v == null || !isFinite(v) ? '' : '$' + (v >= 1 || v === 0 ? v.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
  : v.toLocaleString('en-US', { maximumSignificantDigits: 4 }));
const fmtBase = (coin, n, max = 8) => {
  const d = DECIMALS[coin], v = BigInt(n ?? 0), neg = v < 0n, a = neg ? -v : v;
  const s = a.toString().padStart(d + 1, '0');
  let frac = s.slice(-d).slice(0, max).replace(/0+$/, '');
  const whole = BigInt(s.slice(0, -d)).toLocaleString('en-US');
  return (neg ? '-' : '') + whole + (frac ? '.' + frac : '');
};
const fmtUnits = (coin, n) => (Number(n) / UNITS[coin]).toLocaleString('en-US', { maximumFractionDigits: 9 });
const toBase = (coin, str) => {          // decimal string -> base units, exactly
  const m = String(str).trim().match(/^(\d*)(?:\.(\d*))?$/);
  if (!m || (!m[1] && !m[2])) throw new Error('Enter an amount');
  const d = DECIMALS[coin], frac = (m[2] || '');
  if (frac.length > d) throw new Error(`${SYMBOL[coin]} has at most ${d} decimal places`);
  return BigInt((m[1] || '0') + frac.padEnd(d, '0'));
};

// ------------------------------------------------------------------ tiny DOM helper
function h(tag, props = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k === 'class') el.className = v;
    else if (k === 'html') el.innerHTML = v;
    else if (v !== false && v != null) el.setAttribute(k, v === true ? '' : v);
  }
  for (const c of kids.flat()) if (c != null && c !== false) el.append(c.nodeType ? c : String(c));
  return el;
}
const $ = s => document.querySelector(s);
function toast(msg, bad = false) {
  const t = h('div', { class: 'toast' + (bad ? ' bad' : '') }, msg);
  $('#toasts').append(t);
  setTimeout(() => t.remove(), 5000);
}
const copy = async (text, what = 'Copied') => { await navigator.clipboard.writeText(text); toast(what); };
const busy = async (el, fn, waiting = 'Working…') => {
  const btn = el.closest?.('button') || el, label = [...btn.childNodes];      // a click can land on the icon inside
  btn.disabled = true; btn.textContent = waiting;
  try { return await fn(); } catch (e) { toast(e.message || String(e), true); } finally { btn.disabled = false; btn.replaceChildren(...label); }
};

// ------------------------------------------------------------------ session
const S = { acc: null, wallets: null, engine: null, view: 'wallet', balances: {}, errors: {}, offers: [], pair: 'btc', timers: [], logs: [], prices: {} };

// What the vault holds: the recovery phrase, or JSON { phrase, shbcKey, shbcExtra } once a node wallet's SHBC keys are
// imported (shbcKey: the chain whose /0/0 is the user's address; shbcExtra: the wallet's other wpkh chains).
const unpack = text => text.trim().startsWith('{') ? JSON.parse(text) : { phrase: text, shbcKey: null, shbcExtra: [] };
const NODE_KEYS = 200;                 // addresses per branch scanned for an imported node wallet (receive and change)

function connect(secret) {
  const { phrase, shbcKey, shbcExtra = [] } = unpack(secret);
  const cfg = settings();
  const net = cfg.network;
  const acc = accounts(phrase, net === 'main' ? 'main' : net);
  const shbcApi = new ShbeebApi(cfg.shbcApi);
  // On regtest (development) a second Shbeeb regtest chain stands in for Bitcoin, served by the same wallet API.
  const btcBackend = net === 'regtest' ? new ShbeebApi(cfg.btcApi) : new EsploraApi(cfg.btcApi, BTC_NETS[net] || BTC_NETS.main);
  const w = {
    shbc: shbcWallet(shbcKey, shbcExtra, SHBC_NETS[net] || SHBC_NETS.main, shbcApi, acc.shbc),
    btc: net === 'regtest'
      ? new UtxoWallet('btc', SHBC_NETS.regtest, btcBackend, { ...acc.btc, address: p2wpkhAddress(acc.btc.pub, SHBC_NETS.regtest) })
      : new UtxoWallet('btc', BTC_NETS[net] || BTC_NETS.main, btcBackend, acc.btc),
    ltc: new UtxoWallet('ltc', LTC_NETS[net] || LTC_NETS.main, new EsploraApi(cfg.ltcApi, LTC_NETS[net] || LTC_NETS.main), acc.ltc),
    eth: new EvmWallet('eth', cfg.ethRpc, acc.eth, cfg.contracts.eth || null),
    usdc: new TokenWallet('usdc', cfg.ethRpc, acc.eth, USDC.usdc, cfg.contracts.usdc || null),
    pol: new EvmWallet('pol', cfg.polRpc, acc.pol, cfg.contracts.pol || null),
    usdcpol: new TokenWallet('usdcpol', cfg.polRpc, acc.pol, USDC.usdcpol, cfg.contracts.usdcpol || null),
    bnb: new EvmWallet('bnb', cfg.bnbRpc, acc.bnb, cfg.contracts.bnb || null),
    sol: new SolWallet(cfg.solRpc, acc.sol),
    doge: new LegacyWallet('doge', new BitcoreApi('doge', cfg.bitcoreApi, net === 'main' ? 'mainnet' : 'testnet'), acc.doge, net === 'main' ? 'main' : 'test'),
    bch: new LegacyWallet('bch', new BitcoreApi('bch', cfg.bitcoreApi, net === 'main' ? 'mainnet' : 'testnet'), acc.bch, net === 'main' ? 'main' : 'test'),
    usdt: new TokenWallet('usdt', cfg.ethRpc, acc.eth, USDC.usdt, null),
    tron: new TronWallet(new TronApi(cfg.tronApi), acc.tron, cfg.contracts.tron || null),
    usdttrx: new TronTokenWallet(new TronApi(cfg.tronApi), acc.tron, USDT_TRON),
    base: new EvmWallet('base', cfg.baseRpc, acc.eth, null),
    // before the contract is deployed there is nothing to hold: a zero balance, and the wSHBC tab says so
    wshbc: cfg.contracts.wshbc ? new TokenWallet('wshbc', cfg.baseRpc, acc.eth, cfg.contracts.wshbc, null)
      : { address: acc.eth.address, notLaunched: true, balance: async () => 0n, send: async () => { throw new Error('wSHBC is not launched yet'); } },
  };
  const chains = { btc: utxoAdapter(w.btc), ltc: utxoAdapter(w.ltc) };
  if (cfg.contracts.pol) chains.pol = evmAdapter(w.pol);
  if (cfg.contracts.eth) chains.eth = evmAdapter(w.eth);
  if (cfg.contracts.bnb) chains.bnb = evmAdapter(w.bnb);
  if (cfg.contracts.usdcpol) chains.usdcpol = tokenAdapter(w.usdcpol);
  if (cfg.contracts.usdc) chains.usdc = tokenAdapter(w.usdc);
  const me = w.shbc.account.address;
  const swapStore = { get: k => store.get(`${me}.${k}`), set: (k, v) => store.set(`${me}.${k}`, v) };
  const engine = new SwapEngine({ shbc: w.shbc, chains, store: swapStore,
    log: m => { S.logs.unshift({ t: Date.now(), m }); S.logs.length = Math.min(S.logs.length, 50); if (S.view === 'exchange') softRender(); } });
  Object.assign(S, { acc, wallets: w, engine, secret, shbcSource: shbcKey ? 'node' : 'phrase' });
}

/** SHBC wallet: the phrase's own address, or (imported) a node wallet's whole key chain with its first address as ours. */
function shbcWallet(shbcKey, shbcExtra, net, api, phraseAccount) {
  if (!shbcKey) return new UtxoWallet('shbc', net, api, phraseAccount);
  const keys = [];
  for (const d of [shbcKey, ...shbcExtra]) {          // receive and change addresses of every key chain of the node wallet
    const { root, origin } = parseNodeKey(d);
    keys.push(...nodeKeys(root, 0, NODE_KEYS, net, origin), ...nodeKeys(root, 1, NODE_KEYS, net, origin));
  }
  return new UtxoWallet('shbc', net, api, keys[0], keys);
}

/** Re-render after a background refresh, unless the user is typing in a form (then wait until they finish). */
function softRender() {
  // a field counts as being filled in once the user changed it (a pre-filled, untouched field does not hold renders up)
  const busyForm = [...document.querySelectorAll('main input, main textarea, .wrap-public input')].some(i => i.type !== 'checkbox' && i.type !== 'radio' && i.value && i.value !== i.defaultValue) ||
    ['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement?.tagName);
  if (busyForm) { S.pending = true; return; }
  S.pending = false; render();
}
document.addEventListener('focusout', () => setTimeout(() => { if (S.pending) softRender(); }, 300));

function lock() {
  S.timers.forEach(clearInterval); S.timers = [];
  Object.assign(S, { acc: null, wallets: null, engine: null, secret: null, balances: {}, errors: {}, offers: [], bridgeAsked: false, bridgeMine: null, wrapTo: null, wrapAmt: '' });
  render();
}

async function refreshBalances() {
  if (!S.wallets) return;
  await Promise.all(COINS.map(async c => {
    try { S.balances[c] = await S.wallets[c].balance(); delete S.errors[c]; }
    catch (e) { S.errors[c] = e.message || String(e); }
  }));
  if (S.view === 'wallet') softRender();
}
async function refreshPrices() {
  try {
    const ids = [...new Set(Object.values(PRICE_IDS))].join(',');
    const r = await fetch(`${settings().priceApi}/simple/price?ids=${ids}&vs_currencies=usd&include_24hr_change=true`);
    if (!r.ok) throw new Error('price server ' + r.status);
    const d = await r.json();
    for (const [c, id] of Object.entries(PRICE_IDS)) if (d[id]?.usd != null) S.prices[c] = { usd: d[id].usd, change: d[id].usd_24h_change };
    S.pricesAt = Date.now();
  } catch (e) { S.pricesError = e.message; }
  if (S.view === 'wallet' || S.view === 'exchange') softRender();
}
/** SHBC's price in `coin` from the offer book: best ask (cheapest seller), best bid (highest buyer), mid. */
function shbcBook(coin) {
  const now = Date.now() / 1000;
  const book = S.offers.filter(o => o.chain === coin && o.expires > now);
  const price = o => Number(o.other) / UNITS[coin] / (Number(o.shbc) / 1e8);
  const asks = book.filter(o => o.side === 0).map(price), bids = book.filter(o => o.side === 1).map(price);
  const ask = asks.length ? Math.min(...asks) : null, bid = bids.length ? Math.max(...bids) : null;
  return { ask, bid, mid: ask != null && bid != null ? (ask + bid) / 2 : ask ?? bid };
}
/** SHBC in USD from the price model (src/price.js): trades, a two-sided book and mining cost, bounded by the book. */
function shbcUsd() {
  const e = estimateShbcUsd({ trades: [...(S.trades || []), ...escrowTrades(S.etrades)],
    offers: [...(S.offers || []), ...escrowOffers(S.escrowOrders)], prices: S.prices, network: S.network });
  return e && { ...e, why: `estimate, likely ${usd(e.low)}–${usd(e.high)}` };
}
const valueUsd = c => {
  const bal = S.balances[c];
  if (bal == null) return null;
  const p = c === 'shbc' || c === 'wshbc' ? shbcUsd()?.usd : S.prices[c]?.usd;
  return p == null ? null : Number(bal) / 10 ** DECIMALS[c] * p;
};

async function refreshOffers() {
  const be = S.wallets.shbc.backend;
  try { S.offers = await be.offers(); S.offersError = null; } catch (e) { S.offersError = e.message; }
  // finished trades and network figures feed the SHBC price estimate; older servers may not have them
  const [t, n, sp] = await Promise.allSettled([be.trades?.(), be.network?.(), be.supply?.()]);
  if (t.status === 'fulfilled' && t.value) S.trades = t.value;
  if (n.status === 'fulfilled' && n.value) S.network = n.value;
  if (sp.status === 'fulfilled' && sp.value?.circulating) S.supply = sp.value;
  if (S.view === 'wallet') softRender();
  if (S.view === 'exchange' || S.view === 'offers') softRender();
  refreshFunding();
}
async function tickSwaps() {
  if (!S.engine) return;
  const active = S.engine.swaps().some(s => ['open', 'filling', 'filled', 'taken'].includes(s.status));
  if (!active) return;
  try { await S.engine.tick(); } catch (e) { S.logs.unshift({ t: Date.now(), m: e.message }); }
  if (S.view === 'exchange') softRender();
}
function startTimers() {
  refreshBalances(); refreshOffers(); tickSwaps(); refreshPrices(); refreshHistory(); refreshEscrow();
  S.timers.push(setInterval(refreshHistory, 15_000), setInterval(refreshBalances, 60_000), setInterval(refreshOffers, 30_000), setInterval(tickSwaps, 30_000), setInterval(refreshEscrow, 30_000),
    setInterval(refreshPrices, 120_000));
}

// ------------------------------------------------------------------ screens: setup / unlock
function render() {
  const root = $('#app');
  root.innerHTML = '';
  if (!S.acc && S.publicWrap) { root.append(h('div', { class: 'center wrap-public' }, wrapView())); return; }
  if (!S.acc) { root.append(store.get('vault') ? unlockScreen() : welcomeScreen()); return; }
  root.append(shell());
}

function card(...kids) { return h('div', { class: 'card' }, ...kids); }
function brand() { return h('div', { class: 'brand' }, coinIcon('shbc', 40), h('div', {}, h('b', {}, 'Shbeeb Wallet'), h('small', {}, 'SHBC · BTC · LTC · DOGE · BCH · ETH · USDT · USDC · SOL · TRX · BNB · POL'))); }

function welcomeScreen() {
  return h('div', { class: 'center' }, card(brand(),
    h('h1', {}, 'Your coins, your keys'),
    h('p', { class: 'muted' }, 'One wallet for Shbeeb Coin, Bitcoin, Litecoin, Dogecoin, Bitcoin Cash, Ethereum, USDT, USDC, Solana, TRON, BNB and Polygon, with a built-in exchange. Your recovery phrase is encrypted with your password and never leaves this device.'),
    h('div', { class: 'stack' },
      h('button', { class: 'btn primary big', onclick: () => createFlow() }, 'Create a new wallet'),
      h('button', { class: 'btn big', onclick: () => restoreFlow() }, 'I already have a recovery phrase')),
    wrapLink()));
}

function swapIn(el) { const root = $('#app'); root.innerHTML = ''; root.append(el); }

function createFlow() {
  const phrase = newPhrase();
  const words = phrase.split(' ');
  swapIn(h('div', { class: 'center' }, card(brand(),
    h('h2', {}, 'Write down your recovery phrase'),
    h('p', { class: 'muted' }, 'These 12 words are the only way to get your coins back if you lose this device or forget your password. Write them on paper, in order, and keep them somewhere safe. Anyone who has them can take your coins.'),
    h('ol', { class: 'words' }, words.map(w => h('li', {}, w))),
    h('div', { class: 'row' },
      h('button', { class: 'btn', onclick: () => welcomeScreenBack() }, 'Back'),
      h('button', { class: 'btn primary', onclick: () => confirmWords(phrase) }, 'I wrote them down')))));
}
const welcomeScreenBack = () => render();

function confirmWords(phrase) {
  const words = phrase.split(' ');
  const ask = [...crypto.getRandomValues(new Uint8Array(12))].map((r, i) => [r, i]).sort((a, b) => a[0] - b[0]).slice(0, 3).map(x => x[1]).sort((a, b) => a - b);
  const inputs = ask.map(i => h('input', { class: 'inp', placeholder: `Word #${i + 1}`, autocapitalize: 'off', autocomplete: 'off', spellcheck: 'false' }));
  const err = h('div', { class: 'err' });
  swapIn(h('div', { class: 'center' }, card(brand(),
    h('h2', {}, 'Check your phrase'),
    h('p', { class: 'muted' }, 'Type these words from your phrase to make sure you have it.'),
    h('div', { class: 'stack' }, inputs), err,
    h('div', { class: 'row' },
      h('button', { class: 'btn', onclick: () => createFlowAgain(phrase) }, 'Show the words again'),
      h('button', { class: 'btn primary', onclick: () => {
        const ok = ask.every((i, k) => inputs[k].value.trim().toLowerCase() === words[i]);
        if (!ok) { err.textContent = 'That does not match. Check your paper copy.'; return; }
        passwordScreen(phrase);
      } }, 'Continue')))));
  inputs[0].focus();
}
function createFlowAgain(phrase) {
  swapIn(h('div', { class: 'center' }, card(brand(), h('h2', {}, 'Your recovery phrase'),
    h('ol', { class: 'words' }, phrase.split(' ').map(w => h('li', {}, w))),
    h('button', { class: 'btn primary', onclick: () => confirmWords(phrase) }, 'Continue'))));
}

function restoreFlow() {
  const ta = h('textarea', { class: 'inp', rows: 3, placeholder: 'word1 word2 word3 …', autocapitalize: 'off', spellcheck: 'false' });
  const err = h('div', { class: 'err' });
  swapIn(h('div', { class: 'center' }, card(brand(),
    h('h2', {}, 'Restore your wallet'),
    h('p', { class: 'muted' }, 'Enter your 12 or 24-word recovery phrase. It works with phrases from other BIP39 wallets too (same addresses for BTC, LTC, ETH, USDC, POL, BNB and SOL).'),
    ta, err,
    h('div', { class: 'row' },
      h('button', { class: 'btn', onclick: () => render() }, 'Back'),
      h('button', { class: 'btn primary', onclick: () => {
        if (!validPhrase(ta.value)) { err.textContent = 'That is not a valid recovery phrase. Check the spelling and the number of words.'; return; }
        passwordScreen(normalize(ta.value));
      } }, 'Continue')))));
  ta.focus();
}

function passwordScreen(phrase) {
  const p1 = h('input', { class: 'inp', type: 'password', placeholder: 'Password (at least 8 characters)', autocomplete: 'new-password' });
  const p2 = h('input', { class: 'inp', type: 'password', placeholder: 'Same password again', autocomplete: 'new-password' });
  const err = h('div', { class: 'err' });
  const go = h('button', { class: 'btn primary' }, 'Create wallet');
  go.onclick = () => busy(go, async () => {
    if (p1.value.length < 8) { err.textContent = 'Use at least 8 characters.'; return; }
    if (p1.value !== p2.value) { err.textContent = 'The passwords do not match.'; return; }
    store.set('vault', await encryptPhrase(phrase, p1.value));
    connect(phrase); S.view = 'wallet'; render(); startTimers();
  });
  swapIn(h('div', { class: 'center' }, card(brand(),
    h('h2', {}, 'Choose a password'),
    h('p', { class: 'muted' }, 'You will type this to open the wallet on this device. It cannot be reset: if you forget it, restore from your recovery phrase.'),
    h('div', { class: 'stack' }, p1, p2), err, go)));
  p1.focus();
}

function unlockScreen() {
  const pw = h('input', { class: 'inp', type: 'password', placeholder: 'Password', autocomplete: 'current-password' });
  const err = h('div', { class: 'err' });
  const go = h('button', { class: 'btn primary big' }, 'Unlock');
  const submit = () => busy(go, async () => {
    try { const secret = await decryptPhrase(store.get('vault'), pw.value); connect(secret); S.view = 'wallet'; S.publicWrap = false; S.bridgeAsked = false; render(); startTimers(); }
    catch { err.textContent = 'Wrong password.'; pw.select(); }
  });
  go.onclick = submit;
  pw.onkeydown = e => { if (e.key === 'Enter') submit(); };
  const el = h('div', { class: 'center' }, card(brand(),
    h('h2', {}, 'Welcome back'), pw, err, go,
    h('button', { class: 'link', onclick: () => {
      if (confirm('Remove this wallet from this device? You will need your recovery phrase to get it back. Coins are not affected.')) { store.del('vault'); render(); }
    } }, 'Forgot password? Restore from your recovery phrase'), wrapLink()));
  setTimeout(() => pw.focus());
  return el;
}

// ------------------------------------------------------------------ main shell
function shell() {
  const nav = (id, label, icon) => h('button', { class: 'nav' + (S.view === id ? ' on' : ''), onclick: () => { S.view = id; S.panel = null; render(); } },
    h('span', { class: 'ico' }, icon), label);
  const main = h('main', { class: S.view === 'exchange' ? 'wide' : '' });
  if (S.view === 'wallet') main.append(walletView());
  else if (S.view === 'exchange') main.append(exchangeView());
  else if (S.view === 'offers') main.append(offersView());
  else if (S.view === 'wrap') main.append(wrapView());
  else main.append(settingsView());
  const net = settings().network;
  return h('div', { class: 'shell' },
    h('aside', {}, brand(),
      h('nav', {}, nav('wallet', 'Wallet', '◎'), nav('exchange', 'Trade', '⇄'), nav('offers', 'Offers', '☰'), nav('wrap', 'wSHBC', '⟲'), nav('settings', 'Settings', '⚙')),
      net !== 'main' ? h('div', { class: 'pill warn' }, `${net} network`) : null,
      h('button', { class: 'nav lockbtn', onclick: lock }, h('span', { class: 'ico' }, '🔒'), 'Lock')),
    main);
}

// ------------------------------------------------------------------ wallet view
function walletView() {
  const wrap = h('div', { class: 'view' }, h('div', { class: 'head' }, h('h1', {}, 'Wallet'),
    h('button', { class: 'btn', onclick: e => busy(e.target, refreshBalances) }, 'Refresh')));
  if (S.panel) wrap.append(S.panel);
  else if (globalThis.shbeebDesktop?.nodeWalletKey && S.shbcSource !== 'node' && !settings().hideNodeOffer) {
    const go = h('button', { class: 'btn primary' }, 'Use my node wallet');
    go.onclick = () => busy(go, startNodeImport);
    wrap.append(card(h('h3', {}, 'Have Shbeeb Coin in a node on this computer?'),
      h('p', { class: 'muted small' }, 'Your SHBC here comes from your recovery phrase, so coins you mined or trained into your node wallet don\u2019t show up. Use the node wallet\u2019s keys instead: its very first address becomes your SHBC address and all its coins appear. Your other coins don\u2019t change.'),
      h('div', { class: 'row' }, go, h('button', { class: 'btn', onclick: () => { store.set('settings', { ...(store.get('settings') || {}), hideNodeOffer: true }); render(); } }, 'Not now'))));
  }
  const total = COINS.map(valueUsd).filter(v => v != null).reduce((a, b) => a + b, 0);
  wrap.append(h('div', { class: 'total' }, h('small', { class: 'muted' }, 'Total value'), h('b', {}, usd(total) || '$0.00'),
    S.pricesAt ? h('small', { class: 'muted' }, ` · prices from CoinGecko, ${new Date(S.pricesAt).toLocaleTimeString()}`) : null));
  const grid = h('div', { class: 'coins' });
  for (const c of COINS) {
    const bal = S.balances[c], err = S.errors[c];
    const pr = c === 'shbc' || c === 'wshbc' ? shbcUsd() : S.prices[c];
    const v = valueUsd(c);
    grid.append(h('div', { class: 'coin' },
      h('div', { class: 'coin-top' }, coinIcon(c, 36), h('div', {}, h('b', {}, NAMES[c]), h('small', {}, SYMBOL[c]))),
      h('div', { class: 'amount' }, bal != null ? fmtBase(c, bal) : err ? '—' : '…', h('span', {}, ' ' + SYMBOL[c])),
      h('div', { class: 'muted small' }, v != null && bal > 0n ? `≈ ${usd(v)} · ` : '',
        pr ? `1 ${SYMBOL[c]} = ${usd(pr.usd)}` : c === 'shbc' || c === 'wshbc' ? 'No market price yet' : '',
        pr?.change != null ? h('span', { class: pr.change >= 0 ? 'up' : 'down' }, ` ${pr.change >= 0 ? '+' : ''}${pr.change.toFixed(1)}%`) : null,
        c === 'shbc' && pr ? ` (${pr.why})` : null, c === 'wshbc' && pr ? ' (same as SHBC, 1:1)' : null),
      err ? h('div', { class: 'err small', title: err }, 'Could not load the balance') : null,
      c === 'shbc' && S.wallets.shbc.immature > 0n ? h('div', { class: 'muted small' }, `+ ${fmtBase('shbc', S.wallets.shbc.immature)} from mining, spendable after 100 blocks`) : null,
      c === 'shbc' && S.shbcSource === 'node' ? h('div', { class: 'muted small' }, 'Using your node wallet’s keys') : null,
      h('div', { class: 'row' },
        h('button', { class: 'btn', onclick: () => showReceive(c) }, 'Receive'),
        h('button', { class: 'btn', onclick: () => showSend(c) }, 'Send'),
        c === 'shbc' || c === 'wshbc' ? h('button', { class: 'btn', onclick: () => { S.view = 'wrap'; S.panel = null; render(); } }, c === 'shbc' ? 'Wrap' : 'Unwrap') : null)));
  }
  wrap.append(grid);
  wrap.append(h('p', { class: 'muted small' }, 'Balances come from public servers for each network (change them in Settings). SHBC is experimental and has no promised value.'));
  return wrap;
}

function setPanel(el) { S.panel = el; render(); window.scrollTo({ top: 0, behavior: 'smooth' }); }

async function showReceive(c) {
  const addr = S.wallets[c].account?.address ?? S.wallets[c].address;
  const qr = h('div', { class: 'qr', html: await QRCode.toString(addr, { type: 'svg', margin: 1, errorCorrectionLevel: 'M' }) });
  const note = { shbc: 'Only send Shbeeb Coin (SHBC) to this address.', btc: 'Only send Bitcoin (BTC) to this address.',
    eth: 'Ethereum address. Only send ETH on the Ethereum network.', bnb: 'Same address as ETH, on BNB Smart Chain. Only send BNB (BEP-20 network).',
    tron: 'Only send TRX on the TRON network.', sol: 'Only send SOL on the Solana network.',
    ltc: 'Only send Litecoin (LTC) to this address.',
    pol: 'Same address as ETH, on Polygon. Only send POL on the Polygon network.',
    usdc: 'Your Ethereum address. Only send USDC on the Ethereum network (ERC-20). Sending it needs a little ETH for the fee.',
    usdcpol: 'Your Polygon address (same as ETH). Only send USDC on the Polygon network. Sending it needs a little POL for the fee.',
    base: 'Same address as ETH, on Base. Only send ETH on the Base network. You need a little to send or unwrap wSHBC.',
    wshbc: 'Your Base address (same as ETH). Only send wSHBC on the Base network. Sending it needs a little ETH on Base for the fee.' }[c];
  setPanel(card(h('div', { class: 'head' }, h('h2', {}, `Receive ${SYMBOL[c]}`), h('button', { class: 'x', onclick: () => setPanel(null) }, '×')),
    h('div', { class: 'receive' }, qr, h('div', {},
      h('div', { class: 'addr' }, addr),
      h('p', { class: 'muted' }, note),
      h('button', { class: 'btn primary', onclick: () => copy(addr, 'Address copied') }, 'Copy address')))));
}

/** Sends `base` (smallest unit of the balance: sats, wei, lamports, sun, token units) of coin c; returns the txid. */
async function sendBase(c, to, base) {
  const w = S.wallets[c];
  if (c === 'shbc' || c === 'btc' || c === 'ltc') return (await w.send(to, base)).txid;
  if (EVM_NATIVE.includes(c)) return w.send(to, fmtBase(c, base, 18).replace(/,/g, ''));
  return w.send(to, base);
}

function checkAddress(c, a) {
  a = a.trim();
  const net = settings().network;
  if (c === 'shbc') return validAddress(a, SHBC_NETS[net] || SHBC_NETS.main);
  if (c === 'btc') return validAddress(a, net === 'regtest' ? SHBC_NETS.regtest : BTC_NETS[net] || BTC_NETS.main);
  if (c === 'ltc') return validAddress(a, LTC_NETS[net] || LTC_NETS.main);
  if (['eth', 'bnb', 'pol', 'usdc', 'usdcpol', 'base', 'wshbc'].includes(c)) return isAddress(a);
  if (c === 'tron' || c === 'usdttrx') { try { tronToHex20(a); return /^T/.test(a); } catch { return false; } }
  if (c === 'doge' || c === 'bch') return validLegacy(c, a, net === 'main' ? 'main' : 'test');
  if (c === 'usdt') return isAddress(a);
  if (c === 'sol') return validSolAddress(a);
  return false;
}

function showSend(c) {
  const to = h('input', { class: 'inp mono', placeholder: { shbc: 'shb1…', btc: 'bc1…', ltc: 'ltc1…', doge: 'D…', bch: 'bitcoincash:q…', eth: '0x…', bnb: '0x…', pol: '0x…', usdc: '0x…', usdt: '0x…', usdcpol: '0x…', base: '0x…', wshbc: '0x…', tron: 'T…', usdttrx: 'T…', sol: 'Solana address' }[c], spellcheck: 'false', autocapitalize: 'off' });
  const amt = h('input', { class: 'inp', placeholder: '0.00', inputmode: 'decimal' });
  const err = h('div', { class: 'err' });
  const review = h('button', { class: 'btn primary' }, 'Review');
  const form = card(h('div', { class: 'head' }, h('h2', {}, `Send ${SYMBOL[c]}`), h('button', { class: 'x', onclick: () => setPanel(null) }, '×')),
    h('label', {}, 'To'), to, h('label', {}, `Amount (${SYMBOL[c]})`), amt,
    h('p', { class: 'muted small' }, `Available: ${S.balances[c] != null ? fmtBase(c, S.balances[c]) : '…'} ${SYMBOL[c]}. The network fee is paid on top.`),
    err, h('div', { class: 'row' }, review));
  review.onclick = () => {
    err.textContent = '';
    try {
      if (!checkAddress(c, to.value)) throw new Error(`That is not a valid ${NAMES[c]} address`);
      const base = toBase(c, amt.value);
      if (base <= 0n) throw new Error('Enter an amount above zero');
      if (S.balances[c] != null && base > S.balances[c]) throw new Error('That is more than you have');
      const gas = GAS_COIN[c];
      if (gas && S.balances[gas] === 0n) throw new Error(`Sending ${SYMBOL[c]} needs a little ${SYMBOL[gas]} for the network fee, and you have none`);
      const send = h('button', { class: 'btn primary' }, `Send ${fmtBase(c, base, 18)} ${SYMBOL[c]}`);
      send.onclick = () => busy(send, async () => {
        const w = S.wallets[c], dest = to.value.trim();
        let id;
        id = await sendBase(c, dest, base);
        toast(`Sent. Transaction ${String(id || '').slice(0, 16)}…`);
        setPanel(null); setTimeout(refreshBalances, 4000);
      });
      setPanel(card(h('div', { class: 'head' }, h('h2', {}, 'Confirm send')),
        h('div', { class: 'big-amt' }, `${fmtBase(c, base, 18)} ${SYMBOL[c]}`),
        S.prices[c] ? h('p', { class: 'muted' }, `≈ ${usd(Number(base) / 10 ** DECIMALS[c] * S.prices[c].usd)}`) : null,
        h('p', { class: 'muted' }, `to ${NAMES[c]} address`), h('div', { class: 'addr' }, to.value.trim()),
        h('p', { class: 'warn-text' }, 'Sends cannot be reversed. Check the address carefully.'),
        h('div', { class: 'row' }, h('button', { class: 'btn', onclick: () => setPanel(form) }, 'Back'), send)));
    } catch (e) { err.textContent = e.message; }
  };
  setPanel(form);
  setTimeout(() => to.focus());
}

// ------------------------------------------------------------------ exchange view
const PAIRS = ['btc', 'ltc', 'eth', 'pol', 'usdcpol', 'usdc', 'bnb', 'sol'];
const PAIR_LABEL = c => ({ usdcpol: 'USDC (Polygon)', usdc: 'USDC (Ethereum)' }[c] || SYMBOL[c]);
// A pair is shown only once it can actually trade: BTC and LTC always (HTLCs), EVM chains once ShbeebSwap is deployed there.
const tradable = (c, cfg = settings()) => c === 'btc' || c === 'ltc' || (['eth', 'bnb', 'pol', 'usdcpol', 'usdc'].includes(c) && !!cfg.contracts[c]);
const openPairs = (cfg = settings()) => PAIRS.filter(c => tradable(c, cfg));
const STATUS = {
  open: ['Waiting for a taker', 'Your offer is in the book. Keep the wallet open so it can answer when someone takes it.'],
  filling: ['Locking your side', 'A taker locked their coins and your wallet is locking yours. Keep the wallet open.'],
  filled: ['Locked both sides', 'You answered a taker and locked your side. Waiting for them to claim, which lets you claim theirs.'],
  taken: ['Waiting for the maker', 'Your coins are locked. The maker locks theirs next; then your wallet claims automatically.'],
  complete: ['Complete', 'Both sides were paid.'],
  refunded: ['Refunded', 'The other side never finished, so your locked coins came back to you.'],
  expired: ['Expired', 'Nobody took the offer before it expired.'],
  cancelled: ['Cancelled', 'The offer was withdrawn, or the trade stopped before any coins were locked.'],
};

// ------------------------------------------------------------------ exchange: escrow order book, chart and order panel
// price-history ranges the exchange chart offers (id, button)
const EX_RANGES = [['1h', '1H'], ['12h', '12H'], ['24h', '1D'], ['7d', '1W'], ['30d', '1M'], ['all', 'All']];
const priceUsd = c => (c === 'shbc' ? shbcUsd()?.usd : S.prices[c]?.usd);
const exForm = () => S.of || (S.of = { side: 'buy', mode: 'limit', price: '', amount: '', hours: 24, order: null });

/** Trades and the 24-hour ticker of the market on screen (older escrow servers have neither: the page still works). */
async function refreshMarket() {
  const m = S.market;
  if (!m || !S.wallets) return;
  const q = encodeURIComponent(m);
  const [t, k] = await Promise.allSettled([ej(`/trades?market=${q}&limit=500`), ej(`/ticker?market=${q}`)]);
  S.mtrades = S.mtrades || {}; S.tickers = S.tickers || {};
  S.mtrades[m] = t.status === 'fulfilled' ? t.value.trades : (S.mtrades[m] || []);
  if (k.status === 'fulfilled') S.tickers[m] = k.value;
  if (S.view === 'exchange') softRender();
}

function exchangeView() {
  const coins = S.escrowCoins || ['shbc', 'btc', 'ltc'];
  if (!S.market || !S.market.split('/').every(c => coins.includes(c))) S.market = marketOf('shbc', coins.includes('ltc') ? 'ltc' : coins.find(c => c !== 'shbc')).id;
  const [base, quote] = S.market.split('/');
  if (!S.mtrades?.[S.market]) refreshMarket();
  const wrap = h('div', { class: 'view ex' });
  if (S.panel) {
    const shut = () => setPanel(null);
    wrap.append(h('div', { class: 'modal', onclick: e => { if (e.target.classList.contains('modal')) shut(); } },
      h('div', { class: 'modal-box' }, h('button', { class: 'x modal-x', 'aria-label': 'Close', onclick: shut }, '×'), S.panel)));
  }
  wrap.append(exHeader(base, quote, coins));
  wrap.append(h('div', { class: 'ex-grid' },
    exChart(), exBook(base, quote), exOrderForm(base, quote),
    exMine(), exRecent(base, quote), exBalances(base, quote)));
  wrap.append(exMore(base, quote));
  return wrap;
}

function pickMarket(m) {
  S.market = m; S.panel = null; S.of = { ...exForm(), price: '', amount: '', order: null };
  const [b, q] = m.split('/');
  if (b === 'shbc' || q === 'shbc') S.pair = b === 'shbc' ? q : b;
  render(); refreshMarket();
}

/** Top bar: the pair (click to switch), last trade, and the 24-hour figures. */
function exHeader(base, quote, coins) {
  const k = S.tickers?.[S.market], pu = priceUsd(quote);
  const live = S.escrowMarkets || [];
  const list = [...new Set([S.market, ...live.map(m => m.market), ...coins.filter(c => c !== 'shbc').map(c => marketOf('shbc', c).id)])];
  const selA = h('select', { class: 'inp' }, coins.map(c => h('option', { value: c, selected: c === base }, `${LABEL(c)} · ${NAMES[c]}`)));
  const selB = h('select', { class: 'inp' }, coins.map(c => h('option', { value: c, selected: c === quote }, `${LABEL(c)} · ${NAMES[c]}`)));
  const other = () => { if (selA.value !== selB.value) pickMarket(marketOf(selA.value, selB.value).id); };
  selA.onchange = other; selB.onchange = other;
  const menu = h('details', { class: 'ex-pair' },
    h('summary', {}, h('span', { class: 'ex-icons' }, coinIcon(base, 34), coinIcon(quote, 34)),
      h('span', {}, h('b', {}, `${LABEL(base)} `, h('span', { class: 'muted' }, `/ ${LABEL(quote)}`)), h('small', {}, `${NAMES[base]} / ${NAMES[quote]}`)),
      h('span', { class: 'pill' }, 'ESCROW'), h('span', { class: 'caret' }, '▾')),
    h('div', { class: 'ex-pairlist' },
      h('div', { class: 'muted small' }, 'Markets'),
      list.map(m => {
        const info = live.find(x => x.market === m), [b, q] = m.split('/');
        return h('button', { class: 'ex-pairrow' + (m === S.market ? ' on' : ''), onclick: () => pickMarket(m) },
          h('span', { class: 'tabicons' }, coinIcon(b, 18), coinIcon(q, 18)), h('b', {}, `${LABEL(b)} / ${LABEL(q)}`),
          h('span', { class: 'muted small' }, info ? `${info.orders} order${info.orders === 1 ? '' : 's'}` : ''));
      }),
      h('div', { class: 'muted small' }, 'Any two coins'),
      h('div', { class: 'ex-any' }, selA, h('span', { class: 'muted' }, '/'), selB)));
  const stat = (label, val, cls = '') => h('div', { class: 'ex-stat' }, h('small', {}, label), h('b', { class: cls }, val ?? '—'));
  // a 24h volume in the coin, with its dollar value at that coin's price now
  const volStat = (c, units, cu) => h('div', { class: 'ex-stat' }, h('small', {}, `24h volume (${LABEL(c)})`),
    h('b', {}, units != null ? fmtUnits(c, units) : '—',
      units != null && cu ? h('span', { class: 'muted ex-volusd' }, ` ≈ ${usd(Number(units) / UNITS[c] * cu)}`) : null));
  // SHBC pairs show the market price (the same estimate as the chart, from every pair's trades), not this pair's last
  // fill: one odd trade (e.g. 20 SHBC at 300x the market) must not set the headline, change, high or low.
  const mk = base === 'shbc' ? shbcUsd() : null, day = mk && pu ? dayStats(mk.usd) : null;
  const last = mk && pu ? mk.usd / pu : k?.last, ch = mk ? day?.change ?? null : k?.change;
  const high = mk ? (day && pu ? day.high / pu : null) : k?.high, low = mk ? (day && pu ? day.low / pu : null) : k?.low;
  return h('div', { class: 'ex-head' }, menu,
    h('div', { class: 'ex-last' }, h('b', { class: ch == null ? '' : ch >= 0 ? 'up' : 'down' }, last != null ? nice(last) : '—', h('span', {}, ` ${LABEL(quote)}`)),
      h('small', {}, mk && pu ? `≈ ${usd(mk.usd)} · market price` : k?.last != null && pu ? `≈ ${usd(k.last * pu)} · last trade` : 'Last trade')),
    stat('24h change', ch != null ? `${ch >= 0 ? '+' : ''}${ch.toFixed(2)}%` : null, ch == null ? '' : ch >= 0 ? 'up' : 'down'),
    stat('24h high', high != null ? nice(high) : null),
    stat('24h low', low != null ? nice(low) : null),
    mk && S.supply ? stat('Market cap', usd(Number(S.supply.circulating) * mk.usd)) : null,
    volStat(base, k?.volume_base, base === 'shbc' ? mk?.usd : priceUsd(base)),
    volStat(quote, k?.volume_quote, quote === 'shbc' ? shbcUsd()?.usd : pu),
    h('button', { class: 'btn small ex-refresh', title: 'Refresh', onclick: e => busy(e.target, async () => { await refreshEscrow(); await refreshMarket(); await refreshBalances(); }) }, '↻'));
}

/** The one SHBC chart: SHBC's market price in USD over time (the estimate from every pair's trades, the order book and
 *  mining cost; src/price.js), not any single pair's last trade, so one odd fill can't spike or sink it. Line plus the
 *  likely range as a band, with a crosshair readout. */
function exChart() {
  const cur = S.histRange || '24h', lbl = (EX_RANGES.find(r => r[0] === cur) || [, cur])[1];
  const now = shbcUsd();
  const box = h('div', { class: 'card ex-chart' },
    h('div', { class: 'ex-phead' }, h('h3', {}, 'SHBC price ', h('span', { class: 'muted' }, 'USD · all markets')),
      h('div', { class: 'ex-ranges', role: 'group', 'aria-label': 'Time range' }, EX_RANGES.map(([id, label]) =>
        h('button', { class: cur === id ? 'on' : '', 'aria-pressed': cur === id ? 'true' : 'false',
          onclick: () => { S.histRange = id; S.hist = null; S.histError = null; document.querySelector('.ex-chart')?.replaceWith(exChart()); } }, label)))));
  const d = S.hist && S.hist.range === cur ? S.hist : null;
  if (now) {                                              // today's price, big, above the chart
    const ch = dayStats(now.usd)?.change ?? null;
    box.append(h('div', { class: 'ex-usd' }, h('span', { class: 'ex-big' }, now.usd >= 1 ? usd(now.usd) : `$${now.usd.toPrecision(3)}`),
      ch != null ? h('b', { class: ch >= 0 ? 'up' : 'down' }, `${ch >= 0 ? '+' : ''}${ch.toFixed(1)}% 24h`) : null,
      h('small', { class: 'muted' }, `likely $${now.low.toPrecision(3)} to $${now.high.toPrecision(3)}`)));
  }
  if (!d) {
    if (!S.hist && !S.histError) refreshHistory();
    box.append(h('div', { class: 'ex-empty' }, h('p', { class: 'muted' }, S.histError ? `Could not load the price history: ${S.histError}` : 'Loading…')));
    return box;
  }
  const pts = d.bars.filter(Boolean).map(b => ({ t: b.t + d.step / 2, p: b.usd, lo: b.low, hi: b.high }));
  if (!pts.length) { box.append(h('div', { class: 'ex-empty' }, h('p', { class: 'muted' }, 'No price recorded in this range yet.'))); return box; }
  const W = 760, H = 440, L = 12, R = 96, T = 16, B = 30, from = d.from, span = d.to - d.from;
  const vals = pts.map(p => p.p);
  let lo = Math.min(...vals), hi = Math.max(...vals);
  // the band can be much wider than the line; show it, but don't let it flatten the line
  lo = Math.max(Math.min(...pts.map(p => p.lo)), lo - (hi - lo || hi * 0.2)); hi = Math.min(Math.max(...pts.map(p => p.hi)), hi + (hi - lo || hi * 0.2));
  const pad = (hi - lo) * 0.08 || hi * 0.05; lo = Math.max(0, lo - pad); hi += pad;
  const x = t => L + (W - L - R) * Math.min(1, Math.max(0, (t - from) / span)), y = p => T + (H - T - B) * (1 - (Math.min(hi, Math.max(lo, p)) - lo) / (hi - lo));
  const line = pts.map((p, i) => `${i ? 'L' : 'M'}${x(p.t).toFixed(1)},${y(p.p).toFixed(1)}`).join(' ');
  const band = pts.map((p, i) => `${i ? 'L' : 'M'}${x(p.t).toFixed(1)},${y(p.hi).toFixed(1)}`).join(' ')
    + ' ' + [...pts].reverse().map(p => `L${x(p.t).toFixed(1)},${y(p.lo).toFixed(1)}`).join(' ') + ' Z';
  const first = pts[0].p, last = pts[pts.length - 1].p, cls = last >= first ? 'up' : 'down';
  const tip = h('div', { class: 'chart-tip', hidden: true });
  const cross = svg('line', { class: 'ex-cross', y1: T, y2: H - B, x1: -10, x2: -10 });
  const dot = svg('circle', { r: 4, cx: -10, cy: -10, class: `ex-dot ${cls}` });
  const fmt = v => (v >= 1 ? usd(v) : `$${v.toPrecision(3)}`);
  const plot = svg('svg', { viewBox: `0 0 ${W} ${H}`, class: 'chart ex-svg', role: 'img', 'aria-label': `SHBC price in US dollars, ${lbl}` },
    svg('defs', {}, svg('linearGradient', { id: 'exfill', x1: 0, y1: 0, x2: 0, y2: 1 },
      svg('stop', { offset: '0%', class: `stop-${cls}`, 'stop-opacity': '.28' }), svg('stop', { offset: '100%', class: `stop-${cls}`, 'stop-opacity': '0' }))),
    [0, 0.25, 0.5, 0.75, 1].map(f => { const v = lo + (hi - lo) * f;
      return [svg('line', { x1: L, x2: W - R, y1: y(v), y2: y(v), class: 'grid ex-grid-line' }), svg('text', { x: W - R + 8, y: y(v) + 4, class: 'tick' }, fmt(v))]; }),
    [0, 0.25, 0.5, 0.75, 1].map(f => svg('text', { x: L + (W - L - R) * f, y: H - 8, class: 'tick', 'text-anchor': f === 0 ? 'start' : f === 1 ? 'end' : 'middle' }, tickLabel(from + span * f, span / 4))),
    svg('path', { d: band, class: 'ex-band' }),
    pts.length > 1 ? svg('path', { d: `${line} V${H - B} H${x(pts[0].t).toFixed(1)} Z`, fill: 'url(#exfill)' }) : null,
    svg('path', { d: line, class: `ex-line ${cls}` }),
    svg('line', { x1: L, x2: W - R, y1: y(last), y2: y(last), class: `ex-lastline ${cls}` }),
    svg('rect', { x: W - R + 2, y: y(last) - 10, width: R - 4, height: 20, rx: 4, class: `ex-lasttag ${cls}` }),
    svg('text', { x: W - R + 8, y: y(last) + 4, class: 'ex-lasttxt' }, fmt(last)),
    cross, dot);
  const hit = svg('rect', { x: L, y: T, width: W - L - R, height: H - T - B, class: 'hit' });
  plot.append(hit);
  hit.addEventListener('mousemove', ev => {
    const r = plot.getBoundingClientRect(), px = (ev.clientX - r.left) / r.width * W;
    const at = pts.reduce((a, p) => (Math.abs(x(p.t) - px) < Math.abs(x(a.t) - px) ? p : a), pts[0]);
    cross.setAttribute('x1', x(at.t)); cross.setAttribute('x2', x(at.t)); dot.setAttribute('cx', x(at.t)); dot.setAttribute('cy', y(at.p));
    tip.hidden = false;
    tip.replaceChildren(h('b', {}, fmt(at.p)), h('div', {}, new Date(Math.min(at.t, d.to) * 1000).toLocaleString()),
      h('div', { class: 'muted' }, `likely ${fmt(at.lo)}–${fmt(at.hi)}`));
    tip.style.left = `${Math.min(78, Math.max(1, x(at.t) / W * 100 - 10))}%`;
  });
  hit.addEventListener('mouseleave', () => { tip.hidden = true; for (const el of [cross]) { el.setAttribute('x1', -10); el.setAttribute('x2', -10); } dot.setAttribute('cx', -10); });
  const change = first ? (last / first - 1) * 100 : null;
  box.append(h('div', { class: 'chart-wrap' }, plot, tip),
    h('div', { class: 'ex-foot muted small' },
      h('span', {}, change != null ? h('b', { class: cls }, `${change >= 0 ? '+' : ''}${change.toFixed(1)}% `) : null, `over ${lbl}`, now ? ` · now ${fmt(now.usd)}` : ''),
      h('span', {}, 'Local time')),
    h('p', { class: 'muted small' }, "One price for SHBC from every market's trades (weighted by coins traded, so one odd trade can't move it), ",
      "the order book and mining cost. Each pair's own fills are under Recent trades."));
  return box;
}

/** Asks (red, cheapest nearest the middle) over bids (green), grouped by price, with running depth. Click a row to take it. */
function exBook(base, quote) {
  const list = (S.escrowOrders || []).filter(o => o.market === S.market);
  const mine = new Set(myEscrow().map(x => (x.kind === 'order' ? x.id : x.order)));
  const group = (orders) => {
    const by = new Map();
    for (const o of orders) { const g = by.get(o.price) || { price: o.price, amt: 0, orders: [] }; g.amt += Number(o.base_amount) / UNITS[base]; g.orders.push(o); by.set(o.price, g); }
    return [...by.values()];
  };
  const asks = group(list.filter(o => o.type === 'ask')).sort((a, b) => a.price - b.price).slice(0, 12);
  const bids = group(list.filter(o => o.type === 'bid')).sort((a, b) => b.price - a.price).slice(0, 12);
  let c = 0; for (const g of asks) g.depth = (c += g.amt); c = 0; for (const g of bids) g.depth = (c += g.amt);
  const max = Math.max(1e-12, ...asks.map(g => g.depth), ...bids.map(g => g.depth));
  const row = (g, ask) => {
    const own = g.orders.every(o => mine.has(o.id)), o = g.orders.find(x => !mine.has(x.id));
    const sel = S.of?.order && g.orders.some(x => x.id === S.of.order.id);
    const el = h('button', { class: `ex-row ${ask ? 'ask' : 'bid'}${sel ? ' sel' : ''}`,
      title: own ? 'Your order' : `${ask ? 'Buy' : 'Sell'} ${nice(g.amt)} ${LABEL(base)} at ${nice(g.price)} ${LABEL(quote)}${g.orders.length > 1 ? ` (${g.orders.length} orders, each fills whole)` : ''}`,
      disabled: own || null,
      onclick: () => { Object.assign(exForm(), { side: ask ? 'buy' : 'sell', mode: 'market', order: o, price: String(g.price) }); render(); } },
      h('span', { class: ask ? 'down' : 'up' }, nice(g.price), own ? h('i', { class: 'ex-own', title: 'yours' }) : null),
      h('span', {}, nice(g.amt)), h('span', { class: 'muted' }, nice(g.depth)));
    el.style.setProperty('--w', `${(g.depth / max * 100).toFixed(1)}%`);      // the page's CSP blocks style attributes
    return el;
  };
  const k = S.tickers?.[S.market], tr = S.mtrades?.[S.market] || [];
  const lastUp = tr.length < 2 || tr[0].price >= tr[1].price;
  const spread = asks.length && bids.length ? asks[0].price - bids[0].price : null;
  const pu = priceUsd(quote);
  return h('div', { class: 'card ex-book' },
    h('div', { class: 'ex-phead' }, h('h3', {}, 'Order book'), h('span', { class: 'muted small' }, `${list.length} order${list.length === 1 ? '' : 's'}`)),
    S.escrowError ? h('div', { class: 'err' }, 'Could not load the book: ' + S.escrowError) : null,
    h('div', { class: 'ex-cols muted small' }, h('span', {}, `Price (${LABEL(quote)})`), h('span', {}, `Amount (${LABEL(base)})`), h('span', {}, 'Depth')),
    h('div', { class: 'ex-side asks' }, asks.length ? [...asks].reverse().map(g => row(g, true)) : h('p', { class: 'muted small ex-none' }, `Nobody is selling ${LABEL(base)} yet.`)),
    h('div', { class: 'ex-mid' },
      h('b', { class: k?.last != null ? (lastUp ? 'up' : 'down') : '' }, k?.last != null ? nice(k.last) : '—', k?.last != null ? (lastUp ? ' ↗' : ' ↘') : ''),
      h('span', { class: 'muted small' }, k?.last != null && pu ? `≈ ${usd(k.last * pu)}` : LABEL(quote)),
      h('span', { class: 'muted small ex-spread' }, spread != null ? `Spread ${nice(spread)} (${((asks[0].price / bids[0].price - 1) * 100).toFixed(2)}%)` : 'Spread —')),
    h('div', { class: 'ex-side bids' }, bids.length ? bids.map(g => row(g, false)) : h('p', { class: 'muted small ex-none' }, `Nobody is buying ${LABEL(base)} yet.`)),
    h('div', { class: 'ex-foot small' }, h('span', { class: 'muted' }, 'Escrow order book · orders fill whole'), h('span', { class: 'ex-live' }, 'Live')));
}

/** Buy / sell panel. Limit posts an order to the book; Market takes a whole order that is already there. */
function exOrderForm(base, quote) {
  const f = exForm(), buy = f.side === 'buy';
  const give = buy ? quote : base, get = buy ? base : quote;
  const bal = S.balances[give], avail = bal == null ? null : Number(bal) / 10 ** DECIMALS[give];
  const bps = S.escrowFee?.[get] || 0;
  const err = h('div', { class: 'err' });
  const sideBtn = s => h('button', { class: `ex-sidebtn ${s}${f.side === s ? ' on' : ''}`, onclick: () => { Object.assign(f, { side: s, order: null }); render(); } },
    `${s === 'buy' ? 'Buy' : 'Sell'} ${LABEL(base)}`);
  const modeBtn = (m, label) => h('button', { class: f.mode === m ? 'on' : '', onclick: () => { f.mode = m; if (m === 'limit') f.order = null; render(); } }, label);
  const box = h('div', { class: 'card ex-form' },
    h('div', { class: 'ex-phead' }, h('h3', {}, 'Place order'), h('span', { class: 'pill' }, 'ESCROW')),
    h('div', { class: 'ex-sides' }, sideBtn('buy'), sideBtn('sell')),
    h('div', { class: 'ex-modes' }, modeBtn('limit', 'Limit'), modeBtn('market', 'Market')),
    h('div', { class: 'ex-avail' }, h('span', { class: 'muted' }, 'Available'),
      h('span', {}, bal == null ? '—' : `${fmtBase(give, bal)} `, h('small', { class: 'muted' }, LABEL(give)),
        h('button', { class: 'ex-plus', title: `Receive ${LABEL(give)}`, onclick: () => { S.view = 'wallet'; S.panel = null; render(); showReceive(give); } }, '+'))));

  if (f.mode === 'market') {
    const opp = (S.escrowOrders || []).filter(o => o.market === S.market && o.type === (buy ? 'ask' : 'bid'))
      .filter(o => !myEscrow().some(x => x.id === o.id)).sort((a, b) => (buy ? a.price - b.price : b.price - a.price)).slice(0, 6);
    const pick = (f.order && opp.find(o => o.id === f.order.id)) || opp[0];
    if (!pick) {
      box.append(h('p', { class: 'muted small ex-note' }, `There are no orders to ${buy ? 'buy from' : 'sell to'} right now. Switch to Limit to post your own; it will sit in the book until someone takes it.`));
      return box;
    }
    box.append(h('label', {}, `Pick an order · ${buy ? 'cheapest first' : 'best bid first'}`),
      h('div', { class: 'ex-picks' }, opp.map(o => h('button', { class: 'ex-pick' + (o.id === pick.id ? ' on' : ''), onclick: () => { f.order = o; render(); } },
        h('b', {}, `${fmtUnits(base, o.base_amount)} ${LABEL(base)}`), h('span', { class: buy ? 'down' : 'up' }, `@ ${nice(o.price)}`)))));
    const pay = buy ? pick.quote_amount : pick.base_amount, payCoin = give, gets = buy ? pick.base_amount : pick.quote_amount;
    const tb = pick.fee_bps?.taker || 0, net = tb ? (BigInt(gets) * BigInt(10_000 - tb)) / 10_000n : BigInt(gets);
    box.append(h('div', { class: 'ex-sum' },
      h('div', {}, h('span', { class: 'muted' }, 'You pay'), h('b', {}, `${fmtUnits(payCoin, pay)} ${LABEL(payCoin)}`)),
      h('div', {}, h('span', { class: 'muted' }, 'You get'), h('b', {}, `${fmtUnits(get, net)} ${LABEL(get)}`)),
      h('div', {}, h('span', { class: 'muted' }, 'Price'), h('span', {}, `${nice(pick.price)} ${LABEL(quote)}`)),
      h('div', {}, h('span', { class: 'muted' }, 'Trading fee'), h('span', {}, tb ? `${tb / 100}% · ${fmtUnits(get, BigInt(gets) - net)} ${LABEL(get)}` : 'none')),
      h('div', {}, h('span', { class: 'muted' }, 'Expires'), h('span', {}, timeLeft(pick.expires)))),
      err, h('button', { class: `btn big ex-go ${f.side}`, onclick: () => { err.textContent = ''; try { confirmEscrowTake(pick); } catch (e) { err.textContent = e.message; } } },
        `${buy ? 'Buy' : 'Sell'} ${fmtUnits(base, pick.base_amount)} ${LABEL(base)}`),
      h('p', { class: 'muted small ex-note' }, 'Escrow orders fill whole. You pay the escrow, and it sends your coins once your payment confirms (about an hour when you pay in SHBC).'));
    return box;
  }

  if (!f.price) { const k = S.tickers?.[S.market]; const p = buy ? (k?.best_ask ?? k?.last) : (k?.best_bid ?? k?.last); if (p) f.price = String(p); }
  const price = h('input', { class: 'inp', inputmode: 'decimal', value: f.price, placeholder: '0' });
  const amount = h('input', { class: 'inp', inputmode: 'decimal', value: f.amount, placeholder: '0' });
  const value = h('b', {}), fee = h('span', {});
  const upd = () => {
    f.price = price.value.trim(); f.amount = amount.value.trim();
    const a = Number(f.amount), p = Number(f.price), ok = a > 0 && p > 0;
    value.textContent = ok ? `${nice(a * p)} ${LABEL(quote)}` : '—';
    const getAmt = buy ? a : a * p;
    fee.textContent = !ok ? '—' : bps ? `${nice(getAmt * bps / 10_000)} ${LABEL(get)} · ${bps / 100}%` : 'none';
  };
  price.oninput = upd; amount.oninput = upd; upd();
  const pct = n => h('button', { class: 'ex-pct', disabled: avail == null || null, onclick: () => {
    const p = Number(price.value);
    const a = buy ? (p > 0 ? avail * n / 100 / p : 0) : avail * n / 100;
    amount.value = a > 0 ? String(Number(a.toFixed(Math.min(8, Math.round(Math.log10(UNITS[base])))))) : ''; upd();
  } }, `${n}%`);
  const hours = h('select', { class: 'inp' }, [6, 24, 72, 168].map(n => h('option', { value: n, selected: n === Number(f.hours) }, n < 48 ? `${n} hours` : `${n / 24} days`)));
  hours.onchange = () => { f.hours = Number(hours.value); };
  const go = h('button', { class: `btn big ex-go ${f.side}` }, `${buy ? 'Buy' : 'Sell'} ${LABEL(base)}`);
  go.onclick = () => {
    err.textContent = '';
    try {
      const a = Number(amount.value), p = Number(price.value);
      if (!(p > 0)) throw new Error('Enter a limit price');
      if (!(a > 0)) throw new Error('Enter an amount');
      const ga = toUnits(give, buy ? a * p : a), gm = toUnits(get, buy ? a : a * p);
      reviewEscrowOrder(give, ga, get, gm, Number(hours.value));
    } catch (e) { err.textContent = e.message; }
  };
  box.append(
    h('label', {}, 'Limit price'), h('div', { class: 'ex-inp' }, price, h('span', {}, LABEL(quote))),
    h('label', {}, 'Amount'), h('div', { class: 'ex-inp' }, amount, h('span', {}, LABEL(base))),
    h('div', { class: 'ex-pcts' }, [25, 50, 75, 100].map(pct)),
    h('div', { class: 'ex-sum' },
      h('div', {}, h('span', { class: 'muted' }, 'Order value'), value),
      h('div', {}, h('span', { class: 'muted' }, 'Trading fee'), fee),
      h('div', {}, h('span', { class: 'muted' }, 'Valid for'), hours)),
    err, go,
    h('p', { class: 'muted small ex-note' }, `Your wallet sends the ${LABEL(give)} to the escrow; the order is listed once it confirms. Cancel any time before someone pays.`));
  return box;
}

/** One row for an escrow order or take made from this wallet: pair, side, price, amount, status, actions. */
function exTradeRow(x) {
  const give = x.kind === 'order' ? (x.give || (x.side === 0 ? 'shbc' : x.coin)) : x.deposit.coin;
  const get = x.kind === 'order' ? (x.get || (x.side === 0 ? x.coin : 'shbc')) : x.receive;
  const ga = x.kind === 'order' ? (x.giveAmt || (give === 'shbc' ? x.shbc : x.other)) : x.deposit.amount;
  const gm = x.kind === 'order' ? (x.getAmt || (get === 'shbc' ? x.shbc : x.other)) : x.receiveAmt;
  if (!give || !get || !COIN_INFO[give] || !COIN_INFO[get]) return null;
  const m = marketOf(give, get), sell = m.base === give;
  const bAmt = sell ? ga : gm, qAmt = sell ? gm : ga;
  const price = (Number(qAmt) / UNITS[m.quote]) / (Number(bAmt) / UNITS[m.base]);
  const [st, help] = ESCROW_STATUS[x.status] || [x.status, ''];
  const acts = [];
  if (!x.paid && x.status === 'funding') acts.push(h('button', { class: 'btn small', onclick: e => busy(e.target, async () => { await payEscrow(x); render(); }) }, 'Send deposit'));
  if (x.kind === 'order' && ['funding', 'open'].includes(x.status))
    acts.push(h('button', { class: 'btn small sell', onclick: e => busy(e.target, async () => { await ej(`/orders/${x.id}/cancel`, { token: x.token }); toast('Cancelled: your coins are on their way back.'); refreshEscrow(); }) }, 'Cancel'));
  return h('tr', {},
    h('td', { class: 'muted' }, new Date(x.created).toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })),
    h('td', {}, h('button', { class: 'linkbtn', onclick: () => pickMarket(m.id) }, `${LABEL(m.base)}/${LABEL(m.quote)}`)),
    h('td', { class: sell ? 'down' : 'up' }, `${sell ? 'Sell' : 'Buy'}${x.kind === 'take' ? ' · taker' : ''}`),
    h('td', {}, nice(price)), h('td', {}, fmtUnits(m.base, bAmt)), h('td', {}, `${fmtUnits(m.quote, qAmt)} ${LABEL(m.quote)}`),
    h('td', {}, h('span', { class: `status st-${x.status}`, title: help }, st)), h('td', {}, ...acts));
}

/** Open orders, order history and filled trades from this wallet, every market. */
function exMine() {
  const tab = S.exTab || 'open';
  const all = myEscrow();
  const OPEN = ['funding', 'open', 'reserved', 'paying', 'cancelling'];
  const sets = {
    open: all.filter(x => OPEN.includes(x.status)),
    history: all.filter(x => x.kind === 'order' && !OPEN.includes(x.status)),
    trades: all.filter(x => (x.kind === 'order' && x.status === 'done') || (x.kind === 'take' && ['paid', 'paying'].includes(x.status))),
  };
  const rows = sets[tab].slice(0, 100).map(exTradeRow).filter(Boolean);
  const t = (id, label) => h('button', { class: tab === id ? 'on' : '', onclick: () => { S.exTab = id; render(); } }, label,
    id === 'open' ? h('span', { class: 'ex-count' }, String(sets.open.length)) : null);
  const empty = { open: 'No open orders. Orders you place, and orders you are paying for, show up here.', history: 'Orders you placed that have closed show up here.', trades: 'Your filled trades show up here.' }[tab];
  return h('div', { class: 'card ex-mine' },
    h('div', { class: 'ex-tabs' }, t('open', 'Open orders'), t('history', 'Order history'), t('trades', 'My trades'), h('span', { class: 'ex-tabs-gap' }), clearButton('escrow')),
    rows.length ? h('div', { class: 'table-wrap' }, h('table', { class: 'book ex-table' },
      h('tr', {}, ['Time', 'Pair', 'Side', 'Price', 'Amount', 'Total', 'Status', ''].map(c => h('th', {}, c))), rows))
      : h('p', { class: 'muted small ex-none' }, empty));
}

/** The latest filled trades in this market. */
function exRecent(base, quote) {
  const tr = (S.mtrades?.[S.market] || []).slice(0, 30);
  return h('div', { class: 'card ex-recent' },
    h('div', { class: 'ex-phead' }, h('h3', {}, 'Recent trades')),
    h('div', { class: 'ex-cols muted small' }, h('span', {}, `Price (${LABEL(quote)})`), h('span', {}, `Amount (${LABEL(base)})`), h('span', {}, 'Time')),
    tr.length ? tr.map(t => h('div', { class: 'ex-trow' }, h('span', { class: t.side === 'buy' ? 'up' : 'down' }, nice(t.price)),
      h('span', {}, fmtUnits(base, t.base_amount)), h('span', { class: 'muted' }, new Date(t.time * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' }))))
      : h('p', { class: 'muted small ex-none' }, 'No trades yet.'));
}

/** What this wallet holds of the two coins (and the gas coin a token needs). */
function exBalances(base, quote) {
  const list = [...new Set([base, quote, GAS_COIN[base], GAS_COIN[quote]].filter(Boolean))];
  return h('div', { class: 'card ex-bal' },
    h('div', { class: 'ex-phead' }, h('h3', {}, 'Your balances'), h('button', { class: 'linkbtn', onclick: () => { S.view = 'wallet'; S.panel = null; render(); } }, 'Wallet ↗')),
    list.map(c => {
      const v = valueUsd(c);
      return h('div', { class: 'ex-balrow' }, coinIcon(c, 28), h('div', {}, h('b', {}, NAMES[c]), h('small', { class: 'muted' }, LABEL(c) + (GAS_COIN[base] === c || GAS_COIN[quote] === c ? ' · network fees' : ''))),
        h('div', { class: 'ex-balamt' }, h('b', {}, S.balances[c] == null ? (S.errors[c] ? '!' : '…') : fmtBase(c, S.balances[c])), h('small', { class: 'muted' }, v != null ? usd(v) : '')));
    }));
}

/** Everything else the old Trade page had: USD prices, the SHBC estimate, atomic swaps, swap history, activity, links. */
function exMore(base, quote) {
  const cfg = settings(), open = openPairs(cfg);
  const wrap = h('div', { class: 'ex-more' });
  wrap.append(h('details', { class: 'advanced', open: !!S.infoOpen, ontoggle: ev => { S.infoOpen = ev.target.open; } },
    h('summary', {}, 'Market info: USD prices and how the SHBC price is estimated'), marketCard()));
  const sc = base === 'shbc' ? quote : quote === 'shbc' ? base : null;
  if (sc && open.includes(sc) && tradable(sc, cfg)) wrap.append(atomicSwaps(sc));
  wrap.append(mySwapsCard());
  if (S.logs.length) wrap.append(card(h('h3', {}, 'Activity'), h('ul', { class: 'log' }, S.logs.slice(0, 12).map(l => h('li', {}, h('time', {}, new Date(l.t).toLocaleTimeString()), ' ', l.m)))));
  wrap.append(h('p', { class: 'muted small' }, 'Escrow trades settle by themselves a few minutes after both sides pay, so you can close the wallet. ',
    'Prefer not to trust anyone with your coins? SHBC pairs also have atomic swaps (your wallet has to stay open while a swap runs). ',
    h('a', { href: 'https://shbeebcoin.com/trade', target: '_blank', rel: 'noopener' }, 'Public order book'), ' · ',
    h('a', { href: 'https://shbeebcoin.com/api', target: '_blank', rel: 'noopener' }, 'API'), ' · ',
    h('a', { href: '#', onclick: e => { e.preventDefault(); S.view = 'settings'; S.settingsFocus = 'api'; render(); } }, 'Your API keys')));
  return wrap;
}

/** Atomic swaps: SHBC against a chain with a swap contract (trustless; the wallet stays open while a swap runs). */
function atomicSwaps(c) {
  S.pair = c;
  const mine = hex.encode(S.wallets.shbc.account.pub);
  const book = S.offers.filter(o => o.chain === c && o.expires > Date.now() / 1000);
  const price = o => Number(o.other) / UNITS[c] / (Number(o.shbc) / 1e8);
  const asks = book.filter(o => o.side === 0).sort((a, b) => price(a) - price(b));
  const bids = book.filter(o => o.side === 1).sort((a, b) => price(b) - price(a));
  const table = (list, side) => {
    if (!list.length) return h('p', { class: 'muted small' }, side === 0 ? 'Nobody is selling SHBC for ' + SYMBOL[c] + ' right now.' : 'Nobody is buying SHBC with ' + SYMBOL[c] + ' right now.');
    return h('table', { class: 'book' }, h('tr', {}, h('th', {}, 'SHBC'), h('th', {}, `Price (${SYMBOL[c]} per SHBC)`), h('th', {}, `Total ${SYMBOL[c]}`), h('th', {}, 'Expires'), h('th', {})),
      list.map(o => {
        const own = o.maker_pub === mine;
        const btn = own ? h('span', { class: 'pill' }, 'yours') : o.pending_takes ? h('span', { class: 'pill' }, 'being taken')
          : h('button', { class: 'btn small ' + (side === 0 ? 'buy' : 'sell'), onclick: () => confirmTake(o) }, side === 0 ? 'Buy' : 'Sell');
        const pu = S.prices[c]?.usd;
        return h('tr', {}, h('td', {}, fmtUnits('shbc', o.shbc)),
          h('td', {}, Number(price(o).toPrecision(6)).toLocaleString('en-US', { maximumFractionDigits: 10 }), pu ? h('div', { class: 'muted small' }, `≈ ${usd(price(o) * pu)}`) : null),
          h('td', {}, fmtUnits(c, o.other), pu ? h('div', { class: 'muted small' }, `≈ ${usd(Number(o.other) / UNITS[c] * pu)}`) : null),
          h('td', {}, timeLeft(o.expires)), h('td', {}, btn));
      }));
  };
  const n = book.length;
  return h('details', { class: 'advanced', open: !!S.advOpen, ontoggle: ev => { S.advOpen = ev.target.open; } },
    h('summary', {}, `Advanced: atomic swaps${n ? ` (${n} open offer${n === 1 ? '' : 's'})` : ''}`),
    h('p', { class: 'muted small' }, 'Atomic swaps: both sides lock their coins with the same secret, so either both payments happen or everyone gets their coins back. Nobody holds your coins and there are no fees beyond network fees, but your wallet must stay open from the moment someone takes your offer until the swap finishes.'),
    h('div', { class: 'two' },
      card(h('h3', {}, 'People selling SHBC'), h('p', { class: 'muted small' }, `You pay ${SYMBOL[c]}, you get SHBC.`), table(asks, 0)),
      card(h('h3', {}, 'People buying SHBC'), h('p', { class: 'muted small' }, `You pay SHBC, you get ${SYMBOL[c]}.`), table(bids, 1))),
    S.offersError ? h('div', { class: 'err' }, 'Could not load offers: ' + S.offersError) : null,
    makeOfferCard(c));
}

/** Market prices: what each coin is worth in USD, and SHBC's best ask / bid on every open pair. */
function marketCard() {
  const rows = openPairs().map(c => {
    const p = S.prices[c], b = shbcBook(c), pu = p?.usd;
    const fmtP = x => x == null ? '—' : `${Number(x.toPrecision(5)).toLocaleString('en-US', { maximumFractionDigits: 10 })} ${SYMBOL[c]}` + (pu ? ` (${usd(x * pu)})` : '');
    return h('tr', { class: S.pair === c ? 'on' : '' },
      h('td', {}, h('b', {}, PAIR_LABEL(c))),
      h('td', {}, pu ? usd(pu) : '—', p?.change != null ? h('span', { class: p.change >= 0 ? 'up' : 'down' }, ` ${p.change >= 0 ? '+' : ''}${p.change.toFixed(1)}%`) : null),
      h('td', {}, fmtP(b.ask)), h('td', {}, fmtP(b.bid)));
  });
  const s = shbcUsd();
  return card(h('div', { class: 'head' }, h('h3', {}, 'Market prices'),
      h('span', { class: 'muted small' }, s ? `SHBC ≈ ${usd(s.usd)} (${s.why})` : 'SHBC price loads with the BTC price')),
    s ? priceDetails(s) : null,
    h('table', { class: 'book' }, h('tr', {}, h('th', {}, 'Coin'), h('th', {}, 'Price (USD, 24 h)'), h('th', {}, 'Cheapest SHBC for sale'), h('th', {}, 'Best bid for SHBC')), rows),
    h('p', { class: 'muted small' }, S.pricesAt ? `USD prices from CoinGecko, updated ${new Date(S.pricesAt).toLocaleTimeString()}. `
      : S.pricesError ? 'Could not load USD prices right now.' : 'Loading prices…'));
}

// ------------------------------------------------------------------ all offers
/** What the maker's own listed address/account holds of the coin it must lock, in base units, or null if unknown.
 *  A node-imported wallet may keep coins on other addresses too, so "not seen" is a caution, not proof. */
async function makerFunds(o) {
  const r = roles(o), coin = r.makerPays;
  if (coin === 'shbc' || coin === 'btc' || coin === 'ltc') {
    const w = S.wallets[coin], pub = hex.decode(coin === 'shbc' ? o.maker_pub : o.maker_other);
    if (pub.length !== 33) return null;
    const list = await w.backend.utxos(p2wpkhAddress(pub, w.net));
    return list.reduce((a, u) => a + BigInt(u.amount), 0n);
  }
  const addr = '0x' + o.maker_other;
  if (['eth', 'bnb', 'pol'].includes(coin)) return BigInt(await S.wallets[coin].provider.getBalance(addr)) / 1_000_000_000n;   // gwei
  if (coin === 'usdc' || coin === 'usdcpol') return BigInt(await S.wallets[coin].token.balanceOf(addr));
  return null;
}
async function refreshFunding() {
  const now = Date.now();
  S.funded = S.funded || {};
  await Promise.allSettled((S.offers || []).filter(o => !(S.funded[o.txid]?.at > now - 60_000)).map(async o => {
    const have = await makerFunds(o);
    const r = roles(o), need = BigInt(r.makerPays === 'shbc' ? o.shbc : o.other);
    S.funded[o.txid] = { at: now, ok: have == null ? null : have >= need };
  }));
  if (S.view === 'offers') softRender();
}

function offersView() {
  const f = S.offerFilter || (S.offerFilter = { coin: 'all', type: 'all', sort: 'price' });
  const open = openPairs(), now = Date.now() / 1000, mine = hex.encode(S.wallets.shbc.account.pub);
  const perShbc = o => Number(o.other) / UNITS[o.chain] / (Number(o.shbc) / 1e8);
  const usdPer = o => S.prices[o.chain]?.usd ? perShbc(o) * S.prices[o.chain].usd : null;
  let list = (S.offers || []).filter(o => o.expires > now && PAIRS.includes(o.chain))
    .filter(o => f.coin === 'all' || o.chain === f.coin)
    .filter(o => f.type === 'all' || (f.type === 'buy' ? o.side === 0 : o.side === 1));
  // best price: cheapest SHBC first among sellers (you buy), highest bid first among buyers (you sell); sellers first
  // (offers whose coin has no USD price go last on either side)
  const key = o => { const u = usdPer(o); return u == null ? Infinity : o.side === 0 ? u : -u; };
  const best = (a, b) => a.side - b.side || key(a) - key(b) || 0;
  const by = { price: best, size: (a, b) => Number(b.shbc) - Number(a.shbc),
    expires: (a, b) => a.expires - b.expires }[f.sort];
  list = list.sort(by);
  const set = patch => { Object.assign(f, patch); render(); };
  const seg = (key, opts) => h('div', { class: 'tabs small-tabs', role: 'group' }, opts.map(([v, label]) =>
    h('button', { class: 'tab' + (f[key] === v ? ' on' : ''), 'aria-pressed': f[key] === v ? 'true' : 'false', onclick: () => set({ [key]: v }) }, label)));
  const coinOpts = [['all', 'All coins'], ...[...new Set([...open, ...(S.offers || []).map(o => o.chain).filter(c => PAIRS.includes(c))])].map(c => [c, PAIR_LABEL(c)])];
  const wrap = h('div', { class: 'view' }, h('div', { class: 'head' }, h('h1', {}, 'Offers'),
    h('button', { class: 'btn', onclick: e => busy(e.target, async () => { await refreshOffers(); await refreshFunding(); }) }, 'Refresh')));
  wrap.append(h('p', { class: 'muted' }, 'Every open offer on the exchange. Pick a coin and whether you want to buy or sell SHBC.'));
  if (S.panel) wrap.append(S.panel);
  const sortSel = h('select', { class: 'inp', 'aria-label': 'Sort by', onchange: e => set({ sort: e.target.value }) },
    [['price', 'Best price first'], ['size', 'Largest first'], ['expires', 'Expiring soonest']].map(([v, l]) => h('option', { value: v, selected: f.sort === v || null }, l)));
  wrap.append(card(
    h('div', { class: 'filters' }, h('span', { class: 'muted small' }, 'Coin'), seg('coin', coinOpts)),
    h('div', { class: 'filters' }, h('span', { class: 'muted small' }, 'I want to'),
      seg('type', [['all', 'Buy or sell'], ['buy', 'Buy SHBC'], ['sell', 'Sell SHBC']]), sortSel),
    !list.length ? h('p', { class: 'muted' }, S.offersError ? 'Could not load offers: ' + S.offersError : 'No offers match. Try another coin, or make one on the Exchange tab.')
      : h('div', { class: 'table-wrap' }, h('table', { class: 'book offers' },
        h('tr', {}, h('th', {}, 'Offer'), h('th', {}, 'SHBC'), h('th', {}, 'Price per SHBC'), h('th', {}, 'Total'), h('th', {}, 'Expires'), h('th', {}, 'Funds'), h('th', {})),
        list.map(o => {
          const sell = o.side === 0, c = o.chain, u = usdPer(o), fund = S.funded?.[o.txid];
          const own = o.maker_pub === mine, can = tradable(c);
          const btn = own ? h('span', { class: 'pill' }, 'yours') : o.pending_takes ? h('span', { class: 'pill' }, 'being taken')
            : !can ? h('span', { class: 'pill' }, 'not open here') :
            h('button', { class: 'btn small ' + (sell ? 'buy' : 'sell'), onclick: () => confirmTake(o) }, sell ? 'Buy' : 'Sell');
          return h('tr', {},
            h('td', {}, h('b', {}, sell ? 'Selling SHBC' : 'Buying SHBC'), h('div', { class: 'muted small' }, `for ${PAIR_LABEL(c)}`)),
            h('td', {}, fmtUnits('shbc', o.shbc)),
            h('td', {}, `${Number(perShbc(o).toPrecision(6)).toLocaleString('en-US', { maximumFractionDigits: 10 })} ${SYMBOL[c]}`,
              u != null ? h('div', { class: 'muted small' }, `≈ ${usd(u)}`) : null),
            h('td', {}, `${fmtUnits(c, o.other)} ${SYMBOL[c]}`, S.prices[c]?.usd ? h('div', { class: 'muted small' }, `≈ ${usd(Number(o.other) / UNITS[c] * S.prices[c].usd)}`) : null),
            h('td', {}, timeLeft(o.expires)),
            h('td', {}, fund?.ok === true ? h('span', { class: 'pill ok', title: 'The maker’s listed address holds enough to lock its side' }, 'seen')
              : fund?.ok === false ? h('span', { class: 'pill warn', title: 'The maker’s listed address does not hold enough right now. It may keep coins elsewhere; if it never locks, your coins come back after 24 hours.' }, 'not seen')
              : h('span', { class: 'muted small' }, '…')),
            h('td', {}, btn));
        }))),
    h('p', { class: 'muted small' }, `${list.length} offer${list.length === 1 ? '' : 's'}. “Funds” checks whether the maker’s listed address holds what it must lock. `,
      'Either way you can’t lose your coins: you lock first under a secret only your wallet knows, and if the maker never locks its side, yours come back after 24 hours.')));
  wrap.append(mySwapsCard());
  return wrap;
}

// ------------------------------------------------------------------ SHBC price chart
const SVGNS = 'http://www.w3.org/2000/svg';
function svg(tag, attrs = {}, ...kids) {
  const el = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs)) if (v != null) el.setAttribute(k, v);
  for (const c of kids.flat(Infinity)) if (c != null) el.append(c.nodeType ? c : document.createTextNode(String(c)));
  return el;
}
/** The market price's last 24 hours (USD): change from the first hour, and the high and low of the hourly line. */
function dayStats(now) {
  const bars = (S.day?.bars || []).filter(Boolean);
  if (!bars.length) return null;
  const v = [...bars.map(b => b.usd), now];
  return { change: (now / bars[0].usd - 1) * 100, high: Math.max(...v), low: Math.min(...v) };
}
async function refreshDay() {
  try { S.day = await S.wallets.shbc.backend.priceHistory('24h'); } catch { /* the header falls back to '—' */ }
}
async function refreshHistory() {
  await refreshDay();
  const r = S.histRange || '24h';
  try {
    const d = await S.wallets.shbc.backend.priceHistory(r);
    if ((S.histRange || '24h') === r) { S.hist = d; S.histError = null; }
  } catch (e) { S.histError = e.message; }
  // redraw only the chart card: a full redraw waits while the order form has input, which left the chart on "Loading…"
  const card = S.view === 'exchange' && document.querySelector('.ex-chart');
  if (card) card.replaceWith(exChart());
  else if (S.view === 'exchange') softRender();
}
const tickLabel = (t, step) => {
  const d = new Date(t * 1000);
  if (step < 60) return d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', second: '2-digit' });
  if (step < 86400 / 2) return d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  if (step < 30 * 86400) return d.toLocaleDateString([], { month: 'short', day: 'numeric' });
  return d.toLocaleDateString([], { month: 'short', year: 'numeric' });
};

/** How the SHBC estimate was worked out: each kind of evidence, its weight, and the book's bounds. */
function priceDetails(e) {
  const pct = x => `${Math.round(x * 100)}%`;
  return h('details', { class: 'price-why', open: !!S.priceOpen, ontoggle: ev => { S.priceOpen = ev.target.open; } },
    h('summary', {}, `How SHBC’s price is estimated · ${e.confidence} confidence`),
    h('table', { class: 'book' },
      h('tr', {}, h('th', {}, 'Evidence'), h('th', {}, 'Says'), h('th', {}, 'Weight'), h('th', {}, 'From')),
      e.parts.map(p => h('tr', {}, h('td', {}, h('b', {}, p.name)), h('td', {}, usd(p.usd)), h('td', {}, pct(p.share)), h('td', { class: 'muted' }, p.detail)))),
    h('p', { class: 'muted small' },
      'Each kind of evidence counts by how sure it is: recent, larger trades count most (a trade’s weight halves every 3 days), ',
      'a book with both buyers and sellers adds the size-weighted price between them, and the cost of mining a coin is a loose anchor. ',
      e.bounds.ceiling || e.bounds.floor ? `The book bounds it${e.bounds.floor ? `: someone buys at ${usd(e.bounds.floor)}` : ''}${e.bounds.ceiling ? `${e.bounds.floor ? ' and' : ':'} SHBC sells for ${usd(e.bounds.ceiling)}` : ''}${e.bounds.clamped ? ', so the estimate was moved inside that range' : ''}. ` : '',
      'Offers under $5 are ignored. This is an estimate, not a quote: the range is where the price likely is (80%).'));
}

function timeLeft(t) {
  const s = t - Date.now() / 1000;
  if (s <= 0) return 'expired';
  if (s < 3600) return `${Math.floor(s / 60)} min`;
  if (s < 86400 * 2) return `${Math.floor(s / 3600)} h`;
  return `${Math.floor(s / 86400)} days`;
}

function makeOfferCard(c) {
  const side = h('select', { class: 'inp' }, h('option', { value: '0' }, 'Sell SHBC'), h('option', { value: '1' }, 'Buy SHBC'));
  const shbc = h('input', { class: 'inp', placeholder: 'SHBC amount', inputmode: 'decimal' });
  const other = h('input', { class: 'inp', placeholder: `${SYMBOL[c]} amount`, inputmode: 'decimal' });
  const hours = h('select', { class: 'inp' }, [6, 24, 72, 168].map(n => h('option', { value: n, selected: n === 24 }, n < 48 ? `${n} hours` : `${n / 24} days`)));
  const priceEl = h('div', { class: 'muted small' }, '');
  const err = h('div', { class: 'err' });
  const upd = () => {
    const a = Number(shbc.value), b = Number(other.value), pu = S.prices[c]?.usd;
    priceEl.textContent = a > 0 && b > 0 ? `Price: ${(b / a).toPrecision(6)} ${SYMBOL[c]} per SHBC${pu ? ` (≈ ${usd(b / a * pu)} per SHBC, ${usd(b * pu)} total)` : ''}` : '';
  };
  shbc.oninput = other.oninput = upd;
  const go = h('button', { class: 'btn primary' }, 'Review offer');
  go.onclick = () => {
    err.textContent = '';
    try {
      const s = Number(side.value), a = toUnits('shbc', shbc.value), b = toUnits(c, other.value);
      if (!(a > 0n) || !(b > 0n)) throw new Error('Enter both amounts');
      const pays = s === 0 ? 'shbc' : c;
      const have = S.balances[pays];
      const needBase = pays === 'shbc' ? a : EVM_NATIVE.includes(pays) ? b * 1_000_000_000n : b;   // gwei -> wei
      if (have != null && needBase > have) throw new Error(`You need ${fmtUnits(pays, pays === 'shbc' ? a : b)} ${SYMBOL[pays]} available to make this offer`);
      const post = h('button', { class: 'btn primary' }, 'Post offer');
      post.onclick = () => busy(post, async () => {
        await S.engine.makeOffer({ side: s, chain: c, shbc: a, other: b, hours: Number(hours.value) });
        toast('Offer posted. It appears in the book after the next Shbeeb block.');
        S.panel = null; render(); refreshOffers();
      });
      setPanel(card(h('h2', {}, 'Confirm offer'),
        h('div', { class: 'big-amt' }, s === 0 ? `Sell ${fmtUnits('shbc', a)} SHBC for ${fmtUnits(c, b)} ${SYMBOL[c]}` : `Buy ${fmtUnits('shbc', a)} SHBC for ${fmtUnits(c, b)} ${SYMBOL[c]}`),
        h('ul', { class: 'explain' },
          h('li', {}, 'Posting costs a small SHBC network fee plus a 0.00001 SHBC ticket that comes back to you.'),
          h('li', {}, `When someone takes it, they lock their ${SYMBOL[s === 0 ? c : 'shbc']} first. Your wallet then locks your ${SYMBOL[pays]} for 8 hours and finishes the swap by itself.`),
          h('li', {}, 'Keep the wallet open (this page or the desktop app) while the offer is up, or nobody can complete it.'),
          h('li', {}, 'You can cancel any time before someone takes it.')),
        h('div', { class: 'row' }, h('button', { class: 'btn', onclick: () => setPanel(null) }, 'Back'), post)));
    } catch (e) { err.textContent = e.message; }
  };
  return card(h('h3', {}, 'Make an offer'),
    h('div', { class: 'form4' }, side, shbc, h('span', { class: 'for' }, 'for'), other),
    h('div', { class: 'row' }, h('label', {}, 'Valid for'), hours, priceEl), err, go);
}

function confirmTake(o) {
  const c = o.chain, r = roles(o);
  const pay = r.takerPays, get = r.takerGets;
  const payAmt = pay === 'shbc' ? o.shbc : o.other, getAmt = get === 'shbc' ? o.shbc : o.other;
  const go = h('button', { class: 'btn primary' }, `Lock ${fmtUnits(pay, payAmt)} ${SYMBOL[pay]} and trade`);
  go.onclick = () => busy(go, async () => {
    await S.engine.take(o);
    toast('Your side is locked. The wallet finishes the swap when the maker answers.');
    S.panel = null; render(); refreshOffers();
  });
  setPanel(card(h('h2', {}, 'Confirm trade'),
    h('div', { class: 'big-amt' }, `Pay ${fmtUnits(pay, payAmt)} ${SYMBOL[pay]} → get ${fmtUnits(get, getAmt)} ${SYMBOL[get]}`),
    h('ul', { class: 'explain' },
      h('li', {}, `Your ${SYMBOL[pay]} goes into a lock that only the maker can open, and only by revealing the key to theirs.`),
      h('li', {}, `The maker then has about 8 hours to lock ${fmtUnits(get, getAmt)} ${SYMBOL[get]} for you. Your wallet checks and claims it automatically.`),
      h('li', {}, `If the maker never answers, your ${SYMBOL[pay]} comes back after 24 hours (your wallet does this for you).`),
      h('li', {}, 'Keep the wallet open until the swap shows Complete.')),
    h('div', { class: 'row' }, h('button', { class: 'btn', onclick: () => setPanel(null) }, 'Back'), go)));
}

// ------------------------------------------------------------------ clearing finished trades
const CLEARABLE_SWAP = ['refunded', 'expired', 'cancelled'];        // nothing locked any more
const CLEARABLE_ESCROW = ['refunded', 'expired'];                   // cancelled orders end as refunded
/** A copy of trade records with every secret and private key taken out. */
const scrub = x => JSON.parse(JSON.stringify(x, (k, v) => (/secret|priv|preimage/i.test(k) ? undefined : v)));
function clearButton(kind) {
  const swaps = kind === 'swaps' ? S.engine.swaps().filter(s => CLEARABLE_SWAP.includes(s.status)) : [];
  const esc = kind === 'escrow' ? myEscrow().filter(x => CLEARABLE_ESCROW.includes(x.status)) : [];
  const n = swaps.length + esc.length;
  if (!n) return null;
  const clear = () => {
    if (kind === 'swaps') S.engine.forget(swaps.map(s => s.id));
    else { const ids = new Set(esc.map(x => x.id)); saveEscrow(myEscrow().filter(x => !ids.has(x.id))); }
    setPanel(null); toast(`Cleared ${n} trade${n === 1 ? '' : 's'}`);
  };
  const save = () => {
    const record = { wallet: 'Shbeeb Wallet', saved: new Date().toISOString(), network: settings().network,
      escrow_api: kind === 'escrow' ? escrowApi() : undefined, kind: kind === 'escrow' ? 'escrow trades' : 'atomic swaps',
      trades: scrub(kind === 'escrow' ? esc : swaps) };
    const a = h('a', { href: URL.createObjectURL(new Blob([JSON.stringify(record, null, 2)], { type: 'application/json' })),
      download: `shbeeb-trades-${kind}-${new Date().toISOString().slice(0, 10)}.json` });
    document.body.append(a); a.click(); a.remove();
  };
  return h('button', { class: 'btn small', onclick: () => setPanel(card(
    h('div', { class: 'head' }, h('h2', {}, 'Clear expired and cancelled trades?'), h('button', { class: 'x', onclick: () => setPanel(null) }, '×')),
    h('p', {}, `This removes ${n} finished trade${n === 1 ? '' : 's'} from your list on this device. It doesn’t move or touch any coins, and trades still in progress or completed stay listed.`),
    h('p', { class: 'warn-text' }, 'Save a copy first. If you ever need to contact support about one of these trades, the trade IDs, deposit addresses and transaction IDs in that file are your proof of what happened. Once cleared, this wallet can’t show them again.'),
    h('div', { class: 'row' },
      h('button', { class: 'btn', onclick: () => setPanel(null) }, 'Keep them'),
      h('button', { class: 'btn', onclick: clear }, 'Clear without a copy'),
      h('button', { class: 'btn primary', onclick: () => { save(); clear(); } }, 'Save a copy and clear')))) }, `Clear expired & cancelled (${n})`);
}

function mySwapsCard() {
  const list = [...S.engine.swaps()].sort((a, b) => (b.updated || b.created) - (a.updated || a.created));
  if (!list.length) return card(h('h3', {}, 'My atomic swaps'), h('p', { class: 'muted small' }, 'Atomic swap offers you post and swaps you take show up here.'));
  return card(h('div', { class: 'head' }, h('h3', {}, 'My atomic swaps'), clearButton('swaps')), h('div', { class: 'swaps' }, list.map(s => {
    const o = s.offer, c = o.chain;
    const sell = (s.role === 'maker') === (o.side === 0);
    const [label, help] = STATUS[s.status] || [s.status, ''];
    return h('div', { class: 'swap' },
      h('div', {}, h('b', {}, `${sell ? 'Sell' : 'Buy'} ${fmtUnits('shbc', o.shbc)} SHBC`), ` for ${fmtUnits(c, o.other)} ${SYMBOL[c]}`,
        h('div', { class: 'muted small' }, `${s.role === 'maker' ? 'Your offer' : 'You took an offer'} · ${new Date((s.created || 0) * 1000).toLocaleString()}`)),
      h('div', {}, h('span', { class: `status st-${s.status}`, title: help }, label), h('div', { class: 'muted small' }, help)),
      s.role === 'maker' && s.status === 'open'
        ? h('button', { class: 'btn small', onclick: e => busy(e.target, async () => { await S.engine.cancel(s.id); toast('Offer cancelled'); render(); }) }, 'Cancel') : h('span'));
  })));
}

// ------------------------------------------------------------------ settings view
// ------------------------------------------------------------------ API keys for trading bots (ESCROW.md)
const keysKey = () => `${S.wallets.shbc.account.address}.apikeys`;
function apiKeysCard() {
  const keys = store.get(keysKey()) || [];
  const label = h('input', { class: 'inp', placeholder: 'Name, e.g. my market-making bot', maxlength: 60 });
  const make = h('button', { class: 'btn primary' }, 'Create API key');
  make.onclick = () => busy(make, async () => {
    const addresses = Object.fromEntries((S.escrowCoins || COINS).filter(c => S.wallets[c]).map(c => [c, addrOf(c)]));
    const r = await ej('/keys', { label: label.value.trim() || 'API key', addresses });
    store.set(keysKey(), [{ id: r.account.id, label: r.account.label, created: Date.now(), key: r.key }, ...keys]);
    showKey(r.key);
  });
  const rows = keys.map(k => h('div', { class: 'swap' },
    h('div', {}, h('b', {}, k.label), h('div', { class: 'muted small mono' }, `shbk_${k.id}_••••  · ${new Date(k.created).toLocaleDateString()}${k.revoked ? ' · revoked' : ''}`)),
    k.revoked ? null : h('button', { class: 'btn small', onclick: () => showKey(k.key) }, 'Show'),
    k.revoked ? null : h('button', { class: 'btn small danger', onclick: e => busy(e.target, async () => {
      if (!confirm(`Revoke "${k.label}"? Bots using it stop working at once. Orders it placed stay open (cancel them first if you want).`)) return;
      await ej('/me/revoke', {}, k.key);
      store.set(keysKey(), keys.map(x => (x.id === k.id ? { ...x, revoked: Date.now() } : x)));
      toast('Key revoked'); render();
    }) }, 'Revoke')));
  return card(h('h3', { id: 'api' }, 'API keys (automatic trading)'),
    h('p', { class: 'muted small' }, 'An API key lets your own program trade through the escrow: read every order book, place and cancel orders, and take orders, with payouts going to this wallet\'s addresses. ',
      'The key cannot move your coins: your program sends each deposit itself. Treat it like a password anyway: anyone with it can place or cancel orders in your name. ',
      h('a', { href: 'https://shbeebcoin.com/api#trading', target: '_blank', rel: 'noopener' }, 'API docs')),
    rows.length ? h('div', {}, ...rows) : null,
    h('div', { class: 'form4' }, label, make));
}
function showKey(key) {
  const api = escrowApi();
  const ex = `curl -H "Authorization: Bearer ${key}" ${api}/me\n\ncurl ${api}/book?market=ltc/btc\n\ncurl -X POST -H "Authorization: Bearer ${key}" -H "Content-Type: application/json" \\\n  -d '{"give":"ltc","give_amount":"100000000","get":"btc","get_amount":"120000","hours":24}' ${api}/orders`;
  setPanel(card(h('div', { class: 'head' }, h('h2', {}, 'Your API key'), h('button', { class: 'x', onclick: () => setPanel(null) }, '×')),
    h('p', { class: 'warn-text' }, 'Keep it secret. It is saved on this device so you can see it again here.'),
    h('div', { class: 'row' }, h('code', { class: 'mono addr' }, key), h('button', { class: 'btn', onclick: () => copy(key, 'Key copied') }, 'Copy')),
    h('p', { class: 'muted small' }, 'Try it:'), h('pre', { class: 'mono small code' }, ex),
    h('p', { class: 'muted small' }, 'Amounts are whole numbers in each coin\'s smallest unit (satoshis; gwei for ETH/BNB/POL; lamports; sun; 6-decimal units for USDT/USDC). A new order answers with a deposit address and amount: send exactly that, and the order is listed once it confirms.')));
}

// ------------------------------------------------------------------ wSHBC: wrapped Shbeeb Coin on Base (WRAPPED.md)
const BASE_CHAIN = { chainId: '0x2105', chainName: 'Base', nativeCurrency: { name: 'Ether', symbol: 'ETH', decimals: 18 },
  rpcUrls: ['https://mainnet.base.org'], blockExplorerUrls: ['https://basescan.org'] };
// The local test stack (dev/bridge-dev.mjs) runs a stand-in for Base as chain 31337, so MetaMask never mixes its test
// coins up with real Base.
const baseChain = () => settings().network !== 'regtest' ? BASE_CHAIN
  : { chainId: '0x7a69', chainName: 'Shbeeb local test (Base stand-in)', nativeCurrency: BASE_CHAIN.nativeCurrency, rpcUrls: [rpcUrls(settings().baseRpc)[0]] };
const WRAP_VIDEO = 'https://youtu.be/lvxP6NMkOqA';
const WSHBC_IMAGE = `${COIN_SITE}/wallet/wshbc.svg`;
const bridgeApi = () => { const c = settings(); return c.bridgeApi || c.shbcApi.replace(/\/+$/, '') + '/api/b'; };
const shbcExplorer = a => `${settings().shbcApi.replace(/\/+$/, '')}/address/${a}`;
async function bridgeGet(p) {
  const r = await fetch(bridgeApi() + p);
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || `bridge server ${r.status}`);
  return j;
}
/** Bridge status, and the deposits/unwraps of the Base address wSHBC goes to (getting its deposit address). */
async function refreshBridge() {
  try { S.bridge = await bridgeGet('/info'); S.bridgeError = null; } catch (e) { S.bridgeError = e.message; }
  const to = wrapTarget();
  if (to && settings().contracts.wshbc) {
    try { S.bridgeMine = await bridgeGet('/deposit/' + to); S.bridgeMineError = null; } catch (e) { S.bridgeMineError = e.message; }
  }
  if (S.view === 'wrap' || S.publicWrap) softRender();
}
/** Where wrapped coins go: an address the user picked (e.g. MetaMask), else this wallet's own Base address. */
const wrapTarget = () => S.wrapTo || S.wallets?.base.address || null;
const wshbcAddress = () => settings().contracts.wshbc || null;
const confWait = n => (n >= 25 ? 'about an hour' : `about ${Math.max(2, n * 2)} minutes`);       // 2-minute SHBC blocks

// Every wallet extension wants to be window.ethereum, and only one gets it, so ask for MetaMask by name (EIP-6963).
const announced = [];
globalThis.addEventListener?.('eip6963:announceProvider', e => announced.push(e.detail));
globalThis.dispatchEvent?.(new Event('eip6963:requestProvider'));
const OPEN_MM = 'Approve it in MetaMask…';
async function metaMask() {
  globalThis.dispatchEvent(new Event('eip6963:requestProvider'));           // answered at once by wallets that loaded late
  const eth = announced.find(d => /^io\.metamask/.test(d?.info?.rdns))?.provider
    || globalThis.ethereum?.providers?.find(p => p.isMetaMask) || globalThis.ethereum;
  if (!eth) throw new Error('MetaMask was not found in this browser. Install it, or add the token by hand with the details shown.');
  const ask = async (method, params) => {
    try { return await eth.request({ method, params }); }
    catch (e) {
      if (e.code === 4001) throw new Error('Cancelled in MetaMask');
      if (e.code === -32002) throw new Error('MetaMask is already waiting for your answer. Open it from the toolbar (the fox), then try again.');
      throw e;
    }
  };
  await ask('eth_requestAccounts', []);
  const want = baseChain().chainId;
  if (await ask('eth_chainId', []) !== want) {
    try { await ask('wallet_switchEthereumChain', [{ chainId: want }]); }
    catch (e) {
      if (e.code === 4902 || e.data?.originalError?.code === 4902) await ask('wallet_addEthereumChain', [baseChain()]);
      else throw e;
    }
  }
  return eth;
}
/** The desktop app has no browser extensions, so everything that needs MetaMask is done on the web wallet. */
const webForMetaMask = () => h('a', { class: 'btn', href: `${COIN_SITE}/wallet/`, target: '_blank', rel: 'noopener' }, 'Open the web wallet for MetaMask ↗');
async function addToMetaMask() {
  const address = wshbcAddress();
  if (!address) throw new Error('wSHBC is not launched yet');
  const eth = await metaMask();
  const ok = await eth.request({ method: 'wallet_watchAsset', params: { type: 'ERC20', options: { address, symbol: 'wSHBC', decimals: 8, image: WSHBC_IMAGE } } });
  toast(ok ? 'wSHBC added to MetaMask' : 'MetaMask did not add it');
}
async function useMetaMaskAddress() {
  const eth = await metaMask();
  const [a] = await eth.request({ method: 'eth_requestAccounts' });
  if (!a) throw new Error('MetaMask gave no address');
  await pickWrapTo(a);
}
/** The user chose where wSHBC goes: always redraw, even with something typed in the form (softRender would wait). */
async function pickWrapTo(a) {
  S.wrapTo = a; S.bridgeMine = null;
  await refreshBridge();
  render();
  toast(a ? `wSHBC will go to ${a.slice(0, 6)}…${a.slice(-4)}` : 'wSHBC will go to this wallet');
}

const DEPOSIT_STATUS = { confirming: 'Confirming', mint: 'Minting soon', minting: 'Minting', minted: 'Done',
  'held-small': 'Held: below the minimum, returned by hand', 'held-large': 'Held: above the limit, the team mints it by hand',
  'held-mint-failed': 'Held: the team is checking it' };
const UNWRAP_STATUS = { pay: 'Paying soon', sending: 'Sent, confirming', paid: 'Done', 'held-address': 'Held: not a valid SHBC address, the team returns it',
  'held-large': 'Held: above the automatic limit, the team pays it by hand', 'held-small': 'Held: below the fee' };

function wrapView() {
  const add = (el, ...kids) => el.append(...kids.flat().filter(k => k != null && k !== false));   // native append prints null
  if (!S.bridgeAsked) { S.bridgeAsked = true; refreshBridge(); S.timers.push(setInterval(refreshBridge, 30_000)); }
  const b = S.bridge, addr = wshbcAddress(), unlocked = !!S.wallets;
  const net = settings().network, shbcNet = SHBC_NETS[net] || SHBC_NETS.main;
  const sh = n => n == null ? '–' : fmtBase('shbc', n);
  const wrap = h('div', { class: 'view' }, h('div', { class: 'head' }, h('h1', {}, 'Wrapped SHBC (wSHBC)'),
    unlocked ? h('button', { class: 'btn', onclick: e => busy(e.target, async () => { await refreshBridge(); await refreshBalances(); }) }, 'Refresh')
      : h('button', { class: 'btn', onclick: () => { S.publicWrap = false; render(); } }, 'Back')));
  wrap.append(h('p', { class: 'muted' }, 'wSHBC is Shbeeb Coin as a token on Base, so it works in MetaMask and other Ethereum wallets and can be traded on Base exchanges. 1 wSHBC is always backed by 1 SHBC held by the bridge, and you can turn it back into SHBC at any time.'));

  // ---- how-to video: a plain link, because the wallet page loads nothing from other sites
  wrap.append(h('div', { class: 'card video-card' }, h('span', { class: 'play', 'aria-hidden': 'true' }, '\u25B6'),
    h('div', {}, h('h3', {}, 'New here? Watch how it works'), h('p', { class: 'muted small' }, 'How to wrap, add wSHBC to MetaMask, and unwrap. Under 3 minutes, on YouTube.')),
    h('a', { class: 'btn', href: WRAP_VIDEO, target: '_blank', rel: 'noopener' }, 'Watch the video \u2197')));

  // ---- the token: contract address, network, Add to MetaMask
  const kv = (k, v) => h('div', { class: 'kv' }, h('span', { class: 'muted' }, k), h('span', {}, v));
  wrap.append(card(h('h3', {}, 'Token details'),
    addr ? kv('Contract address', h('span', { class: 'mono addr-inline' }, addr, ' ', h('button', { class: 'linkbtn', onclick: () => copy(addr, 'Contract address copied') }, 'Copy'),
      ' ', h('a', { href: `https://basescan.org/token/${addr}`, target: '_blank', rel: 'noopener' }, 'BaseScan ↗')))
      : kv('Contract address', h('b', {}, 'Not launched yet. It appears here once the contract is live.')),
    kv('Network', settings().network === 'regtest' ? 'Local test chain standing in for Base (chain ID 31337)' : 'Base (chain ID 8453)'), kv('Symbol', 'wSHBC'), kv('Decimals', '8 (same as SHBC)'),
    DESKTOP ? h('div', { class: 'row' }, webForMetaMask()) : h('div', { class: 'row' }, h('button', { class: 'btn primary', disabled: !addr, onclick: e => busy(e.target, addToMetaMask, OPEN_MM) },
      h('img', { src: 'data:image/svg+xml;utf8,' + encodeURIComponent(MM_FOX), width: 18, height: 18, alt: '', class: 'mm' }), ' Add wSHBC to MetaMask')),
    DESKTOP ? h('p', { class: 'muted small' }, 'MetaMask lives in your browser, so adding wSHBC to it is done on the web wallet: open it there, choose “Wrapped SHBC” and press “Add wSHBC to MetaMask”. You don’t need to sign in. Or add a custom token on Base with the contract address above.')
      : h('p', { class: 'muted small' }, 'MetaMask asks you to connect, then to add the token. If no window opens, click the fox in your browser’s toolbar. Other wallets: add a custom token on Base with the contract address above.')));

  // ---- the backing, read live from both chains by the bridge
  if (b) {
    const held = BigInt(b.reserve.total), out = BigInt(b.supply) + BigInt(b.reserve.owed), ok = held >= out;
    wrap.append(card(h('h3', {}, 'Backing'),
      kv('wSHBC in circulation', `${sh(b.supply)} wSHBC`),
      kv('SHBC held by the bridge', h('span', {}, `${sh(b.reserve.total)} SHBC (`,
        h('a', { href: shbcExplorer(b.hotAddress), target: '_blank', rel: 'noopener' }, `hot ${sh(b.reserve.hot)}`),
        b.coldAddress ? [' + ', h('a', { href: shbcExplorer(b.coldAddress), target: '_blank', rel: 'noopener' }, `cold ${sh(b.reserve.cold)}`)] : null, ')')),
      BigInt(b.reserve.owed) > 0n ? kv('Being paid out', `${sh(b.reserve.owed)} SHBC`) : null,
      h('p', { class: ok ? 'ok-text' : 'warn-text' }, ok ? 'Fully backed.' : 'Not fully backed right now: wrapping and unwrapping are paused until the team fixes it.'),
      b.paused ? h('p', { class: 'warn-text' }, 'Wrapping and unwrapping are paused. Holding and sending wSHBC still work.') : null,
      h('p', { class: 'muted small' }, 'The cold address needs 2 of 3 keys to move coins. Big amounts are kept there; the hot wallet pays unwraps.')));
  } else if (S.bridgeError && addr) wrap.append(card(h('p', { class: 'err' }, `Could not reach the bridge: ${S.bridgeError}`)));

  // ---- wrap
  const to = wrapTarget();
  const mine = S.bridgeMine && S.bridgeMine.evm?.toLowerCase() === to?.toLowerCase() ? S.bridgeMine : null;
  const fee = b ? BigInt(b.wrapFee) : null, min = b ? BigInt(b.minWrap) : null, max = b ? BigInt(b.maxWrap) : null;
  const wrapCard = card(h('h3', {}, 'Wrap: SHBC → wSHBC'));
  const toInp = h('input', { class: 'inp mono', placeholder: '0x… Base address (MetaMask)', value: S.wrapTo || '', spellcheck: 'false', autocapitalize: 'off' });
  add(wrapCard, h('label', {}, 'wSHBC goes to'),
    unlocked && !S.wrapTo ? h('p', {}, 'Your Base address in this wallet ', h('span', { class: 'mono' }, S.wallets.base.address), '.') : null,
    h('div', { class: 'row' }, toInp,
      h('button', { class: 'btn', onclick: e => busy(e.target, async () => {
        const v = toInp.value.trim();
        if (v && !isAddress(v)) throw new Error('That is not a Base (0x…) address');
        await pickWrapTo(v || null);
      }) }, unlocked ? 'Use this address' : 'Show my deposit address'),
      DESKTOP ? null : h('button', { class: 'btn', onclick: e => busy(e.target, useMetaMaskAddress, OPEN_MM) }, 'Use MetaMask'),
      unlocked && S.wrapTo ? h('button', { class: 'linkbtn', onclick: e => busy(e.target, () => pickWrapTo(null)) }, 'Use this wallet') : null));
  if (!addr) add(wrapCard, h('p', { class: 'muted' }, 'Deposit addresses appear here once wSHBC is launched.'));
  else if (to && mine?.deposit) {
    const depAddr = mine.deposit;
    const qr = h('div', { class: 'qr small-qr' });
    QRCode.toString(depAddr, { type: 'svg', margin: 1, errorCorrectionLevel: 'M' }).then(svg => { qr.innerHTML = svg; });
    add(wrapCard, h('div', { class: 'receive' }, qr, h('div', {},
      h('label', {}, 'Your SHBC deposit address'), h('div', { class: 'addr' }, depAddr),
      h('p', { class: 'muted small' }, `Any SHBC sent here becomes wSHBC at ${to.slice(0, 6)}…${to.slice(-4)} after ${b?.wrapConf ?? 30} confirmations (${confWait(b?.wrapConf ?? 30)}). This address is yours for good: use it again any time.`),
      b ? h('p', { class: 'muted small' }, `Fee ${sh(fee)} SHBC per deposit (pays the Base network fee). Minimum ${sh(min)}, maximum ${sh(max)} SHBC per deposit.`) : null,
      h('button', { class: 'btn', onclick: () => copy(depAddr, 'Deposit address copied') }, 'Copy address'))));
    if (unlocked) {
      const amt = h('input', { class: 'inp', placeholder: 'Amount of SHBC', inputmode: 'decimal', value: S.wrapAmt || '' });
      const note = h('div', { class: 'muted small' });
      amt.oninput = () => { S.wrapAmt = amt.value; try { const v = toBase('shbc', amt.value); note.textContent = fee != null && v > fee ? `You get ${fmtBase('shbc', v - fee)} wSHBC.` : ''; } catch { note.textContent = ''; } };
      const go = h('button', { class: 'btn primary' }, 'Wrap from this wallet');
      go.onclick = () => busy(go, async () => {
        const v = toBase('shbc', amt.value);
        if (min != null && v < min) throw new Error(`The minimum is ${sh(min)} SHBC`);
        if (max != null && v > max) throw new Error(`The maximum per deposit is ${sh(max)} SHBC`);
        if (S.balances.shbc != null && v > S.balances.shbc) throw new Error('That is more SHBC than you have');
        if (!confirm(`Send ${fmtBase('shbc', v)} SHBC to the bridge? You get ${fmtBase('shbc', v - (fee ?? 0n))} wSHBC on Base in ${confWait(b?.wrapConf ?? 30)}.`)) return;
        const t = await S.wallets.shbc.send(depAddr, v);
        toast(`Sent. Transaction ${t.txid.slice(0, 16)}…`);
        amt.value = S.wrapAmt = ''; setTimeout(() => { refreshBalances(); refreshBridge(); }, 4000);
      });
      add(wrapCard, h('label', {}, `Wrap from this wallet (you have ${S.balances.shbc != null ? fmtBase('shbc', S.balances.shbc) : '…'} SHBC)`), h('div', { class: 'row' }, amt, go), note);
    }
    if (mine.deposits?.length) add(wrapCard, h('h4', {}, 'Your wraps'), h('table', { class: 'tbl' }, h('tr', {}, h('th', {}, 'SHBC'), h('th', {}, 'Status'), h('th', {}, '')),
      mine.deposits.slice(0, 20).map(d => h('tr', {}, h('td', {}, fmtBase('shbc', d.amount)),
        h('td', {}, d.status === 'confirming' ? `Confirming (${Math.max(0, d.confs)}/${b?.wrapConf ?? 30})` : DEPOSIT_STATUS[d.status] || d.status, d.wait ? h('div', { class: 'muted small' }, d.wait) : null),
        h('td', {}, d.mintTx ? h('a', { href: `https://basescan.org/tx/${d.mintTx}`, target: '_blank', rel: 'noopener' }, 'Base tx ↗') : '')))));
  } else if (S.bridgeMineError) add(wrapCard, h('p', { class: 'err' }, S.bridgeMineError));
  else if (to) add(wrapCard, h('p', { class: 'muted' }, 'Loading your deposit address…'));
  wrap.append(wrapCard);

  // ---- unwrap
  const ufee = b ? BigInt(b.unwrapFee) : null, umin = b ? BigInt(b.minUnwrap) : null, umax = b ? BigInt(b.maxAutoUnwrap) : null;
  const uamt = h('input', { class: 'inp', placeholder: 'Amount of wSHBC', inputmode: 'decimal' });
  const uto = h('input', { class: 'inp mono', placeholder: 'shb1… Shbeeb Coin address', value: unlocked ? S.wallets.shbc.account.address : '', spellcheck: 'false', autocapitalize: 'off' });
  const unote = h('div', { class: 'muted small' });
  uamt.oninput = () => { try { const v = toBase('wshbc', uamt.value); unote.textContent = ufee != null && v > ufee ? `You get ${fmtBase('shbc', v - ufee)} SHBC.` : ''; } catch { unote.textContent = ''; } };
  const doUnwrap = async useMM => {
    const v = toBase('wshbc', uamt.value), dest = uto.value.trim();
    if (!validAddress(dest, shbcNet)) throw new Error('That is not a valid Shbeeb Coin address');
    if (umin != null && v < umin) throw new Error(`The minimum is ${sh(umin)} wSHBC`);
    let signer;
    if (useMM) signer = await new BrowserProvider(await metaMask()).getSigner();
    else {
      if (S.balances.wshbc != null && v > S.balances.wshbc) throw new Error('That is more wSHBC than you have');
      if (S.balances.base === 0n) throw new Error('Unwrapping needs a little ETH on Base for the network fee, and you have none');
      signer = S.wallets.wshbc.signer;
    }
    if (umax != null && v > umax && !confirm(`Unwraps above ${sh(umax)} wSHBC are paid by hand by the team (can take a day). Continue?`)) return;
    if (!confirm(`Unwrap ${fmtBase('wshbc', v)} wSHBC? It is burned now, and ${fmtBase('shbc', v - (ufee ?? 0n))} SHBC is sent to ${dest} in a few minutes.`)) return;
    const c = new Contract(addr, WSHBC_ABI, signer);
    const tx = await c.unwrap(v, dest);
    toast(`Unwrap sent. Base transaction ${tx.hash.slice(0, 14)}…`);
    uamt.value = '';
    await tx.wait(1).catch(() => {});
    setTimeout(() => { refreshBalances(); refreshBridge(); }, 3000);
  };
  const ubtn = h('button', { class: 'btn primary', disabled: !addr || !unlocked }, 'Unwrap from this wallet');
  ubtn.onclick = () => busy(ubtn, () => doUnwrap(false));
  const umm = h('button', { class: 'btn', disabled: !addr }, 'Unwrap with MetaMask');
  umm.onclick = () => busy(umm, () => doUnwrap(true));
  wrap.append(card(h('h3', {}, 'Unwrap: wSHBC → SHBC'),
    unlocked ? h('p', { class: 'muted small' }, `You have ${S.balances.wshbc != null ? fmtBase('wshbc', S.balances.wshbc) : '…'} wSHBC and ${S.balances.base != null ? fmtBase('base', S.balances.base, 6) : '…'} ETH on Base (for the fee).`) : null,
    h('label', {}, 'Amount'), uamt, unote, h('label', {}, 'Send the SHBC to'), uto,
    b ? h('p', { class: 'muted small' }, `Fee ${sh(ufee)} SHBC per unwrap (pays the SHBC network fee), minimum ${sh(umin)} wSHBC. You also pay a small Base network fee in ETH (usually under one cent).`) : null,
    h('div', { class: 'row' }, ubtn, DESKTOP ? webForMetaMask() : umm),
    mine?.unwraps?.length ? [h('h4', {}, 'Your unwraps'), h('table', { class: 'tbl' }, h('tr', {}, h('th', {}, 'wSHBC'), h('th', {}, 'To'), h('th', {}, 'Status')),
      mine.unwraps.slice(0, 20).map(u => h('tr', {}, h('td', {}, fmtBase('wshbc', u.amount)), h('td', { class: 'mono' }, `${u.addr.slice(0, 10)}…`),
        h('td', {}, UNWRAP_STATUS[u.status] || u.status, u.txid ? [' ', h('a', { href: `${settings().shbcApi.replace(/\/+$/, '')}/tx/${u.txid}`, target: '_blank', rel: 'noopener' }, 'SHBC tx ↗')] : null))))] : null));

  // ---- how to
  wrap.append(card(h('h3', {}, 'How to wrap and unwrap'),
    h('h4', {}, 'Wrap SHBC into wSHBC'),
    h('ol', {},
      h('li', {}, 'Pick where the wSHBC should go: this wallet\u2019s Base address, or your MetaMask address (' + (DESKTOP ? 'copy it from MetaMask and paste it' : 'press “Use MetaMask”') + ').'),
      h('li', {}, 'You get your own SHBC deposit address. Send SHBC to it, from this wallet (“Wrap from this wallet”) or from any SHBC wallet or node.'),
      h('li', {}, `After ${b?.wrapConf ?? 30} SHBC confirmations (${confWait(b?.wrapConf ?? 30)}) the bridge sends wSHBC to your Base address: the amount minus the ${fee != null ? sh(fee) : ''} SHBC fee.`),
      h('li', {}, DESKTOP ? 'To see it in MetaMask, open the web wallet and press “Add wSHBC to MetaMask”.' : 'Press “Add wSHBC to MetaMask” to see it there.')),
    h('h4', {}, 'Unwrap wSHBC back into SHBC'),
    h('ol', {},
      h('li', {}, 'You need a little ETH on Base for the network fee (a few cents covers many unwraps).'),
      h('li', {}, 'Enter the amount and your SHBC address, then press “Unwrap from this wallet” or, for coins in MetaMask, “Unwrap with MetaMask”' + (DESKTOP ? ' on the web wallet' : '') + '. The wSHBC is burned right away.'),
      h('li', {}, `About a minute later the bridge sends the SHBC (minus the ${ufee != null ? sh(ufee) : ''} SHBC fee) to your address.`)),
    h('p', { class: 'muted small' }, 'Without this page: on BaseScan, open the contract, Write Contract, “unwrap”, and enter the amount in units (1 wSHBC = 100000000) and your SHBC address.'),
    h('h4', {}, 'What to know'),
    h('ul', {},
      h('li', {}, 'wSHBC is custodial: the SHBC behind it is held by the bridge, run by the Shbeeb team. The backing above is read live from both chains, and the bridge pauses itself if it ever doesn\u2019t add up.'),
      h('li', {}, 'Only send SHBC to your deposit address, and only send wSHBC on the Base network.'),
      h('li', {}, 'Big wraps and unwraps are handled by hand by the team, which can take up to a day.'))));
  return wrap;
}
function wrapLink() {
  return h('button', { class: 'link', onclick: () => { S.publicWrap = true; render(); } }, 'Wrapped SHBC (wSHBC): contract address, MetaMask, how to wrap');
}
const MM_FOX = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><path fill="#E2761B" d="M29 3 17.6 11.4l2.1-5z"/><path fill="#E4761B" d="m3 3 11.3 8.5-2-5zM24.9 22.4l-3 4.6 6.5 1.8 1.9-6.3zM1.7 22.5l1.8 6.3L10 27l-3-4.6z"/><path fill="#E4761B" d="m9.6 14.6-1.8 2.7 6.4.3-.2-6.9zM22.4 14.6l-4.5-4-.1 7 6.4-.3zM10 27l3.9-1.9-3.4-2.6zM18.1 25.1 22 27l-.5-4.5z"/><path fill="#F6851B" d="m22 27-3.9-1.9.3 2.5v1.1zM10 27l3.6 1.7v-1.1l.3-2.5z"/><path fill="#763D16" d="m13.6 20.9-3.2-1 2.3-1zM18.4 20.9l.9-2 2.3 1z"/><path fill="#CD6116" d="m10 27 .6-4.6-3.6.1zM21.4 22.4l.6 4.6 3-4.5zM24.2 17.3l-6.4.3.6 3.3.9-2 2.3 1zM10.4 19.9l2.3-1 .9 2 .6-3.3-6.4-.3z"/><path fill="#E4751F" d="m7.8 17.3 2.7 5.3-.1-2.7zM21.6 19.9l-.1 2.7 2.7-5.3zM14.2 17.6l-.6 3.3.7 3.9.2-5.2zM17.8 17.6l-.4 2 .2 5.2.8-3.9z"/></svg>';

function settingsView() {
  const cfg = settings();
  const field = (key, label, help) => {
    const i = h('input', { class: 'inp mono', value: key.includes('.') ? cfg.contracts[key.split('.')[1]] : cfg[key], 'data-k': key, spellcheck: 'false' });
    return h('div', { class: 'field' }, h('label', {}, label), i, help ? h('small', { class: 'muted' }, help) : null);
  };
  const fields = [
    field('shbcApi', 'Shbeeb Coin server', 'A Shbeeb Coin seed site (it serves /api/w/).'),
    field('btcApi', 'Bitcoin server', 'An Esplora API such as mempool.space/api.'),
    field('ltcApi', 'Litecoin server', 'An Esplora API such as litecoinspace.org/api.'),
    field('ethRpc', 'Ethereum RPC'), field('polRpc', 'Polygon RPC'), field('bnbRpc', 'BNB Smart Chain RPC'),
    field('solRpc', 'Solana RPC'), field('baseRpc', 'Base RPC'),
    field('contracts.wshbc', 'wSHBC token contract on Base'), field('bridgeApi', 'wSHBC bridge server', 'Blank: the Shbeeb Coin server\u2019s /api/b.'),
    field('contracts.eth', 'ShbeebSwap contract on Ethereum'), field('contracts.bnb', 'ShbeebSwap contract on BNB Smart Chain'),
    field('contracts.pol', 'ShbeebSwap contract on Polygon'),
    field('contracts.usdcpol', 'ShbeebTokenSwap contract on Polygon (USDC swaps)'), field('contracts.usdc', 'ShbeebTokenSwap contract on Ethereum (USDC swaps)'),
    field('priceApi', 'Price server', 'CoinGecko API, used only to show USD values.'),
  ];
  const save = h('button', { class: 'btn primary', onclick: () => {
    const next = { ...(store.get('settings') || {}), contracts: { ...cfg.contracts } };
    for (const i of document.querySelectorAll('[data-k]')) {
      const k = i.dataset.k, v = i.value.trim();
      if (k.includes('.')) next.contracts[k.split('.')[1]] = v; else next[k] = v || DEFAULTS[k];
    }
    store.set('settings', next);
    connect(S.secret); toast('Saved'); render(); refreshBalances(); refreshOffers();
  } }, 'Save');
  const reveal = h('button', { class: 'btn', onclick: () => {
    const pw = prompt('Type your password to show the recovery phrase');
    if (pw == null) return;
    decryptPhrase(store.get('vault'), pw).then(p => setPanel(card(h('div', { class: 'head' }, h('h2', {}, 'Recovery phrase'), h('button', { class: 'x', onclick: () => setPanel(null) }, '×')),
      h('p', { class: 'warn-text' }, 'Never share these words. Anyone who has them can take your coins.'),
      h('ol', { class: 'words' }, unpack(p).phrase.split(' ').map(w => h('li', {}, w)))))).catch(() => toast('Wrong password', true));
  } }, 'Show recovery phrase');
  const remove = h('button', { class: 'btn danger', onclick: () => {
    if (!confirm('Remove this wallet from this device? Make sure you have your recovery phrase written down, or the coins are lost for good.')) return;
    store.del('vault'); lock();
  } }, 'Remove wallet from this device');
  const wrap = h('div', { class: 'view' }, h('div', { class: 'head' }, h('h1', {}, 'Settings')));
  if (S.panel) wrap.append(S.panel);
  wrap.append(
    card(h('h3', {}, 'Security'), h('div', { class: 'row' }, reveal, remove),
      h('p', { class: 'muted small' }, 'Your recovery phrase is stored encrypted on this device only. Swap secrets for trades in progress are kept here too, so do not clear this site\'s data while a trade is running.')),
    apiKeysCard(),
    shbcSourceCard(),
    card(h('h3', {}, 'Servers'), h('div', { class: 'fields' }, fields), save),
    card(h('h3', {}, 'About'), h('p', { class: 'muted small' }, `Shbeeb Wallet ${DESKTOP ? 'desktop' : 'web'} · network ${cfg.network}. Open source, in contrib/shbeeb/wallet of the Shbeeb Coin repository.`)));
  return wrap;
}

// ------------------------------------------------------------------ SHBC keys from the user's own node wallet
async function saveSecret(next, password) {
  await decryptPhrase(store.get('vault'), password);            // checks the password
  const text = next.shbcKey ? JSON.stringify(next) : next.phrase;
  store.set('vault', await encryptSecret(text, password));
  connect(text); S.panel = null; render(); refreshBalances(); refreshOffers();
}

function shbcSourceCard() {
  const w = S.wallets.shbc, node = S.shbcSource === 'node';
  const useNode = h('button', { class: 'btn primary' }, node ? 'Re-import from my node' : 'Use my Shbeeb Coin node wallet');
  useNode.onclick = () => busy(useNode, startNodeImport);
  const back = node ? h('button', { class: 'btn', onclick: () => {
    const pw = prompt('Type your password to switch SHBC back to your recovery-phrase address');
    if (pw != null) saveSecret({ phrase: unpack(S.secret).phrase }, pw).then(() => toast('Using your recovery-phrase address')).catch(() => toast('Wrong password', true));
  } }, 'Use my recovery-phrase address instead') : null;
  return card(h('h3', {}, 'Your Shbeeb Coin address'),
    h('div', { class: 'addr' }, w.account.address),
    h('p', { class: 'muted small' }, node
      ? `This is the very first address of your node wallet (${w.account.path || 'm/84h/0h/0h/0/0'}). The wallet also holds the coins on the next ${NODE_KEYS} receive and change addresses of that wallet, and new coins and change come here.`
      : 'Made from your recovery phrase. If you already have SHBC in a Shbeeb Coin node wallet (from mining or training), you can use that wallet’s keys instead: its very first address becomes yours here and all its coins show up.'),
    h('div', { class: 'row' }, useNode, back));
}

/** Desktop: read the key chain from the node on this computer (asking for the node wallet's password if it has one).
 *  Browser: paste the output of listdescriptors. */
async function startNodeImport() {
  if (!globalThis.shbeebDesktop?.nodeWalletKey) return pasteNodeKey();
  const r = await globalThis.shbeebDesktop.nodeWalletKey();
  if (r.locked) return askNodePassword(r.wallet);
  if (r.error) throw new Error(r.error);
  confirmNodeImport(r.desc, r.wallet, r.extra || []);
}

function askNodePassword(walletName, msg = '') {
  const pw = h('input', { class: 'inp', type: 'password', placeholder: `Password of the node wallet “${walletName}”` });
  const err = h('div', { class: 'err' }, msg);
  const go = h('button', { class: 'btn primary' }, 'Unlock and continue');
  go.onclick = () => busy(go, async () => {
    const r = await globalThis.shbeebDesktop.nodeWalletKey(pw.value);
    pw.value = '';
    if (r.locked) return askNodePassword(walletName, r.error || 'That is not the password of your node wallet.');
    if (r.error) throw new Error(r.error);
    confirmNodeImport(r.desc, r.wallet, r.extra || []);
  });
  pw.addEventListener('keydown', e => { if (e.key === 'Enter') go.click(); });
  setPanel(card(h('h2', {}, 'Unlock your node wallet'),
    h('p', { class: 'muted' }, `Your node wallet “${walletName}” is protected with a password. Type it to let this app read its keys once; the node locks the wallet again right after, and this app doesn't keep the password. (This is the node wallet's password, not this app's.)`),
    pw, err, h('div', { class: 'row' }, h('button', { class: 'btn', onclick: () => setPanel(null) }, 'Cancel'), go)));
  setTimeout(() => pw.focus());
}

function confirmNodeImport(desc, walletName, extra = []) {
  const net = SHBC_NETS[settings().network] || SHBC_NETS.main;
  let first;
  try { const { root, origin } = parseNodeKey(desc); first = nodeKeys(root, 0, 1, net, origin)[0]; } catch (e) { return toast(e.message, true); }
  const pw = h('input', { class: 'inp', type: 'password', placeholder: 'Your wallet password' });
  const go = h('button', { class: 'btn primary' }, 'Use this address');
  go.onclick = () => busy(go, async () => {
    try { await saveSecret({ phrase: unpack(S.secret).phrase, shbcKey: desc, shbcExtra: extra }, pw.value); toast('Your node wallet’s first address is now your SHBC address'); }
    catch (e) { if (/password/i.test(e.message)) toast('Wrong password', true); else throw e; }
  });
  setPanel(card(h('h2', {}, 'Use your node wallet'),
    h('p', { class: 'muted' }, walletName ? `From the node wallet “${walletName}” on this computer. Your SHBC address will be its very first address:` : 'Your SHBC address will be:'),
    h('div', { class: 'addr' }, first.address),
    h('p', { class: 'muted small' }, 'The key is stored encrypted with your password on this device, like your recovery phrase. Your node keeps working as before; both can spend the same coins, so avoid spending from both at the same moment. Coins the node keeps on Taproot addresses (shb1p…) stay in the node.'),
    pw, h('div', { class: 'row' }, h('button', { class: 'btn', onclick: () => setPanel(null) }, 'Cancel'), go)));
  setTimeout(() => pw.focus());
}

function pasteNodeKey() {
  const ta = h('textarea', { class: 'inp mono', rows: 5, placeholder: 'wpkh([…/84h/0h/0h]xprv…/0/*)#…', spellcheck: 'false', autocapitalize: 'off' });
  const err = h('div', { class: 'err' });
  setPanel(card(h('h2', {}, 'Use your node wallet'),
    h('p', { class: 'muted' }, 'In a terminal on the computer running your Shbeeb Coin node, run the command below and paste its output here. It contains your private keys: paste it only into this wallet, never anywhere else. (The desktop app does this for you.)'),
    h('p', { class: 'muted small' }, 'First list your node wallets, then use the name of the one with your coins (for example mac). Type the name as it is, without brackets or quotes.'),
    h('div', { class: 'addr' }, 'shbeeb-cli listwallets'),
    h('div', { class: 'addr' }, 'shbeeb-cli -rpcwallet=mac listdescriptors true'),
    ta, err,
    h('div', { class: 'row' }, h('button', { class: 'btn', onclick: () => setPanel(null) }, 'Cancel'),
      h('button', { class: 'btn primary', onclick: () => {
        try { const [first, ...rest] = parseNodeKeys(ta.value); ta.value = ''; confirmNodeImport(first.desc, null, rest.map(k => k.desc)); } catch (e) { err.textContent = e.message; }
      } }, 'Continue'))));
}

render();

// ------------------------------------------------------------------ escrow trades (ESCROW.md)
// The coin site holds both deposits and pays both sides, so nobody has to keep the wallet open. Tokens that cancel
// an order are kept here, per wallet, like swap secrets.
const ESCROW_STATUS = {
  funding: ['Waiting for the deposit', 'Your wallet sent the coins; the order is listed once they have enough confirmations (30 blocks for SHBC, about an hour).'],
  open: ['Listed', 'Your coins are held by the escrow. You can close the wallet: the trade completes without you.'],
  reserved: ['Someone is paying', 'A buyer has 60 minutes to pay. If they don’t, the order is listed again.'],
  paying: ['Paying out', 'Both sides are in; the escrow is sending the coins.'],
  done: ['Done', 'Both sides were paid.'],
  cancelling: ['Refunding', 'Your coins are on their way back.'],
  refunded: ['Refunded', 'The order closed and your coins were sent back.'],
  paid: ['Done', 'You were paid.'],
  expired: ['Timed out', 'Your payment didn’t arrive in time; anything you sent is returned.'],
};
const escrowApi = () => settings().shbcApi.replace(/\/+$/, '') + '/api/e';
async function ej(path, body, key) {
  const auth = key ? { Authorization: `Bearer ${key}` } : {};
  const r = await fetch(escrowApi() + path, body ? { method: 'POST', headers: { 'Content-Type': 'application/json', ...auth }, body: JSON.stringify(body) } : { headers: auth });
  const t = await r.json().catch(() => ({ error: `HTTP ${r.status}` }));
  if (!r.ok) throw new Error(t.error || `HTTP ${r.status}`);
  return t;
}
const escKey = () => `${S.wallets.shbc.account.address}.escrow`;
const myEscrow = () => store.get(escKey()) || [];
const saveEscrow = list => store.set(escKey(), list);
const updEscrow = (id, patch) => saveEscrow(myEscrow().map(x => (x.id === id ? { ...x, ...patch } : x)));
const ESCROW_FINAL = ['done', 'refunded', 'paid', 'expired'];

async function refreshEscrow() {
  if (!S.wallets) return;
  try { S.escrowOrders = (await ej('/orders')).orders; S.escrowError = null; }
  catch (e) { S.escrowError = e.message; }
  try { S.escrowMarkets = (await ej('/markets')).markets; } catch { /* older escrow server */ }
  try { S.etrades = (await ej('/trades?limit=1000')).trades; } catch { /* keep the last list */ }
  if (!S.escrowCoins) try {
    const list = (await ej('/coins')).coins;
    S.escrowCoins = list.map(c => c.coin).filter(c => COINS.includes(c));
    S.escrowFee = Object.fromEntries(list.map(c => [c.coin, c.trade_fee_bps || 0]));
  } catch { /* older server: SHBC/BTC/LTC */ }
  for (const x of myEscrow().filter(x => !ESCROW_FINAL.includes(x.status))) {
    try {
      const r = await ej(x.kind === 'order' ? `/orders/${x.id}` : `/takes/${x.id}`);
      updEscrow(x.id, { status: r.status, payouts: r.payouts || x.payouts });
    } catch { /* try again next time */ }
  }
  await refreshMarket();
  if (S.view === 'exchange') softRender();
}

/** Send this trade's deposit from the wallet (exact amount, in the coin's escrow unit; the network fee is on top). */
async function payEscrow(x) {
  const c = x.deposit.coin, units = BigInt(x.deposit.amount);
  const base = EVM_NATIVE.includes(c) ? units * 1_000_000_000n : units;        // ETH/BNB/POL: gwei -> wei
  const txid = await sendBase(c, x.deposit.address, base);
  updEscrow(x.id, { paid: txid });
  return { txid };
}

const addrOf = c => S.wallets[c].account?.address || S.wallets[c].address;
const nice = n => Number(Number(n).toPrecision(6)).toLocaleString('en-US', { maximumFractionDigits: 10 });

function reviewEscrowOrder(give, ga, get, gm, hours) {
  const ci = COIN_INFO[give], cg = COIN_INFO[get];
  if (Number(ga) / ci.unit < ci.min || Number(gm) / cg.unit < cg.min) throw new Error(`Minimums: ${ci.min} ${LABEL(give)}, ${cg.min} ${LABEL(get)}`);
  if (Number(ga) / ci.unit > ci.max || Number(gm) / cg.unit > cg.max) throw new Error(`Escrow limits per order: ${ci.max} ${LABEL(give)}, ${cg.max} ${LABEL(get)}`);
  const base = EVM_NATIVE.includes(give) ? ga * 1_000_000_000n : ga;
  if (S.balances[give] != null && base > S.balances[give]) throw new Error(`You need ${fmtUnits(give, ga)} ${LABEL(give)} available`);
  if (GAS_COIN[give] && S.balances[GAS_COIN[give]] === 0n) throw new Error(`Sending ${LABEL(give)} needs a little ${SYMBOL[GAS_COIN[give]]} for the network fee`);
  const m = marketOf(give, get), price = m.base === give ? (Number(gm) / cg.unit) / (Number(ga) / ci.unit) : (Number(ga) / ci.unit) / (Number(gm) / cg.unit);
  const post = h('button', { class: 'btn primary' }, `Send ${fmtUnits(give, ga)} ${LABEL(give)} to escrow`);
  post.onclick = () => busy(post, async () => {
    const r = await ej('/orders', { give, give_amount: String(ga), get, get_amount: String(gm), hours, payout: addrOf(get), refund: addrOf(give) });
    const x = { kind: 'order', id: r.id, token: r.token, give, get, giveAmt: String(ga), getAmt: String(gm), coin: give === 'shbc' ? get : give,
      deposit: r.deposit, status: r.status, created: Date.now() };
    saveEscrow([x, ...myEscrow()]);
    await payEscrow(x);
    toast('Sent to escrow. The order is listed once the deposit confirms; you can close the wallet.');
    S.panel = null; S.market = m.id; render(); refreshEscrow();
  });
  const fee = COIN_INFO[get].fee, bps = S.escrowFee?.[get] || 0;
  const net = bps ? (gm * BigInt(10_000 - bps)) / 10_000n : gm;
  setPanel(card(h('h2', {}, 'Confirm order'),
    h('div', { class: 'big-amt' }, `Give ${fmtUnits(give, ga)} ${LABEL(give)} → get ${fmtUnits(get, gm)} ${LABEL(get)}`),
    h('p', { class: 'muted' }, `${m.base === give ? 'Ask' : 'Bid'} on ${LABEL(m.base)} / ${LABEL(m.quote)} at ${nice(price)} ${LABEL(m.quote)} per ${LABEL(m.base)}.`),
    h('ul', { class: 'explain' },
      h('li', {}, `Your wallet sends ${fmtUnits(give, ga)} ${LABEL(give)} to the escrow now (plus the normal network fee).`),
      bps ? h('li', {}, `Trading fee ${bps / 100}%: you receive about ${fmtUnits(get, net)} ${LABEL(get)}.`) : null,
      h('li', {}, `When someone pays, the escrow sends you the ${LABEL(get)} (minus its network fee${fee ? `, ${fee} ${SYMBOL[get]} for token transfers` : ''}). You don’t need to keep the wallet open.`),
      h('li', {}, 'You can cancel while nobody is paying; your coins come back. Unsold orders are refunded when they expire.'),
      h('li', {}, 'The coin site holds your coins while the order is open: only use escrow for amounts you are comfortable with.')),
    h('div', { class: 'row' }, h('button', { class: 'btn', onclick: () => setPanel(null) }, 'Back'), post)));
}

function confirmEscrowTake(o) {
  const gives = o.get, gets = o.give;          // the taker pays what the maker wants
  const payAmt = o.get_amount, getAmt = o.give_amount, bps = o.fee_bps?.taker || 0;
  const netGet = bps ? (BigInt(getAmt) * BigInt(10_000 - bps)) / 10_000n : BigInt(getAmt);
  const go = h('button', { class: 'btn primary' }, `Pay ${fmtUnits(gives, payAmt)} ${LABEL(gives)}`);
  go.onclick = () => busy(go, async () => {
    const base = EVM_NATIVE.includes(gives) ? BigInt(payAmt) * 1_000_000_000n : BigInt(payAmt);
    if (S.balances[gives] != null && base > S.balances[gives]) throw new Error(`You need ${fmtUnits(gives, payAmt)} ${LABEL(gives)} available`);
    const r = await ej(`/orders/${o.id}/take`, { payout: addrOf(gets), refund: addrOf(gives) });
    const x = { kind: 'take', id: r.id, order: o.id, token: r.token, receive: gets, receiveAmt: getAmt, coin: gives === 'shbc' ? gets : gives,
      deposit: r.deposit, expires: r.expires, status: r.status, created: Date.now() };
    saveEscrow([x, ...myEscrow()]);
    await payEscrow(x);
    toast(`Paid. You get ${fmtUnits(gets, getAmt)} ${LABEL(gets)} once your payment confirms; you can close the wallet.`);
    S.panel = null; render(); refreshEscrow();
  });
  setPanel(card(h('h2', {}, 'Confirm escrow trade'),
    h('div', { class: 'big-amt' }, `Pay ${fmtUnits(gives, payAmt)} ${LABEL(gives)} → get ${fmtUnits(gets, getAmt)} ${LABEL(gets)}`),
    h('ul', { class: 'explain' },
      h('li', {}, 'The other side’s coins are already held by the escrow.'),
      bps ? h('li', {}, `Trading fee ${bps / 100}%: you receive about ${fmtUnits(gets, netGet)} ${LABEL(gets)}.`) : null,
      h('li', {}, `Your wallet pays the escrow now; you have 60 minutes. Once your payment confirms, the escrow sends you the ${LABEL(gets)} (minus its network fee).`),
      h('li', {}, 'If your payment arrives late or is short, it is sent back to you.')),
    h('div', { class: 'row' }, h('button', { class: 'btn', onclick: () => setPanel(null) }, 'Back'), go)));
}
