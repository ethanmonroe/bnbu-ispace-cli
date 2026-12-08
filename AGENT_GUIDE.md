# `ispace` CLI — Agent Tool Guide (For Grok Bot / AI Agents)

`ispace` is a fast, pure-HTTP CLI for BNBU iSpace, School Mail (Tencent Exmail ActiveSync), MIS, and OA Portal.
Default output is ultra-compact plain text to minimize tokens; pass `--json` (before or after the subcommand) for strict JSON, and `--no-cache` to bypass local 3–30 min TTL cache.

## Core iSpace Commands (Zero Password on VPS)

```bash
ispace status                                     # Check session TTL, circuit-breaker, and iCal status
ispace ddl [--days 14] [--overdue]                # Upcoming deadlines (auto falls back to permanent .ics)
ispace courses                                    # List enrolled courses with numeric IDs
ispace course <course_id> [--type assign|folder]  # Sections & modules (cmid) in one course
ispace assignments [--course <id>]                # List assignments across courses
ispace assign <cmid>                              # Assignment description, due date, submission & grade
ispace page <cmid>                                # Read Moodle Page plain text
ispace folder <cmid>                              # List downloadable files in a Folder
ispace announcements [--course <id>] [--body]     # Recent course announcements across all courses
ispace discussion <discussion_id>                 # Read a specific announcement post
ispace notifications [--unread] [--limit 10]      # Recent iSpace notifications
ispace search-text [keywords...] [--pages]        # Search courses/announcements (default: exam/midterm/final/quiz)
ispace new-notices [--no-mark-seen] [--mail-from @bnbu.edu.cn]
ispace download <url_or_cmid> -o <dir>            # Download file or folder ZIP
```

## School Mail (Optional, ActiveSync HTTPS)

```bash
ispace mail sync                                  # Sync recent 3 months into local cache
ispace mail list --limit 10                       # List Inbox messages
ispace mail search "<keyword>"                    # Search cached emails
ispace mail read "<folder_id>:<item_id>"          # Read email body
ispace mail send --to <addr> --subject <subj> --body <body>  # Preview only; add --confirm only after user approves
```

## MIS & OA Portal (Optional, Requires SSO Credentials)

```bash
ispace mis-timetable                              # Current class timetable
ispace mis-grades                                 # Grades & GPA
ispace mis-evaluations                            # Teaching evaluation status
ispace leave-list                                 # OA Leave Application history
```

## Exit Codes & Circuit Breaker

- `0`: Success.
- `2`: `SESSION_EXPIRED` (circuit breaker tripped — **never retry in a loop**).
  - If auto-relogin (`ispace login` or `ISPACE_USERNAME`/`ISPACE_PASSWORD`) is configured, the CLI already automatically retries login once on expiry; exit code `2` means either no credentials are stored or auto-relogin failed and tripped the anti-lockout guard.
  - Ask the user to run `ispace login` (auto-relogin mode) or `./push-auth-from-mac.sh --clipboard --ssh <vps>` (zero-password mode).
  - `ispace ddl` still works automatically via the permanent read-only `.ics` fallback.
- `1`: Network / invalid argument / configuration error.
