#!/usr/bin/env python3
"""百度网盘分享链路端到端 demo：解析 -> 转存 -> 列目录 -> 下载 -> 删副本。

纯 stdlib（Python >= 3.9），不依赖 /tmp/baidu-pan-skill。凭证只从 --creds
读取，日志/文件里绝不打印完整 BDUSS（只打印布尔与掩码）。

用法：
  python3 tools/baidu_pipeline.py "https://pan.baidu.com/s/1xxx?pwd=8888" \
      --creds data/baidu_creds.json --out ./downloads --speed-test

关键接口事实（实测）：
  * share/verify 必须 POST，拿 randsk -> BDCLND
  * 分享页只带 BDCLND，绝不能带 BDUSS（否则 302 到 passport）
  * 建目录走 PCS method=mkdir（api/create 因 bdstoken 拿不到报 -6）
  * share/transfer 必须 BDUSS + BDCLND（只 BDUSS 报 200025 提取码错误）
  * locatedownload 需补 clienttype=17/ver=4.0/rand/devuid，裸调报 31326
  * 直链下载 UA 必须是 netdisk;P2SP;...（不是 pan.baidu.com）
  * 删副本走 PCS method=delete（app_id=266719），纯 BDUSS 即可，不需要 bdstoken
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = {"channel": "chunlei", "web": "1", "clienttype": "0"}
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
LOCATE_UA = "pan.baidu.com"          # locatedownload 备用 UA（只返回 2 条直链）
DL_UA = (                              # netdisk UA：locatedownload 返回 10 条直链，直链下载也必须它
    "netdisk;P2SP;3.0.0.8;netdisk;11.12.3;ANG-AN00;android-android;10.0;"
    "JSbridge4.4.0;jointBridge;1.1.0;"
)
DEV = "34BC1A38C787A4453CC5FEA538429213|0"
CHUNK = 4 * 1024 * 1024


def log(msg: str) -> None:
    print(msg, flush=True)


def step(msg: str) -> None:
    log(f"\n=== {msg} ===")


def mask(s: str | None) -> str:
    if not s:
        return "<none>"
    return (s[:4] + "..." + s[-3:]) if len(s) > 9 else "***"


# --------------------------------------------------------------------------- HTTP
class Http:
    """极简 cookie-aware urllib 封装，显式维护 cookie dict。"""

    def __init__(self, cookies: dict[str, str]):
        self.cookies = dict(cookies)

    def _absorb(self, resp) -> None:
        for h in resp.headers.get_all("Set-Cookie") or []:
            pair = h.split(";", 1)[0]
            if "=" in pair:
                k, v = pair.split("=", 1)
                self.cookies[k.strip()] = v.strip()

    def request(self, url, params=None, data=None, headers=None, ua=BROWSER_UA,
                cookie_override=None, timeout=45):
        if params:
            sep = "&" if "?" in url else "?"
            url += sep + urllib.parse.urlencode(params)
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        req = urllib.request.Request(url, data=body, method="POST" if body else "GET")
        req.add_header("User-Agent", ua)
        req.add_header("Cookie", cookie_override if cookie_override is not None
                       else "; ".join(f"{k}={v}" for k, v in self.cookies.items()))
        req.add_header("Accept-Encoding", "identity")
        req.add_header("Referer", "https://pan.baidu.com/disk/home")
        if body is not None:
            req.add_header("Content-Type", "application/x-www-form-urlencoded")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                self._absorb(resp)
                return resp.read()
        except urllib.error.HTTPError as e:
            self._absorb(e)
            payload = e.read()
            raise RuntimeError(f"HTTP {e.code}: {payload[:200].decode('utf-8', 'replace')}") from e

    def json(self, *a, **kw) -> dict:
        return json.loads(self.request(*a, **kw).decode("utf-8", "replace"))


# --------------------------------------------------------------------------- helpers
def load_creds(path: str) -> dict[str, str]:
    d = json.loads(Path(path).read_text(encoding="utf-8"))
    jar = d.get("cookies", {}) if isinstance(d.get("cookies"), dict) else {}
    out = {}
    for k in ("BDUSS", "STOKEN", "PTOKEN", "BAIDUID"):
        v = jar.get(k) or d.get(k.lower()) or d.get(k)
        if v:
            out[k] = v
    if not out.get("BDUSS"):
        raise SystemExit("凭证里没有 BDUSS")
    return out


def parse_share_url(url: str):
    m = re.search(r"pan\.baidu\.com/s/1([\w-]+)", url)
    if not m:
        raise SystemExit("不是合法百度分享链接")
    q = re.search(r"[?&]pwd=([\w-]+)", url)
    return m.group(1), (q.group(1) if q else None)


def parse_file_list(html: str) -> list[dict]:
    t = html.find('file_list":[')
    if t < 0:
        raise RuntimeError("分享页里没找到 file_list（可能要验证码）")
    s = t + len('file_list":')
    lvl = 0
    for i in range(s, len(html)):
        if html[i] == "[":
            lvl += 1
        elif html[i] == "]":
            lvl -= 1
            if lvl == 0:
                return json.loads(html[s:i + 1])
    raise RuntimeError("file_list 括号不配对")


def locate(http: Http, remote: str, ua=DL_UA) -> list[str]:
    params = {
        "method": "locatedownload", "app_id": "250528", "path": remote,
        "clienttype": "17", "ver": "4.0", "time": str(int(time.time())),
        "rand": hashlib.md5(os.urandom(16)).hexdigest(),
        "devuid": DEV, "cuid": DEV, "channel": "0", "es": "1", "esl": "1",
        "ant": "1", "apn_id": "1_0", "check_blue": "1", "freeisp": "0",
        "queryfree": "0", "use": "0",
    }
    bduss = http.cookies.get("BDUSS", "")
    out = http.json("https://pcs.baidu.com/rest/2.0/pcs/file", params=params,
                    ua=ua, cookie_override=f"BDUSS={bduss}")
    urls = [x["url"] for x in (out.get("urls") or [])]
    if not urls:
        raise RuntimeError(f"locatedownload 没拿到直链: {json.dumps(out, ensure_ascii=False)[:200]}")
    return urls


def fetch_range(url: str, start: int, end: int) -> bytes:
    req = urllib.request.Request(url)
    req.add_header("User-Agent", DL_UA)
    req.add_header("Range", f"bytes={start}-{end}")
    req.add_header("Accept-Encoding", "identity")
    with urllib.request.urlopen(req, timeout=90) as r:
        return r.read()


def list_tree(http: Http, root: str) -> list[dict]:
    """递归列出目录下所有文件（含 root 本身是文件的情况）。"""
    out = http.json("https://pan.baidu.com/api/list",
                    params={**BASE, "dir": root, "order": "name", "start": "0", "num": "1000"})
    if out.get("errno") not in (0, None):
        raise RuntimeError(f"列目录失败 errno={out.get('errno')}")
    files = []
    for e in out.get("list", []):
        if str(e.get("isdir", "0")) == "1":
            files.extend(list_tree(http, e["path"]))
        else:
            files.append({"path": e["path"], "name": e.get("server_filename"),
                          "size": int(e.get("size", 0))})
    return files


# --------------------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("url", help="分享链接（带 ?pwd=）")
    ap.add_argument("--creds", default=str(Path(__file__).resolve().parent.parent / "data/baidu_creds.json"))
    ap.add_argument("--out", default="./downloads", help="下载输出目录")
    ap.add_argument("--dest-prefix", default="/TSNX_DEMO", help="转存临时目录前缀")
    ap.add_argument("--workers", type=int, default=10, help="并发连接数")
    ap.add_argument("--speed-test", action="store_true", help="用最大文件做并发 range 测速")
    ap.add_argument("--no-delete", action="store_true", help="不删转存副本（调试用）")
    args = ap.parse_args()

    creds = load_creds(args.creds)
    log(f"[凭证] BDUSS={mask(creds.get('BDUSS'))} STOKEN={'有' if creds.get('STOKEN') else '无'} "
        f"（完整值不落日志）")
    http = Http(creds)
    surl, pwd = parse_share_url(args.url)
    if not pwd:
        raise SystemExit("链接无提取码")

    # 1. 解析：verify -> share page
    step("1 解析：share/verify + 分享页 file_list")
    verify = http.json(
        "https://pan.baidu.com/share/verify",
        params={**BASE, "surl": surl, "t": int(time.time() * 1000)},
        data={"pwd": pwd, "vcode": "", "vcode_str": ""},
        headers={"Referer": f"https://pan.baidu.com/share/init?surl={surl}&pwd={pwd}",
                 "X-Requested-With": "XMLHttpRequest"},
    )
    bdclnd = http.cookies.get("BDCLND")
    log(f"verify errno={verify.get('errno')}  BDCLND={'拿到' if bdclnd else '缺失'} "
        f"({mask(bdclnd)})")
    if verify.get("errno") != 0 or not bdclnd:
        raise SystemExit("verify 失败")
    html = http.request(f"https://pan.baidu.com/s/1{surl}", params={"pwd": pwd},
                        cookie_override=f"BDCLND={bdclnd}").decode("utf-8", "replace")
    flist = parse_file_list(html)
    sm = re.search(r'"shareid":(\d+)', html)
    shareid = sm.group(1) if sm else None
    share_uk = None
    um = re.search(r"/sharelink(\d+)-", html)
    if um:
        share_uk = um.group(1)
    if not shareid or not share_uk:
        raise SystemExit(f"没解析出 shareid/share_uk（{shareid}/{share_uk}）")
    log(f"shareid={shareid} share_uk={share_uk} 条目={len(flist)}")
    for f in flist:
        log(f"  - {f.get('server_filename')} fs_id={f.get('fs_id')} "
            f"isdir={f.get('isdir')} size={f.get('size')}")

    # 2. 建临时目录
    step("2 建目录：PCS method=mkdir")
    tmpdir = f"{args.dest_prefix}_{int(time.time())}"
    mk = http.json("https://pcs.baidu.com/rest/2.0/pcs/file",
                   params={"app_id": "266719", "method": "mkdir", "path": tmpdir},
                   ua=DL_UA, cookie_override=f"BDUSS={creds['BDUSS']}")
    log(f"mkdir errno={mk.get('errno')} path={tmpdir}")

    # 3. 转存：BDUSS + BDCLND
    step("3 转存：share/transfer（BDUSS + BDCLND）")
    fsids = json.dumps([f["fs_id"] for f in flist])
    tr = http.json(
        "https://pan.baidu.com/share/transfer",
        params={**BASE, "shareid": shareid, "from": share_uk,
                "ondup": "newcopy", "async": "2"},
        data={"fsidlist": fsids, "path": tmpdir},
        cookie_override=f"BDUSS={creds['BDUSS']}; BDCLND={bdclnd}",
    )
    log(f"transfer errno={tr.get('errno')} "
        f"info={json.dumps(tr.get('info', []), ensure_ascii=False)[:200]}")
    if tr.get("errno") != 0:
        raise SystemExit("转存失败")

    # 4. 列目录
    step("4 列目录：api/list 递归")
    for _ in range(20):
        listing = http.json("https://pan.baidu.com/api/list",
                            params={**BASE, "dir": tmpdir, "start": "0", "num": "1000"})
        if listing.get("errno") == 0 and listing.get("list"):
            break
        time.sleep(1)
    files = list_tree(http, tmpdir)
    log(f"list errno={listing.get('errno')}  文件数={len(files)}")
    for f in files:
        log(f"  - {f['name']} {f['size']/1024/1024:.1f}MB  {f['path']}")
    if not files:
        raise SystemExit("转存目录里没文件")

    # 5. 下载：选最小文件完整拉回
    step("5 下载：locatedownload -> 并发分块拉回")
    target = min(files, key=lambda f: f["size"])
    log(f"选中小文件: {target['name']} ({target['size']} B)")
    urls = locate(http, target["path"])
    log(f"locatedownload 拿到 {len(urls)} 条直链（首条 host="
        f"{urllib.parse.urlparse(urls[0]).netloc}）")
    size = target["size"]
    nchunks = max(1, (size + CHUNK - 1) // CHUNK)
    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    local = out_dir / target["name"]

    def chunk_task(i):
        s = i * CHUNK
        e = min(s + CHUNK - 1, size - 1)
        return i, fetch_range(urls[i % len(urls)], s, e)

    # 同一直链并发会被 403，连接数不能超过直链数；多出来的块由线程池排队，
    # 任一时刻一条直链上只有一个请求（i 与 i+len(urls) 不会同时在跑）。
    dl_workers = max(1, min(args.workers, len(urls)))
    t0 = time.time()
    with open(local, "wb") as fh:
        fh.truncate(size)
        with concurrent.futures.ThreadPoolExecutor(max_workers=dl_workers) as ex:
            for i, data in ex.map(chunk_task, range(nchunks)):
                fh.seek(i * CHUNK)
                fh.write(data)
    elapsed = time.time() - t0
    actual = local.stat().st_size
    log(f"下载完成: {local} size={actual}（期望 {size}）")
    log(f"下载速度: {size/1024/1024/max(elapsed,1e-6):.2f} MB/s "
        f"（{size/1024/1024:.2f}MB / {elapsed:.2f}s，{dl_workers} 连接）")
    if actual != size:
        raise SystemExit("下载大小不符")

    # 6. 并发测速（可选，用最大文件）——测速失败不应阻断删副本
    if args.speed_test and len(files) > 1:
        step("6 并发测速：最大文件 N 连接 x 4MB range")
        try:
            big = max(files, key=lambda f: f["size"])
            big_urls = locate(http, big["path"])
            log(f"测速文件: {big['name']} ({big['size']/1024/1024:.0f}MB), 直链 {len(big_urls)} 条")
            speed_n = max(1, min(args.workers, len(big_urls)))

            def speed_task(i):
                t = time.time()
                data = fetch_range(big_urls[i], i * CHUNK, (i + 1) * CHUNK - 1)
                return len(data), time.time() - t

            t0 = time.time()
            with concurrent.futures.ThreadPoolExecutor(max_workers=speed_n) as ex:
                res = list(ex.map(speed_task, range(speed_n)))
            el = time.time() - t0
            total = sum(n for n, _ in res)
            log(f"{speed_n} 连接 x {CHUNK//1024//1024}MB: "
                f"{total/1024/1024:.1f}MB / {el:.2f}s => {total/1024/1024/el:.2f} MB/s")
        except Exception as e:
            log(f"测速步骤失败（不影响主链路）: {e}")

    # 7. 删副本 + 残留核对
    step("7 删副本：PCS method=delete + 残留核对")
    if args.no_delete:
        log("--no-delete 指定，跳过删除")
        residue = None
    else:
        de = http.json("https://pcs.baidu.com/rest/2.0/pcs/file",
                       params={"app_id": "266719", "method": "delete"},
                       data={"path": tmpdir}, ua=DL_UA,
                       cookie_override=f"BDUSS={creds['BDUSS']}")
        log(f"delete errno={de.get('errno')} path={tmpdir}")
        root = http.json("https://pan.baidu.com/api/list",
                         params={**BASE, "dir": "/", "start": "0", "num": "1000"})
        names = [e.get("server_filename") for e in root.get("list", [])]
        residue = Path(tmpdir).name in names
        leftovers = [n for n in names if n.startswith(args.dest_prefix)]
        log(f"根目录残留检查: {'仍有残留!' if residue else '无残留（已清理）'}  "
            f"TSNX_DEMO 前缀目录={leftovers}")

    # 汇总
    step("汇总")
    log(f"解析=OK  转存=OK  列目录=OK({len(files)} 文件)  下载=OK({size} B)  "
        f"删副本={'OK' if not args.no_delete else '跳过'}")
    log(f"临时目录={tmpdir}  残留={'否' if residue is False else ('是' if residue else 'N/A')}  "
        f"本地文件={local}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, urllib.error.URLError) as e:
        log(f"ERROR: {e}")
        sys.exit(1)
