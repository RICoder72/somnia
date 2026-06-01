"""
Dream-note nudge assembly for Somnia's /session endpoint.

Replaces the naive `for dn in dream_notes[-3:]` surfacing with timestamp-aware
logic that fixes two distinct bugs:

  (A) Correctness — resolved concerns kept surfacing forever. A dream note
      carrying a resolution marker (or structured kind='resolution'/resolved=True)
      establishes a resolution boundary; concern notes at/older than the most
      recent resolution on the same node are suppressed.

  (B) Habituation — identical concern text repeated every cycle with no staleness
      indicator. Near-duplicate notes are collapsed (newest kept, repeats counted),
      surviving notes are age-annotated, and notes older than a freshness window
      age off entirely. Live concerns stay fresh because the ruminator re-appends
      them each cycle; only genuinely-abandoned ones fall off.

Self-contained: depends only on a node's own dream_notes array. No cross-node
linkage (the ruminator's proposed resolution-node scan keyed off a node that
was never created).
"""

import re
from datetime import datetime, timezone

# Strong, conservative resolution sentinels. We deliberately do NOT match a bare
# "resolved" anywhere in the text (concern notes say "needs to be resolved"),
# only explicit boundary markers.
RESOLUTION_PATTERNS = [
    re.compile(r"\bDISCREPANCY RESOLVED\b", re.I),
    re.compile(r"\[RESOLVED\]", re.I),
    re.compile(r"\bRESOLVED\s*[—:\-]", re.I),
]

_RUMINATOR_PREFIX = re.compile(r"^\s*\[ruminator[^\]]*\]\s*", re.I)
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_NON_ALNUM = re.compile(r"[^a-z0-9 ]")
_WS = re.compile(r"\s+")


def _parse_note(dn):
    """Normalize one dream_notes entry to {text, ts(datetime|None), resolved(bool)}."""
    if isinstance(dn, dict):
        text = (dn.get("note") or "").strip()
        ts_raw = dn.get("timestamp")
        resolved_flag = bool(dn.get("resolved", False)) or dn.get("kind") == "resolution"
    else:
        text, ts_raw, resolved_flag = str(dn).strip(), None, False

    dt = None
    if ts_raw:
        try:
            dt = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            dt = None
    return {"text": text, "ts": dt, "resolved": resolved_flag}


def _is_resolution(p):
    return p["resolved"] or any(pat.search(p["text"]) for pat in RESOLUTION_PATTERNS)


def _signature(text):
    """Dedup signature: drop ruminator prefix + dates + punctuation, leading content only."""
    t = _RUMINATOR_PREFIX.sub("", text)
    t = _ISO_DATE.sub("", t)
    t = _NON_ALNUM.sub(" ", t.lower())
    t = _WS.sub(" ", t).strip()
    return t[:140]


def _humanize_age(days):
    if days <= 0:
        return "today"
    if days == 1:
        return "1d ago"
    return f"{days}d ago"


def build_dream_note_nudges(node_id, dream_notes, now=None, *,
                            freshness_days=30,
                            resolution_freshness_days=7,
                            max_per_node=3,
                            dedup=True):
    """Return a list of nudge dicts {id, type, note} for one node's dream_notes."""
    now = now or datetime.now(timezone.utc)
    parsed = [_parse_note(dn) for dn in (dream_notes or [])]
    parsed = [p for p in parsed if p["text"]]

    # Most recent resolution boundary (must be dated to act as a boundary).
    res_ts = None
    for p in parsed:
        if _is_resolution(p) and p["ts"] is not None and (res_ts is None or p["ts"] > res_ts):
            res_ts = p["ts"]

    surfaced = []
    for p in parsed:
        ts, is_res = p["ts"], _is_resolution(p)

        # (A) suppress anything at/older than the resolution boundary, except the
        # resolution note itself (handled below).
        if res_ts is not None and ts is not None and ts <= res_ts and not is_res:
            continue

        if is_res:
            if ts is None:
                continue
            age = (now - ts).days
            if age <= resolution_freshness_days:   # brief "this got resolved" surface, then ages off
                surfaced.append({**p, "is_res": True, "age": age})
            continue

        # (B) freshness window for normal/concern notes
        if ts is None:
            continue  # undated free-text notes don't recur as nudges
        age = (now - ts).days
        if age > freshness_days:
            continue
        surfaced.append({**p, "is_res": False, "age": age})

    # (B) collapse near-duplicates: keep newest, count repeats, track oldest age
    if dedup:
        groups, order = {}, []
        for p in surfaced:
            sig = _signature(p["text"])
            if sig not in groups:
                groups[sig] = []
                order.append(sig)
            groups[sig].append(p)
        deduped = []
        for sig in order:
            g = sorted(groups[sig], key=lambda x: x["ts"] or now)
            newest = dict(g[-1])
            newest["count"] = len(g)
            newest["oldest_age"] = (now - (g[0]["ts"] or now)).days
            deduped.append(newest)
        surfaced = deduped
    else:
        for p in surfaced:
            p["count"], p["oldest_age"] = 1, p["age"]

    surfaced.sort(key=lambda x: x["ts"] or now, reverse=True)
    surfaced = surfaced[:max_per_node]

    nudges = []
    for p in surfaced:
        if p["is_res"]:
            nudges.append({"id": node_id, "type": "resolution",
                           "note": f"✓ {p['text']}  (resolved {_humanize_age(p['age'])})"})
        else:
            if p.get("count", 1) > 1:
                ann = f"  (re-flagged {p['count']}×, oldest {_humanize_age(p['oldest_age'])})"
            elif p["age"] > 7:
                ann = f"  (open {_humanize_age(p['age'])})"
            else:
                ann = ""
            nudges.append({"id": node_id, "type": "dream_note", "note": p["text"] + ann})
    return nudges
