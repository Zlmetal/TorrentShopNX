#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 ns / Langegen 前缀封面索引 tools/cover_index_ns.json。

输入:
  /tmp/plan_ns.json          ns 精确命中清单（gid + 源封面 URL）
  /tmp/plan_prefix.json      Langegen 前缀命中清单（title_id + 源封面 URL）
  /tmp/cover_build/manifest.json   fetch_covers.py 实际落盘清单（只收录已生成图的）

输出:
  tools/cover_index_ns.json   {归一化名: {"c": 图床URL, "t": gid 或 title_id}}
  tools/cover_index_prefix.json  前缀命中（键为目录侧归一化名，值为图床URL）
  /tmp/cover_build/index_report.json  冲突 / 未收录清单

图床 URL: https://raw.githubusercontent.com/Zlmetal/tsnx-covers/main/covers/<name>.jpg
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from build_baidu_catalog import cover_keys  # noqa: E402

RAW_BASE = "https://raw.githubusercontent.com/Zlmetal/tsnx-covers/main/covers/"
HERE = os.path.dirname(os.path.abspath(__file__))
NS_OUT = os.path.join(HERE, "cover_index_ns.json")
PREFIX_OUT = os.path.join(HERE, "cover_index_prefix.json")
REPORT = "/tmp/cover_build/index_report.json"
MIN_PREFIX = 6  # 与 /tmp/plan_match.py 一致


def load(p):
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def main():
    manifest = load("/tmp/cover_build/manifest.json")
    failed = {x["name"] for x in load("/tmp/cover_build/failed.json")}

    ns_idx, prefix_idx = {}, {}
    conflicts, missing = [], []
    used = {}
    blocked = set()  # 歧义键：两个不同 gid 抢同一个键，整键作废（宁可退回中文名键）

    for x in load("/tmp/plan_ns.json"):
        name = f"ns_{x['gid']}"
        if name not in manifest:
            missing.append({"name": name, "cn": x["cn"], "en": x["en"],
                            "reason": "download-failed" if name in failed else "not-generated"})
            continue
        url = RAW_BASE + name + ".jpg"
        keys = []
        for raw in (x.get("en"), x.get("cn")):
            keys += cover_keys(raw)
        got = False
        for k in keys:
            if k in blocked:
                continue
            prev = used.get(k)
            if prev and prev != name:
                # 歧义（如飞书里 en/cn 写反导致两个作品抢同一英文名）：该键作废
                conflicts.append({"key": k, "a": prev, "b": name, "cn": x["cn"], "en": x["en"]})
                blocked.add(k)
                ns_idx.pop(k, None)
                continue
            used[k] = name
            ns_idx[k] = {"c": url, "t": str(x["gid"])}
            got = True
        if not got:
            missing.append({"name": name, "cn": x["cn"], "en": x["en"], "reason": "no-usable-key"})

    for x in load("/tmp/plan_prefix.json"):
        tid = x.get("title_id") or os.path.splitext(os.path.basename(x["cover"]))[0]
        name = f"lg_{tid}"
        if name not in manifest:
            missing.append({"name": name, "cn": x["cn"], "en": x["en"], "reason": "download-failed"})
            continue
        url = RAW_BASE + name + ".jpg"
        # 前缀命中只在 ns 精确与 Langegen 精确都未占用该键时才写入
        for k in cover_keys(x.get("en")) + cover_keys(x.get("cn")):
            if len(k) < MIN_PREFIX:
                continue
            if k in ns_idx or k in used or k in blocked:
                conflicts.append({"key": k, "keep": used.get(k, "ns"), "drop": name,
                                  "cn": x["cn"], "en": x["en"]})
                continue
            used[k] = name
            prefix_idx[k] = {"c": url, "t": str(tid)}

    with open(NS_OUT, "w", encoding="utf-8") as f:
        json.dump(ns_idx, f, ensure_ascii=False, indent=0, sort_keys=True)
    with open(PREFIX_OUT, "w", encoding="utf-8") as f:
        json.dump(prefix_idx, f, ensure_ascii=False, indent=0, sort_keys=True)
    with open(REPORT, "w", encoding="utf-8") as f:
        json.dump({"conflicts": conflicts, "missing": missing}, f, ensure_ascii=False, indent=1)

    print(f"ns 索引键 {len(ns_idx)}  前缀索引键 {len(prefix_idx)}")
    print(f"冲突 {len(conflicts)}  未收录 {len(missing)}")
    for c in conflicts[:15]:
        print("  冲突", c["key"], "|", c["cn"], "|", c["en"])
    for m in missing[:15]:
        print("  未收录", m["name"], m["reason"], m["cn"])


if __name__ == "__main__":
    main()
