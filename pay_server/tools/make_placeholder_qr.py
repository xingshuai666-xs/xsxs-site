# -*- coding: utf-8 -*-
"""
生成支付宝 / 微信的「占位收款码」图片。

零第三方依赖：只用标准库 zlib 手写 PNG，因此不挑环境。
生成的图片是二维码样式的图案（三个定位角标 + 伪随机码点），
仅用于把界面跑通、给一个视觉占位；
后续把真实收款码图片覆盖到 static/qr/ 下同名文件即可，无需改代码。

    python make_placeholder_qr.py
"""
import os
import zlib
import struct

OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'static', 'qr')

# 二维码模块数（含静默区）
MODULES = 29
QUIET = 3
TOTAL = MODULES + QUIET * 2
IMG_SIZE = 360
CELL = IMG_SIZE // TOTAL
PAD = (IMG_SIZE - CELL * TOTAL) // 2

WHITE = (255, 255, 255)
BLACK = (26, 28, 32)

TARGETS = [
    ('alipay.png', (22, 119, 255), 'ALIPAY-PLACEHOLDER-QR'),
    ('wechat.png', (7, 193, 96), 'WECHAT-PLACEHOLDER-QR'),
]


def write_png(path, rows):
    """rows: list of bytearray，每行 RGB 像素"""
    raw = b''.join(b'\x00' + bytes(r) for r in rows)

    def chunk(tag, data):
        c = struct.pack('>I', len(data)) + tag + data
        return c + struct.pack('>I', zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack('>IIBBBBB', len(rows[0]) // 3, len(rows), 8, 2, 0, 0, 0)
    png = (b'\x89PNG\r\n\x1a\n'
           + chunk(b'IHDR', ihdr)
           + chunk(b'IDAT', zlib.compress(raw, 9))
           + chunk(b'IEND', b''))
    with open(path, 'wb') as f:
        f.write(png)


def make_matrix(seed_text):
    """构造 0/1 矩阵：True=深色模块"""
    # 伪随机数据区（固定种子，保证每次生成结果一致）
    h = 2166136261
    for ch in seed_text.encode('utf-8'):
        h = ((h ^ ch) * 16777619) & 0xFFFFFFFF

    grid = [[False] * TOTAL for _ in range(TOTAL)]

    for r in range(MODULES):
        for c in range(MODULES):
            h = (h * 1103515245 + 12345) & 0x7FFFFFFF
            bit = (h >> 16) & 1

            # 留一条对角"时序线"，让它更像真实二维码
            if r == 6 or c == 6:
                bit = 1 if ((r + c) % 2 == 0) else 0

            grid[r + QUIET][c + QUIET] = bool(bit)

    def finder(row0, col0):
        """7x7 定位角标"""
        for r in range(7):
            for c in range(7):
                edge = r in (0, 6) or c in (0, 6)
                core = 2 <= r <= 4 and 2 <= c <= 4
                grid[row0 + r][col0 + c] = edge or core
        # 角标外扩一格白边
        for i in range(-1, 8):
            for (rr, cc) in ((row0 + i, col0 - 1), (row0 + i, col0 + 7),
                             (row0 - 1, col0 + i), (row0 + 7, col0 + i)):
                if 0 <= rr < TOTAL and 0 <= cc < TOTAL:
                    grid[rr][cc] = False

    finder(QUIET, QUIET)
    finder(QUIET, QUIET + MODULES - 7)
    finder(QUIET + MODULES - 7, QUIET)

    return grid


def render(grid, accent):
    ox = oy = PAD
    rows = []

    # 背景
    for _ in range(IMG_SIZE):
        rows.append(bytearray([x for _ in range(IMG_SIZE) for x in WHITE]))

    def fill(x0, y0, x1, y1, color):
        for y in range(max(0, y0), min(IMG_SIZE, y1)):
            row = rows[y]
            for x in range(max(0, x0), min(IMG_SIZE, x1)):
                row[x * 3:x * 3 + 3] = bytes(color)

    # 码点
    for r in range(TOTAL):
        for c in range(TOTAL):
            if grid[r][c]:
                fill(ox + c * CELL, oy + r * CELL,
                     ox + (c + 1) * CELL, oy + (r + 1) * CELL, BLACK)

    # 居中留白 + 品牌色方块（模拟 logo 位）
    center = IMG_SIZE // 2
    half = int(IMG_SIZE * 0.13)
    fill(center - half, center - half, center + half, center + half, WHITE)
    inner = int(half * 0.62)
    fill(center - inner, center - inner, center + inner, center + inner, accent)

    return rows


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    for filename, accent, seed in TARGETS:
        grid = make_matrix(seed)
        rows = render(grid, accent)
        path = os.path.join(OUT_DIR, filename)
        write_png(path, rows)
        print(f'[ok] {filename}  {os.path.getsize(path)} bytes  ->  {os.path.abspath(path)}')


if __name__ == '__main__':
    main()
