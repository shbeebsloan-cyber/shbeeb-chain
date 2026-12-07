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

#include <logging.h>
#include <util/fs.h>

#include <algorithm>
#include <fstream>
#include <iterator>
#include <optional>
#include <set>
#include <sstream>
#include <tuple>

namespace node {
namespace {

Mutex g_training_mutex;
std::map<uint256, TrainingRound> g_rounds GUARDED_BY(g_training_mutex); // finished rounds, by last block hash
// Finished rounds' resulting models, by last block hash, kept on disk in the blocks folder so a restart rolls
// forward from the newest one instead of re-reading the chain from genesis. Only a starting point: rounds are
// still recomputed from blocks when their details are needed, so a stale or edited file can't change results
// beyond the model a round trained from (which a commit must match, so a wrong one only makes us see no commits).
std::map<uint256, std::pair<uint256, TrainingState>> g_saved GUARDED_BY(g_training_mutex);
bool g_saved_loaded GUARDED_BY(g_training_mutex){false};

fs::path SavedPath(BlockManager& blockman) { return blockman.GetBlocksDir() / "training_rounds.txt"; }

void LoadSaved(BlockManager& blockman) EXCLUSIVE_LOCKS_REQUIRED(g_training_mutex)
{
    if (g_saved_loaded) return;
    g_saved_loaded = true;
    std::ifstream f{SavedPath(blockman).std_path()};
    std::string line;
    while (std::getline(f, line)) {
        // "end_hash model phase nscored best since"; older two-field lines are ignored (recomputed).
        std::istringstream in{line};
        std::string end, model;
        TrainingState st;
        if (!(in >> end >> model >> st.phase >> st.nscored >> st.best >> st.since)) continue;
        auto e = uint256::FromHex(end);
        auto m = uint256::FromHex(model);
        if (e && m && st.phase >= 0 && st.phase <= TRAINING_STAGES) g_saved[*e] = {*m, st};
    }
    if (!g_saved.empty()) LogInfo("Proof of training: loaded %d saved round results\n", g_saved.size());
}

void Save(BlockManager& blockman, const uint256& end, const uint256& canonical, const TrainingState& st) EXCLUSIVE_LOCKS_REQUIRED(g_training_mutex)
{
    if (!g_saved.emplace(end, std::pair{canonical, st}).second) return;
    std::ofstream f{SavedPath(blockman).std_path(), std::ios::app};
    f << end.GetHex() << ' ' << canonical.GetHex() << ' ' << st.phase << ' ' << st.nscored << ' ' << st.best << ' ' << st.since << '\n';
}

/** Mirrors advance(). round_score is nullopt when nothing was accepted. */
TrainingState Advance(const TrainingState& in, std::optional<uint64_t> round_score, const Consensus::Params& p)
{
    if (in.phase >= TRAINING_STAGES || !round_score) return in;
    const uint64_t s = std::min(*round_score, TRAINING_SCORE_CAP);
    TrainingState st = in;
    ++st.nscored;
    // s and best are <= 2^40 and gain is small, so neither product overflows.
    if (s * uint64_t(p.training_plateau_gain) > st.best * uint64_t(p.training_plateau_gain + 1)) {
        st.best = s;
        st.since = 0;
    } else {
        ++st.since;
    }
    if (st.nscored >= p.training_plateau_min && st.since >= p.training_plateau_patience) st = TrainingState{in.phase + 1};
    return st;
}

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

struct Entry {
    uint256 target;
    int slice{0};
    bool ok{false};
    uint64_t score{0};
    uint256 reveal; // v2 pass only
};

struct Msg {
    int ver{1};
    char kind{0};
    uint32_t epoch{0};
    uint256 base;
    std::vector<uint256> fps, wits;
    std::string url;
    std::vector<Entry> entries; // verdicts (v1: exactly one)
};

uint64_t ReadLE64(const std::vector<unsigned char>& b, size_t o)
{
    uint64_t v = 0;
    for (int i = 7; i >= 0; --i) v = v << 8 | b[o + i];
    return v;
}

/** Mirrors decode(). */
std::optional<Msg> Decode(const std::vector<unsigned char>& d)
{
    static const unsigned char head[4]{'S', 'H', 'B', 'T'};
    if (d.size() < 6 || !std::equal(head, head + 4, d.begin()) || (d[4] != 1 && d[4] != 2)) return std::nullopt;
    const std::vector<unsigned char> b(d.begin() + 6, d.end());
    Msg m;
    m.ver = d[4];
    m.kind = d[5];
    if (m.kind == 'C') {
        if (b.size() < 38) return std::nullopt;
        m.epoch = ReadLE32(b, 0);
        m.base = FromDisplay(b.data() + 4);
        const size_t n = b[36] | b[37] << 8;
        const size_t per = m.ver == 2 ? 64 : 32;
        const size_t off = 38 + per * n;
        if (b.size() < off + 1) return std::nullopt;
        for (size_t i = 0; i < n; ++i) m.fps.push_back(FromDisplay(b.data() + 38 + 32 * i));
        if (m.ver == 2) {
            for (size_t i = 0; i < n; ++i) m.wits.push_back(FromDisplay(b.data() + 38 + 32 * (n + i)));
        }
        const size_t ulen = b[off];
        if (b.size() != off + 1 + ulen) return std::nullopt;
        m.url.assign(b.begin() + off + 1, b.end());
        return m;
    }
    if (m.kind == 'V' && m.ver == 1 && b.size() == 4 + 32 + 2 + 1 + 8) {
        m.epoch = ReadLE32(b, 0);
        Entry e;
        e.target = FromDisplay(b.data() + 4);
        e.slice = b[36] | b[37] << 8;
        if (b[38] > 1) return std::nullopt;
        e.ok = b[38] == 1;
        e.score = ReadLE64(b, 39);
        m.entries.push_back(e);
        return m;
    }
    if (m.kind == 'V' && m.ver == 2 && b.size() >= 5) {
        m.epoch = ReadLE32(b, 0);
        const int count = b[4];
        size_t off = 5;
        for (int i = 0; i < count; ++i) {
            if (b.size() < off + 43) return std::nullopt;
            Entry e;
            e.target = FromDisplay(b.data() + off);
            e.slice = b[off + 32] | b[off + 33] << 8;
            if (b[off + 34] > 1) return std::nullopt;
            e.ok = b[off + 34] == 1;
            e.score = ReadLE64(b, off + 35);
            off += 43;
            if (e.ok) {
                if (b.size() < off + 32) return std::nullopt;
                e.reveal = FromDisplay(b.data() + off);
                off += 32;
            }
            m.entries.push_back(e);
        }
        if (off != b.size()) return std::nullopt;
        return m;
    }
    return std::nullopt;
}

/** v2 witness: SHA256 of the revealed fingerprint's display bytes, as a display-order uint256. */
uint256 Witness(const uint256& reveal)
{
    const std::vector<unsigned char> raw = Display(reveal);
    unsigned char digest[CSHA256::OUTPUT_SIZE];
    CSHA256().Write(raw.data(), raw.size()).Finalize(digest);
    return FromDisplay(digest);
}

/** Big-endian value of bytes, mod m. */
uint64_t ModBE(const std::vector<unsigned char>& bytes, uint64_t m)
{
    uint64_t r = 0;
    for (unsigned char c : bytes) r = ((r << 8) | c) % m;
    return r;
}

uint256 GenesisModel(const Consensus::Params& p) { return p.training_genesis_model; }

TrainingRound Compute(const CBlockIndex* tip, int e, const uint256& base, const TrainingState& start, BlockManager& blockman, const Consensus::Params& p)
{
    const int L = p.training_epoch, half = L / 2, nslices = p.training_slices;
    TrainingRound r;
    r.epoch = e;
    r.version = e * L >= p.training_v2_height ? 2 : 1;
    r.base = base;
    r.start = start;
    r.state = start;
    r.canonical = base;
    r.complete = tip->nHeight >= (e + 1) * L - 1;
    if (start.phase >= TRAINING_STAGES) return r; // schedule complete: no commits count, nothing is paid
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
            if (!msg || msg->epoch != uint32_t(e) || msg->ver != r.version) continue;
            if (msg->kind == 'C' && in_commit) {
                if (msg->base != base || int(msg->fps.size()) != nslices || tx.vout.size() < 2 ||
                    tx.vout[1].nValue < TRAINING_MIN_TICKET || tx.vout[1].scriptPubKey.size() > TRAINING_MAX_TICKET_SCRIPT ||
                    (!tx.vout[1].scriptPubKey.empty() && tx.vout[1].scriptPubKey[0] == OP_RETURN)) continue;
                r.commits[tx.GetHash().GetHex()] = TrainingCommit{msg->fps, msg->wits, msg->url, tx.vout[1].scriptPubKey, h};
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
        const int k = r.version == 1 ? 1 : std::min(TRAINING_MAX_CHECKERS, n - 1);
        for (int i = 0; i < n; ++i) {
            std::vector<unsigned char> buf = mid_be;
            const std::vector<unsigned char> t = Display(uint256::FromHex(order[i]).value());
            buf.insert(buf.end(), t.begin(), t.end());
            unsigned char digest[CSHA256::OUTPUT_SIZE];
            CSHA256().Write(buf.data(), buf.size()).Finalize(digest);
            const int s = ModBE({digest, digest + 32}, nslices);
            for (int j = 0; j < k; ++j) {
                r.assign[order[i]].emplace_back(order[(i + 1 + (rot + j) % (n - 1)) % n], (s + j) % nslices);
            }
        }
    }
    // Status of every job.
    std::map<std::string, std::vector<uint64_t>> scores;
    for (const auto& [target, js] : r.assign) {
        auto& st = r.jobs[target];
        st.assign(js.size(), "");
        scores[target].assign(js.size(), 0);
        for (size_t j = 0; j < js.size(); ++j) {
            auto it = verdicts.find({js[j].first, 1}); // must spend the checker's ticket
            if (it == verdicts.end()) continue;
            // v1: any verdict spending the ticket may match; v2: only the first (a ticket is spent once).
            const size_t nmsgs = r.version == 1 ? it->second.size() : 1;
            bool found = false;
            for (size_t m = 0; m < nmsgs && !found; ++m) {
                for (const Entry& v : it->second[m].entries) {
                    if (v.target.GetHex() != target || v.slice != js[j].second) continue;
                    if (!v.ok) {
                        st[j] = "fail";
                    } else if (r.version == 1 || Witness(v.reveal) == r.commits.at(target).wits.at(v.slice)) {
                        st[j] = "pass";
                        scores[target][j] = v.score;
                    } else {
                        st[j] = "forged";
                    }
                    found = true;
                    break;
                }
            }
        }
    }
    std::set<std::string> passed, dutiful;
    for (const auto& [target, st] : r.jobs) {
        const int passes = std::count(st.begin(), st.end(), "pass");
        if (r.version == 1 ? st[0] == "pass" : 2 * passes > int(st.size())) passed.insert(target);
    }
    if (r.version == 1) {
        for (const auto& [target, js] : r.assign) {
            if (!r.jobs[target][0].empty()) dutiful.insert(js[0].first);
        }
    } else {
        dutiful.insert(order.begin(), order.end());
        for (const auto& [target, js] : r.assign) {
            for (size_t j = 0; j < js.size(); ++j) {
                const std::string& st = r.jobs[target][j];
                if (st.empty() || st == "forged" || (st == "fail" && passed.count(target))) dutiful.erase(js[j].first);
            }
        }
    }
    std::optional<std::string> best;
    uint64_t best_score = 0;
    for (const std::string& t : order) {
        if (!r.assign.count(t)) continue;
        uint64_t score = 0;
        const bool ok = passed.count(t) && dutiful.count(t);
        if (ok) {
            r.accepted.push_back(t);
            bool first = true;
            for (size_t j = 0; j < r.jobs[t].size(); ++j) {
                if (r.jobs[t][j] != "pass") continue;
                score = first ? scores[t][j] : std::min(score, scores[t][j]);
                first = false;
            }
            if (!best || score > best_score) {
                best = t;
                best_score = score;
            }
        }
        r.result[t] = {passed.count(t) > 0, score};
    }
    if (r.accepted.size() > TRAINING_MAX_PAYOUTS) {
        // Keep the best-scoring ones (ties: lowest txid), then back to txid order.
        std::stable_sort(r.accepted.begin(), r.accepted.end(), [&](const std::string& a, const std::string& b) {
            return r.result[a].second > r.result[b].second;
        });
        r.accepted.resize(TRAINING_MAX_PAYOUTS);
        std::sort(r.accepted.begin(), r.accepted.end());
    }
    r.canonical = best ? r.commits[*best].fps.back() : base;
    r.state = Advance(start, best ? std::optional{best_score} : std::nullopt, p);
    return r;
}

} // namespace

const char* TrainingPhaseName(int phase)
{
    switch (phase) {
    case 0: return "byte-v1 pretrain";
    case 1: return "byte-v1 finetune";
    default: return "complete";
    }
}

TrainingRound GetTrainingRound(const CBlockIndex* tip, int epoch, BlockManager& blockman, const Consensus::Params& p)
{
    if (p.training_epoch <= 0 || epoch < 0 || !tip || epoch > tip->nHeight / p.training_epoch) return {};
    const int L = p.training_epoch;
    LOCK(g_training_mutex);
    LoadSaved(blockman);
    // Find the newest finished round before `epoch` whose result we know on this chain (in memory, else saved on
    // disk), then roll forward from there.
    auto end_of = [&](int e) { return tip->GetAncestor((e + 1) * L - 1); };
    int k = epoch - 1;
    uint256 base = GenesisModel(p);
    TrainingState state;
    for (; k >= 0; --k) {
        const uint256 end = end_of(k)->GetBlockHash();
        if (auto it = g_rounds.find(end); it != g_rounds.end()) {
            base = it->second.canonical;
            state = it->second.state;
            break;
        }
        if (auto it = g_saved.find(end); it != g_saved.end()) {
            std::tie(base, state) = it->second;
            break;
        }
    }
    auto finish = [&](int e, TrainingRound r) -> const TrainingRound& {
        const uint256 end = end_of(e)->GetBlockHash();
        Save(blockman, end, r.canonical, r.state);
        return g_rounds.emplace(end, std::move(r)).first->second;
    };
    for (++k; k < epoch; ++k) {
        const TrainingRound& r = finish(k, Compute(tip, k, base, state, blockman, p));
        base = r.canonical;
        state = r.state;
    }
    if (tip->nHeight >= (epoch + 1) * L - 1) {
        auto it = g_rounds.find(end_of(epoch)->GetBlockHash());
        if (it != g_rounds.end()) return it->second;
        return finish(epoch, Compute(tip, epoch, base, state, blockman, p));
    }
    return Compute(tip, epoch, base, state, blockman, p);
}

std::map<uint256, uint32_t> TrainingWantedFiles(const CBlockIndex* tip, BlockManager& blockman, const Consensus::Params& p)
{
    std::map<uint256, uint32_t> out;
    for (const TrainingText& t : TRAINING_TEXT) out[uint256::FromHex(t.sha256).value()] = t.size;
    if (p.training_epoch <= 0 || !tip) return out;
    const int e = tip->nHeight / p.training_epoch;
    for (int k = std::max(0, e - 1); k <= e; ++k) {
        const TrainingRound r = GetTrainingRound(tip, k, blockman, p);
        out[r.base] = TRAINING_CHECKPOINT_SIZE;
        if (r.complete) out[r.canonical] = TRAINING_CHECKPOINT_SIZE;
        for (const auto& [_, c] : r.commits) {
            for (const uint256& fp : c.fps) out[fp] = TRAINING_CHECKPOINT_SIZE;
        }
    }
    return out;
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
