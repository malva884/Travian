"""Modelli dati scambiati tra sensori, cervello ed esecutore."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum


class ResourceType(str, Enum):
    WOOD = "wood"
    CLAY = "clay"
    IRON = "iron"
    CROP = "crop"


# ---------------------------------------------------------------------------
# Sanitizzazione centralizzata dei tipi — SOLO per il layer di parsing
# (sensors / scout): converte output DOM/JS grezzi in numeri senza mai
# lanciare eccezioni. I consumer decisionali NON devono usarli per
# mascherare 'dato non letto': li' il None semantico va preservato.
# ---------------------------------------------------------------------------


def safe_int(value: object, default: int = 0) -> int:
    """int() difensivo: default su None/NaN/stringhe non numeriche."""
    try:
        f = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    if f != f:  # NaN
        return default
    return int(f)


def safe_int_opt(value: object) -> int | None:
    """Come ``safe_int`` ma ritorna None se il valore non e' numerico."""
    try:
        f = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if f != f:
        return None
    return int(f)


def safe_float(value: object, default: float = 0.0) -> float:
    """float() difensivo: default su None/NaN/stringhe non numeriche."""
    try:
        f = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    if f != f:
        return default
    return f


@dataclass
class Resources:
    """Scorte attuali e capacita' dei magazzini (0 = dato non letto)."""

    wood: int = 0
    clay: int = 0
    iron: int = 0
    crop: int = 0
    warehouse_capacity: int = 0
    granary_capacity: int = 0
    # Produzione oraria, se il parser riesce a leggerla
    production_per_hour: dict[ResourceType, int] = field(default_factory=dict)
    # Bilancio netto del grano (produzione - upkeep truppe) da production.php;
    # None = non letto / non disponibile (la produzione lorda NON e' il netto).
    crop_balance: int | None = None

    def amount(self, res_type: ResourceType) -> int:
        return getattr(self, res_type.value)

    def capacity(self, res_type: ResourceType) -> int:
        return (
            self.granary_capacity
            if res_type is ResourceType.CROP
            else self.warehouse_capacity
        )

    def scarcest(self) -> ResourceType:
        """Risorsa piu' scarsa in rapporto alla capacita' del magazzino."""
        ratios: dict[ResourceType, float] = {}
        for rt in ResourceType:
            cap = self.capacity(rt) or 1
            ratios[rt] = self.amount(rt) / cap
        return min(ratios, key=ratios.get)


class VillageRole(str, Enum):
    """Profilo strategico del villaggio (VillageBrain, architettura macro/micro)."""

    HAMMER = "hammer"            # offensivo: caserma/scuderia/officina, truppe d'attacco
    DEFENSIVE = "defensive"      # scudo: caserma, residenza, mura, truppe difensive
    CROPLOG = "croplog"          # capitale croplog: focus grano, accetta surplus
    FEEDER = "feeder"            # economico: mercato, spedisce surplus ai target
    CHIEFING = "chiefing"        # espansione/nobili: accademia, residenza/palazzo, municipio
    EARLY_CROPPER_FOUNDER = "early_cropper_founder"  # pioniere 15c: avvio rapido + coloni
    STANDARD = "standard"        # nessun profilo: comportamento bilanciato

    @classmethod
    def parse(cls, value: str | None) -> "VillageRole":
        """Mappa una stringa config in un ruolo; alias inclusi."""
        normalized = (value or "").strip().lower()
        aliases = {
            "capital": cls.CROPLOG,
            "croplog_capital": cls.CROPLOG,
            "cropper": cls.CROPLOG,
            "defence": cls.DEFENSIVE,
            "shield": cls.DEFENSIVE,
            "anvil": cls.DEFENSIVE,
            "economy": cls.FEEDER,
            "expansion": cls.CHIEFING,
            "reclaim": cls.CHIEFING,
            "noble": cls.CHIEFING,
            "founder": cls.EARLY_CROPPER_FOUNDER,
            "pioneer": cls.EARLY_CROPPER_FOUNDER,
            "early_cropper": cls.EARLY_CROPPER_FOUNDER,
        }
        if normalized in aliases:
            return aliases[normalized]
        try:
            return cls(normalized)
        except ValueError:
            return cls.STANDARD


# Nomi unità delle tre tribù (t1-t10 Romani, t11-t20 Teutoni, t21-t30 Galli)
# Nomi ufficiali delle unità delle tre tribù in italiano (t1-t10 Romani, t11-t20 Teutoni, t21-t30 Galli)
STATIC_TROOP_LABELS: dict[str, str] = {
    # --- ROMANI (t1 - t10) ---
    "t1": "Legionario",
    "t2": "Pretoriano",
    "t3": "Imperiano",
    "t4": "Equites Legatus",
    "t5": "Equites Imperatoris",
    "t6": "Equites Caesaris",
    "t7": "Ariete",
    "t8": "Catapulta da fuoco",
    "t9": "Senatore",
    "t10": "Colono",

    # --- TEUTONI (t11 - t20) ---
    "t11": "Mazziere",
    "t12": "Lanciere",
    "t13": "Guerriero con l'ascia",
    "t14": "Spia",
    "t15": "Paladino",
    "t16": "Cavaliere Teutonico",
    "t17": "Ariete",
    "t18": "Catapulta",
    "t19": "Capotribù",
    "t20": "Colono",

    # --- GALLI (t21 - t30) ---
    "t21": "Falange",
    "t22": "Spadaccino",
    "t23": "Tracciatore",
    "t24": "Fulmine di Teutates",
    "t25": "Cavaliere Druido",
    "t26": "Eduano",
    "t27": "Ariete",
    "t28": "Trabucco",
    "t29": "Comandante",
    "t30": "Colono",
}


# Livello Accademia (gid 22) richiesto per ricercare ciascuna unita' T4.x.
# Le unita' assenti dalla tabella NON richiedono ricerca: truppa base di
# tribu' (t1/t11/t21, sbloccata di default) e coloni (t10/t20/t30, sempre
# addestrabili in Residenza/Palazzo). La pagina dell'Accademia resta
# l'autorita' finale: il flag 'ricercabile' letto dal DOM prevale sempre
# sui valori della tabella, usata solo per motivare i skip del planner.
UNIT_ACADEMY_LEVELS: dict[str, int] = {
    # --- ROMANI ---
    "t2": 1,    # Pretoriano
    "t3": 5,    # Imperiano
    "t4": 5,    # Equites Legatus
    "t5": 5,    # Equites Imperatoris
    "t6": 15,   # Equites Caesaris
    "t7": 10,   # Ariete
    "t8": 15,   # Catapulta da fuoco
    "t9": 20,   # Senatore
    # --- TEUTONI ---
    "t12": 1,   # Lanciere
    "t13": 3,   # Guerriero con l'ascia
    "t14": 1,   # Spia
    "t15": 15,  # Paladino
    "t16": 15,  # Cavaliere Teutonico
    "t17": 10,  # Ariete
    "t18": 15,  # Catapulta
    "t19": 20,  # Capotribu'
    # --- GALLI ---
    "t22": 1,   # Spadaccino
    "t23": 1,   # Tracciatore
    "t24": 5,   # Fulmine di Teutates
    "t25": 5,   # Cavaliere Druido
    "t26": 15,  # Eduano
    "t27": 10,  # Ariete
    "t28": 15,  # Trabucco
    "t29": 20,  # Comandante
}


# gid degli edifici Travian rilevanti per la logica di storage
GID_EMPTY = 0       # area di costruzione vuota (dorf2)
GID_WAREHOUSE = 10  # magazzino (legno/argilla/ferro)
GID_GRANARY = 11    # granaio (grano)
GID_RALLY_POINT = 16  # punto di raduno (raid, farm list, movimenti truppe)
GID_MARKETPLACE = 17  # mercato (invio risorse ad altri villaggi)
GID_BARRACKS = 19     # caserma (addestramento fanteria)
GID_STABLE = 20       # scuderia (addestramento cavalleria)
GID_WORKSHOP = 21     # officina (arieti/catapulte)
GID_RESIDENCE = 25    # residenza (coloni, punti cultura)
GID_PALACE = 26       # palazzo (coloni, punti cultura, capitale)


@dataclass
class Field:
    """Uno slot del villaggio (risorsa in dorf1, edificio in dorf2)."""

    slot_id: int
    name: str
    level: int
    resource_type: ResourceType | None = None
    gid: int = -1  # tipo edificio Travian (dorf2), -1 = non letto

    @property
    def is_resource_field(self) -> bool:
        return self.slot_id <= 18

    @property
    def is_empty_site(self) -> bool:
        """Area di costruzione vuota nel dorf2.

        gid 0 = classe g0 (vuoto esplicito); gid -1 con level 0 = slot
        vuoto il cui markup non espone la classe gid. Un gid -1 con
        level > 0 e' invece un edificio occupato con gid non letto
        (segnalato da check_state_health): NON va trattato come libero
        o il brain proporrebbe costruzioni su slot gia' edificati.
        """
        return (
            not self.is_resource_field
            and self.gid in (GID_EMPTY, -1)
            and self.level <= 0
        )


@dataclass
class BuildQueueItem:
    name: str = ""
    level: int = 0
    remaining_seconds: int = 0
    is_resource_field: bool = False
    slot_id: int = 0  # slot dorf1/dorf2 da build.php?id=N, 0 = non letto
    gid: int = 0  # gid dell'edificio in coda (1-4 campi, >=5 dorf2), 0 = non letto


@dataclass
class Village:
    """Un villaggio dell'account (estratto dalla barra laterale)."""

    name: str
    url: str = ""
    village_id: int = 0  # parametro newdid estratto dall'URL
    is_active: bool = False
    role: str = "standard"  # capital|croplog|standard (da accounts.json)
    x: int | None = None  # coordinate mappa, se note
    y: int | None = None


@dataclass
class GameState:
    """Fotografia del mondo di gioco prodotta dai sensori."""

    resources: Resources = field(default_factory=Resources)
    fields: list[Field] = field(default_factory=list)
    build_queue: list[BuildQueueItem] = field(default_factory=list)
    incoming_attacks: int = 0
    # Movimenti truppe dalla Piazza d'Armi (radar telemetria):
    # dettaglio con tipo, countdown all'impatto e controparte.
    incoming_moves: list["IncomingAttack"] = field(default_factory=list)
    outgoing_moves: list["IncomingAttack"] = field(default_factory=list)
    village_name: str = ""
    village_id: int = 0  # newdid del villaggio attivo durante la lettura
    # snapshot risorse/capacita' degli altri villaggi (nome -> Resources)
    peer_villages: dict[str, Resources] = field(default_factory=dict)
    # Modulo espansione: punti cultura e coloni del villaggio corrente
    culture_points: int = 0          # CP attuali letti in residenza/palazzo
    culture_points_required: int = 0  # CP richiesti per il prossimo villaggio
    culture_points_daily: int = 0    # produzione PC giornaliera dell'account
    settlers_home: int = 0           # coloni pronti nel villaggio
    # Modulo farming: truppe attualmente a casa (alias normalizzato -> qta)
    troops_home: dict[str, int] = field(default_factory=dict)
    # Modulo espansione: villaggio founder in deficit coloni — il routing
    # delle risorse (feeder + overflow magazzini) gli da' priorita'.
    feed_target: str = ""
    # Anti-Raid (Depositi Segreti multipli): pressione raid rilevata
    # dall'orchestrator (attacchi attivi / storico recente nel registro
    # difesa / villaggio singolo gia' colpito) — attiva la regola dei
    # Nascondigli del builder.
    under_raid_pressure: bool = False
    # True se l'account ha un solo villaggio: alza il tetto auto dei
    # Nascondigli (nessuna destinazione di fuga via mercato).
    single_village: bool = False
    # Attaccanti teutoni rilevati (forano il 20% del deposito ->
    # capacita' effettiva x0.8). I report attuali non espongono la
    # tribu' nemica: resta False finche' il sensore non la fornisce.
    teuton_raiders: bool = False
    timestamp: float = field(default_factory=time.time)

    def resource_fields(self) -> list[Field]:
        return [f for f in self.fields if f.is_resource_field]

    def interior_fields(self) -> list[Field]:
        """Edifici interni del dorf2 (slot 19-40)."""
        return [f for f in self.fields if not f.is_resource_field]

    def resource_queue(self) -> list[BuildQueueItem]:
        """Costruzioni in corso di campi risorsa (dorf1)."""
        return [item for item in self.build_queue if item.is_resource_field]

    def interior_queue(self) -> list[BuildQueueItem]:
        """Costruzioni in corso di edifici interni (dorf2)."""
        return [item for item in self.build_queue if not item.is_resource_field]

    def free_warehouse(self) -> int:
        """Spazio libero nel magazzino (legno/argilla/ferro)."""
        cap = self.resources.warehouse_capacity
        if cap <= 0:
            return 0
        return max(0, cap - max(self.resources.wood, self.resources.clay, self.resources.iron))

    def free_granary(self) -> int:
        """Spazio libero nel granaio (grano)."""
        cap = self.resources.granary_capacity
        if cap <= 0:
            return 0
        return max(0, cap - self.resources.crop)


class ActionType(str, Enum):
    WAIT = "wait"
    UPGRADE_FIELD = "upgrade_field"
    SEND_RESOURCES = "send_resources"  # invio risorse ad un altro villaggio
    TRAIN_TROOPS = "train_troops"      # addestramento truppe
    TRAIN_SETTLERS = "train_settlers"  # addestramento coloni in Residenza/Palazzo
    CLAIM_VIDEO_BONUS = "claim_video_bonus"  # riscatto bonus +15% per 8 ore (video ad)
    SEND_RAID = "send_raid"          # invio raid da farm list (Punto di Raduno)
    SEND_CUSTOM_RAID = "send_custom_raid"  # invio raid dinamico a coordinate libere (AI Scout Brain)
    SEND_SCOUT = "send_scout"          # missione di spionaggio (esploratori) pre-raid
    UPGRADE_UNITS = "upgrade_units"  # potenziamento unita' in Fucina (smithy_auto_upgrade)
    RESEARCH_UNIT = "research_unit"  # ricerca unita' in Accademia (gid 22)
    FOUND_VILLAGE = "found_village"  # fondazione nuovo villaggio via mappa
    START_CELEBRATION = "start_celebration"  # festa al Municipio (punti cultura)
    ALERT = "alert"          # es. attacco in arrivo: notifica senza agire
    LOGIN = "login"
    NOOP = "noop"


@dataclass
class IncomingAttack:
    """Un movimento di truppe ostile in arrivo, letto dalla Piazza d'Armi.

    In T4.x la composizione nemica e' quasi sempre nascosta ('?'): il
    conteggio truppe resta 0 (sconosciuto) e la classificazione fake
    si basa sul tipo di movimento e su eventuali truppe leggibili.
    """

    movement_type: str = "attack"  # attack|raid|scout|reinforce|unknown
    seconds_remaining: int = 0     # countdown all'impatto
    troop_count: int = 0           # 0 = composizione nemica sconosciuta
    arrival_ts: float = 0.0        # epoch previsto di impatto
    attacker: str = ""             # nome attaccante/origine, se leggibile
    label: str = ""                # testo grezzo della riga (debug)
    # Coordinate della controparte lette dalla riga movimento (link
    # karte.php?x=..&y=.. o testo '(x|y)'): origine attaccante per gli
    # 'in', destinazione per gli 'out'. None = non leggibile (radar
    # proietta il vettore dal bordo esterno).
    counterpart_x: int | None = None
    counterpart_y: int | None = None

    def is_likely_fake(self, troop_threshold: int = 5) -> bool:
        """True se l'allarme e' probabilmente un fake/basso rischio.

        - rinforzi in arrivo: mai una minaccia;
        - movimento riconosciuto come scouting;
        - truppe visibili in numero esiguo (es. esploratore singolo).
        Se la composizione e' sconosciuta (troop_count == 0) NON si puo'
        escludere la minaccia: meglio trattare come reale.
        """
        if self.movement_type == "reinforce":
            return True
        if self.movement_type == "scout":
            return True
        if 0 < self.troop_count <= troop_threshold:
            return True
        return False

    @property
    def is_threat(self) -> bool:
        """True se il movimento puo' essere ostile (attacco/raid/ignoto).

        ``unknown`` conta solo con una controparte identificabile
        (nome attaccante o coordinate): le righe artefatto del parser
        fallback — orologio server, card evento — hanno un countdown
        ma nessuna sorgente e non devono alzare l'allarme.
        """
        if self.movement_type in ("attack", "raid"):
            return True
        if self.movement_type == "unknown":
            return bool(
                (self.attacker or "").strip()
                or self.counterpart_x is not None
            )
        return False


@dataclass
class ScoutTarget:
    """Target di saccheggio rilevato dal radar mappa o storico report."""

    x: int
    y: int
    village_name: str = ""
    player_name: str = ""
    alliance: str = ""
    population: int = 0
    distance: float = 0.0
    is_oasis: bool = False
    last_loot_ratio: float = 1.0  # 1.0 = pieno (100%), 0.0 = vuoto
    last_scout_ts: float = 0.0
    losses_recorded: int = 0
    enemy_units: int = 0
    is_blacklisted: bool = False
    blacklist_until: float = 0.0
    notes: str = ""


@dataclass
class AccountPowerAssessment:
    """Valutazione globale della potenza dell'intero account (macro-strategia)."""

    military_power: int = 0
    total_troops: dict[str, int] = field(default_factory=dict)
    net_crop_production: int = 0
    total_hourly_production: dict[str, int] = field(default_factory=dict)
    total_resources: dict[str, int] = field(default_factory=dict)
    total_capacity: dict[str, int] = field(default_factory=dict)
    storage_saturation_pct: float = 0.0
    ready_for_expansion: bool = False
    village_summaries: list[dict] = field(default_factory=list)
    timestamp: float = field(default_factory=time.time)


@dataclass
class Action:
    type: ActionType
    params: dict = field(default_factory=dict)
    reason: str = ""


@dataclass
class ActionResult:
    success: bool
    message: str = ""
    # Dati strutturati opzionali (es. anti-ghost raid: coordinate per
    # cui il browser ha confermato visivamente l'invio truppe).
    data: dict = field(default_factory=dict)


@dataclass
class PriorityQueueItem:
    """Elemento della Coda Prioritaria Edifici."""

    gid: int = 0
    key: str = ""
    slot_id: int | None = None
    target_level: int = 0
    priority: int = 1
    allow_duplicate_building: bool = False
    id: str = ""
    status: str = "PENDING"  # PENDING, IN_PROGRESS, COMPLETED, INVALID_SLOT_OCCUPIED, NO_FREE_SLOTS

    @classmethod
    def from_dict(cls, data: dict | "PriorityQueueItem" | str) -> "PriorityQueueItem":
        if isinstance(data, PriorityQueueItem):
            return data
        if not isinstance(data, dict):
            return cls(key=str(data))
        raw_slot = data.get("slot_id") if "slot_id" in data else data.get("slot")
        slot_id = None
        if raw_slot is not None:
            try:
                slot_id = int(raw_slot)
                if slot_id <= 0:
                    slot_id = None
            except (ValueError, TypeError):
                slot_id = None
        raw_target = (
            data.get("target_level")
            if "target_level" in data
            else data.get("target")
        )
        target_level = 0
        if raw_target is not None:
            try:
                target_level = max(0, int(raw_target))
            except (ValueError, TypeError):
                target_level = 0
        raw_prio = data.get("priority", 1)
        try:
            priority = int(raw_prio or 1)
        except (ValueError, TypeError):
            priority = 1
        raw_gid = data.get("gid", 0)
        try:
            gid = int(raw_gid or 0)
        except (ValueError, TypeError):
            gid = 0
        return cls(
            gid=gid,
            key=str(data.get("key", "") or ""),
            slot_id=slot_id,
            target_level=target_level,
            priority=priority,
            allow_duplicate_building=bool(
                data.get("allow_duplicate_building", False)
            ),
            id=str(data.get("id", "") or ""),
            status=str(data.get("status", "PENDING") or "PENDING"),
        )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "gid": self.gid,
            "key": self.key,
            "slot_id": self.slot_id,
            "target_level": self.target_level,
            "priority": self.priority,
            "allow_duplicate_building": self.allow_duplicate_building,
            "status": self.status,
        }

