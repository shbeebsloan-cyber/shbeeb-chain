// Fee splits never make dust outputs (a 0.01 LTC trade once split its fee into two 2,500-litoshi outputs LTC won't relay).
import test from 'node:test';
import assert from 'node:assert/strict';
import { foldFees } from '../src/escrowVaults.js';
import { dustFor, DUST } from '../src/utxo.js';

const amts = r => r.map(x => [x.to, x.amount]);

test('Litecoin has its own dust limit', () => {
  assert.ok(dustFor('ltc') >= 2940n);
  assert.equal(dustFor('btc'), DUST);
  assert.equal(dustFor('shbc'), DUST);
});
test('small fee shares go to the biggest share; all too small: the payee keeps the fee', () => {
  const min = dustFor('ltc') * 3n;
  assert.deepEqual(amts(foldFees([{ to: 'me', amount: '2500' }, { to: 'gas', amount: '2500' }], min)), []);
  assert.deepEqual(amts(foldFees([{ to: 'me', amount: '6000' }, { to: 'gas', amount: '6000' }], min)), [['me', 12000n]]);
  assert.deepEqual(amts(foldFees([{ to: 'me', amount: '20000' }, { to: 'gas', amount: '20000' }], min)), [['me', 20000n], ['gas', 20000n]]);
  assert.deepEqual(amts(foldFees({ to: 'me', amount: '20000' }, min)), [['me', 20000n]]);
  assert.deepEqual(amts(foldFees(null, min)), []);
});
