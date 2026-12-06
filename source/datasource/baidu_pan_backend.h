#pragma once

#include "i_content_backend.h"

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <future>
#include <map>
#include <memory>
#include <mutex>
#include <set>
#include <string>
#include <vector>

namespace datasource {

/// A single entry listed from a Baidu share (before transfer).
struct BaiduShareFile {
    std::string path;   // path inside the share (or file name)
    uint64_t size = 0;  // bytes (0 for directories)
    bool is_dir = false;
};

/// Content backend that turns a Baidu Pan share link into a set of direct
/// download URLs, then serves synchronous Range reads against them.
///
/// The HTTP pipeline is a C++ port of tools/baidu_pipeline.py:
///   verify(POST) -> share page (BDCLND only) -> PCS mkdir ->
///   share/transfer (BDUSS + BDCLND) -> api/list poll/recurse ->
///   pcs locatedownload (UA pan.baidu.com) -> direct URLs.
///
/// Reads are served from a bounded 4 MB block cache fed by up to
/// kPrefetchWindow concurrent prefetch workers. Direct URLs are picked round
/// robin per block with no per-URL lock: measured 2/3/4/8 concurrent range
/// requests on the SAME URL all return 206 (403 only appears at >= 8 MB
/// blocks), so serialising per URL used to cap throughput at the URL count.
///
/// Each direct URL owns a small pool of CURL easy handles that survive across
/// blocks, so a worker picking up the next block on the same host reuses the
/// already-open connection instead of paying a fresh TCP+TLS handshake. On PC
/// that alone moved sequential 8 x 4 MB from 2.85 MB/s to 17.88 MB/s; on the
/// Switch's ARM core the handshake is proportionally far more expensive, so
/// this is the main lever on download speed. Handles are bucketed per URL
/// because reuse only pays off on the same host.
///
/// Credentials are read from TSNX_BASE_DIR "/data/baidu_creds.json" and are
/// never written to logs or status.detail.
class BaiduPanBackend : public IContentBackend {
public:
    explicit BaiduPanBackend(const BackendConfig& cfg);

    bool open(const ContentRequest& request) override;
    bool prebuffer(std::int64_t offset, std::int64_t size) override;
    std::int64_t read(std::int64_t offset, void* buffer, std::int64_t size) override;
    BackendStatus status() const override;
    bool isAvailable() const override;
    void setCancelFlag(const std::atomic<bool>* flag) override;
    BackendType type() const override { return BackendType::BaiduPan; }
    void close() override;
    int downloadSpeedKBps() const override;
    ReadFailureKind lastReadFailure() const override;
    bool shouldFallbackOnReadFailure() const override;

    /// Reason the last open() failed, taken from status_.detail. The UI maps the
    /// "[baidu-login-expired]" marker to "please scan the QR code again" instead
    /// of the misleading generic "no peers / too slow" text.
    std::string lastOpenError() const override;

    /// True when `url` looks like https://pan.baidu.com/s/1<surl>.
    static bool isBaiduShareUrl(const std::string& url);

    /// Deterministic 40-hex-digit hash derived from the share URL, so callers
    /// that require a non-empty info hash can use it as a synthetic key.
    static std::string makeSyntheticHash(const std::string& share_url);

    /// Extract the ?pwd=... value from a share URL; empty string if absent.
    static std::string extractPwd(const std::string& url);

    /// Delete the whole transit folder "/NS游戏中转" (and everything inside it)
    /// on the drive. Used by Settings -> "clean transit files".
    /// Every file under that folder is a transient copy created by this app
    /// (each download makes its own TSNX_<ts>_<rnd> subfolder), never user data,
    /// so wiping the parent is safe.
    /// `removed` reports whether the drive actually deleted something; a
    /// missing folder counts as success with removed == false.
    /// Returns false on any error; `err` is credential-free.
    static bool cleanTransitDir(bool& removed, std::string& err);

    /// List a share's entries WITHOUT transferring/downloading anything.
    /// Only verify(POST) + share-page file_list parsing are performed.
    /// `err` receives a human-readable error (never contains credentials).
    static bool listShareFiles(const std::string& share_url,
                               std::vector<BaiduShareFile>& out_files,
                               std::string& err);

    // A file collected from the share after transfer. Public because the
    // file_list recursion helper (translation-unit local) fills this type.
    struct RemoteFile {
        std::string path;
        std::string name;
        uint64_t size = 0;
    };

private:
    // Block size is capped at 4 MB by the CDN: an 8 MB+ Range request answers
    // HTTP 403 even on a fresh URL, so do NOT raise this.
    static constexpr int64_t kBlockSize = 4 * 1024 * 1024;
    // Concurrent range fetches. Measured on this endpoint: 6 direct URLs, 4 MB
    // blocks, zero 403 while reusing the same URL concurrently, so the window is
    // NOT bounded by the URL count. On a PC 6 workers gave 13 MB/s, 8 gave
    // 25 MB/s, 16 gave 34 MB/s — but that ranking does NOT carry over to the
    // Switch. Raising this to 16 (commit 4326a55) was measured on hardware as a
    // regression: steady throughput fell from ~3.7 MB/s to ~0.8-1.5 MB/s, source
    // speed avg 3891 -> 1451 KB/s, and the UI dropped from 60 fps to 26 fps. The
    // Switch is CPU-bound on TLS handshakes and AES, so extra workers steal the
    // very CPU the installer thread and the UI need. Keep 8 until per-block
    // timing shows where the time actually goes.
    static constexpr size_t kPrefetchWindow = 8;

    BackendConfig cfg_;
    mutable std::mutex mutex_;
    BackendStatus status_;
    bool opened_ = false;

    std::vector<std::string> urls_;      // direct download URLs from locatedownload
    std::vector<RemoteFile> files_;      // files collected after transfer
    std::string target_path_;            // remote path of the selected file
    uint64_t total_size_ = 0;
    std::string bduss_;                  // kept in memory only, never logged
    std::string tmpdir_;                 // temp folder created on the drive
    void* curl_handle_ = nullptr;        // CURL* stored opaque (no curl header needed here)

    std::atomic<const std::atomic<bool>*> cancel_flag_{nullptr};
    ReadFailureKind last_failure_ = ReadFailureKind::None;
    mutable std::atomic<int> speed_kbps_{-1};

    // Network-throughput sampler. speed_kbps_ used to be computed from a
    // single read() call's wall time, which explodes whenever the block came
    // from cache_ (a 4 MB memcpy in microseconds reads as ~1 GB/s on the UI).
    // Instead only the bytes that actually arrived over HTTP are counted, and
    // they are diffed across a >= 0.5 s window.

    std::atomic<uint64_t> net_bytes_total_{0};
    mutable std::mutex speed_mutex_;
    mutable std::chrono::steady_clock::time_point speed_sample_at_{};
    mutable uint64_t speed_sample_bytes_ = 0;

    // Bounded prefetch window (guarded by mutex_ / cache_cv_).
    std::map<uint64_t, std::vector<char>> cache_;
    std::set<uint64_t> in_flight_;
    uint64_t next_prefetch_ = 0;
    std::vector<std::future<void>> prefetches_;
    std::condition_variable cache_cv_;
    std::atomic<bool> prefetch_stop_{false};

    // Pool of reusable CURL easy handles (stored opaque as void* so this header
    // needs no curl include), keyed by direct-URL index. Reuse only pays off when
    // a handle is handed the SAME host again, so handles are pinned per URL
    // instead of shared in one flat pool. Measured on PC, sequential 8 x 4 MB on
    // one direct URL: a fresh connection per block gives 2.85 MB/s, reusing one
    // handle gives 17.88 MB/s (6.3x) because every block otherwise pays a full
    // TLS handshake. That cost is far worse on the Switch's ARM core, so keeping
    // connections alive across blocks is the main lever on download speed.
    // Guarded by pool_mutex_; a worker that finds its bucket empty creates a new
    // handle.
    mutable std::mutex pool_mutex_;
    std::map<size_t, std::vector<void*>> handle_pool_;
    static constexpr size_t kHandlePoolMax = 3;

    bool isCancelled() const;

    /// Fetch one aligned 4 MB block over HTTP into `out` (retries included).
    bool fetchBlock(uint64_t block_index, std::vector<char>& out);

    /// Take a CURL easy handle for direct URL #url_index from the pool, or create
    /// one if that bucket is empty. Callers must hand it back with
    /// releaseHandle(), or destroy it with dropHandle() when the transfer failed
    /// at transport level and the connection is unusable.
    void* acquireHandle(size_t url_index);

    /// Return a healthy handle to its bucket; destroys it when the bucket is full.
    void releaseHandle(size_t url_index, void* handle);

    /// Destroy a handle whose connection is broken (no pool reuse).
    static void dropHandle(void* handle);

    /// Return a block from cache, fetching it synchronously if needed.
    bool ensureBlock(uint64_t block_index, std::vector<char>& out);

    /// Launch up to kPrefetchWindow async fetches starting at `from_block`.
    void schedulePrefetch(uint64_t from_block);

    /// Drop finished futures so the vector stays bounded.
    void reapPrefetches();

    /// Drop cached blocks strictly older than `keep_from_block`.
    void evictBefore(uint64_t keep_from_block);

    /// Recompute speed_kbps_ from the network byte counter over a >= 0.5 s window.
    void sampleSpeed() const;
};

} // namespace datasource
