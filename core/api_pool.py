"""api_pool —— 后台自动匹配的 music API（多源探测 + 择优 + 故障切换）。

背景（来自部署试错）：网易云 API 服务地址并不唯一——本机常见 3000/3001、
自建反代域名、以及少量公开镜像都可能可用；某一个源挂掉时，插件应当自动
切换到下一个可用源，而不是在报错里让用户手动改配置。

本模块提供：
    ApiPool       候选源探测、健康缓存、active 源维护、请求级故障切换
    NeteaseClient 基于 ApiPool 的网易云 HTTP 客户端（方法与经典点歌插件一致）
"""

from __future__ import annotations

import asyncio
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
from astrbot.api import logger

# 普通接口请求超时（秒）
API_TIMEOUT_SEC = 20
# 健康探测超时（秒），可由配置覆盖
DEFAULT_PROBE_TIMEOUT_SEC = 6
# 单次请求最多尝试的候选源数量
MAX_FAILOVER = 5
# 探测成功后的健康缓存时长（秒）
HEALTH_TTL_SEC = 300

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

ERR_MESSAGES = {
    301: "未登录或登录态已失效",
    400: "参数错误",
    402: "该曲需 VIP/会员才能播放",
    403: "请求被风控拒绝（403），可尝试给 API 服务配置 realIP 或随机中国 IP",
    404: "资源不存在或无版权",
    406: "需要登录，请先发送 /login",
    460: "IP 被风控（460 cheating），请给 API 服务配置 realIP 或 randomCNIP",
    502: "网易接口调用失败，请稍后重试",
    503: "请求过于频繁，请稍后再试",
    1101: "登录已过期，请重新 /login",
}

# 内置公共镜像兜底（可用性/安全性无保证，默认关闭，仅 enable_public_sources 时启用）
PUBLIC_SOURCES = [
    "http://iecoxe.top:3000",
]

# 本机默认端口候选（覆盖试错中出现过的 3000 端口占用、需换端口的情况）
LOCAL_PORTS = (3000, 3001, 3002)


class ApiError(Exception):
    """API 调用错误。``retryable`` 为 True 表示连接/超时/5xx 类错误，可故障切换。"""

    def __init__(self, message: str, *, code=None, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


def _opt_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _err_msg_for(code: Any, status: int = 0) -> str:
    code_num = _opt_int(code)
    if code_num is not None and code_num in ERR_MESSAGES:
        return ERR_MESSAGES[code_num]
    if status >= 500:
        return f"网易云 API 服务错误（HTTP {status}），请检查 API 服务"
    if status == 401:
        return "API 鉴权失败（401）"
    if status >= 400:
        return f"请求失败（HTTP {status}）"
    return "请求失败"


def _safe_url(url: str) -> str:
    """报错/日志用的安全 URL：去掉 query，避免 cookie 泄露。"""
    return str(url or "").split("?", 1)[0]


def _clean_cookie(cookie: str) -> str:
    if not cookie:
        return ""
    return "; ".join(part.strip() for part in cookie.split(";") if part.strip())


class ApiPool:
    """候选 API 源的探测与故障切换池。"""

    def __init__(self, session: aiohttp.ClientSession):
        self.session = session
        self.active_url: str = ""
        self._candidates: List[str] = []
        self._dead: Dict[str, float] = {}
        self._health: Dict[str, Tuple[float, bool, float]] = {}  # url -> (ts, ok, latency)
        self._lock = asyncio.Lock()
        self.probe_timeout = DEFAULT_PROBE_TIMEOUT_SEC
        self._last_probe_report: List[Dict[str, Any]] = []

    # ---------- 候选源 ----------

    def build_candidates(self, config: Dict[str, Any]) -> List[str]:
        """按优先级构建候选源列表：主地址 > 自定义源 > 本机默认端口 > 公共镜像。"""
        ordered: List[str] = []

        def add(url: str) -> None:
            url = str(url or "").strip().rstrip("/")
            if not url:
                return
            if "://" not in url:
                return
            if url not in ordered:
                ordered.append(url)

        add(config.get("api_url", ""))

        raw_sources = str(config.get("api_sources", "") or "")
        for line in raw_sources.replace(",", "\n").replace("，", "\n").splitlines():
            add(line.strip())

        port = self._int(config.get("backend_port"), 3000)
        for p in (port, *LOCAL_PORTS):
            add(f"http://127.0.0.1:{p}")
            add(f"http://localhost:{p}")

        if config.get("enable_public_sources"):
            for src in PUBLIC_SOURCES:
                add(src)

        self._candidates = ordered
        return ordered

    @staticmethod
    def _int(value: Any, default: int) -> int:
        v = _opt_int(value)
        return v if v is not None else default

    def candidates(self) -> List[str]:
        return list(self._candidates)

    # ---------- 探测 ----------

    async def probe(self, url: str, timeout: Optional[float] = None) -> Tuple[bool, str, float]:
        """探测单个源是否可用，返回 (是否可用, 说明, 延迟秒)。"""
        timeout = timeout or self.probe_timeout
        probe_url = f"{url}/search"
        params = {
            "keywords": "test",
            "limit": "1",
            "type": "1",
            "timestamp": str(int(time.time() * 1000)),
        }
        started = time.time()
        try:
            client_timeout = aiohttp.ClientTimeout(total=timeout)
            async with self.session.get(
                probe_url,
                params=params,
                timeout=client_timeout,
                headers={"User-Agent": USER_AGENT},
            ) as res:
                latency = time.time() - started
                if res.status >= 500:
                    return False, f"HTTP {res.status}", latency
                try:
                    data = await res.json(content_type=None)
                except Exception:
                    return False, f"返回非 JSON（HTTP {res.status}）", latency
                if not isinstance(data, dict):
                    return False, "返回格式异常", latency
                if res.status >= 400:
                    return False, data.get("msg") or f"HTTP {res.status}", latency
                code = _opt_int(data.get("code"))
                if code is not None and code not in (200,):
                    return False, ERR_MESSAGES.get(code, f"code={code}"), latency
                if "result" not in data and "songs" not in data:
                    return False, "响应缺少搜索数据", latency
                return True, "可用", latency
        except aiohttp.ClientConnectorError:
            return False, "无法连接", time.time() - started
        except (aiohttp.ClientError, asyncio.TimeoutError, TimeoutError) as e:
            return False, f"{type(e).__name__}", time.time() - started

    async def match(self, force: bool = False) -> Optional[str]:
        """并发探测全部候选源，选出第一个可用源作为 active。

        返回选中的 URL，全部不可用返回 None。``force=False`` 时优先复用缓存。
        """
        async with self._lock:
            if not self._candidates:
                return None

            if not force and self.active_url:
                cached = self._health.get(self.active_url)
                if cached and cached[1] and time.time() - cached[0] < HEALTH_TTL_SEC:
                    return self.active_url

            candidates = [c for c in self._candidates if self._dead.get(c, 0) < time.time()]
            if not candidates:
                self._dead.clear()
                candidates = list(self._candidates)

            results = await asyncio.gather(
                *(self._probe_cached(c) for c in candidates),
                return_exceptions=True,
            )
            report: List[Dict[str, Any]] = []
            chosen: Optional[str] = None
            # 保持候选顺序择优：第一个可用的即为 active
            for url, res in zip(candidates, results, strict=False):
                if isinstance(res, Exception):
                    ok, note, latency = False, type(res).__name__, 0.0
                else:
                    ok, note, latency = res
                report.append({"url": url, "ok": ok, "note": note, "latency": round(latency, 3)})
                if ok and chosen is None:
                    chosen = url
            self._last_probe_report = report
            self.active_url = chosen or ""
            if chosen:
                logger.info(f"CloudMusic163: API 自动匹配选中 {chosen}")
            else:
                logger.warning("CloudMusic163: 所有候选 API 源均不可用")
            return chosen

    async def _probe_cached(self, url: str) -> Tuple[bool, str, float]:
        cached = self._health.get(url)
        if cached and time.time() - cached[0] < HEALTH_TTL_SEC:
            return cached[1], "缓存", cached[2]
        ok, note, latency = await self.probe(url)
        self._health[url] = (time.time(), ok, latency)
        return ok, note, latency

    def _mark_dead(self, url: str) -> None:
        self._dead[url] = time.time() + 120
        self._health[url] = (time.time(), False, 0.0)
        if self.active_url == url:
            self.active_url = ""

    def probe_report(self) -> List[Dict[str, Any]]:
        return list(self._last_probe_report)

    # ---------- 请求（自动故障切换） ----------

    async def request(
        self,
        pathname: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        cookie: str = "",
    ) -> Dict[str, Any]:
        params = dict(params or {})
        cookie = _clean_cookie(cookie)
        if cookie:
            params["cookie"] = cookie

        if not self._candidates:
            raise ApiError(
                "未配置任何 API 源：请发送 /163api（自动匹配）或在配置中填写 api_url", retryable=True
            )

        candidates = await self._order_for_request()
        last_err: Optional[ApiError] = None
        tried = 0
        for url in candidates:
            tried += 1
            if tried > MAX_FAILOVER:
                break
            try:
                data = await self._do_request(url, pathname, params)
                if url != self.active_url:
                    self.active_url = url
                    self._health[url] = (time.time(), True, self._health.get(url, (0, False, 0))[2])
                return data
            except ApiError as e:
                last_err = e
                if not e.retryable:
                    raise
                self._mark_dead(url)
                continue
        if last_err is not None:
            raise last_err
        raise ApiError("请求失败：没有可用的 API 源", retryable=True)

    async def _order_for_request(self) -> List[str]:
        ordered: List[str] = []
        now = time.time()
        if self.active_url and self._dead.get(self.active_url, 0) < now:
            ordered.append(self.active_url)
        for url in self._candidates:
            if url in ordered:
                continue
            if self._dead.get(url, 0) < now:
                ordered.append(url)
        if not ordered:
            self._dead.clear()
            ordered = list(self._candidates)
        # 主动补一次探测，避免候选为空/全 stale 时无源可用
        if not ordered:
            await self.match(force=True)
            if self.active_url:
                ordered = [self.active_url]
        return ordered

    async def _do_request(self, base: str, pathname: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if "://" not in base:
            raise ApiError(f"API 地址格式错误（缺少 http:// 协议头）：{base}", retryable=True)
        url = f"{base}{pathname if pathname.startswith('/') else '/' + pathname}"
        timeout = aiohttp.ClientTimeout(total=API_TIMEOUT_SEC)
        try:
            async with self.session.get(
                url,
                params=params,
                timeout=timeout,
                headers={"User-Agent": USER_AGENT},
            ) as res:
                return await self._handle_response(res, pathname)
        except aiohttp.ClientConnectorError as e:
            raise ApiError(f"无法连接 API（{_safe_url(base)}）", retryable=True) from e
        except aiohttp.ServerTimeoutError as e:
            raise ApiError(f"请求超时：{_safe_url(base)}", retryable=True) from e
        except aiohttp.ClientError as e:
            raise ApiError(f"网络错误（{type(e).__name__}）：{_safe_url(url)}", retryable=True) from e
        except (TimeoutError, asyncio.TimeoutError) as e:
            raise ApiError(f"请求超时：{_safe_url(base)}", retryable=True) from e

    async def _handle_response(self, res: aiohttp.ClientResponse, pathname: str) -> Dict[str, Any]:
        status = res.status
        try:
            data = await res.json(content_type=None)
        except Exception as e:
            text = (await res.text())[:200]
            raise ApiError(f"返回非 JSON（HTTP {status}）：{text}", retryable=status >= 500) from e
        if not isinstance(data, dict):
            raise ApiError(f"返回格式异常（HTTP {status}）", retryable=status >= 500)
        if status >= 400:
            code = data.get("code")
            msg = data.get("msg") or data.get("message") or ""
            raise ApiError(msg or _err_msg_for(code, status), code=code, retryable=status >= 500)
        # 网易登录态类接口匿名时返回 HTTP 200 + body.code=301（登录接口自身除外）
        if data.get("code") == 301 and not pathname.startswith("/login/"):
            raise ApiError(ERR_MESSAGES[301], code=301, retryable=False)
        return data


class NeteaseClient:
    """基于 ApiPool 的网易云 API 客户端。方法签名与经典点歌插件保持一致。"""

    def __init__(self, pool: ApiPool, session: aiohttp.ClientSession):
        self.pool = pool
        self.session = session

    @property
    def base_url(self) -> str:
        return self.pool.active_url or ""

    async def _json(
        self, pathname: str, params: Optional[Dict[str, Any]] = None, cookie: str = ""
    ) -> Dict[str, Any]:
        return await self.pool.request(pathname, params, cookie=cookie)

    # ---------- 搜索 ----------

    async def search_songs(self, keyword: str, limit: int) -> List[Dict[str, Any]]:
        data = await self._json("/search", {"keywords": keyword, "limit": limit, "type": 1})
        return (data.get("result") or {}).get("songs") or []

    async def search_artists(self, keyword: str, limit: int) -> List[Dict[str, Any]]:
        data = await self._json("/search", {"keywords": keyword, "limit": limit, "type": 100})
        return (data.get("result") or {}).get("artists") or []

    async def get_artist_top_songs(self, artist_id: int, limit: int) -> List[Dict[str, Any]]:
        data = await self._json("/artist/top/song", {"id": str(artist_id)})
        return (data.get("songs") or [])[:limit]

    async def get_song_details(self, song_id: int) -> Optional[Dict[str, Any]]:
        data = await self._json("/song/detail", {"ids": str(song_id)})
        songs = data.get("songs") or []
        return songs[0] if songs else None

    async def get_album_songs(self, album_id: int, limit: int = 1000) -> List[Dict[str, Any]]:
        data = await self._json("/album", {"id": str(album_id)})
        return (data.get("songs") or [])[:limit]

    async def get_lyrics(self, song_id: int, cookie: str = "") -> Dict[str, Any]:
        data = await self._json("/lyric", {"id": str(song_id)}, cookie=cookie)
        return data if isinstance(data, dict) else {}

    async def get_audio_url(self, song_id: int, quality: str, cookie: str = "") -> Optional[Dict[str, Any]]:
        data = await self._json(
            "/song/url/v1",
            {"id": str(song_id), "level": quality},
            cookie=cookie,
        )
        audio_list = data.get("data") or [{}]
        return audio_list[0] if audio_list else {}

    # ---------- 登录 ----------

    async def qr_key(self) -> Optional[str]:
        data = await self._json("/login/qr/key", {"timestamp": int(time.time() * 1000)})
        return (data.get("data") or {}).get("unikey")

    async def qr_create(self, key: str) -> Optional[str]:
        data = await self._json(
            "/login/qr/create",
            {
                "key": key,
                "qrimg": "true",
                "timestamp": int(time.time() * 1000),
            },
        )
        return (data.get("data") or {}).get("qrimg")

    async def qr_check(self, key: str) -> Dict[str, Any]:
        return await self._json(
            "/login/qr/check",
            {
                "key": key,
                "timestamp": int(time.time() * 1000),
            },
        )

    async def login_status(self, cookie: str) -> Dict[str, Any]:
        return await self._json("/login/status", {"timestamp": int(time.time() * 1000)}, cookie=cookie)

    # ---------- 歌单 ----------

    async def get_user_playlists(self, uid: int, cookie: str = "", limit: int = 50) -> List[Dict[str, Any]]:
        data = await self._json(
            "/user/playlist",
            {
                "uid": str(uid),
                "limit": limit,
                "timestamp": int(time.time() * 1000),
            },
            cookie=cookie,
        )
        return data.get("playlist") or []

    async def get_playlist_detail(self, playlist_id: int, cookie: str = "") -> Optional[Dict[str, Any]]:
        data = await self._json(
            "/playlist/detail",
            {
                "id": str(playlist_id),
                "timestamp": int(time.time() * 1000),
            },
            cookie=cookie,
        )
        return data.get("playlist")

    async def get_playlist_tracks(
        self, playlist_id: int, limit: int, cookie: str = ""
    ) -> List[Dict[str, Any]]:
        data = await self._json(
            "/playlist/track/all",
            {
                "id": str(playlist_id),
                "limit": limit,
            },
            cookie=cookie,
        )
        return data.get("songs") or []

    # ---------- 媒体下载 ----------

    async def download_image(self, url: str) -> Optional[bytes]:
        if not url:
            return None
        try:
            async with self.session.get(url, headers={"User-Agent": USER_AGENT}) as r:
                if r.status == 200:
                    return await r.read()
        except Exception:
            return None
        return None

    async def download_audio(self, url: str, save_path: str) -> bool:
        try:
            async with self.session.get(url, headers={"User-Agent": USER_AGENT}) as r:
                if r.status == 200:
                    with open(save_path, "wb") as f:
                        f.write(await r.read())
                    return True
        except Exception as e:
            logger.error(f"CloudMusic163: 下载音频失败: {e!s}")
        return False


def extract_share_url(text: str) -> Optional[str]:
    """从消息文本中提取网易云分享链接（含 163cn.tv 短链）。"""
    if not text:
        return None
    import re

    m = re.search(r"https?://[^\s，,。；;）)\]]+", text)
    if not m:
        return None
    url = m.group(0)
    host_ok = any(
        h in url
        for h in (
            "music.163.com",
            "163music.com",
            "163cn.tv",
            "y.music.163.com",
        )
    )
    return url if host_ok else None


def quote(value: str) -> str:
    return urllib.parse.quote(str(value))
