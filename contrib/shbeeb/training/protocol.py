"""Shbeeb proof of training (v1 and v2): the consensus rules as a reference implementation.

Everything here is computed from chain data only (plus, for trainers and checkers, the exact trainer in
ptrain.py). The node's C++ ledger must give the same answers; tests compare the two.

Round (epoch) e covers heights [e*L, (e+1)*L).
  commit window  [e*L, e*L + L/2)   trainers post commits
  check window   [e*L + L/2, (e+1)*L)   assigned checkers post verdicts
  rewards        every block of round e+1 pays round e's accepted trainers SHARE_PCT% of the subsidy.

Transactions (output 0 is OP_RETURN with the payload):
  commit:  "SHBT" 01 'C' epoch:u32 base_fp:32 nslices:u16 fps:32*nslices url_len:u8 url
           output 1 = the trainer's ticket (>= MIN_TICKET); its scriptPubKey is where rewards go.
  verdict: "SHBT" 01 'V' epoch:u32 target_txid:32 slice:u16 result:u8 score:u64
           input 0 must spend the checker's own ticket (checker_commit_txid:1), proving who checks.
Integers are little-endian; txids are in display (RPC) byte order.

v2 (rounds starting at or after PARAMS[...]["V2"]; payload version byte 2) closes v1's lazy-checker hole:
  commit:  "SHBT" 02 'C' epoch:u32 base_fp:32 nslices:u16 fps:32*nslices wits:32*nslices url_len:u8 url
           wits[s] = SHA256(fingerprint of the model one step before the end of slice s). The trainer keeps that
           fingerprint to itself, so only someone who replayed the slice can reveal it.
  verdict: "SHBT" 02 'V' epoch:u32 count:u8 then count entries of
           target_txid:32 slice:u16 result:u8 score:u64 [reveal:32 if result is pass]
           one transaction covers all of a checker's jobs; input 0 spends its ticket (so only one ever counts).
  Each commit gets k = min(3, n-1) checkers on k different slices. A pass counts only if SHA256(reveal) matches
  the commit's wit for that slice. A commit is accepted when 2 * valid passes > k. A trainer is paid if it is
  accepted and did its own duty: an entry for every job, no forged pass, and no fail on a commit that was
  accepted (a griefing fail). The score of an accepted commit is the lowest score among its valid passes.

v3 (rounds starting at or after PARAMS[...]["V3"]; payload version byte 3): deposits, escrow, disputes.
  commit:  same as v2 with version byte 3; output 2 = deposit, script OP_RETURN "SHBD" worth >= deposit_for(height) (DEPOSIT, halving with the subsidy). The deposit
           is burned and re-issued by the coinbase if the trainer ends in good standing.
  verdict: same as v2 with version byte 3; may also carry jury entries for disputed commits of the previous round.
  dispute: "SHBT" 03 'D' epoch:u32 target_txid:32, in the commit window of round e+1 against a commit of round e
           (epoch = e). Output 1 = bond, OP_RETURN "SHBD" >= BOND; output 2 = refund destination (like a ticket).
           First dispute per target counts, at most MAX_DISPUTES per round.
  Jury: the hash of round e+1's last commit-window block picks J = min(JURY, m) of round e+1's m commits and J
  slices of the target. The target is finally good iff 2 * valid jury passes > J; with no dispute, round e's own
  result stands. Jurors have the same duties as checkers (in round e+1).
  Round e is final at the end of round e+1 and is paid in round e+2: SHARE_PCT% of every block's subsidy to its
  finally-good, dutiful commits; in round e+2's first block, refunds: their deposits, and each winning dispute's
  bond (plus the target's deposit if it was an accepted commit found fake). The shared model and the schedule still
  follow round e's own result. From DEPOSIT_PROTECTION, an incorrect ordinary FAIL alone costs rewards only.
  Deposit-only returns follow paid deposits in txid order up to the shared MAX_PAYOUTS limit.

Automatic schedule (no developer key, no vote): every node measures training from chain data alone and moves
through STAGES on its own. A round's score is the score of the commit that becomes the next model; rounds with
nothing accepted don't count. In each phase the network tracks the best score so far; a round that beats it by
more than 1/GAIN is progress. A phase is complete once it has at least MIN scored rounds and PATIENCE scored rounds
in a row without progress. Then the next round starts the next phase from the last model (weights carry over):
  phase 0  pretrain  byte-v1 on corpus-v1 (held-out score on corpus-v1)
  phase 1  finetune  byte-v1 on corpus-ft-v1 at half the learning rate (held-out score on corpus-ft-v1)
  phase 2  pretrain  byte-v2 (6x larger) on corpus-v2, from its own fresh model (held-out score on corpus-v2)
  phase 3  finetune  byte-v2 on corpus-ft-v1 at half the learning rate
  the model ladder, each from its own fresh model, on corpus-v3 (public-domain English books + Python's stdlib):
  phase 4  pretrain  byte-v3 (~5.9M weights, 32-byte context)
  phase 5  pretrain  byte-v4 (~11M weights, 64-byte context)
  phase 6  pretrain  byte-v5 (~24M weights, 96-byte context)
  phase 7  pretrain  tok-t1, the first transformer (~17M weights, 128 word tokens of context), on corpus-v3 as
                     word tokens (ptrain.TOKENIZERS "tok-v1")
  phase 8  pretrain  tok-t2 (~126M weights, 256 tokens of context, GPT-2 small size), the same text and tokens.
                     Its rounds are shorter in steps (SLICE2 steps per slice instead of SLICE; a step is ~13x the
                     work), and its checkpoints travel as pieces (ptrain.index_bytes)
  phase 9  pretrain  tok-t3 (~319M weights, 512 tokens of context, GPT-2 medium's body), the last model the network
                     pretrains, the same text and tokens; SLICE3 steps per slice (a step is ~2.5x tok-t2's)
  After tok-t3 (DESIGN.md "After tok-t3"; no inference, the network only trains), on ptrain.MIXES texts:
  phase 10 Shbeeb SLM  slm-1 (~126M weights, 512 tokens of context), from fresh weights, on conversations, Shbeeb
                     Coin/Pool/AI text and general text. It can't end before FLOOR accepted commits (100 tokens
                     per weight on main: far past Chinchilla's 20)
  phase 11 Shbeeb AI 2 ai-2 (~320M, 1,024 tokens), fresh weights, the same text; can't end until its best score
                     beats the SLM's (BEAT_PREVIOUS: all three are scored on the same held-out windows)
  phase 12 Shbeeb AI 3 ai-3 (~573M, 1,024 tokens), fresh weights; can't end until it beats AI 2
  phase 13 and up (CONTINUAL): Shbeeb AI <subject>, SUBJECTS in turn and then again ("Shbeeb AI Crypto 2"), each
                     fine-tuning the model before (ai-3's weights carry over) on that subject's text mixed with the
                     conversations, at half the learning rate.
  From height PARAMS[...]["FOREVER"] (block 20,000,000 on main and testnet) no phase ever ends again: the model
  keeps training forever, on every text in turn (ptrain.FOREVER).
Phases 2 and 3 exist only for rounds starting at or after PARAMS[...]["MODEL2"] (the byte-v2 upgrade), phases 4-6
only from PARAMS[...]["LADDER"], phase 7 only from PARAMS[...]["TRANSFORMER"], phase 8 only from
PARAMS[...]["TOKT2"], phase 9 only from PARAMS[...]["TOKT3"], phases 10 and up only from PARAMS[...]["SLM"]. A
network that gets to a phase before its upgrade waits there like "complete" (no commits count, nothing is paid)
until the activation height.
When the schedule moves to a phase that trains a different model, the next round starts from that model's fresh
weights (Model(MODEL_SEEDS[model], model)) instead of the last model.
"""
import hashlib
import re
import struct

MAGIC, VERSION = b"SHBT", 1
MAX_CHECKERS = 3                # v2
MAX_PAYOUTS = 1000              # paid per round: highest scores first, ties to the lowest txid
MAX_TICKET_SCRIPT = 34          # bytes of the ticket's scriptPubKey
MIN_TICKET = 100_000            # sats; also the cost of spamming commits
JURY = 5                        # v3: jurors per dispute
MAX_DISPUTES = 50               # v3: disputes counted per round
DEPOSIT_SCRIPT = "6a0453484244"  # v3: OP_RETURN "SHBD" (deposits and dispute bonds are burned into this)
SHARE_PCT = 25                  # of the block subsidy (fees always go to the miner)
COIN = 100_000_000
NEVER = 1 << 31                 # activation height not set yet
PARAMS = {
    "main":     dict(L=60, STEPS=600, SLICE=60, HELDOUT=4, HALVING=1_050_000, V2=0, MIN=24, PATIENCE=12, GAIN=200,
                     V3=1800, DEPOSIT=10 * COIN, BOND=COIN, MODEL2=2400, LADDER=2700, MERGE=3600, TRANSFORMER=4800, TOKT2=6000, SLICE2=6,
                     TOKT3=7200, SLICE3=2,
                     SLM=8400, SLICE4=1, FLOOR=102_720, FOREVER=20_000_000, FALLBACK=12000, EXPERTS=15000, XPHASE=13,
                     DEPOSIT_PROTECTION=10080, COMPRESS=18000, CPHASE=8, RESTITUTION=18600, RESTITUTION_ROUND=204,
                     SCRIPTS=18600, FAIR=21600),   # FAIR-CHECKS.md
    "testnet4": dict(L=60, STEPS=600, SLICE=60, HELDOUT=4, HALVING=1_050_000, V2=360, MIN=24, PATIENCE=12, GAIN=200,
                     V3=1800, DEPOSIT=10 * COIN, BOND=COIN, MODEL2=2400, LADDER=2700, MERGE=3600, TRANSFORMER=4800, TOKT2=6000, SLICE2=6,
                     TOKT3=7200, SLICE3=2,
                     SLM=8400, SLICE4=1, FLOOR=102_720, FOREVER=20_000_000, FALLBACK=12000, EXPERTS=15000, XPHASE=13,
                     DEPOSIT_PROTECTION=10080, COMPRESS=18000, CPHASE=8, RESTITUTION=NEVER, RESTITUTION_ROUND=-1,
                     SCRIPTS=18600, FAIR=21600),   # as main
    "regtest":  dict(L=12, STEPS=60, SLICE=10, HELDOUT=2, HALVING=150, V2=0, MIN=2, PATIENCE=1, GAIN=1,
                     V3=NEVER, DEPOSIT=COIN, BOND=COIN // 10, MODEL2=NEVER, LADDER=NEVER, MERGE=NEVER, TRANSFORMER=NEVER, TOKT2=NEVER, SLICE2=2,
                     TOKT3=NEVER, SLICE3=1, SLM=NEVER, SLICE4=1, FLOOR=3, FOREVER=NEVER, FALLBACK=NEVER, EXPERTS=NEVER, XPHASE=0,
                     DEPOSIT_PROTECTION=NEVER, COMPRESS=NEVER, CPHASE=0, RESTITUTION=NEVER, RESTITUTION_ROUND=-1,
                     SCRIPTS=NEVER, FAIR=NEVER),
    # tests: -testactivationheight=trainingv3@N, trainingmodel2@N, trainingladder@N, trainingmerge@N,
    # trainingtransformer@N, trainingtokt2@N, trainingtokt3@N, trainingslm@N, trainingforever@N, trainingfallback@N,
    # trainingexperts@N (regtest XPHASE=0: experts from phase 0, so tests can use the small byte model)
    # trainingcompress@N (regtest CPHASE=0: compressed finals from phase 0, so tests can use the small byte model)
    # trainingscripts@N (SCRIPTS: payouts and refunds only to standard addresses), trainingfair@N (FAIR: fair checks)
    # trainingrestitution@N with trainingrestitutionround@R (RESTITUTION, RESTITUTION_ROUND): see Ledger.restitution
    # FLOOR (accepted commits before Shbeeb SLM's phase may end): main = 100 tokens per weight x 126,222,336
    # weights / 122,880 tokens a commit = 102,720 exactly; regtest 3.
}
# index = phase; ptrain.PHASES says how to train each. Frozen: append only, as a coordinated upgrade.
STAGES = [("byte-v1", "pretrain"), ("byte-v1", "finetune"), ("byte-v2", "pretrain"), ("byte-v2", "finetune"),
          ("byte-v3", "pretrain"), ("byte-v4", "pretrain"), ("byte-v5", "pretrain"), ("tok-t1", "pretrain"),
          ("tok-t2", "pretrain"), ("tok-t3", "pretrain"), ("slm-1", "talk"), ("ai-2", "talk"), ("ai-3", "talk")]
TITLES = {10: "Shbeeb SLM", 11: "Shbeeb AI 2", 12: "Shbeeb AI 3"}   # display names of the phases after tok-t3
BEAT_PREVIOUS = {11, 12}        # phases that can't end until their best score beats the phase before's (prev_best)
FLOOR_PHASES = {10}             # phases that can't end before PARAMS FLOOR accepted commits (work)
SUBJECTS = ["AI", "Crypto", "Retail", "Code", "Science", "Math", "Finance", "History"]   # phases CONTINUAL + k
CONTINUAL = len(STAGES)         # first subject phase: the last model (ai-3) keeps training, a subject at a time
UNLIMITED = 1 << 30             # stages_for value meaning every phase may train (not used since tok-t3)
MODEL_SEEDS = {"byte-v1": "shbeeb-model-v1", "byte-v2": "shbeeb-model-v2", "byte-v3": "shbeeb-model-v3",
               "byte-v4": "shbeeb-model-v4", "byte-v5": "shbeeb-model-v5", "tok-t1": "shbeeb-model-t1",
               "tok-t2": "shbeeb-model-t2", "tok-t3": "shbeeb-model-t3", "slm-1": "shbeeb-model-slm1",
               "ai-2": "shbeeb-model-ai2", "ai-3": "shbeeb-model-ai3"}   # fresh weights of each model
# Fingerprints of the big models' fresh weights (tables_test.py recomputes them; computing ai-3's takes ~40 s and
# ~5 GB, so nobody should have to just to recognise a fingerprint).
INIT_FPS = {"slm-1": "5ff03f5f9fc4e0309ff7f126ef394eb05ea6bc9257ef0001d0cd99a03d449b35",
            "ai-2": "dd977184c6fa9b9d2922dc2463fba7b9ab59c36376a13abe43bdc9e531f0a92f",
            "ai-3": "3c9ca0ff319da6fa9e3f0339e08c9423918ae82b16087a3724601a0b26af9e3b"}
SCORE_CAP = 1 << 40             # scores above this count as this in the schedule math (keeps it in 64 bits)
START_STATE = {"phase": 0, "nscored": 0, "best": 0, "since": 0, "work": 0, "prev_best": 0}
# work: accepted commits in this phase so far; prev_best: the best score of the phase before (0 for phase 0)


def phase_name(phase):
    if phase >= CONTINUAL:
        k, n = (phase - CONTINUAL) % len(SUBJECTS), (phase - CONTINUAL) // len(SUBJECTS) + 1
        return f"Shbeeb AI {SUBJECTS[k]}" + (f" {n}" if n > 1 else "")
    if phase in TITLES:
        return TITLES[phase]
    return f"{STAGES[phase][0]} {STAGES[phase][1]}"


def stages_for(e, p):
    """How many phases round e may train (the rest wait for their upgrade's activation height)."""
    h = e * p["L"]
    return (UNLIMITED if h >= p["SLM"] else 10 if h >= p["TOKT3"] else 9 if h >= p["TOKT2"] else 8 if h >= p["TRANSFORMER"]
            else 7 if h >= p["LADDER"] else 4 if h >= p["MODEL2"] else 2)


def forever(e, p):
    """From height FOREVER on no phase ends: the model trains forever on every text (ptrain.FOREVER)."""
    return e * p["L"] >= p["FOREVER"]


BIG_MODELS = {"tok-t2": "SLICE2", "tok-t3": "SLICE3", "slm-1": "SLICE2", "ai-2": "SLICE3",
              "ai-3": "SLICE4"}   # models with shorter slices: model -> PARAMS key


def slice_len(phase, p):
    """Steps per slice in a phase (a round is nslices slices; nslices never changes)."""
    return p[BIG_MODELS[model_of(phase)]] if model_of(phase) in BIG_MODELS else p["SLICE"]


def merges(e, p):
    """Merging (DESIGN.md "Merging trainers' work"): from round e on, the next model averages every accepted commit."""
    return e * p["L"] >= p["MERGE"]


LINEAGE = 8                     # v4: earlier bases remembered for rollbacks


def fallback_on(e, p):
    """v4 (AVAILABILITY.md): from round e on, commits may train from the fallback model, the next base follows the
    line with more accepted commits (the fallback line needs at least 2), and an empty round rolls the base back."""
    return e * p["L"] >= p["FALLBACK"]


def compress_on(e, p, phase):
    """Part B (DELTA-AND-EXPERTS.md): a commit of round e (in schedule phase `phase`) commits base + Q(result - base)
    as its final checkpoint (ptrain.compress: 4 bits a weight, seeded "<commit seed>:q", against the commit's own
    base), and checkers apply the same Q when they replay the last slice. From tok-t2 (CPHASE 8) on main/testnet."""
    return e * p["L"] >= p["COMPRESS"] and phase >= p["CPHASE"]


LANES = 1 + len(SUBJECTS)       # experts (DELTA-AND-EXPERTS.md part C): lane 0 general, lane k subject k-1


def experts_on(e, p, phase):
    """Part C: round e (in schedule phase `phase`) trains LANES models side by side: lane 0 the general model, lane k
    an expert on SUBJECTS[k-1], each forked from the general model when experts begin. The phase never ends again."""
    return e * p["L"] >= p["EXPERTS"] and phase >= p["XPHASE"]


def lane_alias(k, fp):
    """Name of lane k's first model: the same weights as model fp under a name of its own, so a commit's base says
    which lane it trains. SHA256("SHBX" || k as one byte || fp's 32 bytes). Trainers build it as fp's weights."""
    return hashlib.sha256(b"SHBX" + bytes([k]) + bytes.fromhex(fp)).hexdigest()


def lane_name(k):
    return "Shbeeb AI" if k == 0 else f"Shbeeb AI {SUBJECTS[k - 1]}"


def excused(commits, checker, target, s):
    """v4: a FAIL that doesn't cost the checker its pay even if the commit passed: slice 0 of a commit on the other
    line starts from a model the checker may not be able to get. Before v4 all commits share one base: never."""
    return (s == 0 and checker in commits and target in commits
            and commits[checker].get("base") != commits[target].get("base"))


def delta_manifest(url, nfps):
    """A commit url's "delta:<manifest sha256>:<size>" word (DELTA-AND-EXPERTS.md part A, node policy; consensus
    ignores the url): (hash, size), or None. Same rule as the node's TrainingDeltaManifest."""
    for w in url.split():
        if w.startswith("delta:") and len(w) > 72 and w[70] == ":":
            h, n = w[6:70], w[71:]
            if not (n.isdigit() and all(ch in "0123456789abcdef" for ch in h)):
                return None
            n = int(n)
            return (h, n) if n and n % 36 == 0 and n // 36 == nfps else None
    return None


def merge_id(fps):
    """Name of the exact average of the models fps: SHA256("SHBM" || their fingerprints in hex order). Nodes only
    compare this name; trainers and checkers build the model itself (ptrain.merge)."""
    return hashlib.sha256(b"SHBM" + b"".join(bytes.fromhex(f) for f in sorted(fps))).hexdigest()


def model_of(phase):
    """The model a phase trains (continual phases keep the last one)."""
    return STAGES[min(phase, CONTINUAL - 1)][0]


def advance(state, round_score, p, nstages=UNLIMITED, naccepted=1, e=0):
    """State after round e that ran in state["phase"] with nstages phases available. round_score is None if nothing
    was accepted; naccepted: how many commits were accepted."""
    state = dict(START_STATE, **state)
    if state["phase"] >= nstages or round_score is None:
        return state
    s = min(round_score, SCORE_CAP)
    st = dict(state, nscored=state["nscored"] + 1, work=min(state["work"] + naccepted, SCORE_CAP))
    if s * p["GAIN"] > st["best"] * (p["GAIN"] + 1):
        st["best"], st["since"] = s, 0
    else:
        st["since"] += 1
    ph = st["phase"]
    if (st["nscored"] >= p["MIN"] and st["since"] >= p["PATIENCE"] and not forever(e, p)
            and (ph not in FLOOR_PHASES or st["work"] >= p["FLOOR"])
            and (ph not in BEAT_PREVIOUS or st["best"] > st["prev_best"]) and not experts_on(e, p, ph)):
        st = dict(START_STATE, phase=ph + 1, prev_best=st["best"])
    return st
GENESIS_MODEL_SEED = MODEL_SEEDS["byte-v1"]
_init_fps = {}


def init_fp(model, compute=False):
    """Fingerprint of a model's fresh weights (the start of its first phase). compute: build them (tables_test)."""
    if not compute and model in INIT_FPS:
        return INIT_FPS[model]
    if model not in _init_fps:
        import ptrain
        _init_fps[model] = ptrain.Model(MODEL_SEEDS[model], model).fingerprint()
    return _init_fps[model]


def init_model(fp):
    """The fresh model with fingerprint fp, or None if fp isn't one."""
    import ptrain
    for model, seed in MODEL_SEEDS.items():
        if init_fp(model) == fp:
            return ptrain.Model(seed, model)
    return None


def audit_slices(end_hash, txid, nslices):
    """The two slices honest trainers audit of accepted commit txid of a round that ended with block end_hash.
    Nodes fetch only these (plus assigned checks, jury jobs and final checkpoints), so audits replay one of them.
    Chosen by the round's last block, which the trainer couldn't know when it committed."""
    h = hashlib.sha256((end_hash + txid + "audit").encode()).digest()
    if nslices < 2:
        return [0, 0]
    a = int.from_bytes(h[:8], "little") % nslices
    b = int.from_bytes(h[8:16], "little") % (nslices - 1)
    return [a, b + 1 if b >= a else b]


def subsidy(height, p):
    halvings = height // p["HALVING"]
    return 0 if halvings >= 64 else (10 * COIN) >> halvings


def deposit_for(height, p):
    """v3: the smallest deposit a commit confirmed at `height` may burn. It halves with the block subsidy (v0.2.4): the
    same 10 SHBC on main until block 1,050,000, then 5, and so on."""
    halvings = height // p["HALVING"]
    return 0 if halvings >= 64 else p["DEPOSIT"] >> halvings


def version_for(e, p):
    return 3 if e * p["L"] >= p["V3"] else 2 if e * p["L"] >= p["V2"] else 1


def witness(reveal_fp):
    """v2: what a commit publishes for the fingerprint one step before a slice's end."""
    return hashlib.sha256(bytes.fromhex(reveal_fp)).hexdigest()


def encode_commit(epoch, base_fp, fps, url, wits=None, ver=None):
    """v1 if wits is None, else v2 (or ver=3)."""
    u = url.encode()
    ver = ver or (1 if wits is None else 2)
    return (MAGIC + bytes([ver]) + b"C" + struct.pack("<I", epoch) + bytes.fromhex(base_fp)
            + struct.pack("<H", len(fps)) + b"".join(bytes.fromhex(f) for f in fps)
            + (b"".join(bytes.fromhex(w) for w in wits) if wits is not None else b"") + bytes([len(u)]) + u)


def encode_verdict(epoch, target_txid, slice_, ok, score):
    return (MAGIC + bytes([VERSION]) + b"V" + struct.pack("<I", epoch) + bytes.fromhex(target_txid)
            + struct.pack("<HBQ", slice_, 1 if ok else 0, score))


def encode_verdicts(epoch, entries, ver=2):
    """v2/v3: entries = [(target_txid, slice, ok, score, reveal_fp or None)]."""
    out = MAGIC + bytes([ver]) + b"V" + struct.pack("<IB", epoch, len(entries))
    for target, slice_, ok, score, reveal in entries:
        out += bytes.fromhex(target) + struct.pack("<HBQ", slice_, 1 if ok else 0, score)
        if ok:
            out += bytes.fromhex(reveal)
    return out


def encode_dispute(epoch, target_txid, slice_=None):
    """v3: dispute a commit of round `epoch` (posted in the commit window of round epoch + 1). With fair checks a dispute
    names the slice it calls false."""
    return (MAGIC + bytes([3]) + b"D" + struct.pack("<I", epoch) + bytes.fromhex(target_txid)
            + (b"" if slice_ is None else struct.pack("<H", slice_)))


def decode(data):
    """Payload bytes -> dict, or None if it isn't a well-formed v1 payload."""
    try:
        if data[:4] != MAGIC or len(data) < 6 or data[4] not in (1, 2, 3):
            return None
        ver, kind, body = data[4], data[5:6], data[6:]
        if kind == b"C":
            epoch, = struct.unpack_from("<I", body, 0)
            base = body[4:36].hex()
            n, = struct.unpack_from("<H", body, 36)
            per = 64 if ver >= 2 else 32
            fps = [body[38 + 32 * i:70 + 32 * i].hex() for i in range(n)]
            wits = [body[38 + 32 * (n + i):70 + 32 * (n + i)].hex() for i in range(n)] if ver >= 2 else None
            off = 38 + per * n
            ulen = body[off]
            url = body[off + 1:off + 1 + ulen]
            if len(url) != ulen or len(body) != off + 1 + ulen:
                return None
            return {"kind": "C", "ver": ver, "epoch": epoch, "base": base, "fps": fps, "wits": wits,
                    "url": url.decode("utf-8", "replace")}
        if kind == b"D" and ver == 3 and len(body) in (36, 38):
            epoch, = struct.unpack_from("<I", body, 0)
            return {"kind": "D", "ver": 3, "epoch": epoch, "target": body[4:36].hex(),
                    "slice": struct.unpack_from("<H", body, 36)[0] if len(body) == 38 else None}
        if kind == b"V" and ver in (2, 3):
            epoch, count = struct.unpack_from("<IB", body, 0)
            off, entries = 5, []
            for _ in range(count):
                target = body[off:off + 32].hex()
                slice_, ok, score = struct.unpack_from("<HBQ", body, off + 32)
                off += 43
                if ok > 1 or len(target) != 64:
                    return None
                reveal = None
                if ok:
                    if len(body) < off + 32:
                        return None
                    reveal = body[off:off + 32].hex()
                    off += 32
                entries.append({"target": target, "slice": slice_, "ok": bool(ok), "score": score, "reveal": reveal})
            if off != len(body):
                return None
            return {"kind": "V", "ver": ver, "epoch": epoch, "entries": entries}
        if kind == b"V" and ver == 1 and len(body) == 4 + 32 + 2 + 1 + 8:
            epoch, = struct.unpack_from("<I", body, 0)
            slice_, ok, score = struct.unpack_from("<HBQ", body, 36)
            if ok > 1:
                return None
            return {"kind": "V", "ver": 1, "epoch": epoch, "target": body[4:36].hex(), "slice": slice_,
                    "ok": bool(ok), "score": score}
    except (struct.error, IndexError):
        return None
    return None


def op_return_data(script_hex):
    """Data of an 'OP_RETURN <single push>' script, else None."""
    s = bytes.fromhex(script_hex)
    if len(s) < 2 or s[0] != 0x6A:
        return None
    op, i = s[1], 2
    if op <= 75:
        n = op
    elif op == 0x4C and len(s) >= 3:
        n, i = s[2], 3
    elif op == 0x4D and len(s) >= 4:
        n, i = struct.unpack_from("<H", s, 2)[0], 4
    else:
        return None
    return s[i:i + n] if len(s) == i + n else None


SECOND_CHECKERS = 3             # fair checks: trainers who repeat a slice a checker failed
MAX_REFUNDS = 1000              # fair checks: refunds per block, from the first block of the round on
NO_FILE = 1                     # fair checks: the "score" of a FAIL that means "I could not get the checkpoint"
MAX_REPEATS = 6                 # fair checks: slices of the round before one trainer repeats at most
MAX_CLAIMS = 2000               # fair checks: disputes read per round


def fair_on(e, p):
    """Fair checks (FAIR-CHECKS.md) for round e's commits: who checks them, and how they are settled."""
    return e * p["L"] >= p["FAIR"] and version_for(e, p) == 3


def pay_script(h):
    """A standard address: P2PKH (S...), P2SH, P2WPKH and P2WSH (shb1q...), P2TR (shb1p...)."""
    return bool(re.fullmatch("76a914[0-9a-f]{40}88ac|a914[0-9a-f]{40}87|0014[0-9a-f]{40}|(00|51)20[0-9a-f]{64}", h))


def max_score(phase, p):
    """The highest score a slice's checkpoint can get: every held-out token predicted with certainty."""
    model = model_of(phase)
    tokens = 256 if model.startswith("byte-") else 1024 if model == "tok-t1" else 2048
    return tokens * p["HELDOUT"] << 15


def draw(h_hex, tag, k, txid, slice_=None):
    """Fair checks: a draw no trainer can steer: the block hash is only known once the commits are in. (Its miner could
    throw a block away for another draw, see FAIR-CHECKS.md.)"""
    b = bytes.fromhex(h_hex) + tag.encode() + bytes([k]) + bytes.fromhex(txid)
    return hashlib.sha256(b if slice_ is None else b + bytes([slice_])).digest()


def shuffled(txids, h_hex, tag, k):
    return sorted(txids, key=lambda t: (draw(h_hex, tag, k, t), t))


def assignment_fair(commit_txids, h_hex, nslices):
    """{target_txid: [(checker_txid, slice), ...]}. Each seat has its own shuffle, read as a ring: a commit is checked by
    the next one in it, so every trainer gets about one job per seat. Seat 0 replays the final slice. With two trainers
    the only checker also replays a random earlier one: nobody may know beforehand all that will be looked at."""
    n = len(commit_txids)
    if n < 2:
        return {}
    out = {t: [] for t in commit_txids}
    for j in range(min(MAX_CHECKERS, n - 1)):
        ring = shuffled(commit_txids, h_hex, "seat", j)
        for i, t in enumerate(ring):
            taken = {c for c, _ in out[t]}
            c = 1
            while ring[(i + c) % n] in taken:
                c += 1
            s = nslices - 1 if j == 0 else (int.from_bytes(draw(h_hex, "slice", 0, t), "big") + j - 1) % (nslices - 1)
            out[t].append((ring[(i + c) % n], s))
            if n == 2:
                out[t].append((ring[(i + c) % n], int.from_bytes(draw(h_hex, "slice", 0, t), "big") % (nslices - 1)))
    return out


def middle_score(status, scores):
    """The middle of a commit's passed checks' scores (of two, the lower one); None when it has none. 0: no score to give."""
    xs = sorted(x for x, st in zip(scores, status) if st == "pass" and x)
    return xs[(len(xs) - 1) // 2] if xs else None


def parts_fair(prev, claims, order, h_hex, nslices):
    """Fair checks: {(target, slice): part}, the slices of round `prev` this round's trainers repeat. Slices a checker
    failed, and final slices nobody answered for, come first; then the slices disputes name."""
    parts, opened = {}, []
    for t in sorted(prev["assign"]):
        js, st = prev["assign"][t], prev["jobs"][t]
        answered = sum(x in ("pass", "fail") for x in st)
        for (_, s), x in zip(js, st):
            alone = len(js) == 2 and js[0][0] == js[1][0]            # a single checker with two slices: both have to pass
            missing = x not in ("pass", "fail") and (alone or s == nslices - 1 and 2 * (answered + 1) > len(js))
            if x == "fail" or missing:
                opened.append((draw(h_hex, "part", 0, t, s), (t, s)))
                parts[t, s] = {"automatic": True, "first_fail": x == "fail"}
    opened.sort()
    cap = max(MAX_DISPUTES, len(order))
    for _, key in opened[cap:]:
        del parts[key]
    opened = opened[:cap]
    disputed = 0
    for c in claims:
        key = c["target"], c["slice"]
        if key in parts or disputed >= MAX_DISPUTES:
            continue
        disputed += 1
        parts[key] = {"automatic": False, "first_fail": False}
        opened.append((draw(h_hex, "part", 0, *key), key))
    ring, at = shuffled(order, h_hex, "again", 0), 0
    for part in parts.values():
        part.update(jury=[], status=[], scores=[], verdict="open")
    # What the checkers themselves found comes before disputes, which anybody can buy.
    for _, key in sorted(opened, key=lambda x: (not parts[x[1]]["automatic"], x)) if ring else []:
        seats = min(SECOND_CHECKERS if parts[key]["automatic"] else JURY, len(ring))
        if at + seats > MAX_REPEATS * len(ring):         # nobody is asked for more: it stays open, bonds come back
            continue
        parts[key].update(jury=[ring[(at + i) % len(ring)] for i in range(seats)], status=[None] * seats, scores=[None] * seats)
        at += seats
    return parts


def decide_part(part):
    """Only the trainers who repeat a slice decide about it, and it always takes two who agree. The checker whose FAIL started
    this doesn't count again (they may be drawn to repeat it too, and nobody can tell). "false": at least two FAILs, more than
    PASSes (a disputed slice: from most of its jury). "true": more PASSes than FAILs, at least two when somebody failed it
    before (a disputed slice: from most of its jury). Else "open"."""
    ok, bad = part["status"].count("pass"), part["status"].count("fail")
    if part["automatic"]:
        return "false" if bad >= 2 and bad > ok else "true" if ok > bad and ok >= 1 + part["first_fail"] else "open"
    n = len(part["status"])
    return "false" if bad >= 2 and 2 * bad > n else "true" if ok > 0 and 2 * ok > n else "open"


def assignment(commit_txids, h_hex, nslices):
    """{target_txid: (checker_txid, slice)} for sorted commit txids, from the block hash h_hex."""
    n = len(commit_txids)
    if n < 2:
        return {}
    r = int(h_hex, 16) % (n - 1)
    out = {}
    for i, t in enumerate(commit_txids):
        s = int.from_bytes(hashlib.sha256(bytes.fromhex(h_hex) + bytes.fromhex(t)).digest(), "big") % nslices
        out[t] = (commit_txids[(i + 1 + r) % n], s)
    return out


def assignment_v2(commit_txids, h_hex, nslices):
    """{target_txid: [(checker_txid, slice), ...]}: k = min(MAX_CHECKERS, n-1) distinct checkers on distinct slices."""
    n = len(commit_txids)
    if n < 2:
        return {}
    k = min(MAX_CHECKERS, n - 1)
    r = int(h_hex, 16) % (n - 1)
    out = {}
    for i, t in enumerate(commit_txids):
        b = int.from_bytes(hashlib.sha256(bytes.fromhex(h_hex) + bytes.fromhex(t)).digest(), "big") % nslices
        out[t] = [(commit_txids[(i + 1 + (r + j) % (n - 1)) % n], (b + j) % nslices) for j in range(k)]
    return out


def jury_assignment(commit_txids, h_hex, targets, nslices):
    """v3: {target_txid: [(juror_txid, slice), ...]} for disputed targets, from this round's sorted commit txids."""
    m = len(commit_txids)
    if m == 0:
        return {}
    J = min(JURY, m, nslices)
    out = {}
    for t in sorted(targets):
        seed = bytes.fromhex(h_hex) + bytes.fromhex(t)
        start = int.from_bytes(hashlib.sha256(seed).digest(), "big") % m
        b = int.from_bytes(hashlib.sha256(seed + b"jury").digest(), "big") % nslices
        out[t] = [(commit_txids[(start + j) % m], (b + j) % nslices) for j in range(J)]
    return out


def ticket_like(vout, p):
    """An output that can receive payouts: not OP_RETURN, small script, at least MIN_TICKET."""
    h = vout["scriptPubKey"]["hex"]
    return round(vout["value"] * COIN) >= MIN_TICKET and len(h) <= 2 * MAX_TICKET_SCRIPT and not h.startswith("6a")


def ticket_ok(vout, e, p):
    """ticket_like, and from SCRIPTS on (by the round the entry is in) a standard address."""
    return ticket_like(vout, p) and (e * p["L"] < p["SCRIPTS"] or pay_script(vout["scriptPubKey"]["hex"]))


class Ledger:
    """Reads the chain through RPC and applies the rules. Caches finished rounds."""

    def __init__(self, rpc):
        self.rpc = rpc
        self.chain = rpc("getblockchaininfo")["chain"]
        self.p = PARAMS[self.chain]
        self.rounds = {}
        self.merged = {}                # merge id -> the final fingerprints it averages
        self.aliases = {}               # part C: lane alias -> the model whose weights it names

    def genesis_fp(self):
        return init_fp("byte-v1")

    def block(self, h):
        return self.rpc("getblock", self.rpc("getblockhash", h), 2)

    def epoch_seed(self, e):
        return self.rpc("getblockhash", max(e * self.p["L"] - 1, 0))

    def work_seed(self, e, script, coin):
        """The seed of one trainer's batches in round e. With fair checks it is tied to the coin that pays for the commit
        (input 0, "txid:vout"): a coin is spent once, so the same training can't be entered, and paid, twice."""
        seed = f"{self.epoch_seed(e)}:{script}"
        return f"{seed}:{coin}" if fair_on(e, self.p) else seed

    def model_for(self, e):
        """Fingerprint of the shared model that round e trains from."""
        return self.genesis_fp() if e <= 0 else self.round(e - 1)["canonical"]

    def line_for(self, e):
        """v4: (fallback head or None, lineage) round e starts with."""
        if e <= 0:
            return None, []
        prev = self.round(e - 1)
        return prev["next_fallback_head"], prev["next_lineage"]

    def fallback_for(self, e):
        """v4: the model round e's fallback commits train from (== model_for(e) when there is none)."""
        base = self.model_for(e)
        if not fallback_on(e, self.p):
            return base
        head, lineage = self.line_for(e)
        return head or (lineage[0] if lineage else base)

    def lanes_for(self, e):
        """Part C: the expert lanes 1..LANES-1 round e starts with ([] before experts): dicts with canonical, state,
        fallback_head and lineage (lane 0 is the usual model_for / state_for / line_for)."""
        return [] if e <= 0 else self.round(e - 1)["next_lanes"]

    def lane_bases(self, e):
        """Part C: [(base, fallback)] of every lane round e trains (one entry, lane 0, before experts)."""
        info = self.round(e)
        return [(info["base"], info["fallback"])] + [(ln["base"], ln["fallback"]) for ln in info["lanes"]]

    def state_for(self, e):
        """Schedule state round e runs in (phase etc.), from all earlier rounds."""
        return dict(START_STATE) if e <= 0 else self.round(e - 1)["state"]

    def round(self, e):
        """Everything about round e. Only cached once the round is finished on the current chain."""
        # Fill the cache oldest first, so each round finds the one before it cached (no recursion per round,
        # which would hit Python's recursion limit on a long chain).
        k = e - 1
        while k >= 0 and k not in self.rounds:
            k -= 1
        for j in range(k + 1, e - 1):
            self.round(j)
        L, half = self.p["L"], self.p["L"] // 2
        tip = self.rpc("getblockcount")
        end_hash = self.rpc("getblockhash", (e + 1) * L - 1) if tip >= (e + 1) * L - 1 else None
        if end_hash and self.rounds.get(e, {}).get("end_hash") == end_hash:
            return self.rounds[e]
        base = self.model_for(e)
        fb_head, lineage = self.line_for(e)
        fallback = self.fallback_for(e)
        fb_on = fallback_on(e, self.p)
        start = self.state_for(e)
        parked = start["phase"] >= stages_for(e, self.p)
        xon = experts_on(e, self.p, start["phase"])
        lanes = [dict(ln) for ln in self.lanes_for(e)] if xon else []
        if xon and not lanes:                                # experts begin: fork every expert from the base
            lanes = [{"canonical": lane_alias(k, base), "state": dict(START_STATE, phase=start["phase"]),
                      "fallback_head": None, "lineage": []} for k in range(1, LANES)]
            for ln in lanes:
                self.aliases[ln["canonical"]] = base
        for ln in lanes:
            ln["base"] = ln["canonical"]
            ln["fallback"] = (ln["fallback_head"] or (ln["lineage"][0] if ln["lineage"] else ln["base"])) if fb_on else ln["base"]
        # which lane a commit's base puts it in (first match; lane 0 first)
        lane_of = {}
        for k, (b, f) in enumerate([(base, fallback)] + [(ln["base"], ln["fallback"]) for ln in lanes]):
            lane_of.setdefault(b, k)
            lane_of.setdefault(f, k)
        nslices = self.p["STEPS"] // self.p["SLICE"]
        ver = version_for(e, self.p)
        prev_v3 = ver == 3 and e >= 1 and version_for(e - 1, self.p) == 3
        fair, prev_fair = fair_on(e, self.p), prev_v3 and fair_on(e - 1, self.p)
        commits, verdicts, dispute_list = {}, {}, []
        for h in range(e * L, min((e + 1) * L, tip + 1)):
            in_commit = h < e * L + half
            for tx in self.block(h)["tx"][1:]:
                if not tx["vout"]:
                    continue
                data = op_return_data(tx["vout"][0]["scriptPubKey"]["hex"])
                msg = decode(data) if data is not None else None
                if (not parked and msg and msg["kind"] == "D" and prev_v3 and in_commit and msg["epoch"] == e - 1
                        and len(tx["vout"]) >= 3 and tx["vout"][1]["scriptPubKey"]["hex"] == DEPOSIT_SCRIPT
                        and round(tx["vout"][1]["value"] * COIN) >= self.p["BOND"] and ticket_ok(tx["vout"][2], e, self.p)
                        and (msg["slice"] is not None) == prev_fair):
                    dispute_list.append({"txid": tx["txid"], "target": msg["target"], "slice": msg["slice"], "height": h,
                                         "bond": round(tx["vout"][1]["value"] * COIN),
                                         "script": tx["vout"][2]["scriptPubKey"]["hex"]})
                    continue
                if parked or not msg or msg["epoch"] != e or msg["ver"] != ver:
                    continue
                if msg["kind"] == "C" and in_commit:
                    if (msg["base"] not in lane_of or len(msg["fps"]) != nslices or len(tx["vout"]) < 2
                            or not ticket_ok(tx["vout"][1], e, self.p)):
                        continue
                    deposit = 0
                    if ver == 3:
                        if (len(tx["vout"]) < 3 or tx["vout"][2]["scriptPubKey"]["hex"] != DEPOSIT_SCRIPT
                                or round(tx["vout"][2]["value"] * COIN) < deposit_for(h, self.p)):
                            continue
                        deposit = round(tx["vout"][2]["value"] * COIN)
                    commits[tx["txid"]] = {"fps": msg["fps"], "wits": msg["wits"], "url": msg["url"],
                                           "script": tx["vout"][1]["scriptPubKey"]["hex"], "height": h,
                                           "deposit": deposit, "base": msg["base"], "lane": lane_of[msg["base"]],
                                           "coin": "%s:%s" % (tx["vin"][0].get("txid"), tx["vin"][0].get("vout"))}
                elif msg["kind"] == "V" and not in_commit:
                    vin = tx["vin"][0]
                    verdicts.setdefault((vin.get("txid"), vin.get("vout")), []).append(msg)
        order = sorted(commits)
        mid_hash = self.rpc("getblockhash", e * L + half - 1) if tip >= e * L + half - 1 else None
        if ver == 1:
            a1 = assignment(order, mid_hash, nslices) if mid_hash else {}
            assign = {t: [job] for t, job in a1.items()}
        else:
            assign = (assignment_fair if fair else assignment_v2)(order, mid_hash, nslices) if mid_hash else {}
        # v3: disputes against round e-1 (first per target, at most MAX_DISPUTES), judged by a jury of this round
        prev = self.round(e - 1) if prev_v3 else None
        claims = [d for d in dispute_list if d["target"] in prev["commits"] and d["slice"] < nslices][:MAX_CLAIMS] if prev_fair else []
        parts = parts_fair(prev, claims, order, mid_hash, nslices) if prev_fair and mid_hash else {}
        disputes = {}
        for d in dispute_list if not prev_fair else []:
            if len(disputes) < MAX_DISPUTES and d["target"] in prev["commits"] and d["target"] not in disputes:
                disputes[d["target"]] = d
        jury = jury_assignment(order, mid_hash, disputes, nslices) if (disputes and mid_hash) else {}
        target_wits = {t: commits[t]["wits"] for t in assign}
        target_wits.update({t: prev["commits"][t]["wits"] for t in jury})
        # status of every job: "pass" (with score), "fail", "forged" (pass with a bad reveal) or None (missing)
        all_jobs = list(assign.items()) + list(jury.items())
        jobs = {t: [None] * len(js) for t, js in all_jobs}
        scores = {t: [None] * len(js) for t, js in all_jobs}
        for target, js in all_jobs:
            for j, (checker, s) in enumerate(js):
                msgs = verdicts.get((checker, 1), [])        # input 0 spent the checker's ticket
                if ver == 1:
                    for v in msgs:
                        if v["target"] == target and v["slice"] == s:
                            jobs[target][j] = "pass" if v["ok"] else "fail"
                            scores[target][j] = v["score"]
                            break
                    continue
                if not msgs:
                    continue
                for ent in msgs[0]["entries"]:               # a ticket is spent once: only its first verdict
                    if ent["target"] == target and ent["slice"] == s:
                        if not ent["ok"]:
                            jobs[target][j] = "fail"
                            scores[target][j] = ent["score"] if fair else None
                        elif witness(ent["reveal"]) == target_wits[target][s]:
                            jobs[target][j] = "pass"
                            scores[target][j] = ent["score"]
                        else:
                            jobs[target][j] = "forged"
                        break
        if fair:                                         # a score nobody can reach proves the checker made it up
            top = max_score(start["phase"], self.p)
            for t in assign:
                jobs[t] = ["forged" if st == "pass" and x > top else st for st, x in zip(jobs[t], scores[t])]
        absent, forged, juror_bad = set(), set(), set()
        for (t, s), part in parts.items():               # fair checks: slices of round e-1 repeated by this round
            for j, juror in enumerate(part["jury"]):
                for ent in next(iter(verdicts.get((juror, 1), [])), {"entries": []})["entries"]:
                    if ent["target"] == t and ent["slice"] == s:
                        part["status"][j] = ("fail" if not ent["ok"] else
                                             "pass" if witness(ent["reveal"]) == prev["commits"][t]["wits"][s] else "forged")
                        break
            part["verdict"] = decide_part(part)
            for juror, st in zip(part["jury"], part["status"]):
                if st == "forged":
                    forged.add(juror)
                # not repeating a slice costs the pay only: strangers' disputes must not cost anyone a deposit
                if st is None or (st, part["verdict"]) in (("fail", "true"), ("pass", "false")):
                    juror_bad.add(juror)
        for t, js in all_jobs:
            for (checker, _), st in zip(js, jobs[t]):
                if st is None and t in assign:       # jury duty: juror_bad below, never the deposit
                    absent.add(checker)
                if st == "forged":
                    forged.add(checker)
        if ver == 1:
            passed = {t for t in order if jobs.get(t) and jobs[t][0] == "pass"}
            dutiful = {js[0][0] for t, js in assign.items() if jobs[t][0] is not None}
        elif fair:
            # seat 0 is the final slice; a commit with an open FAIL waits for the second check, and the next model does
            # without it
            passed = {t for t in order if t in assign and jobs[t][0] == "pass" and "fail" not in jobs[t]
                      and 2 * jobs[t].count("pass") > len(jobs[t])}
            dutiful = set(order) - absent - forged
        else:
            passed = {t for t in order if t in assign and 2 * jobs[t].count("pass") > len(jobs[t])}
            dutiful = set(order)
            for t, js in assign.items():
                for j, (checker, _s) in enumerate(js):
                    st = jobs[t][j]
                    if st is None or st == "forged" or (st == "fail" and t in passed and not excused(commits, checker, t, _s)):
                        dutiful.discard(checker)
        # v3: jury decisions, and jurors that didn't do their jury duty
        good = {t: 2 * jobs[t].count("pass") > len(js) for t, js in jury.items()}
        for t, js in jury.items():
            for j, (juror, _) in enumerate(js):
                st = jobs[t][j]
                if st is None or st == "forged" or (st == "fail" and good[t]):
                    juror_bad.add(juror)
        if not fair:
            dutiful -= juror_bad
        accepted = [t for t in order if t in passed and t in dutiful]
        score = {t: middle_score(jobs[t], scores[t]) or 0 if fair else min(x for x, st in zip(scores[t], jobs[t]) if st == "pass")
                 for t in accepted}
        if len(accepted) > MAX_PAYOUTS:
            accepted = sorted(sorted(accepted, key=lambda t: -score[t])[:MAX_PAYOUTS])   # stable: ties keep txid order
        result = {t: {"ok": t in passed, "score": score.get(t, 0), "jobs": jobs[t]} for t in assign}
        # v4: every accepted commit is paid, but the next model follows one line (before v4 all are on the main line).
        # Part C: each lane resolves its own lines; experts never roll back (an empty lane may just have no trainers).

        def combine(acc):
            """(model, score, merged parts) of a line: the average of its finals (before merging: the best one)."""
            if merges(e, self.p):
                finals = sorted(commits[t]["fps"][-1] for t in acc)
                if len(finals) == 1:
                    return finals[0], score[acc[0]], []
                if fair:                                     # the middle of all their passed checks: one checker can't move it
                    mid = middle_score([x for t in acc for x in jobs[t]], [x for t in acc for x in scores[t]])
                    return merge_id(finals), mid or 0, finals
                return merge_id(finals), sum(score[t] for t in acc) // len(acc), finals
            best = None
            for t in acc:                                    # highest score; ties go to the lowest txid
                if best is None or score[t] > score[best]:
                    best = t
            return commits[best]["fps"][-1], score[best], []

        def resolve(k, lbase, lfallback, lhead, llineage):
            """The next model of lane k: dict(canonical, line, merged, next_fallback_head, next_lineage,
            fallback_merged, score (None if nothing accepted), nwin)."""
            acc = [t for t in accepted if commits[t]["lane"] == k]
            main_acc = [t for t in acc if commits[t]["base"] == lbase]
            fb_acc = [t for t in acc if commits[t]["base"] != lbase]
            fb_wins = fb_on and len(fb_acc) >= 2 and len(fb_acc) > len(main_acc)
            win = fb_acc if fb_wins else main_acc
            out = {"merged": [], "fallback_merged": [], "next_fallback_head": None, "next_lineage": list(llineage),
                   "score": None, "nwin": len(win)}
            if win:
                out["canonical"], out["score"], out["merged"] = combine(win)
                out["line"] = "fallback" if fb_wins else "main"
                parent = lfallback if fb_wins else lbase
                if not out["next_lineage"] or out["next_lineage"][0] != parent:
                    out["next_lineage"].insert(0, parent)
                if not fb_wins and fb_acc:                   # the fallback line goes on
                    out["next_fallback_head"], _, out["fallback_merged"] = combine(fb_acc)
            elif fb_on and not xon and not parked and not commits and lfallback != lbase:
                out["canonical"], out["line"] = lfallback, "rollback"   # nobody could train from the base: one level back
                if lfallback != lhead and out["next_lineage"]:
                    out["next_lineage"].pop(0)
            else:
                out["canonical"], out["line"], out["next_fallback_head"] = lbase, "none", lhead
            out["next_lineage"] = out["next_lineage"][:LINEAGE]
            return out

        r0 = resolve(0, base, fallback, fb_head, lineage)
        canonical, line, merged = r0["canonical"], r0["line"], r0["merged"]
        next_fb_head, next_lineage, fallback_merged, round_score = (r0["next_fallback_head"], r0["next_lineage"],
                                                                    r0["fallback_merged"], r0["score"])
        state = advance(start, round_score, self.p, stages_for(e, self.p), r0["nwin"] if merges(e, self.p) else 1, e)
        if state["phase"] != start["phase"] and model_of(state["phase"]) != model_of(start["phase"]):
            canonical = init_fp(model_of(state["phase"]))     # next phase trains another model: start it fresh
            merged, fallback_merged, next_fb_head, next_lineage = [], [], None, []
        next_lanes = []
        for k, ln in enumerate(lanes, 1):
            rk = resolve(k, ln["base"], ln["fallback"], ln["fallback_head"], ln["lineage"])
            ln.update(line=rk["line"], next_canonical=rk["canonical"], merged=rk["merged"],
                      fallback_merged=rk["fallback_merged"], next_fallback_head=rk["next_fallback_head"])
            if rk["merged"]:
                self.merged[rk["canonical"]] = rk["merged"]
            if rk["fallback_merged"]:
                self.merged[rk["next_fallback_head"]] = rk["fallback_merged"]
            next_lanes.append({"canonical": rk["canonical"], "fallback_head": rk["next_fallback_head"],
                               "lineage": rk["next_lineage"],
                               "state": advance(ln["state"], rk["score"], self.p, stages_for(e, self.p),
                                                rk["nwin"] if merges(e, self.p) else 1, e)})
        if merged:
            self.merged[canonical] = merged
        if fallback_merged:
            self.merged[next_fb_head] = fallback_merged
        info = {"epoch": e, "version": ver, "phase": start["phase"], "start": start, "state": state, "base": base, "commits": commits, "order": order, "assign": assign,
                "fallback": fallback, "fallback_head": fb_head, "lineage": lineage, "line": line,
                "next_fallback_head": next_fb_head, "next_lineage": next_lineage, "fallback_merged": fallback_merged,
                "mid_hash": mid_hash, "result": result, "accepted": accepted, "lanes": lanes, "next_lanes": next_lanes,
                "canonical": canonical, "merged": merged, "end_hash": end_hash,
                "passed": passed, "jobs": jobs, "scores": scores, "juror_bad": juror_bad,
                "disputes": disputes, "jury": jury, "good": good,
                "absent": absent, "forged": forged, "claims": claims, "parts": parts}
        info["final_prev"] = self._final(prev, info) if prev_v3 else None
        if end_hash:
            self.rounds[e] = info
        return info

    def _final(self, prev, cur):
        """v3: round e-1 (prev) made final by round e (cur): who is paid in round e+1, and the refunds."""
        if fair_on(prev["epoch"], self.p):
            return self._final_fair(prev, cur)
        final_good = {t: cur["good"][t] if t in cur["good"] else t in prev["passed"] for t in prev["order"]}
        dutiful = set(prev["order"]) - prev["juror_bad"]
        deposit_ok = dutiful.copy()
        for t, js in prev["assign"].items():
            for j, (checker, _s) in enumerate(js):
                st = prev["jobs"][t][j]
                if st is None or st == "forged":
                    deposit_ok.discard(checker)
                if st is None or st == "forged" or (st == "fail" and final_good[t] and not excused(prev["commits"], checker, t, _s)):
                    dutiful.discard(checker)
        paid = [t for t in prev["order"] if final_good[t] and t in dutiful]
        def fscore(t):
            xs = [x for x, st in zip(prev["scores"].get(t, []), prev["jobs"].get(t, [])) if st == "pass"]
            return min(xs) if xs else 0                 # jurors don't score
        if len(paid) > MAX_PAYOUTS:
            sc = {t: fscore(t) for t in paid}
            paid = sorted(sorted(paid, key=lambda t: -sc[t])[:MAX_PAYOUTS])
        refunds = [(prev["commits"][t]["script"], prev["commits"][t]["deposit"]) for t in paid]
        protected = []
        if prev["epoch"] * self.p["L"] >= self.p["DEPOSIT_PROTECTION"]:
            protected = [t for t in sorted(deposit_ok - dutiful) if final_good[t]][:MAX_PAYOUTS - len(paid)]
            refunds.extend((prev["commits"][t]["script"], prev["commits"][t]["deposit"]) for t in protected)
        outcome = {}
        for t in sorted(cur["disputes"]):
            d = cur["disputes"][t]
            if t not in cur["good"]:                   # no jury could be formed: the bond comes back
                outcome[t] = "undecided"
                refunds.append((d["script"], d["bond"]))
            elif cur["good"][t] != (t in prev["passed"]):
                outcome[t] = "won"
                fake = t in prev["passed"]               # an accepted commit found fake: its deposit goes to the disputer
                refunds.append((d["script"], d["bond"] + (prev["commits"][t]["deposit"] if fake else 0)))
            else:
                outcome[t] = "lost"
        return {"epoch": prev["epoch"], "good": final_good, "paid": paid, "refunds": refunds, "protected": protected, "outcome": outcome}

    def _final_fair(self, prev, cur):
        """Fair checks: a commit with one slice proven false fails whole; a checker who was wrong loses the pay, not the
        deposit; when most checks are missing nobody loses a deposit for it. Mirrors node::FinalFair."""
        last = self.p["STEPS"] // self.p["SLICE"] - 1
        parts = cur["parts"]
        every = [st for t in prev["assign"] for st in prev["jobs"][t]]      # own checks only, no jury duty
        too_few = 2 * sum(st is not None for st in every) < len(every)
        verdict = lambda t, s: parts[t, s]["verdict"] if (t, s) in parts else None
        proven_false = {t for (t, _), x in parts.items() if x["verdict"] == "false"}
        caught = {t for (t, _), x in parts.items() if x["verdict"] == "false" and x["automatic"]}
        good, wrong = set(), set()
        for t, js in prev["assign"].items():
            ok, final_ok, still_open = 0, False, False
            # most of its checkers, at least two of them, could not get the files: shared too late, so they were not wrong. One
            # checker alone can't use this as an excuse for not checking. It stops nobody's pay.
            without = [c for (c, _), st, sc in zip(js, prev["jobs"][t], prev["scores"][t]) if st == "fail" and sc == NO_FILE]
            withheld = len(set(without)) >= 2 and 2 * len(without) > len(js)
            for (checker, s), st, score in zip(js, prev["jobs"][t], prev["scores"][t]):
                v = verdict(t, s)
                passed = st == "pass" or (v == "true" and parts[t, s]["automatic"])
                ok += passed
                final_ok = final_ok or (s == last and passed)
                still_open = still_open or (st == "fail" and v != "true")
                sorry = withheld and score == NO_FILE or excused(prev["commits"], checker, t, s)
                if (st == "fail" and v == "true" and not sorry) or (st == "pass" and v == "false"):
                    wrong.add(checker)
                # fewer than three trainers in the next round can't settle it, and neither can anyone when there are more
                # slices to repeat than places: a FAIL must not win its sender the others' share
                judged = len(cur["commits"]) >= 3 and (t, s) in parts and parts[t, s]["jury"]
                if st == "fail" and v not in ("true", "false") and not judged:
                    wrong.add(checker)
            if final_ok and not still_open and 2 * ok > len(js) and t not in proven_false:
                good.add(t)
        paid = [t for t in prev["order"] if t in good and t not in prev["absent"] | prev["forged"] | prev["juror_bad"] | wrong]
        if len(paid) > MAX_PAYOUTS:
            sc = {t: middle_score(prev["jobs"][t], prev["scores"][t]) or 0 for t in paid}
            paid = sorted(sorted(paid, key=lambda t: -sc[t])[:MAX_PAYOUTS])
        back = [t for t in prev["order"] if t not in proven_false and t not in prev["forged"] and (too_few or t not in prev["absent"])]
        refunds = [(prev["commits"][t]["script"], prev["commits"][t]["deposit"]) for t in back if prev["commits"][t]["deposit"] > 0]
        outcome, rewarded = {}, set()
        for c in cur["claims"]:
            v, amount = verdict(c["target"], c["slice"]), c["bond"]
            outcome[c["txid"]] = {"true": "lost", "false": "won"}.get(v, "undecided")
            if v == "true":
                continue
            if v == "false" and c["target"] not in caught and c["target"] not in rewarded:
                rewarded.add(c["target"])        # half at most: a cheater who disputes their own commit loses the rest
                amount += prev["commits"][c["target"]]["deposit"] // 2
            if amount > 0:
                refunds.append((c["script"], amount))
        return {"epoch": prev["epoch"], "good": {t: t in good for t in prev["order"]}, "paid": paid, "refunds": refunds,
                "protected": [t for t in back if t not in paid], "outcome": outcome, "proven_false": proven_false}

    def _refunds_at(self, fin, e, height):
        """The refunds of round e-2 the block at `height` (in round e) re-issues: all in its first block, or with fair
        checks MAX_REFUNDS in each block until they are done."""
        at = height - e * self.p["L"]
        if fair_on(fin["epoch"], self.p):
            return fin["refunds"][at * MAX_REFUNDS:(at + 1) * MAX_REFUNDS]
        return [r for r in fin["refunds"] if r[1] > 0] if at == 0 else []

    def payouts(self, height):
        """[(scriptPubKey hex, sats)] the coinbase at `height` must pay, in order, after the miner's output.
        v1/v2 rounds are paid in the next round; v3 rounds two rounds later, with refunds in that round's first block."""
        e = height // self.p["L"]
        out = []
        if e >= 1 and version_for(e - 1, self.p) <= 2:
            prev = self.round(e - 1)
            n = len(prev["accepted"])
            if n:
                each = subsidy(height, self.p) * SHARE_PCT // 100 // n
                out += [(prev["commits"][t]["script"], each) for t in prev["accepted"]]
        if e >= 2 and version_for(e - 2, self.p) == 3:
            fin = self.round(e - 1)["final_prev"]
            n = len(fin["paid"])
            prev2 = self.round(e - 2)
            if n:
                each = subsidy(height, self.p) * SHARE_PCT // 100 // n
                out += [(prev2["commits"][t]["script"], each) for t in fin["paid"]]
            out += self._refunds_at(fin, e, height)
        return [x for x in out + self.restitution(height) if self._payable(x, height)]

    def _payable(self, x, height):
        """From SCRIPTS on only standard addresses are paid, whatever round the entry is from: one mined before that height
        could otherwise make the block that pays it later invalid."""
        return height < self.p["SCRIPTS"] or pay_script(x[0])

    def restitution(self, height):
        """One-off restitution (v0.2.8; main: block 18,600 for round 204, whose checks never reached a block). The block
        at RESTITUTION, if it is a round's first block and round RESTITUTION_ROUND (v3) is final, also pays back the
        deposit of each of that round's commits its final result neither paid nor refunded, in txid order, after the
        block's other training payouts. Mirrors node::RestitutionPayouts."""
        k = self.p["RESTITUTION_ROUND"]
        if height != self.p["RESTITUTION"] or k < 0 or height % self.p["L"]:
            return []
        if k + 2 > height // self.p["L"] or version_for(k, self.p) != 3:
            return []
        r = self.round(k)
        fin = self.round(k + 1)["final_prev"]
        paid = set(fin["paid"]) if fin else set()
        refunded = {sc for sc, _ in fin["refunds"]} if fin else set()
        return [(c["script"], c["deposit"]) for t, c in sorted(r["commits"].items())
                if c["deposit"] > 0 and t not in paid and c["script"] not in refunded]

    def refund_total(self, height):
        """v3: extra coinbase value allowed at `height` (refunds re-issue burned deposits and bonds)."""
        e = height // self.p["L"]
        total = sum(x[1] for x in self.restitution(height) if self._payable(x, height))
        if e >= 2 and version_for(e - 2, self.p) == 3:
            total += sum(x[1] for x in self._refunds_at(self.round(e - 1)["final_prev"], e, height) if self._payable(x, height))
        return total
