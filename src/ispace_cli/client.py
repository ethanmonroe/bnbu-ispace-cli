#!/usr/bin/env python3
"""Zero-dependency HTTP client, session store, cache, pacing, and iCal parser for BNBU iSpace (Moodle 4.1).

Replaces Moodle's restricted `moodle_mobile_app` Web Service with Moodle 4.1's native web AJAX
(`lib/ajax/service.php`), `core_session_touch` keepalive, circuit breaker, and permanent `.ics` fallback.
"""

from __future__ import annotations

import hashlib
import html as html_lib
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

TZ = timezone(timedelta(hours=8))  # BNBU is UTC+8 all year
TZ_CN = TZ
DEFAULT_BASE_URL = "https://ispace.bnbu.edu.cn"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
MIN_REQUEST_INTERVAL_SEC = 0.4
KEYRING_SERVICE = "bnbu-ispace-cli"


class ISpaceError(Exception):
    """Generic iSpace/BNBU CLI error (exit code 1)."""

    exit_code = 1
    error_code = "ISPACE_ERROR"


class SessionExpiredError(ISpaceError):
    """Raised when the MoodleSession cookie is missing, expired, or circuit-broken (exit code 2)."""

    exit_code = 2
    error_code = "SESSION_EXPIRED"


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return now_utc().astimezone(TZ_CN).isoformat(timespec="seconds")


def fmt_ts(ts: int | float | None) -> str | None:
    if not ts:
        return None
    return datetime.fromtimestamp(int(ts), TZ_CN).strftime("%Y-%m-%d %H:%M")


def fmt_time(ts: int | float | None) -> str | None:
    """UTC+8 timestamp string compatible with bnbu-portal-mcp mail/notices modules."""
    if not ts:
        return None
    return datetime.fromtimestamp(int(ts), TZ_CN).strftime("%Y-%m-%d %H:%M (%a) UTC+8")


def html_to_text(s: str | None) -> str:
    """Convert simple HTML to readable plain text."""
    s = re.sub(r"(?is)<(script|style).*?</\1>", "", s or "")
    s = re.sub(r"(?i)<li[^>]*>", "\n- ", s)
    s = re.sub(r"(?i)</?(p|div|br|tr|h\d|ul|ol|table|blockquote)\b[^>]*>", "\n", s)
    s = html_lib.unescape(re.sub(r"<[^>]+>", "", s))
    return re.sub(r"\n\s*", "\n", re.sub(r"[^\S\n]+", " ", s)).strip()


def fmt_relative(ts: int | float | None, ref_ts: float | None = None) -> str:
    if not ts:
        return ""
    now_t = ref_ts if ref_ts is not None else time.time()
    diff = int(ts) - int(now_t)
    overdue = diff < 0
    sec = abs(diff)
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days >= 1:
        span = f"{days}d {hours}h" if hours else f"{days}d"
    elif hours >= 1:
        span = f"{hours}h {mins}m" if mins else f"{hours}h"
    else:
        span = f"{mins}m"
    return f"overdue {span}" if overdue else f"in {span}"


def redact(text: str, secrets: list[str] | None = None) -> str:
    """Strip sensitive cookies/tokens from text before printing."""
    if not text:
        return text
    out = re.sub(r"(authtoken=)[^&\s\"'<>]+", r"\1REDACTED", text)
    out = re.sub(r"(MoodleSession=)[^;\s\"'<>]+", r"\1REDACTED", out)
    out = re.sub(r"(sesskey=)[^&\s\"'<>]+", r"\1REDACTED", out)
    for sec in secrets or []:
        if sec and len(sec) >= 8:
            out = out.replace(sec, "REDACTED")
    return out


def config_dir() -> Path:
    """Unified config directory for session.json, notice_state.sqlite3, and mail cache."""
    if os.environ.get("ISPACE_CONFIG_DIR"):
        return Path(os.environ["ISPACE_CONFIG_DIR"]).expanduser()
    if os.environ.get("ISPACE_CONFIG"):
        return Path(os.environ["ISPACE_CONFIG"]).expanduser().parent
    xdg = os.environ.get("XDG_CONFIG_HOME")
    root = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return root / "ispace-cli"


def default_config_path() -> Path:
    env = os.environ.get("ISPACE_CONFIG")
    if env:
        return Path(env).expanduser()
    return config_dir() / "session.json"


def default_cache_dir() -> Path:
    env = os.environ.get("ISPACE_CACHE_DIR")
    if env:
        return Path(env).expanduser()
    xdg = os.environ.get("XDG_CACHE_HOME")
    root = Path(xdg).expanduser() if xdg else (Path.home() / ".cache")
    return root / "ispace-cli"


def save_private(path: Path, obj: Any) -> None:
    """Atomically write JSON with mode 0600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def get_optional_credentials() -> tuple[str, str] | None:
    """Return (username, password) from env vars or OS keychain if configured, else None."""
    u, p = os.environ.get("ISPACE_USERNAME"), os.environ.get("ISPACE_PASSWORD")
    if not (u and p):
        try:
            import keyring

            for svc in (KEYRING_SERVICE, "ispace-mcp"):
                u = keyring.get_password(svc, "username")
                p = keyring.get_password(svc, "password")
                if u and p:
                    break
        except Exception:
            u = p = None
    if u and p:
        return u, p
    return None


def get_credentials() -> tuple[str, str]:
    """Return BNBU credentials from env vars or OS keychain, or raise ISpaceError."""
    creds = get_optional_credentials()
    if not creds:
        raise ISpaceError(
            "No BNBU credentials configured. Run `ispace login` (OS keychain) "
            "or set ISPACE_USERNAME and ISPACE_PASSWORD."
        )
    return creds


class SessionStore:
    """Manages ~/.config/ispace-cli/session.json with strict 0600 permissions."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_config_path()

    def load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"base_url": DEFAULT_BASE_URL, "session_expired": False}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return {"base_url": DEFAULT_BASE_URL, "session_expired": False}
            data.setdefault("base_url", DEFAULT_BASE_URL)
            data.setdefault("session_expired", False)
            return data
        except (OSError, ValueError):
            return {"base_url": DEFAULT_BASE_URL, "session_expired": False}

    def save(self, data: dict[str, Any]) -> None:
        payload = dict(data)
        payload.setdefault("base_url", DEFAULT_BASE_URL)
        payload["updated_at"] = now_iso()
        save_private(self.path, payload)

    def update(self, **fields: Any) -> dict[str, Any]:
        data = self.load()
        data.update(fields)
        self.save(data)
        return data


class DiskCache:
    """Simple JSON file TTL cache + single-thread request pacer."""

    def __init__(self, cache_dir: Path | None = None, min_interval: float = MIN_REQUEST_INTERVAL_SEC) -> None:
        self.dir = cache_dir or default_cache_dir()
        self.min_interval = min_interval

    def _entry_path(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
        return self.dir / f"cache_{digest}.json"

    def get(self, key: str, ttl_seconds: int) -> Any | None:
        if ttl_seconds <= 0:
            return None
        path = self._entry_path(key)
        if not path.exists():
            return None
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
            if time.time() - float(obj.get("ts", 0)) <= ttl_seconds:
                return obj.get("data")
        except (OSError, ValueError, TypeError):
            return None
        return None

    def set(self, key: str, data: Any) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self._entry_path(key)
        tmp = path.with_name(path.name + ".tmp")
        payload = {"ts": time.time(), "key": key, "data": data}
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass

    def clear(self) -> int:
        if not self.dir.exists():
            return 0
        count = 0
        for p in self.dir.glob("cache_*.json"):
            try:
                p.unlink()
                count += 1
            except OSError:
                pass
        return count

    def stats(self) -> dict[str, Any]:
        if not self.dir.exists():
            return {"dir": str(self.dir), "entries": 0}
        entries = list(self.dir.glob("cache_*.json"))
        return {"dir": str(self.dir), "entries": len(entries)}

    def pace(self) -> None:
        """Ensure at least min_interval seconds between outbound HTTP calls."""
        if self.min_interval <= 0:
            return
        self.dir.mkdir(parents=True, exist_ok=True)
        ts_file = self.dir / ".last_req_ts"
        now_t = time.time()
        try:
            last = float(ts_file.read_text(encoding="utf-8").strip())
            wait = self.min_interval - (now_t - last)
            if wait > 0:
                time.sleep(min(wait, 2.0))
        except (OSError, ValueError):
            pass
        try:
            ts_file.write_text(f"{time.time():.6f}", encoding="utf-8")
        except OSError:
            pass


class _LoginDetectRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follows normal same-site redirects, but stops immediately if bounced to login/SSO."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        lower = (newurl or "").lower()
        if "/login/" in lower or "sso.bnbu.edu.cn" in lower or "/auth/oauth2/" in lower:
            raise SessionExpiredError("Redirected to login page; MoodleSession has expired.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _unescape_ical(val: str) -> str:
    return (
        val.replace("\\n", "\n")
        .replace("\\N", "\n")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\\\\", "\\")
        .strip()
    )


def _parse_ical_dt(raw: str, params: str = "") -> int | None:
    s = raw.strip()
    if not s:
        return None
    if re.fullmatch(r"\d{8}T\d{6}Z", s):
        dt = datetime.strptime(s, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    if re.fullmatch(r"\d{8}T\d{6}", s):
        dt = datetime.strptime(s, "%Y%m%dT%H%M%S").replace(tzinfo=TZ_CN)
        return int(dt.timestamp())
    if re.fullmatch(r"\d{8}", s):
        dt = datetime.strptime(s, "%Y%m%d").replace(tzinfo=TZ_CN)
        return int(dt.timestamp())
    return None


def parse_ical(ics_text: str) -> list[dict[str, Any]]:
    """Zero-dependency RFC 5545 VEVENT parser for Moodle iCal exports."""
    normalized = ics_text.replace("\r\n", "\n").replace("\r", "\n")
    unfolded_lines: list[str] = []
    for line in normalized.split("\n"):
        if line.startswith((" ", "\t")) and unfolded_lines:
            unfolded_lines[-1] += line[1:]
        else:
            unfolded_lines.append(line)

    events: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for line in unfolded_lines:
        if line == "BEGIN:VEVENT":
            cur = {}
            continue
        if line == "END:VEVENT":
            if cur is not None:
                ts = cur.get("dtend_ts") or cur.get("dtstart_ts")
                events.append(
                    {
                        "uid": cur.get("uid", ""),
                        "name": cur.get("summary", ""),
                        "course": cur.get("categories", ""),
                        "description": cur.get("description", ""),
                        "timesort": ts,
                        "due": fmt_ts(ts),
                        "source": "ical",
                    }
                )
            cur = None
            continue
        if cur is None or ":" not in line:
            continue
        key_part, val = line.split(":", 1)
        prop, params = key_part.split(";", 1) if ";" in key_part else (key_part, "")
        prop = prop.upper()
        if prop == "UID":
            cur["uid"] = val.strip()
        elif prop == "SUMMARY":
            cur["summary"] = _unescape_ical(val)
        elif prop == "DESCRIPTION":
            cur["description"] = _unescape_ical(val)
        elif prop == "CATEGORIES":
            cur["categories"] = _unescape_ical(val)
        elif prop == "DTSTART":
            cur["dtstart_ts"] = _parse_ical_dt(val, params)
        elif prop == "DTEND":
            cur["dtend_ts"] = _parse_ical_dt(val, params)

    events.sort(key=lambda e: e.get("timesort") or 0)
    return events


class ISpaceClient:
    """Pure-HTTP authenticated Moodle 4.1 client with auto-relogin, circuit breaker, cache, and iCal fallback."""

    def __init__(
        self,
        store: SessionStore | None = None,
        cache: DiskCache | None = None,
        timeout: int = 25,
        use_cache: bool = True,
        auto_relogin: bool = True,
    ) -> None:
        self.store = store or SessionStore()
        self.cache = cache or DiskCache()
        self.timeout = timeout
        self.use_cache = use_cache
        self.auto_relogin = auto_relogin and not bool(os.environ.get("ISPACE_NO_RELOGIN"))
        self.session_generation = 0
        self._relogin_attempted = False
        self._opener = urllib.request.build_opener(_LoginDetectRedirectHandler())

    @property
    def state(self) -> dict[str, Any]:
        return self.store.load()

    @property
    def site_url(self) -> str:
        return self.base_url()

    def base_url(self) -> str:
        return (os.environ.get("ISPACE_URL") or self.state.get("base_url") or DEFAULT_BASE_URL).rstrip("/")

    def sso_url(self) -> str:
        return (os.environ.get("ISPACE_SSO_URL") or "https://sso.bnbu.edu.cn").rstrip("/")

    def _secrets(self) -> list[str]:
        st = self.state
        vals = [st.get("moodle_session") or "", st.get("sesskey") or ""]
        ical = st.get("ical_url") or ""
        m = re.search(r"authtoken=([^&]+)", ical)
        if m:
            vals.append(m.group(1))
        return [v for v in vals if v]

    def can_auto_relogin(self) -> bool:
        if not self.auto_relogin or self._relogin_attempted:
            return False
        if self.state.get("relogin_blocked"):
            return False
        return get_optional_credentials() is not None

    def _mark_expired(self, reason: str, *, block_relogin: bool = False) -> None:
        st = self.state
        changed = False
        if not st.get("session_expired"):
            st["session_expired"] = True
            st["expired_at"] = now_iso()
            st["expired_reason"] = redact(reason, self._secrets())
            st["sesskey"] = None
            changed = True
        if block_relogin and not st.get("relogin_blocked"):
            st["relogin_blocked"] = True
            st["expired_at"] = now_iso()
            st["expired_reason"] = redact(reason, self._secrets())
            changed = True
        if changed:
            self.store.save(st)

    @staticmethod
    def _extract_moodle_cookie(cj: http.cookiejar.CookieJar) -> str | None:
        for c in cj:
            if c.name == "MoodleSession" and c.value:
                return c.value
        return None

    @staticmethod
    def _extract_sesskey(text: str) -> str | None:
        m = re.search(r'"sesskey"\s*:\s*"([^"]+)"', text) or re.search(r'name="sesskey"\s+value="([^"]+)"', text)
        return m.group(1) if m else None

    def _login_direct_form(self, opener: urllib.request.OpenerDirector, cj: http.cookiejar.CookieJar, user: str, pw: str) -> tuple[bool, str | None, str]:
        """Strategy 1: Standard Moodle web login form (/login/index.php with logintoken)."""
        login_url = f"{self.base_url()}/login/index.php"
        req_get = urllib.request.Request(login_url, headers={"User-Agent": DEFAULT_USER_AGENT}, method="GET")
        with opener.open(req_get, timeout=self.timeout) as resp:
            page = resp.read().decode("utf-8", errors="replace")
        m_tok = re.search(r'name="logintoken"\s+value="([^"]+)"', page) or re.search(
            r'value="([^"]+)"\s+name="logintoken"', page
        )
        form = {"username": user, "password": pw, "anchor": ""}
        if m_tok:
            form["logintoken"] = m_tok.group(1)
        data = urllib.parse.urlencode(form).encode("utf-8")
        req_post = urllib.request.Request(
            login_url,
            data=data,
            headers={
                "User-Agent": DEFAULT_USER_AGENT,
                "Content-Type": "application/x-www-form-urlencoded",
                "Referer": login_url,
            },
            method="POST",
        )
        with opener.open(req_post, timeout=self.timeout) as resp:
            final_url = resp.geturl()
            body = resp.read().decode("utf-8", errors="replace")
        if "/login/" not in final_url.lower() and "notloggedin" not in body[:4000]:
            return True, self._extract_sesskey(body), page
        return False, None, page

    def _login_bnbu_sso(
        self,
        opener: urllib.request.OpenerDirector,
        cj: http.cookiejar.CookieJar,
        user: str,
        pw: str,
        login_page_html: str,
    ) -> tuple[bool, str | None, str]:
        """Strategy 2: BNBU SSO (SM2 encrypted password) -> OAuth2/Portal redirect into iSpace."""
        from . import sm2

        sso = self.sso_url()
        # 1. Fetch SM2 public key
        req_pk = urllib.request.Request(
            f"{sso}/auth/flow/login/getSm2PubK",
            headers={"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/json"},
            method="GET",
        )
        with opener.open(req_pk, timeout=self.timeout) as resp:
            pub_key = json.loads(resp.read().decode("utf-8", errors="replace")).get("data")
        if not pub_key:
            return False, None, "Could not fetch BNBU SSO SM2 public key."

        # 2. Submit SM2-encrypted SSO login
        payload = json.dumps({"userName": user, "password": sm2.encrypt(pub_key, pw.encode("utf-8"))}).encode("utf-8")
        req_sso = urllib.request.Request(
            f"{sso}/auth/pwd/tencent/login",
            data=payload,
            headers={
                "User-Agent": DEFAULT_USER_AGENT,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Referer": f"{sso}/",
            },
            method="POST",
        )
        with opener.open(req_sso, timeout=self.timeout) as resp:
            j = json.loads(resp.read().decode("utf-8", errors="replace"))
        d = j.get("data") or {}
        if d.get("needVerifyCode"):
            return False, None, "BNBU SSO requested a verification code (CAPTCHA). Please sign in once in a browser."
        if not d.get("success"):
            msg = str(d.get("message") or j.get("message") or "SSO refused login")
            return False, None, f"BNBU SSO failed: {msg}"

        # 3. Follow iSpace OAuth2 login link from /login/index.php
        m_oauth = re.search(r'href="([^"]*auth/oauth2/login\.php[^"]*)"', login_page_html)
        if m_oauth:
            oauth_url = html_lib.unescape(m_oauth.group(1))
            if not oauth_url.startswith("http"):
                oauth_url = urllib.parse.urljoin(f"{self.base_url()}/", oauth_url)
            cur_url = oauth_url
            for _ in range(12):
                req_hop = urllib.request.Request(cur_url, headers={"User-Agent": DEFAULT_USER_AGENT}, method="GET")
                with opener.open(req_hop, timeout=self.timeout) as resp:
                    final_url = resp.geturl()
                    body = resp.read().decode("utf-8", errors="replace")
                m_js = re.search(r"""onload=["']\s*redirect\(\s*'([^']+)'""", body)
                if m_js:
                    cur_url = urllib.parse.urljoin(final_url, m_js.group(1))
                    continue
                if self.base_url().lower() in final_url.lower() and "/login/" not in final_url.lower() and "notloggedin" not in body[:4000]:
                    return True, self._extract_sesskey(body), ""
                break
        return False, None, "BNBU SSO succeeded but could not complete OAuth2 handoff to iSpace."

    def relogin(self, username: str | None = None, password: str | None = None, *, force: bool = False) -> dict[str, Any]:
        """Re-authenticate using stored OS keychain / env credentials (single-attempt anti-lockout guard)."""
        if not force:
            if self._relogin_attempted:
                raise SessionExpiredError("Auto-relogin already attempted once in this run; stopping to prevent lockout.")
            if self.state.get("relogin_blocked"):
                raise SessionExpiredError(
                    "Auto-relogin blocked after a previous failed login (anti-lockout). "
                    "Fix credentials via `ispace login` or clear via `ispace auth reset-breaker`."
                )

        if username and password:
            user, pw = username, password
        else:
            creds = get_optional_credentials()
            if not creds:
                raise SessionExpiredError("No saved credentials for auto-relogin. Run `ispace login` or `ispace auth import`.")
            user, pw = creds

        self._relogin_attempted = True
        cj = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
        method_used = "direct_form"
        last_err = "Invalid username or password on iSpace login."

        try:
            self.cache.pace()
            ok, sesskey, login_page = self._login_direct_form(opener, cj, user, pw)
            if not ok:
                method_used = "bnbu_sso"
                ok, sesskey, sso_err = self._login_bnbu_sso(opener, cj, user, pw, login_page)
                if not ok and sso_err:
                    last_err = sso_err
        except (urllib.error.URLError, ValueError, KeyError, OSError) as e:
            last_err = f"Login request error: {type(e).__name__}"
            ok, sesskey = False, None

        if not ok:
            self._mark_expired(last_err, block_relogin=True)
            raise SessionExpiredError(f"Auto-relogin failed ({redact(last_err, [pw])}). Circuit breaker locked.")

        cookie_val = self._extract_moodle_cookie(cj)
        if not cookie_val:
            self._mark_expired("Login succeeded but MoodleSession cookie missing", block_relogin=True)
            raise SessionExpiredError("Login did not return a MoodleSession cookie.")

        st = self.state
        st["moodle_session"] = cookie_val
        st["sesskey"] = sesskey
        st["session_expired"] = False
        st["relogin_blocked"] = False
        st["expired_at"] = None
        st["expired_reason"] = None
        st["notified_expired_at"] = None
        st["last_relogin_at"] = now_iso()
        st["last_relogin_method"] = method_used
        self.store.save(st)
        self.session_generation += 1
        return {"ok": True, "method": method_used, "has_sesskey": bool(sesskey)}

    def _ensure_session(self) -> dict[str, Any]:
        st = self.state
        env_cookie = os.environ.get("ISPACE_COOKIE") or os.environ.get("MOODLE_SESSION")
        if env_cookie and not st.get("moodle_session"):
            st["moodle_session"] = env_cookie.strip()
        if (not st.get("moodle_session") or st.get("session_expired")) and self.can_auto_relogin():
            self.relogin()
            st = self.state
        if not st.get("moodle_session"):
            raise SessionExpiredError(
                "No MoodleSession configured. Run `ispace login`, `push-auth-from-mac.sh`, or `ispace auth import`."
            )
        if st.get("session_expired"):
            raise SessionExpiredError(
                "Circuit breaker active: MoodleSession expired. Refresh with `ispace login` or `ispace auth import` "
                "(or use `ispace ddl --source ical` for deadlines)."
            )
        return st

    def _with_relogin(self, fn):
        try:
            return fn()
        except SessionExpiredError:
            if self.can_auto_relogin():
                self.relogin()
                return fn()
            raise

    def _headers(self, referer: str | None = None, content_type: str | None = None) -> dict[str, str]:
        st = self._ensure_session()
        hdrs = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "application/json, text/html, */*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
            "Cookie": f"MoodleSession={st['moodle_session']}",
            "Referer": referer or f"{self.base_url()}/my/",
        }
        if content_type:
            hdrs["Content-Type"] = content_type
        return hdrs

    def _request(
        self,
        url: str,
        method: str = "GET",
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        require_auth: bool = True,
    ) -> tuple[int, dict[str, str], bytes, str]:
        self.cache.pace()
        hdrs = headers if headers is not None else (self._headers() if require_auth else {"User-Agent": DEFAULT_USER_AGENT})
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                status = resp.getcode() or 200
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                body = resp.read()
                final_url = resp.geturl()
                return status, resp_headers, body, final_url
        except SessionExpiredError as e:
            if require_auth:
                self._mark_expired(str(e))
            raise
        except urllib.error.HTTPError as e:
            if require_auth and e.code in (401, 403):
                self._mark_expired(f"HTTP {e.code}")
                raise SessionExpiredError(f"Authentication rejected (HTTP {e.code}).") from None
            raise ISpaceError(f"HTTP {e.code} for {redact(url, self._secrets())}") from None
        except urllib.error.URLError as e:
            raise ISpaceError(f"Network error: {redact(str(e.reason), self._secrets())}") from None

    def fetch_sesskey(self, force: bool = False) -> str:
        st = self._ensure_session()
        if not force and st.get("sesskey"):
            return str(st["sesskey"])
        url = f"{self.base_url()}/my/"
        _, _, body, final_url = self._request(url, method="GET")
        text = body.decode("utf-8", errors="replace")
        if "/login/" in final_url.lower() or "notloggedin" in text[:4000]:
            self._mark_expired("Dashboard returned notloggedin")
            raise SessionExpiredError("MoodleSession is no longer logged in.")
        m = re.search(r'"sesskey"\s*:\s*"([^"]+)"', text) or re.search(r'name="sesskey"\s+value="([^"]+)"', text)
        if not m:
            self._mark_expired("Could not locate sesskey on /my/")
            raise SessionExpiredError("Could not extract sesskey from /my/; session may be invalid.")
        sesskey = m.group(1)
        self.store.update(sesskey=sesskey, session_expired=False)
        return sesskey

    def ajax(
        self,
        methodname: str,
        args: dict[str, Any] | None = None,
        cache_key: str | None = None,
        ttl: int = 0,
    ) -> Any:
        if self.use_cache and cache_key and ttl > 0:
            cached = self.cache.get(cache_key, ttl)
            if cached is not None:
                return cached

        def _do_ajax() -> Any:
            last_err: Exception | None = None
            for attempt in range(2):
                sesskey = self.fetch_sesskey(force=(attempt == 1))
                url = (
                    f"{self.base_url()}/lib/ajax/service.php"
                    f"?sesskey={urllib.parse.quote(sesskey)}&info={urllib.parse.quote(methodname)}"
                )
                payload = json.dumps([{"index": 0, "methodname": methodname, "args": args or {}}]).encode("utf-8")
                _, _, body, _ = self._request(
                    url,
                    method="POST",
                    data=payload,
                    headers=self._headers(content_type="application/json"),
                )
                try:
                    parsed = json.loads(body.decode("utf-8", errors="replace"))
                except ValueError:
                    self._mark_expired(f"Non-JSON response from {methodname}")
                    raise SessionExpiredError(
                        f"Unexpected non-JSON response from {methodname}; session likely expired."
                    ) from None

                if not isinstance(parsed, list) or not parsed:
                    raise ISpaceError(f"Malformed AJAX response from {methodname}.")
                item = parsed[0]
                if item.get("error"):
                    exc = item.get("exception") or {}
                    code = str(exc.get("errorcode") or "")
                    msg = str(exc.get("message") or "Unknown Moodle AJAX error")
                    if code == "invalidsesskey" and attempt == 0:
                        last_err = SessionExpiredError(msg)
                        continue
                    if code in ("servicerequireslogin", "requireloginerror", "notloggedin", "invalidsesskey"):
                        self._mark_expired(f"{methodname}: {code}")
                        raise SessionExpiredError(f"{methodname}: {msg} ({code})")
                    raise ISpaceError(f"{methodname}: {msg} ({code})")

                data = item.get("data")
                if cache_key and ttl > 0:
                    self.cache.set(cache_key, data)
                return data

            self._mark_expired(str(last_err or "sesskey retry exhausted"))
            raise SessionExpiredError("Session expired after sesskey refresh.")

        return self._with_relogin(_do_ajax)

    def get_html(self, path_or_url: str, cache_key: str | None = None, ttl: int = 0) -> str:
        if self.use_cache and cache_key and ttl > 0:
            cached = self.cache.get(cache_key, ttl)
            if isinstance(cached, str):
                return cached
        url = path_or_url if path_or_url.startswith("http") else f"{self.base_url()}/{path_or_url.lstrip('/')}"

        def _do_get() -> str:
            _, _, body, final_url = self._request(url, method="GET")
            text = body.decode("utf-8", errors="replace")
            if "/login/" in final_url.lower() or "notloggedin" in text[:4000]:
                self._mark_expired(f"Page redirected/notloggedin: {path_or_url}")
                raise SessionExpiredError("MoodleSession expired while fetching page.")
            if cache_key and ttl > 0:
                self.cache.set(cache_key, text)
            return text

        return self._with_relogin(_do_get)

    def get_userid(self) -> int:
        st = self.state
        if st.get("userid"):
            return int(st["userid"])
        res = self.ajax("core_session_time_remaining", {})
        uid = int(res["userid"])
        self.store.update(userid=uid)
        return uid

    def userid(self) -> int:
        return self.get_userid()

    def session_remaining(self) -> dict[str, Any]:
        res = self.ajax("core_session_time_remaining", {})
        if isinstance(res, dict) and res.get("userid"):
            self.store.update(userid=int(res["userid"]))
        return res

    def touch_session(self) -> bool:
        return bool(self.ajax("core_session_touch", {}))

    def courses(self, include_all: bool = False) -> list[dict[str, Any]]:
        classification = "all" if include_all else "inprogress"
        data = self.ajax(
            "core_course_get_enrolled_courses_by_timeline_classification",
            {"offset": 0, "limit": 100, "classification": classification, "sort": "fullname"},
            cache_key=f"courses_{classification}",
            ttl=1800,
        )
        raw = (data or {}).get("courses", [])
        return [
            {
                "id": int(c["id"]),
                "shortname": c.get("shortname"),
                "fullname": c.get("fullname"),
                "category": c.get("coursecategory"),
                "progress": c.get("progress"),
                "hasprogress": c.get("hasprogress"),
                "viewurl": c.get("viewurl"),
            }
            for c in raw
        ]

    def course_state(self, course_id: int) -> dict[str, Any]:
        raw = self.ajax(
            "core_courseformat_get_state",
            {"courseid": int(course_id)},
            cache_key=f"course_state_{course_id}",
            ttl=900,
        )
        return json.loads(raw) if isinstance(raw, str) else (raw or {})

    def action_events(self, days: int = 14, include_overdue: bool = False) -> list[dict[str, Any]]:
        now_t = int(time.time())
        lookback = 86400 * 30 if include_overdue else 86400
        horizon = now_t + int(days * 86400)
        data = self.ajax(
            "core_calendar_get_action_events_by_timesort",
            {"limitnum": 50, "timesortfrom": now_t - lookback},
            cache_key=f"ddl_ajax_{include_overdue}",
            ttl=300,
        )
        events: list[dict[str, Any]] = []
        for ev in (data or {}).get("events", []):
            ts = int(ev.get("timesort") or ev.get("timestart") or 0)
            if not include_overdue and ts < now_t:
                continue
            if ts > horizon:
                continue
            url = ev.get("url") or (ev.get("action") or {}).get("url") or ""
            cmid_m = re.search(r"[?&]id=(\d+)", url)
            events.append(
                {
                    "id": ev.get("id"),
                    "name": ev.get("name"),
                    "course": (ev.get("course") or {}).get("fullname"),
                    "course_id": (ev.get("course") or {}).get("id"),
                    "modulename": ev.get("modulename"),
                    "cmid": int(cmid_m.group(1)) if cmid_m else ev.get("instance"),
                    "timesort": ts,
                    "due_ts": ts,
                    "due": fmt_ts(ts),
                    "in": fmt_relative(ts, now_t),
                    "overdue": bool(ev.get("overdue")) or (ts < now_t),
                    "url": url,
                    "source": "ajax",
                }
            )
        events.sort(key=lambda x: x.get("timesort") or 0)
        return events

    def upcoming_deadlines(self, days: float = 14, include_overdue: bool = False, source: str = "auto") -> tuple[str, list[dict[str, Any]]]:
        """Return (used_source, events), automatically falling back to permanent .ics when expired."""
        if source == "ical":
            return "ical", self._ical_window(days, include_overdue)
        if source == "ajax":
            return "ajax", self.action_events(int(days), include_overdue)
        try:
            return "ajax", self.action_events(int(days), include_overdue)
        except SessionExpiredError:
            if self.state.get("ical_url"):
                return "ical_fallback", self._ical_window(days, include_overdue)
            raise

    def _ical_window(self, days: float, include_overdue: bool) -> list[dict[str, Any]]:
        now_t = int(time.time())
        lookback = 86400 * 30 if include_overdue else 0
        horizon = now_t + int(days * 86400)
        filtered: list[dict[str, Any]] = []
        for ev in self.fetch_ical_events(ttl=300):
            ts = ev.get("timesort")
            if not ts or ts < now_t - lookback or ts > horizon:
                continue
            item = dict(ev)
            item["due_ts"] = ts
            item["in"] = fmt_relative(ts, now_t)
            item["overdue"] = ts < now_t
            filtered.append(item)
        return filtered

    def generate_ical_url(self) -> str:
        sesskey = self.fetch_sesskey()
        form = urllib.parse.urlencode(
            {
                "sesskey": sesskey,
                "_qf__core_calendar_export_form": "1",
                "events[exportevents]": "all",
                "period[timeperiod]": "recentupcoming",
                "generateurl": "Get calendar URL",
            }
        ).encode("utf-8")
        url = f"{self.base_url()}/calendar/export.php"
        _, _, body, _ = self._request(
            url,
            method="POST",
            data=form,
            headers=self._headers(referer=url, content_type="application/x-www-form-urlencoded"),
        )
        text = body.decode("utf-8", errors="replace")
        m = re.search(r"https?://[^\s\"'<>]*calendar/export_execute\.php[^\s\"'<>]*", text)
        if not m:
            raise ISpaceError("Could not find generated calendar URL in /calendar/export.php response.")
        ical_url = html_lib.unescape(m.group(0))
        self.store.update(ical_url=ical_url)
        return ical_url

    def fetch_ical_events(self, ttl: int = 300) -> list[dict[str, Any]]:
        ical_url = os.environ.get("ISPACE_ICAL_URL") or self.state.get("ical_url")
        if not ical_url:
            raise ISpaceError("No ical_url configured. Run `ispace auth gen-ical` while logged in.")
        cache_key = "ical_events"
        if self.use_cache and ttl > 0:
            cached = self.cache.get(cache_key, ttl)
            if isinstance(cached, list):
                return cached
        _, _, body, _ = self._request(ical_url, method="GET", require_auth=False)
        text = body.decode("utf-8", errors="replace")
        if "BEGIN:VCALENDAR" not in text:
            raise ISpaceError("iCal URL did not return a valid VCALENDAR document.")
        events = parse_ical(text)
        if ttl > 0:
            self.cache.set(cache_key, events)
        return events

    def download(self, target: str, out_dir: Path, filename: str | None = None) -> dict[str, Any]:
        out_dir.mkdir(parents=True, exist_ok=True)

        def _do_download() -> dict[str, Any]:
            url = target
            method = "GET"
            post_data: bytes | None = None
            content_type: str | None = None

            if target.isdigit():
                url = f"{self.base_url()}/mod/resource/view.php?id={target}&redirect=1"
            elif "/mod/folder/view.php" in target:
                m = re.search(r"[?&]id=(\d+)", target)
                if m:
                    sesskey = self.fetch_sesskey()
                    url = f"{self.base_url()}/mod/folder/download_folder.php"
                    method = "POST"
                    post_data = urllib.parse.urlencode({"id": m.group(1), "sesskey": sesskey}).encode("utf-8")
                    content_type = "application/x-www-form-urlencoded"
            elif not target.startswith("http"):
                url = f"{self.base_url()}/{target.lstrip('/')}"
            else:
                host = urllib.parse.urlparse(url).netloc.lower()
                expected = urllib.parse.urlparse(self.base_url()).netloc.lower()
                if host != expected:
                    raise ISpaceError(f"Refusing to send MoodleSession cookie to non-iSpace host: {host}")

            status, hdrs, body, final_url = self._request(
                url,
                method=method,
                data=post_data,
                headers=self._headers(content_type=content_type),
            )
            ctype = hdrs.get("content-type", "")
            if "text/html" in ctype.lower() and b"notloggedin" in body[:4000]:
                self._mark_expired("Download returned login page")
                raise SessionExpiredError("MoodleSession expired during download.")

            name = filename
            if not name:
                cd = hdrs.get("content-disposition", "")
                m_utf8 = re.search(r"filename\*=UTF-8''([^;\s]+)", cd, re.I)
                m_plain = re.search(r'filename="?([^";]+)"?', cd, re.I)
                if m_utf8:
                    name = urllib.parse.unquote(m_utf8.group(1))
                elif m_plain:
                    name = m_plain.group(1).strip()
            if not name:
                parsed_path = urllib.parse.unquote(urllib.parse.urlparse(final_url).path)
                name = Path(parsed_path).name or f"ispace_download_{int(time.time())}"
            name = re.sub(r"[\\/\x00]+", "_", name).strip() or "download.bin"

            dest = out_dir / name
            tmp = dest.with_name(dest.name + ".part")
            tmp.write_bytes(body)
            os.replace(tmp, dest)
            return {
                "path": str(dest),
                "filename": name,
                "bytes": len(body),
                "content_type": ctype,
                "status": status,
            }

        return self._with_relogin(_do_download)

    def notify_webhook(self, webhook_url: str, message: str) -> bool:
        payload = json.dumps(
            {
                "event": "ispace_session_expired",
                "text": message,
                "content": message,
                "message": message,
                "timestamp": now_iso(),
            }
        ).encode("utf-8")
        try:
            self._request(
                webhook_url,
                method="POST",
                data=payload,
                headers={"User-Agent": DEFAULT_USER_AGENT, "Content-Type": "application/json"},
                require_auth=False,
            )
            return True
        except ISpaceError:
            return False


# Alias for compatibility with companion modules
ISpace = ISpaceClient
