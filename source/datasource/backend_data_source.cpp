#include "backend_data_source.h"

#include "baidu_pan_backend.h"
#include "../utils/log.h"

namespace datasource {

BackendDataSource::BackendDataSource(BackendType backend_type, const BackendConfig& cfg)
    : backend_type_(backend_type)
    , cfg_(cfg) {
    ensureBackend();
}

// The backend's close() is the ONLY thing that removes the transferred copy on
// the Baidu drive. Several call sites just drop their shared_ptr/unique_ptr
// without ever calling close(), so the destructor has to do it — otherwise
// every finished or cancelled download leaves a folder behind on the drive.
BackendDataSource::~BackendDataSource() {
    try {
        if (backend_) {
            backend_->close();
        }
    } catch (const std::exception& e) {
        util::logLine(std::string("backend-ds: destructor close failed: ") + e.what());
    } catch (...) {
        util::logLine("backend-ds: destructor close failed (unknown exception)");
    }
}

void BackendDataSource::setConfig(const BackendConfig& cfg) {
    cfg_ = cfg;
    // Close before dropping: reset() alone would leak the drive-side copy.
    if (backend_) {
        try {
            backend_->close();
        } catch (...) {
        }
    }
    backend_.reset();
    ensureBackend();
}

void BackendDataSource::setTorrentContext(const std::string& info_hash,
                                          const std::string& magnet_link,
                                          const std::string& torrent_file_path) {
    if (!info_hash.empty()) request_.info_hash = info_hash;
    if (!magnet_link.empty()) request_.magnet_link = magnet_link;
    if (!torrent_file_path.empty()) request_.torrent_file_path = torrent_file_path;
    // A Baidu share URL is not a magnet; route it to the Baidu backend
    // regardless of how this data source was originally constructed.
    baidu_mode_ = BaiduPanBackend::isBaiduShareUrl(request_.magnet_link);
}

void BackendDataSource::setSchedulerEnabled(bool enabled) {
    scheduler_enabled_ = enabled;
    request_.use_scheduler = enabled;
    if (backend_) {
        backend_->setSchedulerEnabled(enabled);
    }
}

bool BackendDataSource::open(const std::string& torrent_hash, int file_index) {
    ensureBackend();
    if (!backend_) {
        return false;
    }

    request_.file_index = file_index;
    request_.use_scheduler = scheduler_enabled_;
    if (!torrent_hash.empty()) {
        request_.info_hash = torrent_hash;
    }

    if (!backend_->open(request_)) {
        opened_ = false;
        return false;
    }

    const BackendStatus st = backend_->status();
    total_size_ = st.total_size;
    opened_ = true;
    return true;
}

size_t BackendDataSource::read(uint64_t offset, void* buf, size_t size) {
    if (!opened_ || !backend_ || buf == nullptr || size == 0) {
        return 0;
    }
    const std::int64_t got = backend_->read(static_cast<std::int64_t>(offset), buf, static_cast<std::int64_t>(size));
    if (got <= 0) {
        return 0;
    }
    const BackendStatus st = backend_->status();
    total_size_ = st.total_size;
    return static_cast<size_t>(got);
}

uint64_t BackendDataSource::totalSize() const {
    if (backend_) {
        return backend_->status().total_size;
    }
    return total_size_;
}

bool BackendDataSource::isAvailable() const {
    if (!backend_) {
        return false;
    }
    return backend_->isAvailable();
}

void BackendDataSource::notifyInstallInfoParsed(uint64_t offset, size_t size) {
    if (!backend_) {
        return;
    }
    if (!backend_->prebuffer(static_cast<std::int64_t>(offset), static_cast<std::int64_t>(size))) {
        util::logLine("backend-ds: prebuffer request rejected");
    }
}

void BackendDataSource::notifyStreamingComplete(bool success) {
    if (backend_) {
        backend_->notifyStreamingComplete(success);
    }
}

size_t BackendDataSource::streamPieceSize() const {
    if (!backend_) {
        return 0;
    }
    const int piece_size = backend_->pieceSize();
    return piece_size > 0 ? static_cast<size_t>(piece_size) : 0;
}

uint64_t BackendDataSource::streamTorrentOffset() const {
    if (!backend_) {
        return 0;
    }
    return backend_->fileOffsetInTorrent();
}

int BackendDataSource::downloadSpeedKBps() const {
    if (!backend_) {
        return -1;
    }
    return backend_->downloadSpeedKBps();
}

int BackendDataSource::livePeers() const {
    if (!backend_) {
        return -1;
    }
    return backend_->status().peers;
}

ReadFailureKind BackendDataSource::lastReadFailure() const {
    if (!backend_) {
        return ReadFailureKind::None;
    }
    return backend_->lastReadFailure();
}

bool BackendDataSource::shouldFallbackOnReadFailure() const {
    if (!backend_) {
        return false;
    }
    return backend_->shouldFallbackOnReadFailure();
}

std::string BackendDataSource::lastOpenError() const {
    if (!backend_) {
        return std::string();
    }
    return backend_->lastOpenError();
}

SourceType BackendDataSource::type() const {
    return backend_type_ == BackendType::ExternalTorrServer
               ? SourceType::Remote
               : SourceType::LocalInternal;
}

void BackendDataSource::close() {
    if (backend_) {
        backend_->close();
    }
    opened_ = false;
}

void BackendDataSource::ensureBackend() {
    if (backend_ && baidu_mode_ == (backend_->type() == BackendType::BaiduPan)) {
        return;
    }
    backend_.reset();
    if (baidu_mode_) {
        backend_ = create_backend(BackendType::BaiduPan, cfg_);
        util::logLine("ds: switched to Baidu Pan backend");
    } else {
        backend_ = create_backend(backend_type_, cfg_);
    }
}

} // namespace datasource
