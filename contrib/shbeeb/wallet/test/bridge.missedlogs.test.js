// A lagging public RPC answers eth_getLogs with "nothing" and no error. The bridge must still find every unwrap, once.
import test from 'node:test';
import assert from 'node:assert/strict';
import { Interface } from 'ethers';
import { Bridge } from '../src/bridge.js';
import { newPhrase, accounts, SHBC_NETS } from '../src/keys.js';
import { ABI } from '../src/wshbcContract.js';

const C = '0x2d2b3Abb2B4B4Aa88CfE76b138aA002a29A98B4a', I = new Interface(ABI);
function setup() {
  let clock = 1_800_000_000_000, head = 101_000, lie = false; const events = [];
  const store = { state: {}, save() {} };
  const b = new Bridge({ seed: newPhrase(), shbc: { backend: {}, net: SHBC_NETS.main }, evm: { provider: null, contract: C }, store,
    opts: { startBlock: 100_000 }, now: () => clock });
  b.provider = { send: async () => '0x' + head.toString(16),
    getLogs: async f => lie ? [] : events.filter(e => e.blockNumber >= f.fromBlock && e.blockNumber <= f.toBlock) };
  b.token = { interface: I, unwraps: async () => BigInt(events.length) };
  const shb = accounts(newPhrase(), 'main').shbc.address;
  return { b, st: store.state, unwrap(block) { const ev = I.getEvent('Unwrap'), id = events.length + 1;
      const vals = ev.inputs.map(i => i.name === 'id' ? id : i.type === 'address' ? C : i.type === 'uint256' ? 50_00000000n : shb);
      events.push({ blockNumber: block, transactionHash: '0x' + '11'.repeat(32), ...I.encodeEventLog(ev, vals) }); },
    go(blocks) { head += blocks; clock += blocks * 2000; }, lie(v) { lie = v; }, known: () => Object.keys(store.state.unwraps).length };
}
test('a short wrong answer is corrected by reading recent blocks again', async () => {
  const t = setup();
  await t.b.scanUnwraps(); t.unwrap(101_010); t.go(100);
  t.lie(true); await t.b.scanUnwraps(); assert.equal(t.known(), 0); assert.ok(t.st.evmFrom > 101_010, 'moved past it');
  t.lie(false); t.go(15); await t.b.scanUnwraps();
  assert.equal(t.known(), 1); assert.equal(t.b.alarm, null);
  await t.b.scanUnwraps(); assert.equal(t.known(), 1);
});
test('a long wrong answer is noticed from the contract count, reported and repaired', async () => {
  const t = setup();
  await t.b.scanUnwraps(); t.unwrap(101_010); t.lie(true);
  for (let i = 0; i < 80; i++) { t.go(15); await t.b.scanUnwraps(); }        // 40 minutes
  assert.match(t.b.alarm, /not in the bridge/); assert.equal(t.known(), 0);
  t.lie(false);
  for (let i = 0; i < 25; i++) { t.go(15); await t.b.scanUnwraps(); }
  assert.equal(t.known(), 1); assert.equal(t.b.alarm, null); assert.equal(t.st.unwraps[1].status, 'pay');
});
test('a normal unwrap waiting for confirmations raises no alarm', async () => {
  const t = setup();
  t.unwrap(101_000); await t.b.scanUnwraps(); assert.equal(t.known(), 0); assert.equal(t.b.alarm, null);
  t.go(40); await t.b.scanUnwraps(); assert.equal(t.known(), 1);
});
