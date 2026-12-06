# Shbeeb proof of training

Goal: part of every block reward pays for useful AI training, and nobody can get paid for training they didn't
do. Block proof of work stays ShbeebHash, so the chain is secure even if training is quiet. Training adds a second,
checked way to earn.

## Status

| Piece | State |
|---|---|
| Exact, replayable training (`ptrain.py`) | ✅ built. Integer training; matrix multiplies on any GPU in float32, exact because partial sums stay below 2²⁴. Same fingerprints on Apple M4 CPU and GPU, Ryzen CPU and RX 580 (DirectML). A checker replays a slice and matches; skipping work is caught. Small byte-level model learns (8 → ~2.2 bits/byte in 8,000 steps). |
| Epoch schedule from block hashes | design below |
| On-chain commitments, deposits, verdicts, payouts | design below, not built |
| Peer-to-peer model and data sharing | design below, not built |
| Real model (Shbeeb 3B) in exact integer form | not built; `ptrain.py` is the small protocol model |

## Why exact training

Normal GPU training differs slightly between cards (float rounding order), so a checker can't tell honest noise
from cheating. Here every stored number is an integer; requantization uses integer shifts; softmax uses an
integer 2^x table built from an exact constant; only matrix multiplies run on the GPU, and they're exact. So
"replay steps 350–400 from checkpoint 7 and you must get fingerprint F" is a yes/no check.

## Protocol (planned)

1. **Epochs.** Every 60 blocks (~2 h). The hash of the block that opens the epoch seeds everything for it: which
   data shards, batch order, and which model version (the last accepted one) everyone starts from.
2. **Joining.** A trainer locks a deposit in a special output. Deposits make cheating cost more than it can earn.
3. **Training.** Each trainer trains N steps from the agreed model on its assigned shards, saving a fingerprint
   every K steps. It publishes one transaction: the Merkle root of its fingerprints, its final fingerprint, and
   its exact held-out loss (computable by anyone, because evaluation is exact too).
4. **Checking.** A later block hash picks, for each trainer, a few random slices and a few checkers (who also
   staked). Checkers download the checkpoint before each slice (peer to peer, by fingerprint), replay it, and post
   pass/fail with Merkle proofs. Replaying 2 of 40 slices costs a checker ~5% of the trainer's work, while a
   trainer who skipped a fraction f of slices is caught with probability 1 − (1 − f)².
5. **Challenges.** Anyone can dispute a verdict by posting the slice replay; the consensus rule is just "do the
   fingerprints match", and the loser's deposit pays the winner. Nodes never retrain anything themselves except
   inside a challenge, and then only one slice.
6. **Merging.** Accepted updates are combined with integer math (weighted average of master weights, fixed
   order by fingerprint), so every node derives the same next model version.
7. **Rewards.** The coinbase is split by rule: block miner / accepted trainers (by verified work, scaled by
   held-out improvement) / checkers. Unclaimed training share goes to the block miner, so the chain works with
   zero trainers.

## Open problems (to settle before consensus code)

- **Useful vs. busywork.** Fingerprints prove the steps ran, not that they helped; payouts must lean on exact
  held-out loss improvement, and the held-out set must be chosen after commitments (from a later block hash).
- **Data availability.** Checkers need checkpoints; a trainer who withholds them must lose its deposit by
  default after a timeout.
- **Checker collusion / Sybils.** Checkers chosen by block hash from stake; more stake = more chances, as with
  deposits.
- **Model size.** 3B parameters in this exact form needs blockwise int8 transformer layers with the same
  partial-sum bound (split long sums into ≤ 2²⁴ chunks, add chunk results in int64).
