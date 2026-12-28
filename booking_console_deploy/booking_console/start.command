#!/bin/bash
# 双击启动挂号任务控制台（仅监听 127.0.0.1）
cd "$(dirname "$0")" || exit 1
PORT="${CONSOLE_PORT:-8765}"
echo "挂号任务控制台：http://127.0.0.1:${PORT}"
echo "按 Ctrl+C 停止服务。"
(sleep 1; open "http://127.0.0.1:${PORT}") &
exec python3 server.py
