"""Optional MCP server mode (`ispace serve`). Requires the optional `mcp` package (`pip install '.[mcp]'`)."""

from __future__ import annotations

from typing import Any

from . import notices, textinfo
from .client import ISpaceClient, ISpaceError


def _make_client() -> ISpaceClient:
    return ISpaceClient()


def run() -> None:
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as e:
        raise ISpaceError("MCP server requires the `mcp` extra: pip install 'bnbu-ispace-cli[mcp]'") from e

    mcp = FastMCP(
        "bnbu-ispace-cli",
        instructions=(
            "Tools for BNBU iSpace (Moodle 4.1 WebSession + iCal fallback), "
            "BNBU school mail (Tencent Exmail ActiveSync), MIS, and OA Portal."
        ),
    )

    @mcp.tool()
    def ispace_status() -> dict[str, Any]:
        """Check iSpace session health, remaining TTL, circuit breaker, and iCal status."""
        c = _make_client()
        st = c.state
        rem = c.session_remaining() if st.get("moodle_session") and not st.get("session_expired") else None
        return {
            "base_url": c.base_url(),
            "logged_in": bool(rem),
            "timeremaining": rem.get("timeremaining") if rem else None,
            "has_ical": bool(st.get("ical_url")),
            "session_expired": bool(st.get("session_expired")),
        }

    @mcp.tool()
    def list_courses(include_all: bool = False) -> list[dict[str, Any]]:
        """List enrolled BNBU iSpace courses."""
        return _make_client().courses(include_all=include_all)

    @mcp.tool()
    def upcoming_deadlines(days: int = 14, include_overdue: bool = False, source: str = "auto") -> dict[str, Any]:
        """List upcoming assignment/quiz deadlines (auto falls back to permanent iCal feed)."""
        used, events = _make_client().upcoming_deadlines(days=days, include_overdue=include_overdue, source=source)
        return {"source": used, "days": days, "count": len(events), "events": events}

    @mcp.tool()
    def course_contents(course_id: int) -> dict[str, Any]:
        """Return structured sections and modules of an iSpace course."""
        return _make_client().course_state(course_id)

    @mcp.tool()
    def list_assignments(course_ids: list[int] | None = None) -> list[dict[str, Any]]:
        """List assignments across enrolled courses."""
        return textinfo.list_assignments(_make_client(), courseids=course_ids)

    @mcp.tool()
    def announcements(course_ids: list[int] | None = None, per_forum: int = 10) -> list[dict[str, Any]]:
        """List recent course announcements across enrolled courses."""
        return textinfo.announcements(_make_client(), courseids=course_ids, per_forum=per_forum)

    @mcp.tool()
    def search_text(keywords: list[str] | None = None, course_ids: list[int] | None = None) -> list[dict[str, Any]]:
        """Search iSpace modules, announcements, and notifications (defaults to exam/quiz terms)."""
        return textinfo.search_text(_make_client(), keywords=keywords, courseids=course_ids)

    @mcp.tool()
    def new_notices(mark_seen: bool = True, mail_from: str = "") -> dict[str, Any]:
        """Return unseen iSpace notices and Inbox school mail (SQLite-tracked)."""
        return notices.new_notices(_make_client(), mark_seen=mark_seen, mail_from=mail_from)

    @mcp.tool()
    def mis_timetable(semester_id: str = "") -> dict[str, Any]:
        """MIS class timetable (requires optional SSO credentials)."""
        from .portal import Portal

        return Portal().mis_timetable(semester_id)

    @mcp.tool()
    def mis_grades(academic_year_id: str = "") -> dict[str, Any]:
        """MIS grades and GPA (requires optional SSO credentials)."""
        from .portal import Portal

        return Portal().mis_grades(academic_year_id)

    @mcp.tool()
    def leave_list(limit: int = 20) -> list[dict[str, Any]]:
        """OA Portal Leave Application requests (requires optional SSO credentials)."""
        from .portal import Portal

        return Portal().leave_list(limit)

    mcp.run()
