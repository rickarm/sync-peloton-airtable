"""Create Peloton-Rides rows for classes the table doesn't have yet (#42).

A sync imports workout rows, and the matcher links them to class rows that
already exist. Before this module nothing created a class row, so a ride from a
new class stayed unlinked with no zone data. This fills that gap with the same
rules the one-off backfill used (#23) and the PowerZoneType rules validated in
#40 (57 of 58 hand-labelled rows).

Pure functions here; the Airtable writes live in Peloton_Match.run(). Class
metadata comes from the sibling repo's `peloton-class-resolve.sh`, one class per
call so one deleted class can't sink the batch.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Any, Callable, Dict, Iterable, List, Optional

# Only workouts whose title looks like a structured power-zone class get a new
# class row. Peloton-Rides is a power-zone catalog, not a table of every class,
# and resolving every unlinked historic ride would cost one API call each.
DEFAULT_TITLE_PATTERN = r"\b(power zone|pro cyclist|ftp)\b"

# More new classes than this in one run means something unusual (a first run on
# an old account, a broken link step). Create none and say so.
DEFAULT_MAX_NEW_CLASSES = 25

DEFAULT_RESOLVE_HELPER = "~/Dev/peloton-workout-extract/peloton-class-resolve.sh"
RESOLVE_TIMEOUT_SECONDS = 60

NOTE = "Auto-created by the sync from the Peloton API (sync-peloton-airtable#42)."

# PowerZoneType rules (#40). First match wins.
TITLE_KEYWORDS = [
    ("endurance", "PZE"),
    ("max", "PZ Max"),
    ("threshold", "Threshold"),
    ("recovery", "Recovery"),
]
RECOVERY_Z1_SHARE = 0.90
PZ_MAX_Z5PLUS_SHARE = 0.10


def zone_seconds(record: Dict[str, Any]) -> List[int]:
    """Planned seconds in zones 1..7; the API keys zones as ints or strings."""
    zones = record.get("zones") or {}
    return [int(zones.get(n) or zones.get(str(n)) or 0) for n in range(1, 8)]


def classify_power_zone(title: Optional[str], record: Dict[str, Any]) -> Optional[str]:
    """PowerZoneType for a class, or None when it can't be known.

    None (blank in Airtable) means "unknown": two conflicting title keywords, or
    no zone plan on Peloton. Blank is recoverable; a wrong label is not.
    """
    hits = {label for word, label in TITLE_KEYWORDS
            if re.search(rf"\b{word}\b", title or "", re.IGNORECASE)}
    if len(hits) == 1:
        return hits.pop()
    if len(hits) > 1:
        return None
    # FTP tests and FTP warm-ups alike: a 10 min warm-up must not count as PZ Max.
    if record.get("is_ftp_test") or re.search(r"\bftp\b", title or "", re.IGNORECASE):
        return "Other"
    z = zone_seconds(record)
    total = sum(z)
    if not total:
        return None
    if z[0] / total >= RECOVERY_Z1_SHARE:
        return "Recovery"
    if sum(z[4:]) / total >= PZ_MAX_Z5PLUS_SHARE:
        return "PZ Max"
    if z[3] or z[4]:
        return "Threshold"
    return "PZE"


def build_ride_fields(record: Dict[str, Any], instructor_ids: Dict[str, str]) -> Dict[str, Any]:
    """Peloton-Rides fields for a resolved class (the #23 mapping).

    Zero zones are omitted, as on hand-made rows. The instructor is linked only
    when the Peloton_Instructor table already has that name; this never creates
    instructor rows.
    """
    fields: Dict[str, Any] = {
        "ClassTimestamp": record.get("class_timestamp"),
        "RideTitle": record.get("title"),
        "RideDuration_min": record.get("duration_min"),
        "ClassID": record["class_id"],
        "ClassURL": record.get("class_url"),
        "Notes": NOTE,
    }
    for n, secs in enumerate(zone_seconds(record), start=1):
        if secs:
            fields[f"TimeInZone{n}_min"] = secs
    instructor = (record.get("instructor") or "").strip().lower()
    if instructor in instructor_ids:
        fields["Instructor"] = [instructor_ids[instructor]]
    pz_type = classify_power_zone(record.get("title"), record)
    if pz_type:
        fields["PowerZoneType"] = pz_type
    return {k: v for k, v in fields.items() if v is not None}


def find_new_classes(
    workouts: Iterable[Dict[str, Any]],
    class_map: Dict[str, Optional[str]],
    class_index: Dict[str, List[str]],
    title_pattern: str = DEFAULT_TITLE_PATTERN,
) -> Dict[str, List[str]]:
    """{class_id: [workout record ids]} for unlinked workouts whose class is missing.

    Only cycling workouts with a Peloton workout id, no link and no lock, and a title
    matching `title_pattern` count. A class already claimed by any row (even
    ambiguously) is not new.
    """
    pattern = re.compile(title_pattern, re.IGNORECASE)
    found: Dict[str, List[str]] = {}
    for rec in workouts:
        f = rec.get("fields", {})
        if f.get("LinkedRide") or f.get("MatchLock"):
            continue
        if str(f.get("FitnessDiscipline") or "").lower() != "cycling":
            continue
        if not pattern.search(str(f.get("Title") or "")):
            continue
        class_id = class_map.get(str(f.get("Peloton_Workout_ID") or ""))
        if not class_id or class_id in class_index:
            continue
        found.setdefault(class_id, []).append(rec["id"])
    return found


def resolve_helper(explicit: Optional[str] = None) -> Optional[str]:
    for candidate in (explicit, os.getenv("PELOTON_CLASS_RESOLVE_CMD"), DEFAULT_RESOLVE_HELPER):
        if not candidate:
            continue
        path = os.path.expanduser(candidate)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
        if candidate == explicit:
            return None
    return None


def resolve_class(
    helper: str,
    class_id: str,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> Dict[str, Any]:
    """Class metadata for one id, or {"class_id", "error"} on any failure."""
    run = runner or subprocess.run
    try:
        proc = run([helper, "--class-id", class_id, "--format", "jsonl"],
                   capture_output=True, text=True, timeout=RESOLVE_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return {"class_id": class_id, "error": "resolve timed out"}
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()[-1:] or ["no output"]
        return {"class_id": class_id, "error": f"exit {proc.returncode}: {tail[0][:200]}"}
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if record.get("class_id") == class_id:
            return record
    return {"class_id": class_id, "error": "resolve returned no record"}
