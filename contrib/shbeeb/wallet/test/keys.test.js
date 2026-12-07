import test from 'node:test';
import assert from 'node:assert/strict';
import { accounts, encryptPhrase, decryptPhrase, validPhrase, newPhrase } from '../src/keys.js';

const PHRASE = 'abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon about';

test('standard test vectors', () => {
  const a = accounts(PHRASE, 'main');
  assert.equal(a.btc.address, 'bc1qcr8te4kr609gcawutmrza0j4xv80jy8z306fyu');
  assert.equal(a.eth.address, '0x9858EfFD232B4033E47d90003D41EC34EcaEda94');
  assert.equal(a.tron.address, 'TUEZSdKsoDHQMeZwihtdoBiN46zxhGWYdH');
  assert.equal(a.sol.address, 'HAgk14JpMQLgt6rVgv7cBQFJWFto5Dqxi472uT3DKpqk');
  assert.match(a.shbc.address, /^shb1q[02-9ac-hj-np-z]{38}$/);
  assert.match(accounts(PHRASE, 'regtest').shbc.address, /^shbrt1q/);
});

test('vault round trip and wrong password', async () => {
  const p = newPhrase();
  assert.ok(validPhrase(p));
  const v = await encryptPhrase(p, 'correct horse');
  assert.equal(await decryptPhrase(v, 'correct horse'), p);
  await assert.rejects(decryptPhrase(v, 'nope'), /Wrong password/);
});
