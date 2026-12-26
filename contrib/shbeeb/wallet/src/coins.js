// Every coin the wallet and the escrow know, in one place. Amounts everywhere are integers in `unit`s per coin:
// satoshis for UTXO coins, gwei for ETH/BNB/POL, lamports for SOL, sun for TRX, base units (6 decimals) for tokens.
// (The wallet's swap code uses the same units, so one amount means the same thing on every screen and in the API.)

export const COINS = {
  // SHBC: a few miners hold most of the hash power, so a payment counts only 30 blocks (about an hour) deep, and one order
  // stays small next to what rewriting those blocks would cost.
  shbc: { symbol: 'SHBC', name: 'Shbeeb Coin', kind: 'segwit', unit: 1e8, conf: 30, min: 0.0001, max: 2_000 },
  btc: { symbol: 'BTC', name: 'Bitcoin', kind: 'segwit', unit: 1e8, conf: 1, min: 0.0001, max: 0.01 },
  ltc: { symbol: 'LTC', name: 'Litecoin', kind: 'segwit', unit: 1e8, conf: 2, min: 0.001, max: 2 },
  doge: { symbol: 'DOGE', name: 'Dogecoin', kind: 'legacy', unit: 1e8, conf: 6, min: 10, max: 20_000 },
  bch: { symbol: 'BCH', name: 'Bitcoin Cash', kind: 'legacy', unit: 1e8, conf: 2, min: 0.001, max: 2 },
  eth: { symbol: 'ETH', name: 'Ethereum', kind: 'evm', chain: 'eth', unit: 1e9, conf: 5, min: 0.002, max: 0.5 },
  bnb: { symbol: 'BNB', name: 'BNB', kind: 'evm', chain: 'bnb', unit: 1e9, conf: 15, min: 0.005, max: 2 },
  pol: { symbol: 'POL', name: 'Polygon', kind: 'evm', chain: 'pol', unit: 1e9, conf: 64, min: 5, max: 5_000 },
  usdc: { symbol: 'USDC', name: 'USD Coin (Ethereum)', kind: 'erc20', chain: 'eth', unit: 1e6, conf: 5, min: 10, max: 1_000,
    token: '0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48', fee: 3 },
  usdt: { symbol: 'USDT', name: 'Tether (Ethereum)', kind: 'erc20', chain: 'eth', unit: 1e6, conf: 5, min: 10, max: 1_000,
    token: '0xdAC17F958D2ee523a2206206994597C13D831ec7', fee: 3 },
  usdcpol: { symbol: 'USDC', name: 'USD Coin (Polygon)', kind: 'erc20', chain: 'pol', unit: 1e6, conf: 64, min: 1, max: 1_000,
    token: '0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359', fee: 0.05 },
  sol: { symbol: 'SOL', name: 'Solana', kind: 'sol', unit: 1e9, conf: 1, min: 0.01, max: 20 },
  tron: { symbol: 'TRX', name: 'TRON', kind: 'tron', unit: 1e6, conf: 1, min: 10, max: 10_000 },
  usdttrx: { symbol: 'USDT', name: 'Tether (TRON)', kind: 'trc20', unit: 1e6, conf: 1, min: 10, max: 1_000,
    token: 'TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t', fee: 3 },
};
export const COIN_IDS = Object.keys(COINS);

/** Coins that make the better price unit, best first: a market is <the other coin> / <the first of these>. */
const QUOTE_ORDER = ['usdt', 'usdttrx', 'usdc', 'usdcpol', 'btc', 'eth', 'ltc', 'bnb', 'sol', 'bch', 'pol', 'tron', 'doge', 'shbc'];
/** The market two coins trade in: { base, quote, id: 'base/quote' }. */
export function market(a, b) {
  if (a === b) throw new Error('a market needs two different coins');
  const [base, quote] = QUOTE_ORDER.indexOf(a) < QUOTE_ORDER.indexOf(b) ? [b, a] : [a, b];
  return { base, quote, id: `${base}/${quote}` };
}
export const label = c => (COINS[c].symbol === 'USDC' || COINS[c].symbol === 'USDT') && c !== 'usdc' && c !== 'usdt'
  ? `${COINS[c].symbol} (${c === 'usdcpol' ? 'Polygon' : 'TRON'})` : COINS[c].symbol;
export const toUnit = (c, amount) => BigInt(Math.round(Number(amount) * COINS[c].unit));
export const fromUnit = (c, n) => Number(n) / COINS[c].unit;
