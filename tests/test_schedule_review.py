"""The review must distinguish a one-percent target from an ON command."""
import pytest

from custom_components.switcher_cloud.schedule_ui import _display, _summary


@pytest.mark.parametrize("language, day, power", [(True, "שבת", "הפעלה"), (False, "Sat", "On")])
def test_review(language, day, power):
    row = {"days": ["sat"], "start": "2030-12-21T03:00:42+00:00", "enabled": True, "value": 1}
    summary = _summary(row, hebrew=language)
    assert day in summary and power in summary
    assert "1%" in _summary(row, hebrew=language, cover=True)
    assert ":42" in summary and _display(row["start"], form=True).endswith(":42")
