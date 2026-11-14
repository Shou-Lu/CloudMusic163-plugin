"""media —— 歌词合并、ID3/USLT 标签写入、ffmpeg 探测与转码辅助。

这些函数自经典「网易云音乐点歌插件」的歌词/标签实现移植而来：
    · 把翻译歌词按时间轴并进原文，生成播放器可直接显示的双语 LRC；
    · 给 MP3 写入标准 ID3v2 USLT 帧（部分 ffmpeg 版本会写成 TXXX，播放器不识别）；
    · 探测 ffmpeg 路径（优先 imageio-ffmpeg 自带二进制）。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from typing import Dict, List, Optional, Tuple

from astrbot.api import logger

try:
    import imageio_ffmpeg
except ImportError:  # pragma: no cover - 依赖缺失时优雅降级
    imageio_ffmpeg = None

# LRC 时间标签：[mm:ss]、[mm:ss.xx]、[mm:ss.xxx]、[mm:ss:xx]
_LRC_TIMESTAMP_RE = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")


def _lrc_timestamp_ms(match: "re.Match[str]") -> int:
    minutes = int(match.group(1))
    seconds = int(match.group(2))
    fraction = match.group(3) or "0"
    if len(fraction) == 1:
        fraction += "00"
    elif len(fraction) == 2:
        fraction += "0"
    else:
        fraction = fraction[:3]
    return (minutes * 60 + seconds) * 1000 + int(fraction)


def merge_lrc_lyrics(original: str, translation: str = "") -> str:
    """把翻译按时间轴并进原文，得到播放器可直接显示的双语 LRC。"""
    original = (original or "").strip()
    translation = (translation or "").strip()
    if not original:
        return translation
    if not translation:
        return original

    translated_lines: Dict[int, List[str]] = {}
    for line in translation.splitlines():
        matches = list(_LRC_TIMESTAMP_RE.finditer(line))
        if not matches:
            continue
        text = _LRC_TIMESTAMP_RE.sub("", line).strip()
        if not text:
            continue
        for m in matches:
            bucket = translated_lines.setdefault(_lrc_timestamp_ms(m), [])
            if text not in bucket:
                bucket.append(text)

    if not translated_lines:
        return f"{original}\n\n{translation}"

    merged: List[str] = []
    matched = False
    for line in original.splitlines():
        matches = list(_LRC_TIMESTAMP_RE.finditer(line))
        if not matches:
            merged.append(line)
            continue
        text = _LRC_TIMESTAMP_RE.sub("", line).strip()
        if not text:
            merged.append(line)
            continue
        extra: List[str] = []
        for m in matches:
            for translated in translated_lines.get(_lrc_timestamp_ms(m), []):
                if translated and translated not in text and translated not in extra:
                    extra.append(translated)
        if extra:
            line = f"{line.rstrip()}  {' / '.join(extra)}"
            matched = True
        merged.append(line)
    if not matched:
        return f"{original}\n\n{translation}"
    return "\n".join(merged).strip()


# ───────────────────────── ID3v2 USLT 写入 ─────────────────────────


def _id3_synchsafe_decode(data: bytes) -> int:
    value = 0
    for byte in data:
        value = (value << 7) | (byte & 0x7F)
    return value


def _id3_synchsafe_encode(value: int) -> bytes:
    return bytes(
        (
            (value >> 21) & 0x7F,
            (value >> 14) & 0x7F,
            (value >> 7) & 0x7F,
            value & 0x7F,
        )
    )


def _id3_text_end(data: bytes, encoding: int) -> int:
    if encoding in (0, 3):
        pos = data.find(b"\x00")
        return len(data) if pos < 0 else pos
    start = 2 if encoding == 1 and data[:2] in (b"\xff\xfe", b"\xfe\xff") else 0
    pos = start
    while pos + 1 < len(data):
        if data[pos : pos + 2] == b"\x00\x00":
            return pos
        pos += 2
    return len(data)


def _id3_decode_text(data: bytes, encoding: int) -> str:
    raw = data[: _id3_text_end(data, encoding)]
    try:
        if encoding == 0:
            return raw.decode("latin-1")
        if encoding == 1:
            if raw[:2] == b"\xff\xfe":
                return raw[2:].decode("utf-16-le")
            if raw[:2] == b"\xfe\xff":
                return raw[2:].decode("utf-16-be")
            return raw.decode("utf-16-le")
        if encoding == 2:
            return raw.decode("utf-16-be")
        if encoding == 3:
            return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("utf-8", "replace")
    return ""


def _id3_txxx_description(payload: bytes) -> str:
    if not payload:
        return ""
    return _id3_decode_text(payload[1:], payload[0]).strip()


def _id3_parse_frames(body: bytes, version: int) -> List[Tuple[bytes, bytes, bytes]]:
    frames: List[Tuple[bytes, bytes, bytes]] = []
    offset = 0
    while offset + 10 <= len(body):
        frame_id = body[offset : offset + 4]
        if not re.fullmatch(rb"[A-Z0-9]{4}", frame_id):
            break
        if version == 4:
            size = _id3_synchsafe_decode(body[offset + 4 : offset + 8])
        else:
            size = int.from_bytes(body[offset + 4 : offset + 8], "big")
        if size < 0 or offset + 10 + size > len(body):
            break
        flags = body[offset + 8 : offset + 10]
        payload = body[offset + 10 : offset + 10 + size]
        frames.append((frame_id, flags, payload))
        offset += 10 + size
    return frames


def _id3_build_frame(frame_id: bytes, flags: bytes, payload: bytes, version: int) -> bytes:
    if version == 4:
        size = _id3_synchsafe_encode(len(payload))
    else:
        size = len(payload).to_bytes(4, "big")
    return frame_id + size + flags + payload


def _id3_build_uslt_payload(lyrics: str) -> bytes:
    text = (lyrics or "").replace("\x00", "")

    def encode(value: str) -> bytes:
        return b"\xff\xfe" + value.encode("utf-16-le") + b"\x00\x00"

    # 编码 1 = UTF-16 + BOM；语言 und = 未指定
    return b"\x01" + b"und" + encode("") + encode(text)


def write_mp3_uslt(audio_path: str, lyrics: str) -> bool:
    """给 MP3 写入标准 USLT 歌词帧。

    ffmpeg 7.x 会把 ``-metadata lyrics`` 写成 description 为 USLT 的 TXXX 帧，
    部分播放器不识别；这里直接重写 ID3v2 标签，确保生成真正的 USLT 帧。
    """
    if not lyrics:
        return False

    try:
        with open(audio_path, "rb") as f:
            data = f.read()
    except OSError as e:
        logger.warning(f"CloudMusic163: read mp3 for lyrics failed: {e!s}")
        return False

    version = 3
    frames: List[Tuple[bytes, bytes, bytes]] = []
    audio = data
    if len(data) >= 10 and data[:3] == b"ID3":
        version = data[3]
        if version not in (3, 4):
            logger.warning(f"CloudMusic163: unsupported ID3v2.{version}, skip USLT")
            return False
        if data[5]:
            logger.warning(f"CloudMusic163: unsupported ID3 flags 0x{data[5]:02x}, skip USLT")
            return False
        tag_size = _id3_synchsafe_decode(data[6:10])
        body = data[10 : 10 + tag_size]
        audio = data[10 + tag_size :]
        frames = _id3_parse_frames(body, version)

    kept: List[Tuple[bytes, bytes, bytes]] = []
    for frame_id, flags, payload in frames:
        if frame_id == b"USLT":
            continue
        if frame_id == b"TXXX":
            desc = _id3_txxx_description(payload).upper()
            if desc in ("USLT", "LYRICS", "UNSYNCEDLYRICS"):
                continue
        kept.append((frame_id, flags, payload))
    kept.append((b"USLT", b"\x00\x00", _id3_build_uslt_payload(lyrics)))

    new_body = b"".join(
        _id3_build_frame(frame_id, flags, payload, version) for frame_id, flags, payload in kept
    )
    padding = b"\x00" * 1024
    tag_size = len(new_body) + len(padding)
    header = b"ID3" + bytes((version, 0, 0)) + _id3_synchsafe_encode(tag_size)
    temp_path = audio_path + ".id3tmp"
    try:
        with open(temp_path, "wb") as f:
            f.write(header + new_body + padding + audio)
        os.replace(temp_path, audio_path)
        return True
    except OSError as e:
        logger.warning(f"CloudMusic163: write USLT failed: {e!s}")
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            pass
        return False


# ───────────────────────── ffmpeg 探测 ─────────────────────────


def find_ffmpeg() -> Optional[str]:
    """查找可用的 ffmpeg：优先 imageio-ffmpeg 自带二进制，其次 PATH / 常见安装位置。"""
    if imageio_ffmpeg:
        try:
            path = imageio_ffmpeg.get_ffmpeg_exe()
            if path and os.path.isfile(path):
                return path
        except Exception:
            pass
    path = shutil.which("ffmpeg")
    if path:
        return path
    candidates = [
        r"C:\ffmpeg\bin\ffmpeg.exe",
        r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
        r"C:\Program Files (x86)\ffmpeg\bin\ffmpeg.exe",
        r"C:\Users\Administrator\ffmpeg\bin\ffmpeg.exe",
        r"C:\Windows\ffmpeg\bin\ffmpeg.exe",
        os.path.join(os.getcwd(), "ffmpeg", "bin", "ffmpeg.exe"),
        "/usr/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
    ]
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    try:
        proc = subprocess.run(["ffmpeg", "-version"], capture_output=True, timeout=5)
        if proc.returncode == 0:
            return "ffmpeg"
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return None


def lrc_from_lyric_payload(data: dict) -> str:
    """从网易云 /lyric 返回体里提取并合并「原文 + 翻译」，失败返回空串。"""
    if not isinstance(data, dict):
        return ""
    original = ""
    for key in ("lrc", "klyric", "yrc"):
        node = data.get(key)
        if isinstance(node, dict):
            lyric = node.get("lyric")
            if isinstance(lyric, str) and lyric.strip():
                original = lyric
                break
    translation = ""
    node = data.get("tlyric")
    if isinstance(node, dict):
        lyric = node.get("lyric")
        if isinstance(lyric, str):
            translation = lyric
    if not original:
        original = translation
        translation = ""
    if not original:
        return ""
    merged = merge_lrc_lyrics(original, translation).replace("\x00", "").strip()
    # 防止极端超长歌词撑爆 Windows 命令行参数上限
    if len(merged) > 30000:
        merged = merged[:30000]
    return merged
