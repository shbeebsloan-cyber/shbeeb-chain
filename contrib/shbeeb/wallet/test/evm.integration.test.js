// End-to-end SHBC <-> ETH swaps: a private regtest Shbeeb chain and an in-memory Ethereum chain (ganache) running
// the real ShbeebSwap contract. Same code path as BNB Smart Chain (and TRON, whose VM runs the same bytecode).
import test from 'node:test';
import assert from 'node:assert/strict';
import ganache from 'ganache';
import { BrowserProvider, ContractFactory, Wallet, hexlify, parseEther } from 'ethers';
import { accounts, newPhrase, SHBC_NETS } from '../src/keys.js';
import { UtxoWallet } from '../src/utxo.js';
import { EvmWallet, evmAdapter } from '../src/evm.js';
import { ABI, BYTECODE } from '../src/swapContract.js';
import { SwapEngine } from '../src/swap.js';
import { startChain, memStore, sleep } from './chains.js';

test('SHBC <-> ETH swaps through the ShbeebSwap contract', { timeout: 600_000 }, async () => {
  const A = await startChain('shbc-evm', 29881, 29882, 29883);
  const makerPhrase = newPhrase(), takerPhrase = newPhrase();
  const mk = accounts(makerPhrase, 'regtest'), tk = accounts(takerPhrase, 'regtest');
  const deployer = Wallet.createRandom();
  const g = ganache.provider({ logging: { quiet: true }, chain: { chainId: 1337 },
    wallet: { accounts: [deployer, { privateKey: hexlify(mk.eth.priv) }, { privateKey: hexlify(tk.eth.priv) }]
      .map(a => ({ secretKey: a.privateKey, balance: '0x' + parseEther('100').toString(16) })) } });
  const provider = new BrowserProvider(g);
  const evmNow = async () => Number((await provider.getBlock('latest')).timestamp);
  const factory = new ContractFactory(ABI, BYTECODE, new Wallet(deployer.privateKey, provider));
  const contract = await (await factory.deploy()).waitForDeployment();
  const address = await contract.getAddress();
  const clock = { t: Math.floor(Date.now() / 1000) };
  const logs = [];
  const person = acc => {
    const shbc = new UtxoWallet('shbc', SHBC_NETS.regtest, A.backend, acc.shbc);
    const eth = new EvmWallet('eth', provider, acc.eth, address);
    return { shbc, eth, engine: new SwapEngine({ shbc, chains: { eth: evmAdapter(eth) }, store: memStore(), now: () => clock.t, log: m => logs.push(m) }) };
  };
  try {
    const maker = person(mk), taker = person(tk);
    for (const p of [maker, taker]) await A.rpc('sendtoaddress', p.shbc.account.address, 50);
    await A.mine();
    await sleep(5200);
    const step = async () => { await A.mine(30); await sleep(5200); };
    const bal = async () => ({ mS: await maker.shbc.balance(), mE: await maker.eth.balance(), tS: await taker.shbc.balance(), tE: await taker.eth.balance() });
    const near = (x, y, tol, what) => assert.ok(x - y <= tol && y - x <= tol, `${what}: ${x} vs ${y}`);
    const GAS = parseEther('0.01');

    // 1. maker sells 10 SHBC for 1.5 ETH (taker locks ETH in the contract first)
    let b0 = await bal();
    const o1 = await maker.engine.makeOffer({ side: 0, chain: 'eth', shbc: 10_0000_0000n, other: 1_500_000_000n });
    await step();
    await taker.engine.take((await A.backend.offers()).find(o => o.txid === o1.id));
    await step();
    assert.equal((await maker.engine.tick()).find(s => s.id === o1.id).status, 'filled');
    await step();
    assert.equal((await taker.engine.tick()).find(s => s.id === o1.id).status, 'complete');
    await step();
    assert.equal((await maker.engine.tick()).find(s => s.id === o1.id).status, 'complete');
    await step();
    let b1 = await bal();
    near(b1.tS - b0.tS, 10_0000_0000n, 20_000n, 'taker SHBC');
    near(b0.tE - b1.tE, parseEther('1.5'), GAS, 'taker ETH');
    near(b1.mE - b0.mE, parseEther('1.5'), GAS, 'maker ETH');
    console.log('swap 1 (sell SHBC for ETH): done |', logs.splice(0).join(' | '));

    // 2. maker buys 4 SHBC with 0.25 ETH (taker locks SHBC first; maker locks ETH)
    b0 = await bal();
    const o2 = await maker.engine.makeOffer({ side: 1, chain: 'eth', shbc: 4_0000_0000n, other: 250_000_000n });
    await step();
    await taker.engine.take((await A.backend.offers()).find(o => o.txid === o2.id));
    await step();
    assert.equal((await maker.engine.tick()).find(s => s.id === o2.id).status, 'filled');
    await step();
    assert.equal((await taker.engine.tick()).find(s => s.id === o2.id).status, 'complete');
    await step();
    assert.equal((await maker.engine.tick()).find(s => s.id === o2.id).status, 'complete');
    await step();
    b1 = await bal();
    near(b1.mS - b0.mS, 4_0000_0000n, 30_000n, 'maker SHBC');
    near(b1.tE - b0.tE, parseEther('0.25'), GAS, 'taker ETH');
    console.log('swap 2 (buy SHBC with ETH): done |', logs.splice(0).join(' | '));

    // 3. maker vanishes after a take: the taker's ETH comes back from the contract after its timelock
    const o3 = await maker.engine.makeOffer({ side: 0, chain: 'eth', shbc: 1_0000_0000n, other: 300_000_000n });
    await step();
    b0 = await bal();
    const t3 = await taker.engine.take((await A.backend.offers()).find(o => o.txid === o3.id));
    await step();
    assert.ok(b0.tE - (await bal()).tE >= parseEther('0.3'), 'ETH locked');
    assert.equal((await taker.engine.tick()).find(s => s.id === o3.id).status, 'taken', 'no refund before the timelock');
    await g.request({ method: 'evm_setTime', params: [(t3.T1 + 3600) * 1000] });
    await g.request({ method: 'evm_mine', params: [] });
    clock.t = await evmNow();
    assert.equal((await taker.engine.tick()).find(s => s.id === o3.id).status, 'refunded');
    near((await bal()).tE, b0.tE, GAS, 'taker ETH after refund');
    console.log('swap 3 (maker offline): refunded |', logs.splice(0).join(' | '));
  } finally {
    await A.stop();
  }
});
