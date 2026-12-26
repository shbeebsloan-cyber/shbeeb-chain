// Copyright (c) 2026 Shbeeb Chain
// Distributed under the MIT software license, see the accompanying
// file COPYING or http://www.opensource.org/licenses/mit-license.php.

#ifndef BITCOIN_NODE_TRAINING_H
#define BITCOIN_NODE_TRAINING_H

#include <consensus/amount.h>
#include <kernel/cs_main.h>
#include <script/script.h>
#include <uint256.h>
#include <util/fs.h>

#include <array>
#include <map>
#include <optional>
#include <set>
#include <string>
#include <vector>

class CBlockIndex;
class CTransaction;
namespace Consensus { struct Params; }
namespace node { class BlockManager; }

/**
 * Shbeeb proof of training, v1 (reference: contrib/shbeeb/training/protocol.py, which must agree with this).
 *
 * Round e covers heights [e*L, (e+1)*L): commits in the first half, verdicts in the second. A block hash picks
 * a checker (another trainer) and a slice for each trainer; the checker replays the slice off-chain and posts a
 * verdict by spending its own commit's ticket. Trainers that pass and did their own check are paid
 * TRAINING_SHARE_PCT% of the subsidy, split equally, in every block of round e+1 (coinbase outputs 1..n).
 * Nodes never train: the rules only read these transactions.
 *
 * v2 (rounds starting at or after training_v2_height): each commit also carries, per slice, SHA256 of the model's
 * fingerprint one step before the slice ends; a pass must reveal that fingerprint, so passing without replaying
 * is impossible. Each commit gets min(3, n-1) checkers on distinct slices and is accepted on a strict majority of
 * valid passes. A checker that leaves a job out, forges a pass, or fails a commit the majority accepted is not
 * paid. One verdict transaction (spending the ticket) carries all of a checker's entries.
 *
 * v3 (rounds starting at or after training_v3_height; DESIGN.md "v3"): a commit also burns a deposit (output 2,
 * OP_RETURN "SHBD"). Round e is final at the end of round e+1 and paid in round e+2. In round e+1's commit window
 * anyone may dispute a commit of round e (bond burned the same way); a jury of round e+1's trainers replays it and
 * decides. Deposits of finally-good, dutiful commits and winning bonds (plus a fake winner's deposit) are
 * re-issued by the first coinbase of round e+2, on top of subsidy and fees. The model and schedule still follow
 * round e's own result.
 *
 * Fair checks (rounds starting at or after training_fair_height; contrib/shbeeb/training/FAIR-CHECKS.md):
 *  - each check seat is filled by its own random shuffle of the round's trainers, and one seat always replays the
 *    final slice; a score above the highest possible one makes a check worthless, like a forged pass;
 *  - the next model only merges commits with no failed check and a passed final slice; their score is the middle one;
 *  - in round e+1, TRAINING_SECOND_CHECKERS trainers repeat every slice a checker failed (and a final slice whose
 *    checker never answered), and a jury repeats the slice each dispute names. One slice proven false fails the whole
 *    commit; nobody loses anything over a FAIL or PASS before that;
 *  - a deposit is lost only for proven false work or for skipped or forged checks, and skipping costs nothing in a
 *    round where fewer than half the checks were made. Everything else comes back, over the first blocks of round
 *    e+2, at most TRAINING_MAX_REFUNDS a block;
 *  - a cheater's deposit is never re-issued in full: the first dispute that proved it gets half, the rest stays burned.
 *    Every other dispute that was right (or that nobody could judge) gets its bond back.
 */
namespace node {

static constexpr CAmount TRAINING_MIN_TICKET{100'000};
static constexpr int TRAINING_SHARE_PCT{25};
static constexpr int TRAINING_MAX_CHECKERS{3}; // v2
/** At most this many trainers are paid per round (highest scores first, ties to the lowest txid), and a ticket's
 *  scriptPubKey may be at most TRAINING_MAX_TICKET_SCRIPT bytes, so the required coinbase stays small (~43 KB). */
static constexpr size_t TRAINING_MAX_PAYOUTS{1000};
static constexpr size_t TRAINING_MAX_TICKET_SCRIPT{34};
static constexpr int TRAINING_JURY{5};           // v3: jurors per dispute
static constexpr size_t TRAINING_MAX_DISPUTES{50}; // v3: disputes counted per round (fair checks: disputed slices)
static constexpr int TRAINING_SECOND_CHECKERS{3};  // fair checks: trainers who repeat a failed slice
static constexpr uint64_t TRAINING_NO_FILE{1};       // fair checks: the "score" of a FAIL that means "I could not get the checkpoint"
static constexpr size_t TRAINING_MAX_REPEATS{6};    // fair checks: slices of the round before one trainer repeats at most
static constexpr size_t TRAINING_MAX_CLAIMS{2000}; // fair checks: dispute transactions read per round
static constexpr size_t TRAINING_MAX_REFUNDS{1000}; // fair checks: refund outputs per block
/** Standard addresses only: P2PKH, P2SH, P2WPKH, P2WSH, P2TR (mirrors protocol.pay_script). */
bool TrainingPayScript(const CScript& script);
/** A commit or dispute whose payout output isn't a standard address. Block templates leave these out at any height. */
bool TrainingUnsafeEntry(const CTransaction& tx);
bool TrainingFair(int epoch, const Consensus::Params& p);
/** Every rule that starts at a block height, by name. A node remembers the ones its blocks were checked with (see
 *  ChainstateManager::RecheckAfterRuleChange) and the ones its saved round results were computed with. */
std::vector<std::pair<std::string, int>> TrainingRuleHeights(const Consensus::Params& p);
/** Whether this node still has what it needs to work out training payouts: always, unless old blocks were pruned and the
 *  saved round results are missing, damaged or from a version with other rules. */
bool CanComputeTraining(const CBlockIndex* tip, BlockManager& blockman, const Consensus::Params& p) EXCLUSIVE_LOCKS_REQUIRED(::cs_main);
/** The highest score a check of round-phase `phase` can give: every held-out token predicted with certainty. */
uint64_t TrainingMaxScore(int phase, const Consensus::Params& p);
/** v3: OP_RETURN "SHBD", the script deposits and bonds are burned into. */
inline CScript TrainingDepositScript() { return CScript() << OP_RETURN << std::vector<unsigned char>{'S', 'H', 'B', 'D'}; }
/** v3: the smallest deposit a commit confirmed at `height` may burn. It halves with the block subsidy (v0.2.4). */
CAmount TrainingMinDeposit(const Consensus::Params& p, int height);

/**
 * Automatic schedule (mirrors protocol.py STAGES/advance): nodes measure training from chain data alone. A round's
 * score is the next model's score (rounds with nothing accepted don't count). A phase ends once it has at least
 * training_plateau_min scored rounds and training_plateau_patience in a row that didn't beat the phase's best by
 * more than 1/training_plateau_gain; the next round starts the next phase from the last model.
 * Phases: 0 byte-v1 pretrain, 1 byte-v1 finetune, 2 byte-v2 pretrain, 3 byte-v2 finetune, then the model ladder
 * 4 byte-v3, 5 byte-v4, 6 byte-v5 pretrain, 7 tok-t1 (the first transformer) pretrain, 8 tok-t2 (~126M weights)
 * pretrain, 9 tok-t3 (~319M weights) pretrain, then (DESIGN.md "After tok-t3") 10 Shbeeb SLM (slm-1, ~126M, may
 * only end after training_slm_floor accepted commits), 11 Shbeeb AI 2 (ai-2, ~320M) and 12 Shbeeb AI 3 (ai-3, ~573M),
 * which may only end once their best score beats the phase before's (prev_best), then from 13 on "Shbeeb AI
 * <subject>" phases fine-tuning ai-3 a subject at a time, forever. From training_forever_height no phase ends.
 * Phases 2-3 only train in rounds
 * starting at or after training_model2_height, 4-6 from training_ladder_height, 7 from training_transformer_height,
 * 8 from training_tokt2_height, 9 from training_tokt3_height, 10 and up from training_slm_height
 * (TrainingStagesFor); a network that gets there earlier waits (commits ignored, no
 * training rewards) until then. When the schedule moves to a phase
 * that trains another model, the next round starts from that model's fresh weights (TRAINING_MODELS init_fp).
 */
static constexpr int TRAINING_STAGES{13}; // fixed phases; phase TRAINING_STAGES and up: subject phases of the last model (ai-3)
/** The models the schedule trains: fingerprint of their fresh weights (byte-v1's is the chain's
 *  training_genesis_model) and their exact checkpoint size. */
struct TrainingModel {
    const char* init_fp;
    uint32_t checkpoint_size; // bytes of the file a checkpoint fingerprint names
    uint32_t score_tokens;    // tokens one held-out batch scores (mirrors ptrain: BATCH, B * CTX or SCORE_SHAPE)
    uint64_t pieced{0};       // the checkpoint's real size if that file is a piece index (36 bytes per piece: SHA256, u32 size), whose pieces we fetch too
};
static constexpr TrainingModel TRAINING_MODELS[]{
    {nullptr, 1638405, 256},                                                              // byte-v1, ~410k weights
    {"16875111a3eaa5859e675ab377db68dcef93c52bb86586b6a0f292398db13065", 9502727, 256},  // byte-v2, ~2.4M weights
    // the model ladder (phases 4-6, from training_ladder_height)
    {"0e713e11637a8b7d87b40e130ae3a0bbee29605eb4dafd7e57647468ee6e2845", 23658503, 256}, // byte-v3, ~5.9M weights
    {"1a5e55e33d19b7aae6d1d5875a29bf2510dd75e94869250047898a2654050cf7", 44089351, 256}, // byte-v4, ~11M weights
    {"a203b59a6c1ff322fcbf3af7a9e368947b80dc0f933b4da737dba296df38db2c", 96518153, 256}, // byte-v5, ~24M weights
    // the first transformer (phase 7, from training_transformer_height)
    {"e93727e1e309bc129dccc51c28de24bd92f4dd7f4bf37d2302852e059e8da1e9", 67829946, 1024}, // tok-t1, ~17M weights, word tokens
    // phase 8, from training_tokt2_height: 252,051,978-byte checkpoints shared as 4 pieces
    {"9e58b8de0a4b163d10f88009e9cfaf70a51a1623d6d367598d44d86b062b104f", 144, 2048, 252051978}, // tok-t2, ~126M weights
    // phase 9, from training_tokt3_height: 638,583,594-byte checkpoints shared as 10 pieces
    {"53fd20ab8638048c924476dc50b22f784e1c14348835fd46427ca6fb8a77a65e", 360, 2048, 638583594}, // tok-t3, ~319M weights
    // after tok-t3, from training_slm_height (int16 checkpoints of 252,445,194 / 639,632,170 / 1,145,570,234 bytes)
    {"5ff03f5f9fc4e0309ff7f126ef394eb05ea6bc9257ef0001d0cd99a03d449b35", 144, 2048, 252445194}, // slm-1 (Shbeeb SLM), ~126M
    {"dd977184c6fa9b9d2922dc2463fba7b9ab59c36376a13abe43bdc9e531f0a92f", 360, 2048, 639632170}, // ai-2 (Shbeeb AI 2), ~320M
    {"3c9ca0ff319da6fa9e3f0339e08c9423918ae82b16087a3724601a0b26af9e3b", 648, 2048, 1145570234}, // ai-3 (Shbeeb AI 3), ~573M
};
/** Model index each phase trains (phases past the end keep the last one); mirrors protocol.model_of. */
static constexpr int TRAINING_STAGE_MODEL[TRAINING_STAGES]{0, 0, 1, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10};
/** Phases that may only end once their best score beats prev_best (Shbeeb AI 2 and 3), and the one that may only
 *  end after training_slm_floor accepted commits (Shbeeb SLM). Mirror protocol.BEAT_PREVIOUS / FLOOR_PHASES. */
inline bool TrainingBeatsPrevious(int phase) { return phase == 11 || phase == 12; }
inline bool TrainingHasFloor(int phase) { return phase == 10; }
/** TrainingStagesFor value meaning every phase may train (from training_slm_height). */
static constexpr int TRAINING_UNLIMITED{1 << 30};
int TrainingModelOf(int phase);
/** How many phases round `epoch` may train (mirrors protocol.stages_for). */
int TrainingStagesFor(int epoch, const Consensus::Params& p);
static constexpr uint64_t TRAINING_SCORE_CAP{uint64_t{1} << 40};
/**
 * Merging (rounds starting at or after training_merge_height; DESIGN.md "Merging trainers' work"): the next model is
 * the exact integer average of the final checkpoints of every accepted commit, and the round's schedule score is the
 * floor of the average of their scores. With two or more, the next model is named by its merge id,
 * SHA256("SHBM" || final fingerprints in hex order) (TrainingMergeId); nodes only compare names, trainers and
 * checkers build the average themselves (ptrain.merge). One accepted commit: its final checkpoint, as before.
 */
bool TrainingMerges(int epoch, const Consensus::Params& p);
/**
 * v4, fallback (rounds starting at or after training_fallback_height; contrib/shbeeb/training/AVAILABILITY.md): a
 * commit may train from the round's fallback model F instead of its base B, so trainers who can't download B (its
 * checkpoints were never shared) keep working. F is the merge of the previous round's accepted fallback commits if
 * there were any, else the newest earlier base (lineage[0]). Both lines are checked together and every accepted
 * commit is paid; the next base follows the fallback line only if it has at least 2 accepted commits and more than
 * the main line. A round with no commits at all rolls the base back to F (one level per empty round, at most
 * TRAINING_LINEAGE levels, never past a model's fresh weights) instead of carrying an unbuildable base forward.
 */
bool TrainingFallbackOn(int epoch, const Consensus::Params& p);
static constexpr size_t TRAINING_LINEAGE{8};
uint256 TrainingMergeId(std::vector<uint256> fps);
/**
 * Part C, experts (contrib/shbeeb/training/DELTA-AND-EXPERTS.md): rounds starting at or after training_experts_height
 * whose phase is training_experts_phase or later train TRAINING_LANES models side by side. Lane 0 is the general
 * model (the usual base, fallback and schedule state); lane k (1..8) is an expert on subject k-1 (protocol.SUBJECTS),
 * forked from the general model in the round experts begin under the name TrainingLaneAlias(k, base). A commit's
 * base says its lane. Each lane merges its own accepted commits and follows its own v4 lines, but never rolls back
 * (an empty lane may only lack trainers), and no phase ends any more. Checks, payouts and disputes cover the round's
 * commits of every lane together, as before.
 */
static constexpr int TRAINING_LANES{9};
bool TrainingExpertsOn(int epoch, int phase, const Consensus::Params& p);
/** SHA256("SHBX" || k as one byte || display bytes of fp): lane k's first model, fp's weights under its own name. */
uint256 TrainingLaneAlias(int k, const uint256& fp);
std::string TrainingLaneName(int k);
std::string TrainingPhaseName(int phase);

/** Files the network shares peer to peer (node/blobs.h), named by SHA256: the training texts (must match
 *  ptrain.CORPORA) and checkpoints (exact size of the round's model, so a commit can't make nodes download
 *  anything bigger). */
struct TrainingText {
    const char* sha256;
    uint32_t size;
    bool after_tokt3{false}; // only wanted from TRAINING_TEXT_LEAD blocks before training_slm_height
};
static constexpr int TRAINING_TEXT_LEAD{1440}; // ~2 days early, so trainers have the texts when the phase starts
static constexpr TrainingText TRAINING_TEXT[]{
    {"b425163d74edae663dd0282b42414d552ee04522cc73d82a38b5edeb30307a98", 404479},  // corpus-v1
    {"14a159713d8c76d059a1c52b66f963da183cdfea19164b36c55765092143733d", 22140},   // corpus-ft-v1
    {"cc66ce54eed83c2ebd02299d0de6b84c4b08b7813805eead179c213d89ffd188", 8064944}, // corpus-v2
    {"437381d9c95a852542fb9c2f8146ec6574c54b68533cae1c07b79f16c41b25b5", 42185609}, // corpus-v3: public-domain books + Python stdlib
    // after tok-t3 (make_corpus_v4.py): Shbeeb docs, conversations, Wikipedia and the subjects
    {"b8ba7c20ab4e823fbc58710862914e7a38214a47a031de3de665fe177c47631c", 94897, true},     // corpus-shbeeb-v1
    {"1445f4310320fb92ed3e9948fdec41b5c293afc22aaac4a91fd1957a3936cc9c", 56472673, true},  // corpus-talk-v1
    {"9a521f1505d8ce716bd35220c6be37880def948569fe661657c8830471448c4a", 125828578, true}, // corpus-wiki-v1
    {"fa17f5a5a5b467bc311c3b4d2adb5d3146dcdf97152cc872f4ea1d5d0647309b", 125828504, true}, // corpus-ai-v1
    {"54d01e1615e3aa3258875092d9de6ca94b5bc902bf963871b7b9c1ac35d6cedc", 21940121, true},  // corpus-crypto-v1
    {"27efa07ecbdc3781e8305498aece75c0f9c1ac34b1caeba9a3af3f35872bf9bf", 1780788, true},   // corpus-retail-v1
    {"0067eea79b1c24ea722ee7b1b042f953e7ef77eacc1228293762d97b773b41fd", 5513001, true},   // corpus-science-v1
    {"469e01f71b9438a4d5a45d763be62d31bc9861b32a986fdd0041017301f6ae48", 2385254, true},   // corpus-math-v1
    {"409ddcd191479433c33d8815122c251d1c850eacfde5663a82e672256297223e", 1635530, true},   // corpus-finance-v1
    {"5f9e779d7dceb6cab107c404873d17b1e92c83094bb969fc16fbda9321ba4c0c", 17556210, true},  // corpus-history-v1
};

struct TrainingState {
    int phase{0};
    int nscored{0};
    uint64_t best{0};
    int since{0};
    uint64_t work{0};      // accepted commits in this phase (capped at TRAINING_SCORE_CAP)
    uint64_t prev_best{0}; // best score of the phase before
    bool operator==(const TrainingState&) const = default;
};
/** The schedule after round e that ran in state `in` (mirrors protocol.advance). round_score: nullopt when nothing was
 *  accepted; naccepted: how many commits were (1 before merging); nstages: TrainingStagesFor(e). */
TrainingState TrainingAdvance(const TrainingState& in, std::optional<uint64_t> round_score, size_t naccepted, int e, const Consensus::Params& p, int nstages);

struct TrainingCommit {
    std::vector<uint256> fps; // checkpoint fingerprints (display byte order)
    std::vector<uint256> wits; // v2: SHA256 of the fingerprint one step before each slice ends
    std::string url;
    CScript script;           // ticket output = payout destination
    int height{0};
    CAmount deposit{0};       // v3
    uint256 base;             // model it trained from: the round's base, or (v4) its fallback
    int lane{0};              // part C: the lane that base belongs to
};

struct TrainingPayout {
    CScript script;
    CAmount amount;
};

/** v3: a dispute (posted in round e+1) against a commit of round e. */
struct TrainingDispute {
    std::string txid;
    int height{0};
    CAmount bond{0};
    CScript script; // where a refund goes
};

/** Fair checks: a dispute names the slice it says is false. */
struct TrainingClaim {
    std::string txid, target;
    int slice{0};
    CAmount bond{0};
    CScript script;
};

/** Fair checks: a slice of round e-1 that round e's trainers repeat. */
struct TrainingPart {
    bool automatic{false};  // opened by a FAIL or an unanswered final check (else by a dispute)
    bool first_fail{false}; // a checker of round e-1 already called it false
    std::vector<std::string> jury;   // commits of round e whose trainers repeat it
    std::vector<std::string> status; // pass/fail/forged/"" per juror
    std::string verdict{"open"};     // true, false or open (not decided)
};

/** v3: round e as made final by round e+1. */
struct TrainingFinal {
    int epoch{0};
    std::vector<std::string> paid;          // txid hex, sorted: paid in every block of round e+2
    std::vector<TrainingPayout> refunds;    // first block of round e+2, after the payouts
    std::map<std::string, std::string> outcome; // disputed target (fair checks: dispute txid) -> won / lost / undecided
    std::set<std::string> proven_false;         // fair checks: commits with a slice proven false
};

/** Part C: an expert lane (1..TRAINING_LANES-1) in a round: what it starts with, and what it hands the next round. */
struct TrainingLane {
    uint256 base;                 // the lane's model this round trains from
    TrainingState state;          // its scores so far (the phase never changes)
    uint256 fallback_head;        // v4 inputs, as for the general model
    std::vector<uint256> lineage;
    uint256 fallback;
    std::string line{"none"};     // outputs
    uint256 canonical;
    std::vector<uint256> merged;
    uint256 next_fallback_head;
    std::vector<uint256> next_lineage;
    std::vector<uint256> fallback_merged;
    TrainingState next_state;
};

struct TrainingRound {
    int epoch{0};
    int version{1};
    bool complete{false};
    TrainingState start; // schedule state this round runs in
    TrainingState state; // after this round (what the next round runs in)
    uint256 base;      // model fingerprint this round trains from
    uint256 canonical; // model the next round trains from
    std::vector<uint256> merged; // when canonical is a merge id: the final checkpoints it averages, in hex order
    // v4 (fallback). Inputs: the fallback head (zero if none) and earlier bases this round starts with; the model
    // fallback commits train from. Outputs: the same for the next round, and which line the next base follows.
    uint256 fallback_head;
    std::vector<uint256> lineage; // newest first
    uint256 fallback;             // == base when there is no fallback (before v4, or nothing to fall back to)
    uint256 next_fallback_head;
    std::vector<uint256> next_lineage;
    std::vector<uint256> fallback_merged; // when next_fallback_head is a merge id: the checkpoints it averages
    std::string line{"main"};     // main, fallback (it won), rollback (empty round) or none (nothing accepted)
    std::vector<TrainingLane> lanes; // part C: lanes 1.. (empty before experts); lane 0 is the fields above
    uint256 trunk;                   // part C: the general model the experts forked from (null before experts)
    std::map<std::string, TrainingCommit> commits; // by txid hex (sorted, as the rules order them)
    std::vector<std::string> accepted;             // txid hex, sorted
    std::map<std::string, std::vector<std::pair<std::string, int>>> assign; // target -> [(checker, slice)]
    std::map<std::string, std::vector<std::string>> jobs; // target -> status per checker: pass/fail/forged/""
    std::map<std::string, std::pair<bool, uint64_t>> result; // target -> (passed its checks, score if accepted)
    // v2/v3 details
    std::set<std::string> passed;
    std::map<std::string, std::vector<uint64_t>> scores; // target -> score per checker (pass only)
    // v3
    std::map<std::string, TrainingDispute> disputes; // against round epoch-1, by target
    std::map<std::string, std::vector<std::pair<std::string, int>>> jury; // target -> [(juror, slice)]
    std::map<std::string, std::vector<std::string>> jury_jobs; // target -> status per juror
    std::map<std::string, bool> good;           // jury decisions
    std::set<std::string> juror_bad;
    std::set<std::string> absent; // left a check or jury job of this round out
    std::set<std::string> forged; // sent a pass that proves nothing (bad reveal or impossible score)
    // fair checks: about round epoch-1
    std::vector<TrainingClaim> claims;                         // in chain order
    std::map<std::pair<std::string, int>, TrainingPart> parts; // (target, slice)
    std::optional<TrainingFinal> final_prev;    // round epoch-1 made final (v3 after v3)
    /** 2 = exact. Lower only for rounds recomputed internally as context (never returned or cached). */
    int level{2};
};

/** Round `epoch` as seen from `tip` (which must be at or after the round's first block). Thread-safe, cached. */
TrainingRound GetTrainingRound(const CBlockIndex* tip, int epoch, BlockManager& blockman, const Consensus::Params& params);

/** Forget every saved round result (blocks/training_rounds.txt), so all rounds are recomputed: -reindex. */
void ResetSavedTraining(const fs::path& blocks_dir);

/** Files nodes should hold now (hash -> size): all training text, and every checkpoint of the current and
 *  previous round (commits' slice checkpoints, each round's starting and resulting model). */
struct BlobTotal;
/** `totals` (optional): for each wanted piece index, what its pieces must add up to. */
std::map<uint256, uint32_t> TrainingWantedFiles(const CBlockIndex* tip, BlockManager& blockman, const Consensus::Params& params,
                                                std::map<uint256, BlobTotal>* totals = nullptr) EXCLUSIVE_LOCKS_REQUIRED(::cs_main);
/** Bytes of the largest model's checkpoint. */
uint64_t TrainingLargestModel();
/** A commit url's "delta:<manifest hash>:<size>" word (DELTA-AND-EXPERTS.md part A): the manifest has one 36-byte
 *  entry per checkpoint (piece index SHA256 + size; all zeros = none), so its size must be 36 * nfps. */
std::optional<std::pair<uint256, uint32_t>> TrainingDeltaManifest(const std::string& url, size_t nfps);
/** The two slices honest trainers audit of accepted commit `txid` (mirrors protocol.audit_slices). */
std::array<int, 2> TrainingAuditSlices(const std::string& end_hash, const std::string& txid, int nslices);

/** Outputs the coinbase of the block after `prev` must carry at positions 1..n. Empty when the feature is off. */
std::vector<TrainingPayout> GetTrainingPayouts(const CBlockIndex* prev, BlockManager& blockman, const Consensus::Params& params);

/** v3: what the coinbase of the block after `prev` may pay on top of subsidy and fees (refunds among the payouts). */
CAmount GetTrainingRefunds(const CBlockIndex* prev, BlockManager& blockman, const Consensus::Params& params);

/** Rules version of round `epoch` (1, 2 or 3). */
int TrainingVersion(int epoch, const Consensus::Params& params);

} // namespace node

#endif // BITCOIN_NODE_TRAINING_H
