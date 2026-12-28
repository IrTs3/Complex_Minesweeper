#!/bin/bash
# hepu-passwd.sh — 改 https://ty0712.com/HePuSweet.html 的访问密码
#
# 用法：
#   ./hepu-passwd.sh            # 交互输入两遍新密码（不回显），写到服务器
#   ./hepu-passwd.sh --status   # 只看线上密码文件在不在、权限对不对，不改
#
# 密码只经 stdin 交给 openssl 与 ssh，绝不进 argv（ps 看不到）；哈希落在服务器
# /etc/nginx/hepu.htpasswd（root:www-data 0640），deploy-web.sh 的 rsync 不碰那里，
# 所以改一次就一直有效。用户名固定 HePu。nginx 按请求读这个文件，改完即生效，不用 reload。
# 想撤掉保护：删掉服务器上的 /etc/nginx/hepu.htpasswd 再删 deploy-web.sh 里那个 location。
set -euo pipefail
cd "$(dirname "$0")/../.."

# SSH 目标不进仓库（公开快照里不许有真实 IP）：从 ~/.cmsdist/deploy.env 读，
# 两行：CMS_HOST=root@<服务器IP> / CMS_SSH_PORT=<SSH端口>。与 deploy-web.sh 同一份、同一套读法。
_ENV="$HOME/.cmsdist/deploy.env"
[ -r "$_ENV" ] || { echo "缺 $_ENV —— 建一份，写两行：CMS_HOST=root@<服务器IP> / CMS_SSH_PORT=<SSH端口>" >&2; exit 1; }
[ "$(stat -f '%Lp' "$_ENV")" = 600 ] || { echo "✗ ${_ENV} 权限必须为 600（chmod 600 ${_ENV}）" >&2; exit 1; }
CMS_HOST=
CMS_SSH_PORT=
while IFS= read -r _line || [ -n "$_line" ]; do
    case "$_line" in
        ''|'#'*) ;;
        CMS_HOST=*) CMS_HOST=${_line#CMS_HOST=} ;;
        CMS_SSH_PORT=*) CMS_SSH_PORT=${_line#CMS_SSH_PORT=} ;;
        *) echo "✗ ${_ENV} 只允许字面量行 CMS_HOST=... / CMS_SSH_PORT=..." >&2; exit 1 ;;
    esac
done < "$_ENV"
case "${CMS_HOST}" in ''|-*|*[!A-Za-z0-9._:@%+\[\]-]*) echo "✗ CMS_HOST 含非法字符" >&2; exit 1 ;; esac
case "${CMS_SSH_PORT}" in ''|*[!0-9]*) echo "✗ CMS_SSH_PORT 只允许数字" >&2; exit 1 ;; esac
SSH=(ssh -p "${CMS_SSH_PORT}" -o BatchMode=yes -o ConnectTimeout=10)

REMOTE=/etc/nginx/hepu.htpasswd
USER_NAME=HePu

if [ "${1:-}" = "--status" ]; then
    "${SSH[@]}" "${CMS_HOST}" "if [ -f $REMOTE ]; then
        echo \"密码文件：存在（\$(stat -c '%U:%G %a' $REMOTE)）\"
        echo \"用户名：\$(cut -d: -f1 $REMOTE)\"
    else
        echo '密码文件：不存在（页面会 500/403，先跑一次 ./hepu-passwd.sh）'
    fi"
    exit 0
fi

# 终端里不回显；stdin 是管道时（脚本化）就按行读两遍。
printf '新密码（不回显）：'
read -rs pw1
printf '\n再输一遍：'
read -rs pw2
printf '\n'
[ -n "$pw1" ] || { echo "✗ 密码不能为空" >&2; exit 1; }
[ "$pw1" = "$pw2" ] || { echo "✗ 两次输入不一致" >&2; exit 1; }
[ "${#pw1}" -le 128 ] || { echo "✗ 密码过长（上限 128 字符）" >&2; exit 1; }

# apr1 是 nginx auth_basic 支持的格式；密码走 stdin，不出现在进程参数里。
hash=$(printf '%s\n' "$pw1" | openssl passwd -apr1 -stdin)
unset pw1 pw2
[ -n "$hash" ] || { echo "✗ openssl 没算出哈希" >&2; exit 1; }

printf '%s:%s\n' "$USER_NAME" "$hash" | "${SSH[@]}" "${CMS_HOST}" "set -e
    umask 027
    tmp=\$(mktemp /etc/nginx/hepu.htpasswd.XXXXXX)
    cat > \"\$tmp\"
    chown root:www-data \"\$tmp\"
    chmod 640 \"\$tmp\"
    mv -f \"\$tmp\" $REMOTE
    echo \"已写入 ${REMOTE}（\$(stat -c '%U:%G %a' $REMOTE)）\""

# 末端证据：线上真的在要密码（401 = 认证块已接线；404 = 页面文件还没 scp 上去）。
code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 https://ty0712.com/HePuSweet.html || true)
echo "线上匿名访问返回 ${code}（期望 401）"
