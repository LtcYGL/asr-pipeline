"""链接白名单：tasks.url 会被拼进 yt-dlp 命令行，不设限等于开放任意 URL 下载。"""
from app.pipeline import urls


def test_supported_sites():
    assert urls.is_supported("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert urls.is_supported("https://youtu.be/dQw4w9WgXcQ")
    assert urls.is_supported("https://www.bilibili.com/video/BV1oa17zVEBa")
    assert urls.is_supported("https://b23.tv/abc123")


def test_rejects_other_hosts():
    assert not urls.is_supported("http://127.0.0.1:8300/api/tasks")
    assert not urls.is_supported("http://192.168.1.4:7890/")
    assert not urls.is_supported("https://example.com/video.mp4")
    assert not urls.is_supported("file:///etc/passwd")
