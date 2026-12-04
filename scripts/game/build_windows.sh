#!/usr/bin/env bash
# 在 macOS 上交叉编译出 Windows x64 版本（MinGW-w64 + 静态 SFML/freetype）
#
#   brew install mingw-w64     # 只需装一次
#   ./build_windows.sh         # 或直接双击 打包Windows.command
#   FORCE_REBUILD=1 ./build_windows.sh  # 仍验归档，但强制干净重建依赖与游戏本体
#
# 产物：dist/ComplexMinesweeper-win64/
#         ComplexMinesweeper.exe   单文件，只依赖 Windows 自带 DLL
#         assets/                  背景图与字体（必须和 exe 放一起）
#         使用说明-Windows.txt
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"

SFML_VER="3.0.2"
FT_VER="2.15.0"
# ---- 供应链锚点（安全）----
# 钉住仓库 third_party/ tarball 的 sha256；本地已有也每次先验。SFML 保留 vendored
# 解包树，FreeType 只跟踪 Savannah 官方 release 归档。任何下载产物（包括 ghproxy
# 镜像——存在被投毒的现实攻击场景：镜像被黑或大陆链路 DNS 污染，带后门源码会被
# 无感知编进 win64.exe 随包分发）必须哈希一致才使用，否则删除并尝试下一个来源；
# 全部失败则终止。解包树与已安装 prefix 另走下面的摘要链，不能因归档正确就跳过
# 对现存构建物的验证。
# 2026-11-28：FreeType 改用 Savannah 官方 release 归档 2.15.0（不是 GitHub
# 自动归档，避免两者字节不同）。哈希由官方 master 下载后实算；tag
# VER-2-15-0 -> 37515cf56ba3349656049edbed89ffc6f6466f2d，归档源码/ChangeLog
# 已核实含 5a280ec（TT_Get_Var_Design 清零多余坐标）与 f3ca71c（CID 子程序
# 重叠上限）；2.14.2 两者均无。SFML 3.1.0 的 stb_image 与 3.0.2 完全相同
# （v2.30，sha256 594c2fe3…4200b3），故不盲升；GIF 仍由 ImageProbe fail-closed。
FT_SHA256="9186627467a616d9a9e3e574748ac0c45fa77398e6364edef3041a8ba8d92f64"    # freetype-2.15.0.tar.gz（Savannah 官方 release）
SFML_SHA256="0034e05f95509e5d3fb81b1625713e06da7b068f210288ce3fd67106f8f46995"   # sfml-3.0.2.tar.gz（GitHub tag 归档）
TP="$ROOT/third_party"
SFML_SRC="$TP/SFML-$SFML_VER"
FT_SRC="$TP/freetype-$FT_VER"
FT_PREFIX="$TP/freetype-win-$FT_VER"   # 带版本号：避免复用 2.14.2 的旧静态库（旧 prefix 原样保留可回滚）
SFML_PREFIX="$TP/sfml-win"
FT_BUILD="$ROOT/build-freetype-win-$FT_VER"
SFML_BUILD="$ROOT/build-sfml-win"
GAME_BUILD="$ROOT/build-win"
DIST="$ROOT/dist/ComplexMinesweeper-win64"
TOOLCHAIN="$ROOT/cmake/mingw-w64-toolchain.cmake"
MINGW="x86_64-w64-mingw32"
JOBS=8

# ---------- 0. 检查工具链 ----------
if ! command -v "$MINGW-g++" >/dev/null 2>&1; then
  echo "❌ 没找到 $MINGW-g++"
  echo "   先装交叉编译器： brew install mingw-w64"
  exit 1
fi
for tool in cmake python3 shasum tar curl; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "❌ 构建缺少工具：$tool" >&2
    exit 1
  fi
done

# ---------- 下载（默认只走直连；镜像必须显式开启；一切来源必须过 sha256）----------
# 为什么镜像默认关闭（2026-10-22）：镜像里被投毒的源码会直接被编进分发的 win64.exe，
# 而下载路径只在「全新机器 / 归档被删」时才走到 —— 恰好是最不该
# 默默信任第三方中转的时刻。要镜像就显式来：ALLOW_MIRROR=1 ./scripts/game/build_windows.sh
# 每次成功下载都会在 third_party/FETCH-LOG.md 留一行（UTC 时间 / 来源 URL / sha256）。
verify_sha() {  # $1=文件 $2=期望哈希
  [ -f "$1" ] && echo "$2  $1" | shasum -a 256 -c - --status 2>/dev/null
}

try_fetch() {  # $1=输出文件 $2=GitHub/Savannah URL $3=sha256 $4=来源前缀（空=直连）
  local out="$1" url="$4$2" sha="$3"
  echo "    尝试 $url"
  if curl -sL --fail --max-time 300 -o "$out" "$url" && verify_sha "$out" "$sha"; then
    echo "    下载成功（哈希校验通过）"
    [ -f "$TP/FETCH-LOG.md" ] || printf '# 第三方源码包下载留痕（UTC 时间 / 来源 URL / sha256）\n' > "$TP/FETCH-LOG.md"
    printf '%s  %s  sha256=%s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$url" "$sha" >> "$TP/FETCH-LOG.md"
    return 0
  fi
  echo "    来源失败或哈希不符，弃用"
  rm -f "$out"
  return 1
}

fetch() {  # $1=输出文件 $2=官方 URL $3=sha256；本地已有也必须先验哈希
  local out="$1" gh="$2" sha="$3"
  if [ -f "$out" ]; then
    if verify_sha "$out" "$sha"; then return 0; fi
    echo "⚠️  本地已存在的 $out 哈希不符（期望 ${sha}），弃用并重新下载"
    rm -f "$out"
  fi
  try_fetch "$out" "$gh" "$sha" "" && return 0
  if [ "${ALLOW_MIRROR:-0}" = "1" ]; then
    for base in "https://ghproxy.net/" "https://gh-proxy.com/"; do
      try_fetch "$out" "$gh" "$sha" "$base" && return 0
    done
  else
    echo "    镜像已默认关闭（源码包投毒会直接编进分发包）。"
    echo "    确认要从第三方中转取：ALLOW_MIRROR=1 $0"
  fi
  echo "❌ 无法获得哈希可信的 ${out}：$gh"
  return 1
}

# ---------- 可信复用（第15轮 P2-2）----------
# 只认「归档哈希 -> 干净解包树摘要 -> 构建参数/工具链 -> 已安装 prefix 摘要」
# 这条链。tarball 正确不等于现存解包树或静态库正确；任一摘要缺失/不符都干净重建。
# 摘要覆盖路径、类型、权限、文件内容与软链目标，不覆盖 mtime；Python 只读文件内容。
# FORCE_REBUILD=1 仍先验 tarball，再强制重解源码、删除 build/prefix 并重编。
tree_digest() {  # $1=目录；输出规范化树摘要
  python3 - "$1" <<'PY'
import hashlib
import os
import stat
import sys

root = os.path.abspath(sys.argv[1])
if not os.path.isdir(root) or os.path.islink(root):
    raise SystemExit("not a real directory")
paths = []
for base, dirs, files in os.walk(root, followlinks=False):
    dirs.sort()
    files.sort()
    paths.extend(os.path.join(base, name) for name in dirs + files)
h = hashlib.sha256()
for path in sorted(paths, key=os.fsencode):
    rel = os.path.relpath(path, root)
    st = os.lstat(path)
    h.update(os.fsencode(rel) + b"\0")
    h.update(str(stat.S_IMODE(st.st_mode)).encode("ascii") + b"\0")
    if stat.S_ISREG(st.st_mode):
        h.update(b"file\0" + str(st.st_size).encode("ascii") + b"\0")
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
    elif stat.S_ISDIR(st.st_mode):
        h.update(b"dir\0")
    elif stat.S_ISLNK(st.st_mode):
        h.update(b"symlink\0" + os.fsencode(os.readlink(path)) + b"\0")
    else:
        raise SystemExit("unsupported file type: " + rel)
print(h.hexdigest())
PY
}

sha256_file() { shasum -a 256 "$1" | cut -d ' ' -f1; }

WORK_TMP=""
cleanup_work() { [ -z "$WORK_TMP" ] || rm -rf "$WORK_TMP"; }
trap cleanup_work EXIT
PREPARED_SOURCE_DIGEST=""

prepare_source() {  # tarball source-dir top-level official-url sha label
  local tarball="$1" source_dir="$2" top="$3" url="$4" sha="$5" label="$6"
  local work clean current
  fetch "$tarball" "$url" "$sha"                 # 无论源码树是否存在都先验归档
  work="$(mktemp -d "${TMPDIR:-/tmp}/cms-${label}-src.XXXXXX")"
  WORK_TMP="$work"
  tar -xzf "$tarball" -C "$work"
  if [ ! -d "$work/$top" ]; then
    echo "❌ $tarball 解包后缺少 $top" >&2
    exit 1
  fi
  clean="$(tree_digest "$work/$top")"
  if [ "${FORCE_REBUILD:-0}" != "1" ] && [ -d "$source_dir" ] && [ ! -L "$source_dir" ] \
     && current="$(tree_digest "$source_dir" 2>/dev/null)" && [ "$current" = "$clean" ]; then
    echo "    源码树摘要一致，复用 $source_dir"
  else
    echo "    源码树缺失/被改写或要求强制重建，干净解包 $source_dir"
    rm -rf "$source_dir"
    mv "$work/$top" "$source_dir"
  fi
  PREPARED_SOURCE_DIGEST="$clean"
  rm -rf "$work"
  WORK_TMP=""
}

# 人可读的 provenance 同时作为缓存键输入；环境白名单覆盖会改变配置/编译结果的项目。
provenance_text() {  # source-digest dependency-digest cmake-args...
  local source_digest="$1" dependency_digest="$2"
  shift 2
  local name value tool tool_path tool_sha arg
  printf 'cache_schema=2\nsource_tree_sha256=%s\ndependency_tree_sha256=%s\nbuild_jobs=%s\n' \
    "$source_digest" "$dependency_digest" "$JOBS"
  for arg in "$@"; do printf 'cmake_arg=%q\n' "$arg"; done
  for name in PATH CC CXX CPPFLAGS CFLAGS CXXFLAGS LDFLAGS AR AS LD RANLIB STRIP WINDRES RC \
              CMAKE_GENERATOR CMAKE_GENERATOR_PLATFORM CMAKE_GENERATOR_TOOLSET \
              CMAKE_MAKE_PROGRAM CMAKE_AR CMAKE_RANLIB CMAKE_C_COMPILER CMAKE_CXX_COMPILER \
              CMAKE_RC_COMPILER CMAKE_SYSTEM_NAME CMAKE_SYSTEM_PROCESSOR CMAKE_SYSROOT \
              CMAKE_FIND_ROOT_PATH CMAKE_PREFIX_PATH PKG_CONFIG_PATH \
              MACOSX_DEPLOYMENT_TARGET SDKROOT; do
    value="$(printenv "$name" 2>/dev/null || true)"
    printf 'env.%s=%q\n' "$name" "$value"
  done
  printf 'toolchain_file_sha256=%s\n' "$(sha256_file "$TOOLCHAIN")"
  for tool in cmake make ninja "$MINGW-gcc" "$MINGW-g++" "$MINGW-ar" \
              "$MINGW-ranlib" "$MINGW-ld" "$MINGW-as" "$MINGW-windres"; do
    if tool_path="$(command -v "$tool" 2>/dev/null)"; then
      if [ -f "$tool_path" ]; then tool_sha="$(sha256_file "$tool_path")"; else tool_sha="non-file"; fi
      printf 'tool.%s.path=%q\ntool.%s.sha256=%s\n' "$tool" "$tool_path" "$tool" "$tool_sha"
    else
      printf 'tool.%s=missing\n' "$tool"
    fi
  done
}

provenance_key() {
  provenance_text "$@" | shasum -a 256 | cut -d ' ' -f1
}

prefix_reusable() {  # build prefix required-file expected-key
  local build="$1" prefix="$2" required="$3" expected="$4" recorded installed
  [ "${FORCE_REBUILD:-0}" != "1" ] || return 1
  [ -d "$build" ] && [ ! -L "$build" ] || return 1
  [ -d "$prefix" ] && [ ! -L "$prefix" ] && [ -f "$required" ] || return 1
  [ -f "$build/.cms-cache-key" ] && [ -f "$build/.cms-prefix-sha256" ] || return 1
  IFS= read -r recorded < "$build/.cms-cache-key" || return 1
  [ "$recorded" = "$expected" ] || return 1
  IFS= read -r recorded < "$build/.cms-prefix-sha256" || return 1
  installed="$(tree_digest "$prefix" 2>/dev/null)" || return 1
  [ "$installed" = "$recorded" ]
}

build_prefix() {  # label src build prefix required source-digest dependency-digest key cmake-args...
  local label="$1" source_dir="$2" build="$3" prefix="$4" required="$5"
  local source_digest="$6" dependency_digest="$7" key="$8"
  shift 8
  echo "    provenance/prefix 校验失败或不存在，干净重建 $label"
  rm -rf "$build" "$prefix"
  cmake -S "$source_dir" -B "$build" "$@" > /dev/null
  cmake --build "$build" -j"$JOBS"
  cmake --install "$build" > /dev/null
  if [ ! -f "$required" ]; then
    echo "❌ $label 安装后缺少 $required" >&2
    exit 1
  fi
  provenance_text "$source_digest" "$dependency_digest" "$@" > "$build/.cms-build-provenance"
  printf '%s\n' "$key" > "$build/.cms-cache-key"
  tree_digest "$prefix" > "$build/.cms-prefix-sha256"
}

mkdir -p "$TP"

# ---------- 1. freetype（SFML 图形模块依赖它）----------
echo "==> 1/5 准备 freetype $FT_VER"
FT_TARBALL="$TP/freetype-$FT_VER.tar.gz"
prepare_source "$FT_TARBALL" "$FT_SRC" "freetype-$FT_VER" \
  "https://download.savannah.gnu.org/releases/freetype/freetype-$FT_VER.tar.gz" \
  "$FT_SHA256" "freetype-$FT_VER"
FT_SOURCE_DIGEST="$PREPARED_SOURCE_DIGEST"
FT_CMAKE_ARGS=(
  -DCMAKE_TOOLCHAIN_FILE="$TOOLCHAIN"
  -DCMAKE_POLICY_VERSION_MINIMUM=3.5
  -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF
  -DFT_DISABLE_ZLIB=ON -DFT_DISABLE_BZIP2=ON -DFT_DISABLE_PNG=ON
  -DFT_DISABLE_HARFBUZZ=ON -DFT_DISABLE_BROTLI=ON
  -DCMAKE_INSTALL_PREFIX="$FT_PREFIX"
)

echo "==> 2/5 交叉编译 freetype（静态，关掉用不到的依赖）"
FT_CACHE_KEY="$(provenance_key "$FT_SOURCE_DIGEST" none "${FT_CMAKE_ARGS[@]}")"
if prefix_reusable "$FT_BUILD" "$FT_PREFIX" "$FT_PREFIX/lib/libfreetype.a" "$FT_CACHE_KEY"; then
  echo "    源码/参数/工具链/prefix 摘要全部匹配，复用 $FT_PREFIX"
else
  build_prefix "freetype $FT_VER" "$FT_SRC" "$FT_BUILD" "$FT_PREFIX" \
    "$FT_PREFIX/lib/libfreetype.a" "$FT_SOURCE_DIGEST" none "$FT_CACHE_KEY" "${FT_CMAKE_ARGS[@]}"
fi

# ---------- 2. SFML ----------
echo "==> 3/5 准备并交叉编译 SFML（静态；首次需要几分钟）"
SFML_TARBALL="$TP/sfml-$SFML_VER.tar.gz"
prepare_source "$SFML_TARBALL" "$SFML_SRC" "SFML-$SFML_VER" \
  "https://github.com/SFML/SFML/archive/refs/tags/$SFML_VER.tar.gz" \
  "$SFML_SHA256" "sfml-$SFML_VER"
SFML_SOURCE_DIGEST="$PREPARED_SOURCE_DIGEST"
FT_PREFIX_DIGEST="$(tree_digest "$FT_PREFIX")"
SFML_CMAKE_ARGS=(
  -DCMAKE_TOOLCHAIN_FILE="$TOOLCHAIN"
  -DCMAKE_POLICY_VERSION_MINIMUM=3.5
  -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF
  -DSFML_USE_SYSTEM_DEPS=ON
  -DCMAKE_PREFIX_PATH="$FT_PREFIX"
  -DSFML_BUILD_EXAMPLES=OFF -DSFML_BUILD_TEST_SUITE=OFF -DSFML_BUILD_DOC=OFF
  -DSFML_BUILD_NETWORK=OFF -DSFML_BUILD_AUDIO=OFF
  -DCMAKE_INSTALL_PREFIX="$SFML_PREFIX"
)

SFML_CACHE_KEY="$(provenance_key "$SFML_SOURCE_DIGEST" "$FT_PREFIX_DIGEST" "${SFML_CMAKE_ARGS[@]}")"
if prefix_reusable "$SFML_BUILD" "$SFML_PREFIX" \
   "$SFML_PREFIX/lib/cmake/SFML/SFMLConfig.cmake" "$SFML_CACHE_KEY"; then
  echo "    源码/参数/工具链/依赖 prefix/prefix 摘要全部匹配，复用 $SFML_PREFIX"
else
  build_prefix "SFML $SFML_VER" "$SFML_SRC" "$SFML_BUILD" "$SFML_PREFIX" \
    "$SFML_PREFIX/lib/cmake/SFML/SFMLConfig.cmake" "$SFML_SOURCE_DIGEST" \
    "$FT_PREFIX_DIGEST" "$SFML_CACHE_KEY" "${SFML_CMAKE_ARGS[@]}"
fi

# ---------- 3. 游戏本体 ----------
echo "==> 4/5 交叉编译复数扫雷"
if [ "${FORCE_REBUILD:-0}" = "1" ]; then
  rm -rf "$GAME_BUILD"
fi

# 应用图标 → build-win/icon.ico（CMakeLists 会把它编进 exe 的资源段）
# ★ Windows 的图标是**编进 exe 里**的，所以这一步必须在 cmake 配置**之前**——
#   图标变了要重跑本脚本才能真正换掉 exe 上的图标。
#   没有它也能编出能跑的 exe，只是没图标。
if [ -f "$ROOT/assets/bg.jpg" ]; then
  echo "    生成 Windows 图标（从 assets/bg.jpg）"
  bash "$ROOT/scripts/game/make_win_icon.sh" "$GAME_BUILD/icon.ico" || \
    echo "    (图标生成失败，继续编 —— 只是没有图标)"
fi

cmake -S "$ROOT" -B "$GAME_BUILD" \
  -DCMAKE_TOOLCHAIN_FILE="$TOOLCHAIN" -DCMAKE_POLICY_VERSION_MINIMUM=3.5 \
  -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_PREFIX_PATH="$FT_PREFIX" \
  -DSFML_DIR="$SFML_PREFIX/lib/cmake/SFML" > /dev/null
cmake --build "$GAME_BUILD" --target minesweeper -j8

# ---------- 4. 组装发布目录 ----------
echo "==> 5/5 组装 dist/ComplexMinesweeper-win64"

# 安全：发布物里不能带 config（个人设置 / 自定义图片 / 本机路径）。
# Win 版运行时把配置写在 exe 同级的 config\ 目录，所以组装前先清掉。
rm -rf "$DIST/config" 2>/dev/null || true
rm -rf "$DIST"
mkdir -p "$DIST"
cp "$GAME_BUILD/minesweeper.exe" "$DIST/ComplexMinesweeper.exe"
cp -R "$ROOT/assets" "$DIST/assets"
# dmg_bg* 仅用于 macOS dmg 安装盘外观，Windows 包不带
rm -f "$DIST/assets/.DS_Store" "$DIST/assets/1.jpg" "$DIST/assets/dmg_bg.png" "$DIST/assets/dmg_bg@2x.png"

cat > "$DIST/使用说明-Windows.txt" <<'NOTE'
================================================================
　复数扫雷  Complex Minesweeper  ·  Windows 版使用说明
================================================================

【怎么运行】
  双击 ComplexMinesweeper.exe 即可。
  注意：assets 文件夹必须和 exe 放在同一层，否则没有背景图和字体。

【系统要求】
  · 64 位 Windows 10 / 11

【基本操作】
  左键单击        翻开格子
  右键单击        弹出标记菜单（+1 / -1 / +i / -i / 清除）
  数字键 1~5      鼠标悬停在盖着的格子上时直接标记（5 = 清除）
  T 键            概率图一次性反看：后台精确求解当前盘面，显示每格含雷
                  概率热力图（悬停看数值，严格 0 标绿色）；任意盘面动作后回落
  标题栏 9x9 等   切换难度；CUSTOM 可自定义行列与雷数
  SEED            复制 / 保存 / 载入"种子"，可以分享同一局；
                  第 4 项 SEED TOOLBOX 把加密种子串解码成 JSON 改数值再加密
  齿轮按钮        设置：换背景图、自定义四种标记与空白格的字符或图标、
                  改格子颜色、双击开格行为与判定毫秒、装饰星光密度与
                  ANIM FX 动效总闸（设置面板分四个页签）
  顶栏滑条        调整背景图透明度（在标题栏/顶栏上，不在右下角）

【怎么算赢】两种方式任选其一
  · 把所有安全格子翻开
  · 或者把所有雷都按正确类型标记出来（不必翻开安全格）

  标题栏的 ±1 / ±i 两枚芯片实时显示实轴 / 虚轴各自
  "还有几颗没被正确标记"（可在表头勾选隐藏计数）。
  提示相同的一团雷允许整体取反（+1↔-1、+i↔-i），统计上一致就算对。
  两种口径均要求标记总数恰好等于雷数，多标或少标均不判胜。

【设置存在哪】
  在 exe 同级的 config 文件夹里（settings.ini 是纯文本，可直接查看修改），
  所以把 exe + assets + config 一起拷走，外观设置会跟着一起走。

【小彩蛋】
  标题栏右下角那个复选框……勾上看看 :)

  祝玩得开心！
================================================================
NOTE

if [ -f "$ROOT/docs/使用说明.txt" ]; then cp "$ROOT/docs/使用说明.txt" "$DIST/使用说明.txt"; fi

# AGPL-3.0 源码指引（许可证合规）：exe 内含 AGPL-3.0 授权的求解器组件
# （src/solver/ 编进 minesweeper.exe），分发二进制须「随附源码或书面说明获取途径」。
SRC_REV=$(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || echo unknown)
cat > "$DIST/SOURCES.txt" <<EOF
本应用的二进制（minesweeper.exe）内含按 GNU Affero General Public License v3.0
（AGPL-3.0）授权的求解器组件（源码路径 src/solver/ 等）；其余代码按 MIT 授权分发。

对应源码仓库：https://github.com/IrTs3/Complex_Minesweeper
打包时源码提交：$SRC_REV
AGPL-3.0 全文见该仓库 src/solver/LICENSE；MIT 全文见该仓库 LICENSE。
第三方动态库与字体的许可全文随包在根目录：LICENSE-SFML.txt（zlib）、
LICENSE-FreeType.txt（FTL）、LICENSE-libpng.txt（PNG）、assets/OFL.txt（OFL 1.1）。
EOF

# 第三方许可文本随包走（zlib/FTL/PNG 三条都是「条款须随分发物」类型，2026-11-26
# 合规补齐）。SFML 用仓库 vendored 原文；FreeType 直接从已跟踪的 2.15.0 tarball
# 取原文（第12轮起不提交解包树）；libpng 从打包机 Homebrew 取。
# 注意：win64.exe 是静态链接 SFML/FreeType/libpng（见 3/5），条款同样要随包。
cp -f "$ROOT/third_party/SFML-3.0.2/license.md" "$DIST/LICENSE-SFML.txt"
tar -xOf "$FT_TARBALL" "freetype-$FT_VER/docs/FTL.TXT" > "$DIST/LICENSE-FreeType.txt"
cp -f /opt/homebrew/opt/libpng/LICENSE "$DIST/LICENSE-libpng.txt"

chmod 644 "$DIST"/*.txt 2>/dev/null || true
ZIP="$ROOT/dist/ComplexMinesweeper-win64.zip"
rm -f "$ZIP"
ditto -c -k --norsrc --keepParent "$DIST" "$ZIP"
# ---- 分发指纹：接收者下载后在 zip 同目录跑  shasum -a 256 -c SHA256SUMS-win64.txt  自验 ----
( cd "$(dirname "$ZIP")" && shasum -a 256 "$(basename "$ZIP")" > "SHA256SUMS-win64.txt" )
cat "$(dirname "$ZIP")/SHA256SUMS-win64.txt"
echo "完成：$DIST"
ls -lh "$DIST"
echo "压缩包：$ZIP"
