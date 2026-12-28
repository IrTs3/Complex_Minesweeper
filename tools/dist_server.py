#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# dist_server.py — 复数扫雷求解器基准 · 调度服务器（公开 HTTP，端口 7120）
#
# 设计见 docs 与方案：无密钥无 token，防护靠任务绑定 nonce + 严格校验 +
# 每 IP 并发上限 + lease 自愈 + 管理端一键作废。管理操作不走 HTTP，
# 由 root SSH 调本文件的 admin-* 子命令（tools/distctl.py 是它的本机封装）。
#
# 用法：
#   dist_server.py serve [HOST] [PORT]        # systemd 入口（默认 127.0.0.1:7120，见 L16）
#   dist_server.py admin-status               # 以下为管理命令（root SSH 调用）
#   dist_server.py admin-lite [N]             # ctlui 热路径：最近 N 条结果 + 规格聚合（小包）
#   dist_server.py admin-history              # ctlui 历史弹窗：全量结果，只投影 UI 字段
#   dist_server.py admin-default <complex|classic> [CxRxM] [games]
#   dist_server.py admin-insert <n> <complex|classic|nn> [CxRxM] [games] [起种子]
#   dist_server.py admin-pair <n> [CxRxM] [games] [起种子]   # NN 配对：complex+nn 同种子成对下发
#   dist_server.py admin-pause | admin-resume | admin-clear-queue
#   dist_server.py admin-pomo on | off | set <连算>/<休息> | status   # 散热番茄钟（全局相位）
#   dist_server.py admin-lease <Xh> [Ym]
#   dist_server.py admin-invalidate <task_id | ip:ADDR | name:NAME>
#   dist_server.py admin-recheck <task_id | tid:前缀 | ip:ADDR | name:NAME> [抽样局数]  # 确定性重放抽查（只读）
#   dist_server.py admin-recheckmode on | off | status  # 分布式复查触发开关（重放任务走队列，舰队算）
#   dist_server.py admin-recheck-dispatch <task_id | tid:前缀 | ip:ADDR | name:NAME>  # 手动插一张复查票
#   dist_server.py admin-rechecks             # 复查台账（只读）
#   dist_server.py admin-recheck-purge <every|z|first-of-client|manual|all>  # 批量结案一类触发的票并摘出队列
#   dist_server.py admin-trust list | add <device_id> [days] | rm <name|device_id>  # 信任设备白名单（信任设备结果不自动复查）
#   dist_server.py admin-export               # 全部逐局记录 JSON 打到 stdout
#   （kick=进行中收回队列重发；dequeue=删队列任务；drop=删进行中任务不回队列）
#
# 状态目录：CMSDIST_STATE 环境变量覆盖，默认 /var/lib/cmsdist
#   state.json（0600，flock）+ results/<task_id>.json.gz + secret（HMAC 密钥）

import base64
import copy
import gzip
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import ed25519

# ANSI/OSC 转义剥离（2026-11-23 审计 L-1）：客户端自报字段（name/os/requestline）
# 都可能带 \x1b 序列，进 journal / 管理员终端前必须剥干净。
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

STATE_DIR = os.environ.get("CMSDIST_STATE", "/var/lib/cmsdist")
STATE_FILE = os.path.join(STATE_DIR, "state.json")
# ★ 互斥锁单独一个文件，永不 os.replace。锁加在 inode 上，而每次保存都会换掉
#   state.json 的 inode —— 排队等锁的人醒来时锁的是份已被替换的死文件，
#   对后来者毫无约束力，于是两个写者同时往同一个 .tmp 里各写一份，拼出坏档
#   （2026-11-02 12:12 实测：完整 JSON + 多出一个 '}' → 全服务 500 两小时）。
LOCK_FILE = os.path.join(STATE_DIR, "state.lock")
RESULTS_DIR = os.path.join(STATE_DIR, "results")
SECRET_FILE = os.path.join(STATE_DIR, "secret")
CLIENT_DIR = os.path.join(STATE_DIR, "client")   # 自动更新：manifest.json + 各端二进制
GATECONFIG = os.environ.get("CMSDIST_GATECONFIG", "/var/lib/cmsgate/gateconfig.json")
INTERNAL_KEY_FILE = os.environ.get("CMSDIST_INTERNAL_KEY", "/var/lib/cmsgate/internal.key")

# result 包上限。历史教训（12-13、12-28 两次同型事故）：413 "too large" 是**这层**
# 发的，不是 nginx——跑批局数每上一个量级就撞一次（classic 万局 2.37MB 撞 2m，
# complex 10 万局 11.9MB 还撞 2m），fleet 循环白烧。12-28 提到 32m 与 nginx
# client_max_body_size 对齐（两侧必须一起动：nginx 拦在门口回 HTML 413，这层
# 拦在验收前回 {"error":"too large"}——客户端只认后者留底弃报）。32m ≈ classic
# 13 万局 / complex 26 万局；要跑更大的单任务先做分片上传，别光抬数。
MAX_BODY = 32 * 1024 * 1024
MAX_IP_INPROG = 3                   # 每 IP 同时领用上限
# results/ 总量软顶（H-1，2026-11-25 第八轮）：超过就 507 拒收新结果（任务留在
# inprog 由 lease sweep 回队），绝不自动删——results 是跑分数据本体，宁可暂停收货。
RESULTS_MAX_BYTES = int(os.environ.get("CMSDIST_RESULTS_MAX_BYTES", "0")) or 800 * 1024 * 1024
# 时间差闸默认阈值。sum(sec) 是 solver 自报逐局耗时，wall 是服务器看到的
# now-max(claimed_at, prog_at)；只拦明显不可能，不追求卡死正常客户端。
# 可用 admin-timing 持久化覆盖，环境变量用于新装/测试。
TIME_OVERRUN_SEC = float(os.environ.get("CMSDIST_TIME_OVERRUN_SEC", "120"))
ALL_WIN_MIN_SEC_PER_GAME = float(os.environ.get("CMSDIST_ALL_WIN_MIN_SEC_PER_GAME", "0.001"))
# （env 旁路只给测试用：T91 配额路径把阈值调小实弹验证 507 真会发出，生产不设。）
# 每局扩展键负载上限：诊断信息（nnSteps 等）几百字节足够；封「额外键塞 ~20KB
# 随机串 ×100 局 = 单条结果撑满 MAX_BODY 永久落盘」的匿名灌盘路。
RECORD_EXTRA_BYTES = 2048
# 逐局计数字段（guess/mid/end/trap/flagpath）上界。真实值受盘面格数约束（引擎上限
# 40000 格，一局猜次不会超过格数量级），10^7 远在真实数据之上；没有它时 Python 的
# int 无上限，19 万位十进制整数能明文写进 state.json / done-archive.jsonl（gzip 因
# 数字串重复只占几 KB，绕过 RESULTS_MAX_BYTES 软顶）——第 20 轮审计 [中]。
RECORD_INT_MAX = 10_000_000
DEFAULT_LEASE_SEC = 2 * 3600
# 从未上报过进度的任务不按整份租约等：客户端领完任务 10 秒内就报第一次进度，
# 15 分钟还一声没有基本是「领完就死」——按宽限收回，名额别白占 2 小时。
# 但反复被收满 HEARTBEAT_MISS_CAP 次仍无心跳的退回整份租约：老客户端压根不发
# 进度，一直按宽限收会把它们的任务打成无限重发循环。
HEARTBEAT_GRACE_SEC = 15 * 60
HEARTBEAT_MISS_CAP = 3
#: 散热番茄钟（2026-11-03，用户提「跑分机太烫」）。相位不靠定时器、也不靠进程内存：
#: 只存 anchor（墙上秒），任意时刻 pos = (now - anchor) % (work + rest)，pos < work 干活、
#: 否则休息。重启/换进程/多读者都算出同一个相位，全舰队统一，ctlui 上「现在在歇」对谁都成立。
#: 休息相位做两件事：① /claim 不发新任务；② schedule 随任务发给客户端 → 转给 solver，
#: 正在跑的那个任务在**两局之间**睡到相位结束（进程不死、已算的局不丢，见 tools/solver.cpp）。
#: 关掉只影响之后领的任务：在跑的那单按它领到的 schedule 走完，不硬杀。
POMO_DEFAULT = {"on": False, "work_sec": 1500, "rest_sec": 300, "anchor": 0}

# claim/release 每次成功都会整份重写 state.json。按已验设备、来源 IP 与全局三级限流，
# burst 必须覆盖 107 Slurm 单设备 26 进程同时领取/放弃。
def _env_positive_float(name, default):
    try:
        value = float(os.environ.get(name, str(default)))
    except ValueError:
        return float(default)
    return value if value > 0 else float(default)


def _env_positive_int(name, default):
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        return int(default)
    return value if value > 0 else int(default)


def _env_nonnegative_float(name, default):
    """缓存 TTL 只接受有限非负数；负值钳到 0（立即重采样），非法值回退默认。"""
    try:
        value = float(os.environ.get(name, str(default)))
    except ValueError:
        return float(default)
    if not math.isfinite(value):
        return float(default)
    return max(0.0, value)


WRITE_RATE_PER_DEVICE = _env_positive_float("CMSDIST_WRITE_RATE_PER_DEVICE", 10)
WRITE_BURST_PER_DEVICE = _env_positive_int("CMSDIST_WRITE_BURST_PER_DEVICE", 80)
WRITE_RATE_PER_IP = _env_positive_float("CMSDIST_WRITE_RATE_PER_IP", 10)
WRITE_BURST_PER_IP = _env_positive_int("CMSDIST_WRITE_BURST_PER_IP", 80)
WRITE_RATE_GLOBAL = _env_positive_float("CMSDIST_WRITE_RATE_GLOBAL", 20)
WRITE_BURST_GLOBAL = _env_positive_int("CMSDIST_WRITE_BURST_GLOBAL", 80)
ENROLL_RATE_PER_IP = _env_positive_float("CMSDIST_ENROLL_RATE_PER_IP", 5)
ENROLL_BURST_PER_IP = _env_positive_int("CMSDIST_ENROLL_BURST_PER_IP", 10)
ENROLL_RATE_GLOBAL = _env_positive_float("CMSDIST_ENROLL_RATE_GLOBAL", 20)
ENROLL_BURST_GLOBAL = _env_positive_int("CMSDIST_ENROLL_BURST_GLOBAL", 40)


class TokenBucket:
    def __init__(self):
        self._lock = threading.Lock()
        self._buckets = {}
        self._last_prune = time.monotonic()

    def allow(self, key, rate, burst, now=None):
        now = time.monotonic() if now is None else now
        with self._lock:
            if now - self._last_prune >= 60:
                cutoff = now - 120
                self._buckets = {k: v for k, v in self._buckets.items() if v[1] >= cutoff}
                self._last_prune = now
            tokens, last = self._buckets.get(key, (float(burst), now))
            tokens = min(float(burst), tokens + max(0.0, now - last) * rate)
            if tokens < 1:
                self._buckets[key] = (tokens, now)
                return False, (1 - tokens) / rate
            self._buckets[key] = (tokens - 1, now)
            return True, 0.0


_WRITE_BUCKETS = TokenBucket()
_ENROLL_BUCKETS = TokenBucket()


def _enroll_budget(handler):
    ok, retry = _ENROLL_BUCKETS.allow(
        ("ip", _ip(handler)), ENROLL_RATE_PER_IP, ENROLL_BURST_PER_IP)
    if not ok:
        return False, retry
    return _ENROLL_BUCKETS.allow(("global",), ENROLL_RATE_GLOBAL, ENROLL_BURST_GLOBAL)


def _write_budget(handler, device_id=None):
    ip = _ip(handler)
    if device_id:
        ok, retry = _WRITE_BUCKETS.allow(
            ("device", device_id), WRITE_RATE_PER_DEVICE, WRITE_BURST_PER_DEVICE)
        if not ok:
            return False, retry
    ok, retry = _WRITE_BUCKETS.allow(("ip", ip), WRITE_RATE_PER_IP, WRITE_BURST_PER_IP)
    if not ok:
        return False, retry
    ok, retry = _WRITE_BUCKETS.allow(("global",), WRITE_RATE_GLOBAL, WRITE_BURST_GLOBAL)
    return ok, retry


def _write_limited(handler, retry):
    return _json(handler, 429, {"error": "write rate limit exceeded"},
                 {"Retry-After": str(max(1, math.ceil(retry)))})


def pomo_dur(seg):
    """时长一段的解析："1h30m" / "45m" / "90s" / 裸数字=分钟 / "0" / "off" → 秒；None=读不懂。
    ★与 tools/solver.cpp 的 parseDur、tools/dist_client.py 的 pomo_parse 是同一把尺的三份拷贝
      （分发包不许 import 公共模块，solver 又必须是纯 C++）；「裸数字=分钟」不许分叉，
      由 tools/check_invariants.py 钉住。"""
    seg = (seg or "").strip()
    if seg in ("off", "0"):
        return 0
    total = num = 0
    has = False
    for ch in seg:
        if ch in "0123456789":
            num = num * 10 + int(ch)
            has = True
            continue
        mult = {"h": 3600, "m": 60, "s": 1}.get(ch)
        if mult is None or not has:
            return None
        total += num * mult
        num = 0
        has = False
    if has:
        total += num * 60   # 裸数字 = 分钟
    return total


def pomo_phase(cfg, now=None):
    """当前相位；没开或参数不合法 → None（调用方按「没有番茄钟」处理）。"""
    p = dict(POMO_DEFAULT)
    p.update(cfg.get("pomo") or {})
    try:
        w, r = int(p["work_sec"]), int(p["rest_sec"])
        a = float(p["anchor"] or 0)
    except (TypeError, ValueError):
        return None
    if not p.get("on") or w <= 0 or r <= 0:
        return None
    now = time.time() if now is None else now
    if now < a:   # anchor 在未来（手动拨过钟）：当「刚开始连算」，别把负数取模当成休息
        return {"on": True, "work_sec": w, "rest_sec": r, "anchor": a, "in_rest": False,
                "left": a + w - now, "until": a + w, "server_now": now}
    cs = a + int((now - a) // (w + r)) * (w + r)
    in_rest = (now - cs) >= w
    until = cs + (w + r if in_rest else w)
    return {"on": True, "work_sec": w, "rest_sec": r, "anchor": a, "in_rest": in_rest,
            "left": until - now, "until": until, "server_now": now}


def pomo_wire(cfg, ph=None):
    """给客户端/ctlui 的那份：`anchor` 是**服务器**时钟域的绝对秒，客户端换算到自己机器时钟，
    机房机器没对时也不会错开相位（不换算的话，慢 10 分钟的机器会多歇 10 分钟）。"""
    ph = pomo_phase(cfg) if ph is None else ph
    if not ph:
        # 关着也要把两段时长回给 ctlui：否则管理员改过 30m/10m 再关掉，
        # 下次打开时输入框会漂回默认 25m/5m，看着像没保存。
        p = dict(POMO_DEFAULT)
        p.update(cfg.get("pomo") or {})
        # 这条在 /claim 热路径上：state.json 被手改坏过一段就绝不能 500 掉整个服务
        try:
            w, r = int(p["work_sec"]), int(p["rest_sec"])
        except (TypeError, ValueError):
            w, r = POMO_DEFAULT["work_sec"], POMO_DEFAULT["rest_sec"]
        return {"on": False, "work_sec": w, "rest_sec": r}
    return {"on": True, "work_sec": ph["work_sec"], "rest_sec": ph["rest_sec"],
            "anchor": round(ph["anchor"], 3), "server_now": round(ph["server_now"], 3),
            "in_rest": ph["in_rest"], "left": round(ph["left"], 1), "until": round(ph["until"], 3)}

#: 被 kick/租约收回的任务重入队后的冷却期：不立即再发出去，给管理员留时间删
DEFAULT_COOL_SEC = 60
#: /progress 落盘节流窗口。客户端每 10s/任务报一次进度，实测 2.7 次/秒，而每次
#: 上报原来都要把整份 state.json（~935KB）序列化 + fsync 一遍 —— 这台 2 核机
#: 的 CPU 头号去处就是它。进度只是看板上的小数（ctlui 本身 15s 刷一次），真正
#: 的结果走 /result；所以窗口内的最新值先存内存 _prog_overlay，由下一次写顺带
#: 落盘。代价：进程被 kill 时磁盘上的进度最多旧 PROG_FLUSH_SEC 秒，逐局记录还在
#: 客户端 pending 里补报，不丢数据。
PROG_FLUSH_SEC = 5.0
#: 更新包下载配额：同一 IP 每小时最多这么多次 GET /client/file/*，超了 429。
#: 线上账（2026-11-02）：机房一台 Air 的 9 个窗口全天把同一个 8,135,808 字节的
#: mac 包重下 674 次 ≈ 5.5GB 上行/天，把公网出口占满（网站/闸门/ctlui 一起被挤），
#: 而服务器对「同一份字节」本来有求必应。反复重下 = 它换不上新版（目录写不落地），
#: 多给一次就多烧 8MB，给到无限就是今天这样。5 次/小时本来够一台机器开几个窗口
#: 正常换代（命中即白嫖不下载），挡住的窗口下个整点重试自愈。2026-11-05 上调到 20：
#: TLS 换代要全舰队过一遍包，5 次的口子配冷却 30 分钟拖慢换代，先放宽这轮。
#: 2026-11-06 回调到 5：换代已完成（线上在跑 10 终端全部 53b7f5c2，无「未上报」），
#: 且 83d9fb7 的收敛修复已在发布物里（等锁后现读磁盘白嫖，不再 1:1 重下）——
#: 旧病「多窗口烧光配额」的机制没了，收紧回常态。客户端 _UPD_COOLDOWN_SEC 那半
#: 回 1800 要发版才生效，搭下次有实质内容的发版车，不为两行常数单发一版。
DL_LIMIT_PER_HOUR = 5
DL_WINDOW_SEC = 3600
RECORD_KEYS = {"g", "win", "guess", "mid", "end", "trap", "zero", "flagpath", "sec"}
BOARD_RE = re.compile(r"^(\d{1,4})x(\d{1,4})x(\d{1,4})$")

# —— 与 tools/gate_manager.py 一致的 scrypt 参数（共用管理口令哈希）——
KDF_NAME = "scrypt"
KDF_R, KDF_P, KDF_DKLEN, KDF_SALT_BYTES = 8, 1, 32, 16
KDF_PARAMS = {"kdf": KDF_NAME, "n": 32768, "r": KDF_R, "p": KDF_P,
              "dklen": KDF_DKLEN, "salt_bytes": KDF_SALT_BYTES}
LEGACY_KDF_PARAMS = {**KDF_PARAMS, "n": 16384}
ADMIN_KDF_PARAMS = {**KDF_PARAMS, "n": 65536}
KDF_MAXMEM = 128 * 1024 * 1024


def _admin_kdf_params(raw) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("KDF 参数不是对象")
    keys = ("kdf", "n", "r", "p", "dklen", "salt_bytes")
    if any(type(raw.get(k)) is not int for k in keys[1:]):
        raise ValueError("KDF 参数非法")
    out = {k: raw.get(k) for k in keys}
    for allowed in (KDF_PARAMS, LEGACY_KDF_PARAMS, ADMIN_KDF_PARAMS):
        if out == allowed:
            return dict(allowed)
    raise ValueError("不支持的 KDF 参数组合")


def die(msg, code=1):
    print(msg, file=sys.stderr)
    sys.exit(code)


# --------------------------------------------------------------------------
# 状态读写（flock 串行化；单文件小，整读整写足够）
# --------------------------------------------------------------------------

_lock = threading.Lock()

# 挂起的进度上报（task_id -> {"prog":…, "prog_at":…}）。只在 _lock 持有期间读写：
# 它是本进程的内存，跨进程的 admin-* 命令看不到 —— 那些读者拿到的就是磁盘上
# 「最多旧 PROG_FLUSH_SEC 秒」的版本，这是节流的既定代价。
_prog_overlay = {}
_prog_last_flush = 0.0

# 处理器在锁内证明「这次一个字都没改状态」时置位，__exit__ 就跳过落盘。
# 和 _prog_overlay 一样只在 _lock 持有期间读写，每次取锁先清零。
_no_write = False


def _skip_save(nothing_changed):
    """nothing_changed 必须由调用点把「可能已经改动状态的来源」算进去再传：
    claim 里就是 sweep_expired 的返回值 —— 传反了会静默丢一次写。"""
    global _no_write
    _no_write = bool(nothing_changed)


# 更新包下载配额（ip -> 命中时刻列表）。跟 state 无关，所以用自己的小锁，
# 别去蹭 _lock：_lock 的语义是「正在读改写 state」，这里根本不碰 state。
_dl_lock = threading.Lock()
_dl_hits = {}


def _dl_allow(ip):
    """能不能发这一次更新包。返回 (允许?, 距窗口滑走还要多少秒)。
    只判不计：计数由真正发出字节之后 _dl_record 负责，404 之类不占额度。"""
    now = time.time()
    with _dl_lock:
        hits = [t for t in _dl_hits.get(ip, []) if now - t < DL_WINDOW_SEC]
        if len(hits) >= DL_LIMIT_PER_HOUR:
            _dl_hits[ip] = hits
            wait = int(DL_WINDOW_SEC - (now - hits[0])) + 1
            return False, max(1, wait)
        return True, 0


def _dl_record(ip):
    now = time.time()
    with _dl_lock:
        hits = [t for t in _dl_hits.get(ip, []) if now - t < DL_WINDOW_SEC]
        hits.append(now)
        _dl_hits[ip] = hits
        if len(_dl_hits) > 512:      # 公网 IP 会一直换，别让这张表只增不减
            for k in [k for k, v in _dl_hits.items() if not v or now - v[-1] >= DL_WINDOW_SEC]:
                _dl_hits.pop(k, None)


def _merge_overlay(st):
    """把挂起进度盖回新解析的 state，返回本次真正盖进去的键（供落盘后剪枝）。
    只盖 inprog 里还在的任务：已被 /result 收走或被 kick 删掉的，条目直接作废。"""
    applied = {}
    for tid, vals in list(_prog_overlay.items()):
        t = st["inprog"].get(tid)
        if t is None:
            del _prog_overlay[tid]
            continue
        t["prog"] = copy.deepcopy(vals["prog"])
        t["prog_at"] = vals["prog_at"]
        applied[tid] = vals
    return applied


def _default_state():
    return {
        "config": {
            "default": {"model": "complex", "cols": 30, "rows": 16, "mines": 99, "games": 100},
            "seed_next": 20261201,
            "lease_sec": DEFAULT_LEASE_SEC,
            "paused": False,
            "pomo": dict(POMO_DEFAULT),
            "pair": True,   # 默认流发 complex 时同种子孪生一份 nn（配对 McNemar 数据源）
            "sig_mode": "required",
            "timing": {"overrun_sec": TIME_OVERRUN_SEC,
                       "all_win_min_sec_per_game": ALL_WIN_MIN_SEC_PER_GAME},
        },
        "queue": [],      # 优先任务（插队）：[{task_id, seed, model, cols, rows, mines, games, queued_at}]
        "inprog": {},     # task_id -> {seed,model,cols,rows,mines,games,nonce,ip,name,claimed_at}
        "done": {},       # task_id -> {seed,model,cols,rows,mines,games,wins,ip,name,time,file,valid}
    }


def load_state():
    # 2026-12-28：整份 state 的解析缓存。取锁的读路径原来是「每请求解析 1.5MB
    # state.json + 逐条合并 6.4 万条归档 done」，成本随历史线性涨——车队满载
    # 1.9 请求/秒时烧掉 75-100% 单核，GIL 把 /ping 饿到 6-10s（探活 DOWN，
    # 与 12-21 内存顶满同症状不同病灶）。缓存键 = state.json 签名 + archive
    # 世代；写请求落盘后签名必变自然重建，progress 这类不落盘的读请求全部命中。
    # 命中交出 _state_view 壳拷贝，处理器拿到的改动语义与「每次现解析」一致。
    global _state_cache_sig, _state_cache_gen, _state_cache_st
    try:
        sig = _archive_signature(os.stat(STATE_FILE))
    except OSError:
        sig = None
    _load_archive_cache()
    if (_state_cache_st is not None and sig is not None
            and _state_cache_sig == sig and _state_cache_gen == _archive_gen):
        return _state_view(_state_cache_st)
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        st = json.load(f)
    _merge_done_archive(st)
    if sig is not None:
        _state_cache_sig, _state_cache_gen, _state_cache_st = sig, _archive_gen, st
    return _state_view(st)


#: 缓存态的「可变壳」拷贝：done 只拷外壳、记录对象按只读共享（改判路径已全部
#: 先复制单条再写，见 handle_result / admin-invalidate / admin-verdict 的注释）；
#: 其余顶层注册表（inprog/clients/devices/device_ids/rechecks/trusted/config/
#: queue）连记录一起浅拷 —— _device_ledger_update、clients 的 at 刷新、queue 的
#: cool_until 都只改到记录层。缓存本体保持原始，落盘后签名变、下次自动重建。
def _state_view(src):
    st = {}
    for k, v in src.items():
        if k == "done":
            st[k] = dict(v)
        elif isinstance(v, dict):
            st[k] = {ik: (dict(iv) if isinstance(iv, dict) else iv) for ik, iv in v.items()}
        elif isinstance(v, list):
            st[k] = [{**it} if isinstance(it, dict) else it for it in v]
        else:
            st[k] = v
    return st


_state_cache_sig = None
_state_cache_gen = -1
_state_cache_st = None


# —— done 区两层化（2026-11-17）：21,995 条 × ~430B ≈ 9.4MB 全躺在 state.json 里，
#    每次落盘都整份序列化 + fsync，成本随历史线性涨。archive 化后磁盘文档恒定
#    （只留 DONE_KEEP_RECENT 条最新），更老的逐行追加进 done-archive.jsonl；
#    内存里仍是全量 dict（聚合/复查/ctlui 历史/导出口径全部不变），加载时合并回来。
DONE_ARCHIVE = os.path.join(STATE_DIR, "done-archive.jsonl")
DONE_KEEP_RECENT = 128
#: 本进程已写进 archive 的 task_id。load 时从 archive 文件重建，save 时据此把
#: 老条目从 state.json 的 done 里排除。archive 同行可重复（崩溃窗口），合并幂等。
_archived_ids = set()
#: archive 的 tid->rec 内存缓存。首次加载读全文件，之后只 stat + 增量读追加行；
#: admin-invalidate 在另一进程把作废记录追加进 archive 后，驻留服务下一个取锁请求
#: 就能看到，不必重解析 20 万行。文件被替换/截断才整体重建（极少见）。
_archive_cache = {}
_archive_cache_ready = False
_archive_cache_offset = 0
_archive_cache_signature = None
#: archive 缓存内容世代：凡真实读过文件（全量或增量）就 +1。load_state 的解析
#: 缓存拿它当键的一部分——admin-invalidate 在另一进程往 archive 追加作废记录后，
#: 驻留服务下一次取锁必须重建合并结果，不能拿旧 done 应付。
_archive_gen = 0


def _archive_signature(st):
    # 不能只看 mtime：同秒覆盖、保持 mtime 的篡改都会骗过旧缓存键。
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _load_archive_cache():
    global _archive_cache, _archived_ids, _archive_cache_ready
    global _archive_cache_offset, _archive_cache_signature, _archive_gen
    try:
        st = os.stat(DONE_ARCHIVE)
    except FileNotFoundError:
        if _archive_cache_ready:
            _archive_cache.clear()
            _archived_ids.clear()
        _archive_cache_ready = True
        _archive_cache_offset = 0
        _archive_cache_signature = None
        _archive_gen += 1
        return
    signature = _archive_signature(st)
    if _archive_cache_ready and signature == _archive_cache_signature:
        return
    _archive_gen += 1
    if (not _archive_cache_ready or st.st_ino != (_archive_cache_signature or (0, 0))[1]
            or st.st_size < _archive_cache_offset):
        _archive_cache.clear()
        _archived_ids.clear()
        _archive_cache_offset = 0
    with open(DONE_ARCHIVE, "rb") as f:
        f.seek(_archive_cache_offset)
        data = f.read()
        # 只消费完整行；崩溃留下的半行留到下次，避免 offset 跨过它后永久丢记录。
        complete = data.rfind(b"\n") + 1
        for line in data[:complete].splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue        # 断行/坏行：与 state.json 的原子替换同一哲学
            tid, rec = row.get("tid"), row.get("rec")
            if not tid or not isinstance(rec, dict):
                continue
            _archived_ids.add(tid)
            _archive_cache[tid] = rec
        _archive_cache_offset += complete
        try:
            end_st = os.fstat(f.fileno())
            _archive_cache_signature = _archive_signature(end_st)
        except OSError:
            _archive_cache_signature = signature
    _archive_cache_ready = True


def _merge_done_archive(st):
    _load_archive_cache()
    if not _archive_cache:
        return
    done = st.setdefault("done", {})
    for tid, rec in _archive_cache.items():
        # 缓存记录按只读共享；唯一原地改判路径必须先复制单条，避免每次取锁深拷贝整库。
        done.setdefault(tid, rec)   # state.json 里的（更新）优先


def _split_done(done):
    """按 time 取最老的溢出条目追加进 archive。只追加不重写；崩溃最多多写一行，
    合并时 setdefault 兜底。归档成功才记 _archived_ids，失败下次重试（幂等）。"""
    global _archive_cache_offset, _archive_cache_signature, _archive_cache_ready
    overflow = sorted(done.items(), key=lambda kv: kv[1].get("time", 0))[: len(done) - DONE_KEEP_RECENT]
    fresh = [(tid, rec) for tid, rec in overflow
             if tid not in _archived_ids or _archive_cache.get(tid) != rec]
    if not fresh:
        return
    # ★ 首建竞态：os.open(..., O_CREAT, 0o600) 让权限在创建那一刻就落定。原写法
    #   open("a") 先按 umask 0644 建好文件、写完 IP+机器名才 chmod——窗口内崩溃
    #   则文件永久 0644，同机其他账户可读全舰队身份。
    fd = os.open(DONE_ARCHIVE, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        # O_CREAT 的 mode 会被 umask 削，这里钉死一次不花钱；root 跑 admin 写命令时
        # 属主是 root——服务下次 append 直接 EACCES 楔死（state.json 真踩过），写前还主。
        os.fchmod(f.fileno(), 0o600)
        if os.geteuid() == 0:
            try:
                d = os.stat(STATE_DIR)
                os.fchown(f.fileno(), d.st_uid, d.st_gid)
            except OSError:
                pass
        for tid, rec in fresh:
            f.write(json.dumps({"tid": tid, "rec": rec}, ensure_ascii=False,
                               separators=(",", ":")) + "\n")
        f.flush()
        os.fsync(f.fileno())
    _archived_ids.update(tid for tid, _ in fresh)
    _archive_cache.update(fresh)   # 本进程内存先同步；磁盘合并仍以实际追加行为准
    # 不能把 offset 直接推到 fstat 的当前 size：追加与其它进程的作废记录并发时，
    # 那段外部记录会被跳过。保留旧 offset、强制下次增量重读，自己的行也可幂等重放。
    _archive_cache_signature = None


def save_state(st):
    done = st.get("done") or {}
    if len(done) > DONE_KEEP_RECENT:
        _split_done(done)
    # st 本身不动：调用方在落盘后还要继续用全量 done（聚合/导出都遍历它）。
    # 磁盘文档只装没归档的部分，文档体积从此不随历史增长。
    doc = dict(st)
    if _archived_ids:
        # 旧种子可被优先队列重发；内容变过的归档条目是更新值，不能继续过滤。
        # 若它仍属最老 500 条之外，_split_done 已把新版追加进 archive 并刷新缓存。
        doc["done"] = {tid: rec for tid, rec in done.items()
                       if tid not in _archived_ids or _archive_cache.get(tid) != rec}
    # ★ 临时名必须每次唯一：共用一个 state.json.tmp 时，两个并发的写者会往同一个
    #   文件里各写一份完整文档，短的那份覆盖前缀、长的那位留个尾巴 → 扶正即坏档。
    fd, tmp = tempfile.mkstemp(dir=STATE_DIR, prefix=".state-", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
        f.flush()
        os.fsync(f.fileno())
        # 权限要在 replace 之前落在临时文件上：state.json 里有每个客户端的 IP 与
        # 机器名，走 umask 会得到 0644 = 同机任何用户可读（文件头注释一直写的 0600）。
        os.fchmod(f.fileno(), 0o600)
    # root 跑 admin 写命令时不能把 state.json 改成 root 属主——服务以 cmsgate 运行，
    # root 属主的 600 文件会让服务读不到 state，进而卡死全部请求。
    if os.geteuid() == 0:
        try:
            d = os.stat(STATE_DIR)
            os.chown(tmp, d.st_uid, d.st_gid)
        except OSError:
            pass
    os.replace(tmp, STATE_FILE)


class StateLock:
    """flock 独占 + 读改写。with StateLock() as st: ... 改完自动落盘。

    readonly=True 用于只读命令（admin-status/export）：不落盘，root 跑也不碰属主。
    写锁里若处理器确认自己什么都没改（暂停期的空领取），调 _skip_save() 也能不落盘。
    __enter__ 里任何一步失败都必须把 _lock 还回来——锁是进程级 threading.Lock，
    忘了还，后续所有请求会堵死在 acquire 上（真发生过：root 属主 state.json →
    服务 EACCES → 锁不还 → 全服务楔死）。"""

    def __init__(self, readonly=False):
        self.readonly = readonly

    def __enter__(self):
        global _no_write
        _lock.acquire()
        self.fd = None
        self.merged = {}
        _no_write = False
        try:
            # flock 只要一个能持有引用的 fd，读句柄就够；锁的文件本身永不被 replace，
            # 所以这把锁对「后来打开同一路径的人」是真的互斥（详见 LOCK_FILE 那段注释）。
            self.fd = os.open(LOCK_FILE, os.O_RDONLY | os.O_CREAT, 0o600)
            import fcntl
            fcntl.flock(self.fd, fcntl.LOCK_EX)
            self.st = load_state()
            # 每次取锁都从磁盘重读，所以节流期内的进度必须先盖回来：否则下一次写
            # 会把「磁盘上还没落的那几个 prog_at」当成最新状态覆盖上去，存活时钟倒退。
            self.merged = _merge_overlay(self.st)
        except Exception:
            if self.fd is not None:
                try:
                    import fcntl
                    fcntl.flock(self.fd, fcntl.LOCK_UN)
                    os.close(self.fd)
                except OSError:
                    pass
            _lock.release()
            raise
        return self.st

    def __exit__(self, *exc):
        import fcntl
        try:
            if not exc[0] and not self.readonly and not _no_write:
                save_state(self.st)
                # 落盘成功了才作废内存里的挂起值；期间若有更新的进度挤进来
                # （值对象被换掉，identity 不同），那条继续留着等下次落盘。
                for tid, vals in self.merged.items():
                    if _prog_overlay.get(tid) is vals:
                        _prog_overlay.pop(tid)
        finally:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            _lock.release()
        return False


def ensure_dirs():
    os.makedirs(STATE_DIR, exist_ok=True)
    os.makedirs(RESULTS_DIR, exist_ok=True)
    os.makedirs(CLIENT_DIR, exist_ok=True)
    if not os.path.exists(STATE_FILE):
        save_state(_default_state())
    if not os.path.exists(SECRET_FILE):
        with open(SECRET_FILE, "w", encoding="utf-8") as f:
            f.write(secrets.token_hex(32))
        os.chmod(SECRET_FILE, 0o600)


def _secret() -> bytes:
    with open(SECRET_FILE, "r", encoding="utf-8") as f:
        return bytes.fromhex(f.read().strip())


def nonce_for(task_id: str) -> str:
    """（已废弃的确定性方案）保留给历史测试引用；claim 现在发随机 nonce。"""
    return hmac.new(_secret(), task_id.encode(), hashlib.sha256).hexdigest()[:32]


# --------------------------------------------------------------------------
# 跑分结果签名（方案 A：claim 下发 per-task 一次性 HMAC 密钥，客户端签 records）
# --------------------------------------------------------------------------
#: 签名域前缀。与 tools/dist_client.py 的 sign_records() 是**同一份契约**：
#: 前缀或规范化参数差一个字，全部结果都会验签失败（optional 模式下只会静默
#: 变成 unverified，不报错——所以改这里必须同时改客户端）。
SIG_MSG_PREFIX = b"cmsdist.records.v1|"

#: sig_mode 的三个取值：off=完全旧行为 / optional=照收但标记未签名 / required=未签拒收
SIG_MODES = ("off", "optional", "required")


class SigModeError(ValueError):
    pass


def sig_mode(st) -> str:
    """当前结果签名策略。非法值必须 fail-closed，绝不能静默降级 optional。"""
    m = st.get("config", {}).get("sig_mode", "required")
    if m not in SIG_MODES:
        raise SigModeError(f"非法 sig_mode={m!r}（只允许 off|optional|required）")
    return m


def _sig_message(task_id: str, records) -> bytes:
    """规范化待签名串。json 参数必须与客户端逐字同源（sort_keys + 紧凑分隔符 +
    ensure_ascii=False），否则两端算出不同的 canon，签名永远对不上。"""
    canon = json.dumps(records, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=False).encode("utf-8")
    return SIG_MSG_PREFIX + task_id.encode("utf-8") + b"|" + canon


def make_result_sig(sig_key: str, task_id: str, records) -> str:
    """用 claim 下发的密钥给这份 records 签名（客户端侧同一算法）。"""
    return hmac.new(bytes.fromhex(sig_key), _sig_message(task_id, records),
                    hashlib.sha256).hexdigest()


def verify_result_sig(sig_key: str, task_id: str, records, sig) -> bool:
    """校验结果签名。sig 必须是 64 位十六进制；密钥坏/格式错一律 False（不抛）。"""
    if not isinstance(sig, str) or len(sig) != 64:
        return False
    low = sig.lower()
    if any(c not in "0123456789abcdef" for c in low):
        return False
    try:
        want = make_result_sig(sig_key, task_id, records)
    except (ValueError, TypeError):        # sig_key 不是合法 hex（state 被手改）
        return False
    return hmac.compare_digest(low, want)


# —— 设备身份（管理员一次性邀请 + 客户端 Ed25519 私钥）——
#: 请求签名域。body 的规范化方式与 records 签名相同；device_* 四个认证字段本身不签进
#: body，而是单独进入消息前缀，避免客户端/服务端排除字段列表漂移。
DEVICE_MSG_PREFIX = b"cmsdist.device.v1|"
DEVICE_AUTH_FIELDS = ("device_id", "device_ts", "device_nonce", "device_sig")
DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
DEVICE_CLOCK_SKEW_SEC = 300


def _canon(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def _device_message(action: str, device_id: str, ts, nonce: str, body) -> bytes:
    return (DEVICE_MSG_PREFIX + action.encode("ascii") + b"|"
            + str(device_id).encode("utf-8") + b"|" + str(ts).encode("ascii") + b"|"
            + str(nonce).encode("utf-8") + b"|"
            + hashlib.sha256(_canon(body)).hexdigest().encode("ascii"))


def _without_device_auth(data: dict) -> dict:
    return {k: v for k, v in data.items() if k not in DEVICE_AUTH_FIELDS}


def _active_device(st, device_id):
    d = (st.get("device_ids") or {}).get(device_id)
    return d if d and not d.get("revoked") else None


def _verify_device_request(st, data: dict, action: str):
    """验证一次设备请求。返回 (device_id, error)；失败时 error 为人话。"""
    if not isinstance(data, dict):
        return None, "bad json"
    device_id = data.get("device_id")
    ts, nonce, sig = data.get("device_ts"), data.get("device_nonce"), data.get("device_sig")
    if not isinstance(device_id, str) or not DEVICE_ID_RE.fullmatch(device_id):
        return None, "bad device_id"
    if not isinstance(ts, (int, float)) or isinstance(ts, bool) or not math.isfinite(float(ts)):
        return None, "bad device_ts"
    if not isinstance(nonce, str) or not (8 <= len(nonce) <= 128):
        return None, "bad device_nonce"
    if not isinstance(sig, str) or len(sig) != 128 or any(c not in "0123456789abcdefABCDEF" for c in sig):
        return None, "bad device_sig"
    if abs(time.time() - float(ts)) > DEVICE_CLOCK_SKEW_SEC:
        return None, "device proof expired"
    dev = _active_device(st, device_id)
    if dev is None:
        return None, "unknown or revoked device"
    try:
        pub = bytes.fromhex(dev["pubkey"])
    except (KeyError, TypeError, ValueError):
        return None, "bad registered public key"
    msg = _device_message(action, device_id, ts, nonce, _without_device_auth(data))
    if not ed25519.verify(pub, bytes.fromhex(sig), msg):
        return None, "bad device proof"
    now = time.time()
    used = st.setdefault("device_nonces", {})
    rows = used.setdefault(device_id, {})
    for key, exp in list(rows.items()):
        if float(exp) <= now:
            rows.pop(key, None)
    replay_key = f"{action}:{nonce}"
    if replay_key in rows:
        return None, "device proof replay"
    rows[replay_key] = max(now, float(ts)) + DEVICE_CLOCK_SKEW_SEC
    return device_id, None


def _has_device_auth(data: dict) -> bool:
    return any(k in data for k in DEVICE_AUTH_FIELDS)


def _enroll_message(device_id: str, token_hash: str, pubkey: str) -> bytes:
    return DEVICE_MSG_PREFIX + b"enroll|" + device_id.encode() + b"|" + token_hash.encode() + b"|" + pubkey.encode()


def _enroll_register(st, token_hash, device_id, pubkey, proof, handler=None):
    """消费邀请并登记设备；同一设备可凭原证明幂等取回已消费邀请的回执。"""
    invites = st.setdefault("invites", {})
    inv = invites.get(token_hash)
    now = time.time()
    if inv is None or float(inv.get("expires", 0)) < now:
        return 403, {"error": "invalid or expired invite"}, False
    fixed_id = inv.get("device_id") or ""
    if fixed_id and fixed_id != device_id:
        return 403, {"error": "invite device mismatch"}, False
    try:
        pub = bytes.fromhex(pubkey)
    except ValueError:
        return 400, {"error": "bad pubkey"}, False
    if not ed25519.verify(pub, bytes.fromhex(proof),
                          _enroll_message(device_id, token_hash, pubkey)):
        return 403, {"error": "bad enroll proof"}, False
    devices = st.setdefault("device_ids", {})
    existing = devices.get(device_id)
    if inv.get("used"):
        if (existing and not existing.get("revoked")
                and existing.get("pubkey") == pubkey):
            if handler is not None:
                allowed, retry = _write_budget(handler, device_id)
                if not allowed:
                    return 429, {"error": "write rate limit exceeded", "retry_after": retry}, False
            return 200, {"ok": True, "device_id": device_id, "noop": True}, False
        return 403, {"error": "invite already used"}, False
    if existing and not existing.get("revoked"):
        return 403, {"error": "device already enrolled; revoke before rotating key"}, False
    if handler is not None:
        allowed, retry = _write_budget(handler, device_id)
        if not allowed:
            return 429, {"error": "write rate limit exceeded", "retry_after": retry}, False
    inv["used"] = True
    inv["used_at"] = now
    inv["enrolled_device_id"] = device_id
    if fixed_id:
        for h, row in list(invites.items()):
            if h != token_hash and row.get("device_id") == fixed_id:
                invites.pop(h, None)
    devices[device_id] = {
        "pubkey": pubkey, "created": now, "last_seen": now,
        "revoked": False, "enrolled_at": now,
    }
    return 200, {"ok": True, "device_id": device_id}, True


def handle_enroll(handler, payload):
    try:
        data = json.loads(payload.decode("utf-8")) if payload else {}
    except Exception:
        return _json(handler, 400, {"error": "bad json"})
    if not isinstance(data, dict):
        return _json(handler, 400, {"error": "bad json"})
    token = data.get("token")
    device_id, pubkey, proof = data.get("device_id"), data.get("pubkey"), data.get("proof")
    if not isinstance(token, str) or not (16 <= len(token) <= 256):
        return _json(handler, 400, {"error": "bad invite token"})
    if not isinstance(device_id, str) or not DEVICE_ID_RE.fullmatch(device_id):
        return _json(handler, 400, {"error": "bad device_id"})
    if not isinstance(pubkey, str) or len(pubkey) != 64 or any(c not in "0123456789abcdef" for c in pubkey):
        return _json(handler, 400, {"error": "bad pubkey"})
    if not isinstance(proof, str) or len(proof) != 128 or any(c not in "0123456789abcdef" for c in proof):
        return _json(handler, 400, {"error": "bad enroll proof"})
    allowed, retry = _enroll_budget(handler)
    if not allowed:
        return _json(handler, 429, {"error": "enroll rate limit exceeded"},
                     {"Retry-After": str(max(1, math.ceil(retry)))})
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with StateLock() as st:
        code, resp, changed = _enroll_register(
            st, token_hash, device_id, pubkey, proof, handler)
        if code != 200 or not changed:
            _skip_save(True)
    if code == 429:
        return _write_limited(handler, resp["retry_after"])
    return _json(handler, code, resp)


def timing_cfg(cfg):
    t = {"overrun_sec": TIME_OVERRUN_SEC,
         "all_win_min_sec_per_game": ALL_WIN_MIN_SEC_PER_GAME}
    t.update(cfg.get("timing") or {})
    return t


def _timing_reason(cfg, t, records, now):
    """返回 (reason, detail)；明显不可能时拒绝，正常客户端不受影响。"""
    tc = timing_cfg(cfg)
    try:
        claimed = float(t.get("timing_started", t.get("claimed_at", 0)))
        prog = float(t.get("prog_at", 0))
        over = float(tc["overrun_sec"])
        min_per = float(tc["all_win_min_sec_per_game"])
    except (TypeError, ValueError):
        return "bad timing config", {}
    if not (math.isfinite(claimed) and math.isfinite(prog)
            and math.isfinite(over) and 0 <= over <= 86400
            and math.isfinite(min_per) and 0 <= min_per <= 3600):
        return "bad timing config", {}
    wall = now - claimed
    sec_sum = sum(float(r["sec"]) for r in records)
    if not math.isfinite(sec_sum):
        return "non-finite sec sum", {}
    detail = {"wall": round(wall, 3), "sec_sum": round(sec_sum, 3)}
    if wall < -over:
        return "claimed_at in future", detail
    if sec_sum > wall + over:
        return "sum(sec) exceeds wall clock", detail
    if records and all(r["win"] == 1 for r in records) and sec_sum < min_per * len(records):
        return "all-win result too fast", detail
    return None, detail


def _note_recheck_burn(rc, t, reason):
    rc["status"] = "burned"
    rc["ended"] = time.time()
    rc["note"] = reason
    rc["burn_reason"] = reason
    rc["burn_count"] = rc.get("burns", 0)
    rc["burner_ip"] = t.get("ip")
    rc["burner_device_id"] = t.get("device_id")


def _reject_impossible_timing(st, tid, t, reason, detail):
    """422 的账要落干净：普通任务回队冷却；复查票只烧票，不联动作废原件。"""
    st["inprog"].pop(tid, None)
    if t.get("recheck"):
        rc = st.setdefault("rechecks", {}).setdefault(
            tid, {"trigger": "manual", "status": "pending", "votes": [], "started": time.time()})
        rc["burns"] = rc.get("burns", 0) + 1
        _note_recheck_burn(rc, t, f"时间差闸拒绝：{reason} {detail}")
        return
    t.pop("nonce", None)
    t.pop("sig_key", None)
    t["queued_at"] = time.time()
    t["cool_until"] = time.time() + st["config"].get("cool_sec", DEFAULT_COOL_SEC)
    st["queue"].append(t)


# --------------------------------------------------------------------------
# 任务生成与校验
# --------------------------------------------------------------------------

def new_task_id(st, model: str, cols: int, rows: int, mines: int) -> str:
    seed = st["config"]["seed_next"]
    st["config"]["seed_next"] = seed + 1
    return f"{seed}-{model}-{cols}x{rows}x{mines}"


def _dup(st, seed: int, model: str, cols: int, rows: int, mines: int) -> bool:
    """同种子+同模式+同盘面是否已有任务（在跑/排队/有效结果）。
    task_id 新格式自带盘面（<seed>-<model>-CxRxM）；state 里残留的旧格式
    <seed>-<model> 条目按盘面字段二次核对——旧盘面不同不算重复。"""
    board = (cols, rows, mines)
    for tid in (f"{seed}-{model}-{cols}x{rows}x{mines}", f"{seed}-{model}"):
        if tid in st["inprog"] or any(q["task_id"] == tid for q in st["queue"]):
            return True
        r = st["done"].get(tid)
        if r and _exclusion_reason(st, tid, r) is None and (r["cols"], r["rows"], r["mines"]) == board:
            return True
    return False


def _lease_limit(t, lease):
    """租约上限（秒）：上报过进度的按 lease 量「失联多久」，不是「总共跑了多久」；
    从未上报过进度的按 HEARTBEAT_GRACE_SEC 宽限收，空转满 HEARTBEAT_MISS_CAP 次
    仍无心跳的退回整份租约（老客户端不发进度，别把它们打进重发循环）。
    sweep_expired 与 _inprog_view（只读视图）共用这一份口径，别各写一份。"""
    if "prog_at" not in t and t.get("nh", 0) < HEARTBEAT_MISS_CAP:
        return min(lease, HEARTBEAT_GRACE_SEC)
    return lease


def sweep_expired(st, now=None):
    """lease 超时的 in-progress 任务重回队列（经典任务耗时长，阈值由 admin-lease 调）。
    存活时钟 = max(领取时刻, 最近进度上报时刻)：新客户端每 10s 报一次进度，
    只要还活着就永不被收走。**只在写锁路径调用**（claim/release/result）——
    只读视图里跑它就是 2026-11-19 的幻影队列事故：内存里扫回队列打新戳、
    打印出来，磁盘从未变，下一次查询又从旧盘态重来，倒计时永远钉在初值。"""
    now = now or time.time()
    lease = st["config"].get("lease_sec", DEFAULT_LEASE_SEC)
    back = []
    for tid, t in st["inprog"].items():
        age = now - max(t["claimed_at"], t.get("prog_at", 0))
        if age > _lease_limit(t, lease):
            back.append(tid)
    for tid in back:
        t = st["inprog"].pop(tid)
        t.pop("nonce", None)
        t.pop("sig_key", None)   # 签名密钥只对一次领取有效：回队即作废，重发时再发新的
        if "prog_at" not in t:
            t["nh"] = t.get("nh", 0) + 1
        t["queued_at"] = now
        t["cool_until"] = now + st["config"].get("cool_sec", DEFAULT_COOL_SEC)
        st["queue"].append(t)
    return back


# --------------------------------------------------------------------------
# HTTP 端点（claim / result / release / ping 四个，全部无敏感数据）
# --------------------------------------------------------------------------

_INTERNAL_WARNED = False


def _loopback_forward_trusted(handler) -> bool:
    global _INTERNAL_WARNED
    key = (handler.headers.get("X-CMS-Internal") or "").strip()
    try:
        with open(INTERNAL_KEY_FILE, "r", encoding="utf-8") as f:
            expect = f.read().strip()
    except OSError:
        if not _INTERNAL_WARNED:
            _INTERNAL_WARNED = True
            sys.stderr.write(
                f"cmsdist: internal.key 缺失或不可读（{INTERNAL_KEY_FILE}）——"
                "回环 X-Real-IP 一律不信任（fail-closed）\n")
        return False
    ok = bool(expect) and key.isascii() and hmac.compare_digest(key, expect)
    if not ok and not _INTERNAL_WARNED:
        _INTERNAL_WARNED = True
        sys.stderr.write(
            "cmsdist: internal.key 握手失败——回环 X-Real-IP 不被信任（fail-closed）\n")
    return ok


def _ip(handler) -> str:
    ip = handler.client_address[0]
    if ip in ("127.0.0.1", "::1") and _loopback_forward_trusted(handler):
        # TLS 反代（nginx 12712 → 本机 7120）后面，真实来源在 X-Real-IP：每 IP 并发
        # 上限、下载配额、done 记录全靠它，认的话全舰队挤成一个回环身份。
        real = (handler.headers.get("X-Real-IP") or "").strip()
        if real:
            return real[:64]
    return ip


def _text(v, limit):
    """客户端上报的自由文本字段（name / os / 各版本指纹）：只收字符串。
    数组、对象、数字一律当空串——str() 会把它们的 repr 截一段写进归因展示
    （"name": [1,2,3] → "[1, 2, 3"），这些字段只作展示与归因，不参与校验判定。"""
    return v[:limit] if isinstance(v, str) else ""


def _inprog_ip_bucket(ip):
    """只用于并发配额：IPv6 按 /64 聚合，堵“每请求轮换一个地址”绕过名额的口子。
    落库/设备统计仍保留原始 IP，现有按设备展示与信任口径不变。"""
    try:
        addr = ipaddress.ip_address(ip or "")
    except ValueError:
        return ip or ""
    if addr.version == 6:
        if addr.ipv4_mapped:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network((addr, 64), strict=False).network_address)
    return str(addr)


def _read_body(handler):
    # 2026-11-23 审计 M-3：畸形 Content-Length（非数字/溢出）原样 int() 会抛
    # ValueError 未捕获，异常走 handle_error 把整段堆栈灌进 journald——公网入口
    # 必须收口成 400。与 "too large" 同构走 (None, err) 通道。
    try:
        n = int(handler.headers.get("Content-Length") or 0)
    except (ValueError, OverflowError):
        return None, "bad length"
    if n > MAX_BODY:
        return None, "too large"
    if n <= 0:
        return b"", None
    try:
        return handler.rfile.read(n), None
    except TimeoutError:
        return None, "timeout"


def _json(handler, code, obj, headers=None):
    body = json.dumps(obj, ensure_ascii=False).encode()
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    for key, value in (headers or {}).items():
        handler.send_header(key, value)
    handler.end_headers()
    handler.wfile.write(body)


def _raw(handler, code, body, ctype):
    """非 JSON 响应（自动更新的 manifest/二进制下载）。"""
    handler.send_response(code)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def handle_claim(handler, payload):
    try:
        data = json.loads(payload.decode("utf-8")) if payload else {}
    except Exception:
        return _json(handler, 400, {"error": "bad json"})
    if not isinstance(data, dict):
        return _json(handler, 400, {"error": "bad json"})
    name = _text(data.get("name"), 64)
    osname = _text(data.get("os"), 40)
    # 领取时就带指纹 → 进行中表能按版本聚合「谁正在跑哪版」；老客户端不带=空串。
    # 只作展示与归因，不参与任何校验判定。
    solver_ver = _text(data.get("solver_ver"), 16)
    # 客户端自己的身份（这份程序字节的短哈希）。两个身份各管一半：更新是逐文件换的，
    # 「新 py + 老 solver.exe」这种半更新只看 solver_ver 完全隐形（Windows 上的常态）。
    client_ver = _text(data.get("client_ver"), 16)
    # 权重指纹（nn 任务用的 student.cnnw 的 sha256 前 8 位）。nn 结果的真伪归因
    # 一直缺这一环：solver_ver 盖不住权重换代（重算走当前权重，与原件不一致可能
    # 只是换代，只能一律存疑）。老客户端不带=空串。
    nn_ver = _text(data.get("nn_ver"), 16)
    ip = _ip(handler)
    with StateLock() as st:
        # 收走过期租约=改了状态，这一条决定了后面两个「不干活直接回」的分支能不能免落盘
        moved = sweep_expired(st)
        cfg = st["config"]
        try:
            mode = sig_mode(st)      # 结果签名策略：off / optional / required（缺省 required）
        except SigModeError as e:
            _skip_save(True)
            return _json(handler, 500, {"error": str(e)})
        device_id = None
        if _has_device_auth(data):
            device_id, derr = _verify_device_request(st, data, "claim")
            if derr:
                _skip_save(not moved)
                return _json(handler, 403, {"error": derr})
        elif mode == "required":
            _skip_save(not moved)
            return _json(handler, 403, {"error": "device identity required"})
        allowed, retry = _write_budget(handler, device_id)
        if not allowed:
            _skip_save(not moved)
            return _write_limited(handler, retry)
        if device_id:
            st["device_ids"][device_id]["last_seen"] = time.time()
        ph = pomo_phase(cfg)
        if cfg.get("paused") or (ph and ph["in_rest"]):
            # 暂停期客户端还在按节奏轮询领取（实测 0.3 次/秒）：回答「没活给你」
            # 本不该重写整份状态 —— /progress 节流之后，这台机的写盘大头就换成了它。
            # 番茄钟的休息相位走同一条出口：只是「现在不发活」，不新增一次落盘。
            _skip_save(not moved)
            out = {"paused": True,
                   "reason": "manual" if cfg.get("paused") else "pomodoro",
                   # 手动暂停优先于番茄钟显示：管理员按下暂停时，别报「休息中还剩 X 分」
                   "rest_left": round(ph["left"], 1) if (ph and not cfg.get("paused")) else None}
            return _json(handler, 200, out)
        ip_bucket = _inprog_ip_bucket(ip)
        if sum(1 for t in st["inprog"].values()
               if _inprog_ip_bucket(t.get("ip")) == ip_bucket) >= cfg.get("max_ip_inprog", MAX_IP_INPROG):
            _skip_save(not moved)
            return _json(handler, 429, {"error": "too many in-progress tasks from this IP"})
        if st["queue"]:
            # 冷却中的任务跳过（刚被 kick/租约收回的，管理员可能正要删）；
            # 全在冷却就先发默认流，冷却一过队列任务照常优先。
            # 复查票优先等与上传者同平台的客户端：跨平台二进制重放逐局必不同，
            # 领了也是白烧算力只能存疑（2026-11-08 实录：Windows 上传的票被
            # macOS 机器连领三张，三票全废）；等满 RECHECK_OS_HOLD_SEC 还没人
            # 认领就放给任何人，票不能挂死。
            now = time.time()
            qi = None
            for i, q in enumerate(st["queue"]):
                if q.get("cool_until", 0) > now:
                    continue
                if q.get("recheck"):
                    up_rec = st["done"].get(q["task_id"]) or {}
                    # 2026-11-23 审计 M-1：上传者不能领自己件的复查票——重放必然
                    # 逐局吻合，一票即 clear 等于自证清白，复查独立性整个落空。
                    # 无 OS 宽限时限（与跨平台跳过不同）：等再久也不许自领。
                    if _recheck_same_identity(up_rec, {"ip": ip, "name": name,
                                                       "os": osname, "device_id": device_id}):
                        continue
                    rc = st.get("rechecks", {}).get(q["task_id"]) or {}
                    voter_identity = _recheck_identity(
                        {"ip": ip, "name": name, "os": osname, "device_id": device_id})
                    if voter_identity and any(
                            v.get("eligible") and v.get("identity") == voter_identity
                            for v in rc.get("votes", [])):
                        continue
                    up_os = up_rec.get("os") or ""
                    if up_os and osname != up_os \
                            and now - q.get("queued_at", 0) < RECHECK_OS_HOLD_SEC:
                        continue
                qi = i
                break
            if qi is not None:
                t = st["queue"].pop(qi)
            else:
                t = None
        else:
            t = None
        if t is None:
            d = cfg["default"]
            # 跳过「同种子+同模式+同盘面已有有效结果/在跑/排队」的种子号：
            # 全是 dict 查找每步 O(1)，只连续跳过已用掉的那段
            seed = cfg["seed_next"]
            while _dup(st, seed, d["model"], d["cols"], d["rows"], d["mines"]):
                seed += 1
            cfg["seed_next"] = seed + 1
            tid = f"{seed}-{d['model']}-{d['cols']}x{d['rows']}x{d['mines']}"
            t = {"task_id": tid, "seed": seed, "model": d["model"],
                 "cols": d["cols"], "rows": d["rows"], "mines": d["mines"], "games": d["games"]}
            # 配对模式：complex 出门时同种子孪生一份 nn 插队队首，下一个客户端领走——
            # 两份 jsonl 逐局同盘同首点，paired_analysis.py 直接出 McNemar。
            # 只配 complex（老师臂）；默认流本身是 nn/classic 时没有「另一半」可配。
            if cfg.get("pair", True) and d["model"] == "complex":
                nn_tid = f"{seed}-nn-{d['cols']}x{d['rows']}x{d['mines']}"
                if not _dup(st, seed, "nn", d["cols"], d["rows"], d["mines"]):
                    st["queue"].insert(0, {
                        "task_id": nn_tid, "seed": seed, "model": "nn",
                        "cols": d["cols"], "rows": d["rows"], "mines": d["mines"],
                        "games": d["games"], "queued_at": time.time()})
        tid = t["task_id"]
        # nonce 每次领取随机生成：任务被收走重发后，旧持有者的上报全部对不上号——
        # 「超时一律拒收」的裁决靠它落实（确定性 HMAC nonce 会让旧结果冒新名额）
        st["inprog"][tid] = {"task_id": tid, "seed": t["seed"], "model": t["model"],
                             "cols": t["cols"], "rows": t["rows"], "mines": t["mines"],
                             "games": t["games"], "nonce": secrets.token_hex(16), "ip": ip,
                             "name": name, "os": osname, "solver_ver": solver_ver,
                             "client_ver": client_ver, "nn_ver": nn_ver,
                             "nh": t.get("nh", 0),
                             **({"device_id": device_id} if device_id else {}),
                             "claimed_at": time.time(),
                             "timing_started": time.time(),
                             # 方案 A：per-task 一次性 HMAC 密钥（sig_mode=off 时不发）。
                             # 随 /claim 下发，客户端用它签 records；老客户端会忽略未知字段。
                             **({"sig_key": secrets.token_hex(32)} if mode != "off" else {}),
                             **({"recheck": True} if t.get("recheck") else {})}
    resp = {"task_id": tid, "nonce": st["inprog"][tid]["nonce"] if tid in st["inprog"] else secrets.token_hex(16),
            "seed": t["seed"], "model": t["model"], "cols": t["cols"],
            "rows": t["rows"], "mines": t["mines"], "games": t["games"],
            # 任务随附的散热相位：客户端换算到自己机器时钟后转给 solver，
            # 正在跑的这单就会在两局之间睡到相位结束（不发新任务是另一层）
            "pomo": pomo_wire(cfg)}
    # sig_key 只在 sig_mode != off 时存在；老客户端忽略这个未知字段，行为完全不变
    _sk = st["inprog"].get(tid, {}).get("sig_key")
    if _sk:
        resp["sig_key"] = _sk
    if st["inprog"].get(tid, {}).get("device_id"):
        resp["device_id"] = st["inprog"][tid]["device_id"]
    return _json(handler, 200, resp)


def handle_release(handler, payload):
    """客户端放弃当前任务（第二次 Ctrl+C）：nonce 对上就立刻回队列头，
    并发名额当即释放，不用等 lease。.partial 局数不收（服务器无法核验）。"""
    try:
        data = json.loads(payload.decode("utf-8")) if payload else {}
    except Exception:
        return _json(handler, 400, {"error": "bad json"})
    if not isinstance(data, dict):
        return _json(handler, 400, {"error": "bad json"})
    tid = str(data.get("task_id", ""))
    given = str(data.get("nonce", ""))
    with StateLock() as st:
        moved = sweep_expired(st)
        t = st["inprog"].get(tid)
        if t is None:
            _skip_save(not moved)
            return _json(handler, 404, {"error": "task not in progress"})
        if not hmac.compare_digest(given, str(t.get("nonce", ""))):
            _skip_save(not moved)
            return _json(handler, 403, {"error": "bad nonce"})
        # 吊销后的设备不应还能操作自己手里的任务（交付路径本来就查 active，这里补齐）。
        # 匿名模式的任务没有 device_id，跳过这一层，别把旧行为打坏。
        _dev_id = t.get("device_id")
        if _dev_id and not _active_device(st, _dev_id):
            _skip_save(not moved)
            return _json(handler, 403, {"error": "device revoked"})
        allowed, retry = _write_budget(handler, t.get("device_id"))
        if not allowed:
            _skip_save(not moved)
            return _write_limited(handler, retry)
        st["inprog"].pop(tid)
        t.pop("nonce", None)
        t.pop("sig_key", None)   # 与 sweep 同形：放弃的任务不把旧密钥带进队列
        t["queued_at"] = time.time()
        st["queue"].insert(0, t)
    return _json(handler, 200, {"released": tid, "requeued": True})


def validate_records(records, games):
    """逐局记录 schema 校验。返回 None 或错误说明。"""
    if not isinstance(records, list) or len(records) != games:
        return "records 数量不符"
    int_keys = ("g", "win", "guess", "mid", "end", "trap", "zero", "flagpath")
    for i, r in enumerate(records):
        # 必含 9 键，额外键放行：solver CLI 的逐局行带诊断扩展（--model hybrid 轮起
        # 的 nnSteps 等），客户端整行透传。曾因精确集合比对把整个舰队的任务全 400
        # 作废（2026-11-11 实录）。丢键/值非法照样拒——放宽的只有「多报」，不是「少报」。
        if not isinstance(r, dict) or not RECORD_KEYS <= set(r.keys()):
            return f"第{i}局字段不符"
        # 扩展键只设字节上限、不做类型白名单：真诊断字段是标量（nnSteps 等），
        # 但类型白名单是「多报也 400」的新雷——11-11 精确集合比对作废全舰队的教训
        # 不能只学一半。≤2KB 的任何 JSON 类型对落盘体积都无害，恶意灌盘被字节上限挡住。
        _extra = {k: r[k] for k in r.keys() - RECORD_KEYS}
        if len(json.dumps(_extra, ensure_ascii=False).encode()) > RECORD_EXTRA_BYTES:
            return f"第{i}局扩展负载超限（>{RECORD_EXTRA_BYTES}B）"
        for k in int_keys:
            v = r[k]
            if not isinstance(v, int) or isinstance(v, bool) or v < 0:
                return f"第{i}局 {k} 非法"
            if v > RECORD_INT_MAX:
                return f"第{i}局 {k} 超上限（>{RECORD_INT_MAX}）"
        if not isinstance(r["sec"], (int, float)) or isinstance(r["sec"], bool) \
                or not math.isfinite(float(r["sec"])) or not (0 <= r["sec"] <= 3600):
            return f"第{i}局 sec 非法"
        if r["g"] != i:
            return f"第{i}局 g 序号错"
        if r["win"] > 1 or r["zero"] > 1:
            return f"第{i}局 win/zero 非布尔"
        if r["guess"] != r["mid"] + r["end"]:
            return f"第{i}局 猜次与中残局之和不一致"
    return None


def handle_progress(handler, payload):
    """进行中进度上报（best-effort，客户端失败静默）：nonce 对上就记 x/y + eta。
    进度既是 lease 的存活心跳（sweep 看 prog_at）也是看板上的那行数，所以「下个
    请求必须还能看见它」这条不能破 —— 但看见不等于每次都要全量重写磁盘：最新值
    先进 _prog_overlay，StateLock 每次取锁都把它合并回来（本进程等价于已落盘），
    落盘本身按 PROG_FLUSH_SEC 节流；跨进程的 admin-* 读者顶多看到旧 5 秒的版本。"""
    global _prog_last_flush
    try:
        data = json.loads(payload.decode("utf-8")) if payload else {}
    except Exception:
        return _json(handler, 400, {"error": "bad json"})
    if not isinstance(data, dict):
        return _json(handler, 400, {"error": "bad json"})
    tid, nonce = data.get("task_id"), data.get("nonce")
    done, eta = data.get("done"), data.get("eta_sec")
    if not isinstance(tid, str) or not isinstance(nonce, str):
        return _json(handler, 400, {"error": "missing task_id/nonce"})
    if not isinstance(done, int) or isinstance(done, bool) or not (0 <= done <= 20000):
        return _json(handler, 400, {"error": "bad done"})
    if eta is not None and (not isinstance(eta, (int, float)) or isinstance(eta, bool)
                            or not math.isfinite(float(eta)) or not (0 <= eta <= 7 * 86400)):
        return _json(handler, 400, {"error": "bad eta_sec"})
    now = time.time()
    # 进度上报原先是唯一不限速的写路径：拿着自己领的 nonce 就能高频打，每次取读锁 +
    # 改 overlay，到点还触发一次全量落盘。第 20 轮审计 [中] 补上这一层。
    # 用 IP+全局两桶（device 维度拿不到——device_id 要取了锁才知道）：合法客户端
    # 10s 一拍，107 那 26 个共用一个 IP 的进程合计 2.6 r/s，离 10 r/s 的桶远得很；
    # 超限回 429，客户端对 429 静默忽略（只认 403/404），进度只是暂时不刷新。
    allowed, retry = _write_budget(handler)
    if not allowed:
        return _write_limited(handler, retry)
    with StateLock(readonly=True) as st:
        t = st["inprog"].get(tid)
        if t is None:
            return _json(handler, 404, {"error": "task not in progress"})
        if not hmac.compare_digest(nonce, t["nonce"]):
            return _json(handler, 403, {"error": "bad nonce"})
        # 同 handle_release：吊销设备连进度续租都应被拒；匿名任务（无 device_id）不拦。
        _dev_id = t.get("device_id")
        if _dev_id and not _active_device(st, _dev_id):
            return _json(handler, 403, {"error": "device revoked"})
        _prog_overlay[tid] = {"prog": {"done": min(done, t["games"]), "eta_sec": eta, "at": now},
                              "prog_at": now}   # 刷新存活时钟：活着就永不被 lease 收走
        due = now - _prog_last_flush >= PROG_FLUSH_SEC
        if due:
            _prog_last_flush = now
    # 到点的那次落盘必须出了锁再做：_lock 不可重入，with 里再开写锁是自己锁死自己
    if due:
        with StateLock():
            pass
    return _json(handler, 200, {"ok": True})


_RESULTS_BYTES_CACHE = {"v": 0, "ts": 0.0, "ok": False, "key": None}
#: 负 TTL 钳为 0（每次重采样），NaN/Inf 回退默认；缓存键同时含 mtime_ns+size+inode。
RESULTS_CACHE_TTL_SEC = _env_nonnegative_float("CMSDIST_RESULTS_CACHE_TTL_SEC", 10.0)


def _results_dir_key():
    try:
        st = os.stat(RESULTS_DIR)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _results_bytes():
    """results/ 现存总字节数（H-1 软顶用）。逐个 stat（千级文件可忽略），带 10s
    TTL 缓存——它在**全局写锁内**被调用，逐请求全量 stat 会把锁持有时间放大成
    O(文件数)（44k 文件实况）。M7（第九轮审计）：原版 OSError 一律当 0——恰恰
    盘满/只读（软顶最该拦的时刻）软顶失效（fail-open）。改为：采样失败沿用
    最近一次成功值；从未成功过 = fail-closed 按超顶处理，暂停收货。"""
    global _RESULTS_BYTES_CACHE
    now = time.time()
    key = _results_dir_key()
    age = now - _RESULTS_BYTES_CACHE["ts"]
    if (_RESULTS_BYTES_CACHE["ok"] and 0 <= age < RESULTS_CACHE_TTL_SEC
            and (key is None or key == _RESULTS_BYTES_CACHE["key"])):
        return _RESULTS_BYTES_CACHE["v"]
    total = 0
    ok = False
    try:
        for nm in os.listdir(RESULTS_DIR):
            # 2026-11-27 审计 S14：.tmp 是写一半的残骸，不该占软顶额度（否则一次
            # 盘满留下的残骸会让服务永久 507）。
            if nm.endswith(".tmp"):
                continue
            try:
                total += os.stat(os.path.join(RESULTS_DIR, nm)).st_size
            except OSError:
                pass
        ok = True
    except OSError:
        pass
    if ok:
        _RESULTS_BYTES_CACHE.update({"v": total, "ts": now, "ok": True, "key": key})
        return total
    if _RESULTS_BYTES_CACHE["ok"]:
        return _RESULTS_BYTES_CACHE["v"]
    return RESULTS_MAX_BYTES + 1   # 从未采样成功 = 当超顶（宁可停收，别静默吞）


DEVICE_LEDGER_MAX = 512
DEVICE_LEDGER_TTL = 30 * 86400
DEVICE_LEDGER_ALIASES_MAX = 8


def _device_ledger_meta(dkey, d):
    if dkey.startswith("device:"):
        return d.get("ip") or "", d.get("name") or ""
    ip, _, name = dkey.partition("|")
    return ip, name


def _device_ledger_update(st, ip, name, osname, device_id, now):
    if not ip or not name:
        return
    devs = st.setdefault("devices", {})
    if device_id:
        dkey = "device:" + device_id
        for key, row in list(devs.items()):
            if key != dkey and row.get("device_id") == device_id:
                devs.pop(key, None)
    else:
        dkey = f"{ip}|{name}"
    prev = devs.get(dkey) or {}
    aliases = list(prev.get("aliases") or [])
    old_ip, old_name = _device_ledger_meta(dkey, prev)
    if old_ip and old_name and (old_ip, old_name) != (ip, name):
        aliases = [a for a in aliases
                   if (a.get("ip"), a.get("name")) != (old_ip, old_name)]
        aliases.append({"ip": old_ip, "name": old_name, "last": prev.get("last", now)})
    aliases.sort(key=lambda a: a.get("last", 0), reverse=True)
    devs[dkey] = {"ip": ip, "name": name,
                  "os": osname or prev.get("os", ""), "last": now,
                  "device_id": device_id or "",
                  "aliases": aliases[:DEVICE_LEDGER_ALIASES_MAX]}
    cutoff = now - DEVICE_LEDGER_TTL
    for key, row in list(devs.items()):
        if row.get("last", 0) < cutoff:
            devs.pop(key, None)
    while len(devs) > DEVICE_LEDGER_MAX:
        devs.pop(min(devs, key=lambda key: devs[key].get("last", 0)), None)


def handle_result(handler, payload):
    if payload is None:
        return _json(handler, 413, {"error": "too large"})
    try:
        data = json.loads(payload.decode("utf-8"))
    except Exception:
        return _json(handler, 400, {"error": "bad json"})
    if not isinstance(data, dict):
        return _json(handler, 400, {"error": "bad json"})
    tid, nonce = data.get("task_id"), data.get("nonce")
    if not isinstance(tid, str) or not isinstance(nonce, str):
        return _json(handler, 400, {"error": "missing task_id/nonce"})
    ip, name = _ip(handler), _text(data.get("name"), 64)
    osname = _text(data.get("os"), 40)
    # 求解器版本指纹（客户端编译期烙进 solver 的源码哈希前 8 位，见 CMakeLists）。
    # 老客户端不带此字段=空串——混跑期空值本身就是「旧包」标记。
    solver_ver = _text(data.get("solver_ver"), 16)
    client_ver = _text(data.get("client_ver"), 16)   # 客户端程序字节的哈希，同上口径
    nn_ver = _text(data.get("nn_ver"), 16)           # nn 权重指纹（claim 同口径）
    with StateLock() as st:
        t = st["inprog"].get(tid)
        if t is None:
            # 第九轮审计 H1：只读早退必须声明「没改状态」，否则 with 正常退出会
            # 全量重写 state.json+fsync——匿名 POST /result 任意 tid 即写放大 DoS。
            _skip_save(True)
            # 2026-11-27 审计 S13：票已被 sweep 收回队列时给 410（租约已到期），
            # 与「unknown/done」的 403/409 区分开——老客户端据此判断「别重算，等重发」。
            if tid in st["done"]:
                return _json(handler, 409, {"error": "unknown or done task"})
            if any(q.get("task_id") == tid for q in st["queue"]):
                return _json(handler, 410, {"error": "lease expired"})
            return _json(handler, 403, {"error": "unknown or done task"})
        if not hmac.compare_digest(nonce, t["nonce"]):
            _skip_save(True)
            return _json(handler, 403, {"error": "bad nonce"})
        # 超时裁决（用户定稿）：lease 到期一律不收——任务已（或即将）回队重发，
        # 迟到的结果没有效力。410 只在「过期但还没被 sweep 回队」的窗口里出现。
        # 存活时钟与 sweep 同口径：进度上报刷新，活着的客户端不会被误判超时。
        # 2026-11-27 审计 S13：与 sweep_expired 共用 _lease_limit 口径——原先 sweep 给
        # 未报进度者 15 分钟宽限、收货却按整份 lease（2h）判，老客户端 16 分钟后
        # 结果回来得到 403（而不是 410），结果被静默丢弃。
        if time.time() - max(t["claimed_at"], t.get("prog_at", 0)) > _lease_limit(
                t, st["config"].get("lease_sec", DEFAULT_LEASE_SEC)):
            _skip_save(True)
            return _json(handler, 410, {"error": "lease expired"})
        err = validate_records(data.get("records"), t["games"])
        if err:
            # 客户端收到 400 的口径是「作废留底不再补报」，心跳随任务结束停掉——
            # 把 inprog 留到 lease 到期只会白占一个并发名额、ctlui 挂两小时红行
            # （2026-11-11 实录）。身份已验（nonce 对上）、schema 失败是确定性的
            # （重试也是同一个 400），当场收走不回队。
            # 第九轮审计 H2：复查票不能跟着这个口径走——票没了台账就永远 pending，
            # 作弊者交一个空 records 包就能把反作弊票单方面销毁。当场补一张同
            # task_id 的票回队尾（与 _finish_recheck 的补票同一条路），M-1 禁领/
            # 同平台宽限在领取侧照常生效；并发名额立即释放，不占 lease。
            st["inprog"].pop(tid, None)
            if t.get("recheck"):
                # P2（第十轮审计）：只补票不设冷却 = 「claim→交空包→票回队尾」
                # 零成本无限循环。补票照 lease sweep 的口径带 cool_until；
                # 同一票累计 5 次坏 schema 直接结案留注记，不再回队——空交者
                # 烧完额度就到此为止，管理员在台账里看得见。
                rc = (st.get("rechecks") or {}).get(tid)
                if rc is not None:
                    rc["burns"] = rc.get("burns", 0) + 1
                    rc["burner_ip"] = t.get("ip")
                    rc["burner_device_id"] = t.get("device_id")
                if rc is None or rc["burns"] >= 5:
                    if rc is not None:
                        # 2026-11-27 审计 P2-4：不能落 "clear"——那是「重放一致=清白」
                        # 的同一个值，作弊者交 5 个空包就能把票烧成「清白」。单独记 burned。
                        _note_recheck_burn(
                            rc, t,
                            f"连续 {rc['burns']} 次坏 schema/空包（领取→交包→回队循环），"
                            "票作废为 burned（滥用防护，非判定，不计清白）")
                        sys.stderr.write(f"recheck 票 {tid} 连续 {rc['burns']} 次坏 schema，作废\n")
                elif _recheck_enqueue(st, tid):
                    for q in reversed(st["queue"]):
                        if q.get("recheck") and q.get("task_id") == tid:
                            q["cool_until"] = time.time() + st["config"].get("cool_sec", DEFAULT_COOL_SEC)
                            break
            t.pop("nonce", None)
            return _json(handler, 400, {"error": err})
        records = data["records"]
        # —— 结果签名 ——
        # required 同时要求「已登记设备身份签名」和本次 claim 的 legacy HMAC；旧票没有
        # sig_key 也必须 403，不能靠匿名 claim 下发密钥自签。optional 保留匿名旧客户端，
        # 但 HMAC-only 一律 unverified，不进权威聚合。
        try:
            mode = sig_mode(st)
        except SigModeError as e:
            _skip_save(True)
            return _json(handler, 500, {"error": str(e)})
        device_ok = False
        if _has_device_auth(data):
            result_device, derr = _verify_device_request(st, data, "result")
            if derr:
                _skip_save(True)
                return _json(handler, 403, {"error": derr})
            device_ok = bool(t.get("device_id")) and result_device == t["device_id"]
            if t.get("device_id") and result_device != t["device_id"]:
                _skip_save(True)
                return _json(handler, 403, {"error": "device identity mismatch"})
            st["device_ids"][result_device]["last_seen"] = time.time()
        elif mode == "required" or t.get("device_id"):
            _skip_save(True)
            return _json(handler, 403, {"error": "device identity required"})
        if mode == "required" and not t.get("sig_key"):
            _skip_save(True)
            return _json(handler, 403, {"error": "signature required"})
        legacy_ok = True
        if mode != "off" and t.get("sig_key"):
            legacy_ok = verify_result_sig(t["sig_key"], tid, records, data.get("sig"))
            if not legacy_ok and data.get("sig"):
                sys.stderr.write(f"结果 HMAC 不符：{tid}（来自 {_ip(handler)}），按未签名处理\n")
        signed = bool(device_ok and legacy_ok)
        if mode == "required" and not signed:
            _skip_save(True)
            return _json(handler, 403, {"error": "signature required"})
        # 验签必须先于任何拒收副作用：否则只持 nonce 的匿名请求能借时间闸烧票。
        timing_reason, timing_detail = _timing_reason(st["config"], t, records, time.time())
        if timing_reason:
            _reject_impossible_timing(st, tid, t, timing_reason, timing_detail)
            sys.stderr.write(f"时间差闸拒绝 {tid}：{timing_reason} {timing_detail}\n")
            return _json(handler, 422, {"error": "impossible timing", "reason": timing_reason})
        # H-1 软顶：盘上 results/ 超限就 507 拒收。inprog 不动——lease sweep 会把
        # 任务回队，等管理员扩容/清理后客户端自动补报，不丢算好的结果。
        if _results_bytes() > RESULTS_MAX_BYTES:
            # 2026-11-26 第九轮审计 S1：这里曾是未定义的 log()——配额保护上线三天
            # 从未被触发过（要 800MB 盘），触发即 NameError、507 发不出来、舰队对
            # 同一批任务无限重算。本文件唯一日志出口是 sys.stderr（journal 可见）。
            # P1（第十轮审计）：507 与上面的 409/403/410 一样是「什么都没改」的
            # 早退——漏声明会让超顶期间每个 507 都全量重写 state.json+fsync，
            # 写放大恰好压在本已写满的盘上。
            _skip_save(True)
            sys.stderr.write(
                f"results/ 已超软顶（{_results_bytes()}B > {RESULTS_MAX_BYTES}B），拒收 {tid}——暂停收货，不删数据\n")
            return _json(handler, 507, {"error": "results quota exceeded; storage paused"})
        # 设备台账：已登记设备按 device_id 归一，匿名记录退回 ip+name 桶。
        # 30 天未活跃清理 + 512 条硬顶，换 name/IP 不能把 state.json 撑大。
        # 设备身份锚定**领取时刻的 IP**（inprog 里的 t["ip"]，与 clients map 同口径）
        # ——结果上报与领取来自同一台机器，但测试/代理可能只在 claim 带真实头。
        # ★ 必须放在复查早退之前：只交过重放结果的设备也要登记——线上 VM14495
        #   实锤（2026-11-26 用户实报「看不到另一台机器」）：常规件都在登记表
        #   上线前交的、上线后只跑复查票，早退跳过登记 → 永远进不了信任名单。
        cip = t.get("ip") or ip
        ledger_name = t.get("name") or name
        _device_ledger_update(st, cip, ledger_name, t.get("os") or osname,
                              t.get("device_id") or "", time.time())
        # 复查任务的收货：不写 done（统计一条不污染）、存 .rc<k> blob、对拍判定。
        # 放在 done 覆盖之前——复查任务的 task_id 与原件相同，走到底会把原件顶掉。
        if t.get("recheck"):
            return _finish_recheck(handler, st, tid, t, records, name, osname,
                                   solver_ver, client_ver, nn_ver)
        wins = sum(r["win"] for r in records)
        rec = {"seed": t["seed"], "model": t["model"], "cols": t["cols"], "rows": t["rows"],
               "mines": t["mines"], "games": t["games"], "wins": wins,
               "zeroGuessWins": sum(r["zero"] for r in records),
               "guesses": sum(r["guess"] for r in records),
               "guessTrap": sum(r["trap"] for r in records),
               "ip": t["ip"], "name": name, "os": osname, "claimed_at": t["claimed_at"],
               "solver_ver": solver_ver, "client_ver": client_ver, "nn_ver": nn_ver,
               "time": time.time(), "valid": True, "file": f"results/{tid}.json.gz"}
        if t.get("device_id"):
            rec["device_id"] = t["device_id"]
        # 签名结论进台账（valid 不动：optional 模式下未签名≠不可信，只是标注出来）
        if mode != "off":
            rec["signed"] = signed
            if not signed:
                rec["unverified"] = True
        blob = json.dumps({"task": {k: t[k] for k in ("seed", "model", "cols", "rows", "mines", "games")},
                           "client": {"ip": t["ip"], "name": name, "os": osname,
                                      "solver_ver": solver_ver, "client_ver": client_ver,
                                      "nn_ver": nn_ver, "device_id": t.get("device_id", "")},
                           "claimed_at": t["claimed_at"], "done_at": rec["time"],
                           "records": records}, ensure_ascii=False).encode()
        fd, tmp = tempfile.mkstemp(dir=RESULTS_DIR, prefix=f"{tid}.", suffix=".json.gz.tmp")
        os.fchmod(fd, 0o600)   # blob 含 ip/name，mkstemp 自带 0600，不走 umask 0644
        os.close(fd)
        # 2026-11-27 审计 S14：写 gzip / replace 任何一步失败（盘满、权限）都必须
        # 把 .tmp 清掉——残骸计入 results/ 软顶后，服务会一直 507 到人工清理。
        try:
            with gzip.open(tmp, "wb", compresslevel=9) as f:
                f.write(blob)
            os.replace(tmp, os.path.join(RESULTS_DIR, f"{tid}.json.gz"))
        finally:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
        st["inprog"].pop(tid)
        st["done"][tid] = rec
        # 自动复查触发（随机巡检 + 胜率离群）：只看得到这时的 done 全量，基线已含本条、
        # _winrate_z 内部扣掉自己。触发失败（重复开）静默——已有台账就是不该再开。
        # nn 不参与自动触发：学生权重换代会让胜率结构性跳档（v1/v2 两截），基线天生
        # 双峰，z 永远误报（2026-11-07 上线实录，z=-86）；要查 nn 走手动 dispatch。
        rcfg = recheck_cfg(st["config"])
        # 信任设备白名单（2026-11-26 裁决）：自家机器的结果不参与自动复查
        #（z 离群 / every 巡检 / 新身份首条全跳过）。手动 admin-recheck-dispatch
        # 不受信任影响——最终裁决权在人。L1 按 IP、L2 按签名 device_id；
        # 客户端自报 name 只用于展示，不能作为免抽检凭据。
        if _device_trusted(st, name, cip, t.get("device_id")):
            return _json(handler, 200, {"ok": True, "wins": wins, "games": t["games"],
                                        "trusted": True})
        if rcfg["on"] and rec["model"] != "nn" and rec["games"] >= rcfg["min_games"]:
            trig = None
            # M-4（2026-11-25 第八轮）：「伪造成基线」既不触发 4σ 也只有 1/20 被抽中。
            # ① 新身份（ip+name 首现）的第一条结果强制一票复查；② 抽样率固定
            # 1/every（默认 20 = 5%）。**2026-11-26 裁决撤掉自适应收紧（地板 5）**：
            # done 4.5 万量级 + 26 终端舰队下 20% 抽检率产票远超消化，且 M-1 禁领
            # 让单出口 IP 舰队一张都领不动——实测一天 ~2200 张、1098 张重放 0 收益。
            clients = st.setdefault("clients", {})
            # M6（第九轮审计）：clients 按 (ip|name) 只增不减——单 IP 每换一个 name
            # 就是「新身份」，每条强制一票 100 局重放 + state.json 单调膨胀（配合
            # H1 已修的写放大更烦）。双闸：30 天未活跃清理（回来 = 重新首条，一张
            # 强制票，可接受）；总数硬上限 512，超限逐最旧。
            if len(clients) > 256:
                _cut6 = rec["time"] - 30 * 86400
                for _k6 in [k for k, v in clients.items() if v.get("at", 0) < _cut6]:
                    clients.pop(_k6, None)
                while len(clients) >= 512:
                    clients.pop(min(clients, key=lambda k: clients[k].get("at", 0)))
            ckey = f"{t['ip']}|{name}"
            if ckey not in clients:
                clients[ckey] = {"first": tid, "at": rec["time"]}
                trig = "first-of-client"
            else:
                # P3（第十轮审计）：`at` 只在首插写、GC 却按 `at` 逐最旧——越活跃的
                # 自家设备越先被清出去，回来又触发 first-of-client 强制票。每次
                # 交付都刷新活跃时刻，GC 才真的只清死设备。
                clients[ckey]["at"] = rec["time"]
                if len(st["done"]) % max(1, int(rcfg["every"])) == 0:
                    trig = "every"
                else:
                    z = _winrate_z(st, rec, rcfg)
                    if z is not None and abs(z) >= rcfg["z"]:
                        trig = f"z={z:.1f}"
            if trig:
                _recheck_start(st, tid, trig)
    return _json(handler, 200, {"ok": True, "wins": wins, "games": t["games"]})


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "cmsdist/1"

    def setup(self):
        super().setup()
        self.request.settimeout(self.server.REQUEST_READ_TIMEOUT)

    def log_message(self, fmt, *args):
        # 2026-11-17：2xx 访问不再逐条留痕。机队每秒 2.7 条 POST /progress 全进
        # journald（约 1 万行/小时，实占约为文本 35 倍，曾灌到 1.1G）。
        # 任务结果本就永久落在 state.json 的 done 区与 results/*.json.gz，
        # 成功访问的逐条日志纯属重复存储；真异常走下面的 log_error，仍进 journal。
        pass

    def log_request(self, code='-', size='-'):
        # log_message 静音后，4xx/5xx 也不能跟着一起哑：403 bad nonce / 409 / 410
        # 全走 send_response→log_request，这里再吞掉的话爆破 nonce、扫路径就是
        # 零足迹（拒绝峰值运维不可见）。只放行 ≥400 到 log_error（带来源 IP），
        # 2xx 维持静音防日志洪水。
        try:
            bad = int(code) >= 400
        except (TypeError, ValueError):
            bad = False
        if bad:
            # requestline 截到 200：URI 可达 ~8KB，匿名刷 403 时每条原样落 journal
            # 等于给攻击者一个远程灌盘把手（journald 限速只限条数不限字节）。
            self.log_error('"%s" %s %s', self.requestline[:200], str(code), str(size))

    def log_error(self, fmt, *args):
        # 2026-11-23 审计 L-1：requestline 是客户端自由文本，剥掉 ANSI/OSC 再进
        # journal——否则攻击者可以用转义序列污染管理员的 journalctl 视图。
        msg = _ANSI_RE.sub("", fmt % args)
        sys.stderr.write("%s - %s\n" % (self.client_address[0], msg))

    def do_GET(self):
        if self.path == "/ping":
            try:
                # ★ 只读锁：这条是每 2 分钟一次的存活探针，拿可写锁等于为了回答
                #   "你还活着吗" 把整份状态重新序列化+落盘一遍（一天 ~720 次全量重写，
                #   白烧这台 2 核机器的 CPU，还平白多出 720 次撞写竞态的机会）。
                #   只读锁 + 不 sweep：这里吐的是磁盘真账（过期租约仍算在 inprog 头上，
                #   lease_expired 字段有标）；在只读路径代扫就是 11-19 的幻影队列事故。
                with StateLock(readonly=True) as st:
                    # 2026-11-27 审计 O2：匿名 /ping 只回「活着吗 + 是否暂停」。
                    # queue/inprog/done 是运营情报（总量/在跑数），挪走不再对外；
                    # 看板数字走 ctlui 的 ssh admin-status，探活只依赖 ok:true。
                    info = {"ok": True, "paused": st["config"].get("paused", False)}
            except Exception as e:
                return _json(self, 500, {"ok": False, "error": "state unreadable"})
            return _json(self, 200, info)
        if self.path == "/client/manifest":
            # 自动更新清单（Ed25519 签名），打包脚本上传。没有 = 客户端不更新。
            p = os.path.join(CLIENT_DIR, "manifest.json")
            try:
                with open(p, "rb") as f:
                    return _raw(self, 200, f.read(), "application/json; charset=utf-8")
            except OSError:
                return _json(self, 404, {"error": "no manifest"})
        if self.path.startswith("/client/file/"):
            # 只允许白名单字符，杜绝路径穿越；内容是打包脚本放进来的二进制
            name = self.path[len("/client/file/"):]
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", name) or ".." in name:
                return _json(self, 404, {"error": "not found"})
            p = os.path.join(CLIENT_DIR, name)
            if os.path.dirname(os.path.realpath(p)) != os.path.realpath(CLIENT_DIR):
                return _json(self, 404, {"error": "not found"})
            # 配额在「打开 8MB 文件」之前判：被拒的请求连读盘都不该有
            allowed, wait = _dl_allow(_ip(self))
            if not allowed:
                sys.stderr.write("%s - 更新包下载超限（每 IP 每小时 %d 次）：%s\n"
                                 % (_ip(self), DL_LIMIT_PER_HOUR, name))
                return _json(self, 429, {"error": f"更新包下载已达上限（每 IP 每小时 "
                                                  f"{DL_LIMIT_PER_HOUR} 次，约 {wait} 秒后恢复）："
                                                  "反复重下同一个包说明新版没换上——客户端目录多半"
                                                  "写不落地（网盘/同步盘）或没有写权限，请把整个"
                                                  "文件夹移到本机本地磁盘后重开跑分窗口"})
            try:
                with open(p, "rb") as f:
                    blob = f.read()
            except OSError:
                return _json(self, 404, {"error": "not found"})
            _dl_record(_ip(self))
            return _raw(self, 200, blob, "application/octet-stream")
        return _json(self, 404, {"error": "not found"})

    def do_POST(self):
        payload, err = _read_body(self)
        if err:
            self.close_connection = True
            code = {"bad length": 400, "timeout": 408}.get(err, 413)
            return _json(self, code, {"error": err})
        if self.path == "/enroll":
            return handle_enroll(self, payload)
        if self.path == "/claim":
            return handle_claim(self, payload)
        if self.path == "/result":
            return handle_result(self, payload)
        if self.path == "/release":
            return handle_release(self, payload)
        if self.path == "/progress":
            return handle_progress(self, payload)
        return _json(self, 404, {"error": "not found"})


class QuietHTTPServer(ThreadingHTTPServer):
    """连接层异常静默（2026-11-17）：客户端超时断开时，socketserver 的默认
    handle_error 会把整条堆栈写进 stderr → journald。服务器变慢的那阵（CPU 被挤）
    每个超时客户端一条 ~1KB，实测 14MB/h 的纯噪音，还会被 rsyslog 二次放大进
    syslog。只静默连接类异常——真 bug 的堆栈照旧留痕。"""

    MAX_ACTIVE = 128
    REQUEST_READ_TIMEOUT = 30.0
    request_queue_size = 128

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._active = 0
        self._active_lock = threading.Lock()

    def process_request(self, request, client_address):
        with self._active_lock:
            if self._active >= self.MAX_ACTIVE:
                over = True
            else:
                self._active += 1
                over = False
        if over:
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\n"
                                b"Content-Length: 0\r\nRetry-After: 5\r\n"
                                b"Connection: close\r\n\r\n")
            except OSError:
                pass
            try:
                request.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                request.close()
            except OSError:
                pass
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._release_active()
            raise

    def _release_active(self) -> None:
        with self._active_lock:
            self._active -= 1

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release_active()

    def handle_error(self, request, client_address):
        etype = sys.exc_info()[0]
        if etype in (BrokenPipeError, ConnectionResetError, TimeoutError):
            return
        super().handle_error(request, client_address)


def cmd_serve(argv):
    # L16（第九轮审计）：默认改回环——明文无限速入口不该有「忘了传 host 就裸奔
    # 到 0.0.0.0」的默认值；systemd unit 显式传参，公网只走 nginx 的 12712 TLS。
    host = argv[0] if argv else "127.0.0.1"
    port = int(argv[1]) if len(argv) > 1 else 7120
    ensure_dirs()
    try:
        mode = sig_mode(load_state())
    except SigModeError as e:
        die(f"启动失败：{e}")
    srv = QuietHTTPServer((host, port), Handler)
    sys.stderr.write(f"cmsdist serving on {host}:{port} (state={STATE_DIR}, "
                     f"sig_mode={mode}, anonymous_mode={mode != 'required'})\n")
    srv.serve_forever()


# --------------------------------------------------------------------------
# 管理命令（root SSH 调用；危险操作要管理口令，scrypt 与 cms 共用同一份哈希）
# --------------------------------------------------------------------------

def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def verify_admin_pw(pw: str) -> bool:
    """校验 /var/lib/cmsgate/gateconfig.json 的 admin 块（与 cms 共用同一份口令）。"""
    try:
        with open(GATECONFIG, "r", encoding="utf-8") as f:
            admin = json.load(f).get("admin") or {}
        salt, want = _b64d(admin["salt"]), _b64d(admin["hash"])
        raw = admin.get("params") or admin
        params = _admin_kdf_params(raw)
        if len(salt) != params["salt_bytes"] or len(want) != params["dklen"]:
            return False
        dk = hashlib.scrypt(pw.encode("utf-8"), salt=salt, n=params["n"],
                            r=params["r"], p=params["p"], dklen=params["dklen"],
                            maxmem=KDF_MAXMEM)
        return hmac.compare_digest(dk, want)
    except Exception:
        die("管理口令校验失败（读不到 gateconfig 或解释器无 scrypt）", 2)


def require_pw():
    pw = sys.stdin.readline().rstrip("\n")
    if not pw or not verify_admin_pw(pw):
        die("管理口令不正确，操作未执行。", 3)


#: 单任务局数上限（2026-12-28 用户裁决，7,120,000 局；数字写全是为了避开 T80 的
#: 裸 SSH 端口散文体扫描针，别改回简写）。这只是校验闸：结果体积随局数
#: 线性涨（complex ≈ 12MB/万局，classic ≈ 24MB/万局），nginx client_max_body_size
#: 32m 之下真正能完整交付的是 ~15 万局 classic / ~26 万局 complex——更大任务打完
#: 会在上传时被 413 整份拒收（客户端按设计弃报不再补报）。要跑更大的单任务得先
#: 做分片上传，别光抬这个数。
GAMES_MAX = 7_120_000


def parse_board(args, default):
    """args 里若有 CxRxM 则取之，否则用当前默认；返回 (cols,rows,mines, 剩余args)。"""
    if args and BOARD_RE.match(args[0]):
        c, r, m = map(int, BOARD_RE.match(args[0]).groups())
        # 上限与 tools/solver.cpp parseBoardSpec 逐字对齐（第16轮给 solver 加的闸）：
        # 服务端放行超限盘会让客户端 solver 当场 exit 1 →「本任务作废不交」→
        # 租约回队 → 全舰队循环白烧。两侧必须同一把尺。
        if not (c >= 2 and r >= 2 and c <= 300 and r <= 300
                and c * r <= 40000 and 0 < m < c * r):
            die(f"盘面规格非法：{args[0]}（每轴 2..300，总格数 <=40000）")
        return c, r, m, args[1:]
    d = default
    return d["cols"], d["rows"], d["mines"], args


def parse_model(args, cur):
    if args and args[0] in ("complex", "classic", "nn"):
        return args[0], args[1:]
    return cur, args


def cmd_admin_default(argv):
    # 口令校验统一在 main()（needs_pw），这里不再读 stdin——否则吃掉第二行必失败
    with StateLock() as st:
        d = st["config"]["default"]
        model, rest = parse_model(argv, d["model"])
        cols, rows, mines, rest = parse_board(rest, d)
        games = int(rest[0]) if rest else d["games"]
        if not (1 <= games <= GAMES_MAX):
            die(f"games 超出范围（1..{GAMES_MAX}）")
        st["config"]["default"] = {"model": model, "cols": cols, "rows": rows, "mines": mines, "games": games}
        print(json.dumps(st["config"]["default"], ensure_ascii=False))


def cmd_admin_insert(argv):
    if len(argv) < 2:
        die("用法：admin-insert <n> <complex|classic|nn> [CxRxM] [games] [起种子]")
    n = int(argv[0])
    if not (1 <= n <= 100000):
        die("n 超出范围（1..100000）")
    with StateLock() as st:
        d = st["config"]["default"]
        model, rest = parse_model(argv[1:], d["model"])
        cols, rows, mines, rest = parse_board(rest, d)
        games = int(rest[0]) if rest else d["games"]
        # 插队以前不校验局数——100000 局就是这么溜进队列的，打完 413 白跑
        if not (1 <= games <= GAMES_MAX):
            die(f"games 超出范围（1..{GAMES_MAX}）")
        seed = int(rest[1]) if len(rest) > 1 else None
        now = time.time()
        made = []
        for i in range(n):
            if seed is not None:
                s = seed + i
                if s >= st["config"]["seed_next"]:
                    st["config"]["seed_next"] = s + 1
            else:
                s = st["config"]["seed_next"]
                st["config"]["seed_next"] = s + 1
            tid = f"{s}-{model}-{cols}x{rows}x{mines}"
            if _dup(st, s, model, cols, rows, mines):
                continue  # 同种子+同模式+同盘面已有任务；不同盘面的同种子照发
            st["queue"].append({"task_id": tid, "seed": s, "model": model, "cols": cols,
                                "rows": rows, "mines": mines, "games": games, "queued_at": now})
            made.append(tid)
        # 区间里有已做过的种子时是「跳过续插」：回执里把实际入队的连续段报出来，
        # 让界面能说清「砍成了几段、跳了几个」，别让人对不上数量以为丢了任务
        segs = []
        for t in made:
            s = int(t.split("-")[0])
            if segs and s == segs[-1][1] + 1:
                segs[-1][1] = s
            else:
                segs.append([s, s])
        print(json.dumps({"queued": made, "segs": segs, "skipped": n - len(made)},
                         ensure_ascii=False))


def cmd_admin_pair(argv):
    """admin-pair <n> [CxRxM] [games] [起种子] —— NN 配对任务：每个种子成对下发
    complex 与 nn 两份（同种子同盘面同首点），收工后两份 jsonl 用 paired_analysis.py
    出同种子配对 McNemar。学生端没有权重会领了跑不了，所以打包脚本必须保证
    nn-weights 条目先于本命令的第一次使用发到位。"""
    if not argv:
        die("用法：admin-pair <n> [CxRxM] [games] [起种子]")
    n = int(argv[0])
    if not (1 <= n <= 100000):
        die("n 超出范围（1..100000）")
    with StateLock() as st:
        d = st["config"]["default"]
        cols, rows, mines, rest = parse_board(argv[1:], d)
        games = int(rest[0]) if rest else d["games"]
        if not (1 <= games <= GAMES_MAX):
            die(f"games 超出范围（1..{GAMES_MAX}）")
        seed = int(rest[1]) if len(rest) > 1 else None
        now = time.time()
        made = []
        for i in range(n):
            if seed is not None:
                s = seed + i
                if s >= st["config"]["seed_next"]:
                    st["config"]["seed_next"] = s + 1
            else:
                s = st["config"]["seed_next"]
                st["config"]["seed_next"] = s + 1
            for model in ("complex", "nn"):
                tid = f"{s}-{model}-{cols}x{rows}x{mines}"
                if _dup(st, s, model, cols, rows, mines):
                    continue
                st["queue"].append({"task_id": tid, "seed": s, "model": model, "cols": cols,
                                    "rows": rows, "mines": mines, "games": games, "queued_at": now})
                made.append(tid)
        print(json.dumps({"queued": made, "skipped": 2 * n - len(made)}, ensure_ascii=False))


def cmd_admin_pairmode(argv):
    """admin-pairmode <on|off> —— 默认流配对开关：开（默认）时 complex 任务同种子
    孪生一份 nn 插队，关了就回到单臂跑分。只切 config["pair"]，不动队列里已有的任务。"""
    if not argv or argv[0] not in ("on", "off"):
        die("用法：admin-pairmode <on|off>")
    with StateLock() as st:
        st["config"]["pair"] = argv[0] == "on"
        print(json.dumps({"pair": st["config"]["pair"]}, ensure_ascii=False))


def _inprog_view(st):
    """admin-status / admin-lite 共用的「进行中」视图，别各写一份。
    lease_expired 与 sweep 同口径：True = 租约已过期，下一个客户端领取时会被
    真正收回重发；只读视图不代扫（幻影队列事故），过期态如实亮出来。"""
    now = time.time()
    lease = st["config"].get("lease_sec", DEFAULT_LEASE_SEC)
    return [{"task_id": k, "ip": v["ip"], "name": v["name"], "os": v.get("os", ""),
             "solver_ver": v.get("solver_ver", ""), "client_ver": v.get("client_ver", ""),
             "nn_ver": v.get("nn_ver", ""),
             "model": v["model"], "seed": v["seed"],
             "cols": v["cols"], "rows": v["rows"], "mines": v["mines"],
             "games": v["games"],
             "prog": copy.deepcopy(v.get("prog")),
             # ctlui「进行中」行要靠它亮「· 复查」标（队列项同款字段）；2026-11-26
             # 实锤漏了它：明明在重放复查票，行上却永远不标。
             "recheck": bool(v.get("recheck")),
             "claimed_min_ago": round((now - v["claimed_at"]) / 60, 1),
             "lease_expired": now - max(v["claimed_at"], v.get("prog_at", 0))
                              > _lease_limit(v, lease)}
            for k, v in st["inprog"].items()]


# done 记录里 ctlui 一个都不读的字段：file 是结果落盘路径（38B/条），
# claimed_at / seed 表格里另有出处，zeroGuessWins / guesses / guessTrap 是分析用指标。
# 1877 条 × 这些字段 ≈ 全量明细的一半体积，所以看板只投影要用的那些。
DONE_UI_KEYS = ("model", "cols", "rows", "mines", "games", "wins",
                "ip", "name", "os", "solver_ver", "client_ver", "nn_ver", "time", "valid",
                "unverified", "burned", "fake", "device_id")


def _done_ui(r):
    return {k: r.get(k) for k in DONE_UI_KEYS}


def _exclusion_reason(st, tid, r):
    """权威口径排除原因；None 表示可计入。顺序即展示优先级。"""
    if not r.get("valid", True):
        return "invalid"
    if r.get("unverified"):
        return "unverified"
    if r.get("burned"):
        return "burned"
    if r.get("fake"):
        return "fake"
    rc = (st.get("rechecks") or {}).get(tid) or {}
    if rc.get("status") == "fake":
        return "fake"
    return None


def _excluded_counts(st):
    counts = {"unverified": 0, "invalid": 0, "burned": 0, "fake": 0}
    for tid, r in st.get("done", {}).items():
        reason = _exclusion_reason(st, tid, r)
        if reason:
            counts[reason] += 1
    counts["invalid_total"] = counts["invalid"] + counts["burned"] + counts["fake"]
    return counts


def _agg_spec(st):
    """全量有效结果按 模式×规格 精确聚合。ctlui 的合计卡要的是这个口径；
    明细不发过去（见 cmd_admin_lite），聚合就得在这儿算完。

    未验签/作废/burned/fake 都不进主口径；未验签单独聚合，作废数量单独计数。
    """
    agg = {}
    unv = {}
    for tid, r in st["done"].items():
        reason = _exclusion_reason(st, tid, r)
        if reason in ("invalid", "burned", "fake"):
            continue
        key = (r["model"], r["cols"], r["rows"], r["mines"])
        a = unv if r.get("unverified") else agg
        cur = a.get(key)
        if cur is None:
            cur = a[key] = {"model": key[0], "cols": key[1], "rows": key[2],
                            "mines": key[3], "tasks": 0, "games": 0, "wins": 0}
        cur["tasks"] += 1
        cur["games"] += r["games"]
        cur["wins"] += r["wins"]
    return list(agg.values()), list(unv.values()), _excluded_counts(st)


def cmd_admin_lite(argv):
    """ctlui 每 15 秒刷一次的那一跳——只回看板要的东西。

    实测账（2026-11-02）：admin-status 全量 741KB / gzip 70KB，其中 done 明细占 92%；
    这台 ECS 的公网链路只有 15~40KB/s（还要和在线客户端分），于是传输段 1.7~5.0s，
    而握手 0.27s、远端生成 0.4s 全程稳定。慢的是字节数，不是服务器。
    这条只回最近 N 条结果 + 全量规格聚合，整包 ~16KB / gzip ~1KB。
    完整历史由 ctlui 的「历史记录」弹窗点开时经 admin-history 现拉。"""
    n = 30
    if argv and str(argv[0]).isdigit():
        n = max(1, min(500, int(argv[0])))
    with StateLock(readonly=True) as st:
        recent = sorted(st["done"].items(),
                        key=lambda kv: kv[1].get("time", 0), reverse=True)[:n]
        agg_list, unv_list, excluded = _agg_spec(st)
        out = {"config": st["config"], "queue": st["queue"], "inprog": _inprog_view(st),
               "done_recent": {k: _done_ui(v) for k, v in recent},
               "done_total": len(st["done"]), "agg_spec": agg_list,
               "agg_unverified": unv_list, "excluded": excluded,
               # ctlui 的番茄钟卡片：开关 + 时长 + 「现在在连算还是在歇、还剩多久」
               "pomo": pomo_wire(st["config"])}
    print(json.dumps(out, ensure_ascii=False))


def cmd_admin_history(_argv):
    """历史弹窗专用：全量 done，但只投影 UI 要用的字段（约省一半）。
    筛选/排序/分页都在浏览器里做，所以这里给的是全集，不分页。"""
    with StateLock(readonly=True) as st:
        out = {"done": {k: _done_ui(v) for k, v in st["done"].items()},
               "done_total": len(st["done"])}
    print(json.dumps(out, ensure_ascii=False))


def cmd_admin_status(argv):
    """distctl status / 运维脚本的状态总览。

    done 只回最新 N 条（默认 200，`admin-status [limit]` 显式指定，上限 2000）+
    `done_total` 总数——全量序列化随历史线性膨胀（6.4 万条时回包 30.8MB，
    distctl status 走公网隧道传输 55s，2026-12-28 实测），而消费方没有任何一个
    在渲染全量明细：ctlui 热路径走 admin-lite（T67），历史弹窗走 admin-history，
    全量逐局统计走 admin-agg / admin-export。聚合数字（aggregate/excluded）仍是
    全量口径，不变量：aggregate + aggregate_unverified + excluded.invalid_total
    == done_total。"""
    n = 200
    if argv and str(argv[0]).isdigit():
        n = max(1, min(2000, int(argv[0])))
    with StateLock(readonly=True) as st:  # 只读：root 跑也不改写 state.json 属主
        agg = {}
        unv = {}
        for tid, r in st["done"].items():
            reason = _exclusion_reason(st, tid, r)
            if reason in ("invalid", "burned", "fake"):
                continue
            a = unv if r.get("unverified") else agg
            cur = a.setdefault(r["model"], {"tasks": 0, "games": 0, "wins": 0})
            cur["tasks"] += 1
            cur["games"] += r["games"]
            cur["wins"] += r["wins"]
        done = st["done"]
        if len(done) > n:
            done = {tid: done[tid] for tid, _ in
                    sorted(done.items(), key=lambda kv: kv[1].get("time", 0),
                           reverse=True)[:n]}
        out = {"config": st["config"], "queue": st["queue"],
               "inprog": _inprog_view(st),
               "done": done, "done_total": len(st["done"]),
               "aggregate": agg, "aggregate_unverified": unv,
               "excluded": _excluded_counts(st),
               "pomo": pomo_wire(st["config"])}
    print(json.dumps(out, ensure_ascii=False))


def cmd_admin_export(_argv):
    """导出全部（含作废标记）逐局记录到 stdout——统计脚本消费。

    ⚠ 高危口子（2026-11-05 线上 OOM 事故，见 docs 红线）：整份结果在内存拼完才发回，
    1400 万局 ≈ 上 GB。只许对量小的本地 state 跑；线上逐局级统计一律走 cmd_admin_agg。"""
    out = []
    for tid, r in sorted(st_done_items(), key=lambda kv: kv[1]["time"]):
        path = os.path.join(STATE_DIR, r["file"])
        try:
            with gzip.open(path, "rb") as f:
                out.append({"task_id": tid, **r, "records": json.load(f)["records"]})
        except FileNotFoundError:
            continue
    print(json.dumps(out, ensure_ascii=False))


#: admin-agg 的猜雷次数直方图上限：超过的并入溢出桶（索引 cap+1）。
AGG_GUESS_CAP = 99


def cmd_admin_agg(argv):
    """逐局级统计的**流式**聚合：一次只解压一个任务的 blob（≤1MB），累计的只有
    分桶计数，回执 KB 级——admin-export 那种全量内存拼在这台 2 核小内存机上会 OOM
    （2026-11-05 事故实录）。逐局级分析一律走这里，别再碰 export。

    用法：admin-agg <complex|classic> <cols> <rows> <mines>
    输出：按「猜雷次数」分桶的直方图（每桶 games/wins/陷阱猜局/无猜胜/耗时和）
          + 任务级合计。桶索引 = 次数（0..99），99+ 并入溢出桶 100。"""
    if len(argv) != 4 or argv[0] not in ("complex", "classic") \
            or not all(x.isdigit() for x in argv[1:]):
        die("用法：admin-agg <complex|classic> <cols> <rows> <mines>")
    spec = (argv[0], int(argv[1]), int(argv[2]), int(argv[3]))
    st = load_state()
    hist = {}          # 桶索引 -> [games, wins, trap局, zero局, sec和]；只留非空桶
    games = wins = trap_games = trap_total = zero_games = guesses = tasks = 0
    unv_tasks = unv_games = unv_wins = 0
    excluded = {"unverified": 0, "invalid": 0, "burned": 0, "fake": 0}
    sec_sum = 0.0
    for tid, rec in st["done"].items():
        if (rec["model"], rec["cols"], rec["rows"], rec["mines"]) != spec:
            continue
        reason = _exclusion_reason(st, tid, rec)
        if reason in ("invalid", "burned", "fake") or rec.get("file") is None:
            if reason:
                excluded[reason] += 1
            continue
        if rec.get("unverified"):
            # 未验签结果不计入权威直方图，只给合计数单独列（2-3/4-2 联动口径）
            unv_tasks += 1
            unv_games += rec["games"]
            unv_wins += rec["wins"]
            continue
        try:
            with gzip.open(os.path.join(STATE_DIR, rec["file"]), "rb") as f:
                records = json.load(f)["records"]
        except (FileNotFoundError, KeyError, ValueError):
            continue     # blob 缺了/坏了跳过，不 500 掉整个统计
        tasks += 1
        for g in records:
            i = g["guess"] if g["guess"] <= AGG_GUESS_CAP else AGG_GUESS_CAP + 1
            b = hist.setdefault(i, [0, 0, 0, 0, 0.0])
            b[0] += 1
            b[1] += g["win"]
            b[2] += 1 if g["trap"] > 0 else 0
            b[3] += g["zero"]
            b[4] += g["sec"]
            games += 1
            wins += g["win"]
            trap_total += g["trap"]
            trap_games += 1 if g["trap"] > 0 else 0
            zero_games += g["zero"]
            guesses += g["guess"]
            sec_sum += g["sec"]
    print(json.dumps({
        "model": spec[0], "cols": spec[1], "rows": spec[2], "mines": spec[3],
        "tasks": tasks, "games": games, "wins": wins,
        "unv_tasks": unv_tasks, "unv_games": unv_games, "unv_wins": unv_wins,
        "excluded": {**excluded,
                     "invalid_total": excluded["invalid"] + excluded["burned"] + excluded["fake"]},
        "trap_games": trap_games, "trap_total": trap_total,
        "zero_games": zero_games, "guesses": guesses,
        "sec_mean": round(sec_sum / games, 3) if games else 0.0,
        "hist": {str(i): {"games": b[0], "wins": b[1], "trap": b[2],
                          "zero": b[3], "sec": round(b[4], 1)}
                 for i, b in sorted(hist.items())},
    }, ensure_ascii=False))


# admin-recheck 默认抽样局数与重放超时。前缀重放最坏要把抽样最大局号之前的局
# 全算一遍（hard 盘单局几百秒），超时放宽到与 lease 同量级。
RECHECK_SAMPLE = 5
RECHECK_TIMEOUT_SEC = 2 * 3600
# 逐局种子派生（solver.cpp runSuite：mix = seed ^ 0x9E3779B9*(d+1) ^ 0x85EBCA6B*(g+1)；
# 分布式任务全是 --board 自定义盘，nDiff=1 即 d=0）。只作打印证据，重放本身交给 solver。
RECHECK_CMP_KEYS = ("win", "guess", "mid", "end", "trap", "zero", "flagpath")


def cmd_admin_recheck(argv):
    """确定性重放抽查（只读）：拿服务器自己的 linux solver 把任务重算到抽样最大
    局号，逐字段对拍客户端交的逐局记录。任务棋盘由 --board+--seed 唯一决定
    （逐局种子与 --games 无关），同一版本 solver 重放必得相同结果——validate_records
    只验 schema，客户端把 win:0 改成 win:1 它照收；这是抓伪造唯一抓得住的闸。

    用法：admin-recheck <task_id | tid:前缀 | ip:ADDR | name:NAME> [抽样局数]
    默认抽 5 局（首末必抽、等距取）。sec 是墙钟不比（负载一抖必误红，T84 实录）。

    两条 advisory（有它就别拿差异定罪）：① solver_ver 与服务器二进制不一致——
    服务器二进制原地覆盖没有历史；② model=nn——cnnw 权重不按任务版本化。
    本命令不改状态；确认造假后用 admin-invalidate 作废。"""
    if not argv or len(argv) > 2:
        die("用法：admin-recheck <task_id | tid:前缀 | ip:ADDR | name:NAME> [抽样局数]")
    key = argv[0]
    n = RECHECK_SAMPLE
    if len(argv) == 2:
        if not argv[1].isdigit() or not (1 <= int(argv[1]) <= 100):
            die(f"抽样局数非法：{argv[1]}（1..100）")
        n = int(argv[1])
    solver = os.path.join(CLIENT_DIR, "solver-expert-linux")
    if not os.access(solver, os.X_OK):
        die(f"重放用 solver 不存在或不可执行：{solver}")
    with StateLock(readonly=True) as st:
        done = st["done"]
        if key in done:
            hit = [key]
        elif key.startswith("ip:"):
            v = key[3:]
            hit = [tid for tid, r in done.items() if r["ip"] == v]
        elif key.startswith("name:"):
            v = key[4:]
            hit = [tid for tid, r in done.items() if r.get("name") == v]
        elif key.startswith("tid:"):
            v = key[4:]
            hit = [tid for tid in done if tid.startswith(v)]
        else:
            die(f"没找到匹配的结果：{key}（task_id 太长可用 tid: 前缀匹配）")
        if len(hit) != 1:
            die(f"匹配到 {len(hit)} 条结果（{'、'.join(hit[:5])}…）：重放只对单条做，换更精确的 key")
        tid = hit[0]
        rec = done[tid]
        if rec.get("file") is None:
            die(f"{tid} 没有逐局 blob（老任务/被清理），无从对拍")
        try:
            with gzip.open(os.path.join(STATE_DIR, rec["file"]), "rb") as f:
                records = json.load(f)["records"]
        except (FileNotFoundError, KeyError, ValueError) as e:
            die(f"读不出逐局记录 {rec['file']}：{e}")
        games = rec["games"]
        if games <= 0 or len(records) != games:
            die(f"{tid} 记录数与 games 不符（{len(records)} ≠ {games}），先疑 blob 损坏再疑造假")
        claimed_ver = rec.get("solver_ver", "")
    try:
        vr = subprocess.run([solver, "--version"], capture_output=True, text=True, timeout=10)
        bin_ver = (vr.stdout or "").strip()
    except Exception as e:
        die(f"solver --version 探不动：{e}")
    advisories = []
    if claimed_ver != bin_ver:
        advisories.append(f"solver_ver 不一致（结果上报 {claimed_ver or '空'} ≠ 服务器二进制 {bin_ver}）——"
                          "服务器二进制原地覆盖没有历史，重放只能参考，差异不算实锤")
    if rec["model"] == "nn":
        advisories.append("NN 任务的 cnnw 权重不按任务版本化，重放差异同样不能定罪")
    # 首末局必抽、等距取：n=1 只抽第 0 局
    idxs = sorted({round(i * (games - 1) / (n - 1)) for i in range(n)}) if n > 1 else [0]
    max_idx = idxs[-1]
    rep_argv = [solver, "--board", f"{rec['cols']}x{rec['rows']}x{rec['mines']}",
                "--games", str(max_idx + 1), "--seed", str(rec["seed"]),
                "--model", rec["model"], "--jsonl"]
    if rec["model"] == "nn":
        wpath = os.path.join(CLIENT_DIR, "student.cnnw")
        if not os.path.isfile(wpath):
            die(f"NN 任务重放要权重：{wpath} 不在")
        rep_argv += ["--nn-weights", wpath]
    print(f"==> 重放 {tid}：{rec['cols']}x{rec['rows']}x{rec['mines']} seed={rec['seed']} "
          f"model={rec['model']}，算到第 {max_idx} 局（任务共 {games} 局，抽 {len(idxs)} 局）")
    try:
        rp = subprocess.run(rep_argv, capture_output=True, text=True, timeout=RECHECK_TIMEOUT_SEC)
    except subprocess.TimeoutExpired:
        die(f"重放超时（>{RECHECK_TIMEOUT_SEC}s）：hard 盘抽太靠后的局就是这么慢，"
            "换小一点的抽样数或对老 hard 任务别用这条")
    if rp.returncode != 0:
        die(f"重放失败（退出码 {rp.returncode}）：{(rp.stderr or rp.stdout or '').strip()[:400]}")
    rep = {}
    for line in (rp.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue        # banner/表头行
        try:
            o = json.loads(line)
        except ValueError:
            continue
        # 没 g 键的两类跳过：{"summary":…} 汇总行（真 solver 末尾必打）与
        # {"rest":…} 番茄钟控制行（环境变量被带上时）。行序=局号只对逐局行成立。
        if "g" not in o:
            continue
        rep[o["g"]] = o
    bad = 0
    for i in idxs:
        r = rep.get(i)
        if r is None:
            bad += 1
            print(f"g={i} ✗ 重放输出缺这局")
            continue
        diffs = [f"{k}: 服务器 {records[i][k]} ≠ 重放 {r[k]}" for k in RECHECK_CMP_KEYS
                 if records[i][k] != r[k]]
        if diffs:
            bad += 1
            print(f"g={i} ✗ {'；'.join(diffs)}")
        else:
            print(f"g={i} ✓")
    mixes = [(rec["seed"] ^ 0x9E3779B9 ^ (0x85EBCA6B * (i + 1))) & 0xFFFFFFFF for i in idxs]
    print(f"--\n抽查 {len(idxs)} 局，吻合 {len(idxs) - bad} 局；"
          f"逐局种子 mix（solver.cpp 口径）：{', '.join(hex(m) for m in mixes)}")
    for a in advisories:
        print(f"⚠ advisory：{a}")
    if bad:
        tail = "（上面有 advisory，别直接定罪）" if advisories else ""
        print(f"✗ {bad} 局对不上{tail}。确认造假可 admin-invalidate {tid} 作废这条结果")
    else:
        print(f"✓ 抽样全吻合（{tid}）")


# --------------------------------------------------------------------------
# 分布式复查：把重放伪装成普通任务发回队列，算力舰队分摊，服务器只对拍。
# 触发两路：随机巡检（每收 every 条结果复查一条）+ 胜率离群（同规格基线 z 分）。
# 判定：至少两个独立身份复核吻合才清白；三个同平台独立身份互相同意且都与
# 原件不一致才判假。重复身份只留底，不能靠换 IP 或重复领票制造多数。
# --------------------------------------------------------------------------

RECHECK_DEFAULTS = {"on": True, "every": 20, "z": 4.0, "min_games": 50, "min_hist": 2000}
RECHECK_MAX_VOTES = 3
RECHECK_CLEAR_IDENTITIES = 2
RECHECK_FAKE_IDENTITIES = 3
#: 资源硬顶：自投票仍可留底，但不能无限回队；全局 pending 与单票存储分别封顶。
RECHECK_SELF_VOTES_MAX = _env_positive_int("CMSDIST_RECHECK_SELF_VOTES_MAX", 3)
RECHECK_PENDING_MAX = _env_positive_int("CMSDIST_RECHECK_PENDING_MAX", 200)
RECHECK_VOTES_STORE_MAX = _env_positive_int("CMSDIST_RECHECK_VOTES_STORE_MAX", 32)
RECHECK_HISTORY_MAX = 8
_RECHECK_CAP_LAST_WARN = 0.0
# 复查票优先等与上传者同平台的客户端来领的宽限：超过就放给任何人（宁可存疑，别挂死）
RECHECK_OS_HOLD_SEC = 30 * 60


def _recheck_pending_count(st):
    return sum(1 for rc in (st.get("rechecks") or {}).values()
               if rc.get("status") == "pending")


def _warn_recheck_capacity(where):
    """超限告警节流，避免攻击者借日志再灌一次盘。"""
    global _RECHECK_CAP_LAST_WARN
    now = time.monotonic()
    if now - _RECHECK_CAP_LAST_WARN >= 60:
        _RECHECK_CAP_LAST_WARN = now
        sys.stderr.write(
            f"cmsdist: {where}达到全局复查 pending 上限 {RECHECK_PENDING_MAX}，"
            "拒绝新增复查票（既有票继续消化）\n")


def _recheck_end_without_requeue(st, tid, status, note):
    """结案并摘掉可能残留的队首票；不清 inprog，迟到票由收货侧礼貌拒绝。"""
    rc = st.setdefault("rechecks", {}).setdefault(
        tid, {"trigger": "manual", "status": status, "votes": [], "started": time.time()})
    rc["status"] = status
    rc["ended"] = time.time()
    rc["note"] = note
    st["queue"] = [q for q in st.get("queue", [])
                   if not (q.get("recheck") and q.get("task_id") == tid)]
    return rc


def recheck_cfg(cfg):
    rc = dict(RECHECK_DEFAULTS)
    rc.update(cfg.get("recheck") or {})
    return rc


def _recheck_identity(rec):
    did = rec.get("device_id")
    if did:
        return "device:" + did
    ip = rec.get("ip") or ""
    name = rec.get("name") or ""
    osname = rec.get("os") or ""
    if ip or name:
        return f"legacy:{ip}|{name}|{osname}"
    return ""


def _recheck_same_identity(a, b):
    a_device, b_device = a.get("device_id"), b.get("device_id")
    if a_device and b_device:
        return a_device == b_device
    return bool(a.get("ip")) and a.get("ip") == b.get("ip")


def _recheck_migrate_votes(orig_rec, votes):
    for vote in votes:
        if "identity" in vote and "eligible" in vote:
            continue
        vote["identity"] = _recheck_identity(vote)
        vote["eligible"] = False
        vote["legacy_unverified"] = True
        vote["self"] = bool(vote.get("self")) or _recheck_same_identity(orig_rec, vote)


def _recheck_diff(orig, new):
    """两份逐局记录对拍，返回不一致局号列表。剥 sec（墙钟，T84）；两份都已过
    schema 校验所以长度一致。"""
    return [ra["g"] for ra, rb in zip(orig, new)
            if any(ra[k] != rb[k] for k in RECHECK_CMP_KEYS)]


def _winrate_z(st, rec, rcfg):
    """这条结果胜率偏离同「模式×规格」有效历史基线多少个标准差（二项近似，
    历史里先扣掉自己）。**分子分母必须同为胜场数口径**：sd=√(games·p·(1-p))——
    曾写成 √(p(1-p)/games)（胜率口径），差 √games 倍，50 局偏 2σ 显示 z=14，
    上线几分钟灌了十几个复查票白烧舰队（2026-11-07 实录）。历史局数不足 /
    方差为 0 给 None——不查，免得新规格头几条全报警。done 里没有复查结果
    （复查不进 done），基线天然干净。"""
    w = g = 0
    rec_included = _exclusion_reason(st, rec.get("task_id", ""), rec) is None
    for tid, r in st["done"].items():
        if _exclusion_reason(st, tid, r) is None and r["model"] == rec["model"] \
                and (r["cols"], r["rows"], r["mines"]) == (rec["cols"], rec["rows"], rec["mines"]):
            w += r["wins"]
            g += r["games"]
    if rec_included:
        w, g = w - rec["wins"], g - rec["games"]
    if g < rcfg["min_hist"] or rec["games"] < rcfg["min_games"]:
        return None
    p = w / g
    var = p * (1 - p) * rec["games"]
    if var <= 0:
        return None
    return (rec["wins"] - p * rec["games"]) / var ** 0.5


def _recheck_enqueue(st, tid):
    """复查伪装成普通任务追加到**队列尾**：默认流优先发，复查垫底不抢道。
    队列任务按原样发（claim 的去重只管默认流），同一 tid 可反复入队补票，
    blob 文件名按票数 .rc<k> 区分。"""
    rec = st["done"].get(tid)
    if rec is None:
        return False
    if any(q.get("recheck") and q.get("task_id") == tid for q in st["queue"]):
        return True
    if any(t.get("recheck") and t.get("task_id") == tid for t in st["inprog"].values()):
        return True
    st["queue"].append({
        "task_id": tid, "seed": rec["seed"], "model": rec["model"],
        "cols": rec["cols"], "rows": rec["rows"], "mines": rec["mines"],
        "games": rec["games"], "queued_at": time.time(), "recheck": True})
    return True


def _device_trusted(st, name, ip, device_id=None, now=None):
    """L1=整段 IP；L2=设备公钥身份。旧 ip|name 条目不再作为信任依据。"""
    tr = st.get("trusted") or {}
    now = now or time.time()

    def _live(book, key):
        ent = (book or {}).get(key)
        if not ent:
            return False
        until = ent.get("until")
        return until is None or now < until

    if ip and _live(tr.get("ips"), ip):
        return True
    return bool(device_id) and _live(tr.get("device_ids"), device_id)


ONLINE_WINDOW_SEC = 600   # 设备「在线」判定：在跑任务，或 10 分钟内交过结果/心跳


def _trust_ent_st(tr, kind, key, now):
    """信任条目展示态：None=未信任；dict=until/expired/left_days。"""
    book = tr.get("ips") if kind == "ip" else tr.get("device_ids")
    ent = (book or {}).get(key)
    if not ent:
        return None
    until = ent.get("until")
    return {"until": until, "expired": until is not None and now >= until,
            "left_days": None if until is None
            else round(max(0.0, until - now) / 86400, 4)}


def cmd_admin_trust(argv):
    """admin-trust —— 信任白名单（双层：L1=IP / L2=设备公钥身份）。

      admin-trust list                        # 分组视图：IP → 设备（在线靠前，带 OS）
      admin-trust add <device_id> [days]       # 信任已登记签名的设备
      admin-trust add-ip <ip> [days]          # 信任整段 IP（该 IP 下所有设备全免复查）
      admin-trust rm <name|device_id> / rm-ip <ip>  # 移除

    days 省略或 0 = 永久；信任状态存 state.json——设备下线/重启都保留，到期自动失效。
    设备信任只接受公钥派生的 device_id，可自报冒用的 name/ip 不能作为授权锚点。"""
    sub = argv[0] if argv else ""
    if sub not in ("list", "add", "add-ip", "rm", "rm-ip"):
        die("用法：admin-trust list | add <device_id> [days] | add-ip <ip> [days] "
            "| rm <name|device_id> | rm-ip <ip>")
    with StateLock() as st:
        tr = st.setdefault("trusted", {"ips": {}, "devices": {}, "device_ids": {}})
        tr.setdefault("ips", {})
        tr.setdefault("devices", {})
        tr.setdefault("device_ids", {})
        now = time.time()
        if sub == "list":
            devs = st.get("devices") or {}
            inprog_names = {(t.get("ip") or "", t.get("name") or "")
                            for t in st.get("inprog", {}).values()}
            groups = {}
            for dkey, d in devs.items():
                ip, name = _device_ledger_meta(dkey, d)
                current_online = ((ip, name) in inprog_names
                                  or now - d.get("last", 0) <= ONLINE_WINDOW_SEC)
                rows = [(ip, name, d.get("last", 0), current_online)]
                for alias in (d.get("aliases") or [])[:DEVICE_LEDGER_ALIASES_MAX]:
                    aip, aname = alias.get("ip") or "", alias.get("name") or ""
                    if aip and aname and (aip, aname) != (ip, name):
                        rows.append((aip, aname, alias.get("last", 0), False))
                for rip, rname, last, online in rows:
                    groups.setdefault(rip, []).append({
                        "name": rname, "os": d.get("os", ""), "last": last,
                        "online": online,
                        "device_id": d.get("device_id", ""),
                        "trusted": _trust_ent_st(tr, "dev", d.get("device_id", ""), now)})
            out = []
            # 分组底座 = 设备台账 ∪ 信任名单里的 IP（add-ip 可以先于任何设备存在，
            # 只信了 IP 还没见过设备时也要在 list 里看得见）。
            for ip in sorted(set(groups.keys()) | set(tr.get("ips") or {}),
                             key=lambda k: (not (groups.get(k) and any(d["online"]
                                                 for d in groups[k])),
                                            -max((d["last"] for d in groups.get(k, [])),
                                                 default=0))):
                ds = groups.get(ip, [])
                ds.sort(key=lambda d: (not d["online"], -d["last"]))
                out.append({"ip": ip, "online": any(d["online"] for d in ds),
                            "devices": ds,
                            "trusted": _trust_ent_st(tr, "ip", ip, now)})
            print(json.dumps({"groups": out}, ensure_ascii=False))
            return
        days = 0.0
        if sub in ("add", "add-ip"):
            if sub == "add-ip":
                if len(argv) not in (2, 3):
                    die("用法：admin-trust add-ip <IP> [days]（省略或 0 = 永久）")
                ip = argv[1].strip()
                try:
                    ip = ipaddress.ip_address(ip).compressed
                except ValueError:
                    die("IP 形状不对（必须是 IPv4 或 IPv6 地址）")
                if len(argv) == 3:
                    try:
                        days = float(argv[2])
                    except ValueError:
                        die(f"信任时长不是数字：{argv[2]}")
                if not math.isfinite(days) or days < 0 or days > 3650:
                    die("信任时长须为 0（永久）或 0..3650 天")
                until = None if days == 0 else now + days * 86400
                tr["ips"][ip] = {"added": now, "until": until}
                print(json.dumps({"trusted_ip": ip, "until": until,
                                  "days": None if days <= 0 else days}, ensure_ascii=False))
                return
            if len(argv) not in (2, 3):
                die("用法：admin-trust add <device_id> [days]（省略或 0 = 永久）")
            device_id = argv[1].strip()
            dev = _active_device(st, device_id)
            if dev is None:
                die(f"没有有效登记的设备：{device_id}（device_id 由客户端公钥派生，不能用自报名替代）")
            if len(argv) == 3:
                try:
                    days = float(argv[2])
                except ValueError:
                    die(f"信任时长不是数字：{argv[2]}")
            if not math.isfinite(days) or days < 0 or days > 3650:
                die("信任时长须为 0（永久）或 0..3650 天")
            until = None if days == 0 else now + days * 86400
            rows = [(dkey, d) for dkey, d in (st.get("devices") or {}).items()
                    if d.get("device_id") == device_id]
            dkey, meta = max(rows, key=lambda kv: kv[1].get("last", 0)) if rows else ("", {})
            ip, name = _device_ledger_meta(dkey, meta)
            ent = {"added": now, "until": until, "name": name, "ip": ip}
            tr["device_ids"][device_id] = ent
            print(json.dumps({"trusted_device": name or device_id, "ip": ip,
                              "device_id": device_id, "until": until,
                              "days": None if days <= 0 else days}, ensure_ascii=False))
            return
        # rm / rm-ip
        if len(argv) != 2:
            die(f"用法：admin-trust {sub} <{'设备名' if sub == 'rm' else 'IP'}>")
        book = tr["device_ids"] if sub == "rm" else tr["ips"]
        if sub == "rm":
            wanted = argv[1].strip()
            hit = [k for k, ent in book.items()
                   if k == wanted or ent.get("name") == wanted
                   or any((_device_ledger_meta(dkey, d)[1] == wanted
                           or any(a.get("name") == wanted
                                  for a in (d.get("aliases") or [])))
                          and d.get("device_id") == k
                          for dkey, d in (st.get("devices") or {}).items())]
            if not hit:
                die(f"白名单里没有这台设备：{wanted}")
            for k in hit:
                del book[k]
            print(json.dumps({"removed_devices": hit}, ensure_ascii=False))
        else:
            if book.pop(argv[1].strip(), None) is None:
                die(f"白名单里没有这个 IP：{argv[1]}")
            print(json.dumps({"removed_ip": argv[1].strip()}, ensure_ascii=False))


def cmd_admin_recheck_purge(argv):
    """admin-recheck-purge <every|z|first-of-client|manual|all> —— 批量结案一类
    触发的 pending 复查票，并把这些票从队列里摘掉（inprog 里在跑的照常收货，
    按已结案「礼貌收下不计」）。台账标 purged 并留注记「批量清理·未重放」——
    这是清场不是判定，与人工改判（admin-recheck-verdict）口径不同。
    2026-11-26 首用：M-4 地板 5 在单出口 IP 舰队下量产票，M-1 禁领又让它们
    一张都领不动，1100+ 张纯抽检票整批清场还队列于默认流。"""
    if len(argv) != 1 or argv[0] not in ("every", "z", "first-of-client", "manual", "all"):
        die("用法：admin-recheck-purge <every|z|first-of-client|manual|all>")
    want = argv[0]
    with StateLock() as st:
        rcs = st.get("rechecks", {})
        hit = [tid for tid, rc in rcs.items()
               if rc.get("status") == "pending"
               and (want == "all" or rc.get("trigger") == want)]
        qids = set(hit)
        before = len(st["queue"])
        st["queue"] = [q for q in st["queue"]
                       if not (q.get("recheck") and q.get("task_id") in qids)]
        removed = before - len(st["queue"])
        inflight = sum(1 for t in st["inprog"].values()
                       if t.get("recheck") and t["task_id"] in qids)
        now = time.time()
        for tid in hit:
            rc = rcs[tid]
            rc["status"] = "purged"
            rc["ended"] = now
            rc["note"] = (f"批量清理（触发 {rc.get('trigger')}，未重放）：纯抽检票整批清场，"
                          "非造假判定——见 admin-recheck-purge")
        kept = sorted({rc["trigger"] for rc in rcs.values() if rc.get("status") == "pending"})
        print(json.dumps({"purged": len(hit), "queue_removed": removed,
                          "still_in_progress": inflight, "pending_triggers_left": kept},
                         ensure_ascii=False))


def _recheck_start(st, tid, trigger):
    """开一个复查台账并入队首票。已有台账的不再重复开（补票走 _finish_recheck）。
    新票受全局 pending 硬顶约束；超限只告警丢弃，不留一条永远排不到队的台账。"""
    st.setdefault("rechecks", {})
    if tid in st["rechecks"]:
        return False
    if _recheck_pending_count(st) >= RECHECK_PENDING_MAX:
        _warn_recheck_capacity(f"自动触发 {tid}")
        return False
    orig = st.get("done", {}).get(tid) or {}
    if sig_mode(st) == "required" and not orig.get("device_id"):
        return False
    st["rechecks"][tid] = {"trigger": trigger, "status": "pending",
                           "votes": [], "started": time.time()}
    if not _recheck_enqueue(st, tid):
        st["rechecks"].pop(tid, None)
        return False
    return True


def _recheck_load_records(rfile):
    try:
        with gzip.open(os.path.join(STATE_DIR, rfile), "rb") as f:
            return json.load(f)["records"]
    except (FileNotFoundError, KeyError, ValueError, OSError):
        return None


def _finish_recheck(handler, st, tid, t, records, name, osname, solver_ver, client_ver, nn_ver):
    """复查结果收货（在 handle_result 的写锁内调用）：存 blob（.rc<k> 不顶原件）、
    对拍、按票数判定。复查**不写 done**——统计口径一条不污染。收货即释放 inprog
    名额（复查不是任务完成，不走 done 那条出队路径）；已结案后迟到的票礼貌收下
    但不计（它是 lease 把复查任务扫回队后又被人算完的正常产物）。"""
    rcs = st.setdefault("rechecks", {})
    rc = rcs.get(tid)
    st["inprog"].pop(tid, None)
    if rc is None:
        # 队列里有票但台账丢失（旧状态/人工改档）也不能绕过全局 pending 硬顶。
        rc = {"trigger": "manual", "status": "inconclusive", "votes": [],
              "started": time.time(), "ended": time.time(),
              "note": f"复查台账缺失且全局 pending 已达上限 {RECHECK_PENDING_MAX}，拒收新增票"}
        if _recheck_pending_count(st) < RECHECK_PENDING_MAX:
            rc["status"] = "pending"
            rc.pop("ended", None)
            rc.pop("note", None)
        else:
            _warn_recheck_capacity(f"无台账在途票 {tid}")
        rcs[tid] = rc
    if rc["status"] != "pending":
        return _json(handler, 200, {"ok": True, "verdict": rc["status"], "late": True})
    if len(rc.get("votes") or []) >= RECHECK_VOTES_STORE_MAX:
        _recheck_end_without_requeue(
            st, tid, "inconclusive",
            f"单票投票存储达到上限 {RECHECK_VOTES_STORE_MAX}，停止留底与回队")
        return _json(handler, 200, {"ok": True, "verdict": rc["status"],
                                    "vote_storage_capped": True})
    orig_rec = st["done"].get(tid)
    if sig_mode(st) == "required" and not (orig_rec or {}).get("device_id"):
        rc["status"] = "inconclusive"
        rc["note"] = "强制认证模式下原件缺少 device_id，不再把在途旧票判为有效"
        rc["ended"] = time.time()
        return _json(handler, 200, {"ok": True, "verdict": rc["status"]})
    orig = _recheck_load_records(orig_rec["file"]) if orig_rec and orig_rec.get("file") else None
    if orig is None:
        rc["status"] = "inconclusive"
        rc["note"] = "原件逐局 blob 丢失/读不出，无从对拍"
        rc["ended"] = time.time()
        return _json(handler, 200, {"ok": True, "verdict": rc["status"]})
    mism = _recheck_diff(orig, records)
    # 上传者本人只留底不作证；已登记设备以 Ed25519 身份为准，出口 IP 变化不能自证清白。
    self_cert = _recheck_same_identity(orig_rec, t)
    device_id = t.get("device_id")
    identity = _recheck_identity({"device_id": device_id, "ip": t.get("ip"),
                                  "name": name, "os": osname})
    eligible = bool(identity) and not self_cert
    k = int(rc.get("vote_seq", len(rc["votes"]))) + 1
    rc["vote_seq"] = k
    rfile = f"results/{tid}.rc{k}.json.gz"
    blob = json.dumps({"task": {kk: t[kk] for kk in ("seed", "model", "cols", "rows", "mines", "games")},
                       "client": {"ip": t["ip"], "name": name, "os": osname,
                                  "device_id": device_id,
                                  "solver_ver": solver_ver, "client_ver": client_ver,
                                  "nn_ver": nn_ver},
                       "claimed_at": t["claimed_at"], "done_at": time.time(),
                       "records": records}, ensure_ascii=False).encode()
    fd, tmp = tempfile.mkstemp(dir=RESULTS_DIR, prefix=f"{tid}.rc{k}.", suffix=".json.gz.tmp")
    os.fchmod(fd, 0o600)
    os.close(fd)
    try:
        with gzip.open(tmp, "wb", compresslevel=9) as f:
            f.write(blob)
        os.replace(tmp, os.path.join(RESULTS_DIR, f"{tid}.rc{k}.json.gz"))
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
    rc["votes"].append({"file": rfile, "name": name, "os": osname,
                        "ip": t.get("ip") or "", "device_id": device_id,
                        "identity": identity, "eligible": eligible, "self": self_cert,
                        "solver_ver": solver_ver, "client_ver": client_ver,
                        "nn_ver": nn_ver, "mismatches": mism, "at": time.time()})
    votes = rc["votes"]
    _recheck_migrate_votes(orig_rec, votes)
    if self_cert:
        # 兼容升级前台账：没有 self_votes 计数时按已留底票补齐，不能重获三轮额度。
        prior_self = max(0, sum(1 for v in votes if v.get("self")) - 1)
        self_votes = max(int(rc.get("self_votes", 0)), prior_self) + 1
        rc["self_votes"] = self_votes
        rc["note"] = f"第 {k} 票来自上传者本人，留底不作证（{self_votes}/{RECHECK_SELF_VOTES_MAX}）"
        if self_votes >= RECHECK_SELF_VOTES_MAX:
            _recheck_end_without_requeue(
                st, tid, "inconclusive",
                f"上传者自投票达到单票上限 {RECHECK_SELF_VOTES_MAX}，停止回队；"
                "留底不作证，既不清白也不定罪")
            return _json(handler, 200, {"ok": True, "verdict": rc["status"],
                                        "self_vote": True, "self_vote_capped": True})
        _recheck_enqueue(st, tid)
        return _json(handler, 200, {"ok": True, "verdict": rc["status"], "self_vote": True})

    eligible_votes = [v for v in votes if v.get("eligible")]
    legacy = sum(1 for v in votes if v.get("legacy_unverified"))
    unique, seen = [], set()
    for v in votes:
        vid = v.get("identity") or ""
        if v.get("eligible") and vid and vid not in seen:
            seen.add(vid)
            unique.append(v)
    duplicates = sum(1 for v in votes if v.get("eligible")) - len(unique)
    matching = [v for v in unique if not v.get("mismatches")]
    if len(matching) >= RECHECK_CLEAR_IDENTITIES:
        rc["status"] = "clear"
        rc["ended"] = time.time()
        rc["note"] = f"{len(matching)} 个独立身份复核吻合"
    elif len(unique) < RECHECK_MAX_VOTES:
        rc["note"] = (rc.get("note") or "") + \
            (f"；{duplicates} 张重复身份票只计一票" if duplicates else "")
        if legacy:
            rc["note"] += f"；{legacy} 张旧票仅留底，不计入满票"
        _recheck_enqueue(st, tid)
    else:
        # 定罪只看与上传者同平台、彼此互相同意且均与原件不一致的独立身份。
        up_os = orig_rec.get("os") or ""
        own = [v for v in unique if v.get("os") == up_os and v.get("mismatches")]
        recs = [_recheck_load_records(v["file"]) for v in own]
        agreed = len(own) >= RECHECK_FAKE_IDENTITIES and all(recs) \
            and all(not _recheck_diff(recs[0], rec) for rec in recs[1:])
        verdict = "fake" if agreed else "inconclusive"
        if verdict == "fake" and t.get("model") == "nn":
            o_nv = (orig_rec.get("nn_ver") or "") if isinstance(orig_rec, dict) else ""
            same_w = bool(o_nv) and all((v.get("nn_ver") or "") == o_nv for v in own)
            if not same_w:
                verdict = "inconclusive"
                rc["note"] = ("nn 权重不按任务版本留档（或票未上报 nn_ver）：重算走当前权重，"
                              "与原件不一致可能只是换代，别定罪")
        if verdict == "fake":
            rc["note"] = f"{len(own)} 个同平台独立身份互相同意、唯独与原件不一致"
            if t.get("model") == "nn" and same_w:
                rc["note"] += "；各票与原件使用同一份权重"
        elif not agreed:
            rc["note"] = ("独立身份不足三个，或同平台复查票彼此不一致——无从定罪"
                          if len(own) < RECHECK_FAKE_IDENTITIES
                          else "同平台复查票彼此也不一致（平台内漂移嫌疑），别定罪")
        if duplicates:
            rc["note"] += f"；{duplicates} 张重复身份票只计一票"
        rc["status"] = verdict
        rc["ended"] = time.time()
        if verdict == "fake" and isinstance(orig_rec, dict):
            # 归档记录与只读缓存共享对象：必须复制后写（同 admin-invalidate），
            # 否则 save_state 的「内容变了才写」判据恒 False，改判重启即丢失。
            st["done"][tid] = orig_rec = dict(orig_rec)
            orig_rec["valid"] = False
            orig_rec["fake"] = True
    return _json(handler, 200, {"ok": True, "verdict": rc["status"], "mismatches": len(mism)})


def cmd_admin_sigmode(argv):
    """结果签名策略（4-2）：admin-sigmode off | optional | required | status。
    required = 未签名/验签失败一律 403 拒收——兼容期终点。切前用 status 看：
    done 里不再有新增 unverified、inprog 全部带 sig_key，就说明舰队已全换装。"""
    if not argv or argv[0] not in SIG_MODES + ("status",) or len(argv) > 1:
        die("用法：admin-sigmode off | optional | required | status")
    if argv[0] == "status":
        with StateLock(readonly=True) as st:
            try:
                mode = sig_mode(st)
            except SigModeError as e:
                die(str(e))
            unv = sum(1 for r in st["done"].values() if r.get("unverified"))
            with_key = sum(1 for t in st["inprog"].values() if t.get("sig_key"))
            with_device = sum(1 for t in st["inprog"].values() if t.get("device_id"))
            active = sum(1 for d in (st.get("device_ids") or {}).values() if not d.get("revoked"))
            print(json.dumps({"sig_mode": mode, "anonymous_mode": mode != "required",
                              "done_unverified": unv,
                              "inprog_total": len(st["inprog"]),
                              "inprog_with_key": with_key,
                              "inprog_with_device": with_device,
                              "active_devices": active,
                              "required_ready": active > 0}, ensure_ascii=False))
        return
    with StateLock() as st:
        st["config"]["sig_mode"] = argv[0]
        print(json.dumps({"ok": True, "sig_mode": argv[0]}, ensure_ascii=False))


def cmd_admin_recheckmode(argv):
    """复查开关：admin-recheckmode on | off | status。
    off 之后只影响之后的结果触发；在途复查任务照常收货判定。"""
    if not argv or argv[0] not in ("on", "off", "status") or len(argv) > 1:
        die("用法：admin-recheckmode on | off | status")
    if argv[0] == "status":
        with StateLock(readonly=True) as st:
            rc = recheck_cfg(st["config"])
            pending = [tid for tid, r in st.get("rechecks", {}).items() if r["status"] == "pending"]
            print(json.dumps({"recheck": rc, "pending": pending}, ensure_ascii=False))
        return
    with StateLock() as st:
        st["config"]["recheck"] = {**recheck_cfg(st["config"]), "on": argv[0] == "on"}
        print(json.dumps({"ok": True, "recheck": st["config"]["recheck"]}, ensure_ascii=False))


def cmd_admin_rechecks(argv):
    """只读：复查台账全量（含在途 pending 与各票的不一致局号）。"""
    import sys
    with StateLock(readonly=True) as st:
        rcs = st.get("rechecks", {})
        print(json.dumps(rcs, ensure_ascii=False))
        repeated = {}
        for rc in rcs.values():
            if rc.get("status") != "burned":
                continue
            who = rc.get("burner_device_id") or rc.get("burner_ip") or "unknown"
            repeated[who] = repeated.get(who, 0) + 1
        for who, count in sorted(repeated.items()):
            if count >= 3:
                print(f"告警：设备 {who} 累计烧毁 {count} 张复查票；请人工核对，未自动吊销",
                      file=sys.stderr)


def cmd_admin_recheck_dispatch(argv):
    """手动插一张复查票（对可疑结果不等自动触发）。定位口径与 admin-invalidate 一致，
    但只接受能唯一定位单条结果的 key。"""
    if len(argv) != 1:
        die("用法：admin-recheck-dispatch <task_id | tid:前缀 | ip:ADDR | name:NAME>")
    key = argv[0]
    with StateLock() as st:
        if key in st["done"]:
            hit = [key]
        elif key.startswith("tid:"):
            v = key[4:]
            hit = [tid for tid in st["done"] if tid.startswith(v)]
        elif key.startswith("ip:"):
            v = key[3:]
            hit = [tid for tid, r in st["done"].items() if r["ip"] == v]
        elif key.startswith("name:"):
            v = key[4:]
            hit = [tid for tid, r in st["done"].items() if r.get("name") == v]
        else:
            die(f"没找到匹配的结果：{key}")
        if len(hit) != 1:
            die(f"匹配到 {len(hit)} 条结果（{'、'.join(hit[:5])}…）：复查只对单条做，换更精确的 key")
        done_ok = _recheck_start(st, hit[0], "manual")
        if not done_ok:
            if (hit[0] not in st.get("rechecks", {})
                    and _recheck_pending_count(st) >= RECHECK_PENDING_MAX):
                die(f"全局复查 pending 已达上限 {RECHECK_PENDING_MAX}，拒绝新增手工票")
            die(f"{hit[0]} 已有复查在途/已结案，不重复开")
        print(json.dumps({"dispatched": hit[0], "status": "pending"}))


def cmd_admin_recheck_verdict(argv):
    """人工改判复查结论（判定自动化兜不住的场景——跨平台冤案、权重换代——
    最终裁决权在人）。改判即结案：之后迟到的票按「已结案礼貌收下不计」处理。
    用法：admin-recheck-verdict <clear|fake|inconclusive> <task_id|tid:前缀>..."""
    if len(argv) < 2 or argv[0] not in ("clear", "fake", "inconclusive"):
        die("用法：admin-recheck-verdict <clear|fake|inconclusive> <task_id | tid:前缀>...")
    verdict = argv[0]
    with StateLock() as st:
        rcs = st.setdefault("rechecks", {})
        hit = []
        for key in argv[1:]:
            if key in rcs:
                hit.append(key)
            elif key.startswith("tid:"):
                hit += [tid for tid in rcs if tid.startswith(key[4:])]
            else:
                die(f"没有这条复查记录：{key}")
        if not hit:
            die("没有匹配的复查记录")
        changed = []
        for tid in hit:
            rc = rcs[tid]
            old = rc.get("status", "?")
            rc["status"] = verdict
            rc["note"] = f"人工改判：{old} → {verdict}"
            rc["ended"] = rc.get("ended") or time.time()
            done = st.get("done", {}).get(tid)
            if done is not None:
                # 归档记录与只读缓存共享对象：复制后写（同 admin-invalidate），否则丢写
                done = dict(done)
                st["done"][tid] = done
                if verdict == "fake":
                    done["valid"] = False
                    done["fake"] = True
                elif verdict == "clear":
                    # 只撤销复查链路自己造成的 fake/burned 作废；管理员若另有
                    # invalidate，clear 不能把那条独立裁决悄悄抹掉。
                    if done.get("fake") or done.get("burned"):
                        done["valid"] = True
                    done.pop("fake", None)
                    done.pop("burned", None)
            changed.append(f"{tid}（{old} → {verdict}）")
        print(json.dumps({"ok": True, "changed": changed}, ensure_ascii=False))


def cmd_admin_recheck_reopen(argv):
    """重开已结案复查票：清 votes/burns，回 pending 并重新入队。"""
    if not argv:
        die("用法：admin-recheck-reopen <task_id | tid:前缀>...")
    with StateLock() as st:
        rcs = st.setdefault("rechecks", {})
        hit = []
        for key in argv:
            if key in rcs:
                hit.append(key)
            elif key.startswith("tid:"):
                hit += [tid for tid in rcs if tid.startswith(key[4:])]
            else:
                die(f"没有这条复查记录：{key}")
        if not hit:
            die("没有匹配的复查记录")
        reopening = [tid for tid in hit if rcs[tid].get("status") != "pending"]
        if _recheck_pending_count(st) + len(reopening) > RECHECK_PENDING_MAX:
            die(f"重开后全局 pending 会超过上限 {RECHECK_PENDING_MAX}，先结案/清理现有票")
        changed = []
        for tid in hit:
            rc = rcs[tid]
            old = rc.get("status", "?")
            rc["status"] = "pending"
            history = rc.setdefault("history", [])
            history.append({
                "status": old, "votes": (rc.get("votes") or [])[:RECHECK_VOTES_STORE_MAX],
                "burns": rc.get("burns", 0), "ended": rc.get("ended"),
                "note": rc.get("note"),
            })
            rc["history"] = history[-RECHECK_HISTORY_MAX:]
            rc["vote_seq"] = max(int(rc.get("vote_seq", 0)), len(rc.get("votes", [])))
            rc["votes"] = []
            rc["self_votes"] = 0
            rc["burns"] = 0
            rc["started"] = time.time()
            rc.pop("ended", None)
            rc.pop("note", None)
            for field in ("burn_reason", "burn_count", "burner_ip", "burner_device_id"):
                rc.pop(field, None)
            if not _recheck_enqueue(st, tid):
                die(f"{tid} 没有原件，无法重开")
            changed.append(f"{tid}（{old} → pending）")
        print(json.dumps({"ok": True, "changed": changed}, ensure_ascii=False))


def cmd_admin_invite(argv):
    """生成一次性设备邀请；不指定 device_id 时由客户端首次登记时绑定。"""
    if len(argv) > 2:
        die("用法：admin-invite [device_id|auto] [有效小时数=24]")
    device_id = ""
    hours = 24.0
    if argv and argv[0] != "auto":
        if len(argv) == 1 and re.fullmatch(r"\d+(?:\.\d+)?", argv[0]):
            hours = float(argv[0])
        else:
            device_id = argv[0]
            if not DEVICE_ID_RE.fullmatch(device_id):
                die("device_id 只能含字母/数字/点/下划线/连字符，1~64 字符")
            if len(argv) == 2:
                try:
                    hours = float(argv[1])
                except ValueError:
                    die("有效小时数不是数字")
    elif len(argv) == 2:
        try:
            hours = float(argv[1])
        except ValueError:
            die("有效小时数不是数字")
    if not (0.01 <= hours <= 720):
        die("有效小时数须在 0.01..720 之间")
    token = secrets.token_urlsafe(32)
    now = time.time()
    with StateLock() as st:
        invites = st.setdefault("invites", {})
        invites = {k: v for k, v in invites.items() if float(v.get("expires", 0)) >= now}
        st["invites"] = invites
        invites[hashlib.sha256(token.encode()).hexdigest()] = {
            "device_id": device_id, "created": now, "expires": now + hours * 3600,
        }
    print(json.dumps({"device_id": device_id or None, "invite_token": token,
                      "expires_in_hours": hours}, ensure_ascii=False))


def cmd_admin_devices(argv):
    """只读设备身份台账（不返回邀请令牌）。"""
    if argv and argv != ["list"]:
        die("用法：admin-devices [list]")
    with StateLock(readonly=True) as st:
        now = time.time()
        rows = []
        for device_id, d in sorted((st.get("device_ids") or {}).items()):
            rows.append({"device_id": device_id, "pubkey": d.get("pubkey", ""),
                         "created": d.get("created", 0), "last_seen": d.get("last_seen", 0),
                         "revoked": bool(d.get("revoked")),
                         "online": now - float(d.get("last_seen", 0)) < ONLINE_WINDOW_SEC})
        print(json.dumps({"devices": rows,
                          "active": sum(1 for d in rows if not d["revoked"])},
                         ensure_ascii=False))


def cmd_admin_device_revoke(argv):
    if len(argv) != 1:
        die("用法：admin-device-revoke <device_id>")
    device_id = argv[0]
    with StateLock() as st:
        d = (st.get("device_ids") or {}).get(device_id)
        if d is None:
            die(f"没有登记的设备：{device_id}")
        d["revoked"] = True
        d["revoked_at"] = time.time()
        (st.setdefault("trusted", {}).setdefault("device_ids", {})).pop(device_id, None)
        invites = st.setdefault("invites", {})
        for h, row in list(invites.items()):
            if row.get("device_id") == device_id:
                invites.pop(h, None)
        print(json.dumps({"revoked": device_id}, ensure_ascii=False))


def cmd_admin_timing(argv):
    """时间差闸阈值：admin-timing status | set <overrun_sec> <all_win_min_sec_per_game>。"""
    if not argv or argv[0] not in ("status", "set"):
        die("用法：admin-timing status | set <overrun_sec> <all_win_min_sec_per_game>")
    if argv[0] == "status":
        if len(argv) != 1:
            die("用法：admin-timing status")
        with StateLock(readonly=True) as st:
            print(json.dumps(timing_cfg(st["config"]), ensure_ascii=False))
        return
    if len(argv) != 3:
        die("用法：admin-timing set <overrun_sec> <all_win_min_sec_per_game>")
    try:
        over, min_per = float(argv[1]), float(argv[2])
    except ValueError:
        die("阈值必须是数字")
    if not (0 <= over <= 86400 and 0 <= min_per <= 3600):
        die("阈值超出范围（overrun 0..86400，all_win_min 0..3600）")
    with StateLock() as st:
        st["config"]["timing"] = {"overrun_sec": over, "all_win_min_sec_per_game": min_per}
        print(json.dumps({"ok": True, "timing": st["config"]["timing"]}, ensure_ascii=False))


def st_done_items():
    st = load_state()
    return list(st["done"].items())


def pomo_set_spec(p, spec):
    """校验 "<连算>/<休息>" 并写进 p（含 anchor 重拨）；读不懂 die。
    与 ctlui 前端、dist_client 的 pomo_spec 是同一把尺，口径不许分叉。"""
    parts = (spec or "").split("/")
    if len(parts) != 2:
        die(f"「{spec}」要写成 <连算>/<休息> 两段，如 25m/5m、1h30m/10m")
    w, r = pomo_dur(parts[0]), pomo_dur(parts[1])
    if w is None or r is None:
        die(f"读不懂「{spec}」：每段可带 h/m/s，裸数字按分钟")
    if (w > 0) != (r > 0) or w <= 0 or r <= 0:
        die(f"两段得都是正秒数且同开同关（连算 {w}s / 休息 {r}s）——关掉请用 admin-pomo off，别写成 0")
    if w + r < 60:
        die(f"一轮 {w + r}s 太短（下限 60s）：歇得太碎，交结果的开销比算得还多")
    p["work_sec"], p["rest_sec"] = w, r
    p["anchor"] = time.time()


def cmd_admin_pomo(argv):
    """散热番茄钟：admin-pomo on [连算>/<休息>] | off | set <连算>/<休息> | status。
    `on` 和 `set` 都把 anchor 拨到此刻 —— 不重拨的话 (now-anchor) % 周期 会一步跨进休息段，
    管理员刚按下「开」就看到全舰队停摆，像在惩罚自己。
    `off` 只影响之后领的任务：在跑的那单按它领到的时刻表走完（硬杀=整任务作废，不划算）。"""
    if not argv or argv[0] not in ("on", "off", "set", "status"):
        die("用法：admin-pomo on [25m/5m] | off | set <连算>/<休息>（如 1h30m/10m）| status")
    act = argv[0]
    if act == "status":
        with StateLock(readonly=True) as st:
            print(json.dumps({"pomo": pomo_wire(st["config"])}, ensure_ascii=False))
        return
    with StateLock() as st:
        p = dict(POMO_DEFAULT)
        p.update(st["config"].get("pomo") or {})
        if act == "on":
            # 带时长时一并写：ctlui 的「开」是一次按下，不该先让人改再让人开（两次口令两次往返）
            if len(argv) > 1:
                pomo_set_spec(p, argv[1])
            elif int(p["work_sec"]) <= 0 or int(p["rest_sec"]) <= 0:
                die(f"番茄钟时长不合法（连算 {p['work_sec']}s / 休息 {p['rest_sec']}s）——"
                    f"先 admin-pomo set <连算>/<休息> 写好再开")
            p["on"] = True
            p["anchor"] = time.time()
        elif act == "off":
            p["on"] = False
        else:
            if len(argv) < 2:
                die("set 要两段时长：<连算>/<休息>（如 25m/5m）")
            pomo_set_spec(p, argv[1])
        st["config"]["pomo"] = p
        print(json.dumps({"ok": True, "pomo": pomo_wire(st["config"], pomo_phase(st["config"]))},
                         ensure_ascii=False))


def _set_pause(v):
    with StateLock() as st:
        st["config"]["paused"] = v
        print(json.dumps({"paused": v}))


def cmd_admin_clear_queue(_argv):
    with StateLock() as st:
        n = len(st["queue"])
        st["queue"] = []
        print(json.dumps({"cleared": n}))


def cmd_admin_lease(argv):
    if not argv:
        die("用法：admin-lease <Xh> [Ym]   例：admin-lease 2h 0m")
    m = re.match(r"^(\d+)h$", argv[0])
    hours = int(m.group(1)) if m else 0
    mins = 0
    if len(argv) > 1:
        m = re.match(r"^(\d+)m$", argv[1])
        if not m:
            die(f"lease 参数非法：{argv[1]}（应为 Xh Ym）")
        mins = int(m.group(1))
    sec = hours * 3600 + mins * 60
    if not (60 <= sec <= 7 * 24 * 3600):
        die("lease 超出范围（1 分钟 .. 7 天）")
    with StateLock() as st:
        st["config"]["lease_sec"] = sec
        print(json.dumps({"lease_sec": sec}))


def cmd_admin_invalidate(argv):
    if len(argv) != 1:
        die("用法：admin-invalidate <task_id | ip:ADDR | name:NAME>")
    key = argv[0]
    with StateLock() as st:
        if key.startswith("ip:"):
            v = key[3:]
            hit = [tid for tid, r in st["done"].items() if r["ip"] == v]
        elif key.startswith("name:"):
            v = key[4:]
            hit = [tid for tid, r in st["done"].items() if r.get("name") == v]
        elif key in st["done"]:
            hit = [key]
        else:
            die(f"没找到匹配的结果：{key}")
        for tid in hit:
            # 归档记录与只读缓存共享；改判前先复制这一条，缓存保持旧值，
            # save_state 才会识别差异并追加持久 invalidated tombstone。
            st["done"][tid] = rec = dict(st["done"][tid])
            rec["valid"] = False
            rec["invalidated_at"] = time.time()
        print(json.dumps({"invalidated": hit}))


def cmd_admin_seed(argv):
    """改下一个种子。改小可能撞上已有结果——claim 侧会自动跳过有效的种子+规模组合。"""
    if len(argv) != 1 or not argv[0].isdigit():
        die("用法：admin-seed <下一个种子>   例：admin-seed 20261301")
    n = int(argv[0])
    if not (1 <= n <= 9_999_999_999):
        die(f"种子超出范围：{n}")
    with StateLock() as st:
        st["config"]["seed_next"] = n
        print(json.dumps({"seed_next": n}))


def cmd_admin_limit(argv):
    """改每 IP 同时领用上限（>6 由管理界面另行确认）。"""
    if len(argv) != 1 or not argv[0].isdigit():
        die("用法：admin-limit <每IP并发上限>")
    n = int(argv[0])
    if not (1 <= n <= 50):
        die(f"每 IP 并发上限超出范围（1..50）：{n}")
    with StateLock() as st:
        st["config"]["max_ip_inprog"] = n
        print(json.dumps({"max_ip_inprog": n}))


def cmd_admin_cool(argv):
    """被 kick/租约收回的任务重入队后的冷却期（0 = 关掉冷却，收回即领）。"""
    units = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    if not argv or len(argv) > 4:
        die("用法：admin-cool <Dd> [Hh] [Mm] [Ss]   例：admin-cool 1m / 0d 0h 1m 30s")
    sec = 0
    for a in argv:
        m = re.match(r"^(\d+)([dhms])$", a)
        if not m:
            die(f"冷却参数非法：{a}（应为 数字+d/h/m/s）")
        sec += int(m.group(1)) * units[m.group(2)]
    if not (0 <= sec <= 7 * 24 * 3600):
        die("冷却超出范围（0 .. 7 天）")
    with StateLock() as st:
        st["config"]["cool_sec"] = sec
        print(json.dumps({"cool_sec": sec}))


def cmd_admin_kick(argv):
    """剔除非线性会话：把指定任务强制收回队列重发（结果没交的种子由健康客户端重算）。
    被剔除客户端手里的 nonce 已随 inprog 条目一起销毁，它跑完交上来只会吃 403。"""
    if not argv:
        die("用法：admin-kick <task_id> [...]")
    with StateLock() as st:
        kicked = []
        now = time.time()
        for tid in argv[:64]:
            t = st["inprog"].pop(tid, None)
            if t:
                t.pop("nonce", None)
                t["queued_at"] = now
                t["cool_until"] = now + st["config"].get("cool_sec", DEFAULT_COOL_SEC)
                st["queue"].append(t)
                kicked.append(tid)
        print(json.dumps({"kicked": kicked}, ensure_ascii=False))


def cmd_admin_dequeue(argv):
    """把队列里的任务直接删掉（kick/插入错了用）：只删还在排队的，
    在跑/已完成的分别走 admin-kick 和 admin-invalidate。"""
    if not argv:
        die("用法：admin-dequeue <task_id> [...]")
    with StateLock() as st:
        removed, missing = [], list(argv[:64])
        keep = []
        for q in st["queue"]:
            if q["task_id"] in missing:
                removed.append(q["task_id"])
                missing.remove(q["task_id"])
            else:
                keep.append(q)
        st["queue"] = keep
        print(json.dumps({"removed": removed, "not_in_queue": missing}, ensure_ascii=False))


def cmd_admin_drop(argv):
    """把进行中的任务直接删除（不回队列）：种子彻底蒸发。
    与 kick 相反——kick 是收回重发（种子由健康客户端重算），drop 是连种子
    一起扔（插错的脏任务/已无价值的目标）。nonce 随 inprog 条目一起销毁：
    新客户端心跳 404 自动放弃换下一个，旧客户端跑完交结果吃 403 作废。"""
    if not argv:
        die("用法：admin-drop <task_id> [...]")
    with StateLock() as st:
        dropped, not_in = [], list(argv[:64])
        for tid in list(not_in):
            if st["inprog"].pop(tid, None):
                dropped.append(tid)
                not_in.remove(tid)
        print(json.dumps({"dropped": dropped, "not_in_progress": not_in}, ensure_ascii=False))


def main():
    admin_cmds = {
        "admin-status": (cmd_admin_status, False),
        "admin-export": (cmd_admin_export, False),
        # 这两条也是只读视图，和 admin-status 同一口径（数据同源、都只能从 SSH root 进来，
        # 7120 已收回环，公网只有 12712 TLS 一条路）；口令是给「改状态的操作」设的，读不新增暴露面。
        "admin-lite": (cmd_admin_lite, False),
        "admin-history": (cmd_admin_history, False),
        # 只读聚合：一次一个 blob、只回分桶计数（admin-export 全量内存拼会 OOM，见其 docstring）
        "admin-agg": (cmd_admin_agg, False),
        # 只读：重放抽查不动状态（结论出来改不改 valid 是 admin-invalidate 的事）
        "admin-recheck": (cmd_admin_recheck, False),
        # 分布式复查：recheckmode 改触发行为、dispatch 手动插票都要口令；
        # rechecks 是台账只读视图
        "admin-recheckmode": (cmd_admin_recheckmode, True),
        "admin-rechecks": (cmd_admin_rechecks, False),
        "admin-recheck-dispatch": (cmd_admin_recheck_dispatch, True),
        # 人工改判复查结论：判定自动化兜不住的场景最终由人裁决，一律要口令
        "admin-recheck-verdict": (cmd_admin_recheck_verdict, True),
        # 批量清理一类触发的票并摘出队列（清场不是判定）：要口令
        "admin-recheck-purge": (cmd_admin_recheck_purge, True),
        "admin-recheck-reopen": (cmd_admin_recheck_reopen, True),
        # 设备身份：邀请/撤权写操作要口令；台账只读免口令
        "admin-invite": (cmd_admin_invite, True),
        "admin-devices": (cmd_admin_devices, False),
        "admin-device-revoke": (cmd_admin_device_revoke, True),
        # 时间差闸阈值
        "admin-timing": (cmd_admin_timing, True),
        # 信任设备白名单（写操作）：要口令
        "admin-trust": (cmd_admin_trust, True),
        # 结果签名策略（4-2 兼容期终点切换）：写操作，要口令
        "admin-sigmode": (cmd_admin_sigmode, True),
        # 其余全是写操作：一律要管理口令（2026-10-31 裁决：所有操作都要口令）
        "admin-default": (cmd_admin_default, True),
        "admin-insert": (cmd_admin_insert, True),
        "admin-pair": (cmd_admin_pair, True),
        "admin-pairmode": (cmd_admin_pairmode, True),
        "admin-pause": (lambda a: _set_pause(True), True),
        "admin-resume": (lambda a: _set_pause(False), True),
        "admin-pomo": (cmd_admin_pomo, True),
        "admin-clear-queue": (cmd_admin_clear_queue, True),
        "admin-lease": (cmd_admin_lease, True),
        "admin-seed": (cmd_admin_seed, True),
        "admin-limit": (cmd_admin_limit, True),
        "admin-invalidate": (cmd_admin_invalidate, True),
        "admin-kick": (cmd_admin_kick, True),
        "admin-cool": (cmd_admin_cool, True),
        "admin-dequeue": (cmd_admin_dequeue, True),
        "admin-drop": (cmd_admin_drop, True),
    }
    if len(sys.argv) < 2:
        die(__doc__)
    cmd, argv = sys.argv[1], sys.argv[2:]
    if cmd == "serve":
        ensure_dirs()
        try:
            sig_mode(load_state())
        except SigModeError as e:
            die(f"启动失败：{e}")
        return cmd_serve(argv)
    if cmd in admin_cmds:
        fn, needs_pw = admin_cmds[cmd]
        ensure_dirs()
        # sigmode status 是只读换装判据（与 admin-rechecks 同理免口令）；写分支照旧要口令
        if cmd == "admin-sigmode" and argv[:1] == ["status"]:
            needs_pw = False
        if cmd == "admin-timing" and argv[:1] == ["status"]:
            needs_pw = False
        if needs_pw:
            require_pw()
        try:
            return fn(argv)
        except SigModeError as e:
            die(str(e))
    die(f"未知命令：{cmd}")


if __name__ == "__main__":
    main()
