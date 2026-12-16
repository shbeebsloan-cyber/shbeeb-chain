# Delta sync and subject experts (design)

Status: 2026-12-16. **Part A is built and shipped in v0.2.2** (see "Part A as built"). **Part C is built** as parallel
expert lanes (see "Part C as built"), scheduled from block 15,000 in v0.2.3 (experts begin once Shbeeb AI 3 ends).
**Part B passed its gate and is built** (see "Part B as built"), scheduled from block 18,000 in v0.2.4, for tok-t2 and
every model after it.
Three parts, in build order:

- **A. Delta transport.** Send checkpoints as the difference from a model the receiver already has. Lossless, no
  consensus change, node and trainer upgrade only.
- **B. Compressed updates.** A consensus rule that rounds each commit's final change to a coarse grid, so it
  compresses much further. Only if an experiment shows the model still learns as well.
- **C. Subject experts.** The subject phases after Shbeeb AI 3 each train their own copy of AI 3 (an expert)
  instead of one model in turn, plus a small router that picks the expert for a text. Consensus change, needs an
  activation height before the network reaches phase 13.

Not in scope: serving the models for SHBC (a separate design, since inference can't be checked by replay), and
training a 24B model from scratch (about 500 billion tokens; the network trains a few million a round today).

## Why: what has to move each round

Checkpoint sizes (`ptrain.checkpoint_size`, int16 masters):

| model | weights | checkpoint |
|---|---|---|
| tok-t2 / Shbeeb SLM | 126M | 252 MB |
| tok-t3 / Shbeeb AI 2 | 319M | 640 MB |
| Shbeeb AI 3 | 572M | 1,146 MB |

A commit names a checkpoint after every slice (10 per commit). Checkers start from the slice before theirs, so
besides the final, up to 3 of those also have to reach someone, and the next round's base is the average of every
accepted final. For AI 3 with 10 trainers that is 10+ GB leaving trainers' machines every 2 hours, on home upload
links. Rounds 105–107 stalled on 10 MB checkpoints.

**Measured (mainnet round 118, byte-v2, 10 MB, int32 masters):** one trainer's final against the round's base
(the average of round 117's 25 finals): 92.8% of weights changed, median change 443 (p99 3,936). Lossless delta
(difference, zigzag, LZMA): **3.4 MB, 2.8× smaller** than the checkpoint (the checkpoint alone compresses to 6 MB,
1.7×). So a lossless delta helps but is no 10× fix: training changes almost every weight a little. Transformers
with int16 masters haven't been measured; part A starts by measuring them on testnet.

## A. Delta transport (no consensus change)

**Delta file.** `"SHBD" 01 | base_fp:32 | target_fp:32 | codec:u8 | body`. The body is the target's weights
minus the base's, per tensor in `ptrain.to_bytes` order, zigzag-encoded at the master width, then compressed
(codec 1: zstd level 19 if the node can link it, else codec 2: LZMA in the trainer only). Lossless: applying it to
the base gives the exact target bytes, which are checked against `target_fp` (whole checkpoint or piece index)
before use, so a bad delta can't do more than waste a download.

**Which deltas.** For each commit the trainer writes:
- final against the round's base (what the next round's merge needs, and what most traffic is);
- slice checkpoint *s* against slice *s-1* (what checkers need). Slice checkpoints are only a few steps apart
  (1 step for AI 3), so these should be much smaller than a final's delta; measuring this is step 1.

**Finding them.** The commit's existing `url` field (up to 255 bytes, today always `p2p`) becomes
`p2p delta:<manifest-fp>`. The manifest is a small file listing (target_fp, base_fp, delta file hash, size) for
each delta. Old nodes ignore the text; new nodes add the manifest and the deltas to the files they want (the same
WantedFiles path, ahead of full checkpoints), and keep serving full checkpoints as before.

**Who rebuilds.** The trainer (Python) rebuilds checkpoints from deltas, verifies the fingerprint, and imports the
full checkpoint into its own node with `importtrainingfile`, so the node can serve it whole to peers that need it
(new trainers, anyone without the base). The node itself never decodes models. If a delta is missing or bad, the
trainer waits for the full file exactly as today (with v4, falls back after FALLBACK_WAIT).

**Expected gain.** 2–3× on finals from the measurement above. Unknown and probably larger on slice-to-slice
deltas. This alone does not make AI 3 comfortable on home links; part B is what could.

**Tests.** Unit: delta round-trip for every arch (exact bytes, fingerprint). p2p_files_test with deltas preferred
and with a corrupt delta (must fall back to the full file). Measure real ratios for tok-t2 finals and slices on
testnet before shipping.

### Part A as built

- `ptrain.delta_record` / `apply_delta`: header `"SHBR" 01 | base_fp | target_fp | width | codec | nweights`, body =
  weights minus the base's, zigzag at the narrowest width, split into byte planes, zlib level 6 (as small as LZMA
  preset 6 on mainnet data, ~13x faster: about a minute for an AI 3 checkpoint on one core). Rebuilds are checked
  against the target fingerprint; a wrong base or corrupt record is refused.
- Every checkpoint of a commit gets a record against the commit's starting model (not slice to slice: on byte-v2 a
  60-step slice's delta is as big as the whole round's, so chaining would cost more than full files). Records travel
  as pieces + index; the manifest (36 bytes per checkpoint: record index hash + size) is named in the url as
  `p2p delta:<hash>:<size>`. `SHBEEB_DELTAS=0` turns writing them off.
- Node (`TrainingWantedFiles`, policy only): fetches manifests; for each checkpoint it needs that has a record, fetches
  the record and holds the full file back for `BLOB_LATER_DELAY` (10 min); checkpoints of commits whose manifest it
  doesn't have yet are held back too. What it wants is also recomputed every minute, not only on a new block.
- Trainer (`Participant._get`): if its node lacks a checkpoint, it fetches the record (up to `DELTA_WAIT`, 5 min),
  rebuilds from the base, checks the fingerprint, and imports the full file so its node shares it whole; otherwise
  the full file as before.
- Cost: the trainer keeps a copy of the round's starting model while training (AI 3: about 2.3 GB more RAM).
- Tests: `delta_test.py` (unit round-trips for byte-v1/v2 and tok-t1; three nodes: the checker's node fetches only the
  delta, holds the full file back, rebuilds exactly). `fallback_test.py` now deletes a lost checkpoint's delta too
  (with only the full file gone, trainers rebuilt it from the delta instead of falling back). All training tests pass.
- Not measured yet: real ratios for transformer checkpoints (the RTX 3060 server went offline mid-run).

## B. Compressed updates (consensus, only if the experiment passes)

**Rule.** For a commit in a compressed phase, the committed final is not the raw training result but
`base + Q(result - base)`, where per tensor `Q` rounds the change to a multiple of a power-of-two step `2^k`
(k chosen so the tensor's largest change fits in 4 bits signed, using the same deterministic stochastic rounding
the trainer already uses, seeded from the epoch seed and the commit's script). Trainers apply `Q` before
committing; checkers replay the last slice, apply the same `Q`, and compare. Still exact and checkable by replay.

**Size.** 4 bits a weight before compression: an AI 3 final delta of about 290 MB, roughly 150–250 MB after
compression, against 1,146 MB today. With 25 trainers the merge averages 25 independent rounding errors, which
shrinks the noise about 5×.

**Gate.** Before any activation: rerun `merge_experiment.py` style training (tok-t2 size, 20+ rounds, 4+ trainers)
with and without `Q`. Ship only if the compressed run's held-out score stays within 2% of the exact run's. If it
doesn't, try 8 bits (half the gain) before dropping part B.

**Activation.** Its own flag like v4 (`training_compress_height`), and only for phases from Shbeeb SLM on.

### The gate (RTX 3060, 2026-12-16)

`compress_experiment.py`: tok-t2 (126M weights), 4 trainers x 20 rounds of 60 steps, exact vs rounded finals from
the same fresh model and trainer seeds, each round's next model the average of the 4 finals.

| | final score (round 20) | vs exact | one final's change |
|---|---|---|---|
| exact | 59,289,657 | | ~157 MB (part A record) |
| 4 bits | 60,275,201 | +1.7% | ~28 MB |
| 8 bits | 63,876,007 | +7.7% | ~81 MB |

Both pass. Scores move about 10% from round to round in every run (exact: 64.4M at round 15, 59.3M at 20), so
read this as no measurable loss, not a gain. 4 bits is the rule.

### Part B as built

- `protocol.compress_on(e, p, phase)`: rounds from `COMPRESS` (main/testnet 18,000, v0.2.4; node
  `training_compress_height`, reported as `schedule_rule.compress_height`) in phases from `CPHASE` (8, tok-t2; regtest
  0, so tests use byte-v1). Earlier phases (the byte models, tok-t1) are small and stay exact.
- `ptrain.compress(base, result, seed)`: per tensor, the smallest shift k that fits the largest change in 4 bits
  signed; stochastic rounding with u from `splitmix(sha256(seed:name))`; clip to [-8, 7] and the masters' range. Integer
  math only. The seed is `"<commit seed>:q"` and the base is the commit's own base (its lane's or fallback model).
- Trainers apply it to the final checkpoint only (the last slice's end); slice checkpoints stay exact. The witness
  (the step before the end) is unchanged. Checkers replaying the last slice load the commit's base (cached), replay,
  apply `compress`, and compare; a raw final from a build without part B fails that check.
- Records: `delta_record` picks codec 2 when every tensor's change is q << k with q in 4 bits: per-tensor k (a byte
  each), then q + 8 as nibbles, zlib. About 6x smaller than codec 1 on real training. Builds without part B can't read
  codec 2 and fall back to the full file. The node never decodes either.
- Merging, scoring, payouts, lanes and v4 are unchanged: the next model averages the (compressed) finals.
- Tests: `compress_test.py` (regtest: raw finals before, compressed after, codec 2 records rebuild exactly, honest
  compressed finals pass, an old trainer's raw final fails the last-slice replay). The reference still matches the
  mainnet node on every round.

## C. Subject experts (consensus)

**Today (phase 13 on).** Each subject phase (AI, Crypto, Retail, Code, Science, Math, Finance, History) fine-tunes
the model the previous subject left, so the one model drifts toward the last subject trained.

**Proposed.**
1. **Trunk.** The model at the end of phase 12 (Shbeeb AI 3) is the trunk. Its fingerprint is fixed by the chain
   when phase 12 ends.
2. **One expert per subject.** Subject phase *k*'s first round starts from the trunk (first cycle) or from that
   subject's own last model (later cycles: "Shbeeb AI Crypto 2" continues the Crypto expert), never from another
   subject. Expert *k* is that phase's final model. Training, checking, merging, payouts and v4 fallback work as
   in any phase; only where a phase starts changes.
3. **Scoring.** Each expert is scored on held-out windows of its own subject. A subject phase can't end until its
   expert beats the trunk on that subject (like BEAT_PREVIOUS, against the trunk's score on the same windows).
4. **Router phase.** After the first cycle, one more phase trains a small classifier (tok-t1 size, ~17M weights,
   a few MB) that reads a text window and predicts which subject's data it came from. Labels come for free: every
   training window already comes from a known subject text. Scored on held-out accuracy, checked by replay like
   any phase.
5. **Using it** (off-chain, in the playground and on Hugging Face): the router picks the top 1–2 experts for a
   prompt; their next-token probabilities are averaged, weighted by the router. About 4.6B weights in total (8
   × 572M), but any one answer runs one or two experts, and a trainer only ever holds one.

**Why not a token-level mixture (one model with expert layers).** Training the router and experts together needs
the whole 4.6B model in one place every step, which no home trainer can hold. Per-subject experts from a shared
trunk (published as "branch-train-merge") keep every training step at 572M.

**Bigger experts later.** ~1.3–1.5B experts would need a new architecture pretrained from scratch (fresh weights,
many times AI 3's tokens), and 16 GB cards would be near their limit. Revisit once the network's throughput on AI 3
is known.

**Parallel experts (later, optional).** All 8 experts could train at once, each trainer picking one (a field in the
commit; per-expert lines like v4's). With about a dozen trainers today that leaves 1–2 per expert, below v4's
minimum of 2 for a line, so experts train one at a time first.

**Activation.** A new flag (`training_experts_height`) that must be set before the network reaches phase 13.
Mainnet is in phase 2 (byte-v2) at round 119, so there is time; it would ship in the same release as part B or a
later one.

### Part C as built: parallel expert lanes

The sequential plan above (one expert at a time, then a router phase) became parallel lanes, so the network's speed
grows with the number of trainers instead of being stuck at one model per round:

- **Activation.** `training_experts_height` (`EXPERTS` in protocol.py), from phase `training_experts_phase`
  (`XPHASE`: 13 on main and testnet, the end of Shbeeb AI 3; 0 on regtest so tests can use byte-v1). Main and
  testnet: block 15,000 (v0.2.3). Nodes without part C split off only when experts actually begin.
- **Lanes.** From then on every round trains `LANES` = 9 models side by side: lane 0 is the general model (the usual
  base, fallback and schedule state, now on the talk mix at half the learning rate) and lane k is the expert on
  `SUBJECTS[k-1]` (its mix at half the learning rate, `ptrain.lane_spec`). In the round experts begin, lane k's
  model is the general model under the name `lane_alias(k, base)` = SHA256("SHBX" || k || base): the same weights,
  so a commit's base always says which lane it trains (no change to the commit format). Nodes record that trunk and
  fetch its file for any lane still on its alias.
- **Per lane.** Each lane averages its own accepted commits (merge ids as before) and follows its own v4 lines
  (fallback = its fallback head or its newest earlier base; the fallback line needs 2 accepted and more than the
  main line). Lanes never roll back: an empty lane may only lack trainers, so it keeps its model. No phase ends
  again (`advance` stops at the experts phase); each lane keeps its own score history (`scored_rounds`, `work`,
  `best` in `gettraininginfo`'s `experts`).
- **Shared.** Checking assignments, payouts, deposits and disputes cover all the round's commits together, as
  before: a checker may replay a commit of another lane (its model and subject text). A FAIL on slice 0 of a commit
  with another base is excused (v4's rule already covers it). Every accepted commit is paid the same share.
- **Which lane a trainer trains.** Fixed per trainer, from a hash of its wallet name, so trainers spread evenly and
  each keeps its lane's model and deltas; `shbeeb_trainer.py --expert crypto` (or `general`, or any subject) picks
  one.
- **Saved results.** Lines with lanes start with `x` (older builds skip them) and end with the lanes and the trunk.
- **Router.** Not on chain. The playground can let the user pick an expert, or route with a small classifier trained
  off-chain on the frozen subject texts; it can move on chain later if it proves useful.
- **Tests.** `experts_test.py` (regtest, 6 trainers on 3 lanes: experts begin, cross-lane checks, a fallback within a
  lane, an empty lane keeps its model, the phase never ends, node = reference for models, lanes, payouts, and after a
  restart). The refactored reference still matches the mainnet node on every round so far.
- **What it means for speed.** Tokens trained per round grow with the number of trainers: 9 models move at once,
  and within a lane more trainers average into a better step. Data is the next limit: each subject's frozen text is
  a few to 125 MB, so long runs will need bigger texts added by a coordinated upgrade (new `CORPORA` entries).

## Build order

1. Measure tok-t2/tok-t3 final and slice-to-slice delta ratios on testnet (a day).
2. Part A: delta files, manifest in `url`, node fetch policy, trainer rebuild and import, tests. Node and trainer
   release, no activation height.
3. Part B experiment; if it passes, implement behind its own flag.
4. Part C: trunk/expert start rule, per-subject scoring, router phase, node and Python reference, tests
   (a short e2e from phase 12 on regtest with tiny steps); then the release with an activation height.

## Decisions for the user

- Part A first, with no consensus change: yes or no.
- Part B only if the 2% gate passes (or a different bar).
- Part C: switch the subject phases to per-subject experts, plus the router phase.
- Keep "no serving on the network" for now; paid serving gets its own design after experts exist.
