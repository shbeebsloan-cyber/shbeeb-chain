// Do the swap time limits still fit with 30 SHBC confirmations? A real engine plays maker and taker against a pretend chain
// whose blocks come at the normal speed (2 min) and three times slower (6 min).
import test from 'node:test';
import assert from 'node:assert/strict';
import { hex } from '@scure/base';
import { SwapEngine, TIMING } from '../src/swap.js';
import { COINS } from '../src/coins.js';

const H = 3600, START = 1_800_000_000, STEP = 300;
const pub = b => hex.decode('02' + b.repeat(32));

/** One swap: side 0 = the maker sells SHBC (locks it second), side 1 = the taker pays SHBC (locks it first). */
async function play(side, blockTime, makerDelay = 0) {
  let now = START, n = 0;
  const locks = [], offer = { txid: 'ee'.repeat(32), side, chain: 'btc', shbc: '1000000000', other: '100000', expires: START + 24 * H,
    maker_pub: hex.encode(pub('33')), maker_other: hex.encode(pub('44')) };
  const seen = { takes: [], fill: null };
  const confsOf = (coin, t) => Math.max(0, Math.floor((now - t) / (coin === 'shbc' ? blockTime : 600)));
  const adapter = (coin, me) => ({
    id: () => me,
    async lock({ hash, locktime, amount }) { return put(coin, hash, locktime, amount); },
    async find({ hash, locktime }) {
      const l = locks.find(x => x.coin === coin && x.hash === hex.encode(hash) && x.locktime === locktime);
      return l ? { ...l, confirmed: confsOf(coin, l.at) > 0, confs: confsOf(coin, l.at) } : null;
    },
    async claim(l, secret) {
      const x = locks.find(k => k.txid === l.txid);
      assert.ok(now < x.locktime, `${coin} claimed after the other side could take it back`);
      Object.assign(x, { spent: true, secret, claimedAt: now, claimDepth: confsOf(coin, x.at) }); return 'c'.repeat(64);
    },
    async refund(l) { const x = locks.find(k => k.txid === l.txid); Object.assign(x, { spent: true, refundedAt: now }); return 'd'.repeat(64); },
  });
  const put = (coin, hash, locktime, amount) => {
    const txid = String(++n).padStart(2, '0').repeat(32);
    locks.push({ coin, hash: hex.encode(hash), locktime, amount: BigInt(amount), at: now, txid, spent: false, secret: null });
    return { txid, ref: hex.decode(txid) };
  };
  const engine = (who, shbcPub, otherPub) => {
    const data = {};
    const store = { get: k => data[k], set: (k, v) => { data[k] = JSON.parse(JSON.stringify(v)); } };
    const api = { swap: async () => seen, broadcast: async h => h, tx: async () => ({}) };
    const e = new SwapEngine({ shbc: { backend: api, account: { pub: shbcPub }, script: new Uint8Array(22),
      build: async () => { const l = locks.at(-1); if (who === 'taker') note(l.locktime, l); else seen.fill = { take: seen.takes[0].txid, txid: l.txid, locktime: l.locktime }; return { hex: 'ab'.repeat(32) }; },
      lock: async ({ hash, locktime, amount }) => { const l = put('shbc', hash, locktime, amount);
        if (who === 'taker') note(locktime, locks.at(-1)); else seen.fill = { take: seen.takes[0].txid, txid: l.txid, locktime };
        return { hex: l.txid, txid: l.txid }; } },
    chains: { btc: adapter('btc', otherPub) }, store, now: () => now, log: () => {} });
    e.shbcAdapter = adapter('shbc', shbcPub);
    return e;
  };
  const note = (locktime, l) => { seen.takes = [{ txid: side === 1 ? l.txid : 'ab'.repeat(32), hash: l.hash, locktime,
    taker_pub: hex.encode(pub('55')), taker_other: hex.encode(pub('66')), lock_ref: l.txid }]; };
  const maker = engine('maker', pub('33'), pub('44')), taker = engine('taker', pub('55'), pub('66'));
  maker._save([{ id: offer.txid, role: 'maker', status: 'open', offer }]);
  if (side === 0) {   // the taker's check that its message can be paid for runs before it locks
    const build = taker.shbc.build; let first = true;
    taker.shbc.build = async (...a) => { if (first) { first = false; return { hex: '00' }; } return build(...a); };
  }
  await taker.take(offer);
  for (; now < START + 40 * H; now += STEP) {
    if (now >= START + makerDelay) await maker.tick();
    await taker.tick();
    if (maker.swaps()[0].status === 'complete') break;
  }
  return { maker: maker.swaps()[0].status, taker: taker.swaps()[0].status, hours: (now - START) / H, locks };
}

test('both sides wait for 30 SHBC blocks', () => {
  assert.ok(TIMING.confirmations.shbc >= 30 && COINS.shbc.conf >= 30, `swaps ${TIMING.confirmations.shbc}, escrow ${COINS.shbc.conf}`);
  assert.ok(COINS.shbc.max <= 2_000, `one escrow order may hold ${COINS.shbc.max} SHBC`);
});

for (const side of [0, 1]) for (const [name, blockTime] of [['normal', 120], ['three times slower', 360]]) for (const delay of [0, 7 * H]) {
  test(`${side ? 'taker' : 'maker'} pays SHBC, ${name} blocks, maker back after ${delay / H} h: completes in time`, async () => {
    const r = await play(side, blockTime, delay);
    assert.deepEqual([r.maker, r.taker], ['complete', 'complete']);
    for (const l of r.locks) {
      assert.ok(l.claimedAt < l.locktime, 'claimed before the refund time');
      if (l.coin === 'shbc') assert.ok(l.claimDepth >= 30, `the SHBC lock was only ${l.claimDepth} blocks deep when it was claimed`);
    }
    // the taker shows the secret by claiming the maker's lock (the second one): at least claimMargin must be left on it
    assert.ok(r.locks[1].locktime - r.locks[1].claimedAt >= TIMING.claimMargin);
  });
}

test('blocks so slow that 30 do not fit: nobody loses coins, both are refunded', async () => {
  const r = await play(0, 1200);
  assert.deepEqual([r.maker, r.taker], ['refunded', 'refunded']);
  assert.ok(r.locks.every(l => !l.secret && l.refundedAt > l.locktime));
});
