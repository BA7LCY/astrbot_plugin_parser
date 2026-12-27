"""Parse Baidu Tieba threads and provide optional account login."""

import json
import re
from html import unescape
from typing import ClassVar
from urllib.parse import urljoin, urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar
from bs4 import BeautifulSoup
from bs4.element import Tag

from ...config import PluginConfig
from ...constants import COMMON_HEADER
from ...downloaders import AiohttpDownloader, YtDlpDownloader
from ...exception import (
    ContentUnavailableError,
    LoginRequiredError,
    ParseException,
    VerificationRequiredError,
)
from ...login.qr import QRLogin
from ...models import (
    Author,
    Comment,
    ImageContent,
    Platform,
    Post,
    VideoContent,
)
from ...utils.article import article_contents
from ...utils.comments import html_comment_content
from ...utils.cookie import CookieJar
from ...utils.counts import parse_count
from ...utils.time import parse_duration
from ...utils.url import is_trusted_https_url
from ...utils.webpage import read_page_body
from ..base import BaseParser, handle
from .login import TiebaLoginProvider


def _clean_text(value: object) -> str:
    """清理贴吧搜索返回的标题、正文和作者文本。

    Args:
        value: 接口返回的原始字段。

    Returns:
        去除 HTML 标签、实体和多余空白后的文本。
    """
    if not isinstance(value, str):
        return ""
    text = (
        BeautifulSoup(value, "html.parser").get_text(" ", strip=True)
        if "<" in value
        else unescape(value)
    )
    return " ".join(text.split())


class TiebaParser(BaseParser):
    """Fetch a thread's first post with its ordered images and video."""

    platform: ClassVar[Platform] = Platform("tieba", "贴吧")
    SEARCH_URL = "https://tieba.baidu.com/mo/q/search/thread"
    MAX_PAGE_SIZE = 50
    MEDIA_DOMAINS = ("baidu.com", "bdimg.com", "bdstatic.com", "bcebos.com")
    MEDIA_HOSTS = (
        "gss0.bdstatic.com",
        "gsp0.bdstatic.com",
        "himg.bdimg.com",
        "imgsa.baidu.com",
        "imgsrc.baidu.com",
        "tb1.bdstatic.com",
        "tb-video.bdstatic.com",
        "tieba-ares.cdn.bcebos.com",
        "tieba.baidu.com",
        "tiebapic.baidu.com",
        "video.bdstatic.com",
    )

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.cookies = CookieJar(config, config.parser.tieba, "tieba.baidu.com")
        login = QRLogin(config, TiebaLoginProvider)
        self.login_flow = login.run
        self.check_login = login.check
        self.downloader = AiohttpDownloader(
            config, proxy=self.proxy, trusted_hosts=self.MEDIA_HOSTS
        )
        self._resources.push_async_callback(self.downloader.close)
        self.ytdlp = YtDlpDownloader(config, proxy=self.proxy)

    @property
    def session(self) -> ClientSession:
        """Reuse the parsing session without storing response cookies."""
        if self._session is None or self._session.closed:
            self._session = ClientSession(
                proxy=self.proxy,
                timeout=ClientTimeout(total=self.cfg.network.common_timeout),
                cookie_jar=DummyCookieJar(),
            )
        return self._session

    async def search(
        self, keyword: str, *, page: int = 1, count: int = 10
    ) -> list[Post]:
        """搜索贴吧公开帖子。

        Args:
            keyword: 搜索关键词。
            page: 从 1 开始的页码。
            count: 期望返回的条数；接口每页最多返回 50 条。

        Returns:
            按接口顺序去重后的帖子候选列表，候选正文为 None。

        Raises:
            ContentUnavailableError: 搜索请求失败或接口响应无效。
        """
        keyword = keyword.strip()
        if not keyword or count <= 0:
            return []
        try:
            async with self.session.get(
                self.SEARCH_URL,
                params={
                    "word": keyword,
                    "pn": max(page, 1) - 1,
                    "rn": min(count, self.MAX_PAGE_SIZE),
                },
                headers=COMMON_HEADER,
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise ContentUnavailableError("贴吧搜索暂不可用")
                try:
                    body = await read_page_body(response)
                except ParseException as exc:
                    raise ContentUnavailableError("贴吧搜索数据无效") from exc
        except (ClientError, TimeoutError) as exc:
            raise ContentUnavailableError("贴吧搜索暂不可用") from exc
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError) as exc:
            raise ContentUnavailableError("贴吧搜索数据无效") from exc

        match payload:
            case {"no": 0 | "0", "data": {"post_list": list(rows)}}:
                pass
            case {"no": 0 | "0", "data": {"post_list": None}}:
                return []
            case _:
                raise ContentUnavailableError("贴吧搜索暂不可用")

        results: list[Post] = []
        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            post = self._build_search_post(row)
            if post is None or post.source_id in seen:
                continue
            seen.add(post.source_id)
            results.append(post)
        return results

    @classmethod
    def _is_media_url(cls, url: object) -> bool:
        """Check whether a media URL uses a trusted Tieba HTTPS host."""
        return (
            isinstance(url, str)
            and is_trusted_https_url(url, cls.MEDIA_HOSTS)
            and urlsplit(url).hostname in cls.MEDIA_HOSTS
        )

    def _build_search_post(self, row: dict) -> Post | None:
        """将单条搜索结果转换为帖子候选。

        Args:
            row: 搜索接口 post_list 中的条目。

        Returns:
            候选条目；帖子 ID 缺失或非法时返回 None。
        """
        raw_id = row.get("tid")
        if isinstance(raw_id, bool):
            return None
        if isinstance(raw_id, int):
            thread_id = str(raw_id)
        elif isinstance(raw_id, str):
            thread_id = raw_id.strip()
        else:
            return None
        if not re.fullmatch(r"[1-9]\d{0,23}", thread_id):
            return None

        url = f"https://tieba.baidu.com/p/{thread_id}"
        title = _clean_text(row.get("title"))
        content = _clean_text(row.get("content"))
        if content in {"视频来自：", "视频来自:"}:
            content = ""
        forum = _clean_text(row.get("forum_name"))
        title = title or content or f"贴吧帖子 {thread_id}"
        summary = content if content and content != title else forum

        author: Author | None = None
        user = row.get("user")
        if isinstance(user, dict):
            name = _clean_text(user.get("show_nickname")) or _clean_text(
                user.get("user_name")
            )
            if name:
                avatar_url = user.get("portraith")
                if not isinstance(avatar_url, str) or not avatar_url:
                    avatar_url = user.get("portrait")
                avatar = (
                    self.downloader.download(
                        avatar_url, default_suffix=".jpg", headers={"Referer": url}
                    )
                    if self._is_media_url(avatar_url)
                    else None
                )
                raw_uid = user.get("user_id")
                author = Author(
                    name,
                    avatar=avatar,
                    source_id=str(raw_uid) if type(raw_uid) in (int, str) else None,
                )

        cover: ImageContent | None = None
        media = row.get("media")
        items = (
            media
            if isinstance(media, list)
            else [media]
            if isinstance(media, dict)
            else []
        )
        for item in items:
            if not isinstance(item, dict):
                continue
            cover_url = ""
            if item.get("type") == "pic":
                for key in ("small_pic", "water_pic", "big_pic"):
                    candidate = item.get(key)
                    if self._is_media_url(candidate):
                        cover_url = candidate
                        break
            elif item.get("type") == "flash":
                candidate = item.get("vpic")
                if self._is_media_url(candidate):
                    cover_url = candidate
            if cover_url:
                cover = ImageContent(
                    self.downloader.download(
                        cover_url, default_suffix=".jpg", headers={"Referer": url}
                    )
                )
                break

        timestamp = parse_count(row.get("create_time"))
        if timestamp is None:
            timestamp = parse_count(row.get("time"))
        duration = parse_duration(row.get("duration"))
        play_count = parse_count(row.get("play_count"))
        return Post(
            platform=self.platform,
            source_id=thread_id,
            url=url,
            title=title,
            summary=summary,
            cover=cover,
            author=author,
            timestamp=timestamp,
            duration=duration if duration and duration > 0 else None,
            view_count=play_count if play_count and play_count > 0 else None,
            like_count=parse_count(row.get("like_num")),
            share_count=parse_count(row.get("share_num")),
            comment_count=parse_count(row.get("post_num")),
            contents=None,
        )

    @handle(
        "tieba.baidu.com/p/",
        r"(?<![\w.@/-])(?:https?://)?tieba\.baidu\.com/p/(?P<id>\d{1,24})(?![\w])",
    )
    async def _parse_thread(self, searched: re.Match[str]) -> Post:
        thread_id = searched["id"]
        url = f"https://tieba.baidu.com/p/{thread_id}"
        cookies = self.cookies.get(path=f"/p/{thread_id}")
        cookies["TIEBA_NEW_PC"] = "0"
        headers = {
            **COMMON_HEADER,
            "Cookie": "; ".join(f"{key}={value}" for key, value in cookies.items()),
        }
        limit = self.cfg.collection.max_comments
        async with self.session.get(
            url,
            params={"see_lz": "0" if limit > 0 else "1", "pn": "1"},
            headers=headers,
            allow_redirects=False,
        ) as response:
            if response.status in {404, 410}:
                raise ContentUnavailableError("贴吧帖子不存在或已删除")
            if response.status in {401, 403} or 300 <= response.status < 400:
                raise LoginRequiredError("贴吧帖子需要有效登录态")
            response.raise_for_status()
            body = await read_page_body(response)
            html = body.decode(response.charset or "utf-8", errors="replace")

        if any(
            marker in html.casefold()
            for marker in (
                "百度安全验证",
                "bioc_options",
                "请输入验证码",
                "seccaptcha.baidu.com",
            )
        ):
            raise VerificationRequiredError("贴吧要求在官方页面完成验证")
        if any(
            marker in html
            for marker in (
                "该贴已被删除",
                "该帖已被删除",
                "帖子已被删除",
                "您访问的帖子不存在",
                "本吧暂不开放",
            )
        ):
            raise ContentUnavailableError("贴吧帖子不可访问")
        page = BeautifulSoup(html, "html.parser")
        title = page.select_one("h1.core_title_txt, h3.core_title_txt")
        first = page.select_one(".l_post")
        body = first.select_one(".d_post_content") if first else None
        if first is None or body is None:
            raise ParseException("贴吧页面未返回首帖正文")

        raw = first.get("data-field")
        try:
            data = json.loads(raw) if isinstance(raw, str) else {}
        except ValueError:
            data = {}
        author_data = data.get("author") if isinstance(data, dict) else None
        author = ""
        if isinstance(author_data, dict):
            author = next(
                (
                    str(author_data[key])
                    for key in ("user_name", "user_nickname", "name_show")
                    if author_data.get(key)
                ),
                "",
            )
        if not author and (name := first.select_one(".p_author_name")):
            author = name.get_text(strip=True)

        seen_videos: set[str] = set()
        media_headers = {"Referer": url}

        def parse_media(node: Tag) -> ImageContent | VideoContent | str | None:
            if node.name == "img":
                raw_image = (
                    node.get("data-original")
                    or node.get("data-src")
                    or node.get("data-url")
                    or node.get("src")
                )
                media_url = (
                    urljoin(url, raw_image) if isinstance(raw_image, str) else ""
                )
                if not is_trusted_https_url(media_url, self.MEDIA_DOMAINS):
                    return None
                return ImageContent(
                    self.downloader.download(
                        media_url, default_suffix=".jpg", headers=media_headers
                    )
                )
            elif node.name in {"a", "embed", "source", "video"}:
                media_url = ""
                attributes = list(node.attrs.values())
                if node.name == "video":
                    attributes.extend(
                        value
                        for source in node.find_all("source")
                        for value in source.attrs.values()
                    )
                for value in attributes:
                    if not isinstance(value, str):
                        continue
                    for candidate in re.findall(
                        r"https?://[^\s\"'<>]+", value.replace("\\/", "/")
                    ):
                        candidate = candidate.rstrip(",);]")
                        if is_trusted_https_url(
                            candidate, self.MEDIA_DOMAINS
                        ) and urlsplit(candidate).path.lower().endswith(
                            (".mp4", ".mov", ".m3u8")
                        ):
                            media_url = candidate
                            break
                    if media_url:
                        break
                if not media_url:
                    return None
                if media_url in seen_videos:
                    return None if node.name == "a" else ""
                source = (
                    self.ytdlp.download(media_url, headers=media_headers)
                    if urlsplit(media_url).path.lower().endswith(".m3u8")
                    else self.downloader.download(
                        media_url, default_suffix=".mp4", headers=media_headers
                    )
                )
                seen_videos.add(media_url)
                return VideoContent(source)
            return None

        contents = article_contents(
            body,
            url,
            self.MEDIA_DOMAINS,
            self.downloader,
            markdown=True,
            parse_special=parse_media,
        )
        comments = []
        for row in page.select(".l_post")[1:]:
            if (reply := row.select_one(".d_post_content")) is None:
                continue
            reply_contents = html_comment_content(
                str(reply), url, self.MEDIA_DOMAINS, self.downloader
            )
            if not reply_contents:
                continue
            name = row.select_one(".p_author_name")
            comments.append(
                Comment(
                    author=name.get_text(strip=True) if name else "",
                    contents=reply_contents,
                )
            )
        return Post(
            platform=self.platform,
            source_id=thread_id,
            url=url,
            title=title.get_text(strip=True) if title else f"贴吧帖子 {thread_id}",
            author=Author(author) if author else None,
            contents=contents,
            comments=comments,
        )
