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
#include <util/fs_helpers.h>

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
bool g_saved_rewrite GUARDED_BY(g_training_mutex){false}; // the file on disk is damaged or from other rules

fs::path SavedPath(const fs::path& blocks_dir) { return blocks_dir / "training_rounds.txt"; }

/** First line of the saved results. The number goes up whenever a build would compute any past round differently, or
 *  writes the lines differently: a file from another version is thrown away and the rounds are recomputed from blocks. */
std::string g_saved_header GUARDED_BY(g_training_mutex);

std::string SavedHeader(const Consensus::Params& p)
{
    // The rules' heights are part of it: results computed without knowing a rule are wrong from its height on.
    CSHA256 h;
    for (const auto& [name, height] : TrainingRuleHeights(p)) {
        const std::string s{strprintf("%s=%d,", name, height)};
        h.Write(reinterpret_cast<const unsigned char*>(s.data()), s.size());
    }
    unsigned char d[CSHA256::OUTPUT_SIZE];
    h.Finalize(d);
    return "shbeeb-training-rounds 2 " + HexStr(std::span{d, 8});
}

/** Checksum ending each saved line (the first 8 bytes of SHA256(header, newline, line)): a damaged or half-written line
 *  would otherwise give this node another model than everybody else's, and so another set of valid commits. */
std::string SavedSum(const std::string& line) EXCLUSIVE_LOCKS_REQUIRED(g_training_mutex)
{
    unsigned char d[CSHA256::OUTPUT_SIZE];
    const std::string s{g_saved_header + "\n" + line};
    CSHA256().Write(reinterpret_cast<const unsigned char*>(s.data()), s.size()).Finalize(d);
    return HexStr(std::span{d, 8});
}

std::string SavedLine(const uint256& end, const Known& k) EXCLUSIVE_LOCKS_REQUIRED(g_training_mutex)
{
    const TrainingState& st = k.state;
    std::string s{strprintf("%s%s %s %d %d %d %d %d %d %s %s", k.experts.empty() ? "" : "x", end.GetHex(), k.canonical.GetHex(), st.phase, st.nscored,
                            st.best, st.since, st.work, st.prev_best, k.fallback_head.GetHex(), JoinList(k.lineage))};
    std::string lanes;
    for (const TrainingLane& ln : k.experts) {
        const TrainingState& x = ln.state;
        lanes += strprintf("%s%s/%d/%d/%d/%d/%d/%d/%s/%s", lanes.empty() ? "" : ";", ln.base.GetHex(), x.phase, x.nscored, x.best, x.since,
                           x.work, x.prev_best, ln.fallback_head.GetHex(), JoinList(ln.lineage));
    }
    if (!lanes.empty()) s += " " + lanes + " " + k.trunk.GetHex();
    return s + " " + SavedSum(s);
}

void LoadSaved(BlockManager& blockman, const Consensus::Params& params) EXCLUSIVE_LOCKS_REQUIRED(g_training_mutex)
{
    if (g_saved_loaded) return;
    g_saved_header = SavedHeader(params);
    g_saved_loaded = true;
    const fs::path path{SavedPath(blockman.GetBlocksDir())};
    std::ifstream f{path.std_path()};
    if (!f) return;
    std::string line;
    bool damaged = !std::getline(f, line) || line != g_saved_header;
    while (!damaged && std::getline(f, line)) {
        const size_t cut = line.rfind(' ');
        if (cut == std::string::npos || f.eof() || line.substr(cut + 1) != SavedSum(line.substr(0, cut))) { // eof: no newline, cut short
            damaged = true;
            break;
        }
        line.resize(cut);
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
    if (!damaged) return;
    // Keep what came before the damage; the rest is recomputed from blocks. The file is only replaced once there is a new
    // result to save: a node that can't recompute (pruned blocks) must leave it as it was.
    LogInfo("Proof of training: %s is damaged or from another version, rebuilding it\n", fs::PathToString(path));
    g_saved_rewrite = true;
}

void Save(BlockManager& blockman, const uint256& end, const Known& k) EXCLUSIVE_LOCKS_REQUIRED(g_training_mutex)
{
    if (!g_saved.emplace(end, k).second) return;
    const fs::path path{SavedPath(blockman.GetBlocksDir())};
    if (g_saved_rewrite) {
        // Written beside the old one first: a crash halfway must not cost a pruned node results it can't work out again.
        const fs::path fresh_path{path + ".new"};
        std::string all{g_saved_header + "\n"};
        for (const auto& [saved_end, saved] : g_saved) all += SavedLine(saved_end, saved) + "\n";
        FILE* out{fsbridge::fopen(fresh_path, "wb")};
        bool ok{out && std::fwrite(all.data(), 1, all.size(), out) == all.size() && FileCommit(out)};
        if (out && std::fclose(out) != 0) ok = false;
        if (ok && RenameOver(fresh_path, path)) g_saved_rewrite = false;
        else LogWarning("Proof of training: can't write %s, trying again with the next round\n", fs::PathToString(path));
        return;
    }
    const bool fresh{!fs::exists(path)};
    std::ofstream f{path.std_path(), std::ios::app};
    if (fresh) f << g_saved_header << '\n';
    f << SavedLine(end, k) << '\n';
}

} // namespace

void ResetSavedTraining(const fs::path& blocks_dir)
{
    LOCK(g_training_mutex);
    g_saved.clear();
    g_rounds.clear();
    g_saved_loaded = false;
    g_saved_rewrite = false;
    fs::remove(SavedPath(blocks_dir));
}

bool CanComputeTraining(const CBlockIndex* tip, BlockManager& blockman, const Consensus::Params& p)
{
    AssertLockHeld(::cs_main);
    LOCK(g_training_mutex);
    if (!tip || !blockman.m_have_pruned) return true;
    LoadSaved(blockman, p);
    // Rounds build on each other. With old blocks gone, saved results must be there to start from. The next block's payouts
    // need the two rounds before it in detail, and those the two before them (GetTrainingRound).
    const int first{blockman.GetFirstBlock(*tip, BLOCK_HAVE_DATA).nHeight};
    if (first <= 1) return true;
    const int L{p.training_epoch};
    auto saved = [&](int end) EXCLUSIVE_LOCKS_REQUIRED(g_training_mutex) { return end < 0 || g_saved.count(tip->GetAncestor(end)->GetBlockHash()) > 0; };
    for (int end = ((tip->nHeight + 1) / L - 2) * L - 1; end - 2 * L + 1 >= first; end -= L) {
        if (saved(end) && saved(end - L) && saved(end - 2 * L)) return true;
    }
    return false;
}

std::vector<std::pair<std::string, int>> TrainingRuleHeights(const Consensus::Params& p)
{
    return {{"v2", p.training_v2_height}, {"v3", p.training_v3_height}, {"model2", p.training_model2_height},
            {"ladder", p.training_ladder_height}, {"merge", p.training_merge_height}, {"transformer", p.training_transformer_height},
            {"tokt2", p.training_tokt2_height}, {"tokt3", p.training_tokt3_height}, {"slm", p.training_slm_height},
            {"protection", p.training_deposit_protection_height}, {"fallback", p.training_fallback_height},
            {"experts", p.training_experts_height}, {"compress", p.training_compress_height},
            {"restitution", p.training_restitution_height}, {"scripts", p.training_scripts_height},
            {"fair", p.training_fair_height}, {"forever", p.training_forever_height}};
}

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
    if (m.kind == 'D' && m.ver == 3 && (b.size() == 36 || b.size() == 38)) {
        m.epoch = ReadLE32(b, 0);
        Entry e;
        e.target = FromDisplay(b.data() + 4);
        e.slice = b.size() == 38 ? b[36] | b[37] << 8 : -1; // fair checks: the slice the dispute calls false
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

/** ticket_like(), and from training_scripts_height on (by the round the entry is in) a standard address. */
bool TicketOk(const CTxOut& o, int epoch, const Consensus::Params& p)
{
    return TicketLike(o) && (int64_t{epoch} * p.training_epoch < p.training_scripts_height || TrainingPayScript(o.scriptPubKey));
}

using Digest = std::vector<unsigned char>;

/** Fair checks: SHA256(mid || tag || one byte || display bytes of txid [|| slice as one byte]), for draws and orders. `mid`
 *  is only known once the commits are in, so no trainer can steer them (the miner of that block could, see FAIR-CHECKS.md). Mirrors protocol.draw. */
Digest Draw(const Digest& mid, const std::string& tag, int k, const std::string& txid, int slice = -1)
{
    Digest b = mid;
    b.insert(b.end(), tag.begin(), tag.end());
    b.push_back(static_cast<unsigned char>(k));
    const Digest t = Display(uint256::FromHex(txid).value());
    b.insert(b.end(), t.begin(), t.end());
    if (slice >= 0) b.push_back(static_cast<unsigned char>(slice));
    Digest out(CSHA256::OUTPUT_SIZE);
    CSHA256().Write(b.data(), b.size()).Finalize(out.data());
    return out;
}

/** `ids` shuffled by Draw(mid, tag, k, id). */
std::vector<std::string> Shuffled(const std::vector<std::string>& ids, const Digest& mid, const std::string& tag, int k)
{
    std::vector<std::pair<Digest, std::string>> v;
    v.reserve(ids.size());
    for (const std::string& t : ids) v.emplace_back(Draw(mid, tag, k, t), t);
    std::sort(v.begin(), v.end());
    std::vector<std::string> out;
    out.reserve(v.size());
    for (auto& [_, t] : v) out.push_back(std::move(t));
    return out;
}

/** Fair checks: who checks what. Each seat has its own shuffle, read as a ring: a commit is checked by the next one in
 *  it, so every trainer gets about one job per seat. Seat 0 replays the final slice. With two trainers the only checker also
 *  replays a random earlier one: nobody may know beforehand all that will be looked at. Mirrors protocol.assignment_fair. */
std::map<std::string, std::vector<std::pair<std::string, int>>> AssignFair(const std::vector<std::string>& order, const Digest& mid, int nslices)
{
    std::map<std::string, std::vector<std::pair<std::string, int>>> out;
    const size_t n = order.size();
    if (n < 2) return out;
    const int k = std::min<int>(TRAINING_MAX_CHECKERS, n - 1);
    for (int j = 0; j < k; ++j) {
        const std::vector<std::string> ring = Shuffled(order, mid, "seat", j);
        for (size_t i = 0; i < n; ++i) {
            auto& js = out[ring[i]];
            size_t c = 1;
            while (std::any_of(js.begin(), js.end(), [&](const auto& x) { return x.first == ring[(i + c) % n]; })) ++c;
            const int s = j == 0 ? nslices - 1 : (ModBE(Draw(mid, "slice", 0, ring[i]), nslices - 1) + j - 1) % (nslices - 1);
            js.emplace_back(ring[(i + c) % n], s);
            if (n == 2) js.emplace_back(ring[(i + c) % n], ModBE(Draw(mid, "slice", 0, ring[i]), nslices - 1));
        }
    }
    return out;
}

/** The middle of the scores of a commit's passed checks (of two, the lower one); nullopt when it has none. */
std::optional<uint64_t> MiddleScore(const std::vector<std::string>& st, const std::vector<uint64_t>& scores)
{
    std::vector<uint64_t> xs;
    for (size_t j = 0; j < st.size(); ++j) {
        if (st[j] == "pass" && scores.at(j) > 0) xs.push_back(scores.at(j)); // 0: the checker had no score to give
    }
    if (xs.empty()) return std::nullopt;
    std::sort(xs.begin(), xs.end());
    return xs[(xs.size() - 1) / 2];
}

/** Fair checks: which slices of round `prev` round `cur`'s trainers repeat, and who repeats them (mirrors
 *  protocol.parts_fair). Slices a checker failed, and final slices nobody answered for, come first; then the slices
 *  disputes name. Trainers are taken in turn from one shuffle, so the extra work is spread evenly. */
std::map<std::pair<std::string, int>, TrainingPart> PartsFair(const TrainingRound& prev, const std::vector<TrainingClaim>& claims,
                                                              const std::vector<std::string>& order, const Digest& mid, int nslices)
{
    using Key = std::pair<std::string, int>;
    std::map<Key, TrainingPart> parts;
    std::vector<std::pair<Digest, Key>> open;
    for (const auto& [t, js] : prev.assign) {
        const auto& st = prev.jobs.at(t);
        int answered = 0;
        for (const std::string& s : st) answered += s == "pass" || s == "fail";
        for (size_t j = 0; j < js.size(); ++j) {
            const int s = js[j].second;
            const bool fail = st[j] == "fail";
            // an unanswered final slice is only worth repeating if the commit can still get enough passes
            // (with a single checker, who has two slices: each one not answered, since both have to pass).
            const bool alone = js.size() == 2 && js[0].first == js[1].first;
            const bool missing = st[j] != "pass" && !fail && (alone || (s == nslices - 1 && 2 * (answered + 1) > int(js.size())));
            if (!fail && !missing) continue;
            open.emplace_back(Draw(mid, "part", 0, t, s), Key{t, s});
            parts[{t, s}] = TrainingPart{.automatic = true, .first_fail = fail};
        }
    }
    std::sort(open.begin(), open.end());
    const size_t cap = std::max(TRAINING_MAX_DISPUTES, order.size());
    for (size_t i = cap; i < open.size(); ++i) parts.erase(open[i].second);
    if (open.size() > cap) open.resize(cap);
    size_t disputed = 0;
    for (const TrainingClaim& c : claims) {
        const Key key{c.target, c.slice};
        if (parts.count(key) || disputed >= TRAINING_MAX_DISPUTES) continue;
        ++disputed;
        parts[key] = TrainingPart{};
        open.emplace_back(Draw(mid, "part", 0, c.target, c.slice), key);
    }
    if (order.empty()) return parts;
    std::sort(open.begin(), open.end());
    // What the checkers themselves found comes before disputes, which anybody can buy.
    std::stable_partition(open.begin(), open.end(), [&](const auto& x) { return parts.at(x.second).automatic; });
    const std::vector<std::string> ring = Shuffled(order, mid, "again", 0);
    size_t at = 0;
    for (const auto& [_, key] : open) {
        TrainingPart& part = parts.at(key);
        const size_t seats = std::min<size_t>(part.automatic ? TRAINING_SECOND_CHECKERS : TRAINING_JURY, ring.size());
        if (at + seats > TRAINING_MAX_REPEATS * ring.size()) continue; // nobody is asked for more: it stays open, bonds come back
        for (size_t i = 0; i < seats; ++i) part.jury.push_back(ring[at++ % ring.size()]);
        part.status.assign(seats, "");
    }
    return parts;
}

/** Fair checks: only the trainers who repeat a slice decide about it, and it always takes two who agree. The checker whose
 *  FAIL started this doesn't count again: they may be drawn to repeat the slice too, and nobody can tell (each round has a
 *  new address). False: at least two FAILs, more than PASSes (a disputed slice: from most of its jury). True: more PASSes
 *  than FAILs, at least two when somebody failed it before (a disputed slice: from most of its jury). */
std::string DecidePart(const TrainingPart& part)
{
    const size_t pass = std::count(part.status.begin(), part.status.end(), "pass");
    const size_t fail = std::count(part.status.begin(), part.status.end(), "fail");
    if (part.automatic) return fail >= 2 && fail > pass ? "false" : pass > fail && pass >= 1u + part.first_fail ? "true" : "open";
    return fail >= 2 && 2 * fail > part.status.size() ? "false" : pass > 0 && 2 * pass > part.status.size() ? "true" : "open";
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

/** Fair checks: round `prev` made final by round `cur` (mirrors Ledger._final_fair). */
TrainingFinal FinalFair(const TrainingRound& prev, const TrainingRound& cur, const Consensus::Params& p)
{
    TrainingFinal f;
    f.epoch = prev.epoch;
    const int last = p.training_slices - 1;
    size_t jobs = 0, answered = 0;
    for (const auto& [t, st] : prev.jobs) {
        jobs += st.size();
        for (const std::string& s : st) answered += !s.empty();
    }
    const bool too_few = 2 * answered < jobs; // the checks didn't get through (full blocks, an outage): nobody pays for it
    auto verdict = [&](const std::string& t, int s) -> std::string {
        auto it = cur.parts.find({t, s});
        return it == cur.parts.end() ? "" : it->second.verdict;
    };
    std::set<std::string> caught; // proven false because a checker said so, not (only) a dispute
    for (const auto& [key, part] : cur.parts) {
        if (part.verdict != "false") continue;
        f.proven_false.insert(key.first);
        if (part.automatic) caught.insert(key.first);
    }
    std::set<std::string> good, wrong;
    for (const auto& [t, js] : prev.assign) {
        const auto& st = prev.jobs.at(t);
        int ok = 0;
        bool final_ok = false, open = false;
        // Most of its checkers, at least two of them, could not get the files: shared too late, so they
        // were not wrong. One checker alone can't use this as an excuse for not checking. It stops nobody's pay.
        std::set<std::string> without;
        size_t missing = 0;
        for (size_t j = 0; j < js.size(); ++j) {
            if (st[j] != "fail" || prev.scores.at(t)[j] != TRAINING_NO_FILE) continue;
            without.insert(js[j].first);
            ++missing;
        }
        const bool withheld = without.size() >= 2 && 2 * missing > js.size();
        for (size_t j = 0; j < js.size(); ++j) {
            const auto& [checker, s] = js[j];
            const std::string v = verdict(t, s);
            const bool pass = st[j] == "pass" || (v == "true" && cur.parts.at({t, s}).automatic);
            ok += pass;
            if (s == last && pass) final_ok = true;
            if (st[j] == "fail" && v != "true") open = true;
            const bool excused = (withheld && prev.scores.at(t)[j] == TRAINING_NO_FILE) || TrainingExcused(prev, checker, t, s);
            if ((st[j] == "fail" && v == "true" && !excused) || (st[j] == "pass" && v == "false")) wrong.insert(checker);
            // Fewer than three trainers in the next round can't settle it, and neither can anyone when there are more slices to
            // repeat than places: a FAIL must not win its sender the others' share.
            const auto part = cur.parts.find({t, s});
            const bool judged = cur.commits.size() >= 3 && part != cur.parts.end() && !part->second.jury.empty();
            if (st[j] == "fail" && v != "true" && v != "false" && !judged) wrong.insert(checker);
        }
        if (final_ok && !open && 2 * ok > int(js.size()) && !f.proven_false.count(t)) good.insert(t);
    }
    std::map<std::string, uint64_t> sc;
    for (const auto& [t, _] : prev.commits) {
        if (!good.count(t) || prev.absent.count(t) || prev.forged.count(t) || prev.juror_bad.count(t) || wrong.count(t)) continue;
        f.paid.push_back(t);
        sc[t] = MiddleScore(prev.jobs.at(t), prev.scores.at(t)).value_or(0);
    }
    if (f.paid.size() > TRAINING_MAX_PAYOUTS) {
        std::stable_sort(f.paid.begin(), f.paid.end(), [&](const std::string& a, const std::string& b) { return sc[a] > sc[b]; });
        f.paid.resize(TRAINING_MAX_PAYOUTS);
        std::sort(f.paid.begin(), f.paid.end());
    }
    for (const auto& [t, c] : prev.commits) {
        if (f.proven_false.count(t) || prev.forged.count(t) || (prev.absent.count(t) && !too_few)) continue;
        if (c.deposit > 0) f.refunds.push_back({c.script, c.deposit});
    }
    std::set<std::string> rewarded;
    for (const TrainingClaim& c : cur.claims) {
        const std::string v = verdict(c.target, c.slice);
        if (v == "true") {
            f.outcome[c.txid] = "lost";
            continue;
        }
        f.outcome[c.txid] = v == "false" ? "won" : "undecided";
        CAmount amount = c.bond;
        // Half at most: a cheater who disputes their own commit still loses the other half.
        if (v == "false" && !caught.count(c.target) && rewarded.insert(c.target).second) amount += prev.commits.at(c.target).deposit / 2;
        if (amount > 0) f.refunds.push_back({c.script, amount});
    }
    return f;
}

TrainingFinal Final(const TrainingRound& prev, const TrainingRound& cur, const Consensus::Params& p)
{
    if (TrainingFair(prev.epoch, p)) return FinalFair(prev, cur, p);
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
    const bool fair = TrainingFair(e, p), prev_fair = prev_v3 && TrainingFair(e - 1, p);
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
                tx.vout[1].scriptPubKey == deposit_script && tx.vout[1].nValue >= p.training_bond && TicketOk(tx.vout[2], e, p) &&
                (msg->entries[0].slice >= 0) == prev_fair) {
                if (prev_fair) {
                    const Entry& d = msg->entries[0];
                    if (prev && r.claims.size() < TRAINING_MAX_CLAIMS && d.slice < nslices && prev->commits.count(d.target.GetHex())) {
                        r.claims.push_back({tx.GetHash().GetHex(), d.target.GetHex(), d.slice, tx.vout[1].nValue, tx.vout[2].scriptPubKey});
                    }
                    continue;
                }
                dispute_list.emplace_back(msg->entries[0].target.GetHex(),
                                          TrainingDispute{tx.GetHash().GetHex(), h, tx.vout[1].nValue, tx.vout[2].scriptPubKey});
                continue;
            }
            if (!msg || msg->epoch != uint32_t(e) || msg->ver != r.version) continue;
            if (msg->kind == 'C' && in_commit) {
                const auto lane = lane_of.find(msg->base);
                if (lane == lane_of.end() || int(msg->fps.size()) != nslices || tx.vout.size() < 2 || !TicketOk(tx.vout[1], e, p)) continue;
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
    const bool mid_known = tip->nHeight >= e * L + half - 1;
    if (fair && mid_known) {
        r.assign = AssignFair(order, Display(tip->GetAncestor(e * L + half - 1)->GetBlockHash()), nslices);
    } else if (n >= 2 && mid_known) {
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
    if (prev_fair && prev && mid_known) {
        r.parts = PartsFair(*prev, r.claims, order, Display(tip->GetAncestor(e * L + half - 1)->GetBlockHash()), nslices);
    }
    if (prev_v3 && !prev_fair && prev) {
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
                        if (fair) sc[j] = v.score;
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
    if (fair) { // a score nobody can reach proves the checker made it up
        const uint64_t max_score = TrainingMaxScore(start.phase, p);
        for (auto& [target, st] : r.jobs) {
            for (size_t j = 0; j < st.size(); ++j) {
                if (st[j] == "pass" && scores[target][j] > max_score) st[j] = "forged";
            }
        }
    }
    for (auto& [key, part] : r.parts) { // fair checks: the slices of round e-1 repeated by this round's trainers
        for (size_t j = 0; j < part.jury.size(); ++j) {
            auto it = verdicts.find({part.jury[j], 1});
            if (it == verdicts.end()) continue;
            for (const Entry& v : it->second[0].entries) {
                if (v.slice != key.second || v.target.GetHex() != key.first) continue;
                part.status[j] = !v.ok ? "fail" : Witness(v.reveal) == prev->commits.at(key.first).wits.at(v.slice) ? "pass" : "forged";
                break;
            }
        }
        part.verdict = DecidePart(part);
        for (size_t j = 0; j < part.jury.size(); ++j) {
            const std::string& st = part.status[j];
            if (st == "forged") r.forged.insert(part.jury[j]);
            // Not repeating a slice costs the pay only: strangers' disputes must not be able to cost anyone a deposit.
            if (st.empty() || (st == "fail" && part.verdict == "true") || (st == "pass" && part.verdict == "false")) r.juror_bad.insert(part.jury[j]);
        }
    }
    auto shirked = [&](const std::map<std::string, std::vector<std::pair<std::string, int>>>& who, const std::map<std::string, std::vector<std::string>>& how, bool own) {
        for (const auto& [target, js] : who) {
            for (size_t j = 0; j < js.size(); ++j) {
                const std::string& st = how.at(target)[j];
                if (st.empty() && own) r.absent.insert(js[j].first); // jury duty: juror_bad below, never the deposit
                if (st == "forged") r.forged.insert(js[j].first);
            }
        }
    };
    shirked(r.assign, r.jobs, true);
    shirked(r.jury, r.jury_jobs, false);
    std::set<std::string>& passed = r.passed;
    std::set<std::string> dutiful;
    for (const auto& [target, st] : r.jobs) {
        const int passes = std::count(st.begin(), st.end(), "pass");
        if (r.version == 1 ? st[0] == "pass" : 2 * passes > int(st.size())) {
            // fair checks: seat 0 is the final slice; a commit with an open FAIL waits for the second check, and the next
            // model does without it
            if (!fair || (st[0] == "pass" && !std::count(st.begin(), st.end(), "fail"))) passed.insert(target);
        }
    }
    if (r.version == 1) {
        for (const auto& [target, js] : r.assign) {
            if (!r.jobs[target][0].empty()) dutiful.insert(js[0].first);
        }
    } else if (fair) {
        for (const std::string& t : order) {
            if (!r.absent.count(t) && !r.forged.count(t)) dutiful.insert(t);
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
    if (!fair) {
        for (const std::string& t : r.juror_bad) dutiful.erase(t);
    }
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
            if (fair) score = MiddleScore(r.jobs[t], scores[t]).value_or(0);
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
            if (fair) { // the middle of all their passed checks, so one checker can't move it, whatever they claim
                std::vector<std::string> st;
                std::vector<uint64_t> sc;
                for (const std::string& t : acc) {
                    st.insert(st.end(), r.jobs.at(t).begin(), r.jobs.at(t).end());
                    sc.insert(sc.end(), scores.at(t).begin(), scores.at(t).end());
                }
                return {id, MiddleScore(st, sc).value_or(0)};
            }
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

bool TrainingFair(int epoch, const Consensus::Params& p)
{
    return int64_t{epoch} * p.training_epoch >= p.training_fair_height && TrainingVersion(epoch, p) == 3;
}

uint64_t TrainingMaxScore(int phase, const Consensus::Params& p)
{
    return (uint64_t{TRAINING_MODELS[TrainingModelOf(phase)].score_tokens} * uint64_t(p.training_heldout)) << 15;
}

bool TrainingPayScript(const CScript& s)
{
    const size_t n = s.size();
    if (n == 25) return s[0] == OP_DUP && s[1] == OP_HASH160 && s[2] == 20 && s[23] == OP_EQUALVERIFY && s[24] == OP_CHECKSIG; // P2PKH
    if (n == 23) return s[0] == OP_HASH160 && s[1] == 20 && s[22] == OP_EQUAL;                                                // P2SH
    if (n == 22) return s[0] == OP_0 && s[1] == 20;                                                                           // P2WPKH
    if (n == 34) return (s[0] == OP_0 || s[0] == OP_1) && s[1] == 32;                                                         // P2WSH, P2TR
    return false;
}

bool TrainingUnsafeEntry(const CTransaction& tx)
{
    if (tx.vout.empty()) return false;
    const auto data = OpReturnData(tx.vout[0].scriptPubKey);
    if (!data) return false;
    const auto msg = Decode(*data);
    if (!msg || (msg->kind != 'C' && msg->kind != 'D')) return false;
    const size_t i = msg->kind == 'C' ? 1 : 2;
    return tx.vout.size() > i && !TrainingPayScript(tx.vout[i].scriptPubKey);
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
    LoadSaved(blockman, p);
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

uint64_t TrainingLargestModel()
{
    uint64_t most = 0;
    for (const TrainingModel& m : TRAINING_MODELS) most = std::max({most, uint64_t{m.checkpoint_size}, m.pieced});
    return most;
}

std::map<uint256, uint32_t> TrainingWantedFiles(const CBlockIndex* tip, BlockManager& blockman, const Consensus::Params& p,
                                                std::map<uint256, BlobTotal>* totals)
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
    // A pruned node may have fewer rounds left: it goes by those.
    const int stored = blockman.m_have_pruned ? blockman.GetFirstBlock(*tip, BLOCK_HAVE_DATA).nHeight : 0;
    for (int k = std::max(0, e - 20); k <= e; ++k) { // wide enough for (v4) fallback lines and rollbacks
        if (k < e - 2 && (k - 2) * p.training_epoch < stored && stored > 1) continue;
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
    struct Need { uint32_t size; uint64_t full; }; // flags and size of the file; the checkpoint's real size if it comes in pieces
    auto limit = [&](const uint256& index, uint64_t bytes, bool exact) {
        if (!totals || !bytes) return;
        // Commits can name one file both ways (as a checkpoint and as an update): it may fit either, so nobody can block
        // somebody else's file by naming it wrongly.
        BlobTotal& t = (*totals)[index];
        uint64_t& most = exact ? t.model : t.update;
        most = std::max(most, bytes);
    };
    auto want = [&](const uint256& fp, const Need& need) {
        const uint32_t size = need.size;
        limit(fp, need.full, true);
        if (auto d = deltas.find(fp); d != deltas.end() && !(size & BLOB_KEEP_ONLY)) {
            out[d->second.first] = d->second.second | BLOB_PIECED;
            limit(d->second.first, need.full ? need.full : size & ~BLOB_LATER, false);
            out[fp] = size | BLOB_LATER;
        } else {
            out[fp] = size | (waiting.count(fp) && !(size & BLOB_KEEP_ONLY) ? BLOB_LATER : 0);
        }
    };
    auto fetch = [&](const uint256& name, const Need& size) {
        const auto al = aliases.find(name);
        const uint256& fp = al == aliases.end() ? name : al->second;
        if (auto it = merges.find(fp); it != merges.end()) {
            for (const uint256& part : it->second) want(part, size);
        } else {
            want(fp, size);
        }
    };
    auto keep = [&](const uint256& fp, const Need& need) {
        limit(fp, need.full, true);
        if (!out.count(fp)) out[fp] = need.size | BLOB_KEEP_ONLY;
    };
    auto start_of = [](const TrainingRound& r, const TrainingCommit& c, int s) { return s == 0 ? (c.base.IsNull() ? r.base : c.base) : c.fps[s - 1]; };
    auto file_size = [](int phase) { // pieced models: the index, flagged so the blob store also fetches its pieces
        const TrainingModel& m = TRAINING_MODELS[TrainingModelOf(phase)];
        return Need{m.checkpoint_size | (m.pieced ? BLOB_PIECED : 0), m.pieced};
    };
    for (int k = std::max(0, e - 1); k <= e; ++k) {
        const TrainingRound r = GetTrainingRound(tip, k, blockman, p);
        const Need size = file_size(r.start.phase);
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
            const Need psize = file_size(prev.start.phase);
            for (const auto& [target, js] : r.jury) {
                auto it = prev.commits.find(target);
                if (it == prev.commits.end()) continue;
                for (const auto& [_, s] : js) {
                    if (s >= 0 && s < int(it->second.fps.size())) fetch(start_of(prev, it->second, s), psize);
                }
            }
        }
        if (!r.parts.empty() && k >= 1) { // fair checks: second checkers and juries of the previous round's slices
            const TrainingRound prev = GetTrainingRound(tip, k - 1, blockman, p);
            const Need psize = file_size(prev.start.phase);
            for (const auto& [key, _] : r.parts) {
                if (auto it = prev.commits.find(key.first); it != prev.commits.end() && key.second < int(it->second.fps.size())) {
                    fetch(start_of(prev, it->second, key.second), psize);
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

namespace {
/** The refunds of round e-2 (`fin`) that the block at `height` in round e re-issues: all of them in the round's first
 *  block, or with fair checks TRAINING_MAX_REFUNDS in each block until they are done. */
std::vector<TrainingPayout> RefundsAt(const TrainingFinal& fin, int e, int height, const Consensus::Params& p)
{
    const size_t at = height - e * p.training_epoch;
    std::vector<TrainingPayout> out;
    if (TrainingFair(fin.epoch, p)) {
        for (size_t i = at * TRAINING_MAX_REFUNDS; i < std::min(fin.refunds.size(), (at + 1) * TRAINING_MAX_REFUNDS); ++i) out.push_back(fin.refunds[i]);
    } else if (at == 0) {
        for (const TrainingPayout& r : fin.refunds) {
            if (r.amount > 0) out.push_back(r);
        }
    }
    return out;
}
} // namespace

/** Whether the block at `height` may pay `x`. From training_scripts_height on only standard addresses are paid, whatever round
 *  the entry is from: one mined before that height could otherwise make the block that pays it later invalid. */
static bool Payable(const TrainingPayout& x, int height, const Consensus::Params& p)
{
    return height < p.training_scripts_height || TrainingPayScript(x.script);
}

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
        for (const TrainingPayout& r : RefundsAt(fin, e, height, p)) out.push_back(r);
    }
    for (const TrainingPayout& x : RestitutionPayouts(prev, blockman, p, height)) out.push_back(x);
    std::erase_if(out, [&](const TrainingPayout& x) { return !Payable(x, height, p); });
    return out;
}

CAmount GetTrainingRefunds(const CBlockIndex* prev, BlockManager& blockman, const Consensus::Params& p)
{
    if (p.training_epoch <= 0 || !prev) return 0;
    const int height = prev->nHeight + 1;
    const int e = height / p.training_epoch;
    CAmount total = 0;
    for (const TrainingPayout& x : RestitutionPayouts(prev, blockman, p, height)) total += Payable(x, height, p) ? x.amount : 0;
    if (e < 2 || TrainingVersion(e - 2, p) != 3 || (height != e * p.training_epoch && !TrainingFair(e - 2, p))) return total;
    const TrainingRound r1 = GetTrainingRound(prev, e - 1, blockman, p);
    if (r1.final_prev) {
        for (const TrainingPayout& r : RefundsAt(*r1.final_prev, e, height, p)) total += Payable(r, height, p) ? r.amount : 0;
    }
    return total;
}

} // namespace node
