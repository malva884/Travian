"""Modulo Difesa: reazione intelligente agli attacchi in arrivo.

Tre fasi sequenziali per villaggio, guidate dai movimenti della Piazza
d'Armi (Punto di Raduno, gid 16):

1. Threat Assessment: classifica i movimenti in arrivo in fake/basso
   rischio (scout, pochi uomini, rinforzi) vs minaccia reale. Solo le
   minacce reali con timer sotto `panic_threshold_seconds` attivano il
   protocollo d'emergenza.

2. Resource Drain: converte il surplus liquido in code di spesa
   (addestramento massivo + upgrade piu' costoso), azzerando il bottino
   depredabile all'impatto. Opzionalmente spedisce il residuo via mercato.

3. Troop Dodging: evacua le truppe di valore in rinforzo verso una
   destinazione sicura (villaggio proprio piu' vicino o target
   configurato), schedulando il rientro automatico dopo l'impatto.

Persistenza: le fughe e i rientri pendenti vivono in
state/defense_<account>.json e sopravvivono ai riavvii del bot.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from . import db, selectors
from .config import BASE_DIR, Settings
from .models import (
    Action,
    ActionType,
    GID_BARRACKS,
    GID_STABLE,
    GID_WORKSHOP,
    IncomingAttack,
)

if TYPE_CHECKING:
    from .actions import ActionExecutor
    from .browser import TravianBrowser
    from .models import Field, GameState, Village
    from .sensors import GameObserver

logger = logging.getLogger(__name__)

STATE_DIR = BASE_DIR / "state"

# Edifici addestramento usati dal resource drain
_TRAINER_GIDS = {GID_BARRACKS, GID_STABLE, GID_WORKSHOP}

# Margine di sicurezza: mai spedire risorse/difese sotto questo stock
_DRAIN_KEEP = 200

# Smart Reinforce Coordinator: prima di richiamare i rinforzi il
# villaggio ospite non deve avere altre minacce reali in arrivo entro
# questa finestra (spec: "verificato che non vi siano altre ondate
# imminenti entro 15 minuti").
_RECALL_THREAT_WINDOW = 900.0

# Validita' di una voce del registro minacce dopo l'impatto previsto
_THREAT_STALE_SECONDS = 30.0
# Quanto resta visibile un rinforzo inviato nel feed di coordinamento
_REINFORCE_LOG_TTL = 3600.0

# Cancel in-flight (tecnica 'dodge-return'): il server consente di
# annullare un movimento in uscita entro 90s dall'invio; le truppe
# invertono a mezza strada e rientrano in ~2x il tempo trascorso.
# Margine di sicurezza sul limite hard: il click deve partire prima.
_CANCEL_WINDOW_SECONDS = 90.0
_CANCEL_SAFETY_MARGIN = 10.0


@dataclass
class PendingDodge:
    """Una fuga programmata: esegui il rinforzo quando now >= dodge_at_ts."""

    home_village_id: int
    home_name: str
    attack_arrival_ts: float
    dodge_at_ts: float
    troops: dict[str, int] = field(default_factory=dict)
    dest_village_id: int = 0   # villaggio ospite
    dest_x: int | None = None
    dest_y: int | None = None
    sent: bool = False
    sent_ts: float = 0.0       # ts invio: deadline del cancel 90s


@dataclass
class PendingRecall:
    """Rientro programmato: rispedisci a casa le truppe evacuate."""

    host_village_id: int       # villaggio che ospita le truppe
    home_village_id: int
    home_name: str
    home_x: int | None
    home_y: int | None
    recall_at_ts: float
    troops: dict[str, int] = field(default_factory=dict)
    # 'dodge' = rientro standard post-impatto; 'snipe' = rientro rapido
    # per intercettare le wave successive (wave planner auto).
    purpose: str = "dodge"


@dataclass
class PendingReinforce:
    """Rinforzo inviato da un villaggio donatore verso un bersaglio.

    Registrato dopo l'invio (move_type=2) per il feed di coordinamento
    della dashboard e per la deduplica: lo stesso donatore non manda
    due muri sulla stessa ondata. Il rientro e' gestito dalla catena
    PendingRecall creata in ``register_reinforce``.
    """

    donor_village_id: int
    donor_name: str
    target_village_id: int
    target_name: str
    target_x: int | None
    target_y: int | None
    attack_arrival_ts: float
    troops: dict[str, int] = field(default_factory=dict)
    sent_ts: float = 0.0


@dataclass
class DefenseManager:
    """Gestore della reazione anti-attacco per un account."""

    account_id: str
    state_path: Path | None = None
    dodges: dict[str, PendingDodge] = field(default_factory=dict)   # key: village_id
    recalls: list[PendingRecall] = field(default_factory=list)
    threats: dict[str, dict] = field(default_factory=dict)
    # Ultimo piano del Wave Planner per villaggio (key: village_id):
    # prodotto in advisory/auto, esposto via /api/intel e audit.
    wave_plans: dict[str, dict] = field(default_factory=dict)
    reinforces: list[PendingReinforce] = field(default_factory=list)
    emergency_until: dict[str, float] = field(default_factory=dict)
    _audit: list[dict] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._kv_key: str | None = None
        if self.state_path is None:
            safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in self.account_id)
            self._kv_key = f"defense_{safe}.json"
            self.state_path = STATE_DIR / self._kv_key
        self._load()

    # ------------------------------------------------------------------
    # Persistenza
    # ------------------------------------------------------------------
    def _load(self) -> None:
        try:
            data: dict | None = None
            if self._kv_key is not None:
                text = db.kv_read(self._kv_key)
                data = json.loads(text) if text else None
            elif self.state_path and self.state_path.exists():
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if data:
                self.dodges = {
                    str(k): PendingDodge(**v)
                    for k, v in (data.get("dodges") or {}).items()
                    if isinstance(v, dict)
                }
                self.recalls = [
                    PendingRecall(**v)
                    for v in (data.get("recalls") or [])
                    if isinstance(v, dict)
                ]
                self.emergency_until = {
                    str(k): float(v)
                    for k, v in (data.get("emergency_until") or {}).items()
                }
                self.threats = {
                    str(k): dict(v)
                    for k, v in (data.get("threats") or {}).items()
                    if isinstance(v, dict)
                }
                self.wave_plans = {
                    str(k): dict(v)
                    for k, v in (data.get("wave_plans") or {}).items()
                    if isinstance(v, dict)
                }
                self.reinforces = [
                    PendingReinforce(**v)
                    for v in (data.get("reinforces") or [])
                    if isinstance(v, dict)
                ]
        except Exception:
            self.dodges = {}
            self.recalls = []
            self.threats = {}
            self.reinforces = []
            self.emergency_until = {}

    def _save(self) -> None:
        try:
            payload = json.dumps(
                {
                    "dodges": {k: vars(v) for k, v in self.dodges.items()},
                    "recalls": [vars(r) for r in self.recalls],
                    "threats": self.threats,
                    "wave_plans": self.wave_plans,
                    "reinforces": [vars(r) for r in self.reinforces],
                    "emergency_until": self.emergency_until,
                },
                indent=2,
            )
            if self._kv_key is not None:
                db.kv_write(self._kv_key, payload)
                return
            assert self.state_path is not None
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(payload, encoding="utf-8")
        except Exception:
            logger.debug("Salvataggio stato difesa fallito", exc_info=True)

    # ------------------------------------------------------------------
    # Lock temporaneo: congela il replenishment durante l'emergenza
    # ------------------------------------------------------------------
    def is_emergency_locked(
        self, village_id: int | str, now: float | None = None
    ) -> bool:
        now = time.time() if now is None else now
        until = self.emergency_until.get(str(village_id), 0.0)
        return now < until

    def _lock_village(self, village_id: int | str, until_ts: float) -> None:
        self.emergency_until[str(village_id)] = until_ts
        self._save()

    # ------------------------------------------------------------------
    # Smart Reinforce Coordinator: registro minacce + rinforzi inviati
    # ------------------------------------------------------------------
    def record_threats(
        self,
        village: "Village",
        threats: list[IncomingAttack],
        now: float,
    ) -> None:
        key = str(village.village_id or 0)
        if threats:
            nearest = min(threats, key=lambda a: a.arrival_ts)
            entry = {
                "name": village.name or "",
                "x": village.x,
                "y": village.y,
                "arrival_ts": float(nearest.arrival_ts),
                "count": len(threats),
                "read_ts": now,
            }
            if self.threats.get(key) != entry:
                self.threats[key] = entry
                self._save()
        elif key in self.threats:
            self.threats.pop(key, None)
            self._save()

    def active_threats(self, now: float) -> dict[str, dict]:
        changed = False
        for vid in list(self.threats):
            arrival = float(self.threats[vid].get("arrival_ts") or 0.0)
            if arrival <= now - _THREAT_STALE_SECONDS:
                self.threats.pop(vid, None)
                changed = True
        if changed:
            self._save()
        return self.threats

    def reinforce_sent(
        self, target_village_id: int, donor_village_id: int, arrival_ts: float
    ) -> bool:
        for r in self.reinforces:
            if (
                r.target_village_id == int(target_village_id or 0)
                and r.donor_village_id == int(donor_village_id or 0)
                and abs(r.attack_arrival_ts - arrival_ts) <= 300.0
            ):
                return True
        return False

    def register_reinforce(
        self,
        rec: PendingReinforce,
        *,
        donor_x: int | None,
        donor_y: int | None,
        recall_delay_seconds: float,
        auto_recall: bool = True,
    ) -> None:
        self.reinforces.append(rec)
        if auto_recall:
            self.recalls.append(
                PendingRecall(
                    host_village_id=rec.target_village_id,
                    home_village_id=rec.donor_village_id,
                    home_name=rec.donor_name,
                    home_x=donor_x,
                    home_y=donor_y,
                    recall_at_ts=rec.attack_arrival_ts + recall_delay_seconds,
                    troops=dict(rec.troops),
                )
            )
        self._prune_reinforces(time.time())
        self._save()

    def _prune_reinforces(self, now: float) -> None:
        self.reinforces = [
            r
            for r in self.reinforces
            if r.attack_arrival_ts > now - _REINFORCE_LOG_TTL
        ]

    def reinforce_status(self, now: float) -> list[PendingReinforce]:
        return [
            r
            for r in self.reinforces
            if r.attack_arrival_ts > now - _REINFORCE_LOG_TTL
        ]

    # ------------------------------------------------------------------
    # Decision Audit Log: eventi consumati dall'orchestrator
    # ------------------------------------------------------------------
    def _audit_event(
        self, decision: str, outcome: str, reason: str, **context
    ) -> None:
        self._audit.append(
            {
                "decision": decision,
                "outcome": outcome,
                "reason": reason,
                "context": context,
            }
        )

    def drain_audit(self) -> list[dict]:
        events, self._audit = self._audit, []
        return events

    def _should_reset_dodge(
        self, pending: PendingDodge | None, attack_arrival_ts: float, now: float
    ) -> bool:
        """Restituisce True se il record di fuga esistente va scartato."""
        if pending is None:
            return False
        # Attacco precedente già superato da oltre _THREAT_STALE_SECONDS
        if now > pending.attack_arrival_ts + _THREAT_STALE_SECONDS:
            return True
        # Nuova ondata chiaramente distinta rispetto a quella già gestita
        if abs(pending.attack_arrival_ts - attack_arrival_ts) > 10.0:
            return True
        return False

    def _apply_attacker_intel(
        self,
        *,
        intel: "AttackerIntelStore",
        attacks: list["IncomingAttack"],
        threats: list["IncomingAttack"],
        village: "Village",
        prefix: str,
        now: float,
    ) -> list["IncomingAttack"]:
        """Consulta i profili attaccanti e filtra le minacce.

        - Registra un sighting per ogni movimento ostile osservato
          (popola l'intelligence anche senza report difensivi).
        - Minaccia da attaccante con profilo 'low' (>=3 battaglie tutte
          fake/scout) -> declassata: non attiva drain/dodge.
        - Minaccia da attaccante con profilo 'high' (assedio/chiefing
          nello storico) -> mantenuta e segnalata in audit.
        """
        from .attacker_intel import THREAT_HIGH, THREAT_LOW

        for mv in attacks:
            if not mv.is_threat:
                continue
            try:
                intel.record_sighting(
                    attacker=mv.attacker or "",
                    x=mv.counterpart_x,
                    y=mv.counterpart_y,
                    movement_type=mv.movement_type,
                    target_village=village.name or "",
                    arrival_ts=mv.arrival_ts,
                    now=now,
                )
            except Exception:  # noqa: BLE001
                continue

        kept: list["IncomingAttack"] = []
        for mv in threats:
            prof = intel.profile_for(
                mv.attacker or "", mv.counterpart_x, mv.counterpart_y
            )
            if prof is None:
                kept.append(mv)
                continue
            # Il profilo 'unknown' e' un secchio condiviso da TUTTI gli
            # attaccanti non identificati (senza nome/coordinate): i suoi
            # record appartengono a villaggi diversi e non possono
            # provare che QUESTO attacco sia innocuo — mai declassare.
            if prof.key != "unknown" and prof.threat_level == THREAT_LOW:
                self._audit_event(
                    "THREAT_DOWNGRADED",
                    "SKIPPED",
                    f"Attacco da '{prof.name or prof.key}' declassato: "
                    f"profilo noto ({len(prof.attacks)} battaglie, "
                    f"stile {prof.style}) — solo fake/scout",
                    attacker=prof.name or prof.key,
                    profile_key=prof.key,
                    style=prof.style,
                )
                logger.info(
                    "%s Attacco da '%s' declassato (profilo fake/scout).",
                    prefix, prof.name or prof.key,
                )
                continue
            if prof.threat_level == THREAT_HIGH:
                self._audit_event(
                    "KNOWN_HOSTILE",
                    "EXECUTED",
                    f"Attaccante '{prof.name or prof.key}' con storico "
                    f"{prof.style}: protocollo completo mantenuto",
                    attacker=prof.name or prof.key,
                    profile_key=prof.key,
                    style=prof.style,
                    attacks_seen=len(prof.attacks),
                )
                logger.warning(
                    "%s Attaccante noto '%s' (stile %s, %d report): "
                    "massima allerta.",
                    prefix, prof.name or prof.key, prof.style,
                    len(prof.attacks),
                )
            kept.append(mv)
        return kept

    # ------------------------------------------------------------------
    # Entry point: chiamato dall'orchestrator per ogni villaggio del ciclo
    # ------------------------------------------------------------------
    async def handle_village(
        self,
        *,
        browser: "TravianBrowser",
        observer: "GameObserver",
        executor: "ActionExecutor",
        settings: Settings,
        village: "Village",
        state: "GameState",
        villages: list["Village"],
        rally_slot: int,
        market_slot: int,
        prefix: str,
        now: float | None = None,
        intel: "AttackerIntelStore | None" = None,
    ) -> None:
        cfg = settings.defense
        if not cfg.enabled:
            return
        vcfg = settings.village_config_for(village.name, village.village_id)
        if vcfg is not None and not vcfg.defense_enabled:
            return
        now = now if now is not None else time.time()

        # A) Rientri pendenti: se questo villaggio ospita truppe evacuate
        #    e il timer e' scaduto, le rispedisce a casa.
        await self._process_recalls(
            executor=executor,
            settings=settings,
            village=village,
            rally_slot=rally_slot,
            prefix=prefix,
            now=now,
            observer=observer,
        )

        vid_key = str(village.village_id)

        # B) Fuga programmata scaduta (registrata in un ciclo precedente)
        pending = self.dodges.get(vid_key)
        if pending and not pending.sent and now >= pending.dodge_at_ts:
            await self._execute_dodge(
                executor=executor,
                settings=settings,
                village=village,
                pending=pending,
                rally_slot=rally_slot,
                prefix=prefix,
            )

        # C) Threat assessment sui movimenti in arrivo
        if not rally_slot:
            return
        attacks = await observer.get_incoming_attacks(
            rally_slot, village.village_id
        )
        threats = [
            a for a in attacks
            if a.is_threat and not a.is_likely_fake(cfg.fake_troop_threshold)
        ]

        # Attacker Intelligence: i movimenti ostili osservati alimentano
        # i profili; un attaccante noto per fake/scout viene declassato,
        # uno con storia di assedio/chiefing resta minaccia piena.
        if intel is not None:
            threats = self._apply_attacker_intel(
                intel=intel,
                attacks=attacks,
                threats=threats,
                village=village,
                prefix=prefix,
                now=now,
            )

        self.record_threats(village, threats, now)
        if not threats:
            return

        nearest = min(threats, key=lambda a: a.arrival_ts)
        secs = max(0, int(nearest.arrival_ts - now))
        logger.warning(
            "%s ATTACCO in arrivo da '%s': impatto tra %ds (%s)",
            prefix, nearest.attacker or "ignoto", secs, nearest.label,
        )
        self._audit_event(
            "ATTACK_DETECTED",
            "EXECUTED",
            f"Attacco reale da '{nearest.attacker or 'ignoto'}': "
            f"impatto tra {secs}s ({nearest.label})",
            attacker=nearest.attacker or "",
            seconds_to_impact=secs,
            label=nearest.label or "",
        )

        # Wave Planner: classifica le ondate (dodge/stand/snipe/monitor).
        # Senza questa chiamata 'plan' restava indefinito -> NameError
        # subito dopo ATTACK_DETECTED e interruzione di tutta la risposta
        # difensiva (lock, drain, dodge mai eseguiti).
        plan = self._run_wave_planner(
            threats=threats,
            intel=intel,
            cfg=cfg,
            village=village,
            prefix=prefix,
            now=now,
        )

        # Auto mode: il planner non ha richiesto evacuazioni (tutte le
        # wave sono stand/monitor) -> niente drain ne' fuga, la
        # guarnigione resta a combattere.
        if (
            plan is not None
            and plan.waves
            and str(getattr(cfg, "wave_planner_mode", "") or "").lower()
            == "auto"
            and not any(w.action == "dodge" for w in plan.waves)
        ):
            self._audit_event(
                "PLAN_STAND",
                "EXECUTED",
                f"Wave planner [auto]: nessuna wave da evacuare su "
                f"'{village.name}' — guarnigione resta a difendere",
                waves=len(plan.waves),
            )
            logger.info(
                "%s Wave plan [auto]: stand — nessuna evacuazione.",
                prefix,
            )
            return

        # Ripulisce eventuale dodge scaduto o relativo ad altra ondata
        pending = self.dodges.get(vid_key)
        if self._should_reset_dodge(pending, nearest.arrival_ts, now):
            self.dodges.pop(vid_key, None)
            self._save()
            pending = None

        # D) Monitoraggio se sopra la soglia di panico
        if secs > cfg.panic_threshold_seconds:
            logger.info(
                "%s Attacco a %ds (soglia %ds): monitorato, nessuna azione.",
                prefix, secs, cfg.panic_threshold_seconds,
            )
            self._audit_event(
                "ATTACK_MONITORED",
                "SKIPPED",
                f"Attacco a {secs}s sopra la soglia panico "
                f"({cfg.panic_threshold_seconds}s): monitorato, "
                "nessuna contromisura",
                seconds_to_impact=secs,
                panic_threshold_seconds=cfg.panic_threshold_seconds,
            )
            if not pending:
                await self._schedule_dodge(
                    observer=observer,
                    settings=settings,
                    village=village,
                    villages=villages,
                    attack=nearest,
                    rally_slot=rally_slot,
                    prefix=prefix,
                    now=now,
                )
            return

        logger.warning(
            "%s ATTACCO REALE IMMINENTE (%ds): avvio contromisure.",
            prefix, secs,
        )

        # Lock temporaneo: replenishment congelato fino a impatto + recall
        self._lock_village(
            village.village_id,
            nearest.arrival_ts + cfg.recall_delay_seconds,
        )
        self._audit_event(
            "EMERGENCY_LOCK",
            "EXECUTED",
            f"Attacco imminente ({secs}s): lock d'emergenza fino a "
            "impatto + recall, replenishment congelato",
            seconds_to_impact=secs,
        )

        # Fase 2: resource drain
        await self._drain_resources(
            browser=browser,
            observer=observer,
            executor=executor,
            settings=settings,
            village=village,
            state=state,
            villages=villages,
            market_slot=market_slot,
            rally_slot=rally_slot,
            prefix=prefix,
        )

        # Fase 3: troop dodging
        pending = self.dodges.get(vid_key)
        if not pending:
            pending = await self._schedule_dodge(
                observer=observer,
                settings=settings,
                village=village,
                villages=villages,
                attack=nearest,
                rally_slot=rally_slot,
                prefix=prefix,
                now=now,
            )
        elif pending.sent:
            self._audit_event(
                "TROOP_DODGE",
                "SKIPPED",
                "Evacuazione gia' eseguita per l'ondata corrente",
                attack_arrival_ts=pending.attack_arrival_ts,
            )

        if pending and not pending.sent:
            await self._execute_dodge(
                executor=executor,
                settings=settings,
                village=village,
                pending=pending,
                rally_slot=rally_slot,
                prefix=prefix,
                plan=plan,
            )

    # ------------------------------------------------------------------
    # Wave Planner (defense_planner.plan_waves)
    # ------------------------------------------------------------------
    def _run_wave_planner(
        self,
        *,
        threats: list["IncomingAttack"],
        intel: "AttackerIntelStore | None",
        cfg,
        village: "Village",
        prefix: str,
        now: float,
    ):
        """Esegue il planner per-ondata e persiste il piano per la UI.

        Ritorna il WavePlan (o None se off/nessuna minaccia). In
        modalita' 'auto' le decisioni sono applicate a dodge/recall:
        - wave leggere successive -> recall 'snipe' (rientro a
          combattere, non rinviato da _process_recalls);
        - nessun 'dodge' nel piano -> salta drain/evacuazione (stand).
        """
        vid_key = str(village.village_id or 0)
        mode = str(getattr(cfg, "wave_planner_mode", "off") or "off").lower()
        if mode == "off":
            if vid_key in self.wave_plans:
                self.wave_plans.pop(vid_key, None)
                self._save()
            return None
        if not threats:
            if vid_key in self.wave_plans:
                self.wave_plans.pop(vid_key, None)
                self._save()
            return None

        try:
            from .defense_planner import plan_waves
        except Exception:  # noqa: BLE001
            return None

        plan = plan_waves(
            threats, intel=intel, cfg=cfg, village=village, now=now
        )
        summary = plan.summary()
        summary["mode"] = mode
        self.wave_plans[vid_key] = summary
        entry = self.threats.get(vid_key)
        if entry is not None:
            entry["wave_plan"] = summary
        self._save()

        desc = "; ".join(
            f"W{w.seq}:{w.action}({w.style})" for w in plan.waves
        )
        self._audit_event(
            "WAVE_PLAN",
            "EXECUTED",
            f"Piano onde su '{village.name}' [{mode}]: {desc}",
            mode=mode,
            waves=[
                {
                    "seq": w.seq,
                    "arrival_ts": w.arrival_ts,
                    "attacker": w.attacker,
                    "style": w.style,
                    "action": w.action,
                    "reason": w.reason,
                    "seconds_to_impact": w.seconds_to_impact,
                }
                for w in plan.waves
            ],
        )
        logger.info("%s Wave plan [%s]: %s", prefix, mode, desc)
        return plan

    # ------------------------------------------------------------------
    # Fase 2: Resource Drain
    # ------------------------------------------------------------------
    async def _drain_resources(
        self,
        *,
        browser: "TravianBrowser",
        observer: "GameObserver",
        executor: "ActionExecutor",
        settings: Settings,
        village: "Village",
        state: "GameState",
        villages: list["Village"],
        market_slot: int,
        rally_slot: int,
        prefix: str,
    ) -> None:
        res = state.resources
        total = res.wood + res.clay + res.iron + res.crop
        if total <= _DRAIN_KEEP * 4:
            logger.info("%s Drain: stock basso (%d), niente da svuotare.", prefix, total)
            self._audit_event(
                "RESOURCE_DRAIN",
                "SKIPPED",
                f"Drain non necessario: stock basso ({total} <= "
                f"{_DRAIN_KEEP * 4})",
                total_resources=total,
            )
            return
        logger.warning("%s Resource Drain: stock %d da convertire in spese.", prefix, total)
        self._audit_event(
            "RESOURCE_DRAIN",
            "EXECUTED",
            f"Resource Drain avviato: stock {total} da convertire in "
            "spese (addestramento + upgrade + mercato)",
            total_resources=total,
        )

        trainer_slots = [
            f.slot_id for f in state.interior_fields() if f.gid in _TRAINER_GIDS
        ]
        for slot in trainer_slots:
            if await self._emergency_train(
                executor, observer, settings, village, slot, prefix
            ):
                break

        await self._emergency_upgrade(browser, village, prefix)

        if market_slot:
            await self._drain_via_market(
                executor=executor,
                observer=observer,
                settings=settings,
                village=village,
                state=state,
                villages=villages,
                market_slot=market_slot,
                prefix=prefix,
            )

    async def _emergency_train(
        self,
        executor: "ActionExecutor",
        observer: "GameObserver",
        settings: Settings,
        village: "Village",
        trainer_slot: int,
        prefix: str,
    ) -> bool:
        page = executor.browser.page
        if page is None:
            return False
        try:
            url = f"{selectors.PATH_BUILD}?id={trainer_slot}"
            if village.village_id:
                url += f"&newdid={village.village_id}"
            await executor.browser.goto(url)

            data = await executor._extract_training_data(page)
            if not data:
                return False
            chosen = executor._pick_training_batch(
                data, priority_units=None, res_margin=0.98, crop_margin=0.9
            )
            if chosen is None:
                return False
            input_name, quantity, unit_label = chosen
            await page.locator(f"input[name='{input_name}']").first.fill(
                str(quantity), timeout=2000
            )
            if await executor._click_first(page, selectors.TRAIN_SUBMIT, timeout_ms=2000):
                logger.warning(
                    "%s Drain: addestramento %d x '%s' avviato (slot %s).",
                    prefix, quantity, unit_label or input_name, trainer_slot,
                )
                return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("%s Drain training slot %s fallito: %s", prefix, trainer_slot, exc)
        return False

    async def _emergency_upgrade(
        self, browser: "TravianBrowser", village: "Village", prefix: str
    ) -> bool:
        page = browser.page
        if page is None:
            return False
        for path in (selectors.PATH_DORF2, selectors.PATH_DORF1):
            if await self._try_click_best_upgrade(
                page, browser, village, path, prefix
            ):
                return True
        return False

    async def _try_click_best_upgrade(
        self,
        page,
        browser: "TravianBrowser",
        village: "Village",
        path: str,
        prefix: str,
    ) -> bool:
        try:
            url = path
            if village.village_id:
                url += f"?newdid={village.village_id}"
            await browser.goto(url)
            clicked = await page.evaluate(
                """
                () => {
                    const btnSel = 'button.upgrade, button.green, .upgradeButtonsContainer button, ' +
                                   'button[value*="migliora" i], button:has-text("Migliora"), ' +
                                   'button:has-text("Upgrade")';
                    let best = null, bestCost = 0;
                    document.querySelectorAll(btnSel).forEach(btn => {
                        if (btn.disabled) return;
                        const box = btn.closest(
                            '.buildingWrapper, .upgradeWrapper, .build_desc, ' +
                            '.contractLink, .contents, .item, tr, div'
                        ) || btn.parentElement;
                        const nums = ((box.innerText || '').match(/\\d+/g) || [])
                            .map(n => parseInt(n, 10))
                            .filter(n => n > 0 && n < 10000000);
                        const cost = nums.reduce((a, b) => a + b, 0);
                        if (cost > bestCost) { bestCost = cost; best = btn; }
                    });
                    if (best && bestCost > 0) { best.click(); return bestCost; }
                    return 0;
                }
                """
            )
            if clicked:
                logger.warning(
                    "%s Drain: upgrade piu' costoso accodato (~%s risorse).",
                    prefix, clicked,
                )
                return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("%s Drain upgrade fallito: %s", prefix, exc)
        return False

    async def _drain_via_market(
        self,
        *,
        executor: "ActionExecutor",
        observer: "GameObserver",
        settings: Settings,
        village: "Village",
        state: "GameState",
        villages: list["Village"],
        market_slot: int,
        prefix: str,
    ) -> None:
        cfg = settings.defense
        try:
            st = await observer.read_state()
            res = st.resources
            try:
                from .builder import cranny_protected_capacity

                protected = cranny_protected_capacity(st, settings)
            except Exception:  # noqa: BLE001
                protected = 0
            floor = max(_DRAIN_KEEP, protected)
            surplus = {
                "wood": max(0, res.wood - floor),
                "clay": max(0, res.clay - floor),
                "iron": max(0, res.iron - floor),
                "crop": max(0, res.crop - floor),
            }
            if sum(surplus.values()) <= 0:
                self._audit_event(
                    "MARKET_DRAIN",
                    "SKIPPED",
                    f"Surplus coperto dai Depositi Segreti "
                    f"(protetto {protected}): niente da spedire",
                    protected_capacity=protected,
                )
                return

            target_name = (cfg.drain_target_village or "").strip()
            tx = ty = None
            if target_name:
                t_cfg = settings.village_config_for(target_name)
                if t_cfg is not None:
                    tx, ty = t_cfg.x, t_cfg.y
            if not target_name or tx is None or ty is None:
                x, y, host_id = self._resolve_dodge_destination(
                    settings, village, villages
                )
                if x is None or y is None:
                    self._audit_event(
                        "MARKET_DRAIN",
                        "BLOCKED",
                        "Nessuna destinazione sicura con coordinate "
                        "note per il drain mercato",
                        surplus=surplus,
                    )
                    return
                tx, ty = x, y
                if not target_name:
                    host = next(
                        (v for v in villages
                         if host_id and v.village_id == host_id),
                        None,
                    )
                    target_name = host.name if host else f"{tx}|{ty}"

            params: dict = {
                "market_slot": market_slot,
                "target_village": target_name,
                "resources": surplus,
                "target_x": tx,
                "target_y": ty,
            }
            result = await executor.execute(
                Action(
                    type=ActionType.SEND_RESOURCES,
                    params=params,
                    reason=f"Difesa: drain surplus verso '{target_name}'",
                ),
                village_id=village.village_id,
            )
            logger.warning(
                "%s Drain mercato -> '%s': %s", prefix, target_name, result.message
            )
            self._audit_event(
                "MARKET_DRAIN",
                "EXECUTED" if result.success else "BLOCKED",
                f"Drain mercato -> '{target_name}': {result.message}",
                resources=surplus,
                target=target_name,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("%s Drain mercato fallito: %s", prefix, exc)

    # ------------------------------------------------------------------
    # Fase 3: Troop Dodging + Smart Recall
    # ------------------------------------------------------------------
    def _resolve_dodge_destination(
        self,
        settings: Settings,
        village: "Village",
        villages: list["Village"],
    ) -> tuple[int | None, int | None, int]:
        tgt = (settings.defense.dodge_target or "").strip()
        if tgt:
            if "|" in tgt:
                try:
                    sx, sy = tgt.split("|", 1)
                    tx, ty = int(sx), int(sy)
                except ValueError:
                    tx = ty = None
                # Mai evacuare verso casa propria: se il target
                # configurato coincide col villaggio attaccato si
                # passa al fallback del proprio piu' vicino.
                if tx is not None and not (
                    tx == village.x and ty == village.y
                ):
                    host_id = next(
                        (
                            int(v.village_id or 0)
                            for v in villages or []
                            if v.x == tx and v.y == ty
                        ),
                        0,
                    )
                    return tx, ty, host_id
            for v in villages or []:
                if (
                    v.name == tgt
                    and v.village_id != village.village_id
                    and v.x is not None
                    and v.y is not None
                ):
                    return v.x, v.y, v.village_id
            t_cfg = settings.village_config_for(tgt)
            if (
                t_cfg
                and t_cfg.x is not None
                and t_cfg.y is not None
                and not (t_cfg.x == village.x and t_cfg.y == village.y)
            ):
                return t_cfg.x, t_cfg.y, 0

        if village.x is not None and village.y is not None:
            best = None
            best_d = None
            for v in villages or []:
                if v.village_id == village.village_id:
                    continue
                if v.x is None or v.y is None:
                    continue
                d = (v.x - village.x) ** 2 + (v.y - village.y) ** 2
                if best_d is None or d < best_d:
                    best_d = d
                    best = v
            if best is not None:
                return best.x, best.y, best.village_id
        return None, None, 0

    async def _schedule_dodge(
        self,
        *,
        observer: "GameObserver",
        settings: Settings,
        village: "Village",
        villages: list["Village"],
        attack: IncomingAttack,
        rally_slot: int,
        prefix: str,
        now: float,
    ) -> PendingDodge | None:
        cfg = settings.defense
        troops = await observer.read_troops_home(rally_slot, village.village_id)
        dodge_troops = {k: int(v) for k, v in troops.items() if int(v or 0) > 0}
        if sum(dodge_troops.values()) < cfg.min_dodge_troops:
            logger.info(
                "%s Dodge: solo %d truppe a casa (< %d): nessuna fuga.",
                prefix, sum(dodge_troops.values()), cfg.min_dodge_troops,
            )
            self._audit_event(
                "TROOP_DODGE",
                "SKIPPED",
                f"Fuga non avviata: {sum(dodge_troops.values())} truppe "
                f"a casa sotto soglia minima ({cfg.min_dodge_troops})",
                troops_home=int(sum(dodge_troops.values())),
                min_dodge_troops=int(cfg.min_dodge_troops),
            )
            return None

        x, y, host_id = self._resolve_dodge_destination(settings, village, villages)
        if x is None or y is None:
            logger.warning(
                "%s Dodge: nessuna destinazione sicura con coordinate note.",
                prefix,
            )
            self._audit_event(
                "TROOP_DODGE",
                "BLOCKED",
                "Fuga bloccata: nessuna destinazione sicura con "
                "coordinate note (dodge_target non configurato e "
                "nessun altro villaggio dell'account)",
                troops_home=int(sum(dodge_troops.values())),
            )
            return None

        dodge_at = attack.arrival_ts - cfg.dodge_margin_seconds
        pending = PendingDodge(
            home_village_id=village.village_id,
            home_name=village.name,
            attack_arrival_ts=attack.arrival_ts,
            dodge_at_ts=dodge_at,
            troops=dodge_troops,
            dest_village_id=host_id,
            dest_x=x,
            dest_y=y,
        )
        self.dodges[str(village.village_id)] = pending
        self._save()
        logger.info(
            "%s Dodge programmato: %d truppe -> (%d|%d) tra %ds.",
            prefix, sum(dodge_troops.values()), x, y, max(0, int(dodge_at - now)),
        )
        self._audit_event(
            "DODGE_SCHEDULED",
            "EXECUTED",
            f"Fuga programmata: {sum(dodge_troops.values())} truppe "
            f"-> ({x}|{y}) tra {max(0, int(dodge_at - now))}s "
            f"(margine {cfg.dodge_margin_seconds}s prima dell'impatto)",
            troops=dict(dodge_troops),
            dest_x=x,
            dest_y=y,
            dodge_in_seconds=max(0, int(dodge_at - now)),
            dodge_margin_seconds=int(cfg.dodge_margin_seconds),
        )
        return pending

    async def _execute_dodge(
        self,
        *,
        executor: "ActionExecutor",
        settings: Settings,
        village: "Village",
        pending: PendingDodge,
        rally_slot: int,
        prefix: str,
        plan=None,
    ) -> None:
        action = Action(
            type=ActionType.SEND_CUSTOM_RAID,
            params={
                "rally_slot": rally_slot,
                "move_type": "2",  # rinforzo
                "targets": [
                    {"x": pending.dest_x, "y": pending.dest_y, "troops": pending.troops}
                ],
            },
            reason=(
                f"Difesa: evacuazione {sum(pending.troops.values())} truppe "
                f"verso ({pending.dest_x}|{pending.dest_y})"
            ),
        )
        result = await executor.execute(action, village_id=village.village_id)
        self._audit_event(
            "TROOP_DODGE",
            "EXECUTED" if result.success else "BLOCKED",
            f"Evacuazione {sum(pending.troops.values())} truppe verso "
            f"({pending.dest_x}|{pending.dest_y}): {result.message}",
            troops=dict(pending.troops),
            dest_x=pending.dest_x,
            dest_y=pending.dest_y,
        )
        if result.success:
            pending.sent = True
            pending.sent_ts = time.time()
            cfg = settings.defense
            # Wave Planner [auto]: se il piano prevede uno SNIPE, il
            # rientro va marcato 'snipe' -> _process_recalls lo esegue
            # subito dopo l'impatto invece di rinviarlo oltre le wave
            # successive (le truppe tornano a casa a combatterle).
            purpose = "dodge"
            wp = self.wave_plans.get(str(village.village_id or 0)) or {}
            if str(wp.get("mode") or "") == "auto" and any(
                w.get("action") == "snipe" for w in (wp.get("waves") or [])
            ):
                purpose = "snipe"
            rec = PendingRecall(
                host_village_id=pending.dest_village_id,
                home_village_id=pending.home_village_id,
                home_name=pending.home_name,
                home_x=village.x,
                home_y=village.y,
                recall_at_ts=pending.attack_arrival_ts + cfg.recall_delay_seconds,
                troops=pending.troops,
                purpose=purpose,
            )
            self.recalls.append(rec)
            if purpose == "snipe":
                self._audit_event(
                    "SNIPE_RECALL",
                    "EXECUTED",
                    "Wave planner [auto]: rientro immediato dopo "
                    "l'impatto per intercettare le wave leggere "
                    "successive (snipe)",
                    home=village.name or "",
                )
            self._save()

            # Snipe veloce via cancel in-flight (finestra 90s):
            # annullando il rinforzo le truppe invertono a mezza
            # strada e rientrano in ~2x il tempo trascorso — molto
            # piu' rapido del giro completo verso l'ospite. Il cancel
            # avviene appena DOPO l'impatto: prima, le truppe
            # resterebbero a casa e subirebbero il martello.
            if purpose == "snipe" and bool(
                getattr(cfg, "snipe_via_cancel", True)
            ):
                cancelled = await self._cancel_dodge_movement(
                    executor=executor,
                    settings=settings,
                    village=village,
                    pending=pending,
                    rally_slot=rally_slot,
                    prefix=prefix,
                )
                if cancelled:
                    # Il server riporta le truppe a casa da solo:
                    # il recall appena creato non serve piu'.
                    if rec in self.recalls:
                        self.recalls.remove(rec)
                    self._save()
            logger.warning(
                "%s Dodge eseguito: %s. Rientro programmato dopo l'impatto.",
                prefix, result.message,
            )
        else:
            logger.warning(
                "%s Dodge fallito: %s (riprovo al prossimo ciclo).",
                prefix, result.message,
            )

    async def _cancel_dodge_movement(
        self,
        *,
        executor: "ActionExecutor",
        settings: Settings,
        village: "Village",
        pending: PendingDodge,
        rally_slot: int,
        prefix: str,
    ) -> bool:
        """Cancel in-flight del rinforzo di fuga (finestra 90s).

        Tecnica 'dodge-return': annullare il movimento entro 90s
        dall'invio fa invertire le truppe a mezza strada, che
        rientrano a casa in ~2x il tempo trascorso — abbastanza
        veloce da intercettare la wave leggera successiva (snipe).
        Il cancel e' schedulato appena DOPO l'impatto previsto;
        il recall classico resta come fallback se il click non va.
        """
        cfg = settings.defense
        browser = getattr(executor, "browser", None)
        page = getattr(browser, "page", None) if browser else None
        if page is None or not rally_slot or not pending.sent_ts:
            return False

        cancel_at = pending.attack_arrival_ts + float(
            getattr(cfg, "snipe_cancel_delay_seconds", 8) or 8
        )
        deadline = pending.sent_ts + (
            _CANCEL_WINDOW_SECONDS - _CANCEL_SAFETY_MARGIN
        )
        if cancel_at > deadline:
            self._audit_event(
                "DODGE_CANCEL",
                "BLOCKED",
                "Cancel snipe impossibile: impatto a "
                f"{int(pending.attack_arrival_ts - pending.sent_ts)}s "
                "dall'invio, oltre la finestra 90s — rientro classico",
            )
            return False
        wait = cancel_at - time.time()
        if wait > 0:
            await asyncio.sleep(wait)
        if time.time() > deadline:
            self._audit_event(
                "DODGE_CANCEL",
                "BLOCKED",
                "Finestra cancel 90s scaduta durante l'attesa — "
                "rientro classico via recall",
            )
            return False

        coords = f"({pending.dest_x}|{pending.dest_y})"
        try:
            url = f"{selectors.PATH_BUILD}?id={rally_slot}"
            if village.village_id:
                url += f"&newdid={village.village_id}"
            await browser.goto(url)
            status = await page.evaluate(
                """
                (coords) => {
                    const norm = t => (t || '').replace(/\\s+/g, '');
                    const rows = document.querySelectorAll(
                        'table.troop_details tr, table.movements tr, ' +
                        '.troop_details tr, #movements tr, .movements tr'
                    );
                    let found = 'notfound';
                    rows.forEach(row => {
                        if (found === 'clicked' ||
                            !norm(row.innerText).includes(coords)) return;
                        found = 'no-control';
                        const ctrl = row.querySelector(
                            'a[href*="cancel" i], a[href*="&d="], a.abort, ' +
                            'button.abort, [class*="abort" i] a, ' +
                            '[class*="cancel" i] a, img.del'
                        );
                        if (ctrl) {
                            const host = ctrl.tagName === 'IMG'
                                ? ctrl.closest('a,button') : ctrl;
                            (host || ctrl).click();
                            found = 'clicked';
                        }
                    });
                    return found;
                }
                """,
                coords,
            )
            if status != "clicked":
                self._audit_event(
                    "DODGE_CANCEL",
                    "BLOCKED",
                    f"Cancel snipe: controllo annullamento non trovato "
                    f"({status}) nella riga {coords} — rientro classico",
                )
                return False
            await page.wait_for_timeout(1500)
            still_there = await page.evaluate(
                """
                (coords) => {
                    const norm = t => (t || '').replace(/\\s+/g, '');
                    const rows = document.querySelectorAll(
                        'table.troop_details tr, table.movements tr, ' +
                        '.troop_details tr, #movements tr, .movements tr'
                    );
                    for (const row of rows) {
                        if (norm(row.innerText).includes(coords)) {
                            return true;
                        }
                    }
                    return false;
                }
                """,
                coords,
            )
            if still_there:
                self._audit_event(
                    "DODGE_CANCEL",
                    "BLOCKED",
                    "Cancel cliccato ma il movimento risulta ancora "
                    "attivo — rientro classico via recall",
                )
                return False
            self._audit_event(
                "DODGE_CANCEL",
                "EXECUTED",
                "Cancel in-flight entro 90s: truppe in inversione, "
                "rientro rapido a casa per intercettare la wave "
                "successiva (snipe)",
                dest_x=pending.dest_x,
                dest_y=pending.dest_y,
            )
            logger.warning(
                "%s Dodge annullato in-flight (90s): rientro rapido "
                "per lo snipe.",
                prefix,
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("%s Cancel dodge fallito: %s", prefix, exc)
            self._audit_event(
                "DODGE_CANCEL",
                "BLOCKED",
                f"Cancel snipe fallito ({exc}) — rientro classico "
                "via recall",
            )
            return False

    async def _process_recalls(
        self,
        *,
        executor: "ActionExecutor",
        settings: Settings,
        village: "Village",
        rally_slot: int,
        prefix: str,
        now: float,
        observer: "GameObserver | None" = None,
    ) -> None:
        if not self.recalls or not rally_slot:
            return
        remaining: list[PendingRecall] = []
        upcoming: list[IncomingAttack] | None = None
        for rec in self.recalls:
            if rec.host_village_id and rec.host_village_id != village.village_id:
                remaining.append(rec)
                continue
            if now < rec.recall_at_ts:
                remaining.append(rec)
                continue
            if rec.home_x is None or rec.home_y is None or not rec.troops:
                continue

            if observer is not None:
                if upcoming is None:
                    upcoming = await observer.get_incoming_attacks(
                        rally_slot, village.village_id
                    )
                imminent = [
                    a
                    for a in upcoming
                    if a.is_threat
                    and a.arrival_ts > now
                    and (a.arrival_ts - now) <= _RECALL_THREAT_WINDOW
                ]
                if imminent:
                    rec.recall_at_ts = (
                        max(a.arrival_ts for a in imminent)
                        + settings.defense.recall_delay_seconds
                    )
                    remaining.append(rec)
                    logger.info(
                        "%s Recall rinviato: %d ondate reali ancora in "
                        "arrivo su '%s'.",
                        prefix, len(imminent), village.name,
                    )
                    continue

            action = Action(
                type=ActionType.SEND_CUSTOM_RAID,
                params={
                    "rally_slot": rally_slot,
                    "move_type": "2",  # rinforzo verso casa = rientro
                    "targets": [
                        {"x": rec.home_x, "y": rec.home_y, "troops": rec.troops}
                    ],
                },
                reason=(
                    f"Difesa: rientro {sum(rec.troops.values())} truppe "
                    f"verso '{rec.home_name}' ({rec.home_x}|{rec.home_y})"
                ),
            )
            result = await executor.execute(action, village_id=village.village_id)
            msg = str(result.message or "").lower()
            if result.success:
                logger.warning(
                    "%s Smart Recall eseguito: %s", prefix, result.message
                )
            elif "già a" in msg or "gia' a" in msg:
                # Il server risponde "le tue truppe sono gia' a <casa>":
                # il rientro e' gia' avvenuto -> record completato,
                # si rimuove invece di ritentare a ogni ciclo.
                logger.info(
                    "%s Smart Recall concluso: truppe gia' rientrate "
                    "(%s); record rimosso.",
                    prefix, result.message,
                )
                self._audit_event(
                    "TROOP_RECALL",
                    "SKIPPED",
                    f"Rientro verso '{rec.home_name}' gia' completato "
                    f"lato server: {result.message}",
                )
            else:
                remaining.append(rec)
                logger.warning(
                    "%s Smart Recall fallito: %s", prefix, result.message
                )
        if len(remaining) != len(self.recalls):
            self.recalls = remaining
            self._save()