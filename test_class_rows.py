"""Tests for creating Peloton-Rides rows for new classes (#42)."""

import subprocess

import class_rows as C
import Peloton_Match as M


def rec(zones, **kw):
    out = {"class_id": "c" * 32, "zones": zones}
    out.update(kw)
    return out


# --- PowerZoneType rules (#40) ----------------------------------------------

def test_title_keyword_wins():
    assert C.classify_power_zone("45 min Power Zone Endurance Ride", rec({"5": 900})) == "PZE"
    assert C.classify_power_zone("30 min Power Zone Max Ride", rec({})) == "PZ Max"
    assert C.classify_power_zone("45 min Pro Cyclist: Threshold Training", rec({})) == "Threshold"
    assert C.classify_power_zone("45 min Power Zone Recovery Ride", rec({"2": 2000})) == "Recovery"


def test_keyword_is_whole_word():
    # "Maximum" is not "Max"
    assert C.classify_power_zone("30 min Maximum Fun Ride", rec({"2": 1800})) == "PZE"


def test_two_keywords_are_left_blank():
    assert C.classify_power_zone("Endurance Max Mashup", rec({"2": 1800})) is None


def test_ftp_test_is_other():
    assert C.classify_power_zone("20 min FTP Test Ride", rec({}, is_ftp_test=True)) == "Other"


def test_ftp_warm_up_is_other_whatever_its_zones():
    assert C.classify_power_zone("10 min FTP Warm Up Ride", rec({"1": 300, "5": 120})) == "Other"


def test_zone_rules():
    title = "45 min Power Zone Ride"
    assert C.classify_power_zone(title, rec({"1": 2610})) == "Recovery"
    # 3 min of Z5 in a 30 min class (11%) is PZ Max
    assert C.classify_power_zone(title, rec({"1": 360, "2": 240, "3": 660, "4": 240, "5": 180})) == "PZ Max"
    # 4 min of Z5 in a 60 min mostly-Z3/Z4 class (7%) is Threshold
    assert C.classify_power_zone(title, rec({"1": 600, "3": 1500, "4": 1020, "5": 240})) == "Threshold"
    assert C.classify_power_zone(title, rec({1: 420, 2: 780, 3: 2220})) == "PZE"


def test_no_zone_plan_is_blank():
    assert C.classify_power_zone("45 min Power Zone Ride", rec({})) is None


# --- field mapping ------------------------------------------------------------

def test_build_ride_fields():
    r = rec({"1": 540, "2": 570, "5": 510}, title="30 min Power Zone Rock Ride",
            class_timestamp="2025-02-14 10:40 (-08)", duration_min=30,
            class_url="https://example/x", instructor="Denis Morton")
    f = C.build_ride_fields(r, {"denis morton": "recDenis"})
    assert f["ClassTimestamp"] == "2025-02-14 10:40 (-08)"
    assert f["RideTitle"] == "30 min Power Zone Rock Ride"
    assert f["RideDuration_min"] == 30
    assert f["ClassID"] == "c" * 32
    assert f["Instructor"] == ["recDenis"]
    assert f["TimeInZone1_min"] == 540 and f["TimeInZone5_min"] == 510
    assert "TimeInZone3_min" not in f  # zero zones omitted
    assert f["PowerZoneType"] == "PZ Max"
    assert "#42" in f["Notes"]


def test_unknown_instructor_and_type_are_left_out():
    f = C.build_ride_fields(rec({}, title="45 min Power Zone Ride", instructor="New Person"), {})
    assert "Instructor" not in f
    assert "PowerZoneType" not in f


# --- which classes are new ---------------------------------------------------

def workout(rid, wid, title="45 min Power Zone Ride", discipline="Cycling", **extra):
    fields = {"Peloton_Workout_ID": wid, "Title": title, "FitnessDiscipline": discipline}
    fields.update(extra)
    return {"id": rid, "fields": fields}


def test_find_new_classes():
    workouts = [
        workout("w1", "a"),                                   # new class n1
        workout("w2", "b"),                                   # same new class n1
        workout("w3", "c"),                                   # class already in table
        workout("w4", "d", LinkedRide=["recX"]),              # already linked
        workout("w5", "e", MatchLock=True),                   # locked
        workout("w6", "f", title="30 min Pop Ride"),          # not a power-zone title
        workout("w7", "g", discipline="Strength"),            # not cycling
        workout("w8", "h"),                                   # freestyle, no class
        workout("w9", "z"),                                   # id not in export
        workout("w10", "i", title="45 min Pro Cyclist: Speed Training"),
    ]
    class_map = {"a": "n1", "b": "n1", "c": "old", "d": "n2", "e": "n3", "f": "n4",
                 "g": "n5", "h": None, "i": "n6"}
    found = C.find_new_classes(workouts, class_map, {"old": ["recOld"]})
    assert found == {"n1": ["w1", "w2"], "n6": ["w10"]}


# --- resolve helper -------------------------------------------------------------

def fake_run(stdout="", returncode=0, stderr=""):
    def run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr=stderr)
    return run


def test_resolve_class_ok():
    out = C.resolve_class("h", "c1", runner=fake_run('{"class_id": "c1", "title": "T"}\n'))
    assert out == {"class_id": "c1", "title": "T"}


def test_resolve_class_failure_is_recorded_not_raised():
    out = C.resolve_class("h", "c1", runner=fake_run(returncode=1, stderr="x\nERROR: 404 Ride not found"))
    assert "404" in out["error"]


def test_resolve_class_timeout():
    def run(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)
    assert C.resolve_class("h", "c1", runner=run)["error"] == "resolve timed out"


# --- matcher integration (dry run) ------------------------------------------------

def test_dry_run_adds_rows_in_memory_so_links_resolve(monkeypatch):
    monkeypatch.setattr(C, "resolve_helper", lambda explicit=None: "helper")
    monkeypatch.setattr(C, "resolve_class", lambda helper, cid: rec(
        {"2": 1800}, class_id=cid, title="30 min Power Zone Endurance Ride",
        class_timestamp="2026-12-01 06:00 (-08)", duration_min=30))
    rides, index, titles = [], {}, {}
    counts = M.create_missing_classes(
        None, "app", "tbl", [workout("w1", "a")], {"a": "n1"}, index, rides, titles,
        dry_run=True, enabled=True, instructor_table_id=None, helper_cmd=None, max_new=25)
    assert counts["classes_new"] == 1 and counts["classes_created"] == 1
    assert index == {"n1": ["new:n1"]}
    assert M.deterministic_ride_id("a", {"a": "n1"}, index)[0] == "new:n1"


def test_over_cap_creates_nothing(monkeypatch):
    called = []
    monkeypatch.setattr(C, "resolve_class", lambda *a: called.append(a))
    workouts = [workout(f"w{i}", f"x{i}") for i in range(3)]
    class_map = {f"x{i}": f"n{i}" for i in range(3)}
    index = {}
    counts = M.create_missing_classes(
        None, "app", "tbl", workouts, class_map, index, [], {},
        dry_run=False, enabled=True, instructor_table_id=None, helper_cmd=None, max_new=2)
    assert counts["classes_over_cap"] is True
    assert counts["classes_created"] == 0 and index == {} and called == []


def test_disabled_does_nothing():
    counts = M.create_missing_classes(
        None, "app", "tbl", [workout("w1", "a")], {"a": "n1"}, {}, [], {},
        dry_run=False, enabled=False, instructor_table_id=None, helper_cmd=None, max_new=25)
    assert counts["classes_new"] == 0
