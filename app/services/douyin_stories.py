"""Read the active 日常 list using the Douyin mobile profile API."""

from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from time import time
from urllib.parse import urlencode
from uuid import UUID

import requests

from app.core.request_budget import DouyinScanDeadlineExceeded, budget_sleep, remaining_timeout
from app.services.douyin_account import DouyinRequestContext
from app.services.douyin_cookie import parse_cookie_header
from app.services.douyin_identity import verified_author_uid
from app.services.vendor.douyin_mobile_signer.argus import Argus
from app.services.vendor.douyin_mobile_signer.gorgon import get_xgorgon
from app.services.vendor.douyin_mobile_signer.ladon import Ladon


PROFILE = "/aweme/v1/user/profile/other/"
STORIES = "/aweme/v1/story/profile/list/"
STORY_PAGE = "/aweme/v2/new/story/feed/"
MAX_CATALOG_REQUESTS = 12
LOGIN_COOKIES = {"sessionid", "sessionid_ss"}
ITEM_FIELDS = (
    "data", "aweme_list", "story_list", "all_story_list", "user_story_list",
    "stories", "item_list", "items", "story", "user_story", "life_story_info",
    "story_info", "aweme", "aweme_info", "story_group_v2_items", "story_group_v2",
)


class StoryRequestError(RuntimeError):
    def __init__(self, message: str, *, stop: bool = False):
        super().__init__(message)
        self.stop = stop


def _number(value) -> str:
    value = str(value) if value is not None else ""
    return value if value.isascii() and value.isdecimal() and len(value) <= 24 else ""


def _items(bucket, sec_uid: str, uid: str) -> dict:
    """Unwrap media from an author-scoped response and reject mismatched authors."""
    items = {}
    pending = [bucket]
    while pending:
        value = pending.pop()
        if isinstance(value, list):
            pending.extend(reversed(value))
        if not isinstance(value, dict):
            continue
        author = value.get("author") or value.get("user")
        if isinstance(author, dict):
            if author.get("sec_uid") and author["sec_uid"] != sec_uid:
                continue
            if author.get("uid") and str(author["uid"]) != uid:
                continue
        item_id = _number(value.get("aweme_id") or value.get("group_id"))
        if item_id and item_id != "0" and (value.get("images") or value.get("video")):
            items.setdefault(item_id, {**value, "aweme_id": item_id})
        pending.extend(value[key] for key in reversed(ITEM_FIELDS) if key in value)
    return items


def _catalog(group) -> tuple[dict[str, int], str, str] | None:
    if not isinstance(group, dict):
        return None
    low = _number(group.get("min_cursor"))
    high = _number(group.get("max_cursor"))
    total = _number(group.get("total"))
    rows = group.get("story_id_list")
    if not low or not high or not total or not isinstance(rows, list) or len(rows) != int(total):
        return None
    entries = {}
    for row in rows:
        if not isinstance(row, dict):
            return None
        item_id, cursor = _number(row.get("id")), _number(row.get("cursor"))
        if not item_id or item_id == "0" or not cursor or not int(low) <= int(cursor) <= int(high):
            return None
        entries[item_id] = int(cursor)
    if not entries or len(entries) != len(rows):
        return None
    return entries, low, high


@dataclass
class StoryScan:
    uid: str
    items: dict
    warning: str | None = None
    stop: bool = False


class DouyinStories:
    def __init__(self, context: DouyinRequestContext, *, delay: float, deadline: float):
        cookies = parse_cookie_header(context.cookie)
        if not any(cookies.get(key) for key in LOGIN_COOKIES):
            raise StoryRequestError("请用抖音 App 扫码登录抖音官网，并更新设置中的抖音 Cookie", stop=True)
        self.cookie = context.cookie
        self.delay = delay
        self.deadline = deadline
        # Keep the same mobile identity for successive requests with this login.
        seed = sha256(("douyin-story:" + (cookies.get("sessionid") or cookies["sessionid_ss"])).encode()).digest()
        self.device_id = str(7200000000000000000 + int.from_bytes(seed[:7]))
        self.install_id = str(7200000000000000000 + int.from_bytes(seed[7:14]))
        self.cdid = str(UUID(bytes=seed[14:30]))
        self.openudid = seed[:8].hex()
        self.session = requests.Session()
        self.session.trust_env = False
        if context.proxy_url:
            self.session.proxies.update({"https": context.proxy_url})
        self._sent = False

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.session.close()

    def _get(self, path: str, **extra) -> dict:
        if self._sent:
            budget_sleep(self.delay, self.deadline)
        now = time()
        timestamp = int(now)
        query = urlencode({
            "os": "android", "os_api": "35", "os_version": "15", "device_platform": "android",
            "device_type": "SM-A5560", "device_brand": "samsung", "host_abi": "arm64-v8a",
            "resolution": "1080*2400", "dpi": "420", "language": "zh", "region": "CN",
            "sys_region": "CN", "locale": "zh_CN", "mcc_mnc": "46000", "carrier_region": "CN",
            "timezone_name": "Asia/Shanghai", "timezone_offset": "28800", "ac": "wifi",
            "channel": "channel_aweme", "aid": 1128, "app_name": "aweme", "version_code": "380700",
            "version_name": "38.7.0", "update_version_code": "380700", "device_id": self.device_id,
            "iid": self.install_id, "install_id": self.install_id, "openudid": self.openudid,
            "cdid": self.cdid, "ssmix": "a", "ts": timestamp, "_rticket": int(now * 1000),
            "app_type": "normal", **extra,
        })
        headers = {
            "User-Agent": "com.ss.android.ugc.aweme/380700 (Linux; U; Android 15; zh_CN; SM-A5560; Build/AP3A.240905.001)",
            "Cookie": self.cookie,
            "X-Gorgon": get_xgorgon(query, now, cookie=self.cookie),
            "X-Khronos": str(timestamp),
            "X-Argus": Argus.get_sign(queryhash=query, timestamp=timestamp, aid=1128),
            "X-Ladon": Ladon.encrypt(timestamp, "1611921764", 1128),
        }
        self._sent = True
        try:
            response = self.session.get(
                f"https://aweme.snssdk.com{path}?{query}", headers=headers,
                allow_redirects=False, timeout=remaining_timeout(self.deadline, 12),
            )
        except requests.RequestException:
            raise StoryRequestError("日常接口连接失败，请检查网络或代理", stop=True) from None
        if response.status_code != 200:
            status = response.status_code
            raise StoryRequestError(f"日常接口返回 HTTP {status}", stop=status in {401, 403, 429})
        try:
            payload = response.json()
        except ValueError:
            raise StoryRequestError("抖音移动端接口未返回有效数据", stop=path != PROFILE) from None
        if not isinstance(payload, dict):
            raise StoryRequestError("抖音移动端接口返回的数据格式异常", stop=path != PROFILE)
        status = str(payload.get("status_code"))
        login_tip = payload.get("not_login_module")
        if status in {"8", "12", "2483"} or (isinstance(login_tip, dict) and login_tip.get("guide_login_tip_exist")):
            raise StoryRequestError("日常登录态已失效，请重新扫码登录并更新抖音 Cookie", stop=True)
        if status != "0":
            raise StoryRequestError("日常接口拒绝请求，请检查账号是否可在 App 中查看该作者的日常")
        return payload

    def fetch_author_uid(self, sec_uid: str) -> str:
        user = self._get(PROFILE, sec_user_id=sec_uid).get("user")
        uid = verified_author_uid(user, sec_uid)
        if uid is None:
            raise StoryRequestError("日常接口未能确认作者身份")
        return uid

    def list_active(
        self, sec_uid: str, *, uid: str, target: str | None = None,
        known_ids: Callable[[set[str]], set[str]] | None = None,
    ) -> StoryScan:
        active = self._get(
            STORIES, to_uid=uid, offset=0, story_ttl=7, active_data_size=20,
            month_data_size=4, insert_ids="", delete_ids="",
        ).get("active_data")
        if not isinstance(active, dict):
            raise StoryRequestError("日常接口没有返回活跃列表，无法确认是否有更新")
        items = _items(active, sec_uid, uid)
        scan = StoryScan(uid, items)
        if target in items:
            return scan
        groups = active.get("story_group_v2_items")
        catalogs = [
            _catalog(entry.get("story_group_v2"))
            for entry in groups if isinstance(entry, dict)
        ] if isinstance(groups, list) else []
        catalog = next((entry for entry in catalogs if entry and items.keys() <= entry[0].keys()), None)
        if not catalog:
            if active.get("has_more") not in (False, "0", "false"):
                scan.warning = "日常列表缺少分页信息，已处理本次取得的条目"
            return scan
        entries, low, high = catalog
        seen = set(items)
        if known_ids is not None:
            seen.update(known_ids(entries.keys() - seen))
        if target is not None and target not in entries:
            return scan
        for _ in range(MAX_CATALOG_REQUESTS):
            missing = entries.keys() - seen
            if not missing or target in items:
                return scan
            item_id = target or min(missing, key=entries.__getitem__)
            try:
                group = self._get(
                    STORY_PAGE, to_uid=uid, cursor=entries[item_id] + 1,
                    direct=0, min_cursor=low, max_cursor=high,
                ).get("story_group")
            except (StoryRequestError, DouyinScanDeadlineExceeded) as error:
                scan.warning = str(error)
                scan.stop = getattr(error, "stop", False)
                return scan
            found = {key: item for key, item in _items(group, sec_uid, uid).items() if key in missing}
            if _catalog(group) != catalog or not found:
                scan.warning = "日常列表分页发生变化，已处理本次取得的条目"
                return scan
            items.update(found)
            seen.update(found)
        if entries.keys() - seen and target not in items:
            scan.warning = "本轮达到日常分页上限，已处理本次取得的条目"
        return scan
