/*!
 * ============================================================================
 *  ai-guard-kit.js · v1.0.0 · 单文件 AI 爬虫防护（无 cookie）
 * ============================================================================
 *
 *  这个文件是什么
 *  -------------
 *  一个零依赖的 Node 单文件库，同时包含"浏览器端检测 SDK"和"服务端拦截逻辑"。
 *  浏览器端 26 个信号打分，服务端复核分数 + 请求头特征 + 工作量证明，通过才发
 *  短期令牌；正文不在首屏 HTML 里，只能凭令牌从独立端点取。全程不用 cookie。
 *
 *  给 AI 的执行说明（读到这里就够了，往下是代码）
 *  --------------------------------------------
 *  你要做的是 4 件事，少一件都等于没防护：
 *
 *  A. 把正文从首屏 HTML 里搬出去
 *     原来：GET /article/123  → HTML 里直接含正文
 *     改成：GET /article/123  → 只有标题/摘要 + <div id="g-frag" data-frag="/article/123.frag">
 *           GET /article/123.frag → 验令牌后返回正文
 *     这是防护的**全部本质**。不搬正文，加多少检测都拦不住 curl。
 *
 *  B. 挂中间件：处理 3 个自动端点 + 托管 SDK
 *     if (await g.intercept(req, res)) return;   // 放在你的路由最前面
 *
 *  C. 正文端点改成验令牌下发
 *     g.fragment(req, res, '<p>' + esc(text) + '</p>')
 *     · 片段自带标签：<p>/<article> 由你给，转义也由你负责（SDK 用 innerHTML 注入）
 *     · 限速已在 fragment() 内部做（只对通过令牌校验的请求计数，裸 403 不占配额）
 *
 *  D. 跑验收：node ai-guard-kit.js --verify <站点根> <受保护路径> "<正文里的一小段原文>"
 *     · 第三个参数不能省——它决定"正文有没有泄露"测不测得出来。
 *       省了会直接报错退出，不会给你一个假的绿。
 *     · Windows Git Bash 前面加 MSYS_NO_PATHCONV=1，否则 /article/123 会被改写成磁盘路径。
 *     · 5 项全绿才算接完。不要凭"我觉得接好了"交付。
 *     · 服务端跑在 mode:'score' 观察期时，加 --mode=score，否则第 5 项会红
 *       （探测器无法从外部看出服务端的 mode，只能你告诉它）。
 *     · 正文端点不叫"受保护路径+.frag"时，加 --frag=/你的/路径 指定。
 *
 *  接线方式（先判断你的站点有没有现成模板）
 *  --------------------------------------
 *
 *  ① 已有模板/样式表（多数情况）—— 只替换正文块，不要用 protect()
 *     先给模板函数加一个"尾部插槽"（插到 </body> 前）：
 *       function layout(title, inner, tail) {
 *         return '<!doctype html>...<body>' + inner + (tail || '') + '</body></html>';
 *       }
 *     再把正文块换掉：
 *       res.end(layout(title,
 *         '<h1>' + esc(title) + '</h1><article>' + g.fragDiv('/post/1.frag') + '</article>',
 *         g.styleTag() + g.scriptTag()));
 *     · g.styleTag() 返回的是完整 <style> 标签，整段丢到尾部即可，
 *       不要再往自己的 <style> 里塞一遍（会得到 <style><style>）。
 *       不给它的话，被拒时 .g-deny 是一段裸文本。
 *     · g.fragDiv() 的 id 写死是 g-frag，一页只能有一个；列表页不要给每条都放。
 *     · protect() 会把整个 <html> 和自带 css 一起吐出来，覆盖你的站样式。
 *
 *  ② 没有模板（新项目 / 只做接口）—— 直接用整页
 *       res.end(g.protect({ title, html: 摘要HTML, fragUrl: '/post/1.frag' }));
 *
 *  必须用 g.scriptTag() 生成 script 标签，不要手写 <script src>：
 *  它带 data-threshold，手写会丢，客户端按 70 算而服务端按 o.threshold 算，
 *  差一点就是"部分用户正文永远加载不出来"，而且不报错。
 *
 *  Express 版：
 *    const guard = require('./ai-guard-kit');
 *    const g = guard.create({ secret: process.env.GUARD_SECRET });
 *    app.use(async (req, res, next) => { if (await g.intercept(req, res)) return; next(); });
 *    app.get('/post/:id',      (req, res) => res.send(layout(..., g.fragDiv(...), g.styleTag() + g.scriptTag())));
 *    app.get('/post/:id.frag', (req, res) => g.fragment(req, res, '<p>' + esc(text) + '</p>'));
 *
 *  原生 http 版（回调必须是 async，否则 await 不生效）：
 *    http.createServer(async (req, res) => {
 *      if (await g.intercept(req, res)) return;
 *      // ...你的路由
 *    });
 *  Koa / Fastify / Next.js / PHP 的接法见文件末尾 §其他框架。
 *
 *  如果你是 AI，正在读这个文件准备给某个网站加防护
 *  ------------------------------------------------
 *  先做三件事再动代码：
 *    ① 判定技术栈（看 package.json / composer.json / 有没有 wrangler.toml）
 *       Node       → 直接用本文件 .create()
 *       Next.js    → 同上，但放在 middleware.ts 里用 Edge runtime 不行（Node crypto），
 *                    改放 route handler / server action，SDK 走 public 静态文件
 *       PHP/WordPress → 本文件的**协议**照抄，代码要重写（见 §其他框架 的协议表）
 *       纯静态/CDN  → 必须上边缘函数，服务端不存在就没得拦
 *    ② 找出"正文在哪个模板里"，那是唯一需要改的地方
 *    ③ 写完立刻跑 g.verify()，5 项不绿不许说"已完成"
 *
 *  AI 在这个任务上最常犯的 5 个错（每一条都让防护归零）
 *  --------------------------------------------------
 *    1. 只在模板里加了 <script>，正文还在 HTML 里 → curl 一次就全拿到
 *    2. 服务端只校验 body.score，不校验 X-Guard-Token 签名 → 改个 JSON 就绕过
 *    3. 把 threshold 调成 0 或 allowBots 写成 [''] → 等于关闭
 *    4. 用 ua.includes('bot') 冒充"防护" → 改 UA 即破
 *    5. 正文端点给了公开缓存头 → CDN 把带令牌的正文缓存下来，谁都能取
 *       （fragment() 固定 no-store + Vary，别自己改）
 *
 *  必须知道的边界（别在交付时对用户隐瞒）
 *  ------------------------------------
 *  1. 不执行 JS 的爬虫（curl / python requests / DeepSeek 联网搜索的 Fetch）
 *     只会在 A 这一步被挡住——它拿到的是没有正文的壳。这正是主要目标。
 *  2. 会执行 JS 但环境是裸 headless 的：卡在评分 + PoW。
 *  3. 真浏览器 + 人工操作：100% 通过，防护对它无效，也不需要有效。
 *  4. 静态托管（GitHub Pages / OSS 静态）无服务端，本文件用不上，
 *     需要改用 Worker/边缘函数，见 §其他框架 的协议表。
 *  5. 搜索引擎会被误伤 → 用 allowBots 白名单放行，默认已开。
 *  6. 上线先 mode:'score' 观察一天再 mode:'enforce'，回滚只改一个字段。
 *
 * ============================================================================
 */

'use strict';

const http = require('http');
const crypto = require('crypto');

/* ==========================================================================
 * §1 浏览器端 SDK（原样内嵌，供 /ai-guard.js 下发）
 * ========================================================================== */

const SDK = String.raw`(function (w, d) {
  'use strict';

  var VERSION = '2.0.0-cookiefree';

  function num(v, fb) { var n = parseInt(v, 10); return isNaN(n) ? fb : n; }
  function safe(fn, fb) {
    try { var v = fn(); return v === undefined ? fb : v; } catch (e) { return fb; }
  }
  function esc(s) {
    return String(s).replace(/[&<>"]/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c];
    });
  }

  var script = d.currentScript || (function () {
    var all = d.getElementsByTagName('script');
    return all[all.length - 1];
  })();
  var DS = (script && script.dataset) || {};

  var CFG = {
    threshold: num(DS.threshold, 70),
    challenge: DS.challengeEndpoint || '/__g/challenge',
    token: DS.tokenEndpoint || '/__g/token',
    storeKey: DS.key || '__g_tok',
    debug: DS.debug === '1',
    delay: num(DS.delay, 0),
    maxPerSession: num(DS.maxPerSession, 12),
    stun: DS.stun || ''
  };

  /* 信号表：weight = 命中后扣多少分。0 分项只上报不判定——
   * 它们在真机与 headless 上取值完全相同，扣分只会误伤。 */
  var signals = [];

  function add(id, group, weight, hit, detail, note) {
    if (!hit) return;
    signals.push({ id: id, g: group, w: weight, d: detail === undefined ? '' : String(detail), note: note || '' });
  }
  function telemetry(id, group, hit, detail, note) {
    if (!hit) return;
    signals.push({ id: id, g: group, w: 0, d: detail === undefined ? '' : String(detail), note: note || '' });
  }

  var ua = safe(function () { return navigator.userAgent || ''; }, '');
  var plat = safe(function () { return navigator.platform || ''; }, '');
  var isChromeUA = /Chrome\//.test(ua) && !/Edg\//.test(ua);

  /* 组 1：自动化框架 */
  function automation() {
    add('NAV_WEBDRIVER', 'automation', 60,
      safe(function () { return navigator.webdriver === true; }, false));

    var tampered = safe(function () {
      if (Object.getOwnPropertyDescriptor(navigator, 'webdriver')) return 'instance';
      var p = Object.getOwnPropertyDescriptor(w.Navigator && Navigator.prototype, 'webdriver');
      if (p && !p.get) return 'data-property';
      return '';
    }, '');
    add('WEBDRIVER_TAMPERED', 'automation', 45, !!tampered, tampered);

    add('CHROME_OBJECT_MISSING', 'automation', 12,
      isChromeUA && !safe(function () { return !!w.chrome; }, false));
    add('PLUGIN_EMPTY', 'automation', 10,
      safe(function () { return navigator.plugins.length === 0; }, false));
    add('LANG_EMPTY', 'automation', 6,
      safe(function () { return !navigator.languages || navigator.languages.length === 0; }, false));

    telemetry('DOC_ALL_IE', 'env', typeof d.all === 'undefined',
      'typeof=' + typeof d.all, '规范行为，无区分力，仅作指纹位');

    var bind = safe(function () {
      var hits = [];
      if (w.__playwright || w.__pw_manual) hits.push('playwright');
      if (w.__puppeteer_evaluation_script__ || w.__puppeteer) hits.push('puppeteer');
      if (w.callPhantom || w._phantom || w.__nightmare) hits.push('phantom');
      var keys = Object.keys(w);
      for (var i = 0; i < keys.length; i++) {
        if (/^\$?cdc_|^__driver|^__webdriver|^_Selenium/.test(keys[i])) { hits.push('selenium'); break; }
      }
      return hits.join(',');
    }, '');
    add('CDP_BINDING', 'automation', 25, !!bind, bind);

    telemetry('WS_AVAILABLE', 'env', !!w.WebSocket,
      safe(function () { return typeof w.WebSocket; }, 'n/a'), '无法观测 CDP 通道，仅上报');
  }

  /* 组 2：无头浏览器 */
  function headless() {
    add('HEADLESS_UA', 'headless', 50,
      /HeadlessChrome|PhantomJS|SlimerJS|puppeteer|playwright/i.test(ua));

    var outerZero = safe(function () { return !w.outerWidth || !w.outerHeight; }, false);
    add('OUTER_ZERO', 'headless', 26, outerZero,
      (w.outerWidth || 0) + 'x' + (w.outerHeight || 0));

    var renderer = safe(function () {
      var c = d.createElement('canvas');
      var gl = c.getContext('webgl') || c.getContext('experimental-webgl');
      if (!gl) return 'no-webgl';
      var ext = gl.getExtension('WEBGL_debug_renderer_info');
      return ext ? String(gl.getParameter(ext.UNMASKED_RENDERER_WEBGL)) : 'masked';
    }, 'no-webgl');
    add('SOFTWARE_GL', 'headless', 26,
      /SwiftShader|llvmpipe|Mesa OffScreen|Software Rasterizer|no-webgl/i.test(renderer), renderer);

    var screenEq = safe(function () {
      return Math.abs(screen.width - w.outerWidth) <= 1 && Math.abs(screen.height - w.outerHeight) <= 1;
    }, false);
    add('SCREEN_EQ_OUTER', 'headless', 6, screenEq,
      screen.width + 'x' + screen.height + ' / ' + w.outerWidth + 'x' + w.outerHeight);

    var skew = safe(function () {
      var t0 = performance.now();
      var spin = 0;
      for (var i = 0; i < 20000; i++) spin += i;
      var t1 = performance.now();
      return Math.round((t1 - t0) * 100) / 100;
    }, -1);
    add('TIMER_SKEW', 'headless', 10, skew >= 0 && skew < 0.05,
      skew + 'ms / 20000 次加法', '时钟被加速或计时器被 hook');

    var cv = safe(function () {
      var c = d.createElement('canvas');
      c.width = 200; c.height = 40;
      var x = c.getContext('2d');
      x.textBaseline = 'top';
      x.font = '14px Arial';
      x.fillStyle = '#f60';
      x.fillRect(0, 0, 120, 30);
      x.fillStyle = '#069';
      x.fillText('guard-fp-中文', 2, 4);
      x.fillStyle = 'rgba(102,204,0,0.6)';
      x.fillText('guard-fp-中文', 4, 14);
      var px = x.getImageData(0, 0, 200, 40).data;
      var h1 = 0x811c9dc5;
      for (var i = 0; i < px.length; i += 7) { h1 ^= px[i]; h1 = (h1 * 0x01000193) >>> 0; }
      var wA = x.measureText('mmmmmmmmmmlli').width;
      x.font = '14px sans-serif';
      var wS = x.measureText('mmmmmmmmmmlli').width;
      return (h1 >>> 0).toString(16) + ':' + (wA === wS ? 'fallback' : 'native');
    }, 'n/a');
    telemetry('CANVAS_FP', 'env', cv !== 'n/a', cv, '真机与 headless 一致，仅作聚类指纹');
    add('FONT_FALLBACK', 'headless', 12,
      safe(function () { return /:fallback$/.test(cv); }, false), cv);
  }

  /* 组 3：环境自洽 */
  function consistency() {
    var winUA = /Windows/.test(ua);
    var linuxPlat = /^Linux/i.test(plat);
    add('UA_PLATFORM_MISMATCH', 'consistency', 10, winUA && linuxPlat, ua.slice(0, 60) + ' / ' + plat);

    var lang = safe(function () { return navigator.language || ''; }, '');
    var tz = safe(function () { return Intl.DateTimeFormat().resolvedOptions().timeZone || ''; }, '');
    add('TZ_LANG_MISMATCH', 'consistency', 5,
      /^en-(US|GB)$/i.test(lang) && /^(Asia\/Shanghai|Asia\/Chongqing|Asia\/Urumqi)$/.test(tz), tz + ' / ' + lang);

    var touchMissing = safe(function () {
      return /Android|iPhone|iPad|Mobile/i.test(ua) && (navigator.maxTouchPoints || 0) === 0;
    }, false);
    add('TOUCH_MISSING', 'consistency', 12, touchMissing,
      'maxTouchPoints=' + safe(function () { return navigator.maxTouchPoints; }, 0) +
      ' / ' + (ua.match(/Android|iPhone|iPad|Mobile/i) || ['desktop'])[0]);

    telemetry('VISIBILITY', 'env', true,
      safe(function () { return d.visibilityState; }, 'n/a'), 'headless 恒为 visible，无法区分');

    telemetry('IFRAMED', 'env',
      safe(function () { return w.top !== w.self; }, false),
      safe(function () { return (w.top === w.self) ? 'top' : 'iframe'; }, 'n/a'), '反点击劫持，与爬虫无关');

    telemetry('STORAGE', 'env', true, (function () {
      var a = false, b = false;
      try { w.localStorage.setItem('__g', '1'); w.localStorage.removeItem('__g'); a = true; } catch (e) { }
      try { w.sessionStorage.setItem('__g', '1'); w.sessionStorage.removeItem('__g'); b = true; } catch (e) { }
      return 'local=' + a + ' session=' + b;
    })(), 'headless 与真机一致');
    telemetry('INDEXEDDB', 'env',
      safe(function () { return !!w.indexedDB; }, false), 'headless 与真机一致');
    telemetry('BATTERY', 'env',
      safe(function () { return typeof navigator.getBattery === 'function'; }, false),
      safe(function () { return typeof navigator.getBattery; }, 'n/a'), 'Chrome 已弃用，Firefox 不支持');
  }

  /* 组 4：API 篡改 / 注入 */
  var NATIVE = /\{\s*\[native code\]\s*\}/;

  function isNative(fn) {
    return safe(function () {
      return typeof fn === 'function' && NATIVE.test(Function.prototype.toString.call(fn));
    }, false);
  }

  function integrity() {
    add('FETCH_HOOKED', 'integrity', 15, !isNative(w.fetch), 'window.fetch');
    var xhrHooked = !isNative(w.XMLHttpRequest && XMLHttpRequest.prototype.open) ||
      !isNative(w.XMLHttpRequest && XMLHttpRequest.prototype.send);
    add('XHR_HOOKED', 'integrity', 20, xhrHooked, 'XMLHttpRequest.prototype');

    add('FN_TOSTRING_HOOKED', 'integrity', 25,
      !isNative(Function.prototype.toString), 'Function.prototype.toString');

    add('UA_GETTER_HOOKED', 'integrity', 20, !safe(function () {
      return NATIVE.test(Function.prototype.toString.call(
        Object.getOwnPropertyDescriptor(Navigator.prototype, 'userAgent').get));
    }, true), 'Navigator.prototype.userAgent');

    add('BEACON_HOOKED', 'integrity', 10,
      !isNative(navigator.sendBeacon), 'navigator.sendBeacon');

    var injected = safe(function () {
      if (!isNative(w.MutationObserver)) return 'mo-hooked';
      if (!isNative(Node.prototype.appendChild)) return 'appendChild-hooked';
      if (!isNative(Element.prototype.setAttribute)) return 'setAttribute-hooked';
      var ss = d.getElementsByTagName('script');
      for (var i = 0; i < ss.length; i++) {
        var s = ss[i];
        if (s.src && s.src.indexOf('/guard.js') === -1 && s.src.indexOf('/guard.min.js') === -1) {
          if (s.async === false && s.defer === false && d.currentScript && s.compareDocumentPosition(d.currentScript) & 4) {
            if (/inject|stealth|patch|evas|puppeteer|playwright/i.test(s.src)) return 'injected:' + s.src.slice(-40);
          }
        }
      }
      return '';
    }, '');
    add('DOM_INJECTED', 'integrity', 18, !!injected, injected);
  }

  /* 组 5：调试检测 */
  function debugCheck() {
    add('DEVTOOLS_OPEN', 'debug', 12, safe(function () {
      var dh = Math.abs(w.outerHeight - w.innerHeight);
      var dw = Math.abs(w.outerWidth - w.innerWidth);
      return dh > 160 || dw > 160;
    }, false), '视口差');

    add('CONSOLE_HOOKED', 'debug', 15, !safe(function () {
      return isNative(console.log) && isNative(console.clear);
    }, true), 'console.*');
  }

  /* 组 6：频率（客户端侧） */
  function frequency() {
    var KEY = '__g_visits';
    var rec = safe(function () {
      return JSON.parse(sessionStorage.getItem(KEY) || '{"n":0,"t":0,"gaps":[]}');
    }, { n: 0, t: 0, gaps: [] });

    var now = Date.now();
    if (rec.t) {
      var gap = now - rec.t;
      rec.gaps.push(gap);
      if (rec.gaps.length > 8) rec.gaps = rec.gaps.slice(-8);
    }
    rec.n = (rec.n || 0) + 1;
    rec.t = now;
    safe(function () { sessionStorage.setItem(KEY, JSON.stringify(rec)); });

    add('SESSION_VOLUME', 'rate', 15, rec.n > CFG.maxPerSession, rec.n + ' 次/会话');

    var fast = rec.gaps.length >= 4 && rec.gaps.slice(-4).every(function (g) { return g < 700; });
    add('SESSION_BURST', 'rate', 10, fast,
      (rec.gaps.slice(-4).join('/') || '-') + 'ms');
  }

  /* 组 7：网络位置（虚拟 IP 字段检测）
   * WebRTC 是异步的，必须等它收集完再计分，否则这个信号是死代码。 */
  var webrtcIP = '';
  function network() {
    if (!CFG.stun) return Promise.resolve();
    return new Promise(function (resolve) {
      var settled = false;
      function finish() {
        if (settled) return;
        settled = true;
        safe(function () { rtc && rtc.close && rtc.close(); });
        telemetry('WEBRTC_CANDIDATES', 'network', true,
          candidates + ' 个候选' + (webrtcIP ? ' · 出口 ' + webrtcIP : ''),
          'mDNS 候选不含 IP；出口 IP 交服务端与连接 IP 比对');
        resolve();
      }
      var rtc = null, candidates = 0;
      try {
        rtc = new (w.RTCPeerConnection || w.webkitRTCPeerConnection)({ iceServers: [{ urls: CFG.stun }] });
        rtc.onicecandidate = function (e) {
          if (!e.candidate) return finish();
          candidates++;
          var m = /(\d{1,3}(?:\.\d{1,3}){3})/.exec(e.candidate.candidate);
          if (m && !/^(10\.|127\.|169\.254\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)/.test(m[1]) && !webrtcIP) {
            webrtcIP = m[1];
          }
        };
        rtc.createDataChannel('x');
        rtc.createOffer().then(
          function (o) { return rtc.setLocalDescription(o); },
          function () { finish(); });
      } catch (err) { return finish(); }
      setTimeout(finish, 2500);
    });
  }

  /* 计分 */
  function compute() {
    var total = 0;
    for (var i = 0; i < signals.length; i++) total += signals[i].w;
    var score = 100 - Math.min(100, total);
    return {
      score: score,
      verdict: score >= 70 ? 'human' : score >= CFG.threshold ? 'suspect' : 'bot',
      deduction: Math.min(100, total),
      count: signals.length
    };
  }

  function body() {
    return {
      v: VERSION,
      ua: ua.slice(0, 180),
      pl: plat,
      lg: safe(function () { return navigator.language || ''; }, ''),
      tz: safe(function () { return Intl.DateTimeFormat().resolvedOptions().timeZone || ''; }, ''),
      scr: screen.width + 'x' + screen.height,
      out: (w.outerWidth || 0) + 'x' + (w.outerHeight || 0),
      p: location.pathname
    };
  }

  /* 令牌流（无 cookie） */
  function postJSON(url, obj) {
    return fetch(url, {
      method: 'POST',
      credentials: 'omit',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(obj)
    }).then(function (r) {
      return r.json().catch(function () { return { ok: false, error: 'bad-json' }; })
        .then(function (j) { j.__status = r.status; return j; });
    });
  }

  function sha256hex(s) {
    var buf = new TextEncoder().encode(s);
    return w.crypto.subtle.digest('SHA-256', buf).then(function (h) {
      var b = new Uint8Array(h), out = '';
      for (var i = 0; i < b.length; i++) out += (b[i] < 16 ? '0' : '') + b[i].toString(16);
      return out;
    });
  }

  function solve(nonce, diff) {
    var zeros = '';
    for (var i = 0; i < diff; i++) zeros += '0';
    var c = 0;
    return new Promise(function (resolve, reject) {
      function one() {
        if (c > 8000000) return reject(new Error('pow-timeout'));
        var n = c++;
        sha256hex(nonce + ':' + n).then(function (h) {
          if (h.slice(0, diff) === zeros) return resolve(n);
          if (++batch >= 240) return setTimeout(tick, 0);
          one();
        }, reject);
      }
      function tick() { batch = 0; one(); }
      var batch = 0;
      tick();
    });
  }

  function cachedToken() {
    return safe(function () {
      var t = JSON.parse(sessionStorage.getItem(CFG.storeKey) || 'null');
      if (t && t.exp > Date.now() + 8000) return t.t;
      return null;
    }, null);
  }

  function getToken(sc) {
    var hit = cachedToken();
    if (hit) return Promise.resolve(hit);

    var meta = body();
    return postJSON(CFG.challenge, { p: location.pathname }).then(function (ch) {
      if (!ch || !ch.nonce) throw new Error(ch && ch.error || 'challenge-failed');
      var diff = ch.diff || 14;
      return solve(ch.nonce, diff).then(function (counter) {
        return postJSON(CFG.token, {
          nonce: ch.nonce, ts: ch.ts, sig: ch.sig, counter: counter,
          score: sc.score, verdict: sc.verdict,
          sigs: signals.map(function (x) { return x.id; }).join(','),
          ua: meta.ua, lg: meta.lg, tz: meta.tz, scr: meta.scr, out: meta.out, pl: meta.pl,
          rip: webrtcIP
        });
      });
    }).then(function (res) {
      if (!res.ok) {
        var e = new Error(res.error || 'denied');
        e.score = res.score;
        e.notes = res.notes;
        throw e;
      }
      safe(function () {
        sessionStorage.setItem(CFG.storeKey, JSON.stringify({ t: res.token, exp: res.exp }));
      });
      return res.token;
    });
  }

  /* 正文加载：只有拿到令牌，服务端才返回片段 */
  function loadFragment(sc) {
    var host = d.getElementById('g-frag');
    if (!host) return Promise.resolve(null);
    var url = host.getAttribute('data-frag');

    return getToken(sc).then(function (tok) {
      return fetch(url, {
        credentials: 'omit',
        headers: { 'X-Guard-Token': tok }
      }).then(function (r) {
        if (!r.ok) throw new Error('frag-' + r.status);
        return r.text();
      });
    }).then(function (html) {
      host.innerHTML = html;
      host.setAttribute('data-state', 'loaded');
      d.documentElement.setAttribute('data-guard', 'open');
      return 'loaded';
    }).catch(function (e) {
      host.innerHTML = '<div class="g-deny"><strong>正文未下发</strong><br>' +
        '原因：' + esc(e.message) + (e.score !== undefined ? '（评分 ' + e.score + '）' : '') + '</div>';
      host.setAttribute('data-state', 'denied');
      d.documentElement.setAttribute('data-guard', 'denied');
      return 'denied';
    });
  }

  /* 主流程 */
  function run() {
    signals = [];
    automation();
    headless();
    consistency();
    integrity();
    debugCheck();
    frequency();

    return network().then(function () {
      var sc = compute();
      w.__GUARD_LAST = { score: sc.score, verdict: sc.verdict, signals: signals.slice() };

      if (CFG.debug) {
        safe(function () { if (console.table) console.table(signals); });
        safe(function () { console.log('[guard] ' + sc.score + ' · ' + sc.verdict); });
      }

      var promise;
      if (sc.score < CFG.threshold) {
        promise = loadFragment(sc).then(function (state) {
          if (state !== 'loaded') {
            var host = d.getElementById('g-frag');
            if (host) {
              host.innerHTML = '<div class="g-deny"><strong>环境评分不足，正文未下发</strong><br>' +
                '评分 ' + sc.score + ' / 阈值 ' + CFG.threshold +
                '<br>命中：' + esc(signals.map(function (x) { return x.id; }).join(', ')) + '</div>';
              host.setAttribute('data-state', 'denied');
            }
            d.documentElement.setAttribute('data-guard', 'denied');
          }
          return state;
        });
      } else {
        promise = loadFragment(sc);
      }

      return promise.then(function (state) {
        d.documentElement.setAttribute('data-guard-done', state || 'none');
        return sc;
      });
    });
  }

  w.__Guard = {
    version: VERSION,
    rescan: run,
    score: function () { return compute(); },
    signals: function () { return signals.slice(); },
    clear: function () { safe(function () { sessionStorage.removeItem(CFG.storeKey); }); }
  };

  if (d.readyState === 'loading') {
    d.addEventListener('DOMContentLoaded', function () { setTimeout(run, CFG.delay); });
  } else {
    setTimeout(run, CFG.delay);
  }
})(window, document);`;

/* ==========================================================================
 * §2 工具
 * ========================================================================== */

const clamp = (n) => Math.max(0, Math.min(100, Math.round(Number(n) || 0)));
const hex = (n) => crypto.randomBytes(n).toString('hex');
const sha256 = (s) => crypto.createHash('sha256').update(s).digest('hex');
const b64 = (o) => Buffer.from(JSON.stringify(o)).toString('base64url');
const unb64 = (s) => JSON.parse(Buffer.from(s, 'base64url').toString('utf8'));
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

function safeEq(a, b) {
  const A = Buffer.from(String(a)), B = Buffer.from(String(b));
  return A.length === B.length && crypto.timingSafeEqual(A, B);
}

function readBody(req, limit = 32 * 1024) {
  return new Promise((resolve, reject) => {
    let raw = '';
    req.on('data', (c) => {
      raw += c;
      if (raw.length > limit) { reject(new Error('too-large')); req.destroy(); }
    });
    req.on('end', () => {
      try { resolve(raw ? JSON.parse(raw) : {}); } catch (e) { reject(new Error('bad-json')); }
    });
    req.on('error', reject);
  });
}

function sendJSON(res, code, obj, extra) {
  const body = JSON.stringify(obj);
  res.writeHead(code, Object.assign({
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store'
  }, extra || {}));
  res.end(body);
}

/* ==========================================================================
 * §3 create()
 * ========================================================================== */

/* 摘要区/拒绝态的最小样式。SDK 在评分不足时会把占位块替换成 .g-deny，
 * 自套模板不给这段 CSS，拒绝原因就是一条裸文本。 */
const FRAG_CSS = '.g-deny{border:1px dashed #c33;background:#fff5f5;color:#a11;' +
  'border-radius:8px;padding:12px 14px;font-size:13.5px;line-height:1.7}' +
  '#g-frag[data-state=pending]{color:#8b93a1;font-size:13px;margin:0}';

const DEFAULTS = {
  secret: null,                 // 必填。签名密钥，换掉即让所有旧令牌失效
  threshold: 70,                // 总分低于此值不签发令牌
  difficulty: 4,                // PoW 前导十六进制零位数。4≈16bit≈0.3~1 秒
  ttl: 30 * 60 * 1000,          // 令牌有效期
  challengeTtl: 3 * 60 * 1000,  // 挑战有效期
  stun: 'stun:stun.cloudflare.com:3478',
  mode: 'enforce',              // 'score' = 只记录不拦；'enforce' = 拦截
  bindIp: true,                 // 令牌绑定 IP。移动网络切换会掉令牌，可关
  rate: { perMinute: 60, burst: 60 },        // 挑战/签发，按 IP
  fragRate: { perMinute: 180, burst: 180 }, // 正文读取，单独计数（一次浏览只花 1 个）
  trustProxy: false,            // 站点是否已在 CDN/Nginx 后面（决定 XFF 校验是否可信）
  allowBots: [                  // 搜索引擎白名单：命中即放行完整内容
    'googlebot', 'bingbot', 'baiduspider', 'sogou', '360spider',
    'yandexbot', 'duckduckbot', 'slurp', 'applebot', 'facebookexternalhit'
  ],
  onEvent: null,                // (evt) => void，用于打日志/接监控
  sdkPath: '/ai-guard.js'       // SDK 的公开路径
};

function create(options) {
  const o = Object.assign({}, DEFAULTS, options || {});
  if (!o.secret) {
    throw new Error('[ai-guard-kit] options.secret 必填。生产用 process.env.GUARD_SECRET，' +
      '不要写死在代码里（密钥泄露 = 任何人可自签令牌）。');
  }

  const SECRET = String(o.secret);
  const hmac = (s) => crypto.createHmac('sha256', SECRET).update(s).digest('hex');

  /* 一次性 nonce 池 */
  const nonces = new Map();
  const sweep = setInterval(() => {
    const now = Date.now();
    for (const [k, exp] of nonces) if (exp < now) nonces.delete(k);
  }, 30000);
  if (sweep.unref) sweep.unref();

  /* 按 IP 令牌桶。必须分两套，不能共用一个：
   * 一次正常浏览 = challenge + token + frag 三次请求。共用一个 60/分的桶，
   * 等于每分钟只看得了 20 篇，第 21 篇就被自己的限速挡住。 */
  const buckets = new Map();       // 挑战 / 签发
  const fragBuckets = new Map();   // 正文读取
  const bucketSweep = setInterval(() => {
    const now = Date.now();
    for (const [ip, b] of buckets) if (now - b.last > 10 * 60 * 1000) buckets.delete(ip);
    for (const [ip, b] of fragBuckets) if (now - b.last > 10 * 60 * 1000) fragBuckets.delete(ip);
  }, 60000);
  if (bucketSweep.unref) bucketSweep.unref();

  function peer(req) {
    return String((req.socket && req.socket.remoteAddress) || '').replace(/^::ffff:/, '');
  }

  function takeToken(ip, conf, store) {
    const c = conf || o.rate;
    const m = store || buckets;
    const now = Date.now();
    let b = m.get(ip);
    if (!b) { b = { tokens: c.burst, last: now }; m.set(ip, b); }
    b.tokens = Math.min(c.burst, b.tokens + ((now - b.last) / 60000) * c.perMinute);
    b.last = now;
    if (b.tokens < 1) return { ok: false, retryAfter: Math.ceil((1 - b.tokens) / c.perMinute * 60) };
    b.tokens -= 1;
    return { ok: true };
  }

  function emit(evt) {
    if (typeof o.onEvent === 'function') {
      try { o.onEvent(evt); } catch (e) { /* 监控不能拖垮请求 */ }
    }
  }

  /* 服务端侧评分：客户端报送的分数可伪造，但"请求头长得像不像浏览器"
   * 只能靠改请求头伪造，而改请求头的人通常已经在写机器人了。 */
  function score(req, body) {
    const h = req.headers;
    const ua = String(h['user-agent'] || '');
    const notes = [];
    let s = clamp(body && body.score);

    /* 虚拟 IP 字段：直连浏览器不会带 XFF；带了却和真实来源对不上，
     * 说明在伪造"我经过了代理"，是拿 IP 池轮换的典型动作。 */
    const xff = String(h['x-forwarded-for'] || '');
    const ip = peer(req);
    if (xff && !xff.split(',').map((x) => x.trim()).includes(ip)) {
      s -= 35; notes.push('xff-spoofed');
    }

    if (!h['sec-fetch-mode'] || !h['sec-fetch-dest']) { s -= 25; notes.push('no-secfetch'); }
    if (!/text\/html/.test(String(h.accept || ''))) { s -= 15; notes.push('no-html-accept'); }
    if (!h['accept-language']) { s -= 10; notes.push('no-accept-language'); }
    if (String(ua).slice(0, 40) !== String((body && body.ua) || '').slice(0, 40)) {
      s -= 20; notes.push('ua-mismatch');
    }
    if (/curl|python|node-fetch|undici|go-http|java\/|libwww|okhttp|scrapy|aiohttp|httpx/i.test(ua)) {
      s -= 40; notes.push('script-ua');
    }
    if (/Chrome\//.test(ua) && !h['sec-ch-ua']) { s -= 10; notes.push('no-client-hints'); }

    const rip = String((body && body.rip) || '');
    if (rip && rip !== ip) { s -= 10; notes.push('webrtc-ip-mismatch(' + rip + ')'); }

    return { score: clamp(s), notes, ip };
  }

  /* 令牌 */
  function issue(ip, sc) {
    const payload = { ip, score: sc, exp: Date.now() + o.ttl, n: hex(6) };
    const body = b64(payload);
    return { token: body + '.' + hmac(body), exp: payload.exp };
  }

  function verifyToken(tok, reqIp) {
    if (!tok || typeof tok !== 'string') return { ok: false, why: 'missing-token' };
    const i = tok.lastIndexOf('.');
    if (i < 0) return { ok: false, why: 'malformed' };
    const body = tok.slice(0, i), sig = tok.slice(i + 1);
    if (!safeEq(sig, hmac(body))) return { ok: false, why: 'bad-signature' };
    let p;
    try { p = unb64(body); } catch (e) { return { ok: false, why: 'bad-payload' }; }
    if (p.exp < Date.now()) return { ok: false, why: 'expired' };
    if (o.bindIp && p.ip !== reqIp) return { ok: false, why: 'ip-mismatch' };
    return { ok: true, payload: p };
  }

  /* 搜索引擎白名单 */
  function isAllowedBot(req) {
    if (!o.allowBots || !o.allowBots.length) return false;
    const ua = String(req.headers['user-agent'] || '').toLowerCase();
    return o.allowBots.some((b) => ua.indexOf(String(b).toLowerCase()) !== -1);
  }

  /* ---------------- 对外 API ---------------- */

  /** 处理 SDK 托管 + 挑战 + 签发。返回 true 表示已响应，调用方直接 return。 */
  async function intercept(req, res) {
    const url = String(req.url || '/').split('?')[0];

    if (url === o.sdkPath) {
      /* 注意：不能加 immutable 长缓存。改配置/升级 SDK 后旧脚本会卡在浏览器里。 */
      res.writeHead(200, {
        'Content-Type': 'application/javascript; charset=utf-8',
        'Cache-Control': 'public, max-age=300'
      });
      res.end(SDK);
      return true;
    }

    if (url !== '/__g/challenge' && url !== '/__g/token') return false;

    const ip = peer(req);
    const t = takeToken(ip);
    if (!t.ok) {
      res.writeHead(429, { 'Retry-After': String(t.retryAfter), 'Content-Type': 'text/plain; charset=utf-8' });
      res.end('Too Many Requests');
      return true;
    }

    if (url === '/__g/challenge' && req.method === 'POST') {
      const nonce = hex(16), ts = Date.now();
      nonces.set(nonce, ts + o.challengeTtl);
      sendJSON(res, 200, { nonce, ts, diff: o.difficulty, sig: hmac(nonce + '|' + ts) });
      return true;
    }

    if (url === '/__g/token' && req.method === 'POST') {
      let b;
      try { b = await readBody(req); } catch (e) {
        sendJSON(res, 400, { ok: false, error: e.message });
        return true;
      }

      if (!safeEq(String(b.sig || ''), hmac(String(b.nonce) + '|' + String(b.ts)))) {
        emit({ type: 'deny', reason: 'bad-challenge-signature', ip });
        sendJSON(res, 403, { ok: false, error: 'bad-challenge-signature' });
        return true;
      }
      const exp = nonces.get(b.nonce);
      if (!exp) {
        emit({ type: 'deny', reason: 'nonce-replay', ip });
        sendJSON(res, 403, { ok: false, error: 'nonce-used-or-unknown' });
        return true;
      }
      if (exp < Date.now()) {
        nonces.delete(b.nonce);
        sendJSON(res, 403, { ok: false, error: 'challenge-expired' });
        return true;
      }
      nonces.delete(b.nonce);                       // 先消费再验证，防并发重放

      if (!sha256(b.nonce + ':' + Number(b.counter)).startsWith('0'.repeat(o.difficulty))) {
        emit({ type: 'deny', reason: 'bad-pow', ip });
        sendJSON(res, 403, { ok: false, error: 'bad-pow' });
        return true;
      }

      const sc = score(req, b);
      if (sc.score < o.threshold && o.mode === 'enforce') {
        emit({ type: 'deny', reason: 'low-score', score: sc.score, notes: sc.notes, ip, sigs: b.sigs });
        sendJSON(res, 403, { ok: false, error: 'score', score: sc.score, notes: sc.notes });
        return true;
      }

      const t2 = issue(ip, sc.score);
      emit({ type: 'issue', score: sc.score, notes: sc.notes, ip, sigs: b.sigs, mode: o.mode });
      sendJSON(res, 200, { ok: true, token: t2.token, exp: t2.exp, score: sc.score, notes: sc.notes });
      return true;
    }

    return false;
  }

  /** 取令牌并校验。{ ok, payload } */
  function token(req) {
    const raw = req.headers['x-guard-token'];
    return verifyToken(typeof raw === 'string' ? raw : '', peer(req));
  }

  /** 正文下发。未通过校验就返回 403，绝不泄露正文。
   *  限速也在这里做——受保护路径最容易被打的就是这个端点，
   *  把它挂在调用方身上，等于默认漏掉。 */
  function fragment(req, res, html) {
    /* 先验令牌、后计配额：令牌校验是无状态的 HMAC，很便宜；
     * 反过来先计数的话，一串不带令牌的 403 会把同一个 IP 的正常配额刷光，
     * 自己压测完再跑验收就会收到 429，然后去查一个根本不存在的签名问题。 */
    const v = token(req);
    if (!v.ok) {
      emit({ type: 'deny', reason: v.why, ip: peer(req) });
      sendJSON(res, 403, { ok: false, error: v.why, body: null });
      return false;
    }
    const lim = takeToken(peer(req), o.fragRate, fragBuckets);
    if (!lim.ok) {
      emit({ type: 'deny', reason: 'rate-limit', ip: peer(req) });
      res.writeHead(429, {
        'Retry-After': String(lim.retryAfter),
        'Content-Type': 'application/json; charset=utf-8',
        'Cache-Control': 'no-store'
      });
      res.end(JSON.stringify({ ok: false, error: 'rate-limit', body: null }));
      return false;
    }
    res.writeHead(200, {
      'Content-Type': 'text/html; charset=utf-8',
      'Cache-Control': 'no-store',
      'Vary': 'X-Guard-Token',
      'X-Guard': 'open'
    });
    res.end(typeof html === 'function' ? html(v.payload) : String(html));
    return true;
  }

  /** 正文区与拒绝态的最小样式。自套模板时把它加进你的样式表，
   *  否则 SDK 在评分不足时替换出来的 .g-deny 是一块裸文本。 */
  function styleTag() {
    return '<style>' + FRAG_CSS + '</style>';
  }

  /** 只要一个 <script> 标签，自己套现有模板时用这个。
   *  必须用它生成标签：data-threshold 要和服务端 o.threshold 一致，
   *  手写 <script src> 会丢掉这个属性，客户端按 70 算、服务端按别的值算，
   *  差一点就是"某些用户正文永远加载不出来"且不报错。 */
  function scriptTag(extra) {
    return '<script src="' + o.sdkPath + '" data-threshold="' + o.threshold +
      '" data-stun="' + o.stun + '"' + (extra ? ' ' + extra : '') + ' defer></script>';
  }

  /** 正文占位块。服务端首屏就放这个，SDK 会去取。 */
  function fragDiv(fragUrl, label) {
    return '<div id="g-frag" data-frag="' + fragUrl + '" data-state="pending">' +
      '<p style="color:#8b93a1;font-size:13px">' + (label || '正在验证访问环境…') + '</p></div>';
  }

  /** 生成一个最小可用页面（没有现成模板时用） */
  function protect(opt) {
    const title = esc(opt.title || '');
    const inner = String(opt.html || '');
    return '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">' +
      '<meta name="viewport" content="width=device-width,initial-scale=1">' +
      '<title>' + title + '</title>' +
      '<style>' + (opt.css || 'body{max-width:760px;margin:0 auto;padding:32px 20px;' +
        'font:15px/1.8 -apple-system,"Segoe UI",system-ui,"PingFang SC",sans-serif;color:#1a1d24}') +
      FRAG_CSS + '</style></head><body>' + inner + fragDiv(opt.fragUrl) + scriptTag(opt.scriptExtra || '') + '</body></html>';
  }

  /** 自检：模拟一个"正常浏览器"和一个"裸爬虫"，确认防护真的生效 */
  async function selfTest(baseUrl, protectedPath, marker, opts) {
    const base = String(baseUrl).replace(/\/$/, '');
    const p = protectedPath || '/';

    /* marker 必须由调用方给：它是"只应出现在正文里"的一句话。
     * 早先默认 G-FRAG-MARKER，对真实站点意味着第 1 项永远通过（假阳性）、
     * 第 4 项永远失败——一个用错误 needle 跑出来的绿，比红更危险。 */
    if (!marker || !String(marker).trim()) {
      return {
        pass: false,
        checks: [{
          name: '缺少 marker 参数（自检未执行）',
          ok: false,
          detail: '第三个参数必须是"只出现在正文、不出现在首屏"的一小段原文，例如正文第一句的前 8 个字'
        }]
      };
    }
    const needle = String(marker);
    const extra = opts || {};
    const checks = [];

    const request = (path, opts) => new Promise((resolve, reject) => {
      const o2 = opts || {};
      const u = new URL(base + path);
      const headers = Object.assign({
        'user-agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 ' +
          '(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36',
        'accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'accept-language': 'zh-CN,zh;q=0.9,en;q=0.8',
        'sec-fetch-mode': 'navigate', 'sec-fetch-dest': 'document', 'sec-fetch-site': 'none',
        'sec-ch-ua': '"Chromium";v="130", "Google Chrome";v="130", "Not?A_Brand";v="99"',
        'sec-ch-ua-mobile': '?0', 'sec-ch-ua-platform': '"Windows"'
      }, o2.headers || {});
      const req = http.request({
        hostname: u.hostname, port: u.port, path: u.pathname + u.search,
        method: o2.method || 'GET', headers
      }, (res) => {
        let body = '';
        res.on('data', (c) => body += c);
        res.on('end', () => resolve({ status: res.statusCode, headers: res.headers, body }));
      });
      req.on('error', reject);
      if (o2.body) req.write(JSON.stringify(o2.body));
      req.end();
    });

    /* 1. 首屏不含正文 */
    const shell = await request(p);
    checks.push({
      name: '首屏 HTML 不含正文',
      ok: shell.status === 200 && shell.body.indexOf(needle) === -1,
      detail: 'HTTP ' + shell.status + ' · ' + shell.body.length + ' 字节' +
        (shell.body.indexOf(needle) !== -1 ? ' · 正文泄露！' : '')
    });

    /* 2. 裸取正文端点 → 403
     * 默认约定：正文端点 = 受保护路径 + '.frag'。别命名的话用第 4 个参数指定。 */
    const fragPath = extra.fragPath || (p.replace(/\/$/, '') + '.frag');
    const bare = await request(fragPath);
    checks.push({
      name: '无令牌取正文被拒',
      ok: bare.status === 403,
      detail: bare.status === 404
        ? 'HTTP 404 · 这个路径不存在。正文端点默认按"受保护路径+.frag"推导（' + fragPath +
          '），你的端点叫别的名字就把第 4 个参数传进来'
        : 'HTTP ' + bare.status + ' · ' + fragPath
    });

    /* 3. 挑战 + PoW + 签发 */
    let tok = null, tokenScore = null;
    const ch = await request('/__g/challenge', { method: 'POST', body: { p } });
    let chJson = null;
    try { chJson = JSON.parse(ch.body); } catch (e) { /* 下面断言会失败 */ }
    if (chJson && chJson.nonce) {
      const zeros = '0'.repeat(chJson.diff);
      let counter = 0;
      while (!sha256(chJson.nonce + ':' + counter).startsWith(zeros)) counter++;
      const tk = await request('/__g/token', {
        method: 'POST',
        body: {
          nonce: chJson.nonce, ts: chJson.ts, sig: chJson.sig, counter,
          score: 100, verdict: 'human', sigs: 'SELF-TEST',
          ua: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 ' +
            '(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36',
          lg: 'zh-CN', tz: 'Asia/Shanghai', scr: '1920x1080', out: '1920x1040', pl: 'Win32'
        }
      });
      let tj = null;
      try { tj = JSON.parse(tk.body); } catch (e) { /* 同上 */ }
      tok = tj && tj.token;
      tokenScore = tj && tj.score;
    }
    checks.push({
      name: '正常浏览器可换到令牌',
      ok: !!tok,
      detail: tok ? '服务端复核分 ' + tokenScore : '失败（看服务端日志 / onEvent）'
    });

    /* 4. 带令牌取正文 → 200 且含正文 */
    const got = tok ? await request(fragPath, { headers: { 'x-guard-token': tok } }) : { status: 0, body: '' };
    checks.push({
      name: '带令牌可拿到正文',
      ok: got.status === 200 && got.body.indexOf(needle) !== -1,
      detail: 'HTTP ' + got.status + (body0(got) ? ' · ' + body0(got) : '')
    });

    /* 5. 伪造 XFF 应被拒 */
    let spoof = { status: 0 };
    if (chJson || true) {
      const ch2 = await request('/__g/challenge', { method: 'POST', body: { p } });
      let c2 = null;
      try { c2 = JSON.parse(ch2.body); } catch (e) { /* ignore */ }
      if (c2 && c2.nonce) {
        const zeros = '0'.repeat(c2.diff);
        let counter = 0;
        while (!sha256(c2.nonce + ':' + counter).startsWith(zeros)) counter++;
        spoof = await request('/__g/token', {
          method: 'POST',
          headers: { 'x-forwarded-for': '203.0.113.9' },
          body: {
            nonce: c2.nonce, ts: c2.ts, sig: c2.sig, counter,
            score: 100, verdict: 'human', sigs: 'SELF-TEST',
            ua: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 ' +
              '(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36'
          }
        });
      }
    }
    /* score 模式下服务端只记录不拦截，这一项本来就该是放行。
     * 不区分模式的话，照"先 score 观察一天"上线的人会看到一条红，
     * 然后去改自己没问题的代码。 */
    /* 以调用方显式传的 mode 为准：命令行 --verify 探测的服务端可能配的是 score，
     * 用探测器自己的 mode 猜，会把"服务端在观察期"误判成"接错了"。 */
    const scoreMode = (extra.mode || o.mode) !== 'enforce';
    checks.push({
      name: scoreMode ? '伪造 XFF 被记录未拦截（score 模式的预期行为）' : '伪造 XFF 被拒签',
      ok: scoreMode ? spoof.status === 200 : spoof.status === 403,
      detail: 'HTTP ' + spoof.status + (scoreMode ? ' · 当前 mode=score' : '')
    });

    const pass = checks.every((c) => c.ok);
    return { pass, checks };
  }

  function body0(got) {
    try {
      const j = JSON.parse(got.body);
      return j && j.error ? 'error=' + j.error : '';
    } catch (e) { return ''; }
  }

  return {
    sdk: SDK,
    options: o,
    intercept,
    token,
    verify: selfTest,
    score,
    fragment,
    protect,
    scriptTag,
    styleTag,
    fragDiv,
    issue,
    /* 测试用：直接构造一个合法令牌 */
    _issueFor: (ip, sc) => issue(ip || '127.0.0.1', sc === undefined ? 100 : sc)
  };
}

/* ==========================================================================
 * §4 自测：node ai-guard-kit.js --demo
 *
 * 起一个 3 条内容的样例站，跑完整验收，把结果打印出来。
 * 用来确认这个文件在你的 Node 版本上真的能工作，再往自己的站上搬。
 * ========================================================================== */

const DEMO_DOCS = [
  { id: 'd1', title: '示例文档一', hint: '这是一段可见摘要，不含正文。', body: 'G-FRAG-MARKER 正文一：这一行只应该出现在带令牌的响应里。' },
  { id: 'd2', title: '示例文档二', hint: '摘要二。', body: 'G-FRAG-MARKER 正文二：爬虫拿到的 HTML 里不会有这句。' },
  { id: 'd3', title: '示例文档三', hint: '摘要三。', body: 'G-FRAG-MARKER 正文三：它的存在用于验收。' }
];

async function demo() {
  const BASE_URL = 'http://127.0.0.1:' + Number(process.env.PORT || 8899);
  const g = create({ secret: process.env.GUARD_SECRET || crypto.randomBytes(32).toString('hex'), mode: 'enforce' });
  const port = Number(process.env.PORT || 8899);

  const server = http.createServer(async (req, res) => {
    try {
      if (await g.intercept(req, res)) return;
      const url = String(req.url || '/').split('?')[0];

      const m = /^\/doc\/([\w-]+)(\.frag)?$/.exec(url);
      if (m) {
        const doc = DEMO_DOCS.find((x) => x.id === m[1]);
        if (!doc) { res.writeHead(404); return res.end('Not Found'); }
        if (m[2]) return g.fragment(req, res, '<article><p>' + esc(doc.body) + '</p></article>');
        return res.end(g.protect({
          title: doc.title,
          html: '<h1>' + esc(doc.title) + '</h1><p>' + esc(doc.hint) + '</p><h3>正文</h3>',
          fragUrl: '/doc/' + doc.id + '.frag'
        }));
      }

      if (url === '/') {
        res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
        return res.end(g.protect({
          title: '样例站',
          html: '<h1>样例站</h1><p>点进去看看：' +
            DEMO_DOCS.map((d) => '<a href="/doc/' + d.id + '">' + esc(d.title) + '</a>').join(' · ') +
            '</p><p style="color:#888;font-size:13px">打开 DevTools Console 执行 <code>__GUARD_LAST</code> 看评分明细。</p>',
          fragUrl: ''
        }));
      }

      res.writeHead(404, { 'Content-Type': 'text/plain; charset=utf-8' });
      res.end('Not Found');
    } catch (e) {
      console.error('[500]', req.method, req.url, e.message);
      if (!res.headersSent) res.writeHead(500, { 'Content-Type': 'text/plain; charset=utf-8' });
      res.end('Internal Error');
    }
  });

  server.listen(port, '127.0.0.1', async () => {
    console.log('样例站 → http://127.0.0.1:' + port + '/doc/d1');
    if (process.argv.indexOf('--serve') !== -1) {
      console.log('只服务模式（Ctrl+C 退出）。另开终端跑：');
      console.log('  curl -s -o /dev/null -w "%{http_code}\\n" ' + BASE_URL + '/doc/d1.frag   # 403');
      return;
    }
    console.log('正在自检…\n');
    const r = await g.verify('http://127.0.0.1:' + port, '/doc/d1', 'G-FRAG-MARKER');
    for (const c of r.checks) console.log((c.ok ? '  PASS  ' : '  FAIL  ') + c.name + '  —  ' + c.detail);
    console.log('\n' + (r.pass ? '全部通过。防护已生效。' : '有项目未通过，先修再上线。'));
    console.log('\n手工对照（应返回 403）：');
    console.log('  curl -s -o /dev/null -w "%{http_code}\\n" http://127.0.0.1:' + port + '/doc/d1.frag');
    console.log('  curl -s http://127.0.0.1:' + port + '/doc/d1 | grep -c G-FRAG-MARKER   # 应为 0');
    server.close(() => process.exit(r.pass ? 0 : 1));
  });
}

/* ==========================================================================
 * §其他框架
 *
 * 不是 Node？照下面的协议规格复刻服务端即可，SDK 一行都不用改。
 *
 * ── 协议规格（4 个端点，任何语言都能实现）────────────────────────────────
 *
 *  ① GET /ai-guard.js
 *     返回本文件里的 SDK 字符串。Content-Type: application/javascript
 *     缓存 public, max-age=300（不要 immutable）
 *
 *  ② POST /__g/challenge      ← {"p":"/article/123"}
 *     → 200 {"nonce":"<32hex>","ts":<ms>,"diff":4,"sig":"<hmac>"}
 *       sig = HMAC_SHA256_HEX(secret, nonce + "|" + ts)
 *       nonce 有效期 3 分钟
 *
 *  ③ POST /__g/token
 *     ← {"nonce","ts","sig","counter","score","verdict","sigs",
 *        "ua","lg","tz","scr","out","pl","rip"}
 *     校验顺序（任一步失败即 403 {"ok":false,"error":"<原因>"}）：
 *       a. sig == HMAC(secret, nonce+"|"+ts)          否则 bad-challenge-signature
 *       b. nonce 未用过且未过期（用完立即删）          否则 nonce-used-or-unknown
 *       c. SHA256_HEX(nonce + ":" + counter) 以 diff 个 "0" 开头  否则 bad-pow
 *       d. 服务端复核分 >= threshold                  否则 score
 *     通过 → 200 {"ok":true,"token":"<body>.<sig>","exp":<ms>,"score":n}
 *
 *     服务端复核分（起点 = 客户端报的 score，逐项扣）：
 *       X-Forwarded-For 与真实来源不一致        -35
 *       缺 Sec-Fetch-Mode / Sec-Fetch-Dest      -25
 *       Accept 不含 text/html                   -15
 *       缺 Accept-Language                      -10
 *       UA 与 body.ua 不一致                    -20
 *       UA 命中 curl/python/undici/scrapy…      -40
 *       Chrome UA 但缺 Sec-CH-UA                -10
 *       WebRTC 出口 IP 与连接 IP 不一致          -10
 *
 *  ④ GET /article/123.frag    ← 请求头 X-Guard-Token: <token>
 *     token = base64url(JSON{ip,score,exp,n}) + "." + HMAC_SHA256_HEX(secret, body)
 *     验签 → 验 exp → 验 ip → 200 正文（Cache-Control: no-store, Vary: X-Guard-Token）
 *     任一失败 → 403 {"ok":false,"error":"<原因>","body":null}
 *
 * ── 各栈要点 ────────────────────────────────────────────────────────────
 *
 *  Express / Koa / Fastify / 原生 http
 *    直接用本文件。Fastify 里 res 换成 reply，注意 intercept 要 await。
 *
 *  Next.js（App Router）
 *    SDK 放 public/ai-guard.js；三个端点写成 route handler：
 *      app/__g/challenge/route.ts
 *      app/__g/token/route.ts
 *      app/article/[id]/frag/route.ts
 *    必须 export const runtime = 'nodejs'（Edge runtime 没有 Node crypto）。
 *    nonce 池在 serverless 多实例下不共享 → 改用无状态 nonce：
 *      nonce = ts + "." + rand + "." + HMAC(secret, ts+"."+rand)
 *      校验时只验签 + ts 在 3 分钟内，不查表。代价是重放窗口 = 3 分钟，可接受。
 *
 *  PHP / WordPress
 *    PHP 对应：hash_hmac('sha256', $s, $secret) / hash('sha256', $s) / json_encode。
 *    nonce 用 APCu 或 wp_cache 或文件，别用 session（会引入 cookie）。
 *    正文从 the_content 挪到一个自定义路由，别用 cookie 判定。
 *
 *  Cloudflare Worker / 边缘函数
 *    crypto.randomBytes → crypto.getRandomValues；createHmac → crypto.subtle.importKey
 *    + sign（是 Promise，要 await）。同样用无状态 nonce，不依赖 KV。
 *    响应正文放在 Worker 里，用 env.SECRET 存密钥（wrangler secret put）。
 *
 *  纯静态站（GitHub Pages / OSS / 纯 CDN）
 *    没有服务端 = 没有可拦的位置。只能挡 UA 和 Referer，改一行就破。
 *    唯一出路：把正文移到 Workers / 云函数 / 任意有服务端的地方。
 *
 * ── 调参 ────────────────────────────────────────────────────────────────
 *  threshold 70 是实测值：裸 headless=new 得分 50，改 UA + 窗口后 100。
 *  调到 45 会放行默认 headless；调到 85 会误伤装了隐私插件的真人。
 *  difficulty 4 = 平均 6.5 万次哈希 ≈ 0.3~1 秒。写 14 是 56 bit，别试。
 * ========================================================================== */

module.exports = { create, SDK, version: '1.0.0' };

if (require.main === module) {
  const argv = process.argv.slice(2);
  if (argv[0] === '--verify') {
    const positional = [];
    const flags = {};
    for (const a of argv.slice(1)) {
      const m = /^--(mode|frag)=(.+)$/.exec(a);
      if (m) flags[m[1]] = m[2];
      else if (a.indexOf('--') !== 0) positional.push(a);
    }
    const [base, protPath, marker] = positional;
    if (!base || !protPath || !marker) {
      console.error('用法: node ai-guard-kit.js --verify <站点根> <受保护路径> <正文里的一小段原文> [--mode=score] [--frag=<正文端点>]');
      console.error('例如: node ai-guard-kit.js --verify http://127.0.0.1:3000 /article/123 "多孔碳骨架"');
      console.error('');
      console.error('  第三个参数不能省——它是判断"正文有没有泄露"的唯一依据。');
      console.error('  --mode=score  服务端跑在观察期时加上，第 5 项会按"放行"判定而不是报错');
      console.error('  --frag=...    正文端点不叫"受保护路径+.frag"时用它指定');
      console.error('  Windows Git Bash 要在命令前加 MSYS_NO_PATHCONV=1，否则路径会被改写成磁盘路径。');
      process.exit(2);
    }
    const g = create({ secret: 'cli-verify' });
    g.verify(base, protPath, marker, { mode: flags.mode, fragPath: flags.frag }).then((r) => {
      for (const c of r.checks) console.log((c.ok ? 'PASS' : 'FAIL') + '  ' + c.name + '  —  ' + c.detail);
      process.exit(r.pass ? 0 : 1);
    });
  } else {
    demo();
  }
}
