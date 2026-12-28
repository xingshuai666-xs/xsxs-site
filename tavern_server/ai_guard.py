# -*- coding: utf-8 -*-
"""ai-guard-kit 的 Flask/Python 服务端实现（协议照抄 kit 文件头，SDK 原样下发）。

对应 ai-guard-kit.js 的 §其他框架 协议表，4 个端点：
  ① GET  /ai-guard.js          SDK 原文，缓存 public, max-age=300
  ② POST /__g/challenge        → {nonce, ts, diff, sig}
  ③ POST /__g/token            → 验签/PoW/评分 → {ok, token, exp, score}
  ④ GET  <path>.frag           ← X-Guard-Token 验签后下发正文

与 kit 的差异（都在 kit 允许范围内）：
  · nonce 用「无状态」变体：nonce = ts + "." + rand + "." + HMAC(ts + "." + rand)，
    不依赖跨进程共享表 —— gunicorn 多 worker 也不串。重放窗口 = 挑战有效期 3 分钟，
    kit 明示可接受。进程内另存一份已用表做第一道去重（单 worker 时完全去重）。
  · secret 从 config.json 的 guard_secret 读，缺省时用开发密钥并打警告。
"""
import hashlib
import hmac as _hmac
import os
import secrets as _secrets
import threading
import time

_DIR = os.path.dirname(os.path.abspath(__file__))

# SDK 原样从 kit 里切出来（§1 那一大段 String.raw）。
def _load_sdk():
    with open(os.path.join(_DIR, "ai-guard-kit.js"), encoding="utf-8") as f:
        kit = f.read()
    head = "const SDK = String.raw`"
    tail = "`;"
    i = kit.index(head) + len(head)
    j = kit.index(tail, i)
    return kit[i:j]


SDK_JS = _load_sdk()

DIFFICULTY = 4                 # PoW 前导 0 的十六进制位数（kit：4 ≈ 0.3~1 秒）
CHALLENGE_TTL = 3 * 60         # 秒
TOKEN_TTL = 30 * 60            # 秒
THRESHOLD = 70                 # 服务端复核分低于此值不签发（enforce 模式）
SCRIPT_UA = __import__("re").compile(
    r"curl|python|node-fetch|undici|go-http|java\/|libwww|okhttp|scrapy|aiohttp|httpx",
    __import__("re").IGNORECASE)


def _hmac_hex(secret, s):
    if isinstance(secret, str):
        secret = secret.encode()
    return _hmac.new(secret, s.encode(), hashlib.sha256).hexdigest()


def _sha256(s):
    return hashlib.sha256(s.encode()).hexdigest()


class Guard:
    def __init__(self, secret, mode="enforce", threshold=THRESHOLD, bind_ip=True,
                 trust_proxy=False, difficulty=DIFFICULTY, on_event=None):
        self.secret = str(secret).encode() if not isinstance(secret, bytes) else secret
        self.mode = mode
        self.threshold = int(threshold)
        self.bind_ip = bind_ip
        self.trust_proxy = trust_proxy
        self.difficulty = int(difficulty)
        self.on_event = on_event
        self._used = set()
        self._auth_bucket = {}   # challenge / token
        self._frag_bucket = {}   # 正文读取（单独计数，kit：一次浏览只花 1 个）
        self._lock = threading.Lock()
        self._sweep()

    def _sweep(self):
        t = threading.Timer(300.0, self._sweep_worker)
        t.daemon = True
        t.start()

    def _sweep_worker(self):
        try:
            cutoff_ms = (time.time() - CHALLENGE_TTL) * 1000
            with self._lock:
                self._used = {x for x in self._used
                              if x.split(".", 1)[0].isdigit()
                              and float(x.split(".", 1)[0]) > cutoff_ms}
        except Exception:
            pass
        self._sweep()

    # ---------- 简易令牌桶（按 IP） ----------
    def _bucket_take(self, store, ip, per_minute, burst):
        now = time.time()
        with self._lock:
            b = store.get(ip)
            if not b:
                b = {"tokens": burst, "last": now}
                store[ip] = b
            b["tokens"] = min(burst, b["tokens"] + (now - b["last"]) / 60.0 * per_minute)
            b["last"] = now
            if b["tokens"] < 1:
                return False, max(1, int((1 - b["tokens"]) / per_minute * 60))
            b["tokens"] -= 1
            return True, 0

    # ---------- 签名工具 ----------
    def _sign(self, s):
        return _hmac_hex(self.secret, s)

    # ---------- ① SDK ----------
    def sdk_response(self):
        """(body, headers)。调用方：return Response(...)"""
        return SDK_JS, {"Content-Type": "application/javascript; charset=utf-8",
                        "Cache-Control": "public, max-age=300"}

    # ---------- ② challenge ----------
    def challenge(self, req):
        ip = self._client_ip(req)
        ok, retry = self._bucket_take(self._auth_bucket, ip, 60, 60)
        if not ok:
            return None, retry
        ts = int(time.time() * 1000)
        rand = _secrets.token_hex(16)
        payload = "%d.%s" % (ts, rand)
        nonce = "%s.%s" % (payload, self._sign(payload))
        return ({"nonce": nonce, "ts": ts, "diff": self.difficulty,
                 "sig": self._sign(nonce + "|" + str(ts))}), 0

    # ---------- ③ token ----------
    def _client_ip(self, req):
        return str(req.remote_addr or "")

    def _score(self, req, body):
        """服务端复核：客户端分数可伪造，请求头特征只能靠真写机器人才能伪造。"""
        h = req.headers
        ua = str(h.get("User-Agent") or "")
        notes = []
        s = int(body.get("score") or 0) if isinstance(body, dict) else 0
        s = max(0, min(100, s))

        ip = self._client_ip(req)
        xff = str(h.get("X-Forwarded-For") or "")
        if xff and not self.trust_proxy:
            # 站点不在代理后面，直连浏览器不会带 XFF；带了就是在伪造
            s -= 35
            notes.append("xff-unsolicited")
        elif xff and ip not in [x.strip() for x in xff.split(",")]:
            s -= 35
            notes.append("xff-spoofed")

        if not h.get("Sec-Fetch-Mode") or not h.get("Sec-Fetch-Dest"):
            s -= 25
            notes.append("no-secfetch")
        if "text/html" not in str(h.get("Accept") or ""):
            s -= 15
            notes.append("no-html-accept")
        if not h.get("Accept-Language"):
            s -= 10
            notes.append("no-accept-language")
        if ua[:40] != str((body.get("ua") if isinstance(body, dict) else "") or "")[:40]:
            s -= 20
            notes.append("ua-mismatch")
        if SCRIPT_UA.search(ua):
            s -= 40
            notes.append("script-ua")
        if "Chrome/" in ua and not h.get("Sec-CH-UA"):
            s -= 10
            notes.append("no-client-hints")
        rip = str((body.get("rip") if isinstance(body, dict) else "") or "")
        if rip and rip != ip:
            s -= 10
            notes.append("webrtc-ip-mismatch(" + rip + ")")
        return max(0, min(100, s)), notes, ip

    def _nonce_ok(self, nonce):
        """无状态校验：三段式 + 内层签名 + 时间窗。"""
        parts = str(nonce).split(".")
        if len(parts) != 3:
            return False
        ts_s, rand, sig = parts
        if not ts_s.isdigit():
            return False
        if sig != self._sign(ts_s + "." + rand):
            return False
        try:
            ts = int(ts_s) / 1000.0
        except ValueError:
            return False
        return 0 < time.time() - ts <= CHALLENGE_TTL

    def issue_token(self, req, body):
        """返回 (status, payload)。status=200 表示发令牌成功。"""
        ip = self._client_ip(req)
        ok, retry = self._bucket_take(self._auth_bucket, ip, 60, 60)
        if not ok:
            return 429, {"ok": False, "error": "rate-limit", "retry_after": retry}
        if not isinstance(body, dict):
            return 400, {"ok": False, "error": "bad-json"}
        nonce = str(body.get("nonce") or "")
        ts = str(body.get("ts") or "")
        sig = str(body.get("sig") or "")
        counter = body.get("counter")

        if sig != self._sign(nonce + "|" + ts):
            return 403, {"ok": False, "error": "bad-challenge-signature"}
        if not self._nonce_ok(nonce):
            return 403, {"ok": False, "error": "nonce-used-or-unknown"}
        key = nonce + ":" + str(counter)
        with self._lock:
            if key in self._used:
                return 403, {"ok": False, "error": "nonce-used-or-unknown"}
            self._used.add(key)
        if not _sha256(nonce + ":" + str(int(counter or 0))).startswith("0" * self.difficulty):
            return 403, {"ok": False, "error": "bad-pow"}

        score, notes, ip = self._score(req, body)
        if score < self.threshold and self.mode == "enforce":
            return 403, {"ok": False, "error": "score", "score": score, "notes": notes}

        exp = int(time.time() * 1000) + TOKEN_TTL * 1000
        payload = '{"ip":"%s","score":%d,"exp":%d,"n":"%s"}' % (ip, score, exp, _secrets.token_hex(6))
        import base64
        b64 = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
        tok = b64 + "." + self._sign(b64)
        return 200, {"ok": True, "token": tok, "exp": exp, "score": score, "notes": notes}

    # ---------- ④ fragment ----------
    def check_token(self, req):
        tok = req.headers.get("X-Guard-Token") or ""
        i = tok.rfind(".")
        if i < 0:
            return False, "missing-token", None
        b64, sig = tok[:i], tok[i + 1:]
        if sig != self._sign(b64):
            return False, "bad-signature", None
        import base64, json
        try:
            pad = "=" * (-len(b64) % 4)
            payload = json.loads(base64.urlsafe_b64decode(b64 + pad).decode())
        except Exception:
            return False, "bad-payload", None
        if payload.get("exp", 0) < time.time() * 1000:
            return False, "expired", None
        if self.bind_ip and payload.get("ip") != self._client_ip(req):
            return False, "ip-mismatch", None
        return True, "", payload

    def fragment(self, req):
        """→ (ok, error)。ok 时调用方自行发正文（no-store + Vary 由这里给）。"""
        ok, why, _ = self.check_token(req)
        return ok, why

    FRAG_HEADERS = {"Content-Type": "text/html; charset=utf-8",
                    "Cache-Control": "no-store", "Vary": "X-Guard-Token", "X-Guard": "open"}
    DENY_HEADERS = {"Content-Type": "application/json; charset=utf-8",
                    "Cache-Control": "no-store"}

    # ---------- 页面小件 ----------
    @staticmethod
    def style_tag():
        return ('<style>.g-deny{border:1px dashed #c33;background:#fff5f5;color:#a11;'
                'border-radius:8px;padding:12px 14px;font-size:13.5px;line-height:1.7}'
                '#g-frag[data-state=pending]{color:#8b93a1;font-size:13px;margin:0}</style>')

    @staticmethod
    def script_tag(threshold=THRESHOLD, stun=""):
        return ('<script src="/ai-guard.js" data-threshold="%d" data-stun="%s" defer></script>'
                % (threshold, stun))

    @staticmethod
    def frag_div(frag_url, label="正在验证访问环境…"):
        return ('<div id="g-frag" data-frag="%s" data-state="pending">'
                '<p style="color:#8b93a1;font-size:13px">%s</p></div>' % (frag_url, label))

    @staticmethod
    def esc(s):
        return (str(s).replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace('"', "&quot;"))
