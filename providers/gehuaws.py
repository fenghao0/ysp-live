"""卫视备用线路 provider —— 中国视听 App「歌华」卫视直播源（备用第三路）。

线路定位：主程序卫视频道默认走 JCE（主线路）；JCE 失败/被限流时优先切到歌华
备用线路，歌华也不可用时再回退 BK（bkliveinfo）。歌华只覆盖 32 路省级/城市卫视
（CETV-1、国学频道无歌华源，仍保持 JCE → BK）。

上游流程（与 4K 频道同源的签名算法，复用 zgst4k._make_sign）：
- 频道列表来自中国视听 columnId=33（固定 code 表见 CHANNELS）；
- 请求 https://api.chinaaudiovisual.cn/storage/geHuaLive?code=<code>
  需带 header sign=_make_sign(url, {'code': code}) 与 okhttp UA，
  上游 302 两跳后返回带 auth_key（约 1 小时有效）的 m3u8 地址；
- 上游 m3u8 每次刷新分片 URL 的 auth_key 都会变化，因此分片中转令牌按
  「路径（去掉 query）」生成，刷新播放列表时只更新令牌对应的最新地址，
  保证下发给播放器的分片 URL 稳定不变；
- 歌华分片 CDN 只认 okhttp/空 UA（Chrome UA 403），且单连接约 300KB/s，
  分片经网关中转：先 HEAD 取长度，再 6 路 Range 并行下载合并（约 1~2 秒/片），
  结果缓存在内存中，同一分片重复请求直接命中缓存。

对外接口（供主程序调用）：
    CHANNELS                         {频道slug: 歌华 code}
    has_channel(slug)                -> bool
    playlist_for(slug, proto, host)  -> 重写后的 m3u8（分片指向网关 /gehua_s/<id>.ts）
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

try:
    from .zgst4k import _make_sign
except Exception:
    from zgst4k import _make_sign

API_GEHUA_URL = 'https://api.chinaaudiovisual.cn/storage/geHuaLive'
API_UA = 'okhttp/3.11.0'
API_TIMEOUT = 8.0
FETCH_TIMEOUT = 10.0
PLAYLIST_MAX_BYTES = 1024 * 1024
SEGMENT_MAX_BYTES = 40 * 1024 * 1024
TOKEN_TTL = 7200.0
TOKEN_MAX = 8000
PLAYLIST_CACHE_TTL = 1.0
FINAL_URL_TTL = 1800.0       # 最终 m3u8 地址（auth_key 约 1 小时有效）缓存 30 分钟
SEG_CACHE_TTL = 180.0
SEG_CACHE_MAX_BYTES = 96 * 1024 * 1024
SEG_PARALLEL = 6
SEG_PARALLEL_MIN = 256 * 1024
SEGMENT_HEADERS = {'User-Agent': API_UA, 'Accept': '*/*'}
# 上游返回 401/403/404（WAF/鉴权封禁）后的线路级冷却秒数：冷却期内不再向上游发请求，避免续期封禁
BLOCK_COOLDOWN_SEC = float(os.environ.get('YSP_GEHUA_403_COOLDOWN_SEC', '600') or 600)

# 中国视听「歌华」卫视列表（columnId=33）频道名 -> code
CHANNELS = {
    'bjws': ('北京卫视', '27747'),
    'tjws': ('天津卫视', '92430'),
    'hebws': ('河北卫视', '20738'),
    'shanxiws': ('山西卫视', '60028'),
    'nmgws': ('内蒙古卫视', '60023'),
    'lnws': ('辽宁卫视', '77636'),
    'jlws': ('吉林卫视', '32104'),
    'hljws': ('黑龙江卫视', '92429'),
    'dfws': ('东方卫视', '31325'),
    'jsws': ('江苏卫视', '8248'),
    'zjws': ('浙江卫视', '27750'),
    'ahws': ('安徽卫视', '77635'),
    'dnws': ('东南卫视', '18375'),
    'jxws': ('江西卫视', '47542'),
    'sdws': ('山东卫视', '92426'),
    'henanws': ('河南卫视', '18439'),
    'hbws': ('湖北卫视', '92427'),
    'hnws': ('湖南卫视', '27745'),
    'gdws': ('广东卫视', '92428'),
    'gxws': ('广西卫视', '35230'),
    'hainanws': ('海南卫视', '32103'),
    'cqws': ('重庆卫视', '77637'),
    'scws': ('四川卫视', '16968'),
    'gzws': ('贵州卫视', '81916'),
    'ynws': ('云南卫视', '73304'),
    'xizangws': ('西藏卫视', '60035'),
    'saxws': ('陕西卫视', '9304'),
    'gsws': ('甘肃卫视', '60001'),
    'qhws': ('青海卫视', '60027'),
    'nxws': ('宁夏卫视', '60034'),
    'xjws': ('新疆卫视', '60030'),
    'szws': ('深圳卫视', '92431'),
}

_URI_ATTR_RE = re.compile(r'URI="([^"]+)"')
_RANGE_RE = re.compile(r'bytes=(\d*)-(\d*)')

_lock = threading.RLock()
_final_urls = {}          # slug -> (final_url, at)
_pl_cache = {}            # (slug, proto, host) -> (text, at)
_tokens = {}              # token -> (url, headers, expires_at)
_seg_cache = collections.OrderedDict()   # token -> (bytes, at)
_seg_cache_bytes = 0
_seg_inflight = {}        # token -> threading.Event
_seg_cache_lock = threading.Lock()
_last_ok = {}             # slug -> timestamp
_last_error = {}          # slug -> str
_last_ok_ts = 0.0           # 全局最近一次成功时间
_last_err_ts = 0.0          # 全局最近一次失败时间
_blocked_until = 0.0        # 线路级封禁冷却截止时间（401/403/404 后置位）
_blocked_reason = ''        # 最近一次封禁原因


class GehuaError(RuntimeError):
    pass


def _opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def has_channel(slug):
    return slug in CHANNELS


def _register(token, url):
    now = time.time()
    with _lock:
        if token not in _tokens and len(_tokens) >= TOKEN_MAX:
            for key, value in list(_tokens.items()):
                if value[2] <= now:
                    _tokens.pop(key, None)
            if len(_tokens) >= TOKEN_MAX:
                _tokens.clear()
        _tokens[token] = (url, dict(SEGMENT_HEADERS), now + TOKEN_TTL)


def _lookup(token):
    now = time.time()
    with _lock:
        entry = _tokens.get(token)
        if entry and entry[2] <= now:
            _tokens.pop(token, None)
            entry = None
    return entry


def _fetch_text(url, headers, timeout=FETCH_TIMEOUT):
    req = urllib.request.Request(url, headers=headers)
    with _opener().open(req, timeout=timeout) as resp:
        raw = resp.read(PLAYLIST_MAX_BYTES)
        final_url = resp.geturl()
        status = resp.status
    if status != 200:
        raise GehuaError('上游返回 HTTP %s' % status)
    return raw.decode('utf-8', 'replace'), final_url


def _resolve_playlist(slug):
    """通过 geHuaLive 签名接口获取歌华 m3u8（跟随 302 到最终 CDN 地址）。"""
    name, code = CHANNELS[slug]
    url = API_GEHUA_URL + '?code=' + urllib.parse.quote(code)
    headers = {'User-Agent': API_UA, 'Accept': '*/*',
               'sign': _make_sign(API_GEHUA_URL, {'code': code})}
    text, final_url = _fetch_text(url, headers, timeout=API_TIMEOUT)
    if '#EXTM3U' not in text:
        raise GehuaError('%s 歌华上游返回无效播放列表' % name)
    with _lock:
        _final_urls[slug] = (final_url, time.time())
    return text, final_url


def _fetch_playlist(slug):
    """优先复用最终 m3u8 地址（省去 2 次 302），失效后重新签名解析。"""
    now = time.time()
    with _lock:
        cached = _final_urls.get(slug)
    if cached and now - cached[1] < FINAL_URL_TTL:
        try:
            text, final_url = _fetch_text(cached[0], SEGMENT_HEADERS)
            if '#EXTM3U' in text:
                return text, final_url
        except Exception:
            with _lock:
                if _final_urls.get(slug) is cached:
                    _final_urls.pop(slug, None)
    return _resolve_playlist(slug)


def _rewrite_uri(raw, base_url, proto, host):
    raw = raw.strip()
    if not raw:
        return raw
    target = urllib.parse.urljoin(base_url, raw)
    if not target.startswith(('http://', 'https://')):
        return raw
    path = urllib.parse.urlsplit(target).path
    token = hashlib.md5(('gehua|' + path).encode('utf-8')).hexdigest()[:16]
    _register(token, target)
    return '%s://%s/gehua_s/%s.ts' % (proto, host, token)


def _rewrite_playlist(text, base_url, proto, host):
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith('#'):
            if 'URI="' in s:
                s = _URI_ATTR_RE.sub(
                    lambda m: 'URI="%s"' % _rewrite_uri(m.group(1), base_url, proto, host),
                    s)
            out.append(s)
        else:
            out.append(_rewrite_uri(s, base_url, proto, host))
    return '\n'.join(out) + '\n'


def _is_block_error(exc):
    """判断异常是否为封禁类错误（401/403/404）。"""
    if isinstance(exc, urllib.error.HTTPError) and getattr(exc, 'code', None) in (401, 403, 404):
        return True
    text = str(exc)
    return any(m in text for m in ('HTTP Error 401', 'HTTP Error 403', 'HTTP Error 404',
                                   'HTTP 401', 'HTTP 403', 'HTTP 404'))


def _mark_blocked(reason):
    global _blocked_until, _blocked_reason
    with _lock:
        _blocked_until = time.time() + max(0.0, BLOCK_COOLDOWN_SEC)
        _blocked_reason = str(reason)[:100]


def playlist_for(slug, proto, host):
    global _last_ok_ts, _last_err_ts, _blocked_until, _blocked_reason
    if slug not in CHANNELS:
        raise GehuaError('该频道无歌华备用线路')
    key = (slug, proto, host)
    now = time.time()
    with _lock:
        if now < _blocked_until:
            message = 'GehuaCooldown: 歌华线路冷却中（剩余 %ds，上次: %s）' % (
                int(_blocked_until - now), _blocked_reason)
            _last_error[slug] = message[:100]
            _last_err_ts = now
            raise GehuaError(message)
        cached = _pl_cache.get(key)
    if cached and now - cached[1] < PLAYLIST_CACHE_TTL:
        return cached[0]
    try:
        upstream, final_url = _fetch_playlist(slug)
        text = _rewrite_playlist(upstream, final_url, proto, host)
        if '#EXTINF:' not in text:
            raise GehuaError('歌华播放列表无分片')
    except Exception as exc:
        message = '%s: %s' % (type(exc).__name__, str(exc)[:100])
        if _is_block_error(exc):
            _mark_blocked(message)
        with _lock:
            _last_error[slug] = message
            _last_err_ts = time.time()
        raise GehuaError(message) from None
    with _lock:
        if len(_pl_cache) > 256:
            _pl_cache.clear()
        _pl_cache[key] = (text, time.time())
        _last_ok[slug] = time.time()
        _last_ok_ts = time.time()
        _last_error.pop(slug, None)
        _blocked_until = 0.0
        _blocked_reason = ''
    return text


def _http_get(url, headers, timeout=20.0):
    req = urllib.request.Request(url, headers=headers)
    with _opener().open(req, timeout=timeout) as resp:
        data = resp.read(SEGMENT_MAX_BYTES)
        return resp.status, resp.headers, data


def _head_size(url):
    req = urllib.request.Request(url, headers=SEGMENT_HEADERS, method='HEAD')
    with _opener().open(req, timeout=6.0) as resp:
        length = resp.headers.get('Content-Length')
        accept_ranges = (resp.headers.get('Accept-Ranges') or '').lower()
        try:
            total = int(length) if length else 0
        except ValueError:
            total = 0
        return total, 'bytes' in accept_ranges


def _download_parallel(url, total):
    chunk = (total + SEG_PARALLEL - 1) // SEG_PARALLEL
    parts = []
    for idx in range(SEG_PARALLEL):
        start = idx * chunk
        end = min(total - 1, start + chunk - 1)
        if start > end:
            break
        parts.append((start, end))
    results = [None] * len(parts)

    def _fetch(i, start, end):
        headers = dict(SEGMENT_HEADERS)
        headers['Range'] = 'bytes=%d-%d' % (start, end)
        status, _resp_headers, data = _http_get(url, headers, timeout=15.0)
        if status not in (200, 206):
            raise GehuaError('Range 分片返回 HTTP %s' % status)
        results[i] = data

    threads = [threading.Thread(target=_fetch, args=(i, a, b), daemon=True)
               for i, (a, b) in enumerate(parts)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)
    if any(r is None for r in results):
        raise GehuaError('Range 并行下载超时')
    data = b''.join(results)
    if len(data) != total:
        raise GehuaError('Range 并行下载长度不一致 %d/%d' % (len(data), total))
    return data


def _download_segment(url):
    try:
        total, ranges_ok = _head_size(url)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 404):
            raise GehuaError('分片 HTTP %s' % exc.code) from None
        total, ranges_ok = 0, False
    except Exception:
        total, ranges_ok = 0, False
    if total > SEG_PARALLEL_MIN and ranges_ok and total <= SEGMENT_MAX_BYTES:
        try:
            return _download_parallel(url, total)
        except Exception:
            pass
    status, _headers, data = _http_get(url, SEGMENT_HEADERS, timeout=20.0)
    if status not in (200, 206) or not data:
        raise GehuaError('分片返回 HTTP %s' % status)
    return data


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
        ev.wait(timeout=25.0)
        return _cache_get(token)
    try:
        # 刷新期间令牌地址可能更新，下载时重新取一次最新地址
        latest = _lookup(token)
        url = latest[0] if latest else entry[0]
        data = _download_segment(url)
        if len(data) < 188 or data[:1] == b'<':
            raise GehuaError('分片内容无效')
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
    except GehuaError:
        return None
    except Exception:
        return None
    if not data:
        return None
    status, body, extra = _slice_range(data, range_header)
    return status, 'video/mp2t', body, extra


def status():
    now = time.time()
    with _lock:
        url_cached = len(_final_urls)
        ok_cnt = len([1 for ts in _last_ok.values() if now - ts < 120])
        err_cnt = len(_last_error)
        last_error = next(reversed(_last_error.values()), '') if _last_error else ''
        ok_ts, err_ts = _last_ok_ts, _last_err_ts
        cooldown = max(0, int(_blocked_until - now))
        blocked_reason = _blocked_reason
    with _seg_cache_lock:
        cache_mb = round(_seg_cache_bytes / 1048576.0, 1)
    return {'provider': 'gehua', 'channels': len(CHANNELS), 'url_cached': url_cached,
            'recent_ok': ok_cnt, 'recent_err': err_cnt, 'seg_cache_mb': cache_mb,
            'cooldown_remaining_sec': cooldown, 'blocked_reason': blocked_reason,
            'last_error': last_error, 'last_ok_at': int(ok_ts), 'last_error_at': int(err_ts),
            'last_ok_age_sec': (int(now - ok_ts) if ok_ts else None), 'last_error_age_sec': (int(now - err_ts) if err_ts else None)}

