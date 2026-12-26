// Drives the node's file downloader (node::BlobManager) with pretend peers, for blobs_test.py.
#include <node/blobs.h>
#include <util/translation.h>

#include <common/args.h>

#include <algorithm>
#include <chrono>
#include <iostream>
#include <map>
#include <thread>
#include <type_traits>
#include <vector>

const TranslateFn G_TRANSLATION_FUN{nullptr};

using namespace node;
using Files = std::map<uint256, std::vector<unsigned char>>;

static uint32_t g_seed{1};
static std::pair<uint256, std::vector<unsigned char>> Make(uint32_t size)
{
    std::vector<unsigned char> d(size);
    for (uint32_t i = 0; i < 8; ++i) d[i] = (g_seed * 2654435761u) >> (i % 4 * 8);
    ++g_seed;
    return {BlobHash(d.data(), d.size()), std::move(d)};
}
// so that this also builds against versions before the limits (blobs_test.py --root): they return nothing from OnPart
template <typename M, typename D>
static bool Part(M& m, BlobPeer p, const uint256& h, uint32_t total, uint32_t at, D&& d)
{
    if constexpr (std::is_void_v<decltype(m.OnPart(p, h, total, at, d))>) { m.OnPart(p, h, total, at, d); return true; } else return m.OnPart(p, h, total, at, d);
}
template <typename M>
static void UpdateSized(M& m, const std::map<uint256, uint32_t>& want, const uint256& index, uint64_t bytes, bool exact)
{
    if constexpr (requires { m.Update(want, {{index, {bytes, bytes}}}); }) m.Update(want, {{index, {exact ? bytes : 0, exact ? 0 : bytes}}}); else m.Update(want); // {model, update}
}
static std::vector<unsigned char> Slice(const std::vector<unsigned char>& d, uint32_t at) { return {d.begin() + at, d.begin() + std::min<size_t>(d.size(), at + BLOB_CHUNK)}; }
// one request to this peer and its answer; false if there was nothing to ask
static bool Step(BlobManager& m, BlobPeer peer, const Files& has)
{
    const auto r = m.NextRequest(peer);
    if (!r) return false;
    const auto f = has.find(r->first);
    if (f == has.end()) { m.OnNone(peer, r->first); return true; }
    const auto& d = f->second;
    const uint32_t end = std::min<uint32_t>(d.size(), r->second + BLOB_CHUNK);
    Part(m, peer, r->first, d.size(), r->second, std::vector<unsigned char>{d.begin() + r->second, d.begin() + end});
    return true;
}
static uint64_t Buffered(const BlobManager& m)
{
    uint64_t n = 0;
    for (const auto& s : m.Status()) n += s.received;
    return n;
}
static int g_failed{0};
static void Check(bool ok, const char* what) { std::cout << (ok ? "ok    " : "FAIL  ") << what << std::endl; g_failed += !ok; }

int main(int, char** argv)
{
    const fs::path dir = fs::u8path(argv[1]);
    constexpr uint32_t FULL{44089351}, UPDATE{42 * 1000 * 1000};
    { // six checkpoints nobody has, then an update a peer does have
        BlobManager m{dir / "a"};
        m.AddPeer(1);
        std::map<uint256, uint32_t> want;
        for (int i = 0; i < 6; ++i) want[Make(FULL).first] = FULL;
        m.Update(want);
        while (Step(m, 1, {})) {}
        const auto [h, d] = Make(UPDATE);
        want[h] = UPDATE;
        m.Update(want);
        for (int i = 0; i < 400; ++i) Step(m, 1, {{h, d}});
        Check(m.Have(h), "files nobody has don't block a file someone has");
    }
    { // plenty available from many peers: memory stays bounded, and all arrive
        BlobManager m{dir / "b"};
        Files has;
        std::map<uint256, uint32_t> want;
        for (int i = 0; i < 12; ++i) { auto f = Make(FULL); want[f.first] = FULL; has.insert(std::move(f)); }
        for (int p = 0; p < 20; ++p) m.AddPeer(p);
        m.Update(want);
        uint64_t most = 0;
        for (int i = 0; i < 700; ++i) {
            for (int p = 0; p < 20; ++p) Step(m, p, has);
            if (i % 5 == 0) most = std::max(most, Buffered(m));
        }
        const auto got = std::count_if(has.begin(), has.end(), [&](const auto& f) { return m.Have(f.first); });
        std::cout << "      most in memory " << most / 1000000 << " MB, " << got << " of 12 arrived" << std::endl;
        Check(most <= BLOB_MAX_DOWNLOADING && got == 12, "memory stays bounded");
    }
    { // peers that vanish part-way through big files don't use up the memory for good
        BlobManager m{dir / "c"};
        std::map<uint256, uint32_t> want;
        for (int p = 0; p < 4; ++p) m.AddPeer(p);
        Files all;
        for (int i = 0; i < 6; ++i) { auto f = Make(120 * 1000 * 1000); want[f.first] = f.second.size(); all.insert(std::move(f)); }
        m.Update(want);
        for (int i = 0; i < 3; ++i) for (int p = 0; p < 4; ++p) Step(m, p, all);
        for (int p = 0; p < 4; ++p) m.RemovePeer(p);
        m.AddPeer(9);
        const auto [h, d] = Make(UPDATE);
        want[h] = UPDATE;
        m.Update(want);
        for (int i = 0; i < 1100 && !m.Have(h); ++i) {
            for (int k = 0; k < 20; ++k) Step(m, 9, {{h, d}});
            std::this_thread::sleep_for(std::chrono::milliseconds{100});
        }
        Check(m.Have(h), "half-finished downloads whose peers left make room again");
    }
    { // a peer 200 ms away and quick: several parts on their way; and one that answers slowly: one at a time
        for (const bool quick : {true, false}) {
            BlobManager m{dir / (quick ? "d" : "e")};
            const auto [h, d] = Make((quick ? 40 : 6) * BLOB_CHUNK + 5);
            m.AddPeer(1);
            m.Update({{h, d.size()}});
            const auto t0 = std::chrono::steady_clock::now();
            const auto delay = std::chrono::milliseconds{quick ? 200 : 1300};
            std::vector<std::pair<std::chrono::steady_clock::time_point, uint32_t>> way;
            size_t most = 0;
            while (!m.Have(h) && std::chrono::steady_clock::now() - t0 < std::chrono::seconds{30}) {
                while (const auto r = m.NextRequest(1)) way.emplace_back(std::chrono::steady_clock::now() + delay, r->second);
                most = std::max(most, way.size());
                if (!way.empty() && way[0].first <= std::chrono::steady_clock::now()) {
                    const uint32_t at = way[0].second, end = std::min<uint32_t>(d.size(), at + BLOB_CHUNK);
                    way.erase(way.begin());
                    Part(m, 1, h, d.size(), at, std::vector<unsigned char>{d.begin() + at, d.begin() + end});
                }
                std::this_thread::sleep_for(std::chrono::milliseconds{2});
            }
            const double s = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
            std::cout << "      " << d.size() / 1e6 / s << " MB/s, at most " << most << " parts on their way" << std::endl;
            Check(m.Have(h) && (quick ? most == BLOB_MAX_AHEAD && s < 4 : most == 1), quick ? "a distant quick peer is kept busy" : "a slow upload isn't given more to queue");
        }
    }
    { // a peer that stops half-way with parts on their way: late answers do no harm and another peer finishes the file
        BlobManager m{dir / "f"};
        const auto [h, d] = Make(20 * BLOB_CHUNK);
        auto part = [&, &h = h, &d = d](BlobPeer p, uint32_t at) { Part(m, p, h, d.size(), at, Slice(d, at)); };
        m.AddPeer(1); m.AddPeer(2);
        m.Update({{h, d.size()}});
        for (int i = 0; i < 4; ++i) part(1, m.NextRequest(1)->second);
        std::vector<uint32_t> way;
        while (const auto r = m.NextRequest(1)) way.push_back(r->second);
        m.OnNone(1, h);
        const auto r = m.NextRequest(2);
        for (const uint32_t at : way) part(1, at); // late, from the peer we left
        Check(way.size() == 4 && r && r->second == 4 * BLOB_CHUNK && Buffered(m) == 4 * BLOB_CHUNK, "late answers are ignored");
        part(2, r->second);
        for (int i = 0; i < 40; ++i) Step(m, 2, {{h, d}});
        Check(m.Have(h), "another peer finishes a file from where the first stopped");
    }
    { // our own trainer's file comes before hundreds of others, whichever it is, pieces and all
        BlobManager m{dir / "g"};
        Files has;
        std::map<uint256, uint32_t> want;
        for (int i = 0; i < 300; ++i) { auto f = Make(1000 * 1000); want[f.first] = f.second.size(); has.insert(std::move(f)); }
        auto piece = Make(3 * 1000 * 1000);
        std::vector<unsigned char> index(36);
        std::reverse_copy(piece.first.begin(), piece.first.end(), index.begin());
        for (int i = 0; i < 4; ++i) index[32 + i] = piece.second.size() >> (8 * i);
        const uint256 ih = BlobHash(index.data(), index.size()), ph = piece.first;
        has.emplace(ih, index); has.insert(std::move(piece));
        want[ih] = 36 | BLOB_PIECED;
        for (int p = 0; p < 3; ++p) m.AddPeer(p);
        m.Update(want);
        for (int i = 0; i < 10; ++i) for (int p = 0; p < 3; ++p) Step(m, p, has); // busy with others
        m.Fetch(ih, 36 | BLOB_PIECED);
        int n = 0;
        while (!m.Have(ph) && n < 2000) { for (int p = 0; p < 3; ++p) Step(m, p, has); ++n; }
        const auto others = std::count_if(has.begin(), has.end(), [&](const auto& f) { return m.Have(f.first); }) - 2;
        std::cout << "      here after " << others << " of 300 others" << std::endl;
        Check(m.Have(ph) && others < 20, "what our own trainer waits for comes first");
    }
    { // finding 9: a piece index may not list more than the model is big (or, for a full checkpoint, anything else)
        for (const int kind : {0, 1, 2, 3}) {
            BlobManager m{dir / fs::u8path("h" + std::to_string(kind))};
            Files has;
            std::vector<unsigned char> index;
            uint64_t sum = 0;
            for (int i = 0; i < 4; ++i) {
                auto f = Make(1000 * 1000);
                std::vector<unsigned char> e(36);
                std::reverse_copy(f.first.begin(), f.first.end(), e.begin());
                const uint32_t n = kind == 3 && i ? BLOB_MAX_SIZE : f.second.size();
                for (int k = 0; k < 4; ++k) e[32 + k] = n >> (8 * k);
                index.insert(index.end(), e.begin(), e.end());
                sum += n;
                has.insert(std::move(f));
            }
            const uint256 ih = BlobHash(index.data(), index.size());
            has.emplace(ih, index);
            m.AddPeer(1);
            const std::map<uint256, uint32_t> want{{ih, uint32_t(index.size()) | BLOB_PIECED}};
            // 0: a checkpoint of exactly the right size; 1: one a byte off; 2: an update smaller than the model; 3: far too big
            const uint64_t real = kind == 0 ? sum : kind == 1 ? sum + 1 : 5000000;
            UpdateSized(m, want, ih, real, kind < 2);
            for (int i = 0; i < 40; ++i) Step(m, 1, has);
            const bool fetched = m.Status().size() > 1;
            Check(m.Have(ih) && fetched == (kind == 0 || kind == 2),
                  kind == 0 ? "the pieces of a checkpoint of the right size are fetched" : kind == 1 ? "not when they add up to another size" :
                  kind == 2 ? "an update's pieces may add up to less than the model" : "an index asking for more than the model is refused");
        }
    }
    { // review 5, finding 6: an index named both as a model and as an update may fit either
        for (const int kind : {0, 1, 2}) {
            BlobManager m{dir / fs::u8path("b" + std::to_string(kind))};
            Files has;
            const auto [ph, pd] = Make(1000 * 1000);
            std::vector<unsigned char> index(36);
            std::reverse_copy(ph.begin(), ph.end(), index.begin());
            for (int k = 0; k < 4; ++k) index[32 + k] = uint32_t(pd.size()) >> (8 * k);
            has.emplace(ph, pd);
            const uint256 ih = BlobHash(index.data(), index.size());
            has.emplace(ih, index);
            m.AddPeer(1);
            const uint64_t size = pd.size();
            const std::map<uint256, uint32_t> want{{ih, uint32_t(index.size()) | BLOB_PIECED}};
            if constexpr (requires { m.Update(want, {{ih, {size, size}}}); }) {
                m.Update(want, {{ih, {kind == 0 ? size : 5 * size, kind == 1 ? size : size / 2}}});
            } else m.Update(want);
            for (int i = 0; i < 10; ++i) Step(m, 1, has);
            Check(m.Have(ph) == (kind < 2), kind == 0 ? "an index in both roles is fetched when it fits the model" :
                  kind == 1 ? "or when it fits the update" : "but not when it fits neither");
        }
    }
    { // finding 9: whoever sent a whole wrong file is dropped; with several senders it is taken from one of them first
        BlobManager m{dir / "i"};
        const auto [h, d] = Make(3 * BLOB_CHUNK);
        auto junk = d;
        junk[BLOB_CHUNK + 5] ^= 1;
        m.AddPeer(1); m.AddPeer(2);
        m.Update({{h, d.size()}});
        bool dropped = false;
        while (const auto r = m.NextRequest(1)) if (!Part(m, 1, h, d.size(), r->second, Slice(junk, r->second))) dropped = true;
        Check(dropped && !m.Have(h), "a peer that sent a wrong file is dropped");
        for (int i = 0; i < 9; ++i) Step(m, 2, {{h, d}});
        Check(m.Have(h), "and the next one delivers it");
    }
    {
        BlobManager m{dir / "j"};
        const auto [h, d] = Make(3 * BLOB_CHUNK);
        auto junk = d;
        junk[5] ^= 1;
        m.AddPeer(1); m.AddPeer(2); m.AddPeer(3);
        m.Update({{h, d.size()}});
        const auto r = m.NextRequest(1);
        Part(m, 1, h, d.size(), r->second, Slice(junk, r->second)); // the liar's part, then it leaves the rest to others
        m.OnNone(1, h);
        bool honest_dropped = false;
        for (int i = 0; i < 9; ++i) if (const auto q = m.NextRequest(2)) honest_dropped |= !Part(m, 2, h, d.size(), q->second, Slice(d, q->second));
        for (int i = 0; i < 9; ++i) Step(m, 3, {{h, d}});
        Check(!honest_dropped && m.Have(h), "an honest peer isn't blamed for another's part");
    }
    { // finding 9: disk and upload limits exist without being asked for
        Check(gArgs.GetIntArg("-trainingmaxmb", -1) == -1 && BlobManager{dir / "k"}.Disk().max > 0, "a disk limit by default");
        gArgs.ForceSetArg("-trainingservemb", "1");
        BlobManager m{dir / "l"};
        const auto [h, d] = Make(2 * 1024 * 1024);
        m.AddPeer(1);
        m.Update({{h, d.size()}});
        for (int i = 0; i < 20; ++i) Step(m, 1, {{h, d}});
        int served = 0;
        for (uint32_t at = 0; at < d.size(); at += BLOB_CHUNK) served += m.Serve(2, h, at).has_value();
        Check(m.Have(h) && served == 4, "the daily upload limit holds");
    }
    { // finding 9: senders trickling a byte, or a part, at a time can't hold every slot (over a minute)
        BlobManager m{dir / "m"};
        Files has;
        std::map<uint256, uint32_t> want;
        for (int i = 0; i < 4; ++i) { auto f = Make(12 * BLOB_CHUNK); want[f.first] = f.second.size(); has.insert(std::move(f)); }
        for (int p = 0; p < 4; ++p) m.AddPeer(p);
        m.Update(want);
        std::map<int, std::pair<uint256, uint32_t>> at;
        for (int p = 0; p < 4; ++p) at[p] = *m.NextRequest(p);
        m.AddPeer(9);
        const auto [h, d] = Make(BLOB_CHUNK);
        want[h] = d.size();
        has.emplace(h, d);
        const auto t0 = std::chrono::steady_clock::now();
        m.Update(want);
        for (int n = 0; std::chrono::steady_clock::now() - t0 < std::chrono::seconds{85}; ++n) {
            for (int p = 0; p < 4; ++p) {                      // a byte at a time, or a whole part every nine seconds
                const auto& f = has.at(at[p].first);
                if (p >= 2 && n % 30) continue;
                Part(m, p, at[p].first, f.size(), at[p].second, p < 2 ? std::vector<unsigned char>{f[at[p].second]} : Slice(f, at[p].second));
                if (const auto r = m.NextRequest(p)) at[p] = *r;
            }
            if (std::chrono::steady_clock::now() - t0 > std::chrono::seconds{2}) for (int i = 0; i < 9; ++i) Step(m, 9, has);
            std::this_thread::sleep_for(std::chrono::milliseconds{300});
        }
        const auto got = std::count_if(has.begin(), has.end(), [&](const auto& f) { return m.Have(f.first); });
        std::cout << "      " << got << " of 5 files arrived" << std::endl;
        Check(got >= 4 && m.Have(h), "slow senders lose the file to a quick one");
    }
    return g_failed ? 1 : 0;
}
