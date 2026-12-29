"""Exercise GitHub repository, Issue, Pull Request and Discussion parsing."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.core.message.components import Image
from data.plugins.astrbot_plugin_parser.core.exception import (
    ContentUnavailableError,
    ParseException,
)
from data.plugins.astrbot_plugin_parser.core.models import (
    ImageContent,
    MarkdownContent,
    MediaSource,
    Post,
    TextContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers import GitHubParser
from data.plugins.astrbot_plugin_parser.core.renderer import PostCardRenderer
from data.plugins.astrbot_plugin_parser.core.sender import MessageSender
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import contents_of_type


@pytest.mark.asyncio
async def test_github_search_returns_parseable_repositories(
    make_parser, http, response, downloader
):
    parser = make_parser(GitHubParser)
    url = "https://github.com/example/project"
    avatar = "https://avatars.githubusercontent.com/u/42?v=4"
    http.get.side_effect = None
    http.get.return_value = response(
        {
            "items": [
                {
                    "id": 42,
                    "html_url": url,
                    "description": "Example repository",
                    "stargazers_count": 12,
                    "owner": {"avatar_url": avatar},
                },
                {
                    "id": 43,
                    "html_url": f"{url}.wiki",
                    "description": None,
                    "owner": {"avatar_url": "https://example.invalid/avatar.jpg"},
                },
                {"id": 44, "html_url": f"{url}/issues/1"},
            ]
        }
    )

    assert parser.supports_search
    assert await parser.search("  example language:python  ", page=2, count=3) == [
        Post(
            parser.platform,
            contents=None,
            source_id="42",
            title="example/project",
            url=url,
        ),
        Post(
            parser.platform,
            contents=None,
            source_id="43",
            title="example/project.wiki",
            url=f"{url}.wiki",
        ),
    ]
    downloader.download.assert_not_called()
    args, kwargs = http.get.call_args
    assert args == ("https://api.github.com/search/repositories",)
    assert kwargs["params"] == {
        "q": "example language:python",
        "page": 2,
        "per_page": 3,
    }
    assert {"authorization", "cookie"}.isdisjoint(
        header.lower() for header in kwargs["headers"]
    )


@pytest.mark.asyncio
async def test_selected_repository_sends_the_original_preview(
    make_parser, http, response, body_response, downloader, monkeypatch, tmp_path
):
    parser = make_parser(GitHubParser)
    url = "https://github.com/example/project"
    http.get.side_effect = [
        response(
            {
                "items": [
                    {
                        "id": 42,
                        "html_url": url,
                        "description": "Repository",
                        "stargazers_count": 12,
                    }
                ]
            }
        ),
        body_response(
            '<meta property="og:image" content="https://opengraph.githubassets.com/code/example/project">'
        ),
    ]
    path = tmp_path / "preview.jpg"
    path.write_bytes(b"image")
    downloader.download.return_value = MediaSource.from_path(path)
    service = ParserService(parser.cfg)
    monkeypatch.setattr(
        service, "get_parser", lambda name: parser if name == "github" else None
    )
    renderer = PostCardRenderer(parser.cfg, service)
    render_card = AsyncMock(return_value=None)
    monkeypatch.setattr(renderer, "render_card", render_card)
    sender = MessageSender(parser.cfg, service, renderer)
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    [candidate] = await parser.search("project")
    assert await sender.send_post(event, await service.parse_search_result(candidate))

    render_card.assert_not_awaited()
    event.send.assert_awaited_once()
    (image,) = event.send.await_args.args[0]
    assert isinstance(image, Image) and image.file == path.as_uri()


@pytest.mark.asyncio
async def test_github_search_rejects_missing_items(make_parser, http, response):
    parser = make_parser(GitHubParser)
    http.get.side_effect = None
    http.get.return_value = response({"total_count": 0})

    with pytest.raises(ParseException, match="无效结果"):
        await parser.search("example")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "headers"), [(403, {"X-RateLimit-Remaining": "0"}), (429, {})]
)
async def test_github_search_reports_rate_limit(
    make_parser, http, response, status, headers
):
    parser = make_parser(GitHubParser)
    http.get.side_effect = None
    http.get.return_value = response(status=status, headers=headers)

    with pytest.raises(ParseException, match="请求过于频繁"):
        await parser.search("example")


@pytest.mark.asyncio
async def test_github_repository_homepage_and_unsupported_paths(
    make_parser, http, body_response
):
    parser = make_parser(GitHubParser)
    url = "https://github.com/example/project"
    with pytest.raises(ParseException):
        parser.search_url(f"{url}/actions")
    with pytest.raises(ContentUnavailableError):
        await parser.parse(*parser.search_url("https://github.com/orgs/AstrBot"))
    http.get.side_effect = [
        body_response(
            '<meta property="og:image" content="https://opengraph.githubassets.com/code/example/project">'
        )
    ]
    result = await parser.parse(*parser.search_url(url))
    assert result.title == "example/project"
    assert len(contents_of_type(result, ImageContent)) == 1


@pytest.mark.asyncio
async def test_github_issue_parses_markdown_images_and_comments(
    make_parser, http, response, downloader
):
    parser = make_parser(GitHubParser)
    parser.cfg.collection.max_comments = 2
    url = "https://github.com/example/project/issues/7"
    issue = {
        "id": 700,
        "number": 7,
        "title": "图片问题",
        "state": "open",
        "body": (
            "## 描述\n\n"
            "第一段 ![截图](https://github.com/user-attachments/assets/pic1)\n\n"
            "```python\nprint(1)\n```"
        ),
        "user": {
            "login": "alice",
            "avatar_url": "https://avatars.githubusercontent.com/u/1?v=4",
        },
        "created_at": "2026-12-28T10:00:00Z",
        "updated_at": "2026-12-28T11:00:00Z",
        "comments": 2,
        "reactions": {"+1": 3},
    }
    comments = [
        {
            "id": 99,
            "body": (
                "评论正文 ![评论图]"
                "(https://user-images.githubusercontent.com/2/comment.png)"
            ),
            "user": {"login": "bob"},
            "created_at": "2026-12-28T10:05:00Z",
            "reactions": {"+1": 4},
        }
    ]
    http.get.side_effect = [response(issue), response(comments)]

    result = await parser.parse(*parser.search_url(url))

    assert result.url == url
    assert result.source_id == "700"
    assert result.title == "example/project #7 · 图片问题"
    assert result.author and result.author.name == "alice"
    assert result.author.profile_url == "https://github.com/alice"
    assert result.author.avatar is not None
    assert result.timestamp == int(datetime(2026, 12, 28, 10, tzinfo=UTC).timestamp())
    assert result.updated_at == int(datetime(2026, 12, 28, 11, tzinfo=UTC).timestamp())
    assert result.like_count == 3
    assert result.comment_count == 2
    assert result.extra == {"info": "open"}
    assert [type(item) for item in result.contents] == [
        MarkdownContent,
        ImageContent,
        MarkdownContent,
    ]
    assert "## 描述" in result.contents[0].text
    assert result.contents[1].alt == "截图"
    assert "```python\nprint(1)\n```" in result.contents[2].text
    assert result.comment_thread and result.comment_thread.state == "end"

    assert len(result.comments) == 1
    comment = result.comments[0]
    assert comment.author == "bob"
    assert comment.source_id == "99"
    assert comment.timestamp == int(datetime(2026, 12, 28, 10, 5, tzinfo=UTC).timestamp())
    assert comment.like_count == 4
    assert [type(item) for item in comment.contents] == [TextContent, ImageContent]
    assert comment.contents[0].text == "评论正文"
    assert comment.contents[1].alt == "评论图"

    calls = http.get.call_args_list
    assert calls[0].args == ("https://api.github.com/repos/example/project/issues/7",)
    assert calls[1].args == (
        "https://api.github.com/repos/example/project/issues/7/comments",
    )
    assert calls[1].kwargs["params"] == {"per_page": 2, "page": 1}
    assert {"authorization", "cookie"}.isdisjoint(
        header.lower() for header in calls[0].kwargs["headers"]
    )
    downloaded = [call.args[0] for call in downloader.download.call_args_list]
    assert "https://github.com/user-attachments/assets/pic1" in downloaded
    assert "https://user-images.githubusercontent.com/2/comment.png" in downloaded
    assert "https://avatars.githubusercontent.com/u/1?v=4" in downloaded


@pytest.mark.asyncio
async def test_github_issue_skips_comments_when_disabled(make_parser, http, response):
    parser = make_parser(GitHubParser)
    url = "https://github.com/example/project/issues/12"
    http.get.side_effect = [
        response(
            {
                "id": 1200,
                "number": 12,
                "title": "纯文本",
                "state": "closed",
                "body": "只有正文",
                "comments": 5,
            }
        )
    ]

    result = await parser.parse(*parser.search_url(url))

    assert result.comments == []
    assert result.comment_thread is None
    assert result.comment_count == 5
    assert http.get.call_count == 1


@pytest.mark.asyncio
async def test_github_issue_comment_pagination_and_failure(
    make_parser, http, response
):
    parser = make_parser(GitHubParser)
    parser.cfg.collection.max_comments = 2
    url = "https://github.com/example/project/issues/15"
    issue = {
        "id": 1500,
        "number": 15,
        "title": "翻页",
        "state": "open",
        "body": "正文",
        "comments": 3,
    }
    page_one = [
        {"id": 1, "body": "第一条", "user": {"login": "a"}},
        {"id": 2, "body": "第二条", "user": {"login": "b"}},
    ]
    page_two = [{"id": 3, "body": "第三条", "user": {"login": "c"}}]
    http.get.side_effect = [response(issue), response(page_one), response(page_two)]

    result = await parser.parse(*parser.search_url(url))
    assert len(result.comments) == 2
    assert result.comment_thread
    assert result.comment_thread.state == "more"
    assert result.comment_thread.next_position == 2

    page = await parser.get_comment_page(result.comment_thread, 2)
    assert [comment.source_id for comment in page.items] == ["3"]
    assert page.next_position is None
    assert http.get.call_args_list[-1].kwargs["params"] == {
        "per_page": 2,
        "page": 2,
    }

    http.get.side_effect = [response(issue), response(status=500)]
    failed = await parser.parse(*parser.search_url(url))
    assert failed.comments == []
    assert failed.comment_thread
    assert failed.comment_thread.state == "retry_first"


@pytest.mark.asyncio
async def test_github_pull_parses_comments_reviews_and_inline_threads(
    make_parser, http, response, downloader
):
    parser = make_parser(GitHubParser)
    parser.cfg.collection.max_comments = 3
    url = "https://github.com/example/project/pull/8"
    pull = {
        "id": 800,
        "number": 8,
        "title": "代码审查测试",
        "state": "open",
        "body": (
            "修复登录 ![示意图]"
            "(https://private-user-images.githubusercontent.com/1/pr.png)"
        ),
        "user": {
            "login": "alice",
            "avatar_url": "https://avatars.githubusercontent.com/u/1?v=4",
        },
        "created_at": "2026-12-28T10:00:00Z",
        "updated_at": "2026-12-28T11:00:00Z",
        "comments": 1,
        "review_comments": 1,
        "reactions": {"+1": 2},
        "merged": False,
    }
    comments = [
        {
            "id": 101,
            "body": "一般评论",
            "user": {"login": "bob"},
            "created_at": "2026-12-28T10:05:00Z",
            "reactions": {"+1": 1},
        }
    ]
    reviews = [
        {
            "id": 201,
            "state": "APPROVED",
            "body": "LGTM",
            "user": {"login": "carol"},
            "submitted_at": "2026-12-28T10:10:00Z",
        },
        {
            "id": 202,
            "state": "COMMENTED",
            "body": "",
            "user": {"login": "carol"},
            "submitted_at": "2026-12-28T10:11:00Z",
        },
    ]
    review_comments = [
        {
            "id": 301,
            "body": "这里需要空值保护",
            "path": "core/a.py",
            "line": 12,
            "user": {"login": "carol"},
            "created_at": "2026-12-28T10:12:00Z",
        },
        {
            "id": 302,
            "body": "已修复",
            "path": "core/a.py",
            "line": 12,
            "user": {"login": "bob"},
            "created_at": "2026-12-28T10:13:00Z",
            "in_reply_to_id": 301,
        },
    ]
    http.get.side_effect = [
        response(pull),
        response(comments),
        response(reviews),
        response(review_comments),
    ]

    result = await parser.parse(*parser.search_url(url))

    assert result.url == url
    assert result.title == "example/project #8 · 代码审查测试"
    assert result.author and result.author.name == "alice"
    assert result.like_count == 2
    assert result.comment_count == 2
    assert result.extra == {"info": "open"}
    assert len(contents_of_type(result, ImageContent)) == 1
    assert downloaded_url(downloader, "private-user-images.githubusercontent.com/1/pr.png")

    assert [comment.source_id for comment in result.comments] == [
        "101",
        "review-201",
        "301",
    ]
    conversation, review, inline = result.comments
    assert conversation.author == "bob"
    assert conversation.text == "一般评论"
    assert review.author == "carol"
    assert "审查：APPROVED" in review.text
    assert "LGTM" in review.text
    assert inline.author == "carol"
    assert "core/a.py:12" in inline.text
    assert "这里需要空值保护" in inline.text
    assert len(inline.replies) == 1
    reply = inline.replies[0]
    assert reply.author == "bob"
    assert reply.source_id == "302"
    assert reply.reply_id == "301"
    assert reply.reply_name == "carol"
    assert reply.text == "已修复"
    assert result.comment_thread and result.comment_thread.state == "end"

    calls = http.get.call_args_list
    assert [call.args[0] for call in calls[1:]] == [
        "https://api.github.com/repos/example/project/issues/8/comments",
        "https://api.github.com/repos/example/project/pulls/8/reviews",
        "https://api.github.com/repos/example/project/pulls/8/comments",
    ]
    assert all(
        call.kwargs["params"] == {"per_page": 3, "page": 1}
        for call in calls[1:]
    )


@pytest.mark.asyncio
async def test_github_pull_comment_pagination_cursor(make_parser, http, response):
    parser = make_parser(GitHubParser)
    parser.cfg.collection.max_comments = 1
    url = "https://github.com/example/project/pull/9"
    pull = {
        "id": 900,
        "number": 9,
        "title": "分页 PR",
        "state": "open",
        "body": "正文",
        "comments": 1,
        "review_comments": 0,
    }
    comment = {
        "id": 11,
        "body": "第一条评论",
        "user": {"login": "alice"},
        "created_at": "2026-12-28T10:05:00Z",
    }
    http.get.side_effect = [
        response(pull),
        response([comment]),
        response([]),
        response([]),
        response([]),
    ]

    result = await parser.parse(*parser.search_url(url))
    assert result.comment_thread
    assert result.comment_thread.state == "more"
    cursor = result.comment_thread.next_position
    assert isinstance(cursor, str)
    assert cursor == '{"comments":2,"review_comments":0,"reviews":0}'

    page = await parser.get_comment_page(result.comment_thread, cursor)
    assert page.items == ()
    assert page.next_position is None
    assert http.get.call_count == 5
    assert http.get.call_args_list[-1].kwargs["params"] == {
        "per_page": 1,
        "page": 2,
    }


ISSUE_FALLBACK_HTML = """<!doctype html>
<html><head><title>回退 Issue · GitHub</title></head><body>
<script type="application/json">
{
  "payload": {
    "issueViewerRoute": {
      "data": {
        "repository": {
          "issue": {
            "databaseId": 6867743130,
            "number": 16,
            "title": "接口不可用时回退",
            "body": "Issue 正文",
            "createdAt": "2026-12-28T10:00:00Z",
            "updatedAt": "2026-12-28T11:00:00Z",
            "state": "OPEN",
            "author": {
              "login": "alice",
              "avatarUrl": "https://avatars.githubusercontent.com/u/1?v=4",
              "profileUrl": "https://github.com/alice"
            },
            "reactionGroups": [
              {"content": "THUMBS_UP", "reactors": {"totalCount": 3}}
            ],
            "totalCommentsCount": 2,
            "timelineItems": {
              "edges": [
                {
                  "node": {
                    "__typename": "IssueComment",
                    "databaseId": 8108835650,
                    "body": "回退评论",
                    "createdAt": "2026-12-28T10:05:00Z",
                    "author": {"login": "bob"},
                    "reactionGroups": [
                      {"content": "THUMBS_UP", "reactors": {"totalCount": 1}}
                    ]
                  }
                }
              ]
            }
          }
        }
      }
    }
  }
}
</script>
</body></html>
"""


@pytest.mark.asyncio
async def test_github_issue_falls_back_to_public_html_when_api_fails(
    make_parser, http, response, body_response
):
    parser = make_parser(GitHubParser)
    parser.cfg.collection.max_comments = 2
    url = "https://github.com/example/project/issues/16"
    http.get.side_effect = [
        response(status=403, headers={"X-RateLimit-Remaining": "0"}),
        body_response(ISSUE_FALLBACK_HTML),
    ]

    result = await parser.parse(*parser.search_url(url))

    assert result.title == "example/project #16 · 接口不可用时回退"
    assert result.source_id == "6867743130"
    assert result.author and result.author.name == "alice"
    assert result.like_count == 3
    assert result.extra == {"info": "open"}
    assert result.comment_count == 2
    assert [type(item) for item in result.contents] == [MarkdownContent]
    assert result.contents[0].text == "Issue 正文"
    assert result.comment_thread and result.comment_thread.state == "end"
    assert len(result.comments) == 1
    comment = result.comments[0]
    assert comment.source_id == "8108835650"
    assert comment.author == "bob"
    assert comment.text == "回退评论"
    assert comment.like_count == 1


PULL_FALLBACK_HTML = """<!doctype html>
<html><head><title>回退 PR · GitHub</title></head><body>
<h1><span class="f1 text-normal">修复接口回退</span><span class="sr-only"> - #8</span></h1>
<div class="js-discussion">
  <div class="js-comment-container">
    <a class="author" href="/alice">alice</a>
    <relative-time datetime="2026-12-28T10:00:00Z">Dec 28</relative-time>
    <div class="js-comment-body"><p>PR 描述</p></div>
  </div>
  <div id="issuecomment-101" class="timeline-comment-group timeline-comment">
    <a class="author" href="/bob">bob</a>
    <relative-time datetime="2026-12-28T10:05:00Z">Dec 28</relative-time>
    <div class="js-comment-body"><p>一般评论</p></div>
  </div>
  <div id="pullrequestreview-201" class="timeline-comment-group timeline-comment js-comment">
    <a class="author" href="/carol">carol</a>
    <relative-time datetime="2026-12-28T10:10:00Z">Dec 28</relative-time>
    <div class="js-comment-body"><p>审查正文</p></div>
  </div>
  <turbo-frame id="review-thread-or-comment-id-1">
    <a class="text-mono" href="/files">core/a.py</a>
    <div id="discussion_r301" class="review-comment">
      <a class="author" href="/carol">carol</a>
      <relative-time datetime="2026-12-28T10:12:00Z">Dec 28</relative-time>
      <div class="js-comment-body"><p>行内建议</p></div>
    </div>
    <div id="discussion_r302" class="review-comment">
      <a class="author" href="/bob">bob</a>
      <relative-time datetime="2026-12-28T10:13:00Z">Dec 28</relative-time>
      <div class="js-comment-body"><p>已修复</p></div>
    </div>
  </turbo-frame>
  <div id="issuecomment-102" class="timeline-comment-group timeline-comment">
    <a class="author" href="/alice">alice</a>
    <relative-time datetime="2026-12-28T10:15:00Z">Dec 28</relative-time>
    <div class="js-comment-body"><p>收尾评论</p></div>
  </div>
</div>
</body></html>
"""


@pytest.mark.asyncio
async def test_github_pull_falls_back_to_public_html_when_api_fails(
    make_parser, http, response, body_response
):
    parser = make_parser(GitHubParser)
    parser.cfg.collection.max_comments = 3
    url = "https://github.com/example/project/pull/8"
    http.get.side_effect = [
        response(status=403, headers={"X-RateLimit-Remaining": "0"}),
        body_response(PULL_FALLBACK_HTML),
    ]

    result = await parser.parse(*parser.search_url(url))

    assert result.title == "example/project #8 · 修复接口回退"
    assert result.author and result.author.name == "alice"
    assert result.comment_count == 4
    assert [type(item) for item in result.contents] == [MarkdownContent]
    assert result.contents[0].text.strip() == "PR 描述"
    assert result.comment_thread and result.comment_thread.state == "preview_only"
    assert [comment.source_id for comment in result.comments] == [
        "101",
        "review-201",
        "301",
    ]
    conversation, review, inline = result.comments
    assert conversation.text == "一般评论"
    assert "审查" in review.text and "审查正文" in review.text
    assert "core/a.py" in inline.text and "行内建议" in inline.text
    assert len(inline.replies) == 1
    assert inline.replies[0].text == "已修复"
    assert inline.replies[0].reply_id == "301"


DISCUSSION_HTML = """<!doctype html>
<html><head><title>讨论标题 · example/project · Discussion #9 · GitHub</title></head>
<body>
<div class="js-discussion">
  <div class="js-comment-container">
    <div id="discussion-900">
      <a data-hovercard-type="user" href="/alice">alice</a>
      <a class="js-timestamp"><relative-time datetime="2026-12-28T10:00:00Z">Dec 28</relative-time></a>
      <div class="js-reactions-container"><button data-reaction-content="+1"><span>5</span></button></div>
      <div class="js-comment-body">
        <p>主帖内容</p>
        <p><img src="https://user-images.githubusercontent.com/1/main.png" alt="主图"></p>
      </div>
    </div>
    <div id="discussioncomment-501">
      <a class="author" href="/bob">bob</a>
      <relative-time datetime="2026-12-28T10:05:00Z">Dec 28</relative-time>
      <div class="js-reactions-container"><button data-reaction-content="+1"><span>1</span></button></div>
      <div class="js-comment-body"><p>一级评论</p></div>
      <div id="discussioncomment-502">
        <a class="author" href="/carol">carol</a>
        <relative-time datetime="2026-12-28T10:06:00Z">Dec 28</relative-time>
        <div class="js-comment-body">
          <p>楼中楼回复</p>
          <p><img src="https://user-images.githubusercontent.com/2/reply.png" alt="回复图"></p>
        </div>
      </div>
    </div>
  </div>
  <h2 id="discussion-comment-count">
    <span class="sr-only">Replies: </span><span>1 comment</span> · <span>1 reply</span>
  </h2>
</div>
</body></html>
"""


@pytest.mark.asyncio
async def test_github_discussion_parses_body_and_nested_replies(
    make_parser, http, body_response, downloader
):
    parser = make_parser(GitHubParser)
    parser.cfg.collection.max_comments = 2
    url = "https://github.com/example/project/discussions/9"
    http.get.side_effect = [body_response(DISCUSSION_HTML)]

    result = await parser.parse(*parser.search_url(url))

    assert result.url == url
    assert result.title == "example/project #9 · 讨论标题"
    assert result.author and result.author.name == "alice"
    assert result.author.profile_url == "https://github.com/alice"
    assert result.timestamp == int(datetime(2026, 12, 28, 10, tzinfo=UTC).timestamp())
    assert result.like_count == 5
    assert result.comment_count == 1
    assert [type(item) for item in result.contents] == [
        MarkdownContent,
        ImageContent,
    ]
    assert result.contents[0].text == "主帖内容"
    assert result.contents[1].alt == "主图"

    assert len(result.comments) == 1
    comment = result.comments[0]
    assert comment.author == "bob"
    assert comment.source_id == "501"
    assert comment.text == "一级评论"
    assert comment.like_count == 1
    assert len(comment.replies) == 1
    reply = comment.replies[0]
    assert reply.author == "carol"
    assert reply.source_id == "502"
    assert reply.reply_id == "501"
    assert reply.reply_name == "bob"
    assert [type(item) for item in reply.contents] == [TextContent, ImageContent]
    assert reply.contents[0].text == "楼中楼回复"
    assert reply.contents[1].alt == "回复图"
    assert result.comment_thread and result.comment_thread.state == "end"
    assert downloaded_url(downloader, "user-images.githubusercontent.com/1/main.png")
    assert downloaded_url(downloader, "user-images.githubusercontent.com/2/reply.png")


@pytest.mark.asyncio
async def test_github_discussion_skips_comments_when_disabled(
    make_parser, http, body_response, downloader
):
    parser = make_parser(GitHubParser)
    url = "https://github.com/example/project/discussions/9"
    http.get.side_effect = [body_response(DISCUSSION_HTML)]

    result = await parser.parse(*parser.search_url(url))

    assert result.comments == []
    assert result.comment_thread is None
    assert result.comment_count == 1
    assert len(contents_of_type(result, ImageContent)) == 1
    assert not downloaded_url(
        downloader, "user-images.githubusercontent.com/2/reply.png"
    )


def downloaded_url(downloader, part: str) -> bool:
    return any(
        part in str(call.args[0])
        for call in downloader.download.call_args_list
    )
