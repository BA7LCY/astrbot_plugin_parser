"""Exercise Zhihu keyword search through the search_v3 endpoint."""

import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from curl_cffi.requests import RequestsError

from data.plugins.astrbot_plugin_parser.core.exception import (
    ContentUnavailableError,
    LoginRequiredError,
)
from data.plugins.astrbot_plugin_parser.core.models import ImageContent, MediaSource
from data.plugins.astrbot_plugin_parser.core.parsers.zhihu import ZhihuParser
from data.plugins.astrbot_plugin_parser.core.parsers.zhihu import request as zhihu_http
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import download_calls

SEARCH_API = "https://www.zhihu.com/api/v4/search_v3"
AVATAR_URL = "https://picx.zhimg.com/avatar.jpg"
COVER_URL = "https://pic1.zhimg.com/cover.jpg"
THUMBNAIL_URL = "https://pic4.zhimg.com/thumbnail.jpg"
TIMESTAMP = 1700000000
COOKIES = "z_c0=fixture; d_c0=fixture"


@pytest.fixture
def zhihu_get(monkeypatch):
    get = AsyncMock(side_effect=AssertionError("Unexpected Zhihu request"))
    monkeypatch.setattr(zhihu_http.AsyncSession, "get", get)
    return get


def _reply(
    payload: object,
    *,
    status: int = 200,
    url: str = SEARCH_API,
) -> SimpleNamespace:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return SimpleNamespace(status_code=status, url=url, text=text)


def _payload(*entries: object) -> dict:
    return {"data": list(entries), "paging": {"is_end": True}}


def _entry(obj: object, entry_type: str = "search_result") -> dict:
    return {"type": entry_type, "object": obj}


def _answer(
    answer_id: object = 900000001,
    question_id: object = 19550001,
    **overrides: object,
) -> dict:
    answer = {
        "type": "answer",
        "id": answer_id,
        "excerpt": "Python <em>爬虫</em> &amp; 数据采集",
        "content": "<p>Python 爬虫正文</p>",
        "voteup_count": 1287,
        "comment_count": 43,
        "favorites_count": 12,
        "created_time": TIMESTAMP,
        "updated_time": TIMESTAMP + 60,
        "author": {
            "name": "Alice",
            "id": "user-1",
            "url_token": "alice",
            "headline": "后端工程师",
            "avatar_url": AVATAR_URL,
        },
        "question": {"id": question_id, "title": "Python 适合做爬虫吗？"},
    }
    answer.update(overrides)
    return answer


def _article(article_id: object = 900000003, **overrides: object) -> dict:
    article = {
        "type": "article",
        "id": article_id,
        "title": "分布式爬虫架构小结",
        "excerpt": "多节点共享队列，布隆过滤器做去重",
        "voteup_count": 89,
        "comment_count": 5,
        "zfav_count": 34,
        "created_time": TIMESTAMP + 10,
        "author": {"name": "架构笔记"},
        "thumbnail_info": {
            "thumbnails": [{"url": COVER_URL, "width": 640, "height": 360}]
        },
    }
    article.update(overrides)
    return article


@pytest.mark.asyncio
async def test_search_returns_parseable_candidates(make_parser, zhihu_get, downloader):
    parser = make_parser(ZhihuParser, cookies=COOKIES)
    answer = _answer()
    article = _article()
    question = {
        "type": "question",
        "id": 19550002,
        "title": "常见反爬策略有哪些？",
        "excerpt": "汇总常见反爬策略",
        "visit_count": 12345,
        "created_time": TIMESTAMP + 20,
        "updated_time": TIMESTAMP + 30,
    }
    pin = {
        "type": "pin",
        "id": 123456789,
        "excerpt_title": "我的想法",
        "excerpt": "想法正文",
        "voteup_count": 7,
        "comment_count": 1,
        "created": TIMESTAMP + 40,
        "author": {"name": "Bob", "id": "user-2", "url_token": "bob"},
    }
    zhihu_get.side_effect = [
        _reply(_payload(_entry(answer), _entry(article), _entry(question), _entry(pin)))
    ]

    posts = await parser.search("Python 爬虫", count=20)

    assert parser.supports_search
    assert [post.source_id for post in posts] == [
        "900000001",
        "900000003",
        "19550002",
        "123456789",
    ]
    assert all(post.platform.name == "zhihu" for post in posts)
    assert all(post.contents is None for post in posts)
    assert all(parser.search_url(post.url) for post in posts)
    assert [post.url for post in posts] == [
        "https://www.zhihu.com/question/19550001/answer/900000001",
        "https://zhuanlan.zhihu.com/p/900000003",
        "https://www.zhihu.com/question/19550002",
        "https://www.zhihu.com/pin/123456789",
    ]

    first = posts[0]
    assert first.title == "Python 适合做爬虫吗？"
    assert first.summary == "Python 爬虫 & 数据采集"
    assert first.author is not None and first.author.name == "Alice"
    assert first.author.source_id == "user-1"
    assert first.author.description == "后端工程师"
    assert first.author.profile_url == "https://www.zhihu.com/people/alice"
    assert isinstance(first.author.avatar, MediaSource)
    assert (
        first.timestamp,
        first.updated_at,
        first.like_count,
        first.comment_count,
        first.favorite_count,
    ) == (TIMESTAMP, TIMESTAMP + 60, 1287, 43, 12)

    second = posts[1]
    assert second.title == "分布式爬虫架构小结"
    assert isinstance(second.cover, ImageContent)
    assert isinstance(second.cover.source, MediaSource)
    assert second.author is not None and second.author.name == "架构笔记"
    assert second.author.avatar is None
    assert (
        second.timestamp,
        second.like_count,
        second.comment_count,
        second.favorite_count,
    ) == (TIMESTAMP + 10, 89, 5, 34)

    third = posts[2]
    assert third.title == "常见反爬策略有哪些？"
    assert third.summary == "汇总常见反爬策略"
    assert third.view_count == 12345
    assert third.author is None

    fourth = posts[3]
    assert fourth.title == "我的想法"
    assert fourth.summary == "想法正文"
    assert fourth.author is not None and fourth.author.name == "Bob"
    assert (fourth.timestamp, fourth.like_count, fourth.comment_count) == (
        TIMESTAMP + 40,
        7,
        1,
    )

    request = zhihu_get.call_args
    parts = urlsplit(request.args[0])
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == SEARCH_API
    assert parse_qs(parts.query) == {
        "t": ["general"],
        "q": ["Python 爬虫"],
        "correction": ["1"],
        "offset": ["0"],
        "limit": ["20"],
    }
    assert request.kwargs["impersonate"] == "chrome"
    headers = request.kwargs["headers"]
    assert headers["x-requested-with"] == "fetch"
    assert headers["accept"] == "application/json, text/plain, */*"
    assert headers["referer"] == (
        "https://www.zhihu.com/search?type=content&q=Python%20%E7%88%AC%E8%99%AB"
    )
    assert "z_c0=fixture" in headers["cookie"]
    assert "d_c0=fixture" in headers["cookie"]
    assert headers["x-zse-93"] == "101_3_3.0"
    assert re.fullmatch(r"2\.0_[A-Za-z0-9+/=]+", headers["x-zse-96"])

    downloads = download_calls(downloader, ".jpg")
    assert {call.args[0] for call in downloads} == {AVATAR_URL, COVER_URL}
    assert all(
        call.kwargs["impersonate"] == "chrome"
        and "cookie" not in call.kwargs["headers"]
        and "x-zse-96" not in call.kwargs["headers"]
        and call.kwargs["headers"]["referer"] == headers["referer"]
        for call in downloads
    )


@pytest.mark.asyncio
async def test_search_pushes_page_and_count_to_request(make_parser, zhihu_get):
    parser = make_parser(ZhihuParser, cookies=COOKIES)
    zhihu_get.side_effect = [_reply(_payload()), _reply(_payload())]

    assert await parser.search("Python", page=3, count=20) == []
    assert await parser.search("Python", page=0, count=100) == []
    assert await parser.search("   ", count=10) == []
    assert await parser.search("Python", count=0) == []
    assert await parser.search("Python", page=2, count=0) == []

    assert zhihu_get.call_count == 2
    queries = [
        parse_qs(urlsplit(call.args[0]).query) for call in zhihu_get.call_args_list
    ]
    assert [query["offset"] for query in queries] == [["40"], ["0"]]
    assert [query["limit"] for query in queries] == [["20"], ["20"]]


@pytest.mark.asyncio
async def test_search_dedupes_and_skips_invalid_rows(
    make_parser, zhihu_get, downloader
):
    parser = make_parser(ZhihuParser, cookies=COOKIES)
    entries = [
        _entry(_answer(), entry_type="knowledge_ad"),
        _entry({"type": "zvideo", "id": 1001, "title": "视频"}),
        _entry({"type": "people", "id": 1002, "name": "用户"}),
        _entry(_answer(900000001)),
        _entry(_answer(900000001, excerpt="重复条目")),
        _entry(_answer(0)),
        _entry(_answer(True)),
        _entry(_answer("bad")),
        _entry(_answer(900000002, question_id=0)),
        _entry(_answer(900000003, question_id="bad")),
        _entry(_article("0")),
        _entry(_article(True)),
        _entry(_answer(900000020, type=["answer"])),
        _entry({"type": {"unexpected": True}, "id": 900000021}),
        _entry({"type": 123, "id": 900000022}),
        "not a dict",
        _entry(
            _answer(
                900000010,
                title="",
                excerpt="",
                content="",
                question={"id": 19550001, "title": ""},
                author={
                    "name": "Untrusted",
                    "avatar_url": "https://evil.example/a.jpg",
                },
            )
        ),
        _entry(
            _article(
                900000011,
                title="",
                excerpt="  ",
                thumbnail_info={
                    "thumbnails": [
                        {"url": "http://pic1.zhimg.com/insecure.jpg"},
                        {"url": "https://evil.zhimg.com.evil.com/cover.jpg"},
                    ]
                },
                author={"name": "Bob", "avatar_url": "https://evil.example/avatar.jpg"},
            )
        ),
        _entry(
            _answer(
                900000012,
                excerpt="长摘要" * 100,
                title="长摘要文章",
            )
        ),
        _entry(
            _article(
                900000013,
                title="",
                excerpt="",
                thumbnail_info=None,
                thumbnail="https://evil.example/x.jpg",
            )
        ),
        _entry(
            {
                "type": "pin",
                "id": 900000014,
                "excerpt_title": "",
                "excerpt": "只有正文的想法",
                "thumbnail_info": {"thumbnails": [THUMBNAIL_URL]},
            }
        ),
        _entry({"type": "pin", "id": 900000015, "excerpt": "", "content": []}),
    ]
    zhihu_get.side_effect = [_reply(_payload(*entries))]

    posts = await parser.search("Python", count=20)

    assert [post.source_id for post in posts] == [
        "900000001",
        "900000010",
        "900000011",
        "900000012",
        "900000013",
        "900000014",
        "900000015",
    ]
    duplicate = posts[0]
    assert duplicate.summary == "Python 爬虫 & 数据采集"

    fallback_answer = posts[1]
    assert fallback_answer.title == "知乎回答"
    assert fallback_answer.summary == ""
    assert fallback_answer.author is not None
    assert fallback_answer.author.name == "Untrusted"
    assert fallback_answer.author.avatar is None

    untrusted_article = posts[2]
    assert untrusted_article.title == "知乎文章"
    assert untrusted_article.cover is None
    assert untrusted_article.author is not None
    assert untrusted_article.author.avatar is None

    long_summary = posts[3]
    assert long_summary.summary.endswith("…")
    assert len(long_summary.summary) == 201
    assert long_summary.summary.startswith("长摘要")

    empty_article = posts[4]
    assert empty_article.title == "知乎文章"
    assert empty_article.summary == ""
    assert empty_article.cover is None

    titled_pin = posts[5]
    assert titled_pin.title == "只有正文的想法"
    assert titled_pin.summary == ""
    assert isinstance(titled_pin.cover, ImageContent)
    assert isinstance(titled_pin.cover.source, MediaSource)

    empty_pin = posts[6]
    assert empty_pin.title == "知乎想法"
    assert empty_pin.summary == ""

    downloads = download_calls(downloader, ".jpg")
    assert {call.args[0] for call in downloads} == {AVATAR_URL, THUMBNAIL_URL}
    assert all("cookie" not in call.kwargs["headers"] for call in downloads)


@pytest.mark.asyncio
async def test_search_without_cookie_requires_login(make_parser, zhihu_get):
    parser = make_parser(ZhihuParser)

    with pytest.raises(LoginRequiredError, match="Cookie"):
        await parser.search("Python")

    zhihu_get.assert_not_awaited()


@pytest.mark.asyncio
async def test_search_without_d_c0_requires_login(make_parser, zhihu_get):
    parser = make_parser(ZhihuParser, cookies="z_c0=fixture")

    with pytest.raises(LoginRequiredError, match="d_c0"):
        await parser.search("Python")

    zhihu_get.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        _reply({"error": {"need_login": True, "code": 40353}}, status=403),
        _reply({"error": {"code": 10003, "message": "needs signature"}}, status=403),
        _reply({"error": {"message": "unauthorized"}}, status=401),
        _reply("", status=302, url="https://www.zhihu.com/signin"),
    ],
    ids=["need-login", "code-10003", "unauthorized", "redirect"],
)
async def test_search_reports_rejected_cookie(make_parser, zhihu_get, reply):
    parser = make_parser(ZhihuParser, cookies=COOKIES)
    zhihu_get.side_effect = [reply, reply, reply]

    with pytest.raises(LoginRequiredError, match="Cookie"):
        await parser.search("Python")

    assert zhihu_get.call_count == 3
    assert [call.kwargs["impersonate"] for call in zhihu_get.call_args_list] == [
        "chrome",
        "safari_ios",
        "chrome_android",
    ]


@pytest.mark.asyncio
async def test_search_falls_back_to_next_browser_profile(
    make_parser, zhihu_get, downloader
):
    parser = make_parser(ZhihuParser, cookies=COOKIES)
    zhihu_get.side_effect = [
        _reply("Access denied", status=403),
        _reply(_payload(_entry(_answer()))),
    ]

    posts = await parser.search("Python")

    assert [post.source_id for post in posts] == ["900000001"]
    assert [call.kwargs["impersonate"] for call in zhihu_get.call_args_list] == [
        "chrome",
        "safari_ios",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        _reply("not json"),
        _reply({"HitLabels": None}, status=400),
        _reply({"error": "unexpected"}, status=500),
        _reply([1, 2, 3]),
        _reply({"data": None}),
        _reply({"data": {}}),
    ],
    ids=["invalid-json", "http-400", "http-500", "list", "null-data", "dict-data"],
)
async def test_search_rejects_invalid_responses(make_parser, zhihu_get, reply):
    parser = make_parser(ZhihuParser, cookies=COOKIES)
    zhihu_get.side_effect = [reply, reply, reply]

    with pytest.raises(ContentUnavailableError, match="暂不可用"):
        await parser.search("Python")

    assert zhihu_get.call_count == 3


@pytest.mark.asyncio
async def test_search_converts_transport_errors(make_parser, zhihu_get):
    parser = make_parser(ZhihuParser, cookies=COOKIES)
    error = RequestsError("network down")
    zhihu_get.side_effect = [error, error, error]

    with pytest.raises(ContentUnavailableError, match="暂不可用") as exc_info:
        await parser.search("Python")

    assert exc_info.value.__cause__ is error
