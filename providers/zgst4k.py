"""超高清（4K/8K）卫视 provider —— 13 路卫视 4K 超高清频道（均 4K 及以上）。

数据源：中国视听 App「超高清频道」列表接口（POST getColumnAllList, columnId=350），
每次刷新返回带新鲜签名的直播地址（播放地址约 1 小时有效），本模块在网关内
本地生成请求校验并缓存结果，按需刷新，不依赖任何外部设备。
- 上游接口偶发返回「参数错误」时自动改试 column/getColumnList；
- 内置 token 失效（返回 400 请重新登录）时自动调用 web/user/getVisitor 换取新访客 token 重试；
- 上游接口不可用时，有静态/备用线路的频道（河北、浙江、江苏）继续走备用线路，不随接口一起失效。

线路说明：
- 候选优先级（2026-12-25 调整）：探测确认的官方静态优质源首选（免 token，最稳，
  中国视听接口故障时仍可播）→ API 新鲜签名地址 → 公开备用线路 → RTMP 转封装兜底；
  同一地址在多来源重复时自动去重，保持优先级顺序；
- 河北/江西/重庆/贵州 4K 已纳入官方静态优质源首选：河北 H.264 真4K ~7.4M（正式静态、
  免 token 最稳），江西/重庆/贵州 HEVC 真4K（重庆/贵州为含 test 字样的试播静态地址）；
- 东方/湖南为探测确认的低码率源（东方真4K ~2M、湖南实为1080p ~0.5M），仅经
  QUALITY_NOTE 标注画质一般，不改频道名（避免破坏台标/EPG 映射）；
- 浙江卫视 4K 上游为 RTMP，自动改用公开 HLS 线路；
- 辽宁卫视 4K 上游仅 RTMP，由本机 ffmpeg 转封装为 HLS 后下发；
- 广东卫视4K 上游 CDN 校验 UA，使用 aliplayer UA 即可正常播放；
- 江西卫视4K 上游 CDN 同时校验 UA 与 Referer：UA 需为 AliPlayer 格式（aliplayer(appv=...)），
  Referer 需含 chinaaudiovisual.cn（API 来源与静态源均经 REFERER_HOSTS 自动携带），满足后即可正常播放；
- 同频道多线路：浙江/江苏/贵州/深圳（各 2 条）在订阅中以相同频道名重复列出多条线路
  （路由 /<slug>_alt.m3u8），只收录 4K 及以上线路；湖南上游（中国视听/芒果TV）与 fz、
  固定路径均为同一路 mgtv 流，重复线路无意义，已只保留主线路；
- 天津/四川官方源重新纳入超高清分组（原卫视分组不受影响）；东方 1080p
  备用线路也已移除。

对外接口（供主程序调用）：
    GROUP                         分组名 "超高清"
    channel_list()                -> [{'slug','name','base'} ...] 13 路卫视 4K
    is_channel(slug)              -> bool
    alt_lines(slug)               -> ['<slug>_alt', ...] 同频道其它线路路由
    alt_channel_list()            -> [{'slug','channel','name'} ...] 所有多线路条目
    is_alt_channel(slug)          -> bool
    relay_playlist(slug, proto, host) -> str  重写后的 m3u8（分片/子列表指向网关）
    relay_playlist_alt(slug, proto, host) -> str  同频道其它线路 m3u8
    relay_playlist_token(token, proto, host) -> str  子播放列表中转
    relay_segment(token, range_header=None)  -> (status, ctype, bytes, headers) | None
    restream_segment(slug, name)  -> bytes | None  ffmpeg 转封装分片
    status()                      -> dict
    warm()                        -> None
"""
from __future__ import annotations

import atexit
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

GROUP = '超高清'

API_URL = 'https://api.chinaaudiovisual.cn/column/getColumnAllList'
API_URL_ALT = 'https://api.chinaaudiovisual.cn/column/getColumnList'
API_VISITOR_URL = 'https://api.chinaaudiovisual.cn/web/user/getVisitor'
API_BODY = ('columnId=350&cityId=0&provinceId=0&version=1.1.4'
            '&token=PhbzeFtBVw9v3cOt4YY9AbY%2Bho5WJmxwWG1TClxNcpc%3D')
API_KEY = b'01234567890123450123456789012345'
API_TTL = 600.0            # 地址缓存 10 分钟（上游地址约 1 小时有效）
API_STALE_MAX = 3300.0     # 接口异常时旧地址最多继续使用 55 分钟
API_TIMEOUT = 8.0

UA = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
      'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36')
API_UA = 'okhttp/3.11.0'
API_REFERER = 'https://api.chinaaudiovisual.cn/'
# 个别上游 CDN 校验 UA：广东卫视4K 需 aliplayer，否则 403；
# 江西卫视4K 需完整 AliPlayer UA 且 Referer 含 chinaaudiovisual.cn，否则 403
ALIPLAYER_UA = ('aliplayer(appv=1.1.4&av=7.2.0&av2=7.2.0&os=android&ov=7.1.1'
                '&dm=sdk_google_phone_armv7)')
UA_OVERRIDE = {
    'chinaaudiovisual.gdtv.cn': 'aliplayer',
    'play4k-live-hls.jxtvcn.com.cn': ALIPLAYER_UA,
}
# 即使作为静态源（非 API 来源）也必须携带 Referer 的 CDN：
# 江西卫视4K 上游同时校验 UA 与 Referer；重庆卫视4K 上游校验 Referer，缺则 403。
REFERER_HOSTS = {'play4k-live-hls.jxtvcn.com.cn', 'lwhtest.cbgcloud.cn'}
FETCH_TIMEOUT = 12.0
PLAYLIST_MAX_BYTES = 2 * 1024 * 1024
SEGMENT_MAX_BYTES = 40 * 1024 * 1024
TOKEN_TTL = 900.0
TOKEN_MAX = 20000
# 播放列表缓存延长到 3s：播放器约每 3s(EXTINF)刷一次列表，缓存可吸收重复回源，
# 降低源站频控(江西4K上游对短时高频请求会临时 403)触发概率。
PLAYLIST_CACHE_TTL = 3.0
# 回源失败时旧列表的最长续用时间。必须小于源站窗口(江西仅 9s)，
# 否则旧列表里的分片已被源站淘汰，玩家请求会 404。
PLAYLIST_STALE_MAX = 6.0
FETCH_BACKOFF_SEC = 3.0   # 源站失败/403 后退避，期间不再打源站

# 主线路失败时自动切换的同频道 4K 线路（均为真 4K）
FZ_ALT = {
    'zjws4k': ['http://ali-xwl.cztv.com/live/channel4k2160p.m3u8',
               'http://45.192.97.170:8880/play/6561.m3u8'],
    'jsws4k': ['http://45.192.97.170:8880/play/10116.m3u8'],
}
# 官方静态优质源（无需 token，2026-12-25 逐台探测确认的真 4K/高清）：
# 作为首选候选 + API 故障兜底——即使中国视听接口不可用，这些频道仍能播。
# - 河北：H.264 真4K ~7.4M（正式静态地址，最稳，免 token）；
# - 江西：HEVC 真4K ~5.6M（静态，需 aliplayer UA + Referer，见 REFERER_HOSTS）；
# - 重庆：HEVC 真4K ~5.4M（试播静态地址，需 Referer，见 REFERER_HOSTS）；
# - 贵州：HEVC 真4K ~5.5M（试播静态地址，含 test 字样，长期稳定性待观察）。
PRIMARY_STATIC = {
    'hebws4k': ['https://event.pull.hebtv.com/live/live101.m3u8'],
    'jxws4k': ['https://play4k-live-hls.jxtvcn.com.cn/live-city/tv_jxtv1.m3u8'],
    'cqws4k': ['https://lwhtest.cbgcloud.cn/live/cqtv_4k_test.m3u8'],
    'gzws4k': ['https://gc6b9g2jvpee.gzstv.com/live/20261203zbtest_4K.m3u8'],
}
# 订阅中的同频道多线路条目：频道 -> 线路地址列表
# 对应路由 <slug>_alt.m3u8、<slug>_alt2.m3u8 ...（订阅里频道名保持一致）
ALT_LINES = {
    'zjws4k': ['http://45.192.97.170:8880/play/6561.m3u8'],
    'jsws4k': ['http://45.192.97.170:8880/play/10116.m3u8'],
    'gzws4k': ['https://gc6b9g2jvpee.gzstv.com/live/20261203zbtest_4K.m3u8'],
    'szws4k': ['http://livepull-tcyzb.sztv.com.cn/4KBack.m3u8'],
}

# 顺序与中国视听超高清列表一致（河北为官方静态 4K 源）
CHANNELS = [
    {'slug': 'bjws4k', 'name': '北京卫视4K', 'base': 'bjws', 'key': '北京卫视'},
    {'slug': 'tjws4k', 'name': '天津卫视4K', 'base': 'tjws', 'key': '天津卫视'},
    {'slug': 'lnws4k', 'name': '辽宁卫视4K', 'base': 'lnws', 'key': '辽宁卫视'},
    {'slug': 'dfws4k', 'name': '东方卫视4K', 'base': 'dfws', 'key': '东方卫视'},
    {'slug': 'jsws4k', 'name': '江苏卫视4K', 'base': 'jsws', 'key': '江苏卫视'},
    {'slug': 'zjws4k', 'name': '浙江卫视4K', 'base': 'zjws', 'key': '浙江卫视'},
    {'slug': 'jxws4k', 'name': '江西卫视4K', 'base': 'jxws', 'key': '江西卫视'},
    {'slug': 'sdws4k', 'name': '山东卫视4K', 'base': 'sdws', 'key': '山东卫视'},
    {'slug': 'hnws4k', 'name': '湖南卫视4K', 'base': 'hnws', 'key': '湖南卫视'},
    {'slug': 'gdws4k', 'name': '广东卫视4K', 'base': 'gdws', 'key': '广东卫视'},
    {'slug': 'cqws4k', 'name': '重庆卫视4K', 'base': 'cqws', 'key': '重庆卫视'},
    {'slug': 'scws4k', 'name': '四川卫视4K', 'base': 'scws', 'key': '四川卫视'},
    {'slug': 'gzws4k', 'name': '贵州卫视4K', 'base': 'gzws', 'key': '贵州卫视'},
    {'slug': 'szws4k', 'name': '深圳卫视4K', 'base': 'szws', 'key': '深圳卫视'},
    {'slug': 'hebws4k', 'name': '河北卫视4K', 'base': 'hebws', 'key': '河北卫视'},
]
CHANNEL_BY_SLUG = {c['slug']: c for c in CHANNELS}

# 探测确认的低码率源（分辨率达标但画质压缩重）：仅标注，不改频道名，
# 避免破坏主程序按 slug/name 的台标与 EPG 映射。经 status() 暴露供诊断查看。
QUALITY_NOTE = {
    'dfws4k': '东方卫视4K：真 4K 分辨率但码率偏低(~2Mbps)，画质一般',
    'hnws4k': '湖南卫视4K：实为 1080p 且码率极低(~0.5Mbps)，画质一般',
}


def _alt_slug(channel, index):
    return channel + ('_alt' if index == 0 else '_alt%d' % (index + 1))


ALT_ROUTES = {}
ALT_BY_CHANNEL = {}
for _channel, _urls in ALT_LINES.items():
    ALT_BY_CHANNEL[_channel] = []
    for _idx, _url in enumerate(_urls):
        _route = _alt_slug(_channel, _idx)
        ALT_ROUTES[_route] = (_channel, _url)
        ALT_BY_CHANNEL[_channel].append(_route)

RESTREAM_MAX_AGE = 2400.0   # RTMP 地址约 1 小时有效，40 分钟后主动换新地址重启
RESTREAM_START_TIMEOUT = 15.0

_lock = threading.RLock()
_api_urls = {}            # slug -> 上游地址
_api_at = 0.0
_api_error = ''
_api_token = ''           # 自动换取的新访客 token（空则沿用 API_BODY 内置 token）
_api_refresh_lock = threading.Lock()
_last_ok = {}             # slug -> (timestamp, source)
_last_error = {}          # slug -> str
_last_source = {}

_token_lock = threading.Lock()
_tokens = {}              # token -> (url, headers, expires_at, kind)

_pl_cache = {}            # (slug_or_token, proto, host) -> (text, at)
_pl_refresh_lock = threading.Lock()   # 保护 _pl_key_locks 字典
_pl_key_locks = {}        # key -> Lock，请求去重：同一 key 同时只允许一个线程回源
_pl_backoff = {}          # key -> 退避截止时间戳（回源失败后短暂不再打源站）

_restream_lock = threading.RLock()
_restream = {}            # slug -> {'proc','url','started','dir'}


class ZgstError(RuntimeError):
    pass


# ---------- 本地请求校验生成（纯 Python AES-256-ECB，无第三方依赖） ----------
_SBOX = (99, 124, 119, 123, 242, 107, 111, 197, 48, 1, 103, 43, 254, 215, 171, 118, 202, 130, 201, 125, 250, 89, 71, 240,
         173, 212, 162, 175, 156, 164, 114, 192, 183, 253, 147, 38, 54, 63, 247, 204, 52, 165, 229, 241, 113, 216, 49, 21,
         4, 199, 35, 195, 24, 150, 5, 154, 7, 18, 128, 226, 235, 39, 178, 117, 9, 131, 44, 26, 27, 110, 90, 160, 82, 59,
         214, 179, 41, 227, 47, 132, 83, 209, 0, 237, 32, 252, 177, 91, 106, 203, 190, 57, 74, 76, 88, 207, 208, 239,
         170, 251, 67, 77, 51, 133, 69, 249, 2, 127, 80, 60, 159, 168, 81, 163, 64, 143, 146, 157, 56, 245, 188, 182,
         218, 33, 16, 255, 243, 210, 205, 12, 19, 236, 95, 151, 68, 23, 196, 167, 126, 61, 100, 93, 25, 115, 96, 129,
         79, 220, 34, 42, 144, 136, 70, 238, 184, 20, 222, 94, 11, 219, 224, 50, 58, 10, 73, 6, 36, 92, 194, 211, 172,
         98, 145, 149, 228, 121, 231, 200, 55, 109, 141, 213, 78, 169, 108, 86, 244, 234, 101, 122, 174, 8, 186, 120,
         37, 46, 28, 166, 180, 198, 232, 221, 116, 31, 75, 189, 139, 138, 112, 62, 181, 102, 72, 3, 246, 14, 97, 53,
         87, 185, 134, 193, 29, 158, 225, 248, 152, 17, 105, 217, 142, 148, 155, 30, 135, 233, 206, 85, 40, 223, 140,
         161, 137, 13, 191, 230, 66, 104, 65, 153, 45, 15, 176, 84, 187, 22)
_RCON = (1, 2, 4, 8, 16, 32, 64, 128, 27, 54)


def _xtime(a):
    return (a << 1 ^ 283) & 255 if a & 128 else a << 1 & 255


def _aes256_key_schedule(key):
    w = [int.from_bytes(key[i:i + 4], 'big') for i in range(0, 32, 4)]
    for i in range(8, 60):
        temp = w[i - 1]
        if i % 8 == 0:
            temp = (_SBOX[temp >> 16 & 255] << 24 | _SBOX[temp >> 8 & 255] << 16 |
                    _SBOX[temp & 255] << 8 | _SBOX[temp >> 24 & 255])
            temp ^= _RCON[i // 8 - 1] << 24
        elif i % 8 == 4:
            temp = (_SBOX[temp >> 24 & 255] << 24 | _SBOX[temp >> 16 & 255] << 16 |
                    _SBOX[temp >> 8 & 255] << 8 | _SBOX[temp & 255])
        w.append(w[i - 8] ^ temp)
    return [b''.join(word.to_bytes(4, 'big') for word in w[i:i + 4]) for i in range(0, 60, 4)]


def _aes256_encrypt_block_rk(rk, block):
    s = bytearray(block)
    for i in range(16):
        s[i] ^= rk[0][i]
    for rnd in range(1, 14):
        for i in range(16):
            s[i] = _SBOX[s[i]]
        s[1], s[5], s[9], s[13] = s[5], s[9], s[13], s[1]
        s[2], s[6], s[10], s[14] = s[10], s[14], s[2], s[6]
        s[3], s[7], s[11], s[15] = s[15], s[3], s[7], s[11]
        for c in range(4):
            a0, a1, a2, a3 = s[4 * c], s[4 * c + 1], s[4 * c + 2], s[4 * c + 3]
            s[4 * c] = _xtime(a0) ^ (_xtime(a1) ^ a1) ^ a2 ^ a3
            s[4 * c + 1] = a0 ^ _xtime(a1) ^ (_xtime(a2) ^ a2) ^ a3
            s[4 * c + 2] = a0 ^ a1 ^ _xtime(a2) ^ (_xtime(a3) ^ a3)
            s[4 * c + 3] = _xtime(a0) ^ a0 ^ a1 ^ a2 ^ _xtime(a3)
        for i in range(16):
            s[i] ^= rk[rnd][i]
    for i in range(16):
        s[i] = _SBOX[s[i]]
    s[1], s[5], s[9], s[13] = s[5], s[9], s[13], s[1]
    s[2], s[6], s[10], s[14] = s[10], s[14], s[2], s[6]
    s[3], s[7], s[11], s[15] = s[15], s[3], s[7], s[11]
    for i in range(16):
        s[i] ^= rk[14][i]
    return bytes(s)


def _aes256_ecb_pkcs7(key, data):
    rk = _aes256_key_schedule(key)
    pad_len = 16 - len(data) % 16
    data = data + bytes([pad_len]) * pad_len
    return b''.join(_aes256_encrypt_block_rk(rk, data[i:i + 16]) for i in range(0, len(data), 16))


def _make_sign(url, params):
    qs = '&'.join('%s=%s' % (k, urllib.parse.quote_plus(str(params[k]), safe='*'))
                  for k in sorted(params))
    plain = json.dumps({'time': str(int(time.time() * 1000)), 'params': qs, 'url': url},
                       separators=(',', ':'), ensure_ascii=False)
    plain = (plain.replace('&', '\\u0026').replace('=', '\\u003d')
             .replace('<', '\\u003c').replace('>', '\\u003e'))
    return base64.b64encode(_aes256_ecb_pkcs7(API_KEY, plain.encode('utf-8'))).decode('ascii')


# ---------- 上游地址获取与缓存 ----------
def _api_params():
    params = dict(urllib.parse.parse_qsl(API_BODY, keep_blank_values=True))
    if _api_token:
        params['token'] = _api_token
    return params


def _post_api(url, params):
    body = urllib.parse.urlencode(params)
    req = urllib.request.Request(url, data=body.encode(), method='POST',
                                 headers={'sign': _make_sign(url, params),
                                          'Content-Type': 'application/x-www-form-urlencoded',
                                          'User-Agent': API_UA})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=API_TIMEOUT) as resp:
        return json.loads(resp.read(1024 * 1024).decode('utf-8', 'replace'))


def _api_login_expired(payload):
    return payload.get('code') == 400 or '重新登录' in str(payload.get('msg') or '')


def _refresh_visitor_token():
    global _api_token
    payload = _post_api(API_VISITOR_URL, {})
    data = payload.get('data')
    token = str(data.get('token') or '') if isinstance(data, dict) else ''
    if payload.get('code') != 0 or not token:
        raise ZgstError('访客令牌获取失败: %s' % json.dumps(payload, ensure_ascii=False)[:100])
    _api_token = token
    return token


def _refresh_api():
    global _api_urls, _api_at, _api_error
    params = _api_params()
    payload = _post_api(API_URL, params)
    if payload.get('code') != 0 or not isinstance(payload.get('data'), list):
        if _api_login_expired(payload):
            params = _api_params()
            params['token'] = _refresh_visitor_token()
            payload = _post_api(API_URL, params)
    if payload.get('code') != 0 or not isinstance(payload.get('data'), list):
        # 旧接口偶发返回「参数错误」时改试新接口 column/getColumnList
        try:
            alt = _post_api(API_URL_ALT, params)
            if alt.get('code') == 0 and isinstance(alt.get('data'), list):
                payload = alt
        except Exception:
            pass
    if payload.get('code') != 0 or not isinstance(payload.get('data'), list):
        raise ZgstError('上游返回异常: %s' % json.dumps(payload, ensure_ascii=False)[:120])
    found = {}
    for item in payload['data']:
        ma = item.get('mediaAsset') or {}
        title = str(ma.get('title') or '')
        url = str(ma.get('url') or '')
        if not title or not url:
            continue
        for ch in CHANNELS:
            if ch['key'] in title:
                found[ch['slug']] = url
                break
    if not found:
        raise ZgstError('上游未返回可用 4K 频道')
    with _lock:
        _api_urls = found
        _api_at = time.time()
        _api_error = ''
    return found


def _ensure_api():
    global _api_error
    with _lock:
        if _api_urls and time.time() - _api_at < API_TTL:
            return dict(_api_urls)
    with _api_refresh_lock:
        with _lock:
            if _api_urls and time.time() - _api_at < API_TTL:
                return dict(_api_urls)
        try:
            return _refresh_api()
        except Exception as exc:
            with _lock:
                _api_error = '%s: %s' % (type(exc).__name__, exc)
                if _api_urls and time.time() - _api_at < API_STALE_MAX:
                    return dict(_api_urls)
            raise ZgstError('上游地址获取失败: %s' % exc) from None


# ---------- 中转令牌 ----------
_URI_ATTR_RE = re.compile(r'URI="([^"]+)"')


def _register(url, headers, kind):
    token = hashlib.md5((kind + '|' + url).encode('utf-8')).hexdigest()[:16]
    now = time.time()
    with _token_lock:
        if len(_tokens) >= TOKEN_MAX:
            for key, value in list(_tokens.items()):
                if value[2] <= now:
                    _tokens.pop(key, None)
            if len(_tokens) >= TOKEN_MAX:
                _tokens.clear()
        _tokens[token] = (url, dict(headers), now + TOKEN_TTL, kind)
    return token


def _lookup(token, kind):
    now = time.time()
    with _token_lock:
        entry = _tokens.get(token)
        if entry and (entry[2] <= now or entry[3] != kind):
            _tokens.pop(token, None)
            entry = None
    return entry


def _headers_for(url, from_api):
    host = (urllib.parse.urlsplit(url).hostname or '').lower()
    headers = {'User-Agent': UA_OVERRIDE.get(host, UA), 'Accept': '*/*'}
    if from_api or host in REFERER_HOSTS:
        headers['Referer'] = API_REFERER
    return headers


def _is_playlist_url(url):
    path = urllib.parse.urlsplit(url).path.lower()
    return path.endswith('.m3u8') or path.endswith('.m3u')


def _rewrite_uri(raw, base_url, headers, proto, host):
    raw = raw.strip()
    if not raw:
        return raw
    target = urllib.parse.urljoin(base_url, raw)
    if not target.startswith(('http://', 'https://')):
        return raw
    kind = 'p' if _is_playlist_url(target) else 's'
    token = _register(target, headers, kind)
    if kind == 'p':
        return '%s://%s/zgst4k_p/%s.m3u8' % (proto, host, token)
    return '%s://%s/zgst4k_s/%s.ts' % (proto, host, token)


def _rewrite_playlist(text, base_url, headers, proto, host):
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith('#'):
            if 'URI="' in s:
                s = _URI_ATTR_RE.sub(
                    lambda m: 'URI="%s"' % _rewrite_uri(m.group(1), base_url, headers, proto, host),
                    s)
            out.append(s)
        else:
            out.append(_rewrite_uri(s, base_url, headers, proto, host))
    return '\n'.join(out) + '\n'


def _open(url, headers, timeout=FETCH_TIMEOUT):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers=headers)
    return opener.open(req, timeout=timeout)


def _fetch_playlist(url, headers):
    with _open(url, headers) as resp:
        raw = resp.read(PLAYLIST_MAX_BYTES)
        final_url = resp.geturl()
        status = resp.status
    text = raw.decode('utf-8', 'replace')
    if status != 200 or '#EXTM3U' not in text:
        raise ZgstError('上游返回无效播放列表')
    return text, final_url


def _key_lock(key):
    with _pl_refresh_lock:
        lk = _pl_key_locks.get(key)
        if lk is None:
            lk = threading.Lock()
            _pl_key_locks[key] = lk
        return lk


def _get_playlist_cached(key, fetcher):
    """带 [请求去重 + 退避 + stale 兜底] 的播放列表读取。

    fetcher() -> str：回源拉列表并重写，成功返回文本、失败抛异常。
    优先返回 TTL 内缓存；回源失败且在退避期/STALE 窗口内时返回旧缓存，
    避免源站偶发 403 直接导致网关 502 断流。
    """
    now = time.time()
    with _lock:
        cached = _pl_cache.get(key)
    if cached and now - cached[1] < PLAYLIST_CACHE_TTL:
        return cached[0]
    # 请求去重：同一 key 只允许一个线程真正回源，其余等锁后复用结果
    lk = _key_lock(key)
    with lk:
        now = time.time()
        with _lock:
            cached = _pl_cache.get(key)
            until = _pl_backoff.get(key, 0.0)
        if cached and now - cached[1] < PLAYLIST_CACHE_TTL:
            return cached[0]
        if until > now and cached and now - cached[1] < PLAYLIST_STALE_MAX:
            return cached[0]  # 退避期内不回源，直接给旧列表
        try:
            text = fetcher()
            with _lock:
                if len(_pl_cache) > 256:
                    _pl_cache.clear()
                _pl_cache[key] = (text, time.time())
                _pl_backoff.pop(key, None)
            return text
        except Exception:
            with _lock:
                _pl_backoff[key] = time.time() + FETCH_BACKOFF_SEC
            if cached and now - cached[1] < PLAYLIST_STALE_MAX:
                return cached[0]  # stale-while-error：源站临时失败不立刻断流
            raise


# ---------- RTMP 转封装（仅辽宁卫视 4K 使用） ----------
def _restream_dir(slug):
    return os.path.join(tempfile.gettempdir(), 'ysp-zgst4k', slug)


def _stop_restream(slug):
    entry = _restream.pop(slug, None)
    if not entry:
        return
    proc = entry.get('proc')
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def _start_restream(slug, rtmp_url):
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg:
        raise ZgstError('未找到 ffmpeg，无法转封装 RTMP 线路')
    directory = _restream_dir(slug)
    shutil.rmtree(directory, ignore_errors=True)
    os.makedirs(directory, exist_ok=True)
    log_path = os.path.join(directory, 'ffmpeg.log')
    cmd = [ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'error',
           '-rw_timeout', '15000000', '-i', rtmp_url,
           '-c', 'copy', '-f', 'hls', '-hls_time', '4', '-hls_list_size', '6',
           '-hls_flags', 'delete_segments+omit_endlist',
           '-hls_segment_filename', os.path.join(directory, 'seg_%05d.ts'),
           os.path.join(directory, 'index.m3u8')]
    log_file = open(log_path, 'ab')
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=log_file,
                            stdin=subprocess.DEVNULL)
    entry = {'proc': proc, 'url': rtmp_url, 'started': time.time(), 'dir': directory,
             'log': log_path}
    with _restream_lock:
        _restream[slug] = entry
    return entry


def _restream_playlist(slug, rtmp_url, proto, host):
    now = time.time()
    with _restream_lock:
        entry = _restream.get(slug)
        alive = bool(entry and entry['proc'].poll() is None)
        if alive and now - entry['started'] < RESTREAM_MAX_AGE:
            pass
        else:
            if alive:
                _stop_restream(slug)
            entry = _start_restream(slug, rtmp_url)
    directory = entry['dir']
    index_path = os.path.join(directory, 'index.m3u8')
    deadline = time.time() + RESTREAM_START_TIMEOUT
    text = ''
    while time.time() < deadline:
        if entry['proc'].poll() is not None:
            break
        if os.path.isfile(index_path):
            try:
                text = open(index_path, encoding='utf-8', errors='replace').read()
            except OSError:
                text = ''
            if text.count('#EXTINF:') >= 2:
                break
        time.sleep(0.25)
    if not text or '#EXTM3U' not in text or '#EXTINF:' not in text:
        tail = ''
        try:
            tail = open(entry.get('log', ''), encoding='utf-8', errors='replace').read()[-160:]
        except OSError:
            pass
        with _restream_lock:
            if _restream.get(slug) is entry:
                _stop_restream(slug)
        raise ZgstError('RTMP 线路转封装失败 %s' % tail.strip().replace('\n', ' ')[:120])
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith('#'):
            out.append(s)
        else:
            out.append('%s://%s/zgst4k_r/%s/%s' % (proto, host, slug, s))
    return '\n'.join(out) + '\n'


def _cleanup_restream():
    with _restream_lock:
        for slug in list(_restream.keys()):
            _stop_restream(slug)


atexit.register(_cleanup_restream)


def restream_segment(slug, name):
    if slug not in CHANNEL_BY_SLUG or not re.fullmatch(r'seg_\d{5}\.ts', name or ''):
        return None
    path = os.path.join(_restream_dir(slug), name)
    try:
        with open(path, 'rb') as stream:
            return stream.read(SEGMENT_MAX_BYTES)
    except OSError:
        return None


# ---------- 对外接口 ----------
def channel_list():
    return [dict(c) for c in CHANNELS]


def is_channel(slug):
    return slug in CHANNEL_BY_SLUG


ALT_CHANNEL_BY_SLUG = {route: info[0] for route, info in ALT_ROUTES.items()}


def alt_lines(slug):
    return list(ALT_BY_CHANNEL.get(slug, []))


def alt_channel_list():
    out = []
    for ch in CHANNELS:
        for route in ALT_BY_CHANNEL.get(ch['slug'], []):
            out.append({'slug': route, 'channel': ch['slug'], 'name': ch['name']})
    return out


def is_alt_channel(slug):
    return slug in ALT_ROUTES


def _candidates(slug):
    """返回 [(url, headers, is_rtmp, source)]，按优先级排序：
    1) 探测确认的官方静态优质源（免 token，最稳，API 故障时仍可播）——首选；
    2) API 新鲜签名地址；3) 公开备用线路；RTMP 转封装最后兜底。
    同一地址在多个来源重复时去重，保持优先级顺序。"""
    http_cands = []
    rtmp_cands = []
    # 1) 首选：官方静态优质源
    for static_url in PRIMARY_STATIC.get(slug, []):
        http_cands.append((static_url, _headers_for(static_url, False), False, 'zgst4k-static'))
    # 2) 次选：API 新鲜地址
    api = {}
    api_error = None
    try:
        api = _ensure_api()
    except Exception as exc:
        api_error = exc
    api_url = api.get(slug) or ''
    if api_url:
        if api_url.startswith(('http://', 'https://')):
            http_cands.append((api_url, _headers_for(api_url, True), False, 'zgst4k'))
        elif api_url.startswith('rtmp://'):
            rtmp_cands.append((api_url, {}, True, 'zgst4k-rtmp'))
    # 3) 公开备用线路
    for alt in FZ_ALT.get(slug, []):
        http_cands.append((alt, _headers_for(alt, False), False, 'zgst4k-alt'))
    if not http_cands and not rtmp_cands and api_error is not None:
        raise api_error
    seen = set()
    ordered = []
    for cand in http_cands + rtmp_cands:
        if cand[0] in seen:
            continue
        seen.add(cand[0])
        ordered.append(cand)
    return ordered


def relay_playlist(slug, proto, host):
    ch = CHANNEL_BY_SLUG.get(slug)
    if not ch:
        raise ZgstError('未知超高清频道')
    key = (slug, proto, host)

    def fetcher():
        errors = []
        candidates = _candidates(slug)
        if not candidates:
            raise ZgstError('暂无可用上游地址')
        for url, headers, is_rtmp, source in candidates:
            try:
                if is_rtmp:
                    text = _restream_playlist(slug, url, proto, host)
                else:
                    upstream, final_url = _fetch_playlist(url, headers)
                    text = _rewrite_playlist(upstream, final_url, headers, proto, host)
                with _lock:
                    _last_ok[slug] = (time.time(), source)
                    _last_source[slug] = source
                    _last_error.pop(slug, None)
                return text
            except Exception as exc:
                errors.append('%s: %s' % (type(exc).__name__, str(exc)[:100]))
                continue
        message = '; '.join(errors)[:240]
        with _lock:
            _last_error[slug] = message
        raise ZgstError(message or '上游不可用')

    return _get_playlist_cached(key, fetcher)


def relay_playlist_alt(alt_slug, proto, host):
    """同频道其它线路（/<slug>_alt.m3u8、/<slug>_alt2.m3u8 ...）：只走该条固定线路。"""
    entry = ALT_ROUTES.get(alt_slug)
    if not entry:
        raise ZgstError('未知备用线路')
    _channel, url = entry
    key = (alt_slug, proto, host)

    def fetcher():
        headers = _headers_for(url, False)
        try:
            upstream, final_url = _fetch_playlist(url, headers)
            text = _rewrite_playlist(upstream, final_url, headers, proto, host)
        except Exception as exc:
            message = '%s: %s' % (type(exc).__name__, str(exc)[:100])
            with _lock:
                _last_error[alt_slug] = message
            raise ZgstError(message)
        with _lock:
            _last_ok[alt_slug] = (time.time(), 'zgst4k-alt')
            _last_error.pop(alt_slug, None)
        return text

    return _get_playlist_cached(key, fetcher)


def relay_playlist_token(token, proto, host):
    entry = _lookup(token, 'p')
    if not entry:
        raise ZgstError('中转地址已过期')
    url, headers, _expires, _kind = entry
    key = (token, proto, host)

    def fetcher():
        upstream, final_url = _fetch_playlist(url, headers)
        return _rewrite_playlist(upstream, final_url, headers, proto, host)

    return _get_playlist_cached(key, fetcher)


def relay_segment(token, range_header=None):
    entry = _lookup(token, 's')
    if not entry:
        return None
    url, headers, _expires, _kind = entry
    headers = dict(headers)
    if range_header:
        headers['Range'] = range_header
    try:
        with _open(url, headers, timeout=20.0) as resp:
            data = resp.read(SEGMENT_MAX_BYTES)
            status = resp.status
            ctype = resp.headers.get('Content-Type') or 'video/mp2t'
            extra = {}
            for name in ('Content-Range', 'Accept-Ranges', 'Content-Length'):
                value = resp.headers.get(name)
                if value:
                    extra[name] = value
            if 'Content-Length' in extra:
                extra.pop('Content-Length', None)
            return status, ctype, data, extra
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 404):
            return None
        raise
    except Exception:
        return None


def warm():
    try:
        _ensure_api()
    except Exception:
        pass


def status():
    now = time.time()
    with _lock:
        api_ok = bool(_api_urls)
        age = int(now - _api_at) if _api_at else -1
        api_error = _api_error
        ok_cnt = len([1 for ts, _s in _last_ok.values() if now - ts < 120])
        err_cnt = len(_last_error)
    with _restream_lock:
        restream = len([1 for e in _restream.values() if e['proc'].poll() is None])
    return {'channels': len(CHANNELS), 'api_ok': api_ok, 'api_age': age,
            'api_error': api_error, 'recent_ok': ok_cnt, 'recent_err': err_cnt,
            'restream': restream, 'quality_notes': dict(QUALITY_NOTE),
            'static_preferred': sorted(PRIMARY_STATIC)}

