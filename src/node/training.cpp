// Copyright (c) 2026 Shbeeb Chain
// Distributed under the MIT software license, see the accompanying
// file COPYING or http://www.opensource.org/licenses/mit-license.php.

#include <node/training.h>

#include <node/blobs.h>

#include <chain.h>
#include <consensus/params.h>
#include <crypto/common.h>
#include <crypto/sha256.h>
#include <node/blockstorage.h>
#include <primitives/block.h>
#include <sync.h>
#include <tinyformat.h>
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
/** What a finished round hands the next one: its base, schedule state, and (v4) fallback head and lineage. */
struct Known {
    uint256 canonical;
    TrainingState state;
    uint256 fallback_head;
    std::vector<uint256> lineage;
    std::vector<TrainingLane> experts; // part C: lanes 1.. (base, state, fallback_head, lineage), empty before experts
    uint256 trunk;                     // part C: the general model the experts forked from
};

/** Known as the next round sees it after round r. */
Known NextOf(const TrainingRound& r)
{
    Known k{r.canonical, r.state, r.next_fallback_head, r.next_lineage, {}, r.trunk};
    for (const TrainingLane& ln : r.lanes) {
        TrainingLane n;
        n.base = ln.canonical;
        n.state = ln.next_state;
        n.fallback_head = ln.next_fallback_head;
        n.lineage = ln.next_lineage;
        k.experts.push_back(std::move(n));
    }
    return k;
}

std::optional<std::vector<uint256>> ParseList(const std::string& s)
{
    std::vector<uint256> out;
    if (s == "-") return out;
    std::istringstream ls{s};
    std::string part;
    while (std::getline(ls, part, ',')) {
        auto x = uint256::FromHex(part);
        if (!x || out.size() >= TRAINING_LINEAGE) return std::nullopt;
        out.push_back(*x);
    }
    return out;
}

std::string JoinList(const std::vector<uint256>& v)
{
    std::string s;
    for (const uint256& x : v) s += (s.empty() ? "" : ",") + x.GetHex();
    return s.empty() ? "-" : s;
}
std::map<uint256, Known> g_saved GUARDED_BY(g_training_mutex);
bool g_saved_loaded GUARDED_BY(g_training_mutex){false};

fs::path SavedPath(BlockManager& blockman) { return blockman.GetBlocksDir() / "training_rounds.txt"; }

void LoadSaved(BlockManager& blockman) EXCLUSIVE_LOCKS_REQUIRED(g_training_mutex)
{
    if (g_saved_loaded) return;
    g_saved_loaded = true;
    std::ifstream f{SavedPath(blockman).std_path()};
    std::string line;
    while (std::getline(f, line)) {
        // "end_hash model phase nscored best since work prev_best fallback_head lineage" (lineage: comma-separated,
        // "-" if empty). Lines from builds before v4 lack the last two and are ignored (recomputed once).
        // Part C: once experts have begun the line starts with "x" (so builds before part C skip it) and ends with
        // the lanes, ';'-separated, each "base/phase/nscored/best/since/work/prev_best/fallback_head/lineage".
        std::istringstream in{line};
        std::string end, model, fb, lin, lanes;
        TrainingState st;
        if (!(in >> end >> model >> st.phase >> st.nscored >> st.best >> st.since >> st.work >> st.prev_best >> fb >> lin)) continue;
        const bool has_lanes = end.size() == 65 && end[0] == 'x';
        std::string trunk;
        if (has_lanes && !(in >> lanes >> trunk)) continue;
        auto e = uint256::FromHex(has_lanes ? end.substr(1) : end);
        auto m = uint256::FromHex(model);
        auto f = uint256::FromHex(fb);
        auto li = ParseList(lin);
        if (!e || !m || !f || !li || st.phase < 0 || st.phase >= TRAINING_UNLIMITED) continue;
        Known k{*m, st, *f, *li, {}, {}};
        if (has_lanes) {
            auto t = uint256::FromHex(trunk);
            if (!t) continue;
            k.trunk = *t;
        }
        bool ok = true;
        if (has_lanes) {
            std::istringstream ls{lanes};
            for (std::string one; ok && std::getline(ls, one, ';');) {
                std::vector<std::string> v;
                std::istringstream fs{one};
                for (std::string x; std::getline(fs, x, '/');) v.push_back(x);
                TrainingLane ln;
                auto b = v.size() == 9 ? uint256::FromHex(v[0]) : std::nullopt;
                auto h = v.size() == 9 ? uint256::FromHex(v[7]) : std::nullopt;
                auto l = v.size() == 9 ? ParseList(v[8]) : std::nullopt;
                auto num = [&](int i) { return ToIntegral<uint64_t>(v[i]); };
                if (!b || !h || !l || !num(1) || !num(2) || !num(3) || !num(4) || !num(5) || !num(6)) { ok = false; break; }
                ln.base = *b;
                ln.state = TrainingState{int(*num(1)), int(*num(2)), *num(3), int(*num(4)), *num(5), *num(6)};
                ln.fallback_head = *h;
                ln.lineage = *l;
                k.experts.push_back(std::move(ln));
            }
            ok = ok && k.experts.size() == TRAINING_LANES - 1;
        }
        if (ok) g_saved[*e] = std::move(k);
    }
    if (!g_saved.empty()) LogInfo("Proof of training: loaded %d saved round results\n", g_saved.size());
}

void Save(BlockManager& blockman, const uint256& end, const Known& k) EXCLUSIVE_LOCKS_REQUIRED(g_training_mutex)
{
    if (!g_saved.emplace(end, k).second) return;
    const TrainingState& st = k.state;
    std::ofstream f{SavedPath(blockman).std_path(), std::ios::app};
    f << (k.experts.empty() ? "" : "x") << end.GetHex() << ' ' << k.canonical.GetHex() << ' ' << st.phase << ' ' << st.nscored << ' ' << st.best << ' ' << st.since
      << ' ' << st.work << ' ' << st.prev_best << ' ' << k.fallback_head.GetHex() << ' ' << JoinList(k.lineage);
    std::string lanes;
    for (const TrainingLane& ln : k.experts) {
        const TrainingState& s = ln.state;
        lanes += strprintf("%s%s/%d/%d/%d/%d/%d/%d/%s/%s", lanes.empty() ? "" : ";", ln.base.GetHex(), s.phase, s.nscored, s.best, s.since,
                           s.work, s.prev_best, ln.fallback_head.GetHex(), JoinList(ln.lineage));
    }
    if (!lanes.empty()) f << ' ' << lanes << ' ' << k.trunk.GetHex();
    f << '\n';
}

} // namespace

TrainingState TrainingAdvance(const TrainingState& in, std::optional<uint64_t> round_score, size_t naccepted, int e, const Consensus::Params& p, int nstages)
{
    if (in.phase >= nstages || !round_score) return in;
    const uint64_t s = std::min(*round_score, TRAINING_SCORE_CAP);
    TrainingState st = in;
    ++st.nscored;
    st.work = std::min<uint64_t>(st.work + naccepted, TRAINING_SCORE_CAP);
    // s and best are <= 2^40 and gain is small, so neither product overflows.
    if (s * uint64_t(p.training_plateau_gain) > st.best * uint64_t(p.training_plateau_gain + 1)) {
        st.best = s;
        st.since = 0;
    } else {
        ++st.since;
    }
    const bool forever{int64_t{e} * p.training_epoch >= p.training_forever_height};
    if (st.nscored >= p.training_plateau_min && st.since >= p.training_plateau_patience && !forever && !TrainingExpertsOn(e, st.phase, p) &&
        (!TrainingHasFloor(st.phase) || st.work >= uint64_t(p.training_slm_floor)) &&
        (!TrainingBeatsPrevious(st.phase) || st.best > st.prev_best)) {
        st = TrainingState{.phase = in.phase + 1, .prev_best = st.best};
    }
    return st;
}

namespace {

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
    if (d.size() < 6 || !std::equal(head, head + 4, d.begin()) || d[4] < 1 || d[4] > 3) return std::nullopt;
    const std::vector<unsigned char> b(d.begin() + 6, d.end());
    Msg m;
    m.ver = d[4];
    m.kind = d[5];
    if (m.kind == 'C') {
        if (b.size() < 38) return std::nullopt;
        m.epoch = ReadLE32(b, 0);
        m.base = FromDisplay(b.data() + 4);
        const size_t n = b[36] | b[37] << 8;
        const size_t per = m.ver >= 2 ? 64 : 32;
        const size_t off = 38 + per * n;
        if (b.size() < off + 1) return std::nullopt;
        for (size_t i = 0; i < n; ++i) m.fps.push_back(FromDisplay(b.data() + 38 + 32 * i));
        if (m.ver >= 2) {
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
    if (m.kind == 'D' && m.ver == 3 && b.size() == 36) {
        m.epoch = ReadLE32(b, 0);
        Entry e;
        e.target = FromDisplay(b.data() + 4);
        m.entries.push_back(e);
        return m;
    }
    if (m.kind == 'V' && m.ver >= 2 && b.size() >= 5) {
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
uint256 ModelInit(int model, const Consensus::Params& p)
{
    return model == 0 ? GenesisModel(p) : uint256::FromHex(TRAINING_MODELS[model].init_fp).value();
}

uint256 Sha256(const std::vector<unsigned char>& b)
{
    uint256 r;
    CSHA256().Write(b.data(), b.size()).Finalize(r.begin());
    return r;
}

/** Big-endian value of a SHA256 digest of `b`, mod m. */
uint64_t HashMod(const std::vector<unsigned char>& b, uint64_t m)
{
    const uint256 d = Sha256(b);
    return ModBE({d.begin(), d.end()}, m);
}

/** Mirrors ticket_like(): an output that can receive payouts. */
bool TicketLike(const CTxOut& o)
{
    return o.nValue >= TRAINING_MIN_TICKET && o.scriptPubKey.size() <= TRAINING_MAX_TICKET_SCRIPT &&
           (o.scriptPubKey.empty() || o.scriptPubKey[0] != OP_RETURN);
}

/** Mirrors Ledger._final(): round `prev` made final by round `cur`. */
/** v4: a FAIL that doesn't cost the checker its pay even if the commit passed: slice 0 of a commit on the other line
 *  starts from a model the checker may not be able to get (that's why it trained from the other one). Before v4 all
 *  commits share one base, so this never applies. */
bool TrainingExcused(const TrainingRound& r, const std::string& checker, const std::string& target, int slice)
{
    if (slice != 0) return false;
    auto c = r.commits.find(checker), t = r.commits.find(target);
    return c != r.commits.end() && t != r.commits.end() && c->second.base != t->second.base;
}

TrainingFinal Final(const TrainingRound& prev, const TrainingRound& cur, const Consensus::Params& p)
{
    TrainingFinal f;
    f.epoch = prev.epoch;
    std::map<std::string, bool> final_good;
    for (const auto& [t, _] : prev.commits) {
        auto g = cur.good.find(t);
        final_good[t] = g != cur.good.end() ? g->second : prev.passed.count(t) > 0;
    }
    std::set<std::string> dutiful;
    for (const auto& [t, _] : prev.commits) {
        if (!prev.juror_bad.count(t)) dutiful.insert(t);
    }
    const bool protect{int64_t{prev.epoch} * p.training_epoch >= p.training_deposit_protection_height};
    auto deposit_ok = dutiful;
    for (const auto& [t, js] : prev.assign) {
        for (size_t j = 0; j < js.size(); ++j) {
            const std::string& st = prev.jobs.at(t)[j];
            if (st.empty() || st == "forged") deposit_ok.erase(js[j].first);
            if (st.empty() || st == "forged" || (st == "fail" && final_good[t] && !TrainingExcused(prev, js[j].first, t, js[j].second))) dutiful.erase(js[j].first);
        }
    }
    for (const auto& [t, _] : prev.commits) {
        if (final_good[t] && dutiful.count(t)) f.paid.push_back(t);
    }
    if (f.paid.size() > TRAINING_MAX_PAYOUTS) {
        std::map<std::string, uint64_t> sc;
        for (const std::string& t : f.paid) {
            std::optional<uint64_t> lo;
            if (auto it = prev.jobs.find(t); it != prev.jobs.end()) {
                for (size_t j = 0; j < it->second.size(); ++j) {
                    if (it->second[j] == "pass") lo = std::min(lo.value_or(UINT64_MAX), prev.scores.at(t)[j]);
                }
            }
            sc[t] = lo.value_or(0);
        }
        std::stable_sort(f.paid.begin(), f.paid.end(), [&](const std::string& a, const std::string& b) { return sc[a] > sc[b]; });
        f.paid.resize(TRAINING_MAX_PAYOUTS);
        std::sort(f.paid.begin(), f.paid.end());
    }
    for (const std::string& t : f.paid) f.refunds.push_back({prev.commits.at(t).script, prev.commits.at(t).deposit});
    // Preserve the paid prefix and output cap. Extra deposits follow in txid order.
    if (protect) {
        for (const std::string& t : deposit_ok) {
            if (f.refunds.size() >= TRAINING_MAX_PAYOUTS) break;
            if (final_good.at(t) && !dutiful.count(t)) {
                f.refunds.push_back({prev.commits.at(t).script, prev.commits.at(t).deposit});
            }
        }
    }
    for (const auto& [t, d] : cur.disputes) {
        auto g = cur.good.find(t);
        const bool was_passed = prev.passed.count(t) > 0;
        if (g == cur.good.end()) {
            f.outcome[t] = "undecided";
            f.refunds.push_back({d.script, d.bond});
        } else if (g->second != was_passed) {
            f.outcome[t] = "won";
            f.refunds.push_back({d.script, d.bond + (was_passed ? prev.commits.at(t).deposit : 0)});
        } else {
            f.outcome[t] = "lost";
        }
    }
    return f;
}

/** prev: round e-1 in detail (needed by v3 rounds after v3 rounds), or nullptr; see TrainingRound::level. */
TrainingRound Compute(const CBlockIndex* tip, int e, const Known& in, const TrainingRound* prev, BlockManager& blockman, const Consensus::Params& p)
{
    const uint256& base = in.canonical;
    const TrainingState& start = in.state;
    const bool fb_on = TrainingFallbackOn(e, p);
    const int L = p.training_epoch, half = L / 2, nslices = p.training_slices;
    TrainingRound r;
    r.epoch = e;
    r.version = TrainingVersion(e, p);
    const bool prev_v3 = r.version == 3 && e >= 1 && TrainingVersion(e - 1, p) == 3;
    if (prev_v3) r.level = !prev ? 0 : prev->level >= 1 ? 2 : 1;
    r.base = base;
    r.start = start;
    r.state = start;
    r.canonical = base;
    r.fallback_head = in.fallback_head;
    r.lineage = in.lineage;
    r.fallback = !fb_on ? base : !in.fallback_head.IsNull() ? in.fallback_head : !in.lineage.empty() ? in.lineage[0] : base;
    r.complete = tip->nHeight >= (e + 1) * L - 1;
    const bool parked = start.phase >= TrainingStagesFor(e, p); // complete (or waiting): no commits count, nothing is paid
    // Part C: the expert lanes this round trains (forked from the base when experts begin) and which lane a base is
    const bool xon = TrainingExpertsOn(e, start.phase, p);
    if (xon) {
        r.trunk = in.experts.empty() ? base : in.trunk;
        if (in.experts.empty()) {
            for (int k = 1; k < TRAINING_LANES; ++k) {
                TrainingLane ln;
                ln.base = TrainingLaneAlias(k, base);
                ln.state = TrainingState{.phase = start.phase};
                r.lanes.push_back(std::move(ln));
            }
        } else {
            r.lanes = in.experts;
        }
        for (TrainingLane& ln : r.lanes) {
            ln.fallback = !fb_on ? ln.base : !ln.fallback_head.IsNull() ? ln.fallback_head : !ln.lineage.empty() ? ln.lineage[0] : ln.base;
            ln.canonical = ln.base;
            ln.next_state = ln.state;
        }
    }
    std::map<uint256, int> lane_of;
    lane_of.emplace(base, 0);
    lane_of.emplace(r.fallback, 0);
    for (size_t k = 0; k < r.lanes.size(); ++k) {
        lane_of.emplace(r.lanes[k].base, k + 1);
        lane_of.emplace(r.lanes[k].fallback, k + 1);
    }
    const CScript deposit_script = TrainingDepositScript();
    std::map<std::pair<std::string, uint32_t>, std::vector<Msg>> verdicts; // by input 0 outpoint
    std::vector<std::pair<std::string, TrainingDispute>> dispute_list;    // (target, dispute) in chain order
    for (int h = e * L; !parked && h < (e + 1) * L && h <= tip->nHeight; ++h) {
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
            if (msg && msg->kind == 'D' && prev_v3 && in_commit && msg->epoch == uint32_t(e - 1) && tx.vout.size() >= 3 &&
                tx.vout[1].scriptPubKey == deposit_script && tx.vout[1].nValue >= p.training_bond && TicketLike(tx.vout[2])) {
                dispute_list.emplace_back(msg->entries[0].target.GetHex(),
                                          TrainingDispute{tx.GetHash().GetHex(), h, tx.vout[1].nValue, tx.vout[2].scriptPubKey});
                continue;
            }
            if (!msg || msg->epoch != uint32_t(e) || msg->ver != r.version) continue;
            if (msg->kind == 'C' && in_commit) {
                const auto lane = lane_of.find(msg->base);
                if (lane == lane_of.end() || int(msg->fps.size()) != nslices || tx.vout.size() < 2 || !TicketLike(tx.vout[1])) continue;
                CAmount deposit = 0;
                if (r.version == 3) {
                    if (tx.vout.size() < 3 || tx.vout[2].scriptPubKey != deposit_script || tx.vout[2].nValue < TrainingMinDeposit(p, h)) continue;
                    deposit = tx.vout[2].nValue;
                }
                r.commits[tx.GetHash().GetHex()] = TrainingCommit{msg->fps, msg->wits, msg->url, tx.vout[1].scriptPubKey, h, deposit, msg->base, lane->second};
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
    // v3: disputes against round e-1 (first per target, at most TRAINING_MAX_DISPUTES), judged by a jury of this round
    if (prev_v3 && prev) {
        for (auto& [target, d] : dispute_list) {
            if (r.disputes.size() < TRAINING_MAX_DISPUTES && prev->commits.count(target) && !r.disputes.count(target)) {
                r.disputes.emplace(target, std::move(d));
            }
        }
    }
    if (!r.disputes.empty() && n >= 1 && tip->nHeight >= e * L + half - 1) {
        const std::vector<unsigned char> mid_be = Display(tip->GetAncestor(e * L + half - 1)->GetBlockHash());
        const int J = std::min({TRAINING_JURY, n, nslices});
        for (const auto& [target, _] : r.disputes) {
            std::vector<unsigned char> seed = mid_be;
            const std::vector<unsigned char> t = Display(uint256::FromHex(target).value());
            seed.insert(seed.end(), t.begin(), t.end());
            const uint64_t first = HashMod(seed, n);
            seed.insert(seed.end(), {'j', 'u', 'r', 'y'});
            const uint64_t b = HashMod(seed, nslices);
            for (int j = 0; j < J; ++j) r.jury[target].emplace_back(order[(first + j) % n], (b + j) % nslices);
        }
    }
    // Status of every job (checks of this round's commits; jury jobs on round e-1's).
    auto& scores = r.scores;
    std::vector<std::tuple<std::string, const std::vector<std::pair<std::string, int>>*, std::vector<std::string>*, const TrainingCommit*>> all;
    for (const auto& [target, js] : r.assign) all.emplace_back(target, &js, &r.jobs[target], &r.commits.at(target));
    for (const auto& [target, js] : r.jury) all.emplace_back(target, &js, &r.jury_jobs[target], &prev->commits.at(target));
    for (const auto& [target, jsp, stp, commit] : all) {
        const auto& js = *jsp;
        auto& st = *stp;
        st.assign(js.size(), "");
        auto& sc = scores[target];
        sc.assign(js.size(), 0);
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
                    } else if (r.version == 1 || Witness(v.reveal) == commit->wits.at(v.slice)) {
                        st[j] = "pass";
                        sc[j] = v.score;
                    } else {
                        st[j] = "forged";
                    }
                    found = true;
                    break;
                }
            }
        }
    }
    std::set<std::string>& passed = r.passed;
    std::set<std::string> dutiful;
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
                if (st.empty() || st == "forged" || (st == "fail" && passed.count(target) && !TrainingExcused(r, js[j].first, target, js[j].second))) dutiful.erase(js[j].first);
            }
        }
    }
    // v3: jury decisions, and jurors that didn't do their jury duty
    for (const auto& [target, js] : r.jury) {
        const auto& st = r.jury_jobs[target];
        const bool good = 2 * std::count(st.begin(), st.end(), "pass") > int(st.size());
        r.good[target] = good;
        for (size_t j = 0; j < js.size(); ++j) {
            if (st[j].empty() || st[j] == "forged" || (st[j] == "fail" && good)) r.juror_bad.insert(js[j].first);
        }
    }
    for (const std::string& t : r.juror_bad) dutiful.erase(t);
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
    // v4: every accepted commit is paid, but the next model follows one line. Before v4 every commit is on the main
    // line, so this is the old rule. Part C: each lane resolves its own lines; experts never roll back.
    // The average (or before merging, the best) of a line's accepted finals; its score.
    auto combine = [&](const std::vector<std::string>& acc, std::vector<uint256>& parts) -> std::pair<uint256, uint64_t> {
        parts.clear();
        if (TrainingMerges(e, p)) {
            std::vector<uint256> finals;
            uint64_t sum = 0;
            for (const std::string& t : acc) {
                finals.push_back(r.commits.at(t).fps.back());
                sum += r.result.at(t).second;
            }
            if (finals.size() == 1) return {finals[0], sum};
            const uint256 id = TrainingMergeId(finals);
            std::sort(finals.begin(), finals.end(), [](const uint256& a, const uint256& b) { return Display(a) < Display(b); });
            parts = std::move(finals);
            return {id, sum / acc.size()};
        }
        std::optional<std::string> best;
        uint64_t best_score = 0;
        for (const std::string& t : acc) { // highest score, ties to the lowest txid
            if (!best || r.result.at(t).second > best_score) {
                best = t;
                best_score = r.result.at(t).second;
            }
        }
        return {r.commits.at(*best).fps.back(), best_score};
    };
    struct Resolved {
        uint256 canonical;
        std::string line;
        std::vector<uint256> merged, fallback_merged, next_lineage;
        uint256 next_fallback_head;
        std::optional<uint64_t> score;
        size_t nwin{0};
    };
    auto resolve = [&](int k, const uint256& lbase, const uint256& lfallback, const uint256& lhead, const std::vector<uint256>& llineage) {
        Resolved o;
        std::vector<std::string> main_acc, fb_acc;
        for (const std::string& t : r.accepted) {
            const TrainingCommit& c = r.commits.at(t);
            if (c.lane == k) (c.base == lbase ? main_acc : fb_acc).push_back(t);
        }
        const bool fb_wins = fb_on && fb_acc.size() >= 2 && fb_acc.size() > main_acc.size();
        const std::vector<std::string>& win = fb_wins ? fb_acc : main_acc;
        o.nwin = win.size();
        o.next_lineage = llineage;
        if (!win.empty()) {
            const auto [next, score] = combine(win, o.merged);
            o.canonical = next;
            o.score = score;
            o.line = fb_wins ? "fallback" : "main";
            const uint256& parent = fb_wins ? lfallback : lbase;
            if (o.next_lineage.empty() || o.next_lineage.front() != parent) o.next_lineage.insert(o.next_lineage.begin(), parent);
            if (!fb_wins && !fb_acc.empty()) o.next_fallback_head = combine(fb_acc, o.fallback_merged).first; // the fallback line goes on
        } else if (fb_on && !xon && !parked && r.commits.empty() && lfallback != lbase) {
            // Nobody could train from the base: roll back to the fallback, one level per empty round.
            o.canonical = lfallback;
            o.line = "rollback";
            if (lfallback != lhead && !o.next_lineage.empty()) o.next_lineage.erase(o.next_lineage.begin());
        } else {
            o.canonical = lbase;
            o.line = "none";
            o.next_fallback_head = lhead;
        }
        if (o.next_lineage.size() > TRAINING_LINEAGE) o.next_lineage.resize(TRAINING_LINEAGE);
        return o;
    };
    Resolved r0 = resolve(0, base, r.fallback, r.fallback_head, r.lineage);
    r.canonical = r0.canonical;
    r.line = r0.line;
    r.merged = std::move(r0.merged);
    r.fallback_merged = std::move(r0.fallback_merged);
    r.next_fallback_head = r0.next_fallback_head;
    r.next_lineage = std::move(r0.next_lineage);
    r.state = TrainingAdvance(start, r0.score, TrainingMerges(e, p) ? r0.nwin : 1, e, p, TrainingStagesFor(e, p));
    if (r.state.phase != start.phase && TrainingModelOf(r.state.phase) != TrainingModelOf(start.phase)) {
        r.canonical = ModelInit(TrainingModelOf(r.state.phase), p); // the next phase trains another model: fresh weights
        r.merged.clear();
        r.next_lineage.clear(); // a rollback never goes past a model's fresh weights
        r.next_fallback_head.SetNull();
        r.fallback_merged.clear();
    }
    for (size_t k = 0; k < r.lanes.size(); ++k) {
        TrainingLane& ln = r.lanes[k];
        Resolved o = resolve(k + 1, ln.base, ln.fallback, ln.fallback_head, ln.lineage);
        ln.canonical = o.canonical;
        ln.line = o.line;
        ln.merged = std::move(o.merged);
        ln.fallback_merged = std::move(o.fallback_merged);
        ln.next_fallback_head = o.next_fallback_head;
        ln.next_lineage = std::move(o.next_lineage);
        ln.next_state = TrainingAdvance(ln.state, o.score, TrainingMerges(e, p) ? o.nwin : 1, e, p, TrainingStagesFor(e, p));
    }
    if (prev_v3 && prev && prev->level >= 1) r.final_prev = Final(*prev, r, p);
    return r;
}

} // namespace

std::string TrainingPhaseName(int phase)
{
    static constexpr const char* NAMES[TRAINING_STAGES]{"byte-v1 pretrain", "byte-v1 finetune", "byte-v2 pretrain",
        "byte-v2 finetune", "byte-v3 pretrain", "byte-v4 pretrain", "byte-v5 pretrain", "tok-t1 pretrain",
        "tok-t2 pretrain", "tok-t3 pretrain", "Shbeeb SLM", "Shbeeb AI 2", "Shbeeb AI 3"};
    // mirrors protocol.SUBJECTS / phase_name
    static constexpr const char* SUBJECTS[]{"AI", "Crypto", "Retail", "Code", "Science", "Math", "Finance", "History"};
    if (phase >= 0 && phase < TRAINING_STAGES) return NAMES[phase];
    const int k{phase - TRAINING_STAGES}, n{int(std::size(SUBJECTS))};
    return strprintf("Shbeeb AI %s", SUBJECTS[k % n]) + (k / n > 0 ? strprintf(" %d", k / n + 1) : "");
}

int TrainingModelOf(int phase) { return TRAINING_STAGE_MODEL[std::clamp(phase, 0, TRAINING_STAGES - 1)]; }

CAmount TrainingMinDeposit(const Consensus::Params& p, int height)
{
    const int halvings = height / p.nSubsidyHalvingInterval;
    return halvings >= 64 ? 0 : p.training_deposit >> halvings;
}

int TrainingStagesFor(int epoch, const Consensus::Params& p)
{
    const int64_t h{int64_t{epoch} * p.training_epoch};
    return h >= p.training_slm_height ? TRAINING_UNLIMITED : h >= p.training_tokt3_height ? 10 : h >= p.training_tokt2_height ? 9 :
           h >= p.training_transformer_height ? 8 :
           h >= p.training_ladder_height      ? 7 : h >= p.training_model2_height ? 4 : 2;
}

bool TrainingMerges(int epoch, const Consensus::Params& p)
{
    return int64_t{epoch} * p.training_epoch >= p.training_merge_height;
}

uint256 TrainingMergeId(std::vector<uint256> fps)
{
    // Mirrors protocol.merge_id: SHA256(b"SHBM" + display bytes of each fingerprint, in hex order).
    std::vector<std::vector<unsigned char>> raw;
    for (const uint256& f : fps) raw.push_back(Display(f));
    std::sort(raw.begin(), raw.end());
    CSHA256 h;
    h.Write(reinterpret_cast<const unsigned char*>("SHBM"), 4);
    for (const auto& b : raw) h.Write(b.data(), b.size());
    unsigned char digest[CSHA256::OUTPUT_SIZE];
    h.Finalize(digest);
    return FromDisplay(digest);
}

bool TrainingExpertsOn(int epoch, int phase, const Consensus::Params& p)
{
    return int64_t{epoch} * p.training_epoch >= p.training_experts_height && phase >= p.training_experts_phase;
}

uint256 TrainingLaneAlias(int k, const uint256& fp)
{
    // Mirrors protocol.lane_alias.
    const unsigned char tag[5]{'S', 'H', 'B', 'X', static_cast<unsigned char>(k)};
    const std::vector<unsigned char> b = Display(fp);
    unsigned char digest[CSHA256::OUTPUT_SIZE];
    CSHA256().Write(tag, 5).Write(b.data(), b.size()).Finalize(digest);
    return FromDisplay(digest);
}

std::string TrainingLaneName(int k)
{
    static constexpr const char* SUBJECTS[]{"AI", "Crypto", "Retail", "Code", "Science", "Math", "Finance", "History"};
    return k == 0 ? "Shbeeb AI" : strprintf("Shbeeb AI %s", SUBJECTS[(k - 1) % 8]);
}

bool TrainingFallbackOn(int epoch, const Consensus::Params& p)
{
    return int64_t{epoch} * p.training_epoch >= p.training_fallback_height;
}

int TrainingVersion(int epoch, const Consensus::Params& p)
{
    const int64_t h = int64_t{epoch} * p.training_epoch;
    return h >= p.training_v3_height ? 3 : h >= p.training_v2_height ? 2 : 1;
}

TrainingRound GetTrainingRound(const CBlockIndex* tip, int epoch, BlockManager& blockman, const Consensus::Params& p)
{
    if (p.training_epoch <= 0 || epoch < 0 || !tip || epoch > tip->nHeight / p.training_epoch) return {};
    const int L = p.training_epoch;
    LOCK(g_training_mutex);
    LoadSaved(blockman);
    auto end_of = [&](int e) { return tip->GetAncestor((e + 1) * L - 1); };
    auto done = [&](int e) { return tip->nHeight >= (e + 1) * L - 1; };
    // A finished round in full detail, if cached.
    auto cached = [&](int e) EXCLUSIVE_LOCKS_REQUIRED(g_training_mutex) -> const TrainingRound* {
        if (e < 0 || !done(e)) return nullptr;
        auto it = g_rounds.find(end_of(e)->GetBlockHash());
        return it == g_rounds.end() ? nullptr : &it->second;
    };
    // The result (next model, schedule state) of finished round e, if known on this chain (in memory, else saved
    // on disk); round -1's is the genesis model.
    auto known = [&](int e) EXCLUSIVE_LOCKS_REQUIRED(g_training_mutex) -> std::optional<Known> {
        if (e < 0) return Known{GenesisModel(p), TrainingState{}, uint256{}, {}, {}, {}};
        if (const TrainingRound* r = cached(e)) return NextOf(*r);
        if (auto it = g_saved.find(end_of(e)->GetBlockHash()); it != g_saved.end()) return it->second;
        return std::nullopt;
    };
    if (const TrainingRound* r = cached(epoch)) return *r;
    auto finish = [&](int e, TrainingRound r) EXCLUSIVE_LOCKS_REQUIRED(g_training_mutex) -> const TrainingRound& {
        const uint256 end = end_of(e)->GetBlockHash();
        Save(blockman, end, NextOf(r));
        return g_rounds.emplace(end, std::move(r)).first->second;
    };
    // Newest round before `epoch` whose result we know; roll forward from there. A v3 round needs the round before
    // it in detail (and that one the round before it), so up to two known rounds are recomputed as context when
    // only their saved results are at hand.
    int u = epoch - 1;
    while (u >= 0 && !known(u)) --u;
    ++u; // first round whose result is unknown
    auto run = [&](int s) EXCLUSIVE_LOCKS_REQUIRED(g_training_mutex) -> std::optional<TrainingRound> {
        const TrainingRound* prev = cached(s - 1);
        std::optional<TrainingRound> local;
        for (int j = s; j <= epoch; ++j) {
            if (j < epoch) {
                if (const TrainingRound* c = cached(j)) {
                    prev = c;
                    continue;
                }
            }
            Known in;
            if (auto k = known(j - 1)) {
                in = std::move(*k);
            } else {
                in = NextOf(*prev);
            }
            TrainingRound r = Compute(tip, j, in, prev, blockman, p);
            if (r.level < 2 && j >= u) return std::nullopt; // not enough context: caller starts from genesis
            if (j == epoch) {
                if (done(j) && r.level == 2) return finish(j, std::move(r));
                return r;
            }
            if (done(j) && r.level == 2) {
                prev = &finish(j, std::move(r));
            } else {
                local = std::move(r);
                prev = &*local;
            }
        }
        return std::nullopt; // unreachable
    };
    int s = u;
    for (int back = 0; back < 2 && s > 0 && !cached(s - 1) && known(s - 2); ++back) --s;
    if (auto r = run(s)) return *r;
    LogInfo("Proof of training: recomputing rounds from genesis for round %d\n", epoch);
    return run(0).value();
}

std::array<int, 2> TrainingAuditSlices(const std::string& end_hash, const std::string& txid, int nslices)
{
    // Mirrors protocol.audit_slices: SHA256 of the ASCII "<end_hash><txid>audit", two distinct slices.
    const std::string msg{end_hash + txid + "audit"};
    unsigned char h[CSHA256::OUTPUT_SIZE];
    CSHA256().Write(reinterpret_cast<const unsigned char*>(msg.data()), msg.size()).Finalize(h);
    if (nslices < 2) return {0, 0};
    const int a = int(::ReadLE64(h) % uint64_t(nslices));
    int b = int(::ReadLE64(h + 8) % uint64_t(nslices - 1));
    if (b >= a) ++b;
    return {a, b};
}

std::optional<std::pair<uint256, uint32_t>> TrainingDeltaManifest(const std::string& url, size_t nfps)
{
    std::istringstream words{url};
    for (std::string w; words >> w;) {
        if (!w.starts_with("delta:") || w.size() < 6 + 64 + 2 || w[6 + 64] != ':') continue;
        const auto h = uint256::FromHex(w.substr(6, 64));
        const auto n = ToIntegral<uint32_t>(w.substr(6 + 64 + 1));
        if (!h || !n || *n == 0 || *n % 36 || *n / 36 != nfps) return std::nullopt;
        return std::pair{*h, *n};
    }
    return std::nullopt;
}

std::map<uint256, uint32_t> TrainingWantedFiles(const CBlockIndex* tip, BlockManager& blockman, const Consensus::Params& p)
{
    // Download only what checking uses: the round's starting and resulting models, each commit's final checkpoint
    // (checkers score it), the checkpoint each assigned check, jury job and audit replays from. Every other slice
    // checkpoint is kept and served if we have it (a trainer's own node has them all) but not fetched, which
    // keeps traffic about half of "everything" with big models.
    std::map<uint256, uint32_t> out;
    for (const TrainingText& t : TRAINING_TEXT) {
        if (t.after_tokt3 && (!tip || int64_t{tip->nHeight} + TRAINING_TEXT_LEAD < p.training_slm_height)) continue;
        out[uint256::FromHex(t.sha256).value()] = t.size;
    }
    if (p.training_epoch <= 0 || !tip) return out;
    const int e = tip->nHeight / p.training_epoch;
    const int nslices = p.training_slices;
    // Merge ids name no file: fetching one means fetching the checkpoints it averages.
    std::map<uint256, std::vector<uint256>> merges;
    for (int k = std::max(0, e - 20); k <= e; ++k) { // wide enough for (v4) fallback lines and rollbacks
        const TrainingRound r = GetTrainingRound(tip, k, blockman, p);
        if (!r.merged.empty()) merges[r.canonical] = r.merged;
        if (!r.fallback_merged.empty()) merges[r.next_fallback_head] = r.fallback_merged;
        for (const TrainingLane& ln : r.lanes) { // part C
            if (!ln.merged.empty()) merges[ln.canonical] = ln.merged;
            if (!ln.fallback_merged.empty()) merges[ln.next_fallback_head] = ln.fallback_merged;
        }
    }
    // Part C: an expert's first model (lane alias) is the general model's weights (the trunk) under another name
    std::map<uint256, uint256> aliases;
    if (const TrainingRound r = GetTrainingRound(tip, e, blockman, p); !r.trunk.IsNull()) {
        for (int k = 1; k < TRAINING_LANES; ++k) aliases[TrainingLaneAlias(k, r.trunk)] = r.trunk;
    }
    // Delta transport (DELTA-AND-EXPERTS.md part A; node policy, not consensus): a commit whose url has
    // "delta:<manifest>:<size>" names a small manifest listing, for each of its checkpoints, the piece index of a
    // file that rebuilds it from the commit's base. We fetch the manifest and, for each checkpoint we need, its delta
    // first; the full checkpoint only once it has been missing for BLOB_LATER_DELAY (our trainer rebuilds it from
    // the delta and imports it; a node without a trainer gets it from one that did).
    std::map<uint256, std::pair<uint256, uint32_t>> deltas; // checkpoint -> its delta's piece index (hash, size)
    std::set<uint256> waiting;                               // checkpoints of commits whose manifest we lack yet
    for (int k = std::max(0, e - 2); k <= e; ++k) {
        const TrainingRound r = GetTrainingRound(tip, k, blockman, p);
        for (const auto& [_, c] : r.commits) {
            const auto m = TrainingDeltaManifest(c.url, c.fps.size());
            if (!m) continue;
            out[m->first] = m->second;
            if (!Blobs().Have(m->first)) {
                waiting.insert(c.fps.begin(), c.fps.end());
                continue;
            }
            std::ifstream f{Blobs().PathOf(m->first).std_path(), std::ios::binary};
            std::vector<unsigned char> b{std::istreambuf_iterator<char>(f), std::istreambuf_iterator<char>()};
            if (b.size() != m->second) continue;
            for (size_t i = 0; i * 36 < b.size(); ++i) {
                uint256 h;
                std::reverse_copy(b.begin() + i * 36, b.begin() + i * 36 + 32, h.begin()); // same order as BlobHash
                const uint32_t size = ReadLE32(b, i * 36 + 32);
                if (!h.IsNull() && size > 0 && size <= BLOB_MAX_PIECES * 36) deltas[c.fps[i]] = {h, size};
            }
        }
    }
    auto want = [&](const uint256& fp, uint32_t size) {
        if (auto d = deltas.find(fp); d != deltas.end() && !(size & BLOB_KEEP_ONLY)) {
            out[d->second.first] = d->second.second | BLOB_PIECED;
            out[fp] = size | BLOB_LATER;
        } else {
            out[fp] = size | (waiting.count(fp) && !(size & BLOB_KEEP_ONLY) ? BLOB_LATER : 0);
        }
    };
    auto fetch = [&](const uint256& name, uint32_t size) {
        const auto al = aliases.find(name);
        const uint256& fp = al == aliases.end() ? name : al->second;
        if (auto it = merges.find(fp); it != merges.end()) {
            for (const uint256& part : it->second) want(part, size);
        } else {
            want(fp, size);
        }
    };
    auto keep = [&](const uint256& fp, uint32_t size) { if (!out.count(fp)) out[fp] = size | BLOB_KEEP_ONLY; };
    auto start_of = [](const TrainingRound& r, const TrainingCommit& c, int s) { return s == 0 ? (c.base.IsNull() ? r.base : c.base) : c.fps[s - 1]; };
    auto file_size = [](int phase) { // pieced models: the index, flagged so the blob store also fetches its pieces
        const TrainingModel& m = TRAINING_MODELS[TrainingModelOf(phase)];
        return m.checkpoint_size | (m.pieced ? BLOB_PIECED : 0);
    };
    for (int k = std::max(0, e - 1); k <= e; ++k) {
        const TrainingRound r = GetTrainingRound(tip, k, blockman, p);
        const uint32_t size = file_size(r.start.phase);
        fetch(r.base, size);
        if (r.fallback != r.base) fetch(r.fallback, size); // v4: what fallback commits train from
        if (r.complete) fetch(r.canonical, file_size(r.state.phase));
        for (const TrainingLane& ln : r.lanes) { // part C: every lane's models (checkers replay any lane)
            fetch(ln.base, size);
            if (ln.fallback != ln.base) fetch(ln.fallback, size);
            if (r.complete) fetch(ln.canonical, size);
        }
        for (const auto& [_, c] : r.commits) {
            if (!c.fps.empty()) fetch(c.fps.back(), size);
        }
        for (const auto& [target, js] : r.assign) {
            const TrainingCommit& c = r.commits.at(target);
            for (const auto& [_, s] : js) {
                if (s >= 0 && s < int(c.fps.size())) fetch(start_of(r, c, s), size);
            }
        }
        if (!r.jury.empty() && k >= 1) { // jurors replay slices of the previous round's commits
            const TrainingRound prev = GetTrainingRound(tip, k - 1, blockman, p);
            const uint32_t psize = file_size(prev.start.phase);
            for (const auto& [target, js] : r.jury) {
                auto it = prev.commits.find(target);
                if (it == prev.commits.end()) continue;
                for (const auto& [_, s] : js) {
                    if (s >= 0 && s < int(it->second.fps.size())) fetch(start_of(prev, it->second, s), psize);
                }
            }
        }
        const int end_height = (k + 1) * p.training_epoch - 1;
        if (r.complete && end_height <= tip->nHeight) { // honest trainers audit accepted commits on these slices
            const std::string end_hash = tip->GetAncestor(end_height)->GetBlockHash().GetHex();
            for (const std::string& t : r.accepted) {
                const TrainingCommit& c = r.commits.at(t);
                for (int s : TrainingAuditSlices(end_hash, t, nslices)) {
                    if (s < int(c.fps.size())) fetch(start_of(r, c, s), size);
                }
            }
        }
        for (const auto& [_, c] : r.commits) {
            for (const uint256& fp : c.fps) keep(fp, size);
        }
    }
    return out;
}

namespace {
/** One-off restitution (v0.2.8, mirrors protocol.Ledger.restitution): at training_restitution_height, if that is a
 *  round's first block and round training_restitution_round (v3) is final, the deposit of each of its commits that the
 *  final result neither paid nor refunded, in txid order. Paid after the block's other training payouts. */
std::vector<TrainingPayout> RestitutionPayouts(const CBlockIndex* prev, BlockManager& blockman, const Consensus::Params& p, int height)
{
    const int k = p.training_restitution_round;
    if (height != p.training_restitution_height || k < 0 || height % p.training_epoch != 0) return {};
    if (k + 2 > height / p.training_epoch || TrainingVersion(k, p) != 3) return {};
    const TrainingRound r = GetTrainingRound(prev, k, blockman, p);
    const TrainingRound r1 = GetTrainingRound(prev, k + 1, blockman, p);
    std::set<std::string> paid;
    std::set<CScript> refunded;
    if (r1.final_prev) {
        paid.insert(r1.final_prev->paid.begin(), r1.final_prev->paid.end());
        for (const TrainingPayout& x : r1.final_prev->refunds) refunded.insert(x.script);
    }
    std::vector<TrainingPayout> out;
    for (const auto& [txid, c] : r.commits) {
        if (c.deposit > 0 && !paid.count(txid) && !refunded.count(c.script)) out.push_back({c.script, c.deposit});
    }
    return out;
}
} // namespace

std::vector<TrainingPayout> GetTrainingPayouts(const CBlockIndex* prev, BlockManager& blockman, const Consensus::Params& p)
{
    if (p.training_epoch <= 0 || !prev) return {};
    const int height = prev->nHeight + 1;
    const int e = height / p.training_epoch;
    std::vector<TrainingPayout> out;
    if (e >= 1 && TrainingVersion(e - 1, p) <= 2) { // v1/v2: round e-1 paid in round e
        const TrainingRound r = GetTrainingRound(prev, e - 1, blockman, p);
        if (!r.accepted.empty()) {
            const CAmount each = GetBlockSubsidy(height, p) * TRAINING_SHARE_PCT / 100 / CAmount(r.accepted.size());
            for (const std::string& t : r.accepted) out.push_back({r.commits.at(t).script, each});
        }
    }
    if (e >= 2 && TrainingVersion(e - 2, p) == 3) { // v3: round e-2, made final by round e-1, paid in round e
        const TrainingRound r1 = GetTrainingRound(prev, e - 1, blockman, p);
        if (!r1.final_prev) throw std::runtime_error("training ledger: missing final result");
        const TrainingFinal& fin = *r1.final_prev;
        if (!fin.paid.empty()) {
            const TrainingRound r2 = GetTrainingRound(prev, e - 2, blockman, p);
            const CAmount each = GetBlockSubsidy(height, p) * TRAINING_SHARE_PCT / 100 / CAmount(fin.paid.size());
            for (const std::string& t : fin.paid) out.push_back({r2.commits.at(t).script, each});
        }
        if (height == e * p.training_epoch) {
            for (const TrainingPayout& r : fin.refunds) {
                if (r.amount > 0) out.push_back(r);
            }
        }
    }
    for (const TrainingPayout& x : RestitutionPayouts(prev, blockman, p, height)) out.push_back(x);
    return out;
}

CAmount GetTrainingRefunds(const CBlockIndex* prev, BlockManager& blockman, const Consensus::Params& p)
{
    if (p.training_epoch <= 0 || !prev) return 0;
    const int height = prev->nHeight + 1;
    const int e = height / p.training_epoch;
    CAmount total = 0;
    for (const TrainingPayout& x : RestitutionPayouts(prev, blockman, p, height)) total += x.amount;
    if (e < 2 || TrainingVersion(e - 2, p) != 3 || height != e * p.training_epoch) return total;
    const TrainingRound r1 = GetTrainingRound(prev, e - 1, blockman, p);
    if (r1.final_prev) {
        for (const TrainingPayout& r : r1.final_prev->refunds) total += r.amount;
    }
    return total;
}

} // namespace node
