// Copyright (c) 2026 Shbeeb Chain
// Distributed under the MIT software license, see the accompanying
// file COPYING or http://www.opensource.org/licenses/mit-license.php.

#ifndef BITCOIN_NODE_TRAINING_H
#define BITCOIN_NODE_TRAINING_H

#include <consensus/amount.h>
#include <script/script.h>
#include <uint256.h>

#include <map>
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
 */
namespace node {

static constexpr CAmount TRAINING_MIN_TICKET{100'000};
static constexpr int TRAINING_SHARE_PCT{25};
static constexpr int TRAINING_MAX_CHECKERS{3}; // v2
/** At most this many trainers are paid per round (highest scores first, ties to the lowest txid), and a ticket's
 *  scriptPubKey may be at most TRAINING_MAX_TICKET_SCRIPT bytes, so the required coinbase stays small (~43 KB). */
static constexpr size_t TRAINING_MAX_PAYOUTS{1000};
static constexpr size_t TRAINING_MAX_TICKET_SCRIPT{34};

/**
 * Automatic schedule (mirrors protocol.py STAGES/advance): nodes measure training from chain data alone. A round's
 * score is the next model's score (rounds with nothing accepted don't count). A phase ends once it has at least
 * training_plateau_min scored rounds and training_plateau_patience in a row that didn't beat the phase's best by
 * more than 1/training_plateau_gain; the next round starts the next phase from the last model.
 * Phases: 0 byte-v1 pretrain, 1 byte-v1 finetune, 2 complete (commits ignored, no training rewards).
 */
static constexpr int TRAINING_STAGES{2};
static constexpr uint64_t TRAINING_SCORE_CAP{uint64_t{1} << 40};
const char* TrainingPhaseName(int phase);

/** Files the network shares peer to peer (node/blobs.h), named by SHA256: the training text of each phase
 *  (index = phase; must match ptrain.CORPORA/PHASES) and byte-v1 checkpoints (exact size, so a commit can't make
 *  nodes download anything bigger). */
struct TrainingText {
    const char* sha256;
    uint32_t size;
};
static constexpr TrainingText TRAINING_TEXT[TRAINING_STAGES]{
    {"b425163d74edae663dd0282b42414d552ee04522cc73d82a38b5edeb30307a98", 404479},  // corpus-v1
    {"14a159713d8c76d059a1c52b66f963da183cdfea19164b36c55765092143733d", 22140},   // corpus-ft-v1
};
static constexpr uint32_t TRAINING_CHECKPOINT_SIZE{1638405};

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
};

struct TrainingRound {
    int epoch{0};
    int version{1};
    bool complete{false};
    TrainingState start; // schedule state this round runs in
    TrainingState state; // after this round (what the next round runs in)
    uint256 base;      // model fingerprint this round trains from
    uint256 canonical; // model the next round trains from
    std::map<std::string, TrainingCommit> commits; // by txid hex (sorted, as the rules order them)
    std::vector<std::string> accepted;             // txid hex, sorted
    std::map<std::string, std::vector<std::pair<std::string, int>>> assign; // target -> [(checker, slice)]
    std::map<std::string, std::vector<std::string>> jobs; // target -> status per checker: pass/fail/forged/""
    std::map<std::string, std::pair<bool, uint64_t>> result; // target -> (passed its checks, score if accepted)
};

struct TrainingPayout {
    CScript script;
    CAmount amount;
};

/** Round `epoch` as seen from `tip` (which must be at or after the round's first block). Thread-safe, cached. */
TrainingRound GetTrainingRound(const CBlockIndex* tip, int epoch, BlockManager& blockman, const Consensus::Params& params);

/** Files nodes should hold now (hash -> size): all training text, and every checkpoint of the current and
 *  previous round (commits' slice checkpoints, each round's starting and resulting model). */
std::map<uint256, uint32_t> TrainingWantedFiles(const CBlockIndex* tip, BlockManager& blockman, const Consensus::Params& params);

/** Outputs the coinbase of the block after `prev` must carry at positions 1..n. Empty when the feature is off. */
std::vector<TrainingPayout> GetTrainingPayouts(const CBlockIndex* prev, BlockManager& blockman, const Consensus::Params& params);

} // namespace node

#endif // BITCOIN_NODE_TRAINING_H
