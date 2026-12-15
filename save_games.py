#!/usr/bin/env python3
"""把 Power.log 按局切开，每局存成一个压缩文件，附一份索引。

    python3 save_games.py              # 扫 /Applications/Hearthstone/Logs 下所有启动目录
    python3 save_games.py FILE ...     # 只处理指定的 Power.log
    python3 save_games.py --all        # 连非酒馆战棋的对局也存

存到 livelog/games/：
    <日期>_<时间>_<种子>.log.gz   这一局的原始日志行（GameState 和 PowerTaskList 都留，原样）
    index.jsonl                   每局一行：种子、开始时间、英雄、名次、打到第几回合、是否打完、来源
同一局（按 GAME_SEED）再存一次时，只有新内容更长才覆盖，所以可以随时重复跑。
炉石只保留最近几次启动的日志目录，想留住对局要在它被删之前跑一次（或用 bg_powerlog.py --save）。
"""

import argparse
import datetime as dt
import glob
import gzip
import json
import os
import re
import sys
from pathlib import Path

from bg_powerlog import LOG_DIRS, PowerLogParser

OUT = Path(__file__).resolve().parent / "games"
CREATE = "GameState.DebugPrintPower() - CREATE_GAME"
RE_TS = re.compile(r"^[DWEI] (\d\d:\d\d:\d\d)\.\d+ ")
RE_SEED = re.compile(r"GameState\.DebugPrintPower\(\) - +tag=GAME_SEED value=(-?\d+)")
RE_SESSION = re.compile(r"Hearthstone_(\d{4})_(\d\d)_(\d\d)_(\d\d)_(\d\d)_(\d\d)")


def split_games(lines):
    """按 CREATE_GAME 切；紧挨在它前面、时间戳相同的行（GameType 等）归下一局。"""
    starts = []
    for i, ln in enumerate(lines):
        if CREATE in ln:
            ts = RE_TS.match(ln)
            j = i
            while ts and j > 0 and lines[j - 1].startswith(ln[:20]) and CREATE not in lines[j - 1]:
                j -= 1
            starts.append(j)
    return [lines[a:b] for a, b in zip(starts, starts[1:] + [len(lines)])]


def session_start(path):
    m = RE_SESSION.search(str(path))
    return dt.datetime(*map(int, m.groups())) if m else None


def summarize(chunk):
    p = PowerLogParser()
    seed = None
    for ln in chunk:
        p.feed_line(ln)
        if seed is None and (m := RE_SEED.search(ln)):
            seed = m.group(1)
    s = p.snapshot()
    hero = s.get("hero", {})
    return {
        "seed": seed, "game_type": s.get("game_type"), "battlegrounds": s.get("battlegrounds"),
        "finished": s.get("finished"), "turn": s.get("turn"),
        "hero": hero.get("name"), "hero_id": hero.get("card_id"),
        "place": hero.get("place") if s.get("finished") else None,
        "tier": s.get("tier"), "combats": len(p.combats),
    }


def save_file(path, keep_all=False, log=print):
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines(keepends=True)
    base = session_start(path)
    OUT.mkdir(exist_ok=True)
    idx_path = OUT / "index.jsonl"
    index = {}
    if idx_path.exists():
        for ln in idx_path.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                r = json.loads(ln)
                index[r["seed"]] = r
    saved = 0
    for chunk in split_games(lines):
        info = summarize(chunk)
        if not info["seed"] or (not keep_all and not info["battlegrounds"]):
            continue
        ts = RE_TS.match(chunk[0]) or next((RE_TS.match(x) for x in chunk if RE_TS.match(x)), None)
        start = None
        if base and ts:
            t = dt.datetime.strptime(ts.group(1), "%H:%M:%S").time()
            start = dt.datetime.combine(base.date(), t)
            if start < base:  # 跨了午夜
                start += dt.timedelta(days=1)
        stamp = start.strftime("%Y%m%d_%H%M") if start else "unknown"
        old = index.get(info["seed"])
        if old and old.get("lines", 0) >= len(chunk):
            continue
        name = old["file"] if old else f"{stamp}_{info['seed']}.log.gz"
        with gzip.open(OUT / name, "wt", encoding="utf-8") as g:
            g.writelines(chunk)
        info.update({"file": name, "start": start.isoformat(timespec="minutes") if start else None,
                     "source": str(path), "lines": len(chunk)})
        index[info["seed"]] = info
        saved += 1
        log(f"存了 {name}：{info['hero']}，打到第 {info['turn']} 回合，"
            + (f"第 {info['place']} 名" if info["place"] else "已结束" if info["finished"] else "未打完/日志不全"))
    with open(idx_path, "w", encoding="utf-8") as f:
        for r in sorted(index.values(), key=lambda r: r.get("start") or ""):
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return saved


def main():
    ap = argparse.ArgumentParser(description="按局保存 Power.log")
    ap.add_argument("files", nargs="*")
    ap.add_argument("--all", action="store_true", help="非酒馆战棋对局也存")
    a = ap.parse_args()
    files = a.files or sorted(f for d in LOG_DIRS for f in glob.glob(os.path.join(d, "Hearthstone_*", "Power.log")))
    if not files:
        sys.exit("没找到 Power.log")
    n = sum(save_file(f, a.all) for f in files)
    print(f"新存或更新 {n} 局，目录 {OUT}")


if __name__ == "__main__":
    main()
