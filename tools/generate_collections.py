#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 TorrentShopNX 自有名单（resources/collections/*.json）。

规则（用户 m13369 拍板）：
  - new_release  : 按飞书「发售日期」+ 移植游戏「爬取日期」倒序，取前 N 条（目录真实条目）。
  - top_100 / 各分类精选 : 沿用上游 Langegen 名单，逐条按 C++ matchWithIndex 同款逻辑
                          匹配本地目录，剔除目录中不存在的游戏，其余原样保留。
  - ports_homebrew : C++ 本地实时筛 isHomebrewGame，不出 JSON（见 collections_manager.cpp:117）。

匹配逻辑必须与 source/catalog/collections_manager.cpp 的 buildMatchIndex/matchWithIndex
以及 source/GameData.hpp 的 cleanTitle/normalizeForMatch/parseTitleIdFromString 严格一致，
否则生成的名单在客户端显示时命不中对应游戏。

用法:
    python tools/generate_collections.py              # 抓上游 -> 生成（CI 用）
    python tools/generate_collections.py --no-fetch   # 用本地 collections_raw/ 缓存生成
"""
import argparse
import json
import os
import re
import sys
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(REPO, "tools")
CATALOG = os.path.join(REPO, "resources", "catalog_baidu_cn.json")
RAW_DIR = os.path.join(TOOLS, "collections_raw")
OUT_DIR = os.path.join(REPO, "resources", "collections")

UPSTREAM_BASE = ("https://raw.githubusercontent.com/Langegen/"
                 "switch-game-collection/refs/heads/main/")
# 上游有 JSON 的名单；ports_homebrew 上游无文件且走本地实时筛，排除。
LIST_IDS = [
    "top_100", "action_adventure", "arcade", "horror", "metroidvania",
    "party_multiplayer", "platformers", "puzzles", "racing",
    "roguelike_roguelite", "rpg_jrpg", "shooters", "simulation_cozy",
    "sports", "strategy_tactics", "visual_novels",
]
NEW_RELEASE_COUNT = 14   # 与上游 new_release.json 条数一致
HEX = set("0123456789abcdef")


# ---------- C++ 匹配逻辑的 Python 复刻 ----------
def clean_title(title):
    """GameData.hpp:118 cleanTitle —— 第一个 '[' 处截断（pos==0 走 cleanRetroTitle）。"""
    pos = title.find("[")
    if pos == -1:
        return title
    if pos == 0:
        return _clean_retro_title(title)
    cleaned = title[:pos].rstrip()
    return cleaned if cleaned else _clean_retro_title(title)


def _clean_retro_title(title):
    """GameData.hpp:83 cleanRetroTitle 简化版：仅处理 [TID] 前缀形如 [0100...] 的 Retro 标题。
    目录里没有以 '[' 开头的标题，这里保留原串即可（与 C++ 兜底行为一致）。"""
    return title


def normalize_for_match(s):
    """collections_manager.cpp:65 normalizeForMatch —— 对 UTF-8 字节操作。"""
    out = bytearray()
    prev_space = False
    for c in s.encode("utf-8"):
        ch = c + 32 if 65 <= c <= 90 else c          # tolower (ASCII)
        keep = (97 <= ch <= 122) or (48 <= ch <= 57) or ch >= 0x80
        if keep:
            out.append(ch)
            prev_space = False
        elif not prev_space and out:
            out.append(0x20)
            prev_space = True
    while out and out[-1] == 0x20:
        out.pop()
    return out.decode("utf-8", errors="replace")


def parse_tid_from_title(text):
    """GameData.hpp:1884 parseTitleIdFromString —— 从 [16hex] 提取 title id。"""
    start = text.find("[")
    while start != -1:
        end = text.find("]", start)
        if end == -1:
            break
        inner = text[start + 1:end]
        if len(inner) == 16 and all(c in HEX or c in "ABCDEF" for c in inner):
            try:
                return int(inner, 16)
            except ValueError:
                pass
        start = text.find("[", end)
    return 0


def is_hex16(s):
    return len(s) == 16 and all(c in HEX for c in s)


def build_index(games):
    """collections_manager.cpp:199 buildMatchIndex。"""
    by_tid, by_norm, pairs = {}, {}, []
    for g in games:
        gid = str(g.get("title_id") or "").lower()
        if is_hex16(gid):
            by_tid.setdefault(int(gid, 16), g)
        ptid = parse_tid_from_title(str(g.get("title") or ""))
        if ptid:
            by_tid.setdefault(ptid, g)
        nc = normalize_for_match(clean_title(str(g.get("title") or "")))
        if nc:
            by_norm.setdefault(nc, g)
            pairs.append((nc, g))
    return by_tid, by_norm, pairs


def match_with_index(entry, index):
    """collections_manager.cpp:245 matchWithIndex —— 返回匹配的目录条目或 None。"""
    by_tid, by_norm, pairs = index
    tid = str(entry.get("title_id") or "").lower()
    if is_hex16(tid):
        g = by_tid.get(int(tid, 16))
        if g:
            return g
    nt = normalize_for_match(str(entry.get("title") or ""))
    if not nt:
        return None
    if nt in by_norm:
        return by_norm[nt]
    nt_clean = normalize_for_match(clean_title(str(entry.get("title") or "")))
    if nt_clean and nt_clean != nt and nt_clean in by_norm:
        return by_norm[nt_clean]
    # 模糊（token）
    tokens = nt.split()
    best, best_score = None, 0
    for nc, g in pairs:
        score = 0
        if len(nt) >= 6 and nt in nc:
            score = 500 + len(nt)
        elif len(nc) >= 6 and nc in nt:
            score = 300 + len(nc)
        elif len(tokens) >= 2:
            matched = sum(1 for t in tokens if len(t) >= 3 and t in nc)
            if matched >= 2 and matched * 2 >= len(tokens):
                score = matched * 100
        if score > best_score:
            best_score, best = score, g
    return best


# ---------- 数据加载 ----------
def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def fetch_upstream():
    os.makedirs(RAW_DIR, exist_ok=True)
    ok = fail = 0
    for lid in LIST_IDS + ["new_release"]:
        url = UPSTREAM_BASE + lid + ".json"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=30) as r:
                data = r.read()
            obj = json.loads(data)
            if not isinstance(obj, list):
                raise ValueError("root not array")
            with open(os.path.join(RAW_DIR, lid + ".json"), "w", encoding="utf-8") as f:
                json.dump(obj, f, ensure_ascii=False, indent=1)
            ok += 1
        except Exception as e:
            print(f"  fetch {lid}: FAIL ({e})", file=sys.stderr)
            fail += 1
    print(f"upstream fetch: {ok} ok, {fail} fail")
    return fail == 0


def entry_date(e):
    """返回 YYYYMMDD 字符串用于排序；无日期返回 ''。

    优先级：publish_date（移植文章发布时间）> 飞书发售日期 > crawl_date（爬取日兜底）。
    注意：不能让 crawl_date（今天）压过真实发售日，否则新爬的老移植游戏会霸占「最新发布」。
    """
    pub = str(e.get("publish_date") or "").replace("-", "")[:8]
    if re.match(r"^\d{8}$", pub):
        return pub
    m = re.search(r"发售:\s*(\d{8})", str(e.get("description") or ""))
    if m:
        return m.group(1)
    d = str(e.get("crawl_date") or "").replace("-", "")[:8]
    if re.match(r"^\d{8}$", d):
        return d
    return ""


def make_entry(g):
    """用目录条目自身构造 CollectionEntry（title_id 精确匹配保证命中）。"""
    return {
        "title": g.get("title", ""),
        "title_id": g.get("title_id", ""),
        "metacritic": None,
    }


def write_out(lid, entries):
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, lid + ".json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(entries, f, ensure_ascii=False, indent=1)
    return path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-fetch", action="store_true", help="用本地 collections_raw/ 缓存")
    args = ap.parse_args()

    if not args.no_fetch:
        fetch_upstream()

    games = load_json(CATALOG, [])
    if not games:
        print("FATAL: catalog empty", file=sys.stderr)
        sys.exit(1)
    index = build_index(games)
    print(f"catalog {len(games)} games; index tid={len(index[0])} norm={len(index[1])}")

    # ---- new_release：按发售/爬取日期倒序 ----
    dated = [(entry_date(g), i, g) for i, g in enumerate(games)]
    dated = [x for x in dated if x[0]]
    dated.sort(key=lambda x: (x[0], -x[1]), reverse=True)  # 日期倒序，同期保持目录原序
    new_release = [make_entry(g) for _, _, g in dated[:NEW_RELEASE_COUNT]]
    write_out("new_release", new_release)
    print(f"new_release: {len(new_release)} entries (date {dated[-1][0] if dated else '-'} "
          f".. {dated[0][0] if dated else '-'})")

    # ---- top_100 / 分类精选：沿用上游，剔除目录不存在 ----
    total_in = total_out = 0
    for lid in LIST_IDS:
        src = load_json(os.path.join(RAW_DIR, lid + ".json"), [])
        kept = []
        for e in src:
            if not isinstance(e, dict) or not e.get("title"):
                continue
            g = match_with_index(e, index)
            if g is None:
                continue
            # 保留上游原 entry（title/title_id/metacritic），运行时用它匹配目录显示
            kept.append({
                "title": e.get("title", ""),
                "title_id": e.get("title_id", ""),
                "metacritic": e.get("metacritic"),
            })
        write_out(lid, kept)
        total_in += len(src)
        total_out += len(kept)
        print(f"  {lid}: {len(src)} -> {len(kept)} (removed {len(src) - len(kept)})")
    print(f"top100+category total: {total_in} -> {total_out}")


if __name__ == "__main__":
    main()
