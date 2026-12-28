cmake_minimum_required(VERSION 3.16)
project(minesweeper_wasm LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

# ⚠ 这份文件只描述**真正在用**的那条 wasm 链，与 scripts/web/build-solver-wasm.sh 等价。
#   第九轮审计 L21（2026-11-26）：原来这里写的是 `src/main.cpp` + EXPORT_NAME=
#   MinesweeperModule —— 那是 docs/项目结构说明.md 里说明的「休眠的整游戏 wasm 路线」，
#   从没接进页面（页面用的桥是 web/ts/wasm_stub.ts，纯 TS）。照旧文件重建出来的
#   web/dist/solver.js 里没有 msProbExact，T 键概率图当场是死的，且一声不响。
#   现在两个入口对齐：日常照脚本跑（`bash scripts/web/build-solver-wasm.sh`，需要 emsdk
#   在 PATH），要 CMake 就 `emcmake cmake -S web -B web/build-wasm && cmake --build web/build-wasm`。
#
#   想复活整游戏 wasm 路线（main.cpp + embind）：那是另一份 target，别把它塞回下面这条——
#   页面加载的是 solver.js 的文件名与 SolverModule 这个名字，两者都是契约。

# 精确 solver 模块：只导出 msProbExact，由 web/ts/solverworker.ts 在 worker 里懒加载。
add_executable(solver_wasm
    ${CMAKE_CURRENT_SOURCE_DIR}/src/solver_api.cpp
    ${CMAKE_CURRENT_SOURCE_DIR}/../src/core/Board.cpp
)

target_include_directories(solver_wasm PRIVATE
    ${CMAKE_CURRENT_SOURCE_DIR}/../src
)

set_target_properties(solver_wasm PROPERTIES
    OUTPUT_NAME "solver"      # 产物 = web/dist/solver.js + solver.wasm
    SUFFIX ".js"
)

# 逐项与 build-solver-wasm.sh 的 em++ 命令行对应（改一处两处都要改）。
target_compile_options(solver_wasm PRIVATE -O3)
target_link_options(solver_wasm PRIVATE
    -O3
    -sMODULARIZE=1
    -sEXPORT_NAME=SolverModule
    -sALLOW_MEMORY_GROWTH=1
    -sENVIRONMENT=worker
    -sFILESYSTEM=0
    "-sEXPORTED_RUNTIME_METHODS=[\"ccall\",\"HEAPU16\",\"HEAPF32\",\"HEAPU8\"]"
    "-sEXPORTED_FUNCTIONS=[\"_msProbExact\",\"_malloc\",\"_free\"]"
    --no-entry
)

# 产物直接落 web/dist/（deploy-web.sh 从那里取）。
set_target_properties(solver_wasm PROPERTIES
    RUNTIME_OUTPUT_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR}/dist
)
