from apps.api_token.scopes import ApiTokenScope
from apps.api_token.tests.test_scopes import ScopeTestCase
from apps.track.models import TimeEntry

QUERY = """
    query ($date: Date!) {
      private { myTimeEntries(date: $date) { isBillable durationAdjustment } }
    }
"""


class TestBillableFields(ScopeTestCase):
    def test_time_entries_show_billable_and_duration_adjustment(self):
        TimeEntry.objects.filter(pk=self.time_entry.pk).update(duration=60, duration_adjustment=-15, is_billable=False)
        content = self.token_query(QUERY, [ApiTokenScope.TIME_ENTRY_READ], {"date": self.date.isoformat()})
        assert "errors" not in content
        assert content["data"]["private"]["myTimeEntries"] == [{"isBillable": False, "durationAdjustment": -15}]
