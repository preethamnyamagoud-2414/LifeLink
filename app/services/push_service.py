"""
LifeLink - Expo Push API Service
Dispatches real-time push notifications exclusively via the Expo Push API
(https://exp.host/--/api/v2/push/send), backed by FCM V1 credentials stored
securely inside Expo EAS (never in this repository or APK).

Key properties:
- Accepts ONLY valid Expo push token formats (ExponentPushToken[...] / ExpoPushToken[...])
- Deduplicates tokens per batch and sends in chunks of up to 100
- Uses high-priority Android emergency channel with sound & vibration
- Deactivates invalid/unregistered tokens (DeviceNotRegistered) automatically
- Never crashes core request creation when network or migration is unavailable
"""

import json
import logging
import re
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Sequence

logger = logging.getLogger(__name__)

EXPO_PUSH_ENDPOINT = "https://exp.host/--/api/v2/push/send"
EXPO_BATCH_SIZE = 100
EMERGENCY_CHANNEL_ID = "emergency-alerts"
GENERAL_CHANNEL_ID = "general-updates"

_EXPO_TOKEN_RE = re.compile(r"^(?:ExponentPushToken|ExpoPushToken)\[[A-Za-z0-9_\-:.]+\]$")


def is_valid_expo_push_token(token: Optional[str]) -> bool:
    """Returns True strictly for valid Expo push token strings."""
    if not token or not isinstance(token, str):
        return False
    return bool(_EXPO_TOKEN_RE.match(token.strip()))


def has_device_tokens_table() -> bool:
    """Checks whether the optional 'device_tokens' migration has been applied."""
    try:
        from app.extensions import execute_query
        rows = execute_query("SHOW TABLES LIKE 'device_tokens';", fetchall=True) or []
        return len(rows) > 0
    except Exception:
        return False


def get_active_tokens_for_users(user_ids: Sequence[int]) -> List[str]:
    """Fetches deduplicated, active Expo push tokens for the given user IDs."""
    clean_ids = sorted({int(uid) for uid in user_ids if uid})
    if not clean_ids:
        return []
    if not has_device_tokens_table():
        return []
    try:
        from app.extensions import execute_query
        placeholders = ", ".join(["%s"] * len(clean_ids))
        rows = execute_query(
            f"""
            SELECT DISTINCT token
            FROM device_tokens
            WHERE user_id IN ({placeholders})
              AND is_active = TRUE;
            """,
            tuple(clean_ids),
            fetchall=True,
        ) or []
        tokens: List[str] = []
        seen = set()
        for r in rows:
            tok = str(r.get("token") or "").strip()
            if is_valid_expo_push_token(tok) and tok not in seen:
                seen.add(tok)
                tokens.append(tok)
        return tokens
    except Exception as exc:
        logger.warning(f"Could not query device_tokens: {exc}")
        return []


def deactivate_token(token: str) -> None:
    """Marks an invalid/unregistered Expo push token inactive in MySQL."""
    if not token:
        return
    try:
        from app.extensions import execute_query
        execute_query(
            "UPDATE device_tokens SET is_active = FALSE WHERE token = %s;",
            (token.strip(),),
            commit=True,
        )
    except Exception as exc:
        logger.warning(f"Could not deactivate invalid push token: {exc}")


def build_push_message(
    token: str,
    title: str,
    body: str,
    data: Optional[Dict[str, Any]] = None,
    channel_id: str = EMERGENCY_CHANNEL_ID,
    priority: str = "high",
    ttl_seconds: int = 3600,
) -> Dict[str, Any]:
    """Builds a single Expo Push API message payload (privacy-safe for lock screen)."""
    return {
        "to": token,
        "title": str(title)[:120],
        "body": str(body)[:240],
        "sound": "default",
        "priority": priority,
        "channelId": channel_id,
        "ttl": ttl_seconds,
        "data": data or {},
        "badge": 1,
        "_displayInForeground": True,
    }


def send_expo_push_messages(messages: List[Dict[str, Any]], timeout_s: int = 10) -> Dict[str, Any]:
    """Sends a batch of messages to the Expo Push API and processes ticket errors."""
    if not messages:
        return {"sent": 0, "failed": 0, "deactivated": 0}

    sent = 0
    failed = 0
    deactivated = 0

    for i in range(0, len(messages), EXPO_BATCH_SIZE):
        chunk = messages[i : i + EXPO_BATCH_SIZE]
        payload_bytes = json.dumps(chunk).encode("utf-8")
        req = urllib.request.Request(
            EXPO_PUSH_ENDPOINT,
            data=payload_bytes,
            headers={
                "Accept": "application/json",
                "Accept-Encoding": "identity",
                "Content-Type": "application/json",
                "User-Agent": "LifeLink-Backend/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                raw = resp.read().decode("utf-8", "replace")
                parsed = json.loads(raw) if raw else {}
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, Exception) as exc:
            logger.warning(f"Expo Push API request failed: {exc}")
            failed += len(chunk)
            continue

        tickets = parsed.get("data") if isinstance(parsed, dict) else []
        if not isinstance(tickets, list):
            failed += len(chunk)
            continue

        for msg, ticket in zip(chunk, tickets):
            if not isinstance(ticket, dict):
                failed += 1
                continue
            status = ticket.get("status")
            if status == "ok":
                sent += 1
            else:
                failed += 1
                details = ticket.get("details") or {}
                err_code = details.get("error") if isinstance(details, dict) else None
                if err_code == "DeviceNotRegistered":
                    deactivate_token(msg.get("to", ""))
                    deactivated += 1
                logger.info(f"Expo push ticket error ({err_code}): {ticket.get('message')}")

    return {"sent": sent, "failed": failed, "deactivated": deactivated}


def send_push_to_users(
    user_ids: Sequence[int],
    title: str,
    body: str,
    data: Optional[Dict[str, Any]] = None,
    channel_id: str = EMERGENCY_CHANNEL_ID,
    priority: str = "high",
) -> Dict[str, Any]:
    """Looks up active Expo tokens for user_ids and sends deduplicated push notifications."""
    tokens = get_active_tokens_for_users(user_ids)
    if not tokens:
        return {"sent": 0, "failed": 0, "deactivated": 0, "token_count": 0}
    messages = [
        build_push_message(
            token=tok,
            title=title,
            body=body,
            data=data,
            channel_id=channel_id,
            priority=priority,
        )
        for tok in tokens
    ]
    result = send_expo_push_messages(messages)
    result["token_count"] = len(tokens)
    return result
