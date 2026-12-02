"""
Multi-Account Registry
----------------------
Maps mailbox addresses to Google Workspace service-account keys
(domain-wide delegation), so one server can act on many inboxes.

accounts.json:
    {
      "accounts": [
        {"email": "alice@acme.com", "service_account": "acme-sa.json"},
        {"email": "bob@other.org",  "service_account": "other-sa.json"}
      ]
    }

Relative key paths resolve against the directory holding accounts.json.
The special account "default" means the existing OAuth token (web UI login).
"""

import contextvars
import json
import os
from dataclasses import dataclass
from functools import lru_cache

from google.oauth2 import service_account

from app.core import settings

DEFAULT_ACCOUNT = "default"

# Mailbox the current operation acts on; None means the OAuth (web UI) user.
active_account: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "active_account", default=None
)


@dataclass(frozen=True)
class Account:
    email: str
    service_account_file: str


def _accounts_file() -> str:
    return os.path.abspath(settings.accounts_file)


def load_accounts() -> dict[str, Account]:
    """Read accounts.json fresh each call so edits apply without a restart."""
    path = _accounts_file()
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        data = json.load(f)

    base_dir = os.path.dirname(path)
    accounts: dict[str, Account] = {}
    for entry in data.get("accounts", []):
        email = str(entry.get("email", "")).strip().lower()
        key_file = str(entry.get("service_account", "")).strip()
        if not email or not key_file:
            raise ValueError(f"{path}: every account needs 'email' and 'service_account'")
        if not os.path.isabs(key_file):
            key_file = os.path.join(base_dir, key_file)
        accounts[email] = Account(email=email, service_account_file=key_file)
    return accounts


def resolve_account(email: str | None) -> str | None:
    """Validate an account name; returns None for the default OAuth account."""
    if not email or email.strip().lower() == DEFAULT_ACCOUNT:
        return None
    key = email.strip().lower()
    if key not in load_accounts():
        raise ValueError(
            f"Unknown account '{email}'. Add it to {settings.accounts_file} "
            "or call list_accounts."
        )
    return key


@lru_cache(maxsize=64)
def _delegated_credentials(
    key_file: str, subject: str, mtime: float
) -> service_account.Credentials:
    # mtime is part of the cache key so a rotated key file is picked up.
    return service_account.Credentials.from_service_account_file(
        key_file, scopes=settings.scopes, subject=subject
    )


def get_delegated_credentials(email: str) -> service_account.Credentials:
    account = load_accounts().get(email)
    if account is None:
        raise ValueError(f"Unknown account '{email}'")
    if not os.path.exists(account.service_account_file):
        raise FileNotFoundError(
            f"Service account key not found: {account.service_account_file}"
        )
    mtime = os.path.getmtime(account.service_account_file)
    return _delegated_credentials(account.service_account_file, email, mtime)
