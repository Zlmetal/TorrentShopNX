#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""增量抓取 gamer520 移植游戏的封面，转成 368x600 竖图，存进图床并更新索引。

对每个 tools/ports_baidu.json 条目：
  - 从 source_url（/<id>.html）取文章 og:image
  - 横图模糊填充 / 竖图原样（复用 fetch_covers.to_target）
  - 落盘到图床 covers/port_<id>.jpg（断点续跑，已存在且 >2KB 跳过）
  - 把 raw URL 写进 tools/port_cover_index.json（键为文章 id）

用法: python3 tools/fetch_port_covers.py
"""

import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_covers as fc  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
PORTS = os.path.join(HERE, "ports_baidu.json")
INDEX = os.path.join(HERE, "port_cover_index.json")
RAW_BASE = "https://raw.githubusercontent.com/Zlmetal/tsnx-covers/main/covers/"
OG_RE = [
    re.compile(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', re.I),
    re.compile(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']', re.I),
]


def load(p):
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def get_og_image(article_url):
    req = urllib.request.Request(article_url, headers={"User-Agent": fc.UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        html = r.read().decode("utf-8", "ignore")
    for pat in OG_RE:
        m = pat.search(html)
        if m:
            return m.group(1).strip()
    return ""


def fetch_one(pid, article_url):
    """返回 (ok, reason)。断点续跑：已有图直接 ok。"""
    out = os.path.join(fc.OUT_DIR, f"port_{pid}.jpg")
    if os.path.exists(out) and os.path.getsize(out) > 2000:
        return True, "cached"
    og = ""
    last = "no-og"
    for attempt in range(3):
        try:
            og = get_og_image(article_url)
            if og:
                break
            last = "no-og"
        except urllib.error.HTTPError as e:
            last = f"http-{e.code}"
            if e.code in (400, 403, 404):
                break
        except Exception as e:  # noqa: BLE001
            last = "net-" + type(e).__name__
        time.sleep(1.5 * (attempt + 1))
    if not og:
        return False, last

    candidates = [fc.original_url(og), og]
    raw = None
    last = "no-image"
    for cand in candidates:
        for attempt in range(3):
            try:
                raw = fc.http_get(cand, timeout=30)
                if len(raw) < 2000:
                    raw = None
                    last = "too-small"
                    continue
                break
            except urllib.error.HTTPError as e:
                last = f"http-{e.code}"
                if e.code in (400, 401, 403, 404):
                    break
            except Exception as e:  # noqa: BLE001
                last = "net-" + type(e).__name__
            time.sleep(1.0 * (attempt + 1))
        if raw is not None:
            break
    if raw is None:
        return False, last

    try:
        im = Image.open(io.BytesIO(raw))
        im.load()
        out_im, mode = fc.to_target(im)
        out_im.save(out, "JPEG", quality=88, optimize=True)
        return True, mode
    except Exception as e:  # noqa: BLE001
        return False, "image-" + type(e).__name__


def main():
    ports = load(PORTS)
    idx = load(INDEX)
    added, cached, failed = 0, 0, []
    for p in ports:
        m = re.search(r"/(\d+)\.html", str(p.get("source_url") or ""))
        if not m:
            continue
        pid = m.group(1)
        article = str(p.get("source_url"))
        ok, reason = fetch_one(pid, article)
        if ok:
            if reason == "cached":
                cached += 1
            else:
                added += 1
            key = pid
            url = RAW_BASE + f"port_{pid}.jpg"
            if key not in idx:
                idx[key] = {"c": url}
        else:
            failed.append((pid, p.get("title", ""), reason))
    with open(INDEX, "w", encoding="utf-8") as f:
        json.dump(idx, f, ensure_ascii=False, indent=1, sort_keys=True)
    print(f"新下载 {added}，缓存跳过 {cached}，失败 {len(failed)}，索引现有 {len(idx)} 键")
    for pid, title, reason in failed:
        print(f"  失败 {pid} {title[:30]} -> {reason}")


if __name__ == "__main__":
    main()
