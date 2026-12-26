// A lock must be buried under enough blocks before the other side acts on it: a 1-block SHBC lock could be undone by a
// reorg after the secret is revealed, letting the locker double-spend it and still claim with the secret.
import test from 'node:test';
import assert from 'node:assert/strict';
import { SwapEngine, TIMING } from '../src/swap.js';

const H = 3600, NOW = 1_800_000_000;
function taker(confs) {
  const claims = [], data = {};
  const store = { get: k => data[k], set: (k, v) => { data[k] = v; } };
  const fill = { take: 'take-txid', txid: 'aa'.repeat(32), locktime: NOW + 6 * H };
  const api = { swap: async () => ({ takes: [], fill }) };
  const engine = new SwapEngine({ shbc: { backend: api, account: { pub: new Uint8Array(33) } }, chains: {}, store, now: () => NOW });
  engine.shbcAdapter = {   // the maker locked SHBC for the taker
    id: () => new Uint8Array(33),
    find: async () => ({ amount: 10_0000_0000n, confirmed: confs > 0, confs, spent: false }),
    claim: async (lock, secret) => { claims.push(secret); return 'claim-txid'; },
  };
  store.set('swaps', [{ id: 'offer', role: 'taker', status: 'taken', take: 'take-txid', secret: '11'.repeat(32), hash: '22'.repeat(32),
    T1: NOW + 16 * H, offer: { txid: 'offer', side: 0, chain: 'btc', shbc: '1000000000', other: '100000', maker_pub: '02' + '33'.repeat(32), maker_other: '02' + '44'.repeat(32) } }]);
  return { engine, claims };
}

test('SHBC locks need 30 confirmations before the taker reveals the secret', async () => {
  assert.equal(TIMING.confirmations.shbc, 30);
  for (const c of [0, 1, 3, 29]) {
    const { engine, claims } = taker(c);
    await engine.tick();
    assert.equal(claims.length, 0, `no claim at ${c} confirmations`);
  }
  const { engine, claims } = taker(30);
  await engine.tick();
  assert.equal(claims.length, 1, 'claims at 30');
});

test('the maker waits for the taker lock to be deep enough too', async () => {
  const locks = [], data = {};
  const store = { get: k => data[k], set: (k, v) => { data[k] = v; } };
  const take = { txid: 'bb'.repeat(32), hash: '22'.repeat(32), locktime: NOW + 24 * H, taker_pub: '02' + '55'.repeat(32), taker_other: '02' + '66'.repeat(32), lock_ref: 'cc'.repeat(32) };
  let confs = 0;
  const btc = { id: () => new Uint8Array(33), find: async () => ({ amount: 100000n, confirmed: confs > 0, confs, spent: false }) };
  const api = { swap: async () => ({ takes: [take], fill: null }), broadcast: async () => 'dd'.repeat(32) };
  const engine = new SwapEngine({ shbc: { backend: api, account: { pub: new Uint8Array(33) }, script: new Uint8Array(22),
    build: async () => ({ hex: '00' }), lock: async () => { locks.push(1); return { hex: '00', txid: 'dd'.repeat(32) }; } }, chains: { btc }, store, now: () => NOW, log: m => logs.push(m) });
  const logs = [];
  engine.shbcAdapter = { id: () => new Uint8Array(33) };
  const OID = 'ee'.repeat(32);
  store.set('swaps', [{ id: OID, role: 'maker', status: 'open', offer: { txid: OID, side: 0, chain: 'btc', shbc: '1000000000', other: '100000',
    expires: NOW + 24 * H, maker_pub: '02' + '33'.repeat(32), maker_other: '02' + '44'.repeat(32) } }]);
  await engine.tick();
  assert.equal(locks.length, 0, 'unconfirmed BTC lock: maker waits');
  confs = 1;
  await engine.tick();
  assert.equal(locks.length, 1, 'BTC needs 1 confirmation: ' + logs.join(' | '));
});
