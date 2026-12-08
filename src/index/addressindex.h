// Copyright (c) The Shbeeb Chain developers
// Distributed under the MIT software license, see the accompanying
// file COPYING or http://www.opensource.org/licenses/mit-license.php.

#ifndef BITCOIN_INDEX_ADDRESSINDEX_H
#define BITCOIN_INDEX_ADDRESSINDEX_H

#include <consensus/amount.h>
#include <index/base.h>
#include <interfaces/chain.h>
#include <script/script.h>
#include <uint256.h>

#include <cstddef>
#include <cstdint>
#include <memory>
#include <optional>
#include <vector>

inline constexpr bool DEFAULT_ADDRESSINDEX{false};

/** One transaction's effect on one output script: what it paid to the script and what it spent from it. */
struct AddressDelta {
    int height{0};
    uint256 txid;
    CAmount received{0};
    CAmount sent{0};
    bool coinbase{false};
};

/**
 * AddressIndex records, for every output script (address), each confirmed transaction that paid it or spent from
 * it, with the amounts. Spent amounts come from the block's undo data; disconnected blocks are erased the same way,
 * so the index always matches its best block. Used by the getaddresshistory RPC (block explorers, wallets).
 *
 * LevelDB key: 'a' | sha256(scriptPubKey) | height (big-endian, so history comes out in chain order) | txid.
 * Value: received, sent, coinbase.
 */
class AddressIndex final : public BaseIndex
{
private:
    std::unique_ptr<BaseIndex::DB> m_db;
    bool AllowPrune() const override { return false; }
    bool Apply(const interfaces::BlockInfo& block, bool erase);

protected:
    interfaces::Chain::NotifyOptions CustomOptions() override;
    bool CustomAppend(const interfaces::BlockInfo& block) override { return Apply(block, false); }
    bool CustomRemove(const interfaces::BlockInfo& block) override { return Apply(block, true); }
    BaseIndex::DB& GetDB() const override;

public:
    explicit AddressIndex(std::unique_ptr<interfaces::Chain> chain, size_t n_cache_size, bool f_memory = false, bool f_wipe = false);

    /** Every transaction touching this script, oldest first. */
    std::vector<AddressDelta> History(const CScript& script) const;
};

/// The global address index. May be null.
extern std::unique_ptr<AddressIndex> g_addressindex;

#endif // BITCOIN_INDEX_ADDRESSINDEX_H
