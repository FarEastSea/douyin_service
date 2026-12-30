"""
抖音下载核心服务

为什么这样设计：
1. 基于原有 douyin 类改造，保留核心下载逻辑
2. 增加 HTTP Range 断点续传支持
3. 增加进度回调机制，实时更新到 Redis
4. 增加暂停信号检测，支持任务暂停/恢复
5. 使用临时文件下载，完成后再重命名，避免下载失败留下损坏文件
6. 增强错误处理和日志记录
"""

import requests
import http.cookiejar
import json
import re
import os
import time
import logging
from app.core.traffic_control import CoordinationUnavailable, assert_download_coordination
from pathlib import Path
from typing import Optional, Callable, List, Dict, Any
from datetime import datetime
from urllib.parse import quote, unquote, urlsplit
from uuid import uuid4

from app.core.config import settings
from app.services.douyin_author_status import explicit_author_status
from app.services.douyin_identity import verified_author_uid
from app.core import redis_client
from app.core.network_security import (
    get_douyin_response,
    open_media_download_response,
    validate_douyin_url,
)
from app.core.runtime_config import get_cached_runtime_config
from app.core.traffic_control import wait_for_douyin_request_slot
from app.core.request_budget import remaining_timeout, DouyinScanDeadlineExceeded
from app.services.download_paths import build_download_attempt_path
from app.services.douyin_errors import (
    DouyinCooldownError,
    DouyinRequestError,
    classify_douyin_error,
    parse_douyin_json_response,
)
from app.services.douyin_signature import (
    add_douyin_api_signature,
    add_douyin_ms_token,
    build_douyin_user_post_url,
    douyin_browser_name,
    douyin_signature_diagnostics,
)
from app.services.douyin_mstoken import (
    DouyinMsTokenError,
    build_ms_token_scope,
    get_douyin_ms_token,
    invalidate_ms_token,
)

# 配置日志
logger = logging.getLogger(__name__)
if not logger.handlers:
    logger.setLevel(logging.INFO)
    # 确保logs目录存在
    if not os.path.exists('logs'):
        os.makedirs('logs')
    file_handler = logging.FileHandler('logs/downloader.log', encoding='utf-8')
    console_handler = logging.StreamHandler()
    formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
    file_handler.setFormatter(formatter)
    console_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    logger.addHandler(console_handler)


def _extract_play_urls(video_payload: Any) -> List[str]:
    if not isinstance(video_payload, dict):
        return []

    play_addr = video_payload.get('play_addr') or {}
    if not isinstance(play_addr, dict):
        return []

    url_list = play_addr.get('url_list')
    if not isinstance(url_list, list):
        return []

    return [url.strip() for url in url_list if isinstance(url, str) and url.strip()]


def _extract_image_entries(images_payload: Any) -> List[Dict[str, Any]]:
    if not isinstance(images_payload, list):
        return []

    normalized_entries: List[Dict[str, Any]] = []
    for image in images_payload:
        if not isinstance(image, dict):
            continue

        url_list = image.get('url_list')
        if not isinstance(url_list, list):
            continue

        normalized_url_list = [url.strip() for url in url_list if isinstance(url, str) and url.strip()]
        if not normalized_url_list:
            continue

        normalized_image = dict(image)
        normalized_image['url_list'] = normalized_url_list
        normalized_entries.append(normalized_image)

    return normalized_entries


def _extract_live_photo_url(image_payload: Any) -> Optional[str]:
    """提取单张图片关联的实况视频地址。"""
    if not isinstance(image_payload, dict):
        return None

    video_payload = image_payload.get('video')
    play_urls = _extract_play_urls(video_payload)
    if play_urls:
        return play_urls[-1]

    if not isinstance(video_payload, dict):
        return None
    play_addr = video_payload.get('play_addr')
    if not isinstance(play_addr, dict):
        return None

    uri = _normalize_optional_text(play_addr.get('uri'))
    if not uri:
        return None
    return f"https://aweme.snssdk.com/aweme/v1/play/?video_id={quote(uri, safe='')}&ratio=1080p&line=0"


def _normalize_optional_text(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None

    normalized_value = value.strip()
    return normalized_value or None


def _extract_primary_url(media_payload: Any) -> Optional[str]:
    if isinstance(media_payload, dict):
        url_list = media_payload.get('url_list')
        if not isinstance(url_list, list):
            return None

        return next(
            (url.strip() for url in url_list if isinstance(url, str) and url.strip()),
            None,
        )

    if isinstance(media_payload, list):
        for item in media_payload:
            url = _extract_primary_url(item)
            if url:
                return url

    return None


def _avatar_resolution_score(url: Optional[str], declared_size: int = 0) -> int:
    """Best-effort score without downloading the image just to inspect its pixels."""
    if not url:
        return 0
    dimensions = re.findall(r"(?<!\d)(\d{2,4})[xX_](\d{2,4})(?!\d)", url)
    encoded_score = max((int(width) * int(height) for width, height in dimensions), default=0)
    return max(encoded_score, declared_size * declared_size)


def _extract_best_avatar_url(author: Dict[str, Any]) -> Optional[str]:
    """Prefer Douyin's largest declared avatar variant and its best URL candidate."""
    variants = (
        ('avatar_720x720', 720),
        ('avatar_larger', 600),
        ('avatar_300x300', 300),
        ('avatar_medium', 240),
        ('avatar_168x168', 168),
        ('avatar_thumb', 100),
    )
    candidates = []
    for field_name, declared_size in variants:
        payload = author.get(field_name)
        urls = payload.get('url_list') if isinstance(payload, dict) else None
        if not isinstance(urls, list):
            continue
        for url in urls:
            normalized = _normalize_optional_text(url)
            if normalized:
                candidates.append((_avatar_resolution_score(normalized, declared_size), normalized))
    return max(candidates, key=lambda item: item[0])[1] if candidates else None


def prefer_avatar_url(current_url: Optional[str], candidate_url: Optional[str]) -> Optional[str]:
    """Prefer fresh CDN signatures for the same asset and resolution."""
    current = _normalize_optional_text(current_url)
    candidate = _normalize_optional_text(candidate_url)
    if not candidate:
        return current
    if not current or current == candidate:
        return candidate or current

    current_parts = urlsplit(current)
    candidate_parts = urlsplit(candidate)
    same_asset = current_parts.path == candidate_parts.path
    if same_asset and _avatar_resolution_score(candidate) < _avatar_resolution_score(current):
        return current
    return candidate


def author_profile_has_identity(profile: Dict[str, Any]) -> bool:
    return bool(
        _normalize_optional_text(profile.get('nickname'))
        or _normalize_optional_text(profile.get('avatar_url'))
    )


def payload_image_urls(work_payload: Dict[str, Any]) -> List[str]:
    image_urls = work_payload.get('image_urls')
    if isinstance(image_urls, list):
        return [url.strip() for url in image_urls if isinstance(url, str) and url.strip()]

    images = work_payload.get('images')
    if not isinstance(images, list):
        return []

    normalized_urls: List[str] = []
    for image in images:
        if not isinstance(image, dict):
            continue

        url_list = image.get('url_list')
        if not isinstance(url_list, list):
            continue

        best_url = next(
            (url.strip() for url in reversed(url_list) if isinstance(url, str) and url.strip()),
            None,
        )
        if best_url:
            normalized_urls.append(best_url)

    return normalized_urls


def payload_live_photo_urls(work_payload: Dict[str, Any]) -> List[Optional[str]]:
    """
    返回与 image_urls 等长、按索引对齐的实况视频地址。

    普通图片对应 None；这样混合图集不会因过滤空值而导致图片与实况片段错位。
    """
    live_photo_urls = work_payload.get('live_photo_urls')
    if isinstance(live_photo_urls, list):
        return [_normalize_optional_text(url) for url in live_photo_urls]

    images = work_payload.get('images')
    if not isinstance(images, list):
        return []

    return [
        _extract_live_photo_url(image) if isinstance(image, dict) else None
        for image in images
    ]


def latest_video_url(work_payload: Dict[str, Any]) -> Optional[str]:
    video_urls = work_payload.get('video')
    if not isinstance(video_urls, list):
        return None

    return next(
        (url.strip() for url in reversed(video_urls) if isinstance(url, str) and url.strip()),
        None,
    )


def is_video_work_payload(work_payload: Dict[str, Any]) -> bool:
    work_type = work_payload.get('work_type')
    if work_type in {'video', 'images'}:
        return work_type == 'video'

    return bool(latest_video_url(work_payload)) and not payload_image_urls(work_payload)


def _classify_author_account_status(detail_text: str, status_code: Optional[int] = None) -> tuple[str, str]:
    text = detail_text or ""
    lower_text = text.lower()

    if status_code == 404 or any(token in text for token in ("注销", "已注销", "不存在", "未找到", "用户不存在", "账号不存在", "已删除")) or "not found" in lower_text:
        return "deleted", "已销号"

    # 禁言：账号仍在但被禁言，单独给出更准确的标签
    if "禁言" in text:
        return "banned", "已禁言"

    if any(token in text for token in ("封禁", "封号", "封停", "禁用", "处罚", "违规", "冻结")) or "banned" in lower_text:
        return "banned", "已封号"

    if any(token in text for token in ("私密", "不可见", "无法查看", "不可访问", "受限", "无权限")) or any(token in lower_text for token in ("private", "restricted")):
        return "restricted", "不可访问"

    return "unavailable", "状态异常"


class DouyinDownloader:
    """抖音下载器 - 支持断点续传和进度追踪"""

    @staticmethod
    def _extract_author_identity(author_payload: Any, fallback_sec_uid: str = '') -> Dict[str, Optional[str]]:
        author = author_payload if isinstance(author_payload, dict) else {}
        sec_uid = _normalize_optional_text(author.get('sec_uid')) or fallback_sec_uid

        return {
            'nickname': _normalize_optional_text(author.get('nickname')),
            'avatar_url': _extract_best_avatar_url(author),
            'sec_uid': sec_uid,
            'douyin_uid': verified_author_uid(author, fallback_sec_uid or sec_uid),
            'profile_url': DouyinDownloader.build_author_profile_url(sec_uid),
        }

    @staticmethod
    def build_author_profile_url(sec_uid: Optional[str]) -> Optional[str]:
        if not sec_uid:
            return None

        normalized_sec_uid = unquote(sec_uid.strip())
        if not normalized_sec_uid:
            return None

        return f"https://www.douyin.com/user/{quote(normalized_sec_uid, safe='')}"
    
    def __init__(self, cookie: str, filepath: str = None, runtime_config: dict = None,
                 request_context: Any = None):
        """
        初始化下载器
        
        Args:
            cookie: 抖音 Cookie
            filepath: 下载保存路径，默认使用配置中的路径
        """
        context_user_agent = getattr(request_context, "user_agent", None)
        self.account_profile_id = getattr(request_context, "profile_id", None)
        self.account_context_version = getattr(request_context, "context_version", None)
        self.headers = {
            'accept': 'application/json, text/plain, */*',
            'accept-language': 'zh-CN,zh;q=0.9,en;q=0.8',
            'cookie': cookie,
            'referer': 'https://www.douyin.com/',
            'sec-ch-ua': '"Not)A;Brand";v="99", "Microsoft Edge";v="127", "Chromium";v="127"',
            'sec-ch-ua-mobile': '?0',
            'sec-ch-ua-platform': '"Windows"',
            'sec-fetch-dest': 'empty',
            'sec-fetch-mode': 'cors',
            'sec-fetch-site': 'same-origin',
            'user-agent': context_user_agent or 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36'
        }
        self.douyin_browser_name = douyin_browser_name(self.headers['user-agent'])
        self.runtime_config = runtime_config or get_cached_runtime_config()
        self.download_timeout = int(self.runtime_config.get("download_timeout", settings.DOWNLOAD_TIMEOUT))
        self.download_retry_count = int(self.runtime_config.get("download_retry_count", settings.DOWNLOAD_RETRY_COUNT))
        self.request_delay = float(self.runtime_config.get("douyin_request_delay", settings.REQUEST_DELAY))
        self.risk_cooldown_seconds = int(self.runtime_config.get(
            "douyin_risk_cooldown_seconds", settings.DOUYIN_RISK_COOLDOWN_SECONDS
        ))
        self.filepath = filepath or settings.DOWNLOAD_DIR
        self.session = requests.Session()
        # 禁用环境认证（如 ~/.netrc / 环境代理凭证）及持久化 Set-Cookie。
        self.session.trust_env = False
        self.session.cookies.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
        if context_user_agent:
            for header_name in ('sec-ch-ua', 'sec-ch-ua-mobile', 'sec-ch-ua-platform'):
                self.headers.pop(header_name, None)
        api_default_headers = {
            key: value for key, value in self.headers.items()
            if key.lower() not in ('cookie', 'authorization', 'proxy-authorization')
        }
        self.session.headers.update(api_default_headers)
        # 分享链接跳转和媒体探测/下载使用完全隔离的无凭证专用会话（禁用环境认证）。
        self.media_session = requests.Session()
        self.media_session.trust_env = False
        self.media_session.cookies.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
        self.media_headers = {
            key: value for key, value in api_default_headers.items()
            if key.lower() in ('accept', 'accept-language', 'referer', 'user-agent')
        }
        self.media_session.headers.update(self.media_headers)
        proxy_url = getattr(request_context, "proxy_url", None)
        if proxy_url:
            self.session.proxies.update({'http': proxy_url, 'https': proxy_url})
            self.media_session.proxies.update({'http': proxy_url, 'https': proxy_url})
        self.ms_token_scope = build_ms_token_scope(
            self.account_context_version or cookie,
            self.headers['user-agent'],
            proxy_url or "direct",
        )
        self.ms_token_state = "not_requested"
        self.deadline = None
        # 设置重试
        adapter = requests.adapters.HTTPAdapter(
            max_retries=self.download_retry_count
        )
        media_adapter = requests.adapters.HTTPAdapter(
            max_retries=self.download_retry_count
        )
        self.session.mount('http://', adapter)
        self.session.mount('https://', adapter)
        self.media_session.mount('http://', media_adapter)
        self.media_session.mount('https://', media_adapter)

    def close(self) -> None:
        self.session.close()
        self.media_session.close()

    def probe_media_status(self, url: str, *, timeout: int = 10) -> int:
        response, _ = open_media_download_response(
            self.media_session,
            "HEAD",
            url,
            headers=self.media_headers,
            timeout=timeout,
            stream=False,
        )
        try:
            return int(response.status_code)
        finally:
            response.close()

    def _check_risk_gate(self) -> None:
        """发请求前核对活跃账号版本、隔离状态与同版本冷却，避免旧/已隔离会话继续发请求。"""
        if self.account_profile_id and self.account_context_version:
            from app.services.douyin_account import account_context_state_sync
            try:
                ctx_state = account_context_state_sync(
                    self.account_profile_id, self.account_context_version
                )
            except Exception as check_exc:
                # 无法核验账号归属时失败关闭，防止旧会话或已隔离账号继续请求。
                raise DouyinRequestError(
                    "upstream_error", detail="account context verification unavailable"
                ) from check_exc
            if ctx_state in {"stale", "missing"}:
                raise DouyinRequestError("session_changed", detail="account context superseded")
            if ctx_state == "isolated":
                raise DouyinRequestError("account_isolated", detail="account context isolated")
        try:
            state = redis_client.get_douyin_risk_state(
                context_version=self.account_context_version,
                require_version=bool(self.account_profile_id),
            )
        except Exception:
            return
        if state.get("active"):
            raise DouyinCooldownError(
                retry_after=int(state.get("retry_after") or 1),
                reason=state.get("error_type") or "argus_blocked",
            )

    def _record_risk_error(self, exc: DouyinRequestError) -> None:
        if exc.code in {"signature_missing", "signature_generation_failed", "session_changed"}:
            return
        cooldown_codes = {"browser_identity_missing", "argus_blocked", "rate_limited"}
        cooldown_seconds = self.risk_cooldown_seconds
        if self.account_profile_id:
            try:
                from app.services.douyin_account import record_request_result_status
                outcome = record_request_result_status(
                    self.account_profile_id,
                    self.account_context_version,
                    exc.code,
                    cooldown_seconds=cooldown_seconds if exc.code in cooldown_codes else None,
                    cooldown_reason=exc.detail or exc.user_message,
                )
            except Exception as account_exc:
                logger.warning("更新抖音账号健康状态失败: %s", account_exc)
                # 无法确认版本归属时不放行原风控错误进入延期/冷却逻辑。
                raise DouyinRequestError(
                    "upstream_error", detail="account state update unavailable"
                ) from account_exc
            status = outcome.get("status")
            if status in {"stale", "missing"}:
                # 明确传播 session_changed，防止旧 429 以 retry_after=0 落入任务延期/重投逻辑。
                raise DouyinRequestError("session_changed", detail="account context superseded") from exc
            if status == "isolated":
                raise DouyinRequestError("account_isolated", detail="account context isolated") from exc
            if outcome.get("cooldown_written") and exc.code in cooldown_codes:
                exc.retry_after = cooldown_seconds
            return
        if exc.code not in cooldown_codes:
            return
        try:
            redis_client.set_douyin_risk_state(
                exc.code,
                exc.detail or exc.user_message,
                cooldown_seconds,
                context_version=self.account_context_version,
            )
            exc.retry_after = cooldown_seconds
        except Exception as redis_exc:
            logger.warning("写入抖音风控冷却状态失败: %s", redis_exc)

    def _record_account_result(self, error_code: Optional[str] = None) -> bool:
        if not self.account_profile_id:
            return False
        try:
            from app.services.douyin_account import record_request_result_status
            outcome = record_request_result_status(
                self.account_profile_id,
                self.account_context_version,
                error_code,
            )
        except Exception as account_exc:
            logger.warning("更新抖音账号健康状态失败: %s", account_exc)
            if error_code is None:
                raise DouyinRequestError(
                    "upstream_error", detail="account verification unavailable"
                ) from account_exc
            return False
        status = outcome.get("status")
        if error_code is None:
            if status in {"stale", "missing"}:
                raise DouyinRequestError("session_changed", detail="stale success response discarded")
            if status == "isolated" or outcome.get("isolated"):
                raise DouyinRequestError("account_isolated", detail="account context isolated")
        return bool(outcome.get("isolated"))

    def _signature_diagnostics(self) -> Dict[str, Any]:
        return douyin_signature_diagnostics(
            self.headers.get("cookie", ""),
            self.headers.get("user-agent", ""),
            ms_token_state=self.ms_token_state,
        )

    def _get_ms_token(self, *, force_refresh: bool) -> str:
        try:
            token = get_douyin_ms_token(
                scope=self.ms_token_scope,
                user_agent=self.headers.get("user-agent", ""),
                cookie=self.headers.get("cookie", ""),
                proxies=dict(self.session.proxies),
                timeout=remaining_timeout(self.deadline, min(float(self.download_timeout), 15.0)),
                force_refresh=force_refresh,
            )
        except DouyinMsTokenError as exc:
            self.ms_token_state = "generation_failed"
            raise DouyinRequestError(
                "signature_generation_failed",
                detail=f"msToken 自动获取失败: {exc}",
                status_code=exc.status_code,
                diagnostics={
                    "stage": "ms_token",
                    "request_context": self._signature_diagnostics(),
                },
            ) from exc
        self.ms_token_state = token.source
        if not token.source.startswith("cache_"):
            logger.info(
                "抖音 msToken 已自动获取: source=%s context=%s",
                token.source, self.ms_token_scope[:12],
            )
        return token.value

    def _parse_json_response(self, response, *, expected_keys=()) -> Dict[str, Any]:
        try:
            data = parse_douyin_json_response(response, expected_keys=expected_keys)
            self._record_account_result()
            return data
        except DouyinRequestError as exc:
            self._record_risk_error(exc)
            endpoint_path = urlsplit(str(getattr(response, "url", "") or "")).path
            exc.diagnostics.update({
                "request_id": exc.diagnostics.get("request_id") or uuid4().hex[:12],
                "endpoint": endpoint_path or "unknown",
                "http_status": exc.status_code,
                "request_context": self._signature_diagnostics(),
            })
            logger.warning(
                "抖音接口请求被分类为 %s: request_id=%s endpoint=%s HTTP=%s detail=%s",
                exc.code, exc.diagnostics["request_id"], endpoint_path or "unknown",
                exc.status_code, exc.detail[:300],
            )
            raise

    def _check_anonymous_response_error(self, response) -> None:
        """匿名分享页仅分类异常供调用方处理，不更新认证账号健康状态或全局账号冷却。"""
        status_code = getattr(response, "status_code", None)
        error = classify_douyin_error(
            status_code=status_code,
            body=getattr(response, "text", ""),
        )
        if error and (error.code == "argus_blocked" or (status_code or 0) >= 400):
            raise error

    def _check_response_error(self, response) -> None:
        status_code = getattr(response, "status_code", None)
        error = classify_douyin_error(
            status_code=status_code,
            body=getattr(response, "text", ""),
        )
        # 分享页本身可能包含安全组件相关脚本文字；HTTP 成功时只接受精确
        # Argus 判定，其他分类必须由真实错误状态码触发。
        if error and (error.code == "argus_blocked" or (status_code or 0) >= 400):
            self._record_risk_error(error)
            raise error
        self._record_account_result()

    def _get_douyin_response(self, url: str, *, authenticated: bool = False):
        """统一执行抖音请求；只有业务调用明确声明 authenticated=True 才附加账号 Cookie。"""
        original_url = url
        parsed_origin = urlsplit(original_url)
        is_business_api = bool(authenticated)
        if is_business_api and (
            parsed_origin.scheme.lower() != "https"
            or (parsed_origin.hostname or "").lower() != "www.douyin.com"
            or parsed_origin.port not in {None, 443}
            or not parsed_origin.path.startswith("/aweme/")
        ):
            raise ValueError("认证请求仅允许访问 https://www.douyin.com/aweme/ 接口")
        max_attempts = 2 if is_business_api else 1
        request_id = uuid4().hex[:12]
        force_ms_token_refresh = False

        for attempt in range(1, max_attempts + 1):
            self._check_risk_gate()
            # a_bogus 包含生成时间。每次尝试都必须先完成全局限速排队，再从
            # 未签名 URL 重新补身份参数和生成签名，不能复用上一次的时间敏感签名。
            wait_for_douyin_request_slot(self.request_delay, deadline=self.deadline)
            if self.deadline is not None:
                for adapter in self.session.adapters.values():
                    adapter.max_retries = requests.packages.urllib3.util.Retry(total=0)
            self._check_risk_gate()
            request_url = original_url
            signature_headers = {}
            if is_business_api:
                try:
                    request_url = add_douyin_ms_token(
                        request_url,
                        self._get_ms_token(force_refresh=force_ms_token_refresh),
                    )
                    force_ms_token_refresh = False
                except (DouyinRequestError, DouyinScanDeadlineExceeded):
                    raise
                except Exception as token_error:
                    self.ms_token_state = "generation_failed"
                    raise DouyinRequestError(
                        "signature_generation_failed",
                        detail=f"msToken 请求参数生成失败: {token_error}",
                        diagnostics={
                            "stage": "ms_token",
                            "request_context": self._signature_diagnostics(),
                        },
                    ) from token_error
                # 仅对明确授权的业务 API 执行账号签名链；匿名分享/网页跳转严禁写入账号身份参数。
                try:
                    request_url, signature_headers = add_douyin_api_signature(
                        request_url,
                        self.headers.get("user-agent", ""),
                        self.headers.get("cookie", ""),
                    )
                except Exception as signature_error:
                    error = DouyinRequestError(
                        "signature_generation_failed", detail=str(signature_error)
                    )
                    raise error from signature_error
            try:
                if is_business_api:
                    request_headers = dict(signature_headers or {})
                    if self.headers.get("cookie"):
                        request_headers["cookie"] = self.headers["cookie"]
                    response, final_url = get_douyin_response(
                        self.session,
                        request_url,
                        timeout=remaining_timeout(self.deadline, self.download_timeout),
                        headers=request_headers,
                        deadline=self.deadline,
                        require_https=True,
                        reject_cross_origin_redirects=True,
                        allowed_auth_path_prefix="/aweme/",
                    )
                else:
                    # 非业务 API（分享跳转、网页重定向）不附带账号 Cookie，使用无凭证会话。
                    response, final_url = get_douyin_response(
                        self.media_session,
                        request_url,
                        timeout=remaining_timeout(self.deadline, self.download_timeout),
                        headers=None,
                        deadline=self.deadline,
                        require_https=False,
                    )
            except DouyinRequestError:
                raise
            except requests.RequestException as exc:
                if is_business_api:
                    self._record_account_result("network_error")
                raise DouyinRequestError("network_error", detail=str(exc)) from exc

            response_error = classify_douyin_error(
                status_code=getattr(response, "status_code", None),
                body=getattr(response, "text", ""),
            )
            if (
                is_business_api
                and response_error
                and response_error.code == "signature_missing"
            ):
                endpoint_path = urlsplit(final_url).path
                attempted_ms_token_state = self.ms_token_state
                self.ms_token_state = f"rejected_{attempted_ms_token_state}"
                response_error.diagnostics.update({
                    "request_id": request_id,
                    "endpoint": endpoint_path or "unknown",
                    "http_status": response_error.status_code,
                    "attempts": attempt,
                    "max_attempts": max_attempts,
                    "request_context": self._signature_diagnostics(),
                })
                invalidate_ms_token(
                    self.ms_token_scope,
                    reject_account_cookie=attempted_ms_token_state == "account_cookie",
                )
                force_ms_token_refresh = attempt == 1
                if attempt >= max_attempts:
                    logger.warning(
                        "抖音请求签名在全部重试后仍被拒绝: request_id=%s endpoint=%s HTTP=%s attempts=%s",
                        request_id, endpoint_path or "unknown", response_error.status_code, attempt,
                    )
                    response.close()
                    raise response_error
                logger.warning(
                    "抖音拒绝本次请求签名，正在刷新 msToken 并重新生成完整签名链: "
                    "request_id=%s endpoint=%s attempt=%s/%s",
                    request_id, endpoint_path or "unknown", attempt, max_attempts,
                )
                response.close()
                continue
            return response, final_url

        raise RuntimeError("抖音请求重试流程异常结束")

    def normalize_work_item(self, item: Dict[str, Any], fallback_sec_uid: str = '') -> Dict[str, Any]:
        """将上游作品数据转换成项目内部结构。仅供采集适配器调用。"""
        author = item.get('author') or {}
        if not isinstance(author, dict):
            author = {}

        author_identity = self._extract_author_identity(author, fallback_sec_uid)

        raw_images = item.get('images')
        image_entries = _extract_image_entries(raw_images)
        image_urls = payload_image_urls({'images': image_entries})
        live_photo_urls = payload_live_photo_urls({'images': image_entries})
        video_urls = _extract_play_urls(item.get('video'))
        video_payload = item.get('video') if isinstance(item.get('video'), dict) else {}
        first_image = image_entries[0] if image_entries else {}
        music = item.get('music') if isinstance(item.get('music'), dict) else {}
        statistics = item.get('statistics') if isinstance(item.get('statistics'), dict) else {}

        def safe_non_negative_int(value: Any) -> Optional[int]:
            try:
                parsed = int(value)
            except (TypeError, ValueError):
                return None
            return parsed if parsed >= 0 else None

        cover_url = (
            _extract_primary_url(video_payload.get('cover'))
            or _extract_primary_url(video_payload.get('origin_cover'))
            or _extract_primary_url(first_image)
        )
        text_extra = item.get('text_extra') if isinstance(item.get('text_extra'), list) else []
        hashtags = list(dict.fromkeys(
            str(extra.get('hashtag_name') or '').strip().lstrip('#')
            for extra in text_extra if isinstance(extra, dict)
            if str(extra.get('hashtag_name') or '').strip().lstrip('#')
        ))

        try:
            create_time = int(item.get('create_time') or 0)
        except (TypeError, ValueError):
            create_time = 0

        return {
            'aweme_id': item['aweme_id'],
            'desc': item.get('desc', ''),
            'images': image_entries,
            'image_urls': image_urls,
            'live_photo_urls': live_photo_urls,
            'video': video_urls,
            'work_type': 'images' if raw_images is not None else 'video',
            'author_name': author_identity.get('nickname') or '未知作者',
            'author_sec_uid': author_identity.get('sec_uid') or fallback_sec_uid,
            # 置顶标记与发布时间：用于订阅增量检测，避免置顶作品卡死游标
            'is_top': 1 if item.get('is_top') else 0,
            'create_time': create_time,
            'cover_url': cover_url,
            'duration_ms': safe_non_negative_int(video_payload.get('duration')),
            'width': safe_non_negative_int(video_payload.get('width') or first_image.get('width')),
            'height': safe_non_negative_int(video_payload.get('height') or first_image.get('height')),
            'music_title': _normalize_optional_text(music.get('title')),
            'music_author': _normalize_optional_text(music.get('author')),
            'music_url': _extract_primary_url(music.get('play_url')),
            'hashtags': hashtags,
            'metadata_schema_version': 1,
            'raw_data_version': 1,
            'statistics': {
                'digg_count': safe_non_negative_int(statistics.get('digg_count')),
                'comment_count': safe_non_negative_int(statistics.get('comment_count')),
                'collect_count': safe_non_negative_int(statistics.get('collect_count')),
                'share_count': safe_non_negative_int(statistics.get('share_count')),
                'play_count': safe_non_negative_int(statistics.get('play_count')),
            },
        }
    
    def detect_url_type(self, url: str) -> dict:
        """
        检测链接类型：作者主页 or 单个作品
        
        Returns:
            {"type": "author"|"work", "redirect_url": str}
        """
        url_match = re.search(r'(https?://[^\s]+)', url)
        if not url_match:
            raise ValueError("无效的分享链接")

        raw_url = url_match.group(1).strip()
        res, redirect_url = self._get_douyin_response(raw_url)
        self._check_anonymous_response_error(res)

        if re.search(r'/video/(\d+)', redirect_url) or re.search(r'/note/(\d+)', redirect_url):
            return {"type": "work", "redirect_url": redirect_url}
        elif re.search(r'user/([^/?]+)', redirect_url):
            return {"type": "author", "redirect_url": redirect_url}
        else:
            raise ValueError("无法识别链接类型，请检查链接是否正确")

    def get_single_work(self, redirect_url: str) -> Dict[str, Any]:
        """
        获取单个作品信息
        
        Args:
            redirect_url: 重定向后的真实 URL (含 /video/xxx 或 /note/xxx)
        
        Returns:
            作品信息字典
        """
        validate_douyin_url(redirect_url)
        aweme_id_match = re.search(r'/(?:video|note)/(\d+)', redirect_url)
        if not aweme_id_match:
            raise ValueError("无法从链接中提取作品ID")

        aweme_id = aweme_id_match.group(1)
        api_url = f"https://www.douyin.com/aweme/v1/web/aweme/detail/?aweme_id={aweme_id}&device_platform=webapp&aid=6383"

        res, _ = self._get_douyin_response(api_url, authenticated=True)
        data = self._parse_json_response(res, expected_keys=("aweme_detail",))
        item = data.get('aweme_detail')
        if not item:
            raise ValueError("获取作品详情失败，可能作品已被删除或链接无效")

        author = item.get('author', {})
        sec_uid = author.get('sec_uid', '')

        work = {
            **self.normalize_work_item(item, sec_uid),
        }

        author_info = {
            **self._extract_author_identity(author, sec_uid),
            'account_status': 'active',
            'account_status_label': '正常',
            'account_status_detail': None,
        }

        return {"work": work, "author_info": author_info}

    def get_sec_uid(self, url: str) -> str:
        """
        从分享链接获取用户 sec_uid
        
        Args:
            url: 抖音分享链接
            
        Returns:
            用户的 sec_uid
        """
        # 提取URL
        url_match = re.search(r'(https?://[^\s]+)', url)
        if not url_match:
            raise ValueError("无效的分享链接")
        
        url = url_match.group(1).strip()
        
        # 逐跳校验重定向，禁止离开受信任抖音域名或解析到内网地址。
        res, redirects_url = self._get_douyin_response(url)
        self._check_anonymous_response_error(res)
        
        # 从URL中提取 sec_uid
        sec_uid_match = re.search(r'user/([^/?]+)', redirects_url)
        if not sec_uid_match:
            raise ValueError("无法获取用户ID")
        
        return sec_uid_match.group(1)
    
    def get_author_info(self, sec_uid: str) -> Dict[str, Any]:
        """
        获取作者信息
        
        Args:
            sec_uid: 用户 sec_uid
            
        Returns:
            包含昵称、头像等信息的字典
        """
        encoded_sec_uid = quote(str(sec_uid), safe='')
        url = f"https://www.douyin.com/aweme/v1/web/user/profile/other/?device_platform=webapp&aid=6383&sec_user_id={encoded_sec_uid}"
        profile_url = self.build_author_profile_url(sec_uid)

        def _build_author_info_response(
            nickname: Optional[str],
            avatar_url: Optional[str],
            account_status: str,
            account_status_label: str,
            account_status_detail: Optional[str],
        ) -> Dict[str, Any]:
            return {
                'nickname': nickname,
                'avatar_url': avatar_url,
                'sec_uid': sec_uid,
                'profile_url': profile_url,
                'account_status': account_status,
                'account_status_label': account_status_label,
                'account_status_detail': account_status_detail,
            }

        def _fallback_to_work_list(
            account_status: str,
            account_status_label: str,
            account_status_detail: Optional[str],
        ) -> Dict[str, Any]:
            try:
                data = self.get_work_list(sec_uid, count=3)
            except DouyinRequestError:
                raise
            except Exception as fallback_exc:
                if account_status_detail:
                    account_status_detail = f"{account_status_detail}; works_fallback={fallback_exc}"
                else:
                    account_status_detail = f"works_fallback={fallback_exc}"
                return _build_author_info_response(
                    None,
                    None,
                    account_status,
                    account_status_label,
                    account_status_detail,
                )

            aweme_list = data.get('aweme_list')
            if not isinstance(aweme_list, list):
                return _build_author_info_response(
                    None,
                    None,
                    account_status,
                    account_status_label,
                    account_status_detail,
                )

            for item in aweme_list:
                if not isinstance(item, dict):
                    continue

                fallback_author_info = self._extract_author_identity(item.get('author'), sec_uid)
                restriction = explicit_author_status(item.get('author'))
                if restriction:
                    return {**fallback_author_info, **restriction}
                if author_profile_has_identity(fallback_author_info):
                    logger.info(
                        "作者资料接口不可用，已从作品列表回退作者资料: sec_uid=%s",
                        sec_uid,
                    )
                    return {
                        **fallback_author_info,
                        'account_status': account_status if account_status in {'banned', 'restricted', 'deleted'} else 'active',
                        'account_status_label': account_status_label if account_status in {'banned', 'restricted', 'deleted'} else '正常',
                        'account_status_detail': account_status_detail if account_status in {'banned', 'restricted', 'deleted'} else None,
                    }

            return _build_author_info_response(
                None,
                None,
                account_status,
                account_status_label,
                account_status_detail,
            )
        
        try:
            res, _ = self._get_douyin_response(url, authenticated=True)
            data = self._parse_json_response(res, expected_keys=("user",))

            user = data.get('user') or {}
            status_text = ' '.join(
                str(part).strip()
                for part in (
                    data.get('status_msg'),
                    data.get('message'),
                    data.get('description'),
                )
                if part
            )

            if not user:
                status_code, status_label = _classify_author_account_status(status_text, data.get('status_code'))
                if status_code == "unavailable":
                    status_code, status_label = "transient_error", "资料获取失败"
                return _fallback_to_work_list(
                    status_code,
                    status_label,
                    status_text or '抖音未返回作者资料',
                )

            author_info = self._extract_author_identity(user, sec_uid)
            restriction = explicit_author_status(user)
            if restriction:
                return {**author_info, **restriction}
            if author_profile_has_identity(author_info):
                return {
                    **author_info,
                    'account_status': 'active',
                    'account_status_label': '正常',
                    'account_status_detail': None,
                }

            return _fallback_to_work_list(
                'transient_error',
                '资料获取失败',
                '抖音返回的作者资料不完整',
            )
        except DouyinRequestError:
            raise
        except Exception as exc:
            return _fallback_to_work_list('transient_error', '资料获取失败', str(exc))
    
    def get_work_list(self, sec_uid: str, max_cursor: int = 0, count: int = 42) -> Dict[str, Any]:
        """
        获取作品列表（单页）
        
        Args:
            sec_uid: 用户 sec_uid
            max_cursor: 分页游标
            count: 每页数量
            
        Returns:
            包含 aweme_list, has_more, max_cursor 的字典
        """
        url = build_douyin_user_post_url(
            str(sec_uid), max_cursor, count,
            user_agent=self.headers.get("user-agent", ""),
        )
        
        res, _ = self._get_douyin_response(url, authenticated=True)
        data = self._parse_json_response(res, expected_keys=("aweme_list",))
        
        # 校验 API 业务状态码（非致命，部分接口非0也有数据）
        api_status = data.get('status_code', 0)
        if api_status != 0:
            logger.warning(f"抖音 API 返回非零状态码: {api_status}，可能触发了反爬限制")
            # 如果没有数据才报错
            if not data.get('aweme_list'):
                raise ValueError(f"抖音 API 返回错误状态码: {api_status}，且无作品数据，请检查 Cookie 是否有效")
        
        return data
    
    def get_all_works(self, share_url: str, sec_uid: str = None) -> List[Dict[str, Any]]:
        """
        获取用户所有作品
        
        Args:
            share_url: 分享链接
            sec_uid: 用户 sec_uid（如已知则直接使用，避免重复请求）
            
        Returns:
            作品列表
        """
        if not sec_uid:
            sec_uid = self.get_sec_uid(share_url)
        has_more = True
        max_cursor = 0
        work_list = []
        seen_cursors = set()
        
        while has_more:
            if str(max_cursor) in seen_cursors:
                raise ValueError("抖音作品分页游标未前进，已停止全量扫描")
            seen_cursors.add(str(max_cursor))
            data = self.get_work_list(sec_uid, max_cursor)
            has_more = data.get('has_more', False)
            next_cursor = data.get('max_cursor', 0)

            aweme_list = data.get('aweme_list') or []
            if not isinstance(aweme_list, list):
                raise ValueError(f"抖音作品列表返回异常类型: {type(aweme_list).__name__}")

            for item in aweme_list:
                work_list.append(self.normalize_work_item(item, sec_uid))
            
            if has_more:
                if str(next_cursor) == str(max_cursor):
                    raise ValueError("抖音作品分页游标未前进，已停止全量扫描")
                max_cursor = next_cursor
                # 仅在确实需要下一页时等待，避免最后一页无意义延迟。
                time.sleep(self.request_delay)
        
        return work_list
    
    def download_file_with_resume(
        self,
        url: str,
        file_path: str,
        task_id: int = None,
        progress_callback: Callable[[int, int, float], None] = None,
        check_pause: Callable[[], bool] = None,
        min_file_size: int = 0,
        max_file_size: int = 0,
        attempt_id: str = None,
        resume_path: str = None,
        defer_publish: bool = False,
    ) -> Dict[str, Any]:
        """
        下载文件，支持断点续传
        
        Args:
            url: 下载URL
            file_path: 保存路径
            task_id: 任务ID（用于进度更新）
            progress_callback: 进度回调函数(downloaded, total, speed)
            check_pause: 检查暂停的函数，返回 True 表示需要暂停
            
        Returns:
            下载结果字典
        """
        temp_path = build_download_attempt_path(file_path, attempt_id)
        metadata_path = temp_path + ".json"
        res = None
        os.makedirs(os.path.dirname(file_path) or ".", exist_ok=True)
        if resume_path and resume_path != temp_path and os.path.isfile(resume_path):
            # Only a previously paused attempt may provide this path; do not share writers.
            if (Path(resume_path).resolve().parent == Path(temp_path).resolve().parent
                    and resume_path.endswith(".downloading") and not Path(resume_path).is_symlink()):
                os.replace(resume_path, temp_path)
                if os.path.isfile(resume_path + ".json"):
                    os.replace(resume_path + ".json", metadata_path)
        resume_metadata = {}
        try:
            with open(metadata_path, encoding="utf-8") as handle:
                resume_metadata = json.load(handle)
        except (OSError, ValueError):
            pass
        downloaded_bytes = 0
        
        # 检查是否有未完成的下载
        if os.path.exists(temp_path):
            downloaded_bytes = os.path.getsize(temp_path)
        if not isinstance(resume_metadata, dict):
            resume_metadata = {}
        validator = resume_metadata.get("validator")
        if str(validator or "").startswith("W/"):
            validator = None
        resource = f"{urlsplit(url).hostname}{urlsplit(url).path}"
        if downloaded_bytes and (not validator or resume_metadata.get("resource") != resource):
            downloaded_bytes = 0
        
        # 构建无凭证媒体请求头（严禁携带账号 Cookie 或 Authorization）
        headers = dict(self.media_headers)
        headers['Accept-Encoding'] = 'identity'
        if downloaded_bytes > 0:
            headers['Range'] = f'bytes={downloaded_bytes}-'
            headers['If-Range'] = validator
        
        try:
            logger.info(f"开始下载文件: {file_path}, 资源: {resource}")

            # 使用无凭证专用会话并逐跳校验重定向，避免向 CDN/第三方重定向携带账号 Cookie。
            res, _ = open_media_download_response(
                self.media_session,
                "GET",
                url,
                headers=headers,
                stream=True,
                timeout=self.download_timeout,
            )

            if res.status_code in {206, 416}:
                interval = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", res.headers.get('Content-Range', ''))
                received_validator = res.headers.get('ETag') or res.headers.get('Last-Modified')
                valid_range = bool(
                    interval and int(interval[1]) == downloaded_bytes
                    and int(interval[2]) >= int(interval[1])
                    and int(interval[3]) > int(interval[2])
                    and (not downloaded_bytes or (received_validator == validator
                         and int(resume_metadata.get('total_bytes') or interval[3]) == int(interval[3])))
                )
                if not valid_range:
                    res.close()
                    downloaded_bytes = 0
                    headers.pop('Range', None)
                    headers.pop('If-Range', None)
                    res, _ = open_media_download_response(
                        self.media_session,
                        "GET",
                        url,
                        headers=headers,
                        stream=True,
                        timeout=self.download_timeout,
                    )
                    if res.status_code != 200:
                        raise ValueError("续传响应区间或资源身份不匹配，完整重下载也未成功")

            # 检查是否支持断点续传
            if res.status_code == 206:  # Partial Content
                # 解析 Content-Range: bytes 0-999/1000
                content_range = res.headers.get('Content-Range', '')
                match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', content_range)
                if not match or int(match[1]) != downloaded_bytes:
                    raise ValueError("续传响应缺少有效 Content-Range")
                total_bytes = int(match[3])
                logger.info(f"支持断点续传, 从 {downloaded_bytes} 字节继续下载, 总大小: {total_bytes}")
            elif res.status_code == 200:
                # 不支持断点续传，从头开始
                total_bytes = int(res.headers.get('Content-Length', 0))
                downloaded_bytes = 0
                # 删除旧的临时文件
                if os.path.exists(temp_path):
                    os.remove(temp_path)
                logger.info(f"开始全新下载, 文件大小: {total_bytes} 字节")
            else:
                error_msg = f"下载失败，HTTP状态码: {res.status_code}, 资源: {resource}"
                logger.error(error_msg)
                raise Exception(error_msg)

            content_type = str(res.headers.get('Content-Type') or '').split(';', 1)[0].strip().lower()
            if content_type in {
                'text/html', 'application/xhtml+xml', 'application/json',
                'text/plain', 'application/xml', 'text/xml',
            }:
                raise ValueError(f"媒体地址返回了非媒体内容类型: {content_type}")

            if total_bytes and (
                (min_file_size and total_bytes < min_file_size)
                or (max_file_size and total_bytes > max_file_size)
            ):
                res.close()
                if os.path.exists(temp_path):
                    os.remove(temp_path)
                if min_file_size and total_bytes < min_file_size:
                    reason = f"文件大小 {total_bytes} 字节，小于归档规则下限 {min_file_size} 字节"
                else:
                    reason = f"文件大小 {total_bytes} 字节，大于归档规则上限 {max_file_size} 字节"
                Path(metadata_path).unlink(missing_ok=True)
                return {
                    'success': False,
                    'paused': False,
                    'filtered': True,
                    'error': reason,
                    'downloaded_bytes': 0,
                    'total_bytes': total_bytes,
                }
            
            # 确保目录存在
            os.makedirs(os.path.dirname(file_path) or ".", exist_ok=True)
            
            # 开始下载
            start_time = time.time()
            last_update_time = start_time
            last_pause_check_time = start_time - 0.5
            bytes_since_last_update = 0
            exceeded_maximum = False
            
            mode = 'ab' if downloaded_bytes > 0 else 'wb'
            with open(metadata_path, 'w', encoding='utf-8') as metadata_file:
                json.dump({"resource": resource, "total_bytes": total_bytes,
                           "validator": res.headers.get('ETag') or res.headers.get('Last-Modified')}, metadata_file)
            with open(temp_path, mode) as f:
                for chunk in res.iter_content(chunk_size=settings.DOWNLOAD_CHUNK_SIZE):
                    current_time = time.time()
                    # 暂停检查与进度更新同频，避免每个 1MB chunk 都往返 Redis。
                    should_check_pause = (
                        check_pause
                        and current_time - last_pause_check_time >= 0.5
                    )
                    if should_check_pause:
                        last_pause_check_time = current_time
                        assert_download_coordination()
                    if should_check_pause and check_pause():
                        # 保存进度并退出
                        if task_id:
                            redis_client.update_progress(task_id, {
                                'status': 'paused',
                                'attempt_id': attempt_id or '',
                                'downloaded_bytes': downloaded_bytes,
                                'total_bytes': total_bytes
                            })
                        return {
                            'success': False,
                            'paused': True,
                            'downloaded_bytes': downloaded_bytes,
                            'total_bytes': total_bytes,
                            'temp_path': temp_path
                        }
                    
                    if chunk:
                        f.write(chunk)
                        chunk_size = len(chunk)
                        downloaded_bytes += chunk_size
                        bytes_since_last_update += chunk_size

                        # Content-Length 缺失或不可信时也要执行上限；最多多读一个分块。
                        if max_file_size and downloaded_bytes > max_file_size:
                            exceeded_maximum = True
                            break
                        
                        # 每0.5秒更新一次进度
                        current_time = time.time()
                        if current_time - last_update_time >= 0.5:
                            elapsed = current_time - last_update_time
                            speed = bytes_since_last_update / elapsed if elapsed > 0 else 0
                            
                            # 调用进度回调
                            if progress_callback:
                                progress_callback(downloaded_bytes, total_bytes, speed)
                            
                            # 更新 Redis 进度
                            if task_id:
                                redis_client.update_progress(task_id, {
                                    'status': 'downloading',
                                    'attempt_id': attempt_id or '',
                                    'downloaded_bytes': downloaded_bytes,
                                    'total_bytes': total_bytes,
                                    'speed': speed,
                                    'progress_percent': round(downloaded_bytes / total_bytes * 100, 2) if total_bytes > 0 else 0
                                })
                            
                            last_update_time = current_time
                            bytes_since_last_update = 0
            
            if exceeded_maximum:
                res.close()
                if os.path.exists(temp_path):
                    os.remove(temp_path)
                Path(metadata_path).unlink(missing_ok=True)
                return {
                    'success': False,
                    'paused': False,
                    'filtered': True,
                    'error': f"文件已超过归档规则上限 {max_file_size} 字节，下载已提前停止",
                    'downloaded_bytes': 0,
                    'total_bytes': total_bytes or downloaded_bytes,
                }

            actual_size = downloaded_bytes
            if actual_size <= 0 or (total_bytes and actual_size != total_bytes):
                raise ValueError(f"下载文件完整性校验失败：实际 {actual_size} 字节，预期 {total_bytes or '非空'}")
            with open(temp_path, 'rb') as check_file:
                head = check_file.read(512).lstrip()
            lowered_head = head.lower()
            if (
                lowered_head.startswith((b'<!doctype html', b'<html', b'<?xml', b'<error'))
                or (
                    head.startswith((b'{', b'['))
                    and any(token in lowered_head for token in (b'"status_code"', b'"error"', b'"message"', b'"detail"'))
                )
            ):
                if os.path.exists(temp_path):
                    os.remove(temp_path)
                Path(metadata_path).unlink(missing_ok=True)
                raise ValueError("下载内容为错误页或 JSON 响应，已拒绝发布为媒体文件")
            if (
                (min_file_size and actual_size < min_file_size)
                or (max_file_size and actual_size > max_file_size)
            ):
                if os.path.exists(temp_path):
                    os.remove(temp_path)
                if min_file_size and actual_size < min_file_size:
                    reason = f"文件大小 {actual_size} 字节，小于归档规则下限 {min_file_size} 字节"
                else:
                    reason = f"文件大小 {actual_size} 字节，大于归档规则上限 {max_file_size} 字节"
                Path(metadata_path).unlink(missing_ok=True)
                return {
                    'success': False,
                    'paused': False,
                    'filtered': True,
                    'error': reason,
                    'downloaded_bytes': 0,
                    'total_bytes': actual_size,
                }

            # 下载完成，重命名临时文件
            if not defer_publish:
                os.replace(temp_path, file_path)
                if os.path.exists(metadata_path):
                    os.remove(metadata_path)

            total_time = time.time() - start_time
            avg_speed = downloaded_bytes / total_time if total_time > 0 else 0
            logger.info(f"下载完成: {file_path}, 大小: {downloaded_bytes} 字节, 耗时: {total_time:.1f}秒, 平均速度: {avg_speed/1024:.1f} KB/s")

            return {
                'success': True,
                'paused': False,
                'downloaded_bytes': downloaded_bytes,
                'total_bytes': total_bytes or downloaded_bytes,
                'file_path': file_path,
                'temp_path': temp_path,
                'duration': int(total_time)
            }

        except requests.exceptions.Timeout as e:
            error_msg = f"下载超时: {str(e)}"
            logger.error(f"{error_msg}, 资源: {resource}")
            return {
                'success': False,
                'paused': False,
                'error': error_msg,
                'downloaded_bytes': downloaded_bytes,
                'temp_path': temp_path if os.path.exists(temp_path) else None
            }
        except requests.exceptions.ConnectionError as e:
            error_msg = f"网络连接错误: {str(e)}"
            logger.error(f"{error_msg}, 资源: {resource}")
            return {
                'success': False,
                'paused': False,
                'error': error_msg,
                'downloaded_bytes': downloaded_bytes,
                'temp_path': temp_path if os.path.exists(temp_path) else None
            }
        except Exception as e:
            if isinstance(e, CoordinationUnavailable):
                raise
            error_msg = f"{type(e).__name__}: {str(e)}"
            logger.error(f"下载失败: {error_msg}, 资源: {resource}")
            return {
                'success': False,
                'paused': False,
                'error': error_msg,
                'downloaded_bytes': downloaded_bytes,
                'temp_path': temp_path if os.path.exists(temp_path) else None
            }
        finally:
            if res is not None:
                res.close()

    def refresh_work_urls(self, aweme_id: str) -> Dict[str, Any]:
        """
        通过作品ID重新获取最新的下载URL
        
        Args:
            aweme_id: 作品ID
            
        Returns:
            包含最新 video/images URL 的字典
        """
        api_url = f"https://www.douyin.com/aweme/v1/web/aweme/detail/?aweme_id={aweme_id}&device_platform=webapp&aid=6383"
        
        res, _ = self._get_douyin_response(api_url, authenticated=True)
        data = self._parse_json_response(res, expected_keys=("aweme_detail",))
        
        item = data.get('aweme_detail')
        if not item:
            raise ValueError(f"作品 {aweme_id} 详情获取失败，可能已被删除")
        
        return {
            **self.normalize_work_item(item),
        }

    @staticmethod
    def sanitize_filename(name: str, max_length: int = 50) -> str:
        """
        清理文件名，移除非法字符
        
        Args:
            name: 原始文件名
            max_length: 最大长度
            
        Returns:
            清理后的文件名
        """
        # 移除非法字符
        invalid_pattern = r'[\n\\/:*?"<>|]'
        name = re.sub(invalid_pattern, ' ', name)
        # 移除多余空格
        name = ' '.join(name.split())
        # 限制长度
        if len(name) > max_length:
            name = name[:max_length]
        return name.strip() or "untitled"
    
    def build_file_path(
        self,
        author_name: str,
        desc: str,
        aweme_id: str,
        index: int = None,
        is_video: bool = True,
        is_live_photo: bool = False,
    ) -> str:
        """
        构建文件保存路径
        
        Args:
            author_name: 作者名称
            desc: 作品描述
            aweme_id: 作品ID
            index: 图集索引（图集时使用）
            is_video: 是否为视频
            is_live_photo: 是否为图集中的实况视频
            
        Returns:
            完整的文件路径
        """
        # 清理作者名和描述
        author_name = self.sanitize_filename(author_name, 30)
        desc = self.sanitize_filename(desc, 50)
        
        # 构建目录
        author_dir = os.path.join(self.filepath, author_name)
        
        # 构建文件名
        if is_video:
            filename = f"{desc}_{aweme_id}.mp4"
        elif is_live_photo:
            filename = f"{desc}_{aweme_id}_{index}_live.mp4"
        else:
            filename = f"{desc}_{aweme_id}_{index}.jpg"
        
        return os.path.join(author_dir, filename)
