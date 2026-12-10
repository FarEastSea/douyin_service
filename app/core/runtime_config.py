"""
运行期配置管理。

网页持久化的 .env 为权威来源；system_config 保留兼容旧数据及事务记录。
"""

import asyncio
from typing import Any, Dict, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.models import SystemConfig


CONFIG_PREFIX = "runtime:"

RUNTIME_CONFIG_ENV_KEYS = {
    "auto_check_enabled": "AUTO_CHECK_ENABLED",
    "douyin_story_enabled": "DOUYIN_STORY_ENABLED",
    "subscription_check_interval": "DEFAULT_CHECK_INTERVAL",
    "douyin_request_delay": "REQUEST_DELAY",
    "douyin_risk_cooldown_seconds": "DOUYIN_RISK_COOLDOWN_SECONDS",
    "douyin_risk_auto_retry": "DOUYIN_RISK_AUTO_RETRY",
    "author_check_delay": "AUTHOR_CHECK_DELAY",
    "download_timeout": "DOWNLOAD_TIMEOUT",
    "download_retry_count": "DOWNLOAD_RETRY_COUNT",
    "download_retry_delay": "DOWNLOAD_RETRY_DELAY",
    "stuck_task_timeout": "STUCK_TASK_TIMEOUT",
    "subscription_known_streak": "SUBSCRIPTION_KNOWN_STREAK",
    "subscription_max_pages": "SUBSCRIPTION_MAX_PAGES",
    "subscription_safe_lookback_pages": "SUBSCRIPTION_SAFE_LOOKBACK_PAGES",
    "subscription_full_reconcile_interval": "SUBSCRIPTION_FULL_RECONCILE_INTERVAL",
}


RUNTIME_CONFIG_SCHEMA: Dict[str, Dict[str, Any]] = {
    "auto_check_enabled": {
        "type": "bool",
        "default_key": "AUTO_CHECK_ENABLED",
        "label": "自动检查订阅",
    },
    "douyin_story_enabled": {
        "type": "bool",
        "default_key": "DOUYIN_STORY_ENABLED",
        "label": "自动下载抖音日常",
    },
    "subscription_check_interval": {
        "type": "int",
        "default_key": "DEFAULT_CHECK_INTERVAL",
        "min_key": "MIN_CHECK_INTERVAL",
        "max": 7 * 24 * 3600,
        "label": "订阅检查间隔",
        "unit": "秒",
    },
    "douyin_request_delay": {
        "type": "float",
        "default_key": "REQUEST_DELAY",
        "min": 1.0,
        "max": 120.0,
        "label": "抖音接口最小请求间隔",
        "unit": "秒",
    },
    "douyin_risk_cooldown_seconds": {
        "type": "int",
        "default_key": "DOUYIN_RISK_COOLDOWN_SECONDS",
        "min": 60,
        "max": 3600,
        "label": "抖音风控冷却时长",
        "unit": "秒",
    },
    "douyin_risk_auto_retry": {
        "type": "bool",
        "default_key": "DOUYIN_RISK_AUTO_RETRY",
        "label": "风控冷却后自动恢复一次",
    },
    "author_check_delay": {
        "type": "float",
        "default_key": "AUTHOR_CHECK_DELAY",
        "min": 5.0,
        "max": 600.0,
        "label": "作者之间检查间隔",
        "unit": "秒",
    },
    "download_timeout": {
        "type": "int",
        "default_key": "DOWNLOAD_TIMEOUT",
        "min": 5,
        "max": 300,
        "label": "下载请求超时",
        "unit": "秒",
    },
    "download_retry_count": {
        "type": "int",
        "default_key": "DOWNLOAD_RETRY_COUNT",
        "min": 0,
        "max": 10,
        "label": "下载重试次数",
    },
    "download_retry_delay": {
        "type": "int",
        "default_key": "DOWNLOAD_RETRY_DELAY",
        "min": 0,
        "max": 300,
        "label": "下载重试延迟",
        "unit": "秒",
    },
    "stuck_task_timeout": {
        "type": "int",
        "default_key": "STUCK_TASK_TIMEOUT",
        "min": 300,
        "max": 24 * 3600,
        "label": "卡住任务超时",
        "unit": "秒",
    },
    "subscription_known_streak": {
        "type": "int",
        "default_key": "SUBSCRIPTION_KNOWN_STREAK",
        "min": 3,
        "max": 100,
        "label": "增量扫描连续已知作品停止数",
    },
    "subscription_max_pages": {
        "type": "int",
        "default_key": "SUBSCRIPTION_MAX_PAGES",
        "min": 1,
        "max": 500,
        "label": "增量扫描最大页数",
    },
    "subscription_safe_lookback_pages": {
        "type": "int",
        "default_key": "SUBSCRIPTION_SAFE_LOOKBACK_PAGES",
        "min": 1,
        "max": 10,
        "label": "增量扫描安全回看页数",
    },
    "subscription_full_reconcile_interval": {
        "type": "int",
        "default_key": "SUBSCRIPTION_FULL_RECONCILE_INTERVAL",
        "min": 24 * 3600,
        "max": 30 * 24 * 3600,
        "label": "作者全量对账间隔",
        "unit": "秒",
    },
}


def get_runtime_schema() -> Dict[str, Dict[str, Any]]:
    current = settings.snapshot()
    return {key: {**spec, "default": getattr(current, spec["default_key"]),
                  **({"min": getattr(current, spec["min_key"])} if "min_key" in spec else {})}
            for key, spec in RUNTIME_CONFIG_SCHEMA.items()}


def get_runtime_defaults() -> Dict[str, Any]:
    return {key: spec["default"] for key, spec in get_runtime_schema().items()}


def _serialize(value: Any, value_type: str) -> str:
    if value_type == "bool":
        return "true" if bool(value) else "false"
    return str(value)


def _coerce_value(key: str, value: Any, *, strict: bool) -> Any:
    spec = get_runtime_schema()[key]
    value_type = spec["type"]

    try:
        if value_type == "bool":
            if isinstance(value, str):
                normalized = value.strip().lower()
                if normalized in {"1", "true", "yes", "on"}:
                    coerced = True
                elif normalized in {"0", "false", "no", "off"}:
                    coerced = False
                else:
                    raise ValueError
            else:
                coerced = bool(value)
        elif value_type == "int":
            coerced = int(value)
        elif value_type == "float":
            coerced = float(value)
        else:
            coerced = value
    except (TypeError, ValueError):
        if strict:
            raise ValueError(f"{spec['label']}格式不正确")
        return spec["default"]

    min_value = spec.get("min")
    max_value = spec.get("max")
    if min_value is not None and coerced < min_value:
        if strict:
            raise ValueError(f"{spec['label']}不能小于 {min_value}{spec.get('unit', '')}")
        return spec["default"]
    if max_value is not None and coerced > max_value:
        if strict:
            raise ValueError(f"{spec['label']}不能大于 {max_value}{spec.get('unit', '')}")
        return spec["default"]

    return coerced


def normalize_runtime_config(values: Optional[Dict[str, Any]] = None, *, strict: bool = False) -> Dict[str, Any]:
    values = values or {}
    normalized = get_runtime_defaults()
    for key, value in values.items():
        if key not in RUNTIME_CONFIG_SCHEMA or value is None:
            continue
        normalized[key] = _coerce_value(key, value, strict=strict)
    return normalized


def get_cached_runtime_config() -> Dict[str, Any]:
    # 无数据库会话的调用读取网页写入的本地持久化版本；Redis 的旧快照
    # 可能被并发旧查询重新覆盖，不能反过来覆盖已经生效的网页配置。
    return get_runtime_defaults()


def _legacy_runtime_values(values: Dict[str, Any]) -> Dict[str, Any]:
    from app.core.env_config import read_env_file
    persisted = read_env_file()
    # 数据库切换或并发旧查询不能用另一份历史行覆盖网页已保存的值。
    # 空字符串同样是已保存状态，由 Settings 按默认值解释。
    return {key: value for key, value in values.items()
            if RUNTIME_CONFIG_ENV_KEYS.get(key) not in persisted}


async def get_runtime_config(db: AsyncSession) -> Dict[str, Any]:
    result = await db.execute(
        select(SystemConfig).where(SystemConfig.key.in_([CONFIG_PREFIX + key for key in RUNTIME_CONFIG_SCHEMA]))
    )
    values = {row.key.removeprefix(CONFIG_PREFIX): row.value for row in result.scalars().all()}
    config = normalize_runtime_config(_legacy_runtime_values(values))
    try:
        from app.core import redis_client

        await asyncio.to_thread(redis_client.set_runtime_config, config)
    except Exception:
        pass
    return config


def get_runtime_config_sync(db: Optional[Session] = None) -> Dict[str, Any]:
    if db is None:
        return get_cached_runtime_config()

    try:
        rows = db.execute(
            select(SystemConfig).where(SystemConfig.key.in_([CONFIG_PREFIX + key for key in RUNTIME_CONFIG_SCHEMA]))
        ).scalars().all()
        values = {row.key.removeprefix(CONFIG_PREFIX): row.value for row in rows}
        config = normalize_runtime_config(_legacy_runtime_values(values))
        try:
            from app.core import redis_client

            redis_client.set_runtime_config(config)
        except Exception:
            pass
        return config
    except Exception:
        return get_cached_runtime_config()


async def save_runtime_config(db: AsyncSession, updates: Dict[str, Any], *, commit: bool = True) -> Dict[str, Any]:
    from app.core.config_transaction import configuration_session
    async with configuration_session():
        return await _save_runtime_config(db, updates, commit=commit)


async def _save_runtime_config(db: AsyncSession, updates: Dict[str, Any], *, commit: bool) -> Dict[str, Any]:
    allowed_updates = {
        key: _coerce_value(key, value, strict=True)
        for key, value in updates.items()
        if key in RUNTIME_CONFIG_SCHEMA and value is not None
    }

    if not allowed_updates:
        current = await get_runtime_config(db)
        return current

    result = await db.execute(
        select(SystemConfig).where(SystemConfig.key.in_([CONFIG_PREFIX + key for key in allowed_updates]))
    )
    existing = {row.key.removeprefix(CONFIG_PREFIX): row for row in result.scalars().all()}

    for key, value in allowed_updates.items():
        stored_value = _serialize(value, RUNTIME_CONFIG_SCHEMA[key]["type"])
        if key in existing:
            existing[key].value = stored_value
        else:
            db.add(SystemConfig(key=CONFIG_PREFIX + key, value=stored_value))

    # 网页设置是运行配置的权威来源：数据库供当前进程立即读取，
    # .env 供 Web/Celery 重启后继续使用同一组值。
    try:
        await db.flush()
        environment_updates = {
            RUNTIME_CONFIG_ENV_KEYS[key]: _serialize(value, RUNTIME_CONFIG_SCHEMA[key]["type"])
            for key, value in allowed_updates.items()
        }
        if not commit:
            return environment_updates
        from app.core.config_transaction import commit_configuration
        await commit_configuration(db, environment_updates)
    except Exception:
        await db.rollback()
        raise

    config = await get_runtime_config(db)
    return config
