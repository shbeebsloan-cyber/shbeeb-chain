# Fair checks

New in v0.2.11. Each rule starts at the block below.

| Rule | Parameter | Main and test network |
|---|---|---|
| Payouts and refunds go only to standard addresses | `training_scripts_height` | block 18,600 (round 310) |
| Everything else on this page | `training_fair_height` | block 21,600 (round 360) |
| A block's time may be at most 10 minutes ahead of a node's clock | `block_time_limit_height` | block 21,600 |

Rounds that started before a height keep their old rules for good, so the existing chain gives the same result from its first
block. On regtest: `-testactivationheight=trainingscripts@N`, `trainingfair@N`, `blocktimelimit@N`. The rules are written
twice, in `src/node/training.cpp` and `protocol.py`, and must agree exactly.

## Standard addresses only

A commit's or a dispute's payout output must be P2PKH (`S…`), P2SH, P2WPKH, P2WSH (`shb1q…`) or P2TR (`shb1p…`). Anything else
is not an entry: no pay, no refund. Miners' block templates leave such entries out at any height.

## One training, one entry

The batches a trainer must train on are drawn from the hash that opens the round, the payout address **and the coin that pays
for the commit** (the outpoint of its input 0): the seed is `<hash>:<payout script hex>:<txid>:<vout>`. The trainer picks and
keeps that coin before training. A coin is spent once, so the same training can't be entered several times: a copy, paid with
another coin, is checked against other batches and fails. Before this height the seed had no coin in it, and copies were paid.
Nodes don't check this (they can't train); the trainers do, when they repeat slices.

## Who checks what

Every commit has up to 3 checkers. For each seat the round's trainers are put in an order of their own:

    SHA256(hash of the last block of the commit window || "seat" || seat || commit txid), smallest first

and a commit is checked by the trainer after it in that order (the next one that doesn't check it already). So each trainer gets
about one job per seat, and knowing one of your checkers says nothing about the others. Seat 0 always repeats the **final**
slice, the one that makes the checkpoint; the other seats repeat different earlier slices. With only two trainers there is one
checker, who repeats two slices: the final one and an earlier one drawn at random, so a cheater can't know which will be looked at.

A PASS can carry a score, whichever slice it is for. The highest possible one is every held-out token predicted with certainty
(`max_score`); a higher one makes the check `forged`: it counts for nothing and the checker loses the deposit, as with a wrong
fingerprint. A round's score is the **middle** one of all passed checks of its accepted commits (of an even number, the lower of
the two), so one checker can't move it; a score of 0 means "none" and is left out. When only two checks of accepted commits carry a score (as with two trainers), the sender of one can still
lower it, but not raise it. The score decides when training moves on and, past 1,000 trainers, who is paid; not how much.

## The next model

It merges the commits whose final slice passed, that no checker failed, that most of their checkers passed and whose trainer did
their own checks. This is decided at the end of the round, as before; what follows is about money only.

## Second checks (round e+1)

These slices of round e are repeated by trainers of round e+1:

1. each slice a checker failed, and each final slice whose checker never answered (when more than half of the commit's checkers
   would have answered with it; with only two trainers, each of the two slices that wasn't answered): 3 second checkers;
2. each slice a dispute names (at most 50, first come first served): a jury of 5.

No trainer is given more than 6 slices to repeat. The first kind goes first; what is left over is not judged and stays open.
Someone who doesn't repeat a slice they were given loses the round's pay, not the deposit, so nobody can buy disputes to make
others lose theirs.

Verdict on a slice:

* failed by a checker: **false** when at least two of the second checkers say FAIL and they outnumber the PASSes; **true** when at
  least two say PASS and they outnumber the FAILs; otherwise open. The first FAIL itself doesn't count: its sender may be drawn
  as a second checker too, and nobody can tell, so counting it would let one trainer be two witnesses;
* a final slice nobody answered for: the same, but one unopposed PASS is enough;
* named by a dispute: **false** when most of the jury (and at least two) say FAIL, **true** when most say PASS, otherwise open.

One false slice fails the whole commit. Nobody loses anything over a FAIL or a PASS before that.

A dispute is the 36-byte message of before plus the slice (u16), with a burned 1 SHBC bond, sent in the commit window of round e+1.

## Money (round e+2)

* **Deposit back**, unless a slice was proven false, or the trainer skipped checks of the round's own commits, or forged any. When fewer than half of all the
  round's checks were made, skipping costs nothing: the network was in trouble, not the trainer.
* **Pay** for accepted commits that weren't proven false, whose trainer's own verdicts turned out right. A checker whose verdict
  a second check overturned gets no pay for the round but keeps the deposit. (Someone who passed another slice of the same
  commit is not affected: nobody proved that slice false.)
  A FAIL with score 1 means "I could not get the files". When most of a commit's checkers say so, and at least two of them, they
  keep their pay even if the second checkers do get them: the trainer shared them too late.
  When nobody can settle a FAIL, because the next round has fewer than three trainers or more slices to repeat than places, it
  pays neither side.
* **More than 1,000 trainers**: the 1,000 best scores are paid; everyone else who was honest still gets the deposit back.
* **A cheater's deposit is burned.** Half of it goes to the first dispute that proved the lie, only if the lie wasn't
  already found by a second check (after a checker's FAIL, or because nobody answered for the final slice); the other half, or all of it, stays burned. So cheating always costs at least half a deposit, even for
  someone who reports themself.
* **Bonds**: back for every dispute that was right, however late, and for those nobody could judge. Lost when the slice was true.
* Refunds start in the first block of round e+2, at most 1,000 a block, commits in txid order, then disputes in the order of the chain.

## Limits of this design

* Until block 18,600 a miner can still put entries with costly scripts into their own blocks, and if those are repaid before
  18,600 the chain stops there, as in every version so far. From 18,600 on such entries are never paid, whenever they were made.
* With two trainers, or before a round of fewer than three, one cheater can keep everybody from being paid, every round, for the
  price of the fees: nobody is left to say who is right, and burning a deposit there would hit honest trainers just as well.
* It counts trainers, not people. Someone who runs most of a round's entries, each with its own deposit, can outvote the others
  in second checks and juries. The random seats make that expensive, not impossible.
* One false FAIL keeps an honest commit out of the next model, because the model can't wait for the second check. Two checkers
  of one commit who both say "I could not get the files" even keep their pay, so for them it is free. If one of the
  three second checkers helps the liar and another says nothing, or two help, that commit isn't paid; it takes two false FAILs
  among the second checkers to burn its deposit.
* In the two hours before block 21,600, miners with most of the hash rate could push the chain's clock ahead as today; the new
  10-minute limit would then make new blocks wait until real time catches up, once, for at most about 1 h 50 min.
* The draws use the hash of the last block in which commits can be sent. Whoever finds that block sees the draw first and can
  throw the block away to get another one, for the price of its reward and only if nobody else finds one before they do.
* Nodes can't run the training themselves: they only count what trainers say.
* A PASS is proven with a fingerprint only the replay gives, but everyone who repeats one slice sends the same one, so whoever
  sees another's PASS first could copy it instead of replaying. Such a PASS is an unproven vote, as every FAIL is; if the
  majority says otherwise it costs that trainer the round's pay.
* When fewer than half of a round's checks are made, all deposits come back, also those of trainers who sent none on purpose. So
  someone with most of a round's entries can keep the others from being paid for the price of the fees and the locked coins.
* With very few trainers, a handful of disputes (1 SHBC each, back if nobody can judge them) can give each of them up to 6 extra
  slices to repeat. Who can't finish them loses the round's pay, never the deposit.
* Disputes cost 1 SHBC each to try. Someone willing to lose up to 50 bonds a round can fill all 50 places before others do.
  A dispute that isn't a valid one (no such commit or slice, or past the 2,000th of the round) isn't read, and its bond is lost.
* An earlier slice nobody checks or disputes can still be false. A commit's 3 checks cover 3 of its slices.
