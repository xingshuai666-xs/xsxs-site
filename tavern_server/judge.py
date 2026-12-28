# -*- coding: utf-8 -*-
"""政策事件两级 AI 打分：千问粗筛 → DeepSeek 精筛。

## 为什么不再用关键词当门槛

词表是「三处联动」的：BODY_WORDS（主体）+ ACTION_WORDS（动作）+ TAGS（标签），
双命中才过。加一个主题要同时改三处，漏一处就不生效；而加词必然带进噪声
（11-23 为抓英伟达加了海外词，结果 20 条 A 级里 12 条是黄仁勋花絮）。

2026-11-24 的实证：监管下发两融逆周期调节通知，东财源里 **18 条**相关快讯，
因为标题里没有部委名，**全部被判丢**。这不是加几个词能修的，是「按主体筛」
这个结构本身错了 —— 交易所、中国结算、监管部门的业务规则，级别不高但影响最大。

## 所以改成「规则兜底 + AI 排序」

    规则   只做护栏：官方源 + 硬动作，无条件保底入库（保证不漏）
    AI     只做排序：0~100 分，决定放要闻区还是折叠区

AI 可以「翻案」（救回词表漏掉的），但不能「删掉」规则认定的 A 级 ——
只把它降档。宁可页面多一条折叠的，不可让一条该看的消失。

## 两级模型分工

    粗筛 qwen3.6-35b-a3b   便宜快，先砍掉明显无关：涨跌播报 / 个股公告 / 花絮 / 研报观点
    精筛 deepseek-flash    只复核灰区（GREY_LO ~ GREY_HI），定最终分

    粗筛 >= STRONG  直接用，不再精筛（省一次调用）
    粗筛 <  WEAK    直接丢，不浪费精筛
    其余            进精筛

一天新增 150~300 条，按 20 条一批 = 8~15 次调用，成本在几分钱量级。

## 缓存与降级

Redis HASH `tavern:macro:score`，id → {"score","why","sc","dir"}。同 id 只判一次，
回补反复跑不会重复花钱。

方向 dir 只在 >=DIR_TOP(80) 的要闻上展示，判错的代价比判重要性大 ——
所以口径是「拿不准就给 f（中性）」。存量事件用 `macro_watch.py --dir` 补。

模型不可用（没 key / 超时 / 返回不可解析）→ score_batch 返回 {}，
调用方按「没有 AI」处理，退回纯规则。**任何情况下都不抛异常给 cron。**
"""

import argparse
import json
import os
import re
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

K_SCORE = "macro:score"      # 完整键 = prefix + 这个
BATCH = 20

WEAK = 40                    # 粗筛低于此分：直接丢
STRONG = 85                  # 粗筛高于此分：直接采纳，不再精筛
GREY_LO, GREY_HI = WEAK, STRONG

KEEP = 45                    # 最终分低于此分：不入库
FLOOR = 62                   # 规则护栏保底分

TIER_TOP = 80                # >=80 要闻
TIER_MID = 60                # >=60 值得看，其余折叠

# 方向：只给「要闻」标，60 分的东西不配谈多空。
#   b = 多（利多）  r = 空（利空）  f = 中（中性 / 看不出方向）
DIR_TOP = TIER_TOP
DIR_NAME = {"b": "多", "r": "空", "f": "中"}

COARSE_ID = "siliconflow"
FINE_ID = "deepseek"

# 离线测试必须能关掉，否则每跑一次自测都在打真实上游。
# _local_test.py 启动时设 TAVERN_JUDGE=off，需要测打分的用例自己 monkeypatch score_batch。
OFF = os.environ.get("TAVERN_JUDGE") == "off"

RUBRIC = """打分标准（0-100，衡量「对中国股市/金融市场的实际影响」）：

90-100  改变规则或资金：印发/修订/暂停/废止法规，降准降息，融资保证金比例、
        两融风控、印花税、IPO 节奏调整，重大出口管制，对大型机构的立案
75-89   明确动作 + 有影响面：部委发文与批复，央行公开市场大额操作，
        交易所降费/规则调整，重要经济数据明显偏离预期，重大并购或处罚
60-74   例行但有信息量：月度统计数据，常规例会与发布会，地方性政策，
        行业规划，常规逆回购
40-59   弱相关或观点：券商研报与评级，机构预测，专家解读，例行人事
0-39    无关：涨跌播报（涨超/涨停/异动/资金流向）、个股公告、业绩预告、
        人事礼节（会见/致辞/调研）、花絮八卦（穿着/私生活/社交媒体点赞）、
        体育娱乐社会新闻

三条铁律：

1. **不按机构级别给分**。交易所、中国结算、行业协会发的业务规则，
   和部委文件同档 —— 它们改的是交易规则本身。反过来，高层级的月度数据
   如果月月如此，只有 60 出头。
2. **必须是「动作」，不是「说法」**。「表示/预计/希望/看好」是观点，
   封顶 55；「印发/下发/暂停/下调/立案」才是动作。
3. **巨头不等于重要**。英伟达高管的花边新闻是 0-20，只有它改规则、
   改产能、被管制时才上 75。
4. **外资机构与外国官员对中国以外市场的预测、表态，封顶 58。**
   它们不改我们的规则，也不直接动我们的资金面 —— 「高盛上调韩国 GDP」
   「欧洲央行管委称 2027 年需收紧」这类只值 50 上下，不该占「值得看」的位置。
   但美联储议息、美国出口管制、关税这类**真会传导到 A 股**的，按实际动作给分。"""


# ---------------------------------------------------------------- 模型


def _cfg():
    path = os.environ.get("TAVERN_CONFIG") or os.path.join(BASE_DIR, "config.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _pick(pid, cfg=None):
    """按 id 取 provider；取不到就回落到 pick_provider。"""
    cfg = cfg or _cfg()
    provs = [p for p in (cfg.get("providers") or []) if (p.get("api_key") or "").strip()]
    for p in provs:
        if p.get("id") == pid:
            return p
    return None


def _chat(pv, messages, timeout=60, retries=1):
    """调用上游，返回文本。temperature 压到 0，让同一批输入尽量给同一个分。"""
    from huijin_ai import _chat as _hchat
    pv0 = dict(pv)
    pv0["temperature"] = 0
    pv0.setdefault("max_tokens", 1200)
    text, _usage, _model = _hchat(pv0, messages, timeout=timeout, retries=retries)
    return text


_OBJ = re.compile(r"\{[^{}]*\}")

# 模型可能给字母，也可能直接给中文。统一成 b/r/f，认不出就留空（前端不显示）。
_DIR_ALIAS = {
    "b": "b", "多": "b", "利多": "b", "利好": "b", "偏多": "b", "看多": "b", "bull": "b",
    "r": "r", "空": "r", "利空": "r", "偏空": "r", "看空": "r", "bear": "r",
    "f": "f", "中": "f", "中性": "f", "平": "f", "flat": "f", "neutral": "f",
}


def _dir_of(v):
    return _DIR_ALIAS.get(str(v or "").strip().lower(), "")


def _parse(text):
    """从模型输出里抠出 [(i, s, w, d)]。容忍 ```json 包裹和多余解释。

    d 是方向（b/r/f），模型没给或给了看不懂的就留空 —— 宁可没标，
    也不要猜一个方向出来误导人。
    """
    out = []
    for m in _OBJ.finditer(text or ""):
        try:
            o = json.loads(m.group(0))
        except Exception:
            continue
        if not isinstance(o, dict) or "i" not in o:
            continue
        try:
            s = int(round(float(o.get("s"))))
        except Exception:
            continue
        out.append((int(o["i"]), max(0, min(100, s)),
                    str(o.get("w") or "")[:40], _dir_of(o.get("d"))))
    return out


def _parse_dir(text):
    """方向补判的输出：只有 i 和 d，没有分数。"""
    out = []
    for m in _OBJ.finditer(text or ""):
        try:
            o = json.loads(m.group(0))
        except Exception:
            continue
        if not isinstance(o, dict) or "i" not in o:
            continue
        d = _dir_of(o.get("d"))
        if not d:
            continue
        try:
            out.append((int(o["i"]), d))
        except Exception:
            continue
    return out


def _payload(items, with_coarse=None):
    lines = ["编号|来源|标题"]
    for n, it in enumerate(items, 1):
        t = (it.get("title") or "").replace("\n", " ")[:110]
        extra = ""
        if with_coarse:
            extra = "  <粗筛%d>" % with_coarse.get(it.get("id"), -1)
        lines.append("%d|%s|%s%s" % (n, it.get("src_name") or it.get("src") or "", t, extra))
    return "\n".join(lines)


_DIR_RULE = """
顺带给方向 d（只填一个字母，判断它对中国股市/相关板块是偏多还是偏空）：
b = 多（利多）：放松、支持、补贴、加大投入、放宽准入、降费、扩需求
r = 空（利空）：收紧、处罚、限制、加税、暂停、门槛提高、供给收缩
f = 中（中性）：看不出方向、只影响个别公司、多空互抵、纯表态
拿不准一律 f —— 宁可没标，不要给一个错的方向。
"""

DIR_SYSTEM = "你是 A 股策略编辑。只判断方向，不判断重要性。\n" + _DIR_RULE


def _ask(pv, items, system, with_coarse=None):
    msgs = [
        {"role": "system", "content": system},
        {"role": "user", "content": _payload(items, with_coarse)
         + "\n\n只输出 JSON 数组，不要任何解释："
           '[{"i":1,"s":85,"d":"b","w":"不超过12字的理由"}]'},
    ]
    return _parse(_chat(pv, msgs))


def _ask_dir(pv, items):
    msgs = [
        {"role": "system", "content": DIR_SYSTEM},
        {"role": "user", "content": _payload(items)
         + "\n\n只输出 JSON 数组，不要任何解释：[{\"i\":1,\"d\":\"b\"}]"},
    ]
    return _parse_dir(_chat(pv, msgs))


# ---------------------------------------------------------------- 对外


def score_batch(items, rconn=None, prefix=None, verbose=False):
    """给一批快讯打分。

    items   [{"id","title","src","src_name","summary"}]
    返回    {id: {"score": int, "why": str, "sc": "c"|"f"}}
            sc: c=粗筛定音，f=精筛定音

    模型全挂时返回 {}，调用方按「没有 AI」处理。
    """
    items = [it for it in (items or []) if it.get("id") and it.get("title")]
    if not items:
        return {}
    if OFF:
        return {}

    cfg = _cfg()
    # 两个模型都可以在 config.json 里换：macro_judge_coarse / macro_judge_fine
    coarse_pv = _pick(str(cfg.get("macro_judge_coarse") or COARSE_ID), cfg)
    fine_pv = _pick(str(cfg.get("macro_judge_fine") or FINE_ID), cfg)
    if not coarse_pv and not fine_pv:
        if verbose:
            print("  ! 没有可用 provider（要 id=%s / %s），跳过 AI 打分"
                  % (COARSE_ID, FINE_ID))
        return {}

    # 只有一级可用时，就用它跑全程（不给灰区二次调用）
    if not coarse_pv:
        coarse_pv, fine_pv = fine_pv, None
    if not fine_pv:
        fine_pv = None

    cache = {}
    try:
        if rconn is None:
            import macro_watch as _MW
            rconn, _p = _MW._redis()
            prefix = prefix or _p
        prefix = prefix or "tavern:"
        key = prefix + K_SCORE
        ids = [it["id"] for it in items]
        for i, raw in enumerate(rconn.hmget(key, ids)):
            if not raw:
                continue
            try:
                cache[ids[i]] = json.loads(raw)
            except Exception:
                pass
    except Exception:
        key = None

    todo = [it for it in items if it["id"] not in cache]
    out = dict(cache)

    stage1 = {}
    for i in range(0, len(todo), BATCH):
        chunk = todo[i:i + BATCH]
        try:
            got = _ask(coarse_pv, chunk, "你是财经快讯的初筛编辑。\n\n" + RUBRIC + _DIR_RULE)
        except Exception as exc:                          # noqa: BLE001
            if verbose:
                print("  ! 粗筛失败（%s），本批退回规则" % str(exc)[:80])
            got = []
        for n, s, w, d in got:
            if 1 <= n <= len(chunk):
                stage1[chunk[n - 1]["id"]] = (s, w, d)

    # 灰区进精筛
    grey = [it for it in todo if WEAK <= stage1.get(it["id"], (0, "", ""))[0] < STRONG]
    if verbose:
        print("  粗筛 %d 条：明显无关 %d、直接用 %d、进精筛 %d" % (
            len(todo),
            sum(1 for it in todo if stage1.get(it["id"], (0, "", ""))[0] < WEAK),
            sum(1 for it in todo if stage1.get(it["id"], (0, "", ""))[0] >= STRONG),
            len(grey)))

    stage2 = {}
    if fine_pv:
        for i in range(0, len(grey), BATCH):
            chunk = grey[i:i + BATCH]
            cmap = {it["id"]: stage1[it["id"]][0] for it in chunk}
            try:
                got = _ask(fine_pv, chunk,
                           "你是财经政策编辑，复核初筛分数并定最终分。\n"
                           "分数不要太宽容：60 分以上才是「读者开盘前该知道的事」。\n"
                           "同一批里相对重要度也要拉开，不要一堆 70。\n\n"
                           + RUBRIC + _DIR_RULE,
                           with_coarse=cmap)
            except Exception as exc:                      # noqa: BLE001
                if verbose:
                    print("  ! 精筛失败（%s），灰区沿用粗筛分" % str(exc)[:80])
                got = []
            for n, s, w, d in got:
                if 1 <= n <= len(chunk):
                    stage2[chunk[n - 1]["id"]] = (s, w, d)

    for it in todo:
        eid = it["id"]
        s1, w1, d1 = stage1.get(eid, (None, "", ""))
        if s1 is None:
            continue                                      # 模型没给：交给规则
        if eid in stage2:
            s, w, sc, d = stage2[eid][0], stage2[eid][1] or w1, "f", stage2[eid][2] or d1
        else:
            s, w, sc, d = s1, w1, "c", d1
        out[eid] = {"score": s, "why": w, "sc": sc, "dir": d}

    if key:
        try:
            if out:
                rconn.hset(key, mapping={k: json.dumps(v, ensure_ascii=False)
                                         for k, v in out.items()})
        except Exception:
            pass
    return out


def fill_dir(items, rconn=None, prefix=None, verbose=False):
    """只补方向，不重打分 —— 给「改造前就已入库的 ≥80 分要闻」用。

    读 tavern:macro:score 里已有的 {score,why,sc}，只往里加 dir，不动别的字段。
    返回 {id: "b"|"r"|"f"}。模型不可用返回 {}，调用方保持原样：
    没标就是没标，比标错强。
    """
    items = [it for it in (items or []) if it.get("id") and it.get("title")]
    if not items or OFF:
        return {}

    key = None
    try:
        if rconn is None:
            import macro_watch as _MW
            rconn, prefix = _MW._redis()
        prefix = prefix or "tavern:"
        key = prefix + K_SCORE
    except Exception:
        rconn, key = None, None

    # 判过的直接用：同一批里可能有反复出现的同 id
    out, todo = {}, []
    for it in items:
        try:
            raw = rconn.hget(key, it["id"]) if (rconn and key) else None
            rec = json.loads(raw) if raw else {}
        except Exception:
            rec = {}
        d = _dir_of(rec.get("dir"))
        if d:
            out[it["id"]] = d
        else:
            todo.append(it)

    cfg = _cfg()
    pv = (_pick(str(cfg.get("macro_judge_fine") or FINE_ID), cfg)
          or _pick(str(cfg.get("macro_judge_coarse") or COARSE_ID), cfg))
    if not pv:
        if verbose:
            print("  ! 没有可用 provider，跳过方向判断")
        return out

    for i in range(0, len(todo), BATCH):
        chunk = todo[i:i + BATCH]
        try:
            got = _ask_dir(pv, chunk)
        except Exception as exc:                          # noqa: BLE001
            if verbose:
                print("  ! 方向判断失败（%s）" % str(exc)[:80])
            continue
        for n, d in got:
            if 1 <= n <= len(chunk):
                out[chunk[n - 1]["id"]] = d

    if rconn and key and out:
        try:
            for eid, d in out.items():
                raw = rconn.hget(key, eid)
                try:
                    rec = json.loads(raw) if raw else {}
                except Exception:
                    rec = {}
                rec["dir"] = d
                rconn.hset(key, eid, json.dumps(rec, ensure_ascii=False))
        except Exception:
            pass
    return out


def tier_of(score):
    """分数 → 档位。3=要闻 2=值得看 1=折叠。"""
    try:
        s = int(score or 0)
    except Exception:
        s = 0
    if s >= TIER_TOP:
        return 3
    if s >= TIER_MID:
        return 2
    return 1


def clear_cache(rconn=None, prefix=None):
    import macro_watch as _MW
    if rconn is None:
        rconn, prefix = _MW._redis()
    return rconn.delete((prefix or "tavern:") + K_SCORE)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--text", nargs="*", help="直接给几条标题试打分")
    ap.add_argument("--dir", action="store_true", help="顺带试判方向（多/空/中）")
    ap.add_argument("--clear", action="store_true", help="清空分数缓存")
    args = ap.parse_args()

    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if args.clear:
        print("清掉 %d 条缓存" % clear_cache())
        return
    if not args.text:
        print("用法：judge.py --text \"标题1\" \"标题2\"   /   --clear")
        return
    items = [{"id": "t%d" % i, "title": t, "src": "em", "src_name": "东财"}
             for i, t in enumerate(args.text)]
    got = score_batch(items, verbose=True)
    if args.dir:
        dirs = fill_dir(items, verbose=True)
        for k, v in dirs.items():
            got.setdefault(k, {})["dir"] = v
    for it in items:
        v = got.get(it["id"]) or {}
        print("[%3s][%s][%s] %s\n        %s" % (
            v.get("score", "-"), v.get("sc", "-"),
            DIR_NAME.get(v.get("dir"), "-"), it["title"], v.get("why", "")))


if __name__ == "__main__":
    main()
