# 挂号任务控制台 · 服务器部署包

## 本服务器实际部署（2026-12-28）

- 目录：`/opt/booking_console_deploy/`；systemd：`booking-console`（`/usr/bin/python3 server.py`，监听 `127.0.0.1:8765`）。
- **网站 = 纯存储层（2026-12-28 更新）**：原 `tasks.jsonl` 不再使用，提交后只写 Redis `booking:task:<id>`、`booking:tasks`（ZSET）、`booking:pending`（LIST 队列），初始 `state=pending`；不再调用 ADB 或底座，所有执行类接口返回 501。挂号任务使用独立公网实例 `booking-redis.service`（`206.187.209.62:6380`，`requirepass` 密码见 `/etc/systemd/system/booking-console.service`），异地程序可直接 `redis://:<密码>@206.187.209.62:6380/0`，`BLPOP booking:pending` 领取任务。
- 公网入口：`http://xsxs.de5.net/booking/`，nginx Basic Auth（用户 `booking`，密码 `/etc/nginx/.htpasswd_booking`）；前端及 `latest_shot` 使用相对 `api/...` 路径。
- 云服务器无 adb，任务会按设计置为 `blocked`；真正挂号需连手机的本机底座或 Worker。
- 完整表结构与数据来源见 `/opt/DOCS/数据结构与数据来源.md` §7。

---

## 包内结构

```
booking_console_deploy/
├── booking_console/
│   ├── server.py        # 网站与 API 服务（Python 标准库，无第三方依赖）
│   ├── index.html       # 单页前端（就诊医院选择、常用就诊人档案、三态进度）
│   ├── start.command    # macOS 双击启动脚本
│   └── README.md        # 字段说明、接口与护栏说明
├── hospital_booking/
│   ├── booking_helper.py   # 北京同仁医院 ADB 底座
│   └── shots/              # 截图留证目录（自动创建）
└── yihao_booking/
    ├── booking_helper.py   # 京医通 / 医号平台 ADB 底座
    └── shots/              # 截图留证目录（自动创建）
```

目录层级必须保持：`booking_console/` 与 `hospital_booking/`、`yihao_booking/` 同级，因为 `server.py` 通过 `ROOT = BASE.parent` 定位两个底座脚本。

## 一、在服务器上启动

需要 Python 3.8+，无需安装任何第三方包：

```bash
cd booking_console_deploy/booking_console
python3 server.py
# 默认监听 127.0.0.1:8765
```

自定义端口：`CONSOLE_PORT=8080 python3 server.py`。

Linux 常驻（systemd 示例，`/etc/systemd/system/booking-console.service`）：

```ini
[Unit]
Description=Booking Console
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/booking_console_deploy/booking_console
Environment=CONSOLE_PORT=8765
ExecStart=/usr/bin/python3 server.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now booking-console
```

## 二、外网访问与安全（重要）

`server.py` 默认只监听 `127.0.0.1`，**当前没有登录鉴权**。若要通过公网访问，必须：

1. 用 Nginx / Caddy 反向代理并启用 HTTPS；
2. 在代理层加 Basic Auth 或 Token 鉴权，**不要裸奔公网**；
3. 不建议把 `tasks.jsonl` 与截图目录暴露为静态资源。

示例 Nginx 片段：

```nginx
location / {
    auth_basic "Booking Console";
    auth_basic_user_file /etc/nginx/.htpasswd;
    proxy_pass http://127.0.0.1:8765;
    proxy_set_header Host $host;
}
```

## 三、必须明确的架构边界

**服务器无法直接操作手机。** 挂号动作依赖 USB 调试连接与本机 ADB，因此：

- 如果直接把本包部署在**没有连接手机的云服务器**上：网页可以打开、表单可以提交，但环境检查会提示「adb 不可用」，任务置为 `blocked`（网页显示「失败 · 设备未就绪」），不会执行任何点击或输入。
- 真正执行挂号只有两种可用形态：

| 形态 | 做法 | 适用 |
|---|---|---|
| **A. 本机运行（推荐、已实测）** | 在 USB 连着手机的那台 Mac 上解压运行 `python3 server.py`，浏览器访问 `http://127.0.0.1:8765` | 单人使用、稳定可靠 |
| **B. 云端网站 + 本机 Worker** | 服务器部署网页与任务表；在连手机的 Mac 上跑常驻 Worker，主动轮询服务器 API 领取新任务并回写状态 | 需要 remotely 提交、多端录入 |

形态 B 的接口契约（当前服务端已具备，接入时请加 Token 鉴权）：

- `GET /api/tasks` —— 读取任务与三态状态
- `GET /api/tasks/<id>` —— 读取任务详情、日志与 `latest_shot`
- `POST /api/tasks/<id>/action` —— 执行 `shot / tap / swipe / back / type / clear / ime / wait / commit / pay`
- `POST /api/tasks/<id>/auto-type` —— 进入小程序后填入关键词
- `POST /api/tasks/<id>/state` —— 回写最终状态（`no_slot / failed / done / awaiting_confirm` 等）与结论
- `POST /api/launch` —— 拉起微信并按实测路径打开目标小程序

## 四、合规与数据边界（已固化在代码中）

1. 就诊人姓名必须与实际就诊人本人一致；证件号仅用于本地核对，不落服务器日志、不通过 ADB 自动输入，仅保留后四位。
2. `commit` 需 `confirm=VERIFIED_BY_AI` 且就诊人一致；`pay` 需 `user_authorized=USER_EXPLICITLY_AUTHORIZED` 且已选定支付方式；点击「立即支付」拉起微信收银台即停止，密码/指纹由本人完成。
3. 焦点不在小程序容器（`AppBrandUI`）时禁止自动填入关键词；不提供「申请候补」动作；不处理短信验证码与人脸认证。
4. 放号提醒：北京同仁医院 **07:00 放当天号、15:00 放第 8 天号**；京医通 / 医号平台按目标医院官方规则蹲守。

## 五、部署后自检

```bash
curl -sS -m 5 -o /dev/null -w "HTTP=%{http_code}\n" http://127.0.0.1:8765/
curl -sS -m 5 http://127.0.0.1:8765/api/status
```

`HTTP=200` 且状态接口返回 `helpers.tongren=true`、`helpers.yihao=true` 即部署正常；`adb_online=false` 表示这台机器没有连手机，属预期。
