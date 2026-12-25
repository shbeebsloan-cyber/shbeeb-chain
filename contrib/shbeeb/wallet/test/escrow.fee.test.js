// An escrow payout pays at least the lowest fee nodes accept, whatever kind of address it goes to.
import test from 'node:test';
import assert from 'node:assert/strict';
import { HDKey } from '@scure/bip32';
import { Transaction } from '@scure/btc-signer';
import { hex, bech32m, createBase58check } from '@scure/base';
import { sha256 } from '@noble/hashes/sha2.js';
import { utxoVault } from '../src/escrowVaults.js';
import { SHBC_NETS, BTC_NETS, LTC_NETS } from '../src/keys.js';

const NETS = { shbc: [SHBC_NETS, 9733], btc: [BTC_NETS, 0], ltc: [LTC_NETS, 2] };
const root = HDKey.fromMasterSeed(new Uint8Array(32).fill(7));
const b58 = createBase58check(sha256), h20 = new Uint8Array(20).fill(5);

for (const [coin, [{ main: net }, coinType]] of Object.entries(NETS)) {
  const v = utxoVault(coin, { root, net, coinType, backend: {} });
  const own = v.address(3);
  const to = { segwit: own, script: b58.encode(Uint8Array.from([net.scriptHash, ...h20])),
    taproot: bech32m.encode(net.bech32, [1, ...bech32m.toWords(new Uint8Array(32).fill(1))]) };
  for (const [kind, address] of Object.entries(to)) for (const nIn of [1, 2, 5]) for (const rate of [1n, 2n]) {
    test(`${coin}: ${nIn} input(s) to a ${kind} address at ${rate}/vB`, async () => {
      if (!v.validAddress(address)) return assert.notEqual(kind, 'segwit');       // a kind this coin doesn't take
      const utxos = Array.from({ length: nIn }, (_, i) => ({ txid: hex.encode(new Uint8Array(32).fill(i + 1)), vout: 0, amount: '5200000' }));
      const { txs: [t] } = await v.build({ index: 3 }, Object.assign([{ to: address, amount: null }],
        { house: [{ to: own, amount: '13000' }, { to: v.address(4), amount: '13000' }] }), { utxos, feeRate: rate });
      const tx = Transaction.fromRaw(typeof t.raw === 'string' ? hex.decode(t.raw) : t.raw, { allowUnknownOutputs: true });
      const out = Array.from({ length: tx.outputsLength }, (_, i) => tx.getOutput(i).amount).reduce((a, x) => a + x, 0n);
      const fee = 5200000n * BigInt(nIn) - out;
      assert.equal(fee, BigInt(t.fee));
      assert.ok(fee >= BigInt(tx.vsize) * rate, `fee ${fee} for ${tx.vsize} vB`);
      assert.ok(fee <= BigInt(tx.vsize + 2 + nIn) * rate, `fee ${fee} is too much for ${tx.vsize} vB`);
    });
  }
}
