#!/usr/bin/env python3
"""主模型当顾问：读真实对局的 Power.log，把局面对齐进 TavernGym，再让主模型说这一步该做什么。

只读日志、只给建议：不点鼠标、不碰客户端。

    python3 advise.py                    # 实时：跟踪最新 Power.log，招募阶段局面一变就给建议
    python3 advise.py FILE               # 离线：整局逐步对照「你做的」和「模型建议」，最后给一致率
    python3 advise.py FILE -v            # 离线，每一步都打印
    python3 advise.py --model PATH       # 换检查点（默认 runs/master/ppo3/best.safetensors，第三段 best）

模型在 Rust 里跑（tavern_ppo master --advise，CPU），本脚本把对齐好的模拟器状态（state_json）一行一行喂给它。
对齐方法同 replay.py：英雄、每回合血甲等级金币、每步商店场面手牌按日志改成一样。
大厅种族由日志里商店出现过的随从种族推断（出现最多的 5 个）。
"""

import argparse
import gzip
import json
import os
import shutil
import struct
import subprocess
import sys
import time
import tomllib
from collections import Counter
from pathlib import Path

import taverngym._core as tg

import replay as R
from actions import ActionExtractor, describe
from bg_powerlog import newest_power_log, open_log

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "target" / "release" / "tavern_ppo"
CONFIG = ROOT / "configs" / "master_infer_nocomp.toml"
CONFIG_D256 = ROOT / "configs" / "master_infer_nocomp_d256.toml"
MASTER_RUNS = ROOT / "runs" / "master"
WORK = ROOT / "runs" / "advise"

# 旧参考基线目录：有新模型时跳过，避免误选旧的对比基准
_LEGACY_RUNS = {"ppo6"}


def latest_model():
    """动态扫描 runs/master/*/best.safetensors，按修改时间自动选最新模型（永不过期）。"""
    cands = []
    if MASTER_RUNS.exists():
        for p in MASTER_RUNS.glob("*/best.safetensors"):
            if not p.is_file() or p.stat().st_size < 1024:
                continue
            cands.append(p)
    modern = [p for p in cands if p.parent.name not in _LEGACY_RUNS]
    pool = modern or cands
    if pool:
        return max(pool, key=lambda p: p.stat().st_mtime)
    return MASTER_RUNS / "ppo15_t12_scale" / "best.safetensors"


def _read_safetensors_shapes(path):
    """只读 safetensors 头部 JSON，提取张量形状用于兜底推断网络结构。"""
    with open(path, "rb") as f:
        n = struct.unpack("<Q", f.read(8))[0]
        hdr = json.loads(f.read(n).decode("utf-8"))
    return {k: v.get("shape") for k, v in hdr.items() if isinstance(v, dict) and "shape" in v}


def _find_train_config(model_path):
    """按 runs/master/<name>/best.safetensors 自动匹配对应的 configs/master_<name>.toml。"""
    run_name = Path(model_path).parent.name
    for cand in (
        Path(model_path).parent / "config.toml",
        ROOT / "configs" / f"master_{run_name}.toml",
        ROOT / "configs" / f"{run_name}.toml",
    ):
        if cand.exists():
            return cand
    return None


def _fmt_toml_val(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, str):
        return json.dumps(v)
    if isinstance(v, list):
        return "[" + ", ".join(_fmt_toml_val(x) for x in v) + "]"
    return json.dumps(str(v))


def config_for_model(model_path):
    """按模型对应的训练配置（或 safetensors 张量形状）动态生成干净的 CPU 无流派推理配置。"""
    model_path = Path(model_path)
    arch = "entity"
    net = {"d": 128, "heads": 4, "layers": 4, "emb": 32, "next_opp_tok": False}

    train_cfg = _find_train_config(model_path)
    if train_cfg:
        try:
            data = tomllib.loads(train_cfg.read_text(encoding="utf-8"))
            arch = data.get("arch", arch)
            if isinstance(data.get("net"), dict):
                net.update(data["net"])
        except Exception:
            pass
    elif model_path.exists():
        # 兜底：没有对应训练配置时，直接从 safetensors 权重形状反推 d / layers / emb / text_emb
        try:
            shapes = _read_safetensors_shapes(model_path)
            if "card_emb.weight" in shapes:
                net["emb"] = int(shapes["card_emb.weight"][1])
            for k, sh in shapes.items():
                if k.endswith("qkv.weight") and len(sh) == 2:
                    net["d"] = int(sh[1])
                    net["heads"] = 8 if net["d"] >= 256 else 4
                    break
            layer_ids = {int(k.split(".")[1]) for k in shapes if k.startswith("blocks.") and k.split(".")[1].isdigit()}
            if layer_ids:
                net["layers"] = max(layer_ids) + 1
            if any("text_proj" in k for k in shapes):
                te = ROOT / "runs" / "card_text_emb.safetensors"
                if te.exists():
                    net["text_emb"] = "runs/card_text_emb.safetensors"
        except Exception:
            pass

    WORK.mkdir(parents=True, exist_ok=True)
    out_cfg = WORK / f"infer_{model_path.parent.name}.toml"
    lines = [
        f"# 自动生成的推理配置（来源：{train_cfg.name if train_cfg else model_path.parent.name}）",
        'device = "cpu"',
        f"arch = {_fmt_toml_val(arch)}",
        "experts = false",
        "expert_mix = 0.0",
        "expert_mix_end = 0.0",
        "eval_sets = []",
        "opponents = []",
        "",
        "[net]",
    ]
    for k, v in net.items():
        lines.append(f"{k} = {_fmt_toml_val(v)}")
    out_cfg.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_cfg


def model_summary(model_path):
    """简短描述模型路径、修改时间与网络结构，方便启动/热更新日志展示。"""
    p = Path(model_path)
    rel = str(p.relative_to(ROOT)) if p.is_relative_to(ROOT) else str(p)
    mt = time.strftime("%m-%d %H:%M", time.localtime(p.stat().st_mtime)) if p.exists() else "?"
    cfg = config_for_model(p)
    try:
        net = tomllib.loads(cfg.read_text(encoding="utf-8")).get("net", {})
        te = "+text_emb" if net.get("text_emb") else ""
        opp = "+next_opp" if net.get("next_opp_tok") else ""
        spec = f"d={net.get('d', '?')} L={net.get('layers', '?')}{te}{opp}"
    except Exception:
        spec = "?"
    return f"{rel} ({spec}, 更新于 {mt})"


MODEL = latest_model()
TURN_CAPS = [37, 37, 50, 75, 87, 112, 112, 112, 150]  # 和 src/env.rs 一致

CAT = {c["id"]: c for c in json.loads(tg.catalog_json())}


# ───────────────────────── 模型进程

class Advisor:
    def __init__(self, model=MODEL, config=None):
        self.model = Path(model)
        self.config = Path(config) if config else config_for_model(self.model)
        self.proc = None
        self.err = None
        self._start()

    def _start(self):
        WORK.mkdir(parents=True, exist_ok=True)
        # 训练可能随时覆盖 best：拷到独立快照再读，热更新时也不与旧进程冲突
        self._snap = WORK / f"model_{os.getpid()}_{int(time.time() * 1000)}.safetensors"
        shutil.copyfile(self.model, self._snap)
        slots = self.model.parent / "slots.json"
        if slots.exists():
            shutil.copyfile(slots, WORK / "slots.json")
        self.err = open(WORK / "stderr.log", "w")
        env = os.environ.copy()
        env.setdefault("TPPO_ARRANGE_SIMS", "32")
        self.proc = subprocess.Popen(
            [str(BIN), "master", "--config", str(self.config), "--out", str(WORK / "out"), "--init", str(self._snap),
             "--advise", "--device", "cpu"],
            cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.err, text=True, bufsize=1)

    def probe_health(self):
        """用极简空局验证新模型已成功加载并能正常推理，防止热更新切到损坏/不兼容权重。"""
        g = tg.Game(0, tg.default_config_json())
        ans = self.ask("__health__", g.state_json(), topk=2)
        if "error" in ans or not ans.get("actions"):
            raise RuntimeError(f"模型健康检查未通过：{ans}")
        return True

    def restart(self):
        """模型子进程异常退出/管道断开时自动重启。"""
        try:
            self.close()
        except Exception:
            pass
        tail = ""
        try:
            txt = (WORK / "stderr.log").read_text(encoding="utf-8", errors="replace").strip().splitlines()
            if txt:
                tail = " | ".join(txt[-3:])
        except Exception:
            pass
        print(f"  [模型恢复] 推理进程异常退出，正在自动重启…{(' (' + tail + ')') if tail else ''}", file=sys.stderr)
        self._start()

    def _call(self, payload):
        raw = json.dumps(payload) + "\n"
        for attempt in range(2):
            try:
                if self.proc is None or self.proc.poll() is not None:
                    raise BrokenPipeError("advisor process exited")
                self.proc.stdin.write(raw)
                self.proc.stdin.flush()
                line = self.proc.stdout.readline()
                if not line:
                    raise BrokenPipeError("advisor EOF")
                return json.loads(line)
            except (BrokenPipeError, OSError, json.JSONDecodeError) as e:
                if attempt == 0:
                    self.restart()
                    continue
                if self.err:
                    self.err.flush()
                raise RuntimeError(f"模型进程重启后仍失败（{e}），见 {WORK / 'stderr.log'}") from e

    def ask(self, gid, state_json, topk=6):
        return self._call({"id": gid, "state": state_json, "topk": topk})

    def arrange(self, gid, state_json):
        return self._call({"id": gid, "state": state_json, "arrange": True})

    def close(self):
        if self.proc:
            try:
                if self.proc.stdin:
                    self.proc.stdin.close()
            except Exception:
                pass
            try:
                self.proc.wait(timeout=5)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None
        if self.err:
            try:
                self.err.close()
            except Exception:
                pass
            self.err = None
        snap = getattr(self, "_snap", None)
        if snap and Path(snap).exists():
            try:
                Path(snap).unlink()
            except Exception:
                pass
            self._snap = None


# ───────────────────────── 大厅、配置

def lobby_from_actions(actions):
    """日志里商店出现过的随从 → 出现最多的 5 个种族。"""
    cnt = Counter()
    for a in actions:
        for c in (a.get("before") or {}).get("shop", []):
            info = CAT.get(R.base(c.get("card_id", ""))[0])
            if info and info["kind"] == "minion":
                for r in info.get("races") or []:
                    if r not in ("ALL", "INVALID"):
                        cnt[r] += 1
    return [r for r, _ in cnt.most_common(5)]


def sim_config(races):
    cfg = json.loads(tg.default_config_json())
    cfg["turn_action_caps"] = TURN_CAPS
    if len(races) == 5:
        cfg["lobby_types"] = races
    return cfg


# ───────────────────────── 动作描述

def describe_action(i, view):
    me = view["me"]
    zone = lambda z: [R.Sim.item(x) for x in me.get(z) or []]
    nm = lambda c: (CAT.get(R.base(c.get("id", ""))[0]) or {}).get("name_zh") or c.get("id", "?")
    if i == 0:
        return "结束回合"
    if i == 1:
        return "刷新"
    if i == 2:
        return "冻结"
    if i == 3:
        return "升本"
    if i in (4, 5):
        return f"英雄技能{'' if i == 4 else '2'}"
    if i == 6:
        return "黑暗赐福"
    if i == 7:
        return "取消"
    if 8 <= i < 16:
        s = zone("shop")
        return f"买 商店第{i - 7}格 {nm(s[i - 8]) if i - 8 < len(s) else '?'}"
    if 16 <= i < 23:
        b = zone("board")
        return f"卖 场上第{i - 15}个 {nm(b[i - 16]) if i - 16 < len(b) else '?'}"
    if 23 <= i < 30:
        b = zone("board")
        return f"发动 场上第{i - 22}个 {nm(b[i - 23]) if i - 23 < len(b) else '?'}"
    if 30 <= i < 46:
        _, opts = R.pending_options(me)
        o = opts[i - 30] if i - 30 < len(opts) else None
        if isinstance(o, dict):
            return f"选 第{i - 29}个 {nm(o)}"
        return f"选 第{i - 29}个"
    if 46 <= i < 126:
        h, pos = divmod(i - 46, 8)
        hd = zone("hand")
        if h >= len(hd):
            return f"打出 手牌第{h + 1}张"
        info = CAT.get(R.base(hd[h].get("id", ""))[0]) or {}
        if info.get("kind", "minion") != "minion":
            return f"打出 手牌第{h + 1}张 {nm(hd[h])}"
        return f"打出 手牌第{h + 1}张 {nm(hd[h])} 到第{pos + 1}格"
    if 126 <= i < 196:
        h, b = divmod(i - 126, 7)
        hd, bd = zone("hand"), zone("board")
        return (f"磁力 手牌第{h + 1}张 {nm(hd[h]) if h < len(hd) else '?'} → "
                f"场上第{b + 1}个 {nm(bd[b]) if b < len(bd) else '?'}")
    return tg.action_name(i)


def human_index(a, sim):
    """日志里你做的这一步 → 模拟器动作下标（None = 不比）。"""
    if a["kind"] == "choose":
        _, opts = R.pending_options(sim.me())
        j = R.find_option(opts, a.get("card_id"))
        return None if j is None else 30 + j
    idx = R.translate(a, sim)
    return idx if isinstance(idx, int) else None


def loose_same(x, y):
    """打出同一张手牌、位置不同也算一样（站位交给搜索，不看模型的位置）。"""
    if x == y:
        return True
    if x is None or y is None:
        return False
    if 46 <= x < 126 and 46 <= y < 126:
        return (x - 46) // 8 == (y - 46) // 8
    return False


def fmt_advice(ans, view, k=3):
    acts = ans.get("actions", [])[:k]
    s = "，".join(f"{describe_action(x['a'], view)} {x['p']:.0%}" for x in acts)
    return s


# ───────────────────────── 离线对照

def offline(path, adv, verbose):
    x = ActionExtractor()
    with open_log(path) as f:
        for ln in f:
            x.feed_line(ln)
    games = x.finish()
    tot = Counter()
    for gi, acts in enumerate(games, 1):
        if not any(a.get("before", {}).get("battlegrounds") for a in acts):
            continue
        races = lobby_from_actions(acts)
        gid = f"{Path(path).name}#{gi}"
        st = Counter()
        last_comp = [None]

        def hook(sim, a, snap):
            if a["kind"] in ("shop_move", "move", "hero") or snap.get("phase") != "recruit":
                return
            hi = human_index(a, sim)
            if hi is None:
                return
            m = sim.mask()
            if not m[hi]:
                return
            view = sim.view()
            ans = adv.ask(gid, state_with_opponents(sim, x.p.combats))
            if "error" in ans:
                st["error"] += 1
                if verbose:
                    print("  模型出错：", ans["error"])
                return
            top = [x["a"] for x in ans["actions"]]
            st["steps"] += 1
            st["top1"] += loose_same(top[0], hi)
            st["top3"] += any(loose_same(t, hi) for t in top[:3])
            st["human_p"] += next((x["p"] for x in ans["actions"] if loose_same(x["a"], hi)), 0.0)
            if ans.get("comp_name") != last_comp[0]:
                print(f"  第{ans['turn']}回合 模型流派 → {ans['comp_name']}" +
                      (f"（{max(ans['comp_probs']):.0%}）" if ans.get("comp_probs") else ""))
                last_comp[0] = ans.get("comp_name")
            if verbose:
                mark = "✓" if loose_same(top[0], hi) else " "
                print(f"{mark} 第{a['turn']:>2}回合 你：{describe(a, R.CARDS.name):<28} 模型：{fmt_advice(ans, view)}")

        print(f"== {Path(path).name} 第 {gi} 局（大厅 {' '.join(races) or '?'}）")
        t0 = time.time()
        R.replay(acts, [], False, 1, hook=hook, config=sim_config(races))
        n = st["steps"] or 1
        print(f"   对照 {st['steps']} 步：模型第一建议 = 你的操作 {st['top1'] / n:.0%}，前三里有 {st['top3'] / n:.0%}，"
              f"模型给你这步的平均概率 {st['human_p'] / n:.0%}；出错 {st['error']}；用时 {time.time() - t0:.1f}s")
        tot.update(st)
    return tot


# ───────────────────────── 实时

def align_now(sim, snap, hand_override=None):
    """把模拟器改成日志最新这一刻的样子（回合、血甲等级金币、场面手牌商店）。"""
    t = snap.get("turn") or 0
    if sim.view()["turn"] < t:
        sim.set_player(health=99)
        if not sim.advance_to(t):
            return False
    h = snap.get("hero", {})
    sim.set_player(health=max(h.get("hp", 30), 1), armor=h.get("armor", 0),
                   tier=snap.get("tier", 1), gold=snap.get("gold", 0))
    for z in ("board", "hand", "shop"):
        cards = hand_override if (z == "hand" and hand_override is not None) else snap.get(z, [])
        if R.sig_board(R.sim_cards(sim.zone(z))) != R.sig_board(cards):
            sim.set_zone(z, cards)
    return True


def state_with_opponents(sim, combats):
    """把 Power.log 里记录过的真实上一场胜负（lost_last/won_last/tied_last）及最近 1–3 个真实对手战斗场面写入 state_json，
    既保证蓝壳始祖龟/任务/英雄技能读取到真实胜负，也让 arrange::best_order 能对真实对手做 32 场战斗模拟搜站位。"""
    if not combats:
        return sim.g.state_json()
    last_res = combats[-1].get("result")
    def _patch_last_result(st_obj):
        if last_res in ("loss", "win", "tie") and st_obj.get("players"):
            p0_stats = st_obj["players"][0].get("stats")
            if isinstance(p0_stats, dict):
                p0_stats["lost_last"] = (last_res == "loss")
                p0_stats["won_last"] = (last_res == "win")
                p0_stats["tied_last"] = (last_res == "tie")
        return st_obj
    # 按对手去重，保留每个对手最新一次见到的阵容（最近打过的排前面，最多取 3 个）
    latest = []
    seen_opps = set()
    for c in reversed(combats):
        board = c.get("opponent_board") or []
        if not board:
            continue
        key = c.get("opponent") or c.get("opponent_hero") or str(c.get("turn"))
        if key in seen_opps:
            continue
        seen_opps.add(key)
        latest.append(c)
        if len(latest) >= 3:
            break
    if not latest:
        return json.dumps(_patch_last_result(json.loads(sim.g.state_json())))
    seats = []
    for idx, c in enumerate(latest, start=1):
        try:
            sim.d({"cmd": "clear_zone", "p": idx, "zone": "board"})
            max_t, n = 1, 0
            for m in (c.get("opponent_board") or [])[:7]:
                cid, gold = R.base(m.get("card_id", ""))
                gold = gold or bool(m.get("golden"))
                if not cid or not R.is_minion(m):
                    continue
                sim.d({"cmd": "add_minion", "p": idx, "zone": "board", "card": cid, "golden": gold,
                       "atk": max(int(m.get("atk") or 1), 1), "hp": max(int(m.get("hp") or 1), 1)})
                if m.get("kw"):
                    sim.d({"cmd": "edit_minion", "p": idx, "zone": "board", "index": n, "keywords": m["kw"]})
                n += 1
                max_t = max(max_t, int(m.get("tier") or 1))
            tier = max(max_t, min(6, int(c.get("opp_tier") or c.get("my_tier") or max_t)))
            sim.d({"cmd": "set_player", "p": idx, "tier": tier, "health": 30})
            seats.append(idx)
        except Exception:
            continue
    st = _patch_last_result(json.loads(sim.g.state_json()))
    if not seats:
        return json.dumps(st)
    st["players"][0]["sees_all_boards"] = True
    for s in range(1, len(st["players"])):
        if s in seats:
            st["players"][s]["alive"] = True
            st["players"][s]["seen_board"] = st["players"][s]["board"]
        else:
            st["players"][s]["seen_board"] = []
    return json.dumps(st)


def live(adv, path_fixed=None, poll=0.5):
    x = ActionExtractor()
    path, fh, buf = None, None, ""
    last_sig = None
    print("顾问已就绪：进入酒馆战棋对局后，招募阶段每次局面变化给一次建议（Ctrl-C 退出）")
    while True:
        want = path_fixed or newest_power_log()
        if want != path and want and os.path.exists(want):
            path, fh, buf = want, open(want, encoding="utf-8", errors="replace"), ""
            x = ActionExtractor()
            print(f"[跟踪] {path}", file=sys.stderr)
        if fh:
            chunk = fh.read()
            if chunk:
                buf += chunk
                *lines, buf = buf.split("\n")
                for ln in lines:
                    x.feed_line(ln)
        snap = x.p.snapshot() if fh else {}
        if snap.get("battlegrounds") and snap.get("phase") == "recruit" and snap.get("hero") \
                and not snap.get("finished"):
            sig = json.dumps([snap.get("turn"), snap.get("gold"), snap.get("tier"),
                              R.sig_board(snap.get("board", [])), R.sig_ids(snap.get("hand", [])),
                              R.sig_ids(snap.get("shop", [])), bool(snap.get("choice"))], ensure_ascii=False)
            if sig != last_sig:
                last_sig = sig
                try:
                    advise_now(adv, x, snap)
                except Exception as e:  # 对齐失败不要让顾问退出
                    print(f"  （这一步没法对齐：{e}）")
        time.sleep(poll)


def advise_now(adv, x, snap):
    acts = list(x.actions)
    races = lobby_from_actions(acts + [{"before": snap}])
    t0 = time.time()
    st = R.replay(acts, [], False, 1, config=sim_config(races))
    sim = st.sim
    if not align_now(sim, snap):
        print("  模拟器跟不上这一回合，跳过")
        return
    view = sim.view()
    gid = f"live#{snap.get('player_name')}#{x.p.game_id}"
    ans = adv.ask(gid, state_with_opponents(sim, x.p.combats))
    if "error" in ans:
        print("  模型出错：", ans["error"])
        return
    shop = " ".join(R.CARDS.name(c["card_id"]) for c in snap.get("shop", []))
    print(f"\n第{snap['turn']}回合  金币 {snap.get('gold')}  {snap.get('tier')}本  血 {snap['hero'].get('hp')}"
          f"  流派 {ans['comp_name']}{'（转型）' if ans.get('switched') else ''}  局面价值 {ans['value']:+.2f}")
    print(f"  商店：{shop}")
    for k, a in enumerate(ans["actions"][:4], 1):
        print(f"  {k}. {describe_action(a['a'], view)}  {a['p']:.0%}")
    print(f"  （{time.time() - t0:.1f}s）")


def main():
    ap = argparse.ArgumentParser(description="主模型顾问：读 Power.log，给出建议动作（只读，不操作客户端）")
    ap.add_argument("file", nargs="?", help="离线对照：Power.log 或 games/*.log.gz")
    ap.add_argument("--live", action="store_true", help="实时跟踪（不给 FILE 时默认）")
    ap.add_argument("--model", default=str(MODEL))
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    if not BIN.exists():
        sys.exit(f"没有 {BIN}：先 CARGO_TARGET_DIR=target_master cargo build --release")
    adv = Advisor(a.model)
    try:
        if a.file and not a.live:
            tot = offline(a.file, adv, a.verbose)
            n = tot["steps"] or 1
            print(f"合计 {tot['steps']} 步：第一建议一致 {tot['top1'] / n:.1%}，前三 {tot['top3'] / n:.1%}，"
                  f"平均概率 {tot['human_p'] / n:.1%}")
        else:
            live(adv, a.file)
    except KeyboardInterrupt:
        pass
    finally:
        adv.close()


if __name__ == "__main__":
    main()
