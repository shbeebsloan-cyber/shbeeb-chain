// Copyright (c) The Shbeeb Chain developers
// Distributed under the MIT software license, see the accompanying
// file COPYING or http://www.opensource.org/licenses/mit-license.php.

#include <index/addressindex.h>

#include <common/args.h>
#include <crypto/sha256.h>
#include <dbwrapper.h>
#include <logging.h>
#include <primitives/block.h>
#include <primitives/transaction.h>
#include <serialize.h>
#include <undo.h>
#include <util/check.h>
#include <util/fs.h>

#include <ios>
#include <map>
#include <utility>

constexpr uint8_t DB_ADDRESSINDEX{'a'};

std::unique_ptr<AddressIndex> g_addressindex;

namespace {
uint256 ScriptKey(const CScript& script)
{
    uint256 out;
    CSHA256().Write(script.data(), script.size()).Finalize(out.begin());
    return out;
}

struct DBKey {
    uint256 script;
    uint32_t height{0};
    uint256 txid;

    DBKey() = default;
    DBKey(const uint256& s, uint32_t h, const uint256& t) : script(s), height(h), txid(t) {}

    template <typename Stream>
    void Serialize(Stream& s) const
    {
        ser_writedata8(s, DB_ADDRESSINDEX);
        s << script;
        ser_writedata32be(s, height);
        s << txid;
    }
    template <typename Stream>
    void Unserialize(Stream& s)
    {
        if (ser_readdata8(s) != DB_ADDRESSINDEX) throw std::ios_base::failure("Invalid format for address index DB key");
        s >> script;
        height = ser_readdata32be(s);
        s >> txid;
    }
};

struct DBValue {
    CAmount received{0};
    CAmount sent{0};
    uint8_t coinbase{0};
    SERIALIZE_METHODS(DBValue, obj) { READWRITE(obj.received, obj.sent, obj.coinbase); }
};
} // namespace

AddressIndex::AddressIndex(std::unique_ptr<interfaces::Chain> chain, size_t n_cache_size, bool f_memory, bool f_wipe)
    : BaseIndex(std::move(chain), "addressindex", "addressidx"),
      m_db{std::make_unique<DB>(gArgs.GetDataDirNet() / "indexes" / "addressindex" / "db", n_cache_size, f_memory, f_wipe)}
{
}

interfaces::Chain::NotifyOptions AddressIndex::CustomOptions()
{
    interfaces::Chain::NotifyOptions options;
    options.connect_undo_data = true;     // the outputs a block's inputs spend: their scripts and amounts
    options.disconnect_data = true;
    options.disconnect_undo_data = true;
    return options;
}

bool AddressIndex::Apply(const interfaces::BlockInfo& block, bool erase)
{
    const CBlock& b{*Assert(block.data)};
    CDBBatch batch(*m_db);
    for (size_t i = 0; i < b.vtx.size(); ++i) {
        const CTransaction& tx{*b.vtx[i]};
        std::map<uint256, DBValue> delta;
        for (const CTxOut& out : tx.vout) {
            if (out.scriptPubKey.IsUnspendable()) continue;    // OP_RETURN data has no address
            delta[ScriptKey(out.scriptPubKey)].received += out.nValue;
        }
        if (tx.IsCoinBase()) {
            for (auto& [_, v] : delta) v.coinbase = 1;
        } else if (block.height > 0) {
            const CTxUndo& undo{Assert(block.undo_data)->vtxundo.at(i - 1)};
            for (const Coin& coin : undo.vprevout) {
                delta[ScriptKey(coin.out.scriptPubKey)].sent += coin.out.nValue;
            }
        }
        for (const auto& [script, v] : delta) {
            const DBKey key{script, uint32_t(block.height), tx.GetHash().ToUint256()};
            if (erase) {
                batch.Erase(key);
            } else {
                batch.Write(key, v);
            }
        }
    }
    m_db->WriteBatch(batch);
    return true;
}

std::vector<AddressDelta> AddressIndex::History(const CScript& script) const
{
    const uint256 want{ScriptKey(script)};
    std::vector<AddressDelta> out;
    std::unique_ptr<CDBIterator> it(m_db->NewIterator());
    DBKey key;
    for (it->Seek(std::make_pair(DB_ADDRESSINDEX, want)); it->Valid() && it->GetKey(key) && key.script == want; it->Next()) {
        DBValue v;
        if (!it->GetValue(v)) {
            LogError("address index: unreadable entry");
            break;
        }
        out.push_back({int(key.height), key.txid, v.received, v.sent, v.coinbase != 0});
    }
    return out;
}

BaseIndex::DB& AddressIndex::GetDB() const { return *m_db; }
