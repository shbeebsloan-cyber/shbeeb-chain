# Shbeeb Chain

Shbeeb Chain is a Bitcoin-style network (forked from Bitcoin Core v32.1) whose long-term goal is
**mining that trains AI**: SHA-256 proof of work secures the chain exactly like Bitcoin, and a second kind of
mining (GPU training of the Shbeeb 3B model) is paid by the chain's own rules. The coin is **SHBC**.

> Status: **experimental test network.** The base chain and merge-mining (node side) are done. Shbeeb Pool
> doesn't send merge-mining work yet, and the training layer isn't built. Don't treat SHBC as having value.

## Chain settings

| | Shbeeb Chain | Bitcoin |
|---|---|---|
| Block time | 2 minutes | 10 minutes |
| Difficulty adjustment | daily (every 720 blocks), with timewarp fix (BIP94) | every 2016 blocks |
| Block reward | 10 SHBC, halving every 1,050,000 blocks (~4 years) | 50 BTC, halving every 210,000 |
| Total supply | 21,000,000 SHBC | 21,000,000 BTC |
| Soft forks | all active from block 1 (P2SH, SegWit, Taproot, CSV, CLTV) | activated over the years |
| Minimum difficulty | 1/4096 of Bitcoin's (so a new network can start with a few miners) | 1 |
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

Genesis blocks were mined with `contrib/shbeeb/mine_genesis.py`, which checks itself against Bitcoin's own
genesis block before mining.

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
contrib/shbeeb/merge_mining_test.py
```

`local-testnet.sh` starts two nodes on this machine, mines 110 test blocks, sends 5 SHBC between wallets and checks
both nodes agree. `merge_mining_test.py` acts like a Bitcoin pool: it merge-mines 3 blocks through a fake Bitcoin
parent block, checks the second node downloads them, and checks that unsolved or mismatched proofs are rejected.

## Merge-mining (AuxPoW)

Ported from Namecoin's `auxpow` branch (the same system Namecoin, Dogecoin and others use with Bitcoin/Litecoin pools).
A Bitcoin pool puts the Shbeeb block hash in its Bitcoin coinbase (`fabe6d6d` + hash + merkle size + nonce). Whenever a
miner's share meets Shbeeb's difficulty, the pool sends the Bitcoin block header and coinbase as proof, so the same
hashing secures both chains.

| | |
|---|---|
| Chain ID | 83 (`0x53`, "S"). Each merge-mined chain needs a different ID; Namecoin is 1. |
| Allowed from | block 1, on every network |
| Block version | base 4, chain ID in the top 16 bits, bit 8 set for merge-mined blocks (e.g. `0x530104`) |
| Normal mining | still allowed, so a solo SHA-256 miner can mine SHBC directly |
| RPC | `createauxblock <address>` → `{hash, chainid, bits, _target, height, …}`; `submitauxblock <hash> <auxpow hex>` |

Not ported from Namecoin: its upgrade history (P2SH/Taproot activation heights), the wallet `getauxblock` command,
and legacy-address defaults. Header messages use a size limit (32 MiB per message) because merge-mined headers are
bigger than 80 bytes.

## Roadmap

1. **Base chain** ✅ new parameters, genesis blocks, branding, local test network.
2. **Merge-mining with Bitcoin (AuxPoW)** ✅ node side done; next, teach Shbeeb Pool to send it. So Shbeeb Pool miners (Bitaxe, StarMiner, any SHA-256 ASIC) mine SHBC
   alongside BTC at no extra cost, making the chain far harder to attack. Port Namecoin's `auxpow` module.
   Until this lands, the chain must stay a test network: a small SHA-256 chain on its own can be taken over by
   renting hashpower.
3. **Per-block difficulty (ASERT)** so block times stay steady when miners come and go.
4. **Training layer (proof of training)** written into consensus:
   - each epoch (60 blocks, ~2 h) the block hash picks the model version, data chunks and seeds;
   - GPU trainers lock a deposit, train, and commit fingerprints of their update and checkpoints;
   - checkers chosen by a later block hash replay random sections and test the model improved; anyone can
     challenge a wrong verdict and win the cheater's deposit;
   - accepted updates are merged with exact integer math so every training node gets the same model, and its
     fingerprint must match in the next epoch's first block;
   - the block reward is split by rule between block miners, trainers and checkers.
5. **Peer-to-peer model sharing** (BitTorrent-style, fingerprints on chain) — no central file server.
6. **Shbeeb 3B** (~3B parameters, from scratch, ~60B tokens first target) trained by the network.
7. **Wallets in the Shbeeb AI apps** and **buying Shbeeb AI credits with SHBC**.
8. Security review before any public launch.

Bitcoin Core's original README, license (MIT) and documentation are kept unchanged.
