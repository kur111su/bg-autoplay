#!/usr/bin/env python3
"""从真实对局日志（livelog/games/*.log.gz + /Applications/Hearthstone/Logs/Hearthstone_*/Power.log）
提取遇到的全部真人对手战斗阵容，导出为与 runs/pro_boards.json 同格式的 runs/live_boards.json，
可直接作为 tavern_ppo 的 boost_boards 训练对手。

用法：
    python3 livelog/export_live_boards.py
    python3 livelog/export_live_boards.py --merge-pro runs/pro_boards.json --out runs/mixed_boards.json
"""

import argparse
import glob
import json
import os
from collections import defaultdict
from pathlib import Path

from bg_powerlog import PowerLogParser, open_log

ROOT = Path(__file__).resolve().parent.parent
GAMES_DIR = Path(__file__).resolve().parent / "games"
HS_LOGS = Path("/Applications/Hearthstone/Logs")


def extract_from_log(path, by_turn, seen, min_turn, max_turn):
    p = PowerLogParser()
    games = 0
    added = 0

    def flush():
        nonlocal games, added
        if not p.combats:
            return
        games += 1
        for c in p.combats:
            t = int(c.get("turn") or 0)
            if t < min_turn or t > max_turn:
                continue
            board = c.get("opponent_board") or []
            minions = []
            max_m_tier = 1
            for m in board[:7]:
                cid = m.get("card_id") or ""
                if not cid:
                    continue
                atk = max(1, int(m.get("atk") or 1))
                hp = max(1, int(m.get("hp") or 1))
                golden = bool(m.get("golden", False)) or cid.endswith("_G")
                mt = int(m.get("tier") or 1)
                if mt > max_m_tier:
                    max_m_tier = mt
                minions.append({"id": cid, "atk": atk, "hp": hp, "golden": golden})
            if not minions:
                continue
            key = (t, tuple((m["id"], m["atk"], m["hp"], m["golden"]) for m in minions))
            if key in seen:
                continue
            seen.add(key)
            tier = max(max_m_tier, min(6, int(c.get("opp_tier") or c.get("my_tier") or max_m_tier)))
            by_turn[str(t)].append({"tier": max(1, min(6, tier)), "minions": minions})
            added += 1

    try:
        with open_log(path) as f:
            for ln in f:
                if "CREATE_GAME" in ln and "GameState" in ln:
                    flush()
                p.feed_line(ln)
        flush()
    except Exception as e:
        print(f"  [跳过] {path}: {e}")
    return games, added


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "runs" / "live_boards.json"))
    ap.add_argument("--merge-pro", default=None, help="可选：合并 runs/pro_boards.json")
    ap.add_argument("--min-turn", type=int, default=4)
    ap.add_argument("--max-turn", type=int, default=14)
    args = ap.parse_args()

    by_turn = defaultdict(list)
    seen = set()

    # 先读已有输出（增量保留）
    out_path = Path(args.out)
    if out_path.exists() and not args.merge_pro:
        try:
            old = json.loads(out_path.read_text(encoding="utf-8"))
            for ts, boards in (old.get("turns") or {}).items():
                t = int(ts)
                for b in boards:
                    ms = b.get("minions") or []
                    key = (t, tuple((m["id"], m["atk"], m["hp"], bool(m.get("golden"))) for m in ms))
                    if key not in seen and ms:
                        seen.add(key)
                        by_turn[ts].append(b)
        except Exception:
            pass

    files = []
    if GAMES_DIR.exists():
        files.extend(sorted(GAMES_DIR.glob("*.log.gz")))
    if HS_LOGS.exists():
        files.extend(sorted(HS_LOGS.glob("Hearthstone_*/Power.log")))

    tot_games, tot_new = 0, 0
    for fp in files:
        g, a = extract_from_log(fp, by_turn, seen, args.min_turn, args.max_turn)
        tot_games += g
        tot_new += a

    if args.merge_pro and Path(args.merge_pro).exists():
        pro = json.loads(Path(args.merge_pro).read_text(encoding="utf-8"))
        for ts, boards in (pro.get("turns") or {}).items():
            t = int(ts)
            if t < args.min_turn or t > args.max_turn:
                continue
            for b in boards:
                ms = b.get("minions") or []
                key = (t, tuple((m["id"], m["atk"], m["hp"], bool(m.get("golden"))) for m in ms))
                if key not in seen and ms:
                    seen.add(key)
                    by_turn[ts].append(b)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps({"turns": dict(by_turn)}, separators=(",", ":")), encoding="utf-8")
    tot_boards = sum(len(v) for v in by_turn.values())
    print(f"扫描 {len(files)} 个日志（{tot_games} 局，新增 {tot_new} 个场面）→ 总计 {tot_boards} 个真实对手场面 → {out_path}")
    for t in range(args.min_turn, args.max_turn + 1):
        bs = by_turn.get(str(t)) or []
        if bs:
            stats = sorted(sum(m["atk"] + m["hp"] for m in b["minions"]) for b in bs)
            p50 = stats[len(stats) // 2]
            print(f"  T{t:2d}: {len(bs):4d} 个场面，总身材中位 {p50}")


if __name__ == "__main__":
    main()
