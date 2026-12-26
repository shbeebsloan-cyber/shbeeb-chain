// Copyright (c) 2009-2010 Satoshi Nakamoto
// Copyright (c) 2009-present The Bitcoin Core developers
// Distributed under the MIT software license, see the accompanying
// file COPYING or http://www.opensource.org/licenses/mit-license.php.

#ifndef BITCOIN_CONSENSUS_PARAMS_H
#define BITCOIN_CONSENSUS_PARAMS_H

#include <script/verify_flags.h>
#include <consensus/amount.h>
#include <uint256.h>

#include <array>
#include <chrono>
#include <cstdint>
#include <limits>
#include <map>
#include <optional>
#include <vector>

namespace Consensus {

/**
 * A buried deployment is one where the height of the activation has been hardcoded into
 * the client implementation long after the consensus change has activated. See BIP 90.
 * Consensus changes for which the new rules are enforced from genesis are not listed here.
 */
enum BuriedDeployment : int16_t {
    // buried deployments get negative values to avoid overlap with DeploymentPos
    DEPLOYMENT_HEIGHTINCB = std::numeric_limits<int16_t>::min(),
    DEPLOYMENT_CLTV,
    DEPLOYMENT_DERSIG,
    DEPLOYMENT_CSV,
    // SCRIPT_VERIFY_WITNESS is enforced from genesis, but the check for downloading
    // missing witness data is not. BIP 147 also relies on hardcoded activation height.
    DEPLOYMENT_SEGWIT,
};
constexpr bool ValidDeployment(BuriedDeployment dep) { return dep <= DEPLOYMENT_SEGWIT; }

enum DeploymentPos : uint16_t {
    DEPLOYMENT_TESTDUMMY,
    // NOTE: Also add new deployments to VersionBitsDeploymentInfo in deploymentinfo.cpp
    // Removing an entry may require bumping MinBIP9WarningHeight.
    MAX_VERSION_BITS_DEPLOYMENTS
};
constexpr bool ValidDeployment(DeploymentPos dep) { return dep < MAX_VERSION_BITS_DEPLOYMENTS; }

/**
 * Struct for each individual consensus rule change using BIP9.
 */
struct BIP9Deployment {
    /** Bit position to select the particular bit in nVersion. */
    int bit{28};
    /** Start MedianTime for version bits miner confirmation. Can be a date in the past */
    int64_t nStartTime{NEVER_ACTIVE};
    /** Timeout/expiry MedianTime for the deployment attempt. */
    int64_t nTimeout{NEVER_ACTIVE};
    /** If lock in occurs, delay activation until at least this block
     *  height.  Note that activation will only occur on a retarget
     *  boundary.
     */
    int min_activation_height{0};
    /** Period of blocks to check signalling in (usually retarget period, ie params.DifficultyAdjustmentInterval()) */
    uint32_t period{2016};
    /**
     * Minimum blocks including miner confirmation of the total of 2016 blocks in a retargeting period,
     * which is also used for BIP9 deployments.
     * Examples: 1916 for 95%, 1512 for testchains.
     */
    uint32_t threshold{1916};

    /** Constant for nTimeout very far in the future. */
    static constexpr int64_t NO_TIMEOUT = std::numeric_limits<int64_t>::max();

    /** Special value for nStartTime indicating that the deployment is always active.
     *  This is useful for testing, as it means tests don't need to deal with the activation
     *  process (which takes at least 3 BIP9 intervals). Only tests that specifically test the
     *  behaviour during activation cannot use this. */
    static constexpr int64_t ALWAYS_ACTIVE = -1;

    /** Special value for nStartTime indicating that the deployment is never active.
     *  This is useful for integrating the code changes for a new feature
     *  prior to deploying it on some or all networks. */
    static constexpr int64_t NEVER_ACTIVE = -2;
};

/**
 * Parameters that influence chain consensus.
 */
struct Params {
    uint256 hashGenesisBlock;
    int nSubsidyHalvingInterval;
    /**
     * Hashes of blocks that
     * - are known to be consensus valid, and
     * - buried in the chain, and
     * - fail if the default script verify flags are applied.
     */
    std::map<uint256, script_verify_flags> script_flag_exceptions;
    /** Block height and hash at which BIP34 becomes active */
    int BIP34Height;
    uint256 BIP34Hash;
    /** Block height at which BIP65 becomes active */
    int BIP65Height;
    /** Block height at which BIP66 becomes active */
    int BIP66Height;
    /** Block height at which CSV (BIP68, BIP112 and BIP113) becomes active */
    int CSVHeight;
    /** Block height at which Segwit (BIP141, BIP143 and BIP147) becomes active.
     * Note that segwit v0 script rules are enforced on all blocks except the
     * BIP 16 exception blocks. */
    int SegwitHeight;
    /** Don't warn about unknown BIP 9 activations below this height.
     * This prevents us from warning about the CSV, segwit and taproot activations. */
    int MinBIP9WarningHeight;
    std::array<BIP9Deployment,MAX_VERSION_BITS_DEPLOYMENTS> vDeployments;
    /** Proof of work parameters */
    uint256 powLimit;
    bool fPowAllowMinDifficultyBlocks;
    /**
      * Enforce BIP94 timewarp attack mitigation. On testnet4 this also enforces
      * the block storm mitigation.
      */
    bool enforce_BIP94;
    bool fPowNoRetargeting;
    /**
     * Shbeeb: per-block ASERT difficulty (aserti3-2d). Blocks at or above this height
     * use ASERT anchored on the block just before it; unset keeps the old retarget.
     */
    std::optional<int> asert_activation_height;
    /** ASERT half-life in seconds: the target doubles/halves per half-life of drift. */
    int64_t asert_half_life{0};
    /** Shbeeb proof of training (node/training.h): round length in blocks (0 = off), checkpoint slices per
     *  commit, and the fingerprint of the model round 0 trains from. */
    int training_epoch{0};
    int training_slices{0};
    uint256 training_genesis_model{};
    /** First height whose round uses proof-of-training v2 (rounds starting at or after it). */
    int training_v2_height{0};
    /** First height whose round uses proof-of-training v3 (deposits, escrowed pay, disputes). Default: never. */
    int training_v3_height{std::numeric_limits<int>::max()};
    /** First height whose round may train the byte-v2 phases of the schedule (node/training.h). Default: never. */
    int training_model2_height{std::numeric_limits<int>::max()};
    /** First height whose round may train the model ladder (byte-v3..v5, then continual training). */
    int training_ladder_height{std::numeric_limits<int>::max()};
    /** First height whose round's next model is the exact average of every accepted commit (node/training.h). */
    int training_merge_height{std::numeric_limits<int>::max()};
    /** v4 (contrib/shbeeb/training/AVAILABILITY.md): fallback commits, line choice, rollback on an empty round. */
    int training_fallback_height{std::numeric_limits<int>::max()};
    /** Part C, experts (contrib/shbeeb/training/DELTA-AND-EXPERTS.md): from this height, rounds in phase
     *  training_experts_phase or later train TRAINING_LANES models side by side (node::TrainingExpertsOn). */
    int training_experts_height{std::numeric_limits<int>::max()};
    int training_experts_phase{13};
    /** Part B, compressed finals (contrib/shbeeb/training/DELTA-AND-EXPERTS.md): from this height, commits in phase
     *  training_compress_phase or later commit base + Q(result - base) as their final (4 bits a weight). Trainers
     *  and checkers apply the rule; the node only reports it (gettraininginfo schedule_rule). */
    int training_compress_height{std::numeric_limits<int>::max()};
    int training_compress_phase{8};
    // First commit round whose deposit survives an ordinary incorrect FAIL. Rewards are unchanged.
    int training_deposit_protection_height{std::numeric_limits<int>::max()};
    /** One-off restitution (v0.2.8): the block at this height (a round's first block) also re-issues the deposit of
     *  every commit of round training_restitution_round that its final result neither paid nor refunded. Main: round
     *  204, whose checks never reached a block. Default: never. */
    int training_restitution_height{std::numeric_limits<int>::max()};
    int training_restitution_round{-1};
    /** Rounds starting at or after this height only count commits and disputes whose payout output is a standard
     *  address (node::TrainingPayScript), so no payout can use up the paying block's signature-check limit. */
    int training_scripts_height{std::numeric_limits<int>::max()};
    /** "Fair checks" (node/training.h): rounds starting at or after this height use independent checker draws, always
     *  check the final slice, repeat disputed slices before anybody is punished, fail a commit on one proven false
     *  slice, use the middle score, and return every deposit that wasn't earned by cheating or skipped duties. */
    int training_fair_height{std::numeric_limits<int>::max()};
    /** Held-out batches a check scores (protocol.py HELDOUT); bounds the highest possible score. */
    int training_heldout{4};
    /** Blocks at or after this height may be at most MAX_FUTURE_BLOCK_TIME_TIGHT ahead of the node's clock. */
    int block_time_limit_height{std::numeric_limits<int>::max()};
    /** First height whose round may train the first transformer (tok-t1, phase 7) and the continual phases after it. */
    int training_transformer_height{std::numeric_limits<int>::max()};
    /** First height whose round may train tok-t2 (phase 8, ~126M weights) and the continual phases after it. */
    int training_tokt2_height{std::numeric_limits<int>::max()};
    /** First height whose round may train tok-t3 (phase 9, ~319M weights), the last pretrained model. */
    int training_tokt3_height{std::numeric_limits<int>::max()};
    /** First height whose round may train the phases after tok-t3: Shbeeb SLM, AI 2, AI 3, then the subjects. */
    int training_slm_height{std::numeric_limits<int>::max()};
    /** Accepted commits Shbeeb SLM's phase needs before it may end (100 tokens per weight on main). */
    int training_slm_floor{0};
    /** From this height no schedule phase ends: the model trains forever (block 20,000,000 on main and testnet). */
    int training_forever_height{std::numeric_limits<int>::max()};
    /** v3: minimum commit deposit (halving with the subsidy: TrainingMinDeposit) and dispute bond (burned to OP_RETURN
     * "SHBD", re-issued by the coinbase). */
    CAmount training_deposit{0};
    CAmount training_bond{0};
    /** Automatic schedule (node/training.h): a phase ends after at least plateau_min scored rounds with
     *  plateau_patience in a row that didn't beat the phase's best score by more than 1/plateau_gain. */
    int training_plateau_min{24};
    int training_plateau_patience{12};
    int training_plateau_gain{200};
    int64_t nPowTargetSpacing;
    int64_t nPowTargetTimespan;
    std::chrono::seconds PowTargetSpacing() const
    {
        return std::chrono::seconds{nPowTargetSpacing};
    }
    int64_t DifficultyAdjustmentInterval() const { return nPowTargetTimespan / nPowTargetSpacing; }
    /** The best chain should have at least this much work */
    uint256 nMinimumChainWork;
    /** By default assume that the signatures in ancestors of this block are valid */
    uint256 defaultAssumeValid;

    /**
     * If true, witness commitments contain a payload equal to a Bitcoin Script solution
     * to the signet challenge. See BIP325.
     */
    bool signet_blocks{false};
    std::vector<uint8_t> signet_challenge;

    int DeploymentHeight(BuriedDeployment dep) const
    {
        switch (dep) {
        case DEPLOYMENT_HEIGHTINCB:
            return BIP34Height;
        case DEPLOYMENT_CLTV:
            return BIP65Height;
        case DEPLOYMENT_DERSIG:
            return BIP66Height;
        case DEPLOYMENT_CSV:
            return CSVHeight;
        case DEPLOYMENT_SEGWIT:
            return SegwitHeight;
        } // no default case, so the compiler can warn about missing cases
        return std::numeric_limits<int>::max();
    }
};

} // namespace Consensus

#endif // BITCOIN_CONSENSUS_PARAMS_H
