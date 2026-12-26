// One failing step must not stop the others (main, 23 Dec 2026: the SHBC lookup failed for 15 hours with "Scan already in
// progress" and every pass stopped at the first step, so no unwrap could have been paid).
import test from 'node:test';
import assert from 'node:assert/strict';
import { Bridge } from '../src/bridge.js';
import { newPhrase, SHBC_NETS } from '../src/keys.js';

const C = '0x2d2b3Abb2B4B4Aa88CfE76b138aA002a29A98B4a';
const STEPS = ['scanDeposits', 'scanUnwraps', 'confirmUnwraps', 'mintDeposits', 'checkSends', 'payUnwraps', 'checkReserve'];

function setup(failing) {
  const store = { state: {}, saved: 0, save() { this.saved++; } };
  const b = new Bridge({ seed: newPhrase(), shbc: { backend: {}, net: SHBC_NETS.main }, evm: { provider: null, contract: C }, store,
    now: () => 1_800_000_000_000 });
  const ran = [];
  for (const step of STEPS) b[step] = async () => { ran.push(step); if (failing.includes(step)) throw new Error(`${step} broke`); };
  return { b, store, ran };
}

test('every step runs when the deposit scan fails, and the pass is reported as failed', async () => {
  const t = setup(['scanDeposits']);
  await assert.rejects(t.b.tick(), /scanDeposits: scanDeposits broke/);
  assert.deepEqual(t.ran, STEPS);
  assert.equal(t.store.state.lastTick, undefined, 'a failed pass does not count as a finished one');
  assert.ok(t.store.saved > 0, 'what the other steps did is saved');
});

test('several failures are all reported', async () => {
  const t = setup(['scanDeposits', 'checkReserve']);
  await assert.rejects(t.b.tick(), e => /scanDeposits/.test(e.message) && /checkReserve/.test(e.message));
  assert.deepEqual(t.ran, STEPS);
});

test('a clean pass records its time', async () => {
  const t = setup([]);
  await t.b.tick();
  assert.deepEqual(t.ran, STEPS);
  assert.equal(t.store.state.lastTick, 1_800_000_000);
});

test('a payout still waits while an earlier send is open, even after a failed check of sends', async () => {
  const store = { state: {}, save() {} };
  const b = new Bridge({ seed: newPhrase(), shbc: { backend: {}, net: SHBC_NETS.main }, evm: { provider: null, contract: C }, store });
  store.state.sends.abc = { raw: '00', ids: ['1'], done: false };
  store.state.unwraps['2'] = { id: '2', status: 'pay', payout: '100000000', addr: 'x', verified: 1 };
  let built = false;
  b.wallet = () => ({ utxos: async () => [{ amount: '100000000000' }], build: async () => { built = true; } });
  await b.payUnwraps();
  assert.equal(built, false, 'no second send while one is open');
  assert.equal(store.state.unwraps['2'].status, 'pay');
});
