# -*- coding: utf-8 -*-
"""股东增持 / 减持数据（东方财富 datacenter）—— 抓取、规整、落缓存。

数据源是东方财富「高管持股变动」页背后的那个接口（reportName=RPT_SHARE_HOLDER_INCREASE），
公开可访问，不需要 cookie。一次请求 pageSize=500 就能把最近一个月的增持或减持全拿回来。

每天早八点由 cron 调一次：

    0 8 * * *  cd /opt/tavern_linux && ./venv/bin/python stock_holder.py --update

也可以手动：

    python stock_holder.py --update        # 抓最近 30 天，写进 Redis
    python stock_holder.py --stats         # 只看缓存里现在有什么
    python stock_holder.py --print         # 抓完直接打到屏幕上，不写缓存

为什么落 Redis 而不是每次请求现抓：这个站点是 gunicorn 多进程，每个访客现抓上游
一是慢（3~6 秒），二是容易被对方限流。缓存一天一份，页面读缓存是毫秒级。
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CST = timezone(timedelta(hours=8))          # 公告日按北京时间算，服务器在境外也一样

API = "https://datacenter-web.eastmoney.com/api/data/v1/get"
REPORT = "RPT_SHARE_HOLDER_INCREASE"
REFERER = "https://data.eastmoney.com/executive/gdzjc-jzc.html"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

PAGE_SIZE = 500
MAX_PAGES = 12            # 兜底：30 天单方向撑死 2 页，再多就是上游返回异常了
DAYS_DEFAULT = 30
CACHE_TTL_SECONDS = 0     # 缓存本身不过期，靠 updated_at 判断新旧

K_CACHE = "stock:holder"  # 完整前缀在 app 侧拼接（tavern: + 这个）


# ---------------------------------------------------------------- 抓取

def _session():
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "Referer": REFERER,
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    return s


def _num(value):
    """东财这个接口的数字字段时有时无（null / '' / 字符串数字都见过）。"""
    if value is None or value == "":
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f


def _day(value):
    """'2026-10-30 00:00:00' -> '2026-10-30'"""
    text = str(value or "").strip()
    return text[:10] if len(text) >= 10 else ""


def fetch(direction, since):
    """拉某个方向（增持/减持）自 since 起的全部记录，返回原始 dict 列表。"""
    sess = _session()
    # 东财的 filter 语法：多个条件是相邻括号相乘，字符串用双引号，日期用单引号
    flt = '(DIRECTION="%s")(NOTICE_DATE>=\'%s\')' % (direction, since)
    rows = []
    for page in range(1, MAX_PAGES + 1):
        params = {
            "sortColumns": "NOTICE_DATE,SECURITY_CODE,EITIME",
            "sortTypes": "-1,-1,-1",
            "pageSize": PAGE_SIZE,
            "pageNumber": page,
            "reportName": REPORT,
            "columns": "ALL",
            "source": "WEB",
            "client": "WEB",
            "filter": flt,
        }
        last_err = None
        for attempt in range(3):
            try:
                resp = sess.get(API, params=params, timeout=25)
                resp.raise_for_status()
                body = resp.json()
                break
            except Exception as exc:
                last_err = exc
                time.sleep(1.2 * (attempt + 1))
        else:
            raise RuntimeError("拉取%s数据失败（第 %d 页）：%s" % (direction, page, last_err))

        result = body.get("result") or {}
        chunk = result.get("data") or []
        if not chunk:
            break
        rows.extend(chunk)
        pages = int(result.get("pages") or 0)
        if page >= pages:
            break
    return rows


def _clean(raw):
    """把上游那一大坨字段压成页面真正要用的十来个。"""
    direction = str(raw.get("DIRECTION") or "").strip()
    # 成交均价：大宗交易、协议转让常常不给均价，退到公告日收盘价估一个，
    # 并记下来源 —— 页面上估算的要加「约」，不能拿估算值冒充成交价。
    price = _num(raw.get("TRADE_AVERAGE_PRICE"))
    price_src = "trade"
    if price is None:
        price = _num(raw.get("REAL_PRICE"))
    if price is None:
        price = _num(raw.get("CLOSE_PRICE"))
        price_src = "close" if price is not None else ""
    if price is None:
        price_src = ""
    shares = _num(raw.get("CHANGE_NUM"))          # 万股
    if shares is not None:
        shares = abs(shares)                       # 减持上游给的是正数，符号靠 DIRECTION 表达
    amount = None
    if shares is not None and price is not None:
        amount = round(shares * price, 1)          # 万股 × 元 = 万元

    return {
        "date": _day(raw.get("NOTICE_DATE")),
        "code": str(raw.get("SECURITY_CODE") or "").strip(),
        "name": str(raw.get("SECURITY_NAME_ABBR") or "").strip(),
        "direction": direction,
        "holder": str(raw.get("HOLDER_NAME") or "").strip(),
        "shares": shares,                          # 变动股数（万股）
        "free_ratio": _num(raw.get("CHANGE_FREE_RATIO")),   # 占流通股比（%）
        "hold_ratio": _num(raw.get("HOLD_RATIO")),          # 变动后持股比例（%）
        "price": price,                            # 成交均价（元）
        "price_src": price_src,                    # trade=成交均价 / close=收盘价估算
        "amount": amount,                          # 估算金额（万元）
        "trade_date": _day(raw.get("TRADE_DATE")),
        "start_date": _day(raw.get("START_DATE")),
        "end_date": _day(raw.get("END_DATE")),
        "market": str(raw.get("MARKET") or "").strip(),
        "eitime": str(raw.get("EITIME") or "").strip(),
    }


def _dedup(rows):
    """同一条公告上游偶尔重复吐（分页边界），按「代码+股东+方向+公告日+交易日+股数」去重。

    注意不能只看公告日和股数：同一天同一个股东可以有好几笔不同交易日的变动，
    那些是真实记录（比如某股东连续几天各减一笔，隔几天才一起公告），得留着。
    """
    seen = set()
    out = []
    for r in rows:
        key = (r["code"], r["holder"], r["direction"], r["date"],
               r["trade_date"], r["start_date"], r["shares"])
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def collect(days=DAYS_DEFAULT, today=None):
    """抓最近 days 天（含今天）的增持 + 减持，返回 (rows, meta)。"""
    now = today or datetime.now(CST)
    since = (now.date() - timedelta(days=days - 1)).isoformat()
    rows = []
    counts = {}
    for direction in ("增持", "减持"):
        raw = fetch(direction, since)
        cleaned = [_clean(r) for r in raw]
        cleaned = [r for r in cleaned if r["code"] and r["date"] and r["date"] >= since]
        counts[direction] = len(cleaned)
        rows.extend(cleaned)

    rows = _dedup(rows)
    # 公告日倒序；同一天里按上游入库时间倒序，新的在上
    rows.sort(key=lambda r: (r["date"], r["eitime"]), reverse=True)
    meta = {
        "updated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "since": since,
        "days": days,
        "count": len(rows),
        "raw_counts": counts,
    }
    return rows, meta


# ---------------------------------------------------------------- 汇总

def _bucket(rows):
    b = {"count": 0, "shares": 0.0, "amount": 0.0, "missing_amount": 0}
    for r in rows:
        b["count"] += 1
        b["shares"] += r["shares"] or 0
        if r["amount"] is None:
            b["missing_amount"] += 1
        else:
            b["amount"] += r["amount"]
    return {
        "count": b["count"],
        "shares": round(b["shares"], 2),
        "amount": round(b["amount"], 1),
        "missing_amount": b["missing_amount"],
    }


def _peak_day(day_list, side, by_amount):
    """挑出最忙的那一天。side = "inc" / "dec"。

    **按公司数排，不按笔数**：一家公司一天挂好几笔增持（分批买入）是常事，
    按笔数排就被它一家刷榜了，看不出「这天有多少家公司动了手」。
    day_list 是日期倒序的，所以「同分不替换」＝同分取更近的一天。
    """
    comp_key, count_key, amount_key = side + "_companies", side + "_count", side + "_amount"
    best = None
    best_score = None
    for d in day_list:
        if by_amount:
            score = (d[amount_key] or 0.0, d[comp_key])
        else:
            score = (d[comp_key], d[amount_key] or 0.0)
        if not score[0] and not score[1]:
            continue                     # 这天这一类一笔都没有，不参选
        if best_score is None or score > best_score:
            best, best_score = d, score
    if best is None:                     # 整段时间里一笔都没有（比如刚抓完还没公告）
        return None
    return {
        "date": best["date"],
        "companies": best[comp_key],
        "count": best[count_key],
        "amount": best[amount_key],
    }


def summarize(rows):
    """整份数据 + 按公告日分组的汇总，页面顶部的数字卡和日期分组都吃这个。"""
    inc = [r for r in rows if r["direction"] == "增持"]
    dec = [r for r in rows if r["direction"] == "减持"]
    days = {}
    for r in rows:
        d = days.setdefault(r["date"], {"date": r["date"], "增持": [], "减持": []})
        d.setdefault(r["direction"], []).append(r)
    day_list = []
    for d in sorted(days, reverse=True):
        inc_list = days[d].get("增持") or []
        dec_list = days[d].get("减持") or []
        day_list.append({
            "date": d,
            "inc_count": len(inc_list),
            "dec_count": len(dec_list),
            "inc_amount": round(sum(x["amount"] or 0 for x in inc_list), 1),
            "dec_amount": round(sum(x["amount"] or 0 for x in dec_list), 1),
            "inc_companies": len({x["code"] for x in inc_list}),
            "dec_companies": len({x["code"] for x in dec_list}),
        })
    total_inc = _bucket(inc)
    total_dec = _bucket(dec)
    return {
        "total": {
            "count": len(rows),
            "增持": total_inc,
            "减持": total_dec,
            "net_amount": round(total_inc["amount"] - total_dec["amount"], 1),
            "companies": len({r["code"] for r in rows}),
        },
        # 页面顶部四张卡：增持/减持，各按「公司数」和「金额」挑一个最忙的日子
        "peak": {
            "inc_companies": _peak_day(day_list, "inc", False),
            "inc_amount": _peak_day(day_list, "inc", True),
            "dec_companies": _peak_day(day_list, "dec", False),
            "dec_amount": _peak_day(day_list, "dec", True),
        },
        "days": day_list,
    }


# ---------------------------------------------------------------- 缓存

def _redis():
    """独立运行时自己读 config.json（跟 app.py 同一份），避免两处配置漂移。"""
    import redis
    path = os.environ.get("TAVERN_CONFIG") or os.path.join(BASE_DIR, "config.json")
    url = "redis://127.0.0.1:6379/0"
    prefix = "tavern:"
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                cfg = json.load(f)
            url = cfg.get("redis_url") or url
            prefix = cfg.get("key_prefix") or prefix
        except Exception as exc:
            print("[stock] 读配置失败 %s: %s（用默认 Redis）" % (path, exc), file=sys.stderr)
    return redis.Redis.from_url(url, decode_responses=True), prefix


def cache_key(prefix="tavern:"):
    return prefix + K_CACHE


def save(rows, meta, rconn=None, prefix="tavern:"):
    r = rconn if rconn is not None else _redis()[0]
    payload = {"meta": meta, "rows": rows, "stat": summarize(rows)}
    r.set(cache_key(prefix), json.dumps(payload, ensure_ascii=False))
    return payload


def load(rconn=None, prefix="tavern:"):
    """读缓存。没数据返回 None。"""
    r = rconn if rconn is not None else _redis()[0]
    raw = r.get(cache_key(prefix))
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def age_hours(payload):
    """缓存是几小时前更新的（读不出来就当作很旧）。"""
    try:
        ts = datetime.strptime(payload["meta"]["updated_at"], "%Y-%m-%d %H:%M:%S")
    except Exception:
        return 1e9
    return (datetime.now(CST).replace(tzinfo=None) - ts).total_seconds() / 3600.0


def refresh(days=DAYS_DEFAULT, rconn=None, prefix="tavern:"):
    rows, meta = collect(days=days)
    payload = save(rows, meta, rconn=rconn, prefix=prefix)
    return payload


# ---------------------------------------------------------------- CLI

def main():
    ap = argparse.ArgumentParser(description="股东增持/减持数据抓取")
    ap.add_argument("--update", action="store_true", help="抓取并写入 Redis 缓存")
    ap.add_argument("--print", dest="dump", action="store_true", help="抓取并打印，不写缓存")
    ap.add_argument("--stats", action="store_true", help="查看缓存现状")
    ap.add_argument("--days", type=int, default=DAYS_DEFAULT, help="回溯天数（默认 30）")
    args = ap.parse_args()

    if args.stats:
        data = load()
        if not data:
            print("缓存为空")
            return 1
        meta = data["meta"]
        print("更新于 %s（%.1f 小时前）· 覆盖 %s 起 · %d 条"
              % (meta["updated_at"], age_hours(data), meta["since"], meta["count"]))
        print(json.dumps(data["stat"]["total"], ensure_ascii=False, indent=2))
        return 0

    days = max(1, min(90, args.days))
    t0 = time.time()
    rows, meta = collect(days=days)
    print("[stock] 抓到 %d 条（增持 %d / 减持 %d），%.1fs"
          % (meta["count"], meta["raw_counts"].get("增持", 0),
             meta["raw_counts"].get("减持", 0), time.time() - t0), file=sys.stderr)

    if args.dump:
        for r in rows[:40]:
            print("%s %s %s %s %.1f万股 %.2f元 %s"
                  % (r["date"], r["code"], r["name"], r["direction"],
                     r["shares"] or 0, r["price"] or 0, r["holder"][:20]))
        print("... 共 %d 条" % len(rows))
        return 0

    payload = save(rows, meta)
    st = payload["stat"]["total"]
    print("[stock] 已写入缓存：%d 条 · %d 家公司 · 增持 %d 次 / 减持 %d 次 · 净额 %.1f 万元"
          % (st["count"], st["companies"], st["增持"]["count"], st["减持"]["count"],
             st["net_amount"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
