#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""挂号任务错误分类：把常见失败收敛为可读的错误码、标题与排查建议。

设计目标：
  - Worker 写入任务 JSON 时，用结构化字段记录 error_code / error_title /
    error_hint / error_retryable / failed_at，页面直接展示，无需读长日志；
  - 历史任务（只有 state=failed + logs 文本）可通过 infer_error_code() 兜底分类；
  - 纯标准库，无第三方依赖，可被 server.py 与 redis_worker.py 同时导入。
"""

FAILURE_STATES = frozenset({"failed", "error", "no_slot", "blocked", "stopped"})

# code -> {title: 简短类型, hint: 用户排查建议, retryable: 是否可直接重试}
ERROR_TYPES = {
    "DEVICE_NOT_READY": {
        "title": "手机未就绪",
        "hint": "请检查手机数据线、USB 调试授权与亮屏解锁；重新连接后再次提交。",
        "retryable": True,
    },
    "PHONE_ENV_NOT_READY": {
        "title": "手机环境检查未通过",
        "hint": "请确认微信已登录、ADBKeyboard 已启用、ADB 与 tesseract 可用；修复后重新提交。",
        "retryable": True,
    },
    "WECHAT_NOT_READY": {
        "title": "微信无法拉起",
        "hint": "请确认手机已登录微信且未被系统限制后台；可先手动打开微信后重试。",
        "retryable": True,
    },
    "WECHAT_NAV_FAILED": {
        "title": "微信入口导航失败",
        "hint": "微信页面可能改版或停留在异常页面；请手动退到微信首页后重试。",
        "retryable": True,
    },
    "MINIAPP_NOT_FAVORITED": {
        "title": "未收藏目标小程序",
        "hint": "请在微信「发现 → 小程序 → 我的小程序」中收藏该小程序后重试。",
        "retryable": True,
    },
    "MINIAPP_ENTRY_FAILED": {
        "title": "未能进入目标小程序",
        "hint": "小程序加载失败或改版；请先手动打开一次确认可用，再重新提交。",
        "retryable": True,
    },
    "UNSAFE_KEYWORD": {
        "title": "关键词被安全规则拒绝",
        "hint": "关键词含疑似身份证/银行卡/手机号等长数字，请改用医院或专家姓名。",
        "retryable": True,
    },
    "SEARCH_INPUT_FAILED": {
        "title": "搜索关键词输入失败",
        "hint": "请确认 ADBKeyboard 已安装并启用，或在小程序历史搜索中保留该关键词后重试。",
        "retryable": True,
    },
    "NO_DIRECT_SLOT": {
        "title": "无直接号源",
        "hint": "该医生当前仅支持候补或已约满；本系统不点候补，请改选医生/日期或等放号。",
        "retryable": True,
    },
    "NO_AVAILABLE_SLOT": {
        "title": "所选日期无号",
        "hint": "逐日排查均无可用号源；请更换期望日期或医生后重试。",
        "retryable": True,
    },
    "EXPERT_NOT_FOUND": {
        "title": "未找到指定专家",
        "hint": "请核对专家姓名与该医院是否匹配，并确认该院在该平台有出诊。",
        "retryable": True,
    },
    "HOSPITAL_NOT_FOUND": {
        "title": "未找到就诊医院",
        "hint": "请核对医院名称（可尝试常用简称），确认平台已收录该医院。",
        "retryable": True,
    },
    "PLATFORM_NOT_FOUND": {
        "title": "平台未收录相关信息",
        "hint": "该平台搜索无结果；请确认医院与专家名称，或换用其他挂号渠道。",
        "retryable": True,
    },
    "EXPERT_NO_SLOT": {
        "title": "专家暂无号源",
        "hint": "该专家当前无可约号源；请更换日期/医生或等待放号后重试。",
        "retryable": True,
    },
    "YIHAO_FLOW_UNVERIFIED": {
        "title": "京医号确认流程未验证",
        "hint": "已定位到号源页，但该平台时段选择与确认流程尚未实测，为防误挂已停止；请人工在京医号完成。",
        "retryable": False,
    },
    "CONFIRM_PAGE_UNREACHED": {
        "title": "未进入确认预约页",
        "hint": "页面加载异常或改版；请人工查看小程序当前页面后重试。",
        "retryable": True,
    },
    "PATIENT_MISMATCH": {
        "title": "就诊人不一致",
        "hint": "小程序默认就诊人与提交姓名不符；请在小程序中切换或绑定正确就诊人后重试。",
        "retryable": True,
    },
    "DOCTOR_MISMATCH": {
        "title": "医生不一致",
        "hint": "确认页医生与指定专家不符；请核对专家姓名或在小程序重新选择。",
        "retryable": True,
    },
    "CONFIRM_BUTTON_MISSING": {
        "title": "未定位确认按钮",
        "hint": "页面可能改版或未加载完成；请人工核对当前页面后重试。",
        "retryable": True,
    },
    "COMMIT_FAILED": {
        "title": "提交挂号失败",
        "hint": "请先检查小程序内是否已有订单，如有请勿重复提交；确认页面正常后重试。",
        "retryable": False,
    },
    "PAY_BUTTON_MISSING": {
        "title": "未找到支付按钮",
        "hint": "订单可能未生成或页面变化；请到小程序「我的订单」核对后再决定是否重试。",
        "retryable": False,
    },
    "PAY_FAILED": {
        "title": "拉起收银台失败",
        "hint": "请在小程序内手动完成支付；如已生成订单请勿重复提交。",
        "retryable": False,
    },
    "INTERRUPTED_AFTER_SUBMIT": {
        "title": "提交或支付后中断",
        "hint": "已禁止自动重试；请人工核对小程序订单状态，避免重复挂号。",
        "retryable": False,
    },
    "TASK_INTERRUPTED": {
        "title": "任务中断且重试耗尽",
        "hint": "Worker 重启导致任务中断并已达到重试上限；请确认手机当前页面后重新提交。",
        "retryable": True,
    },
    "WORKER_ERROR": {
        "title": "系统执行异常",
        "hint": "请稍后重试；若持续出现，请查看 Worker 日志 logs/worker.log 排查。",
        "retryable": True,
    },
    "UNKNOWN": {
        "title": "未知原因失败",
        "hint": "请在小程序内人工核对当前状态后重试。",
        "retryable": True,
    },
}

# 按顺序匹配历史日志文本（先具体后宽泛）；用于兜底分类旧任务与未显式传 error_code 的调用
_LEGACY_RULES = (
    ("手机未就绪", "DEVICE_NOT_READY"),
    ("ADB 设备离线", "DEVICE_NOT_READY"),
    ("手机环境未就绪", "PHONE_ENV_NOT_READY"),
    ("无法拉起微信", "WECHAT_NOT_READY"),
    ("无法回到微信首页", "WECHAT_NOT_READY"),
    ("微信首页未稳定显示", "WECHAT_NOT_READY"),
    ("未能进入微信", "WECHAT_NAV_FAILED"),
    ("未能进入「我的小程序」", "WECHAT_NAV_FAILED"),
    ("列表中未找到目标小程序", "MINIAPP_NOT_FAVORITED"),
    ("未能进入目标小程序", "MINIAPP_ENTRY_FAILED"),
    ("目标小程序首页未正常加载", "MINIAPP_ENTRY_FAILED"),
    ("敏感长数字", "UNSAFE_KEYWORD"),
    ("搜索框", "SEARCH_INPUT_FAILED"),
    ("无「立即挂号」按钮", "NO_DIRECT_SLOT"),
    ("仅支持候补", "NO_DIRECT_SLOT"),
    ("已逐日排查", "NO_AVAILABLE_SLOT"),
    ("暂无号源可约", "EXPERT_NO_SLOT"),
    ("详情页未找到专家", "EXPERT_NOT_FOUND"),
    ("未找到专家", "EXPERT_NOT_FOUND"),
    ("未收录", "PLATFORM_NOT_FOUND"),
    ("未找到医院", "HOSPITAL_NOT_FOUND"),
    ("尚未实测", "YIHAO_FLOW_UNVERIFIED"),
    ("未能进入确认预约页", "CONFIRM_PAGE_UNREACHED"),
    ("就诊人与任务不一致", "PATIENT_MISMATCH"),
    ("医生与任务不一致", "DOCTOR_MISMATCH"),
    ("未定位「确认预约」按钮", "CONFIRM_BUTTON_MISSING"),
    ("提交挂号未执行", "COMMIT_FAILED"),
    ("未找到「立即支付」按钮", "PAY_BUTTON_MISSING"),
    ("立即支付未执行", "PAY_FAILED"),
    ("提交/支付尝试后中断", "INTERRUPTED_AFTER_SUBMIT"),
    ("重试上限", "TASK_INTERRUPTED"),
    ("Worker 异常", "WORKER_ERROR"),
)


def error_meta(code):
    """按错误码取元信息；未知码回退 UNKNOWN。"""
    meta = ERROR_TYPES.get(str(code or ""), ERROR_TYPES["UNKNOWN"])
    return {
        "title": meta["title"],
        "hint": meta["hint"],
        "retryable": meta["retryable"],
    }


def infer_error_code(message):
    """由历史日志文本推断错误码；无法归类返回 UNKNOWN。"""
    text = str(message or "")
    for needle, code in _LEGACY_RULES:
        if needle in text:
            return code
    return "UNKNOWN"


def annotate_failure(task, code=None, message=""):
    """给失败任务写入结构化错误字段，并返回最终错误码。"""
    code = str(code or "").strip()
    if code not in ERROR_TYPES:
        code = infer_error_code(message) if message else "UNKNOWN"
    meta = error_meta(code)
    task["error_code"] = code
    task["error_title"] = meta["title"]
    task["error_hint"] = meta["hint"]
    task["error_retryable"] = meta["retryable"]
    return code


def describe(task):
    """对外输出错误字段；非失败状态返回 None，历史任务按最后一条日志兜底分类。"""
    state = task.get("state")
    if state not in FAILURE_STATES:
        return None
    code = task.get("error_code")
    if not code or code not in ERROR_TYPES:
        logs = task.get("logs") or []
        last = logs[-1].get("message", "") if logs and isinstance(logs[-1], dict) else ""
        code = infer_error_code(last)
    meta = error_meta(code)
    return {
        "error_code": code,
        "error_title": meta["title"],
        "error_hint": meta["hint"],
        "error_retryable": meta["retryable"],
    }
