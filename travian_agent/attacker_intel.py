"""Attacker Intelligence — profili degli attaccanti dai report difensivi.

L'agente legge i report di battaglia subiti (berichte.php, sezione in
cui il bersaglio e' un nostro villaggio) e costruisce per ogni
attaccante un profilo persistente: numero di attacchi, orari di
impatto, composizione tipica e stile d'attacco. Il profilo alimenta
poi la classificazione delle minacce del DefenseManager:

- attaccante noto per fake/scout -> allarme declassato;
- attaccante con storia di assedi/chiefing -> minaccia alta, si mantiene
  il protocollo completo (drain + dodge) anche per movimenti ambigui.

Persistenza: ``state/attacker_intel_<acc>.json`` via ``db.kv_write``
(pattern identico a WarStore/RadarStore), cosi' profili e report visti
sopravvivono ai riavvii e restano leggibili dal command center.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .config import BASE_DIR
from . import db

logger = logging.getLogger(__name__)

STATE_DIR = BASE_DIR / "state"

# Quante battaglie/sighting restano in memoria per profilo
_MAX_RECORDS = 50
# Report non riletti a dettaglio per piu' di 30 giorni possono essere
# dimenticati: il set dei report_id resta comunque bounded perche' i
# profili sono legati agli attaccanti.
_REPORT_ID_TTL = 45 * 86400.0

# Slot unita' T4.x (classi 'uN' nei report): 1-10 romani, 11-20 teutoni,
# 21-30 galli. Mirror del mapping di war.py.
_SIEGE_SLOTS = {7, 8, 17, 18, 27, 28}     # arieti + catapulte
_CHIEF_SLOTS = {9, 19, 29}                # senatore / comandante / capotribu'
_SCOUT_SLOTS = {4, 14, 23}                # equites legati / esploratore / battistrada
_SETTLER_SLOTS = {10, 20, 30}

# Stili riconosciuti (ordine di gravita' crescente sul fronte difesa)
STYLE_SCOUT = "scout"        # solo esploratori: ricognizione, nessun danno
STYLE_FAKE = "fake"          # poche unita' senza assedio: allarme/tappo
STYLE_RAID = "raid"          # saccheggio standard
STYLE_SIEGE = "siege"        # macchine d'assedio: danno strutturale
STYLE_CHIEFING = "chiefing"  # nobile a bordo: tentativo di conquista
STYLE_UNKNOWN = "unknown"

# Livelli di minaccia aggregati del profilo
THREAT_LOW = "low"
THREAT_MEDIUM = "medium"
THREAT_HIGH = "high"

_MIN_SAMPLES_FOR_DOWNGRADE = 3  # servono >= N battaglie per fidarsi del profilo


def _unit_slot(raw: str) -> int | None:
    """'u7'/'t7'/'7' -> 7; None se non numerico."""
    s = str(raw or "").strip().lower().lstrip("ut")
    try:
        return int(s)
    except ValueError:
        return None


def classify_attack(troops: dict | None, fake_troop_threshold: int = 5) -> str:
    """Classifica una singola ondata dalla composizione attaccante.

    ``troops`` e' il dict ``{uN: qty}`` letto nella sezione attaccante
    del report. Senza composizione leggibile non si puo' distinguere:
    ritorna 'unknown' (il chiamante decide il default).
    """
    if not troops:
        return STYLE_UNKNOWN
    slots = {
        _unit_slot(k): int(v or 0)
        for k, v in troops.items()
        if int(v or 0) > 0
    }
    slots = {k: v for k, v in slots.items() if k is not None}
    if not slots:
        return STYLE_UNKNOWN
    total = sum(slots.values())
    if any(s in _CHIEF_SLOTS for s in slots):
        return STYLE_CHIEFING
    if any(s in _SIEGE_SLOTS for s in slots):
        return STYLE_SIEGE
    if all(s in _SCOUT_SLOTS for s in slots):
        return STYLE_SCOUT
    if total <= int(fake_troop_threshold or 5):
        return STYLE_FAKE
    return STYLE_RAID


def _style_rank(style: str) -> int:
    order = {
        STYLE_UNKNOWN: 0,
        STYLE_SCOUT: 1,
        STYLE_FAKE: 1,
        STYLE_RAID: 2,
        STYLE_SIEGE: 3,
        STYLE_CHIEFING: 4,
    }
    return order.get(style, 0)


def compute_threat_level(profile: "AttackerProfile") -> str:
    """Livello di minaccia aggregato dallo storico del profilo."""
    records = profile.attacks or []
    sightings = profile.sightings or []
    if not records and not sightings:
        return THREAT_MEDIUM  # mai visto: prudenza

    styles = [str(r.get("style") or STYLE_UNKNOWN) for r in records]
    worst = max((_style_rank(s) for s in styles), default=0)
    n = len(records)

    # Chiefing o assedio osservato almeno una volta -> minaccia alta.
    if worst >= _style_rank(STYLE_SIEGE):
        return THREAT_HIGH
    # Molti raid ripetuti sui nostri villaggi -> assalitore regolare.
    if n >= 4 and sum(1 for s in styles if s == STYLE_RAID) >= math.ceil(n * 0.6):
        return THREAT_MEDIUM
    # Attenzione: STYLE_UNKNOWN (composizione attaccante non leggibile
    # dal report) NON e' prova di innocenza — contarlo come fake/scout
    # faceva declassare attacchi reali dopo 3 report illeggibili.
    if n >= _MIN_SAMPLES_FOR_DOWNGRADE and all(
        s in (STYLE_FAKE, STYLE_SCOUT) for s in styles
    ):
        return THREAT_LOW
    if n:
        return THREAT_MEDIUM
    # Solo avvistamenti live senza report: prudenza.
    return THREAT_MEDIUM


def profile_key(name: str = "", x: int | None = None, y: int | None = None) -> str:
    """Chiave stabile del profilo: coordinate se note, altrimenti nome."""
    if x is not None and y is not None:
        return f"{int(x)}_{int(y)}"
    n = (name or "").strip().lower()
    return f"name_{n}" if n else "unknown"


@dataclass
class AttackerProfile:
    """Storico di un attaccante (villaggio nemico d'origine)."""

    key: str
    name: str = ""
    x: int | None = None
    y: int | None = None
    attacks: list[dict] = field(default_factory=list)
    sightings: list[dict] = field(default_factory=list)
    hourly: dict[str, int] = field(default_factory=dict)  # ora impatto -> count
    style: str = STYLE_UNKNOWN
    threat_level: str = THREAT_MEDIUM
    first_seen: float = 0.0
    last_seen: float = 0.0

    def recompute(self) -> None:
        """Ricalcola stile dominante e livello di minaccia."""
        counts = Counter(
            str(r.get("style") or STYLE_UNKNOWN) for r in self.attacks
        )
        if counts:
            # Stile dominante pesato sulla gravita': una singola wave di
            # chiefing vale piu' di dieci fake.
            self.style = max(
                counts,
                key=lambda s: (_style_rank(s), counts[s]),
            )
        self.threat_level = compute_threat_level(self)

    def summary(self) -> dict:
        """Vista compatta per dashboard/audit."""
        return {
            "key": self.key,
            "name": self.name,
            "x": self.x,
            "y": self.y,
            "attacks": len(self.attacks),
            "sightings": len(self.sightings),
            "style": self.style,
            "threat_level": self.threat_level,
            "last_seen": self.last_seen,
            "hourly": dict(self.hourly),
        }


@dataclass
class AttackerIntelStore:
    """Persistenza dei profili attaccanti per account."""

    account_id: str
    state_path: Path | None = None
    profiles: dict[str, AttackerProfile] = field(default_factory=dict)
    seen_reports: dict[str, float] = field(default_factory=dict)  # id -> ts
    reports_scanned_ts: float = 0.0
    # Diagnostica ultima scansione (righe lette, match, dettagli):
    # popolata dall'orchestrator da observer.last_defense_scan.
    last_scan_diag: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._kv_key: str | None = None
        if self.state_path is None:
            safe = "".join(
                c if c.isalnum() or c in "._-" else "_" for c in self.account_id
            )
            self._kv_key = f"attacker_intel_{safe}.json"
            self.state_path = STATE_DIR / self._kv_key
        self._load()

    # ------------------------------------------------------------------
    # Persistenza
    # ------------------------------------------------------------------
    def _load(self) -> None:
        try:
            data = None
            if self._kv_key is not None:
                text = db.kv_read(self._kv_key)
                data = json.loads(text) if text else None
            elif self.state_path and self.state_path.exists():
                data = json.loads(
                    self.state_path.read_text(encoding="utf-8-sig")
                )
            if not isinstance(data, dict):
                return
            for key, raw in (data.get("profiles") or {}).items():
                if not isinstance(raw, dict):
                    continue
                p = AttackerProfile(key=str(key))
                p.name = str(raw.get("name") or "")
                p.x = raw.get("x")
                p.y = raw.get("y")
                p.attacks = list(raw.get("attacks") or [])[-_MAX_RECORDS:]
                p.sightings = list(raw.get("sightings") or [])[-_MAX_RECORDS:]
                p.hourly = dict(raw.get("hourly") or {})
                p.first_seen = float(raw.get("first_seen") or 0.0)
                p.last_seen = float(raw.get("last_seen") or 0.0)
                p.recompute()
                self.profiles[str(key)] = p
            self.seen_reports = {
                str(k): float(v)
                for k, v in (data.get("seen_reports") or {}).items()
            }
            self.reports_scanned_ts = float(
                data.get("reports_scanned_ts") or 0.0
            )
            diag = data.get("last_scan_diag")
            if isinstance(diag, dict):
                self.last_scan_diag = diag
        except Exception:  # noqa: BLE001
            logger.debug("Lettura attacker intel fallita", exc_info=True)

    def _save(self) -> None:
        try:
            payload = json.dumps(
                {
                    "profiles": {
                        k: {
                            "name": p.name,
                            "x": p.x,
                            "y": p.y,
                            "attacks": p.attacks,
                            "sightings": p.sightings,
                            "hourly": p.hourly,
                            "first_seen": p.first_seen,
                            "last_seen": p.last_seen,
                        }
                        for k, p in self.profiles.items()
                    },
                    "seen_reports": self.seen_reports,
                    "reports_scanned_ts": self.reports_scanned_ts,
                    "last_scan_diag": self.last_scan_diag,
                },
                indent=2,
                ensure_ascii=False,
            )
            if self._kv_key is not None:
                db.kv_write(self._kv_key, payload)
                return
            assert self.state_path is not None
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(payload, encoding="utf-8")
        except Exception:  # noqa: BLE001
            logger.debug("Salvataggio attacker intel fallito", exc_info=True)

    # ------------------------------------------------------------------
    # Query
    # ------------------------------------------------------------------
    def profile_for(
        self,
        attacker: str = "",
        x: int | None = None,
        y: int | None = None,
    ) -> AttackerProfile | None:
        """Profilo noto per nome o coordinate dell'attaccante."""
        key = profile_key(attacker, x, y)
        p = self.profiles.get(key)
        if p is not None:
            return p
        # Fallback: match per nome se la chiave coord non esiste.
        name = (attacker or "").strip().lower()
        if name:
            for cand in self.profiles.values():
                if cand.name.strip().lower() == name:
                    return cand
        return None

    def unseen_report_ids(self, report_ids: list[str]) -> list[str]:
        """Sottoinsieme di id report non ancora elaborati."""
        return [rid for rid in report_ids if rid not in self.seen_reports]

    def summaries(self) -> list[dict]:
        return [p.summary() for p in self.profiles.values()]

    # ------------------------------------------------------------------
    # Mutazioni
    # ------------------------------------------------------------------
    def record_sighting(
        self,
        *,
        attacker: str = "",
        x: int | None = None,
        y: int | None = None,
        movement_type: str = "attack",
        target_village: str = "",
        arrival_ts: float = 0.0,
        now: float | None = None,
    ) -> AttackerProfile:
        """Registra un movimento ostile live (panoramica rally).

        Dedup per (origine, arrival_ts ±60s): lo stesso vettore osservato
        a cicli consecutivi conta una sola volta.
        """
        now = float(now if now is not None else time.time())
        p = self._get_or_create(attacker, x, y, now)
        arr = float(arrival_ts or 0.0)
        dup = any(
            abs(float(s.get("arrival_ts") or 0.0) - arr) <= 60.0
            and str(s.get("type") or "") == str(movement_type or "")
            for s in p.sightings
        )
        if not dup:
            p.sightings.append(
                {
                    "ts": now,
                    "type": str(movement_type or "attack"),
                    "target_village": str(target_village or ""),
                    "arrival_ts": arr,
                }
            )
            p.sightings = p.sightings[-_MAX_RECORDS:]
        p.last_seen = now
        p.recompute()
        self._save()
        return p

    def process_defense_reports(
        self,
        reports: list[dict],
        *,
        fake_troop_threshold: int = 5,
        now: float | None = None,
    ) -> int:
        """Ingest di report difensivi gia' parsati dal sensore.

        Ogni report atteso: {report_id, attacker, attacker_x, attacker_y,
        target_name, attacker_troops, attacker_losses, defender_losses,
        loot, ts}. Ritorna quanti report NUOVI sono stati registrati.
        """
        now = float(now if now is not None else time.time())
        added = 0
        for rep in reports or []:
            if not isinstance(rep, dict):
                continue
            rid = str(rep.get("report_id") or "")
            if not rid or rid in self.seen_reports:
                continue
            troops = {
                str(k): int(v or 0)
                for k, v in (rep.get("attacker_troops") or {}).items()
            }
            style = str(rep.get("style") or "") or classify_attack(
                troops, fake_troop_threshold
            )
            ts = float(rep.get("ts") or now)
            p = self._get_or_create(
                str(rep.get("attacker") or ""),
                rep.get("attacker_x"),
                rep.get("attacker_y"),
                ts,
            )
            p.attacks.append(
                {
                    "ts": ts,
                    "report_id": rid,
                    "target_village": str(rep.get("target_name") or ""),
                    "troops": troops,
                    "attacker_losses": int(
                        rep.get("attacker_losses_total") or 0
                    ),
                    "defender_losses": int(
                        rep.get("defender_losses_total") or 0
                    ),
                    "loot": dict(rep.get("loot") or {}),
                    "style": style,
                }
            )
            p.attacks = p.attacks[-_MAX_RECORDS:]
            hour = time.strftime("%H", time.localtime(ts))
            p.hourly[hour] = int(p.hourly.get(hour, 0)) + 1
            p.last_seen = max(p.last_seen, ts)
            p.recompute()
            # Il TTL dei report_id decorre da quando il report e' stato
            # ingerito, non dal timestamp di battaglia (un report di una
            # battaglia vecchia resta comunque deduplicato).
            self.seen_reports[rid] = now
            added += 1
        if added:
            self._prune_seen(now)
            logger.info(
                "[intel] %d nuovi report difensivi registrati (%d profili)",
                added, len(self.profiles),
            )
        self.reports_scanned_ts = now
        # Salva sempre: anche una scansione a vuoto aggiorna
        # reports_scanned_ts, esposto via /api/intel come prova che il
        # modulo sta effettivamente leggendo berichte.php.
        self._save()
        return added

    # ------------------------------------------------------------------
    # Interni
    # ------------------------------------------------------------------
    def _get_or_create(
        self,
        attacker: str,
        x: int | None,
        y: int | None,
        ts: float,
    ) -> AttackerProfile:
        key = profile_key(attacker, x, y)
        p = self.profiles.get(key)
        if p is None:
            # Migrazione: profilo 'name_...' esistente con stesso nome ->
            # promuovi a chiave coordinate.
            p = self.profile_for(attacker, x, y)
            if p is not None and p.key != key:
                self.profiles.pop(p.key, None)
                p.key = key
                self.profiles[key] = p
        if p is None:
            p = AttackerProfile(key=key, first_seen=ts)
            self.profiles[key] = p
        if attacker and not p.name:
            p.name = str(attacker)
        if p.x is None and x is not None:
            p.x = x
        if p.y is None and y is not None:
            p.y = y
        return p

    def _prune_seen(self, now: float) -> None:
        stale = [
            rid
            for rid, ts in self.seen_reports.items()
            if now - float(ts or 0.0) > _REPORT_ID_TTL
        ]
        for rid in stale:
            del self.seen_reports[rid]
