// SPDX-License-Identifier: MIT
// ── 心跳 beacon（2026-12-06，公开态真玩家甄别）────────────────────────
// 公开免密模式下要把真玩家从扫描器背景辐射里筛出来：扫描器不执行 JS，
// 一条心跳都不会发；能发出心跳 = dist 资源已完整加载 + 页签在前台，
// 「请求链完整」由加载顺序天然满足，服务器不用查。
// 纯旁路遥测：fetch 失败静默（密码模式下匿名 404 同样静默），不重试不吭声，
// 绝不影响游戏任何行为。明文无令牌是定稿：HTTPS 已覆盖，客户端藏密钥原理
// 不可行（密钥写进 dist/*.js = devtools 一秒提取），伪造只能污染一个
// 不驱动任何动作的统计。判定口径：10s 一拍、60s 滑动窗 ≥5 拍 = 活跃，
// 分析端按 IP+UA 分组（=会话）；rate=60r/m burst=120 只挡暴力灌水
//（12r/m 会被 CGNAT 否决——一个班共享出口 IP，心跳成片 429）。

let hbTimer: number | null = null;
let hbHooked = false;

function hbBeat(): void {
    fetch('/api/hb', { cache: 'no-store' }).catch(() => { /* 纯遥测：失败无声 */ });
}

function hbStart(): void {
    if (hbTimer === null) {
        hbBeat();                       // 每次开表先发一拍：启动即到访，回前台即在场
        hbTimer = window.setInterval(hbBeat, 10000);
    }
}

function hbStop(): void {
    if (hbTimer !== null) {
        window.clearInterval(hbTimer);
        hbTimer = null;
    }
}

/** 由 game.ts 构造器调用（initBgCredit 之后）。重复调用幂等，不叠表。 */
export function startHeartbeat(): void {
    if (!hbHooked) {
        hbHooked = true;
        // 「在玩」= 页签在前台：后台页签的定时器被浏览器节流到 ~1/min，
        // 显式停表好过节律变形（否则 60s 窗计数会把挂后台的人错判成在玩）。
        document.addEventListener('visibilitychange', () => {
            if (document.hidden) hbStop(); else hbStart();
        });
    }
    hbStart();
}
