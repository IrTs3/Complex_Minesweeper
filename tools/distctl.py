#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# distctl.py — 复数扫雷求解器基准 · 管理界面（仿 cms：本机命令，SSH 到服务器执行）
#
# 用法：
#   distctl.py status                          # 总览：队列/进行中/完成 + 结果表 + 各模式胜率
#   distctl.py default <complex|classic> [CxRxM] [games]   # 设默认任务流
#   distctl.py insert <n> <complex|classic> [CxRxM] [games] [起种子]   # 插队
#   distctl.py pause | resume | clear-queue    # 暂停发放 / 恢复 / 清优先队列
#   distctl.py kick <task_id> [...]            # 剔除进行中的任务（收回队列，60s 冷却）
#   distctl.py rm <task_id> [...]              # 删掉队列里的任务（在跑的先 kick）
#   distctl.py cool <Dd> [Hh] [Mm] [Ss]        # 回收冷却（0 = 关掉），默认 1m
#   distctl.py seed <下一个种子>               # 改下一个种子（发放会自动跳过已完成的种子+规模）
#   distctl.py limit <n>                       # 改每 IP 并发上限
#   distctl.py lease <Xh> [Ym]                 # 改领用超时（默认 2h）
#   distctl.py pomo <on|off|set <跑>/<歇>|status>   # 调度番茄钟：到点停发货 + 在跑的局间歇
#   distctl.py invalidate <task_id|ip:ADDR|name:NAME>      # 作废可疑结果
#   distctl.py recheckmode <on|off|status>     # 分布式复查开关（重放走队列，舰队算）
#   distctl.py recheck-dispatch <task_id|...>  # 手动插一张复查票
#   distctl.py rechecks                        # 复查台账（在途/清白/定罪）
#   distctl.py recheck-purge <every|z|first-of-client|manual|all>  # 批量结案一类触发的票并摘出队列
#   distctl.py trust list | add <device_id> [days] | rm <name|device_id>  # 信任设备白名单（按公钥身份，不按自报名）
#   distctl.py export > results.json           # 导出全部逐局记录（默认排除作废项）
#                                              #   ⚠ 全量在服务器内存拼（上 GB），线上别跑！
#   distctl.py agg <complex|classic> C R M     # 逐局级流式聚合（安全，逐局统计用这条）
#
# 只读视图（status / export / agg / rechecks / devices / sigmode status / timing status）
# 不要管理口令；其余写操作一律要（stdin 喂，不进 argv）。
#
# SSH 目标不进仓库（公开快照里不许有真实 IP）：从 ~/.cmsdist/deploy.env 读，
# 两行：CMS_HOST=root@<服务器IP> / CMS_SSH_PORT=<SSH端口>；CMSDIST_SSH_HOST/CMSDIST_SSH_PORT 可临时覆盖。

import getpass
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path

# 剥 ANSI/OSC 转义（2026-11-23 审计 L-1）：name/os/版本号是客户端自报自由文本，
# 领任务时塞 \x1b]0;…\x07 之类的序列，管理员一跑 distctl status 终端标题就被改、
# 还能 OSC 8 超链接钓鱼/清屏。distctl 自己不发任何转义码，整行剥是安全的。
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")


def _clean(s):
    return _ANSI_RE.sub("", str(s))


def die(msg, code=1):
    print(msg, file=sys.stderr)
    sys.exit(code)


def _deploy_env() -> dict:
    env = {}
    p = Path.home() / ".cmsdist" / "deploy.env"
    if p.is_file():
        if stat.S_IMODE(p.stat().st_mode) != 0o600:
            die(f"{p} 权限必须为 600（chmod 600 {p}）")
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                env[k.strip()] = v.strip()
    return env


_DEP = _deploy_env()
CMS_HOST = os.environ.get("CMSDIST_SSH_HOST") or _DEP.get("CMS_HOST", "")
CMS_PORT = os.environ.get("CMSDIST_SSH_PORT") or _DEP.get("CMS_SSH_PORT", "")
if not (CMS_HOST and CMS_PORT):
    die("缺 SSH 目标：建 ~/.cmsdist/deploy.env，写两行："
        "CMS_HOST=root@<服务器IP> / CMS_SSH_PORT=<SSH端口>"
        "（或用 CMSDIST_SSH_HOST / CMSDIST_SSH_PORT 环境变量临时覆盖）")
if not re.fullmatch(r"[A-Za-z0-9._:@%+\[\]-]{1,128}", CMS_HOST) or CMS_HOST.startswith("-"):
    die("CMS_HOST 含非法字符或过长（不允许选项注入）")
if not re.fullmatch(r"[0-9]{1,5}", CMS_PORT) or not 1 <= int(CMS_PORT) <= 65535:
    die("CMS_SSH_PORT 必须是 1–65535 的端口号")
REMOTE = f"{CMS_HOST} -p {CMS_PORT}"
if os.environ.get("CMSDIST_SSH") and os.environ["CMSDIST_SSH"] != REMOTE:
    die("CMSDIST_SSH 只允许与 CMS_HOST/CMS_SSH_PORT 相同的规范目标")
REMOTE_PY = "/opt/cmsdist/dist_server.py"
#: 2026-10-31 起所有写操作一律要管理口令（与服务器端 admin_cmds 的 needs_pw 同步）。
#: 本表是**文档性镜像**——distctl 本身不做口令判定（口令校验统一在服务器 main()），
#: 只供阅读对照；与 dist_server.py 的 admin_cmds 表保持一致（admin-pair 曾漏，2026-11-25 补）。
GUARDED = {"admin-default", "admin-insert", "admin-pair", "admin-pause", "admin-resume",
           "admin-recheckmode", "admin-recheck-dispatch",
           "admin-clear-queue", "admin-lease", "admin-seed", "admin-limit",
           "admin-invalidate", "admin-kick", "admin-dequeue", "admin-cool",
           "admin-drop", "admin-pomo", "admin-pairmode", "admin-recheck-verdict",
           "admin-recheck-purge", "admin-recheck-reopen", "admin-trust",
           "admin-invite", "admin-device-revoke", "admin-timing", "admin-sigmode"}


#: 所有远端调用都开 ssh 压缩（`-C`）。`admin-status` 的回包随历史膨胀：1661 条
#: done 时 674 KB（2025-11 实测，gzip 后 60 KB），到 2026-12-28 done 6.4 万条
#: 已 30.8 MB——这条 CLI 路径改天要跟着瘦身；15s 一拍的看板走的是 admin-lite
#:（~16KB），不背这个量。
#:
#: 连接复用（2026-12-28）：ctlui 看板每 15s 一拍 admin-lite，原来每拍全新 ssh
#: ——auth.log 一小时 276 条 root 登录成功，把「陌生人试门」的信号整个淹掉，
#: 服务端也每 15s 白 fork 一个 sshd 会话。ControlMaster=auto + ControlPersist
#: 让首条命令建主连接、10 分钟内全部复用。当年实测「复用不省时间（建连 0.73s）」
#: 只算了单次延迟这笔账，没算日志噪音与服务端 fork。
#: ServerAlive 两件套是复用的护栏：Clash TUN 掉线常见形态是黑洞（不回 RST），
#: master 进程活着但 TCP 已黑——没有它，后续每拍轮询都往僵尸套接字上排队、
#: 各挂到 60s 超时；有了它 master ≤30s 自己发现对端没心跳就退出、套接字被清，
#: 下一拍干净重建。ControlPath 放 ~/.ssh（本就 0700）且保持短（macOS 套接字路径
#: 104 字符上限）；通道级隔离等价于「同用户本来就能 ssh」，不新增权限面。
SSH_OPTS = ["-C",
            "-o", "ControlMaster=auto",
            "-o", "ControlPath=~/.ssh/cms-mux-%r-%h-%p",
            "-o", "ControlPersist=600",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=2"]


def remote_argv(admin_cmd, args):
    """构造远端 admin 命令的 argv。ctl_ui 也用它——SSH 目标/转义/选项只此一份，防漂移。"""
    return ["ssh"] + SSH_OPTS + REMOTE.split() + [
        f"python3 {REMOTE_PY} {admin_cmd} "
        + " ".join("'" + a.replace("'", "'\\''") + "'" for a in args)]


def run_remote(admin_cmd, args, stdin_data=None):
    """执行远端 admin 命令，成功返回 stdout，失败 die。stdin_data 原样喂给远端。"""
    p = subprocess.run(remote_argv(admin_cmd, args), input=stdin_data,
                       capture_output=True, text=True)
    if p.returncode != 0:
        die(f"远端执行失败（{admin_cmd}）：\n{p.stderr.strip()}", p.returncode or 1)
    return p.stdout


def remote(admin_cmd, args, needs_pw=False):
    stdin_data = getpass.getpass("管理口令：") + "\n" if needs_pw else None
    return run_remote(admin_cmd, args, stdin_data)


def load_state():
    raw = remote("admin-status", [])
    try:
        return json.loads(raw)
    except Exception:
        die(f"status 输出不是 JSON：\n{raw[:500]}")


def cmd_status():
    st = load_state()
    cfg = st["config"]
    d = cfg["default"]
    paused = "⏸ 已暂停" if cfg.get("paused") else "运行中"
    lease_h = cfg.get("lease_sec", 7200) / 3600
    pair = "开（complex 同种子孪生 nn）" if cfg.get("pair", True) else "关（单臂）"
    print(f"默认流: {d['model']} {d['cols']}x{d['rows']}x{d['mines']} × {d['games']}局   "
          f"配对: {pair}   下一个种子: {cfg['seed_next']}   lease: {lease_h:.2f}h   [{paused}]")
    # 番茄钟跟「暂停」是两回事：一个是节拍到点自动歇，一个是人手动停 —— 只报后者会看漏
    ph = st.get("pomo") or {}

    def _dur(s):
        s = int(round(s or 0))
        h, m, sec = s // 3600, s % 3600 // 60, s % 60
        return f"{h}h{m:02d}m{sec:02d}s" if h else f"{m}m{sec:02d}s"

    if ph.get("on"):
        stage = "☕ 休息一下（不发新任务）" if ph.get("in_rest") else "连算中"
        left = "后恢复发放" if ph.get("in_rest") else "后进入休息"
        print(f"番茄钟: 开 连算 {_dur(ph.get('work_sec'))} / 歇 {_dur(ph.get('rest_sec'))}"
              f"（全舰队统一相位）→ {stage}，{left}还有 {_dur(ph.get('left'))}")
    else:
        print(f"番茄钟: 未开（任务一直发）；两段时长记为 连算 {_dur(ph.get('work_sec'))} / "
              f"歇 {_dur(ph.get('rest_sec'))}")
    # 两个身份一起报：更新是**逐文件**换的，「客户端换了、solver.exe 因为在用换不动」
    # 这种半更新只看求解器指纹完全隐形（Windows 上的常态）。老包两个字段都没有 = 未上报。
    live = [t for t in st["inprog"] if not t.get("lease_expired")]
    pairs = {}
    for t in live:
        k = (t.get("solver_ver") or "未上报", t.get("client_ver") or "未上报",
             t.get("nn_ver") or "")
        pairs[k] = pairs.get(k, 0) + 1
    stale = len(st["inprog"]) - len(live)
    tail = (f"（另有 {stale} 条租约过期的挂起任务，无人领取时不回收）" if stale and live
            else f"（{stale} 条租约过期的挂起任务，无人领取时不回收）" if stale else "")
    print(_clean("线上在跑: " + ("、".join(f"求解器 {s} + 客户端 {c}"
                                  + (f" + 权重 {w}" if w else "") + f" ×{n} 终端"
                                  for (s, c, w), n in sorted(pairs.items(), key=lambda kv: -kv[1]))
                       if pairs else "当前没有任务") + tail))
    # done_total 是 2026-12-28 起服务端的权威总数（admin-status 的 done 只回最新
    # 200 条，回包不再随历史膨胀）；get 兜底是发布期撞上旧服务器的容错。
    print(f"优先队列: {len(st['queue'])}   进行中: {len(st['inprog'])}   "
          f"完成: {st.get('done_total', len(st['done']))}")
    if st["queue"]:
        print("\n—— 优先队列（先发）——")
        for q in st["queue"][:10]:
            print(f"  {q['task_id']}  {q['model']} {q['cols']}x{q['rows']}x{q['mines']} × {q['games']}")
        if len(st["queue"]) > 10:
            print(f"  … 共 {len(st['queue'])} 个")
    if st["inprog"]:
        expired = sum(1 for t in st["inprog"] if t.get("lease_expired"))
        print("\n—— 进行中 ——" + (f"（{expired} 条租约已过期，等下一个客户端领取时自动收回重发）"
                                  if expired else ""))
        for t in st["inprog"]:
            mark = " ×过期" if t.get("lease_expired") else ""
            print(_clean(f"  {t['task_id']}  {t['model']}  {t['ip']:<15} {t['name'] or '-':<12} "
                  f"已 {t['claimed_min_ago']}min{mark}"))
    agg = st["aggregate"]
    if agg:
        print("\n—— 合计（有效结果）——")
        for model, a in sorted(agg.items()):
            print(f"  {model:<8} {a['tasks']} 任务  {a['games']} 局  胜率 {100.0 * a['wins'] / a['games']:.1f}%")
        unv = st.get("aggregate_unverified") or {}
        if unv:
            print("  （以下未验签，不计入上面口径——签名兼容期的老客户端交的）")
            for model, a in sorted(unv.items()):
                print(f"  {model:<8} {a['tasks']} 任务  {a['games']} 局  胜率 {100.0 * a['wins'] / a['games']:.1f}%  [未验]")
    exc = st.get("excluded") or {}
    print(f"数据口径：未验签 {exc.get('unverified', 0)} / 作废 {exc.get('invalid_total', 0)}"
          f"（invalid {exc.get('invalid', 0)}、burned {exc.get('burned', 0)}、fake {exc.get('fake', 0)}）")
    done = sorted(st["done"].items(), key=lambda kv: kv[1]["time"], reverse=True)
    if done:
        print(f"\n—— 最近结果（最多 30 条；× = 已作废，? = 未验签）——")
        for tid, r in done[:30]:
            mark = "×" if not r.get("valid", True) else ("?" if r.get("unverified") else " ")
            rate = 100.0 * r["wins"] / r["games"] if r["games"] else 0.0
            t = time.strftime("%m-%d %H:%M", time.localtime(r["time"]))
            print(_clean(f" {mark} {tid:<22} {r['model']:<8} {r['cols']}x{r['rows']}x{r['mines']:<4} "
                  f"{r['games']:>5}局 胜率{rate:5.1f}%  {r['ip']:<15} {r.get('name') or '-':<12} {t}"))
        if len(done) > 30:
            print(f"  … 共 {len(done)} 条（export 可导全部）")


def cmd_export():
    raw = remote("admin-export", [])
    try:
        rows = json.loads(raw)
    except Exception:
        die(f"export 输出不是 JSON：\n{raw[:300]}")
    valid = [r for r in rows if r.get("valid", True) and not r.get("unverified")
             and not r.get("burned") and not r.get("fake")]
    print(json.dumps(valid, ensure_ascii=False, indent=1))
    print(f"/* {len(valid)} 条权威有效（共 {len(rows)} 条，未验签/作废项已排除）*/", file=sys.stderr)


def cmd_agg(args):
    """逐局级流式聚合（服务器侧一次只解压一个 blob，只回 KB 级）。
    admin-export 是全量内存拼——2026-11-05 在线上拉全量把机器推进 OOM（docs 红线），
    逐局级统计一律走这条。"""
    if len(args) != 4 or args[0] not in ("complex", "classic") \
            or not all(x.isdigit() for x in args[1:]):
        die("用法：distctl agg <complex|classic> <cols> <rows> <mines>   "
            "例：distctl agg complex 30 16 99")
    raw = remote("admin-agg", args)
    try:
        d = json.loads(raw)
    except Exception:
        die(f"admin-agg 输出不是 JSON：\n{raw[:300]}")
    g, w = d["games"], d["wins"]
    print(f"{d['model']} {d['cols']}x{d['rows']}x{d['mines']}  "
          f"{d['tasks']} 任务 {g} 局  胜率 {100.0 * w / g if g else 0:.1f}%")
    if d.get("unv_games"):
        print(f"  （另有 {d['unv_tasks']} 任务 {d['unv_games']} 局未验签，未计入上面口径）")
    exc = d.get("excluded") or {}
    if any(exc.get(k) for k in ("invalid", "burned", "fake")):
        print(f"  （作废 {exc.get('invalid', 0) + exc.get('burned', 0) + exc.get('fake', 0)} 条未计入）")
    print(f"  平均每局猜 {d['guesses'] / g if g else 0:.2f} 次；"
          f"陷阱猜 {d['trap_total']} 次（{d['trap_games']} 局有）；无猜胜 {d['zero_games']} 局；"
          f"平均每局 {d['sec_mean']:.2f}s")
    print("  猜雷次数直方图（次数: 局数 / 胜率 / 陷阱猜局占比）:")
    for k, b in d["hist"].items():
        n, wins_ = b["games"], b["wins"]
        label = f"{k}+" if int(k) > 99 else k
        print(f"    {label:>4}: {n:>8} 局  胜率 {100.0 * wins_ / n if n else 0:5.1f}%"
              f"  陷阱猜局 {100.0 * b['trap'] / n if n else 0:5.1f}%"
              f"  无猜胜标记 {b['zero']}")


def main():
    if len(sys.argv) < 2:
        die(__doc__)
    cmd, args = sys.argv[1], sys.argv[2:]
    table = {
        "status": ("admin-status", [], False),
        "default": ("admin-default", args, True),
        "insert": ("admin-insert", args, True),
        "pause": ("admin-pause", [], True),
        "resume": ("admin-resume", [], True),
        "clear-queue": ("admin-clear-queue", [], True),
        "lease": ("admin-lease", args, True),
        "seed": ("admin-seed", args, True),
        "limit": ("admin-limit", args, True),
        "invalidate": ("admin-invalidate", args, True),
        "kick": ("admin-kick", args, True),
        "drop": ("admin-drop", args, True),
        "rm": ("admin-dequeue", args, True),
        "cool": ("admin-cool", args, True),
        "pomo": ("admin-pomo", args, True),
        "pairmode": ("admin-pairmode", args, True),
        "recheckmode": ("admin-recheckmode", args, True),
        "recheck-dispatch": ("admin-recheck-dispatch", args, True),
        "recheck-verdict": ("admin-recheck-verdict", args, True),
        "rechecks": ("admin-rechecks", [], False),
        "recheck-purge": ("admin-recheck-purge", args, True),
        "recheck-reopen": ("admin-recheck-reopen", args, True),
        "trust": ("admin-trust", args, True),
        "invite": ("admin-invite", args, True),
        "devices": ("admin-devices", args, False),
        "device-revoke": ("admin-device-revoke", args, True),
        "timing": ("admin-timing", args, True),
        "sigmode": ("admin-sigmode", args, True),
        "export": ("admin-export", [], False),
    }
    if cmd == "status":
        cmd_status()
        return
    if cmd == "export":
        cmd_export()
        return
    if cmd == "agg":
        cmd_agg(args)
        return
    if cmd == "sigmode" and args[:1] == ["status"]:
        # sigmode status 是只读视图（换装判据），不该要管理口令——绕开 table 的 needs_pw
        print(remote("admin-sigmode", ["status"], needs_pw=False).strip())
        return
    if cmd == "timing" and args[:1] == ["status"]:
        print(remote("admin-timing", ["status"], needs_pw=False).strip())
        return
    if cmd == "rechecks":        # 复查台账：JSON 原样转发就行（ctlui 自己会排版），CLI 里给个人话摘要
        raw = remote("admin-rechecks", [])
        try:
            d = json.loads(raw)
        except Exception:
            die(f"admin-rechecks 输出不是 JSON：\n{raw[:300]}")
        if not d:
            print("（还没有复查记录）")
            return
        for tid, r in sorted(d.items(), key=lambda kv: kv[1].get("started", 0), reverse=True):
            mm = "/".join(",".join(map(str, v["mismatches"])) or "全吻合" for v in r["votes"])
            print(_clean(f"{tid}  {r.get('status', '?')}（触发 {r.get('trigger', '?')}，"
                  f"{len(r['votes'])} 票：{mm}{'；' + r['note'] if r.get('note') else ''}）"))
        return
    if cmd not in table:
        die(__doc__)
    admin_cmd, fwd, needs_pw = table[cmd]
    print(remote(admin_cmd, fwd, needs_pw).strip())


if __name__ == "__main__":
    main()
