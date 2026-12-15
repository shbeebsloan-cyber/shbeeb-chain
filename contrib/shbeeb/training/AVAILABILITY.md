# Unshared checkpoints must not stall training (design, not built)

Status: built 2026-12-15, **not scheduled**: `training_fallback_height` (`FALLBACK` in protocol.py) is unset on main and
testnet until an activation height is agreed and announced. Implemented as its own activation flag, not a new message
version: commits already name their base, so no transaction format changes. Regtest: `-testactivationheight=trainingfallback@N`;
test: `fallback_test.py`. Replaying all 114 mainnet rounds gives identical models, accepted commits and payouts.

## What went wrong (rounds 107 to 110)

- Round e trains from base B_e = the average (merge) of round e-1's accepted final checkpoints. Anyone who wants to
  commit in round e must first download **every** one of those finals.
- One operator ran ~10 trainers. Their home upload hit its limit, so 5 of round 107's finals (and 9 of round 108's)
  never reached anyone else.
- Their own machines could see the files, so their own checkers passed each other, and their commits were accepted.
- Nobody else could build B_108 or B_109, so nobody else could commit. Round 109 had 0 commits, which carries the base
  forward unchanged, so it was **still** the unbuildable one. It only cleared when the files finally trickled out.

The chain can't prove a file is unavailable: "I couldn't download it" can be true, a lie, or my own bad connection.
So the rule has to keep the network **live** without trusting such claims.

## Threat model

- **In scope:** honest operators with bad uploads, crashes, or nodes that go offline right after committing. Honest
  people outside that operator, however few, must be able to keep training and earning, and the network must recover
  on its own within a few hours.
- **Out of scope:** an attacker with more accepted commits than everyone else. Majority checking is already the
  security assumption (they could pass their own fake work), so this design doesn't try to beat that, only to make
  sure it can't *freeze* everyone else.

## The rule (v4)

### 1. Fallback commits

A round-e commit names its base (commits already carry `base`). In v4 it may name either:

- the **main base** B_e (as today), or
- the **fallback base** F_e:
  - if round e-1 had accepted fallback commits, F_e = the merge of those (the fallback line continues);
  - otherwise F_e = B_{e-1}, the base the previous round trained from. Its parts were downloaded by everyone who
    committed last round, so it is very likely available.

  This keeps a second line alive for as long as the main line's files are missing, instead of pointing every round's
  fallback at a base that is itself unbuildable.

Fallback commits are checked exactly like main commits (same assignment pool, same slices, checked against F_e), so
main and fallback trainers check each other. Accepted fallback commits are **paid** like any other: honest people
stuck behind a missing file still earn.

### 2. Which line becomes the next base

At the end of round e:

- If the main line has at least one accepted commit and **no fewer than** the fallback line, B_{e+1} = merge of the
  main line's accepted finals (as today). Accepted fallback finals are paid but not merged.
- Otherwise (the fallback line has more accepted commits), B_{e+1} = merge of the fallback line's accepted finals.
  The main line's unshared work is dropped from the model, but still paid if accepted.

Counting accepted commits isn't Sybil-proof, but nothing here is: it uses the same assumption as checking already does.

### 2b. Checking across lines (found by the test)

A fallback trainer assigned to check slice 0 of a main-line commit has to start from the main base, which is exactly
the model it couldn't get, so it votes FAIL. Under the old rule a FAIL on a commit the majority passed costs the
checker its pay. v4 excuses that one case: a FAIL on **slice 0 of a commit on the other line** doesn't count against
the checker (the vote still counts toward the commit's result). Every other slice starts from the committer's own
checkpoints, so failing those is judged as before. Applied both per round and in v3's final pay.

### 3. Rollback on an empty round

If round e has **no commits at all** (main or fallback), the next base rolls back one level instead of carrying
forward: B_{e+1} = F_e (i.e. B_{e-1}). Each further empty round rolls back one more level, never past the fresh model
of the current phase (which anyone can make from scratch).

So even if several levels of files are missing, the network walks back to something people have, one round (60
blocks, ~2 hours) per level. Today an empty round carries the broken base forward forever.

### 4. Client changes that ship with it (and some before it)

Built 2026-12-14 (no fork needed): the uploader warning, the hold-off and own-files-first. The automatic fallback
needs v4, because today's nodes reject a commit that names any base other than B_e.

- Node: files imported with `importtrainingfile` are marked own (in memory, until pruned or the node restarts).
  They skip the per-peer and `-trainingservemb` limits, and `listtrainingfiles` reports `own`, `requested_groups`
  (distinct outside networks that asked) and `served_bytes` (sent to them). LAN, loopback and 100.64/10 (Tailscale)
  peers don't count as outside.
- Trainer: `participant.upload_backlog()` = own files someone outside asked for that haven't gone out in full. If any,
  it warns and holds off committing until block 10 of the commit window, then commits anyway with a warning. With an
  older node the fields are missing and nothing changes.

These need no fork and can go out first:

- **Trainer picks its base automatically:** try B_e until the middle of the commit window; if it can't build it by
  then, train from F_e and commit as a fallback. Log why.
- **Checkers already FAIL a final that never arrives** (commit 485e103). With fallback trainers in the same checker
  pool, honest outsiders now actually get assigned to the main line's commits, so unshared finals start failing.
- **Uploader warning:** the trainer checks how many distinct peers have fully downloaded its last finals. If none
  outside its own IP range has, it says so loudly ("your upload can't keep up"), and it waits before committing the
  next round instead of piling up more unshared work.
- **Own finals first:** a node serves its own trainers' finals before anything else, with no daily cap.

## How the 107-110 stall would have gone under v4

- Round 108: the other trainers can't build B_108 by mid-window, so they commit from F_108 = B_107 (its parts were
  public). They are paid. Main line: 10 accepted, fallback: 2, so main still wins and B_109 is the main merge.
- Round 109: outsiders continue their own line: F_109 = the merge of their round-108 fallback finals, which they
  shared. They keep working and earning, they just aren't in the model yet.
- As soon as the big operator stops (as happened in 109), the fallback line has more accepted commits and its merge
  becomes the next base **that same round**, so no 3-hour freeze.
- And with the client warning, that operator would have seen the problem at round 107 instead of finding out on Discord.

## Costs and open questions

- **Consensus change:** new version v4, activation height announced a few days ahead; old nodes split at that height.
- **Merge code:** one more case (choose a line), plus a parent link per base for the rollback. Every node already
  computes B_{e-1}, so no new data is needed.
- **Fallback isn't free work:** a fallback trainer trains from an older model. If the main line keeps winning, their
  work is paid but never merged. That is the price of not freezing.
- **Two lines per round** means checkers need both bases' files; a checker only downloads the line it's assigned to.
- **Decided:** the fallback line needs at least 2 accepted commits (and more than the main line) to take over.
- **Trade-off:** a round with no commits at all rolls the base back even if it was fine (the chain can't tell "nobody
  could build it" from "nobody was online"). The cost is the progress of one round per empty round; lineage is at most
  8 deep. If quiet rounds become common, a later change could require 2 empty rounds in a row.
- **Saved results:** nodes keep the fallback head and lineage in `blocks/training_rounds.txt`; lines from older builds
  are ignored, so the first start after upgrading recomputes every round from the chain once (a few seconds today).
  This also fixes an old bug where nodes restored different "accepted commits in this phase" counters (only used
  from phase 10, and reset at every phase change, so it never split the chain).
- **Open:** phase changes (new model starts fresh) end any rollback: F_e is never older than the phase's fresh model.

## Tests to write

- A replay of the 107-110 situation in the regtest harness: one operator withholds, outsiders fall back, are paid,
  and take over the round after the operator stops.
- Rollback: two empty rounds walk back two levels; never past the phase's fresh model.
- Old rounds (before v4) are unchanged: the full chain still replays to the same bases.
