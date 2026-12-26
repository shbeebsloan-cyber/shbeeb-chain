// SHBC <-> TRX swaps. There is no local TRON node to run, so this test stands up a small fake of the TronGrid HTTP API
// on top of ganache: it builds TRON-shaped transactions, checks the wallet's TRON signature (recovering the signer from
// the txID, as a TRON node does), then runs the call on the real ShbeebSwap bytecode. That exercises everything in
// src/tron.js except TRON's own protobuf encoding and energy accounting. 1 sun = 1 wei inside the fake.
import test from 'node:test';
import assert from 'node:assert/strict';
import ganache from 'ganache';
import { BrowserProvider, ContractFactory, Wallet, hexlify, parseEther, id as keccakId, getAddress } from 'ethers';
import { secp256k1 } from '@noble/curves/secp256k1.js';
import { sha256 } from '@noble/hashes/sha2.js';
import { hex } from '@scure/base';
import { accounts, newPhrase, SHBC_NETS, tronToHex20, tronFromHex20, ethAddress } from '../src/keys.js';
import { UtxoWallet } from '../src/utxo.js';
import { TronApi, TronWallet, tronAdapter } from '../src/tron.js';
import { ABI, BYTECODE } from '../src/swapContract.js';
import { SwapEngine } from '../src/swap.js';
import { startChain, memStore, sleep } from './chains.js';

function fakeTronGrid(provider, keys) {
  const signers = new Map(keys.map(k => { const w = new Wallet(hexlify(k), provider); return [w.address.toLowerCase(), w]; }));
  const evm = a => '0x' + hex.encode(tronToHex20(a));
  const results = new Map();
  const build = raw => { const raw_data_hex = hex.encode(new TextEncoder().encode(JSON.stringify(raw))); return { txID: hex.encode(sha256(hex.decode(raw_data_hex))), raw_data: raw, raw_data_hex }; };
  const calldata = b => keccakId(b.function_selector).slice(0, 10) + b.parameter;
  const routes = {
    '/wallet/getaccount': async b => ({ balance: Number(await provider.send('eth_getBalance', [evm(b.address), 'latest'])) }),
    '/wallet/createtransaction': async b => build({ from: evm(b.owner_address), to: evm(b.to_address), value: String(b.amount) }),
    '/wallet/triggersmartcontract': async b => ({ result: { result: true },
      transaction: build({ from: evm(b.owner_address), to: evm(b.contract_address), value: String(b.call_value || 0), data: calldata(b) }) }),
    '/wallet/triggerconstantcontract': async b => ({ result: { result: true },
      constant_result: [(await provider.send('eth_call', [{ from: evm(b.owner_address), to: evm(b.contract_address), data: calldata(b) }, 'latest'])).slice(2)] }),
    '/wallet/broadcasttransaction': async tx => {
      if (hex.encode(sha256(hex.decode(tx.raw_data_hex))) !== tx.txID) return { result: false, message: 'bad txid' };
      const sig = hex.decode(tx.signature[0]);
      const pub = secp256k1.Signature.fromBytes(sig.slice(0, 64), 'compact').addRecoveryBit(sig[64] - 27).recoverPublicKey(hex.decode(tx.txID)).toBytes(false);
      const signer = ethAddress(pub).toLowerCase();
      if (signer !== tx.raw_data.from.toLowerCase()) return { result: false, message: 'signature does not match owner' };
      const w = signers.get(signer);
      try {
        const sent = await w.sendTransaction({ to: getAddress(tx.raw_data.to), value: BigInt(tx.raw_data.value), data: tx.raw_data.data || '0x', gasLimit: 500_000, gasPrice: 1, type: 0 });
        const r = await sent.wait();
        results.set(tx.txID, r.status === 1 ? 'SUCCESS' : 'REVERT');
      } catch (e) { console.log('fake revert:', tx.raw_data.data?.slice(0, 10), JSON.stringify(e.error || e.info || e.message).slice(0, 400)); results.set(tx.txID, 'REVERT'); }
      return { result: true };
    },
    '/wallet/gettransactioninfobyid': async b => (results.has(b.value) ? { blockNumber: 1, receipt: { result: results.get(b.value) } } : {}),
  };
  return async (url, init) => {
    const path = new URL(url).pathname;
    const out = await routes[path](JSON.parse(init.body));
    return { ok: true, status: 200, json: async () => out };
  };
}

test('SHBC <-> TRX swaps through the ShbeebSwap contract (TronGrid fake)', { timeout: 600_000 }, async () => {
  const A = await startChain('shbc-tron', 29891, 29892, 29893);
  const mk = accounts(newPhrase(), 'regtest'), tk = accounts(newPhrase(), 'regtest');
  const deployer = Wallet.createRandom();
  const g = ganache.provider({ logging: { quiet: true }, chain: { chainId: 1337, hardfork: 'berlin' }, miner: { defaultGasPrice: 1 },
    wallet: { accounts: [{ secretKey: deployer.privateKey, balance: '0x' + parseEther('100').toString(16) },
      ...[mk.tron.priv, tk.tron.priv].map(k => ({ secretKey: hexlify(k), balance: '0x' + (10n ** 15n).toString(16) }))] } });   // 1e9 TRX each: fits in a JS number, like real TRON balances
  const provider = new BrowserProvider(g);
  const contract = await (await new ContractFactory(ABI, BYTECODE, new Wallet(deployer.privateKey, provider)).deploy()).waitForDeployment();
  const contractT = tronFromHex20(hex.decode((await contract.getAddress()).slice(2).toLowerCase()));
  const api = new TronApi('http://fake-trongrid', { fetch: fakeTronGrid(provider, [mk.tron.priv, tk.tron.priv]) });
  const clock = { t: Math.floor(Date.now() / 1000) };
  const logs = [];
  const person = acc => {
    const shbc = new UtxoWallet('shbc', SHBC_NETS.regtest, A.backend, acc.shbc);
    const trx = new TronWallet(api, acc.tron, contractT);
    trx.wait = async (txid) => trx.constructor.prototype.wait.call(trx, txid, { every: 10 });
    return { shbc, trx, engine: new SwapEngine({ shbc, chains: { tron: tronAdapter(trx) }, store: memStore(), now: () => clock.t, log: m => logs.push(m) }) };
  };
  try {
    const maker = person(mk), taker = person(tk);
    assert.ok(maker.trx.address.startsWith('T'));
    for (const p of [maker, taker]) await A.rpc('sendtoaddress', p.shbc.account.address, 50);
    await A.mine();
    await sleep(5200);
    const step = async () => { await A.mine(30); await sleep(5200); };
    const GAS = 2_000_000n;                     // gas price is 1 wei/sun in the fake
    const near = (x, y, tol, what) => assert.ok(x - y <= tol && y - x <= tol, `${what}: ${x} vs ${y}`);

    // plain send
    const before = await taker.trx.balance();
    await maker.trx.wait(await maker.trx.send(taker.trx.address, 5_000_000n));
    assert.equal(await taker.trx.balance() - before, 5_000_000n, 'TRX send arrived');

    // 1. maker sells 10 SHBC for 2,000 TRX
    const tB0 = await taker.shbc.balance(), mT0 = await maker.trx.balance();
    const o1 = await maker.engine.makeOffer({ side: 0, chain: 'tron', shbc: 10_0000_0000n, other: 2_000_000_000n });
    await step();
    await taker.engine.take((await A.backend.offers()).find(o => o.txid === o1.id));
    await step();
    assert.equal((await maker.engine.tick()).find(s => s.id === o1.id).status, 'filled');
    await step();
    assert.equal((await taker.engine.tick()).find(s => s.id === o1.id).status, 'complete');
    await step();
    assert.equal((await maker.engine.tick()).find(s => s.id === o1.id).status, 'complete');
    await step();
    near(await taker.shbc.balance() - tB0, 10_0000_0000n, 20_000n, 'taker SHBC');
    near(await maker.trx.balance() - mT0, 2_000_000_000n, GAS, 'maker TRX');
    console.log('swap 1 (sell SHBC for TRX): done |', logs.splice(0).join(' | '));

    // 2. maker buys 3 SHBC with 700 TRX
    const mB0 = await maker.shbc.balance(), tT0 = await taker.trx.balance();
    const o2 = await maker.engine.makeOffer({ side: 1, chain: 'tron', shbc: 3_0000_0000n, other: 700_000_000n });
    await step();
    await taker.engine.take((await A.backend.offers()).find(o => o.txid === o2.id));
    await step();
    assert.equal((await maker.engine.tick()).find(s => s.id === o2.id).status, 'filled');
    await step();
    assert.equal((await taker.engine.tick()).find(s => s.id === o2.id).status, 'complete');
    await step();
    assert.equal((await maker.engine.tick()).find(s => s.id === o2.id).status, 'complete');
    await step();
    near(await maker.shbc.balance() - mB0, 3_0000_0000n, 30_000n, 'maker SHBC');
    near(await taker.trx.balance() - tT0, 700_000_000n, GAS, 'taker TRX');
    console.log('swap 2 (buy SHBC with TRX): done |', logs.splice(0).join(' | '));
  } finally {
    await A.stop();
  }
});
