# ysp-live｜轻量级电视直播网关

[![GitHub Stars](https://img.shields.io/github/stars/tmxk2020/ysp-live?style=for-the-badge&logo=github&label=STARS)](https://github.com/tmxk2020/ysp-live/stargazers)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue?style=for-the-badge)](LICENSE)
[![Docker](https://img.shields.io/badge/docker-ready-2496ED?style=for-the-badge&logo=docker&logoColor=white)](https://github.com/tmxk2020/ysp-live)
[![Platform](https://img.shields.io/badge/platform-OpenWrt%20%7C%20Linux-orange?style=for-the-badge)](https://github.com/tmxk2020/ysp-live)
[![Telegram](https://img.shields.io/badge/Telegram-TMXK%E3%81%AE%E5%88%86%E4%BA%AB-2AABEE?style=for-the-badge&logo=telegram&logoColor=white)](https://t.me/tmxktg)

> 为电视、手机及 IPTV 播放器打造的统一直播入口。整合多线路资源，兼顾**启动速度、播放稳定性与画面清晰度**，让直播管理更简单。

ysp-live 是一款基于 Docker 运行的轻量级直播网关，提供统一 M3U 订阅、线路调度、按需拉流和运行诊断等能力，适用于 OpenWrt 及常见 Linux 设备。

## 效果预览

![ysp-live 在 APTv 中的实际播放效果：734 个频道、超高清分组与画中画播放](docs/preview-aptv.png)

> 实机截图：订阅加载后共 **734 个频道**，顶部「超高清」分组可直接筛选 CCTV-4K / 8K、北京卫视4K、辽宁卫视4K、江苏卫视4K、浙江卫视4K 等 4K/8K 频道；画面左下角为画中画窗口，正在播放东方卫视《寻秦记》。频道切换流畅、台标清晰，支持在精选页直接预览多个频道。

一个订阅地址，央视、卫视、海外与超高清频道全部收录；把这台网关部署在路由器或 NAS 上，电视、手机、盒子打开即可看。

## 核心特性

### 流畅播放体验
- **快速换台**：优化频道请求与切换流程，减少等待时间。
- **多线路切换**：线路异常时自动切换备用线路，提升频道可用性。
- **高码率与 4K**：支持高码率线路及 4K/8K 频道，在快速启动与清晰画质之间取得平衡。
- **7 天回看**：订阅自带回看标签，兼容的播放器可直接回看近 7 天节目。
- **节目单**：订阅内置 EPG 节目单地址，播放器可直接显示节目指南。
- **央视与卫视**：覆盖央视、各大卫视等多个直播频道。
- **超高清频道**：新增「超高清」分组，包含央视 3 路（CCTV-4K、CCTV-16 4K、CCTV-8K）与 13 路卫视 4K（含河北卫视4K 试播源），位于「卫视」分组之后，原有央视/卫视分组保持不变。
- **智能组播分组**：自动识别本机省份与运营商，从公开组播转 HTTP 清单中为央视、卫视筛选本地最佳直连线路，位于「超高清」分组之后（独立订阅 `/mc.m3u`）。

### 灵活的资源调度
- **按需拉流**：根据实际播放需求获取直播流，减少不必要的上游连接。
- **并发控制**：对高码率线路进行并发管理，更合理地利用上游资源。
- **TS 缓存**：提供直播数据缓存能力，辅助改善播放连续性。

### 简单部署与管理
- **统一 M3U 订阅**：一个地址获取全频道列表，兼容常见直播播放器。
- **运行状态与诊断**：提供健康检查、频道状态及运行诊断信息，方便排查问题。
- **Docker 部署**：支持 Docker 环境及 host 网络模式，可部署于 OpenWrt 和常见 Linux 设备。

## 项目热度

通过 Star History 查看项目在 GitHub 上的 Star 增长趋势：

[![Star History Chart](https://api.star-history.com/svg?repos=tmxk2020/ysp-live&type=Date)](https://star-history.com/#tmxk2020/ysp-live&Date)

**如果您觉得项目对您有帮助，请给一个 Star 🌟，这是对我最大的鼓励！**

## 一键部署

在终端（SSH）中运行以下命令，即可通过 Docker 一键安装或更新到 GitHub 最新版本。

国内网络推荐（jsDelivr CDN，通常比 GitHub 直连更快）：

```sh
sh -c "$(wget -O- https://cdn.jsdelivr.net/gh/tmxk2020/ysp-live@main/install.sh)"
```

GitHub 直连：

```sh
sh -c "$(wget -O- https://raw.githubusercontent.com/tmxk2020/ysp-live/main/install.sh)"
```

> 安装脚本已针对国内网络做下载加速与自动切换；若脚本拉取失败，可改用上面的另一条命令，或手动 `git clone` 后执行 `docker compose up -d --build`。

## 访问入口

| 功能 | 地址 |
|---|---|
| 全频道 M3U 订阅 | `http://设备IP:8767/all.m3u` |
| 超高清分组订阅（16 路 / 20 条线路） | `http://设备IP:8767/all.m3u?group=超高清` |
| 组播分组订阅（央视 + 卫视直连） | `http://设备IP:8767/mc.m3u` |
| 官方本地节目单（XMLTV） | `http://设备IP:8767/epg.xml` |
| 海外扩展订阅（需华视界 token） | `http://设备IP:8767/overseas.m3u` |
| 健康检查 | `http://设备IP:8767/health` |
| 运行诊断 | `http://设备IP:8767/diag` |

将地址中的“设备IP”替换为运行 ysp-live 的设备局域网 IP。

## 常见问题（FAQ）

<details>
<summary>支持哪些播放器？</summary>

兼容标准 M3U 订阅的播放器均可使用，例如 APTv、VLC、PotPlayer、Kodi、Tivimate 以及各类电视盒子/手机直播 App。带 EPG 与回看标签的播放器可直接显示节目指南和 7 天回看。

更多播放器选择与使用技巧，可参考：[全平台 IPTV 播放器推荐](https://tmxk.pp.ua/d/118-quan-wang-shou-fa-openwrtdocker-ji-su-bu-shu-chang-kan-2026shi-jie-bei-104-chang-4k-ji-qing-zhi-bo/2)。

</details>

<details>
<summary>部署后订阅打不开或没有频道？</summary>

先访问 `/health` 确认服务就绪。若启用了华视界海外扩展，首次启动或重启后海外清单需 20~40 秒后台拉取，这期间 `/overseas.m3u` 可能只有文件头，稍等后重新加载订阅即可。全频道订阅 `/all.m3u` 的央视/卫视/超高清分组不受此影响。

</details>

<details>
<summary>为什么有的频道换台要等几秒？</summary>

海外频道打开时会逐条验证备用线路，首次启播通常多等 1~3 秒；主线路失效时网关最多筛选约 12 秒后切到可用线路，期间请耐心等待、不要频繁换台。被确认无信号的频道会临时隐藏 30 分钟。国内央视/卫视一般秒开，卫视分片已走网关中转以保证稳定性。

</details>

<details>
<summary>可以部署在哪些设备上？</summary>

任何可运行 Docker 且网络可达的设备都支持，包括 OpenWrt/ImmortalWrt 路由器、NAS、迷你主机、Ubuntu/Debian 等 Linux 设备。推荐使用 host 网络模式，一键脚本会自动完成安装与更新。

</details>

<details>
<summary>4K/8K 频道在哪里？</summary>

订阅末尾的「超高清」分组，包含 CCTV-4K、CCTV-16 4K、CCTV-8K 及多路卫视 4K；也可用 `/all.m3u?group=超高清` 单独获取。部分卫视 4K 提供双线路，同频道名连续列出，支持的播放器会自动归组并在主线路异常时切换。

</details>

<details>
<summary>海外频道需要额外配置吗？</summary>

海外频道为可选扩展，需先获取华视界 token 并通过环境变量启用，详见下方「华视界扩展线路」。央视、卫视与超高清频道无需任何配置，默认即可观看。海外频道能否正常播放取决于你的网络环境。

</details>

<details>
<summary>频道数量为什么会变化？</summary>

频道台标、节目单与数量以实际匹配和上游清单为准，会随上游资源实时浮动；这是正常现象，不代表服务异常。

</details>

## 更多内容请关注

- **大亨分享**：[项目主页 / 社区](https://tmxk.pp.ua)
- **Telegram 频道**：[TMXKの分享](https://t.me/tmxktg)
- **项目源码**：[GitHub - tmxk2020/ysp-live](https://github.com/tmxk2020/ysp-live)

## 华视界扩展线路（可选）

默认不启用，原有 64 路央视频/卫视逻辑保持不变；配置 `YSP_HSJ_TOKEN` 后，`/all.m3u` 末尾会额外追加华视界分组频道，海外分组另有独立订阅 `/overseas.m3u`。海外分组与国内频道互不影响，换台互不干扰。

### 获取 token

华视界 token 可通过以下任一方式获取：

1. **Telegram 机器人**：点击 [@DAHENGTMXK_BOT](https://t.me/DAHENGTMXK_BOT)，发送 `token` 即可获取。
2. **B站抽奖**：前往 [https://www.bilibili.com/toy/tmxktree/index.html](https://www.bilibili.com/toy/tmxktree/index.html) 抽奖获取。

> 拿到 token 后填入下方 `YSP_HSJ_TOKEN` 即可启用，token 属于个人凭据，请勿提交到仓库或公开分享。

### 启用方式

```sh
YSP_HSJ_TOKEN=你的token sh -c "$(wget -O- https://cdn.jsdelivr.net/gh/tmxk2020/ysp-live@main/install.sh)"
```

或在 `docker-compose.yml` 同目录新建 `.env`：

```
YSP_HSJ_TOKEN=你的token
```

> **首次启用或重启后请稍等**：海外频道清单在后台拉取，通常需要约 20~40 秒（一般 30 秒左右）。这段时间内 `/overseas.m3u` 可能只有文件头、暂时没有频道；稍等后重新加载订阅即可。

### 订阅参数

| 参数 | 说明 |
|---|---|
| `/all.m3u` | 原有 64 路 + 华视界分组（默认） |
| `/all.m3u?hsj=0` | 只输出原有 64 路 |
| `/all.m3u?lines=main` | 只输出原有 64 路 |
| `/all.m3u?group=體育` | 只保留分组名包含该关键字的频道 |
| `/overseas.m3u` | 只输出华视界海外分组频道 |

> **海外频道启播等待**：海外频道打开时需要逐条验证备用线路，首次启播通常比国内频道多等 1~3 秒；若主线路失效，网关最多筛选约 12 秒后自动切到可用线路，请耐心等待，不要频繁换台。被确认无信号的频道会临时隐藏 30 分钟。

### 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `YSP_HSJ_TOKEN` | 空 | 华视界清单 token，留空则关闭 |
| `YSP_HSJ_URL` | 内置地址 | 清单地址（`?token=` 形式），填了则优先于 `YSP_HSJ_TOKEN` |
| `YSP_HSJ_GROUPS` | 空 | 分组白名单，逗号分隔，例如 `港澳頻道,台灣頻道` |
| `YSP_HSJ_BLOCK` | 空 | 追加屏蔽的频道关键词，逗号分隔 |
| `YSP_HSJ_DEAD_TTL` | 1800 | 无信号频道隐藏秒数 |
| `YSP_HSJ_POOL` | `1` | 海外线路解析的 keep-alive 连接池：`1` 开启（同一域名复用连接、启播更快）；`0` 关闭并回退到旧行为 |
| `YSP_JCE_PROXY_TS` | `1` | 卫视 JCE 时移流分片走网关中转：`1` 开启（可补签/重试/缓存，减少卡顿）；`0` 关闭并回退到播放器直连 |
| `YSP_PLAYLIST_SWR_AGE` | `12` | 播放列表缓存复用秒数：播放器先拿旧列表、后台异步换新的（避免卡在 JCE 限流闸门造成"播几十秒转圈几秒"）；最小 5 秒，一般无需调整 |
| `YSP_HSJ_RELAY` | `overseas` | 海外分组是否经网关中转：`overseas` 海外中转、国内直连；`all` 全部中转；`0` 全部直连 |
| `YSP_HSJ_PROXY` | 空 | 海外分组中转时使用的 HTTP 代理，例如 `http://192.168.1.2:7890`；国内线路始终直连 |
| `YSP_EPG_ENABLED` | `1` | 官方本地节目单：`1` 开启（后台慢速生成 `/epg.xml` 并追加到订阅 `url-tvg` 末尾）；`0` 关闭 |
| `YSP_EPG_REFRESH_SEC` | `10800` | 官方本地节目单后台刷新间隔（秒），默认 3 小时 |

### 可观看内容

启用后按地区分为 11 个分组、约 650 路频道（数量随上游清单实时变化）：

- **港澳台**：香港、澳门、台湾
- **海外**：美国、英国、日本、韩国、东南亚、欧洲、拉美
- **其他**：综合（不属于上述地区的国际频道）

央视、卫视等国内频道不进入海外目录，原有 `/all.m3u` 国内频道不受影响。频道台标与节目单以实际匹配为准。

> 海外频道能否正常播放取决于你的网络环境。

## 超高清频道（4K/8K）

「超高清」分组紧跟「卫视」分组之后，只收录 4K/8K 及以上频道，原有「央视」「卫视」分类及全部 64 路频道保持不变。

- **央视 3 路**：CCTV-4K 超高清、CCTV-16 4K、CCTV-8K 超高清
- **卫视 15 路**：北京卫视4K、天津卫视4K、辽宁卫视4K、东方卫视4K、江苏卫视4K、浙江卫视4K、江西卫视4K、山东卫视4K、湖南卫视4K、广东卫视4K、重庆卫视4K、四川卫视4K、贵州卫视4K、深圳卫视4K、河北卫视4K

说明：

- 卫视 4K 地址自动获取并定时刷新，无需手动配置；河北卫视4K 目前为试播画面。
- **同频道多线路**：浙江、江苏、贵州、深圳各提供 2 条 4K 线路。订阅中同一频道以相同频道名连续列出，不添加「线路2」等后缀，方便支持同频道多线路的播放器自动归组；主线路异常时自动切换备用线路。
- **4K 台标**：卫视 4K 使用各自透明底 4K 台标（`/logos/<频道>4k.png`），央视 3 路沿用原有 4K/8K 台标。
- 订阅方式：`/all.m3u` 末尾自动追加「超高清」分组；`/all.m3u?group=超高清` 可单独获取该分组（共 22 条：18 路频道 + 4 条同频道线路）；`/all.m3u?k4=1` 仍只输出原有 3 路 4K/8K 频道。
- 超高清频道节目单标识（`tvg-id`）与对应高清频道一致。

## 智能组播分组

「组播」分组紧跟「超高清」分组之后（20261224 新增），仅收录央视与卫视共 52 路（无组播源的频道自动跳过），每个频道只输出一条最佳直连地址，复用原有台标与节目单标识，不带 7 天回看。

- **自动识别本地网络**：根据本机国内 IP 归属识别省份与运营商并自动缓存，按「同运营商+同省 → 同运营商最近省份 → 同省其他运营商 → 物理最近省份」顺序筛选线路；默认优先同运营商，后台会轻量测速（拉 1.5 秒估算码率与首包延迟，结果缓存 6 小时），仅当同运营商源码率低于 4Mbps 且同省其他运营商源码率≥其 1.5 倍、首包延迟≤1.5 秒时才跨运营商替换，兼顾稳定与画质。
- **自动刷新**：组播清单每 30 分钟后台刷新一次；识别失败或清单不可用时暂不显示该分组。
- **订阅方式**：随 `/all.m3u` 在「超高清」之后输出；也可用 `/all.m3u?group=组播` 或独立订阅 `/mc.m3u` 只获取组播分组。
- **环境变量**：`YSP_MC_REGION` 可手动指定地区与运营商（如 `河北联通`）；`YSP_MC_ENABLED=0` 可关闭组播分组（默认开启）。

## 版本说明

### 20261224e

- **稳**：15006 期间不再反复撞 25312 / BK 403，重启不丢保护，备线健康不再被误伤。
- **快**：央视冷换台稳定直出 10M（省掉 8~10 秒 BK 等待），普通卫视 0.7~1.1 秒出歌华，15006 恢复后自动切回 JCE。
- **画质不误降**：河北不再因单次抖动掉到 BK 糊流；JCE 恢复后除河北（歌华主线路）外卫视自动回 JCE 1080p。
- **附加价值**：官方节目单本地兜底（`/epg.xml`，由官方节目单接口后台慢速生成并追加到订阅 `url-tvg` 末尾），公共 EPG 挂了也不空节目单。

## 免责声明

本项目仅供技术学习、个人研究及合法合规的技术交流使用。项目提供的是直播网关与播放管理功能，**不生产、不长久存储、不分发第三方直播内容**，也不保证任何第三方直播内容的合法性、准确性、持续可用性或完整性。本项目不在服务器端保存节目内容、不自建内容库、不提供点播分发；运行中仅对直播分片作短暂的内存缓存以维持播放连续性，缓存随服务重启即失效，不构成对内容的存储或再分发。用户应自行确认所使用的直播信号及内容来源具有合法授权，并遵守所在地法律法规及相关平台服务条款。因用户自行配置、传播、使用本项目或第三方内容而产生的任何责任与风险，由用户自行承担。项目按现状提供，作者不对服务中断、线路变化、播放效果或数据损失作出保证。

