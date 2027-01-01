"""R-14: find a statement PDF that moved, by content rather than by path.

Candidates are every ``*.pdf`` under the given roots whose extracted text satisfies
``parser_cls.can_parse``; the one whose period and masked account (as the parser itself
parses them) both match is returned.  Nothing here prints or logs a path, name or digit.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
from collections.abc import Iterable
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_META_CACHE: dict[tuple[str, Path], tuple[str, str] | None] = {}
_CACHE_VERSION = 1
_PERSIST: dict | None = None
_STATE = {"dirty": False}  # unsaved cache changes (a dict, so no 'global' is needed)


def _enabled() -> bool:
    return os.environ.get("FI_LOCATOR_CACHE", "1") != "0"


_DIR_OVERRIDE: Path | None = None
_READ_ONLY = False


@contextlib.contextmanager
def cache_dir_override(path: Path, *, read_only: bool = False):
    """Scoped cache directory.  ``read_only`` loads entries but never writes (new
    extractions stay in memory).  Exit restores the previous dir and clears memory."""
    global _DIR_OVERRIDE, _READ_ONLY
    flush()
    prev = (_DIR_OVERRIDE, _READ_ONLY)
    _DIR_OVERRIDE, _READ_ONLY = Path(path), read_only
    clear_cache()
    try:
        yield
    finally:
        flush()
        _DIR_OVERRIDE, _READ_ONLY = prev
        clear_cache()


def _cache_dir() -> Path:
    if _DIR_OVERRIDE is not None:
        return _DIR_OVERRIDE
    from ledger_agent.core import config

    return Path(config.DATA_DIR) / "cache"


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _salt() -> bytes:
    sp = _cache_dir() / "statement_locator.salt"
    try:
        v = sp.read_bytes()
        if v:
            return v
    except OSError:
        # No readable salt yet (missing file, permissions, transient I/O): create one
        # below, unless the cache is read-only.
        pass
    if _READ_ONLY:
        raise OSError("read-only locator cache has no salt")
    v = secrets.token_hex(32).encode()
    _atomic_write(sp, v)
    return v


def _account_key(acct: str) -> str:
    """HMAC of the normalised masked account; with the cache off, a process-local key."""
    n = _norm(acct).encode()
    if not _enabled():
        return hashlib.sha256(b"local:" + n).hexdigest()
    try:
        return hmac.new(_salt(), n, hashlib.sha256).hexdigest()
    except OSError:
        return hashlib.sha256(b"local:" + n).hexdigest()


def _load() -> dict:
    global _PERSIST
    if _PERSIST is None:
        _PERSIST = {}
        try:
            data = json.loads((_cache_dir() / "statement_locator.json").read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("v") == _CACHE_VERSION:
                ent = data.get("entries")
                if isinstance(ent, dict):
                    _PERSIST = ent
        except (OSError, ValueError):
            # Persistence is best-effort: a missing, unreadable or malformed cache file
            # just means a cold (empty) in-memory cache.
            pass
    return _PERSIST


def flush() -> None:
    if _READ_ONLY or not (_enabled() and _STATE["dirty"] and _PERSIST is not None):
        return
    try:
        _atomic_write(_cache_dir() / "statement_locator.json",
                      json.dumps({"v": _CACHE_VERSION, "entries": _PERSIST}).encode())
        _STATE["dirty"] = False
    except OSError:
        # Persistence is best-effort: a failed write keeps the in-memory cache usable.
        pass


def clear_cache() -> None:
    global _PERSIST
    _META_CACHE.clear()
    _PERSIST = None
    _STATE["dirty"] = False


def _extract_text(path: Path) -> str | None:
    from ledger_agent.core.parsers.base import BaseStatementParser

    try:
        return BaseStatementParser.extract_text(path)
    except Exception:  # noqa: BLE001 - unreadable PDFs are simply not candidates
        return None


def _parse_meta(parser_cls, path: Path) -> tuple[str, str] | None:
    """(period, masked account) exactly as the parser's own parse() reports them."""
    try:
        res = parser_cls().parse(path)
        return str(res.statement_period), str(res.account_number_masked or "")
    except Exception:  # noqa: BLE001
        return None


def _norm(acct: str) -> str:
    return re.sub(r"[^0-9A-Za-z]", "", acct or "")


def _pid(parser_cls) -> str:
    return getattr(parser_cls, "PARSER_ID", "") or parser_cls.__name__


def _slot(parser_cls, path: Path) -> dict | None:
    """The persistent per-parser record for ``path`` (None when the cache is off or
    the file cannot be stat'ed).  A size/mtime change drops the whole file entry."""
    if not _enabled():
        return None
    try:
        st = path.stat()
        key = str(path.resolve())
    except OSError:
        return None
    ent = _load()
    cur = ent.get(key)
    if (not isinstance(cur, dict) or cur.get("size") != st.st_size
            or cur.get("mtime_ns") != st.st_mtime_ns
            or not isinstance(cur.get("p"), dict)):
        cur = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "p": {}}
        ent[key] = cur
        _STATE["dirty"] = True
    return cur["p"].setdefault(_pid(parser_cls), {})


def _claims(parser_cls, path: Path) -> bool:
    slot = _slot(parser_cls, path)
    if slot is not None and isinstance(slot.get("can_parse"), bool):
        return slot["can_parse"]
    text = _extract_text(path)
    ok = text is not None and bool(parser_cls.can_parse(text))
    if slot is not None:
        slot["can_parse"] = ok
        _STATE["dirty"] = True
    return ok


def _meta(parser_cls, path: Path) -> tuple[str, str] | None:
    """(period, account_key); the key is an HMAC, never the account string."""
    key = (_pid(parser_cls), path)
    if key in _META_CACHE:
        return _META_CACHE[key]
    slot = _slot(parser_cls, path)
    if slot is not None and "statement_period" in slot:
        val = (slot["statement_period"], slot.get("account_key", "")) \
            if slot["statement_period"] is not None else None
    else:
        raw = _parse_meta(parser_cls, path)
        val = (raw[0], _account_key(raw[1])) if raw else None
        if slot is not None:
            slot["statement_period"] = val[0] if val else None
            slot["account_key"] = val[1] if val else None
            _STATE["dirty"] = True
    _META_CACHE[key] = val
    return val


def candidates(parser_cls, roots: Iterable[Path]) -> list[Path]:
    """PDFs under ``roots`` (deduplicated, sorted) that ``parser_cls`` claims."""
    seen: set[Path] = set()
    out: list[Path] = []
    for root in roots:
        try:
            if not Path(root).is_dir():
                continue
            found = sorted(Path(root).rglob("*.pdf"))
        except OSError:
            continue
        for p in found:
            rp = p.resolve()
            if rp in seen:
                continue
            seen.add(rp)
            if _claims(parser_cls, p):
                out.append(p)
    return out


def locate(parser_cls, statement_period: str, account_masked: str,
           roots: Iterable[Path]) -> Path | None:
    """The first PDF (roots in the order given) matching both period and account."""
    if not _norm(account_masked):
        return None
    want = _account_key(account_masked)
    try:
        for p in candidates(parser_cls, roots):
            meta = _meta(parser_cls, p)
            if meta and meta[0] == statement_period and meta[1] == want:
                return p
        return None
    finally:
        flush()


def roots_for(stored: str | Path | None, extra_roots: Iterable[Path] = ()) -> list[Path]:
    """Search roots in order: stored folder, stored path's top-level repo folder,
    ``config.STATEMENTS_DIR``, then ``extra_roots``."""
    roots: list[Path] = []
    if stored:
        sp = Path(stored)
        try:
            if sp.parent.is_dir():
                roots.append(sp.parent)
            rel = sp.resolve().relative_to(_REPO)
            if len(rel.parts) > 1:
                roots.append(_REPO / rel.parts[0])
        except (OSError, ValueError):
            # Best-effort root derivation: skip a stored path that cannot be resolved or
            # lies outside the repo; the remaining roots still apply.
            pass
    try:
        from ledger_agent.core import config

        roots.append(Path(config.STATEMENTS_DIR))
    except Exception:  # noqa: BLE001
        pass
    roots.extend(Path(r) for r in extra_roots)
    return roots


def find_statement(parser_cls, statement_period: str, account_masked: str,
                   stored: str | Path | None, extra_roots: Iterable[Path] = ()) -> Path | None:
    """The stored path if it is a file, else a content-matched PDF, else None."""
    try:
        if stored and Path(stored).is_file():
            return Path(stored)
    except OSError:
        # The stored path may be unreadable (permissions, stale mount): fall back to
        # content-based discovery below.
        pass
    return locate(parser_cls, statement_period, account_masked,
                  roots_for(stored, extra_roots))
