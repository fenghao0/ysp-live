"""直播线路 provider 注册表。

新增一条外部线路只需要在这里加一个模块并实现 resolve(channel_id) -> m3u8 地址。
当前已接入：
  huashijie  华视界 token 清单（港澳台/海外/体育/电影等 19 个分组），标准明文 HLS
  zgst4k     超高清频道（14 路卫视 4K），本地刷新地址 + 网关中转
  gehuaws    卫视歌华备用线路（中国视听卫视源），网关内分片中转
  multicast  组播分组（公开组播转 HTTP 清单，按本机运营商/省份自动选源，直连输出）
"""
from . import huashijie
from . import zgst4k
from . import gehuaws
from . import multicast

REGISTRY = {
    'huashijie': huashijie,
    'zgst4k': zgst4k,
    'gehuaws': gehuaws,
    'multicast': multicast,
}

__all__ = ['REGISTRY', 'huashijie', 'zgst4k', 'gehuaws', 'multicast']

