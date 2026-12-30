"""小红书搜索和选中笔记的离线回归。"""

import json
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp import ClientConnectionError
from data.plugins.astrbot_plugin_parser.core.exception import (
    ContentUnavailableError,
    LoginRequiredError,
    VerificationRequiredError,
)
from data.plugins.astrbot_plugin_parser.core.models import MediaSource, VideoContent
from data.plugins.astrbot_plugin_parser.core.parsers.xiaohongshu import (
    XiaohongshuParser,
)
from data.plugins.astrbot_plugin_parser.core.service import ParserService

_COOKIES = "a1=demo; web_session=test; unrelated=ignore"
_NOTE = "a" * 24
_VIDEO = "b" * 24


def _item(note_id=_NOTE, kind="normal", **card):
    return {
        "model_type": "note",
        "id": note_id,
        "xsec_token": "test+/=",
        "note_card": {"type": kind, "display_title": "示例笔记", **card},
    }


def _page(*items):
    return json.dumps({"code": 0, "success": True, "data": {"items": items}})


@pytest.mark.asyncio
async def test_search_preserves_page_and_loads_selected_note(
    make_parser, http, body_response, response
):
    parser = make_parser(XiaohongshuParser, cookies=_COOKIES)
    service = ParserService(parser.cfg)
    service._parsers[parser.platform.name] = parser
    note = _item(
        user={
            "nick_name": "小明",
            "user_id": "c" * 24,
            "avatar": "//sns-avatar.xhscdn.com/a.jpg",
        },
        cover={"url_default": "http://sns-img.xhscdn.com/cover.jpg"},
        interact_info={
            "liked_count": "1.2万",
            "collected_count": "0",
            "shared_count": "3",
            "comment_count": "12",
        },
    )
    video = _item(_VIDEO, "video", video={"capa": {"duration": 36}})
    http.post.side_effect = [body_response(_page(note, video))]

    assert parser.supports_search
    first, second = await service.search("xiaohongshu", "中文 搜索", page=2, count=1)
    http.get.assert_not_called()
    request = http.post.call_args
    assert request.args == (
        "https://edith.xiaohongshu.com/api/sns/web/v1/search/notes",
    )
    body = json.loads(request.kwargs["data"])
    assert (body["keyword"], body["page"], body["page_size"]) == ("中文 搜索", 2, 1)
    assert body["search_id"] and body["note_type"] == 0
    assert request.kwargs["allow_redirects"] is False
    headers = request.kwargs["headers"]
    assert headers["Cookie"] == "a1=demo; web_session=test"
    assert headers["X-S"] and headers["X-T"]
    assert first.platform.name == "xiaohongshu" and first.contents is None
    assert (first.source_id, first.title) == (_NOTE, "示例笔记")
    assert first.author.name == "小明" and first.author.source_id == "c" * 24
    assert isinstance(first.author.avatar, MediaSource)
    assert isinstance(first.cover.source, MediaSource)
    assert (
        first.like_count,
        first.favorite_count,
        first.share_count,
        first.comment_count,
    ) == (12000, 0, 3, 12)
    assert first.approximate_counts == {"like_count": "1.2万"}
    assert second.duration == 36 and second.contents is None
    assert parser.search_url(first.url)[1]["note_id"] == _NOTE
    assert parse_qs(urlsplit(second.url).query)["xsec_token"] == ["test+/="]

    detail = {
        "type": "video",
        "title": "选中的视频",
        "desc": "简介",
        "time": 0,
        "user": {"nickName": "小明", "avatar": ""},
        "video": {
            "media": {
                "stream": {
                    "h264": [{"masterUrl": "https://sns-video.xhscdn.com/demo.mp4"}]
                }
            }
        },
    }
    state = {"noteData": {"data": {"noteData": detail}}}
    http.get.side_effect = [
        response(html=f"<script>window.__INITIAL_STATE__={json.dumps(state)}</script>")
    ]
    selected = await service.parse_search_result(second)
    assert selected.source_id == _VIDEO and selected.title == "选中的视频"
    assert selected.duration == 36 and isinstance(selected.contents[0], VideoContent)
    assert parse_qs(urlsplit(http.get.call_args.args[0]).query)["xsec_token"] == [
        "test+/="
    ]


@pytest.mark.asyncio
async def test_search_filters_non_notes_duplicates_and_untrusted_images(
    make_parser, http, body_response, downloader
):
    parser = make_parser(XiaohongshuParser, cookies=_COOKIES)
    note = _item(
        display_title="",
        title="标题",
        user={"nickname": "作者", "avatar": "https://xhscdn.com.invalid/a.jpg"},
        cover={"url_default": "https://example.invalid/a.jpg"},
    )
    http.post.side_effect = [
        body_response(
            _page(
                None,
                {"model_type": "hot_query"},
                _item("../invalid"),
                _item(_VIDEO, "live"),
                {**_item(), "xsec_token": ""},
                note,
                _item(),
            )
        ),
        body_response(_page()),
    ]
    (post,) = await parser.search("笔记")
    assert post.title == "标题" and post.cover is None and post.author.avatar is None
    downloader.download.assert_not_called()
    assert await parser.search("无结果") == []


@pytest.mark.asyncio
async def test_search_checks_input_and_login_before_request(make_parser, http):
    parser = make_parser(XiaohongshuParser, cookies="a1=demo")
    assert await parser.search("   ") == []
    assert await parser.search("笔记", count=0) == []
    assert await parser.search("笔记", page=0) == []
    with pytest.raises(LoginRequiredError):
        await parser.search("笔记")
    http.post.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (401, "", LoginRequiredError),
        (200, '{"code":-100}', LoginRequiredError),
        (461, "", VerificationRequiredError),
        (200, '{"code":-13020}', VerificationRequiredError),
        (503, "", ContentUnavailableError),
        (200, "not json", ContentUnavailableError),
        (200, '{"code":0,"data":{"items":{}}}', ContentUnavailableError),
        (200, '{"code":1,"msg":"untrusted"}', ContentUnavailableError),
    ],
)
async def test_search_reports_rejected_or_invalid_response(
    make_parser, http, body_response, status, body, error
):
    parser = make_parser(XiaohongshuParser, cookies=_COOKIES)
    reply = body_response(body)
    reply.status = status
    http.post.side_effect = [reply]
    with pytest.raises(error) as exc:
        await parser.search("笔记")
    assert "untrusted" not in str(exc.value)


@pytest.mark.asyncio
async def test_search_reports_connection_failure(make_parser, http):
    parser = make_parser(XiaohongshuParser, cookies=_COOKIES)
    http.post.side_effect = ClientConnectionError()
    with pytest.raises(ContentUnavailableError) as exc:
        await parser.search("笔记")
    assert isinstance(exc.value.__cause__, ClientConnectionError)
