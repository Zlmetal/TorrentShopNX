#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 Langegen/switch-game-collection 生成封面索引。

上游仓库根目录有两份全量目录（各 7374 条，字段含 title / title_id / cover）:
    EN_catalog.json
    ZH_Hans_catalog.json
cover 一律是 https://raw.githubusercontent.com/Langegen/switch-game-collection/main/covers/<topic_id>.jpg

产出两份文件:
    tools/cover_index.json          {归一化名: {"c": cover_url, "t": title_id}}   供 build_baidu_catalog.py 回填目录
    resources/cover_by_title_id.json {title_id: cover_url}                        供 Switch 运行时给合集卡片兜底取封面

用法:
    python tools/build_cover_index.py                 # 下载 + 生成
    python tools/build_cover_index.py --cache /tmp    # 复用已下载的 EN_catalog.json / ZH_Hans_catalog.json
"""
import argparse
import html
import json
import os
import re
import sys
import unicodedata
import urllib.request

BASE = "https://raw.githubusercontent.com/Langegen/switch-game-collection/refs/heads/main/"
SOURCES = ("EN_catalog.json", "ZH_Hans_catalog.json")

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)


def normalize_name(s):
    """HTML 实体解码 -> NFKC -> 去 [...] 与 (...) -> 小写 -> 去撇号 -> 只留 a-z0-9 与中日韩汉字。"""
    s = html.unescape(str(s))
    s = unicodedata.normalize("NFKC", s)
    s = re.sub(r"\[[^\]]*\]", " ", s)
    s = re.sub(r"\([^)]*\)", " ", s)
    s = s.lower()
    s = re.sub(r"['’`]", "", s)
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", s)


def is_title_id(s):
    return bool(re.fullmatch(r"[0-9a-f]{16}", s or ""))


def load_catalog(name, cache_dir):
    if cache_dir:
        p = os.path.join(cache_dir, name)
        if os.path.exists(p) and os.path.getsize(p) > 1024:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
    print(f"下载 {BASE}{name} ...", flush=True)
    req = urllib.request.Request(BASE + name, headers={"User-Agent": "TorrentShopNX-build"})
    with urllib.request.urlopen(req, timeout=180) as r:
        body = r.read()
    if cache_dir:
        os.makedirs(cache_dir, exist_ok=True)
        with open(os.path.join(cache_dir, name), "wb") as f:
            f.write(body)
    return json.loads(body.decode("utf-8"))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cache", help="已下载 EN_catalog.json / ZH_Hans_catalog.json 的目录（复用，免重下）")
    ap.add_argument("--out-name", default=os.path.join(HERE, "cover_index.json"))
    ap.add_argument("--out-tid", default=os.path.join(REPO, "resources", "cover_by_title_id.json"))
    args = ap.parse_args()

    by_name = {}
    by_tid = {}
    total = 0
    for src in SOURCES:
        try:
            cat = load_catalog(src, args.cache)
        except Exception as e:  # noqa: BLE001
            sys.exit(f"加载 {src} 失败: {e}")
        total += len(cat)
        for g in cat:
            cover = (g.get("cover") or "").strip()
            if not cover or "{" in cover or "}" in cover:
                continue
            tid = str(g.get("title_id") or "").strip().lower()
            if is_title_id(tid):
                by_tid.setdefault(tid, cover)
            key = normalize_name(g.get("title"))
            if len(key) >= 3:
                # 优先保留带 title_id 的记录，方便回填
                cur = by_name.get(key)
                if cur is None or (not cur.get("t") and tid):
                    by_name[key] = {"c": cover, "t": tid if is_title_id(tid) else ""}

    def dump(path, obj):
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("{\n" + ",\n".join(
                f"{json.dumps(k, ensure_ascii=False)}:{json.dumps(v, ensure_ascii=False, separators=(',', ':'))}"
                for k, v in sorted(obj.items())
            ) + "\n}\n")
        os.replace(tmp, path)
        with open(path, encoding="utf-8") as f:
            assert len(json.load(f)) == len(obj), "回读条数不一致"
        return os.path.getsize(path)

    s1 = dump(args.out_name, by_name)
    s2 = dump(args.out_tid, by_tid)
    print(f"上游条目 {total} -> 名字键 {len(by_name)} ({s1/1024/1024:.2f} MB) -> {args.out_name}")
    print(f"           title_id 键 {len(by_tid)} ({s2/1024/1024:.2f} MB) -> {args.out_tid}")


if __name__ == "__main__":
    main()
