"""Background service control for this project only (Windows, stdlib).

Process ownership is PID + creation time + executable, not just a process name.
Command lines containing credentials are never saved or returned to the browser.
"""
import argparse
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
import webbrowser
import service_shutdown

from state_store import atomic_json, file_lock

SERVICES = {"gateway": {"label": "模型网关", "port": 8317},
            "scheduler": {"label": "账号调度器", "port": None},
            "dashboard": {"label": "网页控制台", "port": 8318}}
LOGS = {name: f"background-{name}.log" for name in SERVICES}
LOGS["manager"] = "manager.log"
ROOT = Path(__file__).resolve().parent
_CHILD_PROCESSES = {}


class ServiceError(RuntimeError):
    pass


def canonical(path):
    return os.path.normcase(os.path.abspath(path))


def hidden_flags():
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def windows_tool(name):
    system = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    return str(system / "WindowsPowerShell" / "v1.0" / "powershell.exe" if name == "powershell.exe" else system / name)


class WindowsProcesses:
    def __init__(self):
        if os.name != "nt":
            raise ServiceError("此后台管理器目前支持 Windows")
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel.OpenProcess.restype = wintypes.HANDLE
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        self.kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                        wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        self.kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        self.kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self.kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self.kernel.WaitForSingleObject.restype = wintypes.DWORD

    def _info(self, handle, pid):
        code = wintypes.DWORD()
        if not self.kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:
            return None
        times = [wintypes.FILETIME() for _ in range(4)]
        if not self.kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in times)):
            return None
        buffer = ctypes.create_unicode_buffer(32768)
        length = wintypes.DWORD(len(buffer))
        if not self.kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(length)):
            return None
        return {"pid": int(pid), "created": (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime,
                "executable": canonical(buffer.value)}

    def info(self, pid):
        handle = self.kernel.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return None
        try:
            return self._info(handle, pid)
        finally:
            self.kernel.CloseHandle(handle)

    def stop(self, expected):
        # Keep the verified handle open through termination to avoid PID reuse races.
        handle = self.kernel.OpenProcess(0x1000 | 0x100000 | 1, False, int(expected["pid"]))
        if not handle:
            if self.info(expected["pid"]) is None:
                return
            raise ServiceError("无法取得该服务的停止权限")
        try:
            current = self._info(handle, expected["pid"])
            if current is None:
                return
            if not same_process(current, expected):
                raise ServiceError("进程身份已改变，已取消停止操作")
            if not self.kernel.TerminateProcess(handle, 0):
                raise ctypes.WinError(ctypes.get_last_error())
            if self.kernel.WaitForSingleObject(handle, 5000) != 0:
                raise ServiceError("服务尚未完成退出，请稍后检查")
            child = _CHILD_PROCESSES.pop(expected["pid"], None)
            if child is not None:
                child.wait(timeout=1)
        finally:
            self.kernel.CloseHandle(handle)

    def start(self, command, cwd, log_path):
        environment = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
        with open(log_path, "ab", buffering=0) as output:
            child = subprocess.Popen(command, cwd=cwd, env=environment, stdin=subprocess.DEVNULL,
                                     stdout=output, stderr=subprocess.STDOUT,
                                     creationflags=hidden_flags())
        for pid, previous in list(_CHILD_PROCESSES.items()):
            if previous.poll() is not None:
                _CHILD_PROCESSES.pop(pid, None)
        _CHILD_PROCESSES[child.pid] = child
        info = self.info(child.pid)
        if info is None:
            raise ServiceError("服务启动后已退出，请查看日志")
        return info

    def port_owner(self, port):
        result = subprocess.run([windows_tool("netstat.exe"), "-ano", "-p", "tcp"], capture_output=True,
                                text=True, errors="replace", timeout=10, creationflags=hidden_flags())
        for line in result.stdout.splitlines():
            parts = line.split()
            if (len(parts) >= 5 and parts[0] == "TCP" and parts[3] == "LISTENING"
                    and parts[1].rsplit(":", 1)[-1] == str(port)):
                return int(parts[-1])
        return None

    def ready(self, port):
        with socket.socket() as connection:
            connection.settimeout(0.1)
            return connection.connect_ex(("127.0.0.1", port)) == 0

    def arguments(self, pid):
        # Used only to identify a pre-existing instance before adopting it.
        query = ("[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new(); "
                 f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine")
        try:
            result = subprocess.run([windows_tool("powershell.exe"), "-NoProfile", "-NonInteractive", "-Command", query],
                                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                                    timeout=10, creationflags=hidden_flags())
        except (OSError, subprocess.SubprocessError):
            return []
        if not result.stdout.strip():
            return []
        shell = ctypes.WinDLL("shell32", use_last_error=True)
        shell.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
        shell.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
        count = ctypes.c_int()
        arguments = shell.CommandLineToArgvW(result.stdout.strip(), ctypes.byref(count))
        if not arguments:
            return []
        try:
            return [arguments[index] for index in range(count.value)]
        finally:
            self.kernel.LocalFree.argtypes = [wintypes.HLOCAL]
            self.kernel.LocalFree(ctypes.cast(arguments, wintypes.HLOCAL))


def same_process(current, expected):
    return bool(current and current.get("pid") == expected.get("pid")
                and current.get("created") == expected.get("created")
                and canonical(current.get("executable", "")) == canonical(expected.get("executable", "")))


class ServiceManager:
    def __init__(self, base_dir=ROOT, backend=None):
        self.base = Path(base_dir).resolve()
        self.backend = backend or WindowsProcesses()
        self.state_path = self.base / "services-state.json"
        self.logs = self.base / "logs"
        self.logs.mkdir(exist_ok=True)

    def read(self):
        try:
            value = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(value, dict) and isinstance(value.get("services"), dict):
                return value
        except (OSError, ValueError):
            pass
        return {"schema": 1, "services": {}}

    def secret(self):
        try:
            return next((line.strip() for line in (self.base / "apikey.txt").read_text(encoding="utf-8-sig").splitlines() if line.strip()), "")
        except OSError:
            return ""

    def sanitize(self, text):
        key = self.secret()
        if key:
            text = text.replace(key, "[REDACTED]")
        text = re.sub(r"(?i)(bearer\s+)[^\s\"']+", r"\1[REDACTED]", text)
        text = re.sub(r"(?i)((?:access[_-]?token|refresh[_-]?token|api[_-]?key)[\"']?\s*[:=]\s*[\"']?)[^\s,\"'}]+", r"\1[REDACTED]", text)
        text = re.sub(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", "[REDACTED]", text)
        return text

    def python(self):
        executable = Path(sys.executable)
        console = executable.with_name("python.exe")
        return str(console if console.is_file() else executable)

    def command(self, service):
        if service == "gateway":
            key = self.secret()
            if not key:
                raise ServiceError("apikey.txt 缺失或为空，请先配置网关密钥")
            executable = self.base / "workbuddy-gateway.exe"
            if not executable.is_file():
                raise ServiceError("workbuddy-gateway.exe 不存在")
            (self.base / "auths").mkdir(exist_ok=True)
            return [str(executable), "serve", "-addr", "127.0.0.1", "-port", "8317",
                    "-auth-dir", str(self.base / "auths"), "-api-key", key]
        if service in ("dashboard", "scheduler"):
            return [self.python(), "-u", str(self.base / (service + ".py"))]
        raise ServiceError("未知服务")

    def matches_project(self, service, info):
        arguments = self.backend.arguments(info["pid"])
        if service == "gateway":
            if canonical(info["executable"]) != canonical(self.base / "workbuddy-gateway.exe"):
                return False
            try:
                return canonical(arguments[arguments.index("-auth-dir") + 1]) == canonical(self.base / "auths")
            except (ValueError, IndexError):
                return False
        expected = canonical(self.base / (service + ".py"))
        python_parent = canonical(Path(self.python()).parent)
        return (Path(info["executable"]).name.lower() in ("python.exe", "pythonw.exe")
                and canonical(Path(info["executable"]).parent) == python_parent
                and any(canonical(argument) == expected for argument in arguments[1:] if argument))

    def _running(self, record):
        return bool(record and same_process(self.backend.info(record.get("pid", 0)), record))

    def status(self):
        state = self.read()
        result = []
        for name, spec in SERVICES.items():
            record = state["services"].get(name) or {}
            running = self._running(record)
            ready = False
            if spec["port"]:
                ready = self.backend.ready(spec["port"])
            elif not running and (self.base / "scheduler.lock").exists():
                try:
                    with file_lock(str(self.base / "scheduler.lock"), timeout=0):
                        pass
                except TimeoutError:
                    ready = True
            result.append({"id": name, "label": spec["label"], "port": spec["port"],
                           "state": "running" if running else "external" if ready else "stopped",
                           "ready": ready or (running and spec["port"] is None),
                           "pid": record.get("pid") if running else None,
                           "managed": running, "startedAt": record.get("startedAt") if running else None,
                           "error": self.sanitize(record.get("error") or "")})
        return {"services": result, "lastOperation": state.get("lastOperation"),
                "lastError": self.sanitize(state.get("lastError") or "")}

    def _start(self, name, state):
        record = state["services"].get(name) or {}
        if self._running(record):
            return
        port = SERVICES[name]["port"]
        if port:
            owner = self.backend.port_owner(port)
            if owner:
                info = self.backend.info(owner)
                if not info or not self.matches_project(name, info):
                    raise ServiceError(f"端口 {port} 被其他程序占用，未接管该进程")
                state["services"][name] = dict(info, startedAt=int(time.time()), adopted=True)
                return
        elif name == "scheduler":
            try:
                with file_lock(str(self.base / "scheduler.lock"), timeout=0):
                    pass
            except TimeoutError:
                raise ServiceError("已有旧调度器运行，请先关闭旧调度器窗口，再从此处启动")
        path = self.logs / LOGS[name]
        if path.exists() and path.stat().st_size > 5 * 1024 * 1024:
            os.replace(path, path.with_suffix(".previous.log"))
        info = self.backend.start(self.command(name), str(self.base), str(path))
        state["services"][name] = dict(info, startedAt=int(time.time()))

    def _stop(self, name, state):
        record = state["services"].get(name) or {}
        if not record.get("pid"):
            record = {}
        if not record:
            # Adopt only an instance whose executable and full script path match.
            port = SERVICES[name]["port"]
            owner = self.backend.port_owner(port) if port else None
            if owner:
                info = self.backend.info(owner)
                if not info or not self.matches_project(name, info):
                    raise ServiceError("检测到非本项目服务，未执行停止")
                record = info
        if record:
            current = self.backend.info(record["pid"])
            if current and not same_process(current, record):
                raise ServiceError("进程身份发生变化，未执行停止")
            if current:
                if name in ("scheduler", "dashboard"):
                    service_shutdown.request(self.base, name, record["pid"])
                    for _ in range(20):
                        if not same_process(self.backend.info(record["pid"]), record):
                            break
                        time.sleep(0.1)
                    if not self.backend.info(record["pid"]):
                        state["services"].pop(name, None)
                        return
                self.backend.stop(record)
        state["services"].pop(name, None)

    def control(self, action, service):
        if action not in ("start", "stop", "restart") or service not in (*SERVICES, "all"):
            raise ServiceError("未知服务或操作")
        with file_lock(str(self.base / "services.lock")):
            state = self.read()
            errors = []
            targets = [service] if service != "all" else ["dashboard", "scheduler", "gateway"]
            if action in ("stop", "restart"):
                for name in (targets if service != "all" else ["scheduler", "gateway", "dashboard"]):
                    try:
                        self._stop(name, state)
                    except (OSError, ServiceError) as error:
                        errors.append(f"{SERVICES[name]['label']}：{self.sanitize(str(error))}")
            if action in ("start", "restart"):
                for name in targets:
                    try:
                        self._start(name, state)
                    except (OSError, ServiceError) as error:
                        message = self.sanitize(str(error))
                        state["services"].setdefault(name, {})["error"] = message
                        errors.append(f"{SERVICES[name]['label']}：{message}")
            state["lastOperation"] = {"action": action, "service": service, "at": int(time.time())}
            state["lastError"] = "；".join(errors)
            atomic_json(self.state_path, state)
        return self.status()

    def dispatch(self, action, service):
        if action not in ("start", "stop", "restart") or service not in (*SERVICES, "all"):
            raise ServiceError("未知服务或操作")
        command = [self.python(), "-u", str(self.base / "service_manager.py"),
                   "--action", action, "--service", service, "--delay", "0.5"]
        return self.backend.start(command, str(self.base), str(self.logs / LOGS["manager"]))

    def log_tail(self, service):
        if service not in LOGS:
            raise ServiceError("未知日志")
        path = self.logs / LOGS[service]
        try:
            with open(path, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                handle.seek(max(0, handle.tell() - 65536))
                data = handle.read(65536).decode("utf-8", "replace")
        except FileNotFoundError:
            data = "暂无后台日志。由旧入口启动的服务会在下次后台启动后写入此日志。"
        return {"service": service, "text": self.sanitize("\n".join(data.splitlines()[-200:]))}


def main(argv=None):
    parser = argparse.ArgumentParser(description="WorkBuddy background services")
    parser.add_argument("--action", choices=("start", "stop", "restart", "status"), default="start")
    parser.add_argument("--service", choices=(*SERVICES, "all"), default="all")
    parser.add_argument("--open", action="store_true")
    parser.add_argument("--delay", type=float, default=0, help=argparse.SUPPRESS)
    arguments = parser.parse_args(argv)
    manager = ServiceManager()
    try:
        time.sleep(max(0, min(arguments.delay, 2)))
        result = manager.status() if arguments.action == "status" else manager.control(arguments.action, arguments.service)
        with open(manager.logs / LOGS["manager"], "a", encoding="utf-8") as output:
            output.write(json.dumps(result, ensure_ascii=False) + "\n")
        if arguments.open:
            for _ in range(30):
                with socket.socket() as connection:
                    connection.settimeout(0.1)
                    if connection.connect_ex(("127.0.0.1", 8318)) == 0:
                        webbrowser.open("http://127.0.0.1:8318", new=2)
                        break
                time.sleep(0.2)
        return 1 if result.get("lastError") else 0
    except Exception as error:
        with open(manager.logs / LOGS["manager"], "a", encoding="utf-8") as output:
            output.write(manager.sanitize(str(error)) + "\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
