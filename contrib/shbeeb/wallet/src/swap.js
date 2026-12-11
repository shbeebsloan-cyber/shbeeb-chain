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
// whose hash power sits with a few miners, waits for 3. A plain number applies to every coin.
export const TIMING = { takerLock: 24 * HOUR, makerLock: 8 * HOUR, minTakerLeft: 16 * HOUR,
  confirmations: { shbc: 3, btc: 1, ltc: 2, default: 1 }, claimMargin: 2 * HOUR };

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

  _ticket(s) { return { txid: s.offer.txid, vout: 1, amount: OFFER_TICKET, script: this.shbc.script }; }

  async _makerTick(s) {
    const now = this.now();
    const st = await this.api.swap(s.id);
    const o = s.offer, r = roles(o);
    if (s.status === 'open') {
      for (const take of st.takes) {
        if (take.locktime < now + this.timing.minTakerLeft) continue;
        const hash = hex.decode(take.hash);
        const lock = r.takerPays === 'shbc'
          ? await this.shbcAdapter.find({ hash, claimer: this.shbc.account.pub, refunder: hex.decode(take.taker_pub), locktime: take.locktime, ref: hex.decode(take.txid) })
          : await this.adapter(o.chain).find({ hash, claimer: this.adapter(o.chain).id(), refunder: hex.decode(take.taker_other), locktime: take.locktime, ref: hex.decode(take.lock_ref), amount: o.other });
        const want = BigInt(r.takerPays === 'shbc' ? o.shbc : o.other);
        if (!lock || lock.spent || lock.amount < want || !this._deep(r.takerPays, lock)) continue;
        // the taker's coins are locked for us: lock ours, shorter
        const T2 = Math.min(now + this.timing.makerLock, take.locktime - (this.timing.minTakerLeft - this.timing.makerLock));
        const fill = encodeFill({ offer: o.txid, take: take.txid, locktime: T2 });
        let mine;
        if (r.makerPays === 'shbc') {
          mine = await this.shbcAdapter.lock({ hash, claimer: hex.decode(take.taker_pub), locktime: T2, amount: BigInt(o.shbc), message: fill, include: [this._ticket(s)] });
        } else {
          mine = await this.adapter(o.chain).lock({ hash, claimer: hex.decode(take.taker_other), locktime: T2, amount: BigInt(o.other) });
          const t = await this.shbc.build([{ script: opReturn(fill), amount: 0n }], { include: [this._ticket(s)] });
          await this.api.broadcast(t.hex);
        }
        this.log(`Offer ${o.txid.slice(0, 12)}… taken: locked our side (${mine.txid?.slice(0, 12) ?? 'ok'}…)`);
        return this._update(s.id, { status: 'filled', take, T2, lockRef: hex.encode(mine.ref) });
      }
      if (o.expires < now && !st.takes.length) return this._update(s.id, { status: 'expired' });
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

  // ------------------------------------------------------------------ taker
  async take(offer) {
    const now = this.now();
    if (offer.pending_takes) throw new Error('Someone is already taking this offer');
    if (offer.expires < now + HOUR) throw new Error('This offer is about to expire');
    if (offer.maker_pub === hex.encode(this.shbc.account.pub)) throw new Error('That is your own offer');
    const r = roles(offer);
    const secret = globalThis.crypto.getRandomValues(new Uint8Array(32));
    const hash = sha256(secret);
    const T1 = now + this.timing.takerLock;
    const other = this.adapter(offer.chain);
    const base = { offer: offer.txid, hash, locktime: T1, takerPub: this.shbc.account.pub, takerOther: other.id() };
    let takeTxid, lockRef = null;
    if (r.takerPays === 'shbc') {
      const lk = await this.shbcAdapter.lock({ hash, claimer: hex.decode(offer.maker_pub), locktime: T1, amount: BigInt(offer.shbc), message: encodeTake(base) });
      takeTxid = lk.txid;
    } else {
      const lk = await other.lock({ hash, claimer: hex.decode(offer.maker_other), locktime: T1, amount: BigInt(offer.other) });
      lockRef = hex.encode(lk.ref);
      const t = await this.shbc.build([{ script: opReturn(encodeTake({ ...base, lockRef: lk.ref })), amount: 0n }]);
      takeTxid = await this.api.broadcast(t.hex);
    }
    const rec = { id: offer.txid, role: 'taker', status: 'taken', offer, take: takeTxid, lockRef, secret: hex.encode(secret),
      hash: hex.encode(hash), T1, created: now };
    this._save([...this.swaps().filter(x => x.id !== offer.txid), rec]);
    this.log(`Took offer ${offer.txid.slice(0, 12)}…: our ${r.takerPays.toUpperCase()} is locked until the maker answers`);
    return rec;
  }

  async _takerTick(s) {
    const now = this.now();
    const o = s.offer, r = roles(o), hash = hex.decode(s.hash);
    const st = await this.api.swap(s.id);
    const fill = st.fill && st.fill.take === s.take ? st.fill : null;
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
      if (lock?.spent) return this._update(s.id, { status: 'complete' });
    }
    if (now > s.T1) {
      const ad = this.adapter(r.takerPays);
      const mine = r.takerPays === 'shbc'
        ? await ad.find({ hash, claimer: hex.decode(o.maker_pub), refunder: this.shbc.account.pub, locktime: s.T1, ref: hex.decode(s.take) })
        : await ad.find({ hash, claimer: hex.decode(o.maker_other), refunder: ad.id(), locktime: s.T1, amount: o.other, ref: s.lockRef ? hex.decode(s.lockRef) : undefined });
      if (mine && !mine.spent) {
        try {
          const txid = await ad.refund(mine);
          this.log(`Swap ${o.txid.slice(0, 12)}…: the maker never answered; refunded (${String(txid).slice(0, 12)}…)`);
          return this._update(s.id, { status: 'refunded' });
        } catch (e) { this.log(`Refund not possible yet: ${e.message}`); }
      }
    }
    return s;
  }

  /** Move every unfinished swap forward. Call every ~20 s while the wallet is open. */
  async tick() {
    for (const s of this.swaps()) {
      if (!['open', 'filled', 'taken'].includes(s.status)) continue;
      try {
        if (s.role === 'maker') await this._makerTick(s); else await this._takerTick(s);
      } catch (e) { this.log(`Swap ${s.id.slice(0, 12)}…: ${e.message}`); }
    }
    return this.swaps();
  }
}
