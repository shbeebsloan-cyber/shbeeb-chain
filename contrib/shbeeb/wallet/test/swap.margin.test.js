// The taker must not reveal the secret (claim) once the maker's lock is close to its refund time: the maker could then
// refund its own coins AND claim the taker's with the revealed secret.
import test from 'node:test';
import assert from 'node:assert/strict';
import { SwapEngine, TIMING } from '../src/swap.js';

const H = 3600, NOW = 1_800_000_000;
function setup(makerRefundIn) {
  const claims = [], data = {};
  const store = { get: k => data[k], set: (k, v) => { data[k] = v; } };
  const fill = { take: 'take-txid', txid: 'aa'.repeat(32), locktime: NOW + makerRefundIn };
  const api = { swap: async () => ({ takes: [], fill }) };
  const shbcStub = {   // the maker pays SHBC: this is where the taker claims
    id: () => new Uint8Array(33),
    find: async () => ({ amount: 10_0000_0000n, confirmed: true, spent: false }),
    claim: async (lock, secret) => { claims.push(secret); return 'claim-txid'; },
    refund: async () => 'refund-txid',
  };
  const engine = new SwapEngine({ shbc: { backend: api, account: { pub: new Uint8Array(33) } }, chains: {}, store, now: () => NOW });
  engine.shbcAdapter = shbcStub;
  store.set('swaps', [{ id: 'offer', role: 'taker', status: 'taken', take: 'take-txid', secret: '11'.repeat(32),
    hash: '22'.repeat(32), T1: NOW + 16 * H,
    offer: { txid: 'offer', side: 0, chain: 'btc', shbc: '1000000000', other: '100000', maker_pub: '02' + '33'.repeat(32), maker_other: '02' + '44'.repeat(32) } }]);
  return { engine, claims, store };
}

test('taker claims while the maker lock has time left', async () => {
  const { engine, claims, store } = setup(5 * H);
  await engine.tick();
  assert.equal(claims.length, 1);
  assert.equal(store.get('swaps')[0].status, 'complete');
});

test('taker keeps the secret when the maker lock is about to become refundable', async () => {
  for (const left of [TIMING.claimMargin - 60, 10 * 60, 0, -H]) {
    const { engine, claims, store } = setup(left);
    await engine.tick();
    assert.equal(claims.length, 0, `no claim with ${left} s left`);
    assert.equal(store.get('swaps')[0].tooLate, true);
    assert.equal(store.get('swaps')[0].status, 'taken', 'waits for its own refund');
  }
});
