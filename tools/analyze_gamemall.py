#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""基于已抓取的 /tmp/gamemall_hits.json 做保守匹配分析。

输出三档：
  exact   严格命中（之前已确认 14 条）
  safe    清洗版本尾巴后核心名一致、且无续作冲突 —— 可配
  reject  续作/数字冲突或明显不同游戏 —— 不配

不下载、不改文件，只产出 /tmp/gamemall_plan.json 供人工核对。
"""
import json
import re
import sys

sys.path.insert(0, "/tmp/tsnx/tools")
from build_baidu_catalog import normalize_name, cover_keys  # noqa: E402

HITS = "/tmp/gamemall_hits.json"
OUT = "/tmp/gamemall_plan.json"

# 版本/发行噪声：从 GameMall 名字里剥掉
NOISE_PATTERNS = [
    r"[–—]\s*v?\d[\d.]*.*$",          # – v1.0.3 + 6 DLCs...
    r"[–—]\s*(?:super\s+)?digital\s+deluxe.*$",
    r"[–—]\s*deluxe\s+edition.*$",
    r"[–—]\s*premium\s+edition.*$",
    r"[–—]\s*all\s+(?:released\s+)?dlcs?.*$",
    r",?\s*v?\d[\d.]*\s*\([^)]*\).*$",  # , v1.0 (050225)
    r",?\s*v?\d+\.\d+[\d.]*$",         # , v1.001.000
    r"\s*\+\s*\d*\s*dlc.*$",
    r"\s*\+\s*.*emu.*$",
    r"\s*\+\s*bonus.*$",
    r"\s+for\s+pc.*$",
    r"\s*\(.*?\)\s*$",                  # 结尾括号（版本号等）
    r"\s*\[.*?\]\s*$",
    r"\s*(digital|premium|ultimate|deluxe)\s+edition\s*$",
]


def strip_noise(s):
    s = str(s or "")
    for pat in NOISE_PATTERNS:
        prev = None
        while prev != s:
            prev = s
            s = re.sub(pat, " ", s, flags=re.I)
    return s.strip(" -–—:：")


def seq_tokens(s):
    """提取数字/罗马数字 token，用于续作护栏。

    阿拉伯数字：先 NFKC 归一化（全角５→5），再抓所有连续数字串，
    不依赖 \\b——中文名里「英雄5」这种数字紧跟汉字也要认。
    罗马数字：只在原串里匹配独立单词（Final Fantasy V），避免把
    「finalfantasyv」里的字母误当数字。
    """
    import unicodedata
    toks = set()
    norm = unicodedata.normalize("NFKC", str(s or "")).lower()
    for m in re.findall(r"\d+", norm):
        toks.add("n" + m)
    for rom in ["viii", "vii", "iii", "ii", "vi", "iv", "ix", "v", "x"]:
        if re.search(r"\b" + rom + r"\b", str(s or ""), re.I):
            toks.add("r" + rom)
    return toks


def core_keys(s):
    return set(cover_keys(strip_noise(s)))


def main():
    hits = json.load(open(HITS, encoding="utf-8"))
    plan = []
    for r in hits:
        title = r.get("title", "")
        cn, en = r.get("cn", ""), r.get("en", "")
        src_keys = set()
        for raw in (cn, en, title):
            src_keys.update(core_keys(raw))
        src_seq = seq_tokens(cn + " " + en)
        best = None
        for c in r.get("candidates", []):
            ckeys = set()
            for raw in (c.get("name"), c.get("name_zh")):
                ckeys.update(core_keys(raw))
            inter = src_keys & ckeys
            if not inter:
                continue
            # 核心名一致（有交集键）后，检查续作冲突：
            # 候选自身名字里的数字 token 若包含源名字没有的数字，判为续作/不同版本
            cseq = seq_tokens(strip_noise(c.get("name") or ""))
            extra = cseq - src_seq
            rec = {
                "title": title, "cn": cn, "en": en,
                "gm_id": c.get("id"), "gm_name": c.get("name"),
                "gm_name_zh": c.get("name_zh"), "cover": c.get("cover"),
                "match_keys": sorted(inter), "seq_extra": sorted(extra),
            }
            if best is None or len(inter) > len(best["match_keys"]):
                best = rec
        if best:
            best["verdict"] = "reject" if best["seq_extra"] else "safe"
            plan.append(best)
        else:
            plan.append({
                "title": title, "cn": cn, "en": en,
                "gm_id": None, "verdict": "none",
                "n_candidates": len(r.get("candidates", [])),
            })

    verdicts = {}
    for p in plan:
        verdicts[p["verdict"]] = verdicts.get(p["verdict"], 0) + 1
    print("分档:", verdicts)
    print("\n=== SAFE（清洗后核心名一致，无续作冲突）===")
    for p in plan:
        if p["verdict"] == "safe":
            print(f"  {p['title']}")
            print(f"     -> {p.get('gm_name','')[:75]} | {str(p.get('gm_name_zh'))[:40]}")
    print("\n=== REJECT（续作/数字冲突）===")
    for p in plan:
        if p["verdict"] == "reject":
            print(f"  {p['title']}  seq_extra={p['seq_extra']}")
            print(f"     -> {p.get('gm_name','')[:75]}")
    json.dump(plan, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\nsaved {OUT}")


if __name__ == "__main__":
    main()
