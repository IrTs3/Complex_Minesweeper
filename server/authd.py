#!/usr/bin/env python3
"""网页版访问闸门的鉴权服务（服务端）。

只监听回环（默认 127.0.0.1:8090），由 nginx 的 auth_request / proxy_pass 调用，
**不直接对公网暴露**。

五个端点
--------
  GET  /auth    给 nginx auth_request 用：204 = 放行，401 = 拒
  GET  /entry   秘密入口的「已登录」分支：302 → /game（未登录 401）
  POST /login   校验密码，成功则下发会话 cookie
  POST /logout  清 cookie
  GET  /health  存活与状态（仅回环可见）

依赖：仅 Python 3 标准库。

安全说明（重要）
----------------
**本服务自己不带 TLS**：它只监听回环（127.0.0.1:8090），对外一律由 nginx 终结
HTTPS（443），密码与会话 cookie 因此**过网是加密的**（cookie 带 Secure）。
本服务仍只能算"防误入 / 软隔离"，不是安全边界——真正的边界是 nginx 那层
（auth_request + 404 隐藏资源 + 限流）。详见 docs/密码闸门.md。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import ipaddress
import json
import math
import os
import posixpath
import re
import secrets
import signal
import socket
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# --------------------------------------------------------------------------
# 与 tools/gate_manager.py **必须逐字一致**的常量。改动要同时改两端并跑两边 selftest。
# --------------------------------------------------------------------------
STORE_VERSION = 1
KDF_NAME = "scrypt"
# 与 gate_manager 一致：新普通密码 n=2^15，旧 n=2^14 按存储参数验证；管理块 n=2^16。
KDF_N, KDF_R, KDF_P, KDF_DKLEN, KDF_SALT_BYTES = 32768, 8, 1, 32, 16
LEGACY_KDF_N = 16384
ADMIN_KDF_N = 65536
KDF_PARAMS = {"kdf": KDF_NAME, "n": KDF_N, "r": KDF_R, "p": KDF_P,
              "dklen": KDF_DKLEN, "salt_bytes": KDF_SALT_BYTES}
LEGACY_KDF_PARAMS = {**KDF_PARAMS, "n": LEGACY_KDF_N}
ADMIN_KDF_PARAMS = {**KDF_PARAMS, "n": ADMIN_KDF_N}
KDF_MAXMEM = 128 * 1024 * 1024
MAX_STORE_ENTRIES = 48                  # 与 gate_manager.MAX_ENTRIES 一致

VECTOR_SALT = bytes(range(16))
VECTOR_PW = "cmsgate-selftest"
# 用 hex 而不是 Base64 —— Base64 有 standard/urlsafe 两种变体，跨实现比对时容易踩坑
VECTOR_HASH_HEX = "965b82216c97b2fb0d69f7f5e680bb42c97250ce7dc6e60971975fff4b14e44e"  # 旧 n=2^14
VECTOR_NEW_HASH_HEX = "d80ea6c88e8f714665dd9136317b364020d953a9e3ddba0ded3af3785aa642a0"
VECTOR_ADMIN_HASH_HEX = "545e6a938b6098956df878be49ca5d815061d420090423c313d5d4d1320bd0fc"

COOKIE_NAME = "cmsgate"
# 生产 HTTPS 用 __Host- 前缀：浏览器强制 Secure + Path=/ + 无 Domain，挡住同域
# 低权子域/路径的 cookie 注入。回环 HTTP 不能用这个前缀（会被浏览器直接丢弃），
# 因此按 scheme 拆分：HTTPS 用 __Host-cmsgate，本地 HTTP 沿用旧名 cmsgate。
COOKIE_NAME_SECURE = "__Host-" + COOKIE_NAME
COOKIE_VERSION = 1
SIG_PREFIX = b"cmsgate.v1."
MAX_COOKIE = 512                        # 超过就当没有 cookie
MAX_BODY = 8 * 1024
MAX_PW_LEN = 256
DEFAULT_SESSION_TTL = 24 * 3600         # 会话 cookie 之上的绝对上限
USAGE_MAX_BYTES = 5 * 1024 * 1024       # 使用记录超过就轮转
REVOKED_MAX_ENTRIES = 4096              # 吊销表硬上限；ttl=0 也不会无限增长
REVOKED_KEEP_BACKUPS = 1                # UTC 日轮转只留前一日备份，控制磁盘
GATE_OPEN_DEDUPE_S = 300                # 免密放行记录的去重窗口：同 ip+UA 只记一条
MUSIC_FLOWS_PER_DAY = 5                 # 默认歌单：每 IP 每天完整拉取流程上限（2026-11-13 用户裁决）
MUSIC_FLOW_WINDOW = 6 * 3600            # 流程活动窗口：音频请求会续期；超窗须重新 grant（再花一次额度）


def music_counts(manifest: Path | None) -> bool:
    """这次 manifest 探测要不要消耗当日额度。

    authd 拿到 --music-manifest 且文件不存在（歌单没配 / 已被管理员清空）= 不计：
    空歌单的探测烧额度毫无收益，还会咬人——玩家上午探空烧完 2 次，管理员晚上
    传歌上架，玩家当天就拉不到（超额 404 与「没配」在客户端同形，无法区分）。
    authd 不知道路径（旧 unit 没传参）= 照旧计数，向后兼容。"""
    return manifest is None or manifest.exists()

# 闸门全局配置（gateconfig.json）——与 tools/gate_manager.py 的 GATE_VERSION 必须一致
GATE_VERSION = 1
GATE_CONFIG_NAME = "gateconfig.json"
ISO_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
UA_MAX = 300                            # 使用记录里 UA 原文的截断长度

# 拒绝原因（写进使用记录，也回给密码页决定文案）
R_BAD_PW = "bad_password"
R_THROTTLED = "throttled"
R_TABLE_TOO_LARGE = "table_too_large"
# 停用/过期只进 usage.jsonl 供管理员追查，**不回给客户端**（2026-11-16 收敛）：
# 密码状态是存在性信息，前提是先猜中高熵密码串；对外一律按 bad_password 处理，
# 被停用的访客看到的就是「密码不正确」。
R_DISABLED = "disabled"
R_EXPIRED = "expired"
# 闸门开放（免密）放行——只进 usage.jsonl，不是给密码页看的文案
R_GATE_OPEN = "gate_open"
# 原因 → 说给用户的话。**必须与 web/gate/gate.js 的 MSG 逐字一致**（T55 钉住），
# 否则同一个失败在「有 JS」和「无 JS」两条路上会显示成两句不一样的话。
# 表里只有对外可见的两条；R_DISABLED/R_EXPIRED 不在此表，经 reason_sentence()
# 与 deny() 的收敛后同样落到 R_BAD_PW 的话术。
REASON_ZH = {
    R_BAD_PW: "密码不正确，请重试",
    R_THROTTLED: "尝试过于频繁，请等一会儿再试",
    R_TABLE_TOO_LARGE: "密码表过大，登录已暂停，请联系管理员精简",
}

# 无 JavaScript 的原生表单提交走这条：把提示写在**本响应体**里，不做任何跳转。
# 密码页挂在随机路径 /gate/<TOKEN>/ 上，authd 不知道也不该知道它（拼一个公开路径
# 302 过去等于把入口广播出去，老代码跳 /gate/?e=N 则会被 404 模型吃掉）。
# ★ 页面里不许有 <style>/style=/内联 <script>：继承的 CSP 是 style-src/script-src
#   'self'，写了只会被浏览器静默拦掉。裸 HTML 正是这条降级路径想要的样子。
NOJS_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>复数扫雷 · 访问验证</title>
</head>
<body>
<h1>复数扫雷 · 访问验证</h1>
<p>{msg}</p>
<p>请用浏览器的前退（Back）回到登录页，重新输入密码。</p>
</body>
</html>
"""


def nojs_page(msg: str) -> bytes:
    """只接受 REASON_ZH 里的固定句子（或带整秒数的节流句），不回显任何请求内容。"""
    return NOJS_PAGE.format(msg=msg).encode("utf-8")


def reason_sentence(reason: str, retry: int) -> str:
    base = REASON_ZH.get(reason, REASON_ZH[R_BAD_PW])
    if reason == R_THROTTLED and retry > 0:
        return f"尝试过于频繁，请等 {retry} 秒后再试"
    return base

# 应用层节流（与 nginx 的 limit_req 互补：nginx 挡高频，这里挡低频慢速字典攻击）
# nginx 侧已经把登录卡到 10 r/m，所以这里不必太激进；阈值放宽一点，
# 免得正常用户手滑几次就被锁（被锁时会给 429，不是 401 —— 见 _handle_login）
THROTTLE_SOFT = 8                       # 连败到此开始短期锁定
THROTTLE_HARD = 20                      # 连败到此开始长期锁定
THROTTLE_SOFT_LOCK = 60
THROTTLE_HARD_LOCK = 300
THROTTLE_FAIL_SLEEP = 0.5
THROTTLE_WINDOW = 3600                 # 固定滑动窗口；过期失败不再累计成永久硬锁


def now_ts() -> int:
    return int(time.time())


def _normalized_uri(raw: str) -> str | None:
    """X-Original-URI 是 nginx 透传的 $request_uri **原始串**，而 nginx 的 location
    匹配用的是归一化后的 URI——不归一化就对不齐，/dist/../music-default/… 会绕过
    音乐额度计数（M-2，2026-11-25 第八轮）。对齐 nginx 同一步：去 query、百分号
    解码、合并 ../；归一化后仍残留 .. 的路径一律**返回 None**——
    N1（第十轮审计）：旧写法兜底 `return "/"`，而 `/` 的语义是「放行且不计费」，
    absolute-form 请求行（`GET http://host/music-default/…`）等归不进正常路径的
    输入全都落到 `/`，音乐额度被整段跳过。fail-closed：归不出来就拒绝，调用方收
    None 回 401。M4（第九轮审计）：posixpath.normpath **保留双前导斜杠**
    （"//music-default/x" 归一化后原样通过）——nginx 对 // 开头的路径照样命中
    location，而前缀判定对不上 → 额度计数被绕过。先归并任意多个前导 /。"""
    path = urllib.parse.unquote(raw.split("?", 1)[0])
    path = re.sub(r"^/+", "/", path) or "/"
    norm = posixpath.normpath(path)
    if ".." in norm.split("/") or not norm.startswith("/"):
        return None
    return norm


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64u_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def normalize_kdf_params(raw, *, allowed_ns=(KDF_N, LEGACY_KDF_N)) -> dict:
    """与 gate_manager 相同的封闭参数白名单，防止旧格式兼容变成资源预算绕过。"""
    if not isinstance(raw, dict):
        raise ValueError("KDF 参数不是对象")
    out = {}
    for key in ("kdf", "n", "r", "p", "dklen", "salt_bytes"):
        v = raw.get(key)
        if (key == "kdf" and v != KDF_NAME) or (key != "kdf" and type(v) is not int):
            raise ValueError(f"KDF 参数 {key} 非法")
        out[key] = v
    for p in (KDF_PARAMS, LEGACY_KDF_PARAMS, ADMIN_KDF_PARAMS):
        if p["n"] in allowed_ns and p == out:
            return dict(p)
    raise ValueError("不支持的 KDF 参数组合")


def scrypt_with_params(pw: str, salt: bytes, params: dict) -> bytes:
    p = normalize_kdf_params(params, allowed_ns=(KDF_N, LEGACY_KDF_N, ADMIN_KDF_N))
    return hashlib.scrypt(pw.encode("utf-8"), salt=salt, n=p["n"], r=p["r"], p=p["p"],
                          dklen=p["dklen"], maxmem=KDF_MAXMEM)


def die(msg: str, code: int = 1):
    print(f"authd: 致命错误：{msg}", file=sys.stderr, flush=True)
    sys.exit(code)


def log(msg: str) -> None:
    print(f"authd: {msg}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# 密码表（按 mtime 热重载）
# --------------------------------------------------------------------------
class Store:
    """passwords.json 的只读视图。文件被原子替换后，下一次请求自动加载新表。"""

    def __init__(self, state: Path):
        self.path = state / "passwords.json"
        self._lock = threading.Lock()
        self._mtime = None
        self._gen = 0
        self._entries: dict[str, dict] = {}
        self._last_error = ""
        self.reload(force=True)

    def reload(self, *, force: bool = False) -> bool:
        """返回 True 表示本次真的重新加载了。"""
        with self._lock:
            try:
                st = self.path.stat()
            except OSError as e:
                if force or self._mtime is not None:
                    self._set_empty(f"读不到密码表：{e}")
                return False
            if not force and self._mtime == st.st_mtime_ns:
                return False
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                gen, entries = self._validate(data)
            except Exception as e:                      # 解析失败 → 拒绝（fail closed）
                # 2026-11-27 审计 S11：解析失败也要更新 _mtime。否则坏表在位期间
                # 每个 /auth 都重读重解析一遍（与 GateConfig.reload 的写法对齐）。
                self._mtime = st.st_mtime_ns
                self._set_empty(f"密码表不可用：{e}")
                return False
            self._mtime = st.st_mtime_ns
            self._gen = gen
            self._entries = entries
            self._last_error = ""
            log(f"已加载密码表：gen={gen} 条目={len(entries)}")
            if len(entries) > MAX_STORE_ENTRIES:
                log(f"错误：密码表条目 {len(entries)} 超过上限 {MAX_STORE_ENTRIES}，"
                    "登录将返回 503，直至管理员精简")
            return True

    def _set_empty(self, why: str) -> None:
        if self._last_error != why:
            log(f"警告：{why}（按「无有效密码」处理，所有人都会看到密码页）")
        self._last_error = why
        self._gen = 0
        self._entries = {}

    def _validate(self, data) -> tuple[int, dict[str, dict]]:
        if not isinstance(data, dict):
            raise ValueError("顶层不是对象")
        if data.get("version") != STORE_VERSION:
            raise ValueError(f"version={data.get('version')!r} 不支持")
        gen = data.get("gen")
        if not isinstance(gen, int) or gen < 0:
            raise ValueError("gen 非法")
        params = normalize_kdf_params(data.get("params"))
        raw = data.get("entries")
        if not isinstance(raw, list):
            raise ValueError("entries 不是数组")
        out: dict[str, dict] = {}
        for e in raw:
            if not isinstance(e, dict):
                raise ValueError("条目不是对象")
            eid = e.get("id")
            if not isinstance(eid, str) or not eid or len(eid) > 32:
                raise ValueError("条目 id 非法")
            if eid in out:
                raise ValueError(f"条目 id 重复：{eid}")
            raw_ep = e.get("params")
            if raw_ep is None and "n" in e:
                raw_ep = {key: e[key] for key in KDF_PARAMS}
            ep = normalize_kdf_params(raw_ep or params)
            salt = b64u_decode(e["salt"]) if isinstance(e.get("salt"), str) else None
            h = b64u_decode(e["hash"]) if isinstance(e.get("hash"), str) else None
            if salt is None or len(salt) != ep["salt_bytes"]:
                raise ValueError(f"条目 {eid} 的 salt 长度错误")
            if h is None or len(h) != ep["dklen"]:
                raise ValueError(f"条目 {eid} 的 hash 长度错误")
            rev = e.get("rev", 1)
            if not isinstance(rev, int):
                raise ValueError(f"条目 {eid} 的 rev 非法")
            enabled = e.get("enabled", True)
            if not isinstance(enabled, bool):
                raise ValueError(f"条目 {eid} 的 enabled 不是布尔值")
            exp_raw = e.get("expires_at")
            expires_ts = 0
            if exp_raw is not None:
                if not isinstance(exp_raw, str) or not ISO_Z_RE.match(exp_raw):
                    raise ValueError(f"条目 {eid} 的 expires_at 不是 ISO UTC 串")
                expires_ts = int(datetime.strptime(exp_raw, "%Y-%m-%dT%H:%M:%SZ")
                                 .replace(tzinfo=timezone.utc).timestamp())
            out[eid] = {"salt": salt, "hash": h, "params": ep, "rev": rev,
                        "label": str(e.get("label", ""))[:64],
                        "enabled": enabled, "expires_ts": expires_ts,
                        "expires_at": exp_raw or ""}
        return gen, out

    def snapshot(self) -> tuple[int, dict[str, dict]]:
        with self._lock:
            return self._gen, dict(self._entries)

    @property
    def last_error(self) -> str:
        return self._last_error

    def count(self) -> int:
        with self._lock:
            return len(self._entries)


# --------------------------------------------------------------------------
# 闸门全局配置（gateconfig.json，按 mtime 热重载）
# --------------------------------------------------------------------------
class GateConfig:
    """总开关 `require_password` + 管理口令哈希。

    **缺文件 / 解析失败 → 一律按「需要密码」处理（fail closed）**：
    宁可多要一次密码，也不能因为读不到配置就把整站敞开。
    """

    def __init__(self, state: Path):
        self.path = state / GATE_CONFIG_NAME
        self._lock = threading.Lock()
        self._mtime = None
        self._require = True
        self._admin: dict | None = None
        self._updated_at = ""
        self._last_error = ""
        self.reload(force=True)

    def reload(self, *, force: bool = False) -> bool:
        with self._lock:
            try:
                st = self.path.stat()
            except OSError:
                first = self._mtime is None and not force
                self._reset("配置文件不存在")
                if first:
                    log(f"闸门配置：{self.path} 不存在，按「需要密码」处理")
                return False
            if not force and self._mtime == st.st_mtime_ns:
                return False
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                require, admin, updated = self._validate(data)
            except Exception as e:
                self._reset(f"闸门配置不可用：{e}")
                self._mtime = st.st_mtime_ns          # 别每个请求都重读 + 重报
                log(f"警告：{self._last_error}（按「需要密码」处理）")
                return False
            self._mtime = st.st_mtime_ns
            self._require, self._admin, self._updated_at = require, admin, updated
            self._last_error = ""
            log(f"已加载闸门配置：需要密码={require} "
                f"管理口令={'已设置' if admin else '未设置'}")
            return True

    def _reset(self, why: str) -> None:
        self._require, self._admin, self._updated_at = True, None, ""
        self._last_error = why

    @staticmethod
    def _validate(data) -> tuple[bool, dict | None, str]:
        if not isinstance(data, dict):
            raise ValueError("顶层不是对象")
        if data.get("version") != GATE_VERSION:
            raise ValueError(f"version={data.get('version')!r} 不支持")
        require = data.get("require_password")
        if not isinstance(require, bool):
            raise ValueError("require_password 不是布尔值")
        updated = data.get("updated_at", "")
        if not isinstance(updated, str) or (updated and not ISO_Z_RE.match(updated)):
            raise ValueError("updated_at 不是 ISO UTC 串")
        raw = data.get("admin")
        admin = None
        if raw is not None:
            if not isinstance(raw, dict):
                raise ValueError("admin 不是对象")
            ap = normalize_kdf_params(raw, allowed_ns=(KDF_N, LEGACY_KDF_N, ADMIN_KDF_N))
            try:
                salt = b64u_decode(raw["salt"]) if isinstance(raw.get("salt"), str) else None
                h = b64u_decode(raw["hash"]) if isinstance(raw.get("hash"), str) else None
            except Exception:
                raise ValueError("admin 的 salt/hash 不是合法 Base64")
            if salt is None or len(salt) != ap["salt_bytes"]:
                raise ValueError("admin.salt 长度错误")
            if h is None or len(h) != ap["dklen"]:
                raise ValueError("admin.hash 长度错误")
            admin = {"salt": salt, "hash": h, "params": ap}
        return require, admin, updated

    def snapshot(self) -> tuple[bool, dict | None, str]:
        with self._lock:
            return self._require, self._admin, self._updated_at

    def require_password(self) -> bool:
        with self._lock:
            return self._require

    @property
    def last_error(self) -> str:
        return self._last_error


# --------------------------------------------------------------------------
# 会话 cookie
# --------------------------------------------------------------------------
class Sessions:
    def __init__(self, state: Path, ttl: int):
        # 2026-11-27 审计 P2-3：帮助文案写「0 = 不设上限」，但 exp = iat + 0 会让
        # 刚签发的 cookie 立刻过期（verify 的 exp < t 恒真）——口令正确也永远停在
        # 密码页，且 logout 写的吊销条目 min(exp, t+0) = t 立即失效（等于没吊销）。
        # 0 在这里换成一个大哨兵，issue/verify/revoke 三处自动同口径。
        self.ttl = ttl if ttl > 0 else 2 ** 31
        self.key = self._load_key(state)
        # IP 假名化用的子密钥：对外分享日志时只给 ip_hash。
        # 本机 usage.jsonl 仍并存明文 ip（管理员排障需要看 IP，见 docs/密码闸门.md「访问日志与隐私」）。
        self.ip_key = hmac.new(self.key, b"cmsgate.ipkey.v1", hashlib.sha256).digest()
        # 登出后的会话签名 → 该签名原本的到期时间。服务端无状态签名意味着
        # 只清浏览器 cookie 的话，被复制走的那份仍然有效到 24h 后——登出必须
        # 在服务端也作废它。只存签名（不存 payload），到期自动清。
        # 表落盘到 state 目录（0600）：重启后这些登出依然作废，不给
        # 「被复制走的 cookie 等一次重启就复活」留窗口。
        self._rev_path = state / "revoked.json"
        self._revoked: dict[str, int]
        self._revoke_all_before: int
        self._revoked, self._revoke_all_before = self._load_revoked(state)
        self._rev_lock = threading.Lock()
        self._revoked_day = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    @staticmethod
    def _harden_key_file(p: Path, st: os.stat_result | None = None) -> None:
        """密钥文件必须 0600 且属于当前运行账户；能修就修，修不了要留痕。"""
        try:
            os.chmod(p, 0o600)
        except OSError as e:
            log(f"警告：签名密钥 chmod 0600 失败（{e}）：{p}")
        try:
            st = st or p.stat()
            if st.st_uid != os.geteuid():
                os.chown(p, os.geteuid(), -1)
                log(f"已修正签名密钥属主为当前运行账户：{p}")
        except OSError as e:
            log(f"警告：签名密钥属主检查/修正失败（{e}）：{p}")

    @staticmethod
    def _load_key(state: Path) -> bytes:
        p = state / "secret.key"
        try:
            st = p.stat()
            raw = p.read_bytes()
            if len(raw) >= 32:
                # 旧部署可能把密钥落成 0644/root 属主；读到后立刻收口。
                Sessions._harden_key_file(p, st)
                return raw
        except OSError:
            pass
        raw = secrets.token_bytes(32)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(raw)
        Sessions._harden_key_file(p)
        log(f"已生成新的签名密钥：{p}（旧会话全部失效）")
        return raw

    def _load_revoked(self, state: Path) -> tuple[dict[str, int], int]:
        """启动时恢复吊销表；文件缺失/损坏都当成空表（只影响历史登出，不影响新登出）。

        兼容旧版「裸 dict[sig, exp]」；新版把 revoke-all-before 截止时间与条目一起落盘。
        current 丢失时回退到最近一份日轮转备份，避免部署/崩溃把历史登出吞掉。
        """
        paths = [state / "revoked.json"]
        backups = sorted(state.glob("revoked.json.*"),
                         key=lambda q: q.stat().st_mtime if q.exists() else 0,
                         reverse=True)
        paths.extend(backups[:REVOKED_KEEP_BACKUPS])
        data = None
        for p in paths:
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                break
            except Exception:
                continue
        if not isinstance(data, dict):
            return {}, 0
        if isinstance(data.get("entries"), dict):
            raw = data["entries"]
            before = data.get("before", 0)
        else:
            raw, before = data, 0
        before = before if isinstance(before, int) and before >= 0 else 0
        t = now_ts()
        return ({str(k): v for k, v in raw.items()
                 if isinstance(k, str) and isinstance(v, int) and v >= t}, before)

    def _rotate_revoked_backup(self) -> None:
        """UTC 日翻转时把 current 原子挪为前一日备份，再写新的 current。

        ttl=0 的条目本身不会过期，所以真正防无限增长的是 REVOKED_MAX_ENTRIES +
        revoke-all-before 截止线；日轮转只负责把单文件写放大与磁盘占用压住。
        """
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if today == self._revoked_day:
            return
        if self._rev_path.exists():
            backup = self._rev_path.with_name(f"revoked.json.{self._revoked_day}")
            try:
                os.replace(self._rev_path, backup)
            except OSError as e:
                log(f"吊销表日轮转失败（继续写 current）：{e}")
        backups = sorted(self._rev_path.parent.glob("revoked.json.*"),
                         key=lambda q: q.stat().st_mtime if q.exists() else 0,
                         reverse=True)
        for old in backups[REVOKED_KEEP_BACKUPS:]:
            try:
                old.unlink()
            except OSError:
                pass
        self._revoked_day = today

    def _persist_revoked(self) -> None:
        # 临时文件 + os.replace 原子换入；写失败只记日志——内存表仍在，
        # 本次登出依旧生效，只是重启后回到「无落盘」的旧窗口。
        try:
            tmp = self._rev_path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "before": self._revoke_all_before,
                           "entries": self._revoked}, f)
            os.replace(tmp, self._rev_path)
        except OSError as e:
            log(f"吊销表落盘失败（重启后未落盘的登出会失效）：{e}")

    def sig_of(self, cookie: str) -> str | None:
        """只验格式与签名，返回会话签名（不查吊销/过期——调用方刚 verify 过）。"""
        if not cookie or len(cookie) > MAX_COOKIE or cookie.count(".") != 1:
            return None
        p, sig = cookie.split(".", 1)
        if not p.isascii() or not sig.isascii():
            return None
        if not hmac.compare_digest(sig, self._sign(p)):
            return None
        return sig

    def _sign(self, payload_b64: str) -> str:
        mac = hmac.new(self.key, SIG_PREFIX + payload_b64.encode("ascii"), hashlib.sha256).digest()
        return b64u_encode(mac)

    def issue(self, pwid: str, rev: int, gen: int) -> str:
        # 吊销表溢出时会推进 revoke-all-before；新会话必须落在截止线之后，
        # 否则同秒登录会签发一枚 verify 必然拒绝的 cookie。
        iat = max(now_ts(), self._revoke_all_before + 1)
        payload = {"v": COOKIE_VERSION, "pwid": pwid, "rev": rev, "gen": gen,
                   "iat": iat, "exp": iat + self.ttl}
        p = b64u_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
        return f"{p}.{self._sign(p)}"

    def verify(self, cookie: str, store: Store) -> str | None:
        """返回命中的 pwid，或 None。"""
        if not cookie or len(cookie) > MAX_COOKIE or cookie.count(".") != 1:
            return None
        p, sig = cookie.split(".", 1)
        # _sign 里是 .encode("ascii")：非 ASCII 的 cookie 会在 try 之外抛
        # UnicodeEncodeError，把整个请求变成 500（正常应是 401）。
        if not p.isascii() or not sig.isascii():
            return None
        if not hmac.compare_digest(sig, self._sign(p)):     # 常量时间
            return None
        with self._rev_lock:
            if sig in self._revoked:
                return None                         # 已登出
        try:
            payload = json.loads(b64u_decode(p))
        except Exception:
            return None
        if not isinstance(payload, dict) or payload.get("v") != COOKIE_VERSION:
            return None
        exp, iat = payload.get("exp"), payload.get("iat")
        if not isinstance(exp, int) or not isinstance(iat, int):
            return None
        with self._rev_lock:
            if iat <= self._revoke_all_before:
                return None                         # 被全局截止线覆盖
        t = now_ts()
        if exp < t or iat > t + 300:                        # 过期 / 签发时间离谱
            return None
        pwid = payload.get("pwid")
        if not isinstance(pwid, str):
            return None
        gen, entries = store.snapshot()
        if payload.get("gen") != gen:                       # revoke-all 已生效
            return None
        e = entries.get(pwid)
        if e is None:                                       # 该密码已被删除
            return None
        if not e["enabled"]:                                # 该密码已被禁用
            return None                                     # → 已登录的会话立刻失效
        if e["expires_ts"] and e["expires_ts"] < t:         # 该密码已过期
            return None
        if payload.get("rev") != e["rev"]:                  # 该密码已被轮换
            return None
        return pwid

    def revoke(self, cookie: str) -> None:
        """登出：把这份 cookie 的签名记进吊销表（到它原本的 exp 为止）。"""
        if not cookie or len(cookie) > MAX_COOKIE or cookie.count(".") != 1:
            return
        p, sig = cookie.split(".", 1)
        if not p.isascii() or not sig.isascii():
            return
        if not hmac.compare_digest(sig, self._sign(p)):
            return  # 不是我们签的，不给攻击者往表里塞垃圾的机会
        try:
            payload = json.loads(b64u_decode(p))
        except Exception:
            return
        exp = payload.get("exp") if isinstance(payload, dict) else None
        t = now_ts()
        if not isinstance(exp, int) or exp < t:
            exp = t + self.ttl
        with self._rev_lock:
            self._rotate_revoked_backup()
            for k in [k for k, v in self._revoked.items() if v < t]:
                self._revoked.pop(k, None)
            if len(self._revoked) >= REVOKED_MAX_ENTRIES:
                # ttl=0 时条目不会自然过期。达到上限不能直接丢最老吊销（那会让
                # 被复制走的旧 cookie 复活），改用 fail-closed 的全局截止线：
                # 截止线之前签发的会话全部作废，新登录仍可正常签发。
                self._revoke_all_before = max(self._revoke_all_before, t)
                self._revoked.clear()
                log("吊销表达到上限，已推进 revoke-all-before（旧会话全部作废，新登录不受影响）")
            self._revoked[sig] = min(exp, t + self.ttl)
            self._persist_revoked()

    def ip_hash(self, ip: str) -> str:
        return hmac.new(self.ip_key, ip.encode("utf-8"), hashlib.sha256).hexdigest()


# --------------------------------------------------------------------------
# 默认歌单拉取流程闸（每 IP）：一次「完整拉取流程」= 一次 manifest 放行 + 随后
# 的音频文件串。manifest 花 1 次当日额度；音频本体不另行计数，但必须在活动窗口
# 内（窗口由最近一次音频请求续期——慢速下载 616MB 也不会被中途掐断），超窗须重
# 新 grant（再花一次）。key = ip_hash|当日：重开浏览器/重登都不重置（按 IP 就按
# IP，校园网 NAT 出口一个 IP 背后是一层楼，额度共享——2026-11-13 用户裁决）。
# 持久化照吊销表那套（tmp + os.replace 原子换入），加载丢掉坏条目、非当日 key
# 在 grant 时清掉 = 日期自然翻转重置。
# --------------------------------------------------------------------------
class MusicFlows:
    def __init__(self, state: Path):
        self._path = state / "musicflow.json"
        self._flows: dict[str, dict] = self._load(state)
        self._lock = threading.Lock()

    @staticmethod
    def _load(state: Path) -> dict:
        """恢复流程计数；文件缺失/损坏当空表（只影响当日额度，重新计即可）。"""
        try:
            data = json.loads((state / "musicflow.json").read_text(encoding="utf-8"))
        except Exception:
            return {}
        if not isinstance(data, dict):
            return {}
        ok: dict[str, dict] = {}
        for k, v in data.items():
            if (isinstance(k, str) and isinstance(v, dict)
                    and isinstance(v.get("n"), int) and v["n"] >= 0
                    and isinstance(v.get("last"), (int, float))):
                ok[k] = {"n": v["n"], "last": float(v["last"])}
        return ok

    def _persist(self) -> None:
        try:
            tmp = self._path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._flows, f)
            os.replace(tmp, self._path)
        except OSError as e:
            log(f"歌单拉取流程计数落盘失败（重启后当日额度重算）：{e}")

    def grant(self, ip_hash: str, today: str | None = None,
              now: float | None = None) -> bool:
        """manifest 放行并花 1 次当日额度。满了返回 False（不消耗）。"""
        day = today or datetime.now().astimezone().strftime("%Y-%m-%d")
        t = now if now is not None else now_ts()
        key = ip_hash + "|" + day
        with self._lock:
            for k in [k for k in self._flows if not k.endswith("|" + day)]:
                self._flows.pop(k, None)          # 日期翻转：昨天的额度全部作废
            rec = self._flows.get(key)
            if rec is None:
                rec = {"n": 0, "last": 0.0}
                self._flows[key] = rec
            if rec["n"] >= MUSIC_FLOWS_PER_DAY:
                return False
            rec["n"] += 1
            rec["last"] = t
            self._persist()
            return True

    def allow_audio(self, ip_hash: str, today: str | None = None,
                    now: float | None = None) -> bool:
        """音频文件请求：必须在当日某个流程的活动窗口内（窗口随请求续期）。"""
        day = today or datetime.now().astimezone().strftime("%Y-%m-%d")
        t = now if now is not None else now_ts()
        key = ip_hash + "|" + day
        with self._lock:
            rec = self._flows.get(key)
            if rec is None or t - rec["last"] > MUSIC_FLOW_WINDOW:
                return False
            rec["last"] = t                    # 活动续期：慢速下载不会被中途掐断
            self._persist()
            return True


# --------------------------------------------------------------------------
# 应用层防爆破
# --------------------------------------------------------------------------
class KdfBudget:
    def __init__(self, rate=4.0, burst=8.0):
        self.rate = float(rate)
        self.burst = float(burst)
        self._tokens = float(burst)
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def take(self, cost: int, now=None) -> int:
        """成功取走 cost 个配额返回 0，否则返回最短等待秒数。"""
        if cost <= 0:
            return 0
        now = time.monotonic() if now is None else now
        with self._lock:
            self._tokens = min(
                self.burst,
                self._tokens + max(0.0, now - self._last) * self.rate
            )
            self._last = now
            if cost > self.burst:
                return max(1, math.ceil(cost / self.rate))
            if self._tokens + 1e-9 < cost:
                return max(1, math.ceil((cost - self._tokens) / self.rate))
            self._tokens = max(0.0, self._tokens - cost)
            return 0


class Throttle:
    def __init__(self):
        self._lock = threading.Lock()
        self._state: dict[str, dict] = {}
        self._last_sweep = now_ts()

    @staticmethod
    def _prune(s: dict, t: int) -> None:
        cut = t - THROTTLE_WINDOW
        fails = s.get("fails", [])
        s["fails"] = [ts for ts in fails if ts > cut]

    def check(self, ip: str) -> int:
        """返回还需等待的秒数（0 = 放行）；同时淘汰窗口外失败。"""
        with self._lock:
            t = now_ts()
            s = self._state.get(ip)
            if not s:
                return 0
            self._prune(s, t)
            left = s.get("locked_until", 0) - t
            if left <= 0:
                s["probe_used"] = False
                if not s["fails"]:
                    self._state.pop(ip, None)
            return max(0, left)

    def check_probe(self, ip: str) -> tuple[int, bool]:
        """锁定期只放行一次口令校验。

        返回 (剩余秒数, 是否拿到本次锁内校验名额)。并发请求只有一个能拿到
        True，其余直接 429；正确口令走 ok() 清锁，错误口令由 fail() 刷新锁并
        保留 probe_used，避免锁定期内反复做 KDF。
        """
        with self._lock:
            t = now_ts()
            s = self._state.get(ip)
            if not s:
                return 0, False
            self._prune(s, t)
            left = s.get("locked_until", 0) - t
            if left <= 0:
                s["probe_used"] = False
                if not s["fails"]:
                    self._state.pop(ip, None)
                return 0, False
            if s.get("probe_used", False):
                return left, False
            s["probe_used"] = True
            return left, True

    def cancel_probe(self, ip: str) -> None:
        """没真正做 KDF（例如计算闸排队超时）时把锁内名额还回去。"""
        with self._lock:
            s = self._state.get(ip)
            if s and s.get("locked_until", 0) > now_ts():
                s["probe_used"] = False

    def fail(self, ip: str, *, locked_probe: bool = False) -> float:
        """记一次失败，返回本次应 sleep 的秒数。

        locked_probe=True 表示这次失败发生在锁定期的那一次校验里：锁仍按原策略
        刷新，但 probe_used 必须保持 True，否则攻击者可在锁内连续触发 KDF。
        """
        with self._lock:
            t = now_ts()
            s = self._state.setdefault(ip, {"fails": [], "locked_until": 0,
                                            "probe_used": False})
            self._prune(s, t)
            s["fails"].append(t)
            n = len(s["fails"])
            if n >= THROTTLE_HARD:
                s["locked_until"] = t + THROTTLE_HARD_LOCK
            elif n >= THROTTLE_SOFT:
                s["locked_until"] = t + THROTTLE_SOFT_LOCK
            else:
                s["locked_until"] = 0
            if not locked_probe:
                s["probe_used"] = False
            return min(THROTTLE_FAIL_SLEEP + 0.25 * (n - 1), 2.0)

    def ok(self, ip: str) -> None:
        with self._lock:
            self._state.pop(ip, None)

    def maybe_sweep(self) -> None:
        """每隔一段时间清一次；sweep 本身不能只写在文件里没人调。"""
        do_sweep = False
        t = now_ts()
        with self._lock:
            if t - self._last_sweep >= 300:
                self._last_sweep = t
                do_sweep = True
                for ip, s in list(self._state.items()):
                    self._prune(s, t)
                    # 活跃锁保留到原截止时刻；其后失败列表也已按滑动窗口淘汰。
                    if not s["fails"] and s.get("locked_until", 0) <= t:
                        self._state.pop(ip, None)
        if do_sweep:
            # 与节流表共用 300s 节奏；不能只在同 IP 再次登录时才 pop。
            _sweep_login_backoff(t)


# --------------------------------------------------------------------------
# 使用记录
# --------------------------------------------------------------------------
# UA 解析：纯正则、零依赖。**顺序即优先级**——微信/Edge 的 UA 里同时带着
# Chrome 与 Safari 的标记，先判外壳再判内核，否则全都认成 Chrome。
# 识别不出来就老实回 "-"，不瞎猜。
UA_BROWSERS = (
    ("WeChat", r"MicroMessenger/(\d+[\d.]*)"),
    ("Edge", r"Edg(?:e|A|iOS)?/(\d+[\d.]*)"),
    ("Opera", r"(?:OPR|Opera)[/ ](\d+[\d.]*)"),
    ("Samsung Internet", r"SamsungBrowser/(\d+[\d.]*)"),
    ("Firefox", r"(?:Firefox|FxiOS)/(\d+[\d.]*)"),
    ("Chrome", r"(?:Chrome|CriOS)/(\d+[\d.]*)"),
    ("Safari", r"Version/(\d+[\d.]*)[^)]*Safari/"),
    ("curl", r"curl/(\d+[\d.]*)"),
    ("wget", r"[Ww]get/(\d+[\d.]*)"),
    ("python-requests", r"python-requests/(\d+[\d.]*)"),
    ("okhttp", r"okhttp/(\d+[\d.]*)"),
    ("Go-http-client", r"Go-http-client/(\d+[\d.]*)"),
)


def _win_name(nt: str) -> str:
    # Windows 11 在 UA 里也报 NT 10.0，无法区分，所以写「10/11」
    return {"10.0": "Windows 10/11", "6.3": "Windows 8.1", "6.2": "Windows 8",
            "6.1": "Windows 7", "6.0": "Windows Vista"}.get(nt, f"Windows NT {nt}")


KDF_VERIFY_FLOOR = 6
"""M10（第九轮审计）：每次登录至少做这么多次 scrypt —— 条目不足时用哑验证补齐，
耗时下限恒定，不泄漏「表里有几条」（条目数本身也是信息）。

★ 上限**不能**由这个常量决定：旧写法把整轮验证截到 6 条，第 7 条以后的密码从此
   静默登不进去（一次性告警在 stderr，运维看不见 = 用户只会说「密码不对」）。
   一张表能有多大是管理员决定的，不是攻击者能推的；内存/CPU 面由 _SCRYPT_SEM
   钉住（同时 4 次 scrypt 在飞），连接面由 M2/G4 的 MAX_ACTIVE 钉住。
   条目数超过 KDF_SIZE_SOFT_CAP 时吭一声，把账算给运维，不擅自砍人。"""

KDF_SIZE_SOFT_CAP = 12

#: G4（第十轮审计）：普通 scrypt 约 32MB、旧 16MB 栈外内存，真正的内存阀门在这里——
#: 与连接数解耦。4 × 32MB = 128MB 峰值，登录排队由线程自然阻塞承担。
_SCRYPT_SEM = threading.BoundedSemaphore(4)

_KDF_SIZE_WARNED = False


def pick_pw_entry(entries: dict[str, dict], pw: str) -> tuple[str | None, dict | None]:
    """拿明文密码在整表里选条目，返回 (id, entry) 或 (None, None)。

    没有匹配也把预算走满、被停用/过期的条目**同样要算 scrypt**——否则会从耗时
    上泄漏"这条密码存在"。同一密码可能有多个条目（比如一条被停用、一条还启用
    着）：优先挑「启用且未过期」的命中；全部命中都不可用才回落第一个命中，
    让调用方报出准确的停用/过期原因。
    """
    global _KDF_SIZE_WARNED
    budget = max(len(entries), KDF_VERIFY_FLOOR)
    if len(entries) > KDF_SIZE_SOFT_CAP and not _KDF_SIZE_WARNED:
        _KDF_SIZE_WARNED = True
        sys.stderr.write(
            f"authd: 密码表已有 {len(entries)} 条 —— 每次登录要算 {len(entries)} 次 scrypt"
            f"（每条约 16~32MB 峰值 × 并发上限）。清掉不再用的条目可以直降登录耗时："
            "cms rm <id> --yes && cms push\n")
    hit_id, hit = None, None
    ok_id, ok_hit = None, None
    calls = 0
    for eid, e in entries.items():
        calls += 1
        try:
            with _SCRYPT_SEM:
                d = scrypt_with_params(pw, e["salt"], e["params"])
        except Exception:
            continue
        if hmac.compare_digest(d, e["hash"]):
            if hit is None:
                hit_id, hit = eid, e
            if ok_hit is None and e["enabled"] and (e["expires_ts"] == 0
                                                    or e["expires_ts"] >= now_ts()):
                ok_id, ok_hit = eid, e
    # 哑验证补齐到下限：小表的耗时不随条目数变化
    _dummy_salt = b"\x00" * 16
    while calls < budget:
        try:
            with _SCRYPT_SEM:
                hashlib.scrypt(b"\x00" * 32, salt=_dummy_salt, n=KDF_N, r=KDF_R,
                               p=KDF_P, dklen=KDF_DKLEN, maxmem=KDF_MAXMEM)
        except Exception:
            pass
        calls += 1
    if ok_hit is not None:
        return ok_id, ok_hit
    return hit_id, hit


def parse_ua(ua: str) -> dict[str, str]:
    """把 User-Agent 拆成 家族 / 浏览器+版本 / 系统+版本 / 设备型号。

    启发式，不是权威解析——够管理员回答「这个密码都是什么人在用」就行。
    已知局限：iPadOS 13+ 的 Safari 自称 Macintosh，会被认成 Mac；Chromium 系
    内核版本与外壳版本可能不一致（这里报的是外壳版本）。
    """
    u = (ua or "").strip()
    out = {"family": "-", "browser": "-", "os": "-", "device": "-"}
    if not u:
        return out

    for name, pat in UA_BROWSERS:
        m = re.search(pat, u)
        if m:
            out["family"] = name
            out["browser"] = f"{name} {m.group(1)}"
            break

    m = re.search(r"Windows NT (\d+\.\d+)", u)
    if m:
        out["os"] = _win_name(m.group(1))
    elif (m := re.search(r"(?:iPhone|iPad|iPod).*?OS (\d+[_\d]*)", u)):
        out["os"] = "iOS " + m.group(1).replace("_", ".")
    elif (m := re.search(r"Mac OS X (\d+[_\d]*)", u)):
        out["os"] = "macOS " + m.group(1).replace("_", ".")
    elif (m := re.search(r"Android (\d+(?:\.\d+)*)", u)):
        out["os"] = "Android " + m.group(1)
    elif "CrOS" in u:
        out["os"] = "ChromeOS"
    elif "Linux" in u:
        out["os"] = "Linux"

    if re.search(r"\biPhone\b", u):
        out["device"] = "iPhone"
    elif re.search(r"\biPad\b", u):
        out["device"] = "iPad"
    elif "Android" in u:
        m = re.search(r"Android[^;)]*;\s*([^;)]+?)(?:\s+Build[/)]|\))", u)
        model = (m.group(1).strip() if m else "").replace(";", "")
        # 常见机型码（如 SM-G991B / Pixel 7）保留，泛称（如 "K"）不保留
        out["device"] = f"Android {model}" if len(model) > 2 else "Android"
    elif "Macintosh" in u or "Mac OS X" in u:
        out["device"] = "Mac"
    elif "Windows" in u:
        out["device"] = "Windows PC"
    elif "Linux" in u:
        out["device"] = "Linux PC"
    return out


def ua_family(ua: str) -> str:
    return parse_ua(ua)["family"]


# JSON 本身会转义控制字符，但 usage.jsonl 常被 tail/cat/管理端直接展示；落盘前再
# 统一替换一次，避免 UA/label/IP 里的 ESC、NEL、DEL 等污染终端或日志查看器。
_LOG_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _log_text(value, limit: int) -> str:
    return _LOG_CTRL_RE.sub("?", str(value))[:limit]


class UsageLog:
    def __init__(self, state: Path, ip_key_hasher):
        self.path = state / "usage.jsonl"
        self._lock = threading.Lock()
        self._ip_hash = ip_key_hasher
        self._pass_seen: dict[tuple[str, str], float] = {}  # (ip_hash, UA) → 上次登记时刻

    def append(self, *, ok: bool, pwid: str | None, label: str, ip: str, ua: str,
               reason: str = "") -> None:
        clean_ua = _log_text(ua, UA_MAX)
        parsed = parse_ua(clean_ua)
        rec = {
            "ts": now_iso(), "event": "login", "ok": bool(ok),
            "pwid": _log_text(pwid, 32) if pwid else None,
            "label": _log_text(label, 64), "reason": _log_text(reason, 32),
            # 明文 IP：管理员要能回答「这条密码是谁在用、从哪来的」。
            # ip_hash 一并保留——旧记录只有它，且分享日志时可以只给哈希。
            "ip": _log_text(ip, 64),
            "ip_hash": self._ip_hash(ip)[:32],
            "ua": clean_ua,
            "ua_family": parsed["family"],
            "browser": parsed["browser"],
            "os": parsed["os"],
            "device": parsed["device"],
        }
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        with self._lock:
            try:
                if self.path.exists() and self.path.stat().st_size > USAGE_MAX_BYTES:
                    self.path.replace(self.path.with_name("usage.jsonl.1"))
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as f:
                    f.write(line)
            except OSError as e:
                log(f"写使用记录失败（不影响登录）：{e}")

    def append_gate_open(self, *, ip: str, ua: str) -> None:
        """闸门开放（require_password=false）时的放行也登记一条。

        为什么要去重：nginx auth_request 对页面和**每个资源**都打一次 /auth，
        一个访客能刷出几十条同质记录。按 (ip_hash, UA) 在窗口内只记一条；
        窗口内的重复请求跳过。宁可少记也不做「一个字都不记」——关闸后访问
        完全无记录，是 2026-10-29 用户点名要补的洞。
        """
        now = time.time()
        key = (self._ip_hash(ip)[:32], ua[:UA_MAX])
        with self._lock:
            seen = self._pass_seen
            if len(seen) > 4096:            # 太大才清一次，避免每请求全表扫描
                cutoff = now - GATE_OPEN_DEDUPE_S
                for k in [k for k, t in seen.items() if t < cutoff]:
                    del seen[k]
            last = seen.get(key)
            if last is not None and now - last < GATE_OPEN_DEDUPE_S:
                return
            seen[key] = now
        self.append(ok=True, pwid=None, label="", reason=R_GATE_OPEN, ip=ip, ua=ua)


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
class AuthError(Exception):
    pass


class BodyTimeout(AuthError):
    pass


_KEY_WARNED = False  # internal.key 缺失的一次性告警旗（L-2 fail-closed，防逐请求刷屏）
_HANDSHAKE_WARNED = False  # internal.key 握手失败的一次性告警旗（M1，同上防刷屏）


class Handler(BaseHTTPRequestHandler):
    server_version = "authd"        # 不回显 Python 版本（nginx 侧还会再 hide 一次）
    sys_version = ""
    protocol_version = "HTTP/1.1"
    # L-1（2026-11-25 第八轮）：每连接读超时——空闲连接 10s 后由框架关闭，不再
    # 无限占用线程（nginx 侧 proxy_read_timeout 5s 会先到，正常流量无感）。
    timeout = 10

    # —— 由 make_server() 注入 ——
    store: Store
    sessions: Sessions
    throttle: Throttle
    usage: UsageLog

    def log_message(self, fmt, *args):          # 默认会打到 stderr，太吵；只记异常
        pass

    # ---- 工具 ----
    def _real_ip_trusted(self) -> bool:
        """X-Real-IP 信任判定（2026-11-13 审计 [低]）。nginx 是唯一合法调用方，它发的头
        客户端伪造不进来（proxy_set_header 是**替换**不是追加）；直连回环的进程必须持
        内部握手头（X-CMS-Internal，deploy-web.sh 注入，与 state/internal.key 同值）。
        2026-11-23 审计 L-2 改判 fail-closed：internal.key 缺失时**不再**信任 X-Real-IP。
        旧口径 fail-open 是为「新 authd + 旧 nginx」过渡期护着节流桶；生产 key 已在位，
        缺 key 只出现在部署顺序被打乱的异常态——那时把所有请求按回环同桶处理并吭声，
        比静默信任本机任何进程伪造的 X-Real-IP（换节流桶/替人攒失败锁号）安全。"""
        state = getattr(self, "state_path", None)
        if state is None:
            return True
        key_file = Path(state) / "internal.key"
        if not key_file.exists():
            global _KEY_WARNED
            if not _KEY_WARNED:
                _KEY_WARNED = True
                sys.stderr.write(
                    "authd: internal.key 缺失——X-Real-IP 一律不信任（fail-closed，"
                    "全员共享回环节流桶）；检查部署顺序（先 deploy-gate.sh 再 deploy-web.sh）\n")
            return False
        key = self.headers.get("X-CMS-Internal") or ""
        if not key.isascii():
            return False
        try:
            expect = key_file.read_text(encoding="utf-8").strip()
        except OSError:
            return False
        ok = hmac.compare_digest(key.strip(), expect)
        if not ok:
            # M1（第九轮审计）：key 在位但握手不过——换机恢复场景 B（先 deploy 再
            # 解包旧备份）会把旧 key 盖回来，此后每个请求握手失败 → _client_ip 恒
            # 127.0.0.1 → 节流桶全局一个（任意匿名者连错 20 次锁全站）、usage 明文
            # IP 全变回环，而外面毫无日志。一次性吭声给恢复路径，不逐请求刷屏。
            global _HANDSHAKE_WARNED
            if not _HANDSHAKE_WARNED:
                _HANDSHAKE_WARNED = True
                sys.stderr.write(
                    "authd: internal.key 握手失败——X-Real-IP 不被信任（fail-closed）。"
                    "刚做过换机恢复的话八成是备份里的旧 key 盖掉了新 key："
                    "重跑 deploy-gate.sh 再 deploy-web.sh 让两侧同值\n")
        return ok

    def _client_ip(self) -> str:
        real = self.headers.get("X-Real-IP")
        if real and self._real_ip_trusted():
            return real.strip()[:64]
        return (self.client_address[0] if self.client_address else "?")[:64]

    def _cookie_https(self) -> bool:
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        return proto == "https"

    def _cookie_secure(self) -> bool:
        """浏览器在 https 上才肯带 Secure 的 cookie —— 但这里**条件**加，不是无条件。

        无条件加会当场打死所有明文通路：nginx 还在 127.0.0.1 上留了一个端口给自己人用，
        本地开发也是 http，浏览器不会在非 https 主机上存 Secure cookie，
        表现是「密码明明对却登不进去」，而且只有那几个入口会坏，最难查。
        判据用 X-Forwarded-Proto：它由 nginx 的 proxy_set_header **覆盖写入**
        （不是追加），客户端自己带的同名头进不来。
        2026-11-23 审计 L-3：proto 的信任与 X-Real-IP 同口径——过内部握手才认头。
        生产形态（internal.key 在位）里握手不过时 fail-closed 到 Secure：本机进程
        骗不出无 Secure 的会话 cookie；无 key 的开发/过渡形态维持按头判断
        （与旧口径一致，别把本地 http 开发打死）。cookie 名字仍严格按 scheme 分，
        本地 HTTP 始终使用旧名。"""
        state = getattr(self, "state_path", None)
        if state is not None and (Path(state) / "internal.key").exists() \
                and not self._real_ip_trusted():
            return True
        return self._cookie_https()

    def _cookie_name(self) -> str:
        return COOKIE_NAME_SECURE if self._cookie_secure() else COOKIE_NAME

    def _secure_suffix(self) -> str:
        return "; Secure" if self._cookie_secure() else ""

    def _send(self, code: int, body: bytes = b"", *, ctype: str | None = None,
              cookie: str | None = None, location: str | None = None,
              extra: list[tuple[str, str]] | None = None) -> None:
        self.send_response(code)
        if ctype:
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        if location:
            self.send_header("Location", location)
        for k, v in (extra or []):
            self.send_header(k, v)
        self.end_headers()
        if body and self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                # 客户端提前断开（例如用户点了别处 / 页面被导航走了）。
                # 这是正常现象，不该在 journal 里刷一坨堆栈。
                log("客户端在读回复前断开（正常，忽略）")

    def _read_body(self, timeout=None) -> bytes:
        try:
            n = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            raise AuthError("Content-Length 非法")
        if n < 0 or n > MAX_BODY:
            raise AuthError("请求体过大")
        if not n:
            return b""
        previous = self.connection.gettimeout()
        deadline = time.monotonic() + timeout if timeout is not None else None
        chunks = []
        remaining = n
        try:
            while remaining:
                if deadline is not None:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise BodyTimeout("请求体读取超时")
                    self.connection.settimeout(left)
                chunk = self.rfile.read(remaining)
                if not chunk:
                    raise AuthError("请求体不完整")
                chunks.append(chunk)
                remaining -= len(chunk)
            return b"".join(chunks)
        except (TimeoutError, socket.timeout):
            raise BodyTimeout("请求体读取超时")
        finally:
            if timeout is not None:
                self.connection.settimeout(previous)

    def _cookie_value(self) -> str:
        raw = self.headers.get("Cookie") or ""
        if len(raw) > 4096:                     # 超大 Cookie 直接忽略
            return ""
        want = self._cookie_name()
        # 两个名字都认（取值只读，下发/清除仍严格按 _cookie_name 单名）。
        # 名字错位的根因在 nginx 漏转发 X-Forwarded-Proto（2026-11-30 实锤回归：
        # 登录下发 __Host-cmsgate、验票按明文口径找旧名 → 全员 401→404），根修在
        # deploy-web.sh；这里做对称回退是保险——再漏一次头也只是降级，不挡人进门。
        # 浏览器不会在 http 上存 __Host- cookie，反向误认没有现实来源。
        other = ""
        for part in raw.split(";"):
            part = part.strip()
            for name in (COOKIE_NAME_SECURE, COOKIE_NAME):
                if part.startswith(name + "="):
                    value = part[len(name) + 1:]
                    if name == want:
                        return value
                    if not other:
                        other = value
        return other

    # ---- 路由 ----
    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/auth":
            return self._handle_auth()
        if path == "/entry":
            return self._handle_entry()
        if path == "/health":
            return self._handle_health()
        if path in ("/login", "/logout"):
            # 这两个端点只收 POST；显式 405 而不是 404，便于排错
            self.send_response(405)
            self.send_header("Allow", "POST")
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        return self._send(404, b'{"ok":false}')

    def do_HEAD(self):
        return self.do_GET()

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/login":
            return self._handle_login()
        if path == "/logout":
            return self._handle_logout()
        return self._send(405, b'{"ok":false}')

    def do_PUT(self):
        return self._send(405, b'{"ok":false}')

    do_DELETE = do_PATCH = do_PUT

    # ---- 各端点 ----
    def _handle_auth(self):
        self.config.reload()
        if not self.config.require_password():
            # 总闸门已关：所有人放行，不再看 cookie —— 但放行本身要登记
            self.usage.append_gate_open(ip=self._client_ip(),
                                        ua=self.headers.get("User-Agent", ""))
            return self._send(204)
        self.store.reload()
        pwid = self.sessions.verify(self._cookie_value(), self.store)
        if pwid:
            # 默认歌单（nginx 经 X-Original-URI 转发原路径）：完整拉取流程按 IP 计
            # ——manifest 花 1 次当日额度；音频本体不另行计数但必须在活动窗口内。
            # 服务器上根本没有清单（没配/已清空）时 manifest 不计数——探测空歌单
            # 不该烧额度（2026-11-13 ecee092 起沿用 music_counts 判定）。
            uri = _normalized_uri(self.headers.get("X-Original-URI", ""))
            if uri is None:
                # N1（第十轮审计）：归不出正常路径 = absolute-form 或畸形透传——
                # 拒绝而不是落回「放行不计费」的 /
                log(f"X-Original-URI 无法归一化，拒绝：ip={self._client_ip()} "
                    f"uri={self.headers.get('X-Original-URI', '')[:120]}")
                return self._send(401)
            if uri.startswith("/music-default/"):
                iph = self.sessions.ip_hash(self._client_ip())
                if uri.startswith("/music-default/manifest.json"):
                    if music_counts(getattr(self, "music_manifest", None)) \
                            and not self.music_flows.grant(iph):
                        log(f"歌单拉取超额：pwid={pwid} ip={self._client_ip()}")
                        return self._send(401)
                elif not self.music_flows.allow_audio(iph):
                    log(f"歌单音频越窗（该 IP 无活动流程）：pwid={pwid} ip={self._client_ip()}")
                    return self._send(401)
            return self._send(204)
        return self._send(401)

    def _handle_entry(self):
        """秘密登录入口的「已登录」分支：302 → /game。

        nginx 在同一 location 上先跑 auth_request，未登录的请求被 error_page
        送去公开的密码页，根本到不了这里；能到就说明会话有效。这里仍复查一次，
        是为了 nginx 配置万一被改松时最坏也只回 401，而不是把人直接放进游戏。
        """
        self.config.reload()
        if not self.config.require_password():
            return self._send(302, location="/game")
        self.store.reload()
        if self.sessions.verify(self._cookie_value(), self.store):
            return self._send(302, location="/game")
        return self._send(401)

    def _handle_health(self):
        # make_server 已拒绝非回环监听；这里再按实际 peer 兜一层，防止将来有人
        # 放宽 --listen 或反代到非回环地址时把密码表状态暴露出去。探活从 127.0.0.1
        # / ::1 直连，响应保持原样。
        try:
            loopback = ipaddress.ip_address(self.client_address[0]).is_loopback
        except (IndexError, TypeError, ValueError):
            loopback = False
        if not loopback:
            return self._send(404, b'{"ok":false}')
        self.store.reload()
        self.config.reload()
        require, admin, updated = self.config.snapshot()
        gen, entries = self.store.snapshot()
        t = now_ts()
        disabled = sum(1 for e in entries.values() if not e["enabled"])
        expired = sum(1 for e in entries.values()
                      if e["enabled"] and e["expires_ts"] and e["expires_ts"] < t)
        body = json.dumps({"ok": True, "gen": gen, "entries": len(entries),
                           "require_password": require,
                           "admin_set": admin is not None,
                           "gate_updated_at": updated,
                           "disabled": disabled, "expired": expired,
                           "table_too_large": len(entries) > MAX_STORE_ENTRIES}).encode()
        return self._send(200, body, ctype="application/json")

    def _handle_logout(self):
        # 只清浏览器 cookie 不够：cookie 被复制走（或浏览器「恢复标签页」时），
        # 那份签名仍然有效到 24h 后。登出必须同时在服务端吊销这些会话。
        raw = self.headers.get("Cookie") or ""
        values = []
        for part in raw.split(";"):
            name, sep, value = part.strip().partition("=")
            if sep and name in (COOKIE_NAME, COOKIE_NAME_SECURE) and value not in values:
                values.append(value)
        for value in values:
            self.sessions.revoke(value)
        secure = self._secure_suffix()
        names = (COOKIE_NAME, COOKIE_NAME_SECURE) if self._cookie_secure() else (COOKIE_NAME,)
        extra = [("Set-Cookie",
                   f"{name}=; Path=/; HttpOnly; SameSite=Lax{secure}; Max-Age=0")
                 for name in names[1:]]
        clear = f"{names[0]}=; Path=/; HttpOnly; SameSite=Lax{secure}; Max-Age=0"
        return self._send(204, cookie=clear, extra=extra)

    def _login_deny(self, is_fetch: bool, reason: str, retry: int = 0):
        """按原因分别响应。

        节流必须是 429 而非 401：否则用户输对密码却看到「密码不正确」，
        会以为自己记错了（这个坑踩过一次）。
        对外原因收敛：disabled/expired 是密码状态（存在性信息），只进
        usage.jsonl，不回给客户端——fetch 分支的 JSON 和无 JS 的内联页
        都按 bad_password 显示（2026-11-16 审计遗留项收敛）。
        """
        shown = reason if reason in (R_BAD_PW, R_THROTTLED) else R_BAD_PW
        extra = [("Retry-After", str(min(max(retry, 1), 900)))] if retry else None
        if is_fetch:
            body = json.dumps({"ok": False, "reason": shown}).encode()
            return self._send(429 if retry else 401, body,
                              ctype="application/json", extra=extra)
        # 无 JS 的原生表单提交：直接把话写在这一响应的正文里。
        return self._send(429 if retry else 401,
                          nojs_page(reason_sentence(shown, retry)),
                          ctype="text/html; charset=utf-8", extra=extra)

    def _login_busy(self):
        ip = self._client_ip()
        ua = self.headers.get("User-Agent", "")
        is_fetch = (self.headers.get("X-CMSGATE") or "") == "1"
        self.usage.append(ok=False, pwid=None, label="", reason=R_THROTTLED,
                          ip=ip, ua=ua)
        log(f"登录在飞数已达上限 {_LOGIN_INFLIGHT_MAX}，直接 429："
            f"ip_hash={self.sessions.ip_hash(ip)[:8]}")
        return self._login_deny(is_fetch, R_THROTTLED, retry=1)

    def _login_unavailable(self, is_fetch: bool, entries: int):
        ip = self._client_ip()
        self.usage.append(ok=False, pwid=None, label="", reason=R_TABLE_TOO_LARGE,
                          ip=ip, ua=self.headers.get("User-Agent", ""))
        if is_fetch:
            return self._send(503, json.dumps({"ok": False, "reason": R_TABLE_TOO_LARGE}).encode(),
                              ctype="application/json")
        return self._send(503, nojs_page(reason_sentence(R_TABLE_TOO_LARGE, 0)),
                          ctype="text/html; charset=utf-8")

    def _handle_login(self):
        # 登录硬闸：最多 8 个 /login 请求同时在飞，超限立即 429。scrypt 闸另限 2，
        # 因此登录排队最多占 8 个共享连接槽，不会把 64 个槽全耗在密码计算上。
        # /__auth 只做 HMAC 校验，绝不进这道闸。
        if not _LOGIN_INFLIGHT.acquire(blocking=False):
            return self._login_busy()
        try:
            return self._handle_login_inflight()
        finally:
            _LOGIN_INFLIGHT.release()

    def _handle_login_inflight(self):
        is_fetch = (self.headers.get("X-CMSGATE") or "") == "1"
        ip = self._client_ip()
        ua = self.headers.get("User-Agent", "")

        try:
            body = self._read_body(timeout=LOGIN_BODY_TIMEOUT)
        except BodyTimeout:
            self.close_connection = True
            return self._send(408, b'{"ok":false}')
        except AuthError:
            return self._send(413, b'{"ok":false}')

        self.throttle.maybe_sweep()
        # 锁定期仍放行一次口令校验：正确则 ok() 立即清锁；错误则 fail() 按原策略
        # 刷新锁。并发请求只有一个能拿到 probe 名额，避免锁内重复做 KDF。
        wait, locked_probe = self.throttle.check_probe(ip)
        if wait > 0 and not locked_probe:
            log(f"登录被节流：ip_hash={self.sessions.ip_hash(ip)[:8]} 还需 {wait}s")
            self.usage.append(ok=False, pwid=None, label="", reason=R_THROTTLED,
                              ip=ip, ua=ua)
            return self._login_deny(is_fetch, R_THROTTLED, retry=wait)
        if locked_probe:
            log(f"锁定期单次口令校验：ip_hash={self.sessions.ip_hash(ip)[:8]}")

        try:
            form = urllib.parse.parse_qs(body.decode("utf-8", "strict"), strict_parsing=False,
                                         max_num_fields=8)
        except Exception:
            self.usage.append(ok=False, pwid=None, label="", reason=R_BAD_PW, ip=ip, ua=ua)
            _note_login_fail(ip, self.throttle, locked_probe=locked_probe)
            return self._login_deny(is_fetch, R_BAD_PW)
        pw = (form.get("pw") or [""])[0]
        if not isinstance(pw, str) or not (1 <= len(pw) <= MAX_PW_LEN):
            self.usage.append(ok=False, pwid=None, label="", reason=R_BAD_PW, ip=ip, ua=ua)
            _note_login_fail(ip, self.throttle, locked_probe=locked_probe)
            return self._login_deny(is_fetch, R_BAD_PW)

        # 失败退避当全局时钟查（命中直接 429），不再在请求线程里 sleep。锁内这
        # 一次校验必须跳过退避，否则正确口令也进不了 KDF，锁就永远解不开。
        if not locked_probe:
            with _LOGIN_BACKOFF_LOCK:
                until = _LOGIN_BACKOFF.get(ip, 0.0)
                if until > time.time():
                    retry = int(until - time.time()) + 1
                else:
                    if until:
                        _LOGIN_BACKOFF.pop(ip, None)
                    retry = 0
            if retry > 0:
                self.usage.append(ok=False, pwid=None, label="", reason=R_THROTTLED,
                                  ip=ip, ua=ua)
                return self._login_deny(is_fetch, R_THROTTLED, retry=retry)

        # 先取密码表快照，按本轮实际 KDF 次数扣全局预算；表越大越贵，避免
        # 多出口低速率请求把 scrypt 队列和共享连接槽同时打满。
        self.store.reload()
        gen, entries = self.store.snapshot()
        kdf_calls = max(len(entries), KDF_VERIFY_FLOOR)
        kdf_cost = (kdf_calls + 5) // 6
        if kdf_cost > _LOGIN_KDF_BUDGET.burst:
            if locked_probe:
                self.throttle.cancel_probe(ip)
            return self._login_unavailable(is_fetch, len(entries))
        budget_retry = _LOGIN_KDF_BUDGET.take(kdf_cost)
        if budget_retry:
            if locked_probe:
                self.throttle.cancel_probe(ip)
            self.usage.append(ok=False, pwid=None, label="", reason=R_THROTTLED, ip=ip, ua=ua)
            log(f"登录 KDF 全局预算耗尽，直接 429：entries={len(entries)} "
                f"ip_hash={self.sessions.ip_hash(ip)[:8]}")
            return self._login_deny(is_fetch, R_THROTTLED, retry=budget_retry)

        # scrypt 段进全局闸（最多 2 个在算，排队 ≤0.2s，超时 429）。
        got = _LOGIN_GATE.acquire(timeout=_LOGIN_SCRYPT_TIMEOUT_S)
        if not got:
            if locked_probe:
                self.throttle.cancel_probe(ip)
            self.usage.append(ok=False, pwid=None, label="", reason=R_THROTTLED, ip=ip, ua=ua)
            log(f"登录排队超时，直接 429：ip_hash={self.sessions.ip_hash(ip)[:8]}")
            return self._login_deny(is_fetch, R_THROTTLED, retry=2)
        try:
            # 选条目（整表 scrypt + 优先可用条目，见 pick_pw_entry 的注释）
            hit_id, hit = pick_pw_entry(entries, pw)
        finally:
            _LOGIN_GATE.release()

        reason = ""
        if hit is not None:
            if not hit["enabled"]:
                reason = R_DISABLED
            elif hit["expires_ts"] and hit["expires_ts"] < now_ts():
                reason = R_EXPIRED

        if hit is None or reason:
            self.usage.append(ok=False, pwid=hit_id, label=(hit["label"] if hit else ""),
                              reason=(reason or R_BAD_PW), ip=ip, ua=ua)
            _note_login_fail(ip, self.throttle, locked_probe=locked_probe)
            log(f"登录失败（{reason or R_BAD_PW}）：id={hit_id or '-'} "
                f"ip={ip} ip_hash={self.sessions.ip_hash(ip)[:8]}")
            return self._login_deny(is_fetch, reason or R_BAD_PW)

        self.throttle.ok(ip)
        # Secure 按 scheme 条件加（判据见 _secure_suffix），且**下发与清除用同一条**：
        # 浏览器只允许 secure 请求覆盖/删除一个 Secure cookie，属性对不上就是白登出；
        # 反过来在明文请求里发 Secure 会被整条丢弃，隧道那边的登出会静默失效。
        cookie = (f"{self._cookie_name()}={self.sessions.issue(hit_id, hit['rev'], gen)}; "
                  f"Path=/; HttpOnly; SameSite=Lax{self._secure_suffix()}")  # 不设 Max-Age → 会话 cookie
        self.usage.append(ok=True, pwid=hit_id, label=hit.get("label", ""),
                          reason="", ip=ip, ua=ua)
        log(f"登录成功：id={hit_id} ip={ip} ip_hash={self.sessions.ip_hash(ip)[:8]}")
        if is_fetch:
            return self._send(204, cookie=cookie)
        # 无 JS 的表单提交走这条 303。落点必须是 /game 而非 /：
        # 学习站模式下 / 会 302 去 /learn/，刚登录的人会被弹去学习站。
        return self._send(303, cookie=cookie, location="/game")


# --------------------------------------------------------------------------
class _BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """L-1（2026-11-25 第八轮）：并发连接上限。本机低权账户若开 N 条空闲连接
    可把 ThreadingHTTPServer 的每连接一线程耗到进程级资源枯竭 → /__auth 全超时
    → nginx error_page 映射成整站 404。daemon_threads=True 时 ThreadingMixIn
    不维护线程账本，自己数。
    M2（第九轮审计）：旧口径超限静默关连接 + 注释称「nginx 会重试」——不成立
    （裸 proxy_pass 无 upstream 组，连接被关 = 502 → error_page → 整站 404 谎报
    「文件不存在」）；且超限时裸 proxy_pass 会 502。改为回真实 503 + Retry-After
    （nginx 透传成 5xx，至少不说谎）。

    G4（第十轮审计）：上限曾按内存定 16——但 nginx→authd 无 upstream keepalive，
    在飞连接数 ≈ 在飞请求数，首屏只要 13 个并行请求（deploy-web.sh 自家注释），
    两个访客就能把闸门顶到 503、auth_request 失败 = 用户侧 500。「连接数」和
    「scrypt 内存」是两个不相关的量：连接闸回归 64 只管连接，内存面交给
    pick_pw_entry 里的 _SCRYPT_SEM（同时最多 4 次普通 scrypt 在飞 = 128MB 峰值）。

    11-27 实测定案补充：突发 72 连接下内核 listen backlog（socketserver 默认
    request_queue_size=5）比 Python 层的 503 闸先溢出——超额连接收到的是 RST
    而非设计好的 503+Retry-After。提到 128 让 accept 队列先兜住突发，503 闸
    真正可达（实测 72 突发 → 64×401/204 + 8×503）。"""
    MAX_ACTIVE = 64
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
            # 线程启动失败时不会进入 process_request_thread，必须在这里归还名额。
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


# 2026-11-27 审计 P2-1：登录路径全局闸。scrypt 同时最多 2 个在算，其余最多排队 0.2s。
# ★ /login 另有 8 个在飞硬闸，超限立即 429；排队不得占满共享连接槽。
# ★ 只圈 /login 的 scrypt 段——/__auth 是 HMAC 校验，绝不进这道闸（否则两个访客
#   就能把闸门占满，退回「全站 503」的老病）。
# ★★ 这些名字必须在模块级：上次收口时插进了类体，把下面四个类成员一并吞进了
#   函数体（backlog=128 与 503 闸同时静默失效，套件的弱文本断言没拦住）。
_LOGIN_INFLIGHT_MAX = 8
LOGIN_BODY_TIMEOUT = 2.0
_LOGIN_INFLIGHT = threading.BoundedSemaphore(_LOGIN_INFLIGHT_MAX)
_LOGIN_SCRYPT_TIMEOUT_S = 0.2
_LOGIN_GATE = threading.BoundedSemaphore(2)
# 第14轮 S-03：按本轮实际 scrypt 次数计费的全局预算。每 6 次 KDF 记 1 个配额，
# 4 配额/秒、突发 8；密码表越大，单次登录消耗越多，避免多出口低速率把队列打满。
_LOGIN_KDF_BUDGET = KdfBudget(rate=4.0, burst=8.0)
_LOGIN_BACKOFF: dict[str, float] = {}   # ip -> 下一可试时刻（time.time()）
_LOGIN_BACKOFF_LOCK = threading.Lock()
_LOGIN_BACKOFF_MAX_ENTRIES = 4096


def _sweep_login_backoff(now: float | None = None) -> None:
    """按 maybe_sweep 的节奏清理过期退避，避免只能等同 IP 再次登录才回收。"""
    now = time.time() if now is None else now
    with _LOGIN_BACKOFF_LOCK:
        stale = [ip for ip, until in _LOGIN_BACKOFF.items() if until <= now]
        for ip in stale:
            _LOGIN_BACKOFF.pop(ip, None)


def _note_login_fail(ip: str, throttle, *, locked_probe: bool = False) -> None:
    """失败计数照记；退避写进全局时钟（不占请求线程、不 sleep）。"""
    try:
        wait = throttle.fail(ip, locked_probe=locked_probe)
    except Exception:
        wait = 1.0
    if wait and wait > 0:
        with _LOGIN_BACKOFF_LOCK:
            if len(_LOGIN_BACKOFF) >= _LOGIN_BACKOFF_MAX_ENTRIES and ip not in _LOGIN_BACKOFF:
                # 极端来源轰炸下优先保留当前来源，旧退避会由 maybe_sweep 回收。
                oldest = min(_LOGIN_BACKOFF, key=_LOGIN_BACKOFF.get)
                _LOGIN_BACKOFF.pop(oldest, None)
            _LOGIN_BACKOFF[ip] = time.time() + min(float(wait), 8.0)


def make_server(listen: str, state: Path, ttl: int,
                music_manifest: Path | None = None) -> ThreadingHTTPServer:
    host, _, port = listen.rpartition(":")
    if not host or not port.isdigit():
        die(f"--listen 格式应为 host:port，收到 {listen!r}")
    if host not in ("127.0.0.1", "localhost", "::1"):
        die(f"拒绝监听非回环地址 {host!r}——本服务只能被 nginx 从本机调用")

    state.mkdir(parents=True, exist_ok=True)
    os.chmod(state, 0o700)

    store = Store(state)
    if store.last_error:
        log(f"注意：{store.last_error}")

    Handler.store = store
    Handler.config = GateConfig(state)
    if Handler.config.last_error:
        log(f"注意：{Handler.config.last_error}")
    Handler.sessions = Sessions(state, ttl)
    Handler.throttle = Throttle()
    Handler.usage = UsageLog(state, Handler.sessions.ip_hash)
    Handler.music_manifest = music_manifest
    Handler.music_flows = MusicFlows(state)
    Handler.state_path = state

    srv = _BoundedThreadingHTTPServer((host, int(port)), Handler)
    srv.daemon_threads = True
    srv.store = store
    require, admin, _ = Handler.config.snapshot()
    log(f"已启动：{host}:{port}  数据目录={state}  "
        f"会话上限={'不设上限' if ttl <= 0 else f'{ttl}s'}  "
        f"有效密码 {store.count()} 条  需要密码={require}  "
        f"管理口令={'已设置' if admin else '未设置'}")
    return srv


def run_selftest(state: Path) -> None:
    ok = True

    def chk(cond: bool, what: str) -> None:
        nonlocal ok
        print(("  ✓ " if cond else "  ✗ ") + what)
        ok = ok and cond

    print("密码派生（跨端向量与兼容参数）")
    d = scrypt_with_params(VECTOR_PW, VECTOR_SALT, LEGACY_KDF_PARAMS)
    chk(d.hex() == VECTOR_HASH_HEX, "旧 n=2^14 向量与 gate_manager.py 一致")
    d = scrypt_with_params(VECTOR_PW, VECTOR_SALT, KDF_PARAMS)
    chk(d.hex() == VECTOR_NEW_HASH_HEX, "新 n=2^15 向量与 gate_manager.py 一致")
    d = scrypt_with_params(VECTOR_PW, VECTOR_SALT, ADMIN_KDF_PARAMS)
    chk(d.hex() == VECTOR_ADMIN_HASH_HEX, "管理 n=2^16 向量与 gate_manager.py 一致")
    chk(normalize_kdf_params(LEGACY_KDF_PARAMS)["n"] == 16384
        and normalize_kdf_params({**KDF_PARAMS, "n": 65536},
                                 allowed_ns=(65536,))["n"] == 65536,
        "旧/新/管理参数白名单各自可用")
    for bad in ({**KDF_PARAMS, "n": 1 << 20}, {**KDF_PARAMS, "n": True},
                {**KDF_PARAMS, "r": 9}):
        try:
            normalize_kdf_params(bad, allowed_ns=(KDF_N, LEGACY_KDF_N, ADMIN_KDF_N))
            rejected = False
        except ValueError:
            rejected = True
        chk(rejected, "未知/超高/类型伪造的 KDF 参数被拒")

    print("salt/hash 编码（与工具一致：urlsafe base64 无填充）")
    for raw in (bytes(range(16)), bytes([0xfb, 0xef, 0xbe]), b"\x00\xff\xfe\xfd" * 8):
        enc = b64u_encode(raw)
        chk("+" not in enc and "/" not in enc and "=" not in enc,
            f"编码不含 + / = ：{enc[:24]}")
        chk(b64u_decode(enc) == raw, f"往返一致（{len(raw)} 字节）")
    chk(b64u_decode(b64u_encode(b"a")) == b"a", "长度非 3 倍数也可往返")

    print("会话签名")
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        st = Path(td)
        os.chmod(st, 0o700)
        sess = Sessions(st, 3600)
        store = Store(st)
        c = sess.issue("abc123", 1, 0)
        chk(bool(c) and c.count(".") == 1, "cookie 可签发")
        parts = c.split(".")
        chk(len(parts) == 2, "cookie 形如 payload.sig")
        tampered = parts[0] + "." + parts[1][:-1] + ("A" if parts[1][-1] != "A" else "B")
        chk(sess.verify(tampered, store) is None, "篡改签名被拒")
        chk(sess.verify("", store) is None, "空 cookie 被拒")
        chk(sess.verify("a.b.c", store) is None, "多余分段的 cookie 被拒")
        chk(len(sess.ip_hash("1.2.3.4")) == 64, "IP 假名化输出 64 位十六进制")
        chk(sess.ip_hash("1.2.3.4") != "1.2.3.4", "IP 不以明文形式出现")

        print("默认歌单拉取流程闸（每 IP 每天 5 次，活动窗口 6h 随音频请求续期）")
        mf = MusicFlows(st)
        ipA, ipB = "a" * 64, "b" * 64
        chk(all(mf.grant(ipA, today="2026-11-13", now=1000 + i) for i in range(5)),
            "第 1..5 次流程放行")
        chk(not mf.grant(ipA, today="2026-11-13"), "第 6 次被拒（当日额度满）")
        chk(mf.allow_audio(ipA, today="2026-11-13", now=1100), "窗口内音频放行（不另行计数）")
        chk(not mf.allow_audio(ipB, today="2026-11-13", now=1101),
            "别的 IP 没流程 → 音频拒（不能蹭窗口）")
        chk(mf.allow_audio(ipA, today="2026-11-13", now=1090),
            "音频请求续期活动窗口（慢速下载 616MB 不被中途掐断）")
        chk(not mf.allow_audio(ipA, today="2026-11-13", now=1090 + MUSIC_FLOW_WINDOW + 1),
            "超 6h 窗口音频拒（须重新 grant 再花一次额度）")
        mf2 = MusicFlows(st)                   # 重启：从 musicflow.json 恢复
        chk(not mf2.grant(ipA, today="2026-11-13"), "重启后当日额度仍在")
        chk(mf2.grant(ipA, today="2026-11-14", now=90000), "日期翻转后额度重置")
        (st / "musicflow.json").write_text("{bad json", encoding="utf-8")
        mf3 = MusicFlows(st)
        chk(mf3.grant(ipA, today="2026-11-13", now=1), "计数文件损坏当空表（不锁死玩家）")

        print("空歌单探测不计数（manifest 缺席 → 不烧当日额度）")
        chk(music_counts(None), "authd 不知道清单路径（旧 unit 没传参）= 照旧计数")
        miss = st / "music-default" / "manifest.json"
        chk(not music_counts(miss), "清单文件不存在 = 不计数")
        miss.parent.mkdir(parents=True, exist_ok=True)
        miss.write_text('{"tracks":[]}', encoding="utf-8")
        chk(music_counts(miss), "清单文件存在 = 计数（真清单才烧额度）")

        print("X-Real-IP 内部握手（伪造头绕不过节流）")
        import types as _t

        def fake(headers, st):
            return Handler._real_ip_trusted(
                _t.SimpleNamespace(headers=headers, state_path=st))

        kd = st / "internal-test"
        kd.mkdir(parents=True, exist_ok=True)
        kd.joinpath("internal.key").write_text("a" * 64, encoding="utf-8")
        chk(fake({}, kd) is False, "密钥文件在、没带头（非 nginx 调用方）= 不信任")
        chk(fake({"X-CMS-Internal": "wrong"}, kd) is False, "带头但对不上 = 不信任")
        chk(fake({"X-CMS-Internal": "a" * 64}, kd), "带头且同值 = 信任")
        chk(fake({"X-CMS-Internal": "b"}, kd) is False, "带错值 = 不信任")
        chk(fake({"X-CMS-Internal": "\uffff"}, kd) is False, "非 ASCII 头 = 不信任（compare_digest 会炸）")
        kd.joinpath("internal.key").unlink()
        kd.rmdir()
        chk(fake({"X-CMS-Internal": "a" * 64}, kd) is False,
            "密钥文件不存在 = 不信任（2026-11-23 审计 L-2 改 fail-closed）")

        print("会话 cookie 名对称回退（握手可信但缺 X-Forwarded-Proto 的生产回归形态）")
        kd2 = st / "internal-test2"
        kd2.mkdir(parents=True, exist_ok=True)
        kd2.joinpath("internal.key").write_text("a" * 64, encoding="utf-8")

        def cookie_val(headers):
            h = Handler.__new__(Handler)      # 不走 __init__（不需要 socket 侧状态）
            h.headers = dict(headers)
            h.state_path = kd2
            return h._cookie_value()

        ih = {"X-CMS-Internal": "a" * 64}
        chk(cookie_val({**ih, "Cookie": "__Host-cmsgate=host.xyz"}) == "host.xyz",
            "验票侧缺 proto（想找旧名）却只带 __Host- 名 = 对称回退认下（2026-11-30 回归）")
        chk(cookie_val({**ih, "Cookie": "cmsgate=legacy.abc"}) == "legacy.abc",
            "验票侧缺 proto、带旧名 = 直取本名")
        chk(cookie_val({**ih, "Cookie": "cmsgate=a; __Host-cmsgate=b"}) == "a",
            "两名并存 = 优先本名（want 优先于回退）")
        chk(cookie_val({**ih, "Cookie": "__Host-cmsgate=b; cmsgate=a"}) == "a",
            "顺序颠倒结果一致")
        chk(cookie_val({**ih}) == "", "无 Cookie 头 = 空值（照旧 401）")

    print("防爆破节流")
    th = Throttle()
    chk(th.check("9.9.9.9") == 0, "初始放行")
    for _ in range(THROTTLE_SOFT):
        th.fail("9.9.9.9")
    chk(th.check("9.9.9.9") > 0, f"连败 {THROTTLE_SOFT} 次后进入锁定")
    th.ok("9.9.9.9")
    chk(th.check("9.9.9.9") == 0, "成功登录后清零")
    global now_ts
    old_now_ts = now_ts
    clock = [2_000_000]
    try:
        now_ts = lambda: clock[0]
        th2 = Throttle()
        for _ in range(THROTTLE_HARD):
            th2.fail("window")
        chk(th2.check("window") == THROTTLE_HARD_LOCK, "硬锁仍为原有 300 秒")
        chk(th2.check_probe("window") == (THROTTLE_HARD_LOCK, True)
            and th2.check_probe("window") == (THROTTLE_HARD_LOCK, False),
            "锁内单次 KDF 探针未被削弱")
        th2.fail("window", locked_probe=True)
        chk(th2.check_probe("window")[1] is False, "锁内失败后仍保留探针消耗")
        clock[0] += THROTTLE_WINDOW + 1
        chk(th2.check("window") == 0 and "window" not in th2._state,
            "失败滑出 1 小时窗口后旧硬锁不再永久有效")
        chk(th2.fail("window") == THROTTLE_FAIL_SLEEP,
            "过期失败不累计，新失败从软阈值以下重新开始")
        th3 = Throttle()
        for _ in range(THROTTLE_SOFT - 1):
            th3.fail("partial")
        clock[0] += THROTTLE_WINDOW - 1
        th3.fail("partial")
        chk(th3.check("partial") > 0, "窗口内失败仍正常触发软锁")
        clock[0] += THROTTLE_SOFT_LOCK + 1
        chk(th3.check("partial") == 0 and len(th3._state["partial"]["fails"]) == 1,
            "仅窗口外记录被淘汰，窗口内记录保留")
    finally:
        now_ts = old_now_ts

    print("登录 KDF 全局预算")
    kb = KdfBudget(rate=1.0, burst=2.0)
    chk(kb.take(2, now=1000) == 0, "突发额度内放行")
    chk(kb.take(1, now=1000) == 1, "额度耗尽返回等待秒数")
    chk(kb.take(1, now=1001) == 0, "按速率回补后可继续")
    kb_high = KdfBudget(rate=1.0, burst=2.0)
    chk(kb_high.take(3, now=1002) == 3, "成本超过突发额度直接拒绝，不累积不可兑现的欠账")
    chk(kb_high.take(3, now=1010) == 3, "等待不会让超限成本变得可执行")
    chk(kb_high.take(2, now=1010) == 0, "超限请求不扣正常请求的额度")
    chk(kb_high.take(0, now=1010) == 0 and kb_high.take(-1, now=1010) == 0,
        "零成本与负成本不扣额度")
    chk((MAX_STORE_ENTRIES + 5) // 6 <= _LOGIN_KDF_BUDGET.burst,
        "密码表上限对应的 KDF 成本可执行")
    chk((MAX_STORE_ENTRIES + 1 + 5) // 6 > _LOGIN_KDF_BUDGET.burst,
        "超上限密码表进入明确的 503 分支而不是永久 429")

    print("UA 解析（浏览器 / 系统 / 设备）")
    p = parse_ua("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                 "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0")
    chk(p["browser"] == "Edge 131.0.0.0", "外壳优先：带 Chrome 标记的 Edge 仍认成 Edge")
    chk(p["os"] == "macOS 10.15.7", "macOS 版本")
    chk(p["device"] == "Mac", "设备 Mac")
    p = parse_ua("Mozilla/5.0 (iPhone; CPU iPhone OS 17_1 like Mac OS X) AppleWebKit/605.1.15 "
                 "(KHTML, like Gecko) Version/17.1 Mobile/15E148 Safari/604.1")
    chk(p["os"] == "iOS 17.1" and p["device"] == "iPhone", "iPhone / iOS 版本")
    chk(p["browser"] == "Safari 17.1", "Safari 版本取自 Version/")
    p = parse_ua("Mozilla/5.0 (Linux; Android 13; SM-G991B Build/TP1A.220624.014) "
                 "AppleWebKit/537.36 Chrome/120.0.6099.144 Mobile Safari/537.36")
    chk(p["os"] == "Android 13" and p["device"] == "Android SM-G991B", "Android 版本与机型")
    chk(parse_ua("Mozilla/5.0 (Windows NT 10.0; Win64; x64)")["os"] == "Windows 10/11",
        "Windows NT 10.0 → 10/11")
    chk(parse_ua("curl/8.4.0")["family"] == "curl", "curl 识别")
    chk(parse_ua("") == {"family": "-", "browser": "-", "os": "-", "device": "-"},
        "空 UA 各项均为 -")

    print("闸门总开关（gateconfig.json）")
    with tempfile.TemporaryDirectory() as td:
        st = Path(td)
        os.chmod(st, 0o700)
        cfg = GateConfig(st)
        chk(cfg.require_password() is True, "没有配置文件 → 需要密码（fail closed）")
        good = {"version": GATE_VERSION, "require_password": False, "updated_at": now_iso(),
                "admin": {"kdf": KDF_NAME, "n": KDF_N, "r": KDF_R, "p": KDF_P,
                          "dklen": KDF_DKLEN, "salt_bytes": KDF_SALT_BYTES,
                          "salt": b64u_encode(b"x" * KDF_SALT_BYTES),
                          "hash": b64u_encode(b"y" * KDF_DKLEN)}}
        (st / GATE_CONFIG_NAME).write_text(json.dumps(good), encoding="utf-8")
        chk(cfg.reload() is True and cfg.require_password() is False,
            "热重载读到 require_password=false")
        chk(cfg.snapshot()[1] is not None, "管理口令哈希可解析")
        for ap in (LEGACY_KDF_PARAMS, ADMIN_KDF_PARAMS):
            good["admin"].update(ap)
            (st / GATE_CONFIG_NAME).write_text(json.dumps(good), encoding="utf-8")
            chk(cfg.reload() is True and cfg.snapshot()[1]["params"]["n"] == ap["n"],
                f"旧/新管理块参数 n={ap['n']} 可加载")
        for bad in ({"version": 99},
                    {"version": GATE_VERSION, "require_password": "yes"},
                    {"version": GATE_VERSION, "require_password": True, "admin": {"kdf": "md5"}},
                    {"version": GATE_VERSION, "require_password": True,
                     "admin": {"kdf": KDF_NAME, "n": KDF_N, "r": KDF_R, "p": KDF_P,
                               "dklen": KDF_DKLEN, "salt_bytes": KDF_SALT_BYTES,
                               "salt": "AA==", "hash": b64u_encode(b"y" * KDF_DKLEN)}}):
            (st / GATE_CONFIG_NAME).write_text(json.dumps(bad), encoding="utf-8")
            cfg.reload()
            chk(cfg.require_password() is True, f"畸形配置被拒并回落：{str(bad)[:38]}…")

    print("密码表新旧参数兼容（不重写、不锁死旧表）")
    with tempfile.TemporaryDirectory() as td:
        st = Path(td)
        os.chmod(st, 0o700)
        store = Store(st)
        def _cred(eid: str, pw: str, params: dict) -> dict:
            salt = bytes(range(16))
            return {"id": eid, "params": dict(params),
                    "salt": b64u_encode(salt),
                    "hash": b64u_encode(scrypt_with_params(pw, salt, params)),
                    "rev": 1, "enabled": True, "expires_at": None}
        legacy = _cred("legacy", "legacy-password", LEGACY_KDF_PARAMS)
        legacy.pop("params")             # 真正的旧条目没有覆盖参数，继承表顶层的旧参数
        raw = {"version": STORE_VERSION, "gen": 7, "params": dict(LEGACY_KDF_PARAMS),
               "entries": [legacy, _cred("new", "new-password", KDF_PARAMS)]}
        (st / "passwords.json").write_text(json.dumps(raw), encoding="utf-8")
        chk(store.reload(force=True) and store.count() == 2,
            "旧顶层参数 + 旧条目 + 新参数条目可共存加载")
        gen, entries = store.snapshot()
        chk(gen == 7 and entries["legacy"]["params"]["n"] == 16384
            and entries["new"]["params"]["n"] == 32768,
            "快照保留每个条目实际 KDF 参数与 gen")
        chk(pick_pw_entry(entries, "legacy-password")[0] == "legacy"
            and pick_pw_entry(entries, "new-password")[0] == "new",
            "登录按存储参数分别验证旧哈希与新哈希")
        chk(json.loads((st / "passwords.json").read_text())["params"]["n"] == 16384,
            "authd 只读兼容，不擅自改写本地权威密码表")

    print("条目的禁用 / 有效期")
    with tempfile.TemporaryDirectory() as td:
        st = Path(td)
        os.chmod(st, 0o700)
        store = Store(st)
        raw = {"version": STORE_VERSION, "gen": 1,
               "params": {"kdf": KDF_NAME, "n": KDF_N, "r": KDF_R, "p": KDF_P,
                          "dklen": KDF_DKLEN, "salt_bytes": KDF_SALT_BYTES},
               "entries": [{"id": "k1", "salt": b64u_encode(b"s" * KDF_SALT_BYTES),
                            "hash": b64u_encode(b"h" * KDF_DKLEN), "rev": 1,
                            "enabled": False, "expires_at": "2020-01-01T00:00:00Z"}]}
        (st / "passwords.json").write_text(json.dumps(raw), encoding="utf-8")
        chk(store.reload(force=True) and store.count() == 1, "带 enabled / expires_at 的表可加载")
        _, entries = store.snapshot()
        chk(entries["k1"]["enabled"] is False, "enabled=false 被解析")
        chk(entries["k1"]["expires_ts"] > 0, "expires_at 转成了时间戳")
        sess = Sessions(st, 3600)
        chk(sess.verify(sess.issue("k1", 1, 1), store) is None, "被禁用的密码签不出有效会话")
        raw["entries"][0]["enabled"] = True
        (st / "passwords.json").write_text(json.dumps(raw), encoding="utf-8")
        store.reload(force=True)
        chk(sess.verify(sess.issue("k1", 1, 1), store) is None, "已过期的密码签不出有效会话")
        raw["entries"][0]["expires_at"] = "2099-01-01T00:00:00Z"
        (st / "passwords.json").write_text(json.dumps(raw), encoding="utf-8")
        store.reload(force=True)
        chk(sess.verify(sess.issue("k1", 1, 1), store) == "k1", "未过期的密码正常放行")

    print("同一密码多条目：优先命中可用条目")
    with tempfile.TemporaryDirectory() as td:
        st = Path(td)
        os.chmod(st, 0o700)
        pw = "同一个密码"
        def _mk(eid: str, *, enabled: bool, expires_at: str | None) -> dict:
            salt = secrets.token_bytes(KDF_SALT_BYTES)
            d = scrypt_with_params(pw, salt, KDF_PARAMS)
            return {"id": eid, "salt": b64u_encode(salt), "hash": b64u_encode(d),
                    "params": dict(KDF_PARAMS), "rev": 1,
                    "enabled": enabled, "expires_at": expires_at}
        # 故意把「停用的」排在字典最前：老实现按第一个命中定结果，会把人挡在门外
        entries = {
            "a_disabled": _mk("a_disabled", enabled=False, expires_at=None),
            "b_expired": _mk("b_expired", enabled=True, expires_at="2020-01-01T00:00:00Z"),
            "c_ok": _mk("c_ok", enabled=True, expires_at=None),
        }
        ent = {k: {"salt": b64u_decode(v["salt"]), "hash": b64u_decode(v["hash"]),
                   "params": dict(v["params"]), "rev": v["rev"], "enabled": v["enabled"],
                   "expires_ts": 0 if v["expires_at"] is None else 1,
                   "expires_at": v["expires_at"]}
               for k, v in entries.items()}
        # expires_ts=1（过去的 1970 秒）代表已过期；0 代表永久
        eid, _ = pick_pw_entry(ent, pw)
        chk(eid == "c_ok", f"停用/过期/可用三条同密码 → 命中可用条目（实际 {eid}）")
        ent2 = {k: v for k, v in ent.items() if k != "c_ok"}
        eid, e = pick_pw_entry(ent2, pw)
        chk(eid == "a_disabled" and e["enabled"] is False,
            "可用条目全没了 → 回落第一个命中并如实报停用")
        chk(pick_pw_entry(ent, "别的密码") == (None, None), "不匹配的密码不命中任何条目")

    print("使用记录：免密放行登记（去重窗口）")
    global GATE_OPEN_DEDUPE_S
    with tempfile.TemporaryDirectory() as td:
        st = Path(td)
        os.chmod(st, 0o700)
        ul = UsageLog(st, lambda s: "hash-" + s)
        ua = "Mozilla/5.0 Test"
        ul.append_gate_open(ip="1.2.3.4", ua=ua)
        ul.append_gate_open(ip="1.2.3.4", ua=ua)
        ul.append_gate_open(ip="5.6.7.8", ua=ua)
        ul.append_gate_open(ip="1.2.3.4", ua="Other/1.0")
        lines = (st / "usage.jsonl").read_text(encoding="utf-8").splitlines()
        chk(len(lines) == 3, f"同 ip+UA 窗口内去重，不同访客各记一条（实际 {len(lines)} 条）")
        recs = [json.loads(x) for x in lines]
        chk(all(r["ok"] is True and r["reason"] == R_GATE_OPEN and r["pwid"] is None
                for r in recs), "免密放行记录：ok=true、reason=gate_open、无密码 id")
        chk(recs[0]["ip"] == "1.2.3.4", "明文 ip 落盘（与失败/成功记录同口径）")
        GATE_OPEN_DEDUPE_S = 0
        ul.append_gate_open(ip="1.2.3.4", ua=ua)
        GATE_OPEN_DEDUPE_S = 300
        n = len((st / "usage.jsonl").read_text(encoding="utf-8").splitlines())
        chk(n == 4, f"窗口归零后同访客再记一条（实际 {n} 条）")

    print("")
    print("selftest：全部通过" if ok else "selftest：有失败项")
    sys.exit(0 if ok else 1)


def main() -> None:
    ap = argparse.ArgumentParser(description="网页版访问闸门的鉴权服务（仅回环监听）")
    ap.add_argument("--listen", default="127.0.0.1:8090")
    ap.add_argument("--state", type=Path, default=Path("/var/lib/cmsgate"))
    ap.add_argument("--session-ttl", type=int, default=DEFAULT_SESSION_TTL,
                    help="会话绝对上限（秒），默认 24 小时；0 = 不设上限")
    ap.add_argument("--music-manifest", type=Path, default=None,
                    help="服务器上 music-default/manifest.json 的绝对路径；给了且文件不存在"
                         "（歌单没配/已清空）时，manifest 探测不消耗当日拉取额度")
    ap.add_argument("--selftest", action="store_true", help="自检后退出")
    a = ap.parse_args()

    if a.selftest:
        run_selftest(a.state)
        return

    srv = make_server(a.listen, a.state, max(0, a.session_ttl), a.music_manifest)

    def shutdown(*_):
        log("收到停止信号，正在退出")
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    try:
        srv.serve_forever(poll_interval=0.5)
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
