"""P-20: names to mask come from the system password store, never from a file.

A fake ``keyring`` module stands in for the real one; synthetic names only.
"""
from __future__ import annotations

import logging
import sys
from types import SimpleNamespace

import pytest

from ledger_agent.cli import main as cli
from ledger_agent.core import name_store, privacy

COMPANY = "Zorvexa Haldenby Group"
P1, P2 = "Quillona Abernastic", "Tamsinel Verholtz"


class NoKeyringError(Exception):
    pass


class FakeKeyring:
    def __init__(self):
        self.data: dict = {}
        self.error: Exception | None = None
        self.reads = 0
        self.backend: object = self

    def get_keyring(self):
        return self.backend

    def get_password(self, service, account):
        self.reads += 1
        if self.error:
            raise self.error
        return self.data.get((service, account))

    def set_password(self, service, account, value):
        if self.error:
            raise self.error
        self.data[(service, account)] = value

    def delete_password(self, service, account):
        del self.data[(service, account)]


@pytest.fixture
def store(monkeypatch):
    fake = FakeKeyring()
    monkeypatch.setitem(sys.modules, "keyring", fake)
    monkeypatch.setenv("FI_NAME_STORE", "on")
    for name in ("FI_PRIVACY_ENTITY_NAME", "FI_PARTNER_1_NAME", "FI_PARTNER_2_NAME"):
        monkeypatch.delenv(name, raising=False)
    privacy.refresh_protected_names()
    yield fake
    privacy.refresh_protected_names()


def test_stored_names_are_masked_and_unblock_remote_ai(store):
    assert not privacy.protected_names_configured()
    name_store.save([COMPANY], [P1, P2])
    privacy.require_configured_names()
    text, _ = privacy.redact(f"{COMPANY} paid {P1} and {P2}", scope="openai")
    for word in (COMPANY + " " + P1 + " " + P2).split():
        if word != "Group":
            assert word not in text


def test_the_store_is_read_once(store):
    name_store.save([COMPANY], [P1, P2])
    for _ in range(3):
        privacy.redact("x", scope="openai")
    assert store.reads == 1


def test_off_switch_and_missing_package(store, monkeypatch):
    name_store.save([COMPANY], [P1, P2])
    monkeypatch.setenv("FI_NAME_STORE", "off")
    assert name_store.load() == ()
    monkeypatch.setenv("FI_NAME_STORE", "on")
    monkeypatch.setitem(sys.modules, "keyring", None)
    name_store.refresh()
    assert name_store.load() == () and not name_store.unavailable()
    with pytest.raises(name_store.NameStoreError, match="pip install keyring"):
        name_store.save([COMPANY], [P1, P2])


def test_a_locked_store_fails_closed_without_values(store, caplog):
    store.error = RuntimeError(COMPANY)
    name_store.refresh()
    with caplog.at_level(logging.DEBUG):
        assert privacy.protected_names_unavailable()
        with pytest.raises(privacy.PrivacyLeakError) as exc:
            privacy.redact("anything", scope="openai")
        with pytest.raises(name_store.NameStoreError) as err:
            name_store.save([COMPANY], [P1, P2])
    for text in (caplog.text, str(exc.value), str(err.value)):
        assert "Zorvexa" not in text


def test_no_password_store_on_this_computer_is_not_a_failure(store):
    store.error = NoKeyringError()
    name_store.refresh()
    assert name_store.load() == () and not name_store.unavailable()


def test_a_backend_that_writes_plain_files_is_refused(store):
    store.backend = type("Plain", (), {"__module__": "keyrings.alt.file"})()
    with pytest.raises(name_store.NameStoreError, match="no secure password store"):
        name_store.save([COMPANY], [P1, P2])
    assert not store.data


def _type(monkeypatch, *answers):
    left = list(answers)
    monkeypatch.setattr("getpass.getpass", lambda _prompt="": left.pop(0))
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))


def test_cli_set_status_clear_never_print_a_name(store, monkeypatch, capsys):
    # a typo, then a placeholder: both are asked again
    _type(monkeypatch, COMPANY, COMPANY + "x", COMPANY, COMPANY, "Partner A", P1, P1, P2, P2, "")
    assert cli.cmd_names(["set"]) == 0
    assert cli.cmd_names(["status"]) == 0
    out = capsys.readouterr().out
    assert "partners 2" in out and "Ready for remote AI: yes" in out
    assert cli.cmd_names(["clear"]) == 0 and not store.data
    assert cli.cmd_names(["clear"]) == 0
    assert cli.cmd_names(["set", P1]) == 1
    out += capsys.readouterr().out
    assert not any(w in out for w in ("Zorvexa", "Quillona", "Tamsinel"))


def test_cli_set_needs_a_terminal_and_cancel_saves_nothing(store, monkeypatch):
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    assert cli.cmd_names(["set"]) == 1
    _type(monkeypatch)

    def cancel(_prompt=""):
        raise KeyboardInterrupt

    monkeypatch.setattr("getpass.getpass", cancel)
    assert cli.cmd_names(["set"]) == 1
    assert not store.data
