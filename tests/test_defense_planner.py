"""Test del Wave Planner: decisioni per-ondata (dodge/stand/snipe)."""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from travian_agent.attacker_intel import (  # noqa: E402
    AttackerIntelStore,
    AttackerProfile,
    STYLE_SIEGE,
    STYLE_RAID,
    THREAT_HIGH,
    THREAT_LOW,
)
from travian_agent.defense_planner import (  # noqa: E402
    ACTION_DODGE,
    ACTION_MONITOR,
    ACTION_SNIPE,
    ACTION_STAND,
    plan_waves,
)
from travian_agent.models import IncomingAttack  # noqa: E402


def _atk(
    arrival: float,
    *,
    attacker: str = "Juno",
    mtype: str = "attack",
    count: int = 0,
    x: int | None = 10,
    y: int | None = 20,
) -> IncomingAttack:
    return IncomingAttack(
        movement_type=mtype,
        seconds_remaining=max(0, int(arrival - time.time())),
        troop_count=count,
        arrival_ts=arrival,
        attacker=attacker,
        label="test",
        counterpart_x=x,
        counterpart_y=y,
    )


def _store_with_profile(style: str, threat: str) -> AttackerIntelStore:
    tmp = Path(tempfile.mkdtemp()) / "intel.json"
    store = AttackerIntelStore("Test", state_path=tmp)
    p = AttackerProfile(key="name_juno", name="Juno", x=10, y=20)
    p.attacks = [{"style": style, "ts": time.time()}]
    p.style = style
    p.threat_level = threat
    store.profiles[p.key] = p
    return store


class TestWavePlanner(unittest.TestCase):
    def test_empty(self) -> None:
        plan = plan_waves([], now=100.0)
        self.assertEqual(plan.waves, [])
        self.assertEqual(plan.dodge_until_ts, 0.0)

    def test_unknown_wave_dodges(self) -> None:
        now = 1000.0
        plan = plan_waves([_atk(now + 600)], now=now)
        self.assertEqual(len(plan.waves), 1)
        self.assertEqual(plan.waves[0].action, ACTION_DODGE)
        self.assertEqual(plan.dodge_until_ts, now + 600)

    def test_siege_profile_wave_dodges(self) -> None:
        now = 1000.0
        store = _store_with_profile(STYLE_SIEGE, THREAT_HIGH)
        plan = plan_waves([_atk(now + 600)], intel=store, now=now)
        self.assertEqual(plan.waves[0].style, STYLE_SIEGE)
        self.assertEqual(plan.waves[0].action, ACTION_DODGE)

    def test_light_first_wave_stands(self) -> None:
        now = 1000.0
        store = _store_with_profile(STYLE_RAID, THREAT_LOW)
        # Profilo declassato -> stile fake -> prima wave si fronteggia.
        plan = plan_waves(
            [_atk(now + 600)], intel=store, now=now
        )
        self.assertEqual(plan.waves[0].action, ACTION_STAND)

    def test_visible_small_wave_stands(self) -> None:
        now = 1000.0
        plan = plan_waves(
            [_atk(now + 600, mtype="raid", count=30)], now=now
        )
        self.assertEqual(plan.waves[0].action, ACTION_STAND)

    def test_big_visible_wave_dodges(self) -> None:
        now = 1000.0
        plan = plan_waves(
            [_atk(now + 600, mtype="raid", count=200)], now=now
        )
        self.assertEqual(plan.waves[0].action, ACTION_DODGE)

    def test_hammer_then_light_wave_snipes(self) -> None:
        """Il caso d'uso: W1 martello (ignota) -> dodge; W2 leggera
        ravvicinata -> snipe (rientro a combattere)."""
        now = 1000.0
        store = _store_with_profile(STYLE_RAID, THREAT_HIGH)
        waves = [
            # W0: attaccante senza profilo -> ignota -> dodge
            _atk(now + 600, attacker="Hammer", x=5, y=5),
            _atk(now + 900, mtype="scout", count=3, attacker="Scout"),
        ]
        plan = plan_waves(waves, intel=store, now=now)
        self.assertEqual(plan.waves[0].action, ACTION_DODGE)
        self.assertEqual(plan.waves[1].action, ACTION_SNIPE)
        self.assertEqual(plan.snipe_return_by_ts, now + 900)
        self.assertEqual(plan.dodge_until_ts, now + 600)

    def test_far_light_wave_monitors(self) -> None:
        now = 1000.0
        waves = [
            _atk(now + 600),
            _atk(now + 600 + 2000, mtype="scout", count=3),
        ]
        plan = plan_waves(waves, now=now)
        self.assertEqual(plan.waves[1].action, ACTION_MONITOR)
        self.assertEqual(plan.snipe_return_by_ts, 0.0)

    def test_all_light_waves_no_dodge(self) -> None:
        """Se nessuna wave richiede dodge il piano non ha dodge_until."""
        now = 1000.0
        waves = [
            _atk(now + 600, mtype="raid", count=20),
            _atk(now + 800, mtype="scout", count=3),
        ]
        plan = plan_waves(waves, now=now)
        self.assertEqual(plan.dodge_until_ts, 0.0)
        self.assertTrue(
            any(w.action == ACTION_SNIPE for w in plan.waves)
        )


if __name__ == "__main__":
    unittest.main()
