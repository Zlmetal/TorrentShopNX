#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""探测 GameMall 公开搜索 API 对 250 条无封面游戏的命中质量。

只读探测：把原始命中结果存 /tmp/gamemall_hits.json，不下载图、不改任何文件。
"""
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from build_baidu_catalog import normalize_name, cover_keys  # noqa: E402

API = "https://www.gamemall.org/api/games/search?q="
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/120.0.0.0 Safari/537.36")
LIST = "/tmp/tsnx/tools/nocover_250.json"
OUT = "/tmp/gamemall_hits.json"

# GameMall 的 name 字段常带版本尾巴，先剥掉再比对
NOISE = [
    r"\s*[–—-]\s*v?\d+(\.\d+)*.*$", r"\s*\+\s*.*$", r"\s*for\s+PC.*$",
    r"\s*\(.*?\)\s*$", r"\s*\[.*?\]\s*$",
]


def clean_name(s):
    s = str(s or "")
    for pat in NOISE:
        s = re.sub(pat, " ", s, flags=re.I)
    return s.strip()


def titles_of(entry):
    """从目录条目 title 里拆中文名/英文名。"""
    raw = str(entry.get("title") or "").strip()
    m = re.match(r"^(.*?)\s*\(([^()]*)\)\s*$", raw)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return raw, ""


def search(q, retry=2):
    url = API + urllib.parse.quote(q)
    for i in range(retry + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=25) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except Exception as e:
            if i == retry:
                return {"error": f"{type(e).__name__}: {e}"}
            time.sleep(1 + i)


def job(i):
    e = ENTRIES[i]
    cn, en = titles_of(e)
    queries = []
    for q in (en, cn, e.get("title")):
        q = clean_name(q)
        if len(q) >= 2 and q not in queries:
            queries.append(q)
    out = {"i": i, "title": e.get("title"), "cn": cn, "en": en, "queries": {}, "candidates": []}
    for q in queries[:3]:
        res = search(q)
        out["queries"][q] = res if "error" in res else {"total": res.get("totalGames", 0), "n": len(res.get("games", []))}
        for g in res.get("games", []) or []:
            out["candidates"].append({k: g.get(k) for k in ("id", "name", "name_zh", "cover", "release_date", "platforms")})
    # 去重
    seen = set()
    cands = []
    for c in out["candidates"]:
        if c["id"] in seen:
            continue
        seen.add(c["id"])
        cands.append(c)
    out["candidates"] = cands
    return out


ENTRIES = json.load(open(LIST, encoding="utf-8"))


def main():
    results = [None] * len(ENTRIES)
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=5) as ex:
        futs = {ex.submit(job, i): i for i in range(len(ENTRIES))}
        for n, f in enumerate(as_completed(futs), 1):
            i = futs[f]
            try:
                results[i] = f.result()
            except Exception as e:
                results[i] = {"i": i, "error": str(e)}
            if n % 50 == 0:
                print(f"{n}/250  {time.time()-t0:.0f}s", flush=True)
    json.dump(results, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    # 统计严格匹配
    exact = 0
    for r in results:
        keys = set()
        for raw in (r.get("cn"), r.get("en")):
            keys.update(cover_keys(raw))
        hit = False
        for c in r.get("candidates", []):
            for raw in (c.get("name"), c.get("name_zh")):
                ck = cover_keys(clean_name(raw))
                if any(k in keys for k in ck):
                    hit = True
                    break
            if hit:
                break
        if hit:
            exact += 1
    print(f"done in {time.time()-t0:.0f}s, strict-ish hits {exact}/{len(results)}, saved {OUT}")


if __name__ == "__main__":
    main()
