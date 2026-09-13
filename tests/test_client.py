from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from blackboard.client import BlackboardClient
from blackboard.models import UserProfile


class GradeMetadataTests(IsolatedAsyncioTestCase):
    async def test_get_grades_joins_column_metadata(self):
        client = BlackboardClient()
        client._user = UserProfile(
            id="_42_1",
            username="student",
            given_name="Test",
            family_name="Student",
        )
        client._api_get = AsyncMock(side_effect=[
            {
                "results": [
                    {
                        "columnId": "_1753480_1",
                        "score": 18.0,
                        "status": "Graded",
                    }
                ]
            },
            {
                "results": [
                    {
                        "id": "_1753480_1",
                        "name": "Quiz 1",
                        "points": 20.0,
                        "contentId": "_content_1",
                        "contentHandler": {"url": "/ultra/courses/_7_1/outline/assessment/_9_1/overview"},
                    }
                ]
            },
        ])

        with patch("blackboard.client.settings.base_url", "https://blackboard.example.edu"):
            grades = await client.get_grades("_7_1")

        self.assertEqual(len(grades), 1)
        self.assertEqual(grades[0].column_id, "_1753480_1")
        self.assertEqual(grades[0].content_id, "_content_1")
        self.assertEqual(grades[0].column_name, "Quiz 1")
        self.assertEqual(grades[0].max_score, 20.0)
        self.assertEqual(grades[0].percentage, 90.0)
        self.assertEqual(
            grades[0].url,
            "https://blackboard.example.edu/ultra/courses/_7_1/outline/assessment/_9_1/overview",
        )
