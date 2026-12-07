#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""增量补号 + 百度分享链接失效检测（供 CI 每日运行）。

两个职责（老周 2026-12-07 拍板）：
  1. 新游戏自动补号：飞书新增的链接（不在 title_id_index.json 里）做一次
     完整探测，从分享外层目录名提取 [0100XXXXXXXXXXXX] 编号写回索引。
  2. 失效自动过滤：对已知链接做轮转抽查，只有明确的失效 errno
     （分享不存在/提取码错误）才累计；连续 N 次判失效才进 dead_links.json，
     build_baidu_catalog.py 重建目录时据此过滤。

安全阀（防百度 API 抖动/风控导致大规模误删）：
  - 只有 DEAD_ERRNOS 里的 errno 计数；超时/风控/网络错误一律不计。
  - 连续 DEAD_THRESHOLD 次才确认失效。
  - 单次确认数超过 catalog 的 MAX_DEAD_RATIO 时拒绝自动过滤，留待人工。
  - dead_links.json 记录 errno/时间/计数，可追溯、可手工撤销。

用法：
  python3 tools/sync_title_ids.py                    # 增量补号 + 轮转抽查 1024 条
  python3 tools/sync_title_ids.py --full             # 首次建库：全量探测
  python3 tools/sync_title_ids.py --sample 0         # 只补号，不抽查失效
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from baidu_pipeline import Http, BASE, parse_share_url  # noqa: E402
from baidu_catalog_probe import probe  # noqa: E402

CATALOG = HERE.parent / "resources/catalog_baidu_cn.json"
TID_INDEX = HERE / "title_id_index.json"
DEAD_LINKS = HERE / "dead_links.json"

# 明确表示"分享已失效"的 errno（不含超时/风控/网络错误）。
# 实测：105=分享不存在；-9=提取码错误；112/120=分享取消/过期。
DEAD_ERRNOS = {105, -9, 112, 120, 125}
DEAD_THRESHOLD = 2        # 连续 N 次判失效才确认
DAILY_SAMPLE = 1024       # 每日轮转抽查条数
MAX_DEAD_RATIO = 0.01     # 单次新增过滤上限（占 catalog 比例），安全阀
MAX_NEW_LINKS = 500       # 单次补号上限；超过视为索引未同步完整，跳过补号只抽查


def load_json(path: Path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def verify_errno(http: Http, url: str):
    """只做 share/verify（1 次请求），返回 (errno, msg)。比完整探测快一倍。"""
    try:
        surl, pwd = parse_share_url(url)
        r = http.json(
            "https://pan.baidu.com/share/verify",
            params={**BASE, "surl": surl, "t": int(time.time() * 1000)},
            data={"pwd": pwd or "", "vcode": "", "vcode_str": ""},
            headers={"Referer": f"https://pan.baidu.com/share/init?surl={surl}&pwd={pwd}",
                     "X-Requested-With": "XMLHttpRequest"},
        )
        return r.get("errno"), (r.get("show_msg") or r.get("errmsg") or "")
    except Exception as e:  # noqa: BLE001
        return "exc", str(e)[:80]


def as_int(v):
    try:
        return int(v)
    except (ValueError, TypeError):
        return None


def bump_dead(dead: dict, magnet: str, errno, msg: str, today: str):
    d = dead.setdefault(magnet, {"count": 0})
    d["count"] = d.get("count", 0) + 1
    d["errno"] = errno
    d["msg"] = str(msg)[:120]
    d["last"] = today


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--catalog", default=str(CATALOG))
    ap.add_argument("--tid-index", default=str(TID_INDEX))
    ap.add_argument("--dead", default=str(DEAD_LINKS))
    ap.add_argument("--delay", type=float, default=0.22)
    ap.add_argument("--sample", type=int, default=DAILY_SAMPLE, help="每日轮转抽查条数（0=只补号）")
    ap.add_argument("--full", action="store_true", help="全量探测（首次建库用，忽略 --sample）")
    args = ap.parse_args()

    catalog = json.loads(Path(args.catalog).read_text(encoding="utf-8"))
    magnets = [e["magnet"] for e in catalog if e.get("magnet", "").startswith("http")]
    idx = load_json(Path(args.tid_index), {})       # magnet -> tid
    dead = load_json(Path(args.dead), {})           # magnet -> {count,errno,confirmed,...}
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    alive = [m for m in magnets if not dead.get(m, {}).get("confirmed")]
    new_links = [m for m in alive if m not in idx]
    print(f"目录 {len(magnets)} 条，已有编号 {len(idx)}，补号候选 {len(new_links)} 条", flush=True)

    # 安全阀：新链接过多说明索引未同步完整（如全量扫描尚未并入），
    # 此时不做补号，避免上万次请求触发风控；只按抽查集探测失效。
    if not args.full and len(new_links) > MAX_NEW_LINKS:
        print(f"⚠ 补号候选 {len(new_links)} > 上限 {MAX_NEW_LINKS}，"
              f"判定索引未同步完整，本次跳过补号，仅轮转抽查失效", flush=True)
        new_links = []

    # 轮转抽查集：按 md5(日期+magnet) 排序取前 N，保证每天覆盖不同批次
    if args.full:
        sample = alive[:]
    elif args.sample <= 0:
        sample = []
    else:
        pool = sorted(alive, key=lambda m: hashlib.md5((today + m).encode()).hexdigest())
        sample = pool[: args.sample]

    check_set = list(dict.fromkeys(new_links + sample))
    print(f"本次探测 {len(check_set)} 条（补号 {len(new_links)} + 抽查 {len(sample)}）", flush=True)

    http = Http({})
    newly_tid = 0
    for i, m in enumerate(check_set):
        is_new = m not in idx
        if is_new:
            # 新链接：完整探测，既拿编号又判失效
            try:
                r = probe(http, m)
                errno = r.get("errno")
                tids = r.get("title_ids") or []
                if errno == 0 and tids:
                    idx[m] = tids[0]
                    newly_tid += 1
                    if m in dead:
                        dead[m]["count"] = 0  # 能打开，清失效计数
                elif as_int(errno) in DEAD_ERRNOS:
                    bump_dead(dead, m, errno, "", today)
                # errno=0 但无编号：不算失效（可能是合集/无编号目录）
            except Exception:  # noqa: BLE001
                pass
        else:
            errno, msg = verify_errno(http, m)
            en = as_int(errno)
            if en in DEAD_ERRNOS:
                bump_dead(dead, m, errno, msg, today)
            elif en == 0:
                if m in dead and not dead[m].get("confirmed"):
                    dead[m]["count"] = 0
            # 超时/风控/网络错误（None）一律不动计数

        if (i + 1) % 100 == 0:
            print(f"[{i+1}/{len(check_set)}] 新增编号 {newly_tid}", flush=True)
        # 定期换干净会话，避免 cookie 累积/风控
        if (i + 1) % 500 == 0:
            http = Http({})
        time.sleep(args.delay)

    # 确认失效（连续达阈值）
    candidates = [m for m, d in dead.items()
                  if not d.get("confirmed") and d.get("count", 0) >= DEAD_THRESHOLD]
    max_dead = max(1, int(len(magnets) * MAX_DEAD_RATIO))
    newly_dead = 0
    if len(candidates) > max_dead:
        # 安全阀：疑似 API 异常，拒绝自动过滤，只标记待人工核对
        print(f"⚠ 安全阀触发：待过滤 {len(candidates)} 条 > 上限 {max_dead}，本次不自动过滤", flush=True)
        for m in candidates:
            dead[m]["pending_overflow"] = True
    else:
        for m in candidates:
            dead[m]["confirmed"] = True
            dead[m]["confirmed_at"] = today
        newly_dead = len(candidates)

    Path(args.tid_index).write_text(
        json.dumps(idx, ensure_ascii=False, indent=0), encoding="utf-8")
    Path(args.dead).write_text(
        json.dumps(dead, ensure_ascii=False, indent=0), encoding="utf-8")

    confirmed = sum(1 for d in dead.values() if d.get("confirmed"))
    print(f"完成：编号索引 {len(idx)} 条（新增 {newly_tid}），"
          f"失效黑名单 {confirmed} 条（本次新增 {newly_dead}）", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
