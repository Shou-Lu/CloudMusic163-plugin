"""网易云音乐点歌增强版 —— AstrBot 插件主入口。

在经典「网易云音乐点歌插件」的命令交互之上，新增两项能力：
    1. 后台自动匹配 music API：候选多源探测 + 择优 + 故障自动切换（core/api_pool.py）；
    2. 一键 git 部署音乐 API 后端：自动 git clone / npm install / 启动（core/backend.py）。

其余能力沿用经典实现：多音质自动降级、歌词内嵌、语音 + 文件双通道、
点歌/下载会话自动收尾与撤回、扫码登录、网易云链接自动解析、LLM 隔离。
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import File, Image, Plain, Record
from astrbot.api.star import Context, Star, StarTools
from astrbot.core.message.message_event_result import MessageChain

from .core import media
from .core.api_pool import USER_AGENT, ApiError, ApiPool, NeteaseClient, extract_share_url
from .core.backend import BackendManager

PLUGIN_NAME = "astrbot_cloudmusic163_plugin"

# 音质从高到低排列
QUALITY_LADDER = [
    "jymaster",
    "dolby",
    "vivid",
    "sky",
    "jyeffect",
    "hires",
    "lossless",
    "exhigh",
    "higher",
    "standard",
]
# 无 VIP 时可回退的音质
FREE_QUALITIES = ("lossless", "exhigh", "higher", "standard")
QUALITY_NAMES = {
    "jymaster": "超清母带",
    "dolby": "杜比全景声",
    "vivid": "臻音全景声",
    "sky": "沉浸环绕声",
    "jyeffect": "高清环绕声",
    "hires": "Hi-Res",
    "lossless": "无损",
    "exhigh": "极高",
    "higher": "较高",
    "standard": "标准",
}

# 点歌会话 1 分 50 秒无新操作时收尾，赶在 QQ 2 分钟撤回窗口内
POINT_SONG_IDLE_SECONDS = 110
POINT_SONG_STAGES = ("type", "artist", "song")
# 下载会话 100 秒没有新的点歌/下载操作时自动收尾
DOWNLOAD_IDLE_SECONDS = 100
DOWNLOAD_STAGES = ("track", "dl_type", "dl_artist", "playlist")

_SHORT_LINK_HOSTS = ("163cn.tv", "163cn.link", "163.lu")


class Main(Star):
    def __init__(self, context: Context, config: Optional[Dict[str, Any]] = None):
        super().__init__(context)
        self.config = config if config is not None else {}
        self._apply_defaults()

        self.waiting_users: Dict[str, Dict[str, Any]] = {}
        self.download_pending_recall: Dict[str, List[int]] = {}
        self._session_timers: Dict[str, asyncio.Task] = {}
        self.download_timers: Dict[str, asyncio.Task] = {}
        self._vip_cache: Optional[Tuple[float, int]] = None

        self.http_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
        self.pool = ApiPool(self.http_session)
        self.pool.probe_timeout = self._cfg_int("api_probe_timeout", 6)
        self.pool.build_candidates(self.config)
        self.api = NeteaseClient(self.pool, self.http_session)

        self._ffmpeg_path = media.find_ffmpeg()
        if self._ffmpeg_path:
            ffmpeg_dir = os.path.dirname(self._ffmpeg_path)
            current_path = os.environ.get("PATH", "")
            if ffmpeg_dir and ffmpeg_dir not in current_path:
                os.environ["PATH"] = ffmpeg_dir + os.pathsep + current_path
            logger.info(f"CloudMusic163: ffmpeg found at {self._ffmpeg_path}")
        else:
            logger.warning("CloudMusic163: ffmpeg not found（语音消息将不可用，仅发送文件）")

        # 持久化数据统一放在 data/plugin_data/<plugin_name>，避免插件更新时丢失
        self._data_dir = self._resolve_data_dir()
        self.backend = BackendManager(self._data_dir, self.config)
        self._cookie_path = str(self._data_dir / "netease_login.json")
        self._load_saved_cookie()

        self.cleanup_task: Optional[asyncio.Task] = None
        self._match_task: Optional[asyncio.Task] = None
        self.temp_dir = os.path.join(tempfile.gettempdir(), "netease_music_plugin")
        os.makedirs(self.temp_dir, exist_ok=True)

        self._qr_task: Optional[asyncio.Task] = None
        self._qr_phase: str = "idle"

    # ═══════════════════════════ 初始化辅助 ═══════════════════════════

    def _apply_defaults(self) -> None:
        self.config.setdefault("api_url", "")
        self.config.setdefault("auto_match_api", True)
        self.config.setdefault("api_sources", "")
        self.config.setdefault("enable_public_sources", False)
        self.config.setdefault("api_probe_timeout", 6)
        self.config.setdefault("quality", "jymaster")
        self.config.setdefault("search_limit", 30)
        self.config.setdefault("page_size", 10)
        self.config.setdefault("max_fetch_songs", 1000)
        self.config.setdefault("auto_resolve", True)
        self.config.setdefault("cookie", "")
        self.config.setdefault("auto_deploy_backend", False)
        self.config.setdefault("backend_port", 3000)
        self.config.setdefault(
            "backend_git_mirror", "https://gh-proxy.com/https://github.com/Binaryify/NeteaseCloudMusicApi.git"
        )

    def _resolve_data_dir(self) -> Path:
        plugin_name = getattr(self, "name", None) or PLUGIN_NAME
        try:
            return Path(StarTools.get_data_dir(plugin_name))
        except Exception:
            try:
                from astrbot.core.utils.astrbot_path import get_astrbot_data_path

                return Path(get_astrbot_data_path()) / "plugin_data" / plugin_name
            except Exception:
                return Path(tempfile.gettempdir()) / plugin_name

    def _save_config(self) -> None:
        try:
            save = getattr(self.config, "save_config", None)
            if callable(save):
                save()
        except Exception as e:
            logger.warning(f"CloudMusic163: save_config failed: {e!s}")

    # ═══════════════════════════ 配置读取 ═══════════════════════════

    def _cfg_int(self, key: str, default: int, upper: Optional[int] = None) -> int:
        try:
            val = int(self.config.get(key, default) or default)
        except (TypeError, ValueError):
            val = default
        val = max(1, val)
        if upper is not None:
            val = min(upper, val)
        return val

    def _search_limit(self) -> int:
        return max(self._cfg_int("search_limit", 30), self._page_size() * 3)

    def _page_size(self) -> int:
        return self._cfg_int("page_size", 10)

    def _max_fetch(self) -> int:
        return self._cfg_int("max_fetch_songs", 1000, upper=1000)

    async def _get_vip_type(self) -> int:
        now = time.time()
        if self._vip_cache and now - self._vip_cache[0] < 600:
            return self._vip_cache[1]
        vip = 0
        cookie = self.config.get("cookie", "")
        if cookie:
            try:
                data = await self.api.login_status(cookie)
                profile = (data.get("data") or {}).get("profile") or {}
                vip = int(profile.get("vipType", 0) or 0)
            except Exception as e:
                logger.warning(f"CloudMusic163: get vip type failed: {e!s}")
                vip = 0
        self._vip_cache = (now, vip)
        logger.info(f"CloudMusic163: vipType={vip}")
        return vip

    async def _quality_chain(self) -> List[str]:
        """构建点歌音质尝试链：配置优先，其余从高到低；按 VIP 等级过滤。"""
        preferred = str(self.config.get("quality", "jymaster") or "jymaster").strip()
        chain: List[str] = []
        if preferred in QUALITY_LADDER:
            chain.append(preferred)
        for q in QUALITY_LADDER:
            if q not in chain:
                chain.append(q)
        vip = await self._get_vip_type()
        if vip >= 110:
            pass
        elif vip > 0:
            chain = [q for q in chain if q not in ("jymaster", "dolby")]
        else:
            chain = [q for q in chain if q in FREE_QUALITIES]
        return chain

    # ═══════════════════════════ 消息工具 ═══════════════════════════

    def _get_plain_text(self, event: AstrMessageEvent) -> str:
        try:
            obj = getattr(event, "message_obj", None)
            if obj is not None:
                parts = []
                for comp in getattr(obj, "message", []) or []:
                    t = getattr(comp, "text", None)
                    if t:
                        parts.append(t)
                if parts:
                    return "".join(parts).strip()
        except Exception:
            pass
        return (getattr(event, "message_str", "") or "").strip()

    @staticmethod
    def _disable_llm(event: AstrMessageEvent) -> None:
        """彻底阻断本插件消息的默认 LLM 链路。"""
        try:
            event.should_call_llm(True)
        except Exception:
            try:
                event.call_llm = True
            except Exception:
                pass
        try:
            event.stop_event()
        except Exception:
            pass

    def _chain_to_cqhttp(self, chain: MessageChain) -> List[Dict[str, Any]]:
        segs: List[Dict[str, Any]] = []
        for comp in chain.chain:
            if isinstance(comp, Plain):
                segs.append({"type": "text", "data": {"text": comp.text}})
            elif isinstance(comp, Image):
                f = getattr(comp, "file", None)
                url = getattr(comp, "url", None)
                b64 = getattr(comp, "base64", None)
                if f:
                    segs.append({"type": "image", "data": {"file": f}})
                elif b64:
                    segs.append({"type": "image", "data": {"file": "base64://" + b64}})
                elif url:
                    segs.append({"type": "image", "data": {"file": url}})
                else:
                    raise ValueError("Image component has no file/url/base64")
            elif isinstance(comp, Record):
                f = getattr(comp, "file", None) or getattr(comp, "url", None)
                if not f:
                    raise ValueError("Record component has no file/url")
                segs.append({"type": "record", "data": {"file": f}})
            elif isinstance(comp, File):
                f = getattr(comp, "file", None)
                if not f:
                    raise ValueError("File component has no file")
                segs.append({"type": "file", "data": {"file": f, "name": getattr(comp, "name", None)}})
            else:
                raise ValueError(f"unsupported component: {type(comp).__name__}")
        return segs

    @staticmethod
    def _get_cqhttp_client(event: AstrMessageEvent):
        try:
            if str(event.get_platform_name()).lower() != "aiocqhttp":
                return None
        except Exception:
            return None
        client = getattr(event, "bot", None) or getattr(event, "client", None)
        if client is None:
            return None
        return getattr(client, "api", None) or client

    @staticmethod
    def _get_event_message_id(event: AstrMessageEvent) -> Optional[int]:
        try:
            obj = getattr(event, "message_obj", None)
            if obj is not None:
                mid = getattr(obj, "message_id", None)
                if mid:
                    return int(mid)
        except Exception:
            pass
        try:
            mid = getattr(event, "message_id", None)
            if mid:
                return int(mid)
        except Exception:
            pass
        return None

    async def _send_track(self, event: AstrMessageEvent, chain: MessageChain) -> Optional[int]:
        try:
            api = self._get_cqhttp_client(event)
            if api is not None:
                segs = self._chain_to_cqhttp(chain)
                if "GROUP" in str(event.get_message_type()).upper():
                    res = await api.call_action("send_group_msg", group_id=event.get_group_id(), message=segs)
                else:
                    res = await api.call_action(
                        "send_private_msg", user_id=event.get_sender_id(), message=segs
                    )
                if isinstance(res, dict):
                    data = res.get("data") or {}
                    mid = res.get("message_id") or data.get("message_id")
                    if mid:
                        return int(mid)
        except Exception as e:
            logger.warning(f"CloudMusic163: tracked send failed, fallback. {e!s}")
        await event.send(chain)
        return None

    async def _recall(self, event: AstrMessageEvent, message_id: Optional[int]) -> bool:
        if not message_id:
            return False
        try:
            api = self._get_cqhttp_client(event)
            if api is not None:
                await api.call_action("delete_msg", message_id=message_id)
                return True
        except Exception as e:
            logger.warning(f"CloudMusic163: failed to recall {message_id}: {e!s}")
        return False

    async def _recall_user_message(self, event: AstrMessageEvent) -> bool:
        mid = self._get_event_message_id(event)
        if not mid:
            return False
        return await self._recall(event, mid)

    def _track_pending_recall(self, event: AstrMessageEvent, msg_id: Optional[int]) -> None:
        if not msg_id:
            return
        try:
            sid = event.get_session_id()
            self.download_pending_recall.setdefault(sid, []).append(int(msg_id))
        except Exception:
            pass

    def _track_user_message(self, event: AstrMessageEvent) -> None:
        self._track_pending_recall(event, self._get_event_message_id(event))

    async def _send_download_msg(self, event: AstrMessageEvent, chain: MessageChain) -> Optional[int]:
        mid = await self._send_track(event, chain)
        self._track_pending_recall(event, mid)
        return mid

    async def _recall_all_pending(self, event: AstrMessageEvent) -> int:
        sid = event.get_session_id()
        pending = self.download_pending_recall.pop(sid, [])
        return await self._recall_ids(event, pending)

    async def _recall_pending_except(self, event: AstrMessageEvent, keep_ids: List[Optional[int]]) -> int:
        sid = event.get_session_id()
        keep = {int(mid) for mid in keep_ids if mid}
        pending = self.download_pending_recall.get(sid, [])
        recall_ids: List[int] = []
        remaining: List[int] = []
        for mid in pending:
            (remaining if int(mid) in keep else recall_ids).append(int(mid))
        self.download_pending_recall[sid] = remaining
        return await self._recall_ids(event, recall_ids)

    async def _recall_ids(self, event: AstrMessageEvent, msg_ids: List[Optional[int]]) -> int:
        seen = set()
        count = 0
        for mid in msg_ids:
            if not mid or mid in seen:
                continue
            seen.add(mid)
            if await self._recall(event, mid):
                count += 1
        return count

    # ═══════════════════════════ 生命周期 ═══════════════════════════

    def _load_saved_cookie(self):
        if self.config.get("cookie"):
            return
        try:
            if os.path.isfile(self._cookie_path):
                with open(self._cookie_path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                if saved.get("cookie"):
                    self.config["cookie"] = saved["cookie"]
                    logger.info("CloudMusic163: Restored login cookie.")
        except Exception as e:
            logger.warning(f"CloudMusic163: Failed to load cookie: {e!s}")

    def _save_cookie(self, cookie: str):
        try:
            self._data_dir.mkdir(parents=True, exist_ok=True)
            with open(self._cookie_path, "w", encoding="utf-8") as f:
                json.dump({"cookie": cookie}, f)
        except Exception as e:
            logger.warning(f"CloudMusic163: Failed to save cookie: {e!s}")

    async def initialize(self):
        self.cleanup_task = asyncio.create_task(self._periodic_cleanup())
        logger.info("CloudMusic163: cleanup task started.")
        if self.config.get("auto_match_api", True):
            self._match_task = asyncio.create_task(self._initial_match())

    async def _initial_match(self):
        try:
            url = await self.pool.match()
            if url:
                logger.info(f"CloudMusic163: 启动自动匹配到 API 源 {url}")
            else:
                logger.warning("CloudMusic163: 启动时未匹配到可用 API 源，将在首次请求时重试")
        except Exception as e:
            logger.warning(f"CloudMusic163: 启动自动匹配异常: {e!s}")

    async def terminate(self):
        for task in (self.cleanup_task, self._match_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        for task in list(self._session_timers.values()):
            task.cancel()
        self._session_timers.clear()
        for task in list(self.download_timers.values()):
            task.cancel()
        self.download_timers.clear()
        if self._qr_task and not self._qr_task.done():
            self._qr_task.cancel()
        if self.http_session and not self.http_session.closed:
            await self.http_session.close()

    async def _periodic_cleanup(self):
        while True:
            await asyncio.sleep(60)
            now = time.time()
            expired = [
                sid
                for sid, us in self.waiting_users.items()
                if us.get("expire", 0) < now
                and not us.get("busy")
                and sid not in self._session_timers
                and sid not in self.download_timers
            ]
            for sid in expired:
                self._stop_song_timer(sid)
                self._stop_download_timer(sid)
                self.waiting_users.pop(sid, None)
                self.download_pending_recall.pop(sid, None)
            try:
                for filename in os.listdir(self.temp_dir):
                    filepath = os.path.join(self.temp_dir, filename)
                    if os.path.isfile(filepath) and now - os.path.getmtime(filepath) > 3600:
                        os.remove(filepath)
            except Exception as e:
                logger.warning(f"CloudMusic163: cleanup error: {e!s}")

    # ═══════════════════════════ 会话看门狗 ═══════════════════════════

    def _start_song_timer(self, session_id: str):
        old = self._session_timers.get(session_id)
        if old and not old.done():
            old.cancel()
        self._session_timers[session_id] = asyncio.create_task(self._song_timeout_watchdog(session_id))

    def _stop_song_timer(self, session_id: str):
        task = self._session_timers.pop(session_id, None)
        if task and not task.done():
            task.cancel()

    async def _song_timeout_watchdog(self, session_id: str):
        try:
            while True:
                us = self.waiting_users.get(session_id)
                if not us or us.get("stage") not in POINT_SONG_STAGES:
                    return
                remain = us.get("expire", 0) - time.time()
                if remain <= 0:
                    break
                await asyncio.sleep(min(remain, 5))
            us = self.waiting_users.get(session_id)
            if not us or us.get("stage") not in POINT_SONG_STAGES:
                return
            if time.time() < us.get("expire", 0):
                return
            self.waiting_users.pop(session_id, None)
            self._session_timers.pop(session_id, None)
            event = us.get("_event")
            if event:
                list_msg_ids = list(us.get("list_msg_ids") or [])
                if not list_msg_ids and us.get("msg_id"):
                    list_msg_ids = [us.get("msg_id")]
                await self._recall_ids(event, list_msg_ids)
                if self.waiting_users.get(session_id) is not None:
                    return
                await self._recall_all_pending(event)
                if self.waiting_users.get(session_id) is not None:
                    return
                try:
                    await event.send(
                        MessageChain(
                            [
                                Plain(
                                    "1 分 50 秒到啦…本喵没有等到数字喵…\n"
                                    "消息先收好爪，喵先下班啦~\n"
                                    "想听歌随时再 /点歌 哦！"
                                )
                            ]
                        )
                    )
                except Exception as e:
                    logger.warning(f"CloudMusic163: timeout end msg failed: {e!s}")
        except asyncio.CancelledError:
            pass
        finally:
            if self._session_timers.get(session_id) is asyncio.current_task():
                self._session_timers.pop(session_id, None)

    def _start_download_timer(self, session_id: str):
        old = self.download_timers.get(session_id)
        if old and not old.done():
            old.cancel()
        self.download_timers[session_id] = asyncio.create_task(self._download_timeout_watchdog(session_id))

    def _stop_download_timer(self, session_id: str):
        task = self.download_timers.pop(session_id, None)
        if task and not task.done():
            task.cancel()

    async def _download_timeout_watchdog(self, session_id: str):
        try:
            while True:
                us = self.waiting_users.get(session_id)
                if not us or us.get("stage") not in DOWNLOAD_STAGES:
                    self.download_timers.pop(session_id, None)
                    return
                if us.get("busy"):
                    await asyncio.sleep(5)
                    continue
                remain = us.get("expire", 0) - time.time()
                if remain > 0:
                    await asyncio.sleep(min(remain, 5))
                    continue
                self.waiting_users.pop(session_id, None)
                self.download_timers.pop(session_id, None)
                event = us.get("_event")
                if not event:
                    self.download_pending_recall.pop(session_id, None)
                    return
                keep_ids: List[Optional[int]] = [us.get("msg_id")]
                keep_ids.extend(us.get("list_msg_ids") or [])
                await self._recall_pending_except(event, keep_ids)
                if self.waiting_users.get(session_id) is not None:
                    return
                self.download_pending_recall.pop(session_id, None)
                try:
                    await event.send(
                        MessageChain(
                            [
                                Plain(
                                    "喵~ 已经 100 秒没有新的下载请求啦，喵先收工喵。\n"
                                    "中间消息已经收好，歌曲文件和列表给主人留着~\n"
                                    "还想下载的话，重新 /163下载 就好啦！"
                                )
                            ]
                        )
                    )
                except Exception as e:
                    logger.warning(f"CloudMusic163: download timeout end msg failed: {e!s}")
                return
        except asyncio.CancelledError:
            pass
        finally:
            if self.download_timers.get(session_id) is asyncio.current_task():
                self.download_timers.pop(session_id, None)

    # ═══════════════════════════ 帮助 ═══════════════════════════

    @filter.command("163help")
    async def help_handler(self, event: AstrMessageEvent):
        self._disable_llm(event)
        help_text = (
            "喵~ 主人欢迎回来！这里是您的点歌猫娘增强版~\n"
            "================================\n"
            "\n"
            "【点歌】\n"
            "  /点歌 <关键词>     搜歌曲 / 歌手\n"
            "  /163music <关键词> 同上\n"
            "  例：/点歌 Lemon\n"
            "\n"
            "【歌单下载】\n"
            "  /163下载              翻出主人的歌单仓库\n"
            "  /163下载 <歌单ID>     叼回指定歌单\n"
            "  /163下载 <分享链接>   直接贴链接也可以\n"
            "  /163下载 <关键词>     搜歌手或歌曲下载\n"
            "\n"
            "【翻页与选择】\n"
            "  点歌：回复数字选一首（全局编号）\n"
            "  下载：回复数字可多个，如 1 2 3\n"
            "  p2 或 /p2      翻到第 2 页\n"
            "  回复 *         收爪休息\n"
            "  点歌 1 分 50 秒、下载 100 秒没新操作会自动清理\n"
            "\n"
            "【后台自动匹配 API（新增）】\n"
            "  /163api            查看当前匹配到的 API 源\n"
            "  /163api match      重新探测所有候选源\n"
            "  /163api list       查看候选源列表\n"
            "  /163api set <地址> 手动指定 API 地址\n"
            "\n"
            "【一键部署 API 后端（新增）】\n"
            "  /163git            自动 git clone + 启动后端服务\n"
            "  /163git status     查看部署/运行状态\n"
            "  /163git update     更新已部署的后端\n"
            "  /163git stop       停止本插件启动的后端\n"
            "  （需管理员，且需在配置中开启 auto_deploy_backend）\n"
            "\n"
            "【登录】\n"
            "  /login     扫码登录（管理员）\n"
            "  /logins    查看登录状态（管理员）\n"
            "\n"
            "【小贴士】\n"
            "  · 点歌会同时发文件和语音；文件发不出去时补发播放链接。\n"
            "  · 默认叼「超清母带」，VIP 不够时自动降级。\n"
            "  · 下载的歌会内嵌封面、歌名、歌手、歌词。\n"
            "  · 直接发网易云分享链接会自动识别喵。\n"
            "================================\n"
            "随时叫本喵哦，主人~"
        )
        await event.send(MessageChain([Plain(help_text)]))

    # ═══════════════════════════ 点歌 ═══════════════════════════

    @filter.command("163music")
    async def cmd_handler(self, event: AstrMessageEvent, keyword: str = ""):
        await self._handle_music_request(event, keyword)

    @filter.command("点歌")
    async def diange_handler(self, event: AstrMessageEvent, keyword: str = ""):
        await self._handle_music_request(event, keyword)

    async def _handle_music_request(self, event: AstrMessageEvent, keyword: str = ""):
        self._disable_llm(event)
        logger.info(f"CloudMusic163: music request, keyword={keyword!r}")
        if not keyword.strip():
            await event.send(
                MessageChain(
                    [Plain("喵呜~ 主人想让本喵放什么歌呀？比如：\n  /点歌 Lemon\n  /163music Lemon")]
                )
            )
            return
        await self.ask_search_type(event, keyword.strip())

    async def ask_search_type(self, event: AstrMessageEvent, keyword: str):
        session_id = event.get_session_id()
        self._stop_song_timer(session_id)
        text = (
            f"喵~ 主人想听「{keyword}」呀！本喵的耳朵唰地竖起来了！\n"
            "要怎么去找呢？回复数字告诉喵：\n"
            "  1. 搜歌曲（去唱片堆里刨一刨）\n"
            "  2. 搜歌手（竖起胡须闻一闻）"
        )
        msg_id = await self._send_track(event, MessageChain([Plain(text)]))
        self.waiting_users[session_id] = {
            "stage": "type",
            "keyword": keyword,
            "expire": time.time() + POINT_SONG_IDLE_SECONDS,
            "msg_id": msg_id,
            "_event": event,
        }
        self._start_song_timer(session_id)

    async def search_songs_and_show(self, event: AstrMessageEvent, keyword: str):
        try:
            songs = await self.api.search_songs(keyword, self._search_limit())
        except ApiError as e:
            await self._reply_api_error(event, e)
            return
        except Exception as e:
            logger.error(f"CloudMusic163: search songs error: {e!s}")
            await event.send(MessageChain([Plain("呜喵…本喵和音乐服务器的线断掉了…稍后再试嘛~")]))
            return
        if not songs:
            await event.send(
                MessageChain(
                    [Plain(f"呜…本喵把唱片堆都刨遍了，也没找到「{keyword}」这首歌喵…\n是不是名字打错了呀？")]
                )
            )
            return
        await self._show_song_list(event, songs, f"「{keyword}」的歌，本喵都叼回来啦", page=1)

    async def search_artists_and_show(self, event: AstrMessageEvent, keyword: str):
        try:
            artists = await self.api.search_artists(keyword, self._search_limit())
        except ApiError as e:
            await self._reply_api_error(event, e)
            return
        except Exception as e:
            logger.error(f"CloudMusic163: search artists error: {e!s}")
            await event.send(MessageChain([Plain("呜喵…本喵和音乐服务器的线断掉了…稍后再试嘛~")]))
            return
        if not artists:
            await event.send(
                MessageChain([Plain(f"呜…本喵闻遍了整个院子，也没找到「{keyword}」这位歌手喵…")])
            )
            return
        lines = [f"闻着味儿找到 {len(artists)} 位歌手喵！主人想听谁家的歌？"]
        for i, ar in enumerate(artists, 1):
            lines.append(f"  {i}. {self._artist_line(ar)}".rstrip())
        msg_id = await self._send_track(event, MessageChain([Plain("\n".join(lines))]))
        session_id = event.get_session_id()
        self.waiting_users[session_id] = {
            "stage": "artist",
            "artists": artists,
            "expire": time.time() + POINT_SONG_IDLE_SECONDS,
            "msg_id": msg_id,
            "_event": event,
        }
        self._start_song_timer(session_id)

    async def show_artist_top_songs(self, event: AstrMessageEvent, artist: Dict[str, Any]):
        artist_id = artist.get("id")
        artist_name = artist.get("name", "")
        try:
            songs = await self.api.get_artist_top_songs(artist_id, self._search_limit())
        except Exception as e:
            logger.error(f"CloudMusic163: top songs error: {e!s}")
            await event.send(MessageChain([Plain("呜喵…本喵去叼热门歌曲的路上滑了一跤…再试一次嘛~")]))
            return
        if not songs:
            await event.send(MessageChain([Plain(f"呜喵…「{artist_name}」还没把歌唱给本喵听过喵…")]))
            return
        await self._show_song_list(event, songs, f"「{artist_name}」的拿手好歌，都排好队啦", page=1)

    async def _show_song_list(
        self, event: AstrMessageEvent, items: List[Dict[str, Any]], header: str, page: int = 1
    ):
        session_id = event.get_session_id()
        prev_us = self.waiting_users.get(session_id) or {}
        list_msg_ids = list(prev_us.get("list_msg_ids") or [])
        self.waiting_users[session_id] = {
            "stage": "song",
            "items": items,
            "title": header,
            "page": page,
            "expire": time.time() + POINT_SONG_IDLE_SECONDS,
            "msg_id": None,
            "list_msg_ids": list_msg_ids,
            "_event": event,
        }
        self._start_song_timer(session_id)
        await self._render_list_page(event, session_id)

    async def _render_list_page(self, event: AstrMessageEvent, session_id: str):
        us = self.waiting_users.get(session_id)
        if not us:
            return
        items = us.get("items") or []
        title = (us.get("title") or "歌曲列表").strip()
        page = us.get("page", 1)
        page_size = self._page_size()
        total = len(items)
        total_pages = max(1, (total + page_size - 1) // page_size)
        page = min(max(1, page), total_pages)
        start = (page - 1) * page_size
        end = min(start + page_size, total)
        select_hint = (
            "爪爪回复数字下载（可多个，如 1 2 3）"
            if us.get("stage") == "track"
            else "爪爪回复数字点歌（一次一首）"
        )
        lines = [
            f"{title} · 共 {total} 首",
            f"第 {page}/{total_pages} 页 · 第 {start + 1}-{end} 首",
            select_hint,
            "p2 或 /p2 翻页 · 回复 * 让本喵收工",
        ]
        for i, song in enumerate(items[start:end], start + 1):
            dur_ms = self._song_duration(song)
            dur_str = f"{dur_ms // 60000}:{(dur_ms % 60000) // 1000:02d}" if dur_ms else ""
            line = f"  {i}. {song.get('name', '')}"
            artists = self._song_artists(song)
            if artists:
                line += f" - {artists}"
            if dur_str:
                line += f" [{dur_str}]"
            lines.append(line)
        chain = MessageChain([Plain("\n".join(lines))])
        if us.get("stage") == "track":
            msg_id = await self._send_download_msg(event, chain)
        else:
            msg_id = await self._send_track(event, chain)
            if msg_id:
                us.setdefault("list_msg_ids", []).append(int(msg_id))
        us["page"] = page
        us["msg_id"] = msg_id

    # ═══════════════════════════ 数字 / 翻页 / 取消 ═══════════════════════════

    @filter.regex(r"^[/／]?\s*[pP]\s*\d+$", priority=1000)
    async def page_handler(self, event: AstrMessageEvent):
        text = self._get_plain_text(event)
        m = re.match(r"^[/／]?\s*[pP]\s*(\d+)$", text)
        if not m:
            return
        session_id = event.get_session_id()
        if session_id not in self.waiting_users:
            return
        us = self.waiting_users[session_id]
        if time.time() > us.get("expire", 0):
            return
        self._disable_llm(event)
        stage = us.get("stage")
        page = max(1, int(m.group(1)))
        if stage in ("song", "track"):
            us["page"] = page
            if stage == "song":
                us["expire"] = time.time() + POINT_SONG_IDLE_SECONDS
                self._start_song_timer(session_id)
            else:
                us["expire"] = time.time() + DOWNLOAD_IDLE_SECONDS
                us["busy"] = False
            self._track_user_message(event)
            await self._render_list_page(event, session_id)
            if stage == "track":
                self._start_download_timer(session_id)

    @filter.regex(r"^[\d\s,，]+$", priority=999)
    async def number_selection_handler(self, event: AstrMessageEvent):
        session_id = event.get_session_id()
        if session_id not in self.waiting_users:
            return
        us = self.waiting_users[session_id]
        if time.time() > us.get("expire", 0):
            return
        if us.get("busy"):
            return
        self._disable_llm(event)
        nums = [int(n) for n in re.findall(r"\d+", self._get_plain_text(event))]
        if not nums:
            return
        stage = us.get("stage", "song")

        if stage == "type":
            num = nums[0]
            if num not in (1, 2):
                return
            event.stop_event()
            self._stop_song_timer(session_id)
            self.waiting_users.pop(session_id, None)
            if num == 1:
                await self.search_songs_and_show(event, us["keyword"])
            else:
                await self.search_artists_and_show(event, us["keyword"])
            await self._recall(event, us.get("msg_id"))
            await self._recall_user_message(event)
            return

        if stage == "artist":
            num = nums[0]
            artists = us.get("artists") or []
            if not (1 <= num <= len(artists)):
                return
            event.stop_event()
            self._stop_song_timer(session_id)
            self.waiting_users.pop(session_id, None)
            await self.show_artist_top_songs(event, artists[num - 1])
            await self._recall(event, us.get("msg_id"))
            await self._recall_user_message(event)
            return

        if stage == "song":
            songs = us.get("items") or []
            num = nums[0]
            if not (1 <= num <= len(songs)):
                return
            event.stop_event()
            self._stop_song_timer(session_id)
            self.waiting_users.pop(session_id, None)
            await self._play_selected_songs(event, songs, [num], us)
            return

        if stage == "dl_type":
            num = nums[0]
            if num not in (1, 2):
                return
            event.stop_event()
            keyword = us.get("keyword", "")
            self._stop_download_timer(session_id)
            self.waiting_users.pop(session_id, None)
            if num == 1:
                await self._show_download_artists(event, keyword)
            else:
                await self._show_download_songs(event, keyword)
            await self._recall(event, us.get("msg_id"))
            await self._recall_user_message(event)
            return

        if stage == "dl_artist":
            num = nums[0]
            artists = us.get("artists") or []
            if not (1 <= num <= len(artists)):
                return
            event.stop_event()
            self._stop_download_timer(session_id)
            self.waiting_users.pop(session_id, None)
            await self._start_download_artist_tracks(event, artists[num - 1])
            await self._recall(event, us.get("msg_id"))
            await self._recall_user_message(event)
            return

        if stage == "playlist":
            num = nums[0]
            playlists = us.get("playlists") or []
            if not (1 <= num <= len(playlists)):
                return
            event.stop_event()
            self._stop_download_timer(session_id)
            self.waiting_users.pop(session_id, None)
            self._track_user_message(event)
            pl = playlists[num - 1]
            await self.show_playlist_tracks(event, pl.get("id"), pl.get("name", ""))
            return

        if stage == "track":
            tracks = us.get("items") or []
            event.stop_event()
            self._track_user_message(event)
            us["busy"] = True
            us["expire"] = time.time() + DOWNLOAD_IDLE_SECONDS
            self._stop_download_timer(session_id)
            try:
                for num in nums:
                    if 1 <= num <= len(tracks):
                        await self.download_selected_track(event, tracks, num)
            finally:
                if self.waiting_users.get(session_id) is us:
                    us["busy"] = False
                    us["expire"] = time.time() + DOWNLOAD_IDLE_SECONDS
                    self._start_download_timer(session_id)
            return

    @filter.regex(r"^\*$", priority=999)
    async def cancel_selection_handler(self, event: AstrMessageEvent):
        session_id = event.get_session_id()
        if session_id not in self.waiting_users:
            return
        us = self.waiting_users[session_id]
        if time.time() > us.get("expire", 0):
            return
        self._disable_llm(event)
        self._stop_song_timer(session_id)
        self._stop_download_timer(session_id)
        self.waiting_users.pop(session_id, None)
        list_msg_ids = list(us.get("list_msg_ids") or [])
        if not list_msg_ids and us.get("msg_id"):
            list_msg_ids = [us.get("msg_id")]
        await self._recall_ids(event, list_msg_ids)
        await self._recall_all_pending(event)
        await self._recall_user_message(event)
        await event.send(MessageChain([Plain("好啦~ 本喵收爪下班，蜷回猫窝啦~ 想听歌随时叫喵哦！")]))

    @filter.event_message_type(filter.EventMessageType.ALL, priority=-1)
    async def llm_guard_handler(self, event: AstrMessageEvent):
        """点歌/下载会话进行中时，拦截所有未匹配消息，避免误触 LLM。"""
        session_id = event.get_session_id()
        us = self.waiting_users.get(session_id)
        if not us:
            return
        if time.time() > us.get("expire", 0):
            return
        self._disable_llm(event)

    # ═══════════════════════════ 下载 ═══════════════════════════

    @filter.command("163下载")
    async def download_handler(self, event: AstrMessageEvent, playlist_id: str = ""):
        self._disable_llm(event)
        session_id = event.get_session_id()
        self._stop_song_timer(session_id)
        self._stop_download_timer(session_id)
        self.waiting_users.pop(session_id, None)
        self.download_pending_recall.pop(session_id, None)

        raw = self._get_plain_text(event)
        raw = re.sub(r"^[/!！]?163下载\s*", "", raw).strip()
        if not raw:
            raw = (playlist_id or "").strip()
        logger.info(f"CloudMusic163: /163下载, raw={raw!r}")

        if not self.config.get("cookie"):
            await event.send(
                MessageChain(
                    [Plain("呜喵…歌单仓库的门没登录打不开喵…\n主人先 /login 扫码登录一下好不好嘛？")]
                )
            )
            return
        if not raw:
            await self.show_user_playlists(event)
            return
        pid = self._extract_playlist_id(raw)
        if pid is not None:
            await self.show_playlist_tracks(event, pid, "")
            return
        await self._start_download_search(event, raw)

    @staticmethod
    def _extract_playlist_id(text: str) -> Optional[int]:
        if not text:
            return None
        s = text.strip()
        if s.isdigit():
            return int(s)
        m = re.search(r"[?&]id=(\d+)", s)
        if not m:
            m = re.search(r"playlist[/=](\d+)", s)
        if m:
            return int(m.group(1))
        return None

    async def _start_download_search(self, event: AstrMessageEvent, keyword: str):
        self._track_user_message(event)
        text = (
            f"喵~ 主人想把「{keyword}」抱回家呀！\n"
            "回复数字告诉本喵去哪里找：\n"
            "  1. 搜歌手（竖起胡须闻一闻）\n"
            "  2. 搜歌曲（去唱片堆里刨一刨）"
        )
        msg_id = await self._send_download_msg(event, MessageChain([Plain(text)]))
        session_id = event.get_session_id()
        self.waiting_users[session_id] = {
            "stage": "dl_type",
            "keyword": keyword,
            "expire": time.time() + DOWNLOAD_IDLE_SECONDS,
            "busy": False,
            "msg_id": msg_id,
            "_event": event,
        }
        self._start_download_timer(session_id)

    async def _show_download_artists(self, event: AstrMessageEvent, keyword: str):
        try:
            artists = await self.api.search_artists(keyword, self._search_limit())
        except Exception as e:
            logger.error(f"CloudMusic163: search artists error: {e!s}")
            await event.send(MessageChain([Plain("呜喵…本喵闻歌手的时候出了点岔子…稍后再试嘛~")]))
            return
        if not artists:
            await event.send(MessageChain([Plain(f"呜喵…本喵没闻到「{keyword}」这位歌手的味道喵…")]))
            return
        self._track_user_message(event)
        lines = [f"闻着味儿找到 {len(artists)} 位歌手喵！主人要把谁家的歌抱回家？"]
        for i, ar in enumerate(artists, 1):
            lines.append(f"  {i}. {self._artist_line(ar)}".rstrip())
        lines.append("\n回复 * 本喵就收爪停下喵~")
        msg_id = await self._send_download_msg(event, MessageChain([Plain("\n".join(lines))]))
        session_id = event.get_session_id()
        self.waiting_users[session_id] = {
            "stage": "dl_artist",
            "artists": artists,
            "expire": time.time() + DOWNLOAD_IDLE_SECONDS,
            "busy": False,
            "msg_id": msg_id,
            "_event": event,
        }
        self._start_download_timer(session_id)

    async def _show_download_songs(self, event: AstrMessageEvent, keyword: str):
        try:
            songs = await self.api.search_songs(keyword, self._search_limit())
        except Exception as e:
            logger.error(f"CloudMusic163: search songs error: {e!s}")
            await event.send(MessageChain([Plain("呜喵…本喵刨歌曲堆的时候出了点岔子…稍后再试嘛~")]))
            return
        if not songs:
            await event.send(MessageChain([Plain(f"呜喵…本喵没刨到「{keyword}」相关的歌喵…")]))
            return
        await self._enter_download_tracks(event, songs, f"「{keyword}」的歌，本喵刨出来了")

    async def _start_download_artist_tracks(self, event: AstrMessageEvent, artist: Dict[str, Any]):
        try:
            songs = await self.api.get_artist_top_songs(artist.get("id"), self._search_limit())
        except Exception as e:
            logger.error(f"CloudMusic163: top songs error: {e!s}")
            await event.send(MessageChain([Plain("呜喵…本喵去叼热门歌曲的路上滑了一跤…再试一次嘛~")]))
            return
        if not songs:
            await event.send(
                MessageChain([Plain(f"呜喵…「{artist.get('name', '')}」还没把歌唱给本喵听过喵…")])
            )
            return
        await self._enter_download_tracks(event, songs, f"「{artist.get('name', '')}」的拿手好歌")

    async def _enter_download_tracks(self, event: AstrMessageEvent, tracks: List[Dict[str, Any]], title: str):
        session_id = event.get_session_id()
        self._track_user_message(event)
        self.waiting_users[session_id] = {
            "stage": "track",
            "items": tracks,
            "title": title,
            "page": 1,
            "expire": time.time() + DOWNLOAD_IDLE_SECONDS,
            "busy": False,
            "msg_id": None,
            "_event": event,
        }
        await self._render_list_page(event, session_id)
        self._start_download_timer(session_id)

    async def show_user_playlists(self, event: AstrMessageEvent):
        cookie = self.config.get("cookie", "")
        try:
            status = await self.api.login_status(cookie)
            profile = (status.get("data") or {}).get("profile")
            if not profile or not profile.get("userId"):
                await event.send(MessageChain([Plain("呜喵…登录失效了喵…主人再 /login 扫一次好不好嘛？")]))
                return
            playlists = await self.api.get_user_playlists(profile["userId"], cookie, limit=50)
        except Exception as e:
            logger.error(f"CloudMusic163: user playlists error: {e!s}")
            await event.send(MessageChain([Plain("呜喵…本喵翻歌单仓库时被门夹了爪爪…稍后再试嘛~")]))
            return
        if not playlists:
            await event.send(MessageChain([Plain("喵呜~ 主人的歌单仓库空空如也，连一颗猫粮都翻不出来喵…")]))
            return
        self._track_user_message(event)
        lines = [f"喵呜~ 主人的歌单小仓库里有 {len(playlists)} 个歌单喵！回复数字让本喵去叼~"]
        for i, pl in enumerate(playlists, 1):
            lines.append(f"  {i}. {pl.get('name', '未命名歌单')}（{pl.get('trackCount', 0)} 首）")
        lines.append("\n回复 * 本喵就收爪停下喵~")
        msg_id = await self._send_download_msg(event, MessageChain([Plain("\n".join(lines))]))
        session_id = event.get_session_id()
        self.waiting_users[session_id] = {
            "stage": "playlist",
            "playlists": playlists,
            "expire": time.time() + DOWNLOAD_IDLE_SECONDS,
            "busy": False,
            "msg_id": msg_id,
            "_event": event,
        }
        self._start_download_timer(session_id)

    async def show_playlist_tracks(self, event: AstrMessageEvent, playlist_id: int, playlist_name: str = ""):
        cookie = self.config.get("cookie", "")
        try:
            if not playlist_name:
                detail = await self.api.get_playlist_detail(playlist_id, cookie)
                playlist_name = (detail or {}).get("name") or f"歌单 {playlist_id}"
            tracks = await self.api.get_playlist_tracks(playlist_id, self._max_fetch(), cookie)
        except Exception as e:
            logger.error(f"CloudMusic163: playlist tracks error: {e!s}")
            await event.send(MessageChain([Plain("呜喵…本喵翻歌单的时候爪爪打滑了…稍后再试嘛~")]))
            return
        if not tracks:
            await event.send(MessageChain([Plain(f"呜喵…歌单「{playlist_name}」里空空的，没有能叼的歌喵…")]))
            return
        self._track_user_message(event)
        session_id = event.get_session_id()
        self.waiting_users[session_id] = {
            "stage": "track",
            "items": tracks,
            "title": f"歌单「{playlist_name}」",
            "page": 1,
            "expire": time.time() + DOWNLOAD_IDLE_SECONDS,
            "busy": False,
            "msg_id": None,
            "_event": event,
        }
        await self._render_list_page(event, session_id)
        self._start_download_timer(session_id)

    # ═══════════════════════════ 音频下载与标签 ═══════════════════════════

    @staticmethod
    def _metadata_args(title: str, artists: str, album: str, lyrics: str = "") -> List[str]:
        args = [
            "-metadata",
            f"title={title}",
            "-metadata",
            f"artist={artists}",
            "-metadata",
            f"album={album}",
        ]
        if lyrics:
            args.extend(["-metadata", f"lyrics={lyrics}"])
        return args

    async def _fetch_lyrics_for_embedding(self, song_id: int) -> str:
        try:
            data = await self.api.get_lyrics(song_id, self.config.get("cookie", ""))
        except Exception as e:
            logger.warning(f"CloudMusic163: get lyrics failed: {e!s}")
            return ""
        return media.lrc_from_lyric_payload(data)

    async def _embed_tags(
        self,
        audio_path: str,
        title: str,
        artists: str,
        album: str,
        cover_path: Optional[str],
        ext: str,
        lyrics: str = "",
    ) -> bool:
        if not self._ffmpeg_path:
            return False
        is_mp3 = ext.lower() == ".mp3"
        ffmpeg_lyrics = "" if (lyrics and is_mp3) else lyrics
        metadata_args = self._metadata_args(title, artists, album, ffmpeg_lyrics)

        if cover_path and os.path.isfile(cover_path):
            tagged_with_cover = audio_path + ".tagged_cover" + ext
            cmd_cover = [
                self._ffmpeg_path,
                "-i",
                audio_path,
                "-i",
                cover_path,
                "-map",
                "0:a",
                "-map",
                "1:v",
                "-c:a",
                "copy",
                "-c:v",
                "mjpeg",
            ]
            if is_mp3:
                cmd_cover += ["-id3v2_version", "3"]
            cmd_cover += [
                *metadata_args,
                "-metadata:s:v",
                "title=Album cover",
                "-metadata:s:v",
                "comment=Cover (front)",
                "-y",
                tagged_with_cover,
            ]
            try:
                process = await asyncio.create_subprocess_exec(
                    *cmd_cover, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
                )
                _, stderr = await process.communicate()
                if (
                    process.returncode == 0
                    and os.path.exists(tagged_with_cover)
                    and os.path.getsize(tagged_with_cover) > 0
                ):
                    os.replace(tagged_with_cover, audio_path)
                    if lyrics and is_mp3 and not media.write_mp3_uslt(audio_path, lyrics):
                        return False
                    return True
                err = stderr.decode(errors="ignore") if stderr else "unknown"
                logger.warning(f"CloudMusic163: cover embed failed: {err[:200]}")
                if os.path.exists(tagged_with_cover):
                    os.remove(tagged_with_cover)
            except Exception as e:
                logger.warning(f"CloudMusic163: cover embed error: {e!s}")

        tagged_text = audio_path + ".tagged_text" + ext
        cmd_text = [self._ffmpeg_path, "-i", audio_path, *metadata_args, "-codec", "copy"]
        if is_mp3:
            cmd_text += ["-id3v2_version", "3"]
        cmd_text += ["-y", tagged_text]
        try:
            process = await asyncio.create_subprocess_exec(
                *cmd_text, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            _, stderr = await process.communicate()
            if process.returncode == 0 and os.path.exists(tagged_text) and os.path.getsize(tagged_text) > 0:
                os.replace(tagged_text, audio_path)
                if lyrics and is_mp3 and not media.write_mp3_uslt(audio_path, lyrics):
                    return False
                return True
            err = stderr.decode(errors="ignore") if stderr else "unknown"
            logger.warning(f"CloudMusic163: text tag failed: {err[:200]}")
        except Exception as e:
            logger.warning(f"CloudMusic163: text tag error: {e!s}")
        finally:
            try:
                if os.path.exists(tagged_text):
                    os.remove(tagged_text)
            except Exception:
                pass
        return False

    async def download_selected_track(self, event: AstrMessageEvent, tracks: List[Dict[str, Any]], num: int):
        if not (1 <= num <= len(tracks)):
            await self._send_download_msg(event, MessageChain([Plain(f"喵？列表里没有第 {num} 首喵…")]))
            return
        selected = tracks[num - 1]
        song_id = selected.get("id")
        if not song_id:
            await self._send_download_msg(event, MessageChain([Plain("呜喵…这首歌没有ID，本喵叼不动它喵…")]))
            return
        temp_original: Optional[str] = None
        temp_cover: Optional[str] = None
        try:
            song_details = await self.api.get_song_details(song_id)
            if not song_details:
                raise ValueError("无法获取歌曲详细信息。")
            audio_info = None
            try:
                audio_info = await self.api.get_audio_url(song_id, "standard", self.config.get("cookie", ""))
            except Exception as e:
                logger.warning(f"CloudMusic163: get_audio_url error: {e!s}")
            if not audio_info or not audio_info.get("url"):
                await self._send_download_msg(
                    event, MessageChain([Plain(f"喵~ 第 {num} 首暂时叼不到链接…本喵先跳过它啦~")])
                )
                return
            audio_url = audio_info["url"]
            title = song_details.get("name", "")
            artists = self._song_artists(song_details)
            album = self._song_album(song_details)
            cover_url = (song_details.get("al") or {}).get("picUrl", "")
            ext = os.path.splitext(urllib.parse.urlparse(audio_url).path)[1] or ".mp3"
            temp_original = os.path.join(self.temp_dir, f"{song_id}_{int(time.time())}{ext}")
            await self._send_download_msg(
                event, MessageChain([Plain(f"正在下载第 {num} 首：{title}\n请稍等一下喵~")])
            )
            if not await self.api.download_audio(audio_url, temp_original):
                await self._send_download_msg(event, MessageChain([Plain(f"呜喵…第 {num} 首搬运失败了…")]))
                return
            if cover_url and self._ffmpeg_path:
                try:
                    cover_bytes = await self.api.download_image(cover_url)
                    if cover_bytes:
                        temp_cover = os.path.join(self.temp_dir, f"{song_id}_{int(time.time())}_cover.jpg")
                        with open(temp_cover, "wb") as f:
                            f.write(cover_bytes)
                except Exception as e:
                    logger.warning(f"CloudMusic163: cover download failed: {e!s}")
                    temp_cover = None
            lyrics = await self._fetch_lyrics_for_embedding(song_id)
            tagged = await self._embed_tags(temp_original, title, artists, album, temp_cover, ext, lyrics)
            file_name = f"{title} - {artists}{ext}"
            try:
                await event.send(MessageChain([File(file=temp_original, name=file_name)]))
                lyrics_note = "（歌词已内嵌）" if (lyrics and tagged) else ""
                await self._send_download_msg(
                    event,
                    MessageChain(
                        [Plain(f"第 {num} 首完成：{title} - {artists}\n文件已发送喵~{lyrics_note}")]
                    ),
                )
            except Exception as e:
                logger.warning(f"CloudMusic163: send file failed: {e!s}")
                await self._send_download_msg(
                    event, MessageChain([Plain(f"呜喵…第 {num} 首文件递不出去…可能被群门口的门卫拦住了喵…")])
                )
        except Exception as e:
            logger.error(f"CloudMusic163: download failed: {e!s}", exc_info=True)
            await self._send_download_msg(
                event,
                MessageChain([Plain(f"呜…搬运第 {num} 首的时候摔了个跟头喵…({type(e).__name__}: {e!s})")]),
            )
        finally:
            for fpath in (temp_original, temp_cover):
                if fpath and os.path.exists(fpath):
                    try:
                        os.remove(fpath)
                    except Exception:
                        pass

    async def _play_selected_songs(
        self, event: AstrMessageEvent, songs: List[Dict[str, Any]], nums: List[int], us: Dict[str, Any]
    ):
        user_msg_id = self._get_event_message_id(event)
        recall_ids: List[Optional[int]] = list(us.get("list_msg_ids") or [])
        if not recall_ids and us.get("msg_id"):
            recall_ids.append(us.get("msg_id"))
        results = []
        carry_msg_id: Optional[int] = None
        if len(nums) > 1:
            carry_msg_id = await self._send_track(
                event,
                MessageChain(
                    [
                        Plain(
                            f"喵呜~ 主人一口气点了 {len(nums)} 首！本喵一趟只能叼一只，\n"
                            "现在开始来回跑腿，主人摸摸头等一等嘛~"
                        )
                    ]
                ),
            )
        for num in nums:
            result = await self._play_one_song(event, songs, num)
            results.append(result)
            recall_ids.extend(result["recall"])
        pending = self.download_pending_recall.pop(event.get_session_id(), [])
        recall_ids.extend(pending)
        recall_ids.append(user_msg_id)
        if carry_msg_id:
            recall_ids.append(carry_msg_id)
        await self._recall_ids(event, recall_ids)
        sent = [r for r in results if r["ok"]]
        if sent:
            lines = ["全部叼完啦！这次的战利品喵："]
            for idx, r in enumerate(results, 1):
                note = f" {r['note']}" if r["note"] else ""
                lines.append(f"  {idx}. {r['title']}{note}")
            lines.append("本喵开心得原地咕噜咕噜~")
            await event.send(MessageChain([Plain("\n".join(lines))]))
        else:
            await event.send(
                MessageChain(
                    [Plain("呜喵…这次一件战利品都没叼回来…可能被群限制了，稍后再放本喵出门一趟好不好？")]
                )
            )

    async def _play_one_song(
        self, event: AstrMessageEvent, songs: List[Dict[str, Any]], num: int
    ) -> Dict[str, Any]:
        recall_mids: List[Optional[int]] = []
        selected = songs[num - 1]
        song_id = selected.get("id")
        title_guess = selected.get("name") or f"第 {num} 首"

        def _result(title: str, note: str, ok: bool) -> Dict[str, Any]:
            return {"title": title, "recall": recall_mids, "note": note, "ok": ok}

        if not song_id:
            return _result(title_guess, "（找不到ID，本喵叼不动喵）", False)
        temp_original: Optional[str] = None
        temp_wav: Optional[str] = None
        try:
            song_details = await self.api.get_song_details(song_id)
            if not song_details:
                raise ValueError("无法获取歌曲详细信息。")
            quality_chain = await self._quality_chain()
            audio_info = None
            for q in quality_chain:
                try:
                    info = await self.api.get_audio_url(song_id, q, self.config.get("cookie", ""))
                except Exception as e:
                    logger.warning(f"CloudMusic163: get_audio_url({q}) error: {e!s}")
                    continue
                if info and info.get("url"):
                    audio_info = info
                    break
            if not audio_info:
                return _result(title_guess, "（拿不到链接，空手而归喵）", False)
            audio_url = audio_info["url"]
            title = song_details.get("name", "")
            artists = self._song_artists(song_details)
            album = self._song_album(song_details)
            cover_url = (song_details.get("al") or {}).get("picUrl", "")
            duration_ms = self._song_duration(song_details)
            dur_str = f"{duration_ms // 60000}:{(duration_ms % 60000) // 1000:02d}"
            display = f"{title} - {artists}".rstrip(" -")
            ext = os.path.splitext(urllib.parse.urlparse(audio_url).path)[1] or ".mp3"
            temp_original = os.path.join(self.temp_dir, f"{song_id}_{int(time.time())}{ext}")
            dl_msg_id = await self._send_track(
                event,
                MessageChain([Plain(f"喵~ 本喵去叼第 {num} 首「{title}」了，尾巴摇啊摇，稍等一下下喵~")]),
            )
            recall_mids.append(dl_msg_id)
            if not await self.api.download_audio(audio_url, temp_original):
                return _result(display, "（搬运失败了喵 T_T）", False)
            voice_note = ""
            if not self._ffmpeg_path:
                voice_note = "（没找到 ffmpeg，只叼得动文件喵）"
            else:
                temp_wav = os.path.join(self.temp_dir, f"{song_id}_{int(time.time())}.wav")
                convert_cmd = [
                    self._ffmpeg_path,
                    "-i",
                    temp_original,
                    "-vn",
                    "-ac",
                    "1",
                    "-ar",
                    "24000",
                    "-acodec",
                    "pcm_s16le",
                    "-sample_fmt",
                    "s16",
                    "-af",
                    "loudnorm=I=-16:TP=-1.5:LRA=11",
                    "-y",
                    temp_wav,
                ]
                process = await asyncio.create_subprocess_exec(
                    *convert_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
                )
                await process.communicate()
                if process.returncode != 0:
                    logger.error("CloudMusic163: ffmpeg convert failed")
                    temp_wav = None
                    voice_note = "（语音没磨好，只有文件喵）"
            info_msg_id = await self._send_song_with_cover(
                event,
                num,
                title,
                artists,
                album,
                dur_str,
                cover_url,
                audio_info.get("level", self.config.get("quality", "")),
            )
            recall_mids.append(info_msg_id)
            file_sent = False
            file_name = f"{title} - {artists}{ext}"
            for attempt in (1, 2):
                try:
                    await event.send(MessageChain([File(file=temp_original, name=file_name)]))
                    file_sent = True
                    break
                except Exception as e:
                    logger.warning(f"CloudMusic163: send file failed (attempt {attempt}): {e!s}")
                    if attempt == 1:
                        try:
                            if temp_original and os.path.exists(temp_original):
                                os.remove(temp_original)
                        except Exception:
                            pass
                        temp_original = os.path.join(
                            self.temp_dir, f"{song_id}_{int(time.time())}_retry{ext}"
                        )
                        if await self.api.download_audio(audio_url, temp_original):
                            await self._embed_tags(temp_original, title, artists, album, None, ext)
                        else:
                            break
            voice_sent = False
            if temp_wav and os.path.exists(temp_wav) and os.path.getsize(temp_wav) > 0:
                for attempt in (1, 2):
                    try:
                        await event.send(MessageChain([Record.fromFileSystem(temp_wav)]))
                        voice_sent = True
                        break
                    except Exception as e:
                        logger.error(f"CloudMusic163: Failed to send Record (attempt {attempt}): {e!s}")
            elif not file_sent and self._ffmpeg_path and temp_original and os.path.exists(temp_original):
                try:
                    temp_wav = os.path.join(self.temp_dir, f"{song_id}_{int(time.time())}_voice.wav")
                    fallback_cmd = [
                        self._ffmpeg_path,
                        "-i",
                        temp_original,
                        "-vn",
                        "-ac",
                        "1",
                        "-ar",
                        "24000",
                        "-acodec",
                        "pcm_s16le",
                        "-sample_fmt",
                        "s16",
                        "-y",
                        temp_wav,
                    ]
                    process = await asyncio.create_subprocess_exec(
                        *fallback_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
                    )
                    await process.communicate()
                    if process.returncode == 0 and os.path.exists(temp_wav) and os.path.getsize(temp_wav) > 0:
                        await event.send(MessageChain([Record.fromFileSystem(temp_wav)]))
                        voice_sent = True
                except Exception as e:
                    logger.error(f"CloudMusic163: Failed to convert fallback voice: {e!s}")
            link_sent = False
            if not file_sent:
                voice_status = "语音已经发出" if voice_sent else "语音也没能发出"
                try:
                    await event.send(
                        MessageChain(
                            [
                                Plain(
                                    f"「{display}」的文件没能递出去喵…\n"
                                    f"{voice_status}，主人可以先点播放链接听：\n"
                                    f"https://music.163.com/song?id={song_id}"
                                )
                            ]
                        )
                    )
                    link_sent = True
                except Exception as e:
                    logger.warning(f"CloudMusic163: send fallback link failed: {e!s}")
            if file_sent and voice_sent:
                note = ""
            elif file_sent:
                note = voice_note or "（语音没递出去，只有文件喵）"
            elif voice_sent and link_sent:
                note = "（文件没发出去，已发语音和播放链接喵）"
            elif link_sent:
                note = "（文件/语音没发出去，已发播放链接喵）"
            elif voice_sent:
                note = "（文件没发出去，只发了语音喵）"
            else:
                note = "（文件、语音和链接都没递出去喵 T_T）"
            return _result(display, note, file_sent or voice_sent or link_sent)
        except Exception as e:
            logger.error(f"CloudMusic163: play failed: {e!s}", exc_info=True)
            await event.send(
                MessageChain([Plain(f"呜…叼第 {num} 首的时候摔了一跤喵…({type(e).__name__}: {e!s})")])
            )
            return _result(title_guess, "（出错了，已跳过喵 T_T）", False)
        finally:
            for fpath in (temp_original, temp_wav):
                if fpath and os.path.exists(fpath):
                    try:
                        os.remove(fpath)
                    except Exception:
                        pass

    async def _send_song_with_cover(
        self,
        event: AstrMessageEvent,
        num: int,
        title: str,
        artists: str,
        album: str,
        dur_str: str,
        cover_url: str,
        level: str = "",
    ) -> Optional[int]:
        level_display = QUALITY_NAMES.get(level, level or "")
        detail_lines = [f"第 {num} 首 · {title}"]
        byline = "｜".join(part for part in (artists, album) if part)
        if byline:
            detail_lines.append(byline)
        meta_line = f"时长 {dur_str}"
        if level_display:
            meta_line += f"｜音质 {level_display}"
        detail_lines.append(meta_line)
        info_components: List[Any] = [Plain("\n".join(detail_lines))]
        image_data = await self.api.download_image(cover_url)
        if image_data:
            info_components.append(Image.fromBase64(base64.b64encode(image_data).decode()))
        return await self._send_track(event, MessageChain(info_components))

    # ═══════════════════════════ 登录 ═══════════════════════════

    @filter.command("login")
    async def login_handler(self, event: AstrMessageEvent):
        self._disable_llm(event)
        if not event.is_admin():
            await event.send(
                MessageChain([Plain("喵嗷！这是主人的专属铃铛喵！别人乱碰的话，本喵会炸毛的哦~")])
            )
            return
        if self._qr_task and not self._qr_task.done():
            self._qr_task.cancel()
        try:
            key = await self.api.qr_key()
            qrimg = await self.api.qr_create(key) if key else None
        except ApiError as e:
            await self._reply_api_error(event, e)
            return
        except Exception as e:
            logger.error(f"CloudMusic163: QR error: {e!s}")
            await event.send(MessageChain([Plain("呜喵…本喵没能画好二维码…再试一次好不好嘛？")]))
            return
        if not key or not qrimg:
            await event.send(MessageChain([Plain("呜喵…二维码生不出来…本喵的网络胡须好像打结了喵…")]))
            return
        b64 = qrimg.split(",", 1)[-1]
        await event.send(
            MessageChain(
                [
                    Plain("喵~ 请主人打开网易云音乐APP，扫一扫下面的二维码！\n扫完在手机上点「确认登录」喵~"),
                    Image.fromBase64(b64),
                ]
            )
        )
        self._qr_phase = "scanning"
        self._qr_task = asyncio.create_task(self._poll_qr(key, event))

    @filter.command("logins")
    async def login_status_handler(self, event: AstrMessageEvent):
        self._disable_llm(event)
        if not event.is_admin():
            await event.send(MessageChain([Plain("喵？登录状态只有主人能看喵~ 不给看不给看，哼喵~")]))
            return
        cookie = self.config.get("cookie", "")
        if not cookie:
            await event.send(
                MessageChain([Plain("本喵还没戴上项圈（未登录）喵…主人用 /login 扫一下好不好嘛？")])
            )
            return
        try:
            data = await self.api.login_status(cookie)
            profile = (data.get("data") or {}).get("profile")
            if profile:
                try:
                    vip_type = int(profile.get("vipType", 0) or 0)
                except (TypeError, ValueError):
                    vip_type = 0
                if vip_type == 110:
                    vip = "黑胶SVIP"
                elif vip_type == 10:
                    vip = "黑胶VIP"
                elif vip_type == 11:
                    vip = "试用黑胶VIP"
                elif vip_type > 0:
                    vip = f"VIP（vipType={vip_type}）"
                else:
                    vip = "普通账号"
                await event.send(
                    MessageChain(
                        [
                            Plain(
                                "咕噜咕噜~ 本喵登录着呢喵！\n"
                                f"  昵称：{profile.get('nickname', '未知')}\n"
                                f"  类型：{vip}"
                            )
                        ]
                    )
                )
            else:
                await event.send(MessageChain([Plain("呜喵…登录失效了喵…主人再 /login 扫一次好不好嘛？")]))
        except Exception as e:
            logger.error(f"CloudMusic163: login status error: {e!s}")
            await event.send(MessageChain([Plain("呜喵…本喵检查登录状态时打了个喷嚏…稍后再看看好不好嘛？")]))

    async def _poll_qr(self, key: str, event: AstrMessageEvent):
        last_code = None
        try:
            for _ in range(60):
                await asyncio.sleep(3)
                try:
                    res = await self.api.qr_check(key)
                except Exception as e:
                    logger.warning(f"CloudMusic163: qr_check error: {e!s}")
                    continue
                code = res.get("code")
                if code == 801:
                    pass
                elif code == 802:
                    if last_code != 802:
                        self._qr_phase = "confirmed"
                        await event.send(
                            MessageChain([Plain("喵！本喵看到主人扫到了！快在手机上点「确认登录」~")])
                        )
                elif code == 803:
                    cookie = res.get("cookie", "")
                    if cookie:
                        self.config["cookie"] = cookie
                        self._save_cookie(cookie)
                        self._save_config()
                    self._vip_cache = None
                    self._qr_phase = "success"
                    await event.send(
                        MessageChain([Plain("登录成功啦喵！以后想听什么歌，摇摇喵的铃铛就好啦~")])
                    )
                    return
                elif code == 800:
                    self._qr_phase = "expired"
                    await event.send(MessageChain([Plain("呜喵…二维码过期了喵…重新用 /login 画一张吧~")]))
                    return
                last_code = code
            self._qr_phase = "expired"
            await event.send(MessageChain([Plain("喵呜…等太久了，二维码过期了喵…重新 /login 一下吧~")]))
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"CloudMusic163: QR polling error: {e!s}")

    # ═══════════════════════════ API 自动匹配 ═══════════════════════════

    def _reply_api_hint(self) -> str:
        return (
            "主人可以用 /163api 查看或切换 API 源：\n"
            "  /163api match      重新探测所有候选源\n"
            "  /163api list       查看候选源\n"
            "  /163api set <地址> 手动指定地址\n"
            "也可以让本喵一键部署：/163git"
        )

    async def _reply_api_error(self, event: AstrMessageEvent, err: ApiError):
        await event.send(
            MessageChain([Plain(f"呜喵…本喵和音乐服务器的线断掉了喵…\n（{err}）\n{self._reply_api_hint()}")])
        )

    async def _show_api_status(self, event: AstrMessageEvent):
        active = self.pool.active_url or "（尚未匹配）"
        candidates = self.pool.candidates()
        lines = [f"喵~ 当前使用的 API 源：{active}", f"候选源共 {len(candidates)} 个："]
        for i, url in enumerate(candidates[:20], 1):
            mark = " ← 当前" if url == self.pool.active_url else ""
            lines.append(f"  {i}. {url}{mark}")
        lines.append("提示：/163api match 重新探测，/163api set <地址> 手动指定。")
        await event.send(MessageChain([Plain("\n".join(lines))]))

    @filter.command("163api")
    async def api_handler(self, event: AstrMessageEvent, arg: str = ""):
        self._disable_llm(event)
        if not event.is_admin():
            await event.send(MessageChain([Plain("喵？API 设置只有主人能动喵~")]))
            return
        raw = self._get_plain_text(event)
        raw = re.sub(r"^[/!！]?163api\s*", "", raw).strip()
        if not raw:
            raw = (arg or "").strip()
        sub = raw.split(maxsplit=1)
        cmd = sub[0].lower() if sub else ""

        if cmd in ("", "status", "状态"):
            await self._show_api_status(event)
            return
        if cmd in ("list", "列表"):
            candidates = self.pool.candidates()
            await event.send(
                MessageChain(
                    [Plain("候选 API 源：\n" + "\n".join(f"  {i}. {u}" for i, u in enumerate(candidates, 1)))]
                )
            )
            return
        if cmd in ("match", "匹配", "刷新"):
            await event.send(MessageChain([Plain("喵~ 本喵去挨个敲敲候选服务器的门…稍等一下下~")]))
            url = await self.pool.match(force=True)
            report = self.pool.probe_report()
            lines = ["探测结果喵："]
            for item in report:
                ok = "✅" if item["ok"] else "❌"
                lines.append(f"  {ok} {item['url']}（{item['note']}，{item['latency']}s）")
            if url:
                lines.append(f"\n选中：{url}")
            else:
                lines.append("\n全部候选源都不可用喵…试试 /163git 部署一个本地服务？")
            await event.send(MessageChain([Plain("\n".join(lines))]))
            return
        if cmd in ("set", "设置") and len(sub) > 1:
            url = sub[1].strip().rstrip("/")
            if "://" not in url:
                await event.send(
                    MessageChain(
                        [Plain("地址要带 http:// 或 https:// 喵~ 例如 /163api set http://127.0.0.1:3000")]
                    )
                )
                return
            self.config["api_url"] = url
            self._save_config()
            self.pool.build_candidates(self.config)
            await event.send(MessageChain([Plain(f"喵~ 已经把主 API 地址设为 {url}，本喵这就去探一探…")]))
            ok = await self.pool.match(force=True)
            await event.send(MessageChain([Plain(f"探测完成喵：{'可用 ✅' if ok else '不可用 ❌'} {url}")]))
            return
        await event.send(
            MessageChain(
                [Plain("用法喵：\n  /163api\n  /163api match\n  /163api list\n  /163api set <地址>")]
            )
        )

    # ═══════════════════════════ 一键 git 部署后端 ═══════════════════════════

    @filter.command("163git")
    async def git_handler(self, event: AstrMessageEvent, arg: str = ""):
        self._disable_llm(event)
        if not event.is_admin():
            await event.send(MessageChain([Plain("喵？部署后端只有主人能指挥喵~")]))
            return
        raw = self._get_plain_text(event)
        raw = re.sub(r"^[/!！]?163git\s*", "", raw).strip()
        if not raw:
            raw = (arg or "").strip()
        cmd = raw.lower()

        if cmd in ("status", "状态", "s"):
            await self._show_backend_status(event)
            return
        if cmd in ("stop", "停止"):
            ok, msg = await self.backend.stop()
            await event.send(MessageChain([Plain(("喵~ " if ok else "呜喵…") + msg)]))
            return
        if cmd in ("update", "更新"):
            await self._update_backend(event)
            return
        if cmd not in ("", "deploy", "部署"):
            await event.send(MessageChain([Plain("用法喵：/163git [status|update|stop]（不带参数即部署）")]))
            return

        if not self.config.get("auto_deploy_backend", False):
            await event.send(
                MessageChain(
                    [
                        Plain(
                            "喵…自动部署后端目前是关闭的喵。\n"
                            "请在插件配置里把「允许 /163git 自动部署后端」打开（auto_deploy_backend），\n"
                            "再让本喵跑一趟哦~\n"
                            "（本喵只会 git clone + npm install + 启动，不会执行 sudo 或改系统源）"
                        )
                    ]
                )
            )
            return

        await event.send(
            MessageChain(
                [
                    Plain(
                        "喵~ 本喵开始搭建音乐 API 后端啦！\n"
                        "流程：检测环境 → git clone（含加速镜像）→ 安装依赖 → 启动服务。\n"
                        "可能需要几分钟，本喵会随时汇报进度~"
                    )
                ]
            )
        )
        self._disable_llm(event)

        async def progress(text: str):
            try:
                await event.send(MessageChain([Plain(f"🐾 {text}")]))
            except Exception:
                pass

        try:
            ok, msg = await self.backend.deploy(self.http_session, progress)
        except Exception as e:
            logger.error(f"CloudMusic163: backend deploy error: {e!s}", exc_info=True)
            ok, msg = False, f"部署异常：{e!s}"
        if ok:
            self.pool.build_candidates(self.config)
            await self.pool.match(force=True)
            await event.send(
                MessageChain(
                    [
                        Plain(
                            f"喵！部署完成啦~ {msg}\n"
                            f"本喵已把它加入候选源并尝试匹配当前 API 源。\n"
                            f"可用 /163api 查看。"
                        )
                    ]
                )
            )
        else:
            await event.send(
                MessageChain(
                    [
                        Plain(
                            f"呜喵…部署没成功喵…\n（{msg}）\n"
                            f"可以 /163git status 看状态，或看日志：{self.backend.log_file}"
                        )
                    ]
                )
            )

    async def _show_backend_status(self, event: AstrMessageEvent):
        healthy = await self.backend.health(self.http_session)
        st = self.backend.status(healthy)
        lines = [
            "喵~ 音乐 API 后端状态：",
            f"  目录：{st['root']}",
            f"  端口：{st['port']}（{'占用中' if st['port_in_use'] else '空闲'}）",
            f"  已克隆：{'是' if st['cloned'] else '否'}　已装依赖：{'是' if st['installed'] else '否'}",
            f"  入口：{st['entry']}　PID：{st['pid'] or '无'}",
            f"  健康检查：{'可用 ✅' if healthy else '不可用 ❌'}",
            f"  git：{st['git'] or '未找到'}",
            f"  node：{st['node'] or '未找到'} {st['node_version']}",
            f"  npm：{st['npm'] or '未找到'}　pnpm：{st['pnpm'] or '未找到'}",
            f"  当前 API 源：{self.pool.active_url or '（尚未匹配）'}",
        ]
        await event.send(MessageChain([Plain("\n".join(lines))]))

    async def _update_backend(self, event: AstrMessageEvent):
        if not self.backend.is_cloned():
            await event.send(MessageChain([Plain("喵…还没部署过呢，直接 /163git 就好啦~")]))
            return
        await event.send(MessageChain([Plain("喵~ 本喵去拉最新代码…稍等~")]))
        ok, msg = await self.backend.update()
        await event.send(MessageChain([Plain(("喵~ " if ok else "呜喵…") + msg)]))

    # ═══════════════════════════ 链接自动解析 ═══════════════════════════

    @filter.regex(
        r"https?://[^\s]*?(music\.163\.com|163music\.com|163cn\.tv|163cn\.link|163\.lu)", priority=5
    )
    async def share_link_handler(self, event: AstrMessageEvent):
        if not self.config.get("auto_resolve", True):
            return
        text = self._get_plain_text(event)
        if text.startswith("/") or text.startswith("／"):
            return
        session_id = event.get_session_id()
        if session_id in self.waiting_users and time.time() <= self.waiting_users[session_id].get(
            "expire", 0
        ):
            return  # 会话进行中不抢答
        url = extract_share_url(text)
        if not url:
            return
        self._disable_llm(event)
        try:
            resolved = await self._resolve_share(url)
        except Exception as e:
            logger.warning(f"CloudMusic163: resolve link error: {e!s}")
            return
        if not resolved:
            return
        kind, target_id = resolved
        if kind == "song":
            event.stop_event()
            await self._play_song_by_id(event, target_id)
        elif kind == "playlist":
            event.stop_event()
            await self.show_playlist_tracks(event, target_id, "")
        elif kind == "album":
            event.stop_event()
            await self._show_album_tracks(event, target_id)

    async def _resolve_share(self, url: str) -> Optional[Tuple[str, int]]:
        """把分享链接解析成 (类型, id)。支持短链跳转。"""
        target = url
        host = urllib.parse.urlparse(url).netloc.lower()
        if any(h in host for h in _SHORT_LINK_HOSTS):
            target = await self._expand_short_link(url) or url
        parsed = urllib.parse.urlparse(target)
        qs = urllib.parse.parse_qs(parsed.query)

        def _first_id() -> Optional[int]:
            for key in ("id", "songId", "playlistId", "albumId"):
                if qs.get(key):
                    try:
                        return int(qs[key][0])
                    except (TypeError, ValueError):
                        continue
            return None

        path = parsed.path.lower()
        if "song" in path:
            sid = _first_id()
            return ("song", sid) if sid else None
        if "playlist" in path:
            pid = _first_id()
            return ("playlist", pid) if pid else None
        if "album" in path:
            aid = _first_id()
            return ("album", aid) if aid else None
        # 兜底：从整段文本里找 id
        m = re.search(r"(?:song|playlist|album)[/=](\d+)", target)
        if m:
            kind = re.search(r"(song|playlist|album)", target).group(1)
            return (kind, int(m.group(1)))
        return None

    async def _expand_short_link(self, url: str) -> Optional[str]:
        try:
            async with self.http_session.get(
                url,
                allow_redirects=True,
                timeout=aiohttp.ClientTimeout(total=8),
                headers={"User-Agent": USER_AGENT},
            ) as res:
                final = str(res.url)
                if re.search(r"(song|playlist|album)[/=]\d+", final):
                    return final
                body = await res.text()
                m = re.search(r"(https?://music\.163\.com/[^\s\"'<>]+)", body)
                if m:
                    return m.group(1)
        except Exception as e:
            logger.warning(f"CloudMusic163: expand short link failed: {e!s}")
        return None

    async def _play_song_by_id(self, event: AstrMessageEvent, song_id: int):
        try:
            song = await self.api.get_song_details(song_id)
        except Exception as e:
            logger.error(f"CloudMusic163: song detail error: {e!s}")
            await event.send(MessageChain([Plain("呜喵…本喵解析这首歌时出了点岔子…")]))
            return
        if not song:
            await event.send(MessageChain([Plain("呜喵…这首歌解析不出来喵…")]))
            return
        await self._play_selected_songs(event, [song], [1], {"_event": event})

    async def _show_album_tracks(self, event: AstrMessageEvent, album_id: int):
        try:
            tracks = await self.api.get_album_songs(album_id, self._max_fetch())
        except Exception as e:
            logger.error(f"CloudMusic163: album songs error: {e!s}")
            await event.send(MessageChain([Plain("呜喵…本喵翻专辑的时候爪爪打滑了…")]))
            return
        if not tracks:
            await event.send(MessageChain([Plain("呜喵…这张专辑里空空的喵…")]))
            return
        await self._enter_download_tracks(event, tracks, f"专辑 {album_id}")

    # ═══════════════════════════ 小工具 ═══════════════════════════

    @staticmethod
    def _song_artists(song: Dict[str, Any]) -> str:
        if song.get("artists"):
            return " / ".join(a.get("name", "") for a in song["artists"])
        return " / ".join(ar.get("name", "") for ar in (song.get("ar") or []))

    @staticmethod
    def _song_album(song: Dict[str, Any]) -> str:
        return (song.get("album") or song.get("al") or {}).get("name") or "未知专辑"

    @staticmethod
    def _song_duration(song: Dict[str, Any]) -> int:
        return song.get("duration") or song.get("dt") or 0

    @staticmethod
    def _artist_line(ar: Dict[str, Any]) -> str:
        alias = " / ".join(ar.get("alias") or [])
        music_size = ar.get("musicSize", 0)
        alias_str = f"（{alias}）" if alias else ""
        size_str = f"（{music_size} 首）" if music_size else ""
        return f"{ar.get('name', '')}{alias_str} {size_str}"
