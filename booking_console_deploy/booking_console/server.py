#!/usr/bin/env python3
"""
挂号任务控制台 - 本地 Web 服务（仅监听 127.0.0.1）

职责：
  网页录入就诊人与挂号参数 -> 本机服务校验与脱敏 -> 调用现有两套 booking_helper.py
  -> ADB 驱动手机 -> 截图回传网页 -> AI/用户看图核对 -> 显式授权提交与支付。

合规护栏（服务端强制，网页无法绕过）：
  1. 就诊人姓名必填，且必须声明「与实际就诊人本人一致」。
  2. 证件号仅用于提交前本地核对，不落盘、不通过 ADB 输入、不写入日志。
  3. 任何疑似身份证号/银行卡号/手机号的长数字串，禁止进入 type 命令。
  4. commit 必须带 confirm=VERIFIED_BY_AI 且医生姓名与就诊人姓名齐备。
  5. pay 必须带 user_authorized=USER_EXPLICITLY_AUTHORIZED 且已选定支付方式。
  6. 不提供「申请候补」命令；不代输验证码、人脸、支付密码/指纹。
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import redis

BASE = Path(__file__).resolve().parent
ROOT = BASE.parent
HTML = BASE / "index.html"

# ---- Redis 存储（替代原 tasks.jsonl；截图二进制仍留在 shots/ 目录） ----
REDIS_URL = os.environ.get("BOOKING_REDIS_URL", "redis://127.0.0.1:6379/0")
REDIS_PREFIX = os.environ.get("BOOKING_REDIS_PREFIX", "booking:")
RESTORE_LIMIT = int(os.environ.get("BOOKING_RESTORE_LIMIT", "100"))
INDEX_KEEP = 500
R = redis.Redis.from_url(REDIS_URL, decode_responses=True,
                         socket_connect_timeout=3, socket_timeout=5)
K_TASK = REDIS_PREFIX + "task:%s"
K_INDEX = REDIS_PREFIX + "tasks"

PLATFORMS = {
    "tongren": {
        "label": "北京同仁医院",
        "helper": ROOT / "hospital_booking" / "booking_helper.py",
        "shots": ROOT / "hospital_booking" / "shots",
        "release": "每天 07:00 放当天号；15:00 放第 8 天号",
    },
    "yihao": {
        "label": "医号医院预约挂号",
        "helper": ROOT / "yihao_booking" / "booking_helper.py",
        "shots": ROOT / "yihao_booking" / "shots",
        "release": "本平台无统一公示；按目标医院官方放号规则蹲守（如同仁 07:00 当天号 / 15:00 第 8 天号）",
    },
}

# 实机实测坐标（vivo V2134A，1080x2376，2026-12-25）：
# 微信首页 → 发现 → 小程序 → 我的小程序 → 目标小程序
WECHAT_PATH = {
    "discover": (670, 2198),
    "miniapp_tab": (356, 1806),
    "my_miniapp": (855, 950),
    "entries": {
        "yihao": (428, 333),     # 京医号医院预约挂号
        "tongren": (428, 546),   # 北京同仁医院
    },
}

LOCK = threading.Lock()
TASKS = {}
SAFE_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SENSITIVE_DIGITS = re.compile(r"\d{11,19}")


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def redact(text):
    """防止证件号/长数字串进入任何持久化日志；仅豁免明确标注 serial= 的设备序列号。"""
    if not text:
        return ""
    s = str(text)
    serials = re.findall(r"serial=(\d+)", s)
    for i, v in enumerate(serials):
        s = s.replace(f"serial={v}", f"serial=__SERIAL{i}__", 1)
    s = SENSITIVE_DIGITS.sub("[REDACTED]", s)
    for i, v in enumerate(serials):
        s = s.replace(f"__SERIAL{i}__", v)
    return s


def has_sensitive_digits(text):
    return bool(SENSITIVE_DIGITS.search(str(text or "")))


def run_helper(platform, args, timeout=90):
    conf = PLATFORMS[platform]
    if not conf["helper"].exists():
        return {"ok": False, "rc": 127, "output": f"缺少底座脚本：{conf['helper']}"}
    cmd = [sys.executable, str(conf["helper"]), *args]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout)
        out = (p.stdout.decode("utf-8", "replace") + p.stderr.decode("utf-8", "replace")).strip()
        return {"ok": p.returncode == 0, "rc": p.returncode, "output": redact(out)}
    except subprocess.TimeoutExpired:
        return {"ok": False, "rc": 124, "output": "命令超时（90s），请检查手机连接与屏幕状态"}


def save_task(task):
    """把完整任务对象（已脱敏，不含证件号）写入 Redis，并维护时间索引。"""
    tid = task["id"]
    payload = json.dumps(task, ensure_ascii=False)
    epoch = datetime.now(timezone.utc).timestamp()
    with LOCK:
        R.set(K_TASK % tid, payload)
        R.zadd(K_INDEX, {tid: epoch})
        R.zremrangebyrank(K_INDEX, 0, -(INDEX_KEEP + 1))
        TASKS[tid] = task


def get_task(tid):
    """以 Redis 为准读取任务，同时刷新进程内缓存（兼容本机 Worker 回写）。"""
    raw = R.get(K_TASK % tid)
    if raw is None:
        with LOCK:
            TASKS.pop(tid, None)
        return None
    task = json.loads(raw)
    with LOCK:
        TASKS[tid] = task
    return task


def list_tasks(limit=RESTORE_LIMIT):
    ids = R.zrevrange(K_INDEX, 0, max(0, limit - 1))
    if not ids:
        return []
    raws = R.mget([K_TASK % tid for tid in ids])
    return [json.loads(x) for x in raws if x]


def append_log(task, level, message):
    entry = {"at": now(), "level": level, "message": redact(message)}
    with LOCK:
        task["logs"].append(entry)
        if len(task["logs"]) > 300:
            task["logs"] = task["logs"][-300:]
    save_task(task)  # 注意：必须在释放 LOCK 后调用（LOCK 不可重入）
    return entry


STATUS_TEXT = {
    "starting": "运行中 · 正在检查手机环境",
    "blocked": "失败 · 设备未就绪，请检查 USB 调试与亮屏解锁",
    "awaiting_miniapp": "运行中 · 正在打开小程序",
    "ready": "运行中 · 正在导航与查号",
    "awaiting_confirm": "运行中 · 已找到号源，等待核对确认",
    "awaiting_payment": "运行中 · 已生成订单，等待授权支付",
    "awaiting_user_payment": "成功 · 已拉起收银台，请本人完成支付",
    "done": "成功 · 挂号已完成",
    "success": "成功 · 挂号已完成",
    "failed": "失败 · 执行异常，请重试",
    "error": "失败 · 执行异常，请重试",
    "no_slot": "失败 · 所选专家无直接号源",
    "stopped": "失败 · 任务已停止",
}


def display_for(state):
    """页面只展示三态：成功 / 失败 / 运行中。"""
    if state in ("blocked", "failed", "error", "no_slot", "stopped", "cancelled"):
        return "failed"
    if state in ("done", "success", "awaiting_user_payment"):
        return "success"
    return "running"


def public_task(task):
    """对外输出的任务视图（不含证件号）。"""
    return {
        "id": task["id"],
        "platform": task["platform"],
        "platform_label": PLATFORMS[task["platform"]]["label"],
        "hospital": task.get("hospital", PLATFORMS[task["platform"]]["label"]),
        "patient_name": task["patient_name"],
        "id_last4": task["id_last4"],
        "mode": task["mode"],
        "keyword": task["keyword"],
        "expect_date": task["expect_date"],
        "payment_method": task["payment_method"],
        "auto_type": task["auto_type"],
        "state": task["state"],
        "display_status": display_for(task["state"]),
        "status_text": STATUS_TEXT.get(task["state"], "运行中 · 正在处理"),
        "created_at": task["created_at"],
        "logs": task["logs"],
        "latest_shot": task["latest_shot"],
        "doctor_expected": task["doctor_expected"],
    }


# 兼容旧调用名：现在统一写 Redis，任务对象本身不含证件号（只有 id_last4）
persist_task = save_task


def status_snapshot():
    serial = os.environ.get("BH_SERIAL") or "342794482300293"
    devices = ""
    try:
        p = subprocess.run(["adb", "devices"], capture_output=True, timeout=10)
        devices = p.stdout.decode("utf-8", "replace").strip()
    except Exception as e:
        devices = f"adb 不可用：{e}"
    online = any(line.strip().endswith("\tdevice")
                 for line in devices.splitlines()[1:] if "\t" in line)
    focus = ""
    ime = ""
    wake = ""
    if online:
        focus = current_focus()
        r = run_helper("tongren", ["status"], timeout=20)
        for line in r["output"].splitlines():
            if line.startswith("IME="):
                ime = line[4:]
        try:
            p = subprocess.run(["adb", "-s", serial, "shell", "dumpsys", "power"],
                               capture_output=True, timeout=10)
            wake = next((l.strip() for l in p.stdout.decode("utf-8", "replace").splitlines()
                         if "mWakefulness=" in l), "")
        except Exception:
            pass
    return {
        "adb_online": online,
        "serial": serial,
        "devices": devices,
        "focus": focus,
        "ime": ime,
        "wake": wake,
        "helpers": {k: v["helper"].exists() for k, v in PLATFORMS.items()},
        "release_rules": {k: v["release"] for k, v in PLATFORMS.items()},
    }


def current_focus():
    """优先用 topResumedActivity 识别前台组件：vivo 上 dumpsys window 常返回 mCurrentFocus=null。"""
    out = adb_shell("dumpsys", "activity", "activities")
    line = next((l.strip() for l in out.splitlines() if "topResumedActivity=" in l), "")
    m = re.search(r"(?:com|org|net)\.[\w.$/]+", line)
    if m:
        return m.group(0)
    r = run_helper("tongren", ["status"], timeout=20)
    for line in r["output"].splitlines():
        if line.startswith("FOCUS="):
            return line[6:].strip()
    return ""


def adb_shell(*args, timeout=20):
    serial = os.environ.get("BH_SERIAL") or "342794482300293"
    try:
        p = subprocess.run(["adb", "-s", serial, "shell", *args],
                           capture_output=True, timeout=timeout)
        return p.stdout.decode("utf-8", "replace").strip()
    except Exception:
        return ""


def ensure_wechat():
    """微信未在前台时自动拉起微信；返回 (started_ok, focus)。不代点小程序图标，交给看图识别。"""
    focus = current_focus()
    if "com.tencent.mm" in focus:
        return False, focus
    adb_shell("am", "start", "-n", "com.tencent.mm/.ui.LauncherUI")
    time.sleep(2.5)
    focus2 = current_focus()
    return ("com.tencent.mm" in focus2), focus2


def help_open_miniapp(platform):
    label = PLATFORMS[platform]["label"]
    return (f"微信已进入前台。下一步：微信「发现 → 小程序 → 我的小程序」（或首页下拉「最近使用」）"
            f"中点开「{label}」。该入口图标与坐标随手机界面变化，须由 AI 看图确认后点击，不盲点。")


def launch_sequence(platform, task=None):
    """打开微信并截图，供 AI 在『我的小程序』中定位目标小程序。"""
    started, focus = ensure_wechat()
    in_wechat = "com.tencent.mm" in focus
    if started:
        msg = "微信原本未打开，已自动启动微信。"
    elif in_wechat:
        msg = "微信已在前台。"
    else:
        msg = "已尝试启动微信，但未检测到微信前台，请检查设备连接或手机是否弹出授权窗口。"
    msg += f" 当前焦点：{focus or '未知'}"
    if in_wechat:
        msg += " " + help_open_miniapp(platform)
    if task:
        append_log(task, "info", msg)
    shot = run_helper(platform, ["shot", f"console_{task['id'] if task else 'launch'}_wechat"])
    shot_url = None
    if shot["ok"]:
        m = re.search(r"SHOT=(\S+)", shot["output"])
        if m:
            shot_url = f"api/shot?platform={platform}&name={Path(m.group(1)).stem}"
            if task:
                task["latest_shot"] = shot_url
                save_task(task)
    return {"opened": started, "focus": focus, "message": msg,
            "latest_shot": shot_url, "in_miniapp": "AppBrandUI" in focus,
            "miniapp_path": WECHAT_PATH}


def open_miniapp_by_path(platform, task=None):
    """按实机实测路径从微信首页点开『我的小程序』中的目标小程序；每步留证截图。"""
    focus = current_focus()
    if "LauncherUI" not in focus:
        return {"ok": False, "reason": f"当前不是微信首页（{focus}），不按固定坐标盲点",
                "latest_shot": None}
    steps = [("discover", WECHAT_PATH["discover"], 0.8),
             ("miniapp_tab", WECHAT_PATH["miniapp_tab"], 1.5),
             ("my_miniapp", WECHAT_PATH["my_miniapp"], 0.8),
             ("entry", WECHAT_PATH["entries"][platform], 1.5)]
    latest = None
    for idx, (name, (x, y), pause) in enumerate(steps):
        r = run_helper(platform, ["tap", str(x), str(y), "--pause", str(pause)])
        if not r["ok"]:
            return {"ok": False, "reason": f"第 {idx + 1} 步 {name} 执行失败：{r['output']}",
                    "latest_shot": latest}
        s = run_helper(platform, ["shot", f"console_path_{task['id'] if task else 'manual'}_{idx}_{name}"])
        if s["ok"]:
            m = re.search(r"SHOT=(\S+)", s["output"])
            if m:
                latest = f"api/shot?platform={platform}&name={Path(m.group(1)).stem}"
                if task:
                    task["latest_shot"] = latest
                    save_task(task)
        if task:
            append_log(task, "info", f"微信路径第 {idx + 1} 步 {name} coord=({x},{y})")
    focus2 = current_focus()
    ok = "AppBrandUI" in focus2
    msg = (f"已按实测路径点开「{PLATFORMS[platform]['label']}」，当前焦点：{focus2}"
           if ok else f"路径执行完毕但未检测到小程序前台：{focus2}")
    if task:
        append_log(task, "info" if ok else "warn", msg)
    return {"ok": ok, "focus": focus2, "message": msg, "latest_shot": latest}


def execute_initial(task):
    """任务提交后的自动启动序列：环境检查 -> 拉起微信 -> 截图 -> 仅在小程序的搜索框自动填入关键词。"""
    platform = task["platform"]
    append_log(task, "info", f"任务启动：{task.get('hospital', '')}（{PLATFORMS[platform]['label']}） / "
                   f"就诊人 {task['patient_name']} / "
                   f"{'专家' if task['mode'] == 'expert' else '科室或病症'}：{task['keyword']}")

    env = run_helper(platform, ["env-check"], timeout=60)
    append_log(task, "info", "环境检查：\n" + env["output"])
    if not env["ok"]:
        task["state"] = "blocked"
        append_log(task, "warn", "环境未就绪，已停止自动操作。请按上方指引开启 USB 调试、"
                   "保持亮屏解锁后重试。")
        return

    launch_seq = launch_sequence(platform, task)
    if not launch_seq["in_miniapp"]:
        append_log(task, "info", "尚未进入目标小程序，跳过关键词自动填入，避免误输入到微信聊天或搜索框。")
        task["state"] = "awaiting_miniapp"
        append_log(task, "info", "请由 AI 看图点击「我的小程序」中的目标小程序；进入后再执行自动填入或单步导航。")
        return

    shot = run_helper(platform, ["shot", f"console_{task['id']}_start"])
    if shot["ok"]:
        m = re.search(r"SHOT=(\S+)", shot["output"])
        if m:
            task["latest_shot"] = f"api/shot?platform={platform}&name={Path(m.group(1)).stem}"
        append_log(task, "info", "已截取手机当前画面，供 AI/用户核对页面。")

    auto_type_keyword(task)
    task["state"] = "ready"
    append_log(task, "info", "自动启动序列完成。下一步由 AI 看图分析并逐点导航；"
               "提交挂号与支付须在网页显式授权。")


def auto_type_keyword(task):
    """仅当焦点在小程序容器内时，才把专家/科室关键词填入当前已聚焦搜索框。"""
    platform = task["platform"]
    focus = current_focus()
    if "AppBrandUI" not in focus:
        append_log(task, "warn", "焦点不在小程序容器内，已拒绝自动填入关键词。请先从「我的小程序」打开目标小程序。")
        return False
    if not (task["auto_type"] and task["keyword"]):
        return False
    if has_sensitive_digits(task["keyword"]):
        append_log(task, "warn", "关键词含疑似敏感长数字，已拒绝自动填入。")
        return False
    if platform == "tongren":
        # 同仁小程序首页搜索框不接收直接广播，须先点开搜索页并聚焦输入框
        run_helper(platform, ["tap", "546", "356"])
        time.sleep(1.0)
        run_helper(platform, ["tap", "500", "328"])
        time.sleep(0.6)
    append_log(task, "info", "焦点已在小程序，切换 ADBKeyboard 并自动填入关键词。")
    run_helper(platform, ["ime", "adb"])
    typed = run_helper(platform, ["type", task["keyword"]])
    append_log(task, "info", "填入结果：" + typed["output"])
    shot2 = run_helper(platform, ["shot", f"console_{task['id']}_typed"])
    if shot2["ok"]:
        m = re.search(r"SHOT=(\S+)", shot2["output"])
        if m:
            task["latest_shot"] = f"api/shot?platform={platform}&name={Path(m.group(1)).stem}"
    run_helper(platform, ["ime", "restore"])
    append_log(task, "info", "已恢复用户原输入法。若截图显示搜索框仍为空，"
               "说明该小程序不接收输入法广播，可点击「历史搜索」中的同名标签或由 AI 看图定位输入。")
    return True


def create_task(payload):
    required = ["patient_name", "mode", "keyword", "identity_confirmed"]
    for k in required:
        if not str(payload.get(k, "")).strip():
            raise ValueError(f"缺少必填项：{k}")
    hospital = str(payload.get("hospital", "")).strip()
    platform = str(payload.get("platform", "")).strip()
    # 前端只按医院选择：北京同仁医院走同仁小程序底座，其余医院走京医通/医号平台底座。
    if hospital:
        platform = "tongren" if hospital == "北京同仁医院" else "yihao"
    if not platform:
        raise ValueError("请选择就诊医院")
    if platform not in PLATFORMS:
        raise ValueError("不支持的挂号平台")
    if platform == "yihao" and hospital == "北京同仁医院":
        raise ValueError("北京同仁医院请使用同仁医院底座")
    mode = str(payload["mode"]).strip()
    if mode not in ("expert", "department"):
        raise ValueError("挂号方式只能是 expert 或 department")
    if payload.get("identity_confirmed") is not True:
        raise ValueError("必须确认就诊人姓名与实际就诊人本人一致")
    patient = str(payload["patient_name"]).strip()
    if len(patient) > 20 or has_sensitive_digits(patient):
        raise ValueError("就诊人姓名格式不正确")

    id_number = str(payload.get("id_number", "")).strip()
    if id_number and not re.fullmatch(r"[0-9Xx]{15,18}", id_number):
        raise ValueError("证件号格式不正确（可留空）")
    id_last4 = id_number[-4:] if id_number else ""

    keyword = str(payload["keyword"]).strip()
    if len(keyword) > 40 or has_sensitive_digits(keyword):
        raise ValueError("专家/科室关键词不能包含长数字串")

    payment = str(payload.get("payment_method", "")).strip()
    if payment and payment not in ("医保", "微信"):
        raise ValueError("支付方式只能是医保或微信")

    tid = datetime.now().strftime("%m%d%H%M%S") + "-" + uuid.uuid4().hex[:4]
    task = {
        "id": tid,
        "platform": platform,
        "hospital": hospital or PLATFORMS[platform]["label"],
        "patient_name": patient,
        "id_last4": id_last4,
        "mode": mode,
        "keyword": keyword,
        "doctor_expected": keyword if mode == "expert" else "",
        "expect_date": str(payload.get("expect_date", "")).strip()[:20],
        "payment_method": payment,
        "auto_type": bool(payload.get("auto_type", True)),
        "state": "starting",
        "created_at": now(),
        "logs": [],
        "latest_shot": None,
    }
    save_task(task)
    threading.Thread(target=execute_initial, args=(task,), daemon=True).start()
    return task


def apply_action(task, payload):
    platform = task["platform"]
    action = str(payload.get("action", "")).strip()
    allowed = {"shot", "tap", "swipe", "back", "type", "clear", "ime", "wait",
               "commit", "pay"}
    if action not in allowed:
        raise ValueError(f"不支持的动作：{action}（候补类操作严格禁止）")

    args = []
    if action == "shot":
        name = str(payload.get("name") or f"console_{task['id']}_{int(time.time())}")
        if not SAFE_NAME.match(name):
            raise ValueError("截图名不合法")
        args = ["shot", name]
    elif action == "tap":
        args = ["tap", str(int(payload["x"])), str(int(payload["y"]))]
    elif action == "swipe":
        args = ["swipe", str(int(payload["x1"])), str(int(payload["y1"])),
                str(int(payload["x2"])), str(int(payload["y2"]))]
    elif action == "back":
        args = ["back"]
    elif action == "clear":
        args = ["clear"]
    elif action == "ime":
        act = payload.get("value", "restore")
        if act not in ("restore", "adb"):
            raise ValueError("ime 只能是 restore 或 adb")
        args = ["ime", act]
    elif action == "wait":
        args = ["wait", str(max(0.1, min(60, float(payload.get("seconds", 1)))))]
    elif action == "type":
        text = str(payload.get("text", "")).strip()
        if not text:
            raise ValueError("输入内容不能为空")
        if has_sensitive_digits(text):
            raise ValueError("拒绝输入疑似身份证号/手机号/银行卡号等敏感长数字")
        args = ["type", text]
    elif action == "commit":
        if payload.get("confirm") != "VERIFIED_BY_AI":
            raise ValueError("提交挂号必须带确认授权 confirm=VERIFIED_BY_AI")
        doctor = str(payload.get("doctor", "")).strip()
        patient = str(payload.get("patient_name", "")).strip()
        if not doctor or not patient:
            raise ValueError("提交前须同时填写医生姓名与实际就诊人姓名")
        if patient != task["patient_name"]:
            raise ValueError(f"就诊人与任务不一致：任务为 {task['patient_name']}")
        args = ["commit", str(int(payload["x"])), str(int(payload["y"])),
                "--doctor", doctor, "--slot", str(payload.get("slot", "")),
                "--confirm", "VERIFIED_BY_AI"]
        append_log(task, "audit", f"授权提交：医生={doctor} 就诊人={patient} 时段={payload.get('slot', '')}")
    elif action == "pay":
        if payload.get("user_authorized") != "USER_EXPLICITLY_AUTHORIZED":
            raise ValueError("立即支付须用户本人显式授权")
        if not task["payment_method"]:
            raise ValueError("请先在任务表单中选定支付方式（医保 / 微信）")
        args = ["pay", str(int(payload["x"])), str(int(payload["y"])),
                "--user-authorized", "USER_EXPLICITLY_AUTHORIZED"]
        append_log(task, "audit", f"授权点击立即支付：支付方式={task['payment_method']}；"
                   "拉起微信收银台后停止，密码/指纹由用户本人完成")

    result = run_helper(platform, args)
    append_log(task, "info" if result["ok"] else "warn",
               f"[{action}] rc={result['rc']} {result['output']}")
    if action == "shot" and result["ok"]:
        m = re.search(r"SHOT=(\S+)", result["output"])
        if m:
            task["latest_shot"] = f"api/shot?platform={platform}&name={Path(m.group(1)).stem}"
    if action == "commit" and result["ok"] and result["rc"] == 0:
        task["state"] = "awaiting_payment"
    if action == "pay" and result["ok"] and result["rc"] == 0:
        task["state"] = "awaiting_user_payment"
        append_log(task, "info", "已拉起微信收银台，自动化到此停止；请用户本人完成支付。")
    return result


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write("[console] " + (fmt % args) + "\n")

    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path, content_type):
        if not path.exists():
            self.send_json({"error": "file not found"}, 404)
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 200000:
            raise ValueError("请求体为空或过大")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path in ("/", "/index.html"):
                self.send_file(HTML, "text/html; charset=utf-8")
            elif u.path == "/api/status":
                self.send_json(status_snapshot())
            elif u.path == "/api/tasks":
                items = [public_task(t) for t in list_tasks()]
                self.send_json({"tasks": items})
            elif u.path.startswith("/api/tasks/"):
                tid = u.path.split("/")[3]
                t = get_task(tid)
                if not t:
                    self.send_json({"error": "任务不存在"}, 404)
                else:
                    self.send_json({"task": public_task(t),
                                    "release_rule": PLATFORMS[t["platform"]]["release"],
                                    "ai_guide": self.ai_guide(t)})
            elif u.path == "/api/shot":
                platform = q.get("platform", [""])[0]
                name = q.get("name", [""])[0]
                if platform not in PLATFORMS or not SAFE_NAME.match(name):
                    self.send_json({"error": "非法截图参数"}, 400)
                    return
                p = PLATFORMS[platform]["shots"] / f"{name}.png"
                self.send_file(p, "image/png")
            elif u.path == "/api/env-check":
                platform = q.get("platform", ["tongren"])[0]
                if platform not in PLATFORMS:
                    self.send_json({"error": "不支持的平台"}, 400)
                    return
                self.send_json(run_helper(platform, ["env-check"]))
            else:
                self.send_json({"error": "not found"}, 404)
        except Exception as e:
            self.send_json({"error": str(e)}, 500)

    @staticmethod
    def ai_guide(task):
        base = f"http://127.0.0.1:{os.environ.get('CONSOLE_PORT', '8765')}"
        return {
            "task_data": {
                "patient_name": task["patient_name"],
                "mode": task["mode"],
                "keyword": task["keyword"],
                "expect_date": task["expect_date"],
                "payment_method": task["payment_method"],
            },
            "release_rule": PLATFORMS[task["platform"]]["release"],
            "note": "AI 先 GET latest_shot 看图决策，再用 POST /api/tasks/<id>/action 执行单步；"
                    "提交挂号须 confirm=VERIFIED_BY_AI 且 patient_name 与任务一致；"
                    "支付须 user_authorized=USER_EXPLICITLY_AUTHORIZED；禁止候补与代输验证码/支付凭证。",
            "examples": [
                f"curl -s {base}/api/tasks/{task['id']} | python3 -m json.tool",
                f"curl -s -X POST {base}/api/tasks/{task['id']}/action "
                "-H 'Content-Type: application/json' -d '{\"action\":\"shot\"}'",
                f"curl -s -X POST {base}/api/tasks/{task['id']}/action "
                "-H 'Content-Type: application/json' -d '{\"action\":\"tap\",\"x\":500,\"y\":1200}'",
            ],
        }

    def do_POST(self):
        u = urlparse(self.path)
        try:
            if u.path == "/api/tasks":
                task = create_task(self.read_json())
                self.send_json({"task": public_task(task)}, 201)
            elif u.path == "/api/launch":
                data = self.read_json()
                platform = data.get("platform", "tongren")
                if platform not in PLATFORMS:
                    raise ValueError("不支持的平台")
                tid = data.get("task_id")
                task = None
                if tid:
                    task = get_task(tid)
                result = launch_sequence(platform, task)
                if data.get("auto_open"):
                    if "LauncherUI" in result["focus"]:
                        pr = open_miniapp_by_path(platform, task)
                        result.update(pr)
                        result["in_miniapp"] = bool(pr.get("ok"))
                    else:
                        result["path_note"] = "当前不在微信首页，未执行固定坐标路径"
                if task and result["in_miniapp"]:
                    auto_type_keyword(task)
                    task["state"] = "ready"
                    save_task(task)
                self.send_json({"result": result,
                                "task": public_task(task) if task else None})
            elif u.path == "/api/env-check":
                data = self.read_json()
                platform = data.get("platform", "tongren")
                if platform not in PLATFORMS:
                    raise ValueError("不支持的平台")
                self.send_json(run_helper(platform, ["env-check"]))
            elif u.path.startswith("/api/tasks/") and u.path.endswith("/action"):
                tid = u.path.split("/")[3]
                t = get_task(tid)
                if not t:
                    self.send_json({"error": "任务不存在"}, 404)
                    return
                data = self.read_json()
                data.pop("id_number", None)
                result = apply_action(t, data)
                self.send_json({"result": result, "task": public_task(t)},
                               200 if result["ok"] else 400)
            elif u.path.startswith("/api/tasks/") and u.path.endswith("/auto-type"):
                tid = u.path.split("/")[3]
                t = get_task(tid)
                if not t:
                    self.send_json({"error": "任务不存在"}, 404)
                    return
                ok = auto_type_keyword(t)
                if ok:
                    t["state"] = "ready"
                    save_task(t)
                self.send_json({"ok": ok, "task": public_task(t)})
            elif u.path.startswith("/api/tasks/") and u.path.endswith("/state"):
                tid = u.path.split("/")[3]
                t = get_task(tid)
                if not t:
                    self.send_json({"error": "任务不存在"}, 404)
                    return
                data = self.read_json()
                state = str(data.get("state", "")).strip()
                if state not in STATUS_TEXT:
                    raise ValueError("不支持的任务状态")
                t["state"] = state
                if data.get("message"):
                    append_log(t, "info", str(data["message"]))
                save_task(t)
                self.send_json({"task": public_task(t)})
            else:
                self.send_json({"error": "not found"}, 404)
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as e:
            self.send_json({"error": str(e)}, 400)
        except Exception as e:
            self.send_json({"error": f"内部错误：{e}"}, 500)


def load_recent_tasks():
    """启动时校验 Redis 连通并预热最近任务缓存；数据以 Redis 为准，不重新执行。"""
    R.ping()
    items = list_tasks()
    with LOCK:
        for t in items:
            TASKS[t["id"]] = t


def main():
    load_recent_tasks()
    port = int(os.environ.get("CONSOLE_PORT", "8765"))
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"挂号任务控制台已启动：http://127.0.0.1:{port}")
    print(f"任务数据存 Redis：{REDIS_URL} 前缀 {REDIS_PREFIX}（证件号不入库、不通过 ADB 输入）")
    print("仅监听本机回环地址。按 Ctrl+C 停止。")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
