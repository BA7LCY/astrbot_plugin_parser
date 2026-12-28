"""Offline regression tests for the dual-engine Telegram parser."""

from __future__ import annotations

import asyncio
import importlib.abc
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from data.plugins.astrbot_plugin_parser.core.exception import (
    DurationLimitException,
    ParseException,
    SizeLimitException,
)
from data.plugins.astrbot_plugin_parser.core.models import (
    FileContent,
    GalleryContent,
    ImageContent,
    LoginStatus,
    TextContent,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.models.login import LoginCredential
from data.plugins.astrbot_plugin_parser.core.parsers.telegram import TelegramParser
from data.plugins.astrbot_plugin_parser.core.service import ParserService


class _BlockTelethonFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname == "telethon" or fullname.startswith("telethon."):
            raise ModuleNotFoundError(f"No module named {fullname!r}")
        return None


@pytest.fixture(autouse=True)
def _isolate_telethon(monkeypatch):
    """Keep offline tests independent of the optional Telethon install."""
    needs_errors = False
    try:
        import telethon.errors  # noqa: F401
    except ImportError:
        needs_errors = True

    needs_aes = False
    try:
        import telethon.crypto.aes  # noqa: F401
    except ImportError:
        needs_aes = True

    if not needs_errors and not needs_aes:
        return

    package = sys.modules.get("telethon")
    if package is None:
        package = ModuleType("telethon")
        package.__path__ = []
        monkeypatch.setitem(sys.modules, "telethon", package)

    if needs_errors:
        errors = ModuleType("telethon.errors")

        class RPCError(Exception):
            code = 400

            def __init__(self, *args, **kwargs):
                super().__init__(*args)

        class UnauthorizedError(RPCError):
            code = 401

        class AuthKeyError(RPCError):
            code = 406

        class FloodWaitError(RPCError):
            def __init__(self, request=None, capture=0):
                super().__init__(f"A wait of {capture} seconds is required")
                self.seconds = int(capture)

        class FileReferenceExpiredError(RPCError):
            pass

        class SessionPasswordNeededError(RPCError):
            pass

        errors.RPCError = RPCError
        errors.UnauthorizedError = UnauthorizedError
        errors.AuthKeyError = AuthKeyError
        errors.FloodWaitError = FloodWaitError
        errors.FileReferenceExpiredError = FileReferenceExpiredError
        errors.SessionPasswordNeededError = SessionPasswordNeededError
        package.errors = errors
        monkeypatch.setitem(sys.modules, "telethon.errors", errors)

    if needs_aes:
        crypto = ModuleType("telethon.crypto")
        crypto.__path__ = []
        aes = ModuleType("telethon.crypto.aes")
        aes.cryptg = None
        crypto.aes = aes
        package.crypto = crypto
        monkeypatch.setitem(sys.modules, "telethon.crypto", crypto)
        monkeypatch.setitem(sys.modules, "telethon.crypto.aes", aes)

    if "telethon.sessions" not in sys.modules:
        sessions = ModuleType("telethon.sessions")

        class StringSession:
            def __init__(self, value: str = ""):
                self.value = value

            @staticmethod
            def save(session) -> str:
                return getattr(session, "value", "stub-session")

        sessions.StringSession = StringSession
        package.sessions = sessions
        monkeypatch.setitem(sys.modules, "telethon.sessions", sessions)

    if "telethon.tl.functions" not in sys.modules:
        tl = ModuleType("telethon.tl")
        tl.__path__ = []
        functions = ModuleType("telethon.tl.functions")
        updates = SimpleNamespace(GetStateRequest=lambda: ("GetStateRequest",))
        functions.updates = updates
        tl.functions = functions
        package.tl = tl
        monkeypatch.setitem(sys.modules, "telethon.tl", tl)
        monkeypatch.setitem(sys.modules, "telethon.tl.functions", functions)


SINGLE_PHOTO_HTML = """
<html><body>
<div class="tgme_widget_message">
  <i class="tgme_widget_message_user_photo"><img src="https://cdn5.telesco.pe/file/avatar.jpg"></i>
  <a class="tgme_widget_message_owner_name">Demo Channel</a>
  <div class="tgme_widget_message_text">第一行<br/>第二行</div>
  <a class="tgme_widget_message_photo_wrap" href="https://t.me/demo_channel/42263"
     style="background-image:url('https://cdn1.telesco.pe/file/photo1.jpg')"></a>
  <span class="tgme_widget_message_views">4.34K</span>
  <time datetime="2026-12-25T13:00:10+00:00"></time>
</div>
</body></html>
"""

MULTI_PHOTO_HTML = """
<html><body>
<div class="tgme_widget_message">
  <a class="tgme_widget_message_owner_name">Demo Channel</a>
  <div class="tgme_widget_message_grouped_layer">
    <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn5.telesco.pe/file/p1.jpg')"></a>
    <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn5.telesco.pe/file/p2.jpg')"></a>
    <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn5.telesco.pe/file/p3.jpg')"></a>
  </div>
  <span class="tgme_widget_message_views">6.59K</span>
  <time datetime="2026-12-25T11:39:53+00:00"></time>
</div>
</body></html>
"""

SMALL_VIDEO_HTML = """
<html><body>
<div class="tgme_widget_message">
  <a class="tgme_widget_message_owner_name">Demo Channel</a>
  <div class="tgme_widget_message_text">小视频</div>
  <a class="tgme_widget_message_video_player">
    <i class="tgme_widget_message_video_thumb" style="background-image:url('https://cdn1.telesco.pe/file/thumb.jpg')"></i>
    <video src="https://cdn4.cdn-telegram.org/file/clip.mp4"></video>
    <time class="message_video_duration">0:12</time>
  </a>
</div>
</body></html>
"""

TOO_BIG_VIDEO_HTML = """
<html><body>
<div class="tgme_widget_message">
  <i class="tgme_widget_message_user_photo"><img src="https://cdn5.telesco.pe/file/avatar.jpg"></i>
  <a class="tgme_widget_message_owner_name">Demo Channel</a>
  <div class="tgme_widget_message_text">大视频说明</div>
  <a class="tgme_widget_message_video_player">
    <i class="tgme_widget_message_video_thumb" style="background-image:url('https://cdn1.telesco.pe/file/big_thumb.jpg')"></i>
    <div class="message_media_not_supported_label">Media is too big</div>
    <time class="message_video_duration">0:17</time>
  </a>
  <span class="tgme_widget_message_views">4.37K</span>
  <time datetime="2026-12-25T13:00:10+00:00"></time>
</div>
</body></html>
"""

MIXED_OVERSIZED_ALBUM_HTML = """
<html><body>
<div class="tgme_widget_message">
  <a class="tgme_widget_message_owner_name">Demo Channel</a>
  <div class="tgme_widget_message_grouped_layer">
    <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn5.telesco.pe/file/m1.jpg')"></a>
    <a class="tgme_widget_message_video_player">
      <i class="tgme_widget_message_video_thumb" style="background-image:url('https://cdn5.telesco.pe/file/m2_thumb.jpg')"></i>
      <div class="message_media_not_supported_label">Media is too big</div>
      <time class="message_video_duration">0:40</time>
    </a>
    <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn5.telesco.pe/file/m3.jpg')"></a>
  </div>
</div>
</body></html>
"""

ROUND_VIDEO_HTML = """
<html><body>
<div class="tgme_widget_message">
  <a class="tgme_widget_message_owner_name">Demo Channel</a>
  <a class="tgme_widget_message_roundvideo_player">
    <i class="tgme_widget_message_roundvideo_thumb" style="background-image:url('https://cdn1.telesco.pe/file/round_thumb.jpg')"></i>
    <video src="https://cdn4.cdn-telegram.org/file/round.mp4" loop></video>
  </a>
</div>
</body></html>
"""


class DocumentAttributeVideo:
    def __init__(
        self,
        duration: float,
        w: int = 1280,
        h: int = 720,
        round_message: bool = False,
    ):
        self.duration = duration
        self.w = w
        self.h = h
        self.round_message = round_message


class DocumentAttributeFilename:
    def __init__(self, file_name: str):
        self.file_name = file_name


class DocumentAttributeSticker:
    def __init__(self, alt: str = ""):
        self.alt = alt


class PhotoPathSize:
    def __init__(self, type_: str = "j"):
        self.type = type_


class PhotoSize:
    def __init__(self, type_: str, size: int):
        self.type = type_
        self.size = size


class PhotoSizeProgressive:
    def __init__(self, type_: str, sizes: list[int]):
        self.type = type_
        self.sizes = sizes


class VideoSize:
    def __init__(self, type_: str, size: int):
        self.type = type_
        self.size = size


def _make_tg_parser(make_parser_config, **opts) -> TelegramParser:
    cfg = make_parser_config("telegram", api_id="", api_hash="", **opts)
    return TelegramParser(cfg)


@pytest.mark.asyncio
async def test_telegram_url_matching_and_web_single_multi_video(make_parser_config):
    parser = _make_tg_parser(make_parser_config)
    try:
        # Public & /s/ & private URL matching
        kw, m = parser.search_url("https://t.me/demo_channel/42264")
        assert (
            kw == "t.me/"
            and m.group("channel") == "demo_channel"
            and m.group("msg_id") == "42264"
        )

        kw2, m2 = parser.search_url("https://t.me/s/demo_channel/42255?single")
        assert (
            kw2 == "t.me/"
            and m2.group("msg_id") == "42255"
            and m2.group("query") == "single"
        )

        kw3, m3 = parser.search_url("https://t.me/c/1234567890/99")
        assert (
            kw3 == "t.me/c/"
            and m3.group("chat_id") == "1234567890"
            and m3.group("msg_id") == "99"
        )

        # Single photo via web
        parser._fetch_embed_html = AsyncMock(return_value=SINGLE_PHOTO_HTML)
        post = await parser.parse_public_post(
            "demo_channel", 42263, url="https://t.me/demo_channel/42263"
        )
        assert post.author and post.author.name == "Demo Channel"
        assert post.view_count == 4340
        assert (
            isinstance(post.contents[0], TextContent)
            and "第一行\n第二行" in post.contents[0].text
        )
        assert isinstance(post.contents[1], ImageContent)
        assert post.contents[1].source.url == "https://cdn1.telesco.pe/file/photo1.jpg"

        # Multi-photo album via web -> GalleryContent
        parser._fetch_embed_html = AsyncMock(return_value=MULTI_PHOTO_HTML)
        album = await parser.parse_public_post(
            "demo_channel", 42255, url="https://t.me/demo_channel/42255"
        )
        assert len(album.contents) == 1 and isinstance(
            album.contents[0], GalleryContent
        )
        assert len(album.contents[0].items) == 3

        # Small <=10MB video via web -> VideoContent without Telethon
        parser._fetch_embed_html = AsyncMock(return_value=SMALL_VIDEO_HTML)
        parser.tg_pool.get_client = AsyncMock(return_value=None)
        vid = await parser.parse_public_post(
            "demo_channel", 100, url="https://t.me/demo_channel/100"
        )
        assert isinstance(vid.contents[1], VideoContent)
        assert (
            vid.contents[1].source.url == "https://cdn4.cdn-telegram.org/file/clip.mp4"
        )
        assert vid.contents[1].duration == 12.0
        parser.tg_pool.get_client.assert_not_awaited()
    finally:
        await parser._resources.aclose()


@pytest.mark.asyncio
async def test_telegram_too_big_video_falls_back_to_telethon_and_degrades_without_creds(
    make_parser_config,
):
    parser = _make_tg_parser(make_parser_config)
    try:
        parser._fetch_embed_html = AsyncMock(return_value=TOO_BIG_VIDEO_HTML)

        # 1. Without Telethon credentials -> degrades cleanly to cover image + hint
        parser.tg_pool.get_client = AsyncMock(return_value=None)
        degraded = await parser.parse_public_post(
            "demo_channel", 42264, url="https://t.me/demo_channel/42264"
        )
        img_contents = [c for c in degraded.contents if isinstance(c, ImageContent)]
        assert len(img_contents) == 1
        assert (
            img_contents[0].source.url == "https://cdn1.telesco.pe/file/big_thumb.jpg"
        )
        assert any(
            isinstance(c, TextContent) and "网页预览上限" in c.text
            for c in degraded.contents
        )

        # 2. With Telethon client -> downloads full MP4 and preserves cover/metadata
        fake_msg = SimpleNamespace(
            id=42264,
            grouped_id=None,
            message="大视频说明",
            photo=None,
            document=SimpleNamespace(
                mime_type="video/mp4",
                size=2048,
                attributes=[DocumentAttributeVideo(duration=17.7, w=1920, h=1080)],
                thumbs=[],
            ),
            date=datetime(2026, 12, 25, 13, 0, 10, tzinfo=UTC),
            views=4370,
        )

        async def fake_download(msg, *, file: str, **kwargs):
            Path(file).write_bytes(b"mp4-video-payload".ljust(2048, b"0"))
            return file

        fake_client = SimpleNamespace(
            get_entity=AsyncMock(
                return_value=SimpleNamespace(
                    id=1, title="Demo Channel", username="demo_channel", broadcast=True
                )
            ),
            get_messages=AsyncMock(return_value=fake_msg),
            download_media=AsyncMock(side_effect=fake_download),
        )
        parser.cfg.max_size = 50 * 1024 * 1024
        parser.tg_pool.get_client = AsyncMock(return_value=fake_client)

        post = await parser.parse_public_post(
            "demo_channel", 42264, url="https://t.me/demo_channel/42264"
        )
        assert post.author and post.author.name == "Demo Channel"
        assert (
            isinstance(post.contents[0], TextContent)
            and post.contents[0].text == "大视频说明"
        )
        video = post.contents[1]
        assert isinstance(video, VideoContent)
        assert video.dimensions == (1920, 1080)
        assert (
            video.cover
            and video.cover.url == "https://cdn1.telesco.pe/file/big_thumb.jpg"
        )

        downloaded = await video.source.get_path()
        assert downloaded.read_bytes() == b"mp4-video-payload".ljust(2048, b"0")

        # 3. Size & duration limits enforced before downloading
        calls_before = fake_client.download_media.await_count
        parser.cfg.max_size = 1024
        post_oversize = await parser.parse_public_post(
            "demo_channel", 42264, url="https://t.me/demo_channel/42264"
        )
        with pytest.raises(SizeLimitException):
            await post_oversize.contents[1].source.get_path()
        assert fake_client.download_media.await_count == calls_before

        parser.cfg.max_size = 50 * 1024 * 1024
        parser.cfg.max_duration = 5
        post_overdur = await parser.parse_public_post(
            "demo_channel", 42264, url="https://t.me/demo_channel/42264"
        )
        with pytest.raises(DurationLimitException):
            await post_overdur.contents[1].source.get_path()
        assert fake_client.download_media.await_count == calls_before
    finally:
        await parser._resources.aclose()


@pytest.mark.asyncio
async def test_telegram_telethon_album_and_single_flag(make_parser_config):
    from data.plugins.astrbot_plugin_parser.core.parsers.telegram.parser import (
        _has_single_flag,
    )

    assert _has_single_flag("single") is True
    assert _has_single_flag("single=1") is True
    assert _has_single_flag("single=true") is True
    assert _has_single_flag("single=0") is False
    assert _has_single_flag("single=false") is False
    assert _has_single_flag("single=off") is False
    assert _has_single_flag("foo=bar") is False

    parser = _make_tg_parser(make_parser_config, allow_private=True)
    try:
        m1 = SimpleNamespace(
            id=10,
            grouped_id=777,
            message="图集说明",
            photo=object(),
            document=None,
            date=datetime(2026, 12, 25, tzinfo=UTC),
            views=10,
        )
        m2 = SimpleNamespace(
            id=11,
            grouped_id=777,
            message="",
            photo=object(),
            document=None,
            date=datetime(2026, 12, 25, tzinfo=UTC),
            views=10,
        )
        m_other = SimpleNamespace(
            id=12,
            grouped_id=999,
            message="other",
            photo=object(),
            document=None,
            date=datetime(2026, 12, 25, tzinfo=UTC),
            views=10,
        )

        async def get_msgs(entity, *, ids):
            if isinstance(ids, int):
                return m1
            return [m1, m2, m_other]

        fake_client = SimpleNamespace(
            get_entity=AsyncMock(
                return_value=SimpleNamespace(
                    id=12345, title="Priv", username=None, megagroup=True
                )
            ),
            get_messages=AsyncMock(side_effect=get_msgs),
            download_media=AsyncMock(),
        )
        parser.tg_pool.get_client = AsyncMock(return_value=fake_client)

        # Default respect_single_param=False aggregates full album even with ?single
        kw, match = parser.search_url("https://t.me/c/12345/10?single")
        post_default = await parser.parse(kw, match)
        assert isinstance(post_default.contents[0], TextContent)
        assert isinstance(post_default.contents[1], GalleryContent)
        assert len(post_default.contents[1].items) == 2

        # Web preview also keeps full album when respect_single_param=False
        fetch_calls: list[bool] = []

        async def fake_fetch(channel: str, msg_id: int, *, single: bool) -> str:
            fetch_calls.append(single)
            return SINGLE_PHOTO_HTML if single else MULTI_PHOTO_HTML

        parser._fetch_embed_html = AsyncMock(side_effect=fake_fetch)
        kw_pub, m_pub = parser.search_url("https://t.me/demo_channel/42255?single")
        web_album = await parser.parse(kw_pub, m_pub)
        assert fetch_calls[-1] is False
        assert isinstance(web_album.contents[0], GalleryContent)
        assert len(web_album.contents[0].items) == 3

        # Enabling respect_single_param=True honors ?single but ignores ?single=0/false
        parser.mycfg.respect_single_param = True
        single_post = await parser.parse_private_post(
            12345, 10, url="https://t.me/c/12345/10", single=True
        )
        assert isinstance(single_post.contents[1], ImageContent)

        kw_pub2, m_pub2 = parser.search_url("https://t.me/demo_channel/42255?single")
        web_single = await parser.parse(kw_pub2, m_pub2)
        assert fetch_calls[-1] is True
        assert any(isinstance(c, ImageContent) for c in web_single.contents)

        kw_zero, m_zero = parser.search_url("https://t.me/demo_channel/42255?single=0")
        web_zero = await parser.parse(kw_zero, m_zero)
        assert fetch_calls[-1] is False
        assert isinstance(web_zero.contents[0], GalleryContent)

        kw_false, m_false = parser.search_url("https://t.me/c/12345/10?single=false")
        priv_false = await parser.parse(kw_false, m_false)
        assert isinstance(priv_false.contents[1], GalleryContent)
    finally:
        await parser._resources.aclose()


def test_ensure_telethon_cryptg_attaches_module(monkeypatch):
    from data.plugins.astrbot_plugin_parser.core.parsers.telegram import (
        client as tg_client,
    )
    from telethon.crypto import aes as telethon_aes

    try:
        import cryptg  # noqa: F401
    except ImportError:
        fake_cryptg = ModuleType("cryptg")
        monkeypatch.setitem(sys.modules, "cryptg", fake_cryptg)

    monkeypatch.setattr(telethon_aes, "cryptg", None)
    assert tg_client._ensure_telethon_cryptg() is True
    assert telethon_aes.cryptg is not None


@pytest.mark.asyncio
async def test_telegram_parallel_download_writes_parts_in_order(
    make_parser_config, tmp_path
):
    from data.plugins.astrbot_plugin_parser.core.parsers.telegram import (
        parser as tg_mod,
    )

    parser = _make_tg_parser(make_parser_config)
    try:
        blob = bytes(range(256)) * ((5 * tg_mod._PART_SIZE + 12345) // 256 + 1)
        blob = blob[: 5 * tg_mod._PART_SIZE + 12345]
        active = 0
        peak = 0
        opened_iters = 0
        closed_iters = 0

        class TrackedDownloadIter:
            def __init__(self, offset: int, request_size: int):
                self._offset = offset
                self._request_size = request_size
                self._done = False

            def __aiter__(self):
                return self

            async def __anext__(self):
                nonlocal active, peak
                if self._done:
                    raise StopAsyncIteration
                self._done = True
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0.01)
                active -= 1
                return blob[self._offset : self._offset + self._request_size]

            async def close(self):
                nonlocal closed_iters
                closed_iters += 1

        def iter_download(media, *, offset, limit, request_size):
            nonlocal opened_iters
            assert media == "MEDIA" and limit == 1 and request_size == tg_mod._PART_SIZE
            assert offset % tg_mod._PART_SIZE == 0
            opened_iters += 1
            return TrackedDownloadIter(offset, request_size)

        fake_msg = SimpleNamespace(
            id=1, media="MEDIA", document=SimpleNamespace(size=len(blob))
        )
        fake_client = SimpleNamespace(
            iter_download=iter_download, download_media=AsyncMock()
        )
        parser.cfg.max_size = 50 * 1024 * 1024
        parser.cfg.max_duration = 3600
        source = parser._telethon_download_source(
            client=fake_client,
            msg=fake_msg,
            cache_name="tg_par.mp4",
            max_size=len(blob),
        )
        path = await source.get_path()
        assert path.read_bytes() == blob
        assert 1 < peak <= 8
        assert opened_iters == closed_iters == 6
        fake_client.download_media.assert_not_awaited()
        assert not list(path.parent.glob(".*.part*"))
    finally:
        await parser._resources.aclose()


@pytest.mark.asyncio
async def test_telegram_parallel_download_closes_on_cancel_and_supports_plain_iter(
    make_parser_config,
):
    from data.plugins.astrbot_plugin_parser.core.parsers.telegram import (
        parser as tg_mod,
    )

    parser = _make_tg_parser(make_parser_config)
    try:
        # 1. Exact multiple of _PART_SIZE with plain iterator (no close/aclose)
        exact_size = 2 * tg_mod._PART_SIZE
        exact_blob = b"Z" * exact_size

        class PlainIter:
            def __init__(self, chunk: bytes):
                self._chunk = chunk
                self._yielded = False

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self._yielded:
                    raise StopAsyncIteration
                self._yielded = True
                return self._chunk

        fake_client_plain = SimpleNamespace(
            iter_download=lambda media, *, offset, limit, request_size: PlainIter(
                exact_blob[offset : offset + request_size]
            ),
            download_media=AsyncMock(),
        )
        parser.cfg.max_size = 50 * 1024 * 1024
        src_plain = parser._telethon_download_source(
            client=fake_client_plain,
            msg=SimpleNamespace(
                id=10, media="M", document=SimpleNamespace(size=exact_size)
            ),
            cache_name="tg_exact_plain.bin",
            max_size=exact_size,
        )
        out = await src_plain.get_path()
        assert out.read_bytes() == exact_blob

        # 2. Cancellation inside TaskGroup still closes every opened iterator
        opened = 0
        closed = 0

        class SlowCancelIter:
            def __init__(self, fail_fast: bool):
                self._fail_fast = fail_fast

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self._fail_fast:
                    raise RuntimeError("boom")
                await asyncio.sleep(5)
                return b""

            async def close(self):
                nonlocal closed
                closed += 1

        def iter_cancel(media, *, offset, limit, request_size):
            nonlocal opened
            opened += 1
            return SlowCancelIter(fail_fast=(offset == 0))

        fake_client_cancel = SimpleNamespace(
            iter_download=iter_cancel,
            download_media=AsyncMock(side_effect=RuntimeError("serial failed")),
        )
        src_cancel = parser._telethon_download_source(
            client=fake_client_cancel,
            msg=SimpleNamespace(
                id=11, media="M", document=SimpleNamespace(size=exact_size)
            ),
            cache_name="tg_cancel_close.bin",
            max_size=exact_size,
        )
        with pytest.raises(RuntimeError):
            await src_cancel.get_path()
        assert opened >= 2 and closed == opened
        assert not list(parser.cfg.temp_dir.glob(".*.part*"))
    finally:
        await parser._resources.aclose()


@pytest.mark.asyncio
async def test_telegram_parallel_download_falls_back_to_serial(make_parser_config):
    from data.plugins.astrbot_plugin_parser.core.parsers.telegram import (
        parser as tg_mod,
    )

    parser = _make_tg_parser(make_parser_config)
    try:
        size = 3 * tg_mod._PART_SIZE
        parallel_calls = 0

        async def iter_download(media, *, offset, limit, request_size):
            nonlocal parallel_calls
            parallel_calls += 1
            yield b"short"

        async def fake_download(msg, *, file: str, **kwargs):
            Path(file).write_bytes(b"serial-payload".ljust(size, b"0"))
            return file

        fake_msg = SimpleNamespace(
            id=2, media="MEDIA", document=SimpleNamespace(size=size)
        )
        fake_client = SimpleNamespace(
            iter_download=iter_download,
            download_media=AsyncMock(side_effect=fake_download),
        )
        parser.cfg.max_size = 50 * 1024 * 1024
        source = parser._telethon_download_source(
            client=fake_client,
            msg=fake_msg,
            cache_name="tg_fallback.mp4",
            max_size=size,
        )
        path = await source.get_path()
        assert parallel_calls >= 1
        assert path.read_bytes() == b"serial-payload".ljust(size, b"0")
        fake_client.download_media.assert_awaited_once()
    finally:
        await parser._resources.aclose()


@pytest.mark.asyncio
async def test_telegram_prewarm_exports_foreign_dcs(make_parser_config):
    parser = _make_tg_parser(make_parser_config)
    try:
        borrowed: list[int] = []
        returned: list[int] = []

        async def borrow(dc_id):
            if dc_id == 3:
                raise ConnectionError("dc unreachable")
            borrowed.append(dc_id)
            return SimpleNamespace(dc_id=dc_id)

        async def give_back(sender):
            returned.append(sender.dc_id)

        fake_client = SimpleNamespace(
            session=SimpleNamespace(dc_id=4),
            _borrow_exported_sender=borrow,
            _return_exported_sender=give_back,
        )
        parser.tg_pool.get_client = AsyncMock(return_value=fake_client)
        await parser.tg_pool.prewarm()
        assert borrowed == [1, 2, 5] and returned == [1, 2, 5]

        # Even if cancelled while returning sender, sender is still returned cleanly
        returned_cancel: list[int] = []

        async def borrow_once(dc_id):
            return SimpleNamespace(dc_id=dc_id)

        async def slow_return(sender):
            await asyncio.sleep(0.02)
            returned_cancel.append(sender.dc_id)

        parser.tg_pool.get_client = AsyncMock(
            return_value=SimpleNamespace(
                session=SimpleNamespace(dc_id=4),
                _borrow_exported_sender=borrow_once,
                _return_exported_sender=slow_return,
            )
        )
        task = asyncio.create_task(parser.tg_pool.prewarm())
        await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.03)
        assert 1 in returned_cancel

        parser.tg_pool.get_client = AsyncMock(side_effect=RuntimeError("offline"))
        await parser.tg_pool.prewarm()  # must not raise
    finally:
        await parser._resources.aclose()


@pytest.mark.asyncio
async def test_telegram_private_dialog_refresh_and_mixed_album(make_parser_config):
    from data.plugins.astrbot_plugin_parser.core.parsers.telegram.client import (
        parse_telethon_proxy,
    )

    parser = _make_tg_parser(make_parser_config, allow_private=True)
    try:
        # 1. Trailing ASCII sentence punctuation on URLs
        kw, m = parser.search_url("看看这个 https://t.me/demo_chan/123.")
        assert (
            kw == "t.me/"
            and m.group("channel") == "demo_chan"
            and m.group("msg_id") == "123"
        )
        kw2, m2 = parser.search_url("(https://t.me/c/987654/456),")
        assert (
            kw2 == "t.me/c/"
            and m2.group("chat_id") == "987654"
            and m2.group("msg_id") == "456"
        )

        # 2. Web preview video enforces max_duration before downloading
        parser.cfg.max_duration = 5
        parser._fetch_embed_html = AsyncMock(return_value=SMALL_VIDEO_HTML)
        web_vid_post = await parser.parse_public_post(
            "demo_chan", 10, url="https://t.me/demo_chan/10"
        )
        vid_item = next(c for c in web_vid_post.contents if isinstance(c, VideoContent))
        with pytest.raises(DurationLimitException):
            await vid_item.source.get_path()

        # 3. Private channel entity resolution falls back to get_dialogs() on ValueError
        ent_obj = SimpleNamespace(
            id=987654, title="Private", username=None, broadcast=True
        )
        resolved_once = {"done": False}

        async def get_entity(ref):
            if not resolved_once["done"]:
                raise ValueError("Could not find input entity")
            return ent_obj

        async def get_dialogs():
            resolved_once["done"] = True
            return []

        m1 = SimpleNamespace(
            id=1,
            grouped_id=77,
            message="mixed",
            photo=SimpleNamespace(id=101),
            document=None,
            date=datetime(2026, 12, 25, tzinfo=UTC),
            views=1,
        )
        m2 = SimpleNamespace(
            id=2,
            grouped_id=77,
            message="",
            photo=None,
            document=SimpleNamespace(
                id=202,
                mime_type="video/mp4",
                size=100,
                attributes=[DocumentAttributeVideo(duration=2)],
                thumbs=[],
            ),
            date=datetime(2026, 12, 25, tzinfo=UTC),
            views=1,
        )
        m3 = SimpleNamespace(
            id=3,
            grouped_id=77,
            message="",
            photo=SimpleNamespace(id=303),
            document=None,
            date=datetime(2026, 12, 25, tzinfo=UTC),
            views=1,
        )
        fake_client = SimpleNamespace(
            get_entity=AsyncMock(side_effect=get_entity),
            get_dialogs=AsyncMock(side_effect=get_dialogs),
            get_messages=AsyncMock(side_effect=[m1, [m1, m2, m3]]),
            is_connected=lambda: True,
        )
        parser.tg_pool.get_client = AsyncMock(return_value=fake_client)
        mixed_post = await parser.parse_private_post(
            987654, 1, url="https://t.me/c/987654/1"
        )
        fake_client.get_dialogs.assert_awaited_once()
        # 4. Mixed album preserves original order: Text -> Image -> Video -> Image
        assert [type(c) for c in mixed_post.contents] == [
            TextContent,
            ImageContent,
            VideoContent,
            ImageContent,
        ]

        # 5. Cache hit still enforces updated max_size
        cached = parser.cfg.temp_dir / "tg_cached_check.mp4"
        cached.write_bytes(b"x" * 2048)
        parser.cfg.max_size = 512
        src = parser._telethon_download_source(
            client=fake_client, msg=m2, cache_name="tg_cached_check.mp4"
        )
        with pytest.raises(SizeLimitException):
            await src.get_path()

        # 6. Malformed or unsupported proxy URL fails closed instead of silently returning None
        assert parse_telethon_proxy("") is None
        with pytest.raises(ValueError):
            parse_telethon_proxy("http://127.0.0.1:notaport")
        with pytest.raises(ValueError):
            parse_telethon_proxy("ftp://127.0.0.1:1080")
        with pytest.raises(ValueError):
            parse_telethon_proxy("https://127.0.0.1:8443")
    finally:
        await parser._resources.aclose()


@pytest.mark.asyncio
async def test_telegram_parallel_download_retries_flood_wait_byte_exact(
    make_parser_config,
):
    from data.plugins.astrbot_plugin_parser.core.parsers.telegram import (
        parser as tg_mod,
    )
    from telethon.errors import FloodWaitError

    parser = _make_tg_parser(make_parser_config)
    try:
        size = 2 * tg_mod._PART_SIZE + 10
        blob = (b"ab\ncd\r\n" * (size // 7 + 1))[:size]
        flooded: set[int] = set()

        async def iter_download(media, *, offset, limit, request_size):
            if offset == tg_mod._PART_SIZE and offset not in flooded:
                flooded.add(offset)
                raise FloodWaitError(request=None, capture=0)
            yield blob[offset : offset + request_size]

        fake_msg = SimpleNamespace(
            id=3, media="MEDIA", document=SimpleNamespace(size=size)
        )
        fake_client = SimpleNamespace(
            iter_download=iter_download, download_media=AsyncMock()
        )
        parser.cfg.max_size = 50 * 1024 * 1024
        source = parser._telethon_download_source(
            client=fake_client, msg=fake_msg, cache_name="tg_flood.bin", max_size=size
        )
        path = await source.get_path()
        assert flooded == {tg_mod._PART_SIZE}
        assert path.read_bytes() == blob
        fake_client.download_media.assert_not_awaited()
    finally:
        await parser._resources.aclose()


@pytest.mark.asyncio
async def test_telegram_exception_group_flood_wait_and_file_reference_refresh(
    make_parser_config,
):
    from data.plugins.astrbot_plugin_parser.core.parsers.telegram import (
        parser as tg_mod,
    )
    from telethon.errors import FileReferenceExpiredError, FloodWaitError

    parser = _make_tg_parser(make_parser_config)
    try:
        parser.cfg.max_size = 50 * 1024 * 1024
        size = 2 * tg_mod._PART_SIZE

        # 1. FloodWaitError inside TaskGroup ExceptionGroup must NOT fall back to serial download
        async def iter_flood(media, *, offset, limit, request_size):
            raise FloodWaitError(request=None, capture=45)
            yield b""

        flood_client = SimpleNamespace(
            iter_download=iter_flood,
            download_media=AsyncMock(),
        )
        src_flood = parser._telethon_download_source(
            client=flood_client,
            msg=SimpleNamespace(id=50, media="M", document=SimpleNamespace(size=size)),
            cache_name="tg_no_serial_flood.bin",
            max_size=size,
        )
        with pytest.raises(FloodWaitError):
            await src_flood.get_path()
        flood_client.download_media.assert_not_awaited()

        # 2. Parallel download FileReferenceExpiredError refreshes msg once and succeeds
        blob = b"R" * size
        fresh_msg = SimpleNamespace(
            id=51, media="FRESH_MEDIA", document=SimpleNamespace(size=size)
        )

        async def iter_ref(media, *, offset, limit, request_size):
            if media == "STALE_MEDIA":
                raise FileReferenceExpiredError("expired")
            yield blob[offset : offset + request_size]

        ref_client = SimpleNamespace(
            iter_download=iter_ref,
            get_messages=AsyncMock(return_value=fresh_msg),
            download_media=AsyncMock(),
        )
        src_ref = parser._telethon_download_source(
            client=ref_client,
            msg=SimpleNamespace(
                id=51, media="STALE_MEDIA", document=SimpleNamespace(size=size)
            ),
            entity="demo_chan",
            cache_name="tg_ref_parallel.bin",
            max_size=size,
        )
        path_ref = await src_ref.get_path()
        assert path_ref.read_bytes() == blob
        ref_client.get_messages.assert_awaited_once_with("demo_chan", ids=51)
        ref_client.download_media.assert_not_awaited()

        # 3. Serial photo & thumbnail FileReferenceExpiredError refreshes msg and retries once
        fresh_photo_msg = SimpleNamespace(
            id=52,
            photo=SimpleNamespace(id=520),
            document=SimpleNamespace(thumbs=[PhotoSize("m", 1024)]),
        )

        async def serial_dl(msg, *, file: str, thumb=None, **kwargs):
            if msg is not fresh_photo_msg:
                raise FileReferenceExpiredError("stale photo/thumb")
            Path(file).write_bytes(b"fresh-bytes")
            return file

        serial_client = SimpleNamespace(
            get_messages=AsyncMock(return_value=fresh_photo_msg),
            download_media=AsyncMock(side_effect=serial_dl),
        )
        src_photo = parser._telethon_download_source(
            client=serial_client,
            msg=SimpleNamespace(id=52, photo=SimpleNamespace(id=520)),
            entity="demo_chan",
            cache_name="tg_ref_photo.jpg",
        )
        assert (await src_photo.get_path()).read_bytes() == b"fresh-bytes"

        src_thumb = parser._telethon_download_source(
            client=serial_client,
            msg=SimpleNamespace(
                id=52, document=SimpleNamespace(thumbs=[PhotoSize("m", 512)])
            ),
            entity="demo_chan",
            cache_name="tg_ref_thumb.jpg",
            thumb="m",
            select_thumb=True,
        )
        assert (await src_thumb.get_path()).read_bytes() == b"fresh-bytes"
        assert serial_client.get_messages.await_count == 2
    finally:
        await parser._resources.aclose()


@pytest.mark.asyncio
async def test_telegram_download_timeout_lock_cache_size_mtime_and_log(
    make_parser_config, monkeypatch
):
    from data.plugins.astrbot_plugin_parser.core.parsers.telegram import (
        parser as tg_mod,
    )

    parser = _make_tg_parser(make_parser_config)
    try:
        # 1. Timeout enforces cfg.network.download_timeout and cleans .part
        parser.cfg.network.download_timeout = 0.05

        async def hanging_download(msg, *, file: str, **kwargs):
            Path(file).write_bytes(b"partial")
            await asyncio.sleep(5)
            return file

        hang_client = SimpleNamespace(
            download_media=AsyncMock(side_effect=hanging_download)
        )
        src_hang = parser._telethon_download_source(
            client=hang_client,
            msg=SimpleNamespace(id=60, document=None),
            cache_name="tg_hang.jpg",
        )
        with pytest.raises(TimeoutError):
            await src_hang.get_path()
        assert not list(parser.cfg.temp_dir.glob(".*.part*"))

        # 2. Per-path lock serializes concurrent downloads of the same cache_name
        parser.cfg.network.download_timeout = 10
        dl_calls = 0

        async def slow_dl(msg, *, file: str, **kwargs):
            nonlocal dl_calls
            dl_calls += 1
            await asyncio.sleep(0.03)
            Path(file).write_bytes(b"1234567890")
            return file

        lock_client = SimpleNamespace(download_media=AsyncMock(side_effect=slow_dl))
        s1 = parser._telethon_download_source(
            client=lock_client,
            msg=SimpleNamespace(id=61),
            cache_name="tg_shared.bin",
            max_size=10,
        )
        s2 = parser._telethon_download_source(
            client=lock_client,
            msg=SimpleNamespace(id=61),
            cache_name="tg_shared.bin",
            max_size=10,
        )
        p1, p2 = await asyncio.gather(s1.get_path(), s2.get_path())
        assert p1 == p2 and dl_calls == 1 and not parser._download_locks

        # 3. Cache hit refreshes mtime; truncated cache (size != doc.size) re-downloads
        old_time = 1_600_000_000
        os.utime(p1, (old_time, old_time))
        s3 = parser._telethon_download_source(
            client=lock_client,
            msg=SimpleNamespace(id=61),
            cache_name="tg_shared.bin",
            max_size=10,
        )
        await s3.get_path()
        assert dl_calls == 1
        assert p1.stat().st_mtime > old_time

        p1.write_bytes(b"123")  # truncated
        s4 = parser._telethon_download_source(
            client=lock_client,
            msg=SimpleNamespace(id=61),
            cache_name="tg_shared.bin",
            max_size=10,
        )
        await s4.get_path()
        assert dl_calls == 2 and p1.read_bytes() == b"1234567890"

        # 4. Concise sanitized INFO log records route, duration, media count
        info_logs: list[str] = []
        monkeypatch.setattr(
            tg_mod.logger, "info", lambda msg, *args: info_logs.append(msg % args)
        )
        parser._fetch_embed_html = AsyncMock(return_value=MULTI_PHOTO_HTML)
        await parser.parse_public_post(
            "demo_channel", 77, url="https://t.me/demo_channel/77"
        )
        assert any("via web" in line and "media=3" in line for line in info_logs)
    finally:
        await parser._resources.aclose()


def test_telegram_url_matching_forum_cjk_case_equals_and_reserved_paths(
    make_parser_config,
):
    parser = _make_tg_parser(make_parser_config)

    # Forum topic links (public, /s/, private)
    kw, m = parser.search_url("https://t.me/c/123456789/42/999?single")
    assert (
        kw == "t.me/c/"
        and m.group("chat_id") == "123456789"
        and m.group("topic_id") == "42"
        and m.group("msg_id") == "999"
    )
    kw_p, m_p = parser.search_url("https://t.me/demo_forum/12/345")
    assert (
        kw_p == "t.me/"
        and m_p.group("channel") == "demo_forum"
        and m_p.group("topic_id") == "12"
        and m_p.group("msg_id") == "345"
    )

    # CJK closing punctuation / brackets / quotes and curly brace
    for wrapped in (
        "（https://t.me/demo_chan/101）",
        "【https://t.me/demo_chan/102】",
        "《https://t.me/demo_chan/103》",
        "「https://t.me/demo_chan/104」",
        "『https://t.me/demo_chan/105』",
        "“https://t.me/demo_chan/106”",
        "‘https://t.me/demo_chan/107’",
        "{https://t.me/demo_chan/108}",
        "分享https://t.me/demo_chan/109【图集】",
    ):
        _, match = parser.search_url(wrapped)
        assert match.group("channel") == "demo_chan"

    # Case-insensitive domains (both TelegramParser.search_url and ParserService._match_text)
    for upper_url in (
        "https://T.ME/demo_chan/201",
        "https://T.me/demo_chan/202",
        "https://TELEGRAM.ME/demo_chan/203",
        "https://T.ME/C/123456/204",
        "https://T.me/c/123456/205",
        "https://t.me/C/123456/206",
        "https://T.me/C/123456/207",
    ):
        _, match = parser.search_url(upper_url)
        assert match.group("msg_id") in {
            "201",
            "202",
            "203",
            "204",
            "205",
            "206",
            "207",
        }

    service = ParserService(parser.cfg)
    service._key_patterns = parser._key_patterns
    for service_url, expected_id in (
        ("https://T.me/c/12345/67", "67"),
        ("https://t.me/C/12345/68", "68"),
        ("https://T.me/C/12345/69", "69"),
        ("https://T.ME/c/12345/70", "70"),
        ("https://T.me/demo_chan/71", "71"),
    ):
        matched = service._match_text(service_url)
        assert matched is not None and matched[1].group("msg_id") == expected_id

    # Equals sign before link no longer blocked by lookbehind
    _, eq_match = parser.search_url("链接=https://t.me/demo_chan/301")
    assert (
        eq_match.group("channel") == "demo_chan" and eq_match.group("msg_id") == "301"
    )

    # Reserved paths must NOT match, and must not block a valid link later in text
    for bad in (
        "https://t.me/boost/12345",
        "https://t.me/joinchat/12345",
        "https://t.me/addstickers/12345",
        "https://t.me/iv/12345",
        "https://t.me/share/12345",
    ):
        with pytest.raises(ParseException):
            parser.search_url(bad)

    _, valid_after_reserved = parser.search_url(
        "https://t.me/boost/12345 真正的帖子 https://t.me/demo_chan/404"
    )
    assert valid_after_reserved.group("channel") == "demo_chan"
    assert valid_after_reserved.group("msg_id") == "404"


@pytest.mark.asyncio
async def test_telegram_web_and_telethon_media_coverage_and_safe_thumbs(
    make_parser_config,
):
    from data.plugins.astrbot_plugin_parser.core.parsers.telegram.parser import (
        _select_image_thumb,
    )

    # 1. Safe thumbnail selection avoids VideoSize and PhotoPathSize
    assert _select_image_thumb([]) is None
    assert _select_image_thumb([PhotoPathSize("j")]) is None
    assert _select_image_thumb([VideoSize("u", 90000)]) is None
    assert (
        _select_image_thumb(
            [PhotoPathSize("j"), PhotoSize("m", 5000), VideoSize("u", 90000)]
        )
        == "m"
    )
    assert (
        _select_image_thumb(
            [PhotoSizeProgressive("y", [100, 8000]), VideoSize("u", 90000)]
        )
        == "y"
    )

    parser = _make_tg_parser(make_parser_config, allow_private=True)
    try:
        # 2. Web HTML with text + document/voice/audio/sticker forces needs_telethon=True
        for cls_name in (
            "tgme_widget_message_document_wrap",
            "tgme_widget_message_voice_player",
            "tgme_widget_message_audio_player",
            "tgme_widget_message_sticker_wrap",
        ):
            html = (
                f'<div class="tgme_widget_message">'
                f'<div class="tgme_widget_message_text">附带正文</div>'
                f'<div class="{cls_name}"></div></div>'
            )
            _, needs_tg, _, _ = parser._parse_embed_html(
                html, channel="demo_chan", msg_id=1, url="https://t.me/demo_chan/1"
            )
            assert needs_tg is True

        # 3. Mixed album with oversized video preserves thumb placeholder when degrading
        parser._fetch_embed_html = AsyncMock(return_value=MIXED_OVERSIZED_ALBUM_HTML)
        parser.tg_pool.get_client = AsyncMock(return_value=None)
        degraded_mixed = await parser.parse_public_post(
            "demo_chan", 88, url="https://t.me/demo_chan/88"
        )
        assert isinstance(degraded_mixed.contents[0], GalleryContent)
        assert [item.source.url for item in degraded_mixed.contents[0].items] == [
            "https://cdn5.telesco.pe/file/m1.jpg",
            "https://cdn5.telesco.pe/file/m2_thumb.jpg",
            "https://cdn5.telesco.pe/file/m3.jpg",
        ]

        # 4. Round video reads .tgme_widget_message_roundvideo_thumb and is not misclassified as GIF
        parser._fetch_embed_html = AsyncMock(return_value=ROUND_VIDEO_HTML)
        round_post = await parser.parse_public_post(
            "demo_chan", 89, url="https://t.me/demo_chan/89"
        )
        round_vid = round_post.contents[0]
        assert isinstance(round_vid, VideoContent)
        assert round_vid.animated is False
        assert (
            round_vid.cover
            and round_vid.cover.url == "https://cdn1.telesco.pe/file/round_thumb.jpg"
        )

        # 5. Telethon: FileContent extraction, skip video/webm sticker, safe thumb, gap-spanning album
        m_pdf = SimpleNamespace(
            id=100,
            grouped_id=555,
            message="带附件与跨空洞",
            photo=None,
            document=SimpleNamespace(
                id=1001,
                mime_type="application/pdf",
                size=4096,
                attributes=[DocumentAttributeFilename("../secret/report.pdf")],
                thumbs=[],
            ),
            date=datetime(2026, 12, 25, tzinfo=UTC),
            views=5,
        )
        m_sticker = SimpleNamespace(
            id=114,
            grouped_id=555,
            message="",
            photo=None,
            document=SimpleNamespace(
                id=1002,
                mime_type="video/webm",
                size=2048,
                attributes=[
                    DocumentAttributeSticker("😀"),
                    DocumentAttributeVideo(duration=3, w=512, h=512),
                ],
                thumbs=[PhotoPathSize("j")],
            ),
            date=datetime(2026, 12, 25, tzinfo=UTC),
            views=5,
        )
        m_vid_far = SimpleNamespace(
            id=128,
            grouped_id=555,
            message="",
            photo=None,
            document=SimpleNamespace(
                id=1003,
                mime_type="video/mp4",
                size=1024,
                attributes=[DocumentAttributeVideo(duration=4, w=720, h=720)],
                thumbs=[PhotoPathSize("j"), PhotoSize("m", 300), VideoSize("u", 9000)],
            ),
            date=datetime(2026, 12, 25, tzinfo=UTC),
            views=5,
        )
        all_msgs = {100: m_pdf, 114: m_sticker, 128: m_vid_far}

        async def get_msgs_gap(entity, *, ids):
            if isinstance(ids, int):
                return all_msgs.get(ids)
            return [all_msgs.get(i) for i in ids]

        gap_client = SimpleNamespace(
            get_entity=AsyncMock(
                return_value=SimpleNamespace(
                    id=22222, title="Forum", username="forum_pub", megagroup=True
                )
            ),
            get_messages=AsyncMock(side_effect=get_msgs_gap),
            download_media=AsyncMock(),
        )
        parser.tg_pool.get_client = AsyncMock(return_value=gap_client)
        gap_post = await parser.parse_private_post(
            22222, 100, url="https://t.me/c/22222/100"
        )
        assert isinstance(gap_post.contents[0], TextContent)
        assert isinstance(gap_post.contents[1], FileContent)
        assert gap_post.contents[1].description == "report.pdf"
        assert gap_post.contents[1].source.filename == "report.pdf"
        assert isinstance(gap_post.contents[2], VideoContent)
        assert len(gap_post.contents) == 3  # video/webm sticker was skipped
    finally:
        await parser._resources.aclose()


@pytest.mark.asyncio
async def test_telegram_client_pool_hardening_proxy_and_import_guard(
    make_parser_config, monkeypatch
):
    from data.plugins.astrbot_plugin_parser.core.parsers.telegram import (
        client as tg_client,
    )

    # 1. parse_telethon_proxy unquotes credentials and rejects https://
    proxy_module = ModuleType("python_socks")
    proxy_module.ProxyType = SimpleNamespace(SOCKS5=2, SOCKS4=1, HTTP=3)
    with monkeypatch.context() as proxy_patch:
        proxy_patch.setitem(sys.modules, "python_socks", proxy_module)
        spec = tg_client.parse_telethon_proxy(
            "socks5://user%40a:p%3Ass%2F1@127.0.0.1:1080"
        )
    if isinstance(spec, dict):
        assert spec["username"] == "user@a" and spec["password"] == "p:ss/1"
    else:
        assert spec[4] == "user@a" and spec[5] == "p:ss/1"

    assert (
        tg_client.sanitize_error(
            RuntimeError("proxy http://alice:topsecret@1.2.3.4:8080 fail")
        )
        == "proxy http://***@1.2.3.4:8080 fail"
    )

    # 2. Missing telethon package returns None cleanly
    cfg = make_parser_config(
        "telegram", api_id="12345", api_hash="abcdef", cookies="sess1"
    )
    pool_no_tg = tg_client.TelegramClientPool(cfg)
    finder = _BlockTelethonFinder()
    saved_modules = {
        k: v
        for k, v in list(sys.modules.items())
        if k == "telethon" or k.startswith("telethon.")
    }
    try:
        for k in saved_modules:
            sys.modules.pop(k, None)
        sys.meta_path.insert(0, finder)
        assert await pool_no_tg.get_client() is None
    finally:
        if finder in sys.meta_path:
            sys.meta_path.remove(finder)
        sys.modules.update(saved_modules)

    # 3. Pool enforces flood_sleep_threshold=15, cleans up on connect error, hot-reloads proxy
    created: list[dict] = []

    class FakeTGClient:
        def __init__(self, session, api_id, api_hash, **kwargs):
            self.kwargs = kwargs
            self.connected = False
            self.disconnected = False
            created.append({"client": self, "kwargs": kwargs})

        def is_connected(self):
            return self.connected

        async def connect(self):
            if self.kwargs.get("proxy") == "FAIL_PROXY":
                raise ConnectionError("http://u:secret@127.0.0.1:9999 refused")
            self.connected = True

        async def is_user_authorized(self):
            return True

        async def disconnect(self):
            self.connected = False
            self.disconnected = True

    fake_telethon = sys.modules["telethon"]
    import telethon.sessions as tg_sessions

    class FakeStringSession:
        def __init__(self, value: str = ""):
            self.value = value

        @staticmethod
        def save(session) -> str:
            return getattr(session, "value", "")

    monkeypatch.setattr(fake_telethon, "TelegramClient", FakeTGClient, raising=False)
    monkeypatch.setattr(tg_sessions, "StringSession", FakeStringSession, raising=False)
    monkeypatch.setattr(
        tg_client,
        "parse_telethon_proxy",
        lambda p: "FAIL_PROXY" if p == "http://fail:1" else p,
    )

    cfg.parser.telegram.use_proxy = True
    cfg.network.proxy = "http://fail:1"
    pool = tg_client.TelegramClientPool(cfg)
    with pytest.raises(ConnectionError):
        await pool.get_client()
    assert pool._client is None and created[-1]["client"].disconnected is True
    assert created[-1]["kwargs"]["flood_sleep_threshold"] == 15

    # Hot-update proxy -> creates client with proxy A, then proxy B disconnects A
    cfg.network.proxy = "http://127.0.0.1:7890"
    c1 = await pool.get_client()
    assert (
        c1 is created[-1]["client"]
        and created[-1]["kwargs"]["proxy"] == "http://127.0.0.1:7890"
    )

    cfg.network.proxy = "socks5://127.0.0.1:1080"
    c2 = await pool.get_client()
    assert c2 is not c1 and c1.disconnected is True
    assert created[-1]["kwargs"]["proxy"] == "socks5://127.0.0.1:1080"
    await pool.close()
    assert c2.disconnected is True


@pytest.mark.asyncio
async def test_telegram_socks_connector_and_qr_login(make_parser_config, monkeypatch):
    from data.plugins.astrbot_plugin_parser.core.parsers.telegram import (
        client as tg_client,
    )
    from telethon.errors import (
        FloodWaitError,
        SessionPasswordNeededError,
        UnauthorizedError,
    )

    # 2. SOCKS5 web & downloader ProxyConnector creation + resource cleanup
    parser = _make_tg_parser(make_parser_config, use_proxy=True)
    parser.cfg.network.proxy = "socks5h://u%3A1:p%402@127.0.0.1:1080"
    try:
        try:
            import aiohttp_socks  # noqa: F401

            web_session = parser.session
            dl_session = parser.downloader.client
            assert isinstance(web_session.connector, aiohttp_socks.ProxyConnector)
            assert isinstance(dl_session.connector, aiohttp_socks.ProxyConnector)
        except ImportError:
            with pytest.raises(ValueError):
                _ = parser.session
    finally:
        await parser._resources.aclose()
    assert parser._session is None
    assert parser.downloader._client is None

    # 3. QR login recreate() refresh on timeout, 2FA non-misleading status, and check() discrimination
    qr_cfg = make_parser_config("telegram", api_id="12345", api_hash="hash123")
    fake_telethon = sys.modules["telethon"]

    # 3a. Recreate refresh then succeed
    recreated = {"count": 0}

    class RefreshQRLogin:
        def __init__(self):
            self.url = "tg://login?token=first"
            self.expires = datetime.now(tz=UTC) + timedelta(seconds=30)

        async def wait(self, timeout=None):
            assert timeout is not None and timeout <= 28.0
            if recreated["count"] == 0:
                raise TimeoutError()
            return SimpleNamespace(id=1)

        async def recreate(self):
            recreated["count"] += 1
            self.url = "tg://login?token=second"
            self.expires = datetime.now(tz=UTC) + timedelta(seconds=30)

    class FakeQRClient:
        def __init__(self, session, api_id, api_hash, **kwargs):
            self.session = session
            self.session.value = "saved-qr-session"
            self.disconnected = False

        async def connect(self):
            pass

        async def qr_login(self):
            return RefreshQRLogin()

        async def disconnect(self):
            self.disconnected = True

    monkeypatch.setattr(fake_telethon, "TelegramClient", FakeQRClient, raising=False)
    import telethon.sessions as tg_sessions

    class FakeQRStringSession:
        def __init__(self, value: str = ""):
            self.value = value

        @staticmethod
        def save(session) -> str:
            return getattr(session, "value", "")

    monkeypatch.setattr(
        tg_sessions, "StringSession", FakeQRStringSession, raising=False
    )
    qr = tg_client.TelegramQRLogin(qr_cfg)
    events = [ev async for ev in qr.run()]
    assert recreated["count"] == 1
    assert [getattr(e, "status", type(e)) for e in events] == [
        LoginStatus.QR_READY,
        LoginStatus.QR_READY,
        LoginCredential,
    ]
    assert events[-1].cookies == "saved-qr-session"

    # 3b. 2FA yields CREDENTIALS_REJECTED (not misleading VERIFICATION_REQUIRED)
    class TwoFAQRLogin:
        url = "tg://login?token=2fa"

        async def wait(self, timeout=None):
            raise SessionPasswordNeededError("2fa")

    class Fake2FAClient(FakeQRClient):
        async def qr_login(self):
            return TwoFAQRLogin()

    monkeypatch.setattr(fake_telethon, "TelegramClient", Fake2FAClient, raising=False)
    events_2fa = [ev async for ev in tg_client.TelegramQRLogin(qr_cfg).run()]
    assert events_2fa[-1].status is LoginStatus.CREDENTIALS_REJECTED

    # 3c. check() distinguishes explicit unauthorized (False) vs temporary RPC error (None)
    behavior = {"mode": "ok"}

    class FakeCheckClient:
        def __init__(self, session, api_id, api_hash, **kwargs):
            self.disconnected = False

        async def connect(self):
            pass

        async def __call__(self, request):
            if behavior["mode"] == "unauth":
                raise UnauthorizedError(request, "AUTH_KEY_UNREGISTERED")
            if behavior["mode"] == "flood":
                raise FloodWaitError(request=None, capture=10)
            return MagicMock()

        async def disconnect(self):
            self.disconnected = True

    monkeypatch.setattr(fake_telethon, "TelegramClient", FakeCheckClient, raising=False)
    checker = tg_client.TelegramQRLogin(qr_cfg)
    assert await checker.check("valid-sess") is True
    behavior["mode"] = "unauth"
    assert await checker.check("revoked-sess") is False
    behavior["mode"] = "flood"
    assert await checker.check("temp-err-sess") is None
