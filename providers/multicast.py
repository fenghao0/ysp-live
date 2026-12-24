"""组播分组 provider —— 从公开组播转 HTTP 清单中自动挑选本地可用线路。

数据源：https://kakaxi.indevs.in/iptv.txt（各地公网 udpxy/rtp2httpd 代理，
把运营商组播转成 HTTP 裸 TS 长连接），只取「央视频道」「卫视频道」两个分组，
每行格式：频道名,http://IP:port/rtp|udp/组播地址$标签，标签为 省份+运营商+编号。

选源策略（部署在用户路由器上，只部署一次，本机国内 IP 归属基本不变）：
- 自动识别本机国内 IP 的省份 + 运营商（国内接口，不能用会走代理的 ipinfo），
  结果持久化缓存，12 小时复查一次；支持 YSP_MC_REGION（如 河北联通）强制覆盖；
- 第一层（网络归属）：同运营商+同省 → 同运营商最近省 → 同省其他运营商 → 物理最近省份，
  距离按省级坐标（省会经纬度）算大圆距离；同一标签多实例取编号最小的一条；
- 第二层（延迟+码率）：同运营商候选为默认选择；仅当同运营商源实测码率偏低(<4Mbps)
  且同省其他运营商候选码率 ≥ 其 1.5 倍、首包延迟达标(≤1.5s)时，才跨运营商替换；
  测速在后台按需并发进行（每路拉 1.5s 估算码率+首包耗时），结果缓存 6 小时，
  不常驻测速、不阻塞列表生成；测速未完成/失败时保持同运营商规则；
- 每个频道只输出一条最佳直连地址，不经过网关中转，无额外 CPU/内存开销；
- 清单 30 分钟刷新一次并缓存到 data 目录；识别失败或清单不可用时返回空，
  主程序据此不显示组播分组。

对外接口（供主程序调用）：
    GROUP_NAME                      分组名 "组播"
    enabled()                       -> bool（YSP_MC_ENABLED=0 可关闭）
    start(data_dir=None)            启动后台刷新线程并加载磁盘缓存
    set_data_dir(path)              设置缓存目录（不启动线程）
    ensure_fresh()                  按需唤醒后台刷新
    best(slug, name=None)           -> {'url','label','province','isp','tier','distance_km',...} | None
    status()                        -> dict
"""
from __future__ import annotations

import concurrent.futures
import json
import math
import os
import re
import threading
import time
import urllib.request

GROUP_NAME = '组播'
SOURCE_URL = 'https://kakaxi.indevs.in/iptv.txt'
GROUPS = ('央视频道', '卫视频道')

REFRESH_INTERVAL = 1800.0      # 组播清单 30 分钟刷新
REGION_RECHECK = 43200.0       # 本机地区 12 小时复查一次
RETRY_INTERVAL = 60.0          # 地区/清单缺失时的重试间隔
FETCH_TIMEOUT = 15.0
DETECT_TIMEOUT = 5.0
MAX_SOURCE_BYTES = 8 * 1024 * 1024

# 第二层测速：同运营商优先，仅码率差距明显（>=1.5 倍）且延迟达标时跨运营商
LOW_BITRATE_MBPS = 4.0         # 同运营商源低于该码率才考虑跨运营商替换
CROSS_ISP_RATIO = 1.5          # 跨运营商源码率至少达到同运营商源的 1.5 倍
PROBE_DURATION = 1.5           # 每路探测拉流时长（秒）
PROBE_MAX_BYTES = 8 * 1024 * 1024
PROBE_TTFT_MAX = 1.5           # 跨运营商源首包延迟上限（秒）
PROBE_TTL = 21600.0            # 测速结果缓存 6 小时
PROBE_WORKERS = 4              # 并发探测线程数
PROBE_RETRY_GAP = 20.0         # 探测线程巡检间隔

UA = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
      'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36')

# 省级行政区坐标（省会/首府 纬度, 经度），用于物理最近省份排序
PROVINCE_COORDS = {
    '北京': (39.90, 116.40), '天津': (39.13, 117.20), '河北': (38.04, 114.51),
    '山西': (37.87, 112.55), '内蒙古': (40.84, 111.75), '辽宁': (41.80, 123.43),
    '吉林': (43.90, 125.32), '黑龙江': (45.80, 126.53), '上海': (31.23, 121.47),
    '江苏': (32.06, 118.80), '浙江': (30.27, 120.15), '安徽': (31.82, 117.23),
    '福建': (26.07, 119.30), '江西': (28.68, 115.86), '山东': (36.65, 117.12),
    '河南': (34.75, 113.62), '湖北': (30.59, 114.31), '湖南': (28.23, 112.94),
    '广东': (23.13, 113.26), '广西': (22.82, 108.32), '海南': (20.04, 110.34),
    '重庆': (29.56, 106.55), '四川': (30.57, 104.07), '贵州': (26.65, 106.63),
    '云南': (25.04, 102.71), '西藏': (29.65, 91.14), '陕西': (34.34, 108.94),
    '甘肃': (36.06, 103.83), '青海': (36.62, 101.78), '宁夏': (38.49, 106.23),
    '新疆': (43.83, 87.62), '香港': (22.32, 114.17), '澳门': (22.20, 113.55),
    '台湾': (25.03, 121.57),
}

TIER_LABELS = {
    0: '同运营商同省',
    1: '同运营商最近省',
    2: '同省其他运营商',
    3: '最近省份',
}

_TAG_RE = re.compile(r'^([\u4e00-\u9fff]{2,6}?)(联通|电信|移动|广电)(\d+)$')
_ISP_RE = re.compile(r'(联通|电信|移动|广电)')
_IPV4_RE = re.compile(r'(\d{1,3}(?:\.\d{1,3}){3})')

_lock = threading.RLock()
_wake = threading.Event()
_probe_wake = threading.Event()
_started = False
_data_dir = ''
_source_path = ''
_region_path = ''
_probe_path = ''

_channels: dict[str, list[dict]] = {}
_updated_at = 0.0
_region: dict | None = None
_last_attempt = 0.0
_last_error = ''
_probe_cache: dict[str, dict] = {}   # url -> {'ts','mbps','ttfb','ok'}
_wanted: dict[str, str] = {}         # slug -> 组播清单中的频道名（只探测实际输出的频道）
_cross_choice: dict[str, bool] = {}  # slug -> 当前是否因码率优势选了跨运营商源
_probe_started = False


def _enabled() -> bool:
    raw = os.environ.get('YSP_MC_ENABLED', '1').strip().lower()
    return raw not in ('0', 'false', 'no', 'off')


def enabled() -> bool:
    return _enabled()


def _norm_province(s: str) -> str:
    s = (s or '').strip()
    for suf in ('维吾尔自治区', '壮族自治区', '回族自治区', '特别行政区', '自治区', '省', '市'):
        if s.endswith(suf) and len(s) > len(suf):
            return s[:-len(suf)]
    return s


def _norm_isp(s: str) -> str:
    s = (s or '').strip().lower()
    if '联通' in s or 'unicom' in s:
        return '联通'
    if '电信' in s or 'telecom' in s or 'chinanet' in s:
        return '电信'
    if '移动' in s or 'mobile' in s:
        return '移动'
    if '广电' in s or 'cbn' in s:
        return '广电'
    return ''


def _parse_env_region() -> dict | None:
    """解析 YSP_MC_REGION 覆盖值，支持 河北联通 / 河北 联通 / 河北,联通 / 河北-联通。"""
    raw = os.environ.get('YSP_MC_REGION', '').strip()
    if not raw:
        return None
    m = re.match(r'^([\u4e00-\u9fff]{2,8}?)\s*[,\-/\s]?\s*(联通|电信|移动|广电)$', raw)
    if not m:
        return None
    prov = _norm_province(m.group(1))
    if prov not in PROVINCE_COORDS:
        return None
    return {'province': prov, 'isp': m.group(2)}


def _parse_source(text: str) -> dict[str, list[dict]]:
    """解析组播清单，只保留央视频道/卫视频道两组，标签解析为 省份+运营商+编号。"""
    channels: dict[str, list[dict]] = {}
    cur_group = None
    idx = 0
    for raw in (text or '').splitlines():
        line = raw.strip().lstrip('\ufeff')
        if not line:
            continue
        if '#genre#' in line:
            gname = line.split(',', 1)[0].strip()
            cur_group = gname if gname in GROUPS else None
            continue
        if cur_group is None:
            continue
        parts = line.split(',', 1)
        if len(parts) != 2:
            continue
        name = parts[0].strip()
        rest = parts[1].strip()
        if not name or not rest.startswith('http'):
            continue
        if '$' in rest:
            url, tag = rest.rsplit('$', 1)
        else:
            url, tag = rest, ''
        url = url.strip()
        tag = tag.strip()
        m = _TAG_RE.match(tag)
        if not m:
            continue
        prov = _norm_province(m.group(1))
        if prov not in PROVINCE_COORDS:
            continue
        idx += 1
        channels.setdefault(name, []).append({
            'url': url,
            'label': tag,
            'province': prov,
            'isp': m.group(2),
            'num': int(m.group(3)),
            'group': cur_group,
            'idx': idx,
        })
    return channels


def _http_get(url: str, timeout: float, max_bytes: int | None = None) -> bytes:
    req = urllib.request.Request(url, headers={
        'User-Agent': UA,
        'Accept': '*/*',
    })
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        if max_bytes:
            data = resp.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ValueError('响应超过大小限制')
            return data
        return resp.read()


def _fetch_source() -> str:
    data = _http_get(SOURCE_URL, FETCH_TIMEOUT, MAX_SOURCE_BYTES)
    return data.decode('utf-8', 'replace')


def _detect_ipip() -> dict | None:
    txt = _http_get('https://myip.ipip.net', DETECT_TIMEOUT).decode('utf-8', 'replace')
    m = re.search(r'来自于[：:]\s*(.+)', txt)
    if not m:
        return None
    tokens = m.group(1).split()
    prov = ''
    isp = ''
    for tok in tokens:
        n_isp = _norm_isp(tok)
        if n_isp:
            isp = n_isp
            continue
        if tok in ('中国', '中华人民共和国'):
            continue
        p = _norm_province(tok)
        if not prov and p in PROVINCE_COORDS:
            prov = p
    if not prov:
        return None
    ip_m = _IPV4_RE.search(txt)
    return {'province': prov, 'isp': isp, 'ip': ip_m.group(1) if ip_m else '', 'source': 'ipip'}


def _detect_cip() -> dict | None:
    txt = _http_get('http://cip.cc', DETECT_TIMEOUT).decode('utf-8', 'replace')
    prov = ''
    isp = ''
    for line in txt.splitlines():
        if not line.strip():
            continue
        m_addr = re.search(r'地址\s*[:：]\s*(.+)', line)
        if m_addr and not prov:
            for tok in m_addr.group(1).split():
                p = _norm_province(tok)
                if p in PROVINCE_COORDS:
                    prov = p
                    break
        m_isp = re.search(r'运营商\s*[:：]\s*(.+)', line)
        if m_isp and not isp:
            n_isp = _norm_isp(m_isp.group(1))
            if n_isp:
                isp = n_isp
    if not prov:
        return None
    ip_m = re.search(r'IP\s*[:：]\s*' + _IPV4_RE.pattern, txt)
    return {'province': prov, 'isp': isp, 'ip': ip_m.group(1) if ip_m else '', 'source': 'cip'}


def _detect_region() -> dict | None:
    for fn in (_detect_ipip, _detect_cip):
        try:
            res = fn()
            if res and res.get('province'):
                return res
        except Exception:
            continue
    return None


def _distance_km(a: str, b: str) -> float | None:
    ca = PROVINCE_COORDS.get(a)
    cb = PROVINCE_COORDS.get(b)
    if not ca or not cb:
        return None
    lat1, lon1 = math.radians(ca[0]), math.radians(ca[1])
    lat2, lon2 = math.radians(cb[0]), math.radians(cb[1])
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(h)))


def _rank(line: dict, region: dict) -> tuple:
    prov = region.get('province') or ''
    isp = region.get('isp') or ''
    dist = _distance_km(prov, line['province'])
    if isp and line['isp'] == isp:
        tier = 0 if (prov and line['province'] == prov) else 1
    else:
        tier = 2 if (prov and line['province'] == prov) else 3
    return (tier, dist if dist is not None else 99999.0, line['num'], line['idx'])


def _target_names(slug: str, name: str | None = None) -> list[str]:
    s = (slug or '').lower()
    out = []
    if name:
        out.append(name.strip())
    if s == 'cctv5p':
        out.append('CCTV5+')
    elif s == 'cctv4k':
        out.append('CCTV4K')
    elif s == 'cetv1':
        out.append('中国教育1台')
    elif s == 'guoxue':
        out.append('国学频道')
    elif re.fullmatch(r'cctv\d{1,2}', s):
        out.append(s.upper())
    seen = set()
    res = []
    for t in out:
        if t and t not in seen:
            seen.add(t)
            res.append(t)
    return res


def _candidates(lines: list[dict], region: dict):
    """返回 (ranked, A, B_list)：A=同运营商最佳候选，B_list=同省其他运营商候选（按标签去重取前 2）。"""
    ranked = [(_rank(ln, region), ln) for ln in lines]
    ranked.sort(key=lambda x: x[0])
    a = None
    b_list = []
    seen_b = set()
    for rank, ln in ranked:
        tier = rank[0]
        if tier in (0, 1):
            if a is None:
                a = (rank, ln)
        elif tier == 2:
            if ln['label'] in seen_b:
                continue
            seen_b.add(ln['label'])
            if len(b_list) < 2:
                b_list.append((rank, ln))
    return ranked, a, b_list


def _probe_get(url: str) -> dict | None:
    now = time.time()
    with _lock:
        p = _probe_cache.get(url)
    if not p:
        return None
    ttl = PROBE_TTL if p.get('ok') else 600.0
    if now - float(p.get('ts', 0) or 0) > ttl:
        return None
    return dict(p)


def _probe_url(url: str) -> dict:
    """拉取约 1.5 秒组播流，返回实际码率(Mbps)与首包延迟(秒)。"""
    started = time.monotonic()
    first_byte_at = None
    total = 0
    try:
        req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept': '*/*'})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=4.0) as resp:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                if first_byte_at is None:
                    first_byte_at = time.monotonic()
                total += len(chunk)
                if time.monotonic() - started >= PROBE_DURATION or total >= PROBE_MAX_BYTES:
                    break
        elapsed = max(0.001, time.monotonic() - started)
        if first_byte_at is None or total < 64 * 1024:
            return {'ok': False, 'mbps': 0.0, 'ttfb': None}
        return {'ok': True, 'mbps': round(total * 8.0 / elapsed / 1e6, 2),
                'ttfb': round(first_byte_at - started, 2)}
    except Exception:
        return {'ok': False, 'mbps': 0.0, 'ttfb': None}


def _probe_targets() -> list[str]:
    """根据已请求的频道列表，找出需要测速的 URL（同运营商源优先；偏低时才测同省其他运营商）。"""
    now = time.time()
    urls = []
    with _lock:
        region = dict(_region) if _region else None
        channels = _channels
        wanted = list(_wanted.items())
        cache = dict(_probe_cache)
    if not region or not channels:
        return urls

    def need(url):
        p = cache.get(url)
        if not p:
            return True
        ttl = PROBE_TTL if p.get('ok') else 600.0
        return now - float(p.get('ts', 0) or 0) > ttl

    for slug, target in wanted:
        lines = channels.get(target)
        if not lines:
            continue
        _ranked, a, b_list = _candidates(lines, region)
        if a is None:
            continue
        url_a = a[1]['url']
        if need(url_a):
            urls.append(url_a)
            continue
        p = cache.get(url_a)
        if p and (not p.get('ok') or float(p.get('mbps') or 0) < LOW_BITRATE_MBPS):
            for _rb, lnb in b_list:
                ub = lnb['url']
                if need(ub):
                    urls.append(ub)
    return list(dict.fromkeys(urls))


def _probe_round() -> None:
    if not _enabled():
        return
    urls = _probe_targets()
    if not urls:
        return
    now = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=PROBE_WORKERS) as pool:
        results = list(pool.map(_probe_url, urls))
    with _lock:
        for url, res in zip(urls, results):
            res = dict(res)
            res['ts'] = time.time()
            _probe_cache[url] = res
        # 清理过期缓存，避免长期运行时无限增长
        for url in list(_probe_cache.keys()):
            p = _probe_cache.get(url) or {}
            ttl = PROBE_TTL if p.get('ok') else 600.0
            if now - float(p.get('ts', 0) or 0) > ttl * 2:
                _probe_cache.pop(url, None)
    _save_probe()


def _probe_worker() -> None:
    while True:
        try:
            _probe_round()
        except Exception:
            pass
        _probe_wake.wait(PROBE_RETRY_GAP)
        _probe_wake.clear()


def best(slug: str, name: str | None = None) -> dict | None:
    if not _enabled():
        return None
    ensure_fresh()
    with _lock:
        region = dict(_region) if _region else None
        channels = _channels
        if not region or not channels:
            return None
        for target in _target_names(slug, name):
            lines = channels.get(target)
            if not lines:
                continue
            if _wanted.get(slug) != target:
                _wanted[slug] = target
                _probe_wake.set()
            ranked, a, b_list = _candidates(lines, region)
            cross = False
            replaced = None
            if a is not None:
                rank_a, ln_a = a
                pick_rank, pick_line = rank_a, ln_a
                pa = _probe_get(ln_a['url'])
                a_mbps = float(pa.get('mbps') or 0) if pa else 0.0
                if pa and (not pa.get('ok') or a_mbps < LOW_BITRATE_MBPS):
                    best_b = None
                    for rb, lnb in b_list:
                        pb = _probe_get(lnb['url'])
                        if not pb or not pb.get('ok'):
                            continue
                        mb = float(pb.get('mbps') or 0)
                        if best_b is None or mb > best_b[0]:
                            best_b = (mb, rb, lnb, pb)
                    if best_b:
                        b_mbps, rb, lnb, pb = best_b
                        need_mbps = max(LOW_BITRATE_MBPS, a_mbps * CROSS_ISP_RATIO)
                        ttfb_ok = pb.get('ttfb') is not None and float(pb['ttfb']) <= PROBE_TTFT_MAX
                        if b_mbps >= need_mbps and ttfb_ok:
                            pick_rank, pick_line = rb, lnb
                            cross = True
                            replaced = {'label': ln_a['label'], 'mbps': round(a_mbps, 2)}
            else:
                pick_rank, pick_line = ranked[0]
            out = dict(pick_line)
            out['tier'] = pick_rank[0]
            out['tier_label'] = TIER_LABELS.get(pick_rank[0], '')
            out['distance_km'] = round(pick_rank[1], 1) if pick_rank[1] < 99999.0 else None
            out['cross_isp'] = cross
            if replaced:
                out['replaced'] = replaced
            p = _probe_get(pick_line['url'])
            if p:
                out['probe'] = {'mbps': p.get('mbps'), 'ttfb': p.get('ttfb'), 'ok': p.get('ok')}
            _cross_choice[slug] = cross
            return out
    return None


def _save_source(raw: str) -> None:
    if not _source_path:
        return
    try:
        tmp = _source_path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write(raw)
        os.replace(tmp, _source_path)
    except Exception:
        pass


def _save_region() -> None:
    if not _region_path:
        return
    with _lock:
        data = dict(_region) if _region else None
    if not data:
        return
    try:
        tmp = _region_path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, _region_path)
    except Exception:
        pass


def _save_probe() -> None:
    if not _probe_path:
        return
    with _lock:
        data = {k: dict(v) for k, v in _probe_cache.items()}
    try:
        tmp = _probe_path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, _probe_path)
    except Exception:
        pass


def _load_probe() -> None:
    if not _probe_path or not os.path.exists(_probe_path):
        return
    try:
        with open(_probe_path, 'r', encoding='utf-8') as f:
            obj = json.load(f)
        if not isinstance(obj, dict):
            return
        now = time.time()
        loaded = {}
        for url, p in obj.items():
            if not isinstance(p, dict):
                continue
            ttl = PROBE_TTL if p.get('ok') else 600.0
            if now - float(p.get('ts', 0) or 0) <= ttl:
                loaded[url] = p
        with _lock:
            _probe_cache.clear()
            _probe_cache.update(loaded)
    except Exception:
        pass


def set_data_dir(data_dir: str | None) -> None:
    global _data_dir, _source_path, _region_path, _probe_path, _channels, _updated_at, _region
    _data_dir = data_dir or ''
    if not _data_dir:
        return
    try:
        os.makedirs(_data_dir, exist_ok=True)
    except Exception:
        pass
    _source_path = os.path.join(_data_dir, 'mc-source.txt')
    _region_path = os.path.join(_data_dir, 'mc-region.json')
    _probe_path = os.path.join(_data_dir, 'mc-probe.json')
    _load_probe()
    if os.path.exists(_source_path):
        try:
            with open(_source_path, 'r', encoding='utf-8', errors='replace') as f:
                raw = f.read()
            parsed = _parse_source(raw)
            if parsed:
                with _lock:
                    _channels = parsed
                    _updated_at = os.path.getmtime(_source_path)
        except Exception:
            pass
    if os.path.exists(_region_path):
        try:
            with open(_region_path, 'r', encoding='utf-8') as f:
                obj = json.load(f)
            if isinstance(obj, dict) and obj.get('province'):
                with _lock:
                    _region = obj
        except Exception:
            pass


def _gap(has_channels: bool, has_region: bool) -> float:
    # 地区/清单缺失或刷新失败时统一按 RETRY_INTERVAL 重试，避免上游故障时频繁请求
    return RETRY_INTERVAL


def _need_work(now: float) -> bool:
    override = _parse_env_region()
    with _lock:
        region = dict(_region) if _region else None
        has_channels = bool(_channels)
        updated = _updated_at
        last_attempt = _last_attempt
    gap = _gap(has_channels, bool(region))
    if override:
        if not region or region.get('source') != 'env' \
                or region.get('province') != override['province'] \
                or region.get('isp') != override['isp']:
            return now - last_attempt >= 1.0
    else:
        if not region or region.get('source') == 'env' \
                or (now - float(region.get('ts', 0) or 0) > REGION_RECHECK):
            if now - last_attempt >= gap:
                return True
    if (not has_channels) or (now - updated > REFRESH_INTERVAL):
        if now - last_attempt >= gap:
            return True
    return False


def _refresh_once(force: bool = False) -> bool:
    global _channels, _updated_at, _region, _last_attempt, _last_error
    now = time.time()
    if not force and not _need_work(now):
        return False
    with _lock:
        _last_attempt = now
    errors = []

    # 1) 本机地区：环境变量覆盖优先，否则自动识别并缓存
    override = _parse_env_region()
    raw_env = os.environ.get('YSP_MC_REGION', '').strip()
    if raw_env and not override:
        errors.append(f'YSP_MC_REGION 格式无效: {raw_env}')
    if override:
        with _lock:
            _region = {'province': override['province'], 'isp': override['isp'],
                       'ip': '', 'source': 'env', 'ts': now}
        _save_region()
    else:
        with _lock:
            cur = dict(_region) if _region else None
        need_detect = (not cur) or cur.get('source') == 'env' \
            or (now - float(cur.get('ts', 0) or 0) > REGION_RECHECK)
        if need_detect:
            det = _detect_region()
            if det:
                det['ts'] = now
                with _lock:
                    _region = det
                _save_region()
            else:
                errors.append('地区识别失败(国内IP接口不可用)')

    # 2) 组播清单：缺失或超过 30 分钟则刷新，失败保留旧缓存
    with _lock:
        has_channels = bool(_channels)
        updated = _updated_at
    need_list = force or (not has_channels) or (now - updated > REFRESH_INTERVAL)
    if need_list:
        try:
            raw = _fetch_source()
            parsed = _parse_source(raw)
            if not parsed:
                raise ValueError('组播清单为空或解析失败')
            with _lock:
                _channels = parsed
                _updated_at = now
            _save_source(raw)
        except Exception as e:
            errors.append(f'清单刷新失败: {type(e).__name__}: {str(e)[:80]}')

    with _lock:
        _last_error = '; '.join(errors)
    return True


def _worker() -> None:
    global _last_error
    while True:
        try:
            _refresh_once()
        except Exception as e:
            with _lock:
                _last_error = f'{type(e).__name__}: {str(e)[:80]}'
        _wake.wait(5.0)
        _wake.clear()


def start(data_dir: str | None = None) -> None:
    global _started
    if data_dir:
        set_data_dir(data_dir)
    if _started:
        return
    _started = True
    threading.Thread(target=_worker, daemon=True, name='multicast-refresh').start()
    global _probe_started
    if not _probe_started:
        _probe_started = True
        threading.Thread(target=_probe_worker, daemon=True, name='multicast-probe').start()


def ensure_fresh() -> None:
    if not _enabled():
        return
    try:
        if _need_work(time.time()):
            _wake.set()
    except Exception:
        pass


def status() -> dict:
    ensure_fresh()
    now = time.time()
    with _lock:
        region = dict(_region) if _region else None
        channels_n = len(_channels)
        lines_n = sum(len(v) for v in _channels.values())
        updated = _updated_at
        last_error = _last_error
    ready = bool(_enabled() and region and channels_n)
    with _lock:
        probed_n = sum(1 for url in _probe_cache if _probe_get(url) is not None)
        cross_n = sum(1 for v in _cross_choice.values() if v)
    return {
        'provider': 'multicast',
        'group': GROUP_NAME,
        'enabled': _enabled(),
        'ready': ready,
        'region': region or {},
        'region_label': (f"{region.get('province', '')}{region.get('isp', '')}" if region else ''),
        'channels': channels_n,
        'lines': lines_n,
        'updated_age': int(now - updated) if updated else None,
        'refresh_interval': int(REFRESH_INTERVAL),
        'probed': probed_n,
        'cross_isp': cross_n,
        'last_error': last_error,
    }
