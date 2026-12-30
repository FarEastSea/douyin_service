"""下载执行租约：队列 ID 是持久化 fencing token，不允许旧执行回写。"""
from __future__ import annotations

from datetime import datetime
import logging
from uuid import uuid4

from app.core.queue_configuration import DynamicQueueTask
from sqlalchemy import event, or_, select, update

from app.models.models import DownloadTask, XDownloadTask, PlatformDownloadTask

logger = logging.getLogger(__name__)


class StaleDownloadAttempt(RuntimeError):
    pass


def prepare_download_retry(
    task,
    *,
    allow_completed: bool = False,
    preserve_future_not_before: bool = True,
    reset_risk_retry: bool | None = None,
    force_refresh: bool | None = None,
) -> None:
    if task.status in {"downloading", "pending"}:
        raise ValueError("任务仍在执行或排队，请先暂停或取消")
    if task.status == "completed" and not allow_completed:
        raise ValueError("任务已经完成")
    is_new_round = task.status in {"failed", "cancelled", "completed"}
    if task.status == "cancelled":
        task.temp_file_path = None
    task.status = "pending"
    task.celery_task_id = None
    if hasattr(task, "pause_requested"):
        task.pause_requested = False
    if hasattr(task, "not_before"):
        if not (preserve_future_not_before and task.not_before is not None and task.not_before > datetime.now()):
            task.not_before = None
    if hasattr(task, "risk_retry_attempt") and (
        reset_risk_retry is True or (reset_risk_retry is None and is_new_round)
    ):
        task.risk_retry_attempt = 0
    if force_refresh is not None and hasattr(task, "force_refresh"):
        task.force_refresh = bool(force_refresh)
    task.error_message = None
    task.started_at = None
    task.completed_at = None
    task.download_speed = 0
    task.downloaded_bytes = 0
    task.retry_count = (task.retry_count or 0) + 1


def lock_download_attempt(db, task_id: int, token: str, model=DownloadTask) -> None:
    if db.info.get("download_attempt_locked") == (model, task_id, token):
        return
    if model is DownloadTask:
        from app.services.download_state_lock import lock_task_graph_sync
        lock_task_graph_sync(db, task_id, refresh=False)
    with db.no_autoflush:
        row = db.execute(select(model.status, model.celery_task_id)
                         .where(model.id == task_id).with_for_update()).first()
    if row is None or row.status != "downloading" or row.celery_task_id != token:
        raise StaleDownloadAttempt("执行已被暂停、取消或替换，忽略旧结果")
    db.info["download_attempt_locked"] = (model, task_id, token)


def bind_download_attempt(db, task_id: int, token: str, model=DownloadTask) -> None:
    # before_flush covers autoflush, metadata, counters and history, not just commit().
    def guard(session, context, instances):
        lock_download_attempt(session, task_id, token, model)
    event.listen(db, "before_flush", guard)
    def unlock(session, transaction):
        if transaction.parent is None:
            session.info.pop("download_attempt_locked", None)
    event.listen(db, "after_transaction_end", unlock)


class FencedDownloadTask(DynamicQueueTask):
    """所有 delay/apply_async 入口在发布消息前登记执行 ID。"""
    abstract = True
    execution_model = DownloadTask

    def apply_async(self, args=None, kwargs=None, **options):
        from app.core.config_transaction import configuration_lock
        with configuration_lock():
            return self._reserve_and_publish(args, kwargs, options)

    def _reserve_and_publish(self, args, kwargs, options):
        from app.models.database import get_sync_db
        from app.core import redis_client
        task_id = (args or [None])[0] or (kwargs or {}).get("task_id")
        allow_deferred = bool(options.pop("_allow_deferred", False))
        expected_token = options.pop("_expected_token", None)
        token = str(options.pop("task_id", None) or uuid4())
        db = get_sync_db()
        model = self.execution_model
        platform = None
        try:
            conditions = [model.id == task_id, model.status == "pending"]
            if model is DownloadTask:
                conditions.append(model.pause_requested.is_(False))
                if expected_token is not None:
                    # 显式 CAS 接管：仅允许替换调用方预期的旧预约令牌。
                    conditions.append(model.celery_task_id == expected_token)
                else:
                    # 普通/延期投递严禁覆盖已有有效预约令牌。
                    conditions.append(model.celery_task_id.is_(None))
                if not allow_deferred:
                    conditions.append(or_(model.not_before.is_(None), model.not_before <= datetime.now()))
            elif model is PlatformDownloadTask:
                if expected_token is not None:
                    conditions.append(model.celery_task_id == expected_token)
                else:
                    # 严禁覆盖平台任务已有有效预约令牌。
                    conditions.append(model.celery_task_id.is_(None))
            claimed = db.execute(update(model).where(*conditions).values(celery_task_id=token))
            if claimed.rowcount != 1:
                db.rollback()
                raise StaleDownloadAttempt("任务不再处于可投递状态（已暂停、未到期或已有预约），未重复投递")
            if model is DownloadTask:
                persisted = db.execute(
                    select(model.risk_retry_attempt, model.force_refresh)
                    .where(model.id == task_id, model.celery_task_id == token)
                ).first()
                if persisted is None:
                    db.rollback()
                    raise StaleDownloadAttempt("任务执行权已变更，未投递")
                merged_kwargs = dict(kwargs or {})
                caller_force_refresh = bool(merged_kwargs.get("force_refresh", False))
                effective_risk_retry = int(persisted.risk_retry_attempt or 0)
                effective_force_refresh = bool(persisted.force_refresh) or caller_force_refresh
                # 首次带 force_refresh=True 的投递在同一 CAS 预约事务内落库；禁止预约/重投重置风控预算或丢刷新意图。
                if caller_force_refresh and not persisted.force_refresh:
                    db.execute(
                        update(model)
                        .where(model.id == task_id, model.celery_task_id == token)
                        .values(force_refresh=True)
                    )
                merged_kwargs["risk_retry_attempt"] = effective_risk_retry
                merged_kwargs["force_refresh"] = effective_force_refresh
                kwargs = merged_kwargs
            elif model is PlatformDownloadTask:
                # 在同一预约事务内记录本次预约时间与调度时间（UTC），与 CAS 预约严格原子一致。
                import json
                from datetime import UTC
                row = db.execute(
                    select(model.platform, model.instagram_options)
                    .where(model.id == task_id)
                ).first()
                if row and row.platform == "instagram":
                    opts = json.loads(row.instagram_options or "{}")
                    reserved_iso = datetime.now(UTC).replace(tzinfo=None).isoformat()
                    opts["reserved_at"] = reserved_iso
                    opts["last_scheduled_at"] = reserved_iso
                    db.execute(
                        update(model)
                        .where(model.id == task_id, model.celery_task_id == token)
                        .values(instagram_options=json.dumps(opts))
                    )
            try:
                if model is DownloadTask:
                    redis_client.resume_task(task_id)
                    redis_client.activate_download_attempt(task_id, token)
                else:
                    platform = "x" if model is XDownloadTask else db.scalar(select(model.platform).where(model.id == task_id))
                    redis_client.activate_external_attempt(platform, task_id, token)
                # 注册 Redis 所有者时仍持有数据库行锁，阻止并发投递倒序覆盖。
                db.commit()
                return self._publish(args, kwargs, {**options, "task_id": token})
            except Exception:
                # Redis 登记失败时数据库仍持有本次 reservation 的行锁。
                # 先在原事务保存故障并释放失败的令牌；保留未到期的 not_before，禁止恢复器提前清空。
                if not db.is_active:
                    db.rollback()
                failure_values = {
                    "status": "failed",
                    "error_message": "CoordinationUnavailable: 任务队列暂不可用，等待自动恢复",
                    "completed_at": datetime.now(),
                    "celery_task_id": None,
                }
                db.execute(update(model).where(
                    model.id == task_id, model.status == "pending",
                    model.celery_task_id == token,
                ).values(**failure_values))
                db.commit()
                try:
                    if model is DownloadTask:
                        redis_client.invalidate_download_attempt(task_id, token)
                    elif platform:
                        redis_client.clear_external_attempt(platform, task_id, token)
                except Exception:
                    logger.warning("投递失败后的执行键清理暂未完成: %s:%s", model.__tablename__, task_id)
                raise
        finally:
            db.close()


class FencedXTask(FencedDownloadTask):
    abstract = True
    execution_model = XDownloadTask


class FencedPlatformTask(FencedDownloadTask):
    abstract = True
    execution_model = PlatformDownloadTask


def dispatch_douyin_tasks(
    task_ids: list[int],
    *,
    force_refresh: bool = False,
    deferred_until: dict[int, datetime | None] | None = None,
    apply_fn=None,
) -> dict[str, object]:
    """批量投递抖音下载任务，自动为未来业务延期任务预约 countdown，并返回真实结果计数。"""
    if apply_fn is None:
        from app.tasks.download_tasks import download_single_file
        apply_fn = download_single_file.apply_async
    now = datetime.now()
    stats = {
        "dispatched": 0, "deferred": 0, "skipped_stale": 0, "failed": 0,
        "missing_id": 0, "celery_task_ids": [],
    }
    due_map = deferred_until or {}
    for task_id in task_ids:
        due = due_map.get(task_id)
        is_deferred = due is not None and due > now
        options: dict = {}
        if is_deferred:
            options["countdown"] = max(1, int((due - now).total_seconds()) + 1)
            options["_allow_deferred"] = True
        try:
            queued = apply_fn(
                args=[task_id],
                kwargs={"force_refresh": force_refresh},
                **options,
            )
            stats["deferred" if is_deferred else "dispatched"] += 1
            queued_id = getattr(queued, "id", None)
            if queued_id:
                stats["celery_task_ids"].append(str(queued_id))
            else:
                stats["missing_id"] += 1
                logger.warning("投递下载任务未返回 Celery ID（不重复投递）: task_id=%s", task_id)
        except StaleDownloadAttempt:
            stats["skipped_stale"] += 1
        except Exception:
            logger.warning("批量投递下载任务失败: task_id=%s", task_id, exc_info=True)
            stats["failed"] += 1
    return stats
