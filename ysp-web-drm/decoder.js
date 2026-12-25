// 央视频网页版（yangshipin.cn/tv/home?pid=...）直播流 DRM 解密器（纯 Node）
//
// 原理：网页播放器 hls.cmg.js 使用 hls.js 1.6.7-cmg 变体，对 TS 解复用后的 H.264 NAL
// 交给内嵌 wasm（cmg.worker.js）的导出函数解密。本模块在 Node 中加载同一份 wasm，
// 按 hls.cmg.js 中 fG 桥的完整时序调用：
//   1. _CMG_InitPlayer(tag)   —— tag 为 InitPlayer 时刻的 Date.now() 字符串（需与 wasm 内取时一致，
//      故初始化期间固定 Date.now = GOOD_TIME；wasm 返回有效 token（>=0x77000000）才可用）
//   2. 每个 NAL 前：_CMG_UpdatePlayer(tagBuf) —— 返回 vmpTag（hex，补足 8 位）
//   3. 解密 NAL：按 vmpTag 每位十六进制数字（0..6）先调用对应预热函数 _CMG_jsdecLive{7-i}，
//      再固定调用 _CMG_jsdecLive8(tagPtr, dataPtr, len, urlLen)
//      （dataPtr 后紧跟 activeURL = "https://www.yangshipin.cn"，urlLen = 25）
//   4. 结果 = HEAPU8[dataPtr, dataPtr + ret)，即解密后的 NAL（仍为带防竞争字节的 Annex-B 形式）
//
// 说明：wasm 初始化时通过 Emscripten Fetch 用 XHR 请求 https://www.yangshipin.cn/Library/CMGPlayer.json，
// 并访问 indexedDB —— 由 ./shim.js 在 Node 中补齐。解密是异步就绪的，故用全零 448B 探针轮询。
const GOOD_TIME = 1798166163484; // 2026-12-25 10:36:03 +08，使 InitPlayer 返回有效 token 的时间点
const ORIGIN = 'https://www.yangshipin.cn';
const KEY_TO_LIVE = [7, 6, 5, 4, 3, 2, 1, 0]; // StaticCallModuleLive 键序(H264NalSet..Mp4fragment) -> _CMG_jsdecLiveN

function installGlobals(pageUrl, origin) {
  const shim = require('./shim.js');
  if (!globalThis.__yspShimInstalled) { shim.install(); globalThis.__yspShimInstalled = true; }
  globalThis.self = globalThis;
  globalThis.location = new URL(pageUrl || (ORIGIN + '/tv/home?pid=600002483'));
  globalThis.activeURL = origin || ORIGIN;
  globalThis.signalUrlSend = false;
  globalThis.vmpTag = '';
}

function createDecoder(opts) {
  opts = opts || {};
  installGlobals(opts.pageUrl, opts.origin);
  const M = require('./cmg.worker.js');
  const m = M({ abort: (e) => { throw new Error('wasm abort: ' + (e && e.message)); } });
  return new Promise((resolve, reject) => {
    m.onRuntimeInitialized = () => {
      try {
        const realNow = Date.now;
        Date.now = () => GOOD_TIME;
        const tag = String(GOOD_TIME);
        // InitPlayer 的 tag 缓冲：tag.length + 0x800 零填充（保证 C 字符串 NUL 结尾）
        const initPtr = m._jsmalloc(tag.length + 0x800);
        for (let i = 0; i < tag.length + 0x800; i++) m.HEAP8[initPtr + i] = 0;
        for (let i = 0; i < tag.length; i++) m.HEAP8[initPtr + i] = tag.charCodeAt(i);
        const initRet = m._CMG_InitPlayer(initPtr);
        Date.now = realNow;
        m._jsfree(initPtr);
        if ((initRet >>> 0) < 0x77000000) { reject(new Error('InitPlayer token invalid: ' + (initRet >>> 0).toString(16))); return; }
        const url = globalThis.activeURL;
        let vmpTag = '';

        // 模拟 moduleActive(..., UPDATEPLAYER)：返回 vmpTag 并更新状态
        function update() {
          const bp = m._jsmalloc(tag.length + 0x800);
          for (let i = 0; i < tag.length + 0x800; i++) m.HEAP8[bp + i] = 0;
          for (let i = 0; i < tag.length; i++) m.HEAP8[bp + i] = tag.charCodeAt(i);
          let r = 0;
          try { r = m._CMG_UpdatePlayer(bp); } catch (e) { r = 0; }
          m._jsfree(bp);
          if (r !== null && r !== '' && (r >>> 0) !== 0) {
            let h = (r >>> 0).toString(16);
            while (h.length < 8) h = '0' + h;
            vmpTag = h; globalThis.vmpTag = h;
          }
          return (r >>> 0);
        }

        // 模拟 moduleDecData(module, tag, data, 'live')
        const decrypt = (nalBytes) => {
          const len = nalBytes.length;
          const dp = m._jsmalloc(len + 0x800);
          m.HEAP8.set(nalBytes, dp);
          for (let i = 0; i < 0x800; i++) m.HEAP8[dp + len + i] = 0;
          m.HEAP8.set(Array.from(url, c => c.charCodeAt(0)), dp + len);
          const tq = m._jsmalloc(tag.length + 8);
          for (let i = 0; i < tag.length + 8; i++) m.HEAP8[tq + i] = 0;
          m.HEAP8.set(Array.from(tag, c => c.charCodeAt(0)), tq);
          try {
            if (vmpTag && vmpTag !== '') {
              for (let jR = 0; jR < vmpTag.length && jR < 8; jR++) {
                if ('0123456'.includes(vmpTag[jR])) {
                  const fn = m['_CMG_jsdecLive' + KEY_TO_LIVE[jR]];
                  if (typeof fn === 'function') { try { fn(tq, dp, len, url.length); } catch (e) {} }
                }
              }
            }
            let r = 0;
            try { r = m._CMG_jsdecLive8(tq, dp, len, url.length); } catch (e) { r = 0; }
            return Buffer.from(m.HEAPU8.subarray(dp, dp + Math.max(0, r)));
          } finally {
            m._jsfree(dp); m._jsfree(tq);
          }
        };

        const obj = {
          tag, initRet, decrypt, update,
          get vmpTag() { return vmpTag; },
          raw: m,
        };
        // 就绪检测：轮询全零 448 字节探针，直到输出 [32..40) 为 13e020f972cf1fe1
        const probe = new Uint8Array(448);
        const deadline = Date.now() + 5000;
        const check = () => {
          update();
          const out = decrypt(probe);
          if (out.length === 448 && out.subarray(32, 40).toString('hex') === '13e020f972cf1fe1') { resolve(obj); return true; }
          if (Date.now() > deadline) { reject(new Error('decoder not ready (CMGPlayer.json fetch timeout?)')); return true; }
          return false;
        };
        if (check()) return;
        const timer = setInterval(() => { if (check()) clearInterval(timer); }, 50);
      } catch (e) { reject(e); }
    };
  });
}

module.exports = { createDecoder, GOOD_TIME, ORIGIN };
