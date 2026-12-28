# -*- coding: utf-8 -*-
"""汇金每日 AI 观察 —— 用「复盘口播」的口径，把当天的份额数据讲一遍。

为什么要这个：缺口曲线只有一条线，图上「涨了一点、跌了一点」看不出是谁在动。
外部那些每日复盘视频的做法是——先把某队今天在哪些 ETF 上动了、动了多少倍量点一遍，
最后落到「还在不在场内」。这套讲法读者熟，也确实能把一天的数据读成一句话。
这里就用同一套骨架，但**只讲数据、不预测涨跌**。

三条硬规矩（每一条都为了「不浪费钱、不出错数」）：

1. **每天只生成一条，数据日相同的重复调用直接跳过**（幂等）。cron 每天跑一次，
   周末、假日、上游没更新时都不会白花 token。
2. **页面不提供手动生成入口**。生成只有一条路径：`huijin_ai.py --run`（cron 调）。
   页面只读 Redis 里已有的条目，连 POST 接口都没有。
3. **模型只能用我们给的数字**。facts 在本地算好、格式化成文本喂进去，
   不让模型自己算百分比 —— 它算错的概率远高于它讲错的概率。

存储：Redis LIST `tavern:huijin:ai`，最新在头部，最多留 MAX_ENTRIES 条。
每条 = {date, at, model, provider, text, gap, gap_prev, broken, net, usage}。

用法：
    ./venv/bin/python huijin_ai.py --run        # 生成（已有当天条目则跳过）
    ./venv/bin/python huijin_ai.py --run --force
    ./venv/bin/python huijin_ai.py --dry        # 只打印 prompt，不调模型（不花钱）
    ./venv/bin/python huijin_ai.py --facts
    ./venv/bin/python huijin_ai.py --show 5
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

import huijin_data as HJ

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CST = timezone(timedelta(hours=8))

K_HISTORY = "huijin:ai"
MAX_ENTRIES = 120               # 一天一条，120 条 ≈ 半年
DEFAULT_MAX_TOKENS = 900
DEFAULT_TIMEOUT = 90

# 一次能给模型的上下文：最近 5 个交易日的缺口与净变化，用来讲「第几天没动」
RECENT_DAYS = 5

# 当日申购排行的条数，以及「信号扎实」要求的同向只数
RANK_TOP = 5
SOLID_MIN = 3                   # 2 只同向可能只是巧合，3 只才像一体行动

SYSTEM_PROMPT = """你是「汇金 ETF 份额」板块的每日复盘作者。读者是每天来扫一眼「汇金今天动了没」的普通人。

写法沿用一个固定的骨架（是口播稿，不是研报）：

1. 第一段一句话给结论：今天以申购为主还是赎回为主，全部标的合计净变化多少亿份。
2. 然后**一个板块一段**，顺序固定：创业板 → 上证50 → 沪深300 → 中证500 → 中证1000 → 科创50 → 金融。
   每段 1~3 句：点名板块里动作最大的那只（多少亿份、几倍量），再用一句说其余几只同不同向、大不大。
   同一板块几只方向一致，就说明方向可信（这就是交叉验证）；不一致就直说不一致。
   剩下的小板块（中证800、深证100、MSCI中国A50、上证180）合并成一段「剩下的几只」，最多两句。
3. 最后一段落到缺口：合计缺口多少亿份、比上一交易日是扩大还是收窄、最近几天整体是连续收窄还是掉头，
   确定卖过几只。「缺口扩大 = 至少又卖出了这么多份」是纯数学结论，可以直说。

硬性要求：

- 只能使用我给你的数字。不许编造任何数字，也不许自己做新的百分比换算。
- 不预测涨跌、不给买卖建议、不评价「该不该买」、不说「反弹一定会有」这类话。
- 只点名动作明显的（|倍量| ≥ 3，或板块内动作最大的那只）；其余一句「都在 1 倍量以内」带过，
  不要逐只念一遍。
- 页面在正文上方已经单独列了「当日申购 TOP5」和板块印证结论，所以正文里不要再逐条
  念名次和数字，最多在结论里点一句「第一名是某只、同板块是否印证」，剩下的篇幅留给板块与缺口。
- 每个板块 1~3 句，全文 650~900 字（9~10 段每段都得点名数字，写不到 500 字以内）。口语、短句。
- 不用小标题、不用列表、不用 markdown 符号；段落之间空一行（一共 9~10 段）。
- 不要写「作为 AI」「根据数据来看」这类开场白，直接从结论说起。
- 不知道是谁在动就写「份额」，不要猜具体机构。"""


# ---------------------------------------------------------------- 配置 / 模型

def _cfg():
    """独立运行时自己读 config.json（跟 app.py 同一份，不重复维护）。"""
    path = os.environ.get("TAVERN_CONFIG") or os.path.join(BASE_DIR, "config.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def pick_provider(cfg=None):
    """用哪个模型：config 的 huijin_ai_provider > deepseek > siliconflow > 第一个有 key 的。

    不用学馆那个 deepseek-v4-pro：日报是短文本整理，flash 就够，便宜且快。
    """
    cfg = cfg or _cfg()
    provs = [p for p in (cfg.get("providers") or []) if (p.get("api_key") or "").strip()]
    want = str(cfg.get("huijin_ai_provider") or "").strip()
    if want:
        for p in provs:
            if p.get("id") == want:
                return p, ""
    for pid in ("deepseek", "siliconflow"):
        for p in provs:
            if p.get("id") == pid:
                return p, "huijin_ai_provider 未配，回落到 %s" % pid
    if provs:
        return provs[0], "回落到 providers[0]"
    return None, "config.json 里没有带 api_key 的 provider"


def _chat(pv, messages, timeout=DEFAULT_TIMEOUT, retries=2):
    """最小可用的 OpenAI 兼容调用（带重试），返回 (文本, usage, 实际 model)。"""
    url = (pv.get("base_url") or "").rstrip("/") + "/chat/completions"
    payload = {
        "model": pv.get("model"),
        "messages": messages,
        "max_tokens": int(pv.get("max_tokens") or DEFAULT_MAX_TOKENS),
        "temperature": float(pv.get("temperature") or 0.4),
        "top_p": float(pv.get("top_p") or 0.9),
        "stream": False,
    }
    payload.update(pv.get("extra_body") or {})       # 关思考链之类，厂商私有参数最后覆盖

    last = ""
    for attempt in range(retries + 1):
        if attempt:
            time.sleep(1.5 * attempt)
        try:
            r = requests.post(url, json=payload, timeout=timeout, headers={
                "Authorization": "Bearer %s" % pv.get("api_key", ""),
                "Content-Type": "application/json",
            })
        except Exception as exc:                      # noqa: BLE001
            last = "请求失败：%s" % str(exc)[:160]
            continue
        if r.status_code != 200:
            last = "返回 %s：%s" % (r.status_code, (r.text or "")[:200])
            continue
        data = r.json() or {}
        choices = data.get("choices") or []
        if not choices:
            last = "没有 choices：%s" % json.dumps(data, ensure_ascii=False)[:200]
            continue
        msg = choices[0].get("message") or {}
        text = (msg.get("content") or "").strip()
        if not text:
            last = "返回了空内容（思考链可能吃满了 token）"
            continue
        return text, (data.get("usage") or {}), (data.get("model") or pv.get("model"))
    raise RuntimeError("模型调用失败：%s" % last)


# ---------------------------------------------------------------- 算事实

def _gap_sum(idx, shares, day):
    """某天的合计缺口（Σ max(0, H−S)）、确定卖过的只数、当天有几只有数据。"""
    total, broken, covered = 0.0, 0, 0
    for code, m in idx.items():
        S = (shares.get(code) or {}).get(day)
        if S is None:
            continue
        covered += 1
        one = HJ.gap_of(m.get("H"), S)
        if one is not None and one > 0:
            total += one
            broken += 1
    return round(total, 2), broken, covered


def _short_group(name):
    """「金融（上证180金融）」这类长名只留前面一半，排行卡片放不下。"""
    return str(name or "").split("（")[0].split("(")[0].strip() or "其他"


def _board_verdict(others):
    """同板块其他成员的方向 —— 决定这一只的信号能不能单独采信。

    一只大额申购，如果同板块别的都在赎回，那很可能是套利、换购或者外部资金，
    不能算成「汇金往这个方向加仓」；反过来全板块同向，才是有说服力的。
    """
    pos = [m for m in others if (m["delta"] or 0) > 0]
    neg = [m for m in others if (m["delta"] or 0) < 0]
    flat = [m for m in others if not (m["delta"] or 0)]

    if not others:
        return "solo", "单只", "板块里只有这一只，没有别的标的可以对照"
    if neg and pos:
        return ("mixed", "有进有出",
                "同板块 %d 只申购、%d 只赎回，方向不一致" % (len(pos), len(neg)))
    if neg:
        txt = "、".join("%s %s 亿份" % (m["name"], _fmt_signed(m["delta"])) for m in neg)
        who = "另一只" if len(neg) == 1 else "其余 %d 只全部" % len(neg)
        return ("reverse", "板块反向",
                "同板块%s反向赎回（%s），方向相反，不互证" % (who, txt))
    if flat and pos:
        return ("mostly", "无反向",
                "同板块其余 %d 只里 %d 只同向申购、%d 只未动，没有一只赎回"
                % (len(others), len(pos), len(flat)))
    if flat:
        return ("mostly", "无反向",
                "同板块其余 %d 只全部未动，没有反向，但也没有别的印证" % len(others))
    return ("all_same", "全板块同向",
            "同板块其余 %d 只全部同向申购，互相印证" % len(others))


def _ranked(items, top=RANK_TOP):
    """当日净申购份额最大的前几只，附每一只的同板块印证结论。

    为什么在本地算：名次、倍量、板块方向都是确定的数字，交给模型排它会把
    22.08 排到 22.83 前面，也会把「反向」写成「同向」——这种错只要出一次，
    整条日报的可信度就没了。这里算死，模型只负责接着往下讲。
    """
    by_group = {}
    for it in items:
        by_group.setdefault(it["group"], []).append(it)

    subs = [it for it in items if (it["delta"] or 0) > 0]
    subs.sort(key=lambda x: (-x["delta"], x["code"]))

    out = []
    seen = set()
    for n, it in enumerate(subs[:top], 1):
        others = [m for m in (by_group.get(it["group"]) or []) if m["code"] != it["code"]]
        verdict, flag, note = _board_verdict(others)
        repeat = it["group"] in seen          # 同一板块第二次出现，说明只展开第一次
        seen.add(it["group"])
        out.append({
            "pos": n,
            "code": it["code"],
            "name": it["name"],
            "group": _short_group(it["group"]),
            "delta": it["delta"],
            "mult": it["mult"],
            "verdict": verdict,
            "flag": flag,
            "note": note,
            "repeat": repeat,
            "others": [{"name": m["name"], "delta": m["delta"], "mult": m["mult"]}
                       for m in others],
        })
    return out


def _solid_group(items, min_members=SOLID_MIN):
    """全组没有一只赎回、同向至少 min_members 只，取合计申购最大的一组。

    这一组是当天方向最可信的板块：单只大额可能掺了外部资金，一个板块几只
    同时大额申购，才更像是一体的动作。
    """
    by_group = {}
    for it in items:
        if it["delta"] is None:
            continue
        by_group.setdefault(it["group"], []).append(it)

    best = None
    for name, members in by_group.items():
        pos = [m for m in members if m["delta"] > 0]
        neg = [m for m in members if m["delta"] < 0]
        if neg or len(pos) < min_members:
            continue
        total = HJ._r2(sum(m["delta"] for m in pos))
        if best is None or total > best["sum"]:
            best = {
                "group": _short_group(name),
                "member_n": len(members),
                "pos_n": len(pos),
                "flat_n": len(members) - len(pos),
                "sum": total,
                "members": [{"name": m["name"], "delta": m["delta"]} for m in pos],
            }
    return best


def facts(data, day=None):
    """把一天的数据整理成「给模型看的事实」。所有数字都在这里算完，模型只负责讲。"""
    idx = HJ.etf_index(data)
    shares = data.get("shares") or {}
    dates = HJ.all_dates(data)
    if not dates:
        raise RuntimeError("没有份额数据")

    day = day or dates[-1]
    if day not in dates:
        raise RuntimeError("%s 不是有数据的交易日" % day)
    prev = HJ._prev_date(dates, day)

    items = []
    for code, m in idx.items():
        book = shares.get(code) or {}
        S = book.get(day)
        P = book.get(prev) if prev else None
        if S is None:
            continue
        raw = (S - P) if P is not None else None
        mult = (round(raw / (m["S0"] * 0.001), 1)
                if (raw is not None and m.get("S0")) else None)
        gap = HJ.gap_of(m.get("H"), S)
        items.append({
            "code": code,
            "name": m["name"],
            "group": (str(m.get("index_type") or "").split("·")[-1] or "其他").strip(),
            "S": S,
            "delta": HJ._r2(raw) if raw is not None else None,
            "mult": mult,
            "vs_base": (round(S / m["S0"] * 100, 2) if m.get("S0") else None),
            "gap": gap,
            "broken": bool(gap is not None and gap > 0),
        })
    items.sort(key=lambda x: -abs(x["delta"] if x["delta"] is not None else 0))

    gap_now, broken_now, covered = _gap_sum(idx, shares, day)
    gap_prev, broken_prev, _ = _gap_sum(idx, shares, prev) if prev else (None, None, 0)

    # 分组：按组内动作总幅度排（谁动得多谁先说），顺序不写死
    groups = {}
    for it in items:
        groups.setdefault(it["group"], []).append(it)
    ordered = sorted(groups.items(),
                     key=lambda kv: -sum(abs(x["delta"] or 0) for x in kv[1]))

    net = HJ._r2(sum((it["delta"] or 0) for it in items)) if items else 0.0

    # 最近几个交易日的缺口与净变化 —— 让模型能说「连续第几天没动」，同时不许它瞎编
    recent = []
    for d in dates[-RECENT_DAYS:]:
        g, b, _c = _gap_sum(idx, shares, d)
        p = HJ._prev_date(dates, d)
        n = 0.0
        for code in idx:
            book = shares.get(code) or {}
            if book.get(d) is not None and p and book.get(p) is not None:
                n += book[d] - book[p]
        recent.append({"date": d, "gap": g, "broken": b, "net": HJ._r2(n)})

    st = HJ.summary(data, HJ.DAYS_MAX)
    cards = st.get("cards") or {}

    return {
        "day": day,
        "prev": prev,
        "etf_total": len(idx),
        "covered": covered,
        "gap": gap_now,
        "gap_prev": gap_prev,
        "gap_chg": (HJ._r2(gap_now - gap_prev) if gap_prev is not None else None),
        "broken": broken_now,
        "broken_prev": broken_prev,
        "net": net,
        "peak": {"gap": cards.get("gap_peak"), "date": cards.get("gap_peak_date")},
        "items": items,
        "groups": [{"name": k, "items": v} for k, v in ordered],
        "recent": recent,
        "rank": _ranked(items),
        "solid": _solid_group(items),
        "anchor": HJ.ANCHOR_PERIOD,
    }


def _fmt_signed(v, digits=2):
    if v is None:
        return "—"
    return ("%+." + str(digits) + "f") % v


def _fmt_num(v, digits=2):
    if v is None:
        return "—"
    return ("%." + str(digits) + "f") % v


def build_messages(f):
    """事实 → 给模型的 messages。数字全部现成，模型只负责组织语言。"""
    lines = [
        "数据日：%s（上一交易日 %s）" % (f["day"], f["prev"] or "—"),
        "标的：%d 只汇金系 ETF，当天 %d 只有数据" % (f["etf_total"], f["covered"]),
        "",
        "合计缺口：%s 亿份（上一交易日 %s，变化 %s）"
        % (_fmt_num(f["gap"]), _fmt_num(f["gap_prev"]), _fmt_signed(f["gap_chg"])),
        "确定卖过：%d/%d 只（上一交易日 %s）"
        % (f["broken"], f["etf_total"],
           ("%d" % f["broken_prev"]) if f["broken_prev"] is not None else "—"),
        "全部 %d 只合计份额当天净变化：%s 亿份（正数=净申购）"
        % (f["etf_total"], _fmt_signed(f["net"])),
        "全区间缺口峰值：%s 亿份（%s）"
        % (_fmt_num(f["peak"]["gap"]), f["peak"]["date"] or "—"),
        "",
        "最近 %d 个交易日的缺口 / 净变化：" % len(f["recent"]),
    ]
    for r in f["recent"]:
        lines.append("  %s  缺口 %s  净变化 %s  确定卖过 %d 只"
                     % (r["date"], ("%.2f" % r["gap"]), _fmt_signed(r["net"]), r["broken"]))

    lines += ["", "按板块（组内按动作幅度从大到小；倍量＝日变化÷(2025-12-31总份额×0.1%)）："]
    for g in f["groups"]:
        lines.append("【%s】" % g["name"])
        for it in g["items"]:
            if it["delta"] is None:
                lines.append("  %s %s：当日无前一日对比数据" % (it["code"], it["name"]))
                continue
            gap_txt = ("缺口 %.2f" % it["gap"]) if it["broken"] else "无缺口"
            lines.append(
                "  %s %s：%s 亿份，%s 倍量，占2025年末基准 %s%%，%s"
                % (it["code"], it["name"], _fmt_signed(it["delta"]),
                   _fmt_signed(it["mult"], 1) if it["mult"] is not None else "—",
                   ("%.2f" % it["vs_base"]) if it["vs_base"] is not None else "—",
                   gap_txt))

    lines += [
        "",
        "请按你的骨架写今天这一条。记住：只用上面的数字，不预测涨跌，不给买卖建议。",
    ]
    return [{"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "\n".join(lines)}]


# ---------------------------------------------------------------- 存取

def _redis():
    return HJ._redis()               # (client, prefix)，跟 huijin_data 共用一份配置


def history_key(prefix="tavern:"):
    return prefix + K_HISTORY


def save_entry(entry, rconn=None, prefix="tavern:", replace_date=None):
    """存一条。replace_date 给了就先删掉同一天的旧条目 —— 否则 --force 重写会
    在同一天堆出两三条，页面上的日期下拉就出现重复项。"""
    r = rconn if rconn is not None else _redis()[0]
    key = history_key(prefix)

    if replace_date:
        keep = [x for x in history(rconn=r, prefix=prefix, limit=MAX_ENTRIES)
                if x.get("date") != replace_date]
        r.delete(key)
        for item in reversed(keep):          # 从旧到新 lpush，头部仍是最新
            r.lpush(key, json.dumps(item, ensure_ascii=False))

    r.lpush(key, json.dumps(entry, ensure_ascii=False))
    r.ltrim(key, 0, MAX_ENTRIES - 1)
    return entry


def history(rconn=None, prefix="tavern:", limit=60):
    r = rconn if rconn is not None else _redis()[0]
    out = []
    for raw in r.lrange(history_key(prefix), 0, max(0, limit - 1)):
        try:
            out.append(json.loads(raw))
        except ValueError:
            continue
    return out


def latest(rconn=None, prefix="tavern:"):
    items = history(rconn=rconn, prefix=prefix, limit=1)
    return items[0] if items else None


# ---------------------------------------------------------------- 生成

def generate(data=None, cfg=None, rconn=None, prefix="tavern:", force=False, dry=False):
    """生成一条今日观察。数据日已有条目就跳过（幂等，不白花 token）。

    返回 {"skipped": bool, "entry": ..., "reason": ..., "messages": ...}
    """
    cfg = cfg or _cfg()
    if data is None:
        data = HJ.load(rconn=rconn, prefix=prefix)
    if not data:
        raise RuntimeError("没有汇金数据（Redis 空、seed 也没灌）")

    f = facts(data)
    messages = build_messages(f)

    if dry:
        return {"skipped": True, "reason": "dry-run：只拼了 prompt，没调模型",
                "messages": messages, "facts": f}

    prev_entry = latest(rconn=rconn, prefix=prefix)
    if prev_entry and prev_entry.get("date") == f["day"] and not force:
        return {"skipped": True, "entry": prev_entry,
                "reason": "数据日 %s 已经有一条意见了，跳过（不重复花钱）" % f["day"]}

    pv, note = pick_provider(cfg)
    if not pv:
        raise RuntimeError(note)

    text, usage, model = _chat(pv, messages)
    entry = {
        "date": f["day"],
        "at": datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S"),
        "model": model,
        "provider": pv.get("id"),
        "text": text,
        "gap": f["gap"],
        "gap_prev": f["gap_prev"],
        "broken": f["broken"],
        "net": f["net"],
        "rank": f.get("rank") or [],
        "solid": f.get("solid"),
        "usage": usage,
    }
    save_entry(entry, rconn=rconn, prefix=prefix, replace_date=f["day"])
    return {"skipped": False, "entry": entry, "provider_note": note}


# ---------------------------------------------------------------- CLI

def main():
    ap = argparse.ArgumentParser(description="汇金每日 AI 观察")
    ap.add_argument("--run", action="store_true", help="生成今天这一条（幂等）")
    ap.add_argument("--force", action="store_true", help="数据日已有条目也重写")
    ap.add_argument("--dry", action="store_true", help="只打印 prompt，不调模型")
    ap.add_argument("--facts", action="store_true", help="打印事实表")
    ap.add_argument("--dedupe", action="store_true", help="按数据日去重，只留最新一条")
    ap.add_argument("--show", nargs="?", const=5, type=int, metavar="N", help="看最近 N 条")
    args = ap.parse_args()

    if args.dedupe:
        r, pfx = _redis()
        items = history(rconn=r, prefix=pfx, limit=MAX_ENTRIES)
        seen, keep = set(), []
        for it in items:                       # 列表本来就是新的在前
            d = it.get("date")
            if d in seen:
                continue
            seen.add(d)
            keep.append(it)
        key = history_key(pfx)
        r.delete(key)
        for it in reversed(keep):
            r.lpush(key, json.dumps(it, ensure_ascii=False))
        print("[huijin-ai] 去重：%d 条 -> %d 条" % (len(items), len(keep)))
        return 0

    if args.show is not None:
        items = history(limit=args.show)
        if not items:
            print("还没有任何 AI 观察")
            return 0
        for e in items:
            print("=" * 70)
            print("%s · 数据日 %s · %s · %s" % (
                e.get("at"), e.get("date"), e.get("provider"), e.get("model")))
            print(e.get("text"))
        return 0

    if args.facts:
        d = HJ.load() or {}
        if not d:
            print("Redis 空", file=sys.stderr)
            return 1
        f = facts(d)
        print(json.dumps({k: v for k, v in f.items() if k != "groups"},
                         ensure_ascii=False, indent=1)[:4000])
        for g in f["groups"]:
            print("【%s】%s" % (g["name"], ", ".join(
                "%s %s(%s倍)" % (i["code"], _fmt_signed(i["delta"]), i["mult"])
                for i in g["items"])))
        return 0

    if args.dry:
        res = generate(dry=True)
        for m in res["messages"]:
            print("---- %s ----" % m["role"])
            print(m["content"])
        return 0

    if not args.run:
        ap.print_help()
        return 0

    t0 = time.time()
    try:
        res = generate(force=args.force)
    except Exception as exc:                         # noqa: BLE001
        print("[huijin-ai] 生成失败：%s" % exc, file=sys.stderr)
        return 2
    if res.get("skipped"):
        print("[huijin-ai] 跳过：%s" % res.get("reason"))
        return 0
    e = res["entry"]
    u = e.get("usage") or {}
    print("[huijin-ai] 已生成 %s（%s / %s，%.1fs，tokens %s+%s）%s"
          % (e["date"], e["provider"], e["model"], time.time() - t0,
             u.get("prompt_tokens", "?"), u.get("completion_tokens", "?"),
             ("；" + res["provider_note"]) if res.get("provider_note") else ""))
    print(e["text"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
