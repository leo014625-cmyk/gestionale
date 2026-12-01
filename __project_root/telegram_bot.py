from __future__ import annotations

import calendar
import html
import io
import json
import os
import re
import secrets
import tempfile
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlparse

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None

import pdfplumber
import requests
from flask import Blueprint, jsonify, request, session

telegram_bp = Blueprint("telegram_bp", __name__)

_APP = None
_GET_DB = None
_SA_DB = None
_VOLANTINO_MODEL = None
_PARSE_PROMO_SCADENZE = None
_PARSE_SCADENZE = None
_PARSE_OFFERS = None
_EXTRACT_PRODUCTS_PDF = None
_BUILD_SCADENZE_BETA_PAGES = None
_BASE_DIR = None

_SCHEDULER_STARTED = False
_SCHEDULER_LOCK = threading.Lock()

_POLLING_LOCK = threading.Lock()
_POLLING_STOP_EVENT: threading.Event | None = None
_POLLING_THREAD: threading.Thread | None = None
_POLLING_STATE = {"running": False, "last_error": "", "last_poll_at": ""}

GIORNI_DA_PYTHON_DOW = {
    0: "Lunedì",
    1: "Martedì",
    2: "Mercoledì",
    3: "Giovedì",
    4: "Venerdì",
    5: "Sabato",
    6: "Domenica",
}
GIORNI_DB_DA_NOME = {
    "dom": 0, "domenica": 0,
    "lun": 1, "lunedi": 1, "lunedì": 1,
    "mar": 2, "martedi": 2, "martedì": 2,
    "mer": 3, "mercoledi": 3, "mercoledì": 3,
    "gio": 4, "giovedi": 4, "giovedì": 4,
    "ven": 5, "venerdi": 5, "venerdì": 5,
    "sab": 6, "sabato": 6,
}
MESI_ITALIANI = {
    1: "Gennaio", 2: "Febbraio", 3: "Marzo", 4: "Aprile",
    5: "Maggio", 6: "Giugno", 7: "Luglio", 8: "Agosto",
    9: "Settembre", 10: "Ottobre", 11: "Novembre", 12: "Dicembre",
}
MESI_DA_NOME = {
    "gennaio": 1, "gen": 1,
    "febbraio": 2, "feb": 2,
    "marzo": 3, "mar": 3,
    "aprile": 4, "apr": 4,
    "maggio": 5, "mag": 5,
    "giugno": 6, "giu": 6,
    "luglio": 7, "lug": 7,
    "agosto": 8, "ago": 8,
    "settembre": 9, "set": 9,
    "ottobre": 10, "ott": 10,
    "novembre": 11, "nov": 11,
    "dicembre": 12, "dic": 12,
}

TELEGRAM_COMMANDS = [
    {"command": "menu", "description": "Menu rapido interattivo del gestionale"},
    {"command": "domani", "description": "Ordini, consegne e visite per domani"},
    {"command": "fatturato", "description": "Andamento fatturato vs mese scorso (stesso periodo)"},
    {"command": "scadenze", "description": "Analizza ultime scadenze e clienti target"},
    {"command": "aggiorna", "description": "Aggiorna fatturato cliente (es. /aggiorna Mario 1200)"},
    {"command": "cerca", "description": "Trova clienti che lavorano un prodotto (es. /cerca salmone)"},
    {"command": "opportunita", "description": "Clienti fermi e opportunita per aumentare fatturato"},
    {"command": "volantino", "description": "Crea subito Volantino Scadenze 4x4 editabile"},
    {"command": "id", "description": "Mostra il tuo Telegram Chat ID"},
    {"command": "aiuto", "description": "Guida completa comandi e invio PDF"},
]


def _rome_now() -> datetime:
    if ZoneInfo is not None:
        try:
            return datetime.now(ZoneInfo("Europe/Rome"))
        except Exception:
            pass
    return datetime.now(timezone(timedelta(hours=1)))


def _esc(val) -> str:
    return html.escape(str(val or ""), quote=False)


def _strip_html(text: str) -> str:
    txt = re.sub(r"<br\s*/?>", "\n", str(text or ""), flags=re.IGNORECASE)
    txt = re.sub(r"<[^>]+>", "", txt)
    return html.unescape(txt)


def _fmt_eur(val) -> str:
    try:
        v = float(val or 0.0)
    except Exception:
        v = 0.0
    s = f"{v:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
    return f"€ {s}"


def _parse_iso_date_safe(raw) -> date | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    s = str(raw).strip()
    if not s:
        return None
    s10 = s[:10]
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(s10, fmt).date()
        except Exception:
            pass
    return None


def _ensure_telegram_tables():
    if not _GET_DB:
        return
    with _GET_DB() as conn:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ai_agent_settings (
                chiave TEXT PRIMARY KEY,
                valore TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS telegram_pending_files (
                id TEXT PRIMARY KEY,
                chat_id TEXT,
                filename TEXT,
                file_kind TEXT,
                raw_text TEXT,
                parsed_json TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS telegram_bot_logs (
                id TEXT PRIMARY KEY,
                chat_id TEXT,
                direction TEXT,
                summary TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()


def _upsert_setting(cur, key: str, value: str):
    cur.execute(
        "INSERT INTO ai_agent_settings (chiave, valore) VALUES (%s, %s) "
        "ON CONFLICT (chiave) DO UPDATE SET valore = EXCLUDED.valore",
        (key, str(value)),
    )


def _sanitize_bot_token(raw: str) -> str:
    """Pulisce il token da spazi, virgolette, prefissi 'bot'/'Bearer' o URL api.telegram.org."""
    s = str(raw or "").strip().strip('"').strip("'").strip()
    if not s:
        return ""
    m = re.search(r"(?:^|[\s/]|bot)(\d{5,16}:[A-Za-z0-9_-]{20,})", s, flags=re.IGNORECASE)
    if m:
        return m.group(1).strip()
    s = re.sub(r"^(?:bearer\s+|bot(?=\d+:))", "", s, flags=re.IGNORECASE).strip()
    return s


def _is_local_host(hostname: str) -> bool:
    h = (hostname or "").strip().lower().strip("[]")
    if not h:
        return True
    if h in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or h.endswith(".local"):
        return True
    if h.startswith("127.") or h.startswith("10.") or h.startswith("192.168."):
        return True
    m172 = re.match(r"^172\.(\d+)\.", h)
    if m172 and 16 <= int(m172.group(1)) <= 31:
        return True
    return False


def _normalize_public_url(raw_url: str, flask_request=None) -> tuple[str, bool]:
    """
    Normalizza l'URL pubblico del gestionale (solo origin scheme://host[:port]).
    Auto-promuove http:// -> https:// su domini pubblici (es. Render dietro reverse proxy)
    e identifica host locali (localhost / 127.0.0.1) per attivare Long Polling automatico.
    """
    candidate = str(raw_url or "").strip()
    if not candidate and flask_request is not None:
        proto = (flask_request.headers.get("X-Forwarded-Proto") or flask_request.scheme or "http").split(",")[0].strip().lower()
        host = (flask_request.headers.get("X-Forwarded-Host") or flask_request.host or "").split(",")[0].strip()
        if host:
            candidate = f"{proto}://{host}"
        elif getattr(flask_request, "host_url", None):
            candidate = flask_request.host_url.strip()
    if not candidate:
        candidate = (os.getenv("RENDER_EXTERNAL_URL") or os.getenv("PUBLIC_BASE_URL") or "").strip()
    if not candidate:
        return "", True

    if "://" not in candidate:
        first_host = candidate.split("/")[0].split(":")[0]
        candidate = ("http://" if _is_local_host(first_host) else "https://") + candidate

    parsed = urlparse(candidate)
    scheme = (parsed.scheme or "https").lower()
    netloc = (parsed.netloc or "").strip()
    hostname = (parsed.hostname or "").strip()
    if not netloc:
        return "", True

    is_local = _is_local_host(hostname)
    if not is_local and scheme == "http":
        scheme = "https"

    return f"{scheme}://{netloc}".rstrip("/"), is_local


_BOT_TOKEN_RE = re.compile(r"^\d{5,16}:[A-Za-z0-9_-]{20,}$")
_NUMERIC_ID_RE = re.compile(r"^-?\d{5,20}$")


def _maybe_unswap_token_and_chat(raw_token: str, raw_chat_id: str) -> tuple[str, str, bool]:
    """Rileva automaticamente se Bot Token (id:secret) e Chat ID (solo cifre) sono stati invertiti."""
    t = _sanitize_bot_token(raw_token)
    c = str(raw_chat_id or "").strip()
    c_tok = _sanitize_bot_token(c)
    if t and _NUMERIC_ID_RE.match(t) and c_tok and _BOT_TOKEN_RE.match(c_tok):
        return c_tok, t, True
    return t, c, False


def _validate_and_clean_chat_ids(raw: str, bot_id=None) -> tuple[str, str | None]:
    raw_s = str(raw or "").strip()
    if not raw_s:
        return "", None
    tokens = [t.strip() for t in re.split(r"[,;\s]+", raw_s) if t.strip()]
    cleaned = []
    for t in tokens:
        t_tok = _sanitize_bot_token(t)
        if _BOT_TOKEN_RE.match(t_tok) or (":" in t and any(ch.isalpha() for ch in t)):
            return raw_s, (
                "Hai incollato un Bot Token (contiene ':') nel campo del Chat ID! "
                "Spostalo nel campo sopra 'Bot Token (da @BotFather)': qui va inserito solo il tuo Chat ID numerico (es. 123456789) o usa 'Rileva Automaticamente'."
            )
        if t.startswith("@") or "t.me/" in t.lower():
            return raw_s, (
                "Hai inserito un @username o link t.me invece del Chat ID numerico: Telegram non accetta @username per inviare messaggi. "
                "Apri il tuo bot su Telegram, premi AVVIA (/start) o scrivi /id, poi usa il numero (es. 123456789) oppure clicca 'Rileva Automaticamente'."
            )
        if t.startswith("+") and len(t) >= 8 and t[1:].isdigit():
            return raw_s, (
                "Hai inserito un numero di telefono invece del Telegram Chat ID. Il Chat ID è un codice numerico Telegram (es. 123456789): "
                "apri il bot su Telegram, premi /start (o /id) oppure clicca 'Rileva Automaticamente'."
            )
        if not _NUMERIC_ID_RE.match(t):
            return raw_s, (
                f"Chat ID '{t}' non valido: deve essere un codice numerico (es. 123456789, oppure -100... per un gruppo). "
                "Scrivi /id al bot su Telegram o clicca 'Rileva Automaticamente'."
            )
        if bot_id is not None and str(t) == str(bot_id):
            return raw_s, (
                f"'{t}' è l'ID del Bot stesso (la prima parte del Token), non il tuo Chat ID personale! "
                "Apri il bot su Telegram dal tuo account e scrivi /start o /id, oppure clicca 'Rileva Automaticamente'."
            )
        cleaned.append(t)
    return ", ".join(cleaned), None


def _translate_telegram_error(desc: str, bot_username: str = "") -> str:
    d = str(desc or "").strip()
    dl = d.lower()
    at_bot = f"@{bot_username.lstrip('@')}" if bot_username else "il tuo bot"
    if "unauthorized" in dl or " 401" in dl or ("not found" in dl and "chat" not in dl):
        return (
            f"Token Bot non valido o revocato ({d}). Verifica di aver copiato l'intero Token da @BotFather (es. 1234567890:AAF...)."
        )
    if "bots can't send messages to bots" in dl:
        return (
            "Hai inserito l'ID di un Bot invece del tuo Chat ID personale! Apri il bot dal tuo profilo Telegram, premi /start o scrivi /id."
        )
    if (
        "bot can't initiate conversation" in dl
        or "chat not found" in dl
        or "user not found" in dl
        or "peer_id_invalid" in dl
    ):
        return (
            f"Telegram non consente ancora l'invio perché non hai avviato {at_bot} (oppure il Chat ID è errato). "
            f"Apri {at_bot} su Telegram, premi AVVIA (/start) o scrivi /id, poi riprova! (Dettaglio: {d})"
        )
    if "bot was blocked" in dl:
        return f"Hai bloccato {at_bot} su Telegram: sbloccalo nella chat Telegram e premi /start."
    if "https url must be provided" in dl or "bad webhook" in dl:
        return (
            f"Telegram accetta Webhook solo su URL HTTPS pubblici ({d}). Inserisci l'indirizzo https:// del sito oppure usa la modalità Long Polling."
        )
    if any(k in dl for k in ("connectionerror", "timed out", "max retries", "name resolution", "ssl")):
        return f"Impossibile raggiungere api.telegram.org dal server ({d})."
    return d or "Errore comunicazione con Telegram."


def get_telegram_config() -> dict:
    cfg = {
        "bot_token": _sanitize_bot_token(os.getenv("TELEGRAM_BOT_TOKEN") or ""),
        "chat_id": (os.getenv("TELEGRAM_CHAT_ID") or "").strip(),
        "public_url": (os.getenv("PUBLIC_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip(),
        "webhook_secret": (os.getenv("TELEGRAM_WEBHOOK_SECRET") or "").strip(),
        "connection_mode": (os.getenv("TELEGRAM_CONNECTION_MODE") or "auto").strip().lower(),
        "daily_enabled": "1",
        "daily_time": "18:30",
        "daily_include_orders": "1",
        "daily_include_revenue": "1",
        "last_daily_sent_date": "",
        "bot_username": "",
    }
    if not _GET_DB:
        if not cfg["webhook_secret"]:
            cfg["webhook_secret"] = "horeca_tg_secret"
        return cfg

    try:
        _ensure_telegram_tables()
        key_map = {
            "telegram_bot_token": "bot_token",
            "telegram_chat_id": "chat_id",
            "telegram_public_url": "public_url",
            "telegram_webhook_secret": "webhook_secret",
            "telegram_connection_mode": "connection_mode",
            "telegram_daily_enabled": "daily_enabled",
            "telegram_daily_time": "daily_time",
            "telegram_daily_include_orders": "daily_include_orders",
            "telegram_daily_include_revenue": "daily_include_revenue",
            "telegram_last_daily_sent_date": "last_daily_sent_date",
            "telegram_bot_username": "bot_username",
        }
        with _GET_DB() as conn:
            cur = conn.cursor()
            cur.execute("SELECT chiave, valore FROM ai_agent_settings WHERE chiave LIKE %s", ("telegram_%",))
            for row in cur.fetchall():
                k = row["chiave"]
                v = (row["valore"] or "").strip()
                mapped = key_map.get(k)
                if not mapped:
                    continue
                if k == "telegram_bot_token" and v:
                    cfg[mapped] = _sanitize_bot_token(v)
                elif v != "":
                    cfg[mapped] = v
                elif k in ("telegram_daily_enabled", "telegram_daily_include_orders", "telegram_daily_include_revenue", "telegram_chat_id") and row["valore"] is not None:
                    cfg[mapped] = str(row["valore"]).strip()

            if not cfg["webhook_secret"]:
                cfg["webhook_secret"] = secrets.token_hex(18)
                _upsert_setting(cur, "telegram_webhook_secret", cfg["webhook_secret"])
                conn.commit()

            fixed_tok, fixed_cid, was_swapped = _maybe_unswap_token_and_chat(
                cfg.get("bot_token") or "",
                cfg.get("chat_id") or "",
            )
            if was_swapped:
                cfg["bot_token"] = fixed_tok
                cfg["chat_id"] = fixed_cid
                _upsert_setting(cur, "telegram_bot_token", fixed_tok)
                _upsert_setting(cur, "telegram_chat_id", fixed_cid)
                conn.commit()
    except Exception as e:
        print(f"[Telegram] Warning loading config: {e}")

    if cfg.get("connection_mode") not in ("auto", "webhook", "polling"):
        cfg["connection_mode"] = "auto"
    return cfg


def save_telegram_config(updates: dict) -> dict:
    _ensure_telegram_tables()
    cur_cfg = get_telegram_config()
    field_to_db = {
        "bot_token": "telegram_bot_token",
        "chat_id": "telegram_chat_id",
        "public_url": "telegram_public_url",
        "webhook_secret": "telegram_webhook_secret",
        "connection_mode": "telegram_connection_mode",
        "daily_enabled": "telegram_daily_enabled",
        "daily_time": "telegram_daily_time",
        "daily_include_orders": "telegram_daily_include_orders",
        "daily_include_revenue": "telegram_daily_include_revenue",
        "last_daily_sent_date": "telegram_last_daily_sent_date",
        "bot_username": "telegram_bot_username",
    }
    sanitized_new_token = ""
    with _GET_DB() as conn:
        cur = conn.cursor()
        for k, db_key in field_to_db.items():
            if k not in updates:
                continue
            val = updates[k]
            if k == "bot_token":
                if isinstance(val, str):
                    if "..." in val:
                        continue
                    cleaned_t = _sanitize_bot_token(val)
                    if not cleaned_t:
                        if updates.get("clear_token"):
                            val = ""
                        else:
                            continue
                    else:
                        val = cleaned_t
                        sanitized_new_token = cleaned_t
                elif not val:
                    continue
            elif k in ("daily_enabled", "daily_include_orders", "daily_include_revenue"):
                val = "1" if str(val).lower() in ("1", "true", "yes", "on") else "0"
            elif k == "connection_mode":
                val = str(val or "auto").strip().lower()
                if val not in ("auto", "webhook", "polling"):
                    val = "auto"
            elif val is None:
                val = ""
            else:
                val = str(val).strip()
            if k == "public_url" and val:
                clean_u, _ = _normalize_public_url(val)
                val = clean_u or val.rstrip("/")
            if k == "daily_time" and val:
                m_t = re.match(r"^(\d{1,2}):(\d{2})$", val)
                if m_t:
                    val = f"{min(23, int(m_t.group(1))):02d}:{min(59, int(m_t.group(2))):02d}"
                else:
                    val = cur_cfg.get("daily_time", "18:30")
            _upsert_setting(cur, db_key, val)
        conn.commit()
    if sanitized_new_token:
        os.environ["TELEGRAM_BOT_TOKEN"] = sanitized_new_token
    return get_telegram_config()


def _mask_token(tok: str) -> str:
    t = (tok or "").strip()
    if not t:
        return ""
    if len(t) <= 10:
        return "*" * len(t)
    return f"{t[:6]}...{t[-4:]}"


def _log_tg_event(chat_id, direction: str, summary: str):
    if not _GET_DB:
        return
    try:
        _ensure_telegram_tables()
        with _GET_DB() as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO telegram_bot_logs (id, chat_id, direction, summary) VALUES (%s, %s, %s, %s)",
                (uuid.uuid4().hex, str(chat_id or ""), str(direction), _strip_html(summary)[:320]),
            )
            cur.execute("SELECT id FROM telegram_bot_logs ORDER BY created_at DESC LIMIT 60")
            keep_ids = {r["id"] for r in cur.fetchall()}
            cur.execute("SELECT id FROM telegram_bot_logs")
            old_ids = [r["id"] for r in cur.fetchall() if r["id"] not in keep_ids]
            for oid in old_ids:
                cur.execute("DELETE FROM telegram_bot_logs WHERE id = %s", (oid,))
            conn.commit()
    except Exception:
        pass


def get_recent_tg_logs(limit: int = 20) -> list:
    if not _GET_DB:
        return []
    try:
        _ensure_telegram_tables()
        with _GET_DB() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT id, chat_id, direction, summary, created_at FROM telegram_bot_logs ORDER BY created_at DESC LIMIT %s",
                (int(limit),),
            )
            out = []
            for r in cur.fetchall():
                d = dict(r)
                d["created_at"] = str(d.get("created_at") or "")[:19]
                out.append(d)
            return out
    except Exception:
        return []


# ==============================================================================
# CLIENT TELEGRAM API
# ==============================================================================
def tg_api_call(token: str, method: str, payload: dict = None, timeout: int = 12) -> dict:
    tok = _sanitize_bot_token(token)
    if not tok:
        return {"ok": False, "description": "Token bot Telegram mancante."}
    url = f"https://api.telegram.org/bot{tok}/{method}"
    try:
        resp = requests.post(url, json=payload or {}, timeout=timeout)
        try:
            data = resp.json()
        except Exception:
            data = {"ok": False, "description": resp.text[:300]}
        return data
    except Exception as e:
        return {"ok": False, "description": str(e)}


def _chunk_telegram_text(text: str, max_len: int = 3900) -> list[str]:
    text = str(text or "").strip()
    if not text:
        return ["✅ Operazione completata."]
    if len(text) <= max_len:
        return [text]
    chunks = []
    remaining = text
    while len(remaining) > max_len:
        split_at = remaining.rfind("\n", 0, max_len)
        if split_at < int(max_len * 0.4):
            split_at = remaining.rfind(" ", 0, max_len)
        if split_at <= 0:
            split_at = max_len
        chunks.append(remaining[:split_at].strip())
        remaining = remaining[split_at:].strip()
    if remaining:
        chunks.append(remaining)
    return chunks


def tg_send_message(token: str, chat_id, text: str, reply_markup: dict = None, parse_mode: str = "HTML") -> dict:
    tok = _sanitize_bot_token(token)
    if not tok or not chat_id:
        return {"ok": False, "description": "Token o chat_id mancante."}
    chunks = _chunk_telegram_text(text, max_len=3900)
    last_res = {"ok": False}
    for idx, ch in enumerate(chunks):
        payload = {
            "chat_id": chat_id,
            "text": ch,
            "disable_web_page_preview": True,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup and idx == len(chunks) - 1:
            payload["reply_markup"] = reply_markup
        res = tg_api_call(tok, "sendMessage", payload, timeout=12)
        if not res.get("ok") and parse_mode:
            # Fallback automatico in plain text se HTML ha tag non validi o caratteri non chiusi
            payload_plain = {
                "chat_id": chat_id,
                "text": _strip_html(ch)[:4050],
                "disable_web_page_preview": True,
            }
            if reply_markup and idx == len(chunks) - 1:
                payload_plain["reply_markup"] = reply_markup
            res = tg_api_call(tok, "sendMessage", payload_plain, timeout=12)
        last_res = res
    _log_tg_event(chat_id, "out", chunks[0])
    return last_res


def tg_answer_callback(token: str, callback_id: str, text: str = ""):
    if not token or not callback_id:
        return
    tg_api_call(token, "answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:180]})


def tg_download_document(token: str, file_id: str, filename: str = "") -> str | None:
    tok = _sanitize_bot_token(token)
    if not tok or not file_id:
        return None
    meta = tg_api_call(tok, "getFile", {"file_id": file_id}, timeout=12)
    f_path = (meta.get("result") or {}).get("file_path")
    if not f_path:
        return None
    dl_url = f"https://api.telegram.org/file/bot{tok}/{f_path}"
    r = requests.get(dl_url, timeout=20)
    r.raise_for_status()
    ext = os.path.splitext(filename or f_path)[1].lower() or ".pdf"
    fd, tmp_path = tempfile.mkstemp(prefix="tg_doc_", suffix=ext)
    os.close(fd)
    with open(tmp_path, "wb") as wf:
        wf.write(r.content)
    return tmp_path


def _stop_polling_thread():
    global _POLLING_THREAD, _POLLING_STOP_EVENT
    with _POLLING_LOCK:
        if _POLLING_STOP_EVENT is not None:
            _POLLING_STOP_EVENT.set()
        _POLLING_STATE["running"] = False
        _POLLING_THREAD = None
        _POLLING_STOP_EVENT = None


def _polling_loop(stop_event: threading.Event):
    offset = 0
    _POLLING_STATE["running"] = True
    _POLLING_STATE["last_error"] = ""
    while not stop_event.is_set():
        try:
            cfg = get_telegram_config()
            token = _sanitize_bot_token(cfg.get("bot_token") or "")
            if not token:
                stop_event.wait(4)
                continue

            mode_cfg = (cfg.get("connection_mode") or "auto").lower()
            clean_url, is_local = _normalize_public_url(cfg.get("public_url") or "")
            if mode_cfg == "webhook" and clean_url.startswith("https://") and not is_local:
                break

            res = tg_api_call(
                token,
                "getUpdates",
                {
                    "offset": offset,
                    "timeout": 20,
                    "allowed_updates": ["message", "edited_message", "callback_query"],
                },
                timeout=26,
            )
            _POLLING_STATE["last_poll_at"] = _rome_now().strftime("%Y-%m-%d %H:%M:%S")
            if not res.get("ok"):
                desc = str(res.get("description") or "")
                _POLLING_STATE["last_error"] = desc
                if "conflict" in desc.lower():
                    stop_event.wait(8)
                else:
                    stop_event.wait(4)
                continue

            _POLLING_STATE["last_error"] = ""
            for upd in res.get("result") or []:
                uid = upd.get("update_id")
                if uid is not None:
                    offset = max(offset, int(uid) + 1)
                try:
                    if _APP is not None:
                        with _APP.app_context():
                            handle_telegram_update(upd, cfg=cfg)
                    else:
                        handle_telegram_update(upd, cfg=cfg)
                except Exception as ue:
                    print(f"[Telegram Polling] update error: {ue}")
        except Exception as e:
            _POLLING_STATE["last_error"] = str(e)
            stop_event.wait(5)

    _POLLING_STATE["running"] = False


def _start_polling_thread() -> bool:
    global _POLLING_THREAD, _POLLING_STOP_EVENT
    if os.getenv("PYTEST_CURRENT_TEST") or os.getenv("DISABLE_TELEGRAM_POLLING") == "1":
        _POLLING_STATE["running"] = False
        return False
    with _POLLING_LOCK:
        if _POLLING_THREAD is not None and _POLLING_THREAD.is_alive():
            return True
        stop_ev = threading.Event()
        _POLLING_STOP_EVENT = stop_ev
        t = threading.Thread(target=_polling_loop, args=(stop_ev,), daemon=True, name="TelegramLongPolling")
        _POLLING_THREAD = t
        t.start()
        return True


def tg_setup_webhook_and_commands(
    token: str,
    public_url: str,
    secret_token: str = "",
    connection_mode: str = "auto",
    flask_request=None,
) -> dict:
    clean_token = _sanitize_bot_token(token)
    if not clean_token:
        return {"ok": False, "error": "Inserisci un Bot Token valido ottenuto da @BotFather."}
    if _NUMERIC_ID_RE.match(clean_token) or ":" not in clean_token:
        return {
            "ok": False,
            "error": (
                "Il valore nel campo Bot Token non ha il formato di @BotFather (mancano i due punti ':', es. 1234567890:AAF...). "
                "Controlla di non aver incollato il tuo Chat ID numerico al posto del Token."
            ),
        }

    me_res = tg_api_call(clean_token, "getMe", {})
    if not me_res.get("ok"):
        return {
            "ok": False,
            "error": _translate_telegram_error(me_res.get("description") or "Errore getMe"),
        }

    bot_info = me_res.get("result") or {}
    username = bot_info.get("username", "")
    bot_id = bot_info.get("id")
    bot_name = bot_info.get("first_name", "Horeca Bot")
    start_link = f"https://t.me/{username}?start=connect" if username else ""

    clean_url, is_local = _normalize_public_url(public_url, flask_request=flask_request)
    req_mode = str(connection_mode or "auto").strip().lower()
    if req_mode not in ("auto", "webhook", "polling"):
        req_mode = "auto"

    if req_mode == "polling":
        chosen_mode = "polling"
    elif req_mode == "webhook":
        if not clean_url or not clean_url.startswith("https://") or is_local:
            return {
                "ok": False,
                "username": username,
                "bot_id": bot_id,
                "start_link": start_link,
                "clean_public_url": clean_url,
                "error": (
                    "La modalità Webhook richiede un URL HTTPS pubblico (es. https://tuosito.onrender.com). "
                    f"L'indirizzo rilevato ({clean_url or 'vuoto'}) è locale o non HTTPS: usa 'Automatico' oppure 'Long Polling'."
                ),
            }
        chosen_mode = "webhook"
    else:
        chosen_mode = "polling" if (is_local or not clean_url.startswith("https://")) else "webhook"

    fallback_reason = ""
    webhook_ok = False
    webhook_url = ""
    webhook_info = {}

    if chosen_mode == "webhook":
        _stop_polling_thread()
        webhook_url = f"{clean_url}/telegram/webhook"
        hook_payload = {
            "url": webhook_url,
            "allowed_updates": ["message", "edited_message", "callback_query"],
        }
        if secret_token:
            hook_payload["secret_token"] = secret_token
        webhook_res = tg_api_call(clean_token, "setWebhook", hook_payload)
        if not webhook_res.get("ok"):
            err_desc = webhook_res.get("description") or "Errore setWebhook"
            if req_mode == "auto":
                fallback_reason = _translate_telegram_error(err_desc, username)
                chosen_mode = "polling"
                webhook_url = ""
            else:
                return {
                    "ok": False,
                    "username": username,
                    "bot_id": bot_id,
                    "start_link": start_link,
                    "clean_public_url": clean_url,
                    "error": f"Bot trovato (@{username}), ma setWebhook su {webhook_url} fallito: {_translate_telegram_error(err_desc, username)}",
                }
        else:
            webhook_ok = True
            info_res = tg_api_call(clean_token, "getWebhookInfo", {})
            if info_res.get("ok"):
                webhook_info = info_res.get("result") or {}

    if chosen_mode == "polling":
        tg_api_call(clean_token, "deleteWebhook", {"drop_pending_updates": False})
        _start_polling_thread()

    cmd_res = tg_api_call(clean_token, "setMyCommands", {"commands": TELEGRAM_COMMANDS})
    return {
        "ok": True,
        "mode": chosen_mode,
        "username": username,
        "bot_id": bot_id,
        "bot_name": bot_name,
        "start_link": start_link,
        "clean_public_url": clean_url,
        "webhook_url": webhook_url,
        "webhook_ok": webhook_ok,
        "webhook_info": webhook_info,
        "polling_active": chosen_mode == "polling",
        "commands_ok": bool(cmd_res.get("ok")),
        "fallback_reason": fallback_reason,
    }


def _main_menu_keyboard() -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "📅 Ordini di Domani", "callback_data": "menu:domani"},
                {"text": "📊 Fatturato vs Mese Sc.", "callback_data": "menu:fatturato"},
            ],
            [
                {"text": "⏳ Ultime Scadenze", "callback_data": "menu:scadenze"},
                {"text": "📈 Opportunità Vendita", "callback_data": "menu:opportunita"},
            ],
            [
                {"text": "🎨 Crea Volantino 4×4", "callback_data": "menu:volantino"},
                {"text": "❓ Guida & PDF", "callback_data": "menu:guida"},
            ],
        ]
    }


def _site_url(path: str, cfg: dict = None) -> str:
    p = path if str(path).startswith("/") else f"/{path}"
    base = ((cfg or {}).get("public_url") or "").strip().rstrip("/")
    return f"{base}{p}" if base else p


# ==============================================================================
# REPORT INTELLIGENCE: ORDINI DI DOMANI & FATTURATO VS MESE PRECEDENTE
# ==============================================================================
def _parse_delivery_days_field(raw_val) -> set[int]:
    """Converte campi tipo '1,4' o 'Lun, Gio' nell'insieme dei giorni DB (0=Dom, 1=Lun..6=Sab)."""
    days = set()
    if raw_val is None:
        return days
    for tok in re.split(r"[,;/|\s]+", str(raw_val).strip().lower()):
        if not tok:
            continue
        if tok.isdigit():
            v = int(tok)
            if 0 <= v <= 6:
                days.add(v)
        else:
            for k, v in GIORNI_DB_DA_NOME.items():
                if tok.startswith(k):
                    days.add(v)
                    break
    return days


def build_next_day_orders_report(target_date: date = None) -> dict:
    """
    Promemoria completo per il giorno successivo:
      - Clienti con consegna / scarico previsto domani (`giorni_consegna_standard`)
      - Clienti con visita / giro programmato domani (tabella `visite` + `giorno_visita_standard`)
      - Verifica se il cliente ha già un ordine registrato questa settimana in `fatturato_settimanale`.
    Esclude clienti marcati `inattivo`.
    """
    domani = target_date or (_rome_now().date() + timedelta(days=1))
    oggi = domani - timedelta(days=1)
    # Convenzione DB: 0=Dom, 1=Lun..6=Sab; Python weekday(): 0=Lun..6=Dom
    domani_db_dow = (domani.weekday() + 1) % 7
    giorno_nome = GIORNI_DA_PYTHON_DOW.get(domani.weekday(), "")

    lun_domani = domani - timedelta(days=domani.weekday())
    settimana_dom = lun_domani.isocalendar()[1]
    anno_dom = lun_domani.isocalendar()[0]
    lun_oggi = oggi - timedelta(days=oggi.weekday())
    settimana_oggi = lun_oggi.isocalendar()[1]
    anno_oggi = lun_oggi.isocalendar()[0]

    consegne_domani = []
    visite_domani = []

    with _GET_DB() as conn:
        cur = conn.cursor()
        import ai_agent
        dyn_statuses = ai_agent.compute_client_dynamic_statuses(cur, oggi=oggi)
        cur.execute("""
            SELECT id, nome, zona, telefono, COALESCE(stato, '') AS stato,
                   giorno_visita_standard, giorni_consegna_standard, ora_visita_standard, frequenza_visita
            FROM clienti
            ORDER BY nome
        """)
        clienti_rows = [dict(r) for r in cur.fetchall()]

        # Visite esplicite fissate per domani
        cur.execute("""
            SELECT v.id, v.cliente_id, v.data_visita, v.ora_visita, v.note, v.completata
            FROM visite v
            WHERE v.data_visita = %s
        """, (str(domani),))
        visite_esplicite_by_cid = {}
        for vr in cur.fetchall():
            vd = dict(vr)
            visite_esplicite_by_cid[int(vd["cliente_id"])] = vd

        # Ordini recenti nella settimana corrente / di domani
        cur.execute("""
            SELECT cliente_id, totale, note, settimana, anno, data_inizio, data_fine
            FROM fatturato_settimanale
            WHERE (anno = %s AND settimana IN (%s, %s))
               OR (data_inizio >= %s AND data_inizio <= %s)
        """, (anno_oggi, settimana_oggi, settimana_dom, str(lun_oggi - timedelta(days=7)), str(domani + timedelta(days=6))))
        ordini_by_cid = {}
        for fr in cur.fetchall():
            fd = dict(fr)
            cid_f = int(fd["cliente_id"])
            tot_f = float(fd.get("totale") or 0.0)
            if tot_f > 0:
                ordini_by_cid[cid_f] = ordini_by_cid.get(cid_f, 0.0) + tot_f

    active_clients = [
        c for c in clienti_rows
        if dyn_statuses.get(int(c["id"]), {}).get("stato", "inattivo") != "inattivo"
    ]
    seen_visite_cids = set()

    for c in active_clients:
        cid = int(c["id"])
        tel = str(c.get("telefono") or "").strip()
        zona = str(c.get("zona") or "").strip()
        ord_sett = round(ordini_by_cid.get(cid, 0.0), 2)

        # 1. Consegne / Scarichi previsti domani
        c_days = _parse_delivery_days_field(c.get("giorni_consegna_standard"))
        if domani_db_dow in c_days:
            consegne_domani.append({
                "cliente_id": cid,
                "cliente_nome": c["nome"],
                "zona": zona,
                "telefono": tel,
                "ordine_settimana": ord_sett,
                "ha_ordine": ord_sett > 0,
            })

        # 2. Visite esplicite non completate domani
        v_exp = visite_esplicite_by_cid.get(cid)
        if v_exp and not bool(v_exp.get("completata")):
            seen_visite_cids.add(cid)
            visite_domani.append({
                "cliente_id": cid,
                "cliente_nome": c["nome"],
                "zona": zona,
                "telefono": tel,
                "ora": str(v_exp.get("ora_visita") or c.get("ora_visita_standard") or "")[:5],
                "note": str(v_exp.get("note") or "").strip(),
                "tipo": "appuntamento",
                "ordine_settimana": ord_sett,
                "ha_ordine": ord_sett > 0,
            })
            continue

        # 3. Giro visite standard ricorrente per domani
        gv = c.get("giorno_visita_standard")
        if gv is not None and str(gv).strip() != "":
            try:
                if int(gv) == domani_db_dow and cid not in seen_visite_cids:
                    seen_visite_cids.add(cid)
                    visite_domani.append({
                        "cliente_id": cid,
                        "cliente_nome": c["nome"],
                        "zona": zona,
                        "telefono": tel,
                        "ora": str(c.get("ora_visita_standard") or "")[:5],
                        "note": f"Giro {c.get('frequenza_visita') or 'settimanale'}",
                        "tipo": "standard",
                        "ordine_settimana": ord_sett,
                        "ha_ordine": ord_sett > 0,
                    })
            except Exception:
                pass

    visite_domani.sort(key=lambda x: (x["ora"] or "99:99", x["cliente_nome"]))
    consegne_domani.sort(key=lambda x: (x["ha_ordine"], x["cliente_nome"]))

    da_contattare = [c for c in consegne_domani if not c["ha_ordine"]]
    gia_ordinati = [c for c in consegne_domani if c["ha_ordine"]]

    lines = [
        f"📅 <b>PROMEMORIA ORDINI PER DOMANI</b>",
        f"<b>{_esc(giorno_nome)} {domani.strftime('%d/%m/%Y')}</b>\n",
    ]

    if consegne_domani:
        lines.append(f"🚚 <b>Consegne / Scarichi previsti ({len(consegne_domani)}):</b>")
        for c in da_contattare:
            tel_s = f" · 📞 <code>{_esc(c['telefono'])}</code>" if c["telefono"] else ""
            zona_s = f" ({_esc(c['zona'])})" if c["zona"] else ""
            lines.append(f"⚠️ <b>{_esc(c['cliente_nome'])}</b>{zona_s} — <i>Da raccogliere ordine</i>{tel_s}")
        for c in gia_ordinati:
            zona_s = f" ({_esc(c['zona'])})" if c["zona"] else ""
            lines.append(f"✅ <b>{_esc(c['cliente_nome'])}</b>{zona_s} — Ordine sett. registrato ({_fmt_eur(c['ordine_settimana'])})")
    else:
        lines.append("🚚 <i>Nessuna consegna programmata nelle schede cliente per domani.</i>")

    if visite_domani:
        lines.append(f"\n📍 <b>Visite &amp; Giri di domani ({len(visite_domani)}):</b>")
        for v in visite_domani:
            ora_s = f"ore <b>{_esc(v['ora'])}</b> · " if v["ora"] else ""
            ord_s = f" · ✅ {_fmt_eur(v['ordine_settimana'])}" if v["ha_ordine"] else ""
            note_s = f" — <i>{_esc(v['note'])}</i>" if v["note"] else ""
            lines.append(f"• {ora_s}<b>{_esc(v['cliente_nome'])}</b>{ord_s}{note_s}")

    if not consegne_domani and not visite_domani:
        lines.append("\n💡 <i>Suggerimento: imposta i 'Giorni di consegna' e il 'Giro visita' nelle schede dei clienti (o chiedimelo in chat!) per ricevere il promemoria automatico ogni sera.</i>")

    txt_html = "\n".join(lines)
    return {
        "ok": True,
        "data_domani": str(domani),
        "data_domani_it": domani.strftime("%d/%m/%Y"),
        "giorno_nome": giorno_nome,
        "consegne_domani": consegne_domani,
        "visite_domani": visite_domani,
        "da_contattare_count": len(da_contattare),
        "gia_ordinati_count": len(gia_ordinati),
        "text_html": txt_html,
        "text_plain": _strip_html(txt_html),
    }


def build_revenue_mtd_comparison_report(ref_date: date = None) -> dict:
    """
    Confronta il fatturato del mese corrente fino ad oggi (1..D) con lo stesso periodo (1..D)
    del mese precedente:
      - Usa `fatturato_settimanale` (ordini datati fino al giorno D del mese precedente) quando disponibile;
      - Se per il mese precedente c'è solo il dato aggregato in `fatturato`, calcola un benchmark
        pro-rata trasparente (totale_mese_prec * D / giorni_mese_prec) oltre al totale mese intero.
    """
    oggi = ref_date or _rome_now().date()
    cur_y, cur_m = oggi.year, oggi.month
    day_d = oggi.day
    cur_start = date(cur_y, cur_m, 1)

    if cur_m == 1:
        prev_y, prev_m = cur_y - 1, 12
    else:
        prev_y, prev_m = cur_y, cur_m - 1

    prev_days_in_month = calendar.monthrange(prev_y, prev_m)[1]
    prev_cutoff_day = min(day_d, prev_days_in_month)
    prev_start = date(prev_y, prev_m, 1)
    prev_cutoff_date = date(prev_y, prev_m, prev_cutoff_day)

    cur_month_name = MESI_ITALIANI.get(cur_m, str(cur_m))
    prev_month_name = MESI_ITALIANI.get(prev_m, str(prev_m))

    with _GET_DB() as conn:
        cur = conn.cursor()
        import ai_agent
        dyn_statuses = ai_agent.compute_client_dynamic_statuses(cur, oggi=oggi)
        cur.execute("SELECT id, nome, zona, COALESCE(stato, '') AS stato FROM clienti ORDER BY nome")
        clients = {int(r["id"]): dict(r) for r in cur.fetchall()}

        # Fatturato mensile tabellare (mese corrente & mese precedente)
        cur.execute("""
            SELECT cliente_id, mese, anno, COALESCE(SUM(totale), 0) AS tot
            FROM fatturato
            WHERE (anno = %s AND mese = %s) OR (anno = %s AND mese = %s)
            GROUP BY cliente_id, mese, anno
        """, (cur_y, cur_m, prev_y, prev_m))
        f_cur_tab = {}
        f_prev_tab = {}
        for r in cur.fetchall():
            cid = int(r["cliente_id"])
            val = float(r["tot"] or 0.0)
            if int(r["anno"]) == cur_y and int(r["mese"]) == cur_m:
                f_cur_tab[cid] = val
            else:
                f_prev_tab[cid] = val

        # Ordini/Fatturato settimanale datati per entrambi i mesi
        cur.execute("""
            SELECT cliente_id, mese, anno, settimana, data_inizio, data_fine, totale
            FROM fatturato_settimanale
            WHERE anno IN (%s, %s)
        """, (cur_y, prev_y))
        fs_rows = [dict(r) for r in cur.fetchall()]

    fs_cur_mtd = {}
    fs_prev_mtd = {}
    fs_prev_full = {}

    for fr in fs_rows:
        cid = int(fr["cliente_id"])
        tot = float(fr.get("totale") or 0.0)
        if tot <= 0:
            continue
        di = _parse_iso_date_safe(fr.get("data_inizio"))
        fr_m = int(fr["mese"]) if fr.get("mese") else (di.month if di else 0)
        fr_y = int(fr["anno"]) if fr.get("anno") else (di.year if di else 0)

        if fr_y == cur_y and fr_m == cur_m:
            if di is None or di <= oggi:
                fs_cur_mtd[cid] = fs_cur_mtd.get(cid, 0.0) + tot
        elif fr_y == prev_y and fr_m == prev_m:
            fs_prev_full[cid] = fs_prev_full.get(cid, 0.0) + tot
            if di is not None and prev_start <= di <= prev_cutoff_date:
                fs_prev_mtd[cid] = fs_prev_mtd.get(cid, 0.0) + tot

    has_dated_prev_mtd = sum(fs_prev_mtd.values()) > 0
    per_client = []
    tot_cur = 0.0
    tot_prev_period = 0.0
    tot_prev_full = 0.0

    for cid, cli in clients.items():
        v_cur = max(f_cur_tab.get(cid, 0.0), fs_cur_mtd.get(cid, 0.0))
        v_prev_full = max(f_prev_tab.get(cid, 0.0), fs_prev_full.get(cid, 0.0))

        if cid in fs_prev_mtd:
            v_prev_per = fs_prev_mtd[cid]
        elif v_prev_full > 0:
            v_prev_per = round(v_prev_full * (prev_cutoff_day / float(prev_days_in_month)), 2)
        else:
            v_prev_per = 0.0

        tot_cur += v_cur
        tot_prev_period += v_prev_per
        tot_prev_full += v_prev_full

        if v_cur > 0 or v_prev_per > 0 or v_prev_full > 0:
            diff = round(v_cur - v_prev_per, 2)
            diff_pct = round((diff / v_prev_per) * 100.0, 1) if v_prev_per > 0 else (100.0 if v_cur > 0 else 0.0)
            stato_cli = dyn_statuses.get(cid, {}).get("stato", "inattivo")
            per_client.append({
                "cliente_id": cid,
                "cliente_nome": cli["nome"],
                "stato": stato_cli,
                "cur_mtd": round(v_cur, 2),
                "prev_period": round(v_prev_per, 2),
                "prev_full": round(v_prev_full, 2),
                "delta_eur": diff,
                "delta_pct": diff_pct,
            })

    tot_cur = round(tot_cur, 2)
    tot_prev_period = round(tot_prev_period, 2)
    tot_prev_full = round(tot_prev_full, 2)
    delta_eur = round(tot_cur - tot_prev_period, 2)
    delta_pct = round((delta_eur / tot_prev_period) * 100.0, 1) if tot_prev_period > 0 else (100.0 if tot_cur > 0 else 0.0)
    pct_vs_full_prev = round((tot_cur / tot_prev_full) * 100.0, 1) if tot_prev_full > 0 else 0.0

    top_crescita = sorted([x for x in per_client if x["delta_eur"] > 0], key=lambda x: -x["delta_eur"])[:5]
    top_calo = sorted(
        [x for x in per_client if x["delta_eur"] < 0 and x["stato"] != "inattivo"],
        key=lambda x: x["delta_eur"],
    )[:5]
    clienti_fermi_mese = sorted(
        [x for x in per_client if x["cur_mtd"] == 0 and x["prev_full"] > 0 and x["stato"] != "inattivo"],
        key=lambda x: -x["prev_full"],
    )[:8]

    metodo_lbl = (
        f"ordini dal 01/{prev_m:02d} al {prev_cutoff_day:02d}/{prev_m:02d}"
        if has_dated_prev_mtd
        else f"quota proporzionale 1–{prev_cutoff_day} {prev_month_name} su mese intero"
    )
    trend_ico = "📈" if delta_eur >= 0 else "📉"
    segno = "+" if delta_eur >= 0 else ""

    lines = [
        f"📊 <b>ANDAMENTO FATTURATO — STESSO PERIODO</b>",
        f"Periodo attuale: <b>01–{day_d:02d} {_esc(cur_month_name)} {cur_y}</b>",
        f"Confronto: <b>01–{prev_cutoff_day:02d} {_esc(prev_month_name)} {prev_y}</b> (<i>{_esc(metodo_lbl)}</i>)\n",
        f"💰 <b>Fatturato attuale ({cur_month_name}):</b> <b>{_fmt_eur(tot_cur)}</b>",
        f"🗓️ <b>Stesso periodo {prev_month_name}:</b> <b>{_fmt_eur(tot_prev_period)}</b>",
        f"{trend_ico} <b>Differenza periodo:</b> <b>{segno}{_fmt_eur(delta_eur)}</b> (<b>{segno}{delta_pct:.1f}%</b>)",
    ]
    if tot_prev_full > 0:
        lines.append(f"🏁 <b>Totale intero {prev_month_name}:</b> {_fmt_eur(tot_prev_full)} (raggiunto il <b>{pct_vs_full_prev:.1f}%</b>)")

    if top_crescita:
        lines.append("\n🚀 <b>Top Clienti in Crescita vs stesso periodo:</b>")
        for x in top_crescita:
            lines.append(f"• <b>{_esc(x['cliente_nome'])}</b>: {_fmt_eur(x['cur_mtd'])} (vs {_fmt_eur(x['prev_period'])} · +{_fmt_eur(x['delta_eur'])})")

    if top_calo:
        lines.append("\n⚠️ <b>Attenzione — Clienti in Calo vs stesso periodo:</b>")
        for x in top_calo:
            lines.append(f"• <b>{_esc(x['cliente_nome'])}</b>: {_fmt_eur(x['cur_mtd'])} (vs {_fmt_eur(x['prev_period'])} · {_fmt_eur(x['delta_eur'])})")

    if clienti_fermi_mese:
        lines.append(f"\n🔔 <b>Clienti attivi ancora a € 0 a {_esc(cur_month_name)} (ordinavano a {_esc(prev_month_name)}):</b>")
        for x in clienti_fermi_mese[:5]:
            lines.append(f"• <b>{_esc(x['cliente_nome'])}</b> ({_esc(prev_month_name)}: {_fmt_eur(x['prev_full'])})")

    txt_html = "\n".join(lines)
    return {
        "ok": True,
        "periodo_corrente": f"01-{day_d:02d} {cur_month_name} {cur_y}",
        "periodo_precedente": f"01-{prev_cutoff_day:02d} {prev_month_name} {prev_y}",
        "mese_corrente_nome": cur_month_name,
        "mese_precedente_nome": prev_month_name,
        "fatt_corrente": tot_cur,
        "fatt_prec_periodo": tot_prev_period,
        "fatt_prec_intero": tot_prev_full,
        "metodo_confronto": metodo_lbl,
        "delta_eur": delta_eur,
        "delta_pct": delta_pct,
        "pct_vs_full_prev": pct_vs_full_prev,
        "top_crescita": top_crescita,
        "top_calo": top_calo,
        "clienti_fermi_mese": clienti_fermi_mese,
        "text_html": txt_html,
        "text_plain": _strip_html(txt_html),
    }


# ==============================================================================
# ESTRAZIONE & MATCHING PDF PRODOTTI GENERICI / ORDINI / SCADENZE
# ==============================================================================
def _read_file_text_and_items(file_path: str) -> tuple[list, str]:
    """Estrae righe prodotto + testo grezzo da un file PDF / Excel / CSV."""
    import ai_agent

    ext = os.path.splitext(file_path)[1].lower()
    raw_text = ""
    items = []

    if ext == ".pdf":
        try:
            with pdfplumber.open(file_path) as pdf:
                pages_txt = [(pg.extract_text() or "") for pg in pdf.pages]
                raw_text = "\n".join(pages_txt).strip()
        except Exception as e:
            print(f"[Telegram] pdfplumber read warn: {e}")

        if _EXTRACT_PRODUCTS_PDF:
            try:
                ext_p = _EXTRACT_PRODUCTS_PDF(file_path) or []
                for o in ext_p:
                    items.append({
                        "codice": str(o.get("codice") or o.get("code") or "").strip(),
                        "nome": str(o.get("nome") or o.get("name") or "").strip(),
                        "prezzo": ai_agent.parse_price_value(o.get("prezzo") or o.get("price") or 0),
                        "um": str(o.get("um") or "PZ").upper(),
                        "scadenza": str(o.get("scadenza") or "").strip(),
                        "quantita": str(o.get("quantita") or "Disp.").strip(),
                    })
            except Exception as e:
                print(f"[Telegram] extract_products_pdf warn: {e}")

        if not items and _PARSE_OFFERS:
            try:
                offs = _PARSE_OFFERS(file_path) or []
                for o in offs:
                    items.append({
                        "codice": str(o.get("code") or "").strip(),
                        "nome": str(o.get("name") or "").strip(),
                        "prezzo": ai_agent.parse_price_value(o.get("price") or 0),
                        "um": str(o.get("um") or "PZ").upper(),
                        "scadenza": str(o.get("scadenza") or "").strip(),
                        "quantita": str(o.get("quantita") or "Disp.").strip(),
                    })
            except Exception:
                pass

    elif ext in (".xlsx", ".xlsm", ".xls"):
        try:
            with open(file_path, "rb") as rf:
                rows = ai_agent.parse_xlsx_rows(rf.read())
            items = ai_agent.extract_products_from_rows(rows, ai_agent.CANONICAL_CATEGORIES)
            raw_text = "\n".join(" ".join(str(c) for c in row if c) for row in rows[:200])
        except Exception as e:
            print(f"[Telegram] xlsx parse warn: {e}")
    else:
        try:
            with open(file_path, "r", encoding="utf-8", errors="ignore") as rf:
                raw_text = rf.read()
        except Exception:
            pass

    if not items and raw_text:
        items = ai_agent.extract_products_from_free_text(raw_text, ai_agent.CANONICAL_CATEGORIES)

    # Deduplica per nome/codice
    seen = set()
    clean_items = []
    for it in items:
        cod = str(it.get("codice") or "").strip()
        nom = str(it.get("nome") or "").strip()
        if not nom and not cod:
            continue
        k = (cod.upper(), nom.upper())
        if k in seen:
            continue
        seen.add(k)
        clean_items.append(it)
    return clean_items, raw_text


def match_generic_products_pdf(pdf_path: str = None, raw_text: str = "", pre_items: list = None) -> dict:
    """
    Legge una lista o PDF prodotti e restituisce esattamente QUALI clienti lavorano ogni prodotto
    (usando `clienti_prodotti` + storico `acquisti_settimanali_dettaglio`).
    """
    import ai_agent

    items = list(pre_items or [])
    txt = str(raw_text or "").strip()
    if pdf_path and os.path.exists(pdf_path):
        f_items, f_txt = _read_file_text_and_items(pdf_path)
        if not items:
            items = f_items
        if not txt:
            txt = f_txt

    if not items and txt:
        items = ai_agent.extract_products_from_free_text(txt, ai_agent.CANONICAL_CATEGORIES)

    if not items:
        return {"ok": False, "error": "Non ho trovato prodotti leggibili in questo file/messaggio."}

    with _GET_DB() as conn:
        cur = conn.cursor()
        import ai_agent
        dyn_statuses = ai_agent.compute_client_dynamic_statuses(cur)
        cur.execute("SELECT id, nome, zona, telefono, COALESCE(stato, '') AS stato FROM clienti ORDER BY nome")
        clients_map = {int(r["id"]): dict(r) for r in cur.fetchall()}
        for cid_m, cm in clients_map.items():
            cm["stato_dinamico"] = dyn_statuses.get(cid_m, {}).get("stato", "inattivo")

        cur.execute("SELECT id, codice, nome, prezzo FROM prodotti WHERE COALESCE(eliminato, FALSE) = FALSE")
        by_code = {}
        by_name = {}
        for r in cur.fetchall():
            d = dict(r)
            if d.get("codice"):
                cu = str(d["codice"]).strip().upper()
                by_code[cu] = d
                by_code[cu.lstrip("0")] = d
            if d.get("nome"):
                by_name[str(d["nome"]).strip().upper()] = d

        cur.execute("""
            SELECT cp.cliente_id, cp.prodotto_id, cp.lavorato, cp.potenziale,
                   cp.prezzo_attuale, cp.prezzo_offerta, p.codice, p.nome AS prodotto_nome, p.prezzo AS prezzo_catalogo
            FROM clienti_prodotti cp
            JOIN prodotti p ON p.id = cp.prodotto_id
            WHERE (cp.lavorato = TRUE OR cp.potenziale = TRUE) AND COALESCE(p.eliminato, FALSE) = FALSE
        """)
        cp_rows = [dict(r) for r in cur.fetchall()]

        cur.execute("""
            SELECT DISTINCT d.cliente_id, d.prodotto_id, d.codice_pdf AS codice, d.nome_pdf AS prodotto_nome, d.prezzo_pdf AS prezzo_attuale
            FROM acquisti_settimanali_dettaglio d
            WHERE d.nome_pdf IS NOT NULL AND d.nome_pdf != ''
        """)
        hist_rows = [dict(r) for r in cur.fetchall()]

    client_prods = {}
    for r in cp_rows:
        cid = int(r["cliente_id"])
        p_off = float(r.get("prezzo_offerta") or 0.0)
        p_att = float(r.get("prezzo_attuale") or 0.0)
        p_cat = float(r.get("prezzo_catalogo") or 0.0)
        p_cli = min([x for x in (p_off, p_att) if x > 0], default=p_cat)
        client_prods.setdefault(cid, []).append({
            "prodotto_id": int(r["prodotto_id"]) if r.get("prodotto_id") else None,
            "codice": str(r.get("codice") or "").strip().upper(),
            "nome": str(r.get("prodotto_nome") or "").strip(),
            "prezzo": round(p_cli, 2),
        })
    for hr in hist_rows:
        cid = int(hr["cliente_id"])
        existing_names = {x["nome"].upper() for x in client_prods.get(cid, [])}
        hn = str(hr.get("prodotto_nome") or "").strip()
        if hn and hn.upper() not in existing_names:
            client_prods.setdefault(cid, []).append({
                "prodotto_id": int(hr["prodotto_id"]) if hr.get("prodotto_id") else None,
                "codice": str(hr.get("codice") or "").strip().upper(),
                "nome": hn,
                "prezzo": round(float(hr.get("prezzo_attuale") or 0.0), 2),
            })

    stop_words = {"kg", "pz", "gr", "lt", "ml", "ct", "cf", "vasc", "latta", "pet", "iqf", "pregis", "fresco", "gelo", "euro"}
    prodotti_match = []
    clienti_agg = {}

    for it in items[:80]:
        cod = str(it.get("codice") or "").strip().upper()
        nom = str(it.get("nome") or f"Articolo {cod}").strip()
        db_p = (by_code.get(cod) or (by_code.get(cod.lstrip("0")) if cod else None) or by_name.get(nom.upper()))
        pid = int(db_p["id"]) if db_p else None
        kws = [w.lower() for w in re.findall(r"[A-Za-zÀ-ÿ]{4,}", nom) if w.lower() not in stop_words][:4]

        matched_clients_for_item = []
        for cid, c_list in client_prods.items():
            cli = clients_map.get(cid)
            if not cli or str(cli.get("stato_dinamico") or cli.get("stato") or "").lower() == "inattivo":
                continue
            found_cp = None
            match_kind = ""
            for cp in c_list:
                if pid and cp.get("prodotto_id") == pid:
                    found_cp = cp
                    match_kind = "esatto"
                    break
                if cod and cp.get("codice") and (cod == cp["codice"] or cod.lstrip("0") == cp["codice"].lstrip("0")):
                    found_cp = cp
                    match_kind = "codice"
                    break
            if not found_cp and kws:
                for cp in c_list:
                    cp_low = cp["nome"].lower()
                    if re.search(r"\b" + re.escape(kws[0][:5]), cp_low):
                        if len(kws) == 1 or any(re.search(r"\b" + re.escape(k[:4]), cp_low) for k in kws[1:]):
                            found_cp = cp
                            match_kind = "affine"
                            break
            if found_cp:
                matched_clients_for_item.append({
                    "cliente_id": cid,
                    "cliente_nome": cli["nome"],
                    "zona": cli.get("zona") or "",
                    "prezzo_cliente": found_cp["prezzo"],
                    "prodotto_cliente": found_cp["nome"],
                    "tipo": match_kind,
                })
                agg = clienti_agg.setdefault(cid, {
                    "cliente_id": cid,
                    "cliente_nome": cli["nome"],
                    "zona": cli.get("zona") or "",
                    "telefono": cli.get("telefono") or "",
                    "prodotti": [],
                })
                agg["prodotti"].append({
                    "codice": cod,
                    "nome": nom,
                    "prezzo_cliente": found_cp["prezzo"],
                    "tipo": match_kind,
                })

        prodotti_match.append({
            "codice": cod,
            "nome": nom,
            "prezzo_file": round(float(it.get("prezzo") or 0.0), 2),
            "clienti": matched_clients_for_item,
        })

    clienti_riepilogo = sorted(clienti_agg.values(), key=lambda x: (-len(x["prodotti"]), x["cliente_nome"]))
    matched_prod_count = sum(1 for pm in prodotti_match if pm["clienti"])

    lines = [
        f"🔎 <b>ANALISI PRODOTTI PDF — CHI LI LAVORA</b>",
        f"Prodotti estratti: <b>{len(prodotti_match)}</b> · Abbinati a clienti: <b>{matched_prod_count}</b> · Clienti coinvolti: <b>{len(clienti_riepilogo)}</b>\n",
    ]
    for pm in prodotti_match[:18]:
        if not pm["clienti"]:
            continue
        c_list_txt = ", ".join(
            f"<b>{_esc(mc['cliente_nome'])}</b>" + (f" ({_fmt_eur(mc['prezzo_cliente'])})" if mc["prezzo_cliente"] > 0 else "")
            for mc in pm["clienti"][:6]
        )
        extra = f" +{len(pm['clienti']) - 6} altri" if len(pm["clienti"]) > 6 else ""
        cod_lbl = f"<code>{_esc(pm['codice'])}</code> " if pm["codice"] else ""
        lines.append(f"• {cod_lbl}<b>{_esc(pm['nome'])}</b>\n  👥 {c_list_txt}{extra}")

    if matched_prod_count == 0:
        lines.append("⚠️ Nessuno dei prodotti estratti risulta ancora associato a un cliente su <i>Prodotti Lavorati</i>.")

    txt_html = "\n".join(lines)
    return {
        "ok": True,
        "totale_prodotti": len(prodotti_match),
        "prodotti_abbinati": matched_prod_count,
        "prodotti_match": prodotti_match,
        "clienti_riepilogo": clienti_riepilogo,
        "text_html": txt_html,
        "text_plain": _strip_html(txt_html),
    }


def _create_4x4_scadenze_flyer(cliente_nome: str, items: list) -> dict:
    """Crea un Volantino Scadenze 4x4 nell'Editor Normale (VolantinoBeta) e restituisce id e path."""
    if not items or not _BUILD_SCADENZE_BETA_PAGES or not _VOLANTINO_MODEL:
        return {"ok": False, "error": "Impossibile creare il volantino 4x4 senza prodotti."}

    layout_pages = _BUILD_SCADENZE_BETA_PAGES(items)
    layout_str = json.dumps(layout_pages, ensure_ascii=False)
    oggi_str = _rome_now().strftime("%d/%m/%Y")
    nome_vol = (
        f"Promo Scadenze {cliente_nome} - {oggi_str}"
        if cliente_nome and cliente_nome != "Tutti i Clienti"
        else f"Volantino Scadenze 4x4 - {oggi_str}"
    )

    saved_id = None
    try:
        nuovo_vol = _VOLANTINO_MODEL(nome=nome_vol, layout_json=layout_str, tipo="promo_scadenza")
        _SA_DB.session.add(nuovo_vol)
        _SA_DB.session.commit()
        saved_id = nuovo_vol.id
    except Exception:
        try:
            _SA_DB.session.rollback()
        except Exception:
            pass
        with _GET_DB() as conn:
            cur = conn.cursor()
            try:
                cur.execute(
                    "INSERT INTO volantino_beta (nome, layout_json, tipo) VALUES (%s, %s, %s) RETURNING id",
                    (nome_vol, layout_str, "promo_scadenza"),
                )
            except Exception:
                conn.rollback()
                cur.execute(
                    "INSERT INTO volantini_beta (nome, layout_json, tipo) VALUES (%s, %s, %s) RETURNING id",
                    (nome_vol, layout_str, "promo_scadenza"),
                )
            r = cur.fetchone()
            saved_id = (r["id"] if isinstance(r, dict) else r[0]) if r else getattr(cur, "lastrowid", None)
            conn.commit()

    return {
        "ok": True,
        "volantino_id": saved_id,
        "nome_volantino": nome_vol,
        "pages_count": len(layout_pages),
        "editor_path": f"/beta-volantino/{saved_id}",
    }


def _save_pending_file(chat_id, filename: str, file_kind: str, raw_text: str, parsed_obj) -> str:
    pid = uuid.uuid4().hex[:10]
    with _GET_DB() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO telegram_pending_files (id, chat_id, filename, file_kind, raw_text, parsed_json) VALUES (%s, %s, %s, %s, %s, %s)",
            (pid, str(chat_id), str(filename or ""), str(file_kind or ""), (raw_text or "")[:12000], json.dumps(parsed_obj or {}, ensure_ascii=False)),
        )
        conn.commit()
    return pid


def _get_pending_file(pid: str) -> dict | None:
    if not pid:
        return None
    with _GET_DB() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, chat_id, filename, file_kind, raw_text, parsed_json, created_at FROM telegram_pending_files WHERE id = %s", (pid,))
        r = cur.fetchone()
        if not r:
            return None
        d = dict(r)
        try:
            d["parsed"] = json.loads(d.get("parsed_json") or "{}")
        except Exception:
            d["parsed"] = {}
        return d


def _delete_pending_file(pid: str):
    if not pid:
        return
    try:
        with _GET_DB() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM telegram_pending_files WHERE id = %s", (pid,))
            conn.commit()
    except Exception:
        pass


def _format_scadenze_telegram_report(res: dict, pending_pid: str = None, cfg: dict = None) -> tuple[str, dict | None]:
    clients = res.get("clienti_target") or []
    lines = [
        f"⏳ <b>LISTA SCADENZE ELABORATA</b>",
        f"Prodotti in scadenza: <b>{res.get('totale_prodotti_scadenza', 0)}</b> · Clienti abbinati: <b>{res.get('totale_clienti_abbinati', 0)}</b>\n",
    ]
    for c in clients[:10]:
        prods_msg = c.get("prodotti_messaggio") or [p for p in (c.get("prodotti_abbinati") or []) if not p.get("escluso_da_messaggio")]
        prods_avv = c.get("prodotti_avviso_prezzo") or [p for p in (c.get("prodotti_abbinati") or []) if p.get("escluso_da_messaggio")]
        lines.append(f"👤 <b>{_esc(c['cliente_nome'])}</b>" + (f" ({_esc(c['zona'])})" if c.get("zona") else ""))
        for p in prods_msg[:5]:
            prz_s = f" · {_fmt_eur(p['prezzo'])}/{str(p.get('um') or 'pz').lower()}" if p.get("prezzo") else ""
            lines.append(f"  • {_esc(p['nome'])}{prz_s} · 📅 {_esc(p.get('scadenza'))} · 📦 {_esc(p.get('quantita'))}")
        if prods_avv:
            lines.append("  ⚠️ <b>Avviso listino (non nel messaggio — puoi fare buon prezzo):</b>")
            for p in prods_avv[:4]:
                lines.append(
                    f"    – {_esc(p['nome'])}: listino {_fmt_eur(p.get('prezzo_listino_cliente'))} &lt; scad. {_fmt_eur(p.get('prezzo'))}"
                )
        if c.get("messaggio_whatsapp"):
            lines.append(f"  💬 <i>Messaggio pronto:</i>\n<code>{_esc(c['messaggio_whatsapp'])}</code>")
        lines.append("")

    if not clients:
        lines.append("ℹ️ Nessun cliente risulta attualmente abbinato a questi articoli su Prodotti Lavorati.")

    buttons = []
    if pending_pid:
        buttons.append([{"text": "🎨 Crea Volantino Scadenze 4×4", "callback_data": f"scad_flyer:{pending_pid}"}])
    else:
        buttons.append([{"text": "🎨 Crea Volantino Scadenze 4×4", "callback_data": "menu:volantino"}])
    buttons.append([{"text": "🏠 Menu Principale", "callback_data": "menu:home"}])

    return "\n".join(lines), {"inline_keyboard": buttons}


# ==============================================================================
# AGGIORNAMENTO FATTURATO RAPIDO VIA TESTO
# ==============================================================================
def quick_update_client_revenue(text: str, snapshot: dict, cfg: dict = None) -> dict | None:
    """
    Riconosce comandi rapidi di aggiornamento fatturato cliente:
      - /aggiorna Mario 1250
      - aggiorna fatturato Mario +450
      - fatturato Blu Mare ottobre 3200
      - Blu Mare +380 euro
    """
    import ai_agent

    raw = str(text or "").strip()
    low = raw.lower()

    is_explicit = low.startswith("/aggiorna") or any(k in low for k in (
        "aggiorna fatturato", "registra ordine", "aggiungi fatturato", "imposta fatturato", "fatturato "
    )) or bool(re.search(r"\+\s*\d+([.,]\d{1,2})?\s*€?", low))
    if not is_explicit:
        return None

    clean = re.sub(r"^/aggiorna(@\w+)?\s*", "", raw, flags=re.IGNORECASE).strip()
    clean = re.sub(r"^(?:aggiorna|imposta|registra|aggiungi|metti)\s+(?:il\s+)?(?:fatturato|ordine)\s+(?:di|per|a|su|del)?\s*", "", clean, flags=re.IGNORECASE).strip()
    clean = re.sub(r"^fatturato\s+(?:di|per|a|su|del)?\s*", "", clean, flags=re.IGNORECASE).strip()

    # Trova l'importo (ultimo numero con eventuale '+' o '€')
    m_nums = list(re.finditer(r"(\+)?\s*(\d+(?:[.,]\d{1,2})?)\s*(?:€|euro)?\b", clean, flags=re.IGNORECASE))
    if not m_nums:
        return None

    num_match = m_nums[-1]
    has_plus = bool(num_match.group(1))
    amount = ai_agent.parse_price_value(num_match.group(2))
    if amount <= 0:
        return None

    name_part = (clean[:num_match.start()] + " " + clean[num_match.end():]).strip()

    # Rileva eventuale mese esplicito (es. "ottobre", "novembre")
    explicit_month = None
    for m_name, m_num in MESI_DA_NOME.items():
        if re.search(rf"\b{m_name}\b", name_part, flags=re.IGNORECASE):
            explicit_month = m_num
            name_part = re.sub(rf"\b{m_name}\b", " ", name_part, flags=re.IGNORECASE).strip()
            break

    is_set_monthly = bool(
        explicit_month
        or any(k in low for k in ("imposta fatturato", "fatturato mensile", "totale mese", "metti fatturato"))
    ) and not has_plus and "ordine" not in low

    name_part = re.sub(r"\b(euro|di|per|a|su|del|cliente)\b", " ", name_part, flags=re.IGNORECASE)
    name_part = " ".join(name_part.split()).strip(" -:,.")

    target = ai_agent.find_best_client(name_part or raw, snapshot.get("clienti") or [])
    if not target:
        return {
            "ok": False,
            "error": f"⚠️ Non ho trovato il cliente per «{name_part or raw}». Scrivi es: <code>/aggiorna NomeCliente 450</code>",
        }

    if is_set_monthly:
        oggi = _rome_now().date()
        mese_target = explicit_month or oggi.month
        anno_target = oggi.year if mese_target <= oggi.month else oggi.year - 1
        res = ai_agent.execute_universal_site_operation(
            "manage_ordine_fatturato",
            {
                "cliente_nome": target["nome"],
                "importo": amount,
                "tipo": "fatturato_mensile",
                "mese": mese_target,
                "anno": anno_target,
                "note": "Aggiornato da Telegram Bot",
            },
            snapshot,
        )
        if res.get("ok"):
            m_lbl = MESI_ITALIANI.get(mese_target, str(mese_target))
            url = _site_url(f"/clienti/{target['id']}", cfg)
            return {
                "ok": True,
                "message": (
                    f"✅ <b>Fatturato mensile impostato!</b>\n"
                    f"👤 Cliente: <b>{_esc(target['nome'])}</b>\n"
                    f"🗓️ Mese: <b>{_esc(m_lbl)} {anno_target}</b>\n"
                    f"💶 Importo: <b>{_fmt_eur(amount)}</b>\n"
                    f"🔗 <a href=\"{url}\">Apri scheda cliente sul sito</a>"
                ),
            }
        return res

    # Aggiunge ordine / cifra al fatturato corrente tramite register_daily_order_in_db
    r_ord = ai_agent.register_daily_order_in_db(
        cliente_id=int(target["id"]),
        data_ordine_str=str(_rome_now().date()),
        items=[],
        note="Aggiornamento rapido Telegram",
        modalita="aggiungi",
        explicit_totale=amount,
    )
    if r_ord.get("ok"):
        url = _site_url(f"/clienti/{target['id']}", cfg)
        return {
            "ok": True,
            "message": (
                f"✅ <b>Fatturato aggiornato sul gestionale!</b>\n"
                f"👤 Cliente: <b>{_esc(target['nome'])}</b>\n"
                f"➕ Aggiunto: <b>{_fmt_eur(amount)}</b>\n"
                f"📅 Settimana corrente: <b>{_fmt_eur(r_ord.get('nuovo_totale_settimana', amount))}</b>\n"
                f"📊 Mese corrente: <b>{_fmt_eur(r_ord.get('nuovo_totale_mese', amount))}</b>\n"
                f"🔗 <a href=\"{url}\">Apri scheda cliente sul sito</a>"
            ),
        }
    return {"ok": False, "error": r_ord.get("error", "Errore aggiornamento fatturato.")}


# ==============================================================================
# ROUTER MESSAGGI & DOCUMENTI TELEGRAM
# ==============================================================================
def _authorized_chat_ids(cfg: dict) -> list[str]:
    raw = str(cfg.get("chat_id") or "").strip()
    return [x.strip() for x in re.split(r"[,;\s]+", raw) if x.strip()]


def _process_pdf_as_order(chat_id, cfg: dict, pdf_path: str = None, raw_text: str = "", filename: str = "", caption: str = "", pre_parsed: dict = None) -> tuple[str, dict | None]:
    import ai_agent

    token = cfg.get("bot_token") or ""
    p_ord = pre_parsed or ai_agent.parse_daily_order_pdf_or_text(
        pdf_path=pdf_path,
        raw_text=(caption or "") + ("\n" + raw_text if raw_text else ""),
    )

    if p_ord.get("detected_cliente_id"):
        r_ord = ai_agent.register_daily_order_in_db(
            cliente_id=p_ord["detected_cliente_id"],
            data_ordine_str=p_ord.get("detected_date"),
            items=p_ord.get("items"),
            note=f"Da Telegram Bot ({filename or 'Ordine'})",
            pdf_filename=filename or None,
            explicit_totale=p_ord.get("totale_ordine"),
        )
        if not r_ord.get("ok"):
            return f"❌ Errore registrazione ordine: {_esc(r_ord.get('error', 'Sconosciuto'))}", _main_menu_keyboard()

        cli_url = _site_url(f"/clienti/{p_ord['detected_cliente_id']}", cfg)
        lines = [
            f"✅ <b>ORDINE &amp; FATTURATO AGGIORNATI!</b>",
            f"👤 Cliente: <b>{_esc(r_ord.get('cliente_nome'))}</b>",
            f"💶 Importo ordine: <b>{_fmt_eur(r_ord.get('totale_ordine'))}</b> ({r_ord.get('num_righe_registrate', 0)} righe prodotti)",
            f"📅 Totale settimana: <b>{_fmt_eur(r_ord.get('nuovo_totale_settimana'))}</b>",
            f"📊 Totale mese: <b>{_fmt_eur(r_ord.get('nuovo_totale_mese'))}</b>",
        ]
        nuovi = r_ord.get("nuovi_prodotti_lavorati") or []
        if nuovi:
            lines.append(f"🆕 Nuovi prodotti agganciati come lavorati: <b>{len(nuovi)}</b>")
        upsell = r_ord.get("prodotti_abituali_mancanti") or []
        if upsell:
            names_up = ", ".join(_esc(u.get("nome")) for u in upsell[:5])
            lines.append(f"\n💡 <b>Prodotti abituali non ordinati ({len(upsell)}):</b> {names_up}")
            if r_ord.get("upsell_wa_text"):
                lines.append(f"<code>{_esc(r_ord['upsell_wa_text'])}</code>")
        lines.append(f"\n🔗 <a href=\"{cli_url}\">Apri scheda cliente</a>")
        return "\n".join(lines), _main_menu_keyboard()

    # Cliente non riconosciuto automaticamente: salva pendente e chiedi scelta con bottoni + fallback testo
    pid = _save_pending_file(chat_id, filename, "awaiting_order_client", raw_text, p_ord)
    snap = ai_agent.get_db_snapshot()
    top_cli = sorted(
        [c for c in snap.get("clienti", []) if str(c.get("stato_dinamico") or c.get("stato") or "").lower() != "inattivo"],
        key=lambda x: -float(x.get("fatturato_totale") or 0.0),
    )[:8]

    kb_rows = []
    row_buf = []
    for c in top_cli:
        row_buf.append({"text": f"👤 {c['nome'][:22]}", "callback_data": f"fatt_pick:{pid}:{c['id']}"})
        if len(row_buf) == 2:
            kb_rows.append(row_buf)
            row_buf = []
    if row_buf:
        kb_rows.append(row_buf)

    tot_est = float(p_ord.get("totale_ordine") or 0.0)
    n_it = len(p_ord.get("items") or [])
    msg = (
        f"📄 Ho letto il file <b>{_esc(filename or 'Ordine')}</b> "
        f"({n_it} righe" + (f", totale stimato <b>{_fmt_eur(tot_est)}</b>" if tot_est > 0 else "") + "), "
        f"ma non ho riconosciuto automaticamente il cliente.\n\n"
        f"👉 <b>Tocca uno dei clienti qui sotto</b> oppure <b>scrivi il nome del cliente</b> in risposta!"
    )
    return msg, ({"inline_keyboard": kb_rows} if kb_rows else None)


def _process_pdf_as_scadenze(chat_id, cfg: dict, pdf_path: str = None, raw_text: str = "", filename: str = "", fallback_items: list = None) -> tuple[str, dict | None]:
    import ai_agent

    items_sc = None
    eff_raw_text = str(raw_text or "").strip()
    if pdf_path and os.path.exists(pdf_path):
        offs = []
        if _PARSE_PROMO_SCADENZE:
            try:
                offs = _PARSE_PROMO_SCADENZE(pdf_path) or []
            except Exception:
                offs = []
        if not offs and _PARSE_SCADENZE:
            try:
                offs = _PARSE_SCADENZE(pdf_path) or []
            except Exception:
                offs = []
        if offs:
            items_sc = [
                {
                    "codice": o.get("code") or "",
                    "nome": o.get("name") or "",
                    "prezzo": o.get("price") or 0,
                    "um": o.get("um") or "PZ",
                    "scadenza": o.get("scadenza") or "",
                    "quantita": o.get("quantita") or "Disp.",
                }
                for o in offs
            ]
        elif not eff_raw_text:
            try:
                with pdfplumber.open(pdf_path) as pdf:
                    eff_raw_text = "\n".join((pg.extract_text() or "") for pg in pdf.pages).strip()
            except Exception:
                pass

    res = ai_agent.match_scadenze_list(raw_text=eff_raw_text, items=items_sc, use_saved_db=(not items_sc and not eff_raw_text))
    if not res.get("ok") and fallback_items:
        res = ai_agent.match_scadenze_list(raw_text="", items=fallback_items, use_saved_db=False)
    if not res.get("ok"):
        return f"⚠️ {_esc(res.get('error', 'Nessun prodotto in scadenza rilevato.'))}", _main_menu_keyboard()

    pid = _save_pending_file(chat_id, filename or "scadenze", "scadenze_matched", eff_raw_text, {"scadenze_items": res.get("scadenze_items", [])})
    return _format_scadenze_telegram_report(res, pending_pid=pid, cfg=cfg)


def handle_telegram_update(update: dict, cfg: dict = None) -> dict:
    import ai_agent

    cfg = cfg or get_telegram_config()
    token = cfg.get("bot_token") or ""
    allowed_ids = _authorized_chat_ids(cfg)

    # 1. Gestione Callback Query (bottoni inline Telegram)
    cb = update.get("callback_query")
    if cb:
        cb_id = cb.get("id")
        cb_data = str(cb.get("data") or "").strip()
        cb_msg = cb.get("message") or {}
        chat_id = (cb_msg.get("chat") or {}).get("id")
        tg_answer_callback(token, cb_id)

        if allowed_ids and str(chat_id) not in allowed_ids:
            tg_send_message(token, chat_id, "🔒 Bot privato riservato all'amministratore. Usa /id per verificare il tuo Chat ID.")
            return {"ok": False, "error": "unauthorized"}

        _log_tg_event(chat_id, "in", f"[Bottone] {cb_data}")

        if cb_data == "menu:home":
            tg_send_message(token, chat_id, "🤖 <b>Menu Rapido Gestionale</b>\nScegli un'azione o inviami direttamente un PDF:", reply_markup=_main_menu_keyboard())
            return {"ok": True}

        if cb_data == "menu:domani":
            rep = build_next_day_orders_report()
            tg_send_message(token, chat_id, rep["text_html"], reply_markup=_main_menu_keyboard())
            return rep

        if cb_data == "menu:fatturato":
            rep = build_revenue_mtd_comparison_report()
            tg_send_message(token, chat_id, rep["text_html"], reply_markup=_main_menu_keyboard())
            return rep

        if cb_data == "menu:scadenze":
            res = ai_agent.match_scadenze_list(use_saved_db=True)
            if res.get("ok"):
                txt, kb = _format_scadenze_telegram_report(res, cfg=cfg)
                tg_send_message(token, chat_id, txt, reply_markup=kb)
                return res
            tg_send_message(token, chat_id, "ℹ️ Nessuna lista scadenze salvata al momento. Inviami direttamente il PDF delle scadenze!", reply_markup=_main_menu_keyboard())
            return res

        if cb_data == "menu:opportunita":
            ro = ai_agent.get_revenue_growth_opportunities()
            if ro.get("ok"):
                lines = [
                    f"📈 <b>OPPORTUNITÀ PER AUMENTARE IL FATTURATO</b>",
                    f"Clienti con margine di crescita / fermi: <b>{ro.get('totale_opportunita', 0)}</b>\n",
                ]
                for op in (ro.get("opportunita") or [])[:8]:
                    missing_str = ", ".join(_esc(p.get("nome")) for p in (op.get("prodotti_consigliati") or [])[:3])
                    lines.append(
                        f"• <b>{_esc(op['cliente_nome'])}</b> ({_esc(op.get('motivo') or op.get('zona') or '')})"
                        + (f"\n  💡 Proponi: {missing_str}" if missing_str else "")
                    )
                tg_send_message(token, chat_id, "\n".join(lines), reply_markup=_main_menu_keyboard())
                return ro
            tg_send_message(token, chat_id, "⚠️ Impossibile elaborare le opportunità ora.", reply_markup=_main_menu_keyboard())
            return ro

        if cb_data == "menu:volantino":
            sc_res = ai_agent.match_scadenze_list(use_saved_db=True)
            items = (sc_res.get("scadenze_items") or []) if sc_res.get("ok") else []
            if not items:
                tg_send_message(token, chat_id, "⚠️ Nessuna lista scadenze presente per creare il volantino 4×4. Inviami prima un PDF Scadenze!", reply_markup=_main_menu_keyboard())
                return {"ok": False}
            v_res = _create_4x4_scadenze_flyer("Tutti i Clienti", items)
            if v_res.get("ok"):
                ed_url = _site_url(v_res["editor_path"], cfg)
                tg_send_message(
                    token,
                    chat_id,
                    f"🎨 <b>Volantino Scadenze 4×4 creato!</b>\n"
                    f"📄 Nome: <b>{_esc(v_res['nome_volantino'])}</b> ({v_res['pages_count']} pagine)\n"
                    f"🔗 <a href=\"{ed_url}\">Apri Editor Normale 4×4 sul sito</a>",
                    reply_markup=_main_menu_keyboard(),
                )
            return v_res

        if cb_data == "menu:guida":
            tg_send_message(token, chat_id, _build_help_text(), reply_markup=_main_menu_keyboard())
            return {"ok": True}

        if cb_data.startswith("scad_flyer:"):
            pid = cb_data.split(":", 1)[1]
            pf = _get_pending_file(pid)
            items = (pf.get("parsed") or {}).get("scadenze_items") if pf else None
            if not items:
                sc_res = ai_agent.match_scadenze_list(use_saved_db=True)
                items = sc_res.get("scadenze_items") or []
            v_res = _create_4x4_scadenze_flyer("Tutti i Clienti", items)
            if v_res.get("ok"):
                ed_url = _site_url(v_res["editor_path"], cfg)
                tg_send_message(
                    token,
                    chat_id,
                    f"🎨 <b>Volantino Scadenze 4×4 pronto!</b>\n🔗 <a href=\"{ed_url}\">Apri &amp; Scarica dal Sito</a>",
                    reply_markup=_main_menu_keyboard(),
                )
            else:
                tg_send_message(token, chat_id, f"⚠️ {_esc(v_res.get('error'))}", reply_markup=_main_menu_keyboard())
            return v_res

        if cb_data.startswith("fatt_pick:"):
            parts = cb_data.split(":")
            if len(parts) == 3:
                pid, cid_str = parts[1], parts[2]
                pf = _get_pending_file(pid)
                if not pf:
                    tg_send_message(token, chat_id, "⚠️ File scaduto, inviamelo nuovamente.", reply_markup=_main_menu_keyboard())
                    return {"ok": False}
                parsed = dict(pf.get("parsed") or {})
                parsed["detected_cliente_id"] = int(cid_str)
                msg_out, kb = _process_pdf_as_order(
                    chat_id, cfg,
                    raw_text=pf.get("raw_text") or "",
                    filename=pf.get("filename") or "Ordine.pdf",
                    pre_parsed=parsed,
                )
                _delete_pending_file(pid)
                tg_send_message(token, chat_id, msg_out, reply_markup=kb)
                return {"ok": True}

        if cb_data.startswith("pdf:"):
            parts = cb_data.split(":")
            if len(parts) == 3:
                pid, mode = parts[1], parts[2]
                pf = _get_pending_file(pid)
                if not pf:
                    tg_send_message(token, chat_id, "⚠️ File non più in memoria, reinvia il PDF.", reply_markup=_main_menu_keyboard())
                    return {"ok": False}
                raw_txt = pf.get("raw_text") or ""
                parsed = pf.get("parsed") or {}
                items = parsed.get("items") or []

                if mode == "ordine":
                    msg_out, kb = _process_pdf_as_order(
                        chat_id, cfg,
                        raw_text=raw_txt,
                        filename=pf.get("filename") or "Ordine.pdf",
                    )
                    if "Scegli" not in msg_out and "Tocca uno dei clienti" not in msg_out:
                        _delete_pending_file(pid)
                    tg_send_message(token, chat_id, msg_out, reply_markup=kb)
                    return {"ok": True}

                elif mode == "prodotti":
                    m_res = match_generic_products_pdf(raw_text=raw_txt, pre_items=items)
                    _delete_pending_file(pid)
                    if m_res.get("ok"):
                        tg_send_message(token, chat_id, m_res["text_html"], reply_markup=_main_menu_keyboard())
                        return m_res
                    tg_send_message(token, chat_id, f"⚠️ {_esc(m_res.get('error'))}", reply_markup=_main_menu_keyboard())
                    return m_res

                elif mode == "scadenze":
                    msg_out, kb = _process_pdf_as_scadenze(
                        chat_id, cfg,
                        raw_text=raw_txt,
                        filename=pf.get("filename") or "Scadenze.pdf",
                        fallback_items=items,
                    )
                    _delete_pending_file(pid)
                    tg_send_message(token, chat_id, msg_out, reply_markup=kb)
                    return {"ok": True}

        return {"ok": True}

    # 2. Gestione Messaggi & Documenti
    msg = update.get("message") or update.get("edited_message") or {}
    if not msg:
        return {"ok": True}

    chat_id = (msg.get("chat") or {}).get("id")
    if not chat_id:
        return {"ok": True}

    text = (msg.get("text") or msg.get("caption") or "").strip()
    doc = msg.get("document") or {}
    low = text.lower()

    # /id risponde sempre anche prima dell'autorizzazione
    if low.startswith("/id"):
        _log_tg_event(chat_id, "in", "/id")
        tg_send_message(token, chat_id, f"🆔 Il tuo Telegram Chat ID è:\n<code>{chat_id}</code>\n\nCopialo nella pagina <b>Bot Telegram</b> del gestionale.")
        return {"ok": True, "chat_id": chat_id}

    # Auto-collegamento sicuro al primo /start se nessun admin chat_id è ancora salvato
    if not allowed_ids and low.startswith("/start"):
        _log_tg_event(chat_id, "in", "/start (auto-link)")
        cfg = save_telegram_config({"chat_id": str(chat_id)})
        allowed_ids = _authorized_chat_ids(cfg)
        tg_send_message(
            token,
            chat_id,
            f"✅ <b>Bot Telegram collegato automaticamente!</b>\n"
            f"🆔 Chat ID registrato: <code>{chat_id}</code>\n\n"
            f"Ora puoi inviarmi PDF (ordini, prodotti, scadenze), aggiornare il fatturato dei clienti o chiedermi qualsiasi operazione sul gestionale.",
            reply_markup=_main_menu_keyboard(),
        )
        return {"ok": True, "auto_linked": True, "chat_id": chat_id}

    if allowed_ids and str(chat_id) not in allowed_ids:
        _log_tg_event(chat_id, "in", f"[non autorizzato] {text[:100]}")
        tg_send_message(
            token,
            chat_id,
            f"🔒 Bot privato riservato all'amministratore.\n"
            f"🆔 Il tuo Chat ID è: <code>{chat_id}</code>\n\n"
            f"Copialo nella pagina <b>Bot Telegram</b> sul sito se vuoi abilitarlo.",
        )
        return {"ok": False, "error": "unauthorized", "chat_id": chat_id}

    _log_tg_event(chat_id, "in", f"{'[Doc: ' + str(doc.get('file_name') or '') + '] ' if doc else ''}{text[:140]}")

    # 2A. File / Documenti (PDF, Excel, CSV)
    if doc:
        fname = str(doc.get("file_name") or "documento.pdf")
        f_ext = os.path.splitext(fname)[1].lower()
        if f_ext not in (".pdf", ".xlsx", ".xls", ".csv", ".txt"):
            tg_send_message(token, chat_id, "⚠️ Formato non supportato. Inviami file <b>PDF</b>, <b>Excel (.xlsx)</b> o <b>CSV</b>.")
            return {"ok": False, "error": "unsupported_file"}

        tmp_path = None
        try:
            tmp_path = tg_download_document(token, doc.get("file_id"), fname)
            if not tmp_path:
                tg_send_message(token, chat_id, "❌ Impossibile scaricare il file da Telegram. Verifica il Token Bot.")
                return {"ok": False, "error": "download_failed"}

            fname_low = fname.lower()
            items_gen, raw_txt = _read_file_text_and_items(tmp_path)
            raw_low = raw_txt.lower()

            # Classificazione intelligente con priorità a didascalia esplicita
            has_date_in_promo_pdf = False
            if f_ext == ".pdf" and _PARSE_PROMO_SCADENZE and ("scad" in raw_low or "scad" in low or "scad" in fname_low):
                try:
                    sc_check = _PARSE_PROMO_SCADENZE(tmp_path) or []
                    has_date_in_promo_pdf = any(
                        re.search(r"\d{1,2}[\/\-\.]\d{1,2}[\/\-\.]\d{2,4}", str(o.get("scadenza") or ""))
                        for o in sc_check
                    )
                except Exception:
                    has_date_in_promo_pdf = False

            is_scadenze = (
                "scad" in low
                or "scad" in fname_low
                or any(it.get("scadenza") for it in items_gen)
                or has_date_in_promo_pdf
            )
            is_pesce = any(k in low or k in fname_low for k in ("pesce", "ittico"))
            is_prodotti_lookup = any(k in low or k in fname_low for k in ("chi lavora", "prodott", "listino", "catalogo", "offerta", "promo"))
            is_ordine_explicit = any(k in low or k in fname_low for k in ("ordine", "ordini", "fatturato", "ddt", "bolla", "consegna", "scarico"))

            if is_scadenze and not is_ordine_explicit:
                msg_out, kb = _process_pdf_as_scadenze(
                    chat_id, cfg,
                    pdf_path=tmp_path,
                    raw_text=(raw_txt or text),
                    filename=fname,
                    fallback_items=items_gen,
                )
                tg_send_message(token, chat_id, msg_out, reply_markup=kb)
                return {"ok": True, "kind": "scadenze"}

            if is_pesce:
                res_f = ai_agent.match_daily_fish_list(raw_text=(text + "\n" + raw_txt).strip(), items=items_gen)
                if res_f.get("ok"):
                    lines = [f"🐟 <b>MATCHING ITTICO / PESCE</b>\nClienti diretti: <b>{res_f.get('totale_clienti_diretti', 0)}</b>\n"]
                    for c in (res_f.get("clienti_target") or [])[:8]:
                        lines.append(f"• <b>{_esc(c['cliente_nome'])}</b> ({c.get('num_match_diretti', 0)} prod.)\n<code>{_esc(c.get('messaggio_whatsapp'))}</code>")
                    tg_send_message(token, chat_id, "\n".join(lines), reply_markup=_main_menu_keyboard())
                    return res_f

            if is_ordine_explicit:
                msg_out, kb = _process_pdf_as_order(chat_id, cfg, pdf_path=tmp_path, raw_text=raw_txt, filename=fname, caption=text)
                tg_send_message(token, chat_id, msg_out, reply_markup=kb)
                return {"ok": True, "kind": "ordine"}

            if is_prodotti_lookup:
                m_res = match_generic_products_pdf(pdf_path=tmp_path, raw_text=raw_txt, pre_items=items_gen)
                if m_res.get("ok"):
                    tg_send_message(token, chat_id, m_res["text_html"], reply_markup=_main_menu_keyboard())
                    return m_res

            # Nessuna didascalia: se è chiaramente un ordine di un cliente riconosciuto con importo, chiedi conferma o registra;
            # per sicurezza proponi i 3 bottoni rapidi (+ auto-rilevamento cliente) così l'utente decide con 1 tocco!
            p_ord = ai_agent.parse_daily_order_pdf_or_text(pdf_path=tmp_path, raw_text=raw_txt) if f_ext == ".pdf" else {}
            pid = _save_pending_file(chat_id, fname, "choose_pdf_mode", raw_txt, {"items": items_gen, "parsed_order": p_ord})
            cli_hint = ""
            if p_ord.get("detected_cliente_nome"):
                cli_hint = f"\n👤 Possibile cliente rilevato: <b>{_esc(p_ord['detected_cliente_nome'])}</b>"
                if p_ord.get("totale_ordine"):
                    cli_hint += f" ({_fmt_eur(p_ord['totale_ordine'])})"

            prompt_txt = (
                f"📄 Ho ricevuto <b>{_esc(fname)}</b> ({len(items_gen)} articoli letti).{cli_hint}\n\n"
                f"Cosa vuoi che faccia con questo file?"
            )
            kb_choose = {
                "inline_keyboard": [
                    [{"text": "📦 Registra Ordine / Aggiorna Fatturato", "callback_data": f"pdf:{pid}:ordine"}],
                    [{"text": "🔎 Chi lavora questi Prodotti?", "callback_data": f"pdf:{pid}:prodotti"}],
                    [{"text": "⏳ Lista Scadenze + Messaggi + Volantino 4×4", "callback_data": f"pdf:{pid}:scadenze"}],
                ]
            }
            tg_send_message(token, chat_id, prompt_txt, reply_markup=kb_choose)
            return {"ok": True, "pending_id": pid}
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass

    if not text:
        tg_send_message(token, chat_id, "🤖 Scrivi un comando oppure inviami un PDF!", reply_markup=_main_menu_keyboard())
        return {"ok": True}

    # 2B. Eventuale risposta testuale col nome del cliente per un file ordine in sospeso
    if not low.startswith("/"):
        try:
            with _GET_DB() as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT id FROM telegram_pending_files WHERE chat_id = %s AND file_kind = %s ORDER BY created_at DESC LIMIT 1",
                    (str(chat_id), "awaiting_order_client"),
                )
                r_pend = cur.fetchone()
            if r_pend:
                pf = _get_pending_file(r_pend["id"])
                snap_c = ai_agent.get_db_snapshot()
                cli_hit = ai_agent.find_best_client(text, snap_c.get("clienti") or [])
                if cli_hit and pf:
                    parsed = dict(pf.get("parsed") or {})
                    parsed["detected_cliente_id"] = int(cli_hit["id"])
                    parsed["detected_cliente_nome"] = cli_hit["nome"]
                    msg_out, kb = _process_pdf_as_order(
                        chat_id, cfg,
                        raw_text=pf.get("raw_text") or "",
                        filename=pf.get("filename") or "Ordine.pdf",
                        pre_parsed=parsed,
                    )
                    _delete_pending_file(pf["id"])
                    tg_send_message(token, chat_id, msg_out, reply_markup=kb)
                    return {"ok": True, "resolved_pending": pf["id"]}
        except Exception:
            pass

    # 2C. Comandi rapidi Telegram & Frasi naturali dedicate
    cmd = low.split()[0].split("@")[0] if low.startswith("/") else ""

    if cmd in ("/start", "/menu"):
        tg_send_message(
            token,
            chat_id,
            "🤖 <b>Assistente Telegram Horeca Suite</b>\n\n"
            "Puoi inviarmi:\n"
            "• 📄 <b>PDF Ordini</b> → aggiorno il fatturato e i prodotti lavorati\n"
            "• 🔎 <b>PDF Prodotti</b> → ti dico subito quali clienti li lavorano\n"
            "• ⏳ <b>PDF Scadenze</b> → preparo i messaggi (escludendo chi paga già meno a listino) e il Volantino 4×4\n"
            "• 💶 <b>Cifre rapide</b> → es. <code>/aggiorna Mario 850</code> o <i>«Ho visitato Mario, ordine 400€»</i>\n\n"
            "Usa i pulsanti qui sotto o scrivimi liberamente!",
            reply_markup=_main_menu_keyboard(),
        )
        return {"ok": True}

    if cmd == "/aiuto" or cmd == "/help" or low in ("aiuto", "comandi", "guida"):
        tg_send_message(token, chat_id, _build_help_text(), reply_markup=_main_menu_keyboard())
        return {"ok": True}

    if cmd == "/domani" or any(k in low for k in ("ordini di domani", "ordini domani", "consegne domani", "chi ordina domani", "giri domani", "visite domani")):
        rep = build_next_day_orders_report()
        tg_send_message(token, chat_id, rep["text_html"], reply_markup=_main_menu_keyboard())
        return rep

    if cmd == "/fatturato" or any(k in low for k in ("andamento fatturato", "stesso periodo", "mese scorso", "mese precedente", "come va il fatturato")):
        rep = build_revenue_mtd_comparison_report()
        tg_send_message(token, chat_id, rep["text_html"], reply_markup=_main_menu_keyboard())
        return rep

    if cmd == "/volantino":
        sc_res = ai_agent.match_scadenze_list(use_saved_db=True)
        items = (sc_res.get("scadenze_items") or []) if sc_res.get("ok") else []
        if not items:
            tg_send_message(token, chat_id, "⚠️ Nessuna lista scadenze salvata al momento. Inviami prima il PDF delle scadenze!", reply_markup=_main_menu_keyboard())
            return {"ok": False}
        v_res = _create_4x4_scadenze_flyer("Tutti i Clienti", items)
        if v_res.get("ok"):
            ed_url = _site_url(v_res["editor_path"], cfg)
            tg_send_message(
                token,
                chat_id,
                f"🎨 <b>Volantino Scadenze 4×4 creato!</b>\n📄 {_esc(v_res['nome_volantino'])}\n🔗 <a href=\"{ed_url}\">Apri Editor Normale 4×4 sul sito</a>",
                reply_markup=_main_menu_keyboard(),
            )
        return v_res

    if cmd == "/opportunita":
        ro = ai_agent.get_revenue_growth_opportunities()
        if ro.get("ok"):
            lines = [f"📈 <b>OPPORTUNITÀ VENDITA ({ro.get('totale_opportunita', 0)} clienti)</b>\n"]
            for op in (ro.get("opportunita") or [])[:8]:
                missing_str = ", ".join(_esc(p.get("nome")) for p in (op.get("prodotti_consigliati") or [])[:3])
                lines.append(f"• <b>{_esc(op['cliente_nome'])}</b> ({_esc(op.get('motivo') or '')})" + (f"\n  💡 {missing_str}" if missing_str else ""))
            tg_send_message(token, chat_id, "\n".join(lines), reply_markup=_main_menu_keyboard())
            return ro

    if cmd == "/scadenze" or low.startswith(("scadenz:", "scadenze:", "lista scadenze")):
        clean_sc = re.sub(r"^/scadenze(@\w+)?\s*", "", text, flags=re.IGNORECASE).strip()
        res_s = ai_agent.match_scadenze_list(raw_text=clean_sc, use_saved_db=(not bool(clean_sc)))
        if res_s.get("ok"):
            txt_s, kb_s = _format_scadenze_telegram_report(res_s, cfg=cfg)
            tg_send_message(token, chat_id, txt_s, reply_markup=kb_s)
            return res_s
        tg_send_message(token, chat_id, f"⚠️ {_esc(res_s.get('error', 'Nessuna scadenza trovata.'))}", reply_markup=_main_menu_keyboard())
        return res_s

    if cmd == "/cerca":
        q_prod = re.sub(r"^/cerca(@\w+)?\s*", "", text, flags=re.IGNORECASE).strip()
        if not q_prod:
            tg_send_message(token, chat_id, "Scrivi il nome o codice del prodotto dopo <code>/cerca</code> (es. <code>/cerca salmone</code>).")
            return {"ok": False}
        snap = ai_agent.get_db_snapshot()
        sr = ai_agent.search_clients_by_product_or_similar(q_prod, snap)
        tg_send_message(token, chat_id, _format_product_search_telegram(sr), reply_markup=_main_menu_keyboard())
        return {"ok": True}

    # 2D. Aggiornamento fatturato rapido (/aggiorna o frase diretta con importo)
    snap = ai_agent.get_db_snapshot()
    rev_res = quick_update_client_revenue(text, snap, cfg=cfg)
    if rev_res is not None:
        msg_r = rev_res.get("message") if rev_res.get("ok") else rev_res.get("error", "Errore")
        tg_send_message(token, chat_id, msg_r, reply_markup=_main_menu_keyboard())
        return rev_res

    # 2E. Fallback universale tramite Agente AI (OpenAI + Router Locale su tutto il sito)
    api_key, _ = ai_agent.get_openai_config()
    ai_out = None
    if api_key:
        try:
            choice, _ = ai_agent.call_openai_agent(text, {"path": "/bot"}, snap, [], "")
            if choice:
                tool_calls = choice.get("tool_calls") or []
                if tool_calls:
                    tc = tool_calls[0]["function"]
                    try:
                        fn_args = json.loads(tc.get("arguments") or "{}")
                    except Exception:
                        fn_args = {}
                    ai_out = ai_agent.build_action_from_intent(tc.get("name"), fn_args, snap, {"path": "/bot"}, [], auto_execute=True)
                elif choice.get("content"):
                    ai_out = {"reply": choice["content"]}
        except Exception as e:
            print(f"[Telegram] OpenAI agent fallback warn: {e}")

    if not ai_out:
        ai_out = ai_agent.local_smart_router(text, {"path": "/bot"}, snap, [], auto_execute=True)

    # Gestisci anche azioni strutturate restituite dall'AI (scadenze, pesce, ricerca prodotto, redirect)
    if ai_out.get("scadenze_matches"):
        txt_s, kb_s = _format_scadenze_telegram_report(ai_out["scadenze_matches"], cfg=cfg)
        tg_send_message(token, chat_id, txt_s, reply_markup=kb_s)
        return ai_out

    if ai_out.get("search_results"):
        tg_send_message(token, chat_id, _format_product_search_telegram(ai_out["search_results"]), reply_markup=_main_menu_keyboard())
        return ai_out

    if ai_out.get("fish_matches") and ai_out["fish_matches"].get("ok"):
        fm = ai_out["fish_matches"]
        lines_f = [f"🐟 <b>MATCHING ITTICO / PESCE</b>\nClienti diretti: <b>{fm.get('totale_clienti_diretti', 0)}</b>\n"]
        for c in (fm.get("clienti_target") or [])[:8]:
            lines_f.append(f"• <b>{_esc(c['cliente_nome'])}</b> ({c.get('num_match_diretti', 0)} prod.)\n<code>{_esc(c.get('messaggio_whatsapp'))}</code>")
        tg_send_message(token, chat_id, "\n".join(lines_f), reply_markup=_main_menu_keyboard())
        return ai_out

    reply_html = _markdown_to_telegram_html(ai_out.get("reply") or "Operazione completata.")
    redir = ai_out.get("redirect_url") or (ai_out.get("auto_executed") or {}).get("redirect_url")
    redir_lbl = ai_out.get("redirect_label") or (ai_out.get("auto_executed") or {}).get("redirect_label") or "Apri sul sito"
    if redir:
        reply_html += f"\n\n🔗 <a href=\"{_site_url(redir, cfg)}\">{_esc(redir_lbl)}</a>"
    tg_send_message(token, chat_id, reply_html, reply_markup=_main_menu_keyboard())
    return {"ok": True, "ai": ai_out}


def _format_product_search_telegram(sr: dict) -> str:
    exact = sr.get("exact_products") or []
    sim = sr.get("similar_products") or []
    cross = sr.get("cross_sell_clients") or []
    lines = [
        f"🔍 <b>RICERCA PRODOTTO: «{_esc(sr.get('query') or '')}»</b>",
        f"Articoli trovati: <b>{len(exact)}</b> · Clienti diretti: <b>{sr.get('totale_clienti_diretti', 0)}</b> · Simili: <b>{sr.get('totale_clienti_simili', 0)}</b>\n",
    ]
    for p in exact[:10]:
        cli_list = p.get("clienti") or []
        cod_s = f"<code>{_esc(p['codice'])}</code> " if p.get("codice") else ""
        lines.append(f"📦 {cod_s}<b>{_esc(p['nome'])}</b> ({_fmt_eur(p.get('prezzo_catalogo'))})")
        if cli_list:
            for c in cli_list[:8]:
                prz = c.get("prezzo_offerta") or c.get("prezzo_attuale") or 0
                prz_s = f" · {_fmt_eur(prz)}" if prz > 0 else ""
                lines.append(f"  • <b>{_esc(c['cliente_nome'])}</b> [{_esc(c['stato'])}]{prz_s}")
        else:
            lines.append("  <i>Nessun cliente associato ancora.</i>")
    if cross:
        lines.append("\n💡 <b>Clienti che lavorano prodotti simili (Cross-sell):</b>")
        for cr in cross[:6]:
            lines.append(f"• <b>{_esc(cr['cliente_nome'])}</b> (lavora: {_esc(cr.get('prodotto_simile'))})")
    if not exact and not sim:
        lines.append("Nessun prodotto corrispondente trovato nel catalogo.")
    return "\n".join(lines)


def _markdown_to_telegram_html(md_text: str) -> str:
    txt = _esc(md_text or "")
    txt = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", txt)
    txt = re.sub(r"`([^`]+)`", r"<code>\1</code>", txt)
    return txt


def _build_help_text() -> str:
    return (
        "📖 <b>GUIDA BOT TELEGRAM HORECA SUITE</b>\n\n"
        "<b>1️⃣ Invia qualsiasi PDF dal cellulare:</b>\n"
        "• <b>PDF Ordine</b> (scrivi <i>ordine</i> in didascalia o invialo diretto): registra l'ordine, aggiorna il fatturato e segnala i prodotti abituali mancanti.\n"
        "• <b>PDF Prodotti / Listino</b> (scrivi <i>prodotti</i> o scegli il bottone): ti dice subito chi lavora ogni referenza e a che prezzo.\n"
        "• <b>PDF Scadenze</b> (scrivi <i>scadenze</i>): prepara i messaggi WhatsApp/Telegram per i clienti interessati, <b>escludendo automaticamente</b> i prodotti che il cliente paga già meno nel suo listino (avvisandoti soltanto), più bottone 1-clic per il <b>Volantino 4×4</b>.\n\n"
        "<b>2️⃣ Aggiorna Fatturato al volo:</b>\n"
        "• <code>/aggiorna NomeCliente 850</code> → aggiunge € 850 al fatturato corrente\n"
        "• <code>imposta fatturato NomeCliente novembre 3200</code> → imposta il totale del mese\n\n"
        "<b>3️⃣ Report &amp; Comandi rapidi:</b>\n"
        "• /domani → Ordini, scarichi e visite di domani\n"
        "• /fatturato → Confronto mese attuale vs stesso periodo mese precedente\n"
        "• /cerca <i>prodotto</i> → Clienti che lavorano quel prodotto\n"
        "• /opportunita → Clienti fermi / da recuperare\n"
        "• /volantino → Genera subito Volantino Scadenze 4×4\n\n"
        "<b>4️⃣ Controllo totale del sito:</b>\n"
        "Scrivimi in linguaggio naturale qualsiasi cosa (creare/modificare clienti, fissare visite, cambiare prezzi, generare comparatori)."
    )


# ==============================================================================
# PROMEMORIA GIORNALIERO AUTOMATICO
# ==============================================================================
def send_daily_telegram_digest(force: bool = False) -> dict:
    cfg = get_telegram_config()
    token = cfg.get("bot_token") or ""
    chat_ids = _authorized_chat_ids(cfg)
    if not token or not chat_ids:
        return {"ok": False, "error": "Token Bot Telegram o Chat ID non configurati."}

    today_str = str(_rome_now().date())
    if not force and cfg.get("last_daily_sent_date") == today_str:
        return {"ok": True, "skipped": True, "reason": "Report già inviato oggi."}

    parts = [f"🤖 <b>RIEPILOGO GIORNALIERO GESTIONALE ({_rome_now().strftime('%d/%m/%Y %H:%M')})</b>"]
    if cfg.get("daily_include_orders", "1") == "1":
        parts.append(build_next_day_orders_report()["text_html"])
    if cfg.get("daily_include_revenue", "1") == "1":
        parts.append(build_revenue_mtd_comparison_report()["text_html"])

    full_msg = "\n\n" + ("\n" + "─" * 24 + "\n\n").join(parts)
    if len(parts) == 1:
        full_msg = build_next_day_orders_report()["text_html"] + "\n\n" + build_revenue_mtd_comparison_report()["text_html"]
    else:
        full_msg = parts[0] + "\n\n" + "\n\n".join(parts[1:])

    sent_cnt = 0
    errors = []
    for cid in chat_ids:
        r = tg_send_message(token, cid, full_msg, reply_markup=_main_menu_keyboard())
        if r.get("ok"):
            sent_cnt += 1
        else:
            errors.append(r.get("description") or "Errore invio")

    if sent_cnt > 0:
        save_telegram_config({"last_daily_sent_date": today_str})
        return {"ok": True, "sent_to": sent_cnt}
    return {"ok": False, "error": "; ".join(errors) or "Invio fallito."}


def _daily_scheduler_loop():
    time.sleep(25)
    while True:
        try:
            cfg = get_telegram_config()
            if cfg.get("daily_enabled") == "1" and cfg.get("bot_token") and cfg.get("chat_id"):
                now_it = _rome_now()
                today_str = str(now_it.date())
                target_hm = cfg.get("daily_time") or "18:30"
                cur_hm = now_it.strftime("%H:%M")
                if cfg.get("last_daily_sent_date") != today_str and cur_hm >= target_hm:
                    send_daily_telegram_digest(force=False)
        except Exception as e:
            print(f"[Telegram Scheduler] warning: {e}")
        time.sleep(60)


def _start_scheduler_once():
    global _SCHEDULER_STARTED
    with _SCHEDULER_LOCK:
        if _SCHEDULER_STARTED:
            return
        if os.getenv("PYTEST_CURRENT_TEST") or os.getenv("DISABLE_TELEGRAM_SCHEDULER") == "1":
            return
        _SCHEDULER_STARTED = True
        t = threading.Thread(target=_daily_scheduler_loop, daemon=True, name="TelegramDailyDigest")
        t.start()


# ==============================================================================
# ROUTES FLASK: WEBHOOK, CONFIG DASHBOARD, TEST & CRON
# ==============================================================================
@telegram_bp.route("/telegram/webhook", methods=["POST"])
def telegram_webhook_route():
    cfg = get_telegram_config()
    sec = (cfg.get("webhook_secret") or "").strip()
    hdr_sec = (request.headers.get("X-Telegram-Bot-Api-Secret-Token") or "").strip()
    if sec and hdr_sec and hdr_sec != sec:
        return jsonify({"ok": False, "error": "Invalid secret token"}), 403

    update = request.get_json(silent=True) or {}
    try:
        res = handle_telegram_update(update, cfg=cfg)
        return jsonify(res if isinstance(res, dict) else {"ok": True})
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 200  # 200 evita retry infiniti da Telegram


def _prepare_and_validate_payload(
    data: dict,
    cur_cfg: dict,
    bot_id=None,
    defer_chat_validation: bool = False,
) -> tuple[dict, bool, str | None]:
    """Prepara aggiornamenti config sanitizzati, gestendo eventuale inversione Token <-> Chat ID."""
    updates = dict(data or {})
    raw_tok = updates.get("bot_token")
    has_new_tok = bool(raw_tok and "..." not in str(raw_tok) and str(raw_tok).strip())
    cand_tok = _sanitize_bot_token(raw_tok) if has_new_tok else _sanitize_bot_token(cur_cfg.get("bot_token") or "")
    cand_cid = updates.get("chat_id") if "chat_id" in updates else cur_cfg.get("chat_id", "")

    fixed_tok, fixed_cid, auto_swapped = _maybe_unswap_token_and_chat(cand_tok, cand_cid)
    if auto_swapped:
        updates["bot_token"] = fixed_tok
        updates["chat_id"] = fixed_cid
    elif has_new_tok:
        updates["bot_token"] = fixed_tok

    if not auto_swapped and cand_cid and _BOT_TOKEN_RE.match(_sanitize_bot_token(cand_cid)):
        return updates, auto_swapped, (
            "Hai incollato il Bot Token (contiene ':') nel campo del Chat ID! "
            "Spostalo nel campo sopra 'Bot Token (da @BotFather)': qui va inserito solo il tuo Chat ID numerico (es. 123456789) o usa 'Rileva Automaticamente'."
        )

    if fixed_tok and (_NUMERIC_ID_RE.match(fixed_tok) or ":" not in fixed_tok):
        return updates, auto_swapped, (
            "Hai inserito un numero o testo senza ':' (probabilmente il Chat ID) al posto del Bot Token! "
            "Il Bot Token di @BotFather contiene sempre ':' (es. 1234567890:AAF...)."
        )

    if not defer_chat_validation and ("chat_id" in updates or auto_swapped):
        bot_id_guess = bot_id or (fixed_tok.split(":")[0] if ":" in fixed_tok and fixed_tok.split(":")[0].isdigit() else None)
        cleaned_cid, cid_err = _validate_and_clean_chat_ids(fixed_cid, bot_id=bot_id_guess)
        if cid_err:
            return updates, auto_swapped, cid_err
        updates["chat_id"] = cleaned_cid
    return updates, auto_swapped, None


@telegram_bp.route("/api/telegram/config", methods=["GET", "POST"])
def api_telegram_config():
    if not session.get("logged_in"):
        return jsonify({"ok": False, "error": "Non autorizzato"}), 401

    if request.method == "POST":
        data = dict(request.get_json(silent=True) or {})
        cur_cfg = get_telegram_config()
        updates, auto_swapped, val_err = _prepare_and_validate_payload(data, cur_cfg)
        if val_err:
            return jsonify({"ok": False, "error": val_err}), 400
        saved = save_telegram_config(updates)
        out = dict(saved)
        out["has_token"] = bool(saved.get("bot_token"))
        out["bot_token_masked"] = _mask_token(saved.get("bot_token"))
        out.pop("bot_token", None)
        return jsonify({"ok": True, "config": out, "auto_swapped": auto_swapped})

    cfg = get_telegram_config()
    out = dict(cfg)
    out["has_token"] = bool(cfg.get("bot_token"))
    out["bot_token_masked"] = _mask_token(cfg.get("bot_token"))
    out.pop("bot_token", None)
    return jsonify({"ok": True, "config": out, "logs": get_recent_tg_logs(20)})


@telegram_bp.route("/api/telegram/status", methods=["GET"])
def api_telegram_status():
    if not session.get("logged_in"):
        return jsonify({"ok": False, "error": "Non autorizzato"}), 401

    cfg = get_telegram_config()
    token = _sanitize_bot_token(cfg.get("bot_token") or "")
    clean_url, is_local = _normalize_public_url(cfg.get("public_url") or "", flask_request=request)
    status = {
        "ok": True,
        "has_token": bool(token),
        "bot_ok": False,
        "bot_username": cfg.get("bot_username") or "",
        "bot_id": None,
        "bot_error": "",
        "chat_id": cfg.get("chat_id") or "",
        "chat_id_warning": "",
        "public_url": clean_url,
        "is_local_url": is_local,
        "connection_mode": cfg.get("connection_mode", "auto"),
        "polling_active": bool(_POLLING_STATE.get("running")),
        "polling_error": _POLLING_STATE.get("last_error") or "",
        "webhook_url": "",
        "webhook_last_error": "",
        "pending_update_count": 0,
        "start_link": f"https://t.me/{cfg['bot_username']}?start=connect" if cfg.get("bot_username") else "",
    }
    if not token:
        return jsonify(status)

    me = tg_api_call(token, "getMe", {})
    if me.get("ok"):
        r = me.get("result") or {}
        status["bot_ok"] = True
        status["bot_username"] = r.get("username") or status["bot_username"]
        status["bot_id"] = r.get("id")
        if status["bot_username"]:
            status["start_link"] = f"https://t.me/{status['bot_username']}?start=connect"
            if status["bot_username"] != (cfg.get("bot_username") or ""):
                save_telegram_config({"bot_username": status["bot_username"]})
    else:
        status["bot_error"] = _translate_telegram_error(me.get("description") or "Errore getMe")
        return jsonify(status)

    if status["chat_id"]:
        _, cid_warn = _validate_and_clean_chat_ids(status["chat_id"], bot_id=status["bot_id"])
        if cid_warn:
            status["chat_id_warning"] = cid_warn

    wh = tg_api_call(token, "getWebhookInfo", {})
    if wh.get("ok"):
        wr = wh.get("result") or {}
        status["webhook_url"] = wr.get("url") or ""
        status["webhook_last_error"] = wr.get("last_error_message") or ""
        status["pending_update_count"] = int(wr.get("pending_update_count") or 0)

    return jsonify(status)


@telegram_bp.route("/api/telegram/connect", methods=["POST"])
def api_telegram_connect():
    if not session.get("logged_in"):
        return jsonify({"ok": False, "error": "Non autorizzato"}), 401

    data = dict(request.get_json(silent=True) or {})
    cur_cfg = get_telegram_config()
    updates, auto_swapped, val_err = _prepare_and_validate_payload(data, cur_cfg, defer_chat_validation=True)
    if val_err:
        return jsonify({"ok": False, "error": val_err}), 400

    clean_tok = _sanitize_bot_token(updates.get("bot_token") or cur_cfg.get("bot_token") or "")
    if not clean_tok:
        return jsonify({"ok": False, "error": "Inserisci prima il Bot Token ottenuto da @BotFather (es. 1234567890:AAF...)."}), 400

    raw_public_url = (updates.get("public_url") or "").strip()
    if raw_public_url:
        clean_url, _ = _normalize_public_url(raw_public_url, flask_request=request)
    else:
        clean_url, req_is_local = _normalize_public_url("", flask_request=request)
        if (not clean_url or req_is_local) and cur_cfg.get("public_url"):
            saved_clean, saved_local = _normalize_public_url(cur_cfg.get("public_url"), flask_request=request)
            if saved_clean and not saved_local:
                clean_url = saved_clean
    connection_mode = str(updates.get("connection_mode") or cur_cfg.get("connection_mode") or "auto").strip().lower()
    if connection_mode not in ("auto", "webhook", "polling"):
        connection_mode = "auto"

    base_updates = {
        "bot_token": clean_tok,
        "public_url": clean_url,
        "connection_mode": connection_mode,
    }
    for pref_k in ("daily_enabled", "daily_time", "daily_include_orders", "daily_include_revenue"):
        if pref_k in updates:
            base_updates[pref_k] = updates[pref_k]
    cfg = save_telegram_config(base_updates)

    res = tg_setup_webhook_and_commands(
        cfg["bot_token"],
        clean_url,
        cfg.get("webhook_secret", ""),
        connection_mode=connection_mode,
        flask_request=request,
    )
    if not res.get("ok"):
        return jsonify({**res, "ok": False}), 400

    raw_cid = updates.get("chat_id") if ("chat_id" in updates or auto_swapped) else cur_cfg.get("chat_id", "")
    cleaned_cid, cid_err = _validate_and_clean_chat_ids(raw_cid, bot_id=res.get("bot_id"))
    if cid_err:
        save_telegram_config({
            "bot_username": res.get("username", ""),
            "public_url": res.get("clean_public_url", clean_url),
        })
        return jsonify({**res, "ok": False, "error": cid_err}), 400

    cfg = save_telegram_config({
        "bot_username": res.get("username", ""),
        "public_url": res.get("clean_public_url", clean_url),
        "chat_id": cleaned_cid,
        "connection_mode": connection_mode,
    })

    test_message_sent = False
    test_warning = ""
    chat_ids = _authorized_chat_ids(cfg)
    if chat_ids:
        mode_lbl = "Webhook HTTPS" if res.get("mode") == "webhook" else "Long Polling"
        send_res = tg_send_message(
            cfg["bot_token"],
            chat_ids[0],
            f"✅ <b>Bot Telegram collegato al Gestionale Horeca Suite!</b>\n"
            f"🤖 Bot: @{_esc(res.get('username') or '')}\n"
            f"📡 Modalità: <b>{_esc(mode_lbl)}</b>\n"
            f"🆔 Chat ID: <code>{_esc(chat_ids[0])}</code>\n\n"
            f"Scrivimi un comando o inviami un PDF per iniziare!",
            reply_markup=_main_menu_keyboard(),
        )
        if send_res.get("ok"):
            test_message_sent = True
        else:
            test_warning = _translate_telegram_error(send_res.get("description") or "Errore invio messaggio", res.get("username", ""))

    return jsonify({
        "ok": True,
        **res,
        "chat_id": cleaned_cid,
        "auto_swapped": auto_swapped,
        "bot_token_masked": _mask_token(cfg.get("bot_token") or ""),
        "test_message_sent": test_message_sent,
        "test_warning": test_warning,
    })


@telegram_bp.route("/api/telegram/detect_chat_id", methods=["POST"])
def api_telegram_detect_chat_id():
    if not session.get("logged_in"):
        return jsonify({"ok": False, "error": "Non autorizzato"}), 401

    data = request.get_json(silent=True) or {}
    if data.get("bot_token") and "..." not in str(data.get("bot_token")):
        tok_in = _sanitize_bot_token(data["bot_token"])
        if tok_in:
            save_telegram_config({"bot_token": tok_in})
    cfg = get_telegram_config()
    token = _sanitize_bot_token(cfg.get("bot_token") or "")
    if not token:
        return jsonify({"ok": False, "error": "Inserisci prima il Bot Token Telegram."}), 400

    me = tg_api_call(token, "getMe", {})
    if not me.get("ok"):
        return jsonify({"ok": False, "error": _translate_telegram_error(me.get("description") or "Errore getMe")}), 400
    me_res = me.get("result") or {}
    username = me_res.get("username") or cfg.get("bot_username") or ""
    bot_id = me_res.get("id")
    start_link = f"https://t.me/{username}?start=connect" if username else ""
    if username and username != cfg.get("bot_username"):
        save_telegram_config({"bot_username": username})

    # 1. Cerca nei log webhook/polling recenti se qualcuno ha già inviato /start o /id
    logs = get_recent_tg_logs(30)
    for lg in logs:
        raw_cid = str(lg.get("chat_id") or "").strip()
        if raw_cid and re.match(r"^-?\d{5,20}$", raw_cid) and str(raw_cid) != str(bot_id or ""):
            save_telegram_config({"chat_id": raw_cid})
            return jsonify({"ok": True, "chat_id": raw_cid, "source": "webhook_logs", "username": username, "start_link": start_link})

    # 2. Controlla se c'è un webhook attivo: getUpdates fallirebbe con 409 Conflict se non sospeso temporaneamente
    wh_info = tg_api_call(token, "getWebhookInfo", {})
    prev_hook_url = ((wh_info.get("result") or {}).get("url") or "").strip() if wh_info.get("ok") else ""
    temp_deleted = False
    if prev_hook_url:
        del_res = tg_api_call(token, "deleteWebhook", {"drop_pending_updates": False})
        temp_deleted = bool(del_res.get("ok"))

    try:
        upd = tg_api_call(
            token,
            "getUpdates",
            {"limit": 20, "allowed_updates": ["message", "edited_message", "callback_query"]},
        )
        if upd.get("ok") and upd.get("result"):
            for item in reversed(upd["result"]):
                m = item.get("message") or item.get("edited_message") or ((item.get("callback_query") or {}).get("message") or {})
                cid = (m.get("chat") or {}).get("id")
                if cid and str(cid) != str(bot_id or ""):
                    save_telegram_config({"chat_id": str(cid)})
                    return jsonify({"ok": True, "chat_id": str(cid), "source": "getUpdates", "username": username, "start_link": start_link})
    finally:
        if temp_deleted and prev_hook_url:
            restore_payload = {
                "url": prev_hook_url,
                "allowed_updates": ["message", "edited_message", "callback_query"],
            }
            if cfg.get("webhook_secret"):
                restore_payload["secret_token"] = cfg["webhook_secret"]
            tg_api_call(token, "setWebhook", restore_payload)

    at_bot = f"@{username}" if username else "il bot"
    return jsonify({
        "ok": False,
        "username": username,
        "start_link": start_link,
        "error": f"Nessun messaggio trovato ancora per {at_bot}. Apri il bot su Telegram, premi AVVIA (/start) o scrivi /id, poi riclicca 'Rileva Automaticamente'.",
    }), 404


@telegram_bp.route("/api/telegram/test", methods=["POST"])
def api_telegram_test():
    if not session.get("logged_in"):
        return jsonify({"ok": False, "error": "Non autorizzato"}), 401

    data = request.get_json(silent=True) or {}
    if data:
        cur_cfg = get_telegram_config()
        updates, _, val_err = _prepare_and_validate_payload(data, cur_cfg)
        if val_err:
            return jsonify({"ok": False, "error": val_err}), 400
        save_telegram_config(updates)

    cfg = get_telegram_config()
    token = _sanitize_bot_token(cfg.get("bot_token") or "")
    chat_ids = _authorized_chat_ids(cfg)
    if not token or not chat_ids:
        return jsonify({"ok": False, "error": "Configura Bot Token e Chat ID prima di inviare il test."}), 400

    bot_id_guess = token.split(":")[0] if ":" in token and token.split(":")[0].isdigit() else None
    _, cid_err = _validate_and_clean_chat_ids(cfg.get("chat_id"), bot_id=bot_id_guess)
    if cid_err:
        return jsonify({"ok": False, "error": cid_err}), 400

    res = tg_send_message(
        token,
        chat_ids[0],
        "✅ <b>Test riuscito!</b> Il tuo Gestionale Horeca Suite è collegato a Telegram.\nUsa il menu rapido qui sotto per provare subito ordini di domani e andamento fatturato.",
        reply_markup=_main_menu_keyboard(),
    )
    if res.get("ok"):
        return jsonify({"ok": True, "message": f"Messaggio di test inviato al Chat ID {chat_ids[0]}!"})
    uname = cfg.get("bot_username") or ""
    return jsonify({
        "ok": False,
        "start_link": f"https://t.me/{uname}?start=connect" if uname else "",
        "error": _translate_telegram_error(res.get("description", "Errore Telegram"), uname),
    }), 400


@telegram_bp.route("/api/telegram/send_daily_report", methods=["POST"])
def api_telegram_send_daily_report():
    if not session.get("logged_in"):
        return jsonify({"ok": False, "error": "Non autorizzato"}), 401
    data = request.get_json(silent=True) or {}
    if data:
        cur_cfg = get_telegram_config()
        updates, _, val_err = _prepare_and_validate_payload(data, cur_cfg)
        if val_err:
            return jsonify({"ok": False, "error": val_err}), 400
        save_telegram_config(updates)
    res = send_daily_telegram_digest(force=True)
    if not res.get("ok"):
        cfg = get_telegram_config()
        uname = cfg.get("bot_username") or ""
        res = dict(res)
        res["error"] = _translate_telegram_error(res.get("error") or "Errore invio report", uname)
        if uname:
            res["start_link"] = f"https://t.me/{uname}?start=connect"
    return jsonify(res), (200 if res.get("ok") else 400)


@telegram_bp.route("/api/telegram/preview_reports", methods=["GET"])
def api_telegram_preview_reports():
    if not session.get("logged_in"):
        return jsonify({"ok": False, "error": "Non autorizzato"}), 401
    return jsonify({
        "ok": True,
        "next_day_orders": build_next_day_orders_report(),
        "revenue_mtd": build_revenue_mtd_comparison_report(),
        "logs": get_recent_tg_logs(15),
    })


@telegram_bp.route("/api/telegram/cron_daily", methods=["GET", "POST"])
def api_telegram_cron_daily():
    cfg = get_telegram_config()
    sec = (cfg.get("webhook_secret") or "").strip()
    req_sec = (
        request.args.get("secret")
        or request.headers.get("X-Cron-Secret")
        or ((request.get_json(silent=True) or {}).get("secret") if request.is_json else "")
        or ""
    ).strip()
    if not session.get("logged_in") and (not sec or req_sec != sec):
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    force = str(request.args.get("force", "0")).lower() in ("1", "true", "yes")
    res = send_daily_telegram_digest(force=force)
    return jsonify(res), (200 if res.get("ok") else 400)


# ==============================================================================
# INIZIALIZZAZIONE MODULO
# ==============================================================================
def init_telegram_bot(
    app,
    get_db_fn,
    sa_db=None,
    volantino_model=None,
    parse_promo_scadenze_fn=None,
    parse_scadenze_fn=None,
    parse_offers_fn=None,
    extract_products_pdf_fn=None,
    build_scadenze_beta_pages_fn=None,
    base_dir=None,
):
    global _APP, _GET_DB, _SA_DB, _VOLANTINO_MODEL
    global _PARSE_PROMO_SCADENZE, _PARSE_SCADENZE, _PARSE_OFFERS, _EXTRACT_PRODUCTS_PDF, _BUILD_SCADENZE_BETA_PAGES, _BASE_DIR

    _APP = app
    _GET_DB = get_db_fn
    _SA_DB = sa_db
    _VOLANTINO_MODEL = volantino_model
    _PARSE_PROMO_SCADENZE = parse_promo_scadenze_fn
    _PARSE_SCADENZE = parse_scadenze_fn
    _PARSE_OFFERS = parse_offers_fn
    _EXTRACT_PRODUCTS_PDF = extract_products_pdf_fn
    _BUILD_SCADENZE_BETA_PAGES = build_scadenze_beta_pages_fn
    _BASE_DIR = base_dir

    if "telegram_bp" not in app.blueprints:
        app.register_blueprint(telegram_bp)

    _ensure_telegram_tables()
    _start_scheduler_once()
    try:
        saved = get_telegram_config()
        if saved.get("bot_token"):
            m = (saved.get("connection_mode") or "auto").lower()
            _, is_loc = _normalize_public_url(saved.get("public_url") or "")
            if m == "polling" or (m == "auto" and is_loc):
                _start_polling_thread()
    except Exception as _pe:
        print(f"[Telegram] Warning starting polling: {_pe}")
