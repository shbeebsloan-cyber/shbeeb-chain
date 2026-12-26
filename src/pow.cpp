// Copyright (c) 2009-2010 Satoshi Nakamoto
// Copyright (c) 2009-present The Bitcoin Core developers
// Distributed under the MIT software license, see the accompanying
// file COPYING or http://www.opensource.org/licenses/mit-license.php.

#include <pow.h>

#include <algorithm>
#include <arith_uint256.h>
#include <chain.h>
#include <primitives/block.h>
#include <uint256.h>
#include <util/check.h>

static uint32_t ASERTBits(const CBlockIndex& known, int64_t parent_height, int64_t parent_time, const Consensus::Params& params)
{
    const CBlockIndex* anchor = known.GetAncestor(*params.asert_activation_height - 1);
    assert(anchor);
    // The anchor's parent time; genesis has none, so pretend it came one spacing earlier.
    const int64_t anchor_parent_time = anchor->pprev ? anchor->pprev->GetBlockTime()
                                                     : anchor->GetBlockTime() - params.nPowTargetSpacing;
    arith_uint256 ref_target;
    ref_target.SetCompact(anchor->nBits);
    return CalculateASERT(ref_target, params.nPowTargetSpacing, parent_time - anchor_parent_time, parent_height - anchor->nHeight,
                          UintToArith256(params.powLimit), params.asert_half_life).GetCompact();
}

std::optional<uint32_t> ExpectedASERTBits(const CBlockIndex& known, int64_t parent_height, int64_t parent_time, const Consensus::Params& params)
{
    if (params.fPowAllowMinDifficultyBlocks || !IsASERTActive(params, known.nHeight + 1)) return std::nullopt;
    return ASERTBits(known, parent_height, parent_time, params);
}

unsigned int GetNextWorkRequired(const CBlockIndex* pindexLast, const CBlockHeader *pblock, const Consensus::Params& params)
{
    assert(pindexLast != nullptr);
    unsigned int nProofOfWorkLimit = UintToArith256(params.powLimit).GetCompact();

    if (IsASERTActive(params, pindexLast->nHeight + 1)) {
        // Testnet escape hatch: a block more than two spacings late may use min difficulty.
        if (params.fPowAllowMinDifficultyBlocks &&
            pblock->GetBlockTime() > pindexLast->GetBlockTime() + params.nPowTargetSpacing * 2) {
            return nProofOfWorkLimit;
        }
        return ASERTBits(*pindexLast, pindexLast->nHeight, pindexLast->GetBlockTime(), params);
    }

    // Only change once per difficulty adjustment interval
    if ((pindexLast->nHeight+1) % params.DifficultyAdjustmentInterval() != 0)
    {
        if (params.fPowAllowMinDifficultyBlocks)
        {
            // Special difficulty rule for testnet:
            // If the new block's timestamp is more than 2* 10 minutes
            // then it MUST be a min-difficulty block.
            if (pblock->GetBlockTime() > pindexLast->GetBlockTime() + params.nPowTargetSpacing*2)
                return nProofOfWorkLimit;
            else
            {
                // Return the last non-special-min-difficulty-rules-block
                const CBlockIndex* pindex = pindexLast;
                while (pindex->pprev && pindex->nHeight % params.DifficultyAdjustmentInterval() != 0 && pindex->nBits == nProofOfWorkLimit)
                    pindex = pindex->pprev;
                return pindex->nBits;
            }
        }
        return pindexLast->nBits;
    }

    // Go back by what we want to be 14 days worth of blocks
    int nHeightFirst = pindexLast->nHeight - (params.DifficultyAdjustmentInterval()-1);
    assert(nHeightFirst >= 0);
    const CBlockIndex* pindexFirst = pindexLast->GetAncestor(nHeightFirst);
    assert(pindexFirst);

    return CalculateNextWorkRequired(pindexLast, pindexFirst->GetBlockTime(), params);
}

unsigned int CalculateNextWorkRequired(const CBlockIndex* pindexLast, int64_t nFirstBlockTime, const Consensus::Params& params)
{
    if (params.fPowNoRetargeting)
        return pindexLast->nBits;

    // Limit adjustment step
    int64_t nActualTimespan = pindexLast->GetBlockTime() - nFirstBlockTime;
    if (nActualTimespan < params.nPowTargetTimespan/4)
        nActualTimespan = params.nPowTargetTimespan/4;
    if (nActualTimespan > params.nPowTargetTimespan*4)
        nActualTimespan = params.nPowTargetTimespan*4;

    // Retarget
    const arith_uint256 bnPowLimit = UintToArith256(params.powLimit);
    arith_uint256 bnNew;

    // Special difficulty rule for Testnet4
    if (params.enforce_BIP94) {
        // Here we use the first block of the difficulty period. This way
        // the real difficulty is always preserved in the first block as
        // it is not allowed to use the min-difficulty exception.
        int nHeightFirst = pindexLast->nHeight - (params.DifficultyAdjustmentInterval()-1);
        const CBlockIndex* pindexFirst = pindexLast->GetAncestor(nHeightFirst);
        bnNew.SetCompact(pindexFirst->nBits);
    } else {
        bnNew.SetCompact(pindexLast->nBits);
    }

    bnNew *= nActualTimespan;
    bnNew /= params.nPowTargetTimespan;

    if (bnNew > bnPowLimit)
        bnNew = bnPowLimit;

    return bnNew.GetCompact();
}

bool IsASERTActive(const Consensus::Params& params, int height)
{
    return !params.fPowNoRetargeting && params.asert_activation_height && height >= *params.asert_activation_height;
}

// aserti3-2d, as specified for Bitcoin Cash (Nov 2020) with a 2^-16 fixed-point exponent
// and a cubic approximation of 2^x. Deterministic integer math only.
arith_uint256 CalculateASERT(const arith_uint256& ref_target, int64_t spacing, int64_t time_diff, int64_t height_diff,
                             const arith_uint256& pow_limit, int64_t half_life)
{
    assert(half_life > 0 && height_diff >= 0 && ref_target > 0 && ref_target <= pow_limit);
    // Clamp absurd inputs so the fixed-point math cannot overflow int64.
    const int64_t drift = std::clamp<int64_t>(time_diff - spacing * (height_diff + 1), -(int64_t{1} << 40), int64_t{1} << 40);
    const int64_t exponent = (drift * 65536) / half_life;
    int64_t shifts = exponent >> 16; // arithmetic shift (floor)
    const uint64_t frac = uint64_t(uint16_t(exponent));
    // factor = 2^16 * 2^(frac/2^16), approximated to within 0.013%
    const uint32_t factor = 65536 + uint32_t((uint64_t{195766423245049} * frac +
                                              uint64_t{971821376} * frac * frac +
                                              uint64_t{5127} * frac * frac * frac +
                                              (uint64_t{1} << 47)) >> 48);
    arith_uint256 next = ref_target;
    // ref_target * factor needs bits(ref)+17 bits; pre-shift big targets so it fits in 256.
    if (next.bits() > 238) {
        next >>= 16;
        next *= factor;
    } else {
        next *= factor;
        shifts -= 16;
    }
    if (shifts < 0) {
        next = shifts <= -256 ? arith_uint256{0} : (next >> int(-shifts));
    } else if (shifts > 0) {
        if (shifts >= 256 || int64_t(next.bits()) + shifts > 256) return pow_limit;
        next <<= int(shifts);
    }
    if (next == 0) return arith_uint256{1};
    if (next > pow_limit) return pow_limit;
    return next;
}

// Check that on difficulty adjustments, the new difficulty does not increase
// or decrease beyond the permitted limits.
bool PermittedDifficultyTransition(const Consensus::Params& params, int64_t height, uint32_t old_nbits, uint32_t new_nbits)
{
    if (params.fPowAllowMinDifficultyBlocks) return true;
    // ASERT can move the target every block; headers are still checked against the real rule on connect.
    if (IsASERTActive(params, height)) return true;

    if (height % params.DifficultyAdjustmentInterval() == 0) {
        int64_t smallest_timespan = params.nPowTargetTimespan/4;
        int64_t largest_timespan = params.nPowTargetTimespan*4;

        const arith_uint256 pow_limit = UintToArith256(params.powLimit);
        arith_uint256 observed_new_target;
        observed_new_target.SetCompact(new_nbits);

        // Calculate the largest difficulty value possible:
        arith_uint256 largest_difficulty_target;
        largest_difficulty_target.SetCompact(old_nbits);
        largest_difficulty_target *= largest_timespan;
        largest_difficulty_target /= params.nPowTargetTimespan;

        if (largest_difficulty_target > pow_limit) {
            largest_difficulty_target = pow_limit;
        }

        // Round and then compare this new calculated value to what is
        // observed.
        arith_uint256 maximum_new_target;
        maximum_new_target.SetCompact(largest_difficulty_target.GetCompact());
        if (maximum_new_target < observed_new_target) return false;

        // Calculate the smallest difficulty value possible:
        arith_uint256 smallest_difficulty_target;
        smallest_difficulty_target.SetCompact(old_nbits);
        smallest_difficulty_target *= smallest_timespan;
        smallest_difficulty_target /= params.nPowTargetTimespan;

        if (smallest_difficulty_target > pow_limit) {
            smallest_difficulty_target = pow_limit;
        }

        // Round and then compare this new calculated value to what is
        // observed.
        arith_uint256 minimum_new_target;
        minimum_new_target.SetCompact(smallest_difficulty_target.GetCompact());
        if (minimum_new_target > observed_new_target) return false;
    } else if (old_nbits != new_nbits) {
        return false;
    }
    return true;
}

// Bypasses the actual proof of work check during fuzz testing with a simplified validation checking whether
// the most significant bit of the last byte of the hash is set.
bool CheckProofOfWork(uint256 hash, unsigned int nBits, const Consensus::Params& params)
{
    if (EnableFuzzDeterminism()) return (hash.data()[31] & 0x80) == 0;
    return CheckProofOfWorkImpl(hash, nBits, params);
}

std::optional<arith_uint256> DeriveTarget(unsigned int nBits, const uint256 pow_limit)
{
    bool fNegative;
    bool fOverflow;
    arith_uint256 bnTarget;

    bnTarget.SetCompact(nBits, &fNegative, &fOverflow);

    // Check range
    if (fNegative || bnTarget == 0 || fOverflow || bnTarget > UintToArith256(pow_limit))
        return {};

    return bnTarget;
}

bool CheckProofOfWorkImpl(uint256 hash, unsigned int nBits, const Consensus::Params& params)
{
    auto bnTarget{DeriveTarget(nBits, params.powLimit)};
    if (!bnTarget) return false;

    // Check proof of work matches claimed amount
    if (UintToArith256(hash) > bnTarget)
        return false;

    return true;
}
