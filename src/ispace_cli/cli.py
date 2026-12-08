#!/usr/bin/env python3
"""Unified BNBU CLI for AI Agents: iSpace (WebSession + iCal), School Mail (ActiveSync), MIS & OA."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from . import notices, textinfo
from .client import (
    DEFAULT_BASE_URL,
    KEYRING_SERVICE,
    DiskCache,
    ISpaceClient,
    ISpaceError,
    SessionExpiredError,
    SessionStore,
    get_optional_credentials,
    now_iso,
)
from .parsers import (
    format_assignment,
    format_course_tree,
    format_courses,
    format_ddl,
    format_discussion,
    format_folder,
    format_forum,
    format_notifications,
    format_page,
    format_status,
    parse_assignment_html,
    parse_discussion_html,
    parse_folder_html,
    parse_forum_html,
    parse_page_html,
)


def _out(as_json: bool, payload: Any, compact_text: str) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(compact_text)


# ---------- Core iSpace Handlers ----------


def cmd_status(client: ISpaceClient, args: argparse.Namespace) -> int:
    st = client.state
    has_creds = get_optional_credentials() is not None
    relogin_state = (
        "blocked (anti-lockout)"
        if st.get("relogin_blocked")
        else ("enabled" if (has_creds and client.auto_relogin) else "disabled")
    )
    info: dict[str, Any] = {
        "base_url": client.base_url(),
        "has_cookie": bool(st.get("moodle_session") or os.environ.get("ISPACE_COOKIE")),
        "session_expired": bool(st.get("session_expired")),
        "relogin_blocked": bool(st.get("relogin_blocked")),
        "auto_relogin": relogin_state,
        "expired_at": st.get("expired_at"),
        "expired_reason": st.get("expired_reason"),
        "has_ical": bool(st.get("ical_url") or os.environ.get("ISPACE_ICAL_URL")),
        "userid": st.get("userid"),
        "logged_in": False,
        "timeremaining": None,
        "cache": client.cache.stats(),
    }
    if (info["has_cookie"] and not info["session_expired"]) or client.can_auto_relogin():
        try:
            rem = client.session_remaining()
            st = client.state
            info["logged_in"] = True
            info["has_cookie"] = bool(st.get("moodle_session"))
            info["session_expired"] = False
            info["relogin_blocked"] = False
            info["userid"] = rem.get("userid")
            info["timeremaining"] = rem.get("timeremaining")
        except SessionExpiredError as e:
            st = client.state
            info["session_expired"] = True
            info["relogin_blocked"] = bool(st.get("relogin_blocked"))
            info["auto_relogin"] = "blocked (anti-lockout)" if info["relogin_blocked"] else relogin_state
            info["expired_at"] = st.get("expired_at")
            info["expired_reason"] = str(e)
            _out(args.json, info, format_status(info))
            return 2
    _out(args.json, info, format_status(info))
    return 0 if info["logged_in"] else 2


def cmd_keepalive(client: ISpaceClient, args: argparse.Namespace) -> int:
    try:
        touched = client.touch_session()
        rem = client.session_remaining()
        res = {
            "ok": bool(touched),
            "userid": rem.get("userid"),
            "timeremaining": rem.get("timeremaining"),
            "timestamp": now_iso(),
        }
        if not args.quiet:
            _out(args.json, res, f"OK: session touched (userid={res['userid']}, remaining={res['timeremaining']}s)")
        return 0
    except SessionExpiredError as e:
        st = client.state
        notified = False
        if args.webhook and not st.get("notified_expired_at"):
            msg = (
                f"[ispace-cli] BNBU iSpace MoodleSession expired ({e}). "
                "Please run push-auth-from-mac.sh to refresh. iCal fallback remains active if configured."
            )
            notified = client.notify_webhook(args.webhook, msg)
            if notified:
                client.store.update(notified_expired_at=now_iso())
        res = {
            "ok": False,
            "error": e.error_code,
            "message": str(e),
            "webhook_notified": notified,
            "has_ical": bool(st.get("ical_url")),
        }
        if not args.quiet or args.json:
            _out(args.json, res, f"SESSION_EXPIRED: {e}")
        return 2


def cmd_courses(client: ISpaceClient, args: argparse.Namespace) -> int:
    courses = client.courses(include_all=args.all)
    _out(args.json, {"count": len(courses), "courses": courses}, format_courses(courses))
    return 0


def cmd_ddl(client: ISpaceClient, args: argparse.Namespace) -> int:
    used_source, events = client.upcoming_deadlines(days=args.days, include_overdue=args.overdue, source=args.source)
    payload = {"source": used_source, "days": args.days, "count": len(events), "events": events}
    _out(args.json, payload, format_ddl(events, used_source, args.days))
    return 0


def cmd_course(client: ISpaceClient, args: argparse.Namespace) -> int:
    tree = client.course_state(args.course_id)
    mods = [cm for cm in tree.get("cm", []) if not args.type or cm.get("module") == args.type]
    payload = {"course_id": int(args.course_id), "sections": tree.get("section", []), "modules": mods}
    _out(args.json, payload, format_course_tree(args.course_id, tree, mod_filter=args.type))
    return 0


def cmd_assignments(client: ISpaceClient, args: argparse.Namespace) -> int:
    cids = [args.course] if args.course else None
    rows = textinfo.list_assignments(client, courseids=cids, detailed=args.detailed)
    lines = [f"# Assignments ({len(rows)})"]
    for r in rows:
        due = r.get("due") or "no due date"
        done = " [done]" if r.get("completed") else ""
        lines.append(f"- [{due}] {r.get('course')} | {r.get('name')} (cmid={r.get('cmid')}){done}")
    _out(args.json, {"count": len(rows), "assignments": rows}, "\n".join(lines))
    return 0


def cmd_assign(client: ISpaceClient, args: argparse.Namespace) -> int:
    page_html = client.get_html(f"/mod/assign/view.php?id={args.cmid}", cache_key=f"assign_{args.cmid}", ttl=600)
    data = parse_assignment_html(page_html, args.cmid)
    _out(args.json, data, format_assignment(data))
    return 0


def cmd_page(client: ISpaceClient, args: argparse.Namespace) -> int:
    page_html = client.get_html(f"/mod/page/view.php?id={args.cmid}", cache_key=f"page_{args.cmid}", ttl=1800)
    data = parse_page_html(page_html, args.cmid)
    _out(args.json, data, format_page(data))
    return 0


def cmd_folder(client: ISpaceClient, args: argparse.Namespace) -> int:
    page_html = client.get_html(f"/mod/folder/view.php?id={args.cmid}", cache_key=f"folder_{args.cmid}", ttl=900)
    data = parse_folder_html(page_html, args.cmid, base_url=client.base_url())
    _out(args.json, data, format_folder(data))
    return 0


def cmd_forum(client: ISpaceClient, args: argparse.Namespace) -> int:
    page_html = client.get_html(f"/mod/forum/view.php?id={args.cmid}", cache_key=f"forum_{args.cmid}", ttl=600)
    data = parse_forum_html(page_html, args.cmid, limit=args.limit)
    _out(args.json, data, format_forum(data))
    return 0


def cmd_discussion(client: ISpaceClient, args: argparse.Namespace) -> int:
    page_html = client.get_html(
        f"/mod/forum/discuss.php?d={args.discussion_id}",
        cache_key=f"discussion_{args.discussion_id}",
        ttl=900,
    )
    data = parse_discussion_html(page_html, args.discussion_id)
    _out(args.json, data, format_discussion(data))
    return 0


def cmd_announcements(client: ISpaceClient, args: argparse.Namespace) -> int:
    cids = [args.course] if args.course else None
    posts = textinfo.announcements(
        client,
        courseids=cids,
        per_forum=args.per_forum,
        max_chars=args.max_chars,
        fetch_body=args.body,
    )
    lines = [f"# Announcements ({len(posts)})"]
    for p in posts[: args.limit]:
        dt = f"[{p['date']}] " if p.get("date") else ""
        lines.append(f"- [d={p['discussion']}] {dt}{p.get('course')} | {p.get('title')}")
    _out(args.json, {"count": len(posts), "announcements": posts[: args.limit]}, "\n".join(lines))
    return 0


def cmd_course_text(client: ISpaceClient, args: argparse.Namespace) -> int:
    cids = [args.course] if args.course else None
    items = textinfo.course_text(client, courseids=cids, max_chars=args.max_chars, include_pages=not args.no_pages)
    lines = [f"# Course Text ({len(items)} items)"]
    for it in items:
        lines.append(f"\n## [{it['kind']} cmid={it['cmid']}] {it['course']} — {it['name']}")
        lines.append((it.get("text") or "")[:400])
    _out(args.json, {"count": len(items), "items": items}, "\n".join(lines))
    return 0


def cmd_notifications(client: ISpaceClient, args: argparse.Namespace) -> int:
    payload = textinfo.notifications(client, limit=args.limit, unread_only=args.unread)
    _out(args.json, payload, format_notifications(payload))
    return 0


def cmd_search_text(client: ISpaceClient, args: argparse.Namespace) -> int:
    cids = [args.course] if args.course else None
    kws = args.keywords or None
    hits = textinfo.search_text(
        client,
        keywords=kws,
        courseids=cids,
        include_announcements=not args.no_announcements,
        include_pages=args.pages,
        include_notifications=not args.no_notifications,
    )
    label = ", ".join(kws) if kws else "exam/midterm/final/quiz (default)"
    lines = [f"# Search `{label}` ({len(hits)} matches)"]
    if not hits:
        lines.append("- (no matches)")
    for h in hits:
        ref = f"cmid={h['cmid']}" if h.get("cmid") else (f"d={h['discussion']}" if h.get("discussion") else "")
        course = h.get("course") or "-"
        snip = (h.get("snippets") or [""])[0][:140]
        lines.append(f"- [{h['source']} {ref}] {course} | {h['title']} :: {snip}")
    _out(args.json, {"keywords": kws, "count": len(hits), "matches": hits}, "\n".join(lines))
    return 0


def cmd_new_notices(client: ISpaceClient, args: argparse.Namespace) -> int:
    res = notices.new_notices(client, mark_seen=not args.no_mark_seen, mail_from=args.mail_from or "")
    lines = [f"# New Notices (count={len(res['notices'])}, first_run={res['first_run']})"]
    if not res["notices"]:
        lines.append("- (no new notices)")
    for n in res["notices"]:
        grp = n.get("from") if n.get("source") == "mail" else (n.get("course") or "-")
        lines.append(f"- [{n.get('date', '')}] ({n.get('source')}) {grp} | {n.get('title')}")
    _out(args.json, res, "\n".join(lines))
    return 0


def cmd_mark_notices_seen(client: ISpaceClient, args: argparse.Namespace) -> int:
    res = notices.mark_notices_seen(client)
    _out(args.json, res, f"Marked notices seen: ok={res['ok']}")
    return 0 if res["ok"] else 1


def cmd_watch(client: ISpaceClient, args: argparse.Namespace) -> int:
    notices.watch(
        client,
        interval=args.interval,
        deadlines=args.deadlines,
        once=args.once,
        mail_from=args.mail_from or "",
    )
    return 0


def cmd_download(client: ISpaceClient, args: argparse.Namespace) -> int:
    out_dir = Path(args.output).expanduser()
    res = client.download(args.target, out_dir, filename=args.name)
    _out(args.json, res, f"Downloaded {res['filename']} ({res['bytes']} bytes) -> {res['path']}")
    return 0


def cmd_cache(client: ISpaceClient, args: argparse.Namespace) -> int:
    if args.cache_action == "clear":
        removed = client.cache.clear()
        _out(args.json, {"cleared": removed}, f"Cleared {removed} cache entries.")
    else:
        st = client.cache.stats()
        _out(args.json, st, f"Cache: {st['entries']} entries in {st['dir']}")
    return 0


def cmd_auth(client: ISpaceClient, args: argparse.Namespace) -> int:
    if args.auth_action == "import":
        cookie = args.cookie
        ical_url = args.ical
        base_url = args.base_url
        if not cookie and not ical_url and not sys.stdin.isatty():
            raw_in = sys.stdin.read().strip()
            if raw_in.startswith("{"):
                obj = json.loads(raw_in)
                cookie = obj.get("moodle_session") or obj.get("cookie")
                ical_url = obj.get("ical_url") or ical_url
                base_url = obj.get("base_url") or base_url
            elif raw_in:
                cookie = raw_in

        st = client.state
        if base_url:
            st["base_url"] = base_url.rstrip("/")
        if cookie:
            m = re.search(r"MoodleSession=([^;\s\"']+)", cookie)
            st["moodle_session"] = m.group(1) if m else cookie.strip()
            st["sesskey"] = None
            st["session_expired"] = False
            st["relogin_blocked"] = False
            st["expired_at"] = None
            st["expired_reason"] = None
            st["notified_expired_at"] = None
        if ical_url:
            st["ical_url"] = ical_url.strip()
        if not cookie and not ical_url:
            raise ISpaceError("Provide --cookie, --ical, or pipe JSON/cookie via stdin.")
        client.store.save(st)
        res = {
            "ok": True,
            "config_path": str(client.store.path),
            "has_cookie": bool(st.get("moodle_session")),
            "has_ical": bool(st.get("ical_url")),
            "circuit_breaker": False,
        }
        _out(args.json, res, f"Auth saved to {client.store.path} (chmod 600).")
        return 0

    if args.auth_action == "gen-ical":
        ical_url = client.generate_ical_url()
        masked = re.sub(r"(authtoken=)[^&]+", r"\1REDACTED", ical_url)
        res = {"ok": True, "ical_url_masked": masked, "saved_to": str(client.store.path)}
        _out(args.json, res, f"Generated and saved permanent iCal URL: {masked}")
        return 0

    if args.auth_action == "relogin":
        res = client.relogin(force=True)
        _out(args.json, res, f"Re-logged in via {res['method']} (session refreshed).")
        return 0

    if args.auth_action == "reset-breaker":
        client.store.update(
            session_expired=False,
            relogin_blocked=False,
            expired_at=None,
            expired_reason=None,
            notified_expired_at=None,
            sesskey=None,
        )
        _out(args.json, {"ok": True, "circuit_breaker": False, "relogin_blocked": False}, "Circuit breaker reset.")
        return 0

    raise ISpaceError(f"Unknown auth action: {args.auth_action}")


# ---------- Optional MIS / OA Portal Handlers ----------


def _portal():
    try:
        from .portal import Portal
    except ImportError as e:
        raise ISpaceError("MIS/OA commands require `httpx`: pip install httpx") from e
    return Portal()


def cmd_login(client: ISpaceClient, args: argparse.Namespace) -> int:
    user = input("BNBU username (e.g. a123456789): ").strip()
    pw = getpass.getpass("BNBU password (hidden): ")
    if not user or not pw:
        raise ISpaceError("Username and password are required.")

    # Verify login against iSpace BEFORE persisting credentials
    login_res = client.relogin(username=user, password=pw, force=True)

    saved_keychain = False
    try:
        import keyring

        keyring.set_password(KEYRING_SERVICE, "username", user)
        keyring.set_password(KEYRING_SERVICE, "password", pw)
        saved_keychain = True
    except Exception:
        saved_keychain = False

    ical_ok = bool(client.state.get("ical_url"))
    if not ical_ok and not args.no_ical:
        try:
            client.generate_ical_url()
            ical_ok = True
        except ISpaceError:
            ical_ok = False

    res = {
        "ok": True,
        "method": login_res["method"],
        "keychain_saved": saved_keychain,
        "has_ical": ical_ok,
    }
    if saved_keychain:
        msg = (
            f"Logged in via {login_res['method']} and saved credentials to OS keychain for {user} "
            f"(auto-relogin enabled; iCal fallback={'ready' if ical_ok else 'not set'})."
        )
    else:
        msg = (
            f"Logged in via {login_res['method']} (session saved to {client.store.path}). "
            "No OS keychain detected; set ISPACE_USERNAME and ISPACE_PASSWORD env vars to enable auto-relogin."
        )
    _out(args.json, res, msg)
    return 0


def cmd_logout(client: ISpaceClient, args: argparse.Namespace) -> int:
    try:
        import keyring

        for svc in (KEYRING_SERVICE, "ispace-mcp"):
            for k in ("username", "password"):
                try:
                    keyring.delete_password(svc, k)
                except Exception:
                    pass
    except Exception:
        pass
    if args.clear_session:
        client.store.update(
            moodle_session=None,
            sesskey=None,
            session_expired=False,
            relogin_blocked=False,
        )
    _out(args.json, {"ok": True, "session_cleared": bool(args.clear_session)}, "Removed saved BNBU credentials from OS keychain.")
    return 0


def cmd_mis_timetable(_client: ISpaceClient, args: argparse.Namespace) -> int:
    data = _portal().mis_timetable(args.semester_id or "")
    _out(args.json, data, json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_mis_grades(_client: ISpaceClient, args: argparse.Namespace) -> int:
    data = _portal().mis_grades(args.academic_year_id or "")
    _out(args.json, data, json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_mis_evaluations(_client: ISpaceClient, args: argparse.Namespace) -> int:
    data = _portal().mis_evaluations()
    _out(args.json, data, json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_mis_evaluate(_client: ISpaceClient, args: argparse.Namespace) -> int:
    p = _portal()
    secs = p.mis_evaluations()
    course = args.course
    if course:
        secs = [s for s in secs if course == s["section_id"] or course.lower() in f"{s['course']} {s['instructor']}".lower()]
        if not secs:
            raise ISpaceError(f"No evaluation matches '{course}'.")
    pending = [s for s in secs if s["status"] == "pending"]
    if course and len(pending) != 1:
        raise ISpaceError("Already evaluated or ambiguous course match.")
    results = []
    for s in pending:
        from . import evaluation

        plan = evaluation.build_plan(
            evaluation.parse_form(p.mis_get("/mis/student/te/question.do", {"sectionId": s["section_id"]})),
            args.comment or "",
        )
        if not plan["problems"]:
            p.mis_post("/mis/student/te/submit.do", {"sectionId": s["section_id"]}, plan["payload"])
        results.append({"course": s["course"], "submitted": not plan["problems"], "problems": plan["problems"]})
    out = {"results": results, "still_pending": sum(s["status"] == "pending" for s in p.mis_evaluations())}
    _out(args.json, out, json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_oa_services(_client: ISpaceClient, args: argparse.Namespace) -> int:
    data = _portal().oa_services()
    _out(args.json, data, json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_leave_list(_client: ISpaceClient, args: argparse.Namespace) -> int:
    data = _portal().leave_list(args.limit)
    _out(args.json, data, json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_leave_detail(_client: ISpaceClient, args: argparse.Namespace) -> int:
    data = _portal().leave_detail(args.request_id)
    _out(args.json, data, json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_leave_form(_client: ISpaceClient, args: argparse.Namespace) -> int:
    data = _portal().leave_form()
    _out(args.json, data, json.dumps(data, ensure_ascii=False, indent=2))
    return 0


# ---------- Optional BNBU School Mail (Tencent Exmail ActiveSync) ----------


def cmd_mail(_client: ISpaceClient, args: argparse.Namespace) -> int:
    try:
        from .mail import tools as mail
        from .mail.eas import KEYRING_SERVICE as MAIL_KEYRING
        from .mail.eas import MailError
    except ImportError as e:
        raise ISpaceError("School mail commands require `httpx`: pip install httpx") from e

    sub = args.mail_cmd
    try:
        if sub == "login":
            import keyring

            user = input("BNBU mail address (full address): ").strip()
            pw = getpass.getpass("Client-specific password or mailbox password (hidden): ")
            if not user or not pw or "@" not in user:
                raise MailError("Valid full email address and password are required.")
            keyring.set_password(MAIL_KEYRING, "username", user)
            keyring.set_password(MAIL_KEYRING, "password", pw)
            mail.reset_client()
            print(f"Saved school mail credentials to OS keychain for {user}.")
            return 0
        if sub == "logout":
            import keyring

            for k in ("username", "password"):
                try:
                    keyring.delete_password(MAIL_KEYRING, k)
                except Exception:
                    pass
            mail.reset_client()
            print("Removed school mail credentials from OS keychain.")
            return 0
        if sub == "folders":
            res = mail.mail_folders()
        elif sub == "sync":
            res = mail.mail_sync(folder=args.folder or "", full=args.full)
        elif sub == "list":
            res = mail.mail_list(folder=args.folder or "Inbox", limit=args.limit, unread_only=args.unread_only)
        elif sub == "search":
            res = mail.mail_search(query=args.query, folder=args.folder or "", limit=args.limit)
        elif sub == "read":
            res = mail.mail_read(message_id=args.message_id, max_chars=args.max_chars)
        elif sub == "attachments":
            res = mail.mail_download_attachment(
                message_id=args.message_id,
                attachment_index=args.index,
                dest_dir=args.output or "",
            )
        elif sub == "send":
            res = mail.mail_send(
                to=args.to,
                subject=args.subject,
                body=args.body,
                cc=args.cc or "",
                reply_to_id=args.reply_to or "",
                attachments=args.attach or None,
                confirm=args.confirm,
            )
        else:
            raise ISpaceError(f"Unknown mail subcommand: {sub}")
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    except MailError as e:
        raise ISpaceError(str(e)) from None


def cmd_serve(_client: ISpaceClient, _args: argparse.Namespace) -> int:
    from . import server

    server.run()
    return 0


# ---------- Argument Parser ----------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="ispace",
        description="BNBU iSpace (WebSession + iCal), School Mail (ActiveSync), MIS & OA CLI for AI Agents.",
    )
    p.add_argument("--json", action="store_true", help="Output strict JSON")
    p.add_argument("--no-cache", action="store_true", help="Bypass local TTL cache")
    p.add_argument("--no-relogin", action="store_true", help="Disable automatic re-login on session expiry")
    p.add_argument("--config", type=str, default=None, help="Custom session.json path")
    p.add_argument("--cache-dir", type=str, default=None, help="Custom cache directory")

    sub = p.add_subparsers(dest="cmd", required=True)

    # Core status & keepalive
    sub.add_parser("status", aliases=["site-info"], help="Check session health, remaining TTL, and iCal status")

    ka = sub.add_parser("keepalive", help="Touch Moodle session to extend 2h idle timer (for cron)")
    ka.add_argument("--webhook", type=str, default=os.environ.get("ISPACE_ALERT_WEBHOOK"), help="Alert webhook on expiry")
    ka.add_argument("--quiet", action="store_true", help="Suppress normal output (for cron)")

    # Courses & DDL
    cs = sub.add_parser("courses", aliases=["list-courses"], help="List enrolled iSpace courses")
    cs.add_argument("--all", action="store_true", help="Include past/future courses")

    dl = sub.add_parser("ddl", aliases=["upcoming-deadlines"], help="List upcoming deadlines (auto iCal fallback)")
    dl.add_argument("--days", type=int, default=14, help="Lookahead window in days (default: 14)")
    dl.add_argument("--overdue", "--include-overdue", dest="overdue", action="store_true", help="Include recent overdue items")
    dl.add_argument("--source", choices=["auto", "ajax", "ical"], default="auto", help="Data source")

    co = sub.add_parser("course", aliases=["course-contents"], help="Show course sections and modules")
    co.add_argument("course_id", type=int, help="Moodle course ID")
    co.add_argument("--type", type=str, default=None, help="Filter module type (assign/folder/resource/page/forum/quiz)")

    # Assignments, pages, folders, forums
    asgs = sub.add_parser("assignments", aliases=["list-assignments"], help="List assignments across courses")
    asgs.add_argument("--course", type=int, default=None, help="Filter to one course ID")
    asgs.add_argument("--detailed", action="store_true", help="Also fetch submission status & description")

    asg = sub.add_parser("assign", aliases=["submission-status"], help="Read assignment description & submission status")
    asg.add_argument("cmid", type=int, help="Assignment course-module ID")

    pg = sub.add_parser("page", help="Read a Moodle Page module as clean plain text")
    pg.add_argument("cmid", type=int, help="Page course-module ID")

    fd = sub.add_parser("folder", help="List files inside a Moodle Folder module")
    fd.add_argument("cmid", type=int, help="Folder course-module ID")

    fm = sub.add_parser("forum", help="List discussions/announcements in a Forum module")
    fm.add_argument("cmid", type=int, help="Forum course-module ID")
    fm.add_argument("--limit", type=int, default=10, help="Max discussions")

    ds = sub.add_parser("discussion", help="Read a specific forum discussion post")
    ds.add_argument("discussion_id", type=int, help="Discussion ID (d=...)")

    ann = sub.add_parser("announcements", help="Collect recent announcements across all enrolled courses")
    ann.add_argument("--course", type=int, default=None, help="Limit to one course ID")
    ann.add_argument("--per-forum", type=int, default=8, help="Max discussions per forum")
    ann.add_argument("--limit", type=int, default=20, help="Max announcements to print")
    ann.add_argument("--max-chars", type=int, default=1500, help="Max chars per post")
    ann.add_argument("--body", action="store_true", help="Fetch full post body for each discussion")

    ct = sub.add_parser("course-text", help="Extract labels and Moodle Page text across courses")
    ct.add_argument("--course", type=int, default=None, help="Limit to one course ID")
    ct.add_argument("--max-chars", type=int, default=1500, help="Max chars per item")
    ct.add_argument("--no-pages", action="store_true", help="Only extract labels (skip fetching Page HTML)")

    nt = sub.add_parser("notifications", help="List recent iSpace notifications")
    nt.add_argument("--unread", action="store_true", help="Show unread notifications only")
    nt.add_argument("--limit", type=int, default=10, help="Max notifications")

    sr = sub.add_parser("search-text", aliases=["search"], help="Search courses, announcements, and notifications")
    sr.add_argument("keywords", nargs="*", help="Keywords (omit to search exam/midterm/final/quiz terms)")
    sr.add_argument("--course", type=int, default=None, help="Limit search to one course ID")
    sr.add_argument("--pages", action="store_true", help="Also fetch and search Moodle Page HTML bodies")
    sr.add_argument("--no-announcements", action="store_true", help="Skip announcements")
    sr.add_argument("--no-notifications", action="store_true", help="Skip notifications")

    nn = sub.add_parser("new-notices", help="Show unseen iSpace notices & school mail (SQLite state)")
    nn.add_argument("--no-mark-seen", action="store_true", help="Preview without marking as seen")
    nn.add_argument("--mail-from", type=str, default="", help="Filter mail alerts by sender/domain substring")

    sub.add_parser("mark-notices-seen", help="Mark all current iSpace notices and mail as seen")

    wt = sub.add_parser("watch", help="Poll for new notices, school mail, and upcoming deadlines")
    wt.add_argument("--interval", type=float, default=30.0, help="Poll interval in minutes (default: 30)")
    wt.add_argument("--deadlines", type=float, default=0.0, help="Alert on assignments due within N hours")
    wt.add_argument("--once", action="store_true", help="Run a single check and exit")
    wt.add_argument("--mail-from", type=str, default="", help="Filter mail alerts by sender/domain")

    dw = sub.add_parser("download", aliases=["download-file"], help="Download a file URL, resource cmid, or folder ZIP")
    dw.add_argument("target", type=str, help="pluginfile URL, folder URL, or resource cmid")
    dw.add_argument("-o", "--output", type=str, default=".", help="Output directory")
    dw.add_argument("--name", type=str, default=None, help="Override output filename")

    ca = sub.add_parser("cache", help="Inspect or clear local TTL cache")
    ca.add_argument("cache_action", choices=["stats", "clear"], nargs="?", default="stats")

    au = sub.add_parser("auth", help="Manage MoodleSession cookie and permanent iCal URL (zero password)")
    au_sub = au.add_subparsers(dest="auth_action", required=True)
    au_imp = au_sub.add_parser("import", help="Import MoodleSession / ical_url (args or stdin)")
    au_imp.add_argument("--cookie", type=str, default=None, help="MoodleSession value or cURL snippet")
    au_imp.add_argument("--ical", type=str, default=None, help="Permanent iCal URL")
    au_imp.add_argument("--base-url", type=str, default=None, help=f"Override site URL (default: {DEFAULT_BASE_URL})")
    au_sub.add_parser("gen-ical", help="Generate and save permanent .ics URL using current session")
    au_sub.add_parser("relogin", help="Force one re-login using saved credentials (clears anti-lockout block on success)")
    au_sub.add_parser("reset-breaker", help="Reset circuit-breaker and anti-lockout flags")

    # Keychain login / logout (enables auto-relogin on session expiry + MIS/OA)
    lg = sub.add_parser("login", aliases=["sso-login"], help="Log in to iSpace and save credentials to OS keychain (enables auto-relogin)")
    lg.add_argument("--no-ical", action="store_true", help="Skip auto-generating permanent .ics fallback URL")
    lo = sub.add_parser("logout", aliases=["sso-logout"], help="Remove saved credentials from OS keychain")
    lo.add_argument("--clear-session", action="store_true", help="Also remove cached MoodleSession cookie")

    mt = sub.add_parser("mis-timetable", help="MIS class timetable (requires SSO credentials)")
    mt.add_argument("--semester-id", type=str, default="", help="Optional semester ID")

    mg = sub.add_parser("mis-grades", help="MIS grades and GPA (requires SSO credentials)")
    mg.add_argument("--academic-year-id", type=str, default="", help="Optional academic year ID")

    sub.add_parser("mis-evaluations", help="List MIS teaching evaluations and status")

    me = sub.add_parser("mis-evaluate", help="Submit MIS teaching evaluation (highest rating)")
    me.add_argument("course", nargs="?", default=None, help="Course name/instructor/section ID (omit with --all)")
    me.add_argument("--comment", type=str, default="", help="Optional comment")

    sub.add_parser("oa-services", help="List BNBU Portal Services Center apps")

    ll = sub.add_parser("leave-list", help="List OA Portal leave requests")
    ll.add_argument("--limit", type=int, default=20)

    ld = sub.add_parser("leave-detail", help="Read one OA Portal leave request")
    ld.add_argument("request_id", type=str)

    sub.add_parser("leave-form", help="Inspect blank OA leave form fields (read-only)")

    # School Mail (Tencent Exmail ActiveSync)
    mp = sub.add_parser("mail", help="BNBU School Mail (Tencent Exmail over ActiveSync HTTPS)")
    ms = mp.add_subparsers(dest="mail_cmd", required=True)
    ms.add_parser("login", help="Save school mail address & client-specific password to OS keychain")
    ms.add_parser("logout", help="Remove school mail credentials from OS keychain")
    ms.add_parser("folders", help="List mailbox folders")
    ms_sync = ms.add_parser("sync", help="Sync mailbox cache (default: recent 3 months)")
    ms_sync.add_argument("--folder", type=str, default="")
    ms_sync.add_argument("--full", action="store_true")
    ms_list = ms.add_parser("list", help="List cached messages in a folder")
    ms_list.add_argument("--folder", type=str, default="Inbox")
    ms_list.add_argument("--limit", type=int, default=20)
    ms_list.add_argument("--unread-only", action="store_true")
    ms_search = ms.add_parser("search", help="Search locally cached mail")
    ms_search.add_argument("query", type=str)
    ms_search.add_argument("--folder", type=str, default="")
    ms_search.add_argument("--limit", type=int, default=20)
    ms_read = ms.add_parser("read", help="Read a cached message by folder_id:item_id")
    ms_read.add_argument("message_id", type=str)
    ms_read.add_argument("--max-chars", type=int, default=8000)
    ms_att = ms.add_parser("attachments", help="Download an attachment from a message")
    ms_att.add_argument("message_id", type=str)
    ms_att.add_argument("--index", type=int, default=0)
    ms_att.add_argument("-o", "--output", type=str, default="")
    ms_send = ms.add_parser("send", help="Preview or send email (requires --confirm to actually send)")
    ms_send.add_argument("--to", required=True)
    ms_send.add_argument("--subject", required=True)
    ms_send.add_argument("--body", required=True)
    ms_send.add_argument("--cc", default="")
    ms_send.add_argument("--reply-to", default="")
    ms_send.add_argument("--attach", nargs="*", default=None)
    ms_send.add_argument("--confirm", action="store_true")

    # Optional MCP server
    sub.add_parser("serve", help="Run as an MCP server (requires `pip install '.[mcp]'`)")

    return p


def _hoist_global_flags(argv: list[str]) -> list[str]:
    front: list[str] = []
    rest: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in ("--json", "--no-cache", "--no-relogin"):
            front.append(tok)
            i += 1
        elif tok in ("--config", "--cache-dir") and i + 1 < len(argv):
            front.extend([tok, argv[i + 1]])
            i += 2
        elif tok.startswith(("--config=", "--cache-dir=")):
            front.append(tok)
            i += 1
        else:
            rest.append(tok)
            i += 1
    return front + rest


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    args = parser.parse_args(_hoist_global_flags(raw_argv))

    store = SessionStore(Path(args.config).expanduser()) if args.config else SessionStore()
    cache = DiskCache(Path(args.cache_dir).expanduser()) if args.cache_dir else DiskCache()
    client = ISpaceClient(
        store=store,
        cache=cache,
        use_cache=not args.no_cache,
        auto_relogin=not args.no_relogin,
    )

    handlers = {
        "status": cmd_status,
        "site-info": cmd_status,
        "keepalive": cmd_keepalive,
        "courses": cmd_courses,
        "list-courses": cmd_courses,
        "ddl": cmd_ddl,
        "upcoming-deadlines": cmd_ddl,
        "course": cmd_course,
        "course-contents": cmd_course,
        "assignments": cmd_assignments,
        "list-assignments": cmd_assignments,
        "assign": cmd_assign,
        "submission-status": cmd_assign,
        "page": cmd_page,
        "folder": cmd_folder,
        "forum": cmd_forum,
        "discussion": cmd_discussion,
        "announcements": cmd_announcements,
        "course-text": cmd_course_text,
        "notifications": cmd_notifications,
        "search-text": cmd_search_text,
        "search": cmd_search_text,
        "new-notices": cmd_new_notices,
        "mark-notices-seen": cmd_mark_notices_seen,
        "watch": cmd_watch,
        "download": cmd_download,
        "download-file": cmd_download,
        "cache": cmd_cache,
        "auth": cmd_auth,
        "login": cmd_login,
        "sso-login": cmd_login,
        "logout": cmd_logout,
        "sso-logout": cmd_logout,
        "mis-timetable": cmd_mis_timetable,
        "mis-grades": cmd_mis_grades,
        "mis-evaluations": cmd_mis_evaluations,
        "mis-evaluate": cmd_mis_evaluate,
        "oa-services": cmd_oa_services,
        "leave-list": cmd_leave_list,
        "leave-detail": cmd_leave_detail,
        "leave-form": cmd_leave_form,
        "mail": cmd_mail,
        "serve": cmd_serve,
    }

    try:
        return handlers[args.cmd](client, args)
    except SessionExpiredError as e:
        err = {"ok": False, "error": e.error_code, "message": str(e)}
        if args.json:
            print(json.dumps(err, ensure_ascii=False, indent=2))
        else:
            print(f"ERROR [{e.error_code}]: {e}", file=sys.stderr)
        return 2
    except ISpaceError as e:
        err = {"ok": False, "error": e.error_code, "message": str(e)}
        if args.json:
            print(json.dumps(err, ensure_ascii=False, indent=2))
        else:
            print(f"ERROR [{e.error_code}]: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
