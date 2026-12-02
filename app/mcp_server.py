"""
MCP Server
----------
Exposes the Gmail cleanup operations as MCP tools over streamable HTTP,
mounted at /mcp on the main FastAPI app.

Every tool takes an `account`: a mailbox listed in accounts.json (service
account with domain-wide delegation) or "default" for the web UI's OAuth login.

The underlying services keep progress in the global AppState, so operations
are serialized with a lock: concurrent calls queue rather than clobber each
other's results.
"""

import hmac
import threading
from typing import Any, Callable

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core import settings
from app.services import accounts
from app.services import gmail

_op_lock = threading.Lock()
# Waiting callers queue here, not in worker threads, so a burst of MCP calls
# can't exhaust the threadpool the web UI's sync routes also use.
_queue_lock = anyio.Lock()

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)
MODIFIES = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, open_world_hint=True
)
DESTRUCTIVE = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, open_world_hint=True
)

ACCOUNT_HELP = 'Mailbox to act on (see list_accounts), or "default" for the OAuth login.'

mcp = MCPServer(
    name="gmail-cleaner",
    instructions=(
        "Bulk Gmail cleanup across one or more inboxes. Call list_accounts first. "
        "Typical flow: scan_senders -> review -> trash_from_senders / archive_senders. "
        "Trash is recoverable for 30 days in Gmail."
    ),
)


def _run_sync(account: str | None, op: Callable[[], Any]) -> Any:
    try:
        email = accounts.resolve_account(account)
    except ValueError as e:
        raise ToolError(str(e)) from e
    with _op_lock:
        token = accounts.active_account.set(email)
        try:
            return op()
        finally:
            accounts.active_account.reset(token)


async def _run(account: str | None, op: Callable[[], Any]) -> Any:
    async with _queue_lock:
        return await anyio.to_thread.run_sync(_run_sync, account, op)


def _raise_if_error(status: dict) -> None:
    if status.get("error"):
        raise ToolError(status["error"])


def _filters(
    older_than: str | None,
    after_date: str | None,
    before_date: str | None,
    category: str | None,
    sender: str | None,
    label: str | None,
) -> dict:
    return {
        k: v
        for k, v in {
            "older_than": older_than,
            "after_date": after_date,
            "before_date": before_date,
            "category": category,
            "sender": sender,
            "label": label,
        }.items()
        if v
    }


@mcp.tool(annotations=READ_ONLY)
def list_accounts() -> dict:
    """List the mailboxes this server can act on."""
    try:
        configured = sorted(accounts.load_accounts())
    except (OSError, ValueError) as e:
        raise ToolError(f"Cannot read accounts file: {e}") from e
    return {
        "accounts": [accounts.DEFAULT_ACCOUNT, *configured],
        "note": '"default" works only if someone signed in through the web UI.',
    }


@mcp.tool(annotations=READ_ONLY)
async def get_unread_count(account: str = accounts.DEFAULT_ACCOUNT) -> dict:
    """Estimated number of unread emails in the inbox."""
    result = await _run(account, gmail.get_unread_count)
    _raise_if_error(result)
    return result


@mcp.tool(annotations=READ_ONLY)
async def scan_subscriptions(
    account: str = accounts.DEFAULT_ACCOUNT,
    limit: int = 500,
    max_results: int = 50,
    older_than: str | None = None,
    after_date: str | None = None,
    before_date: str | None = None,
    category: str | None = None,
    sender: str | None = None,
    label: str | None = None,
) -> list[dict]:
    """Scan recent emails for newsletters/mailing lists that have unsubscribe links.

    limit: emails to scan. max_results: senders to return, busiest first.
    older_than: e.g. 30d. after_date/before_date: YYYY/MM/DD.
    category: promotions|social|updates|forums|primary.
    """
    filters = _filters(older_than, after_date, before_date, category, sender, label)

    def op() -> list[dict]:
        gmail.scan_emails(limit, filters)
        _raise_if_error(gmail.get_scan_status())
        return gmail.get_scan_results()

    return (await _run(account, op))[:max_results]


@mcp.tool(annotations=MODIFIES)
async def unsubscribe(domain: str, link: str) -> dict:
    """Follow an unsubscribe link returned by scan_subscriptions (one-click POST, then GET)."""
    return await anyio.to_thread.run_sync(gmail.unsubscribe_single, domain, link)


@mcp.tool(annotations=READ_ONLY)
async def scan_senders(
    account: str = accounts.DEFAULT_ACCOUNT,
    limit: int = 1000,
    max_results: int = 50,
    older_than: str | None = None,
    after_date: str | None = None,
    before_date: str | None = None,
    category: str | None = None,
    sender: str | None = None,
    label: str | None = None,
) -> list[dict]:
    """Group recent emails by sender with counts, busiest first. Use before trashing or archiving."""
    filters = _filters(older_than, after_date, before_date, category, sender, label)

    def op() -> list[dict]:
        gmail.scan_senders_for_delete(limit, filters)
        _raise_if_error(gmail.get_delete_scan_status())
        return gmail.get_delete_scan_results()

    return (await _run(account, op))[:max_results]


@mcp.tool(annotations=DESTRUCTIVE)
async def trash_from_senders(
    senders: list[str], account: str = accounts.DEFAULT_ACCOUNT
) -> dict:
    """Move every email from these sender addresses to Trash (recoverable for 30 days)."""

    def op() -> dict:
        gmail.delete_emails_bulk_background(senders)
        status = gmail.get_delete_bulk_status()
        _raise_if_error(status)
        return {"trashed": status.get("deleted_count", 0), "message": status["message"]}

    return await _run(account, op)


@mcp.tool(annotations=MODIFIES)
async def archive_senders(
    senders: list[str], account: str = accounts.DEFAULT_ACCOUNT
) -> dict:
    """Remove emails from these senders from the inbox (kept in All Mail)."""

    def op() -> dict:
        gmail.archive_emails_background(senders)
        status = gmail.get_archive_status()
        _raise_if_error(status)
        return {"archived": status.get("archived_count", 0), "message": status["message"]}

    return await _run(account, op)


@mcp.tool(annotations=MODIFIES)
async def mark_read(
    account: str = accounts.DEFAULT_ACCOUNT,
    count: int = 100,
    older_than: str | None = None,
    after_date: str | None = None,
    before_date: str | None = None,
    category: str | None = None,
    sender: str | None = None,
    label: str | None = None,
) -> dict:
    """Mark up to `count` unread emails (optionally filtered) as read."""
    filters = _filters(older_than, after_date, before_date, category, sender, label)

    def op() -> dict:
        gmail.mark_emails_as_read(count, filters)
        status = gmail.get_mark_read_status()
        _raise_if_error(status)
        return {"marked": status.get("marked_count", 0), "message": status["message"]}

    return await _run(account, op)


@mcp.tool(annotations=MODIFIES)
async def mark_important(
    senders: list[str],
    important: bool = True,
    account: str = accounts.DEFAULT_ACCOUNT,
) -> dict:
    """Mark (or unmark) all emails from these senders as important."""

    def op() -> dict:
        gmail.mark_important_background(senders, important=important)
        status = gmail.get_important_status()
        _raise_if_error(status)
        return {"affected": status.get("affected_count", 0), "message": status["message"]}

    return await _run(account, op)


@mcp.tool(annotations=READ_ONLY)
async def list_labels(account: str = accounts.DEFAULT_ACCOUNT) -> dict:
    """List system and user labels with their ids."""
    result = await _run(account, gmail.get_labels)
    _raise_if_error(result)
    return result


@mcp.tool(annotations=MODIFIES)
async def create_label(name: str, account: str = accounts.DEFAULT_ACCOUNT) -> dict:
    """Create a user label."""
    result = await _run(account, lambda: gmail.create_label(name))
    _raise_if_error(result)
    return result


@mcp.tool(annotations=DESTRUCTIVE)
async def delete_label(label_id: str, account: str = accounts.DEFAULT_ACCOUNT) -> dict:
    """Delete a user label by id (emails keep existing, only the label is removed)."""
    result = await _run(account, lambda: gmail.delete_label(label_id))
    _raise_if_error(result)
    return result


@mcp.tool(annotations=MODIFIES)
async def label_senders(
    label_id: str,
    senders: list[str],
    remove: bool = False,
    account: str = accounts.DEFAULT_ACCOUNT,
) -> dict:
    """Apply (or with remove=true, remove) a label on all emails from these senders."""

    def op() -> dict:
        if remove:
            gmail.remove_label_from_senders_background(label_id, senders)
        else:
            gmail.apply_label_to_senders_background(label_id, senders)
        status = gmail.get_label_operation_status()
        _raise_if_error(status)
        return {"affected": status.get("affected_count", 0), "message": status["message"]}

    return await _run(account, op)


class BearerAuth:
    """Reject requests without the configured bearer token (constant-time compare)."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            auth = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(auth, self.expected):
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [(b"www-authenticate", b"Bearer")],
                    }
                )
                await send({"type": "http.response.body", "body": b"Unauthorized"})
                return
        await self.app(scope, receive, send)


def build_mcp_app() -> ASGIApp | None:
    """Streamable-HTTP MCP app, or None when no MCP_AUTH_TOKEN is configured."""
    if not settings.mcp_auth_token:
        return None
    # host="0.0.0.0" skips the SDK's localhost-only Host check; the app is reached
    # through tunnels/proxies under other hostnames and is guarded by the token.
    inner = mcp.streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, host="0.0.0.0"
    )
    return BearerAuth(inner, settings.mcp_auth_token)
