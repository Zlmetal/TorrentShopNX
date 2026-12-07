#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下载 /tmp/gamemall_plan.json 里 safe 命中的 GameMall 封面 -> 368x600 -> 图床仓库。

复用 fetch_covers.py 的 http_get / to_target（竖图 portrait-fit，横图模糊填充）。
命名 gm_<gamid>.jpg，与现有 ns_<gid>.jpg 不冲突。
输出:
  /tmp/tsnx-covers/covers/gm_<id>.jpg
  /tmp/cover_build/manifest_gm.json
  /tmp/cover_build/failed_gm.json
"""
import io
import json
import os
import sys
import threading
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed

from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_covers as fc  # noqa: E402

PLAN = "/tmp/gamemall_plan.json"
MANIFEST = "/tmp/cover_build/manifest_gm.json"
FAILED = "/tmp/cover_build/failed_gm.json"
_lock = threading.Lock()
manifest = {}
failed = []


def job(p):
    gid = str(p["gm_id"])
    name = "gm_" + gid
    out = os.path.join(fc.OUT_DIR, name + ".jpg")
    if os.path.exists(out) and os.path.getsize(out) > 2000:
        with _lock:
            manifest[name] = {"url": p["cover"], "mode": "cached", "title": p["title"]}
        return name, "cached"
    url = p["cover"]
    raw = None
    reason = None
    for attempt in range(3):
        try:
            raw = fc.http_get(url, timeout=35)
            if len(raw) < 2000:
                reason = "too-small"
                raw = None
            else:
                break
        except urllib.error.HTTPError as e:
            reason = f"http-{e.code}"
            if e.code in (400, 401, 403, 404):
                break
        except Exception as e:  # noqa: BLE001
            reason = "net-" + type(e).__name__
    if raw is None:
        with _lock:
            failed.append({"name": name, "title": p["title"], "url": url, "reason": reason})
        return name, "FAIL:" + str(reason)
    try:
        im = Image.open(io.BytesIO(raw))
        im.load()
        target, mode = fc.to_target(im)
        os.makedirs(fc.OUT_DIR, exist_ok=True)
        target.save(out, "JPEG", quality=88, optimize=True)
        with _lock:
            manifest[name] = {
                "url": url, "mode": mode, "title": p["title"],
                "src_size": list(im.size), "out_size": [fc.TARGET_W, fc.TARGET_H],
                "bytes": os.path.getsize(out),
            }
        return name, mode
    except Exception as e:  # noqa: BLE001
        with _lock:
            failed.append({"name": name, "title": p["title"], "url": url,
                           "reason": "img-" + type(e).__name__ + ":" + str(e)[:60]})
        return name, "FAIL:img"


def main():
    plan = json.load(open(PLAN, encoding="utf-8"))
    safe = [p for p in plan if p.get("verdict") == "safe" and p.get("cover")]
    print(f"safe with cover: {len(safe)}")
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(job, p) for p in safe]
        for f in as_completed(futs):
            name, status = f.result()
            print(f"  {name}: {status}")
    os.makedirs("/tmp/cover_build", exist_ok=True)
    json.dump(manifest, open(MANIFEST, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    json.dump(failed, open(FAILED, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n落盘 {len(manifest)}，失败 {len(failed)}")
    for x in failed:
        print("  FAIL", x["name"], x["reason"])


if __name__ == "__main__":
    main()
