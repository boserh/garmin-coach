"""The daily report's prompt carries only the sections its request has data for."""
import inspect
import re

import pytest

from app.analysis import prompts, reports

KEYS = [k for k, _ in prompts._DAILY_SECTIONS if k]
FULL = dict.fromkeys([*KEYS, "athlete_profile", "away"], {"x": 1})


def test_everything_present_is_the_whole_prompt():
    assert prompts.daily_system(FULL) == prompts.SYSTEM


@pytest.mark.parametrize("key", KEYS)
def test_a_section_travels_with_its_field(key):
    text = dict(prompts._DAILY_SECTIONS)[key]
    assert text in prompts.daily_system({key: {"x": 1}})
    assert text not in prompts.daily_system({})


def test_memory_and_away_blocks_travel_with_their_fields():
    bare = prompts.daily_system({})
    assert prompts.PROFILE_BLOCK not in bare and prompts.AWAY_BLOCK not in bare
    assert prompts.PROFILE_BLOCK in prompts.daily_system({"athlete_profile": {"facts": [1]}})
    assert prompts.AWAY_BLOCK in prompts.daily_system({"away": {"periods": [1]}})


def test_every_section_key_is_a_field_the_report_really_sends():
    """A renamed field would silently drop its rules from every report."""
    src = inspect.getsource(reports.analyze_with_stats)
    sent = set(re.findall(r'user_content\["(\w+)"\] =', src))
    assert set(KEYS) <= sent, set(KEYS) - sent


def test_the_task_and_format_rules_are_always_sent():
    text = prompts.daily_system({})
    assert "ЗАВДАННЯ:" in text and "ФОРМАТ ВІДПОВІДІ:" in text


def test_no_prompt_describes_one_particular_athlete():
    """The app is multi-user: whose fitness this is comes from the request."""
    for text in (prompts.SYSTEM, prompts.SYSTEM_PLAN):
        assert "VO2max ~46" not in text and "VO2max близько" not in text and "Runna" not in text
