"""从官方 billing 接口自动获取账号积分到期时间。

方法与解析规则逆向自 changexbc/workbuddy-switch（credits.rs）：
- POST /billing/meter/get-user-resource-summary，请求体带 PackageCodes 码表
  （不带码时上游返回的套餐不含时间字段）；
- 每个包的到期时间：优先 DeductionEndTime/ExpiredTime；若 CycleEndTime 比
  DeductionEndTime 早超过 365 天，视为前者是长期占位（如 2049），改用
  CycleEndTime；最终结果距今超过 730 天视为长期有效（无到期）；
- 取所有包里最早的到期时间。上游不返回时间字段的套餐（部分免费/体验包）
  就是没有到期信息，返回 None，交由用户手填。

结果缓存在 expiry-cache.json，供调度器与控制台共用。
仅依赖 Python 标准库。
"""
import json
import os
import time
import math
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from datetime import date, datetime
from state_store import atomic_json, state_locked
from account_site import account_domain, account_edition, load_credential, DOMAINS
import reward_tracker
import auth_health

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_PATH = os.path.join(BASE_DIR, "expiry-cache.json")
CACHE_TTL = 1800  # 排队账号 30 分钟刷新
ACTIVE_CACHE_TTL = 300  # 使用中的账号 5 分钟刷新明细
RETRY_INTERVAL = 60

PACKAGE_CODES = [
    # 免费包（含签到/活动/裂变发放）
    "TCACA_code_008_cfWoLwvjU4", "TCACA_code_007_nzdH5h4Nl0",
    "TCACA_code_028_NtpWi0jzXs", "TCACA_code_029_6wCGEWquYy",
    "TCACA_code_030_BjSt89qTvr", "TCACA_code_001_PqouKr6QWV",
    "TCACA_code_006_DbXS0lrypC", "TCACA_code_035_ArVxJcGDsm",
    "TCACA_code_037_WxOD3MpI2o", "TCACA_code_039_KRcQj7wUat",
    "TCACA_code_040_mi9rCYg46x",
]

PAID_CODES = [
    # 付费包
    "TCACA_code_002_AkiJS3ZHF5", "TCACA_code_023_4xbGhMrE6q",
    "TCACA_code_026_BaESVICNoi", "TCACA_code_027_0FCGVA6vSa",
    "TCACA_code_009_0XmEQc2xOf", "TCACA_code_038_OhvqZtiPKr",
    "TCACA_code_003_FAnt7lcmRT", "TCACA_code_036_lupO5WgNdG",
]

FAR_FUTURE_DAYS = 730
CYCLE_OVERRIDE_DAYS = 365
SUMMARY_PATH = "/billing/meter/get-user-resource-summary"


def _first(raw, keys):
    for k in keys:
        v = raw.get(k)
        if v not in (None, ""):
            return v
    return None


def _ts_ms(value):
    if value in (None, ""):
        return None
    s = str(value).strip()
    try:
        number = float(s)
        if not math.isfinite(number):
            return None
        return int(number * 1000 if 0 < abs(number) < 100_000_000_000 else number)
    except ValueError:
        pass
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return int(datetime.strptime(s, fmt).timestamp() * 1000)
        except ValueError:
            continue
    return None


def resolve_expire_at(pkg, now_ms):
    """单个套餐的到期毫秒时间戳；无法确定返回 None。"""
    deduction = _ts_ms(_first(pkg, ["DeductionEndTime", "deductionEndTime",
                                    "ExpiredTime", "expiredTime"]))
    cycle = _ts_ms(_first(pkg, ["CycleEndTime", "cycleEndTime"]))
    override = CYCLE_OVERRIDE_DAYS * 86400_000
    if deduction is not None and cycle is not None and deduction - cycle > override:
        expire = cycle
    else:
        expire = deduction if deduction is not None else cycle
    if expire is None:
        return None
    if expire - now_ms > FAR_FUTURE_DAYS * 86400_000:
        return None  # 长期有效占位值（如 2049）不当作到期
    return expire


def _auth_of(path):
    d = load_credential(path)
    auth = d.get("auth") or {}
    token = auth.get("accessToken")
    domain = account_domain(d)
    return token, domain


def _post_once(origin, token, path, body):
    req = urllib.request.Request(
        origin + path,
        data=json.dumps(body).encode(),
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "X-Client-Platform": "web",
            "Accept": "application/json, text/plain, */*",
            "Origin": origin,
            "X-Domain": urlsplit(origin).hostname,
            "Referer": origin + "/profile/plans-usage",
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 Chrome/131.0 Safari/537.36"),
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _international(origin):
    return urlsplit(origin).hostname in DOMAINS["intl"]


def _post(origin, token, path, body):
    """International billing: same origin, alternate path only on HTTP 404.

    See workbuddy-switch/variant.rs and credits.rs (GitHub国际站调研.md).
    Authentication, WAF and transport failures must remain failures.
    """
    try:
        return _post_once(origin, token, path, body)
    except urllib.error.HTTPError as error:
        if error.code != 404 or not _international(origin) or not path.startswith("/billing/"):
            raise
        error.close()
        return _post_once(origin, token, "/v2" + path, body)


def _response_data(response):
    """Accept domestic and intl data.Response.Data envelopes, reject errors."""
    value = response
    for _ in range(6):
        if not isinstance(value, dict):
            return None
        code = value.get("code")
        if code is not None and str(code).strip() not in ("0", "200"):
            return None
        if (value.get("Error") or value.get("error") or value.get("success") is False
                or value.get("ok") is False):
            return None
        if "Packages" in value or "Accounts" in value:
            return value
        child = next((value[k] for k in ("data", "Response", "Data")
                      if isinstance(value.get(k), dict)), None)
        if child is None:
            return value if value is not response else None
        value = child
    return None


def _rows(response, keys=("Packages", "Accounts")):
    data = _response_data(response)
    if data is not None:
        for key in keys:
            rows = data.get(key)
            if isinstance(rows, list) and all(isinstance(row, dict) for row in rows):
                return rows
    return None


def _capacity(package, kind):
    keys = {"remaining": ("CycleCapacityRemainPrecise", "CapacityRemainPrecise", "CycleRemainCapacity", "CycleCapacityRemain", "CapacityRemain"),
            "total": ("CycleCapacitySizePrecise", "CapacitySizePrecise", "CycleTotalCapacity", "CycleCapacitySize", "CapacitySize", "CapacityTotal")}[kind]
    values, precise = [], []
    for key in keys:
        if package.get(key) in (None, ""):
            continue
        number = float(package[key])
        if not math.isfinite(number) or number < 0:
            raise ValueError("Invalid resource capacity")
        if key.endswith("Precise"):
            precise.append(number)
        else:
            values.append(number)
    if not precise and not values:
        raise ValueError("Resource capacity missing")
    return max(precise or values)


def _fetch_tranches(cred_path, resource_records=None):
    """返回该凭据名下「还有余额且可排期」的积分包列表。

    每项 {rid, expiry_ms, remain}；长期有效（超 730 天占位）的包不参与排期。
    到期明细来自 free/paid-packages 两个明细接口（summary 不带时间字段）。
    """
    try:
        token, domain = _auth_of(cred_path)
    except (OSError, ValueError):
        return None
    if not token:
        return None
    origin = f"https://{domain}"
    today = date.today()
    try:
        # summary 不需要码表且返回全部套餐：先动态发现新活动的套餐码，
        # 避免未来新活动的码不在静态码表里导致漏查
        discovered = set()
        try:
            summary = _post(origin, token, SUMMARY_PATH, {})
            for pkg in _rows(summary) or []:
                code = pkg.get("PackageCode")
                if code:
                    discovered.add(code)
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
            error.close()
            discovered = set()
        codes = sorted(set(PACKAGE_CODES) | discovered)
        paid_set = sorted(set(PAID_CODES) | discovered)
        free = _post(origin, token, "/billing/meter/get-user-resource-free-packages",
                     {"PageNumber": 1, "PageSize": 200, "Status": [0, 3],
                      "SlicePeriodStartTime": f"{today} 00:00:00",
                      "SlicePeriodEndTime": f"{today} 23:59:59",
                      "PackageCodes": codes})
        paid = _post(origin, token, "/billing/meter/get-user-resource-paid-packages",
                     {"PageNumber": 1, "PageSize": 200, "Status": [0, 3],
                      "PackageCodes": paid_set, "NeedRenewInfo": True})
    except urllib.error.HTTPError as error:
        if error.code != 404 or not _international(origin):
            return None
        error.close()
        try:
            # Some international deployments expose the combined resource API.
            combined = _post(origin, token, "/billing/meter/get-user-resource", {})
            free, paid = combined, {"data": {"Accounts": []}}
        except Exception:
            return None
    except Exception:
        return None
    now_ms = int(time.time() * 1000)
    out = []
    for resp in (free, paid):
        rows = _rows(resp, ("Accounts", "Packages"))
        if rows is None:
            return None
        for pkg in rows:
            # CapacityRemain 是包级剩余（周期制包恒为 0），余额在 CycleCapacityRemain
            try:
                remain = _capacity(pkg, "remaining")
            except (TypeError, ValueError):
                return None
            ms = resolve_expire_at(pkg, now_ms)
            if resource_records is not None:
                try:
                    total = _capacity(pkg, "total")
                except (TypeError, ValueError):
                    total = None
                issued = _ts_ms(_first(pkg, ["CreateTime", "CreatedTime", "GrantTime", "IssueTime"]))
                cycle = str(pkg.get("ResourceCycleId") or pkg.get("CycleStartTime") or "")
                resource_records.append(reward_tracker.resource_record(pkg, remain, total, issued, ms, cycle))
            if remain <= 0:
                continue  # 只关心还没烧完的包
            if ms is None or ms <= now_ms:
                continue  # 长期有效，不参与到期排序
            out.append({
                "rid": pkg.get("ResourceId") or pkg.get("DealName") or "",
                "expiry_ms": ms,
                "remain": remain,
            })
    return out


def fetch_expiry(cred_path):
    """兼容入口：返回最早到期日 'YYYY-MM-DD' 或 None。"""
    tranches = _fetch_tranches(cred_path)
    if not tranches:
        return None
    return date.fromtimestamp(min(t["expiry_ms"] for t in tranches) / 1000).isoformat()


def load_cache():
    try:
        with open(CACHE_PATH, encoding="utf-8") as f:
            value = json.load(f)
            return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def save_cache(cache):
    atomic_json(CACHE_PATH, cache)


@state_locked("CACHE_PATH")
def refresh_cache(cred_files, force=False, active=()):
    """刷新到期明细缓存；TTL 内跳过。

    返回 {file: {"expires": 'YYYY-MM-DD'|None, "tranches": [...]}}，
    tranches 按到期升序，每项 {rid, expiry, expiry_ms, remain}。
    """
    cache = load_cache()
    now = time.time()
    changed = False
    for name in cred_files:
        if auth_health.blocked(BASE_DIR, name):
            continue
        entry = cache.get(name)
        if not force and isinstance(entry, dict):
            ttl = ACTIVE_CACHE_TTL if name in active else CACHE_TTL
            if now - entry.get("checkedAt", 0) < ttl:
                continue
            if now - entry.get("lastAttemptAt", 0) < RETRY_INTERVAL:
                continue
        path = None
        for sub in ("auths", "pool", ""):
            p = os.path.join(BASE_DIR, sub, name)
            if os.path.isfile(p):
                path = p
                break
        tranches = None
        resources = []
        is_intl = False
        if path:
            try:
                is_intl = account_edition(load_credential(path)) == "intl"
                tranches = _fetch_tranches(path, resource_records=resources)
            except Exception:
                tranches = None
        if is_intl:
            try:
                reward_tracker.observe(BASE_DIR, name, resources,
                                       successful=tranches is not None, checked_at=now)
            except OSError as error:
                print(f"[rewards] 明细记录失败：{type(error).__name__}", flush=True)
        # None = request failure; [] = successful query with no usable packages.
        if tranches is None:
            previous = dict(entry) if isinstance(entry, dict) else {
                "expires": None, "tranches": [], "checkedAt": 0}
            previous.update(lastAttemptAt=int(now),
                            source="stale-cache" if isinstance(entry, dict) else "unavailable")
            cache[name] = previous
            changed = True
            continue
        tranches.sort(key=lambda t: t["expiry_ms"])
        cache[name] = {
            "expires": (date.fromtimestamp(tranches[0]["expiry_ms"] / 1000).isoformat()
                        if tranches else None),
            "tranches": [{"rid": t["rid"],
                          "expiry": date.fromtimestamp(t["expiry_ms"] / 1000).isoformat(),
                          "expiry_ms": t["expiry_ms"],
                          "remain": t["remain"]} for t in tranches],
            "checkedAt": int(now),
            "lastAttemptAt": int(now),
            "source": "upstream",
        }
        changed = True
    if changed:
        save_cache(cache)
    return cache


QUOTA_CACHE_PATH = os.path.join(BASE_DIR, "quota-cache.json")
QUOTA_TTL = 600


def _load_quota_cache():
    try:
        with open(QUOTA_CACHE_PATH, encoding="utf-8") as f:
            value = json.load(f)
            return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def load_quota_cache():
    """公开读取额度缓存 {file: {nickname, total, remaining, ...}}。"""
    return _load_quota_cache()


def fetch_quota(cred_path):
    """查询一个凭据的额度与账号信息（官方 summary 接口，只读）。"""
    try:
        token, domain = _auth_of(cred_path)
        cred = load_credential(cred_path)
    except (OSError, ValueError):
        return None
    if not token:
        return None
    origin = f"https://{domain}"
    try:
        response = _post(origin, token, SUMMARY_PATH, {})
        rows = _rows(response)
        if rows is None and _international(origin) and _response_data(response) is not None:
            rows = _rows(_post(origin, token, "/billing/meter/get-user-resource", {}))
    except urllib.error.HTTPError as error:
        if error.code != 404 or not _international(origin):
            return None
        error.close()
        try:
            rows = _rows(_post(origin, token, "/billing/meter/get-user-resource", {}))
        except Exception:
            return None
    except Exception:
        return None
    if rows is None:
        return None
    total = remain = 0.0
    try:
        for pkg in rows:
            total += _capacity(pkg, "total")
            remain += _capacity(pkg, "remaining")
    except (TypeError, ValueError):
        return None
    account = cred.get("account") or {}
    auth = cred.get("auth") or {}
    return {
        "nickname": account.get("nickname") or "",
        "edition": account_edition(cred),
        "tokenExpiresAt": auth.get("expiresAt"),
        "total": round(total, 2),
        "remaining": round(remain, 2),
        "used": round(max(0.0, total - remain), 2),
        "checkedAt": int(time.time()),
    }


@state_locked("QUOTA_CACHE_PATH")
def refresh_quota_cache(cred_files, skip=()):
    """为不在 skip（启用集）里的凭据刷新额度缓存，TTL 内跳过。"""
    cache = _load_quota_cache()
    now = time.time()
    changed = False
    for name in cred_files:
        if auth_health.blocked(BASE_DIR, name):
            continue
        if name in skip:
            continue
        entry = cache.get(name)
        if isinstance(entry, dict) and now - entry.get("checkedAt", 0) < QUOTA_TTL:
            continue
        path = None
        for sub in ("auths", "pool", ""):
            p = os.path.join(BASE_DIR, sub, name)
            if os.path.isfile(p):
                path = p
                break
        info = fetch_quota(path) if path else None
        if info:
            cache[name] = info
            changed = True
    if changed:
        atomic_json(QUOTA_CACHE_PATH, cache)
    return cache
