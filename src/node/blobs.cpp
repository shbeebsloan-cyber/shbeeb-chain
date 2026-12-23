// Copyright (c) 2026 Shbeeb Chain
// Distributed under the MIT software license, see the accompanying
// file COPYING or http://www.opensource.org/licenses/mit-license.php.

#include <node/blobs.h>

#include <common/args.h>
#include <crypto/common.h>
#include <crypto/sha256.h>
#include <logging.h>
#include <util/strencodings.h>

#include <algorithm>
#include <fstream>
#include <iterator>
#include <tuple>

namespace node {

using Clock = std::chrono::steady_clock;
static constexpr auto REQUEST_TIMEOUT{std::chrono::seconds{30}};
static constexpr auto RETRY_AFTER{std::chrono::seconds{15}};       // ask peers that said "no" again (they may have it by now)
static constexpr auto RETRY_MAX{std::chrono::minutes{1}};          // longest wait before asking everyone again
                                                                   // ("no" also means "over my upload rate", which resets each minute)
static constexpr auto KEEP_NEW{std::chrono::hours{3}};             // files added recently are kept even if not yet referenced (default)
static constexpr int DROP_PART_AFTER{3};                           // rounds of "no" before a half-finished file is dropped
static constexpr size_t MAX_EXTRA{100};
static constexpr auto PRUNE_EVERY{std::chrono::minutes{10}};

uint256 BlobHash(const unsigned char* data, size_t len)
{
    unsigned char digest[CSHA256::OUTPUT_SIZE];
    CSHA256().Write(data, len).Finalize(digest);
    uint256 r;
    std::reverse_copy(digest, digest + 32, r.begin()); // GetHex() prints reversed, so this gives the usual digest
    return r;
}

BlobManager::BlobManager(fs::path dir) : m_dir{std::move(dir)}
{
    // -trainingservemb: most MiB of training files served to all peers together per day (0 = no limit), so a
    // node on a metered connection (e.g. a cloud server) has a bounded upload bill.
    m_daily_limit = uint64_t(std::max<int64_t>(0, gArgs.GetIntArg("-trainingservemb", 0))) * 1024 * 1024;
    m_keep_new = std::chrono::seconds{std::max<int64_t>(0, gArgs.GetIntArg("-trainingkeepnew", std::chrono::seconds{KEEP_NEW}.count()))};
    std::error_code ec;
    fs::create_directories(m_dir, ec);
}

bool BlobManager::Have(const uint256& h) const
{
    std::error_code ec;
    return fs::is_regular_file(PathOf(h), ec);
}

std::optional<uint32_t> BlobManager::SizeOf(const uint256& h) const
{
    std::error_code ec;
    const auto n = fs::file_size(PathOf(h), ec);
    if (ec || n > BLOB_MAX_SIZE) return std::nullopt;
    return uint32_t(n);
}

static bool WriteAtomic(const fs::path& path, const std::vector<unsigned char>& data)
{
    const fs::path tmp = path + ".tmp";
    {
        std::ofstream f{tmp.std_path(), std::ios::binary | std::ios::trunc};
        if (!f) return false;
        f.write(reinterpret_cast<const char*>(data.data()), data.size());
        if (!f) return false;
    }
    std::error_code ec;
    fs::rename(tmp, path, ec);
    return !ec;
}

std::optional<uint256> BlobManager::Import(const fs::path& src, std::string& err)
{
    std::ifstream f{src.std_path(), std::ios::binary};
    if (!f) {
        err = "cannot open file";
        return std::nullopt;
    }
    std::vector<unsigned char> data{std::istreambuf_iterator<char>(f), std::istreambuf_iterator<char>()};
    if (data.empty() || data.size() > BLOB_MAX_SIZE) {
        err = "file is empty or too big";
        return std::nullopt;
    }
    const uint256 h = BlobHash(data.data(), data.size());
    if (!Have(h) && !WriteAtomic(PathOf(h), data)) {
        err = "cannot write to " + fs::PathToString(m_dir);
        return std::nullopt;
    }
    LOCK(m_mutex);
    m_downloads.erase(h);
    m_own.try_emplace(h);
    return h;
}

void BlobManager::Prune(const std::map<uint256, uint32_t>& wanted)
{
    std::error_code ec;
    const auto now = fs::file_time_type::clock::now();
    for (const auto& ent : fs::directory_iterator(m_dir, ec)) {
        const std::string name = fs::PathToString(ent.path().filename());
        const bool tmp = name.size() == 68 && name.ends_with(".tmp");
        if (name.size() != 64 && !tmp) continue;
        if (!tmp) {
            auto h = uint256::FromHex(name);
            if (!h || wanted.count(*h)) continue;
        }
        std::error_code ec2;
        const auto age = now - fs::last_write_time(ent.path(), ec2);
        if (ec2 || age < m_keep_new) continue;
        fs::remove(ent.path(), ec2);
        if (!tmp) {
            if (auto h = uint256::FromHex(name)) m_own.erase(*h);
        }
        if (!ec2) LogDebug(BCLog::NET, "training files: removed %s (no longer needed)\n", name);
    }
}

void BlobManager::Update(const std::map<uint256, uint32_t>& wanted)
{
    LOCK(m_mutex);
    m_wanted_raw = wanted;
    Refresh();
}

void BlobManager::Fetch(const uint256& h, uint32_t size)
{
    LOCK(m_mutex);
    if (m_extra.size() >= MAX_EXTRA) m_extra.erase(m_extra.begin());
    m_extra[h] = size & ~BLOB_KEEP_ONLY;
    Refresh();
}

void BlobManager::Refresh()
{
    std::map<uint256, uint32_t> wanted;
    auto want = [&](const uint256& h, uint32_t size) { // a real download wins over keep-only
        auto [it, added] = wanted.emplace(h, size);
        if (!added && (it->second & BLOB_KEEP_ONLY)) it->second = size;
    };
    std::map<uint256, uint32_t> all{m_wanted_raw};
    for (const auto& [h, size] : m_extra) {
        auto [it, added] = all.emplace(h, size);
        if (!added && (it->second & BLOB_KEEP_ONLY)) it->second = size;
    }
    std::set<uint256> later, urgent;
    for (const auto& [h, raw0] : all) {
        const bool extra = m_extra.count(h) > 0;
        if (extra) urgent.insert(h);
        uint32_t raw = raw0;
        if (raw & BLOB_LATER) {
            raw &= ~BLOB_LATER;
            if (!(raw & BLOB_KEEP_ONLY)) later.insert(h);
        }
        const uint32_t size = raw & ~BLOB_PIECED;
        want(h, size);
        if (!(raw & BLOB_PIECED) || SizeOf(h) != (size & ~BLOB_KEEP_ONLY)) continue;
        std::ifstream f{PathOf(h).std_path(), std::ios::binary};
        std::vector<unsigned char> index{std::istreambuf_iterator<char>(f), std::istreambuf_iterator<char>()};
        if (index.empty() || index.size() % 36 || index.size() / 36 > BLOB_MAX_PIECES) continue;
        for (size_t i = 0; i < index.size(); i += 36) {
            uint256 piece;
            std::reverse_copy(index.begin() + i, index.begin() + i + 32, piece.begin()); // same order as BlobHash
            const uint32_t psize = ReadLE32(index.data() + i + 32);
            if (psize == 0 || psize > BLOB_MAX_SIZE) continue;
            want(piece, psize | (size & BLOB_KEEP_ONLY));
            if (extra) urgent.insert(piece);
        }
    }
    m_wanted = wanted;
    const auto now = Clock::now();
    for (auto it = m_later_since.begin(); it != m_later_since.end();) { // forget files no longer held back
        if (!later.count(it->first)) {
            it = m_later_since.erase(it);
        } else {
            ++it;
        }
    }
    for (const uint256& h : later) m_later_since.emplace(h, now);
    for (auto it = m_downloads.begin(); it != m_downloads.end();) {
        auto w = wanted.find(it->first);
        if (w == wanted.end() || w->second != it->second.size) {
            it = m_downloads.erase(it);
        } else {
            it->second.urgent = urgent.count(it->first) > 0;
            ++it;
        }
    }
    // Waiting for a file costs nothing; only NextRequest decides what may start moving. (Counting the waiting ones
    // against the memory limit let six full checkpoints that no peer had block every file that peers did have.)
    size_t n = m_downloads.size();
    for (const auto& [h, size] : wanted) {
        if (n >= BLOB_MAX_WANTED && !urgent.count(h)) continue;
        if (size == 0 || (size & BLOB_KEEP_ONLY) || size > BLOB_MAX_SIZE || m_downloads.count(h) || Have(h)) continue;
        if (auto l = m_later_since.find(h); l != m_later_since.end() && now - l->second < BLOB_LATER_DELAY) continue;
        Download& d = m_downloads[h];
        d.size = size;
        d.urgent = urgent.count(h) > 0;
        d.later = later.count(h) > 0;
        ++n;
    }
    if (Clock::now() - m_last_prune > std::min<Clock::duration>(PRUNE_EVERY, m_keep_new)) {
        m_last_prune = Clock::now();
        Prune(wanted);
    }
}

void BlobManager::AddPeer(BlobPeer peer)
{
    LOCK(m_mutex);
    m_peers.insert(peer);
}

bool BlobManager::IsPeer(BlobPeer peer) const
{
    LOCK(m_mutex);
    return m_peers.count(peer) > 0;
}

size_t BlobManager::PeerCount() const
{
    LOCK(m_mutex);
    return m_peers.size();
}

void BlobManager::Reset(Download& d, bool tried, bool keep_data)
{
    if (tried && d.peer >= 0) {
        if (d.tried.empty()) d.tried_since = Clock::now();
        d.tried.insert(d.peer);
    }
    d.peer = -1;
    d.ahead = 1;
    if (!keep_data) { // bad data: start over. Otherwise the next peer continues where this one stopped (the
        d.buf.clear(); // whole file's hash is still checked at the end)
        d.buf.shrink_to_fit();
    }
    d.asked = d.buf.size();
}

void BlobManager::RemovePeer(BlobPeer peer)
{
    LOCK(m_mutex);
    m_peers.erase(peer);
    m_served.erase(peer);
    for (auto& [h, d] : m_downloads) {
        if (d.peer == peer) Reset(d, false, /*keep_data=*/true);
        d.tried.erase(peer);
    }
}

std::optional<std::pair<uint256, uint32_t>> BlobManager::NextRequest(BlobPeer peer)
{
    LOCK(m_mutex);
    if (!m_peers.count(peer) || m_downloads.empty()) return std::nullopt;
    const auto now = Clock::now();
    uint64_t memory = 0;
    size_t inflight = 0; // downloads moving data (asking a peer whether it has a file costs nothing to hold)
    for (auto& [h, d] : m_downloads) {
        if (d.Awaiting() && now - d.last > REQUEST_TIMEOUT) Reset(d, true, /*keep_data=*/true);
        if (d.peer < 0 && !d.tried.empty() && std::includes(d.tried.begin(), d.tried.end(), m_peers.begin(), m_peers.end())) {
            // every peer said no: back off before asking them all again
            d.tried.clear();
            d.next_try = now + std::min<Clock::duration>(RETRY_AFTER * (1 << (d.urgent ? 0 : std::min(d.misses, 2))), RETRY_MAX);
            if (++d.misses >= DROP_PART_AFTER && !d.buf.empty()) Reset(d, false); // its source is gone: free the memory
        }
        if (!d.tried.empty() && now - d.tried_since > RETRY_MAX) d.tried.clear(); // peers that went quiet
        if (d.peer >= 0 && !d.buf.empty()) ++inflight;
        if (d.peer >= 0 || !d.buf.empty()) memory += d.size; // moving, part-way, or about to be
    }
    for (auto& [h, d] : m_downloads) { // continue our download from this peer
        if (d.peer != peer) continue;
        // one file per peer at a time, a few parts ahead once they come quickly
        if (d.asked >= d.size || d.asked - d.buf.size() >= d.ahead * BLOB_CHUNK) return std::nullopt;
        if (!d.Awaiting()) d.last = now;
        const uint32_t offset = d.asked;
        d.asked = std::min(d.size, d.asked + BLOB_CHUNK);
        return std::pair{h, offset};
    }
    // Ask this peer for the best file it hasn't refused: one our trainer waits for, one already part-way, then updates before the full checkpoints
    // they make, then the one asked about least in vain
    // (a newly wanted file comes first, a file nobody has had for a while last). Asking for a file the peer may not
    // have is only allowed while fewer than BLOB_MAX_INFLIGHT downloads are moving data.
    Download* best{nullptr};
    const uint256* best_h{nullptr};
    for (auto& [h, d] : m_downloads) {
        if (d.peer >= 0 || d.tried.count(peer) || now < d.next_try) continue;
        if (d.buf.empty()) {
            // full checkpoints we can also rebuild from an update leave half the slots and memory to everything else
            const int share = d.later && !d.urgent ? 2 : 1;
            if (inflight >= (d.urgent ? BLOB_MAX_INFLIGHT * 2 : BLOB_MAX_INFLIGHT / share)) continue;
            if (memory > 0 && memory + d.size > BLOB_MAX_DOWNLOADING / share) continue;
        }
        const auto key = [](const Download& x) { return std::tuple{!x.urgent, x.buf.empty(), x.later, x.misses}; };
        if (!best || key(d) < key(*best)) {
            best = &d;
            best_h = &h;
        }
    }
    if (!best) return std::nullopt;
    best->peer = peer;
    best->asked = std::min<uint32_t>(best->size, best->buf.size() + BLOB_CHUNK);
    best->last = now;
    return std::pair{*best_h, uint32_t(best->buf.size())};
}

void BlobManager::OnPart(BlobPeer peer, const uint256& h, uint32_t total, uint32_t offset, const std::vector<unsigned char>& data)
{
    LOCK(m_mutex);
    auto it = m_downloads.find(h);
    if (it == m_downloads.end()) return;
    Download& d = it->second;
    if (d.peer != peer || !d.Awaiting() || offset != d.buf.size()) return; // unsolicited or stale
    if (total != d.size || data.empty() || data.size() > BLOB_CHUNK || d.buf.size() + data.size() > total) {
        Reset(d, true);
        return;
    }
    d.buf.insert(d.buf.end(), data.begin(), data.end());
    const auto now = Clock::now();
    d.ahead = now - d.last <= BLOB_FAST_PART ? std::min(d.ahead + 1, BLOB_MAX_AHEAD) : 1;
    d.asked = std::max<uint32_t>(d.asked, d.buf.size());
    d.last = now;
    d.misses = 0;
    if (d.buf.size() < total) return;
    if (BlobHash(d.buf.data(), d.buf.size()) != h) {
        LogInfo("training files: peer=%d sent a wrong copy of %s; asking someone else\n", peer, h.GetHex());
        Reset(d, true);
        return;
    }
    if (!WriteAtomic(PathOf(h), d.buf)) {
        Reset(d, false);
        return;
    }
    LogInfo("training files: got %s (%u bytes) from peer=%d\n", h.GetHex(), total, peer);
    m_downloads.erase(it);
    Refresh(); // start downloads that waited for memory, and if this was a piece index, its pieces
}

void BlobManager::OnNone(BlobPeer peer, const uint256& h)
{
    LOCK(m_mutex);
    auto it = m_downloads.find(h);
    // "noblob": the peer doesn't have it, or is over its upload rate for us; keep what we got and ask again later
    if (it != m_downloads.end() && it->second.peer == peer) Reset(it->second, true, /*keep_data=*/true);
}

bool BlobManager::Admit(BlobPeer peer, const uint256& h, uint32_t n, bool outside, uint64_t group)
{
    LOCK(m_mutex);
    if (auto own = m_own.find(h); own != m_own.end()) {
        // Our own trainer's file: nobody else has it yet, so it goes out past the rate limits.
        if (outside) {
            own->second.requested.insert(group);
            own->second.served += n;
        }
        return true;
    }
    Served& s = m_served[peer];
    const auto now = Clock::now();
    if (now - s.window > std::chrono::minutes{1}) {
        s.window = now;
        s.bytes = 0;
    }
    if (s.bytes + n > BLOB_SERVE_PER_MINUTE) return false;
    if (m_daily_limit) {
        if (now - m_day_start > std::chrono::hours{24}) {
            m_day_start = now;
            m_day_bytes = 0;
        }
        if (m_day_bytes + n > m_daily_limit) return false; // peers ask someone else
        m_day_bytes += n;
    }
    s.bytes += n;
    return true;
}

std::optional<std::pair<uint32_t, std::vector<unsigned char>>> BlobManager::Serve(BlobPeer peer, const uint256& h, uint32_t offset,
                                                                                 bool outside, uint64_t group)
{
    const auto size = SizeOf(h);
    if (!size || offset >= *size) return std::nullopt;
    const uint32_t n = std::min(BLOB_CHUNK, *size - offset);
    if (!Admit(peer, h, n, outside, group)) return std::nullopt;
    std::ifstream f{PathOf(h).std_path(), std::ios::binary};
    if (!f) return std::nullopt;
    f.seekg(offset);
    std::vector<unsigned char> data(n);
    f.read(reinterpret_cast<char*>(data.data()), n);
    if (f.gcount() != std::streamsize(n)) return std::nullopt;
    return std::pair{*size, std::move(data)};
}

std::vector<BlobStatus> BlobManager::Status() const
{
    LOCK(m_mutex);
    std::vector<BlobStatus> out;
    for (const auto& [h, size] : m_wanted) {
        BlobStatus s;
        s.hash = h;
        s.size = size & ~BLOB_KEEP_ONLY;
        s.have = Have(h);
        if (auto own = m_own.find(h); own != m_own.end()) {
            s.own = true;
            s.requested_groups = own->second.requested.size();
            s.served_bytes = own->second.served;
        }
        if (auto it = m_downloads.find(h); it != m_downloads.end()) {
            s.received = it->second.buf.size();
            s.peer = it->second.peer;
        }
        out.push_back(s);
    }
    return out;
}

BlobManager& Blobs()
{
    static BlobManager g{gArgs.GetDataDirNet() / "trainingfiles"};
    return g;
}

} // namespace node
