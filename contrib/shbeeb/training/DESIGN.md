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
| Deposits and slashing, disputes of verdicts | ✅ v3 built in the node and reference, active from block 1800 (round 30) on main and testnet: burned-and-refunded deposits, a round of escrowed pay, disputes decided by a jury from the next round. `v3_test.py`: cheater with colluding checkers loses the deposit to the disputer; an appellant wins despite an incorrect check and keeps the deposit after activation, without earning rewards; frivolous dispute loses its bond; refunds in the first coinbase of round e+2; over-paying or refund-skipping blocks rejected; node = reference, also after a restart; the v2→v3 switchover (last v2 round paid as before, one round with no trainer pay) and the schedule completing under v3 (the parked round still makes the last round final and it gets paid) |
| **Merging** (next model = exact average of all accepted commits) | ✅ built, active from block 3,600 (round 60) on main and testnet. Measured off-chain: 8 trainers ≈ 2× faster progress, the old best-wins rule ≈ no gain. `merge_test.py`: best-wins before activation; a cheater left out of the average; the merge id as the next base, built independently by every trainer; one accepted commit → that checkpoint; node = reference every round and after a restart |
| **First transformer** (tok-t1: word tokens, 6-layer transformer, ~17M weights) | ✅ built, active from block 4,800 (round 80) on main and testnet: phase 7, then its continual phases. Integer attention, normalization and block-float backward, exact on any GPU. `tables_test.py` (node tables = reference); `tf_experiment.py` (learning) |
| **tok-t2** (~126M weights, GPT-2 small size) | ✅ built, from block 6,000 (round 100) on main and testnet: phase 8. 16-bit checkpoints (252 MB) shared as 4 pieces named by a 144-byte index; 6-step slices (60 steps a round). `p2p_files_test.py` moves a tok-t2 checkpoint A→S→B in pieces; `e2e_test.py` runs it to its plateau |
| **tok-t3** (~319M weights, GPT-2 medium's body, 512-token context): the last model the network pretrains | ✅ built (not rolled out), from block 7,200 (round 120) on main and testnet: phase 9. 639 MB checkpoints as 10 pieces; 2-step slices (20 steps a round). Exact on the PC's CPU and RX 580. Uses less RAM than before (int32 masters, int8 activations kept for the backward pass, updates applied as gradients are ready): ~7.3 GB to train it. `e2e_test.py` runs it to its plateau |
| After tok-t3: **Shbeeb SLM** (126M) → **Shbeeb AI 2** (~320M) → **Shbeeb AI 3** (~573M) → **Shbeeb AI _subject_** models until block 20,000,000, then the same model trains forever | ✅ built (texts, models, node + reference schedule, tests), **not scheduled**: `training_slm_height` is unset on main and testnet, so a network that finishes tok-t3 waits. No inference on the network (dropped) |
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

Phase 8 is `tok-t2 pretrain` from fresh weights (fingerprint `9e58b8de…104f`). (It was first built with tok-t2
continual phases after it; tok-t3 replaced those before any network could reach them.) Same tokenizer and text as tok-t1 (nothing new to share).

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

## The last pretrained model: tok-t3 (built, not rolled out; from block 7,200 on main and testnet)

tok-t3 is the last general pretrained model; after it come Shbeeb SLM, Shbeeb AI 2, 3 and the subject models (next
section). Phase 9 is `tok-t3 pretrain` from fresh weights (fingerprint
`53fd20ab…a65e`), same tokenizer and text as tok-t1/t2 (nothing new to download or share). Phase 10 isn't defined
until those texts are approved, so a network that finishes tok-t3 waits there (`stages_for` stops at 10).

- **Model** (`ptrain.ARCHS["tok-t3"]`): 24 layers of width 1,024 (16 heads of 64, MLP 4,096), 512 tokens of
  context, 4 sequences a step (2,048 tokens a step, like tok-t2): 319,291,392 weights. GPT-2 medium is 355M, of
  which 52M is its 50k-token vocabulary; the body is the same. Same shifts as tok-t2. 512-token context still
  keeps attention sums ≤ 1,024 terms, so it stays exact in float32.
- **Fits a home PC.** Training memory was the real limit, not the GPU: the GPU only ever holds one int8 matrix
  product, so an 8 GB card is plenty. The first try used ~18 GB of RAM. Three changes that leave every result
  bit-identical (checked: same fingerprints and losses for tok-t1 and tok-t2, merges and checkpoint round trips
  before and after):
  - transformer masters are int32 in memory (they're clipped to ±127·2⁸);
  - the backward pass keeps int8/uint16 copies of what it needs;
  - each weight is updated as soon as its gradient is ready, instead of holding every gradient.
  With these, peak RAM is ~7.3 GB (PC CPU) to ~7.7 GB (RX 580); 16 GB machines can train it.
- **Speed and slices.** A step is ~99 s on the Ryzen 5 5500 CPU and ~84 s with the RX 580 (DirectML), with the
  same fingerprint. tok-t3 slices are `SLICE3` = 2 steps (regtest 1): 20 steps a round, ~28–33 min on that PC,
  inside the 1-hour commit window with room for downloads; a checker replays 2 steps (~3 min).
- **Checkpoints:** int16, 638,583,594 bytes, cut into 10 pieces of ≤64 MiB, named by a 360-byte index (the
  fingerprint). Traffic is ~2.5× tok-t2's per checkpoint (see tok-t2's notes), offset by 3× fewer steps a round.
- **Activation:** `training_tokt3_height` / `PARAMS TOKT3` = block 7,200 (round 120); regtest
  `-testactivationheight=trainingtokt3@N`. Nodes from before this change (tok-t2's build, eaa0bc6) would treat
  phase 9 as tok-t2's first continual phase. No network can reach phase 9 before about round 165 (tok-t2 can't
  start before ~141 and needs 24+ rounds), so all nodes must run this build before then.
- **Learning** (`tf_experiment.py --arch tok-t3 --gpu`, PC with the RX 580, same text and tokens), training loss in
  bits/token (bits/byte):

  | step | tok-t1 (17M) | tok-t2 (126M) | **tok-t3 (319M)** |
  |---|---|---|---|
  | 100 | 8.03 (3.04) | 7.73 (2.93) | 8.88 (3.37) |
  | 200 | 6.97 (2.65) | 6.76 (2.56) | 7.60 (2.88) |
  | 300 | 6.69 (2.54) | 6.51 (2.47) | 7.03 (2.67) |

  tok-t3 starts worse than the smaller models (more weights to move under the same learning-rate schedule) but falls
  faster — 8.88 → 7.60 → 7.03, a 1.85 bits/token drop over 200 steps against tok-t2's 1.22 — so it is closing the gap
  and is expected to pass the smaller models with more steps. These are the first 300 steps only; on-network it trains
  for thousands of rounds. Exact on the PC's CPU and RX 580 (same fingerprints).

- **Data:** corpus-v3 is ~16M tokens. At 2,048 tokens a step and 20 steps a round, one trainer covers ~0.5M tokens
  a day: a pass over corpus-v3 takes about a month alone, a few days with ten trainers. So the model will see the
  same text many times. More varied text (the "corpus-v4" idea) would help, but no dataset has been approved for
  download.

## After tok-t3: Shbeeb SLM, Shbeeb AI 2 and 3, then a Shbeeb AI per subject (built, not scheduled)

The user's plan (2026-12-12), replacing the earlier "tok-t3 chat fine-tune, then inference" plan: **the network does
no inference at all.** Its GPUs keep training. After tok-t3 come task-specific models, each one better than the one
before, then an endless line of subject models until block 20,000,000, after which the last model trains forever.
(The inference registry and serving design are dropped; `inference_models.json` is no longer part of the plan.)

| Phase | Model | Size | Starts from | Trains on | Ends when |
|---|---|---|---|---|---|
| 10 | **Shbeeb SLM** (`slm-1`) | 126,222,336 weights (16 × 768, MLP 3,072), **512-token context** | fresh weights | `MIXES["talk"]`: `talk-v1` ×2, `shbeeb-v1` ×100, `wiki-v1`, corpus-v3 | it has trained on **≥ 100 tokens per weight (12.6B tokens = 102,720 accepted commits)**, then levels off |
| 11 | **Shbeeb AI 2** (`ai-2`) | 319,815,680 (24 × 1,024, MLP 4,096), **1,024-token context** | fresh weights | the same mix | **beats the SLM's best score**, then levels off |
| 12 | **Shbeeb AI 3** (`ai-3`) | 572,784,640 (28 × 1,280, MLP 5,120), 1,024-token context | fresh weights | the same mix | **beats AI 2's best score**, then levels off |
| 13, 14, … | **Shbeeb AI _subject_** (AI, Crypto, Retail, Code, Science, Math, Finance, History, …) | AI 3's size | the model before (weights carry over) | that subject's text, half mixed with `talk-v1` so it keeps talking well, at half the learning rate | levels off (24+ rounds, then 12 without progress) → next subject; after the last subject the list starts again ("Shbeeb AI Crypto 2", …) |
| from block 20,000,000 | **Shbeeb AI** (continual) | the same model | the model before | every text in turn | never: the model trains forever |

### Why these sizes

- **SLM = tok-t2's size, twice its context.** A 126M model fits any home PC (~4–5 GB of RAM), so the most people
  can train it, and it can be trained far past Chinchilla's 20 tokens per weight (small models keep improving long
  after that, which is what makes them good for their size). 512 tokens of context holds a few turns of a
  conversation.
- **AI 2 = tok-t3's body with 1,024 tokens of context.** Bigger than the SLM, and twice the context for long
  conversations. Attention sums stay ≤ 1,024 terms, so it stays exact in float32 like every model so far. Peak RAM
  ~8 GB.
- **AI 3 ≈ 573M.** About the biggest a 16 GB PC can still train (estimated ~13 GB peak with the tok-t3 memory
  savings; not measured yet). Checkpoints 1,145,570,234 bytes (int16) in 18 pieces: traffic is the limit, not the
  GPU. Slices of 1 step (`SLICE4`), so a round is 10 steps.
- Subject models keep AI 3's size: they fine-tune it, so no new model has to learn language from scratch again.

### "Better than the one before" is a rule, not a hope

A phase that trains a new model (AI 2, AI 3) can't end until its best score beats the previous model's best score.
Both are measured the same way: the exact held-out score on the same frozen held-out conversations from `talk-v1`,
each cut to the first 512 tokens so the SLM, AI 2 and AI 3 are scored on exactly the same text. The node keeps the
previous model's best score in the schedule state (`prev_best`) next to the current one.

### Training far past Chinchilla: a token floor

The plateau rule alone would end a phase after 24 rounds. Shbeeb SLM also has a floor: it can't end until the
network has trained it on at least 100 tokens per weight. Nodes count it from the chain: every accepted commit is
a fixed number of tokens (10 slices × 6 steps × 2,048 tokens = 122,880), so the schedule state counts accepted
commits in the phase (`work`, `accepted_commits` in `gettraininginfo`) and the floor is 100 × 126,222,336 /
122,880 = **102,720 commits** exactly (`training_slm_floor` / `PARAMS FLOOR`). With 15 trainers (~12 rounds a day)
that is about 1.6 years; with 100 trainers about 3 months.

AI 2 and AI 3 have no token floor, only "beat the model before". A floor in tokens per weight would be far longer
for them, because their rounds are fewer steps: one trainer does ~41k tokens a round on AI 2 and ~20k on AI 3, so
even Chinchilla's 20 tokens per weight would take AI 3 about 8 years at 15 trainers. Beating the SLM already makes
them train long; they keep training after that until they level off. A floor can be added by an upgrade before a
network reaches them.

### Data (downloads approved by the user 2026-12-12)

Every text is frozen, hashed into the node's table and shared peer to peer like corpus-v1..v3. Only open
licenses, nothing written by another company's AI model, nothing non-commercial.

- **`talk-v1`, conversations:** OpenAssistant oasst2, English "ready" trees (human-written, Apache-2.0) and
  Databricks Dolly 15k (human-written, CC BY-SA 3.0; the corpus is then shared under BY-SA with attribution). Role
  markers `<|user|>`, `<|assistant|>`, `<|end|>` written as plain text (tok-v1 encodes them, no new tokenizer).
  Training windows are random, like every phase (starting them at conversation starts is a possible refinement).
  oasst2 trees give every root-to-leaf path of kept, human-written English messages, so a conversation's opening is
  seen once per branch.
- **`shbeeb-v1`, Shbeeb Coin, Shbeeb Pool and Shbeeb AI:** written here from this repository's own docs (README,
  SHBEEB.md, this file, ESCROW.md, SWAPS.md, the pool and HiveOS guides, the Discord bot's knowledge text), plus
  question-and-answer conversations
  about them in the `talk-v1` format. MIT like the code. Repeated in the mix so the SLM learns it well.
- **General text:** Simple English Wikipedia (CC BY-SA 3.0) and corpus-v3.
- **Subjects:** AI = arXiv abstracts in cs.AI / cs.LG / cs.CL / cs.NE / stat.ML (CC0); Crypto = Ethereum EIPs and
  ERCs (CC0) and Wikipedia's cryptography and cryptocurrency articles (BIPs were left out: their licenses vary);
  Retail, Science, Math, Finance, History = Simple English Wikipedia articles picked by subject words in the title
  and opening (the dump has no categories); Code = corpus-v2 and the Python stdlib. More subjects
  are added by an upgrade before the network reaches them (renumbering only phases nobody has reached).

### Built

- **Texts:** `make_corpus_v4.py` builds them from the downloads (each pinned by SHA-256; the Ethereum repositories
  by commit), byte for byte the same on a rebuild. `corpus-shbeeb-v1.txt` (95 KB: the Q&A in `shbeeb-qa-v1.txt`
  plus this repository's docs, with the developer's name, e-mail and IP addresses taken out) is in git; the others
  (talk-v1 56 MB, wiki-v1 126 MB, ai-v1 126 MB, crypto-v1 22 MB, history-v1 18 MB, science-v1 5.5 MB, math-v1
  2.4 MB, retail-v1 1.8 MB, finance-v1 1.6 MB) travel peer to peer. Nodes only fetch them from 1,440 blocks
  (~2 days) before `training_slm_height` (`TRAINING_TEXT_LEAD`), so nobody downloads ~360 MB years early. Each is
  under the node's 128 MiB file limit.
- **Mixes** (`ptrain.MIXES`): a phase's text is several texts laid end to end, some repeated so they're seen more
  often; the held-out part is each text's last 10% once. Subject mixes are about half the subject and half
  conversations (+ Shbeeb text), so a subject model doesn't forget how to talk.
- **Scores that compare:** SLM, AI 2 and AI 3 are all scored on 4 windows of 512 tokens (`ptrain.SCORE_SHAPE`) of
  the same held-out text, whatever their context length, so "beats the model before" is a fair comparison.
- **Node:** three more models and phases in the tables, `TrainingAdvance` (the floor, prev_best, forever),
  `accepted_commits` / `previous_best_score` in `gettraininginfo`, saved round results carry the two new numbers
  (older six-field lines are only trusted before phase 10).
- **Tests:** `tables_test.py` (node tables = reference, fresh weights recomputed, text table and sizes, the floor's
  arithmetic); `schedule_test.py` (builds `harness/advance.cpp` against the node's libraries: 20,000 random rounds
  node = reference; the floor; beat-the-previous; subjects in order and again; nothing ends from FOREVER; merged
  rounds count every commit); `merge_test.py` (regtest, now also compares the new counters, and after a restart).
  Not run: `e2e_test.py` through these phases (it would train the 126M–573M models on regtest).

### Activation

Behind one new height, `training_slm_height` (`PARAMS SLM`; regtest `-testactivationheight=trainingslm@N`), **unset
(never) on main and testnet** until the user schedules it. It must be after tok-t3 can finish. From
`training_forever_height` (`PARAMS FOREVER`; 20,000,000 on main and testnet, regtest
`-testactivationheight=trainingforever@N`) no phase ends. At 2-minute blocks block 20,000,000 is about 76 years
after launch.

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
| Deposit | A v3 commit has output 2 = `OP_RETURN "SHBD"` (6a0453484244) worth ≥ `DEPOSIT` (main/test 10 SHBC, regtest 1), halving with the block subsidy from v0.2.4 (`deposit_for`: 10 SHBC on main until block 1,050,000, then 5, and so on). The coins are burned when posted and **re-issued by the coinbase** if the trainer ends in good standing, so no covenant or new script is needed. |
| Escrowed pay | Round e's trainers are paid in every block of round **e+2** (v2: e+1). A round of pay is at stake, not just the deposit. |
| Dispute | `"SHBT" 03 'D' epoch:u32 target_txid:32`, posted in the **commit window of round e+1** against any commit of round e (an accepted one: "this is fake"; a rejected one: "this was good", i.e. an appeal). Output 1 = bond `OP_RETURN "SHBD"` ≥ `BOND` (main/test 1 SHBC, regtest 0.1); output 2 = where a refund/reward goes (≤ 34-byte script, not OP_RETURN, ≥ `MIN_TICKET`). Only the first dispute per target counts; at most `MAX_DISPUTES` (50) per round. |
| Jury | The hash of round e+1's last commit-window block picks J = min(5, m, slices) jurors from round e+1's m commits (sorted txids, rotating start like v2) and J distinct slices of the target. Jurors answer in their normal round e+1 verdict transaction (same entry format: a pass must reveal the slice witness). |
| Final outcome | No dispute: round e's v2 outcome stands. Dispute: the target is good iff 2 × valid jury passes > J. |
| Duties | A juror that leaves out a jury job, forges a pass, or fails a target the jury found good is undutiful in round e+1 (same as a bad checker). A round e checker that failed a target finally found good is undutiful in round e. |
| Paid (round e+2) | Commits of round e that are finally good and dutiful: equal split of 25% of the subsidy, as in v2. |
| Settlement in the first block of round e+2 | Paid trainers receive their deposits first. Starting at the activation round, eligible unpaid trainers receive their deposits next in ascending commit txid order. Both groups share the 1,000-deposit limit. Dispute payments follow in target txid order. A winning dispute returns the bond plus the target’s deposit if an accepted commit was found fake. |

### Proposed deposit protection from round 168

The node and trainer use the **commit round’s first block** to determine eligibility. This branch sets the
main and testnet4 cutoff to block 10,080. The first affected settlement is block 10,200. Earlier commits
retain the old rules, including when their disputes or payments occur after the cutoff. There is no catch-up payment.

When a trainer’s own commit passes final review, an incorrect ordinary FAIL vote alone costs the round reward.
The trainer keeps the deposit even after multiple such votes. The chain cannot distinguish a deliberate FAIL
from an unavailable checkpoint. This reduces the cost of deliberate false votes. Missing or forged checks,
failed jury duties and rejected work still disqualify the deposit. Appeal bonds remain separate.

This changes block validity. Coordinate the node and mining upgrade before activation. Older nodes reject
blocks that include additional deposit payments. Update trainers with the matching protocol for accurate reporting.
Use `v3_test.py --legacy` and `v3_test.py` to compare settlement before and at activation on regtest.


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
