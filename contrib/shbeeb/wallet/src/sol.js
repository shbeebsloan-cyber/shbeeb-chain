// Solana: balances and sends over any Solana JSON-RPC endpoint. Transactions are built and signed here (legacy
// format, one System Program transfer), so no Solana SDK is needed. Amounts are lamports (1 SOL = 1e9 lamports).
// Swaps need the Shbeeb swap program on Solana (SWAPS.md), which is not deployed yet.
import { ed25519 } from '@noble/curves/ed25519.js';
import { base58, base64 } from '@scure/base';

const LAMPORTS = 1_000_000_000n;
const SYSTEM_PROGRAM = new Uint8Array(32);

function compactU16(n) {
  const out = [];
  for (;;) { let b = n & 0x7f; n >>= 7; if (n) { out.push(b | 0x80); } else { out.push(b); return out; } }
}
const u32le = n => { const b = new Uint8Array(4); new DataView(b.buffer).setUint32(0, n, true); return [...b]; };
const u64le = n => { const b = new Uint8Array(8); new DataView(b.buffer).setBigUint64(0, BigInt(n), true); return [...b]; };

export function validSolAddress(a) {
  try { return base58.decode(String(a).trim()).length === 32; } catch { return false; }
}

/** Message bytes for a single SOL transfer `from` -> `to` (32-byte keys). */
export function transferMessage(from, to, lamports, recentBlockhash) {
  return new Uint8Array([
    1, 0, 1,                                          // 1 signer, 0 read-only signed, 1 read-only unsigned (the program)
    ...compactU16(3), ...from, ...to, ...SYSTEM_PROGRAM,
    ...recentBlockhash,
    ...compactU16(1),                                 // one instruction
    2, ...compactU16(2), 0, 1,                        // program index, accounts [from, to]
    ...compactU16(12), ...u32le(2), ...u64le(lamports),   // SystemInstruction::Transfer
  ]);
}

export class SolWallet {
  /** rpc: JSON-RPC URL (e.g. https://api.mainnet-beta.solana.com). account: { priv, pub, address }. */
  constructor(rpc, account, { fetch: f } = {}) {
    this.name = 'sol';
    this.rpcUrls = String(rpc || '').split(/[\s,]+/).filter(Boolean);   // several: the next is tried if one fails
    this.rpcUrl = this.rpcUrls[0];
    this.account = account;
    this.address = account.address;
    this.fetch = f || ((...a) => globalThis.fetch(...a));
  }
  async rpc(method, params = []) {
    let err;
    for (let k = 0; k < this.rpcUrls.length; k++) {
      const url = this.rpcUrls[(this.rpcUrls.indexOf(this.rpcUrl) + k) % this.rpcUrls.length];
      let j;
      try {
        const r = await this.fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ jsonrpc: '2.0', id: 1, method, params }) });
        if (!r.ok) throw new Error(`Solana node: HTTP ${r.status}`);
        j = await r.json();
      } catch (e) { err = e; continue; }        // unreachable or not a node: try the next one
      this.rpcUrl = url;
      if (j.error) throw new Error(`Solana node: ${j.error.message}`);   // the node answered: its error is the answer
      return j.result;
    }
    throw err;
  }
  async balance() { return BigInt((await this.rpc('getBalance', [this.address, { commitment: 'confirmed' }])).value); }

  /** Signed transaction (base64) sending `lamports` to `to`. */
  signTransfer(to, lamports, blockhash) {
    if (!validSolAddress(to)) throw new Error('That is not a Solana address');
    const msg = transferMessage(this.account.pub, base58.decode(to), lamports, base58.decode(blockhash));
    const sig = ed25519.sign(msg, this.account.priv);
    return base64.encode(new Uint8Array([...compactU16(1), ...sig, ...msg]));
  }
  async send(to, lamports) {
    const { value } = await this.rpc('getLatestBlockhash', [{ commitment: 'confirmed' }]);
    return this.rpc('sendTransaction', [this.signTransfer(to, lamports, value.blockhash), { encoding: 'base64' }]);
  }
  static format(lamports) { const l = BigInt(lamports); return `${l / LAMPORTS}.${String(l % LAMPORTS).padStart(9, '0')}`.replace(/\.?0+$/, ''); }
}
