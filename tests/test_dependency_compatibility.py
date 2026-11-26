from pathlib import Path

from server import mcp


def test_mcp_dependency_is_pinned_to_the_supported_major_version() -> None:
    requirements = (Path(__file__).parents[1] / "requirements.txt").read_text()
    assert "mcp[cli]>=1." in requirements
    assert "<2" in requirements


def test_data_tools_advertise_structured_output_schemas() -> None:
    tools = {tool.name: tool for tool in mcp._tool_manager.list_tools()}

    expected = {
        "get_due_dates": "AssignmentsResult",
        "get_assignments": "AssignmentsResult",
        "get_announcements": "AnnouncementsResult",
        "get_connection_status": "ConnectionStatus",
    }
    for name, schema_title in expected.items():
        assert tools[name].output_schema is not None
        assert tools[name].output_schema["title"] == schema_title
