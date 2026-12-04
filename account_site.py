"""Shared station identification for gateway credential files.

Profiles follow CangShui/workbuddy-gateway; only known billing origins are used.
"""
import json
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_DOMAINS = {"cn": "www.codebuddy.cn", "intl": "www.workbuddy.ai"}
DOMAINS = {
    "cn": {"www.codebuddy.cn", "codebuddy.cn", "www.workbuddy.cn", "workbuddy.cn", "copilot.tencent.com"},
    "intl": {"www.workbuddy.ai", "workbuddy.ai"},
}
ALIASES = {"international": "intl", "global": "intl", "workbuddy.ai": "intl"}


def load_credential(path):
    with open(path, encoding="utf-8-sig") as handle:
        credential = json.load(handle)
    if not isinstance(credential, dict):
        raise ValueError("Credential must be a JSON object")
    for key in ("auth", "account"):
        if credential.get(key) is not None and not isinstance(credential[key], dict):
            raise ValueError(f"Credential {key} must be an object")
    return credential


def _domain(credential):
    raw = str((credential.get("auth") or {}).get("domain") or "").strip()
    if not raw:
        return ""
    parsed = urlsplit(raw if "://" in raw else "https://" + raw)
    if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.port
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ValueError("Credential domain must be an HTTPS station hostname")
    return (parsed.hostname or "").lower()


def account_edition(credential):
    edition = str(credential.get("edition") or "").strip().lower()
    edition = ALIASES.get(edition, edition)
    domain = _domain(credential)
    domain_site = next((site for site, domains in DOMAINS.items() if domain in domains), None)
    if domain and domain_site is None:
        raise ValueError("Credential domain is not a supported WorkBuddy station")
    if edition and edition not in DEFAULT_DOMAINS:
        raise ValueError("Unknown credential edition")
    if edition and domain_site and edition != domain_site:
        raise ValueError("Credential edition and domain refer to different stations")
    return edition or domain_site or "cn"


def account_domain(credential):
    edition = account_edition(credential)
    return _domain(credential) or DEFAULT_DOMAINS[edition]


def safe_metadata(path):
    """Explicit allowlist: never return token-bearing credential dictionaries."""
    credential = load_credential(path)
    return {"edition": account_edition(credential),
            "nickname": (credential.get("account") or {}).get("nickname") or "",
            "tokenExpiresAt": (credential.get("auth") or {}).get("expiresAt")}


def account_identity(credential):
    """UID identifies an account; station and workspace keep identities separate."""
    account = credential.get("account") or {}
    uid = str(account.get("uid") or "").strip()
    if not uid:
        return None  # A display name or email is not a reliable identity key.
    return (account_edition(credential), uid, str(account.get("enterpriseId") or "").strip())


def credential_paths(base_dir):
    base_dir = Path(base_dir)
    for folder in (base_dir / "auths", base_dir / "pool", base_dir):
        for path in sorted(folder.glob("workbuddy*.json")):
            if path.name != "workbuddy-status.json" and path.is_file():
                yield path


def find_existing_account(base_dir, credential):
    identity = account_identity(credential)
    if identity is not None:
        for path in credential_paths(base_dir):
            try:
                if account_identity(load_credential(path)) == identity:
                    return path
            except (OSError, ValueError):
                continue
    return None


def duplicate_accounts(base_dir):
    """Return only filenames, never UID or credentials. Prefer the active file."""
    seen, duplicates = {}, {}
    for path in credential_paths(base_dir):
        try:
            identity = account_identity(load_credential(path))
        except (OSError, ValueError):
            continue
        if identity is None:
            continue
        if identity in seen and seen[identity] != path.name:
            duplicates[path.name] = seen[identity]
        else:
            seen[identity] = path.name
    return duplicates
