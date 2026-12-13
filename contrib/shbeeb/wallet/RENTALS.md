# GPU rentals

shbeebcoin.com/gpu-rental: sellers list a computer's GPU (and CPU); renters pay in SHBC, BTC, LTC or USDC (Polygon) and
the rig mines Shbeeb Coin to the renter's address for the hours paid for.

## Pieces

| Piece | Where | Does |
|---|---|---|
| `src/rentals.js` | escrow service (`escrow-server.js`, `/api/e/rent/...`) | rigs, rentals, metering, billing; payments and payouts go through the escrow's deposits and `_sweep` |
| `/api/worker` | Shbeeb pool (`pool/shbc_pool.py`) | share work for one address and worker-name prefix in a time window: the meter |
| `rig/shbeeb_rig.py` | seller's computer | set-up wizard + terminal dashboard; runs `gpu_miner.py` (GPU and/or `--device cpu`) |
| `rig/setup.sh`, `rig/setup.ps1` | served by shbeeb-front at `/rig/` | install the miner, the dashboard and the GPU libraries into `~/shbeeb-rig` |
| `/gpu-rental`, `/gpu-rental/rental?id=` | shbeeb-front | rig list, rent form, rental status; `/gpu-rental.js` posts to `/api/e/rent/rentals` |

## No commands, ever

The rig's agent checks in every 15 s (`POST /rent/agent`, `Authorization: Bearer shbr_<rig>_<secret>`) and gets back
only `{address, worker, mode}`. It checks both against strict patterns before restarting its miners with them. Nobody,
the server included, can make a rig run anything else. Renters never talk to the rig.

## Metering and billing

* Idle rigs mine to the seller's own SHBC address as worker `rig<id>g` / `rig<id>c`. The rig's speed (what renters see
  and what billing compares against) is the pool's share work from those workers over the last hour; a rig needs a
  measured speed and an agent check-in in the last 90 s to be listed.
* A rental: `funding` (pay within 60 min; the rig is held) → `running` (the deposit has `conf` confirmations; the rig
  mines to the renter as `r<rental>g` / `r<rental>c`) → `settling` (time up, stopped by the renter, or 30 min without a
  share) → `done` once paid out 2 min later.
* Seller's pay = price × (time run / time bought) × min(1, delivered / (0.9 × measured speed × time run)). Delivered is
  the pool's share work for the renter's address from the rental's workers. The rest goes back to the renter's refund
  address (SHBC: the mining address). The rental fee, 3% (`RENT_FEE_BPS`, separate from the 0.5% trading fee `FEE_BPS`), comes off the seller's pay,
  not refunds; it goes to the same fee addresses as trading fees.
* Coins sent to a closed rental's deposit go back to the refund address for 7 days.

## API (`/api/e`)

| | |
|---|---|
| `GET /rent/rigs` | listed rigs, enabled coins, fee |
| `POST /rent/rigs` | new rig `{name, addresses: {shbc, btc?, ltc?, usdcpol?}, prices: {coin: units per hour}, hardware}` → `{token, rig}` |
| `GET/POST /rent/rig` (rig token) | the rig with earnings / update name, addresses, prices, `listed` |
| `POST /rent/rig/remove` (rig token) | take the rig off the market |
| `POST /rent/agent` (rig token) | check-in `{stats: {gpu, cpu}}` → `{address, worker, mode, pool, rental, rig}` |
| `POST /rent/rentals` | `{rig, coin, hours, address, refund}` → rental with deposit and `token` |
| `GET /rent/rentals/<id>` | status, deposit, delivered work, bill, payouts |
| `POST /rent/rentals/<id>/stop` | `{token}`: cancel while funding, or end early while running |

Tests: `node --test test/rentals.integration.test.js` (two regtest chains, a fake pool meter).
