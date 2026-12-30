"""Instagram 的稳定身份与分流订阅状态。"""

from collections import Counter, defaultdict
import json
from pathlib import Path

from sqlalchemy import func, select

from app.core.config import settings
from app.models.models import (
    InstagramCollection,
    InstagramCollectionItem,
    MediaRedownloadBlock,
    PlatformAuthor,
    PlatformDownloadTask,
    PlatformMediaAsset,
    PlatformSubscriptionState,
    PlatformWork,
)
from app.services.instagram_runtime import utcnow
from app.services.platform_task_service import create_platform_task

KINDS = ("posts", "reels", "stories", "highlights")
STREAMS_BY_WORK_KIND = {"post": ("posts",), "reel": ("posts", "reels"), "story": ("stories",)}


def interval_for(kind):
    current = settings.snapshot()
    return (
        current.INSTAGRAM_STORIES_INTERVAL
        if kind == "stories"
        else current.INSTAGRAM_HIGHLIGHTS_INTERVAL
        if kind == "highlights"
        else current.INSTAGRAM_CHECK_INTERVAL
    )


def upsert_author(db, user):
    external_id = str(user.get("pk") or user.get("id") or "")
    username = str(user.get("username") or "")
    if not external_id.isdecimal() or not username:
        raise ValueError("Instagram 作者响应缺少稳定 ID 或用户名")
    author = db.scalar(
        select(PlatformAuthor).where(
            PlatformAuthor.platform == "instagram",
            PlatformAuthor.external_user_id == external_id,
        )
    )
    if not author:
        author = PlatformAuthor(
            platform="instagram",
            external_user_id=external_id,
            profile_url=f"https://www.instagram.com/{username}/",
        )
        db.add(author)
    author.username, author.profile_url = (
        username,
        f"https://www.instagram.com/{username}/",
    )
    author.nickname = str(user.get("full_name") or author.nickname or username)[:255]
    if "biography" in user:
        author.description = str(user.get("biography") or "")[:4000]
    hd_picture = user.get("hd_profile_pic_url_info")
    picture = (hd_picture.get("url") if isinstance(hd_picture, dict) else None) or user.get("profile_pic_url_hd") or user.get("profile_pic_url")
    if isinstance(picture, str) and picture:
        author.avatar_url = picture
    author.account_status, author.last_error = "active", None
    db.flush()
    return author


def configure_subscription(db, author, *, subscribed, kinds=None, backfill=True):
    states = {
        (row.content_kind, row.scan_mode): row
        for row in db.scalars(
            select(PlatformSubscriptionState).where(
                PlatformSubscriptionState.author_id == author.id
            )
        )
    }
    previously_selected = {
        row.content_kind
        for row in states.values()
        if row.scan_mode == "recent" and row.enabled
    }
    # 未指定内容类型时沿用已选择的内容，避免一次性下载或恢复订阅关闭 Stories/Highlights。
    kinds = set(kinds if kinds is not None else previously_selected or ("posts", "reels"))
    if not kinds or kinds - set(KINDS):
        raise ValueError("至少选择一种有效的 Instagram 内容类型")
    author.is_subscribed = subscribed
    for kind in KINDS:
        for mode in ("recent",) if kind == "stories" else ("recent", "history"):
            row = states.get((kind, mode))
            enabled = kind in kinds and (mode == "recent" or backfill)
            if row is None:
                row = PlatformSubscriptionState(
                    author_id=author.id,
                    content_kind=kind,
                    scan_mode=mode,
                    enabled=enabled,
                    # 新选择的内容立即到期，由全局预算与优先级决定实际执行顺序。
                    next_check_at=utcnow(),
                )
                db.add(row)
            elif mode == "history" and kind in kinds and kind in previously_selected:
                # 保存订阅设置不能恢复用户单独暂停的历史补采。
                continue
            elif row.enabled != enabled:
                row.enabled = enabled
                if enabled:
                    row.blocked_code = None
                    row.next_check_at = utcnow()
    db.flush()


def work_identity(data):
    story = data.get("type") in {"story", "highlight"}
    external_id = str(data["media_id"] if story else data["post_id"]).split("_")[0]
    if not external_id.isdecimal():
        raise ValueError("Instagram 作品缺少有效稳定 ID")
    return ("story:" if story else "post:") + external_id


def persist_work(db, author, data, expected):
    identity = work_identity(data)
    work = db.scalar(
        select(PlatformWork).where(
            PlatformWork.platform == "instagram",
            PlatformWork.external_work_id == identity,
        )
    )
    is_new = work is None
    story = identity.startswith("story:")
    source_url = (
        f"https://www.instagram.com/stories/{author.username}/{identity[6:]}/"
        if story
        else f"https://www.instagram.com/p/{data['post_shortcode']}/"
    )
    if work is None:
        work = PlatformWork(
            platform="instagram",
            external_work_id=identity,
            author_id=author.id,
            source_url=source_url,
        )
        db.add(work)
    work.source_url = source_url
    work.title = str(data.get("description") or data.get("highlight_title") or "")[
        :4000
    ]
    # 同一持久帖文在 Posts/Reels 中保留同一个作品身份。
    work.content_kind = (
        "story"
        if story
        else "reel"
        if data.get("type") == "reel" or data.get("is_reel")
        else work.content_kind or "post"
    )
    work.work_type = (
        "carousel" if expected > 1 else "video" if data.get("video_url") else "image"
    )
    work.expected_media_count = expected
    work.published_at = data.get("post_date") or data.get("date")
    work.expires_at = (
        data.get("expires") if story and data.get("type") != "highlight" else None
    )
    work.last_seen_at = utcnow()
    work.is_pinned = bool(data.get("pinned"))
    db.flush()
    if data.get("type") == "highlight":
        collection_id = str(data["post_id"]).removeprefix("highlight:")
        collection = db.scalar(
            select(InstagramCollection).where(
                InstagramCollection.external_id == collection_id
            )
        )
        if collection is None:
            collection = InstagramCollection(
                external_id=collection_id, author_id=author.id
            )
            db.add(collection)
            db.flush()
        collection.title = str(data.get("highlight_title") or collection_id)[:255]
        collection.last_seen_at = utcnow()
        if db.get(InstagramCollectionItem, (collection.id, work.id)) is None:
            db.add(
                InstagramCollectionItem(
                    collection_id=collection.id,
                    work_id=work.id,
                    position=int(
                        data.get("collection_position") or data.get("num") or 0
                    ),
                )
            )
    return work, is_new


def ensure_work_task(db, work, root_task):
    task = (
        db.get(PlatformDownloadTask, work.download_task_id)
        if work.download_task_id
        else None
    )
    if task is None:
        if root_task.source_type == "work":
            task = root_task
        else:
            key = work.external_work_id.replace(":", "-")
            task = db.scalar(
                select(PlatformDownloadTask)
                .where(
                    PlatformDownloadTask.platform == "instagram",
                    PlatformDownloadTask.source_key == key,
                    PlatformDownloadTask.source_type == "work",
                )
                .order_by(PlatformDownloadTask.id.desc())
                .limit(1)
            )
            if task is None:
                task = create_platform_task("instagram", key, work.source_url, "work")
                task.phase = "discovered"
                db.add(task)
                db.flush()
        work.download_task_id = task.id
    if work.external_work_id.startswith("story:"):
        collection = db.scalar(
            select(InstagramCollection)
            .join(InstagramCollectionItem)
            .where(InstagramCollectionItem.work_id == work.id)
        )
        if collection:
            locked_task = db.get(
                PlatformDownloadTask, task.id,
                with_for_update=True, populate_existing=True,
            )
            if locked_task is not None and locked_task.status != "cancelled":
                locked_task.source_url = f"https://www.instagram.com/stories/highlights/{collection.external_id}/"
                existing_opts = json.loads(locked_task.instagram_options or "{}")
                existing_opts["story_id"] = work.external_work_id[6:]
                locked_task.instagram_options = json.dumps(existing_opts)
                task = locked_task
    return task


def work_complete(db, work):
    assets = list(
        db.scalars(
            select(PlatformMediaAsset).where(
                PlatformMediaAsset.platform == "instagram",
                PlatformMediaAsset.work_id == work.id,
            )
        )
    )
    # 被用户阻止重新下载的媒体算作已处理，否则作品会永远停在“待补齐”。
    blocked = int(
        db.scalar(
            select(func.count(MediaRedownloadBlock.id)).where(
                MediaRedownloadBlock.platform == "instagram",
                MediaRedownloadBlock.work_id == work.id,
            )
        )
        or 0
    )
    return bool(
        work.expected_media_count
        and len(assets) + blocked >= work.expected_media_count
        and all(
            Path(asset.file_path).is_file()
            and Path(asset.file_path).stat().st_size == asset.size_bytes
            and asset.size_bytes > 0
            for asset in assets
        )
    )


def author_payload(db, author):
    return author_payloads(db, [author])[0]


def author_payloads(db, authors):
    authors = list(authors)
    if not authors:
        return []
    states = defaultdict(list)
    for state in db.scalars(
        select(PlatformSubscriptionState)
        .where(PlatformSubscriptionState.author_id.in_([author.id for author in authors]))
        .order_by(PlatformSubscriptionState.author_id, PlatformSubscriptionState.content_kind,
                  PlatformSubscriptionState.scan_mode)
    ):
        states[state.author_id].append(state)

    indexed = defaultdict(Counter)
    if states:
        for author_id, kind, count in db.execute(
            select(PlatformWork.author_id, PlatformWork.content_kind, func.count())
            .where(PlatformWork.author_id.in_(list(states)),
                   PlatformWork.content_kind.in_(tuple(STREAMS_BY_WORK_KIND)))
            .group_by(PlatformWork.author_id, PlatformWork.content_kind)
        ):
            for stream in STREAMS_BY_WORK_KIND[kind]:
                indexed[author_id][stream] += count

        # 同一作品可能进入多个精选集；只计入该作者自己的作品一次。
        for author_id, count in db.execute(
            select(InstagramCollection.author_id, func.count(func.distinct(InstagramCollectionItem.work_id)))
            .join(InstagramCollectionItem, InstagramCollectionItem.collection_id == InstagramCollection.id)
            .join(PlatformWork, PlatformWork.id == InstagramCollectionItem.work_id)
            .where(InstagramCollection.author_id.in_(list(states)),
                   PlatformWork.author_id == InstagramCollection.author_id)
            .group_by(InstagramCollection.author_id)
        ):
            indexed[author_id]["highlights"] = count
    return [_serialize_author(author, states[author.id], indexed[author.id]) for author in authors]


def _serialize_author(author, states, indexed):
    return {
        **{
            key: getattr(author, key)
            for key in (
                "id",
                "platform",
                "external_user_id",
                "username",
                "nickname",
                "profile_url",
                "avatar_url",
                "is_subscribed",
                "account_status",
                "last_error",
                "last_check_time",
                "last_success_at",
                "total_works",
            )
        },
        "streams": [
            {
                "indexed_works": indexed[row.content_kind],
                "estimated_total": row.estimated_total,
                "estimated_remaining": max(
                    0, row.estimated_total - indexed[row.content_kind]
                )
                if row.estimated_total is not None
                else None,
                **{
                    key: getattr(row, key)
                    for key in (
                        "id",
                        "content_kind",
                        "scan_mode",
                        "enabled",
                        "next_check_at",
                        "last_check_at",
                        "last_success_at",
                        "history_complete",
                        "deferred_reason",
                        "blocked_code",
                        "task_id",
                    )
                },
            }
            for row in states
        ],
    }
