# Shbeeb Chain

Shbeeb Chain is a Bitcoin-style network (forked from Bitcoin Core v32.1) whose goal is
**mining that trains AI**. It has its own proof of work, **ShbeebHash**, built on the matrix math AI models run on,
so graphics cards do the mining. Later the same work becomes real training of the Shbeeb AI model. The coin is **SHBC**.

> Status: **main network live since 7 Dec 2026** (genesis `994dc3af…a104`), with a test network alongside it.
> ShbeebHash, the GPU miner and proof of training v2 are working (checkers must prove they replayed the work;
> lazy and griefing checkers go unpaid). Still missing: deposits and on-chain disputes against collusion, and
> checkpoints are hosted on the seed node. Not security-reviewed.

## Chain settings

| | Shbeeb Chain | Bitcoin |
|---|---|---|
| Block time | 2 minutes | 10 minutes |
| Difficulty adjustment | every block (ASERT, 2-hour half-life) | every 2016 blocks |
| Block reward | 10 SHBC, halving every 1,050,000 blocks (~4 years) | 50 BTC, halving every 210,000 |
| Total supply | 21,000,000 SHBC | 21,000,000 BTC |
| Soft forks | all active from block 1 (P2SH, SegWit, Taproot, CSV, CLTV) | activated over the years |
| Proof of work | ShbeebHash (matrix multiply, GPU) | SHA-256 (ASICs) |
| Minimum difficulty | about 4,096 guesses per block (`powLimit` 000fffff…, nBits 0x1f0fffff) | about 4.3 billion |
| Starting difficulty (main) | about 8.4 million guesses per block (genesis nBits 0x1e020000) | — |
| Genesis message | `Shbeeb Chain 06/Dec/2026 Bitcoin-style mining that trains AI` | The Times 03/Jan/2009… |

| Network | Flag | P2P port | RPC port | Address prefix | Network ID bytes |
|---|---|---|---|---|---|
| Main | (none) | 9733 | 9732 | `shb1…` / `S…` | d3 c8 c2 b1 |
| Test | `-testnet4` | 19733 | 19732 | `tshb1…` | d3 c8 c2 f4 |
| Regtest | `-regtest` | 19744 | 19743 | `shbrt1…` | d3 c8 c2 e2 |

The network ID bytes, ports and genesis blocks all differ from Bitcoin's, so Shbeeb nodes can never connect to
the Bitcoin network or confuse its blocks. Data lives in `~/Library/Application Support/Shbeeb` (macOS),
`~/.shbeeb` (Linux) or `%LOCALAPPDATA%\Shbeeb` (Windows), with config file `shbeeb.conf`.
Bitcoin's old testnet3 and signet slots are still in the code but have no seeds and are not used.

Genesis blocks were built with `contrib/shbeeb/mine_genesis.py` (checks itself against Bitcoin's genesis block)
and their nonces mined with `contrib/shbeeb/mine_genesis_shbeebhash.py`. On startup the node checks that its own
ShbeebHash of each genesis block matches the Python reference.

### Difficulty (ASERT)

Each block's target is `genesis_target × 2^((time_since_genesis_parent − 120 s × (height + 1)) / 7200 s)`,
computed with the integer aserti3-2d formula (16-bit fixed point, cubic 2^x approximation) and capped at
`powLimit`. Because it is anchored on genesis rather than the last block, errors never add up, and no
single bad timestamp can swing the target much: timestamps must still beat the median of the last 11 blocks
and be at most 2 hours ahead.

## Run a node on your devices

There is no central server: every device running `shbeebd` keeps its own copy of the chain and talks to the others
directly. Graphics-card mining (below) works on any device running a node.

**macOS** (built with the steps under *Build*): copy `shbeebd` and `shbeeb-cli` to `~/shbeeb-node/bin`, put this in
`~/Library/Application Support/Shbeeb/shbeeb.conf`, and run it at login with a LaunchAgent
(`~/Library/LaunchAgents/com.shbeeb.chain-node.plist`, `RunAtLoad` + `KeepAlive`):

```ini
testnet4=1
server=1

[testnet4]
listen=1
addnode=<another node's address>:19733
```

**Windows** (VS 2022 Build Tools with the C++ workload, which includes CMake and vcpkg). In a shell set up by
`vcvars64.bat`, with `VCPKG_ROOT` pointing at `...\BuildTools\VC\vcpkg`:

```bat
set VSCMD_SKIP_SENDTELEMETRY=1
cmake -B build -G "Visual Studio 17 2022" -A x64 "-DCMAKE_TOOLCHAIN_FILE=%VCPKG_ROOT%\scripts\buildsystems\vcpkg.cmake" ^
  -DVCPKG_TARGET_TRIPLET=x64-windows-static -DVCPKG_MANIFEST_NO_DEFAULT_FEATURES=ON -DVCPKG_MANIFEST_FEATURES=wallet ^
  -DBUILD_GUI=OFF -DWITH_ZMQ=OFF -DBUILD_TESTS=OFF -DBUILD_BENCH=OFF -DENABLE_IPC=OFF -DBUILD_FUZZ_BINARY=OFF ^
  -DBUILD_UTIL=OFF -DBUILD_TX=OFF -DBUILD_KERNEL_LIB=OFF
cmake --build build --config Release -j 8 --target bitcoind bitcoin-cli -- /nodeReuse:false
```

Programs land in `build\bin\Release` (`shbeebd.exe`, `shbeeb-cli.exe`); the config goes in
`%LOCALAPPDATA%\Shbeeb\shbeeb.conf`. A logon scheduled task can start it hidden. (VS 2022 needs the snapshot lists
removed from chainparams, already done here; the `vs2026` CMake preset is for Visual Studio 2026.)

**Finding each other:** there are no public seed nodes yet, so each node lists the others with `addnode`. Over
Tailscale this works between your own devices. For other people to join, at least one node needs a public address
with port 19733 open.

## ShbeebHash (proof of work)

Specification and reference code: [`contrib/shbeeb/shbeebhash.py`](contrib/shbeeb/shbeebhash.py). C++:
`src/primitives/shbeebhash.cpp`.

1. Two seeds from the 80-byte header: `seedA = SHA256d(header)` (changes with every nonce) and
   `seedB = SHA256d(header[0:76])` (fixed while mining one block).
2. Each seed is stretched (SplitMix64) into numbers from −64 to 63: **A** is 32×512 (like a layer's inputs),
   **B** is 512×512 (like a layer's weights).
3. **C = A × B**, exact integers. Values stay under 2²², so float32 GPU math is exact too.
4. `digest = SHA256(low byte of every C value)`, `pow hash = SHA256d(header ‖ digest)`, compared to the target.

Each guess is one 32×512×512 matrix multiply (8.4 million multiply-adds). Graphics cards and AI chips are built
for this. SHA-256 chips (Bitaxe, Bitcoin ASICs) can't run it, and ESP32 boards are far too weak. Checking a block
takes a node about 0.3 ms. The block ID is still `SHA256d(header)`; `getblockheader` also shows `powhash`.

Measured: NVIDIA L4 ≈ 263,000 guesses/s with the CUDA engine; RX 580 ≈ 65,000 guesses/s and Apple M4 GPU ≈ 70,000 with the OpenCL miner; Apple M4 CPU ≈ 27,000
(Apple CPUs have built-in matrix units), Ryzen 5 5500 CPU ≈ 8,000; node's built-in miner (C++, one thread) ≈ 3,500.

Later step: replace the random A and B with real Shbeeb AI model weights and training data, so the same
multiplies train the model.


## Build (macOS)

```bash
brew install cmake boost libevent pkgconf sqlite
cmake -B build -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTS=OFF -DBUILD_BENCH=OFF -DBUILD_GUI=OFF \
  -DENABLE_IPC=OFF -DWITH_ZMQ=OFF -DBUILD_FUZZ_BINARY=OFF -DBUILD_UTIL=OFF -DBUILD_TX=OFF -DBUILD_KERNEL_LIB=OFF
cmake --build build -j10
```

Programs: `build/bin/shbeebd` (node), `build/bin/shbeeb-cli` (commands), `build/bin/shbeeb-wallet`.

## Try it

```bash
contrib/shbeeb/local-testnet.sh
```

Starts two nodes on this machine, mines 110 test blocks, sends 5 SHBC between wallets and checks both nodes agree.

### GPU mining

```bash
pip install numpy torch pyopencl        # Windows with an AMD card: numpy pyopencl (torch optional)
contrib/shbeeb/gpu_miner.py --testnet4 --address <your tshb1… address>
```

Two engines, chosen automatically:

- **OpenCL** (`--device opencl`, the default when `pyopencl` finds a GPU): the whole of ShbeebHash runs on the card
  (`contrib/shbeeb/shbeebhash.cl`: seeds, tables, tiled matrix multiply, final SHA-256). Works on AMD, NVIDIA,
  Intel and Apple GPUs.
- **PyTorch** (`--device mps|cuda|dml|cpu`): the multiply runs on the card; on Windows DirectML (`dml`) the tables
  are made on the CPU because DirectML lacks 64-bit integer operations.

Either way the miner checks itself against the Python reference before mining (including nonces that wrap past
2³²), gets work with `getblocktemplate`, and sends blocks with `submitblock`. It reads the node's `.cookie` from
the Shbeeb data folder, or takes `--rpcuser/--rpcpassword`.

| Device | OpenCL / CUDA | PyTorch |
|---|---|---|
| NVIDIA L4 (Google Cloud) | ≈ 263,000 guesses/s (CUDA, batch 16384) | — |
| AMD Radeon RX 580 (Windows) | ≈ 65,000 guesses/s | ≈ 9,000 (DirectML) |
| Apple M4 GPU (MacBook Air) | ≈ 70,000 | ≈ 35,000 (`mps`) |

The RX 580's multiply runs at about 1.5 TFLOPS of its ~6, so a tuned kernel could go further.

## Roadmap

1. **Base chain** ✅ new parameters, genesis blocks, branding, local test network.
2. **ShbeebHash + GPU miner** ✅ own proof of work on matrix math; Python/PyTorch GPU miner.
3. **Nodes on your devices** ✅ Mac and Windows nodes running and mining the same test network over Tailscale.
   One-step installers ✅ (`contrib/shbeeb/install/`: `make-packages.sh` builds Mac and Windows zips; the installer
   runs the node as a login service, makes a wallet and prints the miner command). Linux installer ✅ (`install-linux.sh`, systemd,
   `--low-memory` for 1 GB servers). Seed node ✅: a miner-style node on a 1 GB Lightsail box at `16.58.177.144:80`
   (public port 80 forwarded to 19733, the only port open there), listed in `contrib/seeds/nodes_testnet4.txt` and
   built in as a fixed seed. A new node with no settings finds the network within about a minute, then learns other
   peers' addresses from it. More seeds = add reachable miners to that file and run `contrib/seeds/generate-seeds.py`.
   Port 80 there is shared: `contrib/shbeeb/seed/shbeeb-front.py` reads the first 4 bytes of each connection; the
   network ID goes to the node, anything else gets a status page (http://16.58.177.144/) with the installer
   downloads. Side effect: the node sees peers arriving through it as 127.0.0.1. OpenCL miner ✅ (RX 580 ≈ 65,000 guesses/s).
4. **Per-block difficulty (ASERT)** ✅ aserti3-2d (the Bitcoin Cash algorithm), every block, anchored on genesis,
   2-hour half-life: for every hour the chain runs ahead of (or behind) its 2-minute schedule, the target gets
   ~1.41× harder (or easier). When GPUs join or leave, block times settle within a few hours instead of days.
   The testnet keeps a rule allowing a min-difficulty block after 4 minutes with no block.
   Checked by `contrib/shbeeb/asert.py` (reference) and `contrib/shbeeb/asert_test.sh` (node vs reference on a
   regtest chain started with `-test=asert`).
5. **Training layer (proof of training)**. Step 1 ✅ exact, replayable training (`contrib/shbeeb/training/ptrain.py`):
   bit-identical results on Apple M4 CPU/GPU, Ryzen CPU and RX 580; slice replay catches skipped work. Step 2 ✅ v1 rules
   in consensus: training rounds, commit/verdict transactions, checks assigned by block hash, verified trainers paid
   25% of the subsidy in the next round's coinbases (`gettraininginfo`; `contrib/shbeeb/training/e2e_test.py`).
   Step 3 ✅ trainer app: `python trainer/shbeeb_trainer.py --testnet4` next to a node (in every installer package);
   checkpoints are shared through the seed node by fingerprint.
   The schedule runs itself: nodes measure each round's verified score, and when the model stops improving the
   network moves from pretraining to fine-tuning, then on to the next model (no vote, no developer key).
   Details in `contrib/shbeeb/training/DESIGN.md`. Still to build:
   - each epoch (60 blocks, ~2 h) the block hash picks the model version, data chunks and seeds;
   - GPU trainers lock a deposit, train, and commit fingerprints of their update and checkpoints;
   - checkers chosen by a later block hash replay random sections and test the model improved; anyone can
     challenge a wrong verdict and win the cheater's deposit;
   - accepted updates are merged with exact integer math so every training node gets the same model;
   - the block reward is split by rule between block miners, trainers and checkers.
6. **Peer-to-peer model sharing** ✅ nodes fetch the training text and every current checkpoint from each other, checked against the fingerprints on chain — no central file server. Still to do: split big models into shards spread across nodes.
7. **Shbeeb 3B** trained by the network.
8. **Wallets in the Shbeeb AI apps** and **buying Shbeeb AI credits with SHBC**.
9. **Main network launch** ✅ 7 Dec 2026. The genesis block was re-mined at launch time (nTime 1796603400,
   nonce 15450220) so nodes don't think they're still syncing, and at a starting difficulty of ~8.4M guesses
   per block (nBits 0x1e020000) instead of `powLimit`: ASERT is anchored on genesis, and starting at the floor
   would have let the first GPUs mine hundreds of blocks in minutes. ASERT lowers it from there if the network
   is slower. Seed node `16.58.177.144:80` is built in (`contrib/seeds/nodes_main.txt`); installers now join
   the main network by default (`--testnet` / `-Testnet` for the test network). Still to do: a security review.

Merge-mining with Bitcoin (AuxPoW) was built and then removed, because it brings in SHA-256 ASICs. It's in the git
history (commit ea9609e).

Bitcoin Core's original README, license (MIT) and documentation are kept unchanged.
