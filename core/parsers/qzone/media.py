"""Resolve original media for a parsed QQ Zone share."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from ...utils.url import is_trusted_https_url
from .share_page import (
    QZoneImageRef,
    QZonePost,
    first_string,
    normalize_url,
    pick_original_candidate,
)

if TYPE_CHECKING:
    from .api import QZoneApiClient


def cgi_media_url(value: object, page_url: str) -> str | None:
    """Normalize a Tencent CDN URL supplied by the QQ Zone CGI.

    Args:
        value: Media URL field from a post.
        page_url: Post URL supplying the scheme for protocol-relative links.

    Returns:
        The HTTPS media URL, or None when it is outside the CDN domains.
    """
    if not isinstance(value, str) or not value.strip().startswith(
        ("//", "http://", "https://")
    ):
        return None
    url = normalize_url(value, page_url)
    if url is None:
        return None
    url = url.replace("http://", "https://", 1) if url.startswith("http://") else url
    if is_trusted_https_url(url, ("qq.com", "qpic.cn", "gtimg.cn", "qlogo.cn")):
        return url
    return None


def read_cgi_media(
    payload: dict[str, object], page_url: str
) -> tuple[list[QZoneImageRef], list[tuple[str | None, str | None]]]:
    """Read pictures and videos from a CGI post.

    Args:
        payload: List entry or post detail object from the CGI.
        page_url: URL of the post.

    Returns:
        Picture references and video URL and cover pairs in source order.
    """
    image_refs: list[QZoneImageRef] = []
    videos: list[tuple[str | None, str | None]] = []
    if isinstance(photos := payload.get("pic"), list):
        for index, photo in enumerate(photos):
            if not isinstance(photo, dict):
                continue
            urls = [
                cgi_media_url(photo.get(key), page_url)
                for key in ("url2", "url3", "url1", "smallurl")
            ]
            best, fallback = pick_original_candidate(urls, page_url)
            if best is None:
                best = next((url for url in urls if url), None)
            if best:
                image_refs.append(QZoneImageRef(str(index), best, fallback))
    if isinstance(rows := payload.get("video"), list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            url = cgi_media_url(first_string(row, "url3", "videourl"), page_url)
            cover = cgi_media_url(first_string(row, "url1", "pic_url"), page_url)
            videos.append((url, cover))
    return image_refs, videos


def _feed_image_ref(
    photo: object,
    *,
    index: int,
    topic_id: str | None,
    base_url: str,
) -> QZoneImageRef | None:
    if not isinstance(photo, dict):
        return None
    best, fallback = pick_original_candidate(
        [
            photo.get("raw"),
            photo.get("picrawurl"),
            photo.get("rawurl"),
            photo.get("originurl"),
            photo.get("picbigurl"),
            photo.get("bigurl"),
            photo.get("url"),
            photo.get("picsmallurl"),
            photo.get("smallurl"),
        ],
        base_url,
    )
    if best is None:
        return None
    return QZoneImageRef(
        index=str(index),
        url=best,
        fallback_url=fallback,
        topic_id=topic_id,
        pic_key=first_string(photo, "picKey", "pic_key", "lloc", "pic_id", "id", "key"),
    )


def _feed_is_video(photo: object) -> bool:
    if not isinstance(photo, dict):
        return False
    flag = photo.get("is_video")
    return bool(
        flag is True
        or flag == 1
        or flag == "1"
        or photo.get("videourl")
        or photo.get("video_url")
    )


def _apply_feed_media(
    post: QZonePost,
    feed: object,
    page_url: str,
) -> None:
    if not isinstance(feed, dict):
        return
    photos = feed.get("photos")
    if not isinstance(photos, list):
        return
    topic_id = first_string(
        feed, "albumid", "albumId", "album_id", "topicId", "topicid"
    )
    image_refs: list[QZoneImageRef] = []
    video_position: int | None = None
    for index, photo in enumerate(photos):
        if not isinstance(photo, dict):
            continue
        if _feed_is_video(photo):
            video_position = len(image_refs)
            video_url = next(
                (
                    normalized
                    for value in (
                        photo.get("video_download_url"),
                        photo.get("download_url"),
                        photo.get("videourl"),
                        photo.get("video_url"),
                        photo.get("url3"),
                    )
                    if (normalized := normalize_url(value, page_url))
                ),
                None,
            )
            if video_url:
                post.video_url = video_url
                post.video_unavailable = False
            cover = next(
                (
                    normalized
                    for value in (
                        photo.get("cover_url"),
                        photo.get("pic_url"),
                        photo.get("picsmallurl"),
                        photo.get("url1"),
                        photo.get("url"),
                    )
                    if (normalized := normalize_url(value, page_url))
                ),
                None,
            )
            if cover:
                post.video_cover_url = cover
            post.video_topic_id = topic_id or post.video_topic_id
            post.video_pic_key = (
                first_string(
                    photo,
                    "picKey",
                    "pic_key",
                    "lloc",
                    "videokey",
                    "video_id",
                    "id",
                )
                or post.video_pic_key
            )
            try:
                duration = float(
                    photo.get("video_time")
                    or photo.get("videotime")
                    or photo.get("duration")
                    or 0
                )
            except (TypeError, ValueError, OverflowError):
                duration = 0.0
            if duration >= 1000:
                duration /= 1000
            if duration > 0:
                post.video_duration = duration
            continue

        ref = _feed_image_ref(
            photo,
            index=index,
            topic_id=topic_id,
            base_url=page_url,
        )
        if ref is not None:
            image_refs.append(ref)

    if image_refs:
        post.image_refs = image_refs
        if video_position is not None:
            post.video_position = video_position


async def upgrade_post_media(
    post: QZonePost,
    page_url: str,
    api: QZoneApiClient,
    *,
    host_uin: str,
    cell_id: str,
) -> QZonePost:
    """Update the share with original images and video from the media APIs.

    Args:
        post: The post already parsed from the public share page.
        page_url: Share URL used to resolve relative media links.
        api: Client that resolves the media with available credentials.
        host_uin: QQ number of the post owner.
        cell_id: Feed identifier from the share link.

    Returns:
        The post with any original media that could be resolved.
    """
    if not host_uin or not api.available:
        return post

    # The photo feed includes original media URLs and album and media identifiers.
    try:
        feed_payload = await api.get_photo_feed(
            host_uin=host_uin,
            begintime=(post.timestamp + 1) if post.timestamp else 0,
        )
        feed = api.find_feed(
            feed_payload,
            cell_id=cell_id,
            timestamp=post.timestamp,
        )
        if feed is not None:
            _apply_feed_media(post, feed, page_url)
    except asyncio.CancelledError:
        raise
    except Exception:
        # Keep the public share media if the feed request fails.
        pass

    async def upgrade_image(ref: QZoneImageRef) -> str:
        if not ref.topic_id or not ref.pic_key:
            return ref.url
        detail = await api.get_media_detail(
            host_uin=host_uin,
            topic_id=ref.topic_id,
            pic_key=ref.pic_key,
        )
        if detail is None or not detail.best_image_url:
            return ref.url
        return normalize_url(detail.best_image_url, page_url) or ref.url

    if post.image_refs:
        upgraded = await asyncio.gather(
            *(upgrade_image(ref) for ref in post.image_refs)
        )
        for ref, url in zip(post.image_refs, upgraded, strict=True):
            ref.url = url

    if post.video_topic_id and post.video_pic_key:
        detail = await api.get_media_detail(
            host_uin=host_uin,
            topic_id=post.video_topic_id,
            pic_key=post.video_pic_key,
        )
        if detail is not None and detail.is_video:
            if detail.best_video_url:
                post.video_url = (
                    normalize_url(detail.best_video_url, page_url) or post.video_url
                )
                post.video_unavailable = False
            if detail.video_cover_url:
                post.video_cover_url = (
                    normalize_url(detail.video_cover_url, page_url)
                    or post.video_cover_url
                )
            if detail.video_duration > 0:
                post.video_duration = detail.video_duration
    return post
