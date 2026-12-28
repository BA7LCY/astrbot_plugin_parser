"""Parse QQ Zone share links and their original post contents."""

from __future__ import annotations

from dataclasses import replace
from html import unescape
from re import Match, compile, fullmatch, search
from typing import Any, ClassVar
from unicodedata import decimal
from urllib.parse import parse_qs, urlsplit

from aiohttp import ClientError

from ...config import PluginConfig
from ...constants import COMMON_HEADER
from ...downloaders import AiohttpDownloader
from ...exception import ParseException
from ...models import (
    Author,
    Comment,
    Content,
    GalleryContent,
    ImageContent,
    MediaSource,
    Platform,
    Post,
    TextContent,
    VideoContent,
)
from ...utils.comments import (
    catalog_comment_body,
    parse_comment_count,
    parse_comment_id,
)
from ...utils.cookie import CookieJar
from ...utils.gallery import iter_content_items
from ..base import BaseParser, handle
from .api import QZoneApiClient
from .media import cgi_media_url, read_cgi_media, upgrade_post_media
from .share_page import QZonePost, extract_post, first_string


def _merge_comment_metadata(comment: Comment, other: Comment) -> Comment:
    return replace(
        comment,
        source_id=comment.source_id or other.source_id,
        reply_name=comment.reply_name or other.reply_name,
        pinned=comment.pinned or other.pinned,
        device=comment.device or other.device,
    )


class QZoneParser(BaseParser):
    """QQ空间解析器"""

    platform: ClassVar[Platform] = Platform(name="qzone", display_name="QQ空间")
    COMMENT_STICKER_HOST = "qzonestyle.gtimg.cn"
    COMMENT_STICKER_PATTERN = compile(r"\[em\](e[0-9]+)\[/em\]")
    COMMENT_MENTION_PATTERN = compile(
        r"@\{uin:\s*[0-9]+\s*,\s*nick:\s*(?P<nick>[^{}\r\n]+?)"
        r"(?P<flags>(?:\s*,\s*(?:who|auto):\s*[0-9]+)*)\}[ \t]*"
    )
    extract_post = staticmethod(extract_post)

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.headers = COMMON_HEADER.copy()
        self.headers.update(
            {
                "user-agent": (
                    "Mozilla/5.0 (Linux; Android 13; Mobile) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Mobile Safari/537.36"
                ),
                "accept": (
                    "text/html,application/xhtml+xml,application/xml;q=0.9,"
                    "image/avif,image/webp,*/*;q=0.8"
                ),
            }
        )
        self._qzone_cookie_jar = CookieJar(config, config.parser.qzone, "qzone.qq.com")
        self.downloader = AiohttpDownloader(
            config, headers=self.headers, proxy=self.proxy
        )
        self._resources.push_async_callback(self.downloader.close)
        self.sticker_downloader = AiohttpDownloader(
            config, proxy=self.proxy, trusted_hosts=(self.COMMENT_STICKER_HOST,)
        )
        self._resources.push_async_callback(self.sticker_downloader.close)

    def _share_headers(self, url: str) -> dict[str, str]:
        headers = self.headers.copy()
        if cookie := self._qzone_cookie_jar.get_cookie_header_for_url(url):
            headers["Cookie"] = cookie
        return headers

    def _avatar(self, uin: str, url: str | None = None) -> MediaSource | None:
        if not url and fullmatch(r"[0-9]+", uin) and uin.lstrip("0"):
            url = f"https://q4.qlogo.cn/headimg_dl?dst_uin={uin}&spec=640"
        return self.downloader.download(url, default_suffix=".jpg") if url else None

    def _media_headers(
        self, api: QZoneApiClient, media_url: str, page_url: str
    ) -> dict[str, str]:
        return (
            {**self.headers, **api.media_headers(media_url, page_url)}
            if api.available
            else self.headers
        )

    async def _api_client(self, *, load_cookies: bool = True) -> QZoneApiClient:
        api = QZoneApiClient(self.session, self._qzone_cookie_jar, proxy=self.proxy)
        if load_cookies:
            await api.load_onebot_cookies(
                getattr(self.cfg, "context", None), self.cfg.network.common_timeout
            )
        return api

    async def search(
        self, keyword: str, *, page: int = 1, count: int = 10
    ) -> list[Post]:
        """List the posts of the first QQ number found in the search input.

        Args:
            keyword: Text containing a QQ number.
            page: One-based page number.
            count: Number of posts to request per page.

        Returns:
            Search candidates in feed order, or an empty list without a QQ number.

        Raises:
            ParseException: The login or the feed request failed.
        """
        qq = search(r"\d+", keyword)
        if qq is None or page < 1 or count < 1:
            return []
        host_uin = "".join(str(decimal(digit)) for digit in qq.group())
        api = await self._api_client()
        rows = await api.list_posts(
            host_uin=host_uin, offset=(page - 1) * count, count=count
        )
        candidates: list[Post] = []
        seen: set[str] = set()
        for row in rows:
            tid = row.get("tid")
            if not isinstance(tid, str) or not fullmatch(r"[A-Za-z0-9_-]+", tid):
                continue
            row_uin = str(row.get("uin") or host_uin)
            if not fullmatch(r"[0-9]+", row_uin):
                continue
            url = f"{api.BASE_URL}/{row_uin}/mood/{tid}"
            if url in seen:
                continue
            seen.add(url)
            pictures, videos = read_cgi_media(row, url)
            cover = (
                pictures[0].url
                if pictures
                else next((preview for _, preview in videos if preview), None)
            )
            summary = unescape(first_string(row, "content") or "")
            candidates.append(
                Post(
                    self.platform,
                    url=url,
                    source_id=tid,
                    summary=summary,
                    author=Author(
                        unescape(first_string(row, "name") or row_uin),
                        avatar=self._avatar(
                            row_uin, cgi_media_url(row.get("portrait"), url)
                        ),
                        source_id=row_uin,
                    ),
                    timestamp=parse_comment_count(row.get("created_time")),
                    cover=ImageContent(
                        self.downloader.download(
                            cover,
                            default_suffix=".jpg",
                            headers={**self.headers, "Referer": url},
                        )
                    )
                    if cover
                    else None,
                    contents=None,
                )
            )
        return candidates

    @staticmethod
    def _strip_unmatched_closing_delimiters(value: str) -> str:
        pairs = {")": "(", "]": "[", "}": "{"}
        while value and (opening := pairs.get(value[-1])):
            closing = value[-1]
            if value.count(closing) <= value.count(opening):
                break
            value = value[:-1]
        return value

    @handle(
        "h5.qzone.qq.com/ugc/share",
        r"https?://h5\.qzone\.qq\.com/ugc/share/\?[^\s<>\"'，。；！？）】》」』]+",
    )
    @handle(
        "mobile.qzone.qq.com/l",
        r"https?://mobile\.qzone\.qq\.com/l\?[^\s<>\"'，。；！？）】》」』]+",
    )
    async def _parse_share(self, searched: Match[str]):
        url = self._strip_unmatched_closing_delimiters(unescape(searched.group(0)))
        html = await self._fetch_html(url)
        post = self.extract_post(html, url)
        share = urlsplit(url)
        query = parse_qs(share.query)
        host_uin = query.get("res_uin", [""])[0]
        cell_id = query.get("cellid", [""])[0]
        if share.hostname == "mobile.qzone.qq.com":
            host_uin = host_uin or query.get("u", [""])[0]
            cell_id = cell_id or query.get("i", [""])[0]
        api = await self._api_client(load_cookies=bool(host_uin))
        post = await upgrade_post_media(
            post, url, api, host_uin=host_uin, cell_id=cell_id
        )
        detail = await api.get_post_detail(host_uin=host_uin, tid=cell_id) or {}
        return self._build_post(post, url, api, detail, host_uin=host_uin)

    @handle(
        "user.qzone.qq.com/",
        r"https?://user\.qzone\.qq\.com/(?P<uin>[0-9]+)/mood/"
        r"(?P<tid>[A-Za-z0-9_-]+)(?=$|[/?#\s<>\"'),，。；！？）】》」』])",
    )
    async def _parse_mood(self, searched: Match[str]) -> Post:
        host_uin, tid = searched["uin"], searched["tid"]
        api = await self._api_client()
        if not api.available:
            raise ParseException("解析 QQ 空间说说需要 OneBot 登录态或 QQ 空间 Cookie")
        detail = await api.get_post_detail(host_uin=host_uin, tid=tid)
        if detail is None:
            raise ParseException("未能读取 QQ 空间说说详情")
        url = f"{api.BASE_URL}/{host_uin}/mood/{tid}"
        pictures, videos = read_cgi_media(detail, url)
        text = unescape(first_string(detail, "content") or "")
        if quoted := first_string(detail.get("rt_con"), "content"):
            text = "\n\n".join(filter(None, (text, unescape(quoted))))
        post = QZonePost(
            author_name=unescape(first_string(detail, "name") or host_uin),
            avatar_url=None,
            text=text,
            timestamp=parse_comment_count(detail.get("created_time")),
            video_url=None,
            video_cover_url=None,
            video_unavailable=any(not video for video, _ in videos),
            image_refs=pictures,
            comment_count=parse_comment_count(detail.get("cmtnum")),
        )
        result = self._build_post(
            post, url, api, detail, host_uin=host_uin, videos=videos, source_id=tid
        )
        result.cover = next(
            (
                item
                for item in iter_content_items(result.contents or ())
                if isinstance(item, ImageContent)
            ),
            None,
        )
        return result

    def _build_post(
        self,
        post: QZonePost,
        url: str,
        api: QZoneApiClient,
        detail: dict[str, Any],
        *,
        host_uin: str,
        videos: list[tuple[str | None, str | None]] | None = None,
        source_id: str | None = None,
    ) -> Post:
        items: list[ImageContent | VideoContent] = [
            ImageContent(
                self.downloader.download(
                    image_url,
                    default_suffix=".jpg",
                    headers=self._media_headers(api, image_url, url),
                )
            )
            for image_url in post.image_urls
        ]
        video_position = len(items)
        duration = 0.0
        if videos is None and post.video_url:
            images_before_video = {
                ref.url for ref in post.image_refs[: post.video_position]
            }
            video_position = len(images_before_video)
            videos = [(post.video_url, post.video_cover_url)]
            duration = post.video_duration
        items[video_position:video_position] = [
            VideoContent(
                self.downloader.download(
                    video,
                    default_suffix=".mp4",
                    headers=self._media_headers(api, video, url),
                ),
                cover=self.downloader.download(
                    cover,
                    default_suffix=".jpg",
                    headers=self._media_headers(api, cover, url),
                )
                if cover
                else None,
                duration=duration,
            )
            for video, cover in videos or []
            if video
        ]

        contents: list[Content] = (
            [GalleryContent(tuple(items))] if len(items) > 1 else list(items)
        )
        if not post.text and not contents:
            raise ParseException("QQ空间动态没有可解析的内容")

        extra = {}
        text = post.text
        if post.video_unavailable:
            notice = "页面包含视频，但未公开可下载的视频地址"
            if contents:
                extra["info"] = notice
            elif notice not in text:
                text = "\n\n".join(filter(None, (text, notice)))

        author = Author(
            post.author_name,
            avatar=self._avatar(
                host_uin, post.avatar_url or cgi_media_url(detail.get("portrait"), url)
            ),
        )
        sticker_sources: dict[str, MediaSource] = {}
        comments = [
            comment
            for row in post.comment_rows
            if (comment := self._read_comment(row, sticker_sources)) is not None
        ]
        comment_count = post.comment_count
        source = detail.get("source_name")
        device = unescape(source).strip() if isinstance(source, str) else ""
        if self.cfg.collection.max_comments > 0:
            if (total := parse_comment_count(detail.get("cmtnum"))) is not None:
                comment_count = total
            if isinstance(rows := detail.get("commentlist"), list):
                positions = {
                    (comment.author, comment.timestamp, comment.text): index
                    for index, comment in enumerate(comments)
                }
                for row in rows:
                    if (comment := self._read_comment(row, sticker_sources)) is None:
                        continue
                    key = (comment.author, comment.timestamp, comment.text)
                    index = positions.get(key)
                    if index is None:
                        comments.append(comment)
                        continue
                    original = comments[index]
                    replies = {
                        (reply.author, reply.timestamp, reply.text): reply
                        for reply in original.replies
                    }
                    for reply in comment.replies:
                        reply_key = (reply.author, reply.timestamp, reply.text)
                        if previous := replies.get(reply_key):
                            reply = _merge_comment_metadata(reply, previous)
                        replies[reply_key] = reply
                    comments[index] = replace(
                        _merge_comment_metadata(original, comment),
                        replies=tuple(replies.values()),
                    )
        if text:
            contents.insert(0, TextContent(text))
        return Post(
            platform=self.platform,
            source_id=source_id,
            author=author,
            timestamp=post.timestamp,
            url=url,
            contents=contents,
            extra=extra,
            comments=comments,
            comment_count=comment_count,
            view_count=post.view_count,
            device=device,
        )

    def _read_comment(
        self,
        row: object,
        sticker_sources: dict[str, MediaSource],
        *,
        is_reply: bool = False,
    ) -> Comment | None:
        match row:
            case {"content": str(content)} if text := unescape(content).strip():
                pass
            case _:
                return None
        reply_name = ""
        if is_reply:
            target = row.get("target")
            if isinstance(target, dict) and isinstance(
                nickname := target.get("nickname"), str
            ):
                reply_name = unescape(nickname).strip()
            if (
                not reply_name
                and (mention := self.COMMENT_MENTION_PATTERN.match(text))
                and search(r",\s*auto:\s*1(?:\s*,|\s*$)", mention["flags"])
            ):
                reply_name = mention["nick"].strip()
        text = self.COMMENT_MENTION_PATTERN.sub(
            lambda mention: f"@{mention['nick'].strip()} ", text
        ).strip()
        user = row.get("user")
        user = user if isinstance(user, dict) else {}
        uin = parse_comment_count(user.get("uin")) or parse_comment_count(
            row.get("uin")
        )
        author = user.get("nickname") or row.get("name") or uin
        replies = row.get("replys") or row.get("list_3")
        source = row.get("source_name")
        sticker_urls = {
            match[0]: f"https://{self.COMMENT_STICKER_HOST}/qzone/em/{match[1]}.png"
            for match in self.COMMENT_STICKER_PATTERN.finditer(text)
        }
        return Comment(
            author=unescape(str(author or "QQ空间用户")),
            source_id=parse_comment_id(row.get("replyid" if is_reply else "commentid"))
            or parse_comment_id(row.get("tid")),
            reply_name=reply_name,
            contents=catalog_comment_body(
                text,
                sticker_urls.keys(),
                sticker_urls,
                self.sticker_downloader,
                sticker_sources,
            ),
            timestamp=parse_comment_count(row.get("date") or row.get("create_time")),
            like_count=parse_comment_count(row.get("likeNum")),
            reply_count=parse_comment_count(row.get("replynum")),
            pinned=row.get("isStickTop") in (True, 1, "1"),
            device=unescape(source).strip() if isinstance(source, str) else "",
            avatar=self._avatar(str(uin or "")),
            replies=tuple(
                reply
                for child in replies
                if (reply := self._read_comment(child, sticker_sources, is_reply=True))
                is not None
            )
            if not is_reply and isinstance(replies, list)
            else (),
        )

    async def _fetch_html(self, url: str) -> str:
        try:
            request_kwargs = {
                "headers": self._share_headers(url),
                "allow_redirects": True,
            }
            if self.proxy:
                request_kwargs["proxy"] = self.proxy
            async with self.session.get(url, **request_kwargs) as response:
                if response.status >= 400:
                    raise ClientError(f"HTTP {response.status} {response.reason}")
                if set_cookies := response.headers.getall("Set-Cookie", []):
                    self._qzone_cookie_jar.update_from_response(set_cookies)
                return await response.text()
        except (ClientError, TimeoutError) as exc:
            raise ParseException(f"QQ空间分享页请求失败: {exc}") from exc
