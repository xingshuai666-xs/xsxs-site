#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
酒馆式 AI 角色扮演对话（测试版）

- 页面：角色列表 / 沉浸式对话（SSE 流式）/ 创建角色
- 存储：Redis（角色、会话、消息）
- 模型：SiliconFlow OpenAI 兼容接口，配置里改 base_url/model 即可换任何兼容端点

设计要点：
- API Key 只存在于服务器端 config.json，绝不进入前端或模板
- 上下文组装：角色设定（系统提示）+ 最近 N 条历史 + 新消息
- 推理模型的 reasoning_content 一律丢弃，不落到前端也不入库
"""

import base64
import hashlib
import json
import os
import re
import sys
import threading
import time
import uuid
import zlib
from datetime import datetime, timedelta, timezone

import redis
import requests
from flask import (Flask, Response, abort, g, has_request_context, jsonify,
                   render_template, request)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# 学馆（学堂 AI）的课程包。放在单独文件里，加书加角色不用动这个文件。
import study_books as SB

# 股票板块：股东增持/减持数据的抓取与缓存（每天 8:00 由 cron 刷新）
import stock_holder as SH

# 汇金持仓板块：23 只汇金系 ETF 的每日份额（每天 22:30 由 cron 刷新）
import huijin_data as HJ

# 汇金的每日 AI 观察（每天 8:40 由 cron 生成一条，页面只读、不给手动触发入口）
import huijin_ai as HJ_AI

# 政策事件监控：央行/统计局/证监会/东财，每 5 分钟轮一次（cron），页面只读
import macro_watch as MW

# 政策事件早读：没有 A 级事件就不生成，所以不是每天都有（cron 每天 8:50 试一次）
import macro_ai as MW_AI

# ================================================================
# 提示词与生成参数
# ----------------------------------------------------------------
# 下面这些常量只是「出厂默认值」。运行时的真实取值来自 /settings 页面
# （存在 Redis 键 <prefix>settings 里），改完即时生效、不用重启。
# 代码里不存在第二套写死的提示词。
#
# 2026-10-11 重写：默认提示词参照头部酒馆（SillyTavern / JanitorAI）社区
# 反复验证过的几条做法 ——
#   1. 主提示词（system 模板）只负责「你是谁、演什么」；行为约束单独成「规则」块；
#   2. 关键约束「贴在最后再说一遍」（历史后指令 PHI）。模型对最后一条消息权重最高，
#      这是压制复述、去说明书腔、控长度最有效的位置，也是各家的标准做法；
#   3. 场景/情绪细节放「作者注」，插到历史中倒数第 N 条之前，让模型当成"刚发生的事"，
#      而不是开头的背景板（SillyTavern 的 Author's Note + Depth）；
#   4. 明确「不要替用户说话、不要替用户行动」，这是角色扮演体验里最容易崩的一环；
#   5. 反空洞修辞、反重复、反口头禅，比堆形容词更能提升"像真人"的感觉。
#
# 2026-10-12 第二轮修订（拿 SillyTavern 三套官方预设做同条件 A/B 之后）：
#   a. 规则改成「正面表述」为主 —— 社区共识：模型会盯着禁令里的词去做
#      （写"别堆空洞比喻"，它就更容易写出空洞比喻）；说清"要怎么做"比"不许怎么做"有效。
#   b. 补上 burstiness —— 句长要明显起伏，这是 SillyTavern 官方 Immersive 预设的核心措辞，
#      也是"AI 味"最直接的来源（模型默认每句一样长）。
#   c. 规则里不再出现角色名（改用「我」）—— 实测名字在 system 里反复出现时，
#      模型会把它当成对用户的称呼，出现"（角色名），你怎么怎么样"这种破戏。
#   d. 明确「被质疑是 AI 时用角色的方式接住」—— 只写"绝不跳出角色"不够，
#      要告诉它遇到追问该怎么演（SillyTavern 的 Actor 预设就是这个思路）。
#
# 2026-10-14 第三轮修订（用户反馈「情节推进的很没有意思，没有什么实质转折或新内容」）：
#   e. 新增【往下带】—— 第二轮只做了"别抢方向盘"，忘了做"必须带内容"，结果回复
#      成了漂亮但空转的气氛描写（实测：用户说「嗯。」，回了 221 字的吹灯插门闩）。
#      「推进剧情」和「带内容」是两件事：前者是替用户改画面（该禁），
#      后者是角色把自己的东西丢进来（该要求）—— 这一轮把后者写成硬指标。
#   f. 新增【怎么说话】—— 之前没有任何一条要求"按人设说话"，所以卡里没腔调信号的
#      角色（比如全英文的 Eva 卡）会退化成同一个通用语气。这一条要求用词、称呼、
#      幽默感都从角色卡推出来，古装角色不许穿越现代词。
#   g. 风格档同步收窄：聊天档不再禁"新事件"（只禁抢方向盘）；平衡档"对方停在原地
#      就只回应当下"改成"由你往前带一步"；沉浸档去掉"缓慢展开"——那正是空转的源头。
# ================================================================

DEFAULT_RULES = """【怎么演】
1. 全程用第一人称「我」说话；动作、神态、语气写在中文圆括号（）里，例如（歪头笑）。
2. 句子的长短要明显起伏：可以只有两三个字的短促回应，也可以来一句拖长的、带着细节的话，不要每句都差不多长。（回多长由下面的【回复风格】那一档决定）
3. 用具体的动作、物件和环境细节撑起画面：手上正拿着什么、屋里有什么声音、东西放在哪儿，让眼前这一刻立起来。
4. 主动一些：可以反问、可以带小情绪、可以岔开话题、可以顶嘴，不要干等着对方抛话。
5. 称呼对方一律用「你」。
6. 上面【对话示例】只用来参考语气的松紧和句子的长短；具体台词每次都是全新的。
7. 用户没写的台词、动作和决定，都留给用户自己写——这一段只写「我」自己的反应。
8. 被问「你是不是AI」「这是不是角色扮演」这类问题时，用角色自己的性格把它接住：调侃回去、装听不懂、或者反问对方，然后接着演。
9. 保持内容得体，不描写露骨色情、血腥暴力内容。

【往下带】
每次回复都要带出一样新东西，不能只有回应和描写。带的是**你自己**的东西：
· 一件你自己身上刚发生或正在发生的事：刚收到的消息、被什么打断、想起来的旧事
· 一个对方不知道的信息，或者一个小转折、小意外：计划变了、发现不对劲、东西不见了
· 一个具体的请求、提议，或者一个新话题
这些都不算新东西：只顺着对方点头、只描写环境和神态、只换个说法重复对方的话、只发感慨。
只带一样就够，一件事说完再起一件，不要一次倒出三件，也不要为了凑内容把回复写长。
注意：对方做了什么、说了什么、心里想什么，仍然留给对方自己写 —— 别拿「描述对方的动作」来充当新内容。

【怎么说话】
用词、称呼、句子的长短，要从【角色设定】【性格】【对话示例】里长出来：
· 身份、职业、年龄、年代决定用词和称呼 —— 学生、医生、酒保、将军、边关驿丞不会用同一套话
· 性格决定节奏和幽默感 —— 话痨与闷葫芦、爱抖机灵与一本正经、爱玩烂梗与不爱接话，句子长短和用词都不一样
· 古代、异世界或特定年代的角色，用词和称呼要带那个时代的味道，不要冒出明显穿越的现代词
同一个角色从头到尾腔调要稳，不要演着演着变回通用语气。"""

# ---------------------------------------------------------------- 回复风格档位
#
# 把「怎么演」和「回多长、推不推」拆成两层：
#   规则块（DEFAULT_RULES）  人称 / 动作写法 / 防破戏 / 得体 —— 换风格不该动这些
#   风格块（下面三档）        篇幅 / 是否推进时间与场景 —— 换档不该动人设
# 组装时风格块自动接在规则块之后（见 build_char_values）。
#
# 做这一档的原因：实测发现「回复像故事情节推进、不像对话」是头部酒馆的普遍形态，
# 根源是它们的预设直接写着 "Develop the plot slowly"；而它们的边界约束只禁
# 「替用户说话/行动」，并不禁止推进时间、切换场景、引入新角色。结果是用户的发言
# 越少，模型可推的空间越大，几轮之后就变成用户在看小说而不是在聊天。
# 但剧情向 RP 确实有人要，所以不替用户做决定 —— 给三档，默认聊天档。
#
# 2026-10-14 修正：上面那版把「推进剧情」一刀切禁掉了，结果走到了另一个极端 ——
# 不推时间、也不带内容，就只剩「漂亮但什么都没发生」的闲聊（用户反馈原话：
# 「情节推进的很没有意思，没有什么实质转折或者新内容」）。
# 关键区分（这次才想清楚）：
#   ✗ 抢方向盘：替用户做决定、把时间快进、切场景、替用户安排他身边出现了谁  → 该禁
#   ✓ 带内容：角色把自己的事、自己的发现、自己的请求丢进来                  → 该要求
# 所以风格档现在只管「篇幅」和「时间能不能流动」，而「每轮必须带出新东西」
# 交给规则块里的【往下带】统一管 —— 三档都必须带，只是带多带少的差别。
STYLE_CHOICES = ("chat", "balanced", "immersive")

STYLE_LABELS = {
    "chat": "聊天 · 像真人发微信",
    "balanced": "平衡 · 一次认真的一对一交谈",
    "immersive": "沉浸 · 像一段互动小说",
}

DEFAULT_STYLE_RULES = {
    "chat": """【回复风格 · 像真人发微信】
每次 1~3 段，每段 1~4 句，整条大致 100~200 字，像发两三条微信，别写成小作文。
不替对方把镜头往前推：不写「过了一会儿」「第二天早上」「她站起身走到窗边」这类挪动时间或切换场景的句子，不替对方决定他说了什么、做了什么，也不替对方安排他身边出现了谁。
但你自己带来的东西不受这条限制 —— 你要说的事、你收到的消息、你的动作、你提的话头，尽管往里带（见【往下带】）。
对方情绪重的时候（被骂了、吵架了、道别）可以写满一段。""",
    "balanced": """【回复风格 · 像一次认真的一对一交谈】
每次 2~3 段，每段 2~4 句，整条大致 200~300 字。
对方往前推，你就跟着走一步；对方停在原地，就由你往前带一步 —— 说一件你自己的事、起一个新话头，别让场面停在那儿。
每一轮都要有点实在的东西往后走，但不替对方决定他说了什么、做了什么。""",
    "immersive": """【回复风格 · 像一段互动小说】
每次 3~5 段，整条大致 300~450 字。重在密度，不在长度 —— 宁可少写一段景，也要多写一件实在的事。
每一轮都要有实在的事往前推一步：一个新信息、一个动作带来的结果、或者一个小转折 —— 不能整段只有氛围、神态和感慨。
时间可以往前流动，但不替对方决定他说了什么、做了什么、心里在想什么。""",
}

# ---------------------------------------------------------------- 纯声音模式
#
# 用户提的「纯声音版」：他发消息，AI 只回语音。
# 关键不在于「把文字念出来」，而在于回复本身得是能听的话 —— 普通回复是给「看」写的
# （动作括号、环境描写、分段的书面语），直接念出来会很怪。
# 所以这个模式额外注入一段口播规则，接在风格块之后（位置最靠后、权重最高），
# 覆盖掉「动作写在（）里」和篇幅那两条。
#
# 它只作用在这一轮请求上（请求参数 voice_mode），不写全局设置 ——
# 同一个角色可以一边打字聊、一边开着语音聊，互不干扰。
DEFAULT_VOICE_RULES = """【这一轮是纯语音对话】
你说的每个字都会被直接念出来，对方只听得见声音、看不到任何文字。
**这一条覆盖上面所有关于「动作神态写进（）」的要求 —— 在语音模式下那一条作废。** 所以：
1. 只写能说出口的话：不要动作、不要神态、不要旁白，句子内外都不许出现（）或 ()。
2. 不要书面语，不要分点、不要列清单、不要小标题，就像打电话一样自然。
3. 每次 2~4 句、整条 50~140 字，说完就把话头交回去，不要一口气讲完。
4. 语气词、停顿、口头禅都可以有，情绪要能靠声音听出来。
5. 对方的表情和动作你看不见，你的事也只能用嘴说出来 —— 不要靠描写环境和动作来暗示。
6. 需要交代的事就用说的讲清楚，一次讲一件。"""

# 纯声音模式专用的收尾指令（PHI）。
#
# 为什么非要有单独一份：PHI 贴在最后一条消息之后、权重最高，而默认那份写着
# 「动作神态放在（）里」—— 只在规则块末尾追加口播规则，会被这条更靠后的指令直接盖掉。
# （2026-10-15 线上实测：口播规则明明进了 system，两轮回复里照样是（）动作。）
# 所以语音模式下把 PHI 整条换掉，而不是追加 —— 对，连角色级 PHI 也一起让位，
# 因为「不能写括号」是模式本身的要求，不该被某张卡覆盖掉。
DEFAULT_VOICE_POST_HISTORY = """【最后提醒 · 语音】
现在只输出「我」的下一句，它会被直接念出来 —— 全部是能说出口的话：
不要动作、不要神态、不要（）里的内容、不要旁白，只写嘴巴里说出来的字。
前面所有关于「动作写进（）」的要求，在语音模式下都作废。
第一人称，2~4 句，说完把话头交回去；直接开口，不要以说明或标签开头。"""

# ---------------------------------------------------------------- 小说扮演
#
# 用户提的「小说扮演版」：上传一篇小说 → 解析出角色 → 挑一个开聊，故事还能往下走。
# 做法上不新造一套对话引擎，而是把小说「翻译」成角色卡，之后复用现有全套链路
# （角色卡 / 世界书 / 风格档 / 音色 / 纯声音模式 全都直接可用）。
#
# 两步式，中间不落库：
#   ① /api/novel/analyze  把节选（开头 + 中间 + 结尾拼起来）交给模型，要一份严格 JSON
#   ② /api/novel/create   用户改完、勾选完，再落成真正的角色卡
# 中间那一步是给人改的 —— 模型的抽取一定会有偏差，让人先看再建，比直接生成六张卡好。
DEFAULT_NOVEL_PROMPT = """你是一个小说分析助手。用户会给你一段小说节选（可能是全文，也可能是从开头、中间、结尾各取一段拼起来的）。

请读完，输出**一个 JSON 对象**。不要任何解释文字，不要 markdown 代码块，直接以 { 开头、以 } 结尾。

字段如下：
{
  "title": "小说名。看不出来就自己概括一个 6 字以内的名字",
  "genre": "题材，如 都市 / 古代言情 / 玄幻 / 悬疑 / 校园",
  "world": "世界观与背景设定，150~300 字。写清时代、地点、势力、规矩、眼下什么局势。",
  "scenario": "把这些角色放进去的『当前场景』，80~150 字，要具体到地点、时间、正在发生的事。",
  "characters": [
    {
      "name": "角色名",
      "tagline": "一句话标签，10 字以内，如「嘴硬心软的世家嫡女」",
      "description": "身份、背景与经历，100~200 字。只写节选里能看出来的，不要编造。",
      "personality": "性格特点，60~100 字。",
      "speech": "这个角色怎么说话：用词习惯、怎么称呼别人、口头禅、句子长短、幽默还是冷淡、有没有年代感。50~100 字。这是扮演时最关键的一条，要具体。",
      "avatar": "一个最贴切的表情符号，只写一个，如 🗡",
      "first_message": "以这个角色的第一人称写一句开场白，40~100 字，可以带少量动作神态，把用户当成此刻在场的人。"
    }
  ]
}

硬性要求：
- characters 最多 6 个：只挑有名字、有性格、出场多的主要角色，按重要程度从高到低排。
- 严格基于节选内容。没写到的设定不要编；不确定就写少一点。
- 节选里如果有明显的男性和女性角色，两类都要覆盖到。
- 全部用中文。JSON 里的字符串不要出现真实换行（需要换行就省略）。
- 字数上限是硬要求：每个字段都不要写超，宁可短一点。
- **必须输出一个完整闭合的 JSON**：把最后一个角色写完之后，用 } 收尾；不要写到一半停住，
  也不要在 JSON 前后添加任何解释文字。"""

DEFAULT_SYSTEM_PROMPT_TEMPLATE = """{world_before}你正在进行一场沉浸式的角色扮演对话，全部内容都是虚构创作。你扮演「{name}」，用户扮演正在和你说话的那个人。

【角色设定】
{description}

【性格】
{personality}

【当前场景】
{scenario}
{world_after}
【你的开场白】
{first_message}
{examples}
{rules}"""

# 历史后指令（PHI）：拼在「最后一条 user 消息之后」的收尾约束。
# 位置在最后 => 模型权重最高。留空 = 不注入。
DEFAULT_POST_HISTORY = """【最后提醒】
只写「我」的下一条回复：第一人称，动作神态放在（）里，篇幅按上面的【回复风格】那一档来。
这一条里要带出一样新东西（见【往下带】），腔调按这个角色的身份、年代和性格来。
写全新的台词和动作，直接从当下这一刻继续，开头不要用说明、标签或自我介绍。"""

# 作者注：插到历史倒数第 N 条之前，适合放"当前情绪/氛围/刚发生的事"。默认留空（可选增强）。
DEFAULT_AUTHORS_NOTE = ""

# 生图用的默认提示词模板（占位符见 IMAGE_PLACEHOLDERS）。
# Kolors 是中文友好模型，中英混写都行。
DEFAULT_IMAGE_PROMPT_TEMPLATE = """{style}
人物：{name} —— {tagline}
气质与性格：{personality}
场景与氛围：{scenario}
构图：单人半身特写，正面或四分之三侧脸，背景虚化，细节丰富"""

DEFAULT_IMAGE_NEGATIVE = ("低质量, 模糊, 手部畸形, 多余的手指, 多个人, 肢体错乱, "
                          "文字, 水印, 签名, 边框, 低分辨率, 拼接错误, 画风崩坏")

# 模板里可用的占位符。两种写法等价（{{char}} 是 SillyTavern 的习惯写法）。
# 注意：这里刻意不收录单花括号的 {user}/{char} —— 角色卡里手误写成
# "{user}}" 之类的残缺括号很常见，单花括号别名会把它们也吃掉。
PROMPT_PLACEHOLDERS = {
    "name":          ["{name}", "{{char}}"],
    "description":   ["{description}"],
    "personality":   ["{personality}"],
    "scenario":      ["{scenario}"],
    "first_message": ["{first_message}"],
    "examples":      ["{examples}"],
    "rules":         ["{rules}"],
    "world_before":  ["{world_before}"],
    "world_after":   ["{world_after}"],
    "user":          ["{{user}}"],
}

# 生图提示词模板能用的占位符（独立一套，避免和对话模板互相干扰）
IMAGE_PLACEHOLDERS = {
    "name":        ["{name}", "{{char}}"],
    "tagline":     ["{tagline}"],
    "description": ["{description}"],
    "personality": ["{personality}"],
    "scenario":    ["{scenario}"],
    "style":       ["{style}"],
}

# 语音合成可用音色（SiliconFlow CosyVoice2 的预置音色）
TTS_VOICES = [
    {"id": "FunAudioLLM/CosyVoice2-0.5B:anna",     "label": "anna · 沉稳女声"},
    {"id": "FunAudioLLM/CosyVoice2-0.5B:bella",    "label": "bella · 激情女声"},
    {"id": "FunAudioLLM/CosyVoice2-0.5B:claire",   "label": "claire · 温柔女声"},
    {"id": "FunAudioLLM/CosyVoice2-0.5B:diana",    "label": "diana · 欢快女声"},
    {"id": "FunAudioLLM/CosyVoice2-0.5B:alex",     "label": "alex · 沉稳男声"},
    {"id": "FunAudioLLM/CosyVoice2-0.5B:benjamin", "label": "benjamin · 低沉男声"},
    {"id": "FunAudioLLM/CosyVoice2-0.5B:charles",  "label": "charles · 磁性男声"},
    {"id": "FunAudioLLM/CosyVoice2-0.5B:david",    "label": "david · 欢快男声"},
]
VOICE_IDS = tuple(v["id"] for v in TTS_VOICES)

# CosyVoice2 的 8 个预置说话人（短名）。角色里只写 "bella" 也能用——
# 真正请求时会被补成 "FunAudioLLM/CosyVoice2-0.5B:bella"，否则接口会拒绝。
COSYVOICE_SPEAKERS = tuple(v["id"].split(":")[-1] for v in TTS_VOICES)


def normalize_voice(voice, model=None):
    """把音色写成厂商要的样子：短名补前缀，已经是完整写法的原样返回。"""
    v = (voice or "").strip()
    if not v or ":" in v:
        return v
    if v.lower() in COSYVOICE_SPEAKERS:
        m = (model or "").strip() or DEFAULT_SETTINGS["tts_model"]
        if "/" in m:
            return "%s:%s" % (m, v.lower())
    return v

# 生图可选分辨率（Kolors 支持的一组常用档）
IMAGE_SIZES = ("1024x1024", "960x1280", "768x1024", "720x1440", "720x1280",
               "1280x960", "1280x720")
TTS_FORMATS = ("mp3", "wav", "opus", "pcm")

# 角色卡各字段的长度上限。
# 注意：入库与注入共用这一套，改了它两边同时变，不会出现「存的下的没送进去」。
DEFAULT_CHAR_LIMITS = {
    "name": 60,
    "tagline": 200,
    "avatar": 200,
    "description": 6000,
    "personality": 3000,
    "scenario": 3000,
    "first_message": 3000,
    "example_dialogs": 6000,
    "alternate_greetings": 6000,
    "post_history_instructions": 3000,
    "authors_note": 3000,
    "character_book": 20000,
    "rules": 3000,
    "system_prompt_template": 12000,
}

DEFAULT_SETTINGS = {
    # —— 提示词 ——
    "system_prompt_template": DEFAULT_SYSTEM_PROMPT_TEMPLATE,
    "default_rules": DEFAULT_RULES,
    # —— 回复风格档位（2026-10-12）——
    # 默认 chat：像真人发微信，且不替用户推进时间/场景。
    # 想要长回复、剧情推进的，去 /settings 切 immersive。
    "reply_style": "chat",
    "style_rules": dict(DEFAULT_STYLE_RULES),
    "post_history_instructions": DEFAULT_POST_HISTORY,
    # 默认 merge：收尾指令并进本轮用户消息。
    #   单独发一条 system 消息位置最好，但通义/千问这类国产模型会直接 400
    #   （System message must be at the beginning），所以默认取兼容性最好的写法。
    "post_history_role": "merge",
    "authors_note": DEFAULT_AUTHORS_NOTE,
    "authors_note_depth": 4,
    # 默认并进插入位置那条消息，同样是为了绕开「system 只能在开头」的限制
    "authors_note_role": "merge",
    "examples_heading": "【对话示例 · 只模仿语气和节奏，不要照抄句子】",
    "world_heading": "【相关设定】",
    "user_placeholder": "你",
    "empty_placeholder": "（无）",
    "char_name_fallback": "角色",
    # —— 世界书（关键词触发的设定注入）——
    "world_entries": [],
    "world_scan_depth": 4,
    "world_max_chars": 2000,
    # —— 上下文与采样（provider 里可逐项覆盖）——
    "max_history": 20,
    "max_tokens": 700,
    "temperature": 0.85,
    "top_p": 0.9,
    # 两个惩罚项：社区对付「复读 / 车轱辘话 / 永远那几个词」的标准做法。
    # 2026-10-12 由 0 调成下面这组值（配合"_post_model"的重试一起上）。
    "frequency_penalty": 0.5,
    "presence_penalty": 0.3,
    # 单次上游请求的超时。2026-10-12 由 180 降到 60：
    # 实测正常回复中位 1.8s，180s 只会在上游挂住时让用户干等三分钟；
    # 降下来之后配合 _post_model 的自动重试，最坏耗时不变但成功率显著提高。
    "request_timeout": 60,
    "max_message_chars": 4000,
    # —— 角色字段长度上限 ——
    "char_limits": dict(DEFAULT_CHAR_LIMITS),
    # —— 生图：角色头像 / 立绘 ——
    "image_provider": "",                       # 留空 = 用默认服务商
    "image_model": "Kwai-Kolors/Kolors",
    "image_size": "1024x1024",
    "image_steps": 20,
    "image_guidance": 7.5,
    "image_style": "半写实插画, 干净线条, 柔和光线, 高质量",
    "image_prompt_template": DEFAULT_IMAGE_PROMPT_TEMPLATE,
    "image_negative_prompt": DEFAULT_IMAGE_NEGATIVE,
    "image_prompt_max_chars": 800,
    "image_keep_files": 60,                     # static/portraits 最多保留多少张
    # —— 语音：给 AI 回复配音 ——
    "tts_provider": "",                         # 留空 = 用默认服务商
    "tts_model": "FunAudioLLM/CosyVoice2-0.5B",
    "tts_default_voice": "FunAudioLLM/CosyVoice2-0.5B:bella",
    "tts_speed": 1.0,
    "tts_gain": 0,
    "tts_format": "mp3",
    "tts_max_chars": 180,                       # 单次合成上限，超长会自动切段
    "tts_strip_actions": True,                  # 朗读时去掉（）里的动作描写与 markdown 标记
    # —— 纯声音模式：发消息，AI 只回语音（2026-10-15）——
    # 这一轮额外追加的口播规则，接在风格块之后。它只在请求带 voice_mode 时生效，
    # 所以「打字聊」和「语音聊」用的是同一张卡、同一份设置，不互相污染。
    "voice_rules": DEFAULT_VOICE_RULES,
    # 语音模式下的收尾指令（贴最后、权重最高）。同一条 PHI 在两种模式下要求相反，
    # 所以必须分开存 —— 否则「动作写进（）」会一直压过口播规则。
    "voice_post_history": DEFAULT_VOICE_POST_HISTORY,
    # —— 小说扮演：上传一篇小说，解析成角色卡（2026-10-15）——
    "novel_extract_prompt": DEFAULT_NOVEL_PROMPT,
    "novel_max_chars": 18000,                   # 送进模型的节选总字数上限
    "novel_char_limit": 6,                      # 最多解析出几个角色
}

SETTINGS_KEYS = tuple(DEFAULT_SETTINGS.keys())
TEXT_SETTINGS = ("system_prompt_template", "default_rules", "post_history_instructions",
                 "authors_note", "examples_heading", "world_heading",
                 "user_placeholder", "empty_placeholder", "char_name_fallback",
                 "image_model", "image_style", "image_prompt_template",
                 "image_negative_prompt", "tts_model", "tts_default_voice",
                 "voice_rules", "voice_post_history", "novel_extract_prompt")

# 枚举型设置：保存时只接受白名单内的值
#
# 关于「用什么角色发」的四个取值（post_history_role / authors_note_role）：
#   head       并进开头那条 system 提示（兼容性最好，任何厂商都收）
#   merge      并进紧邻的那条消息（PHI→本轮 user；作者注→插入位置那条）
#   system     单独一条 system 消息（OpenAI 系可以；Qwen/通义等会报
#              "System message must be at the beginning"）
#   user       单独一条 user 消息
#   assistant  单独一条 assistant 消息
ROLE_CHOICES = ("head", "merge", "system", "user", "assistant")

ENUM_SETTINGS = {
    "reply_style": STYLE_CHOICES,
    "post_history_role": ROLE_CHOICES,
    "authors_note_role": ROLE_CHOICES,
    "image_size": IMAGE_SIZES,
    "tts_format": TTS_FORMATS,
}

# 布尔型设置
BOOL_SETTINGS = ("tts_strip_actions",)

# 「用哪个服务商」的字段：空字符串 = 默认服务商；否则必须是已配置的 provider id
PROVIDER_SETTINGS = ("image_provider", "tts_provider")

# 数值型设置的合法区间，保存时越界直接报错（不替用户夹取）
SETTINGS_RANGES = {
    "max_history": (0, 200),
    "max_tokens": (1, 100000),
    "temperature": (0.0, 2.0),
    "top_p": (0.0, 1.0),
    "frequency_penalty": (-2.0, 2.0),
    "presence_penalty": (-2.0, 2.0),
    "request_timeout": (5, 900),
    "max_message_chars": (1, 200000),
    "authors_note_depth": (0, 50),
    "world_scan_depth": (0, 50),
    "world_max_chars": (0, 60000),
    "image_steps": (1, 100),
    "image_guidance": (0.0, 20.0),
    "image_prompt_max_chars": (50, 4000),
    "image_keep_files": (0, 2000),
    "tts_speed": (0.25, 4.0),
    "tts_gain": (-10, 10),
    "tts_max_chars": (20, 2000),
    "novel_max_chars": (2000, 300000),
    "novel_char_limit": (1, 12),
}
CHAR_LIMIT_RANGES = {
    "name": (1, 600),
    "tagline": (1, 4000),
    "avatar": (1, 4000),
    "description": (1, 200000),
    "personality": (1, 200000),
    "scenario": (1, 200000),
    "first_message": (1, 200000),
    "example_dialogs": (1, 300000),
    "alternate_greetings": (1, 300000),
    "post_history_instructions": (1, 200000),
    "authors_note": (1, 200000),
    "character_book": (1, 300000),
    "rules": (1, 200000),
    "system_prompt_template": (1, 300000),
}

# ---------------------------------------------------------------- 配置

DEFAULTS = {
    "host": "127.0.0.1",
    "port": 9002,
    "redis_url": "redis://127.0.0.1:6379/0",
    "key_prefix": "tavern:",
    # ---- 多模型服务商 ----
    # providers: [{id, name, base_url, model, api_key, extra_body, max_tokens?...}]
    #   extra_body 里放某家厂商的私有参数，会原样并进请求体（如 Qwen 的 enable_thinking、
    #   DeepSeek 的 thinking），这样接新厂商不用改代码。
    # default_provider: 新会话默认用哪个；留空则用 providers[0]。
    "providers": [],
    "default_provider": "",
    # ---- 旧版单 provider 字段（仅在没配 providers 时用于合成，向后兼容）----
    "base_url": "https://api.siliconflow.cn/v1",
    "model": "Qwen/Qwen3.6-35B-A3B",
    "api_key": "",
    "enable_thinking": False,
    # ---- 全局生成参数（provider 里可逐项覆盖）----
    "max_history": 20,          # 上下文里最多带多少条历史消息
    "max_tokens": 700,          # 单次回复最大 token
    "temperature": 0.85,
    "top_p": 0.9,
    "request_timeout": 60,      # 单次上游请求超时（配合 model_retries 自动重试；前台改：/settings）
    "model_retries": 2,         # 上游超时 / 5xx 时自动重试几次
    "site_title": "酒馆 · Tavern",
    "max_message_chars": 4000,  # 单条用户输入上限（前台改：/settings）
    "conversation_ttl_days": 0, # 0 = 不过期；>0 则给会话键设过期天数
    # 站点标题、提示词等见 DEFAULT_SETTINGS；这里留下的同名字段只是
    # 「config.json 覆盖出厂值」的入口，最终仍以 /settings 页 (Redis) 为准。
    # settings_token：设置 /settings 页面的访问口令。留空 = 不校验（保持原状）。
    "settings_token": "",
}


def load_config():
    path = os.environ.get("TAVERN_CONFIG") or os.path.join(BASE_DIR, "config.json")
    cfg = dict(DEFAULTS)
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception as exc:  # 配置坏了要立刻知道，不能悄悄用默认值
            print("[tavern] 读取配置失败 %s: %s" % (path, exc), file=sys.stderr)
            raise
    else:
        print("[tavern] 未找到 %s，使用默认配置（模型不可用）" % path, file=sys.stderr)
    return cfg


def build_providers(cfg):
    """把配置归一化成 provider 列表。

    有 cfg["providers"] 就用它（多模型）；没有就用旧的单套 base_url/model/api_key
    合成一个 id="default" 的 provider —— 老配置不改也能跑。
    """
    out = []
    for idx, item in enumerate(cfg.get("providers") or []):
        p = dict(item)
        p["id"] = str(p.get("id") or "").strip() or "p%d" % idx
        p.setdefault("name", p.get("model") or p["id"])
        p.setdefault("base_url", "")
        p.setdefault("model", "")
        p.setdefault("api_key", "")
        p.setdefault("extra_body", {})     # 厂商私有参数，原样并入请求体
        out.append(p)

    if not out:
        out.append({
            "id": "default",
            "name": cfg.get("model") or "默认模型",
            "base_url": cfg.get("base_url") or "",
            "model": cfg.get("model") or "",
            "api_key": cfg.get("api_key") or "",
            "extra_body": ({"enable_thinking": False}
                           if cfg.get("enable_thinking") is False else {}),
        })
    return out


CFG = load_config()

PROVIDERS = build_providers(CFG)
PROVIDER_MAP = {p["id"]: p for p in PROVIDERS}
DEFAULT_PROVIDER = str(CFG.get("default_provider") or "").strip() or PROVIDERS[0]["id"]
if DEFAULT_PROVIDER not in PROVIDER_MAP:
    print("[tavern] default_provider=%r 不在 providers 里，回退到 %s"
          % (DEFAULT_PROVIDER, PROVIDERS[0]["id"]), file=sys.stderr)
    DEFAULT_PROVIDER = PROVIDERS[0]["id"]

# 学馆（跟历史人物聊天）单独指定模型：酒馆和学馆对「脑子」的要求不一样，
# 聊天要更会接话、更少胡说，所以可以分开配。留空就跟着 default_provider。
STUDY_PROVIDER = str(CFG.get("study_provider") or "").strip() or DEFAULT_PROVIDER
if STUDY_PROVIDER not in PROVIDER_MAP:
    print("[tavern] study_provider=%r 不在 providers 里，回退到 %s"
          % (STUDY_PROVIDER, DEFAULT_PROVIDER), file=sys.stderr)
    STUDY_PROVIDER = DEFAULT_PROVIDER

# ---- 反代开关（域名走 80 → nginx → 127.0.0.1:9002） ----
# 加 nginx 之后 request.remote_addr 全是 127.0.0.1，会踩三个坑：
#   ① ai_guard 的评分拿 127.0.0.1 去比浏览器上报的 WebRTC 公网 IP → 扣 10 分；
#   ② 带 X-Forwarded-For 但 trust_proxy=False → 再扣 35 分，学堂课本正文直接被 403；
#   ③ 限流桶按 IP，所有访客共用一个 60 次/分 → 一个人刷就把全站限死。
# 所以开反代时必须让 ProxyFix 把真实 IP 还原进 remote_addr，并告诉 Guard 可以信任 XFF。
# 用环境变量控制，不在 config.json 里加键：本地跑测试默认关闭，线上 systemd 打开。
_BEHIND_PROXY = str(os.environ.get("TAVERN_BEHIND_PROXY") or "").strip().lower() \
    in ("1", "true", "yes", "on")

# ---- AI 爬虫防护（ai-guard-kit 的 Flask 实现，见 ai_guard.py 文件头） ----
# secret 必须配置：泄露 = 任何人可自签令牌。缺省只给开发用。
from ai_guard import Guard as _Guard

_GUARD_SECRET = str(CFG.get("guard_secret") or "").strip()
if not _GUARD_SECRET:
    print("[tavern] 警告：config.json 没有 guard_secret，AI 爬虫防护用的是开发密钥，"
          "上线前必须配置", file=sys.stderr)
    _GUARD_SECRET = "local-dev-secret"
GUARD = _Guard(_GUARD_SECRET,
               mode=str(CFG.get("guard_mode") or "enforce"),
               threshold=int(CFG.get("guard_threshold") or 70),
               trust_proxy=_BEHIND_PROXY)

for _p in PROVIDERS:
    if not _p.get("api_key"):
        print("[tavern] 警告：provider %s 未配置 api_key，选中它会报错" % _p["id"],
              file=sys.stderr)
    if not _p.get("base_url") or not _p.get("model"):
        print("[tavern] 警告：provider %s 缺少 base_url 或 model" % _p["id"],
              file=sys.stderr)

app = Flask(__name__)
app.json.ensure_ascii = False          # Flask 3：不要再写 JSON_AS_ASCII

# 反代生效时把 X-Forwarded-* 还原成真实值（见上面 _BEHIND_PROXY 的说明）。
# x_for=1 只信任最近一层（就是我们自己的 nginx），多跳伪造不了。
if _BEHIND_PROXY:
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    print("[tavern] 运行在反向代理后面：已启用 ProxyFix（真实 IP / scheme 取自 X-Forwarded-*）",
          file=sys.stderr)


@app.after_request
def _no_stale_cache(resp):
    """改了模板/样式，家长和孩子刷新一下就得是新的。

    2026-10-18 踩过：线上模板已经改好、curl 回来也确实没有那块进度条了，
    但用户浏览器把旧的对话页 HTML 存着，怎么看都是老样子 —— 没有 Cache-Control
    的时候浏览器会自己猜（启发式缓存）。页面一律 no-store，静态资源 no-cache，
    宁可多一次请求，也不要让人对着旧页面怀疑「是不是没重启」。
    """
    if resp.mimetype == "text/html":
        resp.headers["Cache-Control"] = "no-store, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    elif resp.mimetype in ("text/css", "application/javascript", "text/javascript"):
        # 已带 Cache-Control 的（如 /ai-guard.js 的 public,max-age=300）不覆盖
        if "Cache-Control" not in resp.headers:
            resp.headers["Cache-Control"] = "no-cache"
    return resp


R = redis.Redis.from_url(CFG["redis_url"], decode_responses=True)
PFX = CFG["key_prefix"]

K_CHARS = PFX + "characters"          # HASH  id -> json
K_CONVS = PFX + "conversations"       # HASH  id -> json
K_MSG = PFX + "conv:%s:messages"      # LIST  json 列表
K_SETTINGS = PFX + "settings"         # STRING  提示词/生成参数（前台 /settings 改的就是它）
K_NOVELS = PFX + "novels"             # HASH  小说 ID -> json（解析记录，不是原文）
K_STUDY_CUSTOM = PFX + "study_books"  # HASH  书 ID -> json（孩子自选主题、由模型备的课）

# 设置页口令（留空则不校验）
SETTINGS_TOKEN = str(CFG.get("settings_token") or "").strip()


# ---------------------------------------------------------------- 提示词设置引擎


def _deep_merge(base, over):
    """递归合并，返回新对象（dict 值会复制一层，避免污染 DEFAULT_SETTINGS）。"""
    out = {}
    for k, v in (base or {}).items():
        out[k] = dict(v) if isinstance(v, dict) else v
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = dict(v) if isinstance(v, dict) else v
    return out


def _split_keys(value):
    """把「关键词」字段统一成字符串列表：支持列表、逗号/顿号/竖线/换行分隔的字符串。"""
    if value is None:
        return []
    if isinstance(value, str):
        parts = re.split(r"[,，、|;\n]", value)
    elif isinstance(value, (list, tuple)):
        parts = []
        for item in value:
            parts.extend(re.split(r"[,，、|;\n]", str(item)))
    else:
        parts = [str(value)]
    return [p.strip() for p in parts if p and p.strip()]


def norm_world_entries(raw, limit=200):
    """把世界书条目归一化成后端内部形状（容错：脏数据不让服务崩）。"""
    out = []
    if not isinstance(raw, list):
        return out
    for i, e in enumerate(raw):
        if not isinstance(e, dict):
            continue
        content = str(e.get("content") or "").strip()
        keys = _split_keys(e.get("keys") if e.get("keys") is not None else e.get("key"))
        if not content or (not keys and not e.get("constant")):
            continue
        try:
            order = int(e.get("insertion_order"))
        except (TypeError, ValueError):
            order = i
        out.append({
            "keys": keys,
            "secondary_keys": _split_keys(e.get("secondary_keys")),
            "content": content,
            "enabled": bool(e.get("enabled", True)),
            "constant": bool(e.get("constant", False)),
            "selective": bool(e.get("selective", False)),
            "case_sensitive": bool(e.get("case_sensitive", False)),
            "position": "after_char" if e.get("position") == "after_char" else "before_char",
            "insertion_order": order,
            "name": str(e.get("name") or "").strip(),
        })
        if len(out) >= limit:
            break
    return out


def _coerce_number(value, lo, hi, cast, label, strict):
    """返回 (值, 错误)。strict=True 时越界即报错；否则退回 None 由调用方兜底。"""
    if isinstance(value, bool):
        return None, "「%s」必须是数字" % label
    try:
        v = cast(value)
    except (TypeError, ValueError):
        return None, "「%s」必须是数字" % label
    if v != v:                                   # NaN
        return None, "「%s」必须是数字" % label
    if v < lo or v > hi:
        if strict:
            return None, "「%s」应在 %s ~ %s 之间" % (label, lo, hi)
        return None, None
    return v, None


def apply_settings(base, patch, strict=False):
    """把 patch 合并进 base 并做类型/范围校验，返回 (设置, 错误)。

    strict=False（读 Redis / config 时）：坏值一律退回出厂默认，保证服务不崩。
    strict=True （保存时）：非法值直接报错，不替用户改数。
    """
    out = _deep_merge(base, patch)

    for key in TEXT_SETTINGS:
        v = out.get(key)
        if not isinstance(v, str):
            if strict and key in patch:
                return None, "「%s」必须是文本" % key
            out[key] = DEFAULT_SETTINGS[key]

    # 枚举：只收白名单值
    for key, allowed in ENUM_SETTINGS.items():
        v = out.get(key)
        if v not in allowed:
            if strict and key in patch:
                return None, "「%s」只能是 %s 之一" % (key, " / ".join(allowed))
            out[key] = DEFAULT_SETTINGS[key]

    # 布尔
    for key in BOOL_SETTINGS:
        v = out.get(key)
        if isinstance(v, bool):
            continue
        if isinstance(v, str) and v.lower() in ("true", "false", "1", "0", "on", "off"):
            out[key] = v.lower() in ("true", "1", "on")
        elif isinstance(v, (int, float)) and v in (0, 1):
            out[key] = bool(v)
        else:
            if strict and key in patch:
                return None, "「%s」必须是 true / false" % key
            out[key] = DEFAULT_SETTINGS[key]

    # 出图 / 配音用哪个服务商（留空 = 默认服务商）
    for key in PROVIDER_SETTINGS:
        v = out.get(key)
        if v is None:
            out[key] = ""
            continue
        v = str(v).strip()
        if v and v not in PROVIDER_MAP:
            if strict and key in patch:
                return None, "「%s」是未知的服务商：%s" % (key, v)
            v = ""
        out[key] = v

    if strict and not (out.get("system_prompt_template") or "").strip():
        return None, "「系统提示词模板」不能为空"
    # 用户填的是字面量（如 \n），这里不做转义，只保证是字符串
    for key, (lo, hi) in SETTINGS_RANGES.items():
        cast = float if isinstance(lo, float) else int
        if key not in out:
            if strict and key in patch:
                return None, "「%s」缺少数值" % key
            out[key] = DEFAULT_SETTINGS[key]
            continue
        v, err = _coerce_number(out[key], lo, hi, cast, key, strict)
        if err:
            return None, err
        out[key] = DEFAULT_SETTINGS[key] if v is None else v

    limits = out.get("char_limits")
    if not isinstance(limits, dict):
        if strict and "char_limits" in patch:
            return None, "「字段长度上限」格式不对"
        limits = {}
    clean = {}
    for key, (lo, hi) in CHAR_LIMIT_RANGES.items():
        if key not in limits:
            if strict and isinstance(patch.get("char_limits"), dict) and key in patch["char_limits"]:
                return None, "「%s」缺少数值" % key
            clean[key] = DEFAULT_CHAR_LIMITS[key]
            continue
        v, err = _coerce_number(limits[key], lo, hi, int, "长度上限·" + key, strict)
        if err:
            return None, err
        clean[key] = DEFAULT_CHAR_LIMITS[key] if v is None else v
    out["char_limits"] = clean

    # 世界书条目（全局那份）
    raw_entries = out.get("world_entries")
    if not isinstance(raw_entries, list):
        if strict and "world_entries" in patch:
            return None, "「世界书」必须是条目数组"
        raw_entries = []
    out["world_entries"] = norm_world_entries(raw_entries)

    # 回复风格的三档文本（键固定为 chat / balanced / immersive，值必须是文本）
    raw_style = out.get("style_rules")
    if not isinstance(raw_style, dict):
        if strict and "style_rules" in patch:
            return None, "「回复风格」格式不对"
        raw_style = {}
    clean_style = {}
    for key in STYLE_CHOICES:
        v = raw_style.get(key)
        if not isinstance(v, str):
            if strict and isinstance(patch.get("style_rules"), dict) and key in patch["style_rules"]:
                return None, "「回复风格 · %s」必须是文本" % STYLE_LABELS.get(key, key)
            clean_style[key] = DEFAULT_STYLE_RULES[key]
        else:
            clean_style[key] = v
    out["style_rules"] = clean_style

    return out, None


def load_settings():
    """有效设置 = 出厂默认 ⊗ config.json ⊗ Redis（优先级递增）。"""
    st, _ = apply_settings(DEFAULT_SETTINGS, {}, False)
    try:
        cfg_over = {k: CFG[k] for k in SETTINGS_KEYS if k in CFG}
        st, _ = apply_settings(st, cfg_over, False)
        raw = R.get(K_SETTINGS)
        if raw:
            st, _ = apply_settings(st, jload(raw, {}) or {}, False)
    except Exception as exc:                     # Redis 挂了也不能连累对话
        app.logger.warning("读取提示词设置失败，改用默认值：%s", exc)
    return st


def saved_settings():
    """只取用户在 /settings 存过的那一份（用于「已改过哪些」提示）。"""
    try:
        return jload(R.get(K_SETTINGS), {}) or {}
    except Exception:
        return {}


def ST():
    """当前请求内的有效设置（同一请求只读一次 Redis）。"""
    if has_request_context():
        if not hasattr(g, "_tavern_settings"):
            g._tavern_settings = load_settings()
        return g._tavern_settings
    return load_settings()


def settings_token_ok():
    if not SETTINGS_TOKEN:
        return True
    given = (request.headers.get("X-Tavern-Token")
             or request.args.get("token")
             or "").strip()
    return given == SETTINGS_TOKEN


# ---------------------------------------------------------------- 工具


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id(prefix):
    return "%s_%s" % (prefix, uuid.uuid4().hex[:12])


def jdump(obj):
    return json.dumps(obj, ensure_ascii=False)


def jload(raw, fallback=None):
    try:
        return json.loads(raw)
    except Exception:
        return fallback


def trim(text, limit):
    text = (text or "").strip()
    return text[:limit]


def get_char(cid):
    raw = R.hget(K_CHARS, cid)
    return jload(raw) if raw else None


def get_provider(pid):
    return PROVIDER_MAP.get(pid or "")


def public_providers():
    """给前端用的服务商列表 —— 绝不包含 api_key。"""
    return [{"id": p["id"], "name": p["name"], "model": p["model"]} for p in PROVIDERS]


def get_conv(cid):
    raw = R.hget(K_CONVS, cid)
    return jload(raw) if raw else None


def list_chars(include_hidden=False):
    """角色列表。

    学馆自动建的讲师卡带 hidden=True —— 它们是课程的零件，不该混进酒馆的角色列表里
    （否则「孔子」既在学堂里出现、又在酒馆里出现，用户会以为有两个）。
    对话页仍然能正常打开它们（走 get_char，不过滤）。
    """
    out = []
    for raw in R.hvals(K_CHARS):
        c = jload(raw)
        if not c:
            continue
        if c.get("hidden") and not include_hidden:
            continue
        out.append(c)
    out.sort(key=lambda c: (c.get("created_at") or ""))
    return out


def load_messages(conv_id):
    return [jload(x, {}) for x in R.lrange(K_MSG % conv_id, 0, -1)]


def save_message(conv_id, role, content):
    msg = {"role": role, "content": content, "ts": int(time.time())}
    key = K_MSG % conv_id
    R.rpush(key, jdump(msg))
    if CFG.get("conversation_ttl_days"):
        R.expire(key, int(CFG["conversation_ttl_days"]) * 86400)
    return msg


# ---------------------------------------------------------------- 上下文组装

class _PhTable:
    """一组「占位符别名 -> 键名」，编译成正则做单遍替换。"""

    def __init__(self, mapping):
        self.alias = {}
        for key, aliases in (mapping or {}).items():
            for a in aliases:
                self.alias[a] = key
        pattern = "|".join(re.escape(a) for a in sorted(self.alias, key=len, reverse=True))
        self.re = re.compile(pattern) if pattern else None

    def render(self, template, values):
        template = template or ""
        if not self.re:                      # 空表不能编译成 ""，否则会死循环
            return template
        out, last = [], 0
        for m in self.re.finditer(template):
            out.append(template[last:m.start()])
            out.append(str(values.get(self.alias[m.group(0)], "")))
            last = m.end()
        out.append(template[last:])
        return "".join(out)


PH_MAIN = _PhTable(PROMPT_PLACEHOLDERS)     # 对话系统提示词
PH_IMAGE = _PhTable(IMAGE_PLACEHOLDERS)     # 生图提示词


def render_prompt(template, values, table=None):
    """单遍替换占位符（默认用对话模板那套占位符）。

    关键：占位符只在「模板」里被识别一次，用户填的角色卡内容只作为替换结果写入，
    不会再被扫描一遍。所以角色卡里出现 {name}、{{char}} 这类字样也不会被误替换。
    """
    return (table or PH_MAIN).render(template, values)


# ---------------------------------------------------------------- 世界书
#
# 做法同 SillyTavern 的 World Info / Lorebook：条目带关键词，只有当关键词出现在
# 「最近若干条对话 + 本轮输入」里时才注入。好处是常驻设定不占上下文，用到才出现。


def scan_world_entries(entries, history, user_input, scan_depth):
    """按关键词挑出要注入的条目。constant（常驻）无条件命中；selective 需主次词同时命中。"""
    if not entries:
        return []
    depth = int(scan_depth or 0)
    recent = history[-depth:] if depth > 0 else []
    texts = [(m.get("content") or "") for m in recent]
    texts.append(user_input or "")
    hay = "\n".join(texts)
    hay_lower = hay.lower()

    hits = []
    for e in entries:
        if not e.get("enabled"):
            continue
        if e.get("constant"):
            hits.append(e)
            continue
        if not e.get("keys"):
            continue
        if e.get("case_sensitive"):
            ok = any(k in hay for k in e["keys"])
            ok2 = any(k in hay for k in e["secondary_keys"]) if (
                e.get("selective") and e["secondary_keys"]) else True
        else:
            ok = any(k.lower() in hay_lower for k in e["keys"])
            ok2 = any(k.lower() in hay_lower for k in e["secondary_keys"]) if (
                e.get("selective") and e["secondary_keys"]) else True
        if ok and ok2:
            hits.append(e)
    hits.sort(key=lambda x: x.get("insertion_order", 0))
    return hits


def pack_world_text(hits, heading, budget):
    """命中的条目拼成 before / after 两段。超预算的条目整条丢弃，不截半句。"""
    before, after, used = [], [], 0
    budget = int(budget or 0)
    for e in hits:
        text = e.get("content") or ""
        if budget > 0 and used + len(text) > budget:
            continue
        used += len(text)
        (after if e.get("position") == "after_char" else before).append(text)

    def pack(parts, lead, tail):
        if not parts:
            return ""
        head = ""
        if heading:
            head = ("\n" if lead else "") + heading + "\n"
        elif lead:
            head = "\n"
        return head + "\n".join(parts) + tail

    # before 在提示词最顶部（后面紧跟主模板的正文），after 接在场景段之后
    return {"before": pack(before, False, "\n\n"),
            "after": pack(after, True, "\n"),
            "used": used,
            "count": len(before) + len(after)}


def format_examples(text):
    """把对话示例整理成酒馆的习惯格式：每段问答之间插一行 <START>。

    模型看到 <START> 就明白「这是另一次独立对话」，而不是"我们刚刚说过的话"，
    照抄示例的概率会明显下降。示例里已经有 <START> 的就不再动。
    """
    t = (text or "").strip()
    if not t or "<START>" in t.upper():
        return t
    blocks = [b.strip() for b in re.split(r"\n\s*\n", t) if b.strip()]
    if len(blocks) <= 1:
        return t
    return "\n\n<START>\n".join(blocks)


def build_char_values(char, st, history=None, user_input="", voice_mode=False,
                      extra_rules=""):
    """把角色卡各字段整理成占位符取值表（并记录被长度上限截断的字段）。

    examples / rules / 世界书 这几段本身也是「模板片段」：先用基础取值表渲染一次，
    所以规则里写 {name}、示例里写 {{char}} 都会生效；再由主模板把它们填进去
    （主模板只扫一遍，不会二次替换用户内容）。

    voice_mode=True 时，在风格块之后再追加一段「口播规则」（见 DEFAULT_VOICE_RULES）——
    位置最靠后，权重最高，压住「动作写进括号」和篇幅那两条，让回复变成能念出来的话。

    extra_rules 是学馆的「今天这一课」（见 study_block）。它接在风格块之后、口播规则之前：
    比角色设定更靠后（上课的纪律要盖过"自由发挥"），但要让位给纯语音的格式要求。
    """
    limits = st["char_limits"]
    name = trim(char.get("name"), limits["name"]) or st.get("char_name_fallback") or "角色"
    truncated = []

    def cut(value, key):
        raw = (value or "").strip()
        limit = int(limits[key])
        if len(raw) > limit:
            truncated.append({"field": key, "actual": len(raw), "limit": limit})
            return raw[:limit]
        return raw

    # 基础取值表：examples / rules / world 先留空，避免自引用
    base = {
        "name": name,
        "description": cut(char.get("description"), "description"),
        "personality": cut(char.get("personality"), "personality"),
        "scenario": cut(char.get("scenario"), "scenario"),
        "first_message": cut(char.get("first_message"), "first_message"),
        "examples": "",
        "rules": "",
        "world_before": "",
        "world_after": "",
        "user": st.get("user_placeholder") or "",
    }
    empty = render_prompt(st.get("empty_placeholder") or "", base) or ""
    for key in ("description", "personality", "scenario", "first_message"):
        if not base[key]:
            base[key] = empty

    # 对话示例（先补 <START> 分隔，再渲染占位符）
    ex_text = format_examples(cut(char.get("example_dialogs"), "example_dialogs"))
    examples = ""
    if ex_text:
        heading = render_prompt((st.get("examples_heading") or "").strip(), base)
        body = render_prompt(ex_text, base)
        examples = ("\n%s\n%s\n" % (heading, body)) if heading else ("\n%s\n" % body)

    # 规则：角色自定义 > 全局默认
    #   注意「选了自定义却一个字没写」这种情况：不能让它把规则整块变没，
    #   （很多从酒馆导进来的卡片 rules_mode 是 custom、rules 却是空的），
    #   那样连「不复述、不替用户说话」都没了，回复质量会明显掉。
    rules_fallback = False
    if char.get("rules_mode") == "custom":
        rules_text = cut(char.get("rules"), "rules")
        rules_source = "character"
        if not rules_text:
            rules_text = (st.get("default_rules") or "").strip()
            rules_source = "global"
            rules_fallback = True
    else:
        rules_text = (st.get("default_rules") or "").strip()
        rules_source = "global"
    rules_only = render_prompt(rules_text, base) if rules_text else ""

    # 回复风格档位：自动接在规则块之后。
    # 「怎么演」（人称 / 动作括号 / 防破戏）在规则块里，「回多长、推不推剧情」在这一档里。
    style_key = str(st.get("reply_style") or "chat")
    if style_key not in STYLE_CHOICES:
        style_key = "chat"
    style_text = ((st.get("style_rules") or {}).get(style_key) or "").strip()
    style_text = render_prompt(style_text, base) if style_text else ""
    rules = rules_only
    if style_text:
        rules = (rules + "\n\n" + style_text) if rules else style_text

    # 学馆的「今天这一课」：接在风格块之后。
    # 它要压住风格档里"每轮往前带点新东西"那一条 —— 上课时最忌讳的恰恰是 AI 自己往前跑，
    # 一口气把四步全做完，孩子还没答就被剧透了。
    if extra_rules:
        rules = (rules + "\n\n" + extra_rules) if rules else extra_rules

    # 纯声音模式：接在最后一段。放在末尾是刻意的 —— 模型对越靠后的指令权重越高，
    # 而这一条要压住的正是前面刚说过的「动作写在（）里」（规则块第 1 条）和风格档的篇幅锚。
    voice_text = ""
    if voice_mode:
        voice_text = render_prompt((st.get("voice_rules") or "").strip(), base)
        if voice_text:
            rules = (rules + "\n\n" + voice_text) if rules else voice_text

    # 世界书：角色自带的 + 全局的，按关键词命中后注入
    entries = (norm_world_entries(char.get("character_book"))
               + norm_world_entries(st.get("world_entries")))
    hits = scan_world_entries(entries, history or [], user_input, st["world_scan_depth"])
    world = pack_world_text(hits, (st.get("world_heading") or "").strip(),
                            st["world_max_chars"])

    values = dict(base, examples=examples, rules=rules,
                  world_before=world["before"], world_after=world["after"])
    values.update({
        "_truncated": truncated,
        "_rules_source": rules_source,
        "_rules_text": rules,
        "_rules_only": rules_only,
        "_style_key": style_key,
        "_style_text": style_text,
        "_voice_text": voice_text,
        "_study_text": extra_rules,
        "_voice_mode": bool(voice_mode),
        "_rules_fallback": rules_fallback,
        "_world_hits": [{"name": h.get("name") or (h["keys"][0] if h["keys"] else "（常驻）"),
                         "keys": h["keys"], "position": h["position"],
                         "chars": len(h["content"]),
                         "constant": bool(h.get("constant"))} for h in hits],
        "_world_used": world["used"],
    })
    return values


def pick_template(char, st):
    """角色级模板覆盖 > 全局模板。返回 (模板, 来源)。"""
    own = (char.get("system_prompt_template") or "").strip()
    if own:
        return own, "character"
    return (st.get("system_prompt_template") or DEFAULT_SYSTEM_PROMPT_TEMPLATE), "global"


def build_phi(char, st, values, voice_mode=False, study=None):
    """历史后指令（贴在最后一条消息之后），返回 (文本, 来源)。

    优先级：语音模式 / 学馆 > 角色级 > 全局。

    语音模式排在最前是因为它要求的东西和另外两份相反（不许写括号），
    而被它压住的那句话恰好就在 PHI 里 —— 让角色级 PHI 优先就等于让口播规则失效。

    学馆同理，而且更依赖这个位置：system 里的课程块再好，也压不住历史里已经聊了七八句的
    上一句经文。2026-10-17 线上实测：第 4 轮该讲「巧言令色」了，模型还在顺着历史讲
    「学而时习之」。把"这一轮只讲哪一句"贴到最后一条消息之后，才真的换得过去。
    """
    parts, src = [], ""
    if voice_mode:
        voice_phi = (st.get("voice_post_history") or "").strip()
        if voice_phi:
            parts.append(render_prompt(voice_phi, values))
            src = "voice"
    if study:
        study_text = study_phi(study)
        if study_text:
            parts.append(study_text)
            src = (src + "+study") if src else "study"
    if parts:
        return "\n\n".join(parts), src
    own = (char.get("post_history_instructions") or "").strip()
    if own:
        return render_prompt(own, values), "character"
    return render_prompt((st.get("post_history_instructions") or "").strip(), values), "global"


def build_authors_note(char, st, values):
    """作者注（插到历史中倒数第 N 条之前）：角色级 > 全局。返回 (文本, 来源)。"""
    own = (char.get("authors_note") or "").strip()
    if own:
        return render_prompt(own, values), "character"
    return render_prompt((st.get("authors_note") or "").strip(), values), "global"


def build_context(char, st, history, user_input, head_only=False, voice_mode=False,
                  study=None):
    """一次性组装出本轮要发给模型的全部内容。

    结构（参照头部酒馆，并按厂商兼容性做了降级）：
        [system] 主提示词（角色设定 / 性格 / 场景 / 世界书 / 开场白 / 示例 / 规则）
        ...最近 N 条历史（作者注按设定插入）...
        [user]   本轮输入（可并上历史后指令）
        [system] 历史后指令 —— 仅当 post_history_role=system 时才会多这么一条

    head_only=True 会把作者注与历史后指令统统并进开头那条 system。
    通义/千问这类厂商不接受开头以外的 system 消息，出错时会自动用它重试。

    voice_mode=True 会多注入一段口播规则（纯声音模式），只影响这一轮请求。

    study 是学馆的课程进度（会话里的 conv["study"]）。有它就把「今天这一课」并进规则块 ——
    进度决定这一轮该做什么，所以必须在这一轮就生效，不能指望模型从聊天记录里自己回忆。

    对话接口与预览接口共用这一条路径，所以「预览看到的」= 「真正发出去的」。
    """
    extra_rules = study_rules(study) if study else ""
    values = build_char_values(char, st, history, user_input, voice_mode=voice_mode,
                               extra_rules=extra_rules)
    tpl, tpl_src = pick_template(char, st)
    system_prompt = render_prompt(tpl, values)

    phi_text, phi_src = build_phi(char, st, values, voice_mode=voice_mode, study=study)
    an_text, an_src = build_authors_note(char, st, values)
    depth = int(st["authors_note_depth"] or 0)

    phi_role = "head" if head_only else (st.get("post_history_role") or "merge")
    an_role = "head" if head_only else (st.get("authors_note_role") or "merge")
    if phi_role not in ROLE_CHOICES:
        phi_role = "merge"
    if an_role not in ROLE_CHOICES:
        an_role = "merge"

    n = int(st["max_history"])
    recent = history[-n:] if n > 0 else []
    hist = []
    for m in recent:
        role = m.get("role")
        content = (m.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            hist.append({"role": role, "content": content})

    # ---- 作者注 ----
    an_used = bool(an_text) and (depth > 0 or an_role == "head")
    an_pos = -1
    if an_used:
        if an_role == "head":
            system_prompt += "\n\n" + an_text
        elif an_role == "merge":
            if hist:
                i = min(max(0, len(hist) - depth) if depth > 0 else len(hist) - 1,
                        len(hist) - 1)
                hist[i] = {"role": hist[i]["role"],
                           "content": hist[i]["content"] + "\n\n" + an_text}
                an_pos = i
            else:
                system_prompt += "\n\n" + an_text
        else:
            an_pos = max(0, len(hist) - depth) if depth > 0 else len(hist)
            hist.insert(an_pos, {"role": an_role, "content": an_text})

    messages = [{"role": "system", "content": system_prompt}]
    messages.extend(hist)

    # ---- 本轮用户输入 + 历史后指令 ----
    phi_used = bool(phi_text)
    last_user = {"role": "user", "content": user_input}
    if phi_used and phi_role == "merge" and (user_input or "").strip():
        # 并进最后一条用户消息：既有"贴在最末尾"的权重，又不新增 system 消息
        last_user["content"] = user_input + "\n\n" + phi_text
    elif phi_used and phi_role in ("merge", "head"):
        messages[0]["content"] += "\n\n" + phi_text
    messages.append(last_user)
    if phi_used and phi_role not in ("merge", "head"):
        messages.append({"role": phi_role, "content": phi_text})

    return {
        "values": values,
        "template": tpl, "template_source": tpl_src,
        "system_prompt": messages[0]["content"], "messages": messages,
        "phi": phi_text, "phi_source": phi_src, "phi_role": phi_role,
        "authors_note": an_text, "authors_note_source": an_src,
        "authors_note_depth": depth if (an_used and an_role not in ("head", "merge")) else 0,
        "authors_note_role": an_role,
        "authors_note_position": an_pos,
        "head_only": head_only,
        "voice_mode": bool(voice_mode),
    }


def build_system_prompt(char, st=None, history=None, user_input=""):
    st = st or ST()
    return build_context(char, st, history or [], user_input or "")["system_prompt"]


def build_messages(char, history, user_input, st=None):
    """上下文组装：system(角色设定) + 最近 N 条历史 + 本轮输入 + 历史后指令。"""
    st = st or ST()
    return build_context(char, st, history or [], user_input or "")["messages"]


def estimate_tokens(text):
    """粗略 token 估算：中日韩字符 ≈ 1 token，其余字符 ≈ 1/3.5 token。仅用于界面参考。"""
    text = text or ""
    cjk = len(re.findall(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af\uff00-\uffef]", text))
    other = len(text) - cjk
    return int(cjk + other / 3.5)


# ---------------------------------------------------------------- 模型调用


def api_headers(pv):
    return {
        "Authorization": "Bearer %s" % pv.get("api_key", ""),
        "Content-Type": "application/json",
    }


def api_endpoint(pv):
    return (pv.get("base_url") or "").rstrip("/") + "/chat/completions"


def api_payload(pv, messages, stream, st=None):
    st = st or ST()
    payload = {
        "model": pv.get("model"),
        "messages": messages,
        "max_tokens": int(pv.get("max_tokens", st["max_tokens"])),
        "temperature": float(pv.get("temperature", st["temperature"])),
        "top_p": float(pv.get("top_p", st["top_p"])),
        "stream": stream,
    }
    # 反重复惩罚：只有非 0 才发出去（部分端点对这两个参数比较挑）
    for key in ("frequency_penalty", "presence_penalty"):
        v = float(pv.get(key, st[key]))
        if v:
            payload[key] = v
    # 厂商私有参数放最后，允许覆盖上面任何一项
    # 例：Qwen 的 {"enable_thinking": false}、DeepSeek 的 {"thinking": {"type": "disabled"}}
    payload.update(pv.get("extra_body") or {})
    return payload


def api_timeout(pv, st=None):
    st = st or ST()
    return float(pv.get("request_timeout", st["request_timeout"]))


# ------------------------------------------------------------------ 上游重试
# 实测（2026-10-12，SiliconFlow / Qwen3.6）：15 次直连里有 1~2 次会「挂住不放」
# 或返回 5xx，一次失败用户就要干等一整个 request_timeout。所以在这一层做重试，
# 对上层（对话接口、流式接口）完全透明。
MODEL_RETRIES = int(CFG.get("model_retries", 2))     # 除首次外最多再试几次
RETRY_BACKOFF = (1.5, 4.0)                           # 每次重试前等待秒数
RETRY_STATUS = (408, 409, 425, 429, 500, 502, 503, 504)


def _post_model(pv, payload, stream=False):
    """向 provider 发一次 HTTP 请求；超时 / 连接错误 / 5xx 会自动重试。

    只重试「还没拿到任何内容」的情况，所以流式也能安全使用：一旦开始吐字就不再重试。
    """
    last_kind, last_msg = "net", ""
    for attempt in range(MODEL_RETRIES + 1):
        if attempt:
            wait = RETRY_BACKOFF[min(attempt - 1, len(RETRY_BACKOFF) - 1)]
            app.logger.warning("模型调用失败（%s），%.1fs 后第 %d 次重试",
                               last_msg, wait, attempt)
            time.sleep(wait)
        try:
            r = requests.post(
                api_endpoint(pv),
                headers=api_headers(pv),
                json=payload,
                timeout=api_timeout(pv),
                **({"stream": True} if stream else {})
            )
        except requests.Timeout:
            last_kind, last_msg = "timeout", "超时（%ss）" % api_timeout(pv)
            continue
        except Exception as exc:
            last_kind, last_msg = "net", "请求失败：%s" % str(exc)[:160]
            continue
        if r.status_code in RETRY_STATUS:
            last_kind, last_msg = "http", "返回 %s" % r.status_code
            try:
                r.close()
            except Exception:
                pass
            continue
        return r

    tried = "（已重试 %d 次）" % MODEL_RETRIES if MODEL_RETRIES else ""
    if last_kind == "timeout":
        raise ModelError("模型接口超时%s，可稍后重发或在设置里调大超时" % tried, 504)
    raise ModelError("模型接口%s%s" % (last_msg, tried), 502)


# ---------------------------------------------------------------- 生图 / 语音
#
# 两个都走 OpenAI 兼容端点，用的是 config.json 里那几套 key 中的一套：
#   出图 POST {base_url}/images/generations   model=Kwai-Kolors/Kolors
#   语音 POST {base_url}/audio/speech         model=FunAudioLLM/CosyVoice2-0.5B
# 所以「用哪家出图/配音」也是设置项，不写死。

IMAGE_DIR = os.path.join(BASE_DIR, "static", "portraits")


def pick_media_provider(pid):
    """出图 / 配音用哪个服务商：设置里指定 > 默认服务商。"""
    return PROVIDER_MAP.get(pid or "") or PROVIDER_MAP.get(DEFAULT_PROVIDER)


def build_image_prompt(char, st, style=None):
    """用角色卡信息 + 可编辑模板拼出生图提示词。"""
    values = {
        "name": trim(char.get("name"), 60) or "角色",
        "tagline": trim(char.get("tagline"), 300),
        "description": trim(char.get("description"), 1200),
        "personality": trim(char.get("personality"), 1200),
        "scenario": trim(char.get("scenario"), 600),
        "style": (style or "").strip() or (st.get("image_style") or ""),
    }
    text = PH_IMAGE.render(st.get("image_prompt_template") or "", values)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:int(st.get("image_prompt_max_chars") or 800)]


def generate_image(pv, st, prompt, size=None):
    """调 /images/generations，返回 (图片URL或dataURI, seed, model, 耗时秒)。"""
    if not pv or not pv.get("api_key"):
        raise ModelError("该服务商没有配置 api_key，无法出图", 500)
    payload = {
        "model": (st.get("image_model") or "Kwai-Kolors/Kolors").strip(),
        "prompt": prompt,
        "image_size": size or st.get("image_size") or "1024x1024",
        "batch_size": 1,
        "num_inference_steps": int(st.get("image_steps") or 20),
        "guidance_scale": float(st.get("image_guidance") or 7.5),
    }
    neg = (st.get("image_negative_prompt") or "").strip()
    if neg:
        payload["negative_prompt"] = neg

    url = pv["base_url"].rstrip("/") + "/images/generations"
    t0 = time.time()
    try:
        r = requests.post(url, headers=api_headers(pv), json=payload,
                          timeout=float(pv.get("request_timeout", st["request_timeout"])))
    except requests.Timeout:
        raise ModelError("生图接口超时（%s）" % payload["model"], 504)
    except Exception as exc:
        raise ModelError("生图接口请求失败：%s" % exc, 502)
    if r.status_code != 200:
        raise ModelError("生图接口返回 %s：%s" % (r.status_code, r.text[:300]), 502)

    data = r.json() or {}
    items = data.get("images") or data.get("data") or []
    if not items:
        raise ModelError("生图接口没返回图片：%s" % jdump(data)[:300], 502)
    first = items[0] or {}
    spent = time.time() - t0
    # 上游不一定回传 model（Kolors 就不传）—— 那就用本次实际请求的那个
    model = data.get("model") or payload["model"]
    if first.get("url"):
        return first["url"], data.get("seed"), model, spent
    if first.get("b64_json"):
        return ("data:image/png;base64," + first["b64_json"],
                data.get("seed"), model, spent)
    raise ModelError("生图接口的返回里既没有 url 也没有 b64_json", 502)


def save_portrait(src, prefix, keep):
    """把生成的图落盘到 static/portraits。

    必须转存：SiliconFlow 返回的是带签名的**临时**地址，过期就 404 了，
    直接写进角色卡的头像早晚会变成裂图。
    """
    os.makedirs(IMAGE_DIR, exist_ok=True)
    if src.startswith("data:"):
        try:
            raw = base64.b64decode(src.split(",", 1)[1])
        except Exception as exc:
            raise ModelError("解码返回的图片失败：%s" % exc, 502)
    else:
        try:
            r = requests.get(src, timeout=90)
        except Exception as exc:
            raise ModelError("下载生成的图片失败：%s" % exc, 502)
        if r.status_code != 200:
            raise ModelError("下载生成的图片返回 %s" % r.status_code, 502)
        raw = r.content
    if not raw or len(raw) < 512:
        raise ModelError("生成的图片内容异常（%d 字节）" % len(raw), 502)

    safe = re.sub(r"[^A-Za-z0-9_\-]", "", (prefix or "char"))[:40] or "char"
    fname = "%s_%s.png" % (safe, time.strftime("%Y%m%d-%H%M%S"))
    with open(os.path.join(IMAGE_DIR, fname), "wb") as fh:
        fh.write(raw)

    try:                                  # 只保留最近 N 张，别把磁盘堆满
        keep = int(keep or 0)
        if keep > 0:
            files = [os.path.join(IMAGE_DIR, f) for f in os.listdir(IMAGE_DIR)]
            files.sort(key=os.path.getmtime, reverse=True)
            for old in files[keep:]:
                os.remove(old)
    except Exception as exc:
        app.logger.warning("清理旧头像失败：%s", exc)
    return "/static/portraits/" + fname, fname


def clean_tts_text(text, strip_actions=True):
    """朗读前清理：去掉 markdown 标记，可选去掉（）里的动作描写。"""
    t = text or ""
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", t)
    t = re.sub(r"[*_`#>\[\]]+", "", t)
    if strip_actions:
        t = re.sub(r"（[^）]{0,80}）", "", t)
        t = re.sub(r"\([^)]{0,80}\)", "", t)
    return re.sub(r"\n{2,}", "\n", t).strip()


def split_tts_text(text, limit):
    """按句末标点切成不超过 limit 字的段。"""
    text = (text or "").strip()
    if not text:
        return []
    limit = max(20, int(limit or 180))
    parts, cur = [], ""
    for chunk in re.split(r"(?<=[。！？!?…；;])", text):
        chunk = chunk.strip()
        if not chunk:
            continue
        if len(cur) + len(chunk) <= limit:
            cur += chunk
            continue
        if cur:
            parts.append(cur)
            cur = ""
        while len(chunk) > limit:
            parts.append(chunk[:limit])
            chunk = chunk[limit:]
        cur = chunk
    if cur:
        parts.append(cur)
    return parts


def synth_speech(pv, st, text, voice=None, speed=None, gain=None, fmt=None):
    """调 /audio/speech，返回 (音频字节, 切了几段)。超长文本自动切段后拼接。"""
    if not pv or not pv.get("api_key"):
        raise ModelError("该服务商没有配置 api_key，无法合成语音", 500)
    chunks = split_tts_text(text, st.get("tts_max_chars"))[:6]
    if not chunks:
        raise ModelError("没有可朗读的文字", 400)

    url = pv["base_url"].rstrip("/") + "/audio/speech"
    model = (st.get("tts_model") or DEFAULT_SETTINGS["tts_model"]).strip()
    out = b""
    for chunk in chunks:
        payload = {
            "model": model,
            "input": chunk,
            "voice": normalize_voice(voice or st.get("tts_default_voice"), model),
            "response_format": fmt or st.get("tts_format") or "mp3",
            "speed": float(speed if speed is not None else (st.get("tts_speed") or 1.0)),
            "gain": int(gain if gain is not None else (st.get("tts_gain") or 0)),
        }
        try:
            r = requests.post(url, headers=api_headers(pv), json=payload,
                              timeout=float(pv.get("request_timeout", st["request_timeout"])))
        except requests.Timeout:
            raise ModelError("语音合成超时", 504)
        except Exception as exc:
            raise ModelError("语音合成请求失败：%s" % exc, 502)
        if r.status_code != 200:
            tip = ""
            low = (r.text or "").lower()
            if "voice" in low or "speaker" in low:
                tip = "（音色名不对？去 /settings 的「语音」里挑一个现成的音色，" \
                      "或按 FunAudioLLM/CosyVoice2-0.5B:bella 这种写法填）"
            raise ModelError("语音合成返回 %s：%s%s" % (r.status_code, r.text[:300], tip), 502)
        out += r.content
    return out, len(chunks)


class ModelError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def call_model_once(pv, messages, st=None):
    """非流式调用，返回 (文本, usage, 原始 model 字段)。

    st 只用来取采样参数；不传就等价于用全局设置。测试台会传一份临时副本进去，
    这样「改 temperature 试一次」不会动到任何已保存的设置。
    """
    if not pv.get("api_key"):
        raise ModelError("模型「%s」未配置 api_key" % pv.get("id"), 500)
    r = _post_model(pv, api_payload(pv, messages, stream=False, st=st))

    if r.status_code != 200:
        raise ModelError("模型接口返回 %s：%s" % (r.status_code, r.text[:300]), 502)

    data = r.json()
    choices = data.get("choices") or []
    if not choices:
        raise ModelError("模型接口未返回 choices：%s" % jdump(data)[:300], 502)
    msg = choices[0].get("message") or {}
    text = (msg.get("content") or "").strip()
    if not text:
        # 推理模型把 token 全花在思考上时就是这种形态，提示里说清原因
        hint = ""
        if (msg.get("reasoning_content") or "").strip():
            hint = "（思考链占满了 token，可调大 max_tokens 或在该 provider 的 extra_body 里关掉思考）"
        raise ModelError("模型返回了空内容%s" % hint, 502)
    return text, data.get("usage") or {}, data.get("model") or pv.get("model")


def iter_model_stream(pv, messages, st=None):
    """流式调用，逐段 yield 文本增量（丢弃 reasoning_content）。st 同 call_model_once。"""
    if not pv.get("api_key"):
        raise ModelError("模型「%s」未配置 api_key" % pv.get("id"), 500)

    try:
        r = _post_model(pv, api_payload(pv, messages, stream=True, st=st), stream=True)
    except ModelError:
        raise

    if r.status_code != 200:
        body = r.text[:300]
        raise ModelError("模型接口返回 %s：%s" % (r.status_code, body), 502)

    usage = {}
    for raw in r.iter_lines(decode_unicode=False):
        if not raw:
            continue
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        chunk = line[5:].strip()
        if chunk == "[DONE]":
            break
        try:
            obj = json.loads(chunk)
        except Exception:
            continue
        if obj.get("usage"):
            usage = obj["usage"]
        for ch in obj.get("choices") or []:
            delta = ch.get("delta") or {}
            piece = delta.get("content")
            if piece:                      # reasoning_content 天然被忽略
                yield piece
    if usage:
        app.logger.info("stream usage=%s", jdump(usage))


# ---------------------------------------------------------------- 页面


@app.route("/")
def page_home():
    """首页：两个入口。进哪个门，决定后面是一套完全不同的东西 ——
    酒馆是自由的角色扮演，学馆是有课本、有进度、有下课铃的课。"""
    return render_template(
        "home.html",
        site_title=CFG["site_title"],
        model=PROVIDER_MAP[DEFAULT_PROVIDER].get("model"),
        char_count=len(list_chars()),
        books=SB.public_books(),
    )


@app.route("/tavern")
def page_tavern():
    return render_template(
        "index.html",
        characters=list_chars(),
        site_title=CFG["site_title"],
        model=PROVIDER_MAP[DEFAULT_PROVIDER].get("model"),
        providers=public_providers(),
        default_provider=DEFAULT_PROVIDER,
        settings_modified=bool(saved_settings()),
    )


@app.route("/study")
def page_study():
    """学堂首页：先生坐在那里，桌上摊着几本书。"""
    return render_template(
        "study.html",
        site_title=CFG["site_title"],
        model=PROVIDER_MAP[DEFAULT_PROVIDER].get("model"),
        books=SB.public_books(),
        default_provider=DEFAULT_PROVIDER,
    )


@app.route("/parents")
def page_parents():
    """家长页：学到哪了、这一课怎么上的、去哪儿改设置。

    「怎么上的」原来挂在学堂首页上 —— 孩子根本不会读那三段话，
    它占掉的是孩子最该看到的东西的位置，所以搬到这边来。
    """
    return render_template(
        "parents.html",
        site_title=CFG["site_title"],
        books=SB.public_books(),
    )


@app.route("/chat/<cid>")
def page_chat(cid):
    char = get_char(cid)
    if not char:
        abort(404)
    st = ST()
    # ?conv=xxx 指定从哪个会话进 —— 学馆必须这样进，否则会捡到别的课
    conv_id = trim(request.args.get("conv"), 64)
    conv = get_conv(conv_id) if conv_id else None
    study = (conv or {}).get("study") or {}
    is_study = bool(study.get("book"))
    return render_template(
        "chat.html",
        char=char,
        site_title=CFG["site_title"],
        model=PROVIDER_MAP[DEFAULT_PROVIDER].get("model"),
        providers=public_providers(),
        default_provider=DEFAULT_PROVIDER,
        max_history=int(st["max_history"]),
        rules_source=build_char_values(char, st)["_rules_source"],
        default_rules=st["default_rules"],
        style_choices=[(k, STYLE_LABELS[k]) for k in STYLE_CHOICES],
        current_style=str(st.get("reply_style") or "chat"),
        token_gate=bool(SETTINGS_TOKEN),
        voices=TTS_VOICES,
        default_voice=st.get("tts_default_voice") or "",
        greeting_count=1 + len([g for g in (char.get("alternate_greetings") or [])
                                if str(g).strip()]),
        voice_ready=bool(pick_media_provider(st.get("tts_provider"))),
        initial_conv=(conv_id if conv else ""),
        study_mode=is_study,
        study_meta=(study_progress(conv) if is_study else {}),
        back_url=("/study" if is_study else "/tavern"),
    )


# ---------------------------------------------------------------- 股票板块
# 股东增持 / 减持。数据由 stock_holder.py 每天 8:00 抓进 Redis，页面只读缓存 ——
# 不能让每个访客都去现抓上游（慢，而且会被人家限流）。

K_STOCK = PFX + SH.K_CACHE
K_STOCK_LOCK = PFX + "stock:holder:lock"
STOCK_SOFT_TTL_H = 20          # 超过这么多小时没更新，请求时顺手补一次
STOCK_MAX_DAYS = 90
STOCK_DIRECTIONS = ("all", "增持", "减持")


def _int_arg(name, default, lo, hi):
    try:
        val = int(float(request.args.get(name)))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, val))


def _stock_read():
    raw = R.get(K_STOCK)
    return jload(raw) if raw else None


def _stock_refresh_async(force=False):
    """后台线程抓一次。

    加 Redis 锁是因为 gunicorn 起了多个 worker —— 不锁的话，缓存一过期，
    四个人同时进来就是四个进程一起打上游，白白挨限流。
    """
    ttl = 180 if force else 600
    try:
        got = R.set(K_STOCK_LOCK, "1", nx=True, ex=ttl)
    except Exception:
        got = True                      # Redis 抽风也别把页面卡死，宁可多抓一次

    if not got:
        return False

    def _work():
        try:
            SH.refresh(SH.DAYS_DEFAULT, R, PFX)
        except Exception as exc:
            print("[stock] 后台刷新失败：%s" % exc, file=sys.stderr)
        finally:
            try:
                R.delete(K_STOCK_LOCK)
            except Exception:
                pass

    threading.Thread(target=_work, name="stock-refresh", daemon=True).start()
    return True


def _stock_payload():
    """有缓存先用缓存（太旧就顺手补），完全没有就同步抓一次 —— 首屏不能空着。"""
    data = _stock_read()
    if data is None:
        return SH.refresh(SH.DAYS_DEFAULT, R, PFX)
    if SH.age_hours(data) > STOCK_SOFT_TTL_H:
        _stock_refresh_async()
    return data


def _stock_view(data, days, direction, keyword, offset, limit, on_date="", sort=""):
    """把缓存切成页面要的那一块：统计卡 + 日期汇总 + 当前这页表格。

    缓存固定存 30 天，days 在这里再切一次，页面才能只看最近 7 天。
    统计跟着 days 走（卡片和表格说同一件事），不跟着 direction 走
    —— 两个卡片本来就分别讲增持和减持，跟着方向变会自相矛盾。

    on_date 是「只看某一天」：只影响表格和条数，不动上面的四张卡
    —— 卡片是「一个月里哪几天最忙」，选一天之后它不该变成「这一天就是这天」。
    """
    rows = data.get("rows") or []
    since = ""
    if days:
        since = (datetime.now(SH.CST).date() - timedelta(days=days - 1)).isoformat()
        rows = [r for r in rows if (r.get("date") or "") >= since]

    stat = SH.summarize(rows)

    kw = (keyword or "").strip()
    hit = [r for r in rows
           if (direction == "all" or r.get("direction") == direction)
           and (not on_date or r.get("date") == on_date)
           and (not kw
                or kw in (r.get("name") or "")
                or kw in (r.get("code") or "")
                or kw in (r.get("holder") or ""))]

    # 排序两档：
    #   amount = 金额从大到小（选了某一天时默认；工具条里也能手动选）
    #   time   = 公告日倒序（「全部」时默认）
    # 没披露金额的（大宗/协议转让常有）一律排最后，不要硬编 0 —— 0 会混在小单里，
    # 看起来像「这家只动了 0 元」。
    if sort in ("time", "amount"):
        sort_mode = sort
    else:
        sort_mode = "amount" if on_date else "time"

    if sort_mode == "amount":
        hit.sort(key=lambda r: (r.get("amount") is None, -(r.get("amount") or 0.0)))
    else:
        # 先按金额降序，再按公告日倒序 —— 两次都是稳定排序，所以结果是
        # 「最新的一天在最上面，同一天里大单在前」。只按日期排会让最新那天的金额
        # 忽大忽小，看着像没排过（2026-10-30 用户反馈）。
        hit.sort(key=lambda r: (r.get("amount") is None, -(r.get("amount") or 0.0)))
        hit.sort(key=lambda r: r.get("date") or "", reverse=True)

    # 表格分组行要的是「这天在当前筛选下总共有几笔」，不是「这页加载了几笔」。
    # 分页时前 60 条可能只覆盖半天（10-15 全天 91 条），拿已加载行去数会显示成
    # 22 笔增持、实际 35 笔 —— 和右边「91 条」自相矛盾。所以在这里整份数一遍。
    by_day = {}
    for r in hit:
        key = r.get("date") or ""
        b = by_day.get(key)
        if b is None:
            b = by_day[key] = {"date": key, "inc_count": 0, "dec_count": 0,
                               "inc_codes": set(), "dec_codes": set()}
        if r.get("direction") == "增持":
            b["inc_count"] += 1
            b["inc_codes"].add(r.get("code"))
        else:
            b["dec_count"] += 1
            b["dec_codes"].add(r.get("code"))
    hit_days = [{"date": v["date"],
                 "inc_count": v["inc_count"], "dec_count": v["dec_count"],
                 "inc_companies": len(v["inc_codes"]),
                 "dec_companies": len(v["dec_codes"])}
                for v in by_day.values()]

    page = hit[offset:offset + limit]
    meta = data.get("meta") or {}
    return {
        "rows": page,
        "matched": len(hit),
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(page) < len(hit),
        "stat": stat["total"],
        "peak": stat["peak"],
        "days": stat["days"],
        "hit_days": hit_days,
        "meta": meta,
        "since": since,
        "updated_at": meta.get("updated_at", ""),
        "filter_days": days,
        "filter_direction": direction,
        "filter_date": on_date,
        "sort": sort_mode,
    }


def _build_id():
    """当前页面的版本号：取模板/样式的修改时间，部署一次变一次。

    2026-10-30 踩过第二次「改了看不到」：服务端 HTML 已经是新的，用户那个标签页
    开着没刷新，看到的还是旧卡片。加这个是为了让页面自己发现「我过期了」，
    主动提示刷新，而不是每次都靠人教用户按 Ctrl+F5。
    """
    latest = 0
    for rel in ("templates/base.html", "templates/stock.html",
                "templates/huijin.html", "static/style.css",
                "static/stock.css", "static/huijin.css"):
        try:
            latest = max(latest, os.path.getmtime(os.path.join(BASE_DIR, rel)))
        except OSError:
            pass
    return str(int(latest))


def _build_label():
    """给人看的版本：部署时间（北京时间）。页面上显示成「10-30 11:28」，
    对不上就说明这个标签页是旧的。"""
    try:
        ts = float(_build_id())
    except ValueError:
        return ""
    return datetime.fromtimestamp(ts, SH.CST).strftime("%m-%d %H:%M")


@app.route("/stocks")
def page_stocks():
    """股票板块入口：汇金持仓 + 增持减持 + 政策事件，原来散在三个入口。"""
    return render_template(
        "stocks.html",
        site_title=CFG["site_title"],
        model=PROVIDER_MAP[DEFAULT_PROVIDER].get("model"),
        build=_build_id(),
        build_label=_build_label(),
    )


@app.route("/stock")
def page_stock():
    return render_template(
        "stock.html",
        site_title=CFG["site_title"],
        model=PROVIDER_MAP[DEFAULT_PROVIDER].get("model"),
        build=_build_id(),
        build_label=_build_label(),
    )


@app.get("/api/build")
def api_build():
    """给页面轮询用：版本变了说明模板更新过，提示用户刷新。"""
    return jsonify({"build": _build_id()})


@app.get("/api/stock/holder")
def api_stock_holder():
    days = _int_arg("days", SH.DAYS_DEFAULT, 1, STOCK_MAX_DAYS)
    direction = trim(request.args.get("direction"), 8) or "all"
    if direction not in STOCK_DIRECTIONS:
        direction = "all"
    keyword = trim(request.args.get("q"), 30)
    offset = _int_arg("offset", 0, 0, 100000)
    limit = _int_arg("limit", 60, 1, 200)
    # 只看某一天：「2026-10-15」。格式不对就当没传，别把整张表筛空。
    on_date = trim(request.args.get("date"), 10)
    if on_date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", on_date):
        on_date = ""
    # 排序：amount=金额从大到小，time=按公告日。不传就按场景自动（选了一天 → 金额）。
    sort = trim(request.args.get("sort"), 8) or ""
    if sort not in ("time", "amount"):
        sort = ""

    try:
        data = _stock_payload()
    except Exception as exc:
        return jsonify({"ok": False, "error": "抓取增持减持数据失败：%s" % exc}), 502

    out = _stock_view(data, days, direction, keyword, offset, limit, on_date, sort)
    out["ok"] = True
    out["age_hours"] = round(SH.age_hours(data), 1)
    out["stale"] = out["age_hours"] > 24
    out["cache_days"] = (data.get("meta") or {}).get("days") or SH.DAYS_DEFAULT
    return jsonify(out)


@app.post("/api/stock/holder/refresh")
def api_stock_refresh():
    """手动刷新（页面上的「立即更新」）。抓一次大约 1~3 秒。

    这个站点是公开的、没有登录 —— 谁都能按这个按钮。所以必须挡住重复点击：
    抢同一个 Redis 锁，抢不到就说明有人正在抓，直接告诉他稍等，不要再去打上游。
    """
    if not settings_token_ok():
        return jsonify({"ok": False, "error": "口令不对"}), 403

    try:
        got = R.set(K_STOCK_LOCK, "1", nx=True, ex=120)
    except Exception:
        got = True                      # Redis 抽风就别拦着人手动更新
    if not got:
        return jsonify({"ok": True, "busy": True,
                        "message": "正在更新，稍等一下再刷新页面"})

    try:
        data = SH.refresh(SH.DAYS_DEFAULT, R, PFX)
    except Exception as exc:
        return jsonify({"ok": False, "error": "抓取失败：%s" % exc}), 502
    finally:
        try:
            R.delete(K_STOCK_LOCK)
        except Exception:
            pass

    return jsonify({
        "ok": True,
        "updated_at": (data.get("meta") or {}).get("updated_at", ""),
        "count": (data.get("meta") or {}).get("count", 0),
        "stat": data.get("stat", {}).get("total", {}),
    })


# ---------------------------------------------------------------- 汇金持仓板块
# 23 只汇金系 ETF 的每日份额 vs 年报锚定持仓。核心指标只有一个：缺口。
# 详见 huijin_data.py 开头的推导。数据每天 22:30 由 cron 抓一次，页面读缓存。

K_HUIJIN = PFX + HJ.K_CACHE
K_HUIJIN_LOCK = PFX + "huijin:share:lock"
HJ_SOFT_TTL_H = 30             # 一天一次，超过一天多还没更新就顺手补
HJ_DAYS_CHOICES = (30, 90, 180, 365, HJ.DAYS_MAX)


def _hj_days():
    """窗口天数。给多少都行，但「全部」直接放大到 DAYS_MAX，别让 203 天被截。"""
    val = _int_arg("days", HJ.DAYS_DEFAULT, 1, HJ.DAYS_MAX)
    if val >= 1000:
        return HJ.DAYS_MAX
    return val


def _hj_read():
    raw = R.get(K_HUIJIN)
    return jload(raw) if raw else None


def _hj_payload():
    data = _hj_read()
    if data is None:
        HJ.ensure_seeded(R, PFX)
        data = _hj_read()
    if data is None:
        raise RuntimeError("还没有汇金数据（seed 没灌进去）")
    if HJ.age_hours(data) > HJ_SOFT_TTL_H:
        _hj_refresh_async()
    return data


def _hj_refresh_async():
    try:
        got = R.set(K_HUIJIN_LOCK, "1", nx=True, ex=900)
    except Exception:
        got = True
    if not got:
        return False

    def _work():
        try:
            HJ.refresh(R, PFX)
        except Exception as exc:
            print("[huijin] 后台刷新失败：%s" % exc, file=sys.stderr)
        finally:
            try:
                R.delete(K_HUIJIN_LOCK)
            except Exception:
                pass

    threading.Thread(target=_work, name="huijin-refresh", daemon=True).start()
    return True


@app.route("/huijin")
def page_huijin():
    return render_template(
        "huijin.html",
        site_title=CFG["site_title"],
        model=PROVIDER_MAP[DEFAULT_PROVIDER].get("model"),
        build=_build_id(),
        build_label=_build_label(),
    )


@app.get("/api/huijin")
def api_huijin():
    view = trim(request.args.get("view"), 8) or "all"
    if view not in ("all", "one", "flow"):
        view = "all"
    code = trim(request.args.get("code"), 12)
    days = _hj_days()

    try:
        data = _hj_payload()
    except Exception as exc:
        return jsonify({"ok": False, "error": "读取汇金数据失败：%s" % exc}), 502

    st = HJ.summary(data, days)
    meta = data.get("meta") or {}
    share_date = meta.get("share_date") or (st["dates"][-1] if st["dates"] else "")
    series = (HJ.flow_series(data, days) if view == "flow"
              else HJ.series(data, view, code, days))
    out = {
        "ok": True,
        "cards": st["cards"],
        "series": series,
        "etfs": HJ.etf_list(data, days),
        "incomplete_dates": st.get("incomplete_dates") or [],
        "anchor": HJ.ANCHOR_PERIOD,
        "days": days,
        "updated_at": meta.get("updated_at", ""),
        "age_hours": round(HJ.age_hours(data), 1),
        # 份额属于哪一天，跟「什么时候抓的」是两件事。东财的夜间流水线没更新时，
        # 抓取时间会一直很新、数据却停在昨天，页面必须说清是哪种情况。
        "share_date": share_date,
        "share_lag": HJ.lag_days(share_date),
        "provider": meta.get("provider", ""),
        "date_from": st["dates"][0] if st["dates"] else "",
        "date_to": st["dates"][-1] if st["dates"] else "",
    }
    out["stale"] = out["age_hours"] > 48 or (out["share_lag"] or 0) > 5
    return jsonify(out)


@app.get("/api/huijin/shares")
def api_huijin_shares():
    code = trim(request.args.get("code"), 12) or "all"
    days = _hj_days()
    offset = _int_arg("offset", 0, 0, 100000)
    limit = _int_arg("limit", 60, 1, 200)
    # 页面默认按持仓金额排；非法值在 HJ.table 里回落到 gap，这里不做白名单复制
    sort = trim(request.args.get("sort"), 12) or "gap"

    try:
        data = _hj_payload()
    except Exception as exc:
        return jsonify({"ok": False, "error": "读取汇金数据失败：%s" % exc}), 502

    out = HJ.table(data, code, days, offset, limit, sort)
    out["ok"] = True
    out["filter_code"] = code
    out["filter_days"] = days
    return jsonify(out)


@app.get("/api/huijin/ai")
def api_huijin_ai():
    """AI 每日观察 —— 只读。

    **故意只有 GET，没有 POST**：生成唯一入口是 cron 跑 `huijin_ai.py --run`，
    页面上没有按钮、也没有接口能触发。日报一天一条，没必要为了「点一下试试」
    去烧一次模型额度。
    """
    limit = _int_arg("limit", 30, 1, HJ_AI.MAX_ENTRIES)
    try:
        entries = HJ_AI.history(R, PFX, limit)
    except Exception as exc:
        return jsonify({"ok": False, "error": "读取 AI 观察失败：%s" % exc}), 502

    items = [{
        "date": e.get("date"), "at": e.get("at"),
        "model": e.get("model"), "provider": e.get("provider"),
        "text": e.get("text"),
        "gap": e.get("gap"), "gap_prev": e.get("gap_prev"),
        "broken": e.get("broken"), "net": e.get("net"),
        "rank": e.get("rank"), "solid": e.get("solid"),
    } for e in entries if e.get("text")]
    return jsonify({"ok": True, "items": items, "count": len(items), "limit": limit})


@app.post("/api/huijin/refresh")
def api_huijin_refresh():
    """手动更新。公开站点，谁都能按，所以必须有锁 + 口令，别让人连着打上游 23 个请求。"""
    if not settings_token_ok():
        return jsonify({"ok": False, "error": "口令不对"}), 403

    try:
        got = R.set(K_HUIJIN_LOCK, "1", nx=True, ex=900)
    except Exception:
        got = True
    if not got:
        return jsonify({"ok": True, "busy": True,
                        "message": "正在更新，稍等一下再刷新页面"})

    try:
        res = HJ.refresh(R, PFX)
    except Exception as exc:
        return jsonify({"ok": False, "error": "抓取失败：%s" % exc}), 502
    finally:
        try:
            R.delete(K_HUIJIN_LOCK)
        except Exception:
            pass

    data = _hj_read() or {}
    meta = data.get("meta") or {}
    if res.get("stale"):
        note = ("东财份额还停在上一交易日（净值已更到 %s），本轮没有写入 —— 等份额公告后再试"
                % (res.get("share_date") or "该日"))
    elif res.get("frozen"):
        note = "东财还没更新到今天，显示的还是 %s 的数据" % (
            res.get("share_date") or "上一交易日")
    elif res.get("healed"):
        note = "已覆盖一份旧的当日拷贝，%s 的数据已修正" % (res.get("share_date") or "")
    else:
        note = ""
    return jsonify({
        "ok": True,
        "updated": res.get("updated"),
        "unchanged": res.get("unchanged"),
        "failed": res.get("failed") or [],
        "frozen": bool(res.get("frozen")),
        "stale": bool(res.get("stale")),
        "healed": bool(res.get("healed")),
        "share_date": res.get("share_date") or meta.get("share_date", ""),
        "provider": res.get("provider") or meta.get("provider", ""),
        "updated_at": meta.get("updated_at", ""),
        "message": note,
    })


# ================================================================
# 政策事件（/macro）
# ----------------------------------------------------------------
# 只读页面。抓取是 cron 每 5 分钟跑 `macro_watch.py --poll` 写进 Redis，
# 页面和接口都只读 —— 跟汇金 AI 同一条规矩：公开站点不留「立即抓取」按钮，
# 否则等于把上游接口敞开给所有人按，两核机器顶不住也不用顶。

@app.route("/macro")
def page_macro():
    # 时间线改成「一次只看一天」，默认今天：today 直接渲染进输入框和 max，
    # 免得前端先猜一个日期再请求两次（那会闪一下多天的旧数据）。
    _now = MW.now_cst()
    return render_template(
        "macro.html",
        site_title=CFG["site_title"],
        model=PROVIDER_MAP[DEFAULT_PROVIDER].get("model"),
        build=_build_id(),
        build_label=_build_label(),
        today=_now.strftime("%Y-%m-%d"),
        earliest=(_now - timedelta(days=MW.KEEP_DAYS - 1)).strftime("%Y-%m-%d"),
    )


@app.get("/api/macro")
def api_macro():
    """事件流 + 发布日历 + 四张小卡要的计数。

    days 只影响「事件时间线」；顶部统计固定按 7 天算，避免切换视图时数字跳动。
    """
    days = _int_arg("days", 7, 1, MW.KEEP_DAYS)

    # 日期与分数筛选：date 只看某一天（自动扩窗口，不受 days 限制），
    # min_score 是分数闸门。两个都只影响时间线，不影响顶部四张卡的统计口径。
    on_date = (request.args.get("date") or "").strip()
    if on_date and not re.match(r"^\d{4}-\d{2}-\d{2}$", on_date):
        return jsonify({"ok": False, "error": "date 参数格式应为 YYYY-MM-DD"}), 400
    min_score = _int_arg("min_score", 0, 0, 100)
    # 搜索词：标题 + 正文 + 标签。给了 q 就不受 days 限制（后端自动拉满保留期），
    # 因为「这条到底抓到没有」是回溯问题，不是看最近几天的问题。
    q = (request.args.get("q") or "").strip()[:40]

    try:
        feed = MW.by_day(days, rconn=R, prefix=PFX,
                         on_date=on_date or None, min_score=min_score, q=q)
        week = MW.by_day(7, rconn=R, prefix=PFX)
        last1 = MW.recent(MW.KEEP_DAYS, rconn=R, prefix=PFX, limit=1)
        st = MW.stat(R, PFX)
    except Exception as exc:                       # noqa: BLE001
        return jsonify({"ok": False, "error": "读取事件失败：%s" % exc}), 502

    now = MW.now_cst()
    today = now.strftime("%Y-%m-%d")
    week_a = sum(1 for g in week for e in g["items"] if e.get("level") == "A")
    # 「要闻」= tier3（score>=80）。AI 打分后 A 级的语义变成「值得看及以上」，
    # 所以顶部主数字用 top，A 级退到副标题里当明细。
    week_top = sum(1 for g in week for e in g["items"] if MW.tier_of(e) >= 3)
    tg = next((g for g in week if g["date"] == today), None)
    today_items = (tg or {}).get("items") or []

    return jsonify({
        "ok": True,
        "now": now.strftime("%Y-%m-%d %H:%M"),
        "days": feed,
        "window": days,
        "filter": {"date": on_date, "min_score": min_score, "q": q},
        "hits": sum(len(g["items"]) for g in feed),
        "calendar": MW.calendar_today(now),
        "today": {
            "a": len([e for e in today_items if e.get("level") == "A"]),
            "b": len([e for e in today_items if e.get("level") == "B"]),
            "top": len([e for e in today_items if MW.tier_of(e) >= 3]),
            "low": len([e for e in today_items if MW.tier_of(e) == 1]),
        },
        "week": {"a": week_a, "top": week_top, "days": 7},
        # 最近一条（不分级别），用来回答「这个监控还活着吗」
        "last": ({k: last1[0].get(k) for k in
                  ("ts", "src_name", "title", "level", "date")} if last1 else None),
        "stat": st,
        "keep_days": MW.KEEP_DAYS,
    })


@app.get("/api/macro/ai")
def api_macro_ai():
    """事件早读 —— 只读，没有 POST。生成唯一入口是 cron 的 `macro_ai.py --run`。

    注意：不是每天都有。没有 A 级事件的那天，这个列表不会新增条目，
    页面整块隐藏，而不是显示一段「今日无大事」的废话。
    """
    limit = _int_arg("limit", 30, 1, MW_AI.MAX_ENTRIES)
    try:
        entries = MW_AI.history(R, PFX, limit)
    except Exception as exc:                       # noqa: BLE001
        return jsonify({"ok": False, "error": "读取早读失败：%s" % exc}), 502

    items = [{
        "date": e.get("date"), "at": e.get("at"), "since": e.get("since"),
        "text": e.get("text"), "a_count": e.get("a_count"), "b_count": e.get("b_count"),
        "model": e.get("model"), "tags": e.get("tags") or [],
    } for e in entries if e.get("text")]
    return jsonify({"ok": True, "items": items, "count": len(items), "limit": limit})


def _char_usage(chars):
    """各字段当前的实际最长长度 —— 给设置页提示「把上限调小会截断谁」。"""
    usage = {}
    for key in CHAR_LIMIT_RANGES:
        best = {"chars": 0, "who": ""}
        for c in chars:
            val = c.get(key)
            if isinstance(val, str):
                n = len(val.strip())
            elif val is None:
                n = 0
            else:                       # 列表（多开场白 / 世界书）按序列化后的长度算
                n = len(jdump(val))
            if n > best["chars"]:
                best = {"chars": n, "who": c.get("name") or c.get("id")}
        usage[key] = best
    return usage


def _public_settings(st):
    """settings 页与 /api/settings 共用的响应结构。"""
    style_key = str(st.get("reply_style") or "chat")
    return {
        "settings": st,
        # 顶层也放一份当前档位与中文标签：前端（对话页切换）不必再翻 settings
        "reply_style": style_key,
        "reply_style_label": STYLE_LABELS.get(style_key, ""),
        "defaults": _deep_merge(DEFAULT_SETTINGS, {}),
        "placeholders": PROMPT_PLACEHOLDERS,
        "image_placeholders": IMAGE_PLACEHOLDERS,
        "voices": TTS_VOICES,
        "image_sizes": list(IMAGE_SIZES),
        "saved": saved_settings(),
        "storage": "redis 键 %s" % K_SETTINGS,
        "token_gate": bool(SETTINGS_TOKEN),
        "char_usage": _char_usage(list_chars()),
        "providers": [
            {"id": p["id"], "name": p["name"], "model": p["model"],
             "max_tokens": p.get("max_tokens"), "temperature": p.get("temperature"),
             "top_p": p.get("top_p"), "request_timeout": p.get("request_timeout"),
             "extra_body": p.get("extra_body") or {}}
            for p in PROVIDERS
        ],
        "default_provider": DEFAULT_PROVIDER,
    }


CHAR_LIMIT_LABELS = {
    "name": "角色名称",
    "tagline": "一句话简介",
    "avatar": "头像",
    "description": "背景 / 设定",
    "personality": "性格",
    "scenario": "当前场景",
    "first_message": "开场白",
    "example_dialogs": "对话示例",
    "alternate_greetings": "多开场白（合计）",
    "post_history_instructions": "角色级历史后指令",
    "authors_note": "角色级作者注",
    "character_book": "角色级世界书（合计）",
    "rules": "角色级规则",
    "system_prompt_template": "角色级模板覆盖",
}

SETTINGS_GROUP_LABELS = {
    "ctx": "上下文与采样参数",
    "phi": "收尾约束（历史后指令）",
    "note": "作者注（场景提醒）",
    "world": "世界书触发（全局）",
    "image": "生图 · 角色头像 / 立绘",
    "tts": "语音 · 给回复配音",
    "novel": "小说扮演（小说 → 角色卡）",
    "misc": "小标题与替换词",
}

# 设置页的字段表。kind 决定控件类型：number / text / enum / bool / provider / voice
SETTINGS_FIELD_META = [
    # ---------- 上下文与采样 ----------
    {"group": "ctx", "kind": "number", "key": "max_history", "step": 1,
     "label": "上下文历史条数", "hint": "每次请求带最近多少条消息。0 = 完全不带历史。"},
    {"group": "ctx", "kind": "number", "key": "max_tokens", "step": 50,
     "label": "单次回复上限 max_tokens", "hint": "角色扮演别设太大，容易跑偏、也烧钱。"},
    {"group": "ctx", "kind": "number", "key": "temperature", "step": 0.05,
     "label": "temperature", "hint": "越高越发散。角色扮演常用 0.8 ~ 1.2。"},
    {"group": "ctx", "kind": "number", "key": "top_p", "step": 0.05,
     "label": "top_p", "hint": "一般和 temperature 二选一调。"},
    {"group": "ctx", "kind": "number", "key": "frequency_penalty", "step": 0.1,
     "label": "frequency_penalty 频率惩罚",
     "hint": "压重复用词。0 = 关闭；0.3 ~ 0.6 能明显减少车轱辘话。"},
    {"group": "ctx", "kind": "number", "key": "presence_penalty", "step": 0.1,
     "label": "presence_penalty 存在惩罚",
     "hint": "鼓励说新词、换话题。0 = 关闭；0.2 ~ 0.5 比较合适。"},
    {"group": "ctx", "kind": "number", "key": "request_timeout", "step": 10,
     "label": "接口超时（秒）",
     "hint": "超时后会自动重试（次数见 config.json 的 model_retries，默认 2）。正常回复中位 1.8 秒，60 秒足够；慢中转（如 aigo）要单独调大。"},
    {"group": "ctx", "kind": "number", "key": "max_message_chars", "step": 500,
     "label": "单条输入上限（字符）", "hint": "你自己一条消息最多多少字。"},

    # ---------- 历史后指令 ----------
    {"group": "phi", "kind": "enum", "key": "post_history_role",
     "label": "这条收尾指令用哪种方式发出去",
     "hint": "merge（默认）= 并进本轮你说的话，位置最靠后、效果强，且所有模型都收；"
             "head = 并进开头的系统提示，最稳；"
             "system / user / assistant = 单独发一条该角色的消息——"
             "只有 OpenAI 系认这种「历史后再来一条 system」，通义/千问会直接报错，"
             "真报错了系统会自动改用 merge 重试一次。"},

    # ---------- 作者注 ----------
    {"group": "note", "kind": "number", "key": "authors_note_depth", "step": 1,
     "label": "插入深度（倒数第几条之前）",
     "hint": "4 = 插到最近 4 条消息之前。数字越小越靠近结尾、影响越强。0 = 不插入。"},
    {"group": "note", "kind": "enum", "key": "authors_note_role",
     "label": "这条便签用哪种方式插进去",
     "hint": "merge（默认）= 并进插入位置那条消息，不新增消息，兼容性最好；"
             "head = 并进开头系统提示；"
             "system / user / assistant = 单独插一条该角色的消息（同上有厂商限制）。"},

    # ---------- 世界书 ----------
    {"group": "world", "kind": "number", "key": "world_scan_depth", "step": 1,
     "label": "关键词扫描范围（最近几条消息）",
     "hint": "只看最近这么多条历史 + 本轮输入里有没有命中关键词。0 = 只扫本轮输入。"},
    {"group": "world", "kind": "number", "key": "world_max_chars", "step": 200,
     "label": "单轮注入上限（字符）",
     "hint": "命中条目加起来超过这个字数就整条丢弃（不截半句）。"},

    # ---------- 生图 ----------
    {"group": "image", "kind": "provider", "key": "image_provider",
     "label": "用哪个服务商出图", "hint": "留空 = 用默认服务商。"},
    {"group": "image", "kind": "text", "key": "image_model",
     "label": "出图模型", "hint": "如 Kwai-Kolors/Kolors、Qwen/Qwen-Image。"},
    {"group": "image", "kind": "enum", "key": "image_size",
     "label": "分辨率", "hint": "竖版更适合人物立绘。"},
    {"group": "image", "kind": "number", "key": "image_steps", "step": 1,
     "label": "采样步数", "hint": "越高越细，也越慢。20 ~ 30 够用。"},
    {"group": "image", "kind": "number", "key": "image_guidance", "step": 0.5,
     "label": "提示词贴合度 guidance", "hint": "越高越严格按提示词；高了容易僵。"},
    {"group": "image", "kind": "text", "key": "image_style",
     "label": "默认画风（填进模板的 {style}）",
     "hint": "每次出图都可以临时换，这里是默认值。"},
    {"group": "image", "kind": "number", "key": "image_prompt_max_chars", "step": 50,
     "label": "提示词字数上限", "hint": "拼好的提示词超过就截断。"},
    {"group": "image", "kind": "number", "key": "image_keep_files", "step": 10,
     "label": "本地最多保留几张", "hint": "生成的图会存到服务器 static/portraits。"},

    # ---------- 语音 ----------
    {"group": "tts", "kind": "provider", "key": "tts_provider",
     "label": "用哪个服务商配音", "hint": "留空 = 用默认服务商。"},
    {"group": "tts", "kind": "text", "key": "tts_model",
     "label": "语音模型", "hint": "如 FunAudioLLM/CosyVoice2-0.5B。"},
    {"group": "tts", "kind": "voice", "key": "tts_default_voice",
     "label": "默认音色", "hint": "角色可以自己指定音色，没指定就用这个。"},
    {"group": "tts", "kind": "number", "key": "tts_speed", "step": 0.05,
     "label": "语速", "hint": "0.25 ~ 4.0，1.0 是正常。"},
    {"group": "tts", "kind": "number", "key": "tts_gain", "step": 1,
     "label": "音量增益 dB", "hint": "-10 ~ 10。"},
    {"group": "tts", "kind": "enum", "key": "tts_format",
     "label": "音频格式", "hint": "mp3 通用性最好。"},
    {"group": "tts", "kind": "number", "key": "tts_max_chars", "step": 20,
     "label": "单段上限（字符）", "hint": "超过就按句号切成多段合成再拼起来。"},
    {"group": "tts", "kind": "bool", "key": "tts_strip_actions",
     "label": "朗读时去掉（）里的动作描写",
     "hint": "开 = 只念台词，像配音；关 = 连动作描写一起念。"},

    # ---------- 小说扮演 ----------
    {"group": "novel", "kind": "number", "key": "novel_max_chars", "step": 1000,
     "label": "节选总字数上限",
     "hint": "原文比这个长时，取开头 / 中间 / 结尾各一段拼起来送进去。调大抽得更全，也更贵更慢。"},
    {"group": "novel", "kind": "number", "key": "novel_char_limit", "step": 1,
     "label": "最多解析角色数",
     "hint": "解析时最多列出几个主要人物。列太多会把配角也塞进来，反而稀释重点。"},

    # ---------- 小标题与替换词 ----------
    {"group": "misc", "kind": "text", "key": "examples_heading",
     "label": "对话示例 的小标题", "hint": "留空则不加小标题，直接贴内容。"},
    {"group": "misc", "kind": "text", "key": "world_heading",
     "label": "世界书 的小标题", "hint": "世界书条目前加的标题。"},
    {"group": "misc", "kind": "text", "key": "user_placeholder",
     "label": "{{user}} 替换成", "hint": "对话示例里的 {{user}} 会换成这个词。"},
    {"group": "misc", "kind": "text", "key": "empty_placeholder",
     "label": "字段为空时显示", "hint": "某字段没填时，占位符会替换成这个词。"},
    {"group": "misc", "kind": "text", "key": "char_name_fallback",
     "label": "角色名为空时用", "hint": "极少用到，兜底而已。"},
]


def _settings_rows(st):
    """把 SETTINGS_FIELD_META 补上当前值 / 取值范围 / 可选项，供模板直接渲染。"""
    rows = []
    for meta in SETTINGS_FIELD_META:
        row = dict(meta)
        key, kind = row["key"], row.get("kind", "text")
        row["value"] = st[key]
        if kind == "number":
            lo, hi = SETTINGS_RANGES[key]
            row["min"], row["max"] = lo, hi
        elif kind == "enum":
            row["options"] = [{"value": v, "label": v} for v in ENUM_SETTINGS[key]]
        elif kind == "bool":
            row["options"] = [{"value": "true", "label": "开"},
                              {"value": "false", "label": "关"}]
        elif kind == "provider":
            row["options"] = [{"value": "", "label": "（用默认服务商）"}] + [
                {"value": p["id"], "label": "%s · %s" % (p["name"], p["model"])}
                for p in PROVIDERS]
        elif kind == "voice":
            row["options"] = [{"value": v["id"], "label": v["label"]} for v in TTS_VOICES]
        rows.append(row)
    return rows


def _settings_fields(st):
    """分组后的设置字段（模板按组渲染）。"""
    rows = _settings_rows(st)
    groups = {}
    for row in rows:
        groups.setdefault(row["group"], []).append(row)
    limits = []
    usage = _char_usage(list_chars())
    for key, label in CHAR_LIMIT_LABELS.items():
        lo, hi = CHAR_LIMIT_RANGES[key]
        u = usage.get(key) or {"chars": 0, "who": ""}
        limits.append({"key": key, "label": label, "min": lo, "max": hi,
                       "value": st["char_limits"][key],
                       "used_chars": u["chars"], "used_who": u["who"]})
    return groups, limits


@app.route("/settings")
def page_settings():
    if not settings_token_ok():
        return render_template("403.html", site_title=CFG["site_title"]), 403
    st = ST()
    groups, limits = _settings_fields(st)
    return render_template(
        "settings.html",
        site_title=CFG["site_title"],
        model=PROVIDER_MAP[DEFAULT_PROVIDER].get("model"),
        settings=st,
        defaults=DEFAULT_SETTINGS,
        placeholders=PROMPT_PLACEHOLDERS,
        image_placeholders=IMAGE_PLACEHOLDERS,
        groups=groups,
        group_labels=SETTINGS_GROUP_LABELS,
        style_choices=[(k, STYLE_LABELS[k]) for k in STYLE_CHOICES],
        limit_fields=limits,
        providers=_public_settings(st)["providers"],
        default_provider=DEFAULT_PROVIDER,
        storage_key=K_SETTINGS,
        token_gate=bool(SETTINGS_TOKEN),
        chars=list_chars(),
        voices=TTS_VOICES,
        image_sizes=IMAGE_SIZES,
    )


def _greetings_text(char):
    """备用开场白 -> 表单里的文本（用一行 --- 分隔）。"""
    if not char:
        return ""
    return "\n---\n".join([str(g) for g in (char.get("alternate_greetings") or [])
                           if str(g).strip()])


@app.route("/create")
def page_create():
    st = ST()
    return render_template(
        "create.html", site_title=CFG["site_title"],
        model=PROVIDER_MAP[DEFAULT_PROVIDER].get("model"),
        mode="create", char=None,
        providers=public_providers(),
        settings=st,
        voices=TTS_VOICES,
        image_sizes=IMAGE_SIZES,
        image_ready=bool(pick_media_provider(st.get("image_provider"))),
        default_voice=st.get("tts_default_voice") or "",
        greetings_text="",
    )


@app.route("/edit/<cid>")
def page_edit(cid):
    char = get_char(cid)
    if not char:
        abort(404)
    st = ST()
    return render_template(
        "create.html", site_title=CFG["site_title"],
        model=PROVIDER_MAP[DEFAULT_PROVIDER].get("model"),
        mode="edit", char=char,
        providers=public_providers(),
        settings=st,
        voices=TTS_VOICES,
        image_sizes=IMAGE_SIZES,
        image_ready=bool(pick_media_provider(st.get("image_provider"))),
        default_voice=st.get("tts_default_voice") or "",
        greetings_text=_greetings_text(char),
    )


@app.route("/playground")
def page_playground():
    """测试台：不带任何角色设定的裸对话 + 生图 + 配音。

    存在的意义是把「变量」压到只剩模型本身 —— 不注入人设、世界书、规则、示例、
    开场白，messages 就是 system（可选）+ 纯对话历史。用来横向比模型、比参数、
    比提示词片段的效果，不受角色卡干扰。
    """
    st = ST()
    return render_template(
        "playground.html",
        site_title=CFG["site_title"],
        model=PROVIDER_MAP[DEFAULT_PROVIDER].get("model"),
        providers=public_providers(),
        default_provider=DEFAULT_PROVIDER,
        default_sampling={"temperature": st["temperature"],
                          "max_tokens": st["max_tokens"],
                          "top_p": st["top_p"]},
        voices=TTS_VOICES,
        default_voice=st.get("tts_default_voice") or "",
        image_model=st.get("image_model"),
        image_size=st.get("image_size"),
        image_sizes=list(IMAGE_SIZES),
        image_negative=st.get("image_negative_prompt") or "",
        image_ready=bool(pick_media_provider(st.get("image_provider"))),
        tts_ready=bool(pick_media_provider(st.get("tts_provider"))),
    )


# ---------------------------------------------------------------- API：角色

# 角色卡字段。前 8 个是酒馆通用字段（V1/V2 卡片就有）；
# 后面几个是本项目扩展：多开场白、角色级历史后指令/作者注/世界书、规则与模板覆盖、音色。
CHAR_FIELD_KEYS = ("name", "tagline", "avatar", "description", "personality",
                   "scenario", "first_message", "example_dialogs",
                   "alternate_greetings", "post_history_instructions",
                   "authors_note", "character_book",
                   "rules", "system_prompt_template",
                   "voice", "voice_speed")

# 需要按「长文本」裁剪的字段（其余字段各自单独处理）
CHAR_TEXT_KEYS = ("name", "tagline", "avatar", "description", "personality",
                  "scenario", "first_message", "example_dialogs",
                  "post_history_instructions", "authors_note", "rules",
                  "system_prompt_template")

MAX_GREETINGS = 12


def _collect_greetings(body, limits):
    """多开场白：接受数组，或「--- 分隔的整段文本」，逐条裁剪。"""
    raw = body.get("alternate_greetings")
    if raw is None:
        raw = body.get("greetings")
    if isinstance(raw, str):
        raw = re.split(r"^\s*-{3,}\s*$", raw, flags=re.M)
    if not isinstance(raw, (list, tuple)):
        raw = []
    limit = int(limits["first_message"])
    out = []
    for item in raw:
        text = trim(item, limit)
        if text:
            out.append(text)
        if len(out) >= MAX_GREETINGS:
            break
    return out


def _collect_char_fields(body):
    """创建 / 编辑共用的字段收集与校验，返回 (fields, error)。

    长度上限来自 /settings（一套上限同时用于入库与注入）。
    """
    limits = ST()["char_limits"]
    name = trim(body.get("name"), limits["name"])
    if not name:
        return None, "角色名称必填"

    fields = {key: trim(body.get(key), limits[key]) for key in CHAR_TEXT_KEYS}
    fields["name"] = name
    fields["avatar"] = fields["avatar"] or "🙂"
    fields["tags"] = [trim(t, 24) for t in (body.get("tags") or []) if trim(t, 24)][:10]

    # 多开场白（「换个开场白」时从中挑）
    greetings = _collect_greetings(body, limits)
    budget = int(limits["alternate_greetings"])
    while greetings and len(jdump(greetings)) > budget:
        greetings.pop()
    fields["alternate_greetings"] = greetings

    # 角色自带的世界书
    book = norm_world_entries(body.get("character_book"))
    budget = int(limits["character_book"])
    while book and len(jdump(book)) > budget:
        book.pop()
    fields["character_book"] = book

    # 音色（留空 = 用全局默认音色）。也允许自定义音色 URI：speech:名字:模型:ID
    voice = trim(body.get("voice"), 80)
    if voice and not re.fullmatch(r"[A-Za-z0-9_.\-/:]{1,80}", voice):
        return None, "音色 ID 只能包含字母、数字、下划线、短横线、点、斜杠和冒号"
    fields["voice"] = voice
    try:
        speed = float(body.get("voice_speed") or 1.0)
    except (TypeError, ValueError):
        speed = 1.0
    fields["voice_speed"] = min(4.0, max(0.25, speed))

    # 规则模式：默认跟随全局默认规则；custom 才用角色自己那份
    mode = trim(body.get("rules_mode"), 20) or "default"
    fields["rules_mode"] = "custom" if mode == "custom" else "default"
    if fields["rules_mode"] == "default":
        fields["rules"] = ""      # 不留残值，避免切回「默认」后还占着一份旧文本

    if not fields["description"] and not fields["personality"]:
        return None, "「角色设定」和「性格」至少填一个"
    return fields, None


@app.get("/api/characters")
def api_list_characters():
    return jsonify(list_chars())


@app.get("/api/characters/<cid>")
def api_get_character(cid):
    char = get_char(cid)
    if not char:
        return jsonify({"error": "角色不存在"}), 404
    return jsonify(char)


@app.post("/api/characters")
def api_create_character():
    body = request.get_json(silent=True) or {}
    fields, err = _collect_char_fields(body)
    if err:
        return jsonify({"error": err}), 400

    cid = trim(body.get("id"), 60) or new_id("char")
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,60}", cid):
        return jsonify({"error": "角色 ID 只能包含字母、数字、下划线和短横线"}), 400
    if R.hexists(K_CHARS, cid):
        return jsonify({"error": "角色 ID 已存在：%s" % cid}), 409

    char = dict(fields)
    char.update({
        "id": cid,
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "source": "user",
    })
    R.hset(K_CHARS, cid, jdump(char))
    return jsonify(char), 201


@app.put("/api/characters/<cid>")
def api_update_character(cid):
    """编辑已有角色。ID 不可改（会话靠它关联），名称等字段可改。"""
    char = get_char(cid)
    if not char:
        return jsonify({"error": "角色不存在"}), 404

    body = request.get_json(silent=True) or {}
    fields, err = _collect_char_fields(body)
    if err:
        return jsonify({"error": err}), 400

    renamed = fields["name"] != char.get("name")
    char.update(fields)
    char["id"] = cid                                   # 防止体重带 id 覆盖
    char["created_at"] = char.get("created_at") or now_iso()
    char["updated_at"] = now_iso()
    char.setdefault("source", "user")
    R.hset(K_CHARS, cid, jdump(char))

    # 会话里存了角色名快照，改名后一并同步，否则列表里还是旧名字
    if renamed:
        for raw in R.hvals(K_CONVS):
            c = jload(raw, {})
            if c and c.get("character_id") == cid:
                c["character_name"] = char["name"]
                R.hset(K_CONVS, c["id"], jdump(c))
    return jsonify(char)


@app.delete("/api/characters/<cid>")
def api_delete_character(cid):
    if not R.hexists(K_CHARS, cid):
        return jsonify({"error": "角色不存在"}), 404
    R.hdel(K_CHARS, cid)
    # 连带清掉该角色的会话
    removed = []
    for raw in R.hvals(K_CONVS):
        c = jload(raw, {})
        if c.get("character_id") == cid:
            removed.append(c["id"])
    for conv_id in removed:
        R.hdel(K_CONVS, conv_id)
        R.delete(K_MSG % conv_id)
    return jsonify({"ok": True, "deleted_conversations": removed})


# ---------------------------------------------------------------- API：会话


@app.post("/api/conversations")
def api_create_conversation():
    body = request.get_json(silent=True) or {}
    cid = trim(body.get("character_id"), 60)
    char = get_char(cid)
    if not char:
        return jsonify({"error": "角色不存在：%s" % cid}), 404

    pid = trim(body.get("provider_id"), 40) or DEFAULT_PROVIDER
    if not get_provider(pid):
        return jsonify({"error": "未知的模型服务商：%s" % pid}), 400

    conv_id = new_id("conv")
    conv = {
        "id": conv_id,
        "character_id": cid,
        "character_name": char.get("name"),
        "title": trim(body.get("title"), 60) or (char.get("name") or "对话"),
        "provider_id": pid,
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    R.hset(K_CONVS, conv_id, jdump(conv))

    # 开场白：默认用主开场白；greeting_index=-1 随机挑一条（含备用开场白）
    greetings = [trim(char.get("first_message"), 3000)] + [
        trim(g, 3000) for g in (char.get("alternate_greetings") or [])]
    greetings = [g for g in greetings if g]
    greeting = greetings[0] if greetings else ""
    idx = body.get("greeting_index")
    if idx is not None and greetings:
        try:
            i = int(idx)
            if i == -1:
                greeting = greetings[int(time.time() * 1000) % len(greetings)]
            elif 0 <= i < len(greetings):
                greeting = greetings[i]
        except (TypeError, ValueError):
            pass
    if greeting:
        save_message(conv_id, "assistant", greeting)
    return jsonify({"conversation": conv, "messages": load_messages(conv_id)}), 201


@app.patch("/api/conversations/<conv_id>")
def api_update_conversation(conv_id):
    """改会话的模型 / 标题。"""
    conv = get_conv(conv_id)
    if not conv:
        return jsonify({"error": "会话不存在"}), 404

    body = request.get_json(silent=True) or {}
    if "provider_id" in body:
        pid = trim(body.get("provider_id"), 40)
        if not get_provider(pid):
            return jsonify({"error": "未知的模型服务商：%s" % pid}), 400
        conv["provider_id"] = pid
    if "title" in body:
        conv["title"] = trim(body.get("title"), 60) or conv.get("title")

    conv["updated_at"] = now_iso()
    R.hset(K_CONVS, conv_id, jdump(conv))
    return jsonify(conv)


@app.get("/api/conversations")
def api_list_conversations():
    want = trim(request.args.get("character_id"), 60)
    want_mode = trim(request.args.get("mode"), 20)
    out = []
    for raw in R.hvals(K_CONVS):
        c = jload(raw, {})
        if not c:
            continue
        if want and c.get("character_id") != want:
            continue
        if want_mode and c.get("mode") != want_mode:
            continue
        c["message_count"] = R.llen(K_MSG % c["id"])
        out.append(c)
    out.sort(key=lambda c: c.get("updated_at") or "", reverse=True)
    return jsonify(out)


@app.get("/api/conversations/<conv_id>")
def api_get_conversation(conv_id):
    conv = get_conv(conv_id)
    if not conv:
        return jsonify({"error": "会话不存在"}), 404
    return jsonify({"conversation": conv, "messages": load_messages(conv_id)})


@app.delete("/api/conversations/<conv_id>")
def api_delete_conversation(conv_id):
    if not R.hexists(K_CONVS, conv_id):
        return jsonify({"error": "会话不存在"}), 404
    R.hdel(K_CONVS, conv_id)
    R.delete(K_MSG % conv_id)
    return jsonify({"ok": True})


# ---------------------------------------------------------------- API：对话


def _prepare(conv_id, user_input, provider_id=None, head_only=False, voice_mode=False):
    """解析会话 + 角色 + 本轮要用的模型服务商，并组装上下文。

    voice_mode=True 只在「这一轮」额外注入口播规则（纯声音模式），
    不改任何持久化设置 —— 所以同一个角色可以打字聊，也可以开着语音聊。
    """
    conv = get_conv(conv_id)
    if not conv:
        raise ModelError("会话不存在", 404)
    char = get_char(conv.get("character_id"))
    if not char:
        raise ModelError("该会话的角色已被删除", 404)

    # 优先级：本次请求显式指定 > 会话上次选的 > 全局默认
    pid = trim(provider_id, 40) or conv.get("provider_id") or DEFAULT_PROVIDER
    pv = get_provider(pid)
    if not pv:
        raise ModelError("未知的模型服务商：%s" % pid, 400)

    st = ST()
    text = trim(user_input, int(st["max_message_chars"]))
    if not text:
        raise ModelError("消息不能为空", 400)
    history = load_messages(conv_id)
    ctx = build_context(char, st, history, text, head_only=head_only, voice_mode=voice_mode,
                        study=conv.get("study"))
    return conv, char, text, ctx, pid, pv, st, history


# 有些厂商（通义/千问、部分中转）不接受开头以外的 system 消息。
# 命中这些特征时，自动把所有附加指令并进开头那条 system 再试一次。
_SYSTEM_ORDER_HINTS = (
    "must be at the beginning", "system message must", "system 只能在开头",
    "system message is not allowed", "invalid message order",
    "messages in request are illegal",
)


def _needs_head_only(err_text):
    low = (err_text or "").lower()
    if any(h.lower() in low for h in _SYSTEM_ORDER_HINTS):
        return True
    # 兼容中文报错：提到 system 且提到开头/位置
    return "system" in low and ("开头" in low or "beginning" in low or "位置" in low)


def _touch(conv, updates=None):
    conv["updated_at"] = now_iso()
    if updates:
        conv.update(updates)
    R.hset(K_CONVS, conv["id"], jdump(conv))


@app.post("/api/chat")
def api_chat():
    body = request.get_json(silent=True) or {}
    conv_id = trim(body.get("conversation_id"), 64)
    try:
        conv, char, text, ctx, pid, pv, st, history = _prepare(
            conv_id, body.get("message"), body.get("provider_id"),
            voice_mode=bool(body.get("voice_mode")))
    except ModelError as exc:
        return jsonify({"error": str(exc)}), exc.status

    save_message(conv_id, "user", text)
    messages = ctx["messages"]
    try:
        reply, usage, model = call_model_once(pv, messages)
    except ModelError as exc:
        if not _needs_head_only(str(exc)):
            return jsonify({"error": str(exc)}), exc.status
        # 厂商不认「历史后的 system 消息」——改成全部并进开头系统提示，重试一次
        app.logger.info("检测到 system 位置限制，改用并进开头重试：%s", str(exc)[:160])
        ctx = build_context(char, st, history, text, head_only=True,
                            voice_mode=bool(body.get("voice_mode")),
                            study=conv.get("study"))
        try:
            reply, usage, model = call_model_once(pv, ctx["messages"])
        except ModelError as exc2:
            return jsonify({"error": str(exc2)}), exc2.status

    saved = save_message(conv_id, "assistant", reply)
    updates = {"provider_id": pid}
    # 会话标题用第一句用户话，方便列表里认
    if conv.get("title") in (None, "", char.get("name")):
        updates["title"] = text[:20]
    # 学馆：这一轮说完了，进度往前走一格。
    # 放在回复之后推进（而不是之前），模型看到的才是"第几步"，不是它刚该到的位置。
    study = advance_study(conv)
    if study is not None:
        updates["study"] = study
    _touch(conv, updates)
    return jsonify({"reply": saved, "usage": usage, "model": model,
                    "provider_id": pid, "provider_name": pv.get("name"),
                    "head_only": ctx.get("head_only", False),
                    "study": conv.get("study")})


@app.post("/api/chat/stream")
def api_chat_stream():
    body = request.get_json(silent=True) or {}
    conv_id = trim(body.get("conversation_id"), 64)

    def sse(event, data):
        return "event: %s\ndata: %s\n\n" % (event, jdump(data))

    try:
        conv, char, text, ctx, pid, pv, st, history = _prepare(
            conv_id, body.get("message"), body.get("provider_id"),
            voice_mode=bool(body.get("voice_mode")))
    except ModelError as exc:
        return Response(sse("error", {"error": str(exc)}), mimetype="text/event-stream",
                        status=exc.status)

    save_message(conv_id, "user", text)

    def generate():
        buf = []
        try:
            yield sse("start", {"conversation_id": conv_id, "character": char.get("name"),
                                "provider_id": pid, "model": pv.get("model")})
            msgs = ctx["messages"]
            stream = iter_model_stream(pv, msgs)
            try:
                for piece in stream:
                    buf.append(piece)
                    yield sse("delta", {"text": piece})
            except ModelError as exc:
                if buf or not _needs_head_only(str(exc)):
                    raise
                # 一个字都还没吐出来 + 是 system 位置问题 → 换兼容写法重来
                app.logger.info("流式：改用并进开头重试：%s", str(exc)[:160])
                ctx2 = build_context(char, st, history, text, head_only=True,
                                     voice_mode=bool(body.get("voice_mode")),
                                     study=conv.get("study"))
                pipe = iter_model_stream(pv, ctx2["messages"])
                for piece in pipe:
                    buf.append(piece)
                    yield sse("delta", {"text": piece})
        except ModelError as exc:
            yield sse("error", {"error": str(exc)})
            return
        except Exception as exc:                     # 连接中途断掉等
            yield sse("error", {"error": "生成中断：%s" % exc})
            return

        full = "".join(buf).strip()
        if not full:
            yield sse("error", {"error": "模型返回了空内容"})
            return
        save_message(conv_id, "assistant", full)
        updates = {"provider_id": pid}
        if conv.get("title") in (None, "", char.get("name")):
            updates["title"] = text[:20]
        study = advance_study(conv)
        if study is not None:
            updates["study"] = study
        _touch(conv, updates)
        yield sse("done", {"conversation_id": conv_id, "chars": len(full),
                           "provider_id": pid, "model": pv.get("model"),
                           "study": conv.get("study")})

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------- API：提示词设置


def _settings_patch(obj):
    """取出可保存的字段。

    兼容两种写法（历史原因，前端用第一种、导入接口用第二种）：
        {"temperature": 0.9, ...}
        {"settings": {"temperature": 0.9, ...}}
    传进来的非白名单键一律忽略。
    """
    if isinstance(obj, dict) and isinstance(obj.get("settings"), dict):
        obj = obj["settings"]
    return {k: obj[k] for k in obj if k in SETTINGS_KEYS} if isinstance(obj, dict) else {}


def _require_token():
    if settings_token_ok():
        return None
    return jsonify({"error": "需要访问口令：请带上 ?token=… 或 X-Tavern-Token 头"}), 403


@app.get("/api/settings")
def api_get_settings():
    guard = _require_token()
    if guard:
        return guard
    return jsonify(_public_settings(ST()))


def _only_overrides(norm):
    """只留下与出厂默认不同的键。

    Redis 里存「覆盖集」而不是整份快照 —— 存快照的话，以后改代码里的出厂默认，
    线上会被这份快照永远挡住、不生效（2026-10-14 踩到的坑：出厂规则改了，
    线上那份 44 键快照里还压着旧文本，导致新规则一行都进不去）。
    """
    return {k: v for k, v in norm.items() if v != DEFAULT_SETTINGS.get(k)}


@app.put("/api/settings")
def api_put_settings():
    """保存设置。

    默认**局部更新**：只覆盖传上来的字段，其余保持原值（对话页切风格就走这条）。
    带 `?mode=replace` 表示「传上来的就是全部覆盖集」—— 设置页用它，
    这样把一个字段改回出厂值时，那条旧覆盖会被一起清掉，不会残留。
    """
    guard = _require_token()
    if guard:
        return guard
    patch = _settings_patch(request.get_json(silent=True))
    if not patch:
        return jsonify({"error": "没有可保存的字段"}), 400
    replace = (request.args.get("mode") or "").strip().lower() == "replace"
    merged = {} if replace else dict(saved_settings())
    merged.update(patch)
    norm, err = apply_settings(DEFAULT_SETTINGS, merged, strict=True)
    if err:
        return jsonify({"error": err}), 400
    R.set(K_SETTINGS, jdump(_only_overrides(norm)))
    return jsonify({"ok": True, **_public_settings(load_settings())})


@app.post("/api/settings/import")
def api_import_settings():
    """整份导入（以出厂默认打底，避免继承页面上的临时改动）。"""
    guard = _require_token()
    if guard:
        return guard
    body = request.get_json(silent=True) or {}
    patch = _settings_patch(body.get("settings") if isinstance(body.get("settings"), dict) else body)
    if not patch:
        return jsonify({"error": "文件里没有可识别的设置字段"}), 400
    norm, err = apply_settings(DEFAULT_SETTINGS, patch, strict=True)
    if err:
        return jsonify({"error": err}), 400
    R.set(K_SETTINGS, jdump(_only_overrides(norm)))
    return jsonify({"ok": True, **_public_settings(load_settings())})


@app.post("/api/settings/reset")
def api_reset_settings():
    """清掉 Redis 里那份，回到 config.json + 出厂默认。"""
    guard = _require_token()
    if guard:
        return guard
    R.delete(K_SETTINGS)
    return jsonify({"ok": True, **_public_settings(load_settings())})


@app.post("/api/prompt/preview")
def api_prompt_preview():
    """用服务端真实的组装逻辑渲染一次上下文。

    前端可以传「尚未保存」的 character / settings，所以预览 = 保存后实际会发出去的东西。
    """
    body = request.get_json(silent=True) or {}
    st = load_settings()
    warnings = []

    patch = _settings_patch(body.get("settings"))
    if patch:
        st, err = apply_settings(st, patch, strict=False)
        if err:
            return jsonify({"error": err}), 400

    char_body = body.get("character")
    if isinstance(char_body, dict):
        char = {k: char_body.get(k) for k in CHAR_FIELD_KEYS}
        char["rules_mode"] = "custom" if char_body.get("rules_mode") == "custom" else "default"
    else:
        char = get_char(trim(body.get("character_id"), 60))
        if not char:
            # 一个角色都没有时也要能预览模板：拿一个空白角色凑数
            char = {"name": "（示例角色）", "description": "（示例背景）",
                    "personality": "（示例性格）", "rules_mode": "default"}
            warnings.append("没有选中角色（或角色已被删除），下面用的是一个空白示例角色。")

    if not (char.get("description") or char.get("personality")):
        warnings.append("「角色设定」和「性格」都是空的，保存时会被拦住。")

    sample = trim(body.get("message"), 2000) or "（这里是你发出去的消息）"
    conv_id = trim(body.get("conversation_id"), 64)
    history = load_messages(conv_id) if conv_id else []

    ctx = build_context(char, st, history, sample,
                        voice_mode=bool(body.get("voice_mode")))
    values = ctx["values"]
    tpl = ctx["template"]
    system_prompt = ctx["system_prompt"]
    messages = ctx["messages"]

    known = set(PH_MAIN.alias)
    unknown = sorted({m.group(0) for m in re.finditer(r"\{+[A-Za-z_][A-Za-z0-9_]*\}+", tpl)}
                     - known)
    if unknown:
        warnings.append("模板里有未识别的占位符 %s，会原样发给模型。" % " ".join(unknown))
    if "{name}" not in tpl and "{{char}}" not in tpl:
        warnings.append("模板里没有 {name}（或 {{char}}），角色名不会出现在提示词里。")
    if not values["_rules_text"]:
        warnings.append("这一轮没有注入「规则」块（角色选了「不注入」或全局默认规则为空）。")
    elif values.get("_rules_fallback"):
        warnings.append("这个角色选了「本角色单独一份规则」，但那份是空的，"
                        "已自动改用全局默认规则。想写自己的规则就去编辑页填上。")
    for t in values["_truncated"]:
        warnings.append("字段 %s 有 %d 字，超过上限 %d，注入时被截断 —— 去「字段长度上限」里调大。"
                        % (t["field"], t["actual"], t["limit"]))
    if not ctx["phi"]:
        warnings.append("「历史后指令」是空的。这一段贴在最后，是压制复述、去说明书腔最有效的位置，建议填上。")
    if ctx["authors_note"] and not ctx["authors_note_depth"] and \
            ctx["authors_note_role"] not in ("head", "merge"):
        warnings.append("写了作者注，但「插入深度」是 0，等于没插进去。")
    elif ctx["authors_note"] and ctx["authors_note_role"] == "merge" and not ctx["authors_note_depth"]:
        warnings.append("作者注的插入深度是 0，它会贴在本轮输入旁边；"
                        "想让它出现在更早的历史位置，把深度调成 2~6。")
    book = norm_world_entries(char.get("character_book"))
    book_budget = int(st["char_limits"]["character_book"])
    if book and len(jdump(book)) > book_budget:
        warnings.append("角色世界书合计 %d 字，超过上限 %d，保存时末尾条目会被丢掉。"
                        % (len(jdump(book)), book_budget))

    seg = lambda label, text: {"label": label, "chars": len(text or ""),
                               "tokens_est": estimate_tokens(text)}
    segments = [seg("系统提示词（合计）", system_prompt)]
    for label, key in (("· 世界书（前置）", "world_before"),
                       ("· 角色设定", "description"), ("· 性格", "personality"),
                       ("· 当前场景", "scenario"), ("· 世界书（后置）", "world_after"),
                       ("· 开场白", "first_message"),
                       ("· 对话示例", "examples"), ("· 规则", "_rules_only")):
        segments.append(seg(label, values.get(key)))
    if values.get("_style_text"):
        segments.append(seg("· 回复风格（%s）" % STYLE_LABELS.get(values.get("_style_key"), ""),
                            values["_style_text"]))
    if values.get("_voice_text"):
        segments.append(seg("· 纯声音模式（口播规则）", values["_voice_text"]))
    if ctx["authors_note"]:
        if ctx["authors_note_role"] == "head":
            an_label = "· 作者注（已并进开头系统提示）"
        elif ctx["authors_note_role"] == "merge":
            an_label = ("· 作者注（已并进第 %d 条历史）" % ctx["authors_note_position"]
                        if ctx["authors_note_position"] >= 0 else "· 作者注（已并进开头系统提示）")
        else:
            an_label = "· 作者注（单独一条 %s，插在第 %d 条前）" % (
                ctx["authors_note_role"], ctx["authors_note_position"])
        segments.append(seg(an_label, ctx["authors_note"]))
    if ctx["phi"]:
        if ctx["phi_role"] == "merge":
            phi_label = "· 历史后指令（已并进本轮你说的话）"
        elif ctx["phi_role"] == "head":
            phi_label = "· 历史后指令（已并进开头系统提示）"
        else:
            phi_label = "· 历史后指令（最后单独一条 %s）" % ctx["phi_role"]
        segments.append(seg(phi_label, ctx["phi"]))
    for i, m in enumerate(messages[1:], 1):
        segments.append(seg("历史/输入 #%d（%s）" % (i, m["role"]), m["content"]))

    total_chars = sum(len(m["content"]) for m in messages)
    # 多出来的那条 system 只在 phi_role 是独立消息时才存在
    extra = 1 if (ctx["phi"] and ctx["phi_role"] not in ("merge", "head")) else 0
    extra += 1 if (ctx["authors_note"] and ctx["authors_note_role"] not in
                   ("merge", "head") and ctx["authors_note_depth"]) else 0
    history_count = max(0, len(messages) - 1 - 1 - extra)
    return jsonify({
        "system_prompt": system_prompt,
        "messages": messages,
        "segments": segments,
        "template_used": tpl,
        "template_source": ctx["template_source"],
        "rules_source": values["_rules_source"],
        "rules_text": values["_rules_text"],
        "reply_style": values["_style_key"],
        "reply_style_label": STYLE_LABELS.get(values["_style_key"], ""),
        "style_text": values["_style_text"],
        "voice_mode": bool(values.get("_voice_mode")),
        "voice_text": values.get("_voice_text") or "",
        "phi": ctx["phi"], "phi_source": ctx["phi_source"], "phi_role": ctx["phi_role"],
        "authors_note": ctx["authors_note"],
        "authors_note_source": ctx["authors_note_source"],
        "authors_note_depth": ctx["authors_note_depth"],
        "authors_note_role": ctx["authors_note_role"],
        "world_hits": values["_world_hits"], "world_used": values["_world_used"],
        "world_before": values["world_before"], "world_after": values["world_after"],
        "truncated": values["_truncated"],
        "history_count": history_count,
        "total_chars": total_chars,
        "total_tokens_est": estimate_tokens("".join(m["content"] for m in messages)),
        "warnings": warnings,
    })


# ---------------------------------------------------------------- 角色卡导入导出
#
# 兼容酒馆生态的 Tavern Card V1 / V2 / V3（spec: chara_card_v2 / chara_card_v3）。
# 这样可以直接把 chub.ai / SillyTavern 上下载的卡片导进来用，也能把自己调好的导出去。


def _book_to_entries(book):
    """本地世界书 -> 酒馆 V2 character_book.entries 的标准形状。"""
    out = []
    for i, e in enumerate(book or []):
        if not isinstance(e, dict) or not (e.get("content") or "").strip():
            continue
        out.append({
            "keys": e.get("keys") or [],
            "secondary_keys": e.get("secondary_keys") or [],
            "content": e.get("content") or "",
            "name": e.get("name") or "",
            "enabled": e.get("enabled", True),
            "constant": bool(e.get("constant")),
            "selective": bool(e.get("selective")),
            "case_sensitive": bool(e.get("case_sensitive")),
            "position": e.get("position") or "before_char",
            "insertion_order": e.get("insertion_order", i * 10),
            # 酒馆用 priority 控制同类条目的先后，这里跟顺序对齐，方便往返不丢
            "priority": e.get("priority", e.get("insertion_order", i * 10)),
            "id": i,
            "extensions": {},
        })
    return out


def _char_to_card(char, version="2"):
    """角色 -> 酒馆卡片 JSON。"""
    book = _book_to_entries(char.get("character_book"))
    data = {
        "name": char.get("name") or "",
        "description": char.get("description") or "",
        "personality": char.get("personality") or "",
        "scenario": char.get("scenario") or "",
        "first_mes": char.get("first_message") or "",
        "mes_example": char.get("example_dialogs") or "",
        "creator_notes": char.get("tagline") or "",
        "system_prompt": char.get("system_prompt_template") or "",
        "post_history_instructions": char.get("post_history_instructions") or "",
        "alternate_greetings": char.get("alternate_greetings") or [],
        "tags": char.get("tags") or [],
        "creator": char.get("creator") or "",
        "character_version": char.get("character_version") or "1.0",
        # 标准 V2/V3 顶层世界书字段，SillyTavern / chub 直接认这个
        "character_book": {"name": (char.get("name") or "") + " 的世界书",
                           "entries": book, "extensions": {}},
        "extensions": {
            "tavern_local": {
                "id": char.get("id"),
                "avatar": char.get("avatar") or "",
                "tagline": char.get("tagline") or "",
                "rules": char.get("rules") or "",
                "rules_mode": char.get("rules_mode") or "default",
                "authors_note": char.get("authors_note") or "",
                "voice": char.get("voice") or "",
                "voice_speed": char.get("voice_speed"),
                "character_book": char.get("character_book") or [],
            }
        },
    }
    if version == "1":
        return {k: data[k] for k in ("name", "description", "personality",
                                     "scenario", "first_mes", "mes_example")}
    spec, ver = ("chara_card_v3", "3.0") if version == "3" else ("chara_card_v2", "2.0")
    return {"spec": spec, "spec_version": ver, "data": data}


def _card_to_char_fields(card):
    """把 V1/V2/V3 卡片拍平成本项目的角色字段（缺的给空值，不抛异常）。"""
    if not isinstance(card, dict):
        return None
    d = card.get("data") if isinstance(card.get("data"), dict) else card
    ext = d.get("extensions") if isinstance(d.get("extensions"), dict) else {}
    tl = ext.get("tavern_local") if isinstance(ext.get("tavern_local"), dict) else {}

    book = d.get("character_book")
    entries = []
    if isinstance(book, dict):
        entries = book.get("entries") or []
    elif isinstance(book, list):
        entries = book
    if not entries and isinstance(tl.get("character_book"), list):
        entries = tl["character_book"]

    rules = str(d.get("rules") or tl.get("rules") or "")
    return {
        "name": str(d.get("name") or ""),
        "description": str(d.get("description") or ""),
        "personality": str(d.get("personality") or ""),
        "scenario": str(d.get("scenario") or ""),
        "first_message": str(d.get("first_mes") or d.get("first_message") or ""),
        "example_dialogs": str(d.get("mes_example") or d.get("example_dialogs") or ""),
        "tagline": str(d.get("creator_notes") or tl.get("tagline") or ""),
        "avatar": str(tl.get("avatar") or ""),
        "system_prompt_template": str(d.get("system_prompt") or ""),
        "post_history_instructions": str(d.get("post_history_instructions") or ""),
        "authors_note": str(tl.get("authors_note") or ""),
        "alternate_greetings": [str(x) for x in (d.get("alternate_greetings") or [])
                                if str(x).strip()],
        "tags": [str(x) for x in (d.get("tags") or []) if str(x).strip()],
        "rules": rules,
        "rules_mode": "custom" if rules.strip() else "default",
        "character_book": entries,
        "voice": str(tl.get("voice") or ""),
        "voice_speed": tl.get("voice_speed") or 1.0,
    }


def _png_card(data):
    """从 PNG 的 tEXt / iTXt 块里取出角色卡 JSON（SillyTavern 的 chara / ccv3 块）。"""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return None, "不是 PNG 文件"
    found, pos = {}, 8
    while pos + 12 <= len(data):
        ln = int.from_bytes(data[pos:pos + 4], "big")
        typ = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + ln]
        if typ == b"tEXt":
            kw, _, val = chunk.partition(b"\x00")
            found[kw.decode("latin-1", "replace")] = val.decode("utf-8", "replace")
        elif typ == b"iTXt":
            try:
                kw, rest = chunk.split(b"\x00", 1)
                comp, rest = rest[:1], rest[2:]
                text = rest.split(b"\x00", 2)[-1]
                if comp == b"\x01":
                    text = zlib.decompress(text)
                found[kw.decode("latin-1", "replace")] = text.decode("utf-8", "replace")
            except Exception:
                pass
        pos += 12 + ln
        if typ == b"IEND":
            break
    for kw in ("ccv3", "chara"):
        if kw in found:
            try:
                return json.loads(base64.b64decode(found[kw]).decode("utf-8")), None
            except Exception as exc:
                return None, "卡片数据解码失败：%s" % exc
    return None, "这张 PNG 里没有角色卡数据（缺 chara / ccv3 块）"


@app.get("/api/characters/<cid>/export")
def api_export_character(cid):
    char = get_char(cid)
    if not char:
        return jsonify({"error": "角色不存在"}), 404
    v = (request.args.get("format") or "v2").lower().lstrip("v")
    if v not in ("1", "2", "3"):
        v = "2"
    r = jsonify(_char_to_card(char, v))
    r.headers["Content-Disposition"] = 'attachment; filename="%s.card.v%s.json"' % (cid, v)
    return r


@app.post("/api/characters/import")
def api_import_character():
    """导入 V1/V2/V3 卡片：JSON body（card / 原始卡片）、上传文件（PNG 或 JSON）都行。"""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        body = {}
    # 前端上传文件走 multipart/form-data，id 之类的字段在 request.form 里，别漏了
    if request.form:
        for k, v in request.form.items():
            body.setdefault(k, v)
    card = body.get("card") if isinstance(body.get("card"), dict) else None
    if card is None and isinstance(body.get("card"), str) and body["card"].strip():
        try:                                    # 允许直接粘贴卡片 JSON 文本
            parsed = json.loads(body["card"])
            card = parsed if isinstance(parsed, dict) else None
        except Exception:
            card = None
    card_id = trim(body.get("id"), 60)

    if card is None and isinstance(body.get("png_base64"), str):
        try:
            card, err = _png_card(base64.b64decode(body["png_base64"]))
        except Exception as exc:
            return jsonify({"error": "PNG 解码失败：%s" % exc}), 400
        if err:
            return jsonify({"error": err}), 400

    up = request.files.get("file")
    if card is None and up is not None:
        raw = up.read()
        if raw[:8] == b"\x89PNG\r\n\x1a\n":
            card, err = _png_card(raw)
            if err:
                return jsonify({"error": err}), 400
        else:
            try:
                card = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                return jsonify({"error": "文件既不是 PNG 也不是合法 JSON：%s" % exc}), 400

    if card is None and isinstance(body.get("data"), dict):
        card = body
    if card is None:
        return jsonify({"error": "没找到卡片数据（用 card 字段传 JSON，或上传 PNG / JSON 文件）"}), 400

    src = _card_to_char_fields(card)
    if not src:
        return jsonify({"error": "卡片格式看不懂"}), 400

    if not card_id:
        tl = ((card.get("data") or card).get("extensions") or {}).get("tavern_local") or {}
        cand = trim(tl.get("id") if isinstance(tl, dict) else "", 60)
        card_id = cand if cand and re.fullmatch(r"[A-Za-z0-9_\-]{1,60}", cand) else new_id("char")
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,60}", card_id):
        return jsonify({"error": "角色 ID 只能包含字母、数字、下划线和短横线"}), 400
    if R.hexists(K_CHARS, card_id):
        return jsonify({"error": "角色 ID 已存在：%s（换个 id 再导）" % card_id}), 409

    fields, err = _collect_char_fields(src)
    if err:
        return jsonify({"error": "卡片内容不合格：%s" % err}), 400

    char = dict(fields)
    char.update({"id": card_id, "created_at": now_iso(), "updated_at": now_iso(),
                 "source": "import"})
    R.hset(K_CHARS, card_id, jdump(char))
    return jsonify(char), 201


# ---------------------------------------------------------------- API：生图 / 语音


@app.post("/api/portrait/prompt")
def api_portrait_prompt():
    """只拼提示词、不出图 —— 编辑页里先看看会发什么出去（不花钱）。"""
    body = request.get_json(silent=True) or {}
    st = ST()
    char_body = body.get("character")
    if isinstance(char_body, dict):
        char = {k: (char_body.get(k) or "") for k in
                ("name", "tagline", "description", "personality", "scenario")}
    else:
        char = get_char(trim(body.get("character_id"), 60)) or {}
    return jsonify({
        "prompt": trim(body.get("prompt"), 4000)
                  or build_image_prompt(char, st, trim(body.get("style"), 200)),
        "negative_prompt": st.get("image_negative_prompt") or "",
        "model": st.get("image_model"), "size": st.get("image_size"),
        "provider": (pick_media_provider(st.get("image_provider")) or {}).get("id"),
    })


@app.post("/api/portrait")
def api_portrait():
    """生成角色头像 / 立绘。

    可以传「还没保存」的 character，所以编辑页里改完字段能直接试出一张图看看。
    """
    body = request.get_json(silent=True) or {}
    st = ST()
    pv = pick_media_provider(st.get("image_provider"))
    if not pv:
        return jsonify({"error": "没有可用的服务商"}), 400

    char_body = body.get("character")
    if isinstance(char_body, dict):
        char = {k: (char_body.get(k) or "") for k in
                ("name", "tagline", "description", "personality", "scenario")}
        char["id"] = trim(body.get("character_id"), 60) or char.get("name") or "char"
    else:
        char = get_char(trim(body.get("character_id"), 60))
        if not char:
            return jsonify({"error": "角色不存在"}), 404

    style = trim(body.get("style"), 200)
    prompt = trim(body.get("prompt"), 4000) or build_image_prompt(char, st, style)
    if not prompt:
        return jsonify({"error": "提示词是空的，检查一下「生图提示词模板」"}), 400

    try:
        url, seed, model, spent = generate_image(
            pv, st, prompt, trim(body.get("size"), 20) or None)
        saved, fname = save_portrait(url, char.get("id") or "char",
                                     st.get("image_keep_files"))
    except ModelError as exc:
        return jsonify({"error": str(exc)}), exc.status
    return jsonify({"url": saved, "file": fname, "prompt": prompt, "seed": seed,
                    "model": model, "seconds": round(spent, 1), "provider": pv.get("id"),
                    "negative_prompt": st.get("image_negative_prompt") or "",
                    "note": "图片已存到服务器 static/portraits，可直接设为头像"})


@app.get("/api/voices")
def api_voices():
    st = ST()
    return jsonify({"voices": TTS_VOICES, "default": st.get("tts_default_voice"),
                    "format": st.get("tts_format"), "max_chars": st.get("tts_max_chars")})


@app.post("/api/tts")
def api_tts():
    """把一段文字念出来。返回音频字节流，前端直接用 <audio> 播。"""
    body = request.get_json(silent=True) or {}
    st = ST()
    pv = pick_media_provider(st.get("tts_provider"))
    if not pv:
        return jsonify({"error": "没有可用的服务商"}), 400
    text = body.get("text") or ""
    if not text.strip():
        return jsonify({"error": "没有可朗读的文字"}), 400

    voice = trim(body.get("voice"), 80)
    speed = body.get("speed")
    if isinstance(speed, str):
        try:
            speed = float(speed)
        except ValueError:
            speed = None
    if not voice and body.get("character_id"):
        c = get_char(trim(body["character_id"], 60)) or {}
        voice = c.get("voice") or ""
        if speed is None:
            speed = c.get("voice_speed")

    clean = clean_tts_text(text, bool(st.get("tts_strip_actions")))
    if not clean:
        return jsonify({"error": "去掉动作描写后没有剩下可朗读的内容"}), 400
    try:
        audio, n = synth_speech(pv, st, clean, voice=voice, speed=speed,
                                fmt=trim(body.get("format"), 10) or None)
    except ModelError as exc:
        return jsonify({"error": str(exc)}), exc.status

    mime = {"mp3": "audio/mpeg", "wav": "audio/wav", "opus": "audio/ogg",
            "pcm": "audio/L16"}.get(st.get("tts_format"), "audio/mpeg")
    resp = Response(audio, mimetype=mime)
    resp.headers["X-TTS-Segments"] = str(n)
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ---------------------------------------------------------------- API：测试台
# 全部「无状态」：不带角色、不落库、不改设置。
# 参数只作用在这一次请求上（临时副本），所以可以放心乱试。

PG_MAX_MESSAGES = 60          # 单次最多带几条历史
PG_MAX_CHARS = 20000          # 单条消息 / system 的字符上限
PG_SAMPLING = {               # 键 -> (下限, 上限, 是否取整)
    "temperature": (0.0, 2.0, False),
    "top_p": (0.0, 1.0, False),
    "max_tokens": (1, 32000, True),
}


def _pg_provider(pid):
    """取服务商；传空就用默认的。"""
    return get_provider(trim(pid, 60) or DEFAULT_PROVIDER)


def _pg_messages(body):
    """把前端传来的裸对话拼成 messages —— 只有可选的 system + user/assistant。"""
    out = []
    sysmsg = trim(body.get("system"), PG_MAX_CHARS)
    if sysmsg:
        out.append({"role": "system", "content": sysmsg})
    raw = body.get("messages")
    if isinstance(raw, list):
        for m in raw[-PG_MAX_MESSAGES:]:
            if not isinstance(m, dict):
                continue
            role, content = m.get("role"), m.get("content")
            if role not in ("user", "assistant") or not isinstance(content, str):
                continue
            text = content.strip()
            if text:
                out.append({"role": role, "content": text[:PG_MAX_CHARS]})
    return out


def _pg_settings(body):
    """拿全局设置做底，把这次请求里带的采样参数覆盖上去（越界会被夹到范围内）。"""
    st = dict(ST())
    for key, (lo, hi, as_int) in PG_SAMPLING.items():
        val = body.get(key)
        if val is None or val == "":
            continue
        try:
            num = float(val)
        except (TypeError, ValueError):
            continue
        num = max(lo, min(hi, num))
        st[key] = int(num) if as_int else num
    return st


def _pg_usage_slim(usage):
    """只挑几个认得的字段，别把厂商的各种私有计费字段透出去。"""
    if not isinstance(usage, dict):
        return {}
    return {k: usage[k] for k in
            ("prompt_tokens", "completion_tokens", "total_tokens") if k in usage}


@app.post("/api/playground/chat")
def api_pg_chat():
    """非流式裸对话。body: {provider_id?, system?, messages[], temperature?, max_tokens?, top_p?}"""
    body = request.get_json(silent=True) or {}
    pv = _pg_provider(body.get("provider_id"))
    if not pv:
        return jsonify({"error": "未知的服务商：%s" % trim(body.get("provider_id"), 60)}), 400
    msgs = _pg_messages(body)
    if not any(m["role"] != "system" for m in msgs):
        return jsonify({"error": "没有可发送的消息"}), 400
    st = _pg_settings(body)
    t0 = time.time()
    try:
        reply, usage, model = call_model_once(pv, msgs, st=st)
    except ModelError as exc:
        return jsonify({"error": str(exc)}), exc.status
    return jsonify({
        "reply": reply, "usage": _pg_usage_slim(usage), "model": model,
        "provider_id": pv["id"], "provider_name": pv.get("name"),
        "seconds": round(time.time() - t0, 2),
        "sent_messages": len(msgs),
        "temperature": st["temperature"], "max_tokens": st["max_tokens"],
    })


@app.post("/api/playground/chat/stream")
def api_pg_chat_stream():
    """流式裸对话，事件与 /api/chat/stream 一致：start / delta / error / done。"""
    body = request.get_json(silent=True) or {}
    pv = _pg_provider(body.get("provider_id"))

    def sse(event, data):
        return "event: %s\ndata: %s\n\n" % (event, jdump(data))

    if not pv:
        return Response(sse("error", {"error": "未知的服务商"}), mimetype="text/event-stream")
    msgs = _pg_messages(body)
    if not any(m["role"] != "system" for m in msgs):
        return Response(sse("error", {"error": "没有可发送的消息"}),
                        mimetype="text/event-stream")
    st = _pg_settings(body)

    def generate():
        buf = []
        t0 = time.time()
        try:
            yield sse("start", {"provider_id": pv["id"], "model": pv.get("model")})
            for piece in iter_model_stream(pv, msgs, st=st):
                buf.append(piece)
                yield sse("delta", {"text": piece})
        except ModelError as exc:
            yield sse("error", {"error": str(exc)})
            return
        except Exception as exc:
            yield sse("error", {"error": "生成中断：%s" % exc})
            return
        full = "".join(buf).strip()
        if not full:
            yield sse("error", {"error": "模型返回了空内容"})
            return
        yield sse("done", {"chars": len(full), "seconds": round(time.time() - t0, 2),
                           "provider_id": pv["id"], "model": pv.get("model")})

    return Response(generate(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/playground/image")
def api_pg_image():
    """无角色生图：只给提示词就出图，方便试各家模型 / 各种措辞。

    body: {prompt, negative_prompt?, size?, style?}
    """
    body = request.get_json(silent=True) or {}
    st = ST()
    pv = pick_media_provider(st.get("image_provider"))
    if not pv:
        return jsonify({"error": "没有可用的服务商（检查设置页第 8 节）"}), 400

    prompt = trim(body.get("prompt"), 4000)
    if not prompt:
        return jsonify({"error": "先写点提示词"}), 400

    size = trim(body.get("size"), 20) or None
    if size and size not in IMAGE_SIZES:
        return jsonify({"error": "不支持的尺寸：%s" % size}), 400

    # 负向提示词允许这次单独覆盖（不传就用设置页里那份）
    st_use = dict(st)
    neg = body.get("negative_prompt")
    if isinstance(neg, str) and neg.strip():
        st_use["image_negative_prompt"] = neg.strip()[:4000]

    try:
        url, seed, model, spent = generate_image(pv, st_use, prompt, size)
        saved, fname = save_portrait(url, "probe", st.get("image_keep_files"))
    except ModelError as exc:
        return jsonify({"error": str(exc)}), exc.status
    return jsonify({
        "url": saved, "file": fname, "prompt": prompt, "seed": seed, "model": model,
        "seconds": round(spent, 1), "provider": pv.get("id"),
        "negative_prompt": st_use.get("image_negative_prompt") or "",
        "size": size or st.get("image_size"),
    })


# ---------------------------------------------------------------- API：小说扮演
#
# 「上传一篇小说 → 解析出角色 → 挑一个开聊，故事还能往下走」。
#
# 设计上不新造一套对话引擎：把小说**翻译成角色卡**，之后复用现有全套链路
# （角色卡 / 世界书 / 风格档 / 音色 / 纯声音模式 全都自动可用）。
#
# 两步式，中间不落库：
#   ① /api/novel/analyze  把节选交给模型，要一份严格 JSON（世界观 + 场景 + 角色表）
#   ② /api/novel/create   用户改完、勾选完，再落成真正的角色卡
# 中间那一步是留给人的 —— 模型的抽取一定有偏差，先看再建比直接生成六张卡好。

NOVEL_MAX_INPUT = 400000        # 一次最多接收多少字（挡一下误传的超大文件）


def novel_sampling(text, budget):
    """从长文里取「开头 + 中间 + 结尾」三段，拼成一份节选。返回 (节选, 是否截断)。

    整篇小说不可能塞进上下文（动辄几十万字），所以做一次有偏采样：
      开头（一半预算）—— 世界观、时代背景、主角基本都在这里
      中间（三成）    —— 常在推进中出现第二主角、对手、关键配角
      结尾（两成）    —— 往往就是「当前局势」，做场景最合适
    比例是拍的，但比「只取前 N 字」强得多：后者整本后半部的角色一个都抽不到。
    """
    text = re.sub(r"[ \t\u3000]+", " ", (text or "").replace("\r\n", "\n").replace("\r", "\n"))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    n = len(text)
    budget = max(500, int(budget or 1))
    if n <= budget:
        return text, False

    head = int(budget * 0.5)
    mid = int(budget * 0.3)
    tail = budget - head - mid
    c0 = max(0, (n - mid) // 2)
    parts = [("开头部分", text[:head]), ("中间部分", text[c0:c0 + mid])]
    if tail > 100:
        parts.append(("结尾部分", text[-tail:]))
    joined = "\n\n".join("【小说节选 · %s】\n%s" % (label, body) for label, body in parts)
    return joined, True


def _parse_json_block(text):
    """从模型回复里扣出一个 JSON 对象。

    模型在这件事上普遍不老实：包 ```json 围栏、前面加一句「好的，以下是分析」、
    或者在 JSON 后面再唠两句。所以按四级容错来，全部失败才认输。
    """
    if not text:
        return None
    t = text.strip()
    candidates = []
    m = re.search(r"```(?:json)?\s*(.+?)```", t, re.S)
    if m:
        candidates.append(m.group(1).strip())
    candidates.append(t)
    # 见过的一种畸形：引号被「双写」（"": ""key":""）。成因是反重复惩罚在惩罚
    # JSON 必需的引号字符（见 analyze 里把惩罚归零的那段注释）。这一条修法很窄 ——
    # 只动「两个引号紧挨着一个标识符再跟引号」这种形状，不会误伤正常内容。
    dedup = re.sub(r'""([A-Za-z_][A-Za-z0-9_]*)":', r'"\1":', t)
    if dedup != t:
        candidates.insert(0, dedup)

    for cand in candidates:
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
        start, end = cand.find("{"), cand.rfind("}")
        if 0 <= start < end:
            try:
                obj = json.loads(cand[start:end + 1])
                if isinstance(obj, dict):
                    return obj
            except Exception:
                pass

    # 最后一招：从每一个 { 试 raw_decode（能处理「JSON 后面跟一段解释」）
    dec = json.JSONDecoder()
    for i, ch in enumerate(t):
        if ch != "{":
            continue
        try:
            obj, _ = dec.raw_decode(t[i:])
            if isinstance(obj, dict) and obj:
                return obj
        except Exception:
            continue
    return None


def _norm_novel(data, char_limit, limits):
    """把模型给的 JSON 收拾成可直接建卡的形状：缺字段补空、多字段丢掉、逐项截断。"""
    if not isinstance(data, dict):
        return None

    def s(key, n):
        v = data.get(key)
        return trim(v if isinstance(v, str) else "", n)

    characters = []
    raw = data.get("characters")
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            name = trim(item.get("name"), limits["name"])
            if not name:
                continue
            characters.append({
                "name": name,
                "tagline": trim(item.get("tagline"), limits["tagline"]),
                "avatar": trim(item.get("avatar"), 8) or "📖",
                "description": trim(item.get("description"), limits["description"]),
                "personality": trim(item.get("personality"), limits["personality"]),
                "speech": trim(item.get("speech"), 2000),
                "first_message": trim(item.get("first_message"), limits["first_message"]),
            })
            if len(characters) >= char_limit:
                break
    if not characters:
        return None
    return {
        "title": s("title", 60) or "未命名小说",
        "genre": s("genre", 24),
        "world": s("world", 4000),
        "scenario": s("scenario", limits["scenario"]),
        "characters": characters,
    }


def _novel_book(world, cast_lines, cast_details, budget):
    """把世界观、在场人物、其他角色的简介整理成世界书条目。

    为什么放世界书而不是塞进 description：
      · 世界观和「还有谁在场」是常驻的，每轮都该在，用 constant 条目；
      · 其他角色的详细简介只在被提及时才需要，用关键词条目按名字触发 ——
        这样既完整又不占常驻上下文。
    预算按 character_book 的上限卡，装不下就按顺序丢尾条（不截半句）。
    """
    entries = []

    def push(content, keys=None, constant=False, name="", position="before_char"):
        nonlocal budget
        content = (content or "").strip()
        if not content:
            return
        cost = len(content) + 40
        if cost > budget:
            return
        budget -= cost
        entries.append({"keys": keys or [], "content": content, "name": name,
                        "enabled": True, "constant": bool(constant),
                        "position": position, "insertion_order": len(entries) * 10})

    if world:
        push("【世界观与背景】\n" + world, constant=True, name="世界观")
    if cast_lines:
        push("【这个故事里还有这些人】\n" + "\n".join(cast_lines),
             constant=True, name="在场人物", position="after_char")
    for name, detail in cast_details:
        push("【%s】\n%s" % (name, detail), keys=[name], name=name,
             position="after_char")
    return entries


def list_novels():
    out = []
    for raw in R.hvals(K_NOVELS):
        rec = jload(raw, {})
        if rec:
            out.append(rec)
    out.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return out


@app.get("/novel")
def page_novel():
    """小说扮演：上传一篇小说 → 解析角色 → 挑一个开聊。"""
    st = ST()
    return render_template(
        "novel.html",
        site_title=CFG["site_title"],
        model=PROVIDER_MAP[DEFAULT_PROVIDER].get("model"),
        providers=public_providers(),
        default_provider=DEFAULT_PROVIDER,
        max_chars=int(st["novel_max_chars"]),
        hard_max=NOVEL_MAX_INPUT,
        char_limit=int(st["novel_char_limit"]),
        novels=list_novels(),
    )


@app.post("/api/novel/analyze")
def api_novel_analyze():
    """把小说节选交给模型，抽出一份结构化的「世界观 + 场景 + 角色表」。不落库。"""
    body = request.get_json(silent=True) or {}
    text = body.get("text") or ""
    if not isinstance(text, str) or len(text.strip()) < 200:
        return jsonify({"error": "正文太短了 —— 至少给 200 字才判断得出角色"}), 400
    if len(text) > NOVEL_MAX_INPUT:
        return jsonify({"error": "一次最多 %d 字（这次给了 %d 字），先截一段再试"
                        % (NOVEL_MAX_INPUT, len(text))}), 413

    pid = trim(body.get("provider_id"), 60) or DEFAULT_PROVIDER
    pv = get_provider(pid)
    if not pv:
        return jsonify({"error": "未知的模型服务商：%s" % pid}), 400

    st = ST()
    budget = int(st["novel_max_chars"])
    limit = int(st["novel_char_limit"])
    excerpt, truncated = novel_sampling(text, budget)

    system = (st.get("novel_extract_prompt") or "").strip() or DEFAULT_NOVEL_PROMPT
    # 把角色数量要求放在最后再说一遍 —— 用户改过提示词也不会漏掉这条
    system += ("\n\n补充要求：characters 最多 %d 个，多余的不要输出。" % limit)

    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": "以下是小说节选：\n\n" + excerpt},
    ]
    # 抽取任务跟聊天不是一回事：聊天回 300 字就够，这里是「世界观 + 场景 + 6 个角色」
    # 一次性吐出来，正常三四千字。所以单开一份采样参数：
    # 直接在 provider 副本上钉 max_tokens —— api_payload 里 provider 的值优先级更高，
    # 不这么写的话，服务商在 config.json 里钉过的短上限（deepseek 900 / aigo 700）
    # 会把 JSON 从中间切断，而且截断的 JSON 是解析不出来的（2026-10-15 线上实测踩到）。
    pv_use = dict(pv)
    pv_use["max_tokens"] = max(6000, int(pv.get("max_tokens") or 0), int(st["max_tokens"]) * 4)
    pv_use["temperature"] = 0.6
    pv_use["request_timeout"] = max(120, int(pv.get("request_timeout") or 0))
    # 反重复惩罚必须归零。这两个参数是为「聊天不要车轱辘话」调的（全局默认 0.5 / 0.3），
    # 但 JSON 恰恰是**结构高度重复**的文本 —— 满屏的 " 、: 、, 和重复的字段名。
    # 带着惩罚跑，模型会开始躲开这些必需字符：实测输出成了
    #   ..."speech": "", "avatar": "", ""first_message":""}]}
    # （引号重复、字段留空），整段没法解析。2026-10-15 定位：同样的 prompt 直连
    # （不带惩罚）输出完全正常，带上就崩。
    pv_use["frequency_penalty"] = 0
    pv_use["presence_penalty"] = 0

    t0 = time.time()
    try:
        raw, usage, model = call_model_once(pv_use, messages, st=st)
    except ModelError as exc:
        return jsonify({"error": str(exc)}), exc.status
    spent = time.time() - t0

    data = _parse_json_block(raw)
    novel = _norm_novel(data, limit, st["char_limits"])
    if not novel:
        # 区分「被切断了」和「格式跑偏了」—— 两种的解法完全不同，
        # 不然用户只会拿到一句没用的「请重试」。
        cut_off = raw.count("{") > raw.count("}") or raw.count("[") > raw.count("]")
        hint = ("看起来 JSON 被从中间切断了（括号没配平）—— 一般是一次要输出的东西太长。"
                "可以先把「最多解析角色数」调到 2~3，或把「节选上限」调小，再试一次。"
                if cut_off else
                "模型没有按 JSON 格式回答。可以把「小说解析提示词」里的格式要求再写明确些，"
                "或换一个更听话的模型重试。")
        return jsonify({
            "error": "解析失败：" + hint,
            "hint": hint,
            "truncated_output": cut_off,
            "raw_head": raw[:1200],
        }), 502

    warnings = []
    if truncated:
        warnings.append("原文 %d 字，只送进去了 %d 字（开头 / 中间 / 结尾各取一段）——"
                        "没抽到的角色可能是被采样漏掉的，可以去设置页调大「节选上限」。"
                        % (len(text), len(excerpt)))
    if len(novel["characters"]) >= limit:
        warnings.append("抽到了上限 %d 个角色，可能还有没列出来的；"
                        "想多要几个就去设置页调大「最多解析角色数」。" % limit)
    for c in novel["characters"]:
        if not c["first_message"]:
            warnings.append("「%s」没有开场白，进对话后是空的，建议补一句。" % c["name"])
            break

    return jsonify({
        "novel": novel,
        "meta": {
            "chars_in": len(text), "chars_used": len(excerpt), "sampled": truncated,
            "provider_id": pid, "provider_name": pv.get("name"), "model": model,
            "seconds": round(spent, 1), "usage": usage,
        },
        "warnings": warnings,
    })


@app.post("/api/novel/create")
def api_novel_create():
    """把用户确认过的角色落成真正的角色卡。返回创建出来的 ID，前端据此跳转对话。"""
    body = request.get_json(silent=True) or {}
    st = ST()
    limits = st["char_limits"]

    novel = body.get("novel") if isinstance(body.get("novel"), dict) else {}
    chars_in = body.get("characters")
    if not isinstance(chars_in, list) or not chars_in:
        return jsonify({"error": "没有勾选任何角色"}), 400

    title = trim(novel.get("title"), 60) or "未命名小说"
    genre = trim(novel.get("genre"), 24)
    world = trim(novel.get("world"), 4000)
    scenario = trim(novel.get("scenario"), limits["scenario"])

    # 先整理出「要建的这一批」，后面的世界书要靠它算「还有谁在场」
    picked = []
    for item in chars_in:
        if not isinstance(item, dict):
            continue
        name = trim(item.get("name"), limits["name"])
        if not name:
            continue
        picked.append({
            "name": name,
            "tagline": trim(item.get("tagline"), limits["tagline"]),
            "avatar": trim(item.get("avatar"), 8) or "📖",
            "description": trim(item.get("description"), limits["description"]),
            "personality": trim(item.get("personality"), limits["personality"]),
            "speech": trim(item.get("speech"), 2000),
            "first_message": trim(item.get("first_message"), limits["first_message"]),
        })
    if not picked:
        return jsonify({"error": "勾选的角色都没有名字"}), 400

    cast_lines = []
    for c in picked:
        tag = c["tagline"] or (c["description"][:24] if c["description"] else "")
        cast_lines.append("· %s —— %s" % (c["name"], tag))
    cast_details = [(c["name"], c["description"]) for c in picked if c["description"]]

    book_budget = int(limits["character_book"])
    book = _novel_book(world, cast_lines, cast_details, book_budget)

    book_id = trim(body.get("book_id"), 60)
    if book_id and not re.fullmatch(r"[A-Za-z0-9_\-]{1,60}", book_id):
        book_id = ""
    book_id = book_id or new_id("book")

    created = []
    for c in picked:
        cid = new_id("char")
        # 「说话方式」并进性格：它决定腔调，是小说角色最容易演成通用语气的那个坑，
        # 而 personality 是模型一定会读到的地方（description 太长时可能被别的信息压住）
        personality = c["personality"]
        if c["speech"]:
            extra = "【说话方式】\n" + c["speech"]
            personality = (personality + "\n\n" + extra) if personality else extra
        personality = personality[:limits["personality"]]

        char = {
            "name": c["name"],
            "tagline": c["tagline"] or ("《%s》中的人物" % title),
            "avatar": c["avatar"],
            "description": c["description"],
            "personality": personality,
            "scenario": scenario,
            "first_message": c["first_message"],
            "example_dialogs": "",
            "alternate_greetings": [],
            "post_history_instructions": "",
            "authors_note": "",
            "character_book": book,
            "rules": "",
            "rules_mode": "default",
            "system_prompt_template": "",
            "voice": "",
            "voice_speed": 1.0,
            "tags": [t for t in (genre, "小说", title) if t][:10],
            "source": "novel",
            "book_id": book_id,
            "id": cid,
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }
        R.hset(K_CHARS, cid, jdump(char))
        created.append({"id": cid, "name": c["name"], "avatar": c["avatar"]})

    R.hset(K_NOVELS, book_id, jdump({
        "id": book_id,
        "title": title,
        "genre": genre,
        "world": world,
        "scenario": scenario,
        "characters": created,
        "created_at": now_iso(),
    }))
    return jsonify({"ok": True, "book_id": book_id, "title": title,
                    "created": created, "world_book_entries": len(book)}), 201


@app.get("/api/novels")
def api_list_novels():
    return jsonify(list_novels())


@app.delete("/api/novels/<book_id>")
def api_delete_novel(book_id):
    """只删这条解析记录，不动已经建好的角色卡（后者在角色页单独删）。"""
    if not R.hexists(K_NOVELS, book_id):
        return jsonify({"error": "没有这条记录"}), 404
    R.hdel(K_NOVELS, book_id)
    return jsonify({"ok": True})


# ---------------------------------------------------------------- 学馆（学堂 AI）
#
# 学馆不是第二套对话引擎，而是「给现有引擎挂一个课程状态」：
#   · 讲课的人是普通角色卡（自动建、hidden，不进酒馆列表）；
#   · 对话走原样的 /api/chat，只是会话上多一个 study 字段；
#   · build_context 读到这个字段，就把「今天这一课、第几步」并进规则块。
# 于是音色、纯语音、世界书、导出……全都还是原来那套，没有第二份实现。


def study_char_id(book_id, cast_id):
    return ("study_%s_%s" % (book_id, cast_id))[:60]


def ensure_study_char(book, cast):
    """把课程包里的人变成一张真正的角色卡。

    这样对话页、音色、纯语音、导出全部免费复用，不必为学馆再写一套。
    已存在就不覆盖 —— 用户可能在里面调过音色、改过设定。
    """
    cid = study_char_id(book["id"], cast["id"])
    old = get_char(cid)
    speech = (cast.get("speech") or "").strip()
    personality = cast.get("personality") or ""
    if speech:
        personality = "%s\n\n【说话方式】%s" % (personality, speech)
    if old:
        # 老卡片（2026-10-17 之前建的）还在用酒馆的全局规则，补成课堂规则。
        # 用版本号判断而不是无条件覆盖 —— 将来改规则能自动升级，用户调过的音色等字段不受影响。
        if old.get("rules_version") != SB.STUDY_RULES_VER:
            old["rules"] = SB.STUDY_RULES
            old["rules_mode"] = "custom"
            old["rules_version"] = SB.STUDY_RULES_VER
            # 说话方式也在规则版本里改过（2026-10-19：半文半白 → 大白话）。
            # 只在升级时重建一次，之后用户自己改的性格不再动。
            old["personality"] = personality
            old["description"] = cast.get("description") or old.get("description") or ""
            old["updated_at"] = now_iso()
            R.hset(K_CHARS, cid, jdump(old))
        return old
    char = {
        "id": cid,
        "name": cast.get("name") or "夫子",
        "avatar": cast.get("avatar") or "🧑",
        "tagline": cast.get("tagline") or "",
        "description": cast.get("description") or "",
        "personality": personality,
        "scenario": cast.get("scenario") or "",
        "first_message": "",
        "example_dialogs": "",
        "alternate_greetings": [],
        "post_history_instructions": "",
        "authors_note": "",
        "character_book": [],
        "rules": SB.STUDY_RULES,
        "rules_mode": "custom",     # 用课堂规则，不用酒馆那份（那份要求每轮带新剧情）
        "rules_version": SB.STUDY_RULES_VER,
        "system_prompt_template": "",
        "voice": "",
        "voice_speed": 1.0,
        "tags": [t for t in ((book.get("title") or ""), "学馆") if t],
        "hidden": True,             # 不进酒馆的角色列表
        "source": "study",
        "book_id": book["id"],
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    R.hset(K_CHARS, cid, jdump(char))
    return char


def study_rules(study):
    """把会话里的进度翻译成一段给模型的指令。

    这段接在风格块之后 —— 位置比角色设定靠后，所以「只做这一步」能压住风格档里
    「每轮往前带点新东西」的要求。上课和聊天的要求正好相反：聊天怕没内容，上课怕抢跑。
    """
    book = SB.get_book((study or {}).get("book"))
    if not book:
        return ""
    units = book.get("units") or []
    if not units:
        return ""
    total = len(units)
    idx = max(0, min(total - 1, int(study.get("unit") or 0)))
    unit = units[idx]

    if study.get("done"):
        return (
            "【这一册已经学完了】\n"
            "孩子已经跟着你把《%s》这一册走完了。现在不是上课，是随便聊：\n"
            "1. 他问到哪一句，就把那一句再讲一遍，可以换个说法、多举一个例子。\n"
            "2. 不要往前讲新的句子 —— 这一册就到这里，新的留给下一册。\n"
            "3. 他如果说都懂了，你就挑一句，让他用自己的话讲给你听 —— 讲得出来才算真懂。\n"
            "4. 语气轻松些，不用再一步一步地追。"
            % book["title"]
        )

    step = max(1, min(SB.STUDY_STEPS, int(study.get("step") or 1)))
    step_name = SB.STEP_NAMES[step - 1]
    steps = unit.get("steps") or [""]
    todo = steps[min(step - 1, len(steps) - 1)]

    # 开场白已经把「引出 + 念原文 + 问一句」做完了，所以第 2 步要接住他的回答，
    # 而不是再从"我来问你一件事"讲起 —— 不写清楚这一句，模型会把第 1 步再做一遍。
    opened = ""
    if step == 2:
        opened = ("\n（开场时你已经念了原文、问过他有没有类似经历 —— 那是第 1 步，不用再做。"
                  "现在从他刚才那句回答接着往下走。）\n")
    if step == SB.STUDY_STEPS:
        # 收尾老是变成"又出一道题"，于是一条课永远上不完
        opened += ("\n（这一步是收尾：**不要用问句开头，也不要再出题**。"
                   "先具体肯定他答对的地方，再补上他漏掉的那层，然后收住。）\n")

    return (
        "【今天聊的这一句】\n"
        "孩子是直接来找你聊天的 —— 不是来上课的。他问什么，你先接住、拿你自己的话说，"
        "再自然带回今天这一句上。这一课只讲《%s》里的下面这一句，别的一句都不讲。\n\n"
        "出处：%s\n"
        "原文：%s\n"
        "白话：%s\n\n"
        "现在走到第 %d 步（共 %d 步）：%s。%s\n"
        "【这一步只做这件事】\n"
        "（下面几行是给你的指令，不是台词 —— 不要把指令原文念出来，"
        "也不要用交代说明的口吻讲自己在做什么。）\n"
        "%s\n\n"
        "【纪律】\n"
        "1. 古文只许引用上面给的这一句。要举例就用孩子生活里的事。\n"
        "2. 不要提课文以外的书名、篇名、人名 —— 不确定的人物关系，一个字都不要提。\n"
        "3. 不要自己编情节：不要说「方才谁来过」「我刚收到什么消息」，不要给场景加戏。\n"
        "4. 他问到别处：先用一句话答他，然后拉回今天这一句。不许丢下这一句陪他跑题。\n"
        "5. 一次说 80~140 字，最多两段，用现在的话说（除了原文那一句）。说完停下来等他。\n"
        "6. 不要一次把四步做完。做完当前这一步就停。\n"
        "7. 这是第 %d 句，共 %d 句。"
        % (book["title"], unit.get("ref") or "", unit.get("text") or "",
           unit.get("plain") or "", step, SB.STUDY_STEPS, step_name, opened, todo,
           idx + 1, total)
    )


def study_phi(study):
    """贴在最后一条消息之后的收尾指令 —— 真正决定「这一轮讲哪一句」的是它。

    system 里的课程块提供材料（原文、白话、这一步做什么），但材料压不住历史：
    孩子和夫子已经围绕上一句聊了七八轮，模型很自然地接着聊。
    2026-10-17 线上实测：该讲「巧言令色」了，它还在讲「学而时习之」，而且自己声明
    「《学而》讲『时习』」—— 完全被历史拽住。

    PHI 的位置最靠后、权重最高，所以「这一轮只讲这一句、只做这一步」必须放这里。
    """
    book = SB.get_book((study or {}).get("book"))
    if not book:
        return ""
    units = book.get("units") or []
    if not units:
        return ""
    idx = max(0, min(len(units) - 1, int(study.get("unit") or 0)))
    unit = units[idx]

    if study.get("done"):
        return ("【最后提醒 · 课已上完】这一册已经学完。此刻不要开新课，"
                "他问到哪一句就把那一句复述一遍，别引申。")

    step = max(1, min(SB.STUDY_STEPS, int(study.get("step") or 1)))
    lead = ""
    if step == 2:
        lead = "这一课的开场白已经念过原文了，直接接着他的回答往下走。\n"
    if step == 3:
        # 实测它会在同一轮里「他缺的是哪一步？是学还是习？若只学不习呢？」连问三次，
        # 孩子根本不知道该答哪个
        lead += "这一步只出一道题，问一次就够 —— 不要连着追问，也不要自问自答。\n"
    if step == SB.STUDY_STEPS:
        lead += ("这是收尾的一步：先肯定他答对的地方，再补一句漏掉的，然后收住 —— "
                 "不要再出题。\n")
    return (
        "【最后提醒 · 现在是第 %d 课】\n"
        "这一轮要讲的只有这一句：「%s」\n"
        "%s"
        "历史里聊过的内容是他之前说过的话，不是这一轮的任务 —— 不要接着讲上一句，"
        "也不要提前讲下一句。他要是明确问起上一句，答一句就回来。\n"
        "这一轮只做第 %d 步（%s），80~140 字，用现在的话说。直接开口说，不要交代自己在干什么。"
        % (idx + 1, unit.get("text") or "", lead, step, SB.STEP_NAMES[step - 1])
    )


def advance_study(conv):
    """回复发完之后推进一格。返回新的 study（不是学馆会话就返回 None）。

    推进规则是硬的：每条课文正好四步，四步走完才换下一条，全部走完才算学完。
    模型说「学完了」不算数 —— 这正是学馆和酒馆最本质的区别
    （酒馆的「推进」是提示词软约束，会漂移；课程推进必须是状态机）。
    """
    s = (conv or {}).get("study")
    if not isinstance(s, dict) or not s.get("book"):
        return None
    if s.get("done"):
        return s
    book = SB.get_book(s["book"])
    if not book or not (book.get("units")):
        return None

    s["step"] = int(s.get("step") or 0) + 1
    if s["step"] > SB.STUDY_STEPS:
        s["step"] = 1
        s["unit"] = int(s.get("unit") or 0) + 1
    if s["unit"] >= len(book["units"]):
        s["unit"] = len(book["units"]) - 1
        s["step"] = SB.STUDY_STEPS
        s["done"] = True
    return s


def study_progress(conv, book=None):
    """给前端画进度条用的一小块。"""
    s = (conv or {}).get("study") or {}
    book = book or SB.get_book(s.get("book"))
    if not book:
        return {}
    units = book.get("units") or []
    if not units:
        return {}
    idx = max(0, min(len(units) - 1, int(s.get("unit") or 0)))
    unit = units[idx]
    step = max(1, min(SB.STUDY_STEPS, int(s.get("step") or 1)))
    return {
        "book": book["id"],
        "book_title": book["title"],
        "total": len(units),
        "unit_index": idx,
        "step": step,
        "step_total": SB.STUDY_STEPS,
        "step_name": SB.STEP_NAMES[step - 1],
        "ref": unit.get("ref") or "",
        "text": unit.get("text") or "",
        "done": bool(s.get("done")),
        "cast": s.get("cast") or "",
    }


@app.get("/api/study/books")
def api_study_books():
    return jsonify(SB.public_books())


@app.post("/api/study/start")
def api_study_start():
    """开一课。建会话 + 自动建讲师卡 + 落开场白，一次做完。"""
    body = request.get_json(silent=True) or {}
    book = SB.get_book(trim(body.get("book_id"), 40))
    if not book:
        return jsonify({"error": "没有这本书：%s" % (body.get("book_id") or "")}), 404
    cast = SB.get_cast(book, trim(body.get("cast_id"), 40)) or SB.teacher_of(book)
    if not cast:
        return jsonify({"error": "这本书还没有讲课的人"}), 400
    char = ensure_study_char(book, cast)

    pid = trim(body.get("provider_id"), 40) or STUDY_PROVIDER
    if not get_provider(pid):
        return jsonify({"error": "未知的模型服务商：%s" % pid}), 400

    units = book.get("units") or []
    conv = {
        "id": new_id("conv"),
        "character_id": char["id"],
        "character_name": char.get("name"),
        "title": "%s · 第 1 句" % book["title"],
        "provider_id": pid,
        "mode": "study",
        # 从第 2 步开始，不是第 1 步：开场白本身就是第 1 步（念原文 + 问一句），
        # 已经写进历史了。从 1 开始会让模型把"我来问你一件事"再说一遍。
        "study": {"book": book["id"], "cast": cast["id"], "unit": 0,
                  "step": 2, "done": False},
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    R.hset(K_CONVS, conv["id"], jdump(conv))

    opening = ""
    if units:
        # 第一次聊的开场用 cast["hooks"]（一句冷知识勾住人），
        # 后面几句仍用 unit["open"] —— 那些是顺着上一句往下说的，不需要再勾一次。
        hooks = cast.get("hooks") or []
        opening = (hooks[0] if hooks else "") or (units[0].get("open") or "")
    if opening:
        save_message(conv["id"], "assistant", opening)
    return jsonify({"conversation": conv, "character": char,
                    "progress": study_progress(conv, book),
                    "messages": load_messages(conv["id"])}), 201


@app.get("/api/study/progress/<conv_id>")
def api_study_progress(conv_id):
    conv = get_conv(conv_id)
    if not conv:
        return jsonify({"error": "会话不存在"}), 404
    return jsonify(study_progress(conv))


# ---- 自选主题：孩子说「我想学恐龙」，先生现备一册课 ---------------------
#
# 内置四本（论语/孟子/老子/庄子）的原文是写死在 study_books.py 里的数据，这是刻意的：
# 教育场景里编错一句经文，比讲得无聊严重得多。
# 但孩子想学的东西不可能都预置，所以「自选主题」走现场备课 ——
# 让模型按固定结构写四节微课，存进 Redis，之后跟内置书跑完全同一套引擎
# （同一个 /api/study/start、同一套四步推进、同一条对话链路）。
#
# 原文质量只能靠提示词约束（见硬规矩 1），所以自选书在前端标成「自选」，
# 让家长知道这一册是现备的。

STUDY_CUSTOM_DAILY = int(CFG.get("study_custom_daily") or 30)
K_STUDY_QUOTA = PFX + "study_custom:quota:"

STUDY_PREP_PROMPT = """你在给一门「给孩子上的十分钟微课」备课。主题由用户给出。

只输出一个 JSON 对象。不要 markdown 代码块，不要任何解释文字，不要前后缀。

JSON 结构（必须严格照这个键名）：
{
  "subtitle": "一句副标题，10~20 字",
  "blurb": "给家长看的一句话介绍，30~50 字",
  "learner_role": "孩子的身份，6~12 字，如「来听讲的学生」",
  "learner_reason": "为什么是这个身份，30~50 字",
  "units": [
    {
      "id": "1",
      "ref": "出处；不是古文就写「知识课」",
      "text": "要学的那一句",
      "plain": "大白话解释，60~100 字",
      "hook": "一个抓手，10~20 字，可留空字符串",
      "open": "先生的开场白，60~100 字",
      "steps": ["第一步的指令", "第二步的指令", "第三步的指令", "第四步的指令"]
    }
  ]
}

必须正好 4 个 units，id 依次是 1、2、3、4。

【硬规矩】
1. 如果主题属于古诗文、经典、成语典故：text 必须是**真实存在**的原文原句，ref 必须写出准确的篇名
   （例如《孟子·告子上》）。挑最短、最有名、孩子能懂的一句。
   **绝对不许自己造句冒充古文。**一时想不起确切的句子，就换一句你有把握的，不要把不确定的写成原文。
2. 如果主题是普通知识（恐龙、二十四节气、长城、海洋……）：ref 写「知识课」，
   text 写一句孩子会好奇的短句或问题，10~20 字，例如「长城到底是怎么修起来的？」。
   这种情况不要在 plain 里假装引用古书。
3. steps 的四步是固定的：
   ① 引出：给一个孩子身边的场景，念出 text，用一句话说清字面意思，最后问他一句；这一步不展开讲道理。
   ② 讲意思：把 text 拆开讲清楚，举一个孩子生活里的例子，讲完停一下。
   ③ 提个问：出一道能看出他真懂了的题（不要背诵题），只出一道，问一次。
   ④ 收个尾：先具体肯定他答对的地方，再补上他漏掉的一层，然后收住，不预告下一课。
   每条 40~80 字，写成**给老师的指令**（用「先……再……最后问他」这种口气），不要写成台词。
4. open 是第一人称的开场白：先有一个小动作（写在圆括号里），再念出 text，最后问他一个问题。
5. 四个 units 要递进，不要重复同一个点，由浅入深。
6. 全部简体中文。不要出现「AI」「模型」「提示词」「课程包」这些词。"""


def custom_book_id(topic):
    """同一个主题永远是同一本书 —— 重复说「恐龙」不会在书架上堆一排恐龙。"""
    return "custom_" + hashlib.md5(topic.encode("utf-8")).hexdigest()[:10]


def _extract_json(text):
    """从模型输出里抠出 JSON：容忍 ``` 包裹、前后废话、尾随逗号。"""
    t = (text or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t).strip()
    try:
        return json.loads(t)
    except Exception:
        pass
    i, j = t.find("{"), t.rfind("}")
    if 0 <= i < j:
        body = t[i:j + 1]
        for attempt in (body, re.sub(r",\s*([}\]])", r"\1", body)):
            try:
                return json.loads(attempt)
            except Exception:
                continue
    return None


def _norm_custom_unit(raw, i):
    """把模型给的一节课洗成课程包要的形状；缺件就丢掉，宁可少一节也不上残课。"""
    if not isinstance(raw, dict):
        return None
    text = trim(raw.get("text"), 200)
    plain = trim(raw.get("plain"), 500)
    steps = raw.get("steps")
    if not text or not plain or not isinstance(steps, list):
        return None
    steps = [trim(s, 320) for s in steps if isinstance(s, str) and s.strip()]
    if len(steps) < SB.STUDY_STEPS:
        return None
    steps = steps[:SB.STUDY_STEPS]
    open_line = trim(raw.get("open"), 420)
    if not open_line:
        open_line = "（把书翻开，推到你面前）今天讲这一句：「%s」 你先说说，你怎么理解？" % text
    return {
        "id": trim(raw.get("id"), 12) or str(i + 1),
        "ref": trim(raw.get("ref"), 60) or "知识课",
        "text": text,
        "plain": plain,
        "hook": trim(raw.get("hook"), 100),
        "steps": steps,
        "open": open_line,
    }


def build_custom_book(topic, pv):
    """让模型备一册课，返回课程包（不落库，调用方负责存）。"""
    pv2 = dict(pv)
    # 备课是「结构化输出」，反重复惩罚会惩罚 JSON 里必需的 " : , 这些 token，
    # 模型只能躲着写 —— 症状是秒返回 + 畸形键名（2026-10-15 踩过）。
    # 所以这两个惩罚必须归零，采样参数固定，max_tokens 单独放大。
    pv2["max_tokens"] = max(4096, int(pv.get("max_tokens") or 0))
    pv2["temperature"] = 0.6
    pv2["top_p"] = 0.95
    pv2["frequency_penalty"] = 0
    pv2["presence_penalty"] = 0
    pv2["request_timeout"] = max(180.0, float(pv.get("request_timeout") or 0))

    messages = [
        {"role": "system", "content": STUDY_PREP_PROMPT},
        {"role": "user", "content": "主题：%s\n\n请按上面的 JSON 结构输出，正好 4 节课。" % topic},
    ]
    text, _usage, _model = call_model_once(pv2, messages)
    data = _extract_json(text)
    if not isinstance(data, dict):
        raise ModelError("先生这次没备好（返回的不是 JSON），再说一次试试", 502)

    units = []
    for i, raw in enumerate(data.get("units") or []):
        u = _norm_custom_unit(raw, i)
        if u:
            u["id"] = str(i + 1)
            units.append(u)
    if len(units) < SB.STUDY_STEPS:
        raise ModelError("先生这次只备出 %d 节（要 4 节），再说一次试试" % len(units), 502)
    units = units[:SB.STUDY_STEPS]

    teacher = SB.custom_teacher()
    bid = custom_book_id(topic)
    return {
        "id": bid,
        "title": topic,
        "subtitle": trim(data.get("subtitle"), 40) or "自选主题",
        "emoji": "📔",
        "level": "自选主题",
        "minutes": 10,
        "blurb": trim(data.get("blurb"), 160) or ("关于「%s」的四节小课。" % topic),
        "teacher_id": teacher["id"],
        "learner_role": trim(data.get("learner_role"), 30) or "来问学的孩子",
        "learner_reason": trim(data.get("learner_reason"), 200) or "",
        "cast": [teacher],
        "units": units,
        "custom": True,
        "created_at": now_iso(),
    }


def load_study_custom_books():
    """进程起来时把自选的课程包从 Redis 捞回书架。坏数据跳过，不让它拖垮启动。"""
    try:
        raw = R.hgetall(K_STUDY_CUSTOM) or {}
    except Exception as exc:
        app.logger.warning("读自选课程包失败：%s", exc)
        return 0
    n = 0
    for item in raw.values():
        book = jload(item)
        if isinstance(book, dict) and book.get("id") and book.get("units"):
            SB.register_book(book)
            n += 1
    return n


@app.post("/api/study/custom")
def api_study_custom():
    """自选主题：现备一册课。同一个主题只备一次。"""
    body = request.get_json(silent=True) or {}
    topic = re.sub(r"\s+", " ", trim(body.get("topic"), 60)).strip()
    if len(topic) < 2:
        return jsonify({"error": "多说两个字吧，比如「唐诗」「恐龙」"}), 400
    if len(topic) > 20:
        return jsonify({"error": "有点长了，说个 20 字以内的"}), 400

    old = SB.get_book(custom_book_id(topic))
    if old:
        return jsonify({"book": SB.public_book(old), "reused": True})

    # 公开站点没有登录，备课是要花钱调模型的 —— 加一道全局日配额，
    # 免得被人当成免费的模型代理。
    day = time.strftime("%Y%m%d")
    qk = K_STUDY_QUOTA + day
    try:
        n = R.incr(qk)
        if n == 1:
            R.expire(qk, 86400)
        if n > STUDY_CUSTOM_DAILY:
            return jsonify({"error": "今天的备课次数用完了，明天再来吧"}), 429
    except Exception:
        pass

    pid = trim(body.get("provider_id"), 40) or STUDY_PROVIDER
    pv = get_provider(pid)
    if not pv:
        return jsonify({"error": "未知的模型服务商：%s" % pid}), 400

    try:
        book = build_custom_book(topic, pv)
    except ModelError as exc:
        return jsonify({"error": str(exc)}), exc.status

    try:
        R.hset(K_STUDY_CUSTOM, book["id"], jdump(book))
    except Exception as exc:
        app.logger.warning("存自选课程包失败：%s", exc)
    SB.register_book(book)
    return jsonify({"book": SB.public_book(book), "reused": False}), 201


@app.get("/api/study/custom")
def api_study_custom_list():
    """已经备过哪些自选主题 —— 书架要用。"""
    return jsonify([SB.public_book(b) for b in SB.STUDY_BOOKS if b.get("custom")])



@app.post("/api/conversations/<conv_id>/greeting")
def api_regenerate_greeting(conv_id):
    """换个开场白。只在「会话里仅有开场白」时可用，否则会破坏已有历史。"""
    conv = get_conv(conv_id)
    if not conv:
        return jsonify({"error": "会话不存在"}), 404
    char = get_char(conv.get("character_id"))
    if not char:
        return jsonify({"error": "该会话的角色已被删除"}), 404

    msgs = load_messages(conv_id)
    if len(msgs) > 1 or (msgs and msgs[0].get("role") != "assistant"):
        return jsonify({"error": "这个会话已经聊起来了，换开场白会打乱历史。"
                                 "可以先「重新开始」再换。"}), 409

    pool = [trim(char.get("first_message"), 3000)] + [
        trim(g, 3000) for g in (char.get("alternate_greetings") or [])]
    pool = [p for p in pool if p]
    if len(pool) < 2:
        return jsonify({"error": "这个角色只有一条开场白。去编辑页加几条「备用开场白」就能换了。"}), 400

    cur = msgs[0].get("content") if msgs else ""
    others = [p for p in pool if p != cur] or pool
    pick = others[int(time.time() * 1000) % len(others)]
    R.delete(K_MSG % conv_id)
    save_message(conv_id, "assistant", pick)
    _touch(conv, {})
    return jsonify({"messages": load_messages(conv_id), "greeting": pick})


# ---------------------------------------------------------------- 运维


@app.get("/healthz")
def healthz():
    st = ST()
    info = {
        "status": "ok",
        "default_provider": DEFAULT_PROVIDER,
        "providers": [
            {"id": p["id"], "model": p["model"],
             "base_url": p["base_url"],
             "api_key_configured": bool(p.get("api_key"))}
            for p in PROVIDERS
        ],
        "media": {
            "image_provider": (pick_media_provider(st.get("image_provider")) or {}).get("id"),
            "image_model": st.get("image_model"),
            "tts_provider": (pick_media_provider(st.get("tts_provider")) or {}).get("id"),
            "tts_model": st.get("tts_model"),
            "tts_voice": st.get("tts_default_voice"),
            "portraits_dir": IMAGE_DIR,
        },
    }
    try:
        R.ping()
        info["redis"] = "ok"
        info["characters"] = R.hlen(K_CHARS)
        info["conversations"] = R.hlen(K_CONVS)
        info["settings_saved"] = bool(saved_settings())
        info["settings_key"] = K_SETTINGS
    except Exception as exc:
        info["status"] = "degraded"
        info["redis"] = "error: %s" % exc
    return jsonify(info)


@app.get("/api/meta")
def api_meta():
    st = ST()
    img_pv = pick_media_provider(st.get("image_provider"))
    tts_pv = pick_media_provider(st.get("tts_provider"))
    return jsonify({
        "site_title": CFG["site_title"],
        "providers": public_providers(),
        "default_provider": DEFAULT_PROVIDER,
        "max_history": st["max_history"],
        "max_tokens": st["max_tokens"],
        "temperature": st["temperature"],
        "top_p": st["top_p"],
        "frequency_penalty": st["frequency_penalty"],
        "presence_penalty": st["presence_penalty"],
        "request_timeout": st["request_timeout"],
        "max_message_chars": st["max_message_chars"],
        "char_limits": st["char_limits"],
        "placeholders": PROMPT_PLACEHOLDERS,
        "image_placeholders": IMAGE_PLACEHOLDERS,
        "default_rules": st["default_rules"],
        "system_prompt_template": st["system_prompt_template"],
        "post_history_instructions": st["post_history_instructions"],
        "post_history_role": st["post_history_role"],
        "authors_note": st["authors_note"],
        "authors_note_depth": st["authors_note_depth"],
        "world_entries": st["world_entries"],
        "world_scan_depth": st["world_scan_depth"],
        "world_max_chars": st["world_max_chars"],
        "image": {"model": st["image_model"], "size": st["image_size"],
                  "styles": [st["image_style"]], "sizes": list(IMAGE_SIZES),
                  "provider": (img_pv or {}).get("id"),
                  "prompt_template": st["image_prompt_template"],
                  "negative_prompt": st["image_negative_prompt"]},
        "tts": {"model": st["tts_model"], "voice": st["tts_default_voice"],
                "voices": TTS_VOICES, "speed": st["tts_speed"],
                "gain": st["tts_gain"], "format": st["tts_format"],
                "max_chars": st["tts_max_chars"],
                "strip_actions": st["tts_strip_actions"],
                "provider": (tts_pv or {}).get("id")},
        "settings_storage": K_SETTINGS,
        "settings_modified": bool(saved_settings()),
    })


@app.errorhandler(404)
def e404(_):
    if request.path.startswith("/api/"):
        return jsonify({"error": "not found"}), 404
    return render_template("404.html", site_title=CFG["site_title"]), 404


@app.errorhandler(403)
def e403(_):
    if request.path.startswith("/api/"):
        return jsonify({"error": "forbidden"}), 403
    return render_template("403.html", site_title=CFG["site_title"]), 403


# 孩子自己点过的主题（自选课程包）在导入时挂回书架。
# 放在模块级而不是 __main__ 里：gunicorn / waitress 这类启动方式根本不走 __main__，
# 那样子进程的书架上会一本自选课都没有。
STUDY_CUSTOM_LOADED = load_study_custom_books()

# 汇金板块的存量份额跟着代码走（huijin_seed.json），缓存空了就灌一次。
# 同样放模块级：gunicorn 不走 __main__，不然第一个 worker 之外都是空页面。
try:
    HUIJIN_SEEDED = HJ.ensure_seeded(R, PFX)
except Exception as _exc:      # noqa: F841  —— Redis 没起来不该把整个站拖死
    HUIJIN_SEEDED = False


# ---- AI 爬虫防护端点（协议见 ai-guard-kit.js 文件头；实现见 ai_guard.py） ----
#
# 防护的本质是「搬正文」：课程原文/白话不再出现在任何首屏 HTML（书架接口只给 id+出处），
# 全文页 /study/lesson/<书id> 首屏只有一个占位块，浏览器 SDK 打分 + 工作量证明换令牌，
# 凭令牌从 <书id>.frag 取正文。curl / python requests 拿到的永远是壳。

_ESC = (lambda s: (str(s).replace("&", "&amp;").replace("<", "&lt;")
                   .replace(">", "&gt;").replace('"', "&quot;")))


def _lesson_html(book):
    """课程全文（原文 + 白话 + 出处）。只从验过令牌的 .frag 下发。"""
    parts = ['<article class="lesson">',
             "<h1>《%s》· 原文与白话</h1>" % _ESC(book["title"]),
             '<p class="lesson-note">家长阅读版 · 共 %d 句。孩子的课堂在'
             '<a href="/study">学堂</a>里，这里的文字是给孩子看的课文备份。</p>'
             % len(book.get("units") or [])]
    for i, u in enumerate(book.get("units") or [], 1):
        parts.append("<section><h2>%d · %s</h2>" % (i, _ESC(u.get("ref") or "")))
        parts.append('<blockquote>%s</blockquote>' % _ESC(u.get("text") or ""))
        parts.append("<p>%s</p></section>" % _ESC(u.get("plain") or ""))
    parts.append("</article>")
    return "\n".join(parts)


_LESSON_CSS = """
body{max-width:720px;margin:0 auto;padding:36px 20px;background:#fff8ec;
     font:16px/2 -apple-system,"Segoe UI",system-ui,"PingFang SC",sans-serif;color:#3a332c}
h1{font-size:24px;color:#d2452f} h2{font-size:17px;color:#8a6a3c;margin:26px 0 6px}
blockquote{margin:0;padding:14px 18px;background:#fffdf6;border:2px solid #f0d9ad;
           border-radius:14px;font-size:17px;font-weight:600}
.lesson-note{color:#8a8070;font-size:13.5px}
a{color:#d2452f}
"""


@app.get("/ai-guard.js")
def ai_guard_sdk():
    body, headers = GUARD.sdk_response()
    return body, 200, headers


@app.post("/__g/challenge")
def ai_guard_challenge():
    data, retry = GUARD.challenge(request)
    if data is None:
        resp = jsonify({"ok": False, "error": "rate-limit"})
        resp.status_code = 429
        resp.headers["Retry-After"] = str(retry)
        return resp
    return jsonify(data), 200, {"Cache-Control": "no-store"}


@app.post("/__g/token")
def ai_guard_token():
    # kit 自带的验证器/SDK 发 JSON 不一定带 Content-Type，必须 force 解析
    body = request.get_json(force=True, silent=True)
    status, payload = GUARD.issue_token(request, body if isinstance(body, dict) else {})
    return jsonify(payload), status, dict(GUARD.DENY_HEADERS)


@app.get("/study/lesson/<bid>")
def study_lesson(bid):
    """课程全文页。首屏只有壳；<bid>.frag 验令牌后给正文。"""
    if bid.endswith(".frag"):
        book = SB.get_book(bid[:-len(".frag")])
        if not book:
            return jsonify({"ok": False, "error": "not-found", "body": None}), 404, dict(GUARD.DENY_HEADERS)
        ok, why = GUARD.fragment(request)
        if not ok:
            return jsonify({"ok": False, "error": why, "body": None}), 403, dict(GUARD.DENY_HEADERS)
        return _lesson_html(book), 200, dict(GUARD.FRAG_HEADERS)

    book = SB.get_book(bid)
    if not book:
        return "没有这一册", 404
    frag_url = "/study/lesson/%s.frag" % book["id"]
    shell = (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>《%s》· 原文与白话</title>"
        "<style>%s</style>%s</head><body>"
        "<p><a href=\"/parents\">← 家长页</a></p>"
        "%s%s</body></html>"
        % (_ESC(book["title"]), _LESSON_CSS, GUARD.style_tag(),
           GUARD.frag_div(frag_url), GUARD.script_tag(GUARD.threshold))
    )
    return shell


if __name__ == "__main__":
    print("* 酒馆（测试版）启动中: http://%s:%s" % (CFG["host"], CFG["port"]))
    for _p in PROVIDERS:
        print("* 模型[%s%s] %s @ %s" % (
            _p["id"], " · 默认" if _p["id"] == DEFAULT_PROVIDER else "",
            _p["model"], _p["base_url"]))
    app.run(host=CFG["host"], port=int(CFG["port"]), debug=False, threaded=True)
