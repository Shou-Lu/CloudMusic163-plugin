"""core —— 网易云音乐点歌增强版核心模块。

模块划分：
    api_pool.py  多源自动匹配（探测 / 择优 / 故障切换）与网易云 HTTP 客户端
    backend.py   一键 git 部署 NeteaseCloudMusicApi 后端（clone / install / start）
    media.py     歌词合并、ID3 标签写入、ffmpeg 探测与转码辅助
"""
