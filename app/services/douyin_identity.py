"""Validate a numeric Douyin author ID against the requested profile."""


def verified_author_uid(profile, sec_uid: str) -> str | None:
    if not sec_uid or not isinstance(profile, dict) or profile.get("sec_uid") != sec_uid:
        return None
    uid = str(profile.get("uid") or "")
    if uid.isascii() and uid.isdecimal() and not uid.startswith("0") and len(uid) <= 24:
        return uid
    return None
