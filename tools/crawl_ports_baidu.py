#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""爬取 gamer520.com 移植版块(/yzb)的百度网盘链接，转成 TorrentShopNX 目录条目。

输入：说明文档《移植游戏百度链接爬取说明.md》描述的站点结构。
输出：tools/ports_baidu.json，字段与 catalog_baidu_cn.json 的条目一致，
      由 build_baidu_catalog.py 合并进主目录。

中文性判断：标题/简介含中文字符，或标题带「中文/汉化/国语/官方中文」等标注 → interface_lang 含中文。
移植标记：genre 含「移植」badge；title 带 [NRO] 标记 + genre 含 homebrew，使 isHomebrewGame(g) 为真，
          这样「移植游戏」(ports_homebrew) 集合能实时从目录里把它们筛出来。
发布时间：文章 <time datetime="YYYY-MM-DDT..."> → publish_date，供「最新发布」排序用。

礼貌限速 0.3~0.5s/请求，不调低。
"""
import argparse
import hashlib
import html
import json
import os
import random
import re
import time
import unicodedata
import urllib.parse
import urllib.request

BASE = "https://www.gamer520.com/yzb"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"}
HERE = os.path.dirname(os.path.abspath(__file__))

# 反清空保护：站点被风控/改版导致条目骤减时，保留上一版数据，绝不写空目录。
MIN_PORTS = 30

# 中文性标注关键词（标题/正文里出现即认为含中文）
CN_MARK = ("中文", "汉化", "漢化", "国语", "國語", "简中", "繁中", "简体", "繁体", "CHS", "CHT")
# 标题里表明是 NRO/移植的形态
NRO_MARK = re.compile(r"\bNRO\b|\bNSZ\b|\bNSP\b", re.I)


def get(url, timeout=25):
    # 站点偶尔第一次请求会连接失败，带退避重试，避免整页漏抓。
    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=UA)
            return urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "replace")
        except Exception as e:
            last_err = e
            if attempt < 2:
                time.sleep(0.6 * (attempt + 1))
    raise last_err


def has_chinese(s):
    return bool(re.search(r"[\u4e00-\u9fff]", str(s or "")))


def parse_article(html_text):
    t = re.search(r"<title>([^<]*)</title>", html_text)
    title = html.unescape(t.group(1)).split(" - ")[0].strip() if t else ""
    baidu = quark = ""
    for m in re.findall(r'data=([^&"\'\s]+)', html_text):
        dec = urllib.parse.unquote(m)
        if "pan.baidu.com" in dec and not baidu:
            baidu = dec
        if "pan.quark.cn" in dec and not quark:
            quark = dec
    if not baidu:
        m = re.search(r"pan\.baidu\.com/s/[A-Za-z0-9_-]+(?:\?pwd=[a-z0-9]{4})?", html_text)
        baidu = m.group(0) if m else ""
    ms = re.search(r"游戏大小[：:]\s*([\d.]+\s*[GT]B)", html_text)
    pub = ""
    tm = re.search(r'<time[^>]*datetime="(\d{4})-(\d{2})-(\d{2})', html_text)
    if tm:
        pub = "".join(tm.groups())
    return title, baidu, quark, (ms.group(1) if ms else ""), pub


# 非游戏条目（系统固件/整合包/工具），不入库
NON_GAME_MARK = ("固件", "整合包", "系统稳定版", "大气层", "ATES")


def parse_title(title):
    """从『GTA5侠盗猎车手5|中文|移植版|-Switch520』这类标题拆出 cn/en/标注。

    这类标题绝大多数只有中文名 + 标注词，没有独立英文名；
    把 V1.0.2 之类版本号当 en 是错的，故 en 只收纯拉丁字母词（≥2 字符且非版本号）。
    """
    parts = [p.strip() for p in re.split(r"[|｜\-—]", title) if p.strip()]
    parts = [p for p in parts if p.lower() not in ("switch520", "移植版", "nsp", "nsz", "nro")]
    cn = next((p for p in parts if has_chinese(p)), "")
    en = ""
    for p in parts:
        if has_chinese(p) or re.search(r"\d", p):  # 含数字的多半是版本号，跳过
            continue
        if re.fullmatch(r"[A-Za-z][A-Za-z ]{1,}", p):
            en = p
            break
    if not cn and en:
        cn = en
    return (cn or title).strip(), en.strip()


def crawl(p1, p2, out):
    # 读现有 raw 作为基底：偶发抓取失败时保留旧条目，不让目录缩水。
    existing = {}
    if os.path.exists(out):
        for r in json.load(open(out, encoding="utf-8")):
            existing[str(r.get("id"))] = r
    results, seen = [], set()
    for page in range(p1, p2 + 1):
        url = BASE + ("" if page == 1 else f"/page/{page}")
        try:
            page_html = get(url)
        except Exception as e:
            print(f"第{page}页列表失败: {e}", flush=True)
            continue
        arts = sorted(set(re.findall(r'href="(https://www\.gamer520\.com/\d+\.html)"', page_html)))
        print(f"第{page}页: {len(arts)} 篇", flush=True)
        for au in arts:
            pid = re.search(r"/(\d+)\.html", au).group(1)
            if pid in seen:
                continue
            seen.add(pid)
            time.sleep(random.uniform(0.3, 0.5))
            try:
                h = get(au)
            except Exception as e:
                print("  失败", pid, e, flush=True)
                if pid in existing:
                    results.append(existing[pid])  # 抓取失败保留旧条目
                continue
            title, baidu, quark, size, pub = parse_article(h)
            # 抓取失败（页面异常无链接）时沿用旧条目，不丢数据。
            if not baidu or "pan.baidu.com" not in baidu or "?" not in baidu:
                if pid in existing:
                    results.append(existing[pid])
                continue
            cn, en = parse_title(title)
            results.append({"id": pid, "title": title, "url": au,
                            "baidu": baidu, "quark": quark, "size": size,
                            "cn": cn, "en": en, "publish_date": pub})
            print(f"  [{len(results)}] {title[:44]} | {pub or '-'} | {baidu[-12:]}", flush=True)
    # 本轮列表里没出现的旧文章（列表页抓取失败）也保留，宁多勿少。
    for pid, r in existing.items():
        if pid not in seen:
            results.append(r)
            seen.add(pid)
    b = sum(1 for r in results if r.get("baidu"))
    if len(results) < MIN_PORTS:
        print(f"=== 拒绝写入: 仅 {len(results)} 篇 < 阈值 {MIN_PORTS}，疑似站点改版/风控，保留上一版 ===", flush=True)
        return None
    with open(out, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=1)
    print(f"=== 完成: {len(results)} 篇入库, 百度 {b} ===", flush=True)
    return results


def backfill(raw_path):
    """给已爬好的 raw 补 publish_date（不重走列表页）。"""
    raw = json.load(open(raw_path, encoding="utf-8"))
    changed = 0
    for i, r in enumerate(raw):
        if r.get("publish_date"):
            continue
        try:
            time.sleep(random.uniform(0.3, 0.5))
            _t, _b, _q, _s, pub = parse_article(get(r["url"]))
            if pub:
                r["publish_date"] = pub
                changed += 1
            if (i + 1) % 10 == 0:
                print(f"  backfill {i+1}/{len(raw)}", flush=True)
        except Exception as e:
            print("  backfill fail", r.get("id"), e, flush=True)
    with open(raw_path, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=1)
    have = sum(1 for r in raw if r.get("publish_date"))
    print(f"backfill: 本次补 {changed}, 现有 {have}/{len(raw)} 有发布时间", flush=True)
    return raw


def convert(raw_path, out_path, today):
    raw = json.load(open(raw_path, encoding="utf-8"))
    # 沿用已有条目的 crawl_date，只有新增条目才写今天，避免内容没变化时天天改日期触发无意义重编。
    old_crawl = {}
    if os.path.exists(out_path):
        for e in json.load(open(out_path, encoding="utf-8")):
            u = e.get("source_url")
            if u and e.get("crawl_date"):
                old_crawl[u] = e["crawl_date"]
    entries = []
    skipped = 0
    for r in raw:
        # 过滤非游戏条目（固件/整合包），它们不属于游戏目录
        if any(k in r.get("title", "") for k in NON_GAME_MARK):
            skipped += 1
            continue
        url = r["baidu"].replace("&amp;", "&")
        # 始终从原始标题重新解析（raw 里可能残留旧版抓错的 cn/en，如把 V1.0.2 当英文名）
        title, en = parse_title(r["title"])
        display = f"{title} ({en})" if en and en != title else title
        # 只有标题明确带汉化/中文版/官方中文/国语等标注才算中文界面；
        # 光有中文游戏名（如「水浒演武」）不代表游戏界面是中文，不能据此标中文。
        is_cn = any(k.lower() in r["title"].lower() for k in CN_MARK)
        pub = r.get("publish_date") or today
        parts = ["移植", "homebrew"]  # genre：移植 badge + homebrew 让 isHomebrewGame 认出
        # 标题补 [NRO]/[homebrew] 标记，满足 isHomebrewGame 的 NRO+homebrew 双条件
        marked_title = f"{display} [NRO][homebrew]" if not NRO_MARK.search(display) else f"{display} [homebrew]"
        entries.append({
            "title": marked_title,
            "title_id": "",
            "size": r.get("size", ""),
            "magnet": url,
            "topic_id": hashlib.sha1(url.encode("utf-8")).hexdigest()[:32],
            "genre": ",".join(parts),
            "year": "",
            "multiplayer": "",
            "description": f"移植游戏 {r['title']} | 发布: {pub}",
            "cover": "",
            "interface_lang": "中文" if is_cn else "英语",
            "voice_lang": "",
            "content_type": "homebrew",
            "image_format": "nro",
            "crawl_date": old_crawl.get(r.get("url", ""), today),
            "publish_date": pub,
            "source_url": r.get("url", ""),
        })
    if len(entries) < MIN_PORTS:
        print(f"拒绝转换: 仅 {len(entries)} 条 < 阈值 {MIN_PORTS}，疑似原始数据异常，保留上一版", flush=True)
        return None
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(entries, f, ensure_ascii=False, indent=1)
    print(f"转换 {len(entries)} 条 -> {out_path}（过滤非游戏 {skipped} 条；"
          f"中文 {sum(1 for e in entries if e['interface_lang']=='中文')} 条；"
          f"有发布时间 {sum(1 for e in entries if e.get('publish_date'))} 条）")
    return entries


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--crawl", action="store_true", help="从站点爬取")
    ap.add_argument("--backfill", action="store_true", help="给现有 raw 补发布时间")
    ap.add_argument("--pages", default="1,3", help="爬取页码范围，如 1,3")
    ap.add_argument("--raw", default=os.path.join(HERE, "ports_raw.json"))
    ap.add_argument("--convert", action="store_true", help="把 raw 转成目录条目")
    ap.add_argument("--today", default=time.strftime("%Y%m%d"))
    ap.add_argument("--out", default=os.path.join(HERE, "ports_baidu.json"))
    a = ap.parse_args()
    if a.crawl:
        p1, p2 = (int(x) for x in a.pages.split(","))
        if crawl(p1, p2, a.raw) is None:
            raise SystemExit(2)  # 反清空触发：站点异常，CI 跳过 convert
    if a.backfill:
        backfill(a.raw)
    if a.convert:
        if convert(a.raw, a.out, a.today) is None:
            raise SystemExit(2)  # 反清空触发：保留上一版
    if not (a.crawl or a.backfill or a.convert):
        ap.print_help()


if __name__ == "__main__":
    main()
