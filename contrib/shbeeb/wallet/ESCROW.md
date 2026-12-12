# Shbeeb escrow trades

A second way to trade, next to the atomic swaps in SWAPS.md: the coin site holds both sides' coins for a moment,
so nobody has to keep a wallet open. The server is trusted with the coins while a trade is open; atomic swaps stay
available for people who don't want that.

## The trade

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

Confirmations before the server acts: SHBC 3, LTC 2, BTC 1 (the same as swaps).

## Safety

- Every deposit address is used once. Its key is derived from the server's escrow seed
  (`m/84'/<coin>'/0'/0/<n>`), so a payout can only spend that order's or that take's coins.
- Payouts are written to the database (signed transaction and all) before they are broadcast, and resent after a
  restart, so a crash can't pay anyone twice.
- Limits per order keep the amount at risk small (default: 20,000 SHBC, 2 LTC, 0.01 BTC).
- `/api/e/reserves` shows, per coin, what the escrow holds and what it owes, so anyone can check it is all there.
- The escrow seed lives only on the server (file mode 600, its own user). Whoever controls the server controls
  the coins in open orders; that is the trade-off for not keeping a wallet open.
- Each order and take has a secret token (kept by the wallet that made it) needed to cancel it.

## API (`/api/e/`, served by the escrow service behind shbeeb-front)

| | |
|---|---|
| `GET /api/e/orders` | open orders |
| `POST /api/e/orders` | `{side, coin, shbc, other, hours, payout, refund}` → order with deposit address and token |
| `GET /api/e/orders/<id>` | one order, its take and payouts |
| `POST /api/e/orders/<id>/cancel` | `{token}` |
| `POST /api/e/orders/<id>/take` | `{payout, refund}` → take with deposit address, amount, deadline and token |
| `GET /api/e/takes/<id>` | one take |
| `GET /api/e/reserves` | per coin: held, owed |

`side` 0: the maker sells SHBC for `coin`; 1: the maker buys SHBC with `coin`. Amounts are in satoshis.
Coins: `btc`, `ltc`.
