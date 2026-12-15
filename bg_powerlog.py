#!/usr/bin/env python3
"""只读解析炉石 Power.log，给出酒馆战棋当前局面（像 HDT 记牌器那样，只读日志文件）。

只做一件事：读日志文件。不注入、不发包、不读进程内存、不操作游戏。

用法见同目录 README.md。最常用：
    python3 bg_powerlog.py              # 实时跟踪最新一次启动的 Power.log
    python3 bg_powerlog.py --once FILE  # 解析整份日志，打印最后局面
    python3 bg_powerlog.py --json       # 每次局面变化输出一行 JSON（给后续模型用）

作为库：
    from bg_powerlog import PowerLogParser
    p = PowerLogParser(); p.feed_line(line) ...; p.snapshot() -> dict
"""

import argparse
import glob
import gzip
import json
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent  # /Users/kur1su/claude
CARDS_JSON = ROOT / "AutoTavern" / "crates" / "taverngym" / "data" / "cards.json"
OFFICIAL_JSON = ROOT / "AutoTavern" / "tools" / "overlays" / "37.2" / "official_258741.json"
LOG_DIRS = ["/Applications/Hearthstone/Logs", str(Path.home() / "Library/Logs/Blizzard Entertainment/Hearthstone")]

# ---------------------------------------------------------------- 卡牌数据

RE_SKIN = re.compile(r"_SKIN_\w+$")

class CardDB:
    """卡牌 ID -> 中文名、星级。数据来自已同步的 37.2 卡表（只读）。"""

    def __init__(self):
        self.cards = {}
        try:
            for c in json.loads(CARDS_JSON.read_text(encoding="utf-8"))["cards"]:
                self.cards[c["id"]] = {"name": c.get("name_zh") or c.get("name") or c["id"],
                                       "tier": c.get("tier") or 0, "kind": c.get("kind", "")}
        except (OSError, ValueError, KeyError):
            pass
        try:
            raw = json.loads(OFFICIAL_JSON.read_text(encoding="utf-8"))
            for c in raw.get("258741", []):
                if c["id"] not in self.cards:
                    self.cards[c["id"]] = {"name": c.get("name_zh") or c.get("name") or c["id"],
                                           "tier": c.get("techLevel") or 0,
                                           "kind": (c.get("type") or "").lower()}
        except (OSError, ValueError, KeyError):
            pass

    def get(self, cid):
        if not cid:
            return None
        if cid in self.cards:
            return self.cards[cid]
        if cid.endswith("_G") and cid[:-2] in self.cards:
            return self.cards[cid[:-2]]
        base = RE_SKIN.sub("", cid)  # 英雄 / 鲍勃皮肤：TB_BaconShop_HERO_02_SKIN_F
        if base != cid:
            return self.get(base)
        return None

    def name(self, cid):
        c = self.get(cid)
        return c["name"] if c else (cid or "?")


# ---------------------------------------------------------------- 日志解析

LINE = re.compile(r"^[DWEI] [\d:.]+ GameState\.(DebugPrint\w+)\(\) - (.*)$")
RE_GAME_ENTITY = re.compile(r"^GameEntity EntityID=(\d+)")
RE_PLAYER = re.compile(r"^Player EntityID=(\d+) PlayerID=(\d+)(?: GameAccountId=\[hi=(\d+) lo=(\d+)\])?")
RE_FULL_CREATE = re.compile(r"^FULL_ENTITY - Creating ID=(\d+) CardID=(\S*)")
RE_FULL_UPDATE = re.compile(r"^FULL_ENTITY - Updating (.+?) CardID=(\S*)")
RE_SHOW = re.compile(r"^SHOW_ENTITY - Updating Entity=(.+?) CardID=(\S*)")
RE_CHANGE = re.compile(r"^CHANGE_ENTITY - Updating Entity=(.+?) CardID=(\S*)")
RE_HIDE = re.compile(r"^HIDE_ENTITY - Entity=(.+) tag=(\S+) value=(\S+)")
RE_TAG_CHANGE = re.compile(r"^TAG_CHANGE Entity=(.+?) tag=(\S+) value=(\S*)")
RE_TAG = re.compile(r"^tag=(\S+) value=(\S*)")
RE_BRACKET_ID = re.compile(r"\bid=(\d+)(?:\s|\])")
RE_GAME_TYPE = re.compile(r"GameType=(\w+)")
RE_PLAYER_NAME = re.compile(r"^PlayerID=(\d+), PlayerName=(.*)$")

BOB_PREFIX = "TB_BaconShopBob"
KEYWORDS = [("TAUNT", "嘲讽"), ("DIVINE_SHIELD", "圣盾"), ("REBORN", "复生"), ("VENOMOUS", "烈毒"),
            ("POISONOUS", "剧毒"), ("WINDFURY", "风怒"), ("MEGA_WINDFURY", "超级风怒"),
            ("STEALTH", "潜行"), ("CLEAVE", "顺劈")]
SHOP_TYPES = {"MINION", "SPELL", "BATTLEGROUND_SPELL"}


def _val(v):
    try:
        return int(v)
    except ValueError:
        return v


class PowerLogParser:
    def __init__(self, cards=None):
        self.cards = cards or CardDB()
        self.reset()

    def reset(self):
        self.in_game = False
        self.game_type = None
        self.game_id = None
        self.entities = {}      # id -> {"card": str, "tags": {}}
        self.players = {}       # entity id -> {"pid", "hi", "lo", "name"}
        self.names = {}         # PlayerID -> name
        self.cur = None         # 正在接收 tag= 行的实体
        self.bob_eid = None     # 认出鲍勃所在的玩家后固定下来（战斗时它的英雄会换成对手）
        self.version = 0        # 每次有效变化 +1，用来判断要不要重打印
        # 战斗：服务器一次算完，GameState 里整场战斗不到 1 秒就过去（画面动画要晚几十秒），
        # 所以不实时显示战斗，只在战斗结束时留一份记录
        self.combat = None      # 进行中的战斗
        self.last_combat = None
        self.combats = []
        self._created = None    # 刚 FULL_ENTITY 创建、还在收 tag= 的实体

    # -- 实体引用解析
    def _ent(self, eid):
        return self.entities.setdefault(eid, {"card": "", "tags": {}})

    def _resolve(self, ref):
        ref = ref.strip()
        if ref.startswith("["):
            m = RE_BRACKET_ID.search(ref)
            return int(m.group(1)) if m else None
        if ref.isdigit():
            return int(ref)
        if ref == "GameEntity":
            return self.game_id
        for eid, p in self.players.items():
            if p.get("name") == ref:
                return eid
        # 战斗时鲍勃那个玩家会改用对手的名字出现
        if self.bob_eid is not None:
            if self.combat is not None and not self.combat.get("opponent"):
                self.combat["opponent"] = ref
            return self.bob_eid
        # 名字还没对上（例如对手显示成 UNKNOWN HUMAN PLAYER）：给还没名字的玩家
        unnamed = [eid for eid, p in self.players.items() if not p.get("name")]
        if len(unnamed) == 1:
            self.players[unnamed[0]]["name"] = ref
            return unnamed[0]
        return None

    def _set(self, eid, tag, value):
        if eid is None:
            return
        self._ent(eid)["tags"][tag] = _val(value)
        if tag == "BACON_DUMMY_PLAYER" and _val(value) and eid in self.players:
            self.bob_eid = eid  # 鲍勃所在的玩家带这个标签
        c = self.combat
        if c is not None and eid == c.get("_opp_hero_eid") and "_opp_end" not in c:
            if tag == "ZONE" and value != "PLAY":  # 战后清理前（之后血量、本会被清零）定格
                c["_opp_end"] = self._total(eid)
            elif tag == "PLAYER_TECH_LEVEL" and _val(value):
                c["opponent_tier"] = _val(value)
        if eid == self.game_id and tag == "BACON_IN_COMBAT_PHASE":
            self._combat_edge(bool(_val(value)))
        elif self.combat is not None and tag == "HERO_ENTITY" and eid == self.bob_eid:
            card = self.entities.get(_val(value), {}).get("card", "")
            if card and not card.startswith(BOB_PREFIX):
                self.combat["opponent_hero"] = card
                self.combat["_opp_hero_eid"] = _val(value)
                self.combat["opp_hp_before"] = self._total(_val(value))
                self.combat["opponent_tier"] = self._tag(_val(value), "PLAYER_TECH_LEVEL")
        self.version += 1

    def _total(self, eid):
        t = self.entities.get(eid, {}).get("tags", {})
        return t.get("HEALTH", 0) - t.get("DAMAGE", 0) + t.get("ARMOR", 0)

    def _hero_total(self):
        local, _ = self._local_and_bob()
        return self._total(self._tag(local, "HERO_ENTITY")) if local else 0

    def _combat_edge(self, start):
        game = self.entities.get(self.game_id, {"tags": {}})["tags"]
        if start and self.combat is None:
            self.combat = {"turn": (game.get("TURN", 0) + 1) // 2, "opponent": None,
                           "opponent_hero": None, "opponent_board": [], "my_board": [],
                           "hp_before": self._hero_total()}
            local, _ = self._local_and_bob()
            if local is not None:  # 开战前自己的场面（战斗复制品不一定带完整标签）
                self.combat["my_board"] = self._zone(self.players[local]["pid"], "PLAY", {"MINION"})
                self.combat["my_tier"] = self._tag(local, "PLAYER_TECH_LEVEL") or 1
                self.combat["my_hero"] = self.entities.get(self._tag(local, "HERO_ENTITY"), {}).get("card")
        elif not start and self.combat is not None:
            c = self.combat
            c["hp_after"] = self._hero_total()
            c["damage_taken"] = c["hp_before"] - c["hp_after"]
            oh = c.pop("_opp_hero_eid", None)
            if "_opp_ids" in c:
                self._take_opp_board()
            end = c.pop("_opp_end", None)
            c.pop("_started", None)
            if oh is not None:
                c["damage_dealt"] = c["opp_hp_before"] - (end if end is not None else self._total(oh))
            c["result"] = ("loss" if c["damage_taken"] > 0 else
                           "win" if c.get("damage_dealt", 0) > 0 else "tie")
            c["opponent_hero_name"] = self.cards.name(c["opponent_hero"]) if c["opponent_hero"] else None
            for k in ("opponent_board", "my_board"):
                c[k].sort(key=lambda x: x["pos"])
            self.last_combat = c
            self.combats.append(c)
            self.combat = None

    def _take_opp_board(self):
        ids = self.combat.pop("_opp_ids", [])
        self.combat["opponent_board"] = [self._card_view(i) for i in ids]

    def _finish_created(self):
        """战斗里新建的随从（双方战斗复制品）在 tag 收完时记下开战身材。"""
        eid, self._created = self._created, None
        # 只要对手英雄换上之后、第一个 BLOCK_START 之前建的：那是对方开战阵容；
        # 之前的是预载，之后的是战斗中召唤的
        if eid is None or self.combat is None or "_opp_hero_eid" not in self.combat \
                or self.combat.get("_started"):
            return
        t = self.entities[eid]["tags"]
        if t.get("CARDTYPE") != "MINION" or t.get("ZONE") != "PLAY":
            return
        local, bob = self._local_and_bob()
        ctrl = t.get("CONTROLLER")
        if bob is not None and ctrl == self.players[bob]["pid"]:
            # 复制品建好后还会紧跟几条 TAG_CHANGE 改身材，到第一个 BLOCK_START 再取
            self.combat.setdefault("_opp_ids", []).append(eid)
        elif local is not None and ctrl == self.players[local]["pid"]:
            self.combat.setdefault("my_copies", []).append(self._card_view(eid))

    # -- 喂一行
    def feed_line(self, line):
        m = LINE.match(line.rstrip("\r\n"))
        if not m:
            return
        kind, body = m.group(1), m.group(2)
        if kind == "DebugPrintGame":
            g = RE_GAME_TYPE.search(body)
            if g:
                self.game_type = g.group(1)
                self.version += 1
            n = RE_PLAYER_NAME.match(body.strip())
            if n:
                pid, name = int(n.group(1)), n.group(2).strip()
                self.names[pid] = name
                for p in self.players.values():
                    if p["pid"] == pid:
                        p["name"] = name
                self.version += 1
            return
        if kind != "DebugPrintPower":
            return
        b = body.strip()
        if b == "CREATE_GAME":
            # DebugPrintGame 的 GameType / 玩家名可能紧挨在 CREATE_GAME 前后打印，保留下来
            gt, names = self.game_type, self.names
            self.reset()
            self.in_game = True
            self.game_type, self.names = gt, names
            return
        if b.startswith("tag="):
            t = RE_TAG.match(b)
            if t and self.cur is not None:
                self._set(self.cur, t.group(1), t.group(2))
            return
        self.cur = None
        self._finish_created()
        if self.combat is not None and "_opp_hero_eid" in self.combat and b.startswith("BLOCK_START") \
                and not self.combat.get("_started"):
            self.combat["_started"] = True
            self._take_opp_board()
        if (m := RE_GAME_ENTITY.match(b)):
            self.game_id = int(m.group(1))
            self.cur = self.game_id
            self._ent(self.cur)
        elif (m := RE_PLAYER.match(b)):
            eid, pid = int(m.group(1)), int(m.group(2))
            self.players[eid] = {"pid": pid, "hi": int(m.group(3) or 0), "lo": int(m.group(4) or 0),
                                 "name": self.names.get(pid)}
            self.cur = eid
            self._ent(eid)
        elif (m := RE_FULL_CREATE.match(b)):
            self.cur = int(m.group(1))
            e = self._ent(self.cur)
            e["tags"] = {}
            e["card"] = m.group(2)
            self._created = self.cur
            self.version += 1
        elif (m := RE_FULL_UPDATE.match(b)) or (m := RE_SHOW.match(b)) or (m := RE_CHANGE.match(b)):
            self.cur = self._resolve(m.group(1))
            if self.cur is not None:
                self._ent(self.cur)["card"] = m.group(2)
                self.version += 1
        elif (m := RE_HIDE.match(b)):
            self._set(self._resolve(m.group(1)), m.group(2), m.group(3))
        elif (m := RE_TAG_CHANGE.match(b)):
            self._set(self._resolve(m.group(1)), m.group(2), m.group(3))

    # -- 局面
    def _local_and_bob(self):
        if not self.players:
            return None, None
        ps = list(self.players.items())
        bob = self.bob_eid
        local = None
        for eid, p in ps:
            if bob is not None:
                break
            hero = self.entities.get(self._tag(eid, "HERO_ENTITY"), {}).get("card", "")
            if hero.startswith(BOB_PREFIX) or (p["hi"] == 0 and p["lo"] == 0):
                bob = bob or eid
        if bob is not None and self.bob_eid is None and \
                self.entities.get(self._tag(bob, "HERO_ENTITY"), {}).get("card", "").startswith(BOB_PREFIX):
            self.bob_eid = bob
        for eid, p in ps:
            if eid != bob and p["lo"] != 0:
                local = eid
                break
        if local is None:  # 退路：手牌看得见卡 ID 的一方
            for eid, p in ps:
                if eid == bob:
                    continue
                if any(e["card"] and e["tags"].get("ZONE") == "HAND" and e["tags"].get("CONTROLLER") == p["pid"]
                       for e in self.entities.values()):
                    local = eid
                    break
        if bob is None:
            others = [eid for eid, _ in ps if eid != local]
            bob = others[0] if others else None
        return local, bob

    def _tag(self, eid, tag, default=None):
        e = self.entities.get(eid)
        return e["tags"].get(tag, default) if e else default

    def is_battlegrounds(self):
        if self.game_type:
            return "BATTLEGROUNDS" in self.game_type
        return any(e["card"].startswith("TB_BaconShop") for e in self.entities.values())

    def _card_view(self, eid):
        e = self.entities[eid]
        t = e["tags"]
        cid = e["card"]
        info = self.cards.get(cid)
        d = {
            "entity": eid, "card_id": cid, "name": self.cards.name(cid),
            "type": t.get("CARDTYPE"), "pos": t.get("ZONE_POSITION", 0),
            "tier": t.get("TECH_LEVEL") or (info["tier"] if info else 0),
            "golden": bool(t.get("PREMIUM")) or cid.endswith("_G"),
        }
        if t.get("CARDTYPE") == "MINION":
            d["atk"] = t.get("ATK", 0)
            d["hp"] = t.get("HEALTH", 0) - t.get("DAMAGE", 0)
            d["keywords"] = [zh for k, zh in KEYWORDS if t.get(k)]
            d["kw"] = [k for k, _ in KEYWORDS if t.get(k)]  # 英文标签名（和模拟器 Kw 名字一致）
        if t.get("FROZEN"):
            d["frozen"] = True
        if t.get("COST") is not None and t.get("CARDTYPE") == "BATTLEGROUND_SPELL":
            d["cost"] = t.get("COST")
        return d

    def _zone(self, pid, zone, types=None):
        out = []
        for eid, e in self.entities.items():
            t = e["tags"]
            if t.get("ZONE") != zone or t.get("CONTROLLER") != pid:
                continue
            if types and t.get("CARDTYPE") not in types:
                continue
            out.append(self._card_view(eid))
        out.sort(key=lambda c: c["pos"])
        return out

    def snapshot(self):
        game = self.entities.get(self.game_id, {"tags": {}})["tags"] if self.game_id else {}
        snap = {"in_game": self.in_game, "game_type": self.game_type,
                "battlegrounds": self.in_game and self.is_battlegrounds(),
                "finished": game.get("STATE") == "COMPLETE"}
        if not self.in_game:
            return snap
        local, bob = self._local_and_bob()
        if local is None:
            return snap
        me = self.players[local]["pid"]
        opp_pid = self.players[bob]["pid"] if bob in self.players else None
        turn = game.get("TURN", 0) or 0
        opp_hero = self.entities.get(self._tag(bob, "HERO_ENTITY"), {}).get("card", "") if bob else ""
        # 首选游戏实体的 BACON_IN_COMBAT_PHASE；没有时看对面英雄是不是鲍勃，再退到 TURN 奇偶
        combat_tag = game.get("BACON_IN_COMBAT_PHASE")
        if combat_tag is None:
            combat_tag = self._tag(local, "BACON_IN_COMBAT_PHASE")
        if combat_tag is not None:
            phase = "combat" if combat_tag else "recruit"
        elif opp_hero:
            phase = "recruit" if opp_hero.startswith(BOB_PREFIX) else "combat"
        else:
            phase = "recruit" if turn % 2 == 1 else "combat"
        hero_id = self._tag(local, "HERO_ENTITY")
        ht = self.entities.get(hero_id, {"tags": {}, "card": ""})
        res = self._tag(local, "RESOURCES", 0) or 0
        used = self._tag(local, "RESOURCES_USED", 0) or 0
        temp = self._tag(local, "TEMP_RESOURCES", 0) or 0
        snap.update({
            "player_name": self.players[local].get("name"),
            "turn": (turn + 1) // 2, "raw_turn": turn, "phase": phase,
            "hero": {"card_id": ht["card"], "name": self.cards.name(ht["card"]),
                     "hp": ht["tags"].get("HEALTH", 0) - ht["tags"].get("DAMAGE", 0),
                     "armor": ht["tags"].get("ARMOR", 0),
                     "place": ht["tags"].get("PLAYER_LEADERBOARD_PLACE")},
            "tier": self._tag(local, "PLAYER_TECH_LEVEL") or ht["tags"].get("PLAYER_TECH_LEVEL") or 1,
            "gold": res - used + temp, "max_gold": res,
            "board": self._zone(me, "PLAY", {"MINION"}),
            "hand": self._zone(me, "HAND"),
            "hero_power": [c for c in self._zone(me, "PLAY", {"HERO_POWER"})],
            "trinkets": self._zone(me, "PLAY", {"BATTLEGROUND_TRINKET"}),
            "shop": self._zone(opp_pid, "PLAY", SHOP_TYPES) if phase == "recruit" and opp_pid else [],
            "last_combat": self.last_combat,
            "combats": len(self.combats),
        })
        return snap


# ---------------------------------------------------------------- 展示

def _fmt_card(c):
    s = c["name"]
    if c.get("golden"):
        s = "★" + s
    if "atk" in c:
        s += f" {c['atk']}/{c['hp']}"
    if c.get("tier"):
        s += f" [{c['tier']}星]"
    if c.get("keywords"):
        s += " " + "".join(f"({k})" for k in c["keywords"])
    if c.get("frozen"):
        s += " ❄"
    return s


def render(s):
    if not s["in_game"]:
        return "未在对局中（等待新对局…）"
    if not s["battlegrounds"]:
        return f"当前对局不是酒馆战棋（GameType={s.get('game_type')}）"
    if "hero" not in s:
        return "酒馆战棋对局已开始，等待选英雄…"
    h = s["hero"]
    lines = [
        f"酒馆战棋 · 第 {s['turn']} 回合 · {'招募' if s['phase'] == 'recruit' else '战斗'}阶段"
        + ("（已结束）" if s["finished"] else ""),
        f"英雄 {h['name']}  血 {h['hp']}" + (f" 甲 {h['armor']}" if h['armor'] else "")
        + f"  酒馆 {s['tier']} 本  金币 {s['gold']}/{s['max_gold']}"
        + (f"  {'最终名次' if s['finished'] else '排名'} {h['place']}" if h.get("place") else ""),
    ]
    lc = s.get("last_combat")
    if lc:
        who = lc.get("opponent") or "?"
        if lc.get("opponent_hero_name"):
            who += f"（{lc['opponent_hero_name']}）"
        hurt = lc["damage_taken"]
        res = f"掉 {hurt} 血" if hurt > 0 else "没掉血"
        lines.append(f"上一战（第 {lc['turn']} 回合）对手 {who}，{res}；对方 {len(lc['opponent_board'])} 个随从："
                     + "、".join(_fmt_card(c) for c in lc["opponent_board"]))
    if s["hero_power"]:
        lines.append("技能  " + "、".join(c["name"] for c in s["hero_power"]))
    if s["trinkets"]:
        lines.append("饰品  " + "、".join(c["name"] for c in s["trinkets"]))
    if s["phase"] == "recruit":
        lines.append(f"商店 ({len(s['shop'])}):")
        lines += [f"  {i + 1}. {_fmt_card(c)}" for i, c in enumerate(s["shop"])] or ["  （空）"]
    else:
        lines.append("（战斗中）")
    lines.append(f"我的场面 ({len(s['board'])}/7):")
    lines += [f"  {i + 1}. {_fmt_card(c)}" for i, c in enumerate(s["board"])] or ["  （空）"]
    lines.append(f"手牌 ({len(s['hand'])}/10):")
    lines += [f"  {i + 1}. {_fmt_card(c)}" for i, c in enumerate(s["hand"])] or ["  （空）"]
    return "\n".join(lines)


# ---------------------------------------------------------------- 跟踪文件

def open_log(path):
    """打开 Power.log；存档的 .gz 也能直接读。"""
    if str(path).endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return open(path, encoding="utf-8", errors="replace")


def newest_power_log():
    cands = []
    for d in LOG_DIRS:
        cands += glob.glob(os.path.join(d, "Hearthstone_*", "Power.log"))
        cands += glob.glob(os.path.join(d, "Power.log"))
    sessions = []
    for d in LOG_DIRS:
        sessions += glob.glob(os.path.join(d, "Hearthstone_*"))
    newest_session = max(sessions, key=os.path.getmtime) if sessions else None
    if newest_session:  # 最新一次启动的目录；Power.log 可能还没生成
        return os.path.join(newest_session, "Power.log")
    return max(cands, key=os.path.getmtime) if cands else None


def follow(path_fixed, on_change, poll=0.25):
    """跟踪 Power.log。文件被截断、替换或原地重写时从头读新内容，但保留已建立的局面
    （客户端会在对局中途截断 Power.log，Rizling 记录过 17 局里 16 局出现、共 43 次）。"""
    parser = PowerLogParser()
    path, fh, pos, buf, ident, head = None, None, 0, "", None, b""
    last_version = -1
    while True:
        want = path_fixed or newest_power_log()
        if want != path:
            if fh:
                fh.close()
            path, fh, pos, buf, ident, head = want, None, 0, "", None, b""
            parser.reset()
            print(f"[跟踪] {path}", file=sys.stderr)
        if path and os.path.exists(path):
            st = os.stat(path)
            try:
                with open(path, "rb") as f:
                    cur_head = f.read(64)
            except OSError:
                cur_head = head
            rewound = fh is not None and (
                (st.st_dev, st.st_ino) != ident or st.st_size < pos
                or (len(head) == 64 and cur_head != head))
            if fh is None or rewound:
                if fh:
                    fh.close()
                fh = open(path, "r", encoding="utf-8", errors="replace")
                pos, buf, ident = 0, "", (st.st_dev, st.st_ino)
            head = cur_head
            chunk = fh.read()
            if chunk:
                pos = fh.tell()
                buf += chunk
                *lines, buf = buf.split("\n")
                for ln in lines:
                    parser.feed_line(ln)
        if parser.version != last_version:
            last_version = parser.version
            on_change(parser.snapshot())
        time.sleep(poll)


def main():
    ap = argparse.ArgumentParser(description="只读解析 Power.log，显示酒馆战棋当前局面")
    ap.add_argument("file", nargs="?", help="Power.log 路径（默认自动找最新一次启动的）")
    ap.add_argument("--once", action="store_true", help="解析整份文件，打印最后局面后退出")
    ap.add_argument("--json", action="store_true", help="输出 JSON（--once 时一份，跟踪时每次变化一行）")
    ap.add_argument("--no-clear", action="store_true", help="跟踪时不清屏，逐次追加打印")
    ap.add_argument("--save", action="store_true", help="每局打完自动存档到 games/（同 save_games.py）")
    a = ap.parse_args()

    if a.once:
        path = a.file or newest_power_log()
        if not path or not os.path.exists(path):
            sys.exit(f"找不到 Power.log：{path}")
        p = PowerLogParser()
        with open_log(path) as f:
            for ln in f:
                p.feed_line(ln)
        s = p.snapshot()
        print(json.dumps(s, ensure_ascii=False, indent=1) if a.json else render(s))
        return

    last = [None]
    saved = [False]

    def autosave(s):
        if not a.save:
            return
        if not s.get("finished"):
            saved[0] = False
            return
        if saved[0]:
            return
        saved[0] = True
        from save_games import save_file
        path = a.file or newest_power_log()
        try:
            save_file(path, log=lambda m: print(f"[存档] {m}", file=sys.stderr))
        except Exception as e:  # 存档失败不影响跟踪
            print(f"[存档失败] {e}", file=sys.stderr)

    def show(s):
        autosave(s)
        if a.json:
            out = json.dumps(s, ensure_ascii=False)
            if out != last[0]:
                print(out, flush=True)
            last[0] = out
            return
        out = render(s)
        if out == last[0]:
            return
        last[0] = out
        if not a.no_clear:
            sys.stdout.write("\x1b[2J\x1b[H")
        print(out + "\n", flush=True)

    try:
        follow(a.file, show)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
