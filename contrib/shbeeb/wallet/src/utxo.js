// Bitcoin-style chains (SHBC, BTC): P2WPKH wallets, sends, OP_RETURN messages and hash-locked swap outputs.
import { Transaction, SigHash, OutScript, Address } from '@scure/btc-signer';
import { secp256k1 } from '@noble/curves/secp256k1.js';
import { sha256 } from '@noble/hashes/sha2.js';
import { ripemd160 } from '@noble/hashes/legacy.js';
import { bech32, hex } from '@scure/base';

export const DUST = 600n;
// Smallest output each chain's nodes relay (P2WPKH, with margin). Litecoin's dust relay fee is 10x Bitcoin's: 2,940.
const SEGWIT_DUST = { ltc: 3000n };
export const dustFor = coin => SEGWIT_DUST[coin] ?? DUST;
const OP = { IF: 0x63, ELSE: 0x67, ENDIF: 0x68, DROP: 0x75, SIZE: 0x82, EQUALVERIFY: 0x88, SHA256: 0xa8,
  CHECKSIG: 0xac, CLTV: 0xb1, RETURN: 0x6a, PUSHDATA1: 0x4c, PUSHDATA2: 0x4d };

export const push = data => {
  if (data.length <= 75) return new Uint8Array([data.length, ...data]);
  if (data.length <= 255) return new Uint8Array([OP.PUSHDATA1, data.length, ...data]);
  return new Uint8Array([OP.PUSHDATA2, data.length & 255, data.length >> 8, ...data]);
};
const cat = (...xs) => { const n = xs.reduce((a, x) => a + x.length, 0); const o = new Uint8Array(n); let i = 0; for (const x of xs) { o.set(x, i); i += x.length; } return o; };
function scriptNum(n) {               // minimal little-endian script number (positive)
  const out = [];
  let v = BigInt(n);
  while (v > 0n) { out.push(Number(v & 0xffn)); v >>= 8n; }
  if (out.length && out[out.length - 1] & 0x80) out.push(0);
  return new Uint8Array(out);
}

export const opReturn = data => cat(new Uint8Array([OP.RETURN]), push(data));
export const p2wpkhScript = pub => cat(new Uint8Array([0, 20]), ripemd160(sha256(pub)));
export const p2wshScript = witnessScript => cat(new Uint8Array([0, 32]), sha256(witnessScript));
export const segwitAddress = (program, net) => bech32.encode(net.bech32, [0, ...bech32.toWords(program)]);
export const p2wshAddress = (witnessScript, net) => segwitAddress(sha256(witnessScript), net);

/** The swap lock (SWAPS.md "Locks"): claim with the secret, or refund after `locktime` (unix time). */
export function htlcScript(hash, claimPub, refundPub, locktime) {
  return cat(
    new Uint8Array([OP.IF, OP.SIZE]), push(new Uint8Array([32])), new Uint8Array([OP.EQUALVERIFY, OP.SHA256]), push(hash),
    new Uint8Array([OP.EQUALVERIFY]), push(claimPub),
    new Uint8Array([OP.ELSE]), push(scriptNum(locktime)), new Uint8Array([OP.CLTV, OP.DROP]), push(refundPub),
    new Uint8Array([OP.ENDIF, OP.CHECKSIG]));
}

export function scriptForAddress(address, net) {
  return OutScript.encode(Address(net).decode(address));
}
export function validAddress(address, net) {
  try { scriptForAddress(address, net); return true; } catch { return false; }
}

function derSig(hash, priv) {
  const compact = secp256k1.sign(hash, priv, { prehash: false, lowS: true });
  return cat(secp256k1.Signature.fromBytes(compact).toBytes('der'), new Uint8Array([SigHash.ALL]));
}

const vbytes = { overhead: 11, p2wpkhIn: 68, htlcIn: 140, out: 31 };

/**
 * A wallet on one Bitcoin-style chain. backend: { utxos(address), tip(), broadcast(hex), htlc(scriptHex, address) }.
 * account: { priv, pub, address }.
 */
export const COINBASE_MATURITY = 100;

export class UtxoWallet {
  /**
   * account: the key that receives, gets change and signs swaps. keys: optional extra keys whose coins this wallet
   * also holds and spends (e.g. every address of a node wallet's key chain); account should be one of them.
   */
  constructor(name, net, backend, account, keys = null) {
    Object.assign(this, { name, net, backend, account });
    this.script = p2wpkhScript(account.pub);
    this.keys = (keys && keys.length ? keys : [account]).map(k => ({ ...k, script: p2wpkhScript(k.pub) }));
    this.byScript = new Map(this.keys.map(k => [hex.encode(k.script), k]));
    this.immature = 0n;                      // mined coins not spendable yet (from the last utxos() call)
  }

  /** Spendable outputs of all this wallet's keys, each with its `key`. Young mined (coinbase) outputs are left out. */
  async utxos() {
    const addrs = this.keys.map(k => k.address);
    let list, tip = null;
    if (addrs.length > 1 && this.backend.utxosMany) ({ utxos: list, height: tip } = await this.backend.utxosMany(addrs));
    else if (addrs.length > 1) list = (await Promise.all(addrs.map(a => this.backend.utxos(a)))).flat();
    else list = await this.backend.utxos(addrs[0]);
    tip = tip ?? list.tip ?? null;
    let immature = 0n;
    const out = [];
    for (const u of list) {
      const key = this.byScript.get(u.script) || this.byScript.get(hex.encode(scriptForAddress(u.address || this.account.address, this.net)));
      if (!key) continue;
      // mined coins: spendable at 101 confirmations, like the node wallet counts them
      if (u.coinbase && tip != null && u.height > 0 && tip - u.height + 1 <= COINBASE_MATURITY) { immature += BigInt(u.amount); continue; }
      out.push({ ...u, key });
    }
    this.immature = immature;
    return out;
  }

  async balance() {
    return (await this.utxos()).reduce((a, x) => a + BigInt(x.amount), 0n);
  }

  /**
   * Build and sign a transaction paying `outputs` ([{script|address, amount: bigint}]) from this wallet, with change
   * back to it. extraInputs: [{txid, vout, amount, witnessScript, witness: (sig) => [..]}] spent first (HTLC spends).
   */
  async build(outputs, { feeRate, extraInputs = [], locktime = 0, sequence, include = [] } = {}) {
    feeRate = BigInt(feeRate ?? (await this.backend.tip()).fee_rate ?? 2);
    const outs = outputs.map(o => ({ script: o.script ?? scriptForAddress(o.address, this.net), amount: BigInt(o.amount) }));
    const need = outs.reduce((a, o) => a + o.amount, 0n);
    const have = extraInputs.reduce((a, i) => a + BigInt(i.amount), 0n);
    const outBytes = outs.reduce((a, o) => a + 9 + o.script.length, 0);
    const inc = new Set(include.map(u => `${u.txid}:${u.vout}`));
    const utxos = have >= need + 10_000n && !include.length ? [] : (await this.utxos())
      .filter(u => !inc.has(`${u.txid}:${u.vout}`)).sort((a, b) => Number(BigInt(b.amount) - BigInt(a.amount)));
    const chosen = [...include];
    let total = have + include.reduce((a, u) => a + BigInt(u.amount), 0n), fee = 0n;
    const feeFor = (nIn, withChange) => BigInt(vbytes.overhead + extraInputs.length * vbytes.htlcIn + nIn * vbytes.p2wpkhIn
      + outBytes + (withChange ? vbytes.out : 0)) * feeRate;
    for (const u of [null, ...utxos]) {
      if (u) { chosen.push(u); total += BigInt(u.amount); }
      fee = feeFor(chosen.length, true);
      if (total >= need + fee) break;
    }
    if (total < need + fee) throw new Error(`Not enough ${this.name.toUpperCase()}: need ${fmt(need + fee)}, have ${fmt(total)}`);
    let change = total - need - fee;
    if (change < dustFor(this.name)) { change = 0n; }
    const tx = new Transaction({ allowUnknownOutputs: true, lockTime: locktime, allowLegacyWitnessUtxo: true });
    for (const i of extraInputs) {
      tx.addInput({ txid: i.txid, index: i.vout, sequence: sequence ?? (locktime ? 0xfffffffe : 0xffffffff),
        witnessUtxo: { script: p2wshScript(i.witnessScript), amount: BigInt(i.amount) } });
    }
    for (const u of chosen) {
      tx.addInput({ txid: u.txid, index: u.vout, sequence: locktime ? 0xfffffffe : 0xffffffff,
        witnessUtxo: { script: (u.key || this.account).script || this.script, amount: BigInt(u.amount) } });
    }
    for (const o of outs) tx.addOutput({ script: o.script, amount: o.amount });
    if (change > 0n) tx.addOutput({ script: this.script, amount: change });
    extraInputs.forEach((inp, idx) => {
      const h = tx.preimageWitnessV0(idx, inp.witnessScript, SigHash.ALL, BigInt(inp.amount));
      tx.updateInput(idx, { finalScriptWitness: [...inp.witness(derSig(h, this.account.priv)), inp.witnessScript] }, true);
    });
    for (let k = 0; k < chosen.length; k++) tx.signIdx((chosen[k].key || this.account).priv, extraInputs.length + k);
    for (let k = 0; k < chosen.length; k++) tx.finalizeIdx(extraInputs.length + k);
    return { hex: tx.hex, txid: tx.id, fee, change };
  }

  async send(address, amount, opts) {
    const t = await this.build([{ address, amount }], opts);
    await this.backend.broadcast(t.hex);
    return t;
  }

  /** Lock `amount` in a swap output (output index `vout`, after optional message outputs). */
  async lock({ hash, claimPub, refundPub = this.account.pub, locktime, amount, message, include }) {
    const ws = htlcScript(hash, claimPub, refundPub, locktime);
    const outputs = [];
    if (message) outputs.push({ script: opReturn(message), amount: 0n });
    outputs.push({ script: p2wshScript(ws), amount });
    const t = await this.build(outputs, { include });
    return { ...t, witnessScript: ws, vout: message ? 1 : 0 };
  }

  /** Claim a swap output with the secret (we are its claim key). */
  async claim({ txid, vout, amount, witnessScript, secret, message }) {
    const outputs = message ? [{ script: opReturn(message), amount: 0n }] : [];
    return this.build(outputs, { extraInputs: [{ txid, vout, amount, witnessScript,
      witness: sig => [sig, secret, new Uint8Array([1])] }] });
  }

  /** Refund our swap output after its locktime. */
  async refund({ txid, vout, amount, witnessScript, locktime }) {
    return this.build([], { locktime, extraInputs: [{ txid, vout, amount, witnessScript,
      witness: sig => [sig, new Uint8Array([])] }] });
  }
}

export const fmt = sats => (Number(sats) / 1e8).toLocaleString(undefined, { maximumFractionDigits: 8 });
export { hex };
