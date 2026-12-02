"""Tests for the multi-account registry and delegated Gmail service."""

import json
from unittest.mock import MagicMock

import pytest

from app.core import settings
from app.services import accounts, auth


@pytest.fixture(autouse=True)
def clear_cred_cache():
    accounts._delegated_credentials.cache_clear()
    yield
    accounts._delegated_credentials.cache_clear()


@pytest.fixture
def accounts_file(tmp_path, monkeypatch):
    path = tmp_path / "accounts.json"
    monkeypatch.setattr(settings, "accounts_file", str(path))
    return path


def write_accounts(path, entries):
    path.write_text(json.dumps({"accounts": entries}))


class TestLoadAccounts:
    def test_missing_file_returns_empty(self, accounts_file):
        assert accounts.load_accounts() == {}

    def test_empty_accounts_list(self, accounts_file):
        write_accounts(accounts_file, [])
        assert accounts.load_accounts() == {}

    def test_json_without_accounts_key(self, accounts_file):
        accounts_file.write_text("{}")
        assert accounts.load_accounts() == {}

    def test_relative_key_resolves_against_json_dir(self, accounts_file, tmp_path):
        write_accounts(accounts_file, [{"email": "a@x.com", "service_account": "sa.json"}])
        acc = accounts.load_accounts()["a@x.com"]
        assert acc.service_account_file == str(tmp_path / "sa.json")

    def test_absolute_key_path_kept(self, accounts_file):
        write_accounts(accounts_file, [{"email": "a@x.com", "service_account": "/abs/sa.json"}])
        assert accounts.load_accounts()["a@x.com"].service_account_file == "/abs/sa.json"

    def test_email_lowercased_and_stripped(self, accounts_file):
        write_accounts(accounts_file, [{"email": "  Alice@ACME.com ", "service_account": "k.json"}])
        loaded = accounts.load_accounts()
        assert list(loaded) == ["alice@acme.com"]
        assert loaded["alice@acme.com"].email == "alice@acme.com"

    def test_multiple_accounts(self, accounts_file):
        write_accounts(
            accounts_file,
            [
                {"email": "a@x.com", "service_account": "a.json"},
                {"email": "b@y.org", "service_account": "b.json"},
            ],
        )
        assert set(accounts.load_accounts()) == {"a@x.com", "b@y.org"}

    @pytest.mark.parametrize(
        "entry",
        [
            {"service_account": "k.json"},
            {"email": "a@x.com"},
            {"email": "", "service_account": "k.json"},
            {"email": "a@x.com", "service_account": "  "},
            {},
        ],
    )
    def test_missing_fields_raise(self, accounts_file, entry):
        write_accounts(accounts_file, [entry])
        with pytest.raises(ValueError, match="email.*service_account"):
            accounts.load_accounts()

    def test_invalid_json_raises(self, accounts_file):
        accounts_file.write_text("{not json")
        with pytest.raises(json.JSONDecodeError):
            accounts.load_accounts()

    def test_reads_fresh_each_call(self, accounts_file):
        write_accounts(accounts_file, [])
        assert accounts.load_accounts() == {}
        write_accounts(accounts_file, [{"email": "a@x.com", "service_account": "k.json"}])
        assert "a@x.com" in accounts.load_accounts()

    def test_account_is_frozen(self, accounts_file):
        write_accounts(accounts_file, [{"email": "a@x.com", "service_account": "k.json"}])
        acc = accounts.load_accounts()["a@x.com"]
        with pytest.raises(Exception):
            acc.email = "z@x.com"


class TestResolveAccount:
    @pytest.mark.parametrize("value", [None, "", "default", "DEFAULT", " Default "])
    def test_default_returns_none(self, accounts_file, value):
        assert accounts.resolve_account(value) is None

    def test_known_account_normalized(self, accounts_file):
        write_accounts(accounts_file, [{"email": "a@x.com", "service_account": "k.json"}])
        assert accounts.resolve_account("  A@X.com ") == "a@x.com"

    def test_unknown_raises(self, accounts_file):
        write_accounts(accounts_file, [{"email": "a@x.com", "service_account": "k.json"}])
        with pytest.raises(ValueError, match="Unknown account 'nobody@x.com'"):
            accounts.resolve_account("nobody@x.com")

    def test_unknown_when_no_file(self, accounts_file):
        with pytest.raises(ValueError, match="Unknown account"):
            accounts.resolve_account("a@x.com")


class TestDelegatedCredentials:
    def test_missing_key_file(self, accounts_file):
        write_accounts(accounts_file, [{"email": "a@x.com", "service_account": "nokey.json"}])
        with pytest.raises(FileNotFoundError, match="nokey.json"):
            accounts.get_delegated_credentials("a@x.com")

    def test_unknown_email(self, accounts_file):
        with pytest.raises(ValueError, match="Unknown account"):
            accounts.get_delegated_credentials("a@x.com")

    def test_builds_credentials_with_subject(self, accounts_file, tmp_path, monkeypatch):
        key = tmp_path / "k.json"
        key.write_text("{}")
        write_accounts(accounts_file, [{"email": "a@x.com", "service_account": "k.json"}])
        fake = MagicMock(return_value="CREDS")
        monkeypatch.setattr(accounts.service_account.Credentials, "from_service_account_file", fake)

        assert accounts.get_delegated_credentials("a@x.com") == "CREDS"
        fake.assert_called_once_with(str(key), scopes=settings.scopes, subject="a@x.com")

    def test_credentials_cached_per_mtime(self, accounts_file, tmp_path, monkeypatch):
        import os

        key = tmp_path / "k.json"
        key.write_text("{}")
        write_accounts(accounts_file, [{"email": "a@x.com", "service_account": "k.json"}])
        fake = MagicMock(side_effect=["C1", "C2"])
        monkeypatch.setattr(accounts.service_account.Credentials, "from_service_account_file", fake)

        assert accounts.get_delegated_credentials("a@x.com") == "C1"
        assert accounts.get_delegated_credentials("a@x.com") == "C1"
        assert fake.call_count == 1
        st = key.stat()
        os.utime(key, (st.st_atime, st.st_mtime + 100))
        assert accounts.get_delegated_credentials("a@x.com") == "C2"


class TestActiveAccountContextVar:
    def test_default_none(self):
        assert accounts.active_account.get() is None

    def test_set_and_reset(self):
        token = accounts.active_account.set("a@x.com")
        assert accounts.active_account.get() == "a@x.com"
        accounts.active_account.reset(token)
        assert accounts.active_account.get() is None


class TestGetGmailServiceDelegated:
    @pytest.fixture(autouse=True)
    def reset_ctx(self):
        token = accounts.active_account.set("a@x.com")
        yield
        accounts.active_account.reset(token)

    def test_returns_delegated_service(self, monkeypatch):
        creds = object()
        get_creds = MagicMock(return_value=creds)
        build = MagicMock(return_value="SERVICE")
        monkeypatch.setattr(accounts, "get_delegated_credentials", get_creds)
        monkeypatch.setattr(auth, "build", build)

        assert auth.get_gmail_service() == ("SERVICE", None)
        get_creds.assert_called_once_with("a@x.com")
        build.assert_called_once_with("gmail", "v1", credentials=creds, cache_discovery=False)

    def test_does_not_touch_current_user(self, monkeypatch):
        from app.core import state

        monkeypatch.setattr(accounts, "get_delegated_credentials", MagicMock())
        monkeypatch.setattr(auth, "build", MagicMock())
        monkeypatch.setattr(state, "current_user", "oauth@user.com", raising=False)
        auth.get_gmail_service()
        assert state.current_user == "oauth@user.com"

    def test_does_not_read_oauth_token(self, monkeypatch):
        monkeypatch.setattr(accounts, "get_delegated_credentials", MagicMock())
        monkeypatch.setattr(auth, "build", MagicMock())
        monkeypatch.setattr(auth.os.path, "exists", MagicMock(side_effect=AssertionError("touched")))
        assert auth.get_gmail_service()[1] is None

    def test_credential_failure_returns_error(self, monkeypatch):
        monkeypatch.setattr(
            accounts,
            "get_delegated_credentials",
            MagicMock(side_effect=FileNotFoundError("key gone")),
        )
        service, err = auth.get_gmail_service()
        assert service is None
        assert err.startswith("Service account auth failed for a@x.com")
        assert "key gone" in err

    def test_build_failure_returns_error(self, monkeypatch):
        monkeypatch.setattr(accounts, "get_delegated_credentials", MagicMock())
        monkeypatch.setattr(auth, "build", MagicMock(side_effect=RuntimeError("boom")))
        service, err = auth.get_gmail_service()
        assert service is None
        assert "Service account auth failed" in err and "boom" in err
