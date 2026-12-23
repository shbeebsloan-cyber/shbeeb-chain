// Drives the node's file downloader (node::BlobManager) with pretend peers, for blobs_test.py.
#include <node/blobs.h>

#include <algorithm>
#include <chrono>
#include <iostream>
#include <map>
#include <thread>
#include <vector>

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
// one request to this peer and its answer; false if there was nothing to ask
static bool Step(BlobManager& m, BlobPeer peer, const Files& has)
{
    const auto r = m.NextRequest(peer);
    if (!r) return false;
    const auto f = has.find(r->first);
    if (f == has.end()) { m.OnNone(peer, r->first); return true; }
    const auto& d = f->second;
    const uint32_t end = std::min<uint32_t>(d.size(), r->second + BLOB_CHUNK);
    m.OnPart(peer, r->first, d.size(), r->second, {d.begin() + r->second, d.begin() + end});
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
                    m.OnPart(1, h, d.size(), at, {d.begin() + at, d.begin() + end});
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
        auto part = [&, &h = h, &d = d](BlobPeer p, uint32_t at) { m.OnPart(p, h, d.size(), at, {d.begin() + at, d.begin() + std::min<uint32_t>(d.size(), at + BLOB_CHUNK)}); };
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
    return g_failed ? 1 : 0;
}
