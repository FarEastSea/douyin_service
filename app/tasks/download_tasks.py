"""
Celery 下载任务

为什么这样设计：
1. download_single_file: 单个文件下载任务，支持暂停/恢复
2. download_author_works: 批量下载作者所有作品
3. check_subscriptions: 定时检查订阅作者的新作品
4. 任务执行时更新数据库状态,便于查询
5. 使用日志记录详细的错误信息,便于调试
"""

from celery import shared_task, current_task
from celery.exceptions import SoftTimeLimitExceeded
from datetime import datetime, timedelta
from sqlalchemy import or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
import time
import logging
import traceback
import json
import random
from uuid import uuid4

from app.tasks.celery_app import celery_app
from app.models.database import get_sync_db
from app.models.models import (
    Author, Work, DownloadTask, DownloadHistory, SystemConfig,
    SubscriptionCheckReport,
    AuthorProfileHistory,
)
from app.services.avatar_cache import douyin_avatar_asset
from app.services.downloader import (
    latest_video_url,
    payload_image_urls,
    payload_live_photo_urls,
    _classify_author_account_status,
)
from app.core import redis_client
from app.core.config import settings
from app.core.runtime_config import get_runtime_config_sync
from app.core.traffic_control import global_download_slot, CoordinationUnavailable, assert_download_coordination
from app.services.download_task_factory import ensure_download_task_sync
from app.services.download_paths import build_download_attempt_path
from app.services.download_lifecycle import (
    FencedDownloadTask, StaleDownloadAttempt, bind_download_attempt,
    lock_download_attempt, prepare_download_retry,
)
from app.services.work_manager import recalc_author_counts_sync, refresh_work_download_state_sync
from app.services.work_metadata import apply_work_payload
from app.services.work_factory import ensure_work_sync
from app.services.download_state_lock import prepare_work_batch_sync, lock_task_graph_sync, lock_works_sync
from app.services.media_deletion import stage_resume_handoff, retire_attempt_artifacts
from app.services.douyin_account import get_active_douyin_risk_state_sync, get_request_context_sync
from app.services.douyin_errors import DouyinRequestError
from app.services.douyin_stories import DouyinStories, StoryRequestError
from app.services.douyin_source import (
    DouyinSource,
    DouyinScanDeadlineExceeded,
    DouyinTraversalLimitError,
    build_author_profile_url,
    build_douyin_source,
)
from app.services.douyin_media import build_douyin_media_engine
from app.services.archive_rules import (
    archive_size_limits,
    build_archive_file_path,
    deserialize_archive_rules,
    get_archive_rules_sync,
    serialize_archive_rules,
    work_matches_archive_rules,
    write_metadata_sidecars,
)

# 配置日志
import os
logs_dir = 'logs'
if not os.path.exists(logs_dir):
    os.makedirs(logs_dir)

logger = logging.getLogger(__name__)
if not logger.handlers:  # 避免重复添加handler
    logger.setLevel(logging.INFO)
    # 文件handler
    file_handler = logging.FileHandler('logs/download_tasks.log', encoding='utf-8')
    file_handler.setLevel(logging.INFO)
    # 控制台handler
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    # 格式化
    formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
    file_handler.setFormatter(formatter)
    console_handler.setFormatter(formatter)
    # 添加handlers
    logger.addHandler(file_handler)
    logger.addHandler(console_handler)


SUBSCRIPTION_CHECK_STATE_KEY = "runtime:last_subscription_check_at"
SUBSCRIPTION_CHECK_LOCK_KEY = "douyin:subscription_check_lock"
SUBSCRIPTION_CYCLE_STATE_KEY = "subscription_check_cycle_state"
AUTHOR_ACCOUNT_STATUS_MARKER_PREFIX = "__ACCOUNT_STATUS__"
TERMINAL_AUTHOR_ACCOUNT_STATUSES = {"deleted", "banned", "restricted"}


def _deployment_in_progress() -> bool:
    from app.core import env_config
    return (env_config.ENV_PATH.parent / ".runtime" / "deployment-maintenance").exists()


def _subscription_delay(seconds: float, deadline: float) -> None:
    """作者之间的等待可以被发布协作暂停，已开始的作者仍正常提交断点。"""
    until = min(deadline, time.monotonic() + seconds)
    while not _deployment_in_progress():
        remaining = until - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(1.0, remaining))


def _notify_event(event: str, title: str, body: str, *, level: str, dedupe_key: str) -> None:
    try:
        celery_app.send_task(
            "app.tasks.notification_tasks.deliver_notification",
            kwargs={
                "event": event,
                "title": title,
                "body": body,
                "level": level,
                "dedupe_key": dedupe_key,
            },
        )
    except Exception as exc:
        logger.warning(f"通知任务入队失败，不影响业务任务: {type(exc).__name__}: {str(exc)[:200]}")


def build_author_account_status_marker(status_code: str, status_label: str, detail: str | None = None) -> str:
    clean_detail = " ".join(str(detail or "").split())[:200]
    payload = [AUTHOR_ACCOUNT_STATUS_MARKER_PREFIX, status_code, status_label]
    if clean_detail:
        payload.append(clean_detail)
    return "|".join(payload)


def parse_author_account_status_marker(value: str | None) -> dict | None:
    if not value or not value.startswith(f"{AUTHOR_ACCOUNT_STATUS_MARKER_PREFIX}|"):
        return None

    parts = value.split("|", 3)
    return {
        "status_code": parts[1] if len(parts) > 1 else "unavailable",
        "status_label": parts[2] if len(parts) > 2 else "状态异常",
        "status_detail": parts[3] if len(parts) > 3 else None,
    }


def _parse_datetime(value: str):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _load_subscription_cycle_state(db: Session) -> dict:
    row = db.execute(
        select(SystemConfig).where(SystemConfig.key == SUBSCRIPTION_CYCLE_STATE_KEY)
    ).scalar_one_or_none()
    if not row or not row.value:
        return {}
    try:
        state = json.loads(row.value)
        return state if isinstance(state, dict) else {}
    except (TypeError, ValueError):
        return {}


def _save_subscription_cycle_state(db: Session, state: dict) -> None:
    row = db.execute(
        select(SystemConfig).where(SystemConfig.key == SUBSCRIPTION_CYCLE_STATE_KEY)
    ).scalar_one_or_none()
    value = json.dumps(state, ensure_ascii=False)
    if row:
        row.value = value
    else:
        db.add(SystemConfig(key=SUBSCRIPTION_CYCLE_STATE_KEY, value=value))


def _clear_subscription_cycle_state(db: Session, cycle_id: str | None = None) -> None:
    row = db.execute(
        select(SystemConfig).where(SystemConfig.key == SUBSCRIPTION_CYCLE_STATE_KEY)
    ).scalar_one_or_none()
    if not row:
        return
    if cycle_id:
        try:
            current = json.loads(row.value or "{}")
        except (TypeError, ValueError):
            current = {}
        if current.get("cycle_id") not in {None, cycle_id}:
            return
    db.delete(row)


def _release_subscription_lock(token: str) -> None:
    try:
        redis_client.redis_client.eval(
            "if redis.call('GET', KEYS[1]) == ARGV[1] then "
            "return redis.call('DEL', KEYS[1]) else return 0 end",
            1,
            SUBSCRIPTION_CHECK_LOCK_KEY,
            token,
        )
    except Exception:
        pass


def _close_orphaned_subscription_reports(
    db: Session,
    *,
    recovery_reason: str = "已由后续检查接管",
) -> int:
    """收口因 Worker 中断而未正常结束的订阅检查报告。"""
    reports = db.execute(
        select(SubscriptionCheckReport).where(SubscriptionCheckReport.status == "running")
    ).scalars().all()
    if not reports:
        return 0

    finished_at = datetime.now()
    for stale_report in reports:
        stale_report.status = "interrupted"
        stale_report.finished_at = finished_at
        stale_report.summary = (
            f"上一批次未正常写入结束状态，{recovery_reason}"
            f"；中断前进度：{stale_report.summary}"
            if stale_report.summary
            else f"上一批次未正常写入结束状态，{recovery_reason}"
        )
    db.commit()
    return len(reports)


def _is_probable_rate_limit_error(value: str | None) -> bool:
    """识别抖音常见的限流、验证码和网关伪成功响应。"""
    text = str(value or "").lower()
    return any(token in text for token in (
        "限流", "风控", "反爬", "验证码", "验证失败", "安全校验", "argussecurityplugin", "错误状态码", "非 json", "空响应", "服务异常",
        "too many requests", "rate limit", "status 429", "http 429",
        "status 403", "http 403", "captcha", "verify",
    ))


def _work_create_time(item: dict) -> int:
    """取作品发布时间戳，缺失时返回 0。"""
    try:
        return int(item.get("create_time") or 0)
    except (TypeError, ValueError):
        return 0


def _select_latest_work(work_list: list) -> dict | None:
    """
    选出"真正最新"的作品作为增量游标。

    抖音主页接口会把置顶(is_top)作品排在最前，单纯取 work_list[0] 会把游标
    永久卡在一个旧的置顶作品上，导致后续新作品永远检测不到。这里优先按发布
    时间 create_time 取最大；当接口未返回时间时退回到列表首个作品。
    """
    if not work_list:
        return None
    if any(_work_create_time(item) > 0 for item in work_list):
        return max(work_list, key=_work_create_time)
    return work_list[0]


def _known_work_ids(db: Session, author_id: int) -> set[str]:
    return {
        str(value)
        for value in db.execute(
            select(Work.aweme_id).where(Work.author_id == author_id)
        ).scalars().all()
        if value is not None
    }


def _collect_author_works(
    source, author: Author, db: Session, runtime_config: dict, *,
    incremental: bool, deadline: float | None = None,
) -> dict:
    known_ids = _known_work_ids(db, author.id)
    if not incremental or not known_ids:
        return source.scan_all_works(author.sec_uid, known_ids, deadline=deadline)
    return source.scan_incremental_works(
        author.sec_uid,
        known_ids,
        known_streak=int(runtime_config.get("subscription_known_streak", settings.SUBSCRIPTION_KNOWN_STREAK)),
        max_pages=int(runtime_config.get("subscription_max_pages", settings.SUBSCRIPTION_MAX_PAGES)),
        safe_lookback_pages=int(runtime_config.get(
            "subscription_safe_lookback_pages", settings.SUBSCRIPTION_SAFE_LOOKBACK_PAGES
        )),
        deadline=deadline,
    )


def _full_reconcile_due(author: Author, runtime_config: dict, *, forced: bool = False) -> bool:
    if forced:
        return True
    interval = int(runtime_config.get(
        "subscription_full_reconcile_interval",
        settings.SUBSCRIPTION_FULL_RECONCILE_INTERVAL,
    ))
    last_reconcile = author.last_full_reconcile_at
    return last_reconcile is None or (datetime.now() - last_reconcile).total_seconds() >= interval


def _scan_audit_fields(scan_result: dict) -> dict:
    metrics = scan_result.get("metrics") or {}
    return {
        "scan_mode": metrics.get("mode"),
        "pages_requested": int(metrics.get("pages_requested") or 0),
        "stop_reason": metrics.get("stop_reason"),
        "known_hits": int(metrics.get("known_hits") or 0),
    }


def _mark_author_account_anomaly(
    author: Author,
    status_code: str,
    status_label: str,
    detail: str | None = None,
) -> None:
    """
    标注"作者账号异常"（禁言/封号/注销/不可访问等）：

    - 用结构化标记写入 last_error，前端据此显示状态徽章，方便人工在作者管理里筛查
    - 仅标注，不自动取消订阅：账号状态可能存在误判，若因此退订正常作者会很麻烦，
      是否退订交由用户手动决定
    - 头像、昵称、作品等历史数据一律保留

    注意：这类情况是"作者账号本身有问题"，不是我方被抖音限流，调用方不应
    将其计入限流中断逻辑。
    """
    author.last_error = build_author_account_status_marker(status_code, status_label, detail)


def _author_is_being_deleted(author_id: int, phase: str) -> bool:
    """删除作者时，终止后续任务派生和执行。"""
    if not redis_client.is_author_deleting(author_id):
        return False

    logger.warning(f"作者 {author_id} 正在删除，停止任务执行: phase={phase}")
    try:
        redis_client.append_activity_log(
            "warning",
            "task",
            "作者删除进行中，已停止相关下载任务",
            f"author_id={author_id}, phase={phase}",
        )
    except Exception:
        pass
    return True


def _get_last_subscription_check_time(db: Session):
    config = db.execute(
        select(SystemConfig).where(SystemConfig.key == SUBSCRIPTION_CHECK_STATE_KEY)
    ).scalar_one_or_none()
    return _parse_datetime(config.value) if config else None


def _mark_subscription_check_started(db: Session):
    now_text = datetime.now().isoformat(timespec="seconds")
    config = db.execute(
        select(SystemConfig).where(SystemConfig.key == SUBSCRIPTION_CHECK_STATE_KEY)
    ).scalar_one_or_none()
    if config:
        config.value = now_text
    else:
        db.add(SystemConfig(key=SUBSCRIPTION_CHECK_STATE_KEY, value=now_text))
    db.commit()


def _reset_subscription_check_cooldown(db: Session):
    """
    清除订阅检查的全局冷却标记与分布式锁。

    当一轮检查因接近 Celery 超时被迫提前结束（作者太多、单轮跑不完）时调用，
    这样下一次 Beat 触发能立即继续检查"尚未轮到"的作者，而不是被全局间隔
    (默认 6 小时) 挡在门外，导致靠后的订阅作者长期得不到检查。
    """
    try:
        config = db.execute(
            select(SystemConfig).where(SystemConfig.key == SUBSCRIPTION_CHECK_STATE_KEY)
        ).scalar_one_or_none()
        if config:
            config.value = datetime.fromtimestamp(0).isoformat(timespec="seconds")
            db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
    try:
        redis_client.redis_client.delete(SUBSCRIPTION_CHECK_LOCK_KEY)
    except Exception:
        pass


def _queue_scanned_works(
    db: Session,
    author: Author,
    scanned_works: list[dict],
) -> dict:
    """仅根据本轮真实扫描结果创建新作品或补建缺失任务，不自动重试已有任务。"""
    task_ids: list[int] = []
    persisted_works = 0
    restored_tasks = 0
    filtered_works = 0
    archive_rules = get_archive_rules_sync(db)
    archive_snapshot = serialize_archive_rules(archive_rules)
    payloads = {str(item.get("aweme_id") or ""): item for item in scanned_works}
    if "" in payloads:
        raise ValueError("扫描结果缺少 aweme_id")
    prepare_work_batch_sync(db, payloads, [author.id])
    known_works = {str(work.aweme_id): work for work in db.scalars(select(Work).where(
        Work.aweme_id.in_(list(payloads)),
    )).all()}
    affected_author_ids = {author.id}
    persisted_aweme_ids = []
    existing_indices: dict[int, set[int]] = {}
    if known_works:
        for work_id, file_index in db.execute(select(DownloadTask.work_id, DownloadTask.file_index).where(
            DownloadTask.work_id.in_([work.id for work in known_works.values()]),
        )).all():
            existing_indices.setdefault(work_id, set()).add(file_index)
    for aweme_id, item in payloads.items():
        aweme_id = str(item.get("aweme_id") or "")
        if not aweme_id:
            raise ValueError("扫描结果缺少 aweme_id")
        work, created = ensure_work_sync(db, aweme_id, author.id)
        was_known = not created
        if work.is_excluded:
            continue
        apply_work_payload(
            db, work, item, preserve_existing=not created,
            source="douyin_story" if item.get("is_story") else "douyin_web",
        )
        affected_author_ids.add(work.author_id)
        if created:
            persisted_works += 1
            persisted_aweme_ids.append(aweme_id)
        elif work.author_id != author.id:
            logger.warning("扫描作品已属于其他作者，复用原记录: aweme_id=%s, scanned_author_id=%s, stored_author_id=%s",
                           aweme_id, author.id, work.author_id)

        matches, _ = work_matches_archive_rules(work, archive_rules)
        if not matches:
            filtered_works += 1
            continue

        file_indices = [0] if work.work_type == "video" else list(range(work.image_count))
        for file_index in file_indices:
            if file_index in work.excluded_file_indices or file_index in existing_indices.get(work.id, set()):
                continue
            task, action = ensure_download_task_sync(
                db, work.id, file_index, archive_rule_snapshot=archive_snapshot,
                reuse_failed=False,
            )
            if action == "created":
                task_ids.append(task.id)
                work.is_downloaded = False
                restored_tasks += int(was_known)

    for owner_id in sorted(affected_author_ids):
        recalc_author_counts_sync(db, db.get(Author, owner_id))
    db.commit()

    from app.services.download_lifecycle import dispatch_douyin_tasks
    dispatch_stats = dispatch_douyin_tasks(
        task_ids,
        deferred_until={},
        apply_fn=download_single_file.apply_async,
    )
    db.commit()
    return {
        "persisted_works": persisted_works,
        "persisted_aweme_ids": persisted_aweme_ids,
        "restored_tasks": restored_tasks,
        "file_tasks": dispatch_stats["dispatched"] + dispatch_stats["deferred"],
        "filtered_works": filtered_works,
        "missing_id": dispatch_stats["missing_id"],
        "celery_task_ids": dispatch_stats["celery_task_ids"],
    }


def _story_author_uid(author: Author, source: DouyinSource, stories: DouyinStories) -> str:
    if author.douyin_uid:
        return author.douyin_uid
    profile = source.fetch_profile(author.sec_uid, deadline=stories.deadline)
    return profile.get("douyin_uid") or stories.fetch_author_uid(author.sec_uid)


@celery_app.task(bind=True, name="app.tasks.download_tasks.check_douyin_stories",
                 soft_time_limit=1080, time_limit=1140)
def check_douyin_stories(self, author_id: int | None = None, *, force: bool = False):
    """Check time-limited media independently of the ordinary work cadence."""
    deadline = time.monotonic() + 17 * 60
    manual_check = force and author_id is not None
    db = get_sync_db()
    token = uuid4().hex
    acquired = False
    checked = found = queued = warnings = 0
    try:
        runtime = get_runtime_config_sync(db)
        if not runtime["douyin_story_enabled"] or (not manual_check and not runtime["auto_check_enabled"]):
            return {"skipped": True, "reason": "disabled"}
        if _deployment_in_progress() or get_active_douyin_risk_state_sync()["active"]:
            return {"skipped": True, "reason": "paused"}
        acquired = bool(redis_client.redis_client.set(SUBSCRIPTION_CHECK_LOCK_KEY, token, nx=True, ex=1200))
        if not acquired:
            if not manual_check:
                raise self.retry(countdown=20, max_retries=120)
            return {"skipped": True, "reason": "subscription_in_progress"}
        query = select(Author.id)
        if not manual_check:
            query = query.where(Author.is_subscribed.is_(True))
        if author_id is not None:
            query = query.where(Author.id == author_id)
        author_ids = db.scalars(query.order_by(
            Author.last_story_check_at.is_(None).desc(), Author.last_story_check_at.asc(), Author.id,
        )).all()
        if not author_ids:
            return {"checked": 0, "found": 0, "queued": 0, "warnings": 0}
        context = get_request_context_sync(db)
        source = build_douyin_source(context.cookie, runtime_config=runtime, request_context=context)
        with DouyinStories(context, delay=runtime["douyin_request_delay"], deadline=deadline) as stories:
            for current_id in author_ids:
                if _deployment_in_progress() or time.monotonic() >= deadline:
                    break
                if _author_is_being_deleted(current_id, "check_douyin_stories"):
                    continue
                author = db.get(Author, current_id, populate_existing=True)
                if author is None or (not manual_check and not author.is_subscribed):
                    continue
                try:
                    def known_ids(ids):
                        return set(db.scalars(select(Work.aweme_id).where(
                            Work.aweme_id.in_(ids), Work.is_story.is_(True),
                        ))) if ids else set()

                    uid = _story_author_uid(author, source, stories)
                    scan = stories.list_active(author.sec_uid, uid=uid, known_ids=known_ids)
                    payloads = [payload for item in scan.items.values()
                                if (payload := source.normalize_story(item, author.sec_uid))]
                    if _author_is_being_deleted(author.id, "check_douyin_stories:before_queue"):
                        db.rollback()
                        continue
                    author = db.get(Author, current_id, populate_existing=True)
                    if author is None or (not manual_check and not author.is_subscribed):
                        continue
                    if payloads:
                        result = _queue_scanned_works(db, author, payloads)
                        queued += result["file_tasks"]
                    author.douyin_uid = uid
                    author.last_story_check_at = datetime.now()
                    db.commit()
                    checked += 1
                    found += len(scan.items)
                    if scan.warning:
                        warnings += 1
                        redis_client.append_activity_log("warning", "task", f"日常列表未查完 · {author.nickname or author.id}", scan.warning)
                    if len(payloads) < len(scan.items):
                        warnings += 1
                        redis_client.append_activity_log(
                            "warning", "task", f"日常缺少下载地址 · {author.nickname or author.id}",
                            f"{len(scan.items) - len(payloads)} 条日常未返回可用媒体地址",
                        )
                    if scan.stop:
                        break
                except StoryRequestError as error:
                    author.last_story_check_at = datetime.now()
                    db.commit()
                    warnings += 1
                    redis_client.append_activity_log("warning", "task", f"日常检查失败 · {author.nickname or author.id}", str(error))
                    if error.stop:
                        break
                except DouyinScanDeadlineExceeded:
                    break
    except (StoryRequestError, DouyinRequestError) as error:
        warnings += 1
        message = str(error) if isinstance(error, StoryRequestError) else "请检查设置中的抖音账号状态"
        redis_client.append_activity_log("warning", "task", "日常检查未启动", message)
    finally:
        if acquired:
            _release_subscription_lock(token)
        db.close()
    redis_client.append_activity_log(
        "warning" if warnings else "info", "task", "抖音日常检查结束",
        f"已检查 {checked} 位作者，发现 {found} 条日常，提交 {queued} 个文件任务，{warnings} 个提示",
    )
    return {"checked": checked, "found": found, "queued": queued, "warnings": warnings}


def _refresh_work_assets(work, author, source, context, runtime):
    if not work.is_story:
        return source.refresh_assets(work.aweme_id)
    delay = runtime["douyin_request_delay"]
    with DouyinStories(
        context, delay=delay, deadline=time.monotonic() + max(35, 2 * delay + 30),
    ) as stories:
        uid = _story_author_uid(author, source, stories)
        scan = stories.list_active(author.sec_uid, uid=uid, target=work.aweme_id)
    item = scan.items.get(work.aweme_id)
    if item is None:
        raise StoryRequestError(scan.warning or "该日常已过期或对当前账号不可见")
    payload = source.normalize_story(item, author.sec_uid)
    if payload is None:
        raise StoryRequestError("抖音未返回该日常的可用媒体地址")
    author.douyin_uid = uid
    return payload


def sync_author_profile(author: Author, source: DouyinSource) -> dict:
    """同步作者基础资料，和订阅检查共用同一轮风控节奏。"""
    profile = source.fetch_profile(author.sec_uid)
    old_nickname = author.nickname
    old_avatar = author.avatar_url
    old_share_url = author.share_url
    old_last_error = author.last_error

    nickname = profile.get("nickname")
    avatar_url = profile.get("avatar_url")
    profile_url = profile.get("profile_url") or build_author_profile_url(author.sec_uid)
    account_status = profile.get("account_status", "active")
    account_status_label = profile.get("account_status_label", "正常")
    account_status_detail = profile.get("account_status_detail")
    if profile.get("douyin_uid"):
        author.douyin_uid = profile["douyin_uid"]

    if nickname and account_status == "active":
        author.nickname = nickname
    elif nickname and not author.nickname:
        author.nickname = nickname

    if avatar_url and account_status == "active":
        author.avatar_url = source.updated_avatar_url(author.id, author.avatar_url, avatar_url)
        try:
            source.cache_author_avatar(author.id, author.avatar_url)
        except Exception as exc:
            logger.warning("缓存作者头像失败 author_id=%s: %s", author.id, exc)
    if profile_url:
        author.share_url = profile_url

    if account_status in TERMINAL_AUTHOR_ACCOUNT_STATUSES:
        author.last_error = build_author_account_status_marker(
            account_status,
            account_status_label,
            account_status_detail,
        )
    elif account_status == "active":
        author.last_error = None

    avatar_changed = douyin_avatar_asset(old_avatar) != douyin_avatar_asset(author.avatar_url)
    changed = (
        (old_nickname != author.nickname)
        or avatar_changed
        or (old_share_url != author.share_url)
        or (old_last_error != author.last_error)
    )
    return {
        "changed": changed,
        "nickname": author.nickname,
        "avatar_url": author.avatar_url,
        "old_nickname": old_nickname,
        "old_avatar_url": old_avatar,
        "avatar_changed": avatar_changed,
        "account_status": account_status,
        "account_status_label": account_status_label,
        "account_status_detail": account_status_detail,
    }


def record_author_profile_history(db: Session, author: Author, profile_result: dict, *, source: str = "profile_sync") -> int:
    """把本次真实发生的昵称/头像变化追加到历史，不覆盖旧记录。"""
    changes = 0
    pairs = (
        ("nickname", profile_result.get("old_nickname"), author.nickname),
        ("avatar", profile_result.get("old_avatar_url"), author.avatar_url),
    )
    for field_name, old_value, new_value in pairs:
        if field_name == "avatar" and not profile_result.get("avatar_changed", True):
            continue
        if old_value and new_value and old_value != new_value:
            db.add(AuthorProfileHistory(
                author_id=author.id,
                field_name=field_name,
                source=source,
                old_value=old_value,
                new_value=new_value,
            ))
            changes += 1
    return changes


@celery_app.task(bind=True, base=FencedDownloadTask, name="app.tasks.download_tasks.download_single_file")
def download_single_file(
    self,
    task_id: int,
    risk_retry_attempt: int = 0,
    force_refresh: bool = False,
):
    """
    下载单个文件的 Celery 任务
    
    Args:
        task_id: 数据库中的 DownloadTask ID
    """
    # ---- 顶层安全防护：任何异常都不能让 Worker 进程崩溃 ----
    try:
        with global_download_slot(getattr(self.request, "id", None) or task_id):
            return _download_single_file_impl(
                self,
                task_id,
                risk_retry_attempt=risk_retry_attempt,
                force_refresh=force_refresh,
            )
    except Exception as e:
        if isinstance(e, StaleDownloadAttempt):
            return {"success": False, "superseded": True}
        if isinstance(e, CoordinationUnavailable):
            db = get_sync_db()
            try:
                task = lock_task_graph_sync(db, task_id)
                if not task or task.celery_task_id != self.request.id or task.status not in {"pending", "downloading"}:
                    db.rollback()
                    return {"success": False, "superseded": True}
                effective_risk_retry = max(int(task.risk_retry_attempt or 0), int(risk_retry_attempt or 0))
                effective_force_refresh = bool(task.force_refresh) or bool(force_refresh)
                task.risk_retry_attempt = effective_risk_retry
                task.force_refresh = effective_force_refresh
                if task.pause_requested:
                    task.status = "paused"
                    task.pause_requested = False
                    task.not_before = None
                    task.celery_task_id = None
                    task.started_at = None
                    db.commit()
                    try:
                        redis_client.invalidate_download_attempt(task_id, self.request.id)
                    except Exception:
                        pass
                    return {"success": False, "paused": True}
                task.status = "pending"
                task.celery_task_id = None
                task.started_at = None
                now_dt = datetime.now()
                if task.not_before is not None and task.not_before > now_dt:
                    # 保留已有更长的业务延期时间，绝不缩短为 30 秒。
                    countdown = max(30, int((task.not_before - now_dt).total_seconds()) + 1)
                else:
                    task.not_before = now_dt + timedelta(seconds=30)
                    countdown = 30
                task.error_message = "CoordinationUnavailable: 共享下载协调暂不可用，等待自动恢复"
                db.commit()
                try:
                    redis_client.invalidate_download_attempt(task_id, self.request.id)
                except Exception:
                    logger.warning("协调异常清理旧执行键失败，继续续投: task_id=%s", task_id)
                try:
                    download_single_file.apply_async(
                        args=[task_id],
                        kwargs={
                            "risk_retry_attempt": effective_risk_retry,
                            "force_refresh": effective_force_refresh,
                        },
                        countdown=countdown,
                        _allow_deferred=True,
                    )
                except Exception as requeue_exc:
                    logger.warning("协调异常续投失败，等待恢复器补投: task_id=%s err=%s", task_id, type(requeue_exc).__name__)
                return {"success": False, "deferred": True, "retry_after": countdown}
            finally:
                db.close()
        error_msg = f"{type(e).__name__}: {str(e)[:300]}"
        logger.error(f"任务 {task_id} 顶层异常: {error_msg}\n{traceback.format_exc()}")
        try:
            redis_client.append_activity_log("error", "task",
                f"❌ 任务异常: task_id={task_id}", error_msg)
        except Exception:
            pass
        # 尝试标记数据库中任务为 failed（先裁决暂停请求，避免顶层兜底覆盖已提交暂停）
        try:
            db = get_sync_db()
            task_obj = lock_task_graph_sync(db, task_id, refresh=True)
            if (task_obj and task_obj.status == "downloading"
                    and task_obj.celery_task_id == self.request.id):
                if task_obj.pause_requested or redis_client.is_attempt_paused(task_id, self.request.id):
                    task_obj.status = "paused"
                    task_obj.pause_requested = False
                    task_obj.not_before = None
                    task_obj.celery_task_id = None
                    task_obj.download_speed = 0
                    db.commit()
                    try:
                        redis_client.invalidate_download_attempt(task_id, self.request.id)
                    except Exception:
                        pass
                else:
                    task_obj.status = "failed"
                    task_obj.error_message = error_msg
                    task_obj.completed_at = datetime.now()
                    failed_work = db.get(Work, task_obj.work_id)
                    if failed_work:
                        refresh_work_download_state_sync(db, failed_work)
                        recalc_author_counts_sync(db, db.get(Author, failed_work.author_id))
                    db.commit()
            db.close()
        except Exception:
            pass


def _download_single_file_impl(
    self_task,
    task_id: int,
    risk_retry_attempt: int = 0,
    force_refresh: bool = False,
):
    """download_single_file 的实际实现"""
    work = author = None
    publication = None
    publication_marker = f"media-publication:{self_task.request.id}"
    commit_attempted = False
    file_path = None
    redis_client.append_activity_log("info", "task",
        f"⭐ download_single_file 启动", f"task_id={task_id}")
    db = get_sync_db()
    try:
        # 原子认领任务。队列消息被重复投递时，只有第一个进程能把 pending
        # 改为 downloading，其余消息直接结束，避免同一文件并发下载。
        now_claim = datetime.now()
        claimed = db.execute(
            update(DownloadTask)
            .where(
                DownloadTask.id == task_id,
                DownloadTask.status == "pending",
                DownloadTask.pause_requested.is_(False),
                or_(DownloadTask.not_before.is_(None), DownloadTask.not_before <= now_claim),
                DownloadTask.celery_task_id == self_task.request.id,
            )
            .values(
                status="downloading",
                not_before=None,
                download_speed=0,
                celery_task_id=self_task.request.id,
                started_at=now_claim,
            )
        )
        if claimed.rowcount != 1:
            db.rollback()
            row = db.execute(
                select(
                    DownloadTask.status, DownloadTask.not_before,
                    DownloadTask.pause_requested, DownloadTask.celery_task_id,
                    DownloadTask.risk_retry_attempt, DownloadTask.force_refresh,
                )
                .where(DownloadTask.id == task_id)
            ).first()
            if row is None:
                logger.error(f"任务 {task_id} 不存在")
                redis_client.append_activity_log("error", "task", f"任务不存在: task_id={task_id}")
                return {"success": False, "error": "任务不存在"}
            if row.status == "pending" and row.not_before is not None and row.not_before > now_claim:
                remaining = max(1, int((row.not_before - now_claim).total_seconds()) + 1)
                effective_risk_retry = int(row.risk_retry_attempt or 0)
                effective_force_refresh = bool(row.force_refresh)
                # 仅由当前令牌持有者按剩余延时可靠续投；重复/旧令牌提前消息直接忽略，严禁覆盖持久化状态。
                released = db.execute(
                    update(DownloadTask)
                    .where(
                        DownloadTask.id == task_id,
                        DownloadTask.status == "pending",
                        DownloadTask.celery_task_id == self_task.request.id,
                        DownloadTask.not_before > now_claim,
                    )
                    .values(celery_task_id=None)
                )
                if released.rowcount == 1:
                    db.commit()
                    try:
                        redis_client.invalidate_download_attempt(task_id, self_task.request.id)
                    except Exception:
                        logger.warning("提前延期消息清理旧执行键失败，继续按剩余时间续投: task_id=%s", task_id)
                    rescheduled = False
                    try:
                        download_single_file.apply_async(
                            args=[task_id],
                            kwargs={"risk_retry_attempt": effective_risk_retry, "force_refresh": effective_force_refresh},
                            countdown=remaining,
                            _allow_deferred=True,
                        )
                        rescheduled = True
                    except Exception as reschedule_exc:
                        logger.warning("提前延期消息续投失败，等待恢复器到期后补投: task_id=%s err=%s", task_id, type(reschedule_exc).__name__)
                else:
                    rescheduled = False
                    db.rollback()
                if rescheduled:
                    logger.info(f"任务 {task_id} 尚未到达延期时间 {row.not_before}，已安排剩余 {remaining}s 后重试")
                return {
                    "success": False,
                    "deferred": True,
                    "rescheduled": rescheduled,
                    "retry_after": remaining,
                    "status": row.status,
                }
            if row.status == "pending" and row.pause_requested:
                logger.info(f"任务 {task_id} 已请求暂停，跳过执行")
                return {"success": False, "paused": True, "status": row.status}
            logger.info(f"任务 {task_id} 当前状态为 {row.status}，跳过重复队列消息")
            return {"success": True, "skipped": True, "status": row.status}
        db.commit()

        bind_download_attempt(db, task_id, self_task.request.id)
        task = db.execute(
            select(DownloadTask).where(DownloadTask.id == task_id)
        ).scalar_one()

        if not task:
            logger.error(f"任务 {task_id} 不存在")
            redis_client.append_activity_log("error", "task", f"任务不存在: task_id={task_id}")
            return {"success": False, "error": "任务不存在"}

        # 以数据库持久化状态为权威：旧消息不能重置风控预算或丢弃强制刷新意图；
        # 若消息携带了更高的风控计数或 force_refresh=True，立即回写持久化防止中途崩溃丢失。
        persisted_risk_retry = int(task.risk_retry_attempt or 0)
        incoming_risk_retry = int(risk_retry_attempt or 0)
        risk_retry_attempt = max(persisted_risk_retry, incoming_risk_retry)
        force_refresh = bool(task.force_refresh) or bool(force_refresh)
        if risk_retry_attempt != persisted_risk_retry or force_refresh != bool(task.force_refresh):
            task.risk_retry_attempt = risk_retry_attempt
            task.force_refresh = force_refresh
            db.commit()

        logger.info(f"开始下载任务 {task_id}")
        redis_client.append_activity_log("info", "task", f"开始下载任务 {task_id}", f"work_id={task.work_id}, file_index={task.file_index}, status={task.status}")
        
        # 获取作品信息
        work = db.execute(
            select(Work).where(Work.id == task.work_id)
        ).scalar_one_or_none()

        if not work:
            logger.error(f"任务 {task_id} 关联的作品 {task.work_id} 不存在")
            task.status = "failed"
            task.error_message = "关联的作品不存在"
            db.commit()
            return {"success": False, "error": "作品不存在"}
        
        # 获取作者信息
        author = db.execute(
            select(Author).where(Author.id == work.author_id)
        ).scalar_one_or_none()

        if not author:
            logger.error(f"任务 {task_id} 关联的作者 {work.author_id} 不存在")
            task.status = "failed"
            task.error_message = "关联的作者不存在"
            db.commit()
            return {"success": False, "error": "作者不存在"}

        if _author_is_being_deleted(author.id, "download_single_file"):
            task.status = "cancelled"
            task.error_message = "作者正在删除"
            db.commit()
            return {"success": False, "deleted": True, "error": "作者正在删除"}

        if task.archive_rule_snapshot:
            archive_rules = deserialize_archive_rules(task.archive_rule_snapshot)
        else:
            # 兼容升级前已存在的任务：首次执行时固化当时的网页规则。
            archive_rules = get_archive_rules_sync(db)
            task.archive_rule_snapshot = serialize_archive_rules(archive_rules)
            db.commit()
        min_file_size, max_file_size = archive_size_limits(archive_rules)
        
        runtime_config = get_runtime_config_sync(db)

        # 采集和文件执行使用独立契约，任务不再直接操作下载器会话。
        request_context = get_request_context_sync(db)
        cookie = request_context.cookie
        source = build_douyin_source(
            cookie, settings.DOWNLOAD_DIR, runtime_config=runtime_config,
            request_context=request_context,
        )
        media = build_douyin_media_engine(
            cookie, settings.DOWNLOAD_DIR, runtime_config=runtime_config,
            request_context=request_context,
        )
        
        # 确定下载 URL 和文件路径
        if work.work_type == "video":
            url = work.video_url
            file_path = build_archive_file_path(
                settings.DOWNLOAD_DIR, archive_rules, author, work, task.file_index,
            )
        else:
            # 图集
            image_urls = work.image_urls
            live_photo_urls = work.live_photo_urls
            # 旧数据没有保存实况元数据。首次重下时主动刷新一次，避免静态封面 URL
            # 仍有效而跳过后面的“过期 URL 刷新”，继续误下成 JPG。
            if not force_refresh and len(live_photo_urls) != len(image_urls):
                try:
                    fresh = _refresh_work_assets(work, author, source, request_context, runtime_config)
                    refreshed_image_urls = payload_image_urls(fresh)
                    refreshed_live_photo_urls = payload_live_photo_urls(fresh)
                    if refreshed_image_urls:
                        image_urls = refreshed_image_urls
                        live_photo_urls = refreshed_live_photo_urls
                        work.image_urls = image_urls
                        work.image_count = len(image_urls)
                        work.live_photo_urls = live_photo_urls
                        db.commit()
                except Exception as exc:
                    logger.warning(
                        f"任务 {task_id} - 补全实况图片元数据失败，继续使用已有图片地址: {exc}"
                    )

            if task.file_index >= len(image_urls):
                task.status = "failed"
                task.error_message = "图片索引超出范围"
                db.commit()
                return {"success": False, "error": "图片索引超出范围"}
            
            live_photo_url = (
                live_photo_urls[task.file_index]
                if task.file_index < len(live_photo_urls)
                else None
            )
            url = live_photo_url or image_urls[task.file_index]
            file_path = build_archive_file_path(
                settings.DOWNLOAD_DIR,
                archive_rules,
                author,
                work,
                task.file_index,
                is_live_photo=bool(live_photo_url),
            )
        
        # URL 有效性检测：普通任务仅在直链过期时刷新；用户明确选择
        # “刷新链接后重试”时，由 Worker 强制刷新，Web 请求不再等待外部接口。
        try:
            probe_status = None if force_refresh else media.probe_status(url, timeout=10)
            if force_refresh or probe_status in (403, 404, 410):
                refresh_reason = "用户请求" if force_refresh else f"HTTP {probe_status}"
                logger.info(f"任务 {task_id} - {refresh_reason}刷新下载链接中...")
                fresh = _refresh_work_assets(work, author, source, request_context, runtime_config)
                if work.work_type == "video":
                    apply_work_payload(db, work, fresh, preserve_existing=True)
                    refreshed_video_url = latest_video_url(fresh)
                    if refreshed_video_url:
                        url = refreshed_video_url
                        work.video_url = refreshed_video_url
                else:
                    image_urls = payload_image_urls(fresh)
                    live_photo_urls = payload_live_photo_urls(fresh)
                    if image_urls and task.file_index < len(image_urls):
                        live_photo_url = (
                            live_photo_urls[task.file_index]
                            if task.file_index < len(live_photo_urls)
                            else None
                        )
                        url = live_photo_url or image_urls[task.file_index]
                        work.image_urls = image_urls
                        work.image_count = len(image_urls)
                        work.live_photo_urls = live_photo_urls
                        file_path = build_archive_file_path(
                            settings.DOWNLOAD_DIR,
                            archive_rules,
                            author,
                            work,
                            task.file_index,
                            is_live_photo=bool(live_photo_url),
                        )
                db.commit()
                logger.info(f"任务 {task_id} - URL 已刷新")
        except DouyinRequestError:
            # 已确认直链失效且刷新接口命中风控时，交给外层统一延期；不能继续
            # 使用已失效地址，否则会把可恢复的风控错误降级成普通 403 失败。
            raise
        except StoryRequestError:
            if force_refresh or probe_status in (403, 404, 410):
                raise
            logger.warning("任务 %s 暂时无法刷新日常媒体链接，继续使用已有地址", task_id)
        except Exception as e:
            logger.warning(f"任务 {task_id} - URL 有效性检测失败: {e}，使用原 URL 继续")

        task.file_path = file_path
        task.file_name = file_path.split("/")[-1].split("\\")[-1]
        db.commit()

        logger.info(f"任务 {task_id} - 下载文件: {task.file_name}")
        
        # 定义进度回调（节流：每 5 秒才写一次数据库，减少数据库压力）
        _last_db_commit = [time.time()]
        def progress_callback(downloaded, total, speed):
            now = time.time()
            if now - _last_db_commit[0] >= 5:
                progress_db = get_sync_db()
                try:
                    result = progress_db.execute(update(DownloadTask).where(
                        DownloadTask.id == task_id, DownloadTask.status == "downloading",
                        DownloadTask.celery_task_id == self_task.request.id,
                    ).values(downloaded_bytes=downloaded, total_bytes=total, download_speed=speed))
                    if result.rowcount != 1:
                        raise StaleDownloadAttempt("下载执行已被替换")
                    progress_db.commit()
                except StaleDownloadAttempt:
                    progress_db.rollback()
                    raise
                except Exception as commit_err:
                    logger.warning(f"任务 {task_id} 进度写入数据库失败: {commit_err}")
                    progress_db.rollback()
                finally:
                    progress_db.close()
                _last_db_commit[0] = now
        
        # 定义暂停检查（仅采纳绑定当前执行令牌的暂停信号，避免旧暂停误伤新执行）
        def check_pause():
            return (redis_client.is_attempt_paused(task_id, self_task.request.id)
                    or redis_client.redis_client.get(f"douyin:attempt:{task_id}") != self_task.request.id)
        
        # 执行下载
        lock_download_attempt(db, task_id, self_task.request.id)
        next_temp_path = build_download_attempt_path(file_path, self_task.request.id)
        stage_resume_handoff(db, task, next_temp_path)
        task.temp_file_path = next_temp_path
        db.commit()
        result = media.download(
            url=url,
            file_path=file_path,
            task_id=task_id,
            progress_callback=progress_callback,
            check_pause=check_pause,
            min_file_size=min_file_size,
            max_file_size=max_file_size,
            attempt_id=self_task.request.id,
            resume_path=None,
            defer_publish=True,
        )
        assert_download_coordination()
        lock_download_attempt(db, task_id, self_task.request.id)
        # 在发布与完成提交之前持有同一任务行锁再做最终暂停裁决：
        # 使用 populate_existing=True 刷新 ORM 实例，避免读到旧值或把 True->False 当作无变化漏写。
        # 暂停先提交则保留临时文件并禁止发布；发布先提交则 pause 收到 409。
        with db.no_autoflush:
            task = db.execute(
                select(DownloadTask)
                .where(DownloadTask.id == task_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalar_one()
        pause_latched = bool(task.pause_requested) or bool(
            redis_client.is_attempt_paused(task_id, self_task.request.id)
        )

        if result.get("paused") or pause_latched:
            task.status = "paused"
            task.pause_requested = False
            task.not_before = None
            task.download_speed = 0
            task.celery_task_id = None
            task.temp_file_path = result.get("temp_path") or task.temp_file_path
            task.downloaded_bytes = result.get("downloaded_bytes", task.downloaded_bytes or 0)
            task.total_bytes = result.get("total_bytes", task.total_bytes or 0)
            db.commit()
            try:
                redis_client.invalidate_download_attempt(task_id, self_task.request.id)
            except Exception:
                pass
            logger.info(f"任务 {task_id} 已暂停, 已下载: {task.downloaded_bytes}/{task.total_bytes}")
            return {"success": False, "paused": True}

        if result.get("filtered"):
            task.status = "skipped"
            task.force_refresh = False
            task.download_speed = 0
            task.error_message = result.get("error") or "文件大小不符合归档规则"
            task.completed_at = datetime.now()
            task.downloaded_bytes = 0
            task.total_bytes = result.get("total_bytes", 0)
            task.temp_file_path = None
            refresh_work_download_state_sync(db, work)
            recalc_author_counts_sync(db, author)
            db.commit()
            redis_client.delete_progress(task_id, self_task.request.id)
            redis_client.append_activity_log(
                "info", "task", f"归档规则已跳过: {task.file_name}",
                f"task_id={task_id}, reason={task.error_message}",
            )
            return {"success": True, "skipped": True, "reason": task.error_message}

        if result.get("success"):
            from app.services.archive_rules import build_metadata_sidecars
            from app.services.download_publication import publish_media, verify_publication_outcome
            sidecar_specs = build_metadata_sidecars(
                file_path, archive_rules, author, work, task.file_index,
            )
            resume_desc = result["temp_path"] + ".json"
            publication = publish_media(
                db,
                task_id,
                self_task.request.id,
                result["temp_path"],
                file_path,
                sidecars=sidecar_specs,
                resume_descriptor=resume_desc,
            )
            publication_marker = publication.marker_key
            publication.__enter__()
            task.temp_file_path = None
            task.status = "completed"
            task.force_refresh = False
            task.download_speed = 0
            task.completed_at = datetime.now()
            task.downloaded_bytes = result["downloaded_bytes"]
            task.total_bytes = result["total_bytes"]

            # 创建历史记录
            history = DownloadHistory(
                task_id=task.id,
                work_id=work.id,
                author_nickname=author.nickname,
                work_title=work.title,
                file_path=file_path,
                file_size=result["total_bytes"],
                download_duration=result.get("duration", 0)
            )
            db.add(history)

            # 只有作品的全部文件任务完成后才标记作品完成；作者计数按
            # 完整作品数重算，重试和多图下载都不会重复累加。
            refresh_work_download_state_sync(db, work)
            recalc_author_counts_sync(db, author)

            commit_attempted = True
            try:
                db.commit()
            except Exception as commit_exc:
                outcome = verify_publication_outcome(
                    task_id, self_task.request.id, publication_marker,
                    session_factory=get_sync_db,
                )
                if outcome is True:
                    # 事务实际上已提交（例如 after_commit 抛错），严禁报失败或二次写坏状态。
                    logger.warning(
                        "任务 %s 提交后回调异常但已独立核验完成，保留已完成结果: %s",
                        task_id, type(commit_exc).__name__,
                    )
                    try:
                        publication.finish_committed()
                    except Exception:
                        logger.warning("提交后清理媒体发布清单待后台恢复: task_id=%s", task_id)
                    publication = None
                    try:
                        redis_client.delete_progress(task_id, self_task.request.id)
                    except Exception:
                        pass
                    return {
                        "success": True,
                        "file_path": file_path,
                        "post_commit_warning": True,
                    }
                if outcome is None:
                    # 提交结果暂无法确认：显式结束上下文（禁止 GC 误回滚），保留清单与标记。
                    publication.finish_uncertain()
                    publication = None
                    return {
                        "success": False,
                        "uncertain": True,
                        "error": "提交结果暂无法确认，已保留恢复清单",
                    }
                # 明确未提交：交给外层异常处理安全回滚并记录明确失败返回。
                commit_attempted = False
                raise

            # db.commit() 已成功：严格隔离所有提交后副作用，绝不让 Redis/日志异常把成功改为 superseded/failed。
            try:
                publication.finish_committed()
            except Exception:
                logger.warning("提交后结算媒体发布清单待后台恢复: task_id=%s", task_id)
            publication = None
            try:
                redis_client.delete_progress(task_id, self_task.request.id)
            except Exception:
                logger.warning("提交后清理 Redis 进度失败（不影响已完成结果）: task_id=%s", task_id)
            try:
                logger.info(f"任务 {task_id} 下载成功: {task.file_name}, 大小: {result['total_bytes']} bytes")
                redis_client.append_activity_log("info", "task",
                    f"下载成功: {task.file_name}",
                    f"task_id={task_id}, size={result['total_bytes']} bytes")
            except Exception:
                pass
            return {"success": True, "file_path": file_path}
        else:
            error_msg = result.get("error", "未知错误")
            task.status = "failed"
            task.error_message = error_msg
            task.completed_at = datetime.now()
            task.retry_count = (task.retry_count or 0) + 1
            refresh_work_download_state_sync(db, work)
            recalc_author_counts_sync(db, author)
            db.commit()
            logger.error(f"任务 {task_id} 下载失败: {error_msg}, 重试次数: {task.retry_count}")
            redis_client.append_activity_log("error", "task",
                f"下载失败: task_id={task_id}",
                f"error={error_msg}, retry={task.retry_count}")
            _notify_event(
                "download_failure",
                "作品下载失败",
                f"任务 #{task_id} 下载失败：{str(error_msg)[:500]}",
                level="error",
                dedupe_key=f"download:{task_id}:{error_msg}",
            )
            return {"success": False, "error": error_msg}

    except CoordinationUnavailable:
        db.rollback()
        raise
    except StaleDownloadAttempt:
        db.rollback()
        return {"success": False, "superseded": True}
    except DouyinRequestError as e:
        db.rollback()
        lock_download_attempt(db, task_id, self_task.request.id)
        runtime_config = get_runtime_config_sync(db)
        auto_retry = bool(runtime_config.get("douyin_risk_auto_retry", settings.DOUYIN_RISK_AUTO_RETRY))
        retry_after = int(e.retry_after or runtime_config.get(
            "douyin_risk_cooldown_seconds", settings.DOUYIN_RISK_COOLDOWN_SECONDS
        )) + random.randint(3, 25)
        task = db.execute(
            select(DownloadTask)
            .where(DownloadTask.id == task_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if task:
            effective_risk_retry = max(int(task.risk_retry_attempt or 0), int(risk_retry_attempt or 0))
            effective_force_refresh = bool(task.force_refresh) or bool(force_refresh)
            task.risk_retry_attempt = effective_risk_retry
            task.force_refresh = effective_force_refresh
        else:
            effective_risk_retry = int(risk_retry_attempt or 0)
            effective_force_refresh = bool(force_refresh)
        if task and (task.pause_requested or redis_client.is_attempt_paused(task_id, self_task.request.id)):
            task.status = "paused"
            task.pause_requested = False
            task.not_before = None
            task.celery_task_id = None
            task.download_speed = 0
            db.commit()
            try:
                redis_client.invalidate_download_attempt(task_id, self_task.request.id)
            except Exception:
                pass
            return {"success": False, "paused": True}
        if task and e.code == "session_changed":
            # 旧账号响应被拒绝：立即放回待下载以由新账号重取，不触发冷却延期也不消耗风控重试次数。
            task.status = "pending"
            task.not_before = None
            task.celery_task_id = None
            task.started_at = None
            task.error_message = None
            db.commit()
            try:
                redis_client.invalidate_download_attempt(task_id, self_task.request.id)
            except Exception:
                logger.warning("session_changed 清理旧执行键失败，继续重投: task_id=%s", task_id)
            try:
                download_single_file.apply_async(
                    args=[task_id],
                    kwargs={"risk_retry_attempt": effective_risk_retry, "force_refresh": effective_force_refresh},
                )
            except Exception as requeue_exc:
                logger.warning("session_changed 重投失败，等待恢复器补投: task_id=%s err=%s", task_id, type(requeue_exc).__name__)
            return {"success": False, "session_changed": True}
        if task and e.code in {"argus_blocked", "rate_limited"} and auto_retry and effective_risk_retry < 1:
            next_risk_retry = effective_risk_retry + 1
            task.status = "pending"
            task.celery_task_id = None
            task.risk_retry_attempt = next_risk_retry
            task.force_refresh = effective_force_refresh
            task.not_before = datetime.now() + timedelta(seconds=retry_after)
            task.error_message = f"{e.user_message} 系统将在约 {retry_after} 秒后自动恢复一次。"
            db.commit()
            try:
                redis_client.invalidate_download_attempt(task_id, self_task.request.id)
            except Exception:
                pass
            try:
                queued = download_single_file.apply_async(
                    args=[task_id],
                    kwargs={"risk_retry_attempt": next_risk_retry, "force_refresh": effective_force_refresh},
                    countdown=retry_after,
                    _allow_deferred=True,
                )
            except Exception as requeue_exc:
                logger.warning("风控延期续投失败，已持久化状态等待恢复器补投: task_id=%s err=%s", task_id, type(requeue_exc).__name__)
            redis_client.append_activity_log(
                "warning", "task", "下载任务因抖音风控延期",
                f"task_id={task_id}, code={e.code}, retry_after={retry_after}",
            )
            return {"success": False, "deferred": True, "retry_after": retry_after, "error": e.user_message}
        if task:
            task.status = "failed"
            task.error_message = f"{e.user_message} {e.action}"
            task.retry_count = (task.retry_count or 0) + 1
            task.completed_at = datetime.now()
            refresh_work_download_state_sync(db, work)
            recalc_author_counts_sync(db, author)
            db.commit()
        redis_client.append_activity_log(
            "error", "task", "抖音请求失败，已停止自动恢复",
            f"task_id={task_id}, code={e.code}, action={e.action}",
        )
        _notify_event(
            "douyin_risk",
            "抖音请求保护已触发",
            f"任务 #{task_id}：{e.user_message} {e.action}",
            level="warning",
            dedupe_key=f"risk:{e.code}:{task_id}",
        )
        return {"success": False, "error": e.user_message, "error_code": e.code}
    except Exception as e:
        # 记录详细的错误信息和堆栈跟踪
        error_trace = traceback.format_exc()
        logger.error(f"任务 {task_id} 发生异常:\n{error_trace}")
        redis_client.append_activity_log("error", "task",
            f"❌ 任务异常: task_id={task_id}",
            f"{type(e).__name__}: {str(e)[:200]}")

        # 更新任务状态（先裁决暂停请求，避免普通异常覆盖已提交的暂停）
        if publication is not None:
            try:
                publication.__exit__(type(e), e, e.__traceback__)
            except Exception:
                logger.exception("媒体发布回滚清理未完成，持久化清单将在恢复器重试 task_id=%s", task_id)
            publication = None
        try:
            db.rollback()  # 先回滚可能存在的脏事务
            lock_download_attempt(db, task_id, self_task.request.id)
            task = db.execute(
                select(DownloadTask)
                .where(DownloadTask.id == task_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
            if task and (task.pause_requested or redis_client.is_attempt_paused(task_id, self_task.request.id)):
                task.status = "paused"
                task.pause_requested = False
                task.not_before = None
                task.celery_task_id = None
                task.download_speed = 0
                db.commit()
                try:
                    redis_client.invalidate_download_attempt(task_id, self_task.request.id)
                except Exception:
                    pass
                return {"success": False, "paused": True}
            if task:
                task.status = "failed"
                task.error_message = f"{type(e).__name__}: {str(e)[:200]}"
                task.retry_count = (task.retry_count or 0) + 1
                task.completed_at = datetime.now()
                refresh_work_download_state_sync(db, work)
                recalc_author_counts_sync(db, author)
                db.commit()
        except StaleDownloadAttempt:
            db.rollback()
            return {"success": False, "superseded": True}
        except Exception as db_error:
            logger.error(f"更新任务 {task_id} 失败状态时出错: {db_error}")
        _notify_event(
            "download_failure",
            "下载任务异常",
            f"任务 #{task_id}：{type(e).__name__}: {str(e)[:500]}",
            level="error",
            dedupe_key=f"download-exception:{task_id}:{type(e).__name__}:{str(e)[:100]}",
        )
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}
    finally:
        if 'publication' in locals() and publication is not None:
            try:
                publication.__exit__(RuntimeError, RuntimeError("发布未完成"), None)
            except Exception:
                logger.exception("媒体发布恢复未完成，持久化清单将在启动时恢复 task_id=%s", task_id)
        try:
            db.close()
        except Exception:
            pass


@celery_app.task(name="app.tasks.download_tasks.refresh_retry_failed_downloads")
def refresh_retry_failed_downloads():
    """在 Worker 内批量重置失败任务并强制刷新链接，避免阻塞 Web 请求。"""
    db = get_sync_db()
    try:
        agg = {"dispatched": 0, "deferred": 0, "skipped_stale": 0, "failed": 0}
        last_id = 0
        while True:
            failed_tasks = db.execute(
                select(DownloadTask)
                .where(DownloadTask.status.in_(("failed", "cancelled")), DownloadTask.id > last_id)
                .order_by(DownloadTask.id)
                .limit(500)
                .execution_options(populate_existing=True)
            ).scalars().all()
            if not failed_tasks:
                break

            task_ids = [task.id for task in failed_tasks]
            last_id = max(task_ids)
            lock_works_sync(db, [task.work_id for task in failed_tasks])
            failed_tasks = db.execute(select(DownloadTask).where(
                DownloadTask.id.in_(task_ids), DownloadTask.status.in_(("failed", "cancelled")),
            ).order_by(DownloadTask.id).with_for_update().execution_options(populate_existing=True)).scalars().all()
            task_ids = [task.id for task in failed_tasks]
            deferred_until_map = {}
            old_tokens = {}
            for task in failed_tasks:
                old_tokens[task.id] = task.celery_task_id
                prepare_download_retry(task, reset_risk_retry=True, force_refresh=True)
                deferred_until_map[task.id] = task.not_before
            db.commit()

            for task_id in task_ids:
                old_token = old_tokens.get(task_id)
                if not old_token:
                    # 无旧令牌时禁止在释放行锁后无条件删除进度，以免误删新执行进度。
                    continue
                try:
                    redis_client.delete_progress(task_id, old_token)
                except Exception:
                    logger.warning("刷新重试前清理旧进度失败，继续投递: task_id=%s", task_id, exc_info=True)
            from app.services.download_lifecycle import dispatch_douyin_tasks
            dispatch_stats = dispatch_douyin_tasks(
                task_ids,
                force_refresh=True,
                deferred_until=deferred_until_map,
                apply_fn=download_single_file.apply_async,
            )
            for key in agg:
                agg[key] += dispatch_stats[key]
        total = agg["dispatched"] + agg["deferred"]
        redis_client.append_activity_log(
            "info", "task", f"已提交 {total} 个后台刷新重试任务",
            f"dispatched={agg['dispatched']}, deferred={agg['deferred']}, "
            f"skipped_stale={agg['skipped_stale']}, failed={agg['failed']}",
        )
        return {"success": True, "count": total, **agg}
    except Exception:
        db.rollback()
        logger.exception("批量刷新失败任务入队异常")
        raise
    finally:
        db.close()


@celery_app.task(bind=True, name="app.tasks.download_tasks.download_author_works")
def download_author_works(self, author_id: int, start_index: int = 1,
                          download_new_only: bool = False, risk_retry_attempt: int = 0):
    """
    下载作者所有作品
    
    Args:
        author_id: 作者ID
        start_index: 起始作品序号
        download_new_only: 是否只下载新作品
    """
    db = get_sync_db()
    
    try:
        # 获取作者信息
        author = db.execute(
            select(Author).where(Author.id == author_id)
        ).scalar_one_or_none()
        
        if not author:
            logger.error(f"下载作者作品失败: 作者ID {author_id} 不存在")
            redis_client.append_activity_log("error", "task", f"作者不存在: author_id={author_id}")
            return {"success": False, "error": "作者不存在"}

        if _author_is_being_deleted(author_id, "download_author_works:start"):
            return {"success": False, "deleted": True, "error": "作者正在删除"}
        
        logger.info(f"开始获取作者 {author.nickname}(ID:{author_id}) 的作品列表")
        redis_client.append_activity_log("info", "task",
            f"⭐ download_author_works 启动: {author.nickname}",
            f"author_id={author_id}, sec_uid={author.sec_uid}, start_index={start_index}, download_new_only={download_new_only}")
        
        runtime_config = get_runtime_config_sync(db)

        # 获取 Cookie 并创建下载器
        request_context = get_request_context_sync(db)
        cookie = request_context.cookie
        redis_client.append_activity_log("debug", "task",
            f"Cookie 状态: {'\u5df2配置(' + str(len(cookie)) + '字符)' if cookie else '\u672a配置'}")
        source = build_douyin_source(
            cookie, settings.DOWNLOAD_DIR, runtime_config=runtime_config,
            request_context=request_context,
        )

        try:
            profile_result = sync_author_profile(author, source)
            record_author_profile_history(db, author, profile_result)
            if profile_result.get("changed"):
                redis_client.append_activity_log(
                    "info",
                    "task",
                    f"作者资料已同步: {author.nickname}",
                    f"author_id={author_id}",
                )

            if profile_result.get("account_status") in TERMINAL_AUTHOR_ACCOUNT_STATUSES:
                # 账号异常：仅标注(marker 已由 sync_author_profile 写入)，保留订阅状态与
                # 头像/昵称/作品等历史数据，是否退订由用户手动决定。
                author.last_check_time = datetime.now()
                db.commit()
                redis_client.append_activity_log(
                    "warning",
                    "task",
                    f"作者账号状态异常，已跳过拉取（仅标注、未退订）: {author.nickname or f'作者{author_id}'}",
                    f"author_id={author_id}, status={profile_result.get('account_status_label')}, detail={profile_result.get('account_status_detail') or ''}",
                )
                return {
                    "success": True,
                    "skipped": True,
                    "reason": profile_result.get("account_status"),
                    "status_label": profile_result.get("account_status_label"),
                }
        except Exception as profile_error:
            db.rollback()
            logger.warning(f"作者 {author_id} 资料同步失败，继续作品拉取: {profile_error}")
        
        # 获取作品列表（直接传入 sec_uid，避免冗余请求触发限流）
        redis_client.append_activity_log("info", "task",
            f"正在调用抖音 API 获取作品列表...",
            f"sec_uid={author.sec_uid}")
        scan_result = _collect_author_works(
            source,
            author,
            db,
            runtime_config,
            incremental=download_new_only,
        )
        work_list = scan_result["items"]
        scan_metrics = scan_result["metrics"]
        redis_client.append_activity_log("info", "task",
            f"获取到 {len(work_list)} 个作品: {author.nickname}",
            f"author_id={author_id}, mode={scan_metrics['mode']}, "
            f"pages={scan_metrics['pages_requested']}, stop={scan_metrics['stop_reason']}, "
            f"known_hits={scan_metrics['known_hits']}")

        if _author_is_being_deleted(author_id, "download_author_works:before_create"):
            db.rollback()
            return {"success": False, "deleted": True, "error": "作者正在删除"}
        
        if not work_list:
            logger.warning(f"作者 {author.nickname}(ID:{author_id}) 获取到的作品列表为空，可能是 Cookie 过期或被限流")
            redis_client.append_activity_log("warning", "task",
                f"作品列表为空: {author.nickname}",
                "可能原因: Cookie过期、被限流、或作者无作品")
        
        prepare_work_batch_sync(db, [item["aweme_id"] for item in work_list[start_index - 1:]], [author_id])
        # 更新作者信息
        if work_list:
            author.last_check_time = datetime.now()
            if scan_metrics["mode"] == "full":
                author.last_full_reconcile_at = author.last_check_time
            latest_work = _select_latest_work(work_list)
            if latest_work:
                author.last_aweme_id = latest_work.get("aweme_id")
        
        # 清除之前的错误信息（终止态标记已在资料同步阶段处理）
        if not parse_author_account_status_marker(author.last_error):
            author.last_error = None
        
        created_tasks = []
        reused_tasks = []
        deferred_until_map = {}
        filtered_works = 0
        archive_rules = get_archive_rules_sync(db)
        archive_snapshot = serialize_archive_rules(archive_rules)
        affected_author_ids = {author_id}
        
        # 处理每个作品
        for idx, item in enumerate(work_list[start_index - 1:], start=start_index):
            if _author_is_being_deleted(author_id, "download_author_works:building_tasks"):
                db.rollback()
                return {"success": False, "deleted": True, "error": "作者正在删除"}

            aweme_id = item["aweme_id"]
            
            work, created = ensure_work_sync(db, aweme_id, author_id)
            if work.is_excluded:
                continue
            apply_work_payload(db, work, item, preserve_existing=not created)
            affected_author_ids.add(work.author_id)
            if not created and download_new_only:
                continue

            matches, reason = work_matches_archive_rules(work, archive_rules)
            if not matches:
                filtered_works += 1
                logger.info(f"作品 {work.aweme_id} 被归档规则跳过: {reason}")
                continue
            
            # 创建或重用下载任务
            if work.work_type == "video":
                # 视频也有文件索引 0；失败任务被用户删除后不能自动重新创建。
                if 0 in work.excluded_file_indices:
                    continue
                task, action = ensure_download_task_sync(
                    db, work.id, 0, archive_rule_snapshot=archive_snapshot,
                )
                if action == "created":
                    created_tasks.append(task.id)
                    deferred_until_map[task.id] = task.not_before
                elif action == "reused":
                    reused_tasks.append(task.id)
                    deferred_until_map[task.id] = task.not_before
                if action != "existing":
                    work.is_downloaded = False
            else:
                # 图集：每张图片一个任务
                excluded_indices = set(work.excluded_file_indices)
                for img_idx in range(work.image_count):
                    # 跳过用户单独删除的图集文件，避免重新下载
                    if img_idx in excluded_indices:
                        continue
                    task, action = ensure_download_task_sync(
                        db, work.id, img_idx, archive_rule_snapshot=archive_snapshot,
                    )
                    if action == "created":
                        created_tasks.append(task.id)
                        deferred_until_map[task.id] = task.not_before
                    elif action == "reused":
                        reused_tasks.append(task.id)
                        deferred_until_map[task.id] = task.not_before
                    if action != "existing":
                        work.is_downloaded = False
            
            # 数据库写入批次不执行网络节流或睡眠，尽快释放父记录锁。

        if _author_is_being_deleted(author_id, "download_author_works:before_commit"):
            db.rollback()
            return {"success": False, "deleted": True, "error": "作者正在删除"}

        for owner_id in sorted(affected_author_ids):
            recalc_author_counts_sync(db, db.get(Author, owner_id))
        db.commit()
        
        # 触发所有下载任务（新建的 + 重用的）
        all_task_ids = created_tasks + reused_tasks
        redis_client.append_activity_log("info", "task",
            f"准备分发 {len(all_task_ids)} 个文件下载任务: {author.nickname}",
            f"task_ids={all_task_ids[:20]}{'...' if len(all_task_ids) > 20 else ''}")

        if _author_is_being_deleted(author_id, "download_author_works:before_dispatch"):
            return {"success": False, "deleted": True, "error": "作者正在删除"}

        from app.services.download_lifecycle import dispatch_douyin_tasks
        dispatch_stats = dispatch_douyin_tasks(
            all_task_ids,
            deferred_until=deferred_until_map,
            apply_fn=download_single_file.apply_async,
        )
        submitted_count = dispatch_stats["dispatched"] + dispatch_stats["deferred"]
        db.commit()
        
        logger.info(f"作者 {author.nickname}(ID:{author_id}) 作品处理完成: "
                     f"总作品 {len(work_list)}, 新建任务 {len(created_tasks)}, "
                     f"重用任务 {len(reused_tasks)}, 规则过滤 {filtered_works}, "
                     f"投递 {dispatch_stats}")
        redis_client.append_activity_log("info", "task",
            f"✅ 作品处理完成: {author.nickname}",
            f"总作品={len(work_list)}, 新建={len(created_tasks)}, 重用={len(reused_tasks)}, "
            f"规则过滤={filtered_works}, 下载分发={submitted_count}, "
            f"延期={dispatch_stats['deferred']}, 跳过={dispatch_stats['skipped_stale']}, "
            f"失败={dispatch_stats['failed']}")
        
        return {
            "success": True,
            "total_works": len(work_list),
            "created_tasks": len(created_tasks),
            "reused_tasks": len(reused_tasks),
            "filtered_works": filtered_works,
            "task_ids": all_task_ids,
            **dispatch_stats,
        }

    except DouyinRequestError as e:
        db.rollback()
        runtime_config = get_runtime_config_sync(db)
        auto_retry = bool(runtime_config.get("douyin_risk_auto_retry", settings.DOUYIN_RISK_AUTO_RETRY))
        retry_after = int(e.retry_after or runtime_config.get(
            "douyin_risk_cooldown_seconds", settings.DOUYIN_RISK_COOLDOWN_SECONDS
        )) + random.randint(3, 25)
        author = db.execute(select(Author).where(Author.id == author_id)).scalar_one_or_none()
        if e.code == "session_changed":
            redis_client.append_activity_log(
                "info", "task", "抖音账号已切换，跳过旧会话拉取结果",
                f"author_id={author_id}",
            )
            return {"success": False, "session_changed": True, "error_code": e.code}
        if e.code in {"argus_blocked", "rate_limited"} and auto_retry and risk_retry_attempt < 1:
            if author:
                author.last_error = f"{e.user_message} 系统将在约 {retry_after} 秒后自动恢复一次。"
                db.commit()
            download_author_works.apply_async(
                args=[author_id, start_index, download_new_only],
                kwargs={"risk_retry_attempt": 1}, countdown=retry_after,
            )
            redis_client.append_activity_log(
                "warning", "task", "作者作品拉取因抖音风控延期",
                f"author_id={author_id}, code={e.code}, retry_after={retry_after}",
            )
            return {"success": False, "deferred": True, "retry_after": retry_after, "error": e.user_message}
        if author:
            author.last_error = f"{e.user_message} {e.action}"
            db.commit()
        redis_client.append_activity_log(
            "error", "task", "作者作品拉取已停止自动恢复",
            f"author_id={author_id}, code={e.code}, action={e.action}",
        )
        return {"success": False, "error": e.user_message, "error_code": e.code}
    except Exception as e:
        error_msg = f"{type(e).__name__}: {str(e)[:200]}"
        db.rollback()
        logger.error(f"下载作者 {author_id} 作品时出错: {error_msg}\n{traceback.format_exc()}")
        redis_client.append_activity_log("error", "task",
            f"下载作者作品失败: author_id={author_id}",
            error_msg)
        # 将错误记录到 Author，以便前端展示
        try:
            author = db.execute(
                select(Author).where(Author.id == author_id)
            ).scalar_one_or_none()
            if author:
                author.last_error = error_msg
                db.commit()
            else:
                db.rollback()
        except Exception:
            db.rollback()
        return {"success": False, "error": error_msg}
    finally:
        db.close()


@celery_app.task(bind=True, name="app.tasks.download_tasks.check_subscriptions")
def check_subscriptions(self, force: bool = False, risk_retry_attempt: int = 0,
                        author_ids: list[int] | None = None,
                        cycle_id: str | None = None,
                        cycle_total: int = 0,
                        cycle_checked: int = 0,
                        cycle_new_works: int = 0,
                        full_reconcile: bool = False):
    """
    检查所有订阅的作者是否有新作品
    
    定时任务，由 Celery Beat 调度执行
    """
    # 留出报告提交和续检调度时间，不能等到 Celery 的 25 分钟软中断
    # 才尝试收尾；信号可能在数据库提交或请求间隔期间抵达。
    round_deadline = time.monotonic() + 18 * 60
    db = get_sync_db()
    report = None
    lock_token = str(getattr(getattr(self, "request", None), "id", None) or uuid4().hex)
    lock_acquired = False
    
    try:
        runtime_config = get_runtime_config_sync(db)
        # 维护暂停的人工检查也是已接受的工作，恢复其 force/full_reconcile 意图后
        # 再判断自动检查开关，避免把人工请求静默降级成普通周期扫描。
        if not author_ids and not full_reconcile:
            saved_cycle = _load_subscription_cycle_state(db)
            saved_remaining = saved_cycle.get("remaining_author_ids") or []
            if saved_cycle.get("active") and saved_remaining:
                author_ids = [int(author_id) for author_id in saved_remaining]
                cycle_id = str(saved_cycle.get("cycle_id") or cycle_id or uuid4().hex)
                cycle_total = int(saved_cycle.get("total_authors") or cycle_total or len(author_ids))
                cycle_checked = int(saved_cycle.get("checked_authors") or cycle_checked or 0)
                cycle_new_works = int(saved_cycle.get("new_works") or cycle_new_works or 0)
                full_reconcile = bool(saved_cycle.get("full_reconcile", full_reconcile))
                force = bool(force or saved_cycle.get("force", False))
        if not force and not runtime_config.get("auto_check_enabled", True):
            redis_client.append_activity_log(
                "info",
                "task",
                "订阅自动检查已跳过",
                "设置页已关闭自动检查",
            )
            return {"success": True, "skipped": True, "reason": "auto_check_disabled"}

        global_interval = int(runtime_config.get("subscription_check_interval", settings.DEFAULT_CHECK_INTERVAL))
        author_delay = float(runtime_config.get("author_check_delay", settings.AUTHOR_CHECK_DELAY))

        if not force and not author_ids:
            last_check_time = _get_last_subscription_check_time(db)
            if last_check_time:
                elapsed = (datetime.now() - last_check_time).total_seconds()
                if elapsed < global_interval:
                    return {
                        "success": True,
                        "skipped": True,
                        "reason": "global_interval",
                        "next_check_seconds": int(global_interval - elapsed),
                    }

        # 手动检查、自动检查和断点续检共用同一互斥锁。过去 force=True
        # 会完全绕过锁，多次点击可同时扫描全部作者并迅速触发风控。
        try:
            lock_acquired = bool(redis_client.redis_client.set(
                SUBSCRIPTION_CHECK_LOCK_KEY,
                lock_token,
                nx=True,
                ex=2100,
            ))
        except Exception as lock_error:
            # 无法确认全局锁时必须停止；放行会让多个 Worker 同时扫描作者。
            logger.error(f"订阅检查无法确认全局互斥锁，已拒绝启动: {lock_error}")
            try:
                redis_client.append_activity_log(
                    "error",
                    "task",
                    "订阅检查未启动",
                    "无法确认全局互斥锁，为避免重复请求已安全停止",
                )
            except Exception:
                pass
            return {
                "success": False,
                "skipped": True,
                "reason": "global_lock_unavailable",
            }
        if not lock_acquired:
            return {
                "success": True,
                "skipped": True,
                "reason": "global_lock",
            }

        orphaned_reports = _close_orphaned_subscription_reports(db)
        if orphaned_reports:
            logger.warning(f"已收口 {orphaned_reports} 条未正常结束的订阅检查报告")

        if not force and not author_ids:
            # 在真正请求抖音前就标记本轮已开始，失败也进入全局冷却。
            _mark_subscription_check_started(db)

        report = SubscriptionCheckReport(
            celery_task_id=getattr(getattr(current_task, "request", None), "id", None),
            trigger_type="reconcile" if full_reconcile else ("manual" if force else "auto"),
            status="running",
        )
        db.add(report)
        db.commit()

        # 获取所有订阅的作者：按"最久未检查优先"排序（从未检查过的排最前）。
        # 这样即使本轮因超时/限流提前结束，靠后的作者也会在下一轮优先被检查，
        # 避免固定顺序导致列表末尾的作者长期被漏检。
        authors_query = select(Author).where(Author.is_subscribed == True)
        if author_ids:
            authors_query = authors_query.where(Author.id.in_(author_ids))
        authors = db.execute(
            authors_query
            .order_by(
                Author.last_check_time.is_(None).desc(),
                Author.last_check_time.asc(),
                Author.id.asc(),
            )
        ).scalars().all()
        cycle_id = cycle_id or uuid4().hex
        cycle_total = max(int(cycle_total or 0), len(authors))
        cycle_checked = max(0, int(cycle_checked or 0))
        cycle_new_works = max(0, int(cycle_new_works or 0))
        report.total_authors = len(authors)
        _save_subscription_cycle_state(db, {
            "active": True,
            "cycle_id": cycle_id,
            "total_authors": cycle_total,
            "checked_authors": cycle_checked,
            "remaining_authors": max(0, cycle_total - cycle_checked),
            "new_works": cycle_new_works,
            "full_reconcile": full_reconcile,
            "force": force,
            "remaining_author_ids": [author.id for author in authors],
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        })
        db.commit()
        
        results = []
        skipped_count = 0
        checked_count = 0
        consecutive_rate_limited = 0
        consecutive_signature_rejected = 0
        stopped_for_timeout = False
        stopped_for_rate_limit = False
        stopped_for_upstream = False
        stopped_for_deployment = False
        stopped_for_session_change = False
        risk_author_id = None
        risk_error_code = None
        REQUEST_FAILURE_STOP_THRESHOLD = 3

        def _result_sets() -> tuple[set[int], set[int]]:
            settled_ids: set[int] = set()
            completed_ids: set[int] = set()
            for item in results:
                author_id = item.get("author_id")
                if not author_id:
                    continue
                status = item.get("status")
                risk_failure = item.get("error_code") in {
                    "account_isolated", "browser_identity_missing", "argus_blocked", "rate_limited",
                    "suspected_rate_limit", "signature_missing",
                }
                if status != "deferred" and not risk_failure:
                    settled_ids.add(int(author_id))
                if status not in {"deferred", "not_due"} and not risk_failure:
                    completed_ids.add(int(author_id))
            return settled_ids, completed_ids

        last_progress_at = time.monotonic()
        last_progress_count = 0

        def _update_running_progress() -> None:
            nonlocal last_progress_at, last_progress_count
            # 跳过未到期作者时不再每人重写整份报告/断点；最多每五秒或100位持久化。
            # 正常收尾仍完整写入，崩溃后仅重查最近一个短批次。
            current = time.monotonic()
            if current - last_progress_at < 5 and len(results) - last_progress_count < 100:
                return
            last_progress_at, last_progress_count = current, len(results)
            settled_ids, completed_ids = _result_sets()
            status_counts: dict[str, int] = {}
            for item in results:
                status = item.get("status", "unknown")
                status_counts[status] = status_counts.get(status, 0) + 1
            round_checked = len(completed_ids)
            round_remaining_ids = [author.id for author in authors if author.id not in settled_ids]
            current_new_works = sum(int(item.get("new_works", 0) or 0) for item in results)
            requested_pages = sum(int(item.get("pages_requested", 0) or 0) for item in results)
            full_scans = sum(1 for item in results if item.get("scan_mode") == "full")
            cumulative_checked = min(cycle_total, cycle_checked + round_checked)
            report.checked_authors = round_checked
            report.success_authors = status_counts.get("success", 0) + status_counts.get("new_works", 0)
            report.new_works = current_new_works
            report.warning_authors = status_counts.get("warning", 0) + status_counts.get("account_warning", 0)
            report.failed_authors = status_counts.get("failed", 0)
            report.skipped_authors = status_counts.get("not_due", 0)
            report.remaining_authors = len(round_remaining_ids)
            report.summary = (
                f"正在检查：本轮已检查 {round_checked} 位，"
                f"累计已检查 {cumulative_checked}/{cycle_total} 位，"
                f"请求作品页 {requested_pages} 页，全量对账 {full_scans} 位"
            )
            report.details_json = json.dumps(results, ensure_ascii=False, default=str)
            _save_subscription_cycle_state(db, {
                "active": True,
                "cycle_id": cycle_id,
                "total_authors": cycle_total,
                "checked_authors": cumulative_checked,
                "remaining_authors": len(round_remaining_ids),
                "new_works": cycle_new_works + current_new_works,
                "full_reconcile": full_reconcile,
                "force": force,
                "remaining_author_ids": round_remaining_ids,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            })
            db.commit()
        
        for author in authors:
            if _deployment_in_progress():
                stopped_for_deployment = True
                logger.info("发布维护已开始，订阅检查保留作者断点并协作暂停")
                break
            if time.monotonic() >= round_deadline:
                stopped_for_timeout = True
                logger.info("订阅检查达到单轮时间预算，剩余作者交由续检处理")
                break
            # 检查是否到达检查时间
            if not force and author.last_check_time:
                elapsed = (datetime.now() - author.last_check_time).total_seconds()
                effective_interval = max(int(author.check_interval or 0), global_interval, settings.MIN_CHECK_INTERVAL)
                if elapsed < effective_interval:
                    skipped_count += 1
                    results.append({
                        "author_id": author.id,
                        "nickname": author.nickname,
                        "status": "not_due",
                        "message": "未到作者检查间隔",
                        "next_check_seconds": int(effective_interval - elapsed),
                    })
                    _update_running_progress()
                    continue
            
            checked_count += 1
            try:
                # 获取 Cookie 并创建下载器
                request_context = get_request_context_sync(db)
                source = build_douyin_source(
                    request_context.cookie, settings.DOWNLOAD_DIR,
                    runtime_config=runtime_config,
                    request_context=request_context,
                )

                source._downloader.deadline = round_deadline
                profile_result = sync_author_profile(author, source)
                record_author_profile_history(db, author, profile_result)

                if profile_result.get("account_status") in TERMINAL_AUTHOR_ACCOUNT_STATUSES:
                    # 成功拿到账号状态，说明与抖音通信正常，不是我方被限流
                    consecutive_rate_limited = 0
                    consecutive_signature_rejected = 0
                    # 账号异常：sync_author_profile 已写入结构化标记（前端可据此筛选）。
                    # 仅标注、保留订阅状态与历史数据，是否退订由用户手动决定。
                    author.last_check_time = datetime.now()
                    author.last_auto_update_at = author.last_check_time
                    db.commit()
                    redis_client.append_activity_log(
                        "warning",
                        "task",
                        f"作者账号状态异常，已标注（未退订）: {author.nickname or author.id}",
                        f"状态={profile_result.get('account_status_label')}, "
                        f"detail={profile_result.get('account_status_detail') or ''}",
                    )
                    results.append({
                        "author_id": author.id,
                        "nickname": author.nickname,
                        "account_status": profile_result.get("account_status"),
                        "status_label": profile_result.get("account_status_label"),
                        "skipped": True,
                        "status": "account_warning",
                        "message": profile_result.get("account_status_label"),
                    })
                    if author_delay > 0:
                        _subscription_delay(author_delay, round_deadline)
                    continue
                
                # 日常使用有界增量扫描；到达网页设置的周期或人工指定时执行全量对账。
                run_full_reconcile = _full_reconcile_due(
                    author, runtime_config, forced=full_reconcile
                )
                scan_result = _collect_author_works(
                    source,
                    author,
                    db,
                    runtime_config,
                    incremental=not run_full_reconcile,
                    deadline=round_deadline,
                )
                work_list = scan_result["items"]
                scan_audit = _scan_audit_fields(scan_result)
                redis_client.append_activity_log(
                    "info",
                    "task",
                    f"订阅作品扫描完成: {author.nickname or author.id}",
                    f"mode={scan_audit['scan_mode']}, pages={scan_audit['pages_requested']}, "
                    f"stop={scan_audit['stop_reason']}, known_hits={scan_audit['known_hits']}",
                )

                # 空列表无法区分“确实无作品”和风控伪成功。短暂退避后复查一次，
                # 两次都为空才记录警告，避免一次瞬时空响应造成整轮漏更。
                if not work_list:
                    from app.core.request_budget import budget_sleep
                    budget_sleep(max(3.0, min(author_delay, 10.0)), round_deadline)
                    scan_result = _collect_author_works(
                        source,
                        author,
                        db,
                        runtime_config,
                        incremental=not run_full_reconcile,
                        deadline=round_deadline,
                    )
                    work_list = scan_result["items"]
                    scan_audit = _scan_audit_fields(scan_result)
                
                if not work_list:
                    author.last_check_time = datetime.now()
                    author.last_auto_update_at = author.last_check_time
                    author.last_error = "作品列表为空，可能是 Cookie 过期、被限流或作者暂无作品"
                    db.commit()
                    results.append({
                        "author_id": author.id,
                        "nickname": author.nickname,
                        "warning": author.last_error,
                        "status": "warning",
                        "message": author.last_error,
                        **scan_audit,
                    })
                    if author_delay > 0:
                        _subscription_delay(author_delay, round_deadline)
                    continue
                
                # 创建、查重、元数据刷新使用同一全局作品身份；并发竞争也不算新作品。
                queue_result = _queue_scanned_works(db, author, work_list)
                if queue_result["persisted_works"] or queue_result["file_tasks"]:
                    results.append({
                        "author_id": author.id,
                        "nickname": author.nickname,
                        "new_works": queue_result["persisted_works"],
                        "file_tasks": queue_result["file_tasks"],
                        "restored_tasks": queue_result["restored_tasks"],
                        "missing_id": queue_result.get("missing_id", 0),
                        "task_ids": queue_result["celery_task_ids"][:20],
                        "status": "new_works" if queue_result["persisted_works"] else "success",
                        "message": (
                            f"发现 {queue_result['persisted_works']} 个新作品，"
                            f"已提交 {queue_result['file_tasks']} 个文件任务"
                            f"（补建缺失任务 {queue_result['restored_tasks']} 个）"
                        ),
                        **scan_audit,
                    })
                elif profile_result.get("changed"):
                    results.append({
                        "author_id": author.id,
                        "nickname": author.nickname,
                        "avatar_synced": True,
                        "status": "success",
                        "message": "无新作品，作者资料已更新",
                        **scan_audit,
                    })
                else:
                    results.append({
                        "author_id": author.id,
                        "nickname": author.nickname,
                        "status": "success",
                        "message": "检查成功，无新作品",
                        **scan_audit,
                    })
                
                # 本作者检查成功，重置连续限流计数
                consecutive_rate_limited = 0
                consecutive_signature_rejected = 0

                # 更新检查时间
                author.last_check_time = datetime.now()
                author.last_auto_update_at = author.last_check_time
                if run_full_reconcile:
                    author.last_full_reconcile_at = author.last_check_time
                recalc_author_counts_sync(db, author)
                latest_work = _select_latest_work(work_list)
                if latest_work:
                    author.last_aweme_id = latest_work["aweme_id"]
                author.last_error = None
                db.commit()
                if queue_result["persisted_works"]:
                    _notify_event(
                        "new_works",
                        f"{author.nickname or f'作者 {author.id}'} 发布了新作品",
                        f"发现 {queue_result['persisted_works']} 个新作品，下载任务已提交。",
                        level="info",
                        dedupe_key=f"new-works:{author.id}:" + ",".join(
                            sorted(queue_result["persisted_aweme_ids"])
                        ),
                    )
                
            except (SoftTimeLimitExceeded, DouyinScanDeadlineExceeded):
                db.rollback()
                # 接近 Celery 软超时：优雅退出。已检查作者的进度都已逐个提交，
                # 未检查的作者会在下一轮（最久未检查优先）继续处理。
                stopped_for_timeout = True
                logger.warning("订阅检查接近执行超时，本轮提前结束")
                redis_client.append_activity_log(
                    "warning",
                    "task",
                    "订阅检查接近执行超时，本轮提前结束",
                    f"已检查={checked_count}，剩余作者将在下一轮优先继续",
                )
                break
            except Exception as e:
                error_msg = str(e)
                # flush/commit 失败后会话已失效，必须先回滚再读取作者或写入报告。
                db.rollback()
                if isinstance(e, SQLAlchemyError):
                    author.last_error = f"作品入库失败：{type(e).__name__}: {error_msg[:800]}"
                    db.commit()
                    logger.exception("订阅作品入库失败: author_id=%s", author.id)
                    results.append({
                        "author_id": author.id,
                        "nickname": author.nickname,
                        "status": "failed",
                        "error_code": "database_error",
                        "message": "作品入库失败，当前作者变更已回滚；其余作者继续检查",
                        "action": "查看数据库诊断；不要重复更新 Cookie",
                        "error": f"{type(e).__name__}: {error_msg}",
                    })
                    redis_client.append_activity_log(
                        "error", "task", "订阅作品入库失败，已回滚当前作者事务",
                        f"author_id={author.id}, error={type(e).__name__}: {error_msg[:500]}",
                        event_code="subscription_database_error",
                        context={"author_id": author.id, "report_id": report.id},
                    )
                    consecutive_rate_limited = 0
                    consecutive_signature_rejected = 0
                    continue

                # 上游偶尔会仅拒绝某一次时间敏感签名。下载器已用全新签名有限
                # 重试；单个作者最终仍失败时先跳过，只有连续多个作者都失败才
                # 判定为全局签名链路异常，避免一个作者卡住整个订阅周期。
                if isinstance(e, DouyinRequestError) and e.code == "signature_missing":
                    author.last_error = f"{e.user_message} {e.action}"
                    db.commit()
                    consecutive_signature_rejected += 1
                    consecutive_rate_limited = 0
                    results.append({
                        "author_id": author.id,
                        "nickname": author.nickname,
                        "status": "failed",
                        "error_code": e.code,
                        "message": e.user_message,
                        "action": e.action,
                        "upstream_detail": e.detail,
                        "http_status": e.status_code,
                        "diagnostics": e.diagnostics,
                    })
                    if consecutive_signature_rejected >= REQUEST_FAILURE_STOP_THRESHOLD:
                        stopped_for_upstream = True
                        risk_author_id = author.id
                        risk_error_code = e.code
                        redis_client.append_activity_log(
                            "warning", "task", "连续多个作者的抖音请求签名被拒绝，本轮检查提前停止",
                            f"连续失败={consecutive_signature_rejected}, 最近 author_id={author.id}, "
                            f"HTTP={e.status_code}, detail={e.detail[:500]}",
                            event_code="douyin_signature_rejected",
                            correlation_id=str(e.diagnostics.get("request_id") or ""),
                            context={
                                "author_id": author.id,
                                "endpoint": e.diagnostics.get("endpoint", "unknown"),
                                "attempts": e.diagnostics.get("attempts", 0),
                                "contract": (e.diagnostics.get("request_context") or {}).get("contract", "unknown"),
                            },
                        )
                        _notify_event(
                            "douyin_risk",
                            "订阅检查签名连续被拒绝",
                            f"连续 {consecutive_signature_rejected} 位作者请求失败，已停止本轮请求等待续检。",
                            level="warning",
                            dedupe_key="subscription-risk:signature_missing",
                        )
                        break
                    redis_client.append_activity_log(
                        "info", "task", "单个作者的抖音请求签名被拒绝，继续检查其余作者",
                        f"连续失败={consecutive_signature_rejected}/{REQUEST_FAILURE_STOP_THRESHOLD}, "
                        f"author_id={author.id}, HTTP={e.status_code}, request_id={e.diagnostics.get('request_id', '')}",
                        event_code="douyin_signature_rejected_single",
                        correlation_id=str(e.diagnostics.get("request_id") or ""),
                    )
                    if author_delay > 0:
                        _subscription_delay(author_delay, round_deadline)
                    continue

                if isinstance(e, DouyinRequestError) and e.code == "session_changed":
                    # 账号已切换：保留当前及未检查作者断点，不写作者失败、不推进检查时间、不发风控告警。
                    stopped_for_session_change = True
                    risk_author_id = author.id
                    redis_client.append_activity_log(
                        "info", "task", "抖音账号已切换，保留断点并停止本轮旧会话订阅检查",
                        f"author_id={author.id}",
                    )
                    break

                if isinstance(e, DouyinRequestError) and e.code in {
                    "account_isolated", "browser_identity_missing", "argus_blocked", "rate_limited",
                    "signature_generation_failed",
                }:
                    author.last_error = f"{e.user_message} {e.action}"
                    db.commit()
                    stopped_for_upstream = e.code == "signature_generation_failed"
                    stopped_for_rate_limit = not stopped_for_upstream
                    risk_author_id = author.id
                    risk_error_code = e.code
                    results.append({
                        "author_id": author.id,
                        "nickname": author.nickname,
                        "status": "failed",
                        "error_code": e.code,
                        "message": e.user_message,
                        "action": e.action,
                        "upstream_detail": e.detail,
                        "http_status": e.status_code,
                        "diagnostics": e.diagnostics,
                    })
                    redis_client.append_activity_log(
                        "warning", "task", "抖音请求前置条件未满足，本轮订阅检查立即停止",
                        f"author_id={author.id}, 原因={e.user_message}, 后续操作={e.action}",
                    )
                    _notify_event(
                        "douyin_risk",
                        "订阅检查触发抖音请求保护",
                        f"作者 {author.nickname or author.id}：{e.user_message} {e.action}",
                        level="warning",
                        dedupe_key=f"subscription-risk:{e.code}:{author.id}",
                    )
                    break

                # 优先判断是否为"作者账号异常"（禁言/封号/注销/不可访问等）。
                # 这类是作者账号自身的问题，不是我方被限流：应打标记并自动取消订阅，
                # 保留历史数据，且不计入限流中断、不停止本轮其余作者的检查。
                anomaly_code, anomaly_label = _classify_author_account_status(error_msg)
                if anomaly_code in TERMINAL_AUTHOR_ACCOUNT_STATUSES:
                    # 仅标注（前端可据此筛选），保留订阅状态与历史数据，由用户手动决定是否退订
                    _mark_author_account_anomaly(author, anomaly_code, anomaly_label, error_msg)
                    author.last_check_time = datetime.now()
                    author.last_auto_update_at = author.last_check_time
                    db.commit()
                    consecutive_rate_limited = 0  # 账号异常不是限流，重置计数
                    consecutive_signature_rejected = 0
                    logger.warning(
                        f"作者账号状态异常，已标注（未退订）: author_id={author.id}, "
                        f"nickname={author.nickname}, status={anomaly_label}"
                    )
                    redis_client.append_activity_log(
                        "warning",
                        "task",
                        f"作者账号状态异常，已标注（未退订）: {author.nickname or author.id}",
                        f"状态={anomaly_label}, detail={error_msg[:300]}",
                    )
                    results.append({
                        "author_id": author.id,
                        "nickname": author.nickname,
                        "account_status": anomaly_code,
                        "status_label": anomaly_label,
                        "status": "account_warning",
                        "message": anomaly_label,
                    })
                    if author_delay > 0:
                        _subscription_delay(author_delay, round_deadline)
                    continue

                probable_rate_limit = _is_probable_rate_limit_error(error_msg)
                incomplete_scan = isinstance(e, DouyinTraversalLimitError)
                if not probable_rate_limit and not incomplete_scan:
                    author.last_check_time = datetime.now()
                    author.last_auto_update_at = author.last_check_time
                author.last_error = error_msg[:1000]
                db.commit()
                logger.warning(
                    f"订阅检查失败: author_id={author.id}, nickname={author.nickname}, error={error_msg}"
                )
                redis_client.append_activity_log(
                    "warning",
                    "task",
                    f"订阅检查失败: {author.nickname or author.id}",
                    error_msg[:500],
                )
                results.append({
                    "author_id": author.id,
                    "nickname": author.nickname,
                    "error": error_msg,
                    "status": "failed",
                    "message": error_msg[:300],
                })
                if incomplete_scan:
                    results[-1]["error_code"] = "traversal_limit"
                    if e.metrics:
                        results[-1].update({
                            "scan_mode": e.metrics.get("mode"),
                            "pages_requested": int(e.metrics.get("pages_requested") or 0),
                            "stop_reason": e.metrics.get("stop_reason"),
                            "known_hits": int(e.metrics.get("known_hits") or 0),
                        })
                _notify_event(
                    "subscription_failure",
                    "作者订阅检查失败",
                    f"作者 {author.nickname or author.id}：{error_msg[:500]}",
                    level="warning",
                    dedupe_key=f"subscription:{author.id}:{type(e).__name__}:{error_msg[:100]}",
                )

                # 疑似限流：不再因单个作者的偶发失败中断整轮检查。
                # 只有连续多次疑似限流才提前停止本轮，避免持续请求扩大限制；
                # 疑似限流作者不推进 last_check_time，并保留在本周期续检集合中。
                if probable_rate_limit:
                    results[-1]["error_code"] = "suspected_rate_limit"
                    consecutive_rate_limited += 1
                    if consecutive_rate_limited >= REQUEST_FAILURE_STOP_THRESHOLD:
                        stopped_for_rate_limit = True
                        risk_author_id = author.id
                        risk_error_code = "suspected_rate_limit"
                        redis_client.append_activity_log(
                            "warning",
                            "task",
                            "连续多次疑似触发抖音限流，本轮订阅检查提前停止",
                            f"连续失败={consecutive_rate_limited}, 最近 author_id={author.id}, error={error_msg[:200]}",
                        )
                        break
                    redis_client.append_activity_log(
                        "info",
                        "task",
                        "疑似限流，跳过当前作者继续检查其余作者",
                        f"连续失败={consecutive_rate_limited}/{REQUEST_FAILURE_STOP_THRESHOLD}, author_id={author.id}",
                    )
                else:
                    # 非限流类错误不累计限流计数
                    consecutive_rate_limited = 0
                if not isinstance(e, DouyinRequestError) or e.code != "signature_missing":
                    consecutive_signature_rejected = 0
            finally:
                # 按时间和处理量合并报告写入，保留跨轮恢复断点。
                _update_running_progress()

            # 请求间隔
            if author_delay > 0 and time.monotonic() < round_deadline:
                _subscription_delay(author_delay, round_deadline)
        
        # 若因接近超时被迫提前结束，清除全局冷却，让下一次 Beat 立即继续。
        if stopped_for_timeout and not force:
            _reset_subscription_check_cooldown(db)

        settled_author_ids, completed_author_ids = _result_sets()
        # 单个、非连续的签名拒绝已经在本轮尝试完成，不应让进度永久少一位；
        # 但一旦达到连续失败阈值，它们仍全部留在续检集合中等待下轮重试。
        if not stopped_for_upstream:
            isolated_signature_failures = {
                int(item["author_id"])
                for item in results
                if item.get("author_id") and item.get("error_code") == "signature_missing"
            }
            settled_author_ids.update(isolated_signature_failures)
            completed_author_ids.update(isolated_signature_failures)
        resume_author_ids = [author.id for author in authors if author.id not in settled_author_ids]
        if risk_author_id is not None and risk_author_id not in resume_author_ids:
            resume_author_ids.insert(0, risk_author_id)
        stopped_for_deployment = stopped_for_deployment or bool(resume_author_ids and _deployment_in_progress())
        has_stop = (
            stopped_for_timeout
            or stopped_for_rate_limit
            or stopped_for_upstream
            or stopped_for_deployment
            or stopped_for_session_change
        )
        if has_stop:
            if stopped_for_deployment:
                deferred_reason = "发布维护暂停，已保留断点，维护结束后由下一次调度续检"
            elif stopped_for_session_change:
                deferred_reason = "抖音账号已切换，已保留断点，下一次调度将使用新账号续检"
            elif risk_error_code in {"account_isolated", "browser_identity_missing"}:
                deferred_reason = "抖音账号请求上下文不可用，重新保存账号档案后优先续检"
            elif stopped_for_upstream:
                deferred_reason = "多个作者的请求签名连续被拒绝，等待下一轮优先续检"
            else:
                deferred_reason = "疑似限流，等待下一轮优先续检" if stopped_for_rate_limit else "本轮接近超时，等待下一轮优先续检"
            for author in authors:
                if author.id in resume_author_ids:
                    results.append({
                        "author_id": author.id,
                        "nickname": author.nickname,
                        "status": "deferred",
                        "message": deferred_reason,
                    })

        round_checked = len(completed_author_ids)
        remaining_count = len(resume_author_ids) if has_stop else 0
        due_count = round_checked + remaining_count
        status_counts = {}
        for item in results:
            key = item.get("status", "unknown")
            status_counts[key] = status_counts.get(key, 0) + 1
        current_new_works = sum(int(item.get("new_works", 0) or 0) for item in results)
        requested_pages = sum(int(item.get("pages_requested", 0) or 0) for item in results)
        full_scans = sum(1 for item in results if item.get("scan_mode") == "full")
        cumulative_checked = min(cycle_total, cycle_checked + round_checked)
        cumulative_new_works = cycle_new_works + current_new_works
        report.due_authors = due_count
        report.checked_authors = round_checked
        report.success_authors = status_counts.get("success", 0) + status_counts.get("new_works", 0)
        report.new_works = current_new_works
        report.warning_authors = status_counts.get("warning", 0) + status_counts.get("account_warning", 0)
        report.failed_authors = status_counts.get("failed", 0)
        report.skipped_authors = skipped_count
        report.remaining_authors = remaining_count
        report.status = (
            "paused" if stopped_for_deployment
            else "partial_session_changed" if stopped_for_session_change
            else "partial_authentication" if risk_error_code in {"account_isolated", "browser_identity_missing"}
            else ("partial_upstream" if stopped_for_upstream
                  else ("partial_rate_limited" if stopped_for_rate_limit
                        else ("partial_timeout" if stopped_for_timeout else "completed")))
        )
        report.summary = (
            ("发布维护暂停，已保留断点；" if stopped_for_deployment else "") +
            f"本轮已检查 {round_checked} 位，累计已检查 {cumulative_checked}/{cycle_total} 位，"
            f"等待续检 {remaining_count} 位，发现新作品 {report.new_works} 个，"
            f"请求作品页 {requested_pages} 页，全量对账 {full_scans} 位"
        )
        report.details_json = json.dumps(results, ensure_ascii=False, default=str)
        report.finished_at = datetime.now()
        if remaining_count > 0:
            _save_subscription_cycle_state(db, {
                "active": True,
                "cycle_id": cycle_id,
                "total_authors": cycle_total,
                "checked_authors": cumulative_checked,
                "remaining_authors": remaining_count,
                "new_works": cumulative_new_works,
                "full_reconcile": full_reconcile,
                "force": force,
                "remaining_author_ids": resume_author_ids,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            })
        else:
            _clear_subscription_cycle_state(db, cycle_id)
        db.commit()

        # 纯执行超时属于容量分片，可短延迟承接；风控中断则严格等待下一个
        # 设置中心定义的自动更新周期，避免过早重试加重账号风险。
        continuation_task_id = None
        if stopped_for_timeout and remaining_count > 0 and not _deployment_in_progress():
            countdown = 30
            try:
                continuation = check_subscriptions.apply_async(kwargs={
                    "force": force,
                    "author_ids": resume_author_ids,
                    "cycle_id": cycle_id,
                    "cycle_total": cycle_total,
                    "cycle_checked": cumulative_checked,
                    "cycle_new_works": cumulative_new_works,
                    "full_reconcile": full_reconcile,
                }, countdown=countdown)
                continuation_task_id = continuation.id
                redis_client.append_activity_log(
                    "info", "task", "订阅检查已安排分批续检",
                    f"{countdown} 秒后继续，剩余={remaining_count}, celery_task_id={continuation_task_id}",
                )
            except Exception as continuation_error:
                logger.warning(f"订阅检查续检任务提交失败，将等待下一次 Beat: {continuation_error}")
        elif stopped_for_rate_limit and remaining_count > 0 and not _deployment_in_progress() and risk_error_code in {
            "argus_blocked", "rate_limited", "suspected_rate_limit",
        }:
            auto_retry = bool(runtime_config.get("douyin_risk_auto_retry", settings.DOUYIN_RISK_AUTO_RETRY))
            if auto_retry and risk_retry_attempt < 1:
                state = get_active_douyin_risk_state_sync()
                countdown = int(state.get("retry_after") or runtime_config.get(
                    "douyin_risk_cooldown_seconds", settings.DOUYIN_RISK_COOLDOWN_SECONDS
                )) + random.randint(3, 25)
                try:
                    continuation = check_subscriptions.apply_async(
                        kwargs={
                            "force": force,
                            "risk_retry_attempt": 1,
                            "author_ids": resume_author_ids,
                            "cycle_id": cycle_id,
                            "cycle_total": cycle_total,
                            "cycle_checked": cumulative_checked,
                            "cycle_new_works": cumulative_new_works,
                            "full_reconcile": full_reconcile,
                        },
                        countdown=countdown,
                    )
                    continuation_task_id = continuation.id
                    redis_client.append_activity_log(
                        "warning", "task", "订阅检查已安排一次风控恢复",
                        f"{countdown} 秒后继续，剩余={remaining_count}, celery_task_id={continuation_task_id}",
                    )
                except Exception as continuation_error:
                    logger.warning(f"订阅检查风控恢复任务提交失败，将等待下一次 Beat: {continuation_error}")
        
        return {
            "success": True,
            "checked": round_checked,
            "skipped": skipped_count,
            "stopped_for_timeout": stopped_for_timeout,
            "stopped_for_rate_limit": stopped_for_rate_limit,
            "stopped_for_upstream": stopped_for_upstream,
            "stopped_for_deployment": stopped_for_deployment,
            "report_id": report.id,
            "continuation_task_id": continuation_task_id,
            "results": results,
        }

    except Exception as e:
        db.rollback()
        error_summary = f"{type(e).__name__}: {str(e)[:500]}"
        logger.error(f"订阅检查任务异常终止: {error_summary}\n{traceback.format_exc()}")
        try:
            redis_client.append_activity_log("error", "task", "订阅检查任务异常终止", error_summary)
        except Exception:
            pass
        _notify_event(
            "subscription_failure",
            "订阅检查任务异常终止",
            error_summary,
            level="error",
            dedupe_key=f"subscription-fatal:{type(e).__name__}:{str(e)[:100]}",
        )
        if report:
            try:
                report.status = "failed"
                report.summary = f"订阅检查任务异常终止: {error_summary}"
                report.finished_at = datetime.now()
                db.commit()
            except Exception:
                db.rollback()
        return {"success": False, "error": str(e)}
    finally:
        if lock_acquired:
            _release_subscription_lock(lock_token)
        db.close()


def _is_recoverable_failed_task(task: DownloadTask, *, retry_limit: int, now_dt: datetime) -> bool:
    """锁内与初筛统一使用相同的可恢复失败资格判定。"""
    if task.status != "failed" or not task.error_message:
        return False
    if task.not_before is not None and task.not_before > now_dt:
        return False
    msg = task.error_message
    if msg.startswith("CoordinationUnavailable:"):
        return True
    if msg.startswith("DatabaseError:") or msg.startswith("ResourceClosedError:"):
        return (task.retry_count or 0) <= retry_limit
    return False


# 每轮恢复检测最多处理的任务数。积压很大时，排队超过超时阈值是常态；不设上限会在一轮里
# 逐个加锁、提交并重新投递全部等待任务。剩余的任务由后续轮次（每 5 分钟）继续处理。
RECOVERY_BATCH_LIMIT = 500


@celery_app.task(name="app.tasks.download_tasks.detect_stuck_tasks")
def detect_stuck_tasks():
    """
    检测并恢复三类可恢复任务：
    1. downloading 长时间无进度；
    2. pending 长时间未被 Worker 认领；
    3. 因 fork 连接池污染产生的数据库瞬时失败。
    由 Celery Beat 每 5 分钟调度一次。
    """
    db = get_sync_db()
    try:
        from app.services.external_download_coordination import recover_external_coordination_tasks
        external_recovered = recover_external_coordination_tasks()
        downloading_tasks = db.execute(
            select(DownloadTask).where(DownloadTask.status == "downloading")
        ).scalars().all()

        runtime_config = get_runtime_config_sync(db)
        now = time.time()
        now_dt = datetime.now()
        timeout = int(runtime_config.get("stuck_task_timeout", settings.STUCK_TASK_TIMEOUT))
        retry_limit = int(runtime_config.get("download_retry_count", settings.DOWNLOAD_RETRY_COUNT))
        retry_delay = int(runtime_config.get("download_retry_delay", settings.DOWNLOAD_RETRY_DELAY))
        stuck_count = 0
        redispatch_ids = []

        def _effective_last_updated(target_task, progress_payload) -> float:
            if (
                progress_payload
                and target_task.celery_task_id
                and progress_payload.get("attempt_id") == target_task.celery_task_id
            ):
                return float(progress_payload.get("last_updated", 0) or 0)
            return target_task.started_at.timestamp() if target_task.started_at else 0.0

        for task in downloading_tasks:
            recovery_id = task.id
            try:
                progress = redis_client.get_progress(task.id)
                last_updated = _effective_last_updated(task, progress)

                if now - last_updated > timeout:
                    task = lock_task_graph_sync(db, task.id)
                    if task is None:
                        continue
                    if task.status != "downloading":
                        db.rollback()
                        continue
                    # 持有任务锁后按当前执行令牌重新计算超时，避免旧进度误杀刚接替的新执行。
                    progress = redis_client.get_progress(task.id)
                    locked_attempt = task.celery_task_id
                    locked_last_updated = _effective_last_updated(task, progress)
                    if now - locked_last_updated <= timeout:
                        db.rollback()
                        continue
                    # 尊重已提交的暂停请求或绑定当前令牌的暂停信号，不得抹掉暂停并重投。
                    if task.pause_requested or redis_client.is_attempt_paused(task.id, locked_attempt):
                        task.status = "paused"
                        task.pause_requested = False
                        task.not_before = None
                        task.download_speed = 0
                        task.celery_task_id = None
                        db.commit()
                        if locked_attempt:
                            redis_client.invalidate_download_attempt(task.id, locked_attempt)
                        logger.info(f"任务 {task.id} 处于暂停请求状态，恢复器已收敛为 paused 并保留临时文件")
                        continue
                    elapsed_min = int((now - locked_last_updated) / 60)
                    task.retry_count = (task.retry_count or 0) + 1
                    redis_client.invalidate_download_attempt(task.id, locked_attempt)
                    retire_attempt_artifacts(db, task)
                    task.celery_task_id = None
                    task.download_speed = 0
                    task.pause_requested = False
                    task.not_before = None
                    stuck_count += 1

                    # 如果未超过最大重试次数，自动重试
                    if task.retry_count <= retry_limit:
                        task.status = "pending"
                        task.error_message = None
                        task.started_at = None
                        task.completed_at = None
                        logger.warning(
                            f"任务 {task.id} 卡住 {elapsed_min} 分钟，自动重试 ({task.retry_count}/{retry_limit})"
                        )
                        db.commit()
                        redispatch_ids.append(task.id)
                    else:
                        task.status = "failed"
                        task.completed_at = datetime.now()
                        task.error_message = f"下载超时：任务卡住超过 {elapsed_min} 分钟无进度变化，已达最大重试次数"
                        logger.warning(
                            f"任务 {task.id} 卡住 {elapsed_min} 分钟，已达最大重试次数，标记为失败"
                        )
                        work = db.get(Work, task.work_id)
                        if work:
                            refresh_work_download_state_sync(db, work)
                            recalc_author_counts_sync(db, db.get(Author, work.author_id))
                        db.commit()
            except Exception:
                db.rollback()
                logger.exception("任务 %s 恢复失败，继续处理其余任务", recovery_id)

        # pending 任务不产生进度，超过阈值仍未被认领且已到期、无暂停请求时才重新投递。
        pending_cutoff = now_dt - timedelta(seconds=timeout)
        orphaned_pending = db.execute(
            select(DownloadTask).where(
                DownloadTask.status == "pending",
                DownloadTask.pause_requested.is_(False),
                or_(DownloadTask.not_before.is_(None), DownloadTask.not_before <= now_dt),
                DownloadTask.updated_at < pending_cutoff,
            ).order_by(DownloadTask.updated_at, DownloadTask.id).limit(RECOVERY_BATCH_LIMIT)
        ).scalars().all()
        for task in orphaned_pending:
            recovery_id = task.id
            try:
                task = lock_task_graph_sync(db, task.id)
                if task is None:
                    continue
                if (
                    task.status != "pending"
                    or task.pause_requested
                    or (task.not_before is not None and task.not_before > now_dt)
                    or task.updated_at >= pending_cutoff
                ):
                    db.rollback()
                    continue
                task.not_before = None
                task.celery_task_id = None
                task.updated_at = now_dt
                task.error_message = None
                redispatch_ids.append(task.id)
                db.commit()
            except Exception:
                db.rollback()
                logger.exception("任务 %s 恢复失败，继续处理其余任务", recovery_id)

        # 连接池跨 fork 导致的失败属于基础设施瞬时故障，应在连接隔离后
        # 自动恢复；若仍存在未到期的业务延期 not_before，严禁提前清除或重投。
        recoverable_failed = db.execute(
            select(DownloadTask).where(
                DownloadTask.status == "failed",
                DownloadTask.error_message.isnot(None),
                or_(DownloadTask.not_before.is_(None), DownloadTask.not_before <= now_dt),
                (
                    ((DownloadTask.error_message.startswith("DatabaseError:")
                      | DownloadTask.error_message.startswith("ResourceClosedError:"))
                     & (DownloadTask.retry_count <= retry_limit))
                    | DownloadTask.error_message.startswith("CoordinationUnavailable:")
                ),
            ).order_by(DownloadTask.id).limit(RECOVERY_BATCH_LIMIT)
        ).scalars().all()
        for task in recoverable_failed:
            recovery_id = task.id
            try:
                task = lock_task_graph_sync(db, task.id)
                if task is None:
                    continue
                if not _is_recoverable_failed_task(task, retry_limit=retry_limit, now_dt=now_dt):
                    db.rollback()
                    continue
                prepare_download_retry(task, preserve_future_not_before=True, reset_risk_retry=False)
                task.updated_at = now_dt
                redispatch_ids.append(task.id)
                db.commit()
            except Exception:
                db.rollback()
                logger.exception("任务 %s 恢复失败，继续处理其余任务", recovery_id)

        db.commit()

        queued_ids = []
        for task_id in dict.fromkeys(redispatch_ids):
            try:
                download_single_file.apply_async(args=[task_id], countdown=max(0, retry_delay))
                queued_ids.append(task_id)
            except StaleDownloadAttempt:
                continue
            except Exception as exc:
                logger.warning("恢复任务 %s 投递失败: %s", task_id, type(exc).__name__)
        db.commit()

        if orphaned_pending or recoverable_failed:
            redis_client.append_activity_log(
                "warning", "task", "自动恢复遗留下载任务",
                f"待处理遗留={len(orphaned_pending)}, 数据库瞬时失败={len(recoverable_failed)}, 已重新分发={len(queued_ids)}",
            )
        logger.info(
            f"卡住任务检测完成: 下载中={len(downloading_tasks)}, 卡住={stuck_count}, "
            f"待处理遗留={len(orphaned_pending)}, 数据库瞬时失败={len(recoverable_failed)}"
        )
        return {
            "checked": len(downloading_tasks) + len(orphaned_pending) + len(recoverable_failed),
            "external_coordination_recovered": external_recovered,
            "stuck": stuck_count,
            "orphaned_pending": len(orphaned_pending),
            "recoverable_failed": len(recoverable_failed),
            "redispatched": len(queued_ids),
        }
    except Exception as e:
        logger.error(f"检测卡住任务时出错: {e}")
        return {"error": str(e)}
    finally:
        db.close()


@celery_app.task(name="app.tasks.download_tasks.resume_task")
def resume_task(task_id: int):
    """
    恢复暂停的任务

    Args:
        task_id: 任务ID
    """
    db = get_sync_db()
    deferred_until_map = {}
    try:
        task = lock_task_graph_sync(db, task_id)
        if task is None or task.status != "paused":
            raise ValueError("只有暂停任务可以恢复")
        prepare_download_retry(task)
        deferred_until_map[task.id] = task.not_before
        work = db.get(Work, task.work_id)
        refresh_work_download_state_sync(db, work)
        recalc_author_counts_sync(db, db.get(Author, work.author_id))
        db.commit()
    finally:
        db.close()
    try:
        redis_client.resume_task(task_id)
    except Exception:
        logger.warning("旧恢复入口清理 Redis 暂停标记失败，继续按数据库状态投递: task_id=%s", task_id, exc_info=True)
    from app.services.download_lifecycle import dispatch_douyin_tasks
    return dispatch_douyin_tasks(
        [task_id],
        deferred_until=deferred_until_map,
        apply_fn=download_single_file.apply_async,
    )

