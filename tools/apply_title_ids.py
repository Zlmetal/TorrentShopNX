#!/usr/bin/env python3
"""把全量匿名扫描得到的 title_id 原地回填进目录 JSON。

只填空的 title_id，其他字段一律不动（避免全量重建时重复链接去重
改动 title/description/cover）。按 magnet 匹配。

用法：
  python3 tools/apply_title_ids.py            # 回填 resources/catalog_baidu_cn.json
  python3 tools/apply_title_ids.py --dry-run  # 只统计不写盘
"""
import argparse, json, os

HERE = os.path.dirname(os.path.abspath(__file__))
CATALOG = os.path.join(HERE, "..", "resources", "catalog_baidu_cn.json")
INDEX = os.path.join(HERE, "title_id_index.json")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--catalog", default=CATALOG)
    ap.add_argument("--index", default=INDEX)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cat = json.load(open(args.catalog, encoding="utf-8"))
    idx = json.load(open(args.index, encoding="utf-8"))

    filled = 0
    already = 0
    for e in cat:
        if e.get("title_id"):
            already += 1
            continue
        tid = idx.get(e.get("magnet", ""))
        if tid:
            e["title_id"] = tid
            filled += 1

    print(f"目录 {len(cat)} 条，已有编号 {already}，本次新填 {filled}，索引共 {len(idx)} 条")
    if args.dry_run:
        return
    # 保持目录现有格式：末尾不额外加换行符（历史 commit 特意如此）
    out = '[\n' + ',\n'.join(
        json.dumps(e, ensure_ascii=False, separators=(',', ':')) for e in cat
    ) + '\n]'
    tmp = args.catalog + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(out)
    os.replace(tmp, args.catalog)
    # 回读校验
    chk = json.load(open(args.catalog, encoding='utf-8'))
    assert len(chk) == len(cat), "回读条数不一致"
    print(f"已写回 {args.catalog}")


if __name__ == "__main__":
    main()
