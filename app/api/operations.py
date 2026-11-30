"""Cross-platform operations views: readiness, unified tasks, and storage audit."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import importlib.util
import json
import logging
import os
from pathlib import Path
import shutil
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import case, func, literal, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager, defer, joinedload

from app.api.exclusions import router as exclusions_router
from app.api.insights import router as insights_router
from app.api.media_library import router as media_library_router
from app.api.subscription_backup import router as subscription_backup_router
from app.core import redis_client
from app.core.config import settings
from app.core.revision import runtime_revision
from app.models.database import get_async_db
from app.models.models import (
    Author,
    DouyinAccountProfile,
    DownloadHistory,
    DownloadTask,
    MediaStatsSnapshot,
    PlatformCredential,
    PlatformDownloadTask,
    PlatformMediaAsset,
    SystemConfig,
    Work,
    WorkStatsSnapshot,
    XAuthor,
    XDownloadTask,
    XMediaAsset,
)
from app.services.platform_registry import platform_registry
from app.services.storage_maintenance import (
    apply_storage_repair_plan,
    build_storage_repair_plan,
    storage_journals, restore_quarantined,
)
from app.tasks.operations_tasks import run_storage_audit_task, run_storage_repair_all_task
from app.tasks.operations_tasks import retry_all_failed_task, delete_all_failed_task
from app.services.bulk_task_retry import create_job, failed_task_count, get_job, release_lock, save_job
from app.services.unified_task_operations import TaskOperationError, deletion_summary, operate_task
from app.services.x_cookie_manager import X_COOKIE_CONFIG_KEY
from app.models.schemas import MessageResponse, UnifiedTaskActionRequest
from app.services.media_library import douyin_media_type
from app.services.media_paths import media_file_stat
from app.services.task_scope import visible_platform_tasks


router = APIRouter(prefix="/operations", tags=["统一运维"])
router.include_router(media_library_router)
router.include_router(exclusions_router)
router.include_router(insights_router)
router.include_router(subscription_backup_router)
logger = logging.getLogger(__name__)


class StorageRepairTarget(BaseModel):
    issue_type: Literal[
        "stale_record_path", "missing_record", "zero_byte_file", "partial_file", "orphan_file",
    ]
    record_kind: Literal["download_task", "download_history", "x_media", "platform_media"] | None = None
    record_id: int | None = Field(None, ge=1)
    path: str = Field(..., min_length=1, max_length=4096)


class StorageRepairRequest(BaseModel):
    targets: list[StorageRepairTarget] = Field(..., min_length=1, max_length=200)
    dry_run: bool = True


class RetryAllFailedRequest(BaseModel):
    platform: Literal["", "douyin", "x", "tiktok", "weibo", "bilibili", "xhs", "instagram"] = ""


def _root_check(path_value: str) -> dict[str, Any]:
    try:
        path = Path(path_value).expanduser().resolve(strict=False)
        exists = path.is_dir()
        return {
            "path": str(path),
            "exists": exists,
            "writable": exists and os.access(path, os.W_OK),
        }
    except (OSError, RuntimeError, ValueError):
        return {"path": str(path_value), "exists": False, "writable": False}


def _xhs_service_check() -> dict[str, Any]:
    try:
        import requests

        session = requests.Session()
        session.trust_env = False
        try:
            response = session.get("http://127.0.0.1:5556/health", timeout=(1, 2))
            return {"ok": response.status_code < 500, "status_code": response.status_code}
        finally:
            session.close()
    except Exception:
        return {"ok": False, "status_code": None}


async def _platform_success_evidence(db: AsyncSession) -> dict[str, dict[str, Any]]:
    """汇总真实完成且已登记媒体的任务，不把本地预检等同于外部验收。"""
    evidence: dict[str, dict[str, Any]] = {}

    douyin_row = (await db.execute(
        select(
            func.max(DownloadTask.completed_at),
            func.count(func.distinct(DownloadTask.id)),
        )
        .join(DownloadHistory, DownloadHistory.task_id == DownloadTask.id)
        .where(DownloadTask.status == "completed")
    )).one()
    if douyin_row[0]:
        evidence["douyin"] = {
            "validated_sources": {"work"},
            "last_success_at": douyin_row[0],
            "successful_task_count": int(douyin_row[1] or 0),
        }

    x_source_type = case(
        (XDownloadTask.profile_url.ilike("%/status/%"), "work"),
        else_="profile",
    )
    x_rows = (await db.execute(
        select(
            x_source_type.label("source_type"),
            func.max(XDownloadTask.completed_at).label("last_success_at"),
            func.count(func.distinct(XDownloadTask.id)).label("task_count"),
        )
        .join(XMediaAsset, XMediaAsset.task_id == XDownloadTask.id)
        .where(XDownloadTask.status == "completed")
        .group_by(x_source_type)
    )).all()
    if x_rows:
        x_success_times = [row.last_success_at for row in x_rows if row.last_success_at]
        evidence["x"] = {
            "validated_sources": {str(row.source_type) for row in x_rows},
            "last_success_at": max(x_success_times, default=None),
            "successful_task_count": sum(int(row.task_count or 0) for row in x_rows),
        }

    platform_rows = (await db.execute(
        select(
            PlatformDownloadTask.platform,
            PlatformDownloadTask.source_type,
            func.max(PlatformDownloadTask.completed_at).label("last_success_at"),
            func.count(func.distinct(PlatformDownloadTask.id)).label("task_count"),
        )
        .join(PlatformMediaAsset, PlatformMediaAsset.task_id == PlatformDownloadTask.id)
        .where(PlatformDownloadTask.status == "completed")
        .group_by(PlatformDownloadTask.platform, PlatformDownloadTask.source_type)
    )).all()
    for row in platform_rows:
        item = evidence.setdefault(str(row.platform), {
            "validated_sources": set(),
            "last_success_at": None,
            "successful_task_count": 0,
        })
        item["validated_sources"].add(str(row.source_type or "profile"))
        if row.last_success_at and (
            item["last_success_at"] is None or row.last_success_at > item["last_success_at"]
        ):
            item["last_success_at"] = row.last_success_at
        item["successful_task_count"] += int(row.task_count or 0)
    return evidence


async def _latest_artifact_evidence(db: AsyncSession) -> dict[str, dict[str, dict[str, Any]]]:
    """核验最近成功记录对应的本地文件，证明当前版本可继续提供预览。"""
    result: dict[str, dict[str, dict[str, Any]]] = {}

    row = (await db.execute(
        select(DownloadTask.id, DownloadTask.file_path, DownloadTask.completed_at)
        .where(DownloadTask.status == "completed", DownloadTask.file_path.is_not(None))
        .order_by(DownloadTask.completed_at.desc().nullslast(), DownloadTask.id.desc())
        .limit(1)
    )).first()
    if row:
        exists, size = await asyncio.to_thread(media_file_stat, row.file_path)
        result["douyin"] = {"work": {
            "healthy": exists and size > 0, "task_id": int(row.id), "size_bytes": size,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }}

    for source_type in ("profile", "work"):
        source_condition = (
            XDownloadTask.profile_url.ilike("%/status/%")
            if source_type == "work"
            else ~XDownloadTask.profile_url.ilike("%/status/%")
        )
        row = (await db.execute(
            select(XDownloadTask.id, XMediaAsset.id, XMediaAsset.file_path)
            .join(XMediaAsset, XMediaAsset.task_id == XDownloadTask.id)
            .where(XDownloadTask.status == "completed", source_condition)
            .order_by(XDownloadTask.completed_at.desc().nullslast(), XMediaAsset.id.desc())
            .limit(1)
        )).first()
        if not row:
            continue
        task_id, asset_id, file_path = row
        exists, size = await asyncio.to_thread(media_file_stat, file_path)
        result.setdefault("x", {})[source_type] = {
            "healthy": exists and size > 0, "task_id": int(task_id),
            "asset_id": int(asset_id), "size_bytes": size,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }

    for definition in platform_registry.list():
        if definition.id in {"douyin", "x"}:
            continue
        capabilities = definition.to_dict()["capabilities"]
        for source in ("profile", "work"):
            if not capabilities[f"{source}_download"]:
                continue
            row = (await db.execute(
                select(PlatformDownloadTask.id, PlatformMediaAsset.id, PlatformMediaAsset.file_path)
                .join(PlatformMediaAsset, PlatformMediaAsset.task_id == PlatformDownloadTask.id)
                .where(
                    PlatformDownloadTask.platform == definition.id,
                    PlatformDownloadTask.source_type == source,
                    PlatformDownloadTask.status == "completed",
                )
                .order_by(PlatformDownloadTask.completed_at.desc().nullslast(), PlatformMediaAsset.id.desc())
                .limit(1)
            )).first()
            if not row:
                continue
            task_id, asset_id, file_path = row
            exists, size = await asyncio.to_thread(media_file_stat, file_path)
            result.setdefault(definition.id, {})[source] = {
                "healthy": exists and size > 0, "task_id": int(task_id),
                "asset_id": int(asset_id), "size_bytes": size,
                "checked_at": datetime.now(timezone.utc).isoformat(),
            }
    return result


@router.get("/platform-readiness")
async def platform_readiness(db: AsyncSession = Depends(get_async_db)):
    """返回本地就绪状态，以及数据库中可核验的真实成功任务证据。"""
    current = await asyncio.to_thread(settings.snapshot)
    credentials = {
        str(value): True
        for value in (await db.execute(select(PlatformCredential.platform))).scalars().all()
    }
    x_cookie = await db.scalar(select(SystemConfig.id).where(SystemConfig.key == X_COOKIE_CONFIG_KEY))
    douyin_account = await db.scalar(select(DouyinAccountProfile).order_by(DouyinAccountProfile.id).limit(1))
    module_status = {
        "gallery-dl": importlib.util.find_spec("gallery_dl") is not None,
        "yt-dlp": importlib.util.find_spec("yt_dlp") is not None,
    }
    ffmpeg = shutil.which("ffmpeg") is not None
    xhs_service = await asyncio.to_thread(_xhs_service_check)
    success_evidence = await _platform_success_evidence(db)
    artifact_evidence = await _latest_artifact_evidence(db)
    def instagram_status():
        from app.models.database import get_sync_db
        from app.services.instagram_runtime import readiness
        with get_sync_db() as session:
            value = readiness(session)
            session.commit()
            return value
    instagram = await asyncio.to_thread(instagram_status)
    items = []
    external_validation_required = False
    for definition in platform_registry.list():
        platform_id = definition.id
        if platform_id in {"douyin", "x"}:
            engine = "native" if platform_id == "douyin" else "gallery-dl"
        else:
            engine = str(getattr(current, f"{platform_id.upper()}_DOWNLOAD_ENGINE", "native"))
        engine_ready = True if engine == "native" else module_status.get(engine, False)
        if platform_id == "xhs":
            engine_ready = bool(xhs_service["ok"])
        cookie_file_key = f"{platform_id.upper()}_COOKIE_FILE"
        cookie_file = getattr(current, cookie_file_key, None)
        cookie_configured = bool(
            (platform_id == "douyin" and douyin_account and douyin_account.encrypted_cookie)
            or (platform_id == "x" and (x_cookie or getattr(current, "X_COOKIE", None)))
            or credentials.get(platform_id)
            or (cookie_file and Path(cookie_file).is_file())
        )
        root_value = getattr(current, f"{platform_id.upper()}_DOWNLOAD_DIR", current.DOWNLOAD_ROOT)
        root = await asyncio.to_thread(_root_check, str(root_value))
        blockers = []
        warnings = []
        if not engine_ready:
            blockers.append("下载引擎未就绪")
        if not root["exists"] or not root["writable"]:
            blockers.append("下载目录不可写")
        if platform_id == "bilibili" and not ffmpeg:
            warnings.append("FFmpeg 未安装，将使用可直接播放的单文件格式，最高画质可能受限")
        if not cookie_configured:
            warnings.append("未配置 Cookie，公开视频可能可用，受限内容无法验收")
        if platform_id == "instagram":
            cookie_configured = instagram["configured"]
            if not instagram["enabled"]:
                blockers.append("Instagram 采集尚未启用")
            if instagram["status"] != "ready":
                blockers.append("Instagram 会话尚未检测通过或已要求人工验证")
            if instagram["cooldown_until"] and instagram["cooldown_until"] > datetime.now(timezone.utc).replace(tzinfo=None):
                blockers.append("Instagram 正在保护性冷却")
            warnings = [message for message in warnings if "公开视频" not in message]
            warnings.append("各内容类型需以当前账号实际下载验收；限频不保证免于验证")
        capabilities = definition.to_dict()["capabilities"]
        supported_sources = [name for name, enabled in {
            "profile": capabilities["profile_download"],
            "work": capabilities["work_download"],
        }.items() if enabled]
        platform_evidence = success_evidence.get(platform_id, {})
        recorded_sources = sorted(
            set(platform_evidence.get("validated_sources") or []) & set(supported_sources)
        )
        artifact_validation = artifact_evidence.get(platform_id, {})
        validated_sources = sorted(
            source for source in recorded_sources
            if artifact_validation.get(source, {}).get("healthy") is True
        )
        broken_sources = sorted(set(recorded_sources) - set(validated_sources))
        if broken_sources:
            warnings.append(
                "最近成功记录的本地媒体已缺失或为空：" + "、".join(broken_sources)
            )
        missing_validation = [name for name in supported_sources if name not in validated_sources]
        external_tested = bool(recorded_sources)
        validation_complete = bool(supported_sources) and not missing_validation
        external_validation_required = external_validation_required or not validation_complete
        last_success_at = platform_evidence.get("last_success_at")
        items.append({
            "platform": platform_id,
            "name": definition.name,
            "status": "blocked" if blockers else ("degraded" if warnings else "ready"),
            "engine": engine,
            "engine_ready": engine_ready,
            "cookie_configured": cookie_configured,
            "ffmpeg_ready": ffmpeg,
            "download_root": root,
            "supported_sources": supported_sources,
            "blockers": blockers,
            "warnings": warnings,
            "external_tested": external_tested,
            "external_validation_complete": validation_complete,
            "validated_sources": validated_sources,
            "recorded_sources": recorded_sources,
            "missing_validation": missing_validation,
            "artifact_validation": artifact_validation,
            "last_external_success_at": last_success_at.isoformat() if last_success_at else None,
            "successful_task_count": int(platform_evidence.get("successful_task_count") or 0),
        })
    return {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "revision": runtime_revision(),
        "scope": "local_preflight_with_observed_success",
        "external_validation_required": external_validation_required,
        "items": items,
    }


VALID_TASK_STATUSES = {
    "pending", "downloading", "paused", "completed", "skipped", "failed", "cancelled",
}


# 状态汇总要对三张任务表做全表分组统计；总览每 30 秒会连发三个只差状态筛选的请求。
# 没有搜索词时把汇总短时间复用，任务操作后主动失效。
STATUS_SUMMARY_KEY = "tasks:status-summary:"
STATUS_SUMMARY_SECONDS = 10


def _read_status_summary(scope: str) -> dict[str, int] | None:
    try:
        raw = redis_client.redis_client.get(STATUS_SUMMARY_KEY + (scope or "all"))
        value = json.loads(raw) if raw else None
    except Exception:
        return None
    return {str(key): int(count) for key, count in value.items()} if isinstance(value, dict) else None


def _write_status_summary(scope: str, summary: dict[str, int]) -> None:
    try:
        redis_client.redis_client.set(
            STATUS_SUMMARY_KEY + (scope or "all"), json.dumps(summary), ex=STATUS_SUMMARY_SECONDS,
        )
    except Exception:
        logger.warning("任务状态汇总缓存写入失败，下次请求直接统计")


def invalidate_status_summary() -> None:
    try:
        keys = [STATUS_SUMMARY_KEY + "all", *(STATUS_SUMMARY_KEY + item.id for item in platform_registry.list())]
        redis_client.redis_client.delete(*keys)
    except Exception:
        logger.warning("任务状态汇总缓存失效失败，最多 %s 秒后自动过期", STATUS_SUMMARY_SECONDS)


def _merge_status_rows(target: dict[str, int], rows) -> None:
    for row in rows:
        key = str(row.status or "unknown")
        target[key] = target.get(key, 0) + int(row.task_count or 0)


def _serialize_douyin_task(task: DownloadTask) -> dict[str, Any]:
    work = task.work
    has_stats = any(getattr(work, name, None) is not None for name in (
        "play_count", "digg_count", "comment_count", "share_count",
    ))
    return {
        "key": f"douyin:{task.id}", "platform": "douyin", "id": task.id,
        "source_type": "work", "source_label": work.title or work.aweme_id,
        "author_name": work.author.nickname if work.author else None,
        "published_at": work.published_at,
        "media_type": douyin_media_type(work.work_type, task.file_path, task.file_name),
        "cover_url": work.cover_url, "status": task.status, "phase": None,
        "progress_percent": task.progress_percent,
        "file_count": 1 if task.status == "completed" and task.file_path else 0,
        "error_message": task.error_message, "error_code": None,
        "preview_count": 1 if task.status == "completed" and task.file_path else 0,
        "preview_endpoint": f"/tasks/{task.id}/preview",
        "thumbnail_endpoint": f"/operations/media/douyin/{task.id}/thumbnail" if task.status == "completed" and task.file_path else None,
        "has_stats": has_stats,
        "stats_endpoint": f"/operations/tasks/douyin/{task.id}/stats" if has_stats else None,
        "retry_endpoint": f"/tasks/{task.id}/retry",
        "cancel_endpoint": f"/tasks/{task.id}/cancel",
        "created_at": task.created_at, "started_at": task.started_at,
        "completed_at": task.completed_at,
    }


def _first_media_asset(task: Any) -> Any | None:
    assets = list(getattr(task, "media_assets", None) or [])
    return min(assets, key=lambda item: int(item.id or 0)) if assets else None


def _serialize_x_task(task: XDownloadTask, media_summary=None) -> dict[str, Any]:
    asset, media_count = media_summary if media_summary is not None else (_first_media_asset(task), len(task.media_assets))
    has_stats = bool(asset and any(getattr(asset, name, None) is not None for name in (
        "view_count", "like_count", "comment_count", "share_count",
    )))
    return {
        "key": f"x:{task.id}", "platform": "x", "id": task.id,
        "source_type": "work" if "/status/" in task.profile_url else "profile",
        "source_label": asset.title if asset and asset.title else f"@{task.username}",
        "author_name": (
            asset.author_name if asset and asset.author_name
            else task.x_author.display_name if task.x_author else task.username
        ),
        "published_at": asset.published_at if asset else None,
        "media_type": asset.media_type if asset else None,
        "cover_url": asset.cover_url if asset else None,
        "status": task.status, "phase": task.phase,
        "progress_percent": task.progress_percent, "file_count": task.file_count,
        "error_message": task.error_message, "error_code": task.error_code,
        "preview_count": media_count, "media_endpoint": f"/x/tasks/{task.id}/media",
        "thumbnail_endpoint": f"/operations/media/x/{asset.id}/thumbnail" if asset else None,
        "has_stats": has_stats,
        "stats_endpoint": f"/operations/tasks/x/{task.id}/stats" if has_stats else None,
        "retry_endpoint": f"/x/tasks/{task.id}/retry",
        "cancel_endpoint": f"/x/tasks/{task.id}/cancel",
        "created_at": task.created_at, "started_at": task.started_at,
        "completed_at": task.completed_at,
    }


def _serialize_platform_task(task: PlatformDownloadTask, media_summary=None) -> dict[str, Any]:
    asset, media_count = media_summary if media_summary is not None else (_first_media_asset(task), len(task.media_assets))
    has_stats = bool(asset and any(getattr(asset, name, None) is not None for name in (
        "view_count", "like_count", "comment_count", "share_count",
    )))
    return {
        "key": f"{task.platform}:{task.id}", "platform": task.platform, "id": task.id,
        "source_type": task.source_type,
        "source_label": asset.title if asset and asset.title else task.source_key,
        "author_name": asset.author_name if asset else None,
        "published_at": asset.published_at if asset else None,
        "media_type": asset.media_type if asset else None,
        "cover_url": asset.cover_url if asset else None,
        "status": task.status, "phase": task.phase,
        "progress_percent": task.progress_percent, "file_count": task.file_count,
        "error_message": task.error_message, "error_code": task.error_code,
        "preview_count": media_count,
        "thumbnail_endpoint": f"/operations/media/{task.platform}/{asset.id}/thumbnail" if asset else None,
        "has_stats": has_stats,
        "stats_endpoint": (
            f"/operations/tasks/{task.platform}/{task.id}/stats" if has_stats else None
        ),
        "media_endpoint": f"/platform-downloads/{task.platform}/tasks/{task.id}/media",
        "retry_endpoint": f"/platform-downloads/{task.platform}/tasks/{task.id}/retry",
        "cancel_endpoint": f"/platform-downloads/{task.platform}/tasks/{task.id}/cancel",
        "created_at": task.created_at, "started_at": task.started_at,
        "completed_at": task.completed_at,
    }


async def _media_summaries(db: AsyncSession, model, task_ids: list[int]) -> dict[int, tuple]:
    """One asset per task, independent of the number of files in a profile download."""
    if not task_ids:
        return {}
    groups = select(
        model.task_id, func.min(model.id).label("first_id"), func.count(model.id).label("media_count"),
    ).where(model.task_id.in_(task_ids)).group_by(model.task_id).subquery()
    rows = await db.execute(
        select(model, groups.c.media_count).join(groups, model.id == groups.c.first_id)
    )
    return {asset.task_id: (asset, count) for asset, count in rows}


def _snapshot_values(snapshot: Any, *, douyin: bool = False) -> dict[str, Any]:
    return {
        "id": snapshot.id,
        "view_count": getattr(snapshot, "play_count" if douyin else "view_count", None),
        "like_count": getattr(snapshot, "digg_count" if douyin else "like_count", None),
        "comment_count": snapshot.comment_count,
        "share_count": snapshot.share_count,
        "observed_at": snapshot.observed_at,
        "source": snapshot.source,
    }


@router.get("/tasks/{platform}/{task_id}/stats")
async def unified_task_stats(
    platform: str,
    task_id: int,
    limit: int = Query(200, ge=1, le=1000),
    db: AsyncSession = Depends(get_async_db),
):
    """返回统一字段的互动趋势；无历史快照时仍返回当前采集值。"""
    platform_id = str(platform or "").lower()
    snapshots: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    label = ""
    if platform_id == "douyin":
        task = (await db.execute(
            select(DownloadTask).options(joinedload(DownloadTask.work).load_only(
                Work.title, Work.aweme_id, Work.play_count, Work.digg_count, Work.comment_count,
                Work.share_count, Work.metadata_refreshed_at, Work.discovered_at,
            ))
            .where(DownloadTask.id == task_id)
        )).scalar_one_or_none()
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        work = task.work
        label = work.title or work.aweme_id
        rows = (await db.execute(
            select(WorkStatsSnapshot)
            .where(WorkStatsSnapshot.work_id == work.id)
            .order_by(WorkStatsSnapshot.observed_at.desc(), WorkStatsSnapshot.id.desc())
            .limit(limit)
        )).scalars().all()
        snapshots = [_snapshot_values(item, douyin=True) for item in reversed(rows)]
        current = {
            "view_count": work.play_count, "like_count": work.digg_count,
            "comment_count": work.comment_count, "share_count": work.share_count,
            "observed_at": work.metadata_refreshed_at or work.discovered_at,
            "source": "current",
        }
    elif platform_id == "x":
        task = (await db.execute(
            select(XDownloadTask).options(defer(XDownloadTask.output_log))
            .where(XDownloadTask.id == task_id)
        )).scalar_one_or_none()
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        asset = await db.scalar(select(XMediaAsset).where(
            XMediaAsset.task_id == task.id,
        ).order_by(XMediaAsset.id).limit(1))
        label = asset.title if asset and asset.title else f"@{task.username}"
        if asset:
            rows = (await db.execute(
                select(MediaStatsSnapshot)
                .where(
                    MediaStatsSnapshot.platform == "x",
                    MediaStatsSnapshot.asset_kind == "x_media",
                    MediaStatsSnapshot.asset_id == asset.id,
                )
                .order_by(MediaStatsSnapshot.observed_at.desc(), MediaStatsSnapshot.id.desc())
                .limit(limit)
            )).scalars().all()
            snapshots = [_snapshot_values(item) for item in reversed(rows)]
            current = {
                name: getattr(asset, name) for name in (
                    "view_count", "like_count", "comment_count", "share_count",
                )
            } | {"observed_at": asset.created_at, "source": "current"}
    else:
        try:
            platform_registry.get(platform_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="平台不存在") from exc
        task = (await db.execute(
            select(PlatformDownloadTask).options(defer(PlatformDownloadTask.output_log),
                                                 defer(PlatformDownloadTask.instagram_options))
            .where(
                PlatformDownloadTask.id == task_id,
                PlatformDownloadTask.platform == platform_id,
            )
        )).scalar_one_or_none()
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        asset = await db.scalar(select(PlatformMediaAsset).where(
            PlatformMediaAsset.task_id == task.id,
        ).order_by(PlatformMediaAsset.id).limit(1))
        label = asset.title if asset and asset.title else task.source_key
        if asset:
            rows = (await db.execute(
                select(MediaStatsSnapshot)
                .where(
                    MediaStatsSnapshot.platform == platform_id,
                    MediaStatsSnapshot.asset_kind == "platform_media",
                    MediaStatsSnapshot.asset_id == asset.id,
                )
                .order_by(MediaStatsSnapshot.observed_at.desc(), MediaStatsSnapshot.id.desc())
                .limit(limit)
            )).scalars().all()
            snapshots = [_snapshot_values(item) for item in reversed(rows)]
            current = {
                name: getattr(asset, name) for name in (
                    "view_count", "like_count", "comment_count", "share_count",
                )
            } | {"observed_at": asset.created_at, "source": "current"}
    if current and any(current.get(name) is not None for name in (
        "view_count", "like_count", "comment_count", "share_count",
    )):
        comparable = {name: current.get(name) for name in (
            "view_count", "like_count", "comment_count", "share_count",
        )}
        if not snapshots or any(snapshots[-1].get(name) != value for name, value in comparable.items()):
            snapshots.append({"id": None, **current})
    return {"platform": platform_id, "task_id": task_id, "label": label, "snapshots": snapshots}


@router.get("/tasks")
async def unified_tasks(
    platform: str | None = Query(None, max_length=32),
    status: str | None = Query(None, max_length=32),
    q: str | None = Query(None, max_length=255),
    task_key: str | None = Query(None, max_length=80),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    sort_by: Literal["created_desc", "created_asc"] = Query("created_desc"),
    db: AsyncSession = Depends(get_async_db),
):
    """跨三套任务表统一检索、汇总，并通过数据库联合分页限制内存占用。"""
    wanted = str(platform or "").strip().lower()
    search = str(q or "").strip()
    located_id = None
    if task_key:
        from app.services.unified_task_operations import parse_task_key
        try:
            located_platform, located_id = parse_task_key(task_key)
        except TaskOperationError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        if wanted and wanted != located_platform:
            raise HTTPException(status_code=400, detail="任务标识与平台筛选不一致")
        wanted = located_platform
    if status and status not in VALID_TASK_STATUSES:
        raise HTTPException(status_code=400, detail="不支持的任务状态")
    known_platforms = {item.id for item in platform_registry.list()}
    if wanted and wanted not in known_platforms:
        raise HTTPException(status_code=404, detail="平台不存在")

    key_statements = []
    summary_statements = []
    cacheable = not search and not located_id
    cached_summary = await asyncio.to_thread(_read_status_summary, wanted) if cacheable else None
    status_summary: dict[str, int] = dict(cached_summary or {})
    count_statuses = cached_summary is None

    if wanted in {"", "douyin"}:
        base_conditions = []
        if located_id:
            base_conditions.append(DownloadTask.id == located_id)
        if search:
            base_conditions.append(or_(
                Work.title.contains(search, autoescape=True),
                Work.aweme_id.contains(search, autoescape=True),
                Author.nickname.contains(search, autoescape=True),
                DownloadTask.file_name.contains(search, autoescape=True),
            ))
        # 只有搜索才需要作品和作者；不搜索时不联表，状态索引可以直接使用。
        if count_statuses:
            summary_statement = select(DownloadTask.status, func.count(DownloadTask.id).label("task_count"))
            if search:
                summary_statement = summary_statement.join(DownloadTask.work).join(Work.author)
            summary_statements.append(
                summary_statement.where(*base_conditions).group_by(DownloadTask.status)
            )
        conditions = [*base_conditions]
        if status:
            conditions.append(DownloadTask.status == status)
        key_statement = select(
            literal("douyin").label("platform"), DownloadTask.id.label("task_id"),
            DownloadTask.created_at.label("created_at"),
        )
        if search:
            key_statement = key_statement.join(DownloadTask.work).join(Work.author)
        key_statements.append(key_statement.where(*conditions))

    if wanted in {"", "x"}:
        base_conditions = []
        if located_id:
            base_conditions.append(XDownloadTask.id == located_id)
        if search:
            base_conditions.append(or_(
                XDownloadTask.username.contains(search, autoescape=True),
                XDownloadTask.profile_url.contains(search, autoescape=True),
                XDownloadTask.media_assets.any(or_(
                    XMediaAsset.title.contains(search, autoescape=True),
                    XMediaAsset.author_name.contains(search, autoescape=True),
                    XMediaAsset.filename.contains(search, autoescape=True),
                )),
            ))
        if count_statuses:
            summary_statements.append(
                select(XDownloadTask.status, func.count(XDownloadTask.id).label("task_count"))
                .where(*base_conditions).group_by(XDownloadTask.status)
            )
        conditions = [*base_conditions]
        if status:
            conditions.append(XDownloadTask.status == status)
        key_statements.append(
            select(
                literal("x").label("platform"), XDownloadTask.id.label("task_id"),
                XDownloadTask.created_at.label("created_at"),
            ).where(*conditions)
        )

    platform_ids = known_platforms - {"douyin", "x"}
    generic_ids = platform_ids if not wanted else ({wanted} if wanted in platform_ids else set())
    if generic_ids:
        base_conditions = [visible_platform_tasks(wanted)]
        if located_id:
            base_conditions.append(PlatformDownloadTask.id == located_id)
        if search:
            base_conditions.append(or_(
                PlatformDownloadTask.source_key.contains(search, autoescape=True),
                PlatformDownloadTask.source_url.contains(search, autoescape=True),
                PlatformDownloadTask.media_assets.any(or_(
                    PlatformMediaAsset.title.contains(search, autoescape=True),
                    PlatformMediaAsset.author_name.contains(search, autoescape=True),
                    PlatformMediaAsset.filename.contains(search, autoescape=True),
                )),
            ))
        if count_statuses:
            summary_statements.append(
                select(PlatformDownloadTask.status, func.count(PlatformDownloadTask.id).label("task_count"))
                .where(*base_conditions).group_by(PlatformDownloadTask.status)
            )
        conditions = [*base_conditions]
        if status:
            conditions.append(PlatformDownloadTask.status == status)
        key_statements.append(
            select(
                PlatformDownloadTask.platform.label("platform"),
                PlatformDownloadTask.id.label("task_id"),
                PlatformDownloadTask.created_at.label("created_at"),
            ).where(*conditions)
        )

    if summary_statements:
        _merge_status_rows(status_summary, await db.execute(union_all(*summary_statements)))
    if cacheable and count_statuses:
        await asyncio.to_thread(_write_status_summary, wanted, status_summary)
    totals = status_summary.get(status, 0) if status else sum(status_summary.values())

    combined_statement = key_statements[0] if len(key_statements) == 1 else union_all(*key_statements)
    combined = combined_statement.subquery()
    page_rows = (await db.execute(
        select(combined.c.platform, combined.c.task_id, combined.c.created_at)
        .order_by(
            (combined.c.created_at.asc() if sort_by == "created_asc" else combined.c.created_at.desc()).nullslast(),
            combined.c.platform, combined.c.task_id.desc(),
        )
        .offset((page - 1) * page_size).limit(page_size)
    )).all()
    ordered_keys = [(str(row.platform), int(row.task_id)) for row in page_rows]
    ids_by_platform: dict[str, list[int]] = {}
    for item_platform, task_id in ordered_keys:
        ids_by_platform.setdefault(item_platform, []).append(task_id)

    serialized: dict[tuple[str, int], dict[str, Any]] = {}
    if ids_by_platform.get("douyin"):
        rows = (await db.execute(
            select(DownloadTask).join(DownloadTask.work).join(Work.author)
            .options(
                defer(DownloadTask.archive_rule_snapshot),
                contains_eager(DownloadTask.work).load_only(
                    Work.title, Work.aweme_id, Work.published_at, Work.work_type, Work.cover_url,
                    Work.play_count, Work.digg_count, Work.comment_count, Work.share_count,
                ).contains_eager(Work.author).load_only(Author.nickname),
            )
            .where(DownloadTask.id.in_(ids_by_platform["douyin"]))
        )).scalars().all()
        serialized.update({("douyin", task.id): _serialize_douyin_task(task) for task in rows})
    if ids_by_platform.get("x"):
        rows = (await db.execute(
            select(XDownloadTask)
            .options(defer(XDownloadTask.output_log),
                     joinedload(XDownloadTask.x_author).load_only(XAuthor.display_name))
            .where(XDownloadTask.id.in_(ids_by_platform["x"]))
        )).scalars().all()
        summaries = await _media_summaries(db, XMediaAsset, ids_by_platform["x"])
        serialized.update({("x", task.id): _serialize_x_task(task, summaries.get(task.id, (None, 0))) for task in rows})
    generic_task_ids = [
        task_id for item_platform, task_id in ordered_keys if item_platform not in {"douyin", "x"}
    ]
    if generic_task_ids:
        rows = (await db.execute(
            select(PlatformDownloadTask).options(defer(PlatformDownloadTask.output_log),
                                                 defer(PlatformDownloadTask.instagram_options))
            .where(PlatformDownloadTask.id.in_(generic_task_ids))
        )).scalars().all()
        summaries = await _media_summaries(db, PlatformMediaAsset, generic_task_ids)
        serialized.update({(task.platform, task.id): _serialize_platform_task(task, summaries.get(task.id, (None, 0))) for task in rows})

    items = [serialized[key] for key in ordered_keys if key in serialized]
    return {
        "items": items, "total": totals, "page": page,
        "page_size": page_size, "pages": max(1, (totals + page_size - 1) // page_size),
        "status_summary": status_summary,
    }


@router.get("/tasks/retry-all-failed/preview")
async def preview_retry_all_failed(
    platform: Literal["", "douyin", "x", "tiktok", "weibo", "bilibili", "xhs", "instagram"] = "",
    db: AsyncSession = Depends(get_async_db),
):
    return {"platform": platform, "total": await failed_task_count(db, platform)}


@router.get("/tasks/retry-all-failed")
async def retry_all_failed_status():
    return await asyncio.to_thread(get_job)


@router.post("/tasks/retry-all-failed", response_model=MessageResponse)
async def submit_retry_all_failed(
    request: RetryAllFailedRequest,
    db: AsyncSession = Depends(get_async_db),
):
    return await _submit_failed_task_operation(db, request.platform, "retry")


async def _submit_failed_task_operation(db: AsyncSession, platform: str, action: str):
    label = "删除" if action == "delete" else "重试"
    worker = delete_all_failed_task if action == "delete" else retry_all_failed_task
    if not await failed_task_count(db, platform):
        return MessageResponse(success=True, message="该平台范围没有失败任务", data={"status": "idle", "total": 0})
    try:
        state, created = await create_job(db, platform, action=action)
        if created:
            try:
                await asyncio.to_thread(worker.delay, state["job_id"])
            except Exception as exc:
                state.update(status="interrupted", error=f"队列暂不可用，未启动全部{label}；任务尚未修改。")
                await asyncio.to_thread(save_job, state)
                await asyncio.to_thread(release_lock, state["job_id"])
                raise HTTPException(503, state["error"]) from exc
        return MessageResponse(success=True,
            message=f"已提交 {state['total']} 个失败任务的后台{label}" if created else f"已有全部{label}作业，正在显示其进度",
            data=state)
    except TaskOperationError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@router.get("/tasks/delete-all-failed/preview")
async def preview_delete_all_failed(
    platform: Literal["", "douyin", "x", "tiktok", "weibo", "bilibili", "xhs", "instagram"] = "",
    db: AsyncSession = Depends(get_async_db),
):
    return {"platform": platform, "total": await failed_task_count(db, platform)}


@router.get("/tasks/delete-all-failed")
async def delete_all_failed_status():
    return await asyncio.to_thread(get_job, action="delete")


@router.post("/tasks/delete-all-failed", response_model=MessageResponse)
async def submit_delete_all_failed(
    request: RetryAllFailedRequest,
    db: AsyncSession = Depends(get_async_db),
):
    return await _submit_failed_task_operation(db, request.platform, "delete")


@router.post("/tasks/actions", response_model=MessageResponse)
async def unified_task_actions(
    request: UnifiedTaskActionRequest,
    db: AsyncSession = Depends(get_async_db),
):
    """对显式选中的跨平台任务执行操作，并逐项返回结果。"""
    task_keys = list(dict.fromkeys(request.task_keys))
    succeeded: list[str] = []
    failed: list[dict[str, Any]] = []
    files = {"removed": 0, "kept": 0}
    for task_key in task_keys:
        try:
            result = await operate_task(db, task_key, request.action, delete_files=request.delete_files)
            for key in files:
                files[key] += int((result or {}).get(key) or 0)
            succeeded.append(task_key)
        except TaskOperationError as exc:
            failed.append({"task_key": task_key, "message": str(exc), "status_code": exc.status_code})
    action_label = {"retry": "重试", "cancel": "取消", "pause": "暂停",
                    "resume": "恢复", "refresh_retry": "刷新重试", "delete": "删除"}[request.action]
    if succeeded:
        await asyncio.to_thread(invalidate_status_summary)
    message = f"已{action_label} {len(succeeded)} 个任务"
    if request.action == "delete" and (summary := deletion_summary(files)):
        message += f"，{summary}"
    if failed:
        message += f"，{len(failed)} 个未处理"
    try:
        await asyncio.to_thread(
            redis_client.append_activity_log,
            "warning" if failed else "info",
            "unified-tasks",
            message,
            ", ".join(succeeded[:20]) or "无成功任务",
        )
    except Exception as exc:
        logger.warning("统一任务操作已完成，但活动日志写入失败: %s", exc)
    return MessageResponse(
        success=bool(succeeded), message=message,
        data={"succeeded": succeeded, "failed": failed, "files": files},
    )


@router.get("/storage-audit")
async def storage_audit_status():
    """Return persisted audit progress/result without starting another scan."""
    state = await asyncio.to_thread(redis_client.get_storage_audit_state)
    if state.get("status") in {"queued", "running"}:
        try:
            updated_at = datetime.fromisoformat(str(state.get("updated_at") or ""))
            if updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=timezone.utc)
            stale_seconds = (datetime.now(timezone.utc) - updated_at).total_seconds()
        except (TypeError, ValueError):
            stale_seconds = 0
        if stale_seconds > 2100:
            state.update({
                "status": "failed",
                "phase": "failed",
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "error": "巡检超过 35 分钟且无进度更新，后台任务可能已中断；可以重新扫描。",
            })
            await asyncio.to_thread(redis_client.set_storage_audit_state, state)
            if state.get("job_id"):
                await asyncio.to_thread(redis_client.release_storage_audit_lock, state["job_id"])
    state["last_repair"] = await asyncio.to_thread(redis_client.get_storage_repair_state)
    repair_all = await asyncio.to_thread(redis_client.get_storage_repair_all_state)
    if repair_all.get("status") in {"queued", "running"}:
        try:
            repair_updated_at = datetime.fromisoformat(str(repair_all.get("updated_at") or ""))
            if repair_updated_at.tzinfo is None:
                repair_updated_at = repair_updated_at.replace(tzinfo=timezone.utc)
            repair_stale = (datetime.now(timezone.utc) - repair_updated_at).total_seconds() > 7500
        except (TypeError, ValueError):
            repair_stale = False
        if repair_stale:
            repair_all.update({
                "status": "failed",
                "phase": "failed",
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "error": "存储全部维护超过任务硬时限且无进度更新，可以重新提交。",
            })
            await asyncio.to_thread(redis_client.set_storage_repair_all_state, repair_all)
            if repair_all.get("job_id"):
                await asyncio.to_thread(
                    redis_client.release_storage_repair_all_lock, repair_all["job_id"],
                )
    state["repair_all"] = repair_all
    return state


@router.post("/storage-audit")
async def start_storage_audit(
    max_records: int = Query(200_000, ge=100, le=200_000),
    max_files: int = Query(50_000, ge=100, le=200_000),
):
    """Queue one bounded read-only scan; duplicate clicks reuse the active job."""
    repair_all = await asyncio.to_thread(redis_client.get_storage_repair_all_state)
    if repair_all.get("status") in {"queued", "running"}:
        raise HTTPException(status_code=409, detail="存储全部维护正在后台执行，请等待完成")
    current = await asyncio.to_thread(redis_client.get_storage_audit_state)
    if current.get("status") in {"queued", "running"}:
        try:
            updated_at = datetime.fromisoformat(str(current.get("updated_at") or ""))
            if updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=timezone.utc)
            stale = (datetime.now(timezone.utc) - updated_at).total_seconds() > 2100
        except (TypeError, ValueError):
            stale = False
        if not stale:
            return current
        if current.get("job_id"):
            await asyncio.to_thread(redis_client.release_storage_audit_lock, current["job_id"])

    job_id = uuid4().hex
    acquired = await asyncio.to_thread(redis_client.acquire_storage_audit_lock, job_id)
    if not acquired:
        state = await asyncio.to_thread(redis_client.get_storage_audit_state)
        if state.get("status") in {"queued", "running"}:
            return state
        raise HTTPException(status_code=409, detail="已有存储巡检正在启动，请稍后刷新")

    now = datetime.now(timezone.utc).isoformat()
    state = {
        "job_id": job_id,
        "status": "queued",
        "phase": "queued",
        "started_at": now,
        "updated_at": now,
        "progress": {"scanned_records": 0, "scanned_files": 0},
        "result": None,
        "error": None,
    }
    await asyncio.to_thread(redis_client.set_storage_audit_state, state)
    try:
        await asyncio.to_thread(
            run_storage_audit_task.apply_async,
            args=(job_id, max_records, max_files),
            task_id=job_id,
        )
        await asyncio.to_thread(
            redis_client.append_activity_log,
            "info", "storage-audit", "存储巡检已进入后台队列",
            f"上限：记录={max_records}，文件={max_files}",
            event_code="storage_audit_queued",
            correlation_id=job_id,
        )
        return state
    except Exception as exc:
        await asyncio.to_thread(redis_client.release_storage_audit_lock, job_id)
        state.update({
            "status": "failed",
            "phase": "failed",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "error": f"后台任务提交失败：{type(exc).__name__}: {str(exc)[:500]}",
        })
        await asyncio.to_thread(redis_client.set_storage_audit_state, state)
        raise HTTPException(status_code=503, detail=state["error"]) from exc


@router.post("/storage-repair-all")
async def storage_repair_all(
    max_records: int = Query(200_000, ge=100, le=200_000),
    max_files: int = Query(50_000, ge=100, le=200_000),
):
    """Queue one full maintenance pass; every item is revalidated in 200-item batches."""
    current = await asyncio.to_thread(redis_client.get_storage_repair_all_state)
    if current.get("status") in {"queued", "running"}:
        return current
    audit = await asyncio.to_thread(redis_client.get_storage_audit_state)
    if audit.get("status") in {"queued", "running"}:
        raise HTTPException(status_code=409, detail="存储巡检正在执行，请等待完成后再处理全部")

    job_id = uuid4().hex
    acquired = await asyncio.to_thread(redis_client.acquire_storage_repair_all_lock, job_id)
    if not acquired:
        state = await asyncio.to_thread(redis_client.get_storage_repair_all_state)
        if state.get("status") in {"queued", "running"}:
            return state
        raise HTTPException(status_code=409, detail="存储全部维护正在启动，请稍后刷新")

    now = datetime.now(timezone.utc).isoformat()
    state = {
        "job_id": job_id,
        "status": "queued",
        "phase": "queued",
        "started_at": now,
        "updated_at": now,
        "progress": {"scanned_records": 0, "scanned_files": 0},
        "result": None,
        "error": None,
    }
    await asyncio.to_thread(redis_client.set_storage_repair_all_state, state)
    try:
        await asyncio.to_thread(
            run_storage_repair_all_task.apply_async,
            args=(job_id, max_records, max_files),
            task_id=job_id,
        )
        await asyncio.to_thread(
            redis_client.append_activity_log,
            "warning", "storage-maintenance", "存储全部维护已进入后台队列",
            f"扫描上限：记录={max_records}，文件={max_files}；每批重新校验并处理 200 项",
            event_code="storage_repair_all_queued",
            correlation_id=job_id,
        )
        return state
    except Exception as exc:
        await asyncio.to_thread(redis_client.release_storage_repair_all_lock, job_id)
        state.update({
            "status": "failed",
            "phase": "failed",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "error": f"后台任务提交失败：{type(exc).__name__}: {str(exc)[:500]}",
        })
        await asyncio.to_thread(redis_client.set_storage_repair_all_state, state)
        raise HTTPException(status_code=503, detail=state["error"]) from exc


@router.get("/storage-journals")
async def list_storage_journals():
    root = Path(settings.DOWNLOAD_ROOT).expanduser().resolve()
    return {"items": await asyncio.to_thread(storage_journals, root)}


class StorageRestoreRequest(BaseModel):
    journal_id: str = Field(..., min_length=1, max_length=40)
    dry_run: bool = True


@router.post("/storage-restore")
async def storage_restore(request: StorageRestoreRequest, db: AsyncSession = Depends(get_async_db)):
    root = Path(settings.DOWNLOAD_ROOT).expanduser().resolve()
    try:
        return await restore_quarantined(db, root, request.journal_id, dry_run=request.dry_run)
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/storage-repair")
async def storage_repair(
    request: StorageRepairRequest,
    db: AsyncSession = Depends(get_async_db),
):
    """先预演、再回填旧路径或执行可恢复隔离。"""
    repair_all = await asyncio.to_thread(redis_client.get_storage_repair_all_state)
    if repair_all.get("status") in {"queued", "running"}:
        raise HTTPException(status_code=409, detail="存储全部维护正在后台执行，请等待完成")
    current = await asyncio.to_thread(settings.snapshot)
    root = Path(current.DOWNLOAD_ROOT).expanduser().resolve(strict=False)
    if not root.is_dir():
        raise HTTPException(status_code=409, detail="下载根目录不存在，不能执行存储维护")
    targets = [item.model_dump() for item in request.targets]
    if request.dry_run:
        plan = await build_storage_repair_plan(db, root, targets)
        return {
            "dry_run": True,
            "planned": len(plan),
            "eligible": sum(1 for item in plan if item["eligible"]),
            "items": plan,
            "note": "预演没有修改任何文件或记录；确认后才会回填旧路径或执行可恢复隔离。",
        }
    result = await apply_storage_repair_plan(db, root, targets)
    repair_state = {
        "applied_at": datetime.now(timezone.utc).isoformat(),
        "planned": result["planned"],
        "applied": result["applied"],
        "relinked": len(result["relinked"]),
        "moved": len(result["moved"]),
        "marked_tasks": len(result["marked_tasks"]),
        "errors": len(result["apply_errors"]),
        "status": "partial" if result["apply_errors"] else "completed",
        "failure_details": result["apply_errors"],
        "quarantine_root": result.get("quarantine_root"),
        "items": result.get("items", []),
    }
    try:
        await asyncio.to_thread(redis_client.set_storage_repair_state, repair_state)
    except Exception as exc:
        logger.warning("存储维护已完成，但最近处理摘要写入失败: %s", exc)
    try:
        await asyncio.to_thread(
            redis_client.append_activity_log,
            "warning", "storage-maintenance",
            f"存储维护已处理 {result['applied']} 项",
            f"回填路径：{len(result['relinked'])}；隔离目录：{result['quarantine_root'] or '无'}；标记任务：{len(result['marked_tasks'])}",
        )
    except Exception as exc:
        logger.warning("存储维护已完成，但活动日志写入失败: %s", exc)
    return {
        "dry_run": False,
        **result,
        "repair_state": repair_state,
        "message": "部分完成，请查看失败项" if result["apply_errors"] else "处理完成；文件未删除，隔离项可按清单恢复",
    }


@router.get("/tasks/{platform}/{task_id}")
async def unified_task_detail(platform: str, task_id: int, db: AsyncSession = Depends(get_async_db)):
    """Read one task without applying list filters or loading its logs/media."""
    if platform == "douyin":
        from app.api.tasks import _serialize_download_task
        task = (await db.execute(select(DownloadTask).options(
            defer(DownloadTask.archive_rule_snapshot),
            joinedload(DownloadTask.work).options(
                defer(Work._image_urls), defer(Work._live_photo_urls), defer(Work.video_url),
                joinedload(Work.author).load_only(Author.nickname, Author.share_url),
            ),
        ).where(DownloadTask.id == task_id))).scalar_one_or_none()
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        payload = _serialize_douyin_task(task)
        native = await asyncio.to_thread(_serialize_download_task, task, include_remote_preview=False)
        if hasattr(native, "model_dump"):
            native = native.model_dump()
        payload.update(
            file_name=task.file_name, work_id=task.work_id,
            author_id=task.work.author_id if task.work else None,
            source_url=task.work.author.share_url if task.work and task.work.author else None,
            transfer={key: native.get(key) for key in ("total_bytes", "downloaded_bytes", "download_speed", "retry_count")},
            error_code=native.get("error_code"), error_action=native.get("error_action"),
        )
    elif platform == "x":
        task = (await db.execute(select(XDownloadTask).options(
            defer(XDownloadTask.output_log), joinedload(XDownloadTask.x_author).load_only(XAuthor.display_name),
        ).where(XDownloadTask.id == task_id))).scalar_one_or_none()
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        summary = (await _media_summaries(db, XMediaAsset, [task.id])).get(task.id, (None, 0))
        payload = _serialize_x_task(task, summary)
        payload.update(source_url=task.profile_url, log_endpoint=f"/x/tasks/{task.id}/log")
    else:
        try:
            platform_registry.get(platform)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="平台不存在") from exc
        task = (await db.execute(select(PlatformDownloadTask)
            .options(defer(PlatformDownloadTask.output_log), defer(PlatformDownloadTask.instagram_options))
            .where(PlatformDownloadTask.id == task_id, PlatformDownloadTask.platform == platform))).scalar_one_or_none()
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        summary = (await _media_summaries(db, PlatformMediaAsset, [task.id])).get(task.id, (None, 0))
        payload = _serialize_platform_task(task, summary)
        payload.update(source_url=task.source_url, engine_name=task.engine_name,
                       log_endpoint=f"/platform-downloads/{platform}/tasks/{task.id}/log")
    return payload
