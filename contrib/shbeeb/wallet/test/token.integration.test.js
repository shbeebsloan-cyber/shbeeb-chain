// End-to-end SHBC <-> USDC swaps: a private regtest Shbeeb chain and an in-memory EVM chain (ganache) running the
// real ShbeebTokenSwap contract and a 6-decimal test token standing in for USDC.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import solc from 'solc';
import ganache from 'ganache';
import { BrowserProvider, ContractFactory, Contract, Wallet, hexlify, parseEther } from 'ethers';
import { accounts, newPhrase, SHBC_NETS } from '../src/keys.js';
import { UtxoWallet } from '../src/utxo.js';
import { TokenWallet, tokenAdapter } from '../src/evm.js';
import { ABI, BYTECODE } from '../src/tokenSwapContract.js';
import { SwapEngine } from '../src/swap.js';
import { startChain, memStore, sleep } from './chains.js';

function testToken() {
  const src = fs.readFileSync(new URL('./TestToken.sol', import.meta.url), 'utf8');
  const out = JSON.parse(solc.compile(JSON.stringify({ language: 'Solidity', sources: { 'T.sol': { content: src } },
    settings: { evmVersion: 'paris', outputSelection: { '*': { '*': ['abi', 'evm.bytecode.object'] } } } })));
  const c = out.contracts['T.sol'].TestToken;
  return { abi: c.abi, bytecode: '0x' + c.evm.bytecode.object };
}

test('SHBC <-> USDC swaps through the ShbeebTokenSwap contract', { timeout: 600_000 }, async () => {
  const mk = accounts(newPhrase(), 'regtest'), tk = accounts(newPhrase(), 'regtest');
  const deployer = Wallet.createRandom();
  const g = ganache.provider({ logging: { quiet: true }, chain: { chainId: 1337 }, miner: { instamine: 'eager' },
    wallet: { accounts: [deployer, { privateKey: hexlify(mk.eth.priv) }, { privateKey: hexlify(tk.eth.priv) }]
      .map(a => ({ secretKey: a.privateKey, balance: '0x' + parseEther('100').toString(16) })) } });
  const provider = new BrowserProvider(g);
  const dep = new Wallet(deployer.privateKey, provider);
  // explicit nonces: the in-memory chain can report a stale count between back-to-back deploys
  let nonce = await provider.getTransactionCount(dep.address);
  const swap = await (await new ContractFactory(ABI, BYTECODE, dep).deploy({ nonce: nonce++ })).waitForDeployment();
  const T = testToken();
  const token = await (await new ContractFactory(T.abi, T.bytecode, dep).deploy({ nonce: nonce++ })).waitForDeployment();
  const tokenAddr = await token.getAddress(), swapAddr = await swap.getAddress();
  const tok = new Contract(tokenAddr, T.abi, dep);
  assert.notEqual(tokenAddr, swapAddr);
  for (const a of [mk, tk]) await (await tok.mint(new Wallet(hexlify(a.eth.priv)).address, 1000_000000n, { nonce: nonce++ })).wait();   // 1,000 USDC each
  const evmNow = async () => Number((await provider.getBlock('latest')).timestamp);
  const clock = { t: Math.floor(Date.now() / 1000) };
  const logs = [];
  const person = acc => {
    const shbc = new UtxoWallet('shbc', SHBC_NETS.regtest, A.backend, acc.shbc);
    const usdc = new TokenWallet('usdcpol', provider, acc.eth, tokenAddr, swapAddr);
    return { shbc, usdc, engine: new SwapEngine({ shbc, chains: { usdcpol: tokenAdapter(usdc) }, store: memStore(), now: () => clock.t, log: m => logs.push(m) }) };
  };
  const A = await startChain('shbc-token', 29891, 29892, 29893);
  try {
    const maker = person(mk), taker = person(tk);
    for (const p of [maker, taker]) await A.rpc('sendtoaddress', p.shbc.account.address, 50);
    await A.mine();
    await sleep(5200);
    const step = async () => { await A.mine(30); await sleep(5200); };
    const bal = async () => ({ mS: await maker.shbc.balance(), mU: await maker.usdc.balance(), tS: await taker.shbc.balance(), tU: await taker.usdc.balance() });
    const near = (x, y, tol, what) => assert.ok(x - y <= tol && y - x <= tol, `${what}: ${x} vs ${y}`);

    // 1. maker sells 10 SHBC for 12.5 USDC (taker approves and locks USDC first)
    let b0 = await bal();
    const o1 = await maker.engine.makeOffer({ side: 0, chain: 'usdcpol', shbc: 10_0000_0000n, other: 12_500000n });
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
    assert.equal(b0.tU - b1.tU, 12_500000n, 'taker paid exactly 12.5 USDC');
    assert.equal(b1.mU - b0.mU, 12_500000n, 'maker got exactly 12.5 USDC');
    console.log('swap 1 (sell SHBC for USDC): done |', logs.splice(0).join(' | '));

    // 2. maker buys 4 SHBC with 3 USDC (taker locks SHBC first; maker locks USDC)
    b0 = await bal();
    const o2 = await maker.engine.makeOffer({ side: 1, chain: 'usdcpol', shbc: 4_0000_0000n, other: 3_000000n });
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
    assert.equal(b1.tU - b0.tU, 3_000000n, 'taker got exactly 3 USDC');
    console.log('swap 2 (buy SHBC with USDC): done |', logs.splice(0).join(' | '));

    // 3. maker vanishes after a take: the taker's USDC comes back after its timelock
    const o3 = await maker.engine.makeOffer({ side: 0, chain: 'usdcpol', shbc: 1_0000_0000n, other: 2_000000n });
    await step();
    b0 = await bal();
    const t3 = await taker.engine.take((await A.backend.offers()).find(o => o.txid === o3.id));
    await step();
    assert.equal(b0.tU - (await bal()).tU, 2_000000n, 'USDC locked');
    assert.equal((await taker.engine.tick()).find(s => s.id === o3.id).status, 'taken', 'no refund before the timelock');
    await g.request({ method: 'evm_setTime', params: [(t3.T1 + 3600) * 1000] });
    await g.request({ method: 'evm_mine', params: [] });
    clock.t = await evmNow();
    assert.equal((await taker.engine.tick()).find(s => s.id === o3.id).status, 'refunded');
    assert.equal((await bal()).tU, b0.tU, 'taker USDC back in full');
    console.log('swap 3 (maker offline): refunded |', logs.splice(0).join(' | '));
  } finally {
    await A.stop();
  }
});
