#!/usr/bin/env python3
"""Offline unit tests for bnbu-ispace-cli (iSpace, iCal, HTML parsers, search, SQLite notices, WBXML, CLI)."""

from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from ispace_cli import cli, evaluation, notice_state, textinfo
from ispace_cli.client import (
    DiskCache,
    ISpaceClient,
    SessionExpiredError,
    SessionStore,
    parse_ical,
    redact,
)
from ispace_cli.mail import wbxml
from ispace_cli.parsers import (
    format_course_tree,
    parse_assignment_html,
    parse_discussion_html,
    parse_folder_html,
    parse_forum_html,
    parse_page_html,
)


class TestICalAndRedaction(unittest.TestCase):
    def test_parse_ical_folded_and_unescaped(self) -> None:
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:117469@ispace.bnbu.edu.cn\r\n"
            "SUMMARY:Reflective Writing\\, Part 1\r\n"
            "  is due\r\n"
            "CATEGORIES:EAP I Assessments 2026-27S1\r\n"
            "DESCRIPTION:Submit PDF\\nInclude name\\; ID\r\n"
            "DTSTART:20261215T220000Z\r\n"
            "DTEND:20261215T220000Z\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        events = parse_ical(ics)
        self.assertEqual(len(events), 1)
        ev = events[0]
        self.assertEqual(ev["name"], "Reflective Writing, Part 1 is due")
        self.assertEqual(ev["course"], "EAP I Assessments 2026-27S1")
        self.assertIn("Submit PDF\nInclude name; ID", ev["description"])
        self.assertEqual(ev["due"], "2026-12-16 06:00")

    def test_redact_masks_secrets(self) -> None:
        raw = "Cookie: MoodleSession=secret123456; url=https://x/export.php?authtoken=tok999999&sesskey=abc12345"
        clean = redact(raw, ["secret123456"])
        self.assertNotIn("secret123456", clean)
        self.assertNotIn("tok999999", clean)
        self.assertNotIn("abc12345", clean)


class TestParsers(unittest.TestCase):
    def test_parse_assignment_html(self) -> None:
        sample = """
        <html><head><title>EAP</title></head><body>
          <h1>EAP I Assessments</h1>
          <h2>Final Essay Submission</h2>
          <div class="activity-dates"><div><strong>Due:</strong> Sunday, 13 Dec 2026, 6:00 AM</div></div>
          <div id="intro"><p>Upload your <b>final PDF</b>.</p><a href="https://ispace.bnbu.edu.cn/pluginfile.php/1/mod_assign/intro/rubric.pdf">rubric.pdf</a></div>
          <div class="submissionstatustable"><table>
            <tr><th>Submission status</th><td>Submitted for grading</td></tr>
            <tr><th>Grading status</th><td>Not graded</td></tr>
            <tr><th>Submission comments</th><td>___picture___ Comments (0)</td></tr>
          </table></div>
        </body></html>
        """
        data = parse_assignment_html(sample, 384410)
        self.assertEqual(data["title"], "Final Essay Submission")
        self.assertEqual(data["status"]["Submission status"], "Submitted for grading")
        self.assertEqual(data["status"]["Submission comments"], "Comments (0)")
        self.assertEqual(len(data["attachments"]), 1)

    def test_parse_folder_page_forum_and_discussion(self) -> None:
        folder_html = """
        <html><body><h1>EAP</h1><h2>Week 12 Materials</h2>
        <a href="https://ispace.bnbu.edu.cn/pluginfile.php/645007/mod_folder/content/0/Week12.pdf?forcedownload=1">Week12.pdf</a>
        <form action="https://ispace.bnbu.edu.cn/mod/folder/download_folder.php"></form>
        </body></html>
        """
        fd = parse_folder_html(folder_html, 402017)
        self.assertTrue(fd["has_zip_download"])
        self.assertEqual(len(fd["files"]), 1)

        page_html = """
        <html><body><h1>EAP</h1><h2>Exam Info</h2>
        <div role="main"><div class="generalbox"><p>Room T3-201</p><ul><li>Bring ID</li></ul></div></div>
        </body></html>
        """
        pg = parse_page_html(page_html, 346410)
        self.assertIn("Room T3-201", pg["content"])

        forum_html = """
        <html><body><h1>Course</h1><h2>Announcements</h2>
        <table><tr class="discussion"><td><a href="https://ispace.bnbu.edu.cn/mod/forum/discuss.php?d=555">Final Exam Schedule</a></td></tr></table>
        </body></html>
        """
        fm = parse_forum_html(forum_html, 999)
        self.assertEqual(fm["discussions"][0]["id"], 555)

        disc_html = """
        <html><body><h1>Course</h1><h2>Final Exam Schedule</h2>
        <article data-region="post"><header>Prof Lee - Dec 8</header><div class="post-content-container"><p>Closed book.</p></div></article>
        </body></html>
        """
        ds = parse_discussion_html(disc_html, 555)
        self.assertEqual(ds["posts"][0]["body"], "Closed book.")

    def test_format_course_tree_includes_stealth(self) -> None:
        tree = {
            "section": [{"id": "1", "number": 0, "rawtitle": "Intro"}],
            "cm": [
                {"id": "10", "name": "Syllabus", "module": "resource", "sectionid": "1", "uservisible": True, "completionstate": 1},
                {"id": "20", "name": "Week 1", "module": "folder", "sectionid": "99", "uservisible": True, "completionstate": 0},
            ],
        }
        txt = format_course_tree(9788, tree)
        self.assertIn("Syllabus", txt)
        self.assertIn("[done]", txt)
        self.assertIn("Week 1", txt)


class TestStoreCacheCircuitBreakerAndSearch(unittest.TestCase):
    def test_session_store_permissions_and_cache_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "session.json"
            store = SessionStore(cfg)
            store.save({"moodle_session": "abc123456789"})
            self.assertEqual(stat.S_IMODE(os.stat(cfg).st_mode), 0o600)

            cache = DiskCache(Path(tmp) / "cache", min_interval=0.05)
            cache.set("k1", {"hello": "world"})
            self.assertEqual(cache.get("k1", ttl_seconds=60), {"hello": "world"})
            t0 = time.monotonic()
            cache.pace()
            cache.pace()
            self.assertGreaterEqual(time.monotonic() - t0, 0.045)
            self.assertEqual(cache.clear(), 1)

    def test_circuit_breaker_short_circuits_and_ical_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "session.json"
            cache_dir = Path(tmp) / "cache"
            store = SessionStore(cfg)
            store.save(
                {
                    "moodle_session": "deadcookie",
                    "session_expired": True,
                    "expired_reason": "test tripped",
                    "ical_url": "https://ispace.bnbu.edu.cn/calendar/export_execute.php?authtoken=fake",
                }
            )
            client = ISpaceClient(store=store, cache=DiskCache(cache_dir, min_interval=0))

            with mock.patch.object(client, "_request") as mocked_req:
                with self.assertRaises(SessionExpiredError):
                    client.ajax("core_session_time_remaining", {})
                mocked_req.assert_not_called()

            future_dt = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(time.time() + 86400 * 2))
            sample_ics = (
                f"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:1\r\nSUMMARY:HW Fallback\r\n"
                f"CATEGORIES:Linear Algebra\r\nDTSTART:{future_dt}\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
            ).encode("utf-8")

            buf = io.StringIO()
            with mock.patch.object(ISpaceClient, "_request", return_value=(200, {}, sample_ics, "https://ispace")):
                with redirect_stdout(buf):
                    rc = cli.main(["ddl", "--json", "--config", str(cfg), "--cache-dir", str(cache_dir)])
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["source"], "ical_fallback")
            self.assertEqual(out["count"], 1)

    def test_auth_import_from_curl_cookie_header(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "session.json"
            cache_dir = Path(tmp) / "cache"
            buf = io.StringIO()
            curl_snippet = "curl 'https://ispace.bnbu.edu.cn/my/' -H 'cookie: MoodleSession=abc987654321xyz; other=1'"
            with redirect_stdout(buf):
                rc = cli.main(
                    ["auth", "import", "--cookie", curl_snippet, "--json", "--config", str(cfg), "--cache-dir", str(cache_dir)]
                )
            self.assertEqual(rc, 0)
            saved = SessionStore(cfg).load()
            self.assertEqual(saved["moodle_session"], "abc987654321xyz")
            self.assertFalse(saved["session_expired"])

    def test_auto_relogin_recovers_once_on_expired_ajax(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "session.json"
            cache_dir = Path(tmp) / "cache"
            store = SessionStore(cfg)
            store.save({"moodle_session": "stale_cookie", "sesskey": "old_key", "session_expired": False})
            client = ISpaceClient(store=store, cache=DiskCache(cache_dir, min_interval=0), auto_relogin=True)

            expired_body = json.dumps([{"error": True, "exception": {"errorcode": "servicerequireslogin", "message": "Not logged in"}}]).encode()
            ok_body = json.dumps([{"error": False, "data": {"userid": 99, "timeremaining": 7200}}]).encode()

            def fake_relogin(self_client=client, **_kw):
                self_client._relogin_attempted = True
                self_client.store.update(moodle_session="fresh_cookie", sesskey="fresh_key", session_expired=False, relogin_blocked=False)
                return {"ok": True, "method": "direct_form", "has_sesskey": True}

            with mock.patch.dict(os.environ, {"ISPACE_USERNAME": "u1", "ISPACE_PASSWORD": "p1"}):
                with mock.patch.object(client, "_request", side_effect=[(200, {}, expired_body, ""), (200, {}, ok_body, "")]):
                    with mock.patch.object(client, "relogin", side_effect=fake_relogin) as mocked_relogin:
                        res = client.ajax("core_session_time_remaining", {})
            self.assertEqual(res["userid"], 99)
            self.assertEqual(mocked_relogin.call_count, 1)

    def test_anti_lockout_blocks_after_failed_relogin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "session.json"
            cache_dir = Path(tmp) / "cache"
            store = SessionStore(cfg)
            store.save({"moodle_session": "stale_cookie", "session_expired": True})
            client = ISpaceClient(store=store, cache=DiskCache(cache_dir, min_interval=0), auto_relogin=True)

            with mock.patch.dict(os.environ, {"ISPACE_USERNAME": "u1", "ISPACE_PASSWORD": "badpw"}):
                with mock.patch.object(client, "_login_direct_form", return_value=(False, None, "<html></html>")):
                    with mock.patch.object(client, "_login_bnbu_sso", return_value=(False, None, "SSO refused")):
                        with self.assertRaises(SessionExpiredError):
                            client.relogin()

                # State must now lock out further auto-relogin attempts even in a brand-new client instance
                st = store.load()
                self.assertTrue(st["session_expired"])
                self.assertTrue(st["relogin_blocked"])

                client2 = ISpaceClient(store=store, cache=DiskCache(cache_dir, min_interval=0), auto_relogin=True)
                self.assertFalse(client2.can_auto_relogin())
                with mock.patch.object(client2, "_login_direct_form") as mocked_login:
                    with self.assertRaises(SessionExpiredError):
                        client2.ajax("core_session_time_remaining", {})
                    mocked_login.assert_not_called()

    def test_search_text_default_exam_keywords(self) -> None:
        fake_client = mock.MagicMock()
        fake_client.courses.return_value = [{"id": 9788, "fullname": "Linear Algebra"}]
        fake_client.course_state.return_value = {
            "cm": [
                {"id": 101, "module": "resource", "name": "期末复习提纲 Final Exam Guide", "uservisible": True},
                {"id": 102, "module": "resource", "name": "Syllabus", "uservisible": True},
            ]
        }
        hits = textinfo.search_text(
            fake_client,
            keywords=None,
            include_announcements=False,
            include_pages=False,
            include_notifications=False,
        )
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["cmid"], 101)


class TestIntegratedCompanionModules(unittest.TestCase):
    def test_wbxml_roundtrip(self) -> None:
        tree = wbxml.E("FolderHierarchy:FolderSync", wbxml.E("FolderHierarchy:SyncKey", value="0"))
        encoded = wbxml.encode(tree)
        decoded = wbxml.decode(encoded)
        self.assertEqual(decoded.tag, "FolderHierarchy:FolderSync")
        self.assertEqual(decoded.text("SyncKey"), "0")

    def test_notice_state_sqlite_incremental(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"ISPACE_CONFIG_DIR": tmp}):
                now = time.time()
                items = [
                    {"key": "post:1", "source": "announcement", "title": "Exam Room", "ts": int(now - 60)},
                ]
                first, claimed1 = notice_state.process("ispace:test:1", "announcement", items, now, mark_seen=True, first_days=7)
                self.assertTrue(first)
                self.assertEqual(len(claimed1), 1)
                first2, claimed2 = notice_state.process("ispace:test:1", "announcement", items, now + 10, mark_seen=True, first_days=7)
                self.assertFalse(first2)
                self.assertEqual(len(claimed2), 0)

    def test_evaluation_parser_smoke(self) -> None:
        sample_form = """
        <div class="te_part_title">1. Clear teaching</div>
        <input type="radio" name="q1" value="5">Strongly Agree
        <input type="radio" name="q1" value="1">Strongly Disagree
        <textarea name="comment"></textarea>
        """
        parsed = evaluation.parse_form(sample_form)
        plan = evaluation.build_plan(parsed, "")
        self.assertEqual(plan["problems"], [])
        self.assertEqual(plan["payload"]["q1"], "5")


if __name__ == "__main__":
    unittest.main()
