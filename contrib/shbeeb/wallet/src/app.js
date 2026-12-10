// Shbeeb Wallet: the web page (coin site /coin/wallet/) and the desktop app run this same file (bundled to web/wallet.js).
// Keys come from one 12-word phrase, encrypted with the user's password and kept only on this device (localStorage).
import QRCode from 'qrcode';
import { hex } from '@scure/base';
import { accounts, newPhrase, validPhrase, normalize, encryptPhrase, encryptSecret, decryptPhrase, parseNodeKey, parseNodeKeys, nodeKeys, SHBC_NETS, BTC_NETS, LTC_NETS } from './keys.js';
import { UtxoWallet, validAddress } from './utxo.js';
import { ShbeebApi, EsploraApi } from './backends.js';
import { EvmWallet, TokenWallet, evmAdapter } from './evm.js';
import { TronApi, TronWallet, tronAdapter } from './tron.js';
import { SolWallet, validSolAddress } from './sol.js';
import { tronToHex20, p2wpkhAddress } from './keys.js';
import { SwapEngine, utxoAdapter } from './swap.js';
import { roles, SYMBOL, UNITS, toUnits } from './swapmsg.js';
import { isAddress } from 'ethers';

// ------------------------------------------------------------------ settings & storage
const DESKTOP = !!globalThis.shbeebDesktop;
const COIN_SITE = 'https://shbeebcoin.com';
const sitePath = location.pathname.match(/^(.*)\/wallet\//)?.[1];          // served by a seed site at <site>/wallet/
const onCoinSite = location.protocol.startsWith('http') && sitePath != null;
const DEFAULTS = {
  network: 'main',
  shbcApi: onCoinSite ? location.origin + sitePath : COIN_SITE,
  btcApi: 'https://mempool.space/api',
  ethRpc: 'https://ethereum-rpc.publicnode.com',
  bnbRpc: 'https://bsc-rpc.publicnode.com',
  ltcApi: 'https://litecoinspace.org/api',
  polRpc: 'https://polygon-bor-rpc.publicnode.com',
  priceApi: 'https://api.coingecko.com/api/v3',
  tronApi: 'https://api.trongrid.io',
  solRpc: 'https://solana-rpc.publicnode.com',
  contracts: { eth: '', bnb: '', tron: '', pol: '0x3DA1435A9608c9b54E1119c518f6E34aed70b17F' },   // ShbeebSwap addresses, filled in once deployed
};
const store = {
  get: k => { try { return JSON.parse(localStorage.getItem('shbx.' + k)); } catch { return null; } },
  set: (k, v) => localStorage.setItem('shbx.' + k, JSON.stringify(v)),
  del: k => localStorage.removeItem('shbx.' + k),
};
const settings = () => {
  const s = { ...DEFAULTS, ...(store.get('settings') || {}) };
  s.contracts = { ...DEFAULTS.contracts, ...Object.fromEntries(Object.entries(s.contracts || {}).filter(([, v]) => v)) };   // a blank saved value keeps the default
  for (const [k, v] of new URLSearchParams(location.search)) if (k in DEFAULTS && k !== 'contracts') s[k] = v;   // dev overrides
  return s;
};

// TRON is left out for now (its swap contract costs ~70–150 TRX to deploy); the TRON code stays for later.
const COINS = ['shbc', 'btc', 'ltc', 'eth', 'usdc', 'pol', 'usdcpol', 'bnb', 'sol'];
const NAMES = { shbc: 'Shbeeb Coin', btc: 'Bitcoin', ltc: 'Litecoin', eth: 'Ethereum', usdc: 'USD Coin on Ethereum', pol: 'Polygon',
  usdcpol: 'USD Coin on Polygon', bnb: 'BNB Smart Chain', tron: 'TRON', sol: 'Solana' };
const DECIMALS = { shbc: 8, btc: 8, ltc: 8, eth: 18, usdc: 6, pol: 18, usdcpol: 6, bnb: 18, tron: 6, sol: 9 };   // base unit of each balance
// USDC contracts (Circle's native USDC on each chain). Sends need a little ETH / POL for the network fee.
const USDC = { usdc: '0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48', usdcpol: '0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359' };
const EVM_NATIVE = ['eth', 'bnb', 'pol'];                                          // amounts sent as ether strings
// CoinGecko ids for the USD prices shown next to balances and on the exchange (SHBC's comes from its own trades).
const PRICE_IDS = { btc: 'bitcoin', ltc: 'litecoin', eth: 'ethereum', usdc: 'usd-coin', usdcpol: 'usd-coin', pol: 'polygon-ecosystem-token',
  bnb: 'binancecoin', tron: 'tron', sol: 'solana' };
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
const busy = async (btn, fn) => {
  const label = btn.textContent; btn.disabled = true; btn.textContent = 'Working…';
  try { return await fn(); } catch (e) { toast(e.message || String(e), true); } finally { btn.disabled = false; btn.textContent = label; }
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
    usdc: new TokenWallet('usdc', cfg.ethRpc, acc.eth, USDC.usdc),
    pol: new EvmWallet('pol', cfg.polRpc, acc.pol, cfg.contracts.pol || null),
    usdcpol: new TokenWallet('usdcpol', cfg.polRpc, acc.pol, USDC.usdcpol),
    bnb: new EvmWallet('bnb', cfg.bnbRpc, acc.bnb, cfg.contracts.bnb || null),
    sol: new SolWallet(cfg.solRpc, acc.sol),
  };
  const chains = { btc: utxoAdapter(w.btc), ltc: utxoAdapter(w.ltc) };
  if (cfg.contracts.pol) chains.pol = evmAdapter(w.pol);
  if (cfg.contracts.eth) chains.eth = evmAdapter(w.eth);
  if (cfg.contracts.bnb) chains.bnb = evmAdapter(w.bnb);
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
  const busyForm = [...document.querySelectorAll('main input, main textarea')].some(i => i.value) ||
    ['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement?.tagName);
  if (busyForm) { S.pending = true; return; }
  S.pending = false; render();
}
document.addEventListener('focusout', () => setTimeout(() => { if (S.pending) softRender(); }, 300));

function lock() {
  S.timers.forEach(clearInterval); S.timers = [];
  Object.assign(S, { acc: null, wallets: null, engine: null, secret: null, balances: {}, errors: {}, offers: [] });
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
/** SHBC in USD from the order books (the pair with an offer and a known USD price), or null. */
// The most recent SHBC trade: 0.00004018 BTC for 1,000 SHBC. Used for SHBC's price until an offer book gives a better one.
const LAST_TRADE = { btc: 0.00004018, shbc: 1000 };
function shbcUsd() {
  for (const c of PAIRS) {
    const m = shbcBook(c).mid, p = S.prices[c]?.usd;
    if (m != null && p) return { usd: m * p, via: c, why: `from the SHBC/${SYMBOL[c]} book` };
  }
  const b = S.prices.btc?.usd;
  if (b) return { usd: LAST_TRADE.btc / LAST_TRADE.shbc * b, via: 'btc', why: `last trade: ${LAST_TRADE.btc} BTC per ${LAST_TRADE.shbc.toLocaleString('en-US')} SHBC` };
  return null;
}
const valueUsd = c => {
  const bal = S.balances[c];
  if (bal == null) return null;
  const p = c === 'shbc' ? shbcUsd()?.usd : S.prices[c]?.usd;
  return p == null ? null : Number(bal) / 10 ** DECIMALS[c] * p;
};

async function refreshOffers() {
  try { S.offers = await S.wallets.shbc.backend.offers(); S.offersError = null; } catch (e) { S.offersError = e.message; }
  if (S.view === 'exchange') softRender();
}
async function tickSwaps() {
  if (!S.engine) return;
  const active = S.engine.swaps().some(s => ['open', 'filled', 'taken'].includes(s.status));
  if (!active) return;
  try { await S.engine.tick(); } catch (e) { S.logs.unshift({ t: Date.now(), m: e.message }); }
  if (S.view === 'exchange') softRender();
}
function startTimers() {
  refreshBalances(); refreshOffers(); tickSwaps(); refreshPrices();
  S.timers.push(setInterval(refreshBalances, 60_000), setInterval(refreshOffers, 30_000), setInterval(tickSwaps, 30_000),
    setInterval(refreshPrices, 120_000));
}

// ------------------------------------------------------------------ screens: setup / unlock
function render() {
  const root = $('#app');
  root.innerHTML = '';
  if (!S.acc) { root.append(store.get('vault') ? unlockScreen() : welcomeScreen()); return; }
  root.append(shell());
}

function card(...kids) { return h('div', { class: 'card' }, ...kids); }
function brand() { return h('div', { class: 'brand' }, h('div', { class: 'logo' }, 'S'), h('div', {}, h('b', {}, 'Shbeeb Wallet'), h('small', {}, 'SHBC · BTC · LTC · ETH · USDC · POL · BNB · SOL'))); }

function welcomeScreen() {
  return h('div', { class: 'center' }, card(brand(),
    h('h1', {}, 'Your coins, your keys'),
    h('p', { class: 'muted' }, 'One wallet for Shbeeb Coin, Bitcoin, Litecoin, Ethereum, USDC, Polygon, BNB and Solana, with a built-in peer-to-peer exchange. Your recovery phrase is encrypted with your password and never leaves this device.'),
    h('div', { class: 'stack' },
      h('button', { class: 'btn primary big', onclick: () => createFlow() }, 'Create a new wallet'),
      h('button', { class: 'btn big', onclick: () => restoreFlow() }, 'I already have a recovery phrase'))));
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
    try { const secret = await decryptPhrase(store.get('vault'), pw.value); connect(secret); S.view = 'wallet'; render(); startTimers(); }
    catch { err.textContent = 'Wrong password.'; pw.select(); }
  });
  go.onclick = submit;
  pw.onkeydown = e => { if (e.key === 'Enter') submit(); };
  const el = h('div', { class: 'center' }, card(brand(),
    h('h2', {}, 'Welcome back'), pw, err, go,
    h('button', { class: 'link', onclick: () => {
      if (confirm('Remove this wallet from this device? You will need your recovery phrase to get it back. Coins are not affected.')) { store.del('vault'); render(); }
    } }, 'Forgot password? Restore from your recovery phrase')));
  setTimeout(() => pw.focus());
  return el;
}

// ------------------------------------------------------------------ main shell
function shell() {
  const nav = (id, label, icon) => h('button', { class: 'nav' + (S.view === id ? ' on' : ''), onclick: () => { S.view = id; S.panel = null; render(); } },
    h('span', { class: 'ico' }, icon), label);
  const main = h('main', {});
  if (S.view === 'wallet') main.append(walletView());
  else if (S.view === 'exchange') main.append(exchangeView());
  else main.append(settingsView());
  const net = settings().network;
  return h('div', { class: 'shell' },
    h('aside', {}, brand(),
      h('nav', {}, nav('wallet', 'Wallet', '◎'), nav('exchange', 'Exchange', '⇄'), nav('settings', 'Settings', '⚙')),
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
    const pr = c === 'shbc' ? shbcUsd() : S.prices[c];
    const v = valueUsd(c);
    grid.append(h('div', { class: 'coin' },
      h('div', { class: 'coin-top' }, h('div', { class: `badge c-${c}` }, SYMBOL[c].slice(0, 1)), h('div', {}, h('b', {}, NAMES[c]), h('small', {}, SYMBOL[c]))),
      h('div', { class: 'amount' }, bal != null ? fmtBase(c, bal) : err ? '—' : '…', h('span', {}, ' ' + SYMBOL[c])),
      h('div', { class: 'muted small' }, v != null && bal > 0n ? `≈ ${usd(v)} · ` : '',
        pr ? `1 ${SYMBOL[c]} = ${usd(pr.usd)}` : c === 'shbc' ? 'No market price yet' : '',
        pr?.change != null ? h('span', { class: pr.change >= 0 ? 'up' : 'down' }, ` ${pr.change >= 0 ? '+' : ''}${pr.change.toFixed(1)}%`) : null,
        c === 'shbc' && pr ? ` (${pr.why})` : null),
      err ? h('div', { class: 'err small', title: err }, 'Could not load the balance') : null,
      c === 'shbc' && S.wallets.shbc.immature > 0n ? h('div', { class: 'muted small' }, `+ ${fmtBase('shbc', S.wallets.shbc.immature)} from mining, spendable after 100 blocks`) : null,
      c === 'shbc' && S.shbcSource === 'node' ? h('div', { class: 'muted small' }, 'Using your node wallet’s keys') : null,
      h('div', { class: 'row' },
        h('button', { class: 'btn', onclick: () => showReceive(c) }, 'Receive'),
        h('button', { class: 'btn', onclick: () => showSend(c) }, 'Send'))));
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
    usdcpol: 'Your Polygon address (same as ETH). Only send USDC on the Polygon network. Sending it needs a little POL for the fee.' }[c];
  setPanel(card(h('div', { class: 'head' }, h('h2', {}, `Receive ${SYMBOL[c]}`), h('button', { class: 'x', onclick: () => setPanel(null) }, '×')),
    h('div', { class: 'receive' }, qr, h('div', {},
      h('div', { class: 'addr' }, addr),
      h('p', { class: 'muted' }, note),
      h('button', { class: 'btn primary', onclick: () => copy(addr, 'Address copied') }, 'Copy address')))));
}

function checkAddress(c, a) {
  a = a.trim();
  const net = settings().network;
  if (c === 'shbc') return validAddress(a, SHBC_NETS[net] || SHBC_NETS.main);
  if (c === 'btc') return validAddress(a, net === 'regtest' ? SHBC_NETS.regtest : BTC_NETS[net] || BTC_NETS.main);
  if (c === 'ltc') return validAddress(a, LTC_NETS[net] || LTC_NETS.main);
  if (['eth', 'bnb', 'pol', 'usdc', 'usdcpol'].includes(c)) return isAddress(a);
  if (c === 'tron') { try { tronToHex20(a); return true; } catch { return false; } }
  if (c === 'sol') return validSolAddress(a);
  return false;
}

function showSend(c) {
  const to = h('input', { class: 'inp mono', placeholder: { shbc: 'shb1…', btc: 'bc1…', ltc: 'ltc1…', eth: '0x…', bnb: '0x…', pol: '0x…', usdc: '0x…', usdcpol: '0x…', tron: 'T…', sol: 'Solana address' }[c], spellcheck: 'false', autocapitalize: 'off' });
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
      const gas = { usdc: 'eth', usdcpol: 'pol' }[c];
      if (gas && S.balances[gas] === 0n) throw new Error(`Sending USDC needs a little ${SYMBOL[gas]} for the network fee, and you have none`);
      const send = h('button', { class: 'btn primary' }, `Send ${fmtBase(c, base, 18)} ${SYMBOL[c]}`);
      send.onclick = () => busy(send, async () => {
        const w = S.wallets[c], dest = to.value.trim();
        let id;
        if (c === 'shbc' || c === 'btc' || c === 'ltc') id = (await w.send(dest, base)).txid;
        else if (EVM_NATIVE.includes(c)) id = await w.send(dest, fmtBase(c, base, 18).replace(/,/g, ''));
        else id = await w.send(dest, base);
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
const PAIRS = ['btc', 'ltc', 'eth', 'pol', 'bnb', 'sol'];
const STATUS = {
  open: ['Waiting for a taker', 'Your offer is in the book. Keep the wallet open so it can answer when someone takes it.'],
  filled: ['Locked both sides', 'You answered a taker and locked your side. Waiting for them to claim, which lets you claim theirs.'],
  taken: ['Waiting for the maker', 'Your coins are locked. The maker locks theirs next; then your wallet claims automatically.'],
  complete: ['Complete', 'Both sides were paid.'],
  refunded: ['Refunded', 'The other side never finished, so your locked coins came back to you.'],
  expired: ['Expired', 'Nobody took the offer before it expired.'],
  cancelled: ['Cancelled', 'You withdrew the offer.'],
};

function exchangeView() {
  const cfg = settings();
  const ready = c => c === 'btc' || c === 'ltc' || (['eth', 'bnb', 'tron', 'pol'].includes(c) && cfg.contracts[c]);
  const wrap = h('div', { class: 'view' }, h('div', { class: 'head' }, h('h1', {}, 'Exchange'),
    h('button', { class: 'btn', onclick: e => busy(e.target, async () => { await refreshOffers(); await tickSwaps(); }) }, 'Refresh')));
  wrap.append(h('p', { class: 'muted' }, 'Trade SHBC directly with other people using atomic swaps. Both sides lock their coins with the same secret: either both payments happen, or everyone gets their coins back. No company holds your coins, and there are no fees beyond normal network fees.'));
  if (S.panel) wrap.append(S.panel);
  wrap.append(marketCard());

  const pairs = h('div', { class: 'tabs' }, PAIRS.map(c => h('button', { class: 'tab' + (S.pair === c ? ' on' : ''), onclick: () => { S.pair = c; S.panel = null; render(); } },
    `SHBC / ${SYMBOL[c]}`, ready(c) ? null : h('span', { class: 'soon' }, 'soon'))));
  wrap.append(pairs);
  const c = S.pair;
  if (!ready(c)) {
    wrap.append(card(h('h3', {}, `SHBC / ${SYMBOL[c]} is not open yet`),
      h('p', { class: 'muted' }, c === 'sol'
        ? 'Solana swaps need the Shbeeb swap program on Solana, which has not been deployed yet. You can already hold, send and receive SOL in the Wallet tab.'
        : c === 'pol' && !cfg.contracts.pol ? 'Polygon swaps use the ShbeebSwap contract, which has not been deployed on Polygon yet. You can already hold, send and receive POL and USDC on Polygon in the Wallet tab.'
        : `${NAMES[c]} swaps use the ShbeebSwap contract, which has not been deployed on ${NAMES[c]} yet. Once it is, its address goes in Settings and this market opens.`)));
  } else {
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
    wrap.append(h('div', { class: 'two' },
      card(h('h3', {}, 'People selling SHBC'), h('p', { class: 'muted small' }, `You pay ${SYMBOL[c]}, you get SHBC.`), table(asks, 0)),
      card(h('h3', {}, 'People buying SHBC'), h('p', { class: 'muted small' }, `You pay SHBC, you get ${SYMBOL[c]}.`), table(bids, 1))));
    if (S.offersError) wrap.append(h('div', { class: 'err' }, 'Could not load offers: ' + S.offersError));
    wrap.append(makeOfferCard(c));
  }
  wrap.append(mySwapsCard());
  if (S.logs.length) wrap.append(card(h('h3', {}, 'Activity'), h('ul', { class: 'log' }, S.logs.slice(0, 12).map(l => h('li', {}, h('time', {}, new Date(l.t).toLocaleTimeString()), ' ', l.m)))));
  return wrap;
}

/** Market prices: what each coin is worth in USD, and SHBC's best ask / bid on every open pair. */
function marketCard() {
  const rows = PAIRS.map(c => {
    const p = S.prices[c], b = shbcBook(c), pu = p?.usd;
    const fmtP = x => x == null ? '—' : `${Number(x.toPrecision(5)).toLocaleString('en-US', { maximumFractionDigits: 10 })} ${SYMBOL[c]}` + (pu ? ` (${usd(x * pu)})` : '');
    return h('tr', { class: S.pair === c ? 'on' : '' },
      h('td', {}, h('b', {}, SYMBOL[c])),
      h('td', {}, pu ? usd(pu) : '—', p?.change != null ? h('span', { class: p.change >= 0 ? 'up' : 'down' }, ` ${p.change >= 0 ? '+' : ''}${p.change.toFixed(1)}%`) : null),
      h('td', {}, fmtP(b.ask)), h('td', {}, fmtP(b.bid)));
  });
  const s = shbcUsd();
  return card(h('div', { class: 'head' }, h('h3', {}, 'Market prices'),
      h('span', { class: 'muted small' }, s ? `SHBC ≈ ${usd(s.usd)} (${s.why})` : 'SHBC price loads with the BTC price')),
    h('table', { class: 'book' }, h('tr', {}, h('th', {}, 'Coin'), h('th', {}, 'Price (USD, 24 h)'), h('th', {}, 'Cheapest SHBC for sale'), h('th', {}, 'Best bid for SHBC')), rows),
    h('p', { class: 'muted small' }, S.pricesAt ? `USD prices from CoinGecko, updated ${new Date(S.pricesAt).toLocaleTimeString()}. SHBC prices come only from offers in this exchange.`
      : S.pricesError ? 'Could not load USD prices right now.' : 'Loading prices…'));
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

function mySwapsCard() {
  const list = [...S.engine.swaps()].sort((a, b) => (b.updated || b.created) - (a.updated || a.created));
  if (!list.length) return card(h('h3', {}, 'My trades'), h('p', { class: 'muted small' }, 'Offers you post and trades you take show up here.'));
  return card(h('h3', {}, 'My trades'), h('div', { class: 'swaps' }, list.map(s => {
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
    field('solRpc', 'Solana RPC'),
    field('contracts.eth', 'ShbeebSwap contract on Ethereum'), field('contracts.bnb', 'ShbeebSwap contract on BNB Smart Chain'),
    field('contracts.pol', 'ShbeebSwap contract on Polygon'),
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
