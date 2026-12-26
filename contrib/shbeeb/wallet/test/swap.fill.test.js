// The maker's side must never lock twice or lose track of its own lock. Before this, a maker paying another coin (LTC,
// BTC, ...) locked first and only recorded the lock after posting the fill message: if that post failed, the next tick
// locked again under a new refund time that was never saved, so neither lock could be refunded.
import test from 'node:test';
import assert from 'node:assert/strict';
import { SwapEngine, TIMING } from '../src/swap.js';

const H = 3600, NOW = 1_800_000_000;
const OID = 'ee'.repeat(32);
// side 1: the maker buys SHBC and pays LTC; the taker has locked SHBC
const OFFER = { txid: OID, side: 1, chain: 'ltc', shbc: '250000000000', other: '17000000', expires: NOW + 24 * H,
  maker_pub: '02' + '33'.repeat(32), maker_other: '02' + '44'.repeat(32) };
const TAKE = { txid: 'bb'.repeat(32), hash: '22'.repeat(32), locktime: NOW + 24 * H, taker_pub: '02' + '55'.repeat(32),
  taker_other: '02' + '66'.repeat(32), lock_ref: 'cc'.repeat(32) };

function setup({ shbcFunds = true, fillFails = 0, lockThrowsAfterSending = false } = {}) {
  const data = {}, calls = { ltcLocks: [], fills: 0 };
  let now = NOW, failsLeft = fillFails;
  const store = { get: k => data[k], set: (k, v) => { data[k] = structuredClone(v); } };
  const api = {
    swap: async () => ({ takes: [TAKE], fill: null }),
    broadcast: async () => { if (failsLeft > 0) { failsLeft--; throw new Error('network down'); } calls.fills++; return 'f1'.repeat(32); },
  };
  const shbc = { backend: api, account: { pub: new Uint8Array(33).fill(2) }, script: new Uint8Array(22),
    build: async () => { if (!shbcFunds) throw new Error('not enough funds'); return { hex: '00', txid: 'f1'.repeat(32) }; } };
  const ltc = {
    id: () => new Uint8Array(33).fill(4),
    lock: async ({ locktime, amount }) => {
      calls.ltcLocks.push({ locktime, amount });
      if (lockThrowsAfterSending) throw new Error('timed out waiting for the node');
      return { ref: new Uint8Array(32).fill(9), txid: '99'.repeat(32) };
    },
    find: async ({ locktime }) => {
      const l = calls.ltcLocks.find(x => x.locktime === locktime);
      return l ? { amount: l.amount, confirmed: true, confs: 35, spent: false } : null;
    },
  };
  const engine = new SwapEngine({ shbc, chains: { ltc }, store, now: () => now });
  engine.shbcAdapter = {   // the taker's SHBC lock, deep enough
    id: () => shbc.account.pub,
    find: async () => ({ amount: 250000000000n, confirmed: true, confs: 35, spent: false }),
  };
  store.set('swaps', [{ id: OID, role: 'maker', status: 'open', offer: OFFER }]);
  return { engine, calls, setNow: t => { now = t; } };
}

test('fill message fails: one lock only, T2 kept, fill posted on retry', async () => {
  const { engine, calls } = setup({ fillFails: 1 });
  await engine.tick();
  let s = engine.swaps()[0];
  assert.equal(calls.ltcLocks.length, 1);
  assert.equal(s.status, 'filling');
  assert.ok(s.T2 && s.lockRef, 'T2 and the lock are saved');
  await engine.tick();
  await engine.tick();
  s = engine.swaps()[0];
  assert.equal(calls.ltcLocks.length, 1, 'never locks a second time');
  assert.equal(s.status, 'filled');
  assert.equal(calls.fills, 1);
});

test('lock call errors after sending: found on the next tick, not locked again', async () => {
  const { engine, calls } = setup({ lockThrowsAfterSending: true });
  await engine.tick();
  assert.equal(engine.swaps()[0].status, 'filling');
  await engine.tick();
  assert.equal(calls.ltcLocks.length, 1, 'never locks a second time');
  assert.equal(engine.swaps()[0].status, 'filled');
});

test('no SHBC for the fill message: the maker locks nothing', async () => {
  const { engine, calls } = setup({ shbcFunds: false });
  await engine.tick();
  assert.equal(calls.ltcLocks.length, 0);
  assert.equal(engine.swaps()[0].status, 'open');
});

test('a lock that never appears is given up after an hour, without locking again', async () => {
  const { engine, calls, setNow } = setup({ lockThrowsAfterSending: true });
  engine.chains.ltc.find = async () => null;          // the send really failed
  await engine.tick();
  setNow(NOW + 2 * H);
  await engine.tick();
  assert.equal(calls.ltcLocks.length, 1);
  assert.equal(engine.swaps()[0].status, 'cancelled');
});

test('taker paying SHBC without enough: no record, nothing sent', async () => {
  const data = {};
  const store = { get: k => data[k], set: (k, v) => { data[k] = v; } };
  let sent = 0;
  const shbc = { backend: { broadcast: async () => { sent++; return 'x'; } }, account: { pub: new Uint8Array(33).fill(2) },
    lock: async () => { throw new Error('not enough funds'); } };
  const engine = new SwapEngine({ shbc, chains: { ltc: { id: () => new Uint8Array(33) } }, store, now: () => NOW });
  await assert.rejects(engine.take({ ...OFFER, side: 1, maker_pub: '02' + '77'.repeat(32) }), /not enough funds/);
  assert.equal(sent, 0);
  assert.equal(engine.swaps().length, 0);
  assert.ok(TIMING.makerLock < TIMING.takerLock);
});

test('a clock 12 hours slow: no offer, no take, no swap steps', async () => {
  const { engine, calls } = setup();
  engine.api.tip = async () => ({ height: 1, mediantime: NOW + 12 * H });
  const logs = []; engine.log = m => logs.push(m);
  await engine.tick();
  assert.equal(calls.ltcLocks.length, 0);
  assert.match(logs.join(' '), /clock is 12 hours behind/);
  await assert.rejects(engine.take({ ...OFFER, maker_pub: '02' + '77'.repeat(32) }), /clock is 12 hours behind/);
  await assert.rejects(engine.makeOffer({ side: 0, chain: 'ltc', shbc: 1n, other: 1n }), /clock/);
});

test('an offer marked expired by a fast clock but taken in time is answered', async () => {
  const { engine, calls } = setup();
  engine.store.set('swaps', [{ id: OID, role: 'maker', status: 'expired', offer: OFFER, created: NOW - H, updated: NOW - 60 }]);
  await engine.tick(); await engine.tick();
  assert.equal(calls.ltcLocks.length, 1);
  assert.equal(engine.swaps()[0].status, 'filled');
});

test('a take skipped for lack of time is explained once in the activity log', async () => {
  const { engine, calls, setNow } = setup();
  const logs = []; engine.log = m => logs.push(m);
  setNow(NOW + 12 * H);                 // a clock 12 hours fast
  await engine.tick(); await engine.tick();
  assert.equal(calls.ltcLocks.length, 0);
  assert.equal(logs.filter(m => /not answering a take/.test(m)).length, 1);
});
