"""排队账号的每日自动签到。

网关只给加载池（auths/）里的账号签到；被调度器停用到 pool/ 的账号
网关看不见。本模块每天为排队账号补一次签到：
- 接口 POST /v2/billing/meter/daily-checkin（空 JSON 体），国内站 404 时
  回落无 v2 前缀路径；服务端幂等，重复提交返回「已签到」按成功处理
  （语义与 changexbc/workbuddy-switch 的 checkin.rs 一致）；
- 启用中的账号交给网关（09:00 定时 + 热加载补签），这里跳过；
- 结果记录在 checkin-state.json，按天归档，供控制台展示。
"""
import json
import os
import time
import urllib.error
import urllib.request
from datetime import date
from state_store import atomic_json, state_locked
from account_site import load_credential, account_edition, account_domain
import auth_health

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(BASE_DIR, "checkin-state.json")
RETRY_INTERVAL = 300


def _locate(name):
    for sub in ("pool", "auths", ""):
        p = os.path.join(BASE_DIR, sub, name)
        if os.path.isfile(p):
            return p
    return None


def _post(path, token, domain, uid):
    url = f"https://{domain}{path}"
    req = urllib.request.Request(
        url, data=b"{}",
        headers={
            "Authorization": "Bearer " + token,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-User-Id": uid,
            "X-Domain": domain,
            "User-Agent": "workbuddy-gateway/1.13.7",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def checkin(cred_path):
    """对单个凭据执行签到。返回 {ok, already, message}。"""
    try:
        cred = load_credential(cred_path)
    except (OSError, ValueError):
        return {"ok": False, "message": "凭据读取失败"}
    if account_edition(cred) == "intl":
        return {"ok": False, "skipped": True, "already": False,
                "message": "国际站不执行国内签到任务"}
    auth = cred.get("auth") or {}
    account = cred.get("account") or {}
    token = auth.get("accessToken")
    domain = account_domain(cred)
    uid = account.get("uid") or ""
    if not token:
        return {"ok": False, "message": "凭据中无 token"}
    last_err = "unknown"
    for path in ("/v2/billing/meter/daily-checkin",
                 "/billing/meter/daily-checkin"):
        resp = None
        try:
            resp = _post(path, token, domain, uid)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                auth_health.mark_unauthorized(BASE_DIR, os.path.basename(cred_path))
                e.close()
                return {"ok": False, "message": "授权过期，下一轮续期后重试"}
            # 官方用 HTTP 400/4xx 包装业务结果（如 code=10001 今日已签到），
            # 必须读出业务码判断，不能当传输失败
            try:
                resp = json.loads(e.read().decode("utf-8", "replace"))
            except (ValueError, OSError):
                last_err = f"HTTP {e.code}"
                continue
        except Exception as e:
            last_err = repr(e)
            continue
        if not isinstance(resp, dict):
            last_err = "签到接口响应格式无效"
            continue
        code = resp.get("code")
        msg = (resp.get("message") or resp.get("msg") or "").strip()
        if code in (0, 200):
            return {"ok": True, "already": False, "message": msg or "签到成功"}
        if "已签到" in msg or "repeat" in msg.lower():
            return {"ok": True, "already": True, "message": msg or "今日已签到"}
        last_err = msg or f"code={code}"
    return {"ok": False, "message": last_err}


@state_locked("STATE_PATH")
def run_daily(files, skip=()):
    """为未签到的排队账号执行当日签到；返回状态字典。"""
    today = date.today().isoformat()
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    if state.get("date") != today or not isinstance(state.get("results"), dict):
        state = {"date": today, "results": {}}
    changed = False
    for name in files:
        if auth_health.blocked(BASE_DIR, name):
            continue
        if name in skip:
            continue
        prev = state["results"].get(name)
        if prev and (prev.get("ok") or prev.get("already") or prev.get("skipped")):
            continue  # 今天已签成功，无需再签
        if prev and time.time() - prev.get("at", 0) < RETRY_INTERVAL:
            continue  # 失败后等待五分钟，避免每 30 秒重复提交
        path = _locate(name)
        try:
            res = checkin(path) if path else {"ok": False, "message": "凭据文件不存在"}
        except Exception as error:
            res = {"ok": False, "message": repr(error)}
        state["results"][name] = {
            "ok": bool(res.get("ok")),
            "already": bool(res.get("already")),
            "skipped": bool(res.get("skipped")),
            "message": res.get("message") or "",
            "at": int(time.time()),
        }
        changed = True
        outcome = "不适用" if res.get("skipped") else "已签到" if res.get("ok") else "失败"
        print(f"[checkin] {name}: {outcome}"
              f"{'（幂等）' if res.get('already') else ''} {res.get('message') or ''}",
              flush=True)
    if changed:
        atomic_json(STATE_PATH, state)
    return state
