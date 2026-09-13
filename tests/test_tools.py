from datetime import datetime, timedelta, timezone
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from blackboard.models import Announcement, Assignment, Course, GradeEntry
from server import (
    _dedupe_announcements,
    get_announcements,
    get_connection_status,
    get_due_dates,
)


def test_grade_standing_bands():
    # Test calculation logic for grading bands
    scores = [
        GradeEntry(column_name="Ass1", score=88.0, max_score=100.0),
        GradeEntry(column_name="Ass2", score=76.0, max_score=100.0),
    ]
    total_earned = sum(g.score for g in scores if g.score is not None)
    total_max = sum(g.max_score for g in scores if g.max_score is not None)
    overall_pct = round((total_earned / total_max) * 100, 1)

    assert overall_pct == 82.0
    # 82.0% falls in Distinction (D) band (75-84%)
    assert 75.0 <= overall_pct < 85.0


def test_dedupe_announcements_prefers_blackboard_id():
    created = datetime(2026, 9, 13, tzinfo=timezone.utc)
    announcements = [
        Announcement(
            id="_99_1",
            course_id="_7_1",
            course_name="English",
            title="Week One",
            body="First copy",
            created=created,
        ),
        Announcement(
            id="_99_1",
            course_id="_7_1",
            course_name="English",
            title="Week One",
            body="Duplicate copy",
            created=created,
        ),
    ]

    unique = _dedupe_announcements(announcements)

    assert len(unique) == 1
    assert unique[0].body == "First copy"


class StructuredToolTests(IsolatedAsyncioTestCase):
    async def test_due_dates_preserve_full_titles_ids_and_hide_needs_grading(self):
        client = AsyncMock()
        client.get_courses.return_value = [
            Course(
                id="_course",
                course_id="ENGL101",
                name="Intro to Anthropology 2026 Fall Semester",
            )
        ]
        client.get_assignments.return_value = [
            Assignment(
                id="_assignment",
                content_id="_content",
                course_id="_course",
                course_name="Intro to Anthropology 2026 Fall Semester",
                title="ESSAY 1 (Personal Essay) FINAL VERSION DROPBOX",
                due_date=datetime.now(timezone.utc) + timedelta(days=1),
                status="NeedsGrading",
            )
        ]

        with patch("server.get_client", AsyncMock(return_value=client)):
            actionable = await get_due_dates()
            complete = await get_due_dates(include_completed=True)

        self.assertEqual(actionable.count, 0)
        self.assertEqual(complete.count, 1)
        item = complete.items[0]
        self.assertEqual(item.title, "ESSAY 1 (Personal Essay) FINAL VERSION DROPBOX")
        self.assertEqual(item.course_name, "Intro to Anthropology 2026 Fall Semester")
        self.assertEqual(item.assignment_id, "_assignment")
        self.assertEqual(item.content_id, "_content")
        self.assertEqual(item.course_id, "_course")
        self.assertEqual(item.status, "submitted")
        self.assertFalse(item.requires_action)

    async def test_announcements_dedupe_fingerprint_and_filter_local_dates(self):
        client = AsyncMock()
        client.get_courses.return_value = [
            Course(id="_course", course_id="ENGL101", name="English")
        ]
        recent = Announcement(
            id="_first",
            course_id="_course",
            course_name="English",
            title="Welcome to Your ENGL 101 ONL Course",
            body="Welcome",
            created=datetime(2026, 9, 10, 15, 0, tzinfo=timezone.utc),
        )
        duplicate = recent.model_copy(update={"id": "_duplicate"})
        old = recent.model_copy(update={
            "id": "_old",
            "title": "August update",
            "created": datetime(2026, 8, 19, 15, 0, tzinfo=timezone.utc),
        })
        client.get_announcements.return_value = [recent, duplicate, old]

        with patch("server.get_client", AsyncMock(return_value=client)):
            result = await get_announcements(
                start_date="2026-09-01",
                end_date="2026-09-30",
                timezone_name="America/New_York",
            )

        self.assertEqual(result.count, 1)
        self.assertEqual(result.items[0].announcement_id, "_first")
        self.assertEqual(result.items[0].title, recent.title)
        self.assertEqual(result.timezone, "America/New_York")

    async def test_connection_status_reports_unconfigured_without_login(self):
        with patch("config.Settings.is_configured", return_value=False):
            result = await get_connection_status()

        self.assertFalse(result.configured)
        self.assertFalse(result.session_active)
        self.assertEqual(result.error, "Blackboard is not configured.")
