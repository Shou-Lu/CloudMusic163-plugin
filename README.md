<div align="center">

# 🎧 网易云音乐点歌增强版

**astrbot_cloudmusic163_plugin**

把想听的歌，交给一只会叼歌的猫娘喵~

<p>基于 <a href="https://github.com/AstrBotDevs/AstrBot">AstrBot</a> 的网易云音乐点歌 / 歌单下载插件</p>

<p>
  <img alt="AstrBot" src="https://img.shields.io/badge/AstrBot-Plugin-ff69b4?style=flat-square">
  <img alt="Python" src="https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white">
  <img alt="License" src="https://img.shields.io/badge/License-AGPL--3.0-blue?style=flat-square">
</p>

<p>
  点歌 · 歌单下载 · 多音质 · 歌词内嵌 · 后台自动匹配 API · 一键 git 部署后端
</p>

</div>

---

## ✨ 亮点

在经典点歌插件的交互之上，新增两项「省心」能力：

| 🛰️ **后台自动匹配 API**（新增） | 🚀 **一键 git 部署后端**（新增） |
|:---:|:---:|
| 内置多源候选（本机端口 + 自定义 + 公共镜像）<br>启动与请求失败时自动探活、择优、**故障自动切换** | `/163git` 自动 `git clone`（含 gh-proxy 加速镜像）<br>`npm install` + 拉起 NeteaseCloudMusicApi 服务 |

| 🎵 **点歌** | 🎚️ **多音质** | 🖼️ **信息卡** |
|:---:|:---:|:---:|
| `/点歌` / `/163music`<br>搜歌曲或歌手，列表选歌、翻页 | 超清母带、杜比、无损、Hi-Res<br>按账号 VIP 自动降级 | 封面 + 歌名 + 歌手<br>专辑 + 时长 + 音质 |
| 📁 **文件 + 语音** | 📝 **歌词内嵌** | 🧹 **自动收尾** |
| 音频文件 + WAV 语音<br>失败时补播放链接 | `/163下载` 写入原文 + 翻译歌词<br>保留封面与曲目标签 | 点歌 1:50、下载 100 秒<br>无操作自动清理中间消息 |
| 🛡️ **LLM 隔离** | 🔐 **扫码登录** | 🔗 **链接解析** |
| 插件交互全程阻断默认 LLM<br>不会误触发对话 | 管理员 `/login` 扫码<br>Cookie 自动保存 | 发 `music.163.com` / `163cn.tv`<br>链接自动识别并点歌 / 下载 |

---

## 📦 依赖与前提

| 依赖 | 说明 |
| --- | --- |
| **AstrBot** | `>=4.16, <5` |
| **网易云 API 服务** | [NeteaseCloudMusicApi](https://github.com/Binaryify/NeteaseCloudMusicApi) 或 [api-enhanced](https://github.com/neteasecloudmusicapienhanced/api-enhanced)，默认 `http://127.0.0.1:3000` |
| **Node.js** | 仅在使用 `/163git` 自动部署后端时需要（建议 18+）；纯调用已有 API 时不需要 |
| **git** | 仅在使用 `/163git` 自动部署后端时需要 |
| **ffmpeg** | 可选，用于点歌语音与歌词内嵌；`requirements.txt` 已含 `imageio-ffmpeg`，会自动安装 |

> ⚠️ 本插件不内置网易云 API 服务。你可以：**①** 用 `/163git` 让插件自动部署；**②** 自行部署；**③** 打开「公共镜像兜底」临时用公开实例（稳定性无保证）。

---

## 🚀 快速开始

### 1. 准备 API 服务（三选一）

**方式 A：让插件自动部署（新增，推荐）**

1. 在插件配置里打开「允许 /163git 自动部署后端」（`auto_deploy_backend`）。
2. 发送 `/163git`，插件会自动：探测端口 → `git clone`（优先 gh-proxy 加速镜像）→ `npm install` → 启动服务 → 健康检查 → 加入候选源。

> 部署目录：`data/plugin_data/astrbot_cloudmusic163_plugin/music_api_backend`
> 插件**只执行** `git clone` / `npm install` / `node`，**绝不**执行 `sudo`、**绝不**修改系统源、**绝不**调用 apt/docker。

**方式 B：自行部署**

```bash
git clone https://gh-proxy.com/https://github.com/Binaryify/NeteaseCloudMusicApi.git
cd NeteaseCloudMusicApi
npm install
PORT=3000 node app.js      # 默认监听 http://localhost:3000
```

**方式 C：公共镜像兜底（不推荐长期使用）**

在配置中打开「启用公共镜像源兜底」（`enable_public_sources`）。第三方服务稳定性与安全性无保证。

### 2. 配置 `api_url`（可选）

**留空即可**——插件会按候选源自动匹配。若想固定某一地址，填写：

```yaml
api_url: "http://127.0.0.1:3000"
```

### 3. 安装插件

将本目录放入 AstrBot 的 `data/plugins/`，或通过插件市场 / Git 安装，然后重启或在 WebUI 重载。

```text
插件目录：astrbot_cloudmusic163_plugin
显示名称：网易云音乐点歌增强版
```

### 4. 登录（可选）

管理员发送 `/login`，用网易云 APP 扫码登录。Cookie 会自动保存到插件数据目录。

---

## 🛰️ 后台自动匹配 API（新增）

插件按以下优先级构建候选源，并在**启动时**与**每次请求失败时**自动探测：

1. `api_url`（配置的主地址）
2. `api_sources`（配置的额外候选，每行一个）
3. 本机默认端口 `127.0.0.1 / localhost : 3000 / 3001 / 3002`
4. 公共镜像（仅在 `enable_public_sources` 开启时）

匹配策略：并发探测（健康检查 `/search`）→ 按顺序取第一个可用源 → 命中后缓存 5 分钟 → 请求失败自动标记该源失效并切换到下一个候选，全流程对用户透明。

相关指令：

| 指令 | 说明 |
|:---:|:---:|
| `/163api` | 查看当前使用的 API 源与候选列表 |
| `/163api match` | 重新探测所有候选源并显示探测结果 |
| `/163api list` | 列出全部候选源 |
| `/163api set <地址>` | 手动指定主 API 地址（写回配置） |

---

## 🚀 一键 git 部署后端（新增）

| 指令 | 说明 | 权限 |
|:---:|:---:|:---:|
| `/163git` | 自动克隆 + 安装 + 启动 NeteaseCloudMusicApi | 管理员 |
| `/163git status` | 查看目录 / 端口 / 克隆 / 依赖 / PID / 健康检查 / 环境 | 管理员 |
| `/163git update` | `git pull` 并更新依赖 | 管理员 |
| `/163git stop` | 停止由本插件启动的后端进程 | 管理员 |

设计要点（来自真实部署试错）：

- **加速镜像**：优先使用 `github.com` 加速代理（如 `gh-proxy.com`），可在配置 `backend_git_mirror` 中自定义；失败会依次回退到其他镜像与直连。
- **端口占用**：启动前先探测端口。若端口已被占用但**已是可用服务**，直接复用（避免 `EADDRINUSE`）；若被其他程序占用，提示换 `backend_port`。
- **入口自适应**：优先 `app.js`，其次 `server.js`，都没有则回退 `npx NeteaseCloudMusicApi@latest`。
- **常驻后台**：启动为独立于 AstrBot 的常驻进程，日志写到 `music_api_backend/server.log`，PID 记录在 `.astrbot_server.pid`。

> 安全提示：`npm install` 会运行上游包的安装脚本。请确认信任该上游项目，并自行评估风险。插件不会触碰系统级配置。

---

## 🎮 命令一览

| 命令 | 说明 | 权限 |
|:---:|:---:|:---:|
| `/点歌 <关键词>` | 搜索歌曲并展示列表 | 所有人 |
| `/163music <关键词>` | 与 `/点歌` 相同 | 所有人 |
| `/163下载` | 查看并下载自己的歌单（需登录） | 所有人 |
| `/163下载 <歌单ID>` | 下载指定歌单 | 所有人 |
| `/163下载 <分享链接>` | 粘贴网易云歌单分享链接 | 所有人 |
| `/163下载 <关键词>` | 搜索歌手或歌曲后下载 | 所有人 |
| `p2` / `/p2` | 翻到第 2 页 | 所有人 |
| `1` / `1 2 3` | 选择歌曲；点歌一次一首，下载可多首 | 所有人 |
| `*` | 取消当前会话并清理消息 | 所有人 |
| `/163api ...` | 后台自动匹配 API 管理 | 管理员 |
| `/163git ...` | 一键 git 部署后端 | 管理员 |
| `/163help` | 查看插件内置帮助 | 所有人 |
| `/login` | 扫码登录网易云账号 | 管理员 |
| `/logins` | 查看登录状态与 VIP 信息 | 管理员 |

> 直接发送 `music.163.com` / `163cn.tv` 等分享链接会**自动解析**：歌曲 → 直接点歌，歌单 / 专辑 → 进入下载列表。

---

## 🎚️ 音质与 VIP

| 名称 | Key | 备注 |
|:---:|:---:|:---:|
| 超清母带 | `jymaster` | 默认音质，SVIP 可用 |
| 杜比全景声 | `dolby` | SVIP 可用 |
| 臻音全景声 | `vivid` | 高音质 |
| 沉浸环绕声 | `sky` | 高音质 |
| 高清环绕声 | `jyeffect` | 高音质 |
| Hi-Res | `hires` | 高解析度 |
| 无损 | `lossless` | 黑胶 VIP 推荐 |
| 极高 | `exhigh` | 约 320 kbps |
| 较高 | `higher` | 约 192 kbps |
| 标准 | `standard` | 约 128 kbps |

点歌会优先尝试配置音质，再按从高到低自动降级：SVIP 可用全部；普通 VIP 剔除母带与杜比；无 VIP 回退到免费可用音质。歌单下载固定使用标准音质。

---

## ⚙️ 配置项

| 配置项 | 类型 | 默认值 | 说明 |
|:---:|:---:|:---:|:---:|
| `api_url` | string | 空 | 主 API 地址（留空则全自动匹配） |
| `auto_match_api` | bool | `true` | 开启后台自动匹配 |
| `api_sources` | text | 空 | 额外候选 API 源，每行一个 |
| `enable_public_sources` | bool | `false` | 启用公共镜像兜底 |
| `api_probe_timeout` | int | `6` | 单源探测超时（秒） |
| `quality` | string | `jymaster` | 点歌优先音质 |
| `search_limit` | int | `30` | 搜索抓取数量（不低于 `page_size × 3`） |
| `page_size` | int | `10` | 列表每页数量 |
| `max_fetch_songs` | int | `1000` | 歌单最大抓取数（上限 1000） |
| `auto_resolve` | bool | `true` | 自动解析网易云分享链接 |
| `cookie` | text | 空 | 网易云 Cookie（推荐 `/login` 获取，敏感项） |
| `auto_deploy_backend` | bool | `false` | 允许 `/163git` 自动部署后端 |
| `backend_port` | int | `3000` | 后端服务端口 |
| `backend_git_mirror` | string | gh-proxy 地址 | 后端克隆优先地址 |

---

## 📝 歌词与标签

歌词内嵌仅用于 `/163下载` 与分享链接下载：

- 按时间轴合并原文与翻译；
- MP3 使用标准 ID3v2 `USLT` 帧（避免部分 ffmpeg 版本写入 `TXXX` 而不被播放器识别）；
- 非 MP3 由 ffmpeg 写入对应容器的歌词标签；
- 保留封面、歌名、歌手、专辑等标签；
- API 没有歌词时，文件仍会正常下载。

`/点歌` 不会改写音频歌词。

---

## 🧹 会话清理与撤回

| 会话类型 | 无操作超时 | 收尾行为 |
|:---:|:---:|:---:|
| 点歌 | 1 分 50 秒 | 撤回列表与中间提示，发送超时提示 |
| 歌单下载 | 100 秒 | 撤回中间提示，保留歌曲文件与当前列表 |
| 手动取消 `*` | 立即 | 撤回当前会话消息并结束 |

临时文件保存在系统临时目录的 `netease_music_plugin` 文件夹，超过 1 小时自动删除。

---

## 🛡️ LLM 隔离

插件会在所有指令与会话交互中阻断 AstrBot 默认 LLM 请求（`/点歌`、`/163下载`、翻页、数字选择、取消、会话进行中的其他消息等），使用本插件时不会意外触发 LLM 对话。

---

## ❓ 常见问题

| 现象 | 可能原因 | 处理方式 |
|:---:|:---:|:---:|
| 找不到可用 API 源 | 未部署服务 | `/163git` 自动部署，或 `/163api set <地址>` |
| 搜索无结果 / 连接失败 | API 未启动或地址错误 | `/163api match` 重新探测 |
| `/163git` 克隆失败 | 网络无法访问 GitHub | 换 `backend_git_mirror`（如其他加速镜像） |
| `/163git` 提示端口占用 | 3000 被其他程序占用 | 修改 `backend_port` 后重试 |
| 点歌没有语音 | 未找到 ffmpeg | 安装 `imageio-ffmpeg` 或系统 ffmpeg |
| 音质偏低 | Cookie 失效或非会员 | `/login` 重新登录 |
| 下载没有歌词 | 使用了 `/点歌`，或 API 无歌词 | 歌词内嵌仅用于下载流程 |
| 机器人不回复 LLM | 插件主动阻断 | 预期行为 |

---

## 📁 项目结构

```text
astrbot_cloudmusic163_plugin/
├── main.py                 # 插件主入口：命令处理、会话、投递、自动解析
├── metadata.yaml           # 插件元数据
├── _conf_schema.json       # WebUI 配置定义
├── requirements.txt        # Python 依赖（aiohttp / imageio-ffmpeg）
├── README.md / CHANGELOG.md / LICENSE
├── logo.png                # 插件 Logo
└── core/
    ├── api_pool.py         # 多源自动匹配（探测 / 择优 / 故障切换）+ 网易云客户端
    ├── backend.py          # 一键 git 部署 NeteaseCloudMusicApi（clone / install / start）
    └── media.py            # 歌词合并、ID3/USLT 标签写入、ffmpeg 探测
```

| 项目 | 内容 |
|:---:|:---:|
| 插件名 | `astrbot_cloudmusic163_plugin` |
| 显示名 | 网易云音乐点歌增强版 |
| 作者 | [守禄](https://github.com/Shou-Lu) |
| 仓库 | [Shou-Lu/CloudMusic163-plugin](https://github.com/Shou-Lu/CloudMusic163-plugin) |
| 版本 | 1.0.0 |
| 许可证 | AGPL-3.0 |

---

## 🙏 致谢

本插件参考并借鉴了以下项目的设计与实现，在此致谢：

- [xiaoxin-qaq/astrbot-plugin-163Music](https://github.com/xiaoxin-qaq/astrbot-plugin-163Music)（MIT）—— 点歌 / 歌单下载 / 歌词内嵌 / 会话撤回的经典实现
- [wbndmqaq/astrbot_plugin_neteasemusic](https://github.com/wbndmqaq/astrbot_plugin_neteasemusic)（MIT）—— 模块化架构、API 错误映射、链接自动解析的参考
- [Binaryify/NeteaseCloudMusicApi](https://github.com/Binaryify/NeteaseCloudMusicApi) —— 网易云音乐 API 服务
- [neteasecloudmusicapienhanced/api-enhanced](https://github.com/neteasecloudmusicapienhanced/api-enhanced) —— 网易云音乐 API 服务（增强版）
- [AstrBot](https://github.com/AstrBotDevs/AstrBot) —— 多平台聊天机器人框架

原项目的版权与许可声明见 `THIRD_PARTY_NOTICES.md`。

---

## 📄 License

本项目采用 [AGPL-3.0](LICENSE) 许可证开源，仅供学习与个人使用。
音乐版权归网易云音乐及版权方所有，请勿用于商业用途。
