# -*- coding: utf-8 -*-
"""汇金系 ETF 持仓跟踪 —— 份额抓取、锚定对比、按日切片。

要跟踪的不是「汇金买了多少」（这个数只在年报/半年报里披露，一年两次），
而是「它的持仓有没有开始装不下当前的总份额」：

    锚定持仓 H > 当日总份额 S_t  →  外部持仓必须是负数，不可能
                                →  数学上证明汇金至少卖出了 H - S_t 份

这是整套逻辑里唯一严格成立的一条。所谓「汇金占比区间」那个算法
（B = S/S0，下限 B-X，上限 B）算的是「占基准日份额的比例」，
不是「占当日份额的比例」——上限恒等于 100%，没有信息量。
所以这里不实现它，页面也只讲能站住的那半段。

数据来源：
  · 每日份额：东财 datacenter 的「基金筛选器」，一次请求拿回全市场 ETF 的总份额
  · 每日净值：同一个请求里的 DEC_NAV。**它名叫 NAV，实际是基金规模（亿元）**，
    除以份额才是单位净值；历史净值用天天基金的 lsjz 一次补齐（`--nav`）
  · 历史份额：仓库里的 huijin_seed.json（由年报口径的存量数据导入）
  · 锚定持仓：基金年报「期末上市基金前十名持有人」，写死在 seed 里
  · push2 的 f84 留作单只备用（见下面「为什么主路不是 push2」）

每天 22:30 由 cron 调一次：

    cd /opt/tavern_linux && ./venv/bin/python huijin_data.py --update

为什么落 Redis：gunicorn 多进程，每个访客现抓上游 23 个请求既慢又容易被限流。
"""

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CST = timezone(timedelta(hours=8))

PUSH2 = "https://push2.eastmoney.com/api/qt/stock/get"
FUNDSEL = "https://datacenter.eastmoney.com/stock/fundselector/api/data/get"
NAVAPI = "https://api.fund.eastmoney.com/f10/lsjz"
POOLAPI = "https://push2ex.eastmoney.com/getTopicZTPool"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# 筛选器的字段清单。sty 里**必须**同时有 SECUCODE 和 SECURITY_CODE，
# 少一个接口就回 {"success": false, "code": 9501, "message": null} —— 
# 连错误信息都不给，很难查。st（排序字段）也得是 sty 里出现过的。
_STY = ("ETF_TYPE_CODE,SECUCODE,SECURITY_CODE,CHANGE_RATE_1W,CHANGE_RATE_1M,"
        "CHANGE_RATE_3M,YTD_CHANGE_RATE,DEC_TOTALSHARE,DEC_NAV,SECURITY_NAME_ABBR,"
        "DERIVE_INDEX_CODE,INDEX_CODE,INDEX_NAME,NEW_PRICE,CHANGE_RATE,CHANGE,VOLUME,"
        "DEAL_AMOUNT,PREMIUM_DISCOUNT_RATIO,QUANTITY_RELATIVE_RATIO,HIGH_PRICE,"
        "LOW_PRICE,STOCK_ID,PRE_CLOSE_PRICE")

K_CACHE = "huijin:share"
SEED_NAME = "huijin_seed.json"      # 跟着代码走，部署时一起推
ANCHOR_PERIOD = "2025-12-31"        # 当前生效的锚点期（年报）
DAYS_DEFAULT = 90
DAYS_MAX = 100000                   # 「全部」用的窗口，别让它把 203 天切掉

# 钉成 2 位小数：浮点算 464.91787776/1e8 会出 464.91787776000004 这种尾巴，
# 页面上跟着抖。
_Q2 = Decimal("0.01")


def _r2(value):
    if value is None:
        return None
    return float(Decimal(str(value)).quantize(_Q2, rounding=ROUND_HALF_UP))


# ---------------------------------------------------------------- 抓取

def _secid(code):
    """上交所 5/6 开头，深交所 1 开头。"""
    return ("1." if code[:1] in ("5", "6") else "0.") + code


def _nav_from_scale(scale, share_yi):
    """把 DEC_NAV 换算成单位净值。

    **这只字段名叫 NAV，实际是「基金规模（亿元）」**，不是净值：
    510300 在 2026-11-06 给的是 1926.80，而它当天的单位净值是 4.1312。
    除以份额才对上（1926.80 / 466.40 = 4.1312，跟天天基金的 DWJZ 只差舍入）。

    净值合理区间卡在 0.05~100 元，超出就是上游换了口径，宁可返回 None
    也不要拿一个荒唐的数去乘持仓、把「持仓金额」算成天文数字。
    """
    try:
        scale = float(scale)
    except (TypeError, ValueError):
        return None
    if not share_yi or scale <= 0:
        return None
    nav = scale / share_yi
    return round(nav, 4) if 0.05 < nav < 100 else None


def fetch_bulk(codes, timeout=25):
    """一次请求把全市场 ETF 的总份额拿回来，挑出要的那几只。

    返回 {code: (亿份, 名称, 单位净值)}。净值缺了给 None，不影响份额落库 ——
    份额是主指标，净值只用来把「缺口」换算成「金额」，缺了就那一列显示「—」。

    拿不到的 code 就不在返回值里 —— 缺了不能当 0，
    少一只会让合计缺口凭空掉一块，看起来像「汇金买回来了」。

    为什么主路是它、不是 push2：2026-11-06 起 push2 整族域名对本站服务器 IP
    一律返回 502（nginx/1.26.2，0.2~0.6 秒就拒，23 只全挂，加 Referer、换
    push2his/push2delay/82.push2、换 http 协议都不行），而 datacenter 系正常。
    换成一次请求还顺带解决了并发和限流两个问题：0.35 秒、997 KB、23/23 命中。
    """
    params = {
        "type": "RPTA_APP_FUNDSELECT",
        "sty": _STY,
        "source": "FUND_SELECTOR",
        "client": "APP",
        "sr": "-1,-1,1",
        "st": "CHANGE_RATE,CHANGE,SECURITY_CODE",
        "filter": '(ETF_TYPE_CODE="ALL")',
        "extraCols": "",
        "p": "1",
        "ps": "3000",
        # 这个必须是 0。给 1 只回 509 行（被某个默认口径筛过），我们的 23 只
        # 会缺 14 只；给 0 回 1719 行，23 只全在。
        "isIndexFilter": "0",
    }
    resp = requests.get(FUNDSEL, params=params, timeout=timeout,
                        headers={"User-Agent": UA,
                                 "Referer": "https://data.eastmoney.com/"})
    resp.raise_for_status()
    body = resp.json()
    if not body.get("success"):
        raise RuntimeError("基金筛选器拒绝：%s（code=%s）"
                           % (body.get("message") or "无说明", body.get("code")))

    want = set(codes)
    out = {}
    for row in (body.get("result") or {}).get("data") or []:
        code = str(row.get("SECURITY_CODE") or "")
        if code not in want:
            continue
        try:
            value = float(row.get("DEC_TOTALSHARE"))
        except (TypeError, ValueError):
            continue                    # 这只还没披露份额，跳过，别记 0
        if value <= 0:
            continue
        share = _r2(value / 1e8)
        out[code] = (share,
                     str(row.get("SECURITY_NAME_ABBR") or "").strip(),
                     _nav_from_scale(row.get("DEC_NAV"), share))
    return out


def latest_data_date(probe_code="510300", timeout=10):
    """东财的数据更新到哪一个交易日。

    筛选器里的 DEC_TOTALSHARE 不带日期，得另找。先问天天基金的净值日期
    （FSRQ）——净值、份额是同一条夜间流水线出的，日期口径一致，盘后
    20:00~22:00 更新，22:30 抓的时候已经是当天。问不到再退到涨停板池的
    qdate（这个字段就是「当前行情属于哪一天」，节假日会停在上一个交易日）。
    两路都失败返回 ("", "")，调用方据此跳过写入，绝不瞎猜一个「今天」。
    """
    try:
        resp = requests.get(NAVAPI,
                            params={"fundCode": probe_code, "pageIndex": 1, "pageSize": 1},
                            timeout=timeout,
                            headers={"User-Agent": UA,
                                     "Referer": "https://fundf10.eastmoney.com/"})
        resp.raise_for_status()
        rows = ((resp.json().get("Data") or {}).get("LSJZList") or [])
        day = str((rows[0] if rows else {}).get("FSRQ") or "")
        if len(day) == 10:
            return day, "lsjz"
    except Exception:
        pass
    try:
        resp = requests.get(POOLAPI,
                            params={"ut": "7eea3edcaed734bea9cbfc24409ed989",
                                    "dpt": "wz.ztzt", "Pageindex": 0, "pagesize": 1,
                                    "sort": "fbt:asc",
                                    "date": datetime.now(CST).strftime("%Y%m%d")},
                            timeout=timeout,
                            headers={"User-Agent": UA,
                                     "Referer": "https://quote.eastmoney.com/"})
        qd = str((resp.json().get("data") or {}).get("qdate") or "")
        if len(qd) == 8 and qd.isdigit():
            return "%s-%s-%s" % (qd[:4], qd[4:6], qd[6:]), "pool"
    except Exception:
        pass
    return "", ""


def fetch_nav_history(code, timeout=15, max_pages=15, per=20):
    """一只 ETF 的历史单位净值 {日期: 元/份}，来自天天基金的 lsjz。

    **pageSize 上限就是 20**：给 50/100/200 都只回 20 条（不报错），
    给 300 直接回 {"TotalCount": 0, "Data": null} —— 静默返回空，
    看起来像「这只没有净值」。踩过一次，所以这里固定 per=20 并翻页。
    15 页 × 20 条 ≈ 300 个交易日，够盖住 2025-12-31 以来的全部。

    另外 `startDate` / `endDate` 这两个参数也测过，填了照样回 0 条，别用。
    """
    out = {}
    for page in range(1, max_pages + 1):
        resp = requests.get(NAVAPI,
                            params={"fundCode": code, "pageIndex": page,
                                    "pageSize": per},
                            timeout=timeout,
                            headers={"User-Agent": UA,
                                     "Referer": "https://fundf10.eastmoney.com/"})
        resp.raise_for_status()
        body = resp.json() or {}
        rows = ((body.get("Data") or {}).get("LSJZList") or [])
        if not rows:
            break
        for row in rows:
            day = str(row.get("FSRQ") or "")
            try:
                nav = float(row.get("DWJZ"))
            except (TypeError, ValueError):
                continue
            if len(day) == 10 and nav > 0:
                out[day] = round(nav, 4)
        if len(rows) < per:
            break
    return out


def fetch_quote(code, timeout=8):
    """【备用路】取一只 ETF 的当前总份额与行情时间。

    返回 (share_yi, quote_date, name)。share_yi 单位「亿份」。
    f84 = 总份额（份）。f86 = 行情时间戳，用它判断这份数据是不是今天收盘的
    —— 节假日接口照旧返回上一个交易日，直接拿「今天」当键会造出假点。

    主路（fetch_bulk）正常时不走这里。留着它是因为 push2 的 f84 跟筛选器的
    DEC_TOTALSHARE 是同一个数（510300 实测差 76 份，属四舍五入），
    push2 若是恢复、或筛选器缺某几只，单只补得上。
    """
    params = {"secid": _secid(code), "fields": "f57,f58,f84,f86"}
    last_err = None
    for attempt in range(2):
        try:
            resp = requests.get(PUSH2, params=params, timeout=timeout,
                                headers={"User-Agent": UA})
            resp.raise_for_status()
            data = resp.json().get("data") or {}
            break
        except Exception as exc:
            last_err = exc
            time.sleep(0.8 * (attempt + 1))
    else:
        raise RuntimeError("%s 取份额失败：%s" % (code, last_err))

    shares = data.get("f84")
    if not shares:
        raise RuntimeError("%s 没有返回 f84（总份额）" % code)
    ts = data.get("f86")
    day = ""
    if ts:
        day = datetime.fromtimestamp(int(ts), CST).date().isoformat()
    return _r2(shares / 1e8), day, str(data.get("f58") or "").strip()


def _prev_date(dates, day):
    """严格早于 day 的最后一个日期。用来拿「上一交易日」。"""
    older = [d for d in dates if d < day]
    return older[-1] if older else None


def _stale_copy(values, targets, prev_book):
    """values（{code: 份额}）是否与上一交易日逐只完全相同。

    全同就说明上游还没换数据 —— 23 只 ETF 的份额一天之内一只都不动，
    现实中不会发生。判定为「假的今天」，宁可这轮不写。
    """
    prev_book = prev_book or {}
    if not targets or not values:
        return False
    same = 0
    for code in targets:
        cur = values.get(code)
        prev = prev_book.get(code)
        if cur is None or prev is None or cur != prev:
            return False
        same += 1
    return same == len(targets)


def refresh(rconn=None, prefix="tavern:", codes=None):
    """抓一遍最新份额，写进缓存里对应 ETF 的那一天。

    四件事必须守住：

    1. **主路一次拿全，备路单只补**。筛选器一次请求回 23 只（0.35 秒）；
       万一主路挂了或缺几只，再用 push2 并发单只补。两条路都挂就报错，
       不写半截数据。

    2. **日期不能瞎猜**。筛选器的数字不带日期，从 latest_data_date() 问
       东财更新到哪一天；问不到就整轮跳过，宁可今天没有点，也不能拿昨天的
       份额盖上今天的日期 —— 那会画出一段假的「没动」。

    3. **缺了的不能当成没有**。只抓到 18 只就写「今天」，之后算合计缺口时
       分母少 5 只，数字会凭空掉一块 —— 看起来像「汇金买回来了」，其实是没抓到。
       所以每个日期都记一个 coverage（当天有几只有数据），
       合计指标只在 coverage 满员的日子上取值，缺的日子直接跳过。

    4. **原样搬过来的不是新数据**。份额要等交易所次日凌晨公告，而净值（也就是
       我们反推日期用的 FSRQ）当晚就有 —— 两条流水线不同步时，22:30 那一轮
       会把上一交易日的 23 个数字原封不动地盖到新日期上，画出来是一段假平线。
       所以：抓到的 23 只若与上一交易日逐只相同，判为上游未更新，**本轮不写**；
       反过来，缓存里已经躺着这么一份拷贝（历史遗留）时，不能把它当成
       「已采满」冻结 —— 否则永远自愈不了。2026-11-09 就是这么坏掉的。
    """
    data = load(rconn=rconn, prefix=prefix)
    if data is None:
        data = _from_seed()
        if data is None:
            raise RuntimeError("没有缓存也没有 %s，没法开始" % SEED_NAME)

    targets = [e["code"] for e in (data.get("etfs") or [])
               if e.get("code") and (not codes or e["code"] in codes)]
    got = {}
    navs = {}
    errors = {}
    providers = []

    # ---- 一、主路：一次请求拿全市场
    bulk_err = None
    for attempt in range(2):
        try:
            for code, item in fetch_bulk(targets).items():
                got[code] = item[0]
                if len(item) > 2 and item[2]:
                    navs[code] = item[2]
            providers.append("fundselector")
            bulk_err = None
            break
        except Exception as exc:
            bulk_err = exc
            if attempt == 0:
                time.sleep(1.5)

    # ---- 二、备路：主路没覆盖的，push2 并发单只补
    missing = [c for c in targets if c not in got]
    if missing:
        def _one(code):
            try:
                value, _day, _name = fetch_quote(code, timeout=6)
                return code, value, None
            except Exception as exc:
                return code, None, str(exc)

        with ThreadPoolExecutor(max_workers=6) as pool:
            for code, value, err in pool.map(_one, missing):
                if err:
                    errors[code] = err
                else:
                    got[code] = value
        if any(c not in errors for c in missing):
            providers.append("push2")

    # 一条都没拿到，直接失败 —— 不写
    if not got:
        raise RuntimeError("份额一条都没抓到：%s" % (bulk_err or "未知原因"))

    # ---- 三、这份数据是哪一天的
    day, date_src = latest_data_date()
    if not day:
        # 日期问不到就不写。写错日期比少一天严重得多。
        raise RuntimeError("抓到了 %d 只，但问不出数据日期，本轮跳过不写" % len(got))

    shares = data.setdefault("shares", {})
    meta = data.setdefault("meta", {})
    coverage = meta.setdefault("coverage", {})

    # 已经采满的日期当只读。筛选器的数字不带日期，日期是拿净值日反推的；
    # 万一同一条流水线两头不同步（净值已经更到 11-06、份额还在 11-05，或反过来），
    # 每跑一次就往上盖一遍，历史里会留下一个永久的整天偏移。
    # 判断满员看实际数据，不看 meta.coverage —— 后者 seed 里根本没有。
    #
    # 但「只读」有个例外：如果这一天存的本身就是上一交易日的原样拷贝，
    # 那它不是采满、是采错了。必须允许覆盖，否则脏数据会被永久锁死。
    prev_day = _prev_date(all_dates(data), day)
    prev_book = {c: (shares.get(c) or {}).get(prev_day) for c in targets} \
        if prev_day else {}

    have = sum(1 for c in targets
               if (shares.get(c) or {}).get(day) is not None)
    stored = {c: (shares.get(c) or {}).get(day) for c in targets}
    stored_stale = bool(prev_day) and _stale_copy(stored, targets, prev_book)
    frozen = bool(targets) and have >= len(targets) and not stored_stale

    # 上游还没换数据（份额仍是上一交易日的）—— 什么都不写，只留个痕迹。
    # 写进去会得到一段假平线，比缺一天严重得多；而 meta 里留 stale_skip，
    # 事后能一眼看出「昨晚抓过、是上游没更新」，不是我们没跑。
    if _stale_copy(got, targets, prev_book):
        meta["updated_at"] = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
        meta["stale_skip"] = {"at": meta["updated_at"], "day": day,
                              "etf": len(got), "prev": prev_day}
        save(data, rconn=rconn, prefix=prefix)
        return {
            "updated": 0, "unchanged": 0, "failed": [], "fetched": len(got),
            "dates": {}, "share_date": day, "provider": "+".join(providers) or "?",
            "date_source": date_src, "frozen": False, "stale": True,
            "etf_total": len(targets),
        }

    changed = 0
    if not frozen:
        for code, value in got.items():
            book = shares.setdefault(code, {})
            if book.get(day) != value:
                book[day] = value
                changed += 1
        coverage[day] = max(coverage.get(day, 0), len(got))
        # 净值跟份额同一天落库，供「持仓金额」列用。
        # frozen 的时候不写：这一天我们信不过，份额不写，净值也不写。
        navbook = data.setdefault("nav", {})
        for code, nav in navs.items():
            navbook.setdefault(code, {})[day] = nav

    meta["etf_count"] = len(targets)
    meta["updated_at"] = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
    meta["fetched"] = len(got)
    meta["share_date"] = day
    meta["provider"] = "+".join(providers) or "?"
    meta["date_source"] = date_src
    if errors:
        meta["last_error"] = {"at": meta["updated_at"], "codes": sorted(errors)}
    else:
        meta.pop("last_error", None)
    if not frozen:
        meta.pop("stale_skip", None)          # 这轮写成了，之前的「跳过」痕迹作废

    save(data, rconn=rconn, prefix=prefix)
    return {
        "updated": changed,
        "unchanged": len(got) - changed if not frozen else len(got),
        "failed": ["%s(%s)" % (c, errors[c]) for c in sorted(errors)],
        "dates": {day: len(got)},
        "share_date": day,
        "provider": meta["provider"],
        "date_source": date_src,
        "frozen": frozen,
        "healed": (not frozen) and stored_stale,
        "stale": False,
        "etf_total": len(targets),
    }


# ---------------------------------------------------------------- 缓存

def _redis():
    """独立运行时自己读 config.json，跟 app.py 同一份，避免两处配置漂移。"""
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
            print("[huijin] 读配置失败 %s: %s（用默认 Redis）" % (path, exc), file=sys.stderr)
    return redis.Redis.from_url(url, decode_responses=True), prefix


def cache_key(prefix="tavern:"):
    return prefix + K_CACHE


def _from_seed():
    path = os.path.join(BASE_DIR, SEED_NAME)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        print("[huijin] 读 seed 失败 %s: %s" % (path, exc), file=sys.stderr)
        return None


def save(data, rconn=None, prefix="tavern:"):
    r = rconn if rconn is not None else _redis()[0]
    r.set(cache_key(prefix), json.dumps(data, ensure_ascii=False))
    return data


def load(rconn=None, prefix="tavern:"):
    r = rconn if rconn is not None else _redis()[0]
    raw = r.get(cache_key(prefix))
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def ensure_seeded(rconn=None, prefix="tavern:"):
    """缓存空的时候把 seed 灌进去。幂等，gunicorn 每个 worker 启动都调一次也没事。"""
    try:
        r = rconn if rconn is not None else _redis()[0]
        if r.get(cache_key(prefix)):
            return False
        data = _from_seed()
        if data is None:
            return False
        data.setdefault("meta", {})["updated_at"] = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
        save(data, rconn=r, prefix=prefix)
        return True
    except Exception as exc:
        print("[huijin] 灌 seed 失败：%s" % exc, file=sys.stderr)
        return False


def age_hours(data):
    try:
        ts = datetime.strptime((data.get("meta") or {})["updated_at"], "%Y-%m-%d %H:%M:%S")
    except Exception:
        return 1e9
    return (datetime.now(CST).replace(tzinfo=None) - ts).total_seconds() / 3600.0


def lag_days(day):
    """份额数据距今几天（日历日）。周末和节假日会自然放大，页面只拿它判「是不是停了」。"""
    if not day or len(day) != 10:
        return None
    try:
        d = datetime.strptime(day, "%Y-%m-%d").date()
    except ValueError:
        return None
    return (datetime.now(CST).date() - d).days


# ---------------------------------------------------------------- 计算

def etf_index(data):
    """{code: {code,name,index_type,H,R0,S0,anchors}}，H/R0 取当前锚点期。"""
    out = {}
    for etf in data.get("etfs") or []:
        code = str(etf.get("code") or "")
        if not code:
            continue
        anchors = etf.get("anchors") or []
        cur = None
        for a in anchors:
            if str(a.get("period") or "") == ANCHOR_PERIOD:
                cur = a
                break
        if cur is None and anchors:
            cur = anchors[-1]
        H = _num(cur.get("H")) if cur else None
        R0 = _num(cur.get("R0")) if cur else None
        book = (data.get("shares") or {}).get(code) or {}
        S0 = book.get(ANCHOR_PERIOD)
        out[code] = {
            "code": code,
            "name": str(etf.get("name") or ""),
            "index_type": str(etf.get("index_type") or ""),
            "anchors": anchors,
            "anchor_period": (cur or {}).get("period") or "",
            "H": H,
            "R0": R0,
            "S0": S0,
        }
    return out


def _num(value):
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def all_dates(data):
    seen = set()
    for book in (data.get("shares") or {}).values():
        seen.update(book.keys())
    return sorted(d for d in seen if len(d) == 10)


def _window(dates, days):
    """日历窗口：只留最近 days 天。days 大到盖住全部时返回整段。"""
    if not dates:
        return []
    if not days or days >= DAYS_MAX:
        return dates
    last = datetime.strptime(dates[-1], "%Y-%m-%d").date()
    cut = (last - timedelta(days=max(0, days - 1))).isoformat()
    return [d for d in dates if d >= cut]


def _status(gap):
    """三态：有缺口 / 没缺口 / 压根算不了（H 缺失或那天没数据）。"""
    if gap is None:
        return "na"
    return "broken" if gap > 0 else "ok"


def gap_of(H, S):
    """缺口 = 锚定持仓 − 当日总份额。>0 就是「装不下」，即证伪。"""
    if H is None or S is None:
        return None
    return _r2(H - S)


def nav_of(data, code, date):
    """某天的单位净值（元/份）。没有这一天就 None。

    不拿相邻日子的顶：金额是给人看绝对值的，顶一天就等于报一个错的市值。
    净值缺口子只会让那一行显示「—」，代价远小于报错数。
    """
    return ((data.get("nav") or {}).get(code) or {}).get(date)


def amount_of(data, meta, code, date):
    """汇金在这只 ETF 上的持仓金额（亿元）＝ 锚定持仓 H × 当日净值。

    只做「量 × 价」这一步，不掺任何假设：H 是年报直接披露的份额，
    净值是当天的公开净值。所以它读作「**年报那批份额按今天净值值多少**」，
    不是「汇金此刻的实际市值」——它中间卖过多少，这张表算不出来。
    """
    nav = nav_of(data, code, date)
    H = (meta or {}).get("H")
    if nav is None or H is None:
        return None
    return _r2(H * nav)


def summary(data, days=DAYS_DEFAULT):
    """页面顶部四张卡。全部按当前窗口算，跟图上的线说同一件事。

    只有「当天每只都有数据」的日子才算数：抓取失败少了几只的话，合计缺口会
    凭空掉一块，画在图上就是一次假的「汇金买回来了」。缺数据的日子直接跳过，
    并记在 incomplete_dates 里，让页面能说清楚少的是哪几天。
    """
    idx = etf_index(data)
    dates = _window(all_dates(data), days)
    shares = data.get("shares") or {}
    if not dates:
        return {"cards": {}, "dates": [], "gap_series": [], "incomplete_dates": []}

    total = len(idx)
    total_h = _r2(sum(v["H"] or 0 for v in idx.values()))
    gap_series = []
    skipped = []
    peak = None
    for d in dates:
        covered = 0
        g = 0.0
        broken = 0
        for code, meta in idx.items():
            S = (shares.get(code) or {}).get(d)
            if S is not None:
                covered += 1
            one = gap_of(meta["H"], S)
            if one is not None and one > 0:
                g += one
                broken += 1
        if total and covered < total:
            skipped.append(d)
            continue
        g = _r2(g)
        gap_series.append({"date": d, "gap": g, "broken": broken, "covered": covered})
        if peak is None or g > peak["gap"]:
            peak = {"date": d, "gap": g, "broken": broken}

    if not gap_series:
        return {"cards": {"gap_total": None, "etf_total": total, "h_total": total_h,
                          "anchor": ANCHOR_PERIOD},
                "dates": dates, "gap_series": [], "incomplete_dates": skipped}

    last = gap_series[-1]
    return {
        "cards": {
            "gap_total": last["gap"],
            "gap_date": last["date"],
            "gap_peak": peak["gap"],
            "gap_peak_date": peak["date"] if peak else "",
            "broken": last["broken"],
            "etf_total": total,
            "h_total": total_h,
            "anchor": ANCHOR_PERIOD,
        },
        "dates": dates,
        "gap_series": gap_series,
        "incomplete_dates": skipped,
    }


def series(data, view="all", code="", days=DAYS_DEFAULT):
    """折线图的数据。

    view=one：这只 ETF 的每日总份额 + 锚定持仓 H（水平虚线），两线交叉即证伪。
    view=all：全部 ETF 的「至少卖出份额」合计，从 0 抬起来的曲线。
    """
    idx = etf_index(data)
    shares = data.get("shares") or {}
    dates = _window(all_dates(data), days)

    if view == "one":
        if code not in idx:
            code = ""
        if not code:
            # 没指定就挑锚定持仓最大的那只（沪深300，量最大、最有代表性）
            big = sorted(idx.values(), key=lambda v: -(v["H"] or 0))
            code = big[0]["code"] if big else ""
        meta = idx.get(code) or {}
        book = shares.get(code) or {}
        labels, points = [], []
        for d in dates:
            S = book.get(d)
            if S is None:
                continue
            labels.append(d)
            points.append(S)
        return {
            "view": "one", "code": code,
            "name": meta.get("name") or "",
            "index_type": meta.get("index_type") or "",
            "H": meta.get("H"), "R0": meta.get("R0"), "S0": meta.get("S0"),
            "labels": labels, "points": points, "unit": "亿份",
        }

    st = summary(data, days)
    series_gap = st.get("gap_series") or []
    return {
        "view": "all",
        "code": "ALL", "name": "全部 %d 只合计" % len(idx),
        "H": None, "R0": None, "S0": None,
        "labels": [x["date"] for x in series_gap],
        "points": [x["gap"] for x in series_gap],
        "broken": [x["broken"] for x in series_gap],
        "unit": "亿份",
    }


def flow_series(data, days=DAYS_DEFAULT):
    """净流入图：每天 23 只合计净申购（份额 / 折算金额）+ 累计金额。

    为什么单开一张图：缺口曲线**只累加正值** —— 某只 ETF 的缺口归零之后，
    外部再怎么申购它，缺口都不动了（钝化）。拿缺口去读「这段时间一共进了多少钱」
    必然低估：11-04 之后 23 只又净申购了 456 亿元，缺口却横在 1653 附近没动。
    这张图直接对日变化求和，不受归零影响。

    口径（页面要写明，别让人当成成交额）：
      · shares：Σ(S_t − S_(t−1))，正数 = 净申购，单位亿份
      · money ：Σ((S_t − S_(t−1)) × 当日单位净值)，单位亿元。申购按当日净值成交，
        所以这是「**折算金额**」，不是精确成交额。
      · 某天只要有 ETF 缺份额或缺净值，这天整天不进序列 —— 跟缺口图同一条规矩：
        少算一只就成了「那天流入变少了」，图上会出现一个假的坑。
    """
    idx = etf_index(data)
    shares = data.get("shares") or {}
    navs = data.get("nav") or {}
    alld = all_dates(data)
    empty = {
        "view": "flow", "code": "ALL", "name": "全部合计净流入",
        "labels": [], "net": [], "net_shares": [], "cum": [], "points": [],
        "total_money": 0.0, "total_shares": 0.0, "pos_days": 0, "days_n": 0,
        "skipped": [], "unit": "亿元", "H": None,
    }
    if len(alld) < 2 or not idx:
        return empty

    labels, net_m, net_s, cum, skipped = [], [], [], [], []
    total_money = total_shares = 0.0
    pos = 0
    for d in _window(alld, days):
        prev = _prev_date(alld, d)
        if not prev:
            continue
        ds_sum = money = 0.0
        complete = True
        for code in idx:
            book = shares.get(code) or {}
            a, z = book.get(d), book.get(prev)
            n = (navs.get(code) or {}).get(d)
            if a is None or z is None or not n:
                complete = False
                break
            ds = a - z
            ds_sum += ds
            money += ds * n
        if not complete:
            skipped.append(d)
            continue
        total_shares += ds_sum
        total_money += money
        labels.append(d)
        net_s.append(_r2(ds_sum))
        net_m.append(_r2(money))
        cum.append(_r2(total_money))
        if money > 0:
            pos += 1

    return {
        "view": "flow", "code": "ALL",
        "name": "全部 %d 只合计净流入" % len(idx),
        "labels": labels,
        "net": net_m,
        "net_shares": net_s,
        "cum": cum,
        "points": cum,                 # 悬停统一走 points
        "total_money": _r2(total_money),
        "total_shares": _r2(total_shares),
        "pos_days": pos,
        "days_n": len(labels),
        "skipped": skipped,
        "unit": "亿元",
        "H": None,
    }


def table(data, code="all", days=DAYS_DEFAULT, offset=0, limit=60, sort="gap"):
    """明细表：每只 ETF 每一天的份额、日变化、缺口、持仓金额。

    排序永远是「日期倒序」打底（同一天的行不会散开），块内按 sort 指定的列
    从大到小：
      · gap    —— 缺口（**函数默认**，先看装不下的）
      · amount —— 汇金持仓金额（H × 当日净值），看钱主要压在哪几只
      · S      —— 当日总份额
    页面默认传 amount；非法值一律回落到 gap。

    没有值的行垫底，且**不能当 0 排**：没净值 ≠ 金额为零，混在一起会把
    「数据缺了的那只」排成「持仓最小的一只」。

    日变化用的是**完整序列**里的前一个交易日，不是当前窗口的第一天，
    否则把窗口切到 30 天时，第一天会显示成「—」或者一个假的 0。
    """
    idx = etf_index(data)
    shares = data.get("shares") or {}
    dates = _window(all_dates(data), days)
    want = [code] if code and code != "all" else sorted(idx.keys())

    rows = []
    for c in want:
        meta = idx.get(c)
        if not meta:
            continue
        book = shares.get(c) or {}
        full = sorted(book.keys())
        prev_of = {}
        for i, d in enumerate(full):
            prev_of[d] = full[i - 1] if i > 0 else None
        for d in dates:
            S = book.get(d)
            if S is None:
                continue
            prev = prev_of.get(d)
            P = book.get(prev) if prev else None
            gap = gap_of(meta["H"], S)
            raw = (S - P) if (P is not None and S is not None) else None
            rows.append({
                "date": d,
                "code": c,
                "name": meta["name"],
                "index_type": meta["index_type"],
                "S": S,
                "delta": _r2(raw) if raw is not None else None,
                # 倍量：日变化 ÷（2025-12-31 总份额 × 0.1%）。1 倍量 = 基准的千分之一。
                # 用途是**跨 ETF 横着比动作强度** —— 510050 的 1.37 亿份和 510230 的
                # 0.45 亿份看着差不多，倍数差 5 倍（规模不同）。用原始差值算，别拿
                # 四舍五入后的 delta 再除，会有 0.01 倍量的抖动。
                "mult": (round(raw / (meta["S0"] * 0.001), 1)
                         if (raw is not None and meta.get("S0")) else None),
                "vs_base": (round(S / meta["S0"] * 100, 2)
                            if meta.get("S0") else None),
                "gap": gap,
                "amount": amount_of(data, meta, c, d),
                "status": _status(gap),
                "H": meta["H"],
            })

    # 两次稳定排序：先按代码升序，再按（日期, 排序列）降序。
    # 这样同一天里数值相同的几行按代码排，看着才像排过。
    # 注意键里是 gap 不是 -gap：外层是 reverse=True，写成 -gap 会把
    # 缺口最负的（最安全的）排到最上面，正好反了。
    field = sort if sort in ("amount", "gap", "S") else "gap"
    rows.sort(key=lambda r: r["code"])
    rows.sort(key=lambda r: (r["date"],
                             r[field] if r[field] is not None else -1e18),
              reverse=True)
    total = len(rows)
    page = rows[offset:offset + limit]
    return {"rows": page, "matched": total, "offset": offset,
            "has_more": offset + len(page) < total, "limit": limit,
            "sort": field}


def etf_list(data, days=DAYS_DEFAULT):
    """下拉选项 + 每只的最新状态，页面选 ETF 用它。

    顺序按「持仓金额」从大到小（缺净值的退到 H 比大小），
    跟明细表默认的 amount 排序同一个口径 —— 两处排序不一致会让人以为算错了。
    """
    idx = etf_index(data)
    shares = data.get("shares") or {}
    dates = _window(all_dates(data), days)
    last = dates[-1] if dates else ""
    out = []
    for code, meta in idx.items():
        book = shares.get(code) or {}
        S = book.get(last)
        gap = gap_of(meta["H"], S)
        out.append({
            "code": code, "name": meta["name"], "index_type": meta["index_type"],
            "H": meta["H"], "R0": meta["R0"], "S": S, "gap": gap,
            "amount": amount_of(data, meta, code, last),
            "status": _status(gap),
        })
    out.sort(key=lambda x: (-(x["amount"] if x["amount"] is not None else -1e18)))
    return {"last_date": last, "items": out}


# ---------------------------------------------------------------- CLI

def main():
    ap = argparse.ArgumentParser(description="汇金系 ETF 份额跟踪")
    ap.add_argument("--update", action="store_true", help="抓最新份额并写缓存")
    ap.add_argument("--stats", action="store_true", help="看缓存现状")
    ap.add_argument("--seed", metavar="JSON", help="把一份 seed 文件灌进缓存（覆盖）")
    ap.add_argument("--nav", action="store_true",
                    help="补历史净值（天天基金 lsjz），供「持仓金额」列用")
    ap.add_argument("--days", type=int, default=DAYS_DEFAULT)
    args = ap.parse_args()

    if args.nav:
        data = load()
        if data is None:
            data = _from_seed()
        if not data:
            print("没有缓存也没有 %s，补不了净值" % SEED_NAME, file=sys.stderr)
            return 1
        book = data.setdefault("nav", {})
        ok, bad = 0, []
        for code in sorted(etf_index(data)):
            try:
                hist = fetch_nav_history(code)
            except Exception as exc:                 # noqa: BLE001
                bad.append("%s(%s)" % (code, exc))
                continue
            if not hist:
                bad.append("%s(空)" % code)
                continue
            book.setdefault(code, {}).update(hist)
            ok += 1
        seen = set()
        for series in book.values():
            seen.update(series.keys())
        save(data)
        print("[huijin] 净值补齐：%d 只成功，%d 只失败；覆盖 %d 个交易日"
              % (ok, len(bad), len(seen)))
        for item in bad:
            print("  失败：%s" % item, file=sys.stderr)
        return 0 if not bad else 2

    if args.seed:
        with open(args.seed, encoding="utf-8") as f:
            data = json.load(f)
        data.setdefault("meta", {})["updated_at"] = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
        save(data)
        idx = etf_index(data)
        print("[huijin] seed 已灌入：%d 只 ETF，%d 个交易日，锚点 %s"
              % (len(idx), len(all_dates(data)), ANCHOR_PERIOD))
        return 0

    if args.stats:
        data = load()
        if not data:
            print("缓存为空")
            return 1
        idx = etf_index(data)
        st = summary(data, args.days)
        cards = st["cards"]
        meta = data.get("meta") or {}
        print("更新于 %s（%.1f 小时前）· %d 只 · %d 个交易日"
              % (meta.get("updated_at", "?"), age_hours(data),
                 len(idx), len(all_dates(data))))
        print("数据日期 %s · 来源 %s（日期取自 %s）"
              % (meta.get("share_date", "?"), meta.get("provider", "?"),
                 meta.get("date_source", "?")))
        print("最新 %s：合计缺口 %.1f 亿份 · 确定卖过 %d/%d 只 · 峰值 %.1f 亿份（%s）"
              % (cards["gap_date"], cards["gap_total"], cards["broken"],
                 cards["etf_total"], cards["gap_peak"], cards["gap_peak_date"]))
        if st.get("incomplete_dates"):
            print("数据不全而跳过的日子：%s" % ", ".join(st["incomplete_dates"][-5:]))
        # 注意别用 len(top)：top 已经截成前三，拿它当「有净值的只数」会永远显示 3
        items = etf_list(data, args.days)["items"]
        with_amt = [x for x in items if x.get("amount") is not None]
        if with_amt:
            print("持仓金额前三：%s（%d/%d 只有净值）"
                  % (" · ".join("%s %.0f 亿" % (x["code"], x["amount"])
                                for x in with_amt[:3]), len(with_amt), len(items)))
        else:
            print("还没有净值，持仓金额算不出来 —— 跑一次 --nav 补历史")
        return 0

    if not args.update:
        ap.print_help()
        return 0

    t0 = time.time()
    res = refresh()
    if res.get("stale"):
        print("[huijin] 上游还没换数据：%d 只全部与上一交易日相同，本轮不写 —— 数据日期 %s，来源 %s"
              % (res.get("fetched", 0) or res.get("etf_total", 0),
                 res.get("share_date", "?"), res.get("provider", "?")))
        return 0
    print("[huijin] 更新 %d 只，未变 %d 只，失败 %d 只，%.1fs —— 数据日期 %s，来源 %s%s%s"
          % (res["updated"], res["unchanged"], len(res["failed"]),
             time.time() - t0, res.get("share_date", "?"), res.get("provider", "?"),
             "（这天已经采满，本轮只读）" if res.get("frozen") else "",
             "（覆盖掉一份旧的当日拷贝，已修复）" if res.get("healed") else ""))
    for bad in res["failed"]:
        print("  失败：%s" % bad, file=sys.stderr)
    return 0 if not res["failed"] else 2


if __name__ == "__main__":
    sys.exit(main())
