// GPU rentals (RENTALS.md): sellers list a rig (GPU and/or CPU) with a price per hour in SHBC, BTC, LTC or USDC
// (Polygon); a renter pays into the escrow and the rig mines Shbeeb Coin to the renter's address through the Shbeeb
// pool. Nobody gets commands on anybody's machine: the rig's agent only ever learns which address to mine to.
//
// The pool is the meter. Every share carries an address and a worker name, so the work a rig delivered to a renter
// is the share work credited to the renter's address by workers named after the rental. Idle rigs mine for their
// seller under their own worker name, which is how a listing's speed is measured (by the pool, not typed in).
// When a rental ends the seller is paid for the work delivered, up to the price, and the rest goes back to the
// renter: downtime and a slower rig are never charged. Coins sit at an escrow deposit address until then.
import { randomBytes } from 'node:crypto';
import { sha256 } from '@noble/hashes/sha2.js';
import { hex } from '@scure/base';
import { COINS } from './coins.js';

export const RENT_COINS = ['shbc', 'btc', 'ltc', 'usdcpol'];
export const RENT_DEFAULTS = {
  feeBps: 300,             // the rental fee: 3% of what the seller is paid (trades have their own, FEE_BPS)
  payMinutes: 60,          // a renter has this long to pay before the rig is free again
  maxHours: 72,
  onlineSeconds: 60,       // a rig is online if its agent checked in this recently (it checks in every ~15 s)
  rateWindow: 3600,        // a rig's speed: its idle share work over the last hour
  offlineMinutes: 30,      // a running rental with no shares this long ends early (unpaid time goes back)
  tolerance: 0.9,          // delivering 90% of the measured speed counts as full delivery (share luck)
  settleSeconds: 120,      // after a rental ends, wait for the last shares before billing
  measureSeconds: 600,     // a speed counts once the pool has seen this long of the rig's mining
  remeasureDays: 7,        // a rent-only rig mines for its seller again briefly to refresh an older speed
};
const tokenHash = t => hex.encode(sha256(new TextEncoder().encode(String(t))));
const newId = () => randomBytes(8).toString('hex');
const clean = (s, n) => String(s ?? '').replace(/[^\p{L}\p{N} ._()#+-]/gu, '').trim().slice(0, n);

export class Rentals {
  /** escrow: the Escrow (keys, deposits, payouts, fees). pool: base URL of the Shbeeb pool (…/coin). */
  constructor(escrow, { pool, fetch: f = globalThis.fetch, opts = {} } = {}) {
    Object.assign(this, { e: escrow, pool: String(pool || '').replace(/\/+$/, ''), fetch: f, o: { ...RENT_DEFAULTS, ...opts } });
    escrow.s.rigs ||= {};
    escrow.s.rentals ||= {};
    this.busy = false;
  }
  get s() { return this.e.s; }
  now() { return this.e.now(); }
  coins() { return RENT_COINS.filter(c => this.e.vaults[c]); }

  // ------------------------------------------------------------------ sellers
  _rigFields(body, rig = {}) {
    const name = body.name != null ? clean(body.name, 40) : rig.name;
    if (!name) throw new Error('give the rig a name');
    const addresses = { ...(rig.addresses || {}) }, prices = { ...(rig.prices || {}) };
    for (const c of this.coins()) {
      const a = body.addresses?.[c];
      if (a !== undefined) {
        if (a && !this.e.vault(c).validAddress(String(a))) throw new Error(`the ${COINS[c].symbol} payout address is not valid`);
        if (a) addresses[c] = String(a); else delete addresses[c];
      }
      const p = body.prices?.[c];
      if (p !== undefined) {
        if (p === null || p === '' || p === '0') { delete prices[c]; continue; }
        let n;
        try { n = BigInt(p); } catch { throw new Error('prices are whole numbers in the coin\'s smallest unit, per hour'); }
        if (n <= 0n) throw new Error('prices must be above zero');
        prices[c] = String(n);
      }
    }
    if (!addresses.shbc) throw new Error('an SHBC address is needed: idle mining and SHBC payouts go there');
    const hw = body.hardware || rig.hardware || {};
    return { name, addresses, prices, hardware: { gpu: clean(hw.gpu, 60), cpu: clean(hw.cpu, 60) },
      listed: body.listed != null ? !!body.listed : rig.listed ?? true,
      idle: body.idle != null ? (body.idle === 'off' ? 'off' : 'mine') : rig.idle || 'mine' };   // off: rent only, no mining while free
  }
  /** A new rig: { name, addresses: { shbc, btc?, ltc?, usdcpol? }, prices: { coin: units per hour }, hardware }. */
  registerRig(body = {}) {
    const f = this._rigFields(body);
    const id = randomBytes(5).toString('hex'), secret = randomBytes(24).toString('hex');
    this.s.rigs[id] = { id, ...f, tokenHash: tokenHash(secret), created: this.now(), lastSeen: 0, rate: 0, rateAt: 0, stats: null };
    this.e.store.save();
    return { token: `shbr_${id}_${secret}`, rig: this.publicRig(this.s.rigs[id]) };
  }
  /** The rig an Authorization header belongs to; throws on a bad token. */
  rigFor(header) {
    const m = String(header || '').match(/^Bearer\s+shbr_([0-9a-f]{10})_([0-9a-f]{48})$/);
    const r = m && this.s.rigs[m[1]];
    if (!r || r.removed || r.tokenHash !== tokenHash(m[2])) throw Object.assign(new Error('invalid rig token'), { code: 401 });
    return r;
  }
  updateRig(rig, body = {}) {
    Object.assign(rig, this._rigFields(body, rig));
    this.e.store.save();
    return this.publicRig(rig);
  }
  removeRig(rig) {
    if (this._active(rig)) throw new Error('the rig has a rental in progress; it can be removed once that ends');
    rig.removed = this.now(); rig.listed = false;
    this.e.store.save();
    return { removed: true };
  }
  /**
   * The agent's check-in (every ~15 s): where to mine. Never a command: an address, a worker name and the mode.
   * stats: { gpu: H/s, cpu: H/s } as the agent's miners report them (shown to the seller only; billing uses the pool).
   */
  agent(rig, stats = {}, bye = false) {
    if (bye) {                       // the dashboard is closing: off the list now, not when the check-ins stop
      rig.lastSeen = 0;
      rig.stats = null;
      return { ok: true, online: false };
    }
    rig.lastSeen = this.now();
    rig.stats = { gpu: Number(stats.gpu) || 0, cpu: Number(stats.cpu) || 0 };
    const r = this._active(rig);
    const job = r && r.status === 'running'
      ? { address: r.address, worker: `r${r.id}`, rental: { id: r.id, ends: r.ends, coin: r.coin, amount: r.amount } }
      : rig.idle === 'off' && !this._needsMeasure(rig)
        ? { address: null, worker: null, rental: null }                  // rent only: the miners rest until a renter pays
        : { address: rig.addresses.shbc, worker: `rig${rig.id}`, rental: null, measuring: this._needsMeasure(rig) };
    return { ...job, mining: !!job.address, mode: 'public', pool: this.pool, rig: this.publicRig(rig, true) };
  }
  /** A rig without a recent enough speed has to mine for its seller for a while (the pool measures it), even rent-only. */
  _needsMeasure(rig) {
    return !(rig.rate > 0) || !rig.rateFresh || this.now() - rig.rateFresh > this.o.remeasureDays * 86400;
  }
  /** The seller ends the rental on their rig now: paid for the work delivered so far, the renter gets the rest back. */
  sellerStop(rig) {
    const r = this._active(rig);
    if (!r) throw new Error('the rig has no rental right now');
    if (r.status === 'funding') { r.status = 'cancelled'; r.closedAt = this.now(); r.why = 'cancelled by the seller'; }
    else if (r.status === 'running') { r.stopped = this.now(); r.why = 'ended by the seller'; }
    else throw new Error('the rental has already ended and is being settled');
    this.e.log(`rental ${r.id}: ${r.why}`);
    this.e.store.save();
    return this.publicRental(r);
  }
  _active(rig) {
    return Object.values(this.s.rentals).find(r => r.rig === rig.id && ['funding', 'running', 'settling'].includes(r.status)) || null;
  }
  online(rig) { return this.now() - (rig.lastSeen || 0) <= this.o.onlineSeconds; }

  // ------------------------------------------------------------------ renters
  /** New rental: { rig, hours, coin, address (SHBC, where the mined coins go), refund (for BTC/LTC/USDC; SHBC: address) }. */
  createRental(body = {}) {
    const rig = this.s.rigs[String(body.rig || '')];
    if (!rig || rig.removed || !rig.listed) throw new Error('no such rig');
    if (!this.online(rig)) throw new Error('that rig is offline right now');
    if (!(rig.rate > 0)) throw new Error('that rig has no measured speed yet; try again in a few minutes');
    if (this._active(rig)) throw new Error('that rig is rented right now');
    const coin = String(body.coin || '');
    if (!this.coins().includes(coin) || !rig.prices[coin] || !rig.addresses[coin]) throw new Error('this rig does not take that coin');
    const hours = Math.floor(Number(body.hours));
    if (!(hours >= 1 && hours <= this.o.maxHours)) throw new Error(`rent for 1 to ${this.o.maxHours} hours`);
    const address = String(body.address || '');
    if (!this.e.vault('shbc').validAddress(address)) throw new Error('enter the SHBC address the mined coins should go to');
    const refund = coin === 'shbc' ? String(body.refund || address) : String(body.refund || '');
    if (!this.e.vault(coin).validAddress(refund)) throw new Error(`enter a ${COINS[coin].symbol} address for refunds (unused time goes back there)`);
    const amount = BigInt(rig.prices[coin]) * BigInt(hours), c = COINS[coin];
    if (amount < BigInt(Math.round(c.min * c.unit))) throw new Error(`that is under the ${c.min} ${c.symbol} minimum; rent for more hours`);
    const max = this.e.o.limits?.[coin] != null ? BigInt(this.e.o.limits[coin]) : BigInt(Math.round(c.max * c.unit));   // the escrow's limit
    if (amount > max) throw new Error(`that is over the ${Number(max) / c.unit} ${c.symbol} limit per payment; rent for fewer hours`);
    const token = randomBytes(16).toString('hex');
    const r = { id: newId(), rig: rig.id, created: this.now(), hours, coin, amount: String(amount), address, refund,
      payout: rig.addresses[coin], deposit: this.e._newDeposit(coin), tokenHash: tokenHash(token), status: 'funding',
      payBy: this.now() + this.o.payMinutes * 60, rate: rig.rate, feeBps: Number(this.o.feeBps || 0) };
    this.s.rentals[r.id] = r;
    this.e.store.save();
    return { ...this.publicRental(r), token };
  }
  stop(id, token) {
    const r = this.s.rentals[id];
    if (!r) throw new Error('no such rental');
    if (r.tokenHash !== tokenHash(token)) throw new Error('wrong token');
    if (r.status === 'funding') { r.status = 'cancelled'; r.closedAt = this.now(); }
    else if (r.status === 'running') { r.stopped = this.now(); r.why = 'stopped by the renter'; }
    else throw new Error(`the rental is ${r.status}`);
    this.e.store.save();
    return this.publicRental(r);
  }

  // ------------------------------------------------------------------ the meter
  async _work(address, prefix, since, until) {
    const q = new URLSearchParams({ address, prefix, since: String(since), until: String(until) });
    const r = await this.fetch(`${this.pool}/api/worker?${q}`);
    const j = await r.json();
    if (!r.ok) throw new Error(`pool: ${j.error || r.status}`);
    return j;
  }
  async _measure(rig, now) {
    const w = await this._work(rig.addresses.shbc, `rig${rig.id}`, now - this.o.rateWindow, now + 60);
    const span = w.first ? Math.min(this.o.rateWindow, now - w.first + (w.share_seconds || 10)) : this.o.rateWindow;
    if (w.shares >= 3 && now - w.last < 900) {
      rig.rate = w.guesses / Math.max(span, 60);
      if (span >= this.o.measureSeconds) rig.rateFresh = now;           // long enough to trust
    } else if (rig.idle !== 'off') rig.rate = 0;                         // meant to be mining for its seller, but isn't
    rig.rateAt = now;                                                    // (a rent-only rig keeps its last speed)
  }
  /** What the seller is paid for a rental (units), from the work delivered. */
  bill(r, delivered, elapsed) {
    const planned = r.hours * 3600, el = Math.max(0, Math.min(elapsed, planned));
    const expected = r.rate * el * this.o.tolerance;
    const share = expected > 0 ? Math.min(1, delivered / expected) : 0;
    const ppm = BigInt(Math.floor(share * (el / planned) * 1e6));          // parts per million of the price
    return (BigInt(r.amount) * ppm) / 1_000_000n;
  }

  /** Move every rig and rental along. Call every ~20 s (after Escrow.tick, which sends the payouts). */
  async tick() {
    if (this.busy) return;
    this.busy = true;
    const safe = async (what, f) => { try { await f(); } catch (e) { this.e.log(`${what}: ${e.message}`); } };
    try {
      const now = this.now();
      for (const rig of Object.values(this.s.rigs)) {
        if (rig.removed || !this.online(rig) || this._active(rig)?.status === 'running') continue;
        if (now - (rig.rateAt || 0) >= 300) await safe(`rig ${rig.id}`, () => this._measure(rig, now));
      }
      for (const r of Object.values(this.s.rentals)) await safe(`rental ${r.id}`, () => this._rental(r));
      this.e.store.save();
    } finally { this.busy = false; }
  }
  async _rental(r) {
    const now = this.now(), e = this.e;
    if (r.status === 'funding') {
      const h = await e.holdings(r.deposit);
      if (h.deep >= BigInt(r.amount)) {
        Object.assign(r, { status: 'running', started: now, ends: now + r.hours * 3600, paidAt: now });
        e.log(`rental ${r.id}: paid, rig ${r.rig} now mines for ${r.address}`);
      } else if (now > r.payBy) {
        if (h.seen > h.deep && now < r.payBy + 6 * 3600) return;           // a payment is confirming: give it time
        r.status = 'expired'; r.closedAt = now;
      }
    }
    if (r.status === 'running') {
      if (now - (r.meteredAt || 0) >= 60) {
        const w = await this._work(r.address, `r${r.id}`, r.started, now + 60);
        Object.assign(r, { delivered: w.guesses, shares: w.shares, lastShare: w.last, meteredAt: now });
        const recent = await this._work(r.address, `r${r.id}`, now - 600, now + 60);
        r.liveRate = recent.guesses / Math.min(600, Math.max(60, now - r.started));
      }
      const quiet = now - (r.lastShare || r.started);
      if (now >= r.ends) r.endedAt = r.ends;
      else if (r.stopped) r.endedAt = r.stopped;
      else if (quiet > this.o.offlineMinutes * 60 && now - r.started > this.o.offlineMinutes * 60) { r.endedAt = now; r.why = 'the rig went offline'; }
      if (r.endedAt) { r.status = 'settling'; e.log(`rental ${r.id}: ended (${r.why || 'time is up'}), settling`); }
    }
    if (r.status === 'settling' && now >= r.endedAt + this.o.settleSeconds && !e._payoutsOf(r.deposit).length) {
      const w = await this._work(r.address, `r${r.id}`, r.started, r.endedAt + 60);
      r.delivered = w.guesses; r.shares = w.shares;
      const pay = this.bill(r, w.guesses, r.endedAt - r.started);
      r.billed = String(pay);
      const p = pay > 0n
        ? await e._sweep(r.deposit, r.payout, pay, r.refund, 'rental', r.id, r.feeBps)
        : await e._sweep(r.deposit, r.refund, null, null, 'refund', r.id);
      if (p) {
        r.status = 'done'; r.closedAt = now; e.log(`rental ${r.id}: billed ${pay} of ${r.amount} ${r.coin}`);
        const rig = this.s.rigs[r.rig], el = r.endedAt - r.started;
        if (rig && el >= 1800 && w.shares >= 3) { rig.rate = w.guesses / el; rig.rateFresh = rig.rateAt = now; }   // a rental is a measurement too
      }
    }
    if (['expired', 'cancelled', 'done'].includes(r.status) && now < (r.closedAt || now) + 7 * 86400 && !e._settling(r.deposit)) {
      const h = await e.holdings(r.deposit);                                 // late or unused coins go back
      if (h.deep > 0n) await e._sweep(r.deposit, r.refund, null, null, r.status === 'done' ? 'late refund' : 'refund', r.id);
    }
  }

  // ------------------------------------------------------------------ views
  publicRig(rig, mine = false) {
    const r = this._active(rig);
    const out = { id: rig.id, name: rig.name, hardware: rig.hardware, online: this.online(rig), listed: rig.listed && !rig.removed,
      hashrate: rig.rate, measured: rig.rateAt || null, prices: rig.prices, coins: Object.keys(rig.prices).filter(c => rig.addresses[c]),
      status: r ? (r.status === 'funding' ? 'reserved' : 'rented') : 'free', rented_until: r?.ends ?? null };
    if (mine) Object.assign(out, { addresses: rig.addresses, stats: rig.stats, idle: rig.idle || 'mine', measuring: this._needsMeasure(rig),
      earned: Object.values(this.s.rentals).filter(x => x.rig === rig.id && x.status === 'done')
        .reduce((a, x) => ({ ...a, [x.coin]: String(BigInt(a[x.coin] || 0) + BigInt(x.billed || 0)) }), {}) });
    return out;
  }
  listRigs() {
    return Object.values(this.s.rigs).filter(r => !r.removed && r.listed && this.online(r) && r.rate > 0)
      .map(r => this.publicRig(r)).sort((a, b) => b.hashrate - a.hashrate);
  }
  publicRental(r) {
    const rig = this.s.rigs[r.rig];
    return { id: r.id, rig: { id: r.rig, name: rig?.name, hardware: rig?.hardware }, created: r.created, status: r.status,
      hours: r.hours, coin: r.coin, amount: r.amount, address: r.address, why: r.why ?? null,
      deposit: { coin: r.deposit.coin, address: r.deposit.address, amount: r.amount }, pay_by: r.payBy,
      started: r.started ?? null, ends: r.ends ?? null, ended: r.endedAt ?? null, rate: r.rate,
      delivered: r.delivered ?? 0, shares: r.shares ?? 0, live_rate: r.liveRate ?? null, billed: r.billed ?? null,
      fee_bps: this.e.o.feeTo?.[r.coin] ? r.feeBps : 0, payouts: this.e._pays([r.id]) };
  }
}
