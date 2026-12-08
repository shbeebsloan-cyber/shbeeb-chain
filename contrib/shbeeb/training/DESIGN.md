# Shbeeb proof of training

Goal: part of every block reward pays for useful AI training, and nobody can get paid for training they didn't
do. Block proof of work stays ShbeebHash, so the chain is secure even if training is quiet. Training adds a second,
checked way to earn.

## Status

| Piece | State |
|---|---|
| Exact, replayable training (`ptrain.py`) | ✅ built. Integer training; matrix multiplies on any GPU in float32, exact because partial sums stay below 2²⁴. Same fingerprints on Apple M4 CPU and GPU, Ryzen CPU and RX 580 (DirectML). A checker replays a slice and matches; skipping work is caught. Small byte-level model learns (8 → ~2.2 bits/byte in 8,000 steps). |
| **v1 rules in consensus** | ✅ built: rounds, commit and verdict transactions, block-hash checker/slice assignment, ticket-signed verdicts, shared-model chain, coinbase payouts. Reference `protocol.py`; node `src/node/training.{h,cpp}`, enforced in block validation (`bad-cb-training`), paid by the built-in miner and `getblocktemplate` (`trainingpayouts`), inspected with `gettraininginfo`. |
| Participants (train, share, check, post) | ✅ `participant.py`: checkpoints served over HTTP by fingerprint, verified on download from any source |
| **v2 rules** (proof of replay, 3 checkers, checker accountability) | ✅ built, active on main from genesis, testnet from height 360, regtest from 0 |
| End-to-end test | ✅ `e2e_test.py`: 4 trainers on regtest until the schedule completes (pretrain, fine-tune, complete); first 3 rounds: a training cheater is caught; a griefing checker (fails everyone without checking) and a lazy checker (forged passes) go unpaid; honest trainers are paid every block of the next round; node ledger = reference every round; a block that skips trainers is rejected |
| Trainer app | ✅ `shbeeb_trainer.py` (in every installer package as `trainer/`): follows the rounds, trains on the GPU (CUDA/Apple) or CPU, publishes checkpoints to the seed node, commits, does its assigned check, reports pay; resumes after restarts |
| **Files shared between nodes** (no server) | ✅ training text and checkpoints are files named by SHA256 (a checkpoint's is its fingerprint). Every node works out from the chain what the network needs (all training text; every checkpoint the last two rounds' commits point to) and fetches it from peers over its normal connections (`src/node/blobs.{h,cpp}`; P2P `sendblobs`/`getblobpart`/`blobpart`/`noblob`), checks the hash, and deletes what's no longer needed. Trainers behind home routers need no open port. RPC `importtrainingfile`, `gettrainingfile`, `listtrainingfiles`. `p2p_files_test.py`: A–S–B, B gets A's files through S. Old seed upload mirror removed. Limit: every node stores every current checkpoint (fine for this model; big models need shards split across nodes) |
| **Automatic schedule** (pretrain → fine-tune → next model) | ✅ built: nodes measure each round's verified score and switch phases on their own (no vote, no developer key); state saved with round results; `gettraininginfo` shows `schedule` |
| **Model ladder + never-ending training** | ✅ built, active from block 2,700 (round 45) on main and testnet: byte-v3 (~5.9M) → byte-v4 (~11M) → byte-v5 (~24M weights) on corpus-v3 (40 public-domain books + Python's stdlib), each starting by itself when the one before plateaus; then byte-v5 trains forever ("continual" phases cycling texts). Wider layers stay exact with 1024-long float32 chunks added in int64 (`ptrain.mm`). `e2e_test.py` runs the whole ladder on regtest |
| Deposits and slashing, disputes of verdicts | ✅ v3 built in the node and reference, active from block 1800 (round 30) on main and testnet: burned-and-refunded deposits, a round of escrowed pay, disputes decided by a jury from the next round. `v3_test.py`: cheater with colluding checkers loses the deposit to the disputer; griefed trainer wins an appeal and is paid, griefers aren't; frivolous dispute loses its bond; refunds in the first coinbase of round e+2; over-paying or refund-skipping blocks rejected; node = reference, also after a restart; the v2→v3 switchover (last v2 round paid as before, one round with no trainer pay) and the schedule completing under v3 (the parked round still makes the last round final and it gets paid) |
| **Merging** (next model = exact average of all accepted commits) | ✅ built, active from block 3,600 (round 60) on main and testnet. Measured off-chain: 8 trainers ≈ 2× faster progress, the old best-wins rule ≈ no gain. `merge_test.py`: best-wins before activation; a cheater left out of the average; the merge id as the next base, built independently by every trainer; one accepted commit → that checkpoint; node = reference every round and after a restart |
| **First transformer** (tok-t1: word tokens, 6-layer transformer, ~17M weights) | ✅ built, active from block 4,800 (round 80) on main and testnet: phase 7, then its continual phases. Integer attention, normalization and block-float backward, exact on any GPU. `tables_test.py` (node tables = reference); `tf_experiment.py` (learning) |
| **tok-t2** (~126M weights, GPT-2 small size) | ✅ built, from block 6,000 (round 100) on main and testnet: phase 8, then its continual phases (9+). 16-bit checkpoints (252 MB) shared as 4 pieces named by a 144-byte index; 6-step slices (60 steps a round). `p2p_files_test.py` moves a tok-t2 checkpoint A→S→B in pieces; `e2e_test.py` runs it through its continual phases |
| Real model (Shbeeb 3B) in exact integer form | not built. Blockers after tok-t2: speed (a step is ~30 s on a CPU; the integer work needs to move onto the GPU) and traffic (every node fetches every commit's final checkpoint; see tok-t2) |

## Automatic schedule

Nobody decides when a model is "done": every node measures it from chain data and reaches the same answer.

- **Round score** = the score of the commit that becomes the next model (lowest of its valid checker scores).
  Rounds with nothing accepted don't count. Scores above 2^40 count as 2^40 (keeps the math in 64 bits).
- **Progress** = a round score above `best × (1 + 1/GAIN)`; it becomes the new `best`. Anything else adds one to
  `since`. A phase ends once it has at least `MIN` scored rounds and `since ≥ PATIENCE`; the next round starts the
  next phase from the last model, with `best`, `since` and the count reset.
- **Main and testnet**: MIN 24 (≥ 2 days), PATIENCE 12 (a day without a 0.5% gain), GAIN 200. Regtest: 2, 1, 1.
- **Phases** (`protocol.STAGES`, `ptrain.PHASES`, `TRAINING_STAGES` in the node):
  0. `byte-v1 pretrain`: corpus-v1 (Bitcoin Core docs), normal learning rate, held-out score on corpus-v1.
  1. `byte-v1 finetune`: same weights, corpus-ft-v1 (Shbeeb Chain's own docs, frozen copy, sha256 pinned in
     `ptrain.CORPORA`), half the learning rate, held-out score on corpus-ft-v1.
  2. `byte-v2 pretrain`: the next, larger model (`ptrain.ARCHS["byte-v2"]`: 16-byte context, two 1024-wide
     hidden layers, ~2.4M weights vs byte-v1's ~410k; checkpoints 9,502,727 bytes) on corpus-v2 (Bitcoin Core 32.1's
     C++ source, 8 MB, MIT; `make_corpus_v2.py` rebuilds it byte for byte). It starts from its own fresh weights
     (`Model("shbeeb-model-v2", "byte-v2")`, fingerprint `16875111…3065`), not from byte-v1.
  3. `byte-v2 finetune`: same weights, corpus-ft-v1, half the learning rate.
  4–6. **The model ladder** (from `training_ladder_height` / `PARAMS LADDER` = block 2,700, round 45, on main and
     testnet; regtest `-testactivationheight=trainingladder@N`), each from its own fresh weights
     (`Model("shbeeb-model-vN", "byte-vN")`) on corpus-v3, normal learning rate:

     | phase | model | context | layers | weights | checkpoint | CPU steps/s (M4, 10 cores) |
     |---|---|---|---|---|---|---|
     | 4 | byte-v3 | 32 bytes | E[256,64], 1536, 1536 | 5,914,624 | 23,658,503 B | ~5.8 |
     | 5 | byte-v4 | 64 bytes | E[256,48], 2048, 2048 | 11,022,336 | 44,089,351 B | ~3.2 |
     | 6 | byte-v5 | 96 bytes | E[256,48], 2560, 2560, 2048 | 24,129,536 | 96,518,153 B | ~1.4 |

     corpus-v3 (`make_corpus_v3.py`, 42,185,609 bytes, sha256 `437381d9…25b5`): 40 public-domain English books from
     Project Gutenberg (header and licence footer cut off) followed by Python 3.14's standard library (PSF
     License, no tests). A round's 600 steps of byte-v5 take ~7 minutes on a Mac CPU, well inside the commit window.
  7+. **Continual** (`byte-v5 continual N`): the schedule never parks again. byte-v5 keeps its weights and trains
     on `ptrain.CONTINUAL[(phase − 7) mod 2]` = corpus-v3, then corpus-v2, … at half the learning rate; each phase
     still ends on a plateau and the next moves on, so every round pays trainers as long as there are any.
- **Exact wider layers**: the ladder's dot products are longer than 1,024 terms, so `ptrain.mm` splits them into
  1,024-long pieces (each exact in float32 because 1024·127·127 < 2²⁴) and adds the pieces in int64. byte-v1 and
  byte-v2 never need a split, so their history is unchanged.
- **Storage**: every node keeps the checkpoints of the last two rounds' commits (10 per commit). With byte-v5
  that is ~0.97 GB per commit per round, so 4 trainers mean ~8 GB on every node; the P2P file limit is 128 MB
  (`BLOB_MAX_SIZE`). Splitting checkpoints across nodes (shards) is the next step before much bigger models.
- **Adding a model** is a coordinated upgrade: append its phases to `STAGES`/`PHASES`/`TRAINING_STAGE_MODEL`, give
  them an activation height, and ship new nodes and trainers before it. (Since the ladder the last model's
  continual phases come after the new ones, so add new models by renumbering only phases nobody has reached.) byte-v2's is `MODEL2` /
  `training_model2_height` = block 2,400 (round 40) on main and testnet; regtest: `-testactivationheight=trainingmodel2@N`.
  Before it, a round may only train phases 0-1 (`stages_for`); a network that finishes byte-v1 earlier waits in
  phase 2 exactly like `complete` (old nodes see the same thing, so there is no split until activation).
  When the schedule moves into a phase that trains a different model, the round's next model is that model's fresh
  weights instead of the winning commit's.
- **byte-v2 numbers** (CPU, 4,200 steps = 7 rounds on corpus-v2): held-out 2.38 bits/byte vs byte-v1's 2.45 and a
  14% higher score, and the gap grows with training; ~14 steps/s on a 10-core Mac CPU, so a round's 600 steps take
  under a minute. Every matmul sums at most 1,024 int8 products, so float32 GPUs stay exact (checked on Apple MPS).
- **State** (`phase, scored rounds, best, since`) is part of each finished round; the node saves it next to the
  round's model in `blocks/training_rounds.txt` so restarts don't re-read the chain.
- **Caveat**: scores come from checkers. A trainer with a majority of colluding checkers could inflate scores to
  hold a phase open, or report flat scores to end it early. Same collusion limit as v2; v3 (deposits, disputes)
  addresses it.

## Merging trainers' work (built, active from block 3,600 on main and testnet)

Today each round's next model is the **single best** accepted commit; every other trainer's verified work is thrown
away, so more trainers do not make the model learn faster. Plan step 6 ("Merging") was never built. Measured
off-chain with `merge_experiment.py` (real byte-v1 and corpus-v1, 600 steps per trainer per round, 12 rounds,
held-out bits/byte, lower is better; untrained 9.61):

| trainers | best copy wins (today) | exact average of all copies |
|---|---|---|
| 1 | 3.315 | — |
| 2 | 3.283 | 3.268 |
| 4 | 3.310 | 3.247 |
| 8 | 3.339 | **3.223** |

- Today's rule doesn't improve with more trainers (8 ≈ 1). Averaging does: with 8 trainers it reaches in 6 rounds
  what one trainer reaches in 12, and the gap keeps growing. It is not 8× faster: averaging copies that each
  trained 600 small steps is worth less than one run with an 8× bigger batch.
- A bigger step toward the average (base + 2·(avg − base) or 3×, as in DiLoCo) **diverges** here (8 trainers: the
  loss swings between ~4.8 and ~6.8 bits/byte at 2×, ~10–15 at 3×). Use the plain average. Fractional outer steps
  with momentum are worth trying later with a smaller learning rate.

**Rule** (rounds starting at or after `training_merge_height` / `PARAMS MERGE` = block 3,600, round 60, on main and
testnet; regtest `-testactivationheight=trainingmerge@N`; node `TrainingMerges`/`TrainingMergeId` in
`src/node/training.cpp`, reference `protocol.merges`/`merge_id`, model maths `ptrain.merge`; test `merge_test.py`):

- The next model is the exact integer average of the final master weights of every accepted commit:
  `sum(weights) // n` per weight (floor division in int64), so the order doesn't matter and every machine gets the
  same bytes. Commits only ever come from honest, replay-checked training on the frozen text with seeds fixed by
  the chain, so there is nothing to poison the average with.
- **Nodes never need the model files.** The next round's `base` is named by a merge id,
  `SHA256("SHBM" ‖ sorted accepted final fingerprints)`; a commit is valid if it names that id (or a model's fresh
  weights at a phase change), the same cheap check as today. Trainers and checkers compute the average themselves.
  A trainer that starts from anything else is caught by the existing replay checks (checkers start from the true
  average, so its fingerprints won't match), exactly like skipped work today.
- With one accepted commit the next model is that commit's final checkpoint (no merge id). A phase change to
  another model still starts it from fresh weights.
- `gettraininginfo` shows `next_merged_from` / `base_merged_from` (the checkpoints a merge id averages); nodes fetch
  those parts wherever they would have fetched the model (`TrainingWantedFiles`).
- **Schedule score:** the round score becomes the **average** of the accepted commits' scores (each the lowest
  of its valid checker scores), instead of the best. That keeps one lucky seed from extending a phase.
- **Pay:** unchanged: equal split among paid trainers. Now every paid trainer's work is actually in the model.
- **Cost:** trainers and checkers download every accepted final checkpoint of the last round (nodes already fetch
  them); averaging is one pass of additions.
- **Open points:** a trainer could grind ticket scripts for lucky data seeds (small effect once averaged); with
  byte-v5 and many trainers the downloads grow (~97 MB per accepted commit), so a big round needs the shard plan.

## The first transformer: tok-t1 (built, active from block 4,800 on main and testnet)

After byte-v5 the ladder moves from "bytes into a plain network" to a real language-model shape: **word tokens into
a transformer**. Phase 7 is `tok-t1 pretrain` (from fresh weights, fingerprint `e93727e1…a1e9`). (The
never-ending continual phases first moved from byte-v5 to tok-t1; since tok-t2 they train tok-t2, see below.)

- **Word tokens (`ptrain.TOKENIZERS["tok-v1"]`).** ids 0–255 are raw bytes; ids 256–8191 are the 7,936 most
  frequent multi-byte pieces of corpus-v3 (an optional space plus a run of letters, digits or other symbols, or a
  run of whitespace, so `" the"`, `"\n    "` and `"self"` are single tokens). Every trainer rebuilds the
  vocabulary from the frozen text in ~5 s and checks it against a pinned SHA256 (`361b1ca2…56b8`), so there is
  no new file to share. Any text encodes and decodes back exactly. corpus-v3 is 2.64 bytes per token,
  corpus-v2 (C++) 1.65.
- **Model** (`ptrain.ARCHS["tok-t1"]`): 8,192-token embedding plus learned positions, 6 layers of width 384 (6
  attention heads of 64, MLP 1,536), causal attention over 128 tokens, untied output layer: 16,957,440 weights,
  checkpoints 67,829,946 bytes (under the 128 MB P2P file limit, so no shards needed yet). Every position predicts
  its next token, 8 sequences per step.
- **Still exact on any GPU.** Every multiply is int8 × int8 summed over at most 1,024 terms in float32 (attention
  sums over 64 or 128). New integer pieces: power-of-two normalization (a row is shifted so its largest entry lands
  in 64..127: an integer RMSNorm, also used on each head's q, k and v); attention softmax with the same `EXP` table
  as the output; backward pass in block floating point (int64 gradient plus one exponent, cut to int8 with one
  shift per tensor before each multiply, rounding **stochastically** with SplitMix64 numbers seeded by the step, so every machine rounds the same way); and normalized updates (each tensor's step is its gradient scaled so the
  mean step is 2^LRB master units, capped at 8×), so the absolute gradient scale never matters.
  Same fingerprints on the M4's CPU and Apple GPU (MPS) and on the PC's CPU and RX 580 (DirectML).
- **Speed:** one step ~1.4 s on an M4 CPU, ~2.5 s on a Ryzen 5 5500, so a round's 600 steps take 15–25 minutes, inside
  the commit window. Checkers replay 60 steps.
- **Activation:** `training_transformer_height` / `PARAMS TRANSFORMER` = block 4,800 (round 80) on main and
  testnet; regtest `-testactivationheight=trainingtransformer@N`. From the ladder's activation until then, rounds
  may train phases 0–6 only (`stages_for` returns 7); no network can reach phase 7 before about round 117 (byte-v3,
  v4 and v5 need 24+ rounds each), so old and new nodes can't disagree before everyone upgrades.
  `tables_test.py` checks the node's tables (fresh fingerprints, sizes, phase names, gates) against the reference.
- **Learning** (`tf_experiment.py`, PC CPU, corpus-v3 as tokens; for reference the text's word-frequency entropy is
  8.21 bits/token and a perfect next-word-from-previous-word table 5.45). Training loss, bits/token (bits/byte):

  | step | without stochastic rounding (LRB 4) | stochastic rounding, LRB 4 | **stochastic rounding, LRB 5 (chosen)** |
  |---|---|---|---|
  | 100 | 8.78 (3.33) | 8.27 (3.14) | 8.03 (3.04) |
  | 400 | 8.50 (3.22) | 6.78 (2.57) | 6.54 (2.48) |
  | 800 | — (stuck at ~8.5 from step 200) | 6.57 (2.49) | **6.25 (2.37)** |

  Without stochastic rounding the 6-layer model stalls above the word-frequency level: rounding a gradient to
  int8 zeroes the small probabilities of the 8,191 wrong tokens. A zero-layer version (embedding + output only)
  learned fine either way (7.0 bits/token at 300 steps), which pointed at the layers' gradients. byte-v1 needed
  ~8,000 steps to reach ~2.2 bits/byte; tok-t1 is at 2.37 after 800.

## The second transformer: tok-t2 (built, active from block 6,000 on main and testnet)

Phase 8 is `tok-t2 pretrain` from fresh weights (fingerprint `9e58b8de…104f`); the continual phases (9+) keep
training tok-t2 forever. Same tokenizer and text as tok-t1 (nothing new to share).

- **Model** (`ptrain.ARCHS["tok-t2"]`): 16 layers of width 768 (12 heads of 64, MLP 3,072), 256 tokens of
  context, 8 sequences a step: 126,025,728 weights, about GPT-2 small (124M). GPT-2 small has 12 layers but a
  50k-token vocabulary (38M of its weights); with 8,192 tokens the same budget buys 16 layers. Shifts one higher
  than tok-t1's where a sum got twice as long (SO, S1, S2, SL); the same exact integer pieces, stochastic rounding
  and normalized updates.
- **16-bit checkpoints.** Masters are clipped to ±127·2⁸ anyway, so tok-t2 stores them as int16 (`M16`):
  252,051,978 bytes instead of 504 MB. Older models keep their int32 format and fingerprints.
- **Checkpoints in pieces.** Over 100 MiB a checkpoint is cut into 64 MiB pieces (`ptrain.pieces`; tok-t2: 4). Its
  fingerprint is the SHA256 of a 144-byte index listing each piece's SHA256 and size (`ptrain.index_bytes`),
  still a pure function of the weights. The node's model table marks tok-t2 as pieced; once a node has an index it
  wants (`BLOB_PIECED`), it also fetches the pieces it lists (`BlobManager::Refresh`), so nothing else in the file
  sharing changed. Trainers import pieces then the index; checkers join the pieces and check the fingerprint.
  `fetchtrainingfile <hash> <size> [pieced]` asks a node for any file, e.g. an older model. The coin site offers a
  pieced model as its pieces.
- **Shorter rounds in steps, same length in time.** A tok-t2 step is ~33 s on a Ryzen 5 5500 CPU (about 13× tok-t1:
  7× the weights, twice the context), so 600 steps would take 5.5 hours against a 1-hour commit window. tok-t2
  slices are `SLICE2` = 6 steps (regtest 2) instead of 60, so a round is 60 steps (~35 min on that CPU, ~20 on an
  M4) and a checker replays 6 steps (~3 min). The number of slices, the rounds and the consensus code are unchanged
  (`protocol.slice_len`).
- **Memory:** about 4–5 GB of RAM while training on the CPU (int64 masters and gradients). The GPU only ever holds
  one int8 matrix product at a time, so an 8 GB card is plenty.
- **Traffic and disk (the open problem).** Every node fetches the starting model, every accepted commit's final
  checkpoint (merging averages them all) and the slices checkers replay: roughly 4 checkpoints per trainer per
  round. With 4 trainers that is ~16 × 252 MB ≈ 4 GB per 2-hour round per node, and about twice that on disk (two
  rounds are kept). tok-t1 needed ~1 GB a round. Sending only the changes helps less than one would hope, because
  every weight moves every step (normalized updates). Measured on tok-t1 (same optimizer): after one 6-step slice
  82% of weights changed (mean |change| 41 master units, 7.2 bits of entropy each) and zlib packs the difference to
  53% of the 16-bit checkpoint; after a 60-step round 91% changed (mean 177, 9.4 bits) and it packs to 68%. The
  weights themselves pack to ~90%. So delta transfer would save roughly a third to a half; it isn't built (it needs
  a deterministic codec in the node and peers that can build deltas on request). Bigger wins if the network grows:
  trainers fetch only what they check, and nodes that don't train keep only the current model.
- **Activation:** `training_tokt2_height` / `PARAMS TOKT2` = block 6,000 (round 100); regtest
  `-testactivationheight=trainingtokt2@N`. Rounds may train phases 0–7 from block 4,800 until then. No network can
  reach phase 8 before about round 141 (phase 7 can't start before ~117 and needs 24+ rounds), so nodes from before
  this change (which treated phase 8 as tok-t1's first continual phase) can't disagree with new ones before they
  upgrade.
- **Learning** (`tf_experiment.py --arch tok-t2`, PC CPU, same text and tokens as tok-t1), training loss in
  bits/token (bits/byte):

  | step | tok-t1 (17M) | **tok-t2 (126M)** |
  |---|---|---|
  | 100 | 8.03 (3.04) | **7.73 (2.93)** |
  | 200 | 6.97 (2.65) | **6.76 (2.56)** |
  | 300 | 6.69 (2.54) | **6.51 (2.47)** |

  A step covers twice as many tokens as tok-t1's (256-token context), so per token it's about even this early on;
  the bigger model's advantage shows over longer training. Exactness: two tok-t2 steps give the same fingerprint
  on the PC's CPU and RX 580 (DirectML).

## After the last model: serving (planned, not built)

When the final model in the schedule (the 1T model) completes, the schedule's last phase becomes **serve**
instead of parking: the network's GPUs hold the model and answer inference, and the training share of the block
reward pays them.

- **Sharding.** 1T parameters is ~1 TB at 8 bits (~500 GB at 4 bits), far more than one GPU. The model is cut into
  layer shards; each GPU holds one or more shards, every shard is held by several GPUs, and a request runs through a
  chain of GPUs that together hold every layer (pipeline-parallel, like Petals). A 24 GB card holds ~20 GB of
  shards, so one full copy needs ~25–50 such cards; the network keeps many copies.
- **Proof of storage.** Each round a block hash picks random byte ranges of random shards; holders must answer with
  data that matches the shard's fingerprint (already on chain from training). No answer, no pay.
- **Proof of inference.** Because the model's math is exact integers, a checker can recompute any one layer of any
  request bit-for-bit and compare. Random spot checks, same pattern as training checks.
- **Pay.** Serving GPUs split the 25% share by shards held and requests answered and checked.
- **Expect.** Across home internet each pipeline hop adds latency, so a 1T model would answer at a few tokens per
  second per request; many requests run in parallel.
- Needs first: the real large models in exact integer form, peer-to-peer shard storage (step 6 of SHBEEB.md).

## v3: deposits, escrow and disputes (active from block 1800 on main and testnet)

v2 stops a lone checker from passing work it didn't replay, but not collusion: a trainer can hand its secret
reveals to checkers it controls (cheap Sybil commits), and they pass fake training. Consensus can't replay
training itself (blocks can't depend on files a node may not have), so v3 makes collusion *expensive and
overturnable* instead: everything at stake is held by the rules until a dispute window has passed, and any
dispute calls a fresh, larger jury from the next round's staked trainers.

Rounds starting at or after `training_v3_height` use payload version 3. Round e is **final** at the end of round
e+1; everything about it is paid in round e+2.

| | Rule |
|---|---|
| Deposit | A v3 commit has output 2 = `OP_RETURN "SHBD"` (6a0453484244) worth ≥ `DEPOSIT` (main/test 10 SHBC, regtest 1). The coins are burned when posted and **re-issued by the coinbase** if the trainer ends in good standing, so no covenant or new script is needed. |
| Escrowed pay | Round e's trainers are paid in every block of round **e+2** (v2: e+1). A round of pay is at stake, not just the deposit. |
| Dispute | `"SHBT" 03 'D' epoch:u32 target_txid:32`, posted in the **commit window of round e+1** against any commit of round e (an accepted one: "this is fake"; a rejected one: "this was good", i.e. an appeal). Output 1 = bond `OP_RETURN "SHBD"` ≥ `BOND` (main/test 1 SHBC, regtest 0.1); output 2 = where a refund/reward goes (≤ 34-byte script, not OP_RETURN, ≥ `MIN_TICKET`). Only the first dispute per target counts; at most `MAX_DISPUTES` (50) per round. |
| Jury | The hash of round e+1's last commit-window block picks J = min(5, m, slices) jurors from round e+1's m commits (sorted txids, rotating start like v2) and J distinct slices of the target. Jurors answer in their normal round e+1 verdict transaction (same entry format: a pass must reveal the slice witness). |
| Final outcome | No dispute: round e's v2 outcome stands. Dispute: the target is good iff 2 × valid jury passes > J. |
| Duties | A juror that leaves out a jury job, forges a pass, or fails a target the jury found good is undutiful in round e+1 (same as a bad checker). A round e checker that failed a target finally found good is undutiful in round e. |
| Paid (round e+2) | Commits of round e that are finally good and dutiful: equal split of 25% of the subsidy, as in v2. |
| Refunds (first block of round e+2) | Deposit of every finally-good, dutiful commit back to its ticket script. A dispute that won: its bond back to output 2, plus the target's deposit if the target was an accepted commit found fake. Everything else stays burned. Coinbase may pay subsidy + fees + these refunds, in order after the payouts. |

What v3 does not change: the shared model and the schedule still follow round e's original v2 result (rounds
don't wait for disputes). A fake commit that slipped through can still become the next model for one round; v3
makes it cost the cheater a deposit plus a round of escrowed pay and pays whoever proves it. Choosing the model
only from final results would add a round of delay and is left for later.

Honest software (participant.py `watch`, run by shbeeb_trainer.py) does this automatically: in round e+1's commit
window every trainer replays one random slice of round e's winning commit and of up to 3 other accepted commits,
and disputes any that don't replay (skipping targets someone already disputed on chain); a trainer whose own commit
was failed appeals it. Two disputes against the same target in the same block: only the first counts and the
other bond is burned.

Activation: `training_v3_height` = 1800 (round 30) on main and testnet; regtest tests set it
with `-testactivationheight=trainingv3@N` (and `PARAMS["regtest"]["V3"]` in Python). Tested by `v3_test.py`.

## v2 as built

v1 trusted the verdict: a lazy checker could post "pass" without replaying, and a "fail" cost nothing. v2:

- **Proof of replay.** A commit carries, for each slice, `wit = SHA256(fingerprint one step before the slice ends)`.
  The trainer never publishes that fingerprint. A pass must reveal it; a pass whose reveal doesn't hash to `wit` is
  "forged" and doesn't count. So passing without replaying is impossible unless the trainer hands over the answer
  (collusion).
- **Several checkers.** Each commit gets k = min(3, n − 1) different checkers on k different slices (from the same
  mid-round block hash), so each trainer also checks k commits. One verdict transaction carries all of a checker's
  entries and spends its ticket, so only one verdict per checker can ever count.
- **Acceptance.** A commit passes on a strict majority of valid passes (2 × passes > k).
- **Accountability.** A trainer is paid only if it passed and it did its own duty: an entry for every job, no forged
  pass, and no fail on a commit that the majority proved honest (a griefing fail).
- **Score.** The score of an accepted commit is the lowest score among its valid passes, so one friendly checker
  can't inflate it. Highest score (ties: lowest txid) becomes the next shared model.
- **Size limits** (all versions): at most 1,000 trainers are paid per round (highest scores, ties to the lowest
  txid) and a ticket's scriptPubKey is at most 34 bytes, so the coinbase every block must carry stays under ~43 KB.
  Without them, enough colluding commits could require a coinbase bigger than a block, halting the chain.
- Limits: with 2 trainers (k = 1) a fail can't be outvoted, and with 3 (k = 2) one griefer blocks a commit; it
  gets robust at 4+. Collusion between a trainer and a majority of its checkers still needs v3 (deposits and
  on-chain disputes).

## Why exact training

Normal GPU training differs slightly between cards (float rounding order), so a checker can't tell honest noise
from cheating. Here every stored number is an integer; requantization uses integer shifts; softmax uses an
integer 2^x table built from an exact constant; only matrix multiplies run on the GPU, and they're exact. So
"replay steps 350–400 from checkpoint 7 and you must get fingerprint F" is a yes/no check.

## v1 as built

| | main / test | regtest |
|---|---|---|
| Round length L | 60 blocks (~2 h) | 12 |
| Steps per commit / slice | 600 / 60 (10 slices) | 60 / 10 (6 slices) |
| Trainer share | 25% of the subsidy, equal split; fees stay with the miner | same |
| Ticket (commit output 1) | ≥ 0.001 SHBC; spent by that trainer's verdict | same |

- Commit window: first L/2 blocks of the round; check window: the rest. A commit must build on the current shared
  model (`base`), carry one fingerprint per slice, and a URL for its checkpoints.
- The hash of the last commit-window block orders and pairs trainers: commits sorted by txid, checker of commit i is
  commit (i + 1 + H mod (n−1)) mod n, slice = SHA256(H ‖ txid) mod slices. At least two trainers are needed.
- A trainer is paid if its checker posted a pass **and** it posted its own assigned verdict. The best held-out
  score among them (ties: lowest txid) becomes the next round's shared model.
- Known v1 gaps (fixed for lazy/griefing checkers in v2, above): a lazy or colluding checker can post a pass
  without replaying; checkpoint availability isn't enforced; payouts don't yet scale with improvement.

## Protocol (full plan)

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
