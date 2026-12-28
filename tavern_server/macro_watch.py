# -*- coding: utf-8 -*-
"""宏观事件监控 —— 默认静默，只在「官方动作」发生时才亮。

为什么不是「新闻流」：东财 7×24 一天 900~1000 条，实测 55% 是「XX 板块走强」「XX 涨停」
这类零信息量的异动播报。真正的 A 级政策（降准、社融、关税）一天只有 0~3 条。
所以这个模块**不做流**，只做两件事：

1. **盯一手源**：央行沟通交流、统计局数据发布、证监会新闻发布。这三个源干净、
   发布即带时刻、结构多年不变，是「快 + 干净」那一端。
2. **对聚合流做减法**：东财 7×24 只留「主体词 + 动作词同时命中」的条目，
   其余直接丢，不落库、不计数、不进页面。

三条硬规矩（跟 huijin_ai 同一套价值观）：

1. **默认静默**。没有 A 级事件，页面就是一张空日历，不制造焦虑。
2. **不做判断**。只标「影响面」（资金面/顺周期/外资/制度供给），不说利好利空、
   不说该买该卖——这类话没人能负责。
3. **名次、时间、级别都在本地算死**。时刻从央行 URL 的发布戳里取、从统计局
   span 里取，不让模型猜。

存储：Redis
    tavern:macro:z    ZSET  id -> epoch（索引，45 天滚动）
    tavern:macro:h    HASH  id -> json（正文）
    tavern:macro:stat STRING 最近一次轮询结果

用法：
    ./venv/bin/python macro_watch.py --poll        # 抓一轮，入库（cron 每 30 分钟）
    ./venv/bin/python macro_watch.py --probe       # 只抓不写，看解析对不对
    ./venv/bin/python macro_watch.py --stats
    ./venv/bin/python macro_watch.py --list 20
    ./venv/bin/python macro_watch.py --calendar    # 今天该看什么
"""

import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin

import requests

import judge as JD

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CST = timezone(timedelta(hours=8))

K_Z = "macro:z"
K_H = "macro:h"
K_STAT = "macro:stat"
K_LOCK = "macro:lock"

KEEP_DAYS = 45                  # 事件留 45 天，够回看一个完整月度周期
MAX_EVENTS = 4000               # 兜底上限，防止某个源抽风刷爆内存
HTTP_TIMEOUT = 15
DETAIL_TIMEOUT = 8              # 进详情页补日期用更短的超时（政府站偶尔很慢）
DETAIL_BUDGET = 150             # 一轮里最多花多久补日期；超了就下轮再补（实测冷启动要 90s+）
LOCK_SECONDS = 900              # cron 30 分钟一轮；锁 15 分钟，AI 打分慢也不会两轮叠一起
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# ---------------------------------------------------------------- 源定义

PBC_LIST = "http://www.pbc.gov.cn/goutongjiaoliu/113456/113469/index.html"
NBS_LIST = "https://www.stats.gov.cn/sj/zxfb/"
CSRC_LIST = "https://www.csrc.gov.cn/csrc/xwfb/index.shtml"
EM_API = "https://np-listapi.eastmoney.com/comm/web/getFastNewsList"
EM_ARTICLE = "https://finance.eastmoney.com/a/%s.html"

SOURCES = [
    {"id": "pbc", "name": "央行", "kind": "官方", "note": "沟通交流 / 新闻"},
    {"id": "nbs", "name": "统计局", "kind": "官方", "note": "数据发布"},
    {"id": "csrc", "name": "证监会", "kind": "官方", "note": "新闻发布"},
    {"id": "em", "name": "东财", "kind": "聚合", "note": "7×24 快讯（双词表过滤）"},
]
SRC_NAME = {s["id"]: s["name"] for s in SOURCES}

# 证监会「新闻发布」页底下混着一整个「新闻发布会」归档栏（2021/2024 年的都有），
# 而且是静态写死的，不清掉就会把五年前的稿子当今天的发出去。
STALE_CSRC = re.compile(r"^(20\d\d)\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日新闻发布会")

# ---------------------------------------------------------------- 词表
#
# 这套词表是整个模块的「减法」。只靠它把一天 900 条压到 0~5 条，
# 所以宁可漏、不可滥：一个平静的上午本来就该是 0 条。

# 主体：谁在动
BODY_WORDS = [
    "央行", "人民银行", "国务院", "国常会", "证监会", "发改委", "财政部", "统计局",
    "工信部", "商务部", "金融监管总局", "外汇局", "中央政治局", "中央经济工作会议",
    "关税", "出口管制", "美联储", "议息", "白宫", "欧盟",
]

# 海外主线：A 股最紧的两条外部传导链 —— AI 算力 / 半导体，以及美国政策。
#
# 为什么单列一套：国内那套「主体 + 动作」里没有「英伟达」这类主体，
# 于是 11-23 黄仁勋复职（英伟达当日 +31%、纳指 +6.5%）当晚 59 条快讯全军覆没。
# 但光加主体会立刻被花絮淹没（同题材里「魔改照片」「跟帖转发」「祝贺」占一多半），
# 所以这里配一张更严的动作表，再加一张花絮黑名单。
OVERSEAS_BODY = [
    "英伟达", "NVIDIA", "黄仁勋", "台积电", "AMD", "英特尔", "博通", "ASML",
    "三星电子", "SK海力士", "美光", "OpenAI", "Anthropic", "微软", "谷歌",
    "亚马逊", "Meta", "特斯拉", "苹果",
    "特朗普", "白宫", "美国商务部", "美国财政部", "美国国会", "参议院", "众议院",
]

# 硬动作：制度性 / 业务性动作。表态类（祝贺、转发、谈、称）一律不算
OVERSEAS_ACT = [
    "宣布", "发布", "任命", "复职", "恢复", "聘用", "辞职", "卸任", "接管",
    "罢免", "批准", "获批", "否决", "禁售", "禁令", "出口管制", "制裁",
    "加征", "起诉", "调查", "财报", "指引", "召回", "停产", "裁员",
    "收购", "并购", "上市", "作证", "听证", "终止", "暂停",
]

# 花絮黑名单：主体动作都齐也要丢。这一条把「照片 / 魔改 / 转发」挡在外面
GOSSIP_WORDS = [
    "魔改", "段子", "花絮", "跟帖", "转发", "照片", "合影", "调侃", "吐槽",
    "绯闻", "私生活", "家事", "财富帝国", "八卦", "炸开了锅", "接着奏乐",
    "起底", "欢呼",
]

# 观点前缀：标题「花旗：…」「美媒：…」是解读，不是事件。
# 政府主体豁免 ——「特朗普：希望董事会重新聘用黄仁勋」是政策信号，得留。
# 注意别放「CEO」：「英伟达董事会…恢复黄仁勋CEO职务」是原始公告，
# 按前缀一挡就整条丢了 —— 实测踩过。
OPINION_PREFIX = [
    "花旗", "高盛", "摩根", "美银", "野村", "瑞银", "德银", "巴克莱", "富国",
    "中信", "招商", "国泰", "华泰", "中金", "申万", "广发", "兴业", "海通",
    "美媒", "外媒", "媒体", "分析师", "机构", "首席", "经济学家", "研报",
    "顾问", "研究部", "研究院",
]

# 表态 / 预期 / 还没发生：降 B，不占 A 级的位置。
# A 级只留给「已经发生的硬动作」，否则一晚能刷出几十条「某某表示」。
SOFT_WORDS = [
    "祝贺", "评价", "回应", "表示", "称", "认为", "预计", "有望", "预测",
    "调查显示", "暂未", "尚未", "没有证据", "否认", "计划", "或将", "可能",
    "将在", "定于", "预告", "感谢", "荣幸", "简介", "发声", "喊话", "呼吁",
    "建议", "点评", "解读", "希望", "表态", "透露", "据悉", "消息人士",
]
GOV_PREFIX = ["特朗普", "白宫", "美联储", "美国商务部", "美国财政部",
              "美国国会", "参议院", "众议院"]
# 这几类即使在「美国财政部顾问：…」这种政府前缀下也算观点，不豁免
STRONG_OPINION = ["顾问", "研究部", "研究院", "分析师", "首席", "经济学家"]
TECH_BODY = ["英伟达", "NVIDIA", "黄仁勋", "台积电", "AMD", "英特尔", "博通",
             "ASML", "三星电子", "SK海力士", "美光", "OpenAI", "Anthropic",
             "微软", "谷歌", "亚马逊", "Meta", "特斯拉", "苹果"]

# 动作：动了什么（必须和主体同时命中）
ACTION_WORDS = [
    "降准", "降息", "下调", "上调", "暂停", "恢复", "加征", "取消", "印发", "批复",
    "立案", "调查", "处罚", "约谈", "暂停交易", "暂停上市", "退市", "重组",
    "开展", "投放", "回笼", "逆回购", "中期借贷便利", "再贷款", "再贴现",
    "互换便利", "设立", "扩大", "放宽", "收紧", "修订", "发布", "公布", "宣布",
    "签署", "实施", "落地",
]

# 噪音：标题里带这些的，无论命中什么词都直接丢
NOISE_WORDS = [
    "涨超", "涨停", "跌超", "跌停", "异动", "拉升", "走强", "走弱", "活跃",
    "大涨", "大跌", "暴涨", "暴跌", "飙升", "创新高", "创新低", "盘中", "午评",
    "收评", "早盘", "收盘", "研报", "目标价", "评级", "机构调研", "资金流向",
    "快讯｜", "板块异动",
]

# 官方源里「不是市场信号」的：人事、礼节、致辞、学习、宣讲 —— 降为 B
B_RANK_WORDS = [
    "会见", "致辞", "演讲", "讲话", "宣讲", "报告会", "座谈会", "调研",
    "任免", "任命", "党委书记", "纪委书记", "巡视", "党建", "党史学习教育",
    "签署合作", "谅解备忘录", "双边", "出访", "访问",
    # 出席/例会/峰会这类外事礼节，实测占央行列表三分之一，全是 B
    "出席", "例会", "峰会", "工作会议", "联合工作", "论坛", "研讨会",
    "庆典", "揭牌", "拜访", "评审",
]

# 标签 → 关键词。命中多个就都打上，页面按第一个当主标签。
TAGS = [
    ("货币政策", ["降准", "降息", "存款准备金", "利率", "再贷款", "再贴现",
                  "公开市场", "逆回购", "中期借贷便利", "MLF", "流动性", "货币政策",
                  "互换便利", "SFISF", "买断式"]),
    ("金融数据", ["金融统计", "社会融资", "社融", "M2", "信贷", "外汇储备",
                  "金融市场运行", "债券市场", "支付体系", "金融运行"]),
    ("经济数据", ["CPI", "PPI", "GDP", "工业增加值", "固定资产投资", "社会消费品零售",
                  "房价", "工业企业利润", "PMI", "进出口", "失业率", "国民经济",
                  "居民消费价格", "工业生产者出厂价格", "采购经理指数", "规模以上工业",
                  "商品住宅", "生产资料", "能源生产", "社会民生", "营业收入增长"]),
    ("财政", ["财政部", "国债", "专项债", "减税", "降费", "财政政策", "转移支付",
              "财政工作"]),
    ("监管", ["证监会", "立案", "处罚", "退市", "信息披露", "交易所", "注册制",
              "减持", "并购重组", "回购", "投资者保护", "虚假信息", "监管规则",
              "监督管理办法", "答记者问", "非法"]),
    ("海外科技", ["英伟达", "NVIDIA", "黄仁勋", "台积电", "OpenAI", "Anthropic",
                  "博通", "ASML", "SK海力士", "美光", "算力芯片", "CoWoS"]),
    ("外贸外资", ["关税", "出口管制", "制裁", "美联储", "汇率", "外资", "跨境",
                  "人民币国际化", "外汇", "境外"]),
    ("产业政策", ["新能源", "半导体", "集成电路", "汽车", "房地产", "医药",
                  "算力", "人工智能", "设备更新", "以旧换新", "期货", "衍生品",
                  "资本市场"]),
    # 交易制度排在最后：它是「补充标签」，不抢前面那些按主体分的类。
    # 加这一组的直接原因：11-24 两融逆周期调节，18 条快讯因为不含部委名全丢。
    ("交易制度", ["融资融券", "两融", "保证金", "维持担保", "平仓", "追保",
                  "转融通", "信用账户", "降费", "交易规则", "程序化交易",
                  "中国结算", "涨跌停", "印花税", "减持规则", "T+0"]),
]

# 影响面：只说「影响哪儿」，不说「往哪个方向」。
# 判断方向是分析师的事，也是唯一没人能负责的事。
IMPACT = {
    "货币政策": "资金面 / 银行间利率 / 全场估值",
    "金融数据": "流动性 / 信用扩张 / 大金融",
    "经济数据": "顺周期 / 消费 / 地产链",
    "财政": "基建 / 财政发力节奏",
    "监管": "制度供给 / 券商 / 中小盘风险偏好",
    "海外科技": "AI 算力链 / 半导体 / 出口管制预期",
    "外贸外资": "出口链 / 外资流向 / 汇率",
    "产业政策": "对应产业链的主题交易",
    "交易制度": "两融余额 / 券商 / 市场流动性",
}

# ---------------------------------------------------------------- 护栏
#
# 规则不再决定「收不收」，只决定「保不保底」。这里的词一旦命中，无论 AI 打多少分，
# 都至少给 JD.FLOOR —— 用来堵「AI 漏判」这个唯一不可接受的风险。
# 注意不要复用 ACTION_WORDS：「发布」「开展」「实施」太泛，几乎条条命中，护栏就失效了。

# 硬动作：命中就抬到保底分（FLOOR）。这些词意味着「规则或资金真的动了」。
HARD_ACT = [
    "印发", "下发", "部署", "修订", "废止", "暂停", "恢复", "取消", "叫停",
    "下调", "上调", "降低", "调降", "调低", "提高", "扩大", "放宽", "收紧",
    "降准", "降息", "立案", "处罚", "约谈", "退市", "暂停上市", "暂停交易",
    "加征", "出口管制", "逆周期", "批复", "注册批复", "征求意见", "限制性措施",
]

# 主题词：只保证「不被删」，**不抬分**。
# 反例：「ETF两市融资融券余额1220.16亿元 增加17.05亿元」含「融资融券」，
# 但它只是日度余额播报。抬到 62 就会混进「值得看」，那是错的。
TOPIC_WORDS = ["融资融券", "两融", "保证金", "维持担保", "平仓", "追保", "降费"]

OFFICIAL_SRC = ("pbc", "nbs", "csrc")


def _hard(title, src):
    """是否必须抬到保底分。

    **动作必须落在我们关心的主体或主题上**，否则不算。这一条是被实测逼出来的：
    只判「有没有动作词」的话，「纳指期货跌幅扩大至1%」「韩国石化恢复生产」
    「高盛上调韩国GDP」会全部命中「扩大/恢复/上调」，被抬到 62 分混进「值得看」。
    加主体约束后这些回到 AI 原始分，自然折叠。
    """
    t = str(title or "")
    if src in OFFICIAL_SRC and not any(w in t for w in B_RANK_WORDS):
        return True
    if not any(w in t for w in HARD_ACT):
        return False
    subjects = BODY_WORDS + TOPIC_WORDS + OVERSEAS_BODY + ["交易所", "中国结算", "国务院"]
    return any(w in t for w in subjects)


def _guard(title, src):
    """是否「无论如何不许丢」。这是硬动作 / 官方源 / 两融这类主题词的并集。"""
    if _hard(title, src):
        return True
    t = str(title or "")
    return any(w in t for w in TOPIC_WORDS)


def tier_of(ev):
    """事件 → 档位。3=要闻 2=值得看 1=折叠。

    没有 score 的老事件（本次改造前入库的）按 level 兜底，
    这样 `--rescore` 之前页面不会突然空一块。
    """
    s = ev.get("score")
    if not s:
        return 2 if ev.get("level") == "A" else 1
    try:
        s = int(s)
    except Exception:
        return 1
    if s >= JD.TIER_TOP:
        return 3
    if s >= JD.TIER_MID:
        return 2
    return 1

# ---------------------------------------------------------------- 小工具


def now_cst():
    return datetime.now(CST)


def _clean(s):
    """标题清洗：折叠空白、去掉首尾的【】和省略号尾巴。"""
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    s = s.strip("【】[]（）() ")
    if s.endswith("..."):
        s = s[:-3].rstrip()
    return s


def _mk_id(src, key):
    return "%s:%s" % (src, hashlib.md5(str(key).encode("utf-8")).hexdigest()[:16])


def _epoch(dt):
    return int(dt.timestamp())


def _dt(s, default=None):
    """把 '2026-11-20' / '2026-11-20 15:22:57' 解析成带时区的 datetime。"""
    s = str(s or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:len(fmt) + 2].strip(), fmt).replace(tzinfo=CST)
        except Exception:
            continue
    return default


def _get(url, params=None, retries=2, timeout=None):
    last = ""
    for i in range(retries + 1):
        if i:
            time.sleep(1.0 * i)
        try:
            r = requests.get(url, params=params, headers={"User-Agent": UA},
                             timeout=timeout or HTTP_TIMEOUT)
        except Exception as exc:                      # noqa: BLE001
            last = str(exc)[:120]
            continue
        if r.status_code != 200:
            last = "HTTP %s" % r.status_code
            continue
        return r
    raise RuntimeError("%s -> %s" % (url, last))


def _decode(resp):
    """按页面自己声明的 charset 解码；声明缺失时按 UTF-8 兜底。"""
    m = re.search(rb'charset=["\']?([\w-]+)', resp.content[:3000])
    enc = m.group(1).decode("ascii", "ignore") if m else "utf-8"
    if enc.lower() in ("gb2312", "gbk"):
        enc = "gb18030"                              # 老政府站常见，gb18030 是超集
    try:
        return resp.content.decode(enc, errors="replace")
    except Exception:
        return resp.text


# ---------------------------------------------------------------- 抓取


def parse_pbc(html):
    """央行沟通交流列表。

    URL 里带发布戳：/2026112015225760018/index.html
    → 20261120 152257 = 2026-11-20 15:22:57。比抓正文解「发布时间」准，
    而且不用为每条多打一次请求。
    """
    out = []
    pat = re.compile(
        r'href="(/goutongjiaoliu/113456/113469/(\d{19})/index\.html)"[^>]*>([^<]{4,120})</a>')
    for m in pat.finditer(html):
        path, stamp, title = m.group(1), m.group(2), _clean(m.group(3))
        if not title or "English" in title:
            continue
        try:
            dt = datetime.strptime(stamp[:14], "%Y%m%d%H%M%S").replace(tzinfo=CST)
        except Exception:
            continue
        out.append({
            "src": "pbc", "title": title,
            "url": urljoin("http://www.pbc.gov.cn", path),
            "ts": dt.strftime("%Y-%m-%d %H:%M:%S"),
            "key": stamp,
        })
    return _dedupe(out)


def parse_nbs(html):
    """统计局数据发布：<li> 里三条同样的 <a>（响应式重复）+ 一个 <span> 日期。"""
    out = []
    for blk in re.findall(r"<li[^>]*>(.*?)</li>", html, re.S):
        m = re.search(r'href="(\./\d{6}/t\d+_\d+\.html)"', blk)
        if not m:
            continue
        href = m.group(1)
        t = re.search(r"title='([^']{4,120})'", blk) or re.search(r'title="([^"]{4,120})"', blk)
        title = _clean(t.group(1)) if t else ""
        d = re.search(r"(20\d\d-\d\d-\d\d)", blk)
        if not title or not d:
            continue
        out.append({
            "src": "nbs", "title": title,
            "url": urljoin(NBS_LIST, href),
            "ts": d.group(1) + " 09:30:00",          # 统计局都是 09:30 统一发布
            "key": re.sub(r"\D", "", href),
            "date_only": True,
        })
    return _dedupe(out)


_CN_DATE = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")


def _cn_date(text):
    """从中文标题里抠「2021年9月24日」，返回 'YYYY-MM-DD 16:00:00' 或 ''。

    证监会那种例行发布会，标题本身就是《2021年9月24日新闻发布会》——日期
    写在标题里，比详情页可靠：详情页会超时、会改版，标题是编辑写死的。
    """
    m = _CN_DATE.search(text or "")
    if not m:
        return ""
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                        16, 0).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:                                  # 2月30日这种脏数据
        return ""


def parse_csrc(html):
    """证监会新闻发布页。静态链接在，但**没有日期**，日期要进详情页取。"""
    out = []
    pat = re.compile(r'href="(/csrc/c\d+/c\d+/content\.shtml)"[^>]*>([^<]{6,120})</a>')
    for m in pat.finditer(html):
        path, title = m.group(1), _clean(m.group(2))
        if not title or len(title) < 6:
            continue
        out.append({
            "src": "csrc", "title": title,
            "url": urljoin("https://www.csrc.gov.cn", path),
            "ts": "", "key": path,
        })
    return _dedupe(out)


def parse_csrc_date(html):
    """从证监会详情页 HTML 里取发布日期。返回 'YYYY-MM-DD HH:MM:SS' 或 ''。

    最可靠的是 <meta name="PubDate" content="2026-11-20 16:45:00">，连时分都有；
    正文上方还有一处「日期：2026-11-20 来源：证监会」。
    注意 PubDate 是大小写混排，正则必须忽略大小写 —— 写成小写会一路落空到
    「页面里第一个日期」，那可能是侧栏推荐文章，日期就串了。
    """
    pats = [
        r'name="PubDate"\s+content="(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2}))?',
        r"日期[:：]\s*(\d{4}-\d{2}-\d{2})(?:\s*(\d{2}:\d{2}))?",
        r"发布时间[:：]\s*(\d{4}-\d{2}-\d{2})(?:\s*(\d{2}:\d{2}))?",
    ]
    for p in pats:
        m = re.search(p, html or "", re.I)
        if m:
            return "%s %s:00" % (m.group(1), m.group(2) or "16:00")
    return ""


def csrc_date(url):
    """进详情页取发布日期。只在「这条没见过」时调用，一天最多几次。

    超时给得比列表页短：这条补不到就留空，下一轮再补，不值得为它把整轮拖死。
    """
    try:
        return parse_csrc_date(_decode(_get(url, retries=0, timeout=DETAIL_TIMEOUT)))
    except Exception:
        return ""


def parse_em(payload):
    """东财 7×24。字段：code/title/summary/showTime/stockList/share。"""
    lst = ((payload.get("data") or {}).get("fastNewsList")) or []
    out = []
    for it in lst:
        title = _clean(it.get("title"))
        if not title:
            continue
        share = it.get("share") or ""
        code = str(it.get("code") or "")
        # 东财快讯的 share 字段恒为 0（实测），永远拿不到单条链接。
        # 它的详情页就是 finance.eastmoney.com/a/{code}.html，实测 200 且标题一致。
        # 旧版退回 7×24 列表页 —— 点了等于没点，读者根本找不到是哪一条。
        if str(share).startswith("http"):
            url = str(share)
        elif code:
            url = EM_ARTICLE % code
        else:
            url = "https://kuaixun.eastmoney.com/7_24.html"
        out.append({
            "src": "em", "title": title,
            "url": url,
            "ts": str(it.get("showTime") or ""),
            "key": code or title,
            "summary": _clean(it.get("summary"))[:400],
            "stock_list": it.get("stockList") or [],
        })
    return _dedupe(out)


def _dedupe(items):
    seen, out = set(), []
    for it in items:
        if it["key"] in seen:
            continue
        seen.add(it["key"])
        out.append(it)
    return out


def fetch_all(only=None):
    """抓全部源。单个源失败不影响其它源 —— 页面宁可少一条，不能整页崩。"""
    res, errs = [], []
    want = lambda sid: (only is None or sid in only)   # noqa: E731

    if want("pbc"):
        try:
            res += parse_pbc(_decode(_get(PBC_LIST)))
        except Exception as exc:                        # noqa: BLE001
            errs.append(("pbc", str(exc)[:120]))
    if want("nbs"):
        try:
            res += parse_nbs(_decode(_get(NBS_LIST)))
        except Exception as exc:                        # noqa: BLE001
            errs.append(("nbs", str(exc)[:120]))
    if want("csrc"):
        try:
            res += parse_csrc(_decode(_get(CSRC_LIST)))
        except Exception as exc:                        # noqa: BLE001
            errs.append(("csrc", str(exc)[:120]))
    if want("em"):
        try:
            r = _get(EM_API, params={
                "client": "web", "biz": "web_724", "fastColumn": "102",
                # 100 而不是 50：重大事件时快讯会爆发（11-23 黄仁勋那晚一小时 200+ 条），
                # 5 分钟抓 50 条会漏；100 条一个请求，成本一样。
                "sortEnd": "", "pageSize": "100", "req_trace": str(int(time.time())),
            })
            res += parse_em(r.json())
        except Exception as exc:                        # noqa: BLE001
            errs.append(("em", str(exc)[:120]))
    return res, errs


# ---------------------------------------------------------------- 分级


def classify(title, src, summary="", stock_list=None):
    """返回 (level, tags, reason)；None 表示这条直接丢，不落库。

    官方源默认 A（它们本来就不发异动播报），只有人事/礼节/致辞降 B；
    聚合源必须「主体 + 动作」双命中，否则丢——这就是把 900 条砍到几条的地方。
    """
    t = str(title or "")
    if not t:
        return None

    if any(w in t for w in NOISE_WORDS):
        return None

    # 证监会归档栏的历史发布会：年份对不上就直接丢，别当今天的新稿
    m = STALE_CSRC.match(t)
    if m and int(m.group(1)) < now_cst().year:
        return None

    tags = [name for name, words in TAGS if any(w in t for w in words)]
    impact = IMPACT.get(tags[0], "") if tags else ""

    if src == "em":
        # 只有板块码、没有个股/大盘的，是异动播报的典型特征
        sl = [str(x) for x in (stock_list or [])]
        if sl and all(s.startswith("90.BK") for s in sl):
            return None

        # 表态 / 预期 / 还没发生：不是没价值，是不配站 A 级的位置
        soft = next((w for w in SOFT_WORDS if w in t), "")

        # 「美国财政部顾问：…」这类带政府前缀的观点，国内分支也要挡
        head0 = t.split("：")[0] if "：" in t else t
        if any(p in head0 for p in STRONG_OPINION):
            return None

        body = [w for w in BODY_WORDS if w in t]
        act = [w for w in ACTION_WORDS if w in t]
        if body and act:
            if soft:
                return ("B", tags, impact, "表态/预期（%s）" % soft)
            return ("A", tags, impact,
                    "主体「%s」+ 动作「%s」" % (body[0], act[0]))

        # 海外主线：另一套更严的门。国内词表放它进来是对的，但必须同时挡住花絮
        ob = [w for w in OVERSEAS_BODY if w in t]
        if not ob:
            return None
        oa = [w for w in OVERSEAS_ACT if w in t]
        if not oa:
            return None                                  # 只有表态/评论：不是事件
        if any(w in t for w in GOSSIP_WORDS):
            return None                                  # 花絮：照片、魔改、转发
        head = t.split("：")[0] if "：" in t else t
        if any(p in head for p in STRONG_OPINION):
            return None                                  # 顾问 / 研究部：观点层
        if (any(p in head for p in OPINION_PREFIX)
                and not any(g in head for g in GOV_PREFIX)):
            return None                                  # 「花旗：…」「美媒：…」是解读
        tag = "海外科技" if any(w in t for w in TECH_BODY) else "外贸外资"
        mtag = [tag] + [x for x in tags if x != tag]
        if soft:
            return ("B", mtag, IMPACT.get(tag, ""), "海外表态/预期（%s）" % soft)
        return ("A", mtag, IMPACT.get(tag, ""),
                "海外主体「%s」+ 动作「%s」" % (ob[0], oa[0]))

    # 官方源
    if any(w in t for w in B_RANK_WORDS):
        return ("B", tags, impact, "人事/礼节/会议类，非市场动作")
    return ("A", tags, impact, "官方发布")


def build_event(raw, level, tags, impact, reason, score=0, why="", sc="", dir=""):
    dt = _dt(raw.get("ts")) or now_cst()
    return {
        "id": _mk_id(raw["src"], raw.get("key") or raw["title"]),
        "src": raw["src"],
        "src_name": SRC_NAME.get(raw["src"], raw["src"]),
        "ts": dt.strftime("%Y-%m-%d %H:%M:%S"),
        "date": dt.strftime("%Y-%m-%d"),
        "level": level,
        "score": int(score or 0),
        "why": why or "",
        "sc": sc or "",                    # r=规则 / c=粗筛定音 / f=精筛定音
        "dir": dir or "",                  # b=多 / r=空 / f=中，空=没判（只在 >=80 显示）
        "title": raw["title"],
        "url": raw.get("url") or "",
        "summary": (raw.get("summary") or "")[:400],
        "tags": tags,
        "tag": tags[0] if tags else "",
        "impact": impact,
        "reason": reason,
        "date_only": bool(raw.get("date_only")),
        "at": now_cst().strftime("%Y-%m-%d %H:%M:%S"),
    }


# ---------------------------------------------------------------- 入库


def _redis():
    import redis
    path = os.environ.get("TAVERN_CONFIG") or os.path.join(BASE_DIR, "config.json")
    try:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f) or {}
    except Exception:
        cfg = {}
    url = cfg.get("redis_url") or "redis://127.0.0.1:6379/0"
    return redis.Redis.from_url(url, decode_responses=True), (cfg.get("key_prefix") or "tavern:")


def _k(prefix, name):
    return prefix + name


def poll(rconn=None, prefix=None, only=None, verbose=True):
    """抓一轮 → 分级 → 入库。返回统计。绝不抛异常给 cron（否则日志全是栈）。"""
    own = rconn is None
    if own:
        rconn, prefix = _redis()
    prefix = prefix or "tavern:"

    started = now_cst()

    # 加锁：cron 每 30 分钟一轮，冷启动补历史 + AI 打分时单轮可能跑几分钟。
    # 没这道锁的话，上游一慢，两轮叠在一起去抢 csrc 详情页，越拖越慢。
    try:
        got = rconn.set(_k(prefix, K_LOCK), "1", nx=True, ex=LOCK_SECONDS)
    except Exception:
        got = True
    if not got:
        if verbose:
            print("[%s] 上一轮还没跑完，本轮跳过" % started.strftime("%H:%M:%S"))
        return {"ok": True, "busy": True, "at": started.strftime("%Y-%m-%d %H:%M:%S")}

    try:
        return _poll_locked(rconn, prefix, only, verbose, started)
    finally:
        try:
            rconn.delete(_k(prefix, K_LOCK))
        except Exception:
            pass


def _poll_locked(rconn, prefix, only, verbose, started):
    raws, errs = fetch_all(only)

    # 证监会没有日期：只有「库里还没有」的才去详情页补，避免每轮打 10 次。
    # 再加一道时间预算：冷启动时可能有十几条要补，赶上政府站慢就会拖死整轮。
    # 超预算的留空，下一轮继续补（事件本身已经入库，不会丢）。
    deadline = time.time() + DETAIL_BUDGET
    for raw in raws:
        if raw["src"] != "csrc" or raw.get("ts"):
            continue
        eid = _mk_id("csrc", raw["key"])
        if rconn.hexists(_k(prefix, K_H), eid):
            # 已经入过库：日期要沿用库里那份。
            # 这里不能「跳过就完事」——跳过会让 ts 留空，build_event 兜底成 now，
            # 于是每轮都把这批旧稿的日期改写成今天（汇金「假平线」同款坑）。
            old = rconn.hget(_k(prefix, K_H), eid)
            try:
                old_ts = (json.loads(old) or {}).get("ts") or ""
            except Exception:
                old_ts = ""
            if old_ts:
                raw["ts"] = old_ts
                raw["date_only"] = True
            continue
        if time.time() > deadline:
            # 预算用完：宁可这一轮不收录，也不要拿「今天」去顶它的发布日期。
            # 不落库的话，下一轮它还是「库里没有」，会重新补 —— 漏一轮，但不错一天。
            raw["skip"] = True
            continue
        d = csrc_date(raw["url"]) or _cn_date(raw["title"])
        if d:
            raw["ts"] = d
            # 补出来的日期太老，说明是归档稿，不进时间线（否则会被当成今天的事）
            dd = _dt(d)
            if dd and (started.date() - dd.date()).days > KEEP_DAYS:
                raw["skip"] = True
        else:
            # 详情页和标题都拿不到日期：宁可这一轮不收，也不拿「今天」顶。
            # 这条 URL 是 2021-09-24 的发布会（页面挂在列表里、标题就写着日期），
            # 详情页超时后兜底成「今天」，结果一条五年前的旧闻被当成 11-27 的要闻
            # 挂了一个多星期 —— 跟下面注释里说的「旧稿日期被改写成今天」是同一个坑。
            raw["skip"] = True
            continue
        raw["date_only"] = True

    events, dropped, gone = _grade(raws, rconn, prefix, verbose)

    added = _store(rconn, prefix, events)
    if gone:
        rconn.hdel(_k(prefix, K_H), *gone)
        rconn.zrem(_k(prefix, K_Z), *gone)

    stat = {
        "at": started.strftime("%Y-%m-%d %H:%M:%S"),
        "ok": len(errs) == 0,
        "fetched": len(raws),
        "kept": len(events),
        "added": added,
        "dropped": dropped,
        "removed": len(gone),
        "total": rconn.zcard(_k(prefix, K_Z)),
        "a": len([e for e in events if e["level"] == "A"]),
        "top": len([e for e in events if tier_of(e) >= 3]),
        "errors": [{"src": s, "err": e} for s, e in errs],
        "sources": {s["id"]: s["name"] for s in SOURCES},
    }
    rconn.set(_k(prefix, K_STAT), json.dumps(stat, ensure_ascii=False))

    if verbose:
        print("[%s] 抓 %d 条 → 留 %d 条（丢 %d），新增 %d，库里 %d 条" % (
            stat["at"], stat["fetched"], stat["kept"], stat["dropped"],
            stat["added"], stat["total"]))
        for s, e in errs:
            print("  ✗ %s: %s" % (SRC_NAME.get(s, s), e))
        for ev in events:
            if ev["level"] == "A" and stat["added"]:
                print("  + [%s] %s %s" % (ev["src_name"], ev["ts"][5:16], ev["title"][:52]))
    return stat


def _cheap_drop(raw):
    """廉价前置过滤：明显是涨跌播报 / 研报 / 板块异动的，不必花 AI 的钱。

    只挡「一定不是政策」的，判定口径和改造前的 classify 完全一致 ——
    所以召回不会比现在更差。误杀才是不可接受的（那一条再也回不来了）。
    """
    t = raw.get("title") or ""
    if any(w in t for w in NOISE_WORDS):
        return True
    sl = [str(x) for x in (raw.get("stock_list") or [])]
    if raw.get("src") == "em" and sl and all(s.startswith("90.BK") for s in sl):
        return True
    return False


def _grade(raws, rconn, prefix, verbose=False, allow_rule_drop=False):
    """规则判词 + AI 打分 → 事件列表。

    分工（这是本次改造的核心）：

      规则   只做护栏。官方源 / 硬动作 → 至少 JD.FLOOR 分，保证「漏判」不会发生。
      AI     决定分数和档位。可以「翻案」把词表没覆盖的救回来，但不能删掉
             规则认定的 A 级，只能把它降档到折叠区。

    AI 不可用时完全退回规则，行为跟改造前一致（离线测试就是这条路径）。
    返回 (events, dropped, gone)。gone = 库里已有、但本轮判定该撤的 id。
    """
    decided = []
    for raw in raws:
        if raw.get("skip"):
            decided.append((raw, False))
            continue
        c = classify(raw["title"], raw["src"], raw.get("summary"), raw.get("stock_list"))
        decided.append((raw, c))

    items = [{
        "id": _mk_id(r["src"], r.get("key") or r["title"]),
        "title": r["title"], "src": r["src"],
        "src_name": SRC_NAME.get(r["src"], r["src"]),
        "summary": (r.get("summary") or "")[:120],
    } for r, _c in decided if not r.get("skip") and not _cheap_drop(r)]

    _n_all = len([1 for r, _c in decided if not r.get("skip")])
    if verbose and len(items) < _n_all:
        print("  前置过滤：%d 条明显是涨跌播报/研报，不送模型" % (_n_all - len(items)))

    try:
        scores = JD.score_batch(items, rconn=rconn, prefix=prefix, verbose=verbose) or {}
    except Exception as exc:                              # noqa: BLE001
        if verbose:
            print("  ! AI 打分异常，本轮退回规则：%s" % str(exc)[:100])
        scores = {}

    events, dropped, gone = [], 0, []
    for raw, c in decided:
        if raw.get("skip") or _cheap_drop(raw):
            dropped += 1
            continue
        eid = _mk_id(raw["src"], raw.get("key") or raw["title"])
        ai = scores.get(eid) or {}
        s = ai.get("score")
        guard = _guard(raw["title"], raw["src"])
        hard = _hard(raw["title"], raw["src"])

        if s is None:
            # 没有 AI：完全按规则。**定时轮询绝不删库里的东西** —— 模型抖动或没配
            # provider 不该导致事件被清空。只有人工 --backfill 才允许按规则撤回
            # （那是"词表改严了，把上版误判的撤掉"的显式动作）。
            if not c:
                dropped += 1
                if allow_rule_drop and rconn.hexists(_k(prefix, K_H), eid):
                    gone.append(eid)
                continue
            level, tags, impact, reason = c
            ev = build_event(raw, level, tags, impact, reason,
                             72 if level == "A" else 55, "规则判定", "r")
        else:
            if not c and not guard and s < JD.KEEP:
                dropped += 1
                if rconn.hexists(_k(prefix, K_H), eid):
                    gone.append(eid)
                continue
            if not c:
                # 规则判丢、AI 认为有用 → 翻案。词表漏掉的主题就是靠这条路回来的。
                tags = [n for n, ws in TAGS if any(w in raw["title"] for w in ws)]
                impact = IMPACT.get(tags[0], "") if tags else ""
                level, reason = "A", "AI 补判（规则未覆盖）"
                tags = tags or ["其他"]
            else:
                level, tags, impact, reason = c
            if hard and s < JD.FLOOR:
                s = JD.FLOOR
                reason = reason + "；硬动作保底"
            elif guard and s < JD.KEEP:
                s = JD.KEEP
                reason = reason + "；主题词保底"
            # A 级门槛降到 tier2：早读要能拿到「例行但有信息量」那一档，
            # 花絮会被 AI 打到 20 分以下，自然掉成 B，不再污染早读。
            lvl = "A" if JD.tier_of(s) >= 2 else "B"
            # 方向只存要闻：60 分的例行数据和「多空」无关，存了就会有人拿它当结论
            ev = build_event(raw, lvl, tags, impact, reason, s,
                             ai.get("why") or "", ai.get("sc") or "",
                             (ai.get("dir") or "") if JD.tier_of(s) >= 3 else "")
        if raw.get("ts_guess"):
            ev["date_only"] = True
        events.append(ev)
    return events, dropped, gone


def _store(rconn, prefix, events):
    """写库：HASH 存正文、ZSET 存索引，再做滚动清理。返回新增条数。

    poll 和 backfill 都走这里 —— 两条路径的写库口径必须一致，
    否则定时抓的和回补的会出现同一件事两份正文。
    """
    added = 0
    pipe = rconn.pipeline()
    for ev in events:
        eid = ev["id"]
        if not rconn.hexists(_k(prefix, K_H), eid):
            added += 1
        pipe.hset(_k(prefix, K_H), eid, json.dumps(ev, ensure_ascii=False))
        pipe.zadd(_k(prefix, K_Z), {eid: _epoch(_dt(ev["ts"]))})
    pipe.execute()

    # 滚动清理：45 天前的事件，索引和正文一起删
    cutoff = _epoch(now_cst() - timedelta(days=KEEP_DAYS))
    old = rconn.zrangebyscore(_k(prefix, K_Z), "-inf", cutoff, start=0, num=500)
    if old:
        rconn.hdel(_k(prefix, K_H), *old)
        rconn.zrem(_k(prefix, K_Z), *old)
    n_all = rconn.zcard(_k(prefix, K_Z))
    if n_all > MAX_EVENTS:
        extra = rconn.zrange(_k(prefix, K_Z), 0, n_all - MAX_EVENTS - 1)
        if extra:
            rconn.hdel(_k(prefix, K_H), *extra)
            rconn.zrem(_k(prefix, K_Z), *extra)
    return added


def fetch_em_history(days=2, max_pages=80, verbose=False):
    """东财 7×24 往回翻。sortEnd 要传上一页最后一条的 realSort。

    探过另外三种写法（毫秒/秒时间戳、最后一条 code），接口都照旧返回第一页，
    不报错但会死循环 —— 所以这里再用 realSort 去重兜底。
    """
    cutoff = (now_cst() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    cur, out, seen = "", [], set()
    for i in range(max_pages):
        r = _get(EM_API, params={
            "client": "web", "biz": "web_724", "fastColumn": "102",
            "pageSize": "100", "sortEnd": cur, "req_trace": str(int(time.time())),
        })
        lst = ((r.json().get("data") or {}).get("fastNewsList")) or []
        if not lst:
            break
        for it in lst:
            if it.get("code") in seen:
                continue
            seen.add(it.get("code"))
            if str(it.get("showTime") or "") >= cutoff:
                out.append(it)
        tail = lst[-1]
        if verbose:
            print("  翻页 %2d：%s .. %s（已收 %d）" % (
                i + 1, lst[0].get("showTime"), tail.get("showTime"), len(out)))
        if str(tail.get("showTime") or "") < cutoff:
            break
        nxt = str(tail.get("realSort") or "")
        if not nxt or nxt == cur:
            break
        cur = nxt
        time.sleep(0.3)
    return parse_em({"data": {"fastNewsList": out}})


def backfill(days=2, rconn=None, prefix=None, verbose=True):
    """按当前规则重扫过去 N 天的东财快讯，把词表改动前后的差异补进库。

    词表是会改的（这次加海外科技，就是因为漏了黄仁勋复职）。改完如果只靠
    「往后每轮抓 50 条」，历史那段永远是缺的，而且没人知道缺 —— 这个函数
    补的就是这个洞。幂等：已入库的按 id 覆盖，不会多出重复条目。
    """
    own = rconn is None
    if own:
        rconn, prefix = _redis()
    prefix = prefix or "tavern:"
    started = now_cst()

    raws = fetch_em_history(days=days, verbose=verbose)
    events, dropped, drop_ids = _grade(raws, rconn, prefix, verbose,
                                       allow_rule_drop=True)
    added = _store(rconn, prefix, events)
    if drop_ids:
        rconn.hdel(_k(prefix, K_H), *drop_ids)
        rconn.zrem(_k(prefix, K_Z), *drop_ids)

    st = {"at": started.strftime("%Y-%m-%d %H:%M:%S"), "ok": True,
          "fetched": len(raws), "kept": len(events), "dropped": dropped,
          "removed": len(drop_ids), "added": added,
          "total": rconn.zcard(_k(prefix, K_Z))}
    if verbose:
        print("[%s] 回补 %d 天：翻到 %d 条 → 留 %d 条，新增 %d，撤回 %d，库里 %d 条" % (
            st["at"], days, len(raws), len(events), added, len(drop_ids), st["total"]))
        for ev in sorted(events, key=lambda x: x["ts"]):
            print("  + [%s] %s %s" % (ev["src_name"], ev["ts"][5:16], ev["title"][:56]))
    return st


def _load_many(rconn, prefix, ids):
    if not ids:
        return []
    vals = rconn.hmget(_k(prefix, K_H), ids)
    out = []
    for v in vals:
        if not v:
            continue
        try:
            out.append(json.loads(v))
        except Exception:
            continue
    return out


def recent(days=7, level=None, limit=200, rconn=None, prefix=None, now=None):
    """最近 N 天的事件，按时间倒序。level='A' 只返回 A 级。

    now 可以指定（--at 回放用）：不指定时按真实当前时间，指定后窗口跟着走。
    上界卡在 now 而不是 +inf，是为了让回放看不到「未来」的事件。
    """
    own = rconn is None
    if own:
        rconn, prefix = _redis()
    prefix = prefix or "tavern:"
    now = now or now_cst()
    lo = _epoch(now - timedelta(days=int(days)))
    hi = _epoch(now + timedelta(minutes=1))
    ids = rconn.zrangebyscore(_k(prefix, K_Z), lo, hi)
    ids = ids[-limit:][::-1] if ids else []
    evs = _load_many(rconn, prefix, ids)
    if level:
        want = set(level)
        evs = [e for e in evs if e.get("level") in want]
    return evs


_QSEP = re.compile(r"[\s,，、+]+")


def hit(ev, q):
    """一条事件是否命中搜索词。空格分隔的多个词是「全部命中」（AND）。

    搜的是**标题 + 正文 + 标签**。正文必须搜 —— 东财的标题常常只写
    「利好来了！」，真正的政策名（《广东省算力发展"十五五"规划》）
    只出现在正文里，只搜标题就会得出「没抓到」的错误结论。
    """
    terms = [t for t in _QSEP.split((q or "").lower()) if t]
    if not terms:
        return True
    blob = " ".join([
        ev.get("title") or "",
        ev.get("summary") or "",
        " ".join(ev.get("tags") or []),
        ev.get("src_name") or "",
    ]).lower()
    return all(t in blob for t in terms)


def by_day(days=7, level=None, rconn=None, prefix=None, now=None,
           on_date=None, min_score=0, q=""):
    """按日期分组，给页面直接渲染。

    组内排序：**分数降序 → 时间降序**。分数就是重要性，一条 95 分的两融
    通知不该被当天下午一条 62 分的例行数据挤到下面。

    on_date: 只看某一天（YYYY-MM-DD）。指定时窗口自动扩到能覆盖那天，
             不再受 days 限制 —— 读者点「3 天前」不该看到空页。
    min_score: 分数下限，0 表示不卡。
    q: 搜索词（标题/正文/标签）。给了 q 就把窗口拉到整个保留期 ——
       「这条到底抓到没有」不能用 7 天窗口回答。
    """
    now = now or now_cst()
    q = (q or "").strip()
    if on_date:
        target = _dt(str(on_date) + " 12:00:00")
        if target and target < now:
            days = max(int(days), (now - target).days + 2, 1)
    if q:
        days = max(int(days), KEEP_DAYS)

    groups = {}
    # limit 必须放到上限：7 天就可能上千条，默认 200 会悄悄截掉最老的一段。
    for ev in recent(days, level=level, rconn=rconn, prefix=prefix, now=now,
                     limit=MAX_EVENTS):
        if on_date and ev.get("date") != on_date:
            continue
        if min_score and int(ev.get("score") or 0) < int(min_score):
            continue
        if q and not hit(ev, q):
            continue
        groups.setdefault(ev["date"], []).append(ev)

    return [{"date": d,
             "items": sorted(v, key=lambda x: (int(x.get("score") or 0), x["ts"]),
                             reverse=True)}
            for d, v in sorted(groups.items(), reverse=True)]


def stat(rconn=None, prefix=None):
    if rconn is None:
        rconn, prefix = _redis()
    raw = rconn.get(_k(prefix or "tavern:", K_STAT))
    try:
        return json.loads(raw) if raw else {}
    except Exception:
        return {}


# ---------------------------------------------------------------- 发布日历
#
# 「快」的前提是知道什么时候该看。这张表是固定的（除不定期事件），
# 有了它，90% 的时间根本不用刷——知道今天没事，比读到 900 条垃圾有价值。

WEEK_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def calendar_today(now=None):
    """今天该看什么。status：done（已过时间点）/ pending（还没到）/ watch（窗口期）"""
    now = now or now_cst()
    d, hm = now.day, now.strftime("%H:%M")
    # 当月天数：先跳到下月 1 号，再回退一天（别写成一行，布尔运算优先级会坑）
    first_next = (now.replace(day=28) + timedelta(days=4)).replace(day=1)
    last_day = (first_next - timedelta(days=1)).day
    rows = []

    def add(time_s, what, src, kind="fixed"):
        rows.append({
            "time": time_s, "event": what, "src": src, "kind": kind,
            # 「全天」没有时间点可比，状态固定为 watch，别让页面显示「未到」
            "status": "watch" if time_s == "全天" else ("done" if hm >= time_s else "pending"),
        })

    if now.weekday() < 5:                                  # OMO 只在工作日
        add("09:20", "公开市场操作（逆回购 / MLF，量价）", "央行")
    if d == 9:
        add("09:30", "CPI / PPI 月度数据", "统计局")
    if 13 <= d <= 16:
        add("09:30", "金融统计数据（社融 / M2 / 信贷）", "央行", "window")
    if 15 <= d <= 18:
        add("10:00", "工业增加值 / 固投 / 社零 / 房地产", "统计局", "window")
    if 25 <= d <= 28:
        add("09:30", "工业企业利润", "统计局", "window")
    if d == last_day:
        add("09:30", "制造业 PMI", "统计局")
    if now.weekday() == 4:
        add("16:00", "证监会新闻发布会", "证监会")
    add("全天", "国常会 / 部委文件 / 降准降息（不定期）", "国务院 / 央行", "watch")
    return rows


# ---------------------------------------------------------------- CLI


def rescore(days=KEEP_DAYS, rconn=None, prefix=None, verbose=True):
    """给库里已有事件补 score（本次改造前入库的没有分数）。

    只改 score/why/sc/level，不动标题、时间和 tags —— 幂等，可以反复跑。
    judge 自己有 Redis 缓存，重跑不会重复花钱；要重判就先 `judge.py --clear`。
    """
    own = rconn is None
    if own:
        rconn, prefix = _redis()
    prefix = prefix or "tavern:"
    evs = recent(days, rconn=rconn, prefix=prefix, limit=MAX_EVENTS)
    items = [{"id": e["id"], "title": e["title"], "src": e["src"],
              "src_name": e.get("src_name"), "summary": (e.get("summary") or "")[:120]}
             for e in evs]
    scores = JD.score_batch(items, rconn=rconn, prefix=prefix, verbose=verbose)
    n, up = 0, 0
    for e in evs:
        a = scores.get(e["id"])
        if not a:
            continue
        s = int(a.get("score") or 0)
        if _hard(e["title"], e["src"]) and s < JD.FLOOR:
            s = JD.FLOOR
        elif _guard(e["title"], e["src"]) and s < JD.KEEP:
            s = JD.KEEP
        if s >= JD.TIER_TOP:
            up += 1
        e["score"], e["why"], e["sc"] = s, a.get("why") or "", a.get("sc") or ""
        if a.get("dir") and s >= JD.TIER_TOP:       # 同一把尺子：只给要闻存方向
            e["dir"] = a["dir"]
        e["level"] = "A" if JD.tier_of(s) >= 2 else "B"
        rconn.hset(_k(prefix, K_H), e["id"], json.dumps(e, ensure_ascii=False))
        n += 1
    if verbose:
        print("补分 %d / %d 条，其中要闻（>=%d）%d 条" % (n, len(evs), JD.TIER_TOP, up))
    return {"scored": n, "total": len(evs), "top": up}


def refresh_dir(days=KEEP_DAYS, rconn=None, prefix=None, verbose=True):
    """给库里 >=DIR_TOP 分的要闻补「多 / 空 / 中」，只改 dir 一个字段。

    为什么单独一趟：方向是后加的字段，之前入库的事件只有分数。重跑
    `--rescore` 会走缓存、拿不到方向；这里只问方向，不动分数，也不新增不删除。
    幂等 —— 已经判过的直接跳过，反复跑不花钱。
    """
    own = rconn is None
    if own:
        rconn, prefix = _redis()
    prefix = prefix or "tavern:"
    evs = recent(days, rconn=rconn, prefix=prefix, limit=MAX_EVENTS)
    need = [e for e in evs
            if int(e.get("score") or 0) >= JD.DIR_TOP and not e.get("dir")]
    if not need:
        if verbose:
            print("近 %d 天 >=%d 分的要闻都已有方向，无需补判" % (days, JD.DIR_TOP))
        return {"top": 0, "filled": 0}

    items = [{"id": e["id"], "title": e["title"], "src": e["src"],
              "src_name": e.get("src_name"),
              "summary": (e.get("summary") or "")[:120]} for e in need]
    got = JD.fill_dir(items, rconn=rconn, prefix=prefix, verbose=verbose)
    n = 0
    for e in need:
        d = got.get(e["id"])
        if not d:
            continue
        e["dir"] = d
        rconn.hset(_k(prefix, K_H), e["id"], json.dumps(e, ensure_ascii=False))
        n += 1
    if verbose:
        print("补方向 %d / %d 条（多 %d、空 %d、中 %d）" % (
            n, len(need),
            sum(1 for e in need if e.get("dir") == "b"),
            sum(1 for e in need if e.get("dir") == "r"),
            sum(1 for e in need if e.get("dir") == "f")))
    return {"top": len(need), "filled": n}


def fixurl(days=3, rconn=None, prefix=None, verbose=True):
    """只刷链接：重新抓东财，把库里已有事件的 url 换成单条详情页。

    不新增、不删除、不重新打分 —— 只改 url 一个字段。
    存量事件的 id 是 md5，反推不出 code，所以只能重新抓上游来对。
    """
    own = rconn is None
    if own:
        rconn, prefix = _redis()
    prefix = prefix or "tavern:"

    raws = fetch_em_history(days=days, verbose=verbose)
    by_id, by_title = {}, {}
    for raw in raws:
        url = raw.get("url") or ""
        if not url:
            continue
        by_id[_mk_id(raw["src"], raw.get("key") or raw["title"])] = url
        by_title.setdefault(raw["title"], url)

    # 扫全库而不是只扫 hit：东财同一条快讯会带不同 code 重复推送，
    # 库里的 code 不一定还在当前抓取窗口里，所以要按标题兜底。
    ids = rconn.zrange(_k(prefix, K_Z), 0, -1)
    vals = rconn.hmget(_k(prefix, K_H), ids) if ids else []
    seen = fixed = cleaned = 0
    for eid, val in zip(ids, vals):
        if not val:
            continue
        try:
            ev = json.loads(val)
        except Exception:                          # noqa: BLE001
            continue
        if ev.get("src") != "em":
            continue
        seen += 1
        old = ev.get("url") or ""
        new = by_id.get(eid) or by_title.get(ev.get("title") or "")
        if new and new != old:
            ev["url"] = new
            rconn.hset(_k(prefix, K_H), eid, json.dumps(ev, ensure_ascii=False))
            fixed += 1
            continue
        # 上游已经查不到这条（下架或改标题）：别留一个指向列表页的假链接。
        # 前端看到空 url 会渲染成不可点的纯文本 —— 比「点了跳首页」诚实。
        if not new and "kuaixun.eastmoney.com" in old:
            ev["url"] = ""
            rconn.hset(_k(prefix, K_H), eid, json.dumps(ev, ensure_ascii=False))
            cleaned += 1
    if verbose:
        print("扫描 %d 条，库内东财 %d 条，修正 %d 条，清掉无效链接 %d 条"
              % (len(raws), seen, fixed, cleaned))
    return {"ok": True, "scanned": len(raws), "found": seen,
            "fixed": fixed, "cleaned": cleaned}


def main():
    ap = argparse.ArgumentParser(description="宏观事件监控")
    ap.add_argument("--poll", action="store_true", help="抓一轮并入库（默认）")
    ap.add_argument("--probe", action="store_true", help="只抓不写，看解析结果")
    ap.add_argument("--only", default="", help="只跑某个源：pbc,nbs,csrc,em")
    ap.add_argument("--stats", action="store_true", help="看最近一次轮询结果")
    ap.add_argument("--list", nargs="?", const=20, type=int, metavar="N")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--calendar", action="store_true", help="今天该看什么")
    ap.add_argument("--backfill", nargs="?", const=2, type=int, metavar="DAYS",
                    help="按当前词表重扫过去 N 天的东财快讯并补进库（默认 2 天）")
    ap.add_argument("--rescore", nargs="?", const=KEEP_DAYS, type=int, metavar="DAYS",
                    help="给库里已有事件补 AI 分（默认全部保留期）")
    ap.add_argument("--fixurl", nargs="?", const=3, type=int, metavar="DAYS",
                    help="只刷存量事件的原文链接（东财旧数据指向列表页，默认 3 天）")
    ap.add_argument("--dir", nargs="?", const=KEEP_DAYS, type=int, metavar="DAYS",
                    help="给 >=80 分的要闻补「多/空/中」方向（默认全部保留期）")
    ap.add_argument("--date", default="", metavar="YYYY-MM-DD",
                    help="配合 --list：只看某一天")
    ap.add_argument("--min-score", type=int, default=0, metavar="N",
                    help="配合 --list：只看分数 >= N 的事件")
    args = ap.parse_args()

    only = [s.strip() for s in args.only.split(",") if s.strip()] or None

    if args.probe:
        raws, errs = fetch_all(only)
        print("抓到 %d 条原始条目" % len(raws))
        for s, e in errs:
            print("  ✗ %s: %s" % (SRC_NAME.get(s, s), e))
        sc = JD.score_batch([{
            "id": _mk_id(r["src"], r.get("key") or r["title"]),
            "title": r["title"], "src": r["src"],
            "src_name": SRC_NAME.get(r["src"], r["src"]),
            "summary": (r.get("summary") or "")[:120],
        } for r in raws], verbose=True) if raws else {}
        kept = 0
        for raw in raws:
            c = classify(raw["title"], raw["src"], raw.get("summary"), raw.get("stock_list"))
            a = sc.get(_mk_id(raw["src"], raw.get("key") or raw["title"])) or {}
            s = a.get("score")
            if not c and (s is None or s < JD.KEEP) and not _guard(raw["title"], raw["src"]):
                continue
            kept += 1
            level = (c[0] if c else "A") if s is None else (
                "A" if JD.tier_of(s) >= 2 else "B")
            print("  [%s|%3s] %s %-4s %s | %s" % (
                level, "-" if s is None else s, raw.get("ts", "")[:16],
                raw["src"], raw["title"][:52],
                (a.get("why") or (",".join(c[1]) if c else "") or "-")))
        print("入库 %d 条 / 丢弃 %d 条" % (kept, len(raws) - kept))
        return 0

    if args.stats:
        st = stat()
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0

    if args.list is not None:
        for g in by_day(args.days, rconn=None,
                        on_date=args.date or None, min_score=args.min_score):
            print("== %s" % g["date"])
            for ev in g["items"]:
                print("  [%s|%3s|t%d] %s %-6s %s" % (
                    ev["level"], ev.get("score", "-"), tier_of(ev), ev["ts"][11:16],
                    ev["src_name"], ev["title"][:58]))
        return 0

    if args.calendar:
        for r in calendar_today():
            print("  %-6s %-10s %-6s %s" % (r["time"], r["status"], r["src"], r["event"]))
        return 0

    if args.backfill:
        st = backfill(days=args.backfill)
        return 0 if st["ok"] else 1

    if args.rescore is not None:
        rescore(days=args.rescore)
        return 0

    if args.fixurl is not None:
        st = fixurl(days=args.fixurl or 3)
        return 0 if st["ok"] else 1

    if args.dir is not None:
        refresh_dir(days=args.dir or KEEP_DAYS)
        return 0

    st = poll(only=only)
    return 0 if st["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
