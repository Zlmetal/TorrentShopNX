#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下载源封面 -> 转 368x600（横图模糊填充 / 竖图原样）-> 存到图床仓库目录。

用法:
  python3 tools/fetch_covers.py --sample 40     # 抽样报告（尺寸/宽高比/来源域名）
  python3 tools/fetch_covers.py                 # 全量（断点续跑：目标文件已存在则跳过）
  python3 tools/fetch_covers.py --workers 10 --retry 2

输出:
  /tmp/tsnx-covers/covers/<name>.jpg
  /tmp/cover_build/manifest.json   {name: {...}}  成功清单
  /tmp/cover_build/failed.json     [{...}]        失败清单（含原因分类）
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
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from PIL import Image, ImageEnhance, ImageFilter

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/120.0.0.0 Safari/537.36")
TARGET_W, TARGET_H = 368, 600
PORTRAIT_RATIO = 0.75  # 宽/高 >= 0.75 视为竖图或近方图，直接使用
# 图床仓库位置：CI 里由 COVER_REPO_DIR 指向 checkout 下来的图床仓库；本地默认 /tmp/tsnx-covers。
COVER_REPO_DIR = os.environ.get("COVER_REPO_DIR", "/tmp/tsnx-covers")
OUT_DIR = os.path.join(COVER_REPO_DIR, "covers")
BUILD_DIR = "/tmp/cover_build"
MANIFEST = os.path.join(BUILD_DIR, "manifest.json")
FAILED = os.path.join(BUILD_DIR, "failed.json")
DL_DIR = os.path.join(BUILD_DIR, "raw")

_lock = threading.Lock()
manifest = {}
failed = []
done = 0


def http_get(url, timeout=30):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def original_url(u):
    """assets.nintendo.com 是 Cloudinary：去掉 /image/upload/ 后的变换段拿原图。"""
    if "assets.nintendo.com/image/upload/" in u:
        return re.sub(r"(image/upload/)(?:[^/]+/)+?(store/)", r"\1\2", u)
    return u


def blur_fill(im):
    """横图 -> 368x600：模糊铺底 + 压暗 + 原图按宽等比居中贴上。"""
    im = im.convert("RGB")
    w, h = im.size
    # 铺底：等比放大覆盖
    scale = max(TARGET_W / w, TARGET_H / h)
    bw, bh = max(1, round(w * scale)), max(1, round(h * scale))
    bg = im.resize((bw, bh), Image.LANCZOS)
    left = (bw - TARGET_W) // 2
    top = (bh - TARGET_H) // 2
    bg = bg.crop((left, top, left + TARGET_W, top + TARGET_H))
    bg = bg.filter(ImageFilter.GaussianBlur(16))
    bg = ImageEnhance.Brightness(bg).enhance(0.38)
    # 前景：按宽度等比缩到 368 宽
    fw = TARGET_W
    fh = max(1, round(h * TARGET_W / w))
    if fh > TARGET_H:
        fh = TARGET_H
        fw = max(1, round(w * TARGET_H / h))
    fg = im.resize((fw, fh), Image.LANCZOS)
    bg.paste(fg, ((TARGET_W - fw) // 2, (TARGET_H - fh) // 2))
    return bg


def to_target(im):
    """返回 (图, 处理方式)。

    竖图/近方图（宽/高 <= PORTRAIT_RATIO，目标 368x600 自身是 0.613）直接用：
    等比放大覆盖后居中裁到 368x600（Langegen 那批本身就是 368x600，等于原样）。
    其余（横图）走模糊填充。
    """
    im = im.convert("RGB")
    w, h = im.size
    if w / h <= PORTRAIT_RATIO:
        if (w, h) == (TARGET_W, TARGET_H):
            return im, "as-is"
        scale = max(TARGET_W / w, TARGET_H / h)
        bw, bh = max(1, round(w * scale)), max(1, round(h * scale))
        big = im.resize((bw, bh), Image.LANCZOS)
        left = (bw - TARGET_W) // 2
        top = (bh - TARGET_H) // 2
        return big.crop((left, top, left + TARGET_W, top + TARGET_H)), "portrait-fit"
    return blur_fill(im), "blur-fill"


def job(item):
    global done
    name, url, meta = item["name"], item["url"], item
    out = os.path.join(OUT_DIR, name + ".jpg")
    if os.path.exists(out) and os.path.getsize(out) > 2000:
        with _lock:
            done += 1
            manifest.setdefault(name, {"url": url, "mode": "cached", **meta})
        return
    reason = None
    raw = None
    src = original_url(url)
    # 备选：Cloudinary 去掉变换段若 404，退回带变换段的原 URL（仍是大图）
    candidates = [src] + ([url] if src != url else [])
    for attempt in range(3):
        for cand in candidates:
            try:
                raw = http_get(cand)
                if len(raw) < 2000:
                    reason = "too-small"
                    raw = None
                    continue
                src = cand
                break
            except urllib.error.HTTPError as e:
                reason = f"http-{e.code}"
                if e.code in (400, 401, 403):
                    break
            except Exception as e:  # noqa: BLE001
                reason = "net-" + type(e).__name__
        if raw is not None:
            break
        time.sleep(1.5 * (attempt + 1))
    if raw is None:
        with _lock:
            done += 1
            failed.append({"name": name, "url": url, "src": src, "reason": reason or "unknown"})
            print(f"  FAIL {name} {reason} {src[:90]}", flush=True)
        return
    try:
        im = Image.open(io.BytesIO(raw))
        im.load()
        sw, sh = im.size
        out_im, mode = to_target(im)
        out_im.save(out, "JPEG", quality=88, optimize=True)
        with _lock:
            done += 1
            manifest[name] = {"url": url, "src": src, "mode": mode,
                              "src_size": [sw, sh], "out_size": list(out_im.size),
                              "bytes": os.path.getsize(out), **{k: v for k, v in meta.items() if k not in ("name", "url")}}
    except Exception as e:  # noqa: BLE001
        with _lock:
            done += 1
            failed.append({"name": name, "url": url, "src": src, "reason": "decode-" + type(e).__name__})
            print(f"  FAIL {name} decode {type(e).__name__}", flush=True)


def build_items():
    items = []
    for x in json.load(open("/tmp/plan_ns.json")):
        items.append({"name": f"ns_{x['gid']}", "url": x["cover"], "kind": "ns",
                      "gid": x["gid"], "cn": x.get("cn"), "en": x.get("en")})
    for x in json.load(open("/tmp/plan_prefix.json")):
        tid = x.get("title_id") or os.path.splitext(os.path.basename(x["cover"]))[0]
        items.append({"name": f"lg_{tid}", "url": x["cover"], "kind": "prefix",
                      "title_id": x.get("title_id"), "cn": x.get("cn"), "en": x.get("en")})
    return items


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", type=int, default=0)
    ap.add_argument("--workers", type=int, default=10)
    ap.add_argument("--retry", type=int, default=2)
    ap.add_argument("--ns-only", action="store_true")
    ap.add_argument("--prefix-only", action="store_true")
    a = ap.parse_args()

    os.makedirs(OUT_DIR, exist_ok=True)
    os.makedirs(BUILD_DIR, exist_ok=True)
    items = build_items()
    if a.ns_only:
        items = [i for i in items if i["kind"] == "ns"]
    if a.prefix_only:
        items = [i for i in items if i["kind"] == "prefix"]
    if a.sample:
        import random
        random.seed(7)
        items = random.sample(items, min(a.sample, len(items)))
        print(f"抽样 {len(items)} 条（不写 manifest）")
    total = len(items)
    print(f"待处理 {total} 条 -> {OUT_DIR}", flush=True)

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        list(ex.map(job, items))
    print(f"完成 {done}/{total}  用时 {time.time()-t0:.1f}s  失败 {len(failed)}", flush=True)

    if a.sample:
        import collections
        c = collections.Counter(m.get("mode") for m in manifest.values())
        r = collections.Counter("portrait" if m["src_size"][0] / m["src_size"][1] <= PORTRAIT_RATIO else "landscape"
                                for m in manifest.values() if "src_size" in m)
        print("处理方式:", dict(c))
        print("源图方向:", dict(r))
        for m in list(manifest.values())[:8]:
            print("  ", m["src_size"], m["mode"], m["url"][:80])
        return

    json.dump(manifest, open(MANIFEST, "w"), ensure_ascii=False, indent=1)
    json.dump(failed, open(FAILED, "w"), ensure_ascii=False, indent=1)
    import collections
    print("失败原因:", dict(collections.Counter(f["reason"] for f in failed)))


if __name__ == "__main__":
    main()
