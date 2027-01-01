"""
core/name_store.py  –  The names to mask, kept in the computer's password store (P-20)
──────────────────────────────────────────────────────────────────────────────────────
The firewall can mask the company's and the partners' names only if it knows them.  This
keeps them in the system password store (macOS Keychain, Windows Credential Manager, Linux
Secret Service) through the optional ``keyring`` package, so no file holds them.

``ledger names set`` writes them from a hidden prompt.  Values are for in-process matching:
never logged, printed or written anywhere else.  ``FI_NAME_STORE=off`` disables the store.

Limit: the store encrypts at rest and locks with the user's login.  A program running as the
same user may still be allowed to read the entry.
"""
from __future__ import annotations

import json
import logging
import os

SERVICE = "ledger-agent"
ACCOUNT = "protected-names"
_log = logging.getLogger("fi.privacy")


class NameStoreError(RuntimeError):
    """The password store cannot be used.  The message never carries a value."""


class _Cache:
    loaded: bool = False
    names: tuple[tuple[str, str], ...] = ()
    unavailable: bool = False


def enabled() -> bool:
    return os.environ.get("FI_NAME_STORE", "on").strip().lower() not in ("off", "0", "false")


def _keyring():
    """The keyring module, or None when it is not installed."""
    try:
        import keyring
    except ImportError:
        return None
    return keyring


def _usable_keyring():
    kr = _keyring()
    if kr is None:
        raise NameStoreError('The "keyring" package is not installed: pip install keyring')
    # keyrings.alt backends keep secrets in plain or weakly protected files.
    if type(kr.get_keyring()).__module__.startswith(("keyrings.alt", "keyring.backends.fail",
                                                     "keyring.backends.null")):
        raise NameStoreError("This computer has no secure password store that can be used.")
    return kr


def refresh() -> None:
    _Cache.loaded, _Cache.names, _Cache.unavailable = False, (), False


def load() -> tuple[tuple[str, str], ...]:
    """(kind, name) pairs, kind "entity" or "person"; read once per process."""
    if not enabled():
        return ()
    if _Cache.loaded:
        return _Cache.names
    _Cache.loaded = True  # set first: logging below may call redact(), which calls load()
    kr = _keyring()
    if kr is None:
        return ()
    try:
        raw = kr.get_password(SERVICE, ACCOUNT)
        if raw:
            data = json.loads(raw)
            _Cache.names = tuple(
                [("entity", str(n)) for n in data.get("entity", []) if n]
                + [("person", str(n)) for n in data.get("partners", []) if n])
    except Exception as exc:  # noqa: BLE001
        # No password store on this computer means no names are kept there.  Any other
        # failure (locked, denied, damaged) means names exist that cannot be read.
        if type(exc).__name__ != "NoKeyringError":
            _Cache.unavailable = True
        _log.debug("name store not read (%s)", type(exc).__name__)
    return _Cache.names


def unavailable() -> bool:
    """True if the store may hold names but could not be read: callers fail closed."""
    load()
    return _Cache.unavailable


def save(entities: list[str], partners: list[str]) -> None:
    kr = _usable_keyring()
    try:
        kr.set_password(SERVICE, ACCOUNT,
                        json.dumps({"entity": entities, "partners": partners}))
    except Exception as exc:  # noqa: BLE001
        raise NameStoreError(f"The password store refused ({type(exc).__name__}).") from None
    refresh()


def clear() -> bool:
    """Delete the entry; False when there was none."""
    kr = _usable_keyring()
    try:
        if kr.get_password(SERVICE, ACCOUNT) is None:
            return False
        kr.delete_password(SERVICE, ACCOUNT)
    except Exception as exc:  # noqa: BLE001
        raise NameStoreError(f"The password store refused ({type(exc).__name__}).") from None
    refresh()
    return True
