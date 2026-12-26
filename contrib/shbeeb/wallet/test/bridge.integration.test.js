// The wSHBC bridge end to end: a private regtest Shbeeb chain and an in-memory EVM chain (ganache) standing in for
// Base, running the real WrappedShbc contract. Wrap, unwrap, no double mint, a crash before broadcast (same signed
// payout resent, paid once), held deposits/unwraps, the daily limit, moving to the cold address, and the reserve check
// pausing the contract when wSHBC appears that no SHBC backs.
import test from 'node:test';
import assert from 'node:assert/strict';
import ganache from 'ganache';
import { BrowserProvider, ContractFactory, HDNodeWallet, NonceManager, Wallet, id, parseEther } from 'ethers';
import { newPhrase, SHBC_NETS } from '../src/keys.js';
import { ABI, BYTECODE } from '../src/wshbcContract.js';
import { Bridge } from '../src/bridge.js';
import { startChain, memStore, sleep } from './chains.js';

const S = 100_000_000n;
const NET = SHBC_NETS.regtest;

test('wSHBC bridge: wrap, unwrap, crash safety, limits, reserve check', { timeout: 900_000 }, async () => {
  const A = await startChain('bridge', 29981, 29982, 29983);
  const seed = newPhrase();
  const minterKey = HDNodeWallet.fromPhrase(seed);                      // m/44'/60'/0'/0/0, the bridge's minter
  const ownerKey = Wallet.createRandom(), aliceKey = Wallet.createRandom();
  const g = ganache.provider({ logging: { quiet: true }, chain: { chainId: 8453 }, miner: { instamine: 'eager' },
    wallet: { accounts: [ownerKey, minterKey, aliceKey].map(k => ({ secretKey: k.privateKey, balance: '0x' + parseEther('10').toString(16) })) } });
  const provider = new BrowserProvider(g);
  const owner = new NonceManager(new Wallet(ownerKey.privateKey, provider)), alice = new NonceManager(new Wallet(aliceKey.privateKey, provider));
  const token = await (await new ContractFactory(ABI, BYTECODE, owner).deploy(ownerKey.address, minterKey.address, 50_000n * S, 20_000n * S, 5n * S)).waitForDeployment();
  const contract = await token.getAddress();
  const store = memStore();
  store.state = {}; store.save = () => { store.saved = JSON.parse(JSON.stringify(store.state)); };
  const opts = { wrapConf: 30, evmConf: 0, minWrap: 50n * S, wrapFee: 10n * S, unwrapFee: 2n * S, maxAutoUnwrap: 1000n * S };
  const logs = [];
  const make = (o = {}) => new Bridge({ seed, shbc: { backend: A.backend, net: NET }, evm: { provider, second: provider, contract }, store, opts: { ...opts, ...o }, log: m => logs.push(m) });
  let br = make();
  const tk = token.connect(alice);
  const bal = a => token.balanceOf(a);
  const shbcAt = async addr => (await A.backend.utxos(addr)).reduce((s, u) => s + BigInt(u.amount), 0n);
  try {
    assert.equal(br.minterAddress, minterKey.address);

    // ---- 1. wrap 100 SHBC: nothing until 30 confirmations, then 90 wSHBC (10 fee)
    const dep = br.depositAddress(aliceKey.address, 'ip1');
    assert.equal(make().depositAddress(aliceKey.address), dep, 'same deposit address every time');
    assert.match(dep, /^shrt1|^bcrt1|^shb/);
    const t1 = await A.rpc('sendtoaddress', dep, 100);
    await A.mine(5); await br.tick();
    assert.equal(await bal(aliceKey.address), 0n);
    assert.equal(br.history(aliceKey.address).deposits[0].status, 'confirming');
    await A.mine(25); await br.tick();
    assert.equal(await bal(aliceKey.address), 90n * S);
    assert.equal(br.history(aliceKey.address).deposits.find(d => d.txid === t1).status, 'minting');
    await br.tick();
    assert.equal(br.history(aliceKey.address).deposits.find(d => d.txid === t1).status, 'minted');

    // ---- 2. a lost "minted" mark never mints twice (the contract remembers the deposit)
    for (const d of Object.values(store.state.deposits)) d.status = 'mint';
    await make().tick();
    assert.equal(await bal(aliceKey.address), 90n * S);
    assert.equal(await token.totalSupply(), 90n * S);

    // ---- 3. a deposit under the minimum is held, not minted
    await A.rpc('sendtoaddress', dep, 10); await A.mine(30); await br.tick();
    assert.equal(Object.values(store.state.deposits).filter(d => d.status === 'held-small').length, 1);
    assert.equal(await token.totalSupply(), 90n * S);

    // ---- 4. unwrap 40 wSHBC: 38 SHBC arrive (2 fee), once
    const to1 = await A.rpc('getnewaddress');
    await (await tk.unwrap(40n * S, to1)).wait();
    await br.tick();
    assert.equal(store.state.unwraps['1'].status, 'sending');
    await A.mine(1); await br.tick();
    assert.equal(store.state.unwraps['1'].status, 'paid');
    assert.equal(await shbcAt(to1), 38n * S);

    // ---- 5. crash after signing and saving, before broadcasting: the next run sends the SAME transaction, paid once
    const to2 = await A.rpc('getnewaddress');
    await (await tk.unwrap(20n * S, to2)).wait();
    const real = A.backend.broadcast.bind(A.backend);
    A.backend.broadcast = async () => { throw new Error('network down'); };
    await br.tick();
    const u2 = store.state.unwraps['2'];
    assert.equal(u2.status, 'sending');
    const signed = store.state.sends[u2.txid].raw;
    A.backend.broadcast = real;
    br = make();                                                          // "restart"
    await br.tick();
    assert.equal(store.state.sends[u2.txid].raw, signed);
    await A.mine(1); await br.tick(); await br.tick();
    assert.equal(store.state.unwraps['2'].status, 'paid');
    assert.equal(await shbcAt(to2), 18n * S);
    const got = await A.backend.utxos(to2);
    assert.deepEqual(got.map(u => u.txid), [u2.txid], 'the saved transaction is the one that paid');
    assert.ok(got[0].height > 0);

    // ---- 6. an unwrap to a bad address, and one over the automatic limit, are held for the owners
    await (await tk.unwrap(6n * S, 'shb1qthisisnotarealaddressatall00000000000')).wait();
    await br.tick();
    assert.equal(store.state.unwraps['3'].status, 'held-address');
    // (over the limit: make the limit small for this one)
    br = make({ maxAutoUnwrap: 5n * S });
    await (await tk.unwrap(6n * S, to1)).wait();
    await br.tick();
    assert.equal(store.state.unwraps['4'].status, 'held-large');
    br = make();

    // ---- 7. the daily limit: a deposit over what the minter may still mint waits
    await (await token.connect(owner).setLimits(50_000n * S, 100n * S, 5n * S)).wait();     // minted 90 of 100 today
    const t7 = await A.rpc('sendtoaddress', dep, 60); await A.mine(30); await br.tick();
    const d7 = Object.values(store.state.deposits).find(d => d.txid === t7);
    assert.equal(d7.status, 'mint');
    assert.match(d7.wait, /limit/);
    await (await token.connect(owner).setLimits(50_000n * S, 20_000n * S, 5n * S)).wait();
    await br.tick(); await br.tick();
    assert.equal(d7.status, 'minted');

    // ---- 8. hot SHBC above hotMax moves to the owners' cold address
    const cold = await A.rpc('getnewaddress');
    await A.rpc('sendtoaddress', dep, 500); await A.mine(30); await br.tick(); await br.tick();
    br = make({ coldAddress: cold, hotMax: 100n * S });
    await A.mine(1); await br.tick();
    await A.mine(1); await br.tick();
    assert.ok(await shbcAt(cold) > 400n * S, 'excess moved to cold');
    const r = await br.reserve();
    assert.ok(r.total >= r.supply + r.owed, `reserve ${r.total} covers supply ${r.supply} + owed ${r.owed}`);

    // ---- 9. wSHBC that no SHBC backs (owner mints from nothing): the bridge pauses the contract
    await (await token.connect(owner).mint(ownerKey.address, 5_000n * S, id('not-a-deposit'))).wait();
    await br.tick();
    assert.equal(await token.paused(), true);
    assert.match(br.alarm, /RESERVE SHORT/);

    const info = await br.info();
    assert.equal(info.paused, true);
    assert.equal(info.decimals, 8);
    assert.ok(br.activity().length >= 6);
  } finally {
    await g.disconnect().catch(() => {});
    await A.stop();
  }
  console.log(logs.join('\n'));
});
