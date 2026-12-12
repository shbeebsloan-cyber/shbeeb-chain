// A taker paying another coin (LTC, BTC, ...) must never lose it to a take that dies halfway. Before this, the secret
// was saved only after the SHBC trade message was posted: a taker with no SHBC for that fee got their LTC locked under a
// secret nobody kept, so neither side could ever spend it.
import test from 'node:test';
import assert from 'node:assert/strict';
import { SwapEngine, TIMING } from '../src/swap.js';

const H = 3600, NOW = 1_800_000_000;
const OFFER = { txid: 'ee'.repeat(32), side: 0, chain: 'ltc', shbc: '250000000000', other: '17000000', expires: NOW + 48 * H,
  maker_pub: '02' + '33'.repeat(32), maker_other: '02' + '44'.repeat(32) };

function setup({ shbcFunds = true, postFails = 0 } = {}) {
  const data = {}, calls = { locks: 0, broadcasts: 0, refunds: [] };
  let now = NOW, failsLeft = postFails;
  const store = { get: k => data[k], set: (k, v) => { data[k] = structuredClone(v); } };
  const api = {
    broadcast: async () => { calls.broadcasts++; if (failsLeft > 0) { failsLeft--; throw new Error('network down'); } return 'ab'.repeat(32); },
    swap: async () => ({ takes: [], fill: null }),
  };
  const shbc = { backend: api, account: { pub: new Uint8Array(33).fill(2) },
    build: async () => { if (!shbcFunds) throw new Error('not enough funds'); return { hex: '00' }; } };
  let locked = null;
  const ltc = {
    id: () => new Uint8Array(33).fill(3),
    lock: async ({ hash, locktime, amount }) => { calls.locks++; locked = { hash, locktime, amount }; return { ref: new Uint8Array(32).fill(7), txid: '77'.repeat(32) }; },
    find: async ({ hash, locktime, ref }) => (locked && Buffer.from(hash).equals(Buffer.from(locked.hash)) && locktime === locked.locktime
      && ref && ref[0] === 7 ? { amount: locked.amount, confirmed: true, confs: 10, spent: false } : null),
    refund: async lock => { calls.refunds.push(lock); return 'refund-txid'; },
  };
  const engine = new SwapEngine({ shbc, chains: { ltc }, store, now: () => now });
  return { engine, calls, data, setNow: t => { now = t; } };
}

test('no SHBC for the trade message: nothing is locked', async () => {
  const { engine, calls } = setup({ shbcFunds: false });
  await assert.rejects(engine.take(OFFER), /You need a little SHBC/);
  assert.equal(calls.locks, 0, 'LTC must not be locked');
  assert.equal(engine.swaps().length, 0);
});

test('trade message fails after the lock: the secret is kept and the post is retried', async () => {
  const { engine, calls } = setup({ postFails: 1 });
  const rec = await engine.take(OFFER);
  assert.equal(calls.locks, 1);
  assert.equal(rec.take, null);
  assert.ok(rec.secret && rec.hash && rec.lockRef, 'secret, hash and lock are saved');
  assert.match(rec.postError, /network down/);
  await engine.tick();
  assert.equal(engine.swaps()[0].take, 'ab'.repeat(32), 'posted on the next tick');
});

test('trade message never gets out: the LTC is refunded after T1', async () => {
  const { engine, calls, setNow } = setup({ postFails: 1e9 });
  const rec = await engine.take(OFFER);
  setNow(NOW + TIMING.takerLock - TIMING.minTakerLeft + 60);
  const before = calls.broadcasts;
  await engine.tick();
  assert.equal(calls.broadcasts, before, 'too late for the maker: stops posting');
  setNow(rec.T1 + 60);
  await engine.tick();
  assert.equal(calls.refunds.length, 1, 'refunded');
  assert.equal(engine.swaps()[0].status, 'refunded');
});

test('normal take still works in one go', async () => {
  const { engine, calls } = setup();
  const rec = await engine.take(OFFER);
  assert.equal(calls.locks, 1);
  assert.equal(rec.take, 'ab'.repeat(32));
  assert.equal(rec.status, 'taken');
});
