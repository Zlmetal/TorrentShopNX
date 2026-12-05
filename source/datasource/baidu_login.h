#pragma once

#include <atomic>
#include <string>

namespace datasource {

/// Credentials obtained after a successful QR login. Values are never logged.
struct BaiduLoginResult {
    bool success = false;
    std::string err;
    std::string bduss;
    std::string ptoken;
    std::string stoken;
    std::string username;
    std::string userid;
};

/// Step 1: ask passport.baidu.com for a fresh login session.
/// On success `qrContent` is the URL to render inside the QR widget and
/// `sign` is the channel id used by the polling step.
bool baiduLoginStart(std::string& qrContent, std::string& sign, std::string& err);

/// Step 2: block (with cancellation) until the phone scans and confirms, or
/// timeoutSec elapses. A successful result contains BDUSS/PTOKEN/STOKEN.
bool baiduLoginPoll(const std::string& sign, int timeoutSec,
                    const std::atomic<bool>* cancel, BaiduLoginResult& result);

/// Persist credentials to the file BaiduPanBackend::loadBaiduCreds reads.
bool baiduLoginSave(const BaiduLoginResult& result, std::string& err);

/// True when a credential file with a non-empty BDUSS already exists.
bool baiduHasCredentials();

} // namespace datasource
