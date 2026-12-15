#!/usr/bin/env python3
"""主模型自动打酒馆战棋：读 Power.log → 对齐进 TavernGym → 主模型选动作 → 鼠标在炉石客户端里执行。

用户 2026-12-09 说明：暴雪同意这个 AI 上分实验。

    python3 autoplay.py --dry         # 只打印要做的动作和要点的坐标，不动鼠标
    python3 autoplay.py --confirm     # 每一步先打印，按回车才执行（第一次用这个）
    python3 autoplay.py               # 全自动
    python3 autoplay.py --probe       # 鼠标依次停到每个标定点（检查 layout.json）

准备：
- 炉石开着 Power 日志（见 README），窗口别被挡住，别动鼠标；终端要有「辅助功能」权限。
- 坐标在 layout.json（以客户区高度 H 为单位，x 相对客户区中线，y 从客户区顶边量）。

做法：每一步都先等日志反映出上一步的结果（局面签名变化，最多等 timeout 秒）再决定下一步；
一步点了没反应就把它记为这个局面下不可用，换模型的下一个建议；都不行就结束回合。
站位：结束回合前按当前流派的站位规则（arrange.rs 的 rule_order）一个个拖好；模型本身不出换位（训练时屏蔽了）。
发动随从：点随从，要目标就从随从拖到目标。黑暗赐福：点按钮（37.2 已关，基本用不到）。
"""

import argparse
import json
import os
import py_compile
import subprocess
import sys
import time
from pathlib import Path

import macinput as mi
import replay as R
from actions import ActionExtractor
from advise import CAT, Advisor, align_now, describe_action, latest_model, lobby_from_actions, model_summary, sim_config, state_with_opponents
from bg_powerlog import newest_power_log

HERE = Path(__file__).resolve().parent
LAYOUT_FILE = HERE / "layout.json"
HERO_RANK_FILE = HERE / "hero_rank.json"
ERROR_DIR = HERE / "errors"
STATS_FILE = HERE / "session_stats.jsonl"
UNFULFILLED_FILE = HERE / "unfulfilled.jsonl"
LOG_FILE = HERE / "autoplay.log"
WATCH_FILES = [HERE / "autoplay.py", HERE / "macinput.py", HERE / "advise.py"]


class _Tee:
    """同时输出到终端和 livelog/autoplay.log，方便局后自动排查每一步操作。"""

    def __init__(self, stream, path):
        self.stream = stream
        self.fh = open(path, "a", encoding="utf-8", buffering=1)

    def write(self, s):
        self.stream.write(s)
        try:
            self.fh.write(s)
        except Exception:
            pass
        return len(s)

    def flush(self):
        self.stream.flush()
        try:
            self.fh.flush()
        except Exception:
            pass

# 速度预设：dt 拖拽每帧间隔、poll 日志轮询间隔、settle 变化后稳定缓冲、drag_slow 是否强制慢速
SPEED_PRESETS = {
    "fast":   {"dt": 0.010, "poll": 0.05, "settle": 0.11, "drag_slow": False},
    "normal": {"dt": 0.013, "poll": 0.08, "settle": 0.16, "drag_slow": False},
    "safe":   {"dt": 0.017, "poll": 0.10, "settle": 0.22, "drag_slow": True},
}


def load_hero_rank():
    if HERO_RANK_FILE.exists():
        try:
            return json.loads(HERO_RANK_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}

DEFAULT_LAYOUT = {
    "titlebar": 28,            # 窗口模式下标题栏高度（点）；全屏时自动为 0
    "shop_y": 0.375, "board_y": 0.545, "hand_y": 0.945, "hand_cx": -0.045, "slot_dx": 0.129,
    "hand_dx_max": 0.118, "hand_width": 0.48,
    "bob": [0.005, 0.175], "hand_drop": [-0.045, 0.850],
    "upgrade": [-0.160, 0.180], "refresh": [0.155, 0.185], "freeze": [0.258, 0.165],
    "hero_power": [0.168, 0.770], "end_turn": [0.548, 0.460],
    "choice_y": 0.495, "choice_dx": {"2": 0.360, "3": 0.360, "4": 0.256, "5": 0.220},
    "choice_confirm": [0.000, 0.700],
    "hero_y": 0.450, "hero_dx": 0.260, "hero_confirm": [0.000, 0.780],
    "post_game": [0.000, 0.500], "play_btn": [0.490, 0.775],
    "magnet_dx": -0.045,
    "park": [0.720, 0.880],    # 右下角空白安全区：操作后归位，防止手牌/随从悬停放大导致坐标偏移
    "dark_gift": [0.220, 0.770],  # 37.2 里黑暗赐福按钮已关（模拟器里这个动作不会合法）
}


def load_layout():
    lay = dict(DEFAULT_LAYOUT)
    if LAYOUT_FILE.exists():
        lay.update(json.loads(LAYOUT_FILE.read_text()))
    return lay


class Screen:
    """layout 坐标 → 屏幕点。"""

    def __init__(self, lay):
        self.lay = lay
        self.refresh()

    def refresh(self):
        b = mi.window_bounds() or self.lay.get("fake_window")
        if not b:
            raise RuntimeError("找不到炉石窗口")
        x, y, w, h = b
        tb = 0 if y <= 1 else self.lay["titlebar"]
        self.left, self.right = x, x + w
        self.cx, self.top, self.bottom, self.H = x + w / 2, y + tb, y + h, h - tb

    def pt(self, dx, fy):
        px = min(max(self.cx + dx * self.H, self.left + 4), self.right - 4)
        py = min(max(self.top + fy * self.H, self.top + 4), self.bottom - 4)
        return (px, py)

    def named(self, k):
        return self.pt(*self.lay[k])

    def table(self, name, i, n):
        """标定表：layout.json 里 "<name>_table": {"张数": [[dx, y], ...]} 按实际截图量出的位置，有就优先用。"""
        t = self.lay.get(f"{name}_table", {}).get(str(n))
        return self.pt(*t[i]) if t and i < len(t) else None

    def row(self, i, n, y, name=None):
        return (name and self.table(name, i, n)) or self.pt((i - (n - 1) / 2) * self.lay["slot_dx"], y)

    def shop(self, i, n):
        return self.row(i, n, self.lay["shop_y"], "shop")

    def board(self, i, n):
        return self.row(i, n, self.lay["board_y"], "board")

    def hand(self, i, n):
        t = self.table("hand", i, n)
        if t:
            return t
        dx = min(self.lay["hand_dx_max"], self.lay["hand_width"] / max(n, 1))
        cx = self.lay.get("hand_cx", -0.045)
        rel = (i - (n - 1) / 2) / max((n - 1) / 2, 1)
        return self.pt(cx + (i - (n - 1) / 2) * dx, self.lay["hand_y"] + 0.022 * rel * rel)

    def choice(self, i, n):
        dx = self.lay["choice_dx"].get(str(n), 0.28)
        return self.pt((i - (n - 1) / 2) * dx, self.lay["choice_y"])

    def hero(self, i, n):
        return self.pt((i - (n - 1) / 2) * self.lay["hero_dx"], self.lay["hero_y"])


# ───────────────────────── 日志跟踪

class Tail:
    def __init__(self, path_fixed=None):
        self.path_fixed = path_fixed
        self.path, self.fh, self.buf = None, None, ""
        self.x = ActionExtractor()
        # 画面上的阶段：服务器一瞬间算完战斗（GameState 立刻回到招募），客户端要再播 7–16 秒动画，
        # 动画播到哪看 PowerTaskList 里 GameEntity 的 BACON_IN_COMBAT_PHASE；
        # 时空扭曲酒馆（BG34_BlackMarket）弹出时 BACON_IN_COMBAT_PHASE 仍为 1，改看 PowerTaskList 的 IS_A_SHOP_CHOICE_CARD
        self.client_combat, self.client_t = 0, 0.0
        self.client_bm_t = 0.0

    def pump(self):
        want = self.path_fixed or newest_power_log()
        if want != self.path and want and os.path.exists(want):
            self.path, self.fh, self.buf = want, open(want, encoding="utf-8", errors="replace"), ""
            self.x = ActionExtractor()
            print(f"[跟踪] {want}")
        if self.fh:
            chunk = self.fh.read()
            if chunk:
                self.buf += chunk
                *lines, self.buf = self.buf.split("\n")
                for ln in lines:
                    if "CREATE_GAME" in ln:
                        self.client_combat, self.client_t, self.client_bm_t = 0, time.time(), 0.0
                    elif "PowerTaskList.DebugPrintPower" in ln and "GameEntity tag=BACON_IN_COMBAT_PHASE value=" in ln:
                        self.client_combat = 1 if ln.rstrip().endswith("value=1") else 0
                        self.client_t = time.time()
                        if self.client_combat == 1:
                            self.client_bm_t = 0.0
                    elif "PowerTaskList.DebugPrintPower" in ln and "tag=IS_A_SHOP_CHOICE_CARD value=1" in ln:
                        self.client_bm_t = time.time()
                    self.x.feed_line(ln)
        return self.x.p.snapshot() if self.fh else {}

    def client_ready(self, settle=3.2):
        """画面已经回到招募阶段、并且鲍勃入场+发牌+升本/刷新按钮解锁动画放完（settle 秒）。"""
        return self.client_combat == 0 and time.time() - self.client_t >= settle


def sig(snap, x):
    frozen = [bool((x.p.entities.get(c.get("entity")) or {}).get("tags", {}).get("FROZEN")) for c in snap.get("shop", [])]
    return json.dumps([snap.get("turn"), snap.get("phase"), snap.get("gold"), snap.get("tier"),
                       R.sig_board(snap.get("board", [])), R.sig_ids(snap.get("hand", [])),
                       R.sig_ids(snap.get("shop", [])), frozen, x.choice_open,
                       [h.get("card_id") for h in snap.get("hero_power", [])]], ensure_ascii=False, default=str)


def check_effect(a, before, after):
    """按日志核对执行结果是不是符合预期（买/卖/打出/升本/刷新/磁力）；对就返回 None。"""
    if after.get("phase") != "recruit":
        return None  # 刚好烧绳切进战斗不算点错
    ids = lambda s, z: [R.base(c.get("card_id", ""))[0] for c in s.get(z, [])]
    if a == 3 and after.get("tier") == before.get("tier"):
        return f"想升本（当前 {before.get('tier')} 本），日志等级未变化"
    if a == 1 and ids(after, "shop") == ids(before, "shop") and after.get("gold") == before.get("gold"):
        return "想刷新商店，商店与金币均未变化"
    if 8 <= a < 16:
        i = a - 8
        want = ids(before, "shop")[i] if i < len(ids(before, "shop")) else None
        got = [c for c in ids(after, "hand")]
        for c in ids(before, "hand"):
            if c in got:
                got.remove(c)
        if want and want not in got and not (got == [] and len(ids(after, "board")) > len(ids(before, "board"))):
            return f"想买 {R.CARDS.name(want)}，手牌里多出来的是 {[R.CARDS.name(c) for c in got] or '无'}"
    if 16 <= a < 23:
        i = a - 16
        b = ids(before, "board")
        if i < len(b):
            left = ids(after, "board")
            for c in left:
                if c in b:
                    b.remove(c)
            if ids(before, "board")[i] not in b:
                return f"想卖 {R.CARDS.name(ids(before, 'board')[i])}，卖掉的是 {[R.CARDS.name(c) for c in b] or '无'}"
    if 46 <= a < 126:
        h = (a - 46) // 8
        hd = ids(before, "hand")
        if h < len(hd):
            rest = ids(after, "hand")
            gone = list(hd)
            for c in rest:
                if c in gone:
                    gone.remove(c)
            if hd[h] not in gone:
                return f"想打出 {R.CARDS.name(hd[h])}，打出的是 {[R.CARDS.name(c) for c in gone] or '无'}"
    if 126 <= a < 196:
        h = (a - 126) // 7
        hd = ids(before, "hand")
        if h < len(hd):
            rest = ids(after, "hand")
            gone = list(hd)
            for c in rest:
                if c in gone:
                    gone.remove(c)
            if hd[h] not in gone:
                return f"想磁力贴附 {R.CARDS.name(hd[h])}，手牌未消耗该牌"
    return None


# ───────────────────────── 主循环

class Bot:
    def __init__(self, a):
        self.a = a
        self.spd = SPEED_PRESETS.get(getattr(a, "speed", "normal"), SPEED_PRESETS["normal"])
        self.lay = load_layout()
        self.lay_mtime = LAYOUT_FILE.stat().st_mtime if LAYOUT_FILE.exists() else 0.0
        self.code_mtimes = {p: p.stat().st_mtime for p in WATCH_FILES if p.exists()}
        self.last_code_check = time.time()
        self.hero_rank = load_hero_rank()
        self.tail = Tail(a.file)
        self.adv = Advisor(a.model)
        self.model_path = Path(a.model)
        self.model_mtime = self.model_path.stat().st_mtime if self.model_path.exists() else 0.0
        self.last_model_check = time.time()
        self.bad_reload = None  # 记录加载失败的 (path, mtime)，避免反复刷屏重试
        print(f"[模型] {model_summary(self.model_path)}")
        self.sim, self.sim_key, self.races = None, None, []
        self.bad = {}          # 局面签名 → 点了没反应的动作
        self.retries = {}      # 局面签名 → {a: 重试次数}
        self.activated_ents = set()  # (game_id, turn, entity_id)：本回合已尝试发动过的随从，防重复发动变换位死循环
        self.ended_turn = None
        self.mismatch = 0
        self.fin_gid, self.fin_t, self.last_q_t, self.q_clicks = None, 0.0, 0.0, 0
        self.idle_t = 0.0
        self.last_pts = []
        self.hand_map = []     # 模拟器手牌下标 → 客户端真实手牌下标（过滤掉锁住的牌，防止模型把 99% 概率给锁牌导致其余动作全 0% 乱刷）
        self.last_choice_t = 0.0
        self.was_choice_open = False
        self.t1_ready_gid, self.t1_seen_t = None, 0.0  # 第1回合开场发牌动画缓冲
        self.fb_tries = {}     # choice 签名 → 兜底尝试次数（防死磕同一点并自动切换点击/确认/拖拽策略）
        # 本次会话战绩统计
        self.session_games = []
        self.cur_game = {"gid": None, "t0": 0.0, "actions": 0, "timeouts": 0, "mismatches": 0, "turn": 0}

    def maybe_self_restart(self):
        """检测到 autoplay.py / macinput.py / advise.py 更新时，校验语法后原地 execv 自动重启（保留终端辅助功能权限）。"""
        now = time.time()
        if now - self.last_code_check < 3.0:
            return
        self.last_code_check = now
        changed = [p for p, mt in self.code_mtimes.items() if p.exists() and p.stat().st_mtime > mt + 0.5]
        if not changed:
            return
        try:
            for p in changed:
                py_compile.compile(str(p), doraise=True)
        except Exception as e:
            print(f"  [代码热重启] 检测到改动但语法未通过，暂不重启：{e}")
            return
        names = ", ".join(p.name for p in changed)
        print(f"\n[代码热重启] 检测到 {names} 已更新，原地自动重启（保留权限与参数）...")
        try:
            self.adv.close()
        except Exception:
            pass
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv(sys.executable, [sys.executable] + sys.argv)

    def maybe_reload_layout(self):
        """局间/空闲检测 layout.json 有无更新，有就无缝热重载坐标（无需重启脚本）。"""
        if not LAYOUT_FILE.exists():
            return
        mt = LAYOUT_FILE.stat().st_mtime
        if mt <= self.lay_mtime + 0.5:
            return
        try:
            self.lay = load_layout()
            self.lay_mtime = mt
            print("  [坐标热更新] 已重新加载 layout.json")
        except Exception as e:
            print(f"  [坐标热更新] 读取 layout.json 失败：{e}")

    def maybe_reload_model(self):
        """局间/大厅检查有没有更新的 best.safetensors（含新实验目录），健康校验通过后无缝热更新。"""
        self.maybe_reload_layout()
        self.last_model_check = time.time()
        want = self.model_path if self.a.model_fixed else latest_model()
        if not want.exists():
            return
        mt = want.stat().st_mtime
        if want == self.model_path and mt <= self.model_mtime + 1.0:
            return
        if self.bad_reload == (want, mt):
            return
        print(f"  [热更新] 监测到新模型 {model_summary(want)}，正在加载并校验...")
        new_adv = None
        try:
            new_adv = Advisor(str(want))
            new_adv.probe_health()
            try:
                self.adv.close()
            except Exception:
                pass
            self.adv = new_adv
            self.model_path, self.model_mtime = want, mt
            self.bad_reload = None
            print("  [热更新] 校验通过，已无缝切换到新模型")
        except Exception as e:
            if new_adv is not None:
                try:
                    new_adv.close()
                except Exception:
                    pass
            self.bad_reload = (want, mt)
            print(f"  [热更新] 加载/校验失败（保留旧模型继续打）：{e}")

    def archive_live_boards(self):
        """局间后台归档本局日志，把真实对手场面追加进 runs/live_boards.json 并合并生成 runs/mixed_boards.json（供训练模拟器直接使用）。"""
        try:
            subprocess.Popen(
                [sys.executable, "-c",
                 "import subprocess, sys; "
                 f"subprocess.run([sys.executable, {str(HERE / 'save_games.py')!r}], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
                 f"subprocess.run([sys.executable, {str(HERE / 'export_live_boards.py')!r}], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
                 f"subprocess.run([sys.executable, {str(HERE / 'export_live_boards.py')!r}, '--merge-pro', 'runs/pro_boards.json', '--out', 'runs/mixed_boards.json'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)"],
                cwd=HERE.parent,
            )
            print("  [对手库] 已后台归档并更新 runs/live_boards.json + runs/mixed_boards.json（训练模拟器可用）")
        except Exception as e:
            print(f"  [对手库] 后台归档失败：{e}")

    def screen(self):
        return Screen(self.lay)

    # 鼠标动作（--dry 只打印）
    def do(self, what, *pts, slow=False, park=True):
        self.last_pts = [(float(p[0]), float(p[1])) for p in pts]
        tag = " [慢速重试]" if slow else ""
        print(f"    → {what}{tag} {[(round(p[0]), round(p[1])) for p in pts]}")
        if self.a.dry:
            return True
        mi.check_failsafe()
        if not mi.activate_app("Hearthstone"):
            print("  [焦点保护] 炉石未处于前台，跳过本次鼠标操作")
            return False
        if len(pts) == 1:
            mi.click(*pts[0], hold=0.12 if (slow or self.spd["drag_slow"]) else 0.09)
        else:
            mi.drag(*pts[0], *pts[1], dt=self.spd["dt"], slow=slow or self.spd["drag_slow"])
        if park:
            self.park_cursor()
        return True

    def park_cursor(self):
        """把鼠标移到棋盘外安全空白处，避免手牌/随从悬停展开导致下一次坐标偏移。"""
        if self.a.dry:
            return
        try:
            px, py = self.screen().named("park")
            mi.move(px, py, smooth=False)
        except Exception:
            pass

    def save_error_shot(self, reason, a, desc, snap):
        """操作超时或点错时自动截屏 + 标出点击/拖拽红点 + 存 JSON，方便事后微调 layout.json。"""
        if self.a.dry:
            return
        try:
            ERROR_DIR.mkdir(exist_ok=True)
            wid = mi.window_id()
            bounds = mi.window_bounds()
            ts = time.strftime("%m%d_%H%M%S")
            stem = f"{ts}_t{snap.get('turn', 0)}_a{a}"
            png = ERROR_DIR / f"{stem}.png"
            if wid:
                subprocess.run(["screencapture", "-x", "-o", f"-l{wid}", str(png)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                # 在图上标出实际点击/拖拽点（红圈/红箭头），一眼看出偏了多少
                if png.exists() and bounds and self.last_pts:
                    try:
                        import cv2
                        im = cv2.imread(str(png))
                        if im is not None:
                            bx, by, bw, bh = bounds
                            sx = im.shape[1] / max(bw, 1.0)
                            sy = im.shape[0] / max(bh, 1.0)
                            ppx = [(int(round((px - bx) * sx)), int(round((py - by) * sy))) for px, py in self.last_pts]
                            cv2.circle(im, ppx[0], 18, (0, 0, 255), 4)
                            if len(ppx) >= 2:
                                cv2.arrowedLine(im, ppx[0], ppx[1], (0, 0, 255), 4, tipLength=0.08)
                                cv2.circle(im, ppx[1], 14, (0, 165, 255), 4)
                            cv2.imwrite(str(png), im)
                    except Exception:
                        pass
            meta = {
                "time": ts, "reason": reason, "action": a, "desc": desc,
                "pts": self.last_pts, "bounds": bounds, "turn": snap.get("turn"),
                "hand": [c.get("card_id") for c in snap.get("hand", [])],
                "board": [c.get("card_id") for c in snap.get("board", [])],
                "shop": [c.get("card_id") for c in snap.get("shop", [])],
            }
            (ERROR_DIR / f"{stem}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2))
            print(f"  [错误留档] {png.relative_to(HERE.parent)}")
        except Exception as e:
            print(f"  [错误留档失败] {e}")

    def log_unfulfilled(self, kind, a, desc, snap, detail=""):
        """记录所有未实现/首次未命中/超时/错点/脱节步骤到 livelog/unfulfilled.jsonl，供巡检自动聚类优化。"""
        if self.a.dry:
            return
        rec = {
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "gid": self.tail.x.p.game_id,
            "turn": snap.get("turn"),
            "kind": kind,
            "action": a,
            "desc": desc,
            "detail": detail,
            "pts": [[round(p[0], 1), round(p[1], 1)] for p in self.last_pts],
            "nb": len(snap.get("board", [])),
            "nh": len(snap.get("hand", [])),
            "ns": len(snap.get("shop", [])),
        }
        try:
            with open(UNFULFILLED_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def wait_change(self, before, timeout):
        t0 = time.time()
        while time.time() - t0 < timeout:
            time.sleep(self.spd["poll"])
            snap = self.tail.pump()
            if sig(snap, self.tail.x) != before:
                time.sleep(self.spd["settle"])  # 让后续几行日志写完
                return self.tail.pump()
        return None

    def ensure_sim(self, snap):
        x = self.tail.x
        races = lobby_from_actions(list(x.actions) + [{"before": snap}])
        key = (x.p.game_id, tuple(sorted(races)) if len(races) == 5 else ())
        if self.sim is None or key != self.sim_key:
            st = R.replay(list(x.actions), [], False, 1, config=sim_config(races))
            self.sim, self.sim_key = st.sim, key
            print(f"  [模拟器] 重建（大厅 {' '.join(races)}）")
        return self.sim

    def gid(self):
        return f"auto#{self.tail.x.p.game_id}"

    def pick_hero(self, snap):
        ch = self.tail.x.choice
        ents = ch["entities"]
        n = len(ents)
        scored = []
        for i, e in enumerate(ents):
            cid = (e.get("card_id") or "").split("_SKIN_")[0]
            info = CAT.get(cid) or {}
            sc = self.hero_rank.get(cid, float(info.get("armor") or 0) * 0.5)
            scored.append((sc, i, R.CARDS.name(e["card_id"])))
        best_sc, best_i, best_nm = max(scored, key=lambda x: x[0])
        desc = "，".join(f"{nm}({sc:.0f})" for sc, _, nm in scored)
        print(f"选英雄：[{desc}] → 选第 {best_i + 1} 个 {best_nm}")
        before = sig(snap, self.tail.x)
        scr = self.screen()
        if not self.a.dry:
            time.sleep(1.2)  # 等选英雄界面发牌动画完全落地
        self.do(f"选英雄 {best_nm}", scr.hero(best_i, n), slow=True, park=False)
        if not self.a.dry:
            time.sleep(0.75)  # 等「确认」按钮动画亮起可点
            self.do("确认英雄", scr.named("hero_confirm"), slow=True)
            if self.wait_change(before, 2.5) is None:
                # 没生效则补点一次英雄+确认，防止动画未结束漏点
                self.do(f"补点英雄 {best_nm}", scr.hero(best_i, n), slow=True, park=False)
                time.sleep(0.65)
                self.do("补点确认英雄", scr.named("hero_confirm"), slow=True)
                self.wait_change(before, 3.0)

    def clear_ghost_pending(self, sim, snap):
        """客户端没有弹窗，但模拟器卡在残留 pending 选择里时，自动在模拟器内消掉幽灵 pending 再重新对齐。"""
        cleared = False
        for _ in range(4):
            pend, _ = R.pending_options(sim.me())
            if not pend:
                break
            mask = sim.mask()
            # 优先取消(7)，否则选第一个合法待选项(30..45)
            act = 7 if (len(mask) > 7 and mask[7]) else next((i for i in range(30, min(46, len(mask))) if mask[i]), None)
            if act is None:
                break
            try:
                sim.g.step(R.ME, act)
                cleared = True
            except ValueError:
                break
        if cleared:
            print("  [对齐修复] 清除了模拟器残留的幽灵 pending 状态")
            self.log_unfulfilled("ghost_pending", -1, "幽灵 pending", snap)
            playable_hand = [c for i, c in enumerate(snap.get("hand", [])) if not self.hand_card_locked(snap, i)]
            align_now(sim, snap, hand_override=playable_hand)

    def fallback_choice(self, snap):
        """客户端弹出了发现/饰品/时空扭曲酒馆选择框，但模拟器未同步进 pending 时的兜底选择，防止卡死。"""
        ents = (self.tail.x.choice or {}).get("entities") or []
        if not ents:
            return
        n = len(ents)
        src_id = (self.tail.x.choice or {}).get("source") or ""
        gold = snap.get("gold")
        ranked = []
        for i, e in enumerate(ents):
            cid = R.base(e.get("card_id", ""))[0]
            info = CAT.get(cid) or {}
            tags = (self.tail.x.p.entities.get(e.get("entity")) or {}).get("tags") or {}
            cost = tags.get("BACON_OVERRIDE_BG_COST")
            tier = float(info.get("tier") or 0)
            atk = float(e.get("atk") or info.get("atk") or 0)
            hp = float(e.get("hp") or info.get("hp") or 0)
            # 时空扭曲酒馆：优先买得起的牌（费用 <= 当前时空币），且偏好 2 费强卡 / 高星卡
            affordable = (cost is None or gold is None or cost <= gold)
            sc = (1000.0 if affordable else -1000.0) + (float(cost or 0) * 15.0 if src_id == "BG34_BlackMarket" else 0.0) + tier * 10.0 + atk + hp
            ranked.append((sc, i, e))
        ranked.sort(key=lambda x: x[0], reverse=True)

        ckey = (self.tail.x.p.game_id, snap.get("turn"), src_id, tuple(e.get("entity") for e in ents), gold)
        attempt = self.fb_tries.get(ckey, 0)
        self.fb_tries[ckey] = attempt + 1

        # 第 0 次选最高分；若失败则自动切换交互方式（点确认 / 拖到手牌区 / 换下一个候选），绝不死磕同一点
        pick_idx = min((attempt // 2) % n, n - 1) if src_id == "BG34_BlackMarket" else min(attempt % n, n - 1)
        _, best_i, ent = ranked[pick_idx]
        nm = R.CARDS.name(ent.get("card_id", ""))
        tag = "时空扭曲" if src_id == "BG34_BlackMarket" else "发现兜底"
        scr = self.screen()
        before = sig(snap, self.tail.x)
        pt = scr.choice(best_i, n)

        if src_id == "BG34_BlackMarket":
            # 时空扭曲酒馆：奇数次尝试拖拽购买（商店式），偶数次单击+补点确认（饰品式）
            if attempt % 2 == 0:
                print(f"  [{tag}] 尝试#{attempt + 1} 点选第 {best_i + 1}/{n} 个 {nm} + 确认")
                ok = self.do(f"{tag} {nm}", pt, slow=True, park=False)
                if ok and not self.a.dry:
                    time.sleep(0.55)
                    self.do("确认时空卡", scr.named("choice_confirm"), slow=True)
            else:
                print(f"  [{tag}] 尝试#{attempt + 1} 拖买第 {best_i + 1}/{n} 个 {nm}")
                ok = self.do(f"{tag}拖买 {nm}", pt, scr.named("hand_drop"), slow=True)
        else:
            print(f"  [{tag}] 自动选第 {best_i + 1}/{n} 个 {nm}")
            need_confirm = (n == 4 and not self.a.dry)
            ok = self.do(f"{tag} {nm}", pt, slow=True, park=not need_confirm)
            if ok and need_confirm:
                time.sleep(0.65)
                self.do("确认饰品", scr.named("choice_confirm"), slow=True)

        self.log_unfulfilled("fallback_choice", 30 + best_i, f"{tag} {nm}", snap, f"n={n},src={src_id},try={attempt + 1}")
        if ok and not self.a.dry:
            after = self.wait_change(before, self.a.timeout)
            if after is None:
                # 首次未生效立刻截红点图留档，方便巡检直接看清弹窗真实位置
                if attempt < 2:
                    self.save_error_shot(f"fallback_timeout:{src_id}", 30 + best_i, f"{tag} {nm}", snap)
                mi.right_click(*scr.named("park"))

    def hand_card_locked(self, snap, h):
        """从 Power.log 实体标签识别被锁住/当前不可打出的手牌（如寄生之魂/锁定卡的 LITERALLY_UNPLAYABLE）。"""
        hand = snap.get("hand") or []
        if h >= len(hand):
            return False
        eid = hand[h].get("entity")
        ent = self.tail.x.p.entities.get(eid) if eid is not None else None
        if not ent:
            return False
        tags = ent.get("tags") or {}
        return bool(tags.get("LITERALLY_UNPLAYABLE") or tags.get("UNPLAYABLE_VISUALS") or tags.get("CANT_PLAY"))

    def hero_power_usable(self, snap, idx=0):
        """从 Power.log 实体标签检查英雄技能是否可用（排除被动/已用/金币不足），省去无效等待。"""
        hps = snap.get("hero_power") or []
        if idx >= len(hps):
            return False
        eid = hps[idx].get("entity")
        ent = self.tail.x.p.entities.get(eid) if eid is not None else None
        if not ent:
            return True
        tags = ent.get("tags") or {}
        if tags.get("EXHAUSTED") or tags.get("BACON_HERO_POWER_ACTIVATED"):
            return False
        cost = tags.get("COST")
        if cost is not None and cost > (snap.get("gold") or 0):
            return False
        return True

    def record_game_result(self, snap):
        """记录本局战绩到 livelog/session_stats.jsonl 并打印本次会话统计。"""
        if self.cur_game["actions"] == 0 and self.cur_game["turn"] == 0:
            return  # 刚启动/热重启时若正好停在上一局结算页，不重复记录战绩
        place = snap.get("place")
        if place is None and isinstance(snap.get("hero"), dict):
            place = snap["hero"].get("place")
        try:
            place_num = int(place) if place is not None else None
        except (TypeError, ValueError):
            place_num = None
        rec = {
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "gid": self.tail.x.p.game_id,
            "model": str(self.model_path.relative_to(HERE.parent)) if self.model_path.is_relative_to(HERE.parent) else str(self.model_path),
            "place": place_num,
            "turns": max(self.cur_game["turn"], int(snap.get("turn") or 0)),
            "actions": self.cur_game["actions"],
            "timeouts": self.cur_game["timeouts"],
            "mismatches": self.cur_game["mismatches"],
            "secs": round(time.time() - self.cur_game["t0"], 1) if self.cur_game["t0"] else 0.0,
        }
        try:
            with open(STATS_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass
        if place_num is not None:
            self.session_games.append(rec)
            ps = [g["place"] for g in self.session_games]
            n = len(ps)
            avg = sum(ps) / n
            top4 = sum(1 for p in ps if p <= 4) / n
            win = sum(1 for p in ps if p == 1) / n
            print(f"  [战绩] 本局第 {place_num} 名（{rec['turns']}回合/{rec['actions']}步/超时{rec['timeouts']}/错点{rec['mismatches']}）"
                  f" | 本次共 {n} 局：均排 {avg:.2f}，前四 {top4:.0%}，吃鸡 {win:.0%}")

    def step(self):
        self.maybe_self_restart()
        snap = self.tail.pump()
        x = self.tail.x
        if not snap.get("battlegrounds") or snap.get("finished"):
            self.sim = None
            now = time.time()
            # 无论是否 --loop，局间或大厅空闲满 60 秒自动监测新模型并热更新
            if snap.get("finished") and self.fin_gid != x.p.game_id and not (self.a.loop and not self.a.confirm):
                self.fin_gid = x.p.game_id
                self.record_game_result(snap)
                self.archive_live_boards()
                self.maybe_reload_model()
            elif now - self.last_model_check >= 60.0:
                self.maybe_reload_model()
            if self.a.loop and not self.a.confirm:
                if snap.get("finished"):
                    gid = x.p.game_id
                    if self.fin_gid != gid:
                        self.fin_gid, self.fin_t, self.last_q_t, self.q_clicks = gid, now, 0.0, 0
                        place = snap.get("place") or (snap.get("hero") or {}).get("place") or "?"
                        print(f"\n[连打] 本局结束（第 {place} 名），8 秒后自动点结算并返回大厅开始下一局...")
                        self.record_game_result(snap)
                        self.archive_live_boards()
                        self.maybe_reload_model()
                    dt = now - self.fin_t
                    if 8.0 <= dt < 20.0 and now - self.last_q_t >= 3.5:
                        self.do("结算翻页", self.screen().named("post_game"))
                        self.last_q_t = now
                    elif dt >= 20.0 and now - self.last_q_t >= 14.0:
                        self.q_clicks += 1
                        # 如果点过开始仍未进新局，每隔一次先清一下可能残留的结算/任务弹窗再点开始
                        if self.q_clicks % 2 == 0:
                            self.do("清残留弹窗", self.screen().named("post_game"), park=False)
                            time.sleep(0.8)
                        self.do("开始下一局", self.screen().named("play_btn"))
                        self.last_q_t = now
                else:
                    # 大厅/弹窗/断线重连看门狗：非对局状态超过 90 秒，每 30 秒点一次结算+开始防卡死
                    if self.idle_t == 0.0:
                        self.idle_t = now
                    elif now - self.idle_t >= 90.0 and now - self.last_q_t >= 30.0:
                        print("\n[连打看门狗] 非对局超过 90 秒，尝试清弹窗并点开始...")
                        self.do("清弹窗", self.screen().named("post_game"))
                        time.sleep(1.0)
                        self.do("开始下一局", self.screen().named("play_btn"))
                        self.last_q_t = now
            return 1.0
        self.fin_gid = None
        self.idle_t = 0.0
        if self.cur_game["gid"] != x.p.game_id:
            self.cur_game = {"gid": x.p.game_id, "t0": time.time(), "actions": 0, "timeouts": 0, "mismatches": 0, "turn": 0}
        self.cur_game["turn"] = max(self.cur_game["turn"], int(snap.get("turn") or 0))
        if x.choice_open and x.choice and x.choice.get("type") == "MULLIGAN":
            self.pick_hero(snap)
            return 1.0
        # 时空扭曲酒馆（BG34_BlackMarket）弹出时 phase=="combat" 且 BACON_IN_COMBAT_PHASE 仍为 1，
        # 改用 PowerTaskList 的 IS_A_SHOP_CHOICE_CARD 时间戳判断客户端画面已展开
        if x.choice_open and x.choice and x.choice.get("source") == "BG34_BlackMarket":
            if self.tail.client_bm_t <= 0.0 or time.time() - self.tail.client_bm_t < 2.2:
                return 0.3
            self.fallback_choice(snap)
            return 0.8
        if snap.get("phase") != "recruit" or not snap.get("hero"):
            return 0.5
        if (snap.get("turn") or 0) < 1:
            return 0.5  # 第 0 回合是选英雄/初始化过渡期，绝不提前结束回合
        if not snap.get("shop") and (snap.get("gold") or 0) == 0 and not x.choice_open:
            return 0.5  # 新回合刚切换，商店与金币日志尚未写完，等刷出商店再行动
        if snap.get("turn") == 1 and snap.get("shop"):
            if self.t1_ready_gid != x.p.game_id:
                self.t1_ready_gid, self.t1_seen_t = x.p.game_id, time.time()
            if time.time() - self.t1_seen_t < 5.5:
                return 0.5  # 第1回合英雄落位+鲍勃首次发牌动画约5秒，等牌落地再买防拖空
        if not self.tail.client_ready():
            return 0.3  # 日志已到招募，画面还在播战斗
        if self.ended_turn == (x.p.game_id, snap.get("turn")):
            return 0.5
        sim = self.ensure_sim(snap)
        # 过滤掉被锁住/不可打出的手牌再喂给模拟器，防止模型把 99% 概率押在锁牌上导致其余动作全 0% 乱刷
        raw_hand = snap.get("hand", [])
        self.hand_map = [i for i in range(len(raw_hand)) if not self.hand_card_locked(snap, i)]
        playable_hand = [raw_hand[i] for i in self.hand_map]
        if not align_now(sim, snap, hand_override=playable_hand):
            print("  模拟器跟不上，等下一次")
            return 1.0
        # 追踪发现弹窗刚打开的时间：刚弹出时等 0.65s 让卡片展开动画落地，防止第一下点空
        if x.choice_open and not self.was_choice_open:
            self.last_choice_t = time.time()
        self.was_choice_open = bool(x.choice_open)
        if x.choice_open and time.time() - self.last_choice_t < 0.65:
            return 0.2
        # 客户端没弹窗但模拟器卡在残留 pending → 清掉幽灵 pending，防止跳过整回合直接结束
        if not x.choice_open and R.pending_options(sim.me())[0]:
            self.clear_ghost_pending(sim, snap)
        # 如果客户端弹出了发现/饰品框但模拟器未进 pending，直接走兜底选掉，防卡死
        if x.choice_open and x.choice and not R.pending_options(sim.me())[0]:
            self.fallback_choice(snap)
            return 0.2
        s0 = sig(snap, x)
        ans = self.adv.ask(self.gid(), state_with_opponents(sim, x.p.combats), topk=12)
        if "error" in ans:
            print("  模型出错：", ans["error"])
            return 1.0
        view = sim.view()
        banned = self.bad.setdefault(s0, set())
        board = snap.get("board", [])
        shop = snap.get("shop", [])
        shop_frozen = any((x.p.entities.get(c.get("entity")) or {}).get("tags", {}).get("FROZEN") for c in shop)
        turn = snap.get("turn")
        gid = x.p.game_id
        for c in ans["actions"][:3]:
            if not self.supported(c["a"]) and c["p"] >= 0.15:
                self.log_unfulfilled("unsupported", c["a"], describe_action(c["a"], view), snap, f"p={c['p']:.2f}")
        cands = [
            c for c in ans["actions"]
            if c["a"] not in banned and self.supported(c["a"])
            and not (c["a"] == 2 and shop_frozen)
            and not (c["a"] in (4, 5) and not self.hero_power_usable(snap, c["a"] - 4))
            and not (23 <= c["a"] < 30 and c["a"] - 23 < len(board)
                     and (gid, turn, board[c["a"] - 23].get("entity")) in self.activated_ents)
        ]
        print(f"\n第{snap['turn']}回合 金{snap.get('gold')} {snap.get('tier')}本 血{snap['hero'].get('hp')} "
              f"流派 {ans['comp_name']}：" + "，".join(f"{describe_action(c['a'], view)} {c['p']:.0%}" for c in cands[:3]))
        if not cands or cands[0]["a"] == 0:
            return self.end_turn(snap, s0)
        a = cands[0]["a"]
        if self.a.confirm and input("  回车执行，n 跳过本回合，q 退出：").strip().lower() in ("n", "q"):
            raise KeyboardInterrupt
        desc = describe_action(a, view)
        self.last_pts = []
        tries = self.retries.setdefault(s0, {})
        slow = tries.get(a, 0) > 0
        ok = self.execute(a, snap, sim, view, slow=slow)
        if ok is None:
            return 0.5  # 焦点保护跳过：不拉黑该动作，等窗口回到前台再试
        if not ok:
            self.log_unfulfilled("sim_rejected", a, desc, snap)
            banned.add(a)
            return 0.1
        self.cur_game["actions"] += 1
        if 23 <= a < 30 and a - 23 < len(board):
            # 同一随从每回合只允许发动一次，防止 align_now 重置模拟器后重复点发动变成换位死循环
            self.activated_ents.add((gid, turn, board[a - 23].get("entity")))
        after = None if self.a.dry else self.wait_change(s0, self.a.timeout)
        if after is None and not self.a.dry:
            tries[a] = tries.get(a, 0) + 1
            mi.right_click(*self.screen().named("park"))
            # 客户端未生效但前面 sim.g.step 已推进（例如升本改了 upgrade_cost），重置 sim 保证重试时合法动作一致
            if a == 3:
                self.sim = None
            if tries[a] < 2:
                self.log_unfulfilled("first_try_miss", a, desc, snap)
                print("  （日志没变化：右键复位，准备慢速重试一次）")
                return 0.20
            self.cur_game["timeouts"] += 1
            self.log_unfulfilled("timeout", a, desc, snap)
            print("  （重试仍无变化：这一步算没成功，记录错误截图并跳过）")
            self.save_error_shot("timeout", a, desc, snap)
            banned.add(a)
            # 若打出某张手牌失败，把这张牌的所有落点格一起在本局面跳过，避免从第1格傻试到第7格
            if 46 <= a < 126:
                h = (a - 46) // 8
                for p in range(8):
                    banned.add(46 + h * 8 + p)
        elif after is not None:
            if a == 1 and not self.a.dry:
                time.sleep(0.75)  # 刷新后等新商店随从/法术全部飞入落地，避免紧接着买牌第一下拖空
            # 若存在锁住的手牌，把模拟器动作里的手牌下标映射回客户端真实下标再做核对
            chk_a = a
            if 46 <= a < 126:
                sh, pos = divmod(a - 46, 8)
                rh = self.hand_map[sh] if sh < len(self.hand_map) else sh
                chk_a = 46 + rh * 8 + pos
            elif 126 <= a < 196:
                sh, b = divmod(a - 126, 7)
                rh = self.hand_map[sh] if sh < len(self.hand_map) else sh
                chk_a = 126 + rh * 7 + b
            bad = check_effect(chk_a, snap, after)
            if bad:
                self.mismatch += 1
                self.cur_game["mismatches"] += 1
                self.log_unfulfilled("mismatch", a, desc, snap, bad)
                print(f"  ！点错了：{bad}（连续 {self.mismatch} 次）")
                self.save_error_shot(f"mismatch: {bad}", a, desc, snap)
                if self.mismatch >= 3:
                    if self.a.loop:
                        print("  [连打保护] 连续 3 次点错：右键复位并停顿 1 秒重新对齐继续（不卡死挂机）")
                        mi.right_click(*self.screen().pt(0.0, 0.45))
                        time.sleep(1.0)
                    else:
                        print("  连续 3 次点错，坐标多半不准：暂停，按回车继续（先跑 --probe 检查 layout.json）")
                        input()
                    self.mismatch = 0
            else:
                self.mismatch = 0
        if self.a.dry:
            input("  [dry] 回车继续")
        return 0.05

    @staticmethod
    def supported(a):
        return 0 <= a < 7 or 8 <= a < 245

    def arrange(self, snap):
        """结束回合前按流派站位规则排场面：一次拖一个随从，每次等日志确认。"""
        n = len(snap.get("board", []))
        if n < 2:
            return
        ans = self.adv.arrange(self.gid(), state_with_opponents(self.sim, self.tail.x.p.combats))
        order = ans.get("order") or []
        if len(order) != n or order == list(range(n)):
            return
        names = [R.CARDS.name(c["card_id"]) for c in snap["board"]]
        print("  站位：" + " ".join(names[i] for i in order))
        cur = list(range(n))
        fails = 0
        for j in range(n):
            k = cur.index(order[j])
            if k == j:
                continue
            before = sig(snap, self.tail.x) + json.dumps([c.get("entity") for c in snap.get("board", [])])
            scr = self.screen()
            dst_x, dst_y = scr.board(j, n)
            # 按拖拽方向微偏一点越过中线，让炉石场上随从更稳地触发让位插槽
            bias = (0.022 if k < j else -0.022) * scr.H
            if not self.do(f"换位 {names[order[j]]} → 第{j + 1}格", scr.board(k, n), (dst_x + bias, dst_y)):
                return
            cur.insert(j, cur.pop(k))
            if not self.a.dry:
                t0 = time.time()
                lim = min(self.a.timeout, 1.8)
                changed = False
                while time.time() - t0 < lim:
                    time.sleep(0.08)
                    s2 = self.tail.pump()
                    if sig(s2, self.tail.x) + json.dumps([c.get("entity") for c in s2.get("board", [])]) != before:
                        snap = s2
                        changed = True
                        break
                if not changed:
                    fails += 1
                    if fails >= 2:
                        print("  站位连续 2 次未生效，收手直接结束回合防烧绳子")
                        return

    def end_turn(self, snap, s0):
        try:
            self.arrange(snap)
        except Exception as e:  # 站位失败不影响结束回合
            print("  站位出错：", e)
        print("  结束回合")
        self.do("结束回合", self.screen().named("end_turn"))
        self.ended_turn = (self.tail.x.p.game_id, snap.get("turn"))
        return 1.0

    # 选目标：模拟器待选是实体 id → 在模拟器视图里找区域和下标 → 屏幕坐标
    def target_point(self, sim, scr, snap, use_sim_board_len=False):
        ans = self.adv.ask(self.gid(), sim.g.state_json(), topk=4)
        ch = [c["a"] for c in ans.get("actions", []) if 30 <= c["a"] < 46]
        pend, opts = R.pending_options(sim.me())
        if not ch or not pend:
            return None, None
        j = ch[0] - 30
        eid = opts[j] if j < len(opts) else None
        if isinstance(eid, dict):
            eid = eid.get("eid")
        for z in ("board", "shop", "hand"):
            items = sim.zone(z)
            for i, it in enumerate(items):
                if it.get("eid") == eid:
                    # 打出随从后战吼选场上目标时，场上数量已变为 nb+1，用模拟器最新长度避免偏移半格
                    n = len(items) if (z == "board" and use_sim_board_len) else len(snap.get(z, []))
                    real_i = self.hand_map[i] if (z == "hand" and i < len(self.hand_map)) else i
                    pt = {"board": scr.board, "shop": scr.shop, "hand": scr.hand}[z](real_i, max(n, real_i + 1))
                    return pt, ch[0]
        return None, ch[0]

    def execute(self, a, snap, sim, view, slow=False):
        scr = self.screen()
        nb, nh, ns = len(snap.get("board", [])), len(snap.get("hand", [])), len(snap.get("shop", []))
        desc = describe_action(a, view)
        x = self.tail.x
        try:
            if a in (1, 2, 3):
                if not self.do(desc, scr.named({1: "refresh", 2: "freeze", 3: "upgrade"}[a]), slow=slow):
                    return None
                sim.g.step(R.ME, a)
                return True
            if a in (4, 5):
                sim.g.step(R.ME, a)
                tp, _ = self.target_point(sim, scr, snap) if sim.me().get("pending") else (None, None)
                if tp:
                    return True if self.do(desc + "（拖到目标）", scr.named("hero_power"), tp, slow=slow) else None
                return True if self.do(desc, scr.named("hero_power"), slow=slow) else None
            if a == 6:
                if not self.do(desc, scr.named("dark_gift"), slow=slow):
                    return None
                sim.g.step(R.ME, a)
                return True
            if 23 <= a < 30:
                i = a - 23
                src = scr.board(i, nb)
                sim.g.step(R.ME, a)
                # 不限 kind=="target"：像「滑滑」等发动后选手牌/选随从的随从，只要 pending 指向了 board/shop/hand 实体都自动点选目标
                tp, _ = self.target_point(sim, scr, snap) if sim.me().get("pending") else (None, None)
                if tp:
                    # 炉石发动场上随从不能从随从拖到随从（拖拽会变成换位死循环），必须先单击发动再单击目标
                    if not self.do(desc + "（点选发动）", src, slow=slow, park=False):
                        return None
                    time.sleep(0.40)
                    if not self.do("  发动目标", tp, slow=slow):
                        return None
                    self.finish_pending(sim)
                    return True
                return True if self.do(desc, src, slow=slow) else None
            if 196 <= a < 245:
                f, t = divmod(a - 196, 7)
                if not self.do(desc, scr.board(f, nb), scr.board(min(t, nb - 1), nb), slow=slow):
                    return None
                sim.g.step(R.ME, a)
                return True
            if 8 <= a < 16:
                if not self.do(desc, scr.shop(a - 8, ns), scr.named("hand_drop"), slow=slow):
                    return None
                sim.g.step(R.ME, a)
                return True
            if 16 <= a < 23:
                if not self.do(desc, scr.board(a - 16, nb), scr.named("bob"), slow=slow):
                    return None
                sim.g.step(R.ME, a)
                return True
            if 30 <= a < 46:
                j = a - 30
                if x.choice_open and x.choice:
                    # 发现：模拟器选项 → 日志里同一张牌的位置；找不到就点日志第 j 个
                    _, opts = R.pending_options(sim.me())
                    want = opts[j].get("id") if j < len(opts) and isinstance(opts[j], dict) else None
                    ents = x.choice["entities"]
                    k = next((i for i, e in enumerate(ents) if want and R.base(e["card_id"])[0] == R.base(want)[0]), None)
                    k = j if k is None else k
                    need_confirm = len(ents) == 4 and not self.a.dry
                    if not self.do(f"{desc}（日志第 {k + 1} 个 {R.CARDS.name(ents[min(k, len(ents) - 1)]['card_id'])}）",
                                   scr.choice(min(k, len(ents) - 1), len(ents)), slow=slow, park=not need_confirm):
                        return None
                    if need_confirm:
                        time.sleep(0.65)
                        self.do("确认饰品", scr.named("choice_confirm"), slow=True)
                    sim.g.step(R.ME, a)
                    return True
                return False
            if 46 <= a < 126:
                h, pos = divmod(a - 46, 8)
                hd = sim.zone("hand")
                info = CAT.get(R.base(hd[h].get("id", ""))[0]) if h < len(hd) else None
                is_minion = (info or {}).get("kind", "minion") == "minion"
                real_h = self.hand_map[h] if h < len(self.hand_map) else h
                src = scr.hand(real_h, nh)
                sim.g.step(R.ME, a)
                tp, _ = self.target_point(sim, scr, snap, use_sim_board_len=is_minion) \
                    if (sim.me().get("pending") or {}).get("kind") == "target" else (None, None)
                if is_minion:
                    pos = min(pos, nb)
                    if not self.do(desc, src, scr.board(pos, nb + 1), slow=slow, park=not bool(tp)):
                        return None
                    if tp:
                        time.sleep(0.55)
                        self.do("  战吼目标", tp, slow=slow)
                else:
                    # 非指向性法术拖到商店与场面之间的空白中线 (0.0, 0.46)，避免误触场上随从
                    if not self.do(desc + ("（拖到目标）" if tp else ""), src,
                                   tp or scr.pt(0.0, 0.460), slow=slow):
                        return None
                if tp:
                    self.finish_pending(sim)
                return True
            if 126 <= a < 196:
                h, b = divmod(a - 126, 7)
                bx, by = scr.board(b, nb)
                real_h = self.hand_map[h] if h < len(self.hand_map) else h
                if not self.do(desc, scr.hand(real_h, nh), (bx + self.lay["magnet_dx"] * scr.H, by), slow=slow):
                    return None
                sim.g.step(R.ME, a)
                return True
        except ValueError as e:
            print(f"  模拟器不接受 {desc}：{e}")
            return False
        return False

    def finish_pending(self, sim):
        """模拟器里把目标选掉（和客户端里选的一样），免得卡在待选上。"""
        ans = self.adv.ask(self.gid(), sim.g.state_json(), topk=4)
        for c in ans.get("actions", []):
            if 30 <= c["a"] < 46:
                try:
                    sim.g.step(R.ME, c["a"])
                except ValueError:
                    pass
                return

    def run(self):
        if not self.a.dry and not mi.can_post():
            sys.exit("终端没有「辅助功能」权限：系统设置 → 隐私与安全性 → 辅助功能，打开这个终端后重跑")
        print("自动打牌开始（Ctrl-C 或把鼠标甩到屏幕左上角可随时急停）")
        while True:
            try:
                time.sleep(self.step())
            except mi.FailsafeAbort as e:
                print(f"\n[急停] {e}")
                return
            except RuntimeError as e:
                print("  ", e)
                time.sleep(2)


def probe(lay):
    scr = Screen(lay)
    pts = [("Bob（卖）", scr.named("bob")), ("升本", scr.named("upgrade")), ("刷新", scr.named("refresh")),
           ("冻结", scr.named("freeze")), ("英雄技能", scr.named("hero_power")), ("结束回合", scr.named("end_turn")),
           ("开始对局", scr.named("play_btn"))]
    pts += [(f"商店 {i + 1}/7", scr.shop(i, 7)) for i in range(7)]
    pts += [(f"场上 {i + 1}/7", scr.board(i, 7)) for i in range(7)]
    pts += [(f"手牌 {i + 1}/5", scr.hand(i, 5)) for i in range(5)]
    pts += [(f"发现 {i + 1}/3", scr.choice(i, 3)) for i in range(3)]
    for name, p in pts:
        print(f"{name:10} {round(p[0])},{round(p[1])}")
        mi.move(*p)
        time.sleep(1.2)


def show_stats():
    if not STATS_FILE.exists():
        print("暂无自动打牌战绩记录（完成一局后会自动写入 livelog/session_stats.jsonl）")
        return
    rows = []
    for ln in STATS_FILE.read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            r = json.loads(ln)
            if r.get("place") is not None:
                rows.append(r)
        except Exception:
            pass
    if not rows:
        print("暂无有效排名记录")
        return
    ps = [r["place"] for r in rows]
    n = len(ps)
    print(f"历史自动打牌共 {n} 局：均排 {sum(ps)/n:.2f} | 前四 {sum(p<=4 for p in ps)/n:.1%} | 吃鸡 {sum(p==1 for p in ps)/n:.1%}")
    print(f"平均超时 {sum(r.get('timeouts',0) for r in rows)/n:.1f}/局 | 平均错点 {sum(r.get('mismatches',0) for r in rows)/n:.1f}/局")
    print("\n最近 10 局：")
    for r in rows[-10:]:
        print(f"  {r.get('time','?')}  第{r['place']}名  {r.get('turns',0):>2}回合  {r.get('actions',0):>3}步  "
              f"超时{r.get('timeouts',0)} 错点{r.get('mismatches',0)}  {r.get('model','')}")


def main():
    ap = argparse.ArgumentParser(description="主模型自动打酒馆战棋（鼠标操作炉石客户端）")
    ap.add_argument("file", nargs="?", help="指定 Power.log（默认最新）")
    ap.add_argument("--dry", action="store_true", help="不动鼠标，只打印")
    ap.add_argument("--confirm", action="store_true", help="每步按回车确认")
    ap.add_argument("--loop", action="store_true", help="打完自动点结算并点「开始」连续打下一局")
    ap.add_argument("--probe", action="store_true", help="鼠标依次停到每个标定点")
    ap.add_argument("--stats", action="store_true", help="查看历史自动打牌战绩统计")
    ap.add_argument("--speed", choices=list(SPEED_PRESETS), default="normal", help="鼠标操作速度档位（fast/normal/safe）")
    ap.add_argument("--timeout", type=float, default=3.0, help="每步等日志变化的秒数")
    ap.add_argument("--model", default=None)
    a = ap.parse_args()
    if a.stats:
        show_stats()
        return
    if a.probe:
        probe(load_layout())
        return
    tee = _Tee(sys.stdout, LOG_FILE)
    sys.stdout = tee
    sys.stderr = _Tee(sys.stderr, LOG_FILE)
    print(f"\n========== 启动 autoplay ({time.strftime('%Y-%m-%d %H:%M:%S')}) speed={a.speed} loop={a.loop} ==========")
    from advise import MODEL
    a.model_fixed = a.model is not None
    a.model = a.model or str(MODEL)
    bot = Bot(a)
    if a.dry and not mi.window_bounds():
        bot.lay["fake_window"] = [0, 0, 2560, 1440]  # 没开炉石时按全屏 2560×1440 演示坐标
    try:
        bot.run()
    except KeyboardInterrupt:
        print("\n停止")
    finally:
        bot.adv.close()


if __name__ == "__main__":
    main()
