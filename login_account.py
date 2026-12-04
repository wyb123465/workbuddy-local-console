"""Interactive gateway login, then queue a new credential for global scheduling."""
import argparse
import os
import re
from pathlib import Path
import secrets
import subprocess
import tempfile
import webbrowser
import time
import auth_health
from urllib.parse import urlsplit
from datetime import datetime

from account_site import load_credential, account_edition, find_existing_account, DOMAINS
from state_store import file_lock, atomic_json

BASE_DIR = Path(__file__).resolve().parent


class DuplicateAccountError(RuntimeError):
    pass


def login_command(executable, edition, output):
    command = [str(executable), "login"]
    if edition == "intl":
        command.append("-intl")
    return command + ["-auth", str(output)]


def international_login_url(line):
    """Use the upstream URL unchanged, including its session state."""
    for url in re.findall(r'https://[^\s<>"\']+', line):
        try:
            parsed = urlsplit(url)
            if (parsed.hostname in DOMAINS["intl"] and parsed.port in (None, 443)
                    and not parsed.username and not parsed.password):
                return url
        except ValueError:
            continue
    return None


def run_gateway_login(command, cwd, edition, open_browser=True):
    if edition != "intl":
        return subprocess.run(command, cwd=cwd)
    print("国际站请在电脑浏览器完成登录，使用邮箱或页面提供的其他登录方式。", flush=True)
    print("添加另一个账号时，请先在网页退出或切换账号，避免自动沿用当前登录状态。", flush=True)
    print("请勿使用微信扫描终端二维码；微信内置浏览器可能进入错误的登录流程。", flush=True)
    browser_attempted = False
    with subprocess.Popen(command, cwd=cwd, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                          errors="replace", bufsize=1) as process:
        try:
            for line in process.stdout:
                # The old gateway renders an ASCII QR code even for intl login.
                # Keep the original URL and diagnostics, remove scan guidance.
                if any("\u2580" <= char <= "\u259f" for char in line):
                    continue
                if any(word in line for word in ("二维码", "微信扫码", "微信 或 企业微信", "微信扫描")):
                    continue
                print(line, end="", flush=True)
                url = international_login_url(line)
                if url and open_browser and not browser_attempted:
                    browser_attempted = True
                    try:
                        opened = webbrowser.open(url, new=2)
                    except (webbrowser.Error, OSError):
                        opened = False
                    if opened:
                        print("已打开电脑默认浏览器。请在网页完成国际站登录，并保持此窗口开启。", flush=True)
                    else:
                        print("浏览器未能自动打开。请将上面的完整链接复制到电脑浏览器地址栏。", flush=True)
            return subprocess.CompletedProcess(command, process.wait())
        except BaseException:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            raise


def login_account(edition="intl", open_browser=True):
    executable = Path(BASE_DIR) / "workbuddy-gateway.exe"
    if not executable.is_file():
        raise FileNotFoundError("workbuddy-gateway.exe not found")
    # Gateway writes only into a staging directory, invisible to the scheduler.
    with file_lock(str(Path(BASE_DIR) / "login.lock"), timeout=0):
        with tempfile.TemporaryDirectory(prefix=".login-", dir=BASE_DIR) as staging:
            output = Path(staging) / "workbuddy-login.json"
            result = run_gateway_login(login_command(executable, edition, output),
                                       cwd=BASE_DIR, edition=edition, open_browser=open_browser)
            if result.returncode != 0 or not output.is_file():
                raise RuntimeError("Login cancelled, timed out or failed; no account was added")
            credential = load_credential(output)
            if account_edition(credential) != edition:
                raise ValueError("Login returned a credential for a different station")
            if not (credential.get("auth") or {}).get("accessToken"):
                raise ValueError("Login did not return an access token")
            existing = find_existing_account(BASE_DIR, credential)
            if existing is not None:
                prior = load_credential(existing)
                if (auth_health.status(BASE_DIR, existing.name).get("status") == "needs_login"
                        or float((prior.get("auth") or {}).get("expiresAt") or 0) < time.time()):
                    atomic_json(existing, credential)
                    print("失效账号已重新授权，保留原文件和调度设置。")
                    return existing
                raise DuplicateAccountError(
                    f"该账号已存在于 {existing.parent.name}/{existing.name}，未重复添加。"
                    "请在浏览器退出或切换为另一个账号后再登录。")
            filename = f"workbuddy-{edition}-{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(4)}.json"
            pool = Path(BASE_DIR) / "pool"
            pool.mkdir(exist_ok=True)
            target = pool / filename
            # Staging and pool share a volume. A hard link publishes the complete
            # validated file atomically and refuses to overwrite an existing name.
            os.link(output, target)
            return target


def main(argv=None):
    parser = argparse.ArgumentParser(description="Log in a WorkBuddy account and queue it for scheduling")
    parser.add_argument("--edition", choices=("cn", "intl"), default="intl")
    parser.add_argument("--dry-run", action="store_true", help="Show command without login or file writes")
    parser.add_argument("--no-browser", action="store_true", help="Print login link without opening the browser")
    args = parser.parse_args(argv)
    if args.dry_run:
        print(subprocess.list2cmdline(login_command(Path(BASE_DIR) / "workbuddy-gateway.exe",
                                                   args.edition, "<temporary-credential.json>")))
        return 0
    try:
        target = login_account(args.edition, open_browser=not args.no_browser)
    except DuplicateAccountError as error:
        print(str(error))
        return 2
    except (OSError, RuntimeError, ValueError) as error:
        print(f"Login failed: {error}")
        return 1
    print(f"Login saved to {target.parent.name}/{target.name}")
    print("Start start-all.bat to schedule accounts by expiry. Login alone does not enable this account.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
