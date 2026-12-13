# Shbeeb escrow trades

A second way to trade, next to the atomic swaps in SWAPS.md: the coin site holds both sides' coins for a moment,
so nobody has to keep a wallet open. The server is trusted with the coins while a trade is open; atomic swaps stay
available for people who don't want that.

## The trade

Any two coins the escrow has a vault for trade against each other (`src/coins.js`, `src/escrowVaults.js`): SHBC, BTC, LTC,
DOGE, BCH, ETH, BNB, POL, SOL, TRX, USDC (Ethereum, Polygon) and USDT (Ethereum, TRON). Orders fill whole. Each pair is a
market `base/quote` (`ltc/btc`, `shbc/usdttrx`, ...); an order giving the base coin is an ask, one giving the quote coin a bid.

1. **Post an order.** The maker says what they sell and want (e.g. 2,500 SHBC for 0.19 LTC) and gives two
   addresses: where to pay them, and where to send their coins back. The server answers with a fresh deposit
   address (one per order). The maker's wallet sends the coins there. Once the deposit has enough confirmations
   the order is listed.
2. **Take it.** The taker gives their two addresses and gets a fresh deposit address for the other coin, reserved
   for them for 60 minutes. Their wallet pays it.
3. **Done.** When the taker's deposit is confirmed, the server sends the maker's coins to the taker and the
   taker's coins to the maker, in one pass. Each payout pays its own network fee.
4. **Cancel / time out.** The maker can cancel an order that nobody is paying for right now: the deposit goes
   back to their refund address. A take that isn't fully paid within 60 minutes is refunded and the order goes
   back on the list. Orders expire after the time the maker chose and are refunded. Anything sent to a deposit
   address late, twice or too much is sent back to that person's refund address.

Confirmations before the server acts: SHBC 3, BTC 1, LTC 2, DOGE 6, BCH 2, ETH 5, BNB 15, POL 64, Solana finalized,
TRON solidified.

## Fees and gas

**Trading fee.** `FEE_BPS` (hundredths of a percent; 50 = 0.5%) is taken from what each side of a trade receives and
sent where `FEE_ADDRESSES` says for that coin: an address, `"gas"`, or for UTXO coins a split such as
`[{"to":"bc1…","share":50},{"to":"gas","share":50}]`. `"gas"` is the chain's gas station for ETH, POL and TRX (fees
refill it directly) and otherwise the escrow's gas fund (deposit index 2,000,000,000 of that coin, never used by an
order). `node escrow.mjs funds` lists what each fund holds; `node escrow.mjs withdraw <coin> <to> [amount]` sends it out
(for example to swap it into ETH or TRX for the stations). Refunds carry no fee. On UTXO
coins the fee is one more output of the payout; elsewhere it is its own transfer, sent only when it is worth more than
about three times what sending it costs (otherwise the payee keeps it). `/coins` shows each coin's rate, every order
shows `fee_bps` for maker and taker, and `GET /api/e/fees` totals what has been paid out.

UTXO coins, ETH, BNB, POL, SOL and TRX payouts pay their network fee out of the amount paid (TRX keeps 0.3 TRX back,
plus 1.1 TRX when the receiving address has never been used, which TRON charges to activate it). Token payouts (USDC,
USDT) need gas in the chain's own coin at the deposit address: the escrow's **gas station** (one address per chain,
shown in `/api/e/reserves` as `station`) sends it first, then the token transfer goes out. The operator keeps the
stations funded with a little ETH, POL and TRX. Token payouts carry a flat fee to cover that gas (3 USDC/USDT on
Ethereum and TRON, 0.05 USDC on Polygon). With a fee address set it goes there with the trading fee, so the
operator is paid back in the token and refills the station from that; without one it stays at the deposit address.
TRON gas is sized from the chain's current energy price, so almost no TRX is left behind.

A payout is a list of signed transactions written to disk before broadcast. Each is followed until final; one that
falls out of the network is signed again on its own (EVM: same nonce, higher gas price; Solana and TRON: only after
the old copy expired), never the whole payout, so a payout can't be sent twice. A transaction that fails on chain marks
the payout `stuck` for the operator.

## API keys (automatic trading)

`POST /api/e/keys {label, addresses: {coin: address}}` answers with a key `shbk_<id>_<secret>` (stored as a hash). Sent
as `Authorization: Bearer <key>`, it fills in payout/refund addresses, lets the key cancel its own orders without the
token, lists its orders and takes (`/me`), and allows 600 requests an hour (30 without). A key can't move coins: the
bot pays each deposit itself. The wallet creates keys under Settings → API keys.

## Safety

- Every deposit address is used once. Its key is derived from the server's escrow seed (segwit coins
  `m/84'/<type>'/0'/0/<n>`, DOGE/BCH `m/44'/<type>'/0'/0/<n>`, EVM `m/44'/60'/<coin account>'/0/<n>`, TRON
  `m/44'/195'/<0|1>'/0/<n>`, Solana `m/44'/501'/<1000+n>'/0'`), so a payout can only spend that order's or take's coins.
- Payouts are written to the database (signed transaction and all) before they are broadcast, and resent after a
  restart, so a crash can't pay anyone twice.
- Limits per order keep the amount at risk small (`src/coins.js`: e.g. 20,000 SHBC, 0.01 BTC, 2 LTC, 0.5 ETH, 1,000 USDT).
- `/api/e/reserves` shows, per coin, what the escrow holds and what it owes, so anyone can check it is all there.
- The escrow seed lives only on the server (file mode 600, its own user). Whoever controls the server controls
  the coins in open orders; that is the trade-off for not keeping a wallet open.
- Each order and take has a secret token (kept by the wallet that made it) needed to cancel it.

## API (`/api/e/`, served by the escrow service behind shbeeb-front)

| | |
|---|---|
| `GET /api/e/coins` | coins traded: unit, min, max, confirmations, token fee |
| `GET /api/e/markets` | markets with open orders, best bid and ask |
| `GET /api/e/book?market=ltc/btc` | asks (cheapest first) and bids (highest first) |
| `GET /api/e/orders[?market=]` | open orders |
| `GET /api/e/trades?market=ltc/btc[&limit=]` | filled trades, newest first: price, base and quote amounts, taker side (`buy`/`sell`), time |
| `GET /api/e/ticker?market=ltc/btc` | 24 hours: last price, change %, high, low, volume (base and quote units), trade count, best bid and ask |
| `POST /api/e/orders` | `{give, give_amount, get, get_amount, hours, payout?, refund?}` → order with deposit address and token |
| `GET /api/e/orders/<id>` | one order, its take and payouts |
| `POST /api/e/orders/<id>/cancel` | `{token}` or the order's API key |
| `POST /api/e/orders/<id>/take` | `{payout?, refund?}` → take with deposit address, amount, deadline and token |
| `GET /api/e/takes/<id>` | one take |
| `POST /api/e/keys` | `{label, addresses}` → API key |
| `GET /api/e/me`, `POST /api/e/me/addresses`, `POST /api/e/me/revoke` | with a key |
| `GET /api/e/reserves` | per coin: held, owed, gas station address |

Amounts are integers in each coin's unit: satoshis (SHBC, BTC, LTC, DOGE, BCH), gwei (ETH, BNB, POL), lamports (SOL),
sun (TRX), 6-decimal units (USDC, USDT). The first version's SHBC-only form `{side, coin, shbc, other}` still works
(side 0 sells SHBC for `coin`), and orders with SHBC in them still carry those fields.
