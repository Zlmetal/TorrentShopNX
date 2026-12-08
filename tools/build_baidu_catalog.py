#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书「游戏社」多维表格 -> TorrentShopNX 百度网盘版目录 JSON。

用法:
    python tools/build_baidu_catalog.py                       # 在线拉飞书 + 转换 + 写 resources/catalog_baidu_cn.json
    python tools/build_baidu_catalog.py --input raw.json       # 用本地已拉取的原始数据转换（离线测试）
    python tools/build_baidu_catalog.py --check                # 只校验现有 resources/catalog_baidu_cn.json

输出字段与 GameData.hpp 的 SAX 解析器一致:
    title / size / magnet / topic_id / genre / year / multiplayer / description / cover
其中 magnet 是百度分享链接（必须带 ?pwd=），topic_id = sha1(完整链接)[:32]。

字段值不得含花括号 '}' —— 目录解析器按 '}' 切分对象，含花括号会截断条目。
"""
import argparse
import hashlib
import html
import json
import os
import random
import re
import sys
import time
import unicodedata

SHARE_TOKEN = "shrcnyemBAb80zD6G60O4qrATS2"
API = "https://rcnveb68nso4.feishu.cn/space/api/bitable/form/external/list_records"
PAGE_URL = f"https://rcnveb68nso4.feishu.cn/share/base/query/{SHARE_TOKEN}?from=from_parent_docs"

FIELDS = {
    "fldfl4Uosd": "cn",       # 中文名
    "fldtRaRSXL": "en",       # 英文名
    "fldzgtgYyG": "date",     # 发售日期 YYYYMMDD
    "fldwjCjowp": "genre",    # 游戏类型
    "fldrZvMIXi": "baidu",    # 百度分享链接
    "fld0wrpvDZ": "score",    # 评分
    "fldXOoI46J": "tag",      # 层级标签
    "fldJ5N37jD": "desc",     # 简介
    "fldpTuE8nL": "players",  # 人数
}

# 移植/重制游戏识别（大小写不敏感）。用于标记 genre 的「移植」badge。
PORT_KEYWORDS = (
    "移植", "重制", "复刻", "remaster", "remake", "arcade archives",
    "街机档案", "s-tribute", "s tribute", "neo geo", "neogeo", "port of",
)
# tag 字段里明确带「移植」的一律算移植；其余靠关键词。
MIN_RECORDS = 6000  # 低于此数视为抓取异常，拒绝覆盖已有目录

# 移植游戏界面语言判定：只有文章标题明确带这些标注才算中文界面。
# 仅中文游戏名（如「水浒演武」）不算 —— 用户 m14471 口径：飞书游戏全标中文是对的，
# 只有移植游戏需要按「注明汉化/中文版一类的才有中文」逐条判断。
PORT_CN_MARK = ("中文", "汉化", "漢化", "国语", "國語", "简中", "繁中", "简体", "繁体", "chs", "cht")

# 封面映射表：按游戏名（英文优先、中文次之）匹配公开封面库。
# 由 tools/build_cover_index.py 生成：
#   {归一化名: {"c": cover_url, "t": title_id}}  （约 9500 条，源自 switch-game-collection）
# 旧格式（值为字符串 URL）仍兼容读取。
_COVER_INDEX = None
COVER_INDEX_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cover_index.json")

# 自建图床索引（tools/build_cover_index_ns.py 生成），用于补 Langegen 没有的条目：
#   cover_index_ns.json      {归一化名: {"c": 图床URL, "t": gid}}   ns 精确命中
#   cover_index_prefix.json  {归一化名: {"c": 图床URL, "t": title_id}} Langegen 前缀命中
# 查询优先级：Langegen 精确 -> ns 精确 -> Langegen 前缀。
_NS_INDEX = None
_PREFIX_INDEX = None
_GM_INDEX = None
NS_INDEX_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cover_index_ns.json")
PREFIX_INDEX_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cover_index_prefix.json")
GM_INDEX_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cover_index_gm.json")

# 百度分享链接编号索引（tools/scan_all_title_ids.py 全量匿名扫描生成）：
#   {magnet: "0100XXXXXXXXXXXX"}  从分享外层目录名提取的 16 位 title_id。
# 封面索引没配上 title_id 时按 magnet 兜底；放进仓库以免 CI 重建时丢失。
_TID_INDEX = None
TID_INDEX_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "title_id_index.json")

# 上游 title_id -> 封面 URL（tools/build_cover_index.py 生成，随仓库入库）。
# 有合法 title_id 的条目优先用它反查上游原图封面，上游原图质量普遍好于自建图床的模糊填充图。
_TID2COVER = None
_REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TID2COVER_PATH = os.path.join(_REPO_DIR, "resources", "cover_by_title_id.json")

# 已确认 title_id 扫错的反例：这些 id 在上游指向完全不同的游戏，反查封面会张冠李戴，
# 故保留名字匹配得到的封面，不用 title_id 覆盖。
BAD_TID_COVER = {
    "010031b0145b4000",  # 即时运动网球 -> 上游是 Road 96
    "01008bf025f34000",  # 海贼王海洋盛宴 -> 上游是 Kairosoft 64 合集
}

MIN_PREFIX_KEY = 6  # 前缀索引键的最小归一化长度，短于此不参与匹配（防误配）

# gamer520 移植版块爬取的百度分享（tools/crawl_ports_baidu.py 产出）。
# 这些是 homebrew 移植，标题带 [NRO][homebrew] + genre 含 homebrew，
# 会被 isHomebrewGame() 识别进「移植游戏」板块。
PORTS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ports_baidu.json")

# gamer520 移植文章的 og:image 封面（转竖 368x600 存自建图床 Zlmetal/tsnx-covers）。
# 由 tools/crawl_ports_baidu.py 抓取、tools/fetch_covers.py 转图生成：
#   {文章id: {"c": 图床URL}}
# 按移植条目的 source_url 里 /<id>.html 取封面。
PORT_COVER_INDEX_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "port_cover_index.json")


def _load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def load_cover_index():
    global _COVER_INDEX
    if _COVER_INDEX is None:
        _COVER_INDEX = _load_json(COVER_INDEX_PATH)
    return _COVER_INDEX


def load_ns_index():
    global _NS_INDEX
    if _NS_INDEX is None:
        _NS_INDEX = _load_json(NS_INDEX_PATH)
    return _NS_INDEX


def load_prefix_index():
    global _PREFIX_INDEX
    if _PREFIX_INDEX is None:
        _PREFIX_INDEX = _load_json(PREFIX_INDEX_PATH)
    return _PREFIX_INDEX


def load_gm_index():
    global _GM_INDEX
    if _GM_INDEX is None:
        _GM_INDEX = _load_json(GM_INDEX_PATH)
    return _GM_INDEX

def load_tid_index():
    global _TID_INDEX
    if _TID_INDEX is None:
        _TID_INDEX = _load_json(TID_INDEX_PATH)
    return _TID_INDEX


def load_tid2cover():
    global _TID2COVER
    if _TID2COVER is None:
        _TID2COVER = {k.lower(): v for k, v in _load_json(TID2COVER_PATH).items()}
    return _TID2COVER


_PORT_COVER_INDEX = None


def load_port_cover_index():
    global _PORT_COVER_INDEX
    if _PORT_COVER_INDEX is None:
        _PORT_COVER_INDEX = _load_json(PORT_COVER_INDEX_PATH)
    return _PORT_COVER_INDEX


def port_cover_for(p):
    """按 gamer520 移植条目的 source_url（/<id>.html）取 og:image 封面 URL。"""
    m = re.search(r"/(\d+)\.html", str(p.get("source_url") or ""))
    if not m:
        return ""
    hit = load_port_cover_index().get(m.group(1))
    if isinstance(hit, dict):
        return clean(hit.get("c") or "")
    return clean(hit) if isinstance(hit, str) else ""


def normalize_name(s):
    """HTML 实体解码 + NFKC 归一化后只留字母数字与中日韩汉字，用于宽容匹配游戏名。"""
    s = html.unescape(str(s))
    s = unicodedata.normalize("NFKC", s).lower()
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", s)


def cover_keys(s):
    """一个名字的多个候选查表键：整名、去括号名、去方括号名。"""
    s = str(s or "")
    out = []
    for v in (s, re.sub(r"\([^)]*\)", " ", s), re.sub(r"\[[^\]]*\]", " ", s)):
        k = normalize_name(v)
        if len(k) >= 3 and k not in out:
            out.append(k)
    return out


def _index_hit(idx, key):
    """查一个索引键，返回 (cover_url, title_id)；未命中返回 ("", "")。"""
    hit = idx.get(key)
    if not hit:
        return "", ""
    if isinstance(hit, dict):
        cover = hit.get("c") or ""
        if cover:
            return cover, (hit.get("t") or "")
    elif hit:
        return str(hit), ""
    return "", ""


def lookup_cover(g):
    """返回 (cover_url, title_id)。

    优先级：Langegen 精确 -> ns 精确（自建图床）-> gm 精确（GameMall，自建图床）
            -> Langegen 前缀（自建图床，键长 >= MIN_PREFIX_KEY）。
    自建图床索引只回填 cover，不回填 title_id：ns/gm 侧只有 gid（不是 16 位 title_id），
    前缀侧的 title_id 来自 Langegen 另一套目录，回填会改动既有字段，故一律留空。
    """
    exact = load_cover_index()
    for raw in (g.get("en"), g.get("cn")):
        for key in cover_keys(raw):
            cover, tid = _index_hit(exact, key)
            if cover:
                return cover, tid

    ns = load_ns_index()
    gm = load_gm_index()
    prefix = load_prefix_index()
    for raw in (g.get("en"), g.get("cn")):
        for key in cover_keys(raw):
            cover, _ = _index_hit(ns, key)
            if cover:
                return cover, ""
    for raw in (g.get("en"), g.get("cn")):
        for key in cover_keys(raw):
            cover, _ = _index_hit(gm, key)
            if cover:
                return cover, ""
    for raw in (g.get("en"), g.get("cn")):
        for key in cover_keys(raw):
            if len(key) < MIN_PREFIX_KEY:
                continue
            cover, _ = _index_hit(prefix, key)
            if cover:
                return cover, ""
    return "", ""


def field_value(fv):
    if not fv or "value" not in fv:
        return ""
    v = fv["value"]
    if isinstance(v, list):
        return "".join(str(i.get("text") or i.get("link") or "") for i in v if isinstance(i, dict))
    return str(v)


def fetch_all_records():
    """匿名分页拉取飞书分享表全量记录。依赖 requests。"""
    try:
        import requests
    except ImportError:
        sys.exit("缺少 requests：pip install requests")

    sess = requests.Session()
    sess.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
        "Content-Type": "application/json",
        "Referer": PAGE_URL,
    })
    r = sess.get(PAGE_URL, timeout=30)
    csrf = sess.cookies.get("swp_csrf_token", "")
    if not csrf:
        sys.exit("未能获取 swp_csrf_token cookie（飞书分享页结构可能变了）")
    sess.headers.update({"X-Csrftoken": csrf})
    print(f"csrf={csrf}", flush=True)

    records = {}
    offset = 0
    total = None
    fails = 0
    resp = None
    while True:
        fresh = sess.cookies.get("_csrf_token") or sess.cookies.get("swp_csrf_token", "")
        if fresh:
            sess.headers.update({"X-Csrftoken": fresh})
        body = {
            "filter": json.dumps({"conditions": [], "conjunction": "and"}),
            "shareToken": SHARE_TOKEN,
            "offset": offset,
            "limit": 20,
        }
        try:
            resp = sess.post(API, json=body, timeout=30)
            j = resp.json()
        except Exception as e:
            fails += 1
            status = resp.status_code if resp is not None else "?"
            print(f"offset={offset} 请求异常: {e}, status={status}, 重试({fails})", flush=True)
            if fails > 8:
                sys.exit("连续失败过多，中止")
            time.sleep(1.5)
            continue
        if j.get("code") != 0:
            fails += 1
            print(f"offset={offset} 接口错误: {str(j)[:200]}, 重试({fails})", flush=True)
            if fails > 8:
                sys.exit("连续失败过多，中止")
            time.sleep(1.5)
            continue

        fails = 0
        d = j["data"]
        total = d.get("total", total)
        for rid, x in (d.get("recordMap") or {}).items():
            records[rid] = {n: field_value(x.get(f)) for f, n in FIELDS.items()}
        ids = d.get("recordIDs") or []
        if offset % 500 == 0 or len(records) >= (total or 0):
            print(f"offset={offset} 累计={len(records)}/{total}", flush=True)
        if not ids or len(records) >= (total or 0):
            break
        offset += 20
        time.sleep(random.uniform(0.12, 0.28))
    return list(records.values())


def is_port_game(g):
    blob = " ".join(str(g.get(k) or "") for k in ("cn", "en", "desc", "tag", "genre")).lower()
    return any(kw in blob for kw in PORT_KEYWORDS)


def clean(value):
    """字段值不得含 '}' 或 '{'，否则解析器会截断条目。"""
    return str(value).replace("{", "（").replace("}", "）").strip()


def build_entry(g):
    cn = clean(g.get("cn"))
    en = clean(g.get("en"))
    if not cn and not en:
        return None
    title = f"{cn} ({en})" if cn and en and en != cn else (cn or en)

    url = clean(g.get("baidu"))
    if not url.startswith("http"):
        return None
    if "?" not in url:
        # 百度分享链接必须带提取码参数，解析器靠 ?pwd= 提取
        return None

    date = clean(g.get("date"))
    genre_raw = clean(g.get("genre"))
    score = clean(g.get("score"))
    tag = clean(g.get("tag"))
    desc = clean(g.get("desc"))
    players = clean(g.get("players"))

    # genre：保留原始中文类型作为 badge；移植游戏追加「移植」badge
    genre_parts = [x for x in (genre_raw,) if x]
    port = is_port_game(g)
    if port:
        genre_parts.append("移植")
    genre = ",".join(genre_parts)

    # year：从 YYYYMMDD 取前 4 位
    year = date[:4] if re.match(r"^\d{8}", date) else ""

    # description：把飞书全部元信息压成一行，避免花括号
    meta = []
    if genre_raw:
        meta.append(genre_raw)
    if score:
        meta.append(f"评分 {score}")
    if tag:
        meta.append(tag)
    if players:
        meta.append(players)
    prefix = f"发售: {date} | " if date else ""
    description = prefix + " | ".join(meta)
    if port:
        description = "【移植】" + description
    if desc:
        description += " | " + desc

    cover, title_id = lookup_cover(g)
    if not title_id:
        # 封面索引没有配到 title_id 时，用全量扫描的分享编号按 magnet 兜底。
        title_id = load_tid_index().get(url, "")

    # 有合法 title_id 且不是已知扫错反例时，优先用上游原图封面（质量好于自建模糊填充图）。
    # 只覆盖 cover，不改 title_id/其他字段；反例保留名字匹配得到的封面。
    tid_lc = (title_id or "").lower()
    if tid_lc and tid_lc not in BAD_TID_COVER:
        upstream_cover = load_tid2cover().get(tid_lc)
        if upstream_cover:
            cover = upstream_cover

    # 中文标签：目录里全是中文游戏，明确标出界面语言为中文，UI 的「语言」badge 才显示。
    # 英文名保留在标题括号里，但界面语言按中文处理（飞书游戏社表即全中文条目）。
    interface_lang = "中文"
    voice_lang = "中文" if re.search(r"国语|中文配音|汉化配音|国配", desc + tag, re.I) else ""

    return {
        "title": title,
        "title_id": title_id,
        "size": "",
        "magnet": url,
        "topic_id": hashlib.sha1(url.encode("utf-8")).hexdigest()[:32],
        "genre": genre,
        "year": year,
        "multiplayer": players,
        "description": description,
        "cover": clean(cover),
        "interface_lang": interface_lang,
        "voice_lang": voice_lang,
    }


def convert(records):
    # 失效链接过滤：sync_title_ids.py 每日轮转探测，只有连续多次明确失效
    # （分享不存在/提取码错误）才进 dead_links.json 的 confirmed 列表。
    dead = _load_json(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "dead_links.json"))
    dead_urls = {m for m, d in dead.items() if d.get("confirmed")}

    entries, seen_urls = [], set()
    skipped_no_title = skipped_bad_url = skipped_dup = skipped_dead = 0
    port_count = 0
    for g in records:
        if (g.get("baidu") or "") in dead_urls:
            skipped_dead += 1
            continue
        e = build_entry(g)
        if e is None:
            if not (g.get("baidu") or "").startswith("http"):
                skipped_bad_url += 1
            else:
                skipped_no_title += 1
            continue
        key = e["magnet"]
        if key in seen_urls:
            skipped_dup += 1
            continue
        seen_urls.add(key)
        if "移植" in e["genre"]:
            port_count += 1
        entries.append(e)

    # 合并 gamer520 爬取的移植游戏（自带移植/homebrew 标签、语言判断）。
    # 按 magnet 去重，避免与飞书条目重复；移植条目不符合 SAX 花括号约束，
    # 这里顺手用 clean() 过滤。
    ports_merged = 0
    ports = _load_json(PORTS_PATH)
    if isinstance(ports, list):
        for p in ports:
            url = str(p.get("magnet") or "")
            if not url.startswith("http") or "?" not in url or url in seen_urls:
                continue
            entry = {k: clean(v) for k, v in p.items()}
            # 移植游戏界面语言重判（只针对移植条目，飞书游戏不动）：
            # 只有文章标题明确带「汉化/中文版/官方中文/国语/简中/繁中」等标注才算中文界面；
            # 光有中文游戏名（如「水浒演武」「红色警戒2」）不代表界面是中文，标英语。
            raw_title = re.match(r"移植游戏\s*(.*?)\s*\|\s*发布:", str(p.get("description", "")))
            raw = (raw_title.group(1) if raw_title else str(p.get("title", ""))).lower()
            entry["interface_lang"] = "中文" if any(k in raw for k in PORT_CN_MARK) else "英语"
            # 移植文章 og:image 封面（自建图床竖图）。移植条目无 title_id，
            # 不走上游反查，这里直接按 source_url 的文章 id 取封面。
            if not entry.get("cover"):
                pc = port_cover_for(p)
                if pc:
                    entry["cover"] = pc
            seen_urls.add(url)
            entries.append(entry)
            ports_merged += 1
    return entries, {
        "input": len(records), "output": len(entries),
        "skipped_no_title": skipped_no_title, "skipped_bad_url": skipped_bad_url,
        "skipped_dup": skipped_dup, "skipped_dead": skipped_dead,
        "port_marked": port_count, "ports_merged": ports_merged,
    }


def write_catalog(entries, out_path):
    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    tmp = out_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("[\n" + ",\n".join(
            json.dumps(e, ensure_ascii=False, separators=(",", ":")) for e in entries
        ) + "\n]\n")
    os.replace(tmp, out_path)
    # 回读校验
    with open(out_path, encoding="utf-8") as f:
        check = json.load(f)
    assert len(check) == len(entries), "回读条数不一致"
    for e in check:
        assert all("{" not in str(v) and "}" not in str(v) for v in e.values()), "花括号泄漏"
    return os.path.getsize(out_path)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--input", help="本地原始数据 JSON（不传则在线拉飞书）")
    ap.add_argument("--output", default="resources/catalog_baidu_cn.json")
    ap.add_argument("--check", action="store_true", help="只校验现有目录文件")
    args = ap.parse_args()

    if args.check:
        with open(args.output, encoding="utf-8") as f:
            entries = json.load(f)
        assert isinstance(entries, list) and entries, "目录为空"
        assert all(e.get("title") and e.get("magnet", "").startswith("http") for e in entries), "字段缺失"
        assert all("{" not in str(v) and "}" not in str(v) for e in entries for v in e.values()), "花括号泄漏"
        print(f"校验通过: {len(entries)} 条, {os.path.getsize(args.output)/1024/1024:.2f} MB")
        return

    records = json.load(open(args.input, encoding="utf-8")) if args.input else fetch_all_records()
    if len(records) < MIN_RECORDS:
        sys.exit(f"飞书数据仅 {len(records)} 条（阈值 {MIN_RECORDS}），拒绝生成以防清空目录")

    entries, stats = convert(records)
    if len(entries) < MIN_RECORDS:
        sys.exit(f"转换后仅 {len(entries)} 条（阈值 {MIN_RECORDS}），拒绝写入")

    size = write_catalog(entries, args.output)
    print(f"统计: {json.dumps(stats, ensure_ascii=False)}")
    print(f"输出 {len(entries)} 条 -> {args.output} ({size/1024/1024:.2f} MB)")


if __name__ == "__main__":
    main()
