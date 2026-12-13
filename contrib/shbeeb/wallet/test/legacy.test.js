// DOGE / BCH: addresses against real mainnet ones, and every signature hash checked against @scure/btc-signer's own
// implementation (legacy for DOGE; BIP143 with SIGHASH_FORKID for BCH), plus the signatures verified.
import test from 'node:test';
import assert from 'node:assert/strict';
import { secp256k1 } from '@noble/curves/secp256k1.js';
import { sha256 } from '@noble/hashes/sha2.js';
import { hex } from '@scure/base';
import { Transaction } from '@scure/btc-signer';
import { legacyScript, legacyAddress, validLegacy, signLegacy, p2pkhScript, cashDecode } from '../src/legacy.js';

test('DOGE and BCH addresses', () => {
  assert.equal(hex.encode(legacyScript('bch', 'bitcoincash:qr5agtachyxvrwxu76vzszan5pnvuzy8dumh7ynrwg')), '76a914e9d42fb8b90cc1b8dcf698280bb3a066ce08876f88ac');
  assert.equal(hex.encode(legacyScript('bch', 'qr5agtachyxvrwxu76vzszan5pnvuzy8dumh7ynrwg')), '76a914e9d42fb8b90cc1b8dcf698280bb3a066ce08876f88ac');
  assert.equal(hex.encode(legacyScript('doge', 'DH5yaieqoZN36fDVciNyRueRGvGLR3mr7L')), '76a914830a7420e63d76244ff7cbd1c248e94c1446325988ac');
  assert.equal(validLegacy('bch', 'bitcoincash:qr5agtachyxvrwxu76vzszan5pnvuzy8dumh7ynrwh'), false);
  assert.equal(validLegacy('doge', 'DH5yaieqoZN36fDVciNyRueRGvGLR3mr7M'), false);
  assert.equal(validLegacy('doge', '1BoatSLRHtKNngkdXEeobR76b53LETtpyT'), false, 'a Bitcoin address is not a DOGE one');
  const priv = secp256k1.utils.randomSecretKey(), pub = secp256k1.getPublicKey(priv);
  for (const c of ['doge', 'bch']) assert.deepEqual(legacyScript(c, legacyAddress(c, pub)), p2pkhScript(pub));
  assert.equal(cashDecode(legacyAddress('bch', pub), 'bitcoincash').type, 'p2pkh');
});

for (const coin of ['doge', 'bch']) test(`${coin}: signature hashes match an independent implementation`, () => {
  const priv = secp256k1.utils.randomSecretKey(), pub = secp256k1.getPublicKey(priv);
  const inputs = [0, 1, 2].map(i => ({ txid: hex.encode(sha256(new Uint8Array([i, 7]))), vout: i, amount: String(1_000_000_000 + i) }));
  const other = secp256k1.getPublicKey(secp256k1.utils.randomSecretKey());
  const outputs = [{ script: p2pkhScript(other), amount: 2_000_000_000n }, { script: p2pkhScript(pub), amount: 990_000_000n }];
  const tx = signLegacy(coin, inputs, outputs, { priv, pub });
  // the same transaction in btc-signer, unsigned, to ask it for the digests
  const ref = new Transaction({ version: coin === 'doge' ? 1 : 2, allowUnknownOutputs: true, allowLegacyWitnessUtxo: true, disableScriptCheck: true });
  for (const u of inputs) ref.addInput({ txid: u.txid, index: u.vout, sequence: 0xffffffff });
  for (const o of outputs) ref.addOutput({ script: o.script, amount: o.amount });
  // parse our raw transaction: each input's scriptSig is <sig+type> <pubkey>
  const raw = hex.decode(tx.hex);
  let p = 4 + 1;
  for (let i = 0; i < inputs.length; i++) {
    p += 36;
    const len = raw[p]; const script = raw.slice(p + 1, p + 1 + len); p += 1 + len + 4;
    const sigLen = script[0], sig = script.slice(1, 1 + sigLen), type = sig[sig.length - 1];
    const digest = coin === 'bch' ? ref.preimageWitnessV0(i, p2pkhScript(pub), 0x41, BigInt(inputs[i].amount))
      : ref.preimageLegacy(i, p2pkhScript(pub), 0x01);
    assert.equal(type, coin === 'bch' ? 0x41 : 0x01);
    assert.ok(secp256k1.verify(sig.slice(0, -1), digest, pub, { prehash: false, format: 'der' }), `input ${i} signature verifies against the reference digest`);
    assert.deepEqual(script.slice(1 + sigLen + 1), pub);
  }
  assert.equal(tx.id, hex.encode(sha256(sha256(raw)).reverse()));
});
