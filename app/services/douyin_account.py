"""抖音单账号请求上下文、密文存储与健康状态。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path
import asyncio
import os
from typing import Any
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core import redis_client
from app.core.env_config import write_env_updates
from app.models.database import get_sync_db
from app.models.models import DouyinAccountProfile, SystemConfig
from app.services.douyin_cookie import get_cookie_value
from app.services.douyin_errors import DouyinRequestError
from app.services.douyin_signature import douyin_browser_name, douyin_browser_version


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36"
)
PROFILE_ID = 1
KEY_PATH = Path(__file__).resolve().parents[2] / ".runtime" / "douyin-account.key"
SIGNATURE_RECOVERY_MARKER = "douyin_signature_recovery_20260906"
RESPONSE_RECOVERY_MARKER = "douyin_response_isolation_recovery_20261117"


@dataclass(frozen=True)
class DouyinRequestContext:
    profile_id: int
    context_version: str
    cookie: str
    user_agent: str
    proxy_url: str | None


def _fingerprint(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()[:12]


def _context_version(profile: DouyinAccountProfile) -> str:
    """标识一次密文上下文，避免旧请求结果覆盖新保存的账号状态。"""
    material = "\x00".join((
        profile.encrypted_cookie or "",
        profile.user_agent or "",
        "1" if profile.proxy_enabled else "0",
        profile.encrypted_proxy_url or "",
    ))
    return sha256(material.encode("utf-8")).hexdigest()


def _fernet(*, create: bool) -> Fernet:
    if not KEY_PATH.exists():
        if not create:
            raise RuntimeError("抖音账号密钥不存在，请在设置中心重新保存账号档案")
        KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
        key = Fernet.generate_key()
        try:
            fd = os.open(KEY_PATH, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "wb") as handle:
                handle.write(key)
    try:
        return Fernet(KEY_PATH.read_bytes().strip())
    except (OSError, ValueError) as exc:
        raise RuntimeError("抖音账号密钥不可用，请检查项目根目录密钥文件权限") from exc


def _encrypt(value: str) -> str:
    return _fernet(create=True).encrypt(value.encode("utf-8")).decode("ascii")


def _decrypt(value: str | None) -> str:
    if not value:
        return ""
    try:
        return _fernet(create=False).decrypt(value.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError) as exc:
        raise RuntimeError("抖音账号密文无法解密，请在设置中心重新保存账号档案") from exc


def _normalize_user_agent(value: str | None) -> str:
    normalized = " ".join(str(value or DEFAULT_USER_AGENT).split())
    if len(normalized) < 20 or len(normalized) > 512:
        raise ValueError("User-Agent 长度必须在 20 到 512 个字符之间")
    return normalized


def _normalize_proxy_url(value: str | None) -> str | None:
    normalized = str(value or "").strip()
    if not normalized:
        return None
    try:
        parsed = urlsplit(normalized)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("代理地址格式不正确") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or port is None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("代理地址必须是包含端口的 http/https 地址")
    return normalized


def _profile_payload(profile: DouyinAccountProfile | None) -> dict[str, Any]:
    if profile is None:
        return {
            "configured": False,
            "name": "默认账号",
            "status": "unconfigured",
            "status_label": "未配置",
            "isolated": False,
            "user_agent": DEFAULT_USER_AGENT,
            "proxy_enabled": False,
            "proxy_label": None,
        }
    proxy_label = None
    if profile.proxy_enabled and profile.encrypted_proxy_url:
        try:
            parsed = urlsplit(_decrypt(profile.encrypted_proxy_url))
            proxy_label = f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"
        except Exception:
            proxy_label = "已配置（无法解密）"
    labels = {
        "unknown": "等待首次请求",
        "healthy": "正常",
        "degraded": "异常",
        "isolated": "已隔离",
    }
    return {
        "configured": bool(profile.encrypted_cookie),
        "name": profile.name,
        "status": profile.status,
        "status_label": labels.get(profile.status, "未知"),
        "isolated": profile.status == "isolated",
        "isolation_reason": profile.isolation_reason,
        "cookie_fingerprint": profile.cookie_fingerprint,
        "has_uifid": bool(profile.uifid_fingerprint),
        "uifid_fingerprint": profile.uifid_fingerprint,
        "user_agent": profile.user_agent,
        "browser_name": douyin_browser_name(profile.user_agent),
        "browser_version": douyin_browser_version(profile.user_agent),
        "proxy_enabled": bool(profile.proxy_enabled),
        "proxy_label": proxy_label,
        "consecutive_failures": int(profile.consecutive_failures or 0),
        "last_success_at": profile.last_success_at,
        "last_failure_at": profile.last_failure_at,
        "last_failure_code": profile.last_failure_code,
        "last_checked_at": profile.last_checked_at,
        "updated_at": profile.updated_at,
    }


async def get_account_status(db) -> dict[str, Any]:
    # 账号状态读取必须无锁：禁止在诊断等接口中持行锁跨入解密失败写回或异步线程。
    profile = await db.scalar(
        select(DouyinAccountProfile).where(DouyinAccountProfile.id == PROFILE_ID)
    )
    return _profile_payload(profile)


async def save_account_profile(
    db,
    *,
    cookie: str | None,
    user_agent: str | None,
    proxy_enabled: bool | None,
    proxy_url: str | None,
) -> dict[str, Any]:
    profile = await db.scalar(
        select(DouyinAccountProfile)
        .where(DouyinAccountProfile.id == PROFILE_ID)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    previous_version = _context_version(profile) if profile is not None else None
    clean_cookie = str(cookie or "").strip()
    if profile is None and not clean_cookie:
        raise ValueError("首次保存账号档案必须提供完整 Cookie")
    if clean_cookie and not get_cookie_value(clean_cookie, "UIFID"):
        raise ValueError("抖音 Cookie 缺少 UIFID，请从已登录页面复制完整 Cookie Header String")

    effective_proxy_enabled = (
        bool(profile.proxy_enabled) if proxy_enabled is None and profile else bool(proxy_enabled)
    )
    clean_proxy = _normalize_proxy_url(proxy_url) if effective_proxy_enabled and str(proxy_url or "").strip() else None
    clean_user_agent = _normalize_user_agent(
        user_agent if user_agent is not None else (profile.user_agent if profile else None)
    )
    if profile is not None and not clean_cookie:
        try:
            _decrypt(profile.encrypted_cookie)
        except RuntimeError as exc:
            raise ValueError("账号密钥不可用，请重新填写完整 Cookie") from exc
    if (
        profile is not None
        and effective_proxy_enabled
        and not clean_proxy
        and profile.encrypted_proxy_url
    ):
        try:
            _decrypt(profile.encrypted_proxy_url)
        except RuntimeError as exc:
            raise ValueError("代理密钥不可用，请重新填写代理地址") from exc
    if profile is None:
        profile = DouyinAccountProfile(
            id=PROFILE_ID,
            name="默认账号",
            encrypted_cookie=_encrypt(clean_cookie),
            cookie_fingerprint=_fingerprint(clean_cookie),
            uifid_fingerprint=_fingerprint(get_cookie_value(clean_cookie, "UIFID")),
            user_agent=clean_user_agent,
        )
        db.add(profile)
    elif clean_cookie:
        profile.encrypted_cookie = _encrypt(clean_cookie)
        profile.cookie_fingerprint = _fingerprint(clean_cookie)
        profile.uifid_fingerprint = _fingerprint(get_cookie_value(clean_cookie, "UIFID"))
    else:
        # 即使仅变更 UA/代理或重存相同配置（如 A->B->A），也重新生成密文以获得唯一会话版本。
        profile.encrypted_cookie = _encrypt(_decrypt(profile.encrypted_cookie))

    profile.user_agent = clean_user_agent
    profile.proxy_enabled = effective_proxy_enabled
    if effective_proxy_enabled:
        if clean_proxy:
            profile.encrypted_proxy_url = _encrypt(clean_proxy)
        elif not profile.encrypted_proxy_url:
            raise ValueError("启用代理时必须提供代理地址")
    else:
        profile.encrypted_proxy_url = None
    profile.status = "unknown"
    profile.isolation_reason = None
    profile.consecutive_failures = 0
    profile.last_failure_code = None
    await db.commit()
    await db.refresh(profile)
    if previous_version is not None:
        try:
            # 只删除明确属于被替换旧版本（或遗留无版本）的冷却，绝不误删并发 A->B->C 中 C 的新冷却。
            await asyncio.to_thread(
                redis_client.clear_douyin_risk_state,
                expected_context_version=previous_version,
            )
        except Exception:
            # 账号档案已经提交；共享缓存恢复后按最新档案继续请求。
            pass
    return _profile_payload(profile)


def _isolate_on_decryption_failure_sync(profile_id: int, expected_version: str, detail: str) -> None:
    """在独立短事务的行锁内核对版本后才隔离，避免旧解密失败覆盖并发保存的新账号。"""
    db = get_sync_db()
    try:
        profile = db.execute(
            select(DouyinAccountProfile)
            .where(DouyinAccountProfile.id == profile_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if profile is None or _context_version(profile) != expected_version:
            db.rollback()
            raise DouyinRequestError("session_changed", detail="account context superseded during decryption")
        profile.status = "isolated"
        profile.isolation_reason = "credential_decryption_failed"
        profile.last_failure_code = "credential_decryption_failed"
        profile.last_failure_at = datetime.now()
        try:
            redis_client.set_douyin_risk_state(
                "account_isolated",
                "credential_decryption_failed",
                0,
                context_version=expected_version,
            )
        except Exception:
            pass
        db.commit()
        raise DouyinRequestError("account_isolated", detail=detail)
    finally:
        db.close()


def get_active_context_version_sync(profile_id: int = PROFILE_ID) -> str | None:
    """无锁读取当前账号上下文版本，供调度入口按版本查询冷却状态。"""
    db = get_sync_db()
    try:
        profile = db.execute(
            select(DouyinAccountProfile).where(DouyinAccountProfile.id == profile_id)
        ).scalar_one_or_none()
        return _context_version(profile) if profile is not None else None
    finally:
        db.close()


def get_active_douyin_risk_state_sync(profile_id: int = PROFILE_ID) -> dict[str, Any]:
    """统一读取当前活跃账号版本的抖音风控状态；缺失账号/Redis 故障时绝不回退无版本全局状态。"""
    try:
        active_version = get_active_context_version_sync(profile_id)
    except Exception:
        return {
            "active": False,
            "error_type": None,
            "reason": None,
            "last_seen_at": None,
            "retry_after": 0,
            "context_version": None,
            "state_unavailable": True,
        }
    if not active_version:
        return {
            "active": False,
            "error_type": None,
            "reason": None,
            "last_seen_at": None,
            "retry_after": 0,
            "context_version": None,
            "state_unavailable": False,
            "profile_missing": True,
        }
    try:
        return redis_client.get_douyin_risk_state(context_version=active_version, require_version=True)
    except Exception:
        return {
            "active": False,
            "error_type": None,
            "reason": None,
            "last_seen_at": None,
            "retry_after": 0,
            "context_version": active_version,
            "state_unavailable": True,
        }


def get_request_context_sync(db) -> DouyinRequestContext:
    profile = db.execute(
        select(DouyinAccountProfile).where(DouyinAccountProfile.id == PROFILE_ID)
    ).scalar_one_or_none()
    if profile is None or not profile.encrypted_cookie:
        raise DouyinRequestError("cookie_invalid", detail="douyin account profile is not configured")
    context_version = _context_version(profile)
    # 无锁读取路径绝不重写全局 Redis 冷却/隔离键，避免旧快照延迟覆盖新账号冷却。
    if profile.status == "isolated":
        raise DouyinRequestError("account_isolated", detail=profile.isolation_reason or "isolated")
    try:
        return DouyinRequestContext(
            profile_id=profile.id,
            context_version=context_version,
            cookie=_decrypt(profile.encrypted_cookie),
            user_agent=_normalize_user_agent(profile.user_agent),
            proxy_url=_decrypt(profile.encrypted_proxy_url) if profile.proxy_enabled else None,
        )
    except (RuntimeError, ValueError) as exc:
        _isolate_on_decryption_failure_sync(profile.id, context_version, str(exc))


async def get_request_context(db) -> DouyinRequestContext:
    # 普通上下文读取必须无锁：禁止跨越外部网络请求持有账号行锁，也不重写全局 Redis 状态。
    profile = await db.scalar(
        select(DouyinAccountProfile).where(DouyinAccountProfile.id == PROFILE_ID)
    )
    if profile is None or not profile.encrypted_cookie:
        raise DouyinRequestError("cookie_invalid", detail="douyin account profile is not configured")
    context_version = _context_version(profile)
    if profile.status == "isolated":
        raise DouyinRequestError("account_isolated", detail=profile.isolation_reason or "isolated")
    try:
        return DouyinRequestContext(
            profile_id=profile.id,
            context_version=context_version,
            cookie=_decrypt(profile.encrypted_cookie),
            user_agent=_normalize_user_agent(profile.user_agent),
            proxy_url=_decrypt(profile.encrypted_proxy_url) if profile.proxy_enabled else None,
        )
    except (RuntimeError, ValueError) as exc:
        await asyncio.to_thread(
            _isolate_on_decryption_failure_sync, profile.id, context_version, str(exc)
        )


def account_context_state_sync(
    profile_id: int | None,
    context_version: str | None,
) -> str:
    """无锁检查账号上下文状态，返回 current / stale / isolated / missing。"""
    if not profile_id or not context_version:
        return "missing"
    db = get_sync_db()
    try:
        profile = db.execute(
            select(DouyinAccountProfile).where(DouyinAccountProfile.id == profile_id)
        ).scalar_one_or_none()
        if profile is None:
            return "missing"
        if _context_version(profile) != context_version:
            return "stale"
        if profile.status == "isolated":
            return "isolated"
        return "current"
    finally:
        db.close()


def is_account_context_current_sync(
    profile_id: int | None,
    context_version: str | None,
) -> bool:
    """仅当上下文版本匹配且账号未被隔离时返回 True。"""
    return account_context_state_sync(profile_id, context_version) == "current"


def record_request_result_status(
    profile_id: int | None,
    context_version: str | None,
    error_code: str | None = None,
    *,
    cooldown_seconds: int | None = None,
    cooldown_reason: str | None = None,
) -> dict[str, Any]:
    """在账号行锁内核对版本并更新健康状态及同版本冷却，区分 stale 与 isolated。"""
    if not profile_id:
        return {"status": "unmanaged", "isolated": False, "cooldown_written": False}
    db = get_sync_db()
    try:
        profile = db.execute(
            select(DouyinAccountProfile)
            .where(DouyinAccountProfile.id == profile_id)
            .with_for_update()
        ).scalar_one_or_none()
        if profile is None:
            return {"status": "missing", "isolated": False, "cooldown_written": False}
        active_version = _context_version(profile)
        if not context_version or active_version != context_version:
            return {
                "status": "stale",
                "isolated": False,
                "cooldown_written": False,
                "active_version": active_version,
            }
        now = datetime.now()
        profile.last_checked_at = now
        if profile.status == "isolated":
            if error_code is None:
                profile.last_success_at = now
            else:
                profile.last_failure_at = now
                profile.last_failure_code = error_code
            db.commit()
            return {"status": "isolated", "isolated": True, "cooldown_written": False}
        cooldown_written = False
        if error_code is None:
            profile.status = "healthy"
            profile.isolation_reason = None
            profile.consecutive_failures = 0
            profile.last_success_at = now
            profile.last_failure_code = None
        else:
            previous_code = profile.last_failure_code
            profile.consecutive_failures = (
                int(profile.consecutive_failures or 0) + 1 if previous_code == error_code else 1
            )
            profile.last_failure_at = now
            profile.last_failure_code = error_code
            # 只有连续、明确的登录失效才能隔离账号；限流、安全校验及网络/
            # 响应格式异常只能降级或冷却，不能要求重新保存有效 Cookie。
            isolate = error_code == "cookie_invalid" and profile.consecutive_failures >= 3
            profile.status = "isolated" if isolate else "degraded"
            profile.isolation_reason = error_code if isolate else None
            if isolate:
                try:
                    redis_client.set_douyin_risk_state(
                        "account_isolated",
                        error_code,
                        0,
                        context_version=active_version,
                    )
                    cooldown_written = True
                except Exception:
                    pass
            elif (
                cooldown_seconds is not None
                and cooldown_seconds > 0
                and error_code in {"browser_identity_missing", "argus_blocked", "rate_limited"}
            ):
                # 持有账号档案行锁期间写入同版本冷却，避免与并发换号交错。
                try:
                    redis_client.set_douyin_risk_state(
                        error_code,
                        cooldown_reason or error_code,
                        cooldown_seconds,
                        context_version=active_version,
                    )
                    cooldown_written = True
                except Exception:
                    pass
        db.commit()
        return {
            "status": "isolated" if profile.status == "isolated" else "recorded",
            "isolated": profile.status == "isolated",
            "cooldown_written": cooldown_written,
        }
    finally:
        db.close()


def record_request_result(
    profile_id: int | None,
    context_version: str | None,
    error_code: str | None = None,
) -> bool:
    result = record_request_result_status(profile_id, context_version, error_code)
    return bool(result.get("isolated"))


def migrate_legacy_account_sync() -> bool:
    """一次性把旧明文 Cookie 迁移为独立密文档案。"""
    db = get_sync_db()
    migrated = False
    try:
        profile = db.execute(
            select(DouyinAccountProfile).where(DouyinAccountProfile.id == PROFILE_ID)
        ).scalar_one_or_none()
        legacy_row = db.execute(
            select(SystemConfig).where(SystemConfig.key == "douyin_cookie")
        ).scalar_one_or_none()
        legacy_cookie = str(legacy_row.value or "").strip() if legacy_row else ""
        if not legacy_cookie:
            from app.core.config import settings
            legacy_cookie = str(settings.snapshot().DOUYIN_COOKIE or "").strip()
        if legacy_cookie:
            migrated = True
        if profile is None and legacy_cookie:
            uifid = get_cookie_value(legacy_cookie, "UIFID")
            profile = DouyinAccountProfile(
                id=PROFILE_ID,
                name="默认账号",
                encrypted_cookie=_encrypt(legacy_cookie),
                cookie_fingerprint=_fingerprint(legacy_cookie),
                uifid_fingerprint=_fingerprint(uifid) if uifid else None,
                user_agent=DEFAULT_USER_AGENT,
                status="unknown" if uifid else "isolated",
                isolation_reason=None if uifid else "browser_identity_missing",
            )
            db.add(profile)
        if legacy_row is not None:
            db.delete(legacy_row)
            migrated = True
        db.commit()
    finally:
        db.close()
    if migrated:
        write_env_updates({"DOUYIN_COOKIE": ""})
        try:
            redis_client.redis_client.delete(redis_client.COOKIE_KEY)
        except Exception:
            pass
    return migrated


def recover_legacy_signature_isolation_sync() -> bool:
    """一次性解除被旧版错误归类为账号风控的签名失败状态。"""
    db = get_sync_db()
    recovered = False
    try:
        marker = db.execute(
            select(SystemConfig).where(SystemConfig.key == SIGNATURE_RECOVERY_MARKER)
        ).scalar_one_or_none()
        if marker is not None:
            return False

        profile = db.execute(
            select(DouyinAccountProfile).where(DouyinAccountProfile.id == PROFILE_ID)
        ).scalar_one_or_none()
        if profile is not None and (
            profile.isolation_reason == "argus_blocked"
            or profile.last_failure_code == "argus_blocked"
        ):
            profile.status = "unknown"
            profile.isolation_reason = None
            profile.consecutive_failures = 0
            profile.last_failure_code = None
            recovered = True

        db.add(SystemConfig(key=SIGNATURE_RECOVERY_MARKER, value="completed"))
        db.commit()
    except IntegrityError:
        # 多 Web worker 同时启动时，只允许第一个进程执行一次性恢复。
        db.rollback()
        return False
    finally:
        db.close()

    if recovered:
        try:
            redis_client.clear_douyin_risk_state()
        except Exception:
            pass
    return recovered


def recover_legacy_response_isolation_sync() -> bool:
    """旧解析器无法证明登录失效：一次性恢复为待验证，保留失败诊断。"""
    db = get_sync_db()
    recovered = False
    try:
        profile = db.execute(
            select(DouyinAccountProfile)
            .where(DouyinAccountProfile.id == PROFILE_ID)
            .with_for_update()
        ).scalar_one_or_none()
        marker = db.execute(select(SystemConfig).where(
            SystemConfig.key == RESPONSE_RECOVERY_MARKER
        )).scalar_one_or_none()
        if marker is None and profile is not None and profile.status == "isolated" and profile.isolation_reason in {
            "cookie_invalid", "argus_blocked", "rate_limited",
        }:
            profile.status = "unknown"
            profile.isolation_reason = None
            profile.consecutive_failures = 0
            recovered = True
        if marker is None:
            db.add(SystemConfig(key=RESPONSE_RECOVERY_MARKER, value="completed"))
        # 持有账号行锁时清理，避免覆盖另一个进程刚确认的真实登录失效。
        # 重启可补清上次遗留的闸门，但不能解除新逻辑确认的隔离。
        if profile is not None and profile.status != "isolated":
            redis_client.clear_douyin_account_isolation()
        db.commit()
    except IntegrityError:
        db.rollback()
        return False
    finally:
        db.close()
    return recovered
