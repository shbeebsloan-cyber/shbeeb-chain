// Network backends. Shbeeb: the coin site's wallet API (seed/wallet_api.py). Bitcoin: a mempool.space-style API.
import { hex } from '@scure/base';
import { scriptForAddress, p2wshAddress } from './utxo.js';

async function j(url, opts) {
  const r = await fetch(url, opts);
  const t = await r.text();
  let body;
  try { body = JSON.parse(t); } catch { body = t; }
  if (!r.ok) throw new Error((body && body.error) || `${r.status} ${typeof body === 'string' ? body.slice(0, 200) : ''}`);
  return body;
}

export class ShbeebApi {
  constructor(base) { this.base = base.replace(/\/+$/, ''); }
  utxos(address) { return j(`${this.base}/api/w/utxos/${address}`).then(r => Object.assign(r.utxos, { tip: r.height })); }
  /** Unspent outputs of many addresses in one scan: { height, utxos: [{…, address}] }. */
  async utxosMany(addresses) {
    const parts = [];
    for (let i = 0; i < addresses.length; i += 1000)      // the server takes at most 1000 addresses per call
      parts.push(j(`${this.base}/api/w/utxos`, { method: 'POST', headers: { 'Content-Type': 'text/plain' }, body: JSON.stringify(addresses.slice(i, i + 1000)) }));
    const res = await Promise.all(parts);
    return { height: Math.min(...res.map(r => r.height)), utxos: res.flatMap(r => r.utxos) };
  }
  tip() { return j(`${this.base}/api/w/tip`); }
  tx(txid) { return j(`${this.base}/api/w/tx/${txid}`); }
  async broadcast(rawHex) { return (await j(`${this.base}/api/w/broadcast`, { method: 'POST', body: rawHex })).txid; }
  offers() { return j(`${this.base}/api/w/offers`).then(r => r.offers); }
  trades() { return j(`${this.base}/api/w/trades`).then(r => r.trades); }
  network() { return j(`${this.base}/api/w/network`); }
  /** { circulating, max, height } in whole SHBC (strings), from the node's UTXO set. */
  supply() { return j(`${this.base}/api/supply`); }
  priceHistory(range) { return j(`${this.base}/api/w/price-history/${range}`); }
  swap(offerTxid) { return j(`${this.base}/api/w/swap/${offerTxid}`); }
  /** Outputs paying a P2WSH script: [{outpoint, amount, height, spent: {txid, witness} | null}]. */
  htlc(scriptHex, _witnessScript) { return j(`${this.base}/api/w/htlc/${scriptHex}`).then(r => r.outputs); }
}

/** mempool.space / esplora API (https://mempool.space/api, …/testnet4/api, or a self-hosted one). */
export class EsploraApi {
  constructor(base, net) { this.base = base.replace(/\/+$/, ''); this.net = net; }
  async utxos(address) {
    const script = hex.encode(scriptForAddress(address, this.net));
    const u = await j(`${this.base}/address/${address}/utxo`);
    return u.map(x => ({ txid: x.txid, vout: x.vout, amount: x.value, script, height: x.status.block_height ?? 0 }));
  }
  async tip() {
    const [height, fees, hash] = await Promise.all([j(`${this.base}/blocks/tip/height`),
      j(`${this.base}/v1/fees/recommended`).catch(() => ({ halfHourFee: 5 })), j(`${this.base}/blocks/tip/hash`)]);
    const b = await j(`${this.base}/block/${hash}`);
    return { height, mediantime: b.mediantime ?? b.timestamp, fee_rate: fees.halfHourFee ?? 5 };
  }
  tx(txid) { return j(`${this.base}/tx/${txid}`); }
  async broadcast(rawHex) { return j(`${this.base}/tx`, { method: 'POST', body: rawHex }); }
  async htlc(scriptHex, witnessScript) {
    const address = p2wshAddress(witnessScript, this.net);
    const txs = await j(`${this.base}/address/${address}/txs`);
    const out = [];
    for (const tx of txs) {
      for (const [i, o] of tx.vout.entries()) {
        if (o.scriptpubkey !== scriptHex) continue;
        const sp = await j(`${this.base}/tx/${tx.txid}/outspend/${i}`);
        let spent = null;
        if (sp.spent) {
          const stx = await j(`${this.base}/tx/${sp.txid}`);
          spent = { txid: sp.txid, witness: stx.vin[sp.vin].witness || [], height: sp.status?.block_height ?? null };
        }
        out.push({ outpoint: `${tx.txid}:${i}`, amount: o.value, height: tx.status.block_height ?? null, spent });
      }
    }
    return out;
  }
}
