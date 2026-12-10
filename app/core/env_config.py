import os
import re
import shlex
from threading import RLock
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from pydantic import BaseModel

from app.core.diagnostics import get_runtime_errors


def _find_project_root() -> Path:
    """以 main.py 所在目录为项目根目录，不依赖启动工作目录或部署绝对路径。"""
    current_file = Path(__file__).resolve()
    for parent in current_file.parents:
        if (parent / "main.py").is_file():
            return parent
    raise RuntimeError(f"无法从 {current_file} 定位包含 main.py 的项目根目录")


# 项目整体迁移时该路径会随 main.py 自动变化。
ENV_PATH = _find_project_root() / ".env"
_LOCAL_CONFIG_GENERATION = 0
_LOCAL_CONFIG_LOCK = RLock()
_DOWNLOAD_PATH_ENV_KEYS = {
    "DOWNLOAD_ROOT", "DOWNLOAD_DIR", "X_DOWNLOAD_DIR",
    "DOUYIN_DOWNLOAD_SUBDIR", "X_DOWNLOAD_SUBDIR", "TIKTOK_DOWNLOAD_SUBDIR",
    "WEIBO_DOWNLOAD_SUBDIR", "BILIBILI_DOWNLOAD_SUBDIR", "XHS_DOWNLOAD_SUBDIR",
    "INSTAGRAM_DOWNLOAD_SUBDIR",
}
_DOWNLOAD_ENGINE_VALUES = {
    "X_DOWNLOAD_ENGINE": "gallery-dl",
    "TIKTOK_DOWNLOAD_ENGINE": "gallery-dl",
    "WEIBO_DOWNLOAD_ENGINE": "gallery-dl",
    "BILIBILI_DOWNLOAD_ENGINE": "yt-dlp",
    "XHS_DOWNLOAD_ENGINE": "xhs-api",
    "INSTAGRAM_DOWNLOAD_ENGINE": "gallery-dl",
}


class EnvField(BaseModel):
    key: str
    label: str
    group: str
    default: str = ""
    required: bool = False
    secret: bool = False
    help: str = ""


ENV_FIELDS: List[EnvField] = [
    EnvField(key="APP_NAME", label="应用名称", group="应用", default="媒体下载管理系统", help="显示与识别当前服务的名称"),
    EnvField(key="DEBUG", label="调试模式", group="应用", default="false", help="生产环境建议关闭"),
    EnvField(key="ADMIN_TOKEN", label="管理 Token", group="安全", default="", required=True, secret=True, help="所有管理 API 的 Bearer Token；修改后当前浏览器会自动更新登录态"),
    EnvField(key="CORS_ALLOWED_ORIGINS", label="允许的跨域来源", group="安全", default="", help="逗号分隔的完整来源，例如 https://admin.example.com；同源访问无需填写"),
    EnvField(key="DOWNLOAD_ROOT", label="下载根目录", group="下载目录", default="/downloads", required=True, help="所有平台下载文件的共同根目录"),
    EnvField(key="DOUYIN_DOWNLOAD_SUBDIR", label="抖音子目录", group="下载目录", default="douyin", required=True, help="根目录下的相对子目录"),
    EnvField(key="X_DOWNLOAD_SUBDIR", label="X 子目录", group="下载目录", default="X", required=True, help="根目录下的相对子目录"),
    EnvField(key="TIKTOK_DOWNLOAD_SUBDIR", label="TikTok 子目录", group="下载目录", default="TikTok", help="根目录下的相对子目录"),
    EnvField(key="WEIBO_DOWNLOAD_SUBDIR", label="微博子目录", group="下载目录", default="Weibo", help="根目录下的相对子目录"),
    EnvField(key="BILIBILI_DOWNLOAD_SUBDIR", label="B站子目录", group="下载目录", default="Bilibili", help="根目录下的相对子目录"),
    EnvField(key="XHS_DOWNLOAD_SUBDIR", label="小红书子目录", group="下载目录", default="Xiaohongshu", help="根目录下的相对子目录"),
    EnvField(key="DB_TYPE", label="数据库类型", group="数据库", default="postgresql", required=True),
    EnvField(key="DB_HOST", label="数据库主机", group="数据库", default="localhost", required=True),
    EnvField(key="DB_PORT", label="数据库端口", group="数据库", default="5432", required=True),
    EnvField(key="DB_USER", label="数据库用户", group="数据库", default="postgres", required=True),
    EnvField(key="DB_PASSWORD", label="数据库密码", group="数据库", default="", required=True, secret=True),
    EnvField(key="DB_NAME", label="数据库名称", group="数据库", default="douyin_service", required=True),
    EnvField(key="REDIS_URL", label="Redis 连接地址", group="Redis", default="redis://localhost:6379/0", required=True),
    EnvField(key="REDIS_PASSWORD", label="Redis 密码", group="Redis", default="", secret=True),
    EnvField(key="CELERY_BROKER_URL", label="Celery 消息队列地址", group="后台任务", default="redis://localhost:6379/0"),
    EnvField(key="CELERY_CONNECTION_MODE", label="队列连接模式", group="后台任务", default="inherit", help="inherit 继承当前 Redis；independent 显式使用独立队列与结果地址。切换前自动停止投递并核验旧队列"),
    EnvField(key="CELERY_RESULT_BACKEND", label="Celery 结果存储地址", group="后台任务", default="redis://localhost:6379/0"),
    EnvField(key="MAX_CONCURRENT_DOWNLOADS", label="最大同时下载数", group="下载", default="3"),
    EnvField(key="DOWNLOAD_CHUNK_SIZE", label="下载分块大小（字节）", group="下载", default="1048576"),
    EnvField(key="DOWNLOAD_TIMEOUT", label="下载超时（秒）", group="下载", default="30"),
    EnvField(key="DOWNLOAD_RETRY_COUNT", label="下载重试次数", group="下载", default="3"),
    EnvField(key="DOWNLOAD_RETRY_DELAY", label="下载重试间隔（秒）", group="下载", default="5"),
    EnvField(key="DEFAULT_CHECK_INTERVAL", label="默认订阅检查间隔（秒）", group="订阅", default="21600"),
    EnvField(key="MIN_CHECK_INTERVAL", label="最小订阅检查间隔（秒）", group="订阅", default="3600"),
    EnvField(key="AUTO_CHECK_ENABLED", label="启用自动订阅检查", group="订阅", default="true"),
    EnvField(key="DOUYIN_STORY_ENABLED", label="自动下载抖音日常", group="订阅", default="false"),
    EnvField(key="SUBSCRIPTION_KNOWN_STREAK", label="连续已知作品停止数", group="订阅", default="12", help="增量扫描连续命中这些非置顶已入库作品后停止"),
    EnvField(key="SUBSCRIPTION_MAX_PAGES", label="增量扫描最大页数", group="订阅", default="50", help="未找到安全停止边界时失败关闭，避免漏更"),
    EnvField(key="SUBSCRIPTION_SAFE_LOOKBACK_PAGES", label="增量扫描安全回看页数", group="订阅", default="2", help="即使已命中停止边界，也至少扫描这些最新页"),
    EnvField(key="SUBSCRIPTION_FULL_RECONCILE_INTERVAL", label="全量对账间隔（秒）", group="订阅", default="604800", help="每位作者定期执行一次全量作品对账，默认7天"),
    EnvField(key="REQUEST_DELAY", label="抖音接口最小请求间隔（秒）", group="抖音", default="3.0", help="所有 Worker 共享，避免多个任务在同一秒集中请求抖音"),
    EnvField(key="AUTHOR_CHECK_DELAY", label="作者检查间隔（秒）", group="抖音", default="30.0"),
    EnvField(key="DOUYIN_RISK_COOLDOWN_SECONDS", label="抖音风控冷却时长（秒）", group="抖音", default="300"),
    EnvField(key="DOUYIN_RISK_AUTO_RETRY", label="风控冷却后自动恢复一次", group="抖音", default="true"),
    EnvField(key="NOTIFY_ENABLED", label="启用通知中心", group="通知", default="false"),
    EnvField(key="NOTIFY_ON_NEW_WORKS", label="发现新作品时通知", group="通知", default="true"),
    EnvField(key="NOTIFY_ON_DOWNLOAD_FAILURE", label="下载失败时通知", group="通知", default="true"),
    EnvField(key="NOTIFY_ON_RISK", label="触发抖音风控时通知", group="通知", default="true"),
    EnvField(key="NOTIFY_ON_SUBSCRIPTION_FAILURE", label="订阅检查异常时通知", group="通知", default="true"),
    EnvField(key="NOTIFY_DEDUPE_SECONDS", label="相同通知去重时间（秒）", group="通知", default="300"),
    EnvField(key="WEBHOOK_ENABLED", label="启用 Webhook", group="通知", default="false"),
    EnvField(key="WEBHOOK_URL", label="Webhook 地址", group="通知", default=""),
    EnvField(key="WEBHOOK_SECRET", label="Webhook 签名密钥", group="通知", default="", secret=True, help="可选；使用 HMAC-SHA256 生成 X-Signature-SHA256"),
    EnvField(key="BARK_ENABLED", label="启用 Bark", group="通知", default="false"),
    EnvField(key="BARK_SERVER_URL", label="Bark 服务地址", group="通知", default="https://api.day.app"),
    EnvField(key="BARK_DEVICE_KEY", label="Bark Device Key", group="通知", default="", secret=True),
    EnvField(key="EMAIL_ENABLED", label="启用邮件", group="通知", default="false"),
    EnvField(key="SMTP_HOST", label="SMTP 主机", group="通知", default=""),
    EnvField(key="SMTP_PORT", label="SMTP 端口", group="通知", default="465"),
    EnvField(key="SMTP_USERNAME", label="SMTP 用户名", group="通知", default=""),
    EnvField(key="SMTP_PASSWORD", label="SMTP 密码", group="通知", default="", secret=True),
    EnvField(key="SMTP_FROM", label="发件地址", group="通知", default=""),
    EnvField(key="SMTP_TO", label="收件地址", group="通知", default="", help="多个地址用英文逗号分隔"),
    EnvField(key="SMTP_SECURITY", label="SMTP 安全模式", group="通知", default="ssl", help="可选 ssl、starttls 或 none"),
    EnvField(key="GOTIFY_ENABLED", label="启用 Gotify", group="通知", default="false"),
    EnvField(key="GOTIFY_SERVER_URL", label="Gotify 服务地址", group="通知", default=""),
    EnvField(key="GOTIFY_TOKEN", label="Gotify 应用 Token", group="通知", default="", secret=True),
    EnvField(key="TELEGRAM_ENABLED", label="启用 Telegram", group="通知", default="false"),
    EnvField(key="TELEGRAM_BOT_TOKEN", label="Telegram Bot Token", group="通知", default="", secret=True, help="由 BotFather 创建机器人后获得"),
    EnvField(key="TELEGRAM_CHAT_ID", label="Telegram Chat ID", group="通知", default="", help="接收通知的用户、群组或频道 ID"),
    EnvField(key="TELEGRAM_API_BASE", label="Telegram API 地址", group="通知", default="https://api.telegram.org", help="服务器无法直连时可填写自建的反向代理地址"),
    EnvField(key="WECOM_ENABLED", label="启用企业微信机器人", group="通知", default="false"),
    EnvField(key="WECOM_WEBHOOK_URL", label="企业微信机器人地址", group="通知", default="", secret=True, help="群机器人的完整 Webhook 地址，包含 key"),
    EnvField(key="DINGTALK_ENABLED", label="启用钉钉机器人", group="通知", default="false"),
    EnvField(key="DINGTALK_WEBHOOK_URL", label="钉钉机器人地址", group="通知", default="", secret=True, help="自定义机器人的完整 Webhook 地址，包含 access_token"),
    EnvField(key="DINGTALK_SECRET", label="钉钉加签密钥", group="通知", default="", secret=True, help="可选；机器人安全设置选择“加签”时填写"),
    EnvField(key="FEISHU_ENABLED", label="启用飞书机器人", group="通知", default="false"),
    EnvField(key="FEISHU_WEBHOOK_URL", label="飞书机器人地址", group="通知", default="", secret=True, help="自定义机器人的完整 Webhook 地址"),
    EnvField(key="FEISHU_SECRET", label="飞书签名密钥", group="通知", default="", secret=True, help="可选；机器人开启“签名校验”时填写"),
    EnvField(key="NOTIFY_ON_LOW_DISK", label="磁盘空间不足时通知", group="通知", default="true"),
    EnvField(key="NOTIFY_DAILY_DIGEST", label="发送每日摘要", group="通知", default="false", help="每天汇总前一天的入库、失败与订阅检查情况"),
    EnvField(key="NOTIFY_DAILY_DIGEST_HOUR", label="每日摘要发送时间（时）", group="通知", default="9", help="0–23，按服务器本地时间"),
    EnvField(key="DISK_WARN_FREE_GB", label="磁盘剩余空间预警线（GB）", group="下载目录", default="5", help="下载根目录所在磁盘的剩余空间低于该值时提示并通知；0 表示不预警"),
    EnvField(key="STUCK_TASK_TIMEOUT", label="任务卡住判定时间（秒）", group="任务", default="600"),
    EnvField(key="DOUYIN_COOKIE", label="抖音 Cookie", group="账号", default="", secret=True),
    EnvField(key="X_DOWNLOAD_ENGINE", label="X 下载引擎", group="X", default="gallery-dl"),
    EnvField(key="X_COOKIE", label="X Cookie", group="X", default="", secret=True),
    EnvField(key="X_COOKIE_FILE", label="X Cookie 文件", group="X", default=""),
    EnvField(key="X_TASK_LOG_MAX_LINES", label="X 任务日志最大行数", group="X", default="400"),
    EnvField(key="X_TASK_LOG_TTL_SECONDS", label="X 任务日志保留时间（秒）", group="X", default="604800"),
    EnvField(key="X_TASK_STATE_TTL_SECONDS", label="X 任务状态保留时间（秒）", group="X", default="86400"),
    EnvField(key="TIKTOK_DOWNLOAD_ENGINE", label="TikTok 下载引擎", group="TikTok", default="gallery-dl"),
    EnvField(key="TIKTOK_COOKIE", label="TikTok Cookie", group="TikTok", default="", secret=True),
    EnvField(key="TIKTOK_COOKIE_FILE", label="TikTok Cookie 文件", group="TikTok", default=""),
    EnvField(key="WEIBO_DOWNLOAD_ENGINE", label="微博下载引擎", group="微博", default="gallery-dl"),
    EnvField(key="WEIBO_COOKIE", label="微博 Cookie", group="微博", default="", secret=True),
    EnvField(key="WEIBO_COOKIE_FILE", label="微博 Cookie 文件", group="微博", default=""),
    EnvField(key="BILIBILI_DOWNLOAD_ENGINE", label="B站下载引擎", group="B站", default="yt-dlp"),
    EnvField(key="BILIBILI_COOKIE", label="B站 Cookie", group="B站", default="", secret=True),
    EnvField(key="BILIBILI_COOKIE_FILE", label="B站 Cookie 文件", group="B站", default=""),
    EnvField(key="XHS_DOWNLOAD_ENGINE", label="小红书下载引擎", group="小红书", default="xhs-api"),
    EnvField(key="XHS_SERVICE_ENABLED", label="启用小红书隔离服务", group="小红书", default="false", help="按需启用单条笔记服务；未启用不阻断主项目启动或部署"),
    EnvField(key="XHS_COOKIE", label="小红书 Cookie", group="小红书", default="", secret=True),
    EnvField(key="XHS_COOKIE_FILE", label="小红书 Cookie 文件", group="小红书", default=""),
]

FIELD_MAP = {field.key: field for field in ENV_FIELDS}
for _key, _label, _default, _help in (
    ("INSTAGRAM_ENABLED", "启用 Instagram 采集", "false", "先导入并检测会话，再开启下载与自动订阅"),
    ("INSTAGRAM_DOWNLOAD_SUBDIR", "Instagram 子目录", "Instagram", "根目录下的相对子目录"),
    ("INSTAGRAM_DOWNLOAD_ENGINE", "Instagram 下载引擎", "gallery-dl", "固定使用受控 gallery-dl 运行器"),
    ("INSTAGRAM_COOKIE", "Instagram Cookie", "", "通过账号页加密保存"),
    ("INSTAGRAM_REQUEST_DELAY_MIN", "请求最短间隔（秒）", "8", "所有 Instagram 请求共享节奏"),
    ("INSTAGRAM_REQUEST_DELAY_MAX", "请求最长间隔（秒）", "15", "随机间隔上限；不低于最短间隔"),
    ("INSTAGRAM_HOURLY_BUDGET", "每小时接口预算", "60", "滚动一小时，包含引擎内部重试和分页"),
    ("INSTAGRAM_DAILY_BUDGET", "每日接口预算", "500", "滚动24小时；耗尽后保存断点等待"),
    ("INSTAGRAM_CHECK_INTERVAL", "Posts/Reels 检查周期（秒）", "21600", "默认每6小时检查新增"),
    ("INSTAGRAM_STORIES_INTERVAL", "Stories 检查周期（秒）", "21600", "仅对开启 Stories 的作者生效；过期内容无法补回"),
    ("INSTAGRAM_HIGHLIGHTS_INTERVAL", "Highlights 检查周期（秒）", "86400", "仅对开启精选的作者生效"),
    ("INSTAGRAM_BATCH_ITEMS", "每片最多作品数", "50", "分片到达上限后保存断点续跑"),
    ("SUBSCRIPTION_RECORD_RETENTION_DAYS", "运行记录保留天数", "30", "自动清理过期运行记录与内部检查任务，保留媒体和文件下载任务"),
    ("INSTAGRAM_BATCH_SECONDS", "每片最多运行秒数", "600", "必须低于 Celery 软超时"),
):
    _field = EnvField(key=_key, label=_label, group="Instagram", default=_default, help=_help, secret=_key == "INSTAGRAM_COOKIE")
    ENV_FIELDS.append(_field)
    FIELD_MAP[_key] = _field


def get_env_file_signature() -> tuple[int, int, int]:
    """返回可快速比较的配置文件签名。"""
    try:
        stat = ENV_PATH.stat()
        pending = ENV_PATH.parent / '.runtime' / 'config-change.json'
        return stat.st_mtime_ns, stat.st_size, pending.stat().st_mtime_ns if pending.exists() else 0
    except OSError:
        return 0, 0, 0


def get_local_config_generation() -> int:
    with _LOCAL_CONFIG_LOCK:
        return _LOCAL_CONFIG_GENERATION


def _increment_local_config_generation() -> int:
    global _LOCAL_CONFIG_GENERATION
    with _LOCAL_CONFIG_LOCK:
        _LOCAL_CONFIG_GENERATION += 1
        return _LOCAL_CONFIG_GENERATION


def parse_cors_origins(value: Any) -> List[str]:
    """解析并规范化显式 CORS 来源；空值表示不开放跨域访问。"""
    origins: List[str] = []
    for item in str(value or "").split(","):
        origin = item.strip().rstrip("/")
        if not origin:
            continue
        if origin == "*":
            raise ValueError("允许的跨域来源不能使用通配符 *")
        try:
            parsed = urlsplit(origin)
            port = parsed.port
        except ValueError as exc:
            raise ValueError(f"跨域来源格式不正确：{origin}") from exc
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise ValueError(f"跨域来源必须是完整的 http/https 来源且不能包含路径：{origin}")
        hostname = parsed.hostname.lower()
        host = f"[{hostname}]" if ":" in hostname else hostname
        default_port = 443 if parsed.scheme.lower() == "https" else 80
        if port is not None and port != default_port:
            host = f"{host}:{port}"
        normalized = f"{parsed.scheme.lower()}://{host}"
        if normalized not in origins:
            origins.append(normalized)
    return origins


def _validate_env_value(key: str, value: str) -> None:
    if key == "CELERY_CONNECTION_MODE" and value not in {"inherit", "independent"}:
        raise ValueError("队列连接模式仅支持 inherit 或 independent")
    field = FIELD_MAP[key]
    forbidden = []
    if "\r" in value or "\n" in value:
        forbidden.append("换行")
    if "$" in value:
        forbidden.append("$")
    if "`" in value:
        forbidden.append("反引号")
    if "\\" in value:
        forbidden.append("反斜杠")
    if forbidden:
        raise ValueError(f"{field.label}包含不允许的字符：{'、'.join(forbidden)}")
    if key == "ADMIN_TOKEN" and value and not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", value):
        raise ValueError("管理 Token 只能包含英文字母、数字及 . _ ~ + / = -")
    if key == "CORS_ALLOWED_ORIGINS":
        parse_cors_origins(value)
    expected_engine = _DOWNLOAD_ENGINE_VALUES.get(key)
    if expected_engine and value.strip().lower() != expected_engine:
        raise ValueError(f"{field.label}当前仅支持 {expected_engine}")

def _build_database_url(values: Dict[str, str]) -> Tuple[str, Dict[str, int]]:
    db_type = (values.get("DB_TYPE") or "postgresql").strip().lower()
    db_host = (values.get("DB_HOST") or "").strip()
    db_port = values.get("DB_PORT") or ("3306" if db_type == "mysql" else "5432")
    db_user = (values.get("DB_USER") or "").strip()
    db_password = values.get("DB_PASSWORD") or ""
    db_name = (values.get("DB_NAME") or "").strip()
    from sqlalchemy.engine import URL

    if db_type == "mysql":
        return (
            URL.create("mysql+pymysql", username=db_user, password=db_password, host=db_host,
                       port=int(db_port), database=db_name, query={"charset": "utf8mb4"}).render_as_string(hide_password=False),
            {"connect_timeout": 3},
        )
    if db_type == "postgresql":
        return (
            URL.create("postgresql", username=db_user, password=db_password, host=db_host,
                       port=int(db_port), database=db_name).render_as_string(hide_password=False),
            {"connect_timeout": 3},
        )
    raise ValueError(f"不支持的数据库类型：{db_type}")


def _check_database(values: Dict[str, str], *, require_schema: bool = False) -> Optional[Dict[str, str]]:
    try:
        from sqlalchemy import create_engine, text

        url, connect_args = _build_database_url(values)
        engine = create_engine(url, pool_pre_ping=True, connect_args=connect_args)
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
                if require_schema:
                    from sqlalchemy import inspect
                    from app.models.database import Base
                    from app.models import models as _registered_models
                    inspector = inspect(conn)
                    for table in Base.metadata.sorted_tables:
                        if not inspector.has_table(table.name):
                            raise ValueError("目标数据库尚未包含当前应用表结构")
                        columns = {column['name'] for column in inspector.get_columns(table.name)}
                        if not set(table.columns.keys()) <= columns:
                            raise ValueError("目标数据库结构版本不匹配")
        finally:
            engine.dispose()
        return None
    except Exception as e:
        return {
            "key": "DATABASE_CONNECTION",
            "label": "数据库连接",
            "group": "数据库",
            "message": f"{type(e).__name__}: {str(e)[:300]}",
        }


def _check_redis(values: Dict[str, str]) -> Optional[Dict[str, str]]:
    redis_url = (values.get("REDIS_URL") or "").strip()
    if not redis_url:
        return None
    redis_password = (values.get("REDIS_PASSWORD") or "").strip()
    from urllib.parse import quote
    for scheme in ("redis://", "rediss://"):
        if redis_password and redis_url.startswith(scheme) and "@" not in redis_url[len(scheme):].split("/", 1)[0]:
            redis_url = f"{scheme}:{quote(redis_password, safe='')}@{redis_url[len(scheme):]}"
    try:
        import redis as redis_lib

        client = redis_lib.Redis.from_url(redis_url, socket_connect_timeout=3, socket_timeout=3)
        client.ping()
        return None
    except Exception as e:
        return {
            "key": "REDIS_CONNECTION",
            "label": "Redis 连接",
            "group": "Redis",
            "message": f"{type(e).__name__}: {str(e)[:300]}",
        }


def check_download_directory(values: Dict[str, str]) -> Optional[Dict[str, str]]:
    root_value = str(values.get("DOWNLOAD_ROOT") or "").strip()
    if not root_value:
        return None

    root = Path(root_value).expanduser()
    if not root.exists():
        message = "下载根目录不存在，请先在服务器上创建该目录"
    elif not root.is_dir():
        message = "下载根目录不是目录"
    elif not os.access(root, os.R_OK | os.W_OK | os.X_OK):
        message = "下载根目录不可访问或不可写，请检查目录权限"
    else:
        for key in (
            "DOUYIN_DOWNLOAD_SUBDIR", "X_DOWNLOAD_SUBDIR",
            "TIKTOK_DOWNLOAD_SUBDIR", "WEIBO_DOWNLOAD_SUBDIR", "BILIBILI_DOWNLOAD_SUBDIR",
            "XHS_DOWNLOAD_SUBDIR",
            "INSTAGRAM_DOWNLOAD_SUBDIR",
        ):
            value = str(values.get(key) or "").strip()
            if not value:
                continue
            subdir = Path(value)
            if subdir.is_absolute() or ".." in subdir.parts or not str(subdir).strip("./\\"):
                return {
                    "key": key,
                    "label": FIELD_MAP[key].label,
                    "group": FIELD_MAP[key].group,
                    "message": "下载子目录必须是根目录下的相对路径",
                }
        return None

    return {
        "key": "DOWNLOAD_ROOT_ACCESS",
        "label": FIELD_MAP["DOWNLOAD_ROOT"].label,
        "group": FIELD_MAP["DOWNLOAD_ROOT"].group,
        "message": f"{message}: {root}",
    }


def _with_legacy_download_layout(values: Dict[str, str]) -> Dict[str, str]:
    if not values.get("DOWNLOAD_ROOT") and values.get("DOWNLOAD_DIR"):
        legacy = Path(values["DOWNLOAD_DIR"]).expanduser()
        return {
            **values,
            "DOWNLOAD_ROOT": str(legacy.parent),
            "DOUYIN_DOWNLOAD_SUBDIR": values.get("DOUYIN_DOWNLOAD_SUBDIR") or legacy.name,
        }
    return values


def read_env_file(*, raw: bool = False) -> Dict[str, str]:
    if not raw:
        from app.core.config_transaction import pending_values
        pending = pending_values()
        if pending is not None:
            return _with_legacy_download_layout(pending)
    values: Dict[str, str] = {}
    if not ENV_PATH.exists():
        return values
    for line in ENV_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key.strip()] = _decode_env_value(value)
    return values if raw else _with_legacy_download_layout(values)


def _decode_env_value(value: str) -> str:
    """读取由 shell 安全引号包裹的值，同时兼容历史未加引号的 .env。"""
    raw = str(value or "").strip()
    if not raw or raw[0] not in {"'", '"'}:
        return raw
    try:
        parts = shlex.split(raw, comments=False, posix=True)
    except ValueError:
        return raw
    return parts[0] if len(parts) == 1 else raw


def serialize_env_value(value: Any) -> str:
    """生成可被 Bash ``source`` 安全读取且可无损还原的单行值。"""
    return shlex.quote("" if value is None else str(value))


def get_env_values(mask_secret: bool = True) -> Dict[str, Any]:
    raw = read_env_file()
    values: Dict[str, Any] = {}
    for field in ENV_FIELDS:
        value = raw.get(field.key, field.default)
        values[field.key] = {
            "value": "********" if mask_secret and field.secret and value else value,
            "configured": bool(str(value).strip()),
            "secret": field.secret,
        }
    return values


def validate_env(values: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    values = values if values is not None else read_env_file()
    missing = []
    for field in ENV_FIELDS:
        if field.required and not str(values.get(field.key, "")).strip():
            missing.append({"key": field.key, "label": field.label, "group": field.group})

    errors = []
    if not missing:
        download_error = check_download_directory(values)
        if download_error:
            errors.append(download_error)
        db_error = _check_database(values)
        if db_error:
            errors.append(db_error)
        redis_error = _check_redis(values)
        if redis_error:
            errors.append(redis_error)

    existing_error_keys = {item.get("key") for item in errors}
    errors.extend(item for item in get_runtime_errors() if item.get("key") not in existing_error_keys)

    return {
        "ready": not missing and not errors,
        "env_exists": ENV_PATH.exists(),
        "missing": missing,
        "errors": errors,
        "fields": [field.model_dump() for field in ENV_FIELDS],
        "values": get_env_values(mask_secret=True),
    }


def write_env_updates(updates: Dict[str, Any], *, coordinated: bool = False) -> Dict[str, str]:
    if not coordinated:
        from app.core.config_transaction import configuration_lock, journal_path
        with configuration_lock():
            if journal_path().exists():
                raise RuntimeError("配置变更尚未恢复，暂不允许继续写入")
            result = write_env_updates(updates, coordinated=True)
            notify_config_changed()
            return result
    current = read_env_file(raw=True)
    if "DOWNLOAD_ROOT" in updates and not current.get("DOWNLOAD_ROOT") and current.get("DOWNLOAD_DIR"):
        # 显式根目录生效后不再读取旧完整路径，同时持久化原先从它推导的子目录。
        legacy_subdir = _with_legacy_download_layout(current)["DOUYIN_DOWNLOAD_SUBDIR"]
        updates = {"DOUYIN_DOWNLOAD_SUBDIR": legacy_subdir, **updates}
    version_client = None
    try:
        from app.core import redis_client as redis_runtime

        version_client = redis_runtime.capture_config_version_client()
    except Exception:
        pass
    clean_updates = {}
    for key, value in updates.items():
        if key not in FIELD_MAP:
            continue
        if value == "********" and FIELD_MAP[key].secret and current.get(key):
            continue
        raw_value = "" if value is None else str(value)
        _validate_env_value(key, raw_value)
        clean_value = raw_value.strip()
        clean_updates[key] = clean_value

    lines = ENV_PATH.read_text(encoding="utf-8", errors="replace").splitlines() if ENV_PATH.exists() else []
    seen = set()
    new_lines = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in clean_updates:
                new_lines.append(f"{key}={serialize_env_value(clean_updates[key])}")
                seen.add(key)
                continue
            if key in _DOWNLOAD_PATH_ENV_KEYS:
                # 同步修复历史版本遗留的 DOWNLOAD_DIR/X_DOWNLOAD_DIR。虽然新配置
                # 已改用根目录 + 子目录，它们仍会在 ``source .env`` 时被 Bash 解析。
                _, existing_value = stripped.split("=", 1)
                new_lines.append(f"{key}={serialize_env_value(_decode_env_value(existing_value))}")
                continue
        new_lines.append(line)

    if not new_lines:
        new_lines.append("# 媒体下载管理系统环境配置")
    for field in ENV_FIELDS:
        if field.key in clean_updates and field.key not in seen:
            new_lines.append(f"{field.key}={serialize_env_value(clean_updates[field.key])}")

    content = "\n".join(new_lines).rstrip() + "\n"
    ENV_PATH.parent.mkdir(parents=True, exist_ok=True)
    existing_mode = ENV_PATH.stat().st_mode if ENV_PATH.exists() else None
    temp_path = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=ENV_PATH.parent,
            prefix=".env.",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            temp_file.write(content)
            temp_file.flush()
            os.fsync(temp_file.fileno())
            temp_path = Path(temp_file.name)
        if existing_mode is not None:
            os.chmod(temp_path, existing_mode)
        os.replace(temp_path, ENV_PATH)
    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink()

    persisted = read_env_file(raw=True)
    mismatched = {
        key: value
        for key, value in clean_updates.items()
        if persisted.get(key) != value
    }
    if mismatched:
        raise OSError(f".env 写入校验失败: {', '.join(sorted(mismatched))}")

    return {key: persisted[key] for key in clean_updates}


def notify_config_changed() -> None:
    _increment_local_config_generation()
    try:
        from app.core import redis_client as redis_runtime

        redis_runtime.bump_config_version()
    except Exception:
        # .env 是权威来源；Redis 版本只负责跨进程加速失效，失败不能回滚
        # 已经完成且校验通过的持久化写入。
        pass
    try:
        from app.core.config import settings

        settings.invalidate()
        settings.snapshot()
    except Exception:
        # 配置降级错误会由 WebSettings 自身登记；持久化结果仍然有效。
        pass
