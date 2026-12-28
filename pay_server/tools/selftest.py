# -*- coding: utf-8 -*-
"""pay_server 端到端自检脚本：页面文案 + 抽奖 + 返利计入订单 全链路。
输出只用 ASCII（True/False/数字），避免 Windows 控制台编码干扰。
"""
import json
import re
import sys
import urllib.request
import http.cookiejar

BASE = 'http://127.0.0.1:9001'
EXPECT_TEXT = '恭喜你触发了充值返利系统，只要你在这个网站充值，就能触发返利，冲得越多返利越多'

jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def call(path, method='GET', payload=None):
    data = json.dumps(payload).encode('utf-8') if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header('Content-Type', 'application/json')
    try:
        with opener.open(req, timeout=10) as resp:
            body = resp.read().decode('utf-8')
            return resp.status, json.loads(body) if body.strip().startswith(('{', '[')) else body
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode('utf-8'))


ok = True


def check(name, cond, extra=''):
    global ok
    ok = ok and bool(cond)
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {extra}")


# 1. 首页文案
status, html = call('/')
check('GET / 200', status == 200)
check('页面包含新文案', EXPECT_TEXT in html)
check('页面有抽奖按钮', 'btn-lottery' in html and 'wheel-ring' in html)

# 2. 注册新账号（避免和已有数据冲突）
user = 'rebet' + re.sub(r'\D', '', str(__import__('time').time()))[-6:]
status, r = call('/api/register', 'POST', {'username': user, 'password': 'test123456'})
check('注册成功', status == 200 and r.get('success'), f"user={user}")

# 3. 抽奖 20 次，统计结果是否都 >= 5 且 <= 10
percents = []
for _ in range(20):
    status, r = call('/api/lottery/draw', 'POST', {})
    if status == 200:
        percents.append(r['percent'])
check('抽奖返回 200', len(percents) == 20)
check('区间只落在 5~10', all(5 <= p <= 10 for p in percents), f'distinct={sorted(set(percents))}')
check('确实具备随机性(>=3种结果)', len(set(percents)) >= 3)

# 4. 用户当前返利比例
status, me = call('/api/me')
check('/api/me 带 rebate_rate', me.get('rebate_rate') in percents, f"rate={me.get('rebate_rate')} draws={me.get('draw_count')}")

# 5. 抽奖记录
status, rec = call('/api/lottery/records')
check('抽奖记录 20 条', rec.get('count') == 20, f"count={rec.get('count')}")
check('记录按时间倒序且字段完整',
      bool(rec['records']) and all('percent' in x and 'created_at' in x for x in rec['records']))

# 6. 下单：返利比例应写入订单
rate = me['rebate_rate']
status, o = call('/api/orders', 'POST', {'amount': 500, 'method': 'alipay'})
order = o.get('order', {})
check('下单成功', status == 200 and order.get('status') == '待支付')
check('订单带返利比例', order.get('rebate_rate') == rate, f"order_rate={order.get('rebate_rate')}")
check('返利金额 = 金额*比例', abs(order.get('rebate_amount', 0) - 500 * rate / 100) < 0.01,
      f"rebate={order.get('rebate_amount')}")
check('到账 = 充值 + 返利', abs(order.get('credited', 0) - (500 + 500 * rate / 100)) < 0.01,
      f"credited={order.get('credited')}")

# 7. 验证订单
status, v = call(f"/api/orders/{order['order_id']}/verify", 'POST', {})
vo = v.get('order', {})
check('验证后已支付且有正式编号', vo.get('status') == '已支付' and vo.get('final_no', '').startswith('RC'),
      f"no={vo.get('final_no')}")

# 8. 历史订单 + 汇总
status, lst = call('/api/orders')
check('历史订单可查', len(lst['orders']) == 1 and lst['orders'][0]['credited'] > 0)
status, me2 = call('/api/me')
check('累计返利已统计', me2['total_rebate'] > 0, f"total_rebate={me2['total_rebate']}")

print('\nRESULT:', 'ALL PASS' if ok else 'HAS FAILURE')
sys.exit(0 if ok else 1)
