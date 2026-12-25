// 为 emscripten wasm 模块（cmg.worker.js）补齐 Node 缺失的浏览器 API：
//   XMLHttpRequest（用 Node https 实现，供 wasm 拉取 CMGPlayer.json）
//   indexedDB（假实现，emscripten Fetch 初始化需要）
// 另附：CMGPlayer.json 网络失败时的本地兜底（同目录文件）。
const https = require('https');
const http = require('http');
const fs = require('fs');
const path = require('path');

const FALLBACK_FILES = {
  'https://www.yangshipin.cn/Library/CMGPlayer.json': path.join(__dirname, 'CMGPlayer.json'),
};

class XMLHttpRequest {
  constructor() {
    this.readyState = 0; this.status = 0; this.statusText = '';
    this.response = null; this.responseType = ''; this.responseText = '';
    this.onload = null; this.onerror = null; this.ontimeout = null;
    this.onprogress = null; this.onreadystatechange = null;
    this.withCredentials = false; this.timeout = 0;
    this._headers = {}; this._respHeaders = {}; this._url = '';
  }
  open(method, url, async) { this.method = (method || 'GET').toUpperCase(); this._url = url; this.async = async !== false; this.readyState = 1; }
  overrideMimeType() {}
  setRequestHeader(k, v) { this._headers[k] = v; }
  getResponseHeader(k) {
    const key = String(k).toLowerCase();
    for (const h of Object.keys(this._respHeaders)) if (h.toLowerCase() === key) return this._respHeaders[h];
    return null;
  }
  getAllResponseHeaders() {
    return Object.keys(this._respHeaders).map(k => k + ': ' + this._respHeaders[k]).join('\r\n');
  }
  abort() {}
  _finish(buf, status, headers) {
    this.status = status; this.statusText = status === 200 ? 'OK' : '';
    this._respHeaders = headers || {};
    this.response = buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength);
    try { this.responseText = buf.toString('utf8'); } catch (e) {}
    this.readyState = 4;
    if (typeof this.onreadystatechange === 'function') this.onreadystatechange({ target: this });
    if (typeof this.onload === 'function') this.onload({ target: this });
  }
  _fail() {
    this.status = 0; this.readyState = 4;
    if (typeof this.onerror === 'function') this.onerror({ target: this });
  }
  send(body) {
    const tryFallback = () => {
      const fp = FALLBACK_FILES[this._url];
      if (fp && fs.existsSync(fp)) {
        try { this._finish(fs.readFileSync(fp), 200, { 'content-type': 'application/json' }); return true; } catch (e) {}
      }
      return false;
    };
    setImmediate(() => {
      let u;
      try { u = new URL(this._url); } catch (e) { if (!tryFallback()) this._fail(); return; }
      const mod = u.protocol === 'http:' ? http : https;
      let done = false;
      const req = mod.request(u, { method: this.method, headers: this._headers, timeout: 15000 }, (res) => {
        const chunks = [];
        res.on('data', c => chunks.push(c));
        res.on('end', () => {
          done = true;
          if (res.statusCode >= 200 && res.statusCode < 300) this._finish(Buffer.concat(chunks), res.statusCode, res.headers);
          else if (!tryFallback()) this._fail();
        });
      });
      req.on('timeout', () => { req.destroy(); done = true; if (!tryFallback()) this._fail(); });
      req.on('error', () => { if (done) return; done = true; if (!tryFallback()) this._fail(); });
      if (body) req.write(Buffer.from(body));
      req.end();
    });
  }
}

function makeIndexedDB() {
  const db = {
    objectStoreNames: { contains: () => false },
    createObjectStore() { return {}; },
    deleteObjectStore() {},
    transaction() {
      return {
        objectStore() {
          const done = (req, result) => setImmediate(() => { if (typeof req.onsuccess === 'function') req.onsuccess({ target: { result } }); });
          return {
            get() { const r = {}; done(r, null); return r; },
            put() { const r = {}; done(r, null); return r; },
            delete() { const r = {}; done(r, null); return r; },
          };
        },
      };
    },
  };
  return {
    open() {
      const req = {};
      setImmediate(() => {
        if (typeof req.onupgradeneeded === 'function') req.onupgradeneeded({ target: { result: db } });
        if (typeof req.onsuccess === 'function') req.onsuccess({ target: { result: db } });
      });
      return req;
    },
  };
}

function install() {
  globalThis.XMLHttpRequest = XMLHttpRequest;
  globalThis.indexedDB = makeIndexedDB();
}

module.exports = { install, XMLHttpRequest };
