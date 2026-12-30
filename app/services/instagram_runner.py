"""隔离的 gallery-dl 运行器：stdout 只输出白名单 JSON 事件。

启动参数只有任务 ID 与执行 token；Cookie 和代理始终从受控存储读取。
不加载用户 gallery-dl 配置，不启动引擎自带的无界重试或外部下载进程。
"""

import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import requests
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

logger = logging.getLogger(__name__)

from app.core import env_config
from app.core.config import settings
from app.core.runtime_config import get_runtime_config_sync
from app.services.filesystem_durability import sync_directory, write_journal
from app.models.database import get_sync_db
from app.models.models import (
    PlatformAuthor,
    PlatformDownloadTask,
    PlatformMediaAsset,
    PlatformSubscriptionRun,
    PlatformSubscriptionState,
    MediaRedownloadBlock,
    PlatformTaskWork,
    PlatformWork,
    SystemConfig,
)
from app.services.download_lifecycle import (
    StaleDownloadAttempt,
    bind_download_attempt,
    lock_download_attempt,
)
from app.services.instagram_runtime import (
    InstagramStop,
    TERMINAL_SCAN_ERRORS,
    SESSION_RECOVERY_ERRORS,
    account_state,
    block_account,
    connection,
    instagram_channel,
    reserve_request,
    update_account_if_current,
    utcnow,
)
from app.services.instagram_input import resolve_instagram_input
from app.services.platform_task_service import create_platform_task
from app.services.instagram_store import (
    configure_subscription,
    ensure_work_task,
    interval_for,
    persist_work,
    upsert_author,
    work_complete,
)


def query_cache_key(opname):
    # system_config.key 只有 64 字符；较长的 GraphQL 操作名改用稳定摘要，避免写入失败被判为终态。
    name = "instagram:query:v2:" + str(opname)
    if len(name) <= 64:
        return name
    return "instagram:query:v2:" + hashlib.sha256(str(opname).encode()).hexdigest()[:40]


MALFORMED_WORK_ERRORS = (KeyError, TypeError, ValueError, AttributeError, IndexError)
MALFORMED_STREAK_LIMIT = 5


def queue_work_retry(db, raw):
    """把解析失败的单条帖子交给独立作品任务稍后重试；再次失败也只影响这一条。"""
    code = raw.get("code") or raw.get("shortcode") if isinstance(raw, dict) else None
    if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", code):
        return False
    resolved = resolve_instagram_input(f"https://www.instagram.com/p/{code}/")
    # 已有任何状态的同帖任务就不再新建：失败的那条保留在任务列表，由用户决定是否重试。
    existing = db.scalar(
        select(PlatformDownloadTask.id)
        .where(
            PlatformDownloadTask.platform == "instagram",
            PlatformDownloadTask.source_key == resolved.source_key,
        )
        .limit(1)
    )
    if existing is None:
        task = create_platform_task(
            "instagram", resolved.source_key, resolved.source_url, resolved.source_type
        )
        task.instagram_options = json.dumps(
            {"not_before": (utcnow() + timedelta(minutes=30)).isoformat()}
        )
        db.add(task)
        db.commit()
    return True


_IG_PUB_MARKER_PREFIX = "ig-media-pub:"
_IG_PUB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_IG_PUB_ID_16_RE = re.compile(r"^[0-9a-f]{16}$")
_IG_ALLOWED_EXTENSIONS = frozenset({".mp4", ".jpg", ".jpeg", ".png", ".webp", ".avif", ".heic", ".gif"})
_IG_CDN_SAFE_HEADERS = frozenset({
    "user-agent",
    "accept",
    "accept-encoding",
    "accept-language",
    "range",
    "if-range",
    "if-modified-since",
    "if-none-match",
    "cache-control",
    "pragma",
    "connection",
    "host",
})


def _safe_close_response(response) -> None:
    try:
        response.close()
    except Exception:
        logger.warning("关闭 Instagram 响应连接失败，保留原错误分类")
_ACTIVE_IG_PUBLICATIONS_LOCK = threading.Lock()
_ACTIVE_IG_PUBLICATIONS: set[str] = set()
_IG_PUB_RECOVERY_CURSOR: str | None = None
_IG_GC_RECOVERY_CURSOR: str | None = None
_IG_RECOVERY_PREFER_GC: bool = False


def ig_publication_directory() -> Path:
    return env_config.ENV_PATH.parent / ".runtime" / "instagram-publications"


def ig_gc_directory() -> Path:
    return env_config.ENV_PATH.parent / ".runtime" / "instagram-gc"


def _is_valid_path_segment(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and "\x00" not in value
        and "/" not in value
        and "\\" not in value
        and value not in {".", ".."}
    )


def _has_symlink_component(path: Path, root: Path | None = None) -> bool:
    """在调用 resolve() 之前逐级检查原始路径及根目录内各父级是否存在符号链接。"""
    try:
        if path.is_symlink():
            return True
        if root is None:
            return path.parent != path and path.parent.is_symlink()
        if root.is_symlink():
            return True
        root_norm = os.path.normcase(os.path.abspath(str(root)))
        current = path
        while True:
            if current.is_symlink():
                return True
            if os.path.normcase(os.path.abspath(str(current))) == root_norm:
                break
            parent = current.parent
            if parent == current:
                break
            current = parent
        return False
    except (OSError, ValueError):
        return True


def _is_path_within_root(path: Path, root: Path | None) -> bool:
    if _has_symlink_component(path, root):
        return False
    if root is None:
        return True
    try:
        resolved_root = root.resolve()
        resolved_path = path.resolve()
        return resolved_path == resolved_root or resolved_root in resolved_path.parents
    except (OSError, ValueError):
        return False


def _extract_old_media_version(path: Path, media_id: str) -> str | None:
    m = re.fullmatch(
        rf"\d{{3}}_{re.escape(media_id)}(?:\.([0-9a-f]{{16}}|[0-9a-f]{{32}}))?",
        path.stem,
    )
    return m.group(1) if m else None


def _extract_media_index(path: Path, media_id: str) -> int | None:
    m = re.fullmatch(
        rf"(\d{{3}})_{re.escape(media_id)}(?:\.[0-9a-f]{{16}}|\.[0-9a-f]{{32}})?",
        path.stem,
    )
    return int(m.group(1)) if m else None


def _is_active_publication_version(version: str | None) -> bool:
    if not version:
        return False
    with _ACTIVE_IG_PUBLICATIONS_LOCK:
        if version in _ACTIVE_IG_PUBLICATIONS:
            return True
        if _IG_PUB_ID_16_RE.match(version):
            return any(active.startswith(version) for active in _ACTIVE_IG_PUBLICATIONS)
        return False


def _is_legacy_16hex_journal(journal: Path, entry: dict | None, *, root: Path | None = None) -> str | None:
    """严格识别旧版 16 位目标后缀清单（32 位 pub_id/marker/filename/temp + 16 位 target 后缀）
    以及旧 16 位 publication_id 清单，返回需保护的 marker 键（32 位精确键或 16 位前缀）。
    任何缺字段或错配一律返回 None，继续中止 marker 回收。
    """
    if not isinstance(entry, dict):
        return None
    pub_id = entry.get("publication_id")
    if isinstance(pub_id, str) and _IG_PUB_ID_RE.match(pub_id):
        validated = _validate_ig_journal_entry(
            journal, entry, root=root, allow_legacy_16hex_target=True,
        )
        if validated is not None:
            return validated["marker"]
        return None
    if isinstance(pub_id, str) and _IG_PUB_ID_16_RE.match(pub_id):
        task_id = entry.get("task_id")
        if (
            isinstance(task_id, int)
            and not isinstance(task_id, bool)
            and task_id > 0
            and journal.name == f"{task_id}-{pub_id}.json"
        ):
            return f"{_IG_PUB_MARKER_PREFIX}{pub_id}"
    return None


def _asset_rows_snapshot(db) -> list[tuple[str | None, str | None]]:
    return list(
        db.execute(
            select(PlatformMediaAsset.external_media_id, PlatformMediaAsset.file_path).where(
                PlatformMediaAsset.file_path.is_not(None)
            )
        )
    )


def _media_asset_dirs_for(
    db,
    media_id: str,
    *,
    _asset_rows: list[tuple[str | None, str | None]] | None = None,
) -> set[str]:
    rows = _asset_rows if _asset_rows is not None else _asset_rows_snapshot(db)
    dirs: set[str] = set()
    for ext_id, raw in rows:
        if ext_id != media_id or not isinstance(raw, str) or not raw:
            continue
        try:
            rp = Path(raw)
            if not _has_symlink_component(rp):
                dirs.add(os.path.normcase(str(rp.parent.resolve())))
        except (OSError, ValueError):
            continue
    return dirs


def _is_path_referenced_by_asset(
    db,
    candidate: Path,
    *,
    _asset_rows: list[tuple[str | None, str | None]] | None = None,
) -> bool:
    """按规范物理路径与 samefile 核验是否存在任何资产引用，彻底消除路径别名绕过。"""
    try:
        resolved_cand = candidate.resolve()
        cand_norm = os.path.normcase(str(resolved_cand))
        cand_exists = candidate.exists()
    except (OSError, ValueError):
        return True
    rows = _asset_rows if _asset_rows is not None else _asset_rows_snapshot(db)
    for _, raw in rows:
        if not isinstance(raw, str) or not raw:
            continue
        try:
            rp = Path(raw)
            if os.path.normcase(str(rp.resolve())) == cand_norm:
                return True
            if cand_exists and rp.exists() and os.path.samefile(rp, candidate):
                return True
        except (OSError, ValueError):
            if Path(raw).name == candidate.name:
                return True
    return False


def _journal_protects_path(
    candidate: Path,
    *,
    media_id: str | None = None,
    old_version: str | None = None,
    root: Path | None = None,
    ignore_journal: Path | None = None,
) -> tuple[bool, str | None]:
    """跨进程核验是否存在任何未结算发布清单保护目标路径（即使本进程 _ACTIVE_IG_PUBLICATIONS 为空）。"""
    if _is_active_publication_version(old_version):
        return True, "active_publication_version"
    pub_dir = ig_publication_directory()
    if not pub_dir.exists():
        return False, None
    try:
        cand_resolved = candidate.resolve()
        cand_norm = os.path.normcase(str(cand_resolved))
        cand_parent_norm = os.path.normcase(str(cand_resolved.parent))
        cand_exists = candidate.exists()
    except (OSError, ValueError):
        return True, "invalid_candidate"
    ignore_norm = None
    if ignore_journal is not None:
        try:
            ignore_norm = os.path.normcase(str(ignore_journal.resolve()))
        except (OSError, ValueError):
            ignore_norm = None
    for journal in sorted(pub_dir.glob("*.json")):
        if ignore_norm is not None:
            try:
                if os.path.normcase(str(journal.resolve())) == ignore_norm:
                    continue
            except (OSError, ValueError):
                pass
        entry = _read_ig_journal(journal)
        if entry is None:
            if journal.exists() and old_version and _IG_PUB_ID_RE.match(old_version) and old_version in journal.name:
                return True, "corrupt_matching_version"
            continue
        pub_id = entry.get("publication_id")
        if old_version and isinstance(pub_id, str):
            if _IG_PUB_ID_RE.match(old_version) and pub_id == old_version:
                return True, "journal_pub_id"
            if _IG_PUB_ID_16_RE.match(old_version) and pub_id.startswith(old_version):
                return True, "journal_pub_prefix"
        for field in ("target", "temporary"):
            raw = entry.get(field)
            if not isinstance(raw, str) or not raw or "\x00" in raw:
                continue
            try:
                jp = Path(raw)
                if _has_symlink_component(jp, root):
                    continue
                jp_resolved = jp.resolve()
                if os.path.normcase(str(jp_resolved)) == cand_norm:
                    return True, f"journal_{field}"
                if cand_exists and jp.exists() and os.path.samefile(jp, candidate):
                    return True, f"journal_{field}_samefile"
            except (OSError, ValueError):
                continue
        if media_id and entry.get("media_id") == media_id:
            raw_target = entry.get("target")
            if isinstance(raw_target, str) and raw_target and "\x00" not in raw_target:
                try:
                    tp = Path(raw_target)
                    if not _has_symlink_component(tp, root):
                        tp_parent_norm = os.path.normcase(str(tp.resolve().parent))
                        if tp_parent_norm != cand_parent_norm:
                            return True, "journal_media_dir_mismatch"
                except (OSError, ValueError):
                    continue
    return False, None


def _is_lock_not_available_error(exc: BaseException) -> bool:
    """识别 PostgreSQL FOR UPDATE NOWAIT 锁争用（SQLSTATE 55P03 / LockNotAvailable）。"""
    orig = getattr(exc, "orig", None)
    if getattr(orig, "pgcode", None) == "55P03" or getattr(orig, "sqlstate", None) == "55P03":
        return True
    orig_name = type(orig).__name__.lower() if orig is not None else ""
    if "locknotavailable" in orig_name:
        return True
    msg = str(exc).lower()
    return "55p03" in msg or "could not obtain lock" in msg or "lock_not_available" in msg


def _lock_parent_and_child(db, task_id: int | None, owned_id: int | None, *, nowait: bool = False):
    """按与发布者一致的锁顺序（parent_task -> owned_id）加行锁并刷新。

    后台恢复/GC/直接清理传入 nowait=True，在 PostgreSQL 争用时立即抛 LockNotAvailable
    并由调用方回滚保留现场，绝不跳过后把锁中行误判为缺失。
    """
    lock_opt = {"nowait": True} if nowait else True
    parent_task = None
    owned_task = None
    if isinstance(task_id, int) and not isinstance(task_id, bool) and task_id > 0:
        parent_task = db.get(
            PlatformDownloadTask, task_id,
            with_for_update=lock_opt, populate_existing=True,
        )
    if (
        isinstance(owned_id, int)
        and not isinstance(owned_id, bool)
        and owned_id > 0
        and owned_id != task_id
    ):
        owned_task = db.get(
            PlatformDownloadTask, owned_id,
            with_for_update=lock_opt, populate_existing=True,
        )
    else:
        owned_task = parent_task
    return parent_task, owned_task


def _slice_from_cursor(items: list[Path], cursor: str | None) -> list[Path]:
    if not cursor or not items:
        return items
    names = [p.name for p in items]
    for idx, name in enumerate(names):
        if name > cursor:
            return items[idx:] + items[:idx]
    return items


def _validate_old_media_path(
    file_raw: object,
    *,
    media_id: object,
    root: Path | None,
    expected_dir: Path | None = None,
    excluded_paths: tuple[Path, ...] = (),
) -> Path | None:
    """统一旧媒体文件与 GC 文件的可信身份校验入口；拒绝 .bak/.part/越界/错目录/非规范路径/符号链接。"""
    if (
        not isinstance(file_raw, str)
        or not file_raw
        or "\x00" in file_raw
        or not isinstance(media_id, str)
        or not media_id.isdigit()
    ):
        return None
    try:
        old_path = Path(file_raw)
        if ".." in old_path.parts:
            return None
        # 先检查原始路径符号链接与根目录内各父级，再做 resolve()。
        if _has_symlink_component(old_path, root) or not _is_path_within_root(old_path, root):
            return None
        if expected_dir is not None and _has_symlink_component(expected_dir, root):
            return None
        if old_path.suffix.lower() not in _IG_ALLOWED_EXTENSIONS:
            return None
        # 支持历史无后缀、旧 16 位版本后缀及现行完整 32 位版本后缀，但严格绑定 media_id。
        if not re.fullmatch(
            rf"\d{{3}}_{re.escape(media_id)}(?:\.[0-9a-f]{{16}}|\.[0-9a-f]{{32}})?",
            old_path.stem,
        ):
            return None
        resolved_old = old_path.resolve()
        old_norm = os.path.normcase(str(resolved_old))
        if expected_dir is not None and resolved_old.parent != expected_dir.resolve():
            return None
        for ex in excluded_paths:
            if os.path.normcase(str(ex.resolve())) == old_norm:
                return None
            if old_path.exists() and ex.exists() and os.path.samefile(old_path, ex):
                return None
        return resolved_old
    except (OSError, ValueError, TypeError):
        return None


def _read_ig_journal(journal: Path) -> dict | None:
    try:
        data = json.loads(journal.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        logger.warning("Instagram 发布清单损坏或不可读，已隔离跳过 journal=%s", journal.name)
        return None
    return data if isinstance(data, dict) else None


def _validate_ig_journal_entry(
    journal: Path,
    entry: dict | None,
    *,
    root: Path | None = None,
    allow_legacy_16hex_target: bool = False,
) -> dict | None:
    if not isinstance(entry, dict):
        return None
    pub_id = entry.get("publication_id")
    marker = entry.get("marker")
    task_id = entry.get("task_id")
    owned_id = entry.get("owned_id")
    token = entry.get("token")
    media_id = entry.get("media_id")
    temporary = entry.get("temporary")
    target = entry.get("target")
    if (
        not isinstance(pub_id, str)
        or not _IG_PUB_ID_RE.match(pub_id)
        or marker != f"{_IG_PUB_MARKER_PREFIX}{pub_id}"
        or not isinstance(task_id, int)
        or isinstance(task_id, bool)
        or task_id <= 0
        or not isinstance(owned_id, int)
        or isinstance(owned_id, bool)
        or owned_id <= 0
        or not isinstance(token, str)
        or not token
        or not isinstance(media_id, str)
        or not media_id.isdigit()
        or not isinstance(temporary, str)
        or not temporary
        or "\x00" in temporary
        or not isinstance(target, str)
        or not target
        or "\x00" in target
    ):
        logger.warning("Instagram 发布清单字段不完整或非法，已隔离跳过 journal=%s", journal.name)
        return None
    if journal.name != f"{task_id}-{pub_id}.json":
        logger.warning("Instagram 发布清单文件名与内部身份不一致，已隔离跳过 journal=%s", journal.name)
        return None
    try:
        temp_path, target_path = Path(temporary), Path(target)
        if ".." in temp_path.parts or ".." in target_path.parts:
            logger.warning("Instagram 发布清单路径包含非规范上级引用，已隔离跳过 journal=%s", journal.name)
            return None
        # 原始符号链接检查严格先于 resolve()。
        if _has_symlink_component(temp_path, root) or _has_symlink_component(target_path, root):
            logger.warning("Instagram 发布清单路径包含符号链接，已隔离跳过 journal=%s", journal.name)
            return None
        if not _is_path_within_root(temp_path, root) or not _is_path_within_root(target_path, root):
            logger.warning("Instagram 发布清单路径超出下载根目录，已隔离跳过 journal=%s", journal.name)
            return None
        expected_temp_name = f".{media_id}.{pub_id}.part"
        if temp_path.name != expected_temp_name:
            logger.warning("Instagram 发布清单临时文件名与发布身份不符，已隔离跳过 journal=%s", journal.name)
            return None
        if target_path.suffix.lower() not in _IG_ALLOWED_EXTENSIONS:
            logger.warning("Instagram 发布清单目标扩展名非法，已隔离跳过 journal=%s", journal.name)
            return None
        media_index = entry.get("media_index")
        target_suffix = pub_id[:16] if allow_legacy_16hex_target else pub_id
        if media_index is not None:
            if not isinstance(media_index, int) or isinstance(media_index, bool) or media_index < 0:
                logger.warning("Instagram 发布清单媒体序号非法，已隔离跳过 journal=%s", journal.name)
                return None
            if target_path.stem != f"{media_index:03d}_{media_id}.{target_suffix}":
                logger.warning("Instagram 发布清单目标文件名与完整发布身份不符，已隔离跳过 journal=%s", journal.name)
                return None
        elif not re.fullmatch(rf"\d{{3}}_{re.escape(media_id)}\.{re.escape(target_suffix)}", target_path.stem):
            logger.warning("Instagram 发布清单目标文件名与完整发布身份不符，已隔离跳过 journal=%s", journal.name)
            return None
        if temp_path.resolve() == target_path.resolve() or temp_path.parent.resolve() != target_path.parent.resolve():
            logger.warning("Instagram 发布清单临时与目标目录不一致，已隔离跳过 journal=%s", journal.name)
            return None
        has_author = "author_external_id" in entry and entry.get("author_external_id") is not None
        has_work = "work_external_id" in entry and entry.get("work_external_id") is not None
        if has_author or has_work:
            author_ext = entry.get("author_external_id")
            work_ext = entry.get("work_external_id")
            if not _is_valid_path_segment(author_ext) or not _is_valid_path_segment(work_ext):
                logger.warning("Instagram 发布清单作品归属字段非法，已隔离跳过 journal=%s", journal.name)
                return None
            if root is not None:
                work_dir_raw = root / author_ext / work_ext.replace(":", "-")
                if _has_symlink_component(work_dir_raw, root):
                    logger.warning("Instagram 发布清单作品目录包含符号链接，已隔离跳过 journal=%s", journal.name)
                    return None
                expected_dir = (root.resolve() / author_ext / work_ext.replace(":", "-")).resolve()
                if target_path.parent.resolve() != expected_dir:
                    logger.warning("Instagram 发布清单目录与作品归属不符，已隔离跳过 journal=%s", journal.name)
                    return None
    except (OSError, ValueError, TypeError):
        logger.warning("Instagram 发布清单路径校验失败，已隔离跳过 journal=%s", journal.name)
        return None
    return entry


def _persist_ig_gc_entry(
    pub_id: str,
    file_path: str,
    media_id: str | None = None,
    *,
    expected_dir: str | None = None,
    media_index: int | None = None,
    task_id: int | None = None,
    owned_id: int | None = None,
    token: str | None = None,
    work_id: int | None = None,
    author_external_id: str | None = None,
    work_external_id: str | None = None,
    old_version: str | None = None,
) -> bool:
    gc_path = ig_gc_directory() / f"{pub_id}.json"
    try:
        payload: dict = {
            "publication_id": pub_id,
            "file_path": file_path,
            "created_at": utcnow().isoformat(),
        }
        if isinstance(media_id, str) and media_id.isdigit():
            payload["media_id"] = media_id
        if isinstance(expected_dir, str) and expected_dir and "\x00" not in expected_dir:
            payload["expected_dir"] = expected_dir
        if isinstance(media_index, int) and not isinstance(media_index, bool) and media_index >= 0:
            payload["media_index"] = media_index
        if isinstance(task_id, int) and not isinstance(task_id, bool) and task_id > 0:
            payload["task_id"] = task_id
        if isinstance(owned_id, int) and not isinstance(owned_id, bool) and owned_id > 0:
            payload["owned_id"] = owned_id
        if isinstance(token, str) and token:
            payload["token"] = token
        if isinstance(work_id, int) and not isinstance(work_id, bool) and work_id > 0:
            payload["work_id"] = work_id
        if _is_valid_path_segment(author_external_id):
            payload["author_external_id"] = author_external_id
        if _is_valid_path_segment(work_external_id):
            payload["work_external_id"] = work_external_id
        if isinstance(old_version, str) and (_IG_PUB_ID_RE.match(old_version) or _IG_PUB_ID_16_RE.match(old_version)):
            payload["old_version"] = old_version
        write_journal(gc_path, payload)
        return True
    except OSError:
        logger.warning("写入 Instagram 旧文件垃圾回收清单失败 pub=%s", pub_id)
        return False


def _validate_ig_gc_entry(gc_file: Path, entry: dict | None, *, root: Path | None = None) -> dict | None:
    if not isinstance(entry, dict):
        return None
    pub_id = entry.get("publication_id")
    media_id = entry.get("media_id")
    file_raw = entry.get("file_path")
    if (
        not isinstance(pub_id, str)
        or not _IG_PUB_ID_RE.match(pub_id)
        or gc_file.name != f"{pub_id}.json"
        or not isinstance(media_id, str)
        or not media_id.isdigit()
    ):
        logger.warning("Instagram GC 清单字段不完整或身份不符，已隔离跳过 gc=%s", gc_file.name)
        return None

    provenance_keys = (
        "expected_dir", "task_id", "owned_id", "token",
        "author_external_id", "work_external_id", "work_id", "media_index",
    )
    has_provenance = any(entry.get(k) is not None for k in provenance_keys)

    expected_dir: Path | None = None
    if entry.get("expected_dir") is not None:
        raw_exp = entry.get("expected_dir")
        if not isinstance(raw_exp, str) or not raw_exp or "\x00" in raw_exp:
            logger.warning("Instagram GC 清单 expected_dir 非法，已隔离跳过 gc=%s", gc_file.name)
            return None
        cand_exp = Path(raw_exp)
        if ".." in cand_exp.parts or _has_symlink_component(cand_exp, root) or not _is_path_within_root(cand_exp, root):
            logger.warning("Instagram GC 清单 expected_dir 越界或含符号链接，已隔离跳过 gc=%s", gc_file.name)
            return None
        expected_dir = cand_exp

    author_ext = entry.get("author_external_id")
    work_ext = entry.get("work_external_id")
    if author_ext is not None or work_ext is not None:
        if not _is_valid_path_segment(author_ext) or not _is_valid_path_segment(work_ext):
            logger.warning("Instagram GC 清单作者/作品归属非法，已隔离跳过 gc=%s", gc_file.name)
            return None
        if root is not None:
            aw_raw = root / author_ext / work_ext.replace(":", "-")
            if _has_symlink_component(aw_raw, root):
                logger.warning("Instagram GC 清单作者/作品目录包含符号链接，已隔离跳过 gc=%s", gc_file.name)
                return None
            aw_resolved = (root.resolve() / author_ext / work_ext.replace(":", "-")).resolve()
            if expected_dir is not None and expected_dir.resolve() != aw_resolved:
                logger.warning("Instagram GC 清单 expected_dir 与作者/作品归属不一致，已隔离跳过 gc=%s", gc_file.name)
                return None
            expected_dir = aw_resolved

    task_id = entry.get("task_id")
    owned_id = entry.get("owned_id")
    token = entry.get("token")
    if task_id is not None or owned_id is not None:
        if (
            not isinstance(task_id, int)
            or isinstance(task_id, bool)
            or task_id <= 0
            or not isinstance(owned_id, int)
            or isinstance(owned_id, bool)
            or owned_id <= 0
        ):
            logger.warning("Instagram GC 清单父/子任务身份非法，已隔离跳过 gc=%s", gc_file.name)
            return None
    if token is not None and (not isinstance(token, str) or not token):
        logger.warning("Instagram GC 清单 token 非法，已隔离跳过 gc=%s", gc_file.name)
        return None

    media_index = entry.get("media_index")
    if media_index is not None and (
        not isinstance(media_index, int) or isinstance(media_index, bool) or media_index < 0
    ):
        logger.warning("Instagram GC 清单 media_index 非法，已隔离跳过 gc=%s", gc_file.name)
        return None

    old_version = entry.get("old_version")
    if old_version is not None and (
        not isinstance(old_version, str)
        or not (_IG_PUB_ID_RE.match(old_version) or _IG_PUB_ID_16_RE.match(old_version))
    ):
        logger.warning("Instagram GC 清单 old_version 非法，已隔离跳过 gc=%s", gc_file.name)
        return None

    # 含部分归属字段却丢失 expected_dir 时必须拒绝，避免回退为无目录约束删除。
    if has_provenance and expected_dir is None:
        logger.warning("Instagram GC 清单缺少 expected_dir，已隔离跳过 gc=%s", gc_file.name)
        return None

    # 仅自述 expected_dir 而无任何任务/作者/作品归属字段，不视为可信删除证据。
    has_task_identity = task_id is not None and owned_id is not None and bool(token)
    has_work_identity = author_ext is not None and work_ext is not None
    if expected_dir is not None and not has_task_identity and not has_work_identity:
        logger.warning("Instagram GC 清单仅含自述 expected_dir 且缺乏可验证归属，已隔离跳过 gc=%s", gc_file.name)
        return None

    validated_path = _validate_old_media_path(
        file_raw, media_id=media_id, root=root, expected_dir=expected_dir,
    )
    if validated_path is None:
        logger.warning("Instagram GC 清单路径非法、非规范或与目录/媒体身份不符，已隔离跳过 gc=%s", gc_file.name)
        return None

    actual_version = _extract_old_media_version(validated_path, media_id)
    if old_version is not None and actual_version != old_version:
        logger.warning("Instagram GC 清单 old_version 与文件版本不符，已隔离跳过 gc=%s", gc_file.name)
        return None

    actual_index = _extract_media_index(validated_path, media_id)
    if media_index is not None and actual_index != media_index:
        logger.warning("Instagram GC 清单 media_index 与文件名不符，已隔离跳过 gc=%s", gc_file.name)
        return None

    # 旧格式兼容仅允许无版本后缀的历史文件；版本化文件缺乏可信归属时一律拒绝删除。
    if not has_provenance and actual_version is not None:
        logger.warning("Instagram 旧格式 GC 清单缺少归属且指向版本化文件，已隔离跳过 gc=%s", gc_file.name)
        return None

    work_id = entry.get("work_id")
    if work_id is not None and (not isinstance(work_id, int) or isinstance(work_id, bool) or work_id <= 0):
        logger.warning("Instagram GC 清单 work_id 非法，已隔离跳过 gc=%s", gc_file.name)
        return None

    return {
        "publication_id": pub_id,
        "media_id": media_id,
        "path": validated_path,
        "expected_dir": expected_dir,
        "has_provenance": has_provenance,
        "has_full_provenance": bool(expected_dir is not None and has_task_identity and has_work_identity),
        "task_id": task_id,
        "owned_id": owned_id,
        "token": token,
        "work_id": work_id,
        "author_external_id": author_ext,
        "work_external_id": work_ext,
        "old_version": actual_version,
    }


def _verify_gc_superseding_asset(
    ref_db,
    meta: dict,
    old_path: Path,
    *,
    root: Path | None = None,
) -> tuple[bool, str | None]:
    """统一核验 DB 中是否存在同媒体、同目录、身份匹配且实际存在的非空非链接普通替代文件。

    资产表为空、替代文件缺失/空文件/非常规文件/大小不符或目录/归属不一致时一律保留并隔离。
    """
    import stat

    media_id = meta["media_id"]
    rows = list(
        ref_db.execute(
            select(
                PlatformMediaAsset.file_path,
                PlatformMediaAsset.size_bytes,
                PlatformMediaAsset.work_id,
                PlatformWork.external_work_id,
                PlatformAuthor.external_user_id,
            )
            .outerjoin(PlatformWork, PlatformMediaAsset.work_id == PlatformWork.id)
            .outerjoin(PlatformAuthor, PlatformWork.author_id == PlatformAuthor.id)
            .where(
                PlatformMediaAsset.platform == "instagram",
                PlatformMediaAsset.external_media_id == media_id,
                PlatformMediaAsset.file_path.is_not(None),
            )
        )
    )
    if not rows:
        return False, "no_superseding_asset"
    try:
        old_resolved = old_path.resolve()
        old_norm = os.path.normcase(str(old_resolved))
        old_parent_norm = os.path.normcase(str(old_resolved.parent))
        old_exists = old_path.exists()
    except (OSError, ValueError):
        return False, "invalid_old_parent"
    declared_work_id = meta.get("work_id")
    declared_author_ext = meta.get("author_external_id")
    declared_work_ext = meta.get("work_external_id")
    matched_identity = False
    verified_real_file = False
    last_file_reason = "missing_superseding_file"
    for fp_raw, row_size_bytes, row_work_id, row_work_ext, row_author_ext in rows:
        if not isinstance(fp_raw, str) or not fp_raw or "\x00" in fp_raw:
            return False, "invalid_asset_path"
        rp = Path(fp_raw)
        if ".." in rp.parts or _has_symlink_component(rp, root):
            return False, "asset_symlink"
        try:
            rp_resolved = rp.resolve()
            asset_parent_norm = os.path.normcase(str(rp_resolved.parent))
        except (OSError, ValueError):
            return False, "invalid_asset_path"
        if asset_parent_norm != old_parent_norm:
            return False, "asset_dir_mismatch"
        work_ok = declared_work_id is None or row_work_id == declared_work_id
        author_ext_ok = declared_author_ext is None or row_author_ext == declared_author_ext
        work_ext_ok = declared_work_ext is None or row_work_ext == declared_work_ext
        if not (work_ok and author_ext_ok and work_ext_ok):
            continue
        matched_identity = True
        if os.path.normcase(str(rp_resolved)) == old_norm:
            last_file_reason = "superseding_same_as_old"
            continue
        try:
            if old_exists and rp.exists() and os.path.samefile(rp, old_path):
                last_file_reason = "superseding_same_as_old"
                continue
            st = os.lstat(rp)
        except OSError:
            last_file_reason = "missing_superseding_file"
            continue
        if not stat.S_ISREG(st.st_mode):
            last_file_reason = "superseding_not_regular_file"
            continue
        if st.st_size <= 0:
            last_file_reason = "empty_superseding_file"
            continue
        if row_size_bytes is not None and row_size_bytes > 0 and st.st_size != row_size_bytes:
            last_file_reason = "superseding_size_mismatch"
            continue
        verified_real_file = True
    if not matched_identity:
        return False, "asset_identity_mismatch"
    if not verified_real_file:
        return False, last_file_reason
    return True, None


def _process_ig_gc_entries(
    root: Path | None = None,
    *,
    deadline: float | None = None,
    max_items: int | None = None,
    _stats: dict | None = None,
) -> int:
    global _IG_GC_RECOVERY_CURSOR
    gc_dir = ig_gc_directory()
    if not gc_dir.exists():
        if _stats is not None:
            _stats["checked"] = 0
        return 0
    files = sorted(gc_dir.glob("*.json"))
    ordered = _slice_from_cursor(files, _IG_GC_RECOVERY_CURSOR)
    cleaned = 0
    checked = 0
    for gc_file in ordered:
        if deadline is not None and time.monotonic() >= deadline:
            break
        if max_items is not None and checked >= max_items:
            break
        checked += 1
        _IG_GC_RECOVERY_CURSOR = gc_file.name
        try:
            entry = json.loads(gc_file.read_text(encoding="utf-8"))
            meta = _validate_ig_gc_entry(gc_file, entry, root=root)
            if meta is None:
                continue
            old_path = meta["path"]
            media_id = meta["media_id"]
            old_version = meta["old_version"]
            if _is_active_publication_version(meta["publication_id"]) or _is_active_publication_version(old_version):
                continue
            protected, reason = _journal_protects_path(
                old_path, media_id=media_id, old_version=old_version, root=root,
            )
            if protected:
                logger.warning("Instagram GC 跳过受发布清单保护的文件 gc=%s reason=%s", gc_file.name, reason)
                continue
            with get_sync_db() as ref_db:
                try:
                    _lock_parent_and_child(ref_db, meta["task_id"], meta["owned_id"], nowait=True)
                except Exception as lock_exc:
                    if _is_lock_not_available_error(lock_exc):
                        _safe_rollback(ref_db)
                        logger.info("Instagram GC 遇到任务行锁争用（NOWAIT），保留现场稍后重试 gc=%s", gc_file.name)
                        continue
                    raise
                # 等锁期间重新读取并核验 GC 清单、活跃发布与发布清单保护。
                fresh_raw = json.loads(gc_file.read_text(encoding="utf-8"))
                fresh_meta = _validate_ig_gc_entry(gc_file, fresh_raw, root=root)
                if fresh_meta is None or fresh_meta["path"] != old_path:
                    _safe_rollback(ref_db)
                    continue
                if _is_active_publication_version(fresh_meta["publication_id"]) or _is_active_publication_version(fresh_meta["old_version"]):
                    _safe_rollback(ref_db)
                    continue
                protected, reason = _journal_protects_path(
                    old_path, media_id=media_id, old_version=fresh_meta["old_version"], root=root,
                )
                if protected:
                    logger.warning("Instagram GC 锁内核验发现发布清单保护该文件，保留 gc=%s reason=%s", gc_file.name, reason)
                    _safe_rollback(ref_db)
                    continue
                asset_rows = _asset_rows_snapshot(ref_db)
                if _is_path_referenced_by_asset(ref_db, old_path, _asset_rows=asset_rows):
                    gc_file.unlink(missing_ok=True)
                    sync_directory(gc_file.parent)
                    _safe_rollback(ref_db)
                    cleaned += 1
                    continue
                trusted, trust_reason = _verify_gc_superseding_asset(ref_db, fresh_meta, old_path, root=root)
                if not trusted:
                    logger.warning(
                        "Instagram GC 缺乏可信同媒体同目录替代资产，保留并隔离文件 gc=%s media=%s reason=%s",
                        gc_file.name, media_id, trust_reason,
                    )
                    _safe_rollback(ref_db)
                    continue
                old_path.unlink(missing_ok=True)
                if old_path.parent.exists():
                    # 即使文件在上一轮已删除，仍必须确认目录持久化后再删除 GC 清单。
                    sync_directory(old_path.parent)
                gc_file.unlink(missing_ok=True)
                sync_directory(gc_file.parent)
                _safe_rollback(ref_db)
                cleaned += 1
        except FileNotFoundError:
            continue
        except (OSError, json.JSONDecodeError, UnicodeDecodeError, ValueError, TypeError):
            logger.warning("Instagram GC 清单损坏或路径非法，已隔离跳过 gc=%s", gc_file.name)
        except Exception:
            logger.warning("Instagram GC 清理暂未完成，保留清单等待重试 gc=%s", gc_file.name)
    if _stats is not None:
        _stats["checked"] = checked
    return cleaned


def _collect_orphan_ig_markers(
    db,
    *,
    root: Path | None = None,
    deadline: float | None = None,
    max_journals: int | None = None,
) -> int:
    """安全回收无任何发布清单引用的孤立 Instagram marker；旧 16 位清单仅保护自身 marker/前缀，
    且扫描受 deadline/max_journals 约束时若无法完整扫描全部清单则直接放弃删除。"""
    markers = set(
        db.scalars(select(SystemConfig.key).where(SystemConfig.key.startswith(_IG_PUB_MARKER_PREFIX)))
    )
    if not markers:
        return 0
    pub_dir = ig_publication_directory()
    if pub_dir.exists():
        journals = sorted(pub_dir.glob("*.json"))
        if max_journals is not None and len(journals) > max_journals:
            return 0
        for journal in journals:
            if deadline is not None and time.monotonic() >= deadline:
                return 0
            entry = _read_ig_journal(journal)
            if entry is None:
                if journal.exists():
                    return 0
                continue
            validated = _validate_ig_journal_entry(journal, entry, root=root)
            if validated is not None:
                markers.discard(validated["marker"])
                continue
            legacy_key = _is_legacy_16hex_journal(journal, entry, root=root)
            if legacy_key is not None:
                if len(legacy_key) == len(_IG_PUB_MARKER_PREFIX) + 32:
                    markers.discard(legacy_key)
                else:
                    for m in list(markers):
                        if m.startswith(legacy_key):
                            markers.discard(m)
                logger.warning("Instagram 隔离旧版 16 位发布清单，仅保护其匹配 marker journal=%s", journal.name)
                continue
            # 结构损坏/缺字段/错配的清单仍可能关联某个已提交 marker，中止本轮回收避免误删提交证明。
            return 0
        sync_directory(pub_dir)
    if not markers:
        return 0
    deleted = 0
    keys = sorted(markers)
    for offset in range(0, len(keys), 500):
        batch = keys[offset:offset + 500]
        rows = list(db.scalars(select(SystemConfig).where(SystemConfig.key.in_(batch))))
        for row in rows:
            db.delete(row)
            deleted += 1
    db.commit()
    return deleted


def _check_ig_publication_committed(marker_key: str) -> bool | None:
    """严格仅凭本次发布的唯一 SystemConfig 标记核实提交结果；绝不匹配历史资产字段。"""
    try:
        with get_sync_db() as check_db:
            value = check_db.scalar(
                select(SystemConfig.value).where(SystemConfig.key == marker_key)
            )
            return value == "committed"
    except Exception:
        logger.warning("无法用独立会话核实 Instagram 媒体发布标记，保留恢复材料 marker=%s", marker_key)
        return None


def _confirm_ig_publication_after_error(marker_key: str, journal_path: Path, target: Path) -> bool | None:
    """提交异常后先核对唯一 marker；若已被其他恢复者结算，仅凭不可变版本路径确认提交。"""
    committed = _check_ig_publication_committed(marker_key)
    if committed is True or committed is None:
        return committed
    if not journal_path.exists():
        try:
            with get_sync_db() as check_db:
                if _is_path_referenced_by_asset(check_db, target):
                    return True
        except Exception:
            return None
    return False


def _settle_ig_publication(
    journal: Path,
    *,
    committed: bool,
    root: Path | None = None,
    db=None,
) -> bool:
    """幂等结算单条 Instagram 发布清单；仅在必要清理与目录同步持久化完成后才删除清单。"""
    entry = _validate_ig_journal_entry(journal, _read_ig_journal(journal), root=root)
    if entry is None:
        return False
    target = Path(entry["target"])
    temporary = Path(entry["temporary"])
    marker_key = entry["marker"]
    pub_id = entry["publication_id"]
    media_id = entry["media_id"]
    if committed:
        old_file_raw = entry.get("old_file_path")
        if old_file_raw:
            old_path = _validate_old_media_path(
                old_file_raw,
                media_id=media_id,
                root=root,
                expected_dir=target.parent,
                excluded_paths=(target, temporary),
            )
            if old_path is None:
                logger.warning("Instagram 已提交清单中的旧文件路径未通过归属校验，保留该文件 journal=%s", journal.name)
            else:
                old_version = _extract_old_media_version(old_path, media_id)
                persist_gc = False
                try:
                    def _cleanup_old_locked(ref_db) -> bool:
                        protected, reason = _journal_protects_path(
                            old_path,
                            media_id=media_id,
                            old_version=old_version,
                            root=root,
                            ignore_journal=journal,
                        )
                        if protected:
                            logger.warning(
                                "Instagram 直接旧文件清理发现目标仍受活跃或未结算发布保护，保留文件 journal=%s reason=%s",
                                journal.name, reason,
                            )
                            return True
                        asset_rows = _asset_rows_snapshot(ref_db)
                        if _is_path_referenced_by_asset(ref_db, old_path, _asset_rows=asset_rows):
                            return False
                        proof_meta = {
                            "media_id": media_id,
                            "work_id": entry.get("work_id"),
                            "author_external_id": entry.get("author_external_id"),
                            "work_external_id": entry.get("work_external_id"),
                        }
                        trusted, trust_reason = _verify_gc_superseding_asset(
                            ref_db, proof_meta, old_path, root=root,
                        )
                        if not trusted:
                            logger.warning(
                                "Instagram 直接旧文件清理缺乏可信替代文件，保留旧文件并记录待处理 GC journal=%s media=%s reason=%s",
                                journal.name, media_id, trust_reason,
                            )
                            return True
                        old_path.unlink(missing_ok=True)
                        if old_path.parent.exists():
                            sync_directory(old_path.parent)
                        return False

                    if db is not None:
                        persist_gc = _cleanup_old_locked(db)
                    else:
                        with get_sync_db() as ref_db:
                            try:
                                _lock_parent_and_child(ref_db, entry.get("task_id"), entry.get("owned_id"), nowait=True)
                            except Exception as lock_exc:
                                if _is_lock_not_available_error(lock_exc):
                                    _safe_rollback(ref_db)
                                    logger.warning(
                                        "Instagram 直接旧文件清理遇到任务行锁争用（NOWAIT），保留清单等待重试 journal=%s",
                                        journal.name,
                                    )
                                    return False
                                raise
                            persist_gc = _cleanup_old_locked(ref_db)
                            _safe_rollback(ref_db)
                except Exception:
                    logger.warning("清理已被替换的旧 Instagram 媒体文件失败，转入 GC 重试清单")
                    persist_gc = True
                if persist_gc and not _persist_ig_gc_entry(
                    pub_id,
                    str(old_path),
                    media_id=media_id,
                    expected_dir=str(target.parent.resolve()),
                    media_index=entry.get("media_index"),
                    task_id=entry.get("task_id"),
                    owned_id=entry.get("owned_id"),
                    token=entry.get("token"),
                    work_id=entry.get("work_id"),
                    author_external_id=entry.get("author_external_id"),
                    work_external_id=entry.get("work_external_id"),
                    old_version=old_version,
                ):
                    return False
        try:
            journal.unlink(missing_ok=True)
            if journal.parent.exists():
                sync_directory(journal.parent)
        except OSError:
            logger.warning("删除已提交 Instagram 发布清单失败，保留现场 journal=%s", journal.name)
            return False
        # 清单持久移除后才清理 marker，防止异常重启误判为未提交。
        try:
            if db is not None:
                row = db.scalar(select(SystemConfig).where(SystemConfig.key == marker_key))
                if row is not None:
                    db.delete(row)
                    db.commit()
            else:
                with get_sync_db() as marker_db:
                    row = marker_db.scalar(
                        select(SystemConfig).where(SystemConfig.key == marker_key)
                    )
                    if row is not None:
                        marker_db.delete(row)
                        marker_db.commit()
        except Exception:
            logger.warning("清理 Instagram 媒体发布标记失败 marker=%s", marker_key)
        return True

    # 明确未提交：按规范物理路径与 samefile 双重核验 target 与 temporary 均无资产引用，且每次均须完成目录同步。
    try:
        if db is not None:
            asset_rows = _asset_rows_snapshot(db)
            any_ref = _is_path_referenced_by_asset(db, target, _asset_rows=asset_rows) or _is_path_referenced_by_asset(
                db, temporary, _asset_rows=asset_rows
            )
        else:
            with get_sync_db() as ref_db:
                asset_rows = _asset_rows_snapshot(ref_db)
                any_ref = _is_path_referenced_by_asset(ref_db, target, _asset_rows=asset_rows) or _is_path_referenced_by_asset(
                    ref_db, temporary, _asset_rows=asset_rows
                )
        if any_ref:
            logger.warning("Instagram 未提交结算发现资产仍引用目标或临时路径，保留现场 journal=%s", journal.name)
            return False
        temporary.unlink(missing_ok=True)
        target.unlink(missing_ok=True)
        if target.parent.exists():
            sync_directory(target.parent)
        if temporary.parent.exists() and temporary.parent.resolve() != target.parent.resolve():
            sync_directory(temporary.parent)
        journal.unlink(missing_ok=True)
        if journal.parent.exists():
            sync_directory(journal.parent)
        return True
    except OSError:
        logger.warning("补偿清理未提交 Instagram 媒体文件失败，保留清单等待重试 journal=%s", journal.name)
        return False


def recover_instagram_publications(
    root: Path | None = None,
    *,
    max_items: int | None = None,
    time_budget_seconds: float | None = None,
) -> int:
    """幂等恢复所有未结算的 Instagram 媒体发布清单、旧文件 GC 清单及孤立 marker。

    互斥协议（统一锁序：parent_task -> owned_child）：
    1. 跳过本进程仍活跃的 publication_id；
    2. 先锁 parent_task，再锁 owned_id（与发布者锁序一致）；
    3. 锁内重新读取并严格校验清单、核对锁前锁后身份一致、再查活跃集合、再查唯一 marker；
    4. 若未提交但任务仍以原令牌处于 downloading，或任何资产按规范物理路径引用 target/temporary，绝不删除。
    """
    global _IG_PUB_RECOVERY_CURSOR, _IG_RECOVERY_PREFER_GC
    now_mono = time.monotonic()
    deadline = (now_mono + time_budget_seconds) if time_budget_seconds is not None else None
    pub_dir = ig_publication_directory()
    gc_dir = ig_gc_directory()
    journals = sorted(pub_dir.glob("*.json")) if pub_dir.exists() else []
    gc_files = sorted(gc_dir.glob("*.json")) if gc_dir.exists() else []
    if max_items is None:
        pub_budget = None
    elif not gc_files:
        pub_budget = max_items
    elif not journals:
        pub_budget = 0
    elif max_items == 1:
        pub_budget = 0 if _IG_RECOVERY_PREFER_GC else 1
        _IG_RECOVERY_PREFER_GC = not _IG_RECOVERY_PREFER_GC
    else:
        gc_reserve = min(len(gc_files), max(1, max_items // 2))
        pub_budget = max_items - gc_reserve
    pub_deadline = deadline
    if deadline is not None and journals and gc_files:
        pub_deadline = min(deadline, now_mono + max(0.0, deadline - now_mono) * 0.5)
    settled = 0
    checked = 0
    if journals and (pub_budget is None or pub_budget > 0):
        ordered = _slice_from_cursor(journals, _IG_PUB_RECOVERY_CURSOR)
        for journal in ordered:
            if pub_deadline is not None and time.monotonic() >= pub_deadline:
                break
            if pub_budget is not None and checked >= pub_budget:
                break
            checked += 1
            _IG_PUB_RECOVERY_CURSOR = journal.name
            try:
                entry = _validate_ig_journal_entry(journal, _read_ig_journal(journal), root=root)
                if entry is None:
                    continue
                pub_id = entry["publication_id"]
                with _ACTIVE_IG_PUBLICATIONS_LOCK:
                    if pub_id in _ACTIVE_IG_PUBLICATIONS:
                        continue
                with get_sync_db() as rec_db:
                    try:
                        parent_task, _ = _lock_parent_and_child(rec_db, entry["task_id"], entry["owned_id"], nowait=True)
                    except Exception as lock_exc:
                        if _is_lock_not_available_error(lock_exc):
                            _safe_rollback(rec_db)
                            logger.info("Instagram 发布清单恢复遇到任务行锁争用（NOWAIT），保留现场稍后重试 journal=%s", journal.name)
                            continue
                        raise
                    # 等锁期间清单可能已被发布者或其他恢复者结算或改变身份。
                    fresh_entry = _validate_ig_journal_entry(
                        journal, _read_ig_journal(journal), root=root
                    )
                    if fresh_entry is None:
                        _safe_rollback(rec_db)
                        continue
                    if (
                        fresh_entry["owned_id"] != entry["owned_id"]
                        or fresh_entry["token"] != entry["token"]
                        or fresh_entry["target"] != entry["target"]
                        or fresh_entry["temporary"] != entry["temporary"]
                    ):
                        _safe_rollback(rec_db)
                        continue
                    with _ACTIVE_IG_PUBLICATIONS_LOCK:
                        if fresh_entry["publication_id"] in _ACTIVE_IG_PUBLICATIONS:
                            _safe_rollback(rec_db)
                            continue
                    marker_value = rec_db.scalar(
                        select(SystemConfig.value).where(SystemConfig.key == fresh_entry["marker"])
                    )
                    if marker_value == "committed":
                        if _settle_ig_publication(journal, committed=True, root=root, db=rec_db):
                            settled += 1
                        else:
                            _safe_rollback(rec_db)
                        continue
                    if (
                        parent_task is not None
                        and parent_task.status == "downloading"
                        and parent_task.celery_task_id == fresh_entry["token"]
                    ):
                        _safe_rollback(rec_db)
                        continue
                    asset_rows = _asset_rows_snapshot(rec_db)
                    if _is_path_referenced_by_asset(
                        rec_db, Path(fresh_entry["target"]), _asset_rows=asset_rows
                    ) or _is_path_referenced_by_asset(
                        rec_db, Path(fresh_entry["temporary"]), _asset_rows=asset_rows
                    ):
                        logger.warning(
                            "Instagram 未提交发布目标或临时路径仍被资产引用，保留文件与清单 journal=%s",
                            journal.name,
                        )
                        _safe_rollback(rec_db)
                        continue
                    if _settle_ig_publication(journal, committed=False, root=root, db=rec_db):
                        settled += 1
                    _safe_rollback(rec_db)
            except Exception:
                logger.warning("Instagram 发布清单恢复暂未完成，已保留现场 journal=%s", journal.name)
    remaining_gc = (max_items - checked) if max_items is not None else None
    gc_stats: dict = {"checked": 0}
    if gc_files and (remaining_gc is None or remaining_gc > 0) and (deadline is None or time.monotonic() < deadline):
        _process_ig_gc_entries(root=root, deadline=deadline, max_items=remaining_gc, _stats=gc_stats)
    total_checked = checked + gc_stats.get("checked", 0)
    remaining_marker = (max_items - total_checked) if max_items is not None else None
    if (deadline is None or time.monotonic() < deadline) and (remaining_marker is None or remaining_marker > 0):
        try:
            with get_sync_db() as marker_db:
                _collect_orphan_ig_markers(
                    marker_db,
                    root=root,
                    deadline=deadline,
                    max_journals=remaining_marker,
                )
        except Exception:
            logger.warning("Instagram 孤立发布标记回收暂未完成，将在下个周期重试")
    return settled


def _safe_rollback(session) -> None:
    """安全回滚会话；若会话已处于 committed/失效状态，不让回滚异常阻断补偿与独立收尾。"""
    if session is None:
        return
    try:
        session.rollback()
    except SQLAlchemyError:
        pass


def _child_owned_by_other(locked_child, parent_task_id) -> bool:
    """统一判断子任务是否已取消、已完成或由其他执行接管/预约。"""
    if locked_child is None:
        return True
    if locked_child.status in {"cancelled", "completed"}:
        return True
    if locked_child.id != parent_task_id and (
        locked_child.status == "downloading" or locked_child.celery_task_id is not None
    ):
        return True
    return False


def history_pending(db, state):
    """同作者同内容的历史补齐仍会继续时，首次增量检查才可以提前结束。"""
    history = db.scalar(
        select(PlatformSubscriptionState).where(
            PlatformSubscriptionState.author_id == state.author_id,
            PlatformSubscriptionState.content_kind == state.content_kind,
            PlatformSubscriptionState.scan_mode == "history",
        )
    )
    return bool(history and history.enabled and not history.history_complete)


_auto_check_cache = {"value": True, "until": 0.0}


def auto_check_enabled(db):
    # 与抖音一致，以网页保存的运行时配置为准，不读 .env 快照；10 秒短缓存只为减少逐请求查询。
    now = time.monotonic()
    if now >= _auto_check_cache["until"]:
        _auto_check_cache["value"] = bool(
            get_runtime_config_sync(db).get("auto_check_enabled", True)
        )
        _auto_check_cache["until"] = now + 10
    return _auto_check_cache["value"]


def emit(message, **values):
    print(json.dumps({"message": message, **values}, ensure_ascii=False), flush=True)


def public_query_info(value):
    """Only persist the public doc ID and Relay provider names, never page tokens."""
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        return None
    docid, providers = value
    if not isinstance(docid, str) or not docid.isdigit() or len(docid) > 64:
        return None
    if providers is None:
        providers = []
    if not isinstance(providers, (tuple, list)) or len(providers) > 256:
        return None
    if any(
        not isinstance(name, str) or re.fullmatch(r"[A-Za-z0-9_]{1,256}", name) is None
        for name in providers
    ):
        return None
    return docid, list(providers)


def validate_profile_response(payload):
    """Do not let upstream turn an invalid GraphQL response into a missing user."""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict) or "user" not in data or payload.get("errors"):
        raise InstagramStop(
            "profile_response_invalid",
            "Instagram 未返回有效的作者资料，扫描未完成并保留断点；请稍后重试，持续出现时需更新解析器",
        )
    user = data["user"]
    if user is None:
        raise InstagramStop("not_found", "作者不存在或当前会话无法访问")
    if (
        not isinstance(user, dict)
        or not str(user.get("id") or user.get("pk") or "").isdigit()
        or not isinstance(user.get("username"), str)
        or not user["username"].strip()
    ):
        raise InstagramStop(
            "profile_response_invalid",
            "Instagram 作者资料结构不完整，扫描未完成并保留断点",
        )


def verify_mp4(path):
    """验证完整容器及视频轨道；不能把任意带 ftyp 的响应当成视频。"""
    with open(path, "rb") as handle:

        def boxes(start, end):
            offset = start
            while offset < end:
                handle.seek(offset)
                header = handle.read(8)
                if len(header) != 8:
                    raise ValueError("MP4 容器截断")
                size, kind = int.from_bytes(header[:4], "big"), header[4:]
                length = 8
                if size == 1:
                    large = handle.read(8)
                    if len(large) != 8:
                        raise ValueError("MP4 容器截断")
                    size, length = int.from_bytes(large, "big"), 16
                elif size == 0:
                    size = end - offset
                if size < length or offset + size > end:
                    raise ValueError("MP4 容器长度无效")
                yield kind, offset + length, offset + size
                offset += size

        top = list(boxes(0, path.stat().st_size))
        if not any(
            kind == b"ftyp" and end - start >= 8 for kind, start, end in top
        ) or not any(kind == b"mdat" and end > start for kind, start, end in top):
            raise ValueError("MP4 缺少文件标识或媒体数据")
        for kind, start, end in top:
            if kind != b"moov":
                continue
            for track, a, b in boxes(start, end):
                if track != b"trak":
                    continue
                for media, c, d in boxes(a, b):
                    if media != b"mdia":
                        continue
                    for item, e, f in boxes(c, d):
                        if item == b"hdlr" and f - e >= 12:
                            handle.seek(e + 8)
                            if handle.read(4) == b"vide":
                                return
        raise ValueError("MP4 没有可用视频轨道")


class Runtime:
    def __init__(self, task_id, token, lease):
        self.db = get_sync_db()
        self.gate_db = get_sync_db()
        self.malformed_streak = self.skipped_works = self.unretried_works = 0
        self.current_run_id = None
        self.task_id, self.token, self.lease = task_id, token, lease
        self.task = self.db.get(PlatformDownloadTask, task_id)
        init_opts = json.loads(self.task.instagram_options or "{}") if self.task else {}
        self.expected_state_id = init_opts.get("state_id")
        bind_download_attempt(self.db, task_id, token, PlatformDownloadTask)
        self.cookie, self.proxy, self.fingerprint = connection(self.gate_db)
        self.gate_db.commit()
        self.testing = self.task.source_type == "session"
        self.deadline = time.monotonic() + settings.snapshot().INSTAGRAM_BATCH_SECONDS
        self.last_heartbeat = 0
        self.requests_session = None

    def check(self):
        from app.services.external_download_coordination import check_external_execution

        check_external_execution("instagram", self.task_id, self.token)
        if not self.lease.owned():
            raise InstagramStop(
                "coordination_unavailable",
                "Instagram 执行租约已失效",
                utcnow() + timedelta(seconds=60),
            )
        self.gate_db.expire_all()
        options = json.loads(self.task.instagram_options or "{}")
        if (
            self.testing
            and options.get("fingerprint", self.fingerprint) != self.fingerprint
        ):
            raise InstagramStop(
                "session_changed", "该检测对应旧会话，请查看新会话检测任务"
            )
        state = (
            self.gate_db.get(PlatformSubscriptionState, options["state_id"])
            if options.get("state_id")
            else None
        )
        if state:
            if state.task_id != self.task_id:
                raise InstagramStop("task_superseded", "订阅任务归属已变更，旧执行已忽略")
            author = self.gate_db.get(PlatformAuthor, state.author_id)
            if (
                not state.enabled
                or not state.manual
                and (
                    not author.is_subscribed
                    or not auto_check_enabled(self.gate_db)
                )
            ):
                raise InstagramStop(
                    "subscription_paused", "该内容的订阅或历史补采已暂停"
                )
        self.gate_db.rollback()
        if time.monotonic() >= self.deadline:
            raise InstagramStop(
                "time_budget",
                "本片时间已用完，已保存进度",
                utcnow() + timedelta(seconds=60),
            )
        if time.monotonic() - self.last_heartbeat >= 5:
            emit("Instagram 正在执行", event="heartbeat")
            self.last_heartbeat = time.monotonic()

    def send(self, original, request, **kwargs):
        self.check()
        parsed = urlsplit(request.url)
        host = (parsed.hostname or "").lower()
        allowed = any(
            host == domain or host.endswith("." + domain)
            for domain in ("instagram.com", "cdninstagram.com", "fbcdn.net")
        )
        if (
            not allowed
            or parsed.scheme != "https"
            or parsed.port not in {None, 443}
            or parsed.username
            or parsed.password
        ):
            raise InstagramStop("unsafe_url", "引擎返回了不受信任的网络目标，已停止")
        api = host == "instagram.com" or host.endswith(".instagram.com")
        if api and any(
            part in parsed.path.lower()
            for part in ("/accounts/login", "/challenge", "/checkpoint")
        ):
            block_account(
                self.gate_db,
                "checkpoint"
                if "/accounts/login" not in parsed.path.lower()
                else "auth_required",
                expected_fingerprint=self.fingerprint,
            )
        # 每个 Session.send 都经过门禁，因此重试与重定向也占接口预算。
        self.gate_db.expire_all()
        _, proxy, latest = connection(self.gate_db)
        self.gate_db.commit()
        if latest != self.fingerprint:
            raise InstagramStop("session_changed", "会话或出口已变更，请重新检测会话")
        # requests 的 stream 只控制响应读取方式；静态脚本和媒体均不是账号接口。
        if api:
            while True:
                wait = reserve_request(
                    self.gate_db, fingerprint=self.fingerprint, testing=self.testing
                )
                if not wait:
                    break
                for _ in range(max(1, int(wait * 4))):
                    self.check()
                    time.sleep(min(0.25, wait))
        else:
            # CDN 不计接口预算，但仍检查会话、开关、熔断与协调状态。
            row = account_state(self.gate_db)
            if not settings.snapshot().INSTAGRAM_ENABLED and not self.testing:
                self.gate_db.rollback()
                raise InstagramStop("disabled", "Instagram 采集已暂停")
            if (
                not self.testing and (
                    row.status != "ready" or row.validated_fingerprint != self.fingerprint
                )
                or row.cooldown_until
                and row.cooldown_until > utcnow()
            ):
                until = row.cooldown_until
                self.gate_db.rollback()
                raise InstagramStop(
                    "auth_required", "会话不可用，已停止媒体请求", until
                )
            self.gate_db.rollback()
        kwargs["proxies"] = {"http": proxy, "https": proxy} if proxy else {}
        kwargs["timeout"] = max(1, min(30, self.deadline - time.monotonic()))
        if not api:
            method = str(getattr(request, "method", None) or "GET").upper()
            body = getattr(request, "body", None)
            if method not in {"GET", "HEAD"} or body not in (None, b"", ""):
                raise InstagramStop(
                    "unsafe_redirect",
                    "已阻止向非 API 媒体域名发送非 GET/HEAD 或带请求体的请求",
                )
            # 非 API（CDN/静态资源）最终发送前仅保留严格的安全媒体头白名单，
            # 防止重定向携带 X-CSRFToken、X-IG-WWW-Claim 等任何 API/自定义头。
            for header_name in list(request.headers.keys()):
                if str(header_name).lower() not in _IG_CDN_SAFE_HEADERS:
                    request.headers.pop(header_name, None)
        try:
            response = original(request, **kwargs)
        except requests.RequestException:
            raise InstagramStop(
                "network_error",
                "Instagram 网络连接未完成，稍后重试",
                utcnow() + timedelta(minutes=5),
            ) from None
        location = response.headers.get("location", "").lower()
        if api and (response.status_code == 401 or "/accounts/login" in location):
            _safe_close_response(response)
            block_account(self.gate_db, "auth_required", expected_fingerprint=self.fingerprint)
        if api and any(part in location for part in ("/challenge", "/checkpoint")):
            _safe_close_response(response)
            block_account(self.gate_db, "checkpoint", expected_fingerprint=self.fingerprint)
        if response.status_code == 429:
            after = response.headers.get("Retry-After")
            _safe_close_response(response)
            if api:
                block_account(self.gate_db, "rate_limited", after, expected_fingerprint=self.fingerprint)
            # CDN 429 仅延期当前任务，不应污染或冷却账号 API 会话。
            delay = 300
            try:
                delay = max(60, min(86400, int(float(after))))
            except (TypeError, ValueError):
                pass
            raise InstagramStop(
                "cdn_rate_limited",
                "Instagram CDN 请求受限，当前任务稍后重试",
                utcnow() + timedelta(seconds=delay),
            )
        if api and (
            response.status_code in {400, 403}
            or "json" in response.headers.get("content-type", "")
            or parsed.path in {"/api/graphql", "/graphql/query"}
        ):
            try:
                payload = response.json()
            except ValueError:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            # 只分析错误字段，作品正文中出现这些词不能触发账号熔断。
            evidence = " ".join(
                str(payload.get(key) or "")
                for key in (
                    "message",
                    "error_type",
                    "checkpoint_url",
                    "challenge",
                    "errors",
                )
            ).lower()
            if (
                payload.get("challenge")
                or payload.get("checkpoint_url")
                or any(
                    word in evidence
                    for word in (
                        "challenge_required",
                        "checkpoint_required",
                        "consent_required",
                        "feedback_required",
                    )
                )
            ):
                _safe_close_response(response)
                block_account(self.gate_db, "checkpoint", expected_fingerprint=self.fingerprint)
            if "login_required" in evidence or "not logged in" in evidence:
                _safe_close_response(response)
                block_account(self.gate_db, "auth_required", expected_fingerprint=self.fingerprint)
            if any(
                word in evidence
                for word in (
                    "rate_limit_error",
                    "please wait a few minutes",
                    "too many requests",
                )
            ):
                _safe_close_response(response)
                block_account(self.gate_db, "rate_limited", expected_fingerprint=self.fingerprint)
            if (
                parsed.path == "/api/graphql"
                and response.status_code == 200
                and request.headers.get("X-FB-Friendly-Name")
                == "PolarisProfilePageContentQuery"
            ):
                try:
                    validate_profile_response(payload)
                except InstagramStop:
                    _safe_close_response(response)
                    raise
            if parsed.path == "/graphql/query" and response.status_code == 200:
                values = payload.get("data")
                candidates = []
                if isinstance(values, dict):
                    for value in values.values():
                        if isinstance(value, dict):
                            candidates.append(value)
                            candidates.extend(
                                child
                                for child in value.values()
                                if isinstance(child, dict)
                            )
                page = next(
                    (
                        value
                        for value in candidates
                        if isinstance(value.get("edges"), list)
                    ),
                    None,
                )
                info = page.get("page_info") if page else None
                if (
                    not isinstance(info, dict)
                    or not isinstance(info.get("has_next_page"), bool)
                    or info["has_next_page"]
                    and not info.get("end_cursor")
                ):
                    _safe_close_response(response)
                    raise InstagramStop(
                        "parse_error", "上游分页结构未通过验证，保留断点等待修复"
                    )
        if response.status_code >= 400:
            if not api and kwargs.get("stream", False):
                _safe_close_response(response)
                raise ValueError("媒体文件已失效或当前会话不可访问")
            code = (
                "not_found"
                if response.status_code == 404
                else "access_denied"
                if response.status_code == 403
                else "upstream_error"
            )
            _safe_close_response(response)
            raise InstagramStop(
                code,
                "内容已失效、不可访问或上游请求失败，请核对账号权限和链接",
                utcnow() + timedelta(minutes=5) if code == "upstream_error" else None,
            )
        return response

    def extractor(self, url, cursor=None):
        from gallery_dl import config, exception, extractor, output

        config.clear()
        for key, value in {
            "cookies": dict(
                part.strip().split("=", 1) for part in self.cookie.split(";")
            ),
            "retries": 0,
            "sleep-request": 0,
            "sleep-429": 0,
            "user-cache": "memory",
            "videos": "merged",
            "audio": False,
            "previews": False,
            "cursor": cursor or True,
        }.items():
            config.set(("extractor", "instagram"), key, value)
        extr = extractor.find(url)
        if extr is None or extr.category != "instagram":
            raise InstagramStop("engine_unavailable", "固定版 gallery-dl 不支持此链接")
        # gallery-dl normally installs this adapter in Job, which this controlled
        # runner intentionally does not construct. Metadata error paths call
        # log.traceback(), unavailable on the standard logging.Logger.
        # Keep all engine logging private: response bodies and tokens may appear
        # even in warning/error records. Only emit our own structured events.
        engine_log = logging.Logger("instagram.engine.private")
        engine_log.disabled = True
        extr.log = output.LoggerAdapter(engine_log, SimpleNamespace(_logger_extra={}))
        extr.initialize()
        memory = {}

        def cache_key(func, args):
            return func.__name__, repr(args)

        def cache_update(func, key=..., value=None, _exp=0, _mem=False):
            identity = cache_key(func, () if key is ... else (key,))
            if value is None:
                memory.pop(identity, None)
                return
            memory[identity] = value
            # 1.32.19 caches (doc_id, Relay provider names), not just doc_id.
            # Use a new namespace so pre-upgrade ID-only entries cannot be read.
            info = public_query_info(value)
            if (
                func.__name__ == "_extract_opname_info"
                and key is not ...
                and info is not None
            ):
                name = query_cache_key(key)
                row = self.gate_db.scalar(
                    select(SystemConfig).where(SystemConfig.key == name)
                )
                payload = json.dumps(
                    {"info": info, "expires": time.time() + (_exp or 86400)}
                )
                if row:
                    row.value = payload
                else:
                    self.gate_db.add(SystemConfig(key=name, value=payload))
                self.gate_db.commit()

        def cached(func, *args, _key=0, _exp=0, _mem=True):
            identity = cache_key(func, () if _key is None else args[_key : _key + 1])
            if identity in memory:
                return memory[identity]
            if func.__name__ == "_extract_opname_info" and args:
                row = self.gate_db.scalar(
                    select(SystemConfig).where(
                        SystemConfig.key == query_cache_key(args[0])
                    )
                )
                if row:
                    try:
                        value = json.loads(row.value)
                        info = (
                            public_query_info(value.get("info"))
                            if isinstance(value, dict)
                            else None
                        )
                        valid = (
                            isinstance(value, dict)
                            and float(value.get("expires", 0)) > time.time()
                            and info is not None
                        )
                    except (ValueError, TypeError):
                        valid = False
                    self.gate_db.rollback()
                    if valid:
                        memory[identity] = info
                        return info
            try:
                value = func(*args)
            except exception.NotFoundError:
                raise
            except Exception as exc:
                # Upstream catches ordinary errors during profile lookup and
                # may misreport them as missing users. Keep the real diagnostic
                # and stop through the runner's non-retryable control signal.
                code, message = engine_failure(exc)
                raise InstagramStop(code, message) from None
            memory[identity] = value
            return value

        extr.cache, extr.cache_update = cached, cache_update
        extr.session.trust_env = False
        original = extr.session.send
        extr.session.send = lambda request, **kwargs: self.send(
            original, request, **kwargs
        )
        extr._interval_request = None
        extr.videos_dash = False
        extr._cursor = cursor
        extr.login()
        return extr

    def download(self, extr, file, work, task):
        media_id = str(file["media_id"]).split("_")[0]
        if not media_id.isdigit():
            raise ValueError("媒体 ID 无效")
        if self.db.scalar(
            select(MediaRedownloadBlock.id).where(
                MediaRedownloadBlock.platform == "instagram",
                MediaRedownloadBlock.media_key == media_id,
            )
        ):
            # 用户在媒体库删除时选择了阻止重新下载。
            return False
        asset = self.db.scalar(
            select(PlatformMediaAsset).where(
                PlatformMediaAsset.platform == "instagram",
                PlatformMediaAsset.external_media_id == media_id,
            )
        )
        if (
            asset
            and Path(asset.file_path).is_file()
            and Path(asset.file_path).stat().st_size == asset.size_bytes
            and asset.size_bytes > 0
        ):
            return False
        if _child_owned_by_other(task, self.task_id):
            return False
        root = Path(settings.snapshot().INSTAGRAM_DOWNLOAD_DIR).expanduser().resolve()
        author = self.db.get(PlatformAuthor, work.author_id)
        folder = (
            root / author.external_user_id / work.external_work_id.replace(":", "-")
        )
        if any(
            parent.is_symlink()
            for parent in (root, root / author.external_user_id, folder)
        ):
            raise ValueError("下载目录不能是符号链接")
        folder.mkdir(parents=True, exist_ok=True)
        video = bool(file.get("video_url"))
        url = file.get("video_url") or file.get("display_url")
        extension = ".mp4" if video else Path(urlsplit(url).path).suffix.lower()
        if extension not in {
            ".mp4",
            ".jpg",
            ".jpeg",
            ".png",
            ".webp",
            ".avif",
            ".heic",
            ".gif",
        }:
            extension = ".jpg"
        publication_id = uuid.uuid4().hex
        marker_key = f"{_IG_PUB_MARKER_PREFIX}{publication_id}"
        target = (folder / f"{int(file.get('num') or 1):03d}_{media_id}.{publication_id}{extension}").resolve()
        temporary = (folder / f".{media_id}.{publication_id}.part").resolve()
        journal_path = ig_publication_directory() / f"{self.task_id}-{publication_id}.json"
        if target.is_symlink() or temporary.is_symlink() or journal_path.is_symlink():
            raise ValueError("媒体路径不能是符号链接")
        response = extr.session.get(url, stream=True, timeout=30)
        journal_written = False
        replace_attempted = False
        published_created = False
        settled = False
        registered_active = False
        committed_confirmed: bool | None = False
        try:
            mime = response.headers.get("Content-Type", "").split(";")[0]
            if not mime.startswith(("image/", "video/", "application/octet-stream")):
                raise ValueError("媒体响应不是图片或视频")
            expected_length = int(response.headers.get("Content-Length") or 0)
            size = 0
            with open(temporary, "wb") as handle:
                for block in response.iter_content(262144):
                    self.check()
                    if block:
                        handle.write(block)
                        size += len(block)
                handle.flush()
                os.fsync(handle.fileno())
            if not size or expected_length and size != expected_length:
                raise ValueError("媒体文件不完整")
            if not video:
                from PIL import Image

                with Image.open(temporary) as image:
                    image.verify()
            else:
                verify_mp4(temporary)
                if probe := shutil.which("ffprobe"):
                    result = subprocess.run(
                        [
                            probe,
                            "-v",
                            "error",
                            "-show_entries",
                            "stream=codec_type",
                            "-of",
                            "json",
                            str(temporary),
                        ],
                        capture_output=True,
                        timeout=15,
                        check=True,
                    )
                    if not any(
                        stream.get("codec_type") == "video"
                        for stream in json.loads(result.stdout).get("streams", [])
                    ):
                        raise ValueError("MP4 文件没有可用视频流")
            # 最终发布前同时锁验父任务令牌、订阅归属以及子任务执行资格。
            self.verify_ownership_for_write()
            owned = self.db.scalar(
                select(PlatformDownloadTask)
                .where(PlatformDownloadTask.id == task.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if _child_owned_by_other(owned, self.task_id):
                self.db.rollback()
                return False
            owned_id = owned.id
            work_id = work.id
            media_index = int(file.get("num") or 1)
            old_file_path = asset.file_path if asset is not None else None
            # 不可变版本化发布协议：先登记活跃发布并落盘清单，再原子发布与同事务写入唯一提交证明。
            with _ACTIVE_IG_PUBLICATIONS_LOCK:
                _ACTIVE_IG_PUBLICATIONS.add(publication_id)
            registered_active = True
            try:
                write_journal(
                    journal_path,
                    {
                        "publication_id": publication_id,
                        "marker": marker_key,
                        "task_id": self.task_id,
                        "owned_id": owned_id,
                        "token": self.token,
                        "media_id": media_id,
                        "media_index": media_index,
                        "work_id": work_id,
                        "author_external_id": author.external_user_id,
                        "work_external_id": work.external_work_id,
                        "temporary": str(temporary),
                        "target": str(target),
                        "old_file_path": old_file_path,
                        "size_bytes": size,
                    },
                )
            except OSError as exc:
                _safe_rollback(self.db)
                raise InstagramStop(
                    "storage_error",
                    "媒体发布清单写入失败，已延期并保留重试机会",
                    until=utcnow() + timedelta(minutes=5),
                ) from exc
            journal_written = True
            try:
                replace_attempted = True
                os.replace(temporary, target)
                # 替换返回即标记已发布；此后即使目录同步失败也不得丢弃恢复清单。
                published_created = True
                sync_directory(target.parent)
            except OSError as exc:
                _safe_rollback(self.db)
                if target.exists():
                    published_created = True
                settled = _settle_ig_publication(journal_path, committed=False, root=root)
                if not settled:
                    logger.warning("存储持久化异常且未完成补偿，已保留文件与清单 media=%s", media_id)
                raise InstagramStop(
                    "storage_error",
                    "媒体存储持久化失败，已保留恢复信息并稍后重试",
                    until=utcnow() + timedelta(minutes=5),
                ) from exc
            try:
                if asset is None:
                    asset = PlatformMediaAsset(
                        task_id=owned_id, platform="instagram", external_media_id=media_id
                    )
                    self.db.add(asset)
                asset.work_id, asset.media_index = work_id, media_index
                asset.file_path, asset.filename, asset.size_bytes, asset.mime_type = (
                    str(target),
                    target.name,
                    size,
                    mime,
                )
                asset.media_type = "video" if video else "image"
                asset.title, asset.author_name, asset.published_at = (
                    work.title,
                    author.nickname or author.username,
                    file.get("date") or work.published_at,
                )
                asset.width, asset.height = file.get("width"), file.get("height")
                owned.download_dir = str(folder)
                self.db.add(SystemConfig(key=marker_key, value="committed"))
                self.db.commit()
                committed_confirmed = True
            except BaseException as exc:
                _safe_rollback(self.db)
                if published_created:
                    committed_confirmed = _confirm_ig_publication_after_error(
                        marker_key, journal_path, target
                    )
                    if committed_confirmed is True:
                        try:
                            if journal_path.exists():
                                settled = _settle_ig_publication(journal_path, committed=True, root=root)
                            else:
                                settled = True
                        except Exception:
                            logger.warning("提交后结算 Instagram 发布清单失败，保留清单等待恢复")
                        logger.warning(
                            "媒体提交返回异常但已通过唯一标记确认落库，保留文件 task=%s media=%s",
                            owned_id,
                            media_id,
                        )
                        if isinstance(exc, (KeyboardInterrupt, SystemExit, InstagramStop)):
                            raise
                        raise InstagramStop(
                            "post_commit_error",
                            "媒体已确认落库，提交后回调异常，已保留文件并稍后重试",
                            until=utcnow() + timedelta(minutes=5),
                        ) from exc
                    if committed_confirmed is None:
                        logger.warning(
                            "媒体提交状态暂无法确认，已保留新文件与恢复清单 task=%s media=%s",
                            owned_id,
                            media_id,
                        )
                        if isinstance(exc, (KeyboardInterrupt, SystemExit, InstagramStop)):
                            raise
                        raise InstagramStop(
                            "publication_uncertain",
                            "媒体提交状态暂无法确认，已保留恢复材料并稍后重试",
                            until=utcnow() + timedelta(minutes=5),
                        ) from exc
                    # 明确未提交：仅由统一结算函数清理并决定是否删除清单；失败时必须保留现场。
                    settled = _settle_ig_publication(journal_path, committed=False, root=root)
                    if not settled:
                        logger.warning(
                            "回滚补偿清理未完成，已保留文件与恢复清单 media=%s",
                            media_id,
                        )
                        if isinstance(exc, (KeyboardInterrupt, SystemExit, InstagramStop)):
                            raise
                        raise InstagramStop(
                            "storage_error",
                            "媒体补偿清理失败，已保留文件与恢复清单并稍后重试",
                            until=utcnow() + timedelta(minutes=5),
                        ) from exc
                raise
            try:
                settled = _settle_ig_publication(journal_path, committed=True, root=root)
            except Exception:
                logger.warning("提交后结算 Instagram 发布清单失败，保留清单等待恢复")
            emit(
                "已保存一个媒体文件",
                event="media_saved",
                work_id=work.external_work_id,
                media_id=media_id,
                media_index=asset.media_index,
            )
            return True
        finally:
            try:
                response.close()
            except Exception:
                logger.warning("关闭 Instagram 媒体响应连接失败，忽略清理异常 media=%s", media_id)
            finally:
                try:
                    if not journal_written or settled:
                        temporary.unlink(missing_ok=True)
                except OSError:
                    pass
                finally:
                    if registered_active:
                        with _ACTIVE_IG_PUBLICATIONS_LOCK:
                            _ACTIVE_IG_PUBLICATIONS.discard(publication_id)

    def consume_post(self, extr, raw, *, stream_kind=None):
        # Stories/Highlights 的容器不是作品；每个 story 单独建稳定身份。
        if "items" in raw:
            posts = []
            for position, item in enumerate(raw["items"], 1):
                copy = {
                    **raw,
                    "collection_position": position,
                    "items": [item],
                    "seen": raw.get("seen")
                    or raw.get("latest_reel_media")
                    or item.get("taken_at")
                    or int(time.time()),
                }
                posts.append(copy)
        else:
            posts = [raw]
        for post in posts:
            try:
                indexed = self.index_post(extr, post, stream_kind)
            except MALFORMED_WORK_ERRORS:
                self.db.rollback()
                # 单条作品任务本身就是重试入口，异常必须如实失败，不能静默跳过。
                if self.task.source_type != "profile":
                    raise
                self.malformed_streak += 1
                # 连续多条失败说明上游结构整体变化，继续跳过会把整页误记为已补齐。
                if self.malformed_streak >= MALFORMED_STREAK_LIMIT:
                    raise
                try:
                    self.verify_ownership_for_write()
                    retried = queue_work_retry(self.db, post)
                finally:
                    # 无论 queue_work_retry 是否提前返回，均确保释放短事务行锁，避免跨后续网络请求持锁。
                    if self.db.in_transaction():
                        self.db.rollback()
                self.skipped_works += 1
                self.unretried_works += int(not retried)
                emit(
                    "一条作品结构异常，已跳过"
                    + ("并单独排队重试" if retried else "，无法单独重试"),
                    event="work_skipped",
                )
                continue
            self.malformed_streak = 0
            yield indexed

    def verify_ownership_for_write(self, state_id=None):
        """业务写入前复核父任务令牌与当前订阅归属，禁止失归属旧执行产生作品/子任务副作用。"""
        target_state_id = state_id if state_id is not None else self.expected_state_id
        locked_task, locked_state = _lock_owned_scan(
            self.db, self.task_id, self.token, target_state_id,
        )
        if locked_task is None:
            self.db.rollback()
            raise StaleDownloadAttempt("执行已取消或被替换，忽略旧结果")
        if target_state_id is not None and locked_state is None:
            self.db.rollback()
            raise InstagramStop("task_superseded", "订阅任务归属已变更，旧执行已忽略")
        return locked_task, locked_state

    def index_post(self, extr, post, stream_kind):
        """解析并索引单条作品；结构异常由调用方逐条跳过。"""
        data = extr._parse_post(post)
        files = [file for file in data.pop("_files") if not file.get("audio_url")]
        if not files:
            raise ValueError("上游作品缺少可下载媒体")
        # 外部解析返回后、任何作品/子任务/关联写入前重新锁验任务令牌与订阅归属。
        self.verify_ownership_for_write()
        user = post.get("user") or extr._user
        if not user:
            user = {
                "pk": data["owner_id"],
                "username": data["username"],
                "full_name": data.get("fullname"),
            }
        author = upsert_author(self.db, user)
        is_story = data.get("type") in {"story", "highlight"}
        expected = (
            1
            if is_story
            else int(
                post.get("carousel_media_count")
                or len(post.get("carousel_media") or [post])
            )
        )
        merged = {**data, **files[0]}
        merged["collection_position"] = post.get("collection_position", 0)
        if data.get("type") == "story":
            item = post["items"][0]
            expiry = item.get("expiring_at") or int(item["taken_at"]) + 86400
            merged["expires"] = datetime.fromtimestamp(int(expiry), UTC).replace(
                tzinfo=None
            )
        if stream_kind == "reels":
            merged["is_reel"] = True
        work, is_new = persist_work(self.db, author, merged, expected)
        child = ensure_work_task(self.db, work, self.task)
        if self.db.get(PlatformTaskWork, (self.task_id, work.id)) is None:
            self.db.add(PlatformTaskWork(task_id=self.task_id, work_id=work.id))
        self.db.commit()
        emit(
            "已发现并索引一个作品",
            event="work_discovered",
            work_id=work.external_work_id,
            is_new=is_new,
            expected_media=expected,
        )
        return work, child, is_new, data, files

    def close(self):
        self.db.close()
        self.gate_db.close()


def _finalize_run_record_detached(
    run_id,
    *,
    status: str,
    message: str | None = None,
    discovered: int | None = None,
    saved: int | None = None,
) -> None:
    """用独立短事务收尾已失去执行所有权的旧运行记录；禁止写入 finished_at 却保持 running。"""
    if not run_id:
        return
    if not status or status == "running":
        raise ValueError(f"运行记录收尾必须提供明确的终态或延期状态，收到: {status!r}")
    with get_sync_db() as run_db:
        run_row = run_db.get(
            PlatformSubscriptionRun, run_id,
            with_for_update=True, populate_existing=True,
        )
        if run_row is None or run_row.status != "running":
            run_db.rollback()
            return
        run_row.status = status
        if message is not None:
            run_row.message = message
        if discovered is not None:
            run_row.discovered = discovered
        if saved is not None:
            run_row.saved = saved
        run_row.finished_at = utcnow()
        run_db.commit()


def _lock_owned_scan(db, task_id, token, state_id=None):
    """短事务锁定并刷新当前任务与可选订阅（统一锁顺序：task -> state）。"""
    locked_task = db.get(
        PlatformDownloadTask, task_id,
        with_for_update=True, populate_existing=True,
    )
    if locked_task is None or locked_task.status != "downloading" or locked_task.celery_task_id != token:
        return None, None
    locked_state = None
    if state_id is not None:
        locked_state = db.get(
            PlatformSubscriptionState, state_id,
            with_for_update=True, populate_existing=True,
        )
        if locked_state is None or locked_state.task_id != locked_task.id:
            return locked_task, None
    return locked_task, locked_state


def scan(runtime):
    db, task = runtime.db, runtime.task
    options = json.loads(task.instagram_options or "{}")
    state = (
        db.get(PlatformSubscriptionState, options["state_id"])
        if options.get("state_id")
        else None
    )
    if options.get("state_id") and (state is None or state.task_id != task.id):
        raise InstagramStop("task_superseded", "订阅任务归属已变更，旧执行已忽略")
    kind = (
        state.content_kind
        if state
        else options.get("kind", (options.get("kinds") or ["posts"])[0])
    )
    mode = state.scan_mode if state else "history"
    checkpoint = (
        json.loads(state.checkpoint or "{}") if state else options.get("checkpoint", {})
    )
    profile = task.source_type == "profile"
    username = task.source_url.rstrip("/").split("/")[-1]
    if state:
        author = db.get(PlatformAuthor, state.author_id)
        username = author.username
    url = (
        f"https://www.instagram.com/{username}/{kind}/"
        if profile and kind != "stories"
        else f"https://www.instagram.com/stories/{username}/"
        if profile
        else task.source_url
    )
    highlight_stream = profile and kind == "highlights"
    extr = runtime.extractor(
        url, None if highlight_stream else checkpoint.get("cursor")
    )
    if options.get("story_id"):
        extr.media_id = options["story_id"]
    if profile:
        handle = f"id:{author.external_user_id}" if state else username
        user = extr.api.user(handle)
        # 外部请求返回后、任何业务写入之前，先短事务锁定并核对任务令牌与订阅归属。
        init_state_id = state.id if state else options.get("state_id")
        locked_task, locked_state = _lock_owned_scan(
            db, task.id, runtime.token, init_state_id,
        )
        if locked_task is None:
            db.rollback()
            emit("执行已取消或被替换", event="cancelled")
            return
        task = locked_task
        if init_state_id is not None and locked_state is None:
            task.status, task.phase, task.completed_at = "cancelled", "task_superseded", datetime.now()
            task.error_code = task.error_message = "task_superseded"
            task.celery_task_id = None
            db.commit()
            emit("订阅任务归属已变更，旧执行已忽略", event="cancelled")
            return
        state = locked_state
        author = upsert_author(db, user)
        # 后续翻页直接以稳定用户 ID 获取当前用户名，避免旧用户名被他人占用。
        extr.item = f"id:{author.external_user_id}"
        if hasattr(extr, "user"):
            extr.user = extr.item
        if state is None:
            configure_subscription(
                db,
                author,
                subscribed=bool(options.get("subscribe") or author.is_subscribed),
                kinds=options.get("kinds"),
                backfill=True,
            )
            mode = "recent" if options.get("subscribe") else "history"
            kind = (options.get("kinds") or ["posts"])[0]
            state = db.scalar(
                select(PlatformSubscriptionState).where(
                    PlatformSubscriptionState.author_id == author.id,
                    PlatformSubscriptionState.content_kind == kind,
                    PlatformSubscriptionState.scan_mode == mode,
                )
            )
            # 首次添加允许只选择 Stories/Highlights，按选择的内容创建首片。
            if state is None and kind == "stories":
                mode = "recent"
                state = db.scalar(
                    select(PlatformSubscriptionState).where(
                        PlatformSubscriptionState.author_id == author.id,
                        PlatformSubscriptionState.content_kind == kind,
                        PlatformSubscriptionState.scan_mode == mode,
                    )
                )
            if not options.get("subscribe"):
                for history in db.scalars(
                    select(PlatformSubscriptionState).where(
                        PlatformSubscriptionState.author_id == author.id,
                        PlatformSubscriptionState.scan_mode == "history",
                        PlatformSubscriptionState.enabled.is_(True),
                    )
                ):
                    history.manual = True
            options["state_id"] = state.id
            task.instagram_options = json.dumps(options)
            state.task_id = task.id
        state.last_check_at = utcnow()
        if kind == "posts" and str(user.get("media_count", "")).isdigit():
            state.estimated_total = int(user["media_count"])
        author.last_check_time = utcnow()
        db.commit()
    locked_task, locked_state = _lock_owned_scan(
        db, task.id, runtime.token, state.id if state else options.get("state_id"),
    )
    second_state_id = state.id if state else options.get("state_id")
    if locked_task is None:
        db.rollback()
        emit("执行已取消或被替换", event="cancelled")
        return
    task = locked_task
    if second_state_id is not None and locked_state is None:
        task.status, task.phase, task.completed_at = "cancelled", "task_superseded", datetime.now()
        task.error_code = task.error_message = "task_superseded"
        task.celery_task_id = None
        db.commit()
        emit("订阅任务归属已变更，旧执行已忽略", event="cancelled")
        return
    state = locked_state
    if state is not None:
        runtime.expected_state_id = state.id
    run = PlatformSubscriptionRun(
        platform="instagram",
        author_id=author.id if profile else None,
        state_id=state.id if state else None,
        task_id=task.id,
        content_kind=kind if profile else task.source_type,
        scan_mode=mode,
    )
    task.phase = "scanning" if profile else "running"
    db.add(run)
    db.commit()
    run_id = run.id
    runtime.current_run_id = run_id
    count, known, discovered, saved = 0, 0, 0, 0
    boundary, partial = False, False
    page_seen = set(checkpoint.get("page_seen", []))
    current_cursor = checkpoint.get("cursor")
    run_finalized = False
    try:

        def raw_posts():
            if not highlight_stream:
                yield from extr.posts()
                return
            ids = checkpoint.get("highlight_ids")
            if ids is None:
                ids = [str(item["id"]) for item in extr.api.highlights_tray(extr.item)]
                checkpoint["highlight_ids"] = ids
            for index in range(checkpoint.get("highlight_index", 0), len(ids)):
                checkpoint["highlight_index"] = index
                extr._cursor = checkpoint.get("highlight_cursor")
                # 每个集合独立查询；断点不会被误用于另一个集合的分页。
                for reel in extr.api.reels_media([ids[index]]):
                    checkpoint["highlight_cursor"] = extr._cursor
                    runtime.highlight_page_cursor = (
                        f"highlight:{index}:{extr._cursor or ''}"
                    )
                    yield reel
                checkpoint["highlight_index"] = index + 1
                checkpoint.pop("highlight_cursor", None)

        for raw in raw_posts():
            runtime.check()
            cursor = runtime.highlight_page_cursor if highlight_stream else extr._cursor
            if cursor != current_cursor:
                current_cursor, page_seen = cursor, set()
            for work, child, is_new, data, files in runtime.consume_post(
                extr, raw, stream_kind=kind
            ):
                identity = work.external_work_id
                if identity in page_seen and (
                    work_complete(db, work) or child.status == "cancelled"
                ):
                    continue
                runtime.check()
                count += 1
                discovered += int(is_new)
                had_all = work_complete(db, work)
                known = known if work.is_pinned else known + 1 if had_all else 0
                child_id = child.id
                work_id = work.id
                state_id_for_ckpt = state.id if state else options.get("state_id")
                should_update_child = child.status != "cancelled" and not had_all
                if should_update_child:
                    for file in files:
                        try:
                            saved += int(
                                runtime.download(extr, {**data, **file}, work, child)
                            )
                        except (OSError, ValueError, subprocess.SubprocessError):
                            partial = True
                            emit(
                                "一个媒体文件未通过下载或完整性校验，将保留完好文件并补缺",
                                event="media_failed",
                            )
                # 统一短事务按 task -> state -> child 锁序校验父令牌与订阅归属，
                # 防止媒体异常/跳过分支在失归属后仍修改子任务或断点。
                _safe_rollback(db)
                locked_task, locked_state = _lock_owned_scan(
                    db, runtime.task_id, runtime.token, state_id_for_ckpt,
                )
                if locked_task is None:
                    _safe_rollback(db)
                    _finalize_run_record_detached(
                        run_id, status="cancelled", message="执行已取消或被替换",
                        discovered=discovered, saved=saved,
                    )
                    run_finalized = True
                    emit("执行已取消或被替换", event="cancelled")
                    return
                if state_id_for_ckpt is not None and locked_state is None:
                    _safe_rollback(db)
                    raise InstagramStop("task_superseded", "订阅任务归属已变更，旧执行已忽略")
                if should_update_child:
                    # 媒体处理返回后重新锁定并刷新子任务，严禁覆盖已取消、已完成或被其他执行接管的子任务。
                    locked_child = db.get(
                        PlatformDownloadTask, child_id,
                        with_for_update=True, populate_existing=True,
                    )
                    fresh_work = db.get(PlatformWork, work_id, populate_existing=True)
                    if _child_owned_by_other(locked_child, runtime.task_id):
                        pass
                    elif fresh_work is not None and work_complete(db, fresh_work):
                        if locked_child.id != runtime.task_id:
                            locked_child.status, locked_child.phase, locked_child.completed_at = (
                                "completed",
                                "completed",
                                datetime.now(),
                            )
                            locked_child.file_count = fresh_work.expected_media_count
                            locked_child.downloaded_media_count = fresh_work.expected_media_count
                            locked_child.progress_percent = 100
                            locked_child.error_code = locked_child.error_message = None
                    else:
                        partial = True
                        locked_child.error_code, locked_child.error_message = (
                            "partial_media",
                            "媒体不完整，等待补齐缺项",
                        )
                        if locked_child.id != runtime.task_id:
                            locked_child.status, locked_child.phase = "pending", "queued"
                page_seen.add(identity)
                checkpoint.update(cursor=current_cursor, page_seen=sorted(page_seen))
                if locked_state:
                    locked_state.checkpoint = json.dumps(checkpoint)
                else:
                    options["checkpoint"] = checkpoint
                    locked_task.instagram_options = json.dumps(options)
                db.commit()
                emit(
                    f"已检查 {count} 条作品，新增 {discovered} 条，保存 {saved} 个文件",
                    event="progress",
                )
                if (
                    mode == "recent"
                    and kind in {"posts", "reels"}
                    and known
                    >= int(get_runtime_config_sync(db)["subscription_known_streak"])
                ):
                    boundary = True
                    break
                batch_items = settings.snapshot().INSTAGRAM_BATCH_ITEMS
                if (
                    mode == "recent"
                    and kind in {"posts", "reels"}
                    and state
                    and state.last_success_at is None
                    and count >= batch_items
                    and history_pending(db, state)
                ):
                    # 首次增量检查只建立最新边界，更早的作品交给历史补齐，避免重复翻页耗尽预算。
                    boundary = True
                    break
                if count >= batch_items:
                    raise InstagramStop(
                        "batch_limit",
                        "本片作品数已达上限，保存断点续跑",
                        utcnow() + timedelta(minutes=1),
                    )
            if boundary:
                break
        else:
            if getattr(extr, "status", 0):
                raise ValueError("引擎未完成完整扫描")
        if task.source_type == "work" and not count:
            raise InstagramStop("not_found", "作品已失效或当前账号无法访问")
        # 正常结束前必须先重新锁定并核对任务令牌与订阅归属（禁止先修改 run 再触发查询/flush）。
        final_state_id = state.id if state else options.get("state_id")
        locked_task, locked_state = _lock_owned_scan(
            db, task.id, runtime.token, final_state_id,
        )
        if locked_task is None:
            db.rollback()
            _finalize_run_record_detached(
                run_id, status="cancelled", message="执行已取消或被替换",
                discovered=discovered, saved=saved,
            )
            run_finalized = True
            emit("执行已取消或被替换", event="cancelled")
            return
        task = locked_task
        state = locked_state
        if final_state_id is not None and state is None:
            run.status, run.message = "cancelled", "订阅任务归属已变更，旧执行已忽略"
            task.status, task.phase, task.completed_at = "cancelled", "task_superseded", datetime.now()
            task.error_code, task.error_message = "task_superseded", run.message
            task.celery_task_id = None
            run.discovered, run.saved, run.finished_at = discovered, saved, utcnow()
            db.commit()
            run_finalized = True
            emit(run.message, event="cancelled")
            return
        skipped, unretried = runtime.skipped_works, runtime.unretried_works
        # 异常作品不阻止历史补齐完成，否则永久异常的一条会让主页每轮从头重扫；
        # 无法单独重试的条目把本次运行标为部分完成，提醒人工查看。
        run.status = "partial" if partial or unretried else "completed"
        run.message = (
            "扫描完成；部分媒体等待补齐"
            if partial
            else "扫描完成；没有新增内容"
            if not discovered
            else "扫描完成"
        ) + (
            f"；跳过 {skipped} 条结构异常的作品"
            + (f"，其中 {unretried} 条无法单独重试" if unretried else "，已单独排队重试")
            if skipped
            else ""
        )
        if state and state.task_id == task.id:
            state.checkpoint = "{}"
            state.history_complete = mode == "history" and not partial
            if mode == "history" and not partial:
                state.manual = False
            state.last_success_at = utcnow()
            if mode == "recent":
                state.manual = False
            state.next_check_at = utcnow() + timedelta(seconds=interval_for(kind))
            state.deferred_reason = None
            author.last_success_at = utcnow()
            author.total_works = db.scalar(
                select(func.count(PlatformWork.id)).where(
                    PlatformWork.author_id == author.id
                )
            )
        task.status, task.phase, task.completed_at = (
            "completed",
            "completed",
            datetime.now(),
        )
        options.pop("checkpoint", None)
        options.pop("not_before", None)
        task.instagram_options = json.dumps(options)
        indexed = int(
            db.scalar(
                select(func.count(PlatformMediaAsset.id)).where(
                    PlatformMediaAsset.work_id.in_(
                        select(PlatformTaskWork.work_id).where(
                            PlatformTaskWork.task_id == task.id
                        )
                    )
                )
            )
            or 0
        )
        task.file_count, task.downloaded_media_count, task.progress_percent = (
            saved,
            saved,
            100,
        )
        task.error_code = task.error_message = None
        if task.source_type == "work":
            work = db.scalar(
                select(PlatformWork)
                .join(PlatformTaskWork)
                .where(PlatformTaskWork.task_id == task.id)
            )
            complete = work is not None and work_complete(db, work)
            task.status = task.phase = "completed" if complete else "failed"
            task.file_count = task.downloaded_media_count = indexed
            task.progress_percent = 100 if complete else 0
            if not complete:
                task.error_code, task.error_message = (
                    "partial_media",
                    "媒体不完整，请重试以补齐缺项",
                )
        task.output_log = (
            f"[Instagram] 已检查 {count} 条作品；新增 {discovered} 条；保存 {saved} 个文件。"
            + run.message
        )
        run.discovered, run.saved, run.finished_at = discovered, saved, utcnow()
        db.commit()
        run_finalized = True
    except InstagramStop as stop:
        _safe_rollback(db)
        stop_state_id = runtime.expected_state_id
        if stop.code in {"post_commit_error", "publication_uncertain", "storage_error"}:
            if stop.code == "post_commit_error":
                saved += 1
            until = stop.until or utcnow() + timedelta(minutes=5)
            # 提交后异常或提交状态未知时 runtime.db 可能处于 committed/失效状态；
            # 使用独立短事务延期收尾，绝不写入 blocked_code，保持订阅可继续调度。
            with get_sync_db() as stop_db:
                locked_task, locked_state = _lock_owned_scan(
                    stop_db, runtime.task_id, runtime.token, stop_state_id,
                )
                if locked_task is None:
                    _finalize_run_record_detached(
                        run_id, status="cancelled", message=stop.message,
                        discovered=discovered, saved=saved,
                    )
                    run_finalized = True
                    emit("执行已取消或被替换", event="cancelled")
                    return
                run_row = stop_db.get(PlatformSubscriptionRun, run_id)
                effective_superseded = stop_state_id is not None and locked_state is None
                stop_opts = json.loads(locked_task.instagram_options or "{}")
                stop_opts["not_before"] = until.isoformat()
                locked_task.instagram_options = json.dumps(stop_opts)
                if effective_superseded:
                    locked_task.status = "cancelled"
                    locked_task.phase = locked_task.error_code = "task_superseded"
                    locked_task.error_message = "订阅任务归属已变更，旧执行已忽略"
                    locked_task.completed_at = datetime.now()
                    if run_row is not None:
                        run_row.status = "cancelled"
                        run_row.message = locked_task.error_message
                else:
                    locked_task.status = "pending"
                    locked_task.phase = locked_task.error_code = stop.code
                    locked_task.error_message = stop.message
                    if locked_state is not None:
                        locked_state.next_check_at = until
                        locked_state.deferred_reason = stop.message
                    if run_row is not None:
                        run_row.status = "deferred"
                        run_row.message = stop.message
                locked_task.celery_task_id = None
                locked_task.output_log = (
                    f"[Instagram] 已检查 {count} 条作品；保存 {saved} 个文件。" + stop.message
                )
                if run_row is not None:
                    run_row.discovered = discovered
                    run_row.saved = saved
                    run_row.finished_at = utcnow()
                stop_db.commit()
            run_finalized = True
            emit(
                stop.message,
                event="scan_incomplete",
                checked=count,
                discovered=discovered,
                saved=saved,
                empty=not count,
                partial=partial,
                status="cancelled" if effective_superseded else "deferred",
            )
            return
        locked_task, locked_state = _lock_owned_scan(
            db, runtime.task_id, runtime.token, stop_state_id,
        )
        run = db.get(PlatformSubscriptionRun, run.id)
        if locked_task is None:
            # 任务已被取消或令牌已被替换：用独立短事务收尾旧 run 记录，严禁绕过或破坏 runtime.db 监听器。
            _finalize_run_record_detached(
                run_id, status="cancelled", message=stop.message,
                discovered=discovered, saved=saved,
            )
            run_finalized = True
            emit("执行已取消或被替换", event="cancelled")
            return
        task = locked_task
        state = locked_state
        effective_superseded = stop.code == "task_superseded" or (
            stop_state_id is not None and state is None
        )
        run.status, run.message = "deferred", stop.message
        until = stop.until or utcnow() + timedelta(hours=1)
        # 当前页只标记已处理成功的 ID，失败项与未完成页会重读并按媒体 ID 补缺。
        checkpoint.update(cursor=current_cursor, page_seen=sorted(page_seen))
        if state and not effective_superseded:
            state.checkpoint = json.dumps(checkpoint)
            state.next_check_at, state.deferred_reason = until, stop.message
        else:
            state = None
        options.update(checkpoint=checkpoint, not_before=until.isoformat())
        task.instagram_options = json.dumps(options)
        terminal = stop.code in TERMINAL_SCAN_ERRORS or effective_superseded
        if terminal and not effective_superseded:
            run.status = "failed"
            if state:
                state.blocked_code, state.manual = stop.code, False
        if effective_superseded:
            run.status = task.status = "cancelled"
            stop_code_out = "task_superseded"
            stop_msg_out = "订阅任务归属已变更，旧执行已忽略"
            run.message = stop_msg_out
        else:
            task.status = "failed" if terminal else "pending"
            stop_code_out = stop.code
            stop_msg_out = stop.message
        if stop.code == "subscription_paused" and not effective_superseded:
            # 暂停后调度不会再投递该任务；保留断点并结束任务，恢复订阅时由调度重新创建。
            run.status = task.status = "cancelled"
            if state:
                # 不留暂停原因和延期，恢复订阅后立即按调度检查。
                state.next_check_at, state.deferred_reason = utcnow(), None
                if state.task_id == task.id:
                    state.task_id = None
        task.phase, task.error_code, task.error_message = (
            stop_code_out,
            stop_code_out,
            stop_msg_out,
        )
        task.output_log = (
            f"[Instagram] 已检查 {count} 条作品；保存 {saved} 个文件。" + stop_msg_out
        )
        task.file_count = task.downloaded_media_count = (
            saved
            if profile
            else int(
                db.scalar(
                    select(func.count(PlatformMediaAsset.id)).where(
                        PlatformMediaAsset.work_id.in_(
                            select(PlatformTaskWork.work_id).where(
                                PlatformTaskWork.task_id == task.id
                            )
                        )
                    )
                )
                or 0
            )
        )
        if terminal or stop.code == "subscription_paused":
            task.celery_task_id = None
            task.completed_at = datetime.now()
        else:
            task.celery_task_id = None
        run.discovered, run.saved, run.finished_at = discovered, saved, utcnow()
        db.commit()
        run_finalized = True
    except StaleDownloadAttempt:
        _safe_rollback(db)
        _finalize_run_record_detached(
            run_id, status="cancelled", message="执行已取消或被替换",
            discovered=discovered, saved=saved,
        )
        run_finalized = True
        raise
    except SystemExit:
        # 取消时的 SIGTERM：丢弃半截改动，用独立短事务标为中断，避免被令牌监听器拒绝。
        _safe_rollback(db)
        _finalize_run_record_detached(
            run_id, status="interrupted", message="执行已取消",
            discovered=discovered, saved=saved,
        )
        run_finalized = True
        raise
    except Exception:
        _safe_rollback(db)
        # 普通异常与取消/换令牌交错时，使用独立会话核对归属并收尾运行记录，避免 committed 会话阻断收尾。
        try:
            with get_sync_db() as check_db:
                locked_owned, _ = _lock_owned_scan(check_db, runtime.task_id, runtime.token, None)
                still_owned = locked_owned is not None
                check_db.rollback()
        except Exception:
            still_owned = False
        _finalize_run_record_detached(
            run_id,
            status="failed" if still_owned else "cancelled",
            message="扫描过程中发生异常" if still_owned else "执行已取消或被替换",
            discovered=discovered,
            saved=saved,
        )
        run_finalized = True
        raise
    finally:
        if not run_finalized:
            _safe_rollback(db)
            _finalize_run_record_detached(
                run_id, status="failed", discovered=discovered, saved=saved,
            )
    emit(
        run.message,
        event="scan_incomplete"
        if run.status in {"deferred", "failed", "cancelled"}
        else "scan_completed",
        checked=count,
        discovered=discovered,
        saved=saved,
        empty=not count,
        partial=partial,
        status=run.status,
    )


def record_unstarted_scan(db, task, started, status, message):
    """Keep setup failures visible even when no author or scan exists yet."""
    if task.source_type == "session":
        return None
    options = json.loads(task.instagram_options or "{}")
    state = (
        db.get(PlatformSubscriptionState, options["state_id"])
        if options.get("state_id")
        else None
    )
    existing = db.scalar(
        select(PlatformSubscriptionRun.id)
        .where(
            PlatformSubscriptionRun.task_id == task.id,
            PlatformSubscriptionRun.started_at >= started,
        )
        .limit(1)
    )
    if existing is None:
        db.add(
            PlatformSubscriptionRun(
                platform="instagram",
                author_id=state.author_id if state else None,
                state_id=state.id if state else None,
                task_id=task.id,
                content_kind=state.content_kind
                if state
                else options.get(
                    "kind", (options.get("kinds") or [task.source_type])[0]
                ),
                scan_mode=state.scan_mode
                if state
                else "recent"
                if options.get("subscribe")
                else "history",
                status=status,
                message=message,
                started_at=started,
                finished_at=utcnow(),
            )
        )
    return state if (state is not None and state.task_id == task.id) else None


def validate_session(extr, expected_id):
    # current_user is a mobile endpoint; the web host may redirect it to home.
    # This endpoint returns the logged-in account's form, never a queried author.
    data = extr.api._call("/v1/accounts/edit/web_form_data/")
    form = data.get("form_data") if isinstance(data, dict) else None
    if (
        not isinstance(data, dict)
        or data.get("status") not in {None, "ok"}
        or not isinstance(form, dict)
        or not isinstance(form.get("username"), str)
        or not form["username"].strip()
    ):
        raise InstagramStop(
            "session_response_invalid",
            "身份检测未返回已登录账号，请在浏览器确认登录状态后重新导入 Cookie",
        )
    identity = form.get("id") or form.get("pk") or form.get("user_id")
    if identity is not None and str(identity) != expected_id:
        raise InstagramStop(
            "session_identity_mismatch",
            "Cookie 中的账号标识与已登录会话不一致，请完整导出同一账号的 Cookie",
        )


def engine_failure(exc):
    """Return only fixed explanations and safe code locations, never exception text."""
    if isinstance(exc, ImportError):
        return (
            "engine_dependency_error",
            "Instagram 引擎依赖不可用，请检查服务端固定版本依赖",
        )
    from gallery_dl import exception

    if isinstance(exc, exception.AbortExtraction):
        text = str(exc)
        if "HTTP redirect to login page" in text:
            return (
                "auth_required",
                "Instagram 要求重新登录，请在浏览器登录后重新导入 Cookie",
            )
        if "HTTP redirect to challenge page" in text:
            return (
                "checkpoint",
                "Instagram 要求浏览器验证，请人工完成验证后重新导入 Cookie",
            )
        return (
            "session_endpoint_redirect",
            "Instagram 将请求重定向到其他页面，身份接口未完成验证；请核对出口与浏览器登录状态",
        )
    if isinstance(exc, (ImportError, exception.NoExtractorError)):
        return (
            "engine_dependency_error",
            "Instagram 引擎依赖不可用，请检查服务端固定版本依赖",
        )
    if isinstance(exc, exception.AuthenticationError):
        return (
            "auth_required",
            "Instagram 不接受当前登录会话，请在浏览器登录后重新导入 Cookie",
        )
    if isinstance(exc, exception.NotFoundError):
        return "not_found", "内容不存在或当前会话无法访问"
    from redis.exceptions import RedisError
    from sqlalchemy.exc import InterfaceError, OperationalError

    if isinstance(exc, (OperationalError, InterfaceError, RedisError)):
        # 基础设施抖动不是内容或引擎问题，不能写入阻塞码，让调度在下个周期重试。
        return (
            "infrastructure_unavailable",
            "数据库或协调服务暂时不可用，已停止本次执行，稍后自动重试",
        )
    location = ""
    trace = exc.__traceback__
    while trace:
        if Path(trace.tb_frame.f_code.co_filename).name == "instagram_runner.py":
            location = f"，运行器第 {trace.tb_lineno} 行"
        trace = trace.tb_next
    # The upstream source location is useful when the error crossed our cache
    # wrapper. Never include exception messages, locals, paths or response data.
    trace = exc.__traceback__
    parser_line = None
    while trace:
        filename = Path(trace.tb_frame.f_code.co_filename)
        if filename.name == "instagram.py" and filename.parent.name == "extractor":
            parser_line = trace.tb_lineno
        trace = trace.tb_next
    if parser_line is not None:
        location = f"{location}，解析器第 {parser_line} 行"
    return (
        "engine_contract_error",
        f"Instagram 引擎返回结构或处理逻辑异常（{type(exc).__name__}{location}），请反馈此诊断信息",
    )


def run(task_id, token):
    logging.disable(logging.CRITICAL)
    runtime = None
    started = utcnow()
    try:
        with instagram_channel() as lease:
            runtime = Runtime(task_id, token, lease)
            if not runtime.cookie:
                raise InstagramStop(
                    "auth_required", "请先在账号设置中导入 Instagram 会话"
                )
            if runtime.testing:
                own_id = dict(
                    part.strip().split("=", 1) for part in runtime.cookie.split(";")
                )["ds_user_id"]
                extr = runtime.extractor(
                    f"https://www.instagram.com/id:{own_id}/posts/"
                )
                validate_session(extr, own_id)
                # 单一原子事务（统一锁顺序：先任务行锁，后账号行锁）：
                # 同时完成任务所有权核对、账号版本核对、ready 更新、唤醒副作用与检测任务完成。
                runtime.gate_db.rollback()
                runtime.db.rollback()
                lock_download_attempt(runtime.db, task_id, token, PlatformDownloadTask)
                row = account_state(runtime.db, for_update=True, refresh=True)
                _, _, latest_fingerprint = connection(runtime.db)
                if latest_fingerprint != runtime.fingerprint:
                    runtime.db.rollback()
                    raise InstagramStop(
                        "session_changed",
                        "会话或出口已变更，旧检测结果已忽略",
                    )
                row.status, row.validated_fingerprint, row.validated_at = (
                    "ready",
                    runtime.fingerprint,
                    utcnow(),
                )
                row.last_error, row.cooldown_until, row.risk_count = None, None, 0
                # 统一锁顺序：det_task -> account_state -> pending PlatformDownloadTask -> PlatformSubscriptionState。
                from app.services.instagram_jobs import options_for as _ig_options_for, subscription_task_eligible
                pending_tasks = list(
                    runtime.db.scalars(
                        select(PlatformDownloadTask).where(
                            PlatformDownloadTask.platform == "instagram",
                            PlatformDownloadTask.status == "pending",
                            PlatformDownloadTask.error_code.in_(SESSION_RECOVERY_ERRORS),
                        ).order_by(PlatformDownloadTask.id).with_for_update()
                    )
                )
                recoverable_pending_ids = [pending.id for pending in pending_tasks]
                referenced_state_ids = {
                    int(sid)
                    for pending in pending_tasks
                    if (sid := _ig_options_for(pending).get("state_id"))
                }
                reverse_state_ids = (
                    set(
                        runtime.db.scalars(
                            select(PlatformSubscriptionState.id).where(
                                PlatformSubscriptionState.task_id.in_(recoverable_pending_ids)
                            )
                        )
                    )
                    if recoverable_pending_ids
                    else set()
                )
                all_state_ids = sorted(referenced_state_ids | reverse_state_ids)
                states_by_id = {}
                states_by_task_id: dict[int, list] = {}
                if all_state_ids:
                    for locked_state in runtime.db.scalars(
                        select(PlatformSubscriptionState)
                        .where(PlatformSubscriptionState.id.in_(all_state_ids))
                        .order_by(PlatformSubscriptionState.id)
                        .with_for_update()
                    ):
                        states_by_id[locked_state.id] = locked_state
                        if locked_state.task_id is not None:
                            states_by_task_id.setdefault(locked_state.task_id, []).append(locked_state)
                auto_check = auto_check_enabled(runtime.db)
                for pending in pending_tasks:
                    options = _ig_options_for(pending)
                    state_id = options.get("state_id")
                    if state_id:
                        pending_state = states_by_id.get(int(state_id))
                        pending_author = (
                            runtime.db.get(PlatformAuthor, pending_state.author_id)
                            if pending_state
                            else None
                        )
                        if not subscription_task_eligible(
                            runtime.db,
                            pending,
                            state=pending_state,
                            author=pending_author,
                            auto_check=auto_check,
                        ):
                            continue
                        if pending_state and pending_state.deferred_reason is not None:
                            pending_state.next_check_at, pending_state.deferred_reason = utcnow(), None
                    else:
                        linked_states = states_by_task_id.get(pending.id, [])
                        if linked_states:
                            any_eligible = False
                            for linked_state in linked_states:
                                linked_author = runtime.db.get(PlatformAuthor, linked_state.author_id)
                                if (
                                    linked_state.enabled
                                    and not linked_state.blocked_code
                                    and linked_state.deferred_reason not in (
                                        "本次检查已取消，等待下个周期",
                                        "历史任务已取消，补采已暂停",
                                    )
                                    and (
                                        linked_state.manual
                                        or (linked_author and linked_author.is_subscribed and auto_check)
                                    )
                                ):
                                    any_eligible = True
                                    if linked_state.deferred_reason is not None:
                                        linked_state.next_check_at, linked_state.deferred_reason = utcnow(), None
                            if not any_eligible:
                                continue
                    options.pop("not_before", None)
                    pending.instagram_options = json.dumps(options)
                    pending.error_code, pending.error_message, pending.phase = (
                        None,
                        None,
                        "queued",
                    )
                det_task = runtime.db.get(PlatformDownloadTask, task_id)
                det_task.status, det_task.phase, det_task.completed_at = (
                    "completed",
                    "completed",
                    datetime.now(),
                )
                det_task.error_code = det_task.error_message = None
                det_task.output_log = (
                    "Instagram 会话检测通过；内容类型仍需实际下载验收"
                )
                runtime.db.commit()
                emit(
                    "Instagram 会话检测通过；内容类型仍需实际下载验收",
                    event="session_ready",
                )
            else:
                scan(runtime)
            emit("本次 Instagram 执行已结束", event="finished")
            return 0
    except InstagramStop as stop:
        if runtime:
            _safe_rollback(runtime.db)
            _safe_rollback(getattr(runtime, "gate_db", None))
        db = get_sync_db()
        try:
            lock_download_attempt(db, task_id, token, PlatformDownloadTask)
            task = db.get(PlatformDownloadTask, task_id)
            until = stop.until or utcnow() + timedelta(minutes=5)
            options = json.loads(task.instagram_options or "{}")
            options["not_before"] = until.isoformat()
            task.instagram_options = json.dumps(options)
            superseded = stop.code == "task_superseded"
            terminal = (
                superseded
                or stop.code in TERMINAL_SCAN_ERRORS
                or task.source_type == "session"
                and stop.code
                in {
                    "auth_required",
                    "checkpoint",
                    "session_changed",
                    "session_response_invalid",
                    "session_identity_mismatch",
                    "network_error",
                }
            )
            paused = stop.code == "subscription_paused"
            state = record_unstarted_scan(
                db,
                task,
                started,
                "cancelled" if (paused or superseded) else "failed" if terminal else "deferred",
                stop.message,
            )
            if state and not superseded:
                state = db.get(
                    PlatformSubscriptionState, state.id,
                    with_for_update=True, populate_existing=True,
                )
                if state and state.task_id == task.id:
                    if terminal:
                        state.blocked_code, state.manual = stop.code, False
                    state.last_check_at, state.next_check_at, state.deferred_reason = (
                        started,
                        until,
                        stop.message,
                    )
                else:
                    state = None
            else:
                state = None
            task.status, task.phase, task.error_code, task.error_message = (
                "cancelled" if superseded else "failed" if terminal else "pending",
                stop.code,
                stop.code,
                stop.message,
            )
            # 所有终态（failed/cancelled/task_superseded/subscription_paused）均须释放预约令牌并写入完成时间。
            task.celery_task_id = None
            if terminal or paused or superseded:
                task.completed_at = datetime.now()
            if paused:
                task.status = "cancelled"
                if state and state.task_id == task.id:
                    state.next_check_at, state.deferred_reason = utcnow(), None
                    state.task_id = None
            # 先提交任务状态与令牌释放，再使用独立会话更新账号状态，彻底隔离事务所有权。
            db.commit()
            if task.source_type == "session" and stop.code not in {"session_changed", "task_superseded"} and runtime is not None:
                clear_val = terminal and stop.code not in {
                    "auth_required",
                    "checkpoint",
                    "session_changed",
                }
                with get_sync_db() as account_db:
                    update_account_if_current(
                        account_db,
                        runtime.fingerprint,
                        last_error=stop.message,
                        status="unchecked" if clear_val else None,
                        clear_validation=clear_val,
                    )
        except StaleDownloadAttempt:
            db.rollback()
        finally:
            db.close()
        emit(stop.message, event="deferred", code=stop.code)
        return 0
    except StaleDownloadAttempt:
        emit("执行已取消或被替换", event="cancelled")
        return 0
    except Exception as exc:
        # 绝不输出上游异常原文，避免泄露带签名 URL、Cookie 或代理地址。
        code, message = engine_failure(exc)
        if runtime:
            _safe_rollback(runtime.db)
            _safe_rollback(getattr(runtime, "gate_db", None))
            recovery_db = get_sync_db()
            try:
                lock_download_attempt(recovery_db, task_id, token, PlatformDownloadTask)
                target_run_id = getattr(runtime, "current_run_id", None)
                if target_run_id is not None:
                    run_rec = recovery_db.get(PlatformSubscriptionRun, target_run_id)
                    if run_rec and run_rec.status == "running":
                        run_rec.status, run_rec.message, run_rec.finished_at = (
                            "deferred" if code == "infrastructure_unavailable" else "failed",
                            message,
                            utcnow(),
                        )
                task = recovery_db.get(PlatformDownloadTask, task_id)
                task.status, task.phase, task.error_code, task.error_message = (
                    "failed",
                    code,
                    code,
                    message,
                )
                state = record_unstarted_scan(
                    recovery_db,
                    task,
                    started,
                    "deferred" if code == "infrastructure_unavailable" else "failed",
                    message,
                )
                if state and code in TERMINAL_SCAN_ERRORS:
                    state = recovery_db.get(
                        PlatformSubscriptionState, state.id,
                        with_for_update=True, populate_existing=True,
                    )
                    if state and state.task_id == task.id:
                        state.blocked_code, state.manual, state.deferred_reason = (
                            code,
                            False,
                            message,
                        )
                task.completed_at, task.output_log = datetime.now(), message
                task.celery_task_id = None
                transient = code == "infrastructure_unavailable"
                if transient:
                    # 基础设施恢复后自动重试，不计为失败，也不改变会话检测结论。
                    options = json.loads(task.instagram_options or "{}")
                    options["not_before"] = (utcnow() + timedelta(minutes=5)).isoformat()
                    task.instagram_options = json.dumps(options)
                    task.status, task.celery_task_id, task.completed_at = (
                        "pending",
                        None,
                        None,
                    )
                recovery_db.commit()
                if runtime.testing and not transient:
                    with get_sync_db() as account_db:
                        if code in {"auth_required", "checkpoint"}:
                            update_account_if_current(
                                account_db,
                                runtime.fingerprint,
                                last_error=message,
                                status=code,
                            )
                        else:
                            update_account_if_current(
                                account_db,
                                runtime.fingerprint,
                                last_error=message,
                                status="unchecked",
                                clear_validation=True,
                            )
            except StaleDownloadAttempt:
                _safe_rollback(recovery_db)
                target_run_id = getattr(runtime, "current_run_id", None)
                if target_run_id is not None:
                    _finalize_run_record_detached(
                        target_run_id, status="cancelled", message="执行已取消或被替换",
                    )
            finally:
                recovery_db.close()
        emit(message, event="error", code=code, error_type=type(exc).__name__)
        return 1
    finally:
        if runtime:
            try:
                from app.services.subscription_records import sync_session_runs

                # A completed execution may no longer flush its fenced Session.
                # Synchronize only this session check with a fresh transaction;
                # task ownership is rechecked under its row lock.
                _safe_rollback(runtime.db)
                if runtime.testing:
                    with get_sync_db() as record_db:
                        sync_session_runs(record_db, task_id=task_id, token=token)
                        record_db.commit()
            except Exception:
                emit("运行记录等待后台恢复", event="record_pending")
            finally:
                runtime.close()


def _exit_on_terminate(signum, frame):
    # 取消任务时父进程会发送 SIGTERM；转为 SystemExit 才能执行 finally，释放通道锁与临时文件。
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _exit_on_terminate)
    sys.exit(run(int(sys.argv[1]), sys.argv[2]))
