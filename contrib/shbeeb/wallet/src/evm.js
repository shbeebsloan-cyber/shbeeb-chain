// Ethereum and BNB Smart Chain: balances, sends, and swaps through ShbeebSwap (contracts/ShbeebSwap.sol).
// Swap amounts are in gwei (SWAPS.md); the contract works in wei.
import { JsonRpcProvider, FetchRequest, Wallet, Contract, getAddress, hexlify, parseEther, formatEther } from 'ethers';

/** Several RPC URLs (space- or comma-separated): each request goes to the one that last worked, and on a network
 *  error or a non-JSON reply moves on to the next. Some home networks block one public RPC but not another. */
export class MultiRpcProvider extends JsonRpcProvider {
  constructor(urls) {
    super(urls[0]);
    this.urls = urls;
    this.at = 0;
  }
  async _send(payload) {
    let err;
    for (let k = 0; k < this.urls.length; k++) {
      const i = (this.at + k) % this.urls.length;
      try {
        const req = new FetchRequest(this.urls[i]);
        req.body = JSON.stringify(payload);
        req.setHeader('content-type', 'application/json');
        req.timeout = 10000;
        const res = await req.send();
        res.assertOk();
        const out = res.bodyJson;
        this.at = i;
        return Array.isArray(out) ? out : [out];
      } catch (e) { err = e; }
    }
    throw err;
  }
}

export const rpcUrls = (s) => String(s || '').split(/[\s,]+/).filter(Boolean);
export const evmProvider = (s) => { const u = rpcUrls(s); return u.length > 1 ? new MultiRpcProvider(u) : new JsonRpcProvider(u[0]); };
import { hex } from '@scure/base';
import { ABI } from './swapContract.js';
import { ABI as TOKEN_SWAP_ABI } from './tokenSwapContract.js';

const GWEI = 1_000_000_000n;

export class EvmWallet {
  /** provider: ethers provider (or an RPC URL). account: { priv, address }. */
  constructor(name, provider, account, contractAddress) {
    this.name = name;
    this.provider = typeof provider === 'string' ? evmProvider(provider) : provider;
    this.signer = new Wallet(hexlify(account.priv), this.provider);
    this.address = this.signer.address;
    this.contractAddress = contractAddress || null;
    this.contract = contractAddress ? new Contract(contractAddress, ABI, this.signer) : null;
  }
  async balance() { return BigInt(await this.provider.send('eth_getBalance', [this.address, 'latest'])); }            // wei
  async send(to, amountEther) {
    const tx = await this.signer.sendTransaction({ to: getAddress(to), value: parseEther(String(amountEther)) });
    return tx.hash;
  }
  static format(wei) { return formatEther(wei); }
}

/** Swap adapter for an EvmWallet. Identity = 20-byte address. */
export function evmAdapter(w, { confirmations = 1 } = {}) {
  const need = () => { if (!w.contract) throw new Error(`Swaps on ${w.name.toUpperCase()} need the swap contract address in Settings`); return w.contract; };
  const addr = b => getAddress('0x' + hex.encode(b));
  return {
    name: w.name,
    id: () => hex.decode(w.address.slice(2).toLowerCase()),
    async lock({ hash, claimer, locktime, amount }) {
      const c = need();
      const value = BigInt(amount) * GWEI;
      const tx = await c.lock('0x' + hex.encode(hash), addr(claimer), locktime, { value });
      await tx.wait(confirmations);
      const id = await c.lockId('0x' + hex.encode(hash), w.address, addr(claimer), value, locktime);
      return { ref: hex.decode(id.slice(2)), txid: tx.hash };
    },
    /** ref: lock id; without it the id is computed from the expected `amount` (gwei). */
    async find({ hash, claimer, refunder, locktime, ref, amount }) {
      const c = need();
      let id;
      if (ref && ref.length === 32) id = '0x' + hex.encode(ref);
      else if (amount != null) id = await c.lockId('0x' + hex.encode(hash), addr(refunder), addr(claimer), BigInt(amount) * GWEI, locktime);
      else return null;
      const l = await c.locks(id);
      if (Number(l.state) === 0) return null;
      if (l.hash.toLowerCase() !== '0x' + hex.encode(hash) || l.recipient.toLowerCase() !== addr(claimer).toLowerCase()
          || l.sender.toLowerCase() !== addr(refunder).toLowerCase() || Number(l.timelock) !== Number(locktime)) return null;
      const spent = Number(l.state) !== 1;
      let secret = null;
      if (Number(l.state) === 2) secret = hex.decode((await c.secrets(id)).slice(2));
      return { id, amount: l.amount / GWEI, confirmed: true, spent, secret, locktime };
    },
    async claim(lock, secret) {
      const tx = await need().claim(lock.id, '0x' + hex.encode(secret));
      await tx.wait(confirmations);
      return tx.hash;
    },
    async refund(lock) {
      const tx = await need().refund(lock.id);
      await tx.wait(confirmations);
      return tx.hash;
    },
  };
}

/** An ERC-20 token (USDC) on an EVM chain: balance and sends. Gas is paid in the chain's own coin (ETH, POL). */
const ERC20 = ['function balanceOf(address) view returns (uint256)', 'function transfer(address to, uint256 amount) returns (bool)',
  'function approve(address spender, uint256 amount) returns (bool)', 'function allowance(address owner, address spender) view returns (uint256)'];
export class TokenWallet {
  constructor(name, provider, account, tokenAddress, swapAddress = null) {
    this.name = name;
    this.tokenAddress = getAddress(tokenAddress);
    this.swapAddress = swapAddress || null;
    this.provider = typeof provider === 'string' ? evmProvider(provider) : provider;
    this.signer = new Wallet(hexlify(account.priv), this.provider);
    this.address = this.signer.address;
    this.token = new Contract(tokenAddress, ERC20, this.signer);
    this.swap = swapAddress ? new Contract(swapAddress, TOKEN_SWAP_ABI, this.signer) : null;
  }
  async balance() { return BigInt(await this.token.balanceOf(this.address)); }     // token base units
  async send(to, amount) {
    const tx = await this.token.transfer(getAddress(to), BigInt(amount));
    return tx.hash;
  }
}

/** Swap adapter for a TokenWallet through ShbeebTokenSwap. Amounts are token base units (USDC: 6 decimals). */
export function tokenAdapter(w, { confirmations = 1 } = {}) {
  const need = () => { if (!w.swap) throw new Error(`Swaps of ${w.name.toUpperCase()} need the token swap contract address in Settings`); return w.swap; };
  const addr = b => getAddress('0x' + hex.encode(b));
  const h = hash => '0x' + hex.encode(hash);
  return {
    name: w.name,
    id: () => hex.decode(w.address.slice(2).toLowerCase()),
    async lock({ hash, claimer, locktime, amount }) {
      const c = need(), value = BigInt(amount);
      // approve, then lock, with explicit nonces: right after the approve confirms, a node can still report the old
      // transaction count, and the lock would be rejected as a duplicate nonce
      let nonce = await w.provider.getTransactionCount(w.address, 'pending');
      if (BigInt(await w.token.allowance(w.address, w.swapAddress)) < value)
        await (await w.token.approve(w.swapAddress, value, { nonce: nonce++ })).wait(confirmations);
      const tx = await c.lock(w.tokenAddress, h(hash), addr(claimer), value, locktime, { nonce });
      await tx.wait(confirmations);
      const id = await c.lockId(w.tokenAddress, h(hash), w.address, addr(claimer), value, locktime);
      return { ref: hex.decode(id.slice(2)), txid: tx.hash };
    },
    async find({ hash, claimer, refunder, locktime, ref, amount }) {
      const c = need();
      let id;
      if (ref && ref.length === 32) id = '0x' + hex.encode(ref);
      else if (amount != null) id = await c.lockId(w.tokenAddress, h(hash), addr(refunder), addr(claimer), BigInt(amount), locktime);
      else return null;
      const l = await c.locks(id);
      if (Number(l.state) === 0) return null;
      if (l.token.toLowerCase() !== w.tokenAddress.toLowerCase() || l.hash.toLowerCase() !== h(hash)
          || l.recipient.toLowerCase() !== addr(claimer).toLowerCase() || l.sender.toLowerCase() !== addr(refunder).toLowerCase()
          || Number(l.timelock) !== Number(locktime)) return null;
      let secret = null;
      if (Number(l.state) === 2) secret = hex.decode((await c.secrets(id)).slice(2));
      return { id, amount: BigInt(l.amount), confirmed: true, spent: Number(l.state) !== 1, secret, locktime };
    },
    async claim(lock, secret) {
      const tx = await need().claim(lock.id, h(secret));
      await tx.wait(confirmations);
      return tx.hash;
    },
    async refund(lock) {
      const tx = await need().refund(lock.id);
      await tx.wait(confirmations);
      return tx.hash;
    },
  };
}
