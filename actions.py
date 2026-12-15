#!/usr/bin/env python3
"""从 Power.log 还原自己每一步操作（只读日志）。

每一步是一个 dict：
    turn      第几回合（招募阶段）
    kind      hero / refresh / freeze / upgrade / buy / sell / play / move / shop_move / hero_power /
              activate / choose / end_turn / other
    以及按 kind 不同的字段：shop（商店第几格，0 起）、board（场上第几格）、hand（手牌第几张）、
    pos（放到第几格，0 起）、target（目标的 {zone, index, card_id}）、card_id、options（发现的选项）
    before    做这一步之前的局面快照（bg_powerlog.snapshot），用来对齐模拟器

用法：
    python3 actions.py [FILE]          # 打印操作序列
    python3 actions.py [FILE] --json   # 每步一行 JSON（不带 before）
"""

import argparse
import json
import re
import sys

from bg_powerlog import PowerLogParser, newest_power_log, open_log

RE_OPT_HEAD = re.compile(r"GameState\.DebugPrintOptions\(\) - id=(\d+)")
RE_OPT = re.compile(r"GameState\.DebugPrintOptions\(\) - +option (\d+) type=(\S+) mainEntity=(.*?) error=(\S+)")
RE_OPT_TGT = re.compile(r"GameState\.DebugPrintOptions\(\) - +(target|subOption) (\d+) (?:entity|mainEntity)=(.*?) error=(\S+)")
RE_SEND = re.compile(r"GameState\.SendOption\(\) - selectedOption=(-?\d+) selectedSubOption=(-?\d+) "
                     r"selectedTarget=(-?\d+) selectedPosition=(-?\d+)")
RE_CH_HEAD = re.compile(r"GameState\.DebugPrintEntityChoices\(\) - id=(\d+) .*ChoiceType=(\S+)")
RE_CH_SRC = re.compile(r"GameState\.DebugPrintEntityChoices\(\) - +Source=(.*)$")
RE_CH_ENT = re.compile(r"GameState\.DebugPrintEntityChoices\(\) - +Entities\[(\d+)\]=(.*)$")
RE_CHOSEN = re.compile(r"GameState\.SendChoices\(\) - +m_chosenEntities\[(\d+)\]=(.*)$")
RE_SENDCH = re.compile(r"GameState\.SendChoices\(\) - id=(\d+)")
RE_ID = re.compile(r"\bid=(\d+)(?:\s|\])")
RE_CARD = re.compile(r"cardId=(\S*?)[\s\]]")

BUTTONS = {
    "TB_BaconShop_8p_Reroll_Button": "refresh",
    "TB_BaconShopLockAll_Button": "freeze",
    "TB_BaconShop_DragBuy": "buy",
    "TB_BaconShop_DragBuy_Spell": "buy",
    "TB_BaconShop_DragSell": "sell",
}


def _eid(ref):
    m = RE_ID.search(ref or "")
    return int(m.group(1)) if m else None


class ActionExtractor:
    def __init__(self):
        self.p = PowerLogParser()
        self.options = {}       # option index -> {"type", "main": eid, "targets": {i: eid}, "subs": {}}
        self.choice_open = False  # 有没选完的选择（选英雄 / 发现）
        self.choice = None      # 正在等选择的 {"type", "source", "entities": [eid]}
        self.chosen = []
        self.actions = []
        self.games = []         # 每局一份 actions

    # 局面里某个实体在哪：(zone_kind, index)
    def locate(self, eid):
        p = self.p
        e = p.entities.get(eid)
        if not e:
            return None
        t = e["tags"]
        local, bob = p._local_and_bob()
        me = p.players[local]["pid"] if local is not None else None
        bobp = p.players[bob]["pid"] if bob is not None else None
        zone, ctrl = t.get("ZONE"), t.get("CONTROLLER")
        if zone == "PLAY" and ctrl == bobp and t.get("CARDTYPE") in ("MINION", "SPELL", "BATTLEGROUND_SPELL"):
            zl = p._zone(bobp, "PLAY", {"MINION", "SPELL", "BATTLEGROUND_SPELL"})
            kind = "shop"
        elif zone == "PLAY" and ctrl == me and t.get("CARDTYPE") == "MINION":
            zl = p._zone(me, "PLAY", {"MINION"})
            kind = "board"
        elif zone == "HAND" and ctrl == me:
            zl = p._zone(me, "HAND")
            kind = "hand"
        elif zone == "PLAY" and ctrl == me and t.get("CARDTYPE") == "HERO_POWER":
            return {"zone": "hero_power", "index": 0, "card_id": e["card"]}
        elif zone == "PLAY" and t.get("CARDTYPE") == "HERO":
            return {"zone": "hero" if ctrl == me else "enemy_hero", "index": 0, "card_id": e["card"]}
        else:
            return {"zone": f"{zone}/{t.get('CARDTYPE')}", "index": None, "card_id": e["card"]}
        idx = next((i for i, c in enumerate(zl) if c["entity"] == eid), None)
        return {"zone": kind, "index": idx, "card_id": e["card"]}

    def _emit(self, a):
        s = self.p.snapshot()
        a["turn"] = s.get("turn")
        a["before"] = s
        self.actions.append(a)

    def _decode_option(self, opt, sub, target, pos):
        o = self.options.get(opt)
        if o is None:
            return {"kind": "other", "why": f"option {opt} not listed"}
        if o["type"] == "END_TURN":
            return {"kind": "end_turn"}
        main = o["main"]
        me = self.p.entities.get(main, {})
        card = me.get("card", "")
        tgt = self.locate(target) if target else None
        if card in BUTTONS:
            kind = BUTTONS[card]
            if kind == "buy":
                return {"kind": "buy", "shop": tgt and tgt["index"], "card_id": tgt and tgt["card_id"]}
            if kind == "sell":
                return {"kind": "sell", "board": tgt and tgt["index"], "card_id": tgt and tgt["card_id"]}
            return {"kind": kind}
        if card.startswith("TB_BaconShopTechUp"):
            return {"kind": "upgrade"}
        loc = self.locate(main)
        if loc is None:
            return {"kind": "other", "card_id": card}
        if loc["zone"] == "shop":
            if pos > 0:  # 拖动商店里的牌换位置（只是整理商店，不影响局面）
                return {"kind": "shop_move", "shop": loc["index"], "pos": pos - 1, "card_id": card}
            return {"kind": "buy", "shop": loc["index"], "card_id": card}
        if loc["zone"] == "hand":
            # HS 的 position 从 1 起，0 表示不需要位置（法术）
            return {"kind": "play", "hand": loc["index"], "pos": pos - 1 if pos > 0 else None,
                    "target": tgt, "sub": sub if sub >= 0 else None, "card_id": card}
        if loc["zone"] == "board":
            if pos > 0 and not target:
                return {"kind": "move", "board": loc["index"], "pos": pos - 1, "card_id": card}
            return {"kind": "activate", "board": loc["index"], "target": tgt, "card_id": card}
        if loc["zone"] == "hero_power":
            return {"kind": "hero_power", "target": tgt, "sub": sub if sub >= 0 else None, "card_id": card}
        return {"kind": "other", "zone": loc["zone"], "card_id": card, "target": tgt}

    def feed_line(self, ln):
        if "GameState.DebugPrintPower() - CREATE_GAME" in ln and self.actions:
            self.games.append(self.actions)
            self.actions = []
        if "GameState.DebugPrintOptions" in ln:
            if (m := RE_OPT_HEAD.search(ln)):
                self.options = {}
                self._last_opt = None
            elif (m := RE_OPT.search(ln)):
                i = int(m.group(1))
                self.options[i] = {"type": m.group(2), "main": _eid(m.group(3)), "ok": m.group(4) == "NONE"}
                self._last_opt = i
            elif (m := RE_OPT_TGT.search(ln)) and self._last_opt is not None:
                pass
            return
        if (m := RE_SEND.search(ln)):
            opt, sub, target, pos = (int(x) for x in m.groups())
            a = self._decode_option(opt, sub, target, pos)
            self._emit(a)
            return
        if "GameState.DebugPrintEntityChoices" in ln:
            if (m := RE_CH_HEAD.search(ln)):
                self.choice = {"type": m.group(2), "source": None, "entities": []}
                self.choice_open = True
            elif self.choice is not None and (m := RE_CH_SRC.search(ln)):
                self.choice["source"] = RE_CARD.search(m.group(1) + " ").group(1) if "cardId=" in m.group(1) else m.group(1)
            elif self.choice is not None and (m := RE_CH_ENT.search(ln)):
                cm = RE_CARD.search(m.group(2) + " ")
                self.choice["entities"].append({"entity": _eid(m.group(2)), "card_id": cm.group(1) if cm else ""})
            return
        if RE_SENDCH.search(ln):
            self.chosen = []
            self._choice_pending = True
            return
        if (m := RE_CHOSEN.search(ln)):
            self.choice_open = False
            eid = _eid(m.group(2))
            ch = self.choice or {"type": "?", "source": None, "entities": []}
            idx = next((i for i, x in enumerate(ch["entities"]) if x["entity"] == eid), None)
            cm = RE_CARD.search(m.group(2) + " ")
            kind = "hero" if ch["type"] == "MULLIGAN" else "choose"
            self._emit({"kind": kind, "index": idx, "card_id": cm.group(1) if cm else "",
                        "source": ch["source"], "options": [x["card_id"] for x in ch["entities"]]})
            return
        self.p.feed_line(ln)

    def finish(self):
        if self.actions:
            self.games.append(self.actions)
            self.actions = []
        return self.games


def extract(path):
    x = ActionExtractor()
    with open_log(path) as f:
        for ln in f:
            x.feed_line(ln)
    return x.finish()


def describe(a, name):
    k = a["kind"]
    if k == "buy":
        return f"买 商店第{(a['shop'] or 0) + 1}格 {name(a['card_id'])}"
    if k == "sell":
        return f"卖 场上第{(a['board'] or 0) + 1}个 {name(a['card_id'])}"
    if k == "play":
        s = f"打出 手牌第{a['hand'] + 1}张 {name(a['card_id'])}"
        if a.get("pos") is not None:
            s += f" 到第{a['pos'] + 1}格"
        if a.get("target"):
            s += f" 目标 {a['target']['zone']}#{a['target']['index']} {name(a['target']['card_id'])}"
        return s
    if k == "move":
        return f"换位 第{a['board'] + 1}个 {name(a['card_id'])} → 第{a['pos'] + 1}格"
    if k in ("hero", "choose"):
        return (f"{'选英雄' if k == 'hero' else '选择'} {name(a['card_id'])}"
                f"（{len(a['options'])} 选 1，来源 {name(a['source']) if a['source'] else '-'}）")
    if k == "hero_power":
        return f"英雄技能 {name(a['card_id'])}" + (f" 目标 {name(a['target']['card_id'])}" if a.get("target") else "")
    if k == "activate":
        return f"发动 场上第{(a['board'] or 0) + 1}个 {name(a['card_id'])}"
    if k == "shop_move":
        return f"整理商店 第{a['shop'] + 1}格 {name(a['card_id'])} → 第{a['pos'] + 1}格"
    return {"refresh": "刷新", "freeze": "冻结", "upgrade": "升本", "end_turn": "结束回合"}.get(k, f"其他 {a}")


def main():
    ap = argparse.ArgumentParser(description="从 Power.log 还原操作序列")
    ap.add_argument("file", nargs="?")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    path = a.file or newest_power_log()
    games = extract(path)
    name = PowerLogParser().cards.name
    for gi, acts in enumerate(games, 1):
        if not a.json:
            print(f"== 第 {gi} 局：{len(acts)} 步")
        for x in acts:
            if a.json:
                print(json.dumps({k: v for k, v in x.items() if k != "before"}, ensure_ascii=False))
            else:
                print(f"第{x['turn']:>2}回合  {describe(x, name)}")


if __name__ == "__main__":
    main()
