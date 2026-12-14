#!/usr/bin/env python3
"""Bot Telegram per comandare l'agente Travian locale.

Bridge standalone: long polling verso api.telegram.org + chiamate HTTP
al command server locale (``travian_agent/command_server.py``, default
``http://127.0.0.1:8610``). Non importa nulla dal progetto: parla con gli
stessi endpoint usati dalla dashboard/Command Center, quindi dal punto
di vista dell'agente un comando da Telegram e' indistinguibile da un
click sulla UI.

Sicurezza:
- richiede ``TELEGRAM_BOT_TOKEN`` e ``TELEGRAM_CHAT_ID`` (whitelist,
  lista separata da virgole) nel file ``.env`` o nelle variabili
  d'ambiente; senza whitelist il bot si rifiuta di partire;
- messaggi da chat non autorizzate vengono ignorati in silenzio;
- nessuna porta in ingresso: solo connessioni HTTPS in uscita.

Avvio: ``python telegram_bot.py`` — con interrupt Ctrl+C per fermarlo.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import re
import sys
import time
import urllib.error
from datetime import datetime
import urllib.parse
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
TG_API_TIMEOUT = 30          # long polling timeout (s)
TG_MSG_LIMIT = 4096          # limite Telegram sendMessage
API_TIMEOUT = 15             # timeout chiamate al command server

logger = logging.getLogger("telegram_bot")


# ---------------------------------------------------------------------------
# Config / .env (parser minimale: non sovrascrive variabili gia' esportate)
# ---------------------------------------------------------------------------
def _load_dotenv(path: Path) -> None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not key or key in os.environ:
            continue
        os.environ[key] = value.strip().strip('"').strip("'")


def _allowed_chats() -> set[int]:
    raw = os.getenv("TELEGRAM_CHAT_ID", "")
    out: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.add(int(part))
        except ValueError:
            logger.warning("TELEGRAM_CHAT_ID: valore '%s' ignorato", part)
    return out


def _api_base() -> str:
    return (
        os.getenv("TRAVIAN_API_URL", "http://127.0.0.1:8610")
        .strip()
        .rstrip("/")
    )


def _alerts_enabled() -> bool:
    return os.getenv("TELEGRAM_ALERTS", "true").strip().lower() not in (
        "0", "false", "no", "off",
    )


def _alert_interval() -> float:
    try:
        return max(15.0, float(os.getenv("TELEGRAM_ALERT_INTERVAL", "60")))
    except ValueError:
        return 60.0


# ---------------------------------------------------------------------------
# PID file: condiviso con il command server (stato UI, start/stop, anti-doppio)
# ---------------------------------------------------------------------------
PID_FILE = BASE_DIR / "state" / "telegram_bot.pid"


def _pid_alive(pid: int) -> bool:
    """True se il processo con quel PID esiste (senza inviare segnali)."""
    if sys.platform == "win32":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _read_live_pid(path: Path) -> int | None:
    """PID vivo registrato nel pid file; None se assente o stale."""
    try:
        pid = int(path.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        return None
    return pid if _pid_alive(pid) else None


def _remove_pid_file(path: Path) -> None:
    """Rimuove il pid file solo se contiene il PID di questo processo."""
    try:
        if int(path.read_text(encoding="utf-8").strip()) == os.getpid():
            path.unlink(missing_ok=True)
    except (ValueError, OSError):
        pass


def _register_pid(path: Path) -> bool:
    """Scrive il pid file; False se un'altra istanza viva e' registrata."""
    existing = _read_live_pid(path)
    if existing is not None and existing != os.getpid():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(os.getpid()), encoding="utf-8")
    atexit.register(_remove_pid_file, path)
    return True


# ---------------------------------------------------------------------------
# Client HTTP: command server locale
# ---------------------------------------------------------------------------
def _api_get(path: str, query: dict | None = None) -> tuple[dict, int]:
    url = _api_base() + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    try:
        with urllib.request.urlopen(url, timeout=API_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8") or "{}"), resp.status
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read().decode("utf-8") or "{}"), exc.code
        except (ValueError, UnicodeDecodeError):
            return {"status": "error", "reason": f"HTTP {exc.code}"}, exc.code
    except (OSError, ValueError) as exc:
        return {"status": "error", "reason": f"API irraggiungibile: {exc}"}, 0


def _api_post(path: str, body: dict) -> tuple[dict, int]:
    req = urllib.request.Request(
        _api_base() + path,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=API_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8") or "{}"), resp.status
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read().decode("utf-8") or "{}"), exc.code
        except (ValueError, UnicodeDecodeError):
            return {"status": "error", "reason": f"HTTP {exc.code}"}, exc.code
    except (OSError, ValueError) as exc:
        return {"status": "error", "reason": f"API irraggiungibile: {exc}"}, 0


# ---------------------------------------------------------------------------
# Client Telegram
# ---------------------------------------------------------------------------
def _tg_call(token: str, method: str, payload: dict, timeout: int = 30) -> dict:
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


def _send(token: str, chat_id: int, text: str) -> None:
    """Invia un messaggio testuale, spezzandolo se supera il limite TG."""
    text = text or "(risposta vuota)"
    for i in range(0, len(text), TG_MSG_LIMIT):
        chunk = text[i : i + TG_MSG_LIMIT]
        try:
            _tg_call(token, "sendMessage", {"chat_id": chat_id, "text": chunk})
        except Exception:  # noqa: BLE001
            logger.warning("sendMessage fallita", exc_info=True)


def _broadcast(token: str, allowed: set[int], text: str) -> None:
    """Invia un messaggio a tutte le chat autorizzate (alert attacchi)."""
    for chat_id in allowed:
        _send(token, chat_id, text)


# ---------------------------------------------------------------------------
# UI a bottoni (inline keyboard)
# ---------------------------------------------------------------------------
def _btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data[:64]}


def _send_kb(token: str, chat_id: int, text: str, keyboard=None) -> None:
    payload = {"chat_id": chat_id, "text": (text or "(vuoto)")[:TG_MSG_LIMIT]}
    if keyboard:
        payload["reply_markup"] = {"inline_keyboard": keyboard}
    try:
        _tg_call(token, "sendMessage", payload)
    except Exception:  # noqa: BLE001
        logger.warning("sendMessage(kb) fallita", exc_info=True)


def _edit_kb(token: str, chat_id: int, msg_id: int, text: str, keyboard=None) -> None:
    """Aggiorna il messaggio del menu; se fallisce (es. testo identico o
    messaggio troppo vecchio) manda un messaggio nuovo."""
    payload = {
        "chat_id": chat_id,
        "message_id": msg_id,
        "text": (text or "(vuoto)")[:TG_MSG_LIMIT],
    }
    if keyboard:
        payload["reply_markup"] = {"inline_keyboard": keyboard}
    try:
        _tg_call(token, "editMessageText", payload)
    except Exception:  # noqa: BLE001
        _send_kb(token, chat_id, text, keyboard)


def _answer_cb(token: str, cb_id: str, text: str | None = None) -> None:
    payload = {"callback_query_id": cb_id}
    if text:
        payload["text"] = text[:190]
    try:
        _tg_call(token, "answerCallbackQuery", payload, timeout=10)
    except Exception:  # noqa: BLE001
        logger.warning("answerCallbackQuery fallita", exc_info=True)


# ---------------------------------------------------------------------------
# Helpers dominio
# ---------------------------------------------------------------------------
def _default_account() -> str:
    env_acc = os.getenv("TRAVIAN_ACCOUNT", "").strip()
    if env_acc:
        return env_acc
    workers, _ = _api_get("/api/workers")
    rows = workers.get("workers") or []
    # preferisci un account in esecuzione, altrimenti il primo configurato
    for row in rows:
        if row.get("running"):
            return str(row.get("account_id") or "")
    return str(rows[0].get("account_id")) if rows else ""


def _split_acc(args: str) -> tuple[str, str]:
    """Parse ``"village | account"``: ritorna (account_id, resto).

    Senza ``|`` il primo argomento e' tutto 'resto' e l'account e' il
    default — gestisce nomi di villaggio con spazi ("Vibo Valentia").
    """
    if "|" in args:
        rest, _, acc = args.rpartition("|")
        return acc.strip(), rest.strip()
    return _default_account(), args.strip()


def _reply_status(result: dict, code: int) -> str:
    status = result.get("status", "?")
    out = f"[{status}]"
    if result.get("reason"):
        out += f" {result['reason']}"
    for key in ("targets", "skipped", "target_id", "account_id"):
        if result.get(key):
            out += f" {key}={result[key]}"
    if code and code >= 400:
        out = f"HTTP {code} " + out
    return out


def _fmt_eta(ts: float) -> str:
    try:
        seconds = max(0, int(float(ts) - time.time()))
    except (TypeError, ValueError):
        return "?"
    h, m = divmod(seconds // 60, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m"


# ---------------------------------------------------------------------------
# Comandi
# ---------------------------------------------------------------------------
_HELP = """Comandi disponibili:

/status [acc] — stato worker + villaggi (risorse, code, attacchi)
/accounts — account configurati
/pause [acc|all] / /resume [acc|all] — pausa/ripresa agente
/stop [acc|all] / /run [acc|all] — ferma/avvia worker
/tick [acc] — forza un ciclo immediato (FORCE_TICK)
/dodgetarget <villaggio|x|y>[ | acc] — dove evacuare le truppe (dodge automatico)
/celebrate <villaggio>[ | acc] — avvia celebrazione
/farms [acc] — target di farm in attesa di approvazione
/approve <id>[ | acc] / /reject <id>[ | acc] / /blacklist <id>[ | acc]
/addfarm <x|y> [nome][ | acc] — aggiunge un farm target manuale (approved)
/feed <villaggio>[ | acc] — stato rifornimenti del villaggio
/feed res <villaggio> <wood,clay,iron,crop|all|none>[ | acc] — risorse richieste
/feed role <villaggio> <feeder|standard>[ | acc] — ruolo feeder on/off
/feed to <villaggio> <v1,v2|none>[ | acc] — destinatari surplus (feeder)
/feed keep <villaggio> <qty|0.x|auto>[ | acc] — riserva risorse per villaggio
/troops <villaggio>[ | acc] — stato addestramento del villaggio
/troops set <villaggio> <unità=qty,...|none>[ | acc] — target per unità
/troops types <villaggio> <u1,u2|all|none>[ | acc] — tipi addestrabili
/troops reset <villaggio>[ | acc] — azzera target e tipi
/intel [acc] — minacce, fughe programmate, rinforzi
/ask <domanda> — diagnostica AI (Gemini) sullo stato dell'agente
/menu — pannello a bottoni (consigliato)
/help — questo messaggio"""


def _cmd_help(_args: str) -> str:
    return _HELP


def _cmd_accounts(_args: str) -> str:
    data, code = _api_get("/api/workers")
    rows = data.get("workers") or []
    if not rows:
        return f"Nessun account configurato (HTTP {code})."
    lines = []
    for r in rows:
        state = "RUNNING" if r.get("running") else "fermo"
        if r.get("paused"):
            state += "+PAUSA"
        age = r.get("session_age")
        sess = f"sessione {age}s" if age is not None else "no sessione"
        lines.append(
            f"- {r.get('account_id')}: {state}"
            + (f" (pid {r['pid']})" if r.get("pid") else "")
            + f" · {sess}"
        )
    return "Account:\n" + "\n".join(lines)


def _cmd_status(args: str) -> str:
    acc = args.strip() or _default_account()
    if not acc:
        return "Nessun account configurato."
    workers, _ = _api_get("/api/workers")
    row = next(
        (w for w in workers.get("workers") or [] if w.get("account_id") == acc),
        {},
    )
    state = "RUNNING" if row.get("running") else "FERMO"
    if row.get("paused"):
        state += "+PAUSA"
    lines = [f"Account {acc}: {state}" + (f" (pid {row['pid']})" if row.get("pid") else "")]

    snap, code = _api_get("/api/dashboard-state", {"account": acc})
    if code != 200 or not isinstance(snap, dict) or not snap.get("villages"):
        lines.append(f"Snapshot non disponibile (HTTP {code}).")
        return "\n".join(lines)

    hero = snap.get("hero") or {}
    if hero:
        lines.append(
            f"Eroe: {hero.get('name', '?')} lv{hero.get('level', '?')} "
            f"hp {hero.get('health', '?')}% — {hero.get('status', '?')}"
        )
    acct = snap.get("account") or {}
    if acct.get("cp_current") is not None:
        lines.append(
            f"CP: {acct['cp_current']}/{acct.get('cp_required', '?')} "
            f"(+{acct.get('cp_daily_production', '?')}/g)"
        )
    for v in snap.get("villages") or []:
        res = v.get("resources") or {}
        attacks = v.get("incoming_attacks") or []
        queue = v.get("building_queue") or []
        warn = f"  !! {len(attacks)} attacchi in arrivo" if attacks else ""
        lines.append(
            f"- {v.get('name', '?')} ({v.get('x', '?')}|{v.get('y', '?')}): "
            f"W{res.get('wood', '?')} C{res.get('clay', '?')} "
            f"I{res.get('iron', '?')} Gr{res.get('crop', '?')} "
            f"(net {res.get('net_crop', '?')}/h) "
            f"coda:{len(queue)}{warn}"
        )
    logs = snap.get("audit_logs") or []
    if logs:
        lines.append("Ultimi eventi:")
        for ev in logs[-5:]:
            lines.append(
                f"  [{ev.get('time', '?')}] {ev.get('village', '?')} "
                f"{ev.get('module', '?')}/{ev.get('decision', '?')} "
                f"({ev.get('outcome', '-')})"
            )
    return "\n".join(lines)


def _worker_cmd(action: str):
    def handler(args: str) -> str:
        target = args.strip() or "all"
        result, code = _api_post(
            "/api/command", {"action": action, "params": {"target": target}}
        )
        return _reply_status(result, code)

    return handler


def _agent_cmd(action: str):
    def handler(args: str) -> str:
        acc = args.strip() or _default_account()
        result, code = _api_post(
            "/api/command", {"action": action, "account_id": acc}
        )
        return _reply_status(result, code)

    return handler


def _village_cmd(action: str):
    def handler(args: str) -> str:
        acc, village = _split_acc(args)
        if not village:
            return f"Uso: /{action.lower()} <villaggio>[ | account]"
        result, code = _api_post(
            "/api/command",
            {"action": action, "account_id": acc, "village_name": village},
        )
        return _reply_status(result, code)

    return handler


def _cmd_farms(args: str) -> str:
    acc = args.strip() or _default_account()
    data, code = _api_get("/api/farm-targets", {"account": acc})
    targets = data.get("targets") or []
    counts = data.get("counts") or {}
    if not targets:
        return f"Nessun farm target per {acc} (HTTP {code})."
    lines = [
        f"Farm targets {acc}: " + ", ".join(
            f"{k}={v}" for k, v in sorted(counts.items()) if v
        )
    ]
    pending = [t for t in targets if t.get("status") == "pending"]
    for t in pending[:10]:
        lines.append(
            f"- {t.get('id')} ({t.get('x')}|{t.get('y')}) {t.get('name') or '?'} "
            f"pop {t.get('population', '?')} loot~{t.get('estimated_loot', '?')}"
        )
    if len(pending) > 10:
        lines.append(f"...altri {len(pending) - 10} pending")
    return "\n".join(lines)


def _farm_op(op: str):
    def handler(args: str) -> str:
        acc, tid = _split_acc(args)
        if not tid:
            return f"Uso: /{op} <target_id>[ | account]"
        result, code = _api_post(
            "/api/farm-targets",
            {"account_id": acc, "op": op, "target_id": tid},
        )
        return _reply_status(result, code)

    return handler


def _cmd_intel(args: str) -> str:
    acc = args.strip() or _default_account()
    data, code = _api_get("/api/intel", {"account": acc})
    if code != 200:
        return f"Intel non disponibile (HTTP {code})."
    defense = data.get("defense") or {}
    profiles = data.get("profiles") or []
    lines = [f"Intel {acc}: {len(profiles)} profili attaccanti"]
    for t in defense.get("threats") or []:
        lines.append(
            f"! MINACCIA {t.get('name', '?')} ({t.get('x')}|{t.get('y')}): "
            f"{t.get('count', '?')} onde, impatto tra "
            f"{_fmt_eta(t.get('arrival_ts') or 0)}"
        )
    for d in defense.get("dodges") or []:
        lines.append(
            f"  dodge {d.get('home_name', '?')} tra "
            f"{_fmt_eta(d.get('dodge_at_ts') or 0)}"
            + (" (INVIATO)" if d.get("sent") else "")
        )
    for r in defense.get("reinforces") or []:
        lines.append(
            f"  rinforzo {r.get('donor_name', '?')} -> {r.get('target_name', '?')}"
        )
    if len(lines) == 1:
        lines.append("Nessuna minaccia attiva.")
    for p in profiles[:5]:
        lines.append(
            f"- {p.get('name') or p.get('attacker', '?')}: "
            f"minaccia {p.get('threat', '?')}, "
            f"{p.get('battles', p.get('attacks', '?'))} battaglie"
        )
    return "\n".join(lines)


def _cmd_ask(args: str) -> str:
    question = args.strip()
    if not question:
        return "Uso: /ask <domanda sull'agente>"
    result, code = _api_post(
        "/api/ask", {"question": question, "account_id": _default_account()}
    )
    if result.get("status") == "ok" and result.get("answer"):
        return result["answer"]
    return _reply_status(result, code)


def _cmd_dodgetarget(args: str) -> str:
    """Imposta defense.dodge_target: destinazione del dodge automatico.

    Il DefenseManager evacua le truppe qui quando rileva un attacco
    (fallback: villaggio proprio piu' vicino). "off"/"-" resetta.
    """
    acc, target = _split_acc(args)
    if not target:
        return (
            "Uso: /dodgetarget <villaggio o x|y>[ | account]\n"
            "Esempio: /dodgetarget Tropea — oppure 'off' per il "
            "fallback automatico (villaggio piu' vicino)"
        )
    if target.strip().lower() in ("off", "-", "auto", "reset"):
        target = ""
    result, code = _api_post(
        "/api/config",
        {
            "account_id": acc,
            "section": "defense",
            "patch": {"dodge_target": target},
        },
    )
    return _patch_reply(result, code, f"dodge_target [{acc}]")


_COORDS_RE = re.compile(r"^\s*(-?\d+)\s*[|,\s]\s*(-?\d+)\s*(.*)$")


def _parse_coords(text: str) -> tuple[int, int, str] | None:
    """Parse 'x|y [nome]' (anche 'x,y' o 'x y'). Ritorna (x, y, nome)."""
    m = _COORDS_RE.match(text or "")
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), m.group(3).strip(" |")


def _farm_add(acc: str, x: int, y: int, name: str = "", is_oasis: bool = False) -> str:
    result, code = _api_post(
        "/api/farm-targets",
        {
            "account_id": acc,
            "op": "add",
            "x": x,
            "y": y,
            "name": name,
            "is_oasis": is_oasis,
        },
    )
    return _reply_status(result, code)


_FEED_RESOURCES = ("wood", "clay", "iron", "crop")
_FEED_RES_LABELS = {
    "wood": "🪵 Legno", "clay": "🧱 Argilla",
    "iron": "⚙️ Ferro", "crop": "🌾 Grano",
}


def _account_ids() -> set:
    return {
        str(r.get("account_id") or "").strip().lower()
        for r in _accounts_list()
    }


def _village_cfg(acc: str, village) -> dict | None:
    """VillageConfig serializzato (da GET /api/config) per un villaggio.

    `village` puo' essere il dict dello snapshot oppure il nome."""
    data, code = _api_get("/api/config", {"account": acc})
    if code != 200 or not isinstance(data, dict):
        return None
    cfgs = data.get("villages") or {}
    if isinstance(village, dict):
        name = str(village.get("name") or "")
        vid = str(village.get("village_id") or village.get("id") or "")
    else:
        name, vid = str(village or ""), ""
    if vid and vid in cfgs:
        return cfgs[vid]
    if name in cfgs:
        return cfgs[name]
    low = name.strip().lower()
    for c in cfgs.values():
        if str(c.get("name") or "").strip().lower() == low:
            return c
    return None


def _short_val(v, limit: int = 80) -> str:
    """Valore config in forma compatta per il diff di risposta."""
    if v is None:
        return "auto"
    if isinstance(v, bool):
        return "ON" if v else "OFF"
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    s = json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else str(v)
    if len(s) > limit:
        s = s[: limit - 1] + "…"
    return s


def _patch_reply(result: dict, code: int, label: str = "") -> str:
    """Risposta di un PATCH /api/config: eco del diff old→new.

    Per ogni chiave applicata mostra 'vecchio → nuovo' (o 'nuovo' se
    il valore era identico), piu' eventuali warnings del server — cosi'
    chi comanda vede subito l'impostazione effettiva.
    """
    if result.get("status") != "saved":
        return _reply_status(result, code)
    applied = result.get("applied") or {}
    diff = result.get("diff") or {}
    lines = [f"[saved] {label or 'config'}"]
    for key in sorted(applied):
        d = diff.get(key)
        if d:
            lines.append(
                f"  {key}: {_short_val(d.get('old'))} → "
                f"{_short_val(applied[key])}"
            )
        else:
            lines.append(f"  {key}: {_short_val(applied[key])} (invariato)")
    warnings = result.get("warnings") or []
    if warnings:
        lines.append("⚠ " + "; ".join(str(w) for w in warnings))
    return "\n".join(lines)


def _cfg_patch(acc: str, village_name: str, patch: dict) -> str:
    result, code = _api_post(
        "/api/config",
        {
            "account_id": acc,
            "section": "village",
            "village": village_name,
            "patch": patch,
        },
    )
    return _patch_reply(result, code, f"{village_name} [{acc}]")


def _feed_usage() -> str:
    return (
        "Uso: /feed <villaggio>[ | acc]\n"
        "      /feed res <villaggio> <wood,clay,iron,crop|all|none>[ | acc]\n"
        "      /feed role <villaggio> <feeder|standard>[ | acc]\n"
        "      /feed to <villaggio> <v1,v2|none>[ | acc]\n"
        "      /feed keep <villaggio> <qty|0.x|auto>[ | acc]\n"
        "keep: 10000 = 10k per risorsa, 0.25 = 25% capienza, auto = proporzionale"
    )


def _keep_label(keep) -> str:
    """Etichetta resource_keep: 0 = auto proporzionale, <1 = frazione capienza."""
    try:
        k = float(keep or 0)
    except (TypeError, ValueError):
        k = 0.0
    if k <= 0:
        return "auto (proporzionale)"
    if k < 1:
        return f"{k:g} ({k * 100:g}% capienza)"
    return f"{int(k):,}".replace(",", ".")


def _req_label(req) -> str:
    if req is None:
        return "auto (tutte le risorse)"
    if not req:
        return "nessuna (invii bloccati)"
    return ", ".join(str(r) for r in req)


def _cmd_feed(args: str) -> str:
    """Gestione rifornimenti: risorse richieste, ruolo feeder, destinatari."""
    rest = args.strip()
    if not rest:
        return _feed_usage()
    acc = ""
    if "|" in rest:
        left, _, right = rest.rpartition("|")
        if right.strip().lower() in _account_ids():
            acc, rest = right.strip(), left.strip()
    if not acc:
        acc = _default_account()
    tokens = rest.split()
    head = tokens[0].lower() if tokens else ""
    if head in ("res", "role", "to", "keep") and len(tokens) >= 2:
        sub, val = head, tokens[-1]
        village = " ".join(tokens[1:-1])
        if not village:
            return _feed_usage()
    else:
        sub, village, val = "", rest, ""

    if sub == "res":
        lv = val.strip().lower()
        if lv in ("all", "auto", "tutte"):
            return _cfg_patch(acc, village, {"feed_requested_resources": None})
        if lv in ("none", "nessuna", "off", "0"):
            return _cfg_patch(acc, village, {"feed_requested_resources": []})
        picked = [r for r in re.split(r"[,\s]+", lv) if r]
        bad = [r for r in picked if r not in _FEED_RESOURCES]
        if bad or not picked:
            return (
                f"Risorse non valide: {bad or val} "
                "(usa wood,clay,iron,crop | all | none)"
            )
        return _cfg_patch(acc, village, {"feed_requested_resources": picked})
    if sub == "role":
        lv = val.strip().lower()
        if lv not in ("feeder", "standard"):
            return "Ruolo non valido: usa feeder | standard"
        return _cfg_patch(acc, village, {"role": lv})
    if sub == "to":
        lv = val.strip().lower()
        if lv in ("none", "off", "0"):
            return _cfg_patch(acc, village, {"target_villages": []})
        picked = [t for t in re.split(r"[,\s]+", val) if t]
        if not picked:
            return _feed_usage()
        return _cfg_patch(acc, village, {"target_villages": picked})
    if sub == "keep":
        lv = val.strip().lower().replace(",", ".")
        if lv in ("auto", "none", "off", "nessuna"):
            keep = 0.0
        else:
            try:
                keep = float(lv)
            except ValueError:
                return (
                    "Valore keep non valido: usa una quantita' (es. 10000), "
                    "una frazione (es. 0.25) o 'auto'"
                )
            if keep < 0:
                return "Il keep non puo' essere negativo."
        return _cfg_patch(acc, village, {"resource_keep": keep})

    # solo stato
    cfg = _village_cfg(acc, village)
    if cfg is None:
        return (
            f"Nessuna config per '{village}' (verra' creata al primo patch)."
        )
    targets = [
        str(t) for t in (cfg.get("target_villages") or []) if str(t).strip()
    ]
    return (
        f"📦 {village} [{acc}]\n"
        f"ruolo: {cfg.get('role') or 'standard'}\n"
        f"richiede: {_req_label(cfg.get('feed_requested_resources'))}\n"
        f"destinatari surplus: {', '.join(targets) or '—'}\n"
        f"riserva keep: {_keep_label(cfg.get('resource_keep'))}"
    )


def _troops_usage() -> str:
    return (
        "Uso: /troops <villaggio>[ | acc]\n"
        "      /troops set <villaggio> <unità=qty,...|none>[ | acc]\n"
        "      /troops types <villaggio> <u1,u2|all|none>[ | acc]\n"
        "      /troops reset <villaggio>[ | acc]\n"
        "Esempio: /troops set Vibo Valentia imperiano=50,paladino=30\n"
        "(i nomi o le chiavi tN sono risolti per tribù)"
    )


def _cmd_troops(args: str) -> str:
    """Obiettivi e tipologie di addestramento per villaggio.

    `troop_targets` = quota target per unita' (chiave tN o nome unita'):
    lo Smart Troop Replenishment rimpiazza le perdite fino al target
    (deficit = target - truppe a casa - in coda). `priority_units` =
    whitelist dei tipi addestrabili dal modulo surplus.
    """
    rest = args.strip()
    if not rest:
        return _troops_usage()
    acc = ""
    if "|" in rest:
        left, _, right = rest.rpartition("|")
        if right.strip().lower() in _account_ids():
            acc, rest = right.strip(), left.strip()
    if not acc:
        acc = _default_account()
    tokens = rest.split()
    head = tokens[0].lower() if tokens else ""
    if head in ("set", "types", "reset") and len(tokens) >= 2:
        sub = head
        if sub == "reset":
            village, val = " ".join(tokens[1:]), ""
        else:
            village, val = " ".join(tokens[1:-1]), tokens[-1]
        if not village:
            return _troops_usage()
    else:
        sub, village, val = "", rest, ""

    if sub == "set":
        lv = val.strip()
        if lv.lower() in ("none", "off", "0", "reset"):
            return _cfg_patch(acc, village, {"troop_targets": {}})
        targets: dict[str, int] = {}
        bad: list[str] = []
        for pair in re.split(r"[,\s]+", lv):
            if not pair:
                continue
            name, sep, qty = pair.partition("=")
            if not sep:
                name, sep, qty = pair.partition(":")
            name, qty = name.strip(), qty.strip()
            if not name or not qty.isdigit() or int(qty) <= 0:
                bad.append(pair)
                continue
            targets[name] = int(qty)
        if bad or not targets:
            return (
                f"Target non validi: {bad or val} "
                "(usa unità=qty,unità=qty — es. imperiano=50,falange=100)"
            )
        return _cfg_patch(acc, village, {"troop_targets": targets})
    if sub == "types":
        lv = val.strip().lower()
        if lv in ("all", "auto", "tutte", "none", "off", "0"):
            return _cfg_patch(
                acc, village, {"priority_units": [], "allowed_units": []}
            )
        picked = [t for t in re.split(r"[,\s]+", val) if t]
        if not picked:
            return _troops_usage()
        return _cfg_patch(
            acc,
            village,
            {"priority_units": picked, "allowed_units": list(picked)},
        )
    if sub == "reset":
        return _cfg_patch(
            acc,
            village,
            {"troop_targets": {}, "priority_units": [], "allowed_units": []},
        )

    # solo stato
    cfg = _village_cfg(acc, village)
    if cfg is None:
        return (
            f"Nessuna config per '{village}' (verra' creata al primo patch)."
        )
    tt = cfg.get("troop_targets") or {}
    units = cfg.get("priority_units") or cfg.get("allowed_units") or []
    tt_txt = ", ".join(f"{k}={v}" for k, v in tt.items()) or "—"
    return (
        f"⚔️ {village} [{acc}]\n"
        f"target truppe: {tt_txt}\n"
        f"tipi autorizzati: {', '.join(units) or 'tutti (auto)'}"
    )


def _cmd_addfarm(args: str) -> str:
    """Aggiunge un Custom Farm Target manuale (subito 'approved').

    La separazione '| account' e' ambigua con la coordinata y: si stacca
    solo se la parte a destra dell'ultimo '|' NON e' un numero.
    """
    rest = args.strip()
    acc = ""
    if "|" in rest:
        left, _, right = rest.rpartition("|")
        if right.strip() and not right.strip().lstrip("-").isdigit():
            acc, rest = right.strip(), left.strip()
    if not acc:
        acc = _default_account()
    coords = _parse_coords(rest)
    if coords is None:
        return (
            "Uso: /addfarm <x|y> [nome][ | account]\n"
            "Esempio: /addfarm 12|-34 Tropea"
        )
    x, y, name = coords
    return _farm_add(acc, x, y, name)


_COMMANDS = {
    "start": _cmd_help,
    "help": _cmd_help,
    "accounts": _cmd_accounts,
    "status": _cmd_status,
    "pause": _worker_cmd("PAUSE_ALL"),
    "resume": _worker_cmd("RESUME_ALL"),
    "stop": _worker_cmd("STOP_PID"),
    "run": _worker_cmd("START_ALL"),
    "tick": _agent_cmd("FORCE_TICK"),
    "dodgetarget": _cmd_dodgetarget,
    "celebrate": _village_cmd("START_CELEBRATION"),
    "farms": _cmd_farms,
    "approve": _farm_op("approve"),
    "reject": _farm_op("reject"),
    "blacklist": _farm_op("blacklist"),
    "restore": _farm_op("restore"),
    "addfarm": _cmd_addfarm,
    "feed": _cmd_feed,
    "troops": _cmd_troops,
    "intel": _cmd_intel,
    "ask": _cmd_ask,
}


# ---------------------------------------------------------------------------
# Menu a bottoni: builders, dispatcher callback, input pending
# ---------------------------------------------------------------------------
# chat_id -> (tipo_input, account): la prossima riga di testo libero della
# chat viene interpretata come input per quell'azione (ask, dodge custom).
_PENDING: dict[int, tuple[str, str]] = {}


def _kb_main() -> list:
    return [
        [_btn("📊 Stato", "ap:st"), _btn("🛡 Intel", "ap:in")],
        [_btn("🎯 Farm targets", "ap:f"), _btn("⚙️ Azioni agente", "ap:acts")],
        [_btn("🎉 Celebra", "ap:cv"), _btn("🏃 Dodge target", "ap:dv")],
        [_btn("📦 Rifornimenti", "ap:sup"), _btn("⚔️ Truppe", "ap:tr")],
        [_btn("🤖 Chiedi all'AI", "ap:ask"), _btn("👥 Accounts", "accts")],
    ]


def _accounts_list() -> list:
    data, _ = _api_get("/api/workers")
    return data.get("workers") or []


def _kb_account_picker(dest: str) -> list:
    kb = [
        [_btn(str(r.get("account_id") or "?"), f"ap:{dest}:{r.get('account_id')}")]
        for r in _accounts_list()
    ]
    kb.append([_btn("« Menu", "menu")])
    return kb


def _kb_actions(acc: str) -> list:
    return [
        [_btn("⏸ Pausa", f"w:PAUSE_ALL:{acc}"),
         _btn("▶️ Riprendi", f"w:RESUME_ALL:{acc}")],
        [_btn("🔁 Tick ora", f"tick:{acc}")],
        [_btn("⏹ Stop worker", f"w:STOP_PID:{acc}"),
         _btn("🟢 Avvia worker", f"w:START_ALL:{acc}")],
        [_btn("⏸ Pausa TUTTI", "w:PAUSE_ALL:all"),
         _btn("▶️ Riprendi TUTTI", "w:RESUME_ALL:all")],
        [_btn("« Menu", "menu")],
    ]


def _villages(acc: str) -> list:
    snap, code = _api_get("/api/dashboard-state", {"account": acc})
    if code != 200 or not isinstance(snap, dict):
        return []
    return snap.get("villages") or []


def _kb_villages(acc: str, cb: str) -> list:
    vs = _villages(acc)
    kb = [
        [_btn(str(v.get("name") or "?"), f"{cb}:{acc}:{i}")]
        for i, v in enumerate(vs[:15])
    ]
    if not kb:
        kb.append([_btn("(nessun villaggio nello snapshot)", "menu")])
    kb.append([_btn("« Menu", "menu")])
    return kb


def _kb_dodge(acc: str) -> list:
    kb = _kb_villages(acc, "dt")[:-1]
    kb.append([_btn("🤖 Auto (villaggio più vicino)", f"dto:{acc}")])
    kb.append([_btn("✍️ Inserisci nome o x|y", f"dtx:{acc}")])
    kb.append([_btn("« Menu", "menu")])
    return kb


def _pending_farms(acc: str) -> list:
    data, _ = _api_get("/api/farm-targets", {"account": acc})
    return [t for t in data.get("targets") or [] if t.get("status") == "pending"]


def _farm_view(acc: str) -> tuple[str, list]:
    data, code = _api_get("/api/farm-targets", {"account": acc})
    pending = [t for t in data.get("targets") or [] if t.get("status") == "pending"]
    counts = data.get("counts") or {}
    if not pending:
        return (
            f"Nessun farm target pending per {acc} (HTTP {code}).",
            _kb_farm_footer(acc),
        )
    head = "Farm " + acc + ": " + ", ".join(
        f"{k}={v}" for k, v in sorted(counts.items()) if v
    )
    kb = []
    for i, t in enumerate(pending[:12]):
        label = (
            f"{t.get('id')} ({t.get('x')}|{t.get('y')}) "
            f"{t.get('name') or '?'} pop{t.get('population', '?')}"
        )
        kb.append([_btn(label[:60], f"fo:{acc}:{i}")])
    if len(pending) > 12:
        head += f"\n(+{len(pending) - 12} altri: usa /farms {acc})"
    kb.extend(_kb_farm_footer(acc))
    return head + "\nTocca un target per approvare/rifiutare:", kb


def _farm_op_view(acc: str, i: int) -> tuple[str, list]:
    pending = _pending_farms(acc)
    if i >= len(pending):
        return _farm_view(acc)
    t = pending[i]
    txt = (
        f"{t.get('id')} ({t.get('x')}|{t.get('y')}) {t.get('name') or '?'}\n"
        f"pop {t.get('population', '?')} · "
        f"loot~{t.get('estimated_loot', '?')} · "
        f"dist {t.get('distance', '?')}"
    )
    kb = [
        [_btn("✅ Approva", f"fa:approve:{acc}:{i}"),
         _btn("❌ Rifiuta", f"fa:reject:{acc}:{i}")],
        [_btn("⛔ Blacklist", f"fa:blacklist:{acc}:{i}")],
        [_btn("« Farm", f"ap:f:{acc}")],
    ]
    return txt, kb


def _farm_apply(op: str, acc: str, i: int) -> str:
    pending = _pending_farms(acc)
    if i >= len(pending):
        return "Target non più in lista (già processato?)."
    tid = pending[i].get("id")
    return _farm_op(op)(f"{tid} | {acc}")


def _kb_farm_footer(acc: str) -> list:
    """Riga finale delle schermate farm: aggiungi / lista completa / nav."""
    return [
        [_btn("➕ Villaggio", f"fadd:{acc}:0"),
         _btn("➕ Oasi", f"fadd:{acc}:1"),
         _btn("📋 Tutti", f"fall:{acc}")],
        [_btn("🔄", f"ap:f:{acc}"), _btn("« Menu", "menu")],
    ]


def _farm_all_view(acc: str) -> tuple[str, list]:
    """Lista di TUTTI i target (ogni stato): per bloccare/ripristinare."""
    data, code = _api_get("/api/farm-targets", {"account": acc})
    targets = data.get("targets") or []
    if not targets:
        return (
            f"Nessun farm target per {acc} (HTTP {code}).",
            _kb_farm_footer(acc),
        )
    icons = {
        "pending": "⏳", "approved": "✅",
        "rejected": "❌", "blacklisted": "⛔",
    }
    lines = [f"Farm targets {acc} ({len(targets)}):"]
    kb = []
    for t in targets[:14]:
        icon = icons.get(str(t.get("status")), "?")
        label = (
            f"{icon} ({t.get('x')}|{t.get('y')}) "
            f"{t.get('name') or '?'}"
        )
        kb.append([_btn(label[:60], f"ft:{t.get('id')}:{acc}")])
    if len(targets) > 14:
        lines.append(f"(+{len(targets) - 14} altri: usa la dashboard)")
    kb.extend(_kb_farm_footer(acc))
    return "\n".join(lines), kb


def _farm_target_view(acc: str, tid: str) -> tuple[str, list]:
    """Dettaglio di un target per id, con azioni coerenti col suo stato."""
    data, _ = _api_get("/api/farm-targets", {"account": acc})
    t = next(
        (r for r in data.get("targets") or [] if str(r.get("id")) == tid),
        None,
    )
    if t is None:
        return _farm_all_view(acc)
    st = str(t.get("status") or "?")
    txt = (
        f"{t.get('id')} ({t.get('x')}|{t.get('y')}) {t.get('name') or '?'}\n"
        f"stato: {st} · pop {t.get('population', '?')} · "
        f"loot~{t.get('estimated_loot', '?')} · "
        f"dist {t.get('distance', '?')}"
    )
    row = []
    if st != "approved":
        row.append(_btn("✅ Approva", f"fta:approve:{tid}:{acc}"))
    if st == "pending":
        row.append(_btn("❌ Rifiuta", f"fta:reject:{tid}:{acc}"))
    if st != "blacklisted":
        row.append(_btn("⛔ Blacklist", f"fta:blacklist:{tid}:{acc}"))
    if st in ("rejected", "blacklisted"):
        row.append(_btn("♻️ Ripristina", f"fta:restore:{tid}:{acc}"))
    kb = [row] if row else []
    kb.append([_btn("« Lista", f"fall:{acc}"), _btn("« Menu", "menu")])
    return txt, kb


def _supply_view(acc: str, i: int) -> tuple[str, list]:
    """Schermata rifornimenti di un villaggio: risorse richieste, ruolo
    feeder e destinatari del surplus."""
    vs = _villages(acc)
    if not vs:
        return (
            f"Snapshot non disponibile per {acc}.",
            [[_btn("« Menu", "menu")]],
        )
    if i >= len(vs):
        return (
            "Villaggio non più nella lista.",
            _kb_villages(acc, "sup"),
        )
    v = vs[i]
    name = str(v.get("name") or "?")
    cfg = _village_cfg(acc, v) or {}
    role = str(cfg.get("role") or "standard")
    req = cfg.get("feed_requested_resources")
    targets = [
        str(t) for t in (cfg.get("target_villages") or [])
        if str(t).strip()
    ]
    lines = [
        f"📦 {name} ({acc})",
        f"ruolo: {role}",
        f"richiede: {_req_label(req)}",
        f"destinatari surplus: {', '.join(targets) or '—'}",
        f"riserva keep: {_keep_label(cfg.get('resource_keep'))}",
    ]
    sel = set(_FEED_RESOURCES) if req is None else {str(r) for r in req}
    res_row = [
        _btn(
            ("✅ " if r in sel else "◻️ ") + _FEED_RES_LABELS[r],
            f"suf:{acc}:{i}:{r}",
        )
        for r in _FEED_RESOURCES
    ]
    kb = [res_row[:2], res_row[2:]]
    kb.append([_btn("🌐 Auto (tutte)", f"suf:{acc}:{i}:all")])
    kb.append([
        _btn(
            "🚚 Ruolo feeder: ON" if role == "feeder"
            else "🚚 Ruolo feeder: OFF",
            f"sur:{acc}:{i}",
        ),
        _btn("🔒 Riserva keep", f"suk:{acc}:{i}"),
    ])
    low_t = {t.strip().lower() for t in targets}
    for j, tv in enumerate(vs[:14]):
        if j == i:
            continue
        tname = str(tv.get("name") or "?")
        mark = "✅" if tname.strip().lower() in low_t else "◻️"
        kb.append([_btn(f"{mark} {tname}", f"sut:{acc}:{i}:{j}")])
    kb.append([_btn("« Villaggi", f"ap:sup:{acc}"), _btn("« Menu", "menu")])
    return "\n".join(lines), kb


def _supply_toggle_res(acc: str, i: int, res: str) -> str:
    vs = _villages(acc)
    if i >= len(vs):
        return "Villaggio non trovato."
    name = str(vs[i].get("name") or "")
    cur = (_village_cfg(acc, vs[i]) or {}).get("feed_requested_resources")
    if res == "all":
        new = None
    else:
        current = list(_FEED_RESOURCES if cur is None else cur)
        if res in current:
            current.remove(res)
        else:
            current.append(res)
        new = [r for r in _FEED_RESOURCES if r in current]
        if new == list(_FEED_RESOURCES):
            new = None   # tutte selezionate = auto
    return _cfg_patch(acc, name, {"feed_requested_resources": new})


def _supply_toggle_role(acc: str, i: int) -> str:
    vs = _villages(acc)
    if i >= len(vs):
        return "Villaggio non trovato."
    name = str(vs[i].get("name") or "")
    cur = str((_village_cfg(acc, vs[i]) or {}).get("role") or "standard")
    new = "standard" if cur == "feeder" else "feeder"
    return _cfg_patch(acc, name, {"role": new})


def _supply_toggle_target(acc: str, i: int, j: int) -> str:
    vs = _villages(acc)
    if i >= len(vs) or j >= len(vs):
        return "Villaggio non trovato."
    name = str(vs[i].get("name") or "")
    tname = str(vs[j].get("name") or "")
    cur = [
        str(t) for t in
        ((_village_cfg(acc, vs[i]) or {}).get("target_villages") or [])
    ]
    tlow = tname.strip().lower()
    if tlow in {t.strip().lower() for t in cur}:
        cur = [t for t in cur if t.strip().lower() != tlow]
    else:
        cur.append(tname)
    return _cfg_patch(acc, name, {"target_villages": cur})


def _troops_view(acc: str, i: int) -> tuple[str, list]:
    """Schermata truppe di un villaggio: target per unita'
    (troop_targets) e tipi addestrabili (priority_units)."""
    vs = _villages(acc)
    if not vs:
        return (
            f"Snapshot non disponibile per {acc}.",
            [[_btn("« Menu", "menu")]],
        )
    if i >= len(vs):
        return (
            "Villaggio non più nella lista.",
            _kb_villages(acc, "tr"),
        )
    v = vs[i]
    name = str(v.get("name") or "?")
    cfg = _village_cfg(acc, v) or {}
    tt = cfg.get("troop_targets") or {}
    units = cfg.get("priority_units") or cfg.get("allowed_units") or []
    lines = [
        f"⚔️ {name} ({acc})",
        "target truppe: "
        + (", ".join(f"{k}={v}" for k, v in tt.items()) or "—"),
        "tipi autorizzati: " + (", ".join(units) or "tutti (auto)"),
    ]
    kb = [
        [_btn("🎯 Imposta target", f"trs:{acc}:{i}"),
         _btn("📋 Imposta tipi", f"trt:{acc}:{i}")],
        [_btn("♻️ Reset", f"trr:{acc}:{i}")],
        [_btn("« Villaggi", f"ap:tr:{acc}"), _btn("« Menu", "menu")],
    ]
    return "\n".join(lines), kb


# ---------------------------------------------------------------------------
# Selezione truppe a bottoni (niente nomi da digitare)
# ---------------------------------------------------------------------------
# Nomi ufficiali delle unita' per tribu' — copia standalone di
# models.STATIC_TROOP_LABELS (il bot non importa il progetto per design).
_UNIT_LABELS: dict[str, str] = {
    # Romani (t1-t10)
    "t1": "Legionario", "t2": "Pretoriano", "t3": "Imperiano",
    "t4": "Equites Legatus", "t5": "Equites Imperatoris",
    "t6": "Equites Caesaris", "t7": "Ariete", "t8": "Catapulta da fuoco",
    "t9": "Senatore", "t10": "Colono",
    # Teutoni (t11-t20)
    "t11": "Mazziere", "t12": "Lanciere", "t13": "Guerriero con l'ascia",
    "t14": "Spia", "t15": "Paladino", "t16": "Cavaliere Teutonico",
    "t17": "Ariete", "t18": "Catapulta", "t19": "Capotribù", "t20": "Colono",
    # Galli (t21-t30)
    "t21": "Falange", "t22": "Spadaccino", "t23": "Tracciatore",
    "t24": "Fulmine di Teutates", "t25": "Cavaliere Druido", "t26": "Eduano",
    "t27": "Ariete", "t28": "Trabucco", "t29": "Comandante", "t30": "Colono",
}

_TRIBE_RANGES: dict[str, range] = {
    "romans": range(1, 11), "romani": range(1, 11),
    "teutons": range(11, 21), "teutoni": range(11, 21),
    "gauls": range(21, 31), "galli": range(21, 31),
}

# chat_id -> set di codici 'tN' selezionati nella tastiera 'Imposta tipi'
_TYPESEL: dict[int, set] = {}


def _account_tribe(acc: str) -> str:
    """Tribu' dell'account ('romans'|'teutons'|'gauls') da /api/config."""
    data, code = _api_get("/api/config", {"account": acc})
    if code == 200 and isinstance(data, dict):
        return str(data.get("tribe") or "").strip().lower()
    return ""


def _tribe_units(tribe: str) -> list[tuple[str, str]]:
    """[(code, label)] delle unita' della tribu'; tutte e 30 se ignota."""
    rng = _TRIBE_RANGES.get(str(tribe or "").strip().lower())
    nums = list(rng) if rng else list(range(1, 31))
    return [(f"t{n}", _UNIT_LABELS[f"t{n}"]) for n in nums]


def _unit_code_of(name: str) -> str:
    """Risolve una voce config ('t3', 'u3', 'imperiano', 'Imperiani') nel
    codice 'tN'; '' se non risolvibile in un'unita' nota."""
    s = str(name or "").strip().lower()
    if not s:
        return ""
    m = re.match(r"^[ut](\d{1,2})$", s)
    if m:
        code = f"t{int(m.group(1))}"
        if code in _UNIT_LABELS:
            return code
    for code, label in _UNIT_LABELS.items():
        low = label.lower()
        if (
            s == low
            or s == low + "i"
            or (len(low) > 1 and s == low[:-1] + "i")
            or (len(low) > 1 and s == low[:-1] + "e")
        ):
            return code
    return ""


def _typesel_init(acc: str, i: int) -> set:
    """Selezione iniziale della tastiera tipi: codici delle unita' gia'
    in whitelist (priority_units/allowed_units)."""
    vs = _villages(acc)
    cfg = _village_cfg(acc, vs[i]) or {} if i < len(vs) else {}
    raw = cfg.get("priority_units") or cfg.get("allowed_units") or []
    return {
        c for c in (_unit_code_of(x) for x in raw)
        if c in _UNIT_LABELS
    }


def _typesel_kb(acc: str, i: int, sel: set) -> tuple[str, list]:
    """Tastiera multi-toggle delle unita' addestrabili."""
    vs = _villages(acc)
    name = str(vs[i].get("name") or "?") if i < len(vs) else "?"
    rows: list = []
    row: list = []
    for code, label in _tribe_units(_account_tribe(acc)):
        mark = "✅" if code in sel else "▫️"
        row.append(_btn(f"{mark} {label}", f"ttg:{acc}:{i}:{code}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(
        [
            _btn("✔️ Conferma", f"ttc:{acc}:{i}"),
            _btn("🌐 Tutte (auto)", f"tta:{acc}:{i}"),
        ]
    )
    rows.append(
        [
            _btn("✏️ Testo libero", f"ttft:{acc}:{i}"),
            _btn("« Annulla", f"tr:{acc}:{i}"),
        ]
    )
    cur = len(sel)
    text = (
        f"📋 Tipi addestrabili — {name} ({acc})\n"
        "Tocca le unità per selezionarle, poi Conferma.\n"
        f"Selezionate: {cur if cur else 'tutte (auto)'}"
    )
    return text, rows


def _typesel_apply(acc: str, i: int, sel: set) -> str:
    """Scrive priority_units/allowed_units dalla selezione corrente.

    Le voci config custom non risolvibili in un codice unita' (alias
    generici tipo 'cavalleria') vengono conservate."""
    vs = _villages(acc)
    if i >= len(vs):
        return "Villaggio non trovato (snapshot cambiato?)."
    name = str(vs[i].get("name") or "")
    cfg = _village_cfg(acc, vs[i]) or {}
    raw = [
        str(x)
        for x in (cfg.get("priority_units") or cfg.get("allowed_units") or [])
    ]
    keep = [x for x in raw if not _unit_code_of(x)]
    labels = [
        label
        for code, label in _tribe_units(_account_tribe(acc))
        if code in sel
    ]
    picked = keep + labels
    return _cfg_patch(
        acc,
        name,
        {"priority_units": picked, "allowed_units": list(picked)},
    )


def _target_unit_kb(acc: str, i: int) -> tuple[str, list]:
    """Picker dell'unita' per il target: mostra il target attuale tra ()."""
    vs = _villages(acc)
    name = str(vs[i].get("name") or "?") if i < len(vs) else "?"
    cfg = _village_cfg(acc, vs[i]) or {} if i < len(vs) else {}
    cur: dict[str, int] = {}
    for k, v in (cfg.get("troop_targets") or {}).items():
        c = _unit_code_of(k)
        if c:
            try:
                cur[c] = int(v)
            except (TypeError, ValueError):
                pass
    rows: list = []
    row: list = []
    for code, label in _tribe_units(_account_tribe(acc)):
        tag = f" ({cur[code]})" if code in cur else ""
        row.append(_btn(f"{label}{tag}", f"ttu:{acc}:{i}:{code}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(
        [
            _btn("✏️ Testo libero", f"ttfs:{acc}:{i}"),
            _btn("« Indietro", f"tr:{acc}:{i}"),
        ]
    )
    return (
        f"🎯 Target truppe — {name} ({acc})\n"
        "Quale unità vuoi impostare?",
        rows,
    )


def _target_qty_kb(acc: str, i: int, code: str) -> tuple[str, list]:
    """Preset di quantita' per l'unita' scelta."""
    vs = _villages(acc)
    name = str(vs[i].get("name") or "?") if i < len(vs) else "?"
    label = _UNIT_LABELS.get(code, code)
    cur = ""
    cfg = _village_cfg(acc, vs[i]) or {} if i < len(vs) else {}
    for k, v in (cfg.get("troop_targets") or {}).items():
        if _unit_code_of(k) == code:
            cur = f" (attuale: {v})"
            break
    rows = [
        [
            _btn("10", f"ttq:{acc}:{i}:{code}:10"),
            _btn("30", f"ttq:{acc}:{i}:{code}:30"),
            _btn("50", f"ttq:{acc}:{i}:{code}:50"),
        ],
        [
            _btn("100", f"ttq:{acc}:{i}:{code}:100"),
            _btn("200", f"ttq:{acc}:{i}:{code}:200"),
            _btn("500", f"ttq:{acc}:{i}:{code}:500"),
        ],
        [
            _btn("✏️ Altro valore", f"ttx:{acc}:{i}:{code}"),
            _btn("🗑 Rimuovi", f"ttrm:{acc}:{i}:{code}"),
        ],
        [_btn("« Unità", f"trs:{acc}:{i}")],
    ]
    return (
        f"🎯 {label}{cur} — {name}\nScegli la quantità target:",
        rows,
    )


def _target_apply(acc: str, i: int, code: str, qty: int | None) -> str:
    """Imposta/rimuove il target di una singola unita' fondendo il dict
    troop_targets esistente (le altre unita' restano invariate)."""
    vs = _villages(acc)
    if i >= len(vs):
        return "Villaggio non trovato (snapshot cambiato?)."
    name = str(vs[i].get("name") or "")
    cfg = _village_cfg(acc, vs[i]) or {}
    merged = {
        k: v
        for k, v in (cfg.get("troop_targets") or {}).items()
        if _unit_code_of(k) != code
    }
    label = _UNIT_LABELS.get(code, code)
    if qty is not None and qty > 0:
        merged[label] = int(qty)
    return _cfg_patch(acc, name, {"troop_targets": merged})


def _dest_view(dest: str, acc: str) -> tuple[str, list]:
    """(testo, keyboard) della schermata `dest` per l'account `acc`."""
    if dest == "st":
        return _cmd_status(acc), [
            [_btn("🔄 Aggiorna", f"ap:st:{acc}"), _btn("« Menu", "menu")]
        ]
    if dest == "in":
        return _cmd_intel(acc), [
            [_btn("🔄 Aggiorna", f"ap:in:{acc}"), _btn("« Menu", "menu")]
        ]
    if dest == "f":
        return _farm_view(acc)
    if dest == "acts":
        return f"Azioni su {acc}:", _kb_actions(acc)
    if dest == "cv":
        return "Villaggio da celebrare:", _kb_villages(acc, "ce")
    if dest == "dv":
        return "Dove evacuare le truppe in caso di attacco?", _kb_dodge(acc)
    if dest == "sup":
        return (
            "Villaggio da configurare (rifornimenti):",
            _kb_villages(acc, "sup"),
        )
    if dest == "tr":
        return (
            "Villaggio da configurare (truppe):",
            _kb_villages(acc, "tr"),
        )
    return "Destinazione sconosciuta.", [[_btn("« Menu", "menu")]]


def _handle_callback(token: str, allowed: set[int], cq: dict) -> None:
    cb_id = cq.get("id")
    msg = cq.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    msg_id = msg.get("message_id")
    if chat_id not in allowed:
        _answer_cb(token, cb_id)
        return
    data = str(cq.get("data") or "")
    parts = data.split(":")

    def show(text: str, kb=None, toast: str | None = None) -> None:
        _answer_cb(token, cb_id, toast)
        if msg_id:
            _edit_kb(token, chat_id, msg_id, text, kb)
        else:
            _send_kb(token, chat_id, text, kb)

    try:
        if data in ("menu", "start"):
            _PENDING.pop(chat_id, None)
            show("Menu principale:", _kb_main())
        elif data == "accts":
            show(_cmd_accounts(""), [[_btn("« Menu", "menu")]])
        elif parts[0] == "ap" and len(parts) >= 2:
            dest = parts[1]
            acc = parts[2] if len(parts) > 2 else ""
            if not acc:
                rows = _accounts_list()
                if len(rows) == 1:
                    acc = str(rows[0].get("account_id") or "")
                elif rows:
                    show("Scegli l'account:", _kb_account_picker(dest))
                    return
                else:
                    show("Nessun account configurato.", [[_btn("« Menu", "menu")]])
                    return
            if dest == "ask":
                _PENDING[chat_id] = ("ask", acc)
                show(
                    f"Scrivi la domanda per l'AI (account {acc}):",
                    [[_btn("« Annulla", "menu")]],
                )
                return
            text, kb = _dest_view(dest, acc)
            show(text, kb)
        elif parts[0] == "w" and len(parts) == 3:
            action, target = parts[1], parts[2]
            reply = _worker_cmd(action)(target)
            show(
                reply,
                _kb_actions(target) if target != "all" else _kb_main(),
                toast=reply[:150],
            )
        elif parts[0] == "tick" and len(parts) == 2:
            reply = _agent_cmd("FORCE_TICK")(parts[1])
            show(reply, _kb_actions(parts[1]), toast=reply[:150])
        elif parts[0] == "fo" and len(parts) == 3:
            text, kb = _farm_op_view(parts[1], int(parts[2]))
            show(text, kb)
        elif parts[0] == "fa" and len(parts) == 4:
            reply = _farm_apply(parts[1], parts[2], int(parts[3]))
            text, kb = _farm_view(parts[2])
            show(f"{reply}\n\n{text}", kb, toast=reply[:150])
        elif parts[0] == "ce" and len(parts) == 3:
            acc, i = parts[1], int(parts[2])
            vs = _villages(acc)
            name = vs[i].get("name") if i < len(vs) else ""
            reply = (
                _village_cmd("START_CELEBRATION")(f"{name} | {acc}")
                if name else "Villaggio non trovato (snapshot cambiato?)."
            )
            show(reply, [[_btn("« Menu", "menu")]], toast=reply[:150])
        elif parts[0] == "dt" and len(parts) == 3:
            acc, i = parts[1], int(parts[2])
            vs = _villages(acc)
            name = vs[i].get("name") if i < len(vs) else ""
            reply = (
                _cmd_dodgetarget(f"{name} | {acc}")
                if name else "Villaggio non trovato (snapshot cambiato?)."
            )
            show(reply, [[_btn("« Menu", "menu")]], toast=reply[:150])
        elif parts[0] == "dto" and len(parts) == 2:
            reply = _cmd_dodgetarget(f"off | {parts[1]}")
            show(reply, [[_btn("« Menu", "menu")]], toast=reply[:150])
        elif parts[0] == "dtx" and len(parts) == 2:
            acc = parts[1]
            _PENDING[chat_id] = ("dodge", acc)
            cfg, _ = _api_get("/api/config", {"account": acc})
            cur = str(
                (cfg.get("defense") or {}).get("dodge_target") or ""
            ) or "auto (villaggio più vicino)"
            show(
                f"🏃 Dodge target [{acc}] — attuale: {cur}\n"
                "Scrivi il villaggio o le coordinate x|y (es. 12|-34):",
                [[_btn("« Annulla", "menu")]],
            )
        elif parts[0] == "fall" and len(parts) == 2:
            text, kb = _farm_all_view(parts[1])
            show(text, kb)
        elif parts[0] == "fadd" and len(parts) == 3:
            acc, is_oasis = parts[1], parts[2] == "1"
            _PENDING[chat_id] = (
                "farmadd_oasis" if is_oasis else "farmadd", acc
            )
            kind = "oasi" if is_oasis else "villaggio"
            show(
                f"Scrivi le coordinate del {kind} da aggiungere ai "
                f"farm target (es. 12|-34 oppure 12|-34 Nome):",
                [[_btn("« Annulla", f"ap:f:{acc}")]],
            )
        elif parts[0] == "ft" and len(parts) == 3:
            text, kb = _farm_target_view(parts[2], parts[1])
            show(text, kb)
        elif parts[0] == "fta" and len(parts) == 4:
            op, tid, acc = parts[1], parts[2], parts[3]
            reply = _farm_op(op)(f"{tid} | {acc}")
            text, kb = _farm_target_view(acc, tid)
            show(f"{reply}\n\n{text}", kb, toast=reply[:150])
        elif parts[0] == "sup" and len(parts) == 3:
            text, kb = _supply_view(parts[1], int(parts[2]))
            show(text, kb)
        elif parts[0] == "suf" and len(parts) == 4:
            acc, i, res = parts[1], int(parts[2]), parts[3]
            reply = _supply_toggle_res(acc, i, res)
            text, kb = _supply_view(acc, i)
            show(f"{reply}\n\n{text}", kb, toast=reply[:150])
        elif parts[0] == "sur" and len(parts) == 3:
            acc, i = parts[1], int(parts[2])
            reply = _supply_toggle_role(acc, i)
            text, kb = _supply_view(acc, i)
            show(f"{reply}\n\n{text}", kb, toast=reply[:150])
        elif parts[0] == "sut" and len(parts) == 4:
            acc, i, j = parts[1], int(parts[2]), int(parts[3])
            reply = _supply_toggle_target(acc, i, j)
            text, kb = _supply_view(acc, i)
            show(f"{reply}\n\n{text}", kb, toast=reply[:150])
        elif parts[0] == "suk" and len(parts) == 3:
            acc, i = parts[1], int(parts[2])
            _PENDING[chat_id] = ("supkeep", f"{acc}:{i}")
            vs = _villages(acc)
            vname = vs[i].get("name") if i < len(vs) else "il villaggio"
            cur = (
                _keep_label(
                    (_village_cfg(acc, vs[i]) or {}).get("resource_keep")
                )
                if i < len(vs) else "?"
            )
            show(
                f"🔒 Riserva keep di {vname} — attuale: {cur}\n"
                "Scrivi il nuovo valore: quantita' per risorsa "
                "(es. 10000), frazione di capienza (es. 0.25) "
                "oppure 'auto' per la soglia proporzionale.",
                [[_btn("« Annulla", f"sup:{acc}:{i}")]],
            )
        elif parts[0] == "tr" and len(parts) == 3:
            _TYPESEL.pop(chat_id, None)
            text, kb = _troops_view(parts[1], int(parts[2]))
            show(text, kb)
        # --- Target truppe: picker unita' -> preset quantita' ---
        elif parts[0] == "trs" and len(parts) == 3:
            _TYPESEL.pop(chat_id, None)
            text, kb = _target_unit_kb(parts[1], int(parts[2]))
            show(text, kb)
        elif parts[0] == "ttu" and len(parts) == 4:
            text, kb = _target_qty_kb(parts[1], int(parts[2]), parts[3])
            show(text, kb)
        elif parts[0] == "ttq" and len(parts) == 5:
            acc, i, code = parts[1], int(parts[2]), parts[3]
            qty = int(parts[4]) if parts[4].isdigit() else 0
            reply = _target_apply(acc, i, code, qty)
            text, kb = _troops_view(acc, i)
            show(f"{reply}\n\n{text}", kb, toast=reply[:150])
        elif parts[0] == "ttrm" and len(parts) == 4:
            acc, i, code = parts[1], int(parts[2]), parts[3]
            reply = _target_apply(acc, i, code, None)
            text, kb = _troops_view(acc, i)
            show(f"{reply}\n\n{text}", kb, toast=reply[:150])
        elif parts[0] == "ttx" and len(parts) == 4:
            acc, i, code = parts[1], int(parts[2]), parts[3]
            _PENDING[chat_id] = ("troopqty", f"{acc}:{i}:{code}")
            label = _UNIT_LABELS.get(code, code)
            show(
                f"✏️ Scrivi la quantità target per {label} "
                "(numero intero, 0 = rimuovi):",
                [[_btn("« Annulla", f"ttu:{acc}:{i}:{code}")]],
            )
        elif parts[0] == "ttfs" and len(parts) == 3:
            acc, i = parts[1], int(parts[2])
            _PENDING[chat_id] = ("troopset", f"{acc}:{i}")
            vs = _villages(acc)
            name = vs[i].get("name") if i < len(vs) else "il villaggio"
            cfg = _village_cfg(acc, vs[i]) or {} if i < len(vs) else {}
            tt = cfg.get("troop_targets") or {}
            cur = ", ".join(f"{k}={v}" for k, v in tt.items()) or "—"
            show(
                f"⚔️ {name} — attuale: {cur}\n"
                "Scrivi i target per unità "
                "(es. imperiano=50,paladino=30 — 'none' per azzerare):",
                [[_btn("« Annulla", f"tr:{acc}:{i}")]],
            )
        # --- Tipi addestrabili: tastiera multi-toggle ---
        elif parts[0] == "trt" and len(parts) == 3:
            acc, i = parts[1], int(parts[2])
            _TYPESEL[chat_id] = _typesel_init(acc, i)
            text, kb = _typesel_kb(acc, i, _TYPESEL[chat_id])
            show(text, kb)
        elif parts[0] == "ttg" and len(parts) == 4:
            acc, i, code = parts[1], int(parts[2]), parts[3]
            sel = _TYPESEL.setdefault(
                chat_id, _typesel_init(acc, i)
            )
            if code in sel:
                sel.discard(code)
            else:
                sel.add(code)
            text, kb = _typesel_kb(acc, i, sel)
            show(text, kb)
        elif parts[0] == "ttc" and len(parts) == 3:
            acc, i = parts[1], int(parts[2])
            sel = _TYPESEL.pop(chat_id, set())
            reply = _typesel_apply(acc, i, sel)
            text, kb = _troops_view(acc, i)
            show(f"{reply}\n\n{text}", kb, toast=reply[:150])
        elif parts[0] == "tta" and len(parts) == 3:
            acc, i = parts[1], int(parts[2])
            _TYPESEL.pop(chat_id, None)
            vs = _villages(acc)
            name = str(vs[i].get("name") or "") if i < len(vs) else ""
            reply = (
                _cfg_patch(
                    acc, name,
                    {"priority_units": [], "allowed_units": []},
                )
                if name
                else "Villaggio non trovato (snapshot cambiato?)."
            )
            text, kb = _troops_view(acc, i)
            show(f"{reply}\n\n{text}", kb, toast=reply[:150])
        elif parts[0] == "ttft" and len(parts) == 3:
            acc, i = parts[1], int(parts[2])
            _TYPESEL.pop(chat_id, None)
            _PENDING[chat_id] = ("trooptpes", f"{acc}:{i}")
            vs = _villages(acc)
            name = vs[i].get("name") if i < len(vs) else "il villaggio"
            cfg = _village_cfg(acc, vs[i]) or {} if i < len(vs) else {}
            units = (
                cfg.get("priority_units") or cfg.get("allowed_units")
                or []
            )
            cur = ", ".join(units) or "tutti (auto)"
            show(
                f"⚔️ {name} — attuale: {cur}\n"
                "Scrivi i tipi addestrabili separati da virgola "
                "(es. imperiano,paladino — 'all' per tutti):",
                [[_btn("« Annulla", f"tr:{acc}:{i}")]],
            )
        elif parts[0] == "trr" and len(parts) == 3:
            acc, i = parts[1], int(parts[2])
            vs = _villages(acc)
            name = vs[i].get("name") if i < len(vs) else ""
            reply = (
                _cmd_troops(f"reset {name} | {acc}")
                if name
                else "Villaggio non trovato (snapshot cambiato?)."
            )
            text, kb = _troops_view(acc, i)
            show(f"{reply}\n\n{text}", kb, toast=reply[:150])
        else:
            _answer_cb(token, cb_id, "Azione sconosciuta")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Callback '%s' fallita", data, exc_info=True)
        _answer_cb(token, cb_id, f"Errore: {exc}"[:190])


def _handle_message(token: str, allowed: set[int], message: dict) -> None:
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    if chat_id not in allowed:
        logger.info("Messaggio ignorato da chat non autorizzata: %s", chat_id)
        return
    text = str(message.get("text") or "").strip()
    if not text.startswith("/"):
        # testo libero: lo interpretiamo solo se un bottone ha chiesto input
        pending = _PENDING.pop(chat_id, None)
        if pending and text:
            kind, acc = pending
            handled = True
            if kind == "ask":
                _send(token, chat_id, _cmd_ask(text))
            elif kind == "dodge":
                _send(token, chat_id, _cmd_dodgetarget(f"{text} | {acc}"))
            elif kind == "troopqty":
                pre, _, code = acc.rpartition(":")
                acc2, _, idx = pre.rpartition(":")
                vs = _villages(acc2)
                i2 = int(idx) if idx.isdigit() else -1
                qty = int(text) if text.isdigit() else None
                reply = (
                    _target_apply(acc2, i2, code, qty)
                    if 0 <= i2 < len(vs) and qty is not None
                    else (
                        "Quantità non valida — scrivi un numero intero "
                        "(0 = rimuovi il target)."
                        if 0 <= i2 < len(vs)
                        else "Villaggio non trovato (snapshot cambiato?)."
                    )
                )
                _send(token, chat_id, reply)
            elif kind in ("troopset", "trooptpes"):
                acc2, _, idx = acc.rpartition(":")
                vs = _villages(acc2)
                i2 = int(idx) if idx.isdigit() else -1
                name = vs[i2].get("name") if 0 <= i2 < len(vs) else ""
                sub = "set" if kind == "troopset" else "types"
                reply = (
                    _cmd_troops(f"{sub} {name} {text} | {acc2}")
                    if name
                    else "Villaggio non trovato (snapshot cambiato?)."
                )
                _send(token, chat_id, reply)
            elif kind == "supkeep":
                acc2, _, idx = acc.rpartition(":")
                vs = _villages(acc2)
                i2 = int(idx) if idx.isdigit() else -1
                name = vs[i2].get("name") if 0 <= i2 < len(vs) else ""
                reply = (
                    _cmd_feed(f"keep {name} {text} | {acc2}")
                    if name
                    else "Villaggio non trovato (snapshot cambiato?)."
                )
                _send(token, chat_id, reply)
            elif kind in ("farmadd", "farmadd_oasis"):
                coords = _parse_coords(text)
                if coords is None:
                    _PENDING[chat_id] = pending
                    _send(
                        token, chat_id,
                        "Formato non valido. Usa x|y (es. 12|-34) "
                        "con eventuale nome: 12|-34 Tropea",
                    )
                    return
                x, y, name = coords
                _send(
                    token, chat_id,
                    _farm_add(
                        acc, x, y, name,
                        is_oasis=(kind == "farmadd_oasis"),
                    ),
                )
            else:
                handled = False
            if handled:
                _send_kb(token, chat_id, "Menu:", _kb_main())
        return
    cmd_part, _, args = text.partition(" ")
    cmd = cmd_part.lstrip("/").split("@")[0].lower()  # toglie @BotName
    if cmd in ("menu", "start"):
        _PENDING.pop(chat_id, None)
        _send_kb(token, chat_id, "Menu principale — scegli un'azione:", _kb_main())
        return
    handler = _COMMANDS.get(cmd)
    if handler is None:
        _send(token, chat_id, f"Comando '/{cmd}' sconosciuto. /menu per i bottoni, /help per la lista.")
        return
    try:
        reply = handler(args)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Handler /%s fallito", cmd, exc_info=True)
        reply = f"Errore interno del bot: {exc}"
    _send(token, chat_id, reply)


# ---------------------------------------------------------------------------
# Monitor attacchi: poll /api/intel e broadcast delle nuove minacce
# ---------------------------------------------------------------------------
def _check_threats(token: str, allowed: set[int], seen: dict) -> None:
    """Notifica le minacce nuove e i rientri (dodge/ritiro/impatto).

    ``seen`` mappa (acc, village_id, arrival_ts) -> (acc, threat); stato
    solo in memoria: a un riavvio del bot le minacce correnti vengono
    ri-notificate una volta.
    """
    workers, code = _api_get("/api/workers")
    if code != 200:
        return
    current: dict = {}
    for w in workers.get("workers") or []:
        acc = str(w.get("account_id") or "")
        if not acc:
            continue
        data, code = _api_get("/api/intel", {"account": acc})
        if code != 200:
            continue
        for t in (data.get("defense") or {}).get("threats") or []:
            key = (acc, str(t.get("village_id")), str(t.get("arrival_ts")))
            current[key] = (acc, t)
    for key, (acc, t) in current.items():
        if key in seen:
            continue
        arrival = float(t.get("arrival_ts") or 0)
        ora = (
            datetime.fromtimestamp(arrival).strftime("%H:%M")
            if arrival else "?"
        )
        _broadcast(
            token, allowed,
            f"ATTACCO in arrivo su {t.get('name') or '?'} [{acc}] — "
            f"{t.get('count') or '?'} onde, impatto alle {ora} "
            f"(tra {_fmt_eta(arrival)})",
        )
    for key, (acc, t) in seen.items():
        if key not in current:
            _broadcast(
                token, allowed,
                f"Minaccia rientrata: {t.get('name') or '?'} [{acc}]",
            )
    seen.clear()
    seen.update(current)


# ---------------------------------------------------------------------------
# Loop long polling
# ---------------------------------------------------------------------------
def run() -> int:
    _load_dotenv(BASE_DIR / ".env")
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    allowed = _allowed_chats()
    if not token:
        print("TELEGRAM_BOT_TOKEN mancante: impostalo in .env", file=sys.stderr)
        return 1
    if not allowed:
        print(
            "TELEGRAM_CHAT_ID mancante: il bot si rifiuta di partire senza "
            "whitelist (aggiungi il tuo user id in .env)",
            file=sys.stderr,
        )
        return 1
    if not _register_pid(PID_FILE):
        print(
            f"Telegram bot gia' in esecuzione "
            f"(pid {_read_live_pid(PID_FILE)}): uscita",
            file=sys.stderr,
        )
        return 1

    alerts_on = _alerts_enabled()
    print(
        f"Telegram bot attivo — API: {_api_base()} · "
        f"chat autorizzate: {sorted(allowed)} · /help per i comandi"
        + (
            f" · alert attacchi ogni {_alert_interval():.0f}s"
            if alerts_on
            else ""
        )
    )
    offset = 0
    backoff = 5
    seen_threats: dict = {}
    last_alert_check = 0.0
    while True:
        try:
            resp = _tg_call(
                token,
                "getUpdates",
                {"offset": offset, "timeout": TG_API_TIMEOUT},
                timeout=TG_API_TIMEOUT + 15,
            )
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 404):
                print(f"Token Telegram non valido (HTTP {exc.code})", file=sys.stderr)
                return 1
            logger.warning("getUpdates HTTP %s, riprovo tra %ds", exc.code, backoff)
            time.sleep(backoff)
            continue
        except (OSError, ValueError):
            logger.warning("getUpdates errore rete, riprovo tra %ds", backoff)
            time.sleep(backoff)
            continue
        backoff = 5
        if not resp.get("ok"):
            logger.warning("getUpdates risposta non ok: %s", resp)
            time.sleep(backoff)
            continue
        for update in resp.get("result") or []:
            offset = update.get("update_id", 0) + 1
            try:
                callback = update.get("callback_query")
                if callback:
                    _handle_callback(token, allowed, callback)
                else:
                    _handle_message(token, allowed, update.get("message") or {})
            except Exception:  # noqa: BLE001
                logger.warning("Errore gestione update", exc_info=True)
        if alerts_on and time.time() - last_alert_check >= _alert_interval():
            last_alert_check = time.time()
            try:
                _check_threats(token, allowed, seen_threats)
            except Exception:  # noqa: BLE001
                logger.warning("Check minacce fallito", exc_info=True)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        sys.exit(run())
    except KeyboardInterrupt:
        print("\nBot fermato.")
