"""WebSession-backed plain-text information for BNBU iSpace: announcements, course text, notifications, keyword search."""

from __future__ import annotations

import re
from typing import Any

from .client import ISpaceClient, ISpaceError, fmt_time
from .parsers import (
    parse_assignment_html,
    parse_discussion_html,
    parse_forum_html,
    parse_page_html,
)

# Default search: exam times / scope, in English and Chinese.
EXAM_PATTERN = (
    r"\bexam|\bmid-?terms?\b|\bfinals?\b|\bquiz|\btests?\b|\bassessment|"
    r"考试|考場|考场|期中|期末|测验|測驗|小测|开卷|闭卷|考核|补考|重考"
)


def _course_map(c: ISpaceClient, courseids: list[int] | None = None) -> dict[int, str]:
    courses = c.courses()
    names = {int(x["id"]): str(x.get("fullname") or x["id"]) for x in courses}
    if courseids:
        return {int(cid): names.get(int(cid), str(cid)) for cid in courseids}
    return names


def list_assignments(c: ISpaceClient, courseids: list[int] | None = None, detailed: bool = False) -> list[dict[str, Any]]:
    """List all assignment modules across enrolled courses (or specified courseids)."""
    names = _course_map(c, courseids)
    # Build quick due-date map from calendar action events
    due_by_cmid: dict[int, dict[str, Any]] = {}
    try:
        for ev in c.action_events(days=180, include_overdue=True):
            if ev.get("cmid"):
                due_by_cmid[int(ev["cmid"])] = ev
    except ISpaceError:
        pass

    results: list[dict[str, Any]] = []
    for cid, cname in names.items():
        try:
            tree = c.course_state(cid)
        except ISpaceError:
            continue
        for cm in tree.get("cm", []):
            if cm.get("module") != "assign" or not cm.get("uservisible", True):
                continue
            cmid = int(cm["id"])
            ev = due_by_cmid.get(cmid) or {}
            row: dict[str, Any] = {
                "cmid": cmid,
                "course_id": cid,
                "course": cname,
                "name": cm.get("name"),
                "due": ev.get("due"),
                "due_ts": ev.get("timesort") or 0,
                "url": cm.get("url"),
                "completed": cm.get("completionstate") == 1,
            }
            if detailed:
                try:
                    html_doc = c.get_html(f"/mod/assign/view.php?id={cmid}", cache_key=f"assign_{cmid}", ttl=600)
                    parsed = parse_assignment_html(html_doc, cmid)
                    row["status"] = parsed.get("status")
                    row["description"] = (parsed.get("description") or "")[:600]
                except ISpaceError:
                    pass
            results.append(row)
    results.sort(key=lambda r: (r["due_ts"] == 0, r["due_ts"], r["course"] or ""))
    return results


def announcements(
    c: ISpaceClient,
    courseids: list[int] | None = None,
    per_forum: int = 10,
    max_chars: int = 1500,
    fetch_body: bool = False,
    *,
    _errors: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Collect forum / announcement topics across courses via Moodle WebSession."""
    names = _course_map(c, courseids)
    posts: list[dict[str, Any]] = []
    for cid, cname in names.items():
        try:
            tree = c.course_state(cid)
        except ISpaceError as e:
            if _errors is not None:
                _errors.append(f"course {cid}: {e}")
            continue
        forums = [cm for cm in tree.get("cm", []) if cm.get("module") == "forum" and cm.get("uservisible", True)]
        for fm in forums:
            fcmid = int(fm["id"])
            try:
                fhtml = c.get_html(f"/mod/forum/view.php?id={fcmid}", cache_key=f"forum_{fcmid}", ttl=600)
                parsed_f = parse_forum_html(fhtml, fcmid, limit=per_forum)
            except ISpaceError as e:
                if _errors is not None:
                    _errors.append(f"forum {fcmid}: {e}")
                continue
            for d in parsed_f.get("discussions", []):
                body_text = d.get("summary") or ""
                if fetch_body:
                    try:
                        dhtml = c.get_html(
                            f"/mod/forum/discuss.php?d={d['id']}",
                            cache_key=f"discussion_{d['id']}",
                            ttl=900,
                        )
                        parsed_d = parse_discussion_html(dhtml, d["id"])
                        body_text = "\n\n".join(p.get("body", "") for p in parsed_d.get("posts", []))
                    except ISpaceError:
                        pass
                ts = int(d.get("ts") or 0)
                posts.append(
                    {
                        "id": int(d["id"]),
                        "discussion": int(d["id"]),
                        "course_id": cid,
                        "course": cname,
                        "forum": fm.get("name"),
                        "forum_cmid": fcmid,
                        "title": d.get("subject") or "",
                        "date": fmt_time(ts) if ts else d.get("date"),
                        "ts": ts,
                        "url": d.get("url"),
                        "text": body_text[: max_chars or None],
                    }
                )
    posts.sort(key=lambda x: (x["ts"], x["id"]), reverse=True)
    return posts


def course_text(
    c: ISpaceClient,
    courseids: list[int] | None = None,
    max_chars: int = 1500,
    include_pages: bool = True,
) -> list[dict[str, Any]]:
    """Collect text on course pages: section titles, labels, and Moodle Page modules."""
    names = _course_map(c, courseids)
    items: list[dict[str, Any]] = []
    for cid, cname in names.items():
        try:
            tree = c.course_state(cid)
        except ISpaceError:
            continue
        for cm in tree.get("cm", []):
            if not cm.get("uservisible", True):
                continue
            mod = cm.get("module")
            cmid = int(cm["id"])
            if mod == "label":
                txt = (cm.get("name") or "").strip()
                if txt:
                    items.append(
                        {
                            "cmid": cmid,
                            "course_id": cid,
                            "course": cname,
                            "kind": "label",
                            "name": txt[:80],
                            "text": txt[: max_chars or None],
                        }
                    )
            elif mod == "page" and include_pages:
                try:
                    phtml = c.get_html(f"/mod/page/view.php?id={cmid}", cache_key=f"page_{cmid}", ttl=1800)
                    parsed_p = parse_page_html(phtml, cmid)
                    if parsed_p.get("content"):
                        items.append(
                            {
                                "cmid": cmid,
                                "course_id": cid,
                                "course": cname,
                                "kind": "page",
                                "name": parsed_p.get("title") or cm.get("name") or "",
                                "text": parsed_p["content"][: max_chars or None],
                            }
                        )
                except ISpaceError:
                    continue
    return items


def notifications(c: ISpaceClient, limit: int = 20, unread_only: bool = False) -> dict[str, Any]:
    """Fetch iSpace notifications via Moodle's native popup AJAX endpoint (marks nothing as read)."""
    uid = c.get_userid()
    data = c.ajax(
        "message_popup_get_popup_notifications",
        {"useridto": uid, "limit": limit, "offset": 0},
        cache_key=f"notifications_{uid}_{limit}",
        ttl=180,
    )
    items = (data or {}).get("notifications", [])
    if unread_only:
        items = [n for n in items if not n.get("read")]
    rows = []
    for n in items:
        ts = int(n.get("timecreated") or 0)
        rows.append(
            {
                "id": n.get("id"),
                "title": (n.get("subject") or n.get("shortenedsubject") or "").strip(),
                "subject": (n.get("subject") or n.get("shortenedsubject") or "").strip(),
                "read": bool(n.get("read")),
                "timecreated": ts,
                "ts": ts,
                "date": fmt_time(ts),
                "time": fmt_time(ts),
                "text": (n.get("smallmessage") or n.get("fullmessage") or "").strip()[:800],
                "contexturl": n.get("contexturl"),
            }
        )
    return {"unreadcount": (data or {}).get("unreadcount", 0), "notifications": rows}


def notice_source(c: ISpaceClient, source: str, since: float) -> tuple[list[dict[str, Any]], list[str]]:
    """Collect one incremental notice source for notice_state.py."""
    items: list[dict[str, Any]] = []
    errors: list[str] = []
    try:
        if source == "announcement":
            for x in announcements(c, per_forum=8, max_chars=300, fetch_body=False, _errors=errors):
                ts = int(x.get("ts") or 0)
                items.append(
                    {
                        "key": f"post:{x['discussion']}",
                        "source": "announcement",
                        "course": x.get("course"),
                        "title": x.get("title") or "",
                        "date": x.get("date") or "",
                        "ts": ts,
                        "text": x.get("text") or "",
                    }
                )
        elif source == "notification":
            res = notifications(c, limit=30)
            for n in res.get("notifications", []):
                ts = int(n.get("ts") or 0)
                if ts and ts < int(since):
                    continue
                items.append(
                    {
                        "key": f"notification:{n['id']}",
                        "source": "notification",
                        "course": None,
                        "title": n.get("title") or "",
                        "date": n.get("date") or "",
                        "ts": ts,
                        "text": (n.get("text") or "")[:300],
                    }
                )
    except ISpaceError as e:
        errors.append(str(e))
    return items, errors


def search_text(
    c: ISpaceClient,
    keywords: list[str] | None = None,
    courseids: list[int] | None = None,
    include_announcements: bool = True,
    include_pages: bool = False,
    include_notifications: bool = True,
) -> list[dict[str, Any]]:
    """Search course modules, announcements, pages, and notifications. Default keywords match exam/assessment terms."""
    pat = re.compile("|".join(map(re.escape, keywords)) if keywords else EXAM_PATTERN, re.I)
    names = _course_map(c, courseids)
    candidates: list[dict[str, Any]] = []

    # 1. Course module titles (fast JSON)
    for cid, cname in names.items():
        try:
            tree = c.course_state(cid)
        except ISpaceError:
            continue
        for cm in tree.get("cm", []):
            if not cm.get("uservisible", True):
                continue
            candidates.append(
                {
                    "source": cm.get("module") or "module",
                    "course": cname,
                    "course_id": cid,
                    "cmid": cm.get("id"),
                    "title": cm.get("name") or "",
                    "text": cm.get("name") or "",
                    "date": None,
                    "ts": 0,
                }
            )

    # 2. Announcements
    if include_announcements:
        for a in announcements(c, courseids=list(names), per_forum=10, max_chars=0, fetch_body=False):
            candidates.append(
                {
                    "source": "announcement",
                    "course": a.get("course"),
                    "course_id": a.get("course_id"),
                    "discussion": a.get("discussion"),
                    "title": a.get("title") or "",
                    "text": a.get("text") or "",
                    "date": a.get("date"),
                    "ts": a.get("ts") or 0,
                }
            )

    # 3. Course pages (optional because it fetches each page HTML)
    if include_pages:
        for p in course_text(c, courseids=list(names), max_chars=0, include_pages=True):
            candidates.append(
                {
                    "source": p.get("kind") or "page",
                    "course": p.get("course"),
                    "course_id": p.get("course_id"),
                    "cmid": p.get("cmid"),
                    "title": p.get("name") or "",
                    "text": p.get("text") or "",
                    "date": None,
                    "ts": 0,
                }
            )

    # 4. Notifications
    if include_notifications:
        try:
            for n in notifications(c, limit=30).get("notifications", []):
                candidates.append(
                    {
                        "source": "notification",
                        "course": None,
                        "title": n.get("title") or "",
                        "text": n.get("text") or "",
                        "date": n.get("date"),
                        "ts": n.get("ts") or 0,
                    }
                )
        except ISpaceError:
            pass

    hits_out: list[dict[str, Any]] = []
    for item in candidates:
        flat = re.sub(r"\s+", " ", f"{item['title']} {item['text']}").strip()
        snippets: list[str] = []
        end = 0
        for m in pat.finditer(flat):
            if m.start() >= end and len(snippets) < 3:
                end = m.end() + 80
                snippets.append(flat[max(0, m.start() - 80) : end])
        if snippets:
            row = {k: v for k, v in item.items() if k != "text"}
            row["snippets"] = snippets
            hits_out.append(row)

    hits_out.sort(key=lambda x: x.get("ts") or 0, reverse=True)
    return hits_out
