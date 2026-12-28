// SPDX-License-Identifier: MIT
// 配置持久化：对齐桌面端 src/desktop/SettingsIO.h 的 SettingsData。
// 桌面端把图片放在 config/ 目录，网页端改存 localStorage 里的 dataURL，
// 键名/取值语义（default | char | image）保持一致，字段一一对应。

export interface MarkerSetting {
    kind: 'default' | 'char' | 'image';
    value: string; // kind=char 时是单字符；kind=image 时是 dataURL
}

export interface SettingsData {
    cellR: number; cellG: number; cellB: number; // 默认 #66CCFF
    chordFail: 'silent' | 'hint' | 'boom';
    doubleClickMs: number;   // 150..1500
    hideCounts: boolean;
    alwaysMagnitude: boolean;
    ustcMode: boolean;
    animFx: boolean;         // 动效总开关（prefers-reduced-motion 时强制关闭）
    nnHeat: boolean;         // NN 概率图默认显示（默认关；局内按 T 一次性反转）
    starDensity: number;     // 星光密度 0..7.12 颗/100×100 CSS px（0 = 彻底关闭）
    starScale: number;       // 星光半径倍率 0.6..3.0，默认 1.7
    bgAlpha: number;         // 0..191（桌面端 kBgAlphaMax），140 为默认
    background: MarkerImage; // 空 dataURL = 使用内置背景
    marker: (MarkerImage & { ch: string })[]; // 下标 1..4 对应 +1 -1 +i -i
    blank: MarkerImage & { ch: string };
}

export interface MarkerImage { dataUrl: string }

const KEY = 'complex-minesweeper.settings.v1';
export const kBgAlphaMax = 191;
export const kDoubleClickMinMs = 150;
export const kDoubleClickMaxMs = 1500;
export const kStarDensityMin = 0;   // 0 = 彻底关闭星光层
export const kStarDensityMax = 7.12; // 颗/100×100px 的上限（实际颗数按视口面积换算）
export const kStarScaleMin = 0.6;   // ×10 存整数（3.0 → 30），避开浮点
export const kStarScaleMax = 3.0;

export function defaultSettings(): SettingsData {
    return {
        cellR: 102, cellG: 204, cellB: 255,
        chordFail: 'hint',
        doubleClickMs: 400,
        hideCounts: false,
        alwaysMagnitude: false,
        ustcMode: false,
        animFx: true,
        nnHeat: false,
        starDensity: 2.17,
        starScale: 1.7,
        bgAlpha: 140,
        // 无背景部署（CMS_NO_BG，由 index.html 头脚本置位）不带内置背景图——
        // 默认给纯色 #66CCFF 而不是空：空=去加载 bg.webp/jpg→404→淡白底，
        // 且 RESTORE ALL 会把首访种子洗掉，从此每次重置都淡白（2026-11-13 用户实测）。
        background: {
            dataUrl: (window as unknown as { CMS_NO_BG?: unknown }).CMS_NO_BG !== undefined
                ? '#66ccff' : '',
        },
        marker: [
            { dataUrl: '', ch: '' }, { dataUrl: '', ch: '' },
            { dataUrl: '', ch: '' }, { dataUrl: '', ch: '' }, { dataUrl: '', ch: '' },
        ],
        blank: { dataUrl: '', ch: '' },
    };
}

// ── 服务端下发的纯色背景默认值（2026-12-04，webbg color）──────────────
// bg-color.json 只在纯色档存在（on/off 都会删掉）。色号不能靠纯色图拿原值：
// 背景图按访客本地 bgAlpha 叠淡画，色号走 settings 默认值才是真色。
// 只补「从未自定义背景」的访客 —— 当前值是出厂默认（空串，或无图部署的
// #66ccff）才套用；改过背景的人不覆盖。内存生效不写 localStorage：
// 以后服务端换色号，刷新即跟着变。
export function initServerBgColor(onColor: (hex: string) => void): void {
    let noBg = false;
    try { noBg = (window as unknown as { CMS_NO_BG?: unknown }).CMS_NO_BG !== undefined; } catch { /* 无 window 环境 */ }
    if (noBg) return;
    fetch('bg-color.json').then(async (r) => {
        if (!r.ok) return;                       // 404/4xx = 非纯色档，无默认值下发
        const d = (await r.json()) as { color?: unknown };
        if (typeof d !== 'object' || d === null) return;
        const c = typeof d.color === 'string' ? d.color : '';
        if (/^#[0-9a-f]{6}$/.test(c)) onColor(c);
    }).catch(() => { /* 网络/解析失败：维持本地默认（纯展示性配置） */ });
}

const clampInt = (v: unknown, lo: number, hi: number, dflt: number): number => {
    const n = typeof v === 'number' ? v : parseInt(String(v ?? ''), 10);
    if (!Number.isFinite(n)) return dflt;
    return Math.max(lo, Math.min(hi, Math.round(n)));
};

const clampFloat = (v: unknown, lo: number, hi: number, dflt: number): number => {
    const n = typeof v === 'number' ? v : parseFloat(String(v ?? ''));
    if (!Number.isFinite(n)) return dflt;
    return Math.max(lo, Math.min(hi, n));
};

export function loadSettings(): SettingsData {
    const d = defaultSettings();
    let raw: string | null = null;
    try { raw = localStorage.getItem(KEY); } catch { return d; }
    if (!raw) return d;
    try {
        const o = JSON.parse(raw);
        d.cellR = clampInt(o.cellR, 0, 255, 102);
        d.cellG = clampInt(o.cellG, 0, 255, 204);
        d.cellB = clampInt(o.cellB, 0, 255, 255);
        if (o.chordFail === 'silent' || o.chordFail === 'hint' || o.chordFail === 'boom') d.chordFail = o.chordFail;
        d.doubleClickMs = clampInt(o.doubleClickMs, kDoubleClickMinMs, kDoubleClickMaxMs, 400);
        d.hideCounts = o.hideCounts === true;
        d.alwaysMagnitude = o.alwaysMagnitude === true;
        d.ustcMode = o.ustcMode === true;
        d.nnHeat = o.nnHeat === true;
        // 旧存档没有这个键 → 默认开（!==false），别把老用户的动效静默关掉
        d.animFx = o.animFx !== false;
        // 2026-10-22 密度单位改成「颗/100×100px」。旧存档没有 starUnit 标记，
        // 值是参考视口 1512×982 下的颗数 —— 先换算再夹到新区间，老用户观感不变。
        // 但**没有这个键**时不能折默认值（默认 2.17 会被旧刻度折成 0.01，等于把星光关了）。
        const rawSrc = o.starDensity ?? o.starCount;
        const hasDensity = rawSrc !== undefined && rawSrc !== null;
        const rawDensity = clampFloat(rawSrc, 0, 800, 2.17);
        const migrated = (o.starUnit === 2 || !hasDensity) ? rawDensity : rawDensity * 10000 / (1512 * 982);
        d.starDensity = Math.round(clampFloat(migrated, kStarDensityMin, kStarDensityMax, 2.17) * 100) / 100;
        d.starScale = clampFloat(o.starScale, kStarScaleMin, kStarScaleMax, 1.7);
        d.bgAlpha = clampInt(o.bgAlpha, 0, kBgAlphaMax, 140);
        // ★ 只收白名单形态：坏值一律不写进 cfg（写了就会被下次 save 永久固化）
        if (isSafeImageSrc(o.background, true)) d.background.dataUrl = o.background as string;
        // 12-07 泄漏清理：旧版服务端纯色注入曾把色号写进 background.dataUrl，任意
        // 一次 persist() 都会把它带进 localStorage，服务端换回图片档后仍压着真图。
        // dataUrl 里合法的纯色是用户在设置面板手打的（任意色号都保留），但线上
        // 注入过的只有品牌色 #66ccff——只清这一个。无图部署的出厂默认同为
        // #66ccff（defaultSettings），别在那种部署上误清。
        if ((window as unknown as { CMS_NO_BG?: unknown }).CMS_NO_BG === undefined
            && d.background.dataUrl === '#66ccff') d.background.dataUrl = '';
        const mk = (src: unknown, dst: { dataUrl: string; ch: string }) => {
            if (!src || typeof src !== 'object') return;
            const s = src as Record<string, unknown>;
            if (isSafeImageSrc(s.dataUrl, false)) dst.dataUrl = s.dataUrl as string;
            if (typeof s.ch === 'string' && /^[\x21-\x7e]$/.test(s.ch)) dst.ch = s.ch;
        };
        if (Array.isArray(o.marker)) for (let i = 1; i <= 4; ++i) mk(o.marker[i], d.marker[i]);
        mk(o.blank, d.blank);
    } catch { /* 配置损坏就用默认值 */ }
    return d;
}

export function saveSettings(d: SettingsData): boolean {
    try {
        localStorage.setItem(KEY, JSON.stringify({
            cellR: d.cellR, cellG: d.cellG, cellB: d.cellB,
            chordFail: d.chordFail, doubleClickMs: d.doubleClickMs,
            hideCounts: d.hideCounts, alwaysMagnitude: d.alwaysMagnitude, ustcMode: d.ustcMode,
            animFx: d.animFx,
            nnHeat: d.nnHeat,
            starDensity: d.starDensity, starUnit: 2, starScale: d.starScale,
            bgAlpha: d.bgAlpha,
            background: d.background.dataUrl,
            marker: d.marker, blank: d.blank,
        }));
        return true;
    } catch (e) {
        console.warn('settings save failed', e); // localStorage 满（图片过大）
        return false;
    }
}

// 图片体积上限（2026-10-21 安全审查 L5）。这是**自我 DoS 防护**，不是安全边界：
// 超大图片 decode 时会在移动端把标签页直接顶爆（几百 MB 的 PNG 就能），
// 而且 base64 之后还要塞进 localStorage。传不给别人，所以只是自伤。
const kMaxImageBytes = 24 * 1024 * 1024;
// ★（2026-10-21 复审 ★5）字节数管不住 PNG 炸弹：24 MB 的压缩图可以是 20000×20000，
//   解开来是 1.6 GB 的 RGBA —— 上面那道闸门对它完全无感，因为判的是**压缩后**的大小。
//   所以要再加一道按**解码后像素数**的闸门。4096×4096≈1680 万像素（≈64 MB RGBA），
//   而产物本来就要等比缩到 maxDim（背景 2560 / marker 1280）以内：超过这个数的
//   原图一寸都用不上，拒掉不损失任何画质。
const kMaxImagePixels = 4096 * 4096;

// L20（第九轮审计）：像素闸原先只长在 readImageFile（导入路径）里，而 localStorage
// 里那份 dataUrl 是**直接喂给 <img> 解码**的，从不经过它——被同源脚本/旧版本/手改过的
// 配置塞一张 20000×20000 的 PNG 炸弹进来，闸门一声不响就过去了。判据抽成 helper，
// 解码点（渲染侧与 loadImage）都过一遍，超预算就当「没有这张图」。
export function pixelBudgetOk(img: HTMLImageElement): boolean {
    const w = img.naturalWidth || img.width || 0;
    const h = img.naturalHeight || img.height || 0;
    return w > 0 && h > 0 && w * h <= kMaxImagePixels;
}

// ── 图片字段的取值形状白名单（2026-10-21 安全审计 P8）──────────────────
// 为什么必须在这里拦：`loadSettings` 是 localStorage → cfg 的**唯一入口**。
// 只在渲染侧（renderer.ensureImages 的 img.src）拦的话，坏值会留在 cfg 里，
// 下一次 saveSettings 就把它永久写回 localStorage；而且 cfg 的消费者不止渲染，
// 逐消费者加防御必然漏。
//
// 允许的三种形态（与 renderer 的约定一致）：
//   ''                      → 用内置图
//   '#rrggbb'               → 纯色背景（仅背景允许）
//   'data:image/…;base64,…' → readImageFile 的产物
// 明确拒绝：javascript: / http(s):// / //host/ / data:text/html / data:image/svg+xml / blob:
const kDataImageHead = /^data:image\/(?:png|jpeg|webp|gif);base64,[A-Za-z0-9+/=]+$/;
const kHex6 = /^#[0-9a-fA-F]{6}$/;

export function isSafeImageSrc(v: unknown, allowColor: boolean): boolean {
    if (typeof v !== 'string' || v === '') return false;
    if (allowColor && kHex6.test(v)) return true;
    if (!v.startsWith('data:image/')) return false;
    // L-13（2026-11-25 第八轮）：整串锚定 + 长度上限。原来只看前 96 字符且正则
    // 无 $ 锚，96 之后的任意尾巴（HTML/事件属性语境下可被利用）不参与判定。
    // 24MiB 图片的 base64 上限约 32MiB（4/3），一次线性扫描可接受。
    if (v.length > 32 * 1024 * 1024) return false;
    return kDataImageHead.test(v);
}

interface ImageDimensions { w: number; h: number }

/** 只读文件头，在 Image/canvas 解码前识别受支持格式与尺寸；不完整/非法一律 null。 */
export function parseImageHeader(data: Uint8Array): ImageDimensions | null {
    const len = data.length;
    const view = new DataView(data.buffer, data.byteOffset, data.byteLength);
    const u16 = (off: number) => view.getUint16(off);
    const u32 = (off: number) => view.getUint32(off);
    const u32le = (off: number) => view.getUint32(off, true);
    const dims = (w: number, h: number): ImageDimensions | null =>
        Number.isSafeInteger(w) && Number.isSafeInteger(h) && w > 0 && h > 0 && Number.isSafeInteger(w * h)
            ? { w, h } : null;
    const four = (off: number, s: string) =>
        off + 4 <= len && data[off] === s.charCodeAt(0) && data[off + 1] === s.charCodeAt(1)
        && data[off + 2] === s.charCodeAt(2) && data[off + 3] === s.charCodeAt(3);

    // PNG：签名 + 首个 IHDR 块（固定 13 字节负载）。
    if (len >= 29 && four(0, '\x89PNG') && four(12, 'IHDR') && u32(8) === 13)
        return dims(u32(16), u32(20));

    // GIF87a/89a：逻辑屏幕宽高是小端 u16。
    if (len >= 10 && four(0, 'GIF8') && ((data[4] === 0x38 && data[5] === 0x37) || (data[4] === 0x39 && data[5] === 0x61)))
        return dims(view.getUint16(6, true), view.getUint16(8, true));

    // JPEG：跳过 marker 段，找到首个 SOF； SOS 后仍未找到尺寸即拒绝。
    if (len >= 4 && data[0] === 0xff && data[1] === 0xd8) {
        let off = 2;
        while (off < len) {
            while (off < len && data[off] === 0xff) ++off;
            if (off >= len) return null;
            const marker = data[off++];
            if (marker === 0xd9) return null;
            if (marker === 0x01 || (marker >= 0xd0 && marker <= 0xd7)) continue;
            if (off + 2 > len) return null;
            const size = u16(off);
            if (size < 2 || off + size > len) return null;
            if ((marker >= 0xc0 && marker <= 0xcf) && marker !== 0xc4 && marker !== 0xc8 && marker !== 0xcc) {
                if (size < 8) return null;
                return dims(u16(off + 5), u16(off + 3));
            }
            if (marker === 0xda) return null;
            off += size;
        }
        return null;
    }

    // WebP：RIFF 容器首个尺寸块，支持 VP8X / 有损 VP8 / 无损 VP8L。
    if (len >= 20 && four(0, 'RIFF') && four(8, 'WEBP') && u32le(4) + 8 <= len) {
        const chunk = u32le(16);
        if (chunk + 20 > len) return null;
        if (four(12, 'VP8X') && chunk >= 10 && len >= 30)
            return dims(1 + (data[24] | (data[25] << 8) | (data[26] << 16)),
                1 + (data[27] | (data[28] << 8) | (data[29] << 16)));
        if (four(12, 'VP8 ') && chunk >= 10 && len >= 30 && data[23] === 0x9d && data[24] === 0x01 && data[25] === 0x2a)
            return dims(view.getUint16(26, true) & 0x3fff, view.getUint16(28, true) & 0x3fff);
        if (four(12, 'VP8L') && chunk >= 5 && len >= 25 && data[20] === 0x2f) {
            const bits = view.getUint32(21, true);
            return dims(1 + (bits & 0x3fff), 1 + ((bits >>> 14) & 0x3fff));
        }
    }
    // BMP：DIB 头（BITMAPINFOHEADER 及之后版本）的宽高是小端有符号 i32，负高 = 顶行在前。
    // 头形奇异/尺寸非法就落空 → 由调用方回退到浏览器解码路径。
    if (len >= 26 && data[0] === 0x42 && data[1] === 0x4d) {
        const d = dims(view.getInt32(18, true), Math.abs(view.getInt32(22, true)));
        if (d) return d;
    }
    return null;
}

export type ImageReject = '' | 'too-large' | 'too-big' | 'decode';
//: w/h 只在 reason='too-big' 时有值（那一刻已经解码出 naturalWidth/Height）；
//: 字节闸门在 decode 之前，拿不到尺寸，所以是可选的。提示语要带上它们，
//: 否则「超过 4096×4096」会被读成「长边超了」，而判据其实是总像素。
export type ImageRead = { dataUrl: string | null; why: ImageReject; w?: number; h?: number };

// 读文件 -> 等比缩到 maxDim 以内 -> 编码。有透明通道就留 PNG，否则 JPEG（体积小得多）。
// 失败时不只返回 null，还带回**为什么**：三种原因要给用户的话不一样，
// 「图片太大」和「读不出来」混成一句，用户只会反复试同一张注定失败的图。
export function readImageFile(file: File, maxDim: number, quality = 0.85): Promise<ImageRead> {
    return new Promise((resolve) => {
        // 先按字节数拒掉，别等 decode —— 到这一步已经太晚了
        if (file.size > kMaxImageBytes) {
            console.warn('image too large, skipped', file.size, file.name);
            resolve({ dataUrl: null, why: 'too-large' });
            return;
        }
        void file.arrayBuffer().then(buffer => {
            const header = parseImageHeader(new Uint8Array(buffer));
            // 头认识才做解码前的尺寸闸；头不认识（BMP/ICO/AVIF/SVG 等浏览器自会解的
            // 格式）走旧路径交给 <img> 解码——17 轮曾在此对未知格式一律拒收，把一直
            // 能用的图误伤成「无法解码」。压缩炸弹有双闸兜底：字节闸（:261）+
            // 解码后的像素复核（下方 dw*dh 检查），提前闸只是已知格式的快捷路径。
            if (header && header.w * header.h > kMaxImagePixels) {
                console.warn('image pixels too large, skipped', header.w, header.h, file.name);
                resolve({ dataUrl: null, why: 'too-big', w: header.w, h: header.h });
                return;
            }
            const url = URL.createObjectURL(file);
            const img = new Image();
            img.onload = () => {
                URL.revokeObjectURL(url);
                const dw = img.naturalWidth, dh = img.naturalHeight;
                if (dw <= 0 || dh <= 0) { resolve({ dataUrl: null, why: 'decode' }); return; }
                if (dw * dh > kMaxImagePixels) {
                    resolve({ dataUrl: null, why: 'too-big', w: dw, h: dh });
                    return;
                }
                const sc = Math.min(1, maxDim / Math.max(dw, dh));
                const cw = Math.max(1, Math.round(dw * sc)), ch = Math.max(1, Math.round(dh * sc));
                const cv = document.createElement('canvas');
                cv.width = cw; cv.height = ch;
                const c = cv.getContext('2d');
                if (!c) { resolve({ dataUrl: null, why: 'decode' }); return; }
                c.drawImage(img, 0, 0, cw, ch);
                let hasAlpha = false;
                try {
                    const px = c.getImageData(0, 0, cw, ch).data;
                    for (let i = 3; i < px.length; i += 4 * 37) { if (px[i] < 255) { hasAlpha = true; break; } }
                } catch { hasAlpha = false; }
                resolve({ dataUrl: cv.toDataURL(hasAlpha ? 'image/png' : 'image/jpeg', quality), why: '' });
            };
            img.onerror = () => { URL.revokeObjectURL(url); resolve({ dataUrl: null, why: 'decode' }); };
            img.src = url;
        }).catch(() => resolve({ dataUrl: null, why: 'decode' }));
    });
}

/** 三种失败各配一句用户看得懂的话（★5：静默失败比报错更难查）。 */
export function imageRejectNote(why: ImageReject, w?: number, h?: number): string {
    if (why === 'too-large') return 'IMAGE TOO LARGE · 图片文件超过 24 MB，换小一点的';
    if (why === 'too-big') {
        // 与桌面端同一口径：报实际宽高与万像素，用户才知道该缩到多少；
        // 判据是总像素（4096×4096 ≈ 1677 万），不是长边。
        if (w && h && w > 0 && h > 0) {
            const wan = Math.round((w * h) / 10000);
            return `IMAGE TOO BIG · 图片尺寸 ${w}×${h}（约 ${wan} 万像素），超过 4096×4096 的上限，换小一点的`;
        }
        return 'IMAGE TOO BIG · 图片尺寸超过 4096×4096，换小一点的';
    }
    return 'BAD IMAGE · 图片读取失败';
}

export function loadImage(dataUrl: string): Promise<HTMLImageElement | null> {
    return new Promise((resolve) => {
        if (!dataUrl) { resolve(null); return; }
        // 公开 helper：同样只接受白名单形态（纯色不算图片，这里不放行）
        if (!isSafeImageSrc(dataUrl, false)) { resolve(null); return; }
        const img = new Image();
        img.onload = () => resolve(pixelBudgetOk(img) ? img : null);
        img.onerror = () => resolve(null);
        img.src = dataUrl;
    });
}
