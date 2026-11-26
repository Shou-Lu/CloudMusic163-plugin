# 更新日志

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 与语义化版本。

## [1.0.1] - 2026-11-27

### 变更

- 插件作者统一为「守禄」，仓库与主页地址同步为 <https://github.com/shou-lu/CloudMusic163-plugin>

## [1.0.0] - 2026-11-14

### 新增

- **后台自动匹配 music API**（`core/api_pool.py`）
  - 候选源：主地址 `api_url` → 自定义 `api_sources` → 本机 `127.0.0.1/localhost : 3000/3001/3002` → 公共镜像（可选）。
  - 启动时与请求失败时并发探活、按序择优、故障自动切换，健康结果缓存 5 分钟。
  - 指令：`/163api`、`/163api match`、`/163api list`、`/163api set <地址>`。
- **一键 git 部署音乐 API 后端**（`core/backend.py`）
  - `/163git` 自动 `git clone`（优先 gh-proxy 加速镜像，多镜像回退）→ `npm install` → 启动 → 健康检查。
  - 端口占用时优先复用可用服务（规避 `EADDRINUSE`）；入口自适应 `app.js` / `server.js` / `npx`。
  - 指令：`/163git`、`/163git status`、`/163git update`、`/163git stop`（管理员）。
  - 仅执行 git / npm / node，绝不执行 sudo、绝不修改系统源。
- **网易云链接自动解析**：`music.163.com` / `163music.com` / `163cn.tv` 链接自动识别，歌曲直接点歌、歌单/专辑进入下载列表。

### 沿用能力（参考经典点歌插件实现）

- `/点歌`、`/163music`、`/163下载`、`/login`、`/logins`、`/163help`。
- 多音质自动降级（按 VIP 等级）、歌单下载、歌词内嵌（ID3v2 USLT）、封面与曲目标签。
- 语音 + 文件双通道投递，失败自动补发网易云播放链接。
- 点歌 1:50 / 下载 100 秒会话超时自动收尾与撤回，临时文件 1 小时自动清理。
- LLM 隔离，交互期间阻断默认 LLM 请求。
