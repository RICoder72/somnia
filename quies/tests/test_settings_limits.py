"""The daily limits that replaced the dollar budget (REVIEW.md Part B) are present with sane defaults."""
import settings


def test_limits_section_present():
    limits = settings.cfg_section("limits")
    for key in ("max_ruminate_per_day", "max_solo_work_per_day", "max_archaeologize_per_day",
                "max_agent_minutes_per_day", "max_tokens_per_day"):
        assert key in limits, key
        assert isinstance(limits[key], int) and limits[key] >= 0
    assert limits.get("max_process_per_day", 0) == 0, "process cycles are bounded by inbox depth, not a cap"


def test_dollar_cap_is_gone():
    budget = settings.cfg_section("budget")
    assert "max_cost_per_day" not in budget


def test_search_defaults():
    search = settings.cfg_section("search")
    assert search["min_token_length"] >= 2
    assert 0 < search["min_rank_fallback"] < 1


def test_nudge_dedup_defaults():
    nudges = settings.cfg_section("nudges")
    assert 0 < nudges["dedup_similarity"] <= 1
    assert nudges["dedup_window_days"] >= 1
