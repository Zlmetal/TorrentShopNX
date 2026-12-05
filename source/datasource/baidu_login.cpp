#include "baidu_login.h"
#include "../utils/app_paths.h"
#include "../utils/log.h"

#include <borealis/extern/nlohmann/json.hpp>

#include <algorithm>
#include <chrono>
#include <cctype>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <map>
#include <memory>
#include <mutex>
#include <sstream>
#include <string>
#include <thread>
#include <utility>
#include <vector>

#if __has_include(<curl/curl.h>)
#define TSNX_BAIDU_LOGIN_HAVE_CURL 1
#include <curl/curl.h>
#else
#define TSNX_BAIDU_LOGIN_HAVE_CURL 0
#endif

namespace datasource {
namespace {

using json = nlohmann::json;

const char* const PASSPORT_UA =
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36";

struct Resp {
    std::string body;
    long httpCode = 0;
    std::map<std::string, std::string> cookies;
};

size_t writeCb(void* ptr, size_t size, size_t nmemb, void* user) {
    auto* r = static_cast<Resp*>(user);
    const size_t n = size * nmemb;
    r->body.append(static_cast<const char*>(ptr), n);
    return n;
}

size_t headerCb(void* ptr, size_t size, size_t nmemb, void* user) {
    auto* r = static_cast<Resp*>(user);
    std::string line(static_cast<const char*>(ptr), size * nmemb);
    while (!line.empty() && (line.back() == '\r' || line.back() == '\n')) line.pop_back();
    std::string low = line;
    std::transform(low.begin(), low.end(), low.begin(), [](unsigned char c) { return (char)std::tolower(c); });
    if (low.rfind("http/", 0) == 0) {
        std::istringstream iss(line);
        std::string proto;
        iss >> proto >> r->httpCode;
    }
    if (low.rfind("set-cookie:", 0) == 0) {
        std::string v = line.substr(std::string("set-cookie:").size());
        size_t semi = v.find(';');
        if (semi != std::string::npos) v = v.substr(0, semi);
        size_t eq = v.find('=');
        if (eq != std::string::npos) {
            std::string k = v.substr(0, eq);
            k.erase(0, k.find_first_not_of(" \t"));
            r->cookies[k] = v.substr(eq + 1);
        }
    }
    return size * nmemb;
}

bool httpGet(const std::string& url, int timeoutSec, const std::atomic<bool>* cancel, Resp& out, std::string& err) {
#if !TSNX_BAIDU_LOGIN_HAVE_CURL
    err = "built without libcurl development headers";
    return false;
#else
    CURL* curl = curl_easy_init();
    if (!curl) { err = "cannot init libcurl"; return false; }
    auto cleanup = std::unique_ptr<CURL, decltype(&curl_easy_cleanup)>(curl, &curl_easy_cleanup);

    curl_slist* headers = nullptr;
    headers = curl_slist_append(headers, (std::string("User-Agent: ") + PASSPORT_UA).c_str());
    headers = curl_slist_append(headers, "Referer: https://passport.baidu.com/");
    headers = curl_slist_append(headers, "Accept: application/json, text/plain, */*");
    auto hcleanup = std::unique_ptr<curl_slist, void(*)(curl_slist*)>(
        headers, [](curl_slist* h) { curl_slist_free_all(h); });

    curl_easy_setopt(curl, CURLOPT_URL, url.c_str());
    curl_easy_setopt(curl, CURLOPT_HTTPHEADER, headers);
    curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, &writeCb);
    curl_easy_setopt(curl, CURLOPT_WRITEDATA, &out);
    curl_easy_setopt(curl, CURLOPT_HEADERFUNCTION, &headerCb);
    curl_easy_setopt(curl, CURLOPT_HEADERDATA, &out);
    curl_easy_setopt(curl, CURLOPT_FOLLOWLOCATION, 1L);
    curl_easy_setopt(curl, CURLOPT_TIMEOUT, static_cast<long>(timeoutSec));
    curl_easy_setopt(curl, CURLOPT_CONNECTTIMEOUT, 10L);
    curl_easy_setopt(curl, CURLOPT_NOSIGNAL, 1L);
    curl_easy_setopt(curl, CURLOPT_SSL_VERIFYPEER, 0L);
    curl_easy_setopt(curl, CURLOPT_SSL_VERIFYHOST, 0L);
    curl_easy_setopt(curl, CURLOPT_NOPROGRESS, 0L);

    CURLcode rc = curl_easy_perform(curl);
    if (rc != CURLE_OK) {
        err = std::string("HTTP request failed: ") + curl_easy_strerror(rc);
        return false;
    }
    if (cancel && cancel->load()) { err = "cancelled"; return false; }
    if (out.httpCode >= 400) { err = "HTTP " + std::to_string(out.httpCode); return false; }
    return true;
#endif
}

int64_t nowSec() {
    return std::chrono::duration_cast<std::chrono::seconds>(
               std::chrono::system_clock::now().time_since_epoch()).count();
}

int64_t nowMs() {
    return std::chrono::duration_cast<std::chrono::milliseconds>(
               std::chrono::system_clock::now().time_since_epoch()).count();
}

// passport sometimes returns JS-object style JSON: single quotes, &quot;, newlines.
json parseLoose(const std::string& raw) {
    std::string s = raw;
    // Decode the common HTML entities before quote normalization.
    for (;;) {
        size_t p = s.find("&quot;");
        if (p == std::string::npos) break;
        s.replace(p, 6, "\"");
    }
    for (;;) {
        size_t p = s.find("&#39;");
        if (p == std::string::npos) break;
        s.replace(p, 5, "'");
    }
    std::replace(s.begin(), s.end(), '\'', '"');
    return json::parse(s);
}

std::string credentialsPath() {
    return std::string(TSNX_BASE_DIR) + "/data/baidu_creds.json";
}

} // namespace

bool baiduLoginStart(std::string& qrContent, std::string& sign, std::string& err) {
    Resp resp;
    if (!httpGet("https://passport.baidu.com/v2/api/getqrcode?lp=pc&qrloginfrom=pc",
                 20, nullptr, resp, err)) return false;
    json d;
    try { d = json::parse(resp.body); }
    catch (const std::exception&) { err = "getqrcode returned non-JSON"; return false; }
    if (d.value("errno", -1) != 0) { err = "getqrcode errno=" + std::to_string(d.value("errno", -1)); return false; }
    sign = d.value("sign", "");
    if (sign.empty()) { err = "getqrcode has no sign"; return false; }

    // The QR image encodes this URL. Verified by decoding a real QR: the 't'
    // value is the unix timestamp at request time and 'local' is the city.
    // Building it locally avoids downloading and decoding an image on Switch.
    std::ostringstream qr;
    qr << "https://wappass.baidu.com/wp/?qrlogin&t=" << nowSec()
       << "&error=0&sign=" << sign
       << "&cmd=login&lp=pc&adapter=3&qrloginfrom=pc&local=%E8%B4%B5%E5%B7%9E";
    qrContent = qr.str();
    return true;
}

bool baiduLoginPoll(const std::string& sign, int timeoutSec,
                    const std::atomic<bool>* cancel, BaiduLoginResult& result) {
    auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(timeoutSec);
    std::string v;
    int lastStatus = 0;
    while (std::chrono::steady_clock::now() < deadline) {
        if (cancel && cancel->load()) { result.err = "cancelled"; return false; }
        Resp resp;
        std::string err;
        const std::string url = "https://passport.baidu.com/channel/unicast?channel_id=" + sign;
        if (!httpGet(url, 35, cancel, resp, err)) {
            // Transient network hiccup: wait and retry.
            std::this_thread::sleep_for(std::chrono::seconds(2));
            continue;
        }
        json d;
        try { d = json::parse(resp.body); }
        catch (const std::exception&) {
            std::this_thread::sleep_for(std::chrono::seconds(2));
            continue;
        }
        const int e = d.value("errno", -1);
        if (e == 0 && d.contains("channel_v")) {
            json cv;
            const json& raw = d["channel_v"];
            if (raw.is_string()) {
                try { cv = json::parse(raw.get<std::string>()); }
                catch (const std::exception&) { cv = json::object(); }
            } else if (raw.is_object()) {
                cv = raw;
            }
            lastStatus = cv.value("status", 0);
            std::string candidate = cv.value("v", "");
            if (!candidate.empty()) { v = candidate; break; }
        } else if (e != 1 && e != 0) {
            // errno 1 = waiting for scan; other values are usually transient.
            lastStatus = -e;
        }
        std::this_thread::sleep_for(std::chrono::seconds(2));
    }
    if (v.empty()) {
        result.err = lastStatus == 1 ? "已扫码，请在手机上确认" : "登录超时，请重试";
        return false;
    }

    const std::string ts = std::to_string(nowMs());
    std::ostringstream api;
    api << "https://passport.baidu.com/v3/login/main/qrbdusslogin?bduss=" << v
        << "&qrcode=1&tpl=pp&apiver=v3&tt=" << ts
        << "&traceid=&time=" << ts << "&alg=v3&elapsed=1";
    Resp resp;
    std::string err;
    if (!httpGet(api.str(), 20, cancel, resp, err)) { result.err = err; return false; }
    json d;
    try { d = parseLoose(resp.body); }
    catch (const std::exception&) { result.err = "qrbdusslogin returned non-JSON"; return false; }
    const json session = d.value("data", json::object()).value("session", json::object());
    const json user = d.value("data", json::object()).value("user", json::object());
    result.bduss = session.value("bduss", "");
    result.ptoken = session.value("ptoken", "");
    result.stoken = session.value("stoken", "");
    result.username = user.value("displayName", "");
    result.userid = user.value("userId", "");
    if (result.bduss.empty()) { result.err = "登录失败，未拿到 BDUSS"; return false; }
    result.success = true;
    return true;
}

bool baiduLoginSave(const BaiduLoginResult& result, std::string& err) {
    if (!result.success || result.bduss.empty()) { err = "no credentials to save"; return false; }
    const std::string path = credentialsPath();
    std::error_code ec;
    std::filesystem::path dir = std::filesystem::path(path).parent_path();
    if (!dir.empty() && !std::filesystem::exists(dir, ec)) {
        std::filesystem::create_directories(dir, ec);
    }
    json jar = json::object();
    jar["BDUSS"] = result.bduss;
    if (!result.stoken.empty()) jar["STOKEN"] = result.stoken;
    if (!result.ptoken.empty()) jar["PTOKEN"] = result.ptoken;
    json out = json::object();
    out["bduss"] = result.bduss;
    out["ptoken"] = result.ptoken;
    out["stoken"] = result.stoken;
    out["username"] = result.username;
    out["userid"] = result.userid;
    out["cookies"] = jar;
    std::ofstream o(path, std::ios::binary | std::ios::trunc);
    if (!o) { err = "cannot write " + path; return false; }
    o << out.dump(2);
    if (!o) { err = "failed writing " + path; return false; }
    return true;
}

bool baiduHasCredentials() {
    std::ifstream in(credentialsPath(), std::ios::binary);
    if (!in) return false;
    const std::string text((std::istreambuf_iterator<char>(in)), std::istreambuf_iterator<char>());
    try {
        json d = json::parse(text);
        return d.contains("bduss") && d["bduss"].is_string() && !d["bduss"].get<std::string>().empty();
    } catch (const std::exception&) { return false; }
}

} // namespace datasource
