# -*- coding: utf-8 -*-
"""政策事件早读 —— 把过去 24 小时的 A 级事件压成一段人话。

和 huijin_ai 的区别只有一个，但这个区别很关键：**没有 A 级事件就不生成**。
汇金每天都有数据，必须写一条；政策不是天天有，硬写就会变成凑字数。

三条硬规矩：

1. **静默优先**。窗口内 A 级事件为 0 就直接返回 None，不调模型、不落库，
   页面显示「过去 24 小时没有 A 级事件」——这本身就是有用的信息。
2. **不判断方向**。只写「谁、什么时候、发了什么、影响哪个面」，
   写「利好/利空/建议关注」一律视为跑题。方向判断没人能负责。
3. **不编造**。事件列表是 facts 给的，模型只负责组织顺序和措辞，
   不许补充没给出的数字、时间、机构。

存储：Redis LIST `tavern:macro:ai`，最新在头部，留 120 条。

用法：
    ./venv/bin/python macro_ai.py --run         # 生成（今天已有则跳过）
    ./venv/bin/python macro_ai.py --run --force
    ./venv/bin/python macro_ai.py --dry         # 只看 prompt，不花钱
    ./venv/bin/python macro_ai.py --show 5
"""

import argparse
import json
import os
import sys
from datetime import datetime, timedelta

import macro_watch as MW
from huijin_ai import _chat, pick_provider        # 同一套 provider 选择 + 重试逻辑

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CST = MW.CST

K_AI = "macro:ai"
MAX_ENTRIES = 120
WINDOW_HOURS = 24
DEFAULT_MAX_TOKENS = 1100
PER_GROUP = 8                    # 每个影响面最多送多少条给模型（按分数取前 N）

SYSTEM_PROMPT = """你是「政策事件早读」的作者。读者是每天开盘前扫一眼的人，他要的是：
过去 24 小时里，官方到底做了什么，跟他有关系的是哪几件。

写作要求：

1. **只写事实**：谁（机构）、什么时候、发了什么（动作）。标题里的数字照抄，不许换算。
2. **不判断方向**：不写利好、利空、超预期、不及预期；不写「建议关注」「可以布局」；
   不预测涨跌。只写「影响哪个面」（资金面 / 顺周期 / 外资 / 制度供给），不写影响大小。
3. **按影响面归类，不要逐条罗列**。同一类事件合并成一段，段首点出这一类。
   每条前面标了分数：**先写高分的**，85 分以上的必须写到；70 分以下的只在
   这一类没有更好的素材时带一句。别再按时间顺序平铺。
4. **平淡就写平淡**。如果只有一两条琐碎公告，就老实说「今天没什么硬消息」，
   不要为了凑字数把「某部门开了一场会」写成重大信号。
5. **不许编造**：不补充事实表里没有的数字、时间、机构、政策名。
   尤其不许说「近三天为零」「本周只有几条」这类对比 —— 表里没给对比，就不要自己算。
6. 字数 300~550。开头一段是结论（今天有没有值得看的事），后面分段讲，最后一句
   落到「今天该盯什么」（只能从给定的「还没到」日程里挑，已经过去的不要提）。

不要用 markdown 标题、不要用「**」加粗、不要列表符号。分段用空行。"""


# ---------------------------------------------------------------- 事实


def facts(now=None, hours=WINDOW_HOURS, rconn=None, prefix=None):
    """过去 N 小时的事件整理成「给模型看的事实」。所有统计都在这里算完。"""
    now = now or MW.now_cst()
    since = now - timedelta(hours=hours)

    evs = MW.recent(days=max(2, hours // 24 + 1), rconn=rconn, prefix=prefix, now=now)
    win = []
    for e in evs:
        dt = MW._dt(e.get("ts"))
        if dt and since <= dt <= now:
            win.append(e)
    a = [e for e in win if e.get("level") == "A"]
    b = [e for e in win if e.get("level") == "B"]

    groups = {}
    for e in a:
        groups.setdefault(e.get("tag") or "其他", []).append(e)
    # 按「影响面」的固定优先级排，不是按条数：资金面永远第一段
    order = ["货币政策", "金融数据", "经济数据", "财政", "监管", "外贸外资", "产业政策", "其他"]
    ordered = sorted(groups.items(), key=lambda kv: (
        order.index(kv[0]) if kv[0] in order else 99, -len(kv[1])))

    # 24 小时里有 60+ 条 A 级，全塞给模型等于没给 —— 它只会在 550 字里随便挑几条。
    # 所以每组只送分数最高的 PER_GROUP 条，并按分数从高到低排，让模型先看到要紧的。
    # 条数照实告诉它，避免它以为「就这些」。
    out_groups = []
    for t, v in ordered:
        v2 = sorted(v, key=lambda x: x["ts"], reverse=True)
        v2.sort(key=lambda x: -int(x.get("score") or 0))
        out_groups.append({
            "tag": t, "impact": MW.IMPACT.get(t, ""),
            "items": [{"ts": e["ts"], "src": e["src_name"], "title": e["title"],
                       "score": int(e.get("score") or 0)} for e in v2[:PER_GROUP]],
            "more": max(0, len(v2) - PER_GROUP),
        })

    # 近 3 天每天有几条 A 级。只给「昨天」这一条，是因为给一串数字模型会自己
    # 编出「近三天为零」这种结论（实测过）。单个数字它不敢乱说。
    yday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    yday_n = len([e for e in evs if e.get("date") == yday and e.get("level") == "A"])

    return {
        "now": now.strftime("%Y-%m-%d %H:%M"),
        "since": since.strftime("%Y-%m-%d %H:%M"),
        "hours": hours,
        "a_count": len(a),
        "b_count": len(b),
        "groups": out_groups,
        "yday": {"date": yday, "n": yday_n},
        "calendar": MW.calendar_today(now),
    }


def build_messages(f):
    lines = ["窗口：%s ~ %s（%d 小时）" % (f["since"], f["now"], f["hours"]),
             "A 级事件 %d 条，B 级 %d 条（B 级是人事/礼节/会议，不用写进正文）"
             % (f["a_count"], f["b_count"]), ""]

    if f["groups"]:
        lines.append("【A 级事件】")
        for g in f["groups"]:
            lines.append("· %s（影响面：%s）" % (g["tag"], g["impact"] or "—"))
            for it in g["items"]:
                lines.append("    [%d分] %s  %s  %s" % (
                    it.get("score") or 0, it["ts"][5:16], it["src"], it["title"]))
            if g.get("more"):
                lines.append("    （本类另有 %d 条低分事件未列出）" % g["more"])
        lines.append("")

    lines.append("【昨日 A 级事件】")
    lines.append("· %s：%d 条" % (f["yday"]["date"], f["yday"]["n"]))
    lines.append("")

    # 日历分两半：已经过去的不要再提（模型会把 16:00 的发布会当成「待盯」，
    # 而现在是晚上八点），只让它从「还没到」里挑最后一句。
    todo = [r for r in f["calendar"] if r["status"] in ("pending", "watch")]
    done = [r for r in f["calendar"] if r["status"] == "done"]
    lines.append("【今天还没到的日程（最后一句只能从这里面挑）】")
    if todo:
        for r in todo:
            lines.append("· %s %s（%s）" % (r["time"], r["event"], r["src"]))
    else:
        lines.append("· 没有了，今天剩下的日程都已经过点")
    if done:
        lines.append("")
        lines.append("【今天已经过点的日程（不要再当成待办写出来）】")
        for r in done:
            lines.append("· %s %s" % (r["time"], r["event"]))

    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "\n".join(lines)},
    ]


# ---------------------------------------------------------------- 存储


def history_key(prefix="tavern:"):
    return prefix + K_AI


def save_entry(entry, rconn=None, prefix="tavern:", replace_date=None):
    import redis
    if rconn is None:
        rconn, prefix = MW._redis()
    key = history_key(prefix)
    if replace_date:
        for raw in rconn.lrange(key, 0, MAX_ENTRIES * 2):
            try:
                if (json.loads(raw) or {}).get("date") == replace_date:
                    rconn.lrem(key, 0, raw)
            except Exception:
                continue
    rconn.lpush(key, json.dumps(entry, ensure_ascii=False))
    rconn.ltrim(key, 0, MAX_ENTRIES - 1)
    return entry


def history(rconn=None, prefix="tavern:", limit=60):
    if rconn is None:
        rconn, prefix = MW._redis()
    out = []
    for raw in rconn.lrange(history_key(prefix), 0, max(0, limit - 1)):
        try:
            out.append(json.loads(raw))
        except Exception:
            continue
    return out


def has_today(rconn=None, prefix="tavern:", day=None):
    day = day or MW.now_cst().strftime("%Y-%m-%d")
    return any((e.get("date") == day) for e in history(rconn, prefix, MAX_ENTRIES))


# ---------------------------------------------------------------- 生成


def generate(cfg=None, rconn=None, prefix="tavern:", force=False, dry=False, now=None):
    """返回 dict：{ok, skipped, reason, entry, messages}。skipped=True 表示没调模型。"""
    now = now or MW.now_cst()
    if rconn is None:
        rconn, prefix = MW._redis()

    f = facts(now=now, rconn=rconn, prefix=prefix)

    # 静默：没有 A 级事件，直接不生成。这就是「默认静默」落地的地方。
    if f["a_count"] == 0:
        return {"ok": True, "skipped": True, "reason": "窗口内没有 A 级事件，不生成",
                "facts": f}

    day = now.strftime("%Y-%m-%d")
    if not force and has_today(rconn, prefix, day):
        return {"ok": True, "skipped": True, "reason": "今天已有一条，跳过（要重写用 --force）",
                "facts": f}

    msgs = build_messages(f)
    if dry:
        return {"ok": True, "skipped": True, "reason": "dry-run：只拼 prompt，不调模型",
                "messages": msgs, "facts": f}

    pv, note = pick_provider(cfg)
    if not pv:
        return {"ok": False, "error": note}

    text, usage, model = _chat(pv, msgs)
    entry = {
        "date": day,
        "at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "since": f["since"],
        "model": model,
        "provider": pv.get("id"),
        "provider_note": note,
        "text": text,
        "a_count": f["a_count"],
        "b_count": f["b_count"],
        "tags": [g["tag"] for g in f["groups"]],
        "usage": usage,
    }
    save_entry(entry, rconn, prefix, replace_date=day if force else None)
    return {"ok": True, "skipped": False, "entry": entry}


# ---------------------------------------------------------------- CLI


def main():
    ap = argparse.ArgumentParser(description="政策事件早读")
    ap.add_argument("--run", action="store_true", help="生成（今天已有则跳过）")
    ap.add_argument("--force", action="store_true", help="今天已有也重写")
    ap.add_argument("--dry", action="store_true", help="只打印 prompt，不调模型")
    ap.add_argument("--facts", action="store_true", help="只看事实表")
    ap.add_argument("--show", nargs="?", const=5, type=int, metavar="N")
    ap.add_argument("--dedupe", action="store_true")
    ap.add_argument("--at", default="",
                    help="按指定时刻回放（补历史用），格式 '2026-11-20 20:00'")
    args = ap.parse_args()

    at = None
    if args.at:
        at = MW._dt(args.at)
        if not at:
            print("--at 格式不对，应为 '2026-11-20 20:00'")
            return 2
        if at > MW.now_cst():
            print("--at 不能是将来时间")
            return 2

    if args.facts:
        print(json.dumps(facts(), ensure_ascii=False, indent=2))
        return 0

    if args.show is not None:
        for e in history(limit=args.show):
            print("== %s  %s  A%d" % (e.get("date"), e.get("at", "")[11:16], e.get("a_count") or 0))
            print(e.get("text", "")[:400])
            print()
        return 0

    if args.dedupe:
        rconn, prefix = MW._redis()
        seen, keep = set(), []
        for raw in rconn.lrange(history_key(prefix), 0, MAX_ENTRIES * 2):
            try:
                e = json.loads(raw)
            except Exception:
                continue
            if e.get("date") in seen:
                continue
            seen.add(e.get("date"))
            keep.append(raw)
        rconn.delete(history_key(prefix))
        for raw in reversed(keep):
            rconn.lpush(history_key(prefix), raw)
        print("去重后 %d 条" % len(keep))
        return 0

    res = generate(force=args.force, dry=args.dry, now=at)
    if not res.get("ok"):
        print("失败：%s" % res.get("error"))
        return 1
    if res.get("skipped"):
        print("跳过：%s" % res.get("reason"))
        if res.get("messages"):
            print("\n--- system ---\n" + res["messages"][0]["content"][:600])
            print("\n--- user ---\n" + res["messages"][1]["content"][:2000])
        return 0
    e = res["entry"]
    print("已生成 %s：%d 字 / A %d 条 / %s" % (
        e["date"], len(e["text"]), e["a_count"], e["model"]))
    print()
    print(e["text"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
