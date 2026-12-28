#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 seed_characters.json 里的默认角色写入 Redis。

用法：
    ./venv/bin/python seed.py              # 仅写入尚不存在的角色（默认）
    ./venv/bin/python seed.py --force      # 覆盖已存在的同名角色
    ./venv/bin/python seed.py --list       # 只打印当前 Redis 里的角色
"""

import argparse
import json
import os
import sys

import redis

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def load_config():
    path = os.environ.get("TAVERN_CONFIG") or os.path.join(BASE_DIR, "config.json")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="覆盖已存在的角色")
    ap.add_argument("--list", action="store_true", help="只列出当前角色")
    ap.add_argument("--file", default=os.path.join(BASE_DIR, "seed_characters.json"))
    args = ap.parse_args()

    cfg = load_config()
    pfx = cfg.get("key_prefix", "tavern:")
    k_chars = pfx + "characters"

    r = redis.Redis.from_url(cfg.get("redis_url", "redis://127.0.0.1:6379/0"),
                             decode_responses=True)

    if args.list:
        raw = r.hgetall(k_chars)
        print("当前 Redis 中共有 %d 个角色：" % len(raw))
        for cid, val in sorted(raw.items()):
            try:
                c = json.loads(val)
                print("  - %-16s %s  (%s)" % (cid, c.get("name"), c.get("source", "?")))
            except Exception:
                print("  - %-16s <解析失败>" % cid)
        return 0

    with open(args.file, encoding="utf-8") as f:
        seeds = json.load(f)

    added = updated = skipped = 0
    for c in seeds:
        cid = c["id"]
        exists = r.hexists(k_chars, cid)
        if exists and not args.force:
            skipped += 1
            print("  跳过（已存在）: %s" % cid)
            continue
        r.hset(k_chars, cid, json.dumps(c, ensure_ascii=False))
        if exists:
            updated += 1
            print("  已覆盖: %s" % cid)
        else:
            added += 1
            print("  已写入: %s" % cid)

    print("完成：新增 %d，覆盖 %d，跳过 %d。当前共 %d 个角色。"
          % (added, updated, skipped, r.hlen(k_chars)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
