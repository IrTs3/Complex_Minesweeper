#!/bin/bash
# package-dist-client.sh — 一键重打分布式跑分客户端成品包 + 发布自动更新
#
# 用法：bash scripts/dist/package-dist-client.sh [--no-push] [--rotate-key]
#   默认打包后直接把更新推到服务器（/var/lib/cmsdist/client/），在跑的客户端
#   在下一个任务边界自动更新；--no-push 只打包不发版。
#   --rotate-key 显式轮换信任根：显示旧公钥文件 sha256，交互确认后才生成新钥。
#
# 产物（dist-solver/，gitignored）：
#   cmsdist-client-macOS.dmg        mac 单文件客户端（solver 内嵌，终端跑）
#   cmsdist-client-win64.zip        Windows 免安装包（embeddable Python + bat）
#   cmsdist-client-linux64.tar.gz   Linux(Ubuntu) 免安装包（需系统 python3）
#   SOURCES.txt                     AGPL-3.0 源码指引（随 dmg/zip/tar.gz 各一份 + 散装一份）
#   ed25519-private.key             签名私钥——在 ~/.cmsdist/（不在本目录，整个
#                                   dist-solver/ 目录可以直接外发）；丢了就只能
#                                   换钥匙重发包
#
# 自动更新链路：
#   本脚本签名 manifest（Ed25519，私钥在本机）→ 上传 manifest + 文件到服务器
#   → 客户端在任务边界拉 manifest、验签（公钥内嵌）→ 逐文件比对自己的 sha256，
#   只换有差异的文件并 execv 重启。ver 只是标记，客户端认 hash 不认 ver。
#
# 防伪更新：重编译产物字节必变（PE 头时间戳、PyInstaller 打包时间戳），纯重跑
# 会造成「啥都没改也全量假更新」。两道闸：
#   1) 源码指纹没变 → 复用 ~/.cmsdist/build-cache/ 的上次产物，不重编；
#   2) 发布前比对线上 manifest 的文件 hash，全一致就跳过发布（ver 不动）；唯一例外是
#      文件没变但 manifest 字段要补（如老清单缺 solver_ver），那只重传 manifest 本身。
#   想强制全量重编：rm -rf ~/.cmsdist/build-cache
#
# 依赖：python3、g++、x86_64-w64-mingw32-g++（brew install mingw-w64）、hdiutil。
# Linux solver 本机编不了（mac 无 linux 交叉工具链），借生产 ECS 编：g++ 没装就
# apt 装（idempotent），源码传上去编完取回缓存；ECS 不可达时跳过 Linux 包照常发版。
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
HERE=$(cd "$(dirname "$0")/../.." && pwd)
OUT="$HERE/dist-solver"
CACHE="$HOME/.cmsdist/build-cache"
PUSH=1
ROTATE_KEY=0
for arg in "$@"; do
    case "$arg" in
        --no-push) PUSH=0 ;;
        --rotate-key) ROTATE_KEY=1 ;;
        *) echo "✗ 未知参数：${arg}（仅支持 --no-push / --rotate-key）" >&2; exit 2 ;;
    esac
done
PYEMBED_VER=3.13.9
PYINSTALLER_VER=6.22.3
CERTIFI_VER=2026.11.20
# sha256 锚（2026-11-13 审计 [中]）：这是全仓唯一没钉哈希的下载源——换包 = win64 客户端
# RCE（CRC 校验挡不住投毒，Ed25519 签的也是污染后的字节）。哈希取自 2026-11-04
# 从 python.org 官方 FTP 下载、已随 11-11 包上舰队的实物（~/.cmsdist/download-cache）；
# 官方逐文件哈希 python.org 不随包发布，换版本时用「官方页 + 双源对照」重新钉一次。
PYEMBED_SHA256="91d828c2da3a029b41699e918674a0cb379c02cf20dab9c501306885f837402a"
BUILD=$(mktemp -d)
trap 'rm -rf "$BUILD"' EXIT

# 求解器指纹：与 CMakeLists 的 SOLVER_VER 同算法（逐文件 sha256 拼接后再 sha256，
# 取前 8 位；src/solver/*.h 按 glob 字典序）。裸 g++ 编译不走 CMake，必须手动传，
# 否则发出去的 solver 全报 dev，分布式结果没法按版本归因。
# M3（第九轮审计）：输入必须 ⊇ 编译输入（与下方 LINUX_SRCS 同一份清单）——
# 旧清单漏了 Cell/Rng/ComplexMath/Difficulty 四个头，改它们行为变了指纹不变。
# 文件顺序与 CMakeLists 的 SOLVER_VER_SRCS 逐字一致，动这里先动那边。
SOLVER_VER=$({ shasum -a 256 "$HERE/tools/solver.cpp" "$HERE/src/core/Board.cpp" \
        "$HERE/src/core/Board.h" "$HERE/src/core/Cell.h" "$HERE/src/core/Rng.h" \
        "$HERE/src/core/ComplexMath.h" "$HERE/src/core/Difficulty.h" \
        "$HERE"/src/solver/*.h | awk '{print $1}'; } \
    | tr -d '\n' | shasum -a 256 | cut -c1-8)

# AGPL-3.0 源码指引（许可证合规）：包里的 solver-expert* 二进制按 AGPL-3.0 分发，
# 须「随附源码或书面说明获取途径」——用「公开仓库 + 本文件」履行该义务。
SRC_REV=$(git -C "$HERE" rev-parse --short HEAD 2>/dev/null || echo unknown)
SRC_DATE=$(git -C "$HERE" log -1 --format=%cs 2>/dev/null || echo unknown)
mkdir -p "$OUT"
cat > "$OUT/SOURCES.txt" <<EOF
本分发包内的 solver-expert（macOS 包内嵌 / solver-expert.exe / solver-expert-linux）
按 GNU Affero General Public License v3.0（AGPL-3.0）授权分发，不附带任何担保。

对应源码（SolverEngine.h、NNForward.h、tools/solver.cpp 及其依赖）：
  https://github.com/IrTs3/Complex_Minesweeper  main 分支（squash 快照仓，打包时点 ${SRC_DATE}）
打包时开发提交：$SRC_REV    solver 指纹：$SOLVER_VER
AGPL-3.0 全文随包见 LICENSE-AGPL.txt（同该仓库 src/solver/LICENSE）。
EOF
cp -f "$HERE/src/solver/LICENSE" "$OUT/LICENSE-AGPL.txt"

echo "==> 1/6 签名密钥（默认拒绝自动生成；显式 --rotate-key 才轮换）"
# 私钥放 ~/.cmsdist/ 而不是工程 dist-solver/——后者是要整个发人的成品目录，
# 私钥混在里面迟早跟着文件夹一起发出去；这是更新链路的信任根，只留本机
KEYDIR="$HOME/.cmsdist"
PRIVATE_KEY="$KEYDIR/ed25519-private.key"
PUBLIC_KEY="$OUT/ed25519-pub.hex"
if [ -f "$PUBLIC_KEY" ]; then
    cp "$PUBLIC_KEY" "$BUILD/previous-ed25519-pub.hex"
fi
mkdir -p "$KEYDIR" "$BUILD"
chmod 700 "$KEYDIR" 2>/dev/null || true
if [ ! -f "$PRIVATE_KEY" ] && [ "$ROTATE_KEY" != 1 ]; then
    echo "✗ 缺签名私钥 ${PRIVATE_KEY}，默认拒绝生成/发布。" >&2
    echo "  确认要建立或轮换信任根后显式运行：bash scripts/dist/package-dist-client.sh --rotate-key" >&2
    echo "  轮换后所有客户端必须重装含新公钥的完整客户端包，旧在线包不会自动信任新钥。" >&2
    exit 1
fi
if [ "$ROTATE_KEY" = 1 ]; then
    OLD_FP="（无旧公钥文件）"
    if [ -f "$PUBLIC_KEY" ]; then
        OLD_FP=$(shasum -a 256 "$PUBLIC_KEY" | awk '{print $1}')
    fi
    echo "  旧公钥文件 ed25519-pub.hex sha256：$OLD_FP" >&2
    echo "  轮换会替换本机信任根；全舰队必须重装完整客户端包才能信任新公钥。" >&2
    if ! IFS= read -r reply < /dev/tty; then
        echo "✗ 无可用交互终端，拒绝轮换。" >&2
        exit 1
    fi
    if [ "$reply" != "ROTATE" ]; then
        echo "  已取消轮换（需精确输入 ROTATE）。" >&2
        exit 1
    fi
fi
# 先校验旧钥，确认后才允许覆盖；临时文件 + rename 避免半把钥匙。
python3 - "$HERE" "$PRIVATE_KEY" "$PUBLIC_KEY" "$BUILD" "$ROTATE_KEY" <<'PY'
import os, sys
here, private, public, build, rotate = sys.argv[1:]
sys.path.insert(0, os.path.join(here, "tools"))
import ed25519
old_pub = None
if os.path.exists(private):
    try:
        seed = bytes.fromhex(open(private, encoding="ascii").read().strip())
    except (OSError, ValueError) as e:
        raise SystemExit(f"✗ 私钥文件损坏：{e}")
    if len(seed) != 32:
        raise SystemExit("✗ 私钥文件损坏：Ed25519 seed 必须为 32 字节")
    old_pub = ed25519._compress(ed25519._scalarmult(
        ed25519._B, ed25519._secret_expand(seed)[0]))
    if os.path.exists(public):
        try:
            recorded = open(public, encoding="ascii").read().strip()
        except OSError as e:
            raise SystemExit(f"✗ 旧公钥文件不可读：{e}")
        if recorded != old_pub.hex():
            raise SystemExit("✗ 旧公钥文件与现有私钥不匹配，拒绝覆盖信任根")
    os.chmod(private, 0o600)
if rotate == "1":
    seed, pub = ed25519.generate_keypair()
    for path, text in ((private + ".new", seed.hex()),
                       (os.path.join(build, "ed25519-pub.hex"), pub.hex())):
        with open(path, "w", encoding="ascii") as f:
            f.write(text)
        os.chmod(path, 0o600)
    os.replace(private + ".new", private)
    print("  （已交互确认并原子生成新密钥对；全舰队需重装信任）")
else:
    with open(os.path.join(build, "ed25519-pub.hex"), "w", encoding="ascii") as f:
        f.write(old_pub.hex())
PY
cp "$BUILD/ed25519-pub.hex" "$PUBLIC_KEY"

echo "==> 2/6 编译 solver + 打包 onefile（solver 按自身指纹缓存，客户端改动不带着抖）"
# solver 的缓存键只含 solver 自己的输入（源码指纹 + 链接参数），**不带 dist_client.py**：
# 捆在一起算的后果是客户端每次改动都重编 solver、字节跟着抖——旧客户端按哈希比对，
# 就会为这份零行为差异烧下载配额（2026-11-07 实测：一台 7 窗把 5 次/时的按 IP 配额
# 烧穿，全部在等 solver 的无意义下载）。客户端侧已有指纹豁免（T83），这里从源头让
# solver 哈希稳定，与 linux solver 的缓存口径（下方 5/6）对齐。
mkdir -p "$CACHE"
printf '%s\n' "SOLVER:$SOLVER_VER | mac:-O2 -DNDEBUG -std=c++17 | win:-O2 -DNDEBUG -std=c++17 -static -s" \
    > "$BUILD/solver_fp"
rm -f "$CACHE/fingerprint" "$CACHE/dist-client"   # 旧捆版缓存键退场，别留半个真话
if [ -f "$CACHE/solver-fp" ] && cmp -s "$CACHE/solver-fp" "$BUILD/solver_fp" \
   && [ -x "$CACHE/solver-expert" ] && [ -f "$CACHE/solver-expert.exe" ]; then
    echo "  solver 源码没变，复用上次构建产物（强制重编：rm -rf ${CACHE}）"
    cp "$CACHE/solver-expert" "$BUILD/solver-expert"
    cp "$CACHE/solver-expert.exe" "$BUILD/solver-expert.exe"
else
    echo "  编译 solver（mac arm64 + win64，指纹 ${SOLVER_VER}）..."
    g++ -O2 -DNDEBUG -std=c++17 -I "$HERE/src" '-DSOLVER_VER="'"$SOLVER_VER"'"' \
        "$HERE/tools/solver.cpp" "$HERE/src/core/Board.cpp" -o "$BUILD/solver-expert"
    # ★ 必须 -static 全静态：裸 g++ 出来的 exe 导入 libstdc++-6.dll / libgcc_s_seh-1.dll，
    #   干净 Windows 上双击就是「找不到 libstdc++-6.dll」系统错误（2026-11-01 Win11 实测，
    #   客户端只能干等那局永远跑不完）。只写 -static-libstdc++ 不够——libstdc++ 静态后
    #   仍拖一个 libwinpthread-1.dll，干净机器一样没有。-static 之后只剩 UCRT+KERNEL32，
    #   那是 Win10/11 自带的。
    x86_64-w64-mingw32-g++ -O2 -DNDEBUG -std=c++17 -I "$HERE/src" '-DSOLVER_VER="'"$SOLVER_VER"'"' \
        -static -s \
        "$HERE/tools/solver.cpp" "$HERE/src/core/Board.cpp" -o "$BUILD/solver-expert.exe"
    # 导入表自检：还留着 mingw 自带 DLL 就中止发版（宁可不发，别发跑不起来的包）
    if command -v x86_64-w64-mingw32-objdump >/dev/null; then
        if x86_64-w64-mingw32-objdump -p "$BUILD/solver-expert.exe" \
                | grep -qE 'DLL Name: (libstdc\+\+-|libgcc_s_|libwinpthread-)'; then
            echo "✗ win solver 仍依赖 mingw 自带 DLL，干净机器上起不来，中止发版" >&2
            exit 1
        fi
        echo "  win solver 导入表自检 OK（只依赖 UCRT + KERNEL32）"
    else
        echo "  ⚠ 没装 x86_64-w64-mingw32-objdump，跳过导入表自检" >&2
    fi
    # 指纹自检：与 CMake 编出来的口径对不上就中止（算法漂移 = 版本归因全错）
    got_ver=$("$BUILD/solver-expert" --version)
    if [ "$got_ver" != "$SOLVER_VER" ]; then
        echo "✗ solver 指纹自检失败（二进制 $got_ver ≠ 计算 ${SOLVER_VER}），中止发版" >&2
        exit 1
    fi

    cp "$BUILD/solver-expert" "$CACHE/solver-expert"
    cp "$BUILD/solver-expert.exe" "$CACHE/solver-expert.exe"
    cp "$BUILD/solver_fp" "$CACHE/solver-fp"
fi

echo "  打包 mac 单文件（solver + 公钥内嵌；onefile 每次现打，反正 py 几乎每次发版都变）..."
python3 -m venv "$BUILD/venv"
# certifi 必须捆：内嵌 Python 的 OpenSSL 默认证书路径是编译机烙进去的（指向构建机的
# CLT 目录），拿到没装 CLT 的 mac 上所有 https 全炸 CERTIFICATE_VERIFY_FAILED
# （2026-11-07 Air 实测）。PyInstaller 见到 certifi 就自动捆 CA 库+运行时钩子设 SSL_CERT_FILE。
# 完整构建依赖闭包来自 requirements-dist.txt；哈希钉在官方 PyPI JSON 发布元数据。
# --require-hashes 是硬闸：任何传递依赖未锁版本/哈希、官方文件被替换都直接失败。
"$BUILD/venv/bin/pip" install --require-hashes -r "$HERE/scripts/dist/requirements-dist.txt"
"$BUILD/venv/bin/python" - "$PYINSTALLER_VER" "$CERTIFI_VER" \
    "$HERE/scripts/dist/requirements-dist.txt" <<'PY'
import importlib.metadata
import sys
from packaging.requirements import Requirement

if sys.argv[1:3] != ["6.22.3", "2026.11.20"]:
    raise SystemExit("保留版本漂移：必须使用 PyInstaller 6.22.3 / certifi 2026.11.20")
expected = {}
for logical in open(sys.argv[3], encoding="utf-8").read().replace("\\\n", " ").splitlines():
    logical = logical.strip()
    if logical and not logical.startswith("#"):
        req = Requirement(logical.split()[0])
        expected[req.name.lower().replace("_", "-")] = req.specifier
for package, spec in expected.items():
    actual = importlib.metadata.version(package)
    if actual not in spec:
        raise SystemExit(f"打包依赖版本不符：{package} {actual} !~= {spec}")
print("  打包依赖哈希安装与全闭包版本核验 OK：" +
      ", ".join(f"{p} {importlib.metadata.version(p)}" for p in sorted(expected)))
PY
mkdir -p "$BUILD/dist"
"$BUILD/venv/bin/pyinstaller" --onefile --name dist-client \
    --add-binary "$BUILD/solver-expert:." \
    --add-data "$BUILD/ed25519-pub.hex:." "$HERE/tools/dist_client.py" \
    --distpath "$BUILD/dist" --workpath "$BUILD/work" --specpath "$BUILD/work" 2>&1 | tail -1
# PyInstaller 产出的 ad-hoc 签名偶发无效——arm64 macOS 上 taskgated 启动即
# SIGKILL（2026-11-01 实测，崩溃报告 CODESIGNING/Taskgated Invalid Signature），
# 而 codesign -f -s - 重签即愈。发版前无条件重签兜底。
# L12（第九轮审计）：去掉 || true——吞掉签名失败等于发未签名二进制；紧跟
# --verify --strict 当硬闸（与 package.sh 的 mac 包口径一致），签不上就中止。
codesign -f -s - "$BUILD/dist/dist-client"
codesign --verify --strict "$BUILD/dist/dist-client" \
    || { echo "✗ codesign --verify 失败 —— 中止发版" >&2; exit 1; }

# 自检对「缓存复用」路径同样生效——缓存里也可能存着上次自检漏网时攒下的坏产物。
if ! "$BUILD/dist/dist-client" --help > /dev/null 2>&1; then
    echo "✗ onefile 自检失败（--help 无法运行，疑似签名/打包损坏），中止发版" >&2
    exit 1
fi
echo "  onefile 自检 OK"

echo "==> 3/6 制作 macOS dmg"
mkdir -p "$BUILD/dmg"
cp "$BUILD/dist/dist-client" "$BUILD/dmg/"
# 散装副本必须 rm 后再拷：cp 对已存在目标是原地覆写（同 inode），若此刻有
# 客户端窗口正从这份文件跑，vnode 字节被换 → macOS 永久判死该 inode，之后
# 谁 exec 谁 137（2026-11-01「每次自动更新必出问题」根因，见 dist_client 防呆）
rm -f "$OUT/dist-client"
cp "$BUILD/dist/dist-client" "$OUT/dist-client"   # 散装副本同步更新（本机直接跑用）
cp "$OUT/使用说明.txt" "$OUT/SOURCES.txt" "$OUT/LICENSE-AGPL.txt" "$BUILD/dmg/"
rm -f "$OUT/cmsdist-client-macOS.dmg"
hdiutil create -volname "cmsdist 客户端" -srcfolder "$BUILD/dmg" -ov -format UDZO \
    "$OUT/cmsdist-client-macOS.dmg" > /dev/null

echo "==> 4/6 制作 Windows 免安装 zip"
mkdir -p "$BUILD/win/cmsdist-client"
# embeddable Python 是全脚本唯一的对外下载，而 curl 原来没带超时：链路一抽风
# （和 github.com:443 同款间歇不通）就挂在 4/6 永远等下去（2026-11-04 实测）。
# 缓存到 ~/.cmsdist/download-cache：命中不联网；真要下载给足超时与重试，
# 失败把「手动放一份到哪」说清楚再退，不许静默挂死。
PYEMBED_ZIP="$HOME/.cmsdist/download-cache/python-$PYEMBED_VER-embed-amd64.zip"
mkdir -p "$(dirname "$PYEMBED_ZIP")"
if [ ! -s "$PYEMBED_ZIP" ] || ! unzip -tq "$PYEMBED_ZIP" > /dev/null 2>&1; then
  echo "  ⬇ 下载 embeddable Python ${PYEMBED_VER}（缓存到 ${PYEMBED_ZIP}，之后不再联网）…"
  if ! curl -fsSL --connect-timeout 15 --max-time 900 --retry 2 --retry-connrefused \
       -o "$PYEMBED_ZIP.part" \
       "https://www.python.org/ftp/python/$PYEMBED_VER/python-$PYEMBED_VER-embed-amd64.zip"; then
    rm -f "$PYEMBED_ZIP.part"
    echo "  ✗ embeddable Python 下载失败：python.org 这会儿连不通（间歇被墙，和 github 一样）。" >&2
    echo "    用别的网络下载这份 zip 放到 $PYEMBED_ZIP 再重跑即可，不必本机联网：" >&2
    echo "    https://www.python.org/ftp/python/$PYEMBED_VER/python-$PYEMBED_VER-embed-amd64.zip" >&2
    exit 1
  fi
  mv "$PYEMBED_ZIP.part" "$PYEMBED_ZIP"
else
  echo "  复用缓存的 embeddable Python ${PYEMBED_VER}"
fi
# 哈希闸（2026-11-13 审计 [中]）：不管刚下载还是复用缓存，进包前都验一次——
# CRC 只证 zip 没坏，不证字节没被换。对不上就死，绝不把来路不明的解释器打进分发包。
echo "$PYEMBED_SHA256  $PYEMBED_ZIP" | shasum -a 256 -c - > /dev/null \
    || { echo "  ✗ embeddable Python sha256 不符！下载/缓存被污染，拒绝进包。" >&2
         echo "    删掉 $PYEMBED_ZIP 换可信网络重新打包；若官方哈希变了，重新钉 PYEMBED_SHA256。" >&2
         exit 1; }
cp "$PYEMBED_ZIP" "$BUILD/pyembed.zip"
unzip -q "$BUILD/pyembed.zip" -d "$BUILD/win/cmsdist-client"
cp "$HERE/tools/dist_client.py" "$HERE/tools/ed25519.py" "$BUILD/win/cmsdist-client/"
cp "$BUILD/solver-expert.exe" "$BUILD/ed25519-pub.hex" "$BUILD/win/cmsdist-client/"
cp "$OUT/使用说明.txt" "$OUT/SOURCES.txt" "$OUT/LICENSE-AGPL.txt" "$BUILD/win/cmsdist-client/"
# bat 里要输出中文提示，而中文 Windows 的 cmd 默认是 GBK 编码——
# UTF-8 存盘的 bat 中文必乱码，所以这里写 UTF-8 再 iconv 转成 GBK 落盘。
# 注意布局：embeddable Python 解压成平级（python.exe 就在 cmsdist-client
# 根目录，没有 python\ 子目录），bat 必须按平级找——写成 python\python.exe
# 会必报「系统找不到指定的路径」（2026-10-31 Win10 实测踩过）。自检兜底。
printf '@echo off\r\ncd /d "%%~dp0"\r\nif not exist "python.exe" (\r\n    echo 没找到 python.exe：解压不完整，请把整个 zip 重新完整解压后再运行。\r\n    pause\r\n    exit /b 1\r\n)\r\nif not exist "solver-expert.exe" (\r\n    echo 没找到 solver-expert.exe：解压不完整，请把整个 zip 重新完整解压后再运行。\r\n    pause\r\n    exit /b 1\r\n)\r\npython.exe dist_client.py\r\npause\r\n' \
    | iconv -f UTF-8 -t GBK > "$BUILD/win/cmsdist-client/开始跑分.bat"
printf '@echo off\r\ncd /d "%%~dp0"\r\npython.exe dist_client.py --detach\r\npause\r\n' \
    | iconv -f UTF-8 -t GBK > "$BUILD/win/cmsdist-client/后台跑分.bat"
printf '@echo off\r\ncd /d "%%~dp0"\r\npython.exe dist_client.py --stop\r\npause\r\n' \
    | iconv -f UTF-8 -t GBK > "$BUILD/win/cmsdist-client/停止跑分.bat"
rm -f "$OUT/cmsdist-client-win64.zip"
# 不用系统 zip：mac 的 Info-ZIP 按 UTF-8 存文件名，却不置 UTF-8 标记（通用位 bit 11），
# Windows 资源管理器只能按本地代码页猜——中文 Windows 上「使用说明.txt」解出来变成
# 「浣跨敤璇存槑.txt」、「停止跑分.bat」变成「鍋滄…㈣窇鍒….bat」（2026-11-01 Win11 实测）。
# Python 的 zipfile 对非 ASCII 名字一定置 bit 11，解压端就能认。bat 里只调 python.exe
# 这些 ASCII 名字，所以此前那串乱码只影响肉眼辨认、不影响运行。
python3 - "$BUILD/win" "$OUT/cmsdist-client-win64.zip" <<'EOF'
import os, sys, zipfile
src, dst = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
    for root, dirs, files in os.walk(os.path.join(src, "cmsdist-client")):
        dirs.sort()
        rel = os.path.relpath(root, src)
        if rel != ".":
            z.write(root, rel + "/")
        for f in sorted(files):
            z.write(os.path.join(root, f), os.path.relpath(os.path.join(root, f), src))
EOF

echo "==> 5/6 Linux 免安装包 tar.gz（solver 借 ECS 编译，缓存复用）"
LINUX_OK=0
LINUX_SOLVER="$CACHE/solver-expert-linux"
LINUX_WANT="$SOLVER_VER -DNDEBUG +static-libgcc +static-libstdc++"
if [ -f "$LINUX_SOLVER" ] \
   && printf '%s' "$LINUX_WANT" | cmp -s - "$CACHE/solver-expert-linux.ver" 2>/dev/null; then
    LINUX_OK=1
    echo "  复用缓存的 linux solver（指纹一致）"
else
    echo "  在 ECS 上编译 linux solver（g++ 没装会顺手 apt 装）…"
    # 信任边界（2026-11-25 第八轮审计 H-2）：编译发生在生产 ECS = 签名权威延伸到
    # 那台机器的 g++ 工具链。源码每次现传、目录现建，/tmp 残留不是攻击面；根在
    # ECS 系统本身。详见 docs/分布式跑分cmsdist.md「信任边界」段（按「接受+写明」处置）。
    # 按仓库相对路径整棵 tar 过去：solver.cpp 里是 "solver/…"/"core/…" 带目录的
    # include，拍平上传会找不到头（Board.h 还依赖 Cell/Rng/ComplexMath/Difficulty）
    LINUX_SRCS="tools/solver.cpp src/core/Board.cpp src/core/Board.h src/core/Cell.h \
        src/core/Rng.h src/core/ComplexMath.h src/core/Difficulty.h src/solver/SolverEngine.h \
        src/solver/NNForward.h"
    if ssh -p "${CMS_SSH_PORT}" "${CMS_HOST}" \
        "command -v g++ >/dev/null || apt-get install -y g++ >/dev/null; rm -rf /tmp/cmsdist-build && mkdir -p /tmp/cmsdist-build" \
        && tar -C "$HERE" --no-xattrs -czf "$BUILD/linux-src.tgz" $LINUX_SRCS \
        && cat "$BUILD/linux-src.tgz" | ssh -p "${CMS_SSH_PORT}" "${CMS_HOST}" "tar -xzf - -C /tmp/cmsdist-build" \
        && ssh -p "${CMS_SSH_PORT}" "${CMS_HOST}" \
        "g++ -O2 -DNDEBUG -std=c++17 -I /tmp/cmsdist-build/src '-DSOLVER_VER=\"$SOLVER_VER\"' \
            -static-libgcc -static-libstdc++ \
            /tmp/cmsdist-build/tools/solver.cpp /tmp/cmsdist-build/src/core/Board.cpp \
            -o /tmp/cmsdist-build/solver-expert && /tmp/cmsdist-build/solver-expert --version" \
        > "$BUILD/linux-ver" \
        && [ "$(cat "$BUILD/linux-ver")" = "$SOLVER_VER" ]; then
        scp -P "${CMS_SSH_PORT}" "${CMS_HOST}:/tmp/cmsdist-build/solver-expert" "$LINUX_SOLVER"
        # .ver 里带上链接参数与禁断言旗标：只改参数时源码指纹不变，光比指纹会复用旧产物。
        # 比较侧（LINUX_WANT）与这里必须逐字同串，漏一词缓存就永不命中、每次都在 ECS 重编。
        printf '%s' "$SOLVER_VER -DNDEBUG +static-libgcc +static-libstdc++" > "$CACHE/solver-expert-linux.ver"
        LINUX_OK=1
    else
        echo "  ⚠ ECS 编译失败/不可达，跳过 Linux 包（mac/win 照常发版）"
    fi
fi
if [ "$LINUX_OK" = 1 ]; then
    # manifest 段按 $BUILD/solver-expert-linux 取 hash，缓存/新编都要先拷进来
    cp "$LINUX_SOLVER" "$BUILD/solver-expert-linux"
    mkdir -p "$BUILD/linux/cmsdist-client"
    cp "$HERE/tools/dist_client.py" "$HERE/tools/ed25519.py" \
       "$BUILD/ed25519-pub.hex" "$OUT/使用说明.txt" "$OUT/SOURCES.txt" \
       "$OUT/LICENSE-AGPL.txt" "$BUILD/linux/cmsdist-client/"
    cp "$LINUX_SOLVER" "$BUILD/linux/cmsdist-client/solver-expert"
    cat > "$BUILD/linux/cmsdist-client/启动跑分.sh" <<'EOS'
#!/bin/bash
cd "$(dirname "$0")" || exit 1
if [ ! -f solver-expert ] || [ ! -f dist_client.py ]; then
    echo "文件不齐：请把整个 cmsdist-client 文件夹完整解压后再运行（别单独把脚本拖出来）。"
    read -r -p "按回车退出…" _
    exit 1
fi
if ! command -v python3 >/dev/null 2>&1; then
    echo "没找到 python3：先安装（Ubuntu：sudo apt install python3），再重新运行。"
    read -r -p "按回车退出…" _
    exit 1
fi
chmod +x solver-expert 2>/dev/null
exec python3 dist_client.py
EOS
    cat > "$BUILD/linux/cmsdist-client/后台跑分.sh" <<'EOS'
#!/bin/bash
cd "$(dirname "$0")" || exit 1
exec python3 dist_client.py --detach
EOS
    cat > "$BUILD/linux/cmsdist-client/停止跑分.sh" <<'EOS'
#!/bin/bash
cd "$(dirname "$0")" || exit 1
python3 dist_client.py --stop
read -r -p "按回车退出…" _
EOS
    chmod +x "$BUILD/linux/cmsdist-client/solver-expert" \
             "$BUILD/linux/cmsdist-client/启动跑分.sh" \
             "$BUILD/linux/cmsdist-client/后台跑分.sh" \
             "$BUILD/linux/cmsdist-client/停止跑分.sh"
    rm -f "$OUT/cmsdist-client-linux64.tar.gz"
    # --no-xattrs：别让 bsdtar 把 xattr 打进 pax 头。实测（18:38 那份包）光加
    # COPYFILE_DISABLE=1 挡不住——9 个成员仍带 com.apple.provenance /
    # com.apple.lastuseddate，收件端在 macOS 解包会原样落回文件上，这种文件夹再被
    # 拷进云盘/WebDAV 这类非 Apple 卷时，Finder 会给每个文件补一个 ._xxx 侧车，
    # Linux 里看就是一堆 163 字节的乱码文件。COPYFILE_DISABLE 管的是 AppleDouble
    # 分叉，两个都留着才干净。
    COPYFILE_DISABLE=1 tar --no-xattrs -czf "$OUT/cmsdist-client-linux64.tar.gz" \
        -C "$BUILD/linux" cmsdist-client
fi

echo "==> 6/6 签名 manifest"
# 上传的：mac onefile 本体、dist_client.py、solver-expert.exe（win 更新用）、
# solver-expert-linux（linux 更新用，仅 LINUX_OK）、manifest
cd "$HERE"
LINUX_OK=$LINUX_OK SOLVER_VER="$SOLVER_VER" python3 - "$BUILD" <<'EOF'
import sys, json, time, base64, hashlib, os
build = sys.argv[1]
here = os.getcwd()
sys.path.insert(0, os.path.join(here, "tools"))
import ed25519

def sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()

files = {
    "macos-bin":    {"sha256": sha(build + "/dist/dist-client"),
                     "file": "/client/file/dist-client-macos"},
    "win64-py":     {"sha256": sha(here + "/tools/dist_client.py"),
                     "file": "/client/file/dist_client.py"},
    "win64-ed25519": {"sha256": sha(here + "/tools/ed25519.py"),
                      "file": "/client/file/ed25519.py"},
    "solver-win64": {"sha256": sha(build + "/solver-expert.exe"),
                     "file": "/client/file/solver-expert.exe"},
    # NN 学生权重：solver --model nn 按 hash 认，缺了宁可 exit 也不静默回老师
    "nn-weights":   {"sha256": sha(here + "/assets/nn/student.cnnw"),
                     "file": "/client/file/student.cnnw"},
}
if os.environ.get("LINUX_OK") == "1":
    # linux 更新链路：dist_client.py 与 win 共用服务器上同一份（内容相同），
    # 只有 solver 是 linux 专属二进制
    files["linux64-py"] = {"sha256": sha(here + "/tools/dist_client.py"),
                           "file": "/client/file/dist_client.py"}
    files["linux64-ed25519"] = {"sha256": sha(here + "/tools/ed25519.py"),
                                "file": "/client/file/ed25519.py"}
    files["solver-linux64"] = {"sha256": sha(build + "/solver-expert-linux"),
                               "file": "/client/file/solver-expert-linux"}
man = {"ver": int(time.time()), "files": files,
       # 这份二进制是哪个源码指纹编出来的——ctlui「求解器版本 · 已发布」读它。
       # 故意放在签名 payload 之外：老客户端只签 ver+files 两段，把它签进去
       # 会让在跑的旧包当场验签失败、从此不再更新。
       "solver_ver": os.environ["SOLVER_VER"]}
payload = json.dumps({"ver": man["ver"], "files": files},
                     sort_keys=True, separators=(",", ":")).encode()
seed = bytes.fromhex(open(os.path.expanduser("~/.cmsdist/ed25519-private.key")).read().strip())
man["sig"] = base64.b64encode(ed25519.sign(seed, payload)).decode()
assert ed25519.verify(ed25519._compress(ed25519._scalarmult(ed25519._B, ed25519._secret_expand(seed)[0])),
                      base64.b64decode(man["sig"]), payload), "自验签失败"
out = os.path.join(build, "manifest.json")
open(out, "w").write(json.dumps(man, ensure_ascii=False))
print("  manifest: ver=%d, solver=%s, macos=%s…" %
      (man["ver"], man["solver_ver"], files["macos-bin"]["sha256"][:12]))
EOF
cp "$BUILD/manifest.json" "$OUT/manifest.json"
# 新清单是本地生成的信任输入；JSON/结构/签名任何损坏都独立报错并以 3 退出，
# 不让错误清单进入后续发布闸。
if ! python3 - "$BUILD/manifest.json" "$BUILD/ed25519-pub.hex" "$HERE/tools" <<'PY'
import base64, hashlib, json, os, sys
try:
    man = json.load(open(sys.argv[1], encoding="utf-8"))
    if not isinstance(man, dict) or type(man.get("ver")) is not int or man["ver"] < 0:
        raise ValueError("ver 必须是非负整数")
    files = man.get("files")
    if not isinstance(files, dict) or not files:
        raise ValueError("files 必须是非空对象")
    for key, entry in files.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            raise ValueError("文件条目必须是对象")
        digest, path = entry.get("sha256"), entry.get("file")
        if (not isinstance(digest, str) or len(digest) != 64
                or any(c not in "0123456789abcdef" for c in digest)):
            raise ValueError(f"{key}: sha256 非法")
        if (not isinstance(path, str) or not path.startswith("/client/file/")
                or path.endswith("/") or "\\" in path
                or any(part in ("", ".", "..") for part in path.split("/")[3:])):
            raise ValueError(f"{key}: 发布路径非法")
    sig = man.get("sig")
    if not isinstance(sig, str):
        raise ValueError("缺 sig")
    raw = base64.b64decode(sig, validate=True)
    if len(raw) != 64:
        raise ValueError("签名长度错误")
    payload = json.dumps({"ver": man["ver"], "files": files},
                         sort_keys=True, separators=(",", ":")).encode()
    sys.path.insert(0, sys.argv[3])
    import ed25519
    pub = bytes.fromhex(open(sys.argv[2], encoding="ascii").read().strip())
    if len(pub) != 32 or not ed25519.verify(pub, raw, payload):
        raise ValueError("Ed25519 自验签失败")
except Exception as e:
    print(f"✗ 新 manifest JSON/结构/签名无效：{e}", file=sys.stderr)
    raise SystemExit(3)
PY
then
    exit 3
fi
if [ "$PUSH" = 1 ]; then
    SSH="ssh ${CMS_HOST} -p ${CMS_SSH_PORT}"
    $SSH "mkdir -p /var/lib/cmsdist/client && chown cmsgate:cmsgate /var/lib/cmsdist/client"
    # 发布闸：旧 manifest 必须能解析、结构合法且用上一把公钥验签；损坏/缺签名/
    # 信任根变化一律全量重发。文件比较同时钉 key、目标路径与 sha256，不能只比哈希。
    SAME=2
    if $SSH "cat /var/lib/cmsdist/client/manifest.json 2>/dev/null" > "$BUILD/remote-manifest.json" 2>/dev/null; then
        python3 - "$BUILD/manifest.json" "$BUILD/remote-manifest.json" \
            "$BUILD/previous-ed25519-pub.hex" "$BUILD/ed25519-pub.hex" "$HERE/tools" <<'PY' && SAME=0 || SAME=$?
import base64, json, os, sys
try:
    new = json.load(open(sys.argv[1], encoding="utf-8"))
    old = json.load(open(sys.argv[2], encoding="utf-8"))
    if not isinstance(old, dict) or type(old.get("ver")) is not int:
        raise ValueError("旧 manifest 结构损坏")
    nf, of = new["files"], old.get("files")
    if not isinstance(nf, dict) or not isinstance(of, dict):
        raise ValueError("旧 manifest files 损坏")
    for key, entry in of.items():
        if (not isinstance(entry, dict)
                or not isinstance(entry.get("sha256"), str)
                or not isinstance(entry.get("file"), str)):
            raise ValueError("旧 manifest 文件条目损坏")
    payload = json.dumps({"ver": old["ver"], "files": of},
                         sort_keys=True, separators=(",", ":")).encode()
    sig = base64.b64decode(old["sig"], validate=True)
    old_pub = bytes.fromhex(open(sys.argv[3], encoding="ascii").read().strip())
    new_pub = bytes.fromhex(open(sys.argv[4], encoding="ascii").read().strip())
    if len(old_pub) != 32 or len(new_pub) != 32 or len(sig) != 64:
        raise ValueError("旧公钥或签名长度错误")
    sys.path.insert(0, sys.argv[5])
    import ed25519
    if old_pub != new_pub or not ed25519.verify(old_pub, sig, payload):
        raise ValueError("旧 manifest 验签失败或信任根已轮换")
    if nf != of:
        raise ValueError("文件集合/路径/哈希变化")
except Exception:
    raise SystemExit(2)
raise SystemExit(0 if old.get("solver_ver") == new.get("solver_ver") else 1)
PY
    fi
    if [ "$SAME" = 0 ]; then
        echo "  内容与线上一致，跳过发布（ver 不动，客户端完全无感）"
    else
        if [ "$SAME" != 1 ]; then
            echo "  旧清单损坏/验签失败或文件变化，全量重发"
            scp -P "${CMS_SSH_PORT}" "$BUILD/dist/dist-client" ${CMS_HOST}:/var/lib/cmsdist/client/dist-client-macos
            scp -P "${CMS_SSH_PORT}" "$HERE/tools/dist_client.py" ${CMS_HOST}:/var/lib/cmsdist/client/dist_client.py
            scp -P "${CMS_SSH_PORT}" "$HERE/tools/ed25519.py" ${CMS_HOST}:/var/lib/cmsdist/client/ed25519.py
            scp -P "${CMS_SSH_PORT}" "$BUILD/solver-expert.exe" ${CMS_HOST}:/var/lib/cmsdist/client/solver-expert.exe
            scp -P "${CMS_SSH_PORT}" "$HERE/assets/nn/student.cnnw" ${CMS_HOST}:/var/lib/cmsdist/client/student.cnnw
            if [ "$LINUX_OK" = 1 ]; then
                scp -P "${CMS_SSH_PORT}" "$CACHE/solver-expert-linux" \
                    ${CMS_HOST}:/var/lib/cmsdist/client/solver-expert-linux
            fi
        else
            echo "  文件与线上一致，只补推 manifest（新增字段，客户端不会重下）"
        fi
        scp -P "${CMS_SSH_PORT}" "$BUILD/manifest.json" ${CMS_HOST}:/var/lib/cmsdist/client/manifest.json
        $SSH "chown cmsgate:cmsgate /var/lib/cmsdist/client/* && curl -fsS -m 5 http://127.0.0.1:7120/client/manifest > /dev/null"
    fi
    # 无论全量发布、只补 manifest，还是完全跳过，都从 SSH 回读线上 manifest 和
    # 它引用的每一个文件，逐项重算 sha256；任何缺文件/内容不符/清单不一致均非零退出。
    EXPECTED_B64=$(base64 < "$BUILD/manifest.json" | tr -d '\n')
    # 远端 python 必须走 stdin：写成 $SSH "python3 -c '…'" 时，代码里的双引号
    # （root = "…"、man["files"]、entry["sha256"]）会被本地 shell 先剥掉——外层已经是
    # 双引号串——远端收到 root = /var/lib/cmsdist/client 直接 SyntaxError，于是每次
    # 发版都以「发布后校验失败」退出 1，而发布本身早已完成（2026-12-08 实测）。
    cat > "$BUILD/verify-remote.py" <<'PY'
import base64, hashlib, json, os, sys
root = "/var/lib/cmsdist/client"
try:
    expected = base64.b64decode(sys.argv[1], validate=True)
    with open(os.path.join(root, "manifest.json"), "rb") as f:
        remote_raw = f.read()
    if remote_raw != expected:
        raise ValueError("远端 manifest 与本地签名 manifest 不一致")
    man = json.loads(remote_raw)
    for key, entry in man["files"].items():
        rel = entry["file"][len("/client/file/"):]
        path = os.path.realpath(os.path.join(root, rel))
        if os.path.commonpath((root, path)) != root:
            raise ValueError(key + ": 远端路径越界")
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        if h.hexdigest() != entry["sha256"]:
            raise ValueError(key + ": sha256 不符")
    print("  发布回读对账 OK：%d 个文件" % len(man["files"]))
except Exception as e:
    print("  ✗ 发布回读对账失败：%s" % e, file=sys.stderr)
    raise SystemExit(1)
PY
    if ! $SSH "python3 - '$EXPECTED_B64'" < "$BUILD/verify-remote.py"; then
        echo "✗ 发布后校验失败，停止（不得视为发布成功）" >&2
        exit 1
    fi
    echo "  ✅ 已发布并对账，客户端将在任务边界自动更新"
else
    echo "  （--no-push：打包完成，未发布。手动发布：scp manifest.json 等文件到 /var/lib/cmsdist/client/）"
fi

echo
echo "✅ 成品包已更新："
ls -la "$OUT" | grep -E 'cmsdist-client|^d' | head -8
