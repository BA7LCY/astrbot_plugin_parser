"""Test QQ number search and selection of a returned QQ Zone post."""

import json
from unittest.mock import AsyncMock

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import ParseException
from data.plugins.astrbot_plugin_parser.core.models import (
    ImageContent,
    MediaSource,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers.qzone import QZoneParser
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import (
    body_text,
    contents_of_type,
)


@pytest.mark.asyncio
async def test_search_extracts_qq_number_and_loads_selected_detail(
    make_parser, http, response, downloader
):
    parser = make_parser(QZoneParser, cookies="uin=o11111; p_skey=test-key")
    parser.cfg.collection.max_comments = 1
    service = ParserService(parser.cfg)
    service._parsers["qzone"] = parser
    thumbnail = "https://example.photo.store.qq.com/thumbnail.jpg"
    image = "https://example.photo.store.qq.com/image.jpg"
    second_image = "https://example.photo.store.qq.com/second.jpg"
    video = "https://example.gtimg.cn/video.mp4"
    avatar = "https://q4.qlogo.cn/headimg_dl?dst_uin=123456789&spec=640"
    portrait = "https://qzone.qq.com/example/avatar.jpg"
    downloader.download.side_effect = lambda url, **_: MediaSource.from_url(
        url, AsyncMock()
    )
    row = {
        "uin": 123456789,
        "tid": "post-a",
        "name": "Alice",
        "content": "Preview",
        "created_time": 1700000000,
        "pic": [{"url2": thumbnail}],
    }
    full_text = (
        "Opening paragraph.\n\n" + "The rest of the long post. " * 40 + "The end."
    )
    detail = {
        **row,
        "code": 0,
        "content": "Opening paragraph.",
        "pic": [{"url2": image}, {"url2": second_image}],
        "video": [{"url3": video}],
        "cmtnum": 1,
        "commentlist": [{"name": "Bob", "content": "A comment"}],
    }
    http.get.side_effect = None
    http.get.return_value = response(
        html=json.dumps(
            {"code": 0, "msglist": [row, {"tid": "post-b", "portrait": portrait}]}
        )
    )

    results = await service.search(
        "qzone", "帮我看看 QQ １２３４５６７８９ 最近 5 条说说", page=2, count=5
    )

    assert [post.source_id for post in results] == ["post-a", "post-b"]
    candidate = results[0]
    assert candidate.contents is None
    assert candidate.url == "https://user.qzone.qq.com/123456789/mood/post-a"
    assert candidate.title == ""
    assert candidate.summary == "Preview"
    assert candidate.author and candidate.author.name == "Alice"
    assert candidate.author.avatar and candidate.author.avatar.url == avatar
    assert results[1].author and results[1].author.avatar
    assert results[1].author.avatar.url == portrait
    assert candidate.timestamp == 1700000000
    assert candidate.cover is not None and candidate.cover.source.url == thumbnail
    request = http.get.call_args
    assert request.args[0].endswith("/emotion_cgi_msglist_v6")
    params = request.kwargs["params"]
    assert (params["uin"], params["pos"], params["num"]) == ("123456789", 5, 5)
    assert params["need_comment"] == 0

    def detail_response(_url, *, params, **_kwargs):
        payload = {**detail, "has_more_con": 1}
        if params.get("not_trunc_con") == 1:
            payload = {**detail, "content": full_text, "has_more_con": 0}
        return response(html=f"_preloadCallback({json.dumps(payload)})")

    http.get.side_effect = detail_response
    post = await service.parse_search_result(candidate)

    request = http.get.call_args
    assert request.args[0].endswith("/emotion_cgi_msgdetail_v6")
    params = request.kwargs["params"]
    assert (params["uin"], params["tid"]) == ("123456789", "post-a")
    assert post.author and post.author.avatar and post.author.avatar.url == avatar
    assert post.title == ""
    assert body_text(post) == full_text
    images = contents_of_type(post, ImageContent)
    assert [entry.source.url for entry in images] == [image, second_image]
    assert post.cover is images[0]
    assert len(contents_of_type(post, VideoContent)) == 1
    assert [comment.text for comment in post.comments] == ["A comment"]


@pytest.mark.asyncio
async def test_search_does_not_query_without_digits(make_parser, http):
    parser = make_parser(QZoneParser)

    assert await parser.search("帮我找说说") == []
    http.get.assert_not_called()


@pytest.mark.asyncio
async def test_search_distinguishes_denied_access_from_empty_feed(
    make_parser, http, response
):
    parser = make_parser(QZoneParser, cookies="uin=o11111; p_skey=test-key")
    http.get.side_effect = [
        response(html='{"code": -403}'),
        response(html='{"code": 0, "msglist": null}'),
    ]

    with pytest.raises(ParseException, match="无权查看"):
        await parser.search("123456789")
    assert await parser.search("123456789") == []
