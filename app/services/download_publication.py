"""正式媒体发布、元数据侧车、续传描述与数据库完成记录之间的可恢复协调。"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
from uuid import uuid4

from sqlalchemy import delete, event, select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import Session

from app.core import env_config
from app.models.models import DownloadTask, SystemConfig
from app.services.download_lifecycle import lock_download_attempt
from app.services.filesystem_durability import sync_directory, write_journal


logger = logging.getLogger(__name__)
_MARKER_PREFIX = "media-publication:"


def publication_directory() -> Path:
    return env_config.ENV_PATH.parent / ".runtime" / "media-publications"


def _identity(path: Path) -> list[int]:
    stat = path.stat()
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def _bounded_stage_path(target: Path, pub_id: str, suffix: str) -> Path:
    """生成有界且唯一的文件名（<=43 字符），避免长文件名超限或截断已有文件。"""
    digest = hashlib.sha256(target.name.encode("utf-8")).hexdigest()[:12]
    return target.parent / f".pub-{pub_id[:16]}-{digest}{suffix}"


_DEFAULT_TCP_PORTS = {
    "postgresql": 5432,
    "mysql": 3306,
    "mariadb": 3306,
}
_ROUTING_OR_SCHEMA_QUERY_KEYS = frozenset({
    "host",
    "port",
    "unix_socket",
    "service",
    "options",
    "currentschema",
    "schema",
})


def _extract_url(bind_or_url):
    from sqlalchemy.engine import URL

    if isinstance(bind_or_url, URL):
        return bind_or_url
    if isinstance(bind_or_url, str):
        return make_url(bind_or_url)
    if hasattr(bind_or_url, "url"):
        return bind_or_url.url
    if hasattr(bind_or_url, "engine") and hasattr(bind_or_url.engine, "url"):
        return bind_or_url.engine.url
    return None


def _has_ambiguous_routing_or_schema(url) -> bool:
    host = url.host or ""
    if not host or host.startswith("/"):
        return True
    for k in (url.query or {}):
        if str(k).lower() in _ROUTING_OR_SCHEMA_QUERY_KEYS:
            return True
    return False


def _legacy_database_fingerprint(bind_or_url, *, override_port: bool = False, port_value: int | None = None) -> str | None:
    """兼容旧版本（未规范化默认 TCP 端口）的指纹；仅限明确无 socket/query/schema 覆写的 TCP URL。"""
    try:
        url = _extract_url(bind_or_url)
        if url is None:
            return None
        backend = (url.get_backend_name() or "").lower()
        if backend == "sqlite" or _has_ambiguous_routing_or_schema(url):
            return None
        payload = {
            "backend": backend,
            "host": (url.host or "").lower(),
            "port": port_value if override_port else url.port,
            "database": url.database or "",
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    except Exception:
        return None


def database_fingerprint(bind_or_url) -> str | None:
    """计算不含凭据的数据库身份指纹（绝不保存或连接清单中的明文 URL）。

    对明确 TCP URL 规范化默认端口（postgresql:5432, mysql/mariadb:3306）；
    Unix socket、空 host、query 覆写 host/port 或 schema 参数不与默认 TCP 端口混同。
    """
    try:
        url = _extract_url(bind_or_url)
        if url is None:
            return None
        backend = (url.get_backend_name() or "").lower()
        if backend == "sqlite":
            db_name = url.database or ""
            if db_name and db_name != ":memory:":
                db_name = os.path.normcase(str(Path(db_name).expanduser().resolve()))
            payload: dict = {"backend": backend, "database": db_name}
        else:
            host = (url.host or "").lower()
            query_overrides = {
                str(k).lower(): url.query[k]
                for k in sorted(url.query or {})
                if str(k).lower() in _ROUTING_OR_SCHEMA_QUERY_KEYS
            }
            is_clean_tcp = bool(host and not host.startswith("/") and not query_overrides)
            port = url.port if url.port is not None else (_DEFAULT_TCP_PORTS.get(backend) if is_clean_tcp else None)
            payload = {
                "backend": backend,
                "host": host,
                "port": port,
                "database": url.database or "",
            }
            if query_overrides:
                payload["routing"] = query_overrides
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    except Exception:
        return None


def _entry_matches_bind(entry: dict, bind) -> bool:
    """校验清单与当前受信 bind 是否属于同一数据库；身份不明或错库一律保留隔离。"""
    current_fp = database_fingerprint(bind)
    if not current_fp:
        return False
    manifest_fp = entry.get("database_fingerprint")
    if isinstance(manifest_fp, str) and manifest_fp:
        if manifest_fp == current_fp:
            return True
        # 兼容前版本对明确 TCP 默认端口 URL 以 port=None 生成的指纹；socket/query/schema 覆写或非默认端口绝不放行。
        url = _extract_url(bind)
        if url is not None:
            backend = (url.get_backend_name() or "").lower()
            default_port = _DEFAULT_TCP_PORTS.get(backend)
            if (
                backend != "sqlite"
                and not _has_ambiguous_routing_or_schema(url)
                and default_port is not None
                and url.port in (None, default_port)
            ):
                legacy_fp = _legacy_database_fingerprint(url, override_port=True, port_value=None)
                if legacy_fp and manifest_fp == legacy_fp:
                    return True
        return False
    legacy_url = entry.get("database_url")
    if isinstance(legacy_url, str) and legacy_url:
        legacy_fp = database_fingerprint(legacy_url)
        return bool(legacy_fp and legacy_fp == current_fp)
    return False


def _read_entry(journal: Path) -> dict | None:
    try:
        data = json.loads(journal.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except FileNotFoundError:
        # 另一恢复进程可能已经在相同任务行锁保护下完成清理。
        return None
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        logger.warning("媒体发布清单损坏或不可读，已保留隔离: %s", journal.name)
        return None


def _fsync_file(path: Path) -> None:
    with open(path, "r+b") as handle:
        os.fsync(handle.fileno())


def _stage_backup(src: Path, backup: Path) -> None:
    """优先硬链接备份；在跨设备或禁止硬链接环境回退为独占临时拷贝 + fsync。"""
    try:
        _fsync_file(src)
    except OSError:
        pass
    try:
        os.link(src, backup)
        sync_directory(backup.parent)
        return
    except OSError:
        tmp_backup = backup.with_name(f"{backup.name}.copy")
        fd = None
        try:
            fd = os.open(str(tmp_backup), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with open(src, "rb") as rf, os.fdopen(fd, "wb") as wf:
                fd = None
                shutil.copyfileobj(rf, wf)
                wf.flush()
                os.fsync(wf.fileno())
            if tmp_backup.stat().st_size != src.stat().st_size:
                raise OSError("备份拷贝字节数与原文件不一致")
            os.replace(tmp_backup, backup)
            sync_directory(backup.parent)
        except Exception:
            if fd is not None:
                os.close(fd)
            try:
                tmp_backup.unlink(missing_ok=True)
            except OSError:
                pass
            raise


def _write_staged_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    sync_directory(path.parent)


def _rollback_single_file(item: dict, *, restore_temp: bool = False) -> None:
    """严格幂等回滚单个文件（主媒体或元数据侧车）。

    即使 temporary 存在也必须核验 target 身份，防止覆盖后继文件；
    同时兼容 byte-copy 备份（original_target_identity != backup_identity）与历史清单。
    """
    target = Path(item["target"])
    backup = Path(item["backup"])
    temporary = Path(item["temporary"])
    if backup.is_symlink() or target.is_symlink() or temporary.is_symlink():
        raise RuntimeError("媒体发布路径被替换为符号链接，保留恢复清单")
    existed = bool(item.get("existed"))
    backup_id = item.get("backup_identity")
    original_id = item.get("original_target_identity") or backup_id
    published_id = item.get("published_identity")

    if backup.exists() and backup_id and _identity(backup) != backup_id:
        raise RuntimeError("媒体发布备份被修改，保留恢复清单")

    if target.exists():
        cur_target_id = _identity(target)
        is_original = bool(original_id and cur_target_id == original_id)
        is_restored = bool(backup_id and cur_target_id == backup_id)
        is_ours = bool(published_id and cur_target_id == published_id)
        # 无论 temporary 是否存在，绝不能覆盖不属于本次发布的后继目标文件。
        if not (is_original or is_restored or is_ours):
            raise RuntimeError("媒体或侧车已被后继执行或用户修改，保留恢复清单与备份，不覆盖当前文件")
        if is_original or is_restored:
            # 目标仍为原文件或已完成恢复：安全回收自己的备份与侧车暂存文件（保留主媒体续传 temp）。
            if backup.exists():
                backup.unlink()
                sync_directory(backup.parent)
            if not restore_temp and temporary.exists():
                if not published_id or _identity(temporary) == published_id:
                    temporary.unlink(missing_ok=True)
                    sync_directory(temporary.parent)
            return
        # 目标确为本次发布的载荷（is_ours == True）
        if restore_temp:
            if temporary.exists():
                if _identity(temporary) != published_id:
                    raise RuntimeError("临时文件已被其他执行重建，保留恢复清单与目标证据")
            else:
                os.replace(target, temporary)
                sync_directory(temporary.parent)
    else:
        is_restored = False

    if backup.exists():
        os.replace(backup, target)
        sync_directory(target.parent)
    elif existed and not is_restored:
        raise RuntimeError("原媒体备份缺失，保留发布恢复清单")
    elif not existed and target.exists():
        if published_id and _identity(target) != published_id:
            raise RuntimeError("新增目标已被其他执行修改，保留恢复清单，不删除")
        target.unlink()
        sync_directory(target.parent)

    if not restore_temp and temporary.exists():
        if not published_id or _identity(temporary) == published_id:
            temporary.unlink(missing_ok=True)
            sync_directory(temporary.parent)


def _cleanup_committed_file(item: dict) -> None:
    backup = Path(item["backup"])
    if backup.is_symlink():
        raise RuntimeError("媒体发布备份路径被替换为符号链接，保留恢复清单")
    if backup.exists():
        backup_id = item.get("backup_identity")
        if backup_id and _identity(backup) != backup_id:
            raise RuntimeError("媒体发布备份被修改，保留恢复清单")
        backup.unlink()
        sync_directory(backup.parent)


def _settle(db, journal: Path) -> bool:
    entry = _read_entry(journal)
    if entry is None:
        return False
    if not _entry_matches_bind(entry, db.get_bind()):
        logger.warning("媒体发布清单数据库身份不匹配或缺失，保留隔离: %s", journal.name)
        return False
    db.execute(select(DownloadTask.id).where(DownloadTask.id == entry["task_id"]).with_for_update())
    # 等行锁期间清单可能已被另一恢复者移除，不能拿旧快照再做一次回滚。
    entry = _read_entry(journal)
    if entry is None:
        return False
    if not _entry_matches_bind(entry, db.get_bind()):
        logger.warning("媒体发布清单数据库身份在锁内校验不匹配，保留隔离: %s", journal.name)
        return False
    committed = db.scalar(select(SystemConfig.value).where(SystemConfig.key == entry["marker"])) == "committed"
    sidecars = entry.get("sidecars") or []
    resume_descriptor_raw = entry.get("resume_descriptor")

    if not committed:
        _rollback_single_file(entry, restore_temp=True)
        for sidecar_item in sidecars:
            _rollback_single_file(sidecar_item, restore_temp=False)
    else:
        _cleanup_committed_file(entry)
        for sidecar_item in sidecars:
            sc_temp = Path(sidecar_item["temporary"])
            sc_pub_id = sidecar_item.get("published_identity")
            if sc_temp.exists() and not sc_temp.is_symlink():
                if not sc_pub_id or _identity(sc_temp) == sc_pub_id:
                    sc_temp.unlink(missing_ok=True)
                    sync_directory(sc_temp.parent)
            _cleanup_committed_file(sidecar_item)
        if isinstance(resume_descriptor_raw, str) and resume_descriptor_raw:
            resume_desc = Path(resume_descriptor_raw)
            resume_desc_id = entry.get("resume_descriptor_identity")
            expected_desc = Path(str(entry["temporary"]) + ".json")
            if (
                isinstance(resume_desc_id, list)
                and len(resume_desc_id) == 4
                and not resume_desc.is_symlink()
                and resume_desc.exists()
                and os.path.normcase(str(resume_desc.resolve())) == os.path.normcase(str(expected_desc.resolve()))
                and _identity(resume_desc) == resume_desc_id
            ):
                resume_desc.unlink(missing_ok=True)
                sync_directory(resume_desc.parent)
            elif resume_desc.exists():
                logger.warning("续传描述身份缺失、路径不符或已被替换，保留文件: %s", resume_desc.name)

    journal.unlink()
    sync_directory(journal.parent)
    # 清单已持久移除后才回收 marker；反向顺序会让重启误判为回滚。
    db.execute(delete(SystemConfig).where(SystemConfig.key == entry["marker"]))
    return True


def _recover_one(journal: Path, bind=None) -> bool:
    entry = _read_entry(journal)
    if entry is None:
        return False
    if bind is None:
        from app.models.database import get_sync_db

        with get_sync_db() as db:
            if not _entry_matches_bind(entry, db.get_bind()):
                logger.warning("媒体发布清单与当前受信数据库不匹配或身份不明，保留隔离: %s", journal.name)
                return False
            settled = _settle(db, journal)
            if settled:
                db.commit()
            else:
                db.rollback()
            return settled
    if not _entry_matches_bind(entry, bind):
        logger.warning("媒体发布清单与当前受信数据库不匹配或身份不明，保留隔离: %s", journal.name)
        return False
    with Session(bind) as db:
        settled = _settle(db, journal)
        if settled:
            db.commit()
        else:
            db.rollback()
        return settled


def _bind_settlement(db) -> None:
    if db.info.get("media_publication_listener"):
        return
    db.info["media_publication_listener"] = True

    def settle(session, transaction):
        if transaction.parent is not None:
            return
        # 与媒体删除一致：外层事务释放连接和行锁后，独立事务才读取提交证明。
        # 不在 MediaPublication.__exit__ 中提交调用方尚未结束的数据库事务。
        for journal in session.info.pop("media_publication_journals", []):
            try:
                _recover_one(journal, session.get_bind())
            except Exception:
                # 数据库结果已确定；恢复失败保留清单，不能伪报下载提交失败。
                logger.exception("媒体发布清单待恢复: %s", journal.name)

    event.listen(db, "after_transaction_end", settle)


def verify_publication_outcome(
    task_id: int,
    token: str,
    marker_key: str,
    *,
    session_factory=None,
) -> bool | None:
    """严格仅凭本次发布的唯一 SystemConfig marker 核验提交结果：
    True=已确认提交，False=明确未提交，None=暂时无法确认。
    绝不以同 token 历史记录替代唯一提交证明。
    """
    if session_factory is None:
        from app.models.database import get_sync_db
        session_factory = get_sync_db

    try:
        with session_factory() as check_db:
            marker_val = check_db.scalar(select(SystemConfig.value).where(SystemConfig.key == marker_key))
            return marker_val == "committed"
    except Exception:
        logger.warning("无法用独立会话核实媒体发布唯一标记，保留恢复材料: task_id=%s", task_id)
        return None


def _cleanup_unstaged_artifacts(paths: list[Path]) -> None:
    for p in paths:
        try:
            if not p.is_symlink() and p.exists():
                p.unlink(missing_ok=True)
                if p.parent.exists():
                    sync_directory(p.parent)
        except OSError:
            pass


class MediaPublication:
    """显式状态机的媒体发布上下文，避免生成器 GC 在提交后/不确定态误触发 db.rollback()。"""

    def __init__(
        self,
        db,
        task_id: int,
        token: str,
        temporary: str,
        target: str,
        *,
        sidecars: list[tuple[str, bytes]] | None = None,
        resume_descriptor: str | None = None,
    ):
        self.db = db
        self.task_id = task_id
        self.token = token
        self.temporary = temporary
        self.target = target
        self.sidecars = sidecars or []
        self.resume_descriptor = resume_descriptor
        self.publication_id = uuid4().hex
        self.marker_key = f"{_MARKER_PREFIX}{self.publication_id}"
        self.journal = publication_directory() / f"{task_id}-{self.publication_id}.json"
        self._state = "init"

    def _remove_from_session_list(self) -> None:
        journals = self.db.info.get("media_publication_journals")
        if isinstance(journals, list) and self.journal in journals:
            journals.remove(self.journal)

    def __enter__(self) -> "MediaPublication":
        lock_download_attempt(self.db, self.task_id, self.token)
        target_path, temp_path = Path(self.target), Path(self.temporary)
        if target_path.is_symlink() or temp_path.is_symlink() or temp_path.stat().st_size <= 0:
            raise ValueError("发布文件为空或路径为符号链接")
        if target_path.parent.resolve() != temp_path.parent.resolve():
            raise ValueError("临时文件与目标文件不在同一目录")
        db_fp = database_fingerprint(self.db.get_bind())
        if not db_fp:
            raise RuntimeError("无法获取当前受信数据库身份指纹，已停止发布")

        # 先恢复同一数据库下遗留的未结算清单；错库隔离清单绝不覆盖或阻塞新发布（新清单使用唯一 publication_id）。
        active = self.db.info.get("media_publication_journals", [])
        for pending in sorted(publication_directory().glob(f"{self.task_id}-*.json")):
            if pending in active:
                raise RuntimeError("本次执行已有未结束的媒体发布事务")
            pending_entry = _read_entry(pending)
            if pending_entry is None:
                continue
            if not _entry_matches_bind(pending_entry, self.db.get_bind()):
                logger.warning("跳过错库或身份不明的隔离清单（不会被新发布覆盖）: %s", pending.name)
                continue
            _settle(self.db, pending)

        backup = _bounded_stage_path(target_path, self.publication_id, ".previous")
        if backup.exists() or backup.is_symlink():
            raise RuntimeError("媒体发布备份已存在，保留文件等待恢复")
        existed = target_path.exists()
        original_target_identity = _identity(target_path) if existed else None

        staged_sidecars: list[dict] = []
        created_before_journal: list[Path] = []
        journal_written = False
        try:
            for sidecar_raw, content in self.sidecars:
                sc_path = Path(sidecar_raw)
                if sc_path.is_symlink():
                    raise ValueError("元数据侧车路径为符号链接")
                sc_temp = _bounded_stage_path(sc_path, self.publication_id, ".tmp")
                sc_backup = _bounded_stage_path(sc_path, self.publication_id, ".previous")
                if sc_backup.exists() or sc_backup.is_symlink():
                    raise RuntimeError("元数据侧车备份已存在，保留文件等待恢复")
                created_before_journal.append(sc_temp)
                _write_staged_bytes(sc_temp, content)
                sc_existed = sc_path.exists()
                sc_original_id = _identity(sc_path) if sc_existed else None
                if sc_existed:
                    created_before_journal.append(sc_backup)
                    _stage_backup(sc_path, sc_backup)
                staged_sidecars.append({
                    "target": str(sc_path),
                    "temporary": str(sc_temp),
                    "backup": str(sc_backup),
                    "existed": sc_existed,
                    "original_target_identity": sc_original_id,
                    "backup_identity": _identity(sc_backup) if sc_existed else None,
                    "published_identity": _identity(sc_temp),
                })

            resume_desc_val = None
            resume_desc_identity = None
            if self.resume_descriptor:
                desc_path = Path(self.resume_descriptor)
                expected_desc = Path(str(temp_path) + ".json")
                if (
                    not desc_path.is_symlink()
                    and desc_path.is_file()
                    and os.path.normcase(str(desc_path.resolve())) == os.path.normcase(str(expected_desc.resolve()))
                ):
                    resume_desc_val = str(desc_path)
                    resume_desc_identity = _identity(desc_path)

            entry = {
                "publication_id": self.publication_id,
                "task_id": self.task_id,
                "token": self.token,
                "temporary": str(temp_path),
                "target": str(target_path),
                "published_identity": _identity(temp_path),
                "backup": str(backup),
                "existed": existed,
                "original_target_identity": original_target_identity,
                "backup_identity": None,
                "marker": self.marker_key,
                "database_fingerprint": db_fp,
                "sidecars": staged_sidecars,
                "resume_descriptor": resume_desc_val,
                "resume_descriptor_identity": resume_desc_identity,
            }
            if existed:
                created_before_journal.append(backup)
                _stage_backup(target_path, backup)
                entry["backup_identity"] = _identity(backup)
            write_journal(self.journal, entry)
            journal_written = True
            _bind_settlement(self.db)
            self.db.info.setdefault("media_publication_journals", []).append(self.journal)
            self._state = "active"
            self.db.add(SystemConfig(key=self.marker_key, value="committed"))
            _fsync_file(temp_path)
            os.replace(temp_path, target_path)
            sync_directory(target_path.parent)
            for sc in staged_sidecars:
                os.replace(Path(sc["temporary"]), Path(sc["target"]))
                sync_directory(Path(sc["target"]).parent)
            return self
        except BaseException:
            if not journal_written:
                _cleanup_unstaged_artifacts(created_before_journal)
            self._state = "aborted"
            try:
                if self.db.in_transaction():
                    self.db.rollback()
            except InvalidRequestError:
                pass
            raise

    def finish_committed(self) -> None:
        if self._state in {"committed", "uncertain"}:
            return
        self._state = "committed"
        self._remove_from_session_list()
        if self.journal.exists():
            _recover_one(self.journal, self.db.get_bind())

    def finish_uncertain(self) -> None:
        """提交状态不确定时显式结束上下文：不回滚 Session、不删除清单/标记/现场。"""
        self._state = "uncertain"
        self._remove_from_session_list()

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self._state in {"committed", "uncertain", "rolled_back"}:
            return False
        if exc_type is None:
            # 若外层数据库事务仍活跃，绝不能提前独立结算（否则会误回滚或在 PG 上自锁）；
            # 交由 after_transaction_end 在提交或回滚结束后结算。
            if self.db.in_transaction():
                return False
            self.finish_committed()
            return False
        self._state = "rolled_back"
        try:
            if self.db.in_transaction():
                self.db.rollback()
        except InvalidRequestError:
            pass
        # 若 after_transaction_end 未及时结算（如 Session 状态异常），显式安全补一次。
        if self.journal.exists():
            try:
                _recover_one(self.journal, self.db.get_bind())
            except Exception:
                logger.exception("媒体发布清单待恢复: %s", self.journal.name)
        return False


def publish_media(
    db,
    task_id: int,
    token: str,
    temporary: str,
    target: str,
    *,
    sidecars: list[tuple[str, bytes]] | None = None,
    resume_descriptor: str | None = None,
) -> MediaPublication:
    return MediaPublication(
        db,
        task_id,
        token,
        temporary,
        target,
        sidecars=sidecars,
        resume_descriptor=resume_descriptor,
    )


def _collect_orphan_markers(db) -> None:
    # 先快照已提交 marker，再扫描清单。新发布必须先持久化清单，最后才提交
    # marker，因此并发新发布不会落入这份快照；清单消失则表示文件已安全结算。
    markers = set(db.scalars(select(SystemConfig.key).where(SystemConfig.key.startswith(_MARKER_PREFIX))))
    if not markers:
        return
    directory = publication_directory()
    try:
        with os.scandir(directory) as entries:
            journals = [Path(item.path) for item in entries if item.name.endswith(".json")]
    except FileNotFoundError:
        journals = []
    for journal in journals:
        entry = _read_entry(journal)
        if entry is None:
            if journal.exists():
                return
            continue
        if not _entry_matches_bind(entry, db.get_bind()):
            return
        if isinstance(entry.get("marker"), str):
            markers.discard(entry["marker"])
    if directory.exists():
        # 即便上一恢复进程在 unlink 后、目录 fsync 前中断，也要先确认可见的
        # 清单缺失已持久化，再删除相应数据库提交证明。
        sync_directory(directory)
    keys = sorted(markers)
    for offset in range(0, len(keys), 500):
        db.execute(delete(SystemConfig).where(SystemConfig.key.in_(keys[offset:offset + 500])))


def recover_media_publications() -> None:
    for journal in sorted(publication_directory().glob("*.json")):
        try:
            _recover_one(journal)
        except Exception:
            logger.exception("媒体发布清单恢复暂未完成，保留等待重试: %s", journal.name)
    # 使用独立短事务清理历史 marker，绝不提交业务调用方的事务。
    from app.models.database import get_sync_db

    with get_sync_db() as db:
        _collect_orphan_markers(db)
        db.commit()
