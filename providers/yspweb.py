"""卫视新线路 provider —— 央视频网页版（PC 取流 encrypt=2 加扰流）解密中转。

线路定位：卫视主线路之一（默认 web 主线路，见主程序 YSP_WS_WEB_PRIMARY）。
取流与解密由伴生引擎 ysp-engine.js 完成（/web/<slug>.m3u8 与 /drm-seg）：
- 引擎用 PC 链路（auth → h5access/token → get_live_info）匿名拿到 playurl；
- 网页版 playurl 切片是 H.264 High + AAC 的加扰 TS，引擎内嵌网页播放器同款 wasm
  （ysp-web-drm/cmg.worker.js）按 hls.cmg.js 完整时序逐 NAL 解密并重封装为干净 TS；
- 本 provider 负责把引擎播放列表里的 /drm-seg 分片改写为网关 /web_s/<id>.ts 中转，
  分片按路径令牌注册（刷新播放列表时只更新令牌地址，下发给播放器的 URL 稳定不变），
  并带内存分片缓存与并发去重。

对外接口（与 providers/gehuaws.py 对齐，供主程序调用）：
    CHANNELS                         {频道slug: 频道名}（32 路歌华卫视 + CETV-1 + 国学频道）
    set_engine_port(port)            设置伴生引擎端口（主程序启动时调用）
    has_channel(slug)                -> bool
    playlist_for(slug, proto, host)  -> 重写后的 m3u8（分片指向网关 /web_s/<id>.ts）
    segment(token, range_header=None)-> (status, ctype, bytes, headers) | None
    status()                         -> dict
"""
from __future__ import annotations

import collections
import hashlib
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_ENGINE_PORT = 8787
_engine_port = int(os.environ.get('YSP_ENGINE_PORT', '') or DEFAULT_ENGINE_PORT)
PLAYLIST_TIMEOUT = 10.0
SEGMENT_TIMEOUT = 25.0
PLAYLIST_CACHE_TTL = 1.0
TOKEN_TTL = 7200.0
TOKEN_MAX = 8000
SEG_CACHE_TTL = 180.0
SEG_CACHE_MAX_BYTES = 96 * 1024 * 1024

# 央视频网页版可用的卫视频道（与 ysp-engine.js CHANNELS 中卫视分组一致）
CHANNELS = {
    'bjws': '北京卫视',
    'tjws': '天津卫视',
    'hebws': '河北卫视',
    'shanxiws': '山西卫视',
    'nmgws': '内蒙古卫视',
    'lnws': '辽宁卫视',
    'jlws': '吉林卫视',
    'hljws': '黑龙江卫视',
    'dfws': '东方卫视',
    'jsws': '江苏卫视',
    'zjws': '浙江卫视',
    'ahws': '安徽卫视',
    'dnws': '东南卫视',
    'jxws': '江西卫视',
    'sdws': '山东卫视',
    'henanws': '河南卫视',
    'hbws': '湖北卫视',
    'hnws': '湖南卫视',
    'gdws': '广东卫视',
    'gxws': '广西卫视',
    'hainanws': '海南卫视',
    'cqws': '重庆卫视',
    'scws': '四川卫视',
    'gzws': '贵州卫视',
    'ynws': '云南卫视',
    'xizangws': '西藏卫视',
    'saxws': '陕西卫视',
    'gsws': '甘肃卫视',
    'qhws': '青海卫视',
    'nxws': '宁夏卫视',
    'xjws': '新疆卫视',
    'szws': '深圳卫视',
    'cetv1': 'CETV-1',
    'guoxue': '国学频道',
}

_RANGE_RE = re.compile(r'bytes=(\d*)-(\d*)')
_lock = threading.RLock()
_pl_cache = {}            # (slug, proto, host) -> (text, at)
_tokens = {}              # token -> (engine_seg_url, expires_at)
_seg_cache = collections.OrderedDict()   # token -> (bytes, at)
_seg_cache_bytes = 0
_seg_inflight = {}        # token -> threading.Event
_seg_cache_lock = threading.Lock()
_last_ok = {}             # slug -> timestamp
_last_error = {}          # slug -> str
_last_ok_ts = 0.0           # 全局最近一次成功时间
_last_err_ts = 0.0          # 全局最近一次失败时间


class YspWebError(RuntimeError):
    pass


def set_engine_port(port):
    global _engine_port
    try:
        p = int(port)
    except (TypeError, ValueError):
        return
    if 0 < p < 65536:
        _engine_port = p


def _engine_base():
    return 'http://127.0.0.1:%d' % _engine_port


def _opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def has_channel(slug):
    return slug in CHANNELS


def _fetch_text(url, timeout=PLAYLIST_TIMEOUT):
    req = urllib.request.Request(url, headers={'User-Agent': 'ysp-live-web', 'Accept': '*/*'})
    with _opener().open(req, timeout=timeout) as resp:
        raw = resp.read(1024 * 1024)
        status = resp.status
    if status != 200:
        raise YspWebError('引擎返回 HTTP %s' % status)
    return raw.decode('utf-8', 'replace')


def _fetch_bytes(url, timeout=SEGMENT_TIMEOUT):
    req = urllib.request.Request(url, headers={'User-Agent': 'ysp-live-web', 'Accept': '*/*'})
    try:
        with _opener().open(req, timeout=timeout) as resp:
            data = resp.read(40 * 1024 * 1024)
            status = resp.status
    except urllib.error.HTTPError as exc:
        body = ''
        try:
            body = exc.read(200).decode('utf-8', 'replace').strip()
        except Exception:
            pass
        raise YspWebError('引擎 HTTP %s %s' % (exc.code, body[:120])) from None
    if status != 200 or not data:
        raise YspWebError('引擎返回 HTTP %s' % status)
    return data


def _register(token, engine_url):
    now = time.time()
    with _lock:
        if token not in _tokens and len(_tokens) >= TOKEN_MAX:
            for key, value in list(_tokens.items()):
                if value[1] <= now:
                    _tokens.pop(key, None)
            if len(_tokens) >= TOKEN_MAX:
                _tokens.clear()
        _tokens[token] = (engine_url, now + TOKEN_TTL)


def _lookup(token):
    now = time.time()
    with _lock:
        entry = _tokens.get(token)
        if entry and entry[1] <= now:
            _tokens.pop(token, None)
            entry = None
    return entry


def _rewrite_uri(raw, base_url, proto, host):
    raw = raw.strip()
    if not raw:
        return raw
    target = urllib.parse.urljoin(base_url, raw)
    if not target.startswith(('http://', 'https://')):
        return raw
    parsed = urllib.parse.urlsplit(target)
    qs = urllib.parse.parse_qs(parsed.query)
    inner = (qs.get('url') or [''])[0]
    if not inner:
        # 引擎直接返回明文流（encrypt=0）时也走同一中转：令牌按完整地址登记
        inner = target
    inner_path = urllib.parse.urlsplit(inner).path or inner
    token = hashlib.md5(('yspweb|' + inner_path).encode('utf-8')).hexdigest()[:16]
    _register(token, target)
    return '%s://%s/web_s/%s.ts' % (proto, host, token)


def _rewrite_playlist(text, base_url, proto, host):
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith('#'):
            out.append(s)
        else:
            out.append(_rewrite_uri(s, base_url, proto, host))
    return '\n'.join(out) + '\n'


def playlist_for(slug, proto, host):
    global _last_ok_ts, _last_err_ts
    if slug not in CHANNELS:
        raise YspWebError('该频道无央视频网页版线路')
    key = (slug, proto, host)
    now = time.time()
    with _lock:
        cached = _pl_cache.get(key)
    if cached and now - cached[1] < PLAYLIST_CACHE_TTL:
        return cached[0]
    try:
        base = '%s/web/%s.m3u8' % (_engine_base(), urllib.parse.quote(slug))
        upstream = _fetch_text(base)
        if '#EXTM3U' not in upstream or '#EXTINF:' not in upstream:
            raise YspWebError('央视频网页版播放列表无分片')
        text = _rewrite_playlist(upstream, base, proto, host)
    except Exception as exc:
        message = '%s: %s' % (type(exc).__name__, str(exc)[:120])
        with _lock:
            _last_error[slug] = message
            _last_err_ts = time.time()
        raise YspWebError(message) from None
    with _lock:
        if len(_pl_cache) > 256:
            _pl_cache.clear()
        _pl_cache[key] = (text, time.time())
        _last_ok[slug] = time.time()
        _last_ok_ts = time.time()
        _last_error.pop(slug, None)
    return text


def _cache_get(token):
    now = time.time()
    with _seg_cache_lock:
        item = _seg_cache.get(token)
        if not item:
            return None
        if now - item[1] > SEG_CACHE_TTL:
            _seg_cache.pop(token, None)
            return None
        _seg_cache.move_to_end(token)
        return item[0]


def _cache_put(token, data):
    global _seg_cache_bytes
    with _seg_cache_lock:
        old = _seg_cache.pop(token, None)
        if old:
            _seg_cache_bytes -= len(old[0])
        _seg_cache[token] = (data, time.time())
        _seg_cache_bytes += len(data)
        while _seg_cache_bytes > SEG_CACHE_MAX_BYTES and _seg_cache:
            _key, value = _seg_cache.popitem(last=False)
            _seg_cache_bytes -= len(value[0])


def _segment_bytes(token):
    entry = _lookup(token)
    if not entry:
        return None
    cached = _cache_get(token)
    if cached is not None:
        return cached
    with _seg_cache_lock:
        ev = _seg_inflight.get(token)
        owner = ev is None
        if owner:
            ev = threading.Event()
            _seg_inflight[token] = ev
    if not owner:
        ev.wait(timeout=30.0)
        return _cache_get(token)
    try:
        latest = _lookup(token)
        url = latest[0] if latest else entry[0]
        data = _fetch_bytes(url)
        if len(data) < 188:
            raise YspWebError('分片内容无效')
        _cache_put(token, data)
        return data
    finally:
        with _seg_cache_lock:
            _seg_inflight.pop(token, None)
        ev.set()


def _slice_range(data, range_header):
    if not range_header:
        return 200, data, {'Accept-Ranges': 'bytes'}
    m = _RANGE_RE.search(range_header)
    if not m:
        return 200, data, {'Accept-Ranges': 'bytes'}
    total = len(data)
    start_s, end_s = m.group(1), m.group(2)
    if start_s == '' and end_s == '':
        return 200, data, {'Accept-Ranges': 'bytes'}
    if start_s == '':
        length = int(end_s)
        start = max(0, total - length)
        end = total - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else total - 1
    end = min(end, total - 1)
    if start > end or start >= total:
        return 416, b'', {'Content-Range': 'bytes */%d' % total, 'Accept-Ranges': 'bytes'}
    chunk = data[start:end + 1]
    return 206, chunk, {'Content-Range': 'bytes %d-%d/%d' % (start, end, total),
                        'Accept-Ranges': 'bytes'}


def segment(token, range_header=None):
    try:
        data = _segment_bytes(token)
    except Exception:
        return None
    if not data:
        return None
    status, body, extra = _slice_range(data, range_header)
    return status, 'video/mp2t', body, extra


def status():
    now = time.time()
    with _lock:
        ok_cnt = len([1 for ts in _last_ok.values() if now - ts < 120])
        err_cnt = len(_last_error)
        last_error = next(reversed(_last_error.values()), '') if _last_error else ''
        ok_ts, err_ts = _last_ok_ts, _last_err_ts
    with _seg_cache_lock:
        cache_mb = round(_seg_cache_bytes / 1048576.0, 1)
    return {'provider': 'yspweb', 'channels': len(CHANNELS), 'engine_port': _engine_port,
            'recent_ok': ok_cnt, 'recent_err': err_cnt, 'seg_cache_mb': cache_mb,
            'last_error': last_error, 'last_ok_at': int(ok_ts), 'last_error_at': int(err_ts),
            'last_ok_age_sec': (int(now - ok_ts) if ok_ts else None), 'last_error_age_sec': (int(now - err_ts) if err_ts else None)}
