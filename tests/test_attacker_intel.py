"""Test Attacker Intelligence: classificazione ondate, profili e
declassamento minacce nel DefenseManager (spec report difensivi)."""

import time

import pytest

from travian_agent.attacker_intel import (
    AttackerIntelStore,
    AttackerProfile,
    STYLE_CHIEFING,
    STYLE_FAKE,
    STYLE_RAID,
    STYLE_SCOUT,
    STYLE_SIEGE,
    STYLE_UNKNOWN,
    THREAT_HIGH,
    THREAT_LOW,
    THREAT_MEDIUM,
    classify_attack,
    compute_threat_level,
    profile_key,
)
from travian_agent.defense import DefenseManager
from travian_agent.models import IncomingAttack


@pytest.fixture
def intel(tmp_path):
    return AttackerIntelStore("TEST", state_path=tmp_path / "intel.json")


@pytest.fixture
def defense(tmp_path):
    return DefenseManager("TEST", state_path=tmp_path / "def.json")


def _report(rid, style_troops, attacker="Nemico", x=10, y=20, ts=1700000000.0):
    return {
        "report_id": rid,
        "ts": ts,
        "attacker": attacker,
        "attacker_x": x,
        "attacker_y": y,
        "target_name": "Vibo Valentia",
        "attacker_troops": style_troops,
        "attacker_losses_total": 0,
        "defender_losses_total": 0,
        "loot": {},
    }


# ---------------------------------------------------------------------------
# classify_attack: stile singola ondata dalla composizione uN
# ---------------------------------------------------------------------------


def test_classify_scout_only():
    # u4 = Equites Legati (esploratore romano)
    assert classify_attack({"u4": 2}) == STYLE_SCOUT


def test_classify_fake_small_wave():
    assert classify_attack({"u1": 1, "u3": 2}) == STYLE_FAKE


def test_classify_raid():
    assert classify_attack({"u3": 40, "u5": 10}) == STYLE_RAID


def test_classify_siege_beats_raid():
    # u8 = catapulta romana
    assert classify_attack({"u3": 100, "u8": 5}) == STYLE_SIEGE


def test_classify_chiefing_beats_siege():
    # u9 = senatore romano
    assert classify_attack({"u3": 100, "u8": 5, "u9": 1}) == STYLE_CHIEFING


def test_classify_teuton_siege_and_chief():
    assert classify_attack({"u18": 3, "u11": 50}) == STYLE_SIEGE
    assert classify_attack({"u19": 1, "u11": 50}) == STYLE_CHIEFING


def test_classify_unknown_no_troops():
    assert classify_attack({}) == STYLE_UNKNOWN
    assert classify_attack(None) == STYLE_UNKNOWN


# ---------------------------------------------------------------------------
# AttackerIntelStore: ingest report, dedup, persistenza
# ---------------------------------------------------------------------------


def test_process_reports_creates_profile(intel):
    added = intel.process_defense_reports(
        [_report("r1", {"u3": 40, "u5": 10})]
    )
    assert added == 1
    p = intel.profile_for("Nemico", 10, 20)
    assert p is not None
    assert p.style == STYLE_RAID
    assert len(p.attacks) == 1


def test_process_reports_dedup_by_id(intel):
    rep = _report("r1", {"u3": 40})
    assert intel.process_defense_reports([rep]) == 1
    assert intel.process_defense_reports([rep]) == 0
    p = intel.profile_for("Nemico", 10, 20)
    assert len(p.attacks) == 1


def test_hourly_histogram_recorded(intel):
    intel.process_defense_reports(
        [_report("r1", {"u3": 40}, ts=1700000000.0)]
    )
    p = intel.profile_for("Nemico", 10, 20)
    hour = time.strftime("%H", time.localtime(1700000000.0))
    assert p.hourly.get(hour) == 1


def test_threat_low_after_three_fakes(intel):
    reps = [
        _report(f"r{i}", {"u1": 2}, ts=1700000000.0 + i * 3600)
        for i in range(3)
    ]
    intel.process_defense_reports(reps)
    p = intel.profile_for("Nemico", 10, 20)
    assert p.threat_level == THREAT_LOW


def test_threat_high_after_siege(intel):
    intel.process_defense_reports(
        [_report("r1", {"u3": 200, "u8": 10})]
    )
    p = intel.profile_for("Nemico", 10, 20)
    assert p.threat_level == THREAT_HIGH
    assert p.style == STYLE_SIEGE


def test_threat_high_after_chiefing(intel):
    intel.process_defense_reports(
        [_report("r1", {"u3": 200, "u9": 2})]
    )
    p = intel.profile_for("Nemico", 10, 20)
    assert p.threat_level == THREAT_HIGH
    assert p.style == STYLE_CHIEFING


def test_new_attacker_is_medium(intel):
    p = intel.profile_for("Sconosciuto", 99, 99)
    assert p is None
    # compute_threat_level su profilo vuoto -> prudenza
    assert compute_threat_level(AttackerProfile(key="x")) == THREAT_MEDIUM


def test_persistence_roundtrip(intel, tmp_path):
    intel.process_defense_reports(
        [_report("r1", {"u3": 200, "u8": 10})]
    )
    reloaded = AttackerIntelStore("TEST", state_path=intel.state_path)
    p = reloaded.profile_for("Nemico", 10, 20)
    assert p is not None
    assert p.style == STYLE_SIEGE
    assert "r1" in reloaded.seen_reports


def test_record_sighting_dedup(intel):
    intel.record_sighting(
        attacker="Nemico", x=10, y=20, arrival_ts=1700001000.0,
        target_village="Vibo", now=1700000000.0,
    )
    intel.record_sighting(
        attacker="Nemico", x=10, y=20, arrival_ts=1700001030.0,
        target_village="Vibo", now=1700000060.0,
    )
    p = intel.profile_for("Nemico", 10, 20)
    # Stesso vettore (arrival_ts entro 60s) -> un solo sighting
    assert len(p.sightings) == 1


def test_profile_key_prefers_coords():
    assert profile_key("Nemico", 10, 20) == "10_20"
    assert profile_key("Nemico") == "name_nemico"
    assert profile_key("") == "unknown"


# ---------------------------------------------------------------------------
# DefenseManager._apply_attacker_intel: declassamento / mantenimento
# ---------------------------------------------------------------------------


def _village_stub():
    class V:
        name = "Vibo Valentia"
        village_id = 1
    return V()


def _move(attacker, x=10, y=20, arr=1700001000.0):
    return IncomingAttack(
        movement_type="attack",
        seconds_remaining=600,
        arrival_ts=arr,
        attacker=attacker,
        counterpart_x=x,
        counterpart_y=y,
    )


def test_intel_downgrades_known_faker(intel, defense):
    for i in range(3):
        intel.process_defense_reports(
            [_report(f"r{i}", {"u1": 2}, ts=1700000000.0 + i * 3600)]
        )
    mv = _move("Nemico")
    threats = defense._apply_attacker_intel(
        intel=intel,
        attacks=[mv],
        threats=[mv],
        village=_village_stub(),
        prefix="[t] ",
        now=1700000000.0,
    )
    assert threats == []
    audit = defense.drain_audit()
    assert any(e["decision"] == "THREAT_DOWNGRADED" for e in audit)


def test_intel_keeps_known_sieger(intel, defense):
    intel.process_defense_reports(
        [_report("r1", {"u3": 200, "u8": 10})]
    )
    mv = _move("Nemico")
    threats = defense._apply_attacker_intel(
        intel=intel,
        attacks=[mv],
        threats=[mv],
        village=_village_stub(),
        prefix="[t] ",
        now=1700000000.0,
    )
    assert threats == [mv]
    audit = defense.drain_audit()
    assert any(e["decision"] == "KNOWN_HOSTILE" for e in audit)


def test_intel_keeps_unknown_attacker(intel, defense):
    mv = _move("Sconosciuto", x=99, y=99)
    threats = defense._apply_attacker_intel(
        intel=intel,
        attacks=[mv],
        threats=[mv],
        village=_village_stub(),
        prefix="[t] ",
        now=1700000000.0,
    )
    assert threats == [mv]


def test_sightings_recorded_for_all_hostiles(intel, defense):
    mv = _move("Nemico")
    defense._apply_attacker_intel(
        intel=intel,
        attacks=[mv],
        threats=[mv],
        village=_village_stub(),
        prefix="[t] ",
        now=1700000000.0,
    )
    p = intel.profile_for("Nemico", 10, 20)
    assert p is not None
    assert len(p.sightings) == 1
