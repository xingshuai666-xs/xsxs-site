# -*- coding: utf-8 -*-
"""
充值中心（pay_server）—— 独立 Flask 服务，默认端口 9001

页面流程（单页面）：
    首页文案 + 充值按钮
        └─> 登录提示（支持自助注册）
              └─> 生成订单 + 支付宝/微信收款码
                    └─> 用户支付后点击「验证」
                          └─> 验证通过，生成正式订单编号
                                └─> 历史订单可查 / 优惠券记录可查

当前为「模拟验证」模式：点击验证后按配置的节奏演示几步校验，
随后订单置为已支付并生成正式订单编号，不对接任何真实支付网关。
"""
import os
import re
import json
import time
import uuid
import random
import hashlib
import secrets
import threading
import logging
from datetime import datetime, timedelta
from functools import wraps

from flask import (Flask, render_template, request, jsonify,
                   session, send_from_directory)

# ================== 路径与配置 ==================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, 'config.json')
DATA_DIR = os.path.join(BASE_DIR, 'data')
USERS_FILE = os.path.join(DATA_DIR, 'users.json')
ORDERS_FILE = os.path.join(DATA_DIR, 'orders.json')
COUPONS_FILE = os.path.join(DATA_DIR, 'coupons.json')
REBATES_FILE = os.path.join(DATA_DIR, 'rebates.json')

os.makedirs(DATA_DIR, exist_ok=True)

logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s [%(levelname)s] %(message)s')

_store_lock = threading.Lock()


def load_config():
    with open(CONFIG_PATH, 'r', encoding='utf-8') as f:
        return json.load(f)


CONFIG = load_config()


# ================== JSON 存储 ==================
def _load(path, default):
    if os.path.exists(path):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            logging.exception('读取 %s 失败，使用默认值', path)
            return default
    return default


def _save(path, data):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_users():
    return _load(USERS_FILE, [])


def save_users(users):
    _save(USERS_FILE, users)


def load_orders():
    return _load(ORDERS_FILE, [])


def save_orders(orders):
    _save(ORDERS_FILE, orders)


def load_coupons():
    return _load(COUPONS_FILE, [])


def save_coupons(coupons):
    _save(COUPONS_FILE, coupons)


def load_rebates():
    return _load(REBATES_FILE, [])


def save_rebates(rebates):
    _save(REBATES_FILE, rebates)


def find_user(username):
    return next((u for u in load_users() if u['username'] == username), None)


def get_rebate_rate(username):
    """取用户当前生效的返利比例（抽奖得到的），无则返回 0"""
    user = find_user(username)
    if not user:
        return 0.0
    return float(user.get('rebate_rate') or 0)


# ================== 工具函数 ==================
def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac('sha256',
                                 password.encode('utf-8'),
                                 bytes.fromhex(salt), 120000).hex()
    return salt, digest


def gen_code(prefix, length=6):
    body = ''.join(secrets.choice('0123456789ABCDEFGHJKLMNPQRSTUVWXYZ')
                   for _ in range(length))
    return f'{prefix}{body}'


def order_success_no():
    return 'RC' + datetime.now().strftime('%Y%m%d%H%M%S') + '-' + gen_code('', 5)


def order_draft_no():
    return 'DZ' + datetime.now().strftime('%Y%m%d%H%M%S') + '-' + gen_code('', 4)


USERNAME_RE = re.compile(r'^[\w\u4e00-\u9fa5]{2,20}$')


def public_order(o):
    return {
        'order_id': o['order_id'],
        'draft_no': o['draft_no'],
        'final_no': o.get('final_no'),
        'order_no': o.get('final_no') or o['draft_no'],
        'username': o['username'],
        'amount': o['amount'],
        'bonus': o.get('bonus', 0),
        'rebate_rate': o.get('rebate_rate', 0),
        'rebate_amount': o.get('rebate_amount', 0),
        'credited': o.get('credited', o['amount']),
        'payable': o['payable'],
        'method': o['method'],
        'method_name': o['method_name'],
        'coupon_code': o.get('coupon_code'),
        'status': o['status'],
        'created_at': o['created_at'],
        'paid_at': o.get('paid_at'),
    }


def public_coupon(c):
    return {
        'coupon_id': c['coupon_id'],
        'code': c['code'],
        'title': c['title'],
        'amount': c['amount'],
        'threshold': c['threshold'],
        'note': c.get('note', ''),
        'granted_by': c.get('granted_by', ''),
        'granted_at': c['granted_at'],
        'expire_at': c['expire_at'],
        'status': c['status'],
        'used_at': c.get('used_at'),
        'used_order': c.get('used_order'),
    }


def grant_coupon(username, template, granted_by):
    now = datetime.now()
    coupon = {
        'coupon_id': uuid.uuid4().hex[:12],
        'code': gen_code('CPN-', 8),
        'username': username,
        'title': template['title'],
        'amount': float(template['amount']),
        'threshold': float(template.get('threshold', 0)),
        'note': template.get('note', ''),
        'granted_by': granted_by,
        'granted_at': now.strftime('%Y-%m-%d %H:%M:%S'),
        'expire_at': (now + timedelta(days=int(template.get('valid_days', 30)))
                      ).strftime('%Y-%m-%d %H:%M:%S'),
        'status': '未使用',
    }
    coupons = load_coupons()
    coupons.append(coupon)
    save_coupons(coupons)
    return coupon


# ================== 登录态 ==================
def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        username = session.get('username')
        if not username:
            return jsonify({'error': '请先登录', 'need_login': True}), 401
        users = load_users()
        if not any(u['username'] == username for u in users):
            session.pop('username', None)
            return jsonify({'error': '登录状态已失效，请重新登录', 'need_login': True}), 401
        return view(*args, **kwargs)
    return wrapper


# ================== 应用 ==================
app = Flask(__name__)
app.secret_key = CONFIG.get('session_secret', 'dev-secret')
app.permanent_session_lifetime = timedelta(days=7)


@app.route('/')
def index():
    """唯一页面：文案 + 充值按钮 + 登录/注册 + 订单面板 + 历史订单 + 优惠券记录"""
    return render_template('recharge.html', config=CONFIG)


# ---------- 账号 ----------
@app.route('/api/register', methods=['POST'])
def api_register():
    data = request.get_json(silent=True) or {}
    username = str(data.get('username', '')).strip()
    password = str(data.get('password', ''))

    if not USERNAME_RE.match(username):
        return jsonify({'error': '用户名需为 2-20 位字母、数字、下划线或中文'}), 400
    if len(password) < 6:
        return jsonify({'error': '密码至少 6 位'}), 400

    with _store_lock:
        users = load_users()
        if any(u['username'] == username for u in users):
            return jsonify({'error': '该用户名已被注册'}), 409
        salt, digest = hash_password(password)
        users.append({
            'username': username,
            'salt': salt,
            'password_hash': digest,
            'created_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        })
        save_users(users)

    # 新用户发放商户欢迎优惠券
    for tpl in CONFIG.get('welcome_coupons', []):
        grant_coupon(username, tpl, CONFIG.get('merchant_name', '商户'))
    for tpl in CONFIG.get('demo_wallet_coupons', []):
        grant_coupon(username, tpl, CONFIG.get('merchant_name', '商户'))

    session.permanent = True
    session['username'] = username
    logging.info('用户注册: %s', username)
    return jsonify({'success': True, 'username': username})


@app.route('/api/login', methods=['POST'])
def api_login():
    data = request.get_json(silent=True) or {}
    username = str(data.get('username', '')).strip()
    password = str(data.get('password', ''))

    users = load_users()
    user = next((u for u in users if u['username'] == username), None)
    if not user:
        return jsonify({'error': '账号或密码错误'}), 401
    _, digest = hash_password(password, user['salt'])
    if digest != user['password_hash']:
        return jsonify({'error': '账号或密码错误'}), 401

    session.permanent = True
    session['username'] = username
    logging.info('用户登录: %s', username)
    return jsonify({'success': True, 'username': username})


@app.route('/api/logout', methods=['POST'])
def api_logout():
    session.pop('username', None)
    return jsonify({'success': True})


@app.route('/api/me')
def api_me():
    username = session.get('username')
    if not username:
        return jsonify({'logged_in': False})
    orders = [o for o in load_orders() if o['username'] == username]
    paid = [o for o in orders if o['status'] == '已支付']
    draws = [r for r in load_rebates() if r['username'] == username]
    return jsonify({
        'logged_in': True,
        'username': username,
        'order_count': len(orders),
        'paid_count': len(paid),
        'total_amount': round(sum(o['payable'] for o in paid), 2),
        'total_bonus': round(sum(o.get('bonus', 0) for o in paid), 2),
        'total_rebate': round(sum(o.get('rebate_amount', 0) for o in paid), 2),
        'rebate_rate': get_rebate_rate(username),
        'draw_count': len(draws),
    })


# ---------- 订单 ----------
@app.route('/api/orders', methods=['GET'])
@login_required
def api_orders():
    username = session['username']
    orders = [public_order(o) for o in load_orders() if o['username'] == username]
    orders.sort(key=lambda o: o['created_at'], reverse=True)
    return jsonify({'orders': orders})


@app.route('/api/orders', methods=['POST'])
@login_required
def api_create_order():
    data = request.get_json(silent=True) or {}
    username = session['username']

    try:
        amount = round(float(data.get('amount', CONFIG.get('default_amount', 100))), 2)
    except (TypeError, ValueError):
        return jsonify({'error': '充值金额不合法'}), 400

    if amount < float(CONFIG.get('min_amount', 1)):
        return jsonify({'error': f"充值金额不能低于 {CONFIG.get('min_amount', 1)} 元"}), 400
    if amount > float(CONFIG.get('max_amount', 50000)):
        return jsonify({'error': f"充值金额不能超过 {CONFIG.get('max_amount', 50000)} 元"}), 400

    method_key = data.get('method', 'alipay')
    method = next((m for m in CONFIG.get('pay_methods', [])
                   if m['key'] == method_key), None)
    if not method:
        return jsonify({'error': '不支持的支付方式'}), 400

    coupon_code = str(data.get('coupon_code', '') or '').strip()
    bonus = 0.0
    coupon = None

    with _store_lock:
        coupons = load_coupons()

        if coupon_code:
            coupon = next((c for c in coupons
                           if c['code'] == coupon_code and c['username'] == username), None)
            if not coupon:
                return jsonify({'error': '优惠券不存在或不属于当前账号'}), 404
            if coupon['status'] != '未使用':
                return jsonify({'error': '该优惠券已使用'}), 409
            if datetime.now() > datetime.strptime(coupon['expire_at'], '%Y-%m-%d %H:%M:%S'):
                coupon['status'] = '已过期'
                save_coupons(coupons)
                return jsonify({'error': '该优惠券已过期'}), 409
            if amount < float(coupon['threshold']):
                return jsonify({'error': f"该优惠券需充值满 {coupon['threshold']:g} 元才能使用"}), 409

            bonus = float(coupon['amount'])
            coupon['status'] = '已使用'
            coupon['used_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        # 返利：抽奖抽中的专属返利比例，按充值金额计算返利并计入到账
        rebate_rate = get_rebate_rate(username)
        rebate_amount = round(amount * rebate_rate / 100.0, 2)
        credited = round(amount + bonus + rebate_amount, 2)

        order = {
            'order_id': uuid.uuid4().hex[:16],
            'draft_no': order_draft_no(),
            'final_no': None,
            'username': username,
            'amount': amount,
            'bonus': bonus,
            'rebate_rate': rebate_rate,
            'rebate_amount': rebate_amount,
            'credited': credited,
            'payable': amount,
            'method': method['key'],
            'method_name': method['name'],
            'coupon_code': coupon_code or None,
            'status': '待支付',
            'created_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'paid_at': None,
        }
        orders = load_orders()
        orders.append(order)

        if coupon is not None:
            coupon['used_order'] = order['draft_no']
        save_orders(orders)
        save_coupons(coupons)

    logging.info('创建订单: %s 用户=%s 金额=%.2f 方式=%s 券=%s',
                 order['draft_no'], username, amount, method['name'], coupon_code or '无')
    return jsonify({'success': True, 'order': public_order(order),
                    'method': method})


@app.route('/api/orders/<order_id>/verify', methods=['POST'])
@login_required
def api_verify_order(order_id):
    """模拟验证：演示模式下直接判定支付成功，生成正式订单编号。"""
    username = session['username']

    with _store_lock:
        orders = load_orders()
        order = next((o for o in orders if o['order_id'] == order_id), None)
        if not order or order['username'] != username:
            return jsonify({'error': '订单不存在'}), 404
        if order['status'] == '已支付':
            return jsonify({'success': True, 'already': True, 'order': public_order(order)})
        if order['status'] != '待支付':
            return jsonify({'error': f"订单当前状态为「{order['status']}」，无法验证"}), 409

        # —— 模拟支付网关校验（不接真实通道）——
        order['status'] = '已支付'
        order['final_no'] = order_success_no()
        order['paid_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        save_orders(orders)

    logging.info('订单验证通过: %s -> %s', order['draft_no'], order['final_no'])
    return jsonify({'success': True, 'order': public_order(order)})


@app.route('/api/orders/<order_id>/cancel', methods=['POST'])
@login_required
def api_cancel_order(order_id):
    username = session['username']
    with _store_lock:
        orders = load_orders()
        order = next((o for o in orders if o['order_id'] == order_id), None)
        if not order or order['username'] != username:
            return jsonify({'error': '订单不存在'}), 404
        if order['status'] != '待支付':
            return jsonify({'error': '只有待支付订单可以取消'}), 409
        order['status'] = '已取消'
        save_orders(orders)

        # 释放订单占用的优惠券
        if order.get('coupon_code'):
            coupons = load_coupons()
            for c in coupons:
                if c['code'] == order['coupon_code'] and c.get('used_order') == order['draft_no']:
                    c['status'] = '未使用'
                    c['used_at'] = None
                    c['used_order'] = None
            save_coupons(coupons)

    return jsonify({'success': True, 'order': public_order(order)})


@app.route('/api/orders/<order_id>/method', methods=['POST'])
@login_required
def api_change_method(order_id):
    """待支付订单切换支付方式（收款码面板上切换支付宝/微信）"""
    data = request.get_json(silent=True) or {}
    method = next((m for m in CONFIG.get('pay_methods', [])
                   if m['key'] == data.get('method')), None)
    if not method:
        return jsonify({'error': '不支持的支付方式'}), 400

    username = session['username']
    with _store_lock:
        orders = load_orders()
        order = next((o for o in orders if o['order_id'] == order_id), None)
        if not order or order['username'] != username:
            return jsonify({'error': '订单不存在'}), 404
        if order['status'] != '待支付':
            return jsonify({'error': '订单已支付，不能切换支付方式'}), 409
        order['method'] = method['key']
        order['method_name'] = method['name']
        save_orders(orders)

    return jsonify({'success': True, 'order': public_order(order), 'method': method})


# ---------- 优惠券 ----------
@app.route('/api/coupons', methods=['GET'])
@login_required
def api_coupons():
    username = session['username']
    now = datetime.now()
    coupons = load_coupons()
    changed = False
    result = []
    for c in coupons:
        if c['username'] != username:
            continue
        if c['status'] == '未使用' and now > datetime.strptime(c['expire_at'], '%Y-%m-%d %H:%M:%S'):
            c['status'] = '已过期'
            changed = True
        result.append(public_coupon(c))
    if changed:
        save_coupons(coupons)
    result.sort(key=lambda c: c['granted_at'], reverse=True)
    return jsonify({'coupons': result})


# ---------- 返利抽奖 ----------
@app.route('/api/lottery/draw', methods=['POST'])
@login_required
def api_lottery_draw():
    """抽奖：名义区间为 1% ~ max_rate%，实际只在 min_rate（默认 5）以上取值。

    抽中的比例写入用户档案，成为其专属返利比例；每次抽奖覆盖上一次。
    """
    cfg = CONFIG.get('lottery', {})
    min_rate = int(cfg.get('min_rate', 5))
    max_rate = int(cfg.get('max_rate', 10))
    candidates = [v for v in range(1, max_rate + 1) if v >= min_rate] or [max_rate]
    percent = random.choice(candidates)

    username = session['username']
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    record = {
        'record_id': uuid.uuid4().hex[:12],
        'username': username,
        'percent': percent,
        'created_at': now,
    }

    with _store_lock:
        rebates = load_rebates()
        rebates.append(record)
        save_rebates(rebates)

        users = load_users()
        for u in users:
            if u['username'] == username:
                u['rebate_rate'] = percent
                u['rebate_updated_at'] = now
        save_users(users)

    logging.info('抽奖结果: 用户=%s 返利=%s%%', username, percent)
    return jsonify({
        'success': True,
        'percent': percent,
        'unit': cfg.get('unit', '%'),
        'rebate_rate': percent,
        'record': record,
    })


@app.route('/api/lottery/records', methods=['GET'])
@login_required
def api_lottery_records():
    username = session['username']
    records = [r for r in load_rebates() if r['username'] == username]
    records.sort(key=lambda r: r['created_at'], reverse=True)
    return jsonify({
        'records': records[:50],
        'count': len(records),
        'rebate_rate': get_rebate_rate(username),
    })


# ---------- 静态资源（收款码） ----------
@app.route('/static/qr/<path:filename>')
def qr_files(filename):
    return send_from_directory(os.path.join(BASE_DIR, 'static', 'qr'), filename)


if __name__ == '__main__':
    print(f'* 充值中心启动中: http://127.0.0.1:9001  (配置文件: {CONFIG_PATH})')
    app.run(host='0.0.0.0', port=9001)
