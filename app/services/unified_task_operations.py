"""跨平台任务操作服务，供各平台接口与统一任务入口共同使用。"""

from __future__ import annotations

import asyncio
from datetime import datetime

from sqlalchemy import select, delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import redis_client
from app.models.models import (
    Author, Work, DownloadHistory, DownloadTask, PlatformDownloadTask, XDownloadTask,
)
from app.services.platform_registry import platform_registry
from app.services.platform_task_service import prepare_platform_task_for_retry
from app.services.x_task_service import cancel_x_task, prepare_x_task_for_retry
from app.tasks.download_tasks import download_single_file
from app.tasks.platform_download_tasks import download_platform_profile
from app.tasks.x_download_tasks import download_x_profile
from app.services.download_lifecycle import prepare_download_retry
from app.services.download_state_lock import lock_task_graph


ACTIVE_STATUSES = {"pending", "downloading", "paused"}
RETRYABLE_STATUSES = {"failed", "cancelled"}
_LOOKUP_PROCESS = object()


class TaskOperationError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def parse_task_key(task_key: str) -> tuple[str, int]:
    platform, separator, raw_id = str(task_key or "").strip().lower().partition(":")
    if not separator or not platform or not raw_id.isdigit() or int(raw_id) <= 0:
        raise TaskOperationError(f"任务标识无效：{task_key}")
    try:
        platform_registry.get(platform)
    except KeyError as exc:
        raise TaskOperationError(str(exc), 404) from exc
    return platform, int(raw_id)


async def _stop_external_process(platform: str, task_id: int, identity=_LOOKUP_PROCESS) -> None:
    """提交取消后再等待进程退出，避免持有任务锁阻塞旧 Worker 的退出检查。"""
    from app.services.child_process import DownloadProcessError, retire_download_identity, terminate_download_identity
    if identity is _LOOKUP_PROCESS:
        identity = await asyncio.to_thread(redis_client.get_external_processes, platform, task_id)
    if not identity:
        # 旧纯 PID 记录不提供创建身份，不能据此发送信号。
        return
    try:
        for record in identity if isinstance(identity, list) else [identity]:
            await asyncio.to_thread(terminate_download_identity, record, record.get("token"))
            await asyncio.to_thread(retire_download_identity, record)
            await asyncio.to_thread(redis_client.clear_external_process, platform, task_id, record)
    except (DownloadProcessError, OSError) as exc:
        raise TaskOperationError("下载执行权已撤销，但进程尚未安全结束，请稍后重试", 409) from exc


async def _load_for_update(db: AsyncSession, model, task_id: int, *conditions):
    if model is DownloadTask:
        task = await lock_task_graph(db, task_id)
        if task is None:
            raise TaskOperationError("任务不存在", 404)
        return task
    task = (await db.execute(
        select(model).where(model.id == task_id, *conditions).with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if not task:
        raise TaskOperationError("任务不存在", 404)
    return task


async def _dispatch_or_fail(db: AsyncSession, task, dispatcher, message: str) -> None:
    try:
        await asyncio.to_thread(dispatcher.delay, task.id)
    except Exception as exc:
        # 提交 pending 后再投递；队列失败时重新加锁，不能覆盖已被认领的执行。
        model, task_id = type(task), task.id
        current = await _load_for_update(db, model, task_id)
        if current.status == "pending" and not current.celery_task_id:
            current.status = "failed"
            current.phase = "failed"
            current.error_code = "queue_unavailable"
            current.error_message = message
            current.completed_at = datetime.now()
            await db.commit()
        raise TaskOperationError(message, 503) from exc
    await db.refresh(task)


async def _cancel_douyin(db: AsyncSession, task_id: int) -> None:
    task = await _load_for_update(db, DownloadTask, task_id)
    if task.status not in ACTIVE_STATUSES:
        raise TaskOperationError(f"任务状态为 {task.status}，无法取消")
    old_token = task.celery_task_id
    task.status = "cancelled"
    task.pause_requested = False
    task.not_before = None
    from app.services.media_deletion import retire_attempt_artifacts
    await db.run_sync(lambda session: retire_attempt_artifacts(session, task))
    task.celery_task_id = None
    task.completed_at = datetime.now()
    from app.models.models import Work, Author
    from app.services.work_manager import refresh_work_download_state, recalc_author_counts
    work = await db.get(Work, task.work_id)
    if work:
        await refresh_work_download_state(db, work)
        await recalc_author_counts(db, await db.get(Author, work.author_id))
    await db.commit()
    if old_token:
        await asyncio.to_thread(redis_client.invalidate_download_attempt, task_id, old_token)


async def _retry_douyin(db: AsyncSession, task_id: int, *, force_refresh: bool = False,
                        resume: bool = False) -> dict | None:
    from app.services.download_lifecycle import StaleDownloadAttempt
    task = await _load_for_update(db, DownloadTask, task_id)
    if task.status not in (RETRYABLE_STATUSES | ({"paused"} if resume else set())):
        raise TaskOperationError(f"任务状态为 {task.status}，无需重试")
    await asyncio.to_thread(redis_client.resume_task, task.id)
    await asyncio.to_thread(redis_client.delete_progress, task.id)
    now = datetime.now()
    if resume and task.status == "paused":
        prepare_download_retry(
            task,
            reset_risk_retry=False,
            force_refresh=(True if force_refresh else None),
        )
    else:
        prepare_download_retry(
            task,
            reset_risk_retry=True,
            force_refresh=bool(force_refresh),
        )
    effective_force_refresh = bool(task.force_refresh)
    effective_risk_retry = int(task.risk_retry_attempt or 0)
    deferred_until = task.not_before if (task.not_before is not None and task.not_before > now) else None
    # failed/cancelled/paused → pending 均为未完成状态，不改变作品/作者完成计数。
    await db.commit()
    apply_options: dict = {}
    countdown: int | None = None
    if deferred_until is not None:
        countdown = max(1, int((deferred_until - now).total_seconds()) + 1)
        apply_options = {"countdown": countdown, "_allow_deferred": True}
    try:
        await asyncio.to_thread(
            download_single_file.apply_async,
            args=[task.id],
            kwargs={"risk_retry_attempt": effective_risk_retry, "force_refresh": effective_force_refresh},
            **apply_options,
        )
    except StaleDownloadAttempt as exc:
        raise TaskOperationError("任务状态已变更，未重复投递", 409) from exc
    except Exception as exc:
        raise TaskOperationError("任务队列暂不可用，任务未重新投递", 503) from exc
    if deferred_until is not None:
        return {
            "deferred": True,
            "retry_after": countdown,
            "not_before": deferred_until.isoformat(),
        }
    return None


async def _cancel_x(db: AsyncSession, task_id: int) -> None:
    task = await _load_for_update(db, XDownloadTask, task_id)
    if task.status not in ACTIVE_STATUSES:
        raise TaskOperationError(f"任务状态为 {task.status}，无法取消")
    old_token = task.celery_task_id
    identity = (await asyncio.to_thread(redis_client.revoke_external_attempt, "x", task.id, old_token)
                if old_token else None)
    cancel_x_task(task)
    task.celery_task_id = None
    await db.commit()
    await _stop_external_process("x", task_id, identity)


async def _retry_x(db: AsyncSession, task_id: int) -> None:
    task = await _load_for_update(db, XDownloadTask, task_id)
    if task.status not in RETRYABLE_STATUSES:
        raise TaskOperationError(f"任务状态为 {task.status}，无需重试")
    await _stop_external_process("x", task_id)
    prepare_x_task_for_retry(task)
    await asyncio.to_thread(redis_client.delete_x_task_state, task.id)
    await asyncio.to_thread(redis_client.delete_x_task_pid, task.id)
    await db.commit()
    await _dispatch_or_fail(db, task, download_x_profile, "任务队列暂不可用，X 任务未重新投递")


async def _cancel_platform(db: AsyncSession, platform: str, task_id: int) -> None:
    task = await _load_for_update(
        db, PlatformDownloadTask, task_id, PlatformDownloadTask.platform == platform,
    )
    if task.status not in ACTIVE_STATUSES:
        raise TaskOperationError(f"任务状态为 {task.status}，无法取消")
    old_token = task.celery_task_id
    identity = (await asyncio.to_thread(redis_client.revoke_external_attempt, platform, task.id, old_token)
                if old_token else None)
    task.status = "cancelled"
    task.phase = "cancelled"
    task.completed_at = datetime.now()
    task.celery_task_id = None
    if platform == "instagram":
        from datetime import timedelta
        from app.models.models import PlatformSubscriptionState
        from app.services.instagram_jobs import options_for
        from app.services.instagram_runtime import utcnow
        from app.services.instagram_store import interval_for
        state_id = options_for(task).get("state_id")
        if state_id:
            # 先无锁读取订阅元数据，再一次性按 ID 升序加锁，避免并发取消同作者多条历史任务时锁顺序反转。
            state_meta = (await db.execute(
                select(PlatformSubscriptionState.author_id, PlatformSubscriptionState.scan_mode)
                .where(PlatformSubscriptionState.id == state_id)
            )).first()
            if state_meta and state_meta.scan_mode == "history":
                states = (await db.scalars(
                    select(PlatformSubscriptionState).where(
                        PlatformSubscriptionState.author_id == state_meta.author_id,
                        PlatformSubscriptionState.scan_mode == "history",
                    ).order_by(PlatformSubscriptionState.id).with_for_update()
                    .execution_options(populate_existing=True)
                )).all()
                state = next((s for s in states if s.id == state_id), None)
                if state and state.task_id == task.id:
                    for stream in states:
                        if stream.id != state.id and stream.task_id not in (None, task.id):
                            continue
                        stream.enabled = stream.manual = False
                        if stream.task_id == task.id:
                            stream.task_id = None
                        stream.deferred_reason = "历史任务已取消，补采已暂停"
            elif state_meta:
                state = await db.get(
                    PlatformSubscriptionState, state_id,
                    with_for_update=True, populate_existing=True,
                )
                if state and state.task_id == task.id:
                    state.manual = False
                    state.task_id = None
                    state.next_check_at = utcnow() + timedelta(seconds=interval_for(state.content_kind))
                    state.deferred_reason = "本次检查已取消，等待下个周期"
    await db.commit()
    await _stop_external_process(platform, task_id, identity)


async def _retry_platform(db: AsyncSession, platform: str, task_id: int) -> None:
    task = await _load_for_update(
        db, PlatformDownloadTask, task_id, PlatformDownloadTask.platform == platform,
    )
    if task.status not in RETRYABLE_STATUSES:
        raise TaskOperationError(f"任务状态为 {task.status}，无需重试")
    if platform == "xhs" and task.source_type == "profile":
        raise TaskOperationError("小红书作者主页批量采集已搁置；当前仅保留单条笔记下载", 410)
    ig_options = None
    ig_state = None
    if platform == "instagram":
        import json
        from app.models.models import PlatformSubscriptionState
        from app.services.instagram_runtime import utcnow
        ig_options = json.loads(task.instagram_options or "{}")
        state_id = ig_options.get("state_id")
        if state_id:
            # 在执行任何外部进程停止或 Redis 清理副作用前，先完成订阅存在性与归属校验。
            ig_state = await db.get(
                PlatformSubscriptionState, state_id,
                with_for_update=True, populate_existing=True,
            )
            if ig_state is None:
                raise TaskOperationError("关联订阅不存在，无法重试该订阅任务", 409)
            if ig_state.task_id not in (None, task.id):
                raise TaskOperationError("该订阅已绑定其他任务，无法重绑旧任务", 409)
    await _stop_external_process(platform, task_id)
    prepare_platform_task_for_retry(task)
    await asyncio.to_thread(redis_client.delete_platform_task_state, platform, task.id)
    await asyncio.to_thread(redis_client.delete_platform_task_pid, platform, task.id)
    if platform == "instagram":
        from app.tasks.platform_download_tasks import dispatch_instagram
        import json
        ig_options.pop("not_before", None)
        if ig_state:
            ig_state.blocked_code = None
            ig_state.enabled = ig_state.manual = True
            ig_state.next_check_at, ig_state.deferred_reason = utcnow(), None
            # 暂停取消时会清空 task_id；重试后重新绑定，手动检查才能找到并解除它的延期。
            ig_state.task_id = task.id
        task.instagram_options = json.dumps(ig_options)
        await db.commit()
        await asyncio.to_thread(dispatch_instagram.delay)
        return
    await db.commit()
    await _dispatch_or_fail(
        db, task, download_platform_profile, f"任务队列暂不可用，{platform} 任务未重新投递",
    )


async def _delete_failed_task(
    db: AsyncSession, platform: str, task_id: int, delete_files: bool = False,
) -> dict:
    """删除已结束任务；完整文件默认保留，损坏或未完成的文件随任务清理。"""
    model = DownloadTask if platform == "douyin" else XDownloadTask if platform == "x" else PlatformDownloadTask
    conditions = (PlatformDownloadTask.platform == platform,) if model is PlatformDownloadTask else ()
    task = await _load_for_update(db, model, task_id, *conditions)
    if task.status not in RETRYABLE_STATUSES | {"completed", "skipped"}:
        raise TaskOperationError("只可删除已结束任务；排队、下载或暂停任务请先取消", 409)
    if platform != "douyin":
        await _stop_external_process(platform, task_id)
    from app.services.task_file_cleanup import stage_task_files

    try:
        files = await db.run_sync(
            lambda session: stage_task_files(session, platform, task, delete_files=delete_files)
        )
    except (ValueError, OSError) as exc:
        raise TaskOperationError(f"文件未删除：{exc}", 409) from exc
    old_token = task.celery_task_id
    if old_token:
        if platform == "douyin":
            await asyncio.to_thread(redis_client.invalidate_download_attempt, task_id, old_token)
        else:
            await asyncio.to_thread(redis_client.clear_external_attempt, platform, task_id, old_token)
    if platform == "douyin":
        from app.services.work_manager import refresh_work_download_state
        from sqlalchemy import case, func, update
        work = await db.get(Work, task.work_id)
        was_downloaded = bool(work.is_downloaded) if work else False
        # 删除任务不等于排除作品；后续扫描确认作品仍存在时允许补建任务。
        # 兼容尚未启用级联外键的历史安装。只删记录，不触碰磁盘文件。
        await db.execute(delete(DownloadHistory).where(DownloadHistory.task_id == task_id))
        await db.delete(task)
        await refresh_work_download_state(db, work)
        # 删除任务不删除作品，总作品数不变；只按完成态变化调整已下载数。
        # 父作者/作品锁已由 _load_for_update 持有，无需逐任务扫描作者全部作品。
        if work and not work.is_excluded and bool(work.is_downloaded) != was_downloaded:
            count = func.coalesce(Author.downloaded_works, 0) + (1 if work.is_downloaded else -1)
            await db.execute(update(Author).where(Author.id == work.author_id).values(
                downloaded_works=case((count < 0, 0), else_=count),
            ).execution_options(synchronize_session=False))
    else:
        x_author_id = getattr(task, "x_author_id", None) if platform == "x" else None
        await db.delete(task)
        if x_author_id:
            # 任务的媒体随任务级联删除，立即重算作者下载数。
            from app.services.media_removal import refresh_media_counts

            await db.flush()
            await refresh_media_counts(db, "x", task_id=None, x_author_id=x_author_id)
    await db.commit()
    # 缓存清理失败不改变数据库操作已经成功的事实。
    try:
        if platform == "douyin":
            await asyncio.to_thread(redis_client.delete_progress, task_id)
        elif platform == "x":
            await asyncio.to_thread(redis_client.delete_x_task_state, task_id)
            await asyncio.to_thread(redis_client.delete_x_task_pid, task_id)
        else:
            await asyncio.to_thread(redis_client.delete_platform_task_state, platform, task_id)
            await asyncio.to_thread(redis_client.delete_platform_task_pid, platform, task_id)
    except Exception:
        import logging
        logging.getLogger(__name__).warning("任务 %s:%s 已删除，但缓存清理失败", platform, task_id, exc_info=True)
    return files


def deletion_summary(files: dict | None) -> str:
    """把文件处理结果转成给用户看的说明。"""
    files = files or {}
    parts = []
    if files.get("removed"):
        parts.append(f"已清理 {files['removed']} 个文件")
    if files.get("kept"):
        parts.append(f"保留 {files['kept']} 个完整文件，已归入媒体库的无索引媒体")
    return "，".join(parts)


async def delete_task_with_files(db: AsyncSession, task_key: str, *, delete_files: bool = False) -> dict:
    """单任务删除入口：X 与通用平台进行中的任务先取消，再按文件完整性处理。"""
    platform, task_id = parse_task_key(task_key)
    if platform != "douyin":
        model = XDownloadTask if platform == "x" else PlatformDownloadTask
        status = await db.scalar(select(model.status).where(model.id == task_id))
        if status is None:
            raise TaskOperationError("任务不存在", 404)
        if status in ACTIVE_STATUSES:
            try:
                await operate_task(db, task_key, "cancel")
            except TaskOperationError:
                # 读取状态后任务可能刚好结束；已结束就直接删除，否则如实报错。
                if await db.scalar(select(model.status).where(model.id == task_id)) in ACTIVE_STATUSES:
                    raise
            try:
                return await operate_task(db, task_key, "delete", delete_files=delete_files) or {}
            except TaskOperationError as exc:
                raise TaskOperationError(f"任务已取消，但删除未完成：{exc}", exc.status_code) from exc
    return await operate_task(db, task_key, "delete", delete_files=delete_files) or {}


async def operate_task(
    db: AsyncSession, task_key: str, action: str, *, delete_files: bool = False,
) -> dict | None:
    platform, task_id = parse_task_key(task_key)
    if action not in {"retry", "cancel", "pause", "resume", "refresh_retry", "delete"}:
        raise TaskOperationError(f"不支持的任务操作：{action}")
    try:
        if action == "delete":
            return await _delete_failed_task(db, platform, task_id, delete_files)
        elif platform == "douyin":
            if action == "cancel":
                await _cancel_douyin(db, task_id)
            elif action == "pause":
                task = await _load_for_update(db, DownloadTask, task_id)
                if task.status == "completed":
                    raise TaskOperationError("任务已经完成，无法暂停", 409)
                if task.status not in {"pending", "downloading"}:
                    raise TaskOperationError("只有排队或下载中的任务可以暂停")
                old_token = task.celery_task_id
                if task.status == "pending":
                    task.status = "paused"
                    task.pause_requested = False
                    # 用户暂停仅撤销当前预约令牌，不得清空仍有效的业务风控延期。
                    task.celery_task_id = None
                    await db.commit()
                    if old_token:
                        try:
                            await asyncio.to_thread(redis_client.invalidate_download_attempt, task_id, old_token)
                        except Exception:
                            pass
                else:
                    task.pause_requested = True
                    await db.commit()
                    if old_token:
                        try:
                            # 暂停快路径信号绑定当前执行令牌，避免延迟到达后误暂停恢复的新执行。
                            await asyncio.to_thread(redis_client.pause_download_attempt, task_id, old_token)
                        except Exception:
                            pass
            else:
                return await _retry_douyin(db, task_id, force_refresh=action == "refresh_retry",
                                           resume=action == "resume")
        elif action in {"pause", "resume", "refresh_retry"}:
            raise TaskOperationError("此平台不支持该操作")
        elif platform == "x":
            await (_retry_x(db, task_id) if action == "retry" else _cancel_x(db, task_id))
        else:
            await (
                _retry_platform(db, platform, task_id)
                if action == "retry"
                else _cancel_platform(db, platform, task_id)
            )
    except TaskOperationError:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        raise


async def delete_douyin_tasks(db: AsyncSession, task_ids: list[int]) -> int:
    """批量删除保持单任务事务语义；先预锁全部父记录，避免跨作者倒序。"""
    from app.services.download_state_lock import lock_works
    ids = sorted(set(task_ids))
    work_ids = list((await db.scalars(select(DownloadTask.work_id).where(DownloadTask.id.in_(ids)))).all())
    await lock_works(db, work_ids)
    tasks = list((await db.scalars(select(DownloadTask).where(DownloadTask.id.in_(ids))
        .order_by(DownloadTask.id).with_for_update().execution_options(populate_existing=True))).all())
    if any(task.status not in {"failed", "cancelled", "completed", "skipped"} for task in tasks):
        raise TaskOperationError("排队、下载或暂停任务请先取消，再删除", 409)
    from app.services.work_manager import refresh_work_download_state, recalc_author_counts
    from app.services.task_file_cleanup import stage_task_files
    owner_ids = set()
    for task in tasks:
        # 批量删除不提供删除完整文件的选项，但损坏或未完成的文件同样随任务清理。
        try:
            await db.run_sync(lambda session, item=task: stage_task_files(session, "douyin", item, delete_files=False))
        except (ValueError, OSError) as exc:
            raise TaskOperationError(f"文件未删除：{exc}", 409) from exc
        if task.celery_task_id:
            await asyncio.to_thread(redis_client.invalidate_download_attempt, task.id, task.celery_task_id)
        await db.execute(delete(DownloadHistory).where(DownloadHistory.task_id == task.id))
        await db.delete(task)
    for work_id in sorted(set(work_ids)):
        work = await db.get(Work, work_id)
        if work:
            await refresh_work_download_state(db, work)
            owner_ids.add(work.author_id)
    for owner_id in sorted(owner_ids):
        await recalc_author_counts(db, await db.get(Author, owner_id))
    await db.commit()
    for task_id in ids:
        try:
            await asyncio.to_thread(redis_client.delete_progress, task_id)
        except Exception:
            pass
    return len(tasks)
