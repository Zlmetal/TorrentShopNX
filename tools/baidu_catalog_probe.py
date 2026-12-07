#!/usr/bin/env python3
"""小规模验证：匿名抓取百度分享页，从外层目录名提取 title_id（编号）。

不登录、不需要 BDUSS：share/verify + 分享页只需 BDCLND。
只能拿到分享的外层目录名（形如 [Game][0100EF802631A000]），
**列不出子目录里的版本号/金手指/mod 文件**（那些接口要登录态 bdstoken）。

用法：
  python3 tools/baidu_catalog_probe.py --limit 30
  python3 tools/baidu_catalog_probe.py --limit 30 --offset 100 --out /tmp/probe30.json

输出每条：{title, url, dirs, title_ids, names}
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from baidu_pipeline import Http, BASE, parse_share_url, parse_file_list  # noqa: E402

TID_RE = re.compile(r"\[(0100[0-9A-F]{12})\]", re.I)


def probe(http: Http, url: str) -> dict:
    surl, pwd = parse_share_url(url)
    # 1. verify（匿名，拿 BDCLND）
    verify = http.json(
        "https://pan.baidu.com/share/verify",
        params={**BASE, "surl": surl, "t": int(time.time() * 1000)},
        data={"pwd": pwd or "", "vcode": "", "vcode_str": ""},
        headers={"Referer": f"https://pan.baidu.com/share/init?surl={surl}&pwd={pwd}",
                 "X-Requested-With": "XMLHttpRequest"},
    )
    if verify.get("errno") != 0:
        return {"errno": verify.get("errno"), "stage": "verify"}
    bdclnd = http.cookies.get("BDCLND")
    if not bdclnd:
        return {"errno": "no-bdclnd", "stage": "verify"}

    # 2. 抓分享页（只带 BDCLND，绝不带 BDUSS）
    html = http.request(f"https://pan.baidu.com/s/1{surl}", params={"pwd": pwd},
                        cookie_override=f"BDCLND={bdclnd}").decode("utf-8", "replace")
    flist = parse_file_list(html)
    names = [f.get("server_filename", "") for f in flist]
    tids = [m.group(1).upper() for n in names for m in [TID_RE.search(n)] if m]
    return {"errno": 0, "dirs": len(flist), "title_ids": tids, "names": names}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    cat = Path(__file__).resolve().parent.parent / "data/catalog_baidu_cn.json"
    ap.add_argument("--catalog", default=str(cat))
    ap.add_argument("--limit", type=int, default=30)
    ap.add_argument("--offset", type=int, default=0)
    ap.add_argument("--delay", type=float, default=0.4, help="每条间隔秒（防风控）")
    ap.add_argument("--out", default=None, help="结果写 JSON（默认只打印）")
    args = ap.parse_args()

    data = json.loads(Path(args.catalog).read_text(encoding="utf-8"))
    subset = data[args.offset: args.offset + args.limit]
    http = Http({})  # 匿名：每次 verify 会补 BAIDUID/BDCLND
    results = []
    ok = 0
    for i, item in enumerate(subset):
        try:
            r = probe(http, item["magnet"])
            rec = {"title": item["title"], "url": item["magnet"], **r}
        except Exception as e:  # noqa: BLE001
            rec = {"title": item["title"], "url": item["magnet"],
                   "errno": "exc", "stage": str(e)[:120]}
        results.append(rec)
        if rec.get("errno") == 0 and rec.get("title_ids"):
            ok += 1
        flag = "OK" if rec.get("errno") == 0 and rec.get("title_ids") else "!!"
        tids = ",".join(rec.get("title_ids") or []) or "-"
        print(f"[{i+1:02d}] {flag} tid={tids:18} {rec['title'][:40]}", flush=True)
        time.sleep(args.delay)

    print(f"\n提取成功 {ok}/{len(results)}", flush=True)
    if args.out:
        Path(args.out).write_text(json.dumps(results, ensure_ascii=False, indent=1),
                                  encoding="utf-8")
        print(f"结果已写 {args.out}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
