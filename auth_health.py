"""Credential health and renewal for periodic Python jobs. No credentials in state."""
import hashlib
import json
from pathlib import Path
import time
import urllib.error
import urllib.request

from account_site import load_credential, account_domain, account_edition
from state_store import atomic_json, file_lock


class AuthenticationRequired(RuntimeError):
    pass


def fingerprint(credential):
    auth = credential.get("auth") or {}
    return hashlib.sha256(json.dumps(auth, sort_keys=True).encode()).hexdigest()


def load_state(base):
    try:
        data = json.loads((Path(base) / "auth-health-state.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def locate(base, name):
    if Path(name).name != name:
        return None
    return next((path for folder in ("auths", "pool", "")
                 if (path := Path(base) / folder / name).is_file()), None)


def status(base, name):
    path = locate(base, name)
    if path is None:
        return {}
    try:
        credential = load_credential(path)
    except (OSError, ValueError):
        return {"status": "invalid_file", "message": "凭据无法读取"}
    entry = load_state(base).get(name) or {}
    if entry.get("fingerprint") != fingerprint(credential):
        return {}
    return {key: entry.get(key) for key in ("status", "message", "checkedAt", "nextRetryAt")}


def blocked(base, name):
    return status(base, name).get("status") in ("needs_login", "retry_later")


def mark_unauthorized(base, name):
    path = locate(base, name)
    if path is None:
        return
    with file_lock(str(Path(base) / "auth-health.lock")):
        data = load_state(base)
        credential = load_credential(path)
        data[name] = {"fingerprint": fingerprint(credential), "status": "needs_refresh",
                      "message": "接口返回 401，下一轮尝试续期", "checkedAt": int(time.time())}
        atomic_json(Path(base) / "auth-health-state.json", data)


def refresh_request(credential):
    edition = account_edition(credential)
    domain = account_domain(credential)
    origin = "https://" + domain
    base = "https://www.workbuddy.ai" if edition == "intl" else "https://copilot.tencent.com"
    headers = {"X-Refresh-Token": (credential.get("auth") or {}).get("refreshToken", ""),
               "X-Auth-Refresh-Source": "workbuddy", "User-Agent": "CLI/2.143.1 CodeBuddy/2.143.1",
               "Origin": origin, "Referer": origin + "/", "X-Domain": domain,
               "Content-Type": "application/json", "Accept": "application/json, text/plain, */*",
               "X-Requested-With": "XMLHttpRequest",
               "X-Client-ID": "codebuddy-cli", "X-Client-Version": "2.143.1", "X-Product": "SaaS"}
    enterprise = (credential.get("account") or {}).get("enterpriseId")
    if enterprise:
        headers["X-Enterprise-Id"] = enterprise
    request = urllib.request.Request(base + "/v2/plugin/auth/token/refresh", headers=headers,
                                     method="POST")
    with urllib.request.urlopen(request, timeout=15) as response:
        payload = json.load(response)
    if not isinstance(payload, dict):
        raise ValueError("Invalid refresh response")
    if str(payload.get("code", 0)) in ("401", "403"):
        raise AuthenticationRequired("刷新授权失效，请重新登录")
    if str(payload.get("code", 0)) not in ("0", "200"):
        raise ValueError("Refresh rejected")
    result = payload.get("data", payload)
    if not isinstance(result, dict) or not isinstance(result.get("accessToken"), str) or not result["accessToken"]:
        raise ValueError("Refresh response is missing access token")
    return result


def maintain(base, files, now=None):
    """Renew before jobs run; a persistent rejection pauses until credentials change."""
    base = Path(base)
    now = int(time.time() if now is None else now)
    with file_lock(str(base / "auth-health.lock")):
        state = load_state(base)
        for name in files:
            path = locate(base, name)
            if path is None:
                continue
            try:
                credential = load_credential(path)
                signature = fingerprint(credential)
                old = state.get(name) or {}
                old = old if old.get("fingerprint") == signature else {}
                if old.get("status") == "needs_login":
                    continue
                if old.get("nextRetryAt", 0) > now:
                    continue
                auth = credential.get("auth") or {}
                expires = float(auth.get("expiresAt") or 0)
                if old.get("status") != "needs_refresh" and (not expires or expires > now + 900):
                    state[name] = {"fingerprint": signature, "status": "ready", "message": "凭据有效期检查通过", "checkedAt": now}
                    continue
                entry = {"fingerprint": signature, "checkedAt": now}
                if not auth.get("refreshToken"):
                    entry.update(status="needs_login", message="缺少刷新令牌，请重新登录")
                else:
                    try:
                        tokens = refresh_request(credential)
                        updated = json.loads(json.dumps(credential))
                        updated["auth"]["accessToken"] = tokens["accessToken"]
                        if tokens.get("refreshToken"):
                            updated["auth"]["refreshToken"] = tokens["refreshToken"]
                        if tokens.get("domain"):
                            updated["auth"]["domain"] = tokens["domain"]
                        account_domain(updated)  # reject cross-station response
                        lifetime = float(tokens.get("expiresIn") or 0)
                        if lifetime <= 0:
                            raise ValueError("Refresh response is missing a valid expiry")
                        updated["auth"]["expiresAt"] = now + lifetime
                        # Another writer (gateway) may have rotated credentials meanwhile.
                        current = locate(base, name)
                        if current is None or fingerprint(load_credential(current)) != signature:
                            continue
                        atomic_json(current, updated)
                        entry.update(fingerprint=fingerprint(updated), status="ready", message="令牌已自动续期")
                    except AuthenticationRequired:
                        entry.update(status="needs_login", message="刷新授权失效，请重新登录")
                    except urllib.error.HTTPError as error:
                        if error.code == 401:
                            entry.update(status="needs_login", message="刷新接口拒绝授权，请重新登录")
                        else:
                            entry.update(status="retry_later", message=f"续期接口 HTTP {error.code}，稍后重试", nextRetryAt=now + 1800)
                        error.close()
                    except (OSError, ValueError, TypeError):
                        entry.update(status="retry_later", message="续期暂未成功，30 分钟后重试", nextRetryAt=now + 1800)
                state[name] = entry
            except (OSError, ValueError, TypeError):
                continue
        atomic_json(base / "auth-health-state.json", state)
    return {name: status(base, name) for name in files}
