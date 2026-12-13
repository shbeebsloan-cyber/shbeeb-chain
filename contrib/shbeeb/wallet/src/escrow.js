// Escrow trades (ESCROW.md): the server holds each side's deposit and pays both sides once both are in.
// Any two coins the server has a vault for (escrowVaults.js) can trade: an order gives `want` of one coin for `get`
// of another. Runs on the coin site (escrow-server.js). Nothing here trusts the client: every amount is read from
// the chains. Payouts are signed and written to disk before they are broadcast, so a restart never pays twice.
import fs from 'node:fs';
import { randomBytes } from 'node:crypto';
import { HDKey } from '@scure/bip32';
import { mnemonicToSeedSync } from '@scure/bip39';
import { sha256 } from '@noble/hashes/sha2.js';
import { hex } from '@scure/base';
import { COINS, market } from './coins.js';
import { utxoVault } from './escrowVaults.js';

const HOUR = 3600;
export const DEFAULTS = {
  takeMinutes: 60,          // a taker has this long to pay
  fundHours: 2,             // a maker has this long to fund a new order
  watchDays: 7,             // closed deposit addresses are still watched this long for late coins
  coinTypes: { shbc: 9733, btc: 0, ltc: 2, doge: 3, bch: 145 },
  feeBps: 0,                // trading fee in hundredths of a percent (50 = 0.5%), taken from what each side receives
  feeTo: {},                // { coin: address | 'gas' | [{ to: address | 'gas', share: percent }] } where trading fees go
                            //   'gas': the chain's gas station (ETH, POL, TRX) or the escrow's gas fund. No entry, no fee.
};
const LIVE_PAYOUT = ['pre', 'built', 'sent'];
/** Deposit index of each vault's gas fund: fees kept for gas on chains with no gas station (never used for orders). */
export const FUND_INDEX = 2_000_000_000;
/** Chains whose gas station pays token payouts: their 'gas' fees go straight into the station. */
const STATION_GAS = ['eth', 'pol', 'tron'];
const tokenHash = t => hex.encode(sha256(new TextEncoder().encode(String(t))));
const newId = () => randomBytes(8).toString('hex');
const units = (c, x) => BigInt(Math.round(x * COINS[c].unit));

/** A JSON file written atomically (write, fsync, rename): small, and no database to install. */
export function fileStore(path) {
  let state = { orders: {}, takes: {}, payouts: {}, next: {}, accounts: {} };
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
export function memStore() { return { state: { orders: {}, takes: {}, payouts: {}, next: {}, accounts: {} }, save() {} }; }

export class Escrow {
  /**
   * seed: BIP39 phrase or seed bytes (the escrow's own keys). vaults: { coin: vault } (escrowVaults.js), or the
   * older form: backends + nets for shbc/btc/ltc. store: fileStore / memStore.
   */
  constructor({ seed, vaults, backends, nets, store, now = () => Math.floor(Date.now() / 1000), opts = {}, log = () => {} }) {
    const bytes = typeof seed === 'string' ? mnemonicToSeedSync(seed.trim()) : seed;
    Object.assign(this, { seedBytes: bytes, root: HDKey.fromMasterSeed(bytes), store, now, log, o: { ...DEFAULTS, ...opts } });
    this.vaults = typeof vaults === 'function' ? vaults(this) : vaults
      || Object.fromEntries(Object.keys(backends).map(c => [c, utxoVault(c, { root: this.root, backend: backends[c], net: nets[c], coinType: this.o.coinTypes[c] })]));
    this.s = store.state;
    this.s.accounts ||= {};
    this._upgrade();
    this.busy = false;
  }

  /** State written by the first version (SHBC pairs, one transaction per payout) in today's shape. */
  _upgrade() {
    for (const o of Object.values(this.s.orders)) {
      if (o.get != null) continue;
      o.gives ||= o.side == 0 ? 'shbc' : o.coin; o.gets ||= o.side == 0 ? o.coin : 'shbc';
      o.get = String(o.side == 0 ? o.other : o.shbc);
    }
    for (const p of Object.values(this.s.payouts)) {
      if (p.txs) continue;
      p.txs = [{ id: p.id, raw: p.hex, to: p.to, amount: p.amount, fee: p.fee, inputs: p.inputs || [], state: p.status === 'sent' ? 'final' : undefined }];
      p.pre = [];
      p.status = p.status === 'sent' ? 'final' : 'built';
      delete p.hex;
    }
  }

  // ------------------------------------------------------------------ keys and chain reads
  vault(coin) { const v = this.vaults[coin]; if (!v) throw new Error(`${coin} is not traded here`); return v; }
  _newDeposit(coin) {
    const index = this.s.next[coin] ?? 0;
    this.s.next[coin] = index + 1;
    return { coin, index, address: this.vault(coin).address(index) };
  }
  _payoutsOf(dep) { return Object.values(this.s.payouts).filter(p => p.coin === dep.coin && p.index === dep.index); }
  /** What a deposit address holds: deep (confirmed enough to act on) and seen (incl. unconfirmed), in coin units. */
  async holdings(dep, except = null) {        // except: a payout being rebuilt (its inputs are free again)
    const mine = this._payoutsOf(dep);
    const spent = new Set(mine.filter(p => p.id !== except).flatMap(p => p.txs.flatMap(t => t.inputs || [])));
    const h = await this.vault(dep.coin).holdings(dep, spent);
    // token payout fees stay at the deposit address: they are not anyone's late coins
    const kept = mine.filter(p => p.status === 'final').reduce((a, p) => a + p.txs.reduce((b, t) => b + BigInt(t.kept || 0), 0n), 0n);
    if (kept) { h.deep = h.deep > kept ? h.deep - kept : 0n; h.seen = h.seen > kept ? h.seen - kept : 0n; }
    return h;
  }

  /**
   * Pay out what is confirmed at a deposit address: `amount` to `to` (network fee taken from it; null = all), the
   * rest to `rest`. Nothing new starts while an earlier payout from the same address is still settling.
   */
  async _sweep(dep, to, amount, rest, kind, ref, feeBps = 0) {
    if (this._payoutsOf(dep).some(p => LIVE_PAYOUT.includes(p.status) || p.status === 'stuck')) return null;
    const h = await this.holdings(dep);
    if (h.deep <= 0n) return null;
    const house = kind === 'trade' || kind === 'rental' ? this._fee(dep.coin, amount, feeBps) : null;   // refunds carry no fee
    const outs = this._outs({ to, amount: amount == null ? null : String(amount), rest, house });
    const b = await this.vault(dep.coin).build(dep, outs, h);
    if (!b) { this.log(`${kind} ${ref}: ${dep.coin} payout too small to send (${h.deep})`); return null; }
    const p = { id: newId(), coin: dep.coin, index: dep.index, kind, ref, to, amount: amount == null ? null : String(amount), rest: rest || null,
      house, at: this.now(), status: b.pre ? 'pre' : 'built', pre: b.pre || [], txs: b.txs || [] };
    this.s.payouts[p.id] = p;
    this.store.save();                                    // recorded before anything leaves
    await this._advance(p);
    return p;
  }

  /** The trading fee on a payout of `amount`, or null (no fee rate, or no fee address for this coin). */
  _fee(coin, amount, rate) {
    const spec = this.o.feeTo?.[coin], bps = BigInt(rate || 0);
    if (!spec || !bps || amount == null) return null;
    const fee = (BigInt(amount) * bps) / 10_000n;
    if (fee <= 0n) return null;
    const dest = to => (to === 'gas' ? this.gasAddress(coin) : to);
    if (!Array.isArray(spec)) return { to: dest(spec), amount: String(fee) };
    let left = fee;
    const out = spec.map((x, i) => {
      const a = i === spec.length - 1 ? left : (fee * BigInt(Math.round(x.share * 100))) / 10_000n;
      left -= a;
      return { to: dest(x.to), amount: String(a) };
    }).filter(x => BigInt(x.amount) > 0n);
    return out.length === 1 ? out[0] : out;
  }
  /** Where a coin's 'gas' share of the fees goes. */
  gasAddress(coin) {
    const v = this.vault(coin);
    return STATION_GAS.includes(coin) && v.stationAddress ? v.stationAddress : v.address(FUND_INDEX);
  }
  _outs({ to, amount, rest, house }) {
    const outs = [{ to, amount }];
    if (rest) outs.push({ to: rest, rest: true });
    if (house) outs.house = house;
    return outs;
  }

  /** Moves one payout along: gas first (tokens), then its transactions, until every one is final. */
  async _advance(p) {
    const v = this.vault(p.coin), dep = { coin: p.coin, index: p.index, address: v.address(p.index) };
    const send = async list => {
      for (let i = 0; i < list.length; i++) {
        if (list[i].state === 'final') continue;
        const st = list[i].state ? await v.status(list[i]) : null;
        if (st === 'final') { list[i].state = 'final'; this.store.save(); continue; }
        if (st === 'failed') { p.status = 'stuck'; this.log(`${p.kind} ${p.ref}: ${p.coin} transaction ${list[i].id} failed on chain; needs a look`); this.store.save(); return false; }
        if (st === 'pending') continue;
        if (st === 'dropped') { list[i] = { ...(await v.resign(dep, list[i])), state: undefined }; this.store.save(); }
        try { await v.broadcast(list[i]); list[i].state = 'sent'; list[i].sentAt ||= this.now(); }
        catch (e) {
          // A transaction nodes will never relay (a dust output, too low a fee) is rebuilt from the deposit as it is now;
          // it was never accepted, so the new one spends the same coins and there is nothing to double-pay.
          if (list === p.txs && p.txs.length === 1 && !list[i].state && v.utxo && /\bdust\b|min relay fee not met/.test(e.message)) {
            const b = await v.build(dep, this._outs(p), await this.holdings(dep, p.id));
            if (b?.txs?.length) { p.txs = b.txs; this.store.save(); this.log(`${p.kind} ${p.ref}: rebuilt (${e.message.slice(-40)})`); return false; }
          }
          this.log(`${p.kind} ${p.ref}: broadcast failed, will retry: ${e.message}`);
        }
        this.store.save();
      }
      if (list.every(t => t.state === 'sent' || t.state === 'final')) {      // a fresh look: some settle at once (UTXO)
        for (const t of list) if (t.state === 'sent' && (await v.status(t)) === 'final') t.state = 'final';
      }
      return list.every(t => t.state === 'final');
    };
    if (p.status === 'pre' && await send(p.pre)) {
      const h = await this.holdings(dep);
      const b = await v.build(dep, this._outs(p), h);
      if (!b) { p.status = 'stuck'; this.log(`${p.kind} ${p.ref}: nothing to pay after the gas arrived`); }
      else if (b.pre) p.pre.push(...b.pre);                            // gas price rose: top up again
      else { p.txs = b.txs; p.status = 'built'; }
      this.store.save();
    }
    if (p.status === 'built' || p.status === 'sent') {
      if (await send(p.txs)) { p.status = 'final'; this.log(`${p.kind} ${p.ref}: paid ${p.coin} to ${p.to}`); }
      else if (p.status === 'built' && p.txs.every(t => t.state)) p.status = 'sent';
      this.store.save();
    }
  }

  // ------------------------------------------------------------------ accounts (API keys)
  /** A new API key. `addresses`: { coin: address } used as payout and refund address when a request leaves them out. */
  createKey({ label = '', addresses = {} } = {}) {
    const clean = {};
    for (const [c, a] of Object.entries(addresses || {})) {
      if (!this.vaults[c] || !a) continue;
      if (!this.vaults[c].validAddress(a)) throw new Error(`${c} address is not valid`);
      clean[c] = String(a);
    }
    const id = randomBytes(6).toString('hex'), secret = randomBytes(24).toString('hex');
    this.s.accounts[id] = { id, keyHash: tokenHash(secret), label: String(label).slice(0, 60), created: this.now(), addresses: clean };
    this.store.save();
    return { key: `shbk_${id}_${secret}`, account: this.publicAccount(this.s.accounts[id]) };
  }
  /** The account an Authorization header belongs to, null without one; throws on a bad or revoked key. */
  account(header) {
    if (!header) return null;
    const m = String(header).match(/^Bearer\s+shbk_([0-9a-f]{12})_([0-9a-f]{48})$/);
    const a = m && this.s.accounts[m[1]];
    if (!a || a.revoked || a.keyHash !== tokenHash(m[2])) throw new Error('invalid API key');
    return a;
  }
  setAddresses(acct, addresses) {
    for (const [c, a] of Object.entries(addresses || {})) {
      if (!this.vaults[c]) continue;
      if (a && !this.vaults[c].validAddress(a)) throw new Error(`${c} address is not valid`);
      if (a) acct.addresses[c] = String(a); else delete acct.addresses[c];
    }
    this.store.save();
    return this.publicAccount(acct);
  }
  revoke(acct) { acct.revoked = this.now(); this.store.save(); return { revoked: true }; }
  publicAccount(a) { return { id: a.id, label: a.label, created: a.created, addresses: a.addresses, revoked: a.revoked || null }; }
  mine(acct) {
    return { account: this.publicAccount(acct),
      orders: Object.values(this.s.orders).filter(o => o.account === acct.id).sort((a, b) => b.created - a.created).slice(0, 200).map(o => this.publicOrder(o)),
      takes: Object.values(this.s.takes).filter(t => t.account === acct.id).sort((a, b) => b.created - a.created).slice(0, 200).map(t => this.publicTake(t)) };
  }

  // ------------------------------------------------------------------ requests
  _addr(coin, given, acct, what) {
    const a = given || acct?.addresses?.[coin];
    if (!a) throw new Error(`${what} address for ${COINS[coin].symbol} is missing${acct ? ' (add it to the API key or send it)' : ''}`);
    if (!this.vault(coin).validAddress(String(a))) throw new Error(`${what} is not a valid ${COINS[coin].symbol} address`);
    return String(a);
  }
  _amount(coin, v) {
    let n;
    try { n = BigInt(v); } catch { throw new Error('amounts are whole numbers in the coin\'s smallest unit'); }
    const c = COINS[coin];
    if (n < units(coin, c.min)) throw new Error(`at least ${c.min} ${c.symbol}`);
    const max = this.o.limits?.[coin] != null ? BigInt(this.o.limits[coin]) : units(coin, c.max);   // opts.limits: per coin, in units
    if (n > max) throw new Error(`at most ${Number(max) / c.unit} ${c.symbol} per order (escrow limit)`);
    return n;
  }
  /**
   * New order: { give: coin, give_amount, get: coin, get_amount, hours, payout, refund }. The older SHBC-only form
   * { side, coin, shbc, other } still works: side 0 sells SHBC for `coin`, side 1 buys SHBC with it.
   */
  createOrder(body = {}, acct = null) {
    let { give, give_amount: ga, get, get_amount: gm } = body;
    if (give == null && body.side != null) {
      if (![0, 1].includes(Number(body.side))) throw new Error('side must be 0 (sell SHBC) or 1 (buy SHBC)');
      [give, get] = Number(body.side) === 0 ? ['shbc', body.coin] : [body.coin, 'shbc'];
      [ga, gm] = Number(body.side) === 0 ? [body.shbc, body.other] : [body.other, body.shbc];
    }
    if (!this.vaults[give] || !this.vaults[get]) throw new Error(`coins must be among ${Object.keys(this.vaults).join(', ')}`);
    if (give === get) throw new Error('pick two different coins');
    const want = this._amount(give, ga), getN = this._amount(get, gm);
    const hours = Math.min(Math.max(Number(body.hours) || 24, 1), 168);
    const token = randomBytes(16).toString('hex');
    const o = { id: newId(), created: this.now(), gives: give, gets: get, want: String(want), get: String(getN), hours,
      payout: this._addr(get, body.payout, acct, 'payout'), refund: this._addr(give, body.refund, acct, 'refund'),
      tokenHash: tokenHash(token), deposit: this._newDeposit(give), status: 'funding', expires: null, take: null, account: acct?.id || null,
      feeBps: Number(this.o.feeBps || 0) };                // the rate when it was posted: a later change never touches it
    this.s.orders[o.id] = o;
    this.store.save();
    return { ...this.publicOrder(o), token };
  }

  cancel(id, token, acct = null) {
    const o = this.s.orders[id];
    if (!o) throw new Error('no such order');
    if (!(acct && o.account === acct.id) && o.tokenHash !== tokenHash(token)) throw new Error('wrong token');
    if (o.status === 'reserved') throw new Error('someone is paying for this order right now; try again after their time runs out');
    if (!['funding', 'open'].includes(o.status)) throw new Error(`the order is ${o.status}`);
    o.status = 'cancelling'; o.closedAt = this.now();
    this.store.save();
    return this.publicOrder(o);
  }

  take(id, body = {}, acct = null) {
    const o = this.s.orders[id];
    if (!o || o.status !== 'open') throw new Error(o ? `the order is ${o.status}` : 'no such order');
    if (acct && o.account === acct.id) throw new Error('that is your own order');
    const token = randomBytes(16).toString('hex');
    const gives = o.gets, gets = o.gives;     // the taker pays what the maker wants
    const t = { id: newId(), order: o.id, created: this.now(), expires: this.now() + this.o.takeMinutes * 60,
      gives, gets, payout: this._addr(gets, body.payout, acct, 'payout'), refund: this._addr(gives, body.refund, acct, 'refund'),
      tokenHash: tokenHash(token), deposit: this._newDeposit(gives), want: o.get, status: 'funding', account: acct?.id || null };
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
      for (const p of Object.values(this.s.payouts)) if (LIVE_PAYOUT.includes(p.status)) await this._safe(`payout ${p.id}`, () => this._advance(p));
      for (const o of Object.values(this.s.orders)) await this._safe(`order ${o.id}`, () => this._order(o));
      for (const t of Object.values(this.s.takes)) await this._safe(`take ${t.id}`, () => this._take(t));
    } finally { this.busy = false; }
  }
  async _safe(what, f) { try { await f(); } catch (e) { this.log(`${what}: ${e.message}`); } }
  _settling(dep) { return this._payoutsOf(dep).some(p => LIVE_PAYOUT.includes(p.status)); }
  _watching(x, now) { return now < (x.closedAt ?? now) + this.o.watchDays * 86400; }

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
    if (['refunded', 'done'].includes(o.status) && this._watching(o, now) && !this._settling(o.deposit)) {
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
      const has = (dep, kind) => this._payoutsOf(dep).some(p => p.kind === kind);
      if (!has(o.deposit, 'trade')) await this._sweep(o.deposit, t.payout, BigInt(o.want), o.refund, 'trade', o.id, o.feeBps);
      if (!has(t.deposit, 'trade')) await this._sweep(t.deposit, o.payout, BigInt(t.want), t.refund, 'trade', t.id, o.feeBps);
      if (has(o.deposit, 'trade') && has(t.deposit, 'trade')) {
        t.status = 'paid'; t.closedAt = now; o.status = 'done'; o.closedAt = now;
        this.log(`order ${o.id}: traded`);
      }
    }
    if (['expired', 'paid'].includes(t.status) && this._watching(t, now) && !this._settling(t.deposit)) {
      const h = await this.holdings(t.deposit);        // an expired take's coins, or anything sent late, go back
      if (h.deep > 0n) await this._sweep(t.deposit, t.refund, null, null, t.status === 'expired' ? 'refund' : 'late refund', t.id);
    }
    this.store.save();
  }

  // ------------------------------------------------------------------ views
  _pays(ids) {
    return Object.values(this.s.payouts).filter(p => p.ref && ids.includes(p.ref)).flatMap(p => p.txs.map(t => ({ txid: t.id, coin: p.coin, kind: t.house === true ? 'fee' : p.kind,
      to: t.to, amount: t.amount, status: p.status === 'stuck' ? 'stuck' : t.state ? 'sent' : 'built' })));
  }
  publicOrder(o) {
    const m = market(o.gives, o.gets), ask = o.gives === m.base;
    const base = ask ? o.want : o.get, quote = ask ? o.get : o.want;
    const price = Number(((Number(quote) / COINS[m.quote].unit) / (Number(base) / COINS[m.base].unit)).toPrecision(12));
    const out = { id: o.id, created: o.created, give: o.gives, give_amount: o.want, get: o.gets, get_amount: o.get,
      market: m.id, type: ask ? 'ask' : 'bid', base_amount: base, quote_amount: quote, price,
      fee_bps: { maker: this.o.feeTo?.[o.gets] ? Number(o.feeBps || 0) : 0, taker: this.o.feeTo?.[o.gives] ? Number(o.feeBps || 0) : 0 },
      hours: o.hours, status: o.status, expires: o.expires, why: o.why ?? null,
      deposit: { coin: o.deposit.coin, address: o.deposit.address, amount: o.want }, take: o.take, payouts: this._pays([o.id, o.take]) };
    if (o.gives === 'shbc' || o.gets === 'shbc') Object.assign(out, { side: o.gives === 'shbc' ? 0 : 1, coin: o.gives === 'shbc' ? o.gets : o.gives,
      shbc: o.gives === 'shbc' ? o.want : o.get, other: o.gives === 'shbc' ? o.get : o.want });
    return out;
  }
  publicTake(t) {
    return { id: t.id, order: t.order, created: t.created, expires: t.expires, status: t.status, give: t.gives, get: t.gets,
      deposit: { coin: t.deposit.coin, address: t.deposit.address, amount: t.want }, payouts: this._pays([t.id]) };
  }
  openOrders(mkt) {
    return Object.values(this.s.orders).filter(o => o.status === 'open').map(o => this.publicOrder(o)).filter(o => !mkt || o.market === mkt);
  }
  /** Bid/ask book of one market: asks cheapest first, bids highest first. */
  book(mkt) {
    const list = this.openOrders(mkt);
    return { market: mkt, asks: list.filter(o => o.type === 'ask').sort((a, b) => a.price - b.price),
      bids: list.filter(o => o.type === 'bid').sort((a, b) => b.price - a.price) };
  }
  /** Every market with an open order, with its best bid and ask. */
  markets() {
    const by = {};
    for (const o of this.openOrders()) {
      const m = by[o.market] ||= { market: o.market, orders: 0, best_ask: null, best_bid: null };
      m.orders++;
      if (o.type === 'ask' && (m.best_ask == null || o.price < m.best_ask)) m.best_ask = o.price;
      if (o.type === 'bid' && (m.best_bid == null || o.price > m.best_bid)) m.best_bid = o.price;
    }
    return Object.values(by);
  }
  /** Filled trades of one market (or all), newest first: price, size, and which side the taker was on. */
  trades(mkt, limit = 100) {
    return Object.values(this.s.orders).filter(o => o.status === 'done' && o.closedAt)
      .map(o => { const p = this.publicOrder(o);
        return { id: o.id, market: p.market, price: p.price, base_amount: p.base_amount, quote_amount: p.quote_amount,
          side: p.type === 'ask' ? 'buy' : 'sell', time: o.closedAt }; })
      .filter(t => !mkt || t.market === mkt).sort((a, b) => b.time - a.time).slice(0, Math.max(1, Math.min(1000, Number(limit) || 100)));
  }
  /** 24-hour summary of a market: last price, change, high, low and volume (base and quote units). */
  ticker(mkt) {
    const now = this.now(), all = this.trades(mkt, 1000), day = all.filter(t => t.time > now - 86_400);
    const before = all.find(t => t.time <= now - 86_400);
    const last = all[0]?.price ?? null, open = before?.price ?? day[day.length - 1]?.price ?? null;
    const b = this.book(mkt);
    return { market: mkt, last, change: last != null && open ? Number(((last / open - 1) * 100).toFixed(2)) : null,
      high: day.length ? Math.max(...day.map(t => t.price)) : null, low: day.length ? Math.min(...day.map(t => t.price)) : null,
      volume_base: String(day.reduce((a, t) => a + BigInt(t.base_amount), 0n)), volume_quote: String(day.reduce((a, t) => a + BigInt(t.quote_amount), 0n)),
      trades: day.length, best_ask: b.asks[0]?.price ?? null, best_bid: b.bids[0]?.price ?? null };
  }
  coins() {
    return Object.keys(this.vaults).map(c => ({ coin: c, symbol: COINS[c].symbol, name: COINS[c].name, unit: COINS[c].unit,
      min: COINS[c].min, max: COINS[c].max, confirmations: COINS[c].conf, fee: COINS[c].fee ?? null,
      trade_fee_bps: this.o.feeTo?.[c] ? Number(this.o.feeBps || 0) : 0 }));
  }
  /** What the escrow holds and owes per coin (anyone can check every deposit address against the chain). */
  async reserves() {
    const out = {};
    for (const coin of Object.keys(this.vaults)) out[coin] = { held: 0n, owed: 0n, addresses: [], station: this.vaults[coin].station || null, gas: this.gasAddress(coin) };
    const live = [...Object.values(this.s.orders).filter(o => ['funding', 'open', 'reserved', 'paying', 'cancelling'].includes(o.status))
      .map(o => ({ dep: o.deposit, owed: o.status === 'funding' ? 0n : BigInt(o.want) })),
      ...Object.values(this.s.takes).filter(t => ['funding', 'paying'].includes(t.status)).map(t => ({ dep: t.deposit, owed: 0n }))];
    for (const { dep, owed } of live) {
      const r = out[dep.coin];
      if (!r) continue;
      const h = await this.holdings(dep).catch(() => ({ seen: 0n }));
      r.held += h.seen; r.owed += owed; r.addresses.push(dep.address);
    }
    return Object.fromEntries(Object.entries(out).map(([c, r]) => [c, { held: String(r.held), owed: String(r.owed), addresses: r.addresses, station: r.station, gas: r.gas }]));
  }
  /** Trading fees sent to the fee addresses, per coin (UTXO coins: the fee output; tokens: fee plus gas fee). */
  fees() {
    const out = {}, gas = {};
    const add = (m, c, a) => { m[c] = String(BigInt(m[c] || 0) + a); };
    for (const p of Object.values(this.s.payouts)) {
      if (p.status !== 'final') continue;
      for (const t of p.txs) {
        const list = t.house === true ? [{ to: t.to, amount: t.amount }] : [].concat(t.house || []);
        for (const x of list) { add(out, p.coin, BigInt(x.amount)); if (x.to === this.gasAddress(p.coin)) add(gas, p.coin, BigInt(x.amount)); }
      }
    }
    return { fee_bps: Number(this.o.feeBps || 0), paid: out, to_gas: gas };
  }
}
