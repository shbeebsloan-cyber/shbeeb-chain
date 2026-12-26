// The swap engine (SWAPS.md "The swap"): posts offers, takes them, and drives every open swap forward on tick().
// State lives in `store` (localStorage in the browser, a file in the desktop app and tests); it holds swap secrets.
import { sha256 } from '@noble/hashes/sha2.js';
import { hex } from '@scure/base';
import { encodeOffer, encodeTake, encodeFill, roles, OFFER_TICKET } from './swapmsg.js';
import { htlcScript, p2wshScript, opReturn } from './utxo.js';

const HOUR = 3600;
// claimMargin: the taker only reveals the secret (by claiming) while the maker's lock is this far from its refund time.
// Later, the maker could refund AND use the revealed secret to take the taker's coins. Covers block-time lag
// (Bitcoin's CLTV clock runs ~1 h behind) and a slow confirmation.
// confirmations: blocks a lock must be buried under before the other side acts on it, per coin. A shallow lock can be
// undone by a reorg after the secret is out (the locker double-spends it and still claims with the secret), so SHBC,
// whose hash power sits with a few miners, waits for 30 (about an hour). A plain number applies to every coin.
// The limits still fit with blocks three times slower than normal (30 blocks in 3 h; test/swap.timing.test.js): the maker
// answers up to 8 h after the take, and the taker then has makerLock - claimMargin = 6 h to see 30 blocks and claim.
export const TIMING = { takerLock: 24 * HOUR, makerLock: 8 * HOUR, minTakerLeft: 16 * HOUR,
  confirmations: { shbc: 30, btc: 1, ltc: 2, default: 1 }, claimMargin: 2 * HOUR };

/** Adapter for a Bitcoin-style chain (SHBC or BTC) over a UtxoWallet. Identity = compressed public key. */
export function utxoAdapter(wallet) {
  return {
    name: wallet.name,
    id: () => wallet.account.pub,
    async lock({ hash, claimer, locktime, amount, message, include }) {
      const t = await wallet.lock({ hash, claimPub: claimer, locktime, amount, message, include });
      const txid = await wallet.backend.broadcast(t.hex);
      return { ref: hex.decode(txid), txid };
    },
    /** The lock for these terms (largest output), or null. ref: optional txid to require. */
    async find({ hash, claimer, refunder, locktime, ref }) {
      const ws = htlcScript(hash, claimer, refunder, locktime);
      const outs = await wallet.backend.htlc(hex.encode(p2wshScript(ws)), ws);
      const want = ref && ref.length ? hex.encode(ref) : null;
      const mine = outs.filter(o => !want || o.outpoint.startsWith(want + ':'))
        .sort((a, b) => Number(BigInt(b.amount) - BigInt(a.amount)));
      if (!mine.length) return null;
      const o = mine[0];
      const [txid, vout] = o.outpoint.split(':');
      let secret = null;
      const w = o.spent?.witness || [];
      if (w.length === 4 && w[1].length === 64 && hex.encode(sha256(hex.decode(w[1]))) === hex.encode(hash)) secret = hex.decode(w[1]);
      const confs = o.height != null ? Math.max(0, Number((await wallet.backend.tip()).height) - Number(o.height) + 1) : 0;
      return { txid, vout: Number(vout), amount: BigInt(o.amount), confirmed: o.height != null, confs, spent: !!o.spent, secret,
        witnessScript: ws, locktime };
    },
    async claim(lock, secret) {
      const t = await wallet.claim({ ...lock, secret });
      return wallet.backend.broadcast(t.hex);
    },
    async refund(lock) {
      const t = await wallet.refund(lock);
      return wallet.backend.broadcast(t.hex);
    },
  };
}

export class SwapEngine {
  /** shbc: UtxoWallet on Shbeeb (backend ShbeebApi). chains: { btc: adapter, eth: adapter, ... }. */
  constructor({ shbc, chains, store, now = () => Math.floor(Date.now() / 1000), timing = TIMING, log = () => {} }) {
    Object.assign(this, { shbc, chains, store, now, timing, log });
    this.api = shbc.backend;
    this.shbcAdapter = utxoAdapter(shbc);
  }

  swaps() { return this.store.get('swaps') || []; }
  _save(list) { this.store.set('swaps', list); }
  /** Drops finished records the user cleared from their list (never ones with coins still locked). */
  forget(ids) {
    const done = new Set(['refunded', 'expired', 'cancelled']);
    this._save(this.swaps().filter(x => !(ids.includes(x.id) && done.has(x.status))));
  }
  _update(id, patch) {
    const list = this.swaps().map(s => (s.id === id ? { ...s, ...patch, updated: this.now() } : s));
    this._save(list);
    return list.find(s => s.id === id);
  }
  adapter(coin) {
    if (coin === 'shbc') return this.shbcAdapter;
    const a = this.chains[coin];
    if (!a) throw new Error(`${coin.toUpperCase()} swaps are not available in this wallet yet`);
    return a;
  }

  // ------------------------------------------------------------------ maker
  /** side 0: sell `shbc` sats for `other` units of `chain`; side 1: buy. */
  async makeOffer({ side, chain, shbc, other, hours = 24 }) {
    this.adapter(chain);
    await this._checkClock();
    const expires = this.now() + hours * HOUR;
    const msg = encodeOffer({ side, chain, shbc, other, expires, makerPub: this.shbc.account.pub, makerOther: this.adapter(chain).id() });
    const t = await this.shbc.build([{ script: opReturn(msg), amount: 0n }, { script: this.shbc.script, amount: OFFER_TICKET }]);
    const txid = await this.api.broadcast(t.hex);
    const rec = { id: txid, role: 'maker', status: 'open', offer: { txid, side, chain, shbc: String(shbc), other: String(other), expires,
      maker_pub: hex.encode(this.shbc.account.pub), maker_other: hex.encode(this.adapter(chain).id()) }, created: this.now() };
    this._save([...this.swaps(), rec]);
    this.log(`Offer posted (${txid.slice(0, 12)}…)`);
    return rec;
  }

  async cancel(id) {
    const s = this.swaps().find(x => x.id === id);
    if (!s || s.role !== 'maker' || s.status !== 'open') throw new Error('Only your open offers can be cancelled');
    const t = await this.shbc.build([], { include: [this._ticket(s)] });
    await this.api.broadcast(t.hex);
    return this._update(id, { status: 'cancelled' });
  }

  /** Is this lock on `chain` buried deep enough to act on? (adapters without a count report only `confirmed`) */
  _deep(chain, lock) {
    const c = this.timing.confirmations;
    const need = typeof c === 'object' ? (c[chain] ?? c.default ?? 1) : c;
    if (!(need > 0)) return true;
    return lock.confs != null ? lock.confs >= need : !!lock.confirmed;
  }

  _once(key, msg) {
    this._said ||= new Set();
    if (!this._said.has(key)) { this._said.add(key); this.log(msg); }
  }

  /** An offer this wallet marked expired (e.g. its clock was fast) that someone took in time on chain: answer it. */
  async _revive(s) {
    const st = await this.api.swap(s.id);
    if (!st.takes?.length || st.fill) return s;
    this.log(`Offer ${s.id.slice(0, 12)}… was marked expired here, but someone took it in time: answering it`);
    return this._makerTick(this._update(s.id, { status: 'open' }));
  }

  /** Swap lock times come from this computer's clock: refuse to act when it disagrees with the chain. A clock that is
   *  hours slow makes locks that expire too soon (the other side could refund before we claim). */
  async _checkClock() {
    if (typeof this.api.tip !== 'function') return;   // test doubles without a chain clock
    const tip = await this.api.tip();
    const mt = Number(tip?.mediantime);
    if (!mt) return;
    const now = this.now();
    // Only a slow clock is dangerous; a fast one (or a stalled chain) just makes locks longer and claims more cautious.
    if (now > mt + 3 * HOUR) this._once('fastclock', `This computer's clock looks ${Math.round((now - mt) / 360) / 10} hours ahead of the network. ` +
      'Set the date and time to automatic: a fast clock makes the wallet skip trades it should answer.');
    if (now < mt - 30 * 60) {
      const off = Math.round((mt - now) / 360) / 10;
      throw new Error(`This computer's clock is ${off} hours behind the network. ` +
        'Set the date and time to automatic, then reopen the wallet. No swap steps were taken.');
    }
  }

  _ticket(s) { return { txid: s.offer.txid, vout: 1, amount: OFFER_TICKET, script: this.shbc.script }; }

  async _makerTick(s) {
    const now = this.now();
    const st = await this.api.swap(s.id);
    const o = s.offer, r = roles(o);
    if (s.status === 'open') {
      for (const take of st.takes) {
        if (take.locktime < now + this.timing.minTakerLeft) {
          this._once(`short:${take.txid}`, `Offer ${o.txid.slice(0, 12)}…: not answering a take whose coins unlock for the taker in ` +
            `${Math.round((take.locktime - now) / 360) / 10} h (needs ${this.timing.minTakerLeft / HOUR} h). If that looks wrong, check this computer's clock.`);
          continue;
        }
        const hash = hex.decode(take.hash);
        const lock = r.takerPays === 'shbc'
          ? await this.shbcAdapter.find({ hash, claimer: this.shbc.account.pub, refunder: hex.decode(take.taker_pub), locktime: take.locktime, ref: hex.decode(take.txid) })
          : await this.adapter(o.chain).find({ hash, claimer: this.adapter(o.chain).id(), refunder: hex.decode(take.taker_other), locktime: take.locktime, ref: hex.decode(take.lock_ref), amount: o.other });
        const want = BigInt(r.takerPays === 'shbc' ? o.shbc : o.other);
        if (!lock || lock.spent || lock.amount < want || !this._deep(r.takerPays, lock)) continue;
        // the taker's coins are locked for us: lock ours, shorter
        const T2 = Math.min(now + this.timing.makerLock, take.locktime - (this.timing.minTakerLeft - this.timing.makerLock));
        const fill = encodeFill({ offer: o.txid, take: take.txid, locktime: T2 });
        // Paying SHBC, lock and fill message are one transaction: build it first, so an empty wallet locks nothing.
        // Paying another coin, the fill message is a separate SHBC transaction: make sure it can be paid for first.
        const built = r.makerPays === 'shbc'
          ? await this.shbc.lock({ hash, claimPub: hex.decode(take.taker_pub), locktime: T2, amount: BigInt(o.shbc), message: fill, include: [this._ticket(s)] })
          : await this.shbc.build([{ script: opReturn(fill), amount: 0n }], { include: [this._ticket(s)] });
        // Saved before our coins move: T2 is part of our lock's script, so without it a lock whose confirmation got lost
        // could be neither found nor refunded, and the next tick would lock a second time.
        this._update(s.id, { status: 'filling', take, T2, fillStarted: now });
        const mine = r.makerPays === 'shbc'
          ? { txid: await this._broadcastOrReopen(s.id, built), ref: hex.decode(built.txid) }
          : await this.adapter(o.chain).lock({ hash, claimer: hex.decode(take.taker_other), locktime: T2, amount: BigInt(o.other) })
            .catch(e => {   // a wallet that can't pay is refused before anything is sent: nothing locked, back to 'open'
              if (/^Not enough |insufficient funds/i.test(e.message)) this._update(s.id, { status: 'open', take: null, T2: null, fillStarted: null });
              throw e;
            });
        this.log(`Offer ${o.txid.slice(0, 12)}… taken: locked our side (${mine.txid?.slice(0, 12) ?? 'ok'}…)`);
        const rec = this._update(s.id, { lockRef: hex.encode(mine.ref), fillPosted: r.makerPays === 'shbc' });
        return r.makerPays === 'shbc' ? this._update(s.id, { status: 'filled' }) : this._postFill(rec);
      }
      if (o.expires < now && !st.takes.length) return this._update(s.id, { status: 'expired' });
      return s;
    }
    if (s.status === 'filling') {
      // Our lock went out (or may have) but wasn't fully recorded. Never lock again: find it, finish, or give up.
      const take = s.take, hash = hex.decode(take.hash), mineAd = this.adapter(r.makerPays);
      const myLock = r.makerPays === 'shbc'
        ? await mineAd.find({ hash, claimer: hex.decode(take.taker_pub), refunder: this.shbc.account.pub, locktime: s.T2 })
        : await mineAd.find({ hash, claimer: hex.decode(take.taker_other), refunder: mineAd.id(), locktime: s.T2, amount: o.other, ref: s.lockRef ? hex.decode(s.lockRef) : undefined });
      if (myLock) {
        if (r.makerPays === 'shbc' || s.fillPosted) return this._update(s.id, { status: 'filled' });
        if (now < s.T2 - this.timing.claimMargin) return this._postFill(s);
        return this._update(s.id, { status: 'filled' });   // too late for the taker to act: just refund ours after T2
      }
      if (now > s.fillStarted + HOUR && !s.lockRef) {
        this.log(`Swap ${o.txid.slice(0, 12)}…: our lock never showed up, so nothing was locked; the taker gets a refund`);
        return this._update(s.id, { status: 'cancelled' });
      }
      return s;
    }
    if (s.status === 'filled') {
      const take = s.take, hash = hex.decode(take.hash);
      const mineAd = this.adapter(r.makerPays);
      const myLock = r.makerPays === 'shbc'
        ? await mineAd.find({ hash, claimer: hex.decode(take.taker_pub), refunder: this.shbc.account.pub, locktime: s.T2 })
        : await mineAd.find({ hash, claimer: hex.decode(take.taker_other), refunder: mineAd.id(), locktime: s.T2, amount: o.other, ref: s.lockRef ? hex.decode(s.lockRef) : undefined });
      if (myLock?.secret) {
        const theirAd = this.adapter(r.takerPays);
        const theirs = r.takerPays === 'shbc'
          ? await theirAd.find({ hash, claimer: this.shbc.account.pub, refunder: hex.decode(take.taker_pub), locktime: take.locktime, ref: hex.decode(take.txid) })
          : await theirAd.find({ hash, claimer: theirAd.id(), refunder: hex.decode(take.taker_other), locktime: take.locktime, ref: hex.decode(take.lock_ref), amount: o.other });
        if (theirs && !theirs.spent) {
          const txid = await theirAd.claim(theirs, myLock.secret);
          this.log(`Swap ${o.txid.slice(0, 12)}… complete: claimed ${r.makerGets.toUpperCase()} (${String(txid).slice(0, 12)}…)`);
          return this._update(s.id, { status: 'complete', claim: String(txid) });
        }
        if (theirs?.spent) return this._update(s.id, { status: 'complete' });
      }
      if (myLock && !myLock.spent && now > s.T2) {
        try {
          const txid = await mineAd.refund(myLock);
          this.log(`Swap ${o.txid.slice(0, 12)}…: taker never claimed; refunded (${String(txid).slice(0, 12)}…)`);
          return this._update(s.id, { status: 'refunded' });
        } catch (e) { this.log(`Refund not possible yet: ${e.message}`); }
      }
    }
    return s;
  }

  /** Broadcast our SHBC lock; if the node rejected it and doesn't have it, nothing was locked: back to 'open'. */
  async _broadcastOrReopen(id, built) {
    try {
      return await this.api.broadcast(built.hex);
    } catch (e) {
      let known = true;
      try { known = !!(await this.api.tx(built.txid)); } catch { known = false; }
      if (!known) this._update(id, { status: 'open', take: null, T2: null, fillStarted: null });
      throw e;
    }
  }

  /** Post the fill message for a maker whose other-coin lock is out; retried from 'filling' if it fails. */
  async _postFill(s) {
    const o = s.offer;
    try {
      const t = await this.shbc.build([{ script: opReturn(encodeFill({ offer: o.txid, take: s.take.txid, locktime: s.T2 })), amount: 0n }],
        { include: [this._ticket(s)] });
      await this.api.broadcast(t.hex);
      return this._update(s.id, { status: 'filled', fillPosted: true, postError: null });
    } catch (e) {
      this.log(`Swap ${o.txid.slice(0, 12)}…: couldn't post the fill message yet (${e.message}); will retry`);
      return this._update(s.id, { status: 'filling', postError: e.message });
    }
  }

  // ------------------------------------------------------------------ taker
  async take(offer) {
    const now = this.now();
    if (offer.pending_takes) throw new Error('Someone is already taking this offer');
    if (offer.expires < now + HOUR) throw new Error('This offer is about to expire');
    if (offer.maker_pub === hex.encode(this.shbc.account.pub)) throw new Error('That is your own offer');
    await this._checkClock();
    const r = roles(offer);
    const secret = globalThis.crypto.getRandomValues(new Uint8Array(32));
    const hash = sha256(secret);
    const T1 = now + this.timing.takerLock;
    const other = this.adapter(offer.chain);
    const base = { offer: offer.txid, hash, locktime: T1, takerPub: this.shbc.account.pub, takerOther: other.id() };
    // The secret is the only way to rebuild our lock's script, so it is saved before any coins move: a take that dies
    // halfway (no SHBC for the trade message, a network error, a closed tab) can still be refunded after T1.
    const rec = { id: offer.txid, role: 'taker', status: 'taken', offer, take: null, lockRef: null, secret: hex.encode(secret),
      hash: hex.encode(hash), T1, created: now };
    if (r.takerPays === 'shbc') {   // lock and trade message are one transaction: build it, save, then broadcast
      const t = await this.shbc.lock({ hash, claimPub: hex.decode(offer.maker_pub), locktime: T1, amount: BigInt(offer.shbc), message: encodeTake(base) });
      this._save([...this.swaps().filter(x => x.id !== offer.txid), { ...rec, lockTxid: t.txid }]);
      const take = await this.api.broadcast(t.hex);
      return this._update(offer.txid, { take });
    }
    // Paying another coin: the trade message is a separate SHBC transaction, so check it can be paid for before locking.
    try {
      await this.shbc.build([{ script: opReturn(encodeTake({ ...base, lockRef: new Uint8Array(32) })), amount: 0n }]);
    } catch (e) {
      throw new Error(`You need a little SHBC (about 0.0001) to post the trade message before locking your ${r.takerPays.toUpperCase()}. ` +
        `Nothing was locked. (${e.message})`);
    }
    this._save([...this.swaps().filter(x => x.id !== offer.txid), rec]);
    const lk = await other.lock({ hash, claimer: hex.decode(offer.maker_other), locktime: T1, amount: BigInt(offer.other) });
    this._update(offer.txid, { lockRef: hex.encode(lk.ref) });
    this.log(`Took offer ${offer.txid.slice(0, 12)}…: our ${r.takerPays.toUpperCase()} is locked until the maker answers`);
    return this._postTake(this.swaps().find(x => x.id === offer.txid));
  }

  /** Post the trade message for a taker whose coins are locked; kept for retry (and refund after T1) if it fails. */
  async _postTake(s) {
    const o = s.offer;
    const base = { offer: o.txid, hash: hex.decode(s.hash), locktime: s.T1, takerPub: this.shbc.account.pub,
      takerOther: this.adapter(roles(o).takerPays).id(), lockRef: hex.decode(s.lockRef) };
    try {
      const t = await this.shbc.build([{ script: opReturn(encodeTake(base)), amount: 0n }]);
      const take = await this.api.broadcast(t.hex);
      return this._update(s.id, { take, postError: null });
    } catch (e) {
      this.log(`Swap ${o.txid.slice(0, 12)}…: couldn't post the trade message yet (${e.message}); will retry, or refund after ` +
        `${new Date(s.T1 * 1000).toLocaleString()}`);
      return this._update(s.id, { postError: e.message });
    }
  }

  async _takerTick(s) {
    const now = this.now();
    const o = s.offer, r = roles(o), hash = hex.decode(s.hash);
    if (!s.take && s.lockRef && now < s.T1 - this.timing.minTakerLeft) s = await this._postTake(s);
    const st = await this.api.swap(s.id);
    const myTake = s.take || s.lockTxid;   // paying SHBC, the lock transaction is the trade message
    const fill = myTake && st.fill && st.fill.take === myTake ? st.fill : null;
    if (fill) {
      const ad = this.adapter(r.makerPays);
      const lock = r.makerPays === 'shbc'
        ? await ad.find({ hash, claimer: this.shbc.account.pub, refunder: hex.decode(o.maker_pub), locktime: fill.locktime, ref: hex.decode(fill.txid) })
        : await ad.find({ hash, claimer: ad.id(), refunder: hex.decode(o.maker_other), locktime: fill.locktime, amount: o.other });
      const want = BigInt(r.makerPays === 'shbc' ? o.shbc : o.other);
      const late = now >= fill.locktime - (this.timing.claimMargin ?? 0);
      if (lock && !lock.spent && lock.amount >= want && this._deep(r.makerPays, lock) && late && !s.tooLate) {
        this.log(`Swap ${o.txid.slice(0, 12)}…: the maker's coins are too close to their refund time to claim safely; ` +
          `keeping the secret and refunding ours after ${new Date(s.T1 * 1000).toLocaleString()}`);
        return this._update(s.id, { tooLate: true });
      }
      if (lock && !lock.spent && lock.amount >= want && this._deep(r.makerPays, lock) && !late) {
        const txid = await ad.claim(lock, hex.decode(s.secret));
        this.log(`Swap ${o.txid.slice(0, 12)}… complete: received ${r.takerGets.toUpperCase()} (${String(txid).slice(0, 12)}…)`);
        return this._update(s.id, { status: 'complete', claim: String(txid) });
      }
      // Spent with the secret: that was our claim. Spent without it, the maker took their coins back: ours still need a refund.
      if (lock?.spent && lock.secret) return this._update(s.id, { status: 'complete' });
    }
    if (now > s.T1) {
      const ad = this.adapter(r.takerPays);
      const mine = r.takerPays === 'shbc'
        ? await ad.find({ hash, claimer: hex.decode(o.maker_pub), refunder: this.shbc.account.pub, locktime: s.T1, ref: (s.take || s.lockTxid) ? hex.decode(s.take || s.lockTxid) : undefined })
        : await ad.find({ hash, claimer: hex.decode(o.maker_other), refunder: ad.id(), locktime: s.T1, amount: o.other, ref: s.lockRef ? hex.decode(s.lockRef) : undefined });
      if (mine && !mine.spent) {
        try {
          const txid = await ad.refund(mine);
          this.log(`Swap ${o.txid.slice(0, 12)}…: the maker never answered; refunded (${String(txid).slice(0, 12)}…)`);
          return this._update(s.id, { status: 'refunded' });
        } catch (e) { this.log(`Refund not possible yet: ${e.message}`); }
      }
      // Spent with the secret: the maker claimed ours. Without it: our own refund, whose note was lost.
      if (mine?.spent) return this._update(s.id, { status: mine.secret === null ? 'refunded' : 'complete' });
      if (!mine && !s.take && !s.lockRef) return this._update(s.id, { status: 'cancelled' });   // nothing was ever locked
    }
    return s;
  }

  /** Move every unfinished swap forward. Call every ~20 s while the wallet is open. */
  async tick() {
    if (this.swaps().some(s => ['open', 'filling', 'filled', 'taken'].includes(s.status))) {
      try { await this._checkClock(); } catch (e) { this.log(e.message); return this.swaps(); }
    }
    const now = this.now();
    for (const s of this.swaps()) {
      if (s.role === 'maker' && s.status === 'expired' && now - (s.updated || s.created || 0) < 3 * 86400) {
        try { await this._revive(s); } catch (e) { this.log(`Swap ${s.id.slice(0, 12)}…: ${e.message}`); }
        continue;
      }
      if (!['open', 'filling', 'filled', 'taken'].includes(s.status)) continue;
      try {
        if (s.role === 'maker') await this._makerTick(s); else await this._takerTick(s);
      } catch (e) { this.log(`Swap ${s.id.slice(0, 12)}…: ${e.message}`); }
    }
    return this.swaps();
  }
}
