"""Instagram 的有界投递、进程监督和分流调度。"""

import json
import logging
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import select

from app.core.config import settings
from app.core.runtime_config import get_runtime_config_sync
from app.models.models import (
    InstagramAccountState,
    PlatformAuthor,
    PlatformDownloadTask,
    PlatformSubscriptionRun,
    PlatformSubscriptionState,
)
from app.services.instagram_runtime import budget_until, utcnow
from app.services.platform_task_service import create_platform_task


INSTAGRAM_CYCLE_CANCEL_REASON = "本次检查已取消，等待下个周期"
INSTAGRAM_HISTORY_CANCEL_REASON = "历史任务已取消，补采已暂停"
INSTAGRAM_CANCEL_DEFERRED_REASONS = frozenset({
    INSTAGRAM_CYCLE_CANCEL_REASON,
    INSTAGRAM_HISTORY_CANCEL_REASON,
})


def options_for(task):
    return json.loads(task.instagram_options or "{}")


def subscription_task_eligible(db, task, *, state=None, author=None, auto_check=None) -> bool:
    """统一判断关联订阅的 Instagram 任务是否仍拥有调度/唤醒归属。"""
    state_id = options_for(task).get("state_id")
    if not state_id:
        linked = (
            [state]
            if state is not None
            else list(
                db.scalars(
                    select(PlatformSubscriptionState).where(
                        PlatformSubscriptionState.task_id == task.id
                    )
                )
            )
        )
        if not linked:
            return True
        if auto_check is None:
            auto_check = bool(get_runtime_config_sync(db).get("auto_check_enabled", True))
        return any(
            ls.enabled
            and not ls.blocked_code
            and ls.deferred_reason not in INSTAGRAM_CANCEL_DEFERRED_REASONS
            and (
                ls.manual
                or (
                    (author if (author is not None and len(linked) == 1) else db.get(PlatformAuthor, ls.author_id))
                    is not None
                    and (author if (author is not None and len(linked) == 1) else db.get(PlatformAuthor, ls.author_id)).is_subscribed
                    and auto_check
                )
            )
            for ls in linked
        )
    if state is None:
        state = db.get(PlatformSubscriptionState, state_id)
    if state is None:
        return False
    if state.task_id != task.id:
        return False
    if not state.enabled or state.blocked_code:
        return False
    if state.deferred_reason in INSTAGRAM_CANCEL_DEFERRED_REASONS:
        return False
    if state.manual:
        return True
    if author is None:
        author = db.get(PlatformAuthor, state.author_id)
    if auto_check is None:
        auto_check = bool(get_runtime_config_sync(db).get("auto_check_enabled", True))
    return bool(author and author.is_subscribed and auto_check)


def due_job(task, now=None):
    now = now or utcnow()
    until = options_for(task).get("not_before")
    return not until or datetime.fromisoformat(until) <= now


def job_priority(task):
    options = options_for(task)
    kind = options.get("kind")
    priority = (
        0
        if kind == "stories"
        or task.source_type == "stories"
        or task.source_key.startswith("story-")
        else 1
        if not options.get("state_id")
        else 3
        if options.get("scan_mode") == "history"
        else 2
    )
    return (
        priority,
        datetime.fromisoformat(options["last_scheduled_at"])
        if options.get("last_scheduled_at")
        else datetime.min,
        task.id,
    )


def stream_priority(state):
    return (
        0
        if state.content_kind == "stories"
        else 3
        if state.scan_mode == "history"
        else 2,
        state.next_check_at,
        state.id,
    )


def _is_instagram_task_timed_out(
    task,
    *,
    utc_now: datetime,
    local_now: datetime,
    timeout_minutes: int = 25,
) -> bool:
    """区分未领取的预约超时（UTC reserved_at/last_scheduled_at）与运行中心跳超时。"""
    if task.status == "pending":
        opts = options_for(task)
        raw = opts.get("reserved_at") or opts.get("last_scheduled_at")
        if raw:
            try:
                return datetime.fromisoformat(raw) < utc_now - timedelta(minutes=timeout_minutes)
            except (TypeError, ValueError):
                pass
        return bool(task.created_at and task.created_at < utc_now - timedelta(minutes=timeout_minutes))
    heartbeat = task.last_heartbeat_at or task.started_at
    if heartbeat:
        return heartbeat < local_now - timedelta(minutes=timeout_minutes)
    return bool(task.created_at and task.created_at < utc_now - timedelta(minutes=timeout_minutes))


def _lock_is_owned(lock) -> bool:
    if not hasattr(lock, "owned"):
        return True
    try:
        return bool(lock.owned())
    except Exception:
        logging.getLogger(__name__).warning("检查 Instagram 分发锁所有权失败，按失锁处理")
        return False


def _safe_release_lock(lock) -> None:
    from redis.exceptions import LockError

    try:
        lock.release()
    except LockError:
        logging.getLogger(__name__).warning("释放 Instagram 分发锁时锁已失效或不再归属当前进程")
    except Exception:
        logging.getLogger(__name__).warning("释放 Instagram 分发锁异常，已忽略以避免覆盖返回结果")


def dispatch_due(db):
    """单个分发锁、每分钟最多投递一项，不创建数百条排队消息。"""
    from app.core import redis_client
    from app.tasks.platform_download_tasks import download_platform_profile

    lock = redis_client.redis_client.lock(
        "instagram:dispatch", timeout=30, blocking_timeout=0
    )
    if not lock.acquire(blocking=False):
        return {"dispatched": 0}
    try:
        from app.services.subscription_records import cleanup_records

        cleanup_records(db)
        now, local_now, current = utcnow(), datetime.now(), settings.snapshot()
        try:
            from app.services.instagram_runner import recover_instagram_publications

            ig_root = Path(current.INSTAGRAM_DOWNLOAD_DIR).expanduser().resolve()
            recover_instagram_publications(root=ig_root, max_items=20, time_budget_seconds=5.0)
        except Exception:
            logging.getLogger(__name__).warning("Instagram 周期恢复执行异常，将在下个调度周期重试")
        if not _lock_is_owned(lock):
            db.rollback()
            return {"dispatched": 0, "reason": "lock_lost"}
        auto_check = bool(get_runtime_config_sync(db).get("auto_check_enabled", True))
        # 已登记但未开始的消息同样占用通道；故障回收必须在锁内复核状态、令牌和最新时间基准。
        inflight = list(
            db.execute(
                select(PlatformDownloadTask.id, PlatformDownloadTask.celery_task_id, PlatformDownloadTask.status,
                       PlatformDownloadTask.last_heartbeat_at, PlatformDownloadTask.started_at,
                       PlatformDownloadTask.created_at, PlatformDownloadTask.instagram_options)
                .where(
                    PlatformDownloadTask.platform == "instagram",
                    PlatformDownloadTask.status.in_(("pending", "downloading")),
                    PlatformDownloadTask.celery_task_id.is_not(None),
                )
            )
        )
        for row in inflight:
            if not _is_instagram_task_timed_out(row, utc_now=now, local_now=local_now):
                return {"dispatched": 0}
            # 不凭心跳杀进程或替换仍持有 Redis 所有权的执行。
            if redis_client.redis_client.exists("instagram:execution"):
                return {"dispatched": 0}
            locked_task = db.get(
                PlatformDownloadTask, row.id,
                with_for_update=True, populate_existing=True,
            )
            if (
                locked_task is None
                or locked_task.status not in ("pending", "downloading")
                or locked_task.celery_task_id != row.celery_task_id
            ):
                db.rollback()
                continue
            if not _is_instagram_task_timed_out(
                locked_task, utc_now=utcnow(), local_now=datetime.now(),
            ):
                db.rollback()
                return {"dispatched": 0}
            if not _lock_is_owned(lock):
                db.rollback()
                return {"dispatched": 0, "reason": "lock_lost"}
            locked_task.status, locked_task.celery_task_id, locked_task.phase = (
                "pending",
                None,
                "recovered",
            )
            for run in db.scalars(
                select(PlatformSubscriptionRun).where(
                    PlatformSubscriptionRun.task_id == locked_task.id,
                    PlatformSubscriptionRun.status == "running",
                )
            ):
                run.status, run.message, run.finished_at = (
                    "interrupted",
                    "旧执行中断，将从持久断点恢复",
                    now,
                )
            db.commit()
            if not _lock_is_owned(lock):
                return {"dispatched": 0, "reason": "lock_lost"}
            try:
                from app.services.instagram_runner import recover_instagram_publications

                ig_root = Path(settings.snapshot().INSTAGRAM_DOWNLOAD_DIR).expanduser().resolve()
                recover_instagram_publications(root=ig_root, max_items=20, time_budget_seconds=5.0)
            except Exception:
                logging.getLogger(__name__).warning("Instagram 超时回收后恢复执行异常，将在下个调度周期重试")
            if not _lock_is_owned(lock):
                return {"dispatched": 0, "reason": "lock_lost"}
        # A fresh extractor must resolve the author and initialize pagination
        # before it can checkpoint. Do not repeatedly spend the first free slot
        # on that same setup. Each actual request still reserves its own slot.
        if until := budget_until(db, current, now, required=8):
            if not _lock_is_owned(lock):
                db.rollback()
                return {"dispatched": 0, "reason": "lock_lost"}
            for state in db.scalars(
                select(PlatformSubscriptionState)
                .join(PlatformAuthor)
                .where(
                    PlatformAuthor.platform == "instagram",
                    PlatformSubscriptionState.enabled.is_(True),
                    PlatformSubscriptionState.blocked_code.is_(None),
                    PlatformSubscriptionState.next_check_at <= now,
                )
            ):
                state.deferred_reason = "接口预算耗尽，等待额度恢复"
            db.commit()
            return {
                "dispatched": 0,
                "reason": "waiting_budget",
                "until": until.isoformat(),
            }
        pending = [
            task
            for task in db.scalars(
                select(PlatformDownloadTask)
                .where(
                    PlatformDownloadTask.platform == "instagram",
                    PlatformDownloadTask.status == "pending",
                    PlatformDownloadTask.celery_task_id.is_(None),
                )
                .order_by(PlatformDownloadTask.created_at, PlatformDownloadTask.id)
            )
            if due_job(task, now)
        ]
        eligible = [
            task for task in pending
            if subscription_task_eligible(db, task, auto_check=auto_check)
        ]
        pending = eligible
        tests = [task for task in pending if task.source_type == "session"]
        account = db.get(InstagramAccountState, 1)
        usable = bool(
            current.INSTAGRAM_ENABLED
            and account
            and account.status == "ready"
            and (not account.cooldown_until or account.cooldown_until <= now)
        )
        if not usable and not tests:
            return {"dispatched": 0, "reason": "disabled_or_session_blocked"}
        states = []
        if usable:
            from app.services.instagram_store import interval_for

            for stream in db.scalars(
                select(PlatformSubscriptionState)
                .join(PlatformAuthor)
                .where(
                    PlatformAuthor.platform == "instagram",
                    PlatformSubscriptionState.scan_mode == "recent",
                    PlatformSubscriptionState.enabled.is_(True),
                    PlatformSubscriptionState.blocked_code.is_(None),
                    PlatformSubscriptionState.manual.is_(False),
                    PlatformSubscriptionState.last_success_at.is_not(None),
                    PlatformSubscriptionState.deferred_reason.is_(None),
                )
            ):
                stream.next_check_at = stream.last_success_at + timedelta(
                    seconds=interval_for(stream.content_kind)
                )
            if not _lock_is_owned(lock):
                db.rollback()
                return {"dispatched": 0, "reason": "lock_lost"}
            db.commit()
            states = list(
                db.scalars(
                    select(PlatformSubscriptionState)
                    .join(PlatformAuthor)
                    .where(
                        PlatformAuthor.platform == "instagram",
                        PlatformSubscriptionState.enabled.is_(True),
                        PlatformSubscriptionState.blocked_code.is_(None),
                        (
                            PlatformAuthor.is_subscribed.is_(True)
                            & auto_check
                        )
                        | PlatformSubscriptionState.manual.is_(True),
                        PlatformSubscriptionState.next_check_at <= now,
                        (PlatformSubscriptionState.scan_mode != "history")
                        | PlatformSubscriptionState.history_complete.is_(False),
                    )
                )
            )
            states.sort(key=stream_priority)
        candidates = tests or sorted(pending, key=job_priority)
        first = candidates[0] if candidates else None
        created_new_task = False
        chosen_state_id = None
        if not tests and states:
            for candidate_state in states:
                if first is not None and stream_priority(candidate_state)[:2] >= job_priority(first)[:2]:
                    break
                existing = (
                    db.get(PlatformDownloadTask, candidate_state.task_id)
                    if candidate_state.task_id
                    else None
                )
                if existing and existing.status in {"pending", "downloading"}:
                    if (
                        existing.status == "pending"
                        and existing.celery_task_id is None
                        and due_job(existing, now)
                        and subscription_task_eligible(db, existing, state=candidate_state, auto_check=auto_check)
                    ):
                        first = existing
                        break
                    continue
                # 合法新检查周期启动：加锁刷新订阅，仅清除单周期取消原因（历史补采取消已置 enabled=False）。
                locked_state = db.get(
                    PlatformSubscriptionState, candidate_state.id,
                    with_for_update=True, populate_existing=True,
                )
                if (
                    locked_state is None
                    or not locked_state.enabled
                    or locked_state.blocked_code
                    or locked_state.next_check_at > now
                    or locked_state.deferred_reason == INSTAGRAM_HISTORY_CANCEL_REASON
                ):
                    db.rollback()
                    continue
                # 锁内复核当前 task_id：若并发调度器已创建活动/待处理任务，严禁重复创建第二个任务。
                if locked_state.task_id:
                    cur_existing = db.get(
                        PlatformDownloadTask, locked_state.task_id,
                        populate_existing=True,
                    )
                    if cur_existing and cur_existing.status in {"pending", "downloading"}:
                        db.rollback()
                        if (
                            cur_existing.status == "pending"
                            and cur_existing.celery_task_id is None
                            and due_job(cur_existing, now)
                            and subscription_task_eligible(db, cur_existing, state=locked_state, auto_check=auto_check)
                        ):
                            first = cur_existing
                            break
                        continue
                author = db.get(PlatformAuthor, locked_state.author_id)
                if not (locked_state.manual or (author and author.is_subscribed and auto_check)):
                    db.rollback()
                    continue
                if not _lock_is_owned(lock):
                    db.rollback()
                    return {"dispatched": 0, "reason": "lock_lost"}
                if locked_state.deferred_reason == INSTAGRAM_CYCLE_CANCEL_REASON:
                    locked_state.deferred_reason = None
                new_task = create_platform_task(
                    "instagram",
                    f"scan-{author.external_user_id}-{locked_state.id}",
                    author.profile_url,
                    "profile",
                )
                new_task.instagram_options = json.dumps(
                    {
                        "state_id": locked_state.id,
                        "kind": locked_state.content_kind,
                        "scan_mode": locked_state.scan_mode,
                    }
                )
                db.add(new_task)
                db.flush()
                locked_state.task_id = new_task.id
                if not _lock_is_owned(lock):
                    db.rollback()
                    return {"dispatched": 0, "reason": "lock_lost"}
                db.commit()
                first = new_task
                created_new_task = True
                chosen_state_id = locked_state.id
                break
        if first is None:
            return {"dispatched": 0}
        if not subscription_task_eligible(db, first, auto_check=auto_check):
            if created_new_task and chosen_state_id is not None:
                if not _lock_is_owned(lock):
                    db.rollback()
                    return {"dispatched": 0, "reason": "lock_lost"}
                # 避免留下无法继续调度的孤立 pending 任务。
                first.status = first.phase = "cancelled"
                first.completed_at = datetime.now()
                st = db.get(PlatformSubscriptionState, chosen_state_id)
                if st and st.task_id == first.id:
                    st.task_id = None
                db.commit()
            return {"dispatched": 0}
        if not _lock_is_owned(lock):
            db.rollback()
            return {"dispatched": 0, "reason": "lock_lost"}
        # last_scheduled_at 由 FencedPlatformTask._reserve_and_publish 在 CAS 预约事务内原子写入。
        download_platform_profile.delay(first.id)
        return {"dispatched": 1, "task_id": first.id}
    finally:
        _safe_release_lock(lock)


def execute_instagram_task(celery_task, db, task):
    from app.core import redis_client
    from app.core.traffic_control import global_download_slot
    from app.services.child_process import close_download_process, iter_download_output, release_download_process, start_download_process
    from app.services.download_lifecycle import lock_download_attempt
    from app.services.external_download_coordination import (
        check_external_execution,
        register_external_process,
    )

    token = celery_task.request.id
    process = None
    lines = []

    def check():
        check_external_execution("instagram", task.id, token)

    try:
        with global_download_slot(token):
            process = start_download_process(
                [
                    sys.executable,
                    "-m",
                    "app.services.instagram_runner",
                    str(task.id),
                    token,
                ],
                cwd=str(Path(__file__).resolve().parents[2]),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            register_external_process("instagram", task.id, token, process.pid)
            release_download_process(process)
            for line in iter_download_output(process, check):
                try:
                    event = json.loads(line)
                    message = str(event["message"])[:300]
                except (KeyError, TypeError, ValueError):
                    continue
                # 只有自有运行器的白名单消息可进入任务日志。
                if event.get("event") != "heartbeat":
                    lines.append(message)
                    lines = lines[-200:]
                    redis_client.append_platform_task_log("instagram", task.id, message)
                db.expire_all()
                row = db.get(PlatformDownloadTask, task.id)
                if row and row.status == "downloading" and row.celery_task_id == token:
                    lock_download_attempt(db, task.id, token, PlatformDownloadTask)
                    row.last_heartbeat_at, row.last_log_line = datetime.now(), message
                    db.commit()
            return_code = process.wait()
        db.expire_all()
        row = db.get(PlatformDownloadTask, task.id)
        if row.status == "downloading" and row.celery_task_id == token:
            record_execution_failure(
                db, row.id, token,
                "engine_error",
                "Instagram 解析或文件验证未完成，请检查引擎依赖与账号权限",
            )
        # child 已在自己的 fenced 事务中提交终态，不能用旧 Session 快照覆盖。
        return {
            "success": row.status == "completed",
            "status": row.status,
            "return_code": return_code,
        }
    finally:
        close_download_process(process)


def record_execution_failure(db, task_id, token, code, message, *, deferred=False):
    """父进程失败也必须结束运行记录并更新分流，不能留下立即到期的调度状态。"""
    from app.core.time_basis import local_to_utc
    from app.services.download_lifecycle import lock_download_attempt
    from app.services.instagram_runner import record_unstarted_scan

    db.rollback()
    lock_download_attempt(db, task_id, token, PlatformDownloadTask)
    task = db.get(PlatformDownloadTask, task_id)
    started = local_to_utc(task.started_at) or utcnow()
    now = utcnow()
    status = "deferred" if deferred else "failed"
    for run in db.scalars(select(PlatformSubscriptionRun).where(
        PlatformSubscriptionRun.task_id == task_id,
        PlatformSubscriptionRun.status == "running",
    )):
        run.status, run.message, run.finished_at = status, message, now
    state = record_unstarted_scan(db, task, started, status, message)
    if state and state.task_id == task.id:
        state.last_check_at, state.deferred_reason = started, message
        if deferred:
            state.next_check_at = now + timedelta(minutes=5)
        else:
            state.blocked_code, state.manual = code, False
    task.phase, task.error_code, task.error_message = code, code, message
    task.last_heartbeat_at, task.output_log = datetime.now(), message
    if deferred:
        options = options_for(task)
        options["not_before"] = (now + timedelta(minutes=5)).isoformat()
        task.instagram_options = json.dumps(options)
        task.status, task.celery_task_id, task.completed_at = "pending", None, None
    else:
        task.status, task.completed_at = "failed", datetime.now()
    db.commit()
    return {"success": False, "status": task.status, "deferred": deferred, "error_code": code}
