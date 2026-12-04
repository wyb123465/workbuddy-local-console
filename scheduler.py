"""WorkBuddy 账号到期调度器。

策略：积分先到期的账号先用，烧完自动切换到下一个。
网关以 -auth-dir auths 模式运行，只加载 auths/ 目录下的凭据；
本调度器把凭据文件在 auths/（启用）与 pool/（停用）之间搬移，
网关 5 秒热加载自动生效，无需重启。

规则：按积分包的精确到期时间排序，手填日期可覆盖自动日期。
无明细时按账号日期兜底，无日期时启用仍有余额或余额未知的账号。

仅使用 Python 标准库；每 30 秒检查一次，--once 只跑一轮。
"""
import json
import os
import shutil
import sys
import time
from datetime import date, datetime, time as datetime_time, timedelta
from contextlib import ExitStack
from state_store import atomic_json, file_lock
import auth_health
import service_shutdown

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
AUTH_DIR = os.path.join(BASE_DIR, "auths")
POOL_DIR = os.path.join(BASE_DIR, "pool")
CONFIG_PATH = os.path.join(BASE_DIR, "accounts.json")
STATUS_PATH = os.path.join(BASE_DIR, "workbuddy-status.json")
STATE_PATH = os.path.join(BASE_DIR, "scheduler-state.json")
LOOP_SECONDS = 30

# 网关会把状态快照写进根目录，名字恰好匹配 workbuddy*.json，必须排除
EXCLUDE = {"workbuddy-status.json"}
PREFIX = "workbuddy"
SUFFIX = ".json"


def log(msg):
    line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)


def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = {}
    accounts = cfg.get("accounts")
    if not isinstance(accounts, list):
        accounts = []
    try:
        active_count = max(1, int(cfg.get("activeCount", 1)))
    except (TypeError, ValueError):
        active_count = 1
    return accounts, active_count


def save_config(accounts, active_count):
    atomic_json(CONFIG_PATH, {"activeCount": active_count, "accounts": accounts})


def discover_files():
    """在根目录/auths/pool 里发现所有凭据文件（basename 去重）。"""
    found = []
    for d in (BASE_DIR, AUTH_DIR, POOL_DIR):
        if not os.path.isdir(d):
            continue
        for name in os.listdir(d):
            if (name in EXCLUDE or not name.startswith(PREFIX)
                    or not name.endswith(SUFFIX)):
                continue
            if os.path.isfile(os.path.join(d, name)) and name not in found:
                found.append(name)
    return found


def sync_accounts(accounts, files):
    """发现的文件补进 accounts（expires 留空），消失的文件移除。"""
    known = {a.get("file"): a for a in accounts if isinstance(a, dict)}
    orig_len = len(accounts)
    changed = False
    for name in files:
        if name not in known:
            accounts.append({"file": name, "expires": ""})
            changed = True
            log(f"发现新凭据 {name}，已加入调度列表（未填到期时间）")
    accounts[:] = [a for a in accounts
                   if isinstance(a, dict) and a.get("file") in files]
    return changed or len(accounts) != orig_len


def load_status():
    try:
        with open(STATUS_PATH, encoding="utf-8") as f:
            status = json.load(f)
    except (OSError, ValueError):
        return {}
    if time.time() - status.get("updatedAt", 0) > 120:
        return {}  # 网关停机后的快照不能一直决定账号是否可用
    out = {}
    for a in status.get("accounts") or []:
        name = os.path.basename(a.get("path") or "")
        out[name] = {
            "state": a.get("state"),
            "quotaKnown": a.get("quotaKnown"),
            "quotaRemaining": a.get("quotaRemaining"),
        }
    return out


def is_healthy(entry, status_map):
    st = status_map.get(entry.get("file"))
    if st is None:
        return True  # 还没被网关加载过，先给机会
    if st.get("state") in ("exhausted", "invalid"):
        return False
    if st.get("quotaKnown") and isinstance(st.get("quotaRemaining"), (int, float)):
        return st["quotaRemaining"] >= 1
    return True


def locate(name):
    for d in (AUTH_DIR, POOL_DIR, BASE_DIR):
        p = os.path.join(d, name)
        if os.path.isfile(p):
            return p
    return None


def move_to(name, target_dir):
    src = locate(name)
    if not src:
        return False
    os.makedirs(target_dir, exist_ok=True)
    dst = os.path.join(target_dir, name)
    if os.path.abspath(src) == os.path.abspath(dst):
        return True
    if os.path.exists(dst):
        raise FileExistsError(f"目标凭据已存在，拒绝覆盖：{name}")
    shutil.move(src, dst)
    return True


def active_files():
    if not os.path.isdir(AUTH_DIR):
        return []
    return [n for n in os.listdir(AUTH_DIR)
            if n not in EXCLUDE and n.startswith(PREFIX) and n.endswith(SUFFIX)
            and os.path.isfile(os.path.join(AUTH_DIR, n))]


def valid_date(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def end_of_day_ms(value):
    """Old caches and manual overrides specify a date, inclusive of that day."""
    return int(datetime.combine(value + timedelta(days=1), datetime_time.min).timestamp() * 1000)


def plan_once():
    files = discover_files()
    health = auth_health.maintain(BASE_DIR, files)
    with file_lock(CONFIG_PATH + ".lock"):
        accounts, active_count = load_config()
        if sync_accounts(accounts, files):
            save_config(accounts, active_count)

    status_map = load_status()
    current = set(active_files())

    # 到期明细：按积分包逐笔获取（accounts.json 手填日期优先，其次官方明细）
    cache = {}
    quotas = {}
    try:
        import credit_expiry
        cache = credit_expiry.refresh_cache(files, active=current)
        # 排队中的账号网关不查额度，这里代查（缓存 10 分钟）供控制台展示
        quotas = credit_expiry.refresh_quota_cache(files, skip=current)
    except Exception as e:
        log(f"到期明细获取失败，本轮退回账号级判断：{e!r}")

    # 每日签到：所有账号都由这里签一遍（daily-checkin 幂等，重复提交返回
    # 「已签到」按成功处理），与网关给启用账号的 09:00 定时签到互不冲突；
    # 排队账号只有这条路能签上
    try:
        import checkin
        checkin.run_daily(files)
    except Exception as e:
        log(f"排队账号签到出错：{e!r}")

    # 猫猫旅行（成长中心，限速 5 分钟推进一次，领养/派出/领奖自动循环）
    try:
        import travel
        travel.run_cycle(files)
    except Exception as e:
        log(f"猫猫旅行出错：{e!r}")

    manual = {}
    for a in accounts:
        d = valid_date(a.get("expires"))
        if d is not None:
            manual[a.get("file")] = d

    def remaining_quota(name):
        st = status_map.get(name)
        if st is not None and st.get("quotaKnown"):
            return st.get("quotaRemaining")
        q = quotas.get(name) or {}
        if time.time() - q.get("checkedAt", 0) <= 600:
            return q.get("remaining")
        return None

    today = datetime.now().date()

    def account_dead(name):
        if health.get(name, {}).get("status") in ("needs_login", "retry_later", "invalid_file"):
            return True
        st = status_map.get(name)
        if st and st.get("state") in ("exhausted", "invalid"):
            return True
        if name in manual and manual[name] < today:
            return True
        q = remaining_quota(name)
        return isinstance(q, (int, float)) and q <= 0

    now_ms = int(time.time() * 1000)
    tranches = []  # (到期毫秒, 文件, 包标识, 余额)
    for name in files:
        if account_dead(name):
            continue
        m = manual.get(name)
        tl = list((cache.get(name) or {}).get("tranches") or [])
        if not tl and m:
            # 明细缺失但有手填日期：用账号总余额合成一笔，保证仍参与调度
            remaining = remaining_quota(name)
            if isinstance(remaining, (int, float)) and remaining > 0:
                tranches.append((end_of_day_ms(m), name, "manual", remaining))
            continue
        for t in tl:
            legacy_date = valid_date(t.get("expiry"))
            exp = (end_of_day_ms(m) if m else t.get("expiry_ms"))
            if exp is None and legacy_date:
                exp = end_of_day_ms(legacy_date)
            remain = t.get("remain")
            if (not isinstance(exp, (int, float)) or exp <= now_ms
                    or not isinstance(remain, (int, float)) or remain <= 0):
                continue
            tranches.append((exp, name, t.get("rid"), remain))
    tranches.sort(key=lambda x: (x[0], x[1]))

    target = None
    if tranches:
        # 按笔调度：全局最早到期的有余额积分包在哪个账号，就启用哪个；
        # 该包烧完（余额归零/过期消失）后，下一轮自动选中新的最早包
        desired = []
        for exp, name, rid, remain in tranches:
            if name not in desired:
                desired.append(name)
            if len(desired) >= active_count:
                break
        t0 = tranches[0]
        expiry_date = (manual[t0[1]].isoformat() if t0[1] in manual
                       else date.fromtimestamp(t0[0] / 1000).isoformat())
        for package in (cache.get(t0[1]) or {}).get("tranches") or []:
            if (package.get("rid") == t0[2] and not package.get("expiry_ms")
                    and t0[1] not in manual):
                expiry_date = package.get("expiry") or expiry_date
                break
        target = {"file": t0[1], "expiry": expiry_date, "expiry_ms": t0[0],
                  "remain": t0[3], "rid": t0[2]}
        policy = (f"按积分包到期升序：当前烧 {t0[1]} 的 {expiry_date} 包"
                  f"（余额 {t0[3]}），烧完自动切下一笔")
    else:
        # 回退：没有任何积分包明细时，按账号级日期（手填/缓存的最早到期日）判断
        dated = []
        for name in files:
            if account_dead(name):
                continue
            d = manual.get(name) or valid_date((cache.get(name) or {}).get("expires"))
            if d is not None and d >= today and not (cache.get(name) or {}).get("tranches"):
                dated.append((d, name))
        dated.sort()
        if dated:
            desired = [name for _d, name in dated[:active_count]]
            policy = "无积分包明细，按账号最早到期日启用（账号级兜底）"
        else:
            eligible = [name for name in files if not account_dead(name)]
            eligible.sort(key=lambda name: (name not in current, name))
            desired = eligible[:active_count]
            policy = "无可排期明细，按启用数量保留有余额或余额未知的账号"
    desired = set(desired) & set(files)

    actions = []
    # 先启用新账号再停用旧账号，避免热加载观察到空池。
    for name in sorted(desired - current):
        if move_to(name, AUTH_DIR):
            actions.append(f"启用 {name}")
    try:
        pool_now = set(os.listdir(POOL_DIR))
    except OSError:
        pool_now = set()
    for name in sorted(set(files) - desired):
        if name in pool_now:
            continue  # 已在停用区
        if move_to(name, POOL_DIR):
            actions.append(f"停用 {name}")
    state = {
        "checkedAt": int(time.time()),
        "policy": policy,
        "target": target,
        "active": sorted(desired & set(files)),
        "parked": sorted(set(files) - desired),
        "actions": actions,
    }
    atomic_json(STATE_PATH, state)

    if actions:
        log("; ".join(actions) + f"  （策略：{policy}）")
    else:
        log(f"无变化  （{policy}）")


def _run():
    os.makedirs(AUTH_DIR, exist_ok=True)
    os.makedirs(POOL_DIR, exist_ok=True)
    if "--once" in sys.argv:
        plan_once()
        return
    log(f"调度器启动：每 {LOOP_SECONDS}s 检查一次（Ctrl+C 退出）")
    while True:
        if service_shutdown.requested(BASE_DIR, "scheduler"):
            return
        try:
            plan_once()
        except Exception as e:  # 调度失败不能中断循环
            log(f"本轮调度出错：{e!r}")
        for _ in range(LOOP_SECONDS):
            if service_shutdown.requested(BASE_DIR, "scheduler"):
                return
            time.sleep(1)


def main():
    with ExitStack() as stack:
        try:
            stack.enter_context(file_lock(os.path.join(BASE_DIR, "scheduler.lock"), timeout=0))
        except TimeoutError:
            print("[!] 调度器已在运行，本次退出", flush=True)
            return
        _run()


if __name__ == "__main__":
    main()
