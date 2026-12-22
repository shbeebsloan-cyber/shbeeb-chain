// Swap messages carried in Shbeeb OP_RETURN outputs (SWAPS.md "Offer book"); mirrors seed/wallet_api.py decode().
import { hex } from '@scure/base';

const MAGIC = [0x53, 0x48, 0x42, 0x58];   // "SHBX"
export const CHAIN_IDS = { btc: 1, eth: 2, bnb: 3, tron: 4, sol: 5, ltc: 6, pol: 7, usdcpol: 8, usdc: 9 };
export const CHAIN_NAMES = Object.fromEntries(Object.entries(CHAIN_IDS).map(([k, v]) => [v, k]));
export const OFFER_TICKET = 1000n;

class W {
  constructor() { this.b = []; }
  u8(x) { this.b.push(x & 255); return this; }
  u32(x) { for (let i = 0; i < 4; i++) this.b.push(Number((BigInt(x) >> BigInt(8 * i)) & 255n)); return this; }
  u64(x) { for (let i = 0; i < 8; i++) this.b.push(Number((BigInt(x) >> BigInt(8 * i)) & 255n)); return this; }
  bytes(a) { this.b.push(...a); return this; }
  var(a) { return this.u8(a.length).bytes(a); }
  done() { return new Uint8Array(this.b); }
}
const head = kind => new W().bytes(MAGIC).u8(1).u8(kind.charCodeAt(0));
const b32 = x => { const b = typeof x === 'string' ? hex.decode(x) : x; if (b.length !== 32) throw new Error('need 32 bytes'); return b; };

/** side 0: maker sells SHBC for `other`; side 1: maker buys SHBC with `other`. */
export const encodeOffer = ({ side, chain, shbc, other, expires, makerPub, makerOther }) =>
  head('O').u8(side).u8(CHAIN_IDS[chain]).u64(shbc).u64(other).u32(expires).bytes(makerPub).var(makerOther).done();

export const encodeTake = ({ offer, hash, locktime, takerPub, takerOther, lockRef = new Uint8Array() }) =>
  head('T').bytes(b32(offer)).bytes(b32(hash)).u32(locktime).bytes(takerPub).var(takerOther).var(lockRef).done();

export const encodeFill = ({ offer, take, locktime }) => head('F').bytes(b32(offer)).bytes(b32(take)).u32(locktime).done();

/** Which side pays what. Returns { makerPays: 'shbc'|chain, takerPays: 'shbc'|chain }. */
export const roles = offer => offer.side === 0
  ? { makerPays: 'shbc', takerPays: offer.chain, makerGets: offer.chain, takerGets: 'shbc' }
  : { makerPays: offer.chain, takerPays: 'shbc', makerGets: 'shbc', takerGets: offer.chain };

// Units: SHBC/BTC/LTC sats, ETH/BNB/POL gwei, TRX sun, SOL lamports, USDC micro-dollars (swaps via ShbeebTokenSwap).
export const UNITS = { shbc: 1e8, btc: 1e8, ltc: 1e8, doge: 1e8, bch: 1e8, eth: 1e9, bnb: 1e9, pol: 1e9, tron: 1e6, sol: 1e9, usdc: 1e6, usdcpol: 1e6, usdt: 1e6, usdttrx: 1e6, base: 1e9, wshbc: 1e8 };
export const SYMBOL = { shbc: 'SHBC', btc: 'BTC', ltc: 'LTC', doge: 'DOGE', bch: 'BCH', eth: 'ETH', bnb: 'BNB', pol: 'POL', tron: 'TRX', sol: 'SOL', usdc: 'USDC', usdcpol: 'USDC', usdt: 'USDT', usdttrx: 'USDT', base: 'ETH', wshbc: 'wSHBC' };
export const toUnits = (coin, amount) => BigInt(Math.round(Number(amount) * UNITS[coin]));
export const fromUnits = (coin, n) => Number(n) / UNITS[coin];
