#!/bin/bash
# cmsdist-pull.sh — 每天把跑分结果从 ECS 拉到本地（覆盖式，两端各一份；ECS 云快照兜底）
# 安装：scripts/dist/install-cmsdist-pull.sh（写 LaunchAgent 并 load；plist 直接指向本仓库
# 路径，改这份脚本下次触发即生效，不用重装）。
#
# 2026-11-26 备份体检补两刀（实录：断供两天零告警，体检才发现）：
# ① 断供根因 = macOS 26 的 /usr/bin/rsync 换成了 **openrsync**：对 rsync 3.x 服务端
#    （Ubuntu 24.04 = 3.2.7）做大文件清单交换时半路 "unexpected end of file"，
#    两天四次自动拉取一张文件都没落地（EOF 时连清单都没传完，--partial 也救不了）。
#    有 homebrew rsync（3.5.2）就优先用；没有则退回系统 openrsync。
#    ★ 不用 --append-verify：它是「接收端大/内容分叉就整文件跳过」的语义，state.json
#      （整替型、尺寸会缩）和 client/*（换代二进制）会被静默跳过留旧档——2026-11-26
#      首跑实锤（state.json 被跳过）。--partial 留半程文件足矣，openrsync→rsync3 换血
#      才是根修。
# ② 死人开关（tools/mac-backup-pull.sh 同款）：这条链路此前没有任何告警通道。
#    Healthchecks 上建议 Period=2 天 / Grace=6h：每天 18:30 固定班 + 登录补跑，
#    Mac 合盖漏一班不报红，报的是「这份镜像开始落后两天」。
#    Ping URL 是密钥（持有者可伪造"正常"或刷 /fail）：只存 ~/.cmsgate/cmsdist-pull.url
#    （600），绝不进 git、绝不进 argv（经 stdin 交给 curl -K -），失败原因串里也不带它。
#    URL 文件不存在时照常拉取、只打一行提示 —— 告警通道缺席不能把备份本身拖死。
# ③ 宽限（2026-12-15 加，mac-backup-pull.sh 26h 规则同款）：每天只有一班（18:30+登录
#    补跑），Mac 刚唤醒没网这类单班抖动按「失败即报」每次都是一封 DOWN（12-15 09:26
#    实弹；同窗备份拉取被 26h 规则按住，两条链一对比就露出来了）。失败时若本地台账
#    （$DEST.pull.log——与镜像目录平级，不放在 $DEST 里：rsync --delete 会先删掉服务器上
#    没有的 .pull.log 再传数据，12-21 18:30 删完台账连接断了，台账一消失「台账不存在照报」
#    就把 26h 宽限整个架空；每次成功追加一行，mtime=上次成功拉取时刻）仍在 26 小时内，
#    只写日志不发 /fail —— 单班失败=镜像落后一天，忍；连两班失败=落后两天，才报，
#    正好对齐 Period=2 天的语义。台账不存在（从未成功拉过）照报。
set -euo pipefail

# SSH 目标不进仓库（公开快照里不许有真实 IP）：从 ~/.cmsdist/deploy.env 读，
# 两行：CMS_HOST=root@<服务器IP> / CMS_SSH_PORT=<SSH端口>。LaunchAgent 调用时唯一来源。
_ENV="$HOME/.cmsdist/deploy.env"
[ -r "$_ENV" ] || { echo "缺 $_ENV —— 建一份，写两行：CMS_HOST=root@<服务器IP> / CMS_SSH_PORT=<SSH端口>" >&2; exit 1; }
[ "$(stat -f '%Lp' "$_ENV")" = 600 ] || { echo "✗ ${_ENV} 权限必须为 600（chmod 600 ${_ENV}）" >&2; exit 1; }
. "$_ENV"
[ -n "${CMS_HOST:-}" ] && [ -n "${CMS_SSH_PORT:-}" ] || { echo "$_ENV 必须含 CMS_HOST 与 CMS_SSH_PORT" >&2; exit 1; }
case "${CMS_HOST}" in ''|-*|*[!A-Za-z0-9._:@%+\[\]-]*) echo "✗ CMS_HOST 含非法字符" >&2; exit 1 ;; esac
[ "${#CMS_HOST}" -le 128 ] || { echo "✗ CMS_HOST 过长" >&2; exit 1; }
case "${CMS_SSH_PORT}" in ''|*[!0-9]*) echo "✗ CMS_SSH_PORT 只允许数字" >&2; exit 1 ;; esac
[ "${CMS_SSH_PORT}" -ge 1 ] 2>/dev/null && [ "${CMS_SSH_PORT}" -le 65535 ] 2>/dev/null || { echo "✗ CMS_SSH_PORT 必须是 1–65535" >&2; exit 1; }

DEST="$HOME/Backups/cms-dist"
PULL_URL_FILE="$HOME/.cmsgate/cmsdist-pull.url"

PULL_BASE=""
if [ -r "$PULL_URL_FILE" ]; then
    PULL_BASE=$(head -n 1 "$PULL_URL_FILE")
    PULL_BASE=${PULL_BASE%/}          # 结尾斜杠会拼成 //fail
else
    echo "提示：${PULL_URL_FILE} 不存在 —— 本轮不发 ping（到 Healthchecks 建「Mac cmsdist 拉取」check，把 Ping URL 存进该文件）"
fi

# $1 = 动作后缀（"" 成功 / "/fail" 失败），$2 = 失败原因（可空，进 body）
hc_send() {
    [ -n "$PULL_BASE" ] || return 0
    local url="${PULL_BASE}${1}" body="${2-}"
    if [ -n "$body" ]; then
        printf 'url = "%s"\n' "$url" | curl -fsS -m 10 -o /dev/null --data-binary "$body" -K - 2>/dev/null || true
    else
        printf 'url = "%s"\n' "$url" | curl -fsS -m 10 -o /dev/null -K - 2>/dev/null || true
    fi
}
# 告警通道自己坏了（出站被挡、URL 过期）绝不能把备份拉取带崩 —— hc_send 全程 || true。
# ★ 整条 trap 必须在单引号里（见 mac-backup-pull.sh 11-02 首跑事故注记）：
#   '"$rc"' 会在定义 trap 那一刻展开，set -u 下 unbound；${rc} 带花括号防全角标点并入变量名。
#   26h 宽限：台账新鲜只写日志不报（见头部 ③）；find -mmin -1560 同款 1560 分钟。
trap 'rc=$?; if [ "$rc" != 0 ]; then
    if [ -f "$LEDGER" ] && find "$LEDGER" -mmin -1560 2>/dev/null | grep -q .; then
        echo "cmsdist 拉取失败（退出码 ${rc}），但本地镜像距上次成功拉取仍在 26 小时内——本轮不发 /fail（失败原因见 cmsdist-pull.err）"
    else
        hc_send "/fail" "Mac cmsdist 拉取失败（退出码 ${rc}），且本地镜像距上次成功拉取已超过 26 小时：跑分镜像开始落后，详见 ~/Library/Logs/cmsgate/cmsdist-pull.err"
    fi
fi' EXIT

mkdir -p "$DEST"
# 台账与镜像目录平级：放在 $DEST 里会被下一次 rsync --delete 先删掉（见头部 ③）。
LEDGER="${DEST}.pull.log"
# --delete 对齐服务器真相；--delete-excluded 同时清掉旧版本已拉下来的 secret/state.json，
# 避免排除规则只挡新文件、旧密钥却永久留在 Mac。ctlui 不读这份本地镜像：它通过 SSH
# 执行 distctl 的 admin-lite/admin-history 读实时数据，所以排除这两项不影响面板。
# CMSDIST_RSYNC 旁路只给测试用（stub 必须能顶替 /opt/homebrew/bin 的绝对路径选型）。
if [ -n "${CMSDIST_RSYNC:-}" ]; then
    RSYNC_BIN=$CMSDIST_RSYNC
elif [ -x /opt/homebrew/bin/rsync ]; then
    RSYNC_BIN=/opt/homebrew/bin/rsync
else
    RSYNC_BIN=rsync
fi
RSYNC_FLAGS="-a --delete --delete-excluded --partial --exclude=/secret --exclude=/state.json"
"$RSYNC_BIN" $RSYNC_FLAGS \
    -e "ssh -p ${CMS_SSH_PORT} -o BatchMode=yes -o ConnectTimeout=10" \
    "${CMS_HOST}:/var/lib/cmsdist/" "$DEST/"
echo "$(date '+%F %T') cmsdist 拉取完成：$(du -sh "$DEST" | cut -f1)" >> "$LEDGER"
hc_send ""
