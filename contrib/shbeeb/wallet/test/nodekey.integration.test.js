// A node wallet's SHBC keys imported into the wallet: same first address, same balance (mined coins still maturing
// are left out of the spendable amount), and the wallet can spend coins spread over many of the node's addresses.
import test from 'node:test';
import assert from 'node:assert/strict';
import { parseNodeKey, nodeKeys, SHBC_NETS } from '../src/keys.js';
import { UtxoWallet } from '../src/utxo.js';
import { startChain, sleep } from './chains.js';

test('import a node wallet: first address, balance, spend', { timeout: 300_000 }, async () => {
  const A = await startChain('nodekey', 29921, 29922, 29923);
  try {
    // spread some coins over more of the node's receive addresses
    for (let i = 0; i < 5; i++) await A.rpc('sendtoaddress', await A.rpc('getnewaddress'), 3 + i);
    await A.mine(); await sleep(5500);
    const out = JSON.stringify(await A.rpc('listdescriptors', true));
    const { root, origin, desc } = parseNodeKey(out);
    assert.match(desc, /^wpkh\(\[[0-9a-f]{8}\/84h\/1h\/0h\]tprv/);
    const net = SHBC_NETS.regtest;
    const recv = nodeKeys(root, 0, 50, net, origin), change = nodeKeys(root, 1, 50, net, origin);
    const d00 = desc.replace('/0/*)', '/0/0)');
    const nodeFirst = (await A.rpc('deriveaddresses', `${d00}#${(await A.rpc('getdescriptorinfo', d00)).checksum}`))[0];
    assert.equal(recv[0].address, nodeFirst, 'first address matches the node');
    const info = await A.rpc('getaddressinfo', recv[0].address);
    assert.ok(info.ismine && info.hdkeypath.endsWith('/0/0'), 'node agrees it is its /0/0 key');

    const w = new UtxoWallet('shbc', net, A.backend, recv[0], [...recv, ...change]);
    const bal = await w.balance();
    // the node also sends change to Taproot (tr) addresses, which this import does not cover: compare wpkh coins only
    const wpkhSats = async () => (await A.rpc('listunspent', 0)).filter(u => u.desc.startsWith('wpkh('))
      .reduce((a, u) => a + BigInt(Math.round(u.amount * 1e8)), 0n);
    const nb = (await A.rpc('getbalances')).mine;
    assert.equal(bal, await wpkhSats(), 'spendable balance matches the node (wpkh coins)');
    assert.equal(w.immature, BigInt(Math.round(nb.immature * 1e8)), 'maturing mined coins match the node');
    console.log(`first ${recv[0].address} · spendable ${Number(bal) / 1e8} · maturing ${Number(w.immature) / 1e8}`);

    // spend more than any single address holds, to an outside address
    const dest = 'shbrt1q2qp0mtyzy6xy4lsspe9qjttg4keujq5as3vyqt';
    const t = await w.send(dest, 60_0000_0000n);
    await A.mine(); await sleep(5500);
    const tx = await A.rpc('getrawtransaction', t.txid, true, await A.rpc('getbestblockhash'));
    assert.ok(tx.confirmations >= 1, 'send confirmed');
    assert.ok(tx.vin.length > 1, `spent ${tx.vin.length} inputs`);
    assert.equal(await w.balance(), await wpkhSats(), 'node and wallet agree after the send');
    console.log(`sent 60 SHBC with ${tx.vin.length} inputs, fee ${Number(t.fee) / 1e8}`);
  } finally { await A.stop(); }
});
