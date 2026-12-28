#!/bin/bash
# deploy-dist-tls.sh — 给 cmsdist 上 TLS 入口：nginx 12712 反代到本机 7120（方案一·2026-11-05）
# 用法：bash scripts/dist/deploy-dist-tls.sh
# ⚠ 前置（手动一次）：
#   1) 证书已在 /etc/nginx/ssl/ty0712.com.pem|.key（scripts/web/deploy-https.sh 签的那张，直接复用；
#      acme.sh 续期 --reloadcmd 会 reload nginx，12712 自动跟上新证书，不用另管）
#   2) 阿里云安全组放行 TCP 12712（没放行也能部署，本机自测照过，只是外网进不来）
#   3) ufw 放行 12712/tcp（本脚本代做）
# 作用：客户端与看板走 https://ty0712.com:12712 —— 加密 + 服务器身份认证，
#       中间人伪造不了 claim 回复，灌假结果的链路整个断掉。
# 明文 7120 过渡期保留（老客户端的自更新还认它）；舰队全部换新包后再收：
#   server/cmsdist.service 里把绑地址改 127.0.0.1:7120；安全组 7120 已于 2026-11-27 删除（实测控制台无该规则）。
# 回滚：nginx -t 没过自动摘除新站点并 reload 回旧状态，不会留下起不来的 nginx。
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
DOMAIN=ty0712.com

echo "==> 写入 nginx 12712 站点（反代 127.0.0.1:7120，失败自动回滚）"
$SSH bash -s <<'NGINX'
set -e
DOMAIN=ty0712.com
PEM=/etc/nginx/ssl/${DOMAIN}.pem
KEY=/etc/nginx/ssl/${DOMAIN}.key
if [ ! -f "$PEM" ] || [ ! -f "$KEY" ]; then
    echo "✗ 证书不在：$PEM / $KEY —— 先跑 scripts/web/deploy-https.sh" >&2
    exit 1
fi
INTERNAL_SRC=/var/lib/cmsgate/internal.key
[ -r "$INTERNAL_SRC" ] || { echo "✗ 缺 $INTERNAL_SRC —— 先跑 deploy-gate.sh" >&2; exit 1; }
INTERNAL_KEY=$(tr -d '\r\n' < "$INTERNAL_SRC")
case "$INTERNAL_KEY" in ''|*[!0-9a-f]*) echo "✗ internal.key 不是纯小写十六进制" >&2; exit 1 ;; esac
printf 'proxy_set_header X-CMS-Internal "%s";\n' "$INTERNAL_KEY" > /etc/nginx/cmsdist-internal.conf
chmod 600 /etc/nginx/cmsdist-internal.conf
unset INTERNAL_KEY
SITE=/etc/nginx/sites-available/cmsdist-tls
ENABLED=/etc/nginx/sites-enabled/cmsdist-tls
mkdir -p /root/cms-bak
cp -a "$SITE" /root/cms-bak/ 2>/dev/null || true
# 限流区定义（http 上下文，conf.d/*.conf 被 nginx.conf 自动 include）。
# 2026-11-23 审计 M-3：/claim /result 等无认证端点每个请求都抢 dist_server 的写锁，
# 没有 nginx 层限速 = 公网洪水直接拖死 2 核机。参数照抄主站 cms-ratelimit（20r/s burst 40）。
cat > /etc/nginx/conf.d/cmsdist-ratelimit.conf <<'ZONES'
# cmsdist 12712 入口限流区（scripts/dist/deploy-dist-tls.sh 写入）
limit_req_zone  $binary_remote_addr zone=dist_perip:10m rate=20r/s;
limit_conn_zone $binary_remote_addr zone=dist_conn:10m;
ZONES
cat > "$SITE" <<SITE_BODY
# cmsdist 调度服务的 TLS 入口（scripts/dist/deploy-dist-tls.sh 写入，手改会被覆盖）。
# 证书与主站同一张（acme.sh 续期 reload nginx 后自动跟上）。
# X-Real-IP 必须发：每 IP 并发上限 / 下载配额 / done 记录全靠它——
# 缺了的话 dist_server 看到的全是回环地址，全舰队挤成一个身份。
server {
    listen 12712 ssl http2;
    listen [::]:12712 ssl http2;
    server_name $DOMAIN;
    # 2026-11-27 审计 O1：主站关了版本号，这个 server 块漏了（实测 Server: nginx/1.24.0 (Ubuntu)）。
    server_tokens off;
    # 2026-11-27 审计 O5：只认本域名的 Host，与 443 的 SNI 444 拒绝块同口径。
    # （当前该端口只有一个 server 块，无跨 vhost 混淆；这条是给日后加 vhost 留的护栏）
    if (\$host != $DOMAIN) { return 444; }
    ssl_certificate $PEM;
    ssl_certificate_key $KEY;
    # 第12轮审计收口：只允许 TLS 1.2/1.3；1.2 仅保留 ECDHE + AEAD 强套件，
    # 明确排除 CBC / 静态 RSA / 匿名套件。TLS 1.3 的套件由 OpenSSL 独立管理。
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_ciphers 'ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384:ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-CHACHA20-POLY1305:ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256';
    ssl_prefer_server_ciphers off;
    # 与主站 443 同口径：HSTS 180 天，不锁子域名。12712 是 HTTPS 入口，
    # 浏览器/客户端后续必须继续走 TLS，不能降级到明文 7120。
    add_header Strict-Transport-Security "max-age=15552000" always;
    # 结果 POST 体随局数线性涨（complex ≈ 12MB/万局，classic ≈ 24MB/万局）。
    # 8m 是 12-13 万局经典时代的旧闸（当天下过一批 413），10 万局 complex 11.9MB
    # 已顶穿 → 32m 覆盖 ~15 万局 classic / ~26 万局 complex；更大单任务先做分片
    # 上传再抬这里，服务器 cgroup MemoryHigh=700M 扛不住整份解析更大的体。
    client_max_body_size 32m;
    limit_req  zone=dist_perip burst=40 nodelay;
    limit_req_status 429;
    limit_conn dist_conn 20;
    limit_conn_status 429;
    location / {
        proxy_pass http://127.0.0.1:7120;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        include /etc/nginx/cmsdist-internal.conf;
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
    }
}
SITE_BODY
ln -sfn "$SITE" "$ENABLED"
if ! nginx -t; then
    rm -f "$ENABLED"
    nginx -t && systemctl reload nginx
    echo "✗ 新站点 nginx -t 没过，已摘除并 reload 回旧状态" >&2
    exit 1
fi
systemctl reload nginx
ufw allow 12712/tcp >/dev/null 2>&1 || true
ufw delete allow 7443/tcp >/dev/null 2>&1 || true   # 早期部署试过 7443，规则一并撤掉
echo "==> 服务器本机自测（走真证书域名，证书链不对 curl 就会死）"
curl -fsS --resolve ${DOMAIN}:12712:127.0.0.1 https://${DOMAIN}:12712/ping
NGINX

echo
echo "✅ 12712 TLS 已上线。"
echo "   - 安全组放行 12712 后外网验证：curl https://ty0712.com:12712/ping"
echo "   - 客户端新版默认已指向 https://ty0712.com:12712（重打包发布后才换）"
echo "   - 明文 7120 过渡期保留；舰队换完包后再收（收法见脚本头注释）"
