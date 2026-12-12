"""Configurazione dell'agente, caricata da variabili d'ambiente / file .env."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv(*args, **kwargs):  # type: ignore
        return None

BASE_DIR = Path(__file__).resolve().parent.parent

# Percorso di accounts.json:
# 1. override esplicito via env ACCOUNTS_FILE (es. deploy personalizzati)
# 2. root del progetto, se il file esiste gia' (back-compat setup locale)
# 3. state/accounts.json (default: state/ e' il volume persistente su Docker/Coolify)
if os.getenv("ACCOUNTS_FILE"):
    ACCOUNTS_FILE = Path(os.environ["ACCOUNTS_FILE"])
elif (BASE_DIR / "accounts.json").exists():
    ACCOUNTS_FILE = BASE_DIR / "accounts.json"
else:
    ACCOUNTS_FILE = BASE_DIR / "state" / "accounts.json"


def _slugify(text: str) -> str:
    cleaned = re.sub(r"[^\w\-_.]", "_", text)
    return cleaned.strip("_") or "default"


@dataclass
class VillageConfig:
    """Profilo strategico di un villaggio (Sprint 1, architettura macro/micro).

    Chiave nel dict Settings.villages: newdid (stringa) oppure nome villaggio.
    """

    name: str = ""
    role: str = "standard"          # hammer|defensive|croplog|feeder|standard
    target_village: str = ""        # chiave del villaggio che riceve il surplus (feeder)
    # Destinatari multipli del surplus feeder (ordine = priorita').
    # Se valorizzata prevale su target_village; il campo singolo resta
    # il back-compat per i file di config precedenti.
    target_villages: list[str] = field(default_factory=list)
    allowed_units: list[str] = field(default_factory=list)
    priority_units: list[str] = field(default_factory=list)
    # Priorita' edifici (Sprint 3+): stringhe legacy oppure step
    # {"key"|"gid": ..., "target_level": int} (Advanced Queue & Priority).
    # DEPRECATO: conservato per retrocompatibilita' col parsing legacy.
    building_focus: list = field(default_factory=list)
    # Advanced Queue & Priority Builder (v2.0): piano ordinato a step
    # {"key"|"gid": ..., "target_level": int, "priority": int} — il
    # planner itera per priorita' crescente e passa allo step N+1 quando
    # tutti i target dello step N sono raggiunti.
    building_queue_plan: list = field(default_factory=list)
    # Focus Manuale on/off: False ignora la coda senza cancellarla —
    # il bot torna a ruolo/economia finche' non viene riattivato.
    building_focus_enabled: bool = True
    # New Village Bootstrap (v2.0): villaggio appena fondato — il builder
    # esegue la sequenza startup (storage/main/campi/mercato/rally) prima
    # di passare al ruolo assegnato; il flag si auto-disattiva a soglie
    # raggiunte.
    is_bootstrap: bool = False
    # Reclaim & Chiefing: questo villaggio e' l'origine del treno di
    # riconquista — il builder priorizza Accademia (ricerca nobile) e
    # Residenza/Palazzo (slot conquista) prima di focus e ruolo.
    is_reclaim_source: bool = False
    farm_enabled: bool = True       # include questo villaggio nei cicli di raid
    farm_unit: str = ""             # unita' da saccheggio (vuoto = truppe leggere auto)
    # Custom Farm Target: unita' inviate per ogni raid mirato
    # (0 = auto: distribuisce i raider disponibili sui target approvati)
    farm_unit_qty: int = 0
    market_slot: int = 0            # slot dorf2 del Mercato (0 = auto-detect via gid=17)
    x: int | None = None            # coordinata X del villaggio
    y: int | None = None            # coordinata Y del villaggio
    # Grain Safety Net: margine netto grano minimo (unita'/ora).
    # 0 = eredita la soglia globale dell'account.
    min_net_crop_threshold: float = 0.0
    defense_enabled: bool = True    # include questo villaggio nella reazione anti-attacco
    # Smart Troop Replenishment: obiettivo numerico per unita' (chiave 'tN'
    # o nome unita'). deficit = target - (truppe a casa + truppe in coda).
    troop_targets: dict[str, int] = field(default_factory=dict)
    # Smart Role-Based Presets: un template di ruolo e' stato applicato
    # alla coda edifici/truppe di questo villaggio.
    preset_applied: bool = False
    # True = l'utente ha personalizzato la coda o i target dopo il preset:
    # i cicli successivi rispettano le personalizzazioni.
    custom_modified: bool = False
    # Preset Smart Troop Replenishment (schema spec: chiavi
    # '*_target' -> qty, risolte a runtime per tribu').
    troop_replenishment_preset: dict = field(default_factory=dict)
    # Automazione Fucina (ruoli militari): {"enabled", "target_level",
    # "priority_units"} — priority_units come slot astratti o chiavi tN.
    smithy_auto_upgrade: dict = field(default_factory=dict)
    # Anti-Raid (Depositi Segreti multipli): tetto massimo di
    # Nascondigli (gid 23) costruibili quando il villaggio e' sotto
    # pressione raid. 0 = auto (3 per villaggio singolo o ruolo
    # early_cropper_founder, 2 per gli altri ruoli).
    max_crannies: int = 0
    # Pesi risorsa per il selettore campi dorf1 (Strategy Compiler):
    # {"wood","clay","iron","crop"} float > 0 — il campo da uppare e'
    # scelto minimizzando (riempimento/peso); vuoto = risorsa piu' scarsa.
    resource_weights: dict = field(default_factory=dict)
    # Reclaim & Chiefing: coordinate dell'insediamento da riconquistare
    # con il treno reclaim (None = non impostato).
    reclaim_village_x: int | None = None
    reclaim_village_y: int | None = None
    # Riserva risorse: quantita' minima per tipo da non spendere/spedire
    # (0 = nessuna riserva, spec Impostazioni Avanzate Villaggio).
    # 0<x<1 = frazione della capienza storage (es. 0.25 = 25%);
    # x>=1 = quantita' assoluta per risorsa.
    resource_keep: float = 0.0
    feed_requested_resources: list[str] | None = None

    def __post_init__(self) -> None:
        if not self.priority_units and self.allowed_units:
            self.priority_units = list(self.allowed_units)
        elif not self.allowed_units and self.priority_units:
            self.allowed_units = list(self.priority_units)
        # Coda edilizia unificata: building_queue_plan e' la fonte
        # primaria; se vuota si ripiega sul legacy building_focus.
        # I due campi vengono riallineati in uscita cosi' i consumer
        # legacy (focus) e nuovi (plan) leggono sempre lo stesso piano.
        if not self.building_queue_plan and self.building_focus:
            self.building_queue_plan = list(self.building_focus)
        elif not self.building_focus and self.building_queue_plan:
            self.building_focus = list(self.building_queue_plan)


@dataclass
class ExpansionTarget:
    """Coordinate di un tile candidate alla fondazione di un villaggio."""

    x: int = 0
    y: int = 0
    note: str = ""


@dataclass
class ExpansionConfig:
    """Modulo espansione autonoma: fondazione di nuovi insediamenti."""

    auto_expand: bool = False
    founder_village: str = ""        # nome/newdid del villaggio fondatore (vuoto = auto)
    expansion_slot: int = 0          # slot dorf2 Residenza/Palazzo (26/31/32; 0 = auto)
    target_slots: list[ExpansionTarget] = field(default_factory=list)
    crop_min: int = 9                # campi grano minimi richiesti sul tile (9c/15c)
    min_culture_margin: int = 0      # margine CP richiesto oltre la soglia
    # Cropper Finder (human-in-the-loop): scansione mappa -> candidati dashboard
    cropper_scan: bool = True        # scansione automatica tile 9c/15c liberi
    scan_radius: int = 15            # raggio di scansione mappa in campi
    # Freeze Espansione (toggle dashboard): True = sul founder le spese non
    # critiche vengono congelate finche' i 3 coloni non sono pronti.
    spending_freeze: bool = True
    # Gate di maturita' economica del freeze: il blocco scatta solo se il
    # villaggio produce almeno cosi' tanto lordo all'ora (wood+clay+iron+crop).
    # Default tarato su server 1x: su speed server impostare ~ speed * 900.
    min_freeze_hourly_prod: int = 900
    # AUTO_CELEBRATION (Strategy Compiler): Piccola Festa automatica nel
    # Municipio di OGNI villaggio che lo possiede quando i CP non bastano
    # per il prossimo slot e le risorse coprono il costo della festa.
    # Indipendente da auto_expand (gira nel blocco CP dello step).
    auto_celebrate: bool = False


@dataclass
class FarmingConfig:
    """Modulo farming: raid periodici dalle farm list del Punto di Raduno."""

    enabled: bool = False
    interval_min_minutes: float = 12.0  # jitter anti-bot: attesa tra un ciclo e l'altro
    interval_max_minutes: float = 18.0
    farm_list: str = ""                 # nome lista preferita (vuoto = prima disponibile)
    unit: str = ""                      # unita' da saccheggio default (vuoto = leggera)
    # Custom Farm Target Manager: raid mirati sui target 'approved' dello
    # store condiviso (state/farm_targets_<acc>.json) al posto della farm
    # list nativa del Gold Club (tt=99).
    targets_per_wave: int = 3           # max target approved per ciclo di raid
    auto_scan: bool = True              # scoperta target via scansione mappa periodica
    # --- Smart Pre-Raid Intelligence ---
    auto_scout_villages: bool = True    # spiata obbligatoria sui villaggi senza report valido
    scout_ttl_minutes: float = 120.0    # validita' della spiata: oltre si ripete
    oasis_auto_clear: bool = True       # pulizia belve Natura quando il rischio e' coperto
    max_oasis_loss_pct: float = 0.0     # perdite max accettabili sul clear (0 = regola zero perdite)
    min_raid_loot: int = 150            # bottino minimo sotto cui il raid non parte
    micro_raid_qty: int = 3             # unita' del micro-raid su oasi vuota (2-5)
    scouts_per_mission: int = 1         # esploratori per missione di spionaggio
    max_troops_per_raid: int = 0        # tetto unita' per raid (0 = illimitato)
    defended_blacklist_hours: float = 24.0  # blacklist breve su target difeso
    scout_wall_threshold: int = 10      # mura oltre questa soglia = 'difeso'
    scout_pending_timeout_minutes: float = 60.0  # retry spiata senza report
    oasis_rescan_minutes: float = 30.0  # TTL cache bestie Natura (rilettura scheda tile)


@dataclass
class ScoutBrainConfig:
    """Modulo Intelligence e Raid Dinamico con AI (AI Scout Brain)."""

    enabled: bool = False
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    scan_radius: int = 7                 # raggio di scansione mappa (in campi)
    max_travel_time_minutes: float = 20.0 # tempo massimo di marcia
    min_loot_ratio: float = 0.3          # rapporto minimo bottino / capacità per considerare il target redditizio
    blacklist_hours: float = 12.0        # ore di blacklist automatica se si registrano perdite
    max_targets_per_wave: int = 5        # numero massimo di raid contemporanei lanciati da AI


@dataclass
class HeroConfig:
    """Modulo eroe autonomo: avventure, auto-cura e punti attributo."""

    enabled: bool = False
    auto_adventures: bool = True        # spedizione automatica in avventura
    heal_threshold: int = 50            # % salute sotto cui usare gli unguenti
    min_health_to_adventure: int = 40   # % salute minima per la spedizione
    attribute_focus: str = "auto"       # auto|strength|off|def|resources
    # Smart Hero Combat Evaluator: aggregazione tattica dell'eroe ai raid
    # (oasi con belve, target ad alto bottino, cleaner wave dei chiefing)
    tactical_hero_enabled: bool = True
    min_combat_health: int = 65         # % salute minima per il combattimento
    # Emergency Unpack: su spesa fallita per risorse mancanti consuma i
    # pacchi del baule eroe per coprire il delta (spec 3.2)
    emergency_unpack: bool = True


@dataclass
class ReplenishmentConfig:
    """Smart Troop Replenishment: rimpiazzo condizionato delle perdite.

    Decide dopo ogni report di combattimento se riaddestrare le unita'
    perse, fino al target per-villaggio (VillageConfig.troop_targets),
    con filtro anti-suicidio e bilanciamento risorse/grano.
    """

    enabled: bool = False
    # Blocco automatico del rimpiazzo (e degli attacchi) dopo fallimenti
    # ripetuti su target difesi: disattivare per addestrare comunque.
    auto_block: bool = True
    # Fallimenti consecutivi sullo stesso target prima del congelamento
    fail_streak_threshold: int = 2
    # Ondata minima di attacchi in arrivo per considerare il villaggio
    # 'sotto assedio' e sospendere rimpiazzo + rinforzi (Scenario 2)
    siege_waves: int = 2
    # Quota del granaio da preservare: sotto questa soglia non si addestra
    crop_reserve_pct: float = 0.25
    # True = l'addestramento cede il passo alle code di sviluppo economico
    skip_while_building: bool = True


@dataclass
class DefenseConfig:
    """Modulo difesa: reazione intelligente agli attacchi in arrivo.

    Ciclo per villaggio: classificazione fake/reale -> resource drain
    (coda costruzioni/addestramento massivo) -> troop dodging verso una
    destinazione sicura -> rientro automatico dopo l'impatto.
    """

    enabled: bool = False
    panic_threshold_seconds: int = 180   # sotto questo timer -> emergenza
    fake_troop_threshold: int = 5        # <= N truppe visibili => fake
    dodge_margin_seconds: int = 30       # esegui la fuga N sec prima dell'impatto
    recall_delay_seconds: int = 120      # rientro N sec dopo l'impatto
    min_dodge_troops: int = 10           # sotto questo totale non vale la fuga
    drain_via_market: bool = False       # surplus residuo -> mercato verso alleato
    drain_target_village: str = ""       # nome destinazione drain (vuoto = nessuna)
    dodge_target: str = ""               # nome villaggio o "x|y" (vuoto = proprio piu' vicino)
    # --- Smart Reinforce Coordinator (rinforzi tra villaggi) ---
    reinforce_coordination: bool = False # coordinamento rinforzi inter-villaggio
    reinforce_margin_seconds: int = 60   # rinforzo solo se arriva >= N sec prima dell'impatto
    mobilize_def_pct: float = 0.85       # quota del muro spedita in rinforzo
    min_home_defense_pct: float = 0.15   # guarnigione minima lasciata al donatore
    auto_recall_reinforce: bool = True   # rientro automatico dopo l'attacco
    # --- Attacker Intelligence (profili nemici dai report difensivi) ---
    attacker_intel_enabled: bool = True  # analisi report subiti -> profili attaccanti
    # --- Wave Planner (strategia per-ondata: dodge del martello, snipe delle code) ---
    # off = disattivato; advisory = produce solo piano/audit; auto = esegue anche
    wave_planner_mode: str = "off"       # off|advisory|auto
    snipe_window_seconds: int = 900      # gap max tra ondate per tentare lo snipe
    snipe_max_wave_troops: int = 60      # wave con > N truppe visibili = non snipeabile
    # Snipe veloce: annulla il movimento di fuga entro 90s dall'invio
    # (dodge-return); le truppe invertono a mezza strada e rientrano a
    # combattere la wave successiva. Fallback: giro completo + recall.
    snipe_via_cancel: bool = True
    snipe_cancel_delay_seconds: int = 8  # cancel N sec dopo l'impatto previsto


@dataclass
class Settings:
    server_url: str
    username: str = ""
    password: str = ""
    account_id: str = "default"
    headless: bool = True
    # Intervallo tra due iterazioni del loop (secondi). Default 4-10 min:
    # cicli al minuto troppo regolari sono un pattern da bot.
    loop_interval_min: float = 240.0
    loop_interval_max: float = 600.0
    action_delay_min: float = 0.8
    action_delay_max: float = 2.5
    # --- Anti-detection (stealth) ---
    # Pausa dei moduli che vanno in SKIPPED/BLOCKED: non riprovano al
    # ciclo successivo ma dopo N-M minuti (o prima se cambiano le risorse).
    stealth_pauses: bool = True
    module_pause_minutes: float = 15.0
    module_pause_max_minutes: float = 30.0
    # Finestra di "sonno" quotidiana: nessun ciclo per 4-6 ore, inizio
    # e durata randomizzati per giorno intorno a `night_sleep_start_hour`.
    night_sleep_enabled: bool = True
    night_sleep_start_hour: float = 1.0
    night_sleep_hours_min: float = 4.0
    night_sleep_hours_max: float = 6.0
    # Navigazione via click DOM (sidebar, mappa villaggio, navbar) con
    # fallback a page.goto: simula il flusso reale dell'utente.
    dom_navigation: bool = True
    # TRANSIENT (mai serializzato su accounts.json): soglie campionate a
    # ogni ciclo per l'anti-detection — storage ~0.82-0.93, cura eroe
    # ~0.45-0.62. Popolato dall'orchestrator via sample_cycle_thresholds().
    cycle_jitter: dict = field(default_factory=dict)
    # Se la sessione cade a meta' run (login manuale altrove o scadenza),
    # il bot non combatte per la sessione: attesa di N minuti prima di
    # ritentare il login (mai due sessioni contemporanee).
    session_conflict_pause_minutes: float = 25.0
    max_build_queue: int = 2
    max_resource_queue: int = 1
    max_interior_queue: int = 1
    # True = costruzione parallela campo+edificio (tribu' romana / Plus).
    # False = una sola costruzione alla volta per villaggio.
    allow_parallel_build: bool = True
    # Toggle dashboard "Builder": False = le azioni di costruzione
    # (UPGRADE_FIELD) vengono declassate a WAIT; gli altri moduli
    # (farming, eroe, difesa, mercato) restano attivi.
    builder_enabled: bool = True
    # True = attiva automaticamente il bonus +15% sulle risorse guardando il video alla scadenza (8h)
    auto_video_bonus: bool = True
    # True = quando il contratto di un upgrade offre il CTA video
    # 'Amplia del 25% piu' veloce' lo usa al posto del click normale:
    # stesso meccanismo video-ad del bonus +15%, costruzione in coda
    # col tempo ridotto del 25%. Fail-safe: se il video non parte si
    # ripiega sempre sul pulsante 'Amplia' ordinario.
    video_build_speedup: bool = True
    # True = al login accetta i cookie di terze parti del CMP invece di
    # rifiutarli: NECESSARIO per i video ad (+15% bonus e speedup 25%)
    # che altrimenti mostrano il notice 'ad blocker/cookie rifiutati'.
    # Default False: comportamento privacy-safe invariato.
    accept_third_party_cookies: bool = False
    # Grain Safety Net: margine netto grano minimo globale (unita'/ora);
    # sotto soglia gli upgrade non-grano sono bloccati.
    min_net_crop_threshold: float = 10.0
    state_file: Path | None = None
    debug_dir: Path | None = None
    browser_locale: str = "it-IT"
    navigation_timeout_ms: int = 30_000
    # Tribu' dell'account: 'romans'|'teutons'|'gauls' (vuoto = auto,
    # rilevata a runtime dalle icone unita'/truppe a casa).
    tribe: str = ""
    # Velocita' del server di gioco (1.0 = x1, 3.0 = x3): divisore dei
    # tempi di costruzione stimati nella proiezione "Scaletta
    # Costruzioni" della dashboard.
    server_speed: float = 1.0
    # Profili per-villaggio: chiave = newdid o nome -> VillageConfig
    villages: dict[str, "VillageConfig"] = field(default_factory=dict)
    # DEPRECATO: mappa nome_villaggio -> ruolo, mantenuta per back-compat.
    # Usata solo se il villaggio non e' presente in `villages`.
    village_roles: dict = field(default_factory=dict)
    # Profilo strategico globale dell'account (es. "aggressive_hammer")
    strategy_profile: str = "balanced"
    # Moduli autonomi (dashboard sezione Farming & Espansione & AI Scout)
    farming: FarmingConfig = field(default_factory=FarmingConfig)
    expansion: ExpansionConfig = field(default_factory=ExpansionConfig)
    scout_brain: ScoutBrainConfig = field(default_factory=ScoutBrainConfig)
    hero: HeroConfig = field(default_factory=HeroConfig)
    defense: DefenseConfig = field(default_factory=DefenseConfig)
    replenishment: ReplenishmentConfig = field(default_factory=ReplenishmentConfig)

    def __post_init__(self) -> None:
        if not self.account_id:
            self.account_id = _slugify(self.server_url.replace("https://", "").replace("http://", ""))
        if self.state_file is None:
            self.state_file = BASE_DIR / "state" / f"session_{self.account_id}.json"
        if self.debug_dir is None:
            self.debug_dir = BASE_DIR / "debug" / self.account_id

    def village_config_for(
        self, name: str = "", village_id: int | str = 0
    ) -> "VillageConfig | None":
        """Config del villaggio per newdid o nome; None se non configurato."""
        key_id = str(village_id) if village_id else ""
        if key_id and key_id in self.villages:
            return self.villages[key_id]
        if name:
            if name in self.villages:
                return self.villages[name]
            for cfg in self.villages.values():
                if cfg.name == name:
                    return cfg
        return None

    def village_role_for(self, name: str = "", village_id: int | str = 0) -> str:
        """Ruolo del villaggio: `villages` > `village_roles` (legacy) > 'standard'."""
        cfg = self.village_config_for(name, village_id)
        if cfg is not None:
            return cfg.role
        if name and name in self.village_roles:
            return self.village_roles[name]
        return "standard"


def _read_accounts_json(path: Path) -> list | None:
    """Legge e valida un file accounts.json; None se assente/corrotto."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else None
    except Exception:  # noqa: BLE001
        return None

_VALID_FEED_RESOURCES = ("wood", "clay", "iron", "crop")


def _normalize_feed_requested_resources(raw: object) -> list[str] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        return None
    normalized: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        res_name = item.strip().lower()
        if res_name in _VALID_FEED_RESOURCES and res_name not in seen:
            seen.add(res_name)
            normalized.append(res_name)
    return normalized


def _normalize_target_villages(
    raw: object, fallback: object = ""
) -> list[str]:
    """Lista destinatari feeder; dedup case-insensitive, ordine = priorita'.

    Accetta lista/tuple o stringa singola; se vuota ricade su
    ``fallback`` (tipicamente ``target_village`` legacy).
    """
    src = raw if isinstance(raw, (list, tuple)) else []
    items = list(src)
    if not items and fallback:
        items = [fallback]
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        s = str(item or "").strip()
        key = s.lower()
        if not s or key in seen:
            continue
        seen.add(key)
        out.append(s)
    return out


def _parse_account_item(item: dict) -> Settings:
    """Costruisce un Settings da una voce di accounts.json."""
    return Settings(
                            account_id=item.get("account_id") or _slugify(item.get("server_url", "acc")),
                            server_url=item.get("server_url", "").rstrip("/"),
                            username=item.get("username", ""),
                            password=item.get("password", ""),
                            headless=item.get("headless", True),
                            loop_interval_min=float(item.get("loop_interval_min", 240.0)),
                            loop_interval_max=float(item.get("loop_interval_max", 840.0)),
                            action_delay_min=float(item.get("action_delay_min", 0.8)),
                            action_delay_max=float(item.get("action_delay_max", 2.5)),
                            stealth_pauses=bool(item.get("stealth_pauses", True)),
                            module_pause_minutes=float(item.get("module_pause_minutes", 15.0)),
                            module_pause_max_minutes=float(item.get("module_pause_max_minutes", 30.0)),
                            night_sleep_enabled=bool(item.get("night_sleep_enabled", True)),
                            night_sleep_start_hour=float(item.get("night_sleep_start_hour", 1.0)),
                            night_sleep_hours_min=float(item.get("night_sleep_hours_min", 4.0)),
                            night_sleep_hours_max=float(item.get("night_sleep_hours_max", 6.0)),
                            dom_navigation=bool(item.get("dom_navigation", True)),
                            session_conflict_pause_minutes=float(
                                item.get("session_conflict_pause_minutes", 25.0)
                            ),
                            max_build_queue=int(item.get("max_build_queue", 2)),
                            max_resource_queue=int(item.get("max_resource_queue", 1)),
                            max_interior_queue=int(item.get("max_interior_queue", 1)),
                            allow_parallel_build=bool(item.get("allow_parallel_build", True)),
                            builder_enabled=bool(item.get("builder_enabled", True)),
                            auto_video_bonus=bool(item.get("auto_video_bonus", True)),
                            video_build_speedup=bool(
                                item.get("video_build_speedup", True)
                            ),
                            accept_third_party_cookies=bool(
                                item.get("accept_third_party_cookies", False)
                            ),
                            min_net_crop_threshold=float(item.get("min_net_crop_threshold", 10.0)),
                            strategy_profile=str(item.get("strategy_profile", "balanced")),
                            tribe=str(item.get("tribe", "") or "").strip().lower(),
                            server_speed=float(item.get("server_speed", 1.0)),
                            farming=FarmingConfig(
                                **{
                                    k: v
                                    for k, v in dict(item.get("farming_settings") or {}).items()
                                    if k in FarmingConfig.__dataclass_fields__
                                }
                            ),
                            scout_brain=ScoutBrainConfig(
                                **{
                                    k: v
                                    for k, v in dict(item.get("scout_brain_settings") or {}).items()
                                    if k in ScoutBrainConfig.__dataclass_fields__
                                }
                            ),
                            hero=HeroConfig(
                                **{
                                    k: v
                                    for k, v in dict(item.get("hero_settings") or {}).items()
                                    if k in HeroConfig.__dataclass_fields__
                                }
                            ),
                            defense=DefenseConfig(
                                **{
                                    k: v
                                    for k, v in dict(item.get("defense_settings") or {}).items()
                                    if k in DefenseConfig.__dataclass_fields__
                                }
                            ),
                            replenishment=ReplenishmentConfig(
                                **{
                                    k: v
                                    for k, v in dict(item.get("replenishment_settings") or {}).items()
                                    if k in ReplenishmentConfig.__dataclass_fields__
                                }
                            ),
                            expansion=ExpansionConfig(
                                auto_expand=bool(
                                    dict(item.get("expansion_settings") or {}).get("auto_expand", False)
                                ),
                                founder_village=str(
                                    dict(item.get("expansion_settings") or {}).get("founder_village", "")
                                ),
                                crop_min=int(
                                    dict(item.get("expansion_settings") or {}).get("crop_min", 9)
                                ),
                                min_culture_margin=int(
                                    dict(item.get("expansion_settings") or {}).get("min_culture_margin", 0)
                                ),
                                cropper_scan=bool(
                                    dict(item.get("expansion_settings") or {}).get("cropper_scan", True)
                                ),
                                scan_radius=int(
                                    dict(item.get("expansion_settings") or {}).get("scan_radius", 15)
                                ),
                                spending_freeze=bool(
                                    dict(item.get("expansion_settings") or {}).get("spending_freeze", True)
                                ),
                                min_freeze_hourly_prod=int(
                                    dict(item.get("expansion_settings") or {}).get("min_freeze_hourly_prod", 900)
                                ),
                                auto_celebrate=bool(
                                    dict(item.get("expansion_settings") or {}).get("auto_celebrate", False)
                                ),
                                target_slots=[
                                    ExpansionTarget(
                                        x=int(t.get("x", 0)),
                                        y=int(t.get("y", 0)),
                                        note=str(t.get("note", "")),
                                    )
                                    for t in (
                                        dict(item.get("expansion_settings") or {}).get("target_slots") or []
                                    )
                                    if isinstance(t, dict)
                                ],
                            ),
                            village_roles=dict(item.get("village_roles", {})),
                            villages={
                                str(key): VillageConfig(
                                    feed_requested_resources=_normalize_feed_requested_resources(
                                        cfg.get("feed_requested_resources")
                                    ),
                                    name=str(cfg.get("name", key)),
                                    role=str(cfg.get("role", "standard")),
                                    target_village=str(cfg.get("target_village", "")),
                                    target_villages=_normalize_target_villages(
                                        cfg.get("target_villages"),
                                        cfg.get("target_village"),
                                    ),
                                    allowed_units=list(cfg.get("allowed_units") or cfg.get("priority_units") or []),
                                    priority_units=list(cfg.get("priority_units") or cfg.get("allowed_units") or []),
                                    building_focus=list(cfg.get("building_focus", [])),
                                    building_queue_plan=list(
                                        cfg.get("building_queue_plan")
                                        or cfg.get("building_focus")
                                        or []
                                    ),
                                    building_focus_enabled=bool(
                                        cfg.get("building_focus_enabled", True)
                                    ),
                                    is_bootstrap=bool(cfg.get("is_bootstrap", False)),
                                    is_reclaim_source=bool(
                                        cfg.get("is_reclaim_source", False)
                                    ),
                                    farm_enabled=bool(cfg.get("farm_enabled", True)),
                                    farm_unit=str(cfg.get("farm_unit", "")),
                                    farm_unit_qty=int(cfg.get("farm_unit_qty", 0) or 0),
                                    defense_enabled=bool(cfg.get("defense_enabled", True)),
                                    market_slot=int(cfg.get("market_slot", 0) or 0),
                                    min_net_crop_threshold=float(cfg.get("min_net_crop_threshold", 0.0) or 0.0),
                                    x=int(cfg["x"]) if cfg.get("x") is not None else None,
                                    y=int(cfg["y"]) if cfg.get("y") is not None else None,
                                    troop_targets={
                                        str(k): int(v)
                                        for k, v in dict(cfg.get("troop_targets") or {}).items()
                                        if int(v or 0) > 0
                                    },
                                    preset_applied=bool(
                                        cfg.get("preset_applied", False)
                                    ),
                                    custom_modified=bool(
                                        cfg.get("custom_modified", False)
                                    ),
                                    troop_replenishment_preset=dict(
                                        cfg.get("troop_replenishment_preset") or {}
                                    ),
                                    smithy_auto_upgrade=dict(
                                        cfg.get("smithy_auto_upgrade") or {}
                                    ),
                                    max_crannies=int(cfg.get("max_crannies", 0) or 0),
                                    reclaim_village_x=int(cfg["reclaim_village_x"])
                                    if cfg.get("reclaim_village_x") is not None
                                    else None,
                                    reclaim_village_y=int(cfg["reclaim_village_y"])
                                    if cfg.get("reclaim_village_y") is not None
                                    else None,
                                    resource_keep=float(
                                        cfg.get("resource_keep", 0) or 0
                                    ),
                                    resource_weights={
                                        str(k): float(v)
                                        for k, v in dict(
                                            cfg.get("resource_weights") or {}
                                        ).items()
                                        if str(k) in ("wood", "clay", "iron", "crop")
                                    },
                                )
                                for key, cfg in (item.get("villages") or {}).items()
                                if isinstance(cfg, dict)
                            },
    )


def load_accounts() -> list[Settings]:
    """Carica la lista di tutti gli account configurati.

    Se accounts.json esiste, carica quelli; altrimenti ricade su .env.
    Resiliente: file corrotto -> tenta il backup .bak; singola voce
    malformata -> la salta con un warning, senza perdere le altre.
    """
    if ACCOUNTS_FILE.exists():
        data = _read_accounts_json(ACCOUNTS_FILE)
        if data is None:
            bak = ACCOUNTS_FILE.with_name(ACCOUNTS_FILE.name + ".bak")
            data = _read_accounts_json(bak)
            if data is not None:
                logger.warning(
                    "%s corrotto/illeggibile: lista account recuperata dal backup %s",
                    ACCOUNTS_FILE.name, bak.name,
                )
        if data:
            res: list[Settings] = []
            for item in data:
                if not isinstance(item, dict):
                    continue
                try:
                    res.append(_parse_account_item(item))
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "Voce account ignorata in accounts.json (%s): %s",
                        item.get("account_id", "?"),
                        exc,
                    )
            if res:
                return res

    # Fallback su .env
    try:
        single = load_settings(require_credentials=False)
        return [single]
    except Exception:
        return []


def save_accounts(accounts: list[Settings], allow_empty: bool = False) -> None:
    """Salva la lista di account in accounts.json.

    Guardia anti-perdita: una lista vuota non sovrascrive mai un file
    gia' popolato salvo `allow_empty=True` (rimozione esplicita dell'ultimo
    account). Evita che un load fallito (es. fallback .env vuoto o
    parsing parziale) azzeri la configurazione.
    """
    if not accounts and not allow_empty:
        existing = _read_accounts_json(ACCOUNTS_FILE)
        if existing:
            logger.warning(
                "save_accounts: rifiutato il salvataggio di una lista vuota "
                "su %s popolato (%d account preservati)",
                ACCOUNTS_FILE.name, len(existing),
            )
            return
    data = []
    for acc in accounts:
        data.append({
            "account_id": acc.account_id,
            "server_url": acc.server_url,
            "username": acc.username,
            "password": acc.password,
            "headless": acc.headless,
            "loop_interval_min": acc.loop_interval_min,
            "loop_interval_max": acc.loop_interval_max,
            "action_delay_min": acc.action_delay_min,
            "action_delay_max": acc.action_delay_max,
            "stealth_pauses": acc.stealth_pauses,
            "module_pause_minutes": acc.module_pause_minutes,
            "module_pause_max_minutes": acc.module_pause_max_minutes,
            "night_sleep_enabled": acc.night_sleep_enabled,
            "night_sleep_start_hour": acc.night_sleep_start_hour,
            "night_sleep_hours_min": acc.night_sleep_hours_min,
            "night_sleep_hours_max": acc.night_sleep_hours_max,
            "dom_navigation": acc.dom_navigation,
            "session_conflict_pause_minutes": acc.session_conflict_pause_minutes,
            "max_build_queue": acc.max_build_queue,
            "max_resource_queue": acc.max_resource_queue,
            "max_interior_queue": acc.max_interior_queue,
            "allow_parallel_build": acc.allow_parallel_build,
            "builder_enabled": acc.builder_enabled,
            "auto_video_bonus": acc.auto_video_bonus,
            "video_build_speedup": acc.video_build_speedup,
            "accept_third_party_cookies": acc.accept_third_party_cookies,
            "min_net_crop_threshold": acc.min_net_crop_threshold,
            "strategy_profile": acc.strategy_profile,
            "tribe": acc.tribe,
            "server_speed": acc.server_speed,
            "farming_settings": {
                "enabled": acc.farming.enabled,
                "interval_min_minutes": acc.farming.interval_min_minutes,
                "interval_max_minutes": acc.farming.interval_max_minutes,
                "farm_list": acc.farming.farm_list,
                "unit": acc.farming.unit,
                "targets_per_wave": acc.farming.targets_per_wave,
                "auto_scan": acc.farming.auto_scan,
                "auto_scout_villages": acc.farming.auto_scout_villages,
                "scout_ttl_minutes": acc.farming.scout_ttl_minutes,
                "oasis_auto_clear": acc.farming.oasis_auto_clear,
                "max_oasis_loss_pct": acc.farming.max_oasis_loss_pct,
                "min_raid_loot": acc.farming.min_raid_loot,
                "micro_raid_qty": acc.farming.micro_raid_qty,
                "scouts_per_mission": acc.farming.scouts_per_mission,
                "max_troops_per_raid": acc.farming.max_troops_per_raid,
                "defended_blacklist_hours": acc.farming.defended_blacklist_hours,
                "scout_wall_threshold": acc.farming.scout_wall_threshold,
                "scout_pending_timeout_minutes": acc.farming.scout_pending_timeout_minutes,
                "oasis_rescan_minutes": acc.farming.oasis_rescan_minutes,
            },
            "scout_brain_settings": {
                "enabled": acc.scout_brain.enabled,
                "gemini_api_key": acc.scout_brain.gemini_api_key,
                "gemini_model": acc.scout_brain.gemini_model,
                "scan_radius": acc.scout_brain.scan_radius,
                "max_travel_time_minutes": acc.scout_brain.max_travel_time_minutes,
                "min_loot_ratio": acc.scout_brain.min_loot_ratio,
                "blacklist_hours": acc.scout_brain.blacklist_hours,
                "max_targets_per_wave": acc.scout_brain.max_targets_per_wave,
            },
            "hero_settings": {
                "enabled": acc.hero.enabled,
                "auto_adventures": acc.hero.auto_adventures,
                "heal_threshold": acc.hero.heal_threshold,
                "min_health_to_adventure": acc.hero.min_health_to_adventure,
                "attribute_focus": acc.hero.attribute_focus,
                "tactical_hero_enabled": acc.hero.tactical_hero_enabled,
                "min_combat_health": acc.hero.min_combat_health,
                "emergency_unpack": acc.hero.emergency_unpack,
            },
            "defense_settings": {
                "enabled": acc.defense.enabled,
                "panic_threshold_seconds": acc.defense.panic_threshold_seconds,
                "fake_troop_threshold": acc.defense.fake_troop_threshold,
                "dodge_margin_seconds": acc.defense.dodge_margin_seconds,
                "recall_delay_seconds": acc.defense.recall_delay_seconds,
                "min_dodge_troops": acc.defense.min_dodge_troops,
                "drain_via_market": acc.defense.drain_via_market,
                "drain_target_village": acc.defense.drain_target_village,
                "dodge_target": acc.defense.dodge_target,
                "reinforce_coordination": acc.defense.reinforce_coordination,
                "reinforce_margin_seconds": acc.defense.reinforce_margin_seconds,
                "mobilize_def_pct": acc.defense.mobilize_def_pct,
                "min_home_defense_pct": acc.defense.min_home_defense_pct,
                "auto_recall_reinforce": acc.defense.auto_recall_reinforce,
                "attacker_intel_enabled": acc.defense.attacker_intel_enabled,
                "wave_planner_mode": acc.defense.wave_planner_mode,
                "snipe_window_seconds": acc.defense.snipe_window_seconds,
                "snipe_max_wave_troops": acc.defense.snipe_max_wave_troops,
                "snipe_via_cancel": acc.defense.snipe_via_cancel,
                "snipe_cancel_delay_seconds": acc.defense.snipe_cancel_delay_seconds,
            },
            "replenishment_settings": {
                "enabled": acc.replenishment.enabled,
                "auto_block": acc.replenishment.auto_block,
                "fail_streak_threshold": acc.replenishment.fail_streak_threshold,
                "siege_waves": acc.replenishment.siege_waves,
                "crop_reserve_pct": acc.replenishment.crop_reserve_pct,
                "skip_while_building": acc.replenishment.skip_while_building,
            },
            "expansion_settings": {
                "auto_expand": acc.expansion.auto_expand,
                "founder_village": acc.expansion.founder_village,
                "expansion_slot": acc.expansion.expansion_slot,
                "crop_min": acc.expansion.crop_min,
                "min_culture_margin": acc.expansion.min_culture_margin,
                "cropper_scan": acc.expansion.cropper_scan,
                "scan_radius": acc.expansion.scan_radius,
                "spending_freeze": acc.expansion.spending_freeze,
                "min_freeze_hourly_prod": acc.expansion.min_freeze_hourly_prod,
                "auto_celebrate": acc.expansion.auto_celebrate,
                "target_slots": [
                    {"x": t.x, "y": t.y, "note": t.note}
                    for t in acc.expansion.target_slots
                ],
            },
            "village_roles": acc.village_roles,
            "villages": {
                key: {
                    "name": cfg.name,
                    "role": cfg.role,
                    "target_village": cfg.target_village or (
                        cfg.target_villages[0] if cfg.target_villages else ""
                    ),
                    "target_villages": (
                        list(cfg.target_villages)
                        if cfg.target_villages
                        else (
                            [cfg.target_village] if cfg.target_village else []
                        )
                    ),
                    "allowed_units": list(cfg.allowed_units),
                    "priority_units": list(cfg.priority_units),
                    "building_focus": list(cfg.building_focus),
                    "building_queue_plan": list(
                        cfg.building_queue_plan or cfg.building_focus
                    ),
                    "building_focus_enabled": bool(
                        cfg.building_focus_enabled
                    ),
                    "is_bootstrap": cfg.is_bootstrap,
                    "is_reclaim_source": cfg.is_reclaim_source,
                    "farm_enabled": cfg.farm_enabled,
                    "farm_unit": cfg.farm_unit,
                    "farm_unit_qty": int(cfg.farm_unit_qty or 0),
                    "defense_enabled": cfg.defense_enabled,
                    "market_slot": int(cfg.market_slot or 0),
                    "min_net_crop_threshold": float(cfg.min_net_crop_threshold or 0.0),
                    "x": cfg.x,
                    "y": cfg.y,
                    "troop_targets": dict(cfg.troop_targets),
                    "preset_applied": cfg.preset_applied,
                    "custom_modified": cfg.custom_modified,
                    "troop_replenishment_preset": dict(
                        cfg.troop_replenishment_preset
                    ),
                    "smithy_auto_upgrade": dict(cfg.smithy_auto_upgrade),
                    "max_crannies": int(cfg.max_crannies or 0),
                    "reclaim_village_x": cfg.reclaim_village_x,
                    "reclaim_village_y": cfg.reclaim_village_y,
                    "resource_keep": float(cfg.resource_keep or 0),
                    "feed_requested_resources": (
                        list(cfg.feed_requested_resources)
                        if cfg.feed_requested_resources is not None
                        else None
                    ),
                    "resource_weights": dict(cfg.resource_weights),
                }
                for key, cfg in acc.villages.items()
            },
        })
    ACCOUNTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, ensure_ascii=False)

    # Scrittura atomica: tmp + rename; backup del file precedente in .bak
    # (un kill a meta' scrittura lasciava un JSON troncato e gli account
    # sparivano al load successivo, silenziosamente rimpiazzati dal .env)
    tmp_path = ACCOUNTS_FILE.with_name(ACCOUNTS_FILE.name + ".tmp")
    tmp_path.write_text(payload, encoding="utf-8")
    if ACCOUNTS_FILE.exists():
        try:
            shutil.copy2(
                ACCOUNTS_FILE,
                ACCOUNTS_FILE.with_name(ACCOUNTS_FILE.name + ".bak"),
            )
        except Exception:  # noqa: BLE001
            pass
    os.replace(tmp_path, ACCOUNTS_FILE)


def get_raw_env(env_path: str | Path | None = None) -> dict[str, str]:
    """Legge i valori grezzi del file .env senza generare eccezioni."""
    path = Path(env_path or BASE_DIR / ".env")
    if not path.exists():
        return {}
    res = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        res[k.strip()] = v.strip().strip("'\"")
    return res


def save_env_settings(values: dict[str, str | int | float | bool], env_path: str | Path | None = None) -> None:
    """Salva le impostazioni nel file .env."""
    path = Path(env_path or BASE_DIR / ".env")
    lines = [
        "# Generato da Travian Agent Dashboard",
        f"TRAVIAN_SERVER_URL={values.get('TRAVIAN_SERVER_URL', '')}",
        f"TRAVIAN_USERNAME={values.get('TRAVIAN_USERNAME', '')}",
        f"TRAVIAN_PASSWORD={values.get('TRAVIAN_PASSWORD', '')}",
        "",
        f"HEADLESS={str(values.get('HEADLESS', True)).lower()}",
        f"LOOP_INTERVAL_MIN={values.get('LOOP_INTERVAL_MIN', 240.0)}",
        f"LOOP_INTERVAL_MAX={values.get('LOOP_INTERVAL_MAX', 840.0)}",
        f"ACTION_DELAY_MIN={values.get('ACTION_DELAY_MIN', 0.8)}",
        f"ACTION_DELAY_MAX={values.get('ACTION_DELAY_MAX', 2.5)}",
        f"MAX_BUILD_QUEUE={values.get('MAX_BUILD_QUEUE', 1)}",
        f"STEALTH_PAUSES={str(values.get('STEALTH_PAUSES', True)).lower()}",
        f"MODULE_PAUSE_MINUTES={values.get('MODULE_PAUSE_MINUTES', 15.0)}",
        f"MODULE_PAUSE_MAX_MINUTES={values.get('MODULE_PAUSE_MAX_MINUTES', 30.0)}",
        f"NIGHT_SLEEP_ENABLED={str(values.get('NIGHT_SLEEP_ENABLED', True)).lower()}",
        f"NIGHT_SLEEP_START_HOUR={values.get('NIGHT_SLEEP_START_HOUR', 1.0)}",
        f"NIGHT_SLEEP_HOURS_MIN={values.get('NIGHT_SLEEP_HOURS_MIN', 4.0)}",
        f"NIGHT_SLEEP_HOURS_MAX={values.get('NIGHT_SLEEP_HOURS_MAX', 6.0)}",
        f"DOM_NAVIGATION={str(values.get('DOM_NAVIGATION', True)).lower()}",
        f"SESSION_CONFLICT_PAUSE_MINUTES={values.get('SESSION_CONFLICT_PAUSE_MINUTES', 25.0)}",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def load_settings(
    env_path: str | Path | None = None,
    *,
    require_credentials: bool = True,
) -> Settings:
    """Carica la configurazione.

    `require_credentials=False` per i flussi che non usano il form di
    login (es. `--login` manuale): serve solo TRAVIAN_SERVER_URL.
    """
    load_dotenv(env_path or BASE_DIR / ".env")

    server_url = (os.getenv("TRAVIAN_SERVER_URL") or "").rstrip("/")
    username = os.getenv("TRAVIAN_USERNAME") or ""
    password = os.getenv("TRAVIAN_PASSWORD") or ""

    required = [("TRAVIAN_SERVER_URL", server_url)]
    if require_credentials:
        required += [
            ("TRAVIAN_USERNAME", username),
            ("TRAVIAN_PASSWORD", password),
        ]
    missing = [name for name, value in required if not value]
    if missing:
        raise RuntimeError(
            "Variabili d'ambiente mancanti: "
            + ", ".join(missing)
            + ". Crea un file .env partendo da .env.example."
        )

    return Settings(
        server_url=server_url,
        username=username,
        password=password,
        headless=_env_bool("HEADLESS", True),
        loop_interval_min=_env_float("LOOP_INTERVAL_MIN", 240.0),
        loop_interval_max=_env_float("LOOP_INTERVAL_MAX", 840.0),
        action_delay_min=_env_float("ACTION_DELAY_MIN", 0.8),
        action_delay_max=_env_float("ACTION_DELAY_MAX", 2.5),
        max_build_queue=int(_env_float("MAX_BUILD_QUEUE", 1)),
        stealth_pauses=_env_bool("STEALTH_PAUSES", True),
        module_pause_minutes=_env_float("MODULE_PAUSE_MINUTES", 15.0),
        module_pause_max_minutes=_env_float("MODULE_PAUSE_MAX_MINUTES", 30.0),
        night_sleep_enabled=_env_bool("NIGHT_SLEEP_ENABLED", True),
        night_sleep_start_hour=_env_float("NIGHT_SLEEP_START_HOUR", 1.0),
        night_sleep_hours_min=_env_float("NIGHT_SLEEP_HOURS_MIN", 4.0),
        night_sleep_hours_max=_env_float("NIGHT_SLEEP_HOURS_MAX", 6.0),
        dom_navigation=_env_bool("DOM_NAVIGATION", True),
        session_conflict_pause_minutes=_env_float(
            "SESSION_CONFLICT_PAUSE_MINUTES", 25.0
        ),
    )
