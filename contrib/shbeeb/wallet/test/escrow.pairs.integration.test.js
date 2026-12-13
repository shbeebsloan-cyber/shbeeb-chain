// Any-pair escrow trades, API keys and the bid/ask book, on two private regtest chains standing in for LTC and BTC.
//   node --test test/escrow.pairs.integration.test.js        (needs build/bin/shbeebd from the repo root build)
import test from 'node:test';
import assert from 'node:assert/strict';
import { accounts, newPhrase, SHBC_NETS, p2wpkhAddress } from '../src/keys.js';
import { Escrow, memStore, FUND_INDEX } from '../src/escrow.js';
import { startChain, sleep } from './chains.js';

const NET = SHBC_NETS.regtest;
const COIN = 100_000_000;

test('escrow: LTC for BTC with API keys, bid/ask book, cancel by key, 0.5% trading fee', { timeout: 900_000 }, async () => {
  const L = await startChain('pair-ltc', 29981, 29982, 29983);
  const B = await startChain('pair-btc', 29991, 29992, 29993);
  const clock = { t: Math.floor(Date.now() / 1000) };
  const logs = [];
  const store = memStore();
  const who = () => { const a = accounts(newPhrase(), 'regtest'); return { ltc: p2wpkhAddress(a.ltc.pub, NET), btc: p2wpkhAddress(a.btc.pub, NET) }; };
  const house = who();
  const esc = new Escrow({ seed: newPhrase(), backends: { ltc: L.backend, btc: B.backend }, nets: { ltc: NET, btc: NET },
    store, now: () => clock.t, log: m => logs.push(m), opts: { limits: { ltc: 50n * BigInt(COIN), btc: 10n * BigInt(COIN) }, feeBps: 50,
      feeTo: { ltc: [{ to: house.ltc, share: 50 }, { to: 'gas', share: 50 }], btc: house.btc } } });
  try {
    const alice = who(), bob = who();
    const bal = async (C, addr) => (await C.backend.utxos(addr)).reduce((s, u) => s + Number(u.amount), 0);
    const settle = async (n = 2) => { for (let i = 0; i < n; i++) { await L.mine(2); await B.mine(1); await sleep(5200); await esc.tick(); } };

    // ---- API keys: each keeps its own payout/refund addresses; bad keys and bad addresses are refused
    const ka = esc.createKey({ label: 'alice bot', addresses: alice });
    const kb = esc.createKey({ label: 'bob bot', addresses: bob });
    assert.match(ka.key, /^shbk_[0-9a-f]{12}_[0-9a-f]{48}$/);
    const A = esc.account(`Bearer ${ka.key}`), Bo = esc.account(`Bearer ${kb.key}`);
    assert.throws(() => esc.account(`Bearer ${ka.key.slice(0, -1)}${ka.key.endsWith('0') ? '1' : '0'}`), /invalid API key/);
    assert.throws(() => esc.createKey({ addresses: { btc: 'nope' } }), /btc address is not valid/);
    assert.equal(esc.account(null), null);

    // ---- Alice sells 2 LTC for 0.1 BTC (an ask on LTC/BTC); she also posts a bid she will cancel by key
    const ask = esc.createOrder({ give: 'ltc', give_amount: 2 * COIN, get: 'btc', get_amount: COIN / 10 }, A);
    assert.equal(ask.market, 'ltc/btc'); assert.equal(ask.type, 'ask'); assert.equal(ask.price, 0.05);
    assert.equal(ask.side, undefined, 'no SHBC fields on a pair without SHBC');
    const bid = esc.createOrder({ give: 'btc', give_amount: COIN / 100, get: 'ltc', get_amount: COIN / 2 }, A);
    assert.equal(bid.type, 'bid'); assert.equal(bid.price, 0.02);
    await L.rpc('sendtoaddress', ask.deposit.address, 2);
    await B.rpc('sendtoaddress', bid.deposit.address, 0.01);
    await settle(1);
    const book = esc.book('ltc/btc');
    assert.deepEqual(book.asks.map(o => o.id), [ask.id]);
    assert.deepEqual(book.bids.map(o => o.id), [bid.id]);
    assert.deepEqual(esc.markets(), [{ market: 'ltc/btc', orders: 2, best_ask: 0.05, best_bid: 0.02 }]);
    assert.throws(() => esc.cancel(bid.id, 'wrong', Bo), /wrong token/, "Bob's key can't cancel Alice's order");
    assert.equal(esc.cancel(bid.id, null, A).status, 'cancelling', 'her own key cancels without the token');
    assert.throws(() => esc.take(ask.id, {}, A), /your own order/);

    // ---- Bob takes the ask with his key (addresses from the key) and pays 0.1 BTC
    const t = esc.take(ask.id, {}, Bo);
    assert.equal(t.deposit.coin, 'btc'); assert.equal(t.deposit.amount, String(COIN / 10));
    await B.rpc('sendtoaddress', t.deposit.address, 0.1);
    await settle(3);
    assert.equal(esc.s.orders[ask.id].status, 'done');
    assert.equal(esc.s.orders[bid.id].status, 'refunded');
    const gotLtc = await bal(L, bob.ltc), gotBtc = await bal(B, alice.btc);
    // 0.5% of each side's payout goes to the fee addresses; refunds carry no fee
    assert.ok(gotLtc > 1.989 * COIN && gotLtc < 1.99 * COIN, `bob got ${gotLtc} LTC sats`);
    assert.ok(gotBtc > 0.1094 * COIN && gotBtc < 0.1095 * COIN, `alice got ${gotBtc} BTC sats`);
    // LTC fee split half to the operator, half to the escrow's LTC gas fund; BTC fee all to the operator
    const fund = esc.gasAddress('ltc');
    assert.equal(fund, esc.vaults.ltc.address(FUND_INDEX));
    assert.equal(await bal(L, house.ltc), 0.005 * COIN, 'half of 0.5% of 2 LTC');
    assert.equal(await bal(L, fund), 0.005 * COIN, 'the other half to the gas fund');
    assert.equal(await bal(B, house.btc), 0.0005 * COIN, 'fee: 0.5% of 0.1 BTC');
    assert.deepEqual(esc.fees(), { fee_bps: 50, paid: { ltc: String(0.01 * COIN), btc: String(0.0005 * COIN) }, to_gas: { ltc: String(0.005 * COIN) } });

    // the operator moves the gas fund out (what `escrow.mjs withdraw ltc <to>` does)
    await settle(1);
    const out = who().ltc, v = esc.vaults.ltc, dep = { coin: 'ltc', index: FUND_INDEX, address: fund };
    const w = await v.build(dep, [{ to: out, amount: null }], await v.holdings(dep));
    for (const x of w.txs) await v.broadcast(x);
    await L.mine(1); await sleep(5200);
    const moved = await bal(L, out);
    assert.ok(moved > 0.0049 * COIN && moved < 0.005 * COIN, `withdrew ${moved}`);
    assert.equal(await bal(L, fund), 0);
    assert.equal(esc.publicOrder(esc.s.orders[ask.id]).payouts.filter(x => x.kind === 'fee').length, 0, 'UTXO fee is an output, not its own tx');

    // ---- /me for each key
    const me = esc.mine(A);
    assert.deepEqual(me.orders.map(o => o.id).sort(), [ask.id, bid.id].sort());
    assert.equal(esc.mine(Bo).takes[0].id, t.id);
    assert.equal(esc.mine(Bo).takes[0].status, 'paid');

    // ---- revoked keys stop working; nothing is paid twice
    esc.revoke(A);
    assert.throws(() => esc.account(`Bearer ${ka.key}`), /invalid API key/);
    const n = Object.keys(store.state.payouts).length;
    await settle(2);
    assert.equal(Object.keys(store.state.payouts).length, n);
    assert.ok(Object.values(store.state.payouts).every(p => p.status === 'final'));
    console.log(logs.join('\n'));
  } finally {
    await L.stop(); await B.stop();
  }
});
