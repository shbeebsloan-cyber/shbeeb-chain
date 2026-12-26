// The wSHBC bridge (WRAPPED.md): turns SHBC deposits into wSHBC on Base, and wSHBC unwraps back into SHBC.
//
// Wrap:   every Base address gets its own SHBC deposit address (derived from the bridge seed and the Base address,
//         so it never changes and survives a lost state file). After `wrapConf` confirmations the bridge mints
//         amount - wrapFee to that Base address. The contract allows one mint per deposit id (hash of txid:vout), so a
//         restart, a resend or a second bridge can never mint the same deposit twice.
// Unwrap: anyone calls unwrap(amount, "shb1…") on the contract (the tokens burn at once). After `evmConf` Base
//         blocks the bridge pays amount - unwrapFee in SHBC from its hot wallet. Payouts are built and signed once,
//         saved, then broadcast; after a restart the same signed transaction is sent again, never rebuilt.
//         Before that, a second, independent Base server must show the same burn, and the contract's own count must cover it
//         (confirmUnwraps): one lying or broken server can't make the bridge pay SHBC for tokens nobody burned.
// Safety: the minter key can mint at most the contract's daily limit; bigger unwraps (over maxAutoUnwrap) and
//         anything odd are held for the owners (the 2-of-3 Safe and the 2-of-3 SHBC cold address). The bridge
//         checks every tick that the SHBC it holds (hot + deposits + cold) covers the wSHBC in circulation plus what
//         it still owes, and pauses the contract (the minter may pause, only the owner can unpause) if it ever doesn't.
import { HDKey } from '@scure/bip32';
import { mnemonicToSeedSync } from '@scure/bip39';
import { keccak_256 } from '@noble/hashes/sha3.js';
import { Contract, Wallet, getAddress, hexlify, id as keccakId, isAddress } from 'ethers';
import { Transaction } from '@scure/btc-signer';
import { UtxoWallet, validAddress, scriptForAddress, hex } from './utxo.js';
import { p2wpkhAddress } from './keys.js';
import { ABI } from './wshbcContract.js';

const SHBC = 100_000_000n;
export const BRIDGE_DEFAULTS = {
  wrapConf: 30,                 // SHBC confirmations before minting (a few miners hold most hash power)
  evmConf: 30,                  // Base blocks (2 s each) before paying an unwrap
  wrapFee: 10n * SHBC,          // kept from each deposit: pays the Base gas of the mint
  unwrapFee: 2n * SHBC,         // kept from each unwrap: pays the SHBC transaction fee
  minWrap: 50n * SHBC,          // smaller deposits are held (returned by hand)
  maxWrap: 20_000n * SHBC,      // bigger deposits are held for the owners to mint by hand
  maxAutoUnwrap: 10_000n * SHBC,// bigger unwraps are held for the owners to pay from the cold address
  hotMax: 20_000n * SHBC,       // hot SHBC above this moves to the cold address (when nothing is waiting)
  coldAddress: '',              // 2-of-3 SHBC address of the owners (createmultisig 2 [...] bech32)
  logChunk: 2000,               // blocks per eth_getLogs call (public RPCs cap the range)
  logOverlap: 300,              // blocks read again every time: a public RPC that lags can answer "no events" by mistake
  startBlock: 0,                // contract deployment block
  newAddrsPerHour: 30,          // per caller (the API passes an IP), deposit addresses handed out
};

export const depositId = (txid, vout) => keccakId(`${txid}:${vout}`);
/** "txid:vout" of every input of a signed transaction. */
export const inputsOf = raw => { const t = Transaction.fromRaw(hex.decode(raw), { allowUnknownOutputs: true });
  return Array.from({ length: t.inputsLength }, (_, i) => { const x = t.getInput(i); return `${hex.encode(x.txid)}:${x.index}`; }); };

/** The SHBC address written in an unwrap. The contract takes any 14 to 90 bytes; ones that aren't text must not stop the
 *  bridge from reading the unwraps after it ('' is no address, so that one is held for the owners). */
export function addressText(e) { try { return String(e.args.shbcAddress).trim(); } catch { return ''; } }

export class Bridge {
  /**
   * seed: BIP39 phrase. shbc: { backend, net }. evm: { provider, second (a provider run by someone else), contract (address) }. store: { state, save() }.
   * The minter key is m/44'/60'/0'/0/0 of the seed; the hot SHBC key m/84'/9733'/0'/0/0; deposit keys
   * m/84'/9733'/1'/a/b with a, b from the hash of the Base address.
   */
  constructor({ seed, shbc, evm, store, opts = {}, log = () => {}, now = () => Date.now() }) {
    this.root = HDKey.fromMasterSeed(mnemonicToSeedSync(seed.trim()));
    Object.assign(this, { shbc, store, log, now, o: { ...BRIDGE_DEFAULTS, ...opts } });
    const s = store.state;
    for (const k of ['addrs', 'deposits', 'unwraps', 'sends']) s[k] = s[k] || {};
    s.evmFrom = s.evmFrom ?? this.o.startBlock;
    this.provider = evm.provider;
    const mk = this.root.derive("m/44'/60'/0'/0/0");
    this.minter = new Wallet(hexlify(mk.privateKey), this.provider);
    this.token = new Contract(evm.contract, ABI, this.minter);
    this.contract = getAddress(evm.contract);
    this.second = evm.second || null;
    this.token2 = this.second ? new Contract(evm.contract, ABI, this.second) : null;
    this.hot = this.key("m/84'/9733'/0'/0/0");
    this.seen = {};             // deposit address -> young deposits from the last scan (shown, not saved)
    this.alarms = {};           // problems the owners should look at, by kind, so clearing one never hides another
    this.rate = new Map();
  }

  key(path) { const k = this.root.derive(path); return { priv: k.privateKey, pub: k.publicKey, address: p2wpkhAddress(k.publicKey, this.shbc.net) }; }
  depositKey(evmAddr) {
    const h = keccak_256(new TextEncoder().encode(getAddress(evmAddr).toLowerCase()));
    const a = ((h[0] << 24) | (h[1] << 16) | (h[2] << 8) | h[3]) >>> 1, b = ((h[4] << 24) | (h[5] << 16) | (h[6] << 8) | h[7]) >>> 1;
    return this.key(`m/84'/9733'/1'/${a}/${b}`);
  }
  /** The most serious open problem (null: none). */
  get alarm() { const a = this.alarms; return a.reserve || a.scan || a.held || a.missing || a.other || null; }
  set alarm(m) { this.alarms.other = m; }
  get minterAddress() { return this.minter.address; }
  save() { this.store.save(); }

  /** The SHBC deposit address for a Base address (saved so the bridge watches it). caller: rate-limit key. */
  depositAddress(evmAddr, caller = '') {
    if (!isAddress(evmAddr)) throw new Error('that is not a Base (0x…) address');
    const evm = getAddress(evmAddr), s = this.store.state;
    if (!s.addrs[evm]) {
      const hour = Math.floor(this.now() / 3_600_000), r = this.rate.get(caller);
      const n = r && r.hour === hour ? r.n : 0;
      if (caller && n >= this.o.newAddrsPerHour) throw new Error('too many new deposit addresses from here; try again in an hour');
      this.rate.set(caller, { hour, n: n + 1 });
      s.addrs[evm] = { shbc: this.depositKey(evm).address, since: Math.floor(this.now() / 1000) };
      this.save();
    }
    return s.addrs[evm].shbc;
  }

  /** Everything the bridge's SHBC keys can spend: hot + every deposit address. Deposits count once they are as deep
   *  as a mint needs, the bridge's own change once it has 1 confirmation, mined coins after 101. */
  wallet() {
    const keys = [this.hot, ...Object.keys(this.store.state.addrs).map(e => this.depositKey(e))];
    const w = new UtxoWallet('shbc', this.shbc.net, this.shbc.backend, this.hot, keys);
    const deep = this.o.wrapConf, hotScript = hex.encode(scriptForAddress(this.hot.address, this.shbc.net));
    w.utxos = async () => {
      const { height, utxos } = await this.scan(keys.map(k => k.address));
      return utxos.flatMap(u => {
        const key = w.byScript.get(u.script), c = u.height > 0 ? height - u.height + 1 : 0;
        if (!key || c < (u.coinbase ? 101 : u.script === hotScript ? 1 : deep)) return [];
        return [{ ...u, key }];
      });
    };
    return w;
  }

  /** Unspent outputs of these addresses and the height they were read at (the same lookup, so the two agree). */
  async scan(addrs) {
    const b = this.shbc.backend;
    if (b.utxosMany) return b.utxosMany(addrs);
    const lists = await Promise.all(addrs.map(async a => (await b.utxos(a)).map(u => ({ ...u, address: u.address || a }))));
    return { height: (await b.tip()).height, utxos: lists.flat() };
  }

  // ---------------------------------------------------------------- one pass over both chains
  // Each step runs even if an earlier one failed (main, 23 Dec 2026: the SHBC lookup kept failing for 15 hours and every
  // pass stopped at the first step, so nothing else ran). Each is safe alone: mints check the reserve themselves, and
  // payouts wait while any earlier send is still open. lastTick only moves on a pass where every step worked.
  async tick() {
    const s = this.store.state, failed = [];
    this.failing = this.failing || {};
    for (const step of ['scanDeposits', 'scanUnwraps', 'confirmUnwraps', 'mintDeposits', 'checkSends', 'payUnwraps', 'checkReserve']) {
      try { await this[step](); this.failing[step] = 0; } catch (e) { failed.push(`${step}: ${e.message}`); this.failing[step] = (this.failing[step] || 0) + 1; }
    }
    const stuck = Object.keys(this.failing).filter(k => this.failing[k] >= 10);     // one failed pass is normal, ten in a row are not
    this.alarms.scan = stuck.length ? `the bridge keeps failing at: ${stuck.join(', ')}` : null;
    if (failed.length) { this.save(); throw new Error(failed.join('; ')); }
    s.lastTick = Math.floor(this.now() / 1000);
    this.save();
  }

  async scanDeposits() {
    const s = this.store.state, addrs = Object.entries(s.addrs);
    if (!addrs.length) return;
    const byAddr = new Map(addrs.map(([evm, a]) => [a.shbc, evm]));
    const { height, utxos: list } = await this.scan([...byAddr.keys()]);
    // spent deposits disappear from the UTXO set; what counts is that we saw them deep enough once (saved below)
    this.seen = {};
    for (const u of list) {
      const evm = byAddr.get(u.address);
      if (!evm) continue;
      const k = `${u.txid}:${u.vout}`, confs = u.height > 0 ? height - u.height + 1 : 0;
      if (s.deposits[k]) continue;
      if (confs < this.o.wrapConf) { (this.seen[evm] = this.seen[evm] || []).push({ txid: u.txid, vout: u.vout, amount: String(u.amount), confs, status: 'confirming' }); continue; }
      const amount = BigInt(u.amount);
      const d = { evm, txid: u.txid, vout: u.vout, amount: String(amount), id: depositId(u.txid, u.vout), at: Math.floor(this.now() / 1000) };
      if (amount < this.o.minWrap) d.status = 'held-small';
      else if (amount > this.o.maxWrap) d.status = 'held-large';
      else { d.status = 'mint'; d.mint = String(amount - this.o.wrapFee); }
      s.deposits[k] = d;
      this.log(`deposit ${k}: ${Number(amount) / 1e8} SHBC for ${evm} (${d.status})`);
    }
  }

  async scanUnwraps() {
    const s = this.store.state;
    const head = Number(await this.provider.send('eth_blockNumber', []));     // not getBlockNumber(): ethers caches it
    const to = head - this.o.evmConf;
    const ev = this.token.interface.getEvent('Unwrap');
    const onChain = Number(await this.token.unwraps());        // read before the logs, so later unwraps can't look missing
    let from = Math.max(this.o.startBlock, s.evmFrom - this.o.logOverlap);
    while (from <= to) {
      const end = Math.min(to, from + this.o.logChunk - 1);
      const logs = await this.provider.getLogs({ address: this.contract, topics: [ev.topicHash], fromBlock: from, toBlock: end });
      for (const l of logs) {
        const e = this.token.interface.parseLog(l);
        const uid = String(e.args.id);
        const amount = BigInt(e.args.amount), addr = addressText(e), old = s.unwraps[uid];
        // One the second server hasn't confirmed makes room for a different burn with its number: the first may have been made
        // up (or undone by a deep reorg). The new one is only paid if the second server shows it too.
        if (old && !(!old.verified && (old.status === 'pay' || old.status.startsWith('held-')) && (old.evmTx !== l.transactionHash || old.amount !== String(amount) || old.addr !== addr || old.from !== e.args.from))) continue;
        const u = { id: uid, from: e.args.from, amount: String(amount), addr, evmTx: l.transactionHash, block: l.blockNumber, at: Math.floor(this.now() / 1000) };
        if (!validAddress(addr, this.shbc.net)) u.status = 'held-address';
        else if (amount > this.o.maxAutoUnwrap) u.status = 'held-large';
        else if (amount <= this.o.unwrapFee) u.status = 'held-small';
        else { u.status = 'pay'; u.payout = String(amount - this.o.unwrapFee); }
        if (old) { u.reread = old.reread; u.rereadAt = old.rereadAt; this.log(`unwrap #${uid}: the first Base server now shows another burn; checking that one`); }
        s.unwraps[uid] = u;
        this.log(`unwrap #${uid}: ${Number(amount) / 1e8} wSHBC from ${u.from} to ${addr} (${u.status})`);
      }
      from = end + 1;
      s.evmFrom = Math.max(s.evmFrom, from);
      this.save();
    }
    // The contract counts its unwraps. If we know fewer for 10 minutes (new ones wait evmConf blocks), an RPC gave us an
    // incomplete answer: read the last day again, and tell the owners until it is found. Known ones are never paid twice.
    const missing = onChain - Object.keys(s.unwraps).length, now = Math.floor(this.now() / 1000);
    if (missing <= 0) { s.missingSince = null; s.missingTries = 0; this.alarms.missing = null; return; }
    s.missingSince = s.missingSince || now;
    if (now - s.missingSince < 600) return;
    s.evmFrom = Math.max(this.o.startBlock, s.evmFrom - 43_200 * (s.missingTries = (s.missingTries || 0) + 1));
    s.missingSince = now;
    this.alarms.missing = `${missing} unwrap(s) on Base are not in the bridge's list; reading older blocks again`;
    this.log(this.alarms.missing);
    this.save();
  }

  /** Marks unwraps `verified` once the second server shows the same burn, deep enough, and both servers' contract counts
   *  include it. Only verified ones are paid (payUnwraps). One that differs is held for the owners. Those held for another
   *  reason (too large, a bad address) are checked too: the owners pay them by hand, and must not go by one server's word. */
  async confirmUnwraps() {
    const s = this.store.state, now = Math.floor(this.now() / 1000);
    const todo = Object.values(s.unwraps).filter(u => !u.verified && (u.status === 'pay' || (u.status.startsWith('held-') && u.status !== 'held-mismatch')));
    const clear = () => { this.alarms.held = null; };
    const problem = m => { if (this.alarms.held !== m) this.log(m); this.alarms.held = m; };
    // The alarm stays as long as one is held: its owner has burned the wSHBC and waits.
    const held = () => {
      const n = Object.values(s.unwraps).filter(u => u.status === 'held-mismatch').length;
      return n ? `${n} unwrap(s) held: two Base servers disagree about them; owners: compare on a block explorer` : null;
    };
    if (!todo.length) return held() ? problem(held()) : clear();
    if (!this.second) return problem(`${todo.length} unwrap(s) wait: no second Base server is set (BASE_RPC_2)`);
    const head = Number(await this.second.send('eth_blockNumber', []));
    const count = Math.min(Number(await this.token.unwraps()), Number(await this.token2.unwraps()));
    let late = 0;
    // The real burn with that number may be in blocks already read: read the last day again, a few times, ever further apart.
    const reread = u => {
      if ((u.reread || 0) >= 4) return;
      u.reread = (u.reread || 0) + 1; u.rereadAt = now;
      s.evmFrom = Math.max(this.o.startBlock, Math.min(s.evmFrom, head - 43_200));
    };
    for (const u of todo) {
      const rc = await this.second.getTransactionReceipt(u.evmTx);
      const ready = rc && rc.blockNumber <= head - this.o.evmConf && Number(u.id) <= count;
      if (!ready) {
        if (now - u.at > 900) { late++; if (now - (u.rereadAt || u.at) > 900 * 4 ** (u.reread || 0)) reread(u); }
        continue;
      }
      const same = rc.status === 1 && rc.logs.some(l => {
        if (getAddress(l.address) !== this.contract) return false;
        const e = this.token.interface.parseLog(l);
        return e?.name === 'Unwrap' && String(e.args.id) === u.id && String(e.args.amount) === u.amount
          && getAddress(e.args.from) === getAddress(u.from) && addressText(e) === u.addr;
      });
      if (same) u.verified = now;
      else {
        u.status = 'held-mismatch'; this.log(`unwrap #${u.id}: the two Base servers disagree; held`);
        reread(u);
      }
      this.save();
    }
    if (held()) problem(held());
    else if (late) problem(`${late} unwrap(s) wait: the second Base server doesn't show them yet`);
    else clear();
  }

  async mintDeposits() {
    const s = this.store.state;
    for (const d of Object.values(s.deposits)) {
      if (d.status !== 'mint' && d.status !== 'minting') continue;
      if (await this.token.minted(d.id)) {            // minted (by us, by an earlier run, or by the owners by hand)
        d.status = 'minted';
        this.save();
        continue;
      }
      if (d.status === 'minting' && d.mintTx) {
        const known = await this.provider.getTransaction(d.mintTx);
        if (known && !known.blockNumber) continue;     // still waiting for a block
        const rc = known ? await this.provider.getTransactionReceipt(d.mintTx) : null;
        if (rc && rc.status === 0) { d.status = 'held-mint-failed'; this.alarm = `mint for ${d.txid}:${d.vout} failed on chain`; this.save(); continue; }
        // dropped: try again (the contract refuses a second mint of the same deposit anyway)
      }
      if (await this.token.paused()) { this.alarm = 'contract is paused; mints wait'; return; }
      const amount = BigInt(d.mint);
      if ((await this.token.mintableToday()) < amount) { d.wait = "today's mint limit or the cap is reached; the owners can mint by hand or raise it"; continue; }
      const { total, owed, supply } = await this.reserve();
      if (supply + owed + amount > total) { d.wait = 'reserve check failed'; this.alarm = `mint of ${d.txid}:${d.vout} would exceed the SHBC reserve`; continue; }
      const tx = await this.token.mint(d.evm, amount, d.id);
      Object.assign(d, { status: 'minting', mintTx: tx.hash, wait: undefined });
      this.save();
      this.log(`mint ${Number(amount) / 1e8} wSHBC to ${d.evm}: ${tx.hash}`);
      await tx.wait(1);
    }
  }

  async checkSends() {
    const s = this.store.state, b = this.shbc.backend;
    const open = Object.entries(s.sends).filter(([, t]) => !t.done);
    if (!open.length) return;
    const unspent = new Set((await this.scan(this.wallet().keys.map(k => k.address))).utxos.map(u => `${u.txid}:${u.vout}`));
    for (const [txid, t] of open) {
      const seen = await b.tx(txid).catch(() => null);
      // confirmed: the node says so, or (without a transaction index it can't look up mined transactions) it is not in
      // the mempool and its inputs have left the UTXO set. Only this bridge holds those keys and it never signs a
      // second transaction for coins a pending one spends, so nothing else can have spent them.
      const gone = !seen && (t.inputs || inputsOf(t.raw)).every(i => !unspent.has(i));
      if ((seen && seen.confirmations > 0) || gone) {
        t.done = true;
        for (const uid of t.ids) if (s.unwraps[uid]) s.unwraps[uid].status = 'paid';
        this.save();
        continue;
      }
      if (seen) continue;                               // in the mempool
      try { await b.broadcast(t.raw); }                 // never rebuilt: the same signed transaction
      catch (e) {
        if (/already|txn-mempool-conflict/i.test(e.message)) continue;
        t.tries = (t.tries || 0) + 1;
        if (t.tries > 20) this.alarm = `SHBC send ${txid} keeps failing: ${e.message}`;
      }
      this.save();
    }
  }

  async payUnwraps() {
    const s = this.store.state;
    if (Object.values(s.sends).some(t => !t.done)) return;      // one SHBC send at a time: none can spend another's coins
    const ready = Object.values(s.unwraps).filter(u => u.status === 'pay' && u.verified).sort((a, b) => Number(a.id) - Number(b.id));
    const w = this.wallet();
    const spendable = (await w.utxos()).reduce((a, u) => a + BigInt(u.amount), 0n);
    if (!ready.length) {        // unwraps that still wait for the second server's word need their coins here
      if (Object.values(s.unwraps).some(u => u.status === 'pay')) return;
      return this.moveToCold(w, spendable);
    }
    const batch = [];
    let sum = 0n;
    for (const u of ready) {
      if (sum + BigInt(u.payout) + 2n * SHBC > spendable) break;     // FIFO; leave room for the fee
      batch.push(u); sum += BigInt(u.payout);
    }
    if (!batch.length) { this.alarm = `hot wallet (${Number(spendable) / 1e8} SHBC) can't cover unwrap #${ready[0].id}; owners: top up ${this.hot.address} from the cold address`; return; }
    const t = await w.build(batch.map(u => ({ address: u.addr, amount: BigInt(u.payout) })));
    s.sends[t.txid] = { raw: t.hex, inputs: inputsOf(t.hex), ids: batch.map(u => u.id), fee: String(t.fee), at: Math.floor(this.now() / 1000) };
    for (const u of batch) Object.assign(u, { status: 'sending', txid: t.txid });
    this.save();                                       // saved before it is broadcast
    this.log(`paying ${batch.length} unwrap(s), ${Number(sum) / 1e8} SHBC: ${t.txid}`);
    try { await this.shbc.backend.broadcast(t.hex); } catch (e) { this.log(`broadcast ${t.txid}: ${e.message} (will resend)`); }
  }

  async moveToCold(w, spendable) {
    const o = this.o;
    if (!o.coldAddress || spendable <= o.hotMax + 100n * SHBC) return;
    if (Object.values(this.store.state.deposits).some(d => d.status === 'mint' || d.status === 'minting')) return;
    const t = await w.build([{ address: o.coldAddress, amount: spendable - o.hotMax }]);
    this.store.state.sends[t.txid] = { raw: t.hex, inputs: inputsOf(t.hex), ids: [], cold: true, fee: String(t.fee), at: Math.floor(this.now() / 1000) };
    this.save();
    this.log(`moving ${Number(spendable - o.hotMax) / 1e8} SHBC to the cold address: ${t.txid}`);
    try { await this.shbc.backend.broadcast(t.hex); } catch (e) { this.log(`broadcast ${t.txid}: ${e.message} (will resend)`); }
  }

  /** SHBC the bridge holds (any depth), wSHBC in circulation, and SHBC still owed for unwraps. */
  async reserve() {
    const s = this.store.state;
    const { utxos: list } = await this.scan([this.hot.address, ...Object.values(s.addrs).map(a => a.shbc)]);
    const hot = list.reduce((a, u) => a + BigInt(u.amount), 0n);
    const cold = this.o.coldAddress ? (await this.scan([this.o.coldAddress])).utxos.reduce((a, u) => a + BigInt(u.amount), 0n) : 0n;
    // owed: burned on Base but not paid. The lookup above already leaves out coins a broadcast payout spends (mempool
    // included), so a payout in flight is owed only while its coins are still here (signed, not yet broadcast).
    const here = new Set(list.map(u => `${u.txid}:${u.vout}`));
    const inFlight = u => { const t = s.sends[u.txid]; return t && !(t.inputs || inputsOf(t.raw)).every(i => here.has(i)); };
    const owed = Object.values(s.unwraps).reduce((a, u) => {
      if (u.status === 'paid' || u.status === 'refunded' || (u.status === 'sending' && inFlight(u))) return a;
      return a + BigInt(u.status === 'pay' || u.status === 'sending' ? u.payout : u.amount);
    }, 0n);
    const supply = await this.token.totalSupply();
    return { hot, cold, total: hot + cold, owed, supply };
  }

  async checkReserve() {
    const r = await this.reserve();
    this.last = r;
    if (r.supply + r.owed <= r.total) { this.alarms.reserve = null; return; }
    this.alarms.reserve = `RESERVE SHORT: ${Number(r.supply + r.owed) / 1e8} wSHBC out + owed vs ${Number(r.total) / 1e8} SHBC held; contract paused`;
    if (!(await this.token.paused())) {
      this.log(this.alarms.reserve);
      await (await this.token.setPaused(true)).wait(1);
    }
  }

  // ---------------------------------------------------------------- what the API shows
  async info() {
    const [supply, paused, today, cap, minUnwrap, chainId] = await Promise.all([this.token.totalSupply(), this.token.paused(),
      this.token.mintableToday(), this.token.cap(), this.token.minUnwrap(), this.provider.getNetwork().then(n => n.chainId)]);
    const r = this.last || await this.reserve();
    const o = this.o, n = x => String(x);
    return { contract: this.contract, chainId: Number(chainId), symbol: 'wSHBC', decimals: 8, supply: n(supply), paused, mintableToday: n(today), cap: n(cap),
      reserve: { hot: n(r.hot), cold: n(r.cold), total: n(r.total), owed: n(r.owed) }, hotAddress: this.hot.address, coldAddress: o.coldAddress || null,
      minter: this.minterAddress, wrapConf: o.wrapConf, evmConf: o.evmConf, wrapFee: n(o.wrapFee), unwrapFee: n(o.unwrapFee), minWrap: n(o.minWrap),
      maxWrap: n(o.maxWrap), minUnwrap: n(minUnwrap), maxAutoUnwrap: n(o.maxAutoUnwrap), lastTick: this.store.state.lastTick || null, alarm: this.alarm };
  }

  /** Deposits and unwraps of one Base address, newest first. */
  history(evmAddr) {
    const evm = getAddress(evmAddr), s = this.store.state;
    const pub = x => { const { raw, ...rest } = x; return rest; };
    return {
      evm, deposit: s.addrs[evm]?.shbc || null,
      deposits: [...(this.seen[evm] || []), ...Object.values(s.deposits).filter(d => d.evm === evm).map(pub)].sort((a, b) => (b.at || 9e9) - (a.at || 9e9)),
      unwraps: Object.values(s.unwraps).filter(u => u.from === evm).map(pub).sort((a, b) => Number(b.id) - Number(a.id)),
    };
  }

  /** Recent mints and unwraps for the public proof list. */
  activity(limit = 50) {
    const s = this.store.state;
    const d = Object.values(s.deposits).map(x => ({ kind: 'wrap', at: x.at, amount: x.amount, status: x.status, shbcTx: x.txid, evmTx: x.mintTx || null, evm: x.evm }));
    const u = Object.values(s.unwraps).map(x => ({ kind: 'unwrap', at: x.at, amount: x.amount, status: x.status, shbcTx: x.txid || null, evmTx: x.evmTx, evm: x.from }));
    return [...d, ...u].sort((a, b) => b.at - a.at).slice(0, limit);
  }
}
