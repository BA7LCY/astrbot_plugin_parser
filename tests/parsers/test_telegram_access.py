"""Regression checks for Telegram access boundaries and web/MTProto fallback."""

from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from data.plugins.astrbot_plugin_parser.core.exception import (
    ParseException,
    RedirectException,
    SizeLimitException,
)
from data.plugins.astrbot_plugin_parser.core.models import VideoContent
from data.plugins.astrbot_plugin_parser.core.parsers.telegram import TelegramParser
from data.plugins.astrbot_plugin_parser.core.service import ParserService


@pytest_asyncio.fixture
async def tg(make_parser_config):
    cfg = make_parser_config("telegram", api_id="", api_hash="")
    parser = TelegramParser(cfg)
    parser.tg_pool.get_client = AsyncMock(return_value=None)
    service = ParserService(cfg)
    service._key_patterns = parser._key_patterns
    service._parser_map = dict.fromkeys(parser._handlers, parser)
    service._parsers = {"telegram": parser}
    try:
        yield parser, service
    finally:
        await parser.close_session()


@pytest.mark.asyncio
async def test_private_policy_and_cache(tg):
    parser, service = tg
    link = "https://t.me/c/12345/9/28"
    client = NS(
        get_entity=AsyncMock(return_value=NS(id=12345, megagroup=True, title="Test")),
        get_messages=AsyncMock(return_value=NS(id=28, message="private")),
    )
    parser.tg_pool.get_client.return_value = client
    for setting in (None, False, "false", 1):
        parser.mycfg.allow_private = setting
        with pytest.raises(ParseException):
            await service.parse_url(link)
    before = AsyncMock(return_value=True)
    assert (
        await service.parse_message(link, "demo:GroupMessage:1", before_parse=before)
        is None
    )
    before.assert_not_awaited()
    parser.tg_pool.get_client.assert_not_awaited()
    parser.mycfg.allow_private = True
    assert (await service.parse_message(link, "demo:GroupMessage:1")).url == link
    client.get_entity.assert_awaited_once_with(-1000000012345)
    parser.mycfg.allow_private = False
    with pytest.raises(ParseException):
        await service.parse_url(link, platform_name="telegram")
    client.get_messages.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entity",
    [
        NS(id=1, username="example", first_name="User"),
        NS(id=2, megagroup=True, username=None),
        NS(id=3, broadcast=True, username="different"),
        NS(id=4, broadcast=True, username="example", noforwards=True),
    ],
)
async def test_public_only_matching_channel(tg, entity):
    parser, service = tg
    parser.mycfg.allow_private = True
    parser._fetch_embed_html = AsyncMock(return_value="")
    client = NS(
        get_entity=AsyncMock(return_value=entity),
        get_messages=AsyncMock(return_value=NS(id=10, message="hidden")),
    )
    parser.tg_pool.get_client.return_value = client
    with pytest.raises(ParseException):
        await service.parse_url("https://t.me/example/10")
    client.get_messages.assert_not_awaited()


@pytest.mark.asyncio
async def test_public_alias_and_personal_shortcuts(tg):
    parser, service = tg
    parser._fetch_embed_html = AsyncMock(return_value="")
    for link in ("https://t.me/self/10", "https://t.me/example/2147483648"):
        with pytest.raises((ValueError, ParseException)):
            await service.parse_url(link)
    parser._fetch_embed_html.assert_not_awaited()
    parser.tg_pool.get_client.assert_not_awaited()
    client = NS(
        get_entity=AsyncMock(
            return_value=NS(
                id=9,
                megagroup=True,
                username="alt",
                usernames=[NS(active=True, username="Example")],
            )
        ),
        get_messages=AsyncMock(return_value=NS(id=10, message="public")),
    )
    parser.tg_pool.get_client.return_value = client
    assert (await service.parse_url("https://TeLegRam.Me/example/10")).contents[
        0
    ].text == "public"


@pytest.mark.asyncio
async def test_browser_fallback_and_cdn_guard(tg):
    parser, service = tg
    parser._fetch_embed_html = AsyncMock(
        return_value="""
    <a class="tgme_widget_message_video_player">
    <video src="https://cdn1.telesco.pe/file/example.mp4"></video>
    <div class="message_media_not_supported_label">This media is not supported in your browser</div>
    </a>"""
    )
    post = await service.parse_url("https://t.me/example/11")
    assert len(post.contents) == 1 and isinstance(post.contents[0], VideoContent)
    parser.tg_pool.get_client.assert_not_awaited()
    next_handler = AsyncMock()
    for url in (
        "https://outside.invalid/file/test",
        "http://cdn1.telesco.pe/file/test",
        "https://cdn1.telesco.pe:8443/file/test",
    ):
        with pytest.raises(RedirectException):
            await parser.downloader._check_media_host(NS(url=url), next_handler)
    next_handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_incomplete_and_oversized_serial_media(tg):
    parser, _ = tg

    async def download(msg, *, file, progress_callback=None):
        Path(file).write_bytes(b"short")
        if progress_callback:
            progress_callback(5, msg.total)
        return file

    for limit, total, error in (
        (9, 9, ParseException),
        (None, parser.cfg.max_size + 1, SizeLimitException),
    ):
        source = parser._telethon_download_source(
            client=NS(download_media=download),
            msg=NS(total=total),
            cache_name="tg_test.bin",
            max_size=limit,
        )
        with pytest.raises(error):
            await source.get_path()
        assert not list(parser.cfg.temp_dir.glob("*tg_test*"))
        assert not list(parser.cfg.temp_dir.glob(".*.part*"))


@pytest.mark.asyncio
async def test_private_id_and_protected_message(tg):
    parser, service = tg
    parser.mycfg.allow_private = True
    client = NS(
        get_entity=AsyncMock(return_value=NS(id=98765, broadcast=True)),
        get_messages=AsyncMock(
            return_value=NS(id=10, message="hidden", noforwards=True)
        ),
    )
    parser.tg_pool.get_client.return_value = client
    with pytest.raises(ParseException):
        await service.parse_url("https://t.me/c/12345/10")
    client.get_messages.assert_not_awaited()
    with pytest.raises(ParseException):
        await service.parse_url("https://t.me/c/98765/10")
    client.get_messages.assert_awaited_once()


@pytest.mark.asyncio
async def test_cdn_redirect_and_web_limits(tg, monkeypatch):
    from unittest.mock import MagicMock

    from aiohttp import ClientSession
    from yarl import URL

    parser, _ = tg
    handler = AsyncMock()
    middleware = parser.downloader.client._middlewares[0]
    await middleware(NS(url=URL("https://cdn1.telesco.pe/file/video")), handler)
    with pytest.raises(RedirectException):
        await middleware(
            NS(url=URL("https://cdn1.telesco.pe.invalid/file/video")), handler
        )
    handler.assert_awaited_once()
    response = MagicMock()
    response.status = 302
    request = MagicMock()
    request.return_value.__aenter__.return_value = response
    monkeypatch.setattr(ClientSession, "get", request)
    with pytest.raises(ParseException):
        await parser._fetch_embed_html("example", 1, single=False)
    assert request.call_args.kwargs["allow_redirects"] is False

    async def body(_):
        for _ in range(33):
            yield b"x" * 65536

    response.status = 200
    response.content.iter_chunked = body
    with pytest.raises(ParseException):
        await parser._fetch_embed_html("example", 1, single=False)


@pytest.mark.asyncio
async def test_cancel_waits_for_pending_write(tg, monkeypatch):
    import asyncio
    import os
    import threading

    from data.plugins.astrbot_plugin_parser.core.parsers.telegram import (
        parser as module,
    )

    if not hasattr(os, "pwrite"):
        pytest.skip("pwrite is only used on POSIX")
    parser, _ = tg
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    completed = threading.Event()
    original = module._pwrite_all

    def blocked_write(fd, data, offset):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(timeout=3)
        original(fd, data, offset)
        completed.set()

    async def chunks(*args, **kwargs):
        yield b"abc"

    monkeypatch.setattr(module, "_pwrite_all", blocked_write)
    task = asyncio.create_task(
        parser._parallel_download(
            NS(iter_download=chunks), NS(media=1), parser.cfg.temp_dir / "part", 3
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        await asyncio.sleep(0)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert completed.is_set()


@pytest.mark.asyncio
async def test_album_near_message_id_limit(tg):
    parser, _ = tg
    message = NS(id=2**31 - 1, grouped_id=7)

    async def fetch(entity, *, ids):
        assert all(0 < i <= message.id for i in ids)
        return [message]

    assert await parser._collect_album_messages(
        NS(get_messages=fetch), NS(), message, message.id
    ) == [message]
