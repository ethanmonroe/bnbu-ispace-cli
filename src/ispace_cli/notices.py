"""Account-scoped incremental iSpace, School Mail, and deadline notices backed by SQLite."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import time
from typing import Any

from . import notice_state
from .client import ISpaceClient, ISpaceError
from .textinfo import notice_source

FIRST_RUN_DAYS = 7


def _ispace_scope(c: ISpaceClient) -> str:
    return f"ispace:{c.site_url}:{c.userid()}"


def _new_notices(
    c: ISpaceClient,
    mark_seen: bool = True,
    now: float = 0,
    mail_from: str = "",
    *,
    desktop: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    now = now or time.time()
    fresh: list[dict[str, Any]] = []
    scopes: list[str] = []
    sources: dict[str, Any] = {}
    first_checks: list[bool] = []

    # 1. iSpace notifications & announcements
    try:
        scope = _ispace_scope(c)
        scopes.append(scope)
        for source in ("announcement", "notification"):
            since = now - FIRST_RUN_DAYS * 86400
            if source == "notification":
                cp = notice_state.scan_since(scope, source)
                if cp is not None:
                    since = cp
            items, errors = notice_source(c, source, int(since))
            boundary = None
            if source == "notification":
                boundary = min(max((item["ts"] for item in items), default=int(since)), int(now))
            if errors:
                sources[source] = {"status": "partial" if items else "error", "error": "; ".join(errors)}
                if not items:
                    continue
            else:
                sources[source] = {"status": "ok"}
            first, claimed = notice_state.process(
                scope,
                source,
                items,
                now,
                mark_seen=mark_seen,
                complete=not errors,
                desktop=desktop,
                first_days=FIRST_RUN_DAYS,
                checkpoint=boundary,
            )
            fresh.extend(claimed)
            first_checks.append(first)
            sources[source]["first_run"] = first
    except (ISpaceError, OSError, sqlite3.Error) as exc:
        sources["ispace"] = {"status": "error", "error": str(exc)}

    # 2. Optional BNBU School Mail (Tencent Exmail ActiveSync)
    try:
        from .mail import tools as mail
        from .mail.eas import MailError, MailNotConfigured, account_key

        try:
            mailbox = mail.client()
            m_scope = "mail:" + account_key(mailbox.user, mailbox.host)
            m_items = mail.inbox_for_notices(mailbox)
            scopes.append(m_scope)
            first, claimed = notice_state.process(
                m_scope,
                "mail",
                m_items,
                now,
                mark_seen=mark_seen,
                desktop=desktop,
                first_days=FIRST_RUN_DAYS,
                fixed_baseline=True,
                eligible=lambda item: mail.sender_matches(item.get("from") or "", mail_from),
            )
            sources["mail"] = {"status": "ok", "first_run": first}
            if not first_checks:
                first_checks.append(first)
            fresh.extend(claimed)
        except MailNotConfigured:
            sources["mail"] = {"status": "unconfigured"}
        except (MailError, OSError, sqlite3.Error) as exc:
            sources["mail"] = {"status": "error", "error": str(exc)}
    except ImportError:
        sources["mail"] = {"status": "unconfigured"}

    result: dict[str, Any] = {
        "first_run": bool(first_checks) and all(first_checks),
        "notices": sorted(fresh, key=lambda item: item.get("ts") or 0, reverse=True),
        "sources": sources,
    }
    if "error" in (sources.get("mail") or {}):
        result["mail_error"] = sources["mail"]["error"]
    return result, scopes


def new_notices(c: ISpaceClient, mark_seen: bool = True, now: float = 0, mail_from: str = "") -> dict[str, Any]:
    result, _ = _new_notices(c, mark_seen, now, mail_from)
    return result


def mark_notices_seen(c: ISpaceClient) -> dict[str, Any]:
    result = new_notices(c, mark_seen=True)
    return {
        "ok": all(src.get("status") in ("ok", "unconfigured") for src in result["sources"].values()),
        "sources": result["sources"],
    }


def due_soon(c: ISpaceClient, hours: float, now: float = 0, *, desktop: bool = False) -> list[dict[str, Any]]:
    now = now or time.time()
    source, rows = c.upcoming_deadlines(days=max(1.0, hours / 24 + 1), include_overdue=False)
    scope = f"ispace:{c.site_url}:deadlines"
    items = [
        dict(row, key=f"{row.get('cmid') or row.get('uid') or row.get('name')}:{row['due_ts']}")
        for row in rows
        if 0 <= row["due_ts"] - now <= hours * 3600
    ]
    _, fresh = notice_state.process(scope, "due", items, now, first_days=None, desktop=desktop)
    return [{k: v for k, v in row.items() if k != "key"} for row in fresh]


def notify(title: str, body: str) -> bool:
    if sys.platform == "darwin":
        cmd = [
            "osascript",
            "-e",
            "on run argv",
            "-e",
            "display notification (item 2 of argv) with title (item 1 of argv)",
            "-e",
            "end run",
            title,
            body,
        ]
    elif sys.platform.startswith("linux"):
        cmd = ["notify-send", "--", title, body]
    else:
        return False
    try:
        return subprocess.run(cmd, capture_output=True, timeout=15).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def watch(
    c: ISpaceClient,
    interval: float = 30.0,
    deadlines: float = 0.0,
    once: bool = False,
    mail_from: str = "",
) -> list[str]:
    while True:
        lines: list[str] = []
        result, scopes = _new_notices(c, mark_seen=True, mail_from=mail_from, desktop=True)
        for n in result["notices"]:
            group = n.get("from") if n.get("source") == "mail" else n.get("course")
            lines.append(f"{n.get('date', '')} {n.get('source', '')} [{group or ''}]: {n.get('title', '')}")
        if deadlines > 0:
            try:
                for r in due_soon(c, deadlines, desktop=True):
                    lines.append(f"DUE {r.get('due')} ({r.get('in')}): {r.get('course')} / {r.get('name')}")
            except (ISpaceError, OSError, sqlite3.Error) as e:
                print(f"deadlines: {e}", file=sys.stderr)
        for ln in lines:
            print(ln, flush=True)
        batch = notice_state.pending(scopes)
        if batch:
            body = f"{len(batch)} new: " + "; ".join(title for _, title in batch[:3])
            if notify("BNBU iSpace", body):
                notice_state.ack(row_id for row_id, _ in batch)
        if once:
            return lines
        time.sleep(max(interval, 1.0) * 60)
