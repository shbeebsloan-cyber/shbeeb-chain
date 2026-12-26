# Shbeeb Wallet and peer-to-peer swaps

One wallet (`web/`, also wrapped as the desktop app) holds keys for SHBC, BTC, ETH, BNB, TRON and SOL from one
12-word recovery phrase, kept encrypted on the user's device. The exchange is **atomic swaps**: no operator holds
anyone's coins, there is no escrow and no fiat. Either both sides of a trade happen or both get their coins back.

## Keys (BIP39 phrase → BIP32/SLIP-10)

| Coin | Path | Address |
|---|---|---|
| SHBC | m/84'/9733'/0'/0/i | bech32 `shb1…` (regtest `shbrt1…`), P2WPKH |
| BTC | m/84'/0'/0'/0/i | bech32 `bc1…`, P2WPKH |
| ETH, BNB | m/44'/60'/0'/0/0 | same 0x address on both chains |
| TRON | m/44'/195'/0'/0/0 | base58 `T…` |
| SOL | m/44'/501'/0'/0' (ed25519, SLIP-10) | base58 public key |

The phrase is encrypted with the user's password (scrypt N=2^17 → AES-256-GCM) and stored in the browser
(localStorage) or the desktop app's data folder. It never leaves the device.

## Offer book (on the Shbeeb chain)

Offers are Shbeeb transactions whose output 0 is `OP_RETURN "SHBX" 01 …`, so every node and the explorer can list
them and nobody runs an order-book server. Amounts: SHBC and BTC in satoshis, ETH and BNB in gwei, TRX in sun,
SOL in lamports (all u64, little-endian).

Chains: 1 BTC, 2 ETH, 3 BNB, 4 TRON, 5 SOL.

| Message | Body after `"SHBX" 01` |
|---|---|
| Offer | `'O'` side:u8 (0 maker sells SHBC, 1 maker buys SHBC) chain:u8 shbc:u64 other:u64 expires:u32 (unix time) maker_shbc_pubkey:33 maker_other_len:u8 maker_other (BTC: 33-byte pubkey; ETH/BNB/TRON: 20-byte address; SOL: 32-byte pubkey) |
| Take | `'T'` offer_txid:32 hash:32 (SHA256 of the taker's secret) locktime:u32 taker_shbc_pubkey:33 taker_other_len:u8 taker_other lock_ref_len:u8 lock_ref (the taker's lock on the other chain: BTC txid, EVM/TRON swap id, SOL swap account; empty when the taker pays SHBC, since the lock is this transaction's output 1) |
| Fill | `'F'` offer_txid:32 take_txid:32 locktime:u32 (the maker's lock; when the maker pays SHBC it is this transaction's output 1) |

An offer transaction's output 1 is the **offer ticket** (at least 1,000 sats) to the maker's own address. The offer
is open while that output is unspent and `expires` is in the future. The maker cancels by spending it, and the
maker's Fill always spends it, so a filled offer disappears from every book.

## The swap

The **taker locks first** and holds the secret; the maker only commits after seeing the taker's coins locked.

1. Maker posts an Offer. Their wallet must stay open to answer takes (it does this by itself).
2. Taker picks a 32-byte secret `s`, `H = SHA256(s)`, and locks what they pay with a **long** timeout `T1 = now + 24 h`:
   on Shbeeb, the Take transaction's output 1 is the HTLC; on another chain the taker locks there, then posts the
   Take with its reference.
3. Maker's wallet checks the first valid Take for its offer: the taker's lock exists, pays the right amount to the
   maker under hash `H`, and expires no earlier than 16 hours from now. It then locks its side with a **short**
   timeout `T2 = now + 8 h` and posts the Fill (spending the offer ticket).
4. Taker's wallet sees the maker's lock and claims it, which reveals `s` on that chain.
5. Maker's wallet reads `s` from the taker's claim and claims the taker's lock before `T1`.
6. If anything stops: the maker's lock refunds after `T2`, the taker's after `T1`. Nobody can lose coins they locked
   except by not being online to claim in time (step 5 has a 16+ hour window).

Both wallets act on a lock only once it is deep enough: 30 blocks for SHBC (about an hour), 1 for BTC, 2 for LTC. The timeouts
leave room for that even when SHBC blocks take three times as long as normal: the maker may answer up to 8 hours after the
take, and the taker then has 6 hours to see 30 blocks and claim (it never claims in the last 2 hours before `T2`). If blocks
are slower still, nobody shows the secret and both sides get their coins back (`test/swap.timing.test.js`).

Takes after the first valid one get no Fill; those takers refund after `T1`. The wallet refuses to take an offer
that already has a pending Take in the chain or mempool.

## Locks

**SHBC and BTC**: P2WSH of

    OP_IF OP_SIZE 32 OP_EQUALVERIFY OP_SHA256 <H> OP_EQUALVERIFY <claim_pubkey>
    OP_ELSE <T> OP_CHECKLOCKTIMEVERIFY OP_DROP <refund_pubkey> OP_ENDIF OP_CHECKSIG

with `T` a unix time (compared with median time past). Claim witness: `<sig> <s> 1 <script>`; refund: `<sig> 0 <script>`
with `nLockTime = T`. The lock address is fixed by (H, claim, refund, T), so each side can find the other's lock by
watching that address.

**ETH, BNB, TRON**: `contracts/ShbeebSwap.sol`, one contract per chain, native coin only:
`lock(hash, recipient, timelock)` (payable), `claim(id, secret)` (anyone may call; pays the recipient and stores
the secret), `refund(id)` (after `timelock`, pays the sender); `id = sha256(hash, sender, recipient, amount, timelock)`.

**SOL**: `programs/shbeeb-swap`, the same three instructions on a program-derived account.

## Wallet app and deployment

- `npm run build` bundles `src/app.js` into `web/wallet.js`. The coin site serves `web/` at `/wallet/` (shbeeb-front
  `--wallet <dir>`) and this API at `/api/w/`. `desktop/` wraps the same page in Electron for Mac and Windows
  (`npm run build:mac`, `npm run build:win` in `desktop/`).
- `dev/devserver.mjs` runs two private regtest chains, a market bot and the page, for trying swaps without real coins:
  open `http://127.0.0.1:4610/?network=regtest&shbcApi=http://127.0.0.1:29903&btcApi=http://127.0.0.1:29913`.
- ETH, BNB and TRX markets open once ShbeebSwap is deployed on that chain (`scripts_deploy.mjs`, run by whoever pays
  the gas; the contract has no owner) and its address is set in `DEFAULTS.contracts` (src/app.js) or in Settings.
- SOL swaps need a Solana program (not written yet); SOL balances and sends work.
