# Shbeeb Coin for Hive OS · 1.2

This custom miner runs ShbeebHash v1 on one or more GPUs. It uses the Shbeeb HTTP pool API.
Each GPU checks its results against the reference implementation before requesting work.

## Install through Hive OS

Use this direct Installation URL in the custom miner configuration.

```text
https://github.com/shbeebsloan-cyber/shbeeb-chain/releases/download/hiveos-1.2/shbeeb-1.2.tar.gz
```

Hive OS downloads the miner when you apply the flight sheet. Existing rigs can update
by replacing the previous installation URL. The miner package requires a running OS.

## Flight sheet

Create a flight sheet, choose **Configure in miner** for the pool and **Custom** for the miner.
Open **Setup Miner Config** and enter these values.

| Field | Value |
|---|---|
| Coin | SHBC |
| Wallet | Your public SHBC receiving address, usually starting with `shb1` |
| Miner name | `shbeeb` |
| Hash algorithm | `shbeebhash` |
| Wallet and worker template | `%WAL%.%WORKER_NAME%` |
| Pool URL | `https://shbeebpool.com/coin` |
| Pass | `public` for shared mining or `solo` for pool solo mode |
| Extra config arguments | Leave blank for automatic tuning |

Save and apply the sheet. The first start needs Python 3, network access for Python packages,
and working GPU drivers. The launcher can install python3-venv if needed. Check `miner log`
for the self-test and speed reports. Allow at least 15 seconds after the first job for stats.
Workers appear as rigg0, rigg1, etc. Long names are shortened to keep the GPU suffix.
The dashboard reports H/s, accepted and rejected shares, and available PCI-matched sensors.

## Tested configuration

On an RTX 3060 in an Ubuntu 24.04 container, `--device cuda --gpus 0` passed
the reference check and returned 180 accepted shares with zero rejects across two
local test-pool runs. The faster run averaged 2.10 MH/s over 15 seconds.
The test used Python 3.12, cupy-cuda12x, nvidia-cuda-runtime-cu12 and
nvidia-cuda-nvrtc-cu12. The last two packages may be needed in the miner venv
if the CUDA runtime or compiler is missing. The Hive OS configuration, launch and
stats scripts were exercised. Full Hive OS dashboard integration and AMD hardware
remain unverified. This is a community custom miner.

## Performance

Leave extra arguments blank to benchmark each GPU at startup. Each worker tests batch sizes
using three timed samples per size and picks the highest median throughput. The log shows
the rates and the winning batch. Tuning runs again after each restart. Pool reports include
network time and can be lower than the startup benchmark.

Auto mode uses OpenCL discovery. On all-NVIDIA rigs with matching CUDA and OpenCL device
counts it tries CUDA first. On compute capability 8.0+ it tries the bundled INT8 Turbo
kernel, checks hashes across chunk boundaries and falls back to standard CUDA on failure.
Auto mode can fall back to OpenCL. For CUDA-only systems, explicitly use `--device cuda`.
Mixed rigs and explicit GPU filters use OpenCL by default. No clock or power settings change.

For easy jobs the miner collects multiple winning nonces from one GPU pass. To compare
both search methods on fixed offline work, run `python compare.py` in the source directory
with the test environment active. Performance varies with hardware and share difficulty.

## Optional arguments

- `--gpus 0,2` selects only GPUs 0 and 2 in the chosen backend.
- `--platform AMD` filters OpenCL platforms before numbering the GPUs.
- `--device cuda` uses CuPy and requires a CUDA 12 compatible NVIDIA environment.
- `--batch 8192` disables tuning and fixes nonces per GPU call. Use a multiple of four. Reduce it if memory runs low.

Use an HTTP(S) pool base URL. Stratum endpoints are unsupported. Only the first pool URL is used.
The pool validates the full wallet address. Never enter a seed phrase or private key.

## Build and test from the chain repository

Run `./build.sh` in contrib/shbeeb/hiveos. With a Python virtual environment containing
numpy and pyopencl active, run `python test_gpu.py` on an OpenCL GPU. The test sends synthetic
work to the packaged miner over loopback, validates shares and checks shutdown. Three argument
errors at the start are expected validation tests. No live pool or wallet is needed.
