# Shbeeb Chain (SHBC)

[![Shbeeb Coin: GPU mining that trains an open AI model](contrib/shbeeb/seed/brand/og.png)](https://shbeebcoin.com)

**A Bitcoin Core fork where GPU mining trains an AI model.**

> **[v0.2.8](https://github.com/shbeebsloan-cyber/shbeeb-chain/releases/tag/v0.2.8) is mandatory: update before block 18,600 (around 31 December 2026).**
> It returns round 204's deposits at that block and keeps trainers from missing their checks.
> Nodes on older versions will fall off the network at block 18,600. Pool miners don't need to do anything.
>
> [v0.2.10](https://github.com/shbeebsloan-cyber/shbeeb-chain/releases/tag/v0.2.10) (recommended, includes v0.2.8 and v0.2.9) makes nodes use much less processor time.

- **Proof of work: ShbeebHash.** It's built on matrix multiplication, the math AI models run on, so graphics cards
  mine it (OpenCL on AMD, NVIDIA and Apple).
- **Proof of training.** Every 60 blocks, trainers train a shared small language model on a fixed text. Randomly
  chosen checkers replay slices of the work, and accepted trainers earn 25% of the next round's block rewards.
  From block 3,600, every accepted trainer's work is averaged into the next model; once the byte
  models stop improving, the network moves on to transformers (tok-t1, ~17M weights, then tok-t2, ~126M, then tok-t3, ~319M).
  The [AI page](https://shbeebcoin.com/training) shows which model is training now.
- **Bitcoin's rules otherwise:** 21,000,000 max supply, 10 SHBC block reward halving every 1,050,000 blocks,
  2-minute blocks with ASERT difficulty, and SegWit and Taproot from block 1.

The main network has been live since 7 December 2026. There was no premine and no sale; the developer's own machines
mined the first blocks while the network was being brought up.

> **Experimental software, not security-reviewed.** Don't put money in that you can't afford to lose.

## Get started
- **Download:** see [Releases](../../releases) for Windows, macOS (Apple Silicon) and Linux packages, each with a node,
  GPU miner and trainer.
- **Mining guide:** https://shbeebcoin.com/mine (copy-paste steps for each OS)
- **Turbo miner for NVIDIA RTX 30/40/50 series:** [shbeeb-turbo-miner](https://github.com/shbeebsloan-cyber/shbeeb-turbo-miner)
  (int8 tensor cores, about 9-12x the standard miner on those cards; Linux tested, Windows beta)
- **Explorer and status:** https://shbeebcoin.com/
- **Pool:** https://shbeebpool.com/coin/
- **Discord:** https://discord.gg/hmAFEsrgeq (mining, training and wallet help, live blocks)
- **X:** https://x.com/shbeeb_coin
- **Bitcointalk:** https://bitcointalk.org/index.php?topic=5602609.0 ([ANN] thread: questions and updates)
- **Models on Hugging Face:** [the network's model](https://huggingface.co/shbeebAI/shbeeb-network-model) (trained
  by proof of training) and [Shbeeb 600M Chat](https://huggingface.co/shbeebAI/shbeeb-600m-chat) (a separate chat model
  trained from scratch on a cloud GPU)

## Docs
- [SHBEEB.md](SHBEEB.md): chain settings, ports, running a node, building, mining
- [contrib/shbeeb/training/DESIGN.md](contrib/shbeeb/training/DESIGN.md): how proof of training works, and its known gaps
- [contrib/shbeeb/wallet/SWAPS.md](contrib/shbeeb/wallet/SWAPS.md): the wallet's atomic-swap exchange

## Credit
Shbeeb Chain is built on [Bitcoin Core](https://github.com/bitcoin/bitcoin) v32.1 (MIT licence; see [COPYING](COPYING)).
Bitcoin Core's original README is in [doc/README-bitcoin-core.md](doc/README-bitcoin-core.md).
