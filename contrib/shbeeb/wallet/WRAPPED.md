# Wrapped SHBC on Base (wSHBC)

Status (2026-12-21): **live; a real wrap and unwrap were done.** Chain: **Base** (cheapest busy chain for small-coin
trading, MetaMask + Uniswap). Control: **automatic bridge for normal amounts, a 2-of-3 Safe for everything else.**

## What is built

**Live on Base since 2026-12-21.** Token `0x2d2b3Abb2B4B4Aa88CfE76b138aA002a29A98B4a` (block 73584906), owner Safe (2 of 3)
`0xc14bda104a4A2F52dd89e53f7a47Af86AA41b9e7`, minter `0xbf05f3BfA289F6eBeee2882553F0D8C9E0CBdfF2`, cold 2-of-3 SHBC address
`shb1qtq5p3fufsnkrujeykld0zj044j8pww65nrjwv5tq0celvjgz94qqsuqv44`. `dev/owner-key.mjs` makes a paper key;
`test/cold.multisig.test.js` shows how two keys spend the cold address. The desktop apps (0.2.0) wrap and unwrap too; they
have no browser extensions, so for MetaMask they open the web wallet.

| File | What |
|---|---|
| `contracts/WrappedShbc.sol` → `src/wshbcContract.js` | ERC-20, 8 decimals. Owner (the Safe) can do everything; the minter (bridge key) can mint at most `dailyLimit` per 24 h, within `cap`, once per deposit id, and may pause but not unpause. Anyone can `unwrap(amount, "shb1…")`. Two-step ownership. No proxy. |
| `src/bridge.js`, `src/bridge-server.js` | The bridge service: per-Base-address SHBC deposit addresses, mint after 30 confirmations, pays unwraps in batches (signed + saved before broadcast, resent never rebuilt), holds odd/big cases for the owners, moves hot SHBC above `HOT_MAX` to the cold 2-of-3 address, pauses the contract if wSHBC out + owed > SHBC held. API `/api/b/{info,deposit/<0x>,history/<0x>,activity}`. |
| `src/app.js` (wSHBC tab) | Contract address, network, **Add to MetaMask** (adds Base, then `wallet_watchAsset`), live backing, wrap (deposit address + QR, or "Wrap from this wallet"), unwrap (this wallet or MetaMask), history, how-to. Also reachable without a wallet from the welcome/unlock screen. New coins: `wshbc`, and `base` (ETH on Base, for gas). |
| `seed/shbeeb-front.py` | Proxies `/api/b/` to the bridge (127.0.0.1:8099); serves `/wallet/wshbc.svg` (token logo for MetaMask). |
| Tests | `test/wshbc.contract.test.js`, `test/bridge.integration.test.js` (regtest SHBC + ganache: wrap, no double mint, crash before broadcast, held cases, daily limit, cold move, reserve pause). `dev/bridge-dev.mjs` runs the whole stack for the wallet page. |

## Launch steps (each needs the owners; nobody else ever sees a key)

1. **Safe**: at app.safe.global create a Safe on Base with 3 owner addresses, threshold 2.
2. **Cold SHBC address**: each owner makes a key in their node (`getnewaddress` → `getaddressinfo` pubkey); then
   `createmultisig 2 '["pub1","pub2","pub3"]' bech32` → the `shb1q…` cold address. Keep the redeem script.
3. **Bridge** on the seed: `node bridge.mjs --init` (seed, back it up offline), `node bridge.mjs --addresses` → minter
   address. Send the minter ~0.002 ETH on Base (hundreds of mints).
4. **Deploy**: `DEPLOY_KEY=… WSHBC_OWNER=<Safe> WSHBC_MINTER=<minter> node scripts_deploy.mjs wshbc` (~$0.05 of ETH on
   Base). It prints the contract address and block.
5. Put the address in `DEFAULTS.contracts.wshbc` in src/app.js, rebuild, deploy the wallet; start the bridge with
   `WSHBC_CONTRACT`, `START_BLOCK`, `COLD_ADDRESS` (systemd unit like shbeeb-escrow).
6. Liquidity pool (below), then announce plainly that wSHBC is custodial.

## Two sources for every payout

The bridge must not trust one server's word for money.

* **SHBC deposits** are read from our own node through `seed/wallet_api.py` on the same machine (`SHBC_API`, default
  `http://127.0.0.1:8097`). On the main network the bridge doesn't start with any other machine's address.
* **Unwraps** are found through `BASE_RPC` and paid only after a second server of another company (`BASE_RPC_2`) shows the same
  burn: same transaction, contract, id, sender, amount and SHBC address, successful, `EVM_CONF` blocks deep, and within the
  contract's own count of unwraps on both. If they differ the unwrap is held (`held-mismatch`) and `/api/b/info` shows an alarm. If the second
  server is behind or down, unwraps wait and an alarm shows after 15 minutes.

To set up on the server:

1. Start the wallet API as a service of its own next to the node:
   `python3 wallet_api.py --rpcport 9732 --datadir ~/.shbeeb --chain main --listen 127.0.0.1:8097`.
2. In the bridge's unit set `SHBC_API=http://127.0.0.1:8097`, `BASE_RPC` and `BASE_RPC_2`; restart it after the wallet API.
3. Check `lastTick` and `alarm` in `/api/b/info`, then do one small wrap and one small unwrap.

---

The original plan follows; where it says Polygon, read Base, and the deposit flow is per-address (no OP_RETURN).

wSHBC is an ERC-20 on Polygon, backed 1:1 by real SHBC locked in a public SHBC address. Anyone can check the backing
at any time. Unlike the atomic swaps in [SWAPS.md](SWAPS.md), this is **custodial**: the keyholders of the reserve
can move the locked SHBC. Everything below is about making that trust small, visible and capped.

## Pieces

| Piece | What it is |
|---|---|
| **Reserve** | A 2-of-3 multisig SHBC address (P2WSH `multi(2,…)`). Any 2 of 3 keyholders must sign to move coins. Published on the coin site. |
| **wSHBC contract** | ERC-20, 8 decimals (1 wSHBC = 1 SHBC = 1e8 units). Only the mint authority can mint. Anyone can `burn(amount, shbcAddress)` to redeem. Has a supply cap and a pause switch. Small, standard, no upgrade proxy. |
| **Mint authority** | A Safe (multisig smart account) on Polygon, owned by the same 3 keyholders, 2-of-3. It alone can mint, pause, or raise the cap. |
| **Bridge watcher** | A service (on the Lightsail seed) that watches both chains, prepares mint and release transactions, and *proposes* them. It holds **no** keys that can move funds by itself. |
| **Reserve page** | `shbeebcoin.com/wshbc`: SHBC in the reserve (from the UTXO set) next to wSHBC total supply (from Polygon), every mint and redeem with links to both chains, and a red banner if supply ever exceeds the reserve. |

## Wrap (SHBC → wSHBC)

1. In the wallet, the user picks **Wrap**, enters an amount; the wallet sends SHBC to the reserve address with an
   `OP_RETURN "SHBW" 'W' polygonAddress:20` output naming where the wSHBC should go.
2. The watcher waits for **30 confirmations** (about 40–60 min). A few miners hold most SHBC hash power, so a short
   reorg could otherwise undo the deposit after wSHBC is minted.
3. The watcher proposes `mint(polygonAddress, amount − fee)` to the Safe; two keyholders approve; wSHBC arrives.
4. Deposits with no valid Polygon address, or above the per-deposit limit, are held and returned by hand.

## Unwrap (wSHBC → SHBC)

1. In the wallet (or any Polygon wallet), the user calls `burn(amount, "shb1…")`. The tokens are destroyed at once.
2. The watcher waits for Polygon finality, then builds a transaction paying the SHBC out of the reserve (as a PSBT).
3. Two keyholders sign; it is broadcast; the reserve page links the burn to the payout.

## Safety limits

- **Cap**: total supply starts at **50,000 wSHBC** (about $100 at today's estimate) and is raised only by the Safe.
- **Per-transaction limit** on wraps and unwraps, e.g. 10,000 SHBC; bigger ones are split or done by hand.
- **Pause**: the Safe can stop minting and burning if anything looks wrong (a deep SHBC reorg, a key concern).
- **Supply ≤ reserve, always**: the watcher refuses to propose a mint that would exceed it, and the page shows both.
- **Keys**: three keys on three separate devices, never on the server. Ideally three *different people*; one person
  holding all three only protects against a lost device, not against that person.
- **Fees**: a small flat fee per wrap/unwrap (e.g. 1 SHBC) to cover Polygon gas and SHBC fees. Shown before confirming.

## Trading

- A **wSHBC/USDC pool** on QuickSwap or Uniswap (Polygon). Someone has to put in both sides; the starting price is
  set by that deposit, so start near the wallet's estimate (currently ~$0.002) and let trading move it.
- No trading against our own pool to move the price, no fake volume. Liquidity is provided once and left alone.
- Once the pool has real volume, DEX trackers list it automatically, and it counts toward CoinGecko/CMC listing.

## Build order

1. Contract + tests (local chain), watcher + tests on SHBC regtest and a local Polygon fork: wrap, unwrap, reorg
   before 30 confirmations, cap reached, pause, supply-vs-reserve check.
2. Full run on **SHBC testnet + Polygon Amoy testnet** (free test POL), using test keys.
3. Wallet: show wSHBC on Polygon (the token wallet already supports any ERC-20), Wrap / Unwrap buttons.
4. Reserve page on the coin site.
5. Mainnet: deploy contract and Safe (a few cents to ~0.5 POL of gas), small cap, announce plainly that it is custodial.
6. Liquidity pool, then raise the cap slowly as real usage shows up.

## Open decisions (yours)

1. **Who holds the 3 keys?** Three people you trust is much stronger than three devices you own.
2. **Legal**: holding other people's coins and issuing a token against them may count as money transmission /
   custody where you live. Get a real answer before mainnet; this plan isn't legal advice.
3. **Fee** per wrap/unwrap, and the starting **cap**.
4. **Liquidity**: how much SHBC and USDC goes into the first pool, and whose.
5. **Automation**: fully manual approvals at first (slower, safest), or let one key auto-approve small amounts
   (faster, but that key then lives on a server).
