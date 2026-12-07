#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 /tmp/gamemall_plan.json 的 safe 命中生成 tools/cover_index_gm.json。

格式与 cover_index_ns.json 一致：{归一化名: {"c": 图床URL, "t": gm_id}}
只回填 cover，t 用 gm_<id>（非 16 位 title_id，lookup_cover 不回填到 title_id 字段）。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from build_baidu_catalog import cover_keys  # noqa: E402

PLAN = "/tmp/gamemall_plan.json"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cover_index_gm.json")
RAW_BASE = "https://raw.githubusercontent.com/Zlmetal/tsnx-covers/main/covers/"


def main():
    plan = json.load(open(PLAN, encoding="utf-8"))
    idx = {}
    added = 0
    for p in plan:
        if p.get("verdict") != "safe" or not p.get("gm_id"):
            continue
        url = RAW_BASE + "gm_" + str(p["gm_id"]) + ".jpg"
        for raw in (p.get("cn"), p.get("en"), p.get("title")):
            for k in cover_keys(raw):
                if k in idx:
                    continue
                idx[k] = {"c": url, "t": "gm_" + str(p["gm_id"])}
                added += 1
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(idx, f, ensure_ascii=False, indent=0, sort_keys=True)
    print(f"新增键 {added} 条，索引 {len(idx)} 键 -> {OUT}")


if __name__ == "__main__":
    main()
