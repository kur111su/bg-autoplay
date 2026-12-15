#!/usr/bin/env python3
"""标定用：你正常打一局，它在招募阶段（画面播完战斗后）每当手牌/场面/商店张数变化就截一张炉石窗口，
同时记下日志里这一刻的张数和卡，存到 livelog/calib/。不点鼠标。

    python3 calib_shots.py
需要：终端有「屏幕录制」权限（系统设置 → 隐私与安全性 → 屏幕录制）。
"""
import json
import subprocess
import time
from pathlib import Path

import macinput as mi
from autoplay import Tail

OUT = Path(__file__).resolve().parent / "calib"


def main():
    OUT.mkdir(exist_ok=True)
    tail = Tail()
    last, n = None, 0
    print(f"截图存到 {OUT}（Ctrl-C 停止）")
    while True:
        snap = tail.pump()
        time.sleep(0.4)
        if not snap.get("battlegrounds") or snap.get("phase") != "recruit" or not tail.client_ready(2.0):
            continue
        key = (snap.get("turn"), len(snap.get("hand", [])), len(snap.get("board", [])), len(snap.get("shop", [])),
               tail.x.choice_open)
        if key == last:
            continue
        wid = mi.window_id()
        if not wid:
            print("找不到炉石窗口")
            time.sleep(2)
            continue
        time.sleep(0.8)  # 等牌落定
        snap = tail.pump()
        n += 1
        name = f"{n:03d}_t{snap.get('turn')}_h{key[1]}_b{key[2]}_s{key[3]}"
        r = subprocess.run(["screencapture", "-x", "-o", f"-l{wid}", str(OUT / f"{name}.png")], capture_output=True)
        if r.returncode:
            print("截图失败（多半是终端没有屏幕录制权限）：", r.stderr.decode().strip())
            time.sleep(3)
            continue
        meta = {"bounds": mi.window_bounds(), "turn": snap.get("turn"),
                "hand": [c.get("card_id") for c in snap.get("hand", [])],
                "board": [c.get("card_id") for c in snap.get("board", [])],
                "shop": [c.get("card_id") for c in snap.get("shop", [])],
                "choice": tail.x.choice if tail.x.choice_open else None}
        (OUT / f"{name}.json").write_text(json.dumps(meta, ensure_ascii=False, default=str))
        print("截了", name)
        last = key


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
