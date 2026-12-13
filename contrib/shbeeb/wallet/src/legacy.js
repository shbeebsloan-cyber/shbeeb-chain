// Dogecoin and Bitcoin Cash: pay-to-pubkey-hash addresses and transactions, built and signed here.
// DOGE signs with the original (pre-segwit) signature hash; BCH with BIP143 + SIGHASH_FORKID (0x41).
// Addresses: DOGE base58 (D... / A...), BCH CashAddr (bitcoincash:q...).
import { secp256k1 } from '@noble/curves/secp256k1.js';
import { sha256 } from '@noble/hashes/sha2.js';
import { ripemd160 } from '@noble/hashes/legacy.js';
import { base58check as b58c, hex } from '@scure/base';

const b58 = b58c(sha256);
const dsha = b => sha256(sha256(b));
const hash160 = pub => ripemd160(sha256(pub));
const cat = (...a) => { const o = new Uint8Array(a.reduce((n, x) => n + x.length, 0)); let i = 0; for (const x of a) { o.set(x, i); i += x.length; } return o; };
const u32 = n => { const b = new Uint8Array(4); new DataView(b.buffer).setUint32(0, n, true); return b; };
const u64 = n => { const b = new Uint8Array(8); new DataView(b.buffer).setBigUint64(0, BigInt(n), true); return b; };
const varint = n => n < 0xfd ? new Uint8Array([n]) : cat(new Uint8Array([0xfd]), u32(n).slice(0, 2));
const varbytes = b => cat(varint(b.length), b);
const push = d => cat(new Uint8Array([d.length]), d);                  // data under 76 bytes
const rev = b => Uint8Array.from(b).reverse();

export const LEGACY_NETS = {
  doge: { main: { p2pkh: 0x1e, p2sh: 0x16, dust: 1_000_000n, minFeePerByte: 1000n }, test: { p2pkh: 0x71, p2sh: 0xc4, dust: 1_000_000n, minFeePerByte: 1000n } },
  bch: { main: { prefix: 'bitcoincash', dust: 546n, minFeePerByte: 1n }, test: { prefix: 'bchtest', dust: 546n, minFeePerByte: 1n } },
};

// ---------------------------------------------------------------- CashAddr (BCH)
const CHARSET = 'qpzry9x8gf2tvdw0s3jn54khce6mua7l';
function polymod(v) {
  const G = [0x98f2bc8e61n, 0x79b76d99e2n, 0xf33e5fb3c4n, 0xae2eabe2a8n, 0x1e4f43e470n];
  let c = 1n;
  for (const d of v) {
    const c0 = c >> 35n;
    c = ((c & 0x07ffffffffn) << 5n) ^ BigInt(d);
    for (let i = 0; i < 5; i++) if ((c0 >> BigInt(i)) & 1n) c ^= G[i];
  }
  return c ^ 1n;
}
const conv = (data, from, to, pad) => {
  let acc = 0, bits = 0; const out = []; const max = (1 << to) - 1;
  for (const v of data) { acc = (acc << from) | v; bits += from; while (bits >= to) { bits -= to; out.push((acc >> bits) & max); } }
  if (pad && bits) out.push((acc << (to - bits)) & max);
  else if (!pad && (bits >= from || ((acc << (to - bits)) & max))) throw new Error('bad padding');
  return out;
};
const prefixData = p => [...[...p].map(ch => ch.charCodeAt(0) & 31), 0];
export function cashEncode(prefix, type, h160) {
  const payload = conv([type << 3, ...h160], 8, 5, true);
  const mod = polymod([...prefixData(prefix), ...payload, 0, 0, 0, 0, 0, 0, 0, 0]);
  const check = []; for (let i = 0; i < 8; i++) check.push(Number((mod >> BigInt(5 * (7 - i))) & 31n));
  return `${prefix}:${[...payload, ...check].map(d => CHARSET[d]).join('')}`;
}
export function cashDecode(addr, prefix) {
  let a = String(addr).trim().toLowerCase();
  if (!a.includes(':')) a = `${prefix}:${a}`;
  const [p, body] = a.split(':');
  if (p !== prefix || !body) throw new Error('wrong network');
  const data = [...body].map(ch => { const i = CHARSET.indexOf(ch); if (i < 0) throw new Error('bad character'); return i; });
  if (polymod([...prefixData(p), ...data]) !== 0n) throw new Error('bad checksum');
  const bytes = conv(data.slice(0, -8), 5, 8, false);
  const type = bytes[0] >> 3;
  if (bytes.length !== 21 || (type !== 0 && type !== 1)) throw new Error('unsupported address');
  return { type: type === 0 ? 'p2pkh' : 'p2sh', hash: Uint8Array.from(bytes.slice(1)) };
}

// ---------------------------------------------------------------- addresses and scripts
export function legacyAddress(coin, pub, network = 'main') {
  const net = LEGACY_NETS[coin][network], h = hash160(pub);
  return coin === 'bch' ? cashEncode(net.prefix, 0, h) : b58.encode(cat(new Uint8Array([net.p2pkh]), h));
}
/** Output script for an address, or throws. */
export function legacyScript(coin, address, network = 'main') {
  const net = LEGACY_NETS[coin][network];
  let type, h;
  if (coin === 'bch') ({ type, hash: h } = cashDecode(address, net.prefix));
  else {
    const raw = b58.decode(String(address).trim());
    if (raw.length !== 21) throw new Error('bad address');
    type = raw[0] === net.p2pkh ? 'p2pkh' : raw[0] === net.p2sh ? 'p2sh' : null;
    if (!type) throw new Error('wrong network');
    h = raw.slice(1);
  }
  return type === 'p2pkh' ? cat(new Uint8Array([0x76, 0xa9, 20]), h, new Uint8Array([0x88, 0xac]))
    : cat(new Uint8Array([0xa9, 20]), h, new Uint8Array([0x87]));
}
export const validLegacy = (coin, address, network = 'main') => { try { legacyScript(coin, address, network); return true; } catch { return false; } };
export const p2pkhScript = pub => cat(new Uint8Array([0x76, 0xa9, 20]), hash160(pub), new Uint8Array([0x88, 0xac]));

// ---------------------------------------------------------------- transactions
/** inputs: [{ txid, vout, amount }] all owned by `key` ({ priv, pub }); outputs: [{ script, amount }]. Returns { id, hex }. */
export function signLegacy(coin, inputs, outputs, key) {
  const prevScript = p2pkhScript(key.pub);
  const ser = (scripts) => cat(u32(coin === 'doge' ? 1 : 2), varint(inputs.length),
    ...inputs.map((u, i) => cat(rev(hex.decode(u.txid)), u32(u.vout), varbytes(scripts[i]), u32(0xffffffff))),
    varint(outputs.length), ...outputs.map(o => cat(u64(o.amount), varbytes(o.script))), u32(0));
  const sigs = inputs.map((u, i) => {
    let digest, type;
    if (coin === 'bch') {          // BIP143 digest with the fork id
      type = 0x41;
      const prevouts = dsha(cat(...inputs.map(x => cat(rev(hex.decode(x.txid)), u32(x.vout)))));
      const seqs = dsha(cat(...inputs.map(() => u32(0xffffffff))));
      const outs = dsha(cat(...outputs.map(o => cat(u64(o.amount), varbytes(o.script)))));
      digest = dsha(cat(u32(2), prevouts, seqs, rev(hex.decode(u.txid)), u32(u.vout), varbytes(prevScript), u64(u.amount),
        u32(0xffffffff), outs, u32(0), u32(type)));
    } else {
      type = 0x01;
      digest = dsha(cat(ser(inputs.map((_, j) => (j === i ? prevScript : new Uint8Array()))), u32(type)));
    }
    const der = secp256k1.sign(digest, key.priv, { prehash: false, format: 'der', lowS: true });
    return cat(push(cat(der, new Uint8Array([type]))), push(key.pub));
  });
  const raw = ser(sigs);
  return { id: hex.encode(rev(dsha(raw))), hex: hex.encode(raw), size: raw.length };
}
const SIZE = { overhead: 10, input: 148, out: 34 };
export const legacySize = (nIn, nOut) => SIZE.overhead + nIn * SIZE.input + nOut * SIZE.out;

/** Bitcore's public API (api.bitcore.io), which serves BCH and DOGE with CORS and no key. */
export class BitcoreApi {
  constructor(coin, base = 'https://api.bitcore.io/api', network = 'mainnet', { fetch: f } = {}) {
    this.coin = coin; this.root = `${base.replace(/\/+$/, '')}/${coin.toUpperCase()}/${network}`;
    this.fetch = f || ((...a) => globalThis.fetch(...a));
  }
  async j(path, init) {
    const r = await this.fetch(this.root + path, init);
    const t = await r.text();
    if (!r.ok) throw new Error(`${this.coin.toUpperCase()} API: ${t.slice(0, 200) || r.status}`);
    return JSON.parse(t);
  }
  async utxos(address) {
    const bare = String(address).replace(/^[a-z]+:/i, '');            // Bitcore wants CashAddr without its prefix
    const list = await this.j(`/address/${bare}/?unspent=true&limit=500`);
    return list.filter(u => !u.spentTxid).map(u => ({ txid: u.mintTxid, vout: u.mintIndex, amount: String(u.value), height: u.mintHeight > 0 ? u.mintHeight : 0 }));
  }
  async tip() {
    const [b, f] = await Promise.all([this.j('/block/tip'), this.j('/fee/2').catch(() => null)]);
    const perKb = f?.feerate > 0 ? BigInt(Math.ceil(f.feerate * 1e8)) : 0n;     // coins per kB
    return { height: b.height, fee_rate: perKb / 1000n };
  }
  async broadcast(rawHex) {
    const r = await this.j('/tx/send', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ rawTx: rawHex }) });
    return r.txid;
  }
  async tx(txid) { return this.j(`/tx/${txid}`); }
}

/** A wallet for one DOGE or BCH address: balance and sends (used by the wallet app). */
export class LegacyWallet {
  constructor(coin, backend, account, network = 'main') {
    Object.assign(this, { coin, name: coin, backend, account, network, net: LEGACY_NETS[coin][network] });
    this.address = legacyAddress(coin, account.pub, network);
  }
  async balance() { return (await this.backend.utxos(this.address)).reduce((a, u) => a + BigInt(u.amount), 0n); }
  /** Sends `amount` (satoshis) to `to`, change back to this address. `all`: send everything, fee taken from it. */
  async send(to, amount, { all = false } = {}) {
    const script = legacyScript(this.coin, to, this.network);
    const [utxos, tip] = await Promise.all([this.backend.utxos(this.address), this.backend.tip()]);
    const rate = tip.fee_rate > this.net.minFeePerByte ? tip.fee_rate : this.net.minFeePerByte;
    const total = utxos.reduce((a, u) => a + BigInt(u.amount), 0n);
    const fee2 = BigInt(legacySize(utxos.length, 2)) * rate, fee1 = BigInt(legacySize(utxos.length, 1)) * rate;
    let outs;
    if (all) outs = [{ script, amount: total - fee1 }];
    else {
      amount = BigInt(amount);
      const change = total - amount - fee2;
      if (change < 0n) throw new Error(`Not enough ${this.coin.toUpperCase()} (fee included)`);
      outs = change >= this.net.dust ? [{ script, amount }, { script: p2pkhScript(this.account.pub), amount: change }] : [{ script, amount }];
    }
    if (outs[0].amount < this.net.dust) throw new Error('Amount is too small to send');
    const tx = signLegacy(this.coin, utxos, outs, this.account);
    await this.backend.broadcast(tx.hex);
    return tx.id;
  }
}
