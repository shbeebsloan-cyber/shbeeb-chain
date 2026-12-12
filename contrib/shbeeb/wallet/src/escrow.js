// Escrow trades (ESCROW.md): the server holds each side's deposit and pays both sides once both are in.
// Runs on the coin site (escrow-server.js). Nothing here trusts the client: every amount is read from the chains.
import fs from 'node:fs';
import { randomBytes } from 'node:crypto';
import { HDKey } from '@scure/bip32';
import { mnemonicToSeedSync } from '@scure/bip39';
import { sha256 } from '@noble/hashes/sha2.js';
import { hex } from '@scure/base';
import { Transaction } from '@scure/btc-signer';
import { p2wpkhAddress } from './keys.js';
import { p2wpkhScript, scriptForAddress, validAddress, DUST } from './utxo.js';

const HOUR = 3600;
export const DEFAULTS = {
  confirmations: { shbc: 3, btc: 1, ltc: 2 },
  limits: { shbc: 20_000_0000_0000n, btc: 100_0000n, ltc: 2_0000_0000n },   // per order, in satoshis
  takeMinutes: 60,          // a taker has this long to pay
  fundHours: 2,             // a maker has this long to fund a new order
  watchDays: 7,             // closed deposit addresses are still watched this long for late coins
  coinTypes: { shbc: 9733, btc: 0, ltc: 2 },
};
const COINS = ['btc', 'ltc'];
const vb = { overhead: 11, input: 68, out: 31 };
const tokenHash = t => hex.encode(sha256(new TextEncoder().encode(String(t))));
const newId = () => randomBytes(8).toString('hex');

/** A JSON file written atomically (write, fsync, rename): small, and no database to install. */
export function fileStore(path) {
  let state = { orders: {}, takes: {}, payouts: {}, next: {} };
  try { state = { ...state, ...JSON.parse(fs.readFileSync(path, 'utf8')) }; } catch (e) { if (e.code !== 'ENOENT') throw e; }
  return {
    state,
    save() {
      const tmp = `${path}.tmp`;
      const fd = fs.openSync(tmp, 'w', 0o600);
      fs.writeSync(fd, JSON.stringify(state, null, 1)); fs.fsyncSync(fd); fs.closeSync(fd);
      fs.renameSync(tmp, path);
    },
  };
}
export function memStore() { return { state: { orders: {}, takes: {}, payouts: {}, next: {} }, save() {} }; }

export class Escrow {
  /**
   * seed: BIP39 phrase or seed bytes (the escrow's own keys). backends: { shbc, btc, ltc } with utxos/tip/broadcast.
   * nets: { shbc, btc, ltc } address formats. store: fileStore / memStore.
   */
  constructor({ seed, backends, nets, store, now = () => Math.floor(Date.now() / 1000), opts = {}, log = () => {} }) {
    const bytes = typeof seed === 'string' ? mnemonicToSeedSync(seed.trim()) : seed;
    Object.assign(this, { root: HDKey.fromMasterSeed(bytes), backends, nets, store, now, log, o: { ...DEFAULTS, ...opts } });
    this.s = store.state;
    this.busy = false;
  }

  // ------------------------------------------------------------------ keys and chain reads
  key(coin, index) {
    const k = this.root.derive(`m/84'/${this.o.coinTypes[coin]}'/0'/0/${index}`);
    return { priv: k.privateKey, pub: k.publicKey, address: p2wpkhAddress(k.publicKey, this.nets[coin]) };
  }
  _newDeposit(coin) {
    const index = this.s.next[coin] ?? 0;
    this.s.next[coin] = index + 1;
    return { coin, index, address: this.key(coin, index).address };
  }
  /** Coins at a deposit address: confirmed (deep enough), total seen, and the spendable outputs. */
  async holdings(dep) {
    const be = this.backends[dep.coin];
    const [list, tip] = await Promise.all([be.utxos(dep.address), be.tip()]);
    const need = this.o.confirmations[dep.coin];
    const paying = new Set(Object.values(this.s.payouts).filter(p => p.coin === dep.coin && p.index === dep.index)
      .flatMap(p => p.inputs || []));            // outputs our own payouts already spend (until they confirm)
    let seen = 0n, deep = 0n;
    const deepUtxos = [];
    for (const u of list) {
      if (paying.has(`${u.txid}:${u.vout}`)) continue;
      seen += BigInt(u.amount);
      const confs = u.height > 0 ? Number(tip.height) - Number(u.height) + 1 : 0;
      if (confs >= need) { deep += BigInt(u.amount); deepUtxos.push(u); }
    }
    return { seen, deep, utxos: deepUtxos, feeRate: BigInt(tip.fee_rate ?? 2) };
  }

  /**
   * Pay out everything confirmed at a deposit address: `amount` to `to` (network fee taken from it), the rest to
   * `rest`. Written to the store before broadcast; a deposit never has two payouts in flight.
   */
  async _sweep(dep, to, amount, rest, kind, ref) {
    if (Object.values(this.s.payouts).some(p => p.coin === dep.coin && p.index === dep.index && p.status === 'built'))
      return null;                                        // one in flight already: resend that one
    const h = await this.holdings(dep);
    if (!h.utxos.length) return null;
    const total = h.utxos.reduce((a, u) => a + BigInt(u.amount), 0n);
    const k = this.key(dep.coin, dep.index);
    const main = amount == null || amount > total ? total : amount;
    let change = total - main;
    const outs = [{ script: scriptForAddress(to, this.nets[dep.coin]), amount: main }];
    if (change >= DUST && rest) outs.push({ script: scriptForAddress(rest, this.nets[dep.coin]), amount: change });
    else { outs[0].amount += change; change = 0n; }
    const fee = BigInt(vb.overhead + h.utxos.length * vb.input + outs.length * vb.out) * h.feeRate;
    outs[0].amount -= fee;
    if (outs[0].amount < DUST) { this.log(`${kind} ${ref}: ${dep.coin} payout too small to send (${total} sats)`); return null; }
    const tx = new Transaction({ allowUnknownOutputs: true });
    const script = p2wpkhScript(k.pub);
    for (const u of h.utxos) tx.addInput({ txid: u.txid, index: u.vout, witnessUtxo: { script, amount: BigInt(u.amount) } });
    for (const o of outs) tx.addOutput(o);
    for (let i = 0; i < h.utxos.length; i++) { tx.signIdx(k.priv, i); tx.finalizeIdx(i); }
    const p = { id: tx.id, coin: dep.coin, index: dep.index, kind, ref, hex: tx.hex, to, amount: String(outs[0].amount),
      rest: change ? rest : null, restAmount: String(change), fee: String(fee), status: 'built', at: this.now(),
      inputs: h.utxos.map(u => `${u.txid}:${u.vout}`) };
    this.s.payouts[p.id] = p;
    this.store.save();                                    // recorded before it can leave
    await this._broadcast(p);
    return p;
  }
  async _broadcast(p) {
    try {
      await this.backends[p.coin].broadcast(p.hex);
      p.status = 'sent'; p.sentAt = this.now();
      this.log(`${p.kind} ${p.ref}: sent ${p.amount} ${p.coin} sats to ${p.to} (${p.id})`);
    } catch (e) {
      // already in the chain or mempool counts as sent; anything else is retried next pass
      if (/already|txn-mempool-conflict|missingorspent|bad-txns-inputs-missingorspent/i.test(e.message)) {
        const known = await this.backends[p.coin].tx?.(p.id).catch(() => null);
        if (known) { p.status = 'sent'; p.sentAt = this.now(); }
      }
      if (p.status === 'built') this.log(`${p.kind} ${p.ref}: broadcast failed, will retry: ${e.message}`);
    }
    this.store.save();
  }

  // ------------------------------------------------------------------ requests
  _check(coin, address, what) {
    if (!validAddress(String(address || ''), this.nets[coin])) throw new Error(`${what} is not a valid ${coin.toUpperCase()} address`);
    return String(address);
  }
  /** side 0: maker sells `shbc` SHBC for `other` of `coin`; side 1: maker buys SHBC with `other` of `coin`. */
  createOrder({ side, coin, shbc, other, hours = 24, payout, refund }) {
    if (![0, 1].includes(Number(side))) throw new Error('side must be 0 (sell SHBC) or 1 (buy SHBC)');
    if (!COINS.includes(coin)) throw new Error(`coin must be one of ${COINS.join(', ')}`);
    shbc = BigInt(shbc); other = BigInt(other);
    if (shbc <= 0n || other <= 0n) throw new Error('amounts must be positive');
    if (shbc > this.o.limits.shbc || other > this.o.limits[coin]) throw new Error('order is over the escrow limit');
    if (shbc < 10_000n || other < 10_000n) throw new Error('order is too small (at least 0.0001 of each coin)');
    hours = Math.min(Math.max(Number(hours) || 24, 1), 168);
    const gives = side == 0 ? 'shbc' : coin, gets = side == 0 ? coin : 'shbc';
    const token = randomBytes(16).toString('hex');
    const o = { id: newId(), created: this.now(), side: Number(side), coin, shbc: String(shbc), other: String(other),
      hours, gives, gets, payout: this._check(gets, payout, 'payout'), refund: this._check(gives, refund, 'refund'),
      tokenHash: tokenHash(token), deposit: this._newDeposit(gives), want: String(side == 0 ? shbc : other),
      status: 'funding', expires: null, take: null };
    this.s.orders[o.id] = o;
    this.store.save();
    return { ...this.publicOrder(o), token };
  }

  cancel(id, token) {
    const o = this.s.orders[id];
    if (!o) throw new Error('no such order');
    if (o.tokenHash !== tokenHash(token)) throw new Error('wrong token');
    if (o.status === 'reserved') throw new Error('someone is paying for this order right now; try again after their time runs out');
    if (!['funding', 'open'].includes(o.status)) throw new Error(`the order is ${o.status}`);
    o.status = 'cancelling'; o.closedAt = this.now();
    this.store.save();
    return this.publicOrder(o);
  }

  take(id, { payout, refund }) {
    const o = this.s.orders[id];
    if (!o || o.status !== 'open') throw new Error(o ? `the order is ${o.status}` : 'no such order');
    const token = randomBytes(16).toString('hex');
    const gives = o.gets, gets = o.gives;     // the taker pays what the maker wants
    const t = { id: newId(), order: o.id, created: this.now(), expires: this.now() + this.o.takeMinutes * 60,
      gives, gets, payout: this._check(gets, payout, 'payout'), refund: this._check(gives, refund, 'refund'),
      tokenHash: tokenHash(token), deposit: this._newDeposit(gives), want: String(o.side == 0 ? o.other : o.shbc), status: 'funding' };
    this.s.takes[t.id] = t;
    o.status = 'reserved'; o.take = t.id;
    this.store.save();
    return { ...this.publicTake(t), token };
  }

  // ------------------------------------------------------------------ the loop
  /** Move everything forward. Call every ~20 s. */
  async tick() {
    if (this.busy) return;
    this.busy = true;
    try {
      for (const p of Object.values(this.s.payouts)) if (p.status === 'built') await this._broadcast(p);
      for (const o of Object.values(this.s.orders)) await this._safe(`order ${o.id}`, () => this._order(o));
      for (const t of Object.values(this.s.takes)) await this._safe(`take ${t.id}`, () => this._take(t));
    } finally { this.busy = false; }
  }
  async _safe(what, f) { try { await f(); } catch (e) { this.log(`${what}: ${e.message}`); } }

  async _order(o) {
    const now = this.now();
    if (o.status === 'funding') {
      const h = await this.holdings(o.deposit);
      if (h.deep >= BigInt(o.want)) {
        Object.assign(o, { status: 'open', fundedAt: now, expires: now + o.hours * HOUR });
        this.log(`order ${o.id}: funded, now listed`);
      } else if (now > o.created + this.o.fundHours * HOUR && h.seen === h.deep) {
        o.status = 'cancelling'; o.closedAt = now; o.why = 'not funded in time';
      }
    } else if (o.status === 'open' && now > o.expires) {
      o.status = 'cancelling'; o.closedAt = now; o.why = 'expired';
    }
    if (o.status === 'cancelling') {
      const p = await this._sweep(o.deposit, o.refund, null, null, 'refund', o.id);
      const h = p ? null : await this.holdings(o.deposit);
      if (p || (h && h.seen === 0n)) { o.status = 'refunded'; o.refundTx = p?.id ?? null; }
    }
    if (['refunded', 'done'].includes(o.status) && now < (o.closedAt ?? now) + this.o.watchDays * 86400) {
      const h = await this.holdings(o.deposit);       // coins sent after the order closed go back
      if (h.deep > 0n) await this._sweep(o.deposit, o.refund, null, null, 'late refund', o.id);
    }
    this.store.save();
  }

  async _take(t) {
    const now = this.now(), o = this.s.orders[t.order];
    if (t.status === 'funding') {
      const h = await this.holdings(t.deposit);
      if (h.deep >= BigInt(t.want)) {
        // Both sides are in: maker's deposit to the taker, taker's to the maker (excess back to whoever sent it).
        t.status = 'paying'; o.status = 'paying';
        this.store.save();
      } else if (now > t.expires) {
        if (h.seen > h.deep && now < t.expires + 6 * HOUR) return;   // a payment is on its way: give it time to confirm
        t.status = 'expired'; t.closedAt = now;
        if (o.status === 'reserved' && o.take === t.id) { o.status = 'open'; o.take = null; }
        this.log(`take ${t.id}: not paid in time; order ${o.id} is listed again`);
      }
    }
    if (t.status === 'paying') {
      const done = this.s.payouts;
      const has = (dep, kind) => Object.values(done).some(p => p.coin === dep.coin && p.index === dep.index && p.kind === kind);
      if (!has(o.deposit, 'trade')) await this._sweep(o.deposit, t.payout, BigInt(o.want), o.refund, 'trade', o.id);
      if (!has(t.deposit, 'trade')) await this._sweep(t.deposit, o.payout, BigInt(t.want), t.refund, 'trade', t.id);
      if (has(o.deposit, 'trade') && has(t.deposit, 'trade')) {
        t.status = 'paid'; t.closedAt = now; o.status = 'done'; o.closedAt = now;
        this.log(`order ${o.id}: traded`);
      }
    }
    if (['expired', 'paid'].includes(t.status) && now < (t.closedAt ?? now) + this.o.watchDays * 86400) {
      const h = await this.holdings(t.deposit);        // an expired take's coins, or anything sent late, go back
      if (h.deep > 0n) await this._sweep(t.deposit, t.refund, null, null, t.status === 'expired' ? 'refund' : 'late refund', t.id);
    }
    this.store.save();
  }

  // ------------------------------------------------------------------ views
  publicOrder(o) {
    const pays = Object.values(this.s.payouts).filter(p => p.ref === o.id || (o.take && p.ref === o.take))
      .map(p => ({ txid: p.id, coin: p.coin, kind: p.kind, to: p.to, amount: p.amount, status: p.status }));
    return { id: o.id, created: o.created, side: o.side, coin: o.coin, shbc: o.shbc, other: o.other, hours: o.hours,
      status: o.status, expires: o.expires, why: o.why ?? null, deposit: { coin: o.deposit.coin, address: o.deposit.address, amount: o.want },
      take: o.take, payouts: pays };
  }
  publicTake(t) {
    return { id: t.id, order: t.order, created: t.created, expires: t.expires, status: t.status,
      deposit: { coin: t.deposit.coin, address: t.deposit.address, amount: t.want } };
  }
  openOrders() {
    return Object.values(this.s.orders).filter(o => o.status === 'open').map(o => this.publicOrder(o));
  }
  /** What the escrow holds and owes per coin (anyone can check every deposit address against the chain). */
  async reserves() {
    const out = {};
    for (const coin of ['shbc', ...COINS]) out[coin] = { held: 0n, owed: 0n, addresses: [] };
    const live = [...Object.values(this.s.orders).filter(o => ['funding', 'open', 'reserved', 'paying', 'cancelling'].includes(o.status))
      .map(o => ({ dep: o.deposit, owed: o.status === 'funding' ? 0n : BigInt(o.want) })),
      ...Object.values(this.s.takes).filter(t => ['funding', 'paying'].includes(t.status)).map(t => ({ dep: t.deposit, owed: 0n }))];
    for (const { dep, owed } of live) {
      const h = await this.holdings(dep);
      const r = out[dep.coin];
      r.held += h.seen; r.owed += owed; r.addresses.push(dep.address);
    }
    return Object.fromEntries(Object.entries(out).map(([c, r]) => [c, { held: String(r.held), owed: String(r.owed), addresses: r.addresses }]));
  }
}
