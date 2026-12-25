// Chain vaults for the escrow (ESCROW.md): per coin, its deposit addresses, how much is at one (confirmed and seen),
// and signed payouts. Every payout is a list of signed transactions the escrow writes to disk before broadcasting;
// `status` tells it when one is final, or was dropped and may be signed again.
//
//   address(index)              deposit address (one per order / take)
//   holdings(dep, spent)        { seen, deep } in the coin's unit (coins.js); UTXO vaults also return the outputs
//   build(dep, outs)            outs: [{ to, amount|null }, { to, rest: true }?] -> { txs } | { pre } | null (too small)
//                               outs.house = { to, amount }: the trading fee, taken out of outs[0] and sent to the operator.
//                               Where sending it would cost more than about a third of it, the payee keeps it instead.
//                               UTXO vaults also take a list (a fee split between addresses): one output each.
//   stationAddress              (EVM, TRON) the gas station, also for the native coin's vault
//                               `pre`: transactions to send first (gas for a token payout); build again once final
//   resign(dep, tx)             a fresh copy of a dropped transaction
//   broadcast(tx), status(tx)   'final' | 'pending' | 'dropped' | 'failed'
//   station                     (token vaults) the address the operator keeps funded with gas
import { Wallet, Interface, getAddress, isAddress } from 'ethers';
import { secp256k1 } from '@noble/curves/secp256k1.js';
import { ed25519 } from '@noble/curves/ed25519.js';
import { sha256 } from '@noble/hashes/sha2.js';
import { hex, base58 } from '@scure/base';
import { Transaction } from '@scure/btc-signer';
import { COINS } from './coins.js';
import { p2wpkhAddress, ethAddress, tronAddress, tronToHex20, slip10Ed25519 } from './keys.js';
import { p2wpkhScript, scriptForAddress, validAddress, dustFor } from './utxo.js';
import { legacyAddress, legacyScript, validLegacy, signLegacy, legacySize, p2pkhScript, LEGACY_NETS } from './legacy.js';
import { transferMessage, validSolAddress } from './sol.js';

const GWEI = 1_000_000_000n;
const erc20 = new Interface(['function transfer(address to, uint256 amount)', 'function balanceOf(address) view returns (uint256)']);
const big = x => BigInt(x ?? 0);
const minus = (a, b) => (a > b ? a - b : 0n);

/**
 * Fee shares as outputs worth having: a share too small for an output of its own goes to the biggest share instead of
 * making a dust output nodes won't relay. If even all of them together are under `min`, the payee keeps the fee.
 */
export function foldFees(house, min) {
  const fees = [].concat(house || []).map(x => ({ to: x.to, amount: big(x.amount) })).filter(x => x.amount > 0n);
  if (!fees.some(x => x.amount < min)) return fees;
  const total = fees.reduce((a, x) => a + x.amount, 0n);
  const top = fees.reduce((a, x) => (x.amount > a.amount ? x : a));
  const keep = fees.filter(x => x !== top && x.amount >= min);
  const out = [...keep, { to: top.to, amount: total - keep.reduce((a, x) => a + x.amount, 0n) }];
  return out.filter(x => x.amount >= min);
}

// ------------------------------------------------------------------ UTXO: SHBC, BTC, LTC (segwit) and DOGE, BCH (legacy)
export function utxoVault(coin, { root, backend, net, network = 'main', coinType }) {
  const legacy = COINS[coin].kind === 'legacy';
  const lnet = legacy ? LEGACY_NETS[coin][network] : null;
  const key = i => { const k = root.derive(`m/${legacy ? 44 : 84}'/${coinType}'/0'/0/${i}`); return { priv: k.privateKey, pub: k.publicKey }; };
  const addr = k => (legacy ? legacyAddress(coin, k.pub, network) : p2wpkhAddress(k.pub, net));
  const script = a => (legacy ? legacyScript(coin, a, network) : scriptForAddress(a, net));
  const dust = legacy ? lnet.dust : dustFor(coin);
  return {
    coin, utxo: true,
    validAddress: a => (legacy ? validLegacy(coin, String(a || ''), network) : validAddress(String(a || ''), net)),
    address: i => addr(key(i)),
    async holdings(dep, spent = new Set()) {
      const [list, tip] = await Promise.all([backend.utxos(dep.address), backend.tip()]);
      let seen = 0n, deep = 0n; const utxos = [];
      for (const u of list) {
        if (spent.has(`${u.txid}:${u.vout}`)) continue;
        seen += big(u.amount);
        const confs = u.height > 0 ? Number(tip.height) - Number(u.height) + 1 : 0;
        if (confs >= COINS[coin].conf) { deep += big(u.amount); utxos.push(u); }
      }
      let rate = big(tip.fee_rate ?? 2);
      if (legacy && rate < lnet.minFeePerByte) rate = lnet.minFeePerByte;
      return { seen, deep, utxos, feeRate: rate };
    },
    async build(dep, outs, h) {
      if (!h.utxos.length) return null;
      const k = key(dep.index);
      const total = h.utxos.reduce((a, u) => a + big(u.amount), 0n);
      const main = outs[0].amount == null || big(outs[0].amount) > total ? total : big(outs[0].amount);
      let change = total - main;
      const fees = foldFees(outs.house, dust * 3n);
      const hs = fees.reduce((a, x) => a + big(x.amount), 0n) < main ? fees : [];
      const o = [{ to: outs[0].to, script: script(outs[0].to), amount: main - hs.reduce((a, x) => a + big(x.amount), 0n) }];
      if (outs[1] && change >= dust) o.push({ to: outs[1].to, script: script(outs[1].to), amount: change, rest: true });
      else o[0].amount += change;
      for (const x of hs) o.push({ to: x.to, script: script(x.to), amount: big(x.amount), house: true });
      const size = legacy ? legacySize(h.utxos.length, o.length) : 11 + h.utxos.length * 68 + o.reduce((n, x) => n + 9 + x.script.length, 0);
      const fee = BigInt(size) * h.feeRate;
      o[0].amount -= fee;
      if (o[0].amount < dust) return null;
      let id, raw;
      if (legacy) ({ id, hex: raw } = signLegacy(coin, h.utxos, o, k));
      else {
        const tx = new Transaction({ allowUnknownOutputs: true });
        const s = p2wpkhScript(k.pub);
        for (const u of h.utxos) tx.addInput({ txid: u.txid, index: u.vout, witnessUtxo: { script: s, amount: big(u.amount) } });
        for (const x of o) tx.addOutput({ script: x.script, amount: x.amount });
        for (let i = 0; i < h.utxos.length; i++) { tx.signIdx(k.priv, i); tx.finalizeIdx(i); }
        ({ id, hex: raw } = tx);
      }
      const r = o.find(x => x.rest), hh = o.filter(x => x.house);
      return { txs: [{ id, raw, to: o[0].to, amount: String(o[0].amount), rest: r ? { to: r.to, amount: String(r.amount) } : null,
        house: hh.length ? hh.map(x => ({ to: x.to, amount: String(x.amount) })) : null, fee: String(fee), inputs: h.utxos.map(u => `${u.txid}:${u.vout}`) }] };
    },
    async broadcast(tx) {
      try { await backend.broadcast(tx.raw); } catch (e) {
        if (!/already|txn-mempool-conflict|missingorspent|missing-inputs|bad-txns-inputs/i.test(e.message)) throw e;
        if (!(await backend.tx?.(tx.id).catch(() => null))) throw e;
      }
    },
    async status() { return 'final'; },          // spent outputs are excluded from holdings, so a sent payout is settled
  };
}

// ------------------------------------------------------------------ JSON-RPC helper
const rpcClient = (url, f = (...a) => globalThis.fetch(...a)) => async (method, params = []) => {
  const r = await f(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ jsonrpc: '2.0', id: 1, method, params }) });
  if (!r.ok) throw new Error(`${method}: HTTP ${r.status}`);
  const j = await r.json();
  if (j.error) throw new Error(`${method}: ${j.error.message}`);
  return j.result;
};

// ------------------------------------------------------------------ EVM: ETH, BNB, POL and their ERC-20 tokens
export function evmVault(coin, { root, rpc, chainId, account = 0, fetch: f, gasBump = 125n, station: stationIndex = 99, token: tokenAddr, conf }) {
  const c = { ...COINS[coin], ...(tokenAddr ? { token: tokenAddr } : {}), ...(conf ? { conf } : {}) }, token = c.kind === 'erc20';
  const call = rpcClient(rpc, f);
  const keyAt = (acct, i) => { const k = root.derive(`m/44'/60'/${acct}'/0/${i}`); return { priv: k.privateKey, address: getAddress(ethAddress(secp256k1.getPublicKey(k.privateKey, false))) }; };
  const key = i => keyAt(account, i);
  const stationKey = keyAt(stationIndex, 0);
  const head = async () => Number(await call('eth_blockNumber'));
  const tag = n => '0x' + n.toString(16);
  const native = async (a, blk) => big(await call('eth_getBalance', [a, blk]));
  const tokenBal = async (a, blk) => big(await call('eth_call', [{ to: c.token, data: erc20.encodeFunctionData('balanceOf', [a]) }, blk]));
  const gasPrice = async () => (big(await call('eth_gasPrice')) * gasBump) / 100n;
  const GAS = token ? 100_000n : 21_000n;
  const sign = async (k, { to, value = 0n, data = '0x', gas, price, nonce }) => {
    const w = new Wallet(hex.encode(k.priv));
    const raw = await w.signTransaction({ type: 0, chainId, to, value, data, gasLimit: gas, gasPrice: price, nonce });
    const { keccak256 } = await import('ethers');
    return { id: keccak256(raw), raw, from: k.address, nonce, price: String(price), txTo: to, value: String(value), data, gas: String(gas) };
  };
  return {
    coin, station: token ? stationKey.address : null, stationAddress: stationKey.address,
    validAddress: a => isAddress(String(a || '')) && /^0x[0-9a-fA-F]{40}$/.test(String(a)),
    address: i => key(i).address,
    async holdings(dep) {
      const h = await head();
      const deepTag = tag(Math.max(0, h - c.conf + 1));
      const read = token ? tokenBal : native;
      const [seen, deep] = await Promise.all([read(dep.address, 'latest'), read(dep.address, deepTag)]);
      const u = token ? 1n : GWEI;                                // ETH/BNB/POL amounts are gwei
      return { seen: seen / u, deep: deep / u, deepRaw: deep };
    },
    async build(dep, outs, h) {
      const k = key(dep.index), price = await gasPrice(), cost = GAS * price;
      let nonce = Number(await call('eth_getTransactionCount', [k.address, 'latest']));
      if (token) {
        const fee = BigInt(Math.round(c.fee * c.unit));
        let main = outs[0].amount == null || big(outs[0].amount) > h.deep ? h.deep : big(outs[0].amount);
        const rest = outs[1] ? h.deep - main : 0n;
        if (main <= fee) return null;
        const hs = outs.house ? big(outs.house.amount) : null;          // with a fee address, the gas fee goes there too
        if (hs != null && main <= fee + hs) return null;
        const n = (rest > 0n ? 2n : 1n) + (hs != null ? 1n : 0n);
        const gasHave = await native(k.address, 'latest');
        if (gasHave < cost * n) {                                   // send gas from the station first
          const sn = Number(await call('eth_getTransactionCount', [stationKey.address, 'pending']));
          return { pre: [{ ...(await sign(stationKey, { to: k.address, value: cost * n - gasHave + cost / 10n, gas: 21_000n, price, nonce: sn })),
            to: k.address, amount: '0', kind: 'gas' }] };
        }
        main = minus(main, fee + (hs || 0n));
        if (main <= 0n) return null;
        const txs = [];
        const t = async (to, amount, extra = {}) => txs.push({ ...(await sign(k, { to: c.token, data: erc20.encodeFunctionData('transfer', [getAddress(to), amount]), gas: GAS, price, nonce: nonce++ })),
          to, amount: String(amount), fee: String(fee), ...extra });
        await t(outs[0].to, main);
        if (hs == null) txs[0].kept = String(fee);                  // no fee address: the gas fee stays at the deposit address
        if (rest > 0n) await t(outs[1].to, rest);
        if (hs != null) await t(outs.house.to, fee + hs, { house: true, tradeFee: String(hs), gasFee: String(fee) });
        return { txs };
      }
      const total = h.deepRaw;
      let main = outs[0].amount == null ? total : big(outs[0].amount) * GWEI;
      if (main > total) main = total;
      let rest = outs[1] ? total - main : 0n;
      if (rest <= cost * 2n) { main += rest; rest = 0n; }
      const txs = [];
      const hw = outs.house ? big(outs.house.amount) * GWEI : 0n;
      const house = hw > cost * 3n && hw < main ? hw : 0n;
      main -= house;
      if (main <= cost) return null;
      txs.push({ ...(await sign(k, { to: getAddress(outs[0].to), value: main - cost, gas: GAS, price, nonce: nonce++ })), to: outs[0].to, amount: String((main - cost) / GWEI), fee: String(cost / GWEI) });
      if (rest > 0n) txs.push({ ...(await sign(k, { to: getAddress(outs[1].to), value: rest - cost, gas: GAS, price, nonce: nonce++ })), to: outs[1].to, amount: String((rest - cost) / GWEI), fee: String(cost / GWEI) });
      if (house) txs.push({ ...(await sign(k, { to: getAddress(outs.house.to), value: house - cost, gas: GAS, price, nonce: nonce++ })), to: outs.house.to, amount: String((house - cost) / GWEI), fee: String(cost / GWEI), house: true });
      return { txs };
    },
    async broadcast(tx) {
      try { await call('eth_sendRawTransaction', [tx.raw]); } catch (e) {
        if (!/already known|nonce too low|known transaction/i.test(e.message)) throw e;
      }
    },
    async status(tx) {
      for (const id of [tx.id, ...(tx.prev || [])]) {           // a re-signed copy and the original share a nonce
        const r = await call('eth_getTransactionReceipt', [id]);
        if (!r?.blockNumber) continue;
        if (Number(r.status) !== 1) return 'failed';
        return (await head()) - Number(r.blockNumber) + 1 >= c.conf ? 'final' : 'pending';
      }
      if (await call('eth_getTransactionByHash', [tx.id])) return 'pending';
      const used = Number(await call('eth_getTransactionCount', [tx.from, 'latest']));
      return used > tx.nonce ? 'pending' : 'dropped';            // gone from the mempool: sign it again, same nonce
    },
    /** The same transaction (same nonce, so at most one of them can land) at a higher gas price. */
    async resign(dep, tx) {
      const k = tx.from === stationKey.address ? stationKey : key(dep.index);
      let price = await gasPrice();
      const floor = (big(tx.price) * 115n) / 100n;
      if (price < floor) price = floor;
      const n = await sign(k, { to: tx.txTo, value: big(tx.value), data: tx.data, gas: big(tx.gas), price, nonce: tx.nonce });
      return { ...tx, ...n, prev: [tx.id, ...(tx.prev || [])] };
    },
    stationBalance: async () => (token ? native(stationKey.address, 'latest') : null),
  };
}

// ------------------------------------------------------------------ Solana
const RENT_MIN = 890_880n, SOL_FEE = 5_000n;
export function solVault({ seed, rpc, fetch: f }) {
  const call = rpcClient(rpc, f);
  const key = i => { const priv = slip10Ed25519(seed, [44, 501, 1000 + i, 0]); const pub = ed25519.getPublicKey(priv); return { priv, pub, address: base58.encode(pub) }; };
  const bal = async (a, commitment) => big((await call('getBalance', [a, { commitment }])).value);
  const compact = n => { const o = []; for (;;) { let b = n & 0x7f; n >>= 7; if (n) o.push(b | 0x80); else { o.push(b); return o; } } };
  return {
    coin: 'sol',
    validAddress: a => validSolAddress(String(a || '')),
    address: i => key(i).address,
    async holdings(dep) {
      const [seen, deep] = await Promise.all([bal(dep.address, 'confirmed'), bal(dep.address, 'finalized')]);
      return { seen, deep };
    },
    async build(dep, outs, h) {
      const k = key(dep.index), total = h.deep;
      let main = outs[0].amount == null || big(outs[0].amount) > total ? total : big(outs[0].amount);
      let rest = outs[1] ? total - main : 0n;
      if (rest < RENT_MIN + SOL_FEE) { main += rest; rest = 0n; }     // an account can't be left under the rent minimum
      let house = 0n;
      if (outs.house) {                                            // a new account needs the rent minimum, an existing one doesn't
        const hs = big(outs.house.amount), floor = (await bal(outs.house.to, 'confirmed')) > 0n ? SOL_FEE * 3n : RENT_MIN + SOL_FEE;
        if (hs >= floor && main - hs > SOL_FEE + RENT_MIN) { house = hs; main -= hs; }
      }
      if (main <= SOL_FEE + RENT_MIN) return null;
      const { value } = await call('getLatestBlockhash', [{ commitment: 'finalized' }]);
      const one = (to, lamports) => {
        const msg = transferMessage(k.pub, base58.decode(to), lamports, base58.decode(value.blockhash));
        const sig = ed25519.sign(msg, k.priv);
        return { id: base58.encode(sig), raw: Buffer.from(new Uint8Array([...compact(1), ...sig, ...msg])).toString('base64'),
          to, amount: String(lamports), fee: String(SOL_FEE), lastValid: value.lastValidBlockHeight };
      };
      const txs = [one(outs[0].to, main - SOL_FEE)];
      if (rest > 0n) txs.push(one(outs[1].to, rest - SOL_FEE));
      if (house) txs.push({ ...one(outs.house.to, house - SOL_FEE), house: true });
      return { txs };
    },
    async broadcast(tx) {
      try { await call('sendTransaction', [tx.raw, { encoding: 'base64', preflightCommitment: 'finalized' }]); } catch (e) {
        if (!/already been processed|AlreadyProcessed/i.test(e.message)) throw e;
      }
    },
    /** Only called once the old copy can no longer land (its blockhash expired). */
    async resign(dep, tx) {
      const k = key(dep.index), { value } = await call('getLatestBlockhash', [{ commitment: 'finalized' }]);
      const msg = transferMessage(k.pub, base58.decode(tx.to), big(tx.amount), base58.decode(value.blockhash));
      const sig = ed25519.sign(msg, k.priv);
      return { ...tx, id: base58.encode(sig), raw: Buffer.from(new Uint8Array([...compact(1), ...sig, ...msg])).toString('base64'), lastValid: value.lastValidBlockHeight };
    },
    async status(tx) {
      const { value } = await call('getSignatureStatuses', [[tx.id], { searchTransactionHistory: true }]);
      const s = value?.[0];
      if (s) return s.err ? 'failed' : s.confirmationStatus === 'finalized' ? 'final' : 'pending';
      const height = await call('getBlockHeight', [{ commitment: 'finalized' }]);
      return height > tx.lastValid ? 'dropped' : 'pending';
    },
  };
}

// ------------------------------------------------------------------ TRON: TRX and USDT (TRC-20)
const SUN_FEE = 300_000n, ACTIVATE = 1_100_000n, TRC20_GAS = 20_000_000n;       // 0.3 TRX, 1.1 TRX, 20 TRX (fallback)
const TRC20_LIMIT = 60_000_000n;                                                   // fee_limit: the most a transfer may burn
export function tronVault(coin, { root, api, fetch: f, station: stationIndex = 99, token: tokenAddr }) {
  const c = { ...COINS[coin], ...(tokenAddr ? { token: tokenAddr } : {}) }, token = c.kind === 'trc20';
  const post = async (path, body) => {
    const r = await (f || globalThis.fetch)(api.replace(/\/+$/, '') + path, { method: 'POST', headers: { 'Content-Type': 'application/json', ...(process.env?.TRON_KEY ? { 'TRON-PRO-API-KEY': process.env.TRON_KEY } : {}) }, body: JSON.stringify(body) });
    if (!r.ok) throw new Error(`TRON ${path}: HTTP ${r.status}`);
    return r.json();
  };
  const keyAt = (acct, i) => { const k = root.derive(`m/44'/195'/${acct}'/0/${i}`); return { priv: k.privateKey, address: tronAddress(secp256k1.getPublicKey(k.privateKey, false)) }; };
  const key = i => keyAt(token ? 1 : 0, i), stationKey = keyAt(stationIndex, 0);
  const trx = async (a, solid) => big((await post(`/${solid ? 'walletsolidity' : 'wallet'}/getaccount`, { address: a, visible: true })).balance);
  const activated = async a => !!(await post('/wallet/getaccount', { address: a, visible: true })).address;
  const param = (to, amount) => hex.encode(tronToHex20(to)).padStart(64, '0') + BigInt(amount).toString(16).padStart(64, '0');
  const usdt = async (a, solid) => {
    const r = await post(`/${solid ? 'walletsolidity' : 'wallet'}/triggerconstantcontract`, { owner_address: a, contract_address: c.token,
      function_selector: 'balanceOf(address)', parameter: hex.encode(tronToHex20(a)).padStart(64, '0'), visible: true });
    return big('0x' + (r.constant_result?.[0] || '0'));
  };
  const sign = (k, tx) => {
    if (!tx?.raw_data_hex) throw new Error(`TRON node could not build the transaction: ${JSON.stringify(tx).slice(0, 200)}`);
    const id = sha256(hex.decode(tx.raw_data_hex));
    if (hex.encode(id) !== tx.txID.toLowerCase()) throw new Error('TRON node returned a transaction whose id does not match');
    const s = secp256k1.sign(id, k.priv, { prehash: false, format: 'recovered' });
    const sig = new Uint8Array(65); sig.set(s.slice(1), 0); sig[64] = s[0] + 27;
    return { id: tx.txID, raw: JSON.stringify({ ...tx, signature: [hex.encode(sig)] }), expires: tx.raw_data.expiration, from: k.address };
  };
  const send = async (k, to, sun) => sign(k, await post('/wallet/createtransaction', { owner_address: k.address, to_address: to, amount: Number(sun), visible: true }));
  // TRX burned by one USDT transfer: ~65k energy to an address that already holds USDT, ~131k to one that doesn't, at
  // the chain's current energy price, plus bandwidth. Sending just that (5% over) leaves almost nothing behind.
  let energyFee = null, energyAt = 0;
  const gasFor = async to => {
    try {
      if (!energyFee || Date.now() - energyAt > 600_000) {
        const p = (await post('/wallet/getchainparameters', {})).chainParameter || [];
        energyFee = big(p.find(x => x.key === 'getEnergyFee')?.value); energyAt = Date.now();
        if (!energyFee) throw new Error('no energy price');
      }
      const energy = (await usdt(to, false)) > 0n ? 65_000n : 131_000n;
      return ((energy * energyFee + 400_000n) * 105n) / 100n;
    } catch { return TRC20_GAS; }
  };
  return {
    coin, station: token ? stationKey.address : null, stationAddress: stationKey.address,
    validAddress: a => { try { tronToHex20(String(a || '')); return /^T/.test(String(a)); } catch { return false; } },
    address: i => key(i).address,
    async holdings(dep) {
      const read = token ? usdt : trx;
      const [seen, deep] = await Promise.all([read(dep.address, false), read(dep.address, true)]);
      return { seen, deep };
    },
    async build(dep, outs, h) {
      const k = key(dep.index), total = h.deep;
      let main = outs[0].amount == null || big(outs[0].amount) > total ? total : big(outs[0].amount);
      let rest = outs[1] ? total - main : 0n;
      if (token) {
        const fee = BigInt(Math.round(c.fee * c.unit)), hs = outs.house ? big(outs.house.amount) : null;
        if (main <= fee + (hs || 0n)) return null;
        const to = [outs[0].to, ...(rest > 0n ? [outs[1].to] : []), ...(hs != null ? [outs.house.to] : [])];
        let need = 0n; for (const a of to) need += await gasFor(a);
        const have = await trx(k.address, true);
        if (have < need) {
          const sun = need - have;                                  // activating the address is charged to the station, not taken from this
          return { pre: [{ ...(await send(stationKey, k.address, sun)), to: k.address, amount: '0', sun: String(sun), kind: 'gas', op: 'gas' }] };
        }
        main = minus(main, fee + (hs || 0n));
        if (main <= 0n) return null;
        const t = async (to, amount, extra = {}) => {
          const r = await post('/wallet/triggersmartcontract', { owner_address: k.address, contract_address: c.token, function_selector: 'transfer(address,uint256)',
            parameter: param(to, amount), fee_limit: Number(TRC20_LIMIT), call_value: 0, visible: true });
          return { ...sign(k, r.transaction), to, amount: String(amount), fee: String(fee), op: 'trc20', ...extra };
        };
        const txs = [await t(outs[0].to, main)];
        if (hs == null) txs[0].kept = String(fee);                  // no fee address: the gas fee stays at the deposit address
        if (rest > 0n) txs.push(await t(outs[1].to, rest));
        if (hs != null) txs.push(await t(outs.house.to, fee + hs, { house: true, tradeFee: String(hs), gasFee: String(fee) }));
        return { txs };
      }
      const cost = async to => SUN_FEE + ((await activated(to)) ? 0n : ACTIVATE);
      if (rest > 0n && rest <= (await cost(outs[1].to)) + 1_000_000n) { main += rest; rest = 0n; }
      if (outs.house) {
        const hs = big(outs.house.amount), hc = await cost(outs.house.to);
        if (hs > hc * 3n && main - hs > hc + 100_000n) { main -= hs; outs = Object.assign([...outs], { houseSun: hs, houseCost: hc, house: outs.house }); }
      }
      const mc = await cost(outs[0].to);
      if (main <= mc + 100_000n) return null;
      const txs = [{ ...(await send(k, outs[0].to, main - mc)), to: outs[0].to, amount: String(main - mc), fee: String(mc) }];
      if (rest > 0n) { const rc = await cost(outs[1].to); txs.push({ ...(await send(k, outs[1].to, rest - rc)), to: outs[1].to, amount: String(rest - rc), fee: String(rc) }); }
      if (outs.houseSun) txs.push({ ...(await send(k, outs.house.to, outs.houseSun - outs.houseCost)), to: outs.house.to, amount: String(outs.houseSun - outs.houseCost), fee: String(outs.houseCost), house: true });
      return { txs };
    },
    /** Rebuilt and signed again: only once the old copy has expired without landing. */
    async resign(dep, tx) {
      const k = key(dep.index);
      if (tx.op === 'gas') return { ...tx, ...(await send(stationKey, tx.to, big(tx.sun))) };
      if (tx.op === 'trc20') {
        const r = await post('/wallet/triggersmartcontract', { owner_address: k.address, contract_address: c.token, function_selector: 'transfer(address,uint256)',
          parameter: param(tx.to, tx.amount), fee_limit: Number(TRC20_LIMIT), call_value: 0, visible: true });
        return { ...tx, ...sign(k, r.transaction) };
      }
      return { ...tx, ...(await send(k, tx.to, big(tx.amount))) };
    },
    async broadcast(tx) {
      const r = await post('/wallet/broadcasttransaction', JSON.parse(tx.raw));
      if (!r.result && !/DUP_TRANSACTION/i.test(String(r.code))) {
        const m = r.message && /^[0-9a-f]+$/i.test(r.message) ? Buffer.from(r.message, 'hex').toString() : r.message || r.code;
        throw new Error(`TRON refused the transaction: ${m}`);
      }
    },
    async status(tx) {
      const info = await post('/walletsolidity/gettransactioninfobyid', { value: tx.id });
      if (info?.blockNumber) return info.receipt?.result && info.receipt.result !== 'SUCCESS' ? 'failed' : 'final';
      const seen = await post('/wallet/gettransactionbyid', { value: tx.id });
      if (seen?.txID) return 'pending';
      return Date.now() > Number(tx.expires) + 60_000 ? 'dropped' : 'pending';
    },
    stationBalance: async () => (token ? trx(stationKey.address, false) : null),
  };
}
