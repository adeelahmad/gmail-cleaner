"""Tests for the /mcp streamable HTTP endpoint and its tools.

The MCP session manager can only be run once per process, so every authenticated
test shares one module-scoped client (one lifespan run).
"""

import json

import pytest
from fastapi.testclient import TestClient

from app import mcp_server
from app.core import settings
from app.main import create_app
from app.services import accounts, gmail

TOKEN = "test-secret-token"
HEADERS = {
    "accept": "application/json, text/event-stream",
    "content-type": "application/json",
}


def auth_headers(token=TOKEN):
    return {**HEADERS, "authorization": f"Bearer {token}"}


def parse_sse(resp):
    assert resp.status_code == 200, resp.text
    for line in resp.text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[len("data:"):].strip())
    return resp.json()


def rpc(client, method, params=None, id_=1):
    body = {"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}
    return parse_sse(client.post("/mcp", json=body, headers=auth_headers()))


def call_tool(client, name, arguments=None):
    return rpc(client, "tools/call", {"name": name, "arguments": arguments or {}})["result"]


def tool_text(result):
    return result["content"][0]["text"]


def payload(result):
    """Dict-returning tools may come back as JSON text only, without structuredContent."""
    return result.get("structuredContent") or json.loads(tool_text(result))


@pytest.fixture(scope="module")
def mcp_client():
    mp = pytest.MonkeyPatch()
    mp.setattr(settings, "mcp_auth_token", TOKEN)
    try:
        with TestClient(create_app()) as c:
            yield c
    finally:
        mp.undo()


@pytest.fixture
def acct_file(tmp_path, monkeypatch):
    path = tmp_path / "accounts.json"
    path.write_text(
        json.dumps(
            {
                "accounts": [
                    {"email": "Bob@Other.org", "service_account": "b.json"},
                    {"email": "alice@acme.com", "service_account": "a.json"},
                ]
            }
        )
    )
    monkeypatch.setattr(settings, "accounts_file", str(path))
    return path


class TestAuth:
    def test_no_token_configured_is_404(self, monkeypatch):
        monkeypatch.setattr(settings, "mcp_auth_token", None)
        with TestClient(create_app()) as c:
            assert c.post("/mcp", json={}, headers=HEADERS).status_code == 404

    def test_missing_header_401(self, mcp_client):
        r = mcp_client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=HEADERS)
        assert r.status_code == 401
        assert r.headers["www-authenticate"] == "Bearer"

    @pytest.mark.parametrize("value", ["Bearer wrong", "wrong", f"Basic {TOKEN}", f"bearer {TOKEN}", "Bearer "])
    def test_bad_header_401(self, mcp_client, value):
        r = mcp_client.post("/mcp", json={}, headers={**HEADERS, "authorization": value})
        assert r.status_code == 401

    def test_non_mcp_routes_unaffected(self, mcp_client):
        assert mcp_client.get("/mcp-nonexistent").status_code == 404


class TestProtocol:
    def test_initialize(self, mcp_client):
        res = rpc(
            mcp_client,
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "1"},
            },
        )["result"]
        assert res["serverInfo"]["name"] == "gmail-cleaner"
        assert "tools" in res["capabilities"]

    def test_tools_list(self, mcp_client):
        tools = rpc(mcp_client, "tools/list")["result"]["tools"]
        names = {t["name"] for t in tools}
        assert {
            "list_accounts", "get_unread_count", "scan_subscriptions", "unsubscribe",
            "scan_senders", "trash_from_senders", "archive_senders", "mark_read",
            "mark_important", "list_labels", "create_label", "delete_label", "label_senders",
        } <= names
        by_name = {t["name"]: t for t in tools}
        assert by_name["list_accounts"]["annotations"]["readOnlyHint"] is True
        assert by_name["trash_from_senders"]["annotations"]["destructiveHint"] is True


class TestTools:
    def test_list_accounts(self, mcp_client, acct_file):
        result = call_tool(mcp_client, "list_accounts")
        assert not result.get("isError")
        assert payload(result)["accounts"] == ["default", "alice@acme.com", "bob@other.org"]

    def test_list_accounts_no_file(self, mcp_client, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "accounts_file", str(tmp_path / "none.json"))
        result = call_tool(mcp_client, "list_accounts")
        assert payload(result)["accounts"] == ["default"]

    def test_unknown_account_is_error(self, mcp_client, acct_file):
        result = call_tool(mcp_client, "get_unread_count", {"account": "ghost@nowhere.com"})
        assert result["isError"] is True
        assert "Unknown account" in tool_text(result)

    def test_unknown_account_does_not_call_gmail(self, mcp_client, acct_file, monkeypatch):
        called = []
        monkeypatch.setattr(gmail, "scan_senders_for_delete", lambda *a, **k: called.append(1))
        result = call_tool(mcp_client, "scan_senders", {"account": "ghost@nowhere.com"})
        assert result["isError"] is True
        assert called == []

    def test_scan_senders_active_account_filters_and_truncation(self, mcp_client, acct_file, monkeypatch):
        seen = {}

        def fake_scan(limit, filters):
            seen["limit"] = limit
            seen["filters"] = filters
            seen["account"] = accounts.active_account.get()

        monkeypatch.setattr(gmail, "scan_senders_for_delete", fake_scan)
        monkeypatch.setattr(gmail, "get_delete_scan_status", lambda: {"error": None})
        monkeypatch.setattr(
            gmail, "get_delete_scan_results",
            lambda: [{"email": f"s{i}@x.com", "count": 10 - i} for i in range(10)],
        )
        result = call_tool(
            mcp_client,
            "scan_senders",
            {"account": "ALICE@acme.com", "limit": 77, "max_results": 3, "older_than": "30d", "category": "promotions"},
        )
        assert not result.get("isError")
        assert seen == {
            "limit": 77,
            "filters": {"older_than": "30d", "category": "promotions"},
            "account": "alice@acme.com",
        }
        assert [r["email"] for r in result["structuredContent"]["result"]] == [
            "s0@x.com", "s1@x.com", "s2@x.com",
        ]
        assert accounts.active_account.get() is None

    def test_default_account_sets_none(self, mcp_client, acct_file, monkeypatch):
        seen = {}
        monkeypatch.setattr(gmail, "get_unread_count", lambda: seen.setdefault("a", accounts.active_account.get()) or {"count": 5})
        result = call_tool(mcp_client, "get_unread_count")
        assert not result.get("isError")
        assert seen["a"] is None

    def test_status_error_becomes_tool_error(self, mcp_client, acct_file, monkeypatch):
        monkeypatch.setattr(gmail, "scan_senders_for_delete", lambda *a, **k: None)
        monkeypatch.setattr(gmail, "get_delete_scan_status", lambda: {"error": "Service account auth failed for x"})
        result = call_tool(mcp_client, "scan_senders", {"account": "alice@acme.com"})
        assert result["isError"] is True
        assert "Service account auth failed for x" in tool_text(result)

    def test_trash_from_senders(self, mcp_client, acct_file, monkeypatch):
        seen = {}

        def fake_trash(senders):
            seen["senders"] = senders
            seen["account"] = accounts.active_account.get()

        monkeypatch.setattr(gmail, "delete_emails_bulk_background", fake_trash)
        monkeypatch.setattr(
            gmail, "get_delete_bulk_status",
            lambda: {"error": None, "deleted_count": 4, "message": "Trashed 4"},
        )
        result = call_tool(
            mcp_client, "trash_from_senders",
            {"senders": ["a@x.com", "b@x.com"], "account": "bob@other.org"},
        )
        assert payload(result) == {"trashed": 4, "message": "Trashed 4"}
        assert seen == {"senders": ["a@x.com", "b@x.com"], "account": "bob@other.org"}

    def test_label_senders_remove_flag(self, mcp_client, acct_file, monkeypatch):
        calls = []
        monkeypatch.setattr(gmail, "remove_label_from_senders_background", lambda l, s: calls.append(("remove", l, s)))
        monkeypatch.setattr(gmail, "apply_label_to_senders_background", lambda l, s: calls.append(("apply", l, s)))
        monkeypatch.setattr(gmail, "get_label_operation_status", lambda: {"affected_count": 2, "message": "ok"})
        call_tool(mcp_client, "label_senders", {"label_id": "L1", "senders": ["a@x.com"], "remove": True})
        call_tool(mcp_client, "label_senders", {"label_id": "L1", "senders": ["a@x.com"]})
        assert calls == [("remove", "L1", ["a@x.com"]), ("apply", "L1", ["a@x.com"])]


class TestHelpers:
    def test_filters_drops_empty(self):
        assert mcp_server._filters(None, "", "2024/01/01", None, "a@x.com", None) == {
            "before_date": "2024/01/01",
            "sender": "a@x.com",
        }

    def test_raise_if_error(self):
        mcp_server._raise_if_error({"error": None})
        with pytest.raises(Exception, match="bad"):
            mcp_server._raise_if_error({"error": "bad"})

    def test_run_sync_resets_contextvar_on_exception(self, acct_file):
        def boom():
            raise RuntimeError("x")

        with pytest.raises(RuntimeError):
            mcp_server._run_sync("alice@acme.com", boom)
        assert accounts.active_account.get() is None


class TestTunnelGuard:
    CF = {"cf-connecting-ip": "203.0.113.7"}

    def test_ui_blocked_through_tunnel(self, mcp_client):
        assert mcp_client.get("/", headers=self.CF).status_code == 403
        assert mcp_client.get("/api/status", headers=self.CF).status_code == 403

    def test_mcp_reachable_through_tunnel_but_still_needs_token(self, mcp_client):
        resp = mcp_client.post("/mcp", json={}, headers=self.CF)
        assert resp.status_code == 401

    def test_ui_allowed_on_lan(self, mcp_client):
        assert mcp_client.get("/").status_code == 200

    def test_ui_through_tunnel_when_opted_in(self, mcp_client, monkeypatch):
        monkeypatch.setattr(settings, "tunnel_expose_ui", True)
        assert mcp_client.get("/", headers=self.CF).status_code == 200
