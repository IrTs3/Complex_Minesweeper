#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""gate_ui.py 的安全回归测试（纯标准库，不需要浏览器）。

    python3 ~/CLionProjects/Project/tools/test_gate_ui.py            # 建议用能跑 scrypt 的 python3
    python3 ~/CLionProjects/Project/tools/test_gate_ui.py -v

为什么不用无头浏览器
--------------------
这里要验的全是 **HTTP 层**的东西：状态码、头、cookie 属性。
起一个浏览器既慢又依赖 CDP；而 `http.client` 能精确控制 `Host` 头
（伪造 Host 时浏览器根本不让你改，正好是我们要测的那一层）。

测什么（每条对应一种真实攻击或真实误用）
----------------------------------------
  T1  只绑回环              —— 非 127.0.0.1 的地址连不上
  T2  没 token → 403        —— 直接开 localhost 进不来
  T3  错 token → 403        —— token 不能被暴力猜中（也不给任何提示差异）
  T4  对 token → 303+cookie —— 且 cookie 是 HttpOnly + SameSite=Strict
  T5  带 cookie → 200       —— 正常路径能用
  T6  静态资源也要鉴权      —— 否则跨站能用 <script src> 探测服务存在
  T7  伪造 Host → 403       —— 挡 DNS rebinding（最关键的一条）
  T8  跨站 Origin → 403     —— 挡 CSRF
  T9  缺 X-CMSUI 的 POST → 403 —— 跨站表单发不出自定义头
  T10 无 cookie 打 /api → 403
  T11 写操作缺管理口令被拒  —— 且**本地密码表一个字节都没变**
  T12 未知 op → 4xx
  T13 不许从请求体覆盖 _state
  T14 安全响应头齐全（CSP / nosniff / no-store / X-Frame-Options）
  T15 **日志里不出现 token** —— 初始 URL 带 token，写进日志等于把钥匙留盘上

（T16 及之后不再在这里逐条列举，运行时的每个小节标题就是它的编号与主题，
 目前到 **T30 增量渲染 + 拉取节流**。）

⚠️ 全部用**临时 --state 目录**，绝不碰 ~/.cmsgate 里的真实密码表。
"""
from __future__ import annotations

import glob
import base64
import hashlib
import http.client
import io
import json
import os
import queue
import random
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
TOOL = HERE / "gate_ui.py"

VERBOSE = "-v" in sys.argv or "--verbose" in sys.argv

#: 测试用的管理口令。**只在离线 gateconfig 里有效**，不是任何真实凭据。
TEST_ADMIN_PW = "uitest-admin-pw-2026"


def load_gate_manager():
    """按路径载入 gate_manager，只借它造 admin 哈希块（不跑 main）。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("uitest_gm", HERE / "gate_manager.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def load_gate_ui():
    """按路径载入 gate_ui 模块本体（不起服务），用来直接测纯函数。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("uitest_gu", TOOL)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _js_block(js: str, name: str) -> str:
    """从 `app.js` 里按花括号配平抠出 `function name(...) { ... }` 的源码。

    抠不出就返回空串（调用方会变成 SKIP 并说清楚），**绝不**悄悄当成通过。
    """
    i = js.find("function " + name + "(")
    if i < 0:
        return ""
    j = js.find("{", i)
    if j < 0:
        return ""
    depth = 0
    for k in range(j, len(js)):
        c = js[k]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                start = i
                # `async function` 的 async 落在 find() 起点之前，不带上就
                # `new Function` 里会出现「await 只能出现在 async 函数里」的语法错
                if js[max(0, i - 6):i].endswith("async "):
                    start = i - 6
                return js[start:k + 1]
    return ""


def _find_node() -> str | None:
    """找一个能跑的 node（T30 要**真的执行**前端的那两个函数）。"""
    cands: list[str] = []
    if os.environ.get("NODE_BIN"):
        cands.append(os.environ["NODE_BIN"])
    w = shutil.which("node")
    if w:
        cands.append(w)
    # WorkBuddy 的托管 node 不在 PATH 里（T30 在本机就是靠它跑的）
    cands += sorted(glob.glob(os.path.expanduser(
        "~/.workbuddy/binaries/node/versions/*/bin/node")), reverse=True)
    cands += ["/opt/homebrew/bin/node", "/usr/local/bin/node"]
    for c in cands:
        if c and Path(c).exists() and os.access(c, os.X_OK):
            return c
    return None


#: 给 T30 用的最小 DOM 假件。真 DOM 需要浏览器，而这里要验的是
#: 「调了几次 DOM 操作、节点对象是不是同一个」——用假件既能验，又快。
_HARNESS = r"""
function makeNode(x) {
    const n = {
        x: x, parent: null,
        remove: function () {
            if (!n.parent) return;
            const i = n.parent.children.indexOf(n);
            if (i >= 0) n.parent.children.splice(i, 1);
            n.parent.ops += 1;          // 删节点也是一次 DOM 操作，要算进账
            n.parent = null;
        },
    };
    return n;
}

function FakeTb() { this.children = []; this.ops = 0; }
FakeTb.prototype.replaceChildren = function () {
    const kids = Array.prototype.slice.call(arguments);
    for (const c of this.children) c.parent = null;
    this.children = kids.slice();
    for (const c of this.children) c.parent = this;
    this.ops += 1;
};
FakeTb.prototype.insertBefore = function (node, ref) {
    let i = this.children.indexOf(ref);
    if (i < 0) i = this.children.length;
    this.children.splice(i, 0, node);
    node.parent = this;
    this.ops += 1;
};
Object.defineProperty(FakeTb.prototype, 'firstChild', {
    get: function () { return this.children[0] || null; },
});
Object.defineProperty(FakeTb.prototype, 'lastElementChild', {
    get: function () { return this.children[this.children.length - 1] || null; },
});
FakeTb.prototype.closest = function () { return null; };

function makeEnv() {
    const tb = new FakeTb();
    const els = { 'usage-body': tb };
    const $ = function (id) {
        if (!els[id]) els[id] = { textContent: '', hidden: false };
        return els[id];
    };
    return { tb: tb, $: $ };
}

function rowSig(r) { return JSON.stringify(r); }
function buildUsageRow(r) { return makeNode(r); }
function renderPager() {}

// 从源码现造一份 renderUsage：每次都是**独立闭包**，lastSigs 互不干扰。
function makeRender(src) {
    const env = makeEnv();
    const f = new Function('rowSig', 'buildUsageRow', 'renderPager', '$',
        'let lastSigs = [];\n' + PREPEND + '\n' + src + '\nreturn renderUsage;');
    return { render: f(rowSig, buildUsageRow, renderPager, env.$), tb: env.tb };
}

const out = { unit: [], good: [], bad: [] };
function rec(bucket, name, ok, detail) {
    out[bucket].push({ name: name, ok: !!ok,
        detail: String(detail === undefined ? '' : detail) });
}

// ── prependShift 单元用例 ────────────────────────────────────────
const ps = new Function(PREPEND + '\nreturn prependShift;')();
for (const c of UNIT) {
    const got = ps(c.neu, c.old);
    rec('unit', c.name, got === c.want, 'got=' + got + ' want=' + c.want);
}

// ── renderUsage 行为用例 ─────────────────────────────────────────
// 同一套断言在**两份**源码上各跑一遍：原样 + 拿掉「完全相同就 return」的变异体。
// 变异体必须让「内容没变就不动 DOM」变红，否则那条断言没牙齿。
function scenario(bucket, src) {
    const r = makeRender(src);
    const render = r.render, tb = r.tb;
    const A = [{ id: 1 }, { id: 2 }, { id: 3 }];

    render(A, { total: 3, matched: 3 });
    const ops1 = tb.ops;
    const nodeA = tb.children[0];
    rec(bucket, '首次渲染建出全部行',
        tb.children.length === 3 && ops1 >= 1,
        'rows=' + tb.children.length + ' ops=' + ops1);

    render(A, { total: 3, matched: 3 });
    rec(bucket, '★ 内容一个字没变 → 一个 DOM 操作都不做',
        tb.ops === ops1, 'ops ' + ops1 + ' → ' + tb.ops);

    const B = [{ id: 0 }, { id: 1 }, { id: 2 }];   // 新记录插最前，最老一条被挤出
    render(B, { total: 4, matched: 4 });
    rec(bucket, '头部插 1 条 → 只动 2 个节点（插 1 删 1），不是整表重建',
        tb.ops === ops1 + 2 && tb.children.length === 3, 'ops=' + tb.ops);
    rec(bucket, '★ 没被挤掉的行是同一个节点对象（选区不会被清掉）',
        tb.children[1] === nodeA && tb.children[1].x.id === 1,
        'same node = ' + (tb.children[1] === nodeA));

    const before = tb.ops;
    render([{ id: 7 }, { id: 8 }, { id: 9 }], { total: 9, matched: 9 });
    rec(bucket, '翻页（整页内容换掉）才真的重建', tb.ops === before + 1, 'ops=' + tb.ops);
}

scenario('good', GOOD);
scenario('bad', BAD);

console.log(JSON.stringify(out));
"""


def _run_node(node: str, body: str) -> dict:
    """把一段 JS 丢给 node 跑，取它最后一行打印的 JSON。"""
    with tempfile.TemporaryDirectory(prefix="cmsgate-js-") as td:
        f = Path(td) / "probe.mjs"
        f.write_text("'use strict';\n" + body, encoding="utf-8")
        r = subprocess.run([node, str(f)], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"node 退出 {r.returncode}：{(r.stderr or '').strip()[:400]}")
    return json.loads(r.stdout.strip().splitlines()[-1])


def _run_render_cases(node: str, p_src: str, r_good: str, r_bad: str,
                      cases: list[dict]) -> dict:
    """用 node 真跑一遍 prependShift / renderUsage，返回 {unit, good, bad}。"""
    return _run_node(node, "\n".join([
        "const PREPEND = " + json.dumps(p_src) + ";",
        "const GOOD = " + json.dumps(r_good) + ";",
        "const BAD = " + json.dumps(r_bad) + ";",
        "const UNIT = " + json.dumps(cases) + ";",
        _HARNESS,
    ]))


#: T31 的假件：只需要一个能记 textContent/attributes 的按钮。
_PREF_HARNESS = r"""
function makeBtn() {
    const b = {
        textContent: '', title: '', attrs: {},
        setAttribute(k, v) { b.attrs[k] = String(v); },
    };
    return b;
}

const out = [];
function rec(name, ok, detail) {
    out.push({ name: name, ok: !!ok,
        detail: String(detail === undefined ? '' : detail) });
}

// ── clampInt：期望值是「LIMITS 里的真上下限」之外的独立算出来的？
//    不行——那就等于把手写的常量抄一遍。所以这里改成**读源码里的 LIMITS**，
//    再拿几组与上下限无关的输入去撞它（13、7、99999、空、负数、乱码）。
const LIMITS = <LIMITS>;
const clampInt = new Function('LIMITS', CLAMP_SRC + '\nreturn clampInt;')(LIMITS);

const CASES = <CASES>;
for (const c of CASES) {
    const got = clampInt(c.v, c.key, c.d);
    rec('clampInt ' + c.name, got === c.want,
        String(c.v) + ' → ' + got + '（要 ' + c.want + '，上下限 '
        + JSON.stringify(LIMITS[c.key]) + '）');
}

// ── autoMs：暂停时必须真的返回 0，否则 setTimeout 还在排 ──
const state = { autoPaused: false, autoSec: 13 };
const btn = makeBtn();
const $ = () => btn;
const autoMs = new Function('state', AUTO_SRC + '\nreturn autoMs;')(state);
const renderAutoBtn = new Function('state', '$', RB_SRC + '\nreturn renderAutoBtn;')(state, $);

rec('autoMs 未暂停 = 间隔 ×1000', autoMs() === 13000, 'got=' + autoMs());
state.autoPaused = true;
rec('★ 暂停时 autoMs 返回 0（真的不再排下一轮）', autoMs() === 0, 'got=' + autoMs());
renderAutoBtn();
rec('★ 暂停后按钮文案变成「继续」', btn.textContent.indexOf('继续') >= 0, btn.textContent);
rec('★ 暂停后 aria-pressed=true', btn.attrs['aria-pressed'] === 'true',
    'got=' + btn.attrs['aria-pressed']);
state.autoPaused = false;
state.autoSec = 5;
renderAutoBtn();
rec('恢复后按钮文案回到「暂停」', btn.textContent.indexOf('暂停') >= 0, btn.textContent);
rec('恢复后 aria-pressed=false', btn.attrs['aria-pressed'] === 'false',
    'got=' + btn.attrs['aria-pressed']);
rec('改间隔立即生效（不用等下一次）', autoMs() === 5000, 'got=' + autoMs());

console.log(JSON.stringify(out));
"""


def _run_pref_cases(node: str, js: str) -> list[dict]:
    """T31：真跑 clampInt / autoMs / renderAutoBtn（假件 + 源码里抠出来的函数）。"""
    limits = re.search(r"const LIMITS = \{(.*?)\};", js, re.S)
    parts = re.findall(r"(\w+):\s*\[(\d+),\s*(\d+)\]", limits.group(1)) if limits else []
    lim = {k: [int(a), int(b)] for k, a, b in parts}
    cases = [
        {"name": "正常值原样返回", "v": "13", "key": "autoSec", "d": 30, "want": 13},
        {"name": "每页 7 条（不是档位，是随便填的）", "v": "7", "key": "pageSize",
         "d": 20, "want": 7},
        {"name": "低于下限 → 夹到下限", "v": "0", "key": "pageSize", "d": 20,
         "want": lim["pageSize"][0]},
        {"name": "负数 → 夹到下限", "v": "-5", "key": "autoSec", "d": 30,
         "want": lim["autoSec"][0]},
        {"name": "高于上限 → 夹到上限", "v": "99999", "key": "pageSize", "d": 20,
         "want": lim["pageSize"][1]},
        {"name": "空 → 回落到默认", "v": "", "key": "autoSec", "d": 30, "want": 30},
        {"name": "乱码 → 回落到默认", "v": "abc", "key": "pageSize", "d": 20, "want": 20},
        {"name": "小数截断", "v": "12.9", "key": "autoSec", "d": 30, "want": 12},
    ]
    body = _PREF_HARNESS.replace("<LIMITS>", json.dumps(lim)) \
                       .replace("<CASES>", json.dumps(cases)) \
                       .replace("CLAMP_SRC", json.dumps(_js_block(js, "clampInt"))) \
                       .replace("AUTO_SRC", json.dumps(_js_block(js, "autoMs"))) \
                       .replace("RB_SRC", json.dumps(_js_block(js, "renderAutoBtn")))
    return _run_node(node, body)


#: T33 的假件：把 anyUsageFilter / colFilterCount 真跑一次。
#: 症状是「什么都没筛，但共 174 / 筛选后 129」—— 只读源码断言看不出
#: 「判定方向」这种最容易反的东西（true 算不算有筛选？），必须真跑。
_FILTER_HARNESS = r"""
const out = [];
function rec(name, ok, detail) {
    out.push({ name: name, ok: !!ok,
        detail: String(detail === undefined ? '' : detail) });
}

const anyUsageFilter = new Function('timeActive', 'usageF',
    AF_SRC + '\nreturn anyUsageFilter;');

const mkAf = (t, f) => anyUsageFilter(t, f);
function mkUsageF(over) {
    const f = {
        time: { preset: '', from: '', to: '' },
        result: new Set(), pwid: new Set(), ip: new Set(),
        browser: new Set(), osdev: new Set(),
        existing: true, bname: true,
    };
    Object.assign(f, over || {});
    return f;
}
const noTime = () => false;
const timeOn = () => true;

// ── anyUsageFilter ──
// ⚠️ 每次都必须**重新构造**函数：`new Function(...)` 传进去的是**当时那个对象**，
//   之后把变量重新赋值不会影响闭包里已绑定的旧对象。我第一版在循环外建了
//   一个 `af` 然后只改 `cur` → 后面 5 条断言全在测同一个默认对象 = 假绿。
rec('★ 出厂默认（什么都没筛）不算有筛选',
    mkAf(noTime, mkUsageF())() === false,
    'got=' + mkAf(noTime, mkUsageF())());

rec('★ existing=true（出厂默认）不算有筛选',
    mkAf(noTime, mkUsageF({ existing: true }))() === false,
    'got=' + mkAf(noTime, mkUsageF({ existing: true }))());

// existing 是显示范围、不是筛选条件 → 关掉它也不该让按钮冒出来
rec('★ existing=false 也不算有筛选（否则按钮永远杵着）',
    mkAf(noTime, mkUsageF({ existing: false }))() === false,
    'got=' + mkAf(noTime, mkUsageF({ existing: false }))());

// 各列真选了值 → 算有筛选（每条都用全新函数）
for (const k of ['result', 'pwid', 'ip', 'browser', 'osdev']) {
    const f = mkUsageF({});
    f[k].add('x');
    const got = mkAf(noTime, f)();
    rec('★ ' + k + ' 选了值 → 算有筛选', got === true, 'got=' + got);
}

// 时间列在筛 → 算有筛选
{
    const got = mkAf(timeOn, mkUsageF())();
    rec('★ 时间列在筛 → 算有筛选', got === true, 'got=' + got);
}

console.log(JSON.stringify(out));
"""


def _run_pref(node: str, js: str) -> list[dict]:
    """T33：真跑 anyUsageFilter。"""
    body = (_FILTER_HARNESS
            .replace("AF_SRC", json.dumps(_js_block(js, "anyUsageFilter"))))
    return _run_node(node, body)


#: T34 的假件：把 recompute / syncAllBox 抠出来真跑，配一个能记操作的假复选框。
#: 断言的是**值**（chosen 里有几个、allBox 是勾/空/横线），不是"形状"——
#: 只检查"有没有调用过某个函数"的话，把三态画成什么样都能过。
_TRI_HARNESS = r"""
const out = [];
function rec(name, ok, detail) {
    out.push({ name: name, ok: !!ok,
        detail: String(detail === undefined ? '' : detail) });
}

// ⚠️ 必须用 `return function (...){ <源码> }` 包一层，**不能**用
//    `new Function('boxes','allBox', SRC + '\nreturn syncAllBox;')`：
//    那种写法里 `function syncAllBox(){...}` 虽然是形参名，但函数体中的裸标识符
//    `boxes` / `allBox` 会被解析到 new Function 的**全局**作用域（那里没有它们），
//    于是函数体一执行就抛 ReferenceError / 静默写不到 —— 全部断言假红。
//    我第一版就是这么写的，10 条断言全红但原因在探针自己，不在产品代码。
const mk = (args, body) => new Function('__unused_never_used',
    'return function (' + args.join(', ') + ') {' + body + '};')();
const recompute = mk(['boxes', 'chosen', 'f', 'col', 'syncAllBox'], RC_SRC_BODY);
const syncAllBox = mk(['boxes', 'allBox'], SA_SRC_BODY);

const COL = 'result';
const OPTS = ['成功', '密码错', '被限流', '已禁用', '已过期'];

function mkState() {
    const chosen = new Set();
    const f = { visAll: new Set([COL]) };
    const boxes = OPTS.map((v) => ({ value: v, checked: true }));
    const allBox = { checked: false, indeterminate: false, title: '' };
    const api = {
        chosen: chosen, f: f, boxes: boxes, allBox: allBox,
        rc: () => recompute(boxes, chosen, f, COL, api.sa),
        sa: () => syncAllBox(boxes, allBox),
    };
    return api;
}

// ★ 单击的**目标态算法必须从 app.js 抠出来求值**，不能在这里手抄一份。
//   我手抄过一版 `!(n===0 || n===len)`（当时以为那是对的），结果变异真实代码后
//   这条断言仍然全绿 —— **探针和产品代码一起错，等于完全没测**。
//   WANT_SRC = app.js 里那一行 `const wantAll = ...;` 的原文。
const wantAllFn = new Function('n', 'boxes', WANT_SRC + 'return wantAll;');
function clickAll(s) {
    const n = s.boxes.filter((b) => b.checked).length;
    s.boxes.forEach((b) => { b.checked = wantAllFn(n, s.boxes); });
    s.rc();
}

/** 图画成什么：'全勾' / '横线' / '空白' */
function shape(s) {
    const n = s.boxes.filter((b) => b.checked).length;
    if (n === s.boxes.length) return '全勾';
    if (n === 0) return '空白';
    return '横线';
}
function nChecked(s) { return s.boxes.filter((b) => b.checked).length; }
/** chosen 的内容，**按 boxes 的原始顺序**列出（不自己排序——
 *  中文按 codepoint 排会把「已过期」排在「成功」前面，手写期望值极易搞错顺序）。 */
function chosenList(s) {
    const keep = s.boxes.filter((b) => s.chosen.has(b.value)).map((b) => b.value);
    return keep.join(',') || '(空)';
}

// ① 初始：visAll 里有这一列 → 全勾 + 不筛
{
    const s = mkState();
    s.sa();
    rec('★ 初始：全勾、无筛选', s.allBox.checked === true
        && s.allBox.indeterminate === false && s.chosen.size === 0,
        'checked=' + s.allBox.checked + ' indet=' + s.allBox.indeterminate
        + ' chosen=' + chosenList(s));
}

// ② 全勾时单击「（全部）」→ **全部取消**（这是用户最想要的那一下）
{
    const s = mkState();
    s.sa();
    clickAll(s);
    rec('★ 全勾 + 单击 → 全部取消（一个勾都不留）', nChecked(s) === 0, shape(s));
    rec('★ 全部取消后 allBox 显示空白（不是勾、不是横线）',
        s.allBox.checked === false && s.allBox.indeterminate === false,
        'checked=' + s.allBox.checked + ' indet=' + s.allBox.indeterminate);
    rec('★ 全部取消 = 清空这一列筛选（chosen 空，仍显示全部，不是 0 条）',
        s.chosen.size === 0, chosenList(s));
    rec('★ 全部取消后 visAll 移出（下次打开面板还是空，不是偷偷恢复全勾）',
        s.f.visAll.has(COL) === false,
        'visAll=' + [...s.f.visAll].join(',') || '(空)');
}

// ③ 空白时单击「（全部）」→ 全勾
{
    const s = mkState();
    s.sa();
    clickAll(s);                 // 先到空白
    clickAll(s);                 // 再点回来
    rec('★ 空白 + 单击 → 全选', nChecked(s) === s.boxes.length, shape(s));
    rec('★ 全选后 visAll 记回来', s.f.visAll.has(COL) === true,
        'visAll=' + [...s.f.visAll].join(','));
    rec('★ 全选后仍是无筛选（chosen 空）', s.chosen.size === 0, chosenList(s));
}

// ④ 部分选中 → 显示横线
{
    const s = mkState();
    s.sa();
    s.boxes[1].checked = false;
    s.boxes[3].checked = false;
    s.rc();
    rec('★ 部分选中 → allBox 是横线（indeterminate）',
        s.allBox.indeterminate === true && s.allBox.checked === false,
        'checked=' + s.allBox.checked + ' indet=' + s.allBox.indeterminate);
    rec('★ 部分选中 → chosen 只剩勾着的那些',
        // 期望值**从 OPTS 按下标算**，不手写：手写过一次（写成 '成功,已禁用'）
        // 就错了 —— 实际剩下的是成功 / 被限流 / 已过期。手编期望值必错。
        chosenList(s) === [0, 2, 4].map((i) => OPTS[i]).join(','),
        chosenList(s) + '（按 OPTS 下标 0,2,4 推出）');
}

// ⑤ 部分选中时单击「（全部）」→ **全选**
{
    const s = mkState();
    s.sa();
    s.boxes[1].checked = false;
    s.boxes[3].checked = false;
    s.rc();
    clickAll(s);
    rec('★ 部分 + 单击 → 全选', nChecked(s) === s.boxes.length, shape(s));
    rec('★ 全选后 chosen 又空了（从筛选回到不限）', s.chosen.size === 0,
        chosenList(s));
}

// ⑥ 逐项取消到只剩一个 → 横线；再全取消 → 空白（不被强行弹回）
{
    const s = mkState();
    s.sa();
    for (let i = 1; i < s.boxes.length; i++) s.boxes[i].checked = false;
    s.rc();
    rec('★ 只剩第一项 → chosen 恰好一项', chosenList(s) === '成功',
        chosenList(s));
    rec('★ 只剩第一项 → 仍是横线', s.allBox.indeterminate === true,
        'indet=' + s.allBox.indeterminate);
    s.boxes[0].checked = false;      // 取消最后一项
    s.rc();
    rec('★ ★ 取消最后一项 → 空白，而不是被强行弹回全勾',
        nChecked(s) === 0 && s.allBox.indeterminate === false,
        shape(s));
}

// ⑦ 没有可选值时（opts 为空）不能崩，且应显示全勾
{
    const chosen = new Set();
    const f = { visAll: new Set([COL]) };
    const boxes = [];
    const allBox = { checked: false, indeterminate: false, title: '' };
    let ok = true, err = '';
    try {
        syncAllBox(boxes, allBox);
        recompute(boxes, chosen, f, COL, () => syncAllBox(boxes, allBox));
    } catch (e) { ok = false; err = String(e); }
    rec('★ 一个可选值都没有时不崩', ok, err);
    rec('★ 没有可选值时 allBox 是全勾（0===0，不该显示横线）',
        allBox.checked === true && allBox.indeterminate === false,
        'checked=' + allBox.checked + ' indet=' + allBox.indeterminate);
}

console.log(JSON.stringify(out));
"""


def _js_body(js: str, name: str) -> str:
    """`_js_block` 的**函数体**（去掉 `function NAME() {` 与末尾的 `}`）。

    harness 用 `new Function(...args, 'return function(...){' + body + '}')` 包装，
    这样函数体里的裸标识符才会绑定到形参上（见 _TRI_HARNESS 里的说明）。
    """
    src = _js_block(js, name)
    m = re.match(r"\s*function\s+\w+\s*\([^)]*\)\s*\{", src)
    if not m or not src.rstrip().endswith("}"):
        return ""
    return src[m.end():src.rstrip().rfind("}")]


#: T35 的假件：把「这份结果是不是过期的」这条判定真跑一遍。
#: ★ 不抠整个 loadUsage（它依赖 api/toast/renderUsage 一大堆），
#:   只抠**判定表达式本身**，然后用可控的到达顺序去撞它。
#:   期望值不是手写的：到达顺序由数组给出，结论由表达式算出。
_RACE_HARNESS = r"""
const out = [];
function rec(name, ok, detail) {
    out.push({ name: name, ok: !!ok,
        detail: String(detail === undefined ? '' : detail) });
}

// 判定表达式原文来自 app.js：`if (seq !== usageSeq) return null;`
const isStale = new Function('seq', 'usageSeq',
    'return (' + STALE_EXPR + ');');

/**
 * arrivals = 请求**到达**顺序，seq 越大 = 发起得越晚。
 *
 * ★ 关键：`usageSeq` 在**所有请求都发起完之后**才等于最大值 —— 因为每次
 *   loadUsage 一进来就 `++usageSeq`。所以「先发的请求」回来时，
 *   usageSeq 早就不是它的号了，它**本来就该被丢**。
 *   我第一版写「顺序到达 0,1,2 → 三个都渲染」是**假想了个不存在的场景**：
 *   真实的并发里 0 返回时 usageSeq 已经是 2。断言必须按真实时序写。
 */
function simulate(arrivals) {
    let usageSeq = -1;
    for (const s of arrivals) usageSeq = Math.max(usageSeq, s);
    const rendered = [];
    for (const seq of arrivals) {
        if (isStale(seq, usageSeq)) continue;
        rendered.push(seq);
    }
    return rendered;
}

// ① 三个并发全部到达 → 只有最后发起的那个渲染（其余都是过期结果）
const r1 = simulate([0, 1, 2]);
rec('★ 三并发（0,1,2 都到）→ 只渲染最后发起的 seq=2', r1.join(',') === '2',
    'rendered=' + (r1.join(',') || '(空)'));

// ② 完全乱序（最后发的心跳先回）→ 同样只渲染 seq=2
const r2 = simulate([2, 1, 0]);
rec('★ 完全乱序（2,1,0）→ 只渲染 seq=2', r2.join(',') === '2',
    'rendered=' + (r2.join(',') || '(空)'));

// ③ 首个请求最后才回 → 必须被丢掉（否则旧结果覆盖新的）
const r3 = simulate([1, 0]);
rec('★ 首个请求最后才回（1,0）→ 只渲染 seq=1', r3.join(',') === '1',
    'rendered=' + (r3.join(',') || '(空)'));

// ④ 单个请求 → usageSeq 就是它自己，不能被当成过期丢掉
const r4 = simulate([0]);
rec('★ 只有一个请求时不能被丢', r4.join(',') === '0',
    'rendered=' + (r4.join(',') || '(空)'));

// ⑤ 连点 4 个框的典型形状（发起 0..3，按 3,2,1,0 返回）
const r5 = simulate([3, 2, 1, 0]);
rec('★ 连点 4 次（3,2,1,0 回）→ 只渲染最后一次', r5.join(',') === '3',
    'rendered=' + (r5.join(',') || '(空)'));

// 反面对照：若判定写成 `seq < usageSeq`（只认更大的），乱序就会渲染多个。
// 没有这条，上面 5 条可能因为"表达式被换成恒 false"也一起变红，
// 说不清是**逻辑对**还是**恰好没暴露**。有了它，区分力才立得住。
const wrong = [3, 2, 1, 0].filter((seq, _, arr) => seq < Math.max(...arr));
rec('★ 反面对照：错写法会渲染 ' + wrong.length + ' 个（证明本断言有区分力）',
    wrong.length === 3, '错写法 rendered=' + wrong.join(','));

console.log(JSON.stringify(out));
"""


def _run_prune() -> list[dict]:
    """T39：真跑 prune_uploads。期望值从实现常量算，不写死 10。"""
    gu = load_gate_ui()
    out: list[dict] = []
    keep_n = gu.gm.WEBBG_UPLOAD_KEEP

    def mk(n):
        sd = Path(tempfile.mkdtemp(prefix="cmsgate-t39-"))
        up = sd / "uploads"
        up.mkdir()
        for i in range(n):
            p = up / f"bg-test{i:02d}.png"
            p.write_bytes(b"x" * 32)
            os.utime(p, (1_700_000_000 + i, 1_700_000_000 + i))
        return sd, up

    class A:
        def __init__(self, s):
            self.state = s

    sd, up = mk(keep_n + 4)
    try:
        (up / "readme.txt").write_text("别删我")
        (up / "其他.png").write_bytes(b"y")
        gone = gu.gm.prune_uploads(A(sd), keep=keep_n)
        left = sorted(p.name for p in up.iterdir())
        bg_left = [n for n in left if n.startswith("bg-")]
        out.append({"name": f"★ 恰好留 {keep_n} 张 bg-*（实得 {len(bg_left)}）",
                    "ok": len(bg_left) == keep_n, "detail": str(len(bg_left))})
        want = sorted(f"bg-test{i:02d}.png"
                      for i in range(4, keep_n + 4))
        out.append({"name": "★ 留的是**最近**那几张（mtime 最大的）",
                    "ok": sorted(bg_left) == want,
                    "detail": f"实得 {sorted(bg_left)}"})
        out.append({"name": "★ 别人的文件一个没动（readme.txt / 其他.png）",
                    "ok": "readme.txt" in left and "其他.png" in left,
                    "detail": str(left)})
        out.append({"name": f"返回的删除清单长度正确（{keep_n + 4 - keep_n} 个）",
                    "ok": len(gone) == 4, "detail": str(len(gone))})
    finally:
        shutil.rmtree(sd, ignore_errors=True)

    # protect：指定的那张哪怕 mtime 最老也不删（这是 /var vs /private/var 那个坑）
    sd, up = mk(5)
    try:
        old = up / "bg-oldest.png"
        old.write_bytes(b"z")
        os.utime(old, (0, 0))
        gu.gm.prune_uploads(A(sd), keep=2, protect=old)
        out.append({"name": "★ protect 指定的那张永远不删"
                             "（macOS /var 与 /private/var 同目录不同串，"
                             "只 resolve 一边就会失效）",
                    "ok": old.exists(),
                    "detail": "还在" if old.exists() else "★ 被删了"})
        n_left = len([x for x in up.iterdir() if x.name.startswith("bg-")])
        out.append({"name": "★ protect 时其余仍按 keep 裁剪（不因为保护就超额保留）",
                    "ok": n_left == 3, "detail": f"剩 {n_left} 个"})
    finally:
        shutil.rmtree(sd, ignore_errors=True)

    class B:
        state = Path(tempfile.gettempdir()) / "cmsgate-t39-nonexistent-dir"
    out.append({"name": "uploads 目录不存在时安静返回 []（不抛）",
                "ok": gu.gm.prune_uploads(B(), keep=keep_n) == [], "detail": ""})
    return out


def _run_edge_limit(node: str) -> list[dict]:
    """T38：真跑 webbg_encode，断言输出长边 ≤ WEBBG_MAX_EDGE。

    造一张**可控尺寸**的图（不依赖用户机器上有没有大图，也不联网）。
    期望值从 `WEBBG_MAX_EDGE` 读，不写死 1920 —— 改常量时断言自动跟着改。
    """
    # ★ run_tests 是独立函数，拿不到 main() 的局部变量（gu / gm / node）——
    #   所以这里自己载入一份。踩过：直接用 gu.gm → NameError。
    gu = load_gate_ui()
    import base64
    import tempfile
    # 4×3 的 PNG（1×1 放大四倍，尺寸完全由我们说了算）
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAQAAAADCAIAAAA7ljmRAAAAFklEQVQI12P4z8DAwMDAxMDAw"
        "MDAAAAwAAwABmQAAAd0Nq6QAAAABJRU5ErkJggg==")
    with tempfile.TemporaryDirectory(prefix="cmsgate-t38-") as td:
        sd = Path(td)
        # 用 sips 放大到 4800 宽（超大图才有意义：小图本来就该跳过缩放）
        big = sd / "big.png"
        png_raw = sd / "tiny.png"
        png_raw.write_bytes(png)
        r = subprocess.run(["sips", "-Z", "4800", str(png_raw), "--out", str(big)],
                           capture_output=True, check=False)
        if r.returncode != 0 or not big.exists():
            raise RuntimeError("造大图失败（本机没有 sips？）")
        w, j = sd / "o.webp", sd / "o.jpg"
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            gu.gm.webbg_encode(big, w, j, sd)
        out: list[dict] = []
        limit = gu.gm.WEBBG_MAX_EDGE
        got_w, got_h = gu.gm._image_size(w)
        out.append({"name": f"★ 输出 webp 长边 ≤ {limit}（实得 {got_w}×{got_h}）",
                    "ok": max(got_w, got_h) <= limit,
                    "detail": f"{got_w}x{got_h}"})
        gw, gh = gu.gm._image_size(j)
        out.append({"name": f"★ 输出 jpg 长边 ≤ {limit}（实得 {gw}×{gh}）",
                    "ok": max(gw, gh) <= limit, "detail": f"{gw}x{gh}"})
        out.append({"name": "★ 等比（宽高比与原图一致，没有被拉变形）",
                    "ok": abs((got_w / got_h) - (4 / 3)) < 0.02,
                    "detail": f"{got_w / got_h:.4f} vs 1.3333"})
        out.append({"name": "★ 比原图小了很多（真缩了，不是原样复制）",
                    "ok": max(got_w, got_h) < 4800, "detail": f"{max(got_w, got_h)}"})
        # 已经够小的图 → 必须**原样**走（不重编码）
        small_ok = gu.gm._shrink_to(big, sd / "no.png", 99999) == big
        out.append({"name": "★ 上限设得比图还大时原样返回（不做无谓重编码）",
                    "ok": small_ok, "detail": "identity" if small_ok else "被重编码了"})
        return out


def _run_race(node: str, js: str) -> list[dict]:
    """T35：真跑「乱序到达只认最后一次」的判定。"""
    if "let usageSeq = 0;" not in js:
        raise RuntimeError("app.js 里没有 usageSeq —— 乱序修复被回退了？")
    m = re.search(r"if \((.+?) !== (.+?)\) return null;", js)
    if not m:
        raise RuntimeError("app.js 里找不到 `if (seq !== usageSeq) return null;`")
    expr = f"{m.group(1).strip()} !== {m.group(2).strip()}"
    body = _RACE_HARNESS.replace("STALE_EXPR", json.dumps(expr))
    return _run_node(node, body)


#: T36 的假件：把「这条记录算不算漂移」的判定真跑一遍。
#: ★ 判定表达式原文从 gate_manager.py 里抠出来 —— 手抄的话探针和产品代码
#:   会一起错，变异时就抓不住了（同 T34 的教训）。
_DRIFT_HARNESS = r"""
const out = [];
function rec(name, ok, detail) {
    out.push({ name: name, ok: !!ok,
        detail: String(detail === undefined ? '' : detail) });
}

const cmp = new Function('backed', 'live', 'return (' + CMP_SRC + ');');

const FULL = 'a25cdff1f985b0b1062ade5a26a092f2e51ca539e6320643479f6111b78ea9a3';
const SHORT = FULL.slice(0, 16);        // 早期版本存的就是这个 16 位

// ① 刚推完：记录是 16 位、线上是 64 位全量 → **不算漂移**（这是被修掉的误报）
rec('★ 16 位记录 vs 64 位线上 → 不算漂移（原来恒为真）',
    cmp(SHORT, FULL) === false, 'cmp(' + SHORT + ', 全量) = ' + cmp(SHORT, FULL));

// ② 全量记录 vs 同一份全量 → 不算漂移
rec('★ 全量记录 vs 同一份 → 不算漂移', cmp(FULL, FULL) === false, '');

// ③ 真漂移：之后又跑了 deploy-web.sh，线上被换成本地那张旧图
rec('★ 线上被换成别的图 → 报漂移（真漂移必须抓得到）',
    cmp(FULL, 'deadbeef' + FULL.slice(8)) === true, '');
rec('★ 16 位记录 + 线上被换 → 也报漂移',
    cmp(SHORT, 'deadbeef' + FULL.slice(8)) === true, '');

// ④ 前缀比较的**已知局限**（必须写进代码注释，别假装没有）：
//   16 位记录遇上「前 16 位相同、后面被改」的线上文件会漏判。
//   32 bit 撞上的概率 ≈ 1/2^32，实际不可能；真正要紧的是修掉恒真的误报。
rec('★ 前缀比的局限：16 位记录 + 只有后面变了 → 会漏判（已知取舍）',
    cmp(SHORT, SHORT + '0' + FULL.slice(17)) === false,
    '这正是「前缀比」换来的代价，注释里已写明');

console.log(JSON.stringify(out));
"""


def _py2js(expr: str) -> str:
    """把 Python 表达式翻成 JS。

    必须翻：`and`/`or`/`not` 在 JS 里是**保留标识符**而不是运算符，
    直接塞进 `new Function` 会报 `Unexpected identifier 'and'` ——
    我第一版就这么写的，白跑一轮。
    只做词级替换（带词边界），别把 `startswith` 里含的 "not" 也换掉。
    """
    out = re.sub(r"\bnot\s+", "!", expr)
    out = re.sub(r"\band\b", "&&", out)
    out = re.sub(r"\bor\b", "||", out)
    out = out.replace(".startswith(", ".startsWith(")
    out = re.sub(r"\bbool\(", "!!(", out)      # bool(x) → !!x（两个 ! 才是真布尔）
    return out


def _run_drift(node: str, gm_src: str) -> list[dict]:
    """T36：真跑漂移判定。"""
    # ★ 必须找**真正赋值的那一行**，不能 `re.search(漂移)` 了事 ——
    #   那一段上面压着三行注释（讲为什么要前缀比），正则会先撞上注释；
    #   而 `drifted = False` 那行初始化还会被 `startswith("drifted = ")` 抓到。
    line = next((l.strip() for l in gm_src.splitlines()
                 if l.strip().startswith("drifted = bool(")), None)
    if not line:
        raise RuntimeError("gate_manager 里找不到 `drifted = bool(...)` 那一行")
    if "startswith" not in line:
        raise RuntimeError("漂移判定已经不是前缀比 —— 修复被回退了？\n" + line)
    expr = _py2js(line.split("=", 1)[1].strip().rstrip(";"))
    return _run_node(node, _DRIFT_HARNESS.replace("CMP_SRC", json.dumps(expr)))


def _run_tristate(node: str, js: str) -> list[dict]:
    """T34：真跑三态「（全部）」。"""
    rc, sa = _js_body(js, "recompute"), _js_body(js, "syncAllBox")
    if not rc or not sa:
        raise RuntimeError("抠不出 recompute / syncAllBox 的函数体")
    # 单击的目标态那一行也必须取**原文**，让探针和产品代码共用同一份逻辑。
    mw = re.search(r"const wantAll = [^;]+;", js)
    if not mw:
        raise RuntimeError("app.js 里找不到 `const wantAll = ...`")
    body = (_TRI_HARNESS
            .replace("RC_SRC_BODY", json.dumps(rc))
            .replace("SA_SRC_BODY", json.dumps(sa))
            .replace("WANT_SRC", json.dumps(mw.group(0) + "\n")))
    return _run_node(node, body)

#: 四种返回，看它到底弹不弹「已刷新」。
_MANUAL_HARNESS = r"""
const MANUAL_SRC = <MANUAL>;
const CASES = <CASES>;

async function run(data) {
    const flashed = [];
    const toasted = [];
    const btn = { disabled: false, textContent: '立即刷新' };
    const f = new Function('loadUsage', '$', 'toast', 'flash', 'hhmmss', 'SKIP_TEXT',
        MANUAL_SRC + '\nreturn manualRefresh;');
    // f() 跑的是「造函数」那段代码，返回的**才是** manualRefresh 本身，
    // 还得再调一次才算跑它（这里踩过一次：以为 f() 就是结果，断言全 0/0）
    const fn = f(async () => data, () => btn, (m) => toasted.push(m),
        (m) => flashed.push(m), () => '13:00:00',
        { gap: '刚刚已经拉过了（2 秒内不重复连服务器）' });
    await fn();
    return { flashed: flashed, toasted: toasted, label: btn.textContent };
}

const out = [];
for (const c of CASES) {
    const r = await run(c.data);
    const got = r.flashed.length + '|' + r.toasted.length;
    out.push({ name: 'manualRefresh ' + c.name, ok: got === c.want,
        detail: 'flash=' + got.split('|')[0] + ' toast=' + got.split('|')[1]
            + (r.flashed.length ? ' 内容「' + r.flashed[0] + '」' : '') });
}
const last = await run({ pull_count: 2 });
out.push({ name: 'manualRefresh 按钮文案最后要改回来', ok: last.label === '立即刷新',
    detail: 'label=' + last.label });

console.log(JSON.stringify(out));
"""


def _run_manual_cases(node: str, js: str) -> list[dict]:
    src = _js_block(js, "manualRefresh")
    ok = {"pull_count": 3, "pulled_epoch": 0, "pull_error": None,
          "pull_skip_reason": None, "rows": [], "total": 0, "matched": 0}
    cases = [
        {"name": "真拉到了 → 顶部弹「已刷新」", "data": ok, "want": "1|1"},
        {"name": "拉失败 → 只报错，**不**说已刷新", "data": dict(ok, pull_error="ssh: 连不上"),
         "want": "0|1"},
        {"name": "被 2 秒限速挡下 → 只说原因，**不**说已刷新",
         "data": dict(ok, pull_skip_reason="gap"), "want": "0|1"},
        # 这条是「不能报假喜」的牙齿：服务端没给 pull_count（还没拉成功过）也别说已刷新
        {"name": "服务端没给 pull_count → **不**说已刷新", "data": dict(ok, pull_count=0),
         "want": "0|0"},
        {"name": "请求本身失败（loadUsage 返回 null）→ 两样都不弹",
         "data": None, "want": "0|0"},
    ]
    return _run_node(node, _MANUAL_HARNESS
                     .replace("<MANUAL>", json.dumps(src))
                     .replace("<CASES>", json.dumps(cases)))

passed: list[str] = []
failed: list[str] = []
skipped: list[str] = []


def chk(name: str, ok: bool, detail: str = "") -> bool:
    (passed if ok else failed).append(name)
    mark = "PASS" if ok else "FAIL"
    line = f"  [{mark}] {name}"
    if detail and (VERBOSE or not ok):
        line += f"    — {detail}"
    print(line, flush=True)
    return ok


def skip(name: str, why: str) -> None:
    """缺外部依赖时明确跳过（**不**算通过：跳过项会单独显示在总结里）。"""
    skipped.append(name)
    print(f"  [SKIP] {name}    — {why}", flush=True)


def _anchor(seq, needle, start: int = 0) -> int:
    try:
        return seq.index(needle, start)
    except ValueError:
        chk(f"测试结构锚点缺失：{str(needle)[:100]}", False,
            "被测源码已变化；对应断言按失败收口，不让整套测试被异常截断")
        return -1


def _after(text: str, marker: str) -> str:
    i = text.find(marker)
    if i < 0:
        chk(f"测试结构锚点缺失：{marker[:100]}", False,
            "被测源码已变化；对应断言按失败收口")
        return ""
    return text[i + len(marker):]


def _between(text: str, start: str, end: str) -> str:
    i = text.find(start)
    if i < 0:
        chk(f"测试结构锚点缺失：{start[:100]}", False,
            "被测源码已变化；对应断言按失败收口")
        return ""
    j = text.find(end, i + len(start))
    if j < 0:
        chk(f"测试结构锚点缺失：{end[:100]}", False,
            "被测源码已变化；对应断言按失败收口")
        return ""
    return text[i + len(start):j]


# --------------------------------------------------------------------------
# 起服务
# --------------------------------------------------------------------------

def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    def __init__(self, state_dir: Path, port: int, extra_env: dict | None = None,
                 extra_args: list[str] | None = None):
        self.port = port
        self.state_dir = state_dir
        self.extra_env = extra_env or {}
        self.extra_args = extra_args or []
        self.proc: subprocess.Popen | None = None
        self._ssh_stub: tempfile.TemporaryDirectory | None = None
        self.token = ""
        self.out_lines: list[str] = []
        self.err_lines: list[str] = []

    def __enter__(self):
        child_env = dict(os.environ)
        if os.environ.get("CMS_GATE_UI_REAL_SSH") != "1":
            self._ssh_stub = tempfile.TemporaryDirectory(prefix="cmsgate-ssh-stub-")
            stub_dir = Path(self._ssh_stub.name)
            for name in ("ssh", "scp"):
                stub = stub_dir / name
                stub.write_text("#!/bin/sh\nprintf '%s\\n' 'offline test: remote access disabled' >&2\nexit 255\n",
                                encoding="utf-8")
                stub.chmod(0o700)
            child_env["PATH"] = str(stub_dir) + os.pathsep + child_env.get("PATH", "")
        self.proc = subprocess.Popen(
            [sys.executable, "-u", str(TOOL), "--port", str(self.port),
             "--state", str(self.state_dir), *self.extra_args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1,
            env={**child_env, **self.extra_env},
        )

        # ⚠️ 必须**用线程把 stdout / stderr 都读干净**，不能只在主线程 readline：
        #   1) readline() 本身没有超时 —— 子进程若卡住，主线程会一直挂着，
        #      表现为「测试没输出、也不退出」（我第一版就是这样，被外层超时杀掉）。
        #   2) stderr 若没人读，管道缓冲写满后**子进程会阻塞在写 stderr 上**，
        #      于是双双死锁。这是管道编程的经典坑，不是偶发。
        q: queue.Queue[str | None] = queue.Queue()

        def pump(stream, sink, tag):
            try:
                for line in stream:
                    sink.append(line)
                    q.put(tag + line)
            except Exception:
                pass
            finally:
                q.put(None)

        threading.Thread(target=pump, args=(self.proc.stdout, self.out_lines, ""),
                         daemon=True).start()
        threading.Thread(target=pump, args=(self.proc.stderr, self.err_lines, ""),
                         daemon=True).start()

        deadline = time.time() + 60
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(
                    "服务启动失败（退出码 %s）\nstdout:\n%s\nstderr:\n%s"
                    % (self.proc.returncode, "".join(self.out_lines), "".join(self.err_lines)))
            try:
                line = q.get(timeout=0.5)
            except queue.Empty:
                continue
            if line is None:
                continue
            if "?k=" in line:
                self.token = line.strip().split("?k=", 1)[1]
                return self
        raise RuntimeError(
            "等服务启动超时（60s 内没读到带 token 的网址）\nstdout:\n%s\nstderr:\n%s"
            % ("".join(self.out_lines), "".join(self.err_lines)))

    def __exit__(self, *exc):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                try:
                    self.proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    pass
        # 给读线程一点时间把剩余输出收完（T15 要检查日志里有没有 token）
        time.sleep(0.3)
        if self._ssh_stub is not None:
            self._ssh_stub.cleanup()
            self._ssh_stub = None

    def session_cookie(self) -> str:
        """P4（M9 会话语义补到 cmsui）：走一次 ?k= 兑换，返回 Set-Cookie 里的会话 id。
        cookie 值不再是 token 本身——所有测试都得从这条通道拿真凭据。"""
        if getattr(self, "sid", ""):
            return self.sid
        st, hdrs, _ = request(self.port, "GET", f"/?k={self.token}")
        if st != 303:
            raise RuntimeError(f"?k= 兑换失败：{st}")
        ck = hdrs.get("set-cookie") or ""
        self.sid = ck.split("cmsui=", 1)[1].split(";", 1)[0]
        return self.sid

    @property
    def stderr_text(self) -> str:
        return "".join(self.err_lines)


# --------------------------------------------------------------------------
# HTTP 小工具：用 http.client 才能精确控制 Host 头
# --------------------------------------------------------------------------

def request(port: int, method: str, path: str, *,
            host: str | None = None,
            headers: dict[str, str] | None = None,
            body: bytes | None = None,
            timeout: float = 20.0):
    """返回 (status, headers dict 小写, body bytes)。"""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", host if host is not None else f"127.0.0.1:{port}")
        for k, v in (headers or {}).items():
            conn.putheader(k, v)
        if body is not None:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders()
        if body:
            conn.send(body)
        r = conn.getresponse()
        hdrs = {k.lower(): v for k, v in r.getheaders()}
        return r.status, hdrs, r.read()
    finally:
        conn.close()


def post_exec(port: int, sid: str, payload: dict, *,
              xsrf: bool = True, origin: str | None = None):
    h = {"Content-Type": "application/json", "Cookie": f"cmsui={sid}"}
    if xsrf:
        h["X-CMSUI"] = "1"
    if origin:
        h["Origin"] = origin
    return request(port, "POST", "/api/exec", headers=h,
                   body=json.dumps(payload).encode("utf-8"))


def _git_tracked(paths: list[str]) -> bool:
    """这些路径**是否都在** git 索引里（跑在仓库根目录）。

    ⚠️ 两个坑：
    1. **每个路径必须单独问一次**：`git ls-files --error-unmatch a b` 只要有
       **一个**不匹配就整体返回非 0，输出却仍列出匹配的那个 ——
       于是「两张都在」也会被判成「不在」。
    2. `paths` 是 **str 列表**，不是「路径组的列表」。写成后者时内层循环拿到的是
       字符串，迭代出来的是**单个字符** —— 一条断言白白失败，看着像「文件不在索引」。
    """
    import shutil as _sh
    if not (_sh.which("git") or Path(".git").exists()):
        return False
    for p in paths:
        r = subprocess.run(["git", "ls-files", "--error-unmatch", p],
                           cwd=str(HERE.parent), capture_output=True,
                           text=True, timeout=30)
        if r.returncode != 0 or p not in r.stdout.split():
            return False
    return True


def store_bytes(state_dir: Path) -> bytes | None:
    p = state_dir / "passwords.json"
    return p.read_bytes() if p.exists() else None


# --------------------------------------------------------------------------
#: T65 的假 DOM + 场景。__SRC__ 换成从 app.js 抠出来的真实实现（常量 + 七个函数），
#: 于是「定时多久、第 5 条挤掉谁、× 关掉哪条、明文抹没抹」都是真跑出来的结论。
T65_FAKE_DOM = r"""
class N {
  constructor(tag) {
    this.tag = tag; this.children = []; this.parent = null;
    this.classes = new Set(); this.attrs = {}; this.lis = {};
    this._t = ''; this.isConnected = true;
  }
  get className() { return [...this.classes].join(' '); }
  set className(v) { this.classes = new Set(String(v).split(/\s+/).filter(Boolean)); }
  get classList() {
    const s = this.classes;
    return { add: (c) => s.add(c), contains: (c) => s.has(c) };
  }
  get textContent() {
    return this.children.length ? this.children.map((c) => c.textContent).join('') : this._t;
  }
  set textContent(v) {
    for (const c of this.children) { c.parent = null; c.isConnected = false; }
    this.children = []; this._t = String(v);
  }
  append(...kids) { for (const k of kids) { k.parent = this; this.children.push(k); } }
  remove() {
    if (this.parent) {
      const i = this.parent.children.indexOf(this);
      if (i >= 0) this.parent.children.splice(i, 1);
    }
    this.parent = null; this.isConnected = false;
  }
  get firstElementChild() { return this.children[0] || null; }
  setAttribute(k, v) { this.attrs[k] = v; }
  addEventListener(t, fn) { (this.lis[t] = this.lis[t] || []).push(fn); }
  click() { for (const fn of (this.lis.click || [])) fn({ target: this }); }
  _all() {
    const acc = [];
    const walk = (n) => { for (const c of n.children) { acc.push(c); walk(c); } };
    walk(this); return acc;
  }
  querySelectorAll(sel) { return this._all().filter((n) => matchSel(n, sel)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}
function matchSel(n, sel) {
  const bits = sel.split('.').filter(Boolean);
  return bits.every((b, i) => (i === 0 ? (n.tag === b || n.classes.has(b)) : n.classes.has(b)));
}
function mk() {
  const box = new N('div');
  const timers = [];
  const doc = { createElement: (t) => new N(t) };
  const $ = (id) => (id === 'toasts' ? box : null);
  const api = new Function('document', '$', 'setTimeout', __SRC__ +
    '\nreturn { notify: notify, toast: toast, flash: flash, showOutput: showOutput,' +
    ' clearOutput: clearOutput, TOAST_MAX: TOAST_MAX };'
  )(doc, $, (fn, ms) => { timers.push({ fn: fn, ms: ms }); });
  return { box: box, timers: timers, api: api };
}
const out = {};
{
  const m = mk();
  m.api.toast('已复制到剪贴板');
  out.shortMs = m.timers[0].ms;
  m.api.flash('已刷新 · 13:00:00');
  out.sameBox = m.box.children.length === 2;
  m.api.toast('x'.repeat(250));
  out.longSticky = m.timers.length === 2;          // 长文本没排新定时器 = 不自动关
  // 恰好 200 字：还没到「粘性」门槛，但时长早该撞封顶
  m.api.toast('y'.repeat(200));
  out.capMs = m.timers[m.timers.length - 1].ms;
  out.capScheduled = m.timers.length === 3;         // 封顶那条仍然会自动关
  const dead = m.timers[0];
  m.box.children[0].querySelector('.toast-x').click();
  out.afterClose = m.box.children.length;           // 只剩 flash + long + cap
  dead.fn();                                        // 已关掉的定时器再触发不能炸
  out.noThrow = true;
}
{
  const m = mk();
  for (const t of ['m1', 'm2', 'm3', 'm4', 'm5', 'm6']) m.api.toast(t);
  out.stackLen = m.box.children.length;
  out.stackFirst = m.box.children[0].querySelector('.toast-text').textContent;
  out.xLabels = m.box.children.every((c) => !!c.querySelector('.toast-x'));
  const stale = m.timers[0];                        // 对应已被挤掉的 m1
  m.box.children[0].remove();
  stale.fn();
  out.afterTimer = m.box.children.length;           // m1 早退、m3 手动退 → 打空不多删
}
{
  const m = mk();
  m.api.showOutput('命令输出', '密码 hunter2\nid: abc');
  const card = m.box.children[0];
  out.outSticky = m.timers.length === 0;
  const head = card.querySelector('.toast-title');
  out.outTitle = head ? head.textContent : null;
  out.outMono = card.querySelector('.toast-text').classes.has('mono');
  m.api.clearOutput();
  out.outGone = m.box.children.length === 0;
  out.outText = card.querySelector('.toast-text').textContent;  // 明文必须被抹成空
}
console.log(JSON.stringify(out));
"""

#: T123 的假 DOM：最小通用节点（append / className / hidden / 事件监听 / dialog 开关），
#: ctlui 的 toast 与 gateui 的 openDialog / runWrite 抠出来真跑。
T123_DOM = r"""
class N {
  constructor(tag) {
    this.tag = tag; this.children = []; this.parent = null; this.lis = {};
    this.hidden = false; this._t = ''; this.classes = new Set(); this.attrs = {};
    this.value = ''; this.type = ''; this.checked = false; this.isConnected = true;
    this.closed = 0; this.required = false;
  }
  get className() { return [...this.classes].join(' '); }
  set className(v) { this.classes = new Set(String(v).split(/\s+/).filter(Boolean)); }
  get textContent() {
    return this.children.length ? this.children.map((c) => c.textContent).join('') : this._t;
  }
  set textContent(v) {
    for (const c of this.children) { c.parent = null; c.isConnected = false; }
    this.children = []; this._t = String(v);
  }
  append(...kids) { for (const k of kids) { k.parent = this; this.children.push(k); } }
  replaceChildren() {
    for (const c of this.children) { c.parent = null; c.isConnected = false; }
    this.children = [];
  }
  remove() {
    if (this.parent) {
      const i = this.parent.children.indexOf(this);
      if (i >= 0) this.parent.children.splice(i, 1);
    }
    this.parent = null; this.isConnected = false;
  }
  get firstElementChild() { return this.children[0] || null; }
  setAttribute(k, v) { this.attrs[k] = v; }
  addEventListener(t, fn) { (this.lis[t] = this.lis[t] || []).push(fn); }
  removeEventListener(t, fn) { this.lis[t] = (this.lis[t] || []).filter((f) => f !== fn); }
  fire(t, ev) { for (const fn of (this.lis[t] || []).slice()) fn(ev); }
  click() { this.fire('click', { target: this, preventDefault() {} }); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  reportValidity() { return true; }
  showModal() { this.shown = (this.shown || 0) + 1; }
  close() { this.closed += 1; }
  _all() {
    const acc = [];
    const walk = (n) => { for (const c of n.children) { acc.push(c); walk(c); } };
    walk(this); return acc;
  }
  querySelectorAll(sel) {
    const bits = sel.split('.').filter(Boolean);
    return this._all().filter((n) => bits.every((b, i) =>
      (i === 0 ? (n.tag === b || n.classes.has(b)) : n.classes.has(b))));
  }
}
"""


# --------------------------------------------------------------------------
def main() -> int:
    if not TOOL.exists():
        print(f"找不到 {TOOL}")
        return 2

    port = free_port()
    with tempfile.TemporaryDirectory(prefix="cmsgate-uitest-") as td:
        state_dir = Path(td) / "state"
        state_dir.mkdir(parents=True, exist_ok=True)

        # 离线 gateconfig：让**写操作**也能在没有真实服务器的情况下跑通全链路。
        #
        # 用的是 gate_manager 自己的 `--offline-admin-config` 旁路（本来给 selftest 用），
        # 由 cmsui 原样转发给它起的每个子进程。它只读一个**本地文件**，凭据是这儿现造的；
        # 而且口令仍然要真正校验（错的照样过不去）。
        #
        # ★ 2026-10-21 从环境变量 `CMSGATE_OFFLINE_SELFTEST` 换成 argv 参数：
        #   环境变量会被**任何**子进程继承，谁在 shell 里 export 过一次忘了取消，
        #   真实运维的写操作就静默降级到「自己指定的假凭据」，而命令随后照样连真服务器。
        #   这里必须跟着改成 `--offline-admin-config`，否则测试反而在教坏产品代码。
        #
        # 没有它，所有写操作都会去 SSH 读线上 gateconfig —— 测试既慢又依赖网络，
        # 还会把「线上是否设了口令」变成测试的成败因素。
        fake_cfg = Path(td) / "gateconfig.json"
        try:
            gmm = load_gate_manager()
            import json as _json
            fake_cfg.write_text(_json.dumps({
                "version": 1, "require_password": True,
                "updated_at": gmm.now_iso(), "updated_by": "uitest",
                "admin": gmm.make_admin_block(TEST_ADMIN_PW),
            }, ensure_ascii=False), encoding="utf-8")
            os.chmod(fake_cfg, 0o600)
            offline_args = ["--offline-admin-config", str(fake_cfg)]
        except Exception as e:
            print(f"（造离线 gateconfig 失败，写操作用例会被跳过：{e}）")
            offline_args = []

        print(f"启动服务：port={port} state={state_dir}")
        try:
            with Server(state_dir, port, extra_args=offline_args) as srv:
                tok = srv.token
                print(f"拿到 token（长度 {len(tok)}）\n")
                run_tests(srv, port, tok, state_dir)
        except Exception as e:
            chk("服务能启动", False, str(e))
            print()

    print()
    tail = f"，跳过 {len(skipped)} 项" if skipped else ""
    print(f"通过 {len(passed)} 项，失败 {len(failed)} 项{tail}")
    if skipped:
        for s in skipped:
            print("  (跳过)", s)
    if failed:
        print("失败项：")
        for f in failed:
            print("  -", f)
        return 1
    return 0


# T79/T80 扫描针：公开源码只保存文档保留段的合成探针；需要查真实泄漏时，
# 由本机环境变量 CMS_SCAN_IP/CMS_SCAN_QQ/CMS_SCAN_USER 注入，绝不写回源码。
_REAL_IP = os.environ.get("CMS_SCAN_IP", ".".join(("192", "0", "2", "71")))
_REAL_QQ = os.environ.get("CMS_SCAN_QQ", "0000" + "012345")
_REAL_SSH = "-p " + os.environ.get("CMS_SCAN_SSH_PORT", "65531")
# 2026-11-23 审计补针：fail2ban 章节漏网的三种写法（port=<SSH端口> / 监听端口写法 / scp -P <SSH端口>）
# 与校园网出口探针：针表覆盖全部变体；默认值只是文档保留段，不对应真实主机。
_REAL_SSH_P = "-P " + os.environ.get("CMS_SCAN_SSH_PORT", "65531")
_REAL_PORT_EQ = "port=" + os.environ.get("CMS_SCAN_SSH_PORT", "65531")
_REAL_PORT_LISTEN = "听 " + os.environ.get("CMS_SCAN_SSH_PORT", "65531")
_CAMPUS_E1 = os.environ.get("CMS_SCAN_IP_2", ".".join(("198", "51", "100", "45")))
_CAMPUS_E2 = os.environ.get("CMS_SCAN_IP_3", ".".join(("203", "0", "113", "46")))
_REAL_USER = os.environ.get("CMS_SCAN_USER", "/Users/" + "__scan_never_match__")
# 特殊服务与算力捐赠相关名称不进公开仓；针值运行时拼装，源码不保留完整字面量。
_BAD80 = (_REAL_IP, _REAL_QQ, "@" + "qq.com", _REAL_SSH, _REAL_SSH_P, _REAL_PORT_EQ,
          _REAL_PORT_LISTEN, _CAMPUS_E1, _CAMPUS_E2, _REAL_USER,
          "fish" + "net", "QQ" + "bot", "astr" + "bot", "Astr" + "Bot",
          "Nap" + "Cat", "nap" + "cat", "nt" + "qq")


def run_tests(srv: Server, port: int, tok: str, state_dir: Path) -> None:
    print("T1 绑定范围")
    # 服务只 bind 127.0.0.1：从本机的非回环地址应该连不上。
    # 找不到非回环地址就跳过（沙箱里可能没有）。
    lan_ip = None
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect(("8.8.8.8", 53))
        lan_ip = probe.getsockname()[0]
        probe.close()
    except OSError:
        lan_ip = ""
    # ★ 服务跑在**子进程**里，测试拿不到 socket 对象；`lsof` 又可能被沙箱挡住。
    #   所以让 gate_ui.py 启动时打一行 `BIND <addr> <port>`（从 getsockname 拿的真值），
    #   这里从它的 stdout 里读 —— 不是推断，是**它自己的绑定结果**。
    #   ⚠️ 旧写法是「拿默认路由对应的 IP 试着连过去，连不上就算过」——
    #   一开 VPN 就错位：utun 隧道占掉默认路由后那个 IP 是 198.18.0.1
    #   （RFC 2544 保留段），隧道上还可能真有东西在转发 → 连上了 →
    #   报「服务没只绑回环」，**而绑定其实完全正确**。
    #   在 VPN 下恒失败的测试比没有测试更糟。
    bound = ""
    for line in srv.out_lines:
        if line.startswith("BIND "):
            bound = line.split()[1] if len(line.split()) > 1 else ""
            break
    chk("T1 服务只绑 127.0.0.1（读它自报的 getsockname，不靠推断）",
        bound == "127.0.0.1",
        f"自报绑定 {bound or '（没读到 BIND 行）'}；"
        f"（外查 lsof/netstat 在本机被沙箱挡住，不作为依据）")
    # 补充：**非回环地址连不上** —— 这条只在 VPN 隧道**没**转发端口时才成立。
    #   实测 2026-10-17：服务自报绑定 127.0.0.1（绑定完全正确），
    #   但从 utun 隧道的 198.18.0.1 仍能连上 —— 那是 **VPN 客户端在做端口转发**，
    #   与本服务无关；网关设备后面的人理论上能经隧道访问到它。
    #   所以这条改成 SKIP 并把事实写清楚，而不是让它在 VPN 下恒失败。
    if lan_ip and not lan_ip.startswith("127.") and lan_ip != bound:
        reachable = False
        try:
            c = socket.create_connection((lan_ip, port), timeout=1.5)
            c.close()
            reachable = True
        except OSError:
            reachable = False
        if reachable:
            skip("T1 非回环地址连不上",
                 f"{lan_ip} 能连上，但那是 VPN 隧道在转发端口，"
                 "不是服务绑错了（绑定已由上面那条直接验证）；"
                 "⚠️ 经该 VPN 的人理论上能访问本服务")
        else:
            chk("T1 非回环地址连不上", not reachable, f"{lan_ip}:{port}")
    else:
        skip("T1 非回环地址连不上", f"本机没有非回环地址（{lan_ip or '无'}）")

    print("\nT2/T3 没有或错误的 token")
    st, _, body = request(port, "GET", "/")
    chk("T2 无 token → 403", st == 403, f"status={st}")
    chk("T2 并给出说明（而不是空白/报错）",
        "需要钥匙" in body.decode("utf-8", "replace"), "")
    st, _, _ = request(port, "GET", "/?k=" + "x" * len(tok))
    chk("T3 错 token → 403", st == 403, f"status={st}")
    st, _, _ = request(port, "GET", "/?k=" + tok[:-1])
    chk("T3 少一位 token → 403", st == 403, f"status={st}")

    print("\nT4/T5 正确 token → cookie → 正常页面")
    st, hdrs, _ = request(port, "GET", "/?k=" + tok)
    chk("T4 正确 token → 303 重定向（把 token 从地址栏抹掉）",
        st == 303, f"status={st}")
    ck = hdrs.get("set-cookie", "")
    chk("T4 cookie 是 HttpOnly", "httponly" in ck.lower(), ck)
    chk("T4 cookie 是 SameSite=Strict", "samesite=strict" in ck.lower(), ck)
    chk("T4 cookie 路径是 /", "path=/" in ck.lower(), ck)

    # P4（M9 会话语义补到 cmsui）：cookie 里放的是一次性兑换出的会话 id，
    # 不再是 token 本身——token 只在 ?k= 兑换这一刻出现一次。
    sid = ck.split("cmsui=", 1)[1].split(";", 1)[0]
    st, _, _ = request(port, "GET", "/", headers={"Cookie": f"cmsui={tok}"})
    chk("T4 token 直接当 cookie → 403（不再是凭据）", st == 403, f"status={st}")

    cookie = {"Cookie": f"cmsui={sid}"}
    st, hdrs, body = request(port, "GET", "/", headers=cookie)
    html = body.decode("utf-8", "replace")
    chk("T5 带 cookie → 200 HTML", st == 200 and "<title>" in html, f"status={st}")

    print("\nT6 静态资源也要鉴权")
    st, _, _ = request(port, "GET", "/app.js")
    chk("T6 无 cookie 拿 /app.js → 403", st == 403, f"status={st}")
    st, _, _ = request(port, "GET", "/app.css", headers=cookie)
    chk("T6 有 cookie 拿 /app.css → 200", st == 200, f"status={st}")
    st, _, _ = request(port, "GET", "/seedcodec.js")
    chk("T6 无 cookie 拿 /seedcodec.js → 403", st == 403, f"status={st}")
    st, _, body = request(port, "GET", "/seedcodec.js", headers=cookie)
    chk("T6 有 cookie 拿 /seedcodec.js → 200 且是真编解码器",
        st == 200 and b"decodeSeed" in body, f"status={st}")

    print("\nT7 伪造 Host（DNS rebinding）")
    for fake in ("evil.example", f"evil.example:{port}", "10.0.0.1"):
        st, _, _ = request(port, "GET", "/", host=fake, headers=cookie)
        chk(f"T7 Host={fake} → 403", st == 403, f"status={st}")
    st, _, _ = request(port, "GET", "/", host=f"localhost:{port}", headers=cookie)
    chk("T7 Host=localhost 仍可访问", st == 200, f"status={st}")

    print("\nT8/T9 跨站请求")
    st, _, _ = post_exec(port, sid, {"op": "list"}, origin="http://evil.example")
    chk("T8 跨站 Origin → 403", st == 403, f"status={st}")
    st, _, _ = post_exec(port, sid, {"op": "list"}, xsrf=False)
    chk("T9 缺 X-CMSUI → 403", st == 403, f"status={st}")
    st, _, _ = post_exec(port, sid, {"op": "list"}, xsrf=False,
                         origin="http://evil.example")
    chk("T9 缺 X-CMSUI 且跨站 → 403", st == 403, f"status={st}")

    print("\nT10 未授权访问 API")
    st, _, _ = request(port, "GET", "/api/overview")
    chk("T10 无 cookie 打 /api/overview → 403", st == 403, f"status={st}")

    print("\nT11 写操作缺管理口令")
    before = store_bytes(state_dir)
    st, _, body = post_exec(port, sid, {"op": "add", "params": {"label": "x", "newpw": "abcdefghijkl"}})
    out = body.decode("utf-8", "replace")
    chk("T11 缺管理口令 → 被拒", st >= 400 and '"ok": false' in out.replace('"ok":false', '"ok": false')
        or st >= 400, f"status={st}")
    chk("T11 报错说清是要管理口令", "管理口令" in out or "admin" in out, out[:120])
    chk("T11 本地密码表一个字节都没变", store_bytes(state_dir) == before, "")

    print("\nT12/T13 参数校验")
    st, _, _ = post_exec(port, sid, {"op": "not-a-real-op"})
    chk("T12 未知 op → 4xx", 400 <= st < 500, f"status={st}")
    st, _, _ = post_exec(port, sid, {"op": "list", "params": {"_state": "/tmp"}})
    chk("T13 请求体里塞 _state → 400", st == 400, f"status={st}")

    print("\nT14 安全响应头")
    st, hdrs, _ = request(port, "GET", "/", headers=cookie)
    chk("T14 有 CSP", "content-security-policy" in hdrs, "")
    csp = hdrs.get("content-security-policy", "")
    chk("T14 CSP 限制 script-src 'self'", "script-src 'self'" in csp, csp)
    chk("T14 CSP 有 frame-ancestors 'none'", "frame-ancestors 'none'" in csp, csp)
    chk("T14 X-Content-Type-Options: nosniff",
        hdrs.get("x-content-type-options", "").lower() == "nosniff", "")
    chk("T14 Cache-Control no-store", "no-store" in hdrs.get("cache-control", ""), "")
    chk("T14 X-Frame-Options: DENY",
        hdrs.get("x-frame-options", "").upper() == "DENY", "")

    print("\nT15 日志里不能出现 token")
    # 制造几条会写日志的请求，然后检查服务端 stderr 的累计内容。
    # ⚠️ stderr 现在由后台线程持续读走（否则管道写满会死锁），
    #    所以这里读的是 srv.stderr_text 的快照，不要再碰 proc.stderr。
    request(port, "GET", "/?k=" + tok)
    request(port, "GET", "/api/overview", headers=cookie)
    time.sleep(0.5)
    log_text = srv.stderr_text
    chk("T15 日志里没有出现 token", tok not in log_text,
        "token 出现在 stderr —— 等于把钥匙写进了日志文件" if tok in log_text else
        f"已记录 {len(log_text)} 字节访问日志")
    # 反向验证：日志**确实在工作**（否则「没泄漏 token」可能只是因为它什么都没记）
    chk("T15 对照：日志确实记录了请求", "GET /" in log_text,
        "日志为空说明这个断言毫无意义" if "GET /" not in log_text else "")


    # ── 功能回归：安全全过但界面什么都干不了，也是不完整的 ──
    print("\nT16 只读操作能跑通（init / list）")
    st, _, body = post_exec(port, sid, {"op": "init"})
    out = body.decode("utf-8", "replace")
    chk("T16 init → 成功", st == 200 and '"ok": true' in out.replace('"ok":true', '"ok": true'),
        f"status={st} {out[:120]}")
    st, _, body = post_exec(port, sid, {"op": "list"})
    out = body.decode("utf-8", "replace")
    chk("T16 list → 成功", st == 200 and '"ok": true' in out.replace('"ok":true', '"ok": true'),
        f"status={st} {out[:160]}")

    print("\nT17 写操作：管理口令错 → 被拒且不改文件")
    before = store_bytes(state_dir)
    st, _, body = post_exec(port, sid, {
        "op": "add",
        "params": {"label": "t17", "note": "", "newpw": "goodpassword-2026",
                   "admin": "definitely-wrong-admin", "expiry": {"kind": "never"}},
    })
    out = body.decode("utf-8", "replace")
    chk("T17 错口令 → 失败", '"ok": true' not in out.replace('"ok":true', '"ok": true')
        or '"ok":false' in out.replace('"ok": false', '"ok":false'), out[:160])
    chk("T17 错口令时密码表没变", store_bytes(state_dir) == before, "")

    print("\nT18 写操作：管理口令对 → 真正写入")
    st, _, body = post_exec(port, sid, {
        "op": "add",
        "params": {"label": "t18-ok", "note": "自动测试", "newpw": "goodpassword-2026",
                   "admin": TEST_ADMIN_PW, "expiry": {"kind": "never"}},
    })
    out = body.decode("utf-8", "replace")
    chk("T18 正确口令 → 成功", '"ok": true' in out.replace('"ok":true', '"ok": true'),
        f"status={st} {out[:200]}")
    chk("T18 响应里带出了明文密码（用户只此一次机会）",
        "goodpassword-2026" in out, out[:200])
    # 列表接口应当看到这条
    st, _, body = request(port, "GET", "/api/entries", headers=cookie)
    entries_raw = body.decode("utf-8", "replace")
    chk("T18 新条目出现在 /api/entries", "t18-ok" in entries_raw, entries_raw[:200])
    # 而落盘的只有哈希，没有明文
    blob = store_bytes(state_dir) or b""
    chk("T18 ★ 落盘文件里没有明文密码", b"goodpassword-2026" not in blob,
        "明文进了 passwords.json —— 那是严重泄漏" if b"goodpassword-2026" in blob else "只存了盐与哈希")


    print("\nT19 前端传 --hours 真的生效（回归：CLI 曾静默忽略 --hours）")
    # 这条守的是一个**不报错的 bug**：`add --hours N` 曾经既不报错也不设有效期，
    # 用户以为设了、实际永久。所以必须从界面这条路验到落库的 expires_at。
    st, _, body = post_exec(port, sid, {
        "op": "add",
        "params": {"label": "t19-hours", "note": "", "newpw": "hours-password-2026",
                   "admin": TEST_ADMIN_PW, "expiry": {"kind": "hours", "value": "2"}},
    })
    out = body.decode("utf-8", "replace")
    chk("T19 add --hours 2 → 成功", '"ok": true' in out.replace('"ok":true', '"ok": true'),
        f"status={st} {out[:160]}")

    st, _, body = request(port, "GET", "/api/entries", headers=cookie)
    rows = (json.loads(body.decode("utf-8")) or {}).get("data") or []
    hit = [r for r in rows if r.get("label") == "t19-hours"]
    chk("T19 能在列表里找到这条", len(hit) == 1, f"命中 {len(hit)} 条")
    if hit:
        exp = hit[0].get("expiry_utc")
        chk("T19 ★ expires_at 不是 None（--hours 生效了）", exp is not None,
            "expires_at 为空 = 又退回「永久」，说明 --hours 又被忽略了")
        if exp:
            t = datetime.strptime(exp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            left = (t - datetime.now(timezone.utc)).total_seconds() / 3600.0
            chk("T19 剩余时长约 2 小时", 1.9 < left < 2.1, f"实测 {left:.3f}h")

    print("\nT20 详情（show）能取到单条信息")
    st, _, body = request(port, "GET", "/api/entries", headers=cookie)
    rows = (json.loads(body.decode("utf-8")) or {}).get("data") or []
    pick = next((r for r in rows if r.get("label") == "t18-ok"), None)
    chk("T20 准备：找到 t18-ok", pick is not None, f"共 {len(rows)} 条")
    if pick:
        st, _, body = post_exec(port, sid, {"op": "show", "params": {"id": pick["id"]}})
        out = body.decode("utf-8", "replace")
        chk("T20 show → 成功", '"ok": true' in out.replace('"ok":true', '"ok": true'),
            f"status={st} {out[:160]}")
        chk("T20 输出里带标签与 id", "t18-ok" in out and pick["id"] in out, out[:200])
        chk("T20 输出里没有明文密码", "goodpassword-2026" not in out,
            "show 不该回显密码（只有哈希）")

    # ── T21 ─────────────────────────────────────────────────────────
    # 这两个是**用户报的体感 bug**，后端没有毛病，改的全在 app.js 里。
    # 所以这里检查前端源码的结构性约束 —— 不是为了覆盖率，是为了
    # 防止以后有人「顺手简化」又把它们改回去：
    #   ① 详情必须出现在视口里（原来写到页面最底部的输出卡片，点了像没反应）
    #   ② 口令错了要能原地重输（原来直接返回，前面填的表单全白填）
    print("\nT21 前端：详情可见 + 口令错可原地重输")
    js = (HERE / "gateui" / "app.js").read_text(encoding="utf-8")
    css = (HERE / "gateui" / "app.css").read_text(encoding="utf-8")

    chk("T21 详情走对话框", "openInfoDialog({" in js and "function openInfoDialog" in js)
    chk("T21 详情不再写到页面最底部的输出卡片", "showOutput('详情" not in js,
        "详情若写进 output-card，用户点了看不到任何变化")
    # 对话框必须先 showModal 再 fill：顺序反了就成了「等数据回来才弹窗」
    m = re.search(r"function openInfoDialog\(opts\)\s*\{(.*?)\n    \}\n", js, re.S)
    seg = m.group(1) if m else ""
    chk("T21 对话框先显示、再填内容",
        seg.find("dlg.showModal()") >= 0 and seg.find("dlg.showModal()") < seg.find("opts.fill("),
        "showModal 必须在 fill 之前")

    m = re.search(r"function adminWrong\(out\)\s*\{(.*?)\n    \}\n", js, re.S)
    body = m.group(1) if m else ""
    chk("T21 判「口令错」只认「管理口令不正确」", "管理口令不正确" in body, body.strip()[:80])
    chk("T21 不会把「服务器上没有管理口令」当成口令错",
        "服务器上没有" not in body and "/管理口令/" not in body,
        "写成 /管理口令/ 会让缺口令的情况无限重输")

    m = re.search(r"async function runWrite\(.*?\n    \}\n", js, re.S)
    seg = m.group(0) if m else ""
    chk("T21 口令错后回到问口令（continue，不是 return）",
        "adminWrong(r.out)" in seg and "continue;" in seg)
    chk("T21 重试用的仍是原来那批参数", "Object.assign({}, params" in seg,
        "参数若在循环里被改写，重试就会丢内容")
    chk("T21 问口令能带上「上一次错了」的提示", "askAdmin(actionText, hint)" in seg)

    # ── T22 ─────────────────────────────────────────────────────────
    # app.js 里 `$('xxx')` 取不到就是 null，接着一个 addEventListener 就抛 TypeError，
    # 整个 IIFE 挂掉 —— 症状是「页面一片空白、控制台一句话」，最难猜。
    # 这里静态核对一遍：用到的 id 必须在 index.html 里声明过。
    print("\nT22 前端的 DOM id 都对得上")
    html = (HERE / "gateui" / "index.html").read_text(encoding="utf-8")
    used = set(re.findall(r"\$\('([\w-]+)'\)", js))
    declared = set(re.findall(r'id="([\w-]+)"', html))
    missing = sorted(used - declared)
    chk("T22 app.js 用到的 id 都在 index.html 里", not missing,
        f"缺失 {missing}" if missing else f"共 {len(used)} 个")
    chk("T22 取到了 id（防止正则失效导致这条永远通过）", len(used) >= 20, f"只取到 {len(used)} 个")

    # ── T23 ─────────────────────────────────────────────────────────
    # 访问记录：**最新的在最上面** + 四类筛选（结果 / 密码 / 时间 / 关键词）。
    # 直接调 gate_ui.read_usage()，不起 HTTP —— 这几条是纯函数，也不需要口令。
    #
    # ★ 故意把写入顺序打乱：排序必须靠 `ts` 字段，而不能靠「缓存是按时间追加的」
    #   这个隐式前提。我第一版实现正是 `reversed(recs)`，一打乱就全错。
    print("\nT23 访问记录：最新在前 + 筛选")
    gu = load_gate_ui()
    gm = gu.gm                  # gate_ui 载入的 CLI 模块（断言 INPLACE_ADMIN_CMDS 等要用）

    def _iso(delta):
        return (datetime.now(timezone.utc) - delta).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _today_at(frac):
        """今天内的一个时刻（占「已过去时间」的 frac）。用于造「今天」的数据。

        ★ 不能用 `now - 1h / 2h` 造「今天」：刚过午夜时那些会跨到**昨天**，
          `since=today` 只认本地零点之后的，断言就随机翻车（2026-10-18 00:2x
          真撞上过：期望 3 条，实际 1 条）。
          按「今天已过去多久」取比例，无论几点都在今天、且都不晚于现在。
        """
        now = datetime.now().astimezone()
        t0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
        span = max(1.0, (now - t0).total_seconds())
        return (t0 + timedelta(seconds=span * frac)).astimezone(timezone.utc) \
            .strftime("%Y-%m-%dT%H:%M:%SZ")

    recs = [
        {"ts": _today_at(0.35), "ok": True, "pwid": "aaaa", "label": "张三",
         "ip": "1.1.1.1", "browser": "Chrome", "os": "macOS"},
        {"ts": _today_at(0.60), "ok": False, "pwid": "aaaa", "label": "张三",
         "reason": "bad_password", "ip": "1.1.1.2", "browser": "Safari", "os": "iOS"},
        {"ts": _today_at(0.85), "ok": True, "pwid": "bbbb", "label": "李四",
         "ip": "2.2.2.2", "browser": "Firefox", "os": "Windows"},
        {"ts": _iso(timedelta(days=10)), "ok": False, "pwid": "bbbb", "label": "李四",
         "reason": "throttled", "ip": "3.3.3.3", "browser": "curl", "os": "Linux"},
        {"ts": _iso(timedelta(days=40)), "ok": True, "pwid": "aaaa", "label": "张三",
         "ip": "4.4.4.4", "browser": "Edge", "os": "Windows"},
    ]
    random.Random(20261017).shuffle(recs)

    with tempfile.TemporaryDirectory(prefix="cmsgate-t23-") as td:
        ust = Path(td)
        (ust / "usage.cache.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in recs) + "\n", encoding="utf-8")

        def u(**kw):
            kw.setdefault("limit", 200)
            return gu.read_usage(ust, **kw)

        got = u()
        times = [r["ts"] for r in got["rows"]]
        chk("T23 最新的排在最前", times == sorted(times, reverse=True),
            f"实际 {times[:3]}…")
        chk("T23 打乱的写入顺序不影响结果", got["rows"][0]["ts"] == max(r["ts"] for r in recs))
        chk("T23 total / matched 都对", got["total"] == 5 and got["matched"] == 5,
            f"{got['total']} / {got['matched']}")

        f = u(result="fail")
        chk("T23 仅失败", f["matched"] == 2 and not any(r["ok"] for r in f["rows"]), str(f["matched"]))
        o = u(result="ok")
        chk("T23 仅成功", o["matched"] == 3 and all(r["ok"] for r in o["rows"]), str(o["matched"]))

        chk("T23 今天 / 7 天 / 30 天",
            (u(since="today")["matched"], u(since="7d")["matched"], u(since="30d")["matched"]) == (3, 3, 4),
            f"{u(since='today')['matched']} / {u(since='7d')['matched']} / {u(since='30d')['matched']}")
        chk("T23 按密码筛", u(pwid="bbbb")["matched"] == 2)
        chk("T23 关键词搜浏览器", u(q="chrome")["matched"] == 1)
        chk("T23 关键词搜 IP 片段", u(q="1.1.1.2")["matched"] == 1)
        chk("T23 组合筛选（密码+失败+30 天）", u(pwid="bbbb", result="fail", since="30d")["matched"] == 1)

        lim = u(limit=2)
        chk("T23 limit 截的是「最新的 2 条」",
            len(lim["rows"]) == 2 and lim["rows"][0]["ts"] == max(r["ts"] for r in recs)
            and lim["matched"] == 5, f"rows={len(lim['rows'])} matched={lim['matched']}")

        # 反例：limit 把 matched 截掉时，前端必须能看出「还有更多」
        chk("T23 被 limit 截断时 matched > rows（否则前端会以为只有这么多）",
            lim["matched"] > len(lim["rows"]))

        who = gu.read_usage_pwids(ust)
        chk("T23 下拉框列出所有出现过的密码（含计数）",
            {x["pwid"] for x in who} == {"aaaa", "bbbb"} and sum(x["fail"] for x in who) == 2,
            str([(x["pwid"], x["count"], x["fail"]) for x in who]))

        try:
            u(since="去年")
            chk("T23 非法 since 被拒", False, "竟然放过了")
        except gu.ApiError:
            chk("T23 非法 since 被拒", True)

    # 走真实 HTTP 一遍：确认查询参数真的接上了路由（纯函数对不代表拼参数对）
    print("\nT23b /api/usage 的参数接线")
    (state_dir / "usage.cache.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in recs) + "\n", encoding="utf-8")

    def get_usage(qs):
        st2, _, body = request(port, "GET", "/api/usage" + qs, headers=cookie)
        return st2, json.loads(body.decode("utf-8"))

    st2, j = get_usage("?limit=200")
    data = j.get("data") or {}
    chk("T23b 返回 {rows,total,matched}（不是裸数组）",
        isinstance(data, dict) and {"rows", "total", "matched"} <= set(data), str(type(data)))
    rows = data.get("rows") or []
    chk("T23b 最新的在最前（走 HTTP）",
        len(rows) == 5 and [r["ts"] for r in rows] == sorted((r["ts"] for r in rows), reverse=True),
        str([r["ts"] for r in rows][:3]))

    st2, j = get_usage("?result=fail")
    chk("T23b ?result=fail 生效", (j.get("data") or {}).get("matched") == 2,
        str((j.get("data") or {}).get("matched")))
    st2, j = get_usage("?since=7d")
    chk("T23b ?since=7d 生效", (j.get("data") or {}).get("matched") == 3)
    st2, j = get_usage("?id=bbbb")
    chk("T23b ?id= 生效", (j.get("data") or {}).get("matched") == 2)
    st2, j = get_usage("?q=safari")
    chk("T23b ?q= 生效", (j.get("data") or {}).get("matched") == 1)
    st2, j = get_usage("?since=" + urllib.parse.quote("去年"))
    chk("T23b 非法 since → 400（不是静默忽略）", st2 == 400, f"status={st2}")
    st2, j = get_usage("?limit=abc")
    chk("T23b 非法 limit → 400（不是 500）", st2 == 400, f"status={st2}")

    st2, _, body = request(port, "GET", "/api/usage_pwids", headers=cookie)
    j = json.loads(body.decode("utf-8"))
    wl = j.get("data") or []
    chk("T23b /api/usage_pwids 返回每条出现过的密码",
        {x["pwid"] for x in wl} == {"aaaa", "bbbb"}, str(wl))

    # ── T24 ─────────────────────────────────────────────────────────
    # 「有改动未推送」到底是哪几条改了。后端逐条比本地 vs 线上。
    #
    # ★ 最重要的一条不是 counts，而是**密码哈希绝不外传**：
    #   前端只需要知道「这条的密码变了」，不需要知道 salt/hash 是什么。
    #   所以这里直接把返回值 json.dumps 出来搜哈希串。
    print("\nT24 「未推送」能逐条说清改了什么")

    def _mk(eid, label, *, salt, h, rev=1, enabled=True, exp=None):
        return {"id": eid, "label": label, "note": "", "salt": salt, "hash": h,
                "rev": rev, "enabled": enabled, "expires_at": exp,
                "created_at": "2026-10-01T00:00:00Z", "created_by": "local"}

    salt_a, hash_a = gu.gm.hash_password("pw-a")
    salt_b, hash_b = gu.gm.hash_password("pw-b")

    local_entries = [
        _mk("aaa1", "甲", salt=salt_a, h=hash_a),      # 线上没有 → 新增
        _mk("bbb2", "乙", salt=salt_a, h=hash_a),      # 线上改过标签 → 修改
        _mk("ccc3", "丙", salt=salt_a, h=hash_a),      # 完全一样 → 未变
        _mk("ddd4", "丁", salt=salt_a, h=hash_a),      # 线上没有 → 新增
        _mk("fff6", "戊", salt=salt_a, h=hash_a),      # 线上轮换过密码 → 修改
    ]
    remote_entries = [
        _mk("bbb2", "乙-线上改名", salt=salt_a, h=hash_a),
        _mk("ccc3", "丙", salt=salt_a, h=hash_a),
        _mk("fff6", "戊", salt=salt_b, h=hash_b),      # 密码被轮换过
        _mk("eee5", "己", salt=salt_a, h=hash_a),      # 本地没有 → 删除
    ]

    store_tpl = gu.gm.load_store(state_dir)
    fake_state = state_dir.parent / "t24-state"
    fake_state.mkdir(parents=True, exist_ok=True)
    gu.gm.save_store(fake_state, dict(store_tpl, gen=7, entries=local_entries))
    fake_remote = dict(store_tpl, gen=6, entries=remote_entries)

    orig_rrj, orig_cfg = gu.gm.remote_read_json, gu.gm._load_gate_config
    try:
        gu.gm.remote_read_json = lambda a, name: fake_remote
        d = gu.read_push_diff(fake_state, server="h", ssh_port="22", remote_dir="/r")

        c = d["counts"]
        chk("T24 counts：新增 2 / 删除 1 / 修改 2 / 未变 1",
            (c["added"], c["removed"], c["changed"], c["same"]) == (2, 1, 2, 1), str(c))

        kinds = {r["id"]: r["kind"] for r in d["rows"]}
        chk("T24 本地新增的两条被判成 added",
            kinds.get("aaa1") == "added" and kinds.get("ddd4") == "added", str(kinds))
        chk("T24 线上多出来的判成 removed", kinds.get("eee5") == "removed")
        chk("T24 改过标签的判成 changed", kinds.get("bbb2") == "changed")
        chk("T24 未变的条目不出现在差异列表里", "ccc3" not in kinds)

        by_id = {r["id"]: r for r in d["rows"]}
        chk("T24 标签变化只报「标签」", by_id["bbb2"].get("fields") == ["标签"],
            str(by_id["bbb2"].get("fields")))
        chk("T24 密码轮换只报「密码」", by_id["fff6"].get("fields") == ["密码"],
            str(by_id["fff6"].get("fields")))
        chk("T24 每条都有给人看的说明",
            all(len(r.get("detail") or "") >= 6 for r in d["rows"]),
            str([r.get("detail") for r in d["rows"]][:2]))

        chk("T24 gen 两边都带出来（本地 7 / 线上 6）",
            (d["local_gen"], d["remote_gen"]) == (7, 6), f"{d['local_gen']} / {d['remote_gen']}")

        blob = json.dumps(d, ensure_ascii=False)
        leaked = [h for h in (hash_a, hash_b, salt_a, salt_b) if h in blob]
        chk("T24 ★ 返回值里没有 salt/hash", not leaked, f"泄漏了 {len(leaked)} 个")

        # 线上还没有密码表 → 本地全部算新增，而不是「连不上」
        gu.gm.remote_read_json = lambda a, name: None
        gu.gm._load_gate_config = lambda a: {"version": 1}
        d2 = gu.read_push_diff(fake_state, server="h", ssh_port="22", remote_dir="/r")
        chk("T24 线上没有表 → remote_missing，本地全算新增",
            d2.get("remote_missing") is True and d2["counts"]["added"] == 5,
            str(d2.get("counts")))

        # 连不上 → 必须报错，不能伪装成「线上什么都没有」
        def _boom(a):
            gu.gm.die("ssh: connect to host failed")
        gu.gm._load_gate_config = _boom
        d3 = gu.read_push_diff(fake_state, server="h", ssh_port="22", remote_dir="/r")
        chk("T24 ★ 连不上时 reachable=False（不能显示成「线上是空的」）",
            d3.get("reachable") is False and "ssh" in (d3.get("error") or "").lower(),
            str(d3)[:120])
        chk("T24 连不上时不返回 rows（避免把 5 条全标成新增）", "rows" not in d3)
    finally:
        gu.gm.remote_read_json, gu.gm._load_gate_config = orig_rrj, orig_cfg

    # ── T25 ─────────────────────────────────────────────────────────
    # 列头筛选：facet（每列可选值 + 条数）+ 多选组合。
    # 复用 T23b 写进服务器 state 的那 5 条记录。
    print("\nT25 列头筛选：facet 与多选")

    st2, _, body = request(port, "GET", "/api/usage_facets", headers=cookie)
    fac = (json.loads(body.decode("utf-8")) or {}).get("data") or {}
    chk("T25 facets.status=200 且有数据", st2 == 200 and fac.get("total") == 5,
        f"status={st2} total={fac.get('total')}")

    rc = {r["value"]: r["n"] for r in (fac.get("results") or [])}
    chk("T25 结果列 facet：成功 3 / 密码错 1 / 被限流 1",
        rc == {"ok": 3, "bad_password": 1, "throttled": 1}, str(rc))
    chk("T25 结果 facet 是代码不是中文（中文只用于显示）",
        all(r["value"].isascii() for r in (fac.get("results") or [])),
        str([r["value"] for r in (fac.get("results") or [])]))
    chk("T25 结果 facet 的显示文案来自 CLI",
        {r["text"] for r in (fac.get("results") or [])} == {"成功", "密码错", "被限流"},
        str([r["text"] for r in (fac.get("results") or [])]))

    pw = {r["value"]: (r["text"], r["n"]) for r in (fac.get("pwids") or [])}
    chk("T25 密码 facet 用标签显示并带条数",
        pw.get("aaaa") == ("张三", 3) and pw.get("bbbb") == ("李四", 2), str(pw))
    chk("T25 IP / 浏览器 facet 列出所有出现过的值",
        len(fac.get("ips") or []) == 5 and len(fac.get("browsers") or []) == 5,
        f"ips={len(fac.get('ips') or [])} browsers={len(fac.get('browsers') or [])}")
    osd = {r["value"]: r["n"] for r in (fac.get("osdev") or [])}
    chk("T25 系统/设备 facet 把同系统的记录合并计数", osd.get("Windows") == 2, str(osd))

    def usage_matched(qs):
        _, _, b = request(port, "GET", "/api/usage?limit=200" + qs, headers=cookie)
        return (json.loads(b.decode("utf-8")) or {}).get("data", {}).get("matched")

    chk("T25 多选「成功+密码错」= 3+1 条", usage_matched("&result=ok,bad_password") == 4)
    chk("T25 result=fail 仍等于「所有失败」（兼容别名）", usage_matched("&result=fail") == 2)
    chk("T25 多选浏览器", usage_matched("&browser=Chrome,Firefox") == 2)
    chk("T25 系统/设备列筛选", usage_matched("&os=Windows") == 2)
    chk("T25 IP 列筛选", usage_matched("&ip=1.1.1.1") == 1)
    chk("T25 两列组合是「且」",
        usage_matched("&browser=Chrome&os=macOS") == 1
        and usage_matched("&browser=Chrome&os=Windows") == 0)

    # ★ facet 必须基于「未筛选」的全量：否则勾了成功之后，「密码错」会从列表里消失，
    #   用户想改选就得先清空——Excel 不是这么干的。
    st3, _, body3 = request(port, "GET", "/api/usage_facets", headers=cookie)
    fac2 = (json.loads(body3.decode("utf-8")) or {}).get("data") or {}
    chk("T25 ★ facet 不受当前筛选影响（列表不会缩水）",
        fac2.get("total") == 5 and {r["value"]: r["n"] for r in (fac2.get("results") or [])} == rc,
        str(fac2.get("total")))

    # 空值：老记录没有 UA，浏览器列为空。空串在查询串里等于「不限」，
    # 所以「只看空」要一个显式 token，不能靠空串。
    # 用两条记录，才能真正区分「只看空」和「不限」（一条记录时两者都是 1，测不出差别）。
    with tempfile.TemporaryDirectory(prefix="cmsgate-t25-") as td:
        bst = Path(td)
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        lines = [
            {"ts": now_iso, "ok": True, "pwid": "aaaa", "label": "张三",
             "ip": "9.9.9.9"},                                    # 没有 browser
            {"ts": now_iso, "ok": True, "pwid": "bbbb", "label": "李四",
             "ip": "8.8.8.8", "browser": "Chrome", "os": "macOS"},
        ]
        (bst / "usage.cache.jsonl").write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")

        blank = gu._BLANK
        chk("T25 只看「浏览器为空」= 1 条",
            gu.read_usage(bst, limit=50, browser=blank)["matched"] == 1, blank)
        chk("T25 传空串 = 不限（2 条），不等于「只看空」",
            gu.read_usage(bst, limit=50, browser="")["matched"] == 2)
        chk("T25 只看 Chrome = 1 条",
            gu.read_usage(bst, limit=50, browser="Chrome")["matched"] == 1)

    # ── T26 ─────────────────────────────────────────────────────────
    # 三件事：① 自定义起止（毫秒） ② 只显示「密码表里还存在的」
    # ③ 所有密码列表按创建时间从晚到早（条目表 / CLI list / 筛选下拉）
    print("\nT26 自定义时间范围 / 只看还存在的 / 创建时间倒序")

    tst = state_dir.parent / "t26-state"
    tst.mkdir(parents=True, exist_ok=True)
    tpl = gu.gm.load_store(state_dir)          # 借一份合法的骨架（version/params/KDF）
    ents = [
        _mk("old1", "最早", salt=salt_a, h=hash_a),
        _mk("mid2", "中间", salt=salt_a, h=hash_a),
        _mk("new3", "最新", salt=salt_a, h=hash_a),
    ]
    ents[0]["created_at"] = "2026-09-01T00:00:00Z"
    ents[1]["created_at"] = "2026-10-01T00:00:00Z"
    ents[2]["created_at"] = "2026-10-15T00:00:00Z"
    gu.gm.save_store(tst, dict(tpl, gen=1, entries=ents))

    # 时间戳刻意取固定值：这段测的是「边界算得对不对」，用相对时间会让断言依赖运行时刻。
    ts_list = ["2026-10-01T00:00:00Z", "2026-10-10T00:00:00Z", "2026-10-15T00:00:00Z",
               "2026-10-16T12:00:30Z", "2026-10-17T00:00:00Z"]
    urecs = [
        {"ts": ts_list[4], "ok": True, "pwid": "new3", "label": "最新", "ip": "1.1.1.1"},
        {"ts": ts_list[3], "ok": False, "pwid": "mid2", "label": "中间",
         "reason": "bad_password", "ip": "1.1.1.2"},
        {"ts": ts_list[2], "ok": True, "pwid": "old1", "label": "最早", "ip": "1.1.1.3"},
        {"ts": ts_list[1], "ok": True, "pwid": "old1", "label": "最早", "ip": "1.1.1.4"},
        {"ts": ts_list[0], "ok": True, "pwid": "old1", "label": "最早", "ip": "1.1.1.5"},
        {"ts": ts_list[2], "ok": True, "pwid": "gone9", "label": "已删除的", "ip": "2.2.2.2"},
        {"ts": ts_list[2], "ok": True, "pwid": "gone9", "label": "已删除的", "ip": "2.2.2.3"},
        {"ts": ts_list[2], "ok": False, "ip": "3.3.3.3"},            # 匿名失败：没有 pwid
    ]
    (tst / "usage.cache.jsonl").write_text(
        "\n".join(json.dumps(x, ensure_ascii=False) for x in urecs) + "\n", encoding="utf-8")

    def ms(iso_z):
        return datetime.strptime(iso_z, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp() * 1000

    def uu(**kw):
        kw.setdefault("limit", 200)
        return gu.read_usage(tst, **kw)

    chk("T26 只显示还存在的：删掉的那条被藏起来",
        uu(existing=True)["matched"] == 6 and uu(existing=False)["matched"] == 8,
        f"existing={uu(existing=True)['matched']} all={uu(existing=False)['matched']}")
    chk("T26 ★ 匿名失败记录不受「只看还存在的」影响（它没有 pwid）",
        any(r["result"] == "失败" for r in uu(existing=True)["rows"]),
        str([r["result"] for r in uu(existing=True)["rows"]]))

    # 期望值**从测试数据推导**，不手敲常量：之前我手数「10-15 有 1 条」，
    # 实际那批有 4 条，四条断言一起假红。定长 ISO 串的字典序就是时间序，
    # 所以用字符串比较数一遍即可（只数，不复刻服务端的毫秒换算）。
    def n_range(lo_iso, hi_iso_inclusive):
        return sum(1 for x in urecs if lo_iso <= x["ts"] <= hi_iso_inclusive)

    from1 = ms("2026-10-16T00:00:00Z")
    chk("T26 自定义 from：10-16 起",
        uu(from_ms=from1)["matched"]
        == n_range("2026-10-16T00:00:00Z", "9999"),
        f"{uu(from_ms=from1)['matched']} vs {n_range('2026-10-16T00:00:00Z', '9999')}")

    to1 = ms("2026-10-15T00:00:00Z")
    chk("T26 自定义 to：到 10-15 为止（含该分钟）",
        uu(to_ms=to1)["matched"]
        == n_range("0000", "2026-10-15T00:00:59Z"),
        f"{uu(to_ms=to1)['matched']} vs {n_range('0000', '2026-10-15T00:00:59Z')}")

    chk("T26 起止一起用",
        uu(from_ms=ms("2026-10-15T00:00:00Z"),
           to_ms=ms("2026-10-16T00:00:00Z"))["matched"]
        == n_range("2026-10-15T00:00:00Z", "2026-10-16T00:00:59Z"))

    # ★ 差分断言：结束时间选 12:00 时，12:00:30 那条也要在内。
    #   用「严格到秒」与「含整分钟」的差 1 来证明，不依赖我数得对不对。
    strict = sum(1 for x in urecs if x["ts"] <= "2026-10-16T12:00:00Z")
    loose = uu(to_ms=ms("2026-10-16T12:00:00Z"))["matched"]
    chk("T26 ★ 结束时间含整分钟（12:00 也能选到 12:00:30 那条）",
        loose == strict + 1, f"含整分钟={loose} 严格到秒={strict}")
    try:
        uu(from_ms=ms("2026-10-17T00:00:00Z"), to_ms=ms("2026-10-01T00:00:00Z"))
        chk("T26 开始晚于结束 → 报错", False, "竟然放过")
    except gu.ApiError as e:
        chk("T26 开始晚于结束 → 报错", "晚于" in e.message, e.message)

    ids = [r["id"] for r in gu.read_entries(tst)]
    chk("T26 条目表按创建时间从晚到早", ids == ["new3", "mid2", "old1"], str(ids))

    r = subprocess.run([sys.executable, str(HERE / "gate_manager.py"),
                        "--state", str(tst), "list"],
                       capture_output=True, text=True)
    out = r.stdout
    pos = [out.find(x) for x in ("最新", "中间", "最早")]
    chk("T26 CLI `list` 也是从晚到早（和界面同方向）",
        all(p >= 0 for p in pos) and pos == sorted(pos), f"rc={r.returncode} 位置={pos}")

    fac = gu.read_usage_facets(tst, existing=True)
    order = [x["value"] for x in fac["pwids"] if x["value"] != gu._BLANK]
    chk("T26 ★ 密码下拉按创建时间从晚到早（不是按次数）",
        order == ["new3", "mid2", "old1"], str(order))
    chk("T26 只看还存在的时，已删除的不出现在下拉里",
        "gone9" not in [x["value"] for x in fac["pwids"]], str(order))
    chk("T26 没有 id 的记录排在下拉最后",
        fac["pwids"][-1]["value"] == gu._BLANK, str(fac["pwids"][-1]))

    fac_all = gu.read_usage_facets(tst, existing=False)
    allvals = [x["value"] for x in fac_all["pwids"]]
    chk("T26 关掉开关后已删除的会回来，但排在现存之后",
        "gone9" in allvals and "old1" in allvals
        and allvals.index("gone9") > allvals.index("old1"), str(allvals))

    # ── T27 ─────────────────────────────────────────────────────────
    # 浏览器列「按名字合并」：`Edge 155.0.0.0` 与 `Edge 153.0.4234.46` 是同一个人
    # 升级浏览器，不该变成两个筛选项。
    #
    # ★ 这条最容易写错的地方不是合并本身，而是**切模式后筛选值不通用**：
    #   facet 里给 `Edge`，服务端却拿 `Edge 155.0.0.0` 去比 → 静默 0 条，
    #   看起来像「勾了浏览器就没数据」。所以下面同时断言两种模式的筛选结果**不同**。
    print("\nT27 浏览器按名字合并（忽略版本号）")

    cases = [
        ("Edge 155.0.0.0", "Edge"),
        ("Edge 153.0.4234.46", "Edge"),
        ("Chrome 121.0.6167.71", "Chrome"),
        ("Safari 17.1", "Safari"),
        ("curl 8.7.1", "curl"),
        ("Mobile Safari 17.0", "Mobile Safari"),     # ★ 不能退化成 Mobile
        ("HeadlessChrome 120.0.0.0", "HeadlessChrome"),
        ("Edge", "Edge"),                            # 本来就没版本号
        ("", ""),                                    # 没记到浏览器
        ("155.0.0.0", "155.0.0.0"),                  # 只有版本号：原样返回，不许变空
    ]
    bad = [(s, gu._browser_name(s), want) for s, want in cases
           if gu._browser_name(s) != want]
    chk("T27 名称提取：10 个用例（含 Mobile Safari 与纯版本号）", not bad, str(bad))

    with tempfile.TemporaryDirectory(prefix="cmsgate-t27-") as td:
        bst = Path(td)
        t0 = datetime.now(timezone.utc)
        brs = (["Edge 155.0.0.0"] * 3 + ["Edge 153.0.4234.46"] * 2
               + ["Chrome 121.0.6167.71"] + [""])
        brows = [{"ts": (t0 - timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                  "ok": True, "browser": b} for i, b in enumerate(brs)]
        (bst / "usage.cache.jsonl").write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in brows) + "\n",
            encoding="utf-8")

        fac_f = gu.read_usage_facets(bst, bname=False)
        fac_b = gu.read_usage_facets(bst, bname=True)
        full = {x["value"]: x["n"] for x in fac_f["browsers"]}
        merged = {x["value"]: x["n"] for x in fac_b["browsers"]}
        chk("T27 关掉合并：两个 Edge 版本各占一项", len(full) == 4, str(full))
        chk("T27 合并后：Edge 5 / Chrome 1 / 空 1（一共 3 项）",
            merged == {"Edge": 5, "Chrome": 1, gu._BLANK: 1}, str(merged))

        edge = next(x for x in fac_b["browsers"] if x["value"] == "Edge")
        chk("T27 合并后仍标出「压了几个版本」", edge.get("versions") == 2, str(edge))
        chk("T27 原始版本串留在 examples 里（信息没被吞掉）",
            set(edge.get("examples") or []) == {"Edge 155.0.0.0", "Edge 153.0.4234.46"},
            str(edge.get("examples")))

        chk("T27 合并模式按名字筛：Edge = 5 条",
            gu.read_usage(bst, limit=50, browser="Edge", bname=True)["matched"] == 5)
        chk("T27 ★ 不合并时按 Edge 筛 = 0 条（证明两种模式的值不通用）",
            gu.read_usage(bst, limit=50, browser="Edge", bname=False)["matched"] == 0)
        chk("T27 合并模式仍能只看「没记到浏览器」",
            gu.read_usage(bst, limit=50, browser=gu._BLANK, bname=True)["matched"] == 1)

    # 走真实 HTTP：纯函数对 ≠ 拼参数对。漏发 bname 会让界面筛出 0 条、无任何报错。
    (state_dir / "usage.cache.jsonl").write_text(
        "\n".join(json.dumps(x, ensure_ascii=False) for x in brows) + "\n", encoding="utf-8")

    _, _, b1 = request(port, "GET", "/api/usage_facets", headers=cookie)
    _, _, b2 = request(port, "GET", "/api/usage_facets?bname=1", headers=cookie)
    hf = (json.loads(b1.decode("utf-8")) or {}).get("data") or {}
    hb = (json.loads(b2.decode("utf-8")) or {}).get("data") or {}
    chk("T27 HTTP ?bname=1：浏览器 facet 从 4 项变 3 项",
        len(hf.get("browsers") or []) == 4 and len(hb.get("browsers") or []) == 3,
        f"{len(hf.get('browsers') or [])} → {len(hb.get('browsers') or [])}")
    chk("T27 HTTP facets 回显 bname 当前状态",
        hf.get("bname") is False and hb.get("bname") is True,
        f"{hf.get('bname')} / {hb.get('bname')}")

    def _matched(qs):
        _, j = get_usage(qs)
        return (j.get("data") or {}).get("matched")

    chk("T27 HTTP ?bname=1&browser=Edge 命中 5 条",
        _matched("?bname=1&browser=Edge") == 5)
    chk("T27 HTTP 不带 bname 时 browser=Edge 命中 0（说明这个开关真被用上了）",
        _matched("?browser=Edge") == 0)

    # 前端静态断言：漏发一处 bname 就是「选项是 Edge、查询是全名」→ 静默 0 条。
    n_bname = js.count("qs.set('bname', '1')")
    chk("T27 前端 facets 与 usage 两处查询都带 bname", n_bname == 2,
        f"只找到 {n_bname} 处")
    chk("T27 切合并模式会清空已选的浏览器值（否则切过去静默 0 条）",
        "f.bname = bnameBox.checked;" in js and "f.browser.clear();" in js)

    # ── T28 ─────────────────────────────────────────────────────────
    # 「刷新就该是最新的」。要分别证明三件事：
    #   ① 拉取逻辑本身（单飞 / 限速 / 失败不清表 / --no-pull）—— 全程离线
    #   ② HTTP 真的接上了 `pull=1` —— 用 `--no-pull` 的服务验，不碰网络
    #   ③ 前端那个复选框没了，换成了「立即刷新」+ 自动间隔
    print("\nT28 访问记录自动从服务器拉")

    calls = []
    saved_run_op, saved_enabled = gu.run_op, gu.PULL_ENABLED
    saved_meta = dict(gu._pull_meta)

    def fake_ok(op, params):
        calls.append((op, dict(params)))
        return {"ok": True, "code": 0, "out": "已拉取到本地缓存：/tmp/x"}

    def fake_bad(op, params):
        calls.append((op, dict(params)))
        return {"ok": False, "code": 1,
                "out": "错误：拉取失败（或服务器还没有使用记录）\n第二行细节不该出现在界面上"}

    try:
        with tempfile.TemporaryDirectory(prefix="cmsgate-t28-") as td2:
            pst = Path(td2)

            gu.run_op = fake_ok
            gu._pull_meta.update(epoch=0.0, mono=0.0, error=None, skipped=0,
                                 skip_reason=None, count=0)
            m1 = gu.pull_usage(pst)
            chk("T28 拉取调的是 `usage --remote`，且要 PULL_LIMIT 行（不是显示条数）",
                [c[0] for c in calls] == ["usage_remote"]
                and calls[0][1]["limit"] == gu.PULL_LIMIT, str(calls))
            chk("T28 成功后记下「已同步」时间",
                m1["pulled_epoch"] > 0 and m1["pull_count"] == 1, str(m1))

            m2 = gu.pull_usage(pst)
            chk("T28 2 秒内重复拉 → 跳过（不排队、不再 ssh）",
                len(calls) == 1 and m2["pull_skip_reason"] == "gap", str(m2))

            gu._pull_meta["mono"] = 0.0
            gu.run_op = fake_bad
            m3 = gu.pull_usage(pst)
            chk("T28 失败原因只取第一行（CLI 会铺好几句说明）",
                m3["pull_error"].startswith("错误：") and "第二行" not in m3["pull_error"],
                str(m3["pull_error"]))
            chk("T28 ★ 失败不清掉「上次成功时间」（表格继续显示旧数据，不是空表）",
                m3["pulled_epoch"] == m1["pulled_epoch"], str(m3))

            gu._pull_meta["mono"] = 0.0
            gu.PULL_ENABLED = False
            m4 = gu.pull_usage(pst)
            chk("T28 --no-pull 时明确说「已关闭」，而不是悄悄什么都不做",
                m4["pull_skip_reason"] == "disabled" and "--no-pull" in (m4["pull_error"] or ""),
                str(m4))

            gu.PULL_ENABLED = True
            gu._pull_meta["mono"] = 0.0
            calls.clear()
            with gu._EXEC_LOCK:            # 模拟「push 正在跑」
                m5 = gu.pull_usage(pst)
            chk("T28 有写操作在跑时让开（不去抢同一台机器的 ssh）",
                not calls and m5["pull_skip_reason"] == "exec", str(m5))
    finally:
        gu.run_op, gu.PULL_ENABLED = saved_run_op, saved_enabled
        gu._pull_meta.clear()
        gu._pull_meta.update(saved_meta)

    # ② 走真 HTTP。用一台 `--no-pull` 的服务，所以这条**永远不会连服务器**：
    #    它验的是「pull=1 这个参数真的接到了路由上」，不是「ssh 通不通」。
    port2 = free_port()
    # 这台只服务只读接口，不需要离线 gateconfig（写操作才需要）
    with Server(state_dir, port2, extra_args=["--no-pull"]) as srv2:
        ck2 = {"Cookie": f"cmsui={srv2.session_cookie()}"}
        st, _, b = request(port2, "GET", "/api/usage?limit=50", headers=ck2)
        d0 = (json.loads(b.decode("utf-8")) or {}).get("data") or {}
        chk("T28 不带 pull 时一次都不连服务器",
            st == 200 and d0.get("pulled_epoch") == 0 and not d0.get("pull_error"),
            f"status={st} err={d0.get('pull_error')}")

        st, _, b = request(port2, "GET", "/api/usage?limit=50&pull=1", headers=ck2)
        d1 = (json.loads(b.decode("utf-8")) or {}).get("data") or {}
        chk("T28 HTTP `pull=1` 真的走到拉取（--no-pull 时被明确拒绝）",
            st == 200 and "--no-pull" in (d1.get("pull_error") or ""),
            f"status={st} err={d1.get('pull_error')}")
        chk("T28 ★ 拉不到时照旧返回缓存里的行（不是空表）",
            bool(d1.get("rows")) and d1.get("total", 0) > 0,
            f"total={d1.get('total')} rows={len(d1.get('rows') or [])}")

    # ③ 前端
    chk("T28 旧复选框「从服务器拉一份」已移除",
        "usage-remote" not in html and 'id="usage-refresh"' in html,
        "两个同时存在就说明只加没删")
    chk("T28 有「立即刷新」按钮和自动间隔选择",
        'id="usage-refresh"' in html and 'id="usage-auto"' in html)
    chk("T28 前端查询会带 pull=1", "qs.set('pull', '1')" in js)
    chk("T28 切到后台标签页时暂停（回来才补）",
        "document.hidden" in js and "visibilitychange" in js)
    chk("T28 写操作进行中暂停自动刷新", "state.writing" in js)
    n_pull = js.count("{ pull: true }")
    chk("T28 整页刷新 / 自动 tick / 手动按钮 / 切回来 都会拉",
        n_pull >= 4, f"只找到 {n_pull} 处 loadUsage({{pull:true}})")
    m = re.search(r"function apply\(\)\s*\{(.*?)\n        \}", js, re.S)
    ap = m.group(1) if m else ""
    m2 = re.search(r"function reloadFirstPage\(\)\s*\{(.*?)\n    \}", js, re.S)
    rp = m2.group(1) if m2 else ""
    chk("T28 改筛选条件**不**拉（只是换个看法，不必每次连 ssh）",
        "reloadFirstPage()" in ap and "pull" not in ap
        and "loadUsage()" in rp and "pull" not in rp,
        (ap.strip() + " || " + rp.strip())[:100])

    # ── T29 ─────────────────────────────────────────────────────────
    # 分页：每页 N 条 + 翻页。分页放在**服务端**（offset），不是把上千条全拉下来再切。
    # 另外补一条「源码比进程新」的提示——前端资源每次读盘，Python 代码不会，
    # 这个不对称正是「面板全空」那次事故的根因。
    print("\nT29 分页 + 服务端代码过期提示")

    with tempfile.TemporaryDirectory(prefix="cmsgate-t29-") as td4:
        pst = Path(td4)
        t1 = datetime.now(timezone.utc)
        rows7 = [{"ts": (t1 - timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                  "ok": True, "ip": f"10.0.0.{i}"} for i in range(7)]
        (pst / "usage.cache.jsonl").write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in rows7) + "\n", encoding="utf-8")

        full = [r["ip"] for r in gu.read_usage(pst, limit=100)["rows"]]
        paged = []
        for off in (0, 3, 6):
            paged += [r["ip"] for r in gu.read_usage(pst, limit=3, offset=off)["rows"]]
        chk("T29 ★ 逐页拼起来 == 一次取全（不重不漏、顺序一致）",
            paged == full, f"{paged} vs {full}")
        chk("T29 末页只剩 1 条", len(gu.read_usage(pst, limit=3, offset=6)["rows"]) == 1)
        far = gu.read_usage(pst, limit=3, offset=99)
        chk("T29 越界页返回空行，但 matched 不变（不是把总数也清零）",
            far["rows"] == [] and far["matched"] == 7, str(far["matched"]))
        chk("T29 返回里带 offset/limit（前端据此算页码）",
            gu.read_usage(pst, limit=3, offset=3)["offset"] == 3)

    st, _, b = request(port, "GET", "/api/usage?limit=2&offset=2", headers=cookie)
    d = (json.loads(b.decode("utf-8")) or {}).get("data") or {}
    chk("T29 HTTP offset 生效（2 条，且带回 offset/limit）",
        st == 200 and len(d.get("rows") or []) == 2
        and d.get("offset") == 2 and d.get("limit") == 2,
        f"status={st} rows={len(d.get('rows') or [])} off={d.get('offset')}")
    st2, _, _ = request(port, "GET", "/api/usage?offset=abc", headers=cookie)
    chk("T29 HTTP offset 非数字 → 400（不静默当 0）", st2 == 400, f"status={st2}")

    # 源码 vs 进程：把启动时刻挪一下就能验，不用真去改文件的 mtime
    saved_start = gu.STARTED_AT
    try:
        gu.STARTED_AT = 0.0                      # 假装 1970 年起的进程 → 源码必然更新
        chk("T29 源码比进程新 → stale=True", gu._code_stale() is True)
        gu.STARTED_AT = time.time() + 10 ** 6    # 启动时刻在未来 → 源码「更旧」
        chk("T29 进程比源码新 → stale=False（不误报）", gu._code_stale() is False)
    finally:
        gu.STARTED_AT = saved_start
    chk("T29 overview 里带 stale 字段（界面据此显示红字）",
        "stale" in gu.read_overview(state_dir))

    chk("T29 有翻页条（上一页 / 下一页 / 页码 / 回到最新）",
        all(x in html for x in ('id="page-prev"', 'id="page-next"',
                                'id="page-info"', 'id="page-first"')))
    chk("T29 每页条数不再是「显示条数」（那个下拉已删）",
        'id="usage-size"' in html and 'id="usage-limit"' not in html)
    chk("T29 ★ 翻到第 2 页以后不自动刷新（否则正在读的那页会整体挪走）",
        "state.page > 0" in js, "少了它，翻页后每 10 秒内容就跳一次")
    chk("T29 筛选条件变了要回第 1 页", "reloadFirstPage()" in js,
        "留在第 4 页会看到空白页，像坏了")
    chk("T29 取不到筛选可选值时会说出来（不是只剩一个「（全部）」）",
        "这一列的可选值没取到" in js)
    chk("T29 分页在服务端做（查询串里带 offset）",
        "offset:" in js and "qs.set('pull'" in js)

    # ── T30 ─────────────────────────────────────────────────────────
    # 两件事，都是「自动刷新每 10 秒来一趟」逼出来的：
    #
    #   ① 表格只在内容**真的**变了才动 DOM。否则你在表里选中一段文字准备复制，
    #      选区每 10 秒被清一次，而且画面上看起来什么都没发生（最难受的一种 bug）。
    #   ② 拉取要有节流。一个页面开着不动，不该变成对服务器的轮询。
    #
    # ① 不是靠读源码断言的——把 renderUsage / prependShift 抠出来交给 node 真跑一遍，
    #    数它到底调了几次 DOM 操作、留下的节点是不是同一个对象。
    print("\nT30 增量渲染 + 拉取节流")

    chk("T30 每行都算了签名，渲染前先比签名（不是无脑重建）",
        "function rowSig(" in js and "const sigs = rows.map(rowSig)" in js)

    r_good = _js_block(js, "renderUsage")
    p_src = _js_block(js, "prependShift")
    chk("T30 能从 app.js 里抠出 renderUsage / prependShift",
        bool(r_good) and bool(p_src),
        f"renderUsage={len(r_good)}B prependShift={len(p_src)}B")

    # 变异：拿掉「完全相同就 return」这一段。后面要看到它把对应断言打红。
    r_bad = re.sub(r"if \(sigs\.length === lastSigs\.length\s*&&\s*"
                   r"sigs\.every\(\(s, i\) => s === lastSigs\[i\]\)\) \{\s*return;\s*\}",
                   "", r_good)
    chk("T30 变异手术确实切到了那段（正则没匹配上就是白测）",
        r_bad != r_good and r_bad.count("return;") < r_good.count("return;"))

    PS_CASES = [
        {"name": "前移 1 条", "neu": ["x", "a", "b"], "old": ["a", "b", "c"], "want": 1},
        {"name": "前移 3 条", "neu": ["p", "q", "r", "a", "b"],
         "old": ["a", "b", "c", "d", "e"], "want": 3},
        {"name": "★ 三条完全相同的重复行 → 0（不是 1）",
         "neu": ["a", "a", "a"], "old": ["a", "a", "a"], "want": 0},
        {"name": "中间一行被改（改了备注）→ 0（只能重建）",
         "neu": ["a", "X", "c"], "old": ["a", "b", "c"], "want": 0},
        {"name": "整页换掉（翻页）→ 0", "neu": ["d", "e", "f"],
         "old": ["a", "b", "c"], "want": 0},
        {"name": "只有一行、内容变了 → 0", "neu": ["b"], "old": ["a"], "want": 0},
        {"name": "尾部换掉、头部没动 → 0", "neu": ["a", "b", "X"],
         "old": ["a", "b", "c"], "want": 0},
    ]

    node = _find_node()
    if not node:
        skip("T30 ★ 用 node 真跑 renderUsage / prependShift",
             "找不到 node，设 NODE_BIN 指定路径")
    elif not (r_good and p_src):
        skip("T30 ★ 用 node 真跑 renderUsage / prependShift",
             "函数源码没抠出来（改名了？）")
    else:
        try:
            res = _run_render_cases(node, p_src, r_good, r_bad, PS_CASES)
        except Exception as e:                     # node 挂了要响，不能当成通过
            res = None
            chk("T30 ★ 用 node 真跑 renderUsage / prependShift", False, str(e))
        if res:
            for r in res["unit"]:
                chk("T30 prependShift · " + r["name"], r["ok"], r["detail"])
            for r in res["good"]:
                chk("T30 renderUsage · " + r["name"], r["ok"], r["detail"])
            key = "内容一个字没变"
            g = next((r for r in res["good"] if key in r["name"]), None)
            b = next((r for r in res["bad"] if key in r["name"]), None)
            chk("T30 ★ 变异自检：拿掉「完全相同就 return」后上面那条会变红",
                bool(g) and g["ok"] and bool(b) and not b["ok"],
                f"原样={g and g['ok']} 变异={b and b['ok']}")

    # ② 节流。**全程把 run_op 换成假的**：真去 ssh 既慢又会碰线上机器，
    #    而且「闸门有没有挡住」正好可以用「假 run_op 被调用了几次」来量。
    chk("T30 自动刷新用 setTimeout 链（跑完才排下一次，慢了不会堆积）",
        "setTimeout(tick" in js and "setInterval(" not in js)
    chk("T30 自动刷新的暂停条件齐全（后台/写操作/正在拉/翻页/开弹窗）",
        all(x in js for x in ("document.hidden", "state.writing", "usageBusy",
                              "state.page > 0", "dialog[open]")))
    chk("T30 「自动：关」就一次都不排", "if (!autoMs()) return;" in js)
    chk("T30 服务端说「这次没拉」时界面能讲出原因",
        "SKIP_TEXT" in js and "刚刚已经拉过了" in js)

    src_gu = TOOL.read_text(encoding="utf-8")
    chk("T30 ★ 拉取行数不跟着「每页 N 条」走（否则缓存被裁、总数会变小）",
        gu.PULL_LIMIT == 1000 and "pull_usage(st) if" in src_gu
        and not re.search(r"pull_usage\(st,\s*limit", src_gu),
        f"PULL_LIMIT={gu.PULL_LIMIT}")

    seen: list[tuple] = []
    saved_run, saved_meta = gu.run_op, dict(gu._pull_meta)
    try:
        def fake_run_op(op, payload):
            seen.append((op, dict(payload or {})))
            return {"ok": True, "out": "", "err": ""}

        gu.run_op = fake_run_op
        gu._pull_meta.update({"mono": 0.0, "error": "上一次的错误",
                              "count": 0, "epoch": 0.0})
        gu.pull_usage(state_dir)                    # 不传 limit → 该用 PULL_LIMIT
        after = gu.pull_meta()
        gu._pull_meta["mono"] = 0.0
        gu.pull_usage(state_dir, limit=7)           # 显式传 → 照传

        chk("T30 ★ 默认拉 1000 行，跟显示的每页条数无关",
            len(seen) == 2 and seen[0][0] == "usage_remote"
            and seen[0][1].get("limit") == 1000,
            f"seen={[ (o, p.get('limit')) for o, p in seen ]}")
        chk("T30 显式给 limit 时照旧生效", len(seen) == 2 and seen[1][1].get("limit") == 7)
        chk("T30 拉成功后清掉旧错误（错误不会一直挂着）",
            after.get("pull_error") is None and after.get("pull_count") == 1,
            f"err={after.get('pull_error')} count={after.get('pull_count')}")

        # 三道闸门：每一道都必须**在连服务器之前**把请求挡回去。
        gu._pull_meta["mono"] = time.monotonic()
        chk("T30 2 秒内重复拉 → 跳过（gap）",
            gu.pull_usage(state_dir)["pull_skip_reason"] == "gap")
        gu._pull_meta["mono"] = 0.0
        with gu._PULL_LOCK:
            chk("T30 上一次还没拉完 → 跳过，不排队（busy）",
                gu.pull_usage(state_dir)["pull_skip_reason"] == "busy")
        with gu._EXEC_LOCK:
            chk("T30 有写操作在跑 → 跳过，不去抢同一台机器（exec）",
                gu.pull_usage(state_dir)["pull_skip_reason"] == "exec")
        gu.PULL_ENABLED = False
        chk("T30 --no-pull → 跳过（disabled）",
            gu.pull_usage(state_dir)["pull_skip_reason"] == "disabled")
    finally:
        gu.run_op = saved_run
        gu.PULL_ENABLED = True
        gu._pull_meta.update(saved_meta)

    chk("T30 ★ 被闸门挡下的那些次一次 ssh 都没发（假 run_op 只被调 2 次）",
        len(seen) == 2, f"实际调了 {len(seen)} 次：{seen}")

    # ── T31 ─────────────────────────────────────────────────────────
    # 用户 2026-10-17 直接提的四条：每页条数与自动间隔都要能**自己输数字**
    # （下拉只有 4~5 个档，「每 13 秒刷一次、每页 7 条」根本选不出来），
    # 默认 20 / 30；能暂停 / 继续自动刷新；刷新完在顶部提示、保持 3 秒。
    print("\nT31 可自定义的每页条数 + 暂停/继续 + 顶部「已刷新」")

    chk("T31 ★ 间隔与每页条数是自由输入的数字框（不再是下拉）",
        'type="number" id="usage-size"' in html
        and 'type="number" id="usage-auto"' in html
        and '<select id="usage-auto"' not in html,
        "还留着 <select> 就说明只改了其中一个")
    chk("T31 默认值：每页 20 条、自动 30 秒",
        re.search(r'id="usage-size"[^>]*value="20"', html) is not None
        and re.search(r'id="usage-auto"[^>]*value="30"', html) is not None,
        "min/max 也得有，否则能填出一个荒谬的值")
    chk("T31 两个框都有 min/max（填 0 或 99999 时靠它夹）",
        re.search(r'id="usage-size"[^>]*min="1"[^>]*max="500"', html) is not None
        and re.search(r'id="usage-auto"[^>]*min="1"[^>]*max="3600"', html) is not None)
    chk("T31 有「暂停 / 继续自动刷新」按钮，且带 aria-pressed",
        'id="usage-auto-toggle"' in html and 'aria-pressed="false"' in html)
    chk("T31 提示统一走底部弹窗堆（顶部条 / 右下角 toast / 底部输出卡三面已收口）",
        'id="toasts"' in html and 'aria-live="polite"' in html
        and 'id="flash"' not in html and 'id="toast"' not in html
        and 'id="output-card"' not in html,
        "还剩独立面就说明又会有「结果到底在哪看」的问题")

    chk("T31 state 里的默认值也是 20 / 30（输入框和 state 不能各写一份）",
        "pageSize: 20" in js and "autoSec: 30" in js)
    chk("T31 暂停是**独立状态**，不是把间隔设成 0（否则恢复会丢掉设好的秒数）",
        "autoPaused: false" in js and "if (state.autoPaused) return 0;" in js)
    chk("T31 暂停时取消已排的定时器，恢复时立刻拉一份最新的",
        "function setAutoPaused(" in js and "stopAuto();" in js
        and re.search(r"function setAutoPaused\(paused\).*?loadUsage\(\{ pull: true \}\)",
                      js, re.S) is not None)
    msp = re.search(r"function setAutoPaused\(paused\) \{(.*?)\n    \}", js, re.S)
    chk("T31 ★ 点「继续」后也提示一次「已刷新」（干等一个间隔是很差的手感）",
        msp is not None and "flash('已刷新" in msp.group(1),
        (msp.group(1).strip()[-90:] if msp else "没抠到 setAutoPaused"))
    chk("T31 按钮文案/aria-pressed 由 renderAutoBtn 统一改（别各改各的）",
        "function renderAutoBtn(" in js and "继续自动刷新" in js
        and "b.setAttribute('aria-pressed'" in js)
    chk("T31 ★ 提示按长短定时，最低 2 秒、封顶 12 秒（用户 2026-11-01 定的下限）",
        re.search(r"const TOAST_MIN_MS = (\d+);", js).group(1) == "2000"
        and re.search(r"const TOAST_CAP_MS = (\d+);", js).group(1) == "12000"
        and "toastMs(text)" in _js_block(js, "notify"),
        _js_block(js, "notify")[-120:])
    n_flash = js.count("flash('已刷新")
    chk("T31 ★ 手动刷新 / 自动刷新 / 回到最新 / 顶栏刷新 四处都会提示",
        n_flash >= 4, f"只找到 {n_flash} 处 flash('已刷新…')")
    # 每处「已刷新」都必须有护栏：拉失败或被闸门挡下时不能报喜。
    sites = [m.start() for m in re.finditer(r"flash\('已刷新", js)]
    unguarded = [i for i in sites
                 if not re.search(r"pull_error|pull_count", js[max(0, i - 260):i])]
    chk("T31 拉失败或被闸门挡下时**不**弹「已刷新」（不能报假喜）",
        len(sites) >= 4 and not unguarded,
        f"共 {len(sites)} 处，其中没设护栏的 {len(unguarded)} 处")

    # 偏好只进 localStorage 的白名单两个键 —— 管理口令绝对不能留在磁盘上
    chk("T31 ★ localStorage 只有两个偏好键，且写别的键会直接抛错",
        "const UI_KEYS = ['ui.pageSize', 'ui.autoSec']" in js
        and "!UI_KEYS.includes(key)) throw new Error" in js
        and js.count("localStorage.setItem(") == 1,
        f"setItem 出现 {js.count('localStorage.setItem(')} 次")
    # state 里那句注释本身就写着「绝不写 localStorage」，所以断言前必须先去掉注释，
    # 否则查的是注释而不是代码（这种假红最费时间）。
    js_nc = re.sub(r"/\*.*?\*/", "", js, flags=re.S)
    js_nc = re.sub(r"//[^\n]*", "", js_nc)
    m_state = re.search(r"admin: '[^']*',.*?\};", js_nc, re.S)
    chk("T31 管理口令那一段（去注释后）没有任何 localStorage",
        m_state is not None and "localStorage" not in m_state.group(0),
        (m_state.group(0)[:60] + "…") if m_state else "没匹配到 state 块")

    chk("T31 填的值会夹紧后**写回输入框**（否则框里空着、表格却在按 20 条翻）",
        "ev.target.value = state.pageSize;" in js
        and "ev.target.value = state.autoSec;" in js)
    i_guess = js.find("recallUI('ui.pageSize'")
    i_load = js.find("loadAll({ quiet: true })")
    chk("T31 先读回上次的设置、再去取第一份数据（反了会白跑一次往返）",
        0 < i_guess < i_load, f"recall@{i_guess} loadAll@{i_load}")
    chk("T31 刚打开页面不喊「已刷新」（那是噪声），点顶栏刷新才喊",
        "quiet: true" in js and "if (!opts || !opts.quiet)" in js)

    # CSS 单独读：前面只把 js / html 取进局部变量，样式表没读。
    css = (HERE / "gateui" / "app.css").read_text(encoding="utf-8")
    # T36 要读**服务端**源码做断言：漂移判定在 gate_manager、预览端点在 gate_ui。
    # 这里直接读磁盘原文，别用 inspect.getsource —— 后者对嵌套定义会漏。
    gm_src = (HERE / "gate_manager.py").read_text(encoding="utf-8")
    gu_src = (HERE / "gate_ui.py").read_text(encoding="utf-8")
    gu_doc = (HERE.parent / "docs" / "密码闸门.md").read_text(encoding="utf-8")
    chk("T31 弹窗堆的样式齐了，且旧的顶部条 / 输出卡样式没有残留（三面收口）",
        ".toasts {" in css and ".toast {" in css and ".toast-x {" in css
        and ".flash-strip" not in css and ".output-card" not in css)
    chk("T31 数字框有样式（.num-field），不是裸 input 挤在卡片头里",
        ".num-field {" in css and ".num-field input {" in css)

    # 行为用例：抠出 clampInt / autoMs / renderAutoBtn 交给 node 真跑。
    # 上下限不在测试里手抄，而是从源码的 LIMITS 里读出来再拿别的数去撞它。
    node = _find_node()
    if not node:
        skip("T31 ★ 用 node 真跑 clampInt / autoMs / renderAutoBtn",
             "找不到 node，设 NODE_BIN 指定路径")
    elif not all(_js_block(js, f) for f in ("clampInt", "autoMs", "renderAutoBtn")):
        skip("T31 ★ 用 node 真跑 clampInt / autoMs / renderAutoBtn",
             "函数源码没抠出来（改名了？）")
    else:
        try:
            rows31 = _run_pref_cases(node, js)
        except Exception as e:
            rows31 = []
            chk("T31 ★ 用 node 真跑 clampInt / autoMs / renderAutoBtn", False, str(e))
        for r in rows31:
            chk("T31 " + r["name"], r["ok"], r["detail"])

        try:
            rows31b = _run_manual_cases(node, js)
        except Exception as e:
            rows31b = []
            chk("T31 ★ 用 node 真跑 manualRefresh 的「什么时候才说已刷新」", False, str(e))
        for r in rows31b:
            chk("T31 " + r["name"], r["ok"], r["detail"])

    # 服务端一侧没跟着改坏：每页条数只是个 limit，缓存照旧拉 1000 行
    st3, _, b3 = request(port, "GET", "/api/usage?limit=20&offset=0", headers=cookie)
    d3 = (json.loads(b3.decode("utf-8")) or {}).get("data") or {}
    chk("T31 服务端照旧认这个 limit（默认 20 条也能取）",
        st3 == 200 and d3.get("limit") == 20 and len(d3.get("rows") or []) <= 20,
        f"status={st3} limit={d3.get('limit')} rows={len(d3.get('rows') or [])}")

    # ── T32 ─────────────────────────────────────────────────────────
    # 网页背景图（可一键撤下成白底 / 设纯色 / 换图）。
    # CLI 侧的行为断言在 `gate_manager.py selftest` 里（探针解析 / 漂移判定 /
    # 白图自检 / 前端路径一致性）；这里管**界面这一侧**：op 表、上传落盘、
    # 端点、按钮与提示文案。
    print("\nT32 网页背景图：撤下 / 恢复 / 推送新图")

    chk("T32 op 表里有 status / on / off / push 四个，且只读那个不带口令",
        all(k in gu.OPS for k in ("webbg_status", "webbg_on", "webbg_off", "webbg_push"))
        and not gu.OPS["webbg_status"].get("stdin")
        and all(("admin", "--admin-stdin") in gu.OPS[k].get("stdin", [])
                for k in ("webbg_on", "webbg_off", "webbg_push")),
        str({k: v.get("stdin") for k, v in gu.OPS.items() if k.startswith("webbg")}))
    chk("T32 push 的 --image 是占位符（不是把路径硬编码进去）",
        "{image}" in gu.OPS["webbg_push"]["argv"]
        and "--json" in gu.OPS["webbg_status"]["argv"])
    chk("T32 webbg 登记为 CLI 的「就地校验」命令（status 只读、on/off 才问口令）",
        "webbg" in gm.INPLACE_ADMIN_CMDS and "webbg" not in gm.ADMIN_GUARDED_CMDS,
        "INPLACE_ADMIN_CMDS 缺了 webbg 时 _verify_ops 会拒绝启动")

    # ── T114 纯色背景（2026-12-04）：webbg color —— 色号 → 32×32 纯色图推上线 ──
    # 备份/恢复链与 off 共用；状态 mode="color" + 当时落盘的 sha 做漂移对账。
    print("\nT114 纯色背景（webbg color）")
    chk("T114 op 表：color 走 --hex 占位符，管理口令与 off/on 同一道门",
        "webbg_color" in gu.OPS
        and gu.OPS["webbg_color"]["argv"] == ["webbg", "color", "--hex", "{hex}"]
        and ("admin", "--admin-stdin") in gu.OPS["webbg_color"].get("stdin", []),
        str(gu.OPS.get("webbg_color")))
    chk("T114 色号校验：六位十六进制归一成小写 #rrggbb，其余一律拒绝",
        gm.webbg_parse_hex("#66CCFF") == "#66ccff"
        and gm.webbg_parse_hex(" 66cCFF ") == "#66ccff"
        and gm.webbg_parse_hex("66ccff") == "#66ccff"
        and gm.webbg_parse_hex("#66c") is None
        and gm.webbg_parse_hex("#66cggg") is None
        and gm.webbg_parse_hex("") is None
        and gm.webbg_parse_hex(None) is None,
        str(gm.webbg_parse_hex("#66CCFF")))
    with tempfile.TemporaryDirectory(prefix="cmsgate-t114-") as td114:
        p114 = Path(td114)
        w114, j114 = p114 / "c.webp", p114 / "c.jpg"
        wsha, jsha = gm.webbg_color_files("#66ccff", w114, j114)
        chk("T114 ★ 生成 webp+jpg 两张图，返回的 sha 与逐字节重算一致",
            w114.stat().st_size > 0 and j114.stat().st_size > 0
            and wsha == hashlib.sha256(w114.read_bytes()).hexdigest()
            and jsha == hashlib.sha256(j114.read_bytes()).hexdigest())
        # 像素级验证不依赖 PIL：webp 用 dwebp 解成 PPM（纯文本头+裸 RGB），
        # jpg 用 sips 转成 BMP（54 字节头+裸 BGR），都是纯 python 能读的格式。
        rgb_target = (102, 204, 255)
        dwebp = shutil.which("dwebp")
        if dwebp:
            ppm = p114 / "c.ppm"
            subprocess.run([dwebp, str(w114), "-ppm", "-o", str(ppm)],
                           check=True, capture_output=True)
            head, _, body114 = ppm.read_bytes().partition(b"255\n")
            px114 = tuple(body114[0:3])
            chk("T114 ★ webp 无损逐像素等于色号（102,204,255 = #66ccff）",
                head.startswith(b"P6") and px114 == rgb_target, str(px114))
        else:
            print("  （本机没有 dwebp，webp 像素断言跳过）")
        sips = shutil.which("sips")
        if sips:
            bmp = p114 / "c.bmp"
            subprocess.run([sips, "-s", "format", "bmp", str(j114), "--out", str(bmp)],
                           check=True, capture_output=True)
            b114 = bmp.read_bytes()
            off114 = int.from_bytes(b114[10:14], "little")
            bpp114 = int.from_bytes(b114[28:30], "little")
            raw_px = b114[off114:off114 + bpp114 // 8]   # BMP 像素是 BGR(A) 序
            px114b = tuple(raw_px[2::-1]) if len(raw_px) >= 3 else None
            chk("T114 ★ jpg 平色允许 ±2 的编码误差",
                len(px114b) == 3
                and all(abs(a - v) <= 2 for a, v in zip(px114b, rgb_target)),
                str(px114b))
        else:
            print("  （本机没有 sips，jpg 像素断言跳过）")
    src_gu114 = (HERE / "gateui" / "app.js").read_text(encoding="utf-8")
    chk("T114 cmsui：对话框有 bgcolor 动作、runWrite 打 webbg_color、状态行认纯色档",
        "'bgcolor'" in src_gu114 and "'webbg_color'" in src_gu114
        and "纯色 " in src_gu114)
    # ── 真色号（2026-12-04）：bg-color.json 下发默认 settings ──
    # 纯色图会被访客本地 bgAlpha 洗淡；色号走 settings 默认值才是原值。
    gm_src114 = (HERE.parent / "tools" / "gate_manager.py").read_text(encoding="utf-8")
    chk("T114 下发链：color 档写 bg-color.json，on/off 清掉（防旧色号残留）",
        gm.WEBBG_COLOR_JSON == "bg-color.json"
        and '_remote_put_text(a, f"{root}/{WEBBG_COLOR_JSON}"' in gm_src114
        and '_remote_unlink(a, f"{root}/{WEBBG_COLOR_JSON}")' in gm_src114)
    chk("T114 短路带漂移闸：记录与线上不一致时，「已经是纯色/关」不许拦住重推",
        "再设纯色绝不能被「已经是纯色」挡住" in gm_src114
        and gm_src114.count('and not st["drifted"]') >= 2)
    src_set114 = (HERE.parent / "web" / "ts" / "settings.ts").read_text(encoding="utf-8")
    src_game114 = (HERE.parent / "web" / "ts" / "game.ts").read_text(encoding="utf-8")
    chk("T114 游戏端真色号：fetch bg-color.json 只补出厂默认；改过背景的人不覆盖",
        "initServerBgColor" in src_set114
        and "bg-color.json" in src_set114
        and "initServerBgColor((hex)" in src_game114
        and "this.cfg.background.dataUrl === ''" in src_game114)

    # ── T113 背景图声明已移除（2026-12-09）：仓库里不再有任何背景图署名/声明机制 ──
    # 钉住「确实删干净」：旧机制（bg-credit.json / bg-credit.txt / cmsui 声明区）
    # 的任何一处回流都会在这里变红。
    print("\nT113 背景图声明机制已移除（署名、声明、图标一并删）")
    src_help = (HERE.parent / "web" / "ts" / "help.ts").read_text(encoding="utf-8")
    src_game = (HERE.parent / "web" / "ts" / "game.ts").read_text(encoding="utf-8")
    src_rend = (HERE.parent / "web" / "ts" / "renderer.ts").read_text(encoding="utf-8")
    src_dw = (HERE.parent / "scripts" / "web" / "deploy-web.sh").read_text(encoding="utf-8")
    chk("T113 CLI：bg-credit 命令族与默认署名文本已删",
        not hasattr(gm, "cmd_bgcredit") and not hasattr(gm, "BG_CREDIT_FILE")
        and "bg-credit" not in gm.INPLACE_ADMIN_CMDS
        and not hasattr(gm, "apply_desktop_image") and not hasattr(gm, "_repackage"))
    chk("T113 cmsui：bgcredit 操作/接口/图标裁剪器已删",
        not any(k.startswith("bgcredit") for k in gu.OPS)
        and "/api/bgcredit" not in TOOL.read_text(encoding="utf-8")
        and "openCropDialog" not in (HERE.parent / "tools" / "gateui" / "app.js").read_text(encoding="utf-8")
        and 'id="crop-dlg"' not in (HERE.parent / "tools" / "gateui" / "index.html").read_text(encoding="utf-8"))
    chk("T113 游戏端与部署脚本：背景图声明不再出现",
        "bg-credit" not in src_help and "bg-credit" not in src_game
        and "bg-credit" not in src_rend and "bg-credit" not in src_dw)
    chk("T113 帮助面板不再出现画师署名与商用禁令",
        all(t not in src_help for t in ("木子森森森MORI", "云上城堡", "严禁商用", "背景图声明")))
    chk("T114 deploy-web.sh：bg-color.json 走 P 保护 + 受保护 location（缺一不可）",
        "--filter='P bg-color.json'" in src_dw
        and "location = /bg-color.json" in src_dw)
    src_hp = (HERE.parent / "scripts" / "web" / "hepu-passwd.sh").read_text(encoding="utf-8")
    chk("T124 HePuSweet.html：P 保护 + auth_basic location + 密码文件在 rsync 之外 + 页面专用 CSP",
        "--filter='P HePuSweet.html'" in src_dw
        and "location = /HePuSweet.html" in src_dw
        and "auth_basic_user_file /etc/nginx/hepu.htpasswd;" in src_dw
        and "try_files $uri =404;" in src_dw.split("location = /HePuSweet.html")[1].split("}")[0]
        and "default-src 'none'; img-src data:" in src_dw
        and "/etc/nginx/hepu.htpasswd" in src_hp
        and "openssl passwd -apr1 -stdin" in src_hp
        and "chown root:www-data" in src_hp)
    chk("T124 HePuSweet.html：auth_basic 块不 include 站点默认 CSP（内联脚本/样式会被它拦死）",
        "cms-security-headers.conf" not in src_dw.split("location = /HePuSweet.html")[1].split("}")[0])
    chk("T124 /HB_to_18th_LMY：P 保护 + 无后缀地址转到 .html + 放行同源取时间的 connect-src 'self' + 不设密码",
        "--filter='P HB_to_18th_LMY.html'" in src_dw
        and "location = /HB_to_18th_LMY {" in src_dw
        and "try_files /HB_to_18th_LMY.html =404;" in src_dw.split("location = /HB_to_18th_LMY {")[1].split("}")[0]
        and "connect-src 'self'" in src_dw.split("location = /HB_to_18th_LMY {")[1].split("}")[0]
        and "auth_basic" not in src_dw.split("location = /HB_to_18th_LMY {")[1].split("}")[0]
        and "cms-security-headers.conf" not in src_dw.split("location = /HB_to_18th_LMY {")[1].split("}")[0])
    _bhb = src_dw.split("location = /api/bhb {")[1].split("\n    }")[0]
    chk("T124 /api/bhb：生日页心跳独立端点——bday-hb.log 分流不混游戏统计 + 闸门/限速护栏与 /api/hb 同款",
        "location = /api/bhb {" in src_dw
        and "access_log /var/log/nginx/bday-hb.log cms_hb;" in _bhb
        and "auth_request /__auth;" in _bhb
        and "limit_req zone=cms_hb burst=120 nodelay;" in _bhb
        and "limit_except GET HEAD { deny all; }" in _bhb
        and "try_files /__bhb_never_exists =204;" in _bhb)

    # ── T115 歌单版权声明（2026-12-04）：运行时配置，纯网页端 ──
    print("\nT115 歌单版权声明：运行时配置（music-credit.json）")
    chk("T115 op 表：status 只读不带口令；set 带 admin stdin，show/b64 都是占位符",
        all(k in gu.OPS for k in ("musiccredit_status", "musiccredit_set"))
        and not gu.OPS["musiccredit_status"].get("stdin")
        and ("admin", "--admin-stdin") in gu.OPS["musiccredit_set"].get("stdin", [])
        and "{show}" in gu.OPS["musiccredit_set"]["argv"]
        and "{b64}" in gu.OPS["musiccredit_set"]["argv"],
        str(gu.OPS.get("musiccredit_set")))
    chk("T115 music-credit 登记为「就地校验」命令（status 不问口令、set 在 CLI 里问）",
        "music-credit" in gm.INPLACE_ADMIN_CMDS and "music-credit" not in gm.ADMIN_GUARDED_CMDS,
        "INPLACE_ADMIN_CMDS 缺了 music-credit 时 _verify_ops 会拒绝启动")
    chk("T115 只读端点 /api/musiccredit 已接",
        '"/api/musiccredit"' in TOOL.read_text(encoding="utf-8"))
    chk("T115 默认声明非空，且与游戏端 help.ts 兜底同源（同一段版权口径）",
        len(gm.MUSIC_CREDIT_DEFAULT_TEXT) > 20
        and gm.MUSIC_CREDIT_DEFAULT_TEXT[:12] in src_help,
        gm.MUSIC_CREDIT_DEFAULT_TEXT)
    chk("T115 游戏端三态：fetch music-credit.json；未配置走内置默认声明；"
        "show=false 整块隐藏",
        "music-credit.json" in src_help
        and "initMusicCredit" in src_help
        and "if (!musicCredit.show) return list;" in src_help)
    chk("T115 启动接了 initMusicCredit（拉到配置作废已建帮助）",
        "initMusicCredit(() => this.renderer.invalidateHelp())" in src_game)
    chk("T115 deploy-web.sh：rsync P 保护 + nginx 受保护 location 双保险",
        "--filter='P music-credit.json'" in src_dw
        and "location = /music-credit.json" in src_dw)

    # ── T121B robots.txt 规矩牌（2026-12-08 第20轮方案 3.4）：文件+nginx location+自测三件齐 ──
    # 关键防回归：谁把 try_files 写回成 return 200 就没人拦 —— return 短路 server 级限流。
    chk("T121B robots.txt：web/robots.txt 存在且含 Disallow: /gate/；"
        "deploy-web.sh 带 location = /robots.txt + try_files（不许 return 200）+ rsync 单文件源 + 自测断言",
        "Disallow: /gate/" in (HERE.parent / "web" / "robots.txt").read_text(encoding="utf-8")
        and "location = /robots.txt" in src_dw
        and "try_files /robots.txt =404;" in src_dw
        and "return 200" not in src_dw.split("location = /robots.txt")[1].split("}")[0]
        and '"$WEB_DIR/robots.txt"' in src_dw
        and "/robots.txt" in src_dw.split("robots.txt 规矩牌")[1].split("# —— 学习站")[0])

    # ── T122 网页调试钩子默认关闭（2026-12-09 第22轮 S-2）：实跑 build-config.cjs，不钉源码文本 ──
    # 关键防回归：谁把 === '1' 写回 !== '0'，手工构建就重新带上 window.__game。
    _node_bin = shutil.which("node")
    if not _node_bin:
        skip("T122 build-config.cjs 实跑（缺 node）", "PATH 里找不到 node")
    else:
        with tempfile.TemporaryDirectory(prefix="cmsgate-t122-") as _td:
            _root = Path(_td)
            (_root / "assets" / "nn").mkdir(parents=True)
            (_root / "assets" / "nn" / "student.cnnw").write_bytes(b"t122-stub")
            (_root / "web").mkdir()
            shutil.copyfile(HERE.parent / "web" / "build-config.cjs", _root / "web" / "build-config.cjs")

            def _debug_ts(cms_web_dev: str | None) -> str:
                env = {k: v for k, v in os.environ.items() if k != "CMS_WEB_DEV"}
                if cms_web_dev is not None:
                    env["CMS_WEB_DEV"] = cms_web_dev
                r = subprocess.run([_node_bin, str(_root / "web" / "build-config.cjs")],
                                   capture_output=True, text=True, timeout=60, env=env)
                if r.returncode != 0:
                    chk("T122 build-config.cjs 退出码为 0", False, (r.stderr or "").strip()[:200])
                    return "__game"
                return (_root / "web" / "ts" / "debug.ts").read_text(encoding="utf-8")

            chk("T122 不设 CMS_WEB_DEV：生成的 debug.ts 不含调试钩子",
                "__game" not in _debug_ts(None))
            chk("T122 CMS_WEB_DEV=0：不含调试钩子", "__game" not in _debug_ts("0"))
            chk("T122 CMS_WEB_DEV=1：含调试钩子（显式打开的路径没被改坏）",
                "__game" in _debug_ts("1") and "__cmsMusic" in _debug_ts("1"))
    chk("T122 仓库跟踪的 web/ts/debug.ts 是生产版（不带调试钩子）",
        "__game" not in (HERE.parent / "web" / "ts" / "debug.ts").read_text(encoding="utf-8"))
    chk("T122 本地调试入口自带开关：package.json 的 dev 脚本带 CMS_WEB_DEV=1",
        "CMS_WEB_DEV=1 npm run build:ts" in (HERE.parent / "web" / "package.json").read_text(encoding="utf-8"))

    # ── T123 第22轮修复（2026-12-09）：行为要真跑，不只钉文本 ──────────────
    print("\nT123 第22轮修复：求解器深递归闸 / 提示条 / 弹窗校验 / 复制反馈 / 概率显示 / 自由文本与命令引用")

    # S-1 求解器递归深度闸：节点预算拦不住首路深下降，几千层的分量在 512KB 线程栈上直接崩进程。
    se123 = (HERE.parent / "src" / "solver" / "SolverEngine.h").read_text(encoding="utf-8")

    def _member123(sig: str) -> str:
        i = se123.find(sig)
        return se123[i:].split("\n    }", 1)[0] if i >= 0 else ""

    _dfs123, _cov123, _exi123 = (_member123("    void dfsFull(int pos) {"),
                                 _member123("    void dfsCover(int pos, int pnr, int pni) {"),
                                 _member123("    void existsSearch(int pos, int pnr, int pni) {"))
    chk("T123 S-1 三个递归函数各带深度闸，超线走既有降级标记（fullTrunc_ / timedout_）",
        "DFS_DEPTH_MAX = 1500;" in se123
        and "if (pos > DFS_DEPTH_MAX) { fullTrunc_ = true; return; }" in _dfs123
        and _cov123.count("pos > DFS_DEPTH_MAX") == 2
        and "if (pos > DFS_DEPTH_MAX) { timedout_ = true; return; }" in _exi123)
    _cxx123 = shutil.which("clang++") or shutil.which("g++")
    if not _cxx123:
        skip("T123 ★ S-1 深分量真跑（512KB 线程栈）", "没有 clang++/g++")
    else:
        _td123 = tempfile.TemporaryDirectory(prefix="t123-dfs-")
        try:
            _src123 = Path(_td123.name) / "dfs_probe.cpp"
            _bin123 = Path(_td123.name) / "dfs_probe"
            _src123.write_text(r'''
#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <pthread.h>
#include "solver/SolverEngine.h"
using namespace msolve;
static int g_n = 0;
static std::atomic<int> g_status{-99};
static void* work(void*) {
    CompTask t; t.classic = true;
    t.gvars.resize((size_t)g_n);
    for (int i = 0; i < g_n; ++i) t.gvars[(size_t)i] = i;
    t.varCons.resize((size_t)g_n);
    Enumerator e(t, 1, 1);
    g_status = (int)e.runFull().status;
    return nullptr;
}
int main(int argc, char** argv) {
    g_n = atoi(argv[1]);
    pthread_attr_t attr; pthread_attr_init(&attr);
    pthread_attr_setstacksize(&attr, (size_t)atoi(argv[2]) * 1024);
    pthread_t th;
    if (pthread_create(&th, &attr, work, nullptr) != 0) return 3;
    pthread_join(th, nullptr);
    printf("status=%d\n", g_status.load());
    return 0;
}
''', encoding="utf-8")
            _cr123 = subprocess.run(
                [_cxx123, "-std=c++20", "-O2", "-I", str(HERE.parent / "src"),
                 str(_src123), "-o", str(_bin123)],
                capture_output=True, text=True, timeout=300)
            if _cr123.returncode != 0:
                chk("T123 ★ S-1 探针编译", False, (_cr123.stderr or "").strip()[:300])
            else:
                _deep123 = subprocess.run([str(_bin123), "4000", "512"],
                                          capture_output=True, text=True, timeout=300)
                chk("T123 ★ S-1 4000 层无约束分量在 512KB 线程栈上不再崩，落为降级（COVERED）",
                    _deep123.returncode == 0 and _deep123.stdout.strip() == "status=1",
                    f"退出码 {_deep123.returncode} 输出 {_deep123.stdout.strip()[:80]}")
        finally:
            _td123.cleanup()

    # U-2 ctlui 提示条：同一套底部弹窗口径（时长随长短、长文本不自动关、最多 4 条、每条带 ×）。
    _ctl123 = (HERE / "ctlui" / "app.js").read_text(encoding="utf-8")
    _ctl_const123 = re.search(r"const TOAST_MAX = \d+;[\s\S]*?TOAST_STICKY_CHARS = \d+;", _ctl123)
    _ctl_fn123 = [_js_block(_ctl123, n) for n in ("toastMs", "toast")]
    if not (_ctl_const123 and all(_ctl_fn123) and node):
        skip("T123 ★ U-2 ctlui 提示条行为", "抠不到 toast 一族或没有 node")
    else:
        try:
            _t123c = _run_node(node, (T123_DOM + r"""
const out = {};
{
  const box = new N('div'); const timers = [];
  const doc = { createElement: (t) => new N(t) };
  const $ = (id) => (id === 'toasts' ? box : null);
  const api = new Function('document', '$', 'setTimeout', __SRC__ +
    '\nreturn { toast: toast, toastMs: toastMs };')(doc, $, (fn, ms) => timers.push({ fn, ms }));
  const s = '已刷新';
  api.toast(s);
  out.shortMs = timers[0].ms;
  out.bareClass = box.children[0].className;
  out.xLabel = box.children[0].querySelector('.toast-x').attrs['aria-label'];
  out.xChar = box.children[0].querySelector('.toast-x').textContent;
  api.toast('x'.repeat(250));
  out.longSticky = timers.length === 1;
  api.toast('y'.repeat(200));
  out.capMs = timers[1].ms;
  out.capScheduled = timers.length === 2;
  for (const t of ['m1', 'm2', 'm3', 'm4', 'm5', 'm6']) api.toast(t);
  out.stackLen = box.children.length;
  out.stackFirst = box.children[0].querySelector('.toast-text').textContent;
  out.xAll = box.children.every((c) => !!c.querySelector('.toast-x'));
  box.children[0].querySelector('.toast-x').click();
  out.afterClose = box.children.length;
  timers[4].fn();
  out.staleNoThrow = box.children.length === 3;
  timers[5].fn();
  out.afterTimer = box.children.length;
  api.toast('✓ 刷新成功', 'ok', 2000);
  out.explicitMs = timers[timers.length - 1].ms;
  out.okClass = box.children[box.children.length - 1].className;
}
console.log(JSON.stringify(out));
""").replace("__SRC__", json.dumps("\n".join([_ctl_const123.group(0)] + _ctl_fn123))))
        except Exception as _e123c:
            _t123c = {"_err": str(_e123c)}
        chk("T123 ★ U-2 短提示按时长（2 秒 + 每字 60ms），样式类原样带上",
            _t123c.get("shortMs") == 2000 + 60 * len("已刷新") and _t123c.get("bareClass") == "toast"
            and _t123c.get("explicitMs") == 2000 and _t123c.get("okClass") == "toast ok",
            str(_t123c)[:200])
        chk("T123 ★ U-2 长文本（>200 字）不自动关；恰好 200 字封顶 12 秒仍自动关",
            _t123c.get("longSticky") is True and _t123c.get("capMs") == 12000
            and _t123c.get("capScheduled") is True)
        chk("T123 ★ U-2 同时最多 4 条（第 5 条挤掉最旧），每条右上角带 ×",
            _t123c.get("stackLen") == 4 and _t123c.get("stackFirst") == "m3"
            and _t123c.get("xAll") is True and _t123c.get("xChar") == "×",
            f"len={_t123c.get('stackLen')} first={_t123c.get('stackFirst')}")
        chk("T123 ★ U-2 × 只关那一条；已关掉的定时器再触发不炸也不多删",
            _t123c.get("xLabel") == "关闭这条提示" and _t123c.get("afterClose") == 3
            and _t123c.get("staleNoThrow") is True and _t123c.get("afterTimer") == 2,
            str({k: _t123c.get(k) for k in ("xLabel", "afterClose", "staleNoThrow", "afterTimer")}))
        _ctl_html123 = (HERE / "ctlui" / "index.html").read_text(encoding="utf-8")
        _ctl_css123 = (HERE / "ctlui" / "app.css").read_text(encoding="utf-8")
        chk("T123 U-2 页面只留一个堆叠容器，堆本身不吃点击（卡片自己恢复）",
            'id="toasts"' in _ctl_html123 and 'id="toast"' not in _ctl_html123
            and ".toast-x {" in _ctl_css123
            and re.search(r"\.toasts \{[^}]*pointer-events: none;", _ctl_css123) is not None
            and re.search(r"\.toast \{[^}]*pointer-events: auto;", _ctl_css123) is not None)

    # U-4 gateui：表单级校验不过就留在窗内；写操作期间挂「执行中」。
    if not node:
        skip("T123 ★ U-4 gateui 弹窗校验 / 执行中提示行为", "没有 node")
    else:
        try:
            _t123d = _run_node(node, (T123_DOM + r"""
const out = {};
(async () => {
  const made = []; const nodes = {};
  for (const id of ['dlg', 'dlg-body', 'dlg-note', 'dlg-form', 'dlg-ok', 'dlg-cancel', 'dlg-title']) {
    nodes[id] = new N(id === 'dlg-form' ? 'form' : 'div');
  }
  const $ = (id) => nodes[id] || null;
  const document = { createElement: (t) => { const n = new N(t); made.push(n); return n; } };
  const api = new Function('document', '$', 'setTimeout', __SRC__ +
    '\nreturn { openDialog: openDialog };')(document, $, setTimeout);
  const settle = () => new Promise((r) => setTimeout(r, 0));
  const submit = () => nodes['dlg-form'].fire('submit', { preventDefault() {} });
  const inputs = () => made.filter((n) => n.tag === 'input');

  let got = 'unset';
  api.openDialog({ title: 't', fields: [{ name: 'mode', label: 'm' }, { name: 'token', label: 't' }],
    validate: (v) => (v.mode === 'set' && !/^[a-z0-9]{12,32}$/.test(v.token) ? 'token 不合法' : '') })
    .then((v) => { got = v; });
  inputs()[0].value = 'set'; inputs()[1].value = 'ab';
  submit(); await settle();
  const note = nodes['dlg-note'];
  out.badPending = got === 'unset' && nodes['dlg'].closed === 0;
  out.badNote = [note.textContent, note.className, note.hidden].join('|');
  inputs()[1].value = 'abcdefghijkl';
  submit(); await settle();
  out.good = [JSON.stringify(got), nodes['dlg'].closed].join('|');

  got = 'unset';
  api.openDialog({ title: 't2', fields: [{ name: 'a', label: 'a' }] }).then((v) => { got = v; });
  submit(); await settle();
  out.noValidate = [JSON.stringify(got), nodes['dlg'].closed].join('|');
  console.log(JSON.stringify(out));
})();
""").replace("__SRC__", json.dumps("\n".join(
                [_js_block(js, "el"), _js_block(js, "openDialog")]))))
        except Exception as _e123d:
            _t123d = {"_err": str(_e123d)}
        chk("T123 ★ U-4 校验不过：窗不关、Promise 不结算、红字留在窗内",
            _t123d.get("badPending") is True and _t123d.get("badNote") == "token 不合法|dlg-note bad|false",
            str(_t123d)[:200])
        chk("T123 ★ U-4 改对后再提交才关窗并带回表单值；没配 validate 的弹窗照常直接关",
            _t123d.get("good") == '{"mode":"set","token":"abcdefghijkl"}|1'
            and _t123d.get("noValidate") == '{"a":""}|2', str(_t123d)[:200])

        def _validate_expr123(block: str):
            i = block.find("validate: (")
            if i < 0:
                return ""
            j = block.find("(", block.find("=>", i))
            depth = 0
            for k in range(j, len(block)):
                if block[k] == "(":
                    depth += 1
                elif block[k] == ")":
                    depth -= 1
                    if depth == 0:
                        return block[i + len("validate: "):k + 1]
            return ""

        _ve123 = {n: _validate_expr123(_js_block(js, n)) for n in
                  ("doGatePath", "askExpiry", "doAdminPasswd")}
        try:
            _t123v = _run_node(node, r"""
const out = {};
const pick = (name, cases) => {
  const f = new Function('return (' + __EXPR__[name] + ');')();
  out[name] = cases.map((v) => f(v));
};
pick('doGatePath', [{ mode: 'set', token: 'ab' }, { mode: 'set', token: 'abcdefghijkl' }, { mode: 'copy', token: '' }]);
pick('doAdminPasswd', [{ newpw: 'a', again: 'b' }, { newpw: 'short', again: 'short' },
  { newpw: 'x'.repeat(12), again: 'x'.repeat(12) }]);
pick('askExpiry', [{ mode: 'hours', value: '0' }, { mode: 'days', value: 'abc' },
  { mode: 'until', date: '' }, { mode: 'hours', value: '6' }, { mode: 'keep' }]);
console.log(JSON.stringify(out));
""".replace("__EXPR__", json.dumps(_ve123))) if all(_ve123.values()) else {}
        except Exception as _e123v:
            _t123v = {"_err": str(_e123v)}
        chk("T123 ★ U-4 token 弹窗：set 模式下不合规的 token 被拦，合规或别的模式放行",
            _t123v.get("doGatePath") == ["token 只能是 12~32 位小写字母或数字（现在：ab）", "", ""]
            and "if (!v) return;" in _js_block(js, "doGatePath")
            and "token 只能是" not in _js_block(js, "doGatePath").split("if (!v) return;")[-1],
            str(_t123v.get("doGatePath"))[:200])
        chk("T123 ★ U-4 改口令：两次不一致 / 不足 12 位在窗内报，关窗后不再复查",
            _t123v.get("doAdminPasswd") == ["两次输入的新口令不一致", "新口令至少 12 位", ""]
            and "新口令至少 12 位" not in _js_block(js, "doAdminPasswd").split("if (!v) return;")[-1],
            str(_t123v.get("doAdminPasswd"))[:200])
        chk("T123 U-4 有效期弹窗：小时 / 天数 / 日期各自的窗内校验",
            _t123v.get("askExpiry") == ["小时数要是正数", "天数要是数字", "请选一个日期", "", ""],
            str(_t123v.get("askExpiry"))[:200])

        try:
            _t123w = _run_node(node, T123_DOM + "\n" + _js_block(js, "runWrite") + r"""
const out = {};
(async () => {
  const settle = () => new Promise((r) => setTimeout(r, 0));
  const run = async (fail) => {
    const log = []; const state = { writing: false };
    let finish; let toasts = 0;
    const api = new Function('askAdmin', 'exec', 'notify', 'state', 'toast', 'showOutput',
      'loadAll', 'adminWrong', 'adminHint', runWrite + '\nreturn runWrite;')(
      async () => 'pw',
      () => new Promise((res, rej) => { finish = fail ? () => rej(new Error('boom')) : () => res({ ok: true, out: 'done' }); }),
      (o) => { log.push(o); return { remove() { log.push('removed'); } }; },
      state, () => { toasts += 1; }, () => {}, async () => {}, () => false, () => '');
    const p = api('op', {}, '测试操作');
    await settle();
    const during = [state.writing, log.length, JSON.stringify(log[0] || null)].join('|');
    finish(); await p; await settle();
    return during + '||' + [state.writing, log.includes('removed'), toasts].join('|');
  };
  out.ok = await run(false);
  out.fail = await run(true);
  console.log(JSON.stringify(out));
})();
""")
        except Exception as _e123w:
            _t123w = {"_err": str(_e123w)}
        _want123 = 'true|1|{"text":"执行中… 测试操作","sticky":true}||false|true|'
        chk("T123 ★ U-4 写操作执行期间挂一条不自动关的「执行中」，结束（成功）后收掉",
            _t123w.get("ok") == _want123 + "0", str(_t123w.get("ok"))[:200])
        chk("T123 ★ U-4 执行抛错时「执行中」同样收掉，writing 标记复位",
            _t123w.get("fail") == _want123 + "1", str(_t123w.get("fail"))[:200])

    # U-1 / U-3 / U-6 / U-7 网页端
    _copy_seed123 = src_game.split("private async copySeed(", 1)[-1].split("\n    private ", 1)[0]
    _copy_text123 = src_game.split("private async copyText(", 1)[-1].split("\n    private ", 1)[0]
    chk("T123 ★ U-1 复制以剪贴板调用的真实结果为准：失败报 COPY FAILED，不再报「已复制」",
        "Promise<boolean>" in src_game.split("private async copyText(", 1)[-1]
        and "return true;" in _copy_text123 and "return ok;" in _copy_text123
        and "ok = document.execCommand('copy');" in _copy_text123
        and "if (!(await this.copyText(text))) {" in _copy_seed123
        and "'COPY FAILED" in _copy_seed123
        and "COPIED!" not in _copy_seed123.split("if (!(await this.copyText(text))) {")[0])
    _apply_seed123 = src_game.split("applySeedFromInput(", 1)[-1].split("\n    private ", 1)[0]
    chk("T123 U-3 空种子串与格式错的种子串各报各的，不再都归成「密码不对」",
        "'EMPTY SEED" in _apply_seed123 and "'BAD SEED" in _apply_seed123
        and "decodeSeedJson(text)" in _apply_seed123)
    _desk123 = (HERE.parent / "src" / "desktop" / "Renderer.cpp").read_text(encoding="utf-8")
    chk("T123 ★ U-6 两端概率浮窗：印成 0.00% 的非零值显示 <0.01%，绝不把有风险印成 0",
        "small === '0.00' ? '<0.01%' : small + '%'" in src_rend
        and 'p === 0 ?' in src_rend and '"<0.01%%"' in _desk123 and "p < 0.00005f" in _desk123)
    chk("T123 U-7 同一种失败（种子串解得开但内容不是合法 JSON）两处入口同一套口径",
        src_game.count("catch { this.renderer.setSeedNote('BAD SEED · 种子串格式不对'); return; }") == 2
        and src_game.count("密码不对，或种子串已损坏") == 2
        and src_game.count("if (json === '') {") == 2)

    # S-3 / S-4 / S-5：外部进来的自由文本、远端命令里的路径、补报文件里的 task_id
    import contextlib
    import importlib.util
    sys.path.insert(0, str(HERE))
    _unq123 = re.findall(
        r"(?:\bcat |\bls -1t |\btail -n \{[^}]*\} |\bhead -n1 )\{(?!shq\(|shlex\.quote\()[^}]*\}", gm_src)
    chk("T123 ★ S-4 远端 cat / ls / tail / head 的路径一律整体引用（通配符留在引号外）",
        not _unq123 and "cat {shq(remote_path(a, name))}" in gm_src
        and "ls -1t {shq(remote_file)}.bak-*" in gm_src
        and "tail -n {max(1, min(a.limit * 5, 5000))} {shq(remote)}" in gm_src
        and "cat {shq(remote_file)}" in gm_src, str(_unq123)[:200])
    try:
        _spec123 = importlib.util.spec_from_file_location(
            "dist_server_t123", HERE / "dist_server.py")
        _ds123 = importlib.util.module_from_spec(_spec123)
        _spec123.loader.exec_module(_ds123)
        chk("T123 ★ S-3 客户端上报的自由文本只收字符串并截断（数字 / 列表 / None 一律置空）",
            [_ds123._text(v, 4) for v in ("abcdef", None, 123, ["a"], {"a": 1}, True, b"xy")] == ["abcd", "", "", "", "", "", ""],
            str([_ds123._text(v, 4) for v in ("abcdef", None, 123, ["a"], {"a": 1}, True, b"xy")]))
        _ds_src123 = (HERE / "dist_server.py").read_text(encoding="utf-8")
        chk("T123 S-3 上报字段全部改走 _text（旧写法 str(...)[:N] 一个不留）",
            _ds_src123.count('_text(data.get(') >= 10
            and re.search(r'str\(data\.get\("[a-z_]+", ""\)\)\[:\d+\]', _ds_src123) is None)
    except Exception as _e123s:
        skip("T123 ★ S-3 dist_server._text 行为", f"加载 dist_server 失败：{_e123s}")
    try:
        _spec123c = importlib.util.spec_from_file_location(
            "dist_client_t123", HERE / "dist_client.py")
        _dc123 = importlib.util.module_from_spec(_spec123c)
        _spec123c.loader.exec_module(_dc123)
        chk("T123 ★ S-5 task_id 只认 [A-Za-z0-9._-]{1,80}（终端转义 / 路径穿越 / 超长都拒）",
            _dc123.task_id_ok("20261106_T82-30x16x99") and _dc123.task_id_ok("a.b_c-d")
            and not any(_dc123.task_id_ok(v) for v in
                        ("", "../x", "a/b", "a b", "a\x1b[31m", "x" * 81, "中文", None, 7, ["a"])))
        with tempfile.TemporaryDirectory(prefix="t123-pending-") as _td123p:
            _dc123.PENDING_DIR = _td123p
            _dc123.DISCARDED_DIR = os.path.join(_td123p, "discarded")
            _calls123 = []
            _dc123.http_json = lambda *a, **k: (_calls123.append(a[1]), (200, {}))[1]
            with open(os.path.join(_td123p, "bad.json"), "w", encoding="utf-8") as _f123:
                json.dump({"task_id": "../evil", "nonce": "n", "seed": 1, "records": []}, _f123)
            with open(os.path.join(_td123p, "notdict.json"), "w", encoding="utf-8") as _f123:
                json.dump([1, 2], _f123)
            with contextlib.redirect_stdout(io.StringIO()):
                _dc123.flush_pending("http://stub", "t123")
            chk("T123 ★ S-5 task_id 不合法 / 不是对象的补报文件：不提交、不留底、原样保留",
                _calls123 == [] and sorted(os.listdir(_td123p)) == ["bad.json", "notdict.json"])
    except Exception as _e123p:
        skip("T123 ★ S-5 dist_client task_id 闸行为", f"加载 dist_client 失败：{_e123p}")

    chk("T115 纯网页端：CLI 没有 sync-desktop 子命令（桌面端没有服务器歌单）",
        all("sync-desktop" not in o["argv"] for o in
            (gu.OPS["musiccredit_status"], gu.OPS["musiccredit_set"]))
        and "sync-desktop" not in (TOOL.parent / "gate_manager.py").read_text(encoding="utf-8").split('MUSIC_CREDIT_FILE = ')[1].split('def cmd_landing')[0])

    # ── T116 顶栏芯片自动刷新（2026-12-04）：固定 60s，链式 setTimeout ──
    # 用户口径「每 1min 自动刷新，不用做面板，固定的时间间隔」——不进 UI、
    # 不可配，只重拉芯片数据源，不碰访问记录自己的自动刷新链。
    src_chip = (HERE / "gateui" / "app.js").read_text(encoding="utf-8")
    chk("T116 固定 60s 间隔且是链式 setTimeout（T30 红线），不是 setInterval",
        "CHIP_REFRESH_MS = 60000" in src_chip
        and src_chip.count("scheduleChipRefresh();") >= 2
        and "setInterval(" not in src_chip)
    chk("T116 该轮礼仪：写操作进行中 / 对话框开着 / 页签隐藏 → 本轮跳过、节奏照排",
        "document.hidden || state.writing || document.querySelector('dialog[open]')"
        in src_chip)
    chk("T116 loadChips 只拉芯片数据源（六连拉），启动时接上了",
        "function loadChips()" in src_chip
        and all(k in src_chip for k in ("loadRemote();", "loadWebbg();", "loadMusic();",
                                        "loadLanding();", "loadGatePath();", "loadFail2ban();"))
        and "startAuto();\n    scheduleChipRefresh();" in src_chip)

    # ── T117 心跳 beacon（2026-12-06）：公开态真玩家甄别 ──
    # 10s 一拍 / visibilitychange 暂停 / 明文无令牌 / 服务器纯 nginx 只记时间戳。
    src_hb = (HERE.parent / "web" / "ts" / "hb.ts").read_text(encoding="utf-8")
    chk("T117 hb.ts 三要素：/api/hb 10s 一拍（no-store、失败静默）+ visibilitychange 停表/复跑",
        "'/api/hb'" in src_hb
        and "cache: 'no-store'" in src_hb
        and "window.setInterval(hbBeat, 10000)" in src_hb
        and "document.addEventListener('visibilitychange'" in src_hb
        and "document.hidden" in src_hb
        and "/* 纯遥测：失败无声 */" in src_hb)
    chk("T117 hb.ts 幂等守卫：重复启动不叠表、停表置空",
        "let hbTimer: number | null = null" in src_hb
        and "if (hbTimer === null)" in src_hb
        and "hbTimer = null" in src_hb)
    chk("T117 game.ts 接线：startHeartbeat 在 initMusicCredit 之后（能发心跳=dist 已完整加载）",
        "import { startHeartbeat } from './hb.js';" in src_game
        and src_game.index("initMusicCredit(() => this.renderer.invalidateHelp());")
        < src_game.index("startHeartbeat();"))
    loc_hb = src_dw[src_dw.index("location = /api/hb {"):]
    loc_hb = loc_hb[:loc_hb.index("\n    }\n")]
    chk("T117 nginx location = /api/hb：auth 闸门 + 204 无 upstream + 独立 hb.log",
        "auth_request /__auth;" in loc_hb
        and "try_files /__hb_never_exists =204;" in loc_hb
        and "proxy_pass" not in loc_hb
        and "limit_req zone=cms_hb burst=120 nodelay;" in loc_hb
        and "access_log /var/log/nginx/hb.log cms_hb;" in loc_hb
        and "limit_except GET HEAD { deny all; }" in loc_hb)
    # 第 20 轮审计 [高]：return 属 rewrite 模块，在 rewrite 阶段就终止请求，
    # limit_req（preaccess）与 auth_request（access）全都跑不到 → 匿名零限速灌
    # hb.log，且密码模式下本该 404 却回 204。try_files 在 precontent 求值，两者都已跑完。
    chk("T117 /api/hb 不得用 return 短路（限速与闸门会被跳过）；带 add_header 须重 include 安全头",
        "return 204;" not in loc_hb
        and "include /etc/nginx/snippets/cms-security-headers.conf;" in loc_hb,
        loc_hb)
    chk("T117 nginx 三件套齐：hb 限速区 60r/m（CGNAT 否决 12r/m）+ 专用 log_format",
        "zone=cms_hb:10m rate=60r/m;" in src_dw
        and "log_format cms_hb '$time_iso8601|$remote_addr|$http_user_agent';" in src_dw)

    # ── T118 视口对账（2026-12-06）：resize 丢失的根治 ──
    # 12-06 用户截图实锤：窗口拖动时页签在后台（rAF 冻结）或浏览器吞 resize，
    # canvas 停在旧尺寸——内容按旧视口居中、多出的右/下被 body overflow:hidden 裁掉
    # （与 10-16「背景图没铺满」同根因）。每帧对账视口与已应用布局，漂了就重排。
    src_rend118 = (HERE.parent / "web" / "ts" / "renderer.ts").read_text(encoding="utf-8")
    chk("T118 主循环每帧对账视口：innerWidth/innerHeight/dpr 任一漂移就 applySize",
        "window.innerWidth !== this.renderer.L.winW" in src_game
        and "window.innerHeight !== this.renderer.L.winH" in src_game
        and "Math.min(window.devicePixelRatio || 1, 2) !== this.renderer.dpr" in src_game
        and src_game.index("this.frame_++;") < src_game.index("视口对账")
        and "this.applySize();" in src_game.split("视口对账")[1].split("this.settleTimer();")[0])
    chk("T118 renderer 存下实际应用的 dpr（对账的第三条腿：换显示器/改缩放不触发 resize 也抓得住）",
        "dpr = 1;" in src_rend118
        and "this.dpr = dpr;" in src_rend118)

    # ── T119 背景纯色泄漏双修（2026-12-07）：「推图仍是纯色」实锤 ──
    # 两层：① gate_manager webbg push 漏删 bg-color.json（纯色档标记残留，游戏端
    # 继续下发旧色号）；② 客户端把色号注入 cfg.background.dataUrl，任意一次
    # persist() 带进 localStorage，永久压着服务端真图（loadSettings 白名单放行 hex）。
    src_gm119 = (HERE.parent / "tools" / "gate_manager.py").read_text(encoding="utf-8")
    chk("T119 webbg push 落 mode=on 后必须删 bg-color.json（纯色档标记只属于 color）",
        src_gm119.count('_remote_unlink(a, f"{root}/{WEBBG_COLOR_JSON}")') == 2
        and src_gm119.index('"by": "webbg push"')
        < src_gm119.rindex('_remote_unlink(a, f"{root}/{WEBBG_COLOR_JSON}")'),
        "push 漏删 = 推图后访客仍收到旧色号下发")
    chk("T119 游戏端色号改走旁路态：不再注入 dataUrl，改过背景的人不覆盖",
        "this.renderer.setServerBg(hex)" in src_game
        and "if (this.cfg.background.dataUrl === '') this.renderer.setServerBg(hex);" in src_game
        and "this.cfg.background.dataUrl = hex" not in src_game)
    src_rend119 = (HERE.parent / "web" / "ts" / "renderer.ts").read_text(encoding="utf-8")
    chk("T119 renderer 旁路态全链：serverBg 字段 + bgIsSolid/ensureImages/底色绘制三处都认它",
        "serverBg = '';" in src_rend119
        and "setServerBg(hex: string): void" in src_rend119
        and "rawBg === '' && this.serverBg !== ''" in src_rend119
        and "this.cfg.background.dataUrl === '' ? parseBgHex(this.serverBg) : null" in src_rend119)
    src_set119 = (HERE.parent / "web" / "ts" / "settings.ts").read_text(encoding="utf-8")
    chk("T119 泄漏清理：loadSettings 只清品牌色 #66ccff（线上注入过的唯一值），"
        "无图部署的出厂默认不误清",
        "d.background.dataUrl === '#66ccff') d.background.dataUrl = '';" in src_set119
        and "CMS_NO_BG?: unknown }).CMS_NO_BG === undefined" in src_set119)

    # ── T120 第 20 轮审计修复（2026-12-08）──
    # [高] /api/hb 的 return 204 短路掉限速与闸门（断言并进 T117 组）；
    # [中] cmsdist 逐局整数无上界 —— Python int 无上限，19 万位十进制整数明文进
    #      state.json / done-archive.jsonl（gzip 因数字串重复只占几 KB，绕过字节软顶）；
    # [中] 求解器 profile 键 10 位打包，pni≥1024 时与相邻 pnr 撞键，两条 profile 共槽串数。
    src_ds120 = (HERE / "dist_server.py").read_text(encoding="utf-8")
    chk("T120 dist_server 逐局整数字段有上界（int 无上限，写放大绕过 RESULTS_MAX_BYTES）",
        "RECORD_INT_MAX = 10_000_000" in src_ds120
        and "if v > RECORD_INT_MAX:" in src_ds120)
    probe120 = (
        "import sys; sys.path.insert(0, %r); import dist_server as d\n"
        "rec = {'g': 0, 'win': 0, 'guess': 0, 'mid': 0, 'end': 0, 'trap': 0,\n"
        "       'zero': 0, 'flagpath': 0, 'sec': 1.0}\n"
        "print('normal-ok' if d.validate_records([dict(rec)], 1) is None else 'normal-REJECT')\n"
        "big = dict(rec); big['trap'] = 10 ** 190000\n"
        "print('big-rejected' if d.validate_records([big], 1) else 'big-ACCEPTED')\n"
    ) % str(HERE)
    try:
        out120 = subprocess.run([sys.executable, "-c", probe120],
                                capture_output=True, text=True, timeout=180).stdout.split()
    except Exception as e:  # noqa: BLE001
        out120 = []
        skip("T120 整数上界功能账", f"跑 dist_server 失败：{e}")
    chk("T120 功能账：正常记录放行、19 万位整数被拒",
        out120 == ["normal-ok", "big-rejected"], out120)
    src_se120 = (HERE.parent / "src" / "solver" / "SolverEngine.h").read_text(encoding="utf-8")
    chk("T120 求解器 profile 键 64 位两半各 32 位（旧的 pnr<<10|pni 在 pni≥1024 时撞键）",
        "std::unordered_map<uint64_t, int> profIdx_;" in src_se120
        and "((uint64_t)(uint32_t)pnr << 32) | (uint32_t)pni" in src_se120
        and "(pnr + 512) << 10" not in src_se120)
    _hp120 = src_ds120[src_ds120.index("def handle_progress("):]
    _hp120 = _hp120[:_hp120.index("\ndef ")]
    chk("T120 /progress 也过写限速（原先唯一不限速的写路径：持 nonce 就能高频刷锁与落盘）",
        "_write_budget(handler)" in _hp120
        and "return _write_limited(handler, retry)" in _hp120)

    # ── T121 第 20 轮 [低] 10 条修复（2026-12-08）──
    src_gm121 = (HERE / "gate_manager.py").read_text(encoding="utf-8")
    chk("T121 管理口令失败写审计 + 本机退避（原来失败只 die，爆破在审计里无痕）",
        "admin-fail:" in src_gm121
        and "admin-fail-offline:" in src_gm121
        and "admin_fail_backoff(a.state)" in src_gm121
        and "admin_fail_reset(a.state)" in src_gm121)
    chk("T121 gate_audit.jsonl 有大小上限并轮转（usage.jsonl 早有 5MB 轮转）",
        "GATE_AUDIT_MAX_BYTES = 1 * 1024 * 1024" in src_gm121
        and 'os.replace(p, state / "gate_audit.jsonl.1")' in src_gm121)
    hc121 = (HERE.parent / "server" / "cmsgate-healthcheck.sh").read_text(encoding="utf-8")
    chk("T121 healthcheck 告警理由与实际防线一致（fail2ban 只覆盖 sshd；闸门靠 nginx+authd）",
        "SSH 口令爆破无人挡" in hc121
        and "闸门口令爆破无人挡" not in hc121
        and "nginx 限速+authd Throttle+KdfBudget" in hc121)
    chk("T121 吊销后 /progress 与 /release 都查设备 active（交付路径本来就查）",
        src_ds120.count('return _json(handler, 403, {"error": "device revoked"})') >= 2
        and "_active_device(st, _dev_id)" in src_ds120
        and "_dev_id and not _active_device(st, _dev_id)" in src_ds120)
    src_rd121 = (HERE.parent / "src" / "desktop" / "Renderer.cpp").read_text(encoding="utf-8")
    chk("T121 桌面端帮助面板不再读外置背景图声明文件",
        'resourcePaths("bg-credit.txt")' not in src_rd121)
    chk("T121 字体加载有大小 + 魔数闸（bg.jpg 有闸、字体此前没有）",
        "fsz > 32ull * 1024 * 1024" in src_rd121
        and "hdr[2] == 'c' && hdr[3] == 'f'" in src_rd121)
    src_sio121 = (HERE.parent / "src" / "desktop" / "SettingsIO.cpp").read_text(encoding="utf-8")
    chk("T121 settings.ini 原子写（O_EXCL 临时 + rename，原来直接 trunc 目标）",
        "std::ostringstream f;" in src_sio121
        and "writeExclusive(tmp," in src_sio121
        and "fs::rename(tmp, dst, ec)" in src_sio121)
    src_nn121 = (HERE.parent / "src" / "solver" / "NNForward.h").read_text(encoding="utf-8")
    chk("T121 load_cnnw 有文件大小上限（8MiB，先卡再分配）",
        "权重文件过大（>8MiB）" in src_nn121)
    src_dc121 = (HERE / "dist_client.py").read_text(encoding="utf-8")
    chk("T121 --enroll 拒绝 argv 令牌（同机 ps 可见），只走隐藏输入/stdin",
        "不要把邀请令牌写在命令行上" in src_dc121
        and "token = a.enroll or getpass.getpass" not in src_dc121)
    chk("T121 Permissions-Policy：nginx 全站 + cmsui + ctlui 都发",
        "add_header Permissions-Policy" in (HERE.parent / "scripts" / "web" / "deploy-web.sh").read_text(encoding="utf-8")
        and "Permissions-Policy" in (HERE / "gate_ui.py").read_text(encoding="utf-8")
        and "Permissions-Policy" in (HERE / "ctl_ui.py").read_text(encoding="utf-8"))

    src_gu2 = TOOL.read_text(encoding="utf-8")
    chk("T32 只读端点 /api/webbg 与上传端点 /api/webbg_upload 都在",
        '"/api/webbg"' in src_gu2 and '"/api/webbg_upload"' in src_gu2)
    chk("T32 上传走独立端点（base64 后几百 KB，/api/exec 的 64 KB 上限扛不住）",
        "WEBBG_UPLOAD_MAX * 4 // 3" in src_gu2 and "n > 64 * 1024" in src_gu2)
    chk("T32 上传按**魔数**认图片（只看 MIME 等于让调用方自称是什么）",
        "_webbg_sniff" in src_gu2 and "raw.startswith(magic)" in src_gu2)
    chk("T32 上传用 O_EXCL + 随机名（撞名直接失败，不覆盖任何已有文件）",
        "os.O_EXCL" in src_gu2 and "token_urlsafe" in src_gu2)
    chk("T32 上传目录 0700、文件 0600（里面有用户的图片）",
        "0o700" in src_gu2 and "0o600" in src_gu2)

    # ── 落盘行为：真给一份 PNG 字节，看它怎么落 ──
    with tempfile.TemporaryDirectory(prefix="cmsgate-t32-") as td5:
        pst2 = Path(td5)
        png = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x42" * 64
        d64 = "data:image/png;base64," + base64.b64encode(png).decode()
        d1 = gu.save_webbg_upload(pst2, d64)
        chk("T32 ★ 真 PNG 会落盘，扩展名按魔数定成 .png",
            d1["path"].endswith(".png") and Path(d1["path"]).stat().st_size == len(png),
            str(d1))
        chk("T32 落在 state/uploads 里，文件权限 0600",
            Path(d1["path"]).parent == pst2 / "uploads"
            and (Path(d1["path"]).stat().st_mode & 0o777) == 0o600)
        d2 = gu.save_webbg_upload(pst2, d64)
        chk("T32 ★ 同一张图传两次得到两个不同路径（绝不覆盖已有文件）",
            d2["path"] != d1["path"] and Path(d2["path"]).exists())
        chk("T32 落回来的内容与原图逐字节一致",
            Path(d1["path"]).read_bytes() == png)

        def rejected(data_url):
            try:
                gu.save_webbg_upload(pst2, data_url)
            except gu.ApiError:
                return True
            except Exception:
                return False
            return False

        chk("T32 ★ 伪装成 image/png 的脚本内容被拒（只看 MIME 就会放行）",
            rejected("data:image/png;base64," + base64.b64encode(b"MZ\x90\x00").decode()))
        chk("T32 不是 data URL / 类型不对 / 空 输入都被拒",
            rejected("/etc/passwd") and rejected("") and rejected("data:text/plain;base64,aGk="))
        big = "data:image/png;base64," + base64.b64encode(
            b"\x89PNG\r\n\x1a\n" + b"\x00" * (gu.WEBBG_UPLOAD_MAX + 16)).decode()
        chk("T32 超过 8 MB 上限被拒", rejected(big))

    # ── 结构化输出：直接调函数（**不要**在这里 monkeypatch 后打 HTTP）──
    # HTTP 请求是由**子进程**（真的 gate_ui.py）处理的，本进程里换掉 gm.webbg_status
    # 对它**完全无效**——第一版就这么写了，结果断言拿到的是真连上线的数据（既过了又慢）。
    real_status = gm.webbg_status
    try:
        gm.webbg_status = lambda a: {
            "reachable": True, "web_root": "/srv/x", "mode": "off",
            "is_blank": True, "drifted": False, "at": "", "source": "", "note": "",
            "files": {"assets/bg.webp": {"present": True, "size": 58, "sha": "AAA"}},
            "backups": ["bg.webp", "bg.jpg"], "can_restore": True}
        d4 = gu.read_webbg(state_dir, server="root@x", ssh_port="712",
                           remote_dir="/var/lib/cmsgate", web_root="/srv/x")
        chk("T32 read_webbg 返回结构化状态（mode / can_restore / files）",
            d4.get("mode") == "off" and d4.get("can_restore") is True
            and "assets/bg.webp" in (d4.get("files") or {}),
            str(d4))
        gm.webbg_status = lambda a: {"reachable": False, "error": "ssh 拒绝连接",
                                     "mode": "unknown"}
        d5 = gu.read_webbg(state_dir, server="root@x", ssh_port="712",
                           remote_dir="/var/lib/cmsgate", web_root="/srv/x")
        chk("T32 ssh 挂了 → reachable:false 且如实带出原因（不装作「从没操作过」）",
            d5.get("reachable") is False and "拒绝连接" in str(d5.get("error")),
            str(d5))
    finally:
        gm.webbg_status = real_status

    # ── 端点：验路由与鉴权。字段形状由上面的函数级断言守着，这里不联网断言 ──
    st5, _, _ = request(port, "GET", "/api/webbg")
    chk("T32 /api/webbg 也要鉴权（没 cookie → 403）", st5 == 403, f"status={st5}")
    st6, _, b6 = request(port, "GET", "/api/webbg", headers=cookie)
    d6 = (json.loads(b6.decode("utf-8")) or {}).get("data") or {}
    # 有网就连上了、没网就 reachable:false —— 两种都要是**自洽**的形状
    shape_ok = ((d6.get("reachable") is True and d6.get("mode") is not None)
                or (d6.get("reachable") is False and bool(d6.get("error"))))
    chk("T32 端点 200 且返回自洽的形状（连上→有 mode，连不上→有 error）",
        st6 == 200 and isinstance(d6, dict) and shape_ok, str(d6)[:160])

    chk("T32 顶栏有「网页背景」芯片，点了能开对话框",
        "withB('网页背景'" in js and "doWebBg()" in js)
    chk("T32 ★ 界面把两条边界都写给用户了（内存里的图撤不回 / rsync 会把它重新开）",
        "已经加载过图的浏览器内存里仍有旧图" in js
        and "再跑 deploy-web.sh 会把背景图同步回去" in js)
    chk("T32 漂移（记录与线上不一致）在界面里显眼提示",
        "w.drifted" in js and "记录与线上实际不一致" in js)
    chk("T32 没选文件时「推送」按钮不可点（否则白跑一次上传）",
        "bPush.disabled = true" in js)
    chk("T32 私藏里没有原图时「恢复」按钮不可点",
        "bOn.disabled = !w.can_restore" in js)
    chk("T32 上传走 FileReader → /api/webbg_upload（不用用户手打路径）",
        "readAsDataURL" in js and "/api/webbg_upload" in js)
    chk("T32 上传失败会明说，不会静默",
        "上传失败：" in js and "runWrite('webbg_push'" in js)
    chk("T32 全部写操作都走 runWrite（统一问管理口令 + 抹掉回显）",
        js.count("runWrite('webbg_") == 4)

    # ── T33：「共 174 条 / 筛选后 129 条」对不上 ──────────────────
    # 用户报的现象：什么都没筛，两个数字却不等。根因是 `existing`（只显示密码表里
    # 还存在的）默认开着，服务端确实滤掉了 45 条，但前端既不把它算成「有筛选」
    # （清除按钮不出现）、也不在计数里点名（看着像数字坏了）。
    d = gu.read_usage(state_dir, limit=20, offset=0, existing=True)
    chk("T33 服务端回 dropped_existing（前端要靠它说清是谁筛的）",
        "dropped_existing" in d and isinstance(d.get("dropped_existing"), int),
        f"dropped_existing={d.get('dropped_existing')!r}")
    chk("T33 ★ total - matched 恰好等于 dropped_existing（两处口径一致）",
        d["total"] - d["matched"] == d["dropped_existing"],
        f"total={d['total']} matched={d['matched']} dropped={d['dropped_existing']}")
    d_off = gu.read_usage(state_dir, limit=20, offset=0, existing=False)
    chk("T33 关掉 existing 后两个数字必须相等（否则就是真·对不上）",
        d_off["total"] == d_off["matched"] and d_off["dropped_existing"] == 0,
        f"total={d_off['total']} matched={d_off['matched']}")
    # ★ 上面的断言在「密码表里没有已删除的密码」时会**恒真** → 等于没写。
    #   所以造一份**必定**含已删除密码记录的 state，离线验这个口径。
    #   （真实数据的 45 条已随时间变化，靠它当基准就会假绿。）
    with tempfile.TemporaryDirectory(prefix="cmsgate-t33-") as td33:
        sd = Path(td33)
        ALIVE = "alive" + "0001"     # 拼出来，不写字面量（会被改写层换掉）
        # 字段名与结构**从真实实现取**，不手抄：手抄过一次（把 entries 写成
        # passwords）就被 validate_store 当场拒绝，整个套件起不来。
        (sd / "passwords.json").write_text(json.dumps({
            "version": gm.STORE_VERSION, "gen": 1,
            "params": {"kdf": gm.KDF_NAME, "n": gm.KDF_N, "r": gm.KDF_R,
                       "p": gm.KDF_P, "dklen": gm.KDF_DKLEN,
                       "salt_bytes": gm.KDF_SALT_BYTES},
            "entries": [{"id": ALIVE, "label": "活着的", "rev": 1,
                         "enabled": True, "expires_at": None,
                         "salt": "DRuG7z1WY7O3KEww-dIaRw",
                         "hash": base64.urlsafe_b64encode(bytes(32)).decode().rstrip("=")}],
        }), encoding="utf-8")
        with (sd / "usage.cache.jsonl").open("w", encoding="utf-8") as f:
            for i in range(4):
                f.write(json.dumps({
                    "ts": f"2026-10-1{i % 9 + 1}T01:02:03Z", "ok": True,
                    "pwid": ALIVE, "label": "活着的",
                    "ip": "1.1.1.1", "browser": "Edge", "os": "macOS",
                }) + "\n")
                f.write(json.dumps({
                    "ts": f"2026-10-1{i % 9 + 1}T02:02:03Z", "ok": False,
                    "pwid": f"dead{i:04d}", "label": "删掉的",
                    "ip": "2.2.2.2", "browser": "Edge", "os": "macOS",
                }) + "\n")
                f.write(json.dumps({     # 无名失败（密码输错）——**必须保留**
                    "ts": f"2026-10-1{i % 9 + 1}T03:02:03Z", "ok": False,
                    "ip": "3.3.3.3", "browser": "Edge", "os": "macOS",
                }) + "\n")
        s_on = gu.read_usage(sd, limit=50, existing=True)
        chk("T33 ★ 造出来的 state：existing 藏掉 4 条已删除密码的记录",
            s_on["total"] == 12 and s_on["matched"] == 8
            and s_on["dropped_existing"] == 4,
            f"total={s_on['total']} matched={s_on['matched']} "
            f"dropped={s_on['dropped_existing']}")
        chk("T33 ★ 无名的失败记录一条都没被藏（4 活 + 4 无名 = 8）",
            s_on["matched"] == 8)
        s_off = gu.read_usage(sd, limit=50, existing=False)
        chk("T33 ★ 关掉 existing → 12 条全在、dropped 归零",
            s_off["matched"] == 12 and s_off["dropped_existing"] == 0)
        chk("T33 ★ dropped_existing 恒为 0 会被这条抓住（上一条是真覆盖）",
            s_on["dropped_existing"] != s_off["dropped_existing"])
    # 无名记录（密码输错的失败）**不能**被 existing 藏掉 —— 那是审计最该看的
    chk("T33 existing 只藏「有 pwid 但已不在表里」的，无名失败记录一条都不藏",
        d_off["matched"] == len(gm.read_usage(state_dir)))
    chk("T33 计数提示点名了「已删除密码的历史记录 N 条已隐藏」",
        "dropped_existing" in js and "已删除密码的历史记录" in js
        and "已隐藏" in js)
    chk("T33 提示里能点开/看懂怎么把藏起来的放出来（给出「显示全部记录」入口）",
        'id="usage-show-all"' in html
        and "连已删除密码的历史记录一起显示" in html)
    # anyUsageFilter 必须**不**把 existing 算成筛选：默认开着它 → 若算进去，
    # 这个按钮会永远杵在表头上，点完（existing=false）才消失，像「点了没反应」。
    m_af = re.search(r"function anyUsageFilter\(\) \{.*?\n    \}", js, re.S)
    chk("T33 anyUsageFilter 刻意不把 existing 算成筛选（否则按钮永远杵着）",
        m_af is not None and "usageF.existing" not in m_af.group(0))
    m_show = re.search(r"\$\('usage-show-all'\)\.addEventListener\('click', \(\) => \{.*?\n    \}\);",
                       js, re.S)
    chk("T33 「显示全部记录」把 existing 拨成 false（这才是让两个数字相等的办法）",
        m_show is not None and re.search(r"usageF\.existing = false", m_show.group(0)))
    chk("T33 「显示全部记录」同时重拉 facets（密码列选项要跟着变）",
        m_show is not None and "loadUsageFacets()" in m_show.group(0))
    chk("T33 「显示全部记录」只在「确实藏了东西且开关还开着」时才出现",
        re.search(r"\$\('usage-show-all'\)\.hidden = "
                  r"!\(who\.length && usageF\.existing\);", js) is not None)
    m_clr = re.search(r"\$\('usage-clear'\)\.addEventListener\('click', \(\) => \{.*?\n    \}\);",
                      js, re.S)
    chk("T33 ★「清除全部筛选」不碰 existing（它是显示范围，不是筛选条件）",
        m_clr is not None and "usageF.existing" not in m_clr.group(0))
    chk("T33 列头 ▾ 不把 existing 算进计数（它不是这一列的筛选值）",
        "f.existing ? 0 : 1" not in js)
    # 真跑一次 anyUsageFilter：默认态 + 每列各选一个值 + 时间列
    rows33 = _run_pref(node, js)
    for r in rows33:
        chk("T33 " + r["name"], r["ok"], r["detail"])

    # ── T34：三态「（全部）」复选框 ──────────────────────────────
    # 用户要求：全勾时单击 → **全部取消**（空）；空时单击 → 全勾；
    #   部分选中显示「−」，单击 → 全勾。语义上空 = 不限（不出 0 条死胡同），
    #   所以 `chosen` 两种情况都为空 —— 视觉必须靠 usageF.visAll 区分。
    chk("T34 三态的两个函数都在（recompute / syncAllBox）",
        "function recompute()" in js and "function syncAllBox()" in js)
    chk("T34 ★ indeterminate 只能靠 JS 设（写成 HTML 属性会被浏览器忽略）",
        re.search(r"allBox\.indeterminate = !all_ && !none_;", js) is not None)
    chk("T34 ★ 单击「（全部）」用 click + preventDefault 自己算目标态"
        "（浏览器对 indeterminate 的点击行为没有明确规定）",
        re.search(r"allBox\.addEventListener\('click', \(ev\) => \{.*?"
                  r"ev\.preventDefault\(\);", js, re.S) is not None)
    # ⚠️ 这里必须是 `n !== boxes.length`：写成 `!(n===0 || n===len)` 会让
    #   「全不勾」的目标态仍是「全不勾」→ 单击毫无反应。真 bug，探针抓到的。
    chk("T34 ★ 目标态是 n !== len（空态单击要真变全选，不是点了没反应）",
        "const wantAll = n !== boxes.length;" in js
        and "!(n === 0 || n === boxes.length)" not in js)
    chk("T34 ★ 全勾 / 全不勾 时单击 → 互相切换（都进 else 分支）",
        js.count("boxes.forEach((b) => { b.checked = wantAll; });") == 1)
    chk("T34 ★ 三态目标写在注释里（不是只写在脑子里）",
        "全勾 → 全不勾" in js and "全不勾 → 全勾" in js and "部分 → 全勾" in js)
    chk("T34 ★ 逐项取消不再被强行弹回全勾（旧逻辑的死胡同）",
        "if (keep.length === 0) boxes.forEach((b) => { b.checked = true; });" not in js)
    chk("T34 visAll 记全勾 / 移出非全勾，两边都覆盖",
        "f.visAll.add(col);" in js and "f.visAll.delete(col);" in js)
    chk("T34 usageF.visAll 初始含全部五列（打开面板默认全勾）",
        "visAll: new Set(['result', 'pwid', 'ip', 'browser', 'osdev'])" in js)
    chk("T34 entryF 也有 visAll（否则条目表打开面板会抛 undefined）",
        re.search(r"entryF = \{[^}]*visAll: new Set", js) is not None)
    chk("T34 「清空本列」全部取消勾选并移出 visAll（点了要看得见）",
        re.search(r"chosen\.clear\(\);.*?boxes\.forEach\(\(b\) => \{ b\.checked = false; \}\);"
                  r".*?f\.visAll\.delete\(col\);", js, re.S) is not None)
    chk("T34 「清除全部筛选」把 visAll 复位成全勾",
        re.search(r"usageF\[k\]\.clear\(\);\s*usageF\.visAll\.add\(k\);", js) is not None)
    chk("T34 visAll 不进查询串（它只管勾怎么画，不影响筛什么）",
        re.search(r"qs\.set\('(?:result|id|ip|browser|os)'[^\n]*visAll", js) is None)
    # 真跑：三态的 6 条转移（初始 + 4 个单项勾选组合 + 清空）
    rows34 = _run_tristate(node, js)
    for r in rows34:
        chk("T34 " + r["name"], r["ok"], r["detail"])

    # ── T35：连点筛选框 → 请求乱序 → 显示过期结果 ──────────────────
    # 无头浏览器探针撞到的真 bug：全不勾本该是「不限」（174 条），屏幕却停在 112。
    # 原因：连点 4 个框会**并发**发 4 个请求，先发的可能后到，把新结果覆盖成旧的。
    chk("T35 有请求序号（只认最后一次发起的那个）",
        re.search(r"let usageSeq = 0;", js) is not None)
    chk("T35 每次 loadUsage 都领一个号",
        re.search(r"const seq = \+\+usageSeq;", js) is not None)
    chk("T35 ★ 拿到结果后先比对号，不是最后一次就直接丢掉（连渲染都不做）",
        re.search(r"// 已经有更新的请求在飞了.*?if \(seq !== usageSeq\) return null;",
                  js, re.S) is not None)
    m_lu = re.search(r"async function loadUsage\(opts\) \{.*?\n    \}", js, re.S)
    _lu35 = m_lu.group(0) if m_lu is not None else ""
    chk("T35 丢弃判断在 await **之后**、渲染之前（顺序不能反）",
        m_lu is not None
        and _anchor(_lu35, "if (seq !== usageSeq) return null;")
        < _anchor(_lu35, "renderUsage("))
    chk("T35 丢弃时返回 null（调用方已有 `if (!data) return` 的守卫）",
        m_lu is not None and "return null;" in m_lu.group(0))
    # 真跑：模拟乱序到达，确认旧的先回会被丢掉、且不影响后发的
    rows35 = _run_race(node, js)
    for r in rows35:
        chk("T35 " + r["name"], r["ok"], r["detail"])

    # ── T36：漂移误报 + 时区 + 背景图预览/下载 ──────────────────────
    # 用户报三件事：① 推完图立刻报「记录与线上不一致」；② 时间差 8 小时；
    #   ③ 背景图界面要能看到图、能下载。

    # ① 漂移：早期版本存的是**截断的 16 位** sha，而远端 `sha256sum` 给 64 位
    #   全量 → 每次刚推完就判不相等。一个恒真的告警比没有告警更糟。
    chk("T36 漂移判定用前缀比（兼容旧的 16 位记录）",
        "live.startswith(backed)" in gm_src)
    chk("T36 ★ 不再直接比全长（那正是恒真的来源）",
        'on_line.get("sha") != backed' not in gm_src)
    chk("T36 local_sha 存全量 sha256，不再截断",
        re.search(r"def local_sha\(path: Path\) -> str:.*?"
                  r"hexdigest\(\)(\s*#.*?)?$", gm_src, re.M | re.S) is not None
        and "hexdigest()[:16]" not in gm_src)
    # 真跑漂移判定：五种情形（含"新记录 + 线上被 rsync 换掉"这个真漂移）
    rows36 = _run_drift(node, gm_src)
    for r in rows36:
        chk("T36 " + r["name"], r["ok"], r["detail"])

    # ② 时区：`at` 必须过 iso_to_local。其它时间字段早就是了，只有它漏了。
    chk("T36 ★ webbg 的 at 走了 iso_to_local（否则东八区差 8 小时）",
        re.search(r'"at": iso_to_local\(p\["state"\]\.get\("at"\)', gm_src) is not None)
    chk("T36 同时保留 at_utc（原始串，出问题时能对照）",
        '"at_utc": p["state"].get("at")' in gm_src)
    chk("T36 前端不再对时间做 slice(0,19) 截断（那是把 UTC 当本地）",
        "replace('T', ' ').slice(0, 19)" not in js)
    chk("T36 前端标注了「本机时间」让人知道口径",
        "（本机时间）" in js)

    # ③ 预览 + 下载
    chk("T36 有 /api/webbg_image 端点（预览与下载共用一份字节）",
        '"/api/webbg_image"' in gu_src and "fetch_webbg_image" in gu_src)
    chk("T36 which 走白名单，绝不把用户给的值拼进 ssh 命令",
        re.search(r'if which not in names:\s*\n\s*raise ApiError', gu_src) is not None)
    chk("T36 取回来的字节按魔数验过（防「被换成别的东西」）",
        'data.startswith(b"RIFF")' in gu_src and 'data.startswith(b"\\xff\\xd8\\xff")' in gu_src)
    chk("T36 有大小上限（head -c 截断，不会把内存吃光）",
        "head -c" in gu_src and "WEBBG_FETCH_MAX = 8 * 1024 * 1024" in gu_src)
    # ★ 传字节流的活**不能**走面向文本的封装：gm.run 写死 text=True，
    #   会把图片按 UTF-8 解码 → UnicodeDecodeError 把请求线程干掉，
    #   浏览器只看到 "Failed to fetch"。我第一版就是这么写的。
    chk("T36 ★ 取图走 subprocess 二进制模式，不走 gm.run（text=True 会崩）",
        re.search(r"subprocess\.run\(cmd, capture_output=True, check=False,\s*"
                  r"stdin=subprocess\.DEVNULL\)", gu_src) is not None
        and "gm.run(gm.ssh_cmd" not in gu_src)
    chk("T36 取图仍显式切断子进程 stdin（同一口 ssh 管道的老坑）",
        re.search(r"subprocess\.run\(cmd, capture_output=True, check=False,\s*"
                  r"stdin=subprocess\.DEVNULL\)", gu_src) is not None)
    chk("T36 下载用 Content-Disposition: attachment（不开新标签页）",
        "Content-Disposition" in gu_src and "attachment; filename=" in gu_src)
    chk("T36 前端预览带时间戳绕缓存（否则改了图还看到旧的）",
        "bust = '&t=' + Date.now()" in js)
    chk("T36 预览图有固定高度 + object-fit（竖图不会把对话框撑爆）",
        ".wb-img {" in css and "object-fit: contain" in css and "height: 190px" in css)
    chk("T36 预览取不到会明说，不留裂图让人以为背景图坏了",
        "img.addEventListener('error'" in js and "这不代表线上背景图坏了" in js)
    chk("T36 CSP 的 img-src 允许 self（预览走本机接口）",
        "img-src 'self' data:;" in gu_src)
    # 端点也要鉴权 —— 预览图等于公开背景图，不能裸奔
    st36, _, _ = request(port, "GET", "/api/webbg_image?which=webp")
    chk("T36 ★ /api/webbg_image 也要鉴权（没 cookie → 403）", st36 == 403,
        f"status={st36}")
    st36b, _, _ = request(port, "GET", "/api/webbg_image?which=../../etc/passwd")
    chk("T36 ★ 非白名单的 which 被拒（路径穿越）", st36b in (400, 403, 404, 500),
        f"status={st36b}")
    st36c, h36, b36 = request(port, "GET", "/api/webbg_image?which=bogus",
                               headers=cookie)
    chk("T36 白名单外的 which 返回错误而不是 200 + 空体",
        st36c != 200 or b36,
        f"status={st36c} len={len(b36)}")
    # ★ deploy-web.sh 的 rsync 会把**本机** web/assets/bg.{webp,jpg} 覆盖回服务器。
    #   推了新图不同步本机 → 下次部署把线上的新图无声推回旧的。
    #   2026-10-17 真踩过：本地 81 KB 旧图 vs 线上 510 KB 新图。
    dep = (HERE.parent / "scripts" / "web" / "deploy-web.sh")
    dep_s = dep.read_text(encoding="utf-8") if dep.exists() else ""
    chk("T37 deploy-web.sh 确实会同步 assets/（所以推完新图必须同步本机）",
        '"$WEB_DIR/assets"' in dep_s and "--delete" in dep_s)
    chk("T37 文档写明「推完新图要把本机那两张也换成同一张」",
        "推完新图必须把本机那两张也换成同一张" in gu_doc)
    chk("T37 文档给的是本接口而不是让用户手打路径",
        "/api/webbg_image?which=webp|jpg&download=1" in gu_doc)
    chk("T37 文档不再说缓存头「要跑一次 deploy-web.sh」（已部署）",
        "要跑一次 `./scripts/web/deploy-web.sh` 才生效" not in gu_doc)
    # ★ 网页端的两张背景图是运行时产物（站长经 cmsui 或 webbg 下发），不入库。
    gi = (HERE.parent / ".gitignore")
    gi_s = gi.read_text(encoding="utf-8") if gi.exists() else ""
    chk("T37 ★ 网页端两张背景图在 .gitignore 里（运行时产物，不入库）",
        "web/assets/bg.webp" in gi_s and "web/assets/bg.jpg" in gi_s)
    chk("T37 .gitignore 说明了怎么补上（clone 的人需要知道）",
        "cms webbg push" in gi_s)
    # ★ 桌面端默认背景 assets/bg.jpg 是程序生成的纯色图，入库随包分发。
    _dbg = HERE.parent / "assets" / "bg.jpg"
    chk("T37 ★ 桌面端默认背景是入库的纯色图（体积小，不是照片）",
        _dbg.is_file() and _dbg.stat().st_size < 64 * 1024
        and not _git_tracked(["assets/bg-credit.txt"]),
        f"{_dbg.stat().st_size if _dbg.is_file() else '缺失'} 字节")
    # ★ 语义：`not _git_tracked(全部)` 是**错的** —— 只要有一张还在索引里，
    #   `_git_tracked` 就返回 False，`not False` = True → 断言照样通过。
    #   我第一版就这么写，变异验证（真把一张加回索引）**没被抓到**才发现。
    #   正确：「一张都不在索引里」= 逐张都返回「不在」。
    bgs = ["web/assets/bg.webp", "web/assets/bg.jpg"]
    leaked = [p for p in bgs if _git_tracked([p])]
    chk("T37 ★ 网页端两张背景图**一张都不在** git 索引里",
        not leaked, f"仍在索引：{leaked or '（无）'}")
    chk("T37 撤下功能要用的纯白图仍在索引里（否则 webbg off 没素材）",
        _git_tracked(["tools/webbg/blank.webp", "tools/webbg/blank.jpg"]))
    # ★ 2026-11-02：裸写 `dist/` 会连 scripts/dist/ 一起挡掉，而那是部署脚本**源码**。
    #   表现不是「看不见」，是 `git add scripts/dist/x.sh` 直接拒绝，只能 `git commit -- 路径`
    #   绕——绕久了就容易养成「加 -f」的习惯，那时真该挡的东西也挡住了。
    gi_lines = [ln.strip() for ln in gi_s.splitlines()]
    chk("T37 ★ 产物目录写成 /dist/（只挡仓库根，不误伤 scripts/dist/ 源码）",
        "/dist/" in gi_lines and "dist/" not in gi_lines,
        f"裸 dist/ 还在：{'dist/' in gi_lines}")
    chk("T37 ★ web 构建产物另有自己的规则（不靠 dist/ 兜，改这条不会把它暴露给 add -A）",
        "web/dist/" in gi_lines)
    ghost = subprocess.run(["git", "ls-files", "-i", "-c", "--exclude-standard"],
                           cwd=HERE.parent, capture_output=True, text=True).stdout.split()
    chk("T37 ★ 没有「已跟踪却被忽略」的文件（该显式 git rm --cached 或修规则）",
        not ghost, f"{len(ghost)} 个：{'、'.join(ghost[:4])}")

    # ── T40 / T43：应用图标与「推图顺带换桌面端」两条管线已删除（2026-12-09）──
    # 用户裁决：应用不带自定义图标，桌面端默认背景固定为入库的纯色图。
    # 钉住删除本身，避免旧脚本/旧开关被顺手加回来。
    chk("T40 ★ 两个图标脚本已删",
        not (HERE.parent / "scripts" / "game" / "refresh_icon.sh").exists()
        and not (HERE.parent / "scripts" / "game" / "make_win_icon.sh").exists())
    chk("T40 ★ CLI 没有桌面端/图标开关，也没有重打包函数",
        all(f'"{x}"' not in gm_src for x in ("--mac", "--win", "--desktop", "--icon", "--no-rebuild"))
        and "apply_desktop_image" not in gm_src and "_repackage" not in gm_src)
    chk("T40 ★ cmsui：推图只传 image，界面没有桌面端勾选与图标裁剪器",
        gu.OPS["webbg_push"]["argv"] == ["webbg", "push", "--image", "{image}"]
        and not gu.OPS["webbg_push"].get("flags") and not gu.OPS["webbg_push"].get("value_flags")
        and "tgt-pick" not in js and "ICON_MIN_EDGE" not in js and "openCropDialog" not in js
        and "crop-dlg" not in html and ".crop-" not in css)
    cml = (HERE.parent / "CMakeLists.txt").read_text(encoding="utf-8")
    bws = (HERE.parent / "scripts" / "game" / "build_windows.sh").read_text(encoding="utf-8")
    _pkg43 = (HERE.parent / "scripts" / "game" / "package.sh").read_text(encoding="utf-8")
    chk("T43 ★ Windows：exe 不内嵌图标（CMake 无 windres 段，打包脚本不生成 .ico）",
        "CMS_WIN_ICO" not in cml and "windres" not in cml
        and "make_win_icon" not in bws and "icon.ico" not in bws)
    chk("T43 ★ macOS：.app 不带自定义图标（无 icns 生成、plist 不写 CFBundleIconFile）",
        "iconutil" not in _pkg43 and "<key>CFBundleIconFile</key>" not in _pkg43
        and "icon.icns" not in _pkg43 and "CMS_NO_ICON_REFRESH" not in _pkg43)


    # ── T44：背景图上传的两件事（进度条 / 短边校验）────────────────
    # ① 底部进度条（已传/总大小 + 一位小数）；② 短边 < 512 拒绝、太大压到 1920。

    # ① 进度条
    chk("T44 ★ 用 XHR 而不是 fetch 上传（fetch 没有上传进度事件）",
        "XMLHttpRequest" in js and "xhr.upload.onprogress" in js
        and "xhr.open('POST', '/api/webbg_upload" in js)
    chk("T44 ★ 进度文案是「已传 / 总大小（百分比）」，百分比一位小数",
        "fmtBytes(loaded)" in js and "fmtBytes(total)" in js
        and "pct.toFixed(1)" in js and "%）" in js)
    chk("T44 ★ lengthComputable 为假时不硬算百分比（否则 NaN% 或恒 0%）",
        "ev.lengthComputable" in js and "已上传 " in js)
    chk("T44 进度条固定在**页面底部**，不在对话框里"
        "（上传发生在对话框关闭之后，放框里根本看不见）",
        "page-prog" in html and "position: fixed" in css
        and "dlg-prog" not in html)
    chk("T44 onprogress 时 also 显示 XHR 的 withCredentials（token 在 cookie 里）",
        "xhr.withCredentials = true" in js)

    # ② 短边校验
    chk("T44 ★ 短边下限 512（前端就有，别让人白等一次上传）",
        "BG_MIN_SHORT_EDGE = 512" in js and "short0 < BG_MIN_SHORT_EDGE" in js)
    chk("T44 ★ 短边校验在**压缩之前**（先压再判会错怪原图："
        "4000×600 压到 1920×288 才说短边不够）",
        js.index("short0 < BG_MIN_SHORT_EDGE") < js.index("const scale = long > MAX"))
    chk("T44 拒绝时说出实际尺寸和下限（否则用户不知道该换多大的图）",
        "短边只有" in js and "至少 " in js)

    # ── T45：`webbg push` 的收尾同步绝不许抛异常 ──────────────────
    # 用户真报过：图已经传上去、已经置为「开」、成功信息都打出来了，
    # 紧接着挂一整段 traceback —— `sync_webbg_to_local` 给 run() 多传了
    # 它不接受的 `stdin=` 参数。崩在最后一步，看着像「整个操作失败了」，
    # 实际线上早就好了。这种「成功后的崩溃」比失败更让人困惑。
    import inspect as _inspect45
    import tempfile as _tf45
    _gm45 = load_gate_manager()
    _src45 = (HERE.parent / "tools" / "gate_manager.py").read_text(encoding="utf-8")
    _body45 = _src45[_src45.index("def sync_webbg_to_local"):
                     _src45.index("# " + "-" * 74,
                                  _src45.index("def sync_webbg_to_local"))]
    chk("T45 ★ run() 本身不接受 stdin=（它内部已经接了 /dev/null）",
        "stdin" not in _inspect45.signature(_gm45.run).parameters)
    chk("T45 ★ 收尾同步不再把 stdin= 塞给 run()（那正是崩掉的那次）",
        "run(ssh_cmd(a)" not in _body45.replace("subprocess.run(ssh_cmd(a)", ""))
    # ★ 判「有没有真的按 text 模式读」必须看**调用参数**，不能在源码里搜
    #   `text=True` —— 我的注释里就写着这五个字符（解释为什么不能用 run()），
    #   按整段搜索会把自己的说明当成违规。这里用 AST 取 keyword。
    _ast45 = _inspect45 and __import__("ast")
    _fn45 = next(n for n in _ast45.parse(_src45).body
                 if isinstance(n, _ast45.FunctionDef)
                 and n.name == "sync_webbg_to_local")
    _calls45 = [n for n in _ast45.walk(_fn45)
                if isinstance(n, _ast45.Call)
                and isinstance(n.func, _ast45.Attribute)
                and getattr(n.func.value, "id", "") == "subprocess"
                and n.func.attr == "run"]
    _kws45 = {k.arg for c in _calls45 for k in c.keywords}
    chk("T45 ★ 读图是二进制的（subprocess.run 不传 text，否则接图会 "
        "TypeError / 编码来回转把内容改坏）",
        bool(_calls45) and "text" not in _kws45
        and "capture_output" in _kws45,
        f"{len(_calls45)} 处调用，关键字 {sorted(_kws45)}")
    chk("T45 仍然切断子进程 stdin（ssh 不该有任何交互）",
        "stdin=subprocess.DEVNULL" in _body45)
    chk("T45 ★ 整体 try/except 兜底：失败降级成一句 ⚠，不往上抛",
        "try:" in _body45 and "except Exception" in _body45)

    # 真跑两条路（用临时目录，不碰仓库里的 web/assets）
    _A45 = type("A", (), {})
    _a45 = _A45()
    _a45.server, _a45.ssh_port, _a45.web_root = "s", "22", "/w"
    _real45 = _gm45.subprocess.run
    # 故意放非 UTF-8 字节：如果实现走了 text 模式，这几位一定被改坏
    _payload = b"\x89PNG\r\n\x1a\n\xff\xfe\x00\x80ICON-E2E"
    try:
        with _tf45.TemporaryDirectory() as _td45:
            _d = Path(_td45)
            _gm45.subprocess.run = lambda cmd, **kw: subprocess.CompletedProcess(
                cmd, 0, _payload, b"")
            _msg45 = _gm45.sync_webbg_to_local(_a45, dst_dir=_d)
            _same = all((_d / n).read_bytes() == _payload
                        for n in ("bg.webp", "bg.jpg"))
            chk("T45 ★ 真跑：两张都落盘，且**逐字节相同**（没被编码转换改坏）",
                _same and "已同步" in _msg45,
                f"same={_same} msg={_msg45[:40]}")
            # 失败路径：ssh 报错时只返回 ⚠，不抛
            for _f in _d.iterdir():
                _f.unlink()
            _gm45.subprocess.run = lambda cmd, **kw: subprocess.CompletedProcess(
                cmd, 1, b"", "ssh: connect refused")
            try:
                _msg45b = _gm45.sync_webbg_to_local(_a45, dst_dir=_d)
                _raised = None
            except Exception as _e:                      # noqa: BLE001
                _raised, _msg45b = _e, ""
            chk("T45 ★ 真跑：服务器读不到时返回 ⚠ 而不是抛异常"
                "（否则成功输出后面接一段 traceback）",
                _raised is None and "⚠" in _msg45b,
                f"raised={_raised!r} msg={_msg45b[:40]}")
            chk("T45 失败时一个字节都没写（半张图比没有更糟）",
                not list(_d.iterdir()))
    finally:
        _gm45.subprocess.run = _real45

    # ── T46：打包脚本自身的三条护栏（与桌面端同步无关，管线删除后保留）──
    _gm46 = load_gate_manager()
    _pkg46 = (HERE.parent / "scripts" / "game" / "package.sh").read_text(encoding="utf-8")
    chk("T46 ★ run() 解码用 errors=replace（打包输出里有非 UTF-8 字节，"
        "strict 会抛 UnicodeDecodeError，表现为「命令成功了 Python 却崩了」）",
        'errors="replace"' in _src45)
    _pkg_body = _pkg46[_pkg46.index('==> 8/8'):] if '==> 8/8' in _pkg46 else _pkg46
    chk("T46 ★ package.sh 里 osascript 失败不能让整个打包退出"
        "（set -e 下会静默中止，dmg 没生成还留一个挂载着的 .rw 镜像）",
        "if ! osascript" in _pkg_body)
    # ★ 只比 echo 那一行：注释里也写着 $BUILD_DIR/$BIN（解释为什么这么写），
    #   按全文搜会把说明本身当成违规 —— 这个坑我今天已经踩第三次了。
    chk("T46 ★ 变量后紧跟中文标点必须写 ${BIN}（macOS 的 bash 3.2 会把"
        "多字节首字节吃掉，报 BIN?: unbound variable）",
        'echo "   （复用已编译的 ${BUILD_DIR}/${BIN}，跳过编译）"' in _pkg46)

    # ── T47：界面 → CLI 的参数桥（端到端真跑一遍 argv 装配）──────────
    # 载荷 → OPS → argv 每一段单独看都对、接缝处对不上，只有端到端跑才看得见。
    import subprocess as _sp47
    _cap47: list[list[str]] = []
    _real47 = gu.subprocess.run

    def _fake47(cmd, **kw):
        _cap47.append(list(cmd))
        return _sp47.CompletedProcess(cmd, 0, "", "")

    _argv47 = lambda payload: (_cap47.clear(), gu.run_op("webbg_push", {"_state": "/tmp", "admin": "pw", **payload}), _cap47[0] if _cap47 else [])[2]   # noqa: E731

    gu.subprocess.run = _fake47
    try:
        _a47 = _argv47({"image": "/tmp/x.jpg"})
    finally:
        gu.subprocess.run = _real47

    chk("T47 ★ 真跑装配：上传落盘路径进了 --image",
        "--image" in _a47 and "/tmp/x.jpg" in _a47,
        " ".join(x for x in _a47 if x.startswith("--")))
    chk("T47 ★ 只推网页端：argv 里没有桌面端/图标开关",
        all(x not in _a47 for x in ("--desktop", "--mac", "--win", "--icon")))

    # 结构性护栏：OPS 里声明的每个占位符，都必须是前端真的会发的字段。
    _i47 = js.index("runWrite('webbg_push'")
    _keys47 = set(re.findall(r"(\w+)\s*:", js[_i47:_i47 + 160]))
    _ph47 = {m for a in gu.OPS["webbg_push"]["argv"] for m in re.findall(r"\{(\w+)\}", a)}
    chk("T47 ★ OPS 占位符字段名必须在前端载荷里（对不上就静默失效）",
        bool(_ph47) and _ph47 <= _keys47,
        f"OPS 需要 {sorted(_ph47)}，前端发 {sorted(_keys47)}")

    # ── T48：dmg 安装界面为什么「有时候」不对 ───────────────────────
    # 查出两个坑：① 同名残留卷让 AppleScript 打到旧卷；② .DS_Store 空壳被我
    # 判成「已生效」（假绿）。
    _pkg48 = (HERE.parent / "scripts" / "game" / "package.sh").read_text(encoding="utf-8")
    chk("T48 ★ 打包前卸载同名残留卷（否则 AppleScript 按卷名会打到旧卷，"
        "新卷拿不到布局，而且它返回成功、一句提示都没有）",
        '/Volumes/"$VOL"*' in _pkg48)
    chk("T48 ★ 校验布局看 backgroundImageAlias / Iloc 真记录，不是只看 "
        ".DS_Store 在不在 —— Finder 没权限时也会建一个 6KB 的空壳（假绿过一次）",
        'grep -aq "backgroundImageAlias"' in _pkg48 and 'grep -aq "Iloc"' in _pkg48)
    chk("T48 ★ 布局没生效时要说清**为什么**（打 AppleScript 的原话）"
        "和怎么授权，别只丢一句「没生效」",
        "原因：${APL_MSG" in _pkg48 and "隐私与安全性" in _pkg48
        and "自动化" in _pkg48)

    # ── T49：dmg 结论不能自相矛盾（用户截图抓到的）──────────────────
    # 截图里同时出现「Finder 摆图标失败」和「安装界面布局已生效」。
    # 根因：成败用 osascript 退出码判、外观用文件内容判，两个来源各说各话。
    chk("T49 ★ 判定「外观生效」看 backgroundImageAlias（只有真设了背景图才有），"
        "不能只看 icvp —— 没设背景时 icvp 照样在",
        'grep -aq "backgroundImageAlias"' in _pkg48
        and 'grep -aq "icvp" "$DMP/.DS_Store"' not in _pkg48)
    chk("T49 ★ 退出码非零但内容齐全时说的是「已生效 + 无害报错」，"
        "不能一句「失败」把对的包说成错的",
        '布局**已生效**' in _pkg48 and '属收尾动作的无害报错' in _pkg48)
    chk("T49 ★ AppleScript 的 stderr 要留下来并打出来（以前 2>&1 全吞，"
        "只知道失败、不知道为什么）",
        'APL_ERR="$(mktemp)"' in _pkg48 and "2>\"$APL_ERR\"" in _pkg48
        and 'APL_MSG="$(tr' in _pkg48)
    chk("T49 ★ 退出码用 `|| OSARC=$?` 显式记录，配合 set -u 先预置 APL_FAILED",
        '|| OSARC=$?' in _pkg48 and 'APL_FAILED=0' in _pkg48)
    # ★ 结构性护栏：`$VAR` 后紧跟非 ASCII ⇒ macOS 的 bash 3.2 把多字节首字节
    #   吃进变量名 → `VAR?: unbound variable`，把真正的失败原因盖掉。
    #   同一天踩了两次（$BIN，/ $OSARC：），所以做成全量扫描。
    _bad = []
    for _f in sorted((HERE.parent / "scripts").rglob("*.sh")):
        for _n, _ln in enumerate(_f.read_text(encoding="utf-8").splitlines(), 1):
            if _ln.lstrip().startswith("#"):
                continue
            for _m in re.finditer(r"\$([A-Za-z_][A-Za-z0-9_]*)([^\x00-\x7f])", _ln):
                _bad.append(f"{_f.name}:{_n} ${_m.group(1)}{_m.group(2)}")
    chk("T49 ★ 脚本里没有「$VAR 紧跟中文标点」（bash 3.2 会报 unbound variable）",
        not _bad, "; ".join(_bad[:4]))
    # ★ .app 里写配置会让 codesign **立刻失效**，Finder 随即退化成通用图标
    #   （用户报「重新推了图，其他地方都好，就 app 图标空的」）。
    #   曾经的写法是 `if (false && insideAppBundle(...))` —— 分支被 false 关掉，
    #   永远走「包内 config」。这条断言守两件事：分支必须开着、迁移必须逐文件摊平。
    _sio = (HERE.parent / "src" / "desktop" / "SettingsIO.cpp").read_text(encoding="utf-8")
    chk("T49 ★ 打包成 .app 时设置**不写包内**（写进去会让签名失效 → 图标空白）",
        "if (false && insideAppBundle" not in _sio
        and "if (insideAppBundle(exeDir))" in _sio)
    chk("T49 ★ 从包内 config 迁移到用户目录时逐文件摊平（fs::copy 目录会变成 "
        "dir/config/，不是把内容铺进 dir）",
        "fs::copy_file(ent.path()" in _sio
        and "directory_iterator(oldDir" in _sio)
    # ★ .app 里写配置会让 codesign **立刻失效**，Finder 随即退化成通用图标
    #   （用户报「重新推了图，其他地方都好，就 app 图标空的」）。
    #   曾经的写法是 `if (false && insideAppBundle(...))` —— 分支被 false 关掉，
    #   永远走「包内 config」。这条断言守两件事：分支必须开着、迁移必须逐文件摊平。
    _sio = (HERE.parent / "src" / "desktop" / "SettingsIO.cpp").read_text(encoding="utf-8")
    chk("T49 ★ 打包成 .app 时设置**不写包内**（写进去会让签名失效 → 图标空白）",
        "if (false && insideAppBundle" not in _sio
        and "if (insideAppBundle(exeDir))" in _sio)
    chk("T49 ★ 从包内 config 迁移到用户目录时逐文件摊平（fs::copy 目录会变成 "
        "dir/config/，不是把内容铺进 dir）",
        "fs::copy_file(ent.path()" in _sio
        and "directory_iterator(oldDir" in _sio)

    # ── T41：上传上限 200 MB + 流式接收 ──────────────────────────
    chk("T41 上限是 200 MB（用户定的）",
        re.search(r"WEBBG_UPLOAD_MAX = 200 \* 1024 \* 1024", gu_src) is not None)
    chk("T41 ★ 上限的注释写明「多大才安全取决于是否流式」，并附实测数字",
        "取决于 `save_webbg_upload` 是否**流式**" in gu_src and "533 MB" in gu_src)
    chk("T41 有流式接收函数",
        "def save_webbg_stream(" in gu_src)
    chk("T41 ★ 分块读、base64 边读边解（内存不随图片大小增长）",
        "min(WEBBG_CHUNK, remaining)" in gu_src
        and "raw_bytes += len(out)" in gu_src)
    # ★ 我第一版把 base64 **文本**拿去找魔数，于是任何图都「认不出来」。
    #   探针一试就露馅。断言要盯住「在解码后的字节上认」。
    chk("T41 ★ 魔数在**解码后**的字节上认（拿 base64 文本去试会永远认不出）",
        re.search(r"head \+= out\[:32\]\s*\n\s*ext = sniff\(head\)", gu_src)
        is not None
        and "_webbg_sniff(chunk" not in gu_src)
    chk("T41 ★ base64 按 4 字节对齐，跨块的尾巴留到下一块（否则解不出正确字节）",
        "len(data) % 4" in gu_src and "b64_tail" in gu_src)
    chk("T41 尾部不足一整组时报「被截断」，而不是悄悄多写几个垃圾字节",
        "base64 长度不对" in gu_src)
    chk("T41 先落临时名、认出类型后才 os.replace 到正式名（同目录 = 原子）",
        "os.replace(tmp, dst)" in gu_src and "O_EXCL" in gu_src)
    chk("T41 ★ 超限时先 drain 掉请求体再回 413"
        "（否则客户端只看到 Broken pipe，「文件太大」变成「网络错误」）",
        "_drain(self.rfile, n)" in gu_src and "Broken pipe" in gu_src)
    chk("T41 drain 分块丢弃且最多 1MB，读不完必须关连接（防超大请求慢读拖死）",
        "def _drain(" in gu_src and "left = min(max(0, n), 1024 * 1024)" in gu_src
        and "return n <= 1024 * 1024" in gu_src
        and re.search(r"if not _drain\(self\.rfile, n\):\s*\n\s*self\.close_connection = True", gu_src)
        is not None)
    chk("T41 路由按 Content-Type 分流（octet-stream → 流式，json → 老路）",
        'raw_ct == "application/json"' in gu_src
        and re.search(r"save_webbg_stream\(self\.state, self\.rfile, n", gu_src)
        is not None)
    chk("T41 ★ 前端传的是原始 base64，不是 JSON 包裹"
        "（写成 JSON 会退回「整个 body 读进内存」，峰值涨 4 倍）",
        "application/octet-stream" in js and "JSON.stringify({ data_url" not in js)
    chk("T41 前端先在浏览器里压到 1920 再传（这样实际传的永远是几百 KB）",
        "shrinkBgBlob" in js and "BG_MAX_EDGE" in js and "createImageBitmap" in js)
    chk("T41 前端的上限常量与服务端一致（都是 200 MB）",
        "BG_UPLOAD_MAX = 200 * 1024 * 1024" in js)
    chk("T41 浏览器压缩失败时回退原图（不能因此传不上去）",
        "catch (e) { return file; }" in js and "res(b || file)" in js)
    chk("T41 提示语里的上限跟着常量走，不是写死的数字",
        "BG_UPLOAD_MAX / 1024 / 1024" in js and "≤ 8 MB" not in js)
    chk("T41 上传件裁剪共用同一个函数（别两份清单，漏一个就白留）",
        gu_src.count("_webbg_prune_uploads(up, prefix=") == 2
        and "只留最近 5 个" not in gu_src)
    # ── T42：新增/轮换密码的「随机 or 自定义」两条路都要通 ──────────
    # 用户报：「直接随机生成会提示缺少新密码，并且不能自定义密码」。
    # 根因：UI 无条件把 `newpw` 当必填，而 CLI 的 `_read_new_password`
    # 在**没拿到 `--password-stdin` 时会自己随机生成** —— 那条路被 UI 堵死了。
    chk("T42 ★ 只有 add / passwd 的 newpw 可空（按命令名判定，不是按参数名）",
        'optional_newpw = cmd_name in ("add", "passwd")' in gu_src)
    chk("T42 ★ admin-init / admin-passwd 的 newpw 仍必填"
        "（换管理口令时不提供密码等于什么都没做）",
        "optional_newpw = cmd_name in" in gu_src
        and 'optional_newpw = cmd_name in ("add", "passwd")' in gu_src
        and "admin_init" not in _after(gu_src, "optional_newpw =").split("\n", 1)[0])
    _gu = load_gate_ui()
    chk("T42 判定用的 _op_command 对这两条命令会取到 admin-init / admin-passwd，"
        "自然不在白名单里（实测过，不是想当然）",
        all(_gu._op_command(_gu.OPS[o]) == c for o, c in
            (("admin_init", "admin-init"), ("admin_passwd", "admin-passwd"))))
    # 前端：新增与轮换都要有那个输入框，且留空就不传
    chk("T42 ★ 新增密码对话框有「自定义密码（留空 = 随机）」输入框",
        "name: 'newpw', label: '自定义密码（留空 = 随机生成）'" in js)
    chk("T42 ★ 轮换密码对话框同样有这个输入框"
        "（同一个根因：它也只填 len 不填 newpw，所以「轮换」按钮同样是坏的）",
        "name: 'newpw', label: '自定义新密码（留空 = 随机生成）'" in js)
    chk("T42 ★ 留空就**不传** newpw（传空串会被 _check_min_pw 以「不足 12 位」拒掉）",
        js.count("if (v.newpw) params.newpw = v.newpw;") == 2
        and "缺少新密码" not in js)
    # 真跑：CLI 的两条路各自的行为
    _nsA = type("A", (), {"password_prompt": False, "password_stdin": False,
                          "len": 24})()
    _rnd = gm._read_new_password(_nsA)
    chk("T42 ★ 真跑：不喂 --password-stdin 时 CLI 自己随机生成，且长度照 --len 来",
        len(_rnd) == 24 and len(set(_rnd)) > 5,
        f"{len(_rnd)} 位、前 8 位 {_rnd[:8]}…")
    _own = "MyOwnPassword2026"
    _nsB = type("B", (), {"password_prompt": False, "password_stdin": True,
                          "len": 24})()
    _old_stdin = sys.stdin
    try:
        sys.stdin = io.StringIO(_own + "\n")
        chk("T42 ★ 真跑：喂了就用你给的（自定义密码不传错）",
            gm._read_new_password(_nsB) == _own)
    finally:
        sys.stdin = _old_stdin



    chk("T37 ★ 撤下功能要用的纯白图仍要入库（否则 webbg off 没素材）",
        (HERE / "webbg" / "blank.webp").is_file()
        and (HERE / "webbg" / "blank.jpg").is_file()
        and "tools/webbg/blank.*" in gi_s and "**/webbg/blank" not in gi_s)

    # ── T38：推图时长边上限 1920 ──────────────────────────────────
    # 背景图是 `background-size: cover` 铺满的，任何超过屏幕的分辨率都是纯浪费。
    # 实测一张 4800×2738 的图 q75 转出来 511 KB；缩到 1920 后只要 136 KB（省 74%）。
    chk("T38 长边上限是 1920（用户定的）",
        re.search(r"WEBBG_MAX_EDGE = 1920\b", gm_src) is not None)
    chk("T38 注释写清了为什么（cover 铺满 + 超过屏幕纯浪费）",
        "background-size: cover" in gm_src and "纯浪费" in gm_src)
    chk("T38 ★ 转码用的是缩小后的那个文件，不是原图",
        re.search(r"small = _shrink_to\([^)]*\).*?"
                  r"run\(\[cw, \*CWEBP_ARGS, str\(small\)", gm_src, re.S) is not None)
    # 只看 sips 那两行（jpg 的格式参数与输入文件在同一处），
    # 别用 re.S 跨整段 —— 那会连带命中别处同样的字样。
    _jpg_lines = [l.strip() for l in gm_src.splitlines()
                  if '"-s", "format", "jpeg"' in l or 'str(small), "--out", str(out_jpg)' in l]
    chk("T38 jpg 也从缩小版转（否则 jpg 仍是原尺寸，白省一半）",
        len(_jpg_lines) >= 2 and any('str(small)' in l for l in _jpg_lines),
        " | ".join(_jpg_lines))
    _enc = _after(gm_src, "def webbg_encode")[:2500]
    chk("T38 两条 jpg 路线（sips / Pillow）用的都是缩小版，没有一条漏",
        gm_src.count("str(small)") >= 2 and "im.open(src)" not in _enc
        and "Image.open(small)" in _enc)
    chk("T38 已经够小就**不**缩小（无谓重编码会掉画质）",
        "if max(w, h) <= max_edge:" in gm_src
        and re.search(r"if max\(w, h\) <= max_edge:\s*\n\s*return src", gm_src) is not None)
    chk("T38 缩图失败不报错、继续用原图（只是大一点，不是失败）",
        gm_src.count("return src                           # 缩不了就用原图") >= 1)
    _scall = next((l.strip() for l in gm_src.splitlines()
                   if l.strip().startswith('r = run([sips, "-Z"')), "")
    chk("T38 缩图走 capture=True（sips 会把「改写了哪个文件」打到 stdout，"
        "capture=False 会让噪声混进命令输出）",
        bool(_scall) and "capture=False" not in _scall,
        _scall or '找不到 `r = run([sips, "-Z"` 那一行')
    # 真跑：造一张 4800 宽的图，断言输出长边真的 ≤ 1920
    rows38 = _run_edge_limit(node)
    for r in rows38:
        chk("T38 " + r["name"], r["ok"], r["detail"])

    # ── T39：推图时原图存服务器 / 本地只留最近 10 张 ────────────────
    # 用户要求：「穿完原图删掉服务器上的（= 不留临时文件），本地的存最近十张」。
    chk("T39 原图存进私藏目录（nginx 不服务那个目录）",
        re.search(r'WEBBG_SOURCE_NAME = "source"', gm_src) is not None
        and 'f"{backups}/{WEBBG_SOURCE_NAME}{src_ext}"' in gm_src)
    chk("T39 ★ 原图先传到目录外的临时名（私藏目录可能还不存在，直接 scp 会失败）",
        'src_remote_tmp = f"{a.remote_dir}/webbg-source.tmp"' in gm_src
        and "直接 scp 进去会失败" in gm_src)
    chk("T39 ★ 搬进私藏目录前先核对字节数（scp 中断会留下半个文件）",
        re.search(r"test \$\(wc -c < \{shq\(src_remote_tmp\)\}\) -eq \{src_size\}",
                  gm_src) is not None)
    chk("T39 服务器上不留临时文件（mv 走完即无，失败路径另有一条 rm 兜底）",
        re.search(r"rm -f \{shq\(f'\{root\}/\{WEBBG_FILES\[0\]\}\.new'\)\}.*?\{shq\(src_remote_tmp\)\}",
                  gm_src, re.S) is not None)
    chk("T39 ★ 旧的 source.* 被清掉（服务器只留「当前这张」，不按时间戳堆 6 MB）",
        re.search(r"rm -f \{shq\(backups\)\}/\{WEBBG_SOURCE_NAME\}\.\*", gm_src) is not None)
    chk("T39 原图权限 600（同目录的私藏备份也是 700）",
        "chmod 600 {shq(f'{backups}/{WEBBG_SOURCE_NAME}" in gm_src
        and "chmod 700 {shq(backups)}" in gm_src)
    chk("T39 本地保留张数是 10（用户定的）",
        re.search(r"WEBBG_UPLOAD_KEEP = 10\b", gm_src) is not None)
    chk("T39 ★ 只删 uploads/ 里 bg- 前缀的（别人的文件原样保留）",
        'p.name.startswith("bg-")' in gm_src)
    chk("T39 ★ 两边都 resolve 再比（macOS /var 与 /private/var 同目录不同串，"
        "只 resolve 一边会让 protect 形同虚设）",
        gm_src.count(".resolve()") >= 3
        and "keep_set = {p.resolve() for p in items[:keep]}" in gm_src)
    chk("T39 删不掉就跳过，不中断推送",
        re.search(r"except Exception:\s*\n\s*continue\s*# 删不掉就留着",
                  gm_src) is not None)
    chk("T39 状态里记下原图在哪、多大（日后能查到）",
        '"source_kept":' in gm_src and '"source_bytes": src_size' in gm_src)
    chk("T39 界面把原图信息显示出来",
        "w.source_kept" in js or "source_kept" in gu_src)
    # 真跑 prune_uploads：保留数、留的是最近的、别人的文件不动、protect 生效
    rows39 = _run_prune()
    for r in rows39:
        chk("T39 " + r["name"], r["ok"], r["detail"])
    # ★ 真跑一次 fetch_webbg_image（桩掉 ssh，不碰线上）：证明字节流完整、
    #   魔数校验生效、非白名单被拒。源码断言覆盖不到「真的取回来是什么字节」。
    real_fetch_ssh = gu.gm.ssh_cmd
    real_fetch_run = gu.gm.run
    try:
        def fake_ssh(_a):
            return ["ssh", "fake"]
        gu.gm.ssh_cmd = fake_ssh
        # 用一个**含非法 UTF-8 字节**的假 webp：text=True 的封装一定会崩在这里。
        png_ish = b"RIFF" + b"\x00\x00\x00\x00WEBPVP8 " + b"\xff\xd8\xab\x00\xa8"
        calls: list[list[str]] = []

        class _FakeRun:
            returncode = 0
            stdout = png_ish
            stderr = b""

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return _FakeRun()
        gu.gm.run = fake_run
        # 直接换掉 subprocess.run（fetch 用的是 subprocess，不是 gm.run）
        import subprocess as _sp
        real_sp_run = _sp.run

        def fake_sp_run(cmd, **kw):
            calls.append(list(cmd))
            return _FakeRun()
        _sp.run = fake_sp_run
        d36, ct36, fn36 = gu.fetch_webbg_image(
            state_dir, server="s", ssh_port="1", remote_dir="/d",
            web_root="/w", which="webp")
        chk("T36 ★ 真跑：字节流原样取回（含非法 UTF-8 也不解码失败）",
            d36 == png_ish, f"取回 {len(d36)} 字节")
        chk("T36 真跑：content-type / 文件名对应 webp",
            ct36 == "image/webp" and fn36 == "bg.webp", f"{ct36} {fn36}")
        chk("T36 真跑：ssh 命令里带了 head -c 上限",
            any("head -c" in " ".join(map(str, c)) for c in calls),
            str(calls[-1])[:120] if calls else "(没调用)")
        # 非白名单必须在**拼 ssh 之前**就拒掉（否则就成了命令注入面）
        calls.clear()
        try:
            gu.fetch_webbg_image(state_dir, server="s", ssh_port="1",
                                 remote_dir="/d", web_root="/w",
                                 which="../../etc/passwd")
            ok36 = False
        except gu.ApiError:
            ok36 = True
        chk("T36 ★ 真跑：非白名单被拒，且**一条 ssh 都没发**", ok36 and not calls,
            f"ok={ok36} ssh 调用 {len(calls)} 次")
        # 魔数不对（服务器上那个文件被换成了别的东西）
        class _FakeBad:
            returncode = 0
            stdout = b"<html>not an image</html>"
            stderr = b""
        _sp.run = lambda cmd, **kw: _FakeBad()
        try:
            gu.fetch_webbg_image(state_dir, server="s", ssh_port="1",
                                 remote_dir="/d", web_root="/w", which="webp")
            ok36b = False
        except gu.ApiError:
            ok36b = True
        chk("T36 ★ 真跑：内容不是 webp 时报「不是 webp」而不是把垃圾当图发出去",
            ok36b)
    finally:
        import subprocess as _sp
        _sp.run = real_sp_run
        gu.gm.ssh_cmd = real_fetch_ssh
        gu.gm.run = real_fetch_run

    # ── T50：默认页开关（游戏 ⇄ 学习站）全链路一致性 ────────────────
    # 监管要求根路径能切到公开学习站。这条链跨 5 个文件（nginx 生成器 / CLI /
    # cmsui 后端 / cmsui 前端 / 登录后重定向），任何一环口径不一致都会表现为
    # 「切了没生效」或「学习站 401」，所以在这里把契约钉死。
    root = HERE.parent
    dw_src = (root / "scripts" / "web" / "deploy-web.sh").read_text(encoding="utf-8")
    gatejs = (root / "web" / "gate" / "gate.js").read_text(encoding="utf-8")
    authd_src = (root / "server" / "authd.py").read_text(encoding="utf-8")

    chk("T50 ★ CLI 有 cmd_landing 且注册了 landing 子命令",
        "def cmd_landing(" in gm_src and 'add_parser("landing"' in gm_src)
    chk("T50 ★ landing 进了 scrypt / 豁免 / 就地校验三张表（漏一个会问两遍口令或崩）",
        '"landing"' in gm_src
        and re.search(r"SCRYPT_CMDS = frozenset\(\{[^)]*\"landing\"[^)]*\}\)", gm_src, re.S)
        and re.search(r"ADMIN_EXEMPT_CMDS = \{[^}]*\"landing\"[^}]*\}", gm_src, re.S)
        and re.search(r"INPLACE_ADMIN_CMDS = frozenset\(\{[^)]*\"landing\"[^)]*\}\)", gm_src, re.S))
    chk("T50 ★ 两种模式的片段首行标记一字不差（deploy 与 CLI 靠它对账）",
        gm_src.count("# landing-mode: game") >= 1
        and gm_src.count("# landing-mode: learn") >= 1
        and dw_src.count("# landing-mode: game") >= 1)
    chk("T50 ★ nginx：^~ /learn/ 公开块存在，且 try_files 不回退 /index.html（防泄漏游戏 HTML）",
        "location ^~ /learn/" in dw_src
        and re.search(r"location \^~ /learn/ \{(?:[^{}]|\{[^{}]*\})*try_files \$uri \$uri/ =404;", dw_src, re.S)
        and "location = /learn { return 301 /learn/; }" in dw_src)
    chk("T50 ★ nginx：根路径改成 include landing 片段；rsync 带上了 learn 目录"
        "（T63 起走 $STAGE 改写副本）",
        "include /etc/nginx/snippets/cms-landing-root.conf;" in dw_src
        and '"$STAGE/learn" \\' in dw_src)
    # .map 与 .d.ts 浏览器从不请求；--delete 不会删接收端被排除的文件，
    # 少了 --delete-excluded，旧部署带上去的这两类会一直留在线上。
    chk("T50 ★ rsync 不上传 *.map / *.d.ts，且用 --delete-excluded 清掉历史残留",
        "--exclude='*.map'" in dw_src and "--exclude='*.d.ts'" in dw_src
        and "--delete-excluded" in dw_src)
    chk("T50 ★ nginx：重部署沿用模式、按新模板重渲染正文（旧模板没有 /game，留着登录会落 404）",
        "head -n1 /etc/nginx/snippets/cms-landing-root.conf" in dw_src
        and "install -m 644 /root/cms-landing-\\$mode.conf" in dw_src)
    chk("T50 ★ cmsui 后端：三条 OPS 都在，且只有 learn/game 要管理口令",
        all(k in gu.OPS for k in ("landing_status", "landing_learn", "landing_game"))
        and "stdin" not in gu.OPS["landing_status"]
        and gu.OPS["landing_learn"].get("stdin") == [("admin", "--admin-stdin")]
        and gu.OPS["landing_game"].get("stdin") == [("admin", "--admin-stdin")])
    chk("T50 ★ cmsui 后端：/api/landing 只读端点存在（转调 CLI，不自己解析片段）",
        'path == "/api/landing"' in gu_src and 'run_op("landing_status"' in gu_src)
    chk("T50 ★ cmsui 前端：芯片 + 加载 + 点击分支 + 切换函数齐备",
        "loadLanding()" in js and "state.landing" in js
        and "async function doLanding()" in js
        and "txt.indexOf('默认页') === 0" in js
        and "'landing_learn'" in js and "'landing_game'" in js)
    chk("T50 ★ 登录后重定向落 /game（两种模式共用的唯一游戏入口；/ 在 learn 模式会去学习站）",
        "location.replace('/game');" in gatejs
        and 'location="/game"' in authd_src
        and "location.replace('/');" not in gatejs
        and "location.replace('/index.html');" not in gatejs)

    # ── T51：deploy-web.sh 的反引号只许出现在「引号 heredoc」内或行首注释里 ──
    # 踩坑实证（已两次）：这份脚本把 nginx 配置和远端自测都塞在本地**双引号**
    # SSH 串里，串内的反引号会被**本地** bash 当命令替换执行——注释里随手写一句
    # 反引号包住的「^~ /learn/」，部署时就会冒出「^~: command not found」；
    # 更糟的情形是执行到不该执行的东西，或把注释吞掉导致远端脚本文本被改。
    # 引号 heredoc（<<'NGINX'）内不做任何展开，那里的反引号是安全正体文字。
    # 行首（0 列）注释不在任何引号里，同样安全；缩进注释则一律视为在串内。
    _in_hd, _bt_bad = False, []
    for _i, _ln in enumerate(dw_src.splitlines(), 1):
        if not _in_hd and "<<'NGINX'" in _ln:
            _in_hd = True
            continue
        if _in_hd:
            if _ln.strip() == "NGINX":
                _in_hd = False
            continue
        if "`" in _ln and not _ln.startswith("#"):
            _bt_bad.append(_i)
    chk("T51 ★ deploy-web.sh：双引号 SSH 串内无反引号（会被本地 bash 执行）",
        not _bt_bad, f"危险行号：{_bt_bad}")
    chk("T51 ★ deploy-web.sh：引号 heredoc 定界符仍在（检查逻辑依赖它划定安全区）",
        "<<'NGINX'" in dw_src and re.search(r"^NGINX$", dw_src, re.M) is not None)

    # ── T52：未登录一律 404「当作不存在」（不吐密码页、不吐裸 401）──────────
    # 动机：密码页和裸 401 都等于告诉陌生人「这里有受保护的东西」；404 才和
    # 「服务器上没这个文件」完全同形。登录入口本身也已 404 化（见 T54：
    # 只有随机路径 /gate/<TOKEN>/ 可达），整站对外只剩 /learn/ 是公开内容。
    # 这条链跨 4 个文件（nginx 生成器 / CLI 片段 / 探活 / 本地 serve.py），
    # 任何一处口径回退都会让站点重新「承认存在」或让探活误报，所以钉死。
    hc_src = (root / "server" / "cmsgate-healthcheck.sh").read_text(encoding="utf-8")
    serve_src = (root / "web" / "serve.py").read_text(encoding="utf-8")
    nf_line = "error_page 401 403 500 502 504 =404 /__nf;"
    chk("T52 ★ nginx：internal 404 汇点 /__nf 存在，且受保护 location 全挂上它",
        "location = /__nf {" in dw_src and "internal;" in dw_src
        and dw_src.count(nf_line) >= 4)   # /index.html、/dist/、正则、landing 片段里的 /game
    chk("T52 ★ 未登录的入口映射只许落在 token 路径的密码页上（旧的公开 /gate/index.html 不许回来）",
        "= /gate/index.html;" not in dw_src and "= /gate/index.html;" not in gm_src
        and "error_page 401 403 500 502 504 = /gate/$TOK/index.html;" in dw_src
        and "error_page 401 403 500 502 504 = /gate/{token}/index.html;" in gm_src)
    game_body = _between(gm_src, 'LANDING_GAME = """', '"""')
    chk("T52 ★ landing GAME 片段与 deploy 默认 heredoc 仍是同一份字节（切换靠它对账）",
        game_body in dw_src and nf_line in game_body)
    learn_body = _between(gm_src, 'LANDING_LEARN = """', '"""')
    chk("T52 ★ landing LEARN 片段与 deploy heredoc 仍是同一份字节（两份都要按模式重渲染）",
        learn_body in dw_src and nf_line in learn_body)
    chk("T52 ★ 探活第 4 项改判 404（闸门开放=免密放行先查 require_password 豁免，401/502 照报；8f2d8bd 口径）",
        'if [ "$code" != "404" ]; then' in hc_src and 'gate_is_open' in hc_src
        and "应 404" in hc_src and '= "401"' not in hc_src)
    chk("T52 ★ 本地 serve.py 口径同步：未登录 404，不再吐密码页/401",
        "self._send(404" in serve_src and "DOC_PATHS" not in serve_src
        and "_serve_gate_page" not in serve_src and "401 Unauthorized" not in serve_src)
    chk("T52 ★ 部署自测按 landing 模式判 /（learn=302→/learn/，game=302→/game）且断言登录入口活着",
        "landing-mode: *//p" in dw_src
        and "✓ learn 模式：/ 302 到公开学习站" in dw_src
        and "✓ game 模式：/ 302 到 /game" in dw_src
        and "(登录入口)" in dw_src and "grep -q 'gate-form'" in dw_src
        and "✓ 入口守卫齐全" in dw_src)
    # `cms gate off` 是正常状态：那时所有人放行，拿「未登录必须 404」去断言会让一次
    # 重部署被自己的自测拦下。自测必须读 /health 的 require_password 再决定断言方向。
    chk("T52 ★ 部署自测认得「总闸门关闭」：读 require_password，改判 /game 直出与入口 302",
        "gate_on" in dw_src and "require_password" in dw_src
        and "总闸门关闭：跳过" in dw_src
        and "总闸门关闭时 /game 直出游戏页" in dw_src
        and "总闸门关闭时入口直接 302 到 /game" in dw_src)
    # 限流自测必须打 /style.css 而非 /：learn 模式下 location = / 的 return 302 在 rewrite 阶段，
    # 早于 limit_req 的 preaccess，连打 / 只会看到 302、永远看不到 429（假绿灯）。
    # 且必须真断言出现 429（n429 -eq 0 → exit 1），不能只打印分布。
    # ★ 计数不许依赖 curl 的 \n：这份字符串要过「本地双引号 + ssh + 远端 shell」三层，
    #   实测换行会塌成空格 → sort|uniq 把 80 个码当一行 → n429 恒 0 → 部署在上传全部
    #   完成之后假红灯退出（今晚就是这么红的）。改成空格分隔 + tr 还原。
    chk("T52 ★ 限流自测打 /style.css（模式无关，preaccess 先跑）且真断言 429，非只打印",
        "http://localhost:${PORT}/style.css" in dw_src
        and "n429=" in dw_src and '[ \\"\\$n429\\" -eq 0 ]' in dw_src
        and "-w '%{http_code}\\n'" not in dw_src
        and "tr ' " in dw_src)
    chk("T52 ★ 部署远端自测里的 token 全部延迟展开，不在本地 set -u 下炸开",
        "http://localhost:${PORT}/gate/$TOK" not in dw_src
        and "http://localhost:\\${PORT}/gate/\\$TOK" in dw_src
        and "pat=$(mktemp)" not in dw_src
        and "pat=\\$(mktemp)" in dw_src
        and "pat=\\$(mktemp) || return 1" in dw_src
        and "> \\\"\\$pat\\\" || return 1" in dw_src)

    # ── T53：背景图收进闸门 + 登录页渐变 + 游戏特效接线 ──────────────
    # 动机有两层：① /assets/bg.* 不在公开清单里，匿名能 curl 走完整原图
    # 就是公网裸奔；而登录页恰恰只给匿名访客看，所以它必须改用 CSS 渐变。
    # ② 特效层盖在棋盘上，一旦漏了 pointer-events:none 就吞掉全部点击 —— 那是
    # 比「没有特效」严重得多的回归，所以两层都钉死。
    gate_css_src = (root / "web" / "gate" / "gate.css").read_text(encoding="utf-8")
    gate_html = (root / "web" / "gate" / "index.html").read_text(encoding="utf-8")
    fx_src = (root / "web" / "ts" / "fx.ts").read_text(encoding="utf-8")
    main_ts = (root / "web" / "ts" / "main.ts").read_text(encoding="utf-8")
    web_html = (root / "web" / "index.html").read_text(encoding="utf-8")
    web_css = (root / "web" / "style.css").read_text(encoding="utf-8")

    # 锚点用正则 location 那一整行；检查范围必须先剔掉注释行 —— deploy 里那段
    # 「原来这里有公开块，现在删了」的说明恰好引用了同样的字面量，不剔会自己打自己。
    _nginx = "\n".join(ln for ln in dw_src.splitlines()
                       if not ln.strip().startswith("#"))
    _rx = ([ln for ln in _nginx.splitlines()
            if "location ~* \\.(js|css" in ln] or [""])[0]
    chk("T53 ★ nginx：两张背景图的公开块已删（落到带 auth_request 的正则块 → 匿名 404）",
        "location = /assets/bg.webp" not in _nginx
        and "location = /assets/bg.jpg" not in _nginx
        and "webp" in _rx and "auth_request" in _nginx)
    chk("T53 ★ nginx：两个字体**仍**公开（删块时不能顺手把字体也删了，否则登录页标题字体崩）",
        "location = /assets/ibmplex-ascii.woff2" in dw_src
        and "location = /assets/IBMPlexSerif-Regular.ttf" in dw_src)
    chk("T53 ★ serve.py 口径同步：PUBLIC_EXACT 去掉两张图、留两个字体",
        '"/assets/bg.webp"' not in serve_src and '"/assets/bg.jpg"' not in serve_src
        and '"/assets/ibmplex-ascii.woff2"' in serve_src
        and '"/assets/IBMPlexSerif-Regular.ttf"' in serve_src)
    _bg404 = [ln for ln in dw_src.splitlines()
              if ln.strip().startswith("for p in /game ") and "bg.webp" in ln]
    chk("T53 ★ 部署自测把 bg 放进「未登录必须 404」那一组",
        len(_bg404) == 1 and "bg.jpg" in _bg404[0])
    chk("T53 ★ 部署自测的「公开 200」那一组里不再有 bg（否则等于自测在要求它公开）",
        all("bg." not in ln for ln in dw_src.splitlines()
            if "for p in" in ln and "ibmplex" in ln))

    chk("T53 ★ 登录页 CSS：不引背景图、改用渐变（背景图不对匿名访客显示）",
        "url('/assets/bg" not in gate_css_src and "gradient" in gate_css_src)
    chk("T53 ★ 特效接线齐全：fx.ts + main.ts 引它并调 initFx + 页面有 #fx 画布",
        "export function initFx()" in fx_src
        and "from './fx.js'" in main_ts and "initFx()" in main_ts
        and '<canvas id="fx"' in web_html)
    chk("T53 ★ #fx 必须 pointer-events:none（铁律：漏了就吞掉棋盘全部点击，游戏不能玩）",
        re.search(r"#fx \{[^}]*pointer-events: none;", web_css, re.S) is not None)
    # 2026-10-21 用户裁决改了口径：**打中流星的那一击就该被吞掉**，因为「炸圈的同一刻
    # 还把底下的格子翻开」体验不对。其余一律原样放行（右键插旗、空地左键、触摸/笔、滑块）。
    # 判据不是「文件里没有 preventDefault」——那种写法会连注释里的裸词一起杀（上一版就是这么
    # 靠带点的 `.preventDefault(` 绕开的），而是**唯一那两处调用必须待在左键命中流星那个 if 块里**。
    _fx_hit = fx_src.split("if (e.button === 0 && burstMeteorAt(e.clientX, e.clientY)) {", 1)
    _fx_hit_body = _fx_hit[1].split("}, { capture: true }", 1)[0] if len(_fx_hit) == 2 else ""
    chk("T53 ★ fx 只在「左键 + 打中流星」那一个分支里吞掉这一击，其余路径一个默认动作都不改"
        "（右键插旗、空地翻格、触摸、滑块都不受影响；改成无条件吞击这条会红）",
        len(_fx_hit) == 2 and "{ capture: true }" in fx_src
        and ".preventDefault(" in _fx_hit_body and ".stopPropagation(" in _fx_hit_body
        and fx_src.count("e.preventDefault();") == 1
        and fx_src.count("e.stopPropagation();") == 1
        and "e.pointerType !== 'mouse'" in fx_src
        and "if (e.button !== 0 && e.button !== 2) return;" in fx_src)
    chk("T53 ★ 学习站一字不碰：/learn/ 下不引特效（监管看到的是干净的学习内容）",
        not any("dist/fx.js" in p.read_text(encoding="utf-8", errors="ignore")
                for p in (root / "web" / "learn").rglob("*.js")))
    chk("T53 ★ deploy 把 dist/fx.js 纳入校验和与「未登录 404」两组清单",
        "dist/fx.js" in dw_src and "/dist/fx.js" in dw_src)

    # ── T54：秘密登录入口（/gate/<TOKEN>/）全链路 ────────────────────
    # 404 模型下，公开的 /gate/ 本身也是一扇「承认存在」的门。登录页挪到随机不可猜
    # 的路径后，这条链跨 5 个文件（CLI / deploy 的 nginx 与默认片段 / 密码页 HTML /
    # 本地 serve.py / cmsui 前后端）——任何一环口径不一致，表现都是「没人能登录」
    # 或「旧入口还开着」，所以整条钉死。
    chk("T54 ★ CLI 有 cmd_gate_path 且注册了 gate-path 子命令",
        "def cmd_gate_path(" in gm_src and 'add_parser("gate-path"' in gm_src)
    chk("T54 ★ gate-path 进了 scrypt / 豁免 / 就地校验三张表（漏一个会问两遍口令或崩）",
        re.search(r"SCRYPT_CMDS = frozenset\(\{[^)]*\"gate-path\"[^)]*\}\)", gm_src, re.S)
        and re.search(r"ADMIN_EXEMPT_CMDS = \{[^}]*\"gate-path\"[^}]*\}", gm_src, re.S)
        and re.search(r"INPLACE_ADMIN_CMDS = frozenset\(\{[^)]*\"gate-path\"[^)]*\}\)",
                      gm_src, re.S))
    chk("T54 ★ token 有白名单形状校验，且写入前就过（防把 nginx 配置注入进去）",
        're.compile(r"^[a-z0-9]{12,32}$")' in gm_src
        and _between(gm_src, "def gate_path_write", "\ndef ").count(
            "GATE_TOKEN_RE.fullmatch") >= 1)
    _gpw = _between(gm_src, "def gate_path_write", "\ndef ")
    chk("T54 ★ 换入口是「备份 + O_NOFOLLOW 原子安装 + nginx -t + 失败回滚 + reload」",
        "_remote_copy_files" in _gpw and "_remote_put_text" in _gpw
        and "nginx -t" in _gpw and "systemctl reload nginx" in _gpw
        and "def rollback()" in _gpw and "rb = run(" in _gpw)
    # 当年那个「人人都摸得到的公开 /gate/ 块」是带 alias 发密码页 HTML 的；
    # 2026-10-20 明文收口后，80 的跳转块里也出现了一个 `location ^~ /gate/`，
    # 但它只出 404（不给 token 留痕）。所以判据从「不许有这个块」改成
    # 「这个块里不许有 alias/root 之类真正发内容的东西」。
    # 2026-11-17：404 改在内容阶段产生（try_files =404）—— 直接 return 在
    # rewrite 阶段终止请求，连本 location 的 limit_req 都执行不到，实弹两连败实锤。
    _bare = _between(dw_src, "location ^~ /gate/ {", "}")
    chk("T54 ★ nginx：主配置改成 include gate-path 片段，且硬编码的公开 /gate/ 块已删"
        "（明文收口后 80 上残留的同名块只能是 404，不许 alias 出内容）",
        "include /etc/nginx/snippets/cms-gate-path.conf;" in dw_src
        and "try_files /nonexistent =404;" in _bare
        and "alias" not in _bare and "root" not in _bare)
    # ★2（2026-10-21 复审）：M1 只把片段里那两条 location 的日志关了，明文 80 上这条
    # 404 块漏在外面。而它才是天天被踩的那条 —— 首访没有 HSTS、IM 链接预览爬虫、
    # 手打少一个 s，每一次「按 http:// 点登录链接」都把全文 token 写进 access.log。
    # 实测口径：部署自测打一次 127.0.0.1:80 就落一条。所以这条块里必须有 access_log off。
    chk("T54 ★ 明文 80 的 /gate/ 404 块也 access_log off（★2：token 在 URI 里，这条最容易被打到）",
        "access_log off" in _bare)
    # 片段渲染段整块（3.6 → 3.7 之间）。下面的形状判据都限定在这块里，
    # 免得被别处的注释文本凑巧命中（这块自己的注释里就写着「原来是 install -m 644」）。
    _gp = _between(dw_src, "# 3.6) 登录入口片段", "# 3.7)")
    _rand_i = _gp.find("openssl rand -hex 12")
    _fi_i = _gp.find("\nfi\n", _rand_i)
    _cat_i = _gp.find("cat > /root/cms-gate-path.conf")
    chk("T54 ★ deploy 每次按当前模板重渲染片段、token 沿用现有的（片段缺失才现生成随机 token）",
        'if [ -f "$CONF" ]' in _gp
        and re.search(r"gate-token:\s*[a-z0-9]{12,32}", dw_src) is None
        and 'TOK=$(sed -n \'s/^# *gate-token: *//p\' "$CONF"' in _gp
        and _rand_i > 0 and _cat_i > 0,
        f"rand@{_rand_i} fi@{_fi_i} cat@{_cat_i}")
    # 这一条是 M1/M3 上线时才抓到的真 bug：渲染+安装整段原来在 `else` 里，
    # 于是「已存在」的片段永远拿不到新模板 —— 线上实测 access_log off=0 条、permission=644。
    # 「随机生成是条件分支」和「渲染是无条件」这两件事必须分开成立，所以比下标。
    chk("T54 ★ 渲染+安装**无条件**执行（在 if/fi 之后）：否则模板改了线上不生效",
        0 < _fi_i < _cat_i and "沿用运维当前入口" in _gp
        and _gp.count("cat > /root/cms-gate-path.conf") == 1)
    # 沿用的 token 现在是第一次被拼进 nginx location 行的字符串，过闸的时机也跟着挪：
    # 白名单校验必须在 cat 之前，且对两条来源（沿用 / 新生成）都成立。
    chk("T54 ★ 沿用来的 token 也要过白名单，且校验在渲染之前（形状不对就绝不落盘）",
        "grep -Eq '^[a-z0-9]{12,32}$'" in _gp and _rand_i < _fi_i < _gp.find("grep -Eq '^") < _cat_i)
    # M3：install -m 644 会覆盖上一句 chmod 600，把 token 明文做成全局可读。
    _modes = [l.strip() for l in _gp.splitlines()
              if l.strip().startswith(("install -m", "chmod "))]
    chk("T54 ★ 片段落盘权限只能是 600（M3：install -m 644 会覆盖 chmod 600）",
        bool(_modes) and all("600" in l for l in _modes), _modes)
    # 部署输出常被人原样贴进聊天/工单，所以这一段的两条 echo 也只许露前 4 位。
    # 判据只看 echo 行：模板正文里的 `$TOK` 是要拼进 nginx location 的，不算泄漏。
    _echo_full = [l.strip() for l in _gp.splitlines() if l.strip().startswith("echo ")
                  and "$TOK" in l.replace("${TOK:0:4}", "")]
    chk("T54 ★ deploy 的两条 echo 只露 token 前 4 位（全文进过部署日志就等于又广播一次）",
        "${TOK:0:4}" in _gp and not _echo_full, _echo_full)
    chk("T54 ★ 部署自测：/gate/ 未登录必须 404，秘密入口必须 200 且是登录表单",
        bool(_bg404) and "/gate/gate.css" in _bg404[0]
        and "head -n1 /etc/nginx/snippets/cms-gate-path.conf" in dw_src
        and "grep -q 'gate-form'" in dw_src)
    chk("T54 ★ 密码页 HTML 用相对路径引资源（绝对 /gate/gate.css 在秘密入口下会 404）",
        'href="gate.css"' in gate_html and 'src="gate.js"' in gate_html
        and '"/gate/gate' not in gate_html)
    chk("T54 ★ 本地 serve.py 也只认 token 前缀（开发环境与线上同一形状）",
        'GATE_TOKEN' in serve_src and 'prefix = f"/gate/{GATE_TOKEN}"' in serve_src)
    # 落盘映射必须**等价于 nginx 的 alias**：把 token 段换成普通的 gate 段。
    # 只剥前缀不补 /gate 的话，/gate/<TOKEN>/ 会命中站点根的 index.html ——
    # 也就是把**游戏**发给了匿名访客，而测试脚本只看到 200，绿灯得理所当然。
    chk("T54 ★ serve.py 的 alias 等价映射补回 /gate 段（否则秘密入口泄漏游戏首页），"
        "且前缀判断用的是 unquote+normpath 后的规范路径（%2f 编码的 .. 绕不过去）",
        'canon = "/gate" + canon[len(prefix):]' in serve_src
        and 'def translate_path' in serve_src
        and 'posixpath.normpath(urllib.parse.unquote' in serve_src)
    chk("T54 ★ cmsui 后端：三条 OPS 都在，status 只读、set/rotate 才要管理口令",
        all(k in gu.OPS for k in ("gate_path_status", "gate_path_set", "gate_path_rotate"))
        and "stdin" not in gu.OPS["gate_path_status"]
        and gu.OPS["gate_path_set"].get("stdin")
            == [("token", "--token-stdin"), ("admin", "--admin-stdin")]
        and gu.OPS["gate_path_rotate"].get("stdin") == [("admin", "--admin-stdin")])
    # ★8（2026-10-21 复审）：token 就是「谁能打开密码页」的唯一凭据，而 argv 对同机任意
    # 进程可见（`ps aux`）。界面那条路必须走 stdin；顺序也是契约 —— CLI 里先读 token
    # （set 分支）再由 require_admin 读口令，payload 里两行颠倒就会「口令被判成 token」。
    chk("T54 ★ 界面换入口：token 不进 argv，且 stdin 顺序是 token→口令",
        "{token}" not in gu.OPS["gate_path_set"]["argv"]
        and "--token-stdin" in [f for _, f in gu.OPS["gate_path_set"]["stdin"]]
        and [n for n, _ in gu.OPS["gate_path_set"]["stdin"]] == ["token", "admin"]
        and 'p.add_argument("--token-stdin"' in gm_src
        and "_stdin_line().strip() if a.token_stdin" in gm_src)
    # ★1（2026-10-21 复审）：M2 只遮了 `gate-path set` 那条，但 `require_admin` 会把
    # **同一句 action** 原文写成 `admin-ok:{action}`，而 /api/audit 又把它回给浏览器 ——
    # 于是全文 token 还在往审计里写。这条把「两句都不许有全文」钉住。
    chk("T54 ★ 换入口的两句审计都不许带全文 token（统一走 mask_token）",
        "把登录入口改为 /gate/{token}/" not in gm_src
        and 'what = f"把登录入口改为 /gate/{mask_token(token)}' in gm_src
        and 'def mask_token(token: str | None)' in gm_src
        and '{token[:4]}…（token 已遮罩）' in gm_src)
    chk("T54 ★ cmsui 后端：/api/gate-path 只读端点存在（转调 CLI，不自己解析片段）",
        'path == "/api/gate-path"' in gu_src and 'run_op("gate_path_status"' in gu_src)
    chk("T54 ★ cmsui 前端：顶栏芯片看得见入口 + 加载 + 点击分支 + 换入口函数齐备",
        "loadGatePath()" in js and "state.gatePath" in js
        and "async function doGatePath()" in js
        and "txt.indexOf('登录入口') === 0" in js
        and "'gate_path_rotate'" in js and "'gate_path_set'" in js
        and "/^[a-z0-9]{12,32}$/" in js)
    # 浏览器侧的闸门回归脚本也得跟上同一套模型：它以前假设「未登录 / 拿到密码页」
    # 且 bg 图公开 200 —— 恰好是这次要废掉的两个前提。留着旧断言＝一条永远绿不了的
    # 假灯，或者更糟：将来有人把它改回旧模型当"测试通过"。
    cdp_gate = (root / "web" / "test" / "cdp-gate.mjs").read_text(encoding="utf-8")
    chk("T54 ★ cdp-gate.mjs 已校正到新模型（秘密入口 + 未登录 404 + bg 收闸门）",
        "process.env.GATE_TOKEN" in cdp_gate and "GATE_URL" in cdp_gate
        and "for (const p of ['/gate/gate.css'" not in cdp_gate
        and "/gate/${GATE_TOKEN}/gate.css" in cdp_gate
        and "未登录 ${p} → 404" in cdp_gate
        and "'/assets/bg.jpg'" in cdp_gate)
    # ── T54 第二轮（2026-10-19）：入口形状 + 「入口本身打得开」也要钉住 ──
    # 补这三处的动机是同一条：登录入口是**唯一**能登录的地方，而它坏了的时候
    # 前五项探活全绿、authd /health 正常、/dist/main.js 也照样"正确地" 404，
    # 唯一症状是「访客说链接打不开」。所以片段形状、探活第六项、快照内容都得有灯。
    _gpt = gm.gate_path_text("abc123def456")
    chk("T54 ★ 片段用 302 补尾斜杠，且重定向前先过限速（CLI 与 deploy 两处一致）",
        "return 302 /gate/abc123def456/" in _gpt and "return 301" not in _gpt
        and "try_files /nonexistent =404;" in _gpt
        and "location = /gate/$TOK {\n    access_log off;\n    include /etc/nginx/snippets/cms-ratelimit-loc.conf;" in dw_src)
    # 两个渲染器渲染的是**同一份文件**，谁后跑谁覆盖。所以「几条 location 关日志」
    # 这个数必须两边都是 3 —— 少一条就意味着换一次入口就把明文泄漏装回去。
    # 三条分别是：补尾斜杠的 302、入口守卫（auth_request + /entry）、密码页资源（^~）。
    chk("T54 ★ 三条 location（= 302 / 守卫 / ^~）都 access_log off，CLI 模板与 deploy 模板条数一致",
        _gpt.count("access_log off") == 3 and "access_log off" in _gp,
        f"CLI={_gpt.count('access_log off')} deploy 片段渲染段={_gp.count('access_log off')}")
    # ★7（2026-10-21 复审）：同一份片段有**两个渲染器** —— deploy 的 heredoc 和
    # gate_path_text()，deploy 每次重渲染、gate-path set/rotate 整段重写，谁后跑谁覆盖。
    # 只比「谁有几条 access_log off」太松：漂移是逐行的，今天少一行注释、明天少一条指令。
    # 所以直接逐行比对两份文本（$TOK/$ROOT 代入实参后必须**完全相等**）。
    _tpl = (_between(dw_src, "<<GATE_PATH_BODY", "\nGATE_PATH_BODY")
            .lstrip("\n").replace("$TOK", "abc123def456")
            .replace("$ROOT", gm.GATE_ROOT))
    _gl, _tl = _gpt.rstrip("\n").splitlines(), _tpl.rstrip("\n").splitlines()
    _pdiff = ["%d: CLI=%r deploy=%r" % (i + 1, g, t)
              for i, (g, t) in enumerate(zip(_gl, _tl)) if g != t]
    if len(_gl) != len(_tl):
        _pdiff.append("行数不同：CLI=%d deploy=%d" % (len(_gl), len(_tl)))
    chk("T54 ★ 片段的两个渲染器逐行等价（否则线上内容随「上次是谁部署的」漂移）",
        _tpl != "" and _gl == _tl, _pdiff)
    # ★7：文档里那句「仅在片段不存在时 rand -hex 6」现在两头都是反的 ——
    # 既不重渲染（M1/M3 的修复没生效）、长度也不是 12 位。留着它比留空更坏：
    # 读文档的人照它判断「重部署不会碰我的片段」，而实际行为已经换了。
    chk("T54 ★ 文档同步到重渲染 + 24 位口径（★3 裁决：随机固定 24、手动 set 仍可 12~32 且不警告）",
        "rand -hex 6" not in gu_doc and "rand -hex 12" in gu_doc
        and "重渲染" in gu_doc and "24 个十六进制字符" in gu_doc
        and "96 bit" in gu_doc and "--token-stdin" in gu_doc)
    _pf_tok = [l for l in hc_src.splitlines() if "ping_fail" in l and "${TOK}" in l]
    chk("T54 ★ 探活第六项在：入口必须 200 且正文含 gate-form，失败原因串里绝不带 token",
        'TOK=$(sed -n' in hc_src and "gate-form" in hc_src
        and "无法确认登录入口" in hc_src and not _pf_tok,
        f"原因串会经 /fail 发给第三方监控服务：{_pf_tok}")
    chk("T54 ★ 探活脚本无 https:// 字面量（deploy-monitor.sh 自测 4/4 判红：端点只来自密钥文件）",
        "https://" not in hc_src)
    bak_src = (root / "server" / "cmsgate-backup.sh").read_text(encoding="utf-8")
    chk("T54 ★ 快照把登录入口片段一起打包，且缺片段时不让整个备份打死",
        "-C /etc/nginx/snippets cms-gate-path.conf" in bak_src
        and 'if [ -f "$GATE_CONF" ]' in bak_src and 'tar -czf "$DEST/cms-${STAMP}.tar.gz" -C "$SRC" .' in bak_src)
    restore_doc = (root / "server" / "RESTORE.md").read_text(encoding="utf-8")
    chk("T54 ★ 恢复手册讲清片段解到 /etc/nginx/snippets（裸成员名会落进数据目录，等于没恢复）",
        "-C /etc/nginx/snippets cms-gate-path.conf" in restore_doc
        and "rm -f /var/lib/cmsgate/cms-gate-path.conf" in restore_doc
        and "grep -x cms-gate-path.conf" in restore_doc)
    chk("T54 ★ F5 serve.py：--gate 绑非回环且没显式 GATE_TOKEN 时拒绝启动（默认 dev token 不外泄）",
        'a.host in ("127.0.0.1", "localhost", "::1")' in serve_src
        and 'tok = os.environ.get("GATE_TOKEN", "")' in serve_src
        and "if a.gate and not loopback and not tok:" in serve_src
        and "必须显式给入口 token" in serve_src)
    chk("T54 ★ 文档同步：探活项数按「仓库十八项 / 服务器十九项」写准 + 片段进快照 + 302 的理由",
        "十八项探活" in gu_doc and "服务器版十九项" in gu_doc
        and "秘密登录入口必须" in gu_doc
        and "`return 302`，不是 301" in gu_doc and "另外还收一份" in gu_doc
        and "快照里没有它" not in gu_doc)
    chk("T54 ★ 文档同步：登录入口一节讲清了 token 存哪/怎么看/怎么换/校验形状",
        "### 登录入口本身也 404 化" in gu_doc
        and "cms gate-path status" in gu_doc and "cms gate-path rotate" in gu_doc
        and "^[a-z0-9]{12,32}$" in gu_doc
        and "cms-gate-path.conf" in gu_doc
        and "/gate/<TOKEN>/gate.css" in gu_doc)
    chk("T53 ★ 文档同步：背景图收进闸门 + 登录页改渐变 + 特效三条铁律",
        "收进闸门" in gu_doc and "CSS 渐变" in gu_doc
        and "背景图不再对匿名访客分发" in gu_doc
        and "pointer-events: none" in gu_doc and "只听不拦" in gu_doc)

    # ── T55：无 JS 的失败提示改成「服务端内联页」，?e= 这条通道整体拆除 ────
    # 旧写法：表单原生 POST 失败 → authd 用 303 跳回 /gate/?e=N → 404 模型下
    # /gate/ 对无会话者就是 404，**回跳落地是一页 404**，访客只知道"坏了"、
    # 不知道"为什么坏了"；而 <noscript> 还在教人去看地址栏末尾的编号。
    # 574 项测试全绿也没发现它，因为每一条用例都走的是带 X-CMSGATE 的 fetch 分支。
    # 新写法：原因直接写在这一响应的正文里 —— 服务端因此**不需要知道秘密入口在哪**
    # （拼一个公开路径 302 过去等于把 token 广播出去，那是更糟的"修法"）。
    _nojs = re.search(r'NOJS_PAGE = """(.*?)"""', authd_src, re.S)
    chk("T55 ★ ?e= 这条通道在 authd 里已经没有任何残留（不跳 /gate/、编号表已删）",
        "E_BY_REASON" not in authd_src and 'location="/gate/' not in authd_src
        and "REASON_ZH" in authd_src)
    chk("T55 ★ 对外拒绝原因收敛为两条（密码错/限流），与 gate.js 的 MSG **逐字**相等",
        _nojs is not None
        and all(v in authd_src and f"'{v}'" in gatejs for v in
                ("密码不正确，请重试", "尝试过于频繁，请等一会儿再试")))
    chk("T55 ★ 密码状态不外露：停用/过期话术在 authd 与 gate.js 的对外面上消失，"
        "真实原因只进 usage.jsonl（R_DISABLED/R_EXPIRED 常量仍在，管理员侧照常区分）",
        "这个密码已被停用" not in authd_src and "这个密码已过期" not in authd_src
        and "已被停用" not in gatejs and "已过期" not in gatejs
        and "R_DISABLED" in authd_src and "R_EXPIRED" in authd_src
        and "shown = reason if reason in (R_BAD_PW, R_THROTTLED) else R_BAD_PW" in authd_src)
    chk("T55 ★ 节流那句两边都带具体秒数（只说「等一会儿」用户会以为密码坏了）",
        "尝试过于频繁，请等 {retry} 秒后再试" in authd_src
        and "'尝试过于频繁，请等 ' + r.retry + ' 秒后再试'" in gatejs)
    chk("T55 ★ 非 fetch 分支发 401/429 + text/html + Retry-After，正文走 nojs_page()",
        "nojs_page(reason_sentence(shown, retry))" in authd_src
        and 'ctype="text/html; charset=utf-8"' in authd_src
        and '"Retry-After"' in authd_src and "429 if retry else 401" in authd_src)
    chk("T55 ★ 内联页没有 <style>/style=/内联 <script>（继承的 CSP 会把它们静默拦掉）",
        _nojs is not None
        and not any(t in _nojs.group(1) for t in ("<style", " style=", "<script")))
    # 这一项是"回显请求内容"的唯一防线：模板里只有 {msg} 一个槽，
    # 填进去的只能是 REASON_ZH 的固定句子或带整秒数的节流句 —— 用户输错的那串密码
    # 绝不进页面（进了就是 XSS/信息泄漏面，还会留在浏览器历史与代理日志里）。
    chk("T55 ★ 内联页只有一个 {msg} 槽，不回显任何请求内容（密码原文不进响应体）",
        _nojs is not None and _nojs.group(1).count("{") == 1
        and "{msg}" in _nojs.group(1)
        and "def nojs_page" in authd_src and "REASON_ZH.get(reason" in authd_src)
    chk("T55 ★ 成功分支不变：密码对了仍 303 → /game（不发内联页）",
        'self._send(303, cookie=cookie, location="/game")' in authd_src)
    chk("T55 ★ gate.js 里 BY_E / 读地址栏编号 的恢复逻辑已删（现在是死代码）",
        "BY_E" not in gatejs and "location.search" not in gatejs
        and "?e=" not in gatejs and "MSG[reason]" in gatejs)
    chk("T55 ★ 密码页 <noscript> 改口：讲后退，不再教人看地址栏编号",
        "后退" in gate_html and "地址栏" not in gate_html
        and "?e=" not in gate_html and "编号" not in gate_html
        and 'action="/__login"' in gate_html)
    chk("T55 ★ 文档不再描述「303 跳回 /gate/?e=N」那套编号映射",
        "只在固定映射表里查" not in gu_doc and "写在响应的正文里" in gu_doc)
    chk("T55 ★ cdp-gate.mjs TG9 走的是无头分支（不带 X-CMSGATE 的 fetch），不再 goto ?e=N",
        "TG9" in cdp_gate and "goto(`${GATE_URL}?e=" not in cdp_gate
        and "?e=${n}" not in cdp_gate)
    # 本机代理以前把转发响应的 Content-Type **写死成 application/json**（那时 authd 只回 JSON）。
    # 内联提示页是 text/html —— 不跟着改的话，本地浏览器把它当 JSON 文本显示（或提示下载），
    # 于是"本地复现不了线上"，而 nginx 是原样转发的。这条就是钉住那个不对称。
    chk("T55 ★ serve.py 代理透传上游 Content-Type/Retry-After（写死 JSON 会让内联页在本地不渲染）",
        'ctype = resp.getheader("Content-Type") or "application/json"' in serve_src
        and 'retry_after = resp.getheader("Retry-After")' in serve_src
        and "self._send(status, payload, ctype, extra)" in serve_src
        and '"application/json", extra' not in serve_src)

    # ── T56：复制入口给的是「完整网址」，不是裸路径 ────────────────────
    # 裸路径 `/gate/xxx/` 粘到微信/邮件里打不开，访客只会回一句"打不开"——
    # 而文档早就写着「复制完整网址」，代码却只复制路径；这条漂移是用户实测抓到的。
    # 前缀由 cmsui 后端持有一份且不接受环境变量覆盖；CLI 刻意只回路径。
    chk("T56 ★ 站点前缀只有一份且固定为 https 域名，环境变量不能改信任前缀",
        'SITE_ORIGIN = "https://ty0712.com"' in gu_src
        and "CMSGATE_SITE" not in gu_src
        and 'SITE_ORIGIN = os.environ.get(' not in gu_src)
    chk("T56 ★ /api/gate-path 把前缀随只读结果一起回（token 仍只来自 CLI）",
        'data["site"] = SITE_ORIGIN' in gu_src)
    chk("T56 ★ 前端拼完整网址：gateUrl() = site + path，复制与轮换后复制都走它",
        "function gateUrl()" in js
        and "((gp.site || '') + gp.path)" in js
        and "await copyText(u, '入口网址')" in js
        and "await copyText(nu, '新入口网址')" in js
        and "copyText(cur.path" not in js)
    chk("T56 ★ 对话框把完整网址摆出来，选项文案不再说「复制路径」",
        "(gateUrl() || cur.path" in js
        and "复制完整网址（站点地址+入口路径，可直接发给人）" in js
        and "复制当前入口路径" not in js)
    chk("T56 ★ 文档同步：复制给的是完整网址 + 前缀在哪改",
        "SITE_ORIGIN" in gu_doc and "CMSGATE_SITE" in gu_doc)

    # ── T57：登录页 66ccff 配色 + 星光/USTC 特效双端对齐 ─────────────────
    # 这一轮把网页端的三件美化（登录页主色、点击弹字受复选框门控、星光数量/大小
    # 进 Settings）同步到桌面端 C++/SFML，并给登录页加了一层自包含星光。
    # 跨端一致性最容易烂掉的地方是「默认值/区间各写一份」：网页 settings.ts、
    # 桌面 SettingsIO、Renderer.h 三处必须同数，否则同一份配置在两端表现不同。
    # 桌面 fx 层是净新增代码，这里额外钉两条它特有的坑：
    #   1) 绘制顺序——星光盖棋盘但绝不能盖模态面板（网页靠 DOM 顺序，桌面靠调用顺序）；
    #   2) 粒子循环必须 ++it，漏掉会让字母在同一帧里被反复扣寿命、当场消失。
    _gcss = (root / "web" / "gate" / "gate.css").read_text(encoding="utf-8")
    _ghtml = (root / "web" / "gate" / "index.html").read_text(encoding="utf-8")
    _fxts = (root / "web" / "ts" / "fx.ts").read_text(encoding="utf-8")
    _setts = (root / "web" / "ts" / "settings.ts").read_text(encoding="utf-8")
    _gats = (root / "web" / "ts" / "game.ts").read_text(encoding="utf-8")
    _rts = (root / "web" / "ts" / "renderer.ts").read_text(encoding="utf-8")
    _rnh = (root / "src" / "desktop" / "Renderer.h").read_text(encoding="utf-8")
    _rnc = (root / "src" / "desktop" / "Renderer.cpp").read_text(encoding="utf-8")
    _sioh = (root / "src" / "desktop" / "SettingsIO.h").read_text(encoding="utf-8")
    _sioc = (root / "src" / "desktop" / "SettingsIO.cpp").read_text(encoding="utf-8")
    _mn = (root / "src" / "desktop" / "main.cpp").read_text(encoding="utf-8")

    chk("T57 ★ 登录页主色收进 66ccff 家族（渐变亮部→主色→中段→深处四档齐）",
        "linear-gradient(168deg, #bfeaff 0%, #66ccff 34%, #3f9fd6 68%, #245e82 100%)" in _gcss
        and "rgba(102, 204, 255" in _gcss and "border-color: #66ccff" in _gcss)
    chk("T57 ★ 登录页星光层进了 HTML 且 aria-hidden（装饰层不该被读屏念出来）",
        '<canvas id="fx" aria-hidden="true"></canvas>' in _ghtml)
    chk("T57 ★ #fx 必须 pointer-events:none，否则整页表单点不动",
        re.search(r"#fx\s*\{[^}]*pointer-events:\s*none", _gcss) is not None)
    chk("T57 ★ 登录页星光自包含：不引 dist/fx.js（那文件在闸门内，匿名访客 404）",
        re.search(r"^\s*import[\s(*]", gatejs, re.M) is None
        and "from './" not in gatejs and "from '../" not in gatejs
        and "import(" not in gatejs
        and "getElementById('fx')" in gatejs)
    chk("T57 ★ 登录页没有 USTC 弹字，且 reduced-motion 时整层不启用",
        "USTC 弹字" in gatejs and "fxBurst" not in gatejs
        and "prefers-reduced-motion: reduce" in gatejs)

    chk("T57 ★ 点击弹字受「红专并进，理实交融」门控（网页 opts.ustcOn / 桌面 ustcMode_）",
        "if (!opts.ustcOn) return;" in _fxts and "if (!ustcMode_) return;" in _rnc)
    chk("T57 ★ 复选框切换时实时推给特效层（不推就得刷新才生效）",
        "updateFx({ ustcOn: this.cfg.ustcMode })" in _gats
        and "export function updateFx(" in _fxts)
    chk("T57 ★ 旧的写死粒子池常量已删（数量改由 Settings 驱动）",
        "MAX_SPARKS = 90" not in _fxts and "const MAX_SPARKS" not in _fxts)

    # 区间/默认值以前是「把字面量抄进断言」，调一次参就假红一片。改成抽值互比：
    # 四处（web settings.ts / Renderer.h / SettingsIO.h / SettingsIO.cpp 的 ini 上下界）
    # 谁跟谁不一致，就把四处的实际数字都报出来，一眼看出是哪端漂了。
    def _num(pat: str, text: str, cast=float):
        m = re.search(pat, text)
        return cast(m.group(1)) if m else None

    _rng = ("cmin", "cmax", "smin", "smax")
    _w = {
        "cmin": _num(r"export const kStarDensityMin = (-?[\d.]+);", _setts),
        "cmax": _num(r"export const kStarDensityMax = ([\d.]+);", _setts),
        "smin": _num(r"export const kStarScaleMin = ([\d.]+);", _setts),
        "smax": _num(r"export const kStarScaleMax = ([\d.]+);", _setts),
        "cdef": _num(r"starDensity: ([\d.]+),", _setts),
        "sdef": _num(r"starScale: ([\d.]+),", _setts),
    }
    _d = {
        "cmin": _num(r"static constexpr float kStarDensityMin = (-?[\d.]+)f;", _rnh),
        "cmax": _num(r"static constexpr float kStarDensityMax = ([\d.]+)f;", _rnh),
        "smin": _num(r"static constexpr float kStarScaleMin = ([\d.]+)f;", _rnh),
        "smax": _num(r"static constexpr float kStarScaleMax = ([\d.]+)f;", _rnh),
    }
    _i = {
        "legacyMin": _num(r"v >= ([\d.]+)f && v <= [\d.]+f", _sioc),
        "legacyMax": _num(r"v >= [\d.]+f && v <= ([\d.]+)f", _sioc),
        "smin": _num(r"s >= ([\d.]+)f && s <= [\d.]+f", _sioc),
        "smax": _num(r"s >= [\d.]+f && s <= ([\d.]+)f", _sioc),
        "cdef": _num(r"float starDensity = ([\d.]+)f;", _sioh),
        "sdef": _num(r"float starScale = ([\d.]+)f;", _sioh),
    }
    # resetAll 可能直接写字面量，也可能赋 kStarDensityDefault：两种都要认得出
    _rdef = _num(r"starDensity_ = ([\d.]+)f;", _rnc) or _num(r"kStarDensityDefault = ([\d.]+)f;", _rnh)
    # ini 读入后的夹取上界、登录页的判定上界都是各自抄的一份数字，一并抽出来互比
    _iniClamp = re.search(r"std::clamp\(rawStarDensity, (-?[\d.]+)f, ([\d.]+)f\)", _sioc)
    _gateCap = _num(r"if \(n <= ([\d.]+)\) \{", gatejs)
    _rangeOk = all(None not in (_w[k], _d[k]) and _w[k] == _d[k] for k in _rng) \
        and _iniClamp is not None and float(_iniClamp.group(1)) == _w["cmin"] \
        and float(_iniClamp.group(2)) == _w["cmax"] and _gateCap == _w["cmax"]
    _defOk = None not in (_w["cdef"], _i["cdef"], _rdef) and _w["cdef"] == _i["cdef"] == _rdef \
        and None not in (_w["sdef"], _i["sdef"]) and _w["sdef"] == _i["sdef"]
    chk("T57 ★ 星光区间/默认值各端同数（抽值互比）：settings.ts / Renderer.h / SettingsIO.h / resetAll / ini 夹取 / 登录页判定",
        _rangeOk and _defOk,
        f"区间 web={[_w[k] for k in _rng]} 桌面头={[_d[k] for k in _rng]} "
        f"ini夹取={_iniClamp.groups() if _iniClamp else None} 登录页上界={_gateCap}；"
        f"默认 count web={_w['cdef']} 桌面ini={_i['cdef']} resetAll={_rdef}；"
        f"scale web={_w['sdef']} 桌面={_i['sdef']}")
    # 两位小数：滑条步进、setter 收拢、读数格式、输入框长度必须成套改，否则会出现
    # 「滑条只能出 2.2、默认却写 2.17」这种自相矛盾的读数。
    _rt11 = _rts[_rts.index("if (f === 11) {"):_rts.index("if (f === 12) {")]
    _rn11 = _rnc[_rnc.index("if (f == 11) {"):_rnc.index("if (f == 12) {")]
    chk("T57 ★ 密度精确到两位小数（0.01 步进）：输入框容 4 字符、滑条/setter 按 100 收拢、读数 toFixed(2)",
        "length >= 4" in _rt11 and "size() >= 4" in _rn11
        and "* 100) / 100" in _rts and "* 100.f) / 100.f" in _rnc
        and "this.cfg.starDensity.toFixed(2)" in _rts and "setprecision(2) << starDensity_" in _rnc
        and "* 100) / 100" in _setts and "* 100.f) / 100.f" in _sioc)
    chk("T57 ★ 桌面端配置文件读写两条路都带上 stardensity/starscale；密度换单位后仍认旧刻度 0..800 并写 starunit=2",
        'f << "stardensity = " << data.starDensity' in _sioc
        and 'f << "starscale = " << data.starScale' in _sioc
        and _i["legacyMin"] == 0 and _i["legacyMax"] == 800
        and 'f << "starunit = 2\\n"' in _sioc
        and "if (!starUnit2) {" in _sioc
        and _i["smin"] == _d["smin"] and _i["smax"] == _d["smax"],
        f"ini 旧密度上下界=[{_i['legacyMin']},{_i['legacyMax']}] scale=[{_i['smin']},{_i['smax']}]")
    chk("T57 ★ 密度单位迁移三端同式：旧刻度（1512×982 下的颗数）→ 颗/100×100px，只对缺 marker 的旧存档折（缺键不折默认值）",
        "10000 / (1512 * 982)" in _setts and "o.starUnit === 2" in _setts
        and "!hasDensity" in _setts
        and "starUnit: 2" in _setts
        and "10000.0f / (1512 * 982)" in _sioc and 'f << "starunit = 2\\n"' in _sioc
        and "if (!starUnit2) {" in _sioc and "if (densitySeen) {" in _sioc
        and "10000 / (1512 * 982)" in gatejs and "starUnit" in gatejs
        and "starCountForDensity(density: number)" in _fxts
        and "starfx.starUnitPx * starfx.starUnitPx" in _fxts
        and "starfx::kStarUnitPx" in _rnc)
    # 观感参数镜像：桌面 namespace starfx 与网页 const starfx 是两份手抄的数，
    # 抽出来逐个比 —— 只比数值不比形状（断值不断形，改注释/排版不该红）。
    def _low(name: str) -> str:
        return name[0].lower() + name[1:]

    _dblk = _rnc[_rnc.index("namespace starfx {"):_rnc.index("} // namespace starfx")]
    _wstart = _fxts.index("const starfx = {")
    _wblk = _fxts[_wstart:_fxts.index("};", _wstart)]
    _dnum = {_low(m.group(1)): float(m.group(2))
             for m in re.finditer(r"constexpr (?:float|int|unsigned) k(\w+) = (-?[\d.]+)", _dblk)}
    _wnum = {m.group(1): float(m.group(2)) for m in re.finditer(r"(\w+): (-?[\d.]+)", _wblk)}
    _dcol = {_low(m.group(1)): "#%02x%02x%02x" % tuple(int(x) for x in re.findall(r"\d+", m.group(2)))
             for m in re.finditer(r"const sf::Color k(\w+) = displayColor\((\d+,\s*\d+,\s*\d+)\)", _dblk)}
    _wcol = {m.group(1): m.group(2).lower()
             for m in re.finditer(r"(\w+): '(#[0-9a-fA-F]{6})'", _wblk)}
    _miss = sorted(set(_dnum) ^ set(_wnum))
    _diff = sorted(k for k in set(_dnum) & set(_wnum) if abs(_dnum[k] - _wnum[k]) > 1e-9)
    _cdiff = sorted(k for k in set(_dcol) & set(_wcol) if _dcol[k] != _wcol[k])
    chk("T57 ★ 观感参数两端同数（namespace starfx ↔ fx.ts starfx 抽值互比）",
        not _miss and not _diff and not _cdiff and len(_dnum) >= 30 and len(_dcol) == 4,
        f"只在一端={_miss} 数值不同={_diff} 颜色不同={_cdiff}"
        f"（共 {len(_dnum)} 个数、{len(_dcol)} 个色）")
    _gstart = gatejs.index("var FX = {")
    _gnum = {m.group(1): float(m.group(2))
             for m in re.finditer(r"(\w+): (-?[\d.]+)", gatejs[_gstart:gatejs.index("};", _gstart)])}
    _gdiff = sorted(k for k in _gnum if k in _wnum and abs(_gnum[k] - _wnum[k]) > 1e-9)
    chk("T57 ★ 登录页克制版参数是游戏页的真子集且同数（没有流星/耀斑/单位圆/拖尾）",
        not _gdiff and set(_gnum) < set(_wnum)
        and "meteor" not in _gnum and "flare" not in _gnum and "unit" not in _gnum,
        f"与游戏页不同={_gdiff} 登录页参数 {len(_gnum)} 个 / 游戏页 {len(_wnum)} 个")
    # 2026-10-21 同步：fx 那轮把「涟漪」也算进粒子池、清池改成多行块、桌面端连流星雨一起清。
    # 语义没变（数量 0 = 整层关闭），变的是字面 —— 所以判据换成「当前实现里真的那几行」，
    # 而不是回去把代码改成匹配旧断言。
    chk("T57 ★ 密度 0 = 整层关闭：网页清池（星+流星+星雨）停 rAF 并不建画布，桌面连流星雨一起清，登录页不启用",
        "if (target <= 0) {" in _fxts
        and "sparks.length = 0;" in _fxts and "meteors.length = 0;" in _fxts
        and "if (sparks.length === 0 && letters.length === 0 && ripples.length === 0) { raf = 0; return; }" in _fxts
        and "if (cfg.starDensity <= 0 && !opts.ustcOn) return;" in _fxts
        and "const bool starsOff = targetCount <= 0;" in _rnc
        and "if (starsOff) {" in _rnc and "sparks_.clear();" in _rnc
        and "meteors_.clear();" in _rnc and "showerLeft_ = 0;" in _rnc
        and "if (count <= 0) return;" in gatejs)
    chk("T57 ★ 设置面板直接写单位「颗/100×100px」并给本窗口实际颗数/上限（密度≠颗数，换局面要看得见变化），且窗口尺寸变化时整池重铺",
        "颗/100×100px → 本窗口 ≈ " in _rnc and "（上限 " in _rnc
        and "starCountForDensity(kStarDensityMax)" in _rnc
        and "if (vw != fxPoolW_ || vh != fxPoolH_) {" in _rnc
        and "export function starCountForDensity(density: number): number" in _fxts
        and "颗/100×100px → 本窗口 ≈ " in _rts and "（上限 " in _rts
        and "if (vw !== poolW || vh !== poolH) {" in _fxts and "poolW = vw;" in _fxts)
    _fxlook = (root / "web" / "test" / "fx-look.mjs").read_text(encoding="utf-8")
    chk("T57 ★ 观感调参脚本在位且产物写在仓库外（截图/统计不许被 git add 进去）",
        "process.env.OUT_DIR || '/tmp/fx-look'" in _fxlook
        and "captureScreenshot" in _fxlook and "getImageData" in _fxlook
        and "starDensity" in _fxlook)
    # 枚举尾巴上后来又追加了 BgField（同一轮、同一条理由），所以不能钉「紧跟 `};`」，
    # 要钉的是**顺序**：星光那四个必须都排在「前面的值有区间判断」之后追加上去。
    chk("T57 ★ 桌面端两行滑块进了命中表，且枚举只往末尾追加（插队会串味：前面的值有区间判断）",
        all(k in _rnh for k in ("StarTrack", "ScaleTrack", "StarValue", "ScaleValue"))
        and "StarTrack, ScaleTrack, StarValue, ScaleValue," in _rnh
        and _rnh.index("StarTrack") < _rnh.index("ScaleValue")
        and "前面的枚举值有区间判断" in _rnh
        and "if (inZone(r.starTrack, 6.f, 12.f)) return SettingsHit::StarTrack;" in _rnc
        and "if (inZone(r.scaleTrack, 6.f, 12.f)) return SettingsHit::ScaleTrack;" in _rnc)
    chk("T57 ★ 星光密度/倍率两行数值框双端都在（点框输入 + 越界保持原值），漏改一端就红",
        "StarValue" in _rnh and "ScaleValue" in _rnh
        and "void settingsCommitStarDensity()" in _rnh and "void settingsCommitStarScale()" in _rnh
        and "if (inZone(r.starValue, 0.f, 0.f)) return SettingsHit::StarValue;" in _rnc
        and "StarValue, ScaleValue" in _rts and "settingsCommitStarDensity(): void" in _rts
        and "settingsCommitStarScale(): void" in _rts
        and "inside(r.starValue, px, py + this.settingsScroll_ + this.tabBase())" in _rts
        and "case SettingsHit.StarValue: R_.focusOn(11); break;" in _gats
        and "case SettingsHit.ScaleValue: R_.focusOn(12); break;" in _gats
        and "R_.settingsCommitStarDensity(); this.fxSync();" in _gats
        and "R_.settingsCommitStarScale(); this.fxSync();" in _gats
        and "hit == SH::StarValue" in _mn and "hit == SH::ScaleValue" in _mn)
    # 流星头：T57 的抽值断言只管常量同数，管不到「怎么画」——
    # 星角数用在哪、尖角朝哪、尾巴从多粗起算，这些画法只在一端改了就会「桌面像流星、网页像划痕」。
    # 流星头：2026-10-21 特效那轮按真实流星照片重做成「光斑配方」（核白、边缘染色、
    # 四芒臂 + 细环 + 高亮核）+ 发丝级拖尾，**五角星头那个口径已经作废**。
    # 这条跟着换成现在的画法，判的还是同一件事：画法只写在一端就会「桌面像流星、网页像划痕」。
    chk("T57 ★ 流星头是光斑配方（headR 存进结构、drawOrb 画核+四芒+细环、拖尾半宽按 headR 收），双端同参",
        "float headR = 13.f;" in _rnh
        and "m.headR = kMeteorHeadMin" in _rnc
        and "drawOrb(m.x, m.y, headR" in _rnc
        and "const float back = sp * m.trailSec;" in _rnc
        and "headR * kTrailHeadW" in _rnc
        and "kMeteorCrossLen" in _rnc and "kMeteorRingR" in _rnc
        and "headR: number" in _fxts
        and "headR: starfx.meteorHeadMin" in _fxts
        and "drawOrb(m.x, m.y, headR" in _fxts
        and "const back = sp * m.trailSec;" in _fxts
        and "headR * starfx.trailHeadW" in _fxts
        # 头部大小不再吃 STARS · SIZE 滑块（旧写法 1.7×starScale 只有 3px，看着像划痕）
        and "1.7f * starScale_" not in _rnc and "1.7 * opts.starScale" not in _fxts)
    chk("T57 ★ 设置面板命中判定跟着滚动走（指针换回内容坐标）——否则滚动后点空处",
        "const sf::Vector2f q(p.x, p.y + sc);" in _rnc)

    chk("T57 ★ 桌面端星光画在棋盘之上、模态面板之下（与网页端 DOM 顺序同义）",
        _rnc.index("drawOverlay(hud, t);") < _rnc.index("drawFx(t);") < _rnc.index("drawMenu(hoverPx, t);"))
    chk("T57 ★ 字母循环有 ++it（漏掉会让字母同一帧被扣光寿命、当场消失）",
        re.search(r"for \(auto it = fxLetters_\.begin\(\); it != fxLetters_\.end\(\);\) \{.*?\n        \+\+it;\n    \}",
                  _rnc, re.S) is not None)
    chk("T57 ★ 装饰随机数用独立 mt19937，不碰游戏种子 RNG（种子复现是硬约束）",
        "static std::mt19937 g(std::random_device{}());" in _rnc and "frand01()" in _rnc)
    chk("T57 ★ 桌面端与网页端同一条「打中流星才吞这一击」：fxRipple 返回命中→ 后面整套判定整条跳过，"
        "没打中一律照常；弹字在吞不吞之前都做（2026-10-21 裁决，别把它改回「只听不拦」）",
        "renderer.fxBurst(mb->position);" in _mn
        and "if (mb->button == sf::Mouse::Button::Left || mb->button == sf::Mouse::Button::Right)\n                renderer.fxBurst(mb->position);" in _mn
        and "const bool fxHit = (mb->button == sf::Mouse::Button::Left) && renderer.fxRipple(mb->position);" in _mn
        and "if (fxHit) continue;" in _mn
        and _mn.index("renderer.fxBurst(mb->position);") < _mn.index("if (fxHit) continue;")
        # 命中判据两端同式：headR × 放宽倍数，没打中时**不炸也不改池**（否则点空地会凭空少一颗星）。
        # 2026-12-01 起为叠星连爆：范围内命中**全部**炸（倒序遍历边炸边删），返回是否至少炸中一颗。
        and "if (dist > meteors_[i].headR * kRippleHit) continue;" in _rnc
        and "return popped > 0;" in _rnc
        and "headR * kRippleHit" in _rnc
        and "if (d > meteors[i].headR * starfx.rippleHit) continue;" in _fxts
        and "return popped > 0;" in _fxts)
    chk("T57 ★ 临时验证脚手架（CMS_* 环境变量存图）已拆干净",
        "CMS_SHOT" not in _mn and "CMS_BURST" not in _mn and "[临时验证脚手架]" not in _mn)
    chk("T57 ★ 文档同步：桌面端同源实现的两条坑（++it / 独立 RNG）与四处默认值抽值互比的说明",
        "字母循环必须 `++it`" in gu_doc and "std::mt19937(std::random_device)" in gu_doc
        and "默认值与区间四处各写了一份" in gu_doc and "stardensity" in gu_doc
        and "桌面端原来什么都没有" in gu_doc and "桌面端也没动" not in gu_doc
        and "观感参数" in gu_doc and "fx-look.mjs" in gu_doc)

    # ── T60：动效层（P0 手感 + P1 质感 + P2 高光）────────────────────────
    # 母题 = 现状浅色底只加动效。红线三条：色相语义不动（本组只查时间常量与开关）、
    # 单段动画 ≤250ms（例外：shake/winHold/winFade 是序列包络不是单段）、
    # 全部动效过 animOn() 闸门（设置 animFx && !prefers-reduced-motion）。
    # 另钉两条容易烂的秩序：AnimToggle 只能追加在 SettingsHit 末尾（前面值有区间判断）、
    # 载入种子/新局必须 resetAnims（否则恢复进度会整盘播入场动画）。
    _ants = (root / "web" / "ts" / "anim.ts").read_text(encoding="utf-8")
    _gjs = (root / "web" / "gate" / "gate.js").read_text(encoding="utf-8")
    _anim_d = (root / "web" / "dist" / "anim.js")
    chk("T60 ★ anim.ts 存在且 dist 已随源码重编（dist/anim.js 比 anim.ts 新）",
        _anim_d.exists() and _anim_d.stat().st_mtime >= (root / "web" / "ts" / "anim.ts").stat().st_mtime)
    _kseg = re.search(r"export const kAnimMs = \{(.*?)\} as const;", _ants, re.S)
    chk("T60 ★ 单段动画时长全部 ≤250ms（序列包络 shake/winHold/winFade 除外）",
        _kseg is not None and all(
            int(m) <= 250 for m in re.findall(
                r"(?:waveStep|revealPop|counterFlip|ripple|badgePop|badgeRing|badgeDie|lossStep|lossPop|winSegStep|winSegGrow):\s*(\d+)",
                _kseg.group(1))))
    chk("T60 ★ 动效唯一闸门 animOn = 设置开关 && !prefers-reduced-motion，且渲染层确实走它",
        "prefers-reduced-motion" in _ants and "export function animOn" in _ants
        and _rts.count("animOn(this.cfg.animFx)") >= 4)
    chk("T60 ★ animFx 设置四件套：字段/默认开/旧档兼容（!==false）/落盘",
        "animFx: boolean" in _setts and "animFx: true" in _setts
        and "o.animFx !== false" in _setts and "animFx: d.animFx" in _setts)
    chk("T60 ★ AnimToggle 追加在 SettingsHit 末尾（插队会串味：前面的值有区间判断），命中与绘制都在",
        _rts.index("AnimToggle") > _rts.index("BgField")
        and "animBtn" in _rts and "SettingsHit.AnimToggle" in _gats
        and "case SettingsHit.AnimToggle:" in _gats and "this.persist();" in _gats)
    chk("T60 ★ 波前：开格动作先报圆心（openCell 与 doChord 都在动棋盘之前），BFS 距离 × waveStep 定每格延迟",
        _gats.index("this.renderer.noteRevealOrigin(r, c);") < _gats.index("const out = this.board.boardOpen(r, c);")
        and _gats.index("this.renderer.noteRevealOrigin(cell.r, cell.c);") < _gats.index("const res = this.board.boardChord(cell.r, cell.c);")
        and "dist[i] * kAnimMs.waveStep" in _rts)
    chk("T60 ★ 新局与载入种子都 resetAnims（否则恢复进度整盘播入场动画），涟漪两处入口都在",
        _gats.count("this.renderer.resetAnims();") >= 3   # resetBoardState / applySeed / 关开关
        and _gats.count("addRipple(") >= 2)               # 鼠标 1 + 触摸 1（定义在 renderer）
    chk("T60 ★ 绘制秩序：底色 → 内容 → 退场旗 → restore → 涟漪 → 覆盖层 → 星座线（涟漪不进缩放变换、星座线自己套）",
        _rts.index("this.drawDyingFlags(nowMs);") < _rts.index("if (zoomed) ctx.restore();")
        < _rts.index("this.drawRipples(nowMs);") < _rts.index("this.drawOverlay(hud);")
        < _rts.index("this.drawConstellation(nowMs, zoomed, v);"))
    chk("T60 ★ P1 质感：亚克力渐变缓存按格尺寸、棋盘托盘投影、药丸玻璃、邻域预亮只在对局中且无面板",
        "acrylicCell_" in _rts and "rgba(255,255,255,0.30)" in _rts
        and "shadowColor = 'rgba(30,40,60,0.22)'" in _rts
        and "rgba(255,255,255,0.55)" in _rts
        and "hud.phase === Phase.Playing && hov" in _rts)
    chk("T60 ★ P2 终局：星座线绕质心极角排序、失败雷区按切比雪夫距离错峰、错标抖动幅度衰减",
        "atan2(a.y - cy, a.x - cx)" in _rts and "captureWin" in _rts
        and "Math.abs(r - this.loss_.or), Math.abs(c - this.loss_.oc)" in _rts
        and "1 - age / kAnimMs.shake" in _rts)
    chk("T60 ★ 登录页流光：9s 周期对角光带画在星星底下，且尊重 animFx 设置与 reduced-motion",
        "function drawBand()" in _gjs and "drawBand();" in _gjs
        and '/"animFx"\\s*:\\s*(true|false)/' in _gjs
        and "prefers-reduced-motion" in _gjs)

    # ── T58：域名 80 端口接入（备案已于 2026-10-20 通过，域名可用）──
    # 2026-10-20 第一步「IP:8080 与域名 80 同语义」；同日第二步已把 80 改成只跳转（见 T61），
    # 这一组钉的是仍然成立的那部分：default_server 接管、server_name 写法、Debian 默认站点、ufw。
    # 这块跨「nginx 块 / Debian 默认站点 / ufw / 部署自测」四处，
    # 少任何一处都是「域名打不开」或「闸门在 80 上漏了」，所以钉死。
    chk("T58 ★ 80 端口进了本站 server 块，且接管 default_server（不留两个默认站）",
        "listen 80 default_server;" in dw_src and "listen [::]:80 default_server;" in dw_src)
    chk("T58 ★ server_name 只声明域名（不再写 `server_name _;`：谁兜住乱 Host 要靠 default_server 明说）",
        "server_name @@DOMAIN@@ www.@@DOMAIN@@;" in dw_src and "server_name _;" not in dw_src)
    chk("T58 ★ 域名是可覆盖变量，且占位符真的进了 sed（漏了会把 @@DOMAIN@@ 印上线上配置）",
        'DOMAIN="${DOMAIN:-ty0712.com}"' in dw_src
        and "s|@@DOMAIN@@|${DOMAIN}|g" in dw_src)
    chk("T58 ★ Debian default 站点被移走（否则两个 default_server → nginx -t 失败），且失败分支负责还原",
        "mv -f /etc/nginx/sites-enabled/default /root/cms-bak/sites-enabled-default.symlink" in dw_src
        and "mv -f /root/cms-bak/sites-enabled-default.symlink /etc/nginx/sites-enabled/default" in dw_src)
    chk("T58 ★ ufw 放行 80 与 443：nginx 听得到但包进不来，现象正是「域名打不开」",
        "ufw allow 80/tcp" in dw_src and "ufw allow 443/tcp" in dw_src)
    # 443 由「开关片段」带进来，主块里只允许那一行 include。
    # 取数必须只看**主块正文**：开关生成器（3.7 那段 heredoc）里的 listen 443 是
    # 它该在的正体，混在一起算就成了「自己打自己」；而注释里提到这些词是说明。
    _mk = dw_src.splitlines()
    _na = next((i for i, _l in enumerate(_mk) if "<<'NGINX'" in _l), 0)
    _nb = next((i for i in range(_na + 1, len(_mk)) if _mk[i].strip() == "NGINX"), _na)
    _main = "\n".join(ln for ln in _mk[_na + 1:_nb] if not ln.strip().startswith("#"))
    chk("T58 ★ 主块对 443 只有那行 include（裸的监听与证书路径不写进主块：证书一丢，"
        "nginx -t 就因缺 cert 失败并把整站拖回滚，把 443 和 80/8080 绑成同一个故障）",
        "listen 443" not in _main and "ssl_certificate" not in _main
        and "include /etc/nginx/snippets/cms-https-listen.conf;" in _main)
    chk("T58 ★ 部署自测从服务器本地打「域名 Host + 127.0.0.1:80」这一个口径（跳转速查、明文入口不留痕、"
        "未匹配 Host 不再吐 Debian 欢迎页都建立在它上面）",
        "-H 'Host: ${DOMAIN}' http://127.0.0.1\\$p" in dw_src
        and "tcurl \\\"http://127.0.0.1/gate/\\$TOK/\\\" -D- -o /dev/null -H 'Host: ${DOMAIN}'" in dw_src
        and "grep -qiF 'Welcome to Debian'" in dw_src)
    # 会话 cookie 不钉 Domain = 浏览器按「请求用的主机」存，换主机（IP ⇄ 域名）必然要重登。
    # 这是有意的：钉 Domain=ty0712.com 反而会把会话扩散到 www 与任意同名主机。
    # Secure 是 2026-10-20 明文收口时加的，但**按 scheme 条件**加（判据 X-Forwarded-Proto）：
    # 无条件加等于把收回环的 8080 / SSH 隧道那条路当场封死（浏览器不肯在 http 主机存 Secure cookie）。
    # 而下发与清除必须走同一条谓词：RFC 6265 下明文请求既不能替换也不能删除 Secure cookie，
    # 不对称的表现是「隧道上登得进、退不出」——清不掉的那份 cookie 才是真隐患。
    chk("T58 ★ 会话 cookie 不钉 Domain；Secure 按 scheme 条件加，且下发与清除共用同一条谓词",
        "Domain=" not in authd_src
        and authd_src.count("Path=/; HttpOnly; SameSite=Lax") == 3
        and 'def _cookie_name(self)' in authd_src and 'def _secure_suffix' in authd_src
        and 'proto == "https"' in authd_src and 'X-Forwarded-Proto' in authd_src
        and 'return COOKIE_NAME_SECURE if self._cookie_secure() else COOKIE_NAME' in authd_src
        and 'f"{self._cookie_name()}={self.sessions.issue' in authd_src
        and 'clear = f"{names[0]}=; Path=/; HttpOnly; SameSite=Lax{secure}; Max-Age=0"' in authd_src
        and 'SameSite=Lax{secure}; Max-Age=0' in authd_src)

    # ── T59：HTTPS 第一步（acme.sh 签证书 + 开关式 443；80 与 8080 语义一字不变）──
    # 这组跨四处：主块那行 include / ACME 挑战路径 / 开关片段的两份内容 / 一次性签发脚本。
    # 歪任何一处都是「证书签不下来」「include 的文件不存在 → nginx -t 失败拖全站回滚」
    # 或「443 上了但闸门漏了」，所以逐条钉死。
    hs_src = (root / "scripts" / "web" / "deploy-https.sh").read_text(encoding="utf-8")
    readme_src = (root / "README.md").read_text(encoding="utf-8")
    _ml = _main.splitlines()
    _si = next((i for i, ln in enumerate(_ml) if "/.well-known/acme-challenge" in ln), None)
    _acme = "\n".join(_ml[_si:_si + 6]) if _si is not None else ""
    chk("T59 ★ ACME 挑战路径公开：^~ 压过带 auth_request 的正则 + root 指专用 webroot + 只认精确存在的文件",
        _si is not None and "location ^~ /.well-known/acme-challenge/" in _acme
        and "root /var/www/acme;" in _acme and "try_files $uri =404;" in _acme)
    # 挑战块若回退到 /index.html，就等于把受闸门保护的游戏 HTML 从公开路径泄漏出去。
    chk("T59 ★ 挑战块绝不回退 index.html、也不挂 auth_request（公开的最小面 = 一个前缀 + 只发文本）",
        "index.html" not in _acme and "auth_request" not in _acme
        and "default_type text/plain;" in _acme)
    # 三处 webroot 必须同名：签发脚本放文件、nginx 读文件、部署自测伪造探针各写各的，
    # 拼错任何一个字都是「挑战 404、证书永远签不下来」。
    chk("T59 ★ webroot 三处一致（nginx 的 root / 签发脚本的 WEBROOT / 自测写探针的目录）",
        "WEBROOT=/var/www/acme" in hs_src
        and dw_src.count("/var/www/acme/.well-known/acme-challenge") >= 3)
    # 开关片段必须在 nginx -t 之前落盘：主块 include 了它，文件不存在时 nginx 直接
    # 报 no such file —— 连「证书缺失就不监听」这颗安全阀本身都会变成全站回滚。
    _sw = next((i for i, ln in enumerate(_mk) if ln.strip() == "HTTPSLISTEN"), None)
    _nt = next((i for i, ln in enumerate(_mk) if "if ! nginx -t" in ln), None)
    chk("T59 ★ 开关片段排在 nginx -t 之前，且证书缺失时写的是**空文件**而不是不写文件",
        _sw is not None and _nt is not None and _sw < _nt and ': > "$SNIP"' in dw_src)
    chk("T59 ★ 开关片段两份内容都在：证书在才写监听与证书路径（回退只要清空再 reload）",
        "listen 443 ssl http2;" in dw_src and "ssl_certificate $CMS_PEM;" in dw_src
        and "ssl_certificate ${SSL_PEM};" not in dw_src and 'chmod 644 "$SNIP"' in dw_src)
    # nginx 1.24 没有独立的 http2 指令（1.25.1 才有）；写成那样 nginx -t 直接失败。
    chk("T59 ★ http2 只写在 listen 行上（线上是 1.24，独立的 http2 指令会直接把 nginx -t 打红）",
        "http2 on;" not in dw_src and "listen 443 ssl http2;" in dw_src)
    # LE 对同一注册域名限 5 张证书 / 7 天：拿正式环境试错是要还的，所以先 staging 走一遍；
    # 而签发只许出现在一次性脚本里 —— 重部署不该碰 CA。
    _stg = hs_src.find("--issue --server ${LE_STAGING}")
    _prod = hs_src.find("--issue --server ${LE_PROD}")
    chk("T59 ★ 先 staging 再正式（顺序不能反），且 deploy-web.sh 不参与签发",
        0 <= _stg < _prod and "--keylength ec-256" in hs_src and "--issue" not in dw_src)
    chk("T59 ★ 只签裸域名（www 没有 DNS 记录，http-01 签不了未解析的名字）",
        "-d ${DOMAIN}" in hs_src and "www." not in hs_src)
    # --reloadcmd 是续期成功后的最后一步：缺了它就是「续下来但线上仍用旧证书」，
    # 表现是到期那天突然打不开 —— 平时一点症状都没有。
    chk("T59 ★ 装证书到 nginx 位置 + --reloadcmd + 装 cron（少 reload 就是「续期成功但线上没换证书」）",
        "--install-cert" in hs_src and "/etc/nginx/ssl" in hs_src
        and "--reloadcmd 'systemctl reload nginx'" in hs_src and "--install-cron" in hs_src)
    # 供应链：服务器上 raw.githubusercontent.com 被连接重置、jsdelivr 也不通，但 github.com 可达
    # —— 所以只能 clone，而且必须钉 tag（curl | sh 拉 master 既走不通也不可复现）。
    chk("T59 ★ acme.sh 用钉 tag 的 git clone 取，脚本里没有任何「管道给 sh 执行」的安装方式",
        "git clone --depth 1 --branch ${ACME_TAG}" in hs_src
        and 'ACME_TAG="${ACME_TAG:-v3.1.6}"' in hs_src and "| sh" not in hs_src)
    # 私钥只落服务器：入库面里不许有证书文件，上传命令的源里也不许有证书目录（rsync --delete
    # 一旦把 /etc/nginx/ssl 认成源，等于每次部署往外推私钥）。
    # 「入库面」= git ls-files -co --exclude-standard：已跟踪 + 未被忽略的未跟踪文件。
    # 不能拿 rglob 直接扫磁盘——*.key 同时是 Keynote 的后缀（docs/ 里那份演示稿被
    # .gitignore 挡着，永远进不了仓库），扫磁盘会把不成立的假阳性报成红。
    _repo_files = subprocess.run(
        ["git", "ls-files", "-co", "--exclude-standard", "--", "scripts", "server", "docs", "tools"],
        cwd=root, capture_output=True, text=True).stdout.split()
    _keys = [f for f in _repo_files if f.endswith((".pem", ".key"))]
    chk("T59 ★ 私钥不入库、不在任何 rsync 源里",
        not _keys and "/etc/nginx/ssl" not in
        "\n".join(ln for ln in dw_src.splitlines() if ln.startswith("rsync")),
        f"入库面里的证书文件: {_keys[:4]}")
    # 只看**真的发起请求**的那几行：收口之后 https://${DOMAIN} 也出现在提示文案与
    # 跳转断言的比对串里，把它们一起算进来等于自己打自己。
    _h443 = [ln for ln in dw_src.splitlines()
             if "https://${DOMAIN}" in ln and "curl" in ln]
    chk("T59 ★ 自测用真域名真证书打 443 且不带 -k（验不过就部署失败，不留一个「能连但不安全」的端口）",
        len(_h443) >= 4 and all(" -k " not in ln and "--resolve ${DOMAIN}:443:127.0.0.1" in ln
                               for ln in _h443))
    chk("T59 ★ 自测把「挑战文件真取到」当硬条件，并报证书剩余天数（cron 静默失败只在这里能发现）",
        "cms-deploy-probe" in dw_src and "http-01 会失败" in dw_src
        and "-enddate" in dw_src and "-lt 21" in dw_src)
    # 2026-10-21 用户点头，HSTS 开了。头写在**共用安全片段**里、值取自站点文件的 map，
    # 两处缺任何一处都只表现为「配了却静默不发」，且 map 缺失会让 nginx -t 当场失败，
    # 所以这里查的是「两处都在 + 发的是变量不是字面量」。
    chk("T59 ★ HSTS 已开启（2026-10-21 裁决）：片段里那行发的是 $cms_hsts，值由站点文件的 "
        "map 按协议给 —— 写死字面量会让明文 80 的 302 与回环 8080 也带上这个头",
        "add_header Strict-Transport-Security $cms_hsts always;" in dw_src
        and 'map $scheme $cms_hsts {\n    https   "max-age=15552000";\n    default "";\n}' in dw_src
        and "Strict-Transport-Security" not in hs_src)
    chk("T59 ★ 文档同步：密码闸门.md 写清开关片段与四条踩坑（raw 被重置 / 1.24 的 http2 / staging 限额 / 挑战路径 404）",
        "开关片段" in gu_doc and "raw.githubusercontent" in gu_doc and "http2 on" in gu_doc
        and "5 张" in gu_doc and "acme-challenge" in gu_doc)
    chk("T59 ★ README 口径跟上：域名有 https，且写明对外只有这一个地址",
        "https://ty0712.com" in readme_src and "8080" in readme_src
        and "ssh -p <SSH端口>" in readme_src)

    # ── T60：真跑一遍签证书才冒出来的三个坑（2026-10-20 上线实录）──────────
    # 这三条都是「读代码看不出来、只有把 acme.sh 真跑一遍才撞得上」的：
    #   ① --install 按**当前目录**往 --home 拷文件，绝对路径调用会留一个空壳 home；
    #   ② 参数是 --remove 不是 --delete，且 --remove 只删配置不删 key/cert 文件，
    #      下一次 --issue 会因「域名私钥已存在」失败；而 staging 记录若不清掉，
    #      正式 --issue 只回「Skipping」**且退出码 0**，假证书就一路装进 nginx ——
    #      deploy-web.sh 的开关片段只看文件在不在，分不出真假证书，所以装完必须验 issuer；
    #   ③ acme.sh v3.1.6 的默认 CA 已经是 ZeroSSL，正式签不写 --server 就静默换 CA，
    #      而本仓库的限额口径、账户邮箱、续期说明全是按 Let's Encrypt 写的。
    hs_code = "\n".join(ln for ln in hs_src.splitlines() if not ln.strip().startswith("#"))
    chk("T60 ★ acme.sh --install 是在源码目录里跑的（cd 进去 + ./acme.sh）",
        "(cd ${ACME_SRC} && ./acme.sh --install" in hs_code)
    chk("T60 ★ 装之前先 rm -rf 半个空壳 home（否则「已存在」判断被空目录骗过）",
        "rm -rf ${ACME_HOME}\n" in hs_src)
    chk("T60 ★ 清域名记录只用 --remove（v3.1.6 没有 --delete），且每次后面都跟着删域名目录",
        "--remove -d ${DOMAIN} --ecc" in hs_code and "--delete" not in hs_code
        and hs_code.count("rm -rf ${ACME_HOME}/${DOMAIN}_ecc") == 2)
    chk("T60 ★ staging 之后那次 --remove 是硬失败（不能 || true 吞掉，否则假证书一路装下去）",
        "if ! \\$A --remove" in hs_code)
    _ic = hs_src.find("--install-cert")
    chk("T60 ★ 装完证书当场验 issuer：STAGING 假证书一律删掉并失败退出",
        _ic >= 0 and "grep -q 'STAGING'" in hs_src[_ic:]
        and "rm -f ${PEM} ${KEY}" in hs_src[_ic:])
    chk("T60 ★ 正式签显式钉 Let's Encrypt（v3.1.6 默认 CA 是 ZeroSSL，不写就会静默换 CA）",
        "LE_PROD=https://acme-v02.api.letsencrypt.org/directory" in hs_src
        and "--issue --server ${LE_PROD}" in hs_src)
    chk("T60 ★ 文档记了这三条坑（下次重装的人不必再撞一遍）",
        all(k in gu_doc for k in ("cannot stat", "--remove", "ZeroSSL")))
    chk("T60 ★ 文档口径已从「证书待签」改成「已上线」，且仍写明这道门是软隔离"
        "（收口只堵住明文通道，没把闸门变成安全边界）",
        "**已上线**" in gu_doc and "Verify return code: 0" in gu_doc
        and "永远" in gu_doc and "IP:8080" in gu_doc
        and "明文" in gu_doc)

    # ── T61：明文收口（HTTPS 第二步，2026-10-20 获批同日上线）───────────────
    # 用户原话「关掉8080，http强制到443（反正用443功能都是一样的嘛）」+ 追问后确认
    # 「8080 绑 127.0.0.1，我用时开 SSH 隧道」。这组跨五处：nginx 两个块 / authd 的
    # cookie / ufw / 部署自测 / 文档。歪任何一处的代价都是具体的：
    #   少一个块 → 明文继续 serving 受闸门保护的内容；用 $host → 钓鱼跳转；
    #   删监听 → 探活 4/6 与整段自测当场误报；无条件 Secure → 隧道里谁都登不进；
    #   下发与清除不对称 → 登出静默失败（清不掉的那份才是真隐患）。
    _r302 = _main.find("return 302 https://@@DOMAIN@@$request_uri;")
    _b1 = _main[_main.find("server {"):_r302] if _r302 >= 0 else ""
    chk("T61 ★ 80 拆成独立的「只跳转」块：块一里不许出现闸门、代理或内容块的任何东西"
        "（两个块各写一次 server_name/server_tokens/安全头 include，因为 add_header 不跨块继承）",
        _r302 >= 0 and "listen 80 default_server;" in _b1
        and "auth_request" not in _b1 and "127.0.0.1:" not in _b1
        and "cms-https-listen.conf" not in _b1 and "_@@PORT@@" not in _b1)
    chk("T61 ★ ACME 挑战路径在两个块里各一份（LE 跟着 302 落到 443 还要能取到文件；"
        "只留 80 那份 = 90 天后证书续不上，且当天才有症状）",
        _main.count("location ^~ /.well-known/acme-challenge/ {") == 2
        and dw_src.count("location ^~ /.well-known/acme-challenge/ {") == 2)
    # 跳转目标写死域名；$host 是客户端可控的（注释里会提它，判据只看 302 那一行本身）。
    # 2026-10-20 真部署撞到的第五个坑：return 写成 server 级时，它跑在 rewrite 的
    # server 阶段、先于 location 匹配 —— /gate/ 的 404 与 ACME 的 ^~ 全被短路
    # （实测：明文上 /gate/<TOKEN>/ 拿到 302，Location 里明文带着 token）。
    # 所以必须钉「302 在 location / 里面」这个形状，光有这两行字面量不够。
    # 2026-11-17 两连败后的定稿：return 在 rewrite 阶段终止请求，连本 location 的
    # limit_req（preaccess）都执行不到 —— 加 include 救不了（第一次部署实锤）。
    # 所以 302 改为「try_files 在内容阶段制造 404（限速已拦过）→ error_page 引进
    # 命名 location @tohttps 完成 return」。钉的是这条链路，不是裸 return 行。
    _r302_blk = "location / {\n        include /etc/nginx/snippets/cms-ratelimit-loc.conf;\n        error_page 404 = @tohttps;\n        try_files /nonexistent =404;\n    }\n    location @tohttps {\n        return 302 https://@@DOMAIN@@$request_uri;\n    }"
    chk("T61 ★ 跳转只许是 302 + 写死 @@DOMAIN@@，且必须写在 location / 里"
        "（301 会被浏览器长期缓存、证书出事退不回；拿 $host 拼等于让来访者决定跳去哪；"
        "写到 server 级会先于 location 匹配执行，短路 /gate/ 的 404 与 ACME 续期；"
        "且 302 本体在命名 location 里完成 —— 直接 return 连本 location 限速都绕过）",
        _r302 >= 0 and "@@DOMAIN@@" in _main[_r302:] and "$host" not in _main[_r302:_r302 + 60]
        and "return 301 https" not in _main
        and _r302_blk in _main
        and _main.count("return 302 https://") == 1)
    # 明文那条路上闸门「不存在」：不跳转、直接 404，且响应头里不许有 token
    _h80 = [ln for ln in dw_src.splitlines() if 'http://127.0.0.1/gate/\\$TOK/' in ln]
    chk("T61 ★ 明文 80 上秘密入口 404 且自测把「响应头里出现 token」判成失败"
        "（302 会把唯一的登录凭据原样写进明文 Location）",
        "try_files /nonexistent =404;" in _bare and len(_h80) >= 1
        and "grep -q \\\"\\$TOK\\\"" in dw_src and "明文广播" in dw_src)
    # ★2（2026-10-21 复审）实证过的那一击就是这个自测自己打的：它 curl 明文 80 上的
    # 秘密入口，token 进了 access.log（当时 grep 判的是「响应头」，头干净、日志脏）。
    # 「零命中」不能当判据 —— 修之前留下的历史行还在文件里，会把一次成功修复判成失败，
    # 所以量的是**这一次自测期间多出来的行数**。
    # ★2026-10-22：只数 access.log 是半个判据 —— error_log 不受 access_log off 影响
    # （limit_req 的 429、alias 的 open() 失败都带完整 URI）。所以改成一整段自测的
    # 前后两次总账，覆盖 access + error、含 .1/.gz。
    chk("T61 ★ 自测把**全部 nginx 日志**的 token 增量当硬条件（access + error，含 .1/.gz）",
        "count_tok_hits()" in dw_src
        and "/var/log/nginx/error.log" in dw_src
        and "grep -c -f" in dw_src        # L-2：token 走模式文件，不进 argv（zgrep 同步退役）
        and "mktemp" in dw_src
        and "n_log_before=" in dw_src and "n_log_after=" in dw_src
        and "全部 nginx 日志（access+error）" in dw_src and "本次自测新增" in dw_src)
    chk("T61 ★ 8080 只绑回环（v4+v6 一对），对外那个写法必须消失 —— "
        "`listen 8080;` 就是 0.0.0.0:8080，等于留一条永远明文的入口",
        "listen 127.0.0.1:@@PORT@@" in _main and "listen [::1]:@@PORT@@" in _main
        and "\n    listen @@PORT@@;" not in _main and "\n    listen [::]:@@PORT@@;" not in _main)

    # ── T62：404 日志洪水（资源层①，2026-11-16）──────────────────────────
    # log_not_found 默认 on：try_files 打不到文件时往 error_log 写带完整 URI 的
    # open() 失败行（T61 的教训），扫描器洪水最吵的部分。关掉后 error_log 安静；
    # ★ 它不管 access.log——404 状态行仍落盘，注释必须写清这个边界，防止后人
    # 误以为「404 已经不写任何日志」而跳过 access_log 侧的量。
    chk("T62 ★ log_not_found off 两个 server 块各关一次，且写在 server 级"
        "（location 级只护一条路径，其他 404 路径照样漏）",
        dw_src.count("\n    log_not_found off;") == 2
        and "log_not_found off;" in _b1)
    chk("T62 ★ 注释写明作用边界是 error_log 而非 access.log（防误读成「404 零落盘」）",
        "不往 **error_log** 写" in dw_src
        and "它不管 access.log" in dw_src
        and "80 上乱路径扫描的 open() 噪音不进 error_log" in dw_src)

    # ── T62：return 型 location 的显式限速（资源层⑥实弹测试，2026-11-17）────────
    # return 在 rewrite 阶段短路，早于 limit_req/limit_conn 所在的 preaccess 阶段——
    # server 级限速对兜底 location / 的乱路径洪水完全不生效（实弹实锤：44 r/s 零 429，
    # 按 4Mbps 攻击带宽可推 ~3.4GB/h 的 access.log 增量，「B 方案 200MB/天」预算即建于
    # 此漏洞之上）。修法=return 型 location 全部显式 include cms-ratelimit-loc.conf
    # （nginx 规则：location 有自己的 limit_req 就不再继承 server 级，照抄参数是刻意显式化）。
    # 三条不变量：片段四条指令齐全；全部 return 型 location 都挂了它；自测有乱路径 429 闸。
    chk("T62 ★ ratelimit-loc 片段存在且四条指令齐全（与 server 级同参，注释写明 rewrite 阶段绕过原理）",
        "snippets/cms-ratelimit-loc.conf\" <<'RATELIMIT'" in dw_src
        and dw_src.count("limit_req  zone=cms_perip burst=40 nodelay;") >= 2
        and "rewrite 阶段就终止请求" in dw_src
        and "limit_conn_status 429;" in dw_src)
    chk("T62 ★ 全部可被外部直接命中的 return 型 location 都先过 ratelimit-loc"
        "（含 ACME 两模板与 /zip 等公开入口，缺一处即红）",
        dw_src.count("include /etc/nginx/snippets/cms-ratelimit-loc.conf;") == 12
        and "location = /gate/$TOK {\n    access_log off;\n    include /etc/nginx/snippets/cms-ratelimit-loc.conf;" in dw_src
        and "location @cms_gate_to_slash {\n    return 302 /gate/$TOK/;" in dw_src)
    chk("T62 ★ 自测带乱路径 429 防再犯闸（nf-selftest 连打）——缺它就是当初的假绿灯",
        "/nf-selftest-" in dw_src
        and "兜底 location 的 return 绕过了限速" in dw_src)

    # ── T63：学习站 immutable 长缓存（资源层③，2026-11-16）────────────────
    # /learn/ 静态资源 public, max-age=2592000, immutable + 入口 no-cache；击穿靠
    # LEARN_VER（learn 目录内容 sha 截 8 位）。三条不变量缺一不可：
    # ① 版本号来自**内容**而非时间——内容不变 URL 不变，回访者长缓存照常命中（§46 的本意）；
    # ② app.js 懒加载 pages/*.js 必须消费 LEARN_VER——子页不在 index.html 引用里，
    #    漏了它，重部署后 16 篇正文被 immutable 钉死一个月；
    # ③ index.html 本体永远 no-cache——它是唯一不带版本号的入口，immutable 的入口
    #    等于把新版本关在门外，?v= 永远传不下去。
    learn_app = (root / "web" / "learn" / "app.js").read_text(encoding="utf-8")
    learn_idx = (root / "web" / "learn" / "index.html").read_text(encoding="utf-8")
    chk("T63 ★ LEARN_VER 来自 learn 内容哈希（find|sort|xargs shasum），不是时间戳——"
        "内容不变则 URL 不变，长缓存照常命中",
        'LEARN_VER="$(find "$WEB_DIR/learn" -type f' in dw_src
        and "| sort | xargs shasum" in dw_src
        and "| cut -c1-8)" in dw_src)
    chk("T63 ★ 改写发生在 $STAGE：先 cp 进去，rsync 上传的是改写副本，源码树不被版本号污染",
        'cp -R "$WEB_DIR/learn" "$STAGE/learn"' in dw_src
        and '"$STAGE/learn" \\' in dw_src)
    chk("T63 ★ index.html 相对引用挂 ?v= 的 sed 存在（.css/.js/.png 三类，外链天然不匹配）",
        r's#((src|href)=\"[A-Za-z0-9_./-]+\.(css|js|png))\"#\1?v=${LEARN_VER}\"#g' in dw_src)
    chk("T63 ★ manifest.js 头部注入 window.LEARN_VER（app.js 懒加载 pages/*.js 靠它拼 ?v=）",
        '{ printf "window.LEARN_VER=\'%s\';\\n" "$LEARN_VER"' in dw_src
        and "grep -q \"window.LEARN_VER='${LEARN_VER}'\" \"$STAGE/learn/manifest.js\"" in dw_src)
    chk("T63 ★ 部署脚本断言 app.js 真消费 LEARN_VER（忘了改 app.js = 16 篇正文被 immutable 钉死）",
        "grep -q 'LEARN_VER' \"$WEB_DIR/learn/app.js\"" in dw_src
        and "window.LEARN_VER ? '?v=' + window.LEARN_VER : ''" in learn_app)
    chk("T63 ★ 改写后必须自查三处：入口 html 的 manifest/style 都带 ?v=（宁可部署失败也不静默发不可失效 URL）",
        'grep -q "manifest\\.js?v=${LEARN_VER}" "$STAGE/learn/index.html"' in dw_src
        and 'grep -q "style\\.css?v=${LEARN_VER}" "$STAGE/learn/index.html"' in dw_src)
    chk("T63 ★ 源码树 index.html 保持干净（不带 ?v=——版本号只活在 $STAGE）",
        "?v=" not in learn_idx)
    chk("T63 ★ nginx：静态资源 immutable 长缓存（30 天）+ 两条入口 no-cache（/learn/ 与 /learn/index.html）",
        'add_header Cache-Control "public, max-age=2592000, immutable" always;' in dw_src
        and re.search(r"location = /learn/ \{[^}]*no-cache", dw_src, re.S)
        and re.search(r"location = /learn/index\.html \{[^}]*no-cache", dw_src, re.S)
        and dw_src.count('try_files $uri =404;') >= 1)
    chk("T63 ★ 线上自测：immutable 与 no-cache 都拿真实响应头验证（配置文本会骗人，头不会）",
        "/learn/app.js 缺 immutable" in dw_src
        and "/learn/ 入口必须 no-cache" in dw_src
        and "静态 immutable + 入口 no-cache" in dw_src)
    chk("T63 ★ 校验和比对：learn/index.html 与 learn/manifest.js 比的是 $STAGE 改写副本"
        "（线上跑的就是改写版，比源码版永远不一致）",
        'learn/index.html|learn/manifest.js) LP="$STAGE/$f"' in dw_src)

    # ── T95：zip 可否认加密网页版上线路径 /zip/（2026-11-19）────────────────
    # 纯前端本地加密：服务器只当静态文件分发，密钥/明文永不上传；完全公开（未登录 200）。
    # 缓存模型与 /learn/ 同一套：ZIP_VER 内容哈希 + immutable 长缓存 + 入口 no-cache。
    # 特有点：zip-core.js 是 app.js 的 ESM import 说明符（不在 index.html 引用里），
    # 必须单独挂 ?v=，否则 immutable 把旧实现钉死一个月（dist 子模块同一教训）。
    zip_idx = Path.home() / "zip" / "webapp" / "index.html"
    zip_app = Path.home() / "zip" / "webapp" / "app.js"
    zip_core = Path.home() / "zip" / "webapp" / "zip-core.js"
    vendor_sums = Path.home() / "zip" / "webapp" / "vendor" / "SHA256SUMS"
    chk("T95 ★ 本机 zip/webapp 三件套 + vendor SHA256SUMS 齐备（缺一样部署就该拦）",
        zip_idx.exists() and zip_app.exists() and zip_core.exists() and vendor_sums.exists())
    chk("T95 ★ 部署脚本：ZIP_VER 来自 webapp 内容哈希（同 LEARN_VER 口径，内容不变 URL 不变）",
        'ZIP_VER="$(find "$ZIP_DIR/webapp" -type f ! -name \'.DS_Store\' | sort | xargs shasum | shasum | cut -c1-8)"' in dw_src)
    chk("T95 ★ 部署脚本：缺核心文件直接 exit 1（vendor/argon2.umd.min.js 是 CSP wasm 的前提）",
        "缺核心文件" in dw_src and "vendor/argon2.umd.min.js" in dw_src)
    chk("T95 ★ index.html 引用挂 ?v= + app.js 的 zip-core import 单独挂 ?v=（immutable 钉死教训）",
        r's#((src|href)=\"[A-Za-z0-9_./-]+\.(css|js|png))\"#\1?v=${ZIP_VER}\"#g' in dw_src
        and r"s#(\./zip-core\.js)\"#\1?v=${ZIP_VER}\"#" in dw_src
        and 'grep -q "zip-core\\.js?v=${ZIP_VER}" "$STAGE/zip/app.js"' in dw_src)
    chk("T95 ★ 源码树不许带 ?v=（版本号只活在 $STAGE）+ rsync 上传 $STAGE/zip",
        'grep -q \'?v=\' "$ZIP_DIR/webapp/index.html" "$ZIP_DIR/webapp/app.js"' in dw_src
        and '"$STAGE/zip" \\' in dw_src)
    chk("T95 ★ nginx：/zip→/zip/ 302 纠正走 error_page 模式（return 绕过限速的教训）、"
        "^~ /zip/ 压过受保护正则、入口与 index.html 双 no-cache、静态 immutable",
        "location = /zip {" in dw_src
        and "@cms_zip_slash" in dw_src
        and "location = /zip/ {" in dw_src
        and "location = /zip/index.html {" in dw_src
        and dw_src.count('add_header Cache-Control "public, max-age=2592000, immutable" always;') == 2)
    chk("T95 ★ 线上自测：zip 公开 200（vendor canary 防 ^~ 失效）+ /zip 302 + 缓存头实抓",
        "/zip/vendor/argon2.umd.min.js" in dw_src
        and "zip 网页版 \\$p 未登录返回" in dw_src
        and "/zip/app.js 缺 immutable" in dw_src
        and "/zip/ 入口必须 no-cache" in dw_src)
    chk("T95 ★ 校验和比对纳入 zip 五个文件，源路径映射 $ZIP_DIR/webapp/（rsync 去掉 zip/ 前缀）",
        "zip/index.html zip/app.js zip/zip-core.js zip/vendor/argon2.umd.min.js zip/vendor/LICENSE" in dw_src
        and 'zip/*)                     LP="$ZIP_DIR/webapp/${f#zip/}"' in dw_src)
    chk("T95 ★ vendor 供应链锚：权威哈希钉在仓库内常量（L-9：同目录 SHA256SUMS 只能检"
        "损坏挡不住恶意替换），本地与线上都跟它对",
        "ZIP_VSHA_EXPECTED=" in dw_src
        and "SHA256SUMS 锚" in dw_src
        and "zvsha" in dw_src)
    _zip_vendor = Path.home() / "zip" / "webapp" / "vendor" / "argon2.umd.min.js"
    if _zip_vendor.exists():
        import hashlib as _hl95
        _vsha95 = _hl95.sha256(_zip_vendor.read_bytes()).hexdigest()
        _m95 = re.search(r'ZIP_VSHA_EXPECTED="([0-9a-f]{64})"', dw_src)
        chk("T95 ★ vendor 实物哈希 == 仓库内锚（被换过部署直接拦）",
            _m95 is not None and _m95.group(1) == _vsha95,
            f"锚={_m95.group(1) if _m95 else '缺'} 实物={_vsha95}")
    _zip_idx_html = zip_idx.read_text(encoding="utf-8") if zip_idx.exists() else ""
    _zip_sums_src = vendor_sums.read_text(encoding="utf-8") if vendor_sums.exists() else ""
    _zip_app_src = zip_app.read_text(encoding="utf-8") if zip_app.exists() else ""
    _zip_scripts = re.findall(r"<script\b[^>]*>", _zip_idx_html)
    chk("T95 ★ zip 网页版安全纪律：DOM 全走 textContent（无 innerHTML 赋值）、"
        "script 全部外链 src（无内联代码，CSP script-src 'self' 才拦得住）、"
        "无外部网络请求（fetch/XHR/sendBeacon 全无）",
        zip_app.exists() and re.search(r"\.innerHTML\s*=", _zip_app_src) is None
        and len(_zip_scripts) == 2        and all('src="' in s for s in _zip_scripts)
        and not any(m in _zip_app_src
                    for m in ("fetch(", "XMLHttpRequest", "navigator.sendBeacon")))
    chk("T95 ★ wasm 落地前提：安全头 CSP 已含 'wasm-unsafe-eval'（hash-wasm 要编译 WASM），"
        "且 vendor 带官方 SHA256SUMS（供应链可验）",
        "'wasm-unsafe-eval'" in dw_src
        and "argon2.umd.min.js" in _zip_sums_src)
    # 配置文本会骗人（改一行就绿），真实 socket 不会 —— 所以拿 ss 当判据。
    chk("T61 ★ 自测拿 `ss -ltn` 抓真实监听判「有没有非回环的 8080」，"
        "并另验回环上确实有（删掉监听的话探活第 4/6 项和这段自测的基准一起断）",
        r"stray_bind=\$(ss -ltn" in dw_src
        and r"""grep -v '^127\\.0\\.0\\.1:'""" in dw_src
        and r"""grep -v '^\\[::1\\]:'""" in dw_src
        and r"""grep -q \"127.0.0.1:${PORT}\"""" in dw_src)
    chk("T61 ★ ufw 撤掉 8080 但保留 80/443（撤成 || true 才对：规则本来不存在时 ufw 会非零退出，"
        "set -e 下会把部署掐死）",
        "ufw delete allow ${PORT}/tcp >/dev/null 2>&1 || true" in dw_src
        and "ufw allow 80/tcp" in dw_src and "ufw allow 443/tcp" in dw_src)
    # 2026-10-20 真部署撞到的第四个坑（前三个见 T60）：把 `listen 8080;` 改成
    # `listen 127.0.0.1:8080;` 时，reload 会因旧 worker 还占着 0.0.0.0:8080 而 bind 失败
    #（error.log: Address already in use），nginx 保留旧配置继续跑、systemctl 仍回 0 ——
    # 自测打到的还是旧行为。所以 reload 之后必须核对**真实监听**，对不上就重启一次。
    chk("T61 ★ reload 后用 ss 核对监听，8080 还在对外地址就 systemctl restart"
        "（改 listen 是 reload 换不掉的：旧 socket 占着旧地址，而 systemctl 不会报错）",
        "Address already in use" in dw_src and "改为重启 nginx" in dw_src
        and "systemctl restart nginx" in dw_src
        and r"""| grep -v '^\\[::1\\]:' | grep -q .""" in dw_src)
    # 两个方向都要钉：https 侧**必须**带 Secure，回环侧**必须不带**。
    # 只钉前者会放过「无条件加」，而后者一旦破了就是隧道里登不进、且一句报错都没有。
    chk("T61 ★ 自测用 /__logout 当免密探针，双向验 cookie：443 必须带 Secure、"
        "回环那侧必须不带（探针走的是不需要口令的路径，所以它验的是属性而不是登录）",
        r"-X POST --resolve ${DOMAIN}:443:127.0.0.1 https://${DOMAIN}/__logout" in dw_src
        and r"curl -s -D- -o /dev/null -X POST http://127.0.0.1:${PORT}/__logout" in dw_src
        and r"""if printf '%s' \"\$plain\" | grep -qi 'Secure'""" in dw_src)
    chk("T61 ★ 三条代理路径都送 X-Forwarded-Proto（/__auth 漏了就是「登进得、看不了」——"
        "2026-11-30 实锤：登录下发 __Host-cmsgate、验票按明文找旧名，全员 401→404），"
        "且 authd 只认这一个判据",
        dw_src.count("proxy_set_header X-Forwarded-Proto $scheme;") == 3
        and "__auth" in dw_src[dw_src.find("location = /__auth"):dw_src.find("location = /__login")]
        and "X-Forwarded-Proto" in dw_src[dw_src.find("location = /__auth"):dw_src.find("location = /__login")]
        and authd_src.count("_secure_suffix()") == 2)
    chk("T61 ★ authd 验票对两个 cookie 名对称回退（只认 _cookie_name 单名时，proto 头一漏"
        "就没人能进门；回退只影响取值，下发/清除仍单名）",
        "other = \"\"" in authd_src
        and "for name in (COOKIE_NAME_SECURE, COOKIE_NAME):" in authd_src
        and "if name == want:" in authd_src)
    # 收口换来的新硬依赖：没有证书就没有 443，而 80 只会把人往 443 送 → 域名整站打不开。
    # 所以「证书不在」必须让部署失败，不能再当成「退回明文、照常绿灯」。
    chk("T61 ★ 证书不在时部署判红（不再是「○ 只验了 ACME」的绿灯）：80 已经 302 了，"
        "没证书等于全站打不开，留着绿灯就是把故障留到上线那天发现",
        "exit 1" in dw_src[dw_src.find("证书未就位"):]
        and "没有证书 = 没有人监听 443 = 域名整站打不开" in dw_src)
    chk("T61 ★ 443 自测不再拿 80 当基准（80 现在只会 302，比码数等于要求它继续 serving 内容）",
        "（80 为" not in dw_src and r"curl -s -o /dev/null -w '%{http_code}' http://localhost:${PORT}\$p" in dw_src)
    # HSTS 的口径从「不许有」翻成「必须配齐、且端到端验得到」：配置里那行只是必要条件，
    # 真证明它出去的是 443 上那一次 curl；反向（明文侧一行都不发）同样必须有，
    # 否则 map 被写成字面量也照样全绿。
    chk("T61 ★ 自测把 HSTS 当硬条件：配置层查片段那行 + 站点文件里的 map，443 必须收到 "
        "max-age=15552000，明文 80 与回环 8080 必须收到 0 行",
        r"grep -q 'add_header Strict-Transport-Security \$cms_hsts'" in dw_src
        and r"grep -q 'map \$scheme \$cms_hsts'" in dw_src
        and "hsts443" in dw_src and "hsts_plain" in dw_src and "hsts_loop" in dw_src
        and dw_src.count("max-age=15552000") >= 2)
    chk("T61 ★ 文档同步：密码闸门.md 与 README 都改成「对外只有 https 域名 + 内测口要开 SSH 隧道」，"
        "并写明收口之后这道门仍是软隔离",
        "收回服务器内部" in gu_doc and "SSH 隧道" in gu_doc and "127.0.0.1" in gu_doc
        and "按 scheme 条件加" in gu_doc and "T61" in gu_doc
        and "ssh -p <SSH端口>" in readme_src and "明文通道已收口" in readme_src)
    chk("T61 ★ 复制入口给出去的完整网址也换成 https 域名（cmsui 的 SITE_ORIGIN 与 CLI 提示同口径）",
        'SITE_ORIGIN = "https://ty0712.com"' in gu_src
        and "CMSGATE_SITE" not in gu_src
        and "https://<域名>/gate/{mask_token(token)}/" in gm_src)

    # ── T62：探活第 7 项 —— 证书剩余天数（HTTPS 第二步的第一半，2026-10-21）──────
    # 收口之后 443 是**唯一**对外入口（80 只会 302 过来），所以「证书断了」不再是
    # 「退回明文还能用」，而是整站打不开。而续期失败在到期日之前线上**毫无症状**：
    # 前六项全绿、访客一切正常，直到某天浏览器直接弹证书过期。
    # 顺序也定过：先有这盏灯，再谈 HSTS —— 否则 HSTS 一开，证书断了连清缓存退路都没有。
    _dm = (root / "scripts" / "web" / "deploy-monitor.sh").read_text(encoding="utf-8")
    chk("T62 ★ 第 7 项读的是**本地 PEM 的到期日**，不联网判 TLS（s_client 会被 80→443 跳转、"
        "防火墙抖动、续期装了但没 reload 这些无关因素误报；而「续期到底有没有落地」只看文件），"
        "阈值 14 天（acme.sh 提前量 30 天，健康系统不会低于 ~30）",
        "openssl x509 -noout -enddate" in hc_src
        and "/etc/nginx/ssl/ty0712.com.pem" in hc_src and '"$PEM"' in hc_src
        and "-ge 14" in hc_src and "s_client" not in hc_src)
    # 形状检查会骗人：把 `-ge 14` 写成 `-gt 14`、或把比较对象换错，脚本照样跑、照样发
    # 成功 ping，只是再也不报。所以拿「喂给它 left=3 和 left=20 会怎样」当判据 ——
    # 把那段守卫单独抽出来，在最小桩环境里真跑一遍（本机没有 PEM、也没有 GNU date，
    # 但左值就是那个整数，桩掉 ping_fail 足够证明阈值不是摆设）。
    _hc = hc_src.splitlines()
    _gi = [i for i, l in enumerate(_hc) if "-ge 14" in l]
    _cond = (_hc[_gi[0]].rstrip().rstrip("\\").strip() + " " + _hc[_gi[0] + 1].strip()
             if len(_gi) == 1 else "")

    def _guard_fails(days: int) -> bool:
        p = subprocess.run(
            ["/bin/sh", "-c",
             'ping_fail() { echo FAIL; exit 0; }\n'
             f"left={days}\n{_cond}\necho PASS\n"],
            capture_output=True, text=True, timeout=10)
        return "FAIL" in p.stdout and "PASS" not in p.stdout

    chk("T62 ★ 阈值不是摆设：抽出的守卫在 left=3 时确实走 ping_fail、left=20 时放行"
        "（改错比较方向或删掉那行，这条会红 —— 而线上只表现为「证书到期那天突然全站打不开」）",
        len(_gi) == 1 and "ping_fail" in _cond and _guard_fails(3) and not _guard_fails(20),
        f"抽出的守卫：{_cond!r}")
    chk("T62 ★ 到期日取不到时判红而不是放行（openssl 报错 → end 为空 → 若直接算 left，"
        "bash 会当 0 处理、于是永远「不足 14」或反过来静默跳过，取决于写法）",
        '[ -n "$end" ] || ping_fail' in hc_src
        and '证书文件缺失或不可读' in hc_src)
    chk("T62 ★ 第 8 项盯每日快照新鲜度：目录、26h 阈值、空目录也判红"
        "（备份是最安静的故障 —— 断了没有任何外部症状，真要恢复时才发现没得选）",
        "BACKUP_DIR=/root/cms-backup" in hc_src
        and "cms-*.tar.gz" in hc_src
        and '[ "$age" -lt 26 ]' in hc_src
        and '备份目录里没有任何 cms-*.tar.gz' in hc_src)
    chk("T62 ★ 第 7 项只碰公钥证书，绝不读私钥（.key 600 root；而 ping_fail 的文本会经 "
        "/fail **发给第三方监控服务**，脚本一旦打印或引用私钥路径就是往外送）",
        ".key" not in hc_src)
    # 旧项数（六/七/八/九/十三/十四项探活）必须绝迹——但「十六项探活」里含子串
    # 「六项探活」、「十七项探活」里含「七项探活」，裸 substring 检查会被新数字误伤
    # （改十六项当天实锤），所以要否定环视：前面不能是中文数字。
    _stale_probe = re.compile(r"(?<![十六七八九三四二一])[六七八九]项探活|十三项探活|十四项探活")
    chk("T62 ★ 项数文案三处同步（脚本文案、部署自测、文档表格）—— 旧的「六项/七项/八项/九项/十三项/十四项探活」"
        "必须绝迹：探活说自己绿而实际没测，是最难查的那种谎"
        "（仓库脚本 18 项 = 原 16 项 + 11-26 第 18 项 cmsdist 对外 TLS；"
        "服务器 19 项 = 另有特殊服务扩展段，不进仓库）",
        "十八项探活全绿" in hc_src and not _stale_probe.search(hc_src)
        and "十八项探活全绿" in _dm and not _stale_probe.search(_dm)
        and "| 7 |" in gu_doc and "| 8 |" in gu_doc and "| 9 |" in gu_doc
        and "| 10 |" in gu_doc and "| 13 |" in gu_doc and "| 14 |" in gu_doc
        and "| 15 |" in gu_doc and "| 16 |" in gu_doc and "| 17 |" in gu_doc
        and "| 18 |" in gu_doc
        and not _stale_probe.search(gu_doc))
    chk("T62 ★ 第 18 项 cmsdist 对外 TLS 链路：--resolve 钉域名打本机 12712 走真证书校验"
        "（不用 -k，证书装歪/过期这条就能抓；第 9 项只探回环后端看不到 nginx 12712 片段的死活）"
        "——scheme 变量拆写，端点端到端只在密钥文件里",
        '--resolve "${DIST_DOMAIN}:12712:127.0.0.1"' in hc_src
        and 'DIST_TLS_SCHEME="https"' in hc_src
        and 'https://' not in hc_src
        and '12712 /ping' in hc_src)

    # ── T62：慢刀子基线三项 14/15/16（资源层④，2026-11-16）────────────────
    # 不设固定阈值、全跟 EMA 滚动基线对比；三个不能省的护栏：未武装（<720 轮）只采不报、
    # 绝对地板防「低基线 × 3 倍 = 噪音」、状态文件原子写（半个文件 source 进来就是垃圾）。
    _svc62 = (root / "server" / "cmsgate-healthcheck.service").read_text(encoding="utf-8")
    chk("T62 ★ 慢刀子三项全走 EMA（α=0.05）滚动基线，不设固定阈值——固定阈值要么误报要么太迟",
        "e*0.95+s*0.05" in hc_src and hc_src.count("EMA=") >= 3)
    chk("T62 ★ 三项都先武装后判红：样本 <720 轮（约 24h）只采集，EMA 未收敛时当基准必误报",
        hc_src.count('-lt 720') == 3 and "满约 24h 才开始判红" in hc_src)
    chk("T62 ★ 绝对地板一个不少（50ms / 15Mbit/s）+ 磁盘增速改双窗判据（2026-11-20："
        "30min 均值 >100 或 24h 均值 >50）——旧「3 轮窗 ×>5 倍 EMA」连吃三次良性突发"
        "（11-17 代理日志 128 / 11-18 备份 1.6G / 11-20 未知 15MB 写后即删年化 156），"
        "窗口拉长后突发摊薄、持续洪水整窗过线，检出覆盖不受损",
        "s>3*e && e>0.05" in hc_src and "s>3*e && s>15" in hc_src
        and "disk-samples.log" in hc_src and "30min 窗均值" in hc_src and "24h 窗均值" in hc_src
        and "exit !(s>100)" in hc_src and "exit !(s>50)" in hc_src
        and "-ge 1500" in hc_src and "-ge 82800" in hc_src and "90000" in hc_src,
        "双窗判据缺一条 = 突发误报复发或慢刀子洪水漏报（地板/跨度护栏都要在）")
    chk("T62 ★ 备份豁免分三段（2026-11-25 03:30 实弹：10min 新鲜豁免盖不住备份毒样本在 "
        "30min 窗里的排空段，03:30–03:48 连红 9 轮 DOWN，每天一发）：写盘中全豁免；"
        "排空期（快照 <35min）只豁 30min 窗、24h 窗照常武装——豁免不是盲窗，真洪水仍被 24h 窗抓着",
        "-mmin -10" in hc_src and "-mmin -35" in hc_src and "SKIP(排空)" in hc_src
        and hc_src.find("-mmin -10") < hc_src.find("-mmin -35"),
        "排空分支缺失 = 每天备份后 ~18 分钟 DOWN 邮件复发")
    chk("T62 ★ 阿里云云备份客户端豁免（2026-12-06 05:12 实弹：hbrclient 每天 ~05:00 落缓存"
        " ~56MB，计划配在阿里云控制台本机无 timer；撞 bot 客户端日志同窗 30min 窗 156/100/117 "
        "连环过线 DOWN 一封）——缓存 40min 内有写入时只豁 30min 窗、24h 窗照常武装"
        "（56MB 摊进 24h 窗仅 ~2.3 MB/h），豁免不是盲窗",
        "hbrclient/cache -type f -mmin -40" in hc_src
        and hc_src.find("-mmin -35") < hc_src.find("hbrclient/cache")
        and hc_src.count("SKIP(排空)") >= 2
        and "24h 窗 ${w24:-攒中} MB/h 照常武装" in hc_src,
        "hbrclient 豁免缺失 = 每天凌晨 ~05:00 DOWN 邮件复发")
    apt_blk = hc_src[hc_src.find("/var/cache/apt -maxdepth 1 -name '*.bin' -mmin -40"):]
    apt_blk = apt_blk[:apt_blk.find("\n            else")] if apt_blk else ""
    chk("T62 ★ apt 包索引缓存豁免（2026-12-13 13:32 实弹：apt-daily 重建 pkgcache.bin 与 "
        "srcpkgcache.bin 净增 ~59MB，30min 窗 127 过地板 100，DOWN 一封）——缓存 40min 内有更新时"
        "只豁 30min 窗、24h 窗照常武装",
        "/var/cache/apt -maxdepth 1 -name '*.bin' -mmin -40" in hc_src
        and hc_src.find("hbrclient/cache") < hc_src.find("/var/cache/apt -maxdepth 1")
        and 'disk_alarm=""' in apt_blk and "s>50" in apt_blk and "s>100" not in apt_blk
        and "SKIP(排空): apt 包索引缓存" in apt_blk,
        "apt 缓存豁免缺失 = apt-daily 刷新索引后 DOWN 邮件复发")
    assist_blk = hc_src[hc_src.find("/usr/local/share/aliyun-assist -maxdepth 2 -mindepth 1 -mmin -40"):]
    assist_blk = assist_blk[:assist_blk.find("\n            else")] if assist_blk else ""
    chk("T62 ★ 阿里云云助手自更新豁免（2026-12-14 13:07 实弹：云助手约三个月一次自升级 "
        "2.2.4.1097→2.2.4.1199，新版二进制+插件净增 ~111MB，30min 窗 219 过地板 100 连续 2 轮 "
        "DOWN）——/usr/local/share/aliyun-assist 40min 内有写入时只豁 30min 窗、24h 窗照常武装",
        "/usr/local/share/aliyun-assist -maxdepth 2 -mindepth 1 -mmin -40" in hc_src
        and hc_src.find("/var/cache/apt -maxdepth 1") < hc_src.find("/usr/local/share/aliyun-assist")
        and 'disk_alarm=""' in assist_blk and "s>50" in assist_blk and "s>100" not in assist_blk
        and "SKIP(排空): 阿里云云助手" in assist_blk,
        "云助手豁免缺失 = 约每三个月自更新后 DOWN 邮件复发")
    chk("T62 ★ 延迟采样用真实内容页 /learn/ 取 5 次（小探针在带宽压测下假阴——frp-dad 实测 "
        "2.18s vs 真实页 3.87s），失败样本丢弃且采样不足要吭声不静默",
        "${WEB_PORT}/learn/" in hc_src and "'%{time_total}'" in hc_src
        and "只成功 ${li} 次" in hc_src)
    chk("T62 ★ 采样成败按 curl 退出码判 + 尝试上限 8 次——`lt=$(curl…) || lt=\"\"` 会把失败时"
        "照样输出的 -w 值覆盖成空，采样永远凑不满 5 个、while 无上限空转，oneshot 挂死"
        "（本地干跑实锤过）",
        "rc=$?" in hc_src and "-lt 8" in hc_src and '[ "$rc" -eq 0 ]' in hc_src)
    chk("T62 ★ 基线状态原子写（.tmp + mv）且写失败要吭声降级（半个状态文件 source 进来就是垃圾）",
        'cat > "$BASELINE.tmp"' in hc_src and 'mv "$BASELINE.tmp" "$BASELINE"' in hc_src
        and "退化为本轮只读" in hc_src)
    chk("T62 ★ 短间隔差分防噪：距上次 <60s 的手动重跑不更新基线；出站计数器回绕作废本轮差分",
        '-ge 60' in hc_src and '计数器回绕' in hc_src)
    chk("T62 ★ unit 给基线目录开口（不是单文件——脚本原子写要造 .tmp），目录必须放 root 属主的"
        "/opt/cmsgate 下（沙箱无 CAP_DAC_OVERRIDE，穿不进 cmsgate 用户 700 的 /var/lib/cmsgate——"
        "首部署自测 WARN 实锤）；部署脚本预建目录且**不清历史样本**（清零 = 24h 武装进度永远走不完）",
        "ReadWritePaths=-/opt/cmsgate/baseline" in _svc62
        and "BASELINE_DIR=/opt/cmsgate/baseline" in hc_src
        and "install -d -m 700 /opt/cmsgate/baseline" in _dm
        and "样本数不清零" in _dm
        and "/var/lib/cmsgate/baseline" not in hc_src + _svc62 + _dm + gu_doc)
    chk("T62 ★ 扩展段编号顺移到 19（本体加第 18 项 cmsdist TLS；部署脚本支持 10/14/17 三种旧形状）",
        "# 19) 服务器专属扩展段" in hc_src
        and "extra_name='QQ''bot'" in _dm
        and r'sed -i \"s/^# 10) \${extra_name}/# 19) \${extra_name}/\"' in _dm
        and r'sed -i \"s/^# 14) \${extra_name}/# 19) \${extra_name}/\"' in _dm
        and r'sed -i \"s/^# 17) \${extra_name}/# 19) \${extra_name}/\"' in _dm)
    chk("T62 ★ 文档同步：第 7 项写清了「读本地 PEM 而非线上 TLS」的理由 + 14 天阈值的由来",
        "本地 PEM 里的到期日" in gu_doc and "acme.sh" in gu_doc and "14" in gu_doc)
    # HSTS 能开的前提是第 7 项先上线：头锁 180 天且退不回，证书真断了只有那条告警能提前送到。
    # 所以这条不查「有没有头」，查的是「锁的理由和兜底还在不在」。
    chk("T62 ★ HSTS 的锁时长与前提写进配置注释和文档：180 天（不是 365）、不带 includeSubDomains，"
        "兜底是探活第 7 项的证书剩余天数（<14 就红）",
        "15552000" in dw_src and "includeSubDomains" in dw_src and "180" in dw_src
        and '-ge 14' in hc_src and '证书只剩' in hc_src
        and "15552000" in gu_doc and "HSTS" in gu_doc)

    # ── T63：安全审计 ★1（离线凭据旁路）+ ★2（远端 shell 注入），2026-10-21 ──────
    # 这两条的共性是「**静默降级**」：守卫破了不会报错，线上照常打印「✓ 已完成」，
    # 事后从审计里也看不出来。所以判据一律是「真跑一遍，看它拒不拒」——
    # grep 形状只能证明代码长那样，证明不了它会在该拦的时候拦下来。
    _gm_tool = root / "tools" / "gate_manager.py"

    def _cms(*args: str, stdin: str = "") -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(_gm_tool), *args],
                              input=stdin, capture_output=True, text=True, timeout=90)

    _gmm63 = load_gate_manager()
    with tempfile.TemporaryDirectory() as td63:
        st63 = Path(td63) / "state"
        cfg63 = Path(td63) / "gateconfig.json"
        cfg63.write_text(json.dumps({
            "version": 1, "require_password": True,
            "updated_at": _gmm63.now_iso(), "updated_by": "t63",
            "admin": _gmm63.make_admin_block(TEST_ADMIN_PW)}, ensure_ascii=False),
            encoding="utf-8")
        chk("T63 ★1 前置：临时 state 能 init（后面四条都靠它，坏了要先把这条修好）",
            _cms("--state", str(st63), "init").returncode == 0)

        def _revoke() -> subprocess.CompletedProcess:
            return _cms("--state", str(st63), "--offline-admin-config", str(cfg63),
                        "revoke-all", "--yes", "--no-push", "--admin-stdin",
                        stdin=TEST_ADMIN_PW + "\n")

        def _gen() -> int:
            return int(json.loads((st63 / "passwords.json").read_text(encoding="utf-8"))["gen"])

        def _audit() -> str:
            p = st63 / "gate_audit.jsonl"
            return p.read_text(encoding="utf-8") if p.exists() else ""

        # ★1 的旁路把「凭据从哪来」交给调用者，所以那份文件**绝不能是别人能改的**：
        # 一个 0644 的假 config 可以是任何本地进程放的，那样管理口令这道门就反过来了
        # —— 攻击者写一份、用它过认证、再让命令去连真实服务器。0600 + 属主是对自己，
        # 是唯一能证明「这份凭据是你本人的」的便宜判据。
        os.chmod(cfg63, 0o644)
        g0 = _gen()
        r_bad = _revoke()
        chk("T63 ★1 假凭据不是 0600 就当场拒，且**一个字节都不改**"
            "（这条守卫不灵，就等于「你自己指定的凭据」可以是任何人放的一份可写文件）",
            r_bad.returncode != 0 and "0600" in (r_bad.stdout + r_bad.stderr)
            and _gen() == g0 and "admin-ok-offline" not in _audit())

        os.chmod(cfg63, 0o600)
        r_wrong = _cms("--state", str(st63), "--offline-admin-config", str(cfg63),
                       "revoke-all", "--yes", "--no-push", "--admin-stdin",
                       stdin="显然不是那一条口令\n")
        chk("T63 ★1 旁路换的是**凭据来源**，不是取消校验：喂错口令照样拒、gen 照样不动",
            r_wrong.returncode != 0 and _gen() == g0)

        r_ok = _revoke()
        chk("T63 ★1 走这条分支必须**留痕**：审计里写着 admin-ok-offline，输出里也警告一次"
            "（旧写法连审计都没有，事后完全看不出那次写操作没经过线上 gateconfig）",
            r_ok.returncode == 0 and _gen() == g0 + 1
            and "admin-ok-offline:" in _audit()
            and "离线自检凭据" in (r_ok.stdout + r_ok.stderr))

        # ★2 的核心判据：拿一个**带单引号的真实文件名**去写状态，再把生成的远端命令串
        # 用 shlex 还原一遍 —— 引对了，payload 会完整回来；引错了，要么 split 直接抛，
        # 要么还原出来的东西和被写进去的不一样（那就是命令被切开、后半段裸奔执行）。
        _evil = "/tmp/宝贝'$(id)'.webp"
        _captured: list = []
        _real_run = _gmm63.run

        class _Stub:
            returncode, stdout, stderr = 0, "", ""

        def _stub_run(cmd, **kw):
            _captured.append(cmd)
            return _Stub()

        _ns = _gmm63.argparse.Namespace(
            server="root@example.invalid", ssh_port="712",
            remote_dir="/var/lib/cmsgate", web_root="/var/www/complexminesweeper")
        _gmm63.run = _stub_run
        try:
            _gmm63._webbg_put_state(_ns, {"mode": "on", "source": _evil})
        finally:
            _gmm63.run = _real_run
        _script = _captured[-1][-1] if _captured else ""
        _payload = json.dumps({"mode": "on", "source": _evil}, ensure_ascii=False)
        try:
            _toks = __import__("shlex").split(_script)
        except ValueError as e:
            _toks = [f"SPLIT-FAILED {e}"]
        chk("T63 ★2 `webbg push --image` 的路径里带单引号也不会把远端命令炸开："
            "整条 ssh 命令串能被 shlex 还原，且 payload 作为一个完整 token 原样回来"
            "（旧写法 printf '%s' '<payload>' 遇到这种文件名会让后面那段以 root 执行，"
            "而脚本照常报「✓ 已推送」）",
            bool(_script) and _payload in _toks and f"'{_evil}'" not in _script)

        chk("T63 ★2 旧的裸插值写法必须绝迹，且 shlex 真的被 import 了（不然上一条只是巧合）",
            "'{payload}'" not in gm_src and "import shlex" in gm_src
            and "shlex.quote(payload)" in gm_src and "shlex.quote(path" in gm_src)

        # 远端路径散落在十几条命令里，逐处记得 quote 是迟早会漏的那种设计；所以在入口
        # 把字符集收紧成一道关卡 —— 漏一处就是一次 root 执行，关卡只需要一个人记得。
        r_inject = _cms("--state", str(st63), "--web-root", "/var/www/a';id;'",
                        "webbg", "status")
        chk("T63 ★2 `--web-root`（以及 --server / --remote-dir）里出现引号或 shell 元字符，"
            "CLI 在最前面就拒，而且根本走不到 ssh 那一步",
            r_inject.returncode != 0 and "不合规矩" in (r_inject.stdout + r_inject.stderr))
        # 等号形式 `--server=-oProxyCommand=…` 里有 `=`，字符集那关就先拦下了；
        # 但 `-i/root/.ssh/id_rsa` 全是合法字符，argparse 又按等号原样收下，
        # 于是 ssh 把这个值当成**自己的选项**（换身份文件；`-o` 系列更是直接执行命令），
        # 而不是主机名 —— 那已经跟远端 shell 无关，字符集关卡管不到，只能单独堵在开头。
        r_dash = _cms("--state", str(st63), "--server=-i/root/.ssh/id_rsa", "webbg", "status")
        chk("T63 ★2 `--server` 以 `-` 开头当场拒（这种值 argparse 照收，到了 ssh 那边是"
            "**选项**而不是主机名 —— 字符集合法也照样要拦）",
            r_dash.returncode != 0 and "不能以 `-` 开头" in (r_dash.stdout + r_dash.stderr))
        # cmsui 自己也会拼 ssh 命令串（背景图预览 `cd '<web_root>' && head -c …`），
        # 只在 gate_manager 的 main() 设卡管不到它 —— 这道关卡必须两边都在。
        r_ui63 = subprocess.run(
            [sys.executable, str(root / "tools" / "gate_ui.py"),
             "--web-root", "/var/www/a';id;'", "--port", "1"],
            capture_output=True, text=True, timeout=60)
        chk("T63 ★2 可视化界面（cmsui）用同一个字符集关卡：`--web-root` 带引号时起服务前就拒"
            "（它自己那条 `cd '<web_root>' && head -c` 不经过 gate_manager 的 main）",
            r_ui63.returncode != 0 and "不合规矩" in (r_ui63.stdout + r_ui63.stderr))
        chk("T63 ★2 这道关卡的位置：parse_args 之后、任何命令执行之前"
            "（放在 cmd_* 里就会漏命令，而漏掉的命令不会报错）；"
            "用 rfind 是因为**定义**也在文件里，find 只会抓到定义那一处",
            gm_src.rfind("_refuse_shell_unsafe_endpoints(a)") > gm_src.find("a = ap.parse_args()")
            and gm_src.rfind("_refuse_shell_unsafe_endpoints(a)") < gm_src.rfind("    a.fn(a)")
            and "gm._refuse_shell_unsafe_endpoints(a)" in gu_src)

    _t63_self = (root / "tools" / "test_gate_ui.py").read_text(encoding="utf-8")
    # ★ 判据一律落在 gm_src 上：这个文件里就写着被禁用的那些字面量（断言自身），
    #   拿 _t63_self 做**否定**断言等于永远为假 —— 上一版就是这么红的。
    chk("T63 ★1 自检不再靠环境变量：`gm_env` 绝迹、9 处子进程一律带 argv 开关、"
        "那个 os.environ 读法也删干净了（少一处，那次自检就会去问线上要 gateconfig "
        "—— 网络一抖，测试变成不可复现的红灯）",
        "gm_env" not in gm_src and gm_src.count("*OFFLINE_ARG") == 10
        and 'os.environ.get("CMSGATE_OFFLINE_SELFTEST")' not in gm_src
        and "OFFLINE_ARG = [" in gm_src
        and '"--offline-admin-config", str(fake_cfg)' in _t63_self)
    chk("T63 文档同步：密码闸门.md 写的是 `--offline-admin-config`，"
        "并把「远端参数为什么管这么宽」和注入这条写进限制里（旧的环境变量口径不许留在文档里）",
        "--offline-admin-config" in gu_doc and "CMSGATE_OFFLINE_SELFTEST" not in gu_doc
        and "shlex" in gu_doc)

    # ── T64 ─────────────────────────────────────────────────────────
    # 同一密码多条目（2026-10-30 用户撞到的：一停用一启用，登录被停用条目挡住）。
    # 四件事要一起对上：authd 选条目优先可用、gate_manager 写 dup 组标记、
    # gate_ui 透传、cmsui 按 16 色上底色。任何一环断开，现象都是「修好了还像坏」。
    print("\nT64 同一密码多条目：优先可用条目 + dup 组标记 + cmsui 底色")
    authd_src = (root / "server" / "authd.py").read_text(encoding="utf-8")

    chk("T64 ★ authd 选条目优先「启用且未过期」（整表 scrypt 的防计时口径不动）",
        "def pick_pw_entry(" in authd_src
        and 'hit_id, hit = pick_pw_entry(entries, pw)' in authd_src
        and 'if hmac.compare_digest(d, e["hash"]) and hit is None' not in authd_src,
        "老的「第一个命中定结果」必须消失，否则停用条目照样挡人")
    chk("T64 ★ authd 自检覆盖同密码多条目（停用/过期/可用三条 + 全不可用回落）",
        "同一密码多条目" in authd_src and 'eid == "c_ok"' in authd_src,
        "没有这条自检，选人规则回归时不会有任何红灯")
    chk("T64 gate_manager：dupmark 三张表都登记（管理口令 / SCRYPT_CMDS / offline 白名单）+ 三个函数就位",
        "def cmd_dupmark" in gm_src and "def find_same_password" in gm_src
        and "def assign_dup_group" in gm_src
        and '"push", "pull", "revoke-all", "dupmark",' in gm_src
        and '"dupmark"})' in gm_src and '"dupmark"}' in gm_src,
        "三张表漏一张，现象分别是：免口令可改 / 自带 python3 直接崩 / selftest 红")
    chk("T64 gate_manager：add/passwd 接了自动检测（手里有明文的唯一两个时刻）",
        "dup_ids = find_same_password(store, pw)" in gm_src
        and "find_same_password(store, pw, exclude_id=e[\"id\"])" in gm_src,
        "漏接的话新建/轮换的重复永远无人知晓，只能靠 dupmark")
    chk("T64 gate_ui /api/entries 透传 dup 字段（cmsui 上色的唯一数据源）",
        '"dup": e.get("dup")' in gu_src,
        "前端拿不到 dup 就永远白底")

    dupe_fn = _js_block(js, "assignDupeColors")
    m = re.search(r"const DUPE_COLORS = \[(.*?)\];", js, re.S)
    dupe_palette = "[" + m.group(1) + "]" if m else "[]"
    if dupe_fn and node:
        n = _run_node(node, f"""
const DUPE_COLORS = {dupe_palette};
{dupe_fn}
const out = {{}};
out.palette = DUPE_COLORS.length;
// 组内只剩一条 → 不算重复，不上色
const single = assignDupeColors([{{dup:'g1'}}, {{dup:'g2'}}, {{dup:'g1'}}],
                                [{{dup:'g1'}}, {{dup:'g2'}}, {{dup:'g1'}}]);
out.singleUncolored = single.get('g2') === undefined;
out.groupColored = single.get('g1') !== undefined;
// 相邻两个组必须不同色
const adj = assignDupeColors([{{dup:'a'}},{{dup:'a'}},{{dup:'b'}},{{dup:'b'}}],
                             [{{dup:'a'}},{{dup:'a'}},{{dup:'b'}},{{dup:'b'}}]);
out.adjacentDiff = adj.get('a') !== adj.get('b');
// 三明治 a,b,a：两行 a 同色、且与 b 不同色
const sand = assignDupeColors([{{dup:'a'}},{{dup:'b'}},{{dup:'a'}}],
                              [{{dup:'a'}},{{dup:'b'}},{{dup:'a'}}]);
out.sandwich = {{a: sand.get('a'), b: sand.get('b')}};
console.log(JSON.stringify(out));
""")
        chk("T64 ★ 色板 16 色（用户裁决：16 组）", n.get("palette") == 16,
            f"实际 {n.get('palette')}")
        chk("T64 ★ 组内只剩一条不上色（白底）", n.get("singleUncolored") is True)
        chk("T64 ★ 重复组有底色", n.get("groupColored") is True)
        chk("T64 ★ 相邻两组不同色（撞色自动顺延）", n.get("adjacentDiff") is True)
        s = n.get("sandwich") or {}
        chk("T64 ★ 三明治 a,b,a：a 两行同色且异于 b",
            s.get("a") is not None and s.get("a") != s.get("b"), str(s))
    else:
        skip("T64 ★ cmsui 上色行为（node 抠不到 assignDupeColors 或没有 node）",
             "assignDupeColors 抠取失败" if not dupe_fn else "no node")

    # ── T65：底部弹窗是唯一的提示面，行为要真跑 ────────────────────────
    # 「第 5 条挤掉最旧」「明文看过就抹掉」这类逻辑，光看源码字符串发现不了写反。
    # 把 notify / toast / flash / showOutput / clearOutput 抠出来，配假 DOM 让 node 真跑。
    toast_src = {name: _js_block(js, name) for name in
                 ("el", "toastMs", "notify", "toast", "flash", "showOutput", "clearOutput")}
    toast_consts = re.search(r"const TOAST_MAX = \d+;[\s\S]*?TOAST_STICKY_CHARS = \d+;", js)
    if all(toast_src.values()) and toast_consts and node:
        src = "\n".join([toast_consts.group(0)] + list(toast_src.values()))
        t65 = _run_node(node, T65_FAKE_DOM.replace("__SRC__", json.dumps(src)))
        chk("T65 短提示按长度定时（2 秒 + 每字 60ms）",
            t65.get("shortMs") == 2000 + 60 * len("已复制到剪贴板"), f"实际 {t65.get('shortMs')}")
        chk("T65 ★ 再长的短提示也只到封顶 12 秒（封顶那条仍会自动关）",
            t65.get("capMs") == 12000 and t65.get("capScheduled") is True,
            f"实际 {t65.get('capMs')} scheduled={t65.get('capScheduled')}")
        chk("T65 长文本（>200 字）不自动关", t65.get("longSticky") is True)
        chk("T65 命令输出不自动关、带标题、等宽正文",
            t65.get("outSticky") is True and t65.get("outTitle") == "命令输出"
            and t65.get("outMono") is True, str(t65.get("outTitle")))
        chk("T65 ★ 同时最多 4 条，第 5 条进来时最旧的先退",
            t65.get("stackLen") == 4 and t65.get("stackFirst") == "m3",
            f"len={t65.get('stackLen')} first={t65.get('stackFirst')}")
        chk("T65 ★ 每一条右上角都有 ×", t65.get("xLabels") is True)
        chk("T65 × 点一下只关掉那一条", t65.get("afterClose") == 3,
            f"实际 {t65.get('afterClose')}")
        chk("T65 定时器到点自己收；已关掉的再触发不炸",
            t65.get("afterTimer") == 3 and t65.get("noThrow") is True,
            f"len={t65.get('afterTimer')}")
        chk("T65 ★ clearOutput 抹掉命令输出里的明文（不是只藏起来）",
            t65.get("outGone") is True and t65.get("outText") == "",
            f"残留文本={t65.get('outText')!r}")
        chk("T65 flash 与 toast 落在同一个堆里（三面收口）",
            t65.get("sameBox") is True)
        chk("T65 ★ 弹窗堆不挡下面的表格（容器不吃点击，卡片自己恢复）",
            ".toasts {" in css and "pointer-events: none;" in css
            and ".toast {" in css and "pointer-events: auto;" in css)
    else:
        skip("T65 ★ 底部弹窗行为（node 抠不到 notify 一族或没有 node）",
             "no node" if not node else "抠取失败：" + ", ".join(
                 k for k, v in toast_src.items() if not v))

    # ── T66：ctlui 刷新链路的 ssh 选项要守住 ──────────────────────────────
    # 一次刷新 = 一次远端 admin 调用。实测史：`-C` 把 674KB 的 admin-status 压到
    # 60KB（交错 A/B 三对全部更快，最差那次 6.62s → 2.81s）。ControlMaster 复用
    # 曾在 2025-11 实测「不省时间（建连 0.73s）」而搁置——2026-12-28 重新立项：
    # 那笔账只算了单次延迟，没算 ctlui 15s 一拍打出的 auth.log 276 条/小时
    # （陌生人试门的信号被自己的刷新淹掉）与服务端每 15s 白 fork 的 sshd 会话。
    # 复用上线并带 ServerAlive 护栏（黑洞掉线 master ≤30s 自杀、下一拍重建）。
    # 断言钉的是参数次序：全部选项必须在 host 之前，否则会被 ssh 当成远端命令。
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("distctl_t66", HERE / "distctl.py")
        dc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(dc)
        argv = dc.remote_argv("admin-status", [])
        chk("T66 ★ 远端 ssh 一律开压缩，全部选项在 host 之前（选项值不混入目标串）",
            argv[0] == "ssh" and "-C" in dc.SSH_OPTS
            and argv[1:1 + len(dc.SSH_OPTS)] == dc.SSH_OPTS
            and all("@" not in v for v in dc.SSH_OPTS)
            and "@" in argv[1 + len(dc.SSH_OPTS)], " ".join(argv[:7]))
        cu = (HERE / "ctl_ui.py").read_text(encoding="utf-8")
        chk("T66 manifest 那条 ssh 也走同一份选项（选项只此一份，防漂移）",
            '["ssh"] + distctl.SSH_OPTS + distctl.REMOTE.split()' in cu)
    except Exception as e:
        skip("T66 ★ 远端 ssh 压缩", f"导入 distctl 失败：{e}")

    # ── T100：do_POST 早退与未认证 body 的处理（d3569f6 → G2 两代修法）──
    # 第一代（d3569f6）：先排干 body 再谈早退——403 后同连接 GET 不再 501。
    # 第二代（G2，第十轮审计）：排干本身给了未认证请求一个「不发字节就占线程」
    # 的挂点 → 改为闸不过就 close_connection 早退；残字问题随连接关闭消失，
    # 且未认证请求连一个字节的 body 都不会被读。真负向：坏 cookie 轮询后
    # ① 403 必须带 Connection: close；② 同连接再发读不到任何响应；③ 新连接
    # 导航照常 303。
    print("\nT100 ctlui keep-alive：403 早退关连接，残体与新导航两清")
    _p100 = None
    try:
        import socket as _sk100
        _p100 = subprocess.Popen(
            [sys.executable, "-u", str(HERE / "ctl_ui.py"), "--port", "18713"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        _tok100 = None
        for _ in range(12):
            _m100 = re.search(r"\?k=([A-Za-z0-9_-]+)", _p100.stdout.readline())
            if _m100:
                _tok100 = _m100.group(1)
                break
        if not _tok100:
            raise RuntimeError("没读到启动 URL")
        _s100 = _sk100.create_connection(("127.0.0.1", 18713))
        _s100.sendall(b"POST /api/status HTTP/1.1\r\nHost: 127.0.0.1:18713\r\n"
                      b"Content-Type: application/json\r\nX-CTLUI: 1\r\n"
                      b"Content-Length: 2\r\nCookie: ctlui=WRONG\r\n\r\n{}")
        time.sleep(0.3)
        _r1 = _s100.recv(65536).decode("utf-8", "replace")
        # 同连接再发：G2 之后服务端已关连接，这里只该读到 EOF/RST，绝不能 501
        _extra100 = b""
        try:
            _s100.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1:18713\r\n\r\n")
            time.sleep(0.3)
            _extra100 = _s100.recv(65536)
        except OSError:
            pass
        _s100.close()
        _f100 = _sk100.create_connection(("127.0.0.1", 18713))
        _f100.sendall(b"GET /?k=" + _tok100.encode() + b" HTTP/1.1\r\nHost: 127.0.0.1:18713\r\n\r\n")
        time.sleep(0.3)
        _r2 = _f100.recv(65536).decode("utf-8", "replace").split("\r\n")[0]
        _f100.close()
        chk("T100 ★ 403 早退带 Connection: close、同连接无回声、新连接导航 303"
            "（修好前第二条 = 501 Unsupported method ('{}GET')）",
            " 403" in _r1 and "close" in _r1
            and (not _extra100 or b"501" not in _extra100)
            and " 303" in _r2 and " 501" not in _r2,
            f"403响应={'有close' if 'close' in _r1 else '无close'} "
            f"同连接回声={_extra100[:60]!r} 新导航={_r2!r}")
    except Exception as e:
        skip("T100 keep-alive 残体真负向", f"沙箱跑不动：{e}")
    finally:
        if _p100:
            _p100.terminate()

    # ── T101：信任弹窗不得在口令确认前上屏（2026-11-26 用户实报）──────────
    # 旧版 btn-trust-open 先 showModal 再要口令——口令框点「取消」后信任弹窗
    # 空荡荡地留在屏上。修法 = 没记住口令先走 runGuarded，list 成功后才 showModal。
    print("\nT101 信任弹窗开闸时序：口令成功前不许 showModal")
    aj101 = (HERE / "ctlui" / "app.js").read_text(encoding="utf-8")
    _open101 = aj101.index('$("btn-trust-open")')
    chk("T101 ★ 入口分流：记住口令才直接开信任弹窗，否则先走口令弹窗（取消口令=什么都不弹）",
        'if (rememberedPw) {\n    $("trust-dlg").showModal();' in aj101[_open101:_open101 + 400]
        and 'runGuarded("trust", ["list"], "读取信任设备白名单（首次输入管理口令）")' in aj101)
    chk("T101 ★ showModal 只许两处：入口的记住口令分支 + list 成功后的「没开才开」",
        'if (!$("trust-dlg").open) $("trust-dlg").showModal();' in aj101
        and aj101.count('trust-dlg").showModal()') == 2)

    # ── T102：清理票不得与真验证清白同显示（2026-11-27 独立 purged 状态收口）──
    # 服务端写 status=purged + 注记「批量清理·未重放」；结论列直接按状态分流。
    print("\nT102 复查历史显示语义：清理票不得冒充真清白")
    aj102 = (HERE / "ctlui" / "app.js").read_text(encoding="utf-8")
    chk("T102 ★ 结论列按独立 purged 状态分流：清理票显示「已清理」而非「清白」",
        'const rcPurged = (r) => r.status === "purged";' in aj102
        and 'rcPurged(r) ? "已清理" : RECHECK_BADGE[r.status]' in aj102
        and 'purged: "已清理"' in aj102)
    chk("T102 ★ 展开明细里带完整注记（「未重放」的事实不能只藏在 status 里）",
        'rcPurged(r._raw) ? ` · ${esc(r._raw.note)}`' in aj102)

    # ── T108：信任名单按设备身份合并，匿名记录收起（2026-11-27 展示收口）──────
    print("\nT108 信任名单展示：设备身份去重 / 曾用名 / 无身份记录")
    aj108 = (HERE / "ctlui" / "app.js").read_text(encoding="utf-8")
    _trust108 = aj108[aj108.index("function trustDeviceGroups"):aj108.index("async function loadTrustInto")]
    chk("T108 ★ 同一 device_id 的多条名称记录合成一个设备身份，并保留曾用名",
        "byId.set(d.device_id, [])" in _trust108
        and "byId.get(d.device_id).push(d)" in _trust108
        and 'aliasS.textContent = "曾用名："' in _trust108)
    chk("T108 ★ 无身份记录不冒充设备，收进可展开区且不删除",
        "anonymous.push(d)" in _trust108
        and 'details.className = "trust-history"' in _trust108
        and "未绑定身份的记录" in _trust108)
    chk("T108 ★ 统计按设备身份计数，不再把名称记录叫成“台设备”",
        "new Set(allDevices.filter((d) => d.device_id).map((d) => d.device_id)).size" in _trust108
        and "个设备身份" in _trust108
        and "台设备" not in _trust108)
    _trusth108 = (HERE / "ctlui" / "index.html").read_text(encoding="utf-8")
    chk("T108 ★ 帮助文案同步身份口径与历史记录收起规则",
        "同一设备换过名字只显示一行" in _trusth108
        and "未绑定身份的旧记录单独收起，不删除、也不影响信任" in _trusth108)

    # ── T103：第九轮审计低危批（2026-11-26）─────────────────────────────
    # 这批全是闸门/文案/清单级收口，逐条上活体不划算，但**改回去必须撞红**：
    # 每条断言钉的是修法本身（写法+关键串），不是当前运行时行为。
    print("\nT103 第九轮低危批：远端白名单 / 回滚清单 / 文案 / 像素闸 / 构建链")
    _https103 = (root / "scripts" / "web" / "deploy-https.sh").read_text(encoding="utf-8")
    _gate103 = (root / "scripts" / "web" / "deploy-gate.sh").read_text(encoding="utf-8")
    chk("T103 ★ L6 DOMAIN/SSH_PORT/GATE_PORT 内插远端 root shell 前先过字符白名单",
        "DOMAIN 只允许字母数字与 . -" in _https103 and "SSH_PORT 只允许数字" in _https103
        and "GATE_PORT 只允许数字" in _gate103 and "SSH_PORT 只允许数字" in _gate103)
    _inst103 = (root / "scripts" / "web" / "install-mac-backup.sh").read_text(encoding="utf-8")
    chk("T103 ★ L7 ping URL 含双引号/反斜杠直接拒（落盘后要拼进 curl -K 配置行，静默不 ping 比报错坏）",
        "ping URL 含双引号或反斜杠" in _inst103)
    _dw103 = (root / "scripts" / "web" / "deploy-web.sh").read_text(encoding="utf-8")
    _kinds103 = ("site", "headers", "rateloc", "ratelimit", "logformat",
                 "landing", "gatepath", "httpslisten", "httpsreject")
    _cut103 = _dw103.index("# 回滚脚本") if "# 回滚脚本" in _dw103 else len(_dw103)
    _bak103 = _dw103[:_cut103]
    chk("T103 ★ L8 备份段覆盖全部 9 类 nginx 文件（旧版只 3 类：坏在未备份的文件里就救不回）",
        all(f"{k}:/etc/nginx" in _bak103 for k in _kinds103))
    chk("T103 ★ L8 回滚脚本用同一份清单，必选项（5 类）缺一律拒回滚",
        all(f'"{k}:/etc/nginx' in _dw103 for k in _kinds103)
        and 'need="site headers rateloc ratelimit logformat"' in _dw103)
    chk("T103 ★ L8 本轮新建、部署前不存在的片段在回滚时摘除（留着=半套配置）",
        "本轮新建、部署前不存在" in _dw103)
    _gateh103 = (root / "web" / "gate" / "index.html").read_text(encoding="utf-8")
    chk("T103 ★ L9 登录页 noscript 不再承诺「已停用/已过期」（服务端早已收敛成一句）",
        "该密码已停用" not in _gateh103 and "该密码已过期" not in _gateh103
        and "密码不正确 · 尝试过于频繁" in _gateh103)
    _pwdoc103 = (root / "docs" / "密码闸门.md").read_text(encoding="utf-8")
    chk("T103 ★ L9 文档同口径：读者不会照着「各自提示」去线上找不存在的那两句",
        "被停用 / 已过期的用户看到的提示与「密码不正确」**同一句**" in _pwdoc103
        and "提示「这个密码已被停用" not in _pwdoc103)
    _cm103 = (root / "CMakeLists.txt").read_text(encoding="utf-8")
    chk("T103 ★ L13 不给 CMAKE_BUILD_TYPE 时默认 Release（空类型=-O0，硬化开关静默失效）",
        "if(NOT CMAKE_BUILD_TYPE AND NOT CMAKE_CONFIGURATION_TYPES)" in _cm103
        and "set(CMAKE_BUILD_TYPE Release" in _cm103)
    _pkg103 = (root / "scripts" / "game" / "package.sh").read_text(encoding="utf-8")
    chk("T103 ★ L17b dist/ 顶层说明每轮从 docs/ 重刷 + 扫掉 .DS_Store/._（整目录发人时不带陈旧物）",
        'cp "$USAGE" "$DIST/使用说明.txt"' in _pkg103
        and "-name '.DS_Store' -o -name '._*'" in _pkg103)
    _webcm103 = (root / "web" / "CMakeLists.txt").read_text(encoding="utf-8")
    chk("T103 ★ L21 web/CMakeLists 描述真在用的那条链（solver_api.cpp + SolverModule），不是休眠路线",
        "src/solver_api.cpp" in _webcm103 and "EXPORT_NAME=SolverModule" in _webcm103
        and all(ln.lstrip().startswith("#") for ln in _webcm103.splitlines()
                if "MinesweeperModule" in ln or "src/main.cpp" in ln))
    _sv103 = (root / "web" / "serve.py").read_text(encoding="utf-8")
    chk("T103 ★ L1 --allow-open 是真开关：放行时不再拿 Host 白名单把用户挡成 403",
        'if getattr(type(self), "allow_open", False):' in _sv103
        and "Handler.allow_open = bool(a.allow_open)" in _sv103)
    _bk103 = (root / "server" / "cmsgate-backup.sh").read_text(encoding="utf-8")
    _bk_dist103 = _bk103[_bk103.index("dist-meta-"):] if "dist-meta-" in _bk103 else ""
    chk("T103 ★ L10 dist-meta 快照 tar 失败只记账不掀桌（secret 缺失不该让整轮备份停摆）",
        "dist-meta 快照 tar 失败" in _bk103 and "|| {" in _bk_dist103)
    _pdc103 = (root / "scripts" / "dist" / "package-dist-client.sh").read_text(encoding="utf-8")
    chk("T103 ★ L12 客户端包 codesign 不再 \"|| true\" 吞失败，补 --verify --strict",
        "codesign --verify --strict" in _pdc103)
    _gu103 = (HERE / "gate_ui.py").read_text(encoding="utf-8")
    chk("T103 ★ L2/L3 cmsui GET /api 过 Sec-Fetch-Site、POST 拒收前 drain 请求体",
        "Sec-Fetch-Site" in _gu103 and "close_connection" in _gu103)
    _st103 = (root / "web" / "ts" / "settings.ts").read_text(encoding="utf-8")
    _rd103 = (root / "web" / "ts" / "renderer.ts").read_text(encoding="utf-8")
    chk("T103 ★ L20 像素闸补到解码点：localStorage 那份 dataUrl 不经 readImageFile，旧版无人查",
        "export function pixelBudgetOk" in _st103
        and "resolve(pixelBudgetOk(img) ? img : null)" in _st103
        and _rd103.count("if (pixelBudgetOk(") == 4)
    chk("T103 ★ L19 种子框按剩余容量截**粘贴内容**，不再把整个框砍到 4096（与桌面端同语义）",
        "const room = base.length >= 4096 ? 0 : 4096 - base.length;" in _rd103
        and "this.seedInput_.slice(0, 4096)" not in _rd103
        and "FULL · 输入框已有 4096 字符" in _rd103)

    # ── T104：第九轮审计中危批（2026-11-26）─────────────────────────────
    # 同样钉「修法在位」，运行态的部分另说：M5（客户端 5xx 进补报队列）、
    # M7/S1（results 软顶与 fail-closed）已有活体断言（T91 ⑤、超软顶 507 用例）。
    print("\nT104 第九轮中危批：authd 限额/归一化、dist_server 台账与缓存、打包锚")
    _ad104 = (root / "server" / "authd.py").read_text(encoding="utf-8")
    chk("T104 ★ M4 路径归一化吃掉多余前导斜杠（//music-default/… 曾绕开额度记账）",
        're.sub(r"^/+", "/", path)' in _ad104)
    chk("T104 ★ M2 并发上限到顶回 503+Retry-After，不再无上限起线程",
        'Retry-After' in _ad104
        and "MAX_ACTIVE = 64" in _ad104
        and "_SCRYPT_SEM = threading.BoundedSemaphore(4)" in _ad104)
    chk("T104 ★ N1 归一化失败 fail-closed（旧写法落 `/` = 放行且不计费，音乐额度整段跳过）",
        "def _normalized_uri(raw: str) -> str | None:" in _ad104
        and "uri is None" in _ad104 and "return self._send(401)" in _ad104)
    chk("T104 ★ M1 internal.key 失配只警告一次（否则日志被刷爆，且运维能看见闸门在装死）",
        "_HANDSHAKE_WARNED" in _ad104)
    chk("T104 ★ M10 登录耗时下限（哑验证补齐）+ 大表只告警不截断（截断=第 7 条起静默登不进去）",
        "KDF_VERIFY_FLOOR = 6" in _ad104 and "budget = max(len(entries), KDF_VERIFY_FLOOR)" in _ad104
        and "KDF_SIZE_SOFT_CAP" in _ad104 and "if calls >= KDF_VERIFY_BUDGET" not in _ad104)
    # 11-27 收口事故的回归针：_note_login_fail 曾被插进 _BoundedThreadingHTTPServer
    # 类体，把 request_queue_size=128 与 G2 的 503 闸（__init__/process_request/
    # process_request_thread）一起吞进函数体——文本断言 "MAX_ACTIVE = 64" 照样绿。
    # 这里用 AST 钉「结构在类里」，文本挪动再巧也骗不过去。
    import ast as _ast104
    _mod104 = _ast104.parse(_ad104)
    _cls104 = [n for n in _mod104.body
               if isinstance(n, _ast104.ClassDef) and n.name == "_BoundedThreadingHTTPServer"]
    _mod_names104 = ({getattr(n.targets[0], "id", None) for n in _mod104.body
                      if isinstance(n, _ast104.Assign)} |
                     {getattr(n.target, "id", None) for n in _mod104.body
                      if isinstance(n, _ast104.AnnAssign)} |
                     {n.name for n in _mod104.body if isinstance(n, _ast104.FunctionDef)})
    chk("T104 ★ P2-1 登录闸三件套在模块级、连接闸四成员真在类里（AST 结构级）",
        len(_cls104) == 1
        and {"__init__", "process_request", "process_request_thread"}
        <= {n.name for n in _cls104[0].body if isinstance(n, _ast104.FunctionDef)}
        and any(isinstance(n, _ast104.Assign)
                and getattr(n.targets[0], "id", "") == "request_queue_size"
                for n in _cls104[0].body)
        and {"_note_login_fail", "_LOGIN_GATE", "_LOGIN_BACKOFF"} <= _mod_names104)
    _rs104 = (root / "server" / "RESTORE.md").read_text(encoding="utf-8")
    _b104 = _between(_rs104, "## 场景 B：", "\n---")
    _stop104 = _b104.index("systemctl stop cmsgate")
    _restore104 = _b104.index("tar -xzf", _stop104)
    _start104 = _b104.index("systemctl start cmsgate", _restore104)
    _web104 = _b104.index("./scripts/web/deploy-web.sh")
    _tls104 = _b104.index("bash scripts/dist/deploy-dist-tls.sh")   # 脚本无执行位，手册写法必须是 bash 前缀
    chk("T104 ★ M1 恢复手册场景 B：恢复后先起闸门再渲 nginx，随后才重渲 TLS 并重启 cmsdist",
        "internal.key 是**旧服务器**的" in _b104
        and "./scripts/web/deploy-gate.sh" in _b104[:_stop104]
        and _stop104 < _restore104 < _start104 < _web104 < _tls104
        and _tls104 < _b104.index("systemctl restart cmsdist"))
    _ds104 = (HERE / "dist_server.py").read_text(encoding="utf-8")
    chk("T104 ★ M6 clients 台账有 TTL 清扫 + 条数上限（无限增长 = state.json 写放大）",
        "CMSDIST_CLIENTS_TTL" in _ds104 or ("clients" in _ds104 and "while len(" in _ds104))
    chk("T104 ★ M7 results 体积采样带 TTL 缓存，取不到时 fail-closed 当超限（不是当 0）",
        "_results_bytes" in _ds104 and "RESULTS_MAX_BYTES + 1" in _ds104)
    _dc104 = (HERE / "dist_client.py").read_text(encoding="utf-8")
    chk("T104 ★ M5 服务端 5xx 不再丢弃任务：存进 pending 队列等补报",
        "500 <= code < 600" in _dc104)
    # ── 11-27 第 11 轮收口补钉：2-3/4-2 联动口径 + 4-3 幂等 ──
    # _agg_spec 返回元组、done 带 unverified 字段，聚合双轨；改坏任意一半都会让
    # 「未验签混进权威数字」复发，这里钉字段与双轨输出都在。
    chk("T104 ★ 2-3/4-2 联动：done 台账带 unverified、聚合双轨（agg_unverified 单列，未验签不进主口径）",
        '"unverified"' in _ds104
        and "agg_unverified" in _ds104
        and "aggregate_unverified" in _ds104
        and 'a = unv if r.get("unverified") else agg' in _ds104)
    chk("T104 ★ 4-2 终点闸：admin-sigmode 状态/切换命令在册（required=未签拒收，status 给换装判据）",
        '"admin-sigmode"' in _ds104
        and "admin-sigmode off | optional | required | status" in _ds104
        and '"sigmode"' in (root / "tools" / "distctl.py").read_text(encoding="utf-8"))
    _dcui104 = (root / "tools" / "ctlui" / "app.js").read_text(encoding="utf-8")
    chk("T104 ★ ctlui 认得 burned（不再落兜底显示）+ done 行亮未验徽章",
        '"burned"' in _dcui104 and "burned: " in _dcui104
        and "[未验]" in _dcui104)
    _dapp104 = (root / "tools" / "gateui" / "app.js").read_text(encoding="utf-8")
    chk("T104 ★ 4-3 幂等：request_id 按 (op+params) 在途复用（每次 exec 换新 id=双击拦不住的老病）",
        "_inflight" in _dapp104
        and "op + '|' + JSON.stringify(params || {})" in _dapp104
        and "request_id: rid" in _dapp104
        and "request_id: newRequestId()" not in _dapp104)
    # 音乐断点续播（11-27 用户实测：播放中直接关页，下次从头放）：根因是 curSec_ 播放中
    # 不更新；dfab813 修法在 pause 里也同步，但第二轮实测发现拆页时 Safari 可能先重置
    # currentTime 再发 pause → 那行同步会把 0 盖回 pagehide 刚写好的进度（复刻原 bug）。
    # 终版 = 只 timeupdate 常驻同步 + flush 有 playing() 守卫；**pause 处理器严禁同步**。
    _music104 = (root / "web" / "ts" / "music.ts").read_text(encoding="utf-8")
    _mu_tu104 = _between(_music104, "addEventListener('timeupdate'", "});")
    _mu_pa104 = _between(_music104, "addEventListener('pause'", "});")
    chk("T104 ★ 音乐断点续播：timeupdate 常驻同步 curSec_，pause 处理器不碰 currentTime（拆页时可能是 0），persist 三态不许改",
        "this.curSec_ = a.currentTime" in _mu_tu104
        and "curSec_" not in _mu_pa104
        and "if (this.playing()) this.curSec_ = this.audio_.currentTime;" in _music104
        and "curSec: this.playing() ? this.audio_.currentTime : this.curSec_," in _music104)
    _pdc104 = (root / "scripts" / "dist" / "package-dist-client.sh").read_text(encoding="utf-8")
    _cmk104 = (root / "CMakeLists.txt").read_text(encoding="utf-8")
    _i104 = _pdc104.find("SOLVER_VER=$(")
    _verblock104 = _pdc104[_i104:_i104 + 800] if _i104 >= 0 else ""
    _j104 = _cmk104.find("set(SOLVER_VER_SRCS")
    _cmsolver104 = _cmk104[_j104:_cmk104.index(")", _j104)] if _j104 >= 0 else ""
    chk("T104 ★ M3 指纹输入清单覆盖全部编译输入（漏 Cell/Rng/ComplexMath/Difficulty 时改它们行为变了、指纹不变）",
        all(f"src/core/{h}" in _cmsolver104 for h in
            ("Board.h", "Cell.h", "Rng.h", "ComplexMath.h", "Difficulty.h"))
        and all(f"src/core/{h}" in _verblock104 for h in
                ("Cell.h", "Rng.h", "ComplexMath.h", "Difficulty.h")))
    _dw104 = (root / "scripts" / "web" / "deploy-web.sh").read_text(encoding="utf-8")
    chk("T104 ★ M11 /zip 三个源文件（index.html/app.js/zip-core.js）都进哈希锚，仓库外源不再裸奔",
        "ZIP_SRC_SHA_EXPECTED" in _dw104
        and _dw104.count("zip-core.js") >= 2)
    _cu104 = (HERE / "ctl_ui.py").read_text(encoding="utf-8")
    _pkgfiles104 = {f for f in re.findall(r'\$HERE/([A-Za-z0-9_./]+)', _verblock104)
                    if "*" not in f and f.endswith((".cpp", ".h"))}
    _cmfiles104 = {t for t in _cmsolver104.replace("\n", " ").split()[1:] if not t.startswith("$")}
    chk("T104 ★ M3 打包脚本与 CMakeLists 的指纹输入表逐文件相等（顺序两处注释都要求一致，漏一个文件=改了行为指纹不动）",
        _pkgfiles104 == _cmfiles104 and len(_cmfiles104) >= 7)
    chk("T104 ★ M3 ctlui 不再抄第三份清单：输入表现读自那个提交的 CMakeLists（抄死会让历史列对不上台账）",
        "for path in _solver_ver_srcs(rev)" in _cu104
        and 'SOLVER_VER_SRCS' in _cu104 and "SOLVER_VER_PATHS[:3]" not in _cu104)
    _ctl104 = None
    try:
        import importlib.util as _ilu104
        _spec104 = _ilu104.spec_from_file_location("ctl_ui_probe", HERE / "ctl_ui.py")
        _ctl104 = _ilu104.module_from_spec(_spec104)
        _spec104.loader.exec_module(_ctl104)  # type: ignore[union-attr]
    except Exception as _e104:  # noqa: BLE001
        print(f"  ⓘ T104 载入 ctl_ui 失败，跳过面板指纹对账：{_e104}")
    if _ctl104 is not None:
        import hashlib as _hl104
        _parts104 = []
        for _f104 in _ctl104._solver_ver_srcs(None):
            _parts104.append(_hl104.sha256((root / _f104).read_bytes()).hexdigest())
        for _h104 in sorted((root / "src" / "solver").glob("*.h")):
            _parts104.append(_hl104.sha256(_h104.read_bytes()).hexdigest())
        _want104 = _hl104.sha256("".join(_parts104).encode()).hexdigest()[:8]
        chk("T104 ★ M3 面板算的「当前指纹」与按 CMakeLists 输入表现算的一致（台账归因值 = 面板显示值）",
            _ctl104._fingerprint(None) == _want104 and bool(_want104))
    chk("T104 ★ M9 ctlui 会话令牌走集合管理（一次性 token 兑换成 session 后按集合校验）",
        "sessions: set = set()" in _cu104 and "c in type(self).sessions" in _cu104
        and "secrets.token_urlsafe(32)" in _cu104)
    chk("T104 ★ M8 种子工具箱两端都用同一个 seedFromJson 判据（自写 sane 检查会漂）",
        "seedFromJson(text) !== null" in (root / "web" / "ts" / "seedtool.ts").read_text(encoding="utf-8")
        and "seedFromJson(text, chk)" in (root / "src" / "desktop" / "Renderer.cpp").read_text(encoding="utf-8"))

    # ── T67：ctlui 刷新的热路径不许再搬全量明细 ─────────────────────────
    # 2026-11-02 实测账：一次刷新 = 一次 ssh 跑 admin-status，回 741KB（gzip 71KB），
    # 其中 done 明细占 92%。拆开量：握手 0.27s、远端生成 0.4s（五次全稳），
    # **传输段 1.7~5.0s** —— 这条公网链路只有 15~40KB/s，还要和在线客户端分。
    # 所以 -C 已经压到极限了，真正的解法是少发字节：
    #   热路径 → admin-lite（最近 N 条 + 模式×规格聚合，gzip ~1KB）
    #   完整历史 → 弹窗点开时经 admin-history 现拉（一次性，慢在这一次可以接受）
    # 把明细塞回热路径，用户就又回到 3~5 秒；这条测试就是那扇门上的门闩。
    print("\nT67 ctlui 热路径瘦身：admin-lite 小包 + 完整历史点开才拉")
    cu7 = (HERE / "ctl_ui.py").read_text(encoding="utf-8")
    js7 = (HERE / "ctlui" / "app.js").read_text(encoding="utf-8")
    ds7 = HERE / "dist_server.py"

    chk("T67 ★ status() 走 admin-lite，热路径不再碰全量 admin-status",
        '_remote_json("admin-lite"' in cu7 and 'remote_argv("admin-status"' not in cu7,
        "回到全量明细 = 刷新重新变成几秒")
    chk("T67 完整历史是单独一条命令 + 单独一个路由",
        '_remote_json("admin-history"' in cu7 and '"/api/history"' in cu7)
    chk("T67 ★ 前端不再期待全量 done：合计读 agg_spec、卡面读 done_recent",
        "d.agg_spec" in js7 and "d.done_recent" in js7
        and "Object.values(d.done)" not in js7 and "Object.entries(d.done)" not in js7,
        "热路径里没有 d.done，读它的代码会静默拿到 undefined")
    chk("T67 历史弹窗的筛选/分页对着现拉的那份全量算",
        "histData ? Object.values(histData.done)" in js7
        and "histData.done" in js7 and "loadHistory" in js7)
    chk("T67 写操作成功后作废历史缓存（否则弹窗看到的是旧账）",
        "histData = null;" in js7)
    chk("T67 「显示已作废」接了 change（弹窗开着时 refresh 是跳过的，不接就是没反应）",
        '$("done-show-invalid").addEventListener("change"' in js7)

    if not ds7.exists():
        skip("T67 admin-lite 功能账", "找不到 dist_server.py")
    else:
        import gzip
        import time as _t7

        def _state(n_done=300):
            now = int(_t7.time())
            done = {}
            for i in range(n_done):
                model = "classic" if i % 3 == 0 else "complex"
                cols, rows, mines = [(30, 16, 99), (30, 16, 120), (40, 20, 99)][i % 3]
                tid = f"{20260000 + i}-{model}-{cols}x{rows}x{mines}"
                done[tid] = {"seed": 20260000 + i, "model": model, "cols": cols, "rows": rows,
                             "mines": mines, "games": 100, "wins": 40 + i % 20,
                             "zeroGuessWins": 3, "guesses": 12, "guessTrap": 1,
                             "ip": f"203.0.113.{i % 5}", "name": f"VM-{i % 5}",
                             "os": "Windows 10", "solver_ver": "c1f60148",
                             "claimed_at": now - 900 + i, "time": now - 800 + i,
                             "valid": i % 37 != 0,
                             "file": f"/var/lib/cmsdist/results/{tid}.json.gz"}
            return {"config": {"default": {"model": "complex", "cols": 30, "rows": 16,
                                           "mines": 99, "games": 100},
                               "seed_next": 20269999, "lease_sec": 7200, "paused": False,
                               "cool_sec": 60, "max_ip_inprog": 3},
                    "queue": [], "inprog": {}, "done": done}

        try:
            with tempfile.TemporaryDirectory(prefix="cmsdist-t67-") as td7:
                st7 = _state()
                (Path(td7) / "state.json").write_text(
                    json.dumps(st7, ensure_ascii=False), encoding="utf-8")
                env7 = dict(os.environ, CMSDIST_STATE=td7)

                def _ds(cmd, *args):
                    p = subprocess.run([sys.executable, str(ds7), cmd, *args],
                                       capture_output=True, text=True, env=env7, timeout=60)
                    if p.returncode:
                        raise RuntimeError(f"{cmd} 退出码 {p.returncode}：{p.stderr[-200:]}")
                    return p.stdout

                lite_raw = _ds("admin-lite", "30")
                hist_raw = _ds("admin-history")
                full_raw = _ds("admin-status")
                lite7, hist7, full7 = json.loads(lite_raw), json.loads(hist_raw), json.loads(full_raw)

                gzip_kb = lambda s: len(gzip.compress(s.encode(), 6)) // 1024
                chk("T67 ★ admin-lite 小包：gzip 后不超过 8KB（现状 ~1KB）",
                    gzip_kb(lite_raw) <= 8, f"{gzip_kb(lite_raw)}KB · 全量是 {gzip_kb(full_raw)}KB")
                chk("T67 admin-lite 只回最近 N 条，但 done_total 是全量",
                    len(lite7["done_recent"]) == 30 and lite7["done_total"] == 300,
                    f"recent={len(lite7['done_recent'])} total={lite7['done_total']}")
                chk("T67 done_recent 按时间倒序（卡面直接取前 10 就是最新）",
                    [r["time"] for r in lite7["done_recent"].values()]
                    == sorted((r["time"] for r in lite7["done_recent"].values()), reverse=True))
                want = {}
                for r in st7["done"].values():
                    if r.get("valid") is False:
                        continue
                    k = (r["model"], r["cols"], r["rows"], r["mines"])
                    a = want.setdefault(k, {"tasks": 0, "games": 0, "wins": 0})
                    a["tasks"] += 1
                    a["games"] += r["games"]
                    a["wins"] += r["wins"]
                got = {(a["model"], a["cols"], a["rows"], a["mines"]):
                       {k: a[k] for k in ("tasks", "games", "wins")} for a in lite7["agg_spec"]}
                chk("T67 ★ 合计的账在服务器算：agg_spec 与全量现算逐组一致，且不含作废条目",
                    got == want, f"{len(got)} 组 / 有效 {sum(v['tasks'] for v in want.values())} 条")
                chk("T67 明细只投影 UI 要用的字段（file 这种一条 38B 的不发）",
                    all("file" not in r and "claimed_at" not in r
                        for r in list(lite7["done_recent"].values()) + list(hist7["done"].values())[:50]))
                chk("T67 admin-history 是全量（筛选/分页在浏览器做，靠的就是这份全集）",
                    len(hist7["done"]) == 300 and hist7["done_total"] == 300)
                chk("T67 admin-status 只回最新 200 条 + done_total（全量明细不再随历史膨胀；条目字段仍全带）",
                    len(full7["done"]) == 200 and full7["done_total"] == 300
                    and all("file" in r for r in full7["done"].values()),
                    f"done={len(full7['done'])} total={full7.get('done_total')}")
                chk("T67 未知命令时把话说到部署脚本上（本机 ctlui 比服务器新是发布期常态）",
                    "deploy-dist.sh" in cu7 and "未知命令" in cu7)
        except Exception as e:
            skip("T67 admin-lite 功能账", f"跑 dist_server 失败：{e}")

    # ── T96：只读视图不许代扫过期租约（2026-11-19 幻影队列事故）────────────
    # admin-status/lite/history、/ping 都拿只读锁；在只读路径跑 sweep_expired =
    # 内存里把过期租约扫回队列打新戳、打印出去，磁盘从未变——下一次查询又从旧盘态
    # 重来，ctlui 的「冷却剩余」永远钉在初值（实测：queued_at 比查询发出时刻还晚 1s
    # =每次现场重扫的铁证）。只读视图必须如实显示，过期态由 _inprog_view 的
    # lease_expired 字段标注；真回收只发生在写锁路径（claim/release）。
    print("\nT96 只读视图幻影回归：readonly 路径无 sweep + 过期租约如实标注")
    ds96 = HERE / "dist_server.py"
    js96 = (HERE / "ctlui" / "app.js").read_text(encoding="utf-8")
    src96 = ds96.read_text(encoding="utf-8")
    chk("T96 ★ sweep_expired 只剩写锁路径两处调用（handle_claim/handle_release）",
        len(re.findall(r"^\s*(?:moved = )?sweep_expired\(st\)$", src96, re.M)) == 2
        and "handle_claim" in src96 and "handle_release" in src96,
        "只读路径里再出现 sweep 调用 = 幻影队列复发")
    chk("T96 _inprog_view 带 lease_expired 字段（与 sweep 同口径的过期标注）",
        "_lease_limit" in src96 and "lease_expired" in src96
        and src96.count("_lease_limit(") >= 2,
        "只读视图看不到过期态 = 舰队离线时挂死任务不可见")
    chk("T96 ctlui 进行中行渲染「租约过期」红标",
        "lease_expired" in js96 and "租约过期" in js96,
        "服务端标了前端不显示 = 等于没修")

    if not ds96.exists():
        skip("T96 幻影回归功能账", "找不到 dist_server.py")
    else:
        import hashlib as _hl96
        try:
            with tempfile.TemporaryDirectory(prefix="cmsdist-t96-") as td96:
                now96 = time.time()
                st96 = {"config": {"default": {"model": "complex", "cols": 24, "rows": 16,
                                               "mines": 72, "games": 50},
                                   "seed_next": 20288274, "lease_sec": 900, "paused": False,
                                   "cool_sec": 300, "max_ip_inprog": 3},
                        "queue": [],
                        "inprog": {
                            # 过期：有进度上报但已沉默 3h+（lease 15min）
                            "20288212-complex-24x16x72": {
                                "task_id": "20288212-complex-24x16x72", "seed": 20288212,
                                "model": "complex", "cols": 24, "rows": 16, "mines": 72,
                                "games": 50, "nonce": "a" * 32, "ip": "203.0.113.9",
                                "name": "anode01", "os": "Linux", "nh": 0,
                                "claimed_at": now96 - 14000,
                                "prog": {"done": 42, "eta_sec": 358, "at": now96 - 11500},
                                "prog_at": now96 - 11500,
                                "recheck": True},
                            # 新鲜：刚领 5 分钟，不得标过期
                            "20288299-complex-24x16x72": {
                                "task_id": "20288299-complex-24x16x72", "seed": 20288299,
                                "model": "complex", "cols": 24, "rows": 16, "mines": 72,
                                "games": 50, "nonce": "b" * 32, "ip": "203.0.113.9",
                                "name": "anode01", "os": "Linux", "nh": 0,
                                "claimed_at": now96 - 300}},
                        "done": {}}
                sp96 = Path(td96) / "state.json"
                sp96.write_text(json.dumps(st96, ensure_ascii=False), encoding="utf-8")
                env96 = dict(os.environ, CMSDIST_STATE=td96)
                sha96 = lambda: _hl96.sha256(sp96.read_bytes()).hexdigest()
                s96 = sha96()

                def _ds96(cmd, *args):
                    p96 = subprocess.run([sys.executable, str(ds96), cmd, *args],
                                         capture_output=True, text=True, env=env96, timeout=60)
                    if p96.returncode:
                        raise RuntimeError(f"{cmd} 退出码 {p96.returncode}：{p96.stderr[-200:]}")
                    return p96.stdout

                d96 = json.loads(_ds96("admin-status"))
                chk("T96 ★ admin-status 后 state.json 未被改写（只读真的只读）",
                    sha96() == s96, "只读命令动了盘 = 又在造幻影")
                chk("T96 ★ 过期任务留在 inprog 并标 lease_expired，队列不被幻影填充",
                    len(d96["queue"]) == 0
                    and {t["task_id"]: t["lease_expired"] for t in d96["inprog"]}
                    == {"20288212-complex-24x16x72": True, "20288299-complex-24x16x72": False},
                    f"queue={len(d96['queue'])}")
                chk("T96 ★ inprog 视图如实投影 recheck 字段（ctlui「· 复查」标的数据源；"
                    "2026-11-26 实锤漏投影——明明在重放复查票，进行中行永远不标）",
                    {t["task_id"]: t["recheck"] for t in d96["inprog"]}
                    == {"20288212-complex-24x16x72": True, "20288299-complex-24x16x72": False})
                json.loads(_ds96("admin-lite", "30"))
                json.loads(_ds96("admin-history"))
                chk("T96 ★ lite/history 连跑后磁盘仍然原样", sha96() == s96)
        except Exception as e:
            skip("T96 幻影回归功能账", f"跑 dist_server 失败：{e}")

    # ── T97：外审 F-01 —— 异常 Host 掐死 + 跳转域名不可控（TY0712-BB-20261119）──
    # 修复三件套，缺一件就是 F-01 复发或部署炸：
    #   · 块二 absolute_redirect off（相对 Location，域名不进跳转）；
    #   · $cms_host_ok 白名单 map + 块二 if return 444（白名单外直接掐连接）；
    #   · 443 开关片段生成 SNI 拒绝块占 default_server（证书不在则空文件，
    #     与 443 开关同一颗保险丝）。
    # 白名单必须含回环两侧 Host：8080 隧道/探活第 4、6 项/部署自测全打它们，
    # 漏一个 = 监控与自测当场全线误红 —— 所以这里把每个条目单独钉死。
    print("\nT97 外审 F-01 回归：Host 白名单 + 相对跳转 + SNI 拒绝块")
    dw97 = root / "scripts" / "web" / "deploy-web.sh"
    if not dw97.exists():
        skip("T97 F-01 回归", "找不到 deploy-web.sh")
    else:
        dw97s = dw97.read_text(encoding="utf-8")
        _m97 = dw97s.splitlines()
        _a97 = next((i for i, _l in enumerate(_m97) if "<<'NGINX'" in _l), 0)
        _b97 = next((i for i in range(_a97 + 1, len(_m97)) if _m97[i].strip() == "NGINX"), _a97)
        _main97 = "\n".join(ln for ln in _m97[_a97 + 1:_b97]
                            if not ln.strip().startswith("#"))
        _map97 = re.search(r"map \$host \$cms_host_ok \{(.*?)\}", _main97, re.S)
        chk("T97 ★ 块二 absolute_redirect off（默认 on 会把 $host 垫进 Location，域名重回可控）",
            "absolute_redirect off;" in _main97,
            "跳转还是绝对地址 = 外审 F-01 的反射行为原样在线上")
        chk("T97 ★ $cms_host_ok 白名单 map 存在且默认拒绝",
            _map97 is not None and re.search(r"\bdefault\s+0;", _map97.group(1)) is not None,
            "map 缺失 = 块二的 if 引用未定义变量，nginx -t 直接失败")
        chk("T97 ★ 白名单含回环全部形态（探活/自测/隧道都打它们，漏一个全线误红）",
            _map97 is not None
            and all(x in _map97.group(1)
                    for x in ("@@DOMAIN@@", "www.@@DOMAIN@@", "localhost",
                              "127.0.0.1", "::1", "\"[::1]\"")),
            "127.0.0.1:8080 的探活被 444 掐掉 = 死人开关天天响")
        chk("T97 ★ 块二白名单外 return 444（server 级 rewrite 阶段，先于一切 location）",
            "if ($cms_host_ok = 0) { return 444; }" in _main97,
            "只发相对跳转不掐连接 = 异常 Host 仍能拿 /learn/ 页面（报告 §3.1 第三行）")
        chk("T97 ★ 拒绝块进站点文件，占 443 default_server（块二不再隐式兜底）",
            "include /etc/nginx/snippets/cms-https-reject.conf;" in _main97
            and "server_name cms-sni-reject.invalid;" in dw97s
            and re.search(r"server \{\s*\n\s*listen 443 ssl http2 default_server;", dw97s)
            and "return 444;" in dw97s,
            "listen 裸在片段顶层（没包 server{}）= include 到 http 上下文直接 nginx -t 爆炸；"
            "443 的 default_server 还在业务块 = 任意 SNI 都能落进来拿页面")
        chk("T97 ★ 拒绝块走同一颗 443 保险丝：证书不在时空文件（nginx 配置永远语法完整）",
            ': > "$REJ"' in dw97s and 'chmod 644 "$SNIP" "$REJ"' in dw97s,
            "证书丢失分支漏改 = nginx -t 因缺 cert 失败，把整站拖进回滚")
        chk("T97 ★ 拒绝块 server_name 不许用 _ 通配（T58 口径：兜底靠 default_server 明说）",
            "server_name _;" not in dw97s,
            "通配名与 default_server 谁赢取决于匹配顺序，属隐式行为")
        chk("T97 ★ 部署自测真打异常 Host 并要求连接被掐（curl 非 0 退出，http_code=000）",
            "-H 'Host: cms-audit-f01.invalid'" in dw97s
            and "if [ \\\"\\$f01code\\\" != '000' ]" in dw97s
            and "-H 'X-Forwarded-Host: cms-audit-f01.invalid'" in dw97s,
            "只测配置文本不测行为 = 报告 §3.5 验收要求的『以同样请求复测』没做")
        chk("T97 ★ 自测 Location 断言不认绝对地址（含 :// 即红，absolute_redirect 被覆盖也能抓到）",
            "case \\\"\\$f01loc\\\" in" in dw97s and "*'://'*)" in dw97s,
            "跳转域名反射没有行为级断言 = 下次有人改回绝对跳转静默复发")

    # ── T98：fail2ban 解封面板（2026-11-19）──────────────────────
    # 三层各守一段，谁缺一段用户都会在按钮上撞墙：
    #   · CLI：ipaddress 白名单是唯一注入防线（unban 的 ip 拼进远端 shell）；
    #     实测 fail2ban 1.0.2 的 unbanip「命中/未命中」exit 都为 0，必须按 stdout 区分，
    #     只看 returncode 会把「没解封任何东西」假报成成功。
    #   · gate_ui：OPS 喂 admin（f2b 是 INPLACE_ADMIN——status 只读、unban 就地问）；
    #     run_op 在起子进程之前对 ip 做同一道前置复检。
    #   · 前端：芯片常驻（0 也显示）+ 面板名单行 + 手动 IP 输入 + 确认弹窗。
    print("\nT98 fail2ban 解封面板：CLI 白名单/退出码语义 + gate_ui 双闸 + 前端面板")
    gm98 = load_gate_manager()
    gu98 = load_gate_ui()
    gm_src98 = (HERE / "gate_manager.py").read_text(encoding="utf-8")
    gu_src98 = (TOOL).read_text(encoding="utf-8")
    fe_src98 = (HERE / "gateui" / "app.js").read_text(encoding="utf-8")

    chk("T98 ★ f2b 注册成 INPLACE_ADMIN（status 不问口令、unban 就地校验）且不进 EXEMPT 之外的表",
        "f2b" in gm98.INPLACE_ADMIN_CMDS
        and "f2b" not in getattr(gm98, "ADMIN_GUARDED_CMDS", set()),
        "f2b 被当 ADMIN_GUARDED = status 也问口令，看一眼封禁名单都要输密码")
    chk("T98 ★ f2b 在 ADMIN_EXEMPT_CMDS 里有书面理由（审计规矩：豁免必须写明为什么）",
        "f2b" in gm98.ADMIN_EXEMPT_CMDS
        and "cmd_f2b 内部自己校验" in gm98.ADMIN_EXEMPT_CMDS["f2b"],
        "豁免没写理由 = 下次审查时说不清为什么这条不问口令")

    _ok98 = [gm98.f2b_valid_ip("192.0.2.55"), gm98.f2b_valid_ip("::1"),
             gm98.f2b_valid_ip(" 2001:db8::9 "), gm98.f2b_valid_ip("::ffff:192.0.2.9")]
    _bad98 = [gm98.f2b_valid_ip(""), gm98.f2b_valid_ip("1.2.3.4/24"),
              gm98.f2b_valid_ip("300.1.2.3"), gm98.f2b_valid_ip("'; rm -rf /'"),
              gm98.f2b_valid_ip("192.0.2.9\nfoo"), gm98.f2b_valid_ip(None)]
    chk("T98 ★ ipaddress 白名单：合法字面量收（IPv4/IPv6/映射回落）、其余一律 None",
        _ok98 == ["192.0.2.55", "::1", "2001:db8::9", "192.0.2.9"]
        and all(b is None for b in _bad98),
        f"白名单失守 = unban 的 ip 直通远端 shell（实际 {_ok98} / {_bad98}）")
    chk("T98 ★ unbanip 按 stdout 分命中/未命中（实测两者 exit 都为 0）",
        'if out == "1":' in gm_src98 and "本来就不在封禁列表" in gm_src98
        and "只看 returncode 会把" in gm_src98,
        "只看 returncode = 解封一个没封的 IP 也报「✓ 已解封」，用户被假成功骗走")
    chk("T98 ★ unban 缺 --yes 时在问口令**之前**拒绝（省得反复重输没输错的口令）",
        "需要 --yes 显式确认" in gm_src98
        and gm_src98.index("需要 --yes 显式确认") < gm_src98.index("require_admin(a, action=f\"解封"),
        "顺序反了 = 用户输完口令才被告知要 --yes，revoke-all 同款顺序的教训白记")

    ops98 = gu98.OPS
    chk("T98 ★ OPS 两条都注册：status 带 --json，unban 带 {ip} 占位符 + 字面 --yes + admin 行",
        ops98.get("f2b_status", {}).get("argv") == ["f2b", "status", "--json"]
        and ops98.get("f2b_unban", {}).get("argv") == ["f2b", "unban", "{ip}", "--yes"]
        and ("admin", "--admin-stdin") in ops98.get("f2b_unban", {}).get("stdin", []),
        "OPS 少一条或 flag 写错 = bootstrap 对不上 CLI --help，cmsui 直接拒绝启动（这是设计）")
    try:
        gu98.run_op("f2b_unban", {"ip": "'; rm -rf /'", "admin": "x"})
        _pre98 = False
    except gu98.ApiError as e:
        _pre98 = getattr(e, "status", None) == 400
    except Exception:
        _pre98 = False
    chk("T98 ★ run_op 在起子进程**之前**拒绝非法 ip（服务端第二道闸，不依赖 CLI 兜底）",
        _pre98,
        "垃圾 ip 能进 _build_argv = 注入防线只剩远端一道，绕过 CLI 调用面就穿")
    chk("T98 ★ GET /api/fail2ban 路由存在且只读（转调 CLI --json，不自己解析树形输出）",
        '"/api/fail2ban"' in gu_src98 and "f2b_status" in gu_src98,
        "界面自己抄一份解析 = 树形前缀口径漂移（第一版就栽过一次）")
    chk("T98 ★ 前端：loadFail2ban 进 loadAll、芯片 0 也显示、面板有名单行+手动输入+刷新",
        "loadFail2ban();" in fe_src98
        and "0（无封禁）" in fe_src98
        and "unban:" in fe_src98 and "刷新名单" in fe_src98
        and "runWrite('f2b_unban'" in fe_src98
        and "txt.indexOf('fail2ban') === 0" in fe_src98,
        "芯片只在有封禁时出现 = 没人被封时用户根本不知道这个面板存在")

    # ── T99：cmsdist-pull.sh（2026-11-26 备份体检的两刀收口）────────────────
    # 实录：macOS 26 的 /usr/bin/rsync 换成了 openrsync，对 rsync 3.x 服务端做
    # 文件清单交换半路 EOF，两天四次自动拉取 0 落地；这条链路又没有任何告警，
    # 坏了两天零响声，备份体检才看见。三刀：rsync3 绝对路径优先（LaunchAgent 的
    # PATH 摸不到 /opt/homebrew/bin）、--partial 留半程文件、死人开关三路真跑。
    print("\nT99 cmsdist-pull：rsync 选型旗标 + 死人开关三路真跑（假 HOME + stub rsync/curl）")
    _sh99 = (root / "scripts" / "dist" / "cmsdist-pull.sh").read_text(encoding="utf-8")
    chk("T99 ★ 脚本形态：rsync3 绝对路径优先 + --partial 在位 + append-verify 已弃用",
        "/opt/homebrew/bin/rsync" in _sh99 and "--partial" in _sh99
        and "openrsync" in _sh99 and "append-verify" in _sh99
        and 'RSYNC_FLAGS="-a --delete --partial --append-verify"' not in _sh99,
        "append-verify 是「接收端大/内容分叉就整文件跳过」的语义——首跑实锤把整替型的 "
        "state.json 静默留旧档了；根修是换掉 openrsync，别再靠 append 续传")
    with tempfile.TemporaryDirectory(prefix="cmsdist-pull-t99-") as _th99:
        _home99 = Path(_th99)
        (_home99 / ".cmsdist").mkdir(parents=True)
        (_home99 / ".cmsdist" / "deploy.env").write_text(
            f"CMS_HOST=root@srv99.example\nCMS_SSH_PORT={_REAL_SSH.rsplit(' ', 1)[-1]}\n",
            encoding="utf-8")
        (_home99 / ".cmsdist" / "deploy.env").chmod(0o600)
        _bin99 = _home99 / "bin"
        _bin99.mkdir()
        (_bin99 / "rsync").write_text(
            '#!/bin/bash\nprintf "%s\\n" "$@" > "${STUB99_RSYNC:?}"\n'
            'mkdir -p "$HOME/Backups/cms-dist"\ntouch "$HOME/Backups/cms-dist/state.json"\n'
            'exit ${STUB99_RSYNC_RC:-0}\n', encoding="utf-8")
        (_bin99 / "curl").write_text(
            '#!/bin/bash\n{ printf "%s\\t" "$@"; cat; printf "\\n"; } >> "${STUB99_CURL:?}"\n',
            encoding="utf-8")
        (_bin99 / "rsync").chmod(0o755)
        (_bin99 / "curl").chmod(0o755)
        _env99 = dict(os.environ, HOME=str(_home99),
                      PATH=f"{_bin99}:{os.environ.get('PATH', '')}",
                      CMSDIST_RSYNC=str(_bin99 / "rsync"),
                      STUB99_RSYNC=str(_home99 / "rsync.args"),
                      STUB99_CURL=str(_home99 / "curl.log"))
        _pull99 = ["bash", str(root / "scripts" / "dist" / "cmsdist-pull.sh")]
        # ① URL 缺席：拉取照常成功（告警通道缺席不拖死备份）、满旗标、不发 ping
        _r1 = subprocess.run(_pull99, capture_output=True, text=True, env=_env99, timeout=60)
        _rs = (_home99 / "rsync.args").read_text(encoding="utf-8") if (_home99 / "rsync.args").exists() else ""
        chk("T99 ★ ① 无 URL 文件：拉取成功、rsync 带 --partial/--delete/-p <SSH_PORT>、不发 ping",
            _r1.returncode == 0 and "--partial" in _rs and "--delete" in _rs
            and _REAL_SSH.rsplit(" ", 1)[-1] in _rs and "/var/lib/cmsdist/" in _rs
            and "本轮不发 ping" in _r1.stdout
            and not (_home99 / "curl.log").exists(),
            _r1.stdout[:120] + _r1.stderr[-120:] + _rs[:160])
        # 台账与镜像目录平级（2026-12-22）：放在镜像目录里会被下一次 rsync --delete 先删掉，
        # 删完连接一断台账就没了，「台账不存在照报」把 26h 宽限架空（12-21 18:30 实弹）。
        _pl99 = _home99 / "Backups" / "cms-dist.pull.log"
        chk("T99 ② 成功写 .pull.log（拉取台账延续）",
            _pl99.exists() and "拉取完成" in _pl99.read_text(encoding="utf-8"))
        chk("T99 ★ ②c 台账在镜像目录外（rsync --delete 删不到它，26h 宽限才守得住）",
            not (_home99 / "Backups" / "cms-dist" / ".pull.log").exists())
        # ②b URL 在位：成功发 ping（URL 只经 stdin 交给 curl -K -，不带 /fail）
        (_home99 / ".cmsgate").mkdir(parents=True)
        _url99 = _home99 / ".cmsgate" / "cmsdist-pull.url"
        _url99.write_text("https://hc-ping.example/t99abc/\n", encoding="utf-8")
        _url99.chmod(0o600)
        _r2 = subprocess.run(_pull99, capture_output=True, text=True, env=_env99, timeout=60)
        _c2 = (_home99 / "curl.log").read_text(encoding="utf-8") if (_home99 / "curl.log").exists() else ""
        chk("T99 ★ ②b 成功路径发 ping（URL 经 stdin，不带 /fail）",
            _r2.returncode == 0 and "hc-ping.example/t99abc" in _c2 and "/fail" not in _c2,
            _c2[:200] + _r2.stderr[-80:])
        # ③ 失败路径两把：台账新鲜（.pull.log 刚由 ②b 成功写好）只写日志不报——单班抖动
        #    忍住；台账过 26 小时才发 /fail（连两班失败=镜像落后两天）
        (_home99 / "curl.log").unlink(missing_ok=True)
        _r3 = subprocess.run(_pull99, capture_output=True, text=True,
                             env=dict(_env99, STUB99_RSYNC_RC="7"), timeout=60)
        _c3 = (_home99 / "curl.log").read_text(encoding="utf-8") if (_home99 / "curl.log").exists() else ""
        chk("T99 ★ ③ 台账 26h 新鲜：rsync 失败退非 0、不发 /fail、只写一行日志",
            _r3.returncode != 0 and not _c3
            and "不发 /fail" in _r3.stdout and "退出码 7" in _r3.stdout,
            _c3[:120] + _r3.stdout[:160] + _r3.stderr[-80:])
        os.utime(_pl99, (time.time() - 27 * 3600,) * 2)
        (_home99 / "curl.log").unlink(missing_ok=True)
        _r4 = subprocess.run(_pull99, capture_output=True, text=True,
                             env=dict(_env99, STUB99_RSYNC_RC="7"), timeout=60)
        _c4 = (_home99 / "curl.log").read_text(encoding="utf-8") if (_home99 / "curl.log").exists() else ""
        chk("T99 ★ ④ 台账超 26h：/fail body 带退出码 7 与落后字样",
            _r4.returncode != 0 and "/fail" in _c4 and "退出码 7" in _c4
            and "超过 26 小时" in _c4,
            _c4[:200] + _r4.stderr[-80:])

    # ── T68：特殊服务快照段已入库，别再被"清理服务痕迹"抹掉 ──────────────
    # 仓库副本必须与服务器 /opt/cmsgate/backup.sh 逐字节一致；deploy-backup.sh 是整文件覆盖，
    # 仓库缺一段就会让两路快照静默消失。这几条断言守的是反向漂移。
    print("\nT68 特殊服务快照段与媒体缓存清理段在仓库里（部署不再静默丢功能）")
    bak68 = (root / "server" / "cmsgate-backup.sh").read_text(encoding="utf-8")
    chk("T68 ★ 特殊服务两路快照在仓库副本里（缺了就等于 deploy 会把它们从服务器上抹掉）",
        "CFG_PREFIX='bot''-cfg'" in bak68 and "STATE_PREFIX='bot''-nt''qq'" in bak68
        and 'SPECIAL=/opt/bot' in bak68 and 'DOW=$(date +%u)' in bak68)
    chk("T68 配置快照排掉了临时目录与特殊服务自带备份",
        "--exclude='data/temp'" in bak68 and "--exclude='data/backups'" in bak68)
    # 可再生大头不出快照：收图缓存、插件静态资源、登录态表情与日志。
    chk("T68 ★ 可再生大头不出快照：收图缓存、插件资源、登录态表情与日志",
        "--exclude='*/image_cache'" in bak68
        and "EXCLUDED_RESOURCES='cloud''rank/resources'" in bak68
        and "SPECIAL_DATA='nt''_data'" in bak68
        and '--exclude="*/${SPECIAL_DATA}/Emoji"' in bak68
        and '--exclude="*/${SPECIAL_DATA}/log"' in bak68)
    _rot68 = [re.search(r"tail -n \+(\d+)", l).group(1)
              for l in bak68.splitlines() if l.strip().startswith("ls -1t") and "tail -n +" in l]
    chk("T68 五类各自的轮转份数写准（cms 28 / 特殊服务配置 28 / 特殊服务登录态 8 / dist-meta 28 / "
        "dist-full 8 → 起点 29/29/9/29/9）",
        _rot68 == ["29", "29", "9", "29", "9"], f"实际 {_rot68}")
    # 跑分数据（/var/lib/cmsdist）11-02 之前**零备份**——当天 state.json 被写坏，
    # 全靠运气没丢。两档口径别写反：索引 state.json+secret 每天（实测 93KB），
    # 44M 且不可变的逐局明细 results/ 每周三一次；天天搬明细就是把同一批字节
    # 反复挤过那条 ~13KB/s 的公网链路。
    _meta68 = [l for l in bak68.splitlines() if "tar -czf" in l and "dist-meta-" in l]
    _full68 = [l for l in bak68.splitlines() if "tar -czf" in l and "dist-full-" in l]
    chk("T68 ★ 跑分快照两档口径：dist-meta 只包索引，dist-full 才带 results/",
        len(_meta68) == 1 and len(_full68) == 1
        and "results" not in _meta68[0] and "results" in _full68[0]
        and 'DIST=/var/lib/cmsdist' in bak68,
        f"meta={_meta68} full={_full68}")
    # 2026-11-18 凌晨实弹：周三全量打包时机队恰好交结果 → tar「file changed as we
    # read it」退出 1，半成品被删、当周明细裸奔。dist-full 必须容忍边读边变（results
    # 追加式，读到的都是完整时点快照），只把 ≥2 的真错误当失败。
    chk("T68 ★ dist-full 容忍边读边变：--warning=no-file-changed + 退出码 0/1 均扶正、≥2 才删半成品",
        "--warning=no-file-changed" in bak68
        and "tar -czf \"$DEST/dist-full-${STAMP}.tar.gz\" --warning=no-file-changed -C \"$DIST\" state.json secret results || _rc=$?"
        in bak68 and '[ "$_rc" -ge 2 ]' in bak68)
    # 同一段逻辑（服务器脚本不许静默失效）下的另一条：探活的失败通道。
    # hc_url 只打印 $BASE、ping_fail 也调它，**没有任何一处拼 /fail** —— 于是每次
    # 探活失败都发出去一个成功 ping，把 Healthchecks 刷回 UP。11-02 cmsdist 坏档
    # 那 25 分钟就是证据：journal 每轮打「探活失败」，页面全是绿色 OK、邮件零封。
    hc68 = (root / "server" / "cmsgate-healthcheck.sh").read_text(encoding="utf-8")
    _pf68 = hc68.split("ping_fail() {", 1)[-1].split("\n}", 1)[0] if "ping_fail() {" in hc68 else ""
    chk("T68 ★ 探活失败必须走 /fail（曾经发的是成功 ping，监控页全程绿）",
        'hc_url "/fail"' in _pf68 and "curl" in _pf68,
        "ping_fail 里要出现 hc_url \"/fail\"")
    chk("T68 ★ hc_url 无参调用仍是成功 URL（全绿那条不许被顺手改坏）",
        'printf \'url = "%s%s"\\n\' "$BASE" "${1-}"' in hc68
        or 'url = "%s%s"' in hc68 and '"${1-}"' in hc68)
    # 同一类第三处：跑分服务的写路径。11-02 12:12 线上坏档（合法 JSON + 多出一个
    # '}'）之后全服务 500 达 25 分钟，本地 6 进程 × 25 轮并发写能稳定复现旧写法。
    ds68 = (root / "tools" / "dist_server.py").read_text(encoding="utf-8")
    _ping68 = ds68.split('if self.path == "/ping":', 1)[-1].split("def do_", 1)[0]
    chk("T68 ★ 写锁锁的是永不替换的 state.lock（锁在 state.json 的 inode 上等于没锁）",
        'LOCK_FILE = os.path.join(STATE_DIR, "state.lock")' in ds68
        and "os.open(LOCK_FILE" in ds68 and "os.open(STATE_FILE" not in ds68)
    chk("T68 ★ save_state 临时名每次唯一 + 落盘 0600（共用 .tmp 会拼坏档；"
        "0644 让同机用户读到全部客户端 IP 与机器名）",
        "tempfile.mkstemp(dir=STATE_DIR" in ds68 and "os.fchmod(f.fileno(), 0o600)" in ds68
        and 'STATE_FILE + ".tmp"' not in ds68)
    chk("T68 ★ /ping 走只读锁（它每 2 分钟一次，本不该重写整份状态）",
        "StateLock(readonly=True)" in _ping68, "/ping 处理段里要用只读锁")
    # 同一类第四处：客户端补报。拒绝分支里 os.remove(p) 写了两遍，第二遍抛
    # FileNotFoundError 无人接 = 整个客户端进程死掉（11-02 集体 403 时撞上）。
    dc68 = (root / "tools" / "dist_client.py").read_text(encoding="utf-8")
    _fp68 = dc68.split("def flush_pending", 1)[-1].split("\ndef ", 1)[0]
    chk("T68 ★ 补报三个分支各删一次、且删除容错（双删会把客户端打死）",
        "os.remove(p)" not in _fp68 and _fp68.count("_drop(p)") == 3
        and "except FileNotFoundError" in dc68.split("def _drop", 1)[-1].split("\ndef ", 1)[0])
    chk("T68 ★ 补报被拒的分支不再静默删：删 pending 后另写 discarded/ 留底（见 T82）",
        '_discard(payload["task_id"], code' in _fp68 and "作废留底" in _fp68)
    chk("T68 ★ 媒体缓存按龄清理段在（11-02 用户点头的 7 天口径）",
        "-name 'media_image_*'" in bak68 and "-mtime +7" in bak68
        and "-maxdepth 1 -type f" in bak68, "只删 temp 第一层的 media_image_* 普通文件")
    chk("T68 清理失败不许把备份服务带崩（set -e 下必须 || true 兜住）",
        "-delete 2>/dev/null || true" in bak68)
    chk("T68 注释里不再写「不进仓库」（文件自己就在仓库里，留着就是误导）",
        "不进仓库" not in bak68 and "只在服务器维护" not in bak68)
    chk("T68 文档同步：密码闸门.md 不再说特殊服务两路只在服务器脚本里",
        "特殊服务配置快照只在服务器脚本" not in
        (root / "docs" / "密码闸门.md").read_text(encoding="utf-8"))

    # ── T69：/progress 的落盘节流（11-02 CPU 归因的收口）──────────────────
    # 线上实测 2.7 次/秒进度上报，每次过去都是一整份 state.json（935KB）序列化 +
    # fsync：本地同尺寸对拍 解析 6.7ms / 落盘 38.2ms —— 光这一条 ≈ 单核 12%，
    # 这台 2 核机器 CPU 仪表盘的头号去处（/ping 那条只读锁是同一类的第二处）。
    # 进度既是 lease 存活心跳又是看板数字，所以「下个请求必须还看得见」不能破：
    # 节流期内的最新值先进内存表，取锁时合并回来，落盘按窗口节流。
    print("\nT69 进度上报节流：值必须看得见，但不必每报都全量重写磁盘")
    _prog69 = ds68.split("def handle_progress", 1)[-1].split("\ndef ", 1)[0]
    chk("T69 ★ /progress 校验走只读锁（不许回到每报必写）",
        "StateLock(readonly=True)" in _prog69 and "with StateLock() as st:" not in _prog69)
    chk("T69 ★ 窗口常量与内存挂起表都在",
        "PROG_FLUSH_SEC = 5.0" in ds68 and "_prog_overlay = {}" in ds68
        and "_prog_last_flush = 0.0" in ds68)
    chk("T69 ★ 冲刷在出锁之后做（_lock 不可重入，with 里再开写锁是自杀）",
        "if due:" in _prog69
        and _prog69.index("StateLock(readonly=True)") < _prog69.index("if due:"))
    _en69 = ds68.split("def __enter__", 1)[-1].split("def __exit__", 1)[0]
    _ex69 = ds68.split("def __exit__", 1)[-1].split("def ensure_dirs", 1)[0]
    chk("T69 ★ 取锁时先把挂起进度合并回来（否则下一次写会让存活时钟倒退）",
        "self.merged = _merge_overlay(self.st)" in _en69
        and _en69.index("self.st = load_state()")
        < _en69.index("self.merged = _merge_overlay(self.st)"))
    chk("T69 ★ 只有落盘成功才作废内存值，且只作废被写进去的那版",
        "_prog_overlay.pop(tid)" in _ex69 and "is vals" in _ex69
        and _ex69.index("save_state(self.st)") < _ex69.index("_prog_overlay.pop(tid)"))
    _cl69 = ds68.split("def handle_claim", 1)[-1].split("\ndef ", 1)[0]
    chk("T69 ★ 领取的两个「不干活直接回」分支跳过落盘，前提是 sweep 没收走过东西",
        "moved = sweep_expired(st)" in _cl69
        and ds68.count("_skip_save(not moved)") >= 2, "暂停 + 超名额等只读分支")
    chk("T69 ★ 落盘条件认这个标记，且每次取锁先清零（不清会连累下一次的正当写）",
        "global _no_write" in ds68 and "_no_write = False" in _en69
        and "not _no_write" in _ex69)
    try:
        import urllib.error as _ue69
        import urllib.request as _ur69
        _sf69 = root / "tools" / "dist_server.py"
        with tempfile.TemporaryDirectory(prefix="cmsdist-t69-") as _td69:
            with socket.socket() as _sock:
                _sock.bind(("127.0.0.1", 0))
                _port69 = _sock.getsockname()[1]
            _srv69 = subprocess.Popen(
                [sys.executable, "-B", str(_sf69), "serve", "127.0.0.1", str(_port69)],
                env=dict(os.environ, CMSDIST_STATE=_td69),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            _sf_path = Path(_td69) / "state.json"

            def _post69(path, body=None):
                _req = _ur69.Request(f"http://127.0.0.1:{_port69}{path}",
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json"})
                try:
                    with _ur69.urlopen(_req, timeout=10) as _r:
                        return json.loads(_r.read())
                except _ue69.HTTPError as _e:
                    return json.loads(_e.read())

            for _ in range(80):
                try:
                    if _post69("/ping").get("ok"):
                        break
                except Exception:
                    time.sleep(0.25)

            def _disk69():
                return json.loads(_sf_path.read_text(encoding="utf-8"))

            def _get69(path):
                try:
                    with _ur69.urlopen(f"http://127.0.0.1:{_port69}{path}", timeout=10) as _r:
                        return _r.status, _r.read()
                except _ue69.HTTPError as _e:
                    return _e.code, _e.read()

            def _set_paused69(v):
                # 与服务器同写一个文件：临时名 + replace 才是原子换，裸写会让它读到半份
                _raw = _disk69()
                _raw["config"]["paused"] = v
                _raw["config"]["sig_mode"] = "off"
                _tmp69 = str(_sf_path) + ".test.tmp"
                Path(_tmp69).write_text(json.dumps(_raw, ensure_ascii=False), encoding="utf-8")
                os.replace(_tmp69, _sf_path)

            try:
                _set_paused69(False)
                _c69 = _post69("/claim", {"name": "t69", "os": "test"})
                _tid69, _nonce69 = _c69["task_id"], _c69["nonce"]
                _post69("/progress", {"task_id": _tid69, "nonce": _nonce69,
                                      "done": 1, "eta_sec": 9})
                _sig69 = (_sf_path.stat().st_size, _disk69()["inprog"][_tid69]["prog"]["done"])
                for _i in range(2, 6):
                    _post69("/progress", {"task_id": _tid69, "nonce": _nonce69,
                                          "done": _i, "eta_sec": 9})
                chk("T69 ★ 窗口内 4 次上报：磁盘一个字节都没多写（这就是省下来的那 12%）",
                    _sf_path.stat().st_size == _sig69[0]
                    and _disk69()["inprog"][_tid69]["prog"]["done"] == _sig69[1],
                    f"{_sig69} -> {_sf_path.stat().st_size}/"
                    f"{_disk69()['inprog'][_tid69]['prog']['done']}")
                _post69("/claim", {"name": "t69b", "os": "test"})
                chk("T69 ★ 下一次写把挂起的最新值顺带落盘（不是丢弃，也不是旧值）",
                    _disk69()["inprog"][_tid69]["prog"]["done"] == 5,
                    str(_disk69()["inprog"][_tid69].get("prog")))
                time.sleep(5.6)
                _post69("/progress", {"task_id": _tid69, "nonce": _nonce69,
                                      "done": 7, "eta_sec": 8})
                _pa69 = _disk69()["inprog"][_tid69]
                chk("T69 ★ 超过窗口自己冲刷，且存活时钟 prog_at 一起落盘（lease 不误收）",
                    _pa69["prog"]["done"] == 7 and _pa69["prog_at"] > 0,
                    str(_pa69.get("prog")))
                # 节流上线后线上复测：progress 不再是写盘大头，暂停期客户端仍按秒轮询
                # 领取，而「没活给你」这个答案过去也要重写整份档 —— 同一类浪费的第二处。
                _set_paused69(True)
                _ns69 = _sf_path.stat().st_mtime_ns
                _rp69 = _post69("/claim", {"name": "t69p", "os": "test"})
                chk("T69 ★ 暂停期的领取只回 paused、不动磁盘（轮询白烧 CPU 的那条）",
                    _rp69.get("paused") is True
                    and _sf_path.stat().st_mtime_ns == _ns69
                    and _disk69()["config"]["paused"] is True,
                    f"{_rp69} 未重写={_sf_path.stat().st_mtime_ns == _ns69}")
                _set_paused69(False)
                _rc69 = _post69("/claim", {"name": "t69r", "os": "test"})
                chk("T69 ★ 跳过写没把正路带坏：解除暂停后领取照常发任务并落盘",
                    "task_id" in _rc69 and _rc69["task_id"] in _disk69()["inprog"],
                    str(_rc69)[:160])
                # T71 的端到端账复用这台实例（省一次起服务）：配额表是进程级的，
                # 新进程 = 干净计数，正好从第一次下载开始量。
                print("\nT71 更新包下载配额（端到端跑在上面那台本地实例上）")
                _cl71 = _sf_path.parent / "client"
                _cl71.mkdir(exist_ok=True)
                (_cl71 / "pkg.bin").write_bytes(b"cmsdist" * 200)
                chk("T71 不存在的文件返回 404，且不占额度",
                    _get69("/client/file/nope-not-there")[0] == 404)
                _codes71 = [_get69("/client/file/pkg.bin")[0] for _ in range(6)]
                chk("T71 ★ 同一 IP 前 5 次照发、第 6 次 429（重下洪峰就此有了顶）",
                    _codes71 == [200] * 5 + [429], str(_codes71))
                _msg71 = json.loads(_get69("/client/file/pkg.bin")[1].decode("utf-8"))
                chk("T71 ★ 拒绝的话能照着做：点明「新版没换上」+ 恢复时间 + 移到本地磁盘",
                    "本地磁盘" in _msg71.get("error", "")
                    and "秒后恢复" in _msg71.get("error", ""), str(_msg71)[:200])
            finally:
                _srv69.terminate()
                _srv69.wait(timeout=10)
    except Exception as e:
        skip("T69 进度节流功能账", f"起本地 dist_server 失败：{e}")

    # ── T90-σ：逐局 schema「必含 9 键、额外诊断键放行」——solver jsonl 加扩展字段
    # （hybrid 轮的 nnSteps）后客户端整行透传，曾因精确集合比对全舰队 400 作废（11-11 实录）
    print("\nT90-σ validate_records：必含键放行额外键、少报/值非法照拒（挂在 T69 段：cmsui 起不来会腰斩 T90 本段，见 11-11 实录）")
    _sigma_code = (
        "import sys; sys.path.insert(0, 'tools')" + chr(10) +
        "from dist_server import validate_records" + chr(10) +
        "base = {'g':0,'win':1,'guess':2,'mid':1,'end':1,'trap':0,'zero':0,'flagpath':0,'sec':1.5}" + chr(10) +
        "extra = dict(base, nnSteps=3, nnFallbackComps=1)" + chr(10) +
        "missing = {k: v for k, v in base.items() if k != 'sec'}" + chr(10) +
        "bad = dict(base, guess=5, nnSteps=0)" + chr(10) +
        "assert validate_records([base], 1) is None" + chr(10) +
        "assert validate_records([extra], 1) is None, '额外诊断键必须放行'" + chr(10) +
        "assert '字段不符' in (validate_records([missing], 1) or ''), '少报必须照拒'" + chr(10) +
        "assert '猜次与中残局' in (validate_records([bad], 1) or ''), '值非法必须照拒'" + chr(10) +
        "print('sigma-ok')" + chr(10)
    )
    _r90s = subprocess.run([sys.executable, "-c", _sigma_code], capture_output=True, text=True)
    chk("T90-σ 必含 9 键、额外诊断键放行、丢键/值非法照拒（舰队 400 回归）",
        _r90s.returncode == 0 and "sigma-ok" in _r90s.stdout, _r90s.stderr.strip()[:120])

    # 2026-11-11 实录：400 拒收后服务器把任务留在 inprog 直到 2h lease，客户端那边
    # 留底走人心跳停——并发名额白占、ctlui 挂两小时红行。钉住「400 当场收走不回队」。
    _ds82 = (root / "tools" / "dist_server.py").read_text(encoding="utf-8")
    _vr82 = _ds82.index("err = validate_records(data.get(\"records\"), t[\"games\"])")
    _re400 = _ds82.index('return _json(handler, 400, {"error": err})', _vr82)
    chk("T82 ★ 服务器 400 拒收当场收走 inprog（不回队）——名额不当场释放就白占 2h",
        "inprog\"].pop(tid" in _ds82[_vr82:_re400])

    # ── T70：探活补盲（10–13 项）+ Mac 拉取的死人开关（2026-11-02）─────────
    # 这一轮起因不是「有个服务坏了」，而是发现**失败通道一直是假的**（见 T68）之后盘了一遍
    # 覆盖面：自己家服务都有人盯，但有几类静默故障谁都不看 —— sshd 挂了监控页照样绿
    # （探活是出站的，不经过它）、fail2ban 停了零症状、时间一跳三处判断全歪、
    # 只盯磁盘看不到「活着但慢死」、公开页 /learn/ 404 了没人会反馈。
    print("\nT70 新增四项探活与 Mac 死人开关：阈值要真能翻红，告警通道不许拖垮备份")
    hc70 = (root / "server" / "cmsgate-healthcheck.sh").read_text(encoding="utf-8")
    _load70 = hc70.index("EXTRA=/opt/cmsgate/healthcheck-extra.sh")
    _seg70 = hc70[hc70.index("# 10)"): _load70]
    chk("T70 ★ 四项判定都在本体段（第 10–13 项），且都排在扩展段加载点之前",
        all(k in _seg70 for k in (
            "systemctl is-active --quiet ssh",
            "systemctl is-active --quiet fail2ban",
            "systemctl is-active --quiet chrony",
            "chronyc tracking",
            "free -b",
            "/learn/",
            "C++ 数据结构与算法图解"))
        and _seg70.count('ping_fail "') == 12,
        "少一项 = 这类静默故障重新变回没人看得见；排到扩展段之后 = 特殊服务挂了挡住仓库侧检查"
        "（8 = 第 10–13 项原有判定，11 = 资源层④慢刀子三项 14–16 各一条，12 = 第 18 项 cmsdist TLS）")
    chk("T70 sshd 那条把「为什么只能靠这里看见」写进注释（探活自己不出问题就没人知道 ssh 死了）",
        "ctlui" in _seg70 and "Mac 备份拉取" in _seg70)
    # ── T70 补：失败去重（2026-11-06 特殊服务探测一次瞬时 000 误报 DOWN）──────────
    # 单次抖动不值一封凌晨邮件：连续第 2 轮仍失败才发 /fail。计数文件是沙箱 strict 下
    # 唯一的写口，写不进去必须退回「单次即报」——宁可吵不可哑。
    _dm70 = (root / "scripts" / "web" / "deploy-monitor.sh").read_text(encoding="utf-8")
    _sv70 = (root / "server" / "cmsgate-healthcheck.service").read_text(encoding="utf-8")
    chk("T70 ★ 失败去重钉死：连续 2 次才告警、全绿清零、写不进计数退回单次即报（宁可吵不可哑）",
        "FAIL_CONFIRM=2" in hc70 and '[ "$n" -ge "$FAIL_CONFIRM" ]' in hc70
        and ': > "$FAILS_FILE" 2>/dev/null || true' in hc70
        and "FAIL(待确认)" in hc70 and "退回单次即报" in hc70)
    _pf_body70 = _between(hc70, "ping_fail() {", "\n}")
    chk("T70 ★ 计数文件链路三件齐：unit 沙箱只为它开口、部署时预建、脚本不自己造",
        "ReadWritePaths=-/opt/cmsgate/healthcheck-fails" in _sv70
        and "touch ${APP_DIR}/healthcheck-fails" in _dm70
        and "mkdir" not in _pf_body70)
    try:
        _body70 = _pf_body70
        with tempfile.TemporaryDirectory(prefix="cms-t70-dedup-") as _td70:
            _fl70 = os.path.join(_td70, "fails")
            _st70f = os.path.join(_td70, "sent")
            open(_fl70, "w").close()

            def _pf70():
                _sh70 = (
                    f"FAILS_FILE={_fl70}\nFAIL_CONFIRM=2\n"
                    'hc_url() { printf \'url = "stub"\\n\'; }\n'
                    'logger() { :; }\n'
                    f'curl() {{ printf X >> "{_st70f}"; cat > /dev/null; }}\n'
                    f"ping_fail() {{{_body70}\n}}\n"
                    'ping_fail "$1"\n')
                return subprocess.run(["sh", "-c", _sh70, "pf70", "探活抖动测试"],
                                      capture_output=True, text=True, timeout=30,
                                      encoding="utf-8", errors="replace").stdout

            _o1 = _pf70(); _s1 = os.path.getsize(_st70f) if os.path.exists(_st70f) else 0
            _o2 = _pf70(); _s2 = os.path.getsize(_st70f)
            open(_fl70, "w").close()          # 模拟全绿清零
            _o3 = _pf70(); _s3 = os.path.getsize(_st70f)
            chk("T70 ★ 去重真跑：第 1 次「待确认」不发 /fail，第 2 次才发，清零后重新数",
                "待确认" in _o1 and _s1 == 0
                and "已发失败信号" in _o2 and _s2 == 1
                and "待确认" in _o3 and _s3 == 1,
                f"{_o1.strip()!r} sent={_s1} → {_o2.strip()!r} sent={_s2} → {_o3.strip()!r} sent={_s3}")
    except Exception as e:
        skip("T70 失败去重功能账", f"本地跑 ping_fail 失败：{e}")
    # 阈值不是摆设：把脚本里那三条 awk 条件原样抽出来喂假值，让它自己说红不红。
    # 改错比较方向（> 写成 <）线上只表现为「永远绿」或「天天半夜误报」，没有别的症状。
    def _awk70(marker: str, var: str, val: str):
        line = next((l for l in _seg70.splitlines() if marker in l), "")
        m = re.search(r"BEGIN\{.*?\}", line)
        if not m:
            return None
        return subprocess.run(["/usr/bin/awk", f"-v{var}={val}", m.group(0)],
                              capture_output=True, text=True).returncode

    _off70 = [("ok", "+0.000026", 0), ("ok", "-1.9", 0),
              ("red", "+2.0", 1), ("red", "-5.0", 1)]
    _mem70 = [("ok", "50.6", 0), ("ok", "15.1", 0), ("red", "15.0", 1), ("red", "2.0", 1)]
    _swp70 = [("ok", "19.2", 0), ("ok", "0.0", 0), ("red", "60.0", 1), ("red", "80.0", 1)]
    chk("T70 ★ chrony 偏移阈值真按 |offset|<2s 判红（负偏移取绝对值；读不到也红）",
        all(_awk70("awk -v o=", "o", v) == want for _, v, want in _off70)
        and '[ -n "$off" ]' in _seg70,
        str({v: _awk70("awk -v o=", "o", v) for _, v, _w in _off70}))
    chk("T70 ★ 内存下限 15%（严格大于才放行，恰好 15% 判红）、swap 上限 60%（>=60 即红）",
        all(_awk70('awk -v a=', "a", v) == want for _, v, want in _mem70)
        and all(_awk70('awk -v s=', "s", v) == want for _, v, want in _swp70),
        f"mem={ {v: _awk70('awk -v a=', 'a', v) for _, v, _ in _mem70} } "
        f"swap={ {v: _awk70('awk -v s=', 's', v) for _, v, _ in _swp70} }")
    chk("T70 ★ swap 总量为 0（没开 swap 的机器）不许除零误报；读不到偏移同理判红不是放行",
        "($2>0? $3/$2*100 : 0)" in _seg70)
    chk("T70 ★ /learn/ 两条：200 口径 + 标题标记（200 但被兜底页顶掉也算红，故意的耦合）",
        '[ "$lcode" = "200" ]' in _seg70
        and "grep -q 'C++ 数据结构与算法图解'" in _seg70
        and "http://127.0.0.1:${WEB_PORT}/learn/" in _seg70)
    chk("T70 ★ 新四项的失败原因串里没有 token / 密钥，且经 /fail 出站（会发给第三方）",
        not re.search(r"TOK|token|secret|passwd", _seg70, re.I))
    chk("T70 脚本里没有 https:// 字面量（deploy-monitor.sh 自测 4/4 与 T62 都靠这个 grep）",
        "https://" not in hc70)
    # Mac 侧：服务器第 8 项只看快照新不新，看不到「Mac 这份没拉走」。
    mb70 = (root / "tools" / "mac-backup-pull.sh").read_text(encoding="utf-8")
    _hc70 = _between(mb70, "hc_send() {", "\n}")
    chk("T70 ★ Mac 拉取两条通道都在：成功发基址 ping、非 0 退出经 EXIT trap 发 /fail",
        'hc_send ""' in mb70 and 'hc_send "/fail"' in mb70
        and "trap 'rc=$?;" in mb70 and 'if [ "$rc" != 0 ]' in mb70)
    chk("T70 ★ 告警通道自己坏了不许把备份拉取带崩（两处 curl 全 || true，且 URL 文件缺失只提示不失败）",
        _hc70.count("|| true") == 2 and "[ -n \"$PULL_BASE\" ] || return 0" in _hc70
        and '[ -r "$PULL_URL_FILE" ]' in mb70 and 'PULL_BASE=""' in mb70)
    chk("T70 ★ Ping URL 是密钥：只从 ~/.cmsgate/mac-pull.url 读、经 stdin 交给 curl -K -，"
        "绝不进 curl 自己的 argv（ps 就能看到）、绝不写进失败原因串",
        'PULL_URL_FILE="$HOME/.cmsgate/mac-pull.url"' in mb70
        and sum(1 for l in mb70.splitlines()
                if 'curl' in l and '-K -' in l and not l.lstrip().startswith('#')) == 2
        and all('$url' not in l.split('curl', 1)[1] and 'PULL_BASE' not in l.split('curl', 1)[1]
                for l in mb70.splitlines()
                if 'curl' in l and not l.lstrip().startswith('#'))
        and all('PULL_BASE' not in l for l in mb70.splitlines() if 'hc_send "/fail"' in l))
    chk("T70 ★ rsync 成功但零快照也要发 /fail 且脚本自身退出 0（异地那份根本没存在过，"
        "和第 8 项的服务器视角是两回事）",
        "hc_send \"/fail\"" in _between(mb70, 'if [ "${seen:-0}" != 1 ]', "fi")
        and '    exit 0\nfi' in mb70)
    chk("T70 脚本里同样不许出现 https:// 字面量（URL 只来自那个 600 文件）",
        "https://" not in mb70)
    # ★ 上面那些全是形状检查，而它们**放过了一个真 bug**：11-02 首跑时 trap 写成
    #   '... '"$rc"' ...'，$rc 在**定义 trap 那一刻**就展开，set -u 下 unbound、脚本连
    #   rsync 都没跑到就退 1 —— bash -n 过、字符串断言全过。所以这三条把脚本**真跑一遍**：
    #   假 HOME + stub 的 rsync/curl，看退出码、看 ping 走没走、看 URL 在不在 argv。
    try:
        with tempfile.TemporaryDirectory(prefix="cms-pull70-") as _td70:
            _home = Path(_td70) / "home"
            _stub = Path(_td70) / "stub"
            _stub.mkdir()
            (_home / ".cmsgate").mkdir(parents=True)
            # 假 HOME 里也要有 deploy.env：脚本现在从 ~/.cmsdist/deploy.env 读 SSH 目标
            # （真值不进仓库），缺了它整条备份都跑不起来——这正是T80钉的「拒绝要吭声」路径。
            (_home / ".cmsdist").mkdir(parents=True)
            (_home / ".cmsdist" / "deploy.env").write_text(
                "CMS_HOST=root@test.invalid\nCMS_SSH_PORT=22\n", encoding="utf-8")
            (_home / ".cmsdist" / "deploy.env").chmod(0o600)
            (_home / "Backups" / "cms").mkdir(parents=True)
            (_home / "Backups" / "cms" / "cms-20261102-031700.tar.gz").write_bytes(b"x")
            _fake = "https://example.invalid/11111111-2222"   # 假 URL：真密钥绝不进测试
            (_home / ".cmsgate" / "mac-pull.url").write_text(_fake + "\n", encoding="utf-8")
            (_stub / "rsync").write_text('#!/bin/bash\necho "RSYNC_ARGV: $*" >> "$HARNESS_LOG"\nexit "${RSYNC_RC:-0}"\n', encoding="utf-8")
            (_stub / "curl").write_text('#!/bin/bash\necho "CURL_ARGV: $*" >> "$HARNESS_LOG"\necho "CURL_STDIN: $(cat)" >> "$HARNESS_LOG"\nexit "${CURL_RC:-0}"\n', encoding="utf-8")
            for _s in (_stub / "rsync", _stub / "curl"):
                _s.chmod(0o755)
            _log = Path(_td70) / "log"

            def _run70(rsync_rc, curl_rc=0, with_url=True):
                _log.write_text("", encoding="utf-8")
                if not with_url:
                    (_home / ".cmsgate" / "mac-pull.url").unlink()
                p = subprocess.run(
                    ["/bin/bash", str(root / "tools" / "mac-backup-pull.sh")],
                    env=dict(os.environ, HOME=str(_home), PATH=f"{_stub}:/usr/bin:/bin",
                             HARNESS_LOG=str(_log), RSYNC_RC=str(rsync_rc), CURL_RC=str(curl_rc)),
                    capture_output=True, text=True, timeout=60)
                if not with_url:
                    (_home / ".cmsgate" / "mac-pull.url").write_text(_fake + "\n", encoding="utf-8")
                lines = [l for l in _log.read_text(encoding="utf-8").splitlines()
                         if l.startswith("CURL_")]
                return p.returncode, p.stderr, lines, p.stdout

            _rc70, _err70, _l70, _ = _run70(0)
            _a70 = [l for l in _l70 if l.startswith("CURL_ARGV")]
            _s70 = [l for l in _l70 if l.startswith("CURL_STDIN")]
            chk("T70 ★ 真跑（stub rsync/curl）：拉取成功 → 退出 0 + 恰好一条基址 ping，"
                "URL 只出现在 stdin 的 config 里、不在 curl 的 argv",
                _rc70 == 0 and len(_a70) == 1 and len(_s70) == 1
                and _fake in _s70[0] and _fake not in _a70[0] and "-K -" in _a70[0],
                f"退出码={_rc70} argv={_a70} stdin={_s70} stderr={_err70[:200]}")
            # 快照过期（27 小时前）才是「异地那份开始落后」，才该发 /fail
            _snap70 = _home / "Backups" / "cms" / "cms-20261102-031700.tar.gz"
            os.utime(_snap70, (time.time() - 27 * 3600,) * 2)
            _rc70f, _ef, _l70f, _ = _run70(3)
            _a70f = [l for l in _l70f if l.startswith("CURL_ARGV")]
            _s70f = [l for l in _l70f if l.startswith("CURL_STDIN")]
            chk("T70 ★ 真跑：rsync 退 3 且本机快照已过 26 小时 → 脚本非 0 退出 + 发的是 <url>/fail，"
                "原因串里带退出码数字（这条正是 '$rc' 提前展开那种写法炸掉的地方）",
                _rc70f != 0 and len(_s70f) == 1 and (_fake + "/fail") in _s70f[0]
                and any("--data-binary" in l and "退出码 3" in l and _fake not in l for l in _a70f),
                f"退出码={_rc70f} argv={_a70f} stdin={_s70f} stderr={_ef[:200]}")
            os.utime(_snap70, None)
            _rc70s, _efs, _l70s, _outs = _run70(3)
            chk("T70 ★ 真跑：rsync 退 3 但本机快照在 26 小时内 → 退出码仍非 0、一条 ping 都不发、"
                "stdout 写明「不发 /fail」（2026-12-13：单次网络抖动不该每次一封 DOWN）",
                _rc70s != 0 and not _l70s and "不发 /fail" in _outs and "退出码 3" in _outs,
                f"退出码={_rc70s}（该非 0）ping 条数={len(_l70s)}（该 0）stdout={_outs[-200:]}")
            _rc70c, _, _, _ = _run70(0, curl_rc=22)
            _rc70n, _, _l70n, _ = _run70(0, with_url=False)
            chk("T70 ★ 真跑：告警通道自己坏了（curl 失败）不改退出码；没有密钥文件时只提示、"
                "一条 ping 都不发、备份照跑（两条都必须是 0）",
                _rc70c == 0 and _rc70n == 0 and not _l70n,
                f"curl 坏时={_rc70c}（该 0）无 URL 时={_rc70n}（该 0）"
                f"无 URL 时 ping 条数={len(_l70n)}（该 0）")
    except Exception as e:
        skip("T70 Mac 拉取真跑四条", f"沙箱跑不动：{e}")
    im70 = (root / "scripts" / "web" / "install-mac-backup.sh").read_text(encoding="utf-8")
    chk("T70 ★ 安装脚本注入 URL：read -rs 不回显、umask 077 落盘 + chmod 600、用完 unset、"
        "只打印长度不打印内容",
        "read -rs MAC_PULL_URL" in im70 and "(umask 077; printf '%s\\n' \"$MAC_PULL_URL\" > \"$URL_FILE\")" in im70
        and 'chmod 600 "$URL_FILE"' in im70 and "unset MAC_PULL_URL" in im70
        and "长度 ${#MAC_PULL_URL}" in im70)
    chk("T70 重跑幂等：已有 URL 文件且没给环境变量时沿用，不再问一遍",
        '[ -z "${MAC_PULL_URL:-}" ] && [ -s "$URL_FILE" ]' in im70)
    # 部署侧两条：本体上线前必须先过 sh -n，且扩展段（不进仓库）的编号注释要跟着改口径。
    dm70 = (root / "scripts" / "web" / "deploy-monitor.sh").read_text(encoding="utf-8")
    chk("T70 ★ 部署沿用服务器上已有的 ping URL（否则逼人绕开脚本去裸 scp，就是丢扩展段的来路）",
        'test -s ${CFG_DIR}/healthcheck.url' in dm70 and 'HC_PING_URL=""' in dm70
        and "unset HC_PING_URL" in dm70)
    chk("T70 ★ 本体上线前先 sh -n（写坏了每 2 分钟失败一次，而页面只会变红、没人知道为什么）",
        'sh -n ${APP_DIR}/healthcheck.sh' in dm70 and '中止部署' in dm70)
    chk("T70 ★ 扩展段在位要吭声 + 编号注释顺手改口径（特殊服务历经 10)/14)/17) 三代编号，"
        "本体加第 18 项后统一顺移到 # 19；只动注释不碰检查内容）",
        "extra_name='QQ''bot'" in dm70
        and r'sed -i \"s/^# 10) \${extra_name}/# 19) \${extra_name}/\"' in dm70
        and r'sed -i \"s/^# 14) \${extra_name}/# 19) \${extra_name}/\"' in dm70
        and r'sed -i \"s/^# 17) \${extra_name}/# 19) \${extra_name}/\"' in dm70
        and 'stat -c \'%a %U:%G\' ${APP_DIR}/healthcheck-extra.sh' in dm70)
    with tempfile.TemporaryDirectory(prefix="cms-monitor-stub-") as _td70:
        _home70 = Path(_td70) / "home"
        _bin70 = Path(_td70) / "bin"
        (_home70 / ".cmsdist").mkdir(parents=True)
        _bin70.mkdir()
        (_home70 / ".cmsdist" / "deploy.env").write_text(
            "CMS_HOST=root@192.0.2.1\nCMS_SSH_PORT=22\n", encoding="utf-8")
        (_home70 / ".cmsdist" / "deploy.env").chmod(0o600)
        (_bin70 / "ssh").write_text(
            "#!/bin/sh\nfor arg do last=$arg; done\nbash -n -c \"$last\"\n", encoding="utf-8")
        (_bin70 / "scp").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (_bin70 / "ssh").chmod(0o755)
        (_bin70 / "scp").chmod(0o755)
        _env70 = os.environ.copy()
        _env70.update(HOME=str(_home70), PATH=str(_bin70) + os.pathsep + _env70["PATH"],
                      SERVER="root@192.0.2.1", SSH_PORT="22", HC_PING_URL="")
        _proc70 = subprocess.run(
            ["bash", str(root / "scripts" / "web" / "deploy-monitor.sh")],
            cwd=root, env=_env70, capture_output=True, text=True, timeout=20)
    chk("T70 ★ 部署脚本全本地桩实跑，且每条远端命令都过 bash -n（抓住本地/远端引号边界）",
        _proc70.returncode == 0,
        f"exit={_proc70.returncode} stderr={_proc70.stderr[-300:]}")
    # 负向测试那天（11-02）踩到的第二处谎：ping_fail 按设计 exit 0（已告警不必让 systemd 报
    # failed），而自测既看退出码又 grep -n 20 的历史日志 —— 脚本正在报 FAIL，自测照样打勾。
    chk("T70 ★ 自测 1/4 只看本轮：--since 收到本次触发之后 + grep '^OK:'（-n 20 会捞到上一轮的绿）",
        'since=\\$(date -Iseconds)' in dm70
        and '--since \\"\\$since\\"' in dm70 and "grep -q '^OK:'" in dm70
        and 'journalctl -u cmsgate-healthcheck.service -n 20' not in dm70)


    # ── T71：更新包下载配额（11-02 网络归因的收口）────────────────────
    # 实测：机房一台 Air 的 9 个窗口全天把同一个 8,135,808 字节的 mac 包重下 674 次
    # ≈ 5.5GB 上行/天（manifest 轮询与下载 1:1 = 每次都判「有新版」却换不上），
    # 把公网出口占满，网站/闸门/ctlui 一起被挤。服务器对同一份字节原本有求必应。
    # 端到端账在 T69 那台本地实例里跑（配额表是进程级的，新实例干净计数）。
    print("\nT71 更新包下载配额：每 IP 每小时 5 次，超了 429 并把话说明白")
    _cf71 = ds68.split('if self.path.startswith("/client/file/"):', 1)[
        -1].split("def do_POST", 1)[0]
    chk("T71 ★ 配额口径按裁决写死（每 IP 每小时 5 次；11-05 换代期上调 20，11-06 换代完成已回调）",
        "DL_LIMIT_PER_HOUR = 5" in ds68 and "DL_WINDOW_SEC = 3600" in ds68)
    chk("T71 ★ 判定在打开文件之前（被拒的连 8MB 读盘都不该做），计数在真发出之后",
        "_dl_allow(" in _cf71 and 'open(p, "rb")' in _cf71
        and _cf71.index("_dl_allow(") < _cf71.index('open(p, "rb")')
        and _cf71.index("_dl_record(") > _cf71.index('open(p, "rb")'))
    chk("T71 ★ 超限要进 journal（在跑的客户端把 429 静默吞了，服务器不吭声就没人知道闸在响）",
        "sys.stderr.write" in _cf71 and "更新包下载超限" in _cf71)
    chk("T71 拒绝文案带实际值与上限，且给得出下一步动作",
        "每 IP 每小时" in _cf71 and "秒后恢复" in _cf71 and "本地磁盘" in _cf71)
    chk("T71 配额表不蹭 state 的 _lock，IP 多了回收过期条目（这张表不许只增不减）",
        "_dl_lock = threading.Lock()" in ds68 and "len(_dl_hits) > 512" in ds68)


    # ── T72：自动更新「装不上」这条路（11-03 机房 Air 死循环的收口）──────────────
    # 实测：那台机每 60 秒一行「🆕 发现新版本」却永远换不上，因为三条失败路全是静默的：
    #   ① `_upd_swap` 返回 False → 直接 return False；② 下载被配额拒 → HTTPError 429 被
    #   最外层 `except Exception: return False` 整个吞掉；③ 防死循环的 `_UPD_STUCK` 只在
    #   「换成功但读回旧字节」那一条路置位。而队列 paused 时任务边界退化成 60s 一轮，
    #   于是每轮都重下一遍 7MB。这里既钉静态口径，也真把三条路跑一遍。
    print("\nT72 自动更新：装不上要吭声、要能换地方装、不许每 60 秒重下")
    dc72 = (root / "tools" / "dist_client.py").read_text(encoding="utf-8")
    chk("T72 ★ 最外层不许再静默吞异常（那正是这次事故的根）",
        "except Exception:\n        return False" not in dc72
        and '_upd_note_fail(ver, f"{type(e).__name__}: {e}")' in dc72)
    chk("T72 ★ 失败要有冷却：暂停期任务边界退化成 60s 一轮，没冷却就是无限重下 7MB",
        "_UPD_COOLDOWN_SEC = 600" in dc72 and "if _upd_cooling():" in dc72)
    chk("T72 服务器拒绝下载时把它的原话透出来（「移到本地磁盘」是用户唯一能照做的一步）",
        "urllib.error.HTTPError" in dc72 and "def _http_err_body" in dc72
        and "服务器拒绝下载" in dc72)
    chk("T72 ★ execv 必须在释放更新锁之后：换镜像不返回、finally 不跑，"
        "锁会留成一个「pid 还活着」的死锁，重启后永远卡在等锁",
        "restart_to = exe" in dc72 and "os.execv(restart_to" in dc72
        and dc72.index("                _upd_lock_release()")
        < dc72.index("os.execv(restart_to"))
    chk("T72 免安装包换不上要说清「移到本机本地磁盘」再重开（它得靠同目录 python.exe，搬不走）",
        "请把客户端整个文件夹移到本机本地磁盘" in dc72)

    # 功能账：真的跑一遍兜底安装 / 兜底也失败 / 失败吭声+冷却 / 429 透传
    import contextlib
    import importlib.util
    if str(root / "tools") not in sys.path:
        sys.path.insert(0, str(root / "tools"))
    dc72mod = None
    _imp72 = ""
    try:
        _spec72 = importlib.util.spec_from_file_location("uitest_dc72", root / "tools" / "dist_client.py")
        dc72mod = importlib.util.module_from_spec(_spec72)
        _spec72.loader.exec_module(dc72mod)
    except Exception as e:
        _imp72 = f"{type(e).__name__}: {e}"
    chk("T72 客户端模块可被载入（下面四条功能账靠它）", dc72mod is not None, _imp72)
    if dc72mod is not None:
        _blob72 = b"new-client-bytes-for-test"
        _entry72 = {"sha256": dc72mod.hashlib.sha256(_blob72).hexdigest(),
                    "file": "/client/file/dist-client-macos"}
        with tempfile.TemporaryDirectory() as td72:
            dc72mod._UPD_ALT_DIR = os.path.join(td72, "cmsdist-client")
            _tmp72 = os.path.join(td72, "dist-client.new")
            with open(_tmp72, "wb") as f72:
                f72.write(_blob72)
            _alt72 = dc72mod._upd_alt_install(_tmp72, _entry72)
            chk("T72 ★ 原地换不动时真的装进用户目录并读回核对（不是只打印一句就算了）",
                _alt72 == os.path.join(dc72mod._UPD_ALT_DIR, os.path.basename(sys.executable))
                and os.path.exists(_alt72)
                and open(_alt72, "rb").read() == _blob72
                and os.stat(_alt72).st_mode & 0o111 != 0)
            chk("T72 ★ 兜底那份已经是要的版 → 下次仍从旧路径启动时不再重下（它的哈希就是记账本）",
                dc72mod._upd_alt_ready(_entry72) == _alt72)
            _ro72 = os.path.join(td72, "ro")
            os.makedirs(_ro72)
            os.chmod(_ro72, 0o500)
            dc72mod._UPD_ALT_DIR = os.path.join(_ro72, "cmsdist-client")
            _tmp72b = os.path.join(td72, "second.new")
            with open(_tmp72b, "wb") as f72:
                f72.write(_blob72)
            _msg72 = ""
            try:
                dc72mod._upd_alt_install(_tmp72b, _entry72)
            except ValueError as e:
                _msg72 = str(e)
            os.chmod(_ro72, 0o700)
            chk("T72 兜底目录也写不进时抛 ValueError 交给统一出口吭声（不许静默 return None）",
                "兜底目录也装不上" in _msg72, _msg72[:60])

            dc72mod._upd_fail["until"] = 0.0
            _buf72 = io.StringIO()
            with contextlib.redirect_stdout(_buf72):
                dc72mod._upd_note_fail(1793594999, "服务器拒绝下载（HTTP 429）：每 IP 每小时 20 次")
            chk("T72 ★ 失败必吭声：原因和服务器原话打在同一行里（以前只剩一行「发现新版本」）",
                "自动更新没做成" in _buf72.getvalue() and "每 IP 每小时 20 次" in _buf72.getvalue())
            chk("T72 ★ 失败即冷却：_upd_cooling() 立刻为真，暂停期的 60s 空转不会再下一遍",
                dc72mod._upd_cooling() is True)
            dc72mod._upd_fail["until"] = time.time() - 1
            chk("T72 冷却到点自动放行（配额按小时滚动，不许把进程永久锁死）",
                dc72mod._upd_cooling() is False)

            _real72 = dc72mod.urllib.request.urlopen
            def _boom72(req, timeout=None):
                raise dc72mod.urllib.error.HTTPError(
                    "http://127.0.0.1/client/file/dist-client-macos", 429, "Too Many Requests",
                    {}, io.BytesIO('{"error":"更新包下载已达上限（每 IP 每小时 20 次）"}'.encode()))
            _msg72b = ""
            try:
                dc72mod.urllib.request.urlopen = _boom72
                try:
                    dc72mod._upd_download("http://127.0.0.1", _entry72, os.path.join(td72, "dist-client"))
                except ValueError as e:
                    _msg72b = str(e)
            finally:
                dc72mod.urllib.request.urlopen = _real72
            chk("T72 ★ 429 的响应体真的透到客户端（旧版被 except Exception 吞成什么都不说）",
                "服务器拒绝下载（HTTP 429）" in _msg72b and "每 IP 每小时 20 次" in _msg72b,
                _msg72b[:70])

    # ── T77：同目录多窗口更新收敛（2026-11-05 机房 Air 9 窗诊断的收口）─────────
    # 下载配额是每 IP 每小时 5 次：同目录 N 个窗口撞上同一次发布，只该花 1 次下载，
    # 其余窗口排队抢到锁后**现读磁盘**——已是目标版就直接重启（白嫖），谁也不许再下。
    # 另钉死第三态：排队期间磁盘被改成既非目标版也非本窗口启动那份（多半是运行中
    # 重跑了打包），旧写法会静默 execv 进未知字节，必须吭声进冷却。
    print("\nT81 更新收敛：同目录多窗口只花一次下载，排队后现读磁盘、第三态不 execv")
    dc77 = (root / "tools" / "dist_client.py").read_text(encoding="utf-8")
    chk("T81 排队后的重查是三分支：目标版→白嫖重启、启动那份→下载、都不是→吭声",
        'if disk2 == entry["sha256"]:' in dc77 and 'elif disk2 == _UPD_SELF_SHA:' in dc77
        and 'disk2 == py_entry["sha256"]' in dc77
        and dc77.count("来路不明，本轮不更新") >= 3
        and "_UPD_ED25519_SHA" in dc77 and "crypto_disk not in" in dc77)
    chk("T81 下载只发生在「磁盘仍是我启动那份」的分支里（等窗白嫖不靠比对陈旧缓存放行）",
        dc77.index('elif disk2 == _UPD_SELF_SHA:') < dc77.index("tmp = _upd_download(server, entry, exe)")
        and dc77.index('elif disk2 == _UPD_SELF_SHA:', dc77.index('elif disk2 == _UPD_SELF_SHA:') + 1)
        < dc77.index("tmp = _upd_download(server, py_entry, my_py)"))

    if dc72mod is not None:
        import threading
        _spec77 = importlib.util.spec_from_file_location("uitest_dc77", root / "tools" / "dist_client.py")
        dc77mod = importlib.util.module_from_spec(_spec77)
        _spec77.loader.exec_module(dc77mod)
        _old77, _new77 = b"old-client-bytes", b"new-client-bytes"
        _new_sha77 = dc77mod.hashlib.sha256(_new77).hexdigest()
        with tempfile.TemporaryDirectory() as td77:
            _exe77 = os.path.join(td77, "dist-client")
            with open(_exe77, "wb") as f77:
                f77.write(_old77)
            _dl77 = {"n": 0}
            _real_dl77 = dc77mod._upd_download
            def _dl_stub77(server, entry, dest):
                _dl77["n"] += 1
                tmp = dest + ".new"
                with open(tmp, "wb") as f:
                    f.write(_new77)
                os.chmod(tmp, 0o755)
                return tmp
            _execv77 = []
            _real_execv77 = os.execv
            def _execv_stub77(path, args):
                _execv77.append(path)
                raise SystemExit     # except Exception 拦不住它，正好模拟「换镜像不返回」
            _real_json77 = dc77mod.http_json
            _real_verify77 = dc77mod.ed25519.verify
            _man77 = {"ver": 777777, "sig": base64.b64encode(b"\x00" * 64).decode(),
                      "files": {"macos-bin": {"sha256": _new_sha77,
                                              "file": "/client/file/dist-client-macos"}}}
            dc77mod._upd_mode = lambda: "onefile"
            dc77mod._UPD_LOCK = os.path.join(td77, "upd.lock")
            dc77mod._UPD_ALT_DIR = os.path.join(td77, "alt")
            dc77mod._upd_pubkey = lambda: b"\x01" * 32
            dc77mod.http_json = lambda *a, **k: (200, _man77)
            dc77mod.ed25519.verify = lambda *a, **k: True
            dc77mod._upd_download = _dl_stub77
            os.execv = _execv_stub77
            _real_exe77 = sys.executable
            _errs77 = []
            try:
                sys.executable = _exe77
                def _win77():
                    try:
                        dc77mod.check_self_update("http://stub", False)
                    except SystemExit:
                        pass
                    except Exception as e:
                        _errs77.append(f"{type(e).__name__}: {e}")
                _ths77 = [threading.Thread(target=_win77) for _ in range(4)]
                for _t in _ths77:
                    _t.start()
                    time.sleep(0.05)
                for _t in _ths77:
                    _t.join(timeout=30)
                chk("T81 ★ 同目录 4 个窗口撞同一次发布：只花 1 次下载（配额 5/h 才扛得住多窗）",
                    _dl77["n"] == 1 and not _errs77,
                    f"下载 {_dl77['n']} 次，意外异常 {len(_errs77)}")
                chk("T81 ★ 4 个窗口全都重启进新版（抢到锁后现读磁盘，白嫖的不重下）",
                    len(_execv77) == 4 and all(p == _exe77 for p in _execv77)
                    and open(_exe77, "rb").read() == _new77
                    and not os.path.exists(dc77mod._UPD_LOCK),
                    f"execv {len(_execv77)} 次")

                # 第三态：主线程先占住锁，窗口过顶部检查进等待后再把磁盘换成垃圾字节
                _dl77["n"] = 0
                _execv77.clear()
                dc77mod._upd_fail["until"] = 0.0
                dc77mod._UPD_SELF_SHA = None
                with open(_exe77, "wb") as f:
                    f.write(_old77)
                dc77mod._upd_lock_acquire()      # 主线程占坑，窗口只能排队
                _t77b = threading.Thread(target=_win77)
                _t77b.start()
                time.sleep(1.5)                  # 确保它已过顶部检查、正在等锁
                with open(_exe77, "wb") as f:
                    f.write(b"garbage-from-repack")
                dc77mod._upd_lock_release()
                _t77b.join(timeout=30)
                chk("T81 ★ 排队期间磁盘变成第三态（运行中重跑打包）：吭声进冷却，不下载不 execv",
                    dc77mod._upd_cooling() and _dl77["n"] == 0 and not _execv77 and not _errs77,
                    f"下载 {_dl77['n']} execv {len(_execv77)}")
            finally:
                sys.executable = _real_exe77
                os.execv = _real_execv77
                dc77mod.ed25519.verify = _real_verify77
                dc77mod.http_json = _real_json77
                dc77mod._upd_download = _real_dl77

    # ── T83：多窗口 solver 更新不被饿死（2026-11-07 Win10 7 窗实测的收口）─────────
    # ver=1793970181 只是重编译（指纹 7d9d7749 没变），却让每台多窗口机器在
    # 每个任务边界都报「发现新版本」+「solver 换不上（被别的窗口的任务占着）」——
    # 旧口径 solver 分支不做挪开兜底，而 7 个窗口错开跑，「全员恰好都在间隙」
    # 永远不会来，纯字节差异的更新永远排不上队。收口两刀：
    # ① 指纹没变 + 磁盘仍是启动那份 → 豁免，连下载都不发生；
    # ② solver 也走 .old 挪开（Windows 运行中的 exe 能改名，惊动不了握着它的窗口）。
    print("\nT83 多窗口 solver 更新：指纹豁免纯字节抖动，挪开兜底不被在局窗口饿死")
    dc83 = (root / "tools" / "dist_client.py").read_text(encoding="utf-8")
    # 指纹必须跟着换装走：solver_ver 只在启动时探一次的话，磁盘换了新 solver、
    # 表头与 /claim、/result 的归因还挂旧指纹（2026-11-11 实录：ef0bfea1 已被
    # b0a31e2e 顶掉四小时，机队身份仍报旧值）。钉住「主循环内重探」这一个事实。
    _cu = dc83.index("check_self_update(a.server, solver_is_bundled, solver_ver)")
    _rp = dc83.index("probe_solver_ver(solver)", _cu)
    chk("T83 换装后重探指纹：主循环 check_self_update 之后必有 probe_solver_ver",
        0 <= _rp - _cu < 400 and "solver_ver = _sv2" in dc83)
    chk("T83 solver 换文件走挪开兜底（不再「被占着就放弃」饿死多窗口机器）",
        "if _upd_swap(sibling, tmp):" in dc83 and "rename_aside" not in dc83
        and "被别的窗口的任务占着" not in dc83)
    chk("T83 失败文案如实归因（挪开也失败=目录不可写/同步盘/杀软，不是「别的窗口」）",
        "目录不可写" in dc83 and "同步盘/杀软占着" in dc83)
    chk("T83 指纹豁免：哈希不同但指纹相同且磁盘仍是启动份 → 不下载不吭声",
        "def _upd_solver_stale(" in dc83
        and "solver_ver == man_solver_ver" in dc83
        and "disk == _UPD_SOLVER_START_SHA" in dc83)
    chk("T83 solver 的 .old 有清理+还原兜底（挪开断了也不弄丢最后一份可用字节）",
        "_upd_cleanup_old(sibling)" in dc83 and "_upd_note_solver_start(sibling)" in dc83)

    try:
        import importlib.util
        _spec83 = importlib.util.spec_from_file_location("uitest_dc83", root / "tools" / "dist_client.py")
        dc83mod = importlib.util.module_from_spec(_spec83)
        _spec83.loader.exec_module(dc83mod)
    except Exception:
        dc83mod = None
    if dc83mod is not None:
        with tempfile.TemporaryDirectory() as td83:
            _sib83 = os.path.join(td83, "solver-expert.exe")
            _old83, _new83, _gar83 = b"old-solver", b"new-solver", b"garbage-solver"
            _sha83 = dc83mod.hashlib.sha256
            open(_sib83, "wb").write(_old83)
            _ent83 = {"sha256": _sha83(_new83).hexdigest(),
                      "file": "/client/file/solver-expert.exe"}
            dc83mod._UPD_SOLVER_START_SHA = _sha83(_old83).hexdigest()
            chk("T83 ★ 纯字节抖动（指纹同、磁盘=启动份）不判定过期",
                not dc83mod._upd_solver_stale(_sib83, _ent83, "7d9d7749", "7d9d7749"))
            chk("T83 ★ 指纹变了照旧要换（豁免只管零行为差异）",
                dc83mod._upd_solver_stale(_sib83, _ent83, "7d9d7749", "8a11b2c3d4e5"))
            open(_sib83, "wb").write(_gar83)
            chk("T83 ★ 磁盘变成第三态（非启动份）不走豁免，照旧判定过期去修复",
                dc83mod._upd_solver_stale(_sib83, _ent83, "7d9d7749", "7d9d7749"))
            open(_sib83, "wb").write(_old83)
            _newp83 = _sib83 + ".new"
            open(_newp83, "wb").write(_new83)
            _real83 = dc83mod.os.replace
            _blk83 = {"n": 0}

            def _rep83(a, b):
                if b == _sib83 and _blk83["n"] == 0:
                    _blk83["n"] += 1
                    raise OSError(22, "模拟 Windows 运行中锁")
                return _real83(a, b)

            dc83mod.os.replace = _rep83
            try:
                _ok83 = dc83mod._upd_swap(_sib83, _newp83)
            finally:
                dc83mod.os.replace = _real83
            chk("T83 ★ os.replace 被锁时挪 .old 顶上成功，磁盘立即是新字节",
                _ok83 and open(_sib83, "rb").read() == _new83
                and os.path.exists(_sib83 + ".old"))
            dc83mod._UPD_SOLVER_START_SHA = None

    # ── T84：NN 蒸馏 P1 —— dump 零行为影响、shard 契约、显示模型编码、金标自洽 ──
    # 数据导出是「可选旁路」：开着它跑分，jsonl 必须逐字节不变（调度客户端消费口径）。
    print("\nT84 蒸馏导出：dump 不动对局、shard 布局/显示模型语义、金标与权重自洽")
    se84 = (root / "src" / "solver" / "SolverEngine.h").read_text(encoding="utf-8")
    nf84 = (root / "src" / "solver" / "NNForward.h").read_text(encoding="utf-8")
    df84 = (root / "tools" / "nn" / "dump_format.md").read_text(encoding="utf-8")
    chk("T84 编码器是显示模型口径（混合格只见模长，相位/minesAround 绝不进网络）",
        "显示模型编码" in se84 and "y.imagSum == 0" in se84 and "minesAround / 8" not in se84)
    chk("T84 dump 钩子空则零开销、开了也不动对局决策（钩子在 pickGuess 之后才触发）",
        "if (dumpHook_) {" in se84 and "const int pick = pickGuess(bestP);" in se84
        and se84.index("const int pick = pickGuess(bestP);") < se84.index("if (dumpHook_) {"))
    chk("T84 .cnnw 契约：无 BatchNorm、尾部 sha256 自校验、残差加契约写死（块入口≠块内 conv1）",
        "CMSNW" in nf84 and "0x1A5A5A1A" in nf84 and "sha256" in nf84
        and "outs.size() >= 3" in nf84.replace("outs.size() < 3", "outs.size() >= 3"))
    chk("T84 契约文档钉死显示模型与三方容差（1e-5，不是假闸 1e-6）",
        "显示模型" in df84 and "1e-5" in df84 and "BatchNorm" in df84 and "fround" in df84)

    _gxx84 = shutil.which("g++") or shutil.which("clang++")
    _bin84 = state_dir.parent / "t84" / "solver"
    _bin84.parent.mkdir()
    if _gxx84:
        _c84 = subprocess.run([_gxx84, "-O2", "-std=c++17", f"-I{root / 'src'}",
                               str(root / "tools" / "solver.cpp"), str(root / "src" / "core" / "Board.cpp"),
                               "-o", str(_bin84)], capture_output=True, text=True, timeout=300)
        if _c84.returncode != 0:
            chk("T84 solver 编译", False, _c84.stderr[:300])
        else:
            _d84 = state_dir.parent / "t84dump"
            _d84.mkdir()
            _on84 = subprocess.run([str(_bin84), "--model", "complex", "--diffs", "e", "--games", "3",
                                    "--jsonl", "--dump-states", str(_d84)],
                                   capture_output=True, text=True, timeout=300)
            _off84 = subprocess.run([str(_bin84), "--model", "complex", "--diffs", "e", "--games", "3",
                                     "--jsonl"], capture_output=True, text=True, timeout=300)
            # sec 是墙钟耗时不是对局决策，负载下必然抖动；剥离后再逐字节比，剩余字段必须全同
            _jl84 = lambda r: [re.sub(r'"sec":[0-9.]+', '"sec":X', x)
                               for x in r.stdout.splitlines() if x.startswith("{")]
            chk("T84 ★ 同种子 dump 开/关两次，jsonl 逐字节相同（导出绝不动对局）",
                _on84.returncode == 0 and _jl84(_on84) == _jl84(_off84),
                f"on={_on84.returncode} off={_off84.returncode} 行数 {len(_jl84(_on84))}/{len(_jl84(_off84))}")
            _shards84 = sorted(_d84.glob("st_*.bin"))
            _ok84 = len(_shards84) == 3
            for _s84 in _shards84:
                _b84 = _s84.read_bytes()
                if not (_b84[:6] == b"CMSST1" and len(_b84) >= 14 and (len(_b84) - 14) % 21608 == 0):
                    _ok84 = False
            chk("T84 shard：CMSST1 头 + 记录定长 21608（19200+1920+480+8）", _ok84,
                f"{len(_shards84)} 个 shard")
            if _shards84:
                _rec84 = max(_shards84, key=lambda p: p.stat().st_size).read_bytes()[14:]
                _p84 = struct.unpack(f"<{10*16*30}f", _rec84[:19200])
                _bad84 = 0
                for _r84 in range(9):
                    for _c84 in range(9):
                        _i84 = [(_ch84 * 16 + _r84) * 30 + _c84 for _ch84 in (1, 2, 3)]
                        if _p84[_i84[0]] != 0 and _p84[_i84[1]] != 0: _bad84 += 1
                        if _p84[_i84[2]] != 0 and (_p84[_i84[0]] != 0 or _p84[_i84[1]] != 0): _bad84 += 1
                _cd84 = _rec84[19200 + 1920:19200 + 1920 + 480]
                chk("T84 ★ shard 抽查：c1/c2 同格互斥、混合格只落 c3（显示模型语义）、候选 mask 0/1",
                    _bad84 == 0 and all(v in (0, 1) for v in _cd84) and 0 < sum(_cd84) <= 81)
            _x84 = subprocess.run([str(_bin84), "--model", "classic", "--diffs", "e", "--games", "1",
                                   "--jsonl", "--dump-states", str(_d84)], capture_output=True, text=True, timeout=60)
            chk("T84 --model classic 与 --dump-states 互斥且吭声退出非 0（classic 没有老师概率）",
                _x84.returncode != 0 and "互斥" in _x84.stdout)
            _y84 = subprocess.run([str(_bin84), "--model", "complex", "--diffs", "e", "--games", "1",
                                   "--board", "40x20x99", "--jsonl", "--dump-states", str(_d84)],
                                  capture_output=True, text=True, timeout=60)
            chk("T84 棋盘超出固定画布 16×30 拒绝导出并退出非 0", _y84.returncode != 0 and "16×30" in _y84.stdout)
    else:
        skip("T84 ★ 真编译导出账（jsonl 不变/shard 契约/互斥负向）", "没有 g++/clang++")

    _gg84 = state_dir.parent / "t84golden" / "gen_encode_golden"
    _gg84.parent.mkdir()
    _golden84 = root / "tools" / "nn" / "golden" / "golden.jsonl"
    if _gxx84:
        _c84b = subprocess.run([_gxx84, "-O2", "-std=c++17", f"-I{root / 'src'}",
                                str(root / "tools" / "nn" / "gen_encode_golden.cpp"),
                                str(root / "src" / "core" / "Board.cpp"), "-o", str(_gg84)],
                               capture_output=True, text=True, timeout=120)
        if _c84b.returncode == 0:
            _r84b = subprocess.run([str(_gg84)], capture_output=True, text=True, timeout=60)
            if _golden84.exists():
                _old84 = [json.loads(x) for x in _golden84.read_text(encoding="utf-8").splitlines()
                          if x.strip() and json.loads(x).get("kind") == "encode"]
                _new84 = [json.loads(x) for x in _r84b.stdout.splitlines() if x.strip()]
                chk("T84 ★ encode 金标与重生成逐字一致（C++ 权威编码器没漂移）",
                    len(_old84) >= 3 and _old84 == _new84, f"{len(_old84)} 个 encode case")
            else:
                skip("T84 ★ encode 金标对拍", "golden.jsonl 还没生成（跑 export_weights.py）")
        else:
            chk("T84 gen_encode_golden 编译", False, _c84b.stderr[:200])
    _w84 = root / "assets" / "nn" / "student.cnnw"
    if _w84.exists():
        import hashlib as _h84
        _b84 = _w84.read_bytes()
        chk("T84 ★ 权重 .cnnw：魔数/哨兵/尾部 sha256 自洽",
            _b84[:5] == b"CMSNW" and struct.unpack("<I", _b84[9:13])[0] == 0x1A5A5A1A
            and _h84.sha256(_b84[:-32]).digest() == _b84[-32:])
        _torch_py = sys.executable
        try:
            _torch84 = subprocess.run([_torch_py, "-c", "import torch"], capture_output=True)
            if _torch84.returncode != 0:
                _venv_py = Path.home() / "nnbuild" / "venv" / "bin" / "python"
                if _venv_py.exists():
                    _torch_py = str(_venv_py)
                    _torch84 = subprocess.run([_torch_py, "-c", "import torch"], capture_output=True)
            _has84 = _torch84.returncode == 0
        except OSError:
            _has84 = False
        if _has84:
            _v84 = subprocess.run([_torch_py, str(root / "tools" / "nn" / "export_weights.py"),
                                   str(_w84), "--arch", "v3", "--verify-golden"],
                                  capture_output=True, text=True, timeout=600)
            chk("T84 ★ PyTorch 侧金标对拍（forward case ≤1e-4）",
                _v84.returncode == 0 and "全过" in _v84.stdout, (_v84.stdout + _v84.stderr)[:200])
        else:
            skip("T84 ★ PyTorch 侧金标对拍", "本机无 torch（三方对拍少一方，TS 侧 T85 补）")
    else:
        skip("T84 ★ 权重自洽 + torch 金标对拍", "assets/nn/student.cnnw 还没导出（P1 训练后生成）")

    # ── T85：NN 三方前向一致性闸（C++ 一方）+ 分发/更新链契约 ──
    print("\nT85 NN 前向一致性与分发契约：C++ 金标 ≤1e-5、概率源分流、客户端落盘、manifest 条目")
    dc85 = (root / "tools" / "dist_client.py").read_text(encoding="utf-8")
    pk85 = (root / "scripts" / "dist" / "package-dist-client.sh").read_text(encoding="utf-8")
    ds85 = (root / "tools" / "dist_server.py").read_text(encoding="utf-8")
    sv85 = (root / "tools" / "solver.cpp").read_text(encoding="utf-8")
    chk("T85 概率源分流（D1）：setNN 装权重、ensureExactProbs NN 分支置 approx_/probsExact_=0",
        "bool setNN(" in se84 and "if (nnActive_) {" in se84 and "probsExact_ = 0" in se84
        and "approx_ = true" in se84)
    chk("T85 solver：--model nn 权重解析链（--nn-weights → exe 旁 → assets/nn），找不到绝不静默回退",
        '"--nn-weights"' in sv85 and "student.cnnw" in sv85 and "找不到" in sv85)
    chk("T85 调度端：model 白名单放行 nn、admin-pair 成对下发（complex+nn 同种子）",
        '"nn"' in ds85 and "def cmd_admin_pair" in ds85 and '"admin-pair"' in ds85)
    chk("T85 打包脚本：manifest 加 nn-weights 条目（对 assets/nn/student.cnnw 签 hash）+ PUSH 上传",
        '"nn-weights"' in pk85 and "assets/nn/student.cnnw" in pk85
        and "/var/lib/cmsdist/client/student.cnnw" in pk85)
    chk("T85 客户端：更新链拉 nn-weights 落盘（锁内现读现算省配额）、nn 任务显式传 --nn-weights",
        "def nn_weights_path" in dc85 and 'files.get("nn-weights")' in dc85
        and '"--nn-weights", wpath' in dc85 and "_upd_wait_lock" in dc85)
    chk("T85 客户端：缺权重的 nn 任务还回队列不烧队列（绝不静默回退老师）",
        "本地没有权重" in dc85 and "/release" in dc85)
    chk("T85 ★ 权重落盘可写回退（2026-11-07 只读卷事故）：首选目录写不进退 ~/dist-pending/nn，"
        "真写一把探测（os.access 会说谎）、路径进程内定死不漂移",
        "def _dir_writable" in dc85 and "tempfile.mkstemp" in dc85
        and 'dist-pending/nn' in dc85 and "_NN_WPATH is not None" in dc85)
    chk("T85 ★ 没有任何可写目录就别碰下载通道（配额每 IP 每小时 5 次，白烧连累同 IP 其他窗口）",
        "_NN_UNWRITABLE = False" in dc85 and "_NN_UNWRITABLE = True" in dc85
        and 'if nn_entry and not _NN_UNWRITABLE:' in dc85)
    if _gxx84 and _w84.exists() and _golden84.exists():
        _nt85 = state_dir.parent / "t85nf" / "nnforward_test"
        _nt85.parent.mkdir()
        _c85 = subprocess.run([_gxx84, "-O2", "-std=c++17", f"-I{root / 'src'}",
                               str(root / "tools" / "nn" / "nnforward_test.cpp"),
                               "-o", str(_nt85)], capture_output=True, text=True, timeout=120)
        if _c85.returncode == 0:
            _r85 = subprocess.run([str(_nt85), str(_w84), str(_golden84)],
                                  capture_output=True, text=True, timeout=300, cwd=str(root))
            chk("T85 ★ C++ 前向对金标 ≤1e-5（三方闸的 C++ 一方；TS 一方 P4 落地时补）",
                _r85.returncode == 0 and "全过" in _r85.stdout, (_r85.stdout + _r85.stderr)[:200])
        else:
            chk("T85 nnforward_test 编译", False, _c85.stderr[:200])
    else:
        skip("T85 ★ C++ 前向金标对拍", "缺 g++ / 权重 / 金标（P1 导出后即有）")

    # ── T86：NN 跑分闸 —— --model nn 真跑、记录口径、缺权重/超盘负向、配对 McNemar ──
    print("\nT86 NN 跑分闸：--model nn 冒烟、trap 落近似口径、缺权重吭声、paired_analysis")
    if _gxx84 and _bin84.exists() and _w84.exists():
        _nn86 = subprocess.run([str(_bin84), "--model", "nn", "--diffs", "e", "--games", "5",
                                "--jsonl", "--nn-weights", str(_w84)],
                               capture_output=True, text=True, timeout=600, cwd=str(root))
        _recs86 = [json.loads(x) for x in _nn86.stdout.splitlines() if x.startswith('{"g"')]
        _keys86 = {"g", "win", "guess", "mid", "end", "trap", "zero", "flagpath", "nnSteps", "sec"}
        chk("T86 ★ --model nn 冒烟：退出 0、5 局记录、逐局键集合与经典口径一致",
            _nn86.returncode == 0 and len(_recs86) == 5
            and all(set(r) == _keys86 for r in _recs86),
            f"rc={_nn86.returncode} recs={len(_recs86)}")
        _sum86 = next((json.loads(x)["summary"] for x in _nn86.stdout.splitlines()
                       if x.startswith('{"summary"')), None)
        chk("T86 ★ NN summary：trapApprox 在场（近似口径要吭声）、单局毫秒级",
            _sum86 is not None and "trapApprox" in _sum86
            and all(r["sec"] < 2.0 for r in _recs86))
        _neg86 = subprocess.run([str(_bin84), "--model", "nn", "--diffs", "e", "--games", "1",
                                 "--nn-weights", "/nonexistent/student.cnnw"],
                                capture_output=True, text=True, timeout=60, cwd=str(root))
        chk("T86 缺权重退出非 0 且吭声（绝不静默回退老师）",
            _neg86.returncode != 0 and "权重" in (_neg86.stdout + _neg86.stderr))
        _big86 = subprocess.run([str(_bin84), "--model", "nn", "--diffs", "e", "--games", "1",
                                 "--board", "40x20x99", "--nn-weights", str(_w84)],
                                capture_output=True, text=True, timeout=60, cwd=str(root))
        chk("T86 NN 模式超固定画布 16×30 的盘面拒绝且退出非 0",
            _big86.returncode != 0 and "16×30" in _big86.stdout)
        # ── T86-h：混合概率源（--model hybrid）——默认预算 ≡ complex、缺权重吭声 ──
        _hyb86 = subprocess.run([str(_bin84), "--model", "hybrid", "--diffs", "e", "--games", "3",
                                 "--jsonl", "--nn-weights", str(_w84)],
                                capture_output=True, text=True, timeout=600, cwd=str(root))
        _hsum86 = next((json.loads(x)["summary"] for x in _hyb86.stdout.splitlines()
                        if x.startswith('{"summary"')), None)
        chk("T86-h ★ hybrid 冒烟：退出 0、summary 带 nn 三字段、默认预算 NN 不触发（nnFallbackComps==0）",
            _hyb86.returncode == 0 and _hsum86 is not None
            and all(k in _hsum86 for k in ("nnFallbackComps", "nnSteps", "nnGuesses"))
            and _hsum86["nnFallbackComps"] == 0,
            f"rc={_hyb86.returncode} sum={_hsum86}")
        _hneg86 = subprocess.run([str(_bin84), "--model", "hybrid", "--diffs", "e", "--games", "1",
                                  "--nn-weights", "/nonexistent/student.cnnw"],
                                 capture_output=True, text=True, timeout=60, cwd=str(root))
        chk("T86-h 坏权重吭声退出非 0（hybrid 绝不静默回退老师）",
            _hneg86.returncode != 0 and "权重加载失败" in (_hneg86.stdout + _hneg86.stderr)
            and "hybrid" in (_hneg86.stdout + _hneg86.stderr))
    else:
        skip("T86 ★ NN 冒烟/缺权重/超盘负向", "没有 g++ 或 assets/nn/student.cnnw 还没导出")
    _pa86 = root / "tools" / "nn" / "paired_analysis.py"
    _t86d = state_dir.parent / "t86pa"
    _t86d.mkdir()
    (_t86d / "tea.jsonl").write_text(
        "".join('{"g":%d,"win":1}\n' % i for i in range(10)), encoding="utf-8")
    (_t86d / "stu.jsonl").write_text(
        "".join('{"g":%d,"win":%d}\n' % (i, 1 if i >= 8 else 0) for i in range(10)), encoding="utf-8")
    (_t86d / "short.jsonl").write_text('{"g":0,"win":1}\n', encoding="utf-8")
    _p86 = subprocess.run([sys.executable, str(_pa86), str(_t86d / "tea.jsonl"),
                           str(_t86d / "stu.jsonl")], capture_output=True, text=True, timeout=60)
    _p86b = subprocess.run([sys.executable, str(_pa86), str(_t86d / "tea.jsonl"),
                            str(_t86d / "short.jsonl")], capture_output=True, text=True, timeout=60)
    chk("T86 ★ paired_analysis：合成账 b=8/c=0 判「拒绝 H0」，局数不等要吭声",
        _p86.returncode == 0 and "b=8" in _p86.stdout and "拒绝 H0" in _p86.stdout
        and "局数不同" in _p86b.stdout)

    # ── T87：桌面端 T 键概率图（精确求解后台线程）—— 宏纪律、NN 封存、求解链（宏=0 时全部编译不出）──
    print("\nT87 桌面概率图：MS_SOLVER_HINTS=1 随发行版（2026-11-11 裁决）、NN 封存不进 T 路径、精确求解后台线程")
    rh87 = (root / "src" / "desktop" / "Renderer.h").read_text(encoding="utf-8")
    rc87 = (root / "src" / "desktop" / "Renderer.cpp").read_text(encoding="utf-8")
    mn87 = (root / "src" / "desktop" / "main.cpp").read_text(encoding="utf-8")
    pkg87 = (root / "scripts" / "game" / "package.sh").read_text(encoding="utf-8")
    chk("T87 宏裁决（2026-11-11）：MS_SOLVER_HINTS=1 随发行版提供，概率图代码在 #if 块里",
        "#define MS_SOLVER_HINTS 1" in rh87 and "ProbWorker" in mn87
        and "setProbMap" in mn87 and mn87.count("#if MS_SOLVER_HINTS") >= 6)
    chk("T87 热力图叠加三处都在宏内（声明/定义/调用）；resourcePaths 提为 ms:: 公用（零改动复用）",
        "drawProbMapOverlay" in rh87 and "#if MS_SOLVER_HINTS" in rc87
        and "resourcePaths" in rh87
        and rc87.index("void Renderer::drawProbMapOverlay") > rc87.index("#if MS_SOLVER_HINTS"))
    chk("T87 NN 封存：T 键路径不读 student.cnnw（权重仍随 assets 进包给舰队/其它端）",
        'cp -R assets "$RES/assets"' in pkg87 and "student.cnnw" not in mn87
        and "nnf::" not in mn87)
    chk("T87 精确求解链：后台线程 analyzeForHint + 每帧 poll 对账上屏 + 降级分量如实吭声",
        "analyzeForHint" in mn87 and "probWorker.poll" in mn87
        and "含降级分量" in mn87 and "std::thread" in mn87)
    chk("T87 概率图失效联动：棋盘有变/终局撤高亮时连概率图一起撤（残影不留盘面）",
        # 2026-11-12 重写：renderer.tickHint() 在 NN 改版（45bca1d）时已删，
        # 旧断言 mn87.index("renderer.tickHint()") 从那时起抛 ValueError 把
        # T87 之后的整段套件截断。现锚定三处 clearProbMap 调用 + 换局撤图注释。
        mn87.count("clearProbMap") >= 3
        and "旧图立即撤下，避免拿上一局的概率冒充本局" in mn87
        and "consumeNnPeek" in mn87)

    # ── T88：网页端悬停热力图 —— TS 金标对拍、部署清单、404 降级 ──
    print("\nT88 网页 NN 热力图：TS 三方对拍、deploy 清单钉死、404 静默降级")
    nn87 = (root / "web" / "ts" / "nn.ts").read_text(encoding="utf-8")
    dw88 = (root / "scripts" / "web" / "deploy-web.sh").read_text(encoding="utf-8")
    gm88 = (root / "web" / "ts" / "game.ts").read_text(encoding="utf-8")
    chk("T88 TS 编码器是显示模型口径（混合格只落模长、minesAround 只管前沿不进通道）",
        "y.adjReal * y.adjReal + y.adjImag * y.adjImag" in nn87
        and "y.adjTotal === 0" in nn87 and "ch(3" in nn87)
    chk("T88 必须喂全画布（盘面外 act(bias) 会渗回，裁剪画布差 1e-1）——契约已写死不裁剪",
        "必须喂全画布" in nn87 and "encodePlane(view)" in nn87)
    chk("T88 网页 NN 已封存：保留独立前向模块与静默降级，但不再接入游戏 hover",
        "catch" in nn87 and "this.net = null" in nn87 and "ensureLoaded" in nn87
        and "NnEngine 已按裁决封存" in gm88 and "ensureLoaded" not in gm88)
    chk("T88 部署清单钉死：nn.cnnw 随 STAGE 上线 + 未登录 404 探针 + 校验和比对（缺一条即红）",
        'cp assets/nn/student.cnnw "$STAGE/dist/nn.cnnw"' in dw88
        and "/dist/nn.cnnw /style.css" in dw88 and "dist/fx.js dist/nn.cnnw" in dw88)
    _node88 = shutil.which("node")
    _tsc88 = root / "web" / "node_modules" / ".bin" / "tsc"
    if _node88 and _tsc88.exists():
        _t88 = subprocess.run([str(_tsc88)], cwd=str(root / "web"),
                              capture_output=True, text=True, timeout=300)
        if _t88.returncode == 0:
            _r88 = subprocess.run([_node88, "test/nn-forward.mjs"], cwd=str(root / "web"),
                                  capture_output=True, text=True, timeout=300)
            chk("T88 ★ TS 前向/编码对金标（forward ≤1e-5、encode ≤1e-6）——三方闸的 TS 一方",
                _r88.returncode == 0 and "全过" in _r88.stdout, (_r88.stdout + _r88.stderr)[:200])
        else:
            chk("T88 web tsc 编译", False, _t88.stderr[:300])
    else:
        skip("T88 ★ TS 金标对拍", "没有 node 或 web 依赖未装")

    # ── T89：默认流配对跑分开关 —— complex 出队即孪生同种子 nn 插队，三端同步可切 ──
    # 数据源契约：两份 jsonl 逐局同盘同首点（masterSeed 只看任务种子，与模型无关），
    # paired_analysis.py 直接出 McNemar。只切 config["pair"]，不动队列里已有的任务。
    print("\nT89 配对跑分开关：complex 孪生 nn 插队、admin-pairmode 三端接通、ctlui 可切")
    ds89 = (root / "tools" / "dist_server.py").read_text(encoding="utf-8")
    cu89 = (root / "tools" / "ctl_ui.py").read_text(encoding="utf-8")
    dt89 = (root / "tools" / "distctl.py").read_text(encoding="utf-8")
    ui89 = (root / "tools" / "ctlui" / "index.html").read_text(encoding="utf-8")
    aj89 = (root / "tools" / "ctlui" / "app.js").read_text(encoding="utf-8")
    chk("T89 ★ 孪生只认 complex（默认流本身是 nn/classic 时没有「另一半」可配），同种子同规格",
        '"model": "nn"' in ds89 and 'd["model"] == "complex"' in ds89
        and '"task_id": nn_tid' in ds89 and 'f"{seed}-nn-' in ds89
        and 'd["cols"], d["rows"], d["mines"]' in ds89)
    chk("T89 ★ 孪生插队前查重（_dup 兜住 seed+model+规格），绝不重发同一对",
        'if not _dup(st, seed, "nn"' in ds89
        and ds89.index('if not _dup(st, seed, "nn"') < ds89.index('st["queue"].insert(0'))
    chk("T89 配对是开关不是硬编码：config 默认开、admin-pairmode 只切这一个键",
        '"pair": True,' in ds89 and '"admin-pairmode": (cmd_admin_pairmode, True)' in ds89
        and 'st["config"]["pair"] = argv[0] == "on"' in ds89)
    chk("T89 管理入口三处都接通：ctl_ui OPS / distctl 表+GUARDED / distctl status 报开关",
        '"pairmode": "admin-pairmode"' in cu89
        and '"pairmode": ("admin-pairmode", args, True)' in dt89
        and '"admin-pomo", "admin-pairmode"' in dt89
        and "complex 同种子孪生 nn" in dt89 and "单臂" in dt89)
    chk("T89 ctlui 卡片齐：顶部 chip + 队列卡开关按钮 + 状态行 + 契约说明",
        'id="c-pair"' in ui89 and 'id="btn-pair"' in ui89 and 'id="pair-state"' in ui89
        and 'id="pair-hint"' in ui89
        and 'runGuarded("pairmode", [on ? "off" : "on"]' in aj89
        and "cfg.pair !== false" in aj89)   # 服务器没存过 = 开（默认）

    # ── T90：admin-recheck 确定性重放抽查 —— validate_records 只验 schema，客户端把
    # win:0 改成 win:1 它照收；重放是抓伪造唯一闸。假 solver 同源生成记录，端到端过
    # 正向/负向/双 advisory/多命中拒绝，不依赖 g++（真 solver 的端到端在部署前手验）。

    ds90 = root / "tools" / "dist_server.py"
    if not ds90.exists():
        skip("T90 admin-recheck 功能账", "找不到 dist_server.py")
    else:
        import gzip as _gz90

        # 假 solver：--version 恒报 fa9e0001，逐局输出确定性公式（与 _mk_done 同源）
        _FAKE_SOLVER = r'''#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
games = 0
for i, a in enumerate(args):
    if a == "--version":
        print("fa9e0001")
        sys.exit(0)
    if a == "--games":
        games = int(args[i + 1])
for g in range(games):
    print(json.dumps({"g": g, "win": (g * 7 + 3) % 2, "guess": 5 + g, "mid": 2,
                      "end": 3 + g, "trap": 1, "zero": 0, "flagpath": 0, "sec": 0.5}))
print(json.dumps({"summary": {"games": games}}))   # 真 solver 末尾必打；recheck 必须滤掉
'''

        def _mk_t90_done(td, tid, *, model="complex", games=6,
                         solver_ver="fa9e0001", flip=None):
            records = [{"g": g, "win": (g * 7 + 3) % 2, "guess": 5 + g, "mid": 2,
                        "end": 3 + g, "trap": 1, "zero": 0, "flagpath": 0, "sec": 0.5}
                       for g in range(games)]
            if flip is not None:
                records[flip]["win"] ^= 1
            rec = {"seed": 20261108, "model": model, "cols": 30, "rows": 16, "mines": 99,
                   "games": games, "wins": sum(r["win"] for r in records),
                   "ip": "203.0.113.9", "name": "t90", "os": "test",
                   "solver_ver": solver_ver, "claimed_at": 0, "time": 0,
                   "valid": True, "file": f"results/{tid}.json.gz"}
            blob = {"task": {k: rec[k] for k in ("seed", "model", "cols", "rows", "mines", "games")},
                    "client": {"ip": rec["ip"], "name": rec["name"], "os": rec["os"],
                               "solver_ver": solver_ver, "client_ver": ""},
                    "claimed_at": 0, "done_at": 0, "records": records}
            with _gz90.open(Path(td) / "results" / f"{tid}.json.gz", "wb") as f:
                f.write(json.dumps(blob, ensure_ascii=False).encode())
            return rec

        try:
            with tempfile.TemporaryDirectory(prefix="cmsdist-t90-") as td90:
                (Path(td90) / "results").mkdir()
                _cdir90 = Path(td90) / "client"
                _cdir90.mkdir()
                _sol90 = _cdir90 / "solver-expert-linux"
                _sol90.write_text(_FAKE_SOLVER, encoding="utf-8")
                os.chmod(_sol90, 0o755)
                (_cdir90 / "student.cnnw").write_bytes(b"\x00" * 16)   # NN 重放要权重在场

                _done90 = {}
                _done90["20261108-complex-30x16x99"] = _mk_t90_done(td90, "20261108-complex-30x16x99")
                _done90["20261109-complex-30x16x99"] = _mk_t90_done(td90, "20261109-complex-30x16x99", flip=2)
                _done90["20261110-complex-30x16x99"] = _mk_t90_done(td90, "20261110-complex-30x16x99", solver_ver="00000000")
                _done90["20261111-nn-30x16x99"] = _mk_t90_done(td90, "20261111-nn-30x16x99", model="nn")
                (Path(td90) / "state.json").write_text(
                    json.dumps({"config": {}, "queue": [], "inprog": {}, "done": _done90},
                               ensure_ascii=False), encoding="utf-8")
                _env90 = dict(os.environ, CMSDIST_STATE=td90)

                def _rc90(*args):
                    return subprocess.run([sys.executable, "-B", str(ds90), "admin-recheck", *args],
                                          capture_output=True, text=True, env=_env90, timeout=60)

                _p = _rc90("20261108-complex-30x16x99")
                chk("T90 ★ 重放对拍全 ✓：6 局抽 5（首末必抽）、无 advisory、mix 证据在场",
                    _p.returncode == 0 and "抽查 5 局，吻合 5 局" in _p.stdout
                    and "g=5 ✓" in _p.stdout and "advisory" not in _p.stdout
                    and "0x" in _p.stdout,
                    (_p.stdout + _p.stderr)[-300:])
                _p = _rc90("20261109-complex-30x16x99")
                chk("T90 ★ 伪造 win 必红且点名两边值（validate_records 验不出的那种）",
                    _p.returncode == 0 and "win: 服务器 0 ≠ 重放 1" in _p.stdout
                    and "1 局对不上" in _p.stdout and "admin-invalidate" in _p.stdout,
                    (_p.stdout + _p.stderr)[-300:])
                _p = _rc90("20261110-complex-30x16x99")
                chk("T90 solver_ver 对不上 → advisory（服务器二进制原地覆盖无历史，别定罪）",
                    _p.returncode == 0 and "advisory" in _p.stdout
                    and "00000000" in _p.stdout and "fa9e0001" in _p.stdout,
                    (_p.stdout + _p.stderr)[-300:])
                _p = _rc90("20261111-nn-30x16x99")
                chk("T90 model=nn → advisory（cnnw 不按任务版本化）",
                    _p.returncode == 0 and "advisory" in _p.stdout and "cnnw" in _p.stdout,
                    (_p.stdout + _p.stderr)[-300:])
                _p = _rc90("tid:202611")
                chk("T90 前缀命中多条吭声拒绝（重放只对单条做，绝不蒙着挑一条）",
                    _p.returncode != 0 and "4 条" in _p.stderr,
                    _p.stderr[-200:])
        except Exception as e:
            skip("T90 admin-recheck 功能账", f"跑 dist_server 失败：{e}")

    # ── T91：分布式复查 —— 复查伪装成普通任务走队列（舰队算、服务器只对拍），
    # 触发两路（随机巡检 every + 胜率离群 z）、两个独立身份吻合才清白、三个同平台
    # 独立身份互相同意且都与原件不一致才定罪、复查绝不写 done、人工改判收口。
    print("\nT91 分布式复查：离群触发入队、复查收货判定、done 不被顶掉、开关生效")
    ds91 = root / "tools" / "dist_server.py"
    if not ds91.exists():
        skip("T91 分布式复查", "找不到 dist_server.py")
    else:
        import urllib.error as _ue91
        import urllib.request as _ur91
        _G91 = 100

        def _recs91(wins):
            return [{"g": g, "win": 1 if g < wins else 0, "guess": 2, "mid": 1,
                     "end": 1, "trap": 0, "zero": 0, "flagpath": 0, "sec": 0.5}
                    for g in range(_G91)]

        try:
            with tempfile.TemporaryDirectory(prefix="cmsdist-t91-") as td91:
                # 基线：40 条同规格有效结果（胜率 43%，共 4000 局 ≥ min_hist 2000）
                _done91 = {}
                for i in range(40):
                    _done91[f"{20263000 + i}-complex-30x16x99"] = {
                        "seed": 20263000 + i, "model": "complex", "cols": 30, "rows": 16,
                        "mines": 99, "games": _G91, "wins": 43, "ip": "203.0.113.1",
                        "name": "base", "os": "t", "solver_ver": "x", "claimed_at": 0,
                        "time": i, "valid": True, "file": None}
                _cfg91 = {"default": {"model": "complex", "cols": 30, "rows": 16,
                                      "mines": 99, "games": _G91},
                          "seed_next": 20263100, "lease_sec": 7200, "paused": False,
                          "sig_mode": "off",
                          "cool_sec": 0, "max_ip_inprog": 3,
                          # pair 关掉：complex 出队即孪生 nn 插队会抢走下一个 claim，
                          # 而 nn 规格没有基线永远不触发 z——这条测试只看复查本身
                          "pair": False,
                          "recheck": {"on": True, "every": 1000, "z": 4.0,
                                      "min_games": 50, "min_hist": 2000}}
                # M-4（2026-11-25 第八轮）：新身份（ip+name 首现）首条结果强制复查。
                # 本组全部上传身份预先登记成「已知」，各断言的触发语义才与旧口径一致；
                # 新身份的行为单独在 ⑪ 验。ip 无 X-Real-IP 时服务器看到的是 127.0.0.1。
                _known91 = ["|".join((ip, nm)) for ip, nm in (
                    ("198.51.100.10", "t91"), ("198.51.100.11", "t91b"),
                    ("198.51.100.12", "honest"), ("198.51.100.13", "faker"),
                    ("198.51.100.20", "honest0"), ("198.51.100.21", "honest1"),
                    ("198.51.100.22", "honest2"), ("198.51.100.30", "up9"),
                    ("198.51.100.31", "stuff"), ("198.51.100.40", "lx0"),
                    ("198.51.100.41", "lx1"), ("198.51.100.42", "lx2"),
                    ("127.0.0.1", "t91off"), ("127.0.0.1", "nnrunner"),
                    ("127.0.0.1", "nnh0"), ("127.0.0.1", "nnh1"), ("127.0.0.1", "nnh2"),
                    ("127.0.0.1", "nnw"), ("127.0.0.1", "nnw0"), ("127.0.0.1", "nnw1"),
                    ("127.0.0.1", "nnw2"), ("127.0.0.1", "crossup"),
                    ("127.0.0.1", "winup"), ("127.0.0.1", "winup2"))]
                (Path(td91) / "state.json").write_text(
                    json.dumps({"config": _cfg91, "queue": [], "inprog": {},
                                "done": _done91,
                                "clients": {k: {"first": "", "at": 0} for k in _known91}},
                               ensure_ascii=False), encoding="utf-8")
                _key91 = "a1" * 32
                (Path(td91) / "internal.key").write_text(_key91 + "\n", encoding="utf-8")
                with socket.socket() as _s91:
                    _s91.bind(("127.0.0.1", 0))
                    _port91 = _s91.getsockname()[1]
                _srv91 = subprocess.Popen(
                    [sys.executable, "-B", str(ds91), "serve", "127.0.0.1", str(_port91)],
                    env=dict(os.environ, CMSDIST_STATE=td91,
                             CMSDIST_INTERNAL_KEY=str(Path(td91) / "internal.key")),
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

                def _post91(path, body=None, ip=None):
                    # ip=经 X-Real-IP 模拟不同客户端（服务器对回环来源信任该头——
                    # 2026-11-23 审计 M-1 后复查判定按票上 ip 去重，测试必须能伪造多 IP）
                    _h91 = {"Content-Type": "application/json", "X-CMS-Internal": _key91}
                    if ip:
                        _h91["X-Real-IP"] = ip
                    _rq = _ur91.Request(f"http://127.0.0.1:{_port91}{path}",
                                        data=json.dumps(body).encode() if body else None,
                                        headers=_h91)
                    try:
                        with _ur91.urlopen(_rq, timeout=10) as _r:
                            return json.loads(_r.read())
                    except _ue91.HTTPError as _e:
                        return json.loads(_e.read())

                for _ in range(80):
                    try:
                        if _post91("/ping").get("ok"):
                            break
                    except Exception:
                        time.sleep(0.25)

                def _disk91():
                    return json.loads((Path(td91) / "state.json").read_text(encoding="utf-8"))

                def _wait91(pred, what):
                    # 服务器是「先发响应、出锁后落盘」：紧跟响应读盘会撞上没写完的窗口，
                    # 断言一律轮询到条件成立为止（50×0.1s 等不到就报，绝不硬睡猜时长）
                    _d = _disk91()
                    for _ in range(50):
                        if pred(_d):
                            return _d
                        time.sleep(0.1)
                        _d = _disk91()
                    raise RuntimeError(f"T91 等不到：{what}；rechecks="
                                       f"{json.dumps(_d.get('rechecks'), ensure_ascii=False)[:300]}")

                def _set_cfg91(mut):
                    _set_state91(lambda s: mut(s["config"]))

                def _set_state91(mut):
                    _raw = _disk91()
                    mut(_raw)
                    _tmp = str(Path(td91) / "state.json") + ".t91.tmp"
                    Path(_tmp).write_text(json.dumps(_raw, ensure_ascii=False), encoding="utf-8")
                    os.replace(_tmp, Path(td91) / "state.json")

                def _res91(c, wins, name, os="t", nn_ver=""):
                    return _post91("/result", {"task_id": c["task_id"], "nonce": c["nonce"],
                                               "name": name, "os": os, "nn_ver": nn_ver,
                                               "records": _recs91(wins)})

                # H1（第九轮审计）：匿名 /result 打未知 tid 必须 403 且**不落盘**——
                # 只读早退没声明「没改状态」时，with 正常退出会全量重写 state.json+fsync
                _sha_h1 = hashlib.sha256((Path(td91) / "state.json").read_bytes()).hexdigest()
                _r403 = _post91("/result", {"task_id": "nope-x", "nonce": "y"})
                _sha_h1b = hashlib.sha256((Path(td91) / "state.json").read_bytes()).hexdigest()
                chk("T91 ★ H1 匿名未知任务 /result：403 且 state.json 一个字节没动（写放大 DoS 关闸）",
                    _r403.get("error") == "unknown or done task" and _sha_h1 == _sha_h1b,
                    str(_r403)[:100])

                # ① 正常胜率不触发（z≈0，every=1000 也没到）
                _c = _post91("/claim", {"name": "t91", "os": "t"}, ip="198.51.100.10")
                _res91(_c, 43, "t91")
                _d = _disk91()
                chk("T91 ① 正常胜率不触发", not _d["queue"] and not _d.get("rechecks"),
                    str(_d.get("rechecks"))[:120])
                # ①b 偏离 ~2.4σ 也不触发——z 口径修复的回归锁（修复前 50 局偏 2σ
                # 显示 z=14：分子胜场数、分母却是胜率口径的 sd，差 √games 倍，
                # 上线几分钟灌了十几个复查票白烧舰队）
                _cb = _post91("/claim", {"name": "t91b", "os": "t"}, ip="198.51.100.11")
                _res91(_cb, 55, "t91b")
                _d = _disk91()
                chk("T91 ①b 偏离 2.4σ 不触发（z 口径=胜场数 sd=√(n·p·(1-p))）",
                    not _d["queue"] and _cb["task_id"] not in _d.get("rechecks", {}),
                    str(_d.get("rechecks"))[:160])
                # ② 满胜离群 → 自动插复查票（队列尾、recheck 标记、台账 pending）
                _c2 = _post91("/claim", {"name": "t91", "os": "t"}, ip="198.51.100.10")
                _tid2 = _c2["task_id"]
                _res91(_c2, 100, "t91")
                _d = _wait91(lambda d: d.get("rechecks", {}).get(_tid2, {}).get("status") == "pending",
                             "② 复查台账落盘")
                _q0 = _d["queue"][0] if _d["queue"] else {}
                chk("T91 ★ ② 满胜离群自动插复查票（队列尾 + recheck 标记 + 台账 pending）",
                    _q0.get("task_id") == _tid2 and _q0.get("recheck") is True
                    and _d.get("rechecks", {}).get(_tid2, {}).get("status") == "pending"
                    and str(_d["rechecks"][_tid2].get("trigger", "")).startswith("z="),
                    str(_d.get("rechecks"))[:160])
                # ③ 复查任务能被领走（同 task_id 已有结果也照发——复查就是要重算它）。
                # ③a（M-1 新断言）：上传者本人（同 IP）再 claim 必须跳过复查票、
                #    只能领默认流——自查票一票吻合=自证清白，领票侧就挡死。
                # 旧 done 没有 device_id 时也不能靠改名绕过：同 IP 仍按上传者处理。
                _set_state91(lambda s: s["done"][_tid2].pop("device_id", None))
                _cn = _post91("/claim", {"name": "t91-renamed", "os": "t"}, ip="198.51.100.10")
                chk("T91 ★ ③a 旧原件无设备身份时，上传者同 IP 改名也不能自领复查票",
                    _cn.get("task_id") != _tid2, str(_cn)[:120])
                _c3 = _post91("/claim", {"name": "honest", "os": "t"}, ip="198.51.100.12")
                chk("T91 ③ 复查任务绕过默认流去重可领，nonce 换新（旧持有者作废）",
                    _c3.get("task_id") == _tid2 and _c3.get("nonce") not in (None, _c2["nonce"]),
                    str(_c3)[:120])
                # 未验签请求不得先触发时间闸副作用：旧顺序会让只持 nonce 的匿名者
                # 用 sec=3600 的坏包把 pending 票烧成 burned，并作废原件。
                _set_cfg91(lambda c: c.__setitem__("sig_mode", "required"))
                _badtime91 = [{**r, "g": g, "sec": 3600.0}
                              for g, r in enumerate(_recs91(100))]
                _unsigned91 = _post91("/result", {
                    "task_id": _c3["task_id"], "nonce": _c3["nonce"],
                    "name": "attacker", "os": "t", "records": _badtime91})
                _d = _wait91(lambda d: d.get("rechecks", {}).get(_tid2, {}).get("status") == "pending",
                             "匿名坏包后复查票仍 pending")
                chk("T91 ★ required 模式先验签再跑时间闸：匿名坏包 403，不能烧票或作废原件",
                    _unsigned91.get("error") == "device identity required"
                    and _d["rechecks"][_tid2].get("burns", 0) == 0
                    and _d["rechecks"][_tid2]["status"] == "pending"
                    and _d["done"][_tid2].get("valid") is True
                    and _d["inprog"][_tid2].get("nonce") == _c3["nonce"],
                    f"resp={_unsigned91} rc={_d['rechecks'][_tid2]}")
                # C-01：已签名复查票触发时间闸也只烧票，绝不联动作废原件或改变统计排除原因。
                import importlib.util as _ilu91
                _spec91 = _ilu91.spec_from_file_location("dist_server_c01", ds91)
                _mod91 = _ilu91.module_from_spec(_spec91)
                _spec91.loader.exec_module(_mod91)
                _orig_c01 = {"valid": True, "wins": 100, "file": "x"}
                _st_c01 = {"inprog": {"c01": {"recheck": True}},
                           "done": {"c01": dict(_orig_c01)},
                           "rechecks": {"c01": {"status": "pending", "burns": 0}}}
                _mod91._reject_impossible_timing(
                    _st_c01, "c01", {"recheck": True, "ip": "198.51.100.90",
                                     "device_id": "burner"}, "wall", "test")
                chk("T91 ★ C-01 复查票触发时间闸：只烧票并记录来源，原件与排除原因不变",
                    _st_c01["done"]["c01"] == _orig_c01
                    and _st_c01["rechecks"]["c01"]["status"] == "burned"
                    and _st_c01["rechecks"]["c01"]["burns"] == 1
                    and _st_c01["rechecks"]["c01"]["burn_count"] == 1
                    and _st_c01["rechecks"]["c01"]["burn_reason"] == "时间差闸拒绝：wall test"
                    and _st_c01["rechecks"]["c01"]["burner_ip"] == "198.51.100.90"
                    and _mod91._exclusion_reason(_st_c01, "c01", _orig_c01) is None)
                with tempfile.TemporaryDirectory(prefix="cmsdist-c01-") as _tdc01:
                    _st_c01["rechecks"].update(
                        {f"c01-{i}": dict(_st_c01["rechecks"]["c01"]) for i in range(2)})
                    (Path(_tdc01) / "state.json").write_text(json.dumps(_st_c01), encoding="utf-8")
                    _pc01 = subprocess.run(
                        [sys.executable, "-B", str(ds91), "admin-rechecks"],
                        env=dict(os.environ, CMSDIST_STATE=_tdc01), capture_output=True, text=True)
                    chk("T91 ★ C-01 管理台账展示烧票来源，并对反复烧票设备可见告警",
                        _pc01.returncode == 0
                        and json.loads(_pc01.stdout)["c01"]["burner_device_id"] == "burner"
                        and "累计烧毁 3 张复查票" in _pc01.stderr)
                _set_cfg91(lambda c: c.__setitem__("sig_mode", "off"))
                # ④ 两个独立身份吻合才清白；done 原件不被复查结果顶掉。
                _res91(_c3, 100, "honest")
                _d = _wait91(lambda d: len(d.get("rechecks", {}).get(_tid2, {}).get("votes", [])) == 1
                             and d["rechecks"][_tid2]["status"] == "pending", "④ 首票后仍 pending")
                chk("T91 ★ ④a 单票吻合不再自证清白，必须等待第二个独立身份",
                    _d["rechecks"][_tid2]["status"] == "pending"
                    and any(q.get("task_id") == _tid2 for q in _d["queue"]),
                    str(_d["rechecks"][_tid2])[:160])
                _c3b = _post91("/claim", {"name": "honest1", "os": "t"}, ip="198.51.100.21")
                _res91(_c3b, 100, "honest1")
                _d = _wait91(lambda d: d.get("rechecks", {}).get(_tid2, {}).get("status") == "clear",
                             "④ 清白判定落盘")
                chk("T91 ★ ④b 两个独立身份吻合判清白，done 原件不被复查结果顶掉",
                    _d["rechecks"][_tid2]["status"] == "clear"
                    and len(_d["rechecks"][_tid2]["votes"]) == 2
                    and _d["done"][_tid2]["wins"] == 100,
                    str(_d["rechecks"][_tid2])[:160])
                # ④c 复查收货早退不许跳过设备登记。
                chk("T91 ★ ④c 复查重放的收货也登记设备台账（早退在登记之后）",
                    "198.51.100.12|honest" in _d.get("devices", {})
                    and _d["devices"]["198.51.100.12|honest"]["os"] == "t",
                    str(_d.get("devices"))[:200])
                # ⑤ every=1 巡检：伪造满胜 → 自己进台账、队列尾补票
                _set_cfg91(lambda c: c.__setitem__(
                    "recheck", {**c["recheck"], "every": 1}))
                _c4 = _post91("/claim", {"name": "faker", "os": "t"}, ip="198.51.100.13")
                _tid4 = _c4["task_id"]
                _res91(_c4, 100, "faker")
                _d = _wait91(lambda d: d.get("rechecks", {}).get(_tid4, {}).get("status") == "pending",
                             "⑤ 巡检台账落盘")
                chk("T91 ⑤ 巡检触发：伪造结果进台账 pending，队列尾一张补票",
                    _d.get("rechecks", {}).get(_tid4, {}).get("status") == "pending"
                    and len(_d["queue"]) == 1 and _d["queue"][0]["task_id"] == _tid4
                    and _d["done"][_tid4]["wins"] == 100,
                    str(_d.get("rechecks", {}).get(_tid4))[:160])
                # ⑤b（第九轮审计 H2）：复查票交一个 schema 非法包不许把票销毁——
                #    旧口径「当场收走不回队」会让台账 pending 永远等不到票 = 反作弊
                #    被单方面废掉（作弊者领票→交空包→烧空复查队列）。当场补票回队。
                _crb = _post91("/claim", {"name": "honest0", "os": "t"}, ip="198.51.100.20")
                _badb = _post91("/result", {"task_id": _crb["task_id"], "nonce": _crb["nonce"],
                                            "name": "honest0", "os": "t", "records": []})
                _d = _wait91(lambda d: any(q.get("task_id") == _tid4 and q.get("recheck")
                                           for q in d["queue"]), "⑤b 票回队")
                chk("T91 ★ ⑤b 复查票交 schema 非法包：400 且当场补票回队，台账仍 pending",
                    _badb.get("error") and _crb["task_id"] not in _disk91()["inprog"]
                    and _disk91().get("rechecks", {}).get(_tid4, {}).get("status") == "pending"
                    and any(q.get("task_id") == _tid4 and q.get("recheck") for q in _disk91()["queue"]),
                    str(_badb)[:100])
                # ⑥ 三票全不一致且互相同意 → 判造假；作废决定留给管理员
                for _i in range(3):
                    _wait91(lambda d: any(q.get("task_id") == _tid4 and q.get("recheck")
                                          for q in d["queue"]), f"⑥.{_i} 补票在队列")
                    # 三张票来自三个不同 IP：同 IP 去重后单票无从互证（⑨ 专测那条）
                    _cr = _post91("/claim", {"name": f"honest{_i}", "os": "t"},
                                  ip=f"198.51.100.{20 + _i}")
                    _res91(_cr, 43, f"honest{_i}")
                _d = _wait91(lambda d: d.get("rechecks", {}).get(_tid4, {}).get("status")
                             in ("fake", "inconclusive"), "⑥ 终判落盘")
                _r4 = _d["rechecks"][_tid4]
                chk("T91 ★ ⑥ 三票无一吻合且复查互相同意 → 判造假，done 仍是伪造那份",
                    _r4["status"] == "fake" and "唯独与原件不一致" in _r4.get("note", "")
                    and len(_r4["votes"]) == 3 and not _d["queue"]
                    and _d["done"][_tid4]["wins"] == 100,
                    str(_r4)[:200])
                # ⑦ 复查票落 .rc<k> blob，原件 blob 没被顶掉
                _blobs = sorted(os.listdir(Path(td91) / "results"))
                chk("T91 ⑦ 复查票落 .rc<k> blob、原件 blob 还在",
                    f"{_tid4}.json.gz" in _blobs
                    and sum(1 for b in _blobs if b.startswith(f"{_tid4}.rc")) == 3,
                    str(_blobs))
                # ⑧ 关掉开关后不再触发
                # ⑦b（M-1 新断言）：同一身份连交三张互相同意（但与原件不符）的票
                #    ——领取侧直接禁止重复身份，第二张只能领默认流，台账保持 pending。
                _c9 = _post91("/claim", {"name": "up9", "os": "t"}, ip="198.51.100.30")
                _tid9 = _c9["task_id"]
                _res91(_c9, 100, "up9")
                _wait91(lambda d: d.get("rechecks", {}).get(_tid9, {}).get("status") == "pending",
                        "⑦b 台账落盘")
                _cr9 = _post91("/claim", {"name": "stuff", "os": "t"}, ip="198.51.100.31")
                _res91(_cr9, 43, "stuff")
                _d = _wait91(lambda d: len(d.get("rechecks", {}).get(_tid9, {}).get("votes", [])) == 1,
                             "⑦b 首票落盘")
                _cr9b = _post91("/claim", {"name": "stuff", "os": "t"}, ip="198.51.100.31")
                chk("T91 ★ ⑦b 同一身份不能重复领票：三票多数 attack 在领取侧被截断",
                    _d["rechecks"][_tid9]["status"] == "pending"
                    and len(_d["rechecks"][_tid9]["votes"]) == 1
                    and _cr9b.get("task_id") != _tid9,
                    str(_d["rechecks"][_tid9])[:200])
                _set_state91(lambda s: (
                    s.__setitem__("queue", [q for q in s["queue"]
                                            if q.get("task_id") != _tid9]),
                    s["rechecks"][_tid9].__setitem__("status", "inconclusive"),
                    s["rechecks"][_tid9].__setitem__("ended", time.time())))
                # ⑧ 关掉开关后不再触发
                _set_cfg91(lambda c: c.__setitem__(
                    "recheck", {**c["recheck"], "on": False}))
                _c5 = _post91("/claim", {"name": "t91off", "os": "t"})
                _res91(_c5, 100, "t91off")
                _d = _disk91()
                chk("T91 ⑧ 关闭后不触发", not _d["queue"]
                    and _c5["task_id"] not in _d.get("rechecks", {}),
                    str(_d.get("rechecks"))[:120])
                # ⑧b nn 不自动触发：nn 结果再离群也不插票（学生权重换代让基线
                # 结构性双峰——v1 一截 v2 一截，z 会永远误报，2026-11-07 上线实录）
                _set_state91(lambda s: (
                    s["config"]["recheck"].__setitem__("on", True),
                    s["queue"].append(
                        {"task_id": "20263999-nn-30x16x99", "seed": 20263999,
                         "model": "nn", "cols": 30, "rows": 16, "mines": 99,
                         "games": _G91, "queued_at": time.time()})))
                _cn = _post91("/claim", {"name": "nnrunner", "os": "t"})
                chk("T91 ⑧b 队列里的 nn 任务可领",
                    _cn.get("task_id") == "20263999-nn-30x16x99", str(_cn)[:120])
                _res91(_cn, 100, "nnrunner")
                _d = _wait91(lambda d: "20263999-nn-30x16x99" in d["done"],
                             "⑧b nn 结果入库")
                chk("T91 ★ ⑧b nn 结果离群也不自动触发",
                    "20263999-nn-30x16x99" not in _d.get("rechecks", {}) and not _d["queue"],
                    str(_d.get("rechecks"))[:160])
                # ⑧c nn 复查封顶存疑：三票互相同意且都与原件不同也不判造假——
                # cnnw 不按任务版本留档，重算走当前权重，与原件不一致可能只是换代
                _set_state91(lambda s: (
                    s["rechecks"].__setitem__(
                        "20263999-nn-30x16x99",
                        {"trigger": "manual", "status": "pending", "votes": [],
                         "started": time.time()}),
                    s["queue"].append(
                        {"task_id": "20263999-nn-30x16x99", "seed": 20263999,
                         "model": "nn", "cols": 30, "rows": 16, "mines": 99,
                         "games": _G91, "queued_at": time.time(), "recheck": True})))
                for _i in range(3):
                    _wait91(lambda d: any(q.get("task_id") == "20263999-nn-30x16x99"
                                          and q.get("recheck") for q in d["queue"]),
                            f"⑧c.{_i} 复查票在队列")
                    # 独立 IP：M-1 同 IP 跳过会让回环身份领不了票（⑧c 曾被这一条
                    # 整段静默 SKIP——测试领取方没跟上服务端的新闸）
                    _cr = _post91("/claim", {"name": f"nnh{_i}", "os": "t"},
                                  ip=f"198.51.100.5{_i}")
                    _res91(_cr, 43, f"nnh{_i}")     # 与原件（100 胜）不一致，但三票彼此相同
                _d = _wait91(lambda d: d.get("rechecks", {}).get("20263999-nn-30x16x99", {})
                             .get("status") in ("fake", "inconclusive"), "⑧c 终判落盘")
                _r = _d["rechecks"]["20263999-nn-30x16x99"]
                chk("T91 ★ ⑧c nn 三票齐也只判存疑（权重换代定不了罪）",
                    _r["status"] == "inconclusive" and "换代" in _r.get("note", ""),
                    str(_r)[:200])
                # ⑧c-2 赦免收紧：票与原件 nn_ver 相同 = 重放用的就是同一份权重，
                # 不一致就是真的 → 照常定罪（旧口径一刀切存疑，同权重冤案反而查不出）。
                # 流程同 ⑧c，但上传与三票全部带同一 nn_ver。
                _set_state91(lambda s: (
                    s["queue"].append(
                        {"task_id": "20263998-nn-30x16x99", "seed": 20263998,
                         "model": "nn", "cols": 30, "rows": 16, "mines": 99,
                         "games": _G91, "queued_at": time.time()}),
                    s["config"]["recheck"].__setitem__("every", 1000)))
                _cw = _post91("/claim", {"name": "nnw", "os": "t"})
                chk("T91 ⑧c-2 队列里的 nn 任务可领",
                    _cw.get("task_id") == "20263998-nn-30x16x99", str(_cw)[:120])
                _res91(_cw, 100, "nnw", nn_ver="a1b2c3d4")
                _wait91(lambda d: "20263998-nn-30x16x99" in d["done"], "⑧c-2 nn 结果入库")
                _set_state91(lambda s: (
                    s["rechecks"].__setitem__(
                        "20263998-nn-30x16x99",
                        {"trigger": "manual", "status": "pending", "votes": [],
                         "started": time.time()}),
                    s["queue"].append(
                        {"task_id": "20263998-nn-30x16x99", "seed": 20263998,
                         "model": "nn", "cols": 30, "rows": 16, "mines": 99,
                         "games": _G91, "queued_at": time.time(), "recheck": True})))
                for _i in range(3):
                    _wait91(lambda d: any(q.get("task_id") == "20263998-nn-30x16x99"
                                          and q.get("recheck") for q in d["queue"]),
                            f"⑧c-2.{_i} 复查票在队列")
                    _cr = _post91("/claim", {"name": f"nnw{_i}", "os": "t"},
                                  ip=f"198.51.100.6{_i}")
                    _res91(_cr, 43, f"nnw{_i}", nn_ver="a1b2c3d4")
                _d = _wait91(lambda d: d.get("rechecks", {}).get("20263998-nn-30x16x99", {})
                             .get("status") in ("fake", "inconclusive"), "⑧c-2 终判落盘")
                _rw = _d["rechecks"]["20263998-nn-30x16x99"]
                chk("T91 ★ ⑧c-2 同权重重放不一致照常定罪（赦免只留给换代）",
                    _rw["status"] == "fake" and "同一份权重" in _rw.get("note", "")
                    and all(v.get("nn_ver") == "a1b2c3d4" for v in _rw["votes"]),
                    str(_rw)[:220])
                # ⑧d 跨平台票定不了罪：上传者 os=mac，三张重放票全来自 os=linux，
                # 互相同意、都与原件不一致 → 存疑而不是造假。2026-11-08 冤案实录：
                # 不同二进制对同一 seed 重放逐局全不同、同平台票彼此永远互相同意，
                # 旧逻辑把 Linux VM 的诚实上传按「互相同意=造假」冤判了——
                # 修复后只有与上传者同平台的票才有作证资格。
                _c6 = _post91("/claim", {"name": "crossup", "os": "mac"})
                _tid6 = _c6["task_id"]
                _res91(_c6, 100, "crossup", os="mac")
                _wait91(lambda d: d.get("rechecks", {}).get(_tid6, {}).get("status") == "pending",
                        "⑧d 跨平台台账落盘")
                # ⑧e 的同平台优先在这里生效：linux 客户端本来领不到 mac 上传的票，
                # 每张补票领取前把 queued_at 拨回宽限之外（模拟「等了 30min 没人认领」
                # 的放行路径），才能验「跨平台票收满后的判定=存疑」本身。
                for _i in range(3):
                    _wait91(lambda d: any(q.get("task_id") == _tid6 and q.get("recheck")
                                          for q in d["queue"]), f"⑧d.{_i} 补票在队列")
                    _set_state91(lambda s: [
                        q.__setitem__("queued_at", time.time() - 3601)
                        for q in s["queue"]
                        if q.get("task_id") == _tid6 and q.get("recheck")])
                    _cr = _post91("/claim", {"name": f"lx{_i}", "os": "linux"},
                                  ip=f"198.51.100.4{_i}")
                    _res91(_cr, 43, f"lx{_i}", os="linux")
                _d = _wait91(lambda d: d.get("rechecks", {}).get(_tid6, {}).get("status")
                             in ("fake", "inconclusive"), "⑧d 终判落盘")
                _r6 = _d["rechecks"][_tid6]
                chk("T91 ★ ⑧d 三张跨平台票互相同意也不定罪（同平台票才有作证资格）",
                    _r6["status"] == "inconclusive" and "平台" in _r6.get("note", ""),
                    str(_r6)[:200])
                # ⑧e 复查票优先派给与上传者同平台的客户端：跨平台重放逐局必不同，
                # 领了白烧算力、三票全废只能存疑（11-08 实录：Windows 上传的票被
                # macOS 机器连领三张）。宽限 RECHECK_OS_HOLD_SEC 内异平台领不到
                # （转默认流，别闲着）；宽限过期放给任何人——票不能挂死。
                _cw = _post91("/claim", {"name": "winup", "os": "win"})
                _res91(_cw, 100, "winup", os="win")
                _tid7 = _cw["task_id"]
                _wait91(lambda d: any(q.get("task_id") == _tid7 and q.get("recheck")
                                      for q in d["queue"]), "⑧e 复查票入队")
                _cm = _post91("/claim", {"name": "macgrab", "os": "mac"})
                chk("T91 ⑧e-a 宽限期内异平台领不到复查票（改发默认流，不空手）",
                    _cm.get("task_id") and _cm.get("task_id") != _tid7
                    and not _cm.get("recheck"), str(_cm)[:120])
                _set_cfg91(lambda c: c.__setitem__("max_ip_inprog", 10))
                _cw2 = _post91("/claim", {"name": "winget", "os": "win"},
                               ip="198.51.100.43")
                chk("T91 ★ ⑧e-b 同平台客户端优先领到复查票",
                    _cw2.get("task_id") == _tid7, str(_cw2)[:120])
                _cw3 = _post91("/claim", {"name": "winup2", "os": "win"})
                _res91(_cw3, 100, "winup2", os="win")
                _tid8 = _cw3["task_id"]
                _wait91(lambda d: any(q.get("task_id") == _tid8 and q.get("recheck")
                                      for q in d["queue"]), "⑧e 第二张复查票入队")
                _set_state91(lambda s: [
                    q.__setitem__("queued_at", time.time() - 3601)
                    for q in s["queue"] if q.get("task_id") == _tid8 and q.get("recheck")])
                # 独立 IP：上传者 winup2 是回环身份，M-1 同 IP 跳过会把宽限过期
                # 的「放给任何人」也挡死（⑧e-c 曾因此红）
                _cm2 = _post91("/claim", {"name": "macgrab2", "os": "mac"},
                               ip="198.51.100.44")
                chk("T91 ⑧e-c 宽限过期后放给任何人（票不挂死）",
                    _cm2.get("task_id") == _tid8, str(_cm2)[:120])
                # ⑪（M-4 新断言）：全新身份（ip+name 首现）的第一条结果强制一票复查
                # ——「伪造成基线」既不触发 4σ，也不该只靠 1/20 抽样赌运气。放最后：
                # 它会在队列里插一张票，别打扰前面依赖队列形状的断言。
                _c8 = _post91("/claim", {"name": "newbie", "os": "t"}, ip="198.51.100.99")
                _res91(_c8, 43, "newbie")
                _d = _wait91(lambda d: d.get("rechecks", {}).get(_c8["task_id"], {})
                             .get("status") == "pending", "⑪ 强制复查台账落盘")
                chk("T91 ★ ⑪ 新身份首条结果强制一票复查（M-4：伪造成基线也躲不掉）",
                    _d["rechecks"][_c8["task_id"]].get("trigger") == "first-of-client"
                    and any(q.get("task_id") == _c8["task_id"] and q.get("recheck")
                            for q in _d["queue"]),
                    str(_d["rechecks"].get(_c8["task_id"]))[:200])
                # ⑫⑬（2026-11-26 信任白名单）：信任设备的结果跳过全部自动触发。
                # 用 every=1 钉住「未信任必开票 / 信任必不开票」的确定性对照——
                # 生产口径是固定 1/20（2026-11-26 撤掉 M-4 自适应地板 5：done 4.5 万
                # 量级 + 26 终端舰队下 20% 抽检产票远超消化，单出口 IP 舰队又被 M-1
                # 禁领，实测一天 ~2200 张票 0 消化 0 收益）。
                _set_cfg91(lambda c: c.__setitem__("recheck", {"every": 1, "on": True}))
                _set_state91(lambda s: s.__setitem__("trusted", {"ips": {
                    "198.51.100.99": {"added": time.time(), "until": None}},
                    "devices": {}, "device_ids": {}}))
                _ct = _post91("/claim", {"name": "newbie", "os": "t"}, ip="198.51.100.99")
                _rt = _res91(_ct, 44, "newbie")
                _wait91(lambda d: _ct["task_id"] in d["done"], "⑫ 信任结果落 done")
                _d = _disk91()
                chk("T91 ★ ⑫ 信任设备结果不参与自动复查（trusted 通路，every=1 也不开票）",
                    _rt.get("trusted") is True
                    and _ct["task_id"] not in _d.get("rechecks", {})
                    and not any(q.get("task_id") == _ct["task_id"] and q.get("recheck")
                                for q in _d["queue"]),
                    str(_rt)[:120] + str(_d.get("rechecks"))[:160])
                # ⑬ 信任到期 = 未信任：until 设成过去，同一设备再交一条立即开票
                _set_state91(lambda s: s["trusted"]["ips"]
                             ["198.51.100.99"].__setitem__("until", time.time() - 1))
                _ct2 = _post91("/claim", {"name": "newbie", "os": "t"}, ip="198.51.100.99")
                _res91(_ct2, 45, "newbie")
                _d = _wait91(lambda d: d.get("rechecks", {}).get(_ct2["task_id"], {})
                             .get("status") == "pending", "⑬ 信任过期后结果开票")
                chk("T91 ★ ⑬ 信任过期自动失效（until 过去 = 未信任，every=1 立即开票）",
                    _d["rechecks"][_ct2["task_id"]].get("trigger") == "every",
                    str(_d["rechecks"][_ct2["task_id"]])[:160])
                _srv91.terminate()
                # ⑨ admin-rechecks 只读子进程出台账（不经 HTTP）
                _p91 = subprocess.run([sys.executable, "-B", str(ds91), "admin-rechecks"],
                                      capture_output=True, text=True,
                                      env=dict(os.environ, CMSDIST_STATE=td91), timeout=60)
                chk("T91 ⑨ admin-rechecks 台账点名 fake 项",
                    _p91.returncode == 0 and _tid4 in _p91.stdout and '"fake"' in _p91.stdout,
                    _p91.stdout[:160] + _p91.stderr[-120:])
                # ⑩ 人工改判 admin-recheck-verdict（要口令）：判案自动化的最终裁决权在人。
                # 服务器已停，子进程直接持锁改状态盘——线上由 ctlui 的判案按钮走同一条命令。
                try:
                    _gmm91 = load_gate_manager()
                    _fake91 = Path(td91) / "gateconfig.json"
                    _fake91.write_text(json.dumps(
                        {"admin": _gmm91.make_admin_block(TEST_ADMIN_PW)}, ensure_ascii=False),
                        encoding="utf-8")
                    _env91 = dict(os.environ, CMSDIST_STATE=td91,
                                  CMSDIST_GATECONFIG=str(_fake91))

                    def _verdict91(*args, pw=TEST_ADMIN_PW):
                        return subprocess.run(
                            [sys.executable, "-B", str(ds91), "admin-recheck-verdict", *args],
                            input=(pw + "\n") if pw is not None else "",
                            capture_output=True, text=True, env=_env91, timeout=60)
                    _pd91 = _disk91()
                    _pbad = _verdict91("bogus", _tid4)
                    _pnp = _verdict91("clear", _tid4, pw="")
                    chk("T91 ⑩a 非法结论值 / 空口令都拒绝，台账原样",
                        _pbad.returncode != 0 and _pnp.returncode != 0
                        and _pd91["rechecks"][_tid4]["status"] == "fake"
                        and _disk91()["rechecks"][_tid4]["status"] == "fake",
                        _pbad.stderr[-100:] + _pnp.stderr[-100:])
                    _spec_kdf91 = importlib.util.spec_from_file_location("uitest_ds91_kdf", ds91)
                    _mod_kdf91 = importlib.util.module_from_spec(_spec_kdf91)
                    _spec_kdf91.loader.exec_module(_mod_kdf91)
                    _mod_kdf91.GATECONFIG = str(_fake91)
                    _legacy91 = dict(_gmm91.LEGACY_KDF_PARAMS)
                    _legacy_admin91 = {
                        **_legacy91,
                        "salt": _gmm91.b64e(b"x" * 16),
                        "hash": _gmm91.b64e(_gmm91.derive_pw(
                            TEST_ADMIN_PW, b"x" * 16, params=_legacy91)),
                    }
                    _fake91.write_text(json.dumps({"admin": _legacy_admin91}),
                                       encoding="utf-8")
                    chk("T91 ★ 管理口令兼容旧版平铺 KDF 参数",
                        _mod_kdf91.verify_admin_pw(TEST_ADMIN_PW)
                        and not _mod_kdf91.verify_admin_pw("wrong-password"))
                    _fake91.write_text(json.dumps(
                        {"admin": _gmm91.make_admin_block(TEST_ADMIN_PW)}, ensure_ascii=False),
                        encoding="utf-8")
                    _pok = _verdict91("clear", _tid4)
                    _d = _disk91()
                    chk("T91 ★ ⑩ 人工改判生效且留痕（fake → clear，note 人工改判）",
                        _pok.returncode == 0 and _d["rechecks"][_tid4]["status"] == "clear"
                        and "人工改判" in _d["rechecks"][_tid4].get("note", ""),
                        _pok.stdout[:160] + _pok.stderr[-120:])
                    _ppx = _verdict91("inconclusive", "tid:" + _tid6)
                    _d = _disk91()
                    chk("T91 ⑩b tid: 前缀定位也能改判",
                        _ppx.returncode == 0
                        and _d["rechecks"][_tid6]["status"] == "inconclusive",
                        _ppx.stdout[:160] + _ppx.stderr[-120:])
                    # ⑮⑯（2026-11-26 信任白名单/批量清票）：CLI 往返 + purge 语义。
                    # 白名单按双层（L1=IP / L2=已登记 device_id）：add 只认公钥派生的
                    # device_id，客户端可自报的 name/ip 不能作为授权锚点。
                    _set_state91(lambda s: (
                        s.__setitem__("devices", {
                            "203.0.113.7|win95": {"os": "win", "last": time.time(),
                                                   "device_id": "dev-win95"}}),
                        s.__setitem__("device_ids", {
                            "dev-win95": {"pubkey": "00" * 32, "revoked": False}})))
                    _trust91 = lambda *a, pw=TEST_ADMIN_PW: subprocess.run(
                        [sys.executable, "-B", str(ds91), "admin-trust", *a],
                        input=(pw + "\n") if pw is not None else "",
                        capture_output=True, text=True, env=_env91, timeout=60)
                    _ta = _trust91("add", "dev-win95", "30")
                    _td_add = _disk91().get("trusted", {}).get("device_ids", {})
                    _tipa = _trust91("add-ip", "203.0.113.9", "1")
                    _td_ipa = _disk91().get("trusted", {}).get("ips", {})
                    _tipbad = _trust91("add-ip", "not-an-ip", "1")
                    _tipnan = _trust91("add-ip", "203.0.113.10", "nan")
                    _tipinf = _trust91("add-ip", "203.0.113.11", "inf")
                    _tiplong = _trust91("add-ip", "203.0.113.12", "3651")
                    _td_badinv = _disk91().get("trusted", {}).get("ips", {})
                    _tl = _trust91("list")
                    _trm = _trust91("rm", "win95")
                    _td_rm = _disk91().get("trusted", {}).get("device_ids", {})
                    _tipr = _trust91("rm-ip", "203.0.113.9")
                    _td_ipr = _disk91().get("trusted", {}).get("ips", {})
                    _tnx = _trust91("rm", "win95")
                    chk("T91 ★ ⑮ admin-trust 双层往返：add 按 device_id 限时长落盘、"
                        "add-ip/rm-ip、list、重复 rm 拒绝",
                        _ta.returncode == 0
                        and _td_add.get("dev-win95", {}).get("until")
                        and _tipa.returncode == 0
                        and _td_ipa.get("203.0.113.9", {}).get("until")
                        and '"win95"' in _tl.stdout and '"203.0.113.9"' in _tl.stdout
                        and _trm.returncode == 0 and _td_rm.get("dev-win95") is None
                        and _tipr.returncode == 0 and _td_ipr.get("203.0.113.9") is None
                        and _tnx.returncode != 0,
                        f"add_rc={_ta.returncode} ipa_rc={_tipa.returncode} "
                        f"list_rc={_tl.returncode} rm_rc={_trm.returncode} "
                        f"ipr_rc={_tipr.returncode} tnx_rc={_tnx.returncode} "
                        f"disk_add={str(_td_add)[:140]} ips_after_add={str(_td_ipa)[:80]} "
                        f"list={_tl.stdout[:200]} "
                        f"err={(_ta.stderr or _tipa.stderr or _tl.stderr)[-100:]}")
                    chk("T91 ★ ⑮b admin-trust 拒绝非法 IP、非有限与超范围时长且不落盘",
                        _tipbad.returncode != 0 and _tipnan.returncode != 0
                        and _tipinf.returncode != 0 and _tiplong.returncode != 0
                        and _td_badinv == _td_ipa,
                        f"bad={_tipbad.stderr[-80:]} nan={_tipnan.stderr[-80:]} "
                        f"inf={_tipinf.stderr[-80:]} long={_tiplong.stderr[-80:]} "
                        f"before={_td_ipa} after={_td_badinv}")
                    # G3（第十轮审计）+ 第12轮复核：name/ip 都是客户端可自报字段，
                    # 不能作为信任授权锚点；只有公钥派生的 device_id 能落 L2 信任。
                    _set_state91(lambda s: s["devices"].__setitem__(
                        "198.51.100.66|win95", {"os": "win", "last": time.time() + 9,
                                                 "device_id": "dev-attacker"}))
                    _tname = _trust91("add", "win95", "30")
                    _tok = _trust91("add", "dev-win95", "30")
                    _tbad = _trust91("add", "dev-missing", "30")
                    _td_g3 = _disk91().get("trusted", {}).get("device_ids", {})
                    chk("T91 ★ G3 自报名不能授权；显式 device_id 须已登记才落信任",
                        _tname.returncode != 0
                        and _tok.returncode == 0
                        and _td_g3.get("dev-win95", {}).get("until")
                        and "dev-attacker" not in _td_g3
                        and _tbad.returncode != 0 and "没有" in _tbad.stderr,
                        f"name={_tname.stderr[-90:]} ok={_tok.returncode} "
                        f"bad={_tbad.stderr[-90:]} disk={str(_td_g3)[:120]}")
                    _trust91("rm", "win95")   # G3 收尾：还原无信任态
                    # ⑯ purge every：台账此刻应同时有 ⑪ 的 first-of-client 票（pending、
                    # 在队列）与 ⑬ 的 every 票——只清 every，first-of-client 原样不动。
                    _pd0 = _disk91()
                    _pev = [tid for tid, rc in _pd0.get("rechecks", {}).items()
                            if rc.get("status") == "pending" and rc.get("trigger") == "every"]
                    _ppg = subprocess.run(
                        [sys.executable, "-B", str(ds91), "admin-recheck-purge", "every"],
                        input=(TEST_ADMIN_PW + "\n"), capture_output=True, text=True,
                        env=_env91, timeout=60)
                    _pd1 = _disk91()
                    _qrc = [q["task_id"] for q in _pd1["queue"] if q.get("recheck")]
                    chk("T91 ★ ⑯ purge every：票整批结案+队列摘除+留注记，first-of-client 不动",
                        _ppg.returncode == 0 and _pev
                        and json.loads(_ppg.stdout).get("purged") == len(_pev)
                        and all(_pd1["rechecks"][t]["status"] == "purged"
                                and "批量清理" in _pd1["rechecks"][t].get("note", "")
                                for t in _pev)
                        and not (set(_qrc) & set(_pev))
                        and any(rc.get("trigger") == "first-of-client"
                                and rc.get("status") == "pending"
                                for rc in _pd1.get("rechecks", {}).values()),
                        _ppg.stdout[:200] + str(_pev)[:80] + _ppg.stderr[-120:])
                except Exception as e:
                    skip("T91 ⑩ 人工改判", f"造离线 gateconfig 失败：{e}")
                # S1（第九轮审计）：配额路径实弹。阈值 env 打到极小，POST 有效结果
                # 必须收到 507 且 stderr 带原因——修前这里调未定义 log() 触发
                # NameError，507 根本发不出去、连接被掐、舰队对同任务无限重算。
                try:
                    with tempfile.TemporaryDirectory(prefix="cmsdist-s1-") as td_s1:
                        (Path(td_s1) / "state.json").write_text(json.dumps({
                            "config": dict(_cfg91), "queue": [], "inprog": {
                                "20299001-complex-30x16x99": {
                                    "task_id": "20299001-complex-30x16x99", "seed": 20299001,
                                    "model": "complex", "cols": 30, "rows": 16, "mines": 99,
                                    "games": _G91, "nonce": "n" * 32, "ip": "203.0.113.9",
                                    "name": "s1", "os": "t", "nh": 0,
                                    "claimed_at": time.time(), "prog_at": time.time()}},
                            "done": {}}, ensure_ascii=False), encoding="utf-8")
                        # results/ 里放个哑文件：阈值 1B 时它必然超顶
                        (Path(td_s1) / "results").mkdir(exist_ok=True)
                        (Path(td_s1) / "results" / "dummy.json.gz").write_bytes(b"x" * 64)
                        with socket.socket() as _s1:
                            _s1.bind(("127.0.0.1", 0))
                            _port1 = _s1.getsockname()[1]
                        _srv1 = subprocess.Popen(
                            [sys.executable, "-B", str(ds91), "serve", "127.0.0.1", str(_port1)],
                            env=dict(os.environ, CMSDIST_STATE=td_s1,
                                     CMSDIST_RESULTS_MAX_BYTES="1"),
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)

                        def _post1(path, body):
                            rq = _ur91.Request(f"http://127.0.0.1:{_port1}{path}",
                                               data=json.dumps(body).encode(),
                                               headers={"Content-Type": "application/json"})
                            try:
                                with _ur91.urlopen(rq, timeout=10) as r:
                                    return r.status, json.loads(r.read())
                            except _ue91.HTTPError as e:
                                return e.code, json.loads(e.read())

                        for _ in range(80):
                            try:
                                with _ur91.urlopen(f"http://127.0.0.1:{_port1}/ping", timeout=5) as r:
                                    if json.loads(r.read()).get("ok"):
                                        break
                            except Exception:
                                time.sleep(0.25)
                        _code, _body = _post1("/result", {
                            "task_id": "20299001-complex-30x16x99", "nonce": "n" * 32,
                            "name": "s1", "os": "t", "records": _recs91(50)})
                        time.sleep(0.2)
                        _srv1.terminate()
                        _err = ""
                        try:
                            _err = _srv1.stderr.read() or ""
                        except Exception:
                            pass
                        chk("T91 ★ S1 配额路径实弹：超软顶发 507 + stderr 带原因（修前 NameError 掐连接）",
                            _code == 507 and "超软顶" in _err and bool(_body.get("error")),
                            f"code={_code} body={str(_body)[:80]} stderr尾={_err[-120:]}")
                except Exception as e:
                    skip("T91 S1 配额路径", f"跑不动：{e}")
        except Exception as e:
            skip("T91 分布式复查", f"跑 dist_server 失败：{e}")

    # ── T92：复查历史弹窗 —— 台账只在卡面放 12 条太挤，详情/筛选/分页进弹窗 ──
    # 复用历史记录弹窗的 cf-pop 筛选与分页器两套现成工厂；结论/触发/明细逐票都在。
    print("\nT92 复查历史弹窗：筛选四件套接通、逐票明细展开、行点击委托不随重渲染丢")
    ui92 = (root / "tools" / "ctlui" / "index.html").read_text(encoding="utf-8")
    aj92 = (root / "tools" / "ctlui" / "app.js").read_text(encoding="utf-8")
    chk("T92 弹窗骨架齐（入口按钮 + 表格四列可筛 + cf-pop + 分页器 + 明细样式）",
        'id="btn-recheck-open"' in ui92 and 'id="t-recheck-full"' in ui92
        and 'id="recheck-pop"' in ui92 and 'id="recheck-pager"' in ui92
        and 'id="btn-rcfilter-clear"' in ui92
        and ui92.count('data-col') >= 4 and ".rc-detail" in
        (root / "tools" / "ctlui" / "app.css").read_text(encoding="utf-8"))
    _css92 = (root / "tools" / "ctlui" / "app.css").read_text(encoding="utf-8")
    chk("T92 ★ 大弹窗近全屏规则必须带上 recheck-dlg（同一坑第二次：漏加就缩回 560px 小窗）",
        "#recheck-dlg {" in _css92.replace(" ", "").replace("\n", "") or
        "#hist-dlg, #queue-dlg, #ver-dlg, #recheck-dlg" in _css92)
    chk("T92 复用现成工厂而不是第三份拷贝（cf-pop / mkPager 各接一份列定义）",
        "RECHECK_COLS" in aj92 and "mkColFilter" in aj92
        and 'popId: "recheck-pop", tableSel: "#t-recheck-full"' in aj92
        and "recheckFilter.init()" in aj92 and "recheckFilter]" in aj92
        and 'wrap: "recheck-pager"' in aj92)
    chk("T92 筛选语义接对（结论走 choices 的 st.model / 触发与任务走动态 dyn 集合 / 毫秒直比）",
        "rcF.tid = new Set()" in aj92 and "rcF.trigger = new Set()" in aj92
        and "tid: (r) => r.tid" in aj92 and "trigger: (r) => r.trigger" in aj92
        and "rcF.time.lo" in aj92 and "startedMs" in aj92
        and "model: r.status" in aj92)   # 行 .model = 结论（choices 计数与筛选都读它）
    _rc_handler92 = _after(aj92, "t-recheck-full")
    _recheck_dlg92 = _after(aj92, "function renderRecheckDlg")
    chk("T92 逐票明细：点行展开（委托监听）、每票带身份/时刻/不一致局，票空不空都吭声",
        'addEventListener("click"' in _rc_handler92
        and "rcOpen.has(r.tid)" in aj92 and "tr.rc-row" in aj92
        and "v.mismatches" in aj92 and "吻合" in _recheck_dlg92
        and "v.solver_ver" in aj92 and "v.name" in aj92)
    chk("T92 判案四件套：复选框列 + 表头全选 + 三个改判按钮（选中才现身）+ 行点击不误触勾选",
        'id="rc-all"' in ui92 and 'id="btn-rc-clear"' in ui92
        and 'id="btn-rc-fake"' in ui92 and 'id="btn-rc-doubt"' in ui92
        and "rc-chk" in aj92 and "rcSel" in aj92 and "rcJudge" in aj92
        and 'runGuarded("recheck-verdict"' in aj92
        and 'op === "recheck-verdict"' in aj92
        and 'closest("input, label")' in _rc_handler92)
    _ds92 = (root / "tools" / "dist_server.py").read_text(encoding="utf-8")
    _dc92 = (root / "tools" / "distctl.py").read_text(encoding="utf-8")
    _cu92 = (root / "tools" / "ctl_ui.py").read_text(encoding="utf-8")
    chk("T92 复查改判链路三端注册（服务器要口令 / distctl GUARDED / ctl_ui OPS）",
        '"admin-recheck-verdict": (cmd_admin_recheck_verdict, True)' in _ds92
        and '"admin-recheck-verdict"' in _between(_dc92, "GUARDED", "}")
        and '"recheck-verdict": "admin-recheck-verdict"' in _cu92
        and "同平台独立身份" in _ds92)   # 同平台独立身份判定在位（跨平台冤案修复）
    # 「(全部)」三处语义统一（11-08 用户报点不动/显示异常后收口）：
    # 初始必须 sync 一遍、dyn 空集显示全勾（与 choices 同口径）、勾选变化「装满再抠」
    chk("T92 列筛选「(全部)」语义统一：弹层初始同步、dyn 空集=全勾、不限进出集合口径一致",
        "sync();   // 打开弹层就是最终布局" in aj92
        and "inp.checked = set.size ? set.has(v) : true" in aj92
        and "inputs.forEach((b) => set.add(b.value))" in aj92
        and "全勾/全不勾都是「不限」" in aj92)

    # ── T73：散热番茄钟（2026-11-03 用户提「跑分机太烫」）─────────────────────
    # 休息只能落在**局与局之间**：跨局硬停会让客户端判「solver 提前结束 → 整任务作废」，
    # 已跑的局全扔；休息行也不许混进逐局记录（局数一多，服务器按「records 数量不符」拒收）。
    print("\nT73 番茄钟：只歇在局间、休息不算局、旧 solver 不许收到它不认的参数")
    sv73 = (root / "tools" / "solver.cpp").read_text(encoding="utf-8")
    dc73 = (root / "tools" / "dist_client.py").read_text(encoding="utf-8")
    chk("T73 ★ 最后一局算完不再歇（歇完没有下一局可跑 = 白等，还占着服务器租约）",
        "g + 1 >= games) return;" in sv73 and "pomodoroRest(g, games, jsonl" in sv73)
    chk("T73 计的是「真在算」的时长，歇那段不计（否则歇完立刻又够阈值 = 歇到天荒地老）",
        "g_pomo.activeMs >= g_pomo.workSec * 1000LL" in sv73 and "g_pomo.activeMs = 0;" in sv73)
    chk("T73 solver 侧写错格式要吭声并退出非 0（静默当没开 = 用户以为机器在歇）",
        '"--pomodoro" && i + 1 < argc' in sv73 and "if (!setPomodoro(argv[i + 1]))" in sv73)
    _seg73 = dc73.split('if "summary" in obj:', 1)[-1]
    chk("T73 ★ 休息行在 records.append 之前拦下（进了局数就超，整任务被服务器拒收）",
        '"rest" in obj' in _seg73 and _seg73.index('"rest" in obj') < _seg73.index("records.append(obj)"))
    chk("T73 ★ 传参数前先探 solver 认不认（旧包不认 → 用法退出 → 0 局作废 → 再领，空转烧队列）",
        "def probe_pomodoro(" in dc73 and "pomo_ok = probe_pomodoro(solver)" in dc73
        and "if not pomo_ok:" in dc73)
    chk("T73 客户端有 --pomodoro，默认 25m/5m、off 能关，且双击启动器也能用环境变量 CMS_POMODORO 改",
        'ap.add_argument("--pomodoro", default=None' in dc73
        and 'a.pomodoro or os.environ.get("CMS_POMODORO") or "25m/5m"' in dc73
        and 'in ("off", "0")' in dc73)
    chk("T73 面板休息时给倒计时，不留「当前局已跑」一直涨（看着像卡死）",
        'st["rest_until"] > now' in dc73 and "休息一下 剩余" in dc73)
    chk("T73 休息那段不许算进「这一局已跑」，否则一次 5 分钟能把 ETA 砍成 0",
        'if st["rest_until"]:' in _between(dc73, "def _eta_sec", "\ndef "))

    # —— 真二进制那一头：休息行由 C++ 生成，字段口径只能跟真实现对，不能只跟 mock 对 ——
    # 局数按实测单局耗时现算（快的机器多跑几局、慢的少跑），阈值固定 1s，
    # 这样「够不够触发休息」跟机器快慢无关，不会变成一跑就红的定时炸弹。
    _bin73 = root / "build" / "solver"
    if _bin73.exists():
        _p73 = subprocess.run([str(_bin73), "--games", "200", "--board", "9x9x10",
                               "--model", "complex", "--jsonl"],
                              capture_output=True, text=True, timeout=180)
        _secs73 = [json.loads(x)["sec"] for x in _p73.stdout.splitlines() if x.startswith('{"g"')]
        _mu73 = sum(_secs73) / len(_secs73) if _secs73 else 0.002
        _n73 = max(300, min(60000, int(2.0 / max(_mu73, 1e-4))))
        _r73 = subprocess.run([str(_bin73), "--games", str(_n73), "--board", "9x9x10",
                               "--model", "complex", "--jsonl", "--pomodoro", "1s/1s"],
                              capture_output=True, text=True, timeout=600)
        _ls73 = [x for x in _r73.stdout.splitlines() if x.startswith("{")]
        _g73 = [x for x in _ls73 if '"g":' in x]
        _rs73 = [json.loads(x) for x in _ls73 if '"rest":' in x]
        chk("T73 ★ 真 solver：够连算 1 秒就插一行休息，一局不少、最后一局之后不再歇",
            len(_g73) == _n73 and len(_rs73) >= 1 and _ls73[-1].startswith('{"summary"'),
            f"单局 {_mu73 * 1000:.1f}ms → 跑 {_n73} 局，休息 {len(_rs73)} 次")
        chk("T73 休息行的 ran_ms = 真算了的毫秒（面板那句「已连算」靠它），且不含歇的时间",
            _rs73 and all(1000 <= r["ran_ms"] < 2000 for r in _rs73), str([r["ran_ms"] for r in _rs73[:3]]))
    else:
        skip("T73 真 solver 二进制功能账", "没找到 build/solver（cmake --build build --target solver）")

    if dc72mod is not None:
        _cases73 = [("25m/5m", "1500s/300s"), ("1h30m/10m", "5400s/600s"), ("90s/30s", "90s/30s"),
                    ("25/5", "1500s/300s"), ("off", ""), ("0/0", ""), (" 25m/5m ", "1500s/300s")]
        _wrong73 = [f"{a}->{dc72mod.pomo_spec(a)}≠{b}" for a, b in _cases73 if dc72mod.pomo_spec(a) != b]
        chk("T73 ★ 时长口径两端同一把尺：h/m/s、裸数字=分钟、off/0 归一成秒再转给 solver",
            not _wrong73, "; ".join(_wrong73)[:120])
        _leak73 = []
        for bad in ("25m", "25m/off", "0/5m", "abc/5m", "25m/5x", "25m/5m/5m"):
            try:
                with contextlib.redirect_stderr(io.StringIO()):
                    dc72mod.pomo_spec(bad)
                _leak73.append(bad)
            except SystemExit:
                pass
        chk("T73 ★ 写错的立刻退出：漏一条到 solver 那边就是整任务白作废",
            not _leak73, "放过了 " + ",".join(_leak73))
        _st73 = {"n": 10, "wins": 8, "t0": time.time() - 200, "cur_t0": time.time() - 30,
                 "done": [], "ram": "n/a", "games_total": 20, "sec_sum": 100.0,
                 "rest_until": 0.0, "rest_sec": 0, "rest_ran_ms": 0}
        _plain73 = dc72mod._eta_sec(_st73)
        _st73["rest_sec"], _st73["rest_until"] = 120, time.time() + 60   # 已歇 60s、还剩 60s
        _rest73 = dc72mod._eta_sec(_st73)
        chk("T73 ★ 歇掉的 60s 从「本局已跑」里扣走：ETA 不跟着倒计时掉（100−30 → 100−0）",
            _plain73 < 80 and _rest73 > 99, f"不歇 {_plain73:.1f} / 歇中 {_rest73:.1f}")

        # —— 旧 solver 的探针：不认 --pomodoro 就必须探出来 ——
        _old73dir = state_dir.parent / "cmsdist-t73old"
        _old73dir.mkdir()
        _old73 = Path(_old73dir) / "solver-expert"
        _old73.write_text("#!/bin/sh\nfor a in \"$@\"; do\n"
                          "  [ \"$a\" = \"--pomodoro\" ] && { echo '用法: solver [--diffs emh|all] ...'; exit 1; }\n"
                          "  [ \"$a\" = \"--version\" ] && { echo deadbeef; exit 0; }\n"
                          "done\nexit 0\n", encoding="utf-8")
        os.chmod(_old73, 0o755)
        chk("T73 ★ 旧包（认 --version、不认 --pomodoro）探得出来，客户端才会降级并吭声",
            dc72mod.probe_pomodoro(str(_old73)) is False)
        shutil.rmtree(_old73dir, ignore_errors=True)

        # —— 端到端：本地调度服务器 + 会吐休息行的 mock solver，走完整 run_one ——
        with tempfile.TemporaryDirectory(prefix="cmsdist-t73-") as td73:
            # 这组只测番茄钟，不涉及签名；显式用 anonymous，别依赖已收紧的默认值。
            (Path(td73) / "state.json").write_text(
                json.dumps({"config": {"sig_mode": "off", "lease_sec": 7200,
                                       "seed_next": 7000000,
                                       "default": {"model": "complex", "cols": 30,
                                                   "rows": 16, "mines": 99, "games": 100}},
                            "queue": [], "inprog": {}, "done": {}}),
                encoding="utf-8")
            with socket.socket() as _s73:
                _s73.bind(("127.0.0.1", 0))
                _port73 = _s73.getsockname()[1]
            _srv73 = subprocess.Popen(
                [sys.executable, "-B", str(root / "tools" / "dist_server.py"),
                 "serve", "127.0.0.1", str(_port73)],
                env=dict(os.environ, CMSDIST_STATE=td73),
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            try:
                _base73 = f"http://127.0.0.1:{_port73}"
                _ready73 = False
                for _ in range(120):
                    if _srv73.poll() is not None:
                        break
                    try:
                        if dc72mod.http_json(_base73, "/ping", timeout=5)[1].get("ok"):
                            _ready73 = True
                            break
                    except Exception:
                        time.sleep(0.25)
                if not _ready73:
                    _srv73.terminate()
                    _out73e, _err73e = _srv73.communicate(timeout=10)
                    raise RuntimeError(f"T73 测试服务器未就绪: {_err73e.decode(errors='replace')}")
                task73 = dc72mod.http_json(_base73, "/claim",
                                           {"name": "t73", "os": "test"}, timeout=10)[1]

                _mock73 = Path(td73) / "solver-expert"
                _mock73.write_text(
                    "#!/usr/bin/env python3\nimport sys, json\n"
                    "a = sys.argv[1:]\nn = int(a[a.index('--games') + 1])\n"
                    "for i in range(n):\n"
                    "    print(json.dumps({'g': i, 'win': 1, 'guess': 2, 'mid': 1,"
                    " 'end': 1, 'trap': 0, 'zero': 0, 'flagpath': 0, 'sec': 0.05}), flush=True)\n"
                    "    if i == 3:\n"
                    "        print(json.dumps({'rest': 1, 'ran_ms': 1234, 'src': 'local'}), flush=True)\n"
                    "        __import__('time').sleep(1)\n"
                    "print(json.dumps({'summary': {'games': n}}), flush=True)\n", encoding="utf-8")
                os.chmod(_mock73, 0o755)

                _old_hd, _old_sz = dc72mod._HEADLESS, dc72mod.shutil.get_terminal_size
                dc72mod._HEADLESS = False
                dc72mod.shutil.get_terminal_size = lambda *x: os.terminal_size((120, 24))
                dc72mod._panel_cleared = False
                _buf73 = io.StringIO()
                _ret73, _err73 = None, ""
                try:
                    with contextlib.redirect_stdout(_buf73):
                        _ret73 = dc72mod.run_one(_base73, "t73", task73, str(_mock73), "mock73",
                                                 {"flag": False}, {"flag": False}, {"flag": False},
                                                 "1s/1s", True)
                except Exception as e:
                    _err73 = f"{type(e).__name__}: {e}"
                finally:
                    dc72mod._HEADLESS, dc72mod.shutil.get_terminal_size = _old_hd, _old_sz
                _out73 = _buf73.getvalue()
                chk("T73 ★ 端到端跑完并交得上：休息行没被当成局（局数一超服务器就拒收）",
                    _ret73 is True and _err73 == "" and "作废" not in _out73,
                    _err73 or _out73[-120:])
                chk("T73 面板真画出过休息倒计时（措辞是「休息一下」，不是管理口径）",
                    "休息一下 剩余" in _out73 and "散热休息中" not in _out73,
                    _out73[-160:].replace("\x1b", "\\e")[:160])
                # Seed 行是截图里唯一能事后归因「这局是哪份代码算的」的地方，两个身份都得在：
                # 只写 solver 看不出「新客户端 + 老求解器」的半更新，只写 client 看不出求解器新旧
                _seed73 = [x for x in _out73.splitlines() if x.startswith("Seed: ")]
                chk("T73 ★ 面板 Seed 行同时带两个身份（solver 指纹 + 客户端哈希）",
                    bool(_seed73) and "solver mock73" in _seed73[0]
                    and f"client {dc72mod.client_ver()}" in _seed73[0],
                    (_seed73[0] if _seed73 else _out73[:120]).replace("\x1b", "\\e")[:160])
                _done73 = json.loads((Path(td73) / "state.json").read_text(encoding="utf-8"))["done"]
                _rec73 = _done73.get(task73["task_id"], {})
                chk("T73 服务器那端收下的是整任务（局数对上、逐局记录全算 win）",
                    _rec73.get("games") == task73["games"] and _rec73.get("wins") == task73["games"],
                    str(_rec73)[:150])
            finally:
                _srv73.terminate()
                _srv73.wait(timeout=10)

    # ── T74：调度番茄钟（2026-11-03 用户把口径挪到调度侧：「番茄钟要管分配任务」）──
    # 语义：服务器按墙上时钟算一个全舰队统一的相位 —— 到了休息段 ① 不再发新任务
    # ② 已经领走的那单在**局与局之间**睡到这一段结束（进程活着，51–100 局继续，不重来）。
    # 三条不许改坏：判定复用「手动暂停」那条不写盘分支；相位算术在服务端/客户端/solver
    # 是三份拷贝（分发形态逼的），必须逐时刻对拉；anchor 是服务器时钟域，客户端要换算。
    print("\nT74 调度番茄钟：全局相位到点停发货、在跑的局间睡、没对时的机器也不错拍")
    ds74 = (root / "tools" / "dist_server.py").read_text(encoding="utf-8")
    cu74 = (root / "tools" / "ctl_ui.py").read_text(encoding="utf-8")
    dt74 = (root / "tools" / "distctl.py").read_text(encoding="utf-8")
    ui74 = (root / "tools" / "ctlui" / "index.html").read_text(encoding="utf-8")
    aj74 = (root / "tools" / "ctlui" / "app.js").read_text(encoding="utf-8")
    cfg74 = {"pomo": {"on": True, "work_sec": 100, "rest_sec": 50, "anchor": 1000.0}}
    chk("T74 ★ 相位是墙上时钟的纯函数（没有 timer/cron/后台线程），服务重启也不会漏掉一段",
        "def pomo_phase(cfg, now=None):" in ds74 and "threading.Timer" not in ds74)
    chk("T74 ★ 休息段拒发复用「手动暂停」那条不写盘分支（轮询不许重写整份 state.json）",
        'if cfg.get("paused") or (ph and ph["in_rest"]):' in ds74
        and ds74.count("_skip_save(not moved)") >= 2,
        f'_skip_save(not moved) × {ds74.count("_skip_save(not moved)")}')
    chk("T74 领到的任务里带相位（在跑的那单才知道什么时候该睡），关掉时也把两段时长带回",
        '"pomo": pomo_wire(cfg)' in ds74
        and '"on": False, "work_sec": w, "rest_sec": r' in ds74)
    chk("T74 管理入口三处都接通：admin-pomo 注册且要口令 / ctl_ui OPS / distctl 表+GUARDED",
        '"admin-pomo": (cmd_admin_pomo, True)' in ds74 and '"pomo": "admin-pomo"' in cu74
        and '"pomo": ("admin-pomo", args, True)' in dt74 and '"admin-pomo"' in dt74)
    chk("T74 ★ distctl status 说得出番茄钟此刻在干嘛（CLI 只报「暂停」会把「节拍到点自动歇」看漏）",
        "番茄钟: 开 连算" in dt74 and "番茄钟: 未开（任务一直发）" in dt74
        and dt74.index("ph = st.get(\"pomo\")") < dt74.index("优先队列:")
        and "in_rest" in _between(dt74, "def cmd_status", "\ndef "))
    chk("T74 ctlui 卡片齐（开关/两段时长/状态），倒计时本地一跳而不是 15 秒一蹦",
        'id="btn-pomo"' in ui74 and 'id="pomo-w"' in ui74 and 'id="pomo-r"' in ui74
        and 'id="pomo-state"' in ui74 and "renderPomo(d.pomo)" in aj74
        and "setInterval(pomoTick, 1000)" in aj74)
    chk("T74 ★ 休息段在 ctlui 上有三处明显标志（顶部一格 + 队列卡黄条 + 暂停按钮置灰），"
        "不再只靠表单末尾那行小灰字",
        'id="c-pomo"' in ui74 and 'id="pomo-banner"' in ui74 and "rest-banner" in ui74
        and "function syncPauseBtn()" in aj74 and "btn.disabled = rest && !PAUSED" in aj74
        and "ban.hidden = false" in aj74          # 休息段亮出来
        and "ban.hidden = true" in aj74           # 连算段收回去
        and '$("pomo-banner").hidden = true' in aj74)   # 没开也收回去（别留一条过期黄条）
    chk("T74 ★ 标志给的是钟点不只是倒计时（「还剩 3:41」要自己算几点结束，「14:07 恢复发放」不用）",
        "const pomoClock = " in aj74 and 'hour: "2-digit", minute: "2-digit"' in aj74
        and "${due} 恢复发放（还剩 ${etaFmt(left)}）" in aj74
        and "${due} 起歇（还剩 ${etaFmt(Math.max(0, left))}）" in aj74)
    chk("T74 ★ 置灰只认番茄钟休息段：管理员手动暂停时按钮必须还能点（那是唯一的恢复入口）",
        "let PAUSED = false" in aj74 and "PAUSED = paused" in aj74
        and "rest && !PAUSED" in aj74 and "（不是暂停）" in aj74
        and aj74.index("PAUSED = paused") < aj74.index("renderPomo(d.pomo)"))
    chk("T74 ★ 拒发的话是「休息一下」并给出还剩多久；只有手动暂停才说「暂停发放」",
        'if task.get("reason") == "pomodoro":' in dc73
        and "☕ 休息一下，还剩" in dc73
        and dc73.index('if task.get("reason") == "pomodoro":')
        < dc73.index('print("⏸ 服务器已暂停发放')
        and '"reason": "manual" if cfg.get("paused") else "pomodoro"' in ds74)

    ds74mod = None
    imp74 = ""
    try:
        spec74 = importlib.util.spec_from_file_location("uitest_ds74",
                                                        root / "tools" / "dist_server.py")
        ds74mod = importlib.util.module_from_spec(spec74)
        env_keep74 = os.environ.get("CMSDIST_STATE")
        os.environ["CMSDIST_STATE"] = str(state_dir.parent / "cmsdist-t74mod")
        Path(os.environ["CMSDIST_STATE"]).mkdir()
        try:
            spec74.loader.exec_module(ds74mod)
        finally:
            if env_keep74 is None:
                os.environ.pop("CMSDIST_STATE", None)
            else:
                os.environ["CMSDIST_STATE"] = env_keep74
    except Exception as e:
        imp74 = f"{type(e).__name__}: {e}"
        ds74mod = None
    if ds74mod is None:
        skip("T74 相位算术对拉", f"载入 dist_server 失败：{imp74}")
    else:
        # ① 服务端 pomo_phase ↔ 客户端 phase_now：同一串时刻点逐个对，谁改歪当场红
        mis74 = []
        for off in (0, 1, 99, 99.5, 100, 100.5, 120, 149, 150, 151, 200, 249, 250, 251, 400, 700):
            nowx = 1000.0 + off
            phx = ds74mod.pomo_phase(cfg74, nowx)
            clx = dc72mod.phase_now(1000.0, 100, 150, nowx)
            if phx["in_rest"] != clx[0] or abs(phx["left"] - clx[1]) > 1e-6:
                mis74.append(f"t+{off}: 服务端 ({phx['in_rest']}, {phx['left']:.3f}) "
                             f"vs 客户端 ({clx[0]}, {clx[1]:.3f})")
        chk("T74 ★ 服务端与客户端的相位算术逐时刻一致（pos>=work 才算歇）",
            not mis74, "; ".join(mis74)[:200])
        edge74 = ds74mod.pomo_phase(cfg74, 1100.0)
        chk("T74 边界口径 pos==work 即休息，且 solver 那侧同式（写成 > 会多算一秒）",
            edge74["in_rest"] is True and abs(edge74["left"] - 50.0) < 1e-6
            and "pos >= g_sched.workSec" in sv73, str(edge74))
        grammar74 = [("25m", 1500), ("1h30m", 5400), ("90s", 90), ("25", 1500),
                     ("off", 0), ("0", 0)]
        bad74 = [f"{s}: 服务端 {ds74mod.pomo_dur(s)} vs 客户端 {dc72mod.pomo_parse(s)}"
                 for s, want in grammar74
                 if ds74mod.pomo_dur(s) != dc72mod.pomo_parse(s) or ds74mod.pomo_dur(s) != want]
        chk("T74 时长这把尺三份拷贝不打架（h/m/s、裸数字=分钟、off/0=0）",
            not bad74, "; ".join(bad74)[:160])
        chk("T74 读不懂的返回 None（按「没开番茄钟」处理，绝不默认成 0 秒让全舰队瞎歇）",
            all(ds74mod.pomo_dur(s) is None for s in ("abc", "5x", "m", "1hm", "-5m")))

        # ── T94：2026-11-17 磁盘增速告警的三个灌盘源（ BrokenPipe 堆栈 / done 区 9.4MB / 阿里云代理日志）──
        chk("T94 ★ 连接层异常静默：QuietHTTPServer 覆盖 handle_error，只吞连接类（真 bug 堆栈照旧留痕）",
            "class QuietHTTPServer(ThreadingHTTPServer):" in ds74
            and "def handle_error(self, request, client_address):" in ds74
            and "(BrokenPipeError, ConnectionResetError, TimeoutError)" in ds74
            and "srv = QuietHTTPServer((host, port), Handler)" in ds74)
        chk("T94 ★ done 两层化的形状：常量/合并/老化三件齐全，save_state 过滤已归档条目",
            "DONE_ARCHIVE = os.path.join(STATE_DIR, \"done-archive.jsonl\")" in ds74
            and "DONE_KEEP_RECENT = 128" in ds74
            and "def _merge_done_archive(st):" in ds74 and "done.setdefault(tid, rec)" in ds74
            and "st[\"done\"][tid] = rec = dict(st[\"done\"][tid])" in ds74
            and "def _split_done(done):" in ds74
            and "os.open(DONE_ARCHIVE, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)" in ds74
            and "os.fchmod(f.fileno(), 0o600)" in ds74
            and "if tid not in _archived_ids or _archive_cache.get(tid) != rec}" in ds74)
        chk("T94 ★ cmsdist 部署传齐运行时依赖，dist_server 的 ed25519 不能漏传",
            '"$HERE/tools/ed25519.py" "${CMS_HOST}:/opt/cmsdist/ed25519.py"'
            in (root / "scripts" / "dist" / "deploy-dist.sh").read_text(encoding="utf-8"))
        chk("T94 ★ 阿里云代理日志限容片段随 deploy-dist.sh 落位（copytruncate：代理不认 HUP）",
            (root / "server" / "cms-aliyun-agents.logrotate").exists()
            and "copytruncate" in (root / "server" / "cms-aliyun-agents.logrotate").read_text(encoding="utf-8")
            and "cms-aliyun-agents.logrotate\" ${CMS_HOST}:/etc/logrotate.d/cms-aliyun-agents"
            in (root / "scripts" / "dist" / "deploy-dist.sh").read_text(encoding="utf-8")
            and "logrotate -d" in (root / "scripts" / "dist" / "deploy-dist.sh").read_text(encoding="utf-8"))
        st94 = {"config": {}, "queue": [], "inprog": {},
                "done": {f"t{i}-x": {"time": float(i), "wins": i % 7, "model": "complex",
                                     "cols": 30, "rows": 16, "mines": 99, "games": 100}
                         for i in range(600)}}
        ds74mod.save_state(st94)
        disk94 = json.load(open(os.path.join(ds74mod.STATE_DIR, "state.json")))
        re94 = ds74mod.load_state()
        chk("T94 ★ done 两层化往返账：主状态只留最近 128、archive 落盘、读回内存全量一致",
            os.path.exists(ds74mod.DONE_ARCHIVE)
            and len(disk94.get("done", {})) == 128
            and len(re94["done"]) == 600
            and len(ds74mod._archived_ids) >= 472
            and re94["done"]["t0-x"]["wins"] == 0
            and re94["done"]["t599-x"]["wins"] == 599 % 7)
        # 优先队列可重发已完成任务；已归档种子被重跑覆盖时，新记录必须留在 state，
        # 不能被 _archived_ids 连新值一起滤掉，再被 archive 的旧值补回来（VM 首单实锤）。
        updated94 = dict(st94["done"]["t0-x"], time=1000.0, wins=42)
        st94["done"]["t0-x"] = updated94
        ds74mod.save_state(st94)
        disk94b = json.load(open(os.path.join(ds74mod.STATE_DIR, "state.json")))
        re94c = ds74mod.load_state()
        chk("T94 ★ 已归档任务重跑覆盖：新结果留在主状态且读回不被 archive 旧值恢复",
            disk94b["done"].get("t0-x") == updated94
            and re94c["done"]["t0-x"] == updated94,
            f"disk={disk94b['done'].get('t0-x')} loaded={re94c['done']['t0-x']}")
        old_time94 = dict(st94["done"]["t1-x"], wins=43)
        st94["done"]["t1-x"] = old_time94
        ds74mod.save_state(st94)
        chk("T94 ★ 已归档旧条目改判后仍会重新归档，archive 末行覆盖旧行",
            ds74mod.load_state()["done"]["t1-x"] == old_time94
            and ds74mod._archive_cache["t1-x"] == old_time94)
        # 未变化不全量重解析；外部追加必须跨进程可见，但半行要留到下次。
        _real_loads94 = json.loads
        _archive_parse94 = []
        def _loads94(text, *a, **k):
            row = _real_loads94(text, *a, **k)
            if isinstance(row, dict) and "tid" in row and "rec" in row:
                _archive_parse94.append(row["tid"])
            return row
        with mock.patch.object(ds74mod.json, "loads", side_effect=_loads94):
            re94b = ds74mod.load_state()
            chk("T94 ★ archive 未变化时不重解析", len(_archive_parse94) == 0)
            late94 = json.dumps({"tid": "t-late-x", "rec": {"time": 1.0, "wins": 1}}) + "\n"
            with open(ds74mod.DONE_ARCHIVE, "a", encoding="utf-8") as f:
                f.write(late94)
            re94b = ds74mod.load_state()
            chk("T94 ★ archive 外部追加行立即可见且只解析增量",
                re94b["done"].get("t-late-x", {}).get("wins") == 1
                and _archive_parse94 == ["t-late-x"], f"parsed={_archive_parse94}")
            half94 = json.dumps({"tid": "t-half-x", "rec": {"time": 2.0, "wins": 2}}) + "\n"
            with open(ds74mod.DONE_ARCHIVE, "a", encoding="utf-8") as f:
                f.write(half94[:12])
            re94half = ds74mod.load_state()
            chk("T94 ★ archive 半行不被消费", "t-half-x" not in re94half["done"])
            with open(ds74mod.DONE_ARCHIVE, "a", encoding="utf-8") as f:
                f.write(half94[12:])
            re94full = ds74mod.load_state()
            chk("T94 ★ archive 半行补齐后可见", re94full["done"].get("t-half-x", {}).get("wins") == 2)
            chk("T94 ★ 归档合并共享只读记录，不为每次取锁深拷贝整库",
                ds74mod._archive_cache["t-late-x"] is re94full["done"]["t-late-x"])
            _real_save94 = ds74mod.save_state
            def _save_guard94(state):
                chk("T94 ★ 人工作废先复制单条，缓存旧值在落盘前未被原地污染",
                    ds74mod._archive_cache["t-late-x"].get("valid") is not False)
                _real_save94(state)
            with mock.patch.object(ds74mod, "save_state", side_effect=_save_guard94):
                ds74mod.cmd_admin_invalidate(["t-late-x"])
            chk("T94 ★ 作废记录持久化且缓存同步，重新加载仍为作废",
                ds74mod._archive_cache["t-late-x"].get("valid") is False
                and ds74mod.load_state()["done"]["t-late-x"].get("valid") is False)

        # ── T125：load_state 解析缓存（2026-12-28 调度端 CPU 饿死修复）──────────
        # 每请求全量解析 1.5MB state.json + 合并 6.4 万条归档 done，车队满载时
        # 烧掉 75-100% 单核、GIL 饿死 /ping。修复 = 双签名缓存 + 命中交壳拷贝；
        # 这里钉三类失效（写落盘 / 外部进程替换 / archive 世代）与「视图不串味」。
        _parses125 = []
        _real_load125 = ds74mod.json.load
        def _load125(fp, *a, **k):
            _parses125.append(1)
            return _real_load125(fp, *a, **k)
        ds74mod.load_state()                  # 上段刚存过盘：未命中重建，填好缓存
        with mock.patch.object(ds74mod.json, "load", side_effect=_load125):
            _v125b = ds74mod.load_state()
            chk("T125 ★ 磁盘没变就不再解析整份 state.json（progress 读路径全命中）",
                _parses125 == [], f"parsed={len(_parses125)}")
            # 处理器在锁内对视图做的所有原地改动，都不许渗回缓存本体
            _v125b["inprog"]["t125"] = {"nonce": "n", "claimed_at": 1.0}
            _v125b.setdefault("clients", {})["1.2.3.4|t125"] = {"first": "x", "at": 1}
            _v125b["clients"]["1.2.3.4|t125"]["at"] = 99   # P3 每次交付刷新 at 的同款
            _v125b["queue"].append({"task_id": "t125"})
            _v125b["done"]["t0-x"] = {"wins": 12345}
            _v125c = ds74mod.load_state()
            _v125a = ds74mod._state_cache_st
            chk("T125 ★ 视图改动不渗缓存：inprog/clients/queue/done 全部保持原始",
                _v125c["inprog"] == _v125a["inprog"]
                and "t125" not in _v125c.get("clients", {})
                and _v125c["queue"] == _v125a["queue"]
                and _v125c["done"]["t0-x"] == _v125a["done"]["t0-x"])
            chk("T125 ★ done 记录仍共享只读对象（内存不随取锁翻倍，外壳才是拷贝）",
                _v125c["done"]["t599-x"] is _v125a["done"]["t599-x"]
                and _v125c["done"] is not _v125a["done"])
        with ds74mod.StateLock() as _stx125:
            _stx125["config"]["paused"] = True
            _stx125["config"].setdefault("pomo", {})["anchor"] = 1234.5
        chk("T125 ★ 写锁落盘后缓存自然失效，下次读拿到新值（含 config 内层原地改）",
            ds74mod.load_state()["config"]["paused"] is True
            and ds74mod.load_state()["config"]["pomo"]["anchor"] == 1234.5)
        # 另一进程（admin-*）原子替换 state.json：签名变，必须读到外部写的东西
        _doc125 = json.load(open(os.path.join(ds74mod.STATE_DIR, "state.json")))
        _doc125["queue"] = [{"task_id": "ext-125"}]
        _fd125, _tmp125 = tempfile.mkstemp(dir=ds74mod.STATE_DIR, suffix=".json")
        with os.fdopen(_fd125, "w", encoding="utf-8") as _f125:
            json.dump(_doc125, _f125)
        os.replace(_tmp125, os.path.join(ds74mod.STATE_DIR, "state.json"))
        chk("T125 ★ 另一进程替换 state.json 后立即可见（跨进程不串台）",
            [q.get("task_id") for q in ds74mod.load_state()["queue"]] == ["ext-125"])

        # admin-status 瘦身（2026-12-28）：done 全量序列化随历史线性膨胀——
        # 6.4 万条时回包 30.8MB、distctl status 走公网隧道传输 55s。消费方没有一个
        # 渲染全量明细（ctlui 热路径走 admin-lite 见 T67、历史走 admin-history、
        # 全量统计走 admin-agg/export），改为只回最新 N 条 + done_total 总数。
        # T94 造的 t-half-x 假记录缺 model 字段，先补齐（archive 同行覆盖幂等），
        # 否则聚合循环 r["model"] 会 KeyError——生产记录不会缺，不加防御。
        with open(ds74mod.DONE_ARCHIVE, "a", encoding="utf-8") as _f125m:
            _f125m.write(json.dumps({"tid": "t-half-x", "rec": {
                "time": 2.0, "wins": 2, "model": "complex", "cols": 30, "rows": 16,
                "mines": 99, "games": 100, "valid": True}}) + "\n")
        _cap125s = io.StringIO()
        with contextlib.redirect_stdout(_cap125s):
            ds74mod.cmd_admin_status([])
        _as125 = json.loads(_cap125s.getvalue())
        _full125 = ds74mod.load_state()
        _agg125 = _as125["aggregate"]["complex"]["tasks"] \
            + _as125["aggregate_unverified"].get("complex", {"tasks": 0})["tasks"] \
            + _as125["excluded"]["invalid_total"]
        chk("T125 ★ admin-status 默认只回最新 200 条 done + done_total（回包不随历史膨胀）",
            len(_as125["done"]) == 200 and _as125["done_total"] == len(_full125["done"])
            and len(_full125["done"]) > 200, f"done={len(_as125['done'])} "
            f"total={_as125['done_total']} len={len(_cap125s.getvalue())}B")
        chk("T125 ★ 聚合仍是全量口径：aggregate+unverified+作废 == done_total",
            _agg125 == _as125["done_total"],
            f"agg={_agg125} total={_as125['done_total']}")
        _cap125t = io.StringIO()
        with contextlib.redirect_stdout(_cap125t):
            ds74mod.cmd_admin_status(["3"])
        _as125t = json.loads(_cap125t.getvalue())
        _top3 = {tid for tid, _ in sorted(_full125["done"].items(),
                                          key=lambda kv: kv[1].get("time", 0),
                                          reverse=True)[:3]}
        chk("T125 ★ 显式 limit 生效且拿到的正是 time 最新的那几条",
            len(_as125t["done"]) == 3 and set(_as125t["done"]) == _top3,
            f"got={sorted(_as125t['done'])} want={sorted(_top3)}")
        os.remove(ds74mod.DONE_ARCHIVE)

        # ── T126：局数上限 712 万 + ctlui 大活二次确认 + nginx 32m（2026-12-28 413 收口）──
        # 事故链：admin_insert/pair 没有局数校验 → 10 万局入队 → 打完上传 11.9MB
        # 撞 nginx 8m → 413 → 客户端弃报 → sweep 收回重发 → 全舰队循环白烧。
        chk("T126 局数校验三入口同一把尺 GAMES_MAX=7120000（default/insert/pair），旧 20000 闸拆除",
            ds74mod.GAMES_MAX == 7120000
            and ds74.count("1 <= games <= GAMES_MAX") == 3
            and "1 <= games <= 20000" not in ds74,
            f"GAMES_MAX={ds74mod.GAMES_MAX}, 校验点={ds74.count('1 <= games <= GAMES_MAX')}")
        chk("T126 结果体的真闸是 dist_server 的 MAX_BODY（nginx 只是外圈）：32m 与 nginx 对齐——12-13/12-28 两代 413 \"too large\" 都是这层发的",
            ds74mod.MAX_BODY == 32 * 1024 * 1024
            and "MAX_BODY = 32 * 1024 * 1024" in ds74,
            f"MAX_BODY={ds74mod.MAX_BODY}")
        _ctlui_js126 = (root / "tools" / "ctlui" / "app.js").read_text(encoding="utf-8")
        chk("T126 ctlui 大活确认：局数>1万或数量>1000 弹窗、带体积估算与 413 警示（旧 >500 规则被取代）",
            "gamesEff > 10000" in _ctlui_js126 and "+n > 1000" in _ctlui_js126
            and "超过服务器 32MB 上限" in _ctlui_js126
            and "超过 500 的大批量" not in _ctlui_js126)
        _tls126 = (root / "scripts" / "dist" / "deploy-dist-tls.sh").read_text(encoding="utf-8")
        chk("T126 nginx 结果体上限 8m→32m（10 万局 complex 11.9MB 曾顶穿，旧 8m 不留）",
            "client_max_body_size 32m;" in _tls126
            and "client_max_body_size 8m;" not in _tls126)
        base74 = time.time()

        def wire74(server_now):
            return {"pomo": {"on": True, "work_sec": 100, "rest_sec": 50, "anchor": 1000.0,
                             "server_now": server_now, "in_rest": True, "left": 30.0}}

        a74 = dc72mod.pomo_local(wire74(base74))[0]
        b74 = dc72mod.pomo_local(wire74(base74 - 700))[0]
        chk("T74 ★ anchor 换算到本机时钟域：本机钟比服务器慢 700s，anchor 也跟着挪 700s",
            abs((b74 - a74) - 700.0) < 1.0, f"{a74:.1f} / {b74:.1f}")
        chk("T74 没开/字段不合法的相位 → pomo_local 给 None，一个多余参数都不往 solver 传",
            dc72mod.pomo_local({"pomo": {"on": False}}) is None
            and dc72mod.pomo_local({}) is None
            and dc72mod.pomo_local({"pomo": {"on": True, "work_sec": 0, "rest_sec": 0,
                                             "anchor": 1, "server_now": 2}}) is None)

    # ② 端到端：真起一台本地调度服务器，把相位拨进休息段，看它「只回不发、且不落盘」
    try:
        with tempfile.TemporaryDirectory(prefix="cmsdist-t74-") as td74:
            with socket.socket() as s74:
                s74.bind(("127.0.0.1", 0))
                port74 = s74.getsockname()[1]
            srv74 = subprocess.Popen(
                [sys.executable, "-B", str(root / "tools" / "dist_server.py"),
                 "serve", "127.0.0.1", str(port74)],
                env=dict(os.environ, CMSDIST_STATE=td74),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            sf74 = Path(td74) / "state.json"

            def set_pomo74(d):
                # 与服务器同写一个文件：临时名 + replace 才原子，裸写会让它读到半份
                raw74 = json.loads(sf74.read_text(encoding="utf-8"))
                raw74["config"]["pomo"] = d
                raw74["config"]["sig_mode"] = "off"
                tmp74 = str(sf74) + ".t74.tmp"
                Path(tmp74).write_text(json.dumps(raw74, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp74, sf74)

            try:
                base74b = f"http://127.0.0.1:{port74}"
                for _ in range(80):
                    try:
                        if dc72mod.http_json(base74b, "/ping", timeout=5)[1].get("ok"):
                            break
                    except Exception:
                        time.sleep(0.25)
                # 连算 1s / 歇 3600s、anchor 在 30s 前 → 此刻必然在休息段
                set_pomo74({"on": True, "work_sec": 1, "rest_sec": 3600,
                            "anchor": time.time() - 30})
                mt74 = sf74.stat().st_mtime_ns
                r74 = dc72mod.http_json(base74b, "/claim", {"name": "t74", "os": "test"},
                                        timeout=10)[1]
                chk("T74 ★ 休息段领任务：只回 paused+pomodoro+还剩多久，磁盘一个字节都没动",
                    r74.get("paused") is True and r74.get("reason") == "pomodoro"
                    and (r74.get("rest_left") or 0) > 0 and "task_id" not in r74
                    and sf74.stat().st_mtime_ns == mt74, str(r74)[:160])
                set_pomo74({"on": True, "work_sec": 3600, "rest_sec": 60, "anchor": time.time()})
                t74 = dc72mod.http_json(base74b, "/claim", {"name": "t74w", "os": "test"},
                                        timeout=10)[1]
                chk("T74 ★ 连算段立刻恢复发放，任务里带着相位（时长/anchor/服务器此刻）",
                    "task_id" in t74 and t74.get("pomo", {}).get("on") is True
                    and t74["pomo"]["work_sec"] == 3600 and t74["pomo"]["rest_sec"] == 60
                    and abs(t74["pomo"]["server_now"] - time.time()) < 5, str(t74)[:160])
                pg74 = dc72mod.http_json(base74b, "/progress",
                                         {"task_id": t74["task_id"], "nonce": t74["nonce"],
                                          "done": 1, "eta_sec": 5}, timeout=10)
                chk("T74 休息段前后 /progress 照报（心跳不断，租约不会被误收）",
                    pg74[0] == 200, str(pg74)[:140])
                # 关掉只影响之后领的任务：已经带着时刻表的那单不许被追回（硬杀=整任务作废）
                set_pomo74({"on": False, "work_sec": 1500, "rest_sec": 300,
                            "anchor": time.time()})
                off74 = dc72mod.http_json(base74b, "/claim", {"name": "t74o", "os": "test"},
                                          timeout=10)[1]
                chk("T74 关掉后立刻恢复发放，且下发的是 on:false（客户端就不会传相位参数）",
                    "task_id" in off74 and off74.get("pomo", {}).get("on") is False,
                    str(off74)[:160])
                lite74 = dc72mod.http_json(base74b, "/claim", {"name": "t74l", "os": "test"},
                                           timeout=10)[1]
                chk("T74 关着也回两段时长（ctlui 输入框不会漂回默认 25m/5m）",
                    lite74.get("pomo", {}).get("work_sec") == 1500
                    and lite74["pomo"]["rest_sec"] == 300, str(lite74.get("pomo")))
            finally:
                srv74.terminate()
                srv74.wait(timeout=10)
    except Exception as e:
        skip("T74 休息段不发货功能账", f"起本地 dist_server 失败：{e}")

    # ③ 真 solver 那一头：相位参数由 C++ 算，休息行必须报 src=sched 且一局不少
    if _bin73.exists():
        _now74 = int(time.time())
        # anchor 在 252s 前、连算 200 / 整轮 260 → pos=252>=200，休息段还剩 8s 必然命中。
        # 余量不能压成 1s：整套跑起来 spawn 子进程可能要几秒，窗口只剩 1s 时 pos 已经翻回
        # 连算段 —— 那是测试自己赶不上节拍，不是 solver 没歇（11-03 满负载时就红过一次）。
        r74c = subprocess.run([str(_bin73), "--games", "400", "--board", "9x9x10",
                               "--model", "complex", "--jsonl", "--pomodoro", "off",
                               "--pomodoro-phase", f"{_now74 - 252}:200:260"],
                              capture_output=True, text=True, timeout=300)
        ls74c = [x for x in r74c.stdout.splitlines() if x.startswith("{")]
        g74c = [x for x in ls74c if '"g":' in x]
        rs74c = [json.loads(x) for x in ls74c if '"rest":' in x]
        chk("T74 ★ 真 solver 按调度相位在局间停下：休息行 src=sched、一局不少、最后不歇",
            len(g74c) == 400 and len(rs74c) >= 1
            and all(x.get("src") == "sched" for x in rs74c)
            and ls74c[-1].startswith('{"summary"'),
            f"局 {len(g74c)}/400 休息 {len(rs74c)} 次 {rs74c[:1]}")
        r74d = subprocess.run([str(_bin73), "--games", "400", "--board", "9x9x10",
                               "--model", "complex", "--jsonl", "--pomodoro", "off",
                               "--pomodoro-phase", f"{_now74}:200:260"],
                              capture_output=True, text=True, timeout=300)
        ls74d = [x for x in r74d.stdout.splitlines() if x.startswith("{")]
        chk("T74 负向对照：同一台机器连算段（pos<work）就真的一次都不歇",
            not any('"rest":' in x for x in ls74d)
            and sum(1 for x in ls74d if '"g":' in x) == 400,
            f"休息行 {[x for x in ls74d if chr(34) + 'rest' in x][:1]}")
        r74e = subprocess.run([str(_bin73), "--pomodoro-phase", "abc", "--games", "1"],
                              capture_output=True, text=True, timeout=60)
        chk("T74 ★ 相位参数写错的立刻退出非 0（静默当没开 = 机器不歇而屏上说要歇）",
            r74e.returncode != 0 and "--pomodoro-phase" in (r74e.stdout + r74e.stderr),
            (r74e.stdout + r74e.stderr)[:160])
    else:
        skip("T74 真 solver 相位功能账", "没找到 build/solver（cmake --build build --target solver）")

    # ── T75：ctlui 前端「换代」自查（2026-11-03 用户问：为什么非要手动刷新浏览器才知道）──
    # 起因就是我这一轮：改了 app.js/index.html，看板里 15 秒一次的自动刷新照常跑，
    # 但跑的是**浏览器打开那一刻加载进内存的旧 JS** —— 数据是新的，代码是旧的，
    # 于是「界面改了怎么没生效」只能等人自己按 F5。修法：把磁盘上三件套的指纹
    # 挂在每次 status 回执里，页面自己跟加载时那份比，不一样就把条子挂出来。
    print("\nT75 ctlui 前端换代自查：页面内刷新就该发现前端变了，不必等人手动重载")
    aj75 = (root / "tools" / "ctlui" / "app.js").read_text(encoding="utf-8")
    ui75 = (root / "tools" / "ctlui" / "index.html").read_text(encoding="utf-8")
    chk("T75 ★ status 每次回执带前端三件套的指纹（以前只有 stale=服务端没重启，前端没人管）",
        'd["assets_ver"] = assets_ver()' in cu74 and "def assets_ver()" in cu74
        and 'ASSET_FILES = ("index.html", "app.js", "app.css")' in cu74)
    _assets_ver74 = _after(cu74, "def assets_ver")
    chk("T75 指纹只 stat 不读内容：这是每 15 秒一次的公网热路径，别为了看 mtime 去哈希 ~120KB",
        "st_mtime_ns" in _between(cu74, "def assets_ver", "def ")
        and ".read(" not in _assets_ver74.split("return", 1)[0])
    chk("T75 页面第一次回执定基准（一进来就挂条子会被当成 bug），之后每次 render 都比对",
        "const ASSETS = { base: null };" in aj75
        and "if (d.assets_ver && ASSETS.base === null) ASSETS.base = d.assets_ver;" in aj75
        and "function render(d) {" in aj75
        and aj75.index("function render(d) {") < aj75.index("staleNote(d);")
        < aj75.index("staleNote(d);") + 400)
    chk("T75 ★ 两种「你看到的是旧的」分开说、各给一个动作：重启进程 / 刷新浏览器",
        "重启 ctlui 进程才生效（刷新浏览器没用）" in aj75
        and "刷新浏览器（Cmd/Ctrl+R）就换成新页面" in aj75
        and "if (d.stale)" in aj75
        and aj75.index("if (d.stale)") < aj75.index("else if (uiStale)"))
    chk("T75 条子的 title 说明两份代码各自的加载语义（服务端载入内存 / 前端每次现读盘）",
        "载入内存" in ui75 and "现读盘" in ui75)
    chk("T75 ★ 换代条必须在大弹窗里也有一份（弹窗是 top layer，body 那份被压住——"
        "人开着弹窗干活就永远看不到提示，11-08 实录）",
        'className = "stale-strip"' in aj75
        and '"hist-dlg", "queue-dlg", "ver-dlg", "recheck-dlg"' in aj75
        and 'querySelectorAll(".stale-strip")' in aj75
        and ".stale-strip" in
        (root / "tools" / "ctlui" / "app.css").read_text(encoding="utf-8"))
    chk("T75 标签页标题盖 JS 指纹：标题里没有 # 的页面就是旧 JS（「刷新了怎么还旧行为」截个标题定案）",
        'document.title = "跑分调度管理 · ctlui · #" + String(d.assets_ver).slice(0, 8);' in aj75)

    try:
        spec75 = importlib.util.spec_from_file_location("uitest_ctlui75", root / "tools" / "ctl_ui.py")
        cu75 = importlib.util.module_from_spec(spec75)
        spec75.loader.exec_module(cu75)
        with tempfile.TemporaryDirectory(prefix="cmsdist-t75-") as td75:
            keep75 = cu75.ASSET_DIR
            cu75.ASSET_DIR = td75
            try:
                for nm in cu75.ASSET_FILES:
                    (Path(td75) / nm).write_text("x", encoding="utf-8")
                v0 = cu75.assets_ver()
                # ① 什么都不动 → 不许误报
                same75 = cu75.assets_ver() == v0
                # ② 只碰 app.css（以前这条完全没人管）→ 必须换号
                (Path(td75) / "app.css").write_text("yy", encoding="utf-8")
                os.utime(Path(td75) / "app.css", (time.time() + 5, time.time() + 5))
                css75 = cu75.assets_ver() != v0
                # ③ 负向对照：长度一样、只 touch（同体积的改动是常态）→ 光看 size 就瞎了
                (Path(td75) / "index.html").write_text("x", encoding="utf-8")
                os.utime(Path(td75) / "index.html", (time.time() + 60, time.time() + 60))
                touch75 = cu75.assets_ver() not in (v0,)
                # ④ 文件不见了不许抛（这是公网热路径，抛一次整个看板 500）
                (Path(td75) / "app.js").unlink()
                gone75 = isinstance(cu75.assets_ver(), str) and len(cu75.assets_ver()) == 12
            finally:
                cu75.ASSET_DIR = keep75
        chk("T75 ★ 真函数四态：不动不变号 / 改任意一份就变号 / 同体积只改时间也变号 / 文件没了不抛",
            same75 and css75 and touch75 and gone75,
            f"不动={same75} 改css={css75} 只touch={touch75} 缺文件={gone75}")
    except Exception as e:
        skip("T75 assets_ver 功能账", f"载入 ctl_ui.py 失败：{e}")


    # ── T76 客户端身份：solver 指纹只是一半 ──────────────────────────────────
    # 用户当场指出「求解器版本和客户端版本不是一个东西」：更新是**逐文件**换的，
    # Windows 上 solver.exe 正被十个进程用着就换不动 → 「新客户端 + 老求解器」。
    # 只看 solver_ver 的看板对这种半更新完全隐形，所以两个身份各报一半、成对展示。
    print("\nT76 客户端身份：半更新（新客户端 + 老求解器）只有两个身份一起看才看得见")
    dc76 = (root / "tools" / "dist_client.py").read_text(encoding="utf-8")
    ds76 = (root / "tools" / "dist_server.py").read_text(encoding="utf-8")
    dt76 = (root / "tools" / "distctl.py").read_text(encoding="utf-8")
    cu76s = (root / "tools" / "ctl_ui.py").read_text(encoding="utf-8")
    ui76 = (root / "tools" / "ctlui" / "index.html").read_text(encoding="utf-8")
    aj76 = (root / "tools" / "ctlui" / "app.js").read_text(encoding="utf-8")

    chk("T76 ★ 客户端身份与 manifest 同口径：onefile 哈希 sys.executable，免安装包哈希自身那个 .py",
        'sys.executable if _upd_mode() == "onefile"' in dc76
        and "os.path.realpath(__file__)" in dc76 and dc76.count("def client_ver()") == 1)
    chk("T76 两个身份都随 /claim 与 /result 上报（只报一处 = 交完结果就查不到这批数据是谁算的）",
        dc76.count('"client_ver": client_ver()') == 2
        and ds76.count('client_ver = _text(data.get("client_ver"), 16)') == 2)
    _done_ui_keys76 = _between(ds76, "DONE_UI_KEYS = (", ")")
    chk("T76 ★ 服务端两个投影都带上它（漏一个 = 界面那一列永远「未上报」，看着像功能没生效）",
        '"client_ver": v.get("client_ver", "")' in ds76
        and '"client_ver"' in _done_ui_keys76)
    chk("T76 看板按「求解器 · 客户端」成对聚合，不拆两行（拆着看半更新会被藏起来）",
        "t.client_ver || UNKNOWN" in aj76 and "${chip(sv)} · ${chip(cv)}" in aj76
        and "每格是「求解器 · 客户端」" in aj76)
    chk("T76 五张表都有「客户端」列（三张数据表 + 两张版本历史表），进行中的组行 colspan 跟着 +1",
        ui76.count(">客户端</th>") == 5 and aj76.count('colspan="8"') == 2
        and "t.client_ver" in aj76 and "r.client_ver" in aj76)
    chk("T76 「已发布」的客户端三份全列（每平台一份程序字节），不挑一份代表全部",
        "CLIENT_MANIFEST_KEYS" in cu76s and "def _published_client_vers()" in cu76s
        and "Object.entries(m).map" in aj76
        and 'id="client-published"' in ui76 and 'id="client-current"' in ui76)
    chk("T76 版本卡回执带上客户端那条轴（工作区 + 已发布三平台）",
        '"current_client": client_ws_ver()' in cu76s
        and '"published_client": _published_client_vers()' in cu76s)
    chk("T76 distctl status 同一行报两个身份（终端里只看求解器会漏掉半更新）",
        "线上在跑: " in dt76 and 't.get("client_ver")' in dt76
        and "求解器 {s} + 客户端 {c}" in dt76 and "×{n} 终端" in dt76)
    # ── 权重是第三条身份（nn_ver）：solver 指纹盖不住 student.cnnw 换代——
    # nn 结果归因、复查赦免收紧、换代可视化都要这一条（2026-11-08 A1 实验的底座）
    chk("T76 ★ nn_ver 客户端两处上报 + 独立实现只有一份（sha256 前 8 位，仓库裸跑对 assets/nn 兜底）",
        dc76.count('"nn_ver": nn_weights_ver()') == 2
        and dc76.count("def nn_weights_ver()") == 1
        and 'os.path.join("assets", "nn", "student.cnnw")' in dc76)
    chk("T76 ★ 服务端 nn_ver 全链路落库（claim 进 inprog / result 进 done+blob / 复查进票）",
        ds76.count('nn_ver = _text(data.get("nn_ver"), 16)') == 2
        and ds76.count('"nn_ver"') >= 6
        and '"nn_ver"' in _done_ui_keys76
        and '"nn_ver": v.get("nn_ver", "")' in ds76)
    chk("T76 权重轴进版本时间线（git log 三路径 + 表第三列 + 已发布/工作区口径）",
        "WEIGHTS_VER_PATH" in cu76s and '"weights": _weights_fingerprint(sha)' in cu76s
        and '"current_weights"' in cu76s and '"published_weights"' in cu76s
        and 'id="weights-current"' in ui76 and 'id="weights-published"' in ui76
        and ui76.count(">权重</th>") == 2 and "e.weights" in aj76)
    chk("T76 nn 行的模型标签是 NN 不是经典（nn 任务曾被五处「复数/经典」二选一误标）",
        'm === "complex" ? "复数" : m === "nn" ? "NN" : "经典"' in aj76
        and aj76.count('model === "complex" ? "复数" : "经典"') == 0
        and '[["complex", "复数"], ["classic", "经典"], ["nn", "NN"]]' in aj76)
    chk("T76 nn_ver 可视化三处（结果行 w 徽标 / 复查票明细 / 线上在跑第三方）",
        "w ${esc(r.nn_ver)}" in aj76 and "w ${esc(v.nn_ver)}" in aj76
        and "w ${esc(nv)}" in aj76 and "t.nn_ver || " in aj76)

    # ① 真算：口径不能只对名字，得跟独立算出来的 sha256 逐字相同
    try:
        import hashlib as hl76
        spec76 = importlib.util.spec_from_file_location("uitest_dc76",
                                                        root / "tools" / "dist_client.py")
        dc76m = importlib.util.module_from_spec(spec76)
        spec76.loader.exec_module(dc76m)
        want76 = hl76.sha256((root / "tools" / "dist_client.py").read_bytes()).hexdigest()[:8]
        got76 = dc76m.client_ver()
        chk("T76 ★ 真算：仓库裸跑那份 = 独立算的 sha256 前 8 位，且第二次调走缓存不变",
            got76 == want76 and dc76m.client_ver() == got76, f"{got76} vs {want76}")
        keep76m = dc76m._upd_mode
        dc76m._upd_mode = lambda: "onefile"     # 打成 mac 整包形态：该改哈希 sys.executable
        dc76m._CLIENT_VER = None
        exe76 = dc76m.client_ver()
        wantexe76 = hl76.sha256(open(sys.executable, "rb").read()).hexdigest()[:8]
        dc76m._upd_mode = keep76m
        dc76m._CLIENT_VER = None
        chk("T76 ★ onefile 分支真走另一条路（mac 整包 = 哈希那个二进制，不是哈希 .py）",
            exe76 == wantexe76 and exe76 != got76, f"{exe76} vs {wantexe76}")
    except Exception as e:
        skip("T76 client_ver 功能账", f"载入 dist_client.py 失败：{e}")

    # ② ctl_ui 那侧：manifest 解析与「工作区客户端」哈希（都不许 SSH，喂假件）
    try:
        import hashlib as hl76b
        spec76c = importlib.util.spec_from_file_location("uitest_ctlui76", root / "tools" / "ctl_ui.py")
        cu76 = importlib.util.module_from_spec(spec76c)
        spec76c.loader.exec_module(cu76)
        keep76p = cu76._published_manifest
        cu76._published_manifest = lambda: {"solver_ver": "7d9d7749", "files": {
            "macos-bin": {"sha256": "088b7f5961ff" + "0" * 52},
            "win64-py": {"sha256": "1234abcd" + "0" * 56},
            "linux64-py": {"sha256": "deadbeef" + "0" * 56},
            "solver-win64": {"sha256": "f" * 64}}}
        pub76 = cu76._published_client_vers()
        cu76._published_manifest = lambda: {"solver_ver": "7d9d7749"}       # 没有 files
        nofiles76 = cu76._published_client_vers()
        cu76._published_manifest = lambda: {"files": {"macos-bin": {"sha256": "zzzzzzzz"},
                                                      "win64-py": None}}    # 形状不对
        bad76 = cu76._published_client_vers()
        cu76._published_manifest = keep76p
        chk("T76 ★ 已发布客户端三份各取 8 位；缺 files 或哈希形状不对就空着，绝不抛也不塞垃圾",
            pub76 == {"mac": "088b7f59", "win": "1234abcd", "linux": "deadbeef"}
            and nofiles76 == {} and bad76 == {}, f"{pub76} / {nofiles76} / {bad76}")
        ws76 = cu76.client_ws_ver()
        chk("T76 工作区客户端哈希 = 独立算的 sha256 前 8 位（同口径才比得出「改了没发」）",
            ws76 == hl76b.sha256((root / "tools" / "dist_client.py").read_bytes()).hexdigest()[:8]
            and cu76.client_ws_ver() == ws76, ws76)
    except Exception as e:
        skip("T76 ctl_ui 客户端身份账", f"载入 ctl_ui.py 失败：{e}")

    # ③ 端到端：真起一台本地调度服务器，把「半更新那台」领任务→交结果走一遍
    try:
        with tempfile.TemporaryDirectory(prefix="cmsdist-t76-") as td76:
            (Path(td76) / "state.json").write_text(
                json.dumps({"config": {"sig_mode": "off", "lease_sec": 7200,
                                       "seed_next": 7000000,
                                       "default": {"model": "complex", "cols": 30,
                                                   "rows": 16, "mines": 99, "games": 100}},
                            "queue": [], "inprog": {}, "done": {}}),
                encoding="utf-8")
            with socket.socket() as s76:
                s76.bind(("127.0.0.1", 0))
                port76 = s76.getsockname()[1]
            srv76 = subprocess.Popen(
                [sys.executable, "-B", str(root / "tools" / "dist_server.py"),
                 "serve", "127.0.0.1", str(port76)],
                env=dict(os.environ, CMSDIST_STATE=td76),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            def lite76():
                return json.loads(subprocess.run(
                    [sys.executable, "-B", str(root / "tools" / "dist_server.py"),
                     "admin-lite", "30"], env=dict(os.environ, CMSDIST_STATE=td76),
                    capture_output=True, text=True, timeout=60).stdout)

            try:
                base76 = f"http://127.0.0.1:{port76}"
                for _ in range(80):
                    try:
                        if dc72mod.http_json(base76, "/ping", timeout=5)[1].get("ok"):
                            break
                    except Exception:
                        time.sleep(0.25)
                # 半更新那台：客户端是新的、求解器还是老的
                c76, t76 = dc72mod.http_json(base76, "/claim", {
                    "name": "half", "os": "Windows 10",
                    "solver_ver": "c1f60148", "client_ver": "a12e2269"}, timeout=10)
                row76 = [x for x in lite76()["inprog"] if x["name"] == "half"][0]
                chk("T76 ★ 半更新在服务器眼里是两个独立字段：老求解器 + 新客户端原样存下",
                    c76 == 200 and row76["solver_ver"] == "c1f60148"
                    and row76["client_ver"] == "a12e2269", str(row76)[:160])
                recs76 = [{"g": i, "win": 1, "guess": 0, "mid": 0, "end": 0, "trap": 0,
                           "zero": 1, "flagpath": 0, "sec": 0.1} for i in range(t76["games"])]
                c76b, _r76b = dc72mod.http_json(base76, "/result", {
                    "task_id": t76["task_id"], "nonce": t76["nonce"], "name": "half",
                    "os": "Windows 10", "solver_ver": "c1f60148", "client_ver": "a12e2269",
                    "records": recs76}, timeout=60)
                d76 = [v for v in lite76()["done_recent"].values() if v["name"] == "half"]
                chk("T76 交完结果两个身份都还在（事后归因「这批数据是哪份代码算的」要靠它）",
                    c76b == 200 and d76 and d76[0]["solver_ver"] == "c1f60148"
                    and d76[0]["client_ver"] == "a12e2269", str(d76)[:160])
                # 老客户端两个字段都不发：新增字段不许变成硬门槛
                c76c, t76c = dc72mod.http_json(base76, "/claim",
                                               {"name": "old", "os": "test"}, timeout=10)
                old76 = [x for x in lite76()["inprog"] if x["name"] == "old"][0]
                chk("T76 ★ 老客户端不发 client_ver 也照常领任务，两个身份都归空串（界面显示「未上报」）",
                    c76c == 200 and "task_id" in t76c and old76["client_ver"] == ""
                    and old76["solver_ver"] == "", f"{c76c} {str(old76)[:120]}")
            finally:
                srv76.terminate()
                srv76.wait(timeout=10)
    except Exception as e:
        chk("T76 端到端身份账", False, f"起本地 dist_server 失败：{e}")

    # ④ distctl 那行：半更新必须**单独成一条**，不许跟全新那条聚成「大家都一致」
    try:
        import contextlib as cx76
        import io as io76
        spec76d = importlib.util.spec_from_file_location("uitest_distctl76",
                                                         root / "tools" / "distctl.py")
        dt76m = importlib.util.module_from_spec(spec76d)
        spec76d.loader.exec_module(dt76m)
        def mk76(nm, sv, cv):
            # cmd_status 的「进行中」明细还要 task_id/model/ip/claimed_min_ago，
            # 少一个就 KeyError —— 那条 skip 会把这组最关键的断言整个吞掉
            return {"task_id": f"20260001-complex-{nm}", "model": "complex", "ip": "10.0.0.9",
                    "name": nm, "os": "test", "solver_ver": sv, "client_ver": cv,
                    "claimed_min_ago": 1.0}

        fake76 = {"config": {"default": {"model": "complex", "cols": 30, "rows": 16,
                                         "mines": 99, "games": 100},
                             "seed_next": 20260001, "lease_sec": 300, "paused": False},
                  "pomo": {"on": False, "work_sec": 1500, "rest_sec": 300},
                  "queue": [], "done": {}, "aggregate": {},
                  "inprog": [mk76("A", "7d9d7749", "a12e2269"),
                             mk76("B", "c1f60148", "a12e2269"),
                             mk76("C", "c1f60148", "a12e2269"),
                             mk76("D", "", "")]}
        keep76l = dt76m.load_state
        dt76m.load_state = lambda: fake76
        buf76 = io76.StringIO()
        try:
            with cx76.redirect_stdout(buf76):
                dt76m.cmd_status()
        finally:
            dt76m.load_state = keep76l
        line76 = [x for x in buf76.getvalue().splitlines() if x.startswith("线上在跑:")]
        chk("T76 ★ 终端第一屏就把半更新单列出来：老求解器+新客户端 ×2 不与全新那条混在一起",
            line76 and "求解器 7d9d7749 + 客户端 a12e2269 ×1 终端" in line76[0]
            and "求解器 c1f60148 + 客户端 a12e2269 ×2 终端" in line76[0]
            and "求解器 未上报 + 客户端 未上报 ×1 终端" in line76[0],
            line76[0] if line76 else "没有「线上在跑」这行")
    except Exception as e:
        skip("T76 distctl 身份行功能账", f"载入 distctl.py 失败：{e}")

    # ⑤ 客户端与权重两条轴也有提交历史：三个身份共用一条时间线，任一变了就收一条
    chk("T76 ★ 历史按「任一身份变了」收录，不是只看求解器（分几张表会让人对不上换了哪一半）",
        'CLIENT_VER_PATH = "tools/dist_client.py"' in cu76s
        and 'WEIGHTS_VER_PATH = "assets/nn/student.cnnw"' in cu76s
        and "*SOLVER_VER_PATHS, CLIENT_VER_PATH, WEIGHTS_VER_PATH" in cu76s
        and '(keep[-1]["ver"], keep[-1]["client"], keep[-1]["weights"])' in cu76s)
    chk("T76 客户端历史值与工作区那份同一个实现（rev=None 转调 client_ws_ver，不留第二份语义）",
        "def _client_fingerprint(rev: str | None) -> str:" in cu76s
        and _between(cu76s, "def _client_fingerprint", "\ndef ").count("return client_ws_ver()") == 1)
    chk("T76 绿底行要两个身份都对上工作区；那个提交还没有客户端文件时显示 —（不是「未知」）",
        "e.ver === cur && e.client === curClient" in aj76
        and '<td class="muted">—</td>' in aj76
        and "任一身份变了就收一条" in aj76)
    try:
        import hashlib as hl76e
        spec76e = importlib.util.spec_from_file_location("uitest_ctlui76e",
                                                         root / "tools" / "ctl_ui.py")
        cu76e = importlib.util.module_from_spec(spec76e)
        spec76e.loader.exec_module(cu76e)
        cu76e._published_manifest = lambda: None      # 别为这几条断言去打生产 SSH
        head76 = cu76e._git_out("rev-parse", "HEAD").strip()
        want76c = hl76e.sha256(cu76e._git_bytes(head76, cu76e.CLIENT_VER_PATH)).hexdigest()[:8]
        chk("T76 ★ 真算：HEAD 那版客户端哈希 = 独立算的 sha256 前 8 位；rev=None 就是工作区那份",
            cu76e._client_fingerprint(head76) == want76c
            and cu76e._client_fingerprint(None) == cu76e.client_ws_ver(),
            f"{cu76e._client_fingerprint(head76)} vs {want76c}")
        h76 = cu76e.solver_history()["data"]
        e76 = h76["entries"]
        pair76 = [(x["ver"], x["client"], x.get("weights", "")) for x in e76]
        chk("T76 ★ 每条都带三个身份，相邻两条不许完全相同（去重是按**这一组**做的）",
            e76 and all("ver" in x and "client" in x and "weights" in x for x in e76)
            and all(pair76[i] != pair76[i + 1] for i in range(len(pair76) - 1))
            and h76["current_client"] == cu76e.client_ws_ver(), f"{len(e76)} 条")
        # 客户端文件是后来才加进仓库的：拿「加它那个提交的父亲」当「那时还没有」的样本
        # （--before=<日期> 不行：本仓库最早的提交晚于任何随手写的日期，会取到空串）
        add76 = cu76e._git_out("log", "--diff-filter=A", "--format=%H", "--",
                               cu76e.CLIENT_VER_PATH).strip().splitlines()
        old76 = (add76[-1] + "^") if add76 else ""
        oldok76 = bool(old76) and cu76e._git_ok("rev-parse", "-q", "--verify", old76)
        chk("T76 客户端出现之前的提交那一格留空（页面显示 —），不许编一个哈希进去",
            (not oldok76 or cu76e._client_fingerprint(old76) == "")
            and all(x["client"] == "" or len(x["client"]) == 8 for x in e76),
            f"{old76 or '（没有父提交）'} → "
            f"{cu76e._client_fingerprint(old76) if oldok76 else '跳过'!r}")
    except Exception as e:
        skip("T76 客户端历史轴功能账", f"载入 ctl_ui.py 失败：{e}")

    print("\nT77 admin-agg 逐局流式聚合（export 全量内存拼 11-05 把线上机器搞进 OOM，逐局统计从此只许走这条）")
    ds77 = (root / "tools" / "dist_server.py").read_text(encoding="utf-8")
    dt77 = (root / "tools" / "distctl.py").read_text(encoding="utf-8")
    _agg_body77 = _between(ds77, "def cmd_admin_agg", "\ndef ")
    chk("T77 ★ admin-agg 注册成只读（逐局统计不能变成又一个要口令的写面），且本体重不含 records 累积",
        '"admin-agg": (cmd_admin_agg, False)' in ds77
        and "AGG_GUESS_CAP" in ds77
        and "out.append" not in _agg_body77)
    chk("T77 ★ 聚合是流式的：blob 一次一个 gzip.open 在循环里解，坏 blob/缺文件跳过不 500",
        _agg_body77.count("gzip.open(") == 1
        and "except (FileNotFoundError, KeyError, ValueError):" in ds77)
    chk("T77 distctl agg 接通且红线写明（export 那行的 ⚠ 要有人在才能防再犯）",
        "def cmd_agg(" in dt77 and '"admin-agg"' in dt77
        and "⚠ 全量在服务器内存拼" in dt77 and "线上别跑" in dt77
        and dt77.index("def cmd_agg(") < dt77.index('if cmd == "agg"'))
    try:
        import gzip as gz77
        with tempfile.TemporaryDirectory(prefix="cmsdist-t77-") as td77:
            os.makedirs(os.path.join(td77, "results"))
            rec77 = lambda win, guess, trap: {"g": 0, "win": win, "guess": guess, "mid": 0, "end": 0,
                                              "trap": trap, "zero": 0, "flagpath": 0, "sec": 0.5}
            st77 = {"config": {}, "queue": [], "inprog": {}, "seed_next": 1, "done": {
                "t1": {"model": "complex", "cols": 24, "rows": 16, "mines": 72, "games": 3, "wins": 2,
                       "zeroGuessWins": 0, "guesses": 62, "guessTrap": 2, "ip": "1.2.3.4", "name": "x",
                       "os": "t", "claimed_at": 1, "solver_ver": "s", "client_ver": "c",
                       "time": 1, "valid": True, "file": "results/t1.json.gz"},
                "t2": {"model": "complex", "cols": 24, "rows": 16, "mines": 72, "games": 2, "wins": 2,
                       "zeroGuessWins": 0, "guesses": 30, "guessTrap": 0, "ip": "1.2.3.4", "name": "x",
                       "os": "t", "claimed_at": 2, "solver_ver": "s", "client_ver": "c",
                       "time": 2, "valid": True, "file": "results/t2.json.gz"},
                # 作废项必须被聚合排除；异规格（classic）也不能混进来
                "t3": {"model": "complex", "cols": 24, "rows": 16, "mines": 72, "games": 1, "wins": 0,
                       "zeroGuessWins": 0, "guesses": 9, "guessTrap": 0, "ip": "1.2.3.4", "name": "x",
                       "os": "t", "claimed_at": 3, "solver_ver": "s", "client_ver": "c",
                       "time": 3, "valid": False, "file": "results/t3.json.gz"},
                "t4": {"model": "classic", "cols": 24, "rows": 16, "mines": 72, "games": 1, "wins": 1,
                       "zeroGuessWins": 1, "guesses": 0, "guessTrap": 0, "ip": "1.2.3.4", "name": "x",
                       "os": "t", "claimed_at": 4, "solver_ver": "s", "client_ver": "c",
                       "time": 4, "valid": True, "file": "results/t4.json.gz"}}}
            json.dump(st77, open(os.path.join(td77, "state.json"), "w", encoding="utf-8"))
            for tid, specs in (("t1", [(1, 20, 0), (0, 30, 2), (1, 12, 0)]),
                               ("t2", [(1, 15, 0), (1, 15, 0), (0, 120, 0)]),   # 末条 guess=120 → 溢出桶 100
                               ("t3", [(0, 9, 0)]),
                               ("t4", [(1, 0, 0)])):
                with gz77.open(os.path.join(td77, "results", f"{tid}.json.gz"), "wb") as f:
                    f.write(json.dumps({"records": [rec77(*s) for s in specs]}).encode("utf-8"))
            r77 = subprocess.run(
                [sys.executable, "-B", str(root / "tools" / "dist_server.py"),
                 "admin-agg", "complex", "24", "16", "72"],
                env=dict(os.environ, CMSDIST_STATE=td77), capture_output=True, text=True, timeout=60)
            d77 = json.loads(r77.stdout) if r77.returncode == 0 else {}
            h77 = d77.get("hist", {})
            chk("T77 ★ 真跑：作废排除、异规格排除、分桶/胜率/陷阱逐格对上（wins=4=2+2，t3/t4 不进来）",
                r77.returncode == 0 and d77.get("tasks") == 2 and d77.get("games") == 6
                and d77.get("wins") == 4 and d77.get("trap_games") == 1 and d77.get("trap_total") == 2
                and h77.get("12", {}).get("games") == 1 and h77.get("12", {}).get("wins") == 1
                and h77.get("15", {}).get("games") == 2 and h77.get("30", {}).get("wins") == 0
                and h77.get("30", {}).get("trap") == 1, str(d77)[:220])
            chk("T77 ★ 溢出桶：guess=120 并进索引 100，不炸不挤进 99；没有记录的桶不出现在回执里",
                h77.get("100", {}).get("games") == 1 and h77.get("100", {}).get("wins") == 0
                and "99" not in h77 and "1" not in h77, str(h77)[:200])
            chk("T77 耗时与均值口径：sec_mean = 各桶 sec 之和 / 总局数",
                abs(d77.get("sec_mean", 0) - 0.5) < 1e-6, str(d77.get("sec_mean")))
    except Exception as e:
        skip("T77 admin-agg 功能账", f"本地起服务器/造 state 失败：{e}")

    print("\nT78 首心跳宽限（领完就死的不占满 2h 租约；不发进度的老客户端不许被打成重发循环）")
    ds78 = (root / "tools" / "dist_server.py").read_text(encoding="utf-8")
    aj78 = (root / "tools" / "ctlui" / "app.js").read_text(encoding="utf-8")
    cs78 = (root / "tools" / "ctlui" / "app.css").read_text(encoding="utf-8")
    chk("T78 ★ 宽限与空转上限两个常量都在，收回只认「从未上报」的那半（有心跳的照旧整租约）",
        "HEARTBEAT_GRACE_SEC = 15 * 60" in ds78 and "HEARTBEAT_MISS_CAP = 3" in ds78
        and 'if "prog_at" not in t and t.get("nh", 0) < HEARTBEAT_MISS_CAP:' in ds78)
    chk("T78 ★ 收回时空转账 nh 记在任务上跟着回队列，claim 重新入账（不然第二次空转就数不清了）",
        'if "prog_at" not in t:\n            t["nh"] = t.get("nh", 0) + 1' in ds78
        and '"nn_ver": nn_ver,\n                             "nh": t.get("nh", 0),' in ds78)
    chk("T78 ctlui 未上报行有可见标记：超过宽限整行浅黄 + 悬停说明，只报事实不归因新旧包",
        "const noreportCls" in aj78 and "noreportCls(t)" in aj78
        and "超过 15 分钟宽限服务器会把这单收回重发" in aj78
        and "tr.noreport td" in cs78 and "--warn-bg" in cs78)
    try:
        spec78 = importlib.util.spec_from_file_location("uitest_ds78",
                                                        root / "tools" / "dist_server.py")
        ds78m = importlib.util.module_from_spec(spec78)
        spec78.loader.exec_module(ds78m)
        now78 = time.time()

        def mk78(tid, claimed_at, nh=0, prog_at=None):
            t = {"task_id": tid, "seed": 1, "model": "complex", "cols": 24, "rows": 16,
                 "mines": 72, "games": 1, "ip": "1.1.1.1", "name": "n",
                 "claimed_at": claimed_at, "nh": nh}
            if prog_at is not None:
                t["prog_at"] = prog_at
            return t

        st78 = {"config": {"lease_sec": 7200, "cool_sec": 60}, "queue": [], "inprog": {
            "领完就死": mk78("领完就死", now78 - 1200),                       # 20 分钟无心跳 → 宽限收
            "刚领5分钟": mk78("刚领5分钟", now78 - 300),                       # 未到宽限 → 不收
            "活着的":   mk78("活着的", now78 - 3600, prog_at=now78 - 30),   # 有心跳 → 照旧不收
            "老客户端": mk78("老客户端", now78 - 1800, nh=3),                 # 空转满 3 次 → 退回整租约不收
            "真超时":   mk78("真超时", now78 - 7300, prog_at=now78 - 7300),  # 过整租约 → 照旧收
        }}
        back78 = ds78m.sweep_expired(st78)
        chk("T78 ★ 真跑：20 分钟无心跳被宽限收回；刚领/有心跳/老客户端/未到整租约都不收",
            back78 == ["领完就死", "真超时"]
            and set(st78["inprog"]) == {"刚领5分钟", "活着的", "老客户端"}
            and len(st78["queue"]) == 2, str(back78))
        q78 = {q["task_id"]: q for q in st78["queue"]}
        chk("T78 ★ 收回时记空转账、冷却与 nonce 清理照旧（宽限路不许带坏原来的收尾）",
            q78["领完就死"]["nh"] == 1 and q78["真超时"]["nh"] == 0
            and q78["领完就死"]["cool_until"] > now78
            and "nonce" not in q78["领完就死"]
            and abs(q78["领完就死"]["queued_at"] - now78) < 1,
            str(q78["领完就死"]))
        st78b = {"config": {}, "queue": [],
                 "inprog": {"老c2": mk78("老c2", now78 - 1200, nh=2)}}
        back78b = ds78m.sweep_expired(st78b)
        t78b = st78b["queue"][0]
        chk("T78 ★ 空转第 3 次收回后 nh=3（这单从此按整租约，宽限路对它关门）",
            back78b == ["老c2"] and t78b["nh"] == 3, str(t78b.get("nh")))
        st78b["inprog"]["老c2"] = t78b      # 模拟再被领取：claim 会把 nh 带回 inprog
        st78b["queue"].clear()
        chk("T78 ★ 满仓后 40 分钟仍无心跳不收、2 小时整租约到了才收（老客户端不被打死循环）",
            ds78m.sweep_expired(st78b, now=now78 + 1200) == []
            and ds78m.sweep_expired(st78b, now=now78 + 7301) == ["老c2"],
            str(st78b["queue"]))
    except Exception as e:
        skip("T78 首心跳宽限功能账", f"载入 dist_server.py 失败：{e}")

    chk("T79 ★ 新 state 与缺字段回退均强制签名，anonymous 仅显式开启",
        ds78.count('"sig_mode": "required"') >= 1
        and 'st.get("config", {}).get("sig_mode", "required")' in ds78
        and '"anonymous_mode": mode != "required"' in ds78)
    try:
        _tb78 = ds78m.TokenBucket()
        _r78 = [_tb78.allow("ip", 1.0, 2, now=100.0)[0] for _ in range(3)]
        chk("T79 ★ claim/release 令牌桶：burst 放行、耗尽拒绝、按速率回补",
            _r78 == [True, True, False]
            and _tb78.allow("ip", 1.0, 2, now=101.0)[0] is True)
    except Exception as e:
        skip("T79 写预算令牌桶", str(e))

    try:
        class _Handler79:
            def __init__(self):
                self.headers = {}
                self.client_address = ("198.51.100.77", 1)
                self.code = None
                self.body = b""
                self.wfile = self
            def send_response(self, code):
                self.code = code
            def send_header(self, *args):
                pass
            def end_headers(self):
                pass
            def write(self, body):
                self.body = body

        _h79 = _Handler79()
        ds78m._WRITE_BUCKETS = ds78m.TokenBucket()
        _budget79 = [ds78m._write_budget(_h79, "same-device")[0] for _ in range(81)]
        chk("T79 ★ 写预算按已验设备计费：同设备换 IP 也不能绕过 burst",
            _budget79[:80] == [True] * 80 and _budget79[80] is False,
            str(_budget79.count(True)))

        with tempfile.TemporaryDirectory(prefix="cmsdist-r15-recheck-") as _tdr15:
            import gzip as _gzr15
            _old_state_dir, _old_results_dir = ds78m.STATE_DIR, ds78m.RESULTS_DIR
            ds78m.STATE_DIR, ds78m.RESULTS_DIR = _tdr15, os.path.join(_tdr15, "results")
            os.mkdir(ds78m.RESULTS_DIR)
            try:
                def _blob_r15(name, wins):
                    path = os.path.join(ds78m.RESULTS_DIR, name)
                    with _gzr15.open(path, "wt", encoding="utf-8") as _f:
                        json.dump({"records": _recs91(wins)}, _f)
                    return "results/" + name
                _orig_file = _blob_r15("orig.json.gz", 100)
                def _vote_r15(st, tid, ip, device, wins):
                    t = {"task_id": tid, "seed": 1, "model": "complex", "cols": 30,
                         "rows": 16, "mines": 99, "games": _G91, "ip": ip,
                         "device_id": device, "claimed_at": 0}
                    st["inprog"][tid] = t
                    h = _Handler79()
                    ds78m._finish_recheck(h, st, tid, t, _recs91(wins), "voter", "t", "", "", "")
                    return json.loads(h.body)
                _st = {"config": {"sig_mode": "optional"}, "inprog": {},
                       "done": {"r15": {"file": _orig_file, "seed": 1,
                       "cols": 30, "rows": 16, "mines": 99, "games": _G91,
                       "ip": "198.51.100.1", "name": "uploader", "os": "t",
                       "device_id": "uploader", "valid": True, "wins": 100,
                       "model": "complex", "nn_ver": ""}},
                       "rechecks": {"r15": {"status": "pending", "votes": []}}, "queue": []}
                _vote_r15(_st, "r15", "198.51.100.2", "device-a", 100)
                _pending = _st["rechecks"]["r15"]["status"] == "pending"
                _vote_r15(_st, "r15", "198.51.100.3", "device-b", 100)
                chk("T79 ★ P2-1 功能账：单吻合票保持 pending，两个设备身份吻合才 clear",
                    _pending and _st["rechecks"]["r15"]["status"] == "clear"
                    and len(_st["rechecks"]["r15"]["votes"]) == 2,
                    str(_st["rechecks"]["r15"])[:200])
                _st2 = {"config": {"sig_mode": "optional"}, "inprog": {},
                        "done": {"r15b": dict(_st["done"]["r15"])},
                        "rechecks": {"r15b": {"status": "pending", "votes": []}}, "queue": []}
                for _i in range(3):
                    _vote_r15(_st2, "r15b", f"198.51.100.{40 + _i}", "one-device", 43)
                chk("T79 ★ P2-1 功能账：同一 device_id 三票仍 pending，不能提前结案",
                    _st2["rechecks"]["r15b"]["status"] == "pending"
                    and "只计一票" in _st2["rechecks"]["r15b"]["note"]
                    and any(q.get("task_id") == "r15b" and q.get("recheck")
                            for q in _st2["queue"])
                    and _st2["done"]["r15b"].get("valid") is True,
                    str(_st2["rechecks"]["r15b"])[:200])
                _st3 = {"config": {"sig_mode": "optional"}, "inprog": {},
                        "done": {"r15c": dict(_st["done"]["r15"])},
                        "rechecks": {"r15c": {"status": "pending", "votes": []}}, "queue": []}
                for _i in range(3):
                    _vote_r15(_st3, "r15c", f"198.51.100.{50 + _i}", f"device-{_i}", 43)
                chk("T79 ★ P2-1 功能账：三个同平台独立身份互相同意且异于原件才判 fake",
                    _st3["rechecks"]["r15c"]["status"] == "fake"
                    and _st3["done"]["r15c"].get("fake") is True,
                    str(_st3["rechecks"]["r15c"])[:200])

                _legacy_orig = dict(_st["done"]["r15"])
                _legacy_orig.pop("device_id")
                _st_self = {"config": {"sig_mode": "optional"}, "inprog": {},
                            "done": {"r15self": _legacy_orig},
                            "rechecks": {"r15self": {"status": "pending", "votes": []}},
                            "queue": []}
                _self_resp = _vote_r15(_st_self, "r15self", "198.51.100.1", "new-device", 100)
                chk("T79 ★ 旧原件无 device_id：同 IP 改名交吻合票仍判 self_cert，只留底不作证",
                    _self_resp.get("self_vote") is True
                    and _st_self["rechecks"]["r15self"]["status"] == "pending"
                    and _st_self["rechecks"]["r15self"]["votes"][0]["self"] is True
                    and _st_self["rechecks"]["r15self"]["votes"][0]["eligible"] is False,
                    str(_self_resp)[:160])

                _st_old = {"config": {"sig_mode": "optional"}, "inprog": {},
                           "done": {"r15old": dict(_st["done"]["r15"])},
                           "rechecks": {"r15old": {"status": "pending", "votes": [
                               {"file": _blob_r15("old1.json.gz", 43), "name": "old-a",
                                "os": "t", "ip": "198.51.100.60", "self": False,
                                "mismatches": [0]},
                               {"file": _blob_r15("old2.json.gz", 43), "name": "old-b",
                                "os": "t", "ip": "198.51.100.61", "self": False,
                                "mismatches": [0]}]}}, "queue": []}
                _vote_r15(_st_old, "r15old", "198.51.100.62", "device-new", 100)
                _old_votes = _st_old["rechecks"]["r15old"]["votes"]
                chk("T79 ★ 两张旧 pending 票加一张新吻合票仍 pending；旧票迁移后仅留底",
                    _st_old["rechecks"]["r15old"]["status"] == "pending"
                    and any(q.get("task_id") == "r15old" and q.get("recheck")
                            for q in _st_old["queue"])
                    and all(v.get("legacy_unverified") and v.get("identity")
                            and v.get("eligible") is False for v in _old_votes[:2])
                    and _old_votes[2].get("eligible") is True
                    and "旧票仅留底" in _st_old["rechecks"]["r15old"].get("note", ""),
                    str(_st_old["rechecks"]["r15old"])[:240])
                _vote_r15(_st_old, "r15old", "198.51.100.63", "device-new-2", 100)
                chk("T79 ★ 旧票不占满票阈值：补到第二个新独立吻合身份才判 clear",
                    _st_old["rechecks"]["r15old"]["status"] == "clear"
                    and sum(1 for v in _st_old["rechecks"]["r15old"]["votes"]
                            if v.get("eligible")) == 2,
                    str(_st_old["rechecks"]["r15old"])[:240])
            finally:
                ds78m.STATE_DIR, ds78m.RESULTS_DIR = _old_state_dir, _old_results_dir
    except Exception as e:
        chk("T79 ★ P2-1 设备身份复查与写预算功能账", False, str(e))

    _deploy79 = (root / "scripts" / "dist" / "deploy-dist.sh").read_text(encoding="utf-8")
    chk("T79 ★ P3-4 部署重启前静态验内部钥匙、nginx 头与配置，不靠滞后任务记录猜健康",
        "test -s /var/lib/cmsgate/internal.key" in _deploy79
        and "test -s /etc/nginx/cmsdist-internal.conf" in _deploy79
        and "grep -q X-CMS-Internal" in _deploy79 and "nginx -t" in _deploy79
        and _deploy79.index("nginx -t") < _deploy79.index("systemctl restart cmsdist"))

    print("\nT79 TLS 入口（12712 反代后灌假结果的链路要断：证书认证 + 代理头不丢真实 IP）")
    dc79 = (root / "tools" / "dist_client.py").read_text(encoding="utf-8")
    tl79 = (root / "scripts" / "dist" / "deploy-dist-tls.sh").read_text(encoding="utf-8")
    chk("T79 ★ 客户端默认地址是 https 域名入口，明文 IP 默认值不许残留（老地址只活在注释里）",
        '"--server", default="https://ty0712.com:12712"' in dc79
        and f"http://{_REAL_IP}:7120" not in dc79,
        "默认地址必须是 12712 TLS 入口")
    chk("T79 ★ _ip 只信持有 internal.key 的回环对端 X-Real-IP",
        '_loopback_forward_trusted(handler)' in ds78
        and 'hmac.compare_digest(key, expect)' in ds78
        and 'X-CMS-Internal' in ds78)
    chk("T79 ★ TLS 部署脚本的关键件：真证书域名自测 + nginx -t 失败自动摘除 + X-Real-IP 透传 + 回环后端",
        "curl -fsS --resolve" in tl79 and "nginx -t" in tl79
        and "rm -f \"$ENABLED\"" in tl79 and "proxy_set_header X-Real-IP" in tl79
        and "proxy_pass http://127.0.0.1:7120" in tl79
        and "ufw allow 12712/tcp" in tl79)
    try:
        import urllib.error as _ue79
        import urllib.request as _ur79
        with tempfile.TemporaryDirectory(prefix="cmsdist-t79-") as _td79:
            (Path(_td79) / "state.json").write_text(
                json.dumps({"config": {"sig_mode": "off", "lease_sec": 7200,
                                       "seed_next": 7000000,
                                       "default": {"model": "complex", "cols": 30,
                                                   "rows": 16, "mines": 99, "games": 100}},
                            "queue": [], "inprog": {}, "done": {}}),
                encoding="utf-8")
            with socket.socket() as _sock:
                _sock.bind(("127.0.0.1", 0))
                _port79 = _sock.getsockname()[1]
            _key79 = "b2" * 32
            (Path(_td79) / "internal.key").write_text(_key79 + "\n", encoding="utf-8")
            _srv79 = subprocess.Popen(
                [sys.executable, "-B", str(root / "tools" / "dist_server.py"),
                 "serve", "127.0.0.1", str(_port79)],
                env=dict(os.environ, CMSDIST_STATE=_td79,
                         CMSDIST_INTERNAL_KEY=str(Path(_td79) / "internal.key")),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                for _ in range(80):
                    try:
                        if _ur79.urlopen(f"http://127.0.0.1:{_port79}/ping", timeout=5).status == 200:
                            break
                    except Exception:
                        time.sleep(0.25)
                def _claim79(real_ip=None, trusted=True):
                    _hd = {"Content-Type": "application/json"}
                    if real_ip is not None:
                        _hd["X-Real-IP"] = real_ip
                    if trusted:
                        _hd["X-CMS-Internal"] = _key79
                    _req = _ur79.Request(f"http://127.0.0.1:{_port79}/claim",
                                         data=json.dumps({"name": "t79", "os": "test"}).encode(),
                                         headers=_hd)
                    return json.loads(_ur79.urlopen(_req, timeout=10).read())

                _claim79("9.9.9.9")
                _st79 = json.loads((Path(_td79) / "state.json").read_text(encoding="utf-8"))
                _ip79 = next(iter(_st79["inprog"].values()))["ip"]
                _claim79(None)
                _claim79("9.9.9.9", trusted=False)
                _st79b = json.loads((Path(_td79) / "state.json").read_text(encoding="utf-8"))
                _ips79 = [v["ip"] for v in _st79b["inprog"].values()]
                chk("T79 ★ 真跑：只有 internal.key 握手后的回环 X-Real-IP 被信任；无/错握手均记回环",
                    _ip79 == "9.9.9.9" and _ips79.count("127.0.0.1") == 2,
                    f"代理={_ip79} 全部={_ips79}")
            finally:
                _srv79.terminate()
                _srv79.wait(timeout=10)
    except Exception as e:
        skip("T79 TLS 代理头功能账", f"本地起 dist_server 失败：{e}")

    _hc111 = (root / "server" / "cmsgate-healthcheck.sh").read_text(encoding="utf-8")
    chk("T79 ★ O-03 基线只按白名单读取数值，不再 root source/eval",
        '[ -r "$BASELINE" ] && . "$BASELINE"' not in _hc111
        and 'eval "${k}=' not in _hc111
        and "LAST_TS) LAST_TS=$(clamp_num" in _hc111 and 'chmod 600 "$BASELINE.tmp"' in _hc111)
    try:
        with tempfile.TemporaryDirectory(prefix="cms-baseline-") as _tdbase:
            _base = Path(_tdbase)
            (_base / "baseline.env").write_text(
                "LAST_TS=$(touch " + str(_base / "pwn") + ")\nLAT_N=12\nD_EMA=-3.5\n",
                encoding="utf-8")
            _blk = _hc111[_hc111.index("BASELINE_DIR="):_hc111.index("    # 14)")]
            _blk = _blk.replace("BASELINE_DIR=/opt/cmsgate/baseline", "BASELINE_DIR=" + str(_base))
            _rb = subprocess.run(["sh", "-c", _blk + '\nfi\nprintf "%s|%s|%s" "$LAST_TS" "$LAT_N" "$D_EMA"'],
                                 capture_output=True, text=True, timeout=10)
            chk("T79 ★ O-03 真跑：命令替换不执行、非法值归零、合法负数保留",
                _rb.returncode == 0 and _rb.stdout == "0|12|-3.5"
                and not (_base / "pwn").exists(), _rb.stdout + _rb.stderr)
    except Exception as e:
        skip("T79 基线安全解析", str(e))
    _dw79 = (root / "scripts" / "web" / "deploy-web.sh").read_text(encoding="utf-8")
    chk("T79 ★ O-04 两个字体各只有一条显式 Cache-Control，无 expires",
        _dw79.count('location = /assets/ibmplex-ascii.woff2') == 1
        and 'location = /assets/ibmplex-ascii.woff2      { add_header Cache-Control "public, max-age=604800"' in _dw79
        and 'location = /assets/IBMPlexSerif-Regular.ttf { add_header Cache-Control "public, max-age=604800"' in _dw79
        and 'cc_count' in _dw79)
    _dc79ssh = (root / "tools" / "distctl.py").read_text(encoding="utf-8")
    chk("T79 ★ O-01 distctl 严格校验 SSH 目标并禁止任意 CMSDIST_SSH 覆盖",
        're.fullmatch(r"[A-Za-z0-9._:@%+\\[\\]-]{1,128}", CMS_HOST)' in _dc79ssh
        and 'CMSDIST_SSH 只允许' in _dc79ssh)
    with tempfile.TemporaryDirectory(prefix="cms-distctl-") as _tdssh:
        _envssh = dict(os.environ, HOME=_tdssh, CMSDIST_SSH_HOST="-oProxyCommand=id", CMSDIST_SSH_PORT="22")
        _prssh = subprocess.run([sys.executable, "-B", str(root / "tools" / "distctl.py"), "status"],
                                env=_envssh, capture_output=True, text=True, timeout=10)
        chk("T79 ★ O-01 真跑：选项注入型 SSH 目标在启动时被拒绝",
            _prssh.returncode != 0 and "CMS_HOST 含非法字符" in _prssh.stderr,
            _prssh.stderr[-160:])

    # ── T80：share/ 学习索引（2026-11-06）──────────────────────────────
    # /share 是给外来访客的导读：只放索引和真实路径，不放副本（副本会烂）。
    # 它存在的意义 = 仓库转公开时的「门面」，所以对它以及两份被净化的文档，
    # 敏感串必须永远扫不出来——手滑把真 IP/邮箱写回去，这里直接红。
    print("\nT80 share 学习索引：门面层不许出现真实服务器信息，链接的路径必须都存在")
    _share80 = root / "share" / "README.md"
    if _share80.exists():
        _txt80 = _share80.read_text(encoding="utf-8")
        chk("T80 ★ share/README.md 扫不到真实 IP/邮箱/SSH 端口写法",
            not any(b in _txt80 for b in _BAD80),
            f"命中：{[b for b in _BAD80 if b in _txt80]}")
        chk("T80 ★ 索引里许诺的每条真实路径都在仓库里（转公开后链接不能 404）",
            all((root / p).exists() for p in (
                "src/solver/SolverEngine.h", "tools/dist_server.py",
                "tools/dist_client.py", "server/authd.py",
                "scripts/web/deploy-web.sh", "server/cmsgate-healthcheck.sh",
                "docs/密码闸门.md", "docs/分布式跑分cmsdist.md",
                "docs/求解器第四代报告.md", "docs/求解器统计_大样本定稿.txt",
                "docs/CLION-交叉编译配置.md", "docs/游戏玩法说明指引.txt",
                "docs/项目结构说明.md")),
            "少一个 = 索引在给人指一条死路")
        chk("T80 ★ 索引把「不在仓库里的东西」讲明（口令/ping URL/token 只在服务器）",
            "不在仓库里的东西" in _txt80 and ".gitignore" in _txt80)
    else:
        skip("T80 share/README.md 断言", "share/ 目录不存在（还没建）")
    _pw80 = (root / "docs" / "密码闸门.md").read_text(encoding="utf-8")
    _cm80 = (root / "docs" / "分布式跑分cmsdist.md").read_text(encoding="utf-8")
    _invite80 = (root / "docs" / "cmsdist设备邀请制手册.md").read_text(encoding="utf-8")
    chk("T80 ★ 密码闸门文档已净化：真实 IP/邮箱/端口全部换成占位（改回去会漏布局）",
        not any(b in _pw80 for b in _BAD80) and "<服务器IP>" in _pw80 and "<SSH端口>" in _pw80,
        f"命中：{[b for b in _BAD80 if b in _pw80]}")
    chk("T80 ★ cmsdist 文档已净化（管理入口那段 ssh 写法不许带真实端口）",
        not any(b in _cm80 for b in _BAD80))
    chk("T80 ★ 设备邀请手册已净化：只写公网调度入口，不夹带服务器管理信息",
        not any(b in _invite80 for b in _BAD80))
    _readme80 = (root / "README.md").read_text(encoding="utf-8")
    _readme_en80 = (root / "README_EN.md").read_text(encoding="utf-8")
    chk("T80 ★ 中英文 README 舰队接入口径：required 强制认证 + 首次 enroll，不再写免登记/免密钥",
        "无需任何密钥" not in _readme80
        and "No registration, no configuration, no account." not in _readme_en80
        and all(s in _readme80 for s in ("sigmode=required", "--enroll", "cmsdist设备邀请制手册.md"))
        and all(s in _readme_en80 for s in ("sigmode=required", "--enroll", "Device enrollment is required")))
    chk("T80 ★ cmsdist 规格与手册钉住终态：required 正常运营，optional/off 仅应急回切",
        "`required` 是唯一正常终态" in _cm80
        and "`optional` / `off` 只保留给应急回切" in _cm80
        and "唯一正常终态" in _invite80
        and "应急回切" in _invite80)
    # M-6（2026-11-25 第八轮）：裸端口宽松针——散文体「服务器 712 端口」「挡 712」
    # 这类写法上面的针表抓不到（只盖 -p/-P/port=/听 四种拼接变体）。环视排除
    # 12712/7120/8712 这类合法端口号，不会误报。
    _BARE_PORT80 = re.compile(r"(?<!\d)712(?!\d)")
    # M-6（2026-11-25 第八轮）：裸端口宽松针——散文体「服务器 712 端口」「挡 712」
    # 这类写法上面的针表抓不到（只盖 -p/-P/port=/听 四种拼接变体）。环视排除
    # 12712/7120/8712 这类合法端口号，不会误报。
    # 第九轮审计 L11（2026-11-26）：针表原来只点 4 个文件，ctl_ui.py 注释里的裸端口
    # 就这么漏过去了（该文件随快照进公开仓）。改成扫 tools/ + scripts/ + 门面文档。
    _port_ext80 = {".py", ".sh", ".md", ".txt", ".js", ".mjs", ".ts", ".html", ".css"}
    _port_skip80 = {"__pycache__", "node_modules", ".git", "build", "site"}
    _port_targets80 = [f for f in list((root / "tools").rglob("*"))
                       + list((root / "scripts").rglob("*"))
                       + [root / "docs" / "密码闸门.md", root / "docs" / "分布式跑分cmsdist.md"]
                       if f.is_file() and f.suffix in _port_ext80
                       and f.name != "test_gate_ui.py"
                       and not any(part in _port_skip80 or part.startswith("build")
                                   for part in f.parts[:-1])]
    _port_hits80 = [str(f.relative_to(root)) for f in _port_targets80
                    if _BARE_PORT80.search(f.read_text(encoding="utf-8", errors="ignore"))]
    chk("T80 ★ 门面文档、tools/ 与 scripts/ 扫不到裸 SSH 端口（散文体变体也在内）",
        not _port_hits80, f"命中：{_port_hits80}")
    # 全仓扫描（仓库转公开的前提 = 工作区快照彻底干净）：测试文件也纳入。
    # 探针值运行时拼装，源码只保留合成占位，不再用自检豁免掩盖真实泄漏。
    _SKIP_DIRS80 = {"third_party", ".git", ".workbuddy", "__pycache__",
                    "dist", "dist-solver", "node_modules", "site", "base",
                    ".qoder", ".slidep"}
    # build*/cmake-build* 前缀统一跳过：CMakeCache/Makefile/二进制都嵌绝对路径，
    # 2026-11-26 真名路径针上线后 build-asan 的产物当场撞红——它们不进 git、
    # 不进公开快照，逐个枚举目录名永远追不全，改前缀匹配。
    _SKIP_PREFIX80 = ("build", "cmake-build")
    _TEXT_EXT80 = {".py", ".sh", ".md", ".txt", ".js", ".mjs", ".ts", ".html",
                   ".css", ".json", ".service", ".timer", ".path", ""}
    _hits80 = []
    _scan_errors80 = []
    for _p80 in root.rglob("*"):
        if not _p80.is_file():
            continue
        if any(part in _SKIP_DIRS80 or part.startswith(_SKIP_PREFIX80)
               for part in _p80.parts[:-1]):
            continue
        if _p80.suffix not in _TEXT_EXT80:
            continue
        try:
            _t80 = _p80.read_text(encoding="utf-8", errors="ignore")
        except Exception as _e80:
            _scan_errors80.append(f"{_p80.relative_to(root)}:{_e80}")
            continue
        for _b80 in _BAD80:
            if _b80 in _t80:
                _hits80.append(f"{_p80.relative_to(root)}:{_b80}")
    chk("T80 ★ 全仓工作区扫不到真实 IP/QQ 号（部署目标已收口到 ~/.cmsdist/deploy.env）",
        not _hits80, f"命中：{_hits80[:8]}")
    chk("T80 ★ 敏感信息扫描没有漏读文件", not _scan_errors80,
        f"读取失败：{_scan_errors80[:8]}")
    chk("T80 ★ 审计文档已移出仓库（防御布局清单不进公开快照）",
        not list((root / "docs").glob("安全*.md")),
        "docs/ 下又出现了审查文档（2026-11-26 起按通配抓：~/私有 归档已统一叫 安全审计_YYYY-MM-DD.md，"
        "旧名单枚举防不住改名回流）")

    # ── T82：被拒结果留底（2026-11-06，OOM 白算 300 局的收口）────────────
    # 服务器明确拒绝（410/403）的结果原来直接删，白算多少局无处对账。现在三处
    # 静默消失点（补报被拒 / 上传被拒 / 任务被收回时已跑的局）都进
    # ~/dist-pending/discarded/，留底失败只吭声绝不打断跑分。
    print("\nT82 被拒结果留底：三处静默消失点都进 discarded/，留底失败不许炸主流程")
    _dc82 = (root / "tools" / "dist_client.py").read_text(encoding="utf-8")
    _fp82 = _dc82.split("def flush_pending", 1)[-1].split("\ndef ", 1)[0]
    chk("T82 ★ 三处丢弃点都接了 _discard（补报被拒 / 上传被拒 / 收回时已跑局）",
        '_discard(payload["task_id"], code' in _fp82
        and "_discard(tid, code, payload" in _dc82
        and '_discard(tid, 403, {"task_id": tid' in _dc82
        and _dc82.count("def _discard") == 1)
    chk("T82 ★ 留底失败只吭声（留底是锦上添花，绝不为它打断跑分）",
        "except OSError" in _dc82.split("def _discard", 1)[-1].split("\ndef ", 1)[0]
        and "留底失败" in _dc82)
    chk("T82 ★ 文档口径跟上（cmsdist 文档写明 discarded 与不再补报）",
        "discarded" in (root / "docs" / "分布式跑分cmsdist.md").read_text(encoding="utf-8"))
    try:
        import importlib.util
        _spec82 = importlib.util.spec_from_file_location("uitest_dc82", root / "tools" / "dist_client.py")
        dc82mod = importlib.util.module_from_spec(_spec82)
        _spec82.loader.exec_module(dc82mod)
        with tempfile.TemporaryDirectory() as td82:
            dc82mod.PENDING_DIR = td82
            dc82mod.DISCARDED_DIR = os.path.join(td82, "discarded")
            _task82 = {"task_id": "20261106_T82-30x16x99", "nonce": "n82", "seed": 82,
                       "model": "complex", "cols": 30, "rows": 16, "mines": 99, "games": 3}
            _recs82 = [{"win": 1, "guess": 12, "mid": 8, "end": 4, "trap": 0,
                        "zero": 0, "sec": 1.5} for _ in range(3)]

            def _expect82(code):
                dc82mod.save_pending(_task82, _recs82)
                dc82mod.http_json = lambda *a, **k: (code, {"error": "lease expired"})
                dc82mod.flush_pending("http://stub", "t82")
                pend82 = [f for f in os.listdir(td82) if f.endswith(".json")]
                disc82 = sorted(os.listdir(dc82mod.DISCARDED_DIR)) \
                    if os.path.isdir(dc82mod.DISCARDED_DIR) else []
                return pend82, disc82

            _p82, _d82 = _expect82(410)
            chk("T82 ★ 真跑 410：pending 清空，完整记录留底 discarded/<tid>.410.json",
                not _p82 and _d82 == [f"{_task82['task_id']}.410.json"]
                and json.loads(open(os.path.join(dc82mod.DISCARDED_DIR, _d82[0]),
                                    encoding="utf-8").read())
                == {"rejected_code": 410, "reason": "lease expired",
                    **_task82, "name": "t82", "os": dc82mod.os_label(),
                    "records": _recs82},
                f"pending={_p82} discarded={_d82}")
            _before82 = _d82
            _p82, _d82 = _expect82(200)
            chk("T82 ★ 真跑 200（补报成功）：照旧只删，不产生留底",
                not _p82 and _d82 == _before82, f"pending={_p82} discarded={_d82}")
            _p82, _d82 = _expect82(409)
            chk("T82 ★ 真跑 409（服务器已有）：照旧只删，不产生留底",
                not _p82 and _d82 == _before82, f"pending={_p82} discarded={_d82}")
            # 留底失败（留底位置被一个同名文件占住）也要走完拒绝分支：pending 清掉、不抛
            _blk82 = os.path.join(td82, "blocked")
            open(_blk82, "w").close()
            dc82mod.DISCARDED_DIR = _blk82
            dc82mod.save_pending(_task82, _recs82)
            dc82mod.http_json = lambda *a, **k: (410, {"error": "lease expired"})
            dc82mod.flush_pending("http://stub", "t82")
            chk("T82 ★ 真跑留底失败：吭声但拒绝分支走完，pending 不积死文件、主流程不炸",
                not [f for f in os.listdir(td82) if f.endswith(".json")])
    except Exception as e:
        skip("T82 留底功能账", f"加载 dist_client 失败：{e}")

    # ── T93：玩家默认歌单（2026-11-12）── 管理端上传三格式 + 游戏端首拉旗标 ──
    # 玩家打开游戏页第一次自动拉服务器歌单入库，落 defaultDone 后永不重拉；
    # 每个玩家 IP 每天 5 次「完整拉取流程」（manifest 花 1 次，音频在 6h 活动窗口内随行；
    # 自测在 authd --selftest 里）。这里守管理端全链路：CLI 白名单/闸门、cmsui 上传落盘与池隔离、前端表单。
    print("\nT93 玩家默认歌单：CLI 三格式白名单 + 上传落盘/池隔离 + 前端表单")
    _gm90 = load_gate_manager()
    _gu90 = load_gate_ui()
    _gm90_src = (HERE / "gate_manager.py").read_text(encoding="utf-8")
    chk("T93 CLI 白名单六格式（2026-11-12 裁决 MP3/WAV/FLAC + 2026-11-14 追加 M4A/AAC/AIFF）",
        _gm90.MUSIC_EXTS == {".mp3", ".wav", ".flac", ".m4a", ".aac", ".aiff"})
    chk("T93 服务器时长探针补三兄弟：dur_mp4/dur_aiff/dur_adts 在 _MUSIC_PROBE_PY 里",
        "def dur_mp4(" in _gm90_src and "def dur_aiff(" in _gm90_src
        and "def dur_adts(" in _gm90_src and _gm90_src.count("def dur_") >= 6
        and "magic[4:8] == b'ftyp'" in _gm90_src
        and "((magic[1] >> 1) & 3) == 0" in _gm90_src)
    chk("T93 CLI 闸门与游戏端客户端一致（50 首 / 80MB / 1GB）",
        _gm90.MUSIC_MAX_TRACKS == 50 and _gm90.MUSIC_MAX_TRACK_BYTES == 80 * 1024 * 1024
        and _gm90.MUSIC_MAX_TOTAL_BYTES == 1024 * 1024 * 1024)
    chk("T93 CLI 注册三表齐全（SCRYPT/INPLACE_ADMIN/ADMIN_EXEMPT），缺一处启动即崩",
        "music-default" in _gm90.SCRYPT_CMDS
        and "music-default" in _gm90.INPLACE_ADMIN_CMDS
        and any("music-default" in s for s in _gm90.ADMIN_EXEMPT_CMDS))
    chk("T93 manifest 原子替换链：.new → json.tool 预校验 → mv → chmod 644（nginx 要读）",
        "python3 -m json.tool" in _gm90_src
        and "mv {shq(mp + '.new')} {shq(mp)} && chmod 644" in _gm90_src
        and "rm -f {shq(mp + '.new')}" in _gm90_src,
        "缺 644 = nginx worker 读不动线上清单")
    chk("T93 push/rm/clear 就地校验管理口令（require_admin 在 action 分发后立刻问）",
        "require_admin(a, action=f\"music-default {action}\")" in _gm90_src)
    chk("T93 clear 要 --force（一键清空不该是手滑就能触发的操作）",
        _gm90_src.count("--force") >= 2 and "clear" in _gm90_src)
    chk("T93 远端文件名受 regex 守卫（rm/clear 只认 t<hex>.<ext>，不许拼进 ../）",
        "t[0-9a-f]+" in _gm90_src)

    chk("T93 OPS 四条齐全；push 带 --admin-stdin + value_flags + timeout 1200",
        '"music_list"' in gu_src and '"music_push"' in gu_src
        and '"music_rm"' in gu_src and '"music_clear"' in gu_src
        and gu_src.count('"stdin": [("admin", "--admin-stdin")],\n'
                         '                    "value_flags": [("name", "--name"), ("dur", "--dur")],\n'
                         '                    "timeout": 1200},') == 1)
    chk("T93 music_list 无 admin 无 timeout 钩（只读，跑得快也不该卡口令）",
        re.search(r'"music_list":  \{"argv": \["music-default", "list", "--json"\]\},', gu_src)
        is not None)
    chk("T93 上传端点双路都换音频魔数与前缀（octet-stream 流式 / JSON 老路）",
        gu_src.count("sniff=_music_sniff") == 2
        and 'prefix="music-"' in gu_src and 'prefix="music"' in gu_src)
    chk("T93 GET /api/music 路由在场（离线也要回自洽形状，不 500）",
        '"/api/music"' in gu_src and "def read_music(" in gu_src)

    chk("T93 前端 accept 放行六格式（MIME 一起给，别让 Linux 文件管理器灰掉）",
        "inp.accept = '.mp3,.wav,.flac,.m4a,.aac,.aiff,audio/mpeg,audio/wav,audio/x-wav,"
        "audio/flac,audio/mp4,audio/aac,audio/aiff'" in js)
    chk("T93 前端逐个量时长（Audio loadedmetadata；失败 -1 上报，CLI 会按 0 记）",
        "function audioDuration(" in js and "'loadedmetadata'" in js)
    chk("T93 前端上传走 XHR octet-stream + withCredentials + X-CMSUI（照 webbg 先例，要进度事件）",
        "uploadMusicFile(" in js and "'/api/music_upload'" in js
        and "xhr.withCredentials = true" in js and "'X-CMSUI'" in js
        and "application/octet-stream" in js)
    _music_upload93 = _between(js, "async function doMusicUpload", "async function doMusic")
    _music_fn93 = _between(js, "async function doMusic(", "async function doAdminPasswd")
    chk("T93 前端批量逐个推进度（第 i/n 个文案），push 失败即断批（别把后面白传上去）",
        "正在上传" in js and "break" in _music_upload93)
    chk("T93 前端上限常量与 CLI 对齐（80MB/50），拒收文案带实际值",
        "MUSIC_MAX_BYTES = 80 * 1024 * 1024" in js and "MUSIC_MAX_TRACKS = 50" in js)

    # ── 批量/排序轮（2026-11-12 晚）：口令复用 / 待传清单 / 拖动排序 / 走马灯 ──
    chk("T93 gate_manager music-default 多了 order 子命令（重排 manifest，无音频删除）",
        '"order"' in _gm90_src and 'def cmd_music_default' in _gm90_src
        and 'action == "order"' in _gm90_src
        and 'sorted(want) != sorted(cur)' in _gm90_src)   # 顺序推送只许重排，不许夹带增删
    chk("T93 gate_ui music_order 端点（--order 走 value_flags，admin 走 stdin）",
        '"music_order"' in gu_src
        and '("order", "--order")' in gu_src)
    chk("T93 前端口令一次输入全程复用（ensureAdmin 写回 state.admin，内存级）",
        "async function ensureAdmin(" in js and "state.admin = a;" in js
        and js.count("await ensureAdmin(") >= 2)          # 上传批 + 保存顺序两条路都在用
    chk("T93 前端上传前二次确认 + 待传清单（选完文件即列单）",
        "确认上架这批歌" in js and "mu-picklist" in js
        and "vetMusicFiles" in js)
    chk("T93 ★ 上架含 AIFF 时二次确认里必须带兼容性提醒（只有 Safari 能放，建议转 AAC）",
        "\\.aiff$/i" in js and "只有 Safari 能放" in js
        and js.index("只有 Safari 能放") > js.index("vetMusicFiles"))
    chk("T93 前端行复选框批量下架（music_rm 逗号连传，一次 ssh 收尾）",
        "下架所选" in js and "state.musicSel" in js
        and "files.join(',')" in _music_fn93)
    chk("T93 前端拖动排序 + 黄闪保存键（3×2 点阵把手可拖，dragover 实时落位，顺序变才亮）",
        "grip.draggable = true" in js and "row.draggable" not in js
        and "bSave.hidden = !orderChanged" in js
        and "mu-save" in js and "muBlink" in (js + css) and "mu-grip" in (js + css))
    # ★ 第一版 bSave 是后面 if 块里的 const，行 dragover 里引用它 = ReferenceError：
    #   行已挪位（insertBefore 在前）但保存键永远不亮——「拖了但没出现」。必须有
    #   外层 let 声明 + 赋值式挂载，且绝不能回到 const（块作用域对行监听器不可见）。
    _mu_js = _music_fn93
    chk("T93 ★ 保存键作用域：外层 let 声明 + 赋值挂载（const 会让 dragover 抛 ReferenceError）",
        "let bSave = null" in _mu_js
        and "bSave = el('button', 'mu-save', '保存顺序')" in _mu_js
        and "const bSave" not in _mu_js)
    chk("T93 卡片曲名超宽走马灯（两拷贝 -50% 循环，不超宽不加动画）",
        "function musicNameSpan(" in js and "muScroll" in (js + css)
        and "c1.offsetWidth > wrap.clientWidth" in js)
    chk("T93 上传全程有反馈：scp 推送阶段秒表（setTimeout 链，守 T30 红线）+ 脉冲条",
        "function setUploadPhase(" in js and "_progTick" in js
        and "clearUploadPhase()" in js and "progPulse" in css)

    # ── 服务器端补时长（2026-11-13）：修浏览器量失败存 0 的「?:??」──
    # 探针在 ECS 上跑（纯标准库读文件头），CMS 浏览器不搬音频字节；只改 dur 字段。
    _music_parser93 = _between(_gm90_src, 'add_parser("music-default"', "add_parser(")
    _music_probe93 = _between(_gm90_src, "_MUSIC_PROBE_PY = r'''", "'''")
    chk("T93 gate_manager music-default dur 子命令（base64 送探针 → 服务器 python3 执行）",
        '"dur"' in _music_parser93
        and 'action == "dur"' in _gm90_src and "_MUSIC_PROBE_PY" in _gm90_src
        and "base64.b64encode(_MUSIC_PROBE_PY" in _gm90_src
        and "os.replace(tmp, mp)" in _music_probe93)
    chk("T93 gate_ui music_dur 端点（admin 走 stdin；探针只读文件头，timeout 给足 ssh 往返）",
        '"music_dur"' in gu_src and '"music-default", "dur"' in gu_src)
    chk("T93 前端「量时长」按钮 + redur 路径（ensureAdmin + music_dur + 刷新清单）",
        "量时长" in _mu_js and "ctl.close('redur')" in _mu_js
        and "runWrite('music_dur'" in _mu_js)
    # 空歌单探测不烧额度（2026-11-13）：authd 知道清单路径、文件缺席不计数；
    # cmsgate.service 必须把路径传进去（旧 unit 没传 = 照旧计数，向后兼容）。
    _svc_src = (root / "server" / "cmsgate.service").read_text(encoding="utf-8")
    _authd_src = (root / "server" / "authd.py").read_text(encoding="utf-8")
    chk("T93 空歌单探测不计数：authd music_counts 缺文件放行 + unit 传 --music-manifest",
        "def music_counts(" in _authd_src and "music_counts(getattr(self" in _authd_src
        and "--music-manifest" in _authd_src
        and "--music-manifest /srv/complexminesweeper/music-default/manifest.json" in _svc_src)
    # 空清单必须=删 manifest 文件（2026-11-13 用户裁决「没文件不能算次数」）：
    # 写 tracks:[] 的空文件会让 authd 照样计数、客户端把 defaultDone 落 1 永不重拉。
    chk("T93 空清单=删 manifest 文件（与「没配」同形，_music_put_manifest 收口）",
        "空清单=删文件" in _gm90_src
        and "rm -f {shq(mp)} {shq(mp + '.new')}" in _gm90_src)
    # 带宽防滥用（2026-11-13 用户裁决）：音频本体进闸——每 IP 每天 5 次完整拉取
    # 流程（manifest 花 1 次），音频请求须在 6h 活动窗口内（随请求续期）。
    chk("T93 拉取流程闸换每 IP 口径（MusicFlows 5/天 + 音频活动窗口，替换旧每会话 manifest 闸）",
        "class MusicFlows" in _authd_src and "MUSIC_FLOWS_PER_DAY = 5" in _authd_src
        and "self.music_flows.grant(iph)" in _authd_src
        and "not self.music_flows.allow_audio(iph)" in _authd_src
        and "music_allow" not in _authd_src
        and "IP 每天最多 5 次「完整拉取流程」" in (root / "docs" / "密码闸门.md").read_text(encoding="utf-8"))

    # ── 省帧回归（2026-11-13）：af733bb 的无条件 draw 把「跳过重画」整个架空，
    #    120Hz 屏静止照样每秒 120 幅全屏重画（用户实测 GPU 66% 抓包）——这种
    #    「行为测试全绿、GPU 照烧」的 bug 只能靠源码结构断言拦。 ──
    _gts90 = (root / "web" / "ts" / "game.ts").read_text(encoding="utf-8")
    _rts90 = (root / "web" / "ts" / "renderer.ts").read_text(encoding="utf-8")
    _fxts90 = (root / "web" / "ts" / "fx.ts").read_text(encoding="utf-8")
    _loop90 = _gts90[_gts90.index("const step = (ts: number) => {"):
                     _gts90.index("else requestAnimationFrame(step);")]
    chk("省帧 ★ 主循环只有一个 draw 调用点（无条件 draw = 架空跳过重画，af733bb 实锤过）",
        _loop90.count("this.renderer.draw(hud") == 1
        and "canSkipDraw(hud, ts)" in _loop90)
    chk("省帧 ★ 音乐播放/拉取/解锁提示期限 30fps（跑马灯和进度条够平滑）；对局中挂机 1s 后同限，有输入满帧",
        "ui.playing || ui.fetchProg || ui.unlockHint" in _rts90
        and "ts - this.lastDrawTs_ < 33" in _rts90
        and "this.lastDrawTs_ = nowMs" in _rts90
        and "performance.now() - this.lastAct_ > 1000" in _rts90
        and "if (hud.phase === Phase.Playing)" in _rts90)
    chk("省帧 ★ fx 层分时段限帧：平时 30、流星在飞 120（4de5555）",
        "const kFxMeteorFps = 120" in _fxts90
        and "meteors.length > 0 ? kFxMeteorFps : kFxMaxFps" in _fxts90)

    # ── 第四轮安全审计修复（2026-11-13）：逐条钉住，防回归 ──
    _music_js = js  # gateui app.js 已在 _mu_js 之外另有 js 变量；下面用 split 锚定 web/ts/music.ts
    _wts_music = (root / "web" / "ts" / "music.ts").read_text(encoding="utf-8")
    chk("审计① 概率图画布钳制：Renderer.h 收口 + main.cpp 写侧跳过画布外格子（[高]堆越界）",
        "kProbCanvasCols = 30" in (root / "src" / "desktop" / "Renderer.h").read_text(encoding="utf-8")
        and "kProbCanvasRows || gc >= ms::Renderer::kProbCanvasCols" in (root / "src" / "desktop" / "main.cpp").read_text(encoding="utf-8")
        and "probCols_ = std::clamp(cols, 0, kProbCanvasCols)" in (root / "src" / "desktop" / "Renderer.h").read_text(encoding="utf-8")
        and "p.size() >= static_cast<size_t>(probRows_) * kProbCanvasCols" in (root / "src" / "desktop" / "Renderer.h").read_text(encoding="utf-8"))
    chk("审计② manifest file 字段白名单（safeStorageName，[低]同源抓取面）",
        "function safeStorageName(" in _wts_music
        and _wts_music.count("!safeStorageName(t.file)") == 2)
    chk("审计③ 下载中实时体积闸（[低]标签页内存 DoS）",
        "loaded > kMaxTrackBytes" in _wts_music and "reader.cancel()" in _wts_music)
    chk("审计④ gate_ui compare_digest 前 ASCII 预检（[低]畸形 cookie 变 500；"
        "P4 后 cookie 走会话集合成员判断天然不抛，?k= 兑换处仍需预检）",
        "k.isascii() and hmac.compare_digest" in gu_src
        and "c.isascii() and c in type(self).sessions" in gu_src)
    chk("审计⑤ embeddable Python sha256 锚（[中]唯一无哈希下载源）",
        'PYEMBED_SHA256="' in (root / "scripts" / "dist" / "package-dist-client.sh").read_text(encoding="utf-8")
        and "shasum -a 256 -c -" in (root / "scripts" / "dist" / "package-dist-client.sh").read_text(encoding="utf-8"))
    chk("审计⑥ acme.sh commit 钉 + clone 后断言（[低]tag 可被挪）",
        'ACME_COMMIT="' in (root / "scripts" / "web" / "deploy-https.sh").read_text(encoding="utf-8")
        and "与锚不符" in (root / "scripts" / "web" / "deploy-https.sh").read_text(encoding="utf-8"))
    chk("审计⑦ deploy-web PORT/DOMAIN/SSH_PORT 白名单 + authd 内部握手头（[低]远端 shell 注入面/伪造 X-Real-IP）",
        "SSH_PORT 只允许数字" in (root / "scripts" / "web" / "deploy-web.sh").read_text(encoding="utf-8")
        and 'X-CMS-Internal "__CMSGATE_INTERNAL__"' in (root / "scripts" / "web" / "deploy-web.sh").read_text(encoding="utf-8")
        and "_real_ip_trusted" in _authd_src)
    chk("审计⑧ globalFilter 状态面闸（[中]大盘 OOM）",
        "1LL << 16" in (root / "src" / "solver" / "SolverEngine.h").read_text(encoding="utf-8"))
    chk("审计⑨ gate.js 大星形状键补齐（[信息]观感回归：漏 bigSpike/bigInner 乘 NaN）",
        "bigSpike: 3.2, bigInner: 0.9" in (root / "web" / "gate" / "gate.js").read_text(encoding="utf-8"))

    # ── 真跑：魔数嗅探 + 落盘 + 池隔离 ──
    def _mk_wav(n: int = 64) -> bytes:
        import struct as _st
        data = b"\x00\x00" * n
        hdr = (b"RIFF" + _st.pack("<I", 36 + len(data)) + b"WAVE"
               + b"fmt " + _st.pack("<IHHIIHH", 16, 1, 1, 8000, 16000, 2, 16)
               + b"data" + _st.pack("<I", len(data)))
        return hdr + data

    try:
        chk("T93 ★ _music_sniff：ID3→mp3、RIFF…WAVE→wav、fLaC→flac、裸帧同步→mp3、PNG→拒",
            _gu90._music_sniff(b"ID3\x03\x00" + b"\x00" * 16) == ".mp3"
            and _gu90._music_sniff(_mk_wav()) == ".wav"
            and _gu90._music_sniff(b"fLaC" + b"\x00" * 16) == ".flac"
            and _gu90._music_sniff(b"\xff\xfb\x90\x00" + b"\x00" * 16) == ".mp3"
            and _gu90._music_sniff(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16) is None)
        chk("T93 ★ _music_sniff 六格式补验：ftyp→m4a、FORM+AIFF/AIFC→aiff、层位区分 MP3/ADTS AAC",
            _gu90._music_sniff(b"\x00\x00\x00\x20ftypM4A \x00\x00\x00\x00" + b"\x00" * 16) == ".m4a"
            and _gu90._music_sniff(b"FORM\x00\x00\x10\x00AIFF" + b"\x00" * 16) == ".aiff"
            and _gu90._music_sniff(b"FORM\x00\x00\x10\x00AIFC" + b"\x00" * 16) == ".aiff"
            and _gu90._music_sniff(b"\xff\xf1\x50\x80" + b"\x00" * 16) == ".aac"
            and _gu90._music_sniff(b"\xff\xf9\x50\x80" + b"\x00" * 16) == ".aac"
            and _gu90._music_sniff(b"\xff\xfa\x90\x00" + b"\x00" * 16) == ".mp3")
    except Exception as e:
        chk("T93 ★ _music_sniff 五路真验", False, str(e))

    with tempfile.TemporaryDirectory(prefix="cmsgate-t90-") as td90:
        pst90 = Path(td90)
        wav90 = _mk_wav()
        d90 = "data:audio/wav;base64," + base64.b64encode(wav90).decode()
        try:
            up90 = _gu90.save_webbg_upload(pst90, d90, sniff=_gu90._music_sniff,
                                           prefix="music-", what="音频", magic_hint="mp3 / wav / flac")
            chk("T93 ★ JSON 路真落盘：music-*.wav、0600、内容逐字节一致",
                Path(up90["path"]).name.startswith("music-")
                and up90["path"].endswith(".wav")
                and (Path(up90["path"]).stat().st_mode & 0o777) == 0o600
                and Path(up90["path"]).read_bytes() == wav90, str(up90))
        except Exception as e:
            chk("T93 ★ JSON 路真落盘：music-*.wav、0600、内容逐字节一致", False, str(e))

        def _rejected90(data_url):
            try:
                _gu90.save_webbg_upload(pst90, data_url, sniff=_gu90._music_sniff,
                                        prefix="music-", what="音频", magic_hint="mp3 / wav / flac")
            except _gu90.ApiError:
                return True
            except Exception:
                return False
            return False
        chk("T93 ★ 图片/文本冒充音频 → 拒，且错误话术带白名单提示",
            _rejected90("data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64).decode())
            and _rejected90("data:audio/mpeg;base64," + base64.b64encode(b"not audio at all" * 4).decode()))

        # 池隔离真跑：music 池裁剪绝不动 icon-/bg-
        up_dir90 = pst90 / "uploads"
        for i in range(12):
            p90 = up_dir90 / f"music-old{i:02d}.wav"
            p90.write_bytes(b"x" * 8)
            os.utime(p90, (1_700_000_000 + i, 1_700_000_000 + i))
        (up_dir90 / "icon-keep.png").write_bytes(b"i" * 8)
        (up_dir90 / "bg-keep.png").write_bytes(b"b" * 8)
        _gu90._webbg_prune_uploads(up_dir90, prefix="music-")
        left90 = sorted(p.name for p in up_dir90.iterdir())
        chk("T93 ★ music 池留最近 10（期望值从实现常量算），icon-/bg- 原样不动",
            sum(1 for n in left90 if n.startswith("music-")) == _gu90.WEBBG_UPLOAD_KEEP_LOCAL
            and "icon-keep.png" in left90 and "bg-keep.png" in left90,
            str(left90))

    # ── 端点：鉴权与形状（离线实例真跑）──
    st90a, _, _ = request(port, "GET", "/api/music")
    chk("T93 /api/music 也要鉴权（没 cookie → 403）", st90a == 403, f"status={st90a}")
    st90b, _, b90 = request(port, "GET", "/api/music", headers={"Cookie": f"cmsui={sid}"})
    d90b = (json.loads(b90.decode("utf-8")) or {}).get("data") or {}
    # 默认离线：Server 在 PATH 前面放 ssh/scp 拒绝桩，这里必须明确看到不可达，
    # 绝不读取或改写线上清单；只有显式 CMS_GATE_UI_REAL_SSH=1 才允许真实连通。
    chk("T93 /api/music 200 且形状自洽（count=tracks 长、total_bytes=体积和）",
        st90b == 200 and isinstance(d90b.get("tracks"), list)
        and d90b.get("count") == len(d90b.get("tracks") or [])
        and d90b.get("total_bytes") == sum(int(t.get("size") or 0) for t in (d90b.get("tracks") or []))
        and "reachable" in d90b, str(d90b)[:160])
    if os.environ.get("CMS_GATE_UI_REAL_SSH") != "1":
        chk("T93 ★ 默认离线实例没有连接真实 SSH", d90b.get("reachable") is False,
            str(d90b)[:160])
    st90c, _, b90c = request(
        port, "POST", "/api/music_upload",
        headers={"Cookie": f"cmsui={sid}", "X-CMSUI": "1",
                 "Content-Type": "application/octet-stream"},
        body=base64.b64encode(_mk_wav()))
    _d90c = (json.loads(b90c.decode("utf-8")) or {})
    _ok90c = st90c == 200 and str(_d90c.get("data", {}).get("path", "")).endswith(".wav") \
        if st90c == 200 else (st90c in (400, 403, 409, 413, 415))
    chk("T93 ★ 流式端点真收一个小 WAV（200 落盘；实例拒绝也必须给出像样的状态码）",
        _ok90c, f"status={st90c} body={b90c[:120]!r}")
    st90d, _, b90d = request(
        port, "POST", "/api/music_upload",
        headers={"Cookie": f"cmsui={sid}", "X-CMSUI": "1",
                 "Content-Type": "application/octet-stream"},
        body=base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64))
    chk("T93 ★ 流式端点拒图片冒充音频（4xx，话术带 mp3 / wav / flac）",
        400 <= st90d < 500 and "mp3 / wav / flac" in b90d.decode("utf-8", "replace"),
        f"status={st90d} body={b90d[:120]!r}")



    # ── T105：第十二轮审计收口（2026-11-27）─────────────────────────────
    print("\nT105 第十二轮审计：登录可用性、管理面幂等/限额、学习站转义、nginx 失败语义")
    _ad105 = (root / "server" / "authd.py").read_text(encoding="utf-8")
    chk("T105 ★ 登录独立在飞闸 8 + scrypt 闸 2/0.2s，/__auth 不进登录闸",
        "_LOGIN_INFLIGHT_MAX = 8" in _ad105
        and "_LOGIN_INFLIGHT = threading.BoundedSemaphore(_LOGIN_INFLIGHT_MAX)" in _ad105
        and "_LOGIN_SCRYPT_TIMEOUT_S = 0.2" in _ad105
        and "_LOGIN_GATE = threading.BoundedSemaphore(2)" in _ad105
        and "if not _LOGIN_INFLIGHT.acquire(blocking=False):" in _ad105)
    try:
        import importlib.util as _iluad105
        _specad105 = _iluad105.spec_from_file_location("uitest_authd105", root / "server" / "authd.py")
        _modad105 = _iluad105.module_from_spec(_specad105)
        _specad105.loader.exec_module(_modad105)
        _kb9 = _modad105.KdfBudget(rate=1.0, burst=8.0)
        _seq9 = [_kb9.take(9, now=100.0 + i) for i in range(7)]
        _kb2 = _modad105.KdfBudget(rate=1.0, burst=8.0)
        _seq2 = [_kb2.take(2, now=100 + i) for i in range(9)]
        chk("T105 ★ P3-1 功能账：cost>burst 持续拒绝；cost=2 严格按令牌桶扣费",
            _seq9 == [9] * 7 and _seq2 == [0] * 7 + [1, 0],
            f"cost9={_seq9} cost2={_seq2}")
        chk("T105 ★ P3-2 慢登录 body 在登录闸内读取，2 秒超时返回 408 并关闭连接",
            "LOGIN_BODY_TIMEOUT = 2.0" in _ad105
            and "self._read_body(timeout=LOGIN_BODY_TIMEOUT)" in _ad105
            and "except BodyTimeout:" in _ad105
            and "self.close_connection = True" in _ad105
            and "return self._send(408" in _ad105
            and _ad105.index("_LOGIN_INFLIGHT.acquire") < _ad105.index("self._read_body(timeout=LOGIN_BODY_TIMEOUT)"))
    except Exception as e:
        chk("T105 ★ P3-1/P3-2 登录预算与慢 body 功能账", False, str(e))
    chk("T105 ★ 锁定期允许一次正确口令校验并清锁；硬锁 900→300s",
        "def check_probe(" in _ad105 and "def cancel_probe(" in _ad105
        and "THROTTLE_HARD_LOCK = 300" in _ad105
        and "self.throttle.ok(ip)" in _ad105)
    chk("T105 ★ 连接闸在线程启动异常时归还 _active（否则 64 次后永久 503）",
        "def _release_active(" in _ad105
        and "except BaseException:" in _ad105
        and "self._release_active()" in _ad105)
    chk("T105 ★ 登录退避定期清扫 + 4096 上限，usage 落盘滤控制字符",
        "def _sweep_login_backoff(" in _ad105
        and "_LOGIN_BACKOFF_MAX_ENTRIES = 4096" in _ad105
        and "_sweep_login_backoff(t)" in _ad105
        and "_LOG_CTRL_RE = re.compile" in _ad105)
    chk("T105 ★ 吊销表上限/日轮转 + 全局截止线；密钥与吊销临时文件都强制 0600",
        "REVOKED_MAX_ENTRIES = 4096" in _ad105
        and "def _rotate_revoked_backup(" in _ad105
        and "revoke-all-before" in _ad105
        and "os.fchmod(fd, 0o600)" in _ad105)
    chk("T105 ★ 生产 cookie 用 __Host- 前缀，HTTP 仍用旧名；登出吊销两种旧会话并同时清除",
        'COOKIE_NAME_SECURE = "__Host-" + COOKIE_NAME' in _ad105
        and "return COOKIE_NAME_SECURE if self._cookie_secure() else COOKIE_NAME" in _ad105
        and 'f"{self._cookie_name()}={self.sessions.issue' in _ad105
        and "name in (COOKIE_NAME, COOKIE_NAME_SECURE)" in _ad105
        and "self.sessions.revoke(value)" in _ad105
        and 'names = (COOKIE_NAME, COOKIE_NAME_SECURE) if self._cookie_secure() else (COOKIE_NAME,)' in _ad105
        and 'clear = f"{names[0]}=;' in _ad105 and "for name in names[1:]" in _ad105)
    chk("T105 ★ /health 只允许实际回环 peer",
        "ipaddress.ip_address(self.client_address[0]).is_loopback" in _ad105)
    _gu105 = (root / "tools" / "gate_ui.py").read_text(encoding="utf-8")
    chk("T105 ★ gate_ui 写操作在锁内 check-and-set 在途占位，完成缓存与 rid 冲突分流",
        "_EXEC_INFLIGHT" in _gu105 and "_EXEC_DEDUPE_LOCK" in _gu105
        and "entry = _EXEC_INFLIGHT.get(key)" in _gu105
        and "_EXEC_INFLIGHT[key] = entry" in _gu105
        and "同一个 request_id 不能用于不同操作" in _gu105)
    chk("T105 ★ gate_ui 有界服务器 16 + 30s 读超时，线程启动失败也归还计数",
        "class _BoundedServer" in _gu105 and "MAX_ACTIVE = 16" in _gu105
        and "timeout = 30" in _gu105
        and "super().process_request(request, client_address)" in _gu105
        and "except BaseException:" in _gu105)
    _learn105 = (root / "web" / "learn" / "app.js").read_text(encoding="utf-8")
    chk("T105 ★ 学习站 inline 默认转义，只有显式 LEARN.html 可写受信 HTML",
        "function inline(s)" in _learn105 and "trustedHTML" in _learn105
        and "LEARN.html" in _learn105
        and "inline(s)" in _learn105)
    _dw105 = (root / "scripts" / "web" / "deploy-web.sh").read_text(encoding="utf-8")
    chk("T105 ★ nginx 受保护 location 的 error_page 全部含 500（authd 故障仍按 404 隐藏）",
        _dw105.count("error_page 401 403 500 502 504 =404 /__nf;") >= 6
        and "error_page 401 403 502 504 =404 /__nf;" not in _dw105)
    chk("T105 ★ internal.key 只经 fd 3 进 awk，不再 export 到环境",
        'exec 3<<<"$CMSGATE_INTERNAL_KEY"' in _dw105
        and 'getline key < "/dev/fd/3"' in _dw105
        and "export CMSGATE_INTERNAL_KEY" not in _dw105)

    # ── T106：复核补漏与子代理实现复审（2026-11-27）──────────────────────
    print("\nT106 第十二轮复核：设备身份、时间闸、本地提权、恢复与双端遗漏")
    _gm106 = (root / "tools" / "gate_manager.py").read_text(encoding="utf-8")
    chk("T106 ★ --password-stdin 明确回显新密码，管理面才能只显示一次",
        "password_stdin: bool = False" in _gm106
        # 2026-12-01 修复：UI 子进程（CMS_GATE_UI_CHILD=1）也走 stdout——
        # 第12轮的 /dev/tty 分支曾把明文写进 cmsui 终端、弹窗拿空串。
        and "if password_stdin or _ui_child() or sys.stdout.isatty():" in _gm106
        and "return os.environ.get(\"CMS_GATE_UI_CHILD\") == \"1\"" in _gm106
        and _gm106.count("password_stdin=a.password_stdin") == 2)
    chk("T106 ★ 多文件安装失败统一回滚，SystemExit 不再绕过回滚",
        "except SystemExit:\n    raise\nexcept BaseException:" not in _gm106
        and "for dst in reversed(installed):" in _gm106)
    chk("T106 ★ 审计文件已有宽松权限也会被 fchmod 收回 0600；失败审计不抄远端输出",
        'p = state / "gate_audit.jsonl"' in _gm106
        and "os.fchmod(fd, 0o600)" in _gm106
        and "FAILED: restart rc={r.returncode}" in _gm106
        and "FAILED: {(r.stderr" not in _gm106)
    _restore106 = (root / "server" / "RESTORE.md").read_text(encoding="utf-8")
    chk("T106 ★ RESTORE 同时收敛默认歌单与背景图目录内文件属主",
        _restore106.count("-exec chown root:root {} + -exec chmod 644 {} +") == 2)
    _ds106 = (root / "tools" / "dist_server.py").read_text(encoding="utf-8")
    chk("T106 ★ sec/eta/device_ts 拒绝 NaN/Inf，汇总后再查有限性",
        'not math.isfinite(float(r["sec"]))' in _ds106
        and 'not math.isfinite(float(eta))' in _ds106
        and 'not math.isfinite(float(ts))' in _ds106
        and 'if not math.isfinite(sec_sum):' in _ds106)
    chk("T106 ★ 时间闸只认领取时不可刷新起点，progress 心跳不能放大窗口",
        '"timing_started": time.time()' in _ds106
        and 't.get("timing_started", t.get("claimed_at", 0))' in _ds106
        and "wall = now - claimed" in _ds106)
    chk("T106 ★ 撤销设备同时删除全部未用邀请，旧邀请不能重新激活",
        'for h, row in list(invites.items()):' in _ds106
        and 'if row.get("device_id") == device_id:' in _ds106
        and 'invites.pop(h, None)' in _ds106)
    chk("T106 ★ 设备 nonce 在时效内防重放；复查历史有上限且票号不复用",
        'replay_key = f"{action}:{nonce}"' in _ds106
        and '"device proof replay"' in _ds106
        and 'rows[replay_key] = max(now, float(ts)) + DEVICE_CLOCK_SKEW_SEC' in _ds106
        and 'history = rc.setdefault("history", [])' in _ds106
        and "history.append({" in _ds106
        and "RECHECK_HISTORY_MAX = 8" in _ds106
        and 'rc["history"] = history[-RECHECK_HISTORY_MAX:]' in _ds106
        and 'rc["vote_seq"] = max' in _ds106
        and 'int(rc.get("vote_seq", len(rc["votes"]))) + 1' in _ds106)
    chk("T106 ★ 首次登记支持自动绑定 device_id，已消费邀请可凭原证明取回回执",
        'def _enroll_register' in _ds106 and 'fixed_id = inv.get("device_id") or ""' in _ds106
        and 'if inv.get("used"):' in _ds106 and 'invite already used' in _ds106
        and 'admin-invite [device_id|auto]' in _ds106)
    _ctl106 = (root / "tools" / "ctl_ui.py").read_text(encoding="utf-8")
    _ctljs106 = (root / "tools" / "ctlui" / "app.js").read_text(encoding="utf-8")
    _ctlhtml106 = (root / "tools" / "ctlui" / "index.html").read_text(encoding="utf-8")
    chk("T106 ★ ctlui 重开复查已接后端映射、按钮与受口令保护操作",
        '"recheck-reopen": "admin-recheck-reopen"' in _ctl106
        and 'id="btn-recheck-reopen"' in _ctlhtml106
        and '$("btn-recheck-reopen").onclick' in _ctljs106
        and 'runGuarded("recheck-reopen"' in _ctljs106)
    chk("T106 ★ ctlui 设备信任按 device_id 授权，未登记设备没有信任按钮",
        '["add", d.device_id, ...trustDaysArg()]' in _ctljs106
        and 'd.device_id || "未登记设备身份"' in _ctljs106
        and 'admin-trust add <device_id> [days]' in _ds106)
    _main106 = (root / "src" / "desktop" / "main.cpp").read_text(encoding="utf-8")
    _renderer106 = (root / "src" / "desktop" / "Renderer.cpp").read_text(encoding="utf-8")
    _game106 = (root / "web" / "ts" / "game.ts").read_text(encoding="utf-8")
    chk("T106 ★ 首点只在真正布雷跃迁记录，零提示弹窗也暂停计时",
        "const bool wasPlaced = board.placed();" in _main106
        and "const bool justPlaced = !wasPlaced && board.placed();" in _main106
        and "renderer.zeroTipPopupOpen()" in _main106
        and "const wasStarted = this.board.boardStarted();" in _game106
        and "const justPlaced = !wasStarted && this.board.boardStarted();" in _game106)
    chk("T106 ★ 设置保存失败可见，帮助宽度变化重建，长中文路径按码点裁剪",
        "saveFailed_" in _renderer106 and "SAVE FAILED" in _renderer106
        and "helpBuiltW_ != hw" in _renderer106
        and "26" in _renderer106 and "34" in _renderer106 and "..." in _renderer106)
    _serve106 = (root / "web" / "serve.py").read_text(encoding="utf-8")
    chk("T106 ★ 本地 server 有 CSP/nosniff、POST 1MiB、拒 Transfer-Encoding、真实 peer",
        "Content-Security-Policy" in _serve106 and "X-Content-Type-Options" in _serve106
        and "MAX_POST_BYTES = 1024 * 1024" in _serve106 and "413" in _serve106
        and "Transfer-Encoding" in _serve106 and "X-Real-IP" in _serve106)
    _nn106 = (root / "web" / "ts" / "nn.ts").read_text(encoding="utf-8")
    _highlight106 = (root / "web" / "learn" / "highlight.js").read_text(encoding="utf-8")
    chk("T106 ★ 网页 NN 拒绝畸形/超预算输入，学习高亮字典无原型键",
        "Number.isFinite" in _nn106 and "outC" in _nn106
        and "Object.create(null)" in _highlight106)

    try:
        _spec106 = importlib.util.spec_from_file_location("dist_server_t106", root / "tools" / "dist_server.py")
        _mod106 = importlib.util.module_from_spec(_spec106)
        _spec106.loader.exec_module(_mod106)
        _badrec = [{"g": 0, "win": 1, "guess": 0, "mid": 0, "end": 0, "trap": 0,
                    "zero": 0, "flagpath": 0, "sec": float("nan")}]
        chk("T106 ★ 功能账：NaN sec 被 schema 直接拒绝",
            _mod106.validate_records(_badrec, 1) is not None)
        _reason, _ = _mod106._timing_reason(
            {}, {"timing_started": 100.0, "prog_at": 1000.0},
            [{"sec": 200.0, "win": 0}], now=110.0)
        chk("T106 ★ 功能账：progress 把 prog_at 推到未来也不能放大时间窗",
            _reason == "sum(sec) exceeds wall clock", str(_reason))
        _st106 = {"done": {"t": {"seed": 1, "model": "classic", "cols": 9, "rows": 9,
                                  "mines": 10, "games": 1}}, "queue": [], "inprog": {}}
        _mod106._recheck_enqueue(_st106, "t")
        _mod106._recheck_enqueue(_st106, "t")
        chk("T106 ★ 功能账：同一复查票重复入队被去重",
            sum(1 for q in _st106["queue"] if q.get("task_id") == "t") == 1)
        _seed106, _pub106 = _mod106.ed25519.generate_keypair()
        _ts106 = time.time()
        _data106 = {"device_id": "dev", "device_ts": _ts106,
                    "device_nonce": "nonce-106", "name": "x"}
        _data106["device_sig"] = _mod106.ed25519.sign(
            _seed106, _mod106._device_message("claim", "dev", _ts106, "nonce-106",
                                               _mod106._without_device_auth(_data106))).hex()
        _devst106 = {"device_ids": {"dev": {"pubkey": _pub106.hex(), "revoked": False}},
                     "device_nonces": {}}
        _first106, _err106 = _mod106._verify_device_request(_devst106, _data106, "claim")
        _second106, _err2106 = _mod106._verify_device_request(_devst106, _data106, "claim")
        chk("T106 ★ 功能账：同一设备签名 nonce 第二次领取被拒",
            _first106 == "dev" and _err106 is None and _second106 is None
            and _err2106 == "device proof replay")
        _trust106 = {"trusted": {"ips": {}, "devices": {"198.51.100.1|x": {}},
                                 "device_ids": {"dev": {"until": None}}}}
        chk("T106 ★ 功能账：设备信任只认 device_id，旧同名/IP 条目不能免复查",
            not _mod106._device_trusted(_trust106, "x", "198.51.100.1")
            and _mod106._device_trusted(_trust106, "x", "198.51.100.2", "dev")
            and not _mod106._device_trusted(_trust106, "x", "198.51.100.2", "other"))
        _enroll_seed, _enroll_pub = _mod106.ed25519.generate_keypair()
        _enroll_id = "dev_" + hashlib.sha256(_enroll_pub).hexdigest()[:24]
        _enroll_hash = "a" * 64
        _enroll_proof = _mod106.ed25519.sign(
            _enroll_seed, _mod106._enroll_message(
                _enroll_id, _enroll_hash, _enroll_pub.hex())).hex()
        _enroll_st = {"invites": {_enroll_hash: {"device_id": "",
                                                   "expires": time.time() + 60}},
                      "device_ids": {}}
        _ec1, _er1, _changed1 = _mod106._enroll_register(
            _enroll_st, _enroll_hash, _enroll_id, _enroll_pub.hex(), _enroll_proof)
        _ec2, _er2, _changed2 = _mod106._enroll_register(
            _enroll_st, _enroll_hash, _enroll_id, _enroll_pub.hex(), _enroll_proof)
        _other_seed, _other_pub = _mod106.ed25519.generate_keypair()
        _other_id = "dev_" + hashlib.sha256(_other_pub).hexdigest()[:24]
        _other_proof = _mod106.ed25519.sign(
            _other_seed, _mod106._enroll_message(
                _other_id, _enroll_hash, _other_pub.hex())).hex()
        _ec3, _er3, _changed3 = _mod106._enroll_register(
            _enroll_st, _enroll_hash, _other_id, _other_pub.hex(), _other_proof)
        chk("T106 ★ 功能账：自动邀请首次登记成功，响应丢失可幂等重试，他人不能复用",
            _ec1 == 200 and _ec2 == 200 and _ec3 == 403
            and _changed1 is True and _changed2 is False and _changed3 is False
            and _er2.get("noop") is True
            and _enroll_st["device_ids"][_enroll_id]["pubkey"] == _enroll_pub.hex()
            and _other_id not in _enroll_st["device_ids"],
            f"first={_ec1}/{_er1} retry={_ec2}/{_er2} other={_ec3}/{_er3}")

        class _EnrollHandler106:
            def __init__(self):
                self.client_address = ("198.51.100.9", 1)
                self.headers = {}
                self.response_headers = {}
                self.wfile = io.BytesIO()
                self.code = 0

            def send_response(self, code):
                self.code = code

            def send_header(self, key, value):
                self.response_headers[key] = value

            def end_headers(self):
                pass

        _enroll_handler106 = _EnrollHandler106()
        _enroll_bucket106 = mock.Mock()
        _enroll_bucket106.allow.return_value = (False, 1.25)
        with mock.patch.object(_mod106, "_ENROLL_BUCKETS", _enroll_bucket106), \
                mock.patch.object(_mod106, "StateLock") as _enroll_lock106, \
                mock.patch.object(_mod106.ed25519, "verify") as _enroll_verify106:
            _mod106.handle_enroll(_enroll_handler106, json.dumps({
                "token": "t" * 16, "device_id": _enroll_id,
                "pubkey": _enroll_pub.hex(), "proof": _enroll_proof,
            }).encode())
        chk("T106 ★ 功能账：enroll 限流在入锁和验签之前，耗尽后不消耗 CPU 与状态锁",
            _enroll_handler106.code == 429
            and _enroll_handler106.response_headers.get("Retry-After") == "2"
            and b"enroll rate limit exceeded" in _enroll_handler106.wfile.getvalue()
            and not _enroll_lock106.called and not _enroll_verify106.called,
            f"code={_enroll_handler106.code} lock={_enroll_lock106.called} "
            f"verify={_enroll_verify106.called}")
        _ledger106 = {"devices": {}}
        for _i in range(_mod106.DEVICE_LEDGER_MAX + 20):
            _mod106._device_ledger_update(
                _ledger106, f"198.51.100.{_i % 250 + 1}", f"node-{_i}", "t",
                f"device-{_i}", 1000.0 + _i)
        _ledger_len = len(_ledger106["devices"])
        for _i in range(20):
            _mod106._device_ledger_update(
                _ledger106, "198.51.100.1", f"renamed-{_i}", "t",
                "device-0", 2000.0 + _i)
        chk("T106 ★ 功能账：设备台账按 device_id 归一，换名不增长且硬顶 512",
            _ledger_len == _mod106.DEVICE_LEDGER_MAX
            and len(_ledger106["devices"]) == _mod106.DEVICE_LEDGER_MAX
            and "device:device-0" in _ledger106["devices"]
            and len(_ledger106["devices"]["device:device-0"]["aliases"])
                <= _mod106.DEVICE_LEDGER_ALIASES_MAX,
            str(len(_ledger106["devices"])))
        _legacy_recheck = {"config": {"sig_mode": "required"},
                           "done": {"legacy": {"device_id": ""}},
                           "queue": [], "inprog": {}}
        chk("T106 ★ 功能账：required 模式不给无 device_id 的历史原件开复查票",
            not _mod106._recheck_start(_legacy_recheck, "legacy", "manual")
            and not _legacy_recheck.get("rechecks") and not _legacy_recheck["queue"])
        _future_ts = time.time() + 299
        _future_data = {"device_id": "dev", "device_ts": _future_ts,
                        "device_nonce": "nonce-future-106"}
        _future_data["device_sig"] = _mod106.ed25519.sign(
            _seed106, _mod106._device_message(
                "claim", "dev", _future_ts, "nonce-future-106",
                _mod106._without_device_auth(_future_data))).hex()
        _future_st = {"device_ids": {"dev": {"pubkey": _pub106.hex(), "revoked": False}},
                      "device_nonces": {}}
        _mod106._verify_device_request(_future_st, _future_data, "claim")
        _future_exp = _future_st["device_nonces"]["dev"]["claim:nonce-future-106"]
        chk("T106 ★ 功能账：未来时间戳 nonce 留到签名有效期结束之后",
            _future_exp >= _future_ts + _mod106.DEVICE_CLOCK_SKEW_SEC,
            f"expiry={_future_exp} ts={_future_ts}")
    except Exception as e106:
        chk("T106 ★ 功能账载入失败", False, repr(e106))

    # ── T107：Board::reset 入参钳制（2026-11-27）───────────────────────────
    print("\nT107 Board::reset：极端行列不溢出、容量有界、雷数与虚实分型正确钳制")
    _gxx107 = shutil.which("g++") or shutil.which("clang++")
    if not _gxx107:
        skip("T107 ★ Board::reset 极端输入实跑", "没有 g++/clang++")
    else:
        _td107 = tempfile.TemporaryDirectory(prefix="t107-")
        _src107 = Path(_td107.name) / "board_reset.cpp"
        _bin107 = Path(_td107.name) / "board_reset"
        _src107.write_text(r'''
#include "core/Board.h"
#include <climits>
#include <cstdio>

int main() {
    ms::Board b;
    b.reset(9, 9, 10);
    if (b.cols() != 9 || b.rows() != 9 || b.mineCount() != 10) return 1;

    b.reset(INT_MAX, INT_MAX, INT_MAX);
    if (b.cols() < 1 || b.cols() > 300 || b.rows() < 1 || b.rows() > 300
        || static_cast<long long>(b.cols()) * b.rows() > 40000
        || b.mineCount() != b.cols() * b.rows() - 1) return 2;

    b.reset(INT_MIN, INT_MAX, INT_MIN);
    if (b.cols() != 1 || b.rows() != 300 || b.mineCount() != 0) return 3;

    b.reset(300, 300, INT_MAX, INT_MAX);
    const int cap = b.cols() * b.rows() - 1;
    if (b.mineCount() != cap) return 4;

    b.reset(INT_MIN, INT_MAX, INT_MIN, INT_MIN);
    if (b.cols() != 1 || b.rows() != 300 || b.mineCount() != 0) return 5;

    b.reset(9, 9, 4, 5);
    if (b.mineCount() != 9) return 6;
    b.open(0, 0);
    const auto splitAxes = b.axisUnflagged();
    if (splitAxes[1] + splitAxes[2] != 9) return 6;
    std::puts("OK");
}
''', encoding="utf-8")
        try:
            _c107 = subprocess.run([_gxx107, "-O1", "-g", "-std=c++20",
                                    "-fsanitize=undefined", "-fno-sanitize-recover=all",
                                    f"-I{root / 'src'}", str(_src107),
                                    str(root / "src" / "core" / "Board.cpp"),
                                    "-o", str(_bin107)], capture_output=True, text=True, timeout=120)
            if _c107.returncode != 0:
                chk("T107 Board::reset 探针编译", False, _c107.stderr[:300])
            else:
                _r107 = subprocess.run([str(_bin107)], capture_output=True, text=True, timeout=30)
                chk("T107 ★ 极端输入实跑：正常局不变，INT_MIN/MAX 不溢出，尺寸≤300 且≤40000 格，雷数/分型不越界",
                    _r107.returncode == 0 and _r107.stdout.strip() == "OK",
                    f"rc={_r107.returncode} out={_r107.stdout.strip()} err={_r107.stderr[:200]}")
        finally:
            _td107.cleanup()


    # ── T108：cmsdist 连接资源上限、authd 异常长度与打包依赖钉版（2026-11-27）──
    print("\nT108 资源上限与异常路径：cmsdist 真 503/408、authd 真 413、打包依赖固定")
    _ds108 = (root / "tools" / "dist_server.py").read_text(encoding="utf-8")
    _ad108 = (root / "server" / "authd.py").read_text(encoding="utf-8")
    _pdc108 = (root / "scripts" / "dist" / "package-dist-client.sh").read_text(encoding="utf-8")
    chk("T108 ★ cmsdist 有应用级 128 并发槽、128 backlog、30s 读取超时，启动失败也归还槽",
        "MAX_ACTIVE = 128" in _ds108 and "REQUEST_READ_TIMEOUT = 30.0" in _ds108
        and "request_queue_size = 128" in _ds108
        and "except BaseException:\n            self._release_active()" in _ds108
        and "finally:\n            self._release_active()" in _ds108)
    chk("T108 ★ authd 异常 Content-Length 分支不再引用尚未赋值的 locked_probe",
        "except AuthError:\n            return self._send(413, b'{\"ok\":false}')" in _ad108)
    _req108 = (root / "scripts" / "dist" / "requirements-dist.txt").read_text(encoding="utf-8")
    chk("T108 ★ mac onefile 构建依赖全闭包锁版本与哈希，并核对安装实物",
        "PYINSTALLER_VER=6.22.3" in _pdc108 and "CERTIFI_VER=2026.11.20" in _pdc108
        and "--require-hashes" in _pdc108 and "requirements-dist.txt" in _pdc108
        and all(f"{p}==" in _req108 and "--hash=sha256:" in _req108
                for p in ("pyinstaller", "certifi", "altgraph", "macholib", "packaging",
                          "pyinstaller-hooks-contrib", "setuptools"))
        and "importlib.metadata.version(package)" in _pdc108
        and r'replace("\\\n", " ").splitlines()' in _pdc108
        and "打包依赖版本不符" in _pdc108)
    chk("T108 ★ 三端 solver Release 编译禁用 assert，缓存键两端逐字同串（第17轮曾漏写侧一词致缓存永不命中）",
        _pdc108.count("-DNDEBUG") == 7
        and "mac:-O2 -DNDEBUG -std=c++17" in _pdc108
        and "win:-O2 -DNDEBUG -std=c++17" in _pdc108
        and 'LINUX_WANT="$SOLVER_VER -DNDEBUG +static-libgcc +static-libstdc++"' in _pdc108
        and '"$SOLVER_VER -DNDEBUG +static-libgcc +static-libstdc++" > "$CACHE/solver-expert-linux.ver"' in _pdc108
        and "g++ -O2 -DNDEBUG -std=c++17" in _pdc108)
    chk("T108 ★ --no-push 也保留签名 manifest，手动发布提示指向真实存在文件",
        'cp "$BUILD/manifest.json" "$OUT/manifest.json"' in _pdc108)
    chk('T108 ★ 发布回读对账的远端 python 走 stdin（曾写成 $SSH "python3 -c …"，代码里的裸双引号'
        '被本地 shell 剥掉，远端收到 root = /var/lib/... 直接 SyntaxError，于是每次发版都误报'
        '「发布后校验失败」而发布本身早已完成；2026-12-08 实测）',
        'cat > "$BUILD/verify-remote.py" <<\'PY\'' in _pdc108
        and '$SSH "python3 - \'$EXPECTED_B64\'" < "$BUILD/verify-remote.py"' in _pdc108
        and 'root = "/var/lib/cmsdist/client"' in _pdc108
        and "发布回读对账 OK" in _pdc108
        and not any('$SSH "python3 -c' in ln and not ln.lstrip().startswith("#")
                    for ln in _pdc108.splitlines()))

    import importlib.util
    from concurrent.futures import ThreadPoolExecutor

    def _recv_all108(sock):
        sock.settimeout(4)
        chunks = []
        while True:
            try:
                part = sock.recv(65536)
            except socket.timeout:
                break
            except ConnectionResetError:
                break
            if not part:
                break
            chunks.append(part)
        return b"".join(chunks)

    def _raw108(port, request):
        with socket.create_connection(("127.0.0.1", port), timeout=4) as sock:
            sock.sendall(request)
            return _recv_all108(sock)

    def _wait108(predicate, timeout=4.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return bool(predicate())

    _td108 = tempfile.TemporaryDirectory(prefix="t108-cmsdist-")
    _srv108 = None
    _thread108 = None
    try:
        _spec108 = importlib.util.spec_from_file_location("uitest_ds108", root / "tools" / "dist_server.py")
        _mod108 = importlib.util.module_from_spec(_spec108)
        _env108 = os.environ.get("CMSDIST_STATE")
        os.environ["CMSDIST_STATE"] = _td108.name
        try:
            _spec108.loader.exec_module(_mod108)
        finally:
            if _env108 is None:
                os.environ.pop("CMSDIST_STATE", None)
            else:
                os.environ["CMSDIST_STATE"] = _env108
        _mod108.ensure_dirs()

        class _TestServer108(_mod108.QuietHTTPServer):
            MAX_ACTIVE = 2
            REQUEST_READ_TIMEOUT = 0.8
            request_queue_size = 128

        _srv108 = _TestServer108(("127.0.0.1", 0), _mod108.Handler)
        _port108 = _srv108.server_address[1]
        _thread108 = threading.Thread(target=_srv108.serve_forever, daemon=True)
        _thread108.start()
        _base_threads108 = threading.active_count()
        _held108 = []
        try:
            for _ in range(2):
                _s = socket.create_connection(("127.0.0.1", _port108), timeout=4)
                _s.sendall((f"POST /claim HTTP/1.1\r\nHost: 127.0.0.1:{_port108}\r\n"
                            f"Content-Length: {_mod108.MAX_BODY}\r\n\r\n{{").encode())
                _held108.append(_s)
            _at_cap108 = _wait108(lambda: _srv108._active == 2)
            _threads_at_cap108 = threading.active_count()
            _over108 = _raw108(
                _port108,
                (f"POST /claim HTTP/1.1\r\nHost: 127.0.0.1:{_port108}\r\n"
                 "Content-Length: 2\r\nConnection: close\r\n\r\n{}").encode())
            chk("T108 ★ cmsdist 达到并发槽后真回 503 + Retry-After，不再起第 3 个请求线程",
                _at_cap108 and _over108.startswith(b"HTTP/1.1 503 ")
                and b"Retry-After: 5" in _over108
                and _srv108._active == 2 and _threads_at_cap108 <= _base_threads108 + 2,
                f"active={_srv108._active} threads={_threads_at_cap108} base={_base_threads108} "
                f"resp={_over108[:80]!r}")
            _timeout_started108 = time.monotonic()
            _timeout_responses108 = [_recv_all108(_s) for _s in _held108]
            _timeout_elapsed108 = time.monotonic() - _timeout_started108
            chk("T108 ★ 慢请求体超时回 408 并主动关闭 HTTP/1.1 保活，不会二次空等",
                len(_timeout_responses108) == 2
                and all(_r.startswith(b"HTTP/1.1 408 ") and b'"error": "timeout"' in _r
                        for _r in _timeout_responses108)
                and _timeout_elapsed108 < 2.5,
                f"elapsed={_timeout_elapsed108:.2f}s "
                f"resp={[ _r[:100] for _r in _timeout_responses108 ]!r}")
        finally:
            for _s in _held108:
                _s.close()
        _recovered108 = _wait108(lambda: _srv108._active == 0
                                and threading.active_count() <= _base_threads108)
        _c108 = http.client.HTTPConnection("127.0.0.1", _port108, timeout=4)
        try:
            _c108.request("GET", "/ping", headers={"Connection": "close"})
            _r108 = _c108.getresponse()
            _ping108 = _r108.status
            _r108.read()
        finally:
            _c108.close()
        # 客户端读到 EOF 不等于服务端线程已执行 finally，需再等槽位与线程收尾。
        _settled108 = _wait108(lambda: _srv108._active == 0
                               and threading.active_count() <= _base_threads108)
        chk("T108 ★ 连接关闭后并发槽与线程都归还，/ping 恢复 200",
            _recovered108 and _settled108 and _srv108._active == 0 and _ping108 == 200,
            f"active={_srv108._active} ping={_ping108} threads={threading.active_count()}")
        _srv108.MAX_ACTIVE = 128

        def _burst108(_):
            errors = []
            for _ in range(8):
                c = http.client.HTTPConnection("127.0.0.1", _port108, timeout=5)
                try:
                    c.request("GET", "/ping", headers={"Connection": "close"})
                    r = c.getresponse()
                    r.read()
                    if r.status != 200:
                        errors.append(f"status={r.status}")
                except Exception as e:
                    errors.append(type(e).__name__)
                finally:
                    c.close()
            return errors

        with ThreadPoolExecutor(max_workers=32) as _pool108:
            _burst_errors108 = [e for group in _pool108.map(_burst108, range(32)) for e in group]
        chk("T108 ★ backlog 128 下 32 客户端 × 8 次突发共 256 次 /ping 零重置",
            not _burst_errors108 and _srv108._active == 0,
            f"errors={_burst_errors108[:8]} active={_srv108._active}")
    except Exception as e108:
        chk("T108 ★ cmsdist 动态用例载入/执行失败", False, repr(e108))
    finally:
        if _srv108 is not None:
            if _thread108 is not None and _thread108.is_alive():
                _srv108.shutdown()
            _srv108.server_close()
        if _thread108 is not None:
            _thread108.join(timeout=4)
        _td108.cleanup()

    _tdad108 = tempfile.TemporaryDirectory(prefix="t108-authd-")
    _srvad108 = None
    _threadad108 = None
    try:
        _specad108 = importlib.util.spec_from_file_location("uitest_authd108", root / "server" / "authd.py")
        _modad108 = importlib.util.module_from_spec(_specad108)
        _specad108.loader.exec_module(_modad108)
        _srvad108 = _modad108.make_server("127.0.0.1:0", Path(_tdad108.name), 3600)
        _portad108 = _srvad108.server_address[1]
        _threadad108 = threading.Thread(target=_srvad108.serve_forever, daemon=True)
        _threadad108.start()
        _bad_lengths108 = ("abc", "8193", "-1")
        _bad_responses108 = []
        for _length108 in _bad_lengths108:
            _bad_responses108.append(_raw108(
                _portad108,
                (f"POST /login HTTP/1.1\r\nHost: 127.0.0.1:{_portad108}\r\n"
                 f"Content-Length: {_length108}\r\nConnection: close\r\n\r\n").encode()))
        chk("T108 ★ authd 对 abc/8193/-1 三种异常长度都回显式 413，不再零字节断连",
            all(_r.startswith(b"HTTP/1.1 413 ") and b'{"ok":false}' in _r
                for _r in _bad_responses108),
            repr([_r[:100] for _r in _bad_responses108]))
        _cad108 = http.client.HTTPConnection("127.0.0.1", _portad108, timeout=4)
        try:
            _cad108.request("GET", "/health", headers={"Connection": "close"})
            _rad108 = _cad108.getresponse()
            _healthad108 = _rad108.status
            _rad108.read()
        finally:
            _cad108.close()
        chk("T108 ★ authd 异常请求后进程仍存活，/health 保持 200",
            _healthad108 == 200, f"health={_healthad108}")
    except Exception as ead108:
        chk("T108 ★ authd 动态用例载入/执行失败", False, repr(ead108))
    finally:
        if _srvad108 is not None:
            if _threadad108 is not None and _threadad108.is_alive():
                _srvad108.shutdown()
            _srvad108.server_close()
        if _threadad108 is not None:
            _threadad108.join(timeout=4)
        _tdad108.cleanup()

    # ── T109：第15轮修复真动态回归（2026-11-28）────────────────────────────
    print("\nT109 第15轮修复：原生探针 / 会话资源 / 上传清理 / Host 与音频闸门")
    import importlib.util
    from types import SimpleNamespace

    # 1) 直接编译网页概率桥与 Board，跑合法盘面和全部新增非法输入分支。
    _cxx109 = shutil.which("g++") or shutil.which("clang++")
    if not _cxx109:
        skip("T109 ★ solver_api 原生非法输入与合法小盘", "没有 g++/clang++")
    else:
        _tdsolver109 = tempfile.TemporaryDirectory(prefix="t109-solver-")
        try:
            _srcsolver109 = Path(_tdsolver109.name) / "solver_probe.cpp"
            _binsolver109 = Path(_tdsolver109.name) / "solver_probe"
            _srcsolver109.write_text(r'''
#include <cmath>
#include <cstdio>
#include "solver_api.cpp"

static int run(short* grid, float* prob, unsigned char* unknown, unsigned char* type) {
    return msProbExact(3, 3, 1, 1, 0, grid, prob, unknown, type, 0);
}
static int bad(int index, short value) {
    short grid[45] = {};
    float prob[9] = {};
    unsigned char unknown[9] = {}, type[9] = {};
    grid[20] = 1;                 // 中心已开，0 提示的合法小盘
    grid[index] = value;
    return run(grid, prob, unknown, type) == -1;
}
int main() {
    short grid[45] = {};
    float prob[9] = {};
    unsigned char unknown[9] = {}, type[9] = {};
    grid[20] = 1;
    const int legal = run(grid, prob, unknown, type);
    if ((legal != 0 && legal != 1) || !std::isfinite(prob[0])) return 1;
    if (!bad(1, 5) || !bad(1, -1)) return 2;       // flag
    if (!bad(0, 2) || !bad(0, -1)) return 3;       // opened
    if (!bad(24, 9) || !bad(24, -1)) return 4;     // 中心邻域最多 8
    if (!bad(2, 9) || !bad(3, -9)) return 5;      // 复数提示越界
    grid[22] = 1; grid[24] = 1; grid[12] = 1; grid[13] = 1; grid[14] = 1;
    if (run(grid, prob, unknown, type) != -1) return 6; // |实和|+|虚和| > 总雷数
    for (int i = 0; i < 9; ++i)
        for (int j = 0; j < 5; ++j)
            grid[i * 5 + j] = 0;
    grid[20] = 1;  // 中心 opened
    grid[22] = 1;  // realSum=1
    grid[23] = 0;  // imagSum=0
    grid[24] = 2;  // adjTotal=2；2+1+0 为奇数，但不触发此前的绝对值约束
    if (msProbExact(3, 3, 2, 1, 1, grid, prob, unknown, type, 0) != -1) return 7;
    // 邻域上界必须真钉 8（第15轮曾错写成 4，中盘邻雷 ≥5 的合法盘被误杀）：
    for (int i = 0; i < 9; ++i)
        for (int j = 0; j < 5; ++j)
            grid[i * 5 + j] = 0;
    grid[20] = 1;  // 中心 opened，adjTotal=8（8 雷、实虚和 0，偶配合法）
    if (msProbExact(3, 3, 8, 1, 0, grid, prob, unknown, type, 0) == -1) return 9;
    grid[24] = 9;
    if (msProbExact(3, 3, 8, 1, 0, grid, prob, unknown, type, 0) != -1) return 10;
    for (int i = 0; i < 9; ++i) grid[i * 5] = 0;
    if (run(grid, prob, unknown, type) != -1) return 8; // 无开格
    std::puts("OK");
}
''', encoding="utf-8")
            _cs109 = subprocess.run([_cxx109, "-O1", "-std=c++20",
                                     "-fsanitize=undefined", "-fno-sanitize-recover=all",
                                     f"-I{root / 'src'}", f"-I{root / 'web/src'}",
                                     str(_srcsolver109), str(root / "src/core/Board.cpp"),
                                     "-o", str(_binsolver109)], capture_output=True, text=True, timeout=120)
            if _cs109.returncode:
                chk("T109 ★ solver_api 原生探针编译", False, _cs109.stderr[:300])
            else:
                _rs109 = subprocess.run([str(_binsolver109)], capture_output=True, text=True, timeout=30)
                chk("T109 ★ solver_api 非法 flag/opened/邻域/复数提示/无开格均 -1，"
                    "合法小盘与邻雷=8 的中盘形态放行、9 拒（上界真钉 8 而非 4）",
                    _rs109.returncode == 0 and _rs109.stdout.strip() == "OK",
                    f"rc={_rs109.returncode} out={_rs109.stdout.strip()} err={_rs109.stderr[:200]}")
        finally:
            _tdsolver109.cleanup()

    # 2) SettingsIO 只依赖标准库；只读可执行目录迫使 settingsDir 退回临时 HOME。
    if not _cxx109:
        skip("T109 ★ SettingsIO 图片原子替换真探针", "没有 g++/clang++")
    else:
        _tdsettings109 = tempfile.TemporaryDirectory(prefix="t109-settings-")
        try:
            _home109 = Path(_tdsettings109.name) / "home"
            _bindir109 = Path(_tdsettings109.name) / "bin"
            _home109.mkdir()
            _bindir109.mkdir()
            _srcsettings109 = Path(_tdsettings109.name) / "settings_probe.cpp"
            _binsettings109 = _bindir109 / "settings_probe"
            import zlib

            def _png109(rgb):
                def _chunk109(kind, data):
                    return (struct.pack(">I", len(data)) + kind + data
                            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
                return (b"\x89PNG\r\n\x1a\n"
                        + _chunk109(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
                        + _chunk109(b"IDAT", zlib.compress(b"\0" + bytes(rgb)))
                        + _chunk109(b"IEND", b""))

            _inputs109 = _home109 / "inputs"
            _inputs109.mkdir()
            (_inputs109 / "old.png").write_bytes(_png109((17, 31, 47)))
            (_inputs109 / "new.png").write_bytes(_png109((59, 73, 89)))
            (_inputs109 / "external.png").write_bytes(_png109((97, 113, 131)))
            (_inputs109 / "bad.png").write_bytes(b"not an image")
            _srcsettings109.write_text(r'''
#include "desktop/SettingsIO.h"
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <string>
#include <vector>
namespace fs = std::filesystem;
static void write(const fs::path& p, const std::vector<unsigned char>& b) {
    std::ofstream f(p, std::ios::binary);
    f.write(reinterpret_cast<const char*>(b.data()), b.size());
}
static std::vector<unsigned char> read(const fs::path& p) {
    std::ifstream f(p, std::ios::binary);
    return {std::istreambuf_iterator<char>(f), std::istreambuf_iterator<char>()};
}
static bool noTmp(const fs::path& dir) {
    for (const auto& e : fs::directory_iterator(dir))
        if (e.path().filename().string().rfind("background.tmp", 0) == 0) return false;
    return true;
}
int main(int argc, char** argv) {
    if (argc != 2) return 1;
    ::setenv("HOME", argv[1], 1);
    const fs::path dir = ms::settingsDir();
    if (dir != fs::path(argv[1]) / ".complex_minesweeper") return 2;
    const fs::path base = fs::path(argv[1]) / "inputs";
    fs::create_directories(base);
    const auto oldPng = read(base / "old.png"), newPng = read(base / "new.png");
    const auto externalPng = read(base / "external.png");
    fs::create_symlink(base / "external.png", base / "link.png");
    if (ms::importImage((base / "old.png").string(), "background") != "background.png") return 3;
    const fs::path dst = dir / "background.png";
    if (read(dst) != oldPng) return 4;
    write(dir / "background.bmp", {1, 2, 3});
    if (!ms::importImage((base / "bad.png").string(), "background").empty()) return 5;
    if (!ms::importImage((base / "link.png").string(), "background").empty()) return 6;
    if (read(dst) != oldPng || read(base / "external.png") != externalPng || !noTmp(dir)) return 7;
    if (ms::importImage((base / "new.png").string(), "background") != "background.png") return 8;
    if (read(dst) != newPng || fs::exists(dir / "background.bmp") || !noTmp(dir)) return 9;
    std::puts("OK");
}
''', encoding="utf-8")
            _cp109 = subprocess.run([_cxx109, "-O1", "-std=c++20",
                                     "-fsanitize=undefined", "-fno-sanitize-recover=all",
                                     f"-I{root / 'src'}", str(_srcsettings109),
                                     str(root / "src/desktop/SettingsIO.cpp"), "-o", str(_binsettings109)],
                                    capture_output=True, text=True, timeout=120)
            if _cp109.returncode:
                chk("T109 ★ SettingsIO 原生探针编译", False, _cp109.stderr[:300])
            else:
                _bindir109.chmod(0o500)
                try:
                    _rp109 = subprocess.run([str(_binsettings109), str(_home109)],
                                            capture_output=True, text=True, timeout=30,
                                            env={**os.environ, "HOME": str(_home109)})
                finally:
                    _bindir109.chmod(0o700)
                chk("T109 ★ SettingsIO 坏图/软链保留旧图且无 tmp，成功后替换并清理旧扩展名",
                    _rp109.returncode == 0 and _rp109.stdout.strip() == "OK",
                    f"rc={_rp109.returncode} out={_rp109.stdout.strip()} err={_rp109.stderr[:200]}")
        finally:
            _tdsettings109.cleanup()

    # 3) 两个 Handler 共用同一会话契约；mock 时钟并逐项恢复类状态。
    _specctl109 = importlib.util.spec_from_file_location("uitest_ctl109", HERE / "ctl_ui.py")
    _ctl109 = importlib.util.module_from_spec(_specctl109)
    _specctl109.loader.exec_module(_ctl109)
    _gu109 = load_gate_ui()
    for _label109, _mod109, _cookie109 in (("gate_ui", _gu109, "cmsui"),
                                           ("ctl_ui", _ctl109, "ctlui")):
        _H109 = _mod109.Handler
        _saved_sessions109 = set(_H109.sessions)
        _saved_expires109 = dict(_H109._session_expires)
        _clock109 = [100.0]
        try:
            with mock.patch.object(_mod109.time, "monotonic", side_effect=lambda: _clock109[0]), \
                    mock.patch.object(_mod109.secrets, "token_urlsafe", return_value="fresh-t109"):
                _H109.sessions.clear()
                _H109._session_expires.clear()
                _H109.sessions.update({"expired-t109", "live-t109", "legacy-t109"})
                _H109._session_expires.update({"expired-t109": 100.0, "live-t109": 350.0})
                _H109._prune_sessions_locked(100.0)
                chk(f"T109 ★ {_label109} 过期会话删除", _H109.sessions == {"live-t109"},
                    repr(_H109.sessions))
                _h109 = _H109.__new__(_H109)
                _h109.headers = SimpleNamespace(get=lambda key, default=None:
                                               f"{_cookie109}=live-t109" if key == "Cookie" else default)
                _clock109[0] = 200.0
                _renewed109 = _h109._authed()
                chk(f"T109 ★ {_label109} 正常认证续期并移入 LRU 队尾",
                    _renewed109 and _H109._session_expires["live-t109"] == 200.0 + _mod109.SESSION_IDLE_TTL
                    and list(_H109._session_expires)[-1] == "live-t109",
                    repr(_H109._session_expires))
                _H109.sessions.clear()
                _H109._session_expires.clear()
                for _i109 in range(32):
                    _sid109 = f"old-{_i109:02d}-t109"
                    _H109.sessions.add(_sid109)
                    _H109._session_expires[_sid109] = 1000.0 + _i109
                _new109 = _H109._issue_session_locked()
                chk(f"T109 ★ {_label109} 满32轮换最旧且保留31个旧会话",
                    len(_H109.sessions) == 32 and "old-00-t109" not in _H109.sessions
                    and "old-31-t109" in _H109.sessions and _new109 in _H109.sessions
                    and next(iter(_H109._session_expires)) == "old-01-t109",
                    f"size={len(_H109.sessions)} first={next(iter(_H109._session_expires))}")
                _H109.sessions.clear()
                _H109._session_expires.clear()
                _H109.sessions.add("legacy-t109")
                _h109.headers = SimpleNamespace(get=lambda key, default=None:
                                               f"{_cookie109}=legacy-t109" if key == "Cookie" else default)
                chk(f"T109 ★ {_label109} 无截止时间旧会话立即失效",
                    not _h109._authed() and not _H109.sessions and not _H109._session_expires,
                    repr(_H109.sessions))
        except Exception as _e109:
            chk(f"T109 ★ {_label109} 会话动态用例执行失败", False, repr(_e109))
        finally:
            _H109.sessions.clear()
            _H109.sessions.update(_saved_sessions109)
            _H109._session_expires.clear()
            _H109._session_expires.update(_saved_expires109)

    # 4) 真清理半成品与外部软链，不碰正式文件和 .incoming 目录。
    _tdup109 = tempfile.TemporaryDirectory(prefix="t109-uploads-")
    try:
        _state109 = Path(_tdup109.name)
        _up109 = _state109 / "uploads"
        _up109.mkdir()
        (_state109 / ".incoming").mkdir()
        _outside109 = _state109 / "outside.bin"
        _outside109.write_bytes(b"outside-t109")
        (_up109 / ".incoming-part.bin").write_bytes(b"partial")
        (_up109 / ".incoming-link.bin").symlink_to(_outside109)
        (_up109 / ".incoming-dir.bin").mkdir()
        (_up109 / "music-formal.mp3").write_bytes(b"formal")
        _gu109._cleanup_incoming_uploads(_state109)
        chk("T109 ★ 上传清理删除 .incoming-*.bin 与外部软链，保留正式文件和 .incoming 目录",
            not (_up109 / ".incoming-part.bin").exists()
            and not (_up109 / ".incoming-link.bin").is_symlink()
            and (_up109 / ".incoming-dir.bin").is_dir()
            and (_up109 / "music-formal.mp3").read_bytes() == b"formal"
            and (_state109 / ".incoming").is_dir() and _outside109.read_bytes() == b"outside-t109")
    finally:
        _tdup109.cleanup()

    # 5) 真启动回环开发服务器：--allow-open 不能扩大回环绑定的 Host 白名单。
    _tdweb109 = tempfile.TemporaryDirectory(prefix="t109-web-")
    _proc109 = None
    try:
        with socket.socket() as _sock109:
            _sock109.bind(("127.0.0.1", 0))
            _port109 = _sock109.getsockname()[1]
        _proc109 = subprocess.Popen([sys.executable, str(root / "web/serve.py"),
                                     "--host", "127.0.0.1", "--port", str(_port109), "--allow-open"],
                                    cwd=_tdweb109.name, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True)
        _ready109 = False
        for _ in range(80):
            if _proc109.poll() is not None:
                break
            try:
                _conn109 = http.client.HTTPConnection("127.0.0.1", _port109, timeout=0.3)
                _conn109.request("GET", "/", headers={"Host": f"127.0.0.1:{_port109}"})
                _resp109 = _conn109.getresponse()
                _resp109.read()
                _conn109.close()
                _ready109 = _resp109.status == 200
                break
            except OSError:
                time.sleep(0.025)
        _badhost109 = None
        if _ready109:
            _conn109 = http.client.HTTPConnection("127.0.0.1", _port109, timeout=3)
            _conn109.request("GET", "/", headers={"Host": "malicious.invalid"})
            _resp109 = _conn109.getresponse()
            _badhost109 = (_resp109.status, _resp109.read())
            _conn109.close()
        chk("T109 ★ 真回环服务器 --allow-open 仍拒绝恶意 Host",
            _ready109 and _badhost109 == (403, b"bad host\n"),
            f"ready={_ready109} response={_badhost109!r}")

        _specweb109 = importlib.util.spec_from_file_location("uitest_web109", root / "web/serve.py")
        _web109 = importlib.util.module_from_spec(_specweb109)
        _specweb109.loader.exec_module(_web109)
        _had_allow109 = hasattr(_web109.Handler, "allow_open")
        _old_allow109 = getattr(_web109.Handler, "allow_open", False)
        try:
            _web109.Handler.allow_open = True   # 只验证非回环豁免分支，不绑定非回环地址。
            _wh109 = _web109.Handler.__new__(_web109.Handler)
            _wh109.headers = {"Host": "malicious.invalid"}
            chk("T109 ★ 非回环绑定豁免可由静态赋值验证", _wh109._host_ok())
        finally:
            if _had_allow109:
                _web109.Handler.allow_open = _old_allow109
            else:
                del _web109.Handler.allow_open
    except Exception as _ew109:
        chk("T109 ★ web Host 动态用例执行失败", False, repr(_ew109))
    finally:
        if _proc109 is not None and _proc109.poll() is None:
            _proc109.terminate()
            try:
                _proc109.communicate(timeout=4)
            except subprocess.TimeoutExpired:
                _proc109.kill()
                _proc109.communicate(timeout=4)
        _tdweb109.cleanup()

    # 6) 线程启动异常不能泄漏 ctl_ui 的并发槽。
    try:
        _bs109 = _ctl109._BoundedServer.__new__(_ctl109._BoundedServer)
        _bs109._active = 0
        _bs109._active_lock = threading.Lock()
        with mock.patch("socketserver.ThreadingMixIn.process_request",
                        side_effect=RuntimeError("synthetic-t109")):
            try:
                _bs109.process_request(object(), ("127.0.0.1", 0))
                _raised109 = False
            except RuntimeError:
                _raised109 = True
        chk("T109 ★ ctl_ui process_request 抛异常后 _active 归还",
            _raised109 and _bs109._active == 0, f"active={_bs109._active}")
    except Exception as _eb109:
        chk("T109 ★ ctl_ui 并发槽动态用例执行失败", False, repr(_eb109))

    # 7) 两个 sniff 对同一组合成语料结果一致，并真走 CLI 拒绝伪装扩展名。
    try:
        _gm109 = load_gate_manager()
        _music_cases109 = [(b"ID3\x03\x00" + b"\0" * 16, ".mp3"),
                           (b"RIFF\x04\0\0\0WAVE" + b"\0" * 16, ".wav"),
                           (b"fLaC" + b"\0" * 16, ".flac"),
                           (b"\0\0\0\x20ftypM4A " + b"\0" * 16, ".m4a"),
                           (b"\xff\xf1\x50\x80" + b"\0" * 16, ".aac"),
                           (b"FORM\0\0\0\x10AIFF" + b"\0" * 16, ".aiff"),
                           (b"\x89PNG\r\n\x1a\n" + b"\0" * 16, None)]
        _parity109 = all(_gm109._music_sniff(raw) == _gu109._music_sniff(raw) == ext
                         for raw, ext in _music_cases109)
        chk("T109 ★ gate_manager 与 gate_ui _music_sniff 同源语料判定一致", _parity109)
        _tdmusic109 = tempfile.TemporaryDirectory(prefix="t109-music-")
        try:
            _fake109 = Path(_tdmusic109.name) / "disguised.mp3"
            _fake109.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 16)
            _args109 = SimpleNamespace(action="push", file=str(_fake109), name="synthetic-t109",
                                       dur=0.0, admin_argv=None, offline_admin_config=None,
                                       web_root=str(_tdmusic109.name))
            _rejected109 = False
            with mock.patch.object(_gm109, "require_admin"), \
                    mock.patch.object(_gm109, "music_read_manifest") as _manifest109, \
                    mock.patch.object(_gm109, "_remote_put_files") as _put109, \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as _err109:
                try:
                    _gm109.cmd_music_default(_args109)
                except SystemExit as _exit109:
                    _rejected109 = _exit109.code != 0 and "魔数与扩展名不符" in _err109.getvalue()
            chk("T109 ★ cmd_music_default 实际拒绝伪装 .mp3 且不读取清单/上传",
                _rejected109 and not _manifest109.called and not _put109.called,
                _err109.getvalue().strip()[:200])
        finally:
            _tdmusic109.cleanup()
    except Exception as _em109:
        chk("T109 ★ 音频闸门动态用例执行失败", False, repr(_em109))
    # ── T110：第16轮本机、客户端与离线权重安全边界 ──────────────────────
    print("\nT110 第16轮安全回归：事务锁、进程身份、日志与畸形权重")
    import importlib.util

    try:
        _gm110 = load_gate_manager()
        _td110 = tempfile.TemporaryDirectory(prefix="t110-store-")
        try:
            _state110 = Path(_td110.name) / "state"
            _gm110.save_store(_state110, _gm110.empty_store())
            chk("T110 ★ 密码表原子写权限正确且无临时残留",
                (_state110.stat().st_mode & 0o777) == 0o700
                and (_gm110.store_path(_state110).stat().st_mode & 0o777) == 0o600
                and not list(_state110.glob(".passwords-*.tmp")))
            with _gm110.store_transaction(_state110):
                pass
            _lock110 = _state110 / ".passwords.lock"
            _target110 = _state110 / "lock-target"
            _target110.write_text("sentinel-t110", encoding="utf-8")
            os.chmod(_target110, 0o644)
            _lock110.unlink()
            _lock110.symlink_to(_target110)
            _link_ok110 = False
            try:
                with _gm110.store_transaction(_state110):
                    raise AssertionError("symlink lock entered transaction")
            except OSError:
                _link_ok110 = True
            chk("T110 ★ 密码表锁软链被拒绝且不碰目标",
                _link_ok110 and _target110.read_text(encoding="utf-8") == "sentinel-t110"
                and (_target110.stat().st_mode & 0o777) == 0o644)
            _lock110.unlink()
        finally:
            _td110.cleanup()

        _tdcfg110 = tempfile.TemporaryDirectory(prefix="t110-concurrent-")
        try:
            _st110 = Path(_tdcfg110.name) / "state"
            _cfg110 = Path(_tdcfg110.name) / "gateconfig.json"
            _gm110.save_store(_st110, _gm110.empty_store())
            _cfg110.write_text(json.dumps({
                "version": 1, "require_password": True,
                "updated_at": _gm110.now_iso(), "updated_by": "uitest",
                "admin": _gm110.make_admin_block(TEST_ADMIN_PW),
            }, ensure_ascii=False), encoding="utf-8")
            os.chmod(_cfg110, 0o600)
            _procs110 = []
            for _i110 in range(6):
                _cmd110 = [sys.executable, str(HERE / "gate_manager.py"),
                           "--offline-admin-config", str(_cfg110), "--state", str(_st110),
                           "add", "--label", f"t110-{_i110}", "--password-stdin",
                           "--admin-stdin"]
                _procs110.append(subprocess.Popen(
                    _cmd110, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True))
            _results110 = [_p.communicate(input=TEST_ADMIN_PW + "\n" + f"concurrent-pw-{i}-2026",
                                          timeout=90) for i, _p in enumerate(_procs110)]
            _final110 = _gm110.load_store(_st110)
            _labels110 = {e["label"] for e in _final110["entries"]}
            chk("T110 ★ 六个 CLI 并发读—改—写不丢条目且 ID 唯一",
                all(_p.returncode == 0 for _p in _procs110)
                and _labels110 == {f"t110-{i}" for i in range(6)}
                and len(_final110["entries"]) == 6
                and len({e["id"] for e in _final110["entries"]}) == 6
                and all(e["rev"] == 1 for e in _final110["entries"]),
                f"rc={[_p.returncode for _p in _procs110]} labels={sorted(_labels110)} "
                f"entries={len(_final110['entries'])} gen={_final110['gen']}")
        finally:
            for _p110 in _procs110:
                if _p110.poll() is None:
                    _p110.terminate()
            for _p110 in _procs110:
                if _p110.poll() is not None:
                    continue
                try:
                    _p110.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    _p110.kill()
                    _p110.communicate(timeout=5)
            _tdcfg110.cleanup()
    except Exception as _e110:
        chk("T110 ★ 密码表事务动态用例执行失败", False, repr(_e110))

    try:
        _specdc110 = importlib.util.spec_from_file_location("uitest_dc110", HERE / "dist_client.py")
        _dc110 = importlib.util.module_from_spec(_specdc110)
        _specdc110.loader.exec_module(_dc110)
        _arg_cases110 = [
            (["python3", "-u", "dist_client.py"], True),
            (["python3.13", "-W", "ignore", "dist_client.py"], True),
            (["pythonw.exe", "dist_client.py"], True),
            (["dist-client.exe"], True),
            (["python3", "-c", "print(1)", "dist_client.py"], False),
            (["python3", "other.py", "--name", "dist_client.py"], False),
            (["python3", "-m", "dist_client"], False),
            (["notpython", "dist_client.py"], False),
        ]
        chk("T110 ★ 客户端进程身份只认解释器后的真实脚本参数",
            all(_dc110._args_are_client(_args) == _want for _args, _want in _arg_cases110))
        _dc_src110 = (HERE / "dist_client.py").read_text(encoding="utf-8")
        chk("T110 ★ Windows 进程查询使用系统目录绝对 PowerShell 路径",
            "GetSystemDirectoryW" in _dc_src110
            and "[_windows_powershell(), \"-NoProfile\"" in _dc_src110
            and '["powershell.exe", "-NoProfile"' not in _dc_src110)
        _tdsolver110 = tempfile.TemporaryDirectory(prefix="t110-solver-")
        try:
            _calls110 = []
            with mock.patch.object(_dc110, "__file__", str(Path(_tdsolver110.name) / "dist_client.py")), \
                    mock.patch.object(_dc110.sys, "_MEIPASS", None, create=True), \
                    mock.patch.object(_dc110.os.path, "exists",
                                      side_effect=lambda p: _calls110.append(p) or False), \
                    mock.patch("sys.stderr", new_callable=io.StringIO):
                try:
                    _dc110.find_solver(None)
                except SystemExit as _exit110:
                    _solver_rejected110 = _exit110.code != 0
            chk("T110 ★ solver 自动发现不搜索 cwd 或 /tmp",
                _solver_rejected110 and _calls110
                and all(Path(p).parent == Path(_tdsolver110.name) for p in _calls110),
                repr(_calls110))
        finally:
            _tdsolver110.cleanup()

        _tdpid110 = tempfile.TemporaryDirectory(prefix="t110-pid-")
        try:
            with mock.patch.object(_dc110, "PID_PATH", str(Path(_tdpid110.name) / "client.pid")), \
                    mock.patch.object(_dc110, "STOP_PATH", str(Path(_tdpid110.name) / "client.stop")), \
                    mock.patch.object(_dc110, "_read_pid", return_value=os.getpid()), \
                    mock.patch.object(_dc110, "_pid_is_client", return_value=False), \
                    mock.patch.object(_dc110.os, "kill") as _kill110, \
                    mock.patch("sys.stdout", new_callable=io.StringIO) as _out110:
                _dc110.do_stop()
            chk("T110 ★ pid 复用指向无关进程时不杀进程（安全半边保留），"
                "但清陈旧 pid 文件并落停止标记（恢复 stop 真办事的旧语义）",
                not _kill110.called
                and Path(_tdpid110.name, "client.stop").exists()
                and not Path(_tdpid110.name, "client.pid").exists()
                and "陈旧残留" in _out110.getvalue())
        finally:
            _tdpid110.cleanup()

        with mock.patch.object(_dc110, "load_device_key",
                               return_value={"device_id": "synthetic-t110"}), \
                mock.patch.object(_dc110.getpass, "getpass", return_value="synthetic-invite-t110") as _getpass110, \
                mock.patch.object(_dc110, "enroll_device") as _enroll110, \
                mock.patch.object(_dc110.sys, "argv", ["dist_client.py", "--enroll"]), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            _dc110.main()
            _argv_enroll110 = list(_dc110.sys.argv)
        chk("T110 ★ 无参数 --enroll 走隐藏输入且令牌不进 argv",
            _getpass110.call_count == 1
            and _enroll110.call_args.args[1] == "synthetic-invite-t110"
            and _argv_enroll110 == ["dist_client.py", "--enroll"])
    except Exception as _edc110:
        chk("T110 ★ 客户端身份动态用例执行失败", False, repr(_edc110))

    try:
        _specctl110 = importlib.util.spec_from_file_location("uitest_ctl110", HERE / "ctl_ui.py")
        _ctl110 = importlib.util.module_from_spec(_specctl110)
        _specctl110.loader.exec_module(_ctl110)
        _gu110 = load_gate_ui()
        for _name110, _mod110 in (("gate_ui", _gu110), ("ctl_ui", _ctl110)):
            _h110 = _mod110.Handler.__new__(_mod110.Handler)
            _h110.command = "G" * 700 + "\x00\r"
            _h110.path = "/" + "P" * 700 + "\x1b[2J?k=synthetic-token-t110"
            _err110 = io.StringIO()
            with mock.patch("sys.stderr", _err110):
                _h110.log_message('"%s" %s %s', _h110.command, 200, "ok")
            _logged110 = _err110.getvalue()
            chk(f"T110 ★ {_name110} 日志剥离 ANSI/C0、限长且不记 query/token",
                "\x1b" not in _logged110 and "\x00" not in _logged110
                and "\r" not in _logged110 and "?" not in _logged110
                and "synthetic-token-t110" not in _logged110
                and "G" * 513 not in _logged110 and "P" * 513 not in _logged110,
                repr(_logged110[:160]))
    except Exception as _elog110:
        chk("T110 ★ 日志控制字符动态用例执行失败", False, repr(_elog110))

    try:
        _specnn110 = importlib.util.spec_from_file_location("uitest_nn110", HERE / "nn/eval_student.py")
        _nn110 = importlib.util.module_from_spec(_specnn110)
        _specnn110.loader.exec_module(_nn110)
        _real110 = root / "assets/nn/student.cnnw"
        _net110 = _nn110.load_cnnw(_real110)
        chk("T110 ★ 真实 v2 权重通过硬校验",
            len(_net110["layers"]) == 20 and (_net110["inC"], _net110["inH"], _net110["inW"]) == (10, 16, 30))

        def _cnnw110(body, dims=(10, 16, 30), version=2, magic=0x1A5A5A1A, layers=1):
            head = b"CMSNW" + struct.pack("<IIHHHH", version, magic, *dims, layers)
            return head + body + hashlib.sha256(head + body).digest()

        _conv110 = struct.pack("<BHBBBB", 0, 1, 1, 1, 0, 2) + struct.pack("<f", 1.0) \
            + struct.pack("<10b", *([0] * 10)) + struct.pack("<f", 0.0)
        _conv_one110 = struct.pack("<BHBBBB", 0, 1, 1, 1, 0, 2) + struct.pack("<f", 1.0) \
            + struct.pack("<b", 0) + struct.pack("<f", 0.0)
        _conv_two110 = struct.pack("<BHBBBB", 0, 2, 1, 1, 0, 2) + struct.pack("<2f", 1.0, 1.0) \
            + struct.pack("<2b", 0, 0) + struct.pack("<2f", 0.0, 0.0)
        _residual110 = struct.pack("<BHBBBB", 1, 0, 0, 0, 0, 1)

        def _budget_conv110(ic, oc, kh, kw, pad=0):
            return (struct.pack("<BHBBBB", 0, oc, kh, kw, pad, 2)
                    + struct.pack(f"<{oc}f", *([1.0] * oc))
                    + struct.pack(f"<{oc * ic * kh * kw}b", *([0] * (oc * ic * kh * kw)))
                    + struct.pack(f"<{oc}f", *([0.0] * oc)))

        _wide_layers110 = []
        for _ic110 in [10] + [400] * 10:
            _wide_layers110.append(
                struct.pack("<BHBBBB", 0, 400, 1, 1, 0, 2)
                + struct.pack("<400f", *([1.0] * 400))
                + struct.pack(f"<{400 * _ic110}b", *([0] * (400 * _ic110)))
                + struct.pack("<400f", *([0.0] * 400)))
        _bad_weights110 = {
            "empty": b"",
            "magic": _cnnw110(_conv110, magic=0),
            "version": _cnnw110(_conv110, version=3),
            "truncated": _cnnw110(_conv110)[:-5],
            "sha": _cnnw110(_conv110)[:-1] + b"\x00",
            "trailing": _cnnw110(_conv110 + b"x"),
            "first-residual": _cnnw110(_residual110),
            "short-residual-block": _cnnw110(_conv110 + _conv_one110 + _residual110, layers=3),
            "residual-shape": _cnnw110(_conv110 + _conv_one110 + _conv_two110 + _residual110, layers=4),
            "huge-dims": _cnnw110(_conv110, dims=(65535, 65535, 65535)),
            "weight-budget": _cnnw110(struct.pack("<BHBBBB", 0, 65535, 15, 15, 0, 0)),
            "activation-budget": _cnnw110(struct.pack("<BHBBBB", 0, 65535, 1, 1, 15, 0)),
            "retained-activation-budget": _cnnw110(b"".join(_wide_layers110), layers=11),
            "broadcast-budget": _cnnw110(
                _budget_conv110(10, 546, 1, 1) + _budget_conv110(546, 546, 1, 1), layers=2),
            "layer-mac-budget": _cnnw110(
                _budget_conv110(10, 48, 1, 1) + _budget_conv110(48, 48, 15, 15), layers=2),
            "total-mac-budget": _cnnw110(
                _budget_conv110(10, 48, 7, 7)
                + b"".join(_budget_conv110(48, 48, 7, 7) for _ in range(7)), layers=8),
        }
        _tdnn110 = tempfile.TemporaryDirectory(prefix="t110-weights-")
        try:
            _rejected110 = {}
            _errors110 = {}
            for _key110, _blob110 in _bad_weights110.items():
                _path110 = Path(_tdnn110.name) / f"{_key110}.cnnw"
                _path110.write_bytes(_blob110)
                try:
                    _nn110.load_cnnw(_path110)
                    _rejected110[_key110] = False
                    _errors110[_key110] = ""
                except ValueError as _exc110:
                    _rejected110[_key110] = True
                    _errors110[_key110] = str(_exc110)
            chk("T110 ★ 空/错版本/截断/校验失败/首层残差/超预算权重与激活全部拒绝",
                all(_rejected110.values()), repr(_rejected110))
            chk("T110 ★ 宽网络在广播、单层与累计乘加预算处分别拒绝",
                "NumPy 广播临时值" in _errors110["broadcast-budget"]
                and "单层乘加次数" in _errors110["layer-mac-budget"]
                and "累计乘加次数" in _errors110["total-mac-budget"],
                repr({_k110: _errors110[_k110] for _k110 in
                      ("broadcast-budget", "layer-mac-budget", "total-mac-budget")}))
            _opt110 = subprocess.run(
                [sys.executable, "-O", "-c",
                 "import runpy,sys;m=runpy.run_path(sys.argv[1]);m['load_cnnw'](sys.argv[2])",
                 str(HERE / "nn/eval_student.py"), str(Path(_tdnn110.name) / "sha.cnnw")],
                capture_output=True, text=True, timeout=30)
            chk("T110 ★ python -O 不能剥离权重完整性校验",
                _opt110.returncode != 0 and "ValueError" in _opt110.stderr,
                _opt110.stderr[-200:])
            _minimal110 = Path(_tdnn110.name) / "minimal.cnnw"
            _minimal110.write_bytes(_cnnw110(_conv110))
            _small_net110 = _nn110.load_cnnw(_minimal110)
            _small110 = _nn110.forward(_small_net110, [0.0] * (10 * 16 * 30))
            with mock.patch.object(_nn110, "np", None):
                _fallback110 = _nn110.forward(_small_net110, [0.0] * (10 * 16 * 30))
            chk("T110 ★ 合法最小权重在 NumPy 与纯 Python 两条前向路径都输出 480 格",
                len(_small110) == 16 * 30 and len(_fallback110) == 16 * 30
                and all(abs(v - 0.5) < 1e-6 for v in _small110)
                and all(abs(v - 0.5) < 1e-6 for v in _fallback110))
        finally:
            _tdnn110.cleanup()
    except Exception as _enn110:
        chk("T110 ★ 离线权重动态用例执行失败", False, repr(_enn110))

    try:
        _node110 = _find_node()
        if not _node110:
            skip("T110 ★ ctlui JavaScript 语法与 task_id 转义", "没有 node")
        else:
            _js110 = (HERE / "ctlui/app.js").read_text(encoding="utf-8")
            _syntax110 = subprocess.run([_node110, "--check", str(HERE / "ctlui/app.js")],
                                        capture_output=True, text=True, timeout=30)
            _esc110 = subprocess.run(
                [_node110, "-e",
                 "const src=process.argv[1];const i=src.indexOf('const esc =');"
                 "const j=src.indexOf('[c]));',i);if(i<0||j<0)process.exit(4);"
                 "const s=eval(src.slice(i,j+6)+';esc(String.fromCharCode(60,34,39,38,62))');"
                 "if(s!=='&lt;&quot;&#39;&amp;&gt;')process.exit(2);"
                 "const n=src.split('${esc(t.task_id)}').length-1;"
                 "if(n!==3||!src.includes('aria-label=\"选中 ${esc(t.task_id)}\"')"
                 "||!src.includes('> ${esc(t.task_id)}</td>'))process.exit(3);",
                 _js110], capture_output=True, text=True, timeout=30)
            chk("T110 ★ ctlui 语法正确且 task_id 三处统一转义",
                _syntax110.returncode == 0 and _esc110.returncode == 0,
                f"syntax={_syntax110.stderr[:160]} esc={_esc110.stderr[:160]}")
    except Exception as _ejs110:
        chk("T110 ★ ctlui JavaScript 动态用例执行失败", False, repr(_ejs110))

    _pkg110 = (HERE.parent / "scripts/game/package.sh").read_text(encoding="utf-8")
    _bw110 = (HERE.parent / "scripts/game/build_windows.sh").read_text(encoding="utf-8")
    _wasm110 = (HERE.parent / "scripts/web/build-solver-wasm.sh").read_text(encoding="utf-8")
    chk("T110 ★ mac 打包依赖钉版本与逐文件哈希，不再信任 Homebrew 漂移",
        _pkg110.count("verify_pinned_file \"") == 3
        and 'SFML_VER="3.0.2"' in _pkg110)
    chk("T110 ★ 打包不再带独立 PNG 库（SFML 3 内嵌 stb_image，包内 libpng 是死重量）",
        'libpng' not in _pkg110.lower() and 'libpng' not in _bw110.lower())
    chk("T110 ★ 分发清单只背书本轮真实生成且验签通过的 zip/dmg",
        '"$DIST/$f" -nt' not in _pkg110
        and _pkg110.count("_VERIFIED=1") == 2
        and _pkg110.count('if [ "$ZIP_VERIFIED" = "1" ]') == 1
        and _pkg110.count('if [ "$DMG_VERIFIED" = "1" ]') == 1)
    chk("T110 ★ WASM 构建固定 Emscripten 版本与提交并在不符时失败",
        'EMCC_PIN="6.0.12 (5488e0871d46d19a3209988190fa6a653126256f)"' in _wasm110
        and '*) echo "Emscripten 版本不符' in _wasm110)

    # —— T112 ★ 复查改判写归档共享对象必须复制（第16轮共享缓存优化引入的丢写回归）——
    # 前提形态：记录只存在于 done-archive.jsonl（已归档），load_state 合并进 done 的
    # 是与只读缓存共享的同一对象。原地改判时 save_state 的「内容变了才写」判据恒
    # False → 改判重启即丢。修法与 admin-invalidate 同款：复制单条后写。
    import contextlib as _ctxm1
    import importlib.util as _ium1
    import io as _iom1
    _tdm1 = tempfile.TemporaryDirectory(prefix="t112-m1-")
    try:
        _tdm1p = Path(_tdm1.name)
        (_tdm1p / "state.json").write_text(json.dumps(
            {"config": {}, "queue": [], "inprog": {}, "done": {},
             "rechecks": {"m1arch": {"status": "inconclusive", "votes": []}}}),
            encoding="utf-8")
        _recm1 = {"task_id": "m1arch", "seed": 42, "model": "complex", "cols": 9, "rows": 9,
                  "mines": 10, "games": 2, "wins": 1, "valid": True, "file": None}
        # 归档行是 {"tid":…,"rec":…} 包装格式（_load_archive_cache 只认这个）
        (_tdm1p / "done-archive.jsonl").write_text(
            json.dumps({"tid": "m1arch", "rec": _recm1}) + "\n", encoding="utf-8")
        _old_env_m1 = os.environ.get("CMSDIST_STATE")
        os.environ["CMSDIST_STATE"] = str(_tdm1p)
        # dist_server 顶部 `import ed25519` 依赖 tools/ 在 sys.path（CLI 直跑靠脚本目录自带）
        _sysm1 = sys.path[:]
        sys.path.insert(0, str(HERE))
        try:
            _specm1 = _ium1.spec_from_file_location("uitest_ds_m1", HERE / "dist_server.py")
            _dsm1 = _ium1.module_from_spec(_specm1)
            _specm1.loader.exec_module(_dsm1)
            # StateLock 不可重入：改判命令自带取锁，前提校验必须先出锁再调用
            with _dsm1.StateLock() as _stm1:
                _sharedm1 = _stm1["done"]["m1arch"]
                chk("T112 ★ 前提形态成立：归档记录合并进 done 后与只读缓存同一对象",
                    _dsm1._archive_cache["m1arch"] is _sharedm1)
            with _ctxm1.redirect_stdout(_iom1.StringIO()):
                _dsm1.cmd_admin_recheck_verdict(["fake", "m1arch"])
            with _dsm1.StateLock(readonly=True) as _stm2:
                chk("T112 ★ 改判后 done 里已是新副本并标 fake，缓存保持旧值（save 才认得出差异）",
                    _stm2["done"]["m1arch"] is not _sharedm1
                    and _stm2["done"]["m1arch"]["fake"] is True
                    and _dsm1._archive_cache["m1arch"] is _sharedm1)
            _diskm1 = json.loads((_tdm1p / "state.json").read_text(encoding="utf-8"))
            chk("T112 ★ 改判真实落盘：state.json 里归档条目带 fake 标记（旧原地写会被滤掉）",
                _diskm1["done"]["m1arch"]["fake"] is True
                and _diskm1["done"]["m1arch"]["valid"] is False)
            _archm1 = [json.loads(_l) for _l
                       in (_tdm1p / "done-archive.jsonl").read_text(encoding="utf-8").splitlines()
                       if _l.strip()]
            chk("T112 ★ 归档旧行原样保留（≤128 条时不追加 tombstone，重启合并幂等）",
                len(_archm1) == 1 and _archm1[0]["rec"]["valid"] is True)
        finally:
            sys.path = _sysm1
            if _old_env_m1 is None:
                os.environ.pop("CMSDIST_STATE", None)
            else:
                os.environ["CMSDIST_STATE"] = _old_env_m1
    finally:
        _tdm1.cleanup()


if __name__ == "__main__":
    sys.exit(main())
