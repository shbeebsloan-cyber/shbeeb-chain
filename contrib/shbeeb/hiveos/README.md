# Shbeeb Coin (SHBC) on HiveOS

A HiveOS "custom miner" package for ShbeebHash. It runs one miner per graphics card and reports speed,
accepted/rejected shares, temperatures and fans to the HiveOS dashboard.

## Flight sheet

In HiveOS: **Flight Sheets → Create**, then:

| Field | Value |
|---|---|
| Coin | `SHBC` (type it; add it if HiveOS asks) |
| Wallet | your SHBC address (`shb1…`); make one at https://shbeebcoin.com/wallet/ |
| Pool | **Configure in miner** |
| Miner | **Custom** → **Setup Miner Config** |

In **Setup Miner Config**:

| Field | Value |
|---|---|
| Miner name | `shbeeb` (filled in automatically from the URL) |
| Installation URL | `https://github.com/shbeebsloan-cyber/shbeeb-chain/releases/download/hiveos-1.0/shbeeb-1.0.tar.gz` |
| Hash algorithm | `shbeebhash` |
| Wallet and worker template | `%WAL%.%WORKER_NAME%` |
| Pool URL | `https://shbeebpool.com/coin` |
| Pass | `public` (share every block the pool finds, steady payouts) or `solo` (keep the whole block when you find one) |
| Extra config arguments | leave empty, or see below |

Apply the flight sheet to your rig. The first start takes a minute or two while the miner sets up Python
(numpy and pyopencl); after that it starts in seconds.

## Extra config arguments

| Option | Use |
|---|---|
| `--gpus 0,2` | mine only on these cards (OpenCL numbering; default: every card) |
| `--device cuda` | NVIDIA: use CUDA instead of OpenCL (faster on recent NVIDIA cards; installs CuPy on first start) |
| `--batch 8192` | nonces per GPU call; bigger can be faster on big cards |
| `--platform AMD` | use only this OpenCL platform when a rig has several |

## Checking it

- The HiveOS dashboard shows each card's speed in H/s.
- Miner log: `miner log` in the HiveOS shell, or `/var/log/miner/shbeeb/shbeeb.log`.
- Your workers appear as `<rig name>g0`, `<rig name>g1`, … on https://shbeebpool.com/coin/ (search your address).

## Building the package

    ./build.sh      # writes dist/shbeeb-<version>.tar.gz and prints its SHA-256

Shbeeb Coin is experimental and not security-audited.
