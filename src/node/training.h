// Copyright (c) 2026 Shbeeb Chain
// Distributed under the MIT software license, see the accompanying
// file COPYING or http://www.opensource.org/licenses/mit-license.php.

#ifndef BITCOIN_NODE_TRAINING_H
#define BITCOIN_NODE_TRAINING_H

#include <consensus/amount.h>
#include <script/script.h>
#include <uint256.h>

#include <array>
#include <map>
#include <optional>
#include <set>
#include <string>
#include <vector>

class CBlockIndex;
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
static constexpr size_t TRAINING_MAX_DISPUTES{50}; // v3: disputes counted per round
/** v3: OP_RETURN "SHBD", the script deposits and bonds are burned into. */
inline CScript TrainingDepositScript() { return CScript() << OP_RETURN << std::vector<unsigned char>{'S', 'H', 'B', 'D'}; }

/**
 * Automatic schedule (mirrors protocol.py STAGES/advance): nodes measure training from chain data alone. A round's
 * score is the next model's score (rounds with nothing accepted don't count). A phase ends once it has at least
 * training_plateau_min scored rounds and training_plateau_patience in a row that didn't beat the phase's best by
 * more than 1/training_plateau_gain; the next round starts the next phase from the last model.
 * Phases: 0 byte-v1 pretrain, 1 byte-v1 finetune, 2 byte-v2 pretrain, 3 byte-v2 finetune, then the model ladder
 * 4 byte-v3, 5 byte-v4, 6 byte-v5 pretrain, 7 tok-t1 (the first transformer) pretrain, 8 tok-t2 (~126M weights)
 * pretrain, and from 9 on tok-t2 "continual N" forever (protocol.CONTINUAL). Phases 2-3 only train in rounds
 * starting at or after training_model2_height, 4-6 from training_ladder_height, 7 from training_transformer_height,
 * 8 and up from training_tokt2_height
 * (TrainingStagesFor); a network that gets there earlier waits (commits ignored, no
 * training rewards) until then. When the schedule moves to a phase
 * that trains another model, the next round starts from that model's fresh weights (TRAINING_MODELS init_fp).
 */
static constexpr int TRAINING_STAGES{9}; // fixed phases; phase TRAINING_STAGES and up: the last model trains on forever ("continual")
/** The models the schedule trains: fingerprint of their fresh weights (byte-v1's is the chain's
 *  training_genesis_model) and their exact checkpoint size. */
struct TrainingModel {
    const char* init_fp;
    uint32_t checkpoint_size; // bytes of the file a checkpoint fingerprint names
    bool pieced{false};       // that file is a piece index (36 bytes per piece: SHA256, u32 size); fetch the pieces too
};
static constexpr TrainingModel TRAINING_MODELS[]{
    {nullptr, 1638405},                                                              // byte-v1, ~410k weights
    {"16875111a3eaa5859e675ab377db68dcef93c52bb86586b6a0f292398db13065", 9502727},  // byte-v2, ~2.4M weights
    // the model ladder (phases 4-6, from training_ladder_height)
    {"0e713e11637a8b7d87b40e130ae3a0bbee29605eb4dafd7e57647468ee6e2845", 23658503}, // byte-v3, ~5.9M weights
    {"1a5e55e33d19b7aae6d1d5875a29bf2510dd75e94869250047898a2654050cf7", 44089351}, // byte-v4, ~11M weights
    {"a203b59a6c1ff322fcbf3af7a9e368947b80dc0f933b4da737dba296df38db2c", 96518153}, // byte-v5, ~24M weights
    // the first transformer (phase 7, from training_transformer_height)
    {"e93727e1e309bc129dccc51c28de24bd92f4dd7f4bf37d2302852e059e8da1e9", 67829946}, // tok-t1, ~17M weights, word tokens
    // phase 8, from training_tokt2_height: 252,051,978-byte checkpoints shared as 4 pieces
    {"9e58b8de0a4b163d10f88009e9cfaf70a51a1623d6d367598d44d86b062b104f", 144, true}, // tok-t2, ~126M weights
};
/** Model index each phase trains (phases past the end keep the last one); mirrors protocol.model_of. */
static constexpr int TRAINING_STAGE_MODEL[TRAINING_STAGES]{0, 0, 1, 1, 2, 3, 4, 5, 6};
/** TrainingStagesFor once tok-t2 is active: every phase may train (the schedule never parks again). */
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
uint256 TrainingMergeId(std::vector<uint256> fps);
std::string TrainingPhaseName(int phase);

/** Files the network shares peer to peer (node/blobs.h), named by SHA256: the training texts (must match
 *  ptrain.CORPORA) and checkpoints (exact size of the round's model, so a commit can't make nodes download
 *  anything bigger). */
struct TrainingText {
    const char* sha256;
    uint32_t size;
};
static constexpr TrainingText TRAINING_TEXT[]{
    {"b425163d74edae663dd0282b42414d552ee04522cc73d82a38b5edeb30307a98", 404479},  // corpus-v1
    {"14a159713d8c76d059a1c52b66f963da183cdfea19164b36c55765092143733d", 22140},   // corpus-ft-v1
    {"cc66ce54eed83c2ebd02299d0de6b84c4b08b7813805eead179c213d89ffd188", 8064944}, // corpus-v2
    {"437381d9c95a852542fb9c2f8146ec6574c54b68533cae1c07b79f16c41b25b5", 42185609}, // corpus-v3: public-domain books + Python stdlib
};

struct TrainingState {
    int phase{0};
    int nscored{0};
    uint64_t best{0};
    int since{0};
    bool operator==(const TrainingState&) const = default;
};

struct TrainingCommit {
    std::vector<uint256> fps; // checkpoint fingerprints (display byte order)
    std::vector<uint256> wits; // v2: SHA256 of the fingerprint one step before each slice ends
    std::string url;
    CScript script;           // ticket output = payout destination
    int height{0};
    CAmount deposit{0};       // v3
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

/** v3: round e as made final by round e+1. */
struct TrainingFinal {
    int epoch{0};
    std::vector<std::string> paid;          // txid hex, sorted: paid in every block of round e+2
    std::vector<TrainingPayout> refunds;    // first block of round e+2, after the payouts
    std::map<std::string, std::string> outcome; // disputed target -> won / lost / undecided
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
    std::optional<TrainingFinal> final_prev;    // round epoch-1 made final (v3 after v3)
    /** 2 = exact. Lower only for rounds recomputed internally as context (never returned or cached). */
    int level{2};
};

/** Round `epoch` as seen from `tip` (which must be at or after the round's first block). Thread-safe, cached. */
TrainingRound GetTrainingRound(const CBlockIndex* tip, int epoch, BlockManager& blockman, const Consensus::Params& params);

/** Files nodes should hold now (hash -> size): all training text, and every checkpoint of the current and
 *  previous round (commits' slice checkpoints, each round's starting and resulting model). */
std::map<uint256, uint32_t> TrainingWantedFiles(const CBlockIndex* tip, BlockManager& blockman, const Consensus::Params& params);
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
