"""华视界扩展线路 provider —— 港澳台 / 海外 / 体育 / 电影 等频道。

数据源是公开的 M3U 清单（#EXTINF + group-title），默认取母源。
启用门槛保持不变：必须配置 token（YSP_HSJ_TOKEN 或 YSP_HSJ_URL）才输出频道，
token 值本身不参与鉴权，只作为部署开关。

行为要点（均为实测结论）：
- 母源混有直播平台、国内省台、运营商 ITV 等分组，按分组白名单/黑名单过滤，只保留海外频道。
- 上游地址形态混合：302 跳转、明文 m3u8、直连 TS/FLV。resolve() 兼容三种形态，
  遇到占位视频（jsy777/jsy666）时有限次重试，网关缓存解析结果避免并发打爆上游。
- 频道命名混乱（繁简、空格、HD、台/频道后缀、品牌简称），EPG 匹配全部自动完成：
  NFKC → 去括注 → 繁转简 → 去噪 → 三层索引 + 模糊匹配 + 品牌一致性校验。
  映射结果持久化到缓存目录，上游改名后旧 slug 与旧 EPG 绑定保持稳定。
- EPG 从 CCSH + epg.pw HK/TW/CN/SG/MY/JP 七源合并，按命中频道与时间窗裁剪，
  避免把 60MB 原始 XML 塞进网关。
- 台标优先 CCSH 台标库，未命中回退母源自带 tvg-logo；失败有缓存，不会反复回源。

可选环境变量：
- YSP_HSJ_SOURCE：自定义 M3U 清单地址（默认母源）。
- YSP_HSJ_PLAY_TTL：解析结果缓存秒数（默认 300）。
- YSP_HSJ_RELAY：海外分组是否经网关中转（默认 overseas；1/all 全部；0/off 关闭）。
- YSP_HSJ_PROXY：海外分组中转时使用的 HTTP 代理。
- YSP_HSJ_GROUPS / YSP_HSJ_BLOCK：自定义分组白名单 / 频道名黑名单。

对外接口（主程序调用点未变）：
    enabled()                       -> bool
    catalog(force=False)            -> [{'name': 分类名, 'channels': [{'slug','name','url','logo','epg'}, ...]}, ...]
    resolve(slug)                   -> str   可直接播放的地址
    is_overseas_group(group_name)   -> bool
    should_relay(slug)              -> bool
    relay_playlist(slug, proto, host) -> str
    relay_segment(token)            -> bytes | None
    relay_stream(token)             -> (iterator, declared_bytes) | (None, 0)
    logo_bytes(slug)                -> bytes | None
    epg_xml()                       -> bytes | None
    set_cache_dir(path)             -> None
    warm()                          -> None
    status()                        -> dict
"""
from __future__ import annotations

import collections
import datetime
import difflib
import gzip
import hashlib
import http.client
import io
import json
import os
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_ENDPOINT = 'http://39.103.61.252:1230/hsj_live.php'
DEFAULT_SOURCE_URL = 'https://iptv.445569.xyz/live.m3u'
# 海外直连源（国内网络可达，优先 302 直链，网关零开销）
# 每项 (标识, 地址)；多源合并后按地区重新分类。可用 YSP_HSJ_SOURCE 整体覆盖。
DEFAULT_SOURCES = (
    ('suxuang', 'https://raw.githubusercontent.com/suxuang/myIPTV/refs/heads/main/ipv4.m3u'),
    ('gangtai', 'https://fz.tmxk.kdns.fr/%E9%A6%99%E6%B8%AF%E6%B8%AF%E5%8F%B0/live.m3u'),
    ('hrtv', 'https://hrtv.118138.xyz/tv_proxy.m3u'),
    ('huashi', 'https://445569.pages.dev/https://raw.githubusercontent.com/swhtv/111/refs/heads/main/'
               '%E5%8D%8E%E8%A7%86box%E5%8D%8E%E8%A7%86%E5%A4%A7%E5%85%A8swtv'),
)
# 各源线路优先级（越大越优先）：按实测可播率排序，决定同名频道主线路
SOURCE_PRIORITY = {
    'hrtv': 5,
    'gangtai': 4,
    'suxuang': 3,
    'huashi': 2,
}
# 凤凰中文/资讯台：首选 163189 视频线路（H.264+AAC，实测有画面）；ifeng 官方线路为纯音频，已弃用。
# 每项 (频道名, 地区, 候选地址列表)，候选按顺序回退。
# 重点频道固定优先线路（163189 实测有视频）：排在同名频道候选列表最前
PREFERRED_STREAMS = {
    ('香港', '翡翠'): ('https://cdn6.cc.cd/163189/fct',),
    ('香港', '明珠'): ('https://cdn6.cc.cd/163189/mzt',),
    ('香港', '新闻'): ('https://cdn6.cc.cd/163189/wxxw',),
    ('香港', '凤凰香港'): ('https://cdn6.cc.cd/163189/fhhk',),
    ('香港', '翡翠台北美版'): ('https://cdn6.cc.cd/163189/j1',),
    ('澳门', '澳视澳门'): ('https://cdn6.cc.cd/163189/asam',),
    ('澳门', '澳视卫星'): ('https://cdn6.cc.cd/163189/as',),
}
PHOENIX_SOURCES = (
    ('凤凰中文台', '香港', (
        'https://cdn6.cc.cd/163189/fhzw',
        'http://r.jdshipin.com/cCCzW',
    )),
    ('凤凰资讯台', '香港', (
        'https://cdn6.cc.cd/163189/fhzx',
        'http://r.jdshipin.com/0Rp07',
    )),
)
# 实测验证可用线路（20261221）：key=(地区, _dedupe_key)，只补候选，不改频道结构。
# 增量=原网关不可播、该线路路由器侧实测可播；加速=原可播但该线路明显更快。
# 全部经路由器 passwall 真实路径验证（首片下载成功），非仅 Mac 直连；4gtv 线路已全死不采用。
VERIFIED_STREAMS = {
    ('香港', '星河'): 'http://112.92.129.96:9898/hls/122/index.m3u8',
    ('香港', '凤凰电影'): 'http://221.7.175.154:8445/tsfile/live/1022_1.m3u8?key=txiptv&playlive=1&authid=0',
    ('台湾', '中天新闻'): 'http://50.7.38.210:8072/ctinews/playlist.m3u8',
    ('台湾', '中视新闻'): 'http://50.7.38.210:8072/zhongshinews_twn/playlist.m3u8',
    ('台湾', '三立综合'): 'http://50.7.38.210:8072/sanlizhonghe/playlist.m3u8?tid=m3362167a08a014596868&ct=17874&tsum=4472a7c943b67bf52fe5e836ca9f3b6b',
    ('台湾', '三立都会'): 'http://50.7.38.210:8072/sanlidouhui_twn/playlist.m3u8?tid=m1edef566466e&ct=18603&tsum=2c0d60d8f77bb34a41a164142275f92a&st2=1607353323&ss=43c885aa8ccfd39765ccca8fc967ee5f',
    ('台湾', '年代新闻'): 'http://50.7.38.210:8072/niandainews_twn/playlist.m3u8',
    ('台湾', '东森新闻'): 'http://50.7.38.210:8072/ettvnews/playlist.m3u8?tid=mcd0148723081a&ct=11534127487&tsum=a0596cb1ee5d7e49fc660ba5983f8cef',
    ('台湾', '东森财经'): 'http://50.7.38.210:8072/ettvcaijing_twn/playlist.m3u8',
    ('台湾', '东森综合'): 'https://hrtv.118138.xyz/hr/5Lic5qOu57u85ZCI.m3u8',
    ('台湾', '东森戏剧'): 'http://50.7.38.210:8072/ettvdrama/playlist.m3u8?tid=mcd0148723081a&ct=11534127487&tsum=21e68f0ed10b80837d69f731f8f7b6f0',
    ('台湾', 'bs'): 'http://50.7.38.210:8072/tvbs/playlist.m3u8',
    ('台湾', '八大综合'): 'http://50.7.38.210:8072/badazhonghe/playlist.m3u8?tid=m1edef566466e&ct=18603&tsum=658e11d4816deae0611ac7f69bc772bc&st2=1607355381&ss=352740687ca035766595d9e73c245d13',
    ('台湾', '纬来育乐'): 'http://50.7.38.210:8072/videolandmax/playlist.m3u8?tid=mc2ccf10825296&ct=11722670369&tsum=c5825b23ddcf4e11b350a343e614e69d',
    ('台湾', '非凡新闻'): 'http://50.7.38.210:8072/feifannews_twn/playlist.m3u8',
    ('美国', 'amc电影'): 'http://50.7.38.210:8072/starmoviesgold_twn/playlist.m3u8?tid=mcf8bbea8e5a04&ct=11720570279&tsum=002dd50f18cad9ba22d7c4217fc0061e',
    ('美国', 'axn'): 'http://50.7.38.210:8072/axn_twn/playlist.m3u8?tid=mcd0148723081a&ct=11534127487&tsum=3dcf9b3181c32451c5947e3c89f5a59f',
    ('美国', 'cinemax'): 'http://50.7.38.210:8072/cinemax_twn/playlist.m3u8?tid=mf18038aaba6311485855&ct=17874&tsum=63ee6bcdb705ee72ea3d0f0d84ed6df1',
    ('美国', 'm'): 'http://50.7.38.210:8072/mtvhd_twn/playlist.m3u8?tid=mc2ccf10825296&ct=11722670369&tsum=70664b52411a3cc82615d4b8f95f38da',
    ('英国', 'bbcearth'): 'http://50.7.38.210:8072/bbcearth_twn/playlist.m3u8',
    ('综合', 'cn卡通'): 'http://50.7.38.210:8072/momo1_twn/playlist.m3u8?tid=md272f875bb6916787346&ct=17874&tsum=0c38bae20c6db7e76ad1418654c8ccd4',
    ('香港', '翡翠'): 'https://cdn6.cc.cd/163189/fct',
    ('香港', 'rthk31'): 'https://cdn5.163189.xyz/live/rthk31/stream.m3u8',
    ('香港', 'rthk32'): 'https://cdn5.163189.xyz/live/rthk32/stream.m3u8',
    ('香港', '经典'): 'https://hrtv.118138.xyz/hr/VFZC57uP5YW45Y-w.m3u8',
    ('台湾', '三立戏剧'): 'http://61.221.215.25:8800/hls/41/index.m3u8',
    ('台湾', '寰宇新闻'): 'http://50.7.38.210:8072/huanyuxinwen_twn/playlist.m3u8',
    ('台湾', '东森电影'): 'https://hrtv.118138.xyz/hr/5Lic5qOu55S15b2x.m3u8',
    ('台湾', '东森洋片'): 'https://hrtv.118138.xyz/hr/5Lic5qOu5rSL54mH.m3u8',
    ('台湾', '民视综艺'): 'https://hrtv.118138.xyz/hr/5rCR6KeG57u86Im6.m3u8',
    ('台湾', '纬来电影'): 'https://hrtv.118138.xyz/hr/57qs5p2l55S15b2x.m3u8',
    ('台湾', '纬来精采'): 'http://61.221.215.25:8800/hls/48/index.m3u8',
    ('台湾', '龙华经典'): 'https://hrtv.118138.xyz/hr/6b6Z5Y2O57uP5YW4.m3u8',
    ('台湾', '台视综合'): 'http://50.7.38.210:8072/ttvzhonghe/playlist.m3u8',
    ('台湾', '纬来综合'): 'http://50.7.38.210:8072/videolandzonghe/playlist.m3u8',
    ('台湾', '三立inews'): 'http://50.7.38.210:8072/ctiasia_twn/playlist.m3u8',
    ('台湾', '三立台湾'): 'http://50.7.38.210:8072/sanlitaiwan/playlist.m3u8',
    ('台湾', '台视'): 'http://38.64.72.148/hls/modn/list/4013/chunklist0.m3u8',
    ('台湾', '民视'): 'http://37.27.111.214:8080/live/6/hls.m3u8',
    ('台湾', '爱尔达综合'): 'http://50.7.38.210:8072/eltazonghe/playlist.m3u8',
    ('综合', 'universalaction'): 'https://d4whmvwm0rdvi.cloudfront.net/manifest/3fec3e5cac39a52b2132f9c66c83dae043dc17d4/prod_default_xumo-nbcu-linear/fd4a4071-8a85-4989-9e8b-446ace3b7127/4.m3u8',
}
VERIFIED_PRIO = 7
# 源分组白名单：个别源以国内频道为主（suxuang/myIPTV 1274 条里大半是国内台），只取海外相关分组。
SOURCE_KEEP_GROUPS = {
    'suxuang': ('港澳台频道', '港澳代理', '国际频道'),
}
UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36'
)
TIMEOUT = 12.0
RESOLVE_TIMEOUT = 5.0        # 单条候选线路解析超时
PROBE_TIMEOUT = 4.0          # 解析后验证目标可播的超时
RESOLVE_BUDGET = 12.0        # 单次解析多候选线路的总时间预算
MAX_RESOLVE_CANDIDATES = 5   # 单频道最多尝试的候选线路数
CATALOG_TTL = 600.0          # 清单缓存 10 分钟
CATALOG_FAIL_COOLDOWN = 60.0
PLAY_TTL = 300.0             # 解析结果缓存 5 分钟（可用 YSP_HSJ_PLAY_TTL 覆盖）
PLACEHOLDER_HOST = ('jsy777', 'jsy666')
RESOLVE_ATTEMPTS = 4
RESOLVE_BACKOFF = 0.35
SKIP_GROUPS = {'中国/China', '中國/China', '測試頻道_0799'}
GROUP_BLOCK_KEYWORDS = ('測試', '测试', '成人', '情色', '色情', '福利', '午夜', '寫真', '写真', '18禁', '限制級')
ADULT_KEYWORDS = (
    '成人', '情色', '色情', '倫理', '伦理', '無碼', '无码', '女優', '女优', '寫真', '写真',
    '午夜', '福利', '偷拍', '18+', '18禁', '約炮', '约炮', '探花', '裸', '激情', '私房',
    'brazzers', 'hustler', 'playboy', 'penthouse', 'dorcel', 'fap tv', 'porn', 'xxx',
    'hentai', 'vivid red', 'redlight', 'babes tv', 'barely legal', 'erox', 'extasy',
    '松視', '香蕉台', '驚豔台', '彩虹e台', '潘朵啦',
)
# 海外分组关键词（简繁都列上）：/overseas.m3u 与海外中转判定
OVERSEAS_GROUP_KEYWORDS = (
    '香港', '港澳台', '港澳', '澳門', '澳门', '台灣', '台湾',
    '韩国', '韓國', '日本', '美国', '美國', '马来', '馬來', '印度', '英国', '英國',
    '泰国', '泰國', '加拿大', '俄罗斯', '俄羅斯', '新加坡',
    '体育', '體育', '影视', '影視', '动漫', '動漫', '少儿', '少兒', '音乐', '音樂',
)
# 母源海外分组白名单 / 黑名单（只作用于 M3U 清单；#genre# 清单不受影响）
OVERSEAS_GROUP_ALLOW = (
    '香港', '港澳台', '澳門', '澳门', '日本', '韓國', '韩国', '美国', '美國',
    '體育', '体育', '影视', '影視', '动漫', '動漫', '少儿', '少兒', '音乐', '音樂',
    '台灣', '台湾',
)
OVERSEAS_GROUP_DENY = (
    '直播', '赛事回放', '赛事', '日篮', '澳NBL', 'ITV', '咪视界', '内网',
    'NewTV', 'BestTV', '收藏', ' TG', '香港超',
)
# 地区分类输出顺序（老华视界风格：先港澳台，再按国家/地区）
REGION_ORDER = ('香港', '澳门', '台湾', '大陆', '美国', '英国', '日本', '韩国', '东南亚', '欧洲', '拉美', '综合')
# 华视大全源按国家分组，组名直接映射地区
REGION_GROUP_MAP = {
    '土耳其': '欧洲', 'sw-mexico': '拉美', 'vietnam越南': '东南亚',
    'chile el salvador': '拉美', 'thailan泰国': '东南亚', 'brasil巴西': '拉美',
    'sw-italia': '欧洲', 'deutsch poland': '欧洲', 'sw-combodia': '东南亚',
}
# 频道名地区规则：(地区, 中文子串, 英文品牌词)。英文用宽松词边界，允许后接数字/小写后缀。
# 台湾置于香港之前：TVBS 含 tvb 前缀，避免被香港规则先命中。
REGION_NAME_RULES = (
    ('台湾', ('台湾', '台视', '中视', '华视', '民视', '三立', '东森', '中天', '壹电视', '公视', '纬来',
              '靖天', '非凡', '龙华', '龙祥', '年代', '八大', '爱尔达', '寰宇', '大爱', '客家', '原住',
              '原视', '金光', '大立', '番薯'),
     ('tvbs', 'ttv', 'cts', 'mnews', 'ebc', 'cti', 'set', 'ftv', 'pts', 'elta', 'gtv', 'inews')),
    ('香港', ('香港', '翡翠', '亚视', '亚洲电视', '港台', '有线', '明珠', '无线', '凤凰', '美亚', '新城',
              '千禧', '耀才', '亚洲武侠'),
     ('tvb', 'hoy', 'viutv', 'viu', 'rthk', 'rhk', 'popc', 'thrill', 'now')),
    ('澳门', ('澳门', '澳视', '澳亚', '莲花'), ('tdm',)),
    ('大陆', ('央视', '卫视', '湖南', '浙江', '江苏', '广东', '广州', '北京', '上海', '东方', '山东', '四川',
              '深圳', '中国', '重温经典', '五星体育', '咪咕', '春晚', '求索', '纪实', 'chc', '珠江',
              '海峡', '电视剧', '点播电影', '南国都市', '爱奇艺'),
     ('cctv', 'cgtn', 'cri', 'gsws', 'hbwshd', 'nxss')),
    ('美国', ('美国', '美洲'), ('cnn', 'fox', 'nbc', 'abc', 'cbs', 'espn', 'hbo', 'hdo', 'discovery',
                              'bloomberg', 'msnbc', 'corus', 'citytv', 'cp24', 'cnbc', 'oan', 'newsmax',
                              'axn', 'showtime', 'cinemax', 'starz', 'amc', 'tnt', 'tlc', 'hgtv',
                              'lifetime', 'syfy', 'ion', 'pbs', 'hallmark', 'mtv', 'vh1', 'bet', 'own',
                              'a&e', 'history', 'bravo', 'tbs', 'paramount', 'fxx', 'freeform', 'nat_geo',
                              'natgeo', 'nationalgeographic', 'animalplanet', 'investigationdiscovery',
                              'destinationamerica', 'cookingchannel', 'food_network', 'outdoorchannel',
                              'americanheroes', 'wetv', 'courttv', 'hln', 'fuse', 'vice', 'axstv', 'xite',
                              'qvc', 'hsn', 'newsnation', 'weatherchannel', 'yesnetwork', 'awe')),
    ('英国', ('英国',), ('bbc', 'itv', 'sky', 'channel4', 'channel 5', 'britbox', 'sonyone', 'traceurban',
                       'trace', 'reuters')),
    ('日本', ('日本',), ('nhk', 'tbs', 'fuji', 'ntv')),
    ('韩国', ('韩国', '韓國'), ('kbs', 'mbc', 'sbs', 'tvn', 'arirang', 'jtbc')),
    ('东南亚', ('越南', '泰国', '新加坡', '马来', '印尼', '菲律宾', '柬埔寨', '天映', '八度空间'),
     ('vtv', 'astv', 'thai', 'cna', 'astro', 'mediacorp', 'ch5', 'ch8', 'rtm')),
    ('欧洲', ('德国', '法国', '意大利', '西班牙', '俄罗斯', '土耳其', '波兰', '荷兰', '瑞典', '挪威', '丹麦',
              '瑞士', '奥地利', '比利时', '葡萄牙', '希腊', '捷克', '匈牙利'),
     ('rtve', 'rai', 'tagesschau', 'france', 'euronews', 'bein', 'dw', 'trt', 'polsat', 'tvp', 'arte',
      'zdf', 'ard', 'rt', 'deluxe', 'dancetv', 'fashiontv', 'freshdance')),
    ('拉美', ('巴西', '墨西哥', '智利', '阿根廷', '拉美', '哥伦比亚', '秘鲁', '委内瑞拉', '萨尔瓦多'),
     ('brasil', 'mexico', 'chile', 'globo', 'televisa', 'estrella', 'canal')),
)
DEAD_TTL = 1800.0
RELAY_TTL = 900.0
RELAY_MAX_URLS = 20000
STREAM_TIMEOUT = 30.0           # 直连流单次读取超时（读到数据即刷新，不影响长时间观看）
STREAM_CHUNK = 64 * 1024        # 流式转发块大小，低内存边读边发
CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'huashijie.json')

# ---- CCSH/IPTV 台标与节目单 ----
CCSH_INDEX_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'ccsh_index.json')
T2S_MAP_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 't2s_map.json')
# wanglindl/TVlogo 中文名 -> 台标文件名索引（港澳台/卫视等）；tv-logo/tv-logos 英文名 -> 国家目录索引
TVLOGO_INDEX_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'tvlogo_index.json')
TVLOGOS_INDEX_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'tvlogos_index.json')
DEFAULT_LOGO_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'tmxk_logo.png')
CCSH_MIRRORS = (
    'https://cdn.jsdelivr.net/gh/CCSH/IPTV@main/',
    'https://fastly.jsdelivr.net/gh/CCSH/IPTV@main/',
    'https://gcore.jsdelivr.net/gh/CCSH/IPTV@main/',
    'https://raw.githubusercontent.com/CCSH/IPTV/main/',
)
TVLOGO_MIRRORS = (
    'https://cdn.jsdelivr.net/gh/wanglindl/TVlogo@main/img/',
    'https://fastly.jsdelivr.net/gh/wanglindl/TVlogo@main/img/',
)
TVLOGOS_MIRRORS = (
    'https://cdn.jsdelivr.net/gh/tv-logo/tv-logos@main/countries/',
    'https://fastly.jsdelivr.net/gh/tv-logo/tv-logos@main/countries/',
)
# 地区分组 -> tv-logos 可选国家目录（避免同名台标跨区误用）
TVLOGOS_GROUP_DIRS = {
    '香港': {'hong-kong'},
    '澳门': {'hong-kong'},
    '台湾': {'hong-kong', 'world-asia'},
    '日本': {'world-asia'},
    '韩国': {'world-asia'},
    '美国': {'united-states', 'international', 'world-asia'},
    '英国': {'united-kingdom'},
    '东南亚': {'philippines', 'indonesia', 'malaysia', 'singapore', 'world-asia'},
    '欧洲': {'turkey', 'italy', 'germany', 'france', 'spain', 'poland', 'russia', 'netherlands',
             'portugal', 'greece', 'romania', 'ukraine', 'czech-republic', 'hungary', 'austria',
             'switzerland', 'nordic', 'belgium', 'ireland', 'bulgaria', 'croatia', 'serbia',
             'slovakia', 'slovenia', 'lithuania', 'albania', 'azerbaijan', 'malta', 'luxembourg',
             'world-europe'},
    '拉美': {'mexico', 'brazil', 'argentina', 'chile', 'costa-rica', 'caribbean', 'world-latin-america'},
    '综合': {'united-states', 'united-kingdom', 'canada', 'australia', 'new-zealand', 'south-africa',
             'india', 'singapore', 'united-arab-emirates', 'israel', 'international', 'world-asia',
             'world-europe', 'world-latin-america', 'world-middle-east', 'world-africa', 'hong-kong',
             'philippines', 'indonesia', 'malaysia', 'turkey', 'italy', 'germany', 'france', 'spain',
             'poland', 'russia', 'mexico', 'brazil', 'argentina'},
}
LOGO_TIMEOUT = 6.0
LOGO_MAX_BYTES = 4 * 1024 * 1024
LOGO_MEM_MAX_BYTES = 32 * 1024 * 1024
LOGO_FAIL_TTL = 6 * 3600.0     # 台标 404 后冷静期，避免反复回源
EPG_TIMEOUT = 30.0
EPG_MAX_BYTES = 16 * 1024 * 1024
EPG_GZ_MAX_BYTES = 32 * 1024 * 1024
EPG_TTL = 6 * 3600.0          # 节目单 6 小时刷新一次，降低小设备负担
EPG_RETRY_COOLDOWN = 300.0
EPG_WINDOW_PAST = 2 * 3600.0
EPG_WINDOW_FUTURE = 24 * 3600.0
# (源标识, 地址, 优先级)：数字越小越优先；ccsh 地址为空表示走 CCSH_MIRRORS
# epg.pw 按地区拆分源（全量包近 60MB gz 过重）；112114 为国内/港澳补充源
EPG_SOURCES = (
    ('hk', 'https://epg.pw/xmltv/epg_HK.xml.gz', 0),
    ('tw', 'https://epg.pw/xmltv/epg_TW.xml.gz', 1),
    ('ccsh', '', 2),
    ('cn', 'https://epg.pw/xmltv/epg_CN.xml.gz', 3),
    ('sg', 'https://epg.pw/xmltv/epg_SG.xml.gz', 4),
    ('my', 'https://epg.pw/xmltv/epg_MY.xml.gz', 5),
    ('jp', 'https://epg.pw/xmltv/epg_JP.xml.gz', 6),
    ('us', 'https://epg.pw/xmltv/epg_US.xml.gz', 7),
    ('gb', 'https://epg.pw/xmltv/epg_GB.xml.gz', 8),
    ('ca', 'https://epg.pw/xmltv/epg_CA.xml.gz', 9),
    ('au', 'https://epg.pw/xmltv/epg_AU.xml.gz', 10),
    ('nz', 'https://epg.pw/xmltv/epg_NZ.xml.gz', 11),
    ('de', 'https://epg.pw/xmltv/epg_DE.xml.gz', 12),
    ('fr', 'https://epg.pw/xmltv/epg_FR.xml.gz', 13),
    ('br', 'https://epg.pw/xmltv/epg_BR.xml.gz', 14),
    ('ru', 'https://epg.pw/xmltv/epg_RU.xml.gz', 15),
    ('vn', 'https://epg.pw/xmltv/epg_VN.xml.gz', 16),
    ('ph', 'https://epg.pw/xmltv/epg_PH.xml.gz', 17),
    ('id', 'https://epg.pw/xmltv/epg_ID.xml.gz', 18),
    ('in', 'https://epg.pw/xmltv/epg_IN.xml.gz', 19),
    ('za', 'https://epg.pw/xmltv/epg_ZA.xml.gz', 20),
    ('dy', 'https://epg.112114.xyz/pp.xml', 21),
)
EPG_PREFIX = {
    'hk': 'hk_', 'tw': 'tw_', 'ccsh': '', 'cn': 'cn_', 'sg': 'sg_', 'my': 'my_', 'jp': 'jp_',
    'us': 'us_', 'gb': 'gb_', 'ca': 'ca_', 'au': 'au_', 'nz': 'nz_', 'de': 'de_', 'fr': 'fr_',
    'br': 'br_', 'ru': 'ru_', 'vn': 'vn_', 'ph': 'ph_', 'id': 'id_', 'in': 'in_', 'za': 'za_',
    'dy': 'dy_',
}
# 模糊匹配时源与频道地区的兼容表（None 表示不限）：避免把同名的外区频道错配节目单
EPG_FUZZY_REGIONS = {
    'hk': {'香港', '台湾', '澳门', '综合'},
    'tw': {'台湾', '香港', '综合'},
    'cn': {'综合', '东南亚', '香港', '澳门', '台湾'},
    'sg': {'东南亚', '综合', '香港', '台湾'},
    'my': {'东南亚', '综合'},
    'jp': {'日本', '综合', '韩国'},
    'us': {'美国', '综合', '英国', '拉美', '欧洲'},
    'gb': {'英国', '综合', '美国', '欧洲'},
    'ca': {'综合', '美国'},
    'au': {'综合', '英国'},
    'nz': {'综合'},
    'de': {'欧洲', '综合'},
    'fr': {'欧洲', '综合', '拉美'},
    'br': {'拉美', '综合'},
    'ru': {'欧洲', '综合'},
    'vn': {'东南亚'},
    'ph': {'东南亚'},
    'id': {'东南亚'},
    'in': {'综合', '东南亚'},
    'za': {'综合'},
}

_lock = threading.Lock()
_catalog = []            # [{'name','channels':[{'slug','name','url','logo','epg'}]}]
_catalog_at = 0.0
_catalog_failed_at = 0.0
_play_cache = {}
_dead = {}
_refreshing = False
_slug_index = {}         # slug -> (name, group, url, logo_file, epg_id, source_logo)
_last_error = ''
_filtered_stats = {'groups': 0, 'channels': 0}
_opener_cache = {}
_relay_urls = {}
_relay_lock = threading.Lock()
_relay_pl_cache = {}
_ccsh_index = None
_ccsh_norm_index = None
_t2s = None
_cache_dir = ''
_logo_mem = collections.OrderedDict()
_logo_mem_bytes = 0
_logo_fail_until = {}
_epg_mem = None          # (xml bytes, fetched_at)
_epg_fetch_lock = threading.Lock()
_epg_refreshing = False
_epg_by_slug = {}        # slug -> 带前缀的 EPG id
_epg_icons = {}          # 带前缀的 EPG id -> epg.pw 台标地址
_tvlogo_index = None     # 归一化中文名 -> wanglindl/TVlogo 文件名
_tvlogos_index = None    # 英文 slug -> tv-logos 相对路径
_default_logo = None     # 无台标频道的兜底台标（TMXK）
_slug_map = None         # 归一化频道名 -> slug（持久化）
_epg_map = None          # 归一化频道名 -> {'src','cid','name'}（持久化）


class HsjError(RuntimeError):
    pass


def _config():
    """返回 (清单地址, token)；未配置时返回 (None, '')。门槛逻辑保持原样。"""
    full = os.environ.get('YSP_HSJ_URL', '').strip()
    token = os.environ.get('YSP_HSJ_TOKEN', '').strip()
    if not full and os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, encoding='utf-8') as stream:
                data = json.load(stream)
            full = str(data.get('url') or '').strip()
            token = token or str(data.get('token') or '').strip()
        except (OSError, ValueError):
            pass
    if full:
        return full, token
    if token:
        return DEFAULT_ENDPOINT + '?token=' + urllib.parse.quote(token), token
    return None, ''


def enabled():
    url, _ = _config()
    return bool(url)


def _source_url():
    """实际拉取的 M3U 清单地址；与 token 门槛解耦，但只有 enabled() 为真才会被调用。"""
    custom = os.environ.get('YSP_HSJ_SOURCE', '').strip()
    if custom.startswith(('http://', 'https://')):
        return custom
    full = os.environ.get('YSP_HSJ_URL', '').strip()
    if full.startswith(('http://', 'https://')) and 'hsj_live.php' not in full:
        return full
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, encoding='utf-8') as stream:
                data = json.load(stream)
            source = str(data.get('source') or '').strip()
            if source.startswith(('http://', 'https://')):
                return source
        except (OSError, ValueError):
            pass
    return DEFAULT_SOURCE_URL


def _source_urls():
    """返回全部海外源 [(标识, 地址)]。YSP_HSJ_SOURCE 可整体覆盖为单源。"""
    custom = os.environ.get('YSP_HSJ_SOURCE', '').strip()
    if custom.startswith(('http://', 'https://')):
        return [('custom', custom)]
    full = os.environ.get('YSP_HSJ_URL', '').strip()
    if full.startswith(('http://', 'https://')) and 'hsj_live.php' not in full:
        return [('custom', full)]
    return list(DEFAULT_SOURCES)


def _play_ttl():
    raw = os.environ.get('YSP_HSJ_PLAY_TTL', '').strip()
    if raw:
        try:
            return max(15.0, float(raw))
        except ValueError:
            pass
    return PLAY_TTL


def _proxy_url():
    proxy = os.environ.get('YSP_HSJ_PROXY', '').strip()
    if proxy and '://' not in proxy:
        proxy = 'http://' + proxy
    return proxy


def _relay_mode():
    """默认 auto：直链优先，直连失败的频道才走网关中转兜底。"""
    raw = os.environ.get('YSP_HSJ_RELAY', 'auto').strip().lower()
    if raw in ('0', 'off', 'false', 'no', 'none', 'disable', 'disabled'):
        return 'off'
    if raw in ('1', 'all', 'on', 'true', 'yes'):
        return 'all'
    return 'auto'


def is_overseas_group(group_name):
    name = group_name or ''
    # 四源地区分类：除「大陆」外的地区组都属海外线路
    if name in REGION_ORDER and name != '大陆':
        return True
    return any(k in name for k in OVERSEAS_GROUP_KEYWORDS)


def _slug(group, name):
    digest = hashlib.md5(('{}|{}'.format(group, name)).encode('utf-8')).hexdigest()
    return 'hsj_' + digest[:10]


def _persist_path(filename):
    return os.path.join(_cache_dir, filename) if _cache_dir else ''


def _load_json_map(filename):
    path = _persist_path(filename)
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding='utf-8') as stream:
            data = json.load(stream)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_json_map(filename, data):
    path = _persist_path(filename)
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as stream:
            json.dump(data, stream, ensure_ascii=False, separators=(',', ':'))
        os.replace(tmp, path)
    except OSError:
        pass


def set_cache_dir(path):
    """设置台标/节目单/映射缓存目录（主程序传入 <data_dir>/hsj-cache）。"""
    global _cache_dir, _slug_map, _epg_map, _epg_by_slug, _epg_icons
    _cache_dir = path or ''
    if _cache_dir:
        try:
            os.makedirs(_cache_dir, exist_ok=True)
        except OSError:
            _cache_dir = ''
    _slug_map = _load_json_map('hsj-slug-map.json')
    _epg_map = _load_json_map('hsj-epg-map.json')
    # 重启后先用上次的 EPG 绑定与台标图标，避免清单已出但 tvg-id 暂未对齐
    state = _load_json_map('hsj-epg-state.json')
    if isinstance(state.get('by_slug'), dict):
        _epg_by_slug = {str(k): str(v) for k, v in state['by_slug'].items() if v}
    if isinstance(state.get('icons'), dict):
        _epg_icons = {str(k): str(v) for k, v in state['icons'].items() if v}


# ---- 频道名归一化（繁简 / 噪声 / 品牌） ----
_PAREN_RE = re.compile(r'[（(][^）)]{0,40}[）)]')
_NOISE_RE = re.compile(
    r'[\s\u3000\-—_·.,:;!?()\[\]{}<>《》「」『』【】/\\|&+*~@#^"\'\u200b-\u200f\ufe0f\U0001F000-\U0001FAFF]+',
    re.UNICODE,
)
_NORM_DROP = (
    '高清', '標清', '标清', '频道', '頻道', '電視台', '电视台', '衛視', '卫视',
    '国际', '國際', '亞洲', '亚洲', 'hd', 'sd', 'fhd', 'uhd', '4k', '8k',
    'tv', 'channel', 'television', '官方', '體育', '体育', '有限公司',
    'backup', '備用', '备用', '1080p', '720p', '576p', '480p',
)
_NORM_SUFFIX = ('台', '臺', '頻道', '频道', '卫视', '衛視', '电视', '電視')
_ALIAS = {
    '无线': 'tvb', '無綫': 'tvb', '凤凰': 'phoenixtv', '鳳凰': 'phoenixtv',
    '中视': 'ctv', '中視': 'ctv', '华视': 'cts', '華視': 'cts',
    '台视': 'ttv', '台視': 'ttv', '民视': 'ftv', '民視': 'ftv',
    '东森': 'ettv', '東森': 'ettv', '三立': 'set', '中天': 'cti',
    '纬来': 'vl', '緯來': 'vl', '靖天': 'sky', '龙华': 'ltv', '龍華': 'ltv',
    '八大': 'gtv', '爱尔达': 'elta', '愛爾達': 'elta',
    '公视': 'pts', '公視': 'pts', '镜电视': 'mirror', '鏡電視': 'mirror',
}
_BRAND_RE = re.compile(r'([\u4e00-\u9fff]{2,4}|[a-z]{2,})')


def _t2s_map():
    global _t2s
    if _t2s is not None:
        return _t2s
    data = {}
    try:
        with open(T2S_MAP_FILE, encoding='utf-8') as stream:
            loaded = json.load(stream)
        if isinstance(loaded, dict):
            data = loaded
    except (OSError, ValueError):
        pass
    _t2s = data
    return data


def _to_simplified(text):
    table = _t2s_map()
    return ''.join(table.get(ch, ch) for ch in text)


_EMOJI_RE = re.compile(r'[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]')
_GROUP_TAIL_RE = re.compile(r'[❶❷❸❹❺❻❼❽❾❿]+$')


def _clean_group_name(name):
    """母源分组名去 emoji / [挂梯] / 编号 / 「频道」后缀，输出简洁中文分类。"""
    s = _EMOJI_RE.sub('', name or '')
    s = s.replace('[挂梯]', '').replace('【挂梯】', '')
    s = _GROUP_TAIL_RE.sub('', s).strip()
    if s.endswith('频道') and len(s) > 2:
        s = s[:-2]
    return s or (name or '')


def _clean_channel_name(name):
    """频道名去 emoji、转简体、合并多余空白，便于显示与去重。"""
    s = unicodedata.normalize('NFKC', name or '')
    s = _EMOJI_RE.sub('', s)
    s = _to_simplified(s)
    s = re.sub(r'\s+', ' ', s).strip()
    return s or (name or '')


def _norm_key(text, loose=False, alias=False):
    s = unicodedata.normalize('NFKC', text or '')
    s = _PAREN_RE.sub('', s)
    s = _to_simplified(s).casefold()
    s = _NOISE_RE.sub('', s)
    if loose:
        for token in _NORM_DROP:
            s = s.replace(token, '')
        for token in _NORM_SUFFIX:
            if s.endswith(token) and len(s) > len(token) + 1:
                s = s[:-len(token)]
    if alias:
        for key, value in _ALIAS.items():
            if s.startswith(key) and len(s) > len(key):
                s = value + s[len(key):]
                break
    return s


def _brand(text):
    m = _BRAND_RE.match(text or '')
    return m.group(1) if m else ''


def _brand_ok(left, right):
    a, b = _brand(left), _brand(right)
    if not a or not b or a == b:
        return True
    if len(a) >= 2 and len(b) >= 2 and (a.startswith(b) or b.startswith(a)):
        return True
    return False


def _ccsh_map():
    global _ccsh_index
    if _ccsh_index is not None:
        return _ccsh_index
    data = {}
    try:
        with open(CCSH_INDEX_FILE, encoding='utf-8') as stream:
            raw = json.load(stream)
        channels = raw.get('channels') if isinstance(raw, dict) else None
        if isinstance(channels, dict):
            data = {k: v for k, v in channels.items() if isinstance(v, dict)}
    except (OSError, ValueError):
        data = {}
    _ccsh_index = data
    return data


def _ccsh_norm_map():
    global _ccsh_norm_index
    if _ccsh_norm_index is None:
        index = {}
        for name, entry in _ccsh_map().items():
            for key in (_norm_key(name), _norm_key(name, True), _norm_key(name, True, True)):
                if key:
                    index.setdefault(key, entry)
        _ccsh_norm_index = index
    return _ccsh_norm_index


def _meta_for(name, source_logo=''):
    """返回 (台标文件名或URL, EPG id, 源台标URL)；EPG 命中由 EPG 刷新阶段补全。"""
    entry = _ccsh_map().get(name) or _ccsh_norm_map().get(_norm_key(name, True))
    logo = str((entry or {}).get('logo') or '')
    epg = str((entry or {}).get('epg') or '')
    if not logo and source_logo:
        logo = source_logo
    return logo, epg, source_logo


# 国内清单与解析固定直连（忽略系统代理环境变量），海外中转才按需走 YSP_HSJ_PROXY
_direct_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_direct_no_redirect = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


# ---- keep-alive 连接池：resolve 阶段同一 host 的多次请求复用 TLS 连接 ----
# 背景：cdn6.cc.cd 这类源 master→变体→分片 同属一个 host，且 resolve 会对
# 候选线路连续发多次请求（_resolve_once + _probe_playable）。urllib 每次
# open() 都新建 TLS 握手（实测约 1s/次），批量解析时累积成主要延迟。
# 用标准库 http.client 维护按 (scheme,host,port) 分组的空闲连接，读完响应后
# 归还复用；设 YSP_HSJ_POOL=0 可关闭，回退到原 build_opener 行为。
class _ConnPool:
    MAX_PER_HOST = 6
    IDLE_TTL = 60.0
    MAX_BODY = 2 * 1024 * 1024  # 超过此大小的响应读完丢弃，不放回池中
    DRAIN_LIMIT = 256 * 1024    # chunked 响应读到此上限仍无 EOF 即视为流，丢弃连接

    def __init__(self):
        self._idle = {}  # key -> [(conn, ts), ...]
        self._lock = threading.Lock()

    @staticmethod
    def key(url):
        p = urllib.parse.urlsplit(url)
        scheme = (p.scheme or 'http').lower()
        host = (p.hostname or '').lower()
        port = p.port or (443 if scheme == 'https' else 80)
        return scheme, host, port

    def acquire(self, key, timeout):
        with self._lock:
            bucket = self._idle.get(key, [])
            while bucket:
                conn, ts = bucket.pop()
                if time.time() - ts < self.IDLE_TTL:
                    return conn
                try:
                    conn.close()
                except Exception:
                    pass
        scheme, host, port = key
        if scheme == 'https':
            return http.client.HTTPSConnection(host, port, timeout=timeout)
        return http.client.HTTPConnection(host, port, timeout=timeout)

    def release(self, key, conn, healthy=True):
        if healthy:
            with self._lock:
                bucket = self._idle.setdefault(key, [])
                if len(bucket) < self.MAX_PER_HOST:
                    bucket.append((conn, time.time()))
                    return
        try:
            conn.close()
        except Exception:
            pass

    def close_all(self):
        with self._lock:
            for bucket in self._idle.values():
                for conn, _ in bucket:
                    try:
                        conn.close()
                    except Exception:
                        pass
            self._idle.clear()


_conn_pool = _ConnPool()


class _PooledResponse:
    """包装 http.client 响应，提供 urllib 风格的 headers/read/close 接口。"""

    def __init__(self, pool, key, conn, resp, timeout):
        self._pool = pool
        self._key = key
        self._conn = conn
        self._resp = resp
        self._timeout = timeout
        self.headers = resp.headers
        self.status = resp.status
        self._closed = False

    def read(self, n=-1):
        return self._resp.read(n)

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._pool.release(self._key, self._conn, _drain_healthy(self._resp, self.headers))


def _drain_healthy(resp, headers):
    """尽量读尽响应体，返回连接是否可安全复用。

    - 有 Content-Length 且有限：按长度读尽 → 可复用。
    - chunked / 未知长度（cdn6 的 m3u8 即此类）：读到 DRAIN_LIMIT，
      不足上限说明遇到 EOF（有限文本）→ 可复用；达到上限说明是无限流 → 丢弃。
      绝不用 read() 无界读取，避免直播流永久阻塞。
    """
    try:
        clen = headers.get('Content-Length')
        if clen and clen.isdigit():
            if int(clen) > _conn_pool.MAX_BODY:
                return False
            resp.read()
            return True
        # 无 Content-Length：明确是媒体流的直接丢弃，避免 drain 一个无限流
        ctype = (headers.get('Content-Type') or '').lower()
        if any(t in ctype for t in ('video/', 'audio/', 'octet-stream', 'mp2t', 'mpegts')):
            return False
        chunk = resp.read(_conn_pool.DRAIN_LIMIT + 1)
        return len(chunk) <= _conn_pool.DRAIN_LIMIT
    except Exception:
        return False


def _drain_and_release(key, conn, resp):
    """302/错误页：体很小，读尽后归还；异常体直接关闭。"""
    healthy = _drain_healthy(resp, resp.headers)
    _conn_pool.release(key, conn, healthy)


def _pool_enabled():
    return os.environ.get('YSP_HSJ_POOL', '1') != '0'


def _pooled_open(url, timeout):
    """直连 GET（忽略系统代理）：带 keep-alive 复用，返回 urllib 风格响应。

    - 复用连接池中的空闲连接；对端已关闭时自动用新连接重试一次。
    - 3xx 以 HTTPError 抛出，调用方从 exc.headers 取 Location（与原 _NoRedirect 一致）。
    - 200 返回 _PooledResponse，支持 headers.get()/read(n)/close()。
    """
    key = _conn_pool.key(url)
    parts = urllib.parse.urlsplit(url)
    path = parts.path or '/'
    if parts.query:
        path += '?' + parts.query
    headers = {'User-Agent': UA}
    last_exc = None
    for attempt in (0, 1):
        conn = _conn_pool.acquire(key, timeout)  # 首次取空闲连接，重试时池中已空→新建
        try:
            conn.request('GET', path, headers=headers)
            resp = conn.getresponse()
            status = resp.status
            if status in (301, 302, 303, 307, 308):
                hdrs = resp.headers
                _drain_and_release(key, conn, resp)
                raise urllib.error.HTTPError(url, status, 'redirect', hdrs, None)
            if not (200 <= status < 300):
                hdrs = resp.headers
                reason = resp.reason or 'error'
                _drain_and_release(key, conn, resp)
                raise urllib.error.HTTPError(url, status, reason, hdrs, None)
            return _PooledResponse(_conn_pool, key, conn, resp, timeout)
        except urllib.error.HTTPError:
            raise
        except Exception as exc:
            last_exc = exc
            try:
                conn.close()
            except Exception:
                pass
            if attempt == 0:
                continue
    raise last_exc if last_exc else HsjError('pooled open failed')


def _opener_for(use_proxy):
    proxy = _proxy_url() if use_proxy else ''
    key = proxy or '__direct__'
    with _lock:
        opener = _opener_cache.get(key)
        if opener is None:
            if proxy:
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({'http': proxy, 'https': proxy})
                )
            else:
                opener = _direct_opener
            if len(_opener_cache) > 8:
                _opener_cache.clear()
            _opener_cache[key] = opener
        return opener


def _open_relay(url, timeout, probe_bytes=0):
    """打开中转上游：直连优先，失败且配置了代理时自动降级到代理。

    返回 (响应对象, 预读字节)；调用方负责关闭响应。这样 OpenWrt host 网络下
    既能在直连可达时零代理开销，也能在直连不通时借道 passwall 等代理。
    """
    proxy = _proxy_url()
    order = [False, True] if proxy else [False]
    last_exc = None
    for use_proxy in order:
        try:
            req = urllib.request.Request(url, headers={'User-Agent': UA})
            resp = _opener_for(use_proxy).open(req, timeout=timeout)
            head = resp.read(probe_bytes) if probe_bytes else b''
            return resp, head
        except Exception as exc:
            last_exc = exc
            continue
    raise last_exc if last_exc else HsjError('relay open failed')


def _fetch_list(url):
    req = urllib.request.Request(url, headers={'User-Agent': UA})
    try:
        with _direct_opener.open(req, timeout=TIMEOUT) as resp:
            raw = resp.read(32 * 1024 * 1024)
    except Exception as exc:
        raise HsjError('%s: %s' % (type(exc).__name__, exc)) from None
    text = None
    for encoding in ('utf-8', 'gb18030'):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        raise HsjError('list decode failed')
    if '#genre#' not in text and '#EXTM3U' not in text[:2048]:
        raise HsjError('list format unexpected')
    return text


def _env_list(name):
    return [x.strip().lower() for x in os.environ.get(name, '').split(',') if x.strip()]


def _group_blocked(group_name):
    """分组是否应整组丢弃：内置黑名单 + 关键词 + 环境变量白名单 YSP_HSJ_GROUPS。"""
    allow = _env_list('YSP_HSJ_GROUPS')
    if allow:
        return group_name.lower() not in allow
    if group_name in SKIP_GROUPS:
        return True
    return any(k in group_name for k in GROUP_BLOCK_KEYWORDS)


def _overseas_group_allowed(group_name):
    low = group_name.lower()
    if any(k.lower() in low for k in OVERSEAS_GROUP_DENY):
        return False
    return any(k in group_name for k in OVERSEAS_GROUP_ALLOW)


def _channel_blocked(channel_name):
    low = channel_name.lower()
    for kw in ADULT_KEYWORDS:
        if kw in low:
            return True
    for kw in _env_list('YSP_HSJ_BLOCK'):
        if kw in low:
            return True
    return False


def _region_of(name, raw_group):
    """按频道名/源分组把频道归入地区，用于老华视界式的地区分类。"""
    low = re.sub(r'[\s　]+', '', _clean_channel_name(name)).lower()
    gl = re.sub(r'[\s　]+', '', _clean_group_name(raw_group or '')).lower()
    mapped = REGION_GROUP_MAP.get(gl)
    if mapped:
        return mapped
    for region, zh_words, en_words in REGION_NAME_RULES:
        if any(w in low for w in zh_words):
            return region
        if any(_word_hit(low, w) for w in en_words):
            return region
    return '综合'


def _word_hit(text, word):
    """英文品牌词前缀匹配：词前不能是字母，允许后接小写后缀（hoytv/tvbs/tvbplus/viutvsix）。"""
    return re.search(r'(?<![a-z])' + re.escape(word), text) is not None


def _stable_slug(group, name):
    """归一化频道名复用旧 slug；上游改名后订阅地址不失效。

    同一频道可能出现在多个分组（多线路）。以「归一化频道名 + 分组」为主键，
    同名不同组时落到复合键，避免两个频道共用一个 slug 导致后者在索引里丢失。
    """
    global _slug_map
    key = _norm_key(name, True)
    base = _slug(group, name)
    if not key:
        return base
    if _slug_map is None:
        _slug_map = _load_json_map('hsj-slug-map.json')
    record = _slug_map.get(key)
    if isinstance(record, dict) and record.get('name') == name and record.get('group') == group:
        return str(record.get('slug') or base)
    # 同一归一化名下的其他写法（繁简/空格/横杠）各占一条线路，必须各自有独立 slug，
    # 否则 _slug_index 会互相覆盖，导致订阅里出现两条指向同一失效线路的重复条目。
    exact_key = key + '|' + base
    other = _slug_map.get(exact_key)
    if isinstance(other, dict) and other.get('slug'):
        return str(other['slug'])
    if not isinstance(record, dict):
        _slug_map[key] = {'slug': base, 'name': name, 'group': group}
    _slug_map[exact_key] = {'slug': base, 'name': name, 'group': group}
    _save_json_map('hsj-slug-map.json', _slug_map)
    return base


def _make_channel(group, name, url, source_logo='', urls=None):
    logo, epg, src_logo = _meta_for(name, source_logo)
    slug = _stable_slug(group, name)
    # 清单刷新会重建频道对象；已合并的 EPG 绑定按 slug 保留，避免刷新后 tvg-id 退回旧值
    dyn_epg = _epg_by_slug.get(slug)
    if dyn_epg:
        epg = dyn_epg
    return {
        'slug': slug,
        'name': name,
        'url': url,
        'urls': urls or [url],
        'logo': logo,
        'epg': epg,
        'source_logo': src_logo,
    }


def _parse_list(text):
    """旧版 #genre# 纯文本清单（兼容自定义 YSP_HSJ_SOURCE）。"""
    groups, current = [], None
    skipped = {'groups': 0, 'channels': 0}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.endswith(',#genre#'):
            name = line[:-len(',#genre#')].strip()
            if not name or _group_blocked(name):
                current = None
                skipped['groups'] += 1
                continue
            current = {'name': name, 'channels': []}
            groups.append(current)
            continue
        if current is None or ',' not in line:
            continue
        name, url = line.split(',', 1)
        name, url = name.strip(), url.strip()
        if not name or not url.startswith(('http://', 'https://')):
            continue
        if _channel_blocked(name):
            skipped['channels'] += 1
            continue
        if any(ch['name'] == name for ch in current['channels']):
            continue
        current['channels'].append(_make_channel(current['name'], name, url))
    groups = [g for g in groups if g['channels']]
    if not groups:
        raise HsjError('no channels parsed')
    global _filtered_stats
    _filtered_stats = skipped
    return groups


def _parse_m3u(text):
    """母源 M3U：#EXTINF + group-title，只保留海外分组并归一化为简洁分类/频道名。"""
    lines = text.splitlines()
    groups, by_name = [], {}
    skipped = {'groups': 0, 'channels': 0}
    blocked_groups = set()
    seen = collections.defaultdict(set)
    for i, line in enumerate(lines):
        s = line.strip()
        if not s.startswith('#EXTINF'):
            continue
        m_group = re.search(r'group-title="([^"]*)"', s)
        raw_group = m_group.group(1).strip() if m_group else ''
        raw_name = s.split(',', 1)[1].strip() if ',' in s else ''
        m_logo = re.search(r'tvg-logo="([^"]*)"', s)
        source_logo = m_logo.group(1).strip() if m_logo else ''
        url = ''
        for j in range(i + 1, min(i + 5, len(lines))):
            nxt = lines[j].strip()
            if nxt.startswith('#'):
                continue
            if nxt.startswith(('http://', 'https://')):
                url = nxt
            break
        if not raw_group or not raw_name or not url:
            continue
        if _group_blocked(raw_group) or not _overseas_group_allowed(raw_group):
            if raw_group not in blocked_groups:
                blocked_groups.add(raw_group)
                skipped['groups'] += 1
            continue
        group = _clean_group_name(raw_group)
        name = _clean_channel_name(raw_name)
        if _channel_blocked(name):
            skipped['channels'] += 1
            continue
        if name in seen[group]:
            continue
        seen[group].add(name)
        if group not in by_name:
            by_name[group] = {'name': group, 'channels': []}
            groups.append(by_name[group])
        by_name[group]['channels'].append(_make_channel(group, name, url, source_logo))
    groups = [g for g in groups if g['channels']]
    if not groups:
        raise HsjError('no channels parsed')
    global _filtered_stats
    _filtered_stats = skipped
    return groups


def _parse_catalog(text):
    if '#EXTM3U' in text[:2048]:
        return _parse_m3u(text)
    return _parse_list(text)


# jdshipin php 入口已不可用（连接被重置），这些 id 在 163189 上仍有对应线路
JDSHIPIN_163189_IDS = frozenset(('as', 'asam', 'fct', 'fhhk', 'fhzw', 'fhzx', 'j1', 'mzt', 'wxxw', 'yzwx'))


def _normalize_stream_url(url):
    """163189 线路统一到实测可用节点：/163189/ 走 cdn6.cc.cd，/live/ 走 cdn5.163189.xyz。"""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    host = (parts.hostname or '').lower()
    if host == 'php.jdshipin.com':
        query = urllib.parse.parse_qs(parts.query)
        ident = (query.get('id') or [''])[0]
        if ident in JDSHIPIN_163189_IDS:
            return 'https://cdn6.cc.cd/163189/' + ident
        return url
    if not (host.endswith('.163189.xyz') or host.endswith('.cc.cd') or host == 'fast.hidns.vip'):
        return url
    tail = parts.path + (('?' + parts.query) if parts.query else '')
    if parts.path.startswith('/163189/'):
        return 'https://cdn6.cc.cd' + tail
    if parts.path.startswith('/live/'):
        return 'https://cdn5.163189.xyz' + tail
    return url


def _entries_from_text(text):
    """把单个源解析为 [(name, url, source_logo, raw_group)]，兼容 M3U 与 #genre# 两种格式。"""
    out = []
    if '#EXTM3U' in text[:2048]:
        lines = text.splitlines()
        for i, line in enumerate(lines):
            s = line.strip()
            if not s.startswith('#EXTINF'):
                continue
            m_group = re.search(r'group-title="([^"]*)"', s)
            raw_group = m_group.group(1).strip() if m_group else ''
            raw_name = s.split(',', 1)[1].strip() if ',' in s else ''
            m_logo = re.search(r'tvg-logo="([^"]*)"', s)
            source_logo = m_logo.group(1).strip() if m_logo else ''
            url = ''
            for j in range(i + 1, min(i + 5, len(lines))):
                nxt = lines[j].strip()
                if nxt.startswith('#'):
                    continue
                if nxt.startswith(('http://', 'https://')):
                    url = nxt
                break
            if raw_name and url:
                out.append((raw_name, _normalize_stream_url(url), source_logo, raw_group))
    else:
        current = ''
        for line in text.splitlines():
            s = line.strip()
            if not s:
                continue
            if s.endswith(',#genre#'):
                current = s[:-len(',#genre#')].strip()
                continue
            if ',' not in s:
                continue
            name, url = s.split(',', 1)
            name, url = name.strip(), url.strip()
            if name and url.startswith(('http://', 'https://')):
                out.append((name, _normalize_stream_url(url), '', current))
    return out


_RADIO_RE = re.compile(r'电台|電台|radio|D100|(?:^|[^A-Za-z])AM\d{3,4}|FM\s*\d', re.I)


def _is_radio_channel(name):
    """电台类纯音频频道：APTv 等电视播放器只会黑屏，统一不收录。"""
    text = name or ''
    if any(k in text for k in ('电视', '電視', 'TV', 'tv')):
        return False
    return _RADIO_RE.search(text) is not None


_DEDUPE_ALIAS = {
    '港台电视31': 'rthk31', '港台电视32': 'rthk32',
    '港台31': 'rthk31', '港台32': 'rthk32',
    'rhk31': 'rthk31', 'rhk32': 'rthk32',
    '凤凰资询': '凤凰资讯', '凤凰卫视': '凤凰中文', '凤凰': '凤凰中文',
}


def _dedupe_key(name):
    """组内去重键：剥掉「TVB/无线」等台头前缀后做宽松归一，备份线/高清线并到同一频道。"""
    s = name or ''
    for _ in range(3):
        low = s.lower()
        for prefix in ('tvb', '无线', '無綫'):
            if low.startswith(prefix) and len(s) > len(prefix) + 1:
                s = s[len(prefix):].lstrip()
                break
        else:
            break
    key = _norm_key(s, True) or s
    low = (name or '').lower()
    if '4k' in low or '8k' in low:
        key += '|uhd'
    return _DEDUPE_ALIAS.get(key, key)


def _build_region_groups(entries):
    """把多源合并后的频道按地区分组；组内按归一化名称去重，按 REGION_ORDER 排序。

    条目可为 4 元组 (名称, 地址, 源台标, 源分组)，或 5 元组（末位为线路优先级，越大越优先）。
    同名频道的所有线路按优先级保留为候选列表，解析时逐条回退，避免主线路失效即无法播放。
    国内（大陆）频道不进海外目录，直接丢弃。
    """
    buckets = collections.defaultdict(dict)
    skipped = {'groups': 0, 'channels': 0}
    for entry in entries:
        raw_name, url, source_logo, raw_group = entry[:4]
        priority = entry[4] if len(entry) > 4 else 0
        if _group_blocked(raw_group) or _channel_blocked(raw_name):
            skipped['channels'] += 1
            continue
        name = _clean_channel_name(raw_name)
        if not name:
            continue
        if _is_radio_channel(name):
            skipped['channels'] += 1
            continue
        region = _region_of(name, raw_group)
        if region == '大陆':
            skipped['channels'] += 1
            continue
        key = _dedupe_key(name)
        slot = buckets[region].get(key)
        if slot is None:
            pref = PREFERRED_STREAMS.get((region, key), ())
            verified = VERIFIED_STREAMS.get((region, key))
            extra = [(VERIFIED_PRIO, verified)] if verified else []
            buckets[region][key] = {
                'name': name,
                'logo': source_logo,
                'logo_prio': priority if source_logo else -1,
                'prio': priority,
                'urls': [(8, u) for u in pref] + extra + [(priority, url)],
            }
            continue
        slot['urls'].append((priority, url))
        if source_logo and (not slot['logo'] or priority > slot['logo_prio']):
            slot['logo'] = source_logo
            slot['logo_prio'] = priority
        if priority > slot['prio']:
            slot['name'] = name
            slot['prio'] = priority
    groups = []
    for region in REGION_ORDER:
        if region == '大陆':
            continue
        items = buckets.get(region)
        if not items:
            continue
        channels = []
        for slot in items.values():
            urls = []
            for _prio, url in sorted(slot['urls'], key=lambda pair: -pair[0]):
                if url not in urls:
                    urls.append(url)
            channels.append(_make_channel(region, slot['name'], urls[0], slot['logo'], urls))
        groups.append({'name': region, 'channels': channels})
    if not groups:
        raise HsjError('no channels parsed')
    global _filtered_stats
    _filtered_stats = skipped
    return groups


def _refresh_now(urls, now):
    global _catalog, _catalog_at, _catalog_failed_at, _last_error, _slug_index, _refreshing
    # 逐源拉取，单源失败不影响其他源；四源全部失败才判定失败
    entries = []
    errors = []
    for source_id, url in urls:
        try:
            items = _entries_from_text(_fetch_list(url))
            keep = SOURCE_KEEP_GROUPS.get(source_id)
            if keep:
                items = [item for item in items if item[3] in keep]
            prio = SOURCE_PRIORITY.get(source_id, 1)
            entries.extend(
                (n, u, l, g, 6 if u.startswith(('https://cdn6.cc.cd/163189/', 'https://cdn5.163189.xyz/live/')) else prio)
                for n, u, l, g in items
            )
        except Exception as exc:
            errors.append('%s:%s' % (source_id, type(exc).__name__))
    if not entries:
        with _lock:
            _catalog_failed_at = now
            _last_error = 'all sources failed: ' + ', '.join(errors[:6])
            _refreshing = False
        return _catalog
    # 凤凰中文/资讯台优先线路（最高优先级），同名频道优先走这里
    phoenix = [
        (name, url, '', region, 9)
        for name, region, candidates in PHOENIX_SOURCES
        for url in candidates
    ]
    entries = phoenix + entries
    try:
        groups = _build_region_groups(entries)
    except HsjError as exc:
        with _lock:
            _catalog_failed_at = now
            _last_error = str(exc)
            _refreshing = False
        return _catalog
    index = {}
    for group in groups:
        for ch in group['channels']:
            index[ch['slug']] = (
                ch['name'], group['name'], ch['url'], ch.get('logo', ''),
                ch.get('epg', ''), ch.get('source_logo', ''),
                ch.get('urls') or [ch['url']],
            )
    with _lock:
        _catalog = groups
        _catalog_at = now
        _catalog_failed_at = 0.0
        _last_error = ''
        _slug_index = index
        _refreshing = False
    return _catalog


def catalog(force=False):
    """返回分组后的频道目录；过期时先给旧目录，后台刷新，请求路径永不阻塞。"""
    global _refreshing
    if not enabled():
        return []
    urls = _source_urls()
    now = time.time()
    with _lock:
        cached = _catalog
        fresh = bool(cached) and (now - _catalog_at < CATALOG_TTL)
        cooling = bool(_catalog_failed_at) and (now - _catalog_failed_at < CATALOG_FAIL_COOLDOWN)
        need_refresh = force or not fresh
    if cached and not force:
        if need_refresh and not cooling:
            with _lock:
                if not _refreshing:
                    _refreshing = True
                    threading.Thread(target=_refresh_now, args=(urls, now), daemon=True, name='hsj-refresh').start()
        return cached
    with _lock:
        if _refreshing and not force:
            return _catalog
        _refreshing = True
    return _refresh_now(urls, now)


def _looks_like_stream(head, content_type, url):
    """判断 200 响应体是否是可直接播放的流（而非 HTML 错误页）。"""
    low = (content_type or '').lower()
    if 'html' in low or 'json' in low or 'xml' in low:
        return False
    if 'video/' in low or 'audio/' in low or 'mpegurl' in low or 'octet-stream' in low:
        return True
    h = (head or b'').lstrip()
    if h.startswith(b'#EXTM3U') or h.startswith(b'FLV'):
        return True
    if len(h) >= 376 and h[0] == 0x47 and h[188] == 0x47:
        return True
    path = urllib.parse.urlsplit(url or '').path.lower()
    return bool(h) and path.endswith(('.m3u8', '.ts', '.flv', '.mp4'))


def _resolve_once(channel_url, timeout=TIMEOUT):
    """请求一次播放地址，返回 (地址, 是否直连)；占位视频或失败返回 ('', False)。"""
    try:
        if _pool_enabled():
            resp = _pooled_open(channel_url, timeout)
        else:
            resp = _direct_no_redirect.open(
                urllib.request.Request(channel_url, headers={'User-Agent': UA}), timeout=timeout
            )
        location = resp.headers.get('Location') or ''
        if not location:
            try:
                head = resp.read(1024)
                ctype = resp.headers.get('Content-Type') or ''
                direct = channel_url if _looks_like_stream(head, ctype, channel_url) else ''
            finally:
                resp.close()
            return direct, bool(direct)
        resp.close()
    except urllib.error.HTTPError as exc:
        location = exc.headers.get('Location') or ''
    except Exception:
        return '', False
    host = (urllib.parse.urlsplit(location).hostname or '').lower()
    if not host or any(k in host for k in PLACEHOLDER_HOST):
        return '', False
    return location, False


def _probe_playable(url, timeout=PROBE_TIMEOUT, depth=0):
    """验证解析出的地址确实返回可播放内容，避免把 302/主列表变体到死链的地址交给播放器。"""
    target = url
    for _ in range(3):
        try:
            if _pool_enabled():
                resp = _pooled_open(target, timeout)
            else:
                resp = _direct_no_redirect.open(
                    urllib.request.Request(target, headers={'User-Agent': UA}), timeout=timeout
                )
            try:
                head = resp.read(4096)
                ctype = resp.headers.get('Content-Type') or ''
            finally:
                resp.close()
            if not _looks_like_stream(head, ctype, target):
                return False
            text = head.decode('utf-8', 'ignore')
            if depth < 1 and '#EXTM3U' in text and '#EXT-X-STREAM-INF' in text:
                for line in text.splitlines():
                    s = line.strip()
                    if s and not s.startswith('#'):
                        variant = urllib.parse.urljoin(target, s)
                        return _probe_playable(variant, timeout, depth + 1)
                return False
            return True
        except urllib.error.HTTPError as exc:
            location = exc.headers.get('Location') or ''
            if exc.code in (301, 302, 303, 307, 308) and location:
                target = urllib.parse.urljoin(target, location)
                continue
            return False
        except Exception:
            return False
    return False


def is_dead(slug):
    with _lock:
        expiry = _dead.get(slug)
        if not expiry:
            return False
        if expiry <= time.time():
            _dead.pop(slug, None)
            return False
        return True


def resolve(slug):
    """把 hsj_ 频道解析成可直接播放的地址（兼容 302 / 明文 m3u8 / 直连 TS-FLV）。

    同名频道可能保留多条候选线路：按优先级逐条尝试并验证目标可播，总耗时受限。
    """
    global _last_error
    if not _slug_index:
        catalog()
    with _lock:
        entry = _slug_index.get(slug)
        cached = _play_cache.get(slug)
    if not entry:
        raise HsjError('unknown channel')
    now = time.time()
    if cached and now - cached[1] < _play_ttl():
        return cached[0]
    candidates = list(entry[6]) if len(entry) > 6 and entry[6] else [entry[2]]
    deadline = now + RESOLVE_BUDGET
    for channel_url in candidates[:MAX_RESOLVE_CANDIDATES]:
        if time.time() > deadline:
            break
        location, _direct = _resolve_once(channel_url, RESOLVE_TIMEOUT)
        if not location:
            continue
        if not _probe_playable(location):
            continue
        with _lock:
            _play_cache[slug] = (location, now)
            _dead.pop(slug, None)
            _last_error = ''
        return location
    ttl = DEAD_TTL
    try:
        ttl = max(60.0, float(os.environ.get('YSP_HSJ_DEAD_TTL', '') or DEAD_TTL))
    except ValueError:
        ttl = DEAD_TTL
    with _lock:
        _dead[slug] = now + ttl
        _last_error = 'no signal (placeholder), hidden for %ds' % int(ttl)
    if cached:
        return cached[0]
    raise HsjError('上游无信号（占位视频），已从订阅隐藏 %d 分钟' % int(ttl // 60))


def group_of(slug):
    if not _slug_index:
        catalog()
    with _lock:
        entry = _slug_index.get(slug)
    return entry[1] if entry else ''


def should_relay(slug):
    """直链优先：默认不中转；只有直连失败被标记 dead 的频道才走网关兜底。"""
    mode = _relay_mode()
    if mode == 'off':
        return False
    if mode == 'all':
        return True
    # auto：直连失败的频道才中转（resolve 失败会写入 _dead）
    return is_dead(slug)


def _relay_register(url, use_proxy):
    token = hashlib.md5(url.encode('utf-8')).hexdigest()[:16]
    now = time.time()
    with _relay_lock:
        if len(_relay_urls) >= RELAY_MAX_URLS:
            for key, value in list(_relay_urls.items()):
                if value[1] <= now:
                    _relay_urls.pop(key, None)
            if len(_relay_urls) >= RELAY_MAX_URLS:
                _relay_urls.clear()
        _relay_urls[token] = (url, now + RELAY_TTL, bool(use_proxy))
    return token


_URI_ATTR_RE = re.compile(r'URI="([^"]+)"')


def _rewrite_media_url(raw, base_url, proto, host, use_proxy):
    target = urllib.parse.urljoin(base_url, raw.strip())
    if not target.startswith(('http://', 'https://')):
        return raw
    token = _relay_register(target, use_proxy)
    return '%s://%s/hsj_s/%s.ts' % (proto, host, token)


def _rewrite_playlist(text, base_url, proto, host, use_proxy):
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith('#'):
            if 'URI="' in s:
                s = _URI_ATTR_RE.sub(
                    lambda m: 'URI="%s"' % _rewrite_media_url(m.group(1), base_url, proto, host, use_proxy),
                    s,
                )
            out.append(s)
        else:
            out.append(_rewrite_media_url(s, base_url, proto, host, use_proxy))
    return '\n'.join(out) + '\n'


def relay_playlist(slug, proto, host):
    """把上游变成网关中转 m3u8。

    - 上游本身是 m3u8：逐行解析并把分片重写为 /hsj_s/<token>.ts。
    - 上游是直连 TS/FLV 直播流（本项目海外源多为这种）：生成一个单行 m3u8，
      指向 /hsj_l/<token> 由网关流式转发，播放器全程只连网关，不直连海外。
    失败抛 HsjError。
    """
    group = group_of(slug)
    use_proxy = is_overseas_group(group) and bool(_proxy_url())
    key = (slug, proto, host)
    now = time.time()
    with _lock:
        cached = _relay_pl_cache.get(key)
    if cached and now - cached[1] < 1.0:
        return cached[0]
    location = resolve(slug)
    try:
        resp, head = _open_relay(location, TIMEOUT, probe_bytes=4096)
    except Exception as exc:
        raise HsjError('relay playlist failed: %s' % type(exc).__name__) from None
    try:
        ctype = (resp.headers.get('Content-Type') or '').lower()
        head_text = head.decode('utf-8', 'replace').lstrip()
        # 上游是 m3u8 播放列表
        if '#EXTM3U' in head_text or 'mpegurl' in ctype:
            raw = head + resp.read(2 * 1024 * 1024)
            text = raw.decode('utf-8', 'replace')
            if '#EXTM3U' not in text:
                raise HsjError('relay playlist invalid')
            rewritten = _rewrite_playlist(text, location, proto, host, use_proxy)
        # 上游是直连直播流（TS/FLV/视频二进制），用网关流式转发包装
        elif _looks_like_stream(head, ctype, location):
            token = _relay_register(location, use_proxy)
            rewritten = (
                '#EXTM3U\n#EXT-X-VERSION:3\n'
                '#EXT-X-TARGETDURATION:10\n'
                '#EXT-X-MEDIA-SEQUENCE:0\n'
                '#EXTINF:10.0,\n'
                '%s://%s/hsj_l/%s\n' % (proto, host, token)
            )
        else:
            raise HsjError('relay playlist invalid')
    finally:
        resp.close()
    with _lock:
        if len(_relay_pl_cache) > 512:
            _relay_pl_cache.clear()
        _relay_pl_cache[key] = (rewritten, now)
    return rewritten


def relay_stream(token):
    """流式转发直连直播流：返回 (迭代器, 分片声明字节数)。

    迭代器边读边产出，让播放器持续收到数据而不是等上游结束；配合主程序
    chunked 输出，避免把整场直播攒在内存里。失败返回 (None, 0)。
    """
    now = time.time()
    with _relay_lock:
        entry = _relay_urls.get(token)
        if entry and entry[1] <= now:
            _relay_urls.pop(token, None)
            entry = None
    if not entry:
        return None, 0
    url, _expires, _use_proxy = entry
    # 每次播放续期，避免长时间观看时 token 到期
    with _relay_lock:
        _relay_urls[token] = (url, now + RELAY_TTL, _use_proxy)

    def generate():
        resp = None
        try:
            resp, _ = _open_relay(url, STREAM_TIMEOUT)
            while True:
                chunk = resp.read(STREAM_CHUNK)
                if not chunk:
                    break
                yield chunk
        except Exception:
            return
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass

    return generate(), 0


def relay_segment(token):
    now = time.time()
    with _relay_lock:
        entry = _relay_urls.get(token)
        if entry and entry[1] <= now:
            _relay_urls.pop(token, None)
            entry = None
    if not entry:
        return None
    url, _expires, _use_proxy = entry
    try:
        resp, _ = _open_relay(url, 15.0)
        with resp:
            return resp.read(20 * 1024 * 1024)
    except Exception:
        return None


def _channel_entry(slug):
    if not _slug_index:
        catalog()
    with _lock:
        return _slug_index.get(slug)


def logo_of(slug):
    entry = _channel_entry(slug)
    return entry[3] if entry else ''


def source_logo_of(slug):
    entry = _channel_entry(slug)
    return entry[5] if entry and len(entry) > 5 else ''


def epg_of(slug):
    with _lock:
        dynamic = _epg_by_slug.get(slug)
    if dynamic:
        return dynamic
    entry = _channel_entry(slug)
    return entry[4] if entry else ''


def _http_get(url, timeout, max_bytes):
    req = urllib.request.Request(url, headers={'User-Agent': UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read(max_bytes + 1)
    except Exception:
        return None
    if not data or len(data) > max_bytes:
        return None
    return data


def _logo_disk_path(slug):
    if not _cache_dir:
        return ''
    return os.path.join(_cache_dir, 'logos', slug + '.png')


def _logo_from_mem(slug):
    with _lock:
        data = _logo_mem.get(slug)
        if data is not None:
            _logo_mem.move_to_end(slug)
        return data


def _logo_to_mem(slug, data):
    global _logo_mem_bytes
    with _lock:
        old = _logo_mem.pop(slug, None)
        if old is not None:
            _logo_mem_bytes -= len(old)
        _logo_mem[slug] = data
        _logo_mem_bytes += len(data)
        while _logo_mem_bytes > LOGO_MEM_MAX_BYTES and _logo_mem:
            _, dropped = _logo_mem.popitem(last=False)
            _logo_mem_bytes -= len(dropped)


def _logo_failed(slug):
    with _lock:
        expiry = _logo_fail_until.get(slug)
        return bool(expiry and expiry > time.time())


def _mark_logo_failed(slug):
    with _lock:
        _logo_fail_until[slug] = time.time() + LOGO_FAIL_TTL


def _load_json_file(path):
    try:
        with open(path, encoding='utf-8') as stream:
            data = json.load(stream)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _tvlogo_file(name):
    """中文频道名 -> wanglindl/TVlogo 文件名（港澳台等）。"""
    global _tvlogo_index
    if _tvlogo_index is None:
        _tvlogo_index = _load_json_file(TVLOGO_INDEX_FILE)
    for loose, alias in ((False, False), (True, False), (True, True)):
        key = _norm_key(name, loose, alias)
        if key and key in _tvlogo_index:
            return _tvlogo_index[key]
    return ''


def _slug_ascii(name):
    text = (name or '').lower().replace('&', ' and ')
    return re.sub(r'[^a-z0-9]+', '-', text).strip('-')


def _tvlogos_rel(name, group):
    """英文频道名 + 地区分组 -> tv-logos 仓库相对路径（countries/<国家>/<文件>）。"""
    global _tvlogos_index
    if _tvlogos_index is None:
        _tvlogos_index = _load_json_file(TVLOGOS_INDEX_FILE)
    base = _slug_ascii(name)
    if not base:
        return ''
    allowed = TVLOGOS_GROUP_DIRS.get(group)
    for cand in (base, re.sub(r'-(hd|fhd|sd|4k|8k|uhd)$', '', base)):
        entry = _tvlogos_index.get(cand)
        if not entry:
            continue
        items = [entry] if isinstance(entry, str) else entry
        if not isinstance(items, list):
            continue
        for rel in items:
            if not isinstance(rel, str):
                continue
            if allowed and rel.split('/', 1)[0] not in allowed:
                continue
            return rel
    return ''


def _default_logo_bytes():
    """无台标频道的兜底台标（TMXK），读一次常驻内存。"""
    global _default_logo
    if _default_logo is None:
        try:
            with open(DEFAULT_LOGO_FILE, 'rb') as stream:
                data = stream.read(LOGO_MAX_BYTES + 1)
            _default_logo = data if data.startswith(b'\x89PNG') else b''
        except OSError:
            _default_logo = b''
    return _default_logo


def _extra_logo_candidates(slug):
    """CCSH/母源之外的台标来源：EPG 图标、wanglindl/TVlogo、tv-logos。"""
    entry = _channel_entry(slug)
    if not entry:
        return []
    name, group = entry[0], entry[1]
    urls = []
    epg_id = epg_of(slug)
    if epg_id:
        with _lock:
            icon = _epg_icons.get(epg_id, '')
        if icon.startswith(('http://', 'https://')):
            urls.append(icon)
    fn = _tvlogo_file(name)
    if fn:
        quoted = urllib.parse.quote(fn)
        urls.extend(base + quoted for base in TVLOGO_MIRRORS)
    rel = _tvlogos_rel(name, group)
    if rel:
        urls.extend(base + rel for base in TVLOGOS_MIRRORS)
    return urls


def _has_real_logo(ch, group=''):
    """诊断统计用：频道是否有可命中的真实台标（不含 TMXK 兜底）。"""
    if ch.get('logo') or ch.get('source_logo'):
        return True
    if ch.get('epg') and _epg_icons.get(ch['epg']):
        return True
    if _tvlogo_file(ch.get('name', '')):
        return True
    return bool(_tvlogos_rel(ch.get('name', ''), group or ch.get('group', '')))


def logo_bytes(slug):
    """返回频道台标 PNG 字节；CCSH/母源优先，其次 EPG 图标与公开台标库，最终回退 TMXK 默认台标。"""
    filename = logo_of(slug)
    source_logo = source_logo_of(slug)
    data = _logo_from_mem(slug)
    if data:
        return data
    path = _logo_disk_path(slug)
    if path and os.path.isfile(path):
        try:
            with open(path, 'rb') as stream:
                data = stream.read(LOGO_MAX_BYTES + 1)
            if data.startswith(b'\x89PNG') and len(data) <= LOGO_MAX_BYTES:
                _logo_to_mem(slug, data)
                return data
        except OSError:
            pass
    if _logo_failed(slug):
        return _default_logo_bytes()
    candidates = []
    if filename and not filename.startswith(('http://', 'https://')):
        quoted = urllib.parse.quote(filename)
        candidates.extend(base + 'logo/' + quoted for base in CCSH_MIRRORS)
    if source_logo.startswith(('http://', 'https://')):
        candidates.append(source_logo)
    candidates.extend(_extra_logo_candidates(slug))
    for url in candidates:
        data = _http_get(url, LOGO_TIMEOUT, LOGO_MAX_BYTES)
        if data and data.startswith(b'\x89PNG'):
            _logo_to_mem(slug, data)
            if path:
                try:
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    tmp = path + '.tmp'
                    with open(tmp, 'wb') as stream:
                        stream.write(data)
                    os.replace(tmp, path)
                except OSError:
                    pass
            return data
    if candidates:
        _mark_logo_failed(slug)
    return _default_logo_bytes()


def _epg_disk_path():
    return os.path.join(_cache_dir, 'epg.xml') if _cache_dir else ''


def _epg_valid(data):
    if not data:
        return False
    head = data[:4096].lower()
    return b'<tv' in head and (b'<channel' in head or b'<programme' in head)


def _epg_source_raw(src, url):
    """下载单个 EPG 源的原始字节：gz 源保持压缩态，内存占用远小于解压后。"""
    if src == 'ccsh':
        for base in CCSH_MIRRORS:
            data = _http_get(base + 'e.xml', EPG_TIMEOUT, EPG_MAX_BYTES)
            if _epg_valid(data):
                return data, False
        return None, False
    raw = _http_get(url, EPG_TIMEOUT, EPG_GZ_MAX_BYTES)
    if not raw:
        return None, True
    # 按魔数判断是否 gzip：epg.pw 为 .gz，112114 为明文 XML
    return raw, raw[:2] == b'\x1f\x8b'


_PROG_CH_BYTES_RE = re.compile(rb'<programme\s+channel="([^"]+)"')


def _iter_epg_blocks(raw, is_gz, open_tag, close_tag):
    """按 XML 块产出 bytes 片段：大块缓冲 + bytes.find，避免逐行 Python 开销。"""
    try:
        stream = gzip.GzipFile(fileobj=io.BytesIO(raw)) if is_gz else io.BytesIO(raw)
    except Exception:
        return
    buf = b''
    eof = False
    try:
        with stream:
            while True:
                if not eof:
                    chunk = stream.read(1 << 18)
                    if chunk:
                        buf += chunk
                    else:
                        eof = True
                pos = 0
                while True:
                    i = buf.find(open_tag, pos)
                    if i < 0:
                        # 不再有起始标签：只保留可能被块边界截断的标签前缀
                        keep = len(open_tag) - 1
                        buf = buf[-keep:] if len(buf) > keep else buf
                        break
                    j = buf.find(close_tag, i)
                    if j < 0:
                        buf = buf[i:]
                        break
                    j += len(close_tag)
                    yield buf[i:j]
                    pos = j
                if eof:
                    return
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _epg_channel_index(raw, is_gz, prefix):
    """只扫描 <channel> 块，返回 (id->display names, id->重写后的频道块)。"""
    idx = {}
    blocks = {}
    for block_b in _iter_epg_blocks(raw, is_gz, b'<channel ', b'</channel>'):
        block = block_b.decode('utf-8', 'replace')
        cid, names = _epg_channel_block(block)
        if cid:
            idx[cid] = names
            blocks[cid] = block.replace('id="%s"' % cid, 'id="%s%s"' % (prefix, cid), 1)
    return idx, blocks


def _epg_channel_block(block):
    m = re.search(r'<channel\s+id="([^"]+)"', block)
    if not m:
        return None, []
    names = []
    for d in re.findall(r'<display-name[^>]*>(.*?)</display-name>', block, re.S)[:4]:
        name = re.sub(r'<[^>]+>', '', d).strip()
        if name:
            names.append(name)
    return m.group(1), names


def _epg_entries(idx):
    entries = collections.defaultdict(list)
    for cid, names in idx.items():
        for display in names:
            for loose in (False, True):
                key = _norm_key(display, loose)
                if not key or (loose and len(key) < 3):
                    continue
                entries[key].append((0, '', cid, display, 'exact' if not loose else 'loose'))
            alias_key = _norm_key(display, True, True)
            if alias_key and len(alias_key) >= 3 and alias_key != _norm_key(display, True):
                entries[alias_key].append((0, '', cid, display, 'alias'))
    return entries


def _epg_fuzzy_buckets(entries):
    """按首字符分桶，把模糊匹配从全表扫描降到同首字候选。"""
    buckets = collections.defaultdict(list)
    for key in entries:
        if key:
            buckets[key[0]].append(key)
    return buckets


def _digits_of(text):
    return re.findall(r'\d+', text or '')


def _brand_same(left, right):
    """模糊匹配用：要求品牌前缀完全一致，避免 STAR/Starz、Earth/EarthX 这类误配。"""
    a, b = _brand(left), _brand(right)
    return bool(a) and a == b


def _epg_key(name):
    """EPG 映射缓存键：宽松归一化，过短（tv/channel 被去掉后只剩 1~2 字符）时回退精确键，避免撞车。"""
    key = _norm_key(name, True)
    if len(key) < 3:
        key = _norm_key(name, False) or (name or '')
    return key


def _brand_compat(name, display):
    """宽松归一化命中后的品牌校验：英文名去噪后品牌词须一致，避免 CTV News/TVC News 这类撞键。"""
    a_key = _norm_key(name, False)
    b_key = _norm_key(display, False)
    if re.search(r'[\u4e00-\u9fff]', a_key) or re.search(r'[\u4e00-\u9fff]', b_key):
        return True
    return _brand_ok(a_key, b_key)


def _epg_match(name, entries, buckets=None, allow_fuzzy=True):
    cand = []
    for loose, alias in ((False, False), (True, False), (True, True)):
        key = _norm_key(name, loose, alias)
        if not key:
            continue
        # 宽松归一化会去掉 tv/channel 等词，短名容易撞车（如 TV 5 与 Channel 5 都归一为 5）
        if loose and len(key) < 3:
            continue
        vals = entries.get(key)
        if not vals:
            continue
        if loose:
            vals = [v for v in vals if _brand_compat(name, v[3])]
        if vals:
            cand = list(vals)
            break
    if not cand and allow_fuzzy:
        key = _norm_key(name, True)
        best, score = [], 0.0
        if len(key) >= 4:
            pool = buckets.get(key[0], ()) if buckets is not None else entries.keys()
            key_digits = _digits_of(key)
            for entry_key in pool:
                if entry_key == key:
                    # 同名键已在宽松匹配阶段做过品牌校验，不再经模糊匹配绕过
                    continue
                if abs(len(entry_key) - len(key)) > 4:
                    continue
                if not _brand_same(key, entry_key):
                    continue
                # 数字不同（如 CANAL 3 / CANAL 32、SCTV15 / SCTV1）不视为同一频道
                if key_digits != _digits_of(entry_key):
                    continue
                ratio = difflib.SequenceMatcher(None, key, entry_key).ratio()
                if ratio > score:
                    best, score = entries[entry_key], ratio
            if best and score >= 0.82:
                cand = best
    if not cand:
        return None
    kind_prio = {'exact': 0, 'alias': 1, 'loose': 2, 'fuzzy': 3}
    pick = sorted(cand, key=lambda x: (x[0], kind_prio.get(x[4], 9)))[0]
    return pick[2], pick[3]


def _epg_time_in_window(start, stop):
    try:
        tz = datetime.timezone(datetime.timedelta(hours=8))
        st = datetime.datetime.strptime(start[:14], '%Y%m%d%H%M%S').replace(tzinfo=tz).timestamp()
        et = datetime.datetime.strptime(stop[:14], '%Y%m%d%H%M%S').replace(tzinfo=tz).timestamp()
        now = time.time()
        return et >= now - EPG_WINDOW_PAST and st <= now + EPG_WINDOW_FUTURE
    except (ValueError, TypeError):
        return True


def _epg_match_source(pending, idx, entries, src, prefix, assigned, index):
    """把尚未匹配的频道匹配到当前 EPG 源，返回 (used_ids, changed)。"""
    global _epg_map
    used = set()
    changed = False
    buckets = _epg_fuzzy_buckets(entries)
    fuzzy_regions = EPG_FUZZY_REGIONS.get(src)
    for item in pending:
        ch, key = item[0], item[1]
        group = item[2] if len(item) > 2 else ''
        slug = ch['slug']
        if slug in assigned:
            continue
        # 源与频道地区不兼容时整源跳过（如土耳其 STAR 不应匹配加拿大同名台）
        if fuzzy_regions is not None and group and group not in fuzzy_regions:
            continue
        cached = _epg_map.get(key) if key else None
        pick = None
        if isinstance(cached, dict) and cached.get('src') == src and cached.get('cid') in idx:
            pick = (cached['cid'], cached.get('name') or ch['name'])
        elif src == 'ccsh' and ch.get('epg') and ch['epg'] in idx:
            pick = (ch['epg'], ch['name'])
        else:
            matched = _epg_match(ch['name'], entries, buckets, True)
            if matched:
                pick = matched
        if not pick:
            continue
        cid, display = pick
        epg_id = prefix + cid
        assigned[slug] = (src, cid)
        used.add(cid)
        ch['epg'] = epg_id
        entry = index.get(slug)
        if entry:
            index[slug] = (
                entry[0], entry[1], entry[2], entry[3], epg_id, entry[5],
                entry[6] if len(entry) > 6 else [entry[2]],
            )
        if key and _epg_map.get(key) != {'src': src, 'cid': cid, 'name': display}:
            _epg_map[key] = {'src': src, 'cid': cid, 'name': display}
            changed = True
    return used, changed


def _epg_keep_programme(block, used, prefix, out):
    m = re.search(r'<programme\s+channel="([^"]+)"', block)
    if not m or m.group(1) not in used:
        return
    sm = re.search(r'\bstart="([^"]+)"', block)
    em = re.search(r'\bstop="([^"]+)"', block)
    if sm and em and not _epg_time_in_window(sm.group(1), em.group(1)):
        return
    cid = m.group(1)
    out.append(block.replace('channel="%s"' % cid, 'channel="%s%s"' % (prefix, cid), 1))


def _epg_build():
    """按优先级逐源流式处理 EPG：边读边匹配裁剪，单源内存与文件大小无关。"""
    global _catalog, _slug_index, _epg_by_slug, _epg_icons, _epg_map
    if not _catalog:
        catalog()
    if _epg_map is None:
        _epg_map = _load_json_map('hsj-epg-map.json')
    with _lock:
        groups = [{'name': g['name'], 'channels': list(g['channels'])} for g in _catalog]
        index = dict(_slug_index)
    pending = [(ch, _epg_key(ch['name']), g['name']) for g in groups for ch in g['channels']]
    assigned = {}
    icons = {}
    changed = False
    out = ['<?xml version="1.0" encoding="UTF-8"?>', '<tv generator-info-name="ysp-hsj-merged">']

    for src, url, _prio in EPG_SOURCES:
        raw, is_gz = _epg_source_raw(src, url)
        if raw is None:
            continue
        prefix = EPG_PREFIX.get(src, '')
        # 第一遍只扫 <channel> 块（不解码节目行），保证晚于节目块出现的频道也能拿到
        idx, chan_blocks = _epg_channel_index(raw, is_gz, prefix)
        if not idx:
            del raw, idx, chan_blocks
            continue
        entries = _epg_entries(idx)
        used, flag = _epg_match_source(pending, idx, entries, src, prefix, assigned, index)
        changed = changed or flag
        if used:
            for cid in used:
                block = chan_blocks.get(cid)
                if block:
                    out.append(block)
                    im = re.search(r'<icon\s+src="([^"]+)"', block)
                    if im and im.group(1):
                        icons[prefix + cid] = im.group(1)
            # 第二遍只解码命中频道的节目块；其余块在字节层直接跳过
            used_b = {cid.encode('utf-8') for cid in used}
            for block_b in _iter_epg_blocks(raw, is_gz, b'<programme ', b'</programme>'):
                m = _PROG_CH_BYTES_RE.match(block_b)
                if not m or m.group(1) not in used_b:
                    continue
                _epg_keep_programme(block_b.decode('utf-8', 'replace'), used, prefix, out)
        del raw, idx, chan_blocks, entries, used

    if not assigned:
        raise HsjError('no EPG source available')
    if changed:
        _save_json_map('hsj-epg-map.json', _epg_map)
    by_slug = {slug: EPG_PREFIX.get(src, '') + cid for slug, (src, cid) in assigned.items()}
    _save_json_map('hsj-epg-state.json', {'by_slug': by_slug, 'icons': icons})
    with _lock:
        _catalog = groups
        _slug_index = index
        _epg_by_slug = by_slug
        _epg_icons = icons
    out.append('</tv>')
    return '\n'.join(out).encode('utf-8')


def _epg_save_disk(data):
    path = _epg_disk_path()
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + '.tmp'
        with open(tmp, 'wb') as stream:
            stream.write(data)
        os.replace(tmp, path)
    except OSError:
        pass


def _epg_refresh():
    """拉取最新节目单并写入内存/磁盘缓存；失败时保留旧缓存并延后重试。"""
    global _epg_mem, _epg_refreshing
    with _epg_fetch_lock:
        try:
            with _lock:
                cached = _epg_mem
            if cached and time.time() - cached[1] < EPG_TTL:
                return cached[0]
            data = None
            try:
                data = _epg_build()
            except HsjError:
                data = None
            if data:
                now = time.time()
                with _lock:
                    _epg_mem = (data, now)
                _epg_save_disk(data)
                return data
            with _lock:
                if _epg_mem is not None:
                    _epg_mem = (_epg_mem[0], time.time() - EPG_TTL + EPG_RETRY_COOLDOWN)
                    return _epg_mem[0]
            return None
        finally:
            with _lock:
                _epg_refreshing = False


def epg_xml():
    """返回合并节目单 XML；优先内存/磁盘缓存，过期后台刷新，失败回退旧缓存。"""
    global _epg_mem, _epg_refreshing
    now = time.time()
    with _lock:
        cached = _epg_mem
        need_refresh = cached is None or now - cached[1] >= EPG_TTL
    if cached is None:
        path = _epg_disk_path()
        if path and os.path.isfile(path):
            try:
                with open(path, 'rb') as stream:
                    data = stream.read(EPG_MAX_BYTES + 1)
                if _epg_valid(data):
                    with _lock:
                        _epg_mem = (data, 0.0)
                    cached = _epg_mem
                    need_refresh = True
            except OSError:
                pass
    if cached is not None:
        if need_refresh:
            with _lock:
                if not _epg_refreshing:
                    _epg_refreshing = True
                    threading.Thread(target=_epg_refresh, daemon=True, name='hsj-epg').start()
        return cached[0]
    with _lock:
        _epg_refreshing = True
    data = _epg_refresh()
    if data:
        return data
    with _lock:
        return _epg_mem[0] if _epg_mem else None


def warm():
    """启动预热：拉取清单与节目单（失败静默，不影响启动）。"""
    try:
        catalog()
    except Exception:
        pass
    try:
        epg_xml()
    except Exception:
        pass


def status():
    url, _ = _config()
    now = time.time()
    with _lock:
        dead_now = sum(1 for v in _dead.values() if v > now)
        groups = len(_catalog)
        channels = sum(len(g['channels']) for g in _catalog)
        overseas_channels = sum(
            len(g['channels']) for g in _catalog if is_overseas_group(g['name'])
        )
        logo_matched = sum(1 for g in _catalog for ch in g['channels'] if _has_real_logo(ch, g['name']))
        epg_matched = sum(1 for g in _catalog for ch in g['channels'] if ch.get('epg'))
        relay_urls = len(_relay_urls)
        return {
            'provider': 'huashijie',
            'enabled': bool(url),
            'groups': groups,
            'channels': channels,
            'overseas_channels': overseas_channels,
            'dead_hidden': dead_now,
            'filtered_groups': _filtered_stats.get('groups', 0),
            'filtered_channels': _filtered_stats.get('channels', 0),
            'cached_play_urls': len(_play_cache),
            'logo_matched': logo_matched,
            'epg_matched': epg_matched,
            'epg_cached': _epg_mem is not None,
            'relay_mode': _relay_mode(),
            'relay_proxy': bool(_proxy_url()),
            'relay_urls': relay_urls,
            'last_error': _last_error,
        }
