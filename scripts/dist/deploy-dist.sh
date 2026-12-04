#!/bin/bash
# deploy-dist.sh — 部署 cmsdist 跑分调度服务到 ECS
# 公网入口只有 nginx 的 12712 TLS（deploy-dist-tls.sh）；调度本体 systemd 绑
# 127.0.0.1:7120，明文 7120 不对公网开放（ufw 已收口、安全组 7120 已于 2026-11-27 删除，不要再放行）。
# 用法：bash scripts/dist/deploy-dist.sh
# ⚠ 前置（手动一次）：
#   1) 阿里云安全组放行 TCP 12712（对外 TLS 入口；7120 明文口不要再放）
#   2) 12712 TLS 链路：bash scripts/dist/deploy-dist-tls.sh
#   3) 服务器解释器要能 scrypt（admin 口令校验用）：ssh … "python3 -c 'import hashlib;assert hasattr(hashlib,\"scrypt\")'"
set -euo pipefail

# SSH 目标不进仓库（公开快照里不许有真实 IP）：从 ~/.cmsdist/deploy.env 读，
# 两行：CMS_HOST=root@<服务器IP> / CMS_SSH_PORT=<SSH端口>。
_ENV="$HOME/.cmsdist/deploy.env"
[ -r "$_ENV" ] || { echo "缺 $_ENV —— 建一份，写两行：CMS_HOST=root@<服务器IP> / CMS_SSH_PORT=<SSH端口>" >&2; exit 1; }
[ "$(stat -f '%Lp' "$_ENV")" = 600 ] || { echo "✗ ${_ENV} 权限必须为 600（chmod 600 ${_ENV}）" >&2; exit 1; }
. "$_ENV"
[ -n "${CMS_HOST:-}" ] && [ -n "${CMS_SSH_PORT:-}" ] || { echo "$_ENV 必须含 CMS_HOST 与 CMS_SSH_PORT" >&2; exit 1; }
case "${CMS_HOST}" in ''|-*|*[!A-Za-z0-9._:@%+\[\]-]*) echo "✗ CMS_HOST 含非法字符" >&2; exit 1 ;; esac
[ "${#CMS_HOST}" -le 128 ] || { echo "✗ CMS_HOST 过长" >&2; exit 1; }
case "${CMS_SSH_PORT}" in ''|*[!0-9]*) echo "✗ CMS_SSH_PORT 只允许数字" >&2; exit 1 ;; esac
[ "${CMS_SSH_PORT}" -ge 1 ] 2>/dev/null && [ "${CMS_SSH_PORT}" -le 65535 ] 2>/dev/null || { echo "✗ CMS_SSH_PORT 必须是 1–65535" >&2; exit 1; }
SSH="ssh ${CMS_HOST} -p ${CMS_SSH_PORT}"
SCP="scp -P ${CMS_SSH_PORT}"
HERE=$(cd "$(dirname "$0")/../.." && pwd)

echo "==> 上传代码"
$SSH "mkdir -p /opt/cmsdist /var/lib/cmsdist/results && chown -R cmsgate:cmsgate /var/lib/cmsdist && chmod 700 /var/lib/cmsdist /var/lib/cmsdist/results"
$SCP "$HERE/tools/dist_server.py" "${CMS_HOST}:/opt/cmsdist/dist_server.py"
$SCP "$HERE/tools/ed25519.py" "${CMS_HOST}:/opt/cmsdist/ed25519.py"
$SCP "$HERE/server/cmsdist.service" "${CMS_HOST}:/etc/systemd/system/cmsdist.service"

echo "==> 阿里云代理日志限容（argusagent/hbr/assist ~50MB/h 灌盘，见片段头注释）"
$SCP "$HERE/server/cms-aliyun-agents.logrotate" ${CMS_HOST}:/etc/logrotate.d/cms-aliyun-agents
$SSH "logrotate -d /etc/logrotate.d/cms-aliyun-agents >/dev/null"   # dry-run 验语法，配置错了当场炸

echo "==> 初始化（state/secret 已存在则不动）"
$SSH "test -f /var/lib/cmsdist/state.json || python3 -c \"
import sys; sys.path.insert(0, '/opt/cmsdist')
import dist_server; dist_server.ensure_dirs()
\" && chown cmsgate:cmsgate /var/lib/cmsdist/state.json /var/lib/cmsdist/secret 2>/dev/null || true"

echo "==> 撤掉 7120 的 ufw 规则（2026-11-05 收口：明文口收回环后防火墙层一并收；安全组 7120 已于 2026-11-27 删除）"
$SSH "ufw delete allow 7120/tcp >/dev/null 2>&1 || true"

echo "==> 重启前预检内部握手（缺钥匙或 nginx 配置坏则保持旧进程，不带着全员变回环上线）"
$SSH "test -s /var/lib/cmsgate/internal.key && test -r /var/lib/cmsgate/internal.key && test -s /etc/nginx/cmsdist-internal.conf && grep -q X-CMS-Internal /etc/nginx/cmsdist-internal.conf && nginx -t"

echo "==> 启动/重启服务（enable --now 对已在跑的服务不生效，重部署必须显式 restart）"
$SSH "systemctl daemon-reload && systemctl enable cmsdist && systemctl restart cmsdist && for i in \$(seq 1 30); do curl -fsS -m 1 http://127.0.0.1:7120/ping >/dev/null 2>&1 && exit 0; sleep 0.5; done; journalctl -u cmsdist -n 30 --no-pager >&2; exit 1"

echo "==> 本机自测 /ping"
$SSH "curl -fsS -m 5 http://127.0.0.1:7120/ping"

echo
echo "✅ cmsdist 已上线。后续："
echo "   - 管理看板：python3 tools/distctl.py status"
echo "   - 队友客户端：python3 tools/dist_client.py --server https://ty0712.com:12712"
echo "   - healthcheck 第 9 项（cmsdist 自检）由 deploy-monitor.sh 更新时带上——"
echo "     ⚠ 服务器线上脚本含服务器专属扩展段（不进仓库），先 diff 保留再更新！"
