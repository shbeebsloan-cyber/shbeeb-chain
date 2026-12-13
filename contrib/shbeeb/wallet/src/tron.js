// TRON: balances, sends, and swaps through the same ShbeebSwap contract (contracts/ShbeebSwap.sol) deployed on TRON.
// Talks to a TronGrid-style HTTP API (https://api.trongrid.io, or https://nile.trongrid.io for the test network).
// Amounts are in sun (1 TRX = 1,000,000 sun), which is also what the contract sees as msg.value.
import { secp256k1 } from '@noble/curves/secp256k1.js';
import { sha256 } from '@noble/hashes/sha2.js';
import { hex } from '@scure/base';
import { Interface } from 'ethers';
import { ABI } from './swapContract.js';
import { tronToHex20, tronFromHex20 } from './keys.js';

const SUN = 1_000_000n;
const iface = new Interface(ABI);
const FEE_LIMIT = 100_000_000;            // 100 TRX cap on energy burned by one contract call

export class TronApi {
  constructor(base = 'https://api.trongrid.io', { apiKey, fetch: f } = {}) {
    this.base = base.replace(/\/+$/, '');
    this.apiKey = apiKey || null;
    this.fetch = f || ((...a) => globalThis.fetch(...a));
  }
  async post(path, body) {
    const headers = { 'Content-Type': 'application/json' };
    if (this.apiKey) headers['TRON-PRO-API-KEY'] = this.apiKey;
    const r = await this.fetch(this.base + path, { method: 'POST', headers, body: JSON.stringify(body) });
    if (!r.ok) throw new Error(`TRON node: HTTP ${r.status}`);
    const j = await r.json();
    if (j?.Error) throw new Error(`TRON node: ${j.Error}`);
    return j;
  }
}

/** Decodes a hex message TRON nodes return (errors come back hex-encoded). */
const msgText = m => { try { return /^[0-9a-f]+$/i.test(m) ? new TextDecoder().decode(hex.decode(m)) : m; } catch { return m; } };

export class TronWallet {
  /** api: TronApi or base URL. account: { priv, address }. */
  constructor(api, account, contractAddress) {
    this.name = 'tron';
    this.api = typeof api === 'string' ? new TronApi(api) : api;
    this.account = account;
    this.address = account.address;
    this.contractAddress = contractAddress || null;
  }

  async balance() {
    const a = await this.api.post('/wallet/getaccount', { address: this.address, visible: true });
    return BigInt(a.balance || 0);                                   // sun
  }

  /** Signs a transaction the node built. The txID must be SHA256 of raw_data_hex, which is what gets signed. */
  sign(tx) {
    if (!tx?.raw_data_hex || !tx.txID) throw new Error('TRON node returned no transaction');
    const id = sha256(hex.decode(tx.raw_data_hex));
    if (hex.encode(id) !== tx.txID.toLowerCase()) throw new Error('TRON node returned a transaction whose id does not match');
    const s = secp256k1.sign(id, this.account.priv, { prehash: false, format: 'recovered' });   // recovery byte first
    const sig = new Uint8Array(65);
    sig.set(s.slice(1), 0);
    sig[64] = s[0] + 27;
    return { ...tx, signature: [hex.encode(sig)] };
  }

  async broadcast(tx) {
    const r = await this.api.post('/wallet/broadcasttransaction', this.sign(tx));
    if (!r.result) throw new Error(`TRON node refused the transaction: ${msgText(r.message || r.code || 'unknown error')}`);
    return tx.txID;
  }

  /** Waits until the transaction is in a block; throws if a contract call failed. */
  async wait(txid, { timeout = 180_000, every = 3000 } = {}) {
    const end = Date.now() + timeout;
    while (Date.now() < end) {
      const info = await this.api.post('/wallet/gettransactioninfobyid', { value: txid });
      if (info && info.blockNumber) {
        if (info.receipt?.result && info.receipt.result !== 'SUCCESS') throw new Error(`TRON contract call failed: ${info.receipt.result} ${msgText(info.resMessage || '')}`.trim());
        return info;
      }
      await new Promise(r => setTimeout(r, every));
    }
    throw new Error('The TRON transaction was not confirmed in time');
  }

  async send(to, sun) {
    tronToHex20(to);                                                 // throws on a bad address
    const tx = await this.api.post('/wallet/createtransaction', { owner_address: this.address, to_address: to, amount: Number(sun), visible: true });
    return this.broadcast(tx);
  }

  _args(fn, args) {
    const f = iface.getFunction(fn);
    const data = iface.encodeFunctionData(f, args);
    return { function_selector: f.format('sighash'), parameter: data.slice(10) };
  }
  async call(fn, args) {                                             // read-only
    const r = await this.api.post('/wallet/triggerconstantcontract', {
      owner_address: this.address, contract_address: this.contractAddress, visible: true, ...this._args(fn, args) });
    if (!r.constant_result?.[0] && r.result?.message) throw new Error(`TRON: ${msgText(r.result.message)}`);
    return iface.decodeFunctionResult(fn, '0x' + (r.constant_result?.[0] || ''));
  }
  async invoke(fn, args, callValue = 0n) {
    const r = await this.api.post('/wallet/triggersmartcontract', {
      owner_address: this.address, contract_address: this.contractAddress, visible: true,
      call_value: Number(callValue), fee_limit: FEE_LIMIT, ...this._args(fn, args) });
    if (!r.result?.result) throw new Error(`TRON node could not build the call: ${msgText(r.result?.message || 'unknown error')}`);
    const txid = await this.broadcast(r.transaction);
    await this.wait(txid);
    return txid;
  }
  static format(sun) { const s = BigInt(sun); return `${s / SUN}.${String(s % SUN).padStart(6, '0')}`.replace(/\.?0+$/, ''); }
}

/** A TRC-20 token (USDT) on TRON: balance and sends. The network fee is energy, burned from the address's TRX. */
export class TronTokenWallet {
  constructor(api, account, tokenAddress) {
    this.name = 'usdttrx';
    this.inner = new TronWallet(api, account, tokenAddress);
    this.api = this.inner.api; this.account = account; this.address = account.address; this.token = tokenAddress;
  }
  async balance() {
    const r = await this.api.post('/wallet/triggerconstantcontract', { owner_address: this.address, contract_address: this.token, visible: true,
      function_selector: 'balanceOf(address)', parameter: hex.encode(tronToHex20(this.address)).padStart(64, '0') });
    return BigInt('0x' + (r.constant_result?.[0] || '0'));
  }
  async send(to, amount) {
    const parameter = hex.encode(tronToHex20(to)).padStart(64, '0') + BigInt(amount).toString(16).padStart(64, '0');
    const r = await this.api.post('/wallet/triggersmartcontract', { owner_address: this.address, contract_address: this.token, visible: true,
      function_selector: 'transfer(address,uint256)', parameter, fee_limit: 30_000_000, call_value: 0 });
    if (!r.result?.result) throw new Error(`TRON node could not build the transfer: ${msgText(r.result?.message || 'unknown error')}`);
    return this.inner.broadcast(r.transaction);
  }
}

/** Swap adapter for a TronWallet. Identity = 20-byte address (no 0x41 prefix), as the contract sees it. */
export function tronAdapter(w) {
  const need = () => { if (!w.contractAddress) throw new Error('TRON swaps need the swap contract address in Settings'); };
  const h20 = b => '0x' + hex.encode(b);
  const b32 = b => '0x' + hex.encode(b);
  return {
    name: 'tron',
    id: () => tronToHex20(w.address),
    async lock({ hash, claimer, locktime, amount }) {
      need();
      const txid = await w.invoke('lock', [b32(hash), h20(claimer), locktime], BigInt(amount));
      const [id] = await w.call('lockId', [b32(hash), h20(tronToHex20(w.address)), h20(claimer), BigInt(amount), locktime]);
      return { ref: hex.decode(id.slice(2)), txid };
    },
    async find({ hash, claimer, refunder, locktime, ref, amount }) {
      need();
      let id;
      if (ref && ref.length === 32) id = b32(ref);
      else if (amount != null) [id] = await w.call('lockId', [b32(hash), h20(refunder), h20(claimer), BigInt(amount), locktime]);
      else return null;
      const l = await w.call('locks', [id]);
      if (Number(l.state) === 0) return null;
      if (l.hash.toLowerCase() !== b32(hash) || l.recipient.toLowerCase() !== h20(claimer)
          || l.sender.toLowerCase() !== h20(refunder) || Number(l.timelock) !== Number(locktime)) return null;
      let secret = null;
      if (Number(l.state) === 2) secret = hex.decode((await w.call('secrets', [id]))[0].slice(2));
      return { id, amount: BigInt(l.amount), confirmed: true, spent: Number(l.state) !== 1, secret, locktime };
    },
    async claim(lock, secret) { need(); return w.invoke('claim', [lock.id, b32(secret)]); },
    async refund(lock) { need(); return w.invoke('refund', [lock.id]); },
  };
}

export { tronFromHex20 };
