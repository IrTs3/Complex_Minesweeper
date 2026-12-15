#!/bin/bash
# 把精确 solver（SolverEngine 全管线）编成网页端专用的小 wasm 模块。
# 与 web/src/main.cpp（休眠的整游戏 wasm 路线）无关：本模块只导出 msProbExact，
# 游戏逻辑仍是纯 TS 的 wasm_stub，T 键概率图才懒加载本模块。
#
# 依赖 emsdk（~/emsdk）。产物落 web/dist/：solver.js + solver.wasm。
set -e
cd "$(dirname "$0")/../.."

EMSDK="${EMSDK:-$HOME/emsdk}"
[ -d "$EMSDK" ] || { echo "缺 emsdk（${EMSDK}）：git clone + ./emsdk install latest" >&2; exit 1; }
export PATH="$EMSDK/upstream/emscripten:$PATH"
command -v em++ >/dev/null || { echo "em++ 不在 PATH（先 $EMSDK/emsdk activate latest）" >&2; exit 1; }
# em++ 的 shim 找 python 解释器：EMSDK_PYTHON 没导就抓 PATH 上的 python3 —— macOS 上
# 那常是 Xcode 自带的 3.9（emscripten 要 ≥3.10，直接崩），版本钉死检查只会报出
# 「实际版本为空」这种看不出原因的红。emsdk 自带捆绑 python（$EMSDK/python/*/bin），
# 调用方没导就兜一把（2026-12-04 部署实案）。
if [ -z "${EMSDK_PYTHON:-}" ]; then
  _bundled_py="$(command ls -d "$EMSDK"/python/*/bin/python3 2>/dev/null | head -1)"
  [ -n "$_bundled_py" ] && [ -x "$_bundled_py" ] && export EMSDK_PYTHON="$_bundled_py"
fi
EMCC_PIN="6.0.12 (5488e0871d46d19a3209988190fa6a653126256f)"
EMCC_ACTUAL="$(em++ --version 2>/dev/null | head -1)"
case "$EMCC_ACTUAL" in
  *" $EMCC_PIN") ;;
  *) echo "Emscripten 版本不符：需要 ${EMCC_PIN}，实际 ${EMCC_ACTUAL}" >&2; exit 1 ;;
esac

mkdir -p web/dist
echo "==> em++ $EMCC_ACTUAL"
em++ -O3 -std=c++20 -Isrc \
    web/src/solver_api.cpp src/core/Board.cpp \
    -o web/dist/solver.js \
    -s MODULARIZE=1 \
    -s EXPORT_NAME=SolverModule \
    -s ALLOW_MEMORY_GROWTH=1 \
    -s ENVIRONMENT=worker \
    -s FILESYSTEM=0 \
    -s EXPORTED_RUNTIME_METHODS='["ccall","HEAPU16","HEAPF32","HEAPU8"]' \
    -s EXPORTED_FUNCTIONS='["_msProbExact","_malloc","_free"]' \
    --no-entry

# 清单只覆盖本次编译的两个产物；deploy-web 同步后会在远端 dist/ 原目录复核。
( cd web/dist && shasum -a 256 solver.js solver.wasm > SHA256SUMS-solver.txt )

echo "==> 产物："
ls -l web/dist/solver.js web/dist/solver.wasm web/dist/SHA256SUMS-solver.txt
