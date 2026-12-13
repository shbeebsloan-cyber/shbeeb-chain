// Escrow vaults on an in-memory EVM chain (ganache): ETH for a 6-decimal test token standing in for USDC, with the
// gas station paying the token payouts' gas, an overpayment refunded, and a token order cancelled and refunded.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import solc from 'solc';
import ganache from 'ganache';
import { BrowserProvider, ContractFactory, Contract, Wallet, parseEther } from 'ethers';
import { newPhrase } from '../src/keys.js';
import { Escrow, memStore } from '../src/escrow.js';
import { evmVault } from '../src/escrowVaults.js';

function testToken() {
  const src = fs.readFileSync(new URL('./TestToken.sol', import.meta.url), 'utf8');
  const out = JSON.parse(solc.compile(JSON.stringify({ language: 'Solidity', sources: { 'T.sol': { content: src } },
    settings: { evmVersion: 'paris', outputSelection: { '*': { '*': ['abi', 'evm.bytecode.object'] } } } })));
  const c = out.contracts['T.sol'].TestToken;
  return { abi: c.abi, bytecode: '0x' + c.evm.bytecode.object };
}

test('escrow: ETH <-> token on EVM, gas station, overpay refund, token cancel, trading fee', { timeout: 300_000 }, async () => {
  const deployer = Wallet.createRandom();
  const g = ganache.provider({ logging: { quiet: true }, chain: { chainId: 1337 }, miner: { instamine: 'eager' },
    wallet: { accounts: [{ secretKey: deployer.privateKey, balance: '0x' + parseEther('1000').toString(16) }] } });
  const provider = new BrowserProvider(g);
  const dep = new Wallet(deployer.privateKey, provider);
  let nonce = await provider.getTransactionCount(dep.address);
  const T = testToken();
  const tok = new Contract(await (await (await new ContractFactory(T.abi, T.bytecode, dep).deploy({ nonce: nonce++ })).waitForDeployment()).getAddress(), T.abi, dep);
  const tokenAddr = await tok.getAddress();
  // the vaults talk JSON-RPC over fetch: route it into ganache
  const fetch = async (_url, init) => {
    const { method, params } = JSON.parse(init.body);
    try { return { ok: true, json: async () => ({ result: await g.request({ method, params }) }) }; }
    catch (e) { return { ok: true, json: async () => ({ error: { message: e.message } }) }; }
  };
  const mine = async (n = 1) => { for (let i = 0; i < n; i++) await g.request({ method: 'evm_mine', params: [] }); };
  const send = async (to, value) => (await dep.sendTransaction({ to, value, nonce: nonce++ })).wait();
  const ethBal = async a => BigInt(await provider.getBalance(a));
  const tokBal = async a => BigInt(await tok.balanceOf(a));
  const logs = [];
  const esc = new Escrow({ seed: newPhrase(), store: memStore(), log: m => logs.push(m), vaults: e => ({
    eth: evmVault('eth', { root: e.root, rpc: 'x', fetch, chainId: 1337, conf: 2 }),
    usdc: evmVault('usdc', { root: e.root, rpc: 'x', fetch, chainId: 1337, conf: 2, account: 1, token: tokenAddr }),
  }) });
  const tick = async (n = 1) => { for (let i = 0; i < n; i++) { await mine(2); await esc.tick(); } };
  const station = esc.vaults.usdc.station;
  await send(station, parseEther('1'));                     // the operator funds the gas station
  const alice = Wallet.createRandom().address, bob = Wallet.createRandom().address, carol = Wallet.createRandom().address;

  // ---- Alice sells 0.1 ETH for 100 USDC and overpays her deposit by 0.002 ETH
  const o = esc.createOrder({ give: 'eth', give_amount: '100000000', get: 'usdc', get_amount: '100000000', payout: alice, refund: alice });
  assert.equal(o.market, 'eth/usdc'); assert.equal(o.type, 'ask'); assert.equal(o.price, 1000);
  await send(o.deposit.address, parseEther('0.102'));
  await tick();
  assert.equal(esc.s.orders[o.id].status, 'open');
  const t = esc.take(o.id, { payout: bob, refund: bob });
  await (await tok.mint(t.deposit.address, 100_000000n, { nonce: nonce++ })).wait();
  await tick(6);
  assert.equal(esc.s.orders[o.id].status, 'done', logs.join('\n'));
  const bobEth = await ethBal(bob), aliceEth = await ethBal(alice), aliceTok = await tokBal(alice);
  assert.ok(bobEth > parseEther('0.0999') && bobEth < parseEther('0.1'), `bob got ${bobEth} wei`);
  assert.ok(aliceEth > parseEther('0.0019') && aliceEth < parseEther('0.002'), `alice's overpay back: ${aliceEth} wei`);
  assert.equal(aliceTok, 97_000000n, 'alice gets 100 USDC less the 3 USDC token payout fee');
  assert.deepEqual(esc.publicOrder(esc.s.orders[o.id]).fee_bps, { maker: 0, taker: 0 });

  // ---- Carol posts 50 USDC for 0.05 ETH, funds it, cancels: the station pays the refund's gas
  const c = esc.createOrder({ give: 'usdc', give_amount: '50000000', get: 'eth', get_amount: '50000000', payout: carol, refund: carol });
  assert.equal(c.type, 'bid');
  await (await tok.mint(c.deposit.address, 50_000000n, { nonce: nonce++ })).wait();
  await tick();
  assert.equal(esc.s.orders[c.id].status, 'open');
  esc.cancel(c.id, c.token);
  await tick(6);
  assert.equal(await tokBal(carol), 47_000000n);
  assert.equal(esc.s.orders[c.id].status, 'refunded');

  // ---- with a 0.5% trading fee: Dave sells 0.5 ETH for 500 USDC, Erin takes it
  const house = Wallet.createRandom().address, erin = Wallet.createRandom().address, dave = Wallet.createRandom().address;
  const early = esc.createOrder({ give: 'eth', give_amount: '10000000', get: 'usdc', get_amount: '10000000', payout: dave, refund: dave });
  Object.assign(esc.o, { feeBps: 50, feeTo: { eth: 'gas', usdc: house } });          // ETH fees refill the gas station
  assert.deepEqual(esc.publicOrder(esc.s.orders[early.id]).fee_bps, { maker: 0, taker: 0 }, 'posted before the fee: no fee');
  const stationBefore = await ethBal(station);
  const d = esc.createOrder({ give: 'eth', give_amount: '500000000', get: 'usdc', get_amount: '500000000', payout: dave, refund: dave });
  assert.deepEqual(d.fee_bps, { maker: 50, taker: 50 });
  await send(d.deposit.address, parseEther('0.5'));
  await tick();
  const te = esc.take(d.id, { payout: erin, refund: erin });
  await (await tok.mint(te.deposit.address, 500_000000n, { nonce: nonce++ })).wait();
  await tick(6);
  assert.equal(esc.s.orders[d.id].status, 'done', logs.join('\n'));
  assert.equal(await tokBal(dave), 494_500000n, 'dave: 500 USDC less 2.5 (0.5%) less the 3 USDC gas fee');
  assert.equal(await tokBal(house), 5_500000n, 'house: 2.5 USDC trading fee + 3 USDC gas fee');
  const erinEth = await ethBal(erin);
  assert.ok(erinEth > parseEther('0.4974') && erinEth < parseEther('0.4975'), `erin: 0.5 ETH less 0.0025 fee less gas: ${erinEth}`);
  assert.equal(esc.gasAddress('eth'), station);
  const gained = (await ethBal(station)) - stationBefore;      // the fee in, less the gas it sent for the USDC payout
  assert.ok(gained > parseEther('0.0015') && gained < parseEther('0.0025'), `station gained ${gained}`);
  assert.equal(esc.fees().paid.usdc, '5500000');
  assert.ok(Number(esc.fees().to_gas.eth) > 0);
  assert.ok(esc.publicOrder(esc.s.orders[d.id]).payouts.some(x => x.kind === 'fee'));

  // ---- every payout settled, none twice
  const n = Object.keys(esc.s.payouts).length;
  await tick(3);
  assert.equal(Object.keys(esc.s.payouts).length, n);
  assert.ok(Object.values(esc.s.payouts).every(p => p.status === 'final'), JSON.stringify(Object.values(esc.s.payouts).map(p => [p.kind, p.status])));
  const r = await esc.reserves();
  assert.equal(r.usdc.station, station);
  console.log(logs.join('\n'));
});
