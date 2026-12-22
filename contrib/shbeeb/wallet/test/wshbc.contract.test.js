// WrappedShbc rules on an in-memory EVM chain (ganache): who may mint, the daily limit, the cap, one mint per
// deposit, unwrap, pause (minter may only pause), two-step ownership, plain ERC-20 behaviour.
import test from 'node:test';
import assert from 'node:assert/strict';
import ganache from 'ganache';
import { BrowserProvider, ContractFactory, NonceManager, Wallet, id, parseEther } from 'ethers';
import { ABI, BYTECODE } from '../src/wshbcContract.js';

const S = 100_000_000n;     // 1 wSHBC in units

test('WrappedShbc: mint limits, unwrap, pause, ownership', { timeout: 120_000 }, async () => {
  const keys = Array.from({ length: 5 }, () => Wallet.createRandom());
  const g = ganache.provider({ logging: { quiet: true }, chain: { chainId: 1337 }, miner: { instamine: 'eager' },
    wallet: { accounts: keys.map(k => ({ secretKey: k.privateKey, balance: '0x' + parseEther('10').toString(16) })) } });
  const p = new BrowserProvider(g);
  const [owner, minter, alice, bob, newOwner] = keys.map(k => new NonceManager(new Wallet(k.privateKey, p)));   // the in-memory chain can report stale nonces
  for (const w of [owner, minter, alice, bob, newOwner]) w.address = await w.getAddress();
  const t = await (await new ContractFactory(ABI, BYTECODE, owner).deploy(owner.address, minter.address, 1000n * S, 100n * S, 2n * S)).waitForDeployment();
  const as = w => t.connect(w);
  const fails = (pr, re) => assert.rejects(pr, re);   // staticCall: ganache only reports the reason there
  const dep = n => id(`deposit-${n}`);

  assert.equal(await t.decimals(), 8n);
  assert.equal(await t.symbol(), 'wSHBC');

  // minter mints within the daily limit, once per deposit
  await (await as(minter).mint(alice.address, 60n * S, dep(1))).wait();
  assert.equal(await t.balanceOf(alice.address), 60n * S);
  await fails(as(minter).mint.staticCall(alice.address, 1n * S, dep(1)), /already minted/);
  await fails(as(minter).mint.staticCall(alice.address, 41n * S, dep(2)), /today's limit/);
  assert.equal(await t.mintableToday(), 40n * S);
  await (await as(minter).mint(bob.address, 40n * S, dep(2))).wait();
  await fails(as(alice).mint.staticCall(alice.address, 1n * S, dep(3)), /only the minter/);

  // a day later the limit resets
  await p.send('evm_increaseTime', [86_401]); await p.send('evm_mine', []);
  assert.equal(await t.mintableToday(), 100n * S);

  // the owner is not held to the daily limit, but is held to the cap
  await (await as(owner).mint(alice.address, 800n * S, dep(4))).wait();
  await fails(as(owner).mint.staticCall(alice.address, 101n * S, dep(5)), /over the cap/);
  assert.equal(await t.totalSupply(), 900n * S);
  assert.equal(await t.mintableToday(), 100n * S);

  // ERC-20 transfer / approve / transferFrom
  await (await as(alice).transfer(bob.address, 10n * S)).wait();
  await (await as(bob).approve(alice.address, 5n * S)).wait();
  await (await as(alice).transferFrom(bob.address, alice.address, 5n * S)).wait();
  await fails(as(alice).transferFrom.staticCall(bob.address, alice.address, 1n), /allowance too low/);
  await fails(as(alice).transfer.staticCall(await t.getAddress(), 1n), /bad recipient/);

  // unwrap burns and logs the SHBC address
  const before = await t.totalSupply();
  const rc = await (await as(alice).unwrap(3n * S, 'shb1qchc7js6ydvh934038vpwafwlvha3t7xgxmapyn')).wait();
  const ev = rc.logs.map(l => { try { return t.interface.parseLog(l); } catch { return null; } }).find(e => e?.name === 'Unwrap');
  assert.equal(ev.args.id, 1n);
  assert.equal(ev.args.amount, 3n * S);
  assert.equal(ev.args.shbcAddress, 'shb1qchc7js6ydvh934038vpwafwlvha3t7xgxmapyn');
  assert.equal(await t.totalSupply(), before - 3n * S);
  await fails(as(alice).unwrap.staticCall(1n * S, 'shb1qchc7js6ydvh934038vpwafwlvha3t7xgxmapyn'), /smallest unwrap/);
  await fails(as(alice).unwrap.staticCall(3n * S, 'nope'), /not a Shbeeb Coin address/);
  await fails(as(bob).unwrap.staticCall(10_000n * S, 'shb1qchc7js6ydvh934038vpwafwlvha3t7xgxmapyn'), /balance too low/);

  // the minter can pause but not unpause; pause stops mint and unwrap, not transfers
  await (await as(minter).setPaused(true)).wait();
  await fails(as(minter).setPaused.staticCall(false), /only the owner/);
  await fails(as(minter).mint.staticCall(bob.address, 1n * S, dep(6)), /paused/);
  await fails(as(alice).unwrap.staticCall(3n * S, 'shb1qchc7js6ydvh934038vpwafwlvha3t7xgxmapyn'), /paused/);
  await (await as(alice).transfer(bob.address, 1n * S)).wait();
  await (await as(owner).setPaused(false)).wait();

  // only the owner changes the minter and limits; the old minter is then powerless
  await fails(as(minter).setMinter.staticCall(alice.address), /only the owner/);
  await fails(as(minter).setLimits.staticCall(1n, 1n, 1n), /only the owner/);
  await (await as(owner).setMinter(bob.address)).wait();
  await fails(as(minter).mint.staticCall(bob.address, 1n * S, dep(7)), /only the minter/);
  await (await as(bob).mint(bob.address, 1n * S, dep(7))).wait();

  // two-step ownership
  await (await as(owner).offerOwnership(newOwner.address)).wait();
  await fails(as(alice).takeOwnership.staticCall(), /not offered/);
  assert.equal(await t.owner(), owner.address);
  await (await as(newOwner).takeOwnership()).wait();
  assert.equal(await t.owner(), newOwner.address);
  await fails(as(owner).setPaused.staticCall(true), /only the owner/);
  await g.disconnect();
});
