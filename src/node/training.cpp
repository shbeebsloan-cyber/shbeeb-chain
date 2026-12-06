// Copyright (c) 2026 Shbeeb Chain
// Distributed under the MIT software license, see the accompanying
// file COPYING or http://www.opensource.org/licenses/mit-license.php.

#include <node/training.h>

#include <chain.h>
#include <consensus/params.h>
#include <crypto/sha256.h>
#include <node/blockstorage.h>
#include <primitives/block.h>
#include <sync.h>
#include <util/strencodings.h>
#include <validation.h>

#include <algorithm>
#include <iterator>
#include <optional>
#include <set>

namespace node {
namespace {

Mutex g_training_mutex;
std::map<uint256, TrainingRound> g_rounds GUARDED_BY(g_training_mutex); // finished rounds, by last block hash

// Display (RPC) byte order <-> uint256.
std::vector<unsigned char> Display(const uint256& h) { return {std::make_reverse_iterator(h.end()), std::make_reverse_iterator(h.begin())}; }
uint256 FromDisplay(const unsigned char* p)
{
    uint256 r;
    std::reverse_copy(p, p + 32, r.begin());
    return r;
}

uint32_t ReadLE32(const std::vector<unsigned char>& b, size_t o) { return b[o] | b[o + 1] << 8 | b[o + 2] << 16 | uint32_t(b[o + 3]) << 24; }

/** Data of `OP_RETURN <one push>` (direct, PUSHDATA1 or PUSHDATA2 only), else nullopt. Mirrors op_return_data(). */
std::optional<std::vector<unsigned char>> OpReturnData(const CScript& s)
{
    if (s.size() < 2 || s[0] != OP_RETURN) return std::nullopt;
    const unsigned char op = s[1];
    size_t n, i;
    if (op <= 75) {
        n = op; i = 2;
    } else if (op == OP_PUSHDATA1 && s.size() >= 3) {
        n = s[2]; i = 3;
    } else if (op == OP_PUSHDATA2 && s.size() >= 4) {
        n = s[2] | s[3] << 8; i = 4;
    } else {
        return std::nullopt;
    }
    if (s.size() != i + n) return std::nullopt;
    return std::vector<unsigned char>(s.begin() + i, s.end());
}

struct Msg {
    char kind{0};
    uint32_t epoch{0};
    uint256 base, target;
    std::vector<uint256> fps;
    std::string url;
    int slice{0};
    bool ok{false};
    uint64_t score{0};
};

/** Mirrors decode(). */
std::optional<Msg> Decode(const std::vector<unsigned char>& d)
{
    static const unsigned char head[5]{'S', 'H', 'B', 'T', 1};
    if (d.size() < 6 || !std::equal(head, head + 5, d.begin())) return std::nullopt;
    const std::vector<unsigned char> b(d.begin() + 6, d.end());
    Msg m;
    m.kind = d[5];
    if (m.kind == 'C') {
        if (b.size() < 38) return std::nullopt;
        m.epoch = ReadLE32(b, 0);
        m.base = FromDisplay(b.data() + 4);
        const size_t n = b[36] | b[37] << 8;
        const size_t off = 38 + 32 * n;
        if (b.size() < off + 1) return std::nullopt;
        for (size_t i = 0; i < n; ++i) m.fps.push_back(FromDisplay(b.data() + 38 + 32 * i));
        const size_t ulen = b[off];
        if (b.size() != off + 1 + ulen) return std::nullopt;
        m.url.assign(b.begin() + off + 1, b.end());
        return m;
    }
    if (m.kind == 'V' && b.size() == 4 + 32 + 2 + 1 + 8) {
        m.epoch = ReadLE32(b, 0);
        m.target = FromDisplay(b.data() + 4);
        m.slice = b[36] | b[37] << 8;
        if (b[38] > 1) return std::nullopt;
        m.ok = b[38] == 1;
        for (int i = 7; i >= 0; --i) m.score = m.score << 8 | b[39 + i];
        return m;
    }
    return std::nullopt;
}

/** Big-endian value of bytes, mod m. */
uint64_t ModBE(const std::vector<unsigned char>& bytes, uint64_t m)
{
    uint64_t r = 0;
    for (unsigned char c : bytes) r = ((r << 8) | c) % m;
    return r;
}

uint256 GenesisModel(const Consensus::Params& p) { return p.training_genesis_model; }

TrainingRound Compute(const CBlockIndex* tip, int e, const uint256& base, BlockManager& blockman, const Consensus::Params& p)
{
    const int L = p.training_epoch, half = L / 2, nslices = p.training_slices;
    TrainingRound r;
    r.epoch = e;
    r.base = base;
    std::map<std::pair<std::string, uint32_t>, std::vector<Msg>> verdicts; // by input 0 outpoint
    for (int h = e * L; h < (e + 1) * L && h <= tip->nHeight; ++h) {
        const CBlockIndex* idx = tip->GetAncestor(h);
        CBlock block;
        if (!blockman.ReadBlock(block, *idx)) throw std::runtime_error("training ledger: cannot read block");
        const bool in_commit = h < e * L + half;
        for (size_t t = 1; t < block.vtx.size(); ++t) {
            const CTransaction& tx = *block.vtx[t];
            if (tx.vout.empty()) continue;
            auto data = OpReturnData(tx.vout[0].scriptPubKey);
            if (!data) continue;
            auto msg = Decode(*data);
            if (!msg || msg->epoch != uint32_t(e)) continue;
            if (msg->kind == 'C' && in_commit) {
                if (msg->base != base || int(msg->fps.size()) != nslices || tx.vout.size() < 2 ||
                    tx.vout[1].nValue < TRAINING_MIN_TICKET ||
                    (!tx.vout[1].scriptPubKey.empty() && tx.vout[1].scriptPubKey[0] == OP_RETURN)) continue;
                r.commits[tx.GetHash().GetHex()] = TrainingCommit{msg->fps, msg->url, tx.vout[1].scriptPubKey, h};
            } else if (msg->kind == 'V' && !in_commit) {
                const COutPoint& in = tx.vin[0].prevout;
                verdicts[{in.hash.GetHex(), in.n}].push_back(*msg);
            }
        }
    }
    std::vector<std::string> order;
    for (const auto& [txid, _] : r.commits) order.push_back(txid); // std::map keeps hex order
    const int n = order.size();
    if (n >= 2 && tip->nHeight >= e * L + half - 1) {
        const uint256 mid = tip->GetAncestor(e * L + half - 1)->GetBlockHash();
        const std::vector<unsigned char> mid_be = Display(mid);
        const uint64_t rot = ModBE(mid_be, n - 1);
        for (int i = 0; i < n; ++i) {
            std::vector<unsigned char> buf = mid_be;
            const std::vector<unsigned char> t = Display(uint256::FromHex(order[i]).value());
            buf.insert(buf.end(), t.begin(), t.end());
            unsigned char digest[CSHA256::OUTPUT_SIZE];
            CSHA256().Write(buf.data(), buf.size()).Finalize(digest);
            const int s = ModBE({digest, digest + 32}, nslices);
            r.assign[order[i]] = {order[(i + 1 + rot) % n], s};
        }
    }
    std::set<std::string> did_check;
    for (const auto& [target, job] : r.assign) {
        auto it = verdicts.find({job.first, 1}); // must spend the checker's ticket
        if (it == verdicts.end()) continue;
        for (const Msg& v : it->second) {
            if (v.target.GetHex() == target && v.slice == job.second) {
                r.result[target] = {v.ok, v.score};
                did_check.insert(job.first);
                break;
            }
        }
    }
    std::optional<std::string> best;
    uint64_t best_score = 0;
    for (const std::string& t : order) {
        auto res = r.result.find(t);
        if (res == r.result.end() || !res->second.first || !did_check.count(t)) continue;
        r.accepted.push_back(t);
        if (!best || res->second.second > best_score) {
            best = t;
            best_score = res->second.second;
        }
    }
    r.canonical = best ? r.commits[*best].fps.back() : base;
    r.complete = tip->nHeight >= (e + 1) * L - 1;
    return r;
}

} // namespace

TrainingRound GetTrainingRound(const CBlockIndex* tip, int epoch, BlockManager& blockman, const Consensus::Params& p)
{
    if (p.training_epoch <= 0 || epoch < 0 || !tip || epoch * p.training_epoch > tip->nHeight) return {};
    const int L = p.training_epoch;
    LOCK(g_training_mutex);
    // Find the newest finished round at or before `epoch - 1` that is cached on this chain, then roll forward.
    auto end_of = [&](int e) { return tip->GetAncestor((e + 1) * L - 1); };
    int k = epoch - 1;
    uint256 base = GenesisModel(p);
    for (; k >= 0; --k) {
        auto it = g_rounds.find(end_of(k)->GetBlockHash());
        if (it != g_rounds.end()) {
            base = it->second.canonical;
            break;
        }
    }
    for (++k; k < epoch; ++k) {
        TrainingRound r = Compute(tip, k, base, blockman, p);
        base = r.canonical;
        g_rounds.emplace(end_of(k)->GetBlockHash(), std::move(r));
    }
    if (tip->nHeight >= (epoch + 1) * L - 1) {
        auto it = g_rounds.find(end_of(epoch)->GetBlockHash());
        if (it != g_rounds.end()) return it->second;
        TrainingRound r = Compute(tip, epoch, base, blockman, p);
        g_rounds.emplace(end_of(epoch)->GetBlockHash(), r);
        return r;
    }
    return Compute(tip, epoch, base, blockman, p);
}

std::vector<TrainingPayout> GetTrainingPayouts(const CBlockIndex* prev, BlockManager& blockman, const Consensus::Params& p)
{
    if (p.training_epoch <= 0 || !prev) return {};
    const int height = prev->nHeight + 1;
    const int e = height / p.training_epoch;
    if (e < 1) return {};
    const TrainingRound r = GetTrainingRound(prev, e - 1, blockman, p);
    if (r.accepted.empty()) return {};
    const CAmount each = GetBlockSubsidy(height, p) * TRAINING_SHARE_PCT / 100 / CAmount(r.accepted.size());
    std::vector<TrainingPayout> out;
    for (const std::string& t : r.accepted) out.push_back({r.commits.at(t).script, each});
    return out;
}

} // namespace node
