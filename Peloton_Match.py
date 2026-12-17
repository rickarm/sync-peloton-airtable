#!/usr/bin/env python3
"""
Match Peloton workout-history records to their Peloton-Rides class metadata.

This is a standalone port of the in-app Airtable "Peloton -> Peloton-Rides
matcher v3" Scripting extension, so it can be run directly from the command
line (or by an agent) instead of from the Airtable UI.

What it does
------------
For every record in the Peloton (workout history) table, it scores every
Peloton-Rides (class metadata) record as a candidate and:

  - Always computes MatchScore (the best candidate's score), so partial matches
    are visible. The write is skipped when the stored score already matches and
    nothing else changes, so re-runs don't rewrite every row.
  - Auto-links (sets LinkedRide) + sets MatchLock when an unlinked, unlocked
    workout has a confident, unambiguous best match (score >= 80).
  - Locks (MatchLock) records that already have a LinkedRide so a future run
    never re-links them.
  - Never overwrites the LinkedRide of a locked record.

Linking a workout to its class lets the workout inherit the class's Power Zone
duration breakdown. Because the same class is taken repeatedly, matching is by
similarity (instructor, duration, title, time proximity, Power Zone type)
within a +/- 48h window rather than by a single key.

The match key is the class's *air time*, compared from the time-bearing text
fields (ClassTimestampString / ClassTimestamp, e.g. "2026-04-21 21:00 (-07)")
rather than the date-only formula fields — this preserves the time of day, so
two same-day look-alike classes are separated by when they aired, and it avoids
the timezone-induced +/-1 day drift the formula dates can show.

Scoring (mirrors the v3 extension)
----------------------------------
  instructor exact            +40
  duration exact / +-1 min    +25 / +12
  title similarity >=.95/.75/.5  +30 / +22 / +12
  time proximity <=1h/3h/12h  +15 / +10 / +5
  power-zone hint exact/family  +10 / +5
Auto-match threshold: 80, with an ambiguity guard (don't auto-link if the
second-best candidate is within 5 points of the best and best < 90).

How to run
----------
export AIRTABLE_TOKEN="pat_xxx"

  python Peloton_Match.py --dry-run        # compute + report, write nothing
  python Peloton_Match.py                   # score + auto-link + lock
  python Peloton_Match.py --unlinked-only   # skip locked records (faster)
  python Peloton_Match.py --recent 10       # only the 10 most-recent workouts

A token is required even for --dry-run because scores are computed from live
Airtable data (reads, not just writes).

Note on linked fields
---------------------
The Airtable REST API returns linked-record fields (InstructorName, Instructor,
Type) as arrays of *record IDs*, not {name} objects like the in-app
getCellValue. So instructors are compared by linked record ID (both tables link
the same Peloton_Instructor table), and Type names are resolved via a lookup
map for the Power Zone hint.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple


# ── Airtable config ───────────────────────────────────────────────────────────
# Base/table IDs come from peloton-sync.conf (overridable via
# ~/.peloton-sync.conf, env vars, or the CLI flags below).

import class_rows
import workout_id_lookup
from peloton_config import load_config

_CFG = load_config()
BASE_ID = _CFG.get("AIRTABLE_BASE_ID", "")
PELOTON_TABLE_ID = _CFG.get("PELOTON_TABLE_ID", "")       # Peloton (workout history)
RIDES_TABLE_ID = _CFG.get("PELOTON_RIDES_TABLE_ID", "")   # Peloton-Rides (class metadata)
TYPE_TABLE_ID = _CFG.get("PELOTON_TYPE_TABLE_ID", "")     # Peloton_type (for Power Zone hint)
WORKOUT_IDS_CMD = _CFG.get("PELOTON_WORKOUT_IDS_CMD", "")  # sibling extract repo helper
INSTRUCTOR_TABLE_ID = _CFG.get("PELOTON_INSTRUCTOR_TABLE_ID", "")  # Peloton_Instructor lookup
CLASS_RESOLVE_CMD = _CFG.get("PELOTON_CLASS_RESOLVE_CMD", "")      # sibling extract repo helper

# Thresholds
AUTO_MATCH_THRESHOLD = 80          # mirrors the extension
MAX_TIME_WINDOW_HOURS = 48         # widened from the extension's 24h

# Peloton (workout) field names
P_LINKED_RIDE = "LinkedRide"
P_MATCH_LOCK = "MatchLock"
P_MATCH_SCORE = "MatchScore"
P_WORKOUT_TS = "Workout_timestamp"          # when the workout was actually done
P_CLASS_TS_STRING = "ClassTimestampString"  # when the class aired (the match key)
P_CLASS_TS_DATE = "ClassTimestampDate"      # formula date of the class air time
P_TITLE = "Title"
P_INSTRUCTOR = "InstructorName"
P_LENGTH = "Length"
P_DISCIPLINE = "FitnessDiscipline"
P_TYPE = "Type"
P_WORKOUT_ID = "Peloton_Workout_ID"     # Peloton's own id; the deterministic class join

PELOTON_FIELDS = [
    P_LINKED_RIDE, P_MATCH_LOCK, P_MATCH_SCORE, P_WORKOUT_TS, P_CLASS_TS_STRING,
    P_CLASS_TS_DATE, P_TITLE, P_INSTRUCTOR, P_LENGTH, P_DISCIPLINE, P_TYPE,
    P_WORKOUT_ID,
]

# Peloton-Rides field names
R_CLASS_TIME_DATE = "ClassTimeDate"
R_CLASS_TIMESTAMP = "ClassTimestamp"
R_RIDE_TITLE = "RideTitle"
R_INSTRUCTOR = "Instructor"
R_DURATION = "RideDuration_min"
R_PZ_TYPE = "PowerZoneType"
R_CLASS_ID = "ClassID"

RIDES_FIELDS = [
    R_CLASS_TIME_DATE, R_CLASS_TIMESTAMP, R_RIDE_TITLE, R_INSTRUCTOR,
    R_DURATION, R_PZ_TYPE, R_CLASS_ID,
]

# Peloton_type primary field (links target)
TYPE_NAME_FIELD = "Name"


def eprint(*args: Any, **kwargs: Any) -> None:
    print(*args, file=sys.stderr, **kwargs)


# ── Scoring helpers (ported from the v3 extension) ─────────────────────────────

def parse_date_safe(value: Any) -> Optional[datetime]:
    """Parse a cell value into a naive datetime (wall-clock), or None.

    Mirrors the extension's parseDateSafe: strips any "(...)" suffix (e.g. the
    "(-07)" timezone marker on ClassTimestampString) and parses what remains.
    Timezone info is dropped so formula-date and text-date fields compare on the
    same wall-clock basis.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if not isinstance(value, str):
        return None

    cleaned = re.sub(r"\(.+?\)", "", value).strip()
    if not cleaned:
        return None

    # Try ISO first (handles "2026-04-17T07:00:00.000Z" and offsets).
    iso = cleaned.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(iso)
        return dt.replace(tzinfo=None)
    except ValueError:
        pass

    # Strip a trailing numeric offset (e.g. "+07:00" / "-0700") then try formats.
    no_tz = re.sub(r"[+-]\d{2}:?\d{2}$", "", cleaned).replace("T", " ").strip()
    for fmt in (
        "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
        "%Y-%m-%d", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%Y",
    ):
        try:
            return datetime.strptime(no_tz, fmt)
        except ValueError:
            continue
    return None


def normalize_text(text: Any) -> str:
    if not text:
        return ""
    s = str(text).lower()
    s = s.replace("&", " and ")
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def hour_delta(a: datetime, b: datetime) -> float:
    return abs((a - b).total_seconds()) / 3600.0


def token_set(text: Any) -> set:
    return {t for t in normalize_text(text).split(" ") if t}


def token_similarity(a: Any, b: Any) -> float:
    a_set = token_set(a)
    b_set = token_set(b)
    if not a_set or not b_set:
        return 0.0
    overlap = len(a_set & b_set)
    return overlap / max(len(a_set), len(b_set))


def contains_power_zone_hint(text: Any) -> str:
    t = normalize_text(text)
    if not t:
        return ""
    if "power zone endurance" in t:
        return "endurance"
    if "power zone max" in t:
        return "max"
    if "power zone" in t:
        return "power zone"
    return ""


def classify_unlinked(best_score: float, second_score: Optional[float]) -> str:
    """Decide what to do with an unlinked, unlocked workout's best candidate.

    Returns one of:
      "auto-match" — confident, unambiguous → link + lock
      "ambiguous"  — auto-link-worthy but a near-tie blocks it → score only
      "too-low"    — best isn't strong enough to link → score only

    Ambiguity only applies once the best is at/above the auto-match threshold:
    below it, a close second is just two weak candidates ("too-low"), not a
    meaningful tie. This keeps the "ambiguous" bucket to genuine high-confidence
    ties worth a human look, instead of low-score noise (which grows with a
    wider time window).
    """
    if best_score < AUTO_MATCH_THRESHOLD:
        return "too-low"
    ambiguous = (
        second_score is not None
        and best_score < AUTO_MATCH_THRESHOLD + 10
        and (best_score - second_score) <= 5
    )
    return "ambiguous" if ambiguous else "auto-match"


def score_value(v: Any) -> Optional[float]:
    """Normalize a MatchScore for comparison (Airtable may return int or float)."""
    try:
        return None if v is None else round(float(v), 6)
    except (TypeError, ValueError):
        return None


def linked_ride_value(ride_id: str) -> List[str]:
    """Build the LinkedRide write value for the Airtable REST API.

    The REST API expects a linked-record field as an array of record-ID
    *strings* (e.g. ["rec123"]). The in-app Scripting API uses [{"id": "rec123"}]
    instead — sending that object form here makes Airtable stringify it to
    "[object Object]" and return 422 INVALID_RECORD_ID.
    """
    return [ride_id]


# ── Cell accessors (REST semantics) ────────────────────────────────────────────

def linked_ids(fields: Dict[str, Any], key: str) -> List[str]:
    """Linked-record fields come back as arrays of record-ID strings."""
    val = fields.get(key)
    if isinstance(val, list):
        return [v for v in val if isinstance(v, str)]
    return []


def as_string(fields: Dict[str, Any], key: str) -> str:
    val = fields.get(key)
    if val is None:
        return ""
    if isinstance(val, list):
        return " ".join(str(v) for v in val)
    return str(val)


def as_number(fields: Dict[str, Any], key: str) -> Optional[float]:
    val = fields.get(key)
    if isinstance(val, (int, float)):
        return float(val)
    return None


# ── Matching ────────────────────────────────────────────────────────────────

class Ride:
    __slots__ = ("id", "date", "title", "duration", "instructor_ids", "pz_type", "class_id")

    def __init__(self, rec: Dict[str, Any]):
        f = rec.get("fields", {})
        self.id = rec["id"]
        # Prefer the time-bearing ClassTimestamp (wall-clock with HH:MM); fall
        # back to the date-only ClassTimeDate formula only if it's missing.
        self.date = parse_date_safe(f.get(R_CLASS_TIMESTAMP)) or parse_date_safe(f.get(R_CLASS_TIME_DATE))
        self.title = as_string(f, R_RIDE_TITLE)
        self.duration = as_number(f, R_DURATION)
        self.instructor_ids = set(linked_ids(f, R_INSTRUCTOR))
        self.pz_type = as_string(f, R_PZ_TYPE)
        self.class_id = as_string(f, R_CLASS_ID)


def build_class_index(rides: List["Ride"]) -> Dict[str, List[str]]:
    """Map a Peloton class ID to the Peloton-Rides rows that claim it.

    A list rather than a single id on purpose: the table currently holds
    several rows per class, minted when the scraper wrote the same class under
    two different `ClassTimestamp` values (its offset label is unreliable, so
    the same air time could land as both `(-08)` and `(-05)`). Picking one of
    those arbitrarily would silently attach a workout to whichever duplicate
    sorted first, so an ambiguous class ID falls through to scoring instead.
    """
    index: Dict[str, List[str]] = {}
    for ride in rides:
        if ride.class_id:
            index.setdefault(ride.class_id, []).append(ride.id)
    return index


def deterministic_ride_id(
    workout_id: Optional[str],
    class_map: Dict[str, Optional[str]],
    class_index: Dict[str, List[str]],
) -> Tuple[Optional[str], str]:
    """Resolve a workout to its class row by ID, never by similarity.

    Returns `(ride_id, reason)`. `ride_id` is None whenever the answer is not
    unambiguous, and `reason` says which of the several distinct "no" cases
    applies so the caller can count them separately.
    """
    if not workout_id:
        return None, "no workout id"
    if workout_id not in class_map:
        return None, "workout id not in export"
    class_id = class_map[workout_id]
    if not class_id:
        return None, "workout took no class"
    candidates = class_index.get(class_id) or []
    if not candidates:
        return None, "class not in Peloton-Rides"
    if len(candidates) > 1:
        return None, f"class id claimed by {len(candidates)} rows"
    return candidates[0], "class id"


def score_match(wf: Dict[str, Any], wdate: datetime, type_map: Dict[str, str],
                ride: Ride) -> Dict[str, Any]:
    score = 0
    reasons: List[str] = []

    if ride.date is None:
        return {"score": -999, "reasons": ["missing ride date"]}

    delta = hour_delta(wdate, ride.date)
    if delta > MAX_TIME_WINDOW_HOURS:
        return {"score": -999, "reasons": ["outside time window"]}

    workout_title = as_string(wf, P_TITLE)
    workout_length = as_number(wf, P_LENGTH)
    workout_instr = set(linked_ids(wf, P_INSTRUCTOR))
    workout_discipline = as_string(wf, P_DISCIPLINE)
    workout_type_names = " ".join(
        type_map.get(tid, "") for tid in linked_ids(wf, P_TYPE)
    )

    # Instructor: both tables link the same Peloton_Instructor table, so compare
    # by record ID (more robust than the extension's name normalization).
    if workout_instr and ride.instructor_ids and (workout_instr & ride.instructor_ids):
        score += 40
        reasons.append("instructor exact +40")

    if workout_length is not None and ride.duration is not None:
        if workout_length == ride.duration:
            score += 25
            reasons.append("duration exact +25")
        elif abs(workout_length - ride.duration) <= 1:
            score += 12
            reasons.append("duration near +12")

    sim = token_similarity(workout_title, ride.title)
    if sim >= 0.95:
        score += 30
        reasons.append("title ~exact +30")
    elif sim >= 0.75:
        score += 22
        reasons.append("title strong +22")
    elif sim >= 0.5:
        score += 12
        reasons.append("title partial +12")

    if delta <= 1:
        score += 15
        reasons.append("time <=1h +15")
    elif delta <= 3:
        score += 10
        reasons.append("time <=3h +10")
    elif delta <= 12:
        score += 5
        reasons.append("time <=12h +5")

    workout_hint = (
        contains_power_zone_hint(workout_title)
        or contains_power_zone_hint(workout_discipline)
        or contains_power_zone_hint(workout_type_names)
    )
    ride_hint = contains_power_zone_hint(ride.title) or normalize_text(ride.pz_type)

    if workout_hint and ride_hint:
        if workout_hint == ride_hint:
            score += 10
            reasons.append("pz type exact +10")
        elif workout_hint == "power zone" and "power zone" in ride_hint:
            score += 5
            reasons.append("pz family +5")

    return {"score": score, "reasons": reasons, "delta": delta}


def find_best_candidates(wf: Dict[str, Any], wdate: datetime,
                         type_map: Dict[str, str], rides: List[Ride]
                         ) -> Tuple[Optional[Dict], Optional[Dict]]:
    best: Optional[Dict] = None
    second: Optional[Dict] = None

    for ride in rides:
        result = score_match(wf, wdate, type_map, ride)
        if result["score"] < 0:
            continue
        candidate = {
            "ride_id": ride.id,
            "ride_title": ride.title,
            "class_id": ride.class_id,
            "score": result["score"],
            "reasons": result["reasons"],
            "delta": result.get("delta"),
        }
        if best is None or candidate["score"] > best["score"]:
            second = best
            best = candidate
        elif second is None or candidate["score"] > second["score"]:
            second = candidate

    return best, second


# ── Airtable API ──────────────────────────────────────────────────────────────

def airtable_request(session: Any, method: str, url: str, *,
                     json_payload: Optional[Dict] = None,
                     params: Optional[Dict] = None,
                     max_retries: int = 5) -> Any:
    backoff = 1.0
    resp = None
    for _ in range(max_retries):
        resp = session.request(method, url, json=json_payload, params=params, timeout=60)
        if resp.status_code < 400:
            return resp
        if resp.status_code in (429, 500, 502, 503, 504):
            retry_after = resp.headers.get("Retry-After")
            wait = float(retry_after) if retry_after else backoff
            eprint(f"  Transient error {resp.status_code}; retrying in {wait:.1f}s")
            time.sleep(wait)
            backoff = min(backoff * 2, 16)
            continue
        return resp
    return resp


def fetch_records(session: Any, base_id: str, table_id: str,
                  fields: List[str]) -> List[Dict[str, Any]]:
    """Fetch all records for the given field names (paginated, 100/page)."""
    url = f"https://api.airtable.com/v0/{base_id}/{table_id}"
    records: List[Dict[str, Any]] = []
    offset = None
    while True:
        params: Dict[str, Any] = {"fields[]": fields, "pageSize": 100}
        if offset:
            params["offset"] = offset
        resp = airtable_request(session, "GET", url, params=params)
        if resp.status_code >= 400:
            eprint(f"  Error fetching {table_id}: {resp.status_code} {resp.text[:500]}")
            break
        data = resp.json()
        records.extend(data.get("records", []))
        offset = data.get("offset")
        if not offset:
            break
    return records


def fetch_type_map(session: Any, base_id: str, type_table_id: str) -> Dict[str, str]:
    """Return {record_id: type_name} for the Peloton_type table."""
    recs = fetch_records(session, base_id, type_table_id, [TYPE_NAME_FIELD])
    return {r["id"]: r.get("fields", {}).get(TYPE_NAME_FIELD, "") for r in recs}


def chunked(items: list, size: int) -> Iterable[list]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


# ── Main ──────────────────────────────────────────────────────────────────────

def load_class_map(enabled: bool, helper_cmd: Optional[str]) -> Dict[str, Optional[str]]:
    """Best-effort {workout_id: class_id} from the sibling extract repo.

    Best-effort for the same reason the import's ID lookup is: the matcher must
    still run when the helper is missing or the Peloton session has expired. A
    failure here costs the deterministic path and falls back to scoring, which
    is exactly the behaviour that existed before.
    """
    if not enabled:
        return {}
    helper = workout_id_lookup.resolve_helper(helper_cmd)
    if not helper:
        eprint("No workout-ID helper found; linking by score only.")
        return {}
    try:
        class_map = workout_id_lookup.fetch_class_map(helper)
    except workout_id_lookup.WorkoutIdLookupError as exc:
        eprint(f"Warning: class lookup failed ({exc}); linking by score only.")
        return {}
    eprint(f"Loaded class IDs for {len(class_map)} workouts from the Peloton API.")
    return class_map


def create_missing_classes(
    session: Any, base_id: str, rides_table_id: str,
    workout_recs: List[Dict[str, Any]], class_map: Dict[str, Optional[str]],
    class_index: Dict[str, List[str]], rides: List["Ride"], ride_titles: Dict[str, str],
    *, dry_run: bool, enabled: bool, instructor_table_id: Optional[str],
    helper_cmd: Optional[str], max_new: int,
) -> Dict[str, Any]:
    """Add Peloton-Rides rows for classes behind unlinked workouts (#42).

    Create-only: a class already claimed by any row is skipped, and no existing
    row is touched. New rows are added to `rides` and `class_index` in place, so
    the deterministic class-ID path below links their workouts in this same run.
    On a dry run they are added in memory only, under `new:<class_id>` ids.
    """
    counts: Dict[str, Any] = {
        "classes_new": 0, "classes_created": 0, "classes_resolve_failed": 0,
        "classes_over_cap": False, "classes_created_list": [],
    }
    if not enabled:
        return counts
    new = class_rows.find_new_classes(workout_recs, class_map, class_index)
    counts["classes_new"] = len(new)
    if not new:
        return counts
    if len(new) > max_new:
        counts["classes_over_cap"] = True
        eprint(f"Warning: {len(new)} new classes is more than --max-new-classes "
               f"{max_new}; creating none. Run a reviewed backfill instead.")
        return counts
    helper = class_rows.resolve_helper(helper_cmd)
    if not helper:
        eprint("No class-resolve helper found; not creating class rows.")
        counts["classes_resolve_failed"] = len(new)
        return counts

    instructor_ids: Dict[str, str] = {}
    if instructor_table_id:
        for rec in fetch_records(session, base_id, instructor_table_id, ["Name"]):
            name = str(rec.get("fields", {}).get("Name") or "").strip().lower()
            if name:
                instructor_ids.setdefault(name, rec["id"])

    to_create = []
    for class_id in new:
        record = class_rows.resolve_class(helper, class_id)
        if record.get("error"):
            counts["classes_resolve_failed"] += 1
            eprint(f"  [class not created] {class_id}: {record['error']}")
            continue
        to_create.append(class_rows.build_ride_fields(record, instructor_ids))

    url = f"https://api.airtable.com/v0/{base_id}/{rides_table_id}"
    for batch in chunked(to_create, 10):
        if dry_run:
            created = [{"id": f"new:{f['ClassID']}", "fields": f} for f in batch]
        else:
            resp = airtable_request(session, "POST", url,
                                    json_payload={"records": [{"fields": f} for f in batch]})
            if resp.status_code >= 400:
                eprint(f"  Class create error: {resp.status_code} {resp.text[:500]}")
                continue
            created = resp.json().get("records", [])
        for rec in created:
            ride = Ride(rec)
            rides.append(ride)
            class_index.setdefault(ride.class_id, []).append(ride.id)
            ride_titles[ride.id] = ride.title
            counts["classes_created"] += 1
            f = rec.get("fields", {})
            counts["classes_created_list"].append({
                "class_timestamp": f.get("ClassTimestamp"), "title": f.get("RideTitle"),
                "power_zone_type": f.get("PowerZoneType"), "class_id": f.get("ClassID")})
            eprint(f"  [{'would create' if dry_run else 'created'} class] "
                   f"{f.get('ClassTimestamp')} | {f.get('RideTitle')} | {f.get('PowerZoneType') or 'type blank'}")
    return counts


def run(token: str, base_id: str, peloton_table_id: str, rides_table_id: str,
        type_table_id: str, dry_run: bool, unlinked_only: bool,
        recent: Optional[int], class_ids: bool = True,
        workout_ids_cmd: Optional[str] = None,
        create_classes: bool = True,
        instructor_table_id: Optional[str] = None,
        class_resolve_cmd: Optional[str] = None,
        max_new_classes: int = class_rows.DEFAULT_MAX_NEW_CLASSES) -> Dict[str, Any]:
    import requests
    session = requests.Session()
    session.headers.update({
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    })

    eprint("Fetching Peloton-Rides, Peloton workouts, and type lookup...")
    type_map = fetch_type_map(session, base_id, type_table_id)
    ride_recs = fetch_records(session, base_id, rides_table_id, RIDES_FIELDS)
    workout_recs = fetch_records(session, base_id, peloton_table_id, PELOTON_FIELDS)
    rides = [Ride(r) for r in ride_recs]
    eprint(f"Loaded {len(workout_recs)} workouts, {len(rides)} rides, "
           f"{len(type_map)} types.")

    class_map = load_class_map(class_ids, workout_ids_cmd)
    class_index = build_class_index(rides)
    ride_titles = {r.id: r.title for r in rides}
    contested = {cid: rows for cid, rows in class_index.items() if len(rows) > 1}
    if contested:
        eprint(f"Note: {len(contested)} class IDs are claimed by more than one "
               f"Peloton-Rides row; those fall back to scoring.")

    class_counts = create_missing_classes(
        session, base_id, rides_table_id, workout_recs, class_map, class_index,
        rides, ride_titles, dry_run=dry_run, enabled=create_classes and bool(class_map),
        instructor_table_id=instructor_table_id, helper_cmd=class_resolve_cmd,
        max_new=max_new_classes)

    # Two distinct dates per workout:
    #  - match_date: when the CLASS aired — the join key against Peloton-Rides.
    #  - taken_date: when YOU did the workout — what "recent" means for review.
    def match_date(rec: Dict[str, Any]) -> Optional[datetime]:
        f = rec.get("fields", {})
        # Prefer the time-bearing ClassTimestampString; fall back to the
        # date-only ClassTimestampDate formula only if it's missing.
        return parse_date_safe(f.get(P_CLASS_TS_STRING)) or parse_date_safe(f.get(P_CLASS_TS_DATE))

    def taken_date(rec: Dict[str, Any]) -> Optional[datetime]:
        return parse_date_safe(rec.get("fields", {}).get(P_WORKOUT_TS))

    # Process newest-*taken* first, so the log and JSON rows match the user's
    # sense of "recent rides" (recently imported). Undated workouts sort last.
    workout_recs.sort(key=lambda r: taken_date(r) or datetime.min, reverse=True)

    if recent is not None:
        workout_recs = [r for r in workout_recs if taken_date(r) is not None][:recent]
        eprint(f"--recent {recent}: limited to {len(workout_recs)} most-recently-taken workouts.")

    updates: List[Dict[str, Any]] = []
    rows: List[Dict[str, Any]] = []  # per-workout table for the JSON output
    counts = {
        "workouts_processed": 0,
        "auto_matched": 0,
        "locked": 0,
        "scored_only": 0,
        "ambiguous": 0,
        "no_candidate": 0,
        "missing_date": 0,
        "skipped_locked": 0,
        "unchanged": 0,
        "linked_by_class_id": 0,
        "class_id_ambiguous": 0,
    }

    # MatchLock and LinkedRide are only added to an update when they change
    # state, so an update is a no-op exactly when it carries only a MatchScore
    # equal to the one already stored. Skipping those keeps re-runs from
    # rewriting every row.
    def is_noop(current_fields: Dict[str, Any], new_fields: Dict[str, Any]) -> bool:
        return (set(new_fields) == {P_MATCH_SCORE}
                and score_value(current_fields.get(P_MATCH_SCORE))
                == score_value(new_fields[P_MATCH_SCORE]))

    for rec in workout_recs:
        f = rec.get("fields", {})
        rec_id = rec["id"]
        title = as_string(f, P_TITLE) or rec_id
        # taken = when YOU did the ride (disambiguates repeated titles, drives the
        # sort). class_when = when the class aired (the actual match key).
        taken = as_string(f, P_WORKOUT_TS) or "no workout date"
        class_when = as_string(f, P_CLASS_TS_STRING) or as_string(f, P_CLASS_TS_DATE) or "no class date"
        has_link = bool(linked_ids(f, P_LINKED_RIDE))
        locked = bool(f.get(P_MATCH_LOCK))

        if unlinked_only and locked:
            counts["skipped_locked"] += 1
            continue

        counts["workouts_processed"] += 1

        wdate = match_date(rec)
        if wdate is None:
            counts["missing_date"] += 1
            rows.append({"taken": taken, "class_date": class_when, "title": title,
                         "action": "missing class date", "score": None, "ride": ""})
            eprint(f"  [missing class date] taken {taken} | {title}")
            continue

        best, second = find_best_candidates(f, wdate, type_map, rides)

        if best is None:
            fields: Dict[str, Any] = {P_MATCH_SCORE: None}
            if has_link and not locked:
                fields[P_MATCH_LOCK] = True
                counts["locked"] += 1
            counts["no_candidate"] += 1
            if is_noop(f, fields):
                counts["unchanged"] += 1
            else:
                updates.append({"id": rec_id, "fields": fields})
            rows.append({"taken": taken, "class_date": class_when, "title": title,
                         "action": "no candidate", "score": None, "ride": ""})
            eprint(f"  [no candidate] taken {taken} | {title} (class {class_when})")
            continue

        fields = {P_MATCH_SCORE: best["score"]}
        action = "scored only"

        if has_link:
            if not locked:
                fields[P_MATCH_LOCK] = True
                counts["locked"] += 1
                action = "linked, scored, locked"
            else:
                action = "linked, rescored"
            counts["scored_only"] += 1
        elif locked:
            action = "locked, scored only"
            counts["scored_only"] += 1
        else:
            # `ride.id` is what Peloton itself recorded, so when it resolves to
            # exactly one row it beats any score — including a confident-looking
            # one. A 105 has already attached a workout to the wrong class here,
            # two same-titled endurance rides that aired a day apart.
            certain_ride_id, why = deterministic_ride_id(
                as_string(f, P_WORKOUT_ID) or None, class_map, class_index
            )
            if certain_ride_id:
                fields[P_LINKED_RIDE] = linked_ride_value(certain_ride_id)
                fields[P_MATCH_LOCK] = True
                counts["linked_by_class_id"] += 1
                action = "linked by class id, locked"
                best = dict(best, ride_id=certain_ride_id,
                            ride_title=ride_titles.get(certain_ride_id, ""))
            else:
                if why.endswith("rows"):
                    counts["class_id_ambiguous"] += 1
                decision = classify_unlinked(best["score"], second["score"] if second else None)
                if decision == "auto-match":
                    fields[P_LINKED_RIDE] = linked_ride_value(best["ride_id"])
                    fields[P_MATCH_LOCK] = True
                    counts["auto_matched"] += 1
                    action = "auto-matched, locked"
                elif decision == "ambiguous":
                    action = "ambiguous, scored only"
                    counts["ambiguous"] += 1
                else:
                    action = "score too low"
                    counts["scored_only"] += 1

        if is_noop(f, fields):
            counts["unchanged"] += 1
        else:
            updates.append({"id": rec_id, "fields": fields})
        rows.append({"taken": taken, "class_date": class_when, "title": title,
                     "action": action, "score": best["score"], "ride": best["ride_title"]})
        eprint(f"  [{action}] taken {taken} | {title} -> {best['ride_title']} "
               f"(class {class_when}; score {best['score']}; {'; '.join(best['reasons'])})")

    # Write
    api_errors = 0
    batches_sent = 0
    if dry_run:
        eprint(f"\nDRY RUN: would update {len(updates)} record(s); writing nothing.")
    else:
        import requests as _requests  # noqa: F401 (session already created)
        url = f"https://api.airtable.com/v0/{base_id}/{peloton_table_id}"
        for batch in chunked(updates, 10):
            resp = airtable_request(session, "PATCH", url,
                                    json_payload={"records": batch})
            if resp.status_code >= 400:
                api_errors += 1
                eprint(f"  Update error: {resp.status_code} {resp.text[:500]}")
            else:
                batches_sent += 1

    summary = {
        **counts,
        **class_counts,
        "updates_prepared": len(updates),
        "batches_sent": batches_sent,
        "api_errors": api_errors,
        "dry_run": dry_run,
        # per-workout table, newest-taken first: taken (workout date), class_date
        # (class air time = match key), title, action, score, ride
        "rows": rows,
    }
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Match Peloton workouts to Peloton-Rides class metadata.")
    parser.add_argument("--base-id", default=BASE_ID)
    parser.add_argument("--peloton-table-id", default=PELOTON_TABLE_ID)
    parser.add_argument("--rides-table-id", default=RIDES_TABLE_ID)
    parser.add_argument("--type-table-id", default=TYPE_TABLE_ID)
    parser.add_argument("--token", default=os.getenv("AIRTABLE_TOKEN"),
                        help="Airtable PAT; defaults to AIRTABLE_TOKEN env var. Avoid: a token on the command line is visible in ps")
    parser.add_argument("--dry-run", action="store_true",
                        help="Compute and report matches without writing")
    parser.add_argument("--unlinked-only", action="store_true",
                        help="Skip records that are already locked (faster)")
    parser.add_argument("--recent", type=int, default=None,
                        help="Only process the N most-recent workouts")
    parser.add_argument("--no-class-ids", action="store_true",
                        help="Skip the Peloton API class lookup and link by score only "
                             "(offline runs, or when the extract repo is unavailable)")
    parser.add_argument("--workout-ids-cmd", default=WORKOUT_IDS_CMD or None,
                        help="Path to the sibling repo's peloton-workout-ids.sh")
    parser.add_argument("--no-create-classes", action="store_true",
                        help="Don't create Peloton-Rides rows for new classes (#42)")
    parser.add_argument("--max-new-classes", type=int, default=class_rows.DEFAULT_MAX_NEW_CLASSES,
                        help="Create no class rows at all if more than this many are new")
    parser.add_argument("--instructor-table-id", default=INSTRUCTOR_TABLE_ID)
    parser.add_argument("--class-resolve-cmd", default=CLASS_RESOLVE_CMD or None,
                        help="Path to the sibling repo's peloton-class-resolve.sh")
    args = parser.parse_args()

    if not args.token:
        eprint("Missing Airtable token. Set AIRTABLE_TOKEN or pass --token "
               "(required even for --dry-run, since scores are read from Airtable).")
        return 2

    missing = [name for name, val in (
        ("--base-id", args.base_id),
        ("--peloton-table-id", args.peloton_table_id),
        ("--rides-table-id", args.rides_table_id),
        ("--type-table-id", args.type_table_id),
    ) if not val]
    if missing:
        eprint(f"Missing {', '.join(missing)} — set them in peloton-sync.conf "
               "(or ~/.peloton-sync.conf) or pass the flags explicitly.")
        return 2

    summary = run(
        token=args.token,
        base_id=args.base_id,
        peloton_table_id=args.peloton_table_id,
        rides_table_id=args.rides_table_id,
        type_table_id=args.type_table_id,
        dry_run=args.dry_run,
        unlinked_only=args.unlinked_only,
        recent=args.recent,
        class_ids=not args.no_class_ids,
        workout_ids_cmd=args.workout_ids_cmd,
        create_classes=not args.no_create_classes,
        instructor_table_id=args.instructor_table_id,
        class_resolve_cmd=args.class_resolve_cmd,
        max_new_classes=args.max_new_classes,
    )

    print(json.dumps(summary, indent=2))
    return 0 if summary["api_errors"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
