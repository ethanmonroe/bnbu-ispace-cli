#!/usr/bin/env python3
"""Zero-dependency HTML parsers and compact Agent-friendly formatters for BNBU iSpace."""

from __future__ import annotations

import html as html_lib
import re
import urllib.parse
from html.parser import HTMLParser
from typing import Any

from .client import fmt_relative, fmt_ts


def strip_html(fragment: str) -> str:
    """Convert an HTML fragment into clean, compact plain text."""
    if not fragment:
        return ""
    s = re.sub(r"(?is)<(script|style|noscript|svg).*?</\1>", "", fragment)
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = re.sub(r"(?i)<li[^>]*>", "\n- ", s)
    s = re.sub(r"(?i)</(p|div|tr|h[1-6]|ul|ol|table|blockquote|section|article|dd|dt)>", "\n", s)
    s = re.sub(r"(?i)</(td|th)>", " | ", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = html_lib.unescape(s)
    s = re.sub(r"___[a-z_]+___", "", s)
    lines = [re.sub(r"[ \t\r\xa0]+", " ", ln).strip(" |") for ln in s.splitlines()]
    out_lines: list[str] = []
    prev_blank = False
    for ln in lines:
        if not ln:
            if not prev_blank and out_lines:
                out_lines.append("")
            prev_blank = True
        else:
            out_lines.append(ln)
            prev_blank = False
    return "\n".join(out_lines).strip()


class _RegionExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.title = ""
        self._in_title = False
        self.headings: list[str] = []
        self._in_h = False
        self._h_buf: list[str] = []
        self.links: list[dict[str, str]] = []
        self._cur_href: str | None = None
        self._cur_a_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        if t == "title":
            self._in_title = True
        elif t in ("h1", "h2"):
            self._in_h = True
            self._h_buf = []
        elif t == "a" and "href" in attr_map:
            self._cur_href = html_lib.unescape(attr_map["href"])
            self._cur_a_buf = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
        elif t in ("h1", "h2") and self._in_h:
            txt = html_lib.unescape("".join(self._h_buf)).strip()
            if txt:
                self.headings.append(re.sub(r"\s+", " ", txt))
            self._in_h = False
        elif t == "a" and self._cur_href is not None:
            txt = re.sub(r"\s+", " ", html_lib.unescape("".join(self._cur_a_buf))).strip()
            self.links.append({"text": txt, "href": self._cur_href})
            self._cur_href = None
            self._cur_a_buf = []

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        if self._in_h:
            self._h_buf.append(data)
        if self._cur_href is not None:
            self._cur_a_buf.append(data)

    def handle_entityref(self, name: str) -> None:
        self.handle_data(html_lib.unescape(f"&{name};"))

    def handle_charref(self, name: str) -> None:
        self.handle_data(html_lib.unescape(f"&#{name};"))


def _extract_div_by_marker(page_html: str, pattern: str) -> str:
    m = re.search(pattern, page_html, re.I)
    if not m:
        return ""
    start = m.start()
    tag_m = re.match(r"<([a-zA-Z0-9]+)\b", page_html[start:])
    if not tag_m:
        return ""
    tag = tag_m.group(1).lower()
    depth = 0
    pos = start
    token_re = re.compile(rf"<(/?){tag}\b[^>]*>", re.I)
    for tm in token_re.finditer(page_html, start):
        is_close = bool(tm.group(1))
        self_closing = tm.group(0).endswith("/>")
        if is_close:
            depth -= 1
            if depth == 0:
                return page_html[start : tm.end()]
        elif not self_closing:
            depth += 1
        pos = tm.end()
    return page_html[start : min(len(page_html), pos + 4000)]


def _extract_tables(fragment: str) -> list[list[tuple[str, str]]]:
    tables: list[list[tuple[str, str]]] = []
    for tbl in re.findall(r"(?is)<table\b[^>]*>.*?</table>", fragment):
        rows: list[tuple[str, str]] = []
        for tr in re.findall(r"(?is)<tr\b[^>]*>(.*?)</tr>", tbl):
            th_m = re.search(r"(?is)<th\b[^>]*>(.*?)</th>", tr)
            tds = re.findall(r"(?is)<td\b[^>]*>(.*?)</td>", tr)
            if th_m and tds:
                k = strip_html(th_m.group(1))
                v = " | ".join(x for x in (strip_html(td) for td in tds) if x)
                if k:
                    rows.append((k, v))
            elif len(tds) >= 2:
                k = strip_html(tds[0])
                v = " | ".join(x for x in (strip_html(td) for td in tds[1:]) if x)
                if k or v:
                    rows.append((k, v))
        if rows:
            tables.append(rows)
    return tables


def parse_assignment_html(page_html: str, cmid: int | str) -> dict[str, Any]:
    ext = _RegionExtractor()
    ext.feed(page_html)
    title = ext.headings[1] if len(ext.headings) >= 2 else (ext.headings[0] if ext.headings else ext.title.strip())
    dates_block = _extract_div_by_marker(page_html, r'<div[^>]+class="[^"]*activity-dates[^"]*"[^>]*>')
    dates_text = strip_html(dates_block)
    intro_block = _extract_div_by_marker(page_html, r'<div[^>]+id="intro"[^>]*>')
    if not intro_block:
        intro_block = _extract_div_by_marker(page_html, r'<div[^>]+class="[^"]*activity-description[^"]*"[^>]*>')
    description = strip_html(intro_block)

    attachments: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for link in ext.links:
        href = link["href"]
        if "pluginfile.php" in href and "mod_assign" in href and href not in seen_urls:
            seen_urls.add(href)
            fname = link["text"] or urllib.parse.unquote(href.split("/")[-1].split("?")[0])
            attachments.append({"name": fname, "url": href})

    status_block = _extract_div_by_marker(page_html, r'<div[^>]+class="[^"]*submissionstatustable[^"]*"[^>]*>')
    status_fields: dict[str, str] = {}
    for rows in _extract_tables(status_block):
        for k, v in rows:
            if k.lower() == "submission comments":
                m_cnt = re.search(r"Comments\s*\((\d+)\)", v)
                status_fields[k] = f"Comments ({m_cnt.group(1)})" if m_cnt else "0"
            elif k and not k.startswith("___"):
                status_fields[k] = v

    feedback_block = _extract_div_by_marker(page_html, r'<div[^>]+class="[^"]*feedback[^"]*"[^>]*>')
    feedback_fields: dict[str, str] = {}
    for rows in _extract_tables(feedback_block):
        for k, v in rows:
            if k and v and k not in status_fields:
                feedback_fields[k] = v

    return {
        "cmid": int(cmid) if str(cmid).isdigit() else cmid,
        "title": title,
        "dates": dates_text,
        "description": description,
        "status": status_fields,
        "feedback": feedback_fields,
        "attachments": attachments,
    }


def parse_page_html(page_html: str, cmid: int | str) -> dict[str, Any]:
    ext = _RegionExtractor()
    ext.feed(page_html)
    title = ext.headings[1] if len(ext.headings) >= 2 else (ext.headings[0] if ext.headings else ext.title.strip())
    main_block = _extract_div_by_marker(page_html, r'<div[^>]+role="main"[^>]*>')
    if not main_block:
        main_block = _extract_div_by_marker(page_html, r'<section[^>]+id="region-main"[^>]*>')
    content_block = _extract_div_by_marker(main_block or page_html, r'<div[^>]+class="[^"]*generalbox[^"]*"[^>]*>')
    content = strip_html(content_block or main_block)
    return {
        "cmid": int(cmid) if str(cmid).isdigit() else cmid,
        "title": title,
        "content": content,
    }


def parse_folder_html(page_html: str, cmid: int | str, base_url: str = "https://ispace.bnbu.edu.cn") -> dict[str, Any]:
    ext = _RegionExtractor()
    ext.feed(page_html)
    title = ext.headings[1] if len(ext.headings) >= 2 else (ext.headings[0] if ext.headings else ext.title.strip())
    files: list[dict[str, str]] = []
    seen: set[str] = set()
    for link in ext.links:
        href = link["href"]
        if "pluginfile.php" in href and "mod_folder" in href and href not in seen:
            seen.add(href)
            raw_name = link["text"].strip() or urllib.parse.unquote(href.split("/")[-1].split("?")[0])
            files.append({"name": raw_name, "url": href})
    return {
        "cmid": int(cmid) if str(cmid).isdigit() else cmid,
        "title": title,
        "files": files,
        "has_zip_download": "download_folder.php" in page_html,
        "folder_url": f"{base_url.rstrip('/')}/mod/folder/view.php?id={cmid}",
    }


def parse_forum_html(page_html: str, cmid: int | str, limit: int = 10) -> dict[str, Any]:
    ext = _RegionExtractor()
    ext.feed(page_html)
    title = ext.headings[1] if len(ext.headings) >= 2 else (ext.headings[0] if ext.headings else ext.title.strip())
    discussions: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for tr in re.findall(r'(?is)<tr\b[^>]*class="[^"]*discussion[^"]*"[^>]*>(.*?)</tr>', page_html):
        m = re.search(r'href="([^"]*discuss\.php\?d=(\d+)[^"]*)"[^>]*>(.*?)</a>', tr, re.I | re.S)
        if not m:
            continue
        did = m.group(2)
        if did in seen_ids:
            continue
        seen_ids.add(did)
        url = html_lib.unescape(m.group(1))
        subj = strip_html(m.group(3))
        ts_m = re.search(r'data-timestamp="(\d+)"', tr)
        ts = int(ts_m.group(1)) if ts_m else 0
        discussions.append(
            {
                "id": int(did),
                "subject": subj,
                "url": url,
                "ts": ts,
                "date": fmt_ts(ts) if ts else None,
                "summary": strip_html(tr)[:200],
            }
        )
        if len(discussions) >= limit:
            break
    if not discussions:
        for link in ext.links:
            m = re.search(r"discuss\.php\?d=(\d+)", link["href"])
            if m and m.group(1) not in seen_ids and link["text"]:
                seen_ids.add(m.group(1))
                discussions.append({"id": int(m.group(1)), "subject": link["text"], "url": link["href"], "ts": 0, "date": None})
                if len(discussions) >= limit:
                    break
    return {
        "cmid": int(cmid) if str(cmid).isdigit() else cmid,
        "title": title,
        "discussions": discussions,
    }


def parse_discussion_html(page_html: str, discussion_id: int | str) -> dict[str, Any]:
    ext = _RegionExtractor()
    ext.feed(page_html)
    title = ext.headings[1] if len(ext.headings) >= 2 else (ext.headings[0] if ext.headings else ext.title.strip())
    posts: list[dict[str, Any]] = []
    for art in re.findall(r'(?is)<article\b[^>]*data-region="post"[^>]*>(.*?)</article>', page_html):
        body_block = _extract_div_by_marker(art, r'<div[^>]+class="[^"]*post-content-container[^"]*"[^>]*>')
        header_block = _extract_div_by_marker(art, r"<header\b[^>]*>")
        ts_m = re.search(r'datetime="([^"]+)"', header_block)
        posts.append(
            {
                "header": strip_html(header_block)[:200],
                "datetime": ts_m.group(1) if ts_m else None,
                "body": strip_html(body_block or art),
            }
        )
    if not posts:
        main_block = _extract_div_by_marker(page_html, r'<div[^>]+role="main"[^>]*>')
        posts.append({"header": title, "datetime": None, "body": strip_html(main_block)})
    return {
        "discussion_id": int(discussion_id) if str(discussion_id).isdigit() else discussion_id,
        "title": title,
        "posts": posts,
    }


# ---------- Compact Agent-Friendly Formatters ----------


def format_status(info: dict[str, Any]) -> str:
    lines = ["# iSpace CLI Status"]
    lines.append(f"- base_url: {info.get('base_url')}")
    lines.append(f"- logged_in: {info.get('logged_in')} (circuit_breaker={info.get('session_expired')})")
    if info.get("auto_relogin"):
        lines.append(f"- auto_relogin: {info.get('auto_relogin')}")
    if info.get("userid"):
        lines.append(f"- userid: {info.get('userid')}")
    if info.get("timeremaining") is not None:
        rem = int(info["timeremaining"])
        lines.append(f"- session_ttl: {rem}s (~{rem // 60} min)")
    if info.get("expired_reason"):
        lines.append(f"- expired_reason: {info.get('expired_reason')} (at {info.get('expired_at')})")
    lines.append(f"- ical_fallback: {'configured' if info.get('has_ical') else 'not_configured'}")
    cache_info = info.get("cache") or {}
    lines.append(f"- cache: {cache_info.get('entries', 0)} entries ({cache_info.get('dir', '')})")
    return "\n".join(lines)


def format_courses(courses: list[dict[str, Any]]) -> str:
    lines = [f"# Enrolled Courses ({len(courses)})"]
    for c in courses:
        prog = f" | progress={int(c['progress'])}%" if c.get("hasprogress") and c.get("progress") is not None else ""
        lines.append(f"- [{c['id']}] {c.get('shortname') or '-'} | {c.get('fullname')}{prog}")
    return "\n".join(lines)


def format_ddl(events: list[dict[str, Any]], source: str, days: int) -> str:
    lines = [f"# iSpace Deadlines (source={source}, window={days}d, UTC+8, count={len(events)})"]
    if not events:
        lines.append("- (no matching deadlines)")
        return "\n".join(lines)
    for ev in events:
        ts = ev.get("timesort") or ev.get("due_ts")
        due_str = ev.get("due") or fmt_ts(ts) or "unknown"
        rel = ev.get("in") or fmt_relative(ts)
        course = ev.get("course") or "-"
        name = ev.get("name") or "(untitled)"
        mod = ev.get("modulename") or ""
        cmid = ev.get("cmid")
        meta = f" ({mod} cmid={cmid})" if mod and cmid else (f" ({mod})" if mod else "")
        lines.append(f"- [{due_str} | {rel}] {course} | {name}{meta}")
    return "\n".join(lines)


def format_course_tree(course_id: int | str, tree: dict[str, Any], mod_filter: str | None = None) -> str:
    sections = {str(s["id"]): s for s in tree.get("section", [])}
    cms = tree.get("cm", [])
    by_sec: dict[str, list[dict[str, Any]]] = {}
    for cm in cms:
        if not cm.get("uservisible", True):
            continue
        if mod_filter and cm.get("module") != mod_filter:
            continue
        by_sec.setdefault(str(cm.get("sectionid")), []).append(cm)

    lines = [f"# Course {course_id} Content Tree" + (f" (filter={mod_filter})" if mod_filter else "")]
    for sec in tree.get("section", []):
        sid = str(sec["id"])
        items = by_sec.get(sid, [])
        sec_title = (sec.get("rawtitle") or sec.get("title") or f"Section {sec.get('number')}").strip()
        if not items and mod_filter:
            continue
        lines.append(f"\n## {sec.get('number', 0)}. {sec_title}")
        for cm in items:
            done = " [done]" if cm.get("completionstate") == 1 else ""
            lines.append(f"- [{cm.get('module')} cmid={cm.get('id')}] {cm.get('name')}{done}")

    for sid, items in by_sec.items():
        if sid not in sections and items:
            lines.append("\n## Additional / Stealth Materials")
            for cm in items:
                done = " [done]" if cm.get("completionstate") == 1 else ""
                lines.append(f"- [{cm.get('module')} cmid={cm.get('id')}] {cm.get('name')}{done}")

    return "\n".join(lines)


def format_assignment(data: dict[str, Any]) -> str:
    lines = [f"# Assignment {data.get('cmid')}: {data.get('title')}"]
    if data.get("dates"):
        lines.append(f"Dates: {data['dates'].replace(chr(10), ' | ')}")
    if data.get("status"):
        lines.append("\n## Status")
        for k, v in data["status"].items():
            lines.append(f"- {k}: {v}")
    if data.get("feedback"):
        lines.append("\n## Feedback / Grade")
        for k, v in data["feedback"].items():
            lines.append(f"- {k}: {v}")
    if data.get("description"):
        lines.append("\n## Description")
        lines.append(data["description"][:2500])
    if data.get("attachments"):
        lines.append("\n## Attachments")
        for att in data["attachments"]:
            lines.append(f"- {att['name']} -> {att['url']}")
    return "\n".join(lines)


def format_page(data: dict[str, Any]) -> str:
    return f"# Page {data.get('cmid')}: {data.get('title')}\n\n{data.get('content', '')}"


def format_folder(data: dict[str, Any]) -> str:
    lines = [f"# Folder {data.get('cmid')}: {data.get('title')} ({len(data.get('files', []))} files)"]
    if data.get("has_zip_download"):
        lines.append(f"- zip_download: available (`ispace download {data.get('folder_url')}`)")
    for f in data.get("files", []):
        lines.append(f"- {f['name']} -> {f['url']}")
    return "\n".join(lines)


def format_forum(data: dict[str, Any]) -> str:
    lines = [f"# Forum {data.get('cmid')}: {data.get('title')}"]
    discs = data.get("discussions", [])
    if not discs:
        lines.append("- (no discussions)")
    for d in discs:
        dt = f"[{d['date']}] " if d.get("date") else ""
        lines.append(f"- [d={d['id']}] {dt}{d['subject']}")
    return "\n".join(lines)


def format_discussion(data: dict[str, Any]) -> str:
    lines = [f"# Discussion {data.get('discussion_id')}: {data.get('title')}"]
    for i, p in enumerate(data.get("posts", []), 1):
        lines.append(f"\n## Post {i}: {p.get('header', '')}")
        lines.append(p.get("body", "")[:3000])
    return "\n".join(lines)


def format_notifications(data: dict[str, Any]) -> str:
    items = data.get("notifications", [])
    lines = [f"# Notifications (unread={data.get('unreadcount', 0)}, shown={len(items)})"]
    if not items:
        lines.append("- (no notifications)")
    for n in items:
        mark = "[UNREAD] " if not n.get("read") else ""
        t = n.get("time") or fmt_ts(n.get("timecreated")) or ""
        subj = (n.get("subject") or n.get("shortenedsubject") or "").strip()
        lines.append(f"- {mark}[{t}] {subj}")
    return "\n".join(lines)
