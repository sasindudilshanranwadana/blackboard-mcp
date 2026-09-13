"""
blackboard/models.py — Pydantic data models for Blackboard entities.

These are the core data structures passed between the client and tools.
All datetimes are stored as UTC-aware datetime objects.
"""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

# ──────────────────────────────────────────────
#  Core entities
# ──────────────────────────────────────────────

class UserProfile(BaseModel):
    """The currently authenticated student."""
    id: str
    username: str
    given_name: str
    family_name: str
    email: str | None = None
    student_id: str | None = None

    @property
    def full_name(self) -> str:
        return f"{self.given_name} {self.family_name}".strip()


class Course(BaseModel):
    """A Blackboard course / unit the student is enrolled in."""
    id: str                                   # Internal Blackboard ID e.g. "_12345_1"
    course_id: str                            # Human-readable code e.g. "COMP101_2024_S1"
    name: str
    instructor: str | None = None
    term: str | None = None
    is_available: bool = True
    description: str | None = None
    url: str | None = None                 # Direct link to the course in Blackboard


class Announcement(BaseModel):
    """An announcement posted in a course."""
    id: str
    course_id: str
    course_name: str
    title: str
    body: str
    creator: str | None = None
    created: datetime | None = None
    modified: datetime | None = None


class AnnouncementResult(BaseModel):
    """An announcement record returned by an MCP tool."""
    announcement_id: str
    course_id: str
    course_name: str
    title: str
    body: str
    creator: str | None = None
    created_at: str | None = None
    modified_at: str | None = None


class AnnouncementsResult(BaseModel):
    """Structured result for announcement queries."""
    items: list[AnnouncementResult] = Field(default_factory=list)
    count: int = 0
    timezone: str = "UTC"
    error: str | None = None


class Assignment(BaseModel):
    """An assignment or assessment item in a course."""
    id: str
    course_id: str
    course_name: str
    title: str
    content_id: str | None = None
    due_date: datetime | None = None
    max_score: float | None = None
    score: float | None = None
    status: str | None = None             # e.g. "submitted", "graded", "needs_submission"
    description: str | None = None
    url: str | None = None


class AssignmentResult(BaseModel):
    """An assignment record returned by an MCP tool."""
    assignment_id: str
    content_id: str | None = None
    course_id: str
    course_name: str
    title: str
    due_at: str | None = None
    due_at_utc: str | None = None
    timezone: str = "UTC"
    status: str
    requires_action: bool
    max_score: float | None = None
    score: float | None = None
    description: str | None = None
    url: str | None = None


class AssignmentsResult(BaseModel):
    """Structured result for assignment and due-date queries."""
    items: list[AssignmentResult] = Field(default_factory=list)
    count: int = 0
    total: int = 0
    limit: int = 20
    offset: int = 0
    has_more: bool = False
    timezone: str = "UTC"
    error: str | None = None


class ConnectionStatus(BaseModel):
    """Lightweight Blackboard configuration and session health result."""
    configured: bool
    session_active: bool
    base_url: str | None = None
    interface: str | None = None
    timezone: str = "UTC"
    account_name: str | None = None
    error: str | None = None


class GradeEntry(BaseModel):
    """A single row in a course gradebook."""
    column_id: str | None = None
    content_id: str | None = None
    column_name: str
    score: float | None = None
    max_score: float | None = None
    status: str | None = None
    feedback: str | None = None
    url: str | None = None

    @property
    def percentage(self) -> float | None:
        if self.score is not None and self.max_score and self.max_score > 0:
            return round((self.score / self.max_score) * 100, 1)
        return None


class ContentItem(BaseModel):
    """A content item inside a course (folder, file, link, etc.)."""
    id: str
    title: str
    content_type: str                        # e.g. "document", "folder", "assignment", "link"
    description: str | None = None
    url: str | None = None
    children: list[ContentItem] = Field(default_factory=list)
