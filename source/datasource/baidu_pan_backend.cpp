#include "baidu_pan_backend.h"
#include "../utils/log.h"
#include "../utils/app_paths.h"

#include <borealis/extern/nlohmann/json.hpp>

#include <algorithm>
#include <chrono>
#include <cctype>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iterator>
#include <map>
#include <memory>
#include <mutex>
#include <random>
#include <sstream>
#include <string>
#include <thread>
#include <utility>
#include <vector>

#if __has_include(<curl/curl.h>)
#define TSNX_BAIDU_HAVE_CURL 1
#include <curl/curl.h>
#else
#define TSNX_BAIDU_HAVE_CURL 0
#endif

namespace datasource {
namespace {

using json = nlohmann::json;
using Params = std::vector<std::pair<std::string, std::string>>;

// ---------------------------------------------------------------- constants
// Verbatim from tools/baidu_pipeline.py — keep every value in sync.
const char* const BROWSER_UA =
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36";
const char* const LOCATE_UA = "pan.baidu.com";
const char* const DL_UA =
    "netdisk;P2SP;3.0.0.8;netdisk;11.12.3;ANG-AN00;android-android;10.0;"
    "JSbridge4.4.0;jointBridge;1.1.0;";
const char* const DEV = "34BC1A38C787A4453CC5FEA538429213|0";

// Every transferred copy lives under this single folder so leftovers can be
// found and wiped in one place (Settings -> 一键清理中转文件). Non-ASCII paths
// were verified end-to-end on 2026-12-06: PCS mkdir/transfer/list/
// locatedownload/delete all handle "/NS游戏中转" correctly.
const char* const TRANSIT_DIR = "/NS游戏中转";

std::string lowerCopy(std::string s) {
    std::transform(s.begin(), s.end(), s.begin(), [](unsigned char c) {
        return static_cast<char>(std::tolower(c));
    });
    return s;
}

std::string trimCopy(std::string s) {
    size_t b = 0;
    while (b < s.size() && std::isspace(static_cast<unsigned char>(s[b]))) ++b;
    size_t e = s.size();
    while (e > b && std::isspace(static_cast<unsigned char>(s[e - 1]))) --e;
    return s.substr(b, e - b);
}

// urllib.parse.urlencode equivalent (quote_plus, safe=''): unreserved stay,
// space becomes '+', everything else becomes %XX with uppercase hex.
std::string urlEncode(const std::string& value) {
    static const char* HEX = "0123456789ABCDEF";
    std::string out;
    out.reserve(value.size());
    for (unsigned char c : value) {
        if ((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') ||
            (c >= '0' && c <= '9') || c == '-' || c == '_' || c == '.' || c == '~') {
            out.push_back(static_cast<char>(c));
        } else if (c == ' ') {
            out.push_back('+');
        } else {
            out.push_back('%');
            out.push_back(HEX[c >> 4]);
            out.push_back(HEX[c & 0xF]);
        }
    }
    return out;
}

std::string buildQuery(const Params& params) {
    std::string q;
    for (size_t i = 0; i < params.size(); ++i) {
        if (i) q.push_back('&');
        q += urlEncode(params[i].first);
        q.push_back('=');
        q += urlEncode(params[i].second);
    }
    return q;
}

std::string appendParams(const std::string& url, const Params& params) {
    if (params.empty()) return url;
    const std::string q = buildQuery(params);
    if (q.empty()) return url;
    return url + (url.find('?') == std::string::npos ? "?" : "&") + q;
}

int64_t nowMillis() {
    return std::chrono::duration_cast<std::chrono::milliseconds>(
               std::chrono::system_clock::now().time_since_epoch())
        .count();
}

int64_t nowSeconds() {
    return std::chrono::duration_cast<std::chrono::seconds>(
               std::chrono::system_clock::now().time_since_epoch())
        .count();
}

std::string randomHex(size_t bytes) {
    static const char* HEX = "0123456789abcdef";
    std::random_device rd;
    std::string out;
    out.reserve(bytes * 2);
    for (size_t i = 0; i < bytes; ++i) {
        const unsigned int b = rd() & 0xFFu;
        out.push_back(HEX[b >> 4]);
        out.push_back(HEX[b & 0xF]);
    }
    return out;
}

// ---------------------------------------------------------------- SHA-1
// Compact SHA-1 for makeSyntheticHash (deterministic 40-hex digest).
struct Sha1 {
    uint32_t h[5] = {0x67452301u, 0xEFCDAB89u, 0x98BADCFEu, 0x10325476u, 0xC3D2E1F0u};
    uint8_t block[64] = {0};
    size_t blockLen = 0;
    uint64_t total = 0;

    static uint32_t rotl(uint32_t v, int n) { return (v << n) | (v >> (32 - n)); }

    void transform() {
        uint32_t w[80];
        for (int i = 0; i < 16; ++i) {
            w[i] = (uint32_t(block[i * 4]) << 24) | (uint32_t(block[i * 4 + 1]) << 16) |
                   (uint32_t(block[i * 4 + 2]) << 8) | uint32_t(block[i * 4 + 3]);
        }
        for (int i = 16; i < 80; ++i) {
            w[i] = rotl(w[i - 3] ^ w[i - 8] ^ w[i - 14] ^ w[i - 16], 1);
        }
        uint32_t a = h[0], b = h[1], c = h[2], d = h[3], e = h[4];
        for (int i = 0; i < 80; ++i) {
            uint32_t f, k;
            if (i < 20) { f = (b & c) | ((~b) & d); k = 0x5A827999u; }
            else if (i < 40) { f = b ^ c ^ d; k = 0x6ED9EBA1u; }
            else if (i < 60) { f = (b & c) | (b & d) | (c & d); k = 0x8F1BBCDCu; }
            else { f = b ^ c ^ d; k = 0xCA62C1D6u; }
            const uint32_t temp = rotl(a, 5) + f + e + k + w[i];
            e = d; d = c; c = rotl(b, 30); b = a; a = temp;
        }
        h[0] += a; h[1] += b; h[2] += c; h[3] += d; h[4] += e;
    }

    void update(const std::string& data) {
        for (unsigned char c : data) {
            block[blockLen++] = c;
            ++total;
            if (blockLen == 64) { transform(); blockLen = 0; }
        }
    }

    std::string hex() {
        const uint64_t bitLen = total * 8;
        block[blockLen++] = 0x80;
        if (blockLen > 56) {
            while (blockLen < 64) block[blockLen++] = 0;
            transform();
            blockLen = 0;
        }
        while (blockLen < 56) block[blockLen++] = 0;
        for (int i = 7; i >= 0; --i) block[blockLen++] = uint8_t(bitLen >> (i * 8));
        transform();
        static const char* HEX = "0123456789abcdef";
        std::string out;
        out.reserve(40);
        for (uint32_t v : h) {
            for (int i = 3; i >= 0; --i) {
                const uint8_t byte = uint8_t(v >> (i * 8));
                out.push_back(HEX[byte >> 4]);
                out.push_back(HEX[byte & 0xF]);
            }
        }
        return out;
    }
};

std::string sha1Hex(const std::string& s) {
    Sha1 sha;
    sha.update(s);
    return sha.hex();
}

// ---------------------------------------------------------------- URL helpers
std::string surlFrom(const std::string& url) {
    const std::string key = "pan.baidu.com/s/1";
    const size_t p = url.find(key);
    if (p == std::string::npos) return "";
    size_t i = p + key.size();
    const size_t start = i;
    while (i < url.size()) {
        const unsigned char c = static_cast<unsigned char>(url[i]);
        if (std::isalnum(c) || c == '_' || c == '-') { ++i; continue; }
        break;
    }
    return (i > start) ? url.substr(start, i - start) : "";
}

std::string digitsAfter(const std::string& hay, const std::string& key) {
    const size_t p = hay.find(key);
    if (p == std::string::npos) return "";
    size_t i = p + key.size();
    const size_t start = i;
    while (i < hay.size() && std::isdigit(static_cast<unsigned char>(hay[i]))) ++i;
    return (i > start) ? hay.substr(start, i - start) : "";
}

// Port of parse_file_list(): find 'file_list":[' then bracket-match.
std::string extractFileListJson(const std::string& html) {
    const std::string needle = "file_list\":[";
    const size_t start = html.find(needle);
    if (start == std::string::npos) return "";
    const size_t s = start + (needle.size() - 1);  // point at '['
    int level = 0;
    for (size_t i = s; i < html.size(); ++i) {
        if (html[i] == '[') ++level;
        else if (html[i] == ']') {
            --level;
            if (level == 0) return html.substr(s, i - s + 1);
        }
    }
    return "";
}

// ---------------------------------------------------------------- credentials
bool loadBaiduCreds(std::map<std::string, std::string>& cookies,
                    std::string& bduss, std::string& err) {
    const std::string path = std::string(TSNX_BASE_DIR) + "/data/baidu_creds.json";
    std::ifstream in(path, std::ios::binary);
    if (!in) {
        err = "cannot open credential file: " + path;
        return false;
    }
    const std::string text((std::istreambuf_iterator<char>(in)), std::istreambuf_iterator<char>());
    json d;
    try {
        d = json::parse(text);
    } catch (const std::exception&) {
        err = "credential file is not valid JSON";
        return false;
    }
    if (!d.is_object()) {
        err = "credential file root is not an object";
        return false;
    }
    const json jar = d.value("cookies", json::object());
    const char* keys[] = {"BDUSS", "STOKEN", "PTOKEN", "BAIDUID"};
    for (const char* key : keys) {
        std::string v;
        if (jar.is_object() && jar.contains(key) && jar[key].is_string()) v = jar[key].get<std::string>();
        if (v.empty()) {
            const std::string lower = lowerCopy(key);
            if (d.contains(lower) && d[lower].is_string()) v = d[lower].get<std::string>();
        }
        if (v.empty() && d.contains(key) && d[key].is_string()) v = d[key].get<std::string>();
        if (!v.empty()) cookies[key] = v;
    }
    const auto it = cookies.find("BDUSS");
    bduss = (it != cookies.end()) ? it->second : std::string();
    if (bduss.empty()) {
        err = "credential file has no BDUSS";
        return false;
    }
    return true;
}

// ---------------------------------------------------------------- HTTP client
struct HttpResponse {
    std::string body;
    long httpCode = 0;
    bool is206 = false;
    std::string contentRange;
};

#if TSNX_BAIDU_HAVE_CURL
struct CurlRespCtx {
    std::string body;
    long httpCode = 0;
    bool is206 = false;
    std::string contentRange;
    std::map<std::string, std::string> absorbed;
};

static size_t baiduWriteCb(void* ptr, size_t size, size_t nmemb, void* userdata) {
    auto* ctx = static_cast<CurlRespCtx*>(userdata);
    const size_t n = size * nmemb;
    ctx->body.append(static_cast<const char*>(ptr), n);
    return n;
}

static size_t baiduHeaderCb(void* ptr, size_t size, size_t nmemb, void* userdata) {
    auto* ctx = static_cast<CurlRespCtx*>(userdata);
    std::string line(static_cast<const char*>(ptr), size * nmemb);
    while (!line.empty() && (line.back() == '\r' || line.back() == '\n')) line.pop_back();
    const std::string low = lowerCopy(line);

    if (low.rfind("http/", 0) == 0) {
        std::istringstream iss(line);
        std::string proto;
        long code = 0;
        if (iss >> proto >> code) ctx->httpCode = code;
    }
    if (low.rfind("set-cookie:", 0) == 0) {
        std::string pair = trimCopy(line.substr(11));
        const size_t semi = pair.find(';');
        if (semi != std::string::npos) pair = pair.substr(0, semi);
        pair = trimCopy(pair);
        const size_t eq = pair.find('=');
        if (eq != std::string::npos) {
            const std::string k = trimCopy(pair.substr(0, eq));
            const std::string v = trimCopy(pair.substr(eq + 1));
            if (!k.empty()) ctx->absorbed[k] = v;
        }
    }
    if (low.rfind("content-range:", 0) == 0) {
        ctx->contentRange = trimCopy(line.substr(std::string("content-range:").size()));
    }
    if (ctx->httpCode == 206) ctx->is206 = true;
    return size * nmemb;
}

static int baiduXferInfoCb(void* clientp, curl_off_t, curl_off_t, curl_off_t, curl_off_t) {
    if (g_appExiting.load()) return 1;
    if (clientp) {
        auto* flag = static_cast<const std::atomic<bool>*>(clientp);
        if (flag->load()) return 1;
    }
    return 0;
}

class BaiduHttp {
public:
    explicit BaiduHttp(CURL* curl) : curl_(curl) {}

    std::map<std::string, std::string> cookies;

    // request(): GET when form==nullptr, otherwise application/x-www-form-urlencoded POST.
    // cookieOverride empty => send whole jar; otherwise send the exact string.
    bool request(const std::string& url,
                 const Params& params,
                 const Params* form,
                 const std::string& ua,
                 const std::string& cookieOverride,
                 const Params& extraHeaders,
                 int timeoutSec,
                 const std::atomic<bool>* cancel,
                 HttpResponse& out,
                 std::string& err,
                 bool acceptHttpError = false) {
        if (!curl_) { err = "libcurl handle unavailable"; return false; }
        const std::string full = appendParams(url, params);

        std::string body;
        if (form) body = buildQuery(*form);

        std::string cookieHeader = cookieOverride;
        if (cookieHeader.empty()) {
            for (const auto& kv : cookies) {
                if (!cookieHeader.empty()) cookieHeader += "; ";
                cookieHeader += kv.first + "=" + kv.second;
            }
        }

        curl_slist* headers = nullptr;
        const std::string uaHdr = "User-Agent: " + ua;
        const std::string cookieHdr = "Cookie: " + cookieHeader;
        headers = curl_slist_append(headers, uaHdr.c_str());
        headers = curl_slist_append(headers, cookieHdr.c_str());
        headers = curl_slist_append(headers, "Accept-Encoding: identity");
        headers = curl_slist_append(headers, "Referer: https://pan.baidu.com/disk/home");
        for (const auto& h : extraHeaders) {
            headers = curl_slist_append(headers, (h.first + ": " + h.second).c_str());
        }
        if (form) headers = curl_slist_append(headers, "Content-Type: application/x-www-form-urlencoded");

        CurlRespCtx ctx;
        curl_easy_reset(curl_);
        curl_easy_setopt(curl_, CURLOPT_URL, full.c_str());
        curl_easy_setopt(curl_, CURLOPT_HTTPHEADER, headers);
        curl_easy_setopt(curl_, CURLOPT_WRITEFUNCTION, baiduWriteCb);
        curl_easy_setopt(curl_, CURLOPT_WRITEDATA, &ctx);
        curl_easy_setopt(curl_, CURLOPT_HEADERFUNCTION, baiduHeaderCb);
        curl_easy_setopt(curl_, CURLOPT_HEADERDATA, &ctx);
        curl_easy_setopt(curl_, CURLOPT_FOLLOWLOCATION, 1L);
        curl_easy_setopt(curl_, CURLOPT_TIMEOUT, static_cast<long>(timeoutSec));
        curl_easy_setopt(curl_, CURLOPT_CONNECTTIMEOUT, static_cast<long>(std::min(timeoutSec, 10)));
        curl_easy_setopt(curl_, CURLOPT_NOSIGNAL, 1L);
        curl_easy_setopt(curl_, CURLOPT_HTTP_CONTENT_DECODING, 0L);
        curl_easy_setopt(curl_, CURLOPT_BUFFERSIZE, 256L * 1024L);
        curl_easy_setopt(curl_, CURLOPT_TCP_NODELAY, 1L);
        curl_easy_setopt(curl_, CURLOPT_SSL_VERIFYPEER, 0L);
        curl_easy_setopt(curl_, CURLOPT_SSL_VERIFYHOST, 0L);
        curl_easy_setopt(curl_, CURLOPT_NOPROGRESS, 0L);
        curl_easy_setopt(curl_, CURLOPT_XFERINFOFUNCTION, baiduXferInfoCb);
        curl_easy_setopt(curl_, CURLOPT_XFERINFODATA, const_cast<void*>(static_cast<const void*>(cancel)));
        if (form) {
            curl_easy_setopt(curl_, CURLOPT_POST, 1L);
            curl_easy_setopt(curl_, CURLOPT_POSTFIELDS, body.c_str());
            curl_easy_setopt(curl_, CURLOPT_POSTFIELDSIZE, static_cast<long>(body.size()));
        }

        CURLcode res = curl_easy_perform(curl_);
        if (res == CURLE_ABORTED_BY_CALLBACK || (cancel && cancel->load()) || g_appExiting.load()) {
            curl_slist_free_all(headers);
            err = "cancelled";
            return false;
        }
        if (res != CURLE_OK) {
            curl_slist_free_all(headers);
            err = std::string("HTTP request failed: ") + curl_easy_strerror(res);
            return false;
        }
        for (const auto& kv : ctx.absorbed) cookies[kv.first] = kv.second;
        curl_slist_free_all(headers);

        out.body = std::move(ctx.body);
        out.httpCode = ctx.httpCode;
        out.is206 = ctx.is206;
        out.contentRange = std::move(ctx.contentRange);
        if (out.httpCode >= 400) {
            err = "HTTP " + std::to_string(out.httpCode);
            return acceptHttpError;
        }
        return true;
    }

    // acceptHttpError: keep parsing the JSON body even when the status is 4xx.
    // PCS answers "already exists" / "does not exist" with HTTP 400/404 plus an
    // {"error_code": 31061|31066} body, which the callers below must inspect
    // instead of treating it as a transport failure.
    // httpCodeOut (optional) receives the status even when the body is not JSON:
    // PCS replies to an expired BDUSS with HTTP 401 and the plain-text body
    // "unknow errno:check pass error", which is exactly the case the callers
    // need to recognise as "please scan the QR code again".
    bool jsonRequest(const std::string& url, const Params& params, const Params* form,
                     const std::string& ua, const std::string& cookieOverride,
                     const Params& extraHeaders, int timeoutSec,
                     const std::atomic<bool>* cancel, json& out, std::string& err,
                     bool acceptHttpError = false, long* httpCodeOut = nullptr) {
        HttpResponse resp;
        const bool ok = request(url, params, form, ua, cookieOverride, extraHeaders,
                                timeoutSec, cancel, resp, err, acceptHttpError);
        if (httpCodeOut) *httpCodeOut = resp.httpCode;
        if (!ok) return false;
        try {
            out = json::parse(resp.body);
        } catch (const std::exception&) {
            err = "endpoint returned non-JSON";
            return false;
        }
        return true;
    }

private:
    CURL* curl_ = nullptr;
};

static json::array_t fsIdList(const json& fileList) {
    json::array_t ids = json::array();
    if (fileList.is_array()) {
        for (const auto& f : fileList) {
            if (f.contains("fs_id")) ids.push_back(f["fs_id"]);
        }
    }
    return ids;
}

static int jsonErrno(const json& j) {
    if (!j.is_object() || !j.contains("errno")) return 0;
    const auto& e = j["errno"];
    if (e.is_number_integer()) return e.get<int>();
    if (e.is_string()) return std::atoi(e.get<std::string>().c_str());
    return 0;
}

// PCS (pcs.baidu.com/rest/2.0/pcs/file) does NOT answer with errno: expected
// conditions come back as HTTP 400/404 plus {"error_code": 31061|31066, ...}.
// Verified against a real account on 2026-12-06:
//   mkdir on an existing folder -> HTTP 400, error_code 31061 "file already exists"
//   delete on a missing folder  -> HTTP 404, error_code 31066 "file does not exist"
// Callers must therefore pass acceptHttpError=true and inspect this field.
static int jsonErrorCode(const json& j) {
    if (!j.is_object() || !j.contains("error_code")) return 0;
    const auto& e = j["error_code"];
    if (e.is_number_integer()) return e.get<int>();
    if (e.is_string()) return std::atoi(e.get<std::string>().c_str());
    return 0;
}

static bool jsonPcsOk(const json& j) {
    // Either transport shape: errno 0 / no errno at all, or PCS error_code 0.
    if (j.is_object() && j.contains("error_code")) return jsonErrorCode(j) == 0;
    return jsonErrno(j) == 0;
}

// Marker prefix used in status_.detail / error strings so the UI layer can
// recognise an expired login without having to parse Baidu's own error shapes.
// Baidu reports a dead session in three different ways depending on the
// endpoint (all measured on a real account):
//   share/transfer -> {"errno": -6, "show_msg": "账户已过期，重新登陆"}
//   PCS mkdir      -> HTTP 401 with the plain-text body "unknow errno:check pass error"
//   PCS delete     -> HTTP 401, same body
// Without this marker the user sees the generic "no peers / too slow" text,
// which is what made an expired session look like a network problem.
static const char* const kAuthExpiredMarker = "[baidu-login-expired]";

/// True when a response indicates the BDUSS session is no longer valid.
static bool isAuthExpired(long httpCode, const json& j, const std::string& err) {
    if (httpCode == 401) return true;
    if (jsonErrno(j) == -6) return true;
    // PCS 401 body is not JSON, so request() reports it through `err`.
    if (err.find("HTTP 401") != std::string::npos) return true;
    if (err.find("check pass error") != std::string::npos) return true;
    return false;
}

// ---------------------------------------------------------------- remote dir removal
// Deletes one directory on the drive through PCS method=delete (app_id=266719,
// BDUSS only — bdstoken is unobtainable in this environment).
//
// Runs on its OWN curl handle, never the backend's shared one: open() may still
// be executing on another thread and can curl_easy_cleanup() that handle at any
// moment, and a close() racing open() would otherwise be a use-after-free.
// `removed` is optional; the function never throws (it is called from worker
// threads where an escaping exception means std::terminate).
static bool pcsDeleteDir(const std::string& bduss, const std::string& dir,
                         int timeoutSec, bool* removed, std::string* detail) {
    if (removed) *removed = false;
    if (bduss.empty() || dir.empty()) return false;
    CURL* raw = curl_easy_init();
    if (!raw) {
        if (detail) *detail = "cannot init libcurl";
        return false;
    }
    struct CurlGuard {
        CURL* c;
        ~CurlGuard() { if (c) curl_easy_cleanup(c); }
    } guard{raw};
    try {
        BaiduHttp http(raw);
        http.cookies["BDUSS"] = bduss;
        const Params form = {{"path", dir}};
        bool ok = false;
        bool missing = false;
        std::string err;
        for (int attempt = 0; attempt < 3 && !ok && !missing; ++attempt) {
            json deleted;
            err.clear();
            // acceptHttpError=true: a missing folder answers HTTP 404 with
            // error_code 31066 and MUST still be parsed, otherwise every
            // "nothing to clean" run looks like a transport failure.
            if (!http.jsonRequest("https://pcs.baidu.com/rest/2.0/pcs/file",
                                  {{"app_id", "266719"}, {"method", "delete"}}, &form,
                                  DL_UA, "BDUSS=" + bduss, {}, timeoutSec,
                                  nullptr, deleted, err, true)) {
                util::logLine("baidu_pan: delete " + dir + " attempt " +
                              std::to_string(attempt + 1) + " transport failed: " + err);
            } else if (jsonPcsOk(deleted)) {
                ok = true;
            } else if (jsonErrorCode(deleted) == 31066) {
                missing = true;  // nothing to delete; not an error, do not retry
                err = "error_code=31066 file does not exist";
            } else {
                err = "errno=" + std::to_string(jsonErrno(deleted)) +
                      " error_code=" + std::to_string(jsonErrorCode(deleted));
                util::logLine("baidu_pan: delete " + dir + " attempt " +
                              std::to_string(attempt + 1) + " failed: " + err);
            }
            if (!ok && !missing && attempt + 1 < 3) {
                std::this_thread::sleep_for(std::chrono::milliseconds(400));
            }
        }
        if (removed) *removed = ok;
        if (!ok && detail) {
            *detail = missing ? "error_code=31066" : (err.empty() ? "delete failed" : err);
        }
        return ok;
    } catch (const std::exception& e) {
        if (detail) *detail = std::string("delete exception: ") + e.what();
        util::logLine("baidu_pan: pcsDeleteDir exception: " + std::string(e.what()));
        return false;
    } catch (...) {
        if (detail) *detail = "delete unknown exception";
        return false;
    }
}

} // namespace

// ================================================================= cleanTransitDir
// Wipes the whole /NS游戏中转 folder on the drive. Everything under it is a
// transient copy created by this app (each download makes its own TSNX_<ts>_<rnd>
// subfolder), so deleting the parent recursively is safe and never touches
// user data. A missing folder counts as success: nothing to clean.
// Never throws — called from brls::async worker threads where an escaping
// exception means std::terminate.
bool BaiduPanBackend::cleanTransitDir(bool& removed, std::string& err) {
    removed = false;
#if TSNX_BAIDU_HAVE_CURL
    try {
        std::map<std::string, std::string> creds;
        std::string bduss;
        std::string credErr;
        if (!loadBaiduCreds(creds, bduss, credErr)) {
            err = credErr;
            return false;
        }
        bool ok = false;
        std::string detail;
        if (pcsDeleteDir(bduss, TRANSIT_DIR, 60, &ok, &detail)) {
            removed = true;
            util::logLine("baidu_pan: cleanTransitDir removed " + std::string(TRANSIT_DIR));
            return true;
        }
        // PCS answers a missing folder with HTTP 404 error_code 31066 (older
        // builds also saw errno -8/-6). Report success so the button does not
        // look broken when there is simply nothing to clean.
        if (detail.find("31066") != std::string::npos ||
            detail.find("errno=-8") != std::string::npos ||
            detail.find("errno=-6") != std::string::npos) {
            removed = false;
            util::logLine("baidu_pan: cleanTransitDir found nothing to remove");
            return true;
        }
        err = detail;
        return false;
    } catch (const std::exception& e) {
        err = std::string("cleanTransitDir exception: ") + e.what();
        return false;
    } catch (...) {
        err = "cleanTransitDir unknown exception";
        return false;
    }
#else
    err = "built without libcurl";
    return false;
#endif
}

namespace {

// 百度分享页 / api/list 返回的 size、isdir 字段有时是数字、有时是字符串。
// nlohmann 的 json::value<T>(key, 默认值) 严格要求字段类型与默认值一致，
// 字段是数字而默认值是字符串时会抛 type_error；该异常若逃逸到 brls::async
// 工作线程会直接 std::terminate（表现为「由于发生错误，软件已关闭」）。
// 以下 helper 做类型无关读取，彻底消除这类崩溃。
static std::string jsonStr(const json& j, const char* key, const std::string& def = "") {
    if (!j.is_object()) return def;
    const auto it = j.find(key);
    if (it == j.end() || it->is_null()) return def;
    if (it->is_string()) return it->get<std::string>();
    if (it->is_boolean()) return it->get<bool>() ? "1" : "0";
    if (it->is_number()) return it->dump();
    return def;
}
static bool jsonIsDir(const json& j, const char* key = "isdir") {
    const std::string s = jsonStr(j, key, "0");
    return s == "1" || s == "true";
}
static uint64_t jsonSize(const json& j, const char* key = "size") {
    const std::string s = jsonStr(j, key, "0");
    return static_cast<uint64_t>(std::strtoull(s.c_str(), nullptr, 10));
}

// recursive api/list walker (Port of list_tree()).
static bool listTree(BaiduHttp& http, const std::string& dir, int depth,
                     std::vector<BaiduPanBackend::RemoteFile>& out, std::string& err,
                     const std::atomic<bool>* cancel) {
    if (depth > 8) return true;
    json listing;
    Params base = {{"channel", "chunlei"}, {"web", "1"}, {"clienttype", "0"}};
    base.push_back({"dir", dir});
    base.push_back({"order", "name"});
    base.push_back({"start", "0"});
    base.push_back({"num", "1000"});
    if (!http.jsonRequest("https://pan.baidu.com/api/list", base, nullptr,
                          BROWSER_UA, "", {}, 45, cancel, listing, err)) return false;
    const int e = jsonErrno(listing);
    if (e != 0) {
        err = "api/list errno=" + std::to_string(e);
        return false;
    }
    if (!listing.contains("list") || !listing["list"].is_array()) return true;
    for (const auto& entry : listing["list"]) {
        if (cancel && cancel->load()) return false;
        const std::string path = jsonStr(entry, "path");
        if (jsonIsDir(entry)) {
            if (!listTree(http, path, depth + 1, out, err, cancel)) return false;
        } else {
            BaiduPanBackend::RemoteFile f;
            f.path = path;
            f.name = jsonStr(entry, "server_filename");
            f.size = jsonSize(entry);
            out.push_back(std::move(f));
        }
    }
    return true;
}

// Recursively list a directory INSIDE A SHARE via share/list.
// api/list only lists the caller's OWN drive and returns errno=-9 on a
// share-internal path (that was the "api/list errno=-9" preview crash).
// Verified against a live share: params must carry shareid + uk (share_uk)
// + dir; cookie is BDCLND only. Entries' `path` can be fed back as `dir` for
// the next level, so this recurses correctly.
static bool shareListTree(BaiduHttp& http, const std::string& dir,
                          const std::string& shareid, const std::string& shareUk,
                          const std::string& bdclnd, int depth,
                          std::vector<BaiduPanBackend::RemoteFile>& out,
                          std::string& err, const std::atomic<bool>* cancel) {
    if (depth > 8) return true;
    Params p = {{"showempty", "0"}, {"num", "10000"}, {"channel", "chunlei"},
                {"web", "1"}, {"app_id", "250528"}, {"clienttype", "0"},
                {"dir", dir}, {"logid", ""}, {"shareid", shareid},
                {"uk", shareUk}, {"page", "1"}};
    json listing;
    if (!http.jsonRequest("https://pan.baidu.com/share/list", p, nullptr,
                          BROWSER_UA, "BDCLND=" + bdclnd, {}, 45, cancel,
                          listing, err)) return false;
    const int e = jsonErrno(listing);
    if (e != 0) {
        err = "share/list errno=" + std::to_string(e);
        return false;
    }
    if (!listing.contains("list") || !listing["list"].is_array()) return true;
    for (const auto& entry : listing["list"]) {
        if (cancel && cancel->load()) return false;
        const std::string path = jsonStr(entry, "path");
        if (jsonIsDir(entry)) {
            if (!shareListTree(http, path, shareid, shareUk, bdclnd, depth + 1,
                               out, err, cancel)) return false;
        } else {
            BaiduPanBackend::RemoteFile f;
            f.path = path;
            f.name = jsonStr(entry, "server_filename");
            f.size = jsonSize(entry);
            out.push_back(std::move(f));
        }
    }
    return true;
}

// Range read of an arbitrary [start,end] block; used by fetchBlock().
// `handle` is an opaque CURL* that stays alive across blocks so the connection
// (and therefore the TLS session) can be reused; see BaiduPanBackend's pool.
struct BlockFetchResult {
    bool ok = false;
    std::vector<char> data;
    std::string err;
    ReadFailureKind failure = ReadFailureKind::Other;
    // Per-phase wall time of the winning attempt, in milliseconds. Lets the log
    // separate "TCP+TLS setup" from "waiting for the first byte" from "body
    // transfer", which is the only way to tell whether the Switch is CPU-bound
    // on handshakes or simply waiting on the CDN.
    long connect_ms = 0;   // CURLINFO_CONNECT_TIME_T   (TCP established)
    long tls_ms = 0;       // CURLINFO_APPCONNECT_TIME_T (TLS established)
    long ttfb_ms = 0;      // CURLINFO_STARTTRANSFER_TIME_T (first body byte)
    long total_ms = 0;     // full curl_easy_perform wall time
    int attempts = 0;      // how many attempts this block actually burned
    long http_code = 0;    // status of the final attempt, for failure diagnosis
    // True when the last attempt failed at transport level, so the pooled handle
    // must be destroyed rather than reused.
    bool connection_broken = false;
};

static BlockFetchResult downloadRange(void* handle,
                                      const std::string& url,
                                      uint64_t start, uint64_t end,
                                      int retryCount, int timeoutSec,
                                      const std::atomic<bool>* cancel) {
    BlockFetchResult result;
    if (retryCount < 1) retryCount = 1;
    if (!handle) {
        result.err = "null curl handle";
        return result;
    }
    CURL* curl = static_cast<CURL*>(handle);
    const std::string expectedRange = "bytes=" + std::to_string(start) + "-" + std::to_string(end);
    // HTTP 206 response header uses "bytes <start>-<end>/<total>" (space, no '=',
    // trailing '/total'), which is a different format from the Range request value.
    const std::string expectedContentRange = "bytes " + std::to_string(start) + "-" + std::to_string(end) + "/";

    for (int attempt = 0; attempt < retryCount; ++attempt) {
        if ((cancel && cancel->load()) || g_appExiting.load()) {
            result.failure = ReadFailureKind::None;
            return result;
        }

        // Reset the options but keep the connection alive: this is what makes
        // the next block resume instead of paying a fresh TLS handshake.
        curl_easy_reset(curl);
        // Cleared per attempt: an earlier broken attempt must not make us throw
        // away a handle whose later attempt succeeded.
        result.connection_broken = false;

        const std::string rangeHdr = "Range: " + expectedRange;
        curl_slist* headers = nullptr;
        headers = curl_slist_append(headers, rangeHdr.c_str());
        headers = curl_slist_append(headers, (std::string("User-Agent: ") + DL_UA).c_str());
        headers = curl_slist_append(headers, "Accept-Encoding: identity");
        headers = curl_slist_append(headers, "Connection: keep-alive");

        struct LocalCtx {
            std::vector<char>* out;
            bool overflow = false;
        } ctx{&result.data};
        ctx.out->clear();

        struct RangeCtx {
            bool got206 = false;
            std::string contentRange;
        } rc;

        auto writeCb = [](void* ptr, size_t sz, size_t nmemb, void* ud) -> size_t {
            auto* c = static_cast<LocalCtx*>(ud);
            const size_t n = sz * nmemb;
            try {
                c->out->insert(c->out->end(), static_cast<const char*>(ptr),
                               static_cast<const char*>(ptr) + n);
            } catch (const std::bad_alloc&) {
                c->overflow = true;
                return 0;
            }
            return n;
        };
        auto headerCb = [](void* ptr, size_t sz, size_t nmemb, void* ud) -> size_t {
            auto* c = static_cast<RangeCtx*>(ud);
            std::string line(static_cast<const char*>(ptr), sz * nmemb);
            const std::string low = lowerCopy(line);
            if (low.rfind("http/", 0) == 0 && low.find(" 206") != std::string::npos) c->got206 = true;
            if (low.rfind("content-range:", 0) == 0) {
                c->contentRange = trimCopy(line.substr(std::string("content-range:").size()));
            }
            return sz * nmemb;
        };

        // CRITICAL: curl_easy_setopt is variadic. Passing a captureless lambda
        // straight through `...` does NOT decay to a function pointer — va_arg
        // reads garbage and curl silently falls back to default fwrite(), which
        // then treats WRITEDATA (&ctx, a small stack struct) as a FILE* and
        // crashes in _fwrite_r -> rmutexLock -> svcBreak(1) (0xCA8). Always
        // decay to a typed function pointer variable first.
        using WriteCb = size_t (*)(void*, size_t, size_t, void*);
        WriteCb writeFn = writeCb;
        using HeaderCb = size_t (*)(void*, size_t, size_t, void*);
        HeaderCb headerFn = headerCb;

        curl_easy_setopt(curl, CURLOPT_URL, url.c_str());
        curl_easy_setopt(curl, CURLOPT_HTTPHEADER, headers);
        curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, writeFn);
        curl_easy_setopt(curl, CURLOPT_WRITEDATA, &ctx);
        curl_easy_setopt(curl, CURLOPT_HEADERFUNCTION, headerFn);
        curl_easy_setopt(curl, CURLOPT_HEADERDATA, &rc);
        curl_easy_setopt(curl, CURLOPT_FOLLOWLOCATION, 1L);
        // demo fetch_range() uses timeout=90 for byte ranges.
        curl_easy_setopt(curl, CURLOPT_TIMEOUT, 90L);
        curl_easy_setopt(curl, CURLOPT_CONNECTTIMEOUT, static_cast<long>(std::min(timeoutSec, 10)));
        curl_easy_setopt(curl, CURLOPT_NOSIGNAL, 1L);
        curl_easy_setopt(curl, CURLOPT_HTTP_CONTENT_DECODING, 0L);
        curl_easy_setopt(curl, CURLOPT_BUFFERSIZE, 256L * 1024L);
        curl_easy_setopt(curl, CURLOPT_TCP_NODELAY, 1L);
        curl_easy_setopt(curl, CURLOPT_TCP_KEEPALIVE, 1L);
        curl_easy_setopt(curl, CURLOPT_TCP_KEEPIDLE, 10L);
        curl_easy_setopt(curl, CURLOPT_TCP_KEEPINTVL, 5L);
        curl_easy_setopt(curl, CURLOPT_SSL_VERIFYPEER, 0L);
        curl_easy_setopt(curl, CURLOPT_SSL_VERIFYHOST, 0L);
        curl_easy_setopt(curl, CURLOPT_NOPROGRESS, 0L);
        curl_easy_setopt(curl, CURLOPT_XFERINFOFUNCTION, baiduXferInfoCb);
        curl_easy_setopt(curl, CURLOPT_XFERINFODATA, const_cast<void*>(static_cast<const void*>(cancel)));

        const auto t_begin = std::chrono::steady_clock::now();
        CURLcode res = curl_easy_perform(curl);
        const auto t_end = std::chrono::steady_clock::now();
        long httpCode = 0;
        curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &httpCode);
        // Phase timings from libcurl. The legacy CURLINFO_CONNECT_TIME family
        // writes a *double* into the pointer we pass, so reading them into a
        // long produced garbage (the log showed tcp=-4268403640430699384ms).
        // The *_T variants write curl_off_t (microseconds) and are the correct
        // choice; they need libcurl >= 7.61.0, so fall back to measuring the
        // phases by hand on an older switch-curl rather than failing to build.
        result.attempts = attempt + 1;
        result.http_code = httpCode;
        result.total_ms = static_cast<long>(
            std::chrono::duration_cast<std::chrono::milliseconds>(t_end - t_begin).count());
#if LIBCURL_VERSION_NUM >= 0x074100
        curl_off_t t_conn = 0, t_appconn = 0, t_start = 0;
        curl_easy_getinfo(curl, CURLINFO_CONNECT_TIME_T, &t_conn);
        curl_easy_getinfo(curl, CURLINFO_APPCONNECT_TIME_T, &t_appconn);
        curl_easy_getinfo(curl, CURLINFO_STARTTRANSFER_TIME_T, &t_start);
        // _TIME_T values are microseconds. 0 means the phase was never entered
        // (e.g. no TLS on a plain-HTTP redirect); keep 0 rather than subtracting.
        result.connect_ms = static_cast<long>(t_conn / 1000);
        result.tls_ms = static_cast<long>(t_appconn / 1000);
        result.ttfb_ms = static_cast<long>(t_start / 1000);
#else
        result.connect_ms = 0;
        result.tls_ms = 0;
        result.ttfb_ms = 0;
#endif
        curl_slist_free_all(headers);
        // The handle is NOT destroyed here: keeping it lets the next block reuse
        // the open connection. fetchBlock() decides whether to return it to the
        // pool or drop it, based on result.connection_broken below.

        if (res == CURLE_ABORTED_BY_CALLBACK || (cancel && cancel->load()) || g_appExiting.load()) {
            // An aborted transfer leaves the connection mid-stream, so the handle
            // must not go back into the pool: mark it broken like any other
            // transport-level failure.
            result.connection_broken = (res != CURLE_OK);
            result.failure = ReadFailureKind::None;
            return result;
        }
        if (res == CURLE_OPERATION_TIMEDOUT) result.failure = ReadFailureKind::Timeout;
        else if (httpCode == 404) result.failure = ReadFailureKind::NotFound404;
        else if (res == CURLE_COULDNT_CONNECT || res == CURLE_COULDNT_RESOLVE_HOST) result.failure = ReadFailureKind::NoResponse;
        else if (res != CURLE_OK) result.failure = ReadFailureKind::Other;

        // Some CDNs omit Content-Range entirely; accept that case as long as
        // we got a 206 and the exact number of requested bytes.
        const bool rangeOk = rc.contentRange.empty() ||
            rc.contentRange.find(expectedContentRange) != std::string::npos;
        if (res == CURLE_OK && httpCode == 206 && rc.got206 && rangeOk &&
            !ctx.overflow && result.data.size() == static_cast<size_t>(end - start + 1)) {
            result.ok = true;
            result.failure = ReadFailureKind::None;
            return result;
        }
        // A transport-level failure leaves the connection in an undefined state,
        // so the next attempt must not try to reuse it. An HTTP-level rejection
        // (403/416) keeps the socket healthy and is worth retrying on the same one.
        result.connection_broken = (res != CURLE_OK);
        result.err = "range request returned HTTP " + std::to_string(httpCode) +
                     " (expected 206 with matching Content-Range)";
        result.data.clear();
        if (attempt + 1 < retryCount) {
            std::this_thread::sleep_for(std::chrono::milliseconds(250));
        }
    }
    return result;
}

#endif // TSNX_BAIDU_HAVE_CURL

} // namespace

// ================================================================= BaiduPanBackend
BaiduPanBackend::BaiduPanBackend(const BackendConfig& cfg) : cfg_(cfg) {
    status_.state = StreamState::Idle;
}

bool BaiduPanBackend::isBaiduShareUrl(const std::string& url) {
    return !surlFrom(url).empty();
}

std::string BaiduPanBackend::makeSyntheticHash(const std::string& share_url) {
    return sha1Hex(share_url);
}

std::string BaiduPanBackend::extractPwd(const std::string& url) {
    for (const std::string key : {"?pwd=", "&pwd="}) {
        const size_t p = url.find(key);
        if (p == std::string::npos) continue;
        size_t i = p + key.size();
        const size_t start = i;
        while (i < url.size()) {
            const unsigned char c = static_cast<unsigned char>(url[i]);
            if (std::isalnum(c) || c == '_' || c == '-') { ++i; continue; }
            break;
        }
        if (i > start) return url.substr(start, i - start);
    }
    return "";
}

bool BaiduPanBackend::isCancelled() const {
    if (g_appExiting.load() || prefetch_stop_.load()) return true;
    const std::atomic<bool>* flag = cancel_flag_.load(std::memory_order_acquire);
    return flag && flag->load();
}

void BaiduPanBackend::reapPrefetches() {
    for (auto it = prefetches_.begin(); it != prefetches_.end();) {
        if (it->wait_for(std::chrono::seconds(0)) == std::future_status::ready) it = prefetches_.erase(it);
        else ++it;
    }
}

void* BaiduPanBackend::acquireHandle(size_t url_index) {
#if TSNX_BAIDU_HAVE_CURL
    {
        std::lock_guard<std::mutex> lk(pool_mutex_);
        auto it = handle_pool_.find(url_index);
        if (it != handle_pool_.end() && !it->second.empty()) {
            void* h = it->second.back();
            it->second.pop_back();
            return h;
        }
    }
    return static_cast<void*>(curl_easy_init());
#else
    (void)url_index;
    return nullptr;
#endif
}

void BaiduPanBackend::releaseHandle(size_t url_index, void* handle) {
#if TSNX_BAIDU_HAVE_CURL
    if (!handle) return;
    {
        std::lock_guard<std::mutex> lk(pool_mutex_);
        auto& bucket = handle_pool_[url_index];
        if (bucket.size() < kHandlePoolMax) {
            bucket.push_back(handle);
            return;
        }
    }
    curl_easy_cleanup(static_cast<CURL*>(handle));
#else
    (void)url_index;
    (void)handle;
#endif
}

void BaiduPanBackend::dropHandle(void* handle) {
#if TSNX_BAIDU_HAVE_CURL
    if (handle) curl_easy_cleanup(static_cast<CURL*>(handle));
#else
    (void)handle;
#endif
}

void BaiduPanBackend::evictBefore(uint64_t keep_from_block) {
    // cache_ is inserted into by the prefetch threads under mutex_ (see
    // schedulePrefetch / ensureBlock). Traversing + erasing it here without
    // the lock races with those insertions, corrupts the std::map nodes and
    // ends in a libstdc++ panic -> svcBreak (0xCA8) from read(). This was the
    // only cache_ access left outside mutex_.
    std::lock_guard<std::mutex> lk(mutex_);
    for (auto it = cache_.begin(); it != cache_.end();) {
        if (it->first < keep_from_block) it = cache_.erase(it);
        else break;
    }
}

bool BaiduPanBackend::fetchBlock(uint64_t blockIndex, std::vector<char>& out) {
#if !TSNX_BAIDU_HAVE_CURL
    (void)blockIndex; (void)out;
    return false;
#else
    std::string url;
    const std::atomic<bool>* cancel = nullptr;
    size_t urlIndex = 0;
    {
        std::lock_guard<std::mutex> lk(mutex_);
        if (!opened_ || urls_.empty()) return false;
        urlIndex = static_cast<size_t>(blockIndex % urls_.size());
        url = urls_[urlIndex];
        cancel = cancel_flag_.load(std::memory_order_acquire);
    }
    if (isCancelled() || (cancel && cancel->load())) return false;

    // No per-URL lock: measured 2/3/4/8 concurrent range requests on the SAME
    // direct URL all return 206 with correct bytes (zero 403 over thousands of
    // 4 MB blocks). The old "concurrent reuse => HTTP 403" assumption was wrong
    // and serialised every URL to one request, capping throughput at the URL
    // count. The 0xCA8 crash this was once blamed on came from a different
    // cause: curl_easy_setopt receiving a lambda that did not decay to a
    // function pointer (see downloadRange below).

    const uint64_t start = blockIndex * static_cast<uint64_t>(kBlockSize);
    uint64_t end = start + static_cast<uint64_t>(kBlockSize) - 1;
    if (total_size_ > 0 && end >= total_size_) end = total_size_ - 1;
    if (end < start) return false;

    // A pooled handle keeps its connection open, so the next block on the same
    // host resumes instead of paying a full TLS handshake. This is the single
    // biggest lever on speed: on PC, sequential 8 x 4 MB went from 2.85 MB/s
    // (fresh handle per block) to 17.88 MB/s (reused handle).
    void* handle = acquireHandle(urlIndex);
    BlockFetchResult r = downloadRange(handle, url, start, end, cfg_.retry_count,
                                       cfg_.timeout_sec, cancel);
    if (r.connection_broken) dropHandle(handle);
    else releaseHandle(urlIndex, handle);
    if (!r.ok) {
        // Log every failed block with its phase timings: a block that burned all
        // retries on 403s looks nothing like one that timed out waiting for the
        // first byte, and the UI error is otherwise too coarse to tell them apart.
        util::logLine("baidu_pan: block " + std::to_string(blockIndex) + " FAILED attempts=" +
                      std::to_string(r.attempts) + " http=" + std::to_string(r.http_code) +
                      " total=" + std::to_string(r.total_ms) + "ms tcp=" +
                      std::to_string(r.connect_ms) + "ms tls=" + std::to_string(r.tls_ms) +
                      "ms ttfb=" + std::to_string(r.ttfb_ms) + "ms err=" + r.err);
        std::lock_guard<std::mutex> lk(mutex_);
        if (r.failure != ReadFailureKind::None) last_failure_ = r.failure;
        return false;
    }
    // Per-block phase timing. This is the measurement that finally answers
    // "where does the time go on the Switch": if tcp+tls dominates, the CPU is
    // the wall and wider windows only make it worse; if ttfb/body dominates, the
    // CDN is the wall and more concurrency helps. Throttled to one line every 16
    // blocks so a 2 GB file does not bury the log.
    if (blockIndex % 16 == 0) {
        util::logLine("baidu_pan: block " + std::to_string(blockIndex) + " ok attempts=" +
                      std::to_string(r.attempts) + " total=" + std::to_string(r.total_ms) +
                      "ms tcp=" + std::to_string(r.connect_ms) + "ms tls=" +
                      std::to_string(r.tls_ms) + "ms ttfb=" + std::to_string(r.ttfb_ms) +
                      "ms body=" + std::to_string(r.total_ms > r.ttfb_ms ? r.total_ms - r.ttfb_ms : 0) +
                      "ms bytes=" + std::to_string(r.data.size()));
    }
    out = std::move(r.data);
    // Only bytes that actually came over HTTP feed the speed sampler; bytes
    // served out of cache_ must never be counted (see sampleSpeed()).
    net_bytes_total_.fetch_add(out.size(), std::memory_order_relaxed);
    // Prefetch workers land blocks too, so refresh here as well: read() may not
    // be called again for a while while the window fills up.
    sampleSpeed();

    return true;
#endif
}

bool BaiduPanBackend::ensureBlock(uint64_t blockIndex, std::vector<char>& out) {
    for (;;) {
        std::unique_lock<std::mutex> lk(mutex_);
        auto it = cache_.find(blockIndex);
        if (it != cache_.end()) {
            // Keep the block cached: reads are often smaller than a block
            // (the main loop reads 2 MB), so a second read reuses it.
            out = it->second;
            return true;
        }
        if (in_flight_.count(blockIndex) == 0) {
            in_flight_.insert(blockIndex);
            lk.unlock();
            std::vector<char> fetched;
            const bool ok = fetchBlock(blockIndex, fetched);
            lk.lock();
            in_flight_.erase(blockIndex);
            if (ok && !prefetch_stop_) cache_[blockIndex] = std::move(fetched);
            cache_cv_.notify_all();
            if (ok) { out = cache_[blockIndex]; return true; }
            return false;
        }
        // Another worker is fetching it; wait for the result.
        cache_cv_.wait(lk);
        if (prefetch_stop_) return false;
    }
}

void BaiduPanBackend::schedulePrefetch(uint64_t fromBlock) {
    std::lock_guard<std::mutex> lk(mutex_);
    if (!opened_ || prefetch_stop_) return;
    reapPrefetches();

    size_t active = in_flight_.size();
    if (active >= kPrefetchWindow) return;
    const uint64_t limit = fromBlock + kPrefetchWindow;

    for (uint64_t b = next_prefetch_; b < limit && active < kPrefetchWindow; ++b) {
        if (b < fromBlock) continue;
        if (cache_.count(b) || in_flight_.count(b)) continue;
        if (total_size_ > 0 && b * static_cast<uint64_t>(kBlockSize) >= total_size_) break;
        in_flight_.insert(b);
        ++active;
        prefetches_.push_back(std::async(std::launch::async, [this, b]() {
            // An exception escaping a std::async task calls std::terminate ->
            // abort() -> uncatchable svcBreak (0xCA8) on Switch. Swallow it here
            // so a single failed prefetch degrades to a synchronous refetch in
            // ensureBlock() instead of taking down the whole app.
            bool ok = false;
            std::vector<char> data;
            try {
                ok = fetchBlock(b, data);
            } catch (const std::exception& e) {
                util::logLine(std::string("baidu_pan: prefetch block ") +
                              std::to_string(b) + " exception: " + e.what());
            } catch (...) {
                util::logLine(std::string("baidu_pan: prefetch block ") +
                              std::to_string(b) + " unknown exception");
            }
            {
                std::lock_guard<std::mutex> lk2(mutex_);
                in_flight_.erase(b);
                if (ok && !prefetch_stop_) cache_[b] = std::move(data);
                cache_cv_.notify_all();
            }
        }));
        util::logLine("baidu_pan: prefetch block " + std::to_string(b));
    }
    next_prefetch_ = std::max(next_prefetch_, limit);
}

bool BaiduPanBackend::open(const ContentRequest& request) {
    std::lock_guard<std::mutex> lk(mutex_);
    status_.state = StreamState::FetchingMetadata;
    status_.detail.clear();
    opened_ = false;
    urls_.clear();
    files_.clear();
    cache_.clear();
    in_flight_.clear();
    next_prefetch_ = 0;
    prefetch_stop_.store(false);
    last_failure_ = ReadFailureKind::None;

#if !TSNX_BAIDU_HAVE_CURL
    status_.state = StreamState::Error;
    status_.detail = "built without libcurl development headers (TSNX_HAVE_CURL=0)";
    util::logLine("baidu_pan: built without curl headers, open() unavailable");
    return false;
#else
    if (isCancelled()) {
        status_.state = StreamState::Stopping;
        return false;
    }

    const std::string share_url = request.magnet_link;
    const std::string surl = surlFrom(share_url);
    const std::string pwd = extractPwd(share_url);
    if (surl.empty()) {
        status_.state = StreamState::Error;
        status_.detail = "not a Baidu share URL";
        return false;
    }
    if (pwd.empty()) {
        status_.state = StreamState::Error;
        status_.detail = "share URL has no password (?pwd=)";
        return false;
    }

    std::map<std::string, std::string> creds;
    std::string err;
    if (!loadBaiduCreds(creds, bduss_, err)) {
        status_.state = StreamState::Error;
        status_.detail = err;
        return false;
    }

    if (curl_handle_) {
        curl_easy_cleanup(static_cast<CURL*>(curl_handle_));
        curl_handle_ = nullptr;
    }
    CURL* curl = curl_easy_init();
    if (!curl) {
        status_.state = StreamState::Error;
        status_.detail = "cannot init libcurl";
        return false;
    }
    curl_handle_ = curl;
    BaiduHttp http(curl);
    http.cookies = creds;
    const std::atomic<bool>* cancel = cancel_flag_.load(std::memory_order_acquire);

    Params base = {{"channel", "chunlei"}, {"web", "1"}, {"clienttype", "0"}};

    // ---- 1. share/verify (MUST be POST), then share page with BDCLND only.
    Params verifyParams = base;
    verifyParams.push_back({"surl", surl});
    verifyParams.push_back({"t", std::to_string(nowMillis())});
    Params verifyForm = {{"pwd", pwd}, {"vcode", ""}, {"vcode_str", ""}};
    Params verifyHeaders = {
        {"Referer", "https://pan.baidu.com/share/init?surl=" + surl + "&pwd=" + pwd},
        {"X-Requested-With", "XMLHttpRequest"},
    };
    json verify;
    if (!http.jsonRequest("https://pan.baidu.com/share/verify", verifyParams, &verifyForm,
                          BROWSER_UA, "", verifyHeaders, cfg_.timeout_sec, cancel, verify, err)) {
        status_.state = StreamState::Error;
        status_.detail = "share/verify failed: " + err;
        return false;
    }
    const int verifyErrno = jsonErrno(verify);
    const auto bdIt = http.cookies.find("BDCLND");
    const std::string bdclnd = (bdIt != http.cookies.end()) ? bdIt->second : std::string();
    if (verifyErrno != 0 || bdclnd.empty()) {
        status_.state = StreamState::Error;
        status_.detail = "share/verify errno=" + std::to_string(verifyErrno) +
                         (bdclnd.empty() ? " (no BDCLND)" : "");
        return false;
    }

    // Share page: ONLY BDCLND, never BDUSS.
    HttpResponse page;
    std::string pageErr;
    if (!http.request("https://pan.baidu.com/s/1" + surl, {{"pwd", pwd}}, nullptr,
                      BROWSER_UA, "BDCLND=" + bdclnd, {}, cfg_.timeout_sec,
                      cancel, page, pageErr)) {
        status_.state = StreamState::Error;
        status_.detail = "share page fetch failed: " + pageErr;
        return false;
    }
    const std::string flistJson = extractFileListJson(page.body);
    if (flistJson.empty()) {
        status_.state = StreamState::Error;
        status_.detail = "share page has no file_list (captcha?)";
        return false;
    }
    json fileList;
    try { fileList = json::parse(flistJson); }
    catch (const std::exception&) {
        status_.state = StreamState::Error;
        status_.detail = "share page file_list is invalid JSON";
        return false;
    }
    const std::string shareid = digitsAfter(page.body, "\"shareid\":");
    std::string shareUk;
    {
        const size_t p = page.body.find("/sharelink");
        if (p != std::string::npos) {
            size_t i = p + std::string("/sharelink").size();
            const size_t start = i;
            while (i < page.body.size() && std::isdigit(static_cast<unsigned char>(page.body[i]))) ++i;
            if (i > start && i < page.body.size() && page.body[i] == '-') shareUk = page.body.substr(start, i - start);
        }
    }
    if (shareid.empty() || shareUk.empty()) {
        status_.state = StreamState::Error;
        status_.detail = "cannot parse shareid/share_uk from share page";
        return false;
    }

    // ---- 2. PCS mkdir (app_id=266719, BDUSS only).
    // tmpdir_ is assigned BEFORE mkdir so that a later failure (or a close()
    // racing this open) still knows which folder has to be removed.
    tmpdir_ = std::string(TRANSIT_DIR) + "/TSNX_" + std::to_string(nowMillis()) + "_" + randomHex(4);
    // Make sure the parent exists first: PCS mkdir is not guaranteed to create
    // intermediate directories. errno -6 (already exists) is fine here.
    {
        json parentMk;
        std::string parentErr;
        long parentCode401 = 0;
        // acceptHttpError=true: on an existing folder PCS answers HTTP 400 with
        // {"error_code": 31061, "error_msg": "file already exists"} and NO errno
        // field. Treating that as a transport failure aborts open() before the
        // transfer, which shows up as "no peers / too slow" with nothing ever
        // saved to the drive. Measured against a real account 2026-12-06.
        if (!http.jsonRequest("https://pcs.baidu.com/rest/2.0/pcs/file",
                              {{"app_id", "266719"}, {"method", "mkdir"}, {"path", TRANSIT_DIR}},
                              nullptr, DL_UA, "BDUSS=" + bduss_, {}, cfg_.timeout_sec,
                              cancel, parentMk, parentErr, true, &parentCode401)) {
            status_.state = StreamState::Error;
            if (isAuthExpired(parentCode401, parentMk, parentErr)) {
                status_.detail = std::string(kAuthExpiredMarker) + " transit folder mkdir: " + parentErr;
            } else {
                status_.detail = "transit folder mkdir failed: " + parentErr;
            }
            return false;
        }
        const int parentErrno = jsonErrno(parentMk);
        const int parentCode = jsonErrorCode(parentMk);
        // Success shapes seen: 200 with no errno, or errno 0. Already exists:
        // errno -6 (legacy) or error_code 31061 (current, HTTP 400).
        if (!jsonPcsOk(parentMk) && parentErrno != -6 && parentCode != 31061) {
            status_.state = StreamState::Error;
            if (isAuthExpired(parentCode401, parentMk, parentErr)) {
                status_.detail = std::string(kAuthExpiredMarker) + " transit folder mkdir";
            } else {
                status_.detail = "transit folder mkdir errno=" + std::to_string(parentErrno) +
                                 " error_code=" + std::to_string(parentCode);
            }
            return false;
        }
    }
    json mk;
    long mkHttp = 0;
    if (!http.jsonRequest("https://pcs.baidu.com/rest/2.0/pcs/file",
                          {{"app_id", "266719"}, {"method", "mkdir"}, {"path", tmpdir_}},
                          nullptr, DL_UA, "BDUSS=" + bduss_, {}, cfg_.timeout_sec,
                          cancel, mk, err, true, &mkHttp)) {
        status_.state = StreamState::Error;
        if (isAuthExpired(mkHttp, mk, err)) {
            status_.detail = std::string(kAuthExpiredMarker) + " mkdir: " + err;
        } else {
            status_.detail = "mkdir failed: " + err;
        }
        return false;
    }
    const int mkErrno = jsonErrno(mk);
    const int mkCode = jsonErrorCode(mk);
    // -6 / 31061 = already exists; the name is unique so this is unlikely, but
    // tolerating it keeps open() from dying on a racing cleanup.
    if (!jsonPcsOk(mk) && mkErrno != -6 && mkCode != 31061) {
        status_.state = StreamState::Error;
        if (isAuthExpired(mkHttp, mk, err)) {
            status_.detail = std::string(kAuthExpiredMarker) + " mkdir";
        } else {
            status_.detail = "mkdir errno=" + std::to_string(mkErrno) +
                             " error_code=" + std::to_string(mkCode);
        }
        return false;
    }

    // ---- 3. share/transfer (BDUSS + BDCLND, both required).
    const json fsids = fsIdList(fileList);
    if (fsids.empty()) {
        status_.state = StreamState::Error;
        status_.detail = "share file_list has no fs_id";
        return false;
    }
    const Params trForm = {{"fsidlist", fsids.dump()}, {"path", tmpdir_}};
    Params trParams = base;
    trParams.push_back({"shareid", shareid});
    trParams.push_back({"from", shareUk});
    trParams.push_back({"ondup", "newcopy"});
    trParams.push_back({"async", "2"});
    json tr;
    long trHttp = 0;
    if (!http.jsonRequest("https://pan.baidu.com/share/transfer", trParams, &trForm,
                          BROWSER_UA, "BDUSS=" + bduss_ + "; BDCLND=" + bdclnd,
                          {}, cfg_.timeout_sec, cancel, tr, err, false, &trHttp)) {
        status_.state = StreamState::Error;
        if (isAuthExpired(trHttp, tr, err)) {
            status_.detail = std::string(kAuthExpiredMarker) + " share/transfer: " + err;
        } else {
            status_.detail = "share/transfer failed: " + err;
        }
        return false;
    }
    const int trErrno = jsonErrno(tr);
    if (trErrno != 0) {
        status_.state = StreamState::Error;
        if (isAuthExpired(trHttp, tr, err)) {
            status_.detail = std::string(kAuthExpiredMarker) + " share/transfer";
        } else {
            status_.detail = "share/transfer errno=" + std::to_string(trErrno);
        }
        return false;
    }

    // ---- 4. api/list poll (up to 20x, 1s apart), then recursive walk.
    bool listed = false;
    for (int attempt = 0; attempt < 20; ++attempt) {
        if (isCancelled()) { status_.state = StreamState::Stopping; return false; }
        json listing;
        Params lp = base;
        lp.push_back({"dir", tmpdir_});
        lp.push_back({"start", "0"});
        lp.push_back({"num", "1000"});
        if (http.jsonRequest("https://pan.baidu.com/api/list", lp, nullptr,
                             BROWSER_UA, "", {}, cfg_.timeout_sec, cancel, listing, err) &&
            jsonErrno(listing) == 0 && listing.contains("list") &&
            listing["list"].is_array() && !listing["list"].empty()) {
            listed = true;
            break;
        }
        std::this_thread::sleep_for(std::chrono::seconds(1));
    }
    if (!listed) {
        status_.state = StreamState::Error;
        status_.detail = "transfer did not produce files in time";
        return false;
    }
    files_.clear();
    if (!listTree(http, tmpdir_, 0, files_, err, cancel)) {
        status_.state = StreamState::Error;
        status_.detail = "list directory failed: " + err;
        return false;
    }
    if (files_.empty()) {
        status_.state = StreamState::Error;
        status_.detail = "transferred folder has no files";
        return false;
    }

    // ---- 5. select target file (file_index, or the largest when -1).
    size_t target = 0;
    if (request.file_index >= 0 && static_cast<size_t>(request.file_index) < files_.size()) {
        target = static_cast<size_t>(request.file_index);
    } else {
        for (size_t i = 1; i < files_.size(); ++i) {
            if (files_[i].size > files_[target].size) target = i;
        }
    }
    target_path_ = files_[target].path;
    total_size_ = files_[target].size;

    // ---- 6. locatedownload (UA pan.baidu.com), get direct URLs.
    const std::string randHex = randomHex(16);
    auto makeLocateParams = [&](const std::string& antValue) {
        return Params{
            {"method", "locatedownload"},
            {"app_id", "250528"},
            {"path", target_path_},
            {"clienttype", "17"},
            {"ver", "4.0"},
            {"time", std::to_string(nowSeconds())},
            {"rand", randHex},
            {"devuid", DEV},
            {"cuid", DEV},
            {"channel", "0"},
            {"es", "1"},
            {"esl", "1"},
            {"ant", antValue},
            {"apn_id", "1_0"},
            {"check_blue", "1"},
            {"freeisp", "0"},
            {"queryfree", "0"},
            {"use", "0"},
        };
    };

    urls_.clear();
    // *-ant.baidu.com nodes answer HTTP 206 with the correct byte count but
    // garbage content, which surfaces as "file is corrupted or unsupported"
    // during install. ant=0 already avoids them, but Baidu may still hand one
    // back on a later call, so drop them explicitly as a second line of
    // defence. Dropping is safe: the remaining nodes serve the same file.
    size_t droppedAntUrls = 0;
    auto collectUrls = [&](const json& out) {
        if (out.is_object() && out.contains("urls") && out["urls"].is_array()) {
            for (const auto& u : out["urls"]) {
                if (u.is_object() && u.contains("url") && u["url"].is_string()) {
                    const std::string url = u["url"].get<std::string>();
                    const std::string low = lowerCopy(url);
                    if (low.find("-ant.") != std::string::npos ||
                        low.find(".ant.baidu.com") != std::string::npos) {
                        ++droppedAntUrls;
                        continue;
                    }
                    urls_.push_back(url);
                }
            }
        }
    };
    // Primary: DL_UA (netdisk;P2SP;...) yields ~10 direct URLs. UA=pan.baidu.com
    // only returns ~2 and is kept as a fallback. Range downloads must use the
    // same UA family, so prefer the one that gives us the most connections.
    // ant=0 first: measured 6 URLs, 0 bad nodes, ~5.0 MB/s versus 2.1 MB/s and
    // 6 bad nodes with ant=1. ant=1 is only a fallback for an empty result.
    json located;
    if (http.jsonRequest("https://pcs.baidu.com/rest/2.0/pcs/file", makeLocateParams("0"),
                         nullptr, DL_UA, "BDUSS=" + bduss_, {}, cfg_.timeout_sec,
                         cancel, located, err)) {
        collectUrls(located);
    }
    if (urls_.empty()) {
        json located2;
        if (http.jsonRequest("https://pcs.baidu.com/rest/2.0/pcs/file", makeLocateParams("1"),
                             nullptr, DL_UA, "BDUSS=" + bduss_, {}, cfg_.timeout_sec,
                             cancel, located2, err)) {
            collectUrls(located2);
        }
    }
    if (urls_.empty()) {
        json located3;
        if (http.jsonRequest("https://pcs.baidu.com/rest/2.0/pcs/file", makeLocateParams("0"),
                             nullptr, LOCATE_UA, "BDUSS=" + bduss_, {}, cfg_.timeout_sec,
                             cancel, located3, err)) {
            collectUrls(located3);
        }
    }
    if (droppedAntUrls > 0) {
        util::logLine("baidu_pan: dropped " + std::to_string(droppedAntUrls) +
                      " *-ant.baidu.com direct URLs (garbage content)");
    }
    if (urls_.empty()) {
        status_.state = StreamState::Error;
        status_.detail = "locatedownload returned no direct URLs";
        return false;
    }
    status_.state = StreamState::StreamingOrInstalling;
    status_.total_size = total_size_;
    status_.detail.clear();
    opened_ = true;
    util::logLine("baidu_pan: opened share, direct urls=" + std::to_string(urls_.size()) +
                  ", total_size=" + std::to_string(total_size_));
    return true;
#endif
}

bool BaiduPanBackend::prebuffer(std::int64_t offset, std::int64_t size) {
    (void)offset; (void)size;
    std::lock_guard<std::mutex> lk(mutex_);
    return opened_;
}

std::int64_t BaiduPanBackend::read(std::int64_t offset, void* buffer, std::int64_t size) {
    if (size <= 0 || !buffer) return 0;
#if !TSNX_BAIDU_HAVE_CURL
    last_failure_ = ReadFailureKind::Other;
    return 0;
#else
    if (isCancelled()) return 0;

    const uint64_t firstBlock = static_cast<uint64_t>(offset) / static_cast<uint64_t>(kBlockSize);
    const uint64_t lastBlock = static_cast<uint64_t>(offset + size - 1) / static_cast<uint64_t>(kBlockSize);
    schedulePrefetch(firstBlock);

    int64_t copied = 0;
    std::vector<char> block;
    for (uint64_t b = firstBlock; b <= lastBlock; ++b) {
        if (isCancelled()) return 0;
        if (!ensureBlock(b, block)) {
            last_failure_ = (last_failure_ == ReadFailureKind::None) ? ReadFailureKind::Other : last_failure_;
            return copied > 0 ? copied : 0;
        }
        const uint64_t blockStart = b * static_cast<uint64_t>(kBlockSize);
        const int64_t intersectStart = std::max<int64_t>(offset, static_cast<int64_t>(blockStart));
        const int64_t intersectEnd = std::min<int64_t>(offset + size,
                                        static_cast<int64_t>(blockStart + block.size()));
        if (intersectEnd <= intersectStart) continue;
        const size_t within = static_cast<size_t>(intersectStart - static_cast<int64_t>(blockStart));
        const size_t n = static_cast<size_t>(intersectEnd - intersectStart);
        if (within + n > block.size()) { last_failure_ = ReadFailureKind::Other; return copied; }
        std::memcpy(static_cast<char*>(buffer) + copied, block.data() + within, n);
        copied += static_cast<int64_t>(n);
    }
    evictBefore(firstBlock);

    {
        std::lock_guard<std::mutex> lk(mutex_);
        status_.last_offset = offset;
        status_.last_size = static_cast<size_t>(copied);
    }
    // Speed comes from the network byte counter only. Deriving it from this
    // call's wall time was wrong: when every block was already in cache_ the
    // memcpy took microseconds and the UI showed ~1 GB/s.
    sampleSpeed();
    last_failure_ = ReadFailureKind::None;
    return copied;
#endif
}

void BaiduPanBackend::sampleSpeed() const {
    const uint64_t total = net_bytes_total_.load(std::memory_order_relaxed);
    const auto now = std::chrono::steady_clock::now();

    std::lock_guard<std::mutex> lk(speed_mutex_);
    if (speed_sample_at_.time_since_epoch().count() == 0) {
        speed_sample_at_ = now;
        speed_sample_bytes_ = total;
        return;
    }
    const double dt = std::chrono::duration<double>(now - speed_sample_at_).count();
    if (dt < 0.5) return;
    const uint64_t delta = total - speed_sample_bytes_;
    // An empty window is normal between two block fetches, so the baseline is
    // NOT advanced here: keeping it lets dt grow until the window has really
    // been idle for 3 s, and only then do we report a stall.
    if (delta == 0) {
        if (dt < 3.0) return;
        speed_sample_at_ = now;
        speed_sample_bytes_ = total;
        speed_kbps_.store(0);
        return;
    }
    speed_sample_at_ = now;
    speed_sample_bytes_ = total;
    speed_kbps_.store(static_cast<int>(static_cast<double>(delta) / 1024.0 / dt));
}

BackendStatus BaiduPanBackend::status() const {
    std::lock_guard<std::mutex> lk(mutex_);
    return status_;
}

bool BaiduPanBackend::isAvailable() const {
    std::lock_guard<std::mutex> lk(mutex_);
    return opened_ && !urls_.empty();
}

void BaiduPanBackend::setCancelFlag(const std::atomic<bool>* flag) {
    cancel_flag_.store(flag, std::memory_order_release);
}

int BaiduPanBackend::downloadSpeedKBps() const {
    return speed_kbps_.load();
}

ReadFailureKind BaiduPanBackend::lastReadFailure() const {
    return last_failure_;
}

bool BaiduPanBackend::shouldFallbackOnReadFailure() const {
    return last_failure_ != ReadFailureKind::None;
}

std::string BaiduPanBackend::lastOpenError() const {
    std::lock_guard<std::mutex> lk(mutex_);
    return status_.detail;
}

void BaiduPanBackend::close() {
    // Abort in-flight prefetches first; downloadRange() polls this flag.
    prefetch_stop_.store(true);
    {
        std::lock_guard<std::mutex> lk(mutex_);
        cache_cv_.notify_all();
    }
    // Wait for prefetches to unwind before tearing down the curl handle.
    // (fetchBlock uses its own curl handle, but we still avoid racing on state.)
    {
        std::vector<std::future<void>> futures;
        {
            std::lock_guard<std::mutex> lk(mutex_);
            futures.swap(prefetches_);
        }
        for (auto& f : futures) {
            if (f.valid()) f.wait();
        }
    }

    std::string bduss;
    std::string tmpdir;
    {
        std::lock_guard<std::mutex> lk(mutex_);
        bduss = bduss_;
        tmpdir = tmpdir_;
    }

#if TSNX_BAIDU_HAVE_CURL
    // Best-effort delete of the transferred copy: PCS method=delete, BDUSS only.
    // pcsDeleteDir() owns a LOCAL curl handle, never the shared curl_handle_:
    // open() may still be running on another thread and can curl_easy_cleanup()
    // that handle at any moment, so reusing it here is a use-after-free.
    if (!bduss.empty() && !tmpdir.empty()) {
        bool removed = false;
        std::string detail;
        if (pcsDeleteDir(bduss, tmpdir, cfg_.timeout_sec, &removed, &detail)) {
            util::logLine("baidu_pan: temp folder cleanup removed " + tmpdir);
        } else {
            util::logLine("baidu_pan: temp folder cleanup FAILED for " + tmpdir +
                          ": " + detail + " (left in the drive; use Settings -> "
                          "clean transit files)");
        }
    }
#endif

    {
        std::lock_guard<std::mutex> lk(mutex_);
        if (curl_handle_) {
#if TSNX_BAIDU_HAVE_CURL
            curl_easy_cleanup(static_cast<CURL*>(curl_handle_));
#endif
            curl_handle_ = nullptr;
        }
        opened_ = false;
        urls_.clear();
        files_.clear();
        cache_.clear();
        in_flight_.clear();
        target_path_.clear();
        tmpdir_.clear();
        last_failure_ = ReadFailureKind::None;
        speed_kbps_.store(-1);
        net_bytes_total_.store(0);
        {
            std::lock_guard<std::mutex> slk(speed_mutex_);
            speed_sample_at_ = std::chrono::steady_clock::time_point{};
            speed_sample_bytes_ = 0;
        }
        status_.state = StreamState::Stopping;
        status_.detail.clear();
    }

#if TSNX_BAIDU_HAVE_CURL
    // Destroy every pooled handle. Prefetch workers were already joined above, so
    // nothing can be mid-transfer on these; holding only pool_mutex_ here avoids
    // nesting it inside mutex_ (which downloadRange never touches).
    {
        std::lock_guard<std::mutex> lk(pool_mutex_);
        for (auto& kv : handle_pool_) {
            for (void* h : kv.second) curl_easy_cleanup(static_cast<CURL*>(h));
        }
        handle_pool_.clear();
    }
#endif
}

// ================================================================= listShareFiles
bool BaiduPanBackend::listShareFiles(const std::string& share_url,
                                     std::vector<BaiduShareFile>& out_files,
                                     std::string& err) {
    out_files.clear();
#if !TSNX_BAIDU_HAVE_CURL
    err = "built without libcurl development headers (TSNX_HAVE_CURL=0)";
    return false;
#else
    // 该函数运行在 brls::async 工作线程里：任何逃逸的异常都会 std::terminate，
    // 表现为「由于发生错误，软件已关闭」。用 RAII 管 curl + 最外层 catch 兜底。
    CURL* rawCurl = curl_easy_init();
    if (!rawCurl) { err = "cannot init libcurl"; return false; }
    struct CurlGuard {
        CURL* c;
        ~CurlGuard() { if (c) curl_easy_cleanup(c); }
    } guard{rawCurl};

    try {
        const std::string surl = surlFrom(share_url);
        const std::string pwd = extractPwd(share_url);
        if (surl.empty()) { err = "not a Baidu share URL"; return false; }
        if (pwd.empty()) { err = "share URL has no password (?pwd=)"; return false; }

        std::map<std::string, std::string> creds;
        std::string bduss;
        if (!loadBaiduCreds(creds, bduss, err)) return false;

        BaiduHttp http(rawCurl);
        http.cookies = creds;

        Params base = {{"channel", "chunlei"}, {"web", "1"}, {"clienttype", "0"}};
        Params verifyParams = base;
        verifyParams.push_back({"surl", surl});
        verifyParams.push_back({"t", std::to_string(nowMillis())});
        Params verifyForm = {{"pwd", pwd}, {"vcode", ""}, {"vcode_str", ""}};
        Params verifyHeaders = {
            {"Referer", "https://pan.baidu.com/share/init?surl=" + surl + "&pwd=" + pwd},
            {"X-Requested-With", "XMLHttpRequest"},
        };
        json verify;
        if (!http.jsonRequest("https://pan.baidu.com/share/verify", verifyParams, &verifyForm,
                              BROWSER_UA, "", verifyHeaders, 45, nullptr, verify, err)) {
            return false;
        }
        const auto bdIt = http.cookies.find("BDCLND");
        if (jsonErrno(verify) != 0 || bdIt == http.cookies.end() || bdIt->second.empty()) {
            err = "share/verify failed or no BDCLND";
            return false;
        }
        const std::string bdclnd = bdIt->second;

        HttpResponse page;
        std::string pageErr;
        if (!http.request("https://pan.baidu.com/s/1" + surl, {{"pwd", pwd}}, nullptr,
                          BROWSER_UA, "BDCLND=" + bdclnd, {}, 45, nullptr, page, pageErr)) {
            err = "share page fetch failed: " + pageErr;
            return false;
        }
        const std::string flistJson = extractFileListJson(page.body);
        if (flistJson.empty()) { err = "share page has no file_list (captcha?)"; return false; }
        json fileList;
        try { fileList = json::parse(flistJson); }
        catch (const std::exception&) { err = "share page file_list is invalid JSON"; return false; }

        // Need shareid + share_uk from the share page to list share-internal
        // directories. Same parsing as open()'s transfer path.
        const std::string shareid = digitsAfter(page.body, "\"shareid\":");
        std::string shareUk;
        {
            const size_t p = page.body.find("/sharelink");
            if (p != std::string::npos) {
                size_t i = p + std::string("/sharelink").size();
                const size_t start = i;
                while (i < page.body.size() && std::isdigit(static_cast<unsigned char>(page.body[i]))) ++i;
                if (i > start && i < page.body.size() && page.body[i] == '-')
                    shareUk = page.body.substr(start, i - start);
            }
        }
        if (shareid.empty() || shareUk.empty()) {
            err = "cannot parse shareid/share_uk from share page";
            return false;
        }

        std::vector<std::string> dirs;
        if (fileList.is_array()) {
            for (const auto& f : fileList) {
                BaiduShareFile item;
                std::string path = jsonStr(f, "path");
                if (path.empty()) path = jsonStr(f, "server_filename");
                item.path = path;
                item.size = jsonSize(f);
                item.is_dir = jsonIsDir(f);
                out_files.push_back(std::move(item));
                if (item.is_dir) dirs.push_back(path);
            }
        }
        // Share-internal dirs must be walked with share/list, NOT api/list
        // (api/list only sees the caller's own drive -> errno=-9).
        for (const auto& d : dirs) {
            std::vector<RemoteFile> nested;
            if (!shareListTree(http, d, shareid, shareUk, bdclnd, 1,
                               nested, err, nullptr)) return false;
            for (const auto& nf : nested) {
                BaiduShareFile item;
                item.path = nf.path;
                item.size = nf.size;
                item.is_dir = false;
                out_files.push_back(std::move(item));
            }
        }
        return true;
    } catch (const std::exception& e) {
        err = std::string("listShareFiles exception: ") + e.what();
        util::logLine(err);
        return false;
    }
#endif
}

} // namespace datasource
