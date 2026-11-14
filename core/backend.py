"""backend —— 一键 git 部署 NeteaseCloudMusicApi 后端（新增能力）。

结论来自部署试错：
    · 官方仓库 Binaryify/NeteaseCloudMusicApi，入口 ``app.js``，需 Node.js 18+，默认端口 3000；
    · 直连 GitHub 克隆常被重置，改用 ``gh-proxy`` 等加速镜像可成功；
    · 端口 3000 可能已被占用（``EADDRINUSE``），启动前必须先探测是否已有可用服务；
    · ``npx NeteaseCloudMusicApi@latest`` 亦可运行（入口 ``server.js``），无需管理项目文件。

本模块只在用户显式触发（``/163git``）时执行部署，且：
    · 绝不执行 sudo，绝不修改系统包源，绝不调用 apt/docker；
    · 仅在插件数据目录 ``data/plugin_data/<plugin>/music_api_backend`` 内 git clone / npm install；
    · 端口被占用时优先复用已运行的服务，而不是强行抢占。
"""

from __future__ import annotations

import asyncio
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import aiohttp

from .api_pool import USER_AGENT

# 克隆镜像（按顺序尝试）：优先 gh-proxy 加速，其次其他镜像，最后直连
DEFAULT_MIRRORS = [
    "https://gh-proxy.com/https://github.com/Binaryify/NeteaseCloudMusicApi.git",
    "https://ghproxy.net/https://github.com/Binaryify/NeteaseCloudMusicApi.git",
    "https://ghfast.top/https://github.com/Binaryify/NeteaseCloudMusicApi.git",
    "https://github.com/Binaryify/NeteaseCloudMusicApi.git",
    "https://gitlab.com/Binaryify/NeteaseCloudMusicApi.git",
]

# 服务入口候选文件（不同版本/安装方式入口名不同）
ENTRY_CANDIDATES = ("app.js", "server.js", "index.js")

ProgressFn = Callable[[str], Awaitable[None]]


async def _noop(_text: str) -> None:  # pragma: no cover - 默认回调
    return None


class BackendManager:
    """管理 NeteaseCloudMusicApi 后端的克隆、安装、启动与状态。"""

    def __init__(self, data_dir: Path, config: Dict[str, Any]):
        self.config = config or {}
        self.root = Path(data_dir) / "music_api_backend"
        self.pid_file = self.root / ".astrbot_server.pid"
        self.log_file = self.root / "server.log"
        self.port = self._int(self.config.get("backend_port"), 3000)
        self.base_url = f"http://127.0.0.1:{self.port}"

    # ---------- 工具 ----------

    @staticmethod
    def _int(value: Any, default: int) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _which(name: str) -> Optional[str]:
        return shutil.which(name)

    def check_env(self) -> Dict[str, Any]:
        """检查 git / node / npm / pnpm 环境。"""
        git = self._which("git")
        node = self._which("node")
        npm = self._which("npm")
        pnpm = self._which("pnpm")
        node_version = ""
        if node:
            try:
                proc = subprocess.run([node, "-v"], capture_output=True, timeout=10)
                node_version = proc.stdout.decode(errors="ignore").strip()
            except Exception:
                node_version = ""
        return {
            "git": git,
            "node": node,
            "npm": npm,
            "pnpm": pnpm,
            "node_version": node_version,
        }

    def is_cloned(self) -> bool:
        return (self.root / "package.json").is_file() or any(
            (self.root / e).is_file() for e in ENTRY_CANDIDATES
        )

    def entry_file(self) -> Optional[str]:
        for e in ENTRY_CANDIDATES:
            if (self.root / e).is_file():
                return str(self.root / e)
        return None

    def has_node_modules(self) -> bool:
        return (self.root / "node_modules").is_dir()

    @staticmethod
    def port_in_use(port: int, host: str = "127.0.0.1", timeout: float = 0.6) -> bool:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            return False

    async def health(self, session: aiohttp.ClientSession, timeout: float = 6.0) -> bool:
        """健康检查：请求 /search，返回是否可用。"""
        try:
            client_timeout = aiohttp.ClientTimeout(total=timeout)
            async with session.get(
                f"{self.base_url}/search",
                params={"keywords": "test", "limit": "1", "type": "1"},
                timeout=client_timeout,
                headers={"User-Agent": USER_AGENT},
            ) as res:
                if res.status >= 400:
                    return False
                data = await res.json(content_type=None)
                return isinstance(data, dict) and ("result" in data or data.get("code") == 200)
        except Exception:
            return False

    def running_pid(self) -> Optional[int]:
        try:
            if self.pid_file.is_file():
                return int(self.pid_file.read_text(encoding="utf-8").strip())
        except Exception:
            return None
        return None

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            if sys.platform == "win32":
                proc = subprocess.run(
                    ["tasklist", "/FI", f"PID eq {pid}"],
                    capture_output=True,
                    timeout=8,
                )
                return str(pid) in proc.stdout.decode(errors="ignore")
            os.kill(pid, 0)
            return True
        except Exception:
            return False

    # ---------- 子进程执行 ----------

    async def _run(
        self,
        args: List[str],
        cwd: Optional[str] = None,
        timeout: float = 900.0,
        progress: Optional[ProgressFn] = None,
        label: str = "",
    ) -> Tuple[int, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                cwd=cwd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except FileNotFoundError:
            return 127, f"命令不存在：{args[0]}"
        except Exception as e:  # pragma: no cover - 环境异常
            return 1, f"启动子进程失败：{e!s}"
        try:
            out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            return 124, f"{label or args[0]} 超时（>{int(timeout)}s）"
        text = out_b.decode(errors="ignore") if out_b else ""
        if progress and text:
            tail = "\n".join(text.strip().splitlines()[-3:])
            await progress(f"{label}：{tail}" if label else tail)
        return proc.returncode or 0, text

    def _spawn_detached(self, args: List[str], env: Dict[str, str]) -> int:
        """在后台启动常驻服务，返回 PID（不阻塞事件循环，由调用方 to_thread）。"""
        self.root.mkdir(parents=True, exist_ok=True)
        log = open(self.log_file, "ab")
        kwargs: Dict[str, Any] = {}
        if sys.platform == "win32":
            flags = 0
            flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            flags |= getattr(subprocess, "DETACHED_PROCESS", 0)
            kwargs["creationflags"] = flags
        else:
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(
            args,
            cwd=str(self.root),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            **kwargs,
        )
        return proc.pid

    # ---------- 部署步骤 ----------

    def mirrors(self) -> List[str]:
        preferred = str(self.config.get("backend_git_mirror", "") or "").strip()
        mirrors: List[str] = []
        if preferred:
            mirrors.append(preferred)
        for m in DEFAULT_MIRRORS:
            if m not in mirrors:
                mirrors.append(m)
        return mirrors

    async def clone(self, progress: Optional[ProgressFn] = None) -> Tuple[bool, str]:
        progress = progress or _noop
        self.root.mkdir(parents=True, exist_ok=True)

        if self.is_cloned():
            return True, "项目已存在，跳过克隆"

        git = self.check_env().get("git")
        if not git:
            return False, "未找到 git，请先安装 git"

        last = ""
        for url in self.mirrors():
            host = url.split("//", 1)[-1].split("/", 1)[0]
            await progress(f"尝试 git clone（{host}）…")
            code, out = await self._run(
                [git, "clone", "--depth", "1", url, "."],
                cwd=str(self.root),
                timeout=600,
                label="git clone",
            )
            if code == 0 and self.is_cloned():
                return True, f"克隆成功（{host}）"
            last = out.strip().splitlines()[-1] if out.strip() else f"code={code}"
            await progress(f"{host} 克隆失败：{last}")
            # 清理失败残留，避免下次 clone 到非空目录
            for child in list(self.root.iterdir()):
                try:
                    if child.name == ".astrbot_server.pid":
                        continue
                    if child.is_dir():
                        shutil.rmtree(child, ignore_errors=True)
                    else:
                        child.unlink(missing_ok=True)
                except Exception:
                    pass
        return False, f"全部镜像克隆失败：{last}"

    async def install(self, progress: Optional[ProgressFn] = None) -> Tuple[bool, str]:
        progress = progress or _noop
        if not self.is_cloned():
            return False, "尚未克隆项目，无法安装依赖"
        if self.has_node_modules():
            return True, "依赖已存在，跳过安装"

        env = self.check_env()
        npm = env.get("npm")
        pnpm = env.get("pnpm")
        if pnpm:
            await progress("使用 pnpm install 安装依赖…")
            code, out = await self._run(
                [pnpm, "install"], cwd=str(self.root), timeout=1200, label="pnpm install"
            )
            if code == 0:
                return True, "依赖安装完成（pnpm）"
            await progress("pnpm 安装失败，回退 npm…")
        if not npm:
            return False, "未找到 npm/pnpm，请先安装 Node.js"
        await progress("使用 npm install 安装依赖…")
        code, out = await self._run(
            [npm, "install", "--no-audit", "--no-fund"],
            cwd=str(self.root),
            timeout=1800,
            label="npm install",
        )
        if code == 0:
            return True, "依赖安装完成（npm）"
        return False, f"依赖安装失败：{out.strip().splitlines()[-1] if out.strip() else code}"

    async def start(
        self,
        session: aiohttp.ClientSession,
        progress: Optional[ProgressFn] = None,
    ) -> Tuple[bool, str]:
        progress = progress or _noop

        # 端口已占用：先判断是不是已经可用的服务，能复用就复用（避免 EADDRINUSE）
        if self.port_in_use(self.port):
            if await self.health(session):
                return True, f"复用已在运行的 API 服务（端口 {self.port}）"
            return False, (
                f"端口 {self.port} 已被其他程序占用且不是可用的网易云 API，请在配置里换个 backend_port 后重试"
            )

        env = dict(os.environ)
        env["PORT"] = str(self.port)
        env.setdefault("NODE_ENV", "production")
        node = self.check_env().get("node")

        entry = self.entry_file()
        if entry and node:
            await progress(f"启动服务：node {os.path.basename(entry)}（端口 {self.port}）…")
            args = [node, entry]
        else:
            npx = self._which("npx")
            if not npx:
                return False, "未找到 node/npx，无法启动服务"
            await progress("未找到入口文件，改用 npx NeteaseCloudMusicApi@latest 启动…")
            args = [npx, "-y", "NeteaseCloudMusicApi@latest"]

        try:
            pid = await asyncio.to_thread(self._spawn_detached, args, env)
        except Exception as e:
            return False, f"启动进程失败：{e!s}"
        try:
            self.pid_file.write_text(str(pid), encoding="utf-8")
        except Exception:
            pass

        for _ in range(20):
            await asyncio.sleep(1.5)
            if await self.health(session):
                return True, f"服务已启动并可用（PID {pid}，端口 {self.port}）"
            if not self._pid_alive(pid):
                return False, "服务进程已退出，请查看 server.log（可能缺少依赖或 Node 版本过低）"
        return False, "服务已拉起但健康检查未通过，请稍后重试或查看 server.log"

    async def update(self, progress: Optional[ProgressFn] = None) -> Tuple[bool, str]:
        """更新已部署的后端：git pull + 必要时重装依赖。"""
        progress = progress or _noop
        if not self.is_cloned():
            return False, "尚未部署后端"
        git = self.check_env().get("git")
        if not git:
            return False, "未找到 git，无法更新"
        await progress("拉取最新代码（git pull）…")
        code, out = await self._run(
            [git, "pull", "--ff-only"], cwd=str(self.root), timeout=300, label="git pull"
        )
        if code != 0:
            tail = out.strip().splitlines()[-1] if out.strip() else f"code={code}"
            return False, f"git pull 失败：{tail}"
        if self.has_node_modules():
            env = self.check_env()
            npm = env.get("pnpm") or env.get("npm")
            if npm:
                args = [npm, "install"] if env.get("pnpm") else [npm, "install", "--no-audit", "--no-fund"]
                await progress("更新依赖…")
                await self._run(args, cwd=str(self.root), timeout=1200, label="install")
        return True, "更新完成（如服务在运行，请先 /163git stop 再重启）"

    async def stop(self, progress: Optional[ProgressFn] = None) -> Tuple[bool, str]:
        progress = progress or _noop
        pid = self.running_pid()
        if not pid or not self._pid_alive(pid):
            try:
                self.pid_file.unlink(missing_ok=True)
            except Exception:
                pass
            return False, "没有由本插件启动的服务在运行"
        await progress(f"正在停止服务（PID {pid}）…")
        try:
            if sys.platform == "win32":
                await asyncio.to_thread(
                    subprocess.run,
                    ["taskkill", "/PID", str(pid), "/F"],
                    capture_output=True,
                    timeout=15,
                )
            else:
                os.kill(pid, 15)
        except Exception as e:
            return False, f"停止失败：{e!s}"
        try:
            self.pid_file.unlink(missing_ok=True)
        except Exception:
            pass
        return True, f"服务已停止（PID {pid}）"

    async def deploy(
        self,
        session: aiohttp.ClientSession,
        progress: Optional[ProgressFn] = None,
    ) -> Tuple[bool, str]:
        """完整部署流程：环境检查 → 克隆 → 安装 → 启动 → 健康检查。"""
        progress = progress or _noop
        env = self.check_env()
        if not env.get("node"):
            return False, "未找到 node，请先安装 Node.js 18+（本插件不会自动进行系统级安装）"
        if not env.get("git") and not self.is_cloned():
            return False, "未找到 git，请先安装 git（本插件不会自动进行系统级安装）"

        if await self.health(session):
            return True, f"已有可用服务（{self.base_url}），无需部署"

        ok, msg = await self.clone(progress)
        if not ok:
            return False, msg
        await progress(msg)

        ok, msg = await self.install(progress)
        if not ok:
            return False, msg
        await progress(msg)

        ok, msg = await self.start(session, progress)
        return ok, msg

    def status(self, session_health: Optional[bool] = None) -> Dict[str, Any]:
        env = self.check_env()
        return {
            "root": str(self.root),
            "port": self.port,
            "base_url": self.base_url,
            "cloned": self.is_cloned(),
            "installed": self.has_node_modules(),
            "entry": os.path.basename(self.entry_file() or "") or "npx",
            "pid": self.running_pid(),
            "port_in_use": self.port_in_use(self.port),
            "healthy": session_health,
            "git": env.get("git") or "",
            "node": env.get("node") or "",
            "node_version": env.get("node_version") or "",
            "npm": env.get("npm") or "",
            "pnpm": env.get("pnpm") or "",
            "log": str(self.log_file),
        }
