// Copyright (c) 2026 Shbeeb Chain
// Distributed under the MIT software license, see the accompanying
// file COPYING or http://www.opensource.org/licenses/mit-license.php.

#ifndef BITCOIN_NODE_BLOBS_H
#define BITCOIN_NODE_BLOBS_H

#include <sync.h>
#include <uint256.h>
#include <util/fs.h>

#include <chrono>
#include <cstdint>
#include <map>
#include <optional>
#include <set>
#include <string>
#include <utility>
#include <vector>

/**
 * Training files shared between nodes (no server): training text and model checkpoints, each named by the SHA256
 * of its bytes, so any copy from any peer is checked before it is kept.
 *
 * Every node works out from the chain which files the network needs right now (node/training.cpp
 * TrainingWantedFiles: the training text of every phase, and the checkpoints the last two rounds' commits point
 * to) and fetches the missing ones from peers, a chunk at a time over its normal peer connections. A trainer at
 * home behind a router reaches the network through its own outbound connections, and files flow back over them,
 * so nobody needs an open port or a file server. Files nobody needs any more are deleted.
 *
 * P2P messages (after verack, only between nodes that sent "sendblobs"):
 *   sendblobs                                   I can serve and fetch files
 *   getblobpart  hash:32 offset:u32             send me this part
 *   blobpart     hash:32 total:u32 offset:u32 data:vector   (at most BLOB_CHUNK bytes)
 *   noblob       hash:32                        I don't have it
 */
namespace node {

using BlobPeer = int64_t;

static constexpr uint32_t BLOB_CHUNK{256 * 1024};
static constexpr uint32_t BLOB_MAX_SIZE{128 * 1024 * 1024}; // byte-v5 checkpoints are 96.5 MB
static constexpr size_t BLOB_MAX_INFLIGHT{4};
/** Parts of a file asked for before the first of them arrives, so that a distant peer isn't idle for a round trip after
 *  every part (one at a time, 256 KiB per 0.3 s is under 1 MB/s on any line). It starts at one and grows only while parts
 *  follow each other within BLOB_FAST_PART: a home upload that is already full isn't given more to queue. */
static constexpr uint32_t BLOB_MAX_AHEAD{4};
static constexpr std::chrono::milliseconds BLOB_FAST_PART{1000};
static constexpr size_t BLOB_MAX_WANTED{4000};
static constexpr uint64_t BLOB_SERVE_PER_MINUTE{64ull * 1024 * 1024}; // bytes served to one peer per minute
/** Flag on a wanted file's size: keep it if we have it (and serve it), but don't download it. */
static constexpr uint32_t BLOB_KEEP_ONLY{0x80000000u};
/** Flag on a wanted file's size: the file is a piece index (checkpoints over 100 MiB are cut into pieces): for each
 *  piece its SHA256 (32 bytes) and size (u32 LE). Once we have the index, its pieces are wanted too (same KEEP_ONLY). */
static constexpr uint32_t BLOB_PIECED{0x40000000u};
static constexpr uint32_t BLOB_MAX_PIECES{64};
/** Flag on a wanted file's size: a delta for it is wanted too (DELTA-AND-EXPERTS.md part A), so start downloading
 *  the full file only once it has been wanted for BLOB_LATER_DELAY without arriving (our trainer rebuilds it from
 *  the delta and imports it; nodes without a trainer get it from peers that did). */
static constexpr uint32_t BLOB_LATER{0x20000000u};
static constexpr std::chrono::seconds BLOB_LATER_DELAY{600};
/** Downloads buffer in memory; don't start new ones beyond this many bytes moving or part-way (at least one runs). */
static constexpr uint64_t BLOB_MAX_DOWNLOADING{256ull * 1024 * 1024};
/** -trainingminfreemb default: training downloads stop while the disk has less than this free (a full disk stops
 *  the whole node, and every other program on the machine). */
static constexpr int64_t BLOB_MIN_FREE_MB_DEFAULT{10 * 1024};
/** -trainingmaxmb default. Files our own trainer asks for may go past it, never past the free-space floor. */
static constexpr int64_t BLOB_MAX_MB_DEFAULT{100 * 1024};
/** -trainingservemb default: uploads a day, all peers together (our own trainer's files always go out). */
static constexpr int64_t BLOB_SERVE_MB_DEFAULT{100 * 1024};
/** A peer that sends a file slower than this, measured over BLOB_SPEED_WINDOW, loses it to the next one (which goes on
 *  where it stopped), so slow senders can't hold every download slot. */
static constexpr uint64_t BLOB_MIN_SPEED{32 * 1024}; // bytes per second
static constexpr std::chrono::seconds BLOB_SPEED_WINDOW{60};
/** Such a peer counts as slow for this long. All slow peers together get one download at a time: enough for a trainer on a
 *  bad line who is the only one with a file, too little to keep the others waiting. */
static constexpr std::chrono::minutes BLOB_SLOW_FOR{10};
/** What the pieces an index lists must add up to: exactly a model's real size, or at most that (updates). 0: not wanted as one. */
struct BlobTotal {
    uint64_t model{0};
    uint64_t update{0};
    bool Fits(uint64_t total) const { return total > 0 && (total == model || total <= update); }
};

/** The store's disk use and limits (listtrainingfiles). */
struct BlobDisk {
    uint64_t bytes{0};    // training files on disk
    uint64_t max{0};      // -trainingmaxmb in bytes (0 = no cap)
    uint64_t free{0};     // free space on the disk that holds them
    uint64_t min_free{0}; // -trainingminfreemb in bytes
    std::string paused;   // why downloads are held, or empty
};

struct BlobStatus {
    uint256 hash;
    uint32_t size{0};
    bool have{false};
    bool keep_only{false}; // kept and served if we have it, but never downloaded
    uint32_t received{0};
    BlobPeer peer{-1};
    /** Imported here (by this node's own trainer), and how far it got out: distinct outside networks that asked for
     *  it, and bytes of it served to them. Local, private and CGNAT (Tailscale) peers don't count as outside. */
    bool own{false};
    uint32_t requested_groups{0};
    uint64_t served_bytes{0};
};

class BlobManager
{
public:
    explicit BlobManager(fs::path dir);

    fs::path Dir() const { return m_dir; }
    fs::path PathOf(const uint256& h) const { return m_dir / fs::u8path(h.GetHex()); }
    bool Have(const uint256& h) const;
    std::optional<uint32_t> SizeOf(const uint256& h) const;

    /** Copy a local file in (named by its SHA256). Returns the hash, or nullopt with err set. */
    std::optional<uint256> Import(const fs::path& src, std::string& err) EXCLUSIVE_LOCKS_REQUIRED(!m_mutex);

    /** The files the network needs now (hash -> exact size). Missing ones are fetched; files on disk that are in
     *  neither this set nor were added in the last few hours are deleted. */
    void Update(const std::map<uint256, uint32_t>& wanted, const std::map<uint256, BlobTotal>& totals = {}) EXCLUSIVE_LOCKS_REQUIRED(!m_mutex);
    /** Also fetch this file (size may carry BLOB_PIECED), e.g. an older model someone asked for (fetchtrainingfile). */
    void Fetch(const uint256& h, uint32_t size) EXCLUSIVE_LOCKS_REQUIRED(!m_mutex);

    // Networking.
    void AddPeer(BlobPeer peer) EXCLUSIVE_LOCKS_REQUIRED(!m_mutex);
    void RemovePeer(BlobPeer peer) EXCLUSIVE_LOCKS_REQUIRED(!m_mutex);
    bool IsPeer(BlobPeer peer) const EXCLUSIVE_LOCKS_REQUIRED(!m_mutex);
    /** Next (hash, offset) to ask this peer for, if any. */
    std::optional<std::pair<uint256, uint32_t>> NextRequest(BlobPeer peer) EXCLUSIVE_LOCKS_REQUIRED(!m_mutex);
    /** False: the peer sent a wrong file, and every byte of it; drop the peer. */
    [[nodiscard]] bool OnPart(BlobPeer peer, const uint256& h, uint32_t total, uint32_t offset, const std::vector<unsigned char>& data) EXCLUSIVE_LOCKS_REQUIRED(!m_mutex);
    void OnNone(BlobPeer peer, const uint256& h) EXCLUSIVE_LOCKS_REQUIRED(!m_mutex);
    /** A part to send a peer: (total size, data), or nullopt if we don't have the file or the peer is over its rate.
     *  Our own trainer's files (imported here) skip the rate limits: they exist nowhere else yet. `outside` and
     *  `group` (the peer's network group) feed the own files' upload counts. */
    std::optional<std::pair<uint32_t, std::vector<unsigned char>>> Serve(BlobPeer peer, const uint256& h, uint32_t offset,
                                                                         bool outside = false, uint64_t group = 0) EXCLUSIVE_LOCKS_REQUIRED(!m_mutex);

    std::vector<BlobStatus> Status() const EXCLUSIVE_LOCKS_REQUIRED(!m_mutex);
    BlobDisk Disk() EXCLUSIVE_LOCKS_REQUIRED(!m_mutex);
    size_t PeerCount() const EXCLUSIVE_LOCKS_REQUIRED(!m_mutex);

private:
    struct Download {
        uint32_t size{0};
        bool urgent{false}; // asked for by our own trainer (Fetch), e.g. for a check it must do: before everything else
        bool later{false}; // was BLOB_LATER: an update for it is wanted too, which goes first
        std::vector<unsigned char> buf;
        BlobPeer peer{-1};
        uint32_t asked{0}; // the end of what we asked this peer for; beyond buf.size() while parts are on their way
        uint32_t ahead{1}; // parts on their way at most, up to BLOB_MAX_AHEAD
        bool Awaiting() const { return peer >= 0 && asked > buf.size(); }
        std::chrono::steady_clock::time_point last{};
        std::chrono::steady_clock::time_point speed_since{}; // the current speed window, and what it brought
        uint64_t speed_bytes{0};
        std::set<BlobPeer> sources; // who sent what is in buf
        bool whole{false}; // parts from different peers gave a wrong file: take it from one peer only, to know whose it is
        std::set<BlobPeer> tried;
        std::chrono::steady_clock::time_point tried_since{};
        /** Times every connected peer said it doesn't have the file; asking again backs off (RETRY_AFTER << misses),
         *  so files nobody has yet don't keep the download slots from files someone does have. */
        int misses{0};
        std::chrono::steady_clock::time_point next_try{};
    };
    struct Own {
        std::set<uint64_t> requested;
        uint64_t served{0};
    };
    struct Served {
        std::chrono::steady_clock::time_point window{};
        uint64_t bytes{0};
    };

    void Reset(Download& d, bool tried, bool keep_data = false) EXCLUSIVE_LOCKS_REQUIRED(m_mutex);
    /** Whether n more bytes of h may go to this peer now (rate limits; own files always), counting them. */
    bool Admit(BlobPeer peer, const uint256& h, uint32_t n, bool outside, uint64_t group) EXCLUSIVE_LOCKS_REQUIRED(!m_mutex);
    /** m_wanted from m_wanted_raw: piece indexes we have expanded into their pieces; then start downloads. */
    void Refresh() EXCLUSIVE_LOCKS_REQUIRED(m_mutex);
    void Prune(const std::map<uint256, uint32_t>& wanted) EXCLUSIVE_LOCKS_REQUIRED(m_mutex);
    /** Free bytes on the store's disk (looked up at most every few seconds; unknown counts as plenty). */
    uint64_t FreeSpace() EXCLUSIVE_LOCKS_REQUIRED(m_mutex);
    /** Whether a new download of n bytes may start (reserved: bytes of downloads already moving). Our trainer's own
     *  needs (urgent) may pass -trainingmaxmb, never the free-space floor. Otherwise notes why and warns. */
    bool RoomFor(uint64_t n, bool urgent) EXCLUSIVE_LOCKS_REQUIRED(m_mutex);
    void Hold(const std::string& why) EXCLUSIVE_LOCKS_REQUIRED(m_mutex);
    bool OverLimits() EXCLUSIVE_LOCKS_REQUIRED(m_mutex);

    const fs::path m_dir;
    mutable Mutex m_mutex;
    std::map<uint256, Download> m_downloads GUARDED_BY(m_mutex);
    /** Every download that has a peer or part of its data is in here (entries that no longer do are dropped by
     *  NextRequest), so the few that are moving are found without walking the thousands that wait. */
    std::set<uint256> m_active GUARDED_BY(m_mutex);
    std::map<BlobPeer, std::chrono::steady_clock::time_point> m_idle_until GUARDED_BY(m_mutex); // peers we had nothing to ask
    std::map<BlobPeer, std::chrono::steady_clock::time_point> m_slow_until GUARDED_BY(m_mutex); // peers that sent too slowly
    std::chrono::steady_clock::time_point m_last_tidy GUARDED_BY(m_mutex){};
    std::map<uint256, uint32_t> m_wanted GUARDED_BY(m_mutex);
    std::map<uint256, uint32_t> m_wanted_raw GUARDED_BY(m_mutex); // as given to Update (with BLOB_PIECED flags)
    std::map<uint256, BlobTotal> m_totals GUARDED_BY(m_mutex);    // what each wanted index's pieces must add up to
    std::map<uint256, uint32_t> m_extra GUARDED_BY(m_mutex);      // asked for by Fetch
    std::map<uint256, std::chrono::steady_clock::time_point> m_later_since GUARDED_BY(m_mutex); // BLOB_LATER files: first wanted
    std::chrono::seconds m_keep_new{};                             // -trainingkeepnew
    std::set<BlobPeer> m_peers GUARDED_BY(m_mutex);
    std::map<BlobPeer, Served> m_served GUARDED_BY(m_mutex);
    std::map<uint256, Own> m_own GUARDED_BY(m_mutex); // files imported here (until pruned or the node restarts)
    uint64_t m_daily_limit{0}; // -trainingservemb, in bytes (0 = none)
    std::chrono::steady_clock::time_point m_day_start GUARDED_BY(m_mutex){};
    uint64_t m_day_bytes GUARDED_BY(m_mutex){0};
    std::chrono::steady_clock::time_point m_last_prune GUARDED_BY(m_mutex){};
    uint64_t m_max_bytes{0};                                       // -trainingmaxmb in bytes (0 = no cap)
    uint64_t m_min_free{0};                                        // -trainingminfreemb in bytes
    uint64_t m_disk_bytes GUARDED_BY(m_mutex){0};                  // training files on disk (recounted at every prune)
    uint64_t m_free_cache GUARDED_BY(m_mutex){0};
    std::chrono::steady_clock::time_point m_free_at GUARDED_BY(m_mutex){};
    std::string m_paused GUARDED_BY(m_mutex);                      // why a download was last held back
    std::chrono::steady_clock::time_point m_paused_at GUARDED_BY(m_mutex){};
    std::chrono::steady_clock::time_point m_warned GUARDED_BY(m_mutex){};
};

/** The node's file store (<datadir>/trainingfiles). */
BlobManager& Blobs();

/** SHA256 of bytes as a uint256 whose GetHex() is the usual hex digest. */
uint256 BlobHash(const unsigned char* data, size_t len);

} // namespace node

#endif // BITCOIN_NODE_BLOBS_H
