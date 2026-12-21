// The bridge's 2-of-3 cold address, set up the way WRAPPED.md does it: two password-protected node wallets and one paper
// phrase (dev/owner-key.mjs). Checks the bridge's own code can pay it and see its balance, and that every pair of keys
// can spend it while one key alone can't.
import test from 'node:test';
import assert from 'node:assert/strict';
import { base58check, hex } from '@scure/base';
import { sha256 } from '@noble/hashes/sha2.js';
import { startChain } from './chains.js';
import { accounts, newPhrase, SHBC_NETS } from '../src/keys.js';
import { UtxoWallet, scriptForAddress } from '../src/utxo.js';

test('2-of-3 cold address: paid and seen by the bridge code, spendable by any two keys', { timeout: 300_000 }, async () => {
  const c = await startChain('cold', 29981, 29982, 29983);
  try {
    const { rpc, mine } = c, net = SHBC_NETS.regtest;
    const url = 'http://127.0.0.1:29981/wallet/';
    const w = async (name, method, ...params) => {
      const fs = await import('node:fs');
      const cookie = fs.readFileSync(`${c.dir}/regtest/.cookie`, 'utf8').trim();
      const j = await (await fetch(url + name, { method: 'POST', headers: { Authorization: 'Basic ' + Buffer.from(cookie).toString('base64') },
        body: JSON.stringify({ id: 0, method, params }) })).json();
      if (j.error) throw new Error(`${method}: ${j.error.message}`);
      return j.result;
    };
    const pubs = [];
    for (const n of ['k1', 'k2']) {
      await rpc('createwallet', n);
      await w(n, 'encryptwallet', 'test-' + n);
      pubs.push((await w(n, 'getaddressinfo', await w(n, 'getnewaddress', 'cold', 'bech32'))).pubkey);   // taken while locked
    }
    const paper = accounts(newPhrase(), 'regtest').shbc;
    pubs.push(hex.encode(paper.pub));
    const ms = await rpc('createmultisig', 2, pubs, 'bech32');
    const info = await rpc('validateaddress', ms.address);
    assert.equal(hex.encode(scriptForAddress(ms.address, net)), info.scriptPubKey);

    const hot = new UtxoWallet('shbc', net, c.backend, accounts(newPhrase(), 'regtest').shbc);
    await w('w', 'sendtoaddress', hot.account.address, 100); await mine(1);
    for (let i = 0; i < 3; i++) {                               // three payments, by the same code moveToCold uses
      const t = await hot.build([{ address: ms.address, amount: 10_00000000n }]);
      await rpc('sendrawtransaction', t.hex); await mine(1);
    }
    const seen = await c.backend.utxos(ms.address);
    const coins = Array.isArray(seen) ? seen : seen.utxos;
    assert.equal(coins.length, 3);
    assert.equal(coins.reduce((a, u) => a + BigInt(u.amount), 0n), 30_00000000n);

    const wif = base58check(sha256).encode(new Uint8Array([Number(process.env.WIF || 239), ...paper.priv, 1]));
    const sign = {
      k1: async p => { await w('k1', 'walletpassphrase', 'test-k1', 30); const r = await w('k1', 'walletprocesspsbt', p); await w('k1', 'walletlock'); return r.psbt; },
      k2: async p => { await w('k2', 'walletpassphrase', 'test-k2', 30); const r = await w('k2', 'walletprocesspsbt', p); await w('k2', 'walletlock'); return r.psbt; },
      paper: async p => (await rpc('descriptorprocesspsbt', p, [`pk(${wif})`])).psbt,
    };
    const start = async u => rpc('utxoupdatepsbt', await rpc('createpsbt', [{ txid: u.txid, vout: u.vout }], [{ [await w('w', 'getnewaddress')]: 9.999 }]), [ms.descriptor]);
    for (const k of Object.keys(sign)) assert.equal((await rpc('finalizepsbt', await sign[k](await start(coins[0])))).complete, false, `${k} alone must not be enough`);
    const pairs = [['k1', 'k2'], ['k1', 'paper'], ['k2', 'paper']];
    for (let i = 0; i < 3; i++) {
      const [a, b] = pairs[i];
      const f = await rpc('finalizepsbt', await sign[b](await sign[a](await start(coins[i]))));
      assert.equal(f.complete, true, `${a} + ${b} sign`);
      const txid = await rpc('sendrawtransaction', f.hex); await mine(1);
      assert.equal((await w('w', 'gettransaction', txid)).confirmations, 1);
      console.log(`${a} + ${b}: spent and confirmed`);
    }
  } finally { await c.stop(); }
});
