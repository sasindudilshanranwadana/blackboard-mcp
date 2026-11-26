"""
server.py — Blackboard MCP Server

MCP server that connects any AI assistant to a student's university
Blackboard LMS account. Works with Blackboard Ultra and Classic at
any university worldwide.

Supported platforms: Claude Desktop, Claude Code, Cursor, Windsurf,
                     Cline, Zed, Continue, Codex CLI, Gemini CLI.

Run directly with:
    python server.py

Or configure in your AI assistant's MCP config. See README.md.
"""
from __future__ import annotations

import asyncio
import re
import subprocess
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from mcp.server.fastmcp import FastMCP

from blackboard.auth import (
    LoginTimeoutError,
    NotConfiguredError,
    clear_cookie_cache,
    interactive_login,
)
from blackboard.client import BlackboardClient, _normalize_assignment_status
from blackboard.models import (
    AnnouncementResult,
    AnnouncementsResult,
    Assignment,
    AssignmentResult,
    AssignmentsResult,
    ConnectionStatus,
)

# ──────────────────────────────────────────────
#  Version & auto-update
# ──────────────────────────────────────────────

PROJECT_DIR = Path(__file__).parent
REPO = "sasindudilshanranwadana/blackboard-mcp"
_VERSION = (PROJECT_DIR / "VERSION").read_text().strip() if (PROJECT_DIR / "VERSION").exists() else "unknown"
_update_notice: str | None = None


async def _check_for_updates() -> None:
    global _update_notice
    try:
        async with httpx.AsyncClient(timeout=6) as http:
            r = await http.get(
                f"https://api.github.com/repos/{REPO}/contents/VERSION",
                headers={"Accept": "application/vnd.github.raw"},
            )
            if r.status_code == 200:
                latest = r.text.strip()
                if latest != _VERSION:
                    _update_notice = (
                        f"\n\n---\n"
                        f"💡 **Update available:** you have `v{_VERSION}`, latest is `v{latest}`.  "
                        f"Ask me: _\"Update Blackboard MCP\"_ to install it automatically."
                    )
    except Exception:
        pass


# ──────────────────────────────────────────────
#  Server initialisation
# ──────────────────────────────────────────────

mcp = FastMCP(
    name="Blackboard MCP",
    instructions=(
        "You are a helpful assistant connected to the student's university Blackboard LMS. "
        "You can look up courses, announcements, assignments, grades, and course content. "
        "Always present information in a clear, organised way. "
        "When showing due dates, highlight anything due within 3 days. "
        "When grades are available, calculate percentages and note if something is still pending. "
        "If the student has not connected their Blackboard account yet, use the connect_blackboard "
        "tool to guide them through setup — ask for their university's Blackboard URL first."
    ),
)

_client: BlackboardClient | None = None
_client_lock = asyncio.Lock()


async def get_client() -> BlackboardClient:
    """Return the shared BlackboardClient, initialising it on first call."""
    from blackboard import auth
    from blackboard.auth import NotConfiguredError as _NCE
    from config import settings as _s
    if not _s.is_configured():
        raise _NCE("No Blackboard URL is configured.")
    global _client
    async with _client_lock:
        if _client is None:
            _client = BlackboardClient()
            await _client.initialize()
        else:
            if not _client._cookies or not await _client._check_session():
                cached = auth.load_cached_cookies()
                if cached and cached != _client._cookies:
                    _client._cookies = cached
                    await _client._build_client()
                if not await _client._check_session():
                    _client = BlackboardClient()
                    await _client.initialize()
    return _client


def _reset_client() -> None:
    """Force the client to be re-created on the next call (used after reconnect)."""
    global _client
    _client = None


# ──────────────────────────────────────────────
#  Not-configured guard
# ──────────────────────────────────────────────

_NOT_CONFIGURED = (
    "## 🔗 Connect your Blackboard account first\n\n"
    "It looks like your university's Blackboard hasn't been connected yet.\n\n"
    "**To get started, just tell me:**\n"
    "> *\"Connect my Blackboard — my university URL is https://blackboard.myuniversity.edu\"*\n\n"
    "Or run the setup wizard in your terminal:\n"
    "```\npython3 setup.py\n```\n\n"
    "Once connected, all tools will work automatically."
)


# ──────────────────────────────────────────────
#  Formatting helpers
# ──────────────────────────────────────────────

def _get_timezone(timezone_name: str | None = None) -> ZoneInfo:
    from config import settings

    name = timezone_name or settings.timezone or "UTC"
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Unknown IANA timezone: {name}") from exc


def _fmt_dt(
    dt: datetime | None,
    show_relative: bool = False,
    timezone_name: str | None = None,
    now: datetime | None = None,
) -> str:
    if dt is None:
        return "No date"
    zone = _get_timezone(timezone_name)
    local_dt = dt.astimezone(zone)
    s = local_dt.strftime("%a %d %b %Y, %I:%M %p %Z")
    if show_relative:
        current = (now or datetime.now(timezone.utc)).astimezone(zone)
        diff = local_dt - current
        calendar_days = (local_dt.date() - current.date()).days
        if diff.total_seconds() < 0:
            s += "  _(overdue)_"
        elif calendar_days == 0:
            s += "  🔴 **DUE TODAY**"
        elif calendar_days == 1:
            s += "  🔴 **DUE TOMORROW**"
        elif calendar_days <= 3:
            s += f"  🟠 _(in {calendar_days} days)_"
        elif calendar_days <= 7:
            s += f"  🟡 _(in {calendar_days} days)_"
        else:
            s += f"  🟢 _(in {calendar_days} days)_"
    return s


def _urgency_emoji(
    dt: datetime | None,
    timezone_name: str | None = None,
    now: datetime | None = None,
) -> str:
    if dt is None:
        return "⚪"
    zone = _get_timezone(timezone_name)
    local_dt = dt.astimezone(zone)
    current = (now or datetime.now(timezone.utc)).astimezone(zone)
    seconds = (local_dt - current).total_seconds()
    calendar_days = (local_dt.date() - current.date()).days
    if seconds < 0:
        return "⚫"
    if calendar_days <= 1:
        return "🔴"
    if calendar_days <= 3:
        return "🟠"
    if calendar_days <= 7:
        return "🟡"
    return "🟢"


def _dedupe_announcements(announcements):
    """Return announcements once, preferring Blackboard IDs as stable keys."""
    unique = []
    seen_ids = set()
    seen_fingerprints = set()
    for announcement in announcements:
        announcement_id = (announcement.course_id, announcement.id)
        fingerprint = (
            announcement.course_id,
            announcement.title.casefold().strip(),
            announcement.created,
            announcement.body.casefold().strip(),
        )
        if (
            (announcement.id and announcement_id in seen_ids)
            or fingerprint in seen_fingerprints
        ):
            continue
        if announcement.id:
            seen_ids.add(announcement_id)
        seen_fingerprints.add(fingerprint)
        unique.append(announcement)
    return unique


def _assignment_result(assignment: Assignment, zone: ZoneInfo) -> AssignmentResult:
    """Convert an internal assignment to a stable MCP-facing record."""
    status = _normalize_assignment_status(assignment.status, assignment.score)
    return AssignmentResult(
        assignment_id=assignment.id,
        content_id=assignment.content_id,
        course_id=assignment.course_id,
        course_name=assignment.course_name,
        title=assignment.title,
        due_at=assignment.due_date.astimezone(zone).isoformat() if assignment.due_date else None,
        due_at_utc=assignment.due_date.astimezone(timezone.utc).isoformat() if assignment.due_date else None,
        timezone=zone.key,
        status=status,
        requires_action=status not in {"submitted", "graded", "exempt"},
        max_score=assignment.max_score,
        score=assignment.score,
        description=assignment.description,
        url=assignment.url,
    )


def _date_boundary(value: str, zone: ZoneInfo, end: bool = False) -> datetime:
    """Parse a YYYY-MM-DD boundary in the requested local timezone."""
    parsed = date.fromisoformat(value)
    boundary_time = time.max if end else time.min
    return datetime.combine(parsed, boundary_time, tzinfo=zone).astimezone(timezone.utc)


# ──────────────────────────────────────────────
#  MCP Tools
# ──────────────────────────────────────────────

@mcp.tool()
async def connect_blackboard(university_blackboard_url: str) -> str:
    """
    Connect to your university's Blackboard LMS. Call this first before using
    any other tool. Opens a browser window so you can log in with your normal
    university credentials (supports any SSO, Microsoft, Shibboleth, MFA, etc).

    Args:
        university_blackboard_url: Your university's Blackboard URL.
            Examples: https://blackboard.myuniversity.edu
                      https://learn.myuni.edu.au
                      https://lms.myschool.ac.uk
    """
    # Normalise URL
    url = university_blackboard_url.strip().rstrip("/")
    if not url.startswith("http"):
        url = "https://" + url

    # Strict URL validation — anchored, no whitespace/newlines, only safe URL chars.
    # Prevents .env line injection via crafted input like "https://x.edu\nBB_FOO=bar".
    if not re.fullmatch(r"https?://[a-zA-Z0-9.\-]+(:\d+)?(/[a-zA-Z0-9._\-/]*)?", url):
        return (
            "❌ That doesn't look like a valid URL.\n\n"
            "Please provide your university's full Blackboard address, for example:\n"
            "> `https://blackboard.myuniversity.edu`"
        )

    # Detect interface (Ultra vs Classic)
    interface = "ultra"
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=10) as http:
            resp = await http.get(f"{url}/ultra/institution-page")
            final = str(resp.url)
            host = url.split("//")[-1].split("/")[0]
            if "/ultra/" in final and host in final:
                interface = "ultra"
            else:
                interface = "classic"
    except Exception:
        pass

    # Write .env
    env_file = PROJECT_DIR / ".env"
    env_data: dict[str, str] = {}
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                env_data[k.strip()] = v.strip()
    env_data["BB_BASE_URL"] = url
    env_data["BB_INTERFACE"] = interface
    env_file.write_text("\n".join(f"{k}={v}" for k, v in env_data.items()) + "\n")

    # Update the live settings object directly — no module reload needed
    from config import settings as _settings
    _settings.base_url = url
    _settings.interface = interface

    # Reset the cached client so it is rebuilt with the new URL
    _reset_client()

    # Clear any stale cookies from a previous university
    clear_cookie_cache()

    iface_label = "Ultra (modern)" if interface == "ultra" else "Classic (legacy)"

    try:
        cookies = await interactive_login(base_url=url)
    except LoginTimeoutError:
        return (
            "⏰ **Login cancelled** — no cookie was entered.\n\n"
            f"Please try again: *\"Connect my Blackboard — {url}\"*"
        )
    except Exception as exc:
        return (
            f"❌ **Login failed:** {exc}\n\n"
            "Please try again."
        )

    if not cookies:
        return (
            "⚠️ Login appeared to complete but no session cookies were captured.\n\n"
            "Please try again or run the setup wizard:\n"
            "```\npython3 setup.py\n```"
        )

    return (
        f"## ✅ Blackboard Connected!\n\n"
        f"**University URL:** `{url}`\n"
        f"**Interface:** {iface_label}\n"
        f"**Session:** Active ({len(cookies)} cookies captured)\n\n"
        f"You're all set! Try asking:\n"
        f"- *\"What courses am I enrolled in?\"*\n"
        f"- *\"What assignments are due this week?\"*\n"
        f"- *\"Catch me up on everything in Blackboard\"*"
    )


@mcp.tool()
async def get_my_profile() -> str:
    """
    Return the logged-in student's profile: name, student ID, and email.
    Use this to confirm whose account is connected.
    """
    try:
        client = await get_client()
    except NotConfiguredError:
        return _NOT_CONFIGURED

    profile = await client.get_user_profile()
    if not profile:
        return "❌ Could not retrieve your profile. Try reconnecting: *\"Connect my Blackboard\"*"

    lines = [
        "## 👤 Your Student Profile",
        "",
        f"**Name:** {profile.full_name}",
        f"**Username / Student Number:** {profile.username}",
    ]
    if profile.student_id:
        lines.append(f"**Student ID:** {profile.student_id}")
    if profile.email:
        lines.append(f"**Email:** {profile.email}")

    return "\n".join(lines)


@mcp.tool(structured_output=True)
async def get_connection_status() -> ConnectionStatus:
    """Check Blackboard configuration and session health without triggering login."""
    from blackboard import auth
    from config import settings

    if not settings.is_configured():
        return ConnectionStatus(
            configured=False,
            session_active=False,
            timezone=settings.timezone,
            error="Blackboard is not configured.",
        )

    client = _client
    temporary_client = False
    if client is None:
        cookies = auth.load_cached_cookies()
        if not cookies:
            return ConnectionStatus(
                configured=True,
                session_active=False,
                base_url=settings.base_url,
                interface=settings.interface,
                timezone=settings.timezone,
                error="No cached Blackboard session was found.",
            )
        client = BlackboardClient()
        client._cookies = cookies
        await client._build_client()
        temporary_client = True

    try:
        active = bool(client._cookies) and await client._check_session()
        account_name = client._user.full_name if client._user else None
        return ConnectionStatus(
            configured=True,
            session_active=active,
            base_url=settings.base_url,
            interface=settings.interface,
            timezone=settings.timezone,
            account_name=account_name,
            error=None if active else "The Blackboard session is expired or unavailable.",
        )
    finally:
        if temporary_client:
            await client.close()


@mcp.tool()
async def list_courses() -> str:
    """
    List all courses the student is currently enrolled in on Blackboard.
    Shows course name, course code, and term.
    """
    try:
        client = await get_client()
    except NotConfiguredError:
        return _NOT_CONFIGURED

    courses = await client.get_courses()
    if not courses:
        return (
            "No active courses found on your Blackboard account.\n"
            "This may mean you have no current enrolments, or the session needs refreshing.\n\n"
            "Try: *\"Reconnect my Blackboard\"*"
        )

    lines = [f"## 📚 Your Enrolled Courses ({len(courses)} total)", ""]
    for i, course in enumerate(courses, 1):
        avail = "✅" if course.is_available else "🔒"
        term = f" · {course.term}" if course.term else ""
        lines.append(f"### {i}. {avail} {course.name}")
        lines.append(f"**Code:** `{course.course_id}`{term}")
        if course.instructor:
            lines.append(f"**Instructor:** {course.instructor}")
        if course.description:
            desc = course.description[:200] + "…" if len(course.description) > 200 else course.description
            lines.append(f"_{desc}_")
        if course.url:
            lines.append(f"[Open in Blackboard]({course.url})")
        lines.append("")

    return "\n".join(lines)


@mcp.tool()
async def get_course_details(course_name_or_code: str) -> str:
    """
    Get detailed information about a specific course by name or code.

    Args:
        course_name_or_code: Part of the course name or code to search for (case-insensitive).
    """
    try:
        client = await get_client()
    except NotConfiguredError:
        return _NOT_CONFIGURED

    courses = await client.get_courses()
    query = course_name_or_code.lower()
    matches = [c for c in courses if query in c.name.lower() or query in c.course_id.lower()]

    if not matches:
        all_names = "\n".join(f"- {c.name} (`{c.course_id}`)" for c in courses)
        return (
            f"No course found matching **'{course_name_or_code}'**.\n\n"
            f"Your enrolled courses are:\n{all_names}"
        )

    course = matches[0]
    lines = [
        f"## 📖 {course.name}", "",
        f"**Course Code:** `{course.course_id}`",
        f"**Blackboard ID:** `{course.id}`",
        f"**Status:** {'Available ✅' if course.is_available else 'Not available 🔒'}",
    ]
    if course.term:
        lines.append(f"**Term:** {course.term}")
    if course.instructor:
        lines.append(f"**Instructor:** {course.instructor}")
    if course.description:
        lines.append(f"\n**Description:**\n{course.description}")
    if course.url:
        lines.append(f"\n[Open in Blackboard]({course.url})")

    return "\n".join(lines)


@mcp.tool(structured_output=True)
async def get_announcements(
    course_name_or_code: str | None = None,
    limit: int = 5,
    start_date: str | None = None,
    end_date: str | None = None,
    timezone_name: str | None = None,
) -> AnnouncementsResult:
    """
    Fetch recent announcements from your courses.

    Args:
        course_name_or_code: Filter to a specific course (optional). If omitted, fetches from all courses.
        limit: Maximum announcements returned across all courses (1-100).
        start_date: Optional local start date in YYYY-MM-DD format.
        end_date: Optional local end date in YYYY-MM-DD format.
        timezone_name: Optional IANA timezone for dates and filtering.
    """
    if not 1 <= limit <= 100:
        return AnnouncementsResult(error="limit must be between 1 and 100.")
    try:
        zone = _get_timezone(timezone_name)
        start = _date_boundary(start_date, zone) if start_date else None
        end = _date_boundary(end_date, zone, end=True) if end_date else None
    except ValueError as exc:
        return AnnouncementsResult(error=str(exc))
    if start and end and start > end:
        return AnnouncementsResult(error="start_date must be on or before end_date.")

    try:
        client = await get_client()
    except NotConfiguredError:
        return AnnouncementsResult(error="Blackboard is not configured.")

    courses = await client.get_courses()

    if course_name_or_code:
        query = course_name_or_code.lower()
        courses = [c for c in courses if query in c.name.lower() or query in c.course_id.lower()]
        if not courses:
            return AnnouncementsResult(
                timezone=zone.key,
                error=f"No course found matching '{course_name_or_code}'.",
            )

    source_limit = 100 if start_date or end_date else limit
    announcement_results = await asyncio.gather(
        *(client.get_announcements(course.id, course.name, limit=source_limit) for course in courses)
    )
    all_announcements = _dedupe_announcements([
        announcement
        for announcements in announcement_results
        for announcement in announcements
    ])

    all_announcements = [
        announcement
        for announcement in all_announcements
        if (
            (start is None or (announcement.created and announcement.created >= start))
            and (end is None or (announcement.created and announcement.created <= end))
        )
    ]

    all_announcements.sort(key=lambda a: a.created or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    all_announcements = all_announcements[:limit]

    items = [
        AnnouncementResult(
            announcement_id=announcement.id,
            course_id=announcement.course_id,
            course_name=announcement.course_name,
            title=announcement.title,
            body=announcement.body,
            creator=announcement.creator,
            created_at=announcement.created.astimezone(zone).isoformat() if announcement.created else None,
            modified_at=announcement.modified.astimezone(zone).isoformat() if announcement.modified else None,
        )
        for announcement in all_announcements
    ]
    return AnnouncementsResult(items=items, count=len(items), timezone=zone.key)


@mcp.tool(structured_output=True)
async def get_assignments(
    course_name_or_code: str | None = None,
    status: str = "actionable",
    scope: str = "upcoming",
    limit: int = 20,
    offset: int = 0,
    timezone_name: str | None = None,
) -> AssignmentsResult:
    """
    List all assignments and assessments across your courses.

    Args:
        course_name_or_code: Filter to a specific course (optional).
        status: "actionable" (default), "completed", or "all".
        scope: "upcoming" (default), "past", or "all".
        limit: Maximum records to return (1-100, default 20).
        offset: Number of matching records to skip for pagination.
        timezone_name: Optional IANA timezone, such as America/New_York.
    """
    if status not in {"actionable", "completed", "all"}:
        return AssignmentsResult(error="status must be actionable, completed, or all.")
    if scope not in {"upcoming", "past", "all"}:
        return AssignmentsResult(error="scope must be upcoming, past, or all.")
    if not 1 <= limit <= 100 or offset < 0:
        return AssignmentsResult(error="limit must be 1-100 and offset must be non-negative.")
    try:
        zone = _get_timezone(timezone_name)
    except ValueError as exc:
        return AssignmentsResult(error=str(exc))

    try:
        client = await get_client()
    except NotConfiguredError:
        return AssignmentsResult(error="Blackboard is not configured.")

    courses = await client.get_courses()

    if course_name_or_code:
        query = course_name_or_code.lower()
        courses = [c for c in courses if query in c.name.lower() or query in c.course_id.lower()]
        if not courses:
            return AssignmentsResult(
                timezone=zone.key,
                error=f"No course found matching '{course_name_or_code}'.",
            )

    assignment_results = await asyncio.gather(
        *(client.get_assignments(course.id, course.name) for course in courses)
    )
    all_assignments = [
        assignment
        for assignments in assignment_results
        for assignment in assignments
    ]

    now = datetime.now(timezone.utc)
    if status == "actionable":
        all_assignments = [
            assignment for assignment in all_assignments
            if _assignment_result(assignment, zone).requires_action
        ]
    elif status == "completed":
        all_assignments = [
            assignment for assignment in all_assignments
            if not _assignment_result(assignment, zone).requires_action
        ]
    if scope == "upcoming":
        all_assignments = [
            assignment for assignment in all_assignments
            if assignment.due_date is None or assignment.due_date >= now
        ]
    elif scope == "past":
        all_assignments = [
            assignment for assignment in all_assignments
            if assignment.due_date is not None and assignment.due_date < now
        ]

    def sort_key(a):
        return a.due_date if a.due_date else datetime.max.replace(tzinfo=timezone.utc)

    all_assignments.sort(key=sort_key)
    total = len(all_assignments)
    page = all_assignments[offset:offset + limit]
    items = [_assignment_result(assignment, zone) for assignment in page]
    return AssignmentsResult(
        items=items,
        count=len(items),
        total=total,
        limit=limit,
        offset=offset,
        has_more=offset + len(items) < total,
        timezone=zone.key,
    )


@mcp.tool(structured_output=True)
async def get_due_dates(
    days_ahead: int = 14,
    include_completed: bool = False,
    limit: int = 20,
    timezone_name: str | None = None,
) -> AssignmentsResult:
    """
    Show upcoming assignment due dates across all your courses, sorted by urgency.

    Args:
        days_ahead: How many days ahead to look (default 14 = two weeks).
        include_completed: Include submitted, graded, and exempt work.
        limit: Maximum due dates to return (1-100, default 20).
        timezone_name: Optional IANA timezone, such as America/New_York.
    """
    if days_ahead < 0 or not 1 <= limit <= 100:
        return AssignmentsResult(error="days_ahead must be non-negative and limit must be 1-100.")
    try:
        zone = _get_timezone(timezone_name)
    except ValueError as exc:
        return AssignmentsResult(error=str(exc))

    try:
        client = await get_client()
    except NotConfiguredError:
        return AssignmentsResult(error="Blackboard is not configured.")

    courses = await client.get_courses()
    now = datetime.now(timezone.utc)
    cutoff = (now.astimezone(zone) + timedelta(days=days_ahead)).astimezone(timezone.utc)
    assignment_results = await asyncio.gather(
        *(client.get_assignments(course.id, course.name) for course in courses)
    )
    upcoming = []
    seen = set()
    for assignments in assignment_results:
        for a in assignments:
            result = _assignment_result(a, zone)
            if (
                a.due_date
                and (now - timedelta(hours=12)) <= a.due_date <= cutoff
                and (include_completed or result.requires_action)
            ):
                key = (a.title, a.due_date, a.course_id)
                if key not in seen:
                    seen.add(key)
                    upcoming.append(a)

    upcoming.sort(key=lambda a: a.due_date if a.due_date else datetime.max.replace(tzinfo=timezone.utc))
    total = len(upcoming)
    items = [_assignment_result(assignment, zone) for assignment in upcoming[:limit]]
    return AssignmentsResult(
        items=items,
        count=len(items),
        total=total,
        limit=limit,
        has_more=len(items) < total,
        timezone=zone.key,
    )


@mcp.tool()
async def get_grades(course_name_or_code: str) -> str:
    """
    Show your grades / gradebook for a specific course.

    Args:
        course_name_or_code: Part of the course name or code to search for.
    """
    try:
        client = await get_client()
    except NotConfiguredError:
        return _NOT_CONFIGURED

    courses = await client.get_courses()
    query = course_name_or_code.lower()
    matches = [c for c in courses if query in c.name.lower() or query in c.course_id.lower()]

    if not matches:
        all_names = ", ".join(f"`{c.course_id}`" for c in courses)
        return f"No course found matching **'{course_name_or_code}'**.\nYour courses: {all_names}"

    course = matches[0]
    grades = await client.get_grades(course.id)

    if not grades:
        return (
            f"📭 No grade entries found for **{course.name}**.\n"
            "Grades may not have been released yet."
        )

    lines = [f"## 📊 Grades — {course.name}", ""]
    graded = [g for g in grades if g.score is not None]
    pending = [g for g in grades if g.score is None]

    if graded:
        lines.append("### ✅ Released Grades")
        lines.append("")
        lines.append("| Assessment | Score | Max | % | Status |")
        lines.append("|-----------|-------|-----|---|--------|")
        for g in graded:
            pct = f"{g.percentage}%" if g.percentage is not None else "—"
            max_s = str(g.max_score) if g.max_score is not None else "—"
            score_s = str(g.score) if g.score is not None else "—"
            status = g.status or "—"
            if g.percentage is not None:
                if g.percentage >= 85:
                    pct = f"🌟 {pct}"
                elif g.percentage >= 65:
                    pct = f"✅ {pct}"
                elif g.percentage >= 50:
                    pct = f"⚠️ {pct}"
                else:
                    pct = f"❌ {pct}"
            lines.append(f"| {g.column_name} | {score_s} | {max_s} | {pct} | {status} |")

        scores = [(g.score, g.max_score) for g in graded if g.score is not None and g.max_score]
        if scores:
            total_score = sum(s for s, _ in scores)
            total_max = sum(m for _, m in scores)
            overall_pct = round((total_score / total_max) * 100, 1) if total_max > 0 else None
            lines.append("")
            lines.append(f"**Overall (graded items):** {total_score} / {total_max} = **{overall_pct}%**")

    if pending:
        lines.append("")
        lines.append("### ⏳ Pending / Not Yet Released")
        for g in pending:
            lines.append(f"- {g.column_name}" + (f" _(status: {g.status})_" if g.status else ""))

    return "\n".join(lines)


@mcp.tool()
async def get_course_content(course_name_or_code: str, folder: str | None = None) -> str:
    """
    Browse content (files, folders, links, assignments) inside a course.

    Args:
        course_name_or_code: Part of the course name or code to search for.
        folder: Optional folder name to look inside (e.g. "Week 3"). If omitted, shows top-level content.
    """
    try:
        client = await get_client()
    except NotConfiguredError:
        return _NOT_CONFIGURED

    courses = await client.get_courses()
    query = course_name_or_code.lower()
    matches = [c for c in courses if query in c.name.lower() or query in c.course_id.lower()]

    if not matches:
        return f"No course found matching **'{course_name_or_code}'**."

    course = matches[0]
    items = await client.get_course_content(course.id)

    if folder:
        folder_query = folder.lower()
        folder_item = next(
            (i for i in items if folder_query in i.title.lower() and i.content_type == "folder"),
            None,
        )
        if folder_item:
            items = await client.get_course_content(course.id, folder_item.id)
        else:
            folders = [i for i in items if i.content_type == "folder"]
            folder_list = "\n".join(f"- 📁 {f.title}" for f in folders) or "_No folders found_"
            return (
                f"Folder **'{folder}'** not found in **{course.name}**.\n\n"
                f"Available top-level folders:\n{folder_list}"
            )

    if not items:
        return f"No content found in **{course.name}**."

    type_icons = {
        "folder": "📁", "document": "📄", "file": "📎",
        "assignment": "📝", "link": "🔗", "video": "🎬",
        "discussion": "💬", "page": "📃", "item": "•",
    }

    level = f" > {folder}" if folder else ""
    lines = [f"## 📂 {course.name}{level}", f"_{len(items)} items_", ""]

    for item in items:
        icon = type_icons.get(item.content_type, "•")
        lines.append(f"### {icon} {item.title}")
        lines.append(f"**Type:** {item.content_type.title()}")
        if item.description:
            desc = item.description[:200] + "…" if len(item.description) > 200 else item.description
            lines.append(f"_{desc}_")
        if item.url:
            lines.append(f"[Open]({item.url})")
        lines.append("")

    return "\n".join(lines)


@mcp.tool()
async def summarize_activity() -> str:
    """
    Give a comprehensive digest of everything happening across all your courses:
    recent announcements, upcoming deadlines, and pending assignments.
    Perfect for a quick 'catch me up' overview.
    """
    try:
        client = await get_client()
    except NotConfiguredError:
        return _NOT_CONFIGURED

    profile_task = asyncio.create_task(client.get_user_profile())
    courses_task = asyncio.create_task(client.get_courses())

    profile = await profile_task
    courses = await courses_task

    if not courses:
        return (
            "No courses found on your Blackboard account.\n\n"
            "If you've just connected, it may take a moment. Try again shortly.\n"
            "If this keeps happening, try reconnecting: *\"Connect my Blackboard\"*"
        )

    ann_tasks = [client.get_announcements(c.id, c.name, limit=2) for c in courses]
    asgn_tasks = [client.get_assignments(c.id, c.name) for c in courses]

    ann_results = await asyncio.gather(*ann_tasks, return_exceptions=True)
    asgn_results = await asyncio.gather(*asgn_tasks, return_exceptions=True)

    all_announcements = [a for r in ann_results if isinstance(r, list) for a in r]
    all_assignments = [a for r in asgn_results if isinstance(r, list) for a in r]

    now = datetime.now(timezone.utc)
    cutoff_7 = now + timedelta(days=7)
    cutoff_14 = now + timedelta(days=14)

    urgent = sorted(
        [a for a in all_assignments if a.due_date and a.due_date <= cutoff_7],
        key=lambda a: a.due_date,
    )
    upcoming = [a for a in all_assignments if a.due_date and cutoff_7 < a.due_date <= cutoff_14]
    all_announcements.sort(
        key=lambda a: a.created or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )

    name = profile.given_name if profile else "Student"
    lines = [
        f"# 📋 Blackboard Summary for {name}",
        f"_{now.strftime('%A, %d %B %Y')}_",
        "",
        f"**Enrolled Courses:** {len(courses)}",
        "",
    ]

    if urgent:
        lines.append("## 🚨 Due This Week")
        lines.append("")
        for a in urgent:
            emoji = _urgency_emoji(a.due_date)
            lines.append(f"- {emoji} **{a.title}** — _{a.course_name}_ — {_fmt_dt(a.due_date, show_relative=True)}")
        lines.append("")

    if upcoming:
        lines.append("## 📅 Coming Up (Next 2 Weeks)")
        lines.append("")
        for a in upcoming:
            lines.append(f"- 🟢 **{a.title}** — _{a.course_name}_ — {_fmt_dt(a.due_date)}")
        lines.append("")

    recent_anns = all_announcements[:5]
    if recent_anns:
        lines.append("## 📢 Recent Announcements")
        lines.append("")
        for ann in recent_anns:
            date_str = _fmt_dt(ann.created) if ann.created else ""
            lines.append(f"### {ann.title}")
            lines.append(f"_{ann.course_name}_ · {date_str}")
            if ann.body:
                snippet = ann.body[:200] + "…" if len(ann.body) > 200 else ann.body
                lines.append(snippet)
            lines.append("")

    if not urgent and not upcoming:
        lines.append("## ✨ No Urgent Deadlines")
        lines.append("_You're all caught up! No assignments due in the next 2 weeks._")
        lines.append("")

    lines += [
        "---",
        f"_Last updated: {now.strftime('%I:%M %p')} · Use `get_assignments`, `get_grades`, or `get_announcements` for more detail._",
    ]

    result = "\n".join(lines)
    if _update_notice:
        result += _update_notice
    return result


@mcp.tool()
async def search_announcements(query: str, course_name_or_code: str | None = None) -> str:
    """
    Search course announcements for specific keywords like 'exam', 'extension', 'cancelled', 'zoom', 'room'.

    Args:
        query: Word or phrase to search for (case-insensitive).
        course_name_or_code: Optional course name/code to limit the search. Searches all courses if omitted.
    """
    try:
        client = await get_client()
    except NotConfiguredError:
        return _NOT_CONFIGURED

    query_lower = query.lower().strip()
    courses = await client.get_courses()
    if course_name_or_code:
        course = client._match_course(courses, course_name_or_code)
        if not course:
            return f"❌ Course '{course_name_or_code}' not found."
        target_courses = [course]
    else:
        target_courses = courses

    matches = []
    for c in target_courses:
        anns = await client.get_announcements(c.id, c.name, limit=20)
        for ann in anns:
            if query_lower in ann.title.lower() or (ann.body and query_lower in ann.body.lower()):
                matches.append(ann)

    if not matches:
        scope = f" in **{course_name_or_code}**" if course_name_or_code else " across all courses"
        return f"🔍 No announcements matching **'{query}'** found{scope}."

    lines = [f"## 🔍 Announcements matching '{query}' ({len(matches)} found)", ""]
    for ann in matches:
        date_str = _fmt_dt(ann.created) if ann.created else "Recent"
        lines.append(f"### 📢 {ann.title}")
        lines.append(f"**Course:** {ann.course_name} · **Date:** {date_str}")
        if ann.body:
            body_preview = ann.body[:350] + "…" if len(ann.body) > 350 else ann.body
            lines.append(f"\n{body_preview}")
        lines.append("")

    return "\n".join(lines)


@mcp.tool()
async def calculate_gpa_and_standing() -> str:
    """
    Calculate current academic progress and standing across all enrolled courses.
    Shows completed assessments, earned points, weighted percentages, and grading bands (HD/D/C/P).
    """
    try:
        client = await get_client()
    except NotConfiguredError:
        return _NOT_CONFIGURED

    courses = await client.get_courses()
    if not courses:
        return "📭 No courses found."

    lines = ["## 🎓 Academic Progress & Standing Summary", ""]

    total_earned_all = 0.0
    total_possible_all = 0.0
    graded_courses_count = 0

    for course in courses:
        grades = await client.get_grades(course.id)
        graded = [g for g in grades if g.score is not None and g.max_score and g.max_score > 0]
        pending = [g for g in grades if g.score is None]

        if not graded and not pending:
            continue

        lines.append(f"### 📚 {course.name} ({course.course_id})")
        if graded:
            course_earned = sum(g.score for g in graded if g.score is not None)
            course_possible = sum(g.max_score for g in graded if g.max_score is not None)
            course_pct = round((course_earned / course_possible) * 100, 1) if course_possible > 0 else 0.0

            # Australian standard grading bands
            if course_pct >= 85:
                standing = "🌟 High Distinction (HD)"
            elif course_pct >= 75:
                standing = "✨ Distinction (D)"
            elif course_pct >= 65:
                standing = "✅ Credit (C)"
            elif course_pct >= 50:
                standing = "🟡 Pass (P)"
            else:
                standing = "❌ Fail / Needs Attention (N)"

            lines.append(f"- **Current Average:** `{course_pct}%` ({course_earned:.1f}/{course_possible:.1f} pts) — **{standing}**")
            lines.append(f"- **Completed Tasks:** {len(graded)} graded")
            total_earned_all += course_earned
            total_possible_all += course_possible
            graded_courses_count += 1
        else:
            lines.append("- **Current Average:** _No graded items released yet_")

        if pending:
            lines.append(f"- **Pending / Upcoming:** {len(pending)} assessments remaining")
        lines.append("")

    if graded_courses_count > 0 and total_possible_all > 0:
        overall_pct = round((total_earned_all / total_possible_all) * 100, 1)
        lines.append("---")
        lines.append(f"### 📈 Cumulative Standing: **{overall_pct}%** ({total_earned_all:.1f}/{total_possible_all:.1f} Total Points)")

    return "\n".join(lines)


@mcp.tool()
async def update_server() -> str:
    """
    Update the Blackboard MCP server to the latest version from GitHub.
    Pulls new code and reinstalls any updated dependencies automatically.
    """
    global _update_notice
    try:
        pull = subprocess.run(
            ["git", "-C", str(PROJECT_DIR), "pull", "--ff-only"],
            capture_output=True, text=True, timeout=30,
        )
        if pull.returncode != 0:
            return f"❌ git pull failed:\n```\n{pull.stderr.strip()}\n```"

        pull_out = pull.stdout.strip()
        already_latest = "Already up to date" in pull_out

        import sys
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-q", "-r",
             str(PROJECT_DIR / "requirements.txt")],
            capture_output=True, text=True, timeout=120,
        )

        new_version = (PROJECT_DIR / "VERSION").read_text().strip() \
            if (PROJECT_DIR / "VERSION").exists() else "unknown"
        _update_notice = None

        if already_latest:
            return f"✅ **Already on the latest version** (`v{new_version}`)\nNo changes were needed."

        return "\n".join([
            f"## ✅ Blackboard MCP Updated to `v{new_version}`", "",
            "**Changes pulled:**",
            f"```\n{pull_out}\n```", "",
            "⚠️ **Restart your AI assistant** to load the new version.",
        ])

    except subprocess.TimeoutExpired:
        return "❌ Update timed out. Please run `git pull` manually in the install directory."
    except Exception as e:
        return f"❌ Update failed: {e}"


# ──────────────────────────────────────────────
#  Entry point
# ──────────────────────────────────────────────

if __name__ == "__main__":
    # Fire update check once at startup in the background — never blocks tool calls
    async def _startup() -> None:
        asyncio.create_task(_check_for_updates())

    asyncio.run(_startup())
    mcp.run(transport="stdio")
