"""Dedupe behaviour of nudges (REVIEW.md M-1): near-duplicates collapse, distinct notes survive."""
from datetime import datetime, timezone

from nudges import is_near_duplicate, note_similarity, token_set, build_dream_note_nudges


def test_token_set_drops_stopwords_and_case():
    assert token_set("The Xbox and the Series") == {"xbox", "series"}


def test_similarity_bounds():
    assert note_similarity("alpha beta gamma", "alpha beta gamma") == 1.0
    assert note_similarity("alpha beta gamma", "delta epsilon") == 0.0


def test_reworded_duplicate_detected():
    a = "Matthew keeps returning to living-world simulation games; nudge him toward Shadows of Doubt again"
    b = "Nudge Matthew toward Shadows of Doubt again: he keeps returning to living-world simulation games"
    assert is_near_duplicate(a, b, 0.6)


def test_unrelated_notes_not_duplicates():
    a = "Matthew keeps returning to living-world simulation games"
    b = "The Neptune Islands shark trip pricing needs confirming before March"
    assert not is_near_duplicate(a, b, 0.6)


def _notes(texts):
    now = datetime.now(timezone.utc).isoformat()
    return [{"note": n, "timestamp": now} for n in texts]


def test_build_nudges_groups_similar_notes_and_keeps_distinct_ones():
    notes = _notes([
        "Matthew keeps returning to living-world simulation games; nudge him toward Shadows of Doubt again",
        "Nudge Matthew toward Shadows of Doubt again: he keeps returning to living-world simulation games",
        "He keeps returning to living-world simulation games, so nudge Matthew toward Shadows of Doubt",
        "Remind Matthew the Rodney Fox shark trip deposit is due",
    ])
    out = build_dream_note_nudges("gta", notes, max_per_node=10, dedup_similarity=0.6)
    texts = [n["note"] for n in out]
    assert sum("Shadows" in x for x in texts) == 1, "three rewordings of one nudge must collapse to one"
    assert any("shark" in x.lower() for x in texts), "a distinct personal nudge must not be dropped"
    gta = next(n for n in out if "Shadows" in n["note"])
    assert "re-flagged 3×" in gta["note"], "the collapsed nudge records how often it recurred"


def test_dedup_can_be_disabled():
    notes = _notes(["Ask Matthew about Shadows of Doubt", "Ask Matthew about Shadows of Doubt again"])
    assert len(build_dream_note_nudges("n", notes, max_per_node=10, dedup=False)) == 2
