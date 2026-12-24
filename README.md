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

> 实机截图：订阅加载后共 **734 个频道**，顶部「超高清」分组可直接筛选 4K/8K 频道，画面左下角为画中画播放。

一个订阅地址，央视、卫视、海外与超高清频道全部收录；把这台网关部署在路由器或 NAS 上，电视、手机、盒子打开即可看。

## 核心特性

- **快速换台**：优化频道请求与切换流程，减少等待时间；线路异常时自动切换备用线路。
- **高码率与 4K**：支持高码率线路及 4K/8K 频道，在快速启动与清晰画质之间取得平衡。
- **超高清与组播分组**：内置「超高清」分组（央视 3 路 + 卫视 15 路 4K）与「智能组播」分组（自动识别本地运营商的最佳直连线路），详见 [频道与分组说明](docs/频道与分组.md)。
- **7 天回看与节目单**：订阅自带回看标签与 EPG 地址，并内置本地官方节目单 `/epg.xml` 兜底。
- **按需拉流与并发控制**：根据播放需求获取直播流，对高码率线路做并发管理，更合理利用上游资源。
- **TS 缓存**：提供直播数据缓存能力，辅助改善播放连续性。
- **统一 M3U 订阅**：一个地址获取全频道列表，兼容常见直播播放器。
- **运行状态与诊断**：提供健康检查、频道状态及运行诊断信息，方便排查问题。
- **Docker 部署**：支持 Docker 及 host 网络模式，可部署于 OpenWrt 和常见 Linux 设备。

## 项目热度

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
| 超高清分组订阅（18 路 / 22 条线路） | `http://设备IP:8767/all.m3u?group=超高清` |
| 组播分组订阅（央视 + 卫视直连） | `http://设备IP:8767/mc.m3u` |
| 官方本地节目单（XMLTV） | `http://设备IP:8767/epg.xml` |
| 海外扩展订阅（需华视界 token） | `http://设备IP:8767/overseas.m3u` |
| 健康检查 | `http://设备IP:8767/health` |
| 运行诊断 | `http://设备IP:8767/diag` |

将地址中的“设备IP”替换为运行 ysp-live 的设备局域网 IP。

## 常用环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `YSP_HSJ_TOKEN` | 空 | 华视界海外扩展 token，留空则关闭 |
| `YSP_JCE_PROXY_TS` | `1` | 卫视 JCE 时移流分片走网关中转（`0` 关闭） |
| `YSP_PLAYLIST_SWR_AGE` | `12` | 播放列表缓存复用秒数，一般无需调整 |
| `YSP_EPG_ENABLED` | `1` | 官方本地节目单开关（`0` 关闭） |
| `YSP_MC_ENABLED` | `1` | 智能组播分组开关（`0` 关闭） |
| `YSP_MC_REGION` | 空 | 手动指定组播地区与运营商（如 `河北联通`） |

完整变量说明见 [环境变量](docs/环境变量.md)。

## 常见问题

<details>
<summary>部署后订阅打不开或没有频道？</summary>

先访问 `/health` 确认服务就绪。若启用了华视界海外扩展，首次启动或重启后海外清单需 20~40 秒后台拉取，这期间 `/overseas.m3u` 可能只有文件头，稍等后重新加载订阅即可。全频道订阅 `/all.m3u` 的央视/卫视/超高清分组不受此影响。

</details>

<details>
<summary>为什么有的频道换台要等几秒？</summary>

海外频道打开时会逐条验证备用线路，首次启播通常多等 1~3 秒；主线路失效时网关最多筛选约 12 秒后切到可用线路，期间请耐心等待、不要频繁换台。被确认无信号的频道会临时隐藏 30 分钟。国内央视/卫视一般秒开，卫视分片已走网关中转以保证稳定性。

</details>

<details>
<summary>4K/8K 频道在哪里？</summary>

订阅末尾的「超高清」分组，包含 CCTV-4K、CCTV-16 4K、CCTV-8K 及多路卫视 4K；也可用 `/all.m3u?group=超高清` 单独获取。详见 [频道与分组说明](docs/频道与分组.md)。

</details>

更多问题见 [FAQ](docs/FAQ.md)。

## 更多文档

- [华视界扩展线路（可选）](docs/华视界扩展线路.md)
- [频道与分组说明（超高清 / 智能组播）](docs/频道与分组.md)
- [完整环境变量](docs/环境变量.md)
- [常见问题（FAQ）](docs/FAQ.md)

## 更多内容请关注

- **大亨分享**：[项目主页 / 社区](https://tmxk.pp.ua)
- **Telegram 频道**：[TMXKの分享](https://t.me/tmxktg)
- **项目源码**：[GitHub - tmxk2020/ysp-live](https://github.com/tmxk2020/ysp-live)

## 免责声明

本项目仅供技术学习、个人研究及合法合规的技术交流使用。项目提供的是直播网关与播放管理功能，**不生产、不长久存储、不分发第三方直播内容**，也不保证任何第三方直播内容的合法性、准确性、持续可用性或完整性。本项目不在服务器端保存节目内容、不自建内容库、不提供点播分发；运行中仅对直播分片作短暂的内存缓存以维持播放连续性，缓存随服务重启即失效，不构成对内容的存储或再分发。用户应自行确认所使用的直播信号及内容来源具有合法授权，并遵守所在地法律法规及相关平台服务条款。因用户自行配置、传播、使用本项目或第三方内容而产生的任何责任与风险，由用户自行承担。项目按现状提供，作者不对服务中断、线路变化、播放效果或数据损失作出保证。
