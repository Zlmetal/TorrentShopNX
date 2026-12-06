#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""处理 agent-11 逐条分析出的 374 条空封面：status in (H,M) 且有 cover 的下载->转竖->上图床。

输入: /tmp/final_rows.json（agent-11 结构化结果，374 条）
复用 fetch_covers 的 http_get/original_url/to_target/manifest（转竖规格 368x600，横图模糊填充）。
把新图床 URL 写进 tools/cover_index_ns.json，供 build_baidu_catalog.py 重建目录时命中。

用法:
    python3 tools/fetch_covers_analysis.py --dry-run   # 只验证 140 条 URL 可下载性
    python3 tools/fetch_covers_analysis.py             # 下载 + 转竖 + 写索引
"""
import argparse
import io
import json
import os
import re
import sys
import threading
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor

from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_covers as fc
import build_baidu_catalog as bc

HERE = os.path.dirname(os.path.abspath(__file__))
ROWS = "/tmp/final_rows.json"
NS_INDEX = os.path.join(HERE, "cover_index_ns.json")
RAW_BASE = "https://raw.githubusercontent.com/Zlmetal/tsnx-covers/main/covers/"

_lock = threading.Lock()
done = 0
fails = []
ok_meta = {}


def parse_title(t):
    """我方目录 title = '中文 (英文)'，拆出 cn / en。"""
    m = re.match(r"^(.*?)\s+\((.*)\)$", t)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return t, ""


def build_plan(rows):
    plan = []
    for r in rows:
        if r.get("status") not in ("H", "M"):
            continue
        cover = (r.get("cover") or "").strip()
        if not cover:
            continue
        cn, en = parse_title(r["title"])
        src = fc.original_url(cover)
        plan.append({
            "name": "an_" + r["tag"].lower(),
            "cover": cover,
            "candidates": list(dict.fromkeys([src, cover])),
            "cn": cn, "en": en, "gid": r.get("gid", ""),
            "tag": r["tag"], "status": r["status"], "reason": r.get("reason", ""),
        })
    return plan


def pick_source(x):
    """返回 (raw_bytes, used_url) 或 (None, last_reason)。"""
    last = "no-candidate"
    for attempt in range(3):
        for cand in x["candidates"]:
            try:
                raw = fc.http_get(cand, timeout=30)
                if len(raw) < 2000:
                    last = "too-small"
                    raw = None
                    continue
                return raw, cand
            except urllib.error.HTTPError as e:
                last = f"http-{e.code}"
                if e.code in (400, 401, 403, 404):
                    break
            except Exception as e:  # noqa: BLE001
                last = "net-" + type(e).__name__
        time.sleep(1.2 * (attempt + 1))
    return None, last


def verify_job(x):
    raw, used = pick_source(x)
    with _lock:
        if raw is None:
            fails.append({"tag": x["tag"], "title": x["cn"], "reason": used, "url": x["cover"]})
        else:
            ok_meta[x["tag"]] = {"size": len(raw), "used": used}
    return raw is not None


def dl_job(x):
    global done
    name = x["name"]
    out = os.path.join(fc.OUT_DIR, name + ".jpg")
    if os.path.exists(out) and os.path.getsize(out) > 2000:
        with _lock:
            done += 1
            ok_meta[x["tag"]] = {"cached": True, "mode": "cached"}
        return True
    raw, used = pick_source(x)
    if raw is None:
        with _lock:
            done += 1
            fails.append({"tag": x["tag"], "title": x["cn"], "reason": used, "url": x["cover"]})
        return False
    try:
        im = Image.open(io.BytesIO(raw))
        im.load()
        sw, sh = im.size
        out_im, mode = fc.to_target(im)
        out_im.save(out, "JPEG", quality=88, optimize=True)
        with _lock:
            fc.manifest[name] = {
                "url": x["cover"], "src": used, "mode": mode,
                "src_size": [sw, sh], "out_size": list(out_im.size),
                "bytes": os.path.getsize(out), "kind": "analysis",
                "cn": x["cn"], "en": x["en"], "tag": x["tag"], "status": x["status"],
            }
            ok_meta[x["tag"]] = {"size": len(raw), "used": used, "mode": mode,
                                 "src_size": [sw, sh], "out_size": list(out_im.size)}
            done += 1
        return True
    except Exception as e:  # noqa: BLE001
        with _lock:
            done += 1
            fails.append({"tag": x["tag"], "title": x["cn"],
                          "reason": "decode-" + type(e).__name__, "url": x["cover"]})
        return False


def write_ns_index(plan):
    """把成功条目按 cover_keys(en/cn) 写进 cover_index_ns.json（setdefault 不覆盖已有）。"""
    idx = bc.load_ns_index()
    added = 0
    for x in plan:
        tag = x["tag"]
        meta = ok_meta.get(tag)
        if not meta:
            continue
        cover_url = RAW_BASE + x["name"] + ".jpg"
        keys = []
        for raw in (x["en"], x["cn"]):
            for k in bc.cover_keys(raw):
                if k not in keys:
                    keys.append(k)
        for k in keys:
            if k not in idx:
                idx[k] = {"c": cover_url, "t": x["gid"] if re.fullmatch(r"[0-9a-f]{16}", x["gid"] or "") else ""}
                added += 1
    tmp = NS_INDEX + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(idx, f, ensure_ascii=False, indent=0, sort_keys=True)
    os.replace(tmp, NS_INDEX)
    return added, len(idx)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    rows = json.load(open(ROWS, encoding="utf-8"))
    plan = build_plan(rows)
    print(f"待处理 {len(plan)} 条（H+M 有 cover）", flush=True)

    t0 = time.time()
    if args.dry_run:
        with ThreadPoolExecutor(max_workers=10) as ex:
            list(ex.map(verify_job, plan))
        ok = len(ok_meta)
        print(f"[dry-run] 可下载 {ok}/{len(plan)} 用时 {time.time()-t0:.1f}s", flush=True)
        import collections
        print("失败原因:", dict(collections.Counter(f["reason"] for f in fails)), flush=True)
        for f in fails[:20]:
            print("  FAIL", f["tag"], f["title"][:30], f["reason"], flush=True)
        return

    os.makedirs(fc.OUT_DIR, exist_ok=True)
    fc.manifest.clear()
    if os.path.exists(fc.MANIFEST):
        fc.manifest.update(json.load(open(fc.MANIFEST, encoding="utf-8")))
    with ThreadPoolExecutor(max_workers=10) as ex:
        list(ex.map(dl_job, plan))
    print(f"完成 {done}/{len(plan)} 用时 {time.time()-t0:.1f}s 失败 {len(fails)}", flush=True)
    import collections
    print("失败原因:", dict(collections.Counter(f["reason"] for f in fails)), flush=True)
    json.dump(fc.manifest, open(fc.MANIFEST, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    json.dump(fails, open("/tmp/cover_build/failed_analysis.json", "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    added, total = write_ns_index(plan)
    print(f"cover_index_ns.json 新增 {added} 键，总计 {total}", flush=True)


if __name__ == "__main__":
    main()
