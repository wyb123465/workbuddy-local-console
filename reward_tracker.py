"""Read-only international reward evidence, stored separately from live balances.

No model calls, activity reports or reward claims are performed here.
"""
import hashlib
import json
import math
import os
import time
from datetime import datetime, timedelta, timezone

from state_store import atomic_json, file_lock

ZONE = timezone(timedelta(hours=8))
RULE_URL = "https://intl.cloud.tencent.com/zh/document/product/1316/84378"
MAX_RECORDS = 500


def local_day(timestamp=None):
    return datetime.fromtimestamp(time.time() if timestamp is None else timestamp, ZONE).date().isoformat()


def classify_name(name):
    name = " ".join(str(name or "").lower().split())
    if (any(word in name for word in ("每日活跃", "日活奖励", "日活积分"))
            or ("daily" in name and any(word in name for word in ("active", "activity"))
                and any(word in name for word in ("reward", "bonus", "credit", "award")))):
        return "daily_activity"
    if any(word in name for word in ("subscription", "monthly", "月度", "订阅")):
        return "subscription"
    if any(word in name for word in ("welcome", "trial", "注册", "新用户", "试用")):
        return "welcome_or_trial"
    return "unclassified"


def resource_record(package, remaining, total, issued_ms, expiry_ms, cycle_key=""):
    """Allowlisted billing fields only. Amount alone is never reward evidence."""
    resource_id = str(package.get("ResourceId") or package.get("DealName") or "")
    name = str(package.get("PackageName") or package.get("packageName") or "")[:200]
    code = str(package.get("PackageCode") or "")[:100]
    identifier = resource_id or (f"{code}:{name}:{issued_ms}" if issued_ms else "")
    record_id = hashlib.sha256(f"{identifier}:{cycle_key}".encode()).hexdigest() if identifier else None
    return {"id": record_id, "name": name or "未命名积分包", "packageCode": code,
            "category": classify_name(name), "amount": total, "remaining": remaining,
            "issuedAt": issued_ms, "expiresAt": expiry_ms}


def read_state(base_dir):
    try:
        with open(os.path.join(base_dir, "reward-state.json"), encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) and isinstance(value.get("accounts"), dict) else {"schema": 1, "accounts": {}}
    except (OSError, ValueError):
        return {"schema": 1, "accounts": {}}


def observe(base_dir, filename, resources, successful=True, checked_at=None):
    checked_at = int(time.time() if checked_at is None else checked_at)
    path = os.path.join(base_dir, "reward-state.json")
    with file_lock(path + ".lock"):
        state = read_state(base_dir)
        account = state["accounts"].setdefault(filename, {"firstSeenAt": checked_at, "records": {}})
        account["lastAttemptAt"] = checked_at
        account["queryFailed"] = not successful
        if successful:
            records = account.setdefault("records", {})
            baseline = "lastCheckedAt" not in account
            for resource in resources or []:
                identifier = resource.get("id")
                if not identifier:
                    continue
                previous = records.get(identifier)
                records[identifier] = dict(resource,
                    firstSeenAt=previous.get("firstSeenAt", checked_at) if previous else checked_at,
                    initial=previous.get("initial", baseline) if previous else baseline)
            # Bounded history retains evidence after a package disappears or is spent.
            account["records"] = dict(sorted(records.items(),
                key=lambda item: item[1].get("firstSeenAt", 0), reverse=True)[:MAX_RECORDS])
            account["lastCheckedAt"] = checked_at
            account["currentResources"] = resources or []
        atomic_json(path, state)
        return account


def mark_client_usage(base_dir, filename, now=None):
    """User note, not an assertion that the upstream accepted daily activity."""
    now = int(time.time() if now is None else now)
    path = os.path.join(base_dir, "reward-state.json")
    with file_lock(path + ".lock"):
        state = read_state(base_dir)
        account = state["accounts"].setdefault(filename, {"firstSeenAt": now, "records": {}})
        account["clientUsageNote"] = {"date": local_day(now), "recordedAt": now, "source": "user_note"}
        atomic_json(path, state)


def account_view(account, now=None):
    account = account or {}
    today = local_day(now)
    records = list((account.get("records") or {}).values())
    def positive(value):
        return isinstance(value, (int, float)) and math.isfinite(value) and value > 0
    rewards = [record for record in records if record.get("category") == "daily_activity"
               and (positive(record.get("amount")) or positive(record.get("remaining")))]
    note = account.get("clientUsageNote") or {}
    if account.get("queryFailed"):
        status = "query_failed"
    elif note.get("date") == today:
        status = "awaiting_settlement"
    elif note:
        later_rewards = [record for record in rewards if record.get("issuedAt")
                         and local_day(record["issuedAt"] / 1000) > note["date"]]
        status = "reward_found" if later_rewards else "not_confirmed"
    elif rewards:
        status = "reward_found"
    elif account.get("lastCheckedAt"):
        status = "observing"
    else:
        status = "awaiting_data"
    rewards.sort(key=lambda item: item.get("issuedAt") or item.get("firstSeenAt", 0) * 1000, reverse=True)
    recent = sorted(records, key=lambda item: item.get("firstSeenAt", 0), reverse=True)[:20]
    new_unknown = sum(not record.get("initial") and record.get("category") == "unclassified" for record in records)
    return {"status": status, "lastCheckedAt": account.get("lastCheckedAt"),
            "lastAttemptAt": account.get("lastAttemptAt"), "clientUsageNote": note or None,
            "rewardRecords": rewards[:20], "records": recent,
            "unclassifiedNewRecords": new_unknown,
            "currentResources": account.get("currentResources") or []}
