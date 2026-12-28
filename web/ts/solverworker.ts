 // SPDX-License-Identifier: AGPL-3.0-only
// 精确概率求解 Worker：WASM solver 跑在独立线程，长盘求解（可达数十秒）不卡渲染与输入。
// classic worker（无 ES import/export，tsc 对无导入文件产出全局脚本）：里面 importScripts
// emscripten 的 MODULARIZE 胶水。协议见 game.ts 的 ProbResultMsg / probRequest。

declare function importScripts(...urls: string[]): void;

const ctx: any = self as any;

interface ProbRequest {
    seq: number;
    cols: number;
    rows: number;
    mines: number;
    rLeft: number;  // 求解池轴剩余（玩家口径：配置−按型旗数，B 裁决 2026-11-12）
    iLeft: number;  // 同上，虚轴
    v: string;      // 构建版本：胶水/wasm 与 worker 同代，击穿旧缓存
    mag: boolean;   // 「总是显示模长」开着 → 约束退到 |z| 圆口径（a 档 2026-11-12）
    grid: Int16Array; // stride 5，见 web/src/solver_api.cpp
}

let modPromise: Promise<any> | null = null;

// MODULARIZE 工厂返回的是 **Promise**（wasm 异步编译），不能同步当实例用——
// 立刻取 _malloc 是 undefined（实测：note「mod._malloc is not a function」）。
async function getMod(v: string): Promise<any> {
    if (!modPromise) {
        const q = v ? '?v=' + encodeURIComponent(v) : '';
        importScripts('solver.js' + q);
        modPromise = (self as any).SolverModule({
            locateFile: (p: string) => p.endsWith('.wasm') ? 'solver.wasm' + q : p
        });
    }
    return modPromise;
}

ctx.onmessage = async (ev: MessageEvent) => {
    const req = ev.data as ProbRequest;
    try {
        // 入口校验（第21轮审计 D2 加固）：规格钳制在种子解析层（≤300 且 ≤40000 格），
        // 但 worker 是对外消息面，凡是不经种子解析的调用方（将来接别的前端）都能直达
        // 这里——cols/rows 在 malloc 之前按 WASM 硬上限 50×30 收口，grid 长度恰等 n*5。
        const rn = req.cols * req.rows;
        if (!Number.isInteger(req.cols) || !Number.isInteger(req.rows)
                || req.cols < 1 || req.rows < 1 || req.cols > 50 || req.rows > 30
                || !(req.grid instanceof Int16Array) || req.grid.length !== rn * 5) {
            ctx.postMessage({ ok: false, seq: req.seq, err: 'bad solver request' });
            return;
        }
        const mod = await getMod(req.v);
        const n = req.cols * req.rows;
        const gPtr = mod._malloc(n * 2 * 5);
        const pPtr = mod._malloc(n * 4);
        const uPtr = mod._malloc(n);
        const tPtr = mod._malloc(n);
        try {
            new Int16Array(mod.HEAPU16.buffer, gPtr, n * 5).set(req.grid);
            const t0 = performance.now();
            const rc: number = mod.ccall('msProbExact', 'number',
                ['number', 'number', 'number', 'number', 'number', 'number', 'number', 'number', 'number', 'number'],
                [req.cols, req.rows, req.mines, req.rLeft, req.iLeft, gPtr, pPtr, uPtr, tPtr, req.mag ? 1 : 0]);
            const secs = (performance.now() - t0) / 1000;
            // rc < 0 = 求解器入口拒绝（WASM 硬上限 50×30 与非法参数，超限在写任何
            // out* 之前返回）——out 缓冲是 _malloc 的新堆，内容未初始化/上一盘残留，
            // 绝不能发回主线程当「精确解」涂图（第九轮审计 H4：宽屏 CUSTOM 51+ 列
            // 会全盘「绝对安全」绿，点下去就是雷）。把 rc 原样带回，ok 仍为 true
            // （走通了调用），主线程按 rc 分流撤图。
            // rc === 1 = 成功但含降级分量：out* 已全部写满（第十轮审计 G1，老写法
            // rc !== 0 把降级成功也丢成 null → 概率图整片不出+错误归因「CUSTOM 超限」）。
            if (rc < 0) {
                ctx.postMessage({ ok: true, seq: req.seq, rc, secs, prob: null, unknown: null, type: null });
            } else {
                // ccalls 之后才取视图：内存若在求解中增长，旧视图会失效
                const prob = new Float32Array(mod.HEAPF32.buffer, pPtr, n).slice();
                const unknown = new Uint8Array(mod.HEAPU8.buffer, uPtr, n).slice();
                const type = new Uint8Array(mod.HEAPU8.buffer, tPtr, n).slice();
                ctx.postMessage(
                    { ok: true, seq: req.seq, rc, secs, prob, unknown, type },
                    [prob.buffer, unknown.buffer, type.buffer]);
            }
        } finally {
            mod._free(gPtr);
            mod._free(pPtr);
            mod._free(uPtr);
            mod._free(tPtr);
        }
    } catch (e: any) {
        // 失败必须吭声：主线程据此给「求解不可用」而不是假装算完
        ctx.postMessage({ ok: false, seq: req.seq, err: String(e && e.message || e) });
    }
};
