"""WorkBuddy 本地控制台：读取网关状态快照与模型缓存，提供单页 Web 界面。

零第三方依赖（仅 Python 标准库），只监听 127.0.0.1。
页面里的聊天功能由本地控制台后端转发到网关 8317，API key 不下发到浏览器。
"""
import json
import math
import os
import urllib.error
import urllib.request
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.client import HTTPException
from urllib.parse import urlsplit, parse_qs
from state_store import atomic_json, file_lock
from account_site import safe_metadata, duplicate_accounts, credential_paths
import reward_tracker
import auth_health
import service_shutdown
from service_manager import ServiceManager, ServiceError

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PORT = 8318
GATEWAY = "http://127.0.0.1:8317"
CHAT_PATH = "/api/chat"
MAX_BODY_BYTES = 8 * 1024 * 1024
UPSTREAM_TIMEOUT_SECONDS = 300


def load_json(name, default):
    try:
        with open(os.path.join(BASE_DIR, name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def read_api_key():
    try:
        with open(os.path.join(BASE_DIR, "apikey.txt"), encoding="utf-8") as f:
            for line in f:
                value = line.strip()
                if value:
                    return value
    except OSError:
        pass
    return ""


def check_gateway():
    try:
        with urllib.request.urlopen(GATEWAY + "/health", timeout=2) as r:
            return json.load(r)
    except Exception as e:
        return {"status": "down", "error": str(e)}


def aggregate_model_states(accounts):
    states = {}
    for account in accounts or []:
        account_name = (
            account.get("path")
            or account.get("nickname")
            or account.get("uid")
            or "unknown-account"
        )
        for model_id, state in (account.get("modelStates") or {}).items():
            states.setdefault(model_id, {})[account_name] = state
    return states


def load_schedule():
    try:
        with open(os.path.join(BASE_DIR, "accounts.json"), encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = {}
    accounts = cfg.get("accounts")
    if not isinstance(accounts, list):
        accounts = []
    return {
        "activeCount": cfg.get("activeCount", 1),
        "accounts": [a for a in accounts if isinstance(a, dict)],
        "authDir": sorted(_list_dir("auths")),
        "poolDir": sorted(_list_dir("pool")),
        "accountSites": {name: credential_metadata(name).get("edition")
                         for name in _list_dir("auths") + _list_dir("pool")},
        "state": load_json("scheduler-state.json", None),
        "autoExpires": load_json("expiry-cache.json", {}),
        "checkin": load_json("checkin-state.json", None),
        "travel": load_json("travel-state.json", None),
    }


def _list_dir(name):
    try:
        return [n for n in os.listdir(os.path.join(BASE_DIR, name))
                if n.endswith(".json") and n != "workbuddy-status.json"]
    except OSError:
        return []


def credential_metadata(name):
    if not name or os.path.basename(name) != name:
        return {}
    for folder in ("auths", "pool", ""):
        try:
            return safe_metadata(os.path.join(BASE_DIR, folder, name))
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return {}


def normalize_quota(account):
    """v1.13.7 snapshots omit quotaUsed; derive it from valid total/remaining."""
    def number(value):
        if isinstance(value, bool) or value is None:
            return None
        try:
            value = float(value)
        except (TypeError, ValueError):
            return None
        return value if math.isfinite(value) and value >= 0 else None
    total, remaining, used = (number(account.get(key)) for key in
                              ("quotaTotal", "quotaRemaining", "quotaUsed"))
    if used is None and total is not None and remaining is not None:
        used = max(0.0, total - remaining)
    account.update(quotaTotal=total, quotaRemaining=remaining, quotaUsed=used)
    return account


def international_accounts():
    accounts = {}
    for path in credential_paths(BASE_DIR):
        try:
            metadata = safe_metadata(path)
        except (OSError, ValueError):
            continue
        if metadata.get("edition") == "intl":
            accounts.setdefault(path.name, metadata)
    return accounts


def build_rewards_data():
    state = reward_tracker.read_state(BASE_DIR)
    accounts = []
    for name, metadata in international_accounts().items():
        accounts.append({"file": name, "nickname": metadata.get("nickname") or name,
                         **reward_tracker.account_view(state["accounts"].get(name))})
    return {"ruleUrl": reward_tracker.RULE_URL, "freeCredits": 30, "proCredits": 50,
            "accounts": accounts}


def build_data():
    status = load_json("workbuddy-status.json", {})
    cache = load_json("wb-models-cache.json", {})

    # 合并模型元数据：状态快照(倍率/统计) + 目录缓存(名称/上下文长度)
    catalog = {}
    for _site, entries in (cache.get("catalogs") or {}).items():
        for m in entries or []:
            cur = catalog.setdefault(m.get("id"), {})
            for k in ("name", "maxInputTokens", "maxOutputTokens", "multiplier"):
                if m.get(k) is not None:
                    cur[k] = m[k]

    accounts = status.get("accounts") or []
    model_states = aggregate_model_states(accounts)

    # 排队中的账号网关不加载、状态快照里没有：用调度器的额度缓存补齐展示
    schedule = load_schedule()
    qcache = load_json("quota-cache.json", {})
    for account in accounts:
        name = os.path.basename(account.get("path") or "")
        metadata = credential_metadata(name)
        account["edition"] = metadata.get("edition") or account.get("edition") or "cn"
        if name in schedule["poolDir"] and name not in schedule["authDir"]:
            account["state"] = "parked"
    active_names = {os.path.basename(a.get("path") or "") for a in accounts}
    for name in sorted(set(schedule["poolDir"] + schedule["authDir"])):
        if name in active_names:
            continue
        q = qcache.get(name) or {}
        metadata = credential_metadata(name)
        accounts.append({
            "path": name,
            "nickname": metadata.get("nickname") or q.get("nickname") or name,
            "edition": metadata.get("edition") or q.get("edition") or "cn",
            "state": "parked" if name in schedule["poolDir"] else "pending",
            "quotaKnown": q.get("total") is not None,
            "quotaTotal": q.get("total"),
            "quotaRemaining": q.get("remaining"),
            "quotaUsed": q.get("used"),
            "planLabel": q.get("planLabel") or "排队中",
            "isPaidUser": False,
            "tokenExpiresAt": metadata.get("tokenExpiresAt") or q.get("tokenExpiresAt"),
            "freeModels": "-",
        })

    models = []
    for m in status.get("models") or []:
        item = dict(m)
        item.update({k: v for k, v in catalog.get(m.get("id"), {}).items()
                     if k not in item or item.get(k) in (None, "-")})
        item["modelStates"] = model_states.get(m.get("id"), {})
        models.append(item)

    duplicates = duplicate_accounts(BASE_DIR)
    for account in accounts:
        normalize_quota(account)
        name = os.path.basename(account.get("path") or "")
        account["authHealth"] = auth_health.status(BASE_DIR, name)
        if account["authHealth"].get("status") == "needs_login":
            account["state"] = "invalid"
        if name in duplicates:
            account["duplicateOf"] = duplicates[name]

    return {
        "updatedAt": status.get("updatedAt"),
        "health": check_gateway(),
        "accounts": accounts,
        "models": models,
        "chatUrl": CHAT_PATH,
        "schedule": schedule,
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _service_request_allowed(self, mutate=False):
        try:
            host = urlsplit("http://" + self.headers.get("Host", ""))
            if host.hostname not in ("127.0.0.1", "localhost") or host.port != self.server.server_port:
                return False
            origin = self.headers.get("Origin")
            if origin:
                parsed = urlsplit(origin)
                if parsed.scheme != "http" or parsed.netloc.lower() != host.netloc.lower():
                    return False
        except ValueError:
            return False
        return not mutate or self.headers.get("X-WorkBuddy-Control") == "1"

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; connect-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "base-uri 'none'; frame-ancestors 'none'",
        )
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8")

    def _handle_schedule_save(self):
        import re
        body = self._read_request_body()
        if body is None:
            return
        try:
            payload = json.loads(body)
        except (TypeError, ValueError):
            self._send_json(400, {"error": {"message": "invalid JSON"}})
            return
        entries = payload.get("accounts") if isinstance(payload, dict) else None
        if not isinstance(entries, list):
            self._send_json(400, {"error": {"message": "accounts list required"}})
            return
        cleaned = []
        for e in entries:
            if not isinstance(e, dict):
                continue
            name = str(e.get("file") or "")
            if not re.fullmatch(r"workbuddy[\w-]*\.json", name) or name == "workbuddy-status.json":
                continue
            expires = str(e.get("expires") or "").strip()
            if expires:
                try:
                    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", expires):
                        raise ValueError
                    date.fromisoformat(expires)
                except ValueError:
                    self._send_json(400, {"error": {"message": f"请填写有效日期 YYYY-MM-DD：{name}"}})
                    return
            cleaned.append({"file": name, "expires": expires})
        active_count = payload.get("activeCount", 1)
        try:
            count = max(1, int(active_count))
        except (TypeError, ValueError):
            count = 1
        config_path = os.path.join(BASE_DIR, "accounts.json")
        with file_lock(config_path + ".lock"):
            existing = load_schedule()["accounts"]
            submitted = {a["file"] for a in cleaned}
            merged = cleaned + [a for a in existing if a.get("file") not in submitted]
            atomic_json(config_path, {"activeCount": count, "accounts": merged})
        self._send_json(200, {"ok": True, "saved": len(merged)})

    def _read_request_body(self):
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length) if raw_length is not None else -1
        except ValueError:
            length = -1
        if length < 0:
            self.close_connection = True
            self._send_json(411, {"error": {"message": "Content-Length required"}})
            return None
        if length > MAX_BODY_BYTES:
            self.close_connection = True
            self._send_json(413, {"error": {"message": "request body too large"}})
            return None
        body = self.rfile.read(length)
        if len(body) != length:
            self._send_json(400, {"error": {"message": "incomplete request body"}})
            return None
        return body

    def do_GET(self):
        parsed = urlsplit(self.path)
        if parsed.path in ("/api/services", "/api/services/logs"):
            if not self._service_request_allowed():
                self._send_json(403, {"error": {"message": "请从本机控制台访问服务管理"}})
                return
            try:
                manager = ServiceManager(BASE_DIR)
                if parsed.path.endswith("/logs"):
                    service = parse_qs(parsed.query).get("service", ["manager"])[0]
                    self._send_json(200, manager.log_tail(service))
                else:
                    self._send_json(200, manager.status())
            except (ServiceError, OSError) as error:
                self._send_json(400, {"error": {"message": str(error)}})
            return
        if self.path in ("/", "/index.html"):
            try:
                with open(os.path.join(BASE_DIR, "dashboard.html"), "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except OSError:
                self._send(404, b"dashboard not found", "text/plain; charset=utf-8")
        elif self.path == "/api/data":
            self._send_json(200, build_data())
        elif self.path == "/api/rewards":
            self._send_json(200, build_rewards_data())
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self):
        if self.path == "/api/services/action":
            if not self._service_request_allowed(mutate=True):
                self.close_connection = True
                self._send_json(403, {"error": {"message": "请使用本机控制台的服务按钮"}})
                return
            body = self._read_request_body()
            if body is None:
                return
            try:
                payload = json.loads(body)
                if not isinstance(payload, dict):
                    raise ValueError
                action, service = payload.get("action"), payload.get("service")
                if action not in ("start", "stop", "restart") or service not in ("gateway", "scheduler", "dashboard", "all"):
                    raise ValueError
            except (TypeError, ValueError):
                self._send_json(400, {"error": {"message": "无效的服务操作"}})
                return
            manager = ServiceManager(BASE_DIR)
            try:
                if action in ("stop", "restart") and service in ("dashboard", "all"):
                    manager.dispatch(action, service)
                    self._send_json(202, {"accepted": True, "closing": action == "stop",
                                          "restarting": action == "restart"})
                else:
                    self._send_json(200, manager.control(action, service))
            except (ServiceError, OSError) as error:
                self._send_json(400, {"error": {"message": manager.sanitize(str(error))}})
            return
        if self.path in ("/api/rewards/refresh", "/api/rewards/mark"):
            body = self._read_request_body()
            if body is None:
                return
            try:
                payload = json.loads(body)
                if not isinstance(payload, dict):
                    raise ValueError
            except (TypeError, ValueError):
                self._send_json(400, {"error": {"message": "JSON object required"}})
                return
            accounts = international_accounts()
            if self.path.endswith("/mark"):
                filename = payload.get("file")
                if not isinstance(filename, str) or filename not in accounts:
                    self._send_json(400, {"error": {"message": "请选择现有的国际账号"}})
                    return
                reward_tracker.mark_client_usage(BASE_DIR, filename)
            else:
                import credit_expiry
                # Billing reads only; never sends chat/activity or claims credits.
                credit_expiry.refresh_cache(list(accounts), force=True, active=set(accounts))
            self._send_json(200, build_rewards_data())
            return
        if self.path == "/api/schedule":
            self._handle_schedule_save()
            return
        if self.path != CHAT_PATH:
            self._send(404, b"not found", "text/plain")
            return

        body = self._read_request_body()
        if body is None:
            return
        try:
            payload = json.loads(body)
        except (TypeError, ValueError):
            self._send_json(400, {"error": {"message": "invalid JSON"}})
            return
        if not isinstance(payload, dict):
            self._send_json(400, {"error": {"message": "JSON object required"}})
            return
        if not isinstance(payload.get("model"), str) or not payload["model"].strip():
            self._send_json(400, {"error": {"message": "model is required"}})
            return
        if not isinstance(payload.get("messages"), list) or not payload["messages"]:
            self._send_json(400, {"error": {"message": "messages is required"}})
            return

        api_key = read_api_key()
        if not api_key:
            self._send_json(503, {"error": {"message": "gateway API key is not configured"}})
            return

        request = urllib.request.Request(
            GATEWAY + "/v1/chat/completions",
            data=body,
            headers={
                "Accept": "text/event-stream, application/json",
                "Authorization": "Bearer " + api_key,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        response_started = False
        try:
            with urllib.request.urlopen(
                request, timeout=UPSTREAM_TIMEOUT_SECONDS
            ) as upstream:
                self.send_response(upstream.status)
                self.send_header(
                    "Content-Type",
                    upstream.headers.get(
                        "Content-Type", "application/octet-stream"
                    ),
                )
                for header in (
                    "Cache-Control",
                    "X-Request-ID",
                    "X-Trace-ID",
                    "X-Model-Source",
                ):
                    value = upstream.headers.get(header)
                    if value:
                        self.send_header(header, value)
                self.send_header("Connection", "close")
                self.send_header(
                    "Content-Security-Policy", "default-src 'none'"
                )
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                response_started = True
                try:
                    # HTTPResponse.read(n) waits to fill n bytes; read1 returns
                    # the currently available chunk, preserving SSE latency.
                    read_chunk = getattr(upstream, "read1", upstream.read)
                    while True:
                        chunk = read_chunk(64 * 1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    # 客户端中断（点了停止或关页面）：停止转发即可，
                    # 不打印堆栈；上游连接随响应对象关闭一并释放。
                    pass
        except urllib.error.HTTPError as error:
            error_body = error.read(MAX_BODY_BYTES)
            self._send(error.code, error_body, error.headers.get(
                "Content-Type", "application/json; charset=utf-8"
            ))
        except (urllib.error.URLError, TimeoutError, OSError, HTTPException):
            if response_started:
                # Headers have already been sent. Close the incomplete stream;
                # a second HTTP response would corrupt the SSE payload.
                self.close_connection = True
            else:
                self._send_json(
                    502, {"error": {"message": "gateway is unavailable"}}
                )

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    try:
        ThreadingHTTPServer.allow_reuse_address = True
        ThreadingHTTPServer.daemon_threads = True
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        print(f"[!] 端口 {PORT} 已被占用——控制台可能已在运行，直接访问 http://127.0.0.1:{PORT}")
        raise SystemExit(0)
    print(f"WorkBuddy 控制台: http://127.0.0.1:{PORT}  (Ctrl+C 退出)")
    server.timeout = 0.5
    try:
        while not service_shutdown.requested(BASE_DIR, "dashboard"):
            server.handle_request()
    finally:
        server.server_close()
