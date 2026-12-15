#!/usr/bin/env python3
"""把 Power.log 里自己的整局操作放进 TavernGym 逐步重放，检查模拟器和真实对局是否一致。

    python3 replay.py [FILE]            # 默认最新 Power.log；也能读 games/*.log.gz
    python3 replay.py FILE -v           # 每一步都打印
    python3 replay.py FILE --json OUT   # 每步明细写成 jsonl

做法（模拟器的随机和真实对局不同，要先对齐再比）：
- 选英雄：把真实英雄塞进模拟器的候选里再选。
- 每回合开始：按日志设血、甲、等级、金币；其余 7 家由模拟器机器人打（它们的战斗不算）。
- 每一步之前：商店换成日志里那一刻的商店（随机，不算差异）；再比自己的场面、手牌、金币，
  不一致就记一次「步前差异」并改回日志的样子，免得一处差异一路带下去。
- 动作翻译成模拟器的 245 维动作；目标、发现按卡 ID 在模拟器的待选里找。
  发现的选项本身是随机的：模拟器里没有日志选的那张牌，记为「随机选项不同」，选放弃/第一个，下一步前补齐。
- 回合末：比模拟器场面和日志开战时的场面（卡、金色、攻血）。

指标：动作合法率、步前一致率（场面 / 手牌 / 金币）、回合末场面一致率。
"""

import argparse
import json
import sys

import taverngym._core as tg

from actions import describe, extract
from bg_powerlog import RE_SKIN, CardDB, newest_power_log

ME = 0
CARDS = CardDB()


def base(cid):
    cid = RE_SKIN.sub("", cid or "")
    return (cid[:-2], True) if cid.endswith("_G") else (cid, False)


def is_minion(card):
    info = CARDS.get(base(card["card_id"])[0])
    if info:
        return info["kind"] == "minion"
    return card.get("type") == "MINION"


class Sim:
    def __init__(self, seed=1, config=None):
        self.g = tg.Game(seed, json.dumps(config) if config else None)

    def d(self, cmd):
        return json.loads(self.g.debug(json.dumps(cmd)))

    def view(self):
        return json.loads(self.g.view(ME))

    def me(self):
        return self.view()["me"]

    def mask(self):
        return self.g.legal_mask(ME)

    # ---- 区域
    @staticmethod
    def item(x):
        """模拟器手牌/商店项可能包一层，取出卡本身。"""
        for k in ("item", "card", "minion", "spell"):
            if isinstance(x, dict) and isinstance(x.get(k), dict) and "id" in x[k]:
                return x[k]
        return x

    def zone(self, name):
        return [self.item(x) for x in self.me()[name]]

    def set_zone(self, name, cards):
        self.d({"cmd": "clear_zone", "p": ME, "zone": name})
        bad = []
        for c in cards:
            cid, gold = base(c["card_id"])
            gold = gold or bool(c.get("golden"))
            try:
                if is_minion(c):
                    n = len(self.me()[name])
                    self.d({"cmd": "add_minion", "p": ME, "zone": name, "card": cid, "golden": gold,
                            "atk": c.get("atk"), "hp": max(c.get("hp") or 1, 1)})
                    if c.get("kw") is not None:
                        self.d({"cmd": "edit_minion", "p": ME, "zone": name, "index": n, "keywords": c["kw"]})
                else:
                    self.d({"cmd": "add_spell", "p": ME, "zone": name, "card": cid})
            except ValueError as e:
                bad.append(f"{c['card_id']}: {e}")
        return bad

    def set_player(self, **kw):
        self.d({"cmd": "set_player", "p": ME, **kw})

    def advance_to(self, turn):
        """其余座位交给机器人，直到模拟器进入第 turn 回合、轮到自己。"""
        for _ in range(2000):
            if self.g.is_over():
                return False
            v = self.view()
            if v["turn"] >= turn and v["phase"] == "recruit" and self.g.needs_action(ME) \
                    and not v["me"]["ended_turn"]:
                return True
            moved = False
            for p in range(1, self.g.num_players):
                if self.g.needs_action(p):
                    self.g.bot_play(p)
                    moved = True
            if self.g.needs_action(ME):
                m = self.mask()
                if v["turn"] < turn or v["phase"] != "recruit":
                    if m[0]:
                        self.g.step(ME, 0)
                    else:  # 待选：选第一个合法的
                        self.g.step(ME, next(i for i in range(len(m)) if m[i]))
                    moved = True
            if not moved:
                return False
        return False


def sig_board(cards):
    return [(base(c["card_id"])[0], base(c["card_id"])[1] or bool(c.get("golden")), c.get("atk"), c.get("hp"))
            for c in cards]


def sig_ids(cards):
    return [(base(c["card_id"])[0], base(c["card_id"])[1] or bool(c.get("golden"))) for c in cards]


def sim_cards(items):
    out = []
    for x in items:
        out.append({"card_id": x.get("id", ""), "golden": x.get("golden", False), "atk": x.get("atk"),
                    "hp": x.get("hp"), "kw": x.get("keywords"), "type": x.get("type")})
    return out


def pending_options(me):
    pend = me.get("pending") or {}
    return pend, [Sim.item(o) for o in (pend.get("options") or pend.get("targets") or [])]


def find_option(opts, card_id=None, eid=None):
    for i, o in enumerate(opts):
        if eid is not None and o.get("eid") == eid:
            return i
    if card_id:
        want = base(card_id)
        for i, o in enumerate(opts):
            if (base(o.get("id", "")) [0], base(o.get("id", ""))[1] or bool(o.get("golden"))) == want:
                return i
        for i, o in enumerate(opts):  # 金色与否不同也算
            if base(o.get("id", ""))[0] == want[0]:
                return i
    return None


def target_eid(sim, tgt):
    if not tgt or tgt.get("index") is None:
        return None
    zone = {"board": "board", "shop": "shop", "hand": "hand"}.get(tgt["zone"])
    if not zone:
        return None
    z = sim.zone(zone)
    return z[tgt["index"]].get("eid") if tgt["index"] < len(z) else None


def translate(a, sim):
    """日志的一步 → 模拟器第一步的动作下标（目标、选择在后面单独处理）。"""
    k = a["kind"]
    if k == "refresh":
        return 1
    if k == "freeze":
        return 2
    if k == "upgrade":
        return 3
    if k == "end_turn":
        return 0
    if k == "hero_power":
        return 4
    if k == "buy" and a.get("shop") is not None:
        return 8 + a["shop"]
    if k == "sell" and a.get("board") is not None:
        return 16 + a["board"]
    if k == "activate" and a.get("board") is not None:
        return 23 + a["board"]
    if k == "play":
        h, pos = a["hand"], a.get("pos")
        if pos is None:
            pos = 0
        return 46 + 8 * h + min(pos, 7)
    if k == "move" and a.get("board") is not None and a.get("pos") is not None:
        if a["board"] == a["pos"]:
            return "noop"
        return 196 + 7 * a["board"] + min(a["pos"], 6)
    return None


class Stats:
    def __init__(self):
        self.c = {}
        self.rows = []

    def add(self, k, n=1):
        self.c[k] = self.c.get(k, 0) + n


def replay(actions, combats, verbose=False, seed=1, hook=None, config=None):
    """hook(sim, a, snap)：每一步对齐之后、执行之前调用（advise.py 在这里问模型）。"""
    sim = Sim(seed, config)
    st = Stats()
    name = CARDS.name
    end_board = {c["turn"]: c["my_board"] for c in combats}
    cur_turn = None
    expect_patch = False
    patched = set()       # 补齐时新建的实体（没有局内状态）
    after_patched = False  # 上一步用到了补齐出来的牌

    def log(msg):
        if verbose:
            print(msg)

    def finish_turn(t):
        if t in end_board and t >= 1:
            st.add("turns")
            ok = sig_board(sim_cards(sim.zone("board"))) == sig_board(end_board[t])
            st.add("turn_board_ok", ok)
            if not ok:
                log(f"  ✗ 第 {t} 回合末场面不一致：\n    模拟器 {sig_board(sim_cards(sim.zone('board')))}\n"
                    f"    日志   {sig_board(end_board[t])}")
            st.rows.append({"turn": t, "end_board_ok": ok})

    for a in actions:
        t = a["turn"] or 0
        snap = a["before"]
        if a["kind"] == "hero":
            sim.d({"cmd": "offer_hero", "p": ME, "hero": base(a["card_id"])[0]})
            _, opts = pending_options(sim.me())
            i = find_option(opts, a["card_id"])
            st.add("actions")
            if i is None:
                st.add("illegal")
                log(f"✗ 选英雄 {name(a['card_id'])}：模拟器里没有")
                continue
            sim.g.step(ME, 30 + i)
            st.add("legal")
            log(f"✓ 选英雄 {name(a['card_id'])}")
            continue
        if t != cur_turn:
            if cur_turn is not None:
                finish_turn(cur_turn)
                sim.set_player(health=99)  # 机器人的战斗不该把自己打死
            if not sim.advance_to(t):
                log(f"模拟器在第 {t} 回合前结束")
                break
            cur_turn = t
            log(f"── 第 {t} 回合（模拟器 {sim.view()['turn']}）")
            h = snap.get("hero", {})
            sim.set_player(health=max(h.get("hp", 30), 1), armor=h.get("armor", 0),
                           tier=snap.get("tier", 1), gold=snap.get("gold", 0))
            # 只在不一致时才改：补进去的牌没有局内状态（例如魔鳍学徒学会的法术）
            if sig_board(sim_cards(sim.zone("board"))) != sig_board(snap.get("board", [])):
                sim.set_zone("board", snap.get("board", []))
                patched |= {x.get("eid") for x in sim.zone("board")}
            if sig_ids(sim_cards(sim.zone("hand"))) != sig_ids(snap.get("hand", [])):
                sim.set_zone("hand", snap.get("hand", []))
                patched |= {x.get("eid") for x in sim.zone("hand")}
        if not snap.get("hero"):
            continue

        # 步前对齐：商店（随机，不计）
        if snap.get("phase") == "recruit":
            shop = snap.get("shop", [])
            if sig_ids(sim_cards(sim.zone("shop"))) != sig_ids(shop) or \
                    sig_board(sim_cards(sim.zone("shop"))) != sig_board([c for c in shop]):
                bad = sim.set_zone("shop", shop)
                if bad:
                    st.add("unknown_cards", len(bad))
        # 步前比较：场面、手牌、金币
        st.add("steps")
        diffs = []
        if sig_board(sim_cards(sim.zone("board"))) != sig_board(snap.get("board", [])):
            diffs.append("board")
        if sig_ids(sim_cards(sim.zone("hand"))) != sig_ids(snap.get("hand", [])):
            diffs.append("hand")
        if sim.me()["gold"] != snap.get("gold"):
            diffs.append("gold")
        if diffs:
            key = "diff_random" if expect_patch else "diff_patched" if after_patched else "diff"
            # 手牌张数一样、只是牌不同：多半是随机生成的牌（如塔德给的鱼人），算随机
            if diffs == ["hand"] and len(sim.zone("hand")) == len(snap.get("hand", [])):
                key = "diff_random"
            for z in diffs:
                st.add(f"{key}_{z}")
            if key == "diff":
                log(f"  ! 步前差异 {diffs}：模拟器 场 {sig_board(sim_cards(sim.zone('board')))} "
                    f"手 {sig_ids(sim_cards(sim.zone('hand')))} 金 {sim.me()['gold']}\n"
                    f"                 日志   场 {sig_board(snap.get('board', []))} "
                    f"手 {sig_ids(snap.get('hand', []))} 金 {snap.get('gold')}")
            if "board" in diffs:
                sim.set_zone("board", snap.get("board", []))
                patched |= {x.get("eid") for x in sim.zone("board")}
            if "hand" in diffs:
                sim.set_zone("hand", snap.get("hand", []))
                patched |= {x.get("eid") for x in sim.zone("hand")}
            if "gold" in diffs:
                sim.set_player(gold=snap.get("gold", 0))
        else:
            st.add("steps_same")
        expect_patch = False
        after_patched = False

        if hook:
            hook(sim, a, snap)
        desc = describe(a, name)
        st.add("actions")
        if a["kind"] == "choose":
            pend, opts = pending_options(sim.me())
            i = find_option(opts, a["card_id"])
            if not pend:
                st.add("choose_no_pending")
                log(f"  ? {desc}：模拟器没有待选，跳过（下一步前补齐）")
                expect_patch = True
                continue
            if i is None:
                st.add("choose_random_diff")
                m = sim.mask()
                leave = pend.get("leave")
                j = leave if isinstance(leave, int) and m[30 + leave] else next(
                    (x for x in range(16) if m[30 + x]), None)
                if j is not None:
                    sim.g.step(ME, 30 + j)
                log(f"  ~ {desc}：模拟器选项 {[o.get('id') for o in opts]} 里没有，选了别的，下一步前补齐")
                expect_patch = True
                continue
            try:
                sim.g.step(ME, 30 + i)
            except ValueError as e:
                st.add("illegal")
                log(f"✗ {desc}：{e}")
                expect_patch = True
                continue
            st.add("legal")
            log(f"✓ {desc}")
            continue

        if a["kind"] == "shop_move":  # 只是整理商店，商店每步都会按日志对齐
            st.add("cosmetic")
            st.add("actions", -1)
            continue
        idx = translate(a, sim)
        if idx == "noop":
            st.add("legal")
            log(f"✓ {desc}（原位，不动）")
            continue
        if idx is None:
            st.add("untranslated")
            log(f"? {desc}：翻译不了")
            continue
        m = sim.mask()
        if not m[idx]:
            st.add("illegal")
            log(f"✗ {desc} → {tg.action_name(idx)} 不合法；合法的有 "
                f"{[tg.action_name(i) for i in range(len(m)) if m[i]][:12]}")
            expect_patch = True
            continue
        tgt_eid = target_eid(sim, a.get("target"))
        src = {"play": ("hand", a.get("hand")), "activate": ("board", a.get("board"))}.get(a["kind"])
        if src and src[1] is not None:
            z = sim.zone(src[0])
            if src[1] < len(z) and z[src[1]].get("eid") in patched:
                after_patched = True
        try:
            sim.g.step(ME, idx)
        except ValueError as e:
            st.add("illegal")
            log(f"✗ {desc}：{e}")
            continue
        st.add("legal")
        log(f"✓ {desc} → {tg.action_name(idx)}")
        # 目标 / 抉择
        for _ in range(3):
            pend, opts = pending_options(sim.me())
            if not pend or pend.get("kind") in ("timewarp", "discover"):
                break
            if pend.get("kind") == "target":  # 目标待选是实体 id 列表
                i = opts.index(tgt_eid) if tgt_eid in opts else None
                if i is None and a.get("target"):  # 按卡 ID 退一步找
                    ids = {x.get("eid"): x.get("id") for z in ("board", "shop", "hand") for x in sim.zone(z)}
                    want = base(a["target"]["card_id"])[0]
                    i = next((k for k, e in enumerate(opts) if base(ids.get(e, ""))[0] == want), None)
            else:
                i = find_option(opts, (a.get("target") or {}).get("card_id"), tgt_eid)
            if i is None:
                st.add("target_missing")
                m = sim.mask()
                j = next((x for x in range(16) if m[30 + x]), None)
                log(f"  ? 目标：模拟器待选 {pend.get('kind')} {opts if pend.get('kind') == 'target' else [o.get('id') for o in opts]} 里找不到"
                    f" {a.get('target')}")
                if j is None:
                    break
                sim.g.step(ME, 30 + j)
                expect_patch = True
            else:
                sim.g.step(ME, 30 + i)
    if cur_turn is not None:
        finish_turn(cur_turn)
    st.sim = sim
    return st


def pct(a, b):
    return f"{a}/{b}（{a / b:.1%}）" if b else "0/0"


def main():
    ap = argparse.ArgumentParser(description="在模拟器里逐步重放 Power.log 的整局操作")
    ap.add_argument("file", nargs="?")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()
    path = a.file or newest_power_log()

    from actions import ActionExtractor
    from bg_powerlog import open_log
    x = ActionExtractor()
    combats_by_game = []
    with open_log(path) as f:
        for ln in f:
            if "GameState.DebugPrintPower() - CREATE_GAME" in ln and x.p.combats:
                combats_by_game.append(x.p.combats)
            x.feed_line(ln)
    combats_by_game.append(x.p.combats)
    games = x.finish()

    for gi, acts in enumerate(games, 1):
        combats = combats_by_game[gi - 1] if gi - 1 < len(combats_by_game) else []
        print(f"== 第 {gi} 局：{len(acts)} 步，{len(combats)} 场战斗")
        st = replay(acts, combats, a.verbose, a.seed)
        c = st.c
        acts_n = c.get("actions", 0)
        print(f"动作合法 {pct(c.get('legal', 0), acts_n - c.get('choose_random_diff', 0) - c.get('choose_no_pending', 0))}"
              f"；不合法 {c.get('illegal', 0)}，翻译不了 {c.get('untranslated', 0)}，"
              f"发现选项随机不同 {c.get('choose_random_diff', 0)}，模拟器没有待选 {c.get('choose_no_pending', 0)}，"
              f"目标找不到 {c.get('target_missing', 0)}")
        print(f"步前完全一致 {pct(c.get('steps_same', 0), c.get('steps', 0))}；差异："
              f"场面 {c.get('diff_board', 0)}，手牌 {c.get('diff_hand', 0)}，金币 {c.get('diff_gold', 0)}"
              f"（另有随机引起的 场 {c.get('diff_random_board', 0)} 手 {c.get('diff_random_hand', 0)}"
              f" 金 {c.get('diff_random_gold', 0)}；用到补齐的牌引起的 场 {c.get('diff_patched_board', 0)}"
              f" 手 {c.get('diff_patched_hand', 0)} 金 {c.get('diff_patched_gold', 0)}）")
        print(f"回合末场面一致 {pct(c.get('turn_board_ok', 0), c.get('turns', 0))}")


if __name__ == "__main__":
    main()
