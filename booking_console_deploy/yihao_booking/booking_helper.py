#!/usr/bin/env python3
"""
医号医院预约挂号小程序 - AI + 脚本协同挂号底座 (v2)

参照「北京同仁医院」版底座，适配第三方多院聚合挂号平台。
设计目标：把「AI 看截图决策 + 脚本执行 ADB」的协作方式固化成可复用工具。

分工（配合协议）：
  脚本（本文件）= 执行层 + 安全护栏 + 留证 + 状态
    - 封装 ADB 原子操作，带断连重试、截图留证、输入法管理
    - 代码级约束提交类动作：确认预约需显式授权，支付默认拒绝
    - 维护流程状态与断点，支持续跑
  AI（外部决策者）= 识别层 + 决策层
    - 读脚本产出的截图，判断页面、按钮坐标、号源状态、弹窗
    - 决定调用哪个原子命令、点哪里
    - 在确认页核对医生姓名后，才授权 commit

AI 每步循环：
  1. AI 调用 `shot` -> 得到截图路径
  2. AI 看图判断 -> 决定下一步
  3. AI 调用原子命令（tap / swipe / type / back ...）
  4. 脚本执行、留证、记录状态 -> 回到第 1 步

安全边界（代码级强制）：
  - commit（确认预约）：必须带 --confirm VERIFIED_BY_AI 及医生姓名，写入授权日志。
  - pay（立即支付）：默认拒绝，须用户明确授权(--user-authorized USER_EXPLICITLY_AUTHORIZED)；
    用户要求"点立即支付"即授权。流程：点立即支付→订阅授权选拒绝→支付方式须问用户
    (医保/微信,不擅自默认)→点面板立即支付→拉起微信收银台(WalletBrandUI)即停手；
    收银台密码/指纹/人脸由用户本人完成,AI不代输;收银台FLAG_SECURE致截图为空属正常。
  - 候补：不提供任何助手命令，由协作协议禁止点击（候补会锁号）。
  - 登录验证码：未登录点号源会弹手机号+短信验证码登录框，AI 不代填不代读，停下交还用户。
  - 确认页核对四项：医生姓名、实际出诊医院（多点执业可能归属≠出诊）、日期时段、医事服务费。

已验证事实（2026-12-24 实机）：
  - 设备 vivo V2134A，serial 342794482300293，分辨率 1080x2376。
  - 小程序容器 com.tencent.mm/.plugin.appbrand.ui.AppBrandUI2（第三方多院聚合平台）。
  - UI dump 无有效文字节点，必须走「截图 + 坐标 + 中文输入」。
  - ADBKeyboard 已预装 com.android.adbkeyboard/.AdbIME；用户原输入法 com.sohu.inputmethod.sogou.vivo/.SogouIME。
  - 中文输入实测：搜索框首次点击可能未聚焦，确认光标出现后再 type。
  - 放号规则：本平台未公示统一放号时间；按目标医院官方规则蹲守（如同仁 07:00 当天号 / 15:00 第 8 天号）。
"""
import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
SHOTS = BASE / "shots"
if not SHOTS.exists():
    SHOTS.mkdir()
STATE = BASE / "flow_state.json"
AUDIT = BASE / "commit_audit.log"

# 设备序列号：优先读环境变量 BH_SERIAL，便于换设备时无需改代码。
# 用法：export BH_SERIAL=你的设备号  然后正常运行脚本。
SERIAL = os.environ.get("BH_SERIAL") or "342794482300293"
IME_ADB = "com.android.adbkeyboard/.AdbIME"
IME_USER = os.environ.get("BH_IME_USER") or "com.sohu.inputmethod.sogou.vivo/.SogouIME"
RELEASE_RULE = "本平台无统一公示；列表标注今天/明天/后天/最早可约，按目标医院官方规则蹲守（如同仁 07:00 当天号 / 15:00 第8天号）"


def adb(*args, timeout=30):
    cmd = ["adb", "-s", SERIAL, *args]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return (p.stdout.decode("utf-8", "replace"),
                p.stderr.decode("utf-8", "replace"), p.returncode)
    except subprocess.TimeoutExpired:
        return "", "timeout", 1


def ensure(retries=10):
    """确认设备在线；应对 USB 偶发瞬时断连。"""
    for _ in range(retries):
        out, err, rc = adb("get-state")
        if rc == 0 and out.strip() == "device":
            return True
        time.sleep(1)
    return False


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def audit(line):
    with open(AUDIT, "a", encoding="utf-8") as f:
        f.write(f"[{now()}] {line}\n")


def load_state():
    if STATE.exists():
        try:
            return json.loads(STATE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"scenario": None, "steps": [], "started_at": None}


def save_state(s):
    STATE.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------- 原子命令 ----------------

def cmd_status(args):
    if not ensure(3):
        print("STATUS=DISCONNECTED")
        return 1
    focus = adb("shell", "dumpsys", "window")[0]
    cur = next((l.strip() for l in focus.splitlines() if "mCurrentFocus" in l), "")
    ime = adb("shell", "settings", "get", "secure", "default_input_method")[0].strip()
    print(f"STATUS=OK SERIAL={SERIAL}")
    print(f"FOCUS={cur}")
    print(f"IME={ime}")
    print(f"RELEASE_RULE={RELEASE_RULE}")
    return 0


def cmd_env_check(args):
    """一键检查手机/电脑环境，缺项给出指引（对应 START_HERE.md 第 1-2 步）。"""
    ok = True
    print("=== [1/5] adb 工具 ===")
    p = subprocess.run(["adb", "version"], capture_output=True)
    if p.returncode == 0:
        print("  OK  " + p.stdout.decode("utf-8", "replace").splitlines()[0])
    else:
        ok = False
        print("  缺失：Mac 安装命令 brew install android-platform-tools")

    print("=== [2/5] Python ===")
    p = subprocess.run(["python3", "--version"], capture_output=True)
    print("  OK  " + p.stdout.decode("utf-8", "replace").strip())

    print("=== [3/5] 设备连接 / USB 调试 ===")
    if ensure(3):
        print(f"  OK  设备在线 serial={SERIAL}（USB 调试已打开）")
    else:
        ok = False
        print("  异常：检测不到设备。请指引用户：")
        print("    设置→系统管理→开发者选项→打开「USB 调试」；")
        print("    重新插数据线，手机弹窗选「传输文件(MTP)」并允许调试。")

    print("=== [4/5] ADBKeyboard 中文输入法 ===")
    imes = adb("shell", "ime", "list", "-s")[0]
    if IME_ADB in imes:
        print("  OK  ADBKeyboard 已安装")
    else:
        ok = False
        print("  缺失：请安装 ADBKeyboard APK，否则无法输入科室/医生名。")

    print("=== [5/5] 屏幕状态（需亮屏解锁）===")
    power = adb("shell", "dumpsys", "power")[0]
    wake = next((l.strip() for l in power.splitlines() if "mWakefulness=" in l), "")
    if "Asleep" in wake:
        ok = False
        print("  休眠中：请点亮屏幕并解锁，再打开北京同仁医院小程序。")
    else:
        print(f"  OK  {wake}")

    ime = adb("shell", "settings", "get", "secure", "default_input_method")[0].strip()
    print(f"  当前输入法：{ime}")
    print(f"\n放号规则：{RELEASE_RULE}")
    print("环境检查" + ("全部通过，可进入第 3 步。" if ok else "存在缺项，请按上面指引处理后再试。"))
    return 0 if ok else 1


def cmd_shot(args):
    if not ensure():
        print("ERROR=device disconnected")
        return 1
    path = SHOTS / f"{args.name}.png"
    with open(path, "wb") as f:
        subprocess.run(["adb", "-s", SERIAL, "exec-out", "screencap", "-p"],
                       stdout=f, timeout=30)
    print(f"SHOT={path}")
    return 0


def cmd_tap(args):
    if not ensure():
        print("ERROR=device disconnected")
        return 1
    adb("shell", "input", "tap", str(args.x), str(args.y))
    time.sleep(args.pause)
    print(f"TAP=({args.x},{args.y}) pause={args.pause}")
    return 0


def cmd_swipe(args):
    if not ensure():
        print("ERROR=device disconnected")
        return 1
    adb("shell", "input", "swipe", str(args.x1), str(args.y1),
        str(args.x2), str(args.y2), str(args.duration))
    time.sleep(0.8)
    print(f"SWIPE=({args.x1},{args.y1})->({args.x2},{args.y2})")
    return 0


def cmd_back(args):
    adb("shell", "input", "keyevent", "4")
    time.sleep(0.6)
    print("BACK=1")
    return 0


def cmd_type(args):
    adb("shell", "ime", "set", IME_ADB)
    time.sleep(0.3)
    adb("shell", "am", "broadcast", "-a", "ADB_INPUT_TEXT", "--es", "msg", args.text)
    time.sleep(1.2)
    print(f"TYPE={args.text}")
    return 0


def cmd_clear(args):
    adb("shell", "am", "broadcast", "-a", "ADB_CLEAR_TEXT")
    time.sleep(0.3)
    print("CLEAR=1")
    return 0


def cmd_ime(args):
    if args.action == "restore":
        adb("shell", "ime", "set", IME_USER)
        print(f"IME_RESTORED={IME_USER}")
    else:
        adb("shell", "ime", "set", IME_ADB)
        print(f"IME_SET={IME_ADB}")
    return 0


def cmd_wait(args):
    time.sleep(args.seconds)
    print(f"WAIT={args.seconds}s")
    return 0


# ---------------- 安全护栏命令 ----------------

def cmd_commit(args):
    """确认预约：AI 必须在确认页核对医生姓名后显式授权。"""
    if args.confirm != "VERIFIED_BY_AI":
        audit(f"COMMIT_BLOCKED action=confirm doctor={args.doctor} reason=missing_confirm")
        print("BLOCKED: 确认预约必须带 --confirm VERIFIED_BY_AI（AI 已在确认页核对医生姓名）")
        return 2
    if not ensure():
        print("ERROR=device disconnected")
        return 1
    audit(f"COMMIT_AUTHORIZED action=confirm doctor={args.doctor} slot={args.slot} "
          f"coord=({args.x},{args.y})")
    adb("shell", "input", "tap", str(args.x), str(args.y))
    time.sleep(2.5)
    print(f"COMMITED=confirm doctor={args.doctor} slot={args.slot} coord=({args.x},{args.y})")
    return 0


def cmd_pay(args):
    """立即支付：默认拒绝，须用户本人明确授权。"""
    if args.user_authorized != "USER_EXPLICITLY_AUTHORIZED":
        audit("PAY_BLOCKED reason=payment_requires_user")
        print("BLOCKED: 立即支付须由用户本人完成；如已获明确授权，"
              "请带 --user-authorized USER_EXPLICITLY_AUTHORIZED")
        return 2
    audit(f"PAY_AUTHORIZED coord=({args.x},{args.y})")
    adb("shell", "input", "tap", str(args.x), str(args.y))
    print(f"PAY=executed coord=({args.x},{args.y})")
    return 0


# ---------------- 流程状态 ----------------

def cmd_flow(args):
    s = load_state()
    if args.action == "start":
        s = {"scenario": args.scenario, "steps": [], "started_at": now()}
        save_state(s)
        print(f"FLOW_START={args.scenario}")
    elif args.action == "step":
        s.setdefault("steps", []).append(
            {"step": args.name, "note": args.note or "", "at": now()})
        save_state(s)
        print(f"FLOW_STEP={args.name} total={len(s['steps'])}")
    elif args.action == "status":
        print(json.dumps(s, ensure_ascii=False, indent=2))
    elif args.action == "reset":
        STATE.unlink(missing_ok=True)
        print("FLOW_RESET=1")
    return 0


def main():
    ap = argparse.ArgumentParser(description="AI+脚本协同挂号底座")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status")
    sub.add_parser("env-check")
    sp = sub.add_parser("shot"); sp.add_argument("name")
    sp = sub.add_parser("tap")
    sp.add_argument("x", type=int); sp.add_argument("y", type=int)
    sp.add_argument("--pause", type=float, default=0.6)
    sp = sub.add_parser("swipe")
    sp.add_argument("x1", type=int); sp.add_argument("y1", type=int)
    sp.add_argument("x2", type=int); sp.add_argument("y2", type=int)
    sp.add_argument("--duration", type=int, default=400)
    sub.add_parser("back")
    sp = sub.add_parser("type"); sp.add_argument("text")
    sub.add_parser("clear")
    sp = sub.add_parser("ime"); sp.add_argument("action", choices=["restore", "adb"])
    sp = sub.add_parser("wait"); sp.add_argument("seconds", type=float)

    sp = sub.add_parser("commit")
    sp.add_argument("x", type=int); sp.add_argument("y", type=int)
    sp.add_argument("--doctor", required=True); sp.add_argument("--slot", default="")
    sp.add_argument("--confirm", default="")
    sp = sub.add_parser("pay")
    sp.add_argument("x", type=int); sp.add_argument("y", type=int)
    sp.add_argument("--user-authorized", default="")

    sp = sub.add_parser("flow")
    sp.add_argument("action", choices=["start", "step", "status", "reset"])
    sp.add_argument("scenario", nargs="?")
    sp.add_argument("--name")
    sp.add_argument("--note")

    args = ap.parse_args()
    handlers = {
        "status": cmd_status, "env-check": cmd_env_check, "shot": cmd_shot,
        "tap": cmd_tap, "swipe": cmd_swipe,
        "back": cmd_back, "type": cmd_type, "clear": cmd_clear, "ime": cmd_ime,
        "wait": cmd_wait, "commit": cmd_commit, "pay": cmd_pay, "flow": cmd_flow,
    }
    return handlers[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
