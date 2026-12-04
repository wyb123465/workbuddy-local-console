"""猫猫旅行每日任务（成长中心，国内版专有）。

接口与状态机逆向自 LeiSureLyYrsc/WorkBuddy2oapi 的 upstream.py：
- 基址 https://copilot.tencent.com，路径前缀 /activity/growth/buddy/，
  请求头用网页控制台指纹（Bearer + X-Client-Platform: web + X-User-Id 等）；
- 状态机：info 无猫 → agreement+first 领养（+300 积分，有门槛，未达标当天跳过）
  → travel/status（idle 派出 4 小时 / traveling 等待 / arrived 领奖）
  → claim 领取到站奖励（reward_credit）→ 回到 idle 再派出；
- 每次调度周期只推进一步，由上游的 daily_limit_reached / 门槛错误兜底防刷；
- 为控制请求量，整个状态机限速：最快 5 分钟推进一次。

结果记录在 travel-state.json 供控制台展示。
"""
import json
import os
import time
import urllib.error
import urllib.request
from datetime import date
from state_store import atomic_json, state_locked
from account_site import load_credential, account_edition
import auth_health

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(BASE_DIR, "travel-state.json")
MIN_INTERVAL = 300  # 状态机最快 5 分钟推进一次

GROWTH_BASE_CN = "https://copilot.tencent.com"
WEB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
          "AppleWebKit/537.36 Chrome/131.0 Safari/537.36")


def _load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            value = json.load(f)
            return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(state):
    atomic_json(STATE_PATH, state)


def _request(method, path, token, uid, body=None):
    url = GROWTH_BASE_CN + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url, data=data,
        headers={
            "Authorization": "Bearer " + token,
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "X-Client-Platform": "web",
            "Origin": GROWTH_BASE_CN,
            "Referer": GROWTH_BASE_CN + "/profile/plans-usage",
            "X-User-Id": uid,
            "User-Agent": WEB_UA,
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            payload = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code == 401:
            e.close()
            raise auth_health.AuthenticationRequired("旅行接口授权过期")
        # 官方用 4xx 包业务结果，读出响应体交给上层按业务码判断
        try:
            payload = json.loads(e.read().decode("utf-8", "replace"))
        except (ValueError, OSError):
            raise RuntimeError(f"HTTP {e.code}")
    if isinstance(payload, dict) and payload.get("code") not in (0, 200, None):
        raise RuntimeError(payload.get("message") or payload.get("msg")
                           or f"code={payload.get('code')}")
    return payload.get("data") if isinstance(payload, dict) else payload


def _cred_of(path):
    d = load_credential(path)
    if account_edition(d) == "intl":
        return None  # 国际版无成长中心
    auth = d.get("auth") or {}
    account = d.get("account") or {}
    token = auth.get("accessToken")
    uid = account.get("uid") or ""
    if not token:
        return None
    return token, uid


def _locate(name):
    for sub in ("pool", "auths", ""):
        p = os.path.join(BASE_DIR, sub, name)
        if os.path.isfile(p):
            return p
    return None


def _advance(token, uid):
    """推进一趟状态机（单次只执行一个动作），返回 (action, message, reward)。"""
    info = _request("GET", "/activity/growth/buddy/info", token, uid)
    buddy = (info or {}).get("buddy")
    if not buddy or not isinstance(buddy, dict):
        try:
            _request("POST", "/activity/growth/buddy/agreement", token, uid,
                     {"agree": True})
            _request("POST", "/activity/growth/buddy/first", token, uid, {})
            return ("adopt", "领养成功（+300 积分）", 300)
        except RuntimeError as e:
            msg = str(e)
            if "first_buddy task not completed yet" in msg.lower():
                return ("skip", "领养门槛未达标，今日跳过", 0)
            return ("error", f"领养失败: {msg}", 0)
    st = _request("GET", "/activity/growth/buddy/travel/status", token, uid) or {}
    state = str(st.get("state") or "")
    if state == "idle":
        if st.get("daily_limit_reached"):
            return ("skip", "今日已派出，等待归来", 0)
        try:
            _request("POST", "/activity/growth/buddy/travel/depart", token, uid,
                     {"location_id": 4})
            return ("depart", "已派猫出门（古镇客栈）", 0)
        except RuntimeError as e:
            msg = str(e)
            if "first_buddy task not completed yet" in msg.lower():
                return ("skip", "派出条件未满足，今日跳过", 0)
            return ("error", f"派出失败: {msg}", 0)
    if state == "arrived":
        rid = int(st.get("record_id") or 0)
        try:
            data = _request("POST", "/activity/growth/buddy/travel/claim", token,
                            uid, {"record_id": rid}) or {}
        except RuntimeError as e:
            return ("error", f"领奖失败: {e}", 0)
        reward = int(data.get("reward_credit") or 0)
        return ("claim", f"已领取到站奖励 +{reward}", reward)
    if state == "traveling":
        return ("skip", "猫正在旅行中", 0)
    return ("skip", f"未知状态 {state!r}，跳过", 0)


@state_locked("STATE_PATH")
def run_cycle(files):
    """对每个账号推进一趟旅行状态机（限速 5 分钟）。返回状态字典。"""
    state = _load_state()
    now = time.time()
    if now - state.get("lastRunTs", 0) < MIN_INTERVAL:
        return state
    results = state.get("results") if isinstance(state.get("results"), dict) else {}
    for name in files:
        if auth_health.blocked(BASE_DIR, name):
            continue
        path = _locate(name)
        if not path:
            continue
        try:
            cred = _cred_of(path)
            if cred is None:
                results[name] = {"action": "skip", "message": "国际版或凭据无 token，跳过",
                                 "reward": 0, "at": int(now)}
                continue
            token, uid = cred
            action, message, reward = _advance(token, uid)
        except auth_health.AuthenticationRequired:
            auth_health.mark_unauthorized(BASE_DIR, name)
            action, message, reward = "error", "授权过期，等待续期或重新登录", 0
        except Exception as e:
            action, message, reward = "error", repr(e), 0
        results[name] = {"action": action, "message": message,
                         "reward": reward, "at": int(now)}
        print(f"[travel] {name}: {action} {message}", flush=True)
    state = {"lastRunTs": int(now), "date": date.today().isoformat(),
             "results": results}
    _save_state(state)
    return state
