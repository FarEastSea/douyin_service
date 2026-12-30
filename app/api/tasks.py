"""
下载任务 API 路由

为什么这样设计：
1. RESTful 风格 API 设计
2. 支持任务创建、查询、暂停、恢复、取消
3. 使用依赖注入获取数据库会话
"""

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy import and_, select, func, or_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager, defer, selectinload
from typing import List, Optional
import asyncio
from datetime import datetime
import json
import mimetypes
import time
from pathlib import Path

from app.models.database import get_async_db
from app.core.security import media_cookie
from app.models.models import Author, Work, DownloadTask, DownloadHistory
from app.models.schemas import (
    DownloadTaskCreate, DownloadTaskResponse, TaskProgressResponse,
    BatchDownloadRequest, BatchDownloadResponse, MessageResponse,
    PaginatedTasksResponse
)
from app.tasks.download_tasks import (
    download_author_works,
    download_single_file,
    refresh_retry_failed_downloads,
    resume_task,
)
from app.core import redis_client
from app.services.downloader import (
    author_profile_has_identity,
)
from app.core.config import settings
from app.core.runtime_config import get_runtime_config
from app.services.media_paths import resolve_media_path
from app.services.download_task_factory import ensure_download_task_async
from app.services.archive_rules import (
    get_archive_rules,
    serialize_archive_rules,
    work_matches_archive_rules,
)
from app.services.work_manager import recalc_author_counts, refresh_work_download_state
from app.services.work_metadata import apply_work_payload
from app.services.work_factory import ensure_work_async
from app.services.unified_task_operations import (
    TaskOperationError,
    delete_douyin_tasks,
    delete_task_with_files,
    deletion_summary,
    operate_task,
)
from app.services.download_state_lock import lock_works
from app.services.download_lifecycle import StaleDownloadAttempt, prepare_download_retry
from app.services.douyin_account import get_request_context
from app.services.douyin_errors import (
    DouyinCooldownError,
    DouyinRequestError,
    classify_stored_task_error,
    http_status_for_douyin_error,
)
from app.services.douyin_source import (
    DouyinSource,
    build_author_profile_url,
    build_douyin_source,
)

router = APIRouter(prefix="/tasks", tags=["下载任务"])

VIDEO_PREVIEW_EXTENSIONS = {".mp4", ".mov", ".m4v", ".webm"}
IMAGE_PREVIEW_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
PREVIEWABLE_EXTENSIONS = VIDEO_PREVIEW_EXTENSIONS | IMAGE_PREVIEW_EXTENSIONS


def _parse_preview_range(value: str, file_size: int) -> tuple[int, int]:
    """解析单段 HTTP bytes Range；移动端视频预览依赖 206 响应。"""
    if not value.startswith("bytes=") or "," in value:
        raise ValueError("unsupported range")
    start_text, separator, end_text = value[6:].partition("-")
    if not separator:
        raise ValueError("invalid range")
    if not start_text:
        suffix_length = int(end_text)
        if suffix_length <= 0:
            raise ValueError("invalid suffix")
        start = max(0, file_size - suffix_length)
        end = file_size - 1
    else:
        start = int(start_text)
        end = int(end_text) if end_text else file_size - 1
    if start < 0 or start >= file_size or end < start:
        raise ValueError("range outside file")
    return start, min(end, file_size - 1)


def _iter_preview_range(file_path: Path, start: int, end: int):
    remaining = end - start + 1
    with file_path.open("rb") as file:
        file.seek(start)
        while remaining > 0:
            chunk = file.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


async def _raise_if_douyin_cooling() -> None:
    from app.services.douyin_account import get_active_douyin_risk_state_sync
    state = await asyncio.to_thread(get_active_douyin_risk_state_sync)
    if state.get("active"):
        exc = DouyinCooldownError(
            retry_after=int(state.get("retry_after") or 1),
            reason=state.get("error_type") or "argus_blocked",
        )
        raise HTTPException(status_code=429, detail=exc.as_dict())


def _update_task_runtime(
    task_ids: List[int],
    *,
    pause: bool = False,
    resume: bool = False,
    clear_progress: bool = False,
) -> None:
    """批量执行同步 Redis 操作，供异步接口在线程中调用。"""
    for task_id in task_ids:
        if pause:
            redis_client.pause_task(task_id)
        if resume:
            redis_client.resume_task(task_id)
        if clear_progress:
            redis_client.delete_progress(task_id)


_risk_retry_memo = {"at": 0.0, "version": None, "value": 0}


def _risk_retry_after() -> int:
    """列表里每个风控类失败任务都要显示当前会话冷却剩余时间；按版本缓存一秒。"""
    now = time.monotonic()
    from app.services.douyin_account import get_active_context_version_sync
    try:
        active_version = get_active_context_version_sync()
    except Exception:
        return 0
    if not active_version:
        return 0
    if active_version != _risk_retry_memo["version"] or now - _risk_retry_memo["at"] > 1.0:
        try:
            _risk_retry_memo["value"] = int(
                redis_client.get_douyin_risk_state(
                    context_version=active_version, require_version=True,
                ).get("retry_after") or 0
            )
        except Exception:
            _risk_retry_memo["value"] = 0
        _risk_retry_memo["version"] = active_version
        _risk_retry_memo["at"] = now
    return int(_risk_retry_memo["value"])


def _dispatch_download_tasks(
    task_ids: List[int],
    *,
    force_refresh: bool = False,
    deferred_until: Optional[dict[int, Optional[datetime]]] = None,
) -> int:
    """批量向 Celery 投递任务，返回实际成功投递/预约的数量。"""
    from app.services.download_lifecycle import dispatch_douyin_tasks
    stats = dispatch_douyin_tasks(
        task_ids,
        force_refresh=force_refresh,
        deferred_until=deferred_until,
        apply_fn=download_single_file.apply_async,
    )
    return stats["dispatched"] + stats["deferred"]


def _build_task_preview_data(
    task: DownloadTask,
    work: Optional[Work],
    *,
    include_remote_preview: bool = True,
) -> dict:
    """构造任务预览元数据。"""
    if not work:
        return {
            "preview_media_type": None,
            "preview_url": None,
            "local_preview_available": False,
        }

    if task.status == "completed" and task.file_path:
        # 实况图集的已落盘资源可以是 MP4。列表不读取整份远端 URL JSON，
        # 媒体类型以实际本地资源为准，避免把视频交给 <img>。
        suffix = Path(task.file_path).suffix.lower()
        video = work.work_type == "video" or suffix in {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".ts", ".m2ts", ".flv"}
        return {
            "preview_media_type": "video" if video else "image",
            "preview_url": f"/api/tasks/{task.id}/preview",
            "local_preview_available": True,
        }

    if work.work_type == "video":
        return {
            "preview_media_type": "video",
            "preview_url": None,
            "local_preview_available": False,
        }

    image_urls = (work.image_urls or []) if include_remote_preview else []
    live_photo_urls = (work.live_photo_urls or []) if include_remote_preview else []
    live_photo_url = (
        live_photo_urls[task.file_index]
        if 0 <= task.file_index < len(live_photo_urls)
        else None
    )
    preview_url = None
    if task.status == "completed" and task.file_path:
        preview_url = f"/api/tasks/{task.id}/preview"
    elif live_photo_url:
        preview_url = live_photo_url
    elif 0 <= task.file_index < len(image_urls):
        preview_url = image_urls[task.file_index]

    return {
        "preview_media_type": "video" if live_photo_url else "image",
        "preview_url": preview_url,
        "local_preview_available": task.status == "completed" and bool(task.file_path),
    }


def _serialize_download_task(
    task: DownloadTask,
    *,
    include_remote_preview: bool = True,
    risk_retry_after: int | None = None,
) -> DownloadTaskResponse:
    """将任务 ORM 对象转换为包含预览字段的响应对象。"""
    work = task.work
    author = work.author if work else None
    preview_data = _build_task_preview_data(
        task,
        work,
        include_remote_preview=include_remote_preview,
    )

    item = DownloadTaskResponse.model_validate(task)
    if task.status != "downloading":
        item.download_speed = 0
    item.author_id = author.id if author else None
    item.author_nickname = author.nickname if author else None
    item.aweme_id = work.aweme_id if work else None
    item.work_title = work.title if work else None
    item.work_type = work.work_type if work else None
    item.published_at = work.published_at if work else None
    item.image_count = work.image_count if work else 0
    item.preview_media_type = preview_data["preview_media_type"]
    item.preview_url = preview_data["preview_url"]
    item.local_preview_available = preview_data["local_preview_available"]
    error_meta = (
        {"error_code": None, "error_category": None, "error_action": None}
        if task.status == "skipped"
        else classify_stored_task_error(task.error_message)
    )
    item.error_code = error_meta["error_code"]
    item.error_category = error_meta["error_category"]
    item.error_action = error_meta["error_action"]
    if item.error_category == "risk_control":
        item.retry_after = _risk_retry_after() if risk_retry_after is None else int(risk_retry_after)
    return item


@router.post("/download", response_model=BatchDownloadResponse)
async def create_download_task(
    request: BatchDownloadRequest,
    db: AsyncSession = Depends(get_async_db)
):
    """
    创建下载任务 - 自动识别作者主页链接或单个作品链接
    """
    try:
        await _raise_if_douyin_cooling()
        current_settings = await asyncio.to_thread(settings.snapshot)
        request_context = await get_request_context(db)
        
        # 检查 Celery Worker 是否在线
        try:
            def _ping_worker():
                from app.tasks.celery_app import celery_app
                return celery_app.control.ping(timeout=2.0)
            ping_result = await asyncio.to_thread(_ping_worker)
            if not ping_result:
                raise HTTPException(
                    status_code=503,
                    detail="Celery Worker 未运行，无法执行下载任务。请在服务器上启动 Worker。"
                )
        except HTTPException:
            raise
        except Exception:
            pass

        runtime_config = await get_runtime_config(db)
        source = build_douyin_source(
            request_context.cookie, current_settings.DOWNLOAD_DIR,
            runtime_config=runtime_config, request_context=request_context,
        )

        url_info = await asyncio.to_thread(source.resolve_input, request.share_url)

        if url_info["type"] == "work":
            return await _handle_single_work(source, url_info["canonical_url"], db)
        else:
            if not request.allow_author_scan:
                raise HTTPException(status_code=400, detail={
                    "code": "author_link_requires_confirmation",
                    "message": "该链接指向作者主页，尚未创建下载任务。可改为订阅作者，或明确选择下载作者作品。",
                })
            return await _handle_author_download(source, url_info["sec_uid"], db)
    
    except DouyinRequestError as e:
        raise HTTPException(status_code=http_status_for_douyin_error(e), detail=e.as_dict())
    except (ValueError, json.JSONDecodeError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"创建任务失败: {str(e)}")


async def _handle_author_download(
    source: DouyinSource, sec_uid: str, db: AsyncSession
) -> BatchDownloadResponse:
    """处理作者主页链接 - 原有逻辑"""
    result = await db.execute(select(Author).where(Author.sec_uid == sec_uid))
    author = result.scalar_one_or_none()
    author_exists = author is not None
    author_info = await asyncio.to_thread(source.fetch_profile, sec_uid)

    if not author and not author_profile_has_identity(author_info):
        detail = author_info.get("account_status_detail") or author_info.get("account_status_label") or "抖音未返回可用的作者资料"
        raise HTTPException(status_code=502, detail=f"无法获取作者资料，未创建作者记录：{detail}")

    if not author:
        author = Author(
            sec_uid=sec_uid,
            nickname=author_info.get("nickname"),
            share_url=author_info.get("profile_url") or build_author_profile_url(sec_uid),
            avatar_url=author_info.get("avatar_url")
        )
        db.add(author)
        await db.flush()
    else:
        author.nickname = author_info.get("nickname") or author.nickname
        author.avatar_url = await asyncio.to_thread(source.updated_avatar_url, author.id, author.avatar_url, author_info.get("avatar_url"))
        author.share_url = author_info.get("profile_url") or build_author_profile_url(sec_uid) or author.share_url

    author_created_at = author.created_at
    await recalc_author_counts(db, author)
    await db.commit()

    author_position = None
    if author_exists and author_created_at:
        pos_result = await db.execute(select(func.count(Author.id)).where(or_(
            Author.created_at > author_created_at,
            and_(Author.created_at == author_created_at, Author.id > author.id),
        )))
        author_position = pos_result.scalar() or 0

    queued = await asyncio.to_thread(download_author_works.delay, author.id, start_index=1)

    return BatchDownloadResponse(
        url_type="author",
        author_id=author.id,
        author_nickname=author.nickname,
        total_works=author.total_works or 0,
        created_tasks=0,
        task_ids=[],
        job_id=queued.id,
        author_already_exists=author_exists,
        author_position=author_position
    )



async def _handle_single_work(
    source: DouyinSource, canonical_url: str, db: AsyncSession
) -> BatchDownloadResponse:
    """处理单个作品链接"""
    work_data = await asyncio.to_thread(source.fetch_work, canonical_url)
    work_info = work_data["work"]
    author_info = work_data["author_info"]
    sec_uid = author_info["sec_uid"]

    if not sec_uid:
        raise HTTPException(status_code=400, detail="无法获取作品作者信息")
    if not author_profile_has_identity(author_info):
        detail = author_info.get("account_status_detail") or author_info.get("account_status_label") or "抖音未返回可用的作者资料"
        raise HTTPException(status_code=502, detail=f"无法获取作者资料，未创建作者记录：{detail}")

    result = await db.execute(select(Author).where(Author.sec_uid == sec_uid))
    author = result.scalar_one_or_none()
    if not author:
        author = Author(
            sec_uid=sec_uid,
            nickname=author_info.get("nickname"),
            share_url=author_info.get("profile_url") or build_author_profile_url(sec_uid),
            avatar_url=author_info.get("avatar_url")
        )
        db.add(author)
        await db.flush()
    else:
        author.share_url = author_info.get("profile_url") or build_author_profile_url(sec_uid) or author.share_url

    aweme_id = work_info["aweme_id"]
    work, created = await ensure_work_async(db, aweme_id, author.id)
    apply_work_payload(db, work, work_info, preserve_existing=not created)

    archive_rules = await get_archive_rules(db)
    matches, reason = work_matches_archive_rules(work, archive_rules)
    if not matches:
        await db.commit()
        raise HTTPException(status_code=400, detail=f"作品未创建下载任务：{reason}")
    archive_snapshot = serialize_archive_rules(archive_rules)

    created_task_ids = []
    reused_task_ids = []
    deferred_until_map: dict[int, Optional[datetime]] = {}
    if work.work_type == "video":
        task, action = await ensure_download_task_async(
            db, work.id, 0, archive_rule_snapshot=archive_snapshot,
        )
        if action == "created":
            created_task_ids.append(task.id)
            deferred_until_map[task.id] = task.not_before
        elif action == "reused":
            reused_task_ids.append(task.id)
            deferred_until_map[task.id] = task.not_before
        if action != "existing":
            work.is_downloaded = False
    else:
        for img_idx in range(work.image_count):
            task, action = await ensure_download_task_async(
                db, work.id, img_idx, archive_rule_snapshot=archive_snapshot,
            )
            if action == "created":
                created_task_ids.append(task.id)
                deferred_until_map[task.id] = task.not_before
            elif action == "reused":
                reused_task_ids.append(task.id)
                deferred_until_map[task.id] = task.not_before
            if action != "existing":
                work.is_downloaded = False

    await recalc_author_counts(db, author)
    if work.author_id != author.id:
        await recalc_author_counts(db, await db.get(Author, work.author_id))
    await db.commit()

    all_task_ids = created_task_ids + reused_task_ids
    dispatched_count = await asyncio.to_thread(
        _dispatch_download_tasks, all_task_ids, deferred_until=deferred_until_map,
    )

    return BatchDownloadResponse(
        url_type="work",
        author_id=author.id,
        author_nickname=author.nickname,
        total_works=1,
        created_tasks=dispatched_count,
        task_ids=all_task_ids,
    )


@router.get("/", response_model=PaginatedTasksResponse)
async def list_tasks(
    status: Optional[str] = Query(None, description="按状态筛选"),
    author_id: Optional[int] = Query(None, description="按作者筛选"),
    q: Optional[str] = Query(None, max_length=200, description="搜索任务、作品或作者"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_async_db)
):
    """获取下载任务列表（带分页）"""
    common_filters = []
    if author_id:
        common_filters.append(Work.author_id == author_id)

    search_text = (q or "").strip()
    if search_text:
        escaped = search_text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        search_filters = [
            DownloadTask.file_name.ilike(pattern, escape="\\"),
            Work.title.ilike(pattern, escape="\\"),
            Work.aweme_id.ilike(pattern, escape="\\"),
            Author.nickname.ilike(pattern, escape="\\"),
        ]
        if search_text.isdigit():
            search_filters.append(DownloadTask.id == int(search_text))
        common_filters.append(or_(*search_filters))

    base_query = (
        select(DownloadTask).join(DownloadTask.work).outerjoin(Work.author)
        .where(*common_filters)
        .options(
            defer(DownloadTask.archive_rule_snapshot),
            contains_eager(DownloadTask.work).load_only(
                Work.aweme_id, Work.title, Work.work_type, Work.published_at, Work.image_count,
            ).contains_eager(Work.author).load_only(Author.nickname),
        )
    )
    status_count_query = select(DownloadTask.status, func.count(DownloadTask.id)).join(DownloadTask.work)
    if search_text:
        status_count_query = status_count_query.outerjoin(Work.author)
    status_count_query = status_count_query.where(*common_filters).group_by(DownloadTask.status)
    
    if status:
        base_query = base_query.where(DownloadTask.status == status)
    
    # 总数从同一筛选条件的状态汇总取得，分页查询只读取当页数据。
    query = base_query.order_by(
        DownloadTask.created_at.desc(),
        DownloadTask.id.desc(),
    )
    query = query.offset((page - 1) * page_size).limit(page_size)
    
    tasks = (await db.scalars(query)).all()
    status_counts = {
        str(row[0]): int(row[1] or 0)
        for row in (await db.execute(status_count_query)).all()
    }
    total = status_counts.get(status, 0) if status else sum(status_counts.values())
    
    # 计算总页数
    pages = (total + page_size - 1) // page_size if total > 0 else 1
    
    page_retry_after = 0
    if tasks:
        from app.services.douyin_account import get_active_douyin_risk_state_sync
        page_risk = await asyncio.to_thread(get_active_douyin_risk_state_sync)
        page_retry_after = int(page_risk.get("retry_after") or 0)
    items = [
        _serialize_download_task(
            task, include_remote_preview=False, risk_retry_after=page_retry_after,
        )
        for task in tasks
    ]
    
    return PaginatedTasksResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        pages=pages,
        status_counts=status_counts,
    )


@router.get("/failed/errors", response_model=MessageResponse)
async def get_failed_errors_for_toolbar(db: AsyncSession = Depends(get_async_db)):
    """静态路径别名，避免与 /{task_id} 动态路由发生匹配冲突。"""
    return await get_all_failed_errors(db)


@router.get("/{task_id}/preview")
@media_cookie
async def preview_task_video(
    task_id: int,
    request: Request,
    db: AsyncSession = Depends(get_async_db),
):
    """预览已完成的本地媒体文件。"""
    result = await db.execute(
        select(DownloadTask).where(DownloadTask.id == task_id)
    )
    task = result.scalar_one_or_none()

    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status != "completed":
        raise HTTPException(status_code=400, detail="仅支持预览已完成任务")
    if not task.file_path:
        raise HTTPException(status_code=404, detail="任务没有可预览文件")

    try:
        current_settings = await asyncio.to_thread(settings.snapshot)
        file_path = await asyncio.to_thread(
            resolve_media_path,
            task.file_path,
            current_settings.DOWNLOAD_DIR,
        )
    except ValueError:
        raise HTTPException(status_code=403, detail="文件不在下载目录内")

    if file_path.suffix.lower() not in PREVIEWABLE_EXTENSIONS:
        raise HTTPException(status_code=400, detail="仅支持预览图片或视频文件")
    if not await asyncio.to_thread(file_path.is_file):
        raise HTTPException(status_code=404, detail="预览文件不存在")

    media_type = mimetypes.guess_type(str(file_path))[0] or "video/mp4"
    if file_path.suffix.lower() in VIDEO_PREVIEW_EXTENSIONS:
        file_size = (await asyncio.to_thread(file_path.stat)).st_size
        range_header = request.headers.get("range")
        if range_header:
            try:
                start, end = _parse_preview_range(range_header, file_size)
            except (TypeError, ValueError):
                raise HTTPException(
                    status_code=416,
                    detail="请求的视频范围无效",
                    headers={"Content-Range": f"bytes */{file_size}"},
                )
            return StreamingResponse(
                _iter_preview_range(file_path, start, end),
                status_code=206,
                media_type=media_type,
                headers={
                    "Accept-Ranges": "bytes",
                    "Content-Range": f"bytes {start}-{end}/{file_size}",
                    "Content-Length": str(end - start + 1),
                    "Content-Disposition": "inline",
                    "Cache-Control": "private, max-age=60",
                },
            )
    return FileResponse(
        path=str(file_path),
        media_type=media_type,
        filename=file_path.name,
        content_disposition_type="inline",
        headers={"Cache-Control": "private, max-age=60", "Accept-Ranges": "bytes"},
    )


@router.get("/{task_id}", response_model=DownloadTaskResponse)
async def get_task(task_id: int, db: AsyncSession = Depends(get_async_db)):
    """获取单个任务详情"""
    result = await db.execute(
        select(DownloadTask)
        .options(selectinload(DownloadTask.work).selectinload(Work.author))
        .where(DownloadTask.id == task_id)
    )
    task = result.scalar_one_or_none()
    
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    
    return _serialize_download_task(task)


@router.get("/{task_id}/progress", response_model=TaskProgressResponse)
async def get_task_progress(task_id: int, db: AsyncSession = Depends(get_async_db)):
    """获取任务实时进度"""
    task = (await db.execute(select(DownloadTask).where(DownloadTask.id == task_id))).scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    progress = await asyncio.to_thread(redis_client.get_progress, task_id)
    
    if (progress and task.status == "downloading"
            and progress.get("attempt_id", progress.get("celery_task_id")) == task.celery_task_id):
        eta = None
        if progress.get("speed", 0) > 0:
            remaining = progress.get("total_bytes", 0) - progress.get("downloaded_bytes", 0)
            eta = int(remaining / progress["speed"])
        
        return TaskProgressResponse(
            task_id=task_id,
            celery_task_id=progress.get("celery_task_id"),
            status=progress.get("status", "downloading"),
            file_name=progress.get("file_name"),
            total_bytes=progress.get("total_bytes", 0),
            downloaded_bytes=progress.get("downloaded_bytes", 0),
            progress_percent=progress.get("progress_percent", 0),
            download_speed=progress.get("speed", 0),
            eta_seconds=eta
        )
    
    # Redis 中没有，从数据库获取
    result = await db.execute(
        select(DownloadTask).where(DownloadTask.id == task_id)
    )
    task = result.scalar_one_or_none()
    
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    
    return TaskProgressResponse(
        task_id=task.id,
        celery_task_id=task.celery_task_id,
        status=task.status,
        file_name=task.file_name,
        total_bytes=task.total_bytes,
        downloaded_bytes=task.downloaded_bytes,
        progress_percent=task.progress_percent,
        download_speed=task.download_speed if task.status == "downloading" else 0,
        eta_seconds=None
    )


@router.post("/{task_id}/pause", response_model=MessageResponse)
async def pause_task(task_id: int, db: AsyncSession = Depends(get_async_db)):
    """暂停下载任务"""
    try:
        await operate_task(db, f"douyin:{task_id}", "pause")
    except TaskOperationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return MessageResponse(success=True, message="暂停信号已发送")


@router.post("/{task_id}/resume", response_model=MessageResponse)
async def resume_task_api(task_id: int, db: AsyncSession = Depends(get_async_db)):
    """恢复暂停的任务"""
    try:
        result = await operate_task(db, f"douyin:{task_id}", "resume")
    except TaskOperationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    if result and result.get("deferred"):
        return MessageResponse(
            success=True,
            message=f"任务已恢复，按原延期将在约 {result.get('retry_after', 0)} 秒后执行",
            data=result,
        )
    return MessageResponse(success=True, message="任务已恢复")


@router.post("/{task_id}/cancel", response_model=MessageResponse)
async def cancel_task(task_id: int, db: AsyncSession = Depends(get_async_db)):
    """取消下载任务"""
    try:
        await operate_task(db, f"douyin:{task_id}", "cancel")
    except TaskOperationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return MessageResponse(success=True, message="任务已取消")


@router.post("/{task_id}/retry", response_model=MessageResponse)
async def retry_task(task_id: int, db: AsyncSession = Depends(get_async_db)):
    """重试失败的任务"""
    try:
        result = await operate_task(db, f"douyin:{task_id}", "retry")
    except TaskOperationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    if result and result.get("deferred"):
        return MessageResponse(
            success=True,
            message=f"任务处于风控延期，已预约约 {result.get('retry_after', 0)} 秒后自动执行",
            data=result,
        )
    return MessageResponse(success=True, message="任务已重新提交")


@router.post("/{task_id}/force-retry", response_model=MessageResponse)
async def force_retry_task(task_id: int, db: AsyncSession = Depends(get_async_db)):
    """强制重试任务（用于卡住的下载任务）"""
    result = await db.execute(
        select(DownloadTask).where(DownloadTask.id == task_id)
    )
    task = result.scalar_one_or_none()

    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")

    if task.status == "completed":
        raise HTTPException(status_code=400, detail="任务已完成，无法重试")

    if task.status in {"pending", "downloading"}:
        raise HTTPException(status_code=409, detail="任务仍在执行或排队，请先取消，再重试；不能启动第二份下载")
    try:
        op_result = await operate_task(db, f"douyin:{task_id}", "resume" if task.status == "paused" else "retry")
    except TaskOperationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    if op_result and op_result.get("deferred"):
        return MessageResponse(
            success=True,
            message=f"任务处于风控延期，已预约约 {op_result.get('retry_after', 0)} 秒后自动执行",
            data=op_result,
        )

    return MessageResponse(success=True, message="任务已强制重新提交")


@router.delete("/{task_id}", response_model=MessageResponse)
async def delete_task(
    task_id: int,
    delete_files: bool = Query(False, description="同时删除已完整下载的文件；不完整文件总会清理"),
    db: AsyncSession = Depends(get_async_db),
):
    """删除下载任务"""
    try:
        files = await delete_task_with_files(db, f"douyin:{task_id}", delete_files=delete_files)
    except TaskOperationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    summary = deletion_summary(files)
    return MessageResponse(success=True, message="任务已删除" + (f"，{summary}" if summary else ""), data=files)


@router.post("/force-retry-all-downloading", response_model=MessageResponse)
async def force_retry_all_downloading(db: AsyncSession = Depends(get_async_db)):
    """批量强制重试所有卡住的下载中任务"""
    result = await db.execute(
        select(DownloadTask).where(DownloadTask.status == "downloading")
    )
    stuck_tasks = result.scalars().all()

    if not stuck_tasks:
        return MessageResponse(success=True, message="没有下载中的任务", data={"count": 0})

    raise HTTPException(status_code=409, detail="不能重置正在执行的任务。请先批量取消，确认取消后再重试；卡住恢复由后台检测处理")


@router.post("/retry-all-failed", response_model=MessageResponse)
async def retry_all_failed_tasks(db: AsyncSession = Depends(get_async_db)):
    """一键重试所有失败的任务"""
    from app.services.douyin_account import get_active_douyin_risk_state_sync
    state = await asyncio.to_thread(get_active_douyin_risk_state_sync)
    if state.get("active"):
        return MessageResponse(
            success=True,
            message=f"抖音接口正在冷却，已跳过失败任务；约 {state.get('retry_after', 0)} 秒后再试",
            data={"count": 0, "skipped": "risk_cooldown", "retry_after": state.get("retry_after", 0)},
        )
    # 每次请求只处理一批：失败任务可能有数万个，一次全部加锁会形成长事务并长时间占用连接。
    # 只重试失败任务，不包含用户主动取消的任务，与统一任务页的“全部重试”一致。
    total_failed = int(await db.scalar(
        select(func.count(DownloadTask.id)).where(DownloadTask.status == "failed")
    ) or 0)
    batch_ids = list((await db.scalars(
        select(DownloadTask.id).where(DownloadTask.status == "failed")
        .order_by(DownloadTask.id).limit(RETRY_ALL_BATCH)
    )).all())
    await lock_works(db, list((await db.scalars(
        select(DownloadTask.work_id).where(DownloadTask.id.in_(batch_ids))
    )).all()))
    result = await db.execute(select(DownloadTask).where(
        DownloadTask.id.in_(batch_ids), DownloadTask.status == "failed",
    ).order_by(DownloadTask.id).with_for_update().execution_options(populate_existing=True))
    failed_tasks = result.scalars().all()

    if not failed_tasks:
        return MessageResponse(success=True, message="没有失败的任务需要重试", data={"count": 0})

    # 重置所有失败任务的状态
    count = 0
    deferred_until_map: dict[int, Optional[datetime]] = {}
    for task in failed_tasks:
        prepare_download_retry(task)
        deferred_until_map[task.id] = task.not_before
        count += 1
    owner_ids = set()
    for work_id in sorted({task.work_id for task in failed_tasks}):
        work = await db.get(Work, work_id)
        if work:
            await refresh_work_download_state(db, work)
            owner_ids.add(work.author_id)
    for owner_id in sorted(owner_ids):
        await recalc_author_counts(db, await db.get(Author, owner_id))

    await db.commit()

    # 触发所有任务的下载（区分立即投递、未来预约、已失效与投递失败）。
    from app.services.download_lifecycle import dispatch_douyin_tasks
    dispatch_stats = await asyncio.to_thread(
        dispatch_douyin_tasks,
        [task.id for task in failed_tasks],
        deferred_until=deferred_until_map,
        apply_fn=download_single_file.apply_async,
    )
    submitted_count = dispatch_stats["dispatched"] + dispatch_stats["deferred"]

    remaining = max(0, total_failed - count)
    return MessageResponse(
        success=True,
        message=f"已重新提交 {submitted_count} 个失败任务"
        + (f"（其中预约延期 {dispatch_stats['deferred']} 个）" if dispatch_stats["deferred"] else "")
        + (f"，跳过 {dispatch_stats['skipped_stale']} 个" if dispatch_stats["skipped_stale"] else "")
        + (f"，投递失败 {dispatch_stats['failed']} 个" if dispatch_stats["failed"] else "")
        + (f"，还有 {remaining} 个，请再次点击继续" if remaining else ""),
        data={
            "count": submitted_count,
            "requested": count,
            "dispatched": dispatch_stats["dispatched"],
            "deferred": dispatch_stats["deferred"],
            "skipped_stale": dispatch_stats["skipped_stale"],
            "failed": dispatch_stats["failed"],
            "remaining": remaining,
        },
    )


RETRY_ALL_BATCH = 500


# 失败任务可能有数万条；一次只返回最近的一部分，避免把全部错误文本读进内存。
FAILED_ERRORS_LIMIT = 500


@router.get("/all-failed-errors", response_model=MessageResponse)
async def get_all_failed_errors(db: AsyncSession = Depends(get_async_db)):
    """获取所有失败任务的错误信息"""
    conditions = (
        DownloadTask.status.in_(["failed", "cancelled"]),
        DownloadTask.error_message.isnot(None),
    )
    total = int(await db.scalar(select(func.count(DownloadTask.id)).where(*conditions)) or 0)
    result = await db.execute(
        select(DownloadTask.id, DownloadTask.file_name, DownloadTask.error_message)
        .where(*conditions)
        .order_by(DownloadTask.id.desc())
        .limit(FAILED_ERRORS_LIMIT)
    )
    failed_tasks = result.all()

    errors = [
        f"[任务{t.id}] {t.file_name or '未知'}: {t.error_message}"
        for t in failed_tasks
    ]
    truncated = total > len(errors)

    return MessageResponse(
        success=True,
        message=f"共 {total} 个失败任务" + (f"，仅列出最近 {len(errors)} 个" if truncated else ""),
        data={"count": total, "errors": errors, "truncated": truncated}
    )


BATCH_DELETE_SIZE = 100


@router.post("/batch-delete", response_model=MessageResponse)
async def batch_delete_tasks(
    status: str = Query(..., description="要删除的任务状态"),
    db: AsyncSession = Depends(get_async_db)
):
    """批量删除指定状态的所有任务"""
    # 查询待删除的任务
    # 只取 ID：这里不需要完整的任务对象。
    ids = list((await db.execute(
        select(DownloadTask.id).where(DownloadTask.status == status).order_by(DownloadTask.id)
    )).scalars().all())

    if not ids:
        return MessageResponse(success=True, message="没有可删除的任务", data={"count": 0})

    count = 0
    # 每批独立提交：删除时还要隔离不完整文件，单个长事务会拉长锁持有时间并放大回滚范围。
    for start in range(0, len(ids), BATCH_DELETE_SIZE):
        try:
            count += await delete_douyin_tasks(db, ids[start:start + BATCH_DELETE_SIZE])
        except TaskOperationError as exc:
            await db.rollback()
            detail = f"已删除 {count} 个任务后停止：{exc}" if count else str(exc)
            raise HTTPException(status_code=exc.status_code, detail=detail) from exc

    await asyncio.to_thread(
        redis_client.append_activity_log,
        "info", "api", f"🗑️ 批量删除 {count} 个 {status} 状态的任务", "",
    )

    return MessageResponse(
        success=True,
        message=f"已删除 {count} 个任务",
        data={"count": count}
    )


@router.post("/pause-all", response_model=MessageResponse)
async def pause_all_tasks(db: AsyncSession = Depends(get_async_db)):
    """暂停所有正在下载和等待中的任务（锁定读取与更新，避免状态切换窗口漏判）。"""
    rows = list((await db.execute(
        select(DownloadTask.id, DownloadTask.status, DownloadTask.celery_task_id)
        .where(DownloadTask.status.in_(["downloading", "pending"]))
        .order_by(DownloadTask.id)
        .with_for_update()
    )).all())

    if not rows:
        return MessageResponse(success=True, message="没有需要暂停的任务", data={"count": 0})

    downloading_tokens = [(row.id, row.celery_task_id) for row in rows if row.status == "downloading" and row.celery_task_id]
    pending_tokens = [(row.id, row.celery_task_id) for row in rows if row.status == "pending" and row.celery_task_id]
    downloading_ids = [row.id for row in rows if row.status == "downloading"]
    pending_ids = [row.id for row in rows if row.status == "pending"]
    count = len(rows)

    for start in range(0, len(downloading_ids), BATCH_DELETE_SIZE):
        chunk = downloading_ids[start:start + BATCH_DELETE_SIZE]
        await db.execute(
            update(DownloadTask)
            .where(DownloadTask.id.in_(chunk), DownloadTask.status == "downloading")
            .values(pause_requested=True)
        )
    for start in range(0, len(pending_ids), BATCH_DELETE_SIZE):
        chunk = pending_ids[start:start + BATCH_DELETE_SIZE]
        await db.execute(
            update(DownloadTask)
            .where(DownloadTask.id.in_(chunk), DownloadTask.status == "pending")
            # 批量暂停仅撤销当前预约令牌，不得清空仍有效的业务风控延期。
            .values(status="paused", pause_requested=False, celery_task_id=None)
        )

    await db.commit()
    try:
        for tid, token in downloading_tokens:
            await asyncio.to_thread(redis_client.pause_download_attempt, tid, token)
        for tid, token in pending_tokens:
            await asyncio.to_thread(redis_client.invalidate_download_attempt, tid, token)
    except Exception:
        pass

    return MessageResponse(
        success=True,
        message=f"已暂停 {count} 个任务",
        data={"count": count}
    )


@router.post("/refresh-retry/{task_id}", response_model=MessageResponse, status_code=202)
async def refresh_retry_task(task_id: int, db: AsyncSession = Depends(get_async_db)):
    """立即提交后台任务，由 Worker 刷新链接后重试。"""
    await _raise_if_douyin_cooling()
    result = await db.execute(
        select(DownloadTask).where(DownloadTask.id == task_id)
    )
    task = result.scalar_one_or_none()

    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")

    if task.status not in ("failed", "cancelled"):
        raise HTTPException(status_code=400, detail=f"任务状态为 {task.status}，无需重试")

    try:
        result = await operate_task(db, f"douyin:{task_id}", "refresh_retry")
    except TaskOperationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    if result and result.get("deferred"):
        return MessageResponse(
            success=True,
            message=f"任务处于风控延期，已预约约 {result.get('retry_after', 0)} 秒后后台刷新链接并重试",
            data=result,
        )
    return MessageResponse(success=True, message="已提交后台刷新链接并重试")


@router.post("/refresh-retry-all-failed", response_model=MessageResponse, status_code=202)
async def refresh_retry_all_failed(db: AsyncSession = Depends(get_async_db)):
    """批量重置失败任务，由 Worker 分别刷新链接后重试。"""
    await _raise_if_douyin_cooling()
    result = await db.execute(select(func.count(DownloadTask.id)).where(
        DownloadTask.status.in_(["failed", "cancelled"])
    ))
    failed_count = int(result.scalar() or 0)
    if not failed_count:
        return MessageResponse(success=True, message="没有失败的任务需要重试", data={"count": 0})
    await asyncio.to_thread(refresh_retry_failed_downloads.delay)
    return MessageResponse(
        success=True,
        message=f"已提交后台处理，预计刷新重试 {failed_count} 个任务",
        data={"count": failed_count}
    )


@router.post("/redispatch-pending", response_model=MessageResponse)
async def redispatch_pending_tasks(db: AsyncSession = Depends(get_async_db)):
    """
    重新分发已到期的 pending 状态任务（保留有意延迟和已请求暂停的任务）。
    """
    now = datetime.now()
    all_pending = list((await db.execute(
        select(
            DownloadTask.id,
            DownloadTask.not_before,
            DownloadTask.pause_requested,
            DownloadTask.celery_task_id,
        )
        .where(DownloadTask.status == "pending")
        .order_by(DownloadTask.id)
    )).all())

    if not all_pending:
        return MessageResponse(
            success=True,
            message="没有待处理任务",
            data={"count": 0, "skipped_deferred": 0},
        )

    pending_targets = [
        (row.id, row.celery_task_id) for row in all_pending
        if not row.pause_requested and (row.not_before is None or row.not_before <= now)
    ]
    pending_ids = [tid for tid, _ in pending_targets]
    skipped_deferred = sum(
        1 for row in all_pending
        if not row.pause_requested and row.not_before is not None and row.not_before > now
    )
    if not pending_ids:
        return MessageResponse(
            success=True,
            message="没有已到期可重新分发的任务",
            data={"count": 0, "skipped_deferred": skipped_deferred},
        )

    def _redispatch_cas():
        dispatched = 0
        for tid, old_token in pending_targets:
            try:
                opts = {"_expected_token": old_token} if old_token is not None else {}
                download_single_file.apply_async(args=[tid], **opts)
                dispatched += 1
            except StaleDownloadAttempt:
                continue
        return dispatched

    requested_count = len(pending_ids)
    actual_count = await asyncio.to_thread(_redispatch_cas)

    await asyncio.to_thread(
        redis_client.append_activity_log,
        "info", "api",
        f"🔄 重新分发 {actual_count} 个 pending 任务到队列",
        f"requested={requested_count}, dispatched={actual_count}, skipped_deferred={skipped_deferred}",
    )

    return MessageResponse(
        success=True,
        message=f"已重新分发 {actual_count} 个待处理任务",
        data={"count": actual_count, "requested": requested_count, "skipped_deferred": skipped_deferred}
    )
