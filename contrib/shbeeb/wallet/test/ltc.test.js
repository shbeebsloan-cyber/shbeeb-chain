// Litecoin and Polygon keys: standard BIP84 / BIP44 addresses (same as other wallets) and the new swap chain ids.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { accounts } from '../src/keys.js';
import { CHAIN_IDS, CHAIN_NAMES, UNITS } from '../src/swapmsg.js';

const ABANDON = 'abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon about';

test('LTC uses BIP84 m/84h/2h/0h/0/0 (the address Litecoin wallets show for this phrase)', () => {
  assert.equal(accounts(ABANDON).ltc.address, 'ltc1qjmxnz78nmc8nq77wuxh25n2es7rzm5c2rkk4wh');
});

test('Polygon uses the same 0x address as Ethereum', () => {
  const a = accounts(ABANDON);
  assert.equal(a.pol.address, a.eth.address);
  assert.equal(a.eth.address, '0x9858EfFD232B4033E47d90003D41EC34EcaEda94');
});

test('swap chain ids for LTC and POL', () => {
  assert.equal(CHAIN_IDS.ltc, 6); assert.equal(CHAIN_IDS.pol, 7);
  assert.equal(CHAIN_NAMES[6], 'ltc'); assert.equal(UNITS.ltc, 1e8); assert.equal(UNITS.pol, 1e9);
});
