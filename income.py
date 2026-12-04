"""签到 + 猫猫旅行（由每五分钟的计划任务调用，跑完即退）。

与完整服务栈无关——直接调官方接口，不开网关也能把当天的积分收入拿到手。
日志写入 logs/income-<日期>.log。
"""
import datetime
import os
from contextlib import redirect_stdout, redirect_stderr
from state_store import file_lock

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
from scheduler import discover_files      # noqa: E402
import checkin                            # noqa: E402
import travel                             # noqa: E402
import credit_expiry                      # noqa: E402
import auth_health                        # noqa: E402
from account_site import load_credential, account_edition  # noqa: E402


def run_once():
    files = discover_files()
    health = auth_health.maintain(BASE_DIR, files)
    files = [name for name in files if health.get(name, {}).get("status") not in ("needs_login", "retry_later", "invalid_file")]
    now = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}"
    print(f"=== 收入任务开始 {now}，账号 {len(files)} 个 ===", flush=True)
    international = []
    for name in files:
        path = checkin._locate(name)
        try:
            if path and account_edition(load_credential(path)) == "intl":
                international.append(name)
        except (OSError, ValueError):
            continue
    if international:
        try:
            # Existing periodic worker, billing reads only. No activity is sent.
            credit_expiry.refresh_cache(international, active=set(international))
        except Exception as error:
            print(f"[rewards] 只读奖励核对失败：{type(error).__name__}", flush=True)
    checkin_state = checkin.run_daily(files)
    travel_state = travel.run_cycle(files)
    for name in files:
        c = (checkin_state.get("results") or {}).get(name) or {}
        t = (travel_state.get("results") or {}).get(name) or {}
        c_msg = ("签到不适用" if c.get("skipped") else "签到成功" if c.get("ok")
                 else f"签到失败({c.get('message', '')[:40]})")
        t_msg = f"旅行 {t.get('action')} {t.get('message')}"
        print(f"  {name}: {c_msg} | {t_msg}", flush=True)
    print("=== 收入任务结束 ===", flush=True)


def main():
    os.makedirs(os.path.join(BASE_DIR, "logs"), exist_ok=True)
    log_path = os.path.join(BASE_DIR, "logs",
                            f"income-{datetime.date.today().isoformat()}.log")
    # Importing this module must not redirect its caller's stdout or change cwd.
    with open(log_path, "a", encoding="utf-8") as output:
        with redirect_stdout(output), redirect_stderr(output):
            try:
                with file_lock(os.path.join(BASE_DIR, "income.lock"), timeout=0):
                    run_once()
            except TimeoutError:
                print("已有收入任务或状态事务正在运行，本轮跳过", flush=True)
            except Exception:
                import traceback
                traceback.print_exc()
                raise


if __name__ == "__main__":
    main()
