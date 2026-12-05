"""Wave Planner: strategia difensiva per-ondata.

Dati i movimenti ostili in arrivo su un villaggio (gia' filtrati dai
fake/scout dal DefenseManager) e i profili attaccanti
(:class:`AttackerIntelStore`), produce un piano d'azione per ogni
ondata:

- ``DODGE``  : evacua truppe/risorse prima dell'impatto (martello,
  assedio, chiefing o composizione ignota);
- ``STAND``  : la wave e' leggera (profilo noto fake/scout): resta e
  difendi con le truppe di casa;
- ``SNIPE``  : wave leggera ravvicinata a una precedente piu' pesante:
  le truppe evacuate rientrano subito dopo l'impatto della wave
  pesante e intercettano quella leggera (il recall NON viene rinviato);
- ``MONITOR``: wave distante oltre la finestra snipe: si ridecide al
  prossimo ciclo quando manca meno tempo.

Il planner e' puro (nessun I/O): l'esecuzione resta in carico al
DefenseManager, che in modalita' ``auto`` traduce le decisioni in
operazioni reali e in ``advisory`` si limita ad audit/telemetria.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .attacker_intel import (
    STYLE_CHIEFING,
    STYLE_FAKE,
    STYLE_RAID,
    STYLE_SCOUT,
    STYLE_SIEGE,
    STYLE_UNKNOWN,
    THREAT_LOW,
)

if TYPE_CHECKING:  # pragma: no cover
    from .attacker_intel import AttackerIntelStore
    from .config import DefenseConfig
    from .models import IncomingAttack, Village

logger = logging.getLogger(__name__)

ACTION_DODGE = "dodge"
ACTION_STAND = "stand"
ACTION_SNIPE = "snipe"
ACTION_MONITOR = "monitor"

# Stili per i quali evacuare sempre: non si fronteggia un assedio
# ne' un nobile a bordo.
_HEAVY_STYLES = {STYLE_SIEGE, STYLE_CHIEFING}
# Stili che si possono intercettare con le truppe di casa.
_LIGHT_STYLES = {STYLE_SCOUT, STYLE_FAKE, STYLE_RAID}


@dataclass
class WaveDecision:
    """Decisione del planner per una singola ondata in arrivo."""

    seq: int                       # indice ondata (0 = primo impatto)
    arrival_ts: float
    attacker: str
    style: str                     # stile stimato da profilo/movimento
    action: str                    # dodge|stand|snipe|monitor
    reason: str
    seconds_to_impact: int = 0
    troop_count: int = 0


@dataclass
class WavePlan:
    """Piano complessivo per il villaggio: decisioni + timing chiave."""

    waves: list[WaveDecision] = field(default_factory=list)
    # Se presente, le truppe evacuate devono rientrare a combattere:
    # recall da NON rinviare oltre questo ts (prima wave snipe-abile).
    snipe_return_by_ts: float = 0.0
    # Ondata piu' tarda da evacuare: tenere le truppe fuori fin qui.
    dodge_until_ts: float = 0.0

    def summary(self) -> dict:
        return {
            "waves": [
                {
                    "seq": w.seq,
                    "arrival_ts": w.arrival_ts,
                    "attacker": w.attacker,
                    "style": w.style,
                    "action": w.action,
                    "reason": w.reason,
                    "seconds_to_impact": w.seconds_to_impact,
                    "troop_count": w.troop_count,
                }
                for w in self.waves
            ],
            "snipe_return_by_ts": self.snipe_return_by_ts,
            "dodge_until_ts": self.dodge_until_ts,
        }


def _estimate_style(
    attack: "IncomingAttack",
    intel: "AttackerIntelStore | None",
) -> tuple[str, str]:
    """Stima lo stile della wave: profilo attaccante > tipo movimento.

    La composizione nemica in T4.x e' quasi sempre nascosta
    (``troop_count == 0``): la fonte migliore e' lo stile dominante
    registrato nel profilo intelligence, poi il ``movement_type``
    letto dalla riga della Piazza d'Armi.
    """
    if intel is not None:
        prof = intel.profile_for(
            attack.attacker or "", attack.counterpart_x, attack.counterpart_y
        )
        if prof is not None and prof.style != STYLE_UNKNOWN:
            if prof.threat_level == THREAT_LOW:
                return STYLE_FAKE, f"profilo '{prof.name or prof.key}' declassato"
            return prof.style, f"profilo '{prof.name or prof.key}' storico"
    mtype = str(getattr(attack, "movement_type", "") or "")
    if mtype in ("scout", "raid", "attack"):
        style = {"scout": STYLE_SCOUT, "raid": STYLE_RAID}.get(mtype)
        if style:
            return style, f"tipo movimento '{mtype}'"
    return STYLE_UNKNOWN, "composizione ignota"


def plan_waves(
    attacks: list["IncomingAttack"],
    *,
    intel: "AttackerIntelStore | None" = None,
    cfg: "DefenseConfig | None" = None,
    village: "Village | None" = None,
    now: float = 0.0,
) -> WavePlan:
    """Decide l'azione per ogni ondata ostile ordinata per impatto.

    ``attacks`` devono essere solo minacce reali (fake/scout gia'
    filtrati). La prima wave piu' pesante determina il piano:

    - se W1 e' pesante/ignota -> DODGE; le wave successive entro
      ``snipe_window_seconds`` e di stile leggero -> SNIPE (rientro a
      combattere); wave oltre la finestra -> MONITOR;
    - se W1 e' leggera (profilo affidabile fake/raid piccolo) -> STAND
      e le successive seguono la stessa valutazione;
    - qualunque wave siege/chiefing forza sempre DODGE (il nobile non
      si fronteggia con la guarnigione di casa).
    """
    plan = WavePlan()
    threats = sorted(attacks or [], key=lambda a: a.arrival_ts or 0.0)
    if not threats:
        return plan

    snipe_window = float(getattr(cfg, "snipe_window_seconds", 900) or 900)
    max_snipe_troops = int(getattr(cfg, "snipe_max_wave_troops", 60) or 60)

    for i, atk in enumerate(threats):
        style, how = _estimate_style(atk, intel)
        secs = max(0, int((atk.arrival_ts or 0.0) - now))
        count = int(atk.troop_count or 0)
        gap = (
            atk.arrival_ts - threats[i - 1].arrival_ts if i else float("inf")
        )

        if style in _HEAVY_STYLES:
            action = ACTION_DODGE
            reason = f"wave pesante ({style}) — {how}"
        elif count > max_snipe_troops:
            action = ACTION_DODGE
            reason = f"truppe visibili {count} > {max_snipe_troops} — troppo grossa"
        elif style == STYLE_UNKNOWN and count == 0:
            # Mai fronteggiare l'ignoto con la guarnigione.
            action = ACTION_DODGE
            reason = "composizione e profilo ignoti — prudenza"
        elif i == 0:
            # Prima wave leggera e conosciuta: si puo' restare.
            action = ACTION_STAND
            reason = f"wave leggera ({style}) — {how}"
        elif gap > snipe_window:
            action = ACTION_MONITOR
            reason = f"gap {int(gap)}s > finestra snipe {int(snipe_window)}s"
        else:
            # Wave leggera ravvicinata: rientro a intercettarla.
            action = ACTION_SNIPE
            reason = (
                f"intercettabile ({style}, gap {int(gap)}s) — "
                f"rientro post-impatto W{i}"
            )

        plan.waves.append(
            WaveDecision(
                seq=i,
                arrival_ts=float(atk.arrival_ts or 0.0),
                attacker=str(atk.attacker or ""),
                style=style,
                action=action,
                reason=reason,
                seconds_to_impact=secs,
                troop_count=count,
            )
        )

    dodges = [w for w in plan.waves if w.action == ACTION_DODGE]
    if dodges:
        plan.dodge_until_ts = max(w.arrival_ts for w in dodges)
    snipes = [w for w in plan.waves if w.action == ACTION_SNIPE]
    if snipes:
        plan.snipe_return_by_ts = min(w.arrival_ts for w in snipes)
    return plan
