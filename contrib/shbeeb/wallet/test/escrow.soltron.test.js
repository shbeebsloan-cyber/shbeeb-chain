// Escrow vaults for Solana and TRON against small in-memory chains that check every signature and enforce the
// rules that matter for payouts: Solana's rent minimum and 5,000-lamport fee; TRON's 1.1 TRX account activation,
// TRC-20 energy burned from the sender's TRX (fails without it), and solidified (final) state lagging the head.
import test from 'node:test';
import assert from 'node:assert/strict';
import { ed25519 } from '@noble/curves/ed25519.js';
import { secp256k1 } from '@noble/curves/secp256k1.js';
import { sha256 } from '@noble/hashes/sha2.js';
import { base58, base64, hex } from '@scure/base';
import { newPhrase, tronAddress } from '../src/keys.js';
import { Escrow, memStore } from '../src/escrow.js';
import { solVault, tronVault } from '../src/escrowVaults.js';

const json = result => ({ ok: true, json: async () => result });

function fakeSolana() {
  const bal = new Map(), fin = new Map(), sigs = new Map();
  let height = 100;
  const RENT = 890_880n;
  const get = (m, a) => m.get(a) ?? 0n;
  const rpc = {
    getBalance: ([a, { commitment }]) => ({ value: Number(get(commitment === 'finalized' ? fin : bal, a)) }),
    getLatestBlockhash: () => ({ value: { blockhash: base58.encode(sha256(new TextEncoder().encode(String(height)))), lastValidBlockHeight: height + 150 } }),
    getBlockHeight: () => height,
    sendTransaction: ([b64]) => {
      const raw = base64.decode(b64), sig = raw.slice(1, 65), msg = raw.slice(65);
      const from = msg.slice(4, 36), to = msg.slice(36, 68);
      if (!ed25519.verify(sig, msg, from)) throw new Error('signature verification failed');
      const id = base58.encode(sig);
      if (sigs.has(id)) throw new Error('This transaction has already been processed');
      const lamports = new DataView(msg.buffer, msg.byteOffset + msg.length - 8, 8).getBigUint64(0, true);
      const f = base58.encode(from), t = base58.encode(to);
      const left = get(bal, f) - lamports - 5000n;
      if (left < 0n) throw new Error('insufficient funds');
      if (left > 0n && left < RENT) throw new Error('Transaction results in an account with insufficient funds for rent');
      if (get(bal, t) + lamports < RENT) throw new Error('recipient would be under the rent minimum');
      bal.set(f, left); bal.set(t, get(bal, t) + lamports);
      sigs.set(id, 'confirmed');
      return id;
    },
    getSignatureStatuses: ([[id]]) => ({ value: [sigs.has(id) ? { err: null, confirmationStatus: sigs.get(id) } : null] }),
  };
  return {
    fetch: async (_u, init) => { const { method, params } = JSON.parse(init.body);
      try { return json({ result: rpc[method](params) }); } catch (e) { return json({ error: { message: e.message } }); } },
    airdrop(a, n) { bal.set(a, get(bal, a) + BigInt(n)); },
    finalize() { height += 1; for (const [k, v] of bal) fin.set(k, v); for (const k of sigs.keys()) sigs.set(k, 'finalized'); },
    balance: a => get(bal, a),
  };
}

function fakeTron(USDT) {
  const trx = new Map(), usdt = new Map(), active = new Set(), txs = new Map();
  let solid = { trx: new Map(), usdt: new Map(), txs: new Set() };
  const g = (m, a) => m.get(a) ?? 0n;
  // what one USDT transfer burns: energy at 100 sun (more to an address that holds no USDT yet) plus bandwidth
  const burnFor = to => (g(usdt, to) > 0n ? 65_000n : 131_000n) * 100n + 345_000n;
  const build = (raw) => { const h = hex.encode(new TextEncoder().encode(JSON.stringify(raw))); return { txID: hex.encode(sha256(hex.decode(h))), raw_data: raw, raw_data_hex: h }; };
  const apply = (tx) => {
    const sig = hex.decode(tx.signature[0]), id = hex.decode(tx.txID);
    const rec = new Uint8Array(65); rec[0] = sig[64] - 27; rec.set(sig.slice(0, 64), 1);
    const signer = tronAddress(secp256k1.recoverPublicKey(rec, id, { prehash: false }).length === 33
      ? secp256k1.Point.fromBytes(secp256k1.recoverPublicKey(rec, id, { prehash: false })).toBytes(false) : secp256k1.recoverPublicKey(rec, id, { prehash: false }));
    const r = tx.raw_data;
    if (signer !== r.owner) return { result: false, message: 'bad signature' };
    if (txs.has(tx.txID)) return { result: false, code: 'DUP_TRANSACTION_ERROR' };
    let ok = true;
    if (r.type === 'trx') {
      const cost = BigInt(r.amount) + (active.has(r.to) ? 0n : 1_100_000n);
      if (g(trx, r.owner) < cost) return { result: false, message: 'balance is not sufficient' };
      trx.set(r.owner, g(trx, r.owner) - cost); trx.set(r.to, g(trx, r.to) + BigInt(r.amount)); active.add(r.to);
    } else {
      const burn = burnFor(r.to);
      if (g(trx, r.owner) < burn) { ok = false; trx.set(r.owner, 0n); }   // out of energy: burns what it has, fails
      else {
        trx.set(r.owner, g(trx, r.owner) - burn);
        if (g(usdt, r.owner) < BigInt(r.amount)) ok = false;
        else { usdt.set(r.owner, g(usdt, r.owner) - BigInt(r.amount)); usdt.set(r.to, g(usdt, r.to) + BigInt(r.amount)); }
      }
    }
    txs.set(tx.txID, ok);
    return { result: true };
  };
  const api = {
    '/wallet/getaccount': b => (active.has(b.address) ? { address: b.address, balance: Number(g(trx, b.address)) } : {}),
    '/walletsolidity/getaccount': b => ({ balance: Number(g(solid.trx, b.address)) }),
    '/wallet/createtransaction': b => build({ type: 'trx', owner: b.owner_address, to: b.to_address, amount: b.amount, expiration: Date.now() + 60_000 }),
    '/wallet/triggersmartcontract': b => {
      assert.equal(b.contract_address, USDT); assert.equal(b.function_selector, 'transfer(address,uint256)');
      const to20 = b.parameter.slice(24, 64), amount = BigInt('0x' + b.parameter.slice(64));
      return { result: { result: true }, transaction: build({ type: 'trc20', owner: b.owner_address, to: tronFrom20(to20), amount: String(amount), expiration: Date.now() + 60_000 }) };
    },
    '/wallet/triggerconstantcontract': b => ({ constant_result: [g(usdt, b.owner_address).toString(16).padStart(64, '0')] }),
    '/walletsolidity/triggerconstantcontract': b => ({ constant_result: [g(solid.usdt, b.owner_address).toString(16).padStart(64, '0')] }),
    '/wallet/broadcasttransaction': b => apply(b),
    '/wallet/getchainparameters': () => ({ chainParameter: [{ key: 'getEnergyFee', value: 100 }, { key: 'getTransactionFee', value: 1000 }] }),
    '/wallet/gettransactionbyid': b => (txs.has(b.value) ? { txID: b.value } : {}),
    '/walletsolidity/gettransactioninfobyid': b => (solid.txs.has(b.value) ? { blockNumber: 1, receipt: { result: txs.get(b.value) ? 'SUCCESS' : 'OUT_OF_ENERGY' } } : {}),
  };
  let tronFrom20;
  return {
    setFrom20(f) { tronFrom20 = f; },
    fetch: async (url, init) => json(api[new URL(url).pathname](JSON.parse(init.body))),
    fund(a, sun) { trx.set(a, g(trx, a) + BigInt(sun)); active.add(a); },
    mintUsdt(a, n) { usdt.set(a, g(usdt, a) + BigInt(n)); },
    solidify() { solid = { trx: new Map(trx), usdt: new Map(usdt), txs: new Set(txs.keys()) }; },
    trx: a => g(trx, a), usdt: a => g(usdt, a),
  };
}

test('escrow: SOL <-> USDT (TRON) trade, TRX refund, rent and energy rules', { timeout: 120_000 }, async () => {
  const { tronFromHex20 } = await import('../src/keys.js');
  const USDT = 'TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t';
  const sol = fakeSolana(), tron = fakeTron(USDT);
  tron.setFrom20(h => tronFromHex20(hex.decode(h)));
  const logs = [];
  const esc = new Escrow({ seed: newPhrase(), store: memStore(), log: m => logs.push(m), vaults: e => ({
    sol: solVault({ seed: e.seedBytes, rpc: 'http://sol', fetch: sol.fetch }),
    tron: tronVault('tron', { root: e.root, api: 'http://tron', fetch: tron.fetch }),
    usdttrx: tronVault('usdttrx', { root: e.root, api: 'http://tron', fetch: tron.fetch }),
  }) });
  const tick = async (n = 1) => { for (let i = 0; i < n; i++) { sol.finalize(); tron.solidify(); await esc.tick(); } };
  const solAddr = () => base58.encode(ed25519.getPublicKey(ed25519.utils.randomSecretKey()));
  const trxAddr = () => tronAddress(secp256k1.getPublicKey(secp256k1.utils.randomSecretKey(), false));
  tron.fund(esc.vaults.usdttrx.station, 200_000_000n);         // operator's gas station: 200 TRX

  // ---- Alice sells 1 SOL for 150 USDT (TRON); overpays 0.5 SOL; Bob pays the USDT
  const alice = { sol: solAddr(), usdttrx: trxAddr() }, bob = { sol: solAddr(), usdttrx: trxAddr() };
  const o = esc.createOrder({ give: 'sol', give_amount: '1000000000', get: 'usdttrx', get_amount: '150000000', payout: alice.usdttrx, refund: alice.sol });
  assert.equal(o.market, 'sol/usdttrx'); assert.equal(o.type, 'ask'); assert.equal(o.price, 150);
  sol.airdrop(o.deposit.address, 1_500_000_000n);
  await tick();
  assert.equal(esc.s.orders[o.id].status, 'open');
  const t = esc.take(o.id, { payout: bob.sol, refund: bob.usdttrx });
  tron.mintUsdt(t.deposit.address, 150_000_000n);
  await tick(5);
  assert.equal(esc.s.orders[o.id].status, 'done', logs.join('\n'));
  assert.equal(sol.balance(bob.sol), 1_000_000_000n - 5000n, 'bob gets 1 SOL less the fee');
  assert.equal(sol.balance(alice.sol), 500_000_000n - 5000n, 'alice gets her extra 0.5 SOL back');
  assert.equal(tron.usdt(alice.usdttrx), 147_000_000n, 'alice gets 150 USDT less the 3 USDT payout fee');

  // ---- a tiny SOL remainder under the rent minimum goes with the main payout instead of failing
  const o2 = esc.createOrder({ give: 'sol', give_amount: '100000000', get: 'usdttrx', get_amount: '15000000', payout: alice.usdttrx, refund: alice.sol });
  sol.airdrop(o2.deposit.address, 100_000_000n + 500_000n);    // 0.0005 SOL over: under the rent minimum
  await tick();
  esc.cancel(o2.id, o2.token);
  const before = sol.balance(alice.sol);
  await tick(2);
  assert.equal(sol.balance(alice.sol) - before, 100_500_000n - 5000n);
  assert.equal(sol.balance(esc.s.orders[o2.id].deposit.address), 0n);

  // ---- TRX: Carol sells 100 TRX for SOL, cancels; refund to a never-used address pays its activation
  const carol = trxAddr();
  const c = esc.createOrder({ give: 'tron', give_amount: '100000000', get: 'sol', get_amount: '100000000', payout: solAddr(), refund: carol });
  tron.fund(c.deposit.address, 100_000_000n);
  await tick();
  esc.cancel(c.id, c.token);
  await tick(2);
  assert.equal(tron.trx(carol), 100_000_000n - 300_000n - 1_100_000n, 'refund less the 0.3 TRX fee reserve and 1.1 TRX activation');
  assert.equal(esc.s.orders[c.id].status, 'refunded');

  // ---- 0.5% trading fee. Dave sells 2 SOL for 300 USDT; Erin takes it
  const house = { sol: solAddr(), usdttrx: trxAddr() };
  Object.assign(esc.o, { feeBps: 50, feeTo: { sol: 'gas', usdttrx: house.usdttrx, tron: 'gas' } });
  house.sol = esc.gasAddress('sol');                            // SOL fees to the escrow's SOL gas fund
  const station = esc.vaults.usdttrx.station, stationBefore = tron.trx(station);
  assert.equal(esc.gasAddress('tron'), station, 'TRX fees go straight into the TRON gas station');
  const dave = { sol: solAddr(), usdttrx: trxAddr() }, erin = { sol: solAddr(), usdttrx: trxAddr() };
  const d = esc.createOrder({ give: 'sol', give_amount: '2000000000', get: 'usdttrx', get_amount: '300000000', payout: dave.usdttrx, refund: dave.sol });
  sol.airdrop(d.deposit.address, 2_000_000_000n);
  await tick();
  const te = esc.take(d.id, { payout: erin.sol, refund: erin.usdttrx });
  tron.mintUsdt(te.deposit.address, 300_000_000n);
  await tick(5);
  assert.equal(esc.s.orders[d.id].status, 'done', logs.join('\n'));
  assert.equal(tron.usdt(dave.usdttrx), 295_500_000n, 'dave: 300 USDT less 1.5 (0.5%) less the 3 USDT gas fee');
  assert.equal(tron.usdt(house.usdttrx), 4_500_000n, 'house: 1.5 + 3 USDT');
  assert.ok(tron.trx(te.deposit.address) < 2_000_000n, `TRX left behind at the deposit: ${tron.trx(te.deposit.address)} sun`);
  assert.equal(sol.balance(erin.sol), 2_000_000_000n - 10_000_000n - 5000n, 'erin: 2 SOL less 0.01 fee less the network fee');
  assert.equal(sol.balance(house.sol), 10_000_000n - 5000n);
  // TRX: Frank sells 1,000 TRX for 1 SOL, Gina takes it; the fee goes to a never-used TRON address (pays activation)
  const frank = { sol: solAddr(), tron: trxAddr() }, gina = { sol: solAddr(), tron: trxAddr() };
  const f = esc.createOrder({ give: 'tron', give_amount: '1000000000', get: 'sol', get_amount: '1000000000', payout: frank.sol, refund: frank.tron });
  tron.fund(f.deposit.address, 1_000_000_000n);
  await tick();
  const tg = esc.take(f.id, { payout: gina.tron, refund: gina.sol });
  const stationBefore2 = tron.trx(station);
  sol.airdrop(tg.deposit.address, 1_000_000_000n);
  await tick(4);
  assert.equal(esc.s.orders[f.id].status, 'done', logs.join('\n'));
  assert.equal(tron.trx(gina.tron), 1_000_000_000n - 5_000_000n - 300_000n - 1_100_000n, 'gina: 1,000 TRX less 5 (0.5%) less fee and activation');
  assert.equal(tron.trx(station) - stationBefore2, 5_000_000n - 300_000n, 'station: 5 TRX fee less the 0.3 TRX network fee');
  assert.equal(sol.balance(frank.sol), 1_000_000_000n - 5_000_000n - 5000n);
  assert.equal(sol.balance(house.sol), 10_000_000n - 5000n + 5_000_000n - 5000n, 'second SOL fee to an existing account');
  assert.equal(esc.fees().paid.usdttrx, '4500000');

  const n = Object.keys(esc.s.payouts).length;
  await tick(3);
  assert.equal(Object.keys(esc.s.payouts).length, n, 'nothing paid twice');
  assert.ok(Object.values(esc.s.payouts).every(p => p.status === 'final'), JSON.stringify(Object.values(esc.s.payouts).map(p => [p.coin, p.kind, p.status])));
  console.log(logs.join('\n'));
});
