// A lagging public RPC answers eth_getLogs with "nothing" and no error. The bridge must still find every unwrap, once.
import test from 'node:test';
import assert from 'node:assert/strict';
import { Interface } from 'ethers';
import { Bridge } from '../src/bridge.js';
import { newPhrase, accounts, SHBC_NETS } from '../src/keys.js';
import { ABI } from '../src/wshbcContract.js';

const C = '0x2d2b3Abb2B4B4Aa88CfE76b138aA002a29A98B4a', I = new Interface(ABI);
// an Unwrap whose address is any bytes, as the contract allows (ethers itself can't write such a string)
const raw = (ev, id, bytes) => {
  const l = I.encodeEventLog(ev, ev.inputs.map(i => i.name === 'id' ? id : i.type === 'address' ? C : i.type === 'uint256' ? 50_00000000n : '#'.repeat(bytes.length)));
  return { topics: l.topics, data: l.data.replace('23'.repeat(bytes.length), Buffer.from(bytes).toString('hex')) };
};
function setup() {
  let clock = 1_800_000_000_000, head = 101_000, lie = false; const events = [];
  const store = { state: {}, save() {} };
  const b = new Bridge({ seed: newPhrase(), shbc: { backend: {}, net: SHBC_NETS.main }, evm: { provider: null, contract: C }, store,
    opts: { startBlock: 100_000 }, now: () => clock });
  b.provider = { send: async () => '0x' + head.toString(16),
    getLogs: async f => lie ? [] : events.filter(e => e.blockNumber >= f.fromBlock && e.blockNumber <= f.toBlock) };
  b.token = { interface: I, unwraps: async () => BigInt(events.length) };
  const shb = accounts(newPhrase(), 'main').shbc.address;
  return { b, st: store.state, unwrap(block, text) { const ev = I.getEvent('Unwrap'), id = events.length + 1;
      const vals = ev.inputs.map(i => i.name === 'id' ? id : i.type === 'address' ? C : i.type === 'uint256' ? 50_00000000n : shb);
      events.push({ blockNumber: block, transactionHash: '0x' + '11'.repeat(32), ...(text ? raw(ev, id, text) : I.encodeEventLog(ev, vals)) }); },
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

test('an address that is not text holds that unwrap only, not the ones after it', async () => {
  const t = setup();
  t.unwrap(101_010, new Uint8Array(20).fill(0xff)); t.unwrap(101_011); t.go(100);
  await t.b.scanUnwraps();
  assert.equal(t.known(), 2); assert.equal(t.st.unwraps[1].status, 'held-address'); assert.equal(t.st.unwraps[2].status, 'pay');
});
test('RESERVE SHORT stays until the reserve is whole again', async () => {
  const t = setup(); let supply = 10n, paused = false, wasPaused = 0;
  t.b.reserve = async () => ({ hot: 5n, cold: 0n, total: 5n, owed: 0n, supply });
  t.b.token.paused = async () => paused; t.b.token.setPaused = async () => { paused = true; wasPaused++; return { wait: async () => {} }; };
  t.unwrap(101_010); t.go(100); await t.b.scanUnwraps(); await t.b.confirmUnwraps();      // no second server: another alarm first
  await t.b.checkReserve(); assert.match(t.b.alarm, /RESERVE SHORT/);
  Object.values(t.st.unwraps).forEach(u => { u.status = 'paid'; }); await t.b.confirmUnwraps();
  assert.match(t.b.alarm || '', /RESERVE SHORT/, 'the alarm went away'); await t.b.checkReserve(); assert.equal(wasPaused, 1);
  supply = 5n; await t.b.checkReserve(); assert.equal(t.b.alarm, null);
});
