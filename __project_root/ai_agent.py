import os
import re
import sys
import csv
import io
import json
import uuid
import calendar
import zipfile
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, date
from flask import Blueprint, request, jsonify, session, url_for
import requests

_CUR_DIR = os.path.dirname(os.path.abspath(__file__))
if _CUR_DIR not in sys.path:
    sys.path.insert(0, _CUR_DIR)
from volantini_3_ai import CANONICAL_CATEGORIES, classify_canonical_category, sync_canonical_categories

ai_agent_bp = Blueprint('ai_agent', __name__)

# Riferimenti iniettati da app.py
_GET_DB = None
_SA_DB = None
_VOLANTINO_MODEL = None
_EXTRACT_PDF_FN = None
_GET_PRESET_FN = None
_GET_VOL_CFG_FN = None
_BASE_DIR = None


def init_ai_agent(app, get_db_fn, sa_db, volantino_model, extract_pdf_fn=None, get_preset_fn=None, get_vol_cfg_fn=None, base_dir=None):
    global _GET_DB, _SA_DB, _VOLANTINO_MODEL, _EXTRACT_PDF_FN, _GET_PRESET_FN, _GET_VOL_CFG_FN, _BASE_DIR
    _GET_DB = get_db_fn
    _SA_DB = sa_db
    _VOLANTINO_MODEL = volantino_model
    _EXTRACT_PDF_FN = extract_pdf_fn
    _GET_PRESET_FN = get_preset_fn
    _GET_VOL_CFG_FN = get_vol_cfg_fn
    _BASE_DIR = base_dir or os.path.abspath(os.path.dirname(__file__))
    app.register_blueprint(ai_agent_bp)


# ==============================================================================
# GESTIONE IMPOSTAZIONI & API KEY OPENAI
# ==============================================================================
def _ensure_settings_table():
    with _GET_DB() as conn:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ai_agent_settings (
                chiave TEXT PRIMARY KEY,
                valore TEXT
            )
        """)
        conn.commit()


def get_openai_config():
    api_key = (os.environ.get("OPENAI_API_KEY") or "").strip()
    model = (os.environ.get("OPENAI_MODEL") or "gpt-4o").strip()
    try:
        _ensure_settings_table()
        with _GET_DB() as conn:
            cur = conn.cursor()
            cur.execute("SELECT chiave, valore FROM ai_agent_settings WHERE chiave IN ('openai_api_key', 'openai_model')")
            for row in cur.fetchall():
                k = row['chiave']
                v = (row['valore'] or '').strip()
                if k == 'openai_api_key' and v:
                    api_key = v
                elif k == 'openai_model' and v:
                    model = v
    except Exception as e:
        print(f"[AI Agent] Warning reading settings: {e}")
    return api_key, model


def save_openai_config(api_key: str, model: str = "gpt-4o"):
    _ensure_settings_table()
    api_key = (api_key or "").strip()
    model = (model or "gpt-4o").strip()
    with _GET_DB() as conn:
        cur = conn.cursor()
        for k, v in [('openai_api_key', api_key), ('openai_model', model)]:
            cur.execute("SELECT chiave FROM ai_agent_settings WHERE chiave = %s", (k,))
            if cur.fetchone():
                cur.execute("UPDATE ai_agent_settings SET valore = %s WHERE chiave = %s", (v, k))
            else:
                cur.execute("INSERT INTO ai_agent_settings (chiave, valore) VALUES (%s, %s)", (k, v))
        conn.commit()

    if api_key:
        os.environ["OPENAI_API_KEY"] = api_key
    os.environ["OPENAI_MODEL"] = model

    if _BASE_DIR:
        env_path = os.path.join(_BASE_DIR, ".env")
        try:
            lines = []
            if os.path.exists(env_path):
                with open(env_path, "r", encoding="utf-8") as f:
                    lines = f.readlines()
            found_key = False
            found_model = False
            new_lines = []
            for line in lines:
                if line.strip().startswith("OPENAI_API_KEY="):
                    if api_key:
                        new_lines.append(f"OPENAI_API_KEY={api_key}\n")
                    found_key = True
                elif line.strip().startswith("OPENAI_MODEL="):
                    new_lines.append(f"OPENAI_MODEL={model}\n")
                    found_model = True
                else:
                    new_lines.append(line)
            if not found_key and api_key:
                if new_lines and not new_lines[-1].endswith("\n"):
                    new_lines[-1] += "\n"
                new_lines.append(f"OPENAI_API_KEY={api_key}\n")
            if not found_model:
                if new_lines and not new_lines[-1].endswith("\n"):
                    new_lines[-1] += "\n"
                new_lines.append(f"OPENAI_MODEL={model}\n")
            with open(env_path, "w", encoding="utf-8") as f:
                f.writelines(new_lines)
        except Exception as e:
            print(f"[AI Agent] Non è stato possibile aggiornare .env: {e}")


# ==============================================================================
# AUTO-CATEGORIZZAZIONE SEMANTICA HORECA
# ==============================================================================
HORECA_CATEGORY_KEYWORDS = {
    "PESCE E ITTICO": [
        "salmone", "tonno", "merluzzo", "baccala", "baccalà", "spigola", "branzino",
        "orata", "gamberi", "gambero", "mazzancolle", "scampi", "calamari", "totani",
        "polpo", "seppia", "seppie", "cozze", "vongole", "pesce", "spada", "alici",
        "acciughe", "sarde", "sgombro", "halibut", "platessa", "frutti di mare", "surimi", "ittico"
    ],
    "CARNE": [
        "manzo", "bovino", "scottona", "angus", "vitello", "suino", "maiale", "pollo",
        "tacchino", "anatra", "agnello", "hamburger", "burger", "salsiccia", "costata",
        "fiorentina", "entrecote", "tagliata", "fesa", "lonza", "bresaola",
        "polpette", "cotoletta", "wurstel", "rosticceria", "spiedini", "carne"
    ],
    "SALUMI E LATTICINI": [
        "prosciutto", "crudo", "cotto", "salame", "speck", "mortadella", "pancetta",
        "guanciale", "coppa", "culatello", "nduja", "porchetta", "mozzarella", "fiordilatte",
        "bufala", "burrata", "stracciatella", "parmigiano", "grana", "pecorino", "gorgonzola",
        "scamorza", "provola", "ricotta", "mascarpone", "formaggio", "burro", "panna",
        "yogurt", "latte", "taleggio", "brie", "cheddar", "edamer", "emmental"
    ],
    "ORTOFRUTTA E VERDURE": [
        "patate", "patatine", "pomodori", "pomodoro", "insalata", "zucchine", "melanzane",
        "peperoni", "funghi", "porcini", "champignon", "carciofi", "asparagi", "spinaci",
        "piselli", "fagiolini", "cipolla", "cipolle", "aglio", "basilico", "olive",
        "friarielli", "broccoli", "cavolfiore", "carote", "verdure", "frutta", "limoni"
    ],
    "DISPENSA E ALIMENTARI": [
        "pasta", "spaghetti", "penne", "rigatoni", "fusilli", "tagliatelle", "gnocchi",
        "riso", "carnaroli", "farina", "olio", "extravergine", "semi", "frittura",
        "aceto", "balsamico", "sale", "pepe", "spezie", "salsa", "maionese", "ketchup",
        "senape", "pesto", "polpa", "pelati", "passata", "tonno in", "legumi", "fagioli",
        "ceci", "lenticchie", "pane", "pangrattato", "grissini", "focaccia", "pinsa", "base pizza"
    ],
    "DOLCI E DESSERT": [
        "tiramisu", "tiramisù", "torta", "cheesecake", "profiteroles", "tartufo", "gelato",
        "sorbetto", "croissant", "cornetto", "brioche", "biscotti", "cioccolato", "nutella",
        "crema", "pasticceria", "dessert", "dolce", "muffin", "pancake", "waffle", "zucchero"
    ],
    "BEVANDE E VINI": [
        "acqua", "coca", "cola", "fanta", "sprite", "chinotto", "aranciata", "the", "tè",
        "succo", "birra", "vino", "prosecco", "spumante", "champagne", "rosso", "bianco",
        "rosato", "amaro", "liquore", "gin", "vodka", "rum", "whisky", "caffe", "caffè", "red bull"
    ],
    "NO FOOD E DETERGENZA": [
        "carta", "tovaglioli", "tovaglia", "rotolo", "alluminio", "pellicola", "guanti",
        "detergente", "sgrassatore", "sapone", "igienizzante", "sacchi", "contenitori",
        "vaschette", "bicchieri", "piatti", "posate", "cannucce", "asporto", "scatole pizza"
    ]
}


def guess_category_for_product(product_name: str, existing_categories: list = None) -> str:
    """Assegna sempre una delle 6 categorie ufficiali (ALIMENTARI, CARNE FRESCA, CARNE GELO, ITTICO FRESCO, ITTICO GELO, NO FOOD)."""
    return classify_canonical_category("", product_name or "")


def _resolve_canonical_cat_id(cat_map: dict, raw_cat: str = "", product_name: str = ""):
    canon = classify_canonical_category(raw_cat, product_name)
    return cat_map.get(canon) or cat_map.get("ALIMENTARI")


# ==============================================================================
# PARSER FILE MULTI-FORMATO (PDF, CSV, XLSX, TESTO)
# ==============================================================================
def parse_price_value(raw) -> float:
    if raw is None:
        return 0.0
    if isinstance(raw, (int, float)):
        return round(float(raw), 2)
    s = str(raw).replace("€", "").replace("EUR", "").strip()
    m = re.search(r'(\d+[\.,]\d{1,2}|\d+)', s)
    if not m:
        return 0.0
    val_str = m.group(1).replace(",", ".")
    try:
        return round(float(val_str), 2)
    except Exception:
        return 0.0


def parse_xlsx_rows(file_bytes: bytes) -> list:
    rows = []
    try:
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as z:
            shared_strings = []
            if "xl/sharedStrings.xml" in z.namelist():
                ss_xml = ET.fromstring(z.read("xl/sharedStrings.xml"))
                for si in ss_xml.iter():
                    if si.tag.endswith("}si") or si.tag == "si":
                        texts = [t.text or "" for t in si.iter() if t.tag.endswith("}t") or t.tag == "t"]
                        shared_strings.append("".join(texts))

            sheet_files = [n for n in z.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")]
            for sf in sorted(sheet_files):
                sh_xml = ET.fromstring(z.read(sf))
                for row_el in sh_xml.iter():
                    if row_el.tag.endswith("}row") or row_el.tag == "row":
                        row_vals = []
                        for c_el in row_el:
                            if not (c_el.tag.endswith("}c") or c_el.tag == "c"):
                                continue
                            c_type = c_el.attrib.get("t", "")
                            v_text = ""
                            for child in c_el:
                                if child.tag.endswith("}v") or child.tag == "v":
                                    v_text = child.text or ""
                                elif child.tag.endswith("}is") or child.tag == "is":
                                    v_text = "".join(t.text or "" for t in child.iter() if t.tag.endswith("}t") or t.tag == "t")
                            if c_type == "s" and v_text.isdigit():
                                idx = int(v_text)
                                if 0 <= idx < len(shared_strings):
                                    v_text = shared_strings[idx]
                            row_vals.append(v_text.strip())
                        if any(row_vals):
                            rows.append(row_vals)
    except Exception as e:
        print(f"[AI Agent] Errore parsing XLSX: {e}")
    return rows


def extract_products_from_rows(rows: list, existing_categories: list) -> list:
    if not rows:
        return []
    products = []
    header_map = {}

    for idx, row in enumerate(rows):
        cells = [str(c or "").strip() for c in row]
        if not any(cells):
            continue

        low_cells = [c.lower() for c in cells]
        if idx == 0 and any(k in " ".join(low_cells) for k in ["codice", "code", "art", "nome", "descrizione", "prodotto", "prezzo"]):
            for c_i, col_name in enumerate(low_cells):
                if any(k in col_name for k in ["cod", "art", "sku", "id"]):
                    header_map["codice"] = c_i
                elif any(k in col_name for k in ["nom", "desc", "prod", "titolo"]):
                    header_map["nome"] = c_i
                elif any(k in col_name for k in ["prez", "listino", "eur", "costo", "offerta"]):
                    header_map["prezzo"] = c_i
                elif any(k in col_name for k in ["cat", "reparto", "famiglia"]):
                    header_map["categoria"] = c_i
                elif any(k in col_name for k in ["um", "u.m", "unita", "unità"]):
                    header_map["um"] = c_i
            continue

        if header_map and ("nome" in header_map or "codice" in header_map):
            cod = cells[header_map["codice"]] if "codice" in header_map and header_map["codice"] < len(cells) else ""
            nom = cells[header_map["nome"]] if "nome" in header_map and header_map["nome"] < len(cells) else ""
            prz = parse_price_value(cells[header_map["prezzo"]]) if "prezzo" in header_map and header_map["prezzo"] < len(cells) else 0.0
            cat = cells[header_map["categoria"]] if "categoria" in header_map and header_map["categoria"] < len(cells) else ""
            um = cells[header_map["um"]] if "um" in header_map and header_map["um"] < len(cells) else "PZ"
            if nom or cod:
                if not cod:
                    cod = f"AI{idx:04d}"
                if not cat:
                    cat = guess_category_for_product(nom, existing_categories)
                products.append({
                    "codice": cod.strip(),
                    "nome": nom.strip() or f"Prodotto {cod}",
                    "prezzo": prz,
                    "um": (um or "PZ").upper(),
                    "categoria": cat
                })
        else:
            line_joined = " ".join(c for c in cells if c)
            parsed = extract_products_from_free_text(line_joined, existing_categories)
            if parsed:
                products.extend(parsed)
            elif len(cells) >= 2:
                cod = cells[0] if re.match(r'^[A-Za-z0-9\-_]{2,14}$', cells[0]) else f"AI{idx:04d}"
                nom = cells[1] if cod == cells[0] else cells[0]
                prz = parse_price_value(cells[2]) if len(cells) > 2 else parse_price_value(cells[-1])
                cat = guess_category_for_product(nom, existing_categories)
                if nom:
                    products.append({
                        "codice": cod,
                        "nome": nom,
                        "prezzo": prz,
                        "um": "PZ",
                        "categoria": cat
                    })
    return products


def extract_products_from_free_text(text: str, existing_categories: list) -> list:
    if not text:
        return []
    products = []
    lines = [l.strip() for l in re.split(r'[\n;]+', text) if l.strip()]

    um_list = ['KG', 'PZ', 'CT', 'BT', 'LT', 'CF', 'VAS', 'CONF', 'GR', 'SC', 'CART', 'L', 'ML', 'CL']
    um_regex = r'\b(' + '|'.join(um_list) + r')\b'

    for idx, raw_line in enumerate(lines):
        line = re.sub(r'^(?:[\-\*\•]+|\d{1,2}[\.\)])\s*', '', raw_line).strip()
        if not line or len(line) < 3:
            continue

        low = line.lower()
        for prefix in ["aggiungi questi prodotti:", "aggiungi prodotti:", "inserisci:", "carica:", "aggiungi ", "inserisci "]:
            if low.startswith(prefix):
                line = line[len(prefix):].strip()
                low = line.lower()

        code = ""
        m_explicit_code = re.search(r'\b(?:cod\.?|codice)\s*[:#]?\s*([A-Za-z0-9\-_]{2,14})\b', line, re.IGNORECASE)
        if m_explicit_code:
            code = m_explicit_code.group(1)
            line = (line[:m_explicit_code.start()] + " " + line[m_explicit_code.end():]).strip()
        else:
            m_lead_code = re.match(r'^([A-Za-z0-9]{3,14})\s+(.+)', line)
            if m_lead_code and any(ch.isdigit() for ch in m_lead_code.group(1)):
                code = m_lead_code.group(1)
                line = m_lead_code.group(2).strip()

        price = 0.0
        m_price = re.search(r'(?:€\s*(\d+[\.,]\d{1,2}|\d+))|(?:(\d+[\.,]\d{1,2}|\d+)\s*€)|(?:\ba\s+(\d+[\.,]\d{1,2})\b)|(?:\s(\d+[\.,]\d{2})(?:\s|$))', line, re.IGNORECASE)
        if m_price:
            p_str = next(g for g in m_price.groups() if g is not None)
            price = parse_price_value(p_str)
            line = (line[:m_price.start()] + " " + line[m_price.end():]).strip()

        cat = ""
        m_cat = re.search(r'\b(?:nella\s+categoria|in\s+categoria|categoria|cat\.?)\s+([A-Za-zÀ-ÿ\s]{2,25})$', line, re.IGNORECASE)
        if m_cat:
            cat = m_cat.group(1).strip().upper()
            line = line[:m_cat.start()].strip()
        else:
            for existing_c in existing_categories:
                m_in_c = re.search(r'\bin\s+' + re.escape(existing_c) + r'\b', line, re.IGNORECASE)
                if m_in_c:
                    cat = existing_c
                    line = (line[:m_in_c.start()] + " " + line[m_in_c.end():]).strip()
                    break

        um = "PZ"
        m_um = re.search(um_regex, line, re.IGNORECASE)
        if m_um:
            um = m_um.group(1).upper()

        name = re.sub(r'\s+', ' ', line).strip(" -,:;/")
        if not name or len(name) < 2:
            continue

        if not code and price == 0.0 and len(lines) == 1 and any(w in name.lower() for w in [
            "vorrei", "puoi", "come", "aiutami", "crea", "categorizza", "quanto", "quali", "chi",
            "fatturato", "visita", "visite", "ordine", "ordini", "cliente", "clienti", "sposta", "modifica"
        ]):
            continue

        if not code:
            initials = "".join(w[0].upper() for w in re.findall(r'[A-Za-z]+', name)[:3]) or "PRD"
            code = f"{initials}{abs(hash(name)) % 9000 + 1000}"

        if not cat:
            cat = guess_category_for_product(name, existing_categories)

        products.append({
            "codice": code,
            "nome": name,
            "prezzo": price,
            "um": um,
            "categoria": cat
        })

    return products


def parse_uploaded_file(file_storage, existing_categories: list) -> tuple[list, str]:
    filename = (file_storage.filename or "").lower()
    raw_bytes = file_storage.read()
    file_storage.seek(0)

    if filename.endswith(".pdf"):
        fd, temp_path = tempfile.mkstemp(suffix=".pdf")
        raw_text_pages = []
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(raw_bytes)
            products = []
            if _EXTRACT_PDF_FN:
                extracted = _EXTRACT_PDF_FN(temp_path) or []
                for p in extracted:
                    cat = p.get("categoria") or ""
                    if not cat or cat.upper() == "OFFERTE":
                        cat = guess_category_for_product(p.get("nome", ""), existing_categories)
                    products.append({
                        "codice": str(p.get("codice", "")).strip(),
                        "nome": str(p.get("nome", "")).strip(),
                        "prezzo": parse_price_value(p.get("prezzo", 0)),
                        "um": str(p.get("um", "PZ")).upper(),
                        "categoria": cat
                    })
            try:
                import pdfplumber
                with pdfplumber.open(temp_path) as pdf:
                    for page in pdf.pages[:10]:
                        t = page.extract_text()
                        if t:
                            raw_text_pages.append(t)
            except Exception:
                pass
            raw_text = "\n".join(raw_text_pages)
            if not products and raw_text:
                products = extract_products_from_free_text(raw_text, existing_categories)
            return products, raw_text
        finally:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception:
                    pass

    elif filename.endswith(".xlsx"):
        rows = parse_xlsx_rows(raw_bytes)
        products = extract_products_from_rows(rows, existing_categories)
        raw_text = "\n".join(["\t".join(r) for r in rows[:100]])
        return products, raw_text

    elif filename.endswith(".csv") or filename.endswith(".tsv"):
        text = raw_bytes.decode("utf-8", errors="replace")
        delimiter = ";" if text.count(";") > text.count(",") else ("\t" if "\t" in text else ",")
        reader = csv.reader(io.StringIO(text), delimiter=delimiter)
        rows = list(reader)
        products = extract_products_from_rows(rows, existing_categories)
        return products, text[:8000]

    else:
        text = raw_bytes.decode("utf-8", errors="replace")
        products = extract_products_from_free_text(text, existing_categories)
        return products, text[:8000]


# ==============================================================================
# SNAPSHOT COMPLETO DEL SITO & DATABASE (CONOSCENZA UNIVERSALE)
# ==============================================================================
GIORNI_SETTIMANA = {
    1: "Lunedì", 2: "Martedì", 3: "Mercoledì",
    4: "Giovedì", 5: "Venerdì", 6: "Sabato", 0: "Domenica"
}
GIORNI_DA_NOME = {
    "lunedi": 1, "lunedì": 1, "lun": 1,
    "martedi": 2, "martedì": 2, "mar": 2,
    "mercoledi": 3, "mercoledì": 3, "mer": 3,
    "giovedi": 4, "giovedì": 4, "gio": 4,
    "venerdi": 5, "venerdì": 5, "ven": 5,
    "sabato": 6, "sab": 6,
    "domenica": 0, "dom": 0
}


def _to_date_only(val):
    """Converte datetime/date/stringa ISO o DD/MM/YYYY in date, oppure None."""
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    s = str(val).strip()
    if not s or s.lower() in ("none", "null"):
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except Exception:
            pass
    return None


def compute_client_dynamic_statuses(cur, oggi: date = None) -> dict:
    """
    Calcola in tempo reale lo stato di tutti i clienti (PostgreSQL + SQLite):
    - 'attivo': ha acquistato nel mese solare corrente (fatturato o fatturato_settimanale > 0)
    - 'bloccato': non ha ancora acquistato nel mese corrente, ma l'ultimo acquisto risale a < 60 giorni
    - 'inattivo': non acquista da >= 60 giorni, non ha mai acquistato, oppure stato='inattivo' in DB
    Restituisce {cliente_id: {'stato': ..., 'ultimo_acquisto': date|None, 'giorni_senza_acquisto': int|None}}.
    """
    oggi = _to_date_only(oggi) or date.today()
    anno_corr = oggi.year
    mese_corr = oggi.month

    cur.execute("SELECT id, COALESCE(stato, '') AS stato_db FROM clienti")
    cli_rows = [dict(r) for r in (cur.fetchall() or [])]

    bought_this_month = set()
    last_purchase = {}
    fs_months_by_cid = {}

    def _upd_last(cid_val, dt_val):
        if dt_val is None:
            return
        if dt_val > oggi:
            dt_val = oggi
        prev = last_purchase.get(cid_val)
        if prev is None or dt_val > prev:
            last_purchase[cid_val] = dt_val

    # 1. Acquisti granulari in tempo reale (fatturato_settimanale)
    try:
        cur.execute("""
            SELECT cliente_id, mese, anno, totale, data_inizio, data_fine, data_inserimento
            FROM fatturato_settimanale
            WHERE COALESCE(totale, 0) > 0
        """)
        for r in (cur.fetchall() or []):
            cid = int(r["cliente_id"])
            d_in = _to_date_only(r.get("data_inizio"))
            d_fi = _to_date_only(r.get("data_fine"))
            d_ins = _to_date_only(r.get("data_inserimento"))
            r_anno = int(r["anno"]) if r.get("anno") else (d_in.year if d_in else (d_fi.year if d_fi else 0))
            r_mese = int(r["mese"]) if r.get("mese") else (d_in.month if d_in else (d_fi.month if d_fi else 0))

            if r_anno and r_mese:
                fs_months_by_cid.setdefault(cid, set()).add((r_anno, r_mese))
            if d_in:
                fs_months_by_cid.setdefault(cid, set()).add((d_in.year, d_in.month))
            if d_fi:
                fs_months_by_cid.setdefault(cid, set()).add((d_fi.year, d_fi.month))

            is_cur_month = (
                (r_anno == anno_corr and r_mese == mese_corr)
                or (d_in is not None and d_in.year == anno_corr and d_in.month == mese_corr and d_in <= oggi)
                or (
                    d_fi is not None
                    and d_fi.year == anno_corr
                    and d_fi.month == mese_corr
                    and (
                        (d_ins is not None and d_ins.year == anno_corr and d_ins.month == mese_corr and d_ins <= oggi)
                        or (d_ins is None and d_in is not None and d_in <= oggi <= d_fi)
                    )
                )
            )
            if is_cur_month:
                bought_this_month.add(cid)

            eff_dt = None
            if d_in and d_fi:
                if d_in <= oggi <= d_fi:
                    if d_ins is not None and d_in <= d_ins <= oggi:
                        eff_dt = d_ins
                    elif is_cur_month:
                        eff_dt = oggi
                    else:
                        eff_dt = min(d_in, oggi)
                else:
                    eff_dt = min(d_fi, oggi)
            else:
                raw_dt = d_in or d_fi or d_ins
                if raw_dt is not None:
                    eff_dt = min(raw_dt, oggi)
                elif r_anno and r_mese and 1 <= r_mese <= 12:
                    eff_dt = min(date(r_anno, r_mese, calendar.monthrange(r_anno, r_mese)[1]), oggi)
            _upd_last(cid, eff_dt)
    except Exception:
        try:
            cur.connection.rollback()
        except Exception:
            pass

    # 2. Fatturato mensile aggregato (fatturato) — le date esatte di fatturato_settimanale prevalgono sullo stesso mese
    try:
        cur.execute("""
            SELECT cliente_id, mese, anno, SUM(COALESCE(totale, 0)) AS tot
            FROM fatturato
            WHERE COALESCE(totale, 0) > 0
            GROUP BY cliente_id, mese, anno
        """)
        for r in (cur.fetchall() or []):
            cid = int(r["cliente_id"])
            m = int(r.get("mese") or 0)
            a = int(r.get("anno") or 0)
            if not (a > 0 and 1 <= m <= 12):
                continue
            if a == anno_corr and m == mese_corr:
                bought_this_month.add(cid)
                if (a, m) not in fs_months_by_cid.get(cid, set()):
                    _upd_last(cid, oggi)
            else:
                if (a, m) not in fs_months_by_cid.get(cid, set()):
                    month_end = min(date(a, m, calendar.monthrange(a, m)[1]), oggi)
                    _upd_last(cid, month_end)
    except Exception:
        try:
            cur.connection.rollback()
        except Exception:
            pass

    out = {}
    for row in cli_rows:
        cid = int(row["id"])
        st_db = str(row.get("stato_db") or "").strip().lower()
        last_dt = last_purchase.get(cid)
        giorni = (oggi - last_dt).days if last_dt is not None else None
        if st_db == "inattivo":
            stato = "inattivo"
        elif cid in bought_this_month:
            stato = "attivo"
        elif last_dt is not None and giorni is not None and giorni < 60:
            stato = "bloccato"
        else:
            stato = "inattivo"
        out[cid] = {
            "stato": stato,
            "ultimo_acquisto": last_dt,
            "giorni_senza_acquisto": giorni,
        }
    return out


def get_db_snapshot():
    """Carica l'intero stato del gestionale: categorie, clienti, prodotti, visite, ordini, fatturato, comparatore."""
    oggi = date.today()
    lunedi_corr = oggi - timedelta(days=oggi.weekday())
    domenica_corr = lunedi_corr + timedelta(days=6)
    settimana_corr = lunedi_corr.isocalendar()[1]
    anno_corr = oggi.year

    with _GET_DB() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, nome FROM categorie ORDER BY nome")
        categorie = [dict(r) for r in cur.fetchall()]

        cur.execute("SELECT * FROM clienti ORDER BY nome")
        clienti = [dict(r) for r in cur.fetchall()]

        status_details = compute_client_dynamic_statuses(cur, oggi=oggi)
        for c in clienti:
            st_info = status_details.get(int(c["id"]), {})
            c["stato_dinamico"] = st_info.get("stato") or "inattivo"
            last_dt = st_info.get("ultimo_acquisto")
            c["ultimo_acquisto"] = last_dt.isoformat() if last_dt else ""
            c["giorni_senza_acquisto"] = st_info.get("giorni_senza_acquisto")

        cur.execute("""
            SELECT p.id, p.codice, p.nome, p.prezzo, p.immagine, p.categoria_id, c.nome AS categoria_nome
            FROM prodotti p
            LEFT JOIN categorie c ON p.categoria_id = c.id
            WHERE COALESCE(p.eliminato, FALSE) = FALSE
            ORDER BY p.nome
        """)
        prodotti = [dict(r) for r in cur.fetchall()]

        # Visite recenti / future
        visite = []
        try:
            cur.execute("""
                SELECT v.id, v.cliente_id, c.nome AS cliente_nome, c.zona,
                       v.data_visita, v.ora_visita, v.completata, v.note
                FROM visite v
                JOIN clienti c ON c.id = v.cliente_id
                ORDER BY v.data_visita DESC, v.ora_visita ASC
                LIMIT 60
            """)
            for r in cur.fetchall():
                d = dict(r)
                d["data_visita"] = str(d.get("data_visita") or "")
                d["ora_visita"] = str(d.get("ora_visita") or "")[:5]
                visite.append(d)
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass

        # Ordini / Fatturato settimanale corrente
        ordini_settimana = []
        try:
            cur.execute("""
                SELECT fs.id, fs.cliente_id, c.nome AS cliente_nome, fs.totale, fs.note, fs.settimana, fs.anno
                FROM fatturato_settimanale fs
                JOIN clienti c ON c.id = fs.cliente_id
                WHERE (fs.settimana = %s AND fs.anno = %s)
                   OR (fs.data_inizio = %s AND fs.data_fine = %s)
            """, (settimana_corr, anno_corr, str(lunedi_corr), str(domenica_corr)))
            for r in cur.fetchall():
                ordini_settimana.append(dict(r))
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass

        # Fatturato mensile anno corrente
        fatturato_mensile = []
        try:
            cur.execute("""
                SELECT f.cliente_id, c.nome AS cliente_nome, f.mese, f.anno, f.totale
                FROM fatturato f
                JOIN clienti c ON c.id = f.cliente_id
                WHERE f.anno >= %s
                ORDER BY f.anno DESC, f.mese DESC
                LIMIT 150
            """, (anno_corr - 1,))
            for r in cur.fetchall():
                fatturato_mensile.append(dict(r))
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass

        # Comparazioni salvate
        comparazioni = []
        try:
            cur.execute("""
                SELECT id, cliente_id, cliente_nome, titolo, totale_volume_kg,
                       totale_attuale_mese, totale_nuovo_mese, risparmio_mese, risparmio_anno, percentuale_risparmio
                FROM comparazioni_listini
                ORDER BY aggiornato_il DESC
                LIMIT 30
            """)
            for r in cur.fetchall():
                comparazioni.append(dict(r))
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass

        # Conteggi rapidi scadenze & volantini per l'agente AI
        scadenze_count = 0
        try:
            cur.execute("SELECT COUNT(*) AS n FROM promo_scadenze_prodotti")
            row_sc = cur.fetchone()
            scadenze_count = int((row_sc["n"] if isinstance(row_sc, dict) else row_sc[0]) or 0) if row_sc else 0
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass

        volantini_count = 0
        for v_tbl in ("volantino_beta", "volantini_beta", "volantini_3_ai"):
            try:
                cur.execute(f"SELECT COUNT(*) AS n FROM {v_tbl}")
                rv = cur.fetchone()
                volantini_count += int((rv["n"] if isinstance(rv, dict) else rv[0]) or 0) if rv else 0
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass

    senza_cat = [p for p in prodotti if not p.get("categoria_id")]
    zone_list = sorted({str(c.get("zona") or "").strip() for c in clienti if str(c.get("zona") or "").strip()})
    return {
        "oggi": str(oggi),
        "settimana_corrente": settimana_corr,
        "anno_corrente": anno_corr,
        "lunedi_corrente": str(lunedi_corr),
        "domenica_corrente": str(domenica_corr),
        "categorie": categorie,
        "categorie_nomi": [c["nome"] for c in categorie],
        "zone": zone_list,
        "clienti": clienti,
        "prodotti": prodotti,
        "prodotti_senza_categoria": senza_cat,
        "visite": visite,
        "ordini_settimana": ordini_settimana,
        "fatturato_mensile": fatturato_mensile,
        "comparazioni": comparazioni,
        "scadenze_count": scadenze_count,
        "volantini_count": volantini_count,
    }


def enrich_products_with_db_status(items: list, snapshot: dict, cliente_id: int = None) -> list:
    by_code = {str(p["codice"]).strip().upper(): p for p in snapshot["prodotti"] if p.get("codice")}
    by_name = {str(p["nome"]).strip().upper(): p for p in snapshot["prodotti"] if p.get("nome")}
    cat_names = snapshot["categorie_nomi"]

    enriched = []
    for idx, item in enumerate(items):
        cod = str(item.get("codice") or "").strip()
        nom = str(item.get("nome") or "").strip()
        prz = parse_price_value(item.get("prezzo", 0))
        prz_off = parse_price_value(item.get("prezzo_offerta", 0)) if item.get("prezzo_offerta") else None
        um = str(item.get("um") or "PZ").strip().upper()
        cat = str(item.get("categoria") or "").strip()

        existing = None
        if cod and cod.upper() in by_code:
            existing = by_code[cod.upper()]
        elif nom and nom.upper() in by_name:
            existing = by_name[nom.upper()]

        if existing:
            if not cod:
                cod = existing.get("codice") or f"PRD{existing['id']}"
            if not nom:
                nom = existing.get("nome") or ""
            if prz == 0.0 and existing.get("prezzo"):
                prz = parse_price_value(existing.get("prezzo"))
            if not cat and existing.get("categoria_nome"):
                cat = existing.get("categoria_nome")

        if not cod:
            initials = "".join(w[0].upper() for w in re.findall(r'[A-Za-z]+', nom)[:3]) or "PRD"
            cod = f"{initials}{abs(hash(nom + str(idx))) % 9000 + 1000}"

        if not cat:
            cat = guess_category_for_product(nom, cat_names)

        img_url = item.get("immagine") or ""
        if not img_url and existing and existing.get("immagine"):
            img_val = existing["immagine"]
            if img_val.startswith("http") or img_val.startswith("/"):
                img_url = img_val
            else:
                img_url = f"/static/uploads/volantino_prodotti/{img_val}"

        enriched.append({
            "id": existing["id"] if existing else None,
            "codice": cod,
            "nome": nom,
            "prezzo": prz,
            "prezzo_offerta": prz_off,
            "um": um,
            "categoria": cat,
            "immagine": img_url,
            "stato": "esistente" if existing else "nuovo",
            "potenziale": bool(item.get("potenziale", False))
        })
    return enriched


_CLIENT_NOISE_WORDS = {
    "ristorante", "pizzeria", "trattoria", "osteria", "bar", "hotel", "albergo",
    "bistro", "bistrot", "locanda", "mensa", "srl", "srls", "snc", "sas", "spa",
    "cliente", "clienti", "scheda", "dimmi", "tutto", "quanto", "quale", "quali",
    "fatturato", "telefono", "email", "mail", "numero", "ordini", "ordine", "visita",
    "visite", "consegna", "consegne", "listino", "prodotti", "prodotto", "zona",
    "della", "dello", "delle", "degli", "alla", "allo", "alle", "agli", "sul", "sulla",
    "come", "cosa", "lavora", "compra", "paga", "meno", "oggi", "domani", "mese",
}


def _match_client_in_text_only(text: str, clienti_list: list):
    if not text or not clienti_list:
        return None
    q = str(text).strip().lower()
    for c in clienti_list:
        if (c.get("nome") or "").strip().lower() == q:
            return c
    # Preferisci match esatti di sottostringa più lunghi
    best_sub = None
    best_sub_len = 0
    for c in clienti_list:
        cname = (c.get("nome") or "").strip().lower()
        if len(cname) >= 3 and cname in q:
            if len(cname) > best_sub_len:
                best_sub = c
                best_sub_len = len(cname)
    if best_sub:
        return best_sub

    # Match parziale su token distintivi (es. "Mario" -> "Ristorante Da Mario")
    q_tokens = [w for w in re.findall(r"[a-zA-ZÀ-ÿ0-9']{3,}", q) if w not in _CLIENT_NOISE_WORDS]
    if not q_tokens:
        return None
    best_tok_cli = None
    best_tok_score = 0.0
    for c in clienti_list:
        cname = (c.get("nome") or "").strip().lower()
        c_tokens = [w for w in re.findall(r"[a-zA-ZÀ-ÿ0-9']{3,}", cname) if w not in _CLIENT_NOISE_WORDS]
        if not c_tokens:
            continue
        hits = 0.0
        for qt in q_tokens:
            if qt in c_tokens:
                hits += 2.0
            elif len(qt) >= 4 and any(qt in ct or ct in qt for ct in c_tokens if len(ct) >= 4):
                hits += 1.2
        if hits > 0:
            score = hits + (hits / max(len(c_tokens), 1))
            if score > best_tok_score:
                best_tok_score = score
                best_tok_cli = c
    return best_tok_cli if best_tok_score >= 1.2 else None


def _fuzzy_find_client(text: str, clienti_list: list, page_client_id: int = None, history: list = None):
    hit = _match_client_in_text_only(text, clienti_list)
    if hit:
        return hit

    q_low = (text or "").lower()
    has_deictic = any(k in q_low for k in (
        "questo cliente", "questa scheda", "di lui", "suo", "sua", "suoi", "sue", "loro",
        "qui", "consegna", "telefono", "email", "fatturato", "prodotti lavora", "che lavora", "prezzi"
    ))
    if page_client_id and (not text or has_deictic):
        for c in clienti_list:
            if int(c["id"]) == int(page_client_id):
                return c

    if history and (not text or has_deictic or q_low.startswith(("e ", "ed ", "ma ", "invece "))):
        for turn in reversed(history[-8:]):
            if not isinstance(turn, dict):
                continue
            h_txt = str(turn.get("content") or "")
            h_hit = _match_client_in_text_only(h_txt, clienti_list)
            if h_hit:
                return h_hit
    return None


def _fuzzy_find_products(query_text: str, prodotti_list: list, limit: int = 12) -> list:
    if not query_text or not prodotti_list:
        return []
    q_low = query_text.strip().lower()
    raw_codes = {tok.upper() for tok in re.findall(r"\b[A-Za-z0-9\-]{2,18}\b", query_text) if any(ch.isdigit() for ch in tok)}
    stripped_codes = {c.lstrip("0") for c in raw_codes if c.lstrip("0")}

    noise = {
        "quanto", "costa", "costano", "prezzo", "prezzi", "listino", "prodotto", "prodotti",
        "articolo", "articoli", "chi", "lavora", "compra", "acquista", "dimmi", "mostrami",
        "trovami", "cerca", "qual", "quale", "quali", "del", "della", "dello", "dei", "delle",
        "degli", "con", "per", "sul", "sulla", "euro", "che", "abbiamo", "costoso", "economico",
    }
    q_tokens = [w for w in re.findall(r"[a-zA-ZÀ-ÿ0-9]{3,}", q_low) if w not in noise]

    scored = []
    for p in prodotti_list:
        cod = str(p.get("codice") or "").strip().upper()
        nom = str(p.get("nome") or "").strip().lower()
        score = 0.0
        if cod and (cod in raw_codes or (cod.lstrip("0") and cod.lstrip("0") in stripped_codes)):
            score = 100.0
        elif len(nom) >= 4 and nom in q_low:
            score = 80.0 + len(nom) * 0.1
        elif q_tokens:
            hits = sum(1 for tk in q_tokens if tk in nom)
            if hits > 0:
                nom_tokens = re.findall(r"[a-zA-ZÀ-ÿ0-9]{3,}", nom)
                score = hits * 10.0 + (hits / max(len(nom_tokens), 1)) * 5.0
        if score >= 10.0:
            scored.append((score, p))

    scored.sort(key=lambda x: (-x[0], str(x[1].get("nome") or "")))
    return [p for _, p in scored[:limit]]


def find_best_client(client_query: str, clienti_list: list, page_client_id: int = None):
    hit = _fuzzy_find_client(client_query, clienti_list, page_client_id=page_client_id)
    if hit:
        return hit
    if page_client_id:
        for c in clienti_list:
            if int(c["id"]) == int(page_client_id):
                return c
    return clienti_list[0] if clienti_list else None


def extract_product_search_term(raw_message: str) -> str:
    s = (raw_message or "").strip()
    patterns = [
        r'^(?:cerca|trova|dimmi|mostrami|verifica|controlla)\s+',
        r'^(?:quale|quali)\s+(?:dei\s+miei\s+)?client[ie]\s+(?:lavora(?:no)?|compra(?:no)?|ha(?:nno)?|acquista(?:no)?)\s+',
        r'^(?:chi)\s+(?:dei\s+miei\s+clienti\s+)?(?:lavora|compra|ha|acquista|usa)\s+',
        r'^(?:clienti\s+che\s+(?:lavorano|comprano|hanno))\s+',
        r'^(?:il\s+prodotto|prodotto|l\'articolo|articolo|codice|cod\.?)\s+',
        r'\s+(?:o\s+un\s+prodotto\s+simile|o\s+prodotti\s+simili|o\s+simil[ei]|e\s+simili)\b.*$',
        r'[\?\!\.]+$'
    ]
    for pat in patterns:
        s = re.sub(pat, '', s, flags=re.IGNORECASE).strip()
    s = re.sub(r'^(?:il\s+prodotto|prodotto|quel\s+prodotto|il|lo|la|i|gli|le)\s+', '', s, flags=re.IGNORECASE).strip()
    return s.strip(' "\'')


def search_clients_by_product_or_similar(query_str: str, snapshot: dict) -> dict:
    clean_term = extract_product_search_term(query_str)
    if not clean_term:
        clean_term = (query_str or "").strip()

    term_low = clean_term.lower()
    stop_words = {"di", "del", "della", "dei", "delle", "con", "per", "in", "da", "al", "alla", "il", "la", "le", "un", "una", "kg", "pz", "gr", "lt", "ml", "ct", "cf"}
    keywords = [w for w in re.findall(r'[a-zA-ZÀ-ÿ0-9]{3,}', term_low) if w not in stop_words]

    with _GET_DB() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT cp.cliente_id, c.nome AS cliente_nome, c.zona AS cliente_zona,
                   cp.prodotto_id, p.codice AS prodotto_codice, p.nome AS prodotto_nome,
                   p.categoria_id, cat.nome AS categoria_nome,
                   cp.lavorato, cp.potenziale, cp.prezzo_attuale, cp.prezzo_offerta
            FROM clienti_prodotti cp
            JOIN clienti c ON c.id = cp.cliente_id
            JOIN prodotti p ON p.id = cp.prodotto_id
            LEFT JOIN categorie cat ON cat.id = p.categoria_id
            WHERE COALESCE(p.eliminato, FALSE) = FALSE
            ORDER BY c.nome
        """)
        all_links = [dict(r) for r in cur.fetchall()]

    links_by_prod = {}
    for lk in all_links:
        pid = lk["prodotto_id"]
        links_by_prod.setdefault(pid, []).append(lk)

    exact_products = []
    keyword_similar_products = []
    matched_cat_ids = set()
    inferred_cat_name = guess_category_for_product(clean_term, snapshot["categorie_nomi"])

    for p in snapshot["prodotti"]:
        p_name_low = (p.get("nome") or "").lower()
        p_code_low = str(p.get("codice") or "").lower()

        is_exact = False
        if term_low and (term_low == p_code_low or term_low in p_name_low):
            is_exact = True
        elif keywords and all(kw in p_name_low or kw == p_code_low for kw in keywords):
            is_exact = True

        if is_exact:
            exact_products.append(p)
            if p.get("categoria_id"):
                matched_cat_ids.add(p["categoria_id"])
        else:
            shared_kw = False
            for kw in keywords:
                stem = kw[:-1] if len(kw) >= 6 else kw
                if re.search(r'\b' + re.escape(stem), p_name_low):
                    shared_kw = True
                    break
            if shared_kw:
                keyword_similar_products.append(p)
                if p.get("categoria_id"):
                    matched_cat_ids.add(p["categoria_id"])

    category_similar_products = []
    inferred_base = (inferred_cat_name or "").split()[0].lower() if inferred_cat_name else ""
    for p in snapshot["prodotti"]:
        if p in exact_products or p in keyword_similar_products:
            continue
        p_cat = p.get("categoria_nome") or guess_category_for_product(p.get("nome", ""), snapshot["categorie_nomi"])
        if (p.get("categoria_id") and p["categoria_id"] in matched_cat_ids) or (
            inferred_base and len(inferred_base) >= 4 and inferred_base in (p_cat or "").lower()
        ):
            category_similar_products.append(p)

    similar_products = keyword_similar_products + category_similar_products

    def format_product_with_clients(prod_list):
        out = []
        for p in prod_list:
            p_links = links_by_prod.get(p["id"], [])
            clienti_attivi = []
            for lk in p_links:
                stato_cli = "Lavorato" if lk.get("lavorato") else ("Potenziale" if lk.get("potenziale") else "Ex-Lavorato")
                clienti_attivi.append({
                    "cliente_id": lk["cliente_id"],
                    "cliente_nome": lk["cliente_nome"],
                    "zona": lk.get("cliente_zona") or "",
                    "prezzo_attuale": parse_price_value(lk.get("prezzo_attuale")),
                    "prezzo_offerta": parse_price_value(lk.get("prezzo_offerta")) if lk.get("prezzo_offerta") else None,
                    "stato": stato_cli,
                    "lavorato": bool(lk.get("lavorato"))
                })
            out.append({
                "id": p["id"],
                "codice": p.get("codice") or "",
                "nome": p["nome"],
                "prezzo_catalogo": parse_price_value(p.get("prezzo")),
                "categoria": p.get("categoria_nome") or "Senza Categoria",
                "clienti": clienti_attivi
            })
        out.sort(key=lambda x: (-len(x["clienti"]), x["nome"]))
        return out

    exact_formatted = format_product_with_clients(exact_products)
    similar_formatted = format_product_with_clients(similar_products)
    similar_final = similar_formatted[:15]

    exact_client_ids = {c["cliente_id"] for ep in exact_formatted for c in ep["clienti"] if c["lavorato"]}
    similar_only_clients = {}
    for sp in similar_final:
        for c in sp["clienti"]:
            if c["lavorato"] and c["cliente_id"] not in exact_client_ids:
                similar_only_clients[c["cliente_id"]] = {
                    "cliente_id": c["cliente_id"],
                    "cliente_nome": c["cliente_nome"],
                    "zona": c["zona"],
                    "prodotto_simile": sp["nome"],
                    "prezzo": c["prezzo_attuale"]
                }

    return {
        "query": clean_term,
        "exact_products": exact_formatted,
        "similar_products": similar_final,
        "cross_sell_clients": list(similar_only_clients.values()),
        "totale_clienti_diretti": len(exact_client_ids),
        "totale_clienti_simili": len(similar_only_clients)
    }


# ==============================================================================
# MOTORE VENDITE GIORNALIERO: ORDINI PDF/MOBILE, PESCE LOCALE & LISTA SCADENZE
# ==============================================================================
_FISH_SPECIES_STEMS = [
    ("spigol", "Spigola / Branzino", ["spigol", "branzin"]),
    ("branzin", "Spigola / Branzino", ["spigol", "branzin"]),
    ("orat", "Orata", ["orat"]),
    ("calamar", "Calamaro", ["calamar", "totan"]),
    ("totan", "Totano / Calamaro", ["totan", "calamar"]),
    ("gamber", "Gambero", ["gamber", "mazzancoll", "scamp"]),
    ("mazzancoll", "Mazzancolla", ["mazzancoll", "gamber"]),
    ("scamp", "Scampo", ["scamp", "gamber"]),
    ("polp", "Polpo", ["polp", "moscardin"]),
    ("moscardin", "Moscardino", ["moscardin", "polp"]),
    ("seppi", "Seppia", ["seppi"]),
    ("tonn", "Tonno", ["tonn"]),
    ("spada", "Pesce Spada", ["spada"]),
    ("salmon", "Salmone", ["salmon"]),
    ("rombo", "Rombo", ["rombo"]),
    ("sogliol", "Sogliola", ["sogliol", "platess"]),
    ("platess", "Platessa", ["platess", "sogliol"]),
    ("merluzz", "Merluzzo / Nasello", ["merluzz", "nasell", "baccal", "melu"]),
    ("baccal", "Baccalà", ["baccal", "stoccafiss", "merluzz"]),
    ("stoccafiss", "Stoccafisso", ["stoccafiss", "baccal"]),
    ("cozz", "Cozze", ["cozz", "vongol", "mitil"]),
    ("vongol", "Vongole", ["vongol", "cozz", "lupin"]),
    ("ostrich", "Ostriche", ["ostrich"]),
    ("cappasant", "Capesante", ["cappasant", "capesant"]),
    ("capesant", "Capesante", ["cappasant", "capesant"]),
    ("cannolicch", "Cannolicchi", ["cannolicch"]),
    ("pescatric", "Rana Pescatrice / Coda di Rospo", ["pescatric", "rospo"]),
    ("rospo", "Coda di Rospo", ["rospo", "pescatric"]),
    ("trigli", "Triglia", ["trigli"]),
    ("alic", "Alici / Acciughe", ["alic", "acciug", "sard"]),
    ("acciug", "Acciughe / Alici", ["acciug", "alic"]),
    ("sard", "Sarde", ["sard", "alic"]),
    ("sgombr", "Sgombro", ["sgombr"]),
    ("ricciol", "Ricciola", ["ricciol"]),
    ("dentic", "Dentice", ["dentic", "sarag", "pezzogn", "mormor", "occhiat"]),
    ("cerni", "Cernia", ["cerni"]),
    ("ombrin", "Ombrina", ["ombrin"]),
    ("gallinell", "Gallinella / Coccio", ["gallinell", "coccio", "scorfano"]),
    ("scorfano", "Scorfano", ["scorfano", "gallinell"]),
    ("astice", "Astice", ["astice", "aragost", "granchi"]),
    ("aragost", "Aragosta", ["aragost", "astice"]),
    ("granchi", "Granchio", ["granchi", "astice"]),
    ("sarag", "Sarago", ["sarag", "dentic", "orat"]),
    ("mormor", "Mormora", ["mormor", "sarag", "orat"]),
    ("pezzogn", "Pezzogna", ["pezzogn", "dentic", "pagell", "fragolin"]),
    ("fragolin", "Fragolino / Pagello", ["fragolin", "pagell", "trigli"]),
    ("cefal", "Cefalo / Muggine", ["cefal", "muggin"]),
]


def _clean_wa_phone(tel_raw: str) -> str:
    digits = "".join(ch for ch in str(tel_raw or "") if ch.isdigit())
    if not digits:
        return ""
    if digits.startswith("00"):
        digits = digits[2:]
    if len(digits) == 10 and digits.startswith("3"):
        digits = "39" + digits
    return digits


def _build_wa_link(phone_clean: str, text_msg: str) -> str:
    from urllib.parse import quote
    if phone_clean:
        return f"https://wa.me/{phone_clean}?text={quote(text_msg)}"
    return f"https://wa.me/?text={quote(text_msg)}"


def parse_daily_order_pdf_or_text(pdf_path: str = None, raw_text: str = "", snapshot: dict = None) -> dict:
    """
    Analizza un PDF d'ordine (es. conferma d'ordine Pregis o bolla/lista cliente) o testo libero.
    Rileva automaticamente:
      - Cliente (confrontando con l'anagrafica clienti)
      - Data ordine (DD/MM/YYYY o data odierna)
      - Righe prodotto (codice, nome, um, quantita, prezzo, totale_riga)
      - Totale ordine
    """
    full_text = (raw_text or "").strip()
    if pdf_path and os.path.exists(pdf_path):
        try:
            import pdfplumber
            pages_txt = []
            with pdfplumber.open(pdf_path) as pdf:
                for page in pdf.pages:
                    t = page.extract_text() or ""
                    if t:
                        pages_txt.append(t)
            if pages_txt:
                full_text = ("\n".join(pages_txt) + ("\n" + full_text if full_text else "")).strip()
        except Exception as e:
            print(f"[Order Parser] pdfplumber warning: {e}")

    if not snapshot:
        snapshot = get_db_snapshot()

    # 1. Rileva data ordine dal documento
    detected_date = str(date.today())
    m_date = re.search(
        r'(?:ordine\s+del|data\s+ordine|consegna\s+del|del|data)\s*[:\-]?\s*(\d{1,2})[\/\-\.](\d{1,2})[\/\-\.](\d{2,4})',
        full_text,
        re.IGNORECASE,
    )
    if not m_date:
        m_date = re.search(r'\b(\d{1,2})[\/\-\.](\d{1,2})[\/\-\.](20\d{2})\b', full_text)
    if m_date:
        d_i, m_i, y_i = int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3))
        if y_i < 100:
            y_i += 2000
        try:
            detected_date = str(date(y_i, m_i, d_i))
        except Exception:
            pass

    # 2. Rileva cliente dal testo/header del PDF
    detected_client = None
    text_low = full_text.lower()
    best_len = 0
    for c in snapshot.get("clienti", []):
        c_name = (c.get("nome") or "").strip()
        if len(c_name) < 3:
            continue
        if c_name.lower() in text_low and len(c_name) > best_len:
            detected_client = c
            best_len = len(c_name)

    if not detected_client:
        # Match su parole significative del nome cliente (>=4 caratteri)
        stop_c = {"srl", "srls", "snc", "sas", "spa", "ristorante", "pizzeria", "bar", "hotel", "trattoria", "osteria", "ditta"}
        best_score = 0
        for c in snapshot.get("clienti", []):
            c_name = (c.get("nome") or "").strip()
            tokens = [w.lower() for w in re.findall(r'[A-Za-zÀ-ÿ0-9]{4,}', c_name) if w.lower() not in stop_c]
            if not tokens:
                continue
            hits = sum(1 for tk in tokens if re.search(r'\b' + re.escape(tk), text_low))
            if hits > 0 and hits == len(tokens) and hits > best_score:
                best_score = hits
                detected_client = c

    # 3. Estrai righe prodotto dal PDF o testo
    items = []
    seen_keys = set()
    by_code = {str(p["codice"]).strip().upper(): p for p in snapshot.get("prodotti", []) if p.get("codice")}
    by_name = {str(p["nome"]).strip().upper(): p for p in snapshot.get("prodotti", []) if p.get("nome")}

    ignore_line_tokens = (
        "art. descrizione", "descrizione um", "prezzo pz/car", "totale documento",
        "totale imponibile", "totale iva", "totale ordine", "pagina ", "sconto incondiz",
        "condizioni di pagamento", "iban", "partita iva", "codice fiscale", "destinazione"
    )

    for raw_ln in full_text.splitlines():
        ln = " ".join(raw_ln.strip().split())
        if len(ln) < 4:
            continue
        ln_low = ln.lower()
        if any(tok in ln_low for tok in ignore_line_tokens):
            continue

        # Pattern A: Riga tabellare Pregis / ERP con codice iniziale:
        # es. "13150574 SALMONE NORVEGIA KG 5,00 16,50" oppure "004512 HAMBURGER BOVINO PZ 2 14,90 29,80"
        m_pregis = re.match(
            r'^([A-Z0-9\.\-\_]{4,14})\s+(.+?)\s+\b(KG|PZ|CT|CF|LT|GR|SC|BS)\b\s+(\d+(?:[\.,]\d+)?)\s+(?:€\s*)?(\d+[\.,]\d{2,3})(?:\s+(?:€\s*)?(\d+[\.,]\d{2}))?',
            ln,
            re.IGNORECASE,
        )
        if m_pregis:
            cod = m_pregis.group(1).strip()
            nom = m_pregis.group(2).strip(" -–•")
            um = m_pregis.group(3).upper()
            if um not in ("KG", "PZ"):
                um = "KG" if "KG" in nom.upper() else "PZ"
            qty = parse_price_value(m_pregis.group(4)) or 1.0
            prz = parse_price_value(m_pregis.group(5))
            tot_r = parse_price_value(m_pregis.group(6)) if m_pregis.group(6) else round(qty * prz, 2)
            key = f"{cod}:{nom}".upper()
            if key not in seen_keys:
                seen_keys.add(key)
                items.append({
                    "codice": cod,
                    "nome": nom,
                    "um": um,
                    "quantita": round(qty, 2),
                    "prezzo": round(prz, 2),
                    "totale_riga": round(tot_r if tot_r > 0 else qty * prz, 2),
                })
            continue

        # Pattern B: Codice iniziale + Nome + Prezzo finale (senza colonna Qtà separata)
        m_code_price = re.match(
            r'^([0-9]{4,12})\s+(.+?)\s+(?:(\d+(?:[\.,]\d+)?)\s*(?:x|\*)?\s*)?(?:€\s*)?(\d+[\.,]\d{2})\s*(?:€|euro)?$',
            ln,
            re.IGNORECASE,
        )
        if m_code_price:
            cod = m_code_price.group(1).strip()
            nom = m_code_price.group(2).strip(" -–•")
            qty = parse_price_value(m_code_price.group(3)) if m_code_price.group(3) else 1.0
            if qty <= 0:
                qty = 1.0
            prz = parse_price_value(m_code_price.group(4))
            um = "KG" if re.search(r'\bKG\b', nom, re.IGNORECASE) else "PZ"
            nom_clean = re.sub(r'\s+\b(KG|PZ)\b$', '', nom, flags=re.IGNORECASE).strip()
            key = f"{cod}:{nom_clean}".upper()
            if key not in seen_keys and len(nom_clean) >= 2:
                seen_keys.add(key)
                items.append({
                    "codice": cod,
                    "nome": nom_clean,
                    "um": um,
                    "quantita": round(qty, 2),
                    "prezzo": round(prz, 2),
                    "totale_riga": round(qty * prz, 2),
                })
            continue

        # Pattern C: Testo libero / WhatsApp / Telegram (es. "5 kg Spigola fresca 14,50" o "Spigola 5kg €14.50" o "2x Mozzarella julienne 12,00")
        m_free = re.match(
            r'^(?:[-•\*]\s*)?(?:(\d+(?:[\.,]\d+)?)\s*(kg|pz|ct|cf|x)\b\s+)?([A-Za-zÀ-ÿ0-9\s\'\.\-\/\%\,]{3,65}?)(?:\s+(\d+(?:[\.,]\d+)?)\s*(kg|pz|ct|cf)\b)?(?:\s*[:\-a@€]\s*|\s+)(\d+[\.,]\d{2})\s*(?:€|euro|\/kg|\/pz)?$',
            ln,
            re.IGNORECASE,
        )
        if m_free:
            q1, u1, nom_raw, q2, u2, prz_s = m_free.groups()
            nom_c = nom_raw.strip(" -–:•")
            if len(nom_c) < 3 or any(w in nom_c.lower() for w in ("totale", "imponibile", "scadenza", "fattura", "iva")):
                continue
            qty = parse_price_value(q1 or q2) or 1.0
            um_raw = (u1 or u2 or "PZ").upper()
            um = "KG" if um_raw == "KG" else "PZ"
            prz = parse_price_value(prz_s)
            matched_p = by_name.get(nom_c.upper())
            cod = matched_p["codice"] if matched_p and matched_p.get("codice") else ""
            key = f"{cod}:{nom_c}".upper()
            if key not in seen_keys:
                seen_keys.add(key)
                items.append({
                    "codice": cod,
                    "nome": nom_c,
                    "um": um,
                    "quantita": round(qty, 2),
                    "prezzo": round(prz, 2),
                    "totale_riga": round(qty * prz, 2),
                })

    # Arricchisci con codice/nome da catalogo se esiste match univoco
    for it in items:
        c_up = (it.get("codice") or "").strip().upper()
        n_up = (it.get("nome") or "").strip().upper()
        db_p = by_code.get(c_up) or by_code.get(c_up.lstrip("0")) or by_name.get(n_up)
        if db_p:
            it["prodotto_id"] = db_p["id"]
            if not it.get("codice") and db_p.get("codice"):
                it["codice"] = db_p["codice"]
            if (not it.get("prezzo") or it["prezzo"] <= 0) and db_p.get("prezzo"):
                it["prezzo"] = round(parse_price_value(db_p["prezzo"]), 2)
                it["totale_riga"] = round(it["quantita"] * it["prezzo"], 2)

    totale_calcolato = round(sum(float(x.get("totale_riga") or 0.0) for x in items), 2)

    # Se il PDF ha una riga "Totale ordine / Totale documento" esplicita e non ci sono prezzi riga
    if totale_calcolato == 0.0:
        m_tot_doc = re.search(r'(?:totale\s+(?:ordine|documento|fornitura|merce|fattura)|importo\s+totale)\s*[:€]?\s*(\d+[\.,]\d{2})', full_text, re.IGNORECASE)
        if m_tot_doc:
            totale_calcolato = round(parse_price_value(m_tot_doc.group(1)), 2)

    return {
        "detected_cliente_id": detected_client["id"] if detected_client else None,
        "detected_cliente_nome": detected_client["nome"] if detected_client else None,
        "detected_date": detected_date,
        "items": items,
        "totale_ordine": totale_calcolato,
        "raw_text_excerpt": full_text[:1200],
    }


def register_daily_order_in_db(
    cliente_id: int,
    data_ordine_str: str = None,
    items: list = None,
    note: str = "",
    pdf_filename: str = None,
    modalita: str = "aggiungi",
    explicit_totale: float = None,
) -> dict:
    """
    Registra un ordine giornaliero nel database:
      1. Assicura l'esistenza dei prodotti in `prodotti` (nelle 6 categorie ufficiali)
      2. Imposta `lavorato = TRUE` e aggiorna `prezzo_attuale` in `clienti_prodotti`
      3. Aggiorna o accumula l'ordine nella settimana corrispondente (`fatturato_settimanale` + `acquisti_settimanali_dettaglio`)
      4. Aggiorna il fatturato mensile (`fatturato`) e `clienti.fatturato_totale`
      5. Restituisce i prodotti abituali (`lavorato = TRUE`) che il cliente NON ha ordinato (Opportunità Upsell con messaggio WhatsApp precompilato)
    """
    items = items or []
    try:
        dt_ord = datetime.strptime(resolve_natural_date(data_ordine_str), "%Y-%m-%d").date()
    except Exception:
        dt_ord = date.today()

    lunedi = dt_ord - timedelta(days=dt_ord.weekday())
    domenica = lunedi + timedelta(days=6)
    settimana = lunedi.isocalendar()[1]
    mese = dt_ord.month
    anno = dt_ord.year

    totale_items = round(sum(float(it.get("totale_riga") or (float(it.get("quantita") or 1.0) * float(it.get("prezzo") or 0.0))) for it in items), 2)
    totale_ordine = round(float(explicit_totale), 2) if (explicit_totale is not None and float(explicit_totale) > 0) else totale_items

    nuovi_prodotti_lavorati = []
    prodotti_registrati = []

    with _GET_DB() as conn:
        cat_map = sync_canonical_categories(conn)
        cur = conn.cursor()

        cur.execute("SELECT id, nome, zona, telefono FROM clienti WHERE id = %s", (int(cliente_id),))
        cli_row = cur.fetchone()
        if not cli_row:
            return {"ok": False, "error": "Cliente non trovato in anagrafica."}
        cliente_info = dict(cli_row)

        # Carica mappa prodotti
        cur.execute("SELECT id, codice, nome, prezzo, categoria_id FROM prodotti")
        by_code = {}
        by_name = {}
        for r in cur.fetchall():
            d = dict(r)
            if d.get("codice"):
                c_s = str(d["codice"]).strip().upper()
                by_code[c_s] = d
                by_code[c_s.lstrip("0")] = d
            if d.get("nome"):
                by_name[str(d["nome"]).strip().upper()] = d

        # Carica attuali prodotti del cliente
        cur.execute("""
            SELECT cp.prodotto_id, cp.lavorato, cp.potenziale, cp.prezzo_attuale, cp.prezzo_offerta, p.nome, p.codice
            FROM clienti_prodotti cp
            JOIN prodotti p ON p.id = cp.prodotto_id
            WHERE cp.cliente_id = %s AND COALESCE(p.eliminato, FALSE) = FALSE
        """, (int(cliente_id),))
        cp_existing = {int(r["prodotto_id"]): dict(r) for r in cur.fetchall()}

        # 1. Trova o crea record fatturato_settimanale
        cur.execute("""
            SELECT id, totale, note FROM fatturato_settimanale
            WHERE cliente_id = %s AND ((data_inizio = %s AND data_fine = %s) OR (settimana = %s AND anno = %s))
            ORDER BY id DESC LIMIT 1
        """, (int(cliente_id), lunedi, domenica, settimana, anno))
        fs_row = cur.fetchone()

        ord_tag = f"Ordine {dt_ord.strftime('%d/%m')}: € {totale_ordine:.2f}"
        if note:
            ord_tag += f" ({note})"

        if fs_row:
            update_id = int(fs_row["id"])
            prev_tot = float(fs_row.get("totale") or 0.0)
            prev_note = (fs_row.get("note") or "").strip()
            if modalita == "sostituisci":
                new_week_tot = totale_ordine
                new_note = ord_tag
                cur.execute(
                    "DELETE FROM acquisti_settimanali_dettaglio WHERE cliente_id = %s AND (update_id = %s OR (data_inizio = %s AND data_fine = %s))",
                    (int(cliente_id), update_id, lunedi, domenica),
                )
            else:
                new_week_tot = round(prev_tot + totale_ordine, 2)
                new_note = f"{prev_note} | {ord_tag}".strip(" |") if ord_tag not in prev_note else prev_note
            cur.execute("""
                UPDATE fatturato_settimanale
                SET data_inizio = %s, data_fine = %s, settimana = %s, mese = %s, anno = %s,
                    totale = %s, note = %s, data_inserimento = CURRENT_TIMESTAMP
                WHERE id = %s
            """, (lunedi, domenica, settimana, mese, anno, new_week_tot, new_note, update_id))
        else:
            new_week_tot = totale_ordine
            new_note = ord_tag
            cur.execute("""
                INSERT INTO fatturato_settimanale (cliente_id, data_inizio, data_fine, settimana, mese, anno, totale, note)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
            """, (int(cliente_id), lunedi, domenica, settimana, mese, anno, new_week_tot, new_note))
            ins_fs = cur.fetchone()
            update_id = int((ins_fs["id"] if isinstance(ins_fs, dict) else ins_fs[0]) if ins_fs else cur.lastrowid)

        if pdf_filename:
            try:
                cur.execute("""
                    INSERT INTO acquisti_settimanali_pdf (cliente_id, settimana, anno, data_inizio, data_fine, nome_file)
                    VALUES (%s, %s, %s, %s, %s, %s)
                """, (int(cliente_id), settimana, anno, lunedi, domenica, pdf_filename))
            except Exception:
                pass

        # 2. Registra righe prodotto e aggiorna clienti_prodotti (lavorato = TRUE)
        ordered_pids = set()
        for it in items:
            cod = str(it.get("codice") or "").strip()
            nom = str(it.get("nome") or "").strip()
            if not nom and not cod:
                continue
            if not nom:
                nom = f"Articolo {cod}"
            um = "KG" if str(it.get("um") or "PZ").upper() == "KG" else "PZ"
            qty = float(it.get("quantita") or 1.0)
            if qty <= 0:
                qty = 1.0
            prz = float(it.get("prezzo") or 0.0)

            db_prod = None
            if cod:
                db_prod = by_code.get(cod.upper()) or by_code.get(cod.upper().lstrip("0"))
            if not db_prod and nom:
                db_prod = by_name.get(nom.upper())

            if db_prod:
                pid = int(db_prod["id"])
                if not cod and db_prod.get("codice"):
                    cod = str(db_prod["codice"])
                if prz <= 0 and db_prod.get("prezzo"):
                    prz = float(db_prod["prezzo"] or 0.0)
                cur.execute("UPDATE prodotti SET eliminato = FALSE WHERE id = %s", (pid,))
            else:
                if not cod:
                    initials = "".join(w[0].upper() for w in re.findall(r'[A-Za-z]+', nom)[:3]) or "ORD"
                    cod = f"{initials}{abs(hash(nom)) % 9000 + 1000}"
                cat_id = _resolve_canonical_cat_id(cat_map, "", nom)
                cur.execute("""
                    INSERT INTO prodotti (codice, nome, categoria_id, prezzo, eliminato)
                    VALUES (%s, %s, %s, %s, FALSE) RETURNING id
                """, (cod, nom, cat_id, prz if prz > 0 else None))
                r_np = cur.fetchone()
                pid = int((r_np["id"] if isinstance(r_np, dict) else r_np[0]) if r_np else cur.lastrowid)
                new_d = {"id": pid, "codice": cod, "nome": nom, "prezzo": prz, "categoria_id": cat_id}
                by_code[cod.upper()] = new_d
                by_name[nom.upper()] = new_d

            ordered_pids.add(pid)
            tot_riga = round(qty * prz, 2)

            cur.execute("""
                INSERT INTO acquisti_settimanali_dettaglio
                (cliente_id, settimana, anno, update_id, data_inizio, data_fine, prodotto_id, codice_pdf, nome_pdf, um_pdf, prezzo_pdf, quantita)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (int(cliente_id), settimana, anno, update_id, lunedi, domenica, pid, cod, nom, um, prz, qty))

            was_worked = bool(cp_existing.get(pid, {}).get("lavorato"))
            if pid in cp_existing:
                cur.execute("""
                    UPDATE clienti_prodotti
                    SET lavorato = TRUE,
                        volte_mancante = 0,
                        prezzo_attuale = CASE WHEN %s > 0 THEN %s ELSE prezzo_attuale END,
                        data_operazione = CURRENT_TIMESTAMP
                    WHERE cliente_id = %s AND prodotto_id = %s
                """, (prz, prz, int(cliente_id), pid))
            else:
                cur.execute("""
                    INSERT INTO clienti_prodotti (cliente_id, prodotto_id, lavorato, volte_mancante, prezzo_attuale, data_operazione, data_inizio_lavorazione)
                    VALUES (%s, %s, TRUE, 0, %s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                """, (int(cliente_id), pid, prz if prz > 0 else None))

            if not was_worked:
                nuovi_prodotti_lavorati.append({"id": pid, "codice": cod, "nome": nom, "prezzo": prz, "um": um})

            prodotti_registrati.append({
                "id": pid,
                "codice": cod,
                "nome": nom,
                "um": um,
                "quantita": qty,
                "prezzo": prz,
                "totale_riga": tot_riga,
                "nuovo_lavorato": not was_worked,
            })

        # Se abbiamo inserito righe ma totale_ordine era 0, ricalcola dal DB della settimana
        if new_week_tot <= 0 and prodotti_registrati:
            cur.execute("""
                SELECT COALESCE(SUM(COALESCE(prezzo_pdf, 0) * COALESCE(quantita, 1)), 0) AS s
                FROM acquisti_settimanali_dettaglio
                WHERE cliente_id = %s AND update_id = %s
            """, (int(cliente_id), update_id))
            new_week_tot = round(float((cur.fetchone() or {}).get("s") or 0.0), 2)
            cur.execute("UPDATE fatturato_settimanale SET totale = %s WHERE id = %s", (new_week_tot, update_id))

        # 3. Sincronizza fatturato mensile e totale cliente
        cur.execute("""
            SELECT COALESCE(SUM(totale), 0) AS tot
            FROM fatturato_settimanale
            WHERE cliente_id = %s AND mese = %s AND anno = %s
        """, (int(cliente_id), mese, anno))
        tot_mese = round(float((cur.fetchone() or {}).get("tot") or 0.0), 2)

        cur.execute("SELECT id FROM fatturato WHERE cliente_id = %s AND mese = %s AND anno = %s LIMIT 1", (int(cliente_id), mese, anno))
        f_row = cur.fetchone()
        if f_row:
            cur.execute("UPDATE fatturato SET totale = %s WHERE id = %s", (tot_mese, f_row["id"]))
        else:
            cur.execute("INSERT INTO fatturato (cliente_id, mese, anno, totale, quantita) VALUES (%s, %s, %s, %s, 1)", (int(cliente_id), mese, anno, tot_mese))

        cur.execute("""
            UPDATE clienti SET fatturato_totale = (
                SELECT COALESCE(SUM(totale), 0) FROM fatturato WHERE cliente_id = %s
            ) WHERE id = %s
        """, (int(cliente_id), int(cliente_id)))

        # 4. Calcola i prodotti abituali che il cliente NON ha ordinato in questa settimana (Opportunità Upsell!)
        cur.execute("""
            SELECT DISTINCT prodotto_id FROM acquisti_settimanali_dettaglio
            WHERE cliente_id = %s AND update_id = %s AND prodotto_id IS NOT NULL
        """, (int(cliente_id), update_id))
        week_pids = {int(r["prodotto_id"]) for r in cur.fetchall()} | ordered_pids

        prodotti_abituali_mancanti = []
        for pid_h, cp_h in cp_existing.items():
            if cp_h.get("lavorato") and pid_h not in week_pids:
                prz_h = float(cp_h.get("prezzo_offerta") or cp_h.get("prezzo_attuale") or 0.0)
                prodotti_abituali_mancanti.append({
                    "id": pid_h,
                    "codice": cp_h.get("codice") or "",
                    "nome": cp_h.get("nome") or "",
                    "prezzo_abituale": round(prz_h, 2),
                })

        conn.commit()

    phone_clean = _clean_wa_phone(cliente_info.get("telefono"))
    upsell_wa_text = ""
    upsell_wa_url = ""
    if prodotti_abituali_mancanti:
        top_missing = prodotti_abituali_mancanti[:6]
        lines_m = [
            f"• {m['nome']}" + (f" (€ {m['prezzo_abituale']:.2f})" if m["prezzo_abituale"] > 0 else "")
            for m in top_missing
        ]
        upsell_wa_text = (
            f"Ciao {cliente_info['nome']} 👋! Ho registrato il tuo ordine del {dt_ord.strftime('%d/%m/%Y')}.\n"
            f"Ho visto che rispetto ai prodotti che lavori abitualmente mancano:\n"
            + "\n".join(lines_m)
            + "\nVuoi che te li aggiunga allo scarico?"
        )
        upsell_wa_url = _build_wa_link(phone_clean, upsell_wa_text)

    return {
        "ok": True,
        "cliente_id": int(cliente_id),
        "cliente_nome": cliente_info["nome"],
        "cliente_zona": cliente_info.get("zona") or "",
        "cliente_telefono": cliente_info.get("telefono") or "",
        "whatsapp_clean": phone_clean,
        "data_ordine": str(dt_ord),
        "settimana": settimana,
        "totale_ordine": totale_ordine,
        "totale_settimana": new_week_tot,
        "totale_mese": tot_mese,
        "num_prodotti_ordinati": len(prodotti_registrati),
        "prodotti_registrati": prodotti_registrati,
        "nuovi_prodotti_lavorati": nuovi_prodotti_lavorati,
        "prodotti_abituali_mancanti": prodotti_abituali_mancanti[:15],
        "upsell_wa_text": upsell_wa_text,
        "upsell_wa_url": upsell_wa_url,
        "scheda_url": f"/clienti/{cliente_id}#sezione-settimanale",
        "message": (
            f"✅ Ordine del **{dt_ord.strftime('%d/%m/%Y')}** registrato per **{cliente_info['nome']}** "
            f"(**€ {totale_ordine:.2f}** · {len(prodotti_registrati)} prodotti lavorati aggiornati, "
            f"totale settimana **€ {new_week_tot:.2f}**)."
        ),
    }


def _extract_fish_species_tags(text: str) -> list:
    low = (text or "").lower()
    tags = []
    for trigger, label, stems in _FISH_SPECIES_STEMS:
        if trigger in low:
            tags.append((trigger, label, stems))
    return tags


def match_daily_fish_list(raw_text: str = "", items: list = None) -> dict:
    """
    Riceve la lista del pesce locale / offerta giornaliera ittico (testo o lista prodotti),
    individua automaticamente tutti i clienti che lavorano quei prodotti (o specie ittiche corrispondenti),
    e prepara per ciascun cliente il messaggio WhatsApp personalizzato preimpostato.
    """
    offer_items = []
    if isinstance(items, list) and items:
        for it in items:
            nom = str(it.get("nome") or it.get("name") or "").strip()
            if not nom:
                continue
            offer_items.append({
                "codice": str(it.get("codice") or it.get("code") or "").strip(),
                "nome": nom,
                "prezzo": parse_price_value(it.get("prezzo") or it.get("price") or 0),
                "um": str(it.get("um") or "KG").upper(),
                "note": str(it.get("note") or "").strip(),
            })

    if not offer_items and raw_text:
        for raw_ln in raw_text.splitlines():
            ln = " ".join(raw_ln.strip().split())
            if len(ln) < 3:
                continue
            low_ln = ln.lower()
            if low_ln.startswith(("pesce locale", "offerta ittico", "offerta pesce", "lista pesce", "oggi disponibile", "buongiorno", "ciao")):
                if not re.search(r'\d+[\.,]\d{2}', ln) and len(ln.split()) <= 5:
                    continue
            ln_clean = re.sub(r'^[-•\*👉🐟🦑🦐🐙]+\s*', '', ln).strip()
            m_prz = re.search(r'(?:€\s*)?(\d+[\.,]\d{1,2})\s*(?:€|euro)?(?:\s*\/\s*(kg|pz|cass|ct))?', ln_clean, re.IGNORECASE)
            prz = parse_price_value(m_prz.group(1)) if m_prz else 0.0
            um = (m_prz.group(2) or "KG").upper() if m_prz else "KG"
            if m_prz:
                nom_part = (ln_clean[:m_prz.start()] + " " + ln_clean[m_prz.end():]).strip(" -–:•€/")
            else:
                nom_part = ln_clean.strip(" -–:•")
            nom_part = re.sub(r'\b(?:al\s+kg|€\/kg|euro\/kg)\b', '', nom_part, flags=re.IGNORECASE).strip(" -–:•")
            if len(nom_part) >= 2:
                offer_items.append({
                    "codice": "",
                    "nome": nom_part,
                    "prezzo": round(prz, 2),
                    "um": um,
                    "note": "",
                })

    if not offer_items:
        return {"ok": False, "error": "Inserisci almeno un prodotto ittico o la lista del pesce locale di oggi."}

    for off in offer_items:
        off["species_tags"] = _extract_fish_species_tags(off["nome"])
        words = [
            w.lower() for w in re.findall(r'[A-Za-zÀ-ÿ]{4,}', off["nome"])
            if w.lower() not in {"fresco", "fresca", "freschi", "locale", "locali", "pesce", "offerta", "oggi", "filetto", "filetti", "intero", "pulito", "pulita", "vivo", "viva", "mare", "pescato"}
        ]
        off["keywords"] = words

    with _GET_DB() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT c.id, c.nome, c.zona, c.telefono, COALESCE(c.fatturato_totale, 0) AS fatturato_totale,
                   COALESCE(wp.ricevi_pesce, FALSE) AS ricevi_pesce,
                   COALESCE(wp.opt_out, FALSE) AS opt_out
            FROM clienti c
            LEFT JOIN whatsapp_preferenze wp ON wp.cliente_id = c.id
            ORDER BY c.nome
        """)
        all_clients = {int(r["id"]): dict(r) for r in cur.fetchall()}

        cur.execute("""
            SELECT cp.cliente_id, cp.prodotto_id, cp.lavorato, cp.potenziale,
                   cp.prezzo_attuale, cp.prezzo_offerta,
                   p.codice, p.nome AS prodotto_nome, p.prezzo AS prezzo_catalogo,
                   cat.nome AS categoria_nome
            FROM clienti_prodotti cp
            JOIN prodotti p ON p.id = cp.prodotto_id
            LEFT JOIN categorie cat ON cat.id = p.categoria_id
            WHERE (cp.lavorato = TRUE OR cp.potenziale = TRUE)
              AND COALESCE(p.eliminato, FALSE) = FALSE
        """)
        cp_rows = [dict(r) for r in cur.fetchall()]

        # Integra anche con storico acquisti settimanali dettaglio
        cur.execute("""
            SELECT DISTINCT d.cliente_id, d.prodotto_id, d.codice_pdf AS codice, d.nome_pdf AS prodotto_nome,
                            d.prezzo_pdf AS prezzo_attuale, cat.nome AS categoria_nome
            FROM acquisti_settimanali_dettaglio d
            LEFT JOIN prodotti p ON p.id = d.prodotto_id
            LEFT JOIN categorie cat ON cat.id = p.categoria_id
            WHERE d.nome_pdf IS NOT NULL AND d.nome_pdf != ''
        """)
        hist_rows = [dict(r) for r in cur.fetchall()]

    client_products = {}
    for r in cp_rows:
        cid = int(r["cliente_id"])
        client_products.setdefault(cid, []).append({
            "prodotto_id": r.get("prodotto_id"),
            "codice": str(r.get("codice") or "").strip(),
            "nome": str(r.get("prodotto_nome") or "").strip(),
            "categoria": str(r.get("categoria_nome") or ""),
            "prezzo": float(r.get("prezzo_offerta") or r.get("prezzo_attuale") or r.get("prezzo_catalogo") or 0.0),
            "lavorato": bool(r.get("lavorato")),
        })

    for hr in hist_rows:
        cid = int(hr["cliente_id"])
        existing_names = {x["nome"].upper() for x in client_products.get(cid, [])}
        h_name = str(hr.get("prodotto_nome") or "").strip()
        if h_name and h_name.upper() not in existing_names:
            client_products.setdefault(cid, []).append({
                "prodotto_id": hr.get("prodotto_id"),
                "codice": str(hr.get("codice") or "").strip(),
                "nome": h_name,
                "categoria": str(hr.get("categoria_nome") or ""),
                "prezzo": float(hr.get("prezzo_attuale") or 0.0),
                "lavorato": True,
            })

    matched_clients = []
    for cid, cli in all_clients.items():
        if cli.get("opt_out"):
            continue
        c_prods = client_products.get(cid, [])
        direct_matches = []
        works_any_ittico = bool(cli.get("ricevi_pesce"))

        for cp in c_prods:
            if "ITTICO" in (cp.get("categoria") or "").upper():
                works_any_ittico = True

        for off in offer_items:
            off_code = (off.get("codice") or "").upper()
            off_tags = off.get("species_tags") or []
            off_kws = off.get("keywords") or []

            best_cp = None
            match_kind = None
            for cp in c_prods:
                cp_name_low = cp["nome"].lower()
                cp_code_up = cp["codice"].upper()
                if off_code and cp_code_up and off_code == cp_code_up:
                    best_cp = cp
                    match_kind = "Codice esatto lavorato"
                    break
                if off_tags:
                    for _, species_lbl, stems in off_tags:
                        if any(st in cp_name_low for st in stems):
                            best_cp = cp
                            match_kind = f"Lavora {species_lbl} ({cp['nome'][:36]})"
                            break
                    if best_cp:
                        break
                if off_kws and any(re.search(r'\b' + re.escape(kw[:5]), cp_name_low) for kw in off_kws):
                    best_cp = cp
                    match_kind = f"Lavora {cp['nome'][:36]}"
                    break

            if best_cp:
                direct_matches.append({
                    "offerta_nome": off["nome"],
                    "offerta_prezzo": off["prezzo"],
                    "offerta_um": off["um"],
                    "prodotto_lavorato": best_cp["nome"],
                    "prezzo_abituale": round(best_cp["prezzo"], 2),
                    "motivo": match_kind,
                })

        if not direct_matches and not works_any_ittico:
            continue

        phone_clean = _clean_wa_phone(cli.get("telefono"))
        if direct_matches:
            match_type = "diretto"
            lines_offer = []
            for dm in direct_matches:
                p_str = f" a *€ {dm['offerta_prezzo']:.2f}/{dm['offerta_um'].lower()}*" if dm["offerta_prezzo"] > 0 else ""
                lines_offer.append(f"🐟 *{dm['offerta_nome']}*{p_str}")
            # Aggiungi anche gli altri arrivi del giorno come extra se ce ne sono
            matched_names = {d["offerta_nome"] for d in direct_matches}
            extra_items = [o for o in offer_items if o["nome"] not in matched_names]
            extra_txt = ""
            if extra_items:
                extra_lines = [
                    f"• {o['nome']}" + (f" (€ {o['prezzo']:.2f}/{o['um'].lower()})" if o["prezzo"] > 0 else "")
                    for o in extra_items[:6]
                ]
                extra_txt = "\n\nInoltre oggi disponibile fresco:\n" + "\n".join(extra_lines)

            msg_wa = (
                f"Ciao {cli['nome']} 👋🌊!\n"
                f"Oggi in arrivo dal mercato ittico locale i prodotti che lavori:\n"
                + "\n".join(lines_offer)
                + extra_txt
                + "\n\nFammi sapere cosa ti metto da parte per lo scarico! 🚚"
            )
        else:
            match_type = "affine_ittico"
            all_lines = [
                f"🐟 *{o['nome']}*" + (f" a *€ {o['prezzo']:.2f}/{o['um'].lower()}*" if o["prezzo"] > 0 else "")
                for o in offer_items[:10]
            ]
            msg_wa = (
                f"Ciao {cli['nome']} 👋🌊!\n"
                f"Ti giro la disponibilità di *Pesce Locale & Offerta Ittica* di oggi:\n"
                + "\n".join(all_lines)
                + "\n\nFammi sapere se ti serve qualcosa per lo scarico! 🚚"
            )

        matched_clients.append({
            "cliente_id": cid,
            "cliente_nome": cli["nome"],
            "zona": cli.get("zona") or "",
            "telefono": cli.get("telefono") or "",
            "whatsapp_clean": phone_clean,
            "match_type": match_type,
            "num_match_diretti": len(direct_matches),
            "prodotti_abbinati": direct_matches,
            "messaggio_whatsapp": msg_wa,
            "wa_url": _build_wa_link(phone_clean, msg_wa),
            "fatturato_totale": round(float(cli.get("fatturato_totale") or 0.0), 2),
        })

    matched_clients.sort(key=lambda x: (-x["num_match_diretti"], 0 if x["match_type"] == "diretto" else 1, -x["fatturato_totale"], x["cliente_nome"]))
    diretti_cnt = sum(1 for c in matched_clients if c["match_type"] == "diretto")

    return {
        "ok": True,
        "offer_items": [
            {"codice": o["codice"], "nome": o["nome"], "prezzo": o["prezzo"], "um": o["um"]}
            for o in offer_items
        ],
        "totale_prodotti_offerta": len(offer_items),
        "totale_clienti_diretti": diretti_cnt,
        "totale_clienti_affini": len(matched_clients) - diretti_cnt,
        "clienti_target": matched_clients,
    }


def match_scadenze_list(raw_text: str = "", items: list = None, use_saved_db: bool = False) -> dict:
    """
    Legge una lista scadenze (da PDF, testo incollato o tabella DB `promo_scadenze_prodotti`),
    estrae per ogni prodotto: codice, nome, quantità in scadenza, data scadenza e prezzo promo,
    individua i clienti che lavorano quei prodotti (o prodotti affini) e genera per ciascuno:
      - Il messaggio WhatsApp personalizzato con quantità in scadenza e data scadenza
      - I dati pronti per generare in 1 clic il Volantino Veloce Scadenze personalizzato per quel cliente.
    """
    scad_items = []

    if isinstance(items, list) and items:
        for it in items:
            nom = str(it.get("nome") or it.get("name") or "").strip()
            cod = str(it.get("codice") or it.get("code") or "").strip()
            if not nom and not cod:
                continue
            scad_items.append({
                "codice": cod,
                "nome": nom or f"Articolo {cod}",
                "prezzo": parse_price_value(it.get("prezzo") or it.get("price") or 0),
                "um": str(it.get("um") or "PZ").upper(),
                "scadenza": str(it.get("scadenza") or "").strip(),
                "quantita": str(it.get("quantita") or it.get("qty") or "").strip(),
                "immagine": str(it.get("immagine") or "").strip(),
            })

    if not scad_items and raw_text:
        date_re = re.compile(r'\b(\d{1,2}[\/\-\.]\d{1,2}[\/\-\.]\d{2,4})\b')
        qty_re = re.compile(r'(?:disp(?:onibil[ei])?|q\.?t[aà]|pz|cart|ct|cf|colli|rimast[ei]|scorta)\s*[:\.]?\s*(\d+(?:[\.,]\d+)?(?:\s*(?:pz|kg|ct|cf|colli))?)|\b(\d+)\s*(?:pz|colli|ct|cf|kg)\s*(?:disp|in\s+scad)?\b', re.IGNORECASE)
        for raw_ln in raw_text.splitlines():
            ln = " ".join(raw_ln.strip().split())
            if len(ln) < 4:
                continue
            low_ln = ln.lower()
            if any(h in low_ln for h in ("codice descrizione", "lista scadenze", "prodotti in scadenza")) and not re.search(r'\d{2}[\/\-\.]\d{2}', ln):
                continue

            m_dt = date_re.search(ln)
            scad_str = m_dt.group(1).replace("-", "/").replace(".", "/") if m_dt else ""
            work_ln = (ln[:m_dt.start()] + " " + ln[m_dt.end():]).strip() if m_dt else ln

            m_code = re.match(r'^([0-9A-Z\.\-\_]{4,12})\s+(.+)$', work_ln, re.IGNORECASE)
            cod = ""
            if m_code and any(ch.isdigit() for ch in m_code.group(1)):
                cod = m_code.group(1).strip()
                work_ln = m_code.group(2).strip()

            m_prices = list(re.finditer(r'(?:€\s*)?(\d+[\.,]\d{2})\s*(?:€|euro)?', work_ln, re.IGNORECASE))
            prz = parse_price_value(m_prices[-1].group(1)) if m_prices else 0.0
            if m_prices:
                work_ln = (work_ln[:m_prices[-1].start()] + " " + work_ln[m_prices[-1].end():]).strip()

            qty_str = ""
            m_q = qty_re.search(work_ln)
            if m_q:
                qty_str = (m_q.group(1) or m_q.group(2) or "").strip()
                work_ln = (work_ln[:m_q.start()] + " " + work_ln[m_q.end():]).strip()

            um = "KG" if re.search(r'\bKG\b', work_ln, re.IGNORECASE) else "PZ"
            nom_clean = re.sub(r'\b(scad(?:enza)?|disp(?:onibil[ei])?|promo|offerta)\b[:\.]?', '', work_ln, flags=re.IGNORECASE).strip(" -–:•|/;")
            if len(nom_clean) >= 2:
                scad_items.append({
                    "codice": cod,
                    "nome": nom_clean,
                    "prezzo": round(prz, 2),
                    "um": um,
                    "scadenza": scad_str,
                    "quantita": qty_str or "Disp.",
                    "immagine": "",
                })

    with _GET_DB() as conn:
        cat_map = sync_canonical_categories(conn)
        cur = conn.cursor()

        if not scad_items and use_saved_db:
            cur.execute("""
                SELECT s.codice, s.nome, s.prezzo, s.um, s.scadenza, s.quantita, s.prodotto_id, p.immagine
                FROM promo_scadenze_prodotti s
                LEFT JOIN prodotti p ON p.id = s.prodotto_id
                ORDER BY s.id ASC
            """)
            for r in cur.fetchall():
                d = dict(r)
                scad_items.append({
                    "codice": str(d.get("codice") or "").strip(),
                    "nome": str(d.get("nome") or "").strip(),
                    "prezzo": round(float(d.get("prezzo") or 0.0), 2),
                    "um": str(d.get("um") or "PZ").upper(),
                    "scadenza": str(d.get("scadenza") or "").strip(),
                    "quantita": str(d.get("quantita") or "").strip() or "Disp.",
                    "prodotto_id": d.get("prodotto_id"),
                    "immagine": str(d.get("immagine") or "").strip(),
                })

        if not scad_items:
            return {"ok": False, "error": "Nessun prodotto in scadenza trovato. Carica il PDF Scadenze o incolla la lista con quantità e data scadenza."}

        # Carica catalogo per agganciare prodotto_id e immagine
        cur.execute("SELECT id, codice, nome, prezzo, immagine, categoria_id FROM prodotti")
        by_code = {}
        by_name = {}
        for r in cur.fetchall():
            d = dict(r)
            if d.get("codice"):
                cs = str(d["codice"]).strip().upper()
                by_code[cs] = d
                by_code[cs.lstrip("0")] = d
            if d.get("nome"):
                by_name[str(d["nome"]).strip().upper()] = d

        # Se la lista è nuova (non letta da DB), aggiorna anche promo_scadenze_prodotti
        if not use_saved_db:
            cur.execute("DELETE FROM promo_scadenze_prodotti")

        for it in scad_items:
            c_up = (it.get("codice") or "").strip().upper()
            n_up = (it.get("nome") or "").strip().upper()
            db_p = by_code.get(c_up) or (by_code.get(c_up.lstrip("0")) if c_up else None) or by_name.get(n_up)
            if db_p:
                it["prodotto_id"] = int(db_p["id"])
                if not it.get("codice") and db_p.get("codice"):
                    it["codice"] = str(db_p["codice"])
                if not it.get("immagine") and db_p.get("immagine"):
                    img_v = str(db_p["immagine"]).strip()
                    it["immagine"] = img_v if img_v.startswith(("http", "/", "data:")) else f"/static/uploads/volantino_prodotti/{img_v}"
                if it["prezzo"] <= 0 and db_p.get("prezzo"):
                    it["prezzo"] = round(float(db_p["prezzo"] or 0.0), 2)
            else:
                it["prodotto_id"] = None

            it["categoria"] = classify_canonical_category("", it["nome"])
            if not use_saved_db:
                cur.execute("""
                    INSERT INTO promo_scadenze_prodotti (codice, nome, prezzo, um, scadenza, quantita, prodotto_id)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                """, (it["codice"], it["nome"], it["prezzo"], it["um"], it["scadenza"], it["quantita"], it["prodotto_id"]))

        if not use_saved_db:
            conn.commit()

        # Carica clienti e prodotti lavorati
        cur.execute("""
            SELECT c.id, c.nome, c.zona, c.telefono, COALESCE(c.fatturato_totale, 0) AS fatturato_totale,
                   COALESCE(wp.ricevi_scadenza, FALSE) AS ricevi_scadenza,
                   COALESCE(wp.opt_out, FALSE) AS opt_out
            FROM clienti c
            LEFT JOIN whatsapp_preferenze wp ON wp.cliente_id = c.id
            ORDER BY c.nome
        """)
        all_clients = {int(r["id"]): dict(r) for r in cur.fetchall()}

        cur.execute("""
            SELECT cp.cliente_id, cp.prodotto_id, cp.lavorato, cp.potenziale,
                   cp.prezzo_attuale, cp.prezzo_offerta,
                   p.codice, p.nome AS prodotto_nome, p.prezzo AS prezzo_catalogo
            FROM clienti_prodotti cp
            JOIN prodotti p ON p.id = cp.prodotto_id
            WHERE (cp.lavorato = TRUE OR cp.potenziale = TRUE)
              AND COALESCE(p.eliminato, FALSE) = FALSE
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
        pos_listino = [v for v in (p_off, p_att) if v > 0]
        p_listino = min(pos_listino) if pos_listino else 0.0
        client_prods.setdefault(cid, []).append({
            "prodotto_id": int(r["prodotto_id"]) if r.get("prodotto_id") else None,
            "codice": str(r.get("codice") or "").strip().upper(),
            "nome": str(r.get("prodotto_nome") or "").strip(),
            "prezzo": p_listino if p_listino > 0 else p_cat,
            "prezzo_listino": p_listino,
        })
    for hr in hist_rows:
        cid = int(hr["cliente_id"])
        hn = str(hr.get("prodotto_nome") or "").strip()
        h_price = float(hr.get("prezzo_attuale") or 0.0)
        h_pid = int(hr["prodotto_id"]) if hr.get("prodotto_id") else None
        h_code = str(hr.get("codice") or "").strip().upper()
        existing_list = client_prods.setdefault(cid, [])
        found_existing = None
        for ex in existing_list:
            if (h_pid and ex.get("prodotto_id") == h_pid) or (h_code and ex.get("codice") == h_code) or (hn and ex["nome"].upper() == hn.upper()):
                found_existing = ex
                break
        if found_existing:
            if h_price > 0 and (found_existing.get("prezzo_listino", 0.0) <= 0 or h_price < found_existing["prezzo_listino"]):
                found_existing["prezzo_listino"] = h_price
                found_existing["prezzo"] = h_price
        elif hn:
            existing_list.append({
                "prodotto_id": h_pid,
                "codice": h_code,
                "nome": hn,
                "prezzo": h_price,
                "prezzo_listino": h_price,
            })

    stop_words_scad = {"kg", "pz", "gr", "lt", "ml", "ct", "cf", "vasc", "latta", "pet", "s/v", "iqf", "pregis", "fresco", "gelo"}
    for it in scad_items:
        it["keywords"] = [
            w.lower() for w in re.findall(r'[A-Za-zÀ-ÿ]{4,}', it["nome"])
            if w.lower() not in stop_words_scad
        ][:4]

    matched_clients = []
    for cid, cli in all_clients.items():
        if cli.get("opt_out"):
            continue
        c_list = client_prods.get(cid, [])
        if not c_list and not cli.get("ricevi_scadenza"):
            continue

        client_matches = []
        exact_cnt = 0
        for sc in scad_items:
            sc_pid = sc.get("prodotto_id")
            sc_code = (sc.get("codice") or "").strip().upper()
            sc_kws = sc.get("keywords") or []

            matched_cp = None
            reason = ""
            for cp in c_list:
                if sc_pid and cp.get("prodotto_id") == sc_pid:
                    matched_cp = cp
                    reason = "Lavora esattamente questo articolo"
                    exact_cnt += 1
                    break
                if sc_code and cp.get("codice") and (sc_code == cp["codice"] or sc_code.lstrip("0") == cp["codice"].lstrip("0")):
                    matched_cp = cp
                    reason = f"Lavora cod. {sc_code}"
                    exact_cnt += 1
                    break

            if not matched_cp and sc_kws:
                for cp in c_list:
                    cp_low = cp["nome"].lower()
                    # Match sulla prima parola chiave principale (es. mozzarella, salmone, prosciutto, panna)
                    main_kw = sc_kws[0]
                    if re.search(r'\b' + re.escape(main_kw[:5]), cp_low):
                        if len(sc_kws) == 1 or any(re.search(r'\b' + re.escape(k[:4]), cp_low) for k in sc_kws[1:]):
                            matched_cp = cp
                            reason = f"Lavora affine: {cp['nome'][:34]}"
                            break

            if matched_cp:
                prezzo_scad = round(float(sc["prezzo"] or 0.0), 2)
                prezzo_cli_listino = round(float(matched_cp.get("prezzo_listino") or 0.0), 2)
                paga_meno_listino = (prezzo_scad > 0 and prezzo_cli_listino > 0 and prezzo_cli_listino < prezzo_scad)
                avviso_prezzo = (
                    f"Il cliente lavora già questo prodotto a € {prezzo_cli_listino:.2f}/{sc['um'].lower()} "
                    f"(meno del prezzo scadenza € {prezzo_scad:.2f}): non inserito nel messaggio, puoi fargli un buon prezzo!"
                ) if paga_meno_listino else ""

                client_matches.append({
                    "prodotto_id": sc.get("prodotto_id"),
                    "codice": sc["codice"],
                    "nome": sc["nome"],
                    "prezzo": prezzo_scad,
                    "um": sc["um"],
                    "scadenza": sc["scadenza"] or "Breve termine",
                    "quantita": sc["quantita"] or "Disp.",
                    "immagine": sc.get("immagine") or "",
                    "categoria": sc.get("categoria") or "ALIMENTARI",
                    "prodotto_cliente": matched_cp["nome"],
                    "prezzo_abituale": round(matched_cp["prezzo"], 2),
                    "prezzo_listino_cliente": prezzo_cli_listino,
                    "escluso_da_messaggio": paga_meno_listino,
                    "avviso_prezzo": avviso_prezzo,
                    "motivo": reason,
                })

        if not client_matches:
            continue

        prodotti_messaggio = [cm for cm in client_matches if not cm.get("escluso_da_messaggio")]
        prodotti_avviso_prezzo = [cm for cm in client_matches if cm.get("escluso_da_messaggio")]

        phone_clean = _clean_wa_phone(cli.get("telefono"))
        msg_lines = []
        for cm in prodotti_messaggio:
            prz_txt = f" a *€ {cm['prezzo']:.2f}/{cm['um'].lower()}*" if cm["prezzo"] > 0 else ""
            scad_txt = f" · 📅 Scad. *{cm['scadenza']}*" if cm.get("scadenza") else ""
            qty_txt = f" · 📦 Disp. *{cm['quantita']}*" if cm.get("quantita") else ""
            msg_lines.append(f"⏳ *{cm['nome']}*{prz_txt}{scad_txt}{qty_txt}")

        if msg_lines:
            msg_wa = (
                f"Ciao {cli['nome']} 👋!\n"
                f"Ti segnalo in *Offerta Lampo Scadenza* questi prodotti che lavori:\n"
                + "\n".join(msg_lines)
                + "\n\nQuantità limitate fino a esaurimento: dimmi quanti pezzi/kg ti blocco! 🚚"
            )
            solo_avviso_prezzo = False
        else:
            msg_wa = ""
            solo_avviso_prezzo = True

        matched_clients.append({
            "cliente_id": cid,
            "cliente_nome": cli["nome"],
            "zona": cli.get("zona") or "",
            "telefono": cli.get("telefono") or "",
            "whatsapp_clean": phone_clean,
            "num_prodotti": len(client_matches),
            "num_prodotti_messaggio": len(prodotti_messaggio),
            "num_avvisi_prezzo": len(prodotti_avviso_prezzo),
            "solo_avviso_prezzo": solo_avviso_prezzo,
            "num_esatti": exact_cnt,
            "prodotti_abbinati": client_matches,
            "prodotti_messaggio": prodotti_messaggio,
            "prodotti_avviso_prezzo": prodotti_avviso_prezzo,
            "messaggio_whatsapp": msg_wa,
            "wa_url": _build_wa_link(phone_clean, msg_wa),
            "fatturato_totale": round(float(cli.get("fatturato_totale") or 0.0), 2),
        })

    matched_clients.sort(key=lambda x: (-x["num_esatti"], -x["num_prodotti"], -x["fatturato_totale"], x["cliente_nome"]))

    return {
        "ok": True,
        "scadenze_items": scad_items,
        "totale_prodotti_scadenza": len(scad_items),
        "totale_clienti_abbinati": len(matched_clients),
        "clienti_target": matched_clients,
    }


def get_revenue_growth_opportunities(snapshot: dict = None) -> dict:
    """
    Analizza il portafoglio clienti per trovare opportunità immediate di aumento fatturato:
      1. Clienti con scarico previsto questa settimana ma ordine non ancora registrato
      2. Clienti con prodotti abituali non ordinati nell'ultimo scarico
    """
    if not snapshot:
        snapshot = get_db_snapshot()

    ordered_cids = {int(o["cliente_id"]) for o in snapshot.get("ordini_settimana", []) if float(o.get("totale") or 0) > 0}
    opportunities = []

    with _GET_DB() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT cp.cliente_id, p.nome, COALESCE(cp.prezzo_offerta, cp.prezzo_attuale, p.prezzo, 0) AS prz
            FROM clienti_prodotti cp
            JOIN prodotti p ON p.id = cp.prodotto_id
            WHERE cp.lavorato = TRUE AND COALESCE(p.eliminato, FALSE) = FALSE
            ORDER BY cp.cliente_id, p.nome
        """)
        worked_by_client = {}
        for r in cur.fetchall():
            worked_by_client.setdefault(int(r["cliente_id"]), []).append(dict(r))

        # Determina i clienti NON inattivi in tempo reale (< 60 gg o acquistato nel mese corrente)
        dyn_statuses = compute_client_dynamic_statuses(cur)
        non_inactive_ids = {cid for cid, info in dyn_statuses.items() if info.get("stato") != "inattivo"}

    for c in snapshot.get("clienti", []):
        cid = int(c["id"])
        st_dyn = (c.get("stato_dinamico") or "").strip().lower() or dyn_statuses.get(cid, {}).get("stato", "inattivo")
        if st_dyn == "inattivo" or cid not in non_inactive_ids:
            continue
        worked = worked_by_client.get(cid, [])
        fat_tot = float(c.get("fatturato_totale") or 0.0)
        if cid in ordered_cids or (not worked and fat_tot <= 0):
            continue
        phone_clean = _clean_wa_phone(c.get("telefono"))
        top_w = [w["nome"] for w in worked[:4]]
        prod_hint = f" (es. {', '.join(top_w)})" if top_w else ""
        msg_wa = (
            f"Ciao {c['nome']} 👋! Ti scrivo per lo scarico della settimana"
            + (f" sui tuoi prodotti abituali{prod_hint}" if prod_hint else "")
            + ". Mi mandi la lista così ti blocco tutto?"
        )
        opportunities.append({
            "cliente_id": cid,
            "cliente_nome": c["nome"],
            "zona": c.get("zona") or "",
            "telefono": c.get("telefono") or "",
            "whatsapp_clean": phone_clean,
            "num_prodotti_lavorati": len(worked),
            "top_prodotti": top_w,
            "fatturato_storico": round(fat_tot, 2),
            "messaggio_whatsapp": msg_wa,
            "wa_url": _build_wa_link(phone_clean, msg_wa),
        })

    opportunities.sort(key=lambda x: (-x["fatturato_storico"], -x["num_prodotti_lavorati"], x["cliente_nome"]))
    return {
        "ok": True,
        "totale_opportunita": len(opportunities),
        "opportunita": opportunities[:25],
    }


# ==============================================================================
# MOTORE LISTINI: VARIAZIONI PREZZI PDF & RECUPERO CLIENTI CONCORRENZA
# ==============================================================================
def _ensure_variazioni_table(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS variazioni_prezzi_storico (
            id TEXT PRIMARY KEY,
            filename TEXT,
            totale_prodotti INTEGER,
            totale_opportunita INTEGER,
            dati_json TEXT,
            creato_il TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)


def _extract_variation_pct_from_text(line: str) -> float | None:
    s = str(line or "")
    s_low = s.lower()
    # Gestisce (-10%), (-8,5 %), -10%, +5%, ribasso 10%, sconto 8%
    m_paren = re.search(r"\(\s*([+-]?\s*\d+(?:[\.,]\d+)?)\s*%\s*\)", s)
    if m_paren:
        raw_num = m_paren.group(1).replace(" ", "").replace(",", ".")
        val = float(raw_num)
        # In ambito contabile/listino "(10%)" senza '+' indica quasi sempre riduzione, salvo parola 'aumento'
        if not raw_num.startswith(("+", "-")) and not any(k in s_low for k in ("aument", "rincar", "increment")):
            val = -abs(val)
        return round(val, 2)

    m_signed = re.search(r"([+-])\s*(\d+(?:[\.,]\d+)?)\s*%", s)
    if m_signed:
        sgn = -1.0 if m_signed.group(1) == "-" else 1.0
        val = float(m_signed.group(2).replace(",", "."))
        return round(sgn * val, 2)

    m_plain = re.search(r"(\d+(?:[\.,]\d+)?)\s*%", s)
    if m_plain:
        val = float(m_plain.group(1).replace(",", "."))
        if any(k in s_low for k in ("ribass", "scont", "calo", "cala", "riduz", "dimin", "meno", "promo", "offert", "tagli")):
            return round(-abs(val), 2)
        if any(k in s_low for k in ("aument", "rincar", "increment", "raddop")):
            return round(abs(val), 2)
        return round(val, 2)

    m_word = re.search(r"(?:ribasso|sconto|calo|riduzione|diminuzione|variazione|aumento|rincaro)\s*(?:del|di|:)?\s*([+-]?\s*\d+(?:[\.,]\d+)?)\s*%?", s_low)
    if m_word:
        raw_num = m_word.group(1).replace(" ", "").replace(",", ".")
        val = float(raw_num)
        if any(k in s_low for k in ("ribass", "scont", "cal", "riduz", "dimin")) and val > 0:
            val = -val
        return round(val, 2)
    return None


def _parse_price_variation_line(line: str) -> dict | None:
    s = re.sub(r"\s+", " ", str(line or "").replace("\t", " ")).strip()
    if len(s) < 4:
        return None
    s_low = s.lower()
    if any(h in s_low for h in ("codice", "descrizione", "variazione")) and not re.search(r"\d+(?:[\.,]\d+)?\s*%", s) and not re.search(r"\d+[\.,]\d{2}", s):
        return None
    if re.match(r"^(?:pagina|pag\.?|totale\s+righe|listino\s+variazioni)\b", s_low):
        return None

    var_pct = _extract_variation_pct_from_text(s)

    # Estrai prezzi escludendo token %, date e pesi/quantità con unità di misura
    s_no_pct = re.sub(r"\(?\s*[+-]?\s*\d+(?:[\.,]\d+)?\s*%\s*\)?", " ", s)
    s_no_pct = re.sub(r"\b\d{1,2}[\/\-\.]\d{1,2}[\/\-\.]\d{2,4}\b", " ", s_no_pct)

    old_price_pdf = 0.0
    new_price_pdf = 0.0
    m_arrow = re.search(
        r"(?:da\s*)?€?\s*(\d{1,5}[\.,]\d{2})\s*(?:€|eur)?\s*(?:->|→|=>|\ba\b)\s*€?\s*(\d{1,5}[\.,]\d{2})",
        s_no_pct,
        flags=re.IGNORECASE,
    )
    if m_arrow:
        old_price_pdf = float(m_arrow.group(1).replace(",", "."))
        new_price_pdf = float(m_arrow.group(2).replace(",", "."))
    else:
        price_matches = []
        for pm in re.finditer(r"(?:€\s*)?(\d{1,5}[\.,]\d{2})(?:\s*€)?", s_no_pct):
            after = s_no_pct[pm.end():pm.end() + 8].strip().lower()
            if re.match(r"^(?:kg|gr?|ml|lt|l|pz|ct|cf)\b", after):
                continue
            val = float(pm.group(1).replace(",", "."))
            if val > 0:
                price_matches.append(val)
        if len(price_matches) >= 2:
            old_price_pdf = price_matches[-2]
            new_price_pdf = price_matches[-1]
        elif len(price_matches) == 1:
            if "nuovo" in s_low and "vecchio" not in s_low:
                new_price_pdf = price_matches[0]
            else:
                old_price_pdf = price_matches[0]

    if var_pct is None and old_price_pdf > 0 and new_price_pdf > 0 and abs(old_price_pdf - new_price_pdf) > 0.001:
        var_pct = round((new_price_pdf - old_price_pdf) / old_price_pdf * 100.0, 2)
    elif var_pct is not None and old_price_pdf > 0 and new_price_pdf > 0:
        # Correggi il segno se vecchio & nuovo prezzo indicano calo/aumento chiaro
        if new_price_pdf < old_price_pdf and var_pct > 0:
            var_pct = -abs(var_pct)
        elif new_price_pdf > old_price_pdf and var_pct < 0:
            var_pct = abs(var_pct)
    elif var_pct is None:
        return None

    # Estrai codice e nome pulendo prezzi, percentuali e parole chiave variazione
    clean_body = s_no_pct
    clean_body = re.sub(r"(?:€\s*)?\d{1,5}[\.,]\d{2}(?:\s*€)?", " ", clean_body)
    clean_body = re.sub(r"\b(?:da|a|vecchio|nuovo|var\.?|variazione|ribasso|sconto|calo|aumento|rincaro|listino|prezzo)\b", " ", clean_body, flags=re.IGNORECASE)
    clean_body = re.sub(r"(?:->|→|=>|\|)", " ", clean_body)
    clean_body = re.sub(r"\s+", " ", clean_body).strip(" -:;•*")
    if not clean_body:
        return None

    parts = clean_body.split()
    codice = ""
    if parts and re.match(r"^[A-Za-z0-9\-\.]{2,18}$", parts[0]) and any(ch.isdigit() for ch in parts[0]):
        if not re.match(r"^\d+(?:[\.,]\d+)?(?:kg|g|gr|ml|lt|pz)$", parts[0], flags=re.IGNORECASE):
            codice = parts[0].strip()
            parts = parts[1:]
    nome = " ".join(parts).strip(" -:;•*")
    if not nome and not codice:
        return None

    return {
        "codice": codice,
        "nome": nome or codice,
        "variazione_pct": round(float(var_pct), 2),
        "prezzo_vecchio_pdf": round(old_price_pdf, 2) if old_price_pdf > 0 else 0.0,
        "prezzo_nuovo_pdf": round(new_price_pdf, 2) if new_price_pdf > 0 else 0.0,
    }


def _openai_extract_price_variations(raw_text: str) -> list[dict]:
    api_key, model = get_openai_config()
    if not api_key or not raw_text.strip():
        return []
    prompt = (
        "Estrai da questo testo di variazione prezzi listino una lista JSON "
        "nel formato {\"items\": [{\"codice\": \"\", \"nome\": \"\", \"variazione_pct\": -10.0, "
        "\"prezzo_vecchio_pdf\": 0.0, \"prezzo_nuovo_pdf\": 0.0}]}. "
        "Usa variazione_pct negativa per ribassi/sconti/diminuzioni e positiva per aumenti.\n\n"
        + raw_text[:6000]
    )
    try:
        r = requests.post(
            "https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "response_format": {"type": "json_object"},
                "temperature": 0.0,
            },
            timeout=20,
        )
        if r.status_code != 200:
            return []
        content = r.json()["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        out = []
        for it in (parsed.get("items") or []):
            nom = str(it.get("nome") or "").strip()
            cod = str(it.get("codice") or "").strip()
            if not nom and not cod:
                continue
            vp = float(it.get("variazione_pct") or 0.0)
            out.append({
                "codice": cod,
                "nome": nom or cod,
                "variazione_pct": round(vp, 2),
                "prezzo_vecchio_pdf": round(float(it.get("prezzo_vecchio_pdf") or 0.0), 2),
                "prezzo_nuovo_pdf": round(float(it.get("prezzo_nuovo_pdf") or 0.0), 2),
            })
        return out
    except Exception:
        return []


def parse_price_variation_pdf(pdf_path: str = None, raw_text: str = "") -> list[dict]:
    """Estrae codice, nome e % variazione prezzo da un PDF (tabelle o testo) o da testo incollato."""
    table_lines = []
    text_lines = []
    if pdf_path and os.path.exists(pdf_path):
        try:
            import pdfplumber
            with pdfplumber.open(pdf_path) as pdf:
                for page in pdf.pages:
                    for tbl in (page.extract_tables() or []):
                        for row in tbl:
                            cells = [str(c or "").replace("\n", " ").strip() for c in row if str(c or "").strip()]
                            if cells:
                                table_lines.append(" | ".join(cells))
                    txt = page.extract_text() or ""
                    for ln in txt.splitlines():
                        if ln.strip():
                            text_lines.append(ln.strip())
        except Exception as e:
            print(f"[PriceVariation PDF] warning: {e}")

    for ln in str(raw_text or "").splitlines():
        if ln.strip():
            text_lines.append(ln.strip())

    items = []
    seen = set()
    for ln in (table_lines + text_lines):
        parsed = _parse_price_variation_line(ln)
        if not parsed:
            continue
        k = (parsed["codice"].upper(), re.sub(r"\s+", " ", parsed["nome"].upper()))
        if k in seen:
            continue
        seen.add(k)
        items.append(parsed)

    if not items and (table_lines or text_lines):
        joined = "\n".join((table_lines + text_lines)[:160])
        items = _openai_extract_price_variations(joined)
    return items


def analyze_price_variations(
    pdf_path: str = None,
    raw_text: str = "",
    items: list = None,
    soglia_pct: float = 10.0,
    filename: str = "",
    save_history: bool = True,
) -> dict:
    """
    Analizza un listino variazioni prezzi (PDF o righe) e individua i clienti che NON acquistano
    quel prodotto da noi perché lo pagano meno altrove, mostrando se con il nuovo listino
    battiamo o ci avviciniamo al prezzo che pagano.
    """
    try:
        soglia = max(1.0, min(50.0, float(soglia_pct or 10.0)))
    except Exception:
        soglia = 10.0

    parsed_items = []
    if isinstance(items, list) and items:
        for it in items:
            nom = str(it.get("nome") or it.get("name") or "").strip()
            cod = str(it.get("codice") or it.get("code") or "").strip()
            if not nom and not cod:
                continue
            parsed_items.append({
                "codice": cod,
                "nome": nom or cod,
                "variazione_pct": round(float(str(it.get("variazione_pct") or it.get("variazione") or 0).replace(",", ".").replace("%", "")), 2),
                "prezzo_vecchio_pdf": round(parse_price_value(it.get("prezzo_vecchio_pdf") or it.get("prezzo_vecchio") or 0), 2),
                "prezzo_nuovo_pdf": round(parse_price_value(it.get("prezzo_nuovo_pdf") or it.get("prezzo_nuovo") or 0), 2),
            })
    else:
        parsed_items = parse_price_variation_pdf(pdf_path=pdf_path, raw_text=raw_text)

    if not parsed_items:
        return {
            "ok": False,
            "error": "Nessuna variazione di prezzo con percentuale rilevata nel PDF o nel testo. Assicurati che ogni riga contenga prodotto e percentuale (es. '13150574 Salmone Norvegese -10%').",
        }

    with _GET_DB() as conn:
        cur = conn.cursor()
        _ensure_variazioni_table(cur)
        conn.commit()

        cur.execute("""
            SELECT p.id, p.codice, p.nome, p.prezzo, c.nome AS categoria_nome
            FROM prodotti p
            LEFT JOIN categorie c ON c.id = p.categoria_id
            WHERE COALESCE(p.eliminato, FALSE) = FALSE
        """)
        all_prods = [dict(r) for r in cur.fetchall()]

        cur.execute("SELECT id, nome, zona, telefono, fatturato_totale FROM clienti ORDER BY nome")
        clienti_by_id = {int(r["id"]): dict(r) for r in cur.fetchall()}

        cur.execute("""
            SELECT cp.cliente_id, cp.prodotto_id, cp.lavorato, cp.potenziale, cp.prezzo_attuale, cp.prezzo_offerta
            FROM clienti_prodotti cp
        """)
        cp_rows = [dict(r) for r in cur.fetchall()]

        comp_rows = []
        try:
            cur.execute("""
                SELECT id, cliente_id, cliente_nome, titolo, dati_json
                FROM comparazioni_listini
                ORDER BY aggiornato_il DESC
                LIMIT 60
            """)
            comp_rows = [dict(r) for r in cur.fetchall()]
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass

    by_code = {}
    by_code_stripped = {}
    for p in all_prods:
        c = str(p.get("codice") or "").strip().upper()
        if c:
            by_code[c] = p
            cs = c.lstrip("0")
            if cs:
                by_code_stripped[cs] = p

    # Mappa coppie lavorate attivamente (lavorato == 1) per escluderle dai "non acquistano da noi"
    worked_pairs = set()
    non_buying_records = {}  # (cliente_id, prodotto_id) -> record
    for r in cp_rows:
        cid = int(r["cliente_id"])
        pid = int(r["prodotto_id"])
        is_lav = bool(r.get("lavorato"))
        if is_lav:
            worked_pairs.add((cid, pid))
            continue
        non_buying_records[(cid, pid)] = {
            "cliente_id": cid,
            "prodotto_id": pid,
            "prezzo_attuale": parse_price_value(r.get("prezzo_attuale")),
            "prezzo_offerta": parse_price_value(r.get("prezzo_offerta")),
            "fonte": "Potenziale (Scheda)" if r.get("potenziale") else "Non Lavorato (Listino)",
        }

    # Integra anche eventuali prezzi concorrenza dal Comparatore Offerte
    for comp in comp_rows:
        cid = comp.get("cliente_id")
        if cid is None:
            continue
        cid = int(cid)
        try:
            dj = json.loads(comp.get("dati_json") or "{}")
            prods_comp = dj.get("prodotti") or (dj if isinstance(dj, list) else [])
        except Exception:
            prods_comp = []
        for pc in prods_comp:
            pa = parse_price_value(pc.get("prezzo_attuale"))
            if pa <= 0:
                continue
            pid_c = pc.get("id") or pc.get("prodotto_id")
            if pid_c is not None:
                pid_c = int(pid_c)
            else:
                cod_c = str(pc.get("codice") or "").strip().upper()
                hit_c = by_code.get(cod_c) or by_code_stripped.get(cod_c.lstrip("0"))
                if hit_c:
                    pid_c = int(hit_c["id"])
            if not pid_c or (cid, pid_c) in worked_pairs:
                continue
            if (cid, pid_c) not in non_buying_records or non_buying_records[(cid, pid_c)]["prezzo_attuale"] <= 0:
                non_buying_records[(cid, pid_c)] = {
                    "cliente_id": cid,
                    "prodotto_id": pid_c,
                    "prezzo_attuale": pa,
                    "prezzo_offerta": parse_price_value(pc.get("prezzo_nostro")),
                    "fonte": f"Comparatore (#{comp['id']})",
                }

    # Match ogni riga PDF con il catalogo prodotti
    matched_pdf_by_pid = {}
    prodotti_analizzati = []
    for it in parsed_items:
        cod_up = it["codice"].upper()
        cat_hit = (
            by_code.get(cod_up)
            or (by_code_stripped.get(cod_up.lstrip("0")) if cod_up.lstrip("0") else None)
        )
        if not cat_hit:
            fuzzy_hits = _fuzzy_find_products(it["nome"], all_prods, limit=1)
            cat_hit = fuzzy_hits[0] if fuzzy_hits else None

        var_pct = float(it.get("variazione_pct") or 0.0)
        p_base_cat = parse_price_value(cat_hit.get("prezzo")) if cat_hit else 0.0
        p_old = it.get("prezzo_vecchio_pdf") or p_base_cat
        p_new = it.get("prezzo_nuovo_pdf") or (round(p_old * (1.0 + var_pct / 100.0), 2) if p_old > 0 else 0.0)
        if cat_hit:
            matched_pdf_by_pid[int(cat_hit["id"])] = {
                "pdf_item": it,
                "prodotto": cat_hit,
                "variazione_pct": var_pct,
                "prezzo_vecchio_cat": p_old,
                "prezzo_nuovo_cat": p_new,
            }

        prodotti_analizzati.append({
            "codice": (cat_hit.get("codice") if cat_hit else it["codice"]) or it["codice"],
            "nome": (cat_hit.get("nome") if cat_hit else it["nome"]) or it["nome"],
            "prodotto_id": int(cat_hit["id"]) if cat_hit else None,
            "trovato_a_catalogo": bool(cat_hit),
            "variazione_pct": var_pct,
            "prezzo_vecchio": round(p_old, 2),
            "prezzo_nuovo": round(p_new, 2),
            "num_opportunita": 0,
        })

    # Confronta i prodotti variati con tutti i clienti che NON li comprano da noi
    clients_opp_map = {}
    no_price_potentials = []
    cnt_battuti = 0
    cnt_vicinissimi = 0
    cnt_avvicinati = 0
    opp_by_pid_count = {}

    for (cid, pid), rec in non_buying_records.items():
        if pid not in matched_pdf_by_pid:
            continue
        cli = clienti_by_id.get(cid)
        if not cli:
            continue
        m_info = matched_pdf_by_pid[pid]
        prod = m_info["prodotto"]
        pdf_it = m_info["pdf_item"]
        var_pct = m_info["variazione_pct"]

        prezzo_concorrenza = float(rec.get("prezzo_attuale") or 0.0)
        nostro_old = float(rec.get("prezzo_offerta") or 0.0) or float(pdf_it.get("prezzo_vecchio_pdf") or 0.0) or parse_price_value(prod.get("prezzo"))
        if var_pct != 0 and nostro_old > 0:
            nostro_new = round(nostro_old * (1.0 + var_pct / 100.0), 2)
        else:
            nostro_new = float(pdf_it.get("prezzo_nuovo_pdf") or 0.0) or nostro_old

        if prezzo_concorrenza <= 0:
            if var_pct < 0:
                no_price_potentials.append({
                    "cliente_id": cid,
                    "cliente_nome": cli["nome"],
                    "prodotto_nome": prod["nome"],
                    "codice": prod.get("codice") or "",
                    "variazione_pct": var_pct,
                    "nostro_prezzo_vecchio": round(nostro_old, 2),
                    "nostro_prezzo_nuovo": round(nostro_new, 2),
                    "fonte": rec.get("fonte") or "",
                })
            continue

        if nostro_new <= 0:
            continue

        gap_vecchio_eur = round(nostro_old - prezzo_concorrenza, 2)
        gap_vecchio_pct = round((nostro_old - prezzo_concorrenza) / prezzo_concorrenza * 100.0, 1)
        gap_nuovo_eur = round(nostro_new - prezzo_concorrenza, 2)
        gap_nuovo_pct = round((nostro_new - prezzo_concorrenza) / prezzo_concorrenza * 100.0, 1)
        miglioramento_eur = round(nostro_old - nostro_new, 2)

        if nostro_new <= prezzo_concorrenza:
            stato = "battuto"
            cnt_battuti += 1
        elif nostro_new < nostro_old and gap_nuovo_pct <= soglia:
            stato = "vicinissimo"
            cnt_vicinissimi += 1
        elif nostro_new < nostro_old:
            stato = "avvicinato"
            cnt_avvicinati += 1
        else:
            continue

        opp_by_pid_count[pid] = opp_by_pid_count.get(pid, 0) + 1
        entry = clients_opp_map.setdefault(cid, {
            "cliente_id": cid,
            "cliente_nome": cli["nome"],
            "zona": cli.get("zona") or "",
            "telefono": cli.get("telefono") or "",
            "whatsapp_clean": _clean_wa_phone(cli.get("telefono")),
            "fatturato_totale": round(float(cli.get("fatturato_totale") or 0.0), 2),
            "num_battuti": 0,
            "num_vicinissimi": 0,
            "num_avvicinati": 0,
            "miglior_miglioramento_eur": 0.0,
            "prodotti": [],
        })
        if stato == "battuto":
            entry["num_battuti"] += 1
        elif stato == "vicinissimo":
            entry["num_vicinissimi"] += 1
        else:
            entry["num_avvicinati"] += 1
        if miglioramento_eur > entry["miglior_miglioramento_eur"]:
            entry["miglior_miglioramento_eur"] = miglioramento_eur

        entry["prodotti"].append({
            "prodotto_id": pid,
            "codice": prod.get("codice") or pdf_it.get("codice") or "",
            "nome": prod["nome"],
            "variazione_pct": var_pct,
            "prezzo_cliente": round(prezzo_concorrenza, 2),
            "nostro_prezzo_vecchio": round(nostro_old, 2),
            "nostro_prezzo_nuovo": round(nostro_new, 2),
            "gap_vecchio_eur": gap_vecchio_eur,
            "gap_vecchio_pct": gap_vecchio_pct,
            "gap_nuovo_eur": gap_nuovo_eur,
            "gap_nuovo_pct": gap_nuovo_pct,
            "miglioramento_eur": miglioramento_eur,
            "pagava_meno_prima": bool(nostro_old > prezzo_concorrenza),
            "stato_opportunita": stato,
            "fonte": rec.get("fonte") or "",
        })

    for pa in prodotti_analizzati:
        if pa["prodotto_id"] in opp_by_pid_count:
            pa["num_opportunita"] = opp_by_pid_count[pa["prodotto_id"]]

    state_rank = {"battuto": 0, "vicinissimo": 1, "avvicinato": 2}
    clienti_recuperabili = []
    for cid, entry in clients_opp_map.items():
        entry["prodotti"].sort(key=lambda x: (state_rank.get(x["stato_opportunita"], 9), x["gap_nuovo_pct"], -x["miglioramento_eur"]))
        lines_wa = []
        for pr in entry["prodotti"][:10]:
            if pr["stato_opportunita"] == "battuto":
                diff_abs = abs(pr["gap_nuovo_eur"])
                if diff_abs >= 0.01:
                    lines_wa.append(f"• *{pr['nome']}*: ora *€ {pr['nostro_prezzo_nuovo']:.2f}* (risparmi rispetto ai € {pr['prezzo_cliente']:.2f} attuali)")
                else:
                    lines_wa.append(f"• *{pr['nome']}*: ora *€ {pr['nostro_prezzo_nuovo']:.2f}* (allo stesso prezzo dei € {pr['prezzo_cliente']:.2f})")
            else:
                lines_wa.append(f"• *{pr['nome']}*: sceso a *€ {pr['nostro_prezzo_nuovo']:.2f}* (era € {pr['nostro_prezzo_vecchio']:.2f}, vicino al tuo € {pr['prezzo_cliente']:.2f})")

        msg_wa = (
            f"Ciao {entry['cliente_nome']} 👋!\n"
            f"Con l'aggiornamento del nuovo listino ho delle ottime condizioni sugli articoli che al momento prendi altrove:\n"
            + "\n".join(lines_wa)
            + "\n\nSe ti fa piacere possiamo inserirli già nel prossimo scarico! 🚚"
        )
        entry["messaggio_whatsapp"] = msg_wa
        entry["wa_url"] = _build_wa_link(entry["whatsapp_clean"], msg_wa)
        clienti_recuperabili.append(entry)

    clienti_recuperabili.sort(
        key=lambda x: (-x["num_battuti"], -x["num_vicinissimi"], -len(x["prodotti"]), -x["miglior_miglioramento_eur"], x["cliente_nome"])
    )

    ribassi_cnt = sum(1 for it in parsed_items if float(it.get("variazione_pct") or 0) < 0)
    tot_opp = cnt_battuti + cnt_vicinissimi + cnt_avvicinati
    result_payload = {
        "ok": True,
        "filename": filename or "Variazione Prezzi",
        "soglia_pct": soglia,
        "totale_prodotti_pdf": len(parsed_items),
        "totale_ribassi": ribassi_cnt,
        "totale_battuti": cnt_battuti,
        "totale_vicinissimi": cnt_vicinissimi,
        "totale_avvicinati": cnt_avvicinati,
        "totale_opportunita": tot_opp,
        "totale_clienti_recuperabili": len(clienti_recuperabili),
        "prodotti_analizzati": prodotti_analizzati,
        "clienti_recuperabili": clienti_recuperabili,
        "clienti_potenziali_senza_prezzo": no_price_potentials[:40],
    }

    if save_history:
        try:
            hid = uuid.uuid4().hex[:12]
            with _GET_DB() as conn:
                cur = conn.cursor()
                _ensure_variazioni_table(cur)
                cur.execute(
                    "INSERT INTO variazioni_prezzi_storico (id, filename, totale_prodotti, totale_opportunita, dati_json) VALUES (%s, %s, %s, %s, %s)",
                    (hid, result_payload["filename"], len(parsed_items), tot_opp, json.dumps(result_payload, ensure_ascii=False)),
                )
                conn.commit()
            result_payload["history_id"] = hid
        except Exception as he:
            print(f"[PriceVariation History] warning: {he}")

    return result_payload


def get_latest_price_variation_analyses(limit: int = 8) -> list:
    if not _GET_DB:
        return []
    try:
        with _GET_DB() as conn:
            cur = conn.cursor()
            _ensure_variazioni_table(cur)
            conn.commit()
            cur.execute(
                "SELECT id, filename, totale_prodotti, totale_opportunita, creato_il FROM variazioni_prezzi_storico ORDER BY creato_il DESC LIMIT %s",
                (int(limit),),
            )
            out = []
            for r in cur.fetchall():
                d = dict(r)
                d["creato_il"] = str(d.get("creato_il") or "")[:16]
                out.append(d)
            return out
    except Exception:
        return []


def get_price_variation_by_id(vid: str) -> dict | None:
    if not _GET_DB or not vid:
        return None
    try:
        with _GET_DB() as conn:
            cur = conn.cursor()
            _ensure_variazioni_table(cur)
            cur.execute("SELECT id, dati_json FROM variazioni_prezzi_storico WHERE id = %s", (str(vid),))
            r = cur.fetchone()
            if not r:
                return None
            data = json.loads(r["dati_json"] or "{}")
            data["history_id"] = r["id"]
            return data
    except Exception:
        return None


# ==============================================================================
# ESECUTORE UNIVERSALE DI OPERAZIONI SUL GESTIONALE (CLIENTI, VISITE, ORDINI, COMPARATORE, CATALOGO)
# ==============================================================================
def resolve_natural_date(date_str: str) -> str:
    """Converte espressioni come 'oggi', 'domani', 'lunedì', '15/11/2026' in YYYY-MM-DD."""
    oggi = date.today()
    if not date_str:
        return str(oggi)
    s = str(date_str).strip().lower()
    if "dopodomani" in s:
        return str(oggi + timedelta(days=2))
    if "domani" in s or "tomorrow" in s:
        return str(oggi + timedelta(days=1))
    if "ieri" in s:
        return str(oggi - timedelta(days=1))
    if s in ("oggi", "today", "adesso", "ora") or re.search(r'\boggi\b', s):
        return str(oggi)

    for day_name, day_idx in GIORNI_DA_NOME.items():
        if len(day_name) >= 4 and re.search(r'\b' + re.escape(day_name), s):
            target_wd = (day_idx - 1) if day_idx >= 1 else 6  # python weekday: Mon=0..Sun=6
            days_ahead = (target_wd - oggi.weekday()) % 7
            if days_ahead == 0:
                days_ahead = 7
            return str(oggi + timedelta(days=days_ahead))

    m_iso = re.search(r'(\d{4})-(\d{2})-(\d{2})', s)
    if m_iso:
        return m_iso.group(0)
    m_it = re.search(r'(\d{1,2})[\/\-\.](\d{1,2})(?:[\/\-\.](\d{2,4}))?', s)
    if m_it:
        d_i = int(m_it.group(1))
        m_i = int(m_it.group(2))
        y_i = int(m_it.group(3)) if m_it.group(3) else oggi.year
        if y_i < 100:
            y_i += 2000
        try:
            return str(date(y_i, m_i, d_i))
        except Exception:
            pass
    return str(oggi)


def execute_universal_site_operation(op_type: str, params: dict, snapshot: dict) -> dict:
    """
    Esegue immediatamente un'operazione richiesta dall'utente su qualsiasi sezione del sito:
    - manage_client: crea/aggiorna cliente, giro visita, zona, telefono, consegna
    - manage_visita: pianifica/completa/modifica/elimina una visita
    - manage_ordine_fatturato: registra ordine settimanale o fatturato mensile
    - manage_comparatore: crea o aggiorna un preventivo nel comparatore offerte (con supporto kg/pz)
    - manage_catalog_and_prices: modifica prezzi (% o fissi), rinomina, cambia categoria, elimina prodotti/categorie
    """
    with _GET_DB() as conn:
        cur = conn.cursor()

        # ----------------------------------------------------------------------
        # A. GESTIONE CLIENTI, ZONE, GIRO VISITA E GIORNI CONSEGNA
        # ----------------------------------------------------------------------
        if op_type == "manage_client":
            azione = (params.get("azione") or "aggiorna").lower()
            nome_cli = (params.get("cliente_nome") or "").strip()
            nuovo_nome = (params.get("nuovo_nome") or "").strip()
            zona = params.get("zona")
            telefono = params.get("telefono")
            email = params.get("email")
            giorno_visita = params.get("giorno_visita")
            ora_visita = params.get("ora_visita")
            giorni_consegna = params.get("giorni_consegna")

            giorno_int = None
            if giorno_visita is not None and str(giorno_visita).strip() != "":
                gv_str = str(giorno_visita).strip().lower()
                if gv_str.isdigit():
                    giorno_int = int(gv_str)
                else:
                    for k, v in GIORNI_DA_NOME.items():
                        if k in gv_str:
                            giorno_int = v
                            break

            target = find_best_client(nome_cli, snapshot["clienti"]) if nome_cli else None
            avail_cols = set(snapshot["clienti"][0].keys()) if snapshot["clienti"] else {"id", "nome", "zona", "fatturato_totale"}

            if azione == "crea" or (not target and nome_cli):
                cur.execute("""
                    INSERT INTO clienti (nome, zona, fatturato_totale)
                    VALUES (%s, %s, 0) RETURNING id
                """, (nome_cli, zona or "Da assegnare"))
                row = cur.fetchone()
                new_id = row["id"] if row else None
                if new_id:
                    for col_n, col_v in [
                        ("telefono", telefono),
                        ("email", email),
                        ("giorno_visita_standard", giorno_int),
                        ("ora_visita_standard", ora_visita),
                        ("giorni_consegna_standard", giorni_consegna)
                    ]:
                        if col_v is not None and str(col_v).strip() != "" and col_n in avail_cols:
                            try:
                                cur.execute(f"UPDATE clienti SET {col_n} = %s WHERE id = %s", (col_v, new_id))
                            except Exception:
                                try:
                                    conn.rollback()
                                except Exception:
                                    pass
                conn.commit()
                return {
                    "ok": True,
                    "message": f"✅ Creato automaticamente il nuovo cliente **{nome_cli}**" + (f" (Zona: **{zona}**)" if zona else "") + "!",
                    "redirect_url": f"/clienti/{new_id}" if new_id else "/clienti",
                    "redirect_label": f"👤 Apri Scheda {nome_cli}"
                }

            if not target:
                return {"ok": False, "error": "Specifica il nome del cliente da modificare."}

            cid = target["id"]
            if azione == "elimina":
                cur.execute("DELETE FROM clienti_prodotti WHERE cliente_id = %s", (cid,))
                cur.execute("DELETE FROM clienti WHERE id = %s", (cid,))
                conn.commit()
                return {
                    "ok": True,
                    "message": f"🗑️ Cliente **{target['nome']}** eliminato dal gestionale.",
                    "redirect_url": "/clienti",
                    "redirect_label": "👥 Torna a Clienti"
                }

            updates = []
            vals = []
            changes_desc = []
            if nuovo_nome:
                updates.append("nome = %s")
                vals.append(nuovo_nome)
                changes_desc.append(f"nome → **{nuovo_nome}**")
            if zona is not None and str(zona).strip() != "":
                updates.append("zona = %s")
                vals.append(str(zona).strip())
                changes_desc.append(f"zona → **{zona}**")
            if telefono is not None and str(telefono).strip() != "" and "telefono" in avail_cols:
                updates.append("telefono = %s")
                vals.append(str(telefono).strip())
                changes_desc.append(f"telefono → **{telefono}**")
            if email is not None and str(email).strip() != "" and "email" in avail_cols:
                updates.append("email = %s")
                vals.append(str(email).strip())
                changes_desc.append(f"email → **{email}**")
            if giorno_int is not None and "giorno_visita_standard" in avail_cols:
                updates.append("giorno_visita_standard = %s")
                vals.append(giorno_int)
                changes_desc.append(f"giro visita → **{GIORNI_SETTIMANA.get(giorno_int, giorno_int)}**")
            if ora_visita and "ora_visita_standard" in avail_cols:
                updates.append("ora_visita_standard = %s")
                vals.append(str(ora_visita).strip())
                changes_desc.append(f"orario visita → **{ora_visita}**")
            if giorni_consegna and "giorni_consegna_standard" in avail_cols:
                updates.append("giorni_consegna_standard = %s")
                vals.append(str(giorni_consegna).strip())
                changes_desc.append(f"consegna → **{giorni_consegna}**")

            if updates:
                vals.append(cid)
                cur.execute(f"UPDATE clienti SET {', '.join(updates)} WHERE id = %s", tuple(vals))
                conn.commit()

            dettaglio = ", ".join(changes_desc) if changes_desc else "dati anagrafici aggiornati"
            return {
                "ok": True,
                "message": f"✅ Ho sistemato il cliente **{target['nome']}**: {dettaglio}.",
                "redirect_url": f"/clienti/{cid}",
                "redirect_label": f"👤 Vedi {target['nome']}"
            }

        # ----------------------------------------------------------------------
        # B. GESTIONE VISITE & CALENDARIO GIRI
        # ----------------------------------------------------------------------
        elif op_type == "manage_visita":
            azione = (params.get("azione") or "pianifica").lower()
            nome_cli = (params.get("cliente_nome") or "").strip()
            target = find_best_client(nome_cli, snapshot["clienti"])
            if not target:
                return {"ok": False, "error": f"Cliente '{nome_cli}' non trovato."}

            data_iso = resolve_natural_date(params.get("data") or "oggi")
            ora_str = (params.get("ora") or "10:00").strip()
            note_str = (params.get("note") or "").strip()
            completata = bool(params.get("completata", False)) or (azione == "completa")

            if azione == "elimina":
                cur.execute("DELETE FROM visite WHERE cliente_id = %s AND data_visita = %s", (target["id"], data_iso))
                conn.commit()
                return {
                    "ok": True,
                    "message": f"🗑️ Rimossa la visita per **{target['nome']}** del **{data_iso}**.",
                    "redirect_url": "/visite",
                    "redirect_label": "📅 Vai a Visite & Giri"
                }

            cur.execute("SELECT id FROM visite WHERE cliente_id = %s AND data_visita = %s", (target["id"], data_iso))
            existing_v = cur.fetchone()
            if existing_v:
                cur.execute("""
                    UPDATE visite
                    SET ora_visita = %s, note = COALESCE(NULLIF(%s, ''), note), completata = %s
                    WHERE id = %s
                """, (ora_str, note_str, completata, existing_v["id"]))
            else:
                cur.execute("""
                    INSERT INTO visite (cliente_id, data_visita, ora_visita, note, completata)
                    VALUES (%s, %s, %s, %s, %s)
                """, (target["id"], data_iso, ora_str, note_str, completata))
            conn.commit()

            stato_txt = "completata" if completata else "pianificata"
            return {
                "ok": True,
                "message": f"✅ Visita **{stato_txt}** per **{target['nome']}** in data **{data_iso}** alle **{ora_str}**" + (f" (Note: *{note_str}*)" if note_str else "") + "!",
                "redirect_url": "/visite",
                "redirect_label": "📅 Apri Calendario Visite"
            }

        # ----------------------------------------------------------------------
        # C. GESTIONE ORDINI SETTIMANALI & FATTURATO MENSILE
        # ----------------------------------------------------------------------
        elif op_type == "manage_ordine_fatturato":
            nome_cli = (params.get("cliente_nome") or "").strip()
            target = find_best_client(nome_cli, snapshot["clienti"])
            if not target:
                return {"ok": False, "error": f"Cliente '{nome_cli}' non trovato."}

            importo = parse_price_value(params.get("importo", 0))
            tipo_reg = (params.get("tipo") or "ordine_settimanale").lower()
            mese = int(params.get("mese") or date.today().month)
            anno = int(params.get("anno") or date.today().year)
            note = (params.get("note") or "").strip()

            if tipo_reg == "fatturato_mensile":
                cur.execute("SELECT id FROM fatturato WHERE cliente_id = %s AND mese = %s AND anno = %s", (target["id"], mese, anno))
                r_f = cur.fetchone()
                if r_f:
                    cur.execute("UPDATE fatturato SET totale = %s WHERE id = %s", (importo, r_f["id"]))
                else:
                    cur.execute("INSERT INTO fatturato (cliente_id, mese, anno, totale) VALUES (%s, %s, %s, %s)", (target["id"], mese, anno, importo))
            else:
                oggi = date.today()
                lun = oggi - timedelta(days=oggi.weekday())
                dom = lun + timedelta(days=6)
                sett = lun.isocalendar()[1]
                cur.execute("""
                    SELECT id FROM fatturato_settimanale
                    WHERE cliente_id = %s AND ((settimana = %s AND anno = %s) OR (data_inizio = %s AND data_fine = %s))
                """, (target["id"], sett, anno, str(lun), str(dom)))
                r_o = cur.fetchone()
                if r_o:
                    cur.execute("UPDATE fatturato_settimanale SET totale = %s, note = %s WHERE id = %s", (importo, note, r_o["id"]))
                else:
                    cur.execute("""
                        INSERT INTO fatturato_settimanale (cliente_id, data_inizio, data_fine, settimana, mese, anno, totale, note)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """, (target["id"], str(lun), str(dom), sett, oggi.month, anno, importo, note))

            # Ricalcola fatturato_totale del cliente
            cur.execute("SELECT COALESCE(SUM(totale), 0) AS s FROM fatturato WHERE cliente_id = %s", (target["id"],))
            sum_f = float((cur.fetchone() or {}).get("s") or 0)
            cur.execute("SELECT COALESCE(SUM(totale), 0) AS s FROM fatturato_settimanale WHERE cliente_id = %s", (target["id"],))
            sum_fs = float((cur.fetchone() or {}).get("s") or 0)
            nuovo_tot = max(sum_f, sum_fs, importo)
            cur.execute("UPDATE clienti SET fatturato_totale = %s WHERE id = %s", (nuovo_tot, target["id"]))
            conn.commit()

            return {
                "ok": True,
                "message": f"✅ Registrato **{tipo_reg.replace('_', ' ')}** di **€ {importo:.2f}** per il cliente **{target['nome']}**!",
                "redirect_url": "/ordini" if tipo_reg != "fatturato_mensile" else "/fatturato",
                "redirect_label": "🚚 Vai a Ordini & Fatturato"
            }

        # ----------------------------------------------------------------------
        # D. GESTIONE COMPARATORE OFFERTE (CON SUPPORTO KG / PZ)
        # ----------------------------------------------------------------------
        elif op_type == "manage_comparatore":
            nome_cli = (params.get("cliente_nome") or "").strip()
            target = find_best_client(nome_cli, snapshot["clienti"]) if nome_cli else None
            cliente_id = target["id"] if target else None
            cliente_label = target["nome"] if target else (nome_cli or "Cliente")
            titolo = (params.get("titolo") or f"Proposta Comparativa - {cliente_label}").strip()
            righe_input = params.get("prodotti") or []

            prodotti_comp = []
            tot_vol = 0.0
            tot_att_m = 0.0
            tot_nos_m = 0.0

            for r in righe_input:
                vol = float(r.get("volume") or r.get("volume_kg") or 20)
                um = "pz" if str(r.get("um") or "kg").lower().strip() == "pz" else "kg"
                pa = parse_price_value(r.get("prezzo_attuale") or r.get("prezzo_pagato") or 0)
                pn = parse_price_value(r.get("prezzo_nostro") or r.get("prezzo") or 0)
                if pa == 0 and pn > 0:
                    pa = round(pn * 1.15, 2)
                tot_vol += vol
                tot_att_m += vol * pa
                tot_nos_m += vol * pn
                prodotti_comp.append({
                    "nome": str(r.get("nome") or "Prodotto").strip(),
                    "codice": str(r.get("codice") or "").strip(),
                    "volume_kg": vol,
                    "um": um,
                    "prezzo_attuale": pa,
                    "prezzo_nostro": pn
                })

            risp_m = tot_att_m - tot_nos_m
            risp_a = risp_m * 12
            perc = ((risp_m / tot_att_m) * 100) if tot_att_m > 0 else 0.0
            dati_json = json.dumps({"prodotti": prodotti_comp, "impostazioni_pdf": {}}, ensure_ascii=False)

            cur.execute("""
                INSERT INTO comparazioni_listini (
                    cliente_id, cliente_nome, titolo, note,
                    totale_volume_kg, totale_attuale_mese, totale_nuovo_mese,
                    risparmio_mese, risparmio_anno, percentuale_risparmio, dati_json
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
            """, (cliente_id, cliente_label, titolo, "", tot_vol, tot_att_m, tot_nos_m, risp_m, risp_a, perc, dati_json))
            row_c = cur.fetchone()
            comp_id = row_c["id"] if row_c else None
            conn.commit()

            return {
                "ok": True,
                "message": (
                    f"✅ Ho creato il prospetto nel **Comparatore Offerte** per **{cliente_label}** ({len(prodotti_comp)} prodotti)!\n"
                    f"💰 Risparmio calcolato: **€ {risp_m:.2f}/mese** (**€ {risp_a:.2f}/anno**, **-{perc:.1f}%**)."
                ),
                "redirect_url": f"/comparatore?id={comp_id}" if comp_id else "/comparatore",
                "redirect_label": "⚖️ Apri nel Comparatore Offerte"
            }

        # ----------------------------------------------------------------------
        # E. MODIFICA RAPIDA CATALOGO, PREZZI (% O FISSI), CATEGORIE
        # ----------------------------------------------------------------------
        elif op_type == "manage_catalog_and_prices":
            azione = (params.get("azione") or "aggiorna_prezzo").lower()
            filtro_nome = (params.get("prodotto_filtro") or "").strip()
            filtro_cat = (params.get("categoria_filtro") or "").strip()
            nuovo_prezzo = params.get("nuovo_prezzo")
            variazione_perc = params.get("variazione_percentuale")
            nuova_cat = (params.get("nuova_categoria") or "").strip()
            nuovo_nome = (params.get("nuovo_nome") or "").strip()

            cat_map = sync_canonical_categories(conn)

            target_cat_id = None
            if nuova_cat:
                target_cat_id = _resolve_canonical_cat_id(cat_map, nuova_cat, filtro_nome)

            matched_ids = []
            for p in snapshot["prodotti"]:
                if filtro_nome and filtro_nome.lower() not in (p.get("nome") or "").lower() and filtro_nome.lower() != str(p.get("codice") or "").lower():
                    continue
                if filtro_cat and filtro_cat.lower() not in (p.get("categoria_nome") or "").lower():
                    continue
                matched_ids.append(p)

            if not matched_ids:
                return {"ok": False, "error": "Nessun prodotto trovato con i criteri specificati."}

            count_mod = 0
            for p in matched_ids:
                pid = p["id"]
                if azione == "elimina":
                    cur.execute("UPDATE prodotti SET eliminato = TRUE WHERE id = %s", (pid,))
                    count_mod += 1
                else:
                    p_curr = parse_price_value(p.get("prezzo", 0))
                    p_new = p_curr
                    if nuovo_prezzo is not None and parse_price_value(nuovo_prezzo) > 0:
                        p_new = parse_price_value(nuovo_prezzo)
                    elif variazione_perc is not None:
                        perc_f = float(variazione_perc)
                        p_new = round(p_curr * (1.0 + perc_f / 100.0), 2)

                    name_final = nuovo_nome if (nuovo_nome and len(matched_ids) == 1) else p["nome"]
                    cat_final = target_cat_id if target_cat_id is not None else p.get("categoria_id")
                    cur.execute("""
                        UPDATE prodotti
                        SET nome = %s, categoria_id = %s, prezzo = %s
                        WHERE id = %s
                    """, (name_final, cat_final, p_new if p_new > 0 else p.get("prezzo"), pid))
                    count_mod += 1

            conn.commit()
            return {
                "ok": True,
                "message": f"✅ Ho aggiornato automaticamente **{count_mod} prodotti** nel catalogo!",
                "redirect_url": "/prodotti",
                "redirect_label": "📦 Vedi Catalogo Prodotti"
            }

    return {"ok": False, "error": f"Operazione '{op_type}' non riconosciuta."}


# ==============================================================================
# MOTORE DI RISPOSTA UNIVERSALE ALLE DOMANDE SUL SITO (Q&A + QUERY DB)
# ==============================================================================
MESI_ITALIANI_NUM = {
    "gennaio": 1, "gen": 1, "febbraio": 2, "feb": 2, "marzo": 3, "mar": 3,
    "aprile": 4, "apr": 4, "maggio": 5, "mag": 5, "giugno": 6, "giu": 6,
    "luglio": 7, "lug": 7, "agosto": 8, "ago": 8, "settembre": 9, "set": 9,
    "ottobre": 10, "ott": 10, "novembre": 11, "nov": 11, "dicembre": 12, "dic": 12,
}
MESI_NOMI_IT = {
    1: "Gennaio", 2: "Febbraio", 3: "Marzo", 4: "Aprile",
    5: "Maggio", 6: "Giugno", 7: "Luglio", 8: "Agosto",
    9: "Settembre", 10: "Ottobre", 11: "Novembre", 12: "Dicembre",
}


def _parse_any_date_py(raw) -> date | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    s = str(raw).strip()[:10]
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except Exception:
            pass
    return None


def _parse_delivery_days_str(raw_val) -> str:
    tokens = [t.strip().lower() for t in re.split(r"[,;/|\s]+", str(raw_val or "")) if t.strip()]
    labels = []
    for tok in tokens:
        if tok.isdigit() and int(tok) in GIORNI_SETTIMANA:
            labels.append(GIORNI_SETTIMANA[int(tok)])
        else:
            for k, v in GIORNI_DA_NOME.items():
                if tok.startswith(k[:3]) and GIORNI_SETTIMANA.get(v):
                    labels.append(GIORNI_SETTIMANA[v])
                    break
    return ", ".join(dict.fromkeys(labels)) or "Non assegnati"


def _extract_month_year_from_text(text: str, oggi: date) -> tuple[int | None, int | None]:
    q_low = (text or "").lower()
    mese = None
    anno = None
    m_yr = re.search(r"\b(202\d)\b", q_low)
    if m_yr:
        anno = int(m_yr.group(1))
    if "mese scorso" in q_low or "mese precedente" in q_low:
        m = oggi.month - 1 or 12
        y = oggi.year if oggi.month > 1 else oggi.year - 1
        return m, anno or y
    if "questo mese" in q_low or "mese corrente" in q_low:
        return oggi.month, anno or oggi.year
    for m_name, m_idx in MESI_ITALIANI_NUM.items():
        if re.search(r"\b" + re.escape(m_name) + r"\b", q_low):
            mese = m_idx
            if anno is None:
                anno = oggi.year if m_idx <= oggi.month else oggi.year - 1
            break
    return mese, anno


def query_gestionale_info(tipo: str, params: dict, snapshot: dict, history: list = None, page_context: dict = None) -> dict:
    """Motore universale di interrogazione read-only su tutte le tabelle del gestionale."""
    params = params or {}
    page_client_id = (page_context or {}).get("cliente_id")
    oggi = _parse_any_date_py(snapshot.get("oggi")) or date.today()
    query_txt = str(params.get("query") or params.get("testo") or "").strip()

    if tipo == "cliente_completo":
        cli_q = str(params.get("cliente_nome") or query_txt or "").strip()
        target = _fuzzy_find_client(cli_q, snapshot["clienti"], page_client_id=page_client_id, history=history)
        if not target:
            return {"ok": False, "tipo": tipo, "summary_markdown": "⚠️ Non ho trovato alcun cliente corrispondente nel gestionale.", "data": {}}
        cid = int(target["id"])
        with _GET_DB() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT p.id AS prodotto_id, p.codice, p.nome, cat.nome AS categoria_nome,
                       COALESCE(p.prezzo, 0) AS prezzo_catalogo,
                       cp.lavorato, cp.potenziale, cp.prezzo_attuale, cp.prezzo_offerta
                FROM clienti_prodotti cp
                JOIN prodotti p ON p.id = cp.prodotto_id
                LEFT JOIN categorie cat ON cat.id = p.categoria_id
                WHERE cp.cliente_id = %s AND COALESCE(p.eliminato, FALSE) = FALSE
                ORDER BY cp.lavorato DESC, cp.potenziale DESC, p.nome
            """, (cid,))
            cp_list = [dict(r) for r in cur.fetchall()]

            cur.execute("""
                SELECT mese, anno, SUM(COALESCE(totale, 0)) AS tot
                FROM fatturato
                WHERE cliente_id = %s
                GROUP BY anno, mese
                ORDER BY anno DESC, mese DESC
                LIMIT 12
            """, (cid,))
            fat_mesi = [dict(r) for r in cur.fetchall()]

            cur.execute("""
                SELECT settimana, anno, totale, note, data_inizio, data_fine
                FROM fatturato_settimanale
                WHERE cliente_id = %s
                ORDER BY anno DESC, settimana DESC, id DESC
                LIMIT 10
            """, (cid,))
            fat_sett = [dict(r) for r in cur.fetchall()]

            vis_cli = [v for v in snapshot["visite"] if int(v["cliente_id"]) == cid][:6]
            comp_cli = [c for c in snapshot["comparazioni"] if c.get("cliente_id") and int(c["cliente_id"]) == cid]

        lavorati = [r for r in cp_list if r.get("lavorato")]
        non_lavorati = [r for r in cp_list if not r.get("lavorato")]
        giro_lbl = GIORNI_SETTIMANA.get(int(target["giorno_visita_standard"]), "Non assegnato") if str(target.get("giorno_visita_standard") or "").isdigit() else "Non assegnato"
        consegne_lbl = _parse_delivery_days_str(target.get("giorni_consegna_standard"))
        fat_mesi_txt = ", ".join([f"**{MESI_NOMI_IT.get(int(f['mese']), f['mese'])} {f['anno']}**: € {float(f.get('tot') or 0):,.2f}" for f in fat_mesi[:6]]) or "Nessun dato mensile"
        ord_sett_txt = ", ".join([f"Sett. {o['settimana']}/{o['anno']}: € {float(o.get('totale') or 0):,.2f}" for o in fat_sett[:5]]) or "Nessun ordine registrato"
        lav_lines = "\n".join([
            f"- `{p.get('codice') or 'S/C'}` **{p['nome']}** → Offerta: **€ {parse_price_value(p.get('prezzo_offerta') or p.get('prezzo_catalogo')):.2f}**"
            + (f" (Pagava altrove: € {parse_price_value(p.get('prezzo_attuale')):.2f})" if parse_price_value(p.get("prezzo_attuale")) > 0 else "")
            for p in lavorati[:12]
        ]) or "- Nessun prodotto lavorato registrato."
        pot_lines = "\n".join([
            f"- `{p.get('codice') or 'S/C'}` **{p['nome']}** → Paga: **€ {parse_price_value(p.get('prezzo_attuale')):.2f}** | Ns listino: **€ {parse_price_value(p.get('prezzo_offerta') or p.get('prezzo_catalogo')):.2f}**"
            for p in non_lavorati[:10]
        ])
        vis_lines = ", ".join([f"{v['data_visita']} ({v.get('ora_visita') or '--:--'})" for v in vis_cli[:4]]) or "Nessuna visita"
        comp_lines = ", ".join([f"#{c['id']} (-{float(c.get('percentuale_risparmio') or 0):.1f}%, € {float(c.get('risparmio_anno') or 0):,.0f}/anno)" for c in comp_cli[:4]]) or "Nessuna comparazione"

        st_dyn = (target.get("stato_dinamico") or "inattivo").lower()
        st_lbl_map = {
            "attivo": "🟢 Attivo (ha acquistato questo mese)",
            "bloccato": "🔴 Bloccato (fermo dal mese prec., < 60 gg)",
            "inattivo": "⚪ Inattivo (nessun acquisto da 60+ gg)",
        }
        st_lbl = st_lbl_map.get(st_dyn, "⚪ Inattivo")
        last_dt_s = target.get("ultimo_acquisto") or ""
        gg_s = target.get("giorni_senza_acquisto")
        last_info = f" · Ultimo acquisto: `{last_dt_s}` ({gg_s} gg fa)" if last_dt_s else " · Nessun acquisto registrato"

        summary = (
            f"👤 **Scheda Completa: [{target['nome']}](/clienti/{cid})**\n"
            f"- **Stato**: {st_lbl}{last_info}\n"
            f"- **Zona**: {target.get('zona') or 'N/D'} | **Tel**: `{target.get('telefono') or 'N/D'}` | **Email**: `{target.get('email') or 'N/D'}`\n"
            f"- **Giro Visita**: {giro_lbl} ({target.get('ora_visita_standard') or '--:--'}) | **Consegne**: {consegne_lbl}\n"
            f"- **Fatturato Totale**: **€ {float(target.get('fatturato_totale') or 0):,.2f}**\n"
            f"- **Ultimi Mesi**: {fat_mesi_txt}\n"
            f"- **Ultimi Ordini Settimanali**: {ord_sett_txt}\n"
            f"- **Visite**: {vis_lines} | **Comparazioni**: {comp_lines}\n\n"
            f"**Prodotti Lavorati ({len(lavorati)})**:\n{lav_lines}"
            + (f"\n\n**Non Lavorati / Concorrenza ({len(non_lavorati)})**:\n{pot_lines}" if pot_lines else "")
        )
        return {"ok": True, "tipo": tipo, "summary_markdown": summary, "data": {"cliente": target, "lavorati_count": len(lavorati), "non_lavorati_count": len(non_lavorati), "fatturato_mesi": fat_mesi}}

    if tipo == "prodotto_completo":
        prod_q = str(params.get("prodotto_query") or query_txt or "").strip()
        hits = _fuzzy_find_products(prod_q, snapshot["prodotti"], limit=10)
        if not hits:
            return {"ok": False, "tipo": tipo, "summary_markdown": f"📦 Nessun prodotto trovato a catalogo per **\"{prod_q}\"**.", "data": {}}
        pids = [int(p["id"]) for p in hits]
        with _GET_DB() as conn:
            cur = conn.cursor()
            ph = ",".join(["%s"] * len(pids))
            cur.execute(f"""
                SELECT cp.prodotto_id, cp.cliente_id, c.nome AS cliente_nome, c.zona,
                       cp.lavorato, cp.potenziale, cp.prezzo_attuale, cp.prezzo_offerta
                FROM clienti_prodotti cp
                JOIN clienti c ON c.id = cp.cliente_id
                WHERE cp.prodotto_id IN ({ph})
                ORDER BY cp.lavorato DESC, c.nome
            """, tuple(pids))
            links = [dict(r) for r in cur.fetchall()]
            cur.execute(f"SELECT prodotto_id, scadenza, prezzo, quantita FROM promo_scadenze_prodotti WHERE prodotto_id IN ({ph})", tuple(pids))
            scad_map = {int(r["prodotto_id"]): dict(r) for r in cur.fetchall() if r.get("prodotto_id")}

        links_by_pid = {}
        for l in links:
            links_by_pid.setdefault(int(l["prodotto_id"]), []).append(l)

        blocks = []
        for p in hits[:8]:
            pid = int(p["id"])
            p_links = links_by_pid.get(pid, [])
            lav_cli = [x for x in p_links if x.get("lavorato")]
            non_lav_cli = [x for x in p_links if not x.get("lavorato")]
            sc = scad_map.get(pid)
            sc_note = f" · ⚠️ **In Scadenza ({sc.get('scadenza')})**: € {parse_price_value(sc.get('prezzo')):.2f} (Disp. {sc.get('quantita')})" if sc else ""
            lav_str = ", ".join([f"[{x['cliente_nome']}](/clienti/{x['cliente_id']})" + (f" (€{parse_price_value(x.get('prezzo_offerta') or x.get('prezzo_attuale')):.2f})" if parse_price_value(x.get('prezzo_offerta') or x.get('prezzo_attuale')) > 0 else "") for x in lav_cli[:8]]) or "Nessuno"
            pot_str = ", ".join([f"[{x['cliente_nome']}](/clienti/{x['cliente_id']}) (paga €{parse_price_value(x.get('prezzo_attuale')):.2f})" for x in non_lav_cli[:6] if parse_price_value(x.get("prezzo_attuale")) > 0])
            blocks.append(
                f"• `{p.get('codice') or 'S/C'}` **{p['nome']}** ({p.get('categoria_nome') or 'N/D'}) — **€ {parse_price_value(p.get('prezzo')):.2f}**{sc_note}\n"
                f"  - Lavorato da ({len(lav_cli)}): {lav_str}"
                + (f"\n  - Concorrenza nota ({len(non_lav_cli)}): {pot_str}" if pot_str else "")
            )
        return {"ok": True, "tipo": tipo, "summary_markdown": f"📦 **Dettaglio Prodotti trovati ({len(hits)})**:\n" + "\n".join(blocks), "data": {"prodotti": hits[:8]}}

    if tipo == "confronto_fatturato":
        cur_m, cur_y, cur_day = oggi.month, oggi.year, oggi.day
        prev_m = cur_m - 1 or 12
        prev_y = cur_y if cur_m > 1 else cur_y - 1
        prev_last_day = 28 if prev_m == 2 else (30 if prev_m in (4, 6, 9, 11) else 31)
        prev_cutoff = min(cur_day, prev_last_day)

        with _GET_DB() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT fs.cliente_id, c.nome AS cliente_nome, fs.totale, fs.data_inizio, fs.data_inserimento, fs.mese, fs.anno
                FROM fatturato_settimanale fs
                JOIN clienti c ON c.id = fs.cliente_id
                WHERE fs.anno >= %s
            """, (prev_y,))
            fs_rows = [dict(r) for r in cur.fetchall()]
            cur.execute("""
                SELECT f.cliente_id, c.nome AS cliente_nome, f.mese, f.anno, f.totale
                FROM fatturato f
                JOIN clienti c ON c.id = f.cliente_id
                WHERE (f.anno = %s AND f.mese = %s) OR (f.anno = %s AND f.mese = %s)
            """, (cur_y, cur_m, prev_y, prev_m))
            fm_rows = [dict(r) for r in cur.fetchall()]

        mtd_cur = 0.0
        mtd_prev = 0.0
        by_cli_cur = {}
        by_cli_prev = {}
        for r in fs_rows:
            tot = float(r.get("totale") or 0.0)
            if tot <= 0:
                continue
            dt = _parse_any_date_py(r.get("data_inizio") or r.get("data_inserimento"))
            if dt:
                if dt.year == cur_y and dt.month == cur_m and dt.day <= cur_day:
                    mtd_cur += tot
                    by_cli_cur[r["cliente_nome"]] = by_cli_cur.get(r["cliente_nome"], 0.0) + tot
                elif dt.year == prev_y and dt.month == prev_m and dt.day <= prev_cutoff:
                    mtd_prev += tot
                    by_cli_prev[r["cliente_nome"]] = by_cli_prev.get(r["cliente_nome"], 0.0) + tot

        mens_cur = sum(float(r.get("totale") or 0.0) for r in fm_rows if int(r["anno"]) == cur_y and int(r["mese"]) == cur_m)
        mens_prev = sum(float(r.get("totale") or 0.0) for r in fm_rows if int(r["anno"]) == prev_y and int(r["mese"]) == prev_m)
        use_cur = mtd_cur if (mtd_cur > 0 or mtd_prev > 0) else mens_cur
        use_prev = mtd_prev if (mtd_cur > 0 or mtd_prev > 0) else mens_prev
        diff = use_cur - use_prev
        pct = (diff / use_prev * 100.0) if use_prev > 0 else (100.0 if use_cur > 0 else 0.0)
        segno = "+" if diff >= 0 else ""

        deltas = []
        for cname in set(by_cli_cur) | set(by_cli_prev):
            d_c = by_cli_cur.get(cname, 0.0) - by_cli_prev.get(cname, 0.0)
            if abs(d_c) >= 1:
                deltas.append((d_c, cname, by_cli_cur.get(cname, 0.0), by_cli_prev.get(cname, 0.0)))
        deltas.sort(key=lambda x: x[0])
        in_calo = "\n".join([f"- **{n}**: € {c_v:,.2f} (era € {p_v:,.2f}, `{d_c:,.2f} €`)" for d_c, n, c_v, p_v in deltas[:5] if d_c < 0]) or "- Nessuno in calo rilevato"
        in_crescita = "\n".join([f"- **{n}**: € {c_v:,.2f} (era € {p_v:,.2f}, `+{d_c:,.2f} €`)" for d_c, n, c_v, p_v in reversed(deltas[-5:]) if d_c > 0]) or "- Nessuna variazione positiva"

        summary = (
            f"📊 **Confronto Fatturato: {MESI_NOMI_IT[cur_m]} 1-{cur_day} vs {MESI_NOMI_IT[prev_m]} 1-{prev_cutoff}**:\n"
            f"- **{MESI_NOMI_IT[cur_m]} (stesso periodo)**: **€ {use_cur:,.2f}**\n"
            f"- **{MESI_NOMI_IT[prev_m]} (stesso periodo)**: **€ {use_prev:,.2f}**\n"
            f"- **Differenza**: **{segno}€ {diff:,.2f}** (`{segno}{pct:.1f}%`)\n"
            f"- **Totale Chiuso Mese Precedente ({MESI_NOMI_IT[prev_m]})**: € {mens_prev:,.2f}\n\n"
            f"📈 **In Crescita**:\n{in_crescita}\n\n📉 **In Calo da Recuperare**:\n{in_calo}"
        )
        return {"ok": True, "tipo": tipo, "summary_markdown": summary, "data": {"cur": use_cur, "prev": use_prev, "diff": round(diff, 2), "pct": round(pct, 1)}}

    if tipo == "fatturato_periodo":
        mese_req, anno_req = _extract_month_year_from_text(query_txt, oggi)
        cli_filter = _fuzzy_find_client(params.get("cliente_nome") or query_txt, snapshot["clienti"], page_client_id=page_client_id, history=history)
        if mese_req:
            with _GET_DB() as conn:
                cur = conn.cursor()
                q_sql = """
                    SELECT f.cliente_id, c.nome AS cliente_nome, c.zona, SUM(COALESCE(f.totale, 0)) AS tot
                    FROM fatturato f
                    JOIN clienti c ON c.id = f.cliente_id
                    WHERE f.mese = %s AND f.anno = %s
                """
                q_args = [mese_req, anno_req or oggi.year]
                if cli_filter and any(w in (cli_filter["nome"].lower()) for w in re.findall(r"[a-zA-ZÀ-ÿ]{3,}", query_txt.lower())):
                    q_sql += " AND f.cliente_id = %s"
                    q_args.append(int(cli_filter["id"]))
                q_sql += " GROUP BY f.cliente_id, c.nome, c.zona ORDER BY tot DESC"
                cur.execute(q_sql, tuple(q_args))
                rows = [dict(r) for r in cur.fetchall()]
            tot_m = sum(float(r.get("tot") or 0.0) for r in rows)
            r_lines = "\n".join([f"- **[{r['cliente_nome']}](/clienti/{r['cliente_id']})** ({r.get('zona') or 'N/D'}): **€ {float(r.get('tot') or 0):,.2f}**" for r in rows[:15] if float(r.get("tot") or 0) > 0]) or "- Nessun fatturato registrato in questo mese."
            return {
                "ok": True,
                "tipo": tipo,
                "summary_markdown": f"💶 **Fatturato {MESI_NOMI_IT.get(mese_req, mese_req)} {anno_req or oggi.year}**: **€ {tot_m:,.2f}**\n\n{r_lines}",
                "data": {"mese": mese_req, "anno": anno_req, "totale": round(tot_m, 2), "dettaglio": rows[:15]},
            }
        tot_generale = sum(float(c.get("fatturato_totale") or 0) for c in snapshot["clienti"])
        top_clienti = sorted(snapshot["clienti"], key=lambda x: float(x.get("fatturato_totale") or 0), reverse=True)[:10]
        top_lines = "\n".join([f"- **[{c['nome']}](/clienti/{c['id']})** ({c.get('zona') or 'N/D'}): **€ {float(c.get('fatturato_totale') or 0):,.2f}**" for c in top_clienti if float(c.get("fatturato_totale") or 0) > 0]) or "- Nessun fatturato registrato."
        tot_sett = sum(float(o.get("totale") or 0) for o in snapshot["ordini_settimana"])
        return {
            "ok": True,
            "tipo": tipo,
            "summary_markdown": f"📊 **Riepilogo Fatturato Gestionale**:\n- **Fatturato Totale Complessivo**: **€ {tot_generale:,.2f}** su **{len(snapshot['clienti'])} clienti**\n- **Ordini Settimana #{snapshot['settimana_corrente']}**: **€ {tot_sett:,.2f}**\n\n🏆 **Top Clienti per Fatturato**:\n{top_lines}",
            "data": {"totale_generale": round(tot_generale, 2), "totale_settimana": round(tot_sett, 2)},
        }

    if tipo == "consegne_e_giri":
        q_low = query_txt.lower()
        target_dt = oggi + timedelta(days=1) if "domani" in q_low else oggi
        target_db_dow = None
        for g_k, g_num in GIORNI_DA_NOME.items():
            if len(g_k) >= 3 and re.search(r"\b" + re.escape(g_k), q_low):
                target_db_dow = g_num
                break
        if target_db_dow is None:
            # Python weekday Mon=0..Sun=6 -> DB Sun=0, Mon=1..Sat=6
            target_db_dow = (target_dt.weekday() + 1) % 7
        giorno_lbl = GIORNI_SETTIMANA.get(target_db_dow, "Giorno")

        consegne_cli = []
        visite_cli = []
        for c in snapshot["clienti"]:
            raw_dc = str(c.get("giorni_consegna_standard") or "").strip().lower()
            dc_toks = [t for t in re.split(r"[,;/|\s]+", raw_dc) if t]
            has_delivery = str(target_db_dow) in dc_toks or any(k in raw_dc for k, v in GIORNI_DA_NOME.items() if v == target_db_dow and len(k) >= 3)
            if has_delivery:
                consegne_cli.append(c)
            if str(c.get("giorno_visita_standard") or "") == str(target_db_dow):
                visite_cli.append(c)

        c_lines = "\n".join([f"- **[{c['nome']}](/clienti/{c['id']})** ({c.get('zona') or 'Zona N/D'}) · Tel: `{c.get('telefono') or 'N/D'}`" for c in consegne_cli]) or "- Nessuna consegna standard prevista."
        v_lines = "\n".join([f"- **[{c['nome']}](/clienti/{c['id']})** ({c.get('zona') or 'N/D'}) — Ore: `{c.get('ora_visita_standard') or 'N/D'}`" for c in visite_cli]) or "- Nessun cliente assegnato al giro."
        return {
            "ok": True,
            "tipo": tipo,
            "summary_markdown": f"🚚 **Consegne & Giro Visite di {giorno_lbl}**:\n\n**📦 Consegne / Scarichi ({len(consegne_cli)})**:\n{c_lines}\n\n**🗓️ Giro Visite Standard ({len(visite_cli)})**:\n{v_lines}",
            "data": {"giorno": giorno_lbl, "consegne": len(consegne_cli), "visite_giro": len(visite_cli)},
        }

    if tipo == "visite":
        q_low = query_txt.lower()
        target_str = resolve_natural_date(q_low) if any(k in q_low for k in ("oggi", "domani", "ieri", "luned", "marted", "mercoled", "gioved", "venerd", "sabat")) else None
        vis_list = [v for v in snapshot["visite"] if v.get("data_visita") == target_str] if target_str else snapshot["visite"][:15]
        lines = "\n".join([
            f"- **{v['data_visita']}** `{v.get('ora_visita') or '--:--'}` → **[{v['cliente_nome']}](/clienti/{v['cliente_id']})** ({'✅ Completata' if v.get('completata') else '⏳ Da fare'})"
            for v in vis_list
        ]) or "- Nessuna visita trovata per questo periodo."
        return {"ok": True, "tipo": tipo, "summary_markdown": f"📅 **Visite Commerciali** ({len(vis_list)}):\n{lines}", "data": {"visite": vis_list}}

    if tipo == "scadenze":
        with _GET_DB() as conn:
            cur = conn.cursor()
            cur.execute("SELECT codice, nome, prezzo, um, scadenza, quantita FROM promo_scadenze_prodotti ORDER BY id DESC LIMIT 40")
            sc_rows = [dict(r) for r in cur.fetchall()]
        if not sc_rows:
            return {"ok": True, "tipo": tipo, "summary_markdown": "⏳ Non ci sono prodotti in scadenza salvati al momento. Puoi caricarli nella sezione [Listini → Scadenze](/listini?tab=scadenze).", "data": {"scadenze": []}}
        lines = "\n".join([
            f"- `{r.get('codice') or 'S/C'}` **{r['nome']}** — € {parse_price_value(r.get('prezzo')):.2f}/{r.get('um') or 'PZ'} · Scad: `{r.get('scadenza') or 'N/D'}` · Disp: `{r.get('quantita') or 'Lim.'}`"
            for r in sc_rows[:20]
        ])
        return {"ok": True, "tipo": tipo, "summary_markdown": f"⏳ **Lista Scadenze Salvate ({len(sc_rows)})** — [Apri & Crea Volantino 4×4](/listini?tab=scadenze):\n{lines}", "data": {"scadenze": sc_rows[:20]}}

    if tipo == "volantini":
        items_v = []
        with _GET_DB() as conn:
            cur = conn.cursor()
            for v_tbl in ("volantino_beta", "volantini_beta"):
                try:
                    cur.execute(f"SELECT id, nome, tipo, creato_il FROM {v_tbl} ORDER BY id DESC LIMIT 20")
                    for r in cur.fetchall():
                        items_v.append({"id": r["id"], "nome": r["nome"], "tipo": r.get("tipo") or "volantino", "url": f"/beta-volantino/{r['id']}", "creato_il": str(r.get("creato_il") or "")[:10]})
                    break
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
            try:
                cur.execute("SELECT id, titolo, stile, creato_il FROM volantini_3_ai ORDER BY id DESC LIMIT 10")
                for r in cur.fetchall():
                    items_v.append({"id": r["id"], "nome": f"{r['titolo']} (3.0 AI)", "tipo": "ai3", "url": f"/volantini-3?id={r['id']}", "creato_il": str(r.get("creato_il") or "")[:10]})
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
        lines = "\n".join([f"- **{v['nome']}** (`{v['tipo']}`) — [Apri Editor]({v['url']})" for v in items_v[:15]]) or "- Nessun volantino salvato."
        return {"ok": True, "tipo": tipo, "summary_markdown": f"🎨 **Volantini Salvati ({len(items_v)})**:\n{lines}", "data": {"volantini": items_v[:15]}}

    if tipo == "comparatori":
        comp_list = snapshot.get("comparazioni") or []
        c_lines = "\n".join([
            f"- **#{c['id']} {c.get('titolo') or 'Proposta'}** ({c.get('cliente_nome') or 'Cliente'}) → Risparmio: **€ {float(c.get('risparmio_anno') or 0):,.2f}/anno** (`-{float(c.get('percentuale_risparmio') or 0):.1f}%`) — [Apri](/comparatore?id={c['id']})"
            for c in comp_list[:15]
        ]) or "- Nessun preventivo salvato nel comparatore."
        return {"ok": True, "tipo": tipo, "summary_markdown": f"⚖️ **Preventivi nel Comparatore Offerte ({len(comp_list)})**:\n{c_lines}", "data": {"comparazioni": comp_list[:15]}}

    if tipo == "clienti_per_zona":
        q_low = query_txt.lower()
        matched_zone = next((z for z in snapshot.get("zone") or [] if z.lower() in q_low), "")
        if matched_zone:
            cli_z = [c for c in snapshot["clienti"] if (c.get("zona") or "").lower() == matched_zone.lower()]
            lines = "\n".join([f"- **[{c['nome']}](/clienti/{c['id']})** · Tel: `{c.get('telefono') or 'N/D'}` · Fatturato: € {float(c.get('fatturato_totale') or 0):,.2f}" for c in cli_z])
            return {"ok": True, "tipo": tipo, "summary_markdown": f"📍 **Clienti Zona {matched_zone} ({len(cli_z)})**:\n{lines}", "data": {"zona": matched_zone, "clienti": cli_z}}
        by_z = {}
        for c in snapshot["clienti"]:
            z = (c.get("zona") or "Senza Zona").strip()
            by_z.setdefault(z, []).append(c)
        lines = "\n".join([f"- **{z}**: {len(cs)} clienti (Totale fatturato € {sum(float(x.get('fatturato_totale') or 0) for x in cs):,.2f})" for z, cs in sorted(by_z.items())])
        return {"ok": True, "tipo": tipo, "summary_markdown": f"🗺️ **Riepilogo Clienti per Zona ({len(by_z)} zone)**:\n{lines}", "data": {"zone": list(by_z.keys())}}

    if tipo == "clienti_concorrenza_prezzo":
        with _GET_DB() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT c.id AS cliente_id, c.nome AS cliente_nome, p.codice, p.nome AS prodotto_nome,
                       cp.prezzo_attuale, COALESCE(NULLIF(cp.prezzo_offerta, 0), p.prezzo, 0) AS nostro_prezzo
                FROM clienti_prodotti cp
                JOIN clienti c ON c.id = cp.cliente_id
                JOIN prodotti p ON p.id = cp.prodotto_id
                WHERE COALESCE(cp.lavorato, 0) = 0 AND COALESCE(cp.prezzo_attuale, 0) > 0 AND COALESCE(p.eliminato, FALSE) = FALSE
                ORDER BY c.nome, p.nome
                LIMIT 35
            """)
            rows = [dict(r) for r in cur.fetchall()]
        lines = "\n".join([
            f"- **[{r['cliente_nome']}](/clienti/{r['cliente_id']})** — `{r.get('codice') or 'S/C'}` **{r['prodotto_nome']}**: paga **€ {float(r['prezzo_attuale']):.2f}** vs ns **€ {float(r['nostro_prezzo']):.2f}**"
            for r in rows[:20]
        ]) or "- Nessun prezzo concorrenza registrato sui prodotti non lavorati."
        return {
            "ok": True,
            "tipo": tipo,
            "summary_markdown": f"📉 **Clienti Non Lavorati con Prezzo Concorrenza Noto ({len(rows)})**\nPuoi caricare un PDF variazioni nella sezione [Listini → Variazione Prezzi](/listini?tab=variazioni):\n{lines}",
            "data": {"rows": rows[:20]},
        }

    if tipo == "statistiche_generali":
        q_low = query_txt.lower()
        prods = snapshot["prodotti"]
        attivi_cli = [c for c in snapshot["clienti"] if c.get("stato_dinamico") == "attivo"]
        bloccati_cli = [c for c in snapshot["clienti"] if c.get("stato_dinamico") == "bloccato"]
        inattivi_cli = [c for c in snapshot["clienti"] if c.get("stato_dinamico") == "inattivo"]

        if "bloccat" in q_low:
            b_lines = "\n".join([
                f"- **[{c['nome']}](/clienti/{c['id']})** ({c.get('zona') or 'N/D'}) — Ultimo acquisto: `{c.get('ultimo_acquisto') or 'N/D'}` ({c.get('giorni_senza_acquisto')} gg fa)"
                for c in bloccati_cli[:25]
            ]) or "- Ottimo! Nessun cliente in stato **Bloccato** al momento."
            return {
                "ok": True,
                "tipo": tipo,
                "summary_markdown": f"🔴 **Clienti Bloccati ({len(bloccati_cli)})** (fermi dal mese precedente, < 60 giorni):\n{b_lines}",
                "data": {"bloccati": len(bloccati_cli), "attivi": len(attivi_cli), "inattivi": len(inattivi_cli)},
            }
        if "inattiv" in q_low:
            i_lines = "\n".join([
                f"- **[{c['nome']}](/clienti/{c['id']})** ({c.get('zona') or 'N/D'}) — " + (f"Ultimo acquisto: `{c['ultimo_acquisto']}` ({c.get('giorni_senza_acquisto')} gg fa)" if c.get("ultimo_acquisto") else "Mai acquistato")
                for c in inattivi_cli[:25]
            ]) or "- Nessun cliente in stato **Inattivo**."
            return {
                "ok": True,
                "tipo": tipo,
                "summary_markdown": f"⚪ **Clienti Inattivi ({len(inattivi_cli)})** (nessun acquisto da 60+ giorni):\n{i_lines}",
                "data": {"bloccati": len(bloccati_cli), "attivi": len(attivi_cli), "inattivi": len(inattivi_cli)},
            }
        if "client" in q_low and "attiv" in q_low and "miglior" not in q_low and "top" not in q_low:
            a_lines = "\n".join([
                f"- **[{c['nome']}](/clienti/{c['id']})** ({c.get('zona') or 'N/D'}) — Ultimo acquisto: `{c.get('ultimo_acquisto') or 'Questo mese'}` · Totale: **€ {float(c.get('fatturato_totale') or 0):,.2f}**"
                for c in attivi_cli[:25]
            ]) or "- Nessun cliente ha ancora acquistato nel mese corrente."
            return {
                "ok": True,
                "tipo": tipo,
                "summary_markdown": f"🟢 **Clienti Attivi nel Mese Corrente ({len(attivi_cli)})** (su {len(snapshot['clienti'])} totali · 🔴 Bloccati: {len(bloccati_cli)} · ⚪ Inattivi: {len(inattivi_cli)}):\n{a_lines}",
                "data": {"attivi": len(attivi_cli), "bloccati": len(bloccati_cli), "inattivi": len(inattivi_cli)},
            }

        if any(k in q_low for k in ("più costoso", "piu costoso", "più caro", "piu caro", "prezzo massimo", "costano di più")):
            top_p = sorted([p for p in prods if parse_price_value(p.get("prezzo")) > 0], key=lambda x: -parse_price_value(x.get("prezzo")))[:10]
            lines = "\n".join([f"- `{p.get('codice') or 'S/C'}` **{p['nome']}** ({p.get('categoria_nome') or 'N/D'}) — **€ {parse_price_value(p.get('prezzo')):.2f}**" for p in top_p])
            return {"ok": True, "tipo": tipo, "summary_markdown": f"💎 **Prodotti più Costosi a Catalogo**:\n{lines}", "data": {"prodotti": top_p}}
        if any(k in q_low for k in ("meno caro", "più economico", "piu economico", "costa meno", "prezzo minimo")):
            low_p = sorted([p for p in prods if parse_price_value(p.get("prezzo")) > 0], key=lambda x: parse_price_value(x.get("prezzo")))[:10]
            lines = "\n".join([f"- `{p.get('codice') or 'S/C'}` **{p['nome']}** ({p.get('categoria_nome') or 'N/D'}) — **€ {parse_price_value(p.get('prezzo')):.2f}**" for p in low_p])
            return {"ok": True, "tipo": tipo, "summary_markdown": f"🏷️ **Prodotti più Economici a Catalogo**:\n{lines}", "data": {"prodotti": low_p}}
        tot_fat = sum(float(c.get("fatturato_totale") or 0) for c in snapshot["clienti"])
        tot_sett = sum(float(o.get("totale") or 0) for o in snapshot["ordini_settimana"])
        return {
            "ok": True,
            "tipo": tipo,
            "summary_markdown": (
                f"📋 **Quadro Completo del Gestionale HoReCa**:\n"
                f"- 👥 **Clienti**: **{len(snapshot['clienti'])}** in **{len(snapshot.get('zone') or [])}** zone "
                f"(🟢 Attivi mese: **{len(attivi_cli)}** · 🔴 Bloccati < 60gg: **{len(bloccati_cli)}** · ⚪ Inattivi 60+gg: **{len(inattivi_cli)}**)\n"
                f"- 📦 **Prodotti a catalogo**: **{len(prods)}** ({len(snapshot['prodotti_senza_categoria'])} senza categoria) in **{len(snapshot['categorie'])}** categorie\n"
                f"- 💶 **Fatturato Totale**: **€ {tot_fat:,.2f}** · **Ordini Settimana #{snapshot['settimana_corrente']}**: **€ {tot_sett:,.2f}**\n"
                f"- ⏳ **Prodotti in scadenza**: **{snapshot.get('scadenze_count', 0)}** · 🎨 **Volantini**: **{snapshot.get('volantini_count', 0)}** · ⚖️ **Comparatori**: **{len(snapshot['comparazioni'])}**"
            ),
            "data": {
                "totale_clienti": len(snapshot["clienti"]),
                "clienti_attivi": len(attivi_cli),
                "clienti_bloccati": len(bloccati_cli),
                "clienti_inattivi": len(inattivi_cli),
                "totale_prodotti": len(prods),
                "fatturato_totale": round(tot_fat, 2),
            },
        }

    # ricerca_libera (default universale su tutto il gestionale)
    kws = [w for w in re.findall(r"[a-zA-ZÀ-ÿ0-9]{3,}", query_txt.lower()) if w not in _CLIENT_NOISE_WORDS]
    cli_hits = [c for c in snapshot["clienti"] if any(k in (c.get("nome") or "").lower() or k in (c.get("zona") or "").lower() or k in (c.get("telefono") or "").lower() for k in kws)][:8]
    prod_hits = _fuzzy_find_products(query_txt, snapshot["prodotti"], limit=8)
    pdf_ord_hits = []
    if kws:
        try:
            like_pat = f"%{kws[0]}%"
            with _GET_DB() as conn:
                cur = conn.cursor()
                cur.execute("""
                    SELECT a.codice_pdf, a.nome_pdf, a.prezzo_pdf, a.quantita, c.id AS cliente_id, c.nome AS cliente_nome
                    FROM acquisti_settimanali_dettaglio a
                    JOIN clienti c ON c.id = a.cliente_id
                    WHERE LOWER(COALESCE(a.nome_pdf, '')) LIKE %s OR LOWER(COALESCE(a.codice_pdf, '')) LIKE %s
                    ORDER BY a.id DESC LIMIT 8
                """, (like_pat, like_pat))
                pdf_ord_hits = [dict(r) for r in cur.fetchall()]
        except Exception:
            pass

    if cli_hits or prod_hits or pdf_ord_hits:
        parts = [f"🔎 **Risultati trovati nel gestionale per «{query_txt}»**:"]
        if cli_hits:
            parts.append("**👥 Clienti**:\n" + "\n".join([f"- **[{c['nome']}](/clienti/{c['id']})** ({c.get('zona') or 'N/D'}) — Tel `{c.get('telefono') or 'N/D'}`" for c in cli_hits]))
        if prod_hits:
            parts.append("**📦 Prodotti**:\n" + "\n".join([f"- `{p.get('codice') or 'S/C'}` **{p['nome']}** ({p.get('categoria_nome') or 'N/D'}) — **€ {parse_price_value(p.get('prezzo')):.2f}**" for p in prod_hits]))
        if pdf_ord_hits:
            parts.append("**📥 Negli Ordini PDF**:\n" + "\n".join([f"- **{o['nome_pdf']}** (€ {parse_price_value(o.get('prezzo_pdf')):.2f}) → [{o['cliente_nome']}](/clienti/{o['cliente_id']})" for o in pdf_ord_hits]))
        return {"ok": True, "tipo": "ricerca_libera", "summary_markdown": "\n\n".join(parts), "data": {"clienti": len(cli_hits), "prodotti": len(prod_hits), "ordini": len(pdf_ord_hits)}}

    return query_gestionale_info("statistiche_generali", params, snapshot, history=history, page_context=page_context)


def answer_universal_site_question(question: str, snapshot: dict, history: list = None, page_context: dict = None) -> str:
    """Risponde a qualsiasi domanda su clienti, fatturato, confronti, consegne, visite, prodotti, scadenze, volantini, listini e concorrenza."""
    q = (question or "").strip()
    q_low = q.lower()
    page_client_id = (page_context or {}).get("cliente_id")

    # 1. Prezzi concorrenza / "chi paga meno"
    if any(k in q_low for k in ("pagano meno", "paga meno", "concorrenz", "prezzo attuale", "avvicin", "variazion")):
        return query_gestionale_info("clienti_concorrenza_prezzo", {"query": q}, snapshot, history=history, page_context=page_context)["summary_markdown"]

    # 2. Confronto fatturato vs mese precedente
    if any(k in q_low for k in ("mese scorso", "mese precedente", "stesso periodo", "rispetto al mese", "andamento fatturato", "confronto fatturato")):
        return query_gestionale_info("confronto_fatturato", {"query": q}, snapshot, history=history, page_context=page_context)["summary_markdown"]

    # 2b. Stato clienti globale (solo se la domanda riguarda l'elenco/conteggio generale, non un cliente specifico)
    cli_hit = _fuzzy_find_client(q, snapshot["clienti"], page_client_id=page_client_id, history=history)
    if any(k in q_low for k in ("bloccat", "inattiv")) or ("client" in q_low and "attiv" in q_low):
        if not cli_hit or any(k in q_low for k in ("elenco", "lista", "quali ", "quant", "tutti i ")):
            return query_gestionale_info("statistiche_generali", {"query": q}, snapshot, history=history, page_context=page_context)["summary_markdown"]

    # 3. Domanda mirata a un cliente specifico (anche via cognome/nome parziale o history)
    if cli_hit and not any(k in q_low for k in ("elenco clienti", "lista clienti", "tutti i clienti", "top clienti", "migliori clienti")):
        return query_gestionale_info("cliente_completo", {"cliente_nome": cli_hit["nome"], "query": q}, snapshot, history=history, page_context=page_context)["summary_markdown"]

    # 4. Fatturato / top clienti / mese specifico
    if any(k in q_low for k in ("fatturat", "incass", "migliori clienti", "top clienti", "quanto abbiamo fatto", "vendite")) or any(
        re.search(r"\b" + re.escape(m) + r"\b", q_low) for m in MESI_ITALIANI_NUM
    ):
        return query_gestionale_info("fatturato_periodo", {"query": q}, snapshot, history=history, page_context=page_context)["summary_markdown"]

    # 5. Consegne & giri
    if any(k in q_low for k in ("consegn", "scaric", "giro", "chi ordina domani", "domani ordina")):
        return query_gestionale_info("consegne_e_giri", {"query": q}, snapshot, history=history, page_context=page_context)["summary_markdown"]

    # 6. Visite
    if any(k in q_low for k in ("visit", "appuntament", "chi devo vedere", "programma")):
        return query_gestionale_info("visite", {"query": q}, snapshot, history=history, page_context=page_context)["summary_markdown"]

    # 7. Ordini settimana / chi manca
    if any(k in q_low for k in ("ordin", "chi manca")):
        ordinati_ids = {o["cliente_id"] for o in snapshot["ordini_settimana"] if float(o.get("totale") or 0) > 0}
        tot_sett = sum(float(o.get("totale") or 0) for o in snapshot["ordini_settimana"])
        mancanti = [c for c in snapshot["clienti"] if c["id"] not in ordinati_ids and c.get("stato_dinamico") != "inattivo"][:12]
        ord_lines = "\n".join([f"- **[{o['cliente_nome']}](/clienti/{o['cliente_id']})**: **€ {float(o.get('totale') or 0):,.2f}**" for o in snapshot["ordini_settimana"] if float(o.get("totale") or 0) > 0]) or "- Nessun ordine registrato per questa settimana."
        manc_lines = ", ".join([f"**[{c['nome']}](/clienti/{c['id']})**" for c in mancanti]) or "Nessuno"
        return (
            f"🚚 **Ordini Settimana #{snapshot['settimana_corrente']}** ({snapshot['lunedi_corrente']} → {snapshot['domenica_corrente']}):\n"
            f"- **Totale Confermato**: **€ {tot_sett:,.2f}** ({len(ordinati_ids)} clienti hanno ordinato)\n"
            f"{ord_lines}\n\n"
            f"⏳ **Clienti che non hanno ancora ordinato**: {manc_lines}"
        )

    # 8. Scadenze, Volantini, Comparatori
    if "scadenz" in q_low:
        return query_gestionale_info("scadenze", {"query": q}, snapshot, history=history, page_context=page_context)["summary_markdown"]
    if any(k in q_low for k in ("volantin", "locandin", "promo pesce", "promo mensil")):
        return query_gestionale_info("volantini", {"query": q}, snapshot, history=history, page_context=page_context)["summary_markdown"]
    if any(k in q_low for k in ("preventiv", "comparat", "propost", "risparm")):
        return query_gestionale_info("comparatori", {"query": q}, snapshot, history=history, page_context=page_context)["summary_markdown"]

    # 9. Zone
    if "zona" in q_low or "zone" in q_low or any(z.lower() in q_low for z in snapshot.get("zone") or []):
        return query_gestionale_info("clienti_per_zona", {"query": q}, snapshot, history=history, page_context=page_context)["summary_markdown"]

    # 10. Categorie / Prodotti / Prezzi
    for cat in snapshot["categorie_nomi"]:
        if cat.lower() in q_low:
            prods_c = [p for p in snapshot["prodotti"] if (p.get("categoria_nome") or "").lower() == cat.lower()]
            lines_c = "\n".join([f"- `{p.get('codice') or 'S/C'}` **{p['nome']}** — **€ {parse_price_value(p.get('prezzo')):.2f}**" for p in prods_c[:20]]) or "- Nessun prodotto in questa categoria."
            return f"🏷️ **Categoria {cat}** (**{len(prods_c)} prodotti**):\n{lines_c}"

    if any(k in q_low for k in ("più costoso", "piu costoso", "più caro", "piu caro", "meno caro", "più economico", "piu economico", "costa meno", "statistich")):
        return query_gestionale_info("statistiche_generali", {"query": q}, snapshot, history=history, page_context=page_context)["summary_markdown"]

    prod_hits = _fuzzy_find_products(q, snapshot["prodotti"], limit=6)
    if prod_hits:
        return query_gestionale_info("prodotto_completo", {"prodotto_query": q}, snapshot, history=history, page_context=page_context)["summary_markdown"]

    if any(k in q_low for k in ("elenco clienti", "lista clienti", "quali clienti", "tutti i clienti")):
        c_lines = "\n".join([f"- **[{c['nome']}](/clienti/{c['id']})** ({c.get('zona') or 'Zona N/D'}) — Fatturato: **€ {float(c.get('fatturato_totale') or 0):,.2f}**" for c in snapshot["clienti"][:25]])
        return f"👥 **Elenco Clienti in Anagrafica ({len(snapshot['clienti'])})**:\n{c_lines}"

    return query_gestionale_info("ricerca_libera", {"query": q}, snapshot, history=history, page_context=page_context)["summary_markdown"]


# ==============================================================================
# DEFINIZIONE TOOLS OPENAI GPT-4o (COPERTURA TOTALE DEL SITO)
# ==============================================================================
OPENAI_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "prepare_catalog_import",
            "description": "Carica o aggiorna prodotti nel catalogo aziendale e assegna loro una categoria.",
            "parameters": {
                "type": "object",
                "properties": {
                    "spiegazione": {"type": "string"},
                    "prodotti": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "codice": {"type": "string"},
                                "nome": {"type": "string"},
                                "prezzo": {"type": "number"},
                                "um": {"type": "string"},
                                "categoria": {"type": "string"}
                            },
                            "required": ["nome", "categoria"]
                        }
                    }
                },
                "required": ["spiegazione", "prodotti"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_auto_categorize",
            "description": "Auto-categorizza i prodotti attualmente senza categoria nel database.",
            "parameters": {
                "type": "object",
                "properties": {
                    "spiegazione": {"type": "string"},
                    "assegnazioni": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "integer"},
                                "codice": {"type": "string"},
                                "nome": {"type": "string"},
                                "categoria": {"type": "string"}
                            },
                            "required": ["id", "nome", "categoria"]
                        }
                    }
                },
                "required": ["spiegazione"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_client_products_assignment",
            "description": "Inserisce o aggiorna prodotti nel listino di uno specifico cliente.",
            "parameters": {
                "type": "object",
                "properties": {
                    "spiegazione": {"type": "string"},
                    "cliente_nome": {"type": "string"},
                    "categoria_da_copiare": {"type": "string"},
                    "prodotti": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "codice": {"type": "string"},
                                "nome": {"type": "string"},
                                "prezzo": {"type": "number"},
                                "prezzo_offerta": {"type": "number"},
                                "um": {"type": "string"},
                                "categoria": {"type": "string"},
                                "potenziale": {"type": "boolean"}
                            },
                            "required": ["nome"]
                        }
                    }
                },
                "required": ["spiegazione"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_flyer_creation",
            "description": "Crea rapidamente un volantino promozionale (Volantino Beta) con una lista di prodotti o da una categoria/cliente.",
            "parameters": {
                "type": "object",
                "properties": {
                    "spiegazione": {"type": "string"},
                    "titolo_volantino": {"type": "string"},
                    "tema": {"type": "string", "enum": ["promo_mensile", "carne", "pesce", "volantino"]},
                    "cols": {"type": "integer"},
                    "rows": {"type": "integer"},
                    "categoria_filtro": {"type": "string"},
                    "cliente_filtro": {"type": "string"},
                    "prodotti": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "codice": {"type": "string"},
                                "nome": {"type": "string"},
                                "prezzo": {"type": "number"},
                                "um": {"type": "string"},
                                "categoria": {"type": "string"}
                            },
                            "required": ["nome"]
                        }
                    }
                },
                "required": ["spiegazione", "titolo_volantino"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "search_clients_for_product",
            "description": "Cerca quali clienti lavorano un singolo prodotto specifico e quali clienti lavorano prodotti simili.",
            "parameters": {
                "type": "object",
                "properties": {
                    "spiegazione": {"type": "string"},
                    "prodotto_cercato": {"type": "string"}
                },
                "required": ["prodotto_cercato"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "manage_client",
            "description": "Crea un nuovo cliente, oppure modifica/sistema i dati di un cliente esistente (nome, zona, telefono, email, giorno giro visita standard Lunedì-Sabato, ora visita, giorni consegna).",
            "parameters": {
                "type": "object",
                "properties": {
                    "azione": {"type": "string", "enum": ["crea", "aggiorna", "elimina"]},
                    "cliente_nome": {"type": "string"},
                    "nuovo_nome": {"type": "string"},
                    "zona": {"type": "string"},
                    "telefono": {"type": "string"},
                    "email": {"type": "string"},
                    "giorno_visita": {"type": "string", "description": "Es. Lunedì, Martedì, Mercoledì, Giovedì, Venerdì, Sabato o numero 1..6"},
                    "ora_visita": {"type": "string", "description": "Es. 10:30"},
                    "giorni_consegna": {"type": "string", "description": "Es. Martedì, Venerdì"}
                },
                "required": ["cliente_nome"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "manage_visita",
            "description": "Pianifica, aggiorna, segna come completata o elimina una visita commerciale per un cliente.",
            "parameters": {
                "type": "object",
                "properties": {
                    "azione": {"type": "string", "enum": ["pianifica", "completa", "elimina"]},
                    "cliente_nome": {"type": "string"},
                    "data": {"type": "string", "description": "Es. 'oggi', 'domani', 'martedì', o 'YYYY-MM-DD'"},
                    "ora": {"type": "string", "description": "Es. '15:00'"},
                    "note": {"type": "string"},
                    "completata": {"type": "boolean"}
                },
                "required": ["cliente_nome"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "manage_ordine_fatturato",
            "description": "Registra o aggiorna un ordine settimanale o il fatturato mensile di un cliente.",
            "parameters": {
                "type": "object",
                "properties": {
                    "cliente_nome": {"type": "string"},
                    "importo": {"type": "number"},
                    "tipo": {"type": "string", "enum": ["ordine_settimanale", "fatturato_mensile"]},
                    "mese": {"type": "integer"},
                    "anno": {"type": "integer"},
                    "note": {"type": "string"}
                },
                "required": ["cliente_nome", "importo"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "manage_comparatore",
            "description": "Crea un preventivo comparativo nel Comparatore Offerte per un cliente con righe prodotto (supportando volume in kg o pz, prezzo attuale e nostro prezzo).",
            "parameters": {
                "type": "object",
                "properties": {
                    "cliente_nome": {"type": "string"},
                    "titolo": {"type": "string"},
                    "prodotti": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "nome": {"type": "string"},
                                "codice": {"type": "string"},
                                "volume": {"type": "number"},
                                "um": {"type": "string", "enum": ["kg", "pz"]},
                                "prezzo_attuale": {"type": "number"},
                                "prezzo_nostro": {"type": "number"}
                            },
                            "required": ["nome", "prezzo_nostro"]
                        }
                    }
                },
                "required": ["cliente_nome", "prodotti"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "manage_catalog_and_prices",
            "description": "Sistema automaticamente prodotti a catalogo: modifica prezzi (fissi o in percentuale es. +5%, -10%), sposta di categoria, rinomina o elimina prodotti.",
            "parameters": {
                "type": "object",
                "properties": {
                    "azione": {"type": "string", "enum": ["aggiorna_prezzo", "sposta_categoria", "rinomina", "elimina"]},
                    "prodotto_filtro": {"type": "string", "description": "Nome o codice del prodotto (vuoto se si applica a tutta una categoria)."},
                    "categoria_filtro": {"type": "string", "description": "Nome categoria su cui applicare la modifica in blocco."},
                    "nuovo_prezzo": {"type": "number"},
                    "variazione_percentuale": {"type": "number", "description": "Es. 5 per +5%, -10 per -10%"},
                    "nuova_categoria": {"type": "string"},
                    "nuovo_nome": {"type": "string"}
                }
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "process_daily_order",
            "description": "Carica e registra un ordine giornaliero di un cliente (da PDF allegato o testo), segna i prodotti come lavorati dal cliente, aggiorna il fatturato e segnala i prodotti abituali dimenticati con messaggio WhatsApp.",
            "parameters": {
                "type": "object",
                "properties": {
                    "cliente_nome": {"type": "string", "description": "Nome del cliente (se non specificato viene rilevato dal PDF/testo)."},
                    "data_ordine": {"type": "string", "description": "Data ordine (es. 'oggi' o YYYY-MM-DD)."},
                    "testo_ordine": {"type": "string", "description": "Righe dell'ordine se incollate nel messaggio."},
                    "importo_totale": {"type": "number", "description": "Importo totale se indicato esplicitamente."}
                }
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "match_daily_fish",
            "description": "Analizza la lista del pesce locale / offerta giornaliera ittico, trova tutti i clienti che lavorano quei prodotti o specie ittiche e prepara il messaggio WhatsApp preimpostato per ciascun cliente.",
            "parameters": {
                "type": "object",
                "properties": {
                    "lista_pesce": {"type": "string", "description": "Testo con i prodotti ittici del giorno e relativi prezzi."}
                }
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "match_scadenze",
            "description": "Analizza la lista scadenze (con quantità disponibile e data di scadenza), trova i clienti che lavorano quei prodotti e prepara per ciascuno il messaggio WhatsApp personalizzato e il volantino veloce scadenze.",
            "parameters": {
                "type": "object",
                "properties": {
                    "lista_scadenze": {"type": "string", "description": "Testo della lista scadenze se incollato dall'utente."},
                    "usa_scadenze_salvate": {"type": "boolean", "description": "True se l'utente chiede di usare la lista scadenze già caricata a sistema."}
                }
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "revenue_opportunities",
            "description": "Individua subito le opportunità per aumentare il fatturato sui clienti (chi non ha ancora ordinato in settimana, prodotti abituali da proporre) con messaggi WhatsApp pronti.",
            "parameters": {
                "type": "object",
                "properties": {}
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "query_gestionale_info",
            "description": "Interroga qualsiasi dato dal database del gestionale per rispondere a domande su clienti, fatturato mensile o annuale, confronto vs mese precedente, consegne, visite, prodotti, prezzi concorrenza, scadenze, volantini, comparatori, zone o ricerca libera.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tipo": {
                        "type": "string",
                        "enum": [
                            "cliente_completo",
                            "prodotto_completo",
                            "fatturato_periodo",
                            "confronto_fatturato",
                            "consegne_e_giri",
                            "visite",
                            "scadenze",
                            "volantini",
                            "comparatori",
                            "clienti_per_zona",
                            "clienti_concorrenza_prezzo",
                            "statistiche_generali",
                            "ricerca_libera"
                        ]
                    },
                    "cliente_nome": {"type": "string"},
                    "prodotto_query": {"type": "string"},
                    "query": {"type": "string", "description": "Domanda o parola chiave completa dell'utente."}
                },
                "required": ["tipo"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "analyze_price_variations",
            "description": "Analizza una lista o PDF di variazioni prezzi (con percentuali es. -10%) e confronta i nuovi prezzi con i clienti che non comprano il prodotto perché pagano meno altrove.",
            "parameters": {
                "type": "object",
                "properties": {
                    "raw_text": {"type": "string"},
                    "soglia_pct": {"type": "number", "description": "Soglia percentuale massima per considerare il prezzo molto vicino (default 10)."}
                }
            }
        }
    }
]


def _sanitize_chat_history(history: list = None) -> list:
    cleaned = []
    if not isinstance(history, list):
        return cleaned
    for turn in history[-8:]:
        if not isinstance(turn, dict):
            continue
        role = str(turn.get("role") or "").strip().lower()
        if role not in ("user", "assistant"):
            continue
        content = str(turn.get("content") or "").strip()
        if content:
            cleaned.append({"role": role, "content": content[:1200]})
    return cleaned


def call_openai_agent(user_message: str, page_context: dict, snapshot: dict, uploaded_products: list, uploaded_raw_text: str, history: list = None):
    api_key, model = get_openai_config()
    if not api_key:
        return None, "missing_key"

    cat_list_str = ", ".join(snapshot["categorie_nomi"]) or "Nessuna categoria"
    zone_list_str = ", ".join(snapshot.get("zone") or []) or "Nessuna"
    clienti_summary = [
        {
            "id": c["id"],
            "nome": c["nome"],
            "zona": c.get("zona"),
            "tel": c.get("telefono"),
            "fatturato": c.get("fatturato_totale"),
            "giro": GIORNI_SETTIMANA.get(int(c["giorno_visita_standard"]), "") if str(c.get("giorno_visita_standard") or "").isdigit() else "",
            "ora": c.get("ora_visita_standard")
        }
        for c in snapshot["clienti"][:80]
    ]
    catalogo_sample = [
        {"id": p["id"], "codice": p["codice"], "nome": p["nome"], "prezzo": p.get("prezzo"), "categoria": p.get("categoria_nome")}
        for p in snapshot["prodotti"][:140]
    ]

    system_prompt = f"""Sei il Super-Agente Operativo AI con pieno controllo sul Gestionale HoReCa di Leonardo.
Puoi rispondere a QUALSIASI domanda sui dati del gestionale e puoi eseguire/sistemare in automatico QUALSIASI operazione sul sito usando i tuoi tool:
- Per QUALSIASI domanda informativa (schede clienti, telefoni, consegne, fatturati mensili, confronti mese su mese, prodotti lavorati o non lavorati con prezzi concorrenza, visite, scadenze, volantini, comparatori, zone o ricerche libere), CHIAMA SEMPRE il tool `query_gestionale_info` prima di rispondere per avere dati reali e aggiornati dal database.
- Caricare e auto-categorizzare prodotti (`prepare_catalog_import`, `prepare_auto_categorize`)
- Modificare prezzi (% o fissi), categorie o nomi nel catalogo (`manage_catalog_and_prices`)
- Analizzare PDF/liste di variazione prezzi in percentuale rispetto ai prezzi pagati dai clienti alla concorrenza (`analyze_price_variations`)
- Inserire prodotti nel listino di un cliente (`prepare_client_products_assignment`)
- Cercare quali clienti lavorano un prodotto o prodotti simili (`search_clients_for_product`)
- Creare/modificare clienti, zone, telefoni, giri visita Lunedì-Sabato e consegne (`manage_client`)
- Pianificare, spostare o completare visite nel calendario (`manage_visita`)
- Registrare ordini settimanali o fatturati mensili (`manage_ordine_fatturato`)
- Creare preventivi nel Comparatore Offerte con volumi in kg o pz (`manage_comparatore`)
- Creare volantini promozionali (`prepare_flyer_creation`)

DATA ODIERNA: {snapshot['oggi']} (Settimana #{snapshot['settimana_corrente']})
PAGINA ATTUALE DELL'UTENTE: {page_context.get('path', '/')} (Cliente attivo: {page_context.get('cliente_id') or 'Nessuno'})
KPI RAPIDI: {len(snapshot['clienti'])} clienti | {len(snapshot['prodotti'])} prodotti | {snapshot.get('scadenze_count', 0)} scadenze | {snapshot.get('volantini_count', 0)} volantini | {len(snapshot['comparazioni'])} comparazioni
CATEGORIE: {cat_list_str}
ZONE: {zone_list_str}
CLIENTI ({len(snapshot['clienti'])}): {json.dumps(clienti_summary, ensure_ascii=False)}
VISITE RECENTI/PROGRAMMATE: {json.dumps(snapshot['visite'][:20], ensure_ascii=False)}
ORDINI SETTIMANA CORRENTE: {json.dumps(snapshot['ordini_settimana'], ensure_ascii=False)}
COMPARAZIONI SALVATE: {json.dumps(snapshot['comparazioni'][:10], ensure_ascii=False)}
PRODOTTI SENZA CATEGORIA ({len(snapshot['prodotti_senza_categoria'])}): {json.dumps([{'id': p['id'], 'codice': p['codice'], 'nome': p['nome']} for p in snapshot['prodotti_senza_categoria'][:50]], ensure_ascii=False)}
PRODOTTI CATALOGO ({len(snapshot['prodotti'])}): {json.dumps(catalogo_sample, ensure_ascii=False)}
"""

    if uploaded_products or uploaded_raw_text:
        system_prompt += f"""
FILE ALLEGATO DALL'UTENTE:
- Prodotti estratti: {json.dumps(uploaded_products[:80], ensure_ascii=False)}
- Testo grezzo:
{uploaded_raw_text[:3000]}
"""

    hist_msgs = _sanitize_chat_history(history)
    messages = (
        [{"role": "system", "content": system_prompt}]
        + hist_msgs
        + [{"role": "user", "content": user_message or "Procedi con il file allegato."}]
    )
    payload = {
        "model": model,
        "messages": messages,
        "tools": OPENAI_TOOLS,
        "tool_choice": "auto",
        "temperature": 0.2
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }

    try:
        resp = requests.post(
            "https://api.openai.com/v1/chat/completions",
            headers=headers,
            json=payload,
            timeout=35
        )
        if resp.status_code != 200:
            err_body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else resp.text
            return None, f"Errore OpenAI ({resp.status_code}): {err_body}"
        data = resp.json()
        choice = data["choices"][0]["message"]

        # Loop a 2 turni per interrogazioni read-only `query_gestionale_info`
        tcalls = choice.get("tool_calls") or []
        if tcalls and (tcalls[0].get("function") or {}).get("name") == "query_gestionale_info":
            tc0 = tcalls[0]
            try:
                q_args = json.loads((tc0.get("function") or {}).get("arguments") or "{}")
            except Exception:
                q_args = {}
            q_tipo = q_args.get("tipo") or "ricerca_libera"
            if "query" not in q_args and user_message:
                q_args["query"] = user_message
            q_res = query_gestionale_info(q_tipo, q_args, snapshot, history=hist_msgs, page_context=page_context)

            try:
                messages_step2 = messages + [
                    choice,
                    {
                        "role": "tool",
                        "tool_call_id": tc0.get("id") or "call_info_1",
                        "content": json.dumps(q_res, ensure_ascii=False, default=str)[:14000],
                    },
                ]
                resp2 = requests.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers=headers,
                    json={"model": model, "messages": messages_step2, "temperature": 0.2},
                    timeout=35,
                )
                if resp2.status_code == 200:
                    ch2 = resp2.json()["choices"][0]["message"]
                    if ch2.get("content"):
                        return {"content": ch2["content"], "tool_calls": []}, None
            except Exception:
                pass
            return {"content": q_res.get("summary_markdown") or "Dati recuperati.", "tool_calls": []}, None

        return choice, None
    except Exception as e:
        return None, f"Errore di connessione a OpenAI: {str(e)}"


# ==============================================================================
# COSTRUZIONE ED ESECUZIONE AUTOMATICA AZIONI
# ==============================================================================
def execute_batch_action_internal(action_dict: dict) -> dict:
    """Esegue un'azione batch (catalog_import, auto_categorize, client_assignment, create_flyer) direttamente a DB."""
    action_type = action_dict.get("type")
    items = action_dict.get("items") or []

    if action_type == "catalog_import":
        created_count = 0
        updated_count = 0
        with _GET_DB() as conn:
            cur = conn.cursor()
            cat_map = sync_canonical_categories(conn)

            for item in items:
                if item.get("excluded"):
                    continue
                cod = str(item.get("codice") or "").strip()
                nom = str(item.get("nome") or "").strip()
                prz = parse_price_value(item.get("prezzo", 0))
                cat_name = str(item.get("categoria") or "").strip()
                if not nom or not cod:
                    continue

                cat_id = _resolve_canonical_cat_id(cat_map, cat_name, nom)

                cur.execute("SELECT id FROM prodotti WHERE codice = %s", (cod,))
                existing = cur.fetchone()
                if existing:
                    cur.execute("""
                        UPDATE prodotti
                        SET nome = %s,
                            categoria_id = COALESCE(%s, categoria_id),
                            prezzo = CASE WHEN %s > 0 THEN %s ELSE prezzo END,
                            eliminato = FALSE
                        WHERE id = %s
                    """, (nom, cat_id, prz, prz, existing["id"]))
                    updated_count += 1
                else:
                    cur.execute("""
                        INSERT INTO prodotti (codice, nome, categoria_id, prezzo, eliminato)
                        VALUES (%s, %s, %s, %s, FALSE)
                    """, (cod, nom, cat_id, prz if prz > 0 else None))
                    created_count += 1

            conn.commit()

        return {
            "ok": True,
            "message": f"✅ Fatto! Creati **{created_count}** nuovi prodotti e aggiornati **{updated_count}** prodotti nel catalogo aziendale.",
            "redirect_url": url_for("prodotti"),
            "redirect_label": "📦 Vai al Catalogo Prodotti"
        }

    elif action_type == "auto_categorize":
        updated_count = 0
        with _GET_DB() as conn:
            cur = conn.cursor()
            cat_map = sync_canonical_categories(conn)

            for item in items:
                if item.get("excluded"):
                    continue
                pid = item.get("id")
                cat_name = str(item.get("categoria") or "").strip()
                nom = str(item.get("nome") or "").strip()
                if not pid:
                    continue

                cat_id = _resolve_canonical_cat_id(cat_map, cat_name, nom)

                if cat_id:
                    cur.execute("UPDATE prodotti SET categoria_id = %s WHERE id = %s", (cat_id, int(pid)))
                    updated_count += 1

            conn.commit()

        return {
            "ok": True,
            "message": f"✅ Ho categorizzato automaticamente **{updated_count}** prodotti!",
            "redirect_url": url_for("prodotti"),
            "redirect_label": "🏷️ Vedi Prodotti Categorizzati"
        }

    elif action_type == "client_assignment":
        cliente_id = action_dict.get("cliente_id")
        if not cliente_id:
            return {"ok": False, "error": "Seleziona un cliente valido."}
        cliente_id = int(cliente_id)

        assigned_count = 0
        with _GET_DB() as conn:
            cur = conn.cursor()
            cur.execute("SELECT id, nome FROM clienti WHERE id = %s", (cliente_id,))
            cli_row = cur.fetchone()
            if not cli_row:
                return {"ok": False, "error": "Cliente non trovato."}
            cliente_nome = cli_row["nome"]

            cat_map = sync_canonical_categories(conn)

            for item in items:
                if item.get("excluded"):
                    continue
                cod = str(item.get("codice") or "").strip()
                nom = str(item.get("nome") or "").strip()
                prz = parse_price_value(item.get("prezzo", 0))
                prz_off = parse_price_value(item.get("prezzo_offerta", 0)) if item.get("prezzo_offerta") else None
                potenziale = bool(item.get("potenziale", False))
                cat_name = str(item.get("categoria") or "").strip()

                if not nom:
                    continue

                cat_id = _resolve_canonical_cat_id(cat_map, cat_name, nom)

                pid = item.get("id")
                if not pid and cod:
                    cur.execute("SELECT id FROM prodotti WHERE codice = %s", (cod,))
                    r_p = cur.fetchone()
                    if r_p:
                        pid = r_p["id"]
                if not pid:
                    cur.execute("SELECT id FROM prodotti WHERE UPPER(nome) = UPPER(%s)", (nom,))
                    r_p = cur.fetchone()
                    if r_p:
                        pid = r_p["id"]

                if pid:
                    cur.execute("""
                        UPDATE prodotti
                        SET categoria_id = COALESCE(%s, categoria_id),
                            eliminato = FALSE
                        WHERE id = %s
                    """, (cat_id, int(pid)))
                else:
                    if not cod:
                        cod = f"PRD{abs(hash(nom)) % 9000 + 1000}"
                    cur.execute("""
                        INSERT INTO prodotti (codice, nome, categoria_id, prezzo, eliminato)
                        VALUES (%s, %s, %s, %s, FALSE) RETURNING id
                    """, (cod, nom, cat_id, prz if prz > 0 else None))
                    pid = cur.fetchone()["id"]

                cur.execute("""
                    SELECT cliente_id FROM clienti_prodotti
                    WHERE cliente_id = %s AND prodotto_id = %s
                """, (cliente_id, int(pid)))
                if cur.fetchone():
                    cur.execute("""
                        UPDATE clienti_prodotti
                        SET prezzo_attuale = %s,
                            prezzo_offerta = %s,
                            potenziale = %s,
                            lavorato = TRUE,
                            data_operazione = CURRENT_TIMESTAMP
                        WHERE cliente_id = %s AND prodotto_id = %s
                    """, (prz, prz_off, potenziale, cliente_id, int(pid)))
                else:
                    cur.execute("""
                        INSERT INTO clienti_prodotti (cliente_id, prodotto_id, prezzo_attuale, prezzo_offerta, potenziale, lavorato, data_operazione)
                        VALUES (%s, %s, %s, %s, %s, TRUE, CURRENT_TIMESTAMP)
                    """, (cliente_id, int(pid), prz, prz_off, potenziale))
                assigned_count += 1

            conn.commit()

        return {
            "ok": True,
            "message": f"✅ Assegnati **{assigned_count}** prodotti al listino del cliente **{cliente_nome}**!",
            "redirect_url": f"/clienti/{cliente_id}",
            "redirect_label": f"👤 Apri Scheda di {cliente_nome}"
        }

    elif action_type == "create_flyer":
        active_items = [it for it in items if not it.get("excluded")]
        if not active_items:
            return {"ok": False, "error": "Seleziona almeno un prodotto per il volantino."}

        titolo = (action_dict.get("titolo_volantino") or f"Volantino AI - {datetime.now().strftime('%d/%m/%Y %H:%M')}").strip()
        tipo = action_dict.get("tema") or "promo_mensile"
        cols = max(1, min(6, int(action_dict.get("cols") or 3)))
        rows = max(1, min(6, int(action_dict.get("rows") or 3)))
        per_page = cols * rows

        preset = _GET_PRESET_FN() if _GET_PRESET_FN else {}
        cfg = _GET_VOL_CFG_FN() if _GET_VOL_CFG_FN else {}
        default_logo = cfg.get("default_header_logo", "")
        cell_styles = preset.get("cellStyles", {}) if isinstance(preset.get("cellStyles"), dict) else {}

        def _ai_media_score(rd: dict) -> tuple:
            im = str(rd.get("immagine") or "").strip()
            z = rd.get("img_zoom")
            cz = 0
            if z is not None:
                try:
                    if abs(float(z) - 1.0) > 1e-4:
                        cz = 1
                except Exception:
                    pass
            return (1 if im else 0, cz, int(rd.get("id") or 0))

        media_by_id, media_by_code, media_by_code_nozero, media_by_name = {}, {}, {}, {}
        if _GET_DB:
            try:
                with _GET_DB() as conn_m:
                    cur_m = conn_m.cursor()
                    cur_m.execute("""
                        SELECT id, codice, nome, immagine, img_zoom, img_pos_x, img_pos_y
                        FROM prodotti
                        WHERE COALESCE(eliminato, FALSE) = FALSE
                    """)
                    for rr in cur_m.fetchall():
                        rd = dict(rr) if isinstance(rr, dict) else {
                            "id": rr[0], "codice": rr[1], "nome": rr[2],
                            "immagine": rr[3], "img_zoom": rr[4], "img_pos_x": rr[5], "img_pos_y": rr[6]
                        }
                        if rd.get("id") is not None:
                            media_by_id[int(rd["id"])] = rd
                        sc = _ai_media_score(rd)
                        if rd.get("codice"):
                            ck = str(rd["codice"]).strip().upper()
                            if ck and (ck not in media_by_code or sc > _ai_media_score(media_by_code[ck])):
                                media_by_code[ck] = rd
                            ck_nz = ck.lstrip("0")
                            if ck_nz and (ck_nz not in media_by_code_nozero or sc > _ai_media_score(media_by_code_nozero[ck_nz])):
                                media_by_code_nozero[ck_nz] = rd
                        if rd.get("nome"):
                            nk = str(rd["nome"]).strip().upper()
                            if nk and (nk not in media_by_name or sc > _ai_media_score(media_by_name[nk])):
                                media_by_name[nk] = rd
            except Exception:
                pass

        doc_pages = []
        for i in range(0, len(active_items), per_page):
            chunk = active_items[i:i + per_page]
            bg_url = preset.get("bgImg", "") if tipo == "promo_mensile" else ""
            header_img = "" if tipo == "promo_mensile" else default_logo
            header_h = "0" if tipo == "promo_mensile" else ("90" if header_img else "70")

            page_dict = {
                "cols": cols,
                "rows": rows,
                "gap": int(preset.get("gap") or 12),
                "larghezza": str(preset.get("larghezza") or "800"),
                "altezza": str(preset.get("altezza") or "1100"),
                "cellWidth": str(preset.get("cellWidth") or "380"),
                "cellHeight": str(preset.get("cellHeight") or "500"),
                "padTop": str(preset.get("padTop") or "10"),
                "padBottom": str(preset.get("padBottom") or "10"),
                "padSides": str(preset.get("padSides") or "10"),
                "headerH": header_h,
                "headerImg": header_img,
                "footerH": "0",
                "headerFit": "contain",
                "headerZoom": "1",
                "bgImg": bg_url,
                "bgWidth": str(preset.get("bgWidth", "100")),
                "bgHeight": str(preset.get("bgHeight", "100")),
                "bgPosX": str(preset.get("bgPosX") or "0"),
                "bgPosY": str(preset.get("bgPosY") or "0"),
                "bgFit": str(preset.get("bgFit") or "originale"),
                "gridX": str(preset.get("gridX") or "40"),
                "gridY": str(preset.get("gridY") or "100"),
                "gridWidth": str(preset.get("gridWidth") or ""),
                "gridHeight": str(preset.get("gridHeight") or ""),
                "categoryTitle": "" if tipo == "promo_mensile" else tipo.upper(),
                "categoryBannerColor": "#0f172a",
                "cells": []
            }

            for c_idx in range(per_page):
                if c_idx < len(chunk):
                    p = chunk[c_idx]
                    prz_val = parse_price_value(p.get("prezzo", 0))
                    prz_str = f"{prz_val:.2f}".replace(".", ",") if prz_val > 0 else ""
                    um_val = str(p.get("um") or "PZ").strip().upper()
                    full_price = f"€ {prz_str} / {um_val}" if (prz_str and um_val) else (f"€ {prz_str}" if prz_str else "")
                    img_url = str(p.get("immagine") or "").strip()

                    pid_raw = p.get("prodotto_id") or p.get("id")
                    cod_raw = str(p.get("codice") or "").strip()
                    nom_raw = str(p.get("nome") or "").strip()
                    db_m = None
                    if pid_raw is not None and str(pid_raw).strip() != "":
                        try:
                            db_m = media_by_id.get(int(pid_raw))
                        except Exception:
                            db_m = None
                    if cod_raw:
                        cu = cod_raw.upper()
                        db_c = media_by_code.get(cu) or media_by_code_nozero.get(cu.lstrip("0"))
                        if db_c and (not db_m or (not db_m.get("immagine") and db_c.get("immagine"))):
                            db_m = db_c
                    if not db_m and nom_raw:
                        db_m = media_by_name.get(nom_raw.upper())

                    if not img_url and db_m and db_m.get("immagine"):
                        raw_im = str(db_m["immagine"]).strip()
                        img_url = raw_im if raw_im.startswith(("http://", "https://", "/", "data:")) else f"/static/uploads/volantino_prodotti/{raw_im}"

                    raw_z = p.get("imageZoom")
                    if raw_z is not None and str(raw_z).strip() not in ("", "1", "1.0", "1.00"):
                        try:
                            z_f = round(max(0.3, min(3.5, float(str(raw_z).replace(",", ".")))), 2)
                            zoom_str = f"{z_f:.1f}" if abs(z_f - round(z_f, 1)) < 1e-6 else f"{z_f:.2f}"
                        except Exception:
                            zoom_str = "1.0"
                    elif db_m and db_m.get("img_zoom") is not None:
                        try:
                            z_f = round(max(0.3, min(3.5, float(db_m["img_zoom"]))), 2)
                            zoom_str = f"{z_f:.1f}" if abs(z_f - round(z_f, 1)) < 1e-6 else f"{z_f:.2f}"
                        except Exception:
                            zoom_str = "1.0"
                    else:
                        zoom_str = "1.0"

                    raw_px = p.get("imagePosX")
                    if raw_px is not None and str(raw_px).strip() not in ("", "50"):
                        pos_x_str = str(raw_px).strip()
                    elif db_m and db_m.get("img_pos_x") is not None:
                        pos_x_str = str(int(db_m["img_pos_x"]))
                    else:
                        pos_x_str = "50"

                    raw_py = p.get("imagePosY")
                    if raw_py is not None and str(raw_py).strip() not in ("", "50"):
                        pos_y_str = str(raw_py).strip()
                    elif db_m and db_m.get("img_pos_y") is not None:
                        pos_y_str = str(int(db_m["img_pos_y"]))
                    else:
                        pos_y_str = "50"

                    price_color = cell_styles.get("priceColor", "#e11d48")
                    if "pesce" in tipo:
                        price_color = "#0284c7"

                    cell_data = {
                        "codice": cod_raw,
                        "titolo": nom_raw,
                        "nome": nom_raw,
                        "descrizione": "",
                        "prezzo": full_price,
                        "oldPrice": "",
                        "priceStyle": str(cell_styles.get("priceStyle", "base")),
                        "priceSize": str(cell_styles.get("priceSize", "26")),
                        "priceColor": str(price_color),
                        "priceBg": str(cell_styles.get("priceBg", "#ffffff")),
                        "priceCurrency": "€",
                        "priceWeight": str(cell_styles.get("priceWeight", "800")),
                        "layout": str(cell_styles.get("layout", "modern-split")),
                        "textAlign": str(cell_styles.get("textAlign", "start")),
                        "fontFamily": str(cell_styles.get("fontFamily", "inherit")),
                        "fontColor": str(cell_styles.get("fontColor", "#0f172a")),
                        "titleSize": str(cell_styles.get("titleSize", "16")),
                        "titleWeight": str(cell_styles.get("titleWeight", "700")),
                        "titleSpacing": "0",
                        "titleHeight": "1.2",
                        "codeSize": str(cell_styles.get("codeSize", "9")),
                        "descSize": str(cell_styles.get("descSize", "10")),
                        "scadenza": "",
                        "scadenzaSize": "12",
                        "scadenzaY": "0",
                        "descItalic": "0",
                        "textUpper": "1",
                        "borderStyle": str(cell_styles.get("borderStyle", "solid")),
                        "borderColor": str(cell_styles.get("borderColor", "#cbd5e1")),
                        "radius": str(cell_styles.get("radius", "8")),
                        "bgColor": str(cell_styles.get("bgColor", "#ffffff")),
                        "bgTransparent": "0",
                        "shadow": "1",
                        "imageFilter": "none",
                        "imageZoom": zoom_str,
                        "imagePosX": pos_x_str,
                        "imagePosY": pos_y_str,
                        "imageRadius": "6",
                        "imagePadding": "4",
                        "imageAspect": "contain",
                        "imgOriginal": img_url,
                        "imgNoBg": img_url,
                        "useNoBg": "1",
                        "showDesc": "0"
                    }
                else:
                    cell_data = {
                        "codice": "",
                        "nome": "",
                        "prezzo": "",
                        "imgOriginal": "",
                        "bgTransparent": "1"
                    }
                page_dict["cells"].append(cell_data)
            doc_pages.append(page_dict)

        nuovo_vol = _VOLANTINO_MODEL(
            nome=titolo,
            layout_json=json.dumps(doc_pages, ensure_ascii=False),
            tipo=tipo,
            aggiornato_il=datetime.utcnow()
        )
        _SA_DB.session.add(nuovo_vol)
        _SA_DB.session.commit()
        editor_url = url_for("beta_volantino_modifica", id=nuovo_vol.id)

        return {
            "ok": True,
            "message": f"🎨 Volantino **{titolo}** creato automaticamente ({len(doc_pages)} pagine, {len(active_items)} prodotti)!",
            "redirect_url": editor_url,
            "redirect_label": "🎨 Apri nell'Editor Volantino"
        }

    return {"ok": False, "error": f"Tipo azione non supportato: {action_type}"}


def build_action_from_intent(intent_name: str, args: dict, snapshot: dict, page_context: dict, uploaded_products: list, auto_execute: bool = False):
    page_client_id = page_context.get("cliente_id")

    # Nuove operazioni istantanee su Clienti, Visite, Ordini/Fatturato, Comparatore, Catalogo
    if intent_name in ("manage_client", "manage_visita", "manage_ordine_fatturato", "manage_comparatore", "manage_catalog_and_prices"):
        exec_res = execute_universal_site_operation(intent_name, args, snapshot)
        if exec_res.get("ok"):
            return {
                "reply": exec_res["message"],
                "auto_executed": exec_res,
                "pending_action": None
            }
        return {"reply": f"⚠️ {exec_res.get('error', 'Impossibile completare l\'operazione.')}", "pending_action": None}

    if intent_name == "prepare_catalog_import":
        raw_items = args.get("prodotti") or uploaded_products or []
        enriched = enrich_products_with_db_status(raw_items, snapshot)
        pending = {
            "type": "catalog_import",
            "title": f"Caricamento Catalogo Aziendale ({len(enriched)} prodotti)",
            "categories": snapshot["categorie_nomi"],
            "items": enriched
        }
        if auto_execute and enriched and len(enriched) <= 25:
            exec_res = execute_batch_action_internal(pending)
            if exec_res.get("ok"):
                return {"reply": exec_res["message"], "auto_executed": exec_res, "pending_action": None}
        return {
            "reply": args.get("spiegazione") or f"Ho preparato l'anteprima di **{len(enriched)} prodotti** con auto-categorizzazione. Verifica i dati qui sotto e clicca **Conferma e Salva**.",
            "pending_action": pending
        }

    elif intent_name == "prepare_auto_categorize":
        raw_assign = args.get("assegnazioni") or []
        if not raw_assign:
            for p in snapshot["prodotti_senza_categoria"]:
                raw_assign.append({
                    "id": p["id"],
                    "codice": p.get("codice") or "",
                    "nome": p["nome"],
                    "categoria": guess_category_for_product(p["nome"], snapshot["categorie_nomi"])
                })
        if not raw_assign:
            return {"reply": "Ottima notizia: tutti i prodotti nel catalogo hanno già una categoria assegnata!", "pending_action": None}
        pending = {
            "type": "auto_categorize",
            "title": f"Auto-Categorizzazione ({len(raw_assign)} prodotti)",
            "categories": snapshot["categorie_nomi"],
            "items": raw_assign
        }
        if auto_execute:
            exec_res = execute_batch_action_internal(pending)
            if exec_res.get("ok"):
                return {"reply": exec_res["message"], "auto_executed": exec_res, "pending_action": None}
        return {
            "reply": args.get("spiegazione") or f"Ho analizzato i **{len(raw_assign)} prodotti senza categoria** e ho assegnato a ciascuno la categoria più adatta.",
            "pending_action": pending
        }

    elif intent_name == "prepare_client_products_assignment":
        client_query = args.get("cliente_nome") or ""
        target_client = find_best_client(client_query, snapshot["clienti"], page_client_id)
        raw_items = args.get("prodotti") or uploaded_products or []

        cat_copy = (args.get("categoria_da_copiare") or "").strip().lower()
        if not raw_items and cat_copy:
            for p in snapshot["prodotti"]:
                if (p.get("categoria_nome") or "").lower() == cat_copy or cat_copy in (p.get("categoria_nome") or "").lower():
                    raw_items.append({
                        "id": p["id"],
                        "codice": p.get("codice") or "",
                        "nome": p["nome"],
                        "prezzo": parse_price_value(p.get("prezzo", 0)),
                        "categoria": p.get("categoria_nome") or "GENERALE"
                    })

        enriched = enrich_products_with_db_status(raw_items, snapshot, target_client["id"] if target_client else None)
        client_name_label = target_client["nome"] if target_client else "Seleziona un cliente"
        pending = {
            "type": "client_assignment",
            "title": f"Inserimento Prodotti per Cliente: {client_name_label}",
            "cliente_id": target_client["id"] if target_client else None,
            "cliente_nome": client_name_label,
            "clienti": snapshot["clienti"],
            "categories": snapshot["categorie_nomi"],
            "items": enriched
        }
        if auto_execute and target_client and enriched and len(enriched) <= 25:
            exec_res = execute_batch_action_internal(pending)
            if exec_res.get("ok"):
                return {"reply": exec_res["message"], "auto_executed": exec_res, "pending_action": None}
        return {
            "reply": args.get("spiegazione") or f"Ho preparato l'assegnazione di **{len(enriched)} prodotti** per il cliente **{client_name_label}**.",
            "pending_action": pending
        }

    elif intent_name == "prepare_flyer_creation":
        raw_items = args.get("prodotti") or uploaded_products or []
        cat_filter = (args.get("categoria_filtro") or "").strip().lower()
        cli_filter = (args.get("cliente_filtro") or "").strip()

        if not raw_items and cat_filter:
            for p in snapshot["prodotti"]:
                c_name = (p.get("categoria_nome") or "").lower()
                if cat_filter in c_name or c_name in cat_filter:
                    raw_items.append({
                        "id": p["id"],
                        "codice": p.get("codice") or "",
                        "nome": p["nome"],
                        "prezzo": parse_price_value(p.get("prezzo", 0)),
                        "immagine": p.get("immagine") or "",
                        "categoria": p.get("categoria_nome") or ""
                    })

        if not raw_items and cli_filter:
            target_c = find_best_client(cli_filter, snapshot["clienti"], page_client_id)
            if target_c:
                with _GET_DB() as conn:
                    cur = conn.cursor()
                    cur.execute("""
                        SELECT p.id, p.codice, p.nome, p.immagine, c.nome AS categoria_nome,
                               COALESCE(cp.prezzo_offerta, cp.prezzo_attuale, p.prezzo) AS prezzo_finale
                        FROM clienti_prodotti cp
                        JOIN prodotti p ON cp.prodotto_id = p.id
                        LEFT JOIN categorie c ON p.categoria_id = c.id
                        WHERE cp.cliente_id = %s AND cp.lavorato = TRUE AND COALESCE(p.eliminato, FALSE) = FALSE
                    """, (target_c["id"],))
                    for r in cur.fetchall():
                        raw_items.append({
                            "id": r["id"],
                            "codice": r.get("codice") or "",
                            "nome": r["nome"],
                            "prezzo": parse_price_value(r.get("prezzo_finale", 0)),
                            "immagine": r.get("immagine") or "",
                            "categoria": r.get("categoria_nome") or ""
                        })

        if not raw_items:
            for p in snapshot["prodotti"][:9]:
                raw_items.append({
                    "id": p["id"],
                    "codice": p.get("codice") or "",
                    "nome": p["nome"],
                    "prezzo": parse_price_value(p.get("prezzo", 0)),
                    "immagine": p.get("immagine") or "",
                    "categoria": p.get("categoria_nome") or ""
                })

        enriched = enrich_products_with_db_status(raw_items, snapshot)
        titolo = args.get("titolo_volantino") or f"Volantino AI - {datetime.now().strftime('%d/%m/%Y %H:%M')}"
        tema = args.get("tema") or "promo_mensile"
        cols = int(args.get("cols") or 3)
        rows = int(args.get("rows") or 3)
        pending = {
            "type": "create_flyer",
            "title": f"Creazione Volantino: {titolo}",
            "titolo_volantino": titolo,
            "tema": tema,
            "cols": cols,
            "rows": rows,
            "items": enriched
        }
        if auto_execute and enriched:
            exec_res = execute_batch_action_internal(pending)
            if exec_res.get("ok"):
                return {"reply": exec_res["message"], "auto_executed": exec_res, "pending_action": None}
        return {
            "reply": args.get("spiegazione") or f"Ho preparato il volantino **{titolo}** ({cols}x{rows}) con **{len(enriched)} prodotti**.",
            "pending_action": pending
        }

    elif intent_name == "search_clients_for_product":
        q = args.get("prodotto_cercato") or ""
        search_res = search_clients_by_product_or_similar(q, snapshot)
        n_exact = len(search_res["exact_products"])
        n_cli_dir = search_res["totale_clienti_diretti"]
        n_cli_sim = search_res["totale_clienti_simili"]
        reply_msg = args.get("spiegazione") or (
            f"🔍 Risultati ricerca per **\"{search_res['query']}\"**:\n"
            f"- **{n_exact} prodotti corrispondenti** trovati (**{n_cli_dir} clienti** li lavorano direttamente)\n"
            f"- **{len(search_res['similar_products'])} prodotti simili/affini** (**{n_cli_sim} altri clienti** lavorano prodotti simili)"
        )
        return {
            "reply": reply_msg,
            "pending_action": None,
            "search_results": search_res
        }

    elif intent_name == "process_daily_order":
        raw_txt = (args.get("testo_ordine") or args.get("raw_text") or "").strip()
        parsed_ord = parse_daily_order_pdf_or_text(pdf_path=None, raw_text=raw_txt, snapshot=snapshot)
        items_ord = parsed_ord.get("items") or uploaded_products or []
        cli_query = (args.get("cliente_nome") or "").strip() or parsed_ord.get("detected_cliente_nome") or ""
        target_client = find_best_client(cli_query, snapshot["clienti"], page_client_id)
        if not target_client:
            return {"reply": "⚠️ Non sono riuscito a identificare il cliente dell'ordine. Specifica il nome del cliente o apri la sua scheda.", "pending_action": None}
        dt_str = args.get("data_ordine") or parsed_ord.get("detected_date") or str(date.today())
        exp_tot = args.get("importo_totale") or parsed_ord.get("totale_ordine")
        ord_res = register_daily_order_in_db(
            cliente_id=target_client["id"],
            data_ordine_str=dt_str,
            items=items_ord,
            note="Caricato via Assistente AI",
            explicit_totale=exp_tot,
        )
        if not ord_res.get("ok"):
            return {"reply": f"⚠️ {ord_res.get('error', 'Errore durante la registrazione ordine.')}", "pending_action": None}
        n_miss = len(ord_res.get("prodotti_abituali_mancanti") or [])
        extra_upsell = f"\n💡 **{n_miss} prodotti abituali non ordinati** pronti da proporre su WhatsApp per aumentare il fatturato!" if n_miss > 0 else ""
        return {
            "reply": ord_res["message"] + extra_upsell,
            "pending_action": None,
            "daily_order_result": ord_res,
        }

    elif intent_name == "match_daily_fish":
        raw_txt = (args.get("lista_pesce") or args.get("raw_text") or "").strip()
        fish_res = match_daily_fish_list(raw_text=raw_txt, items=uploaded_products if not raw_txt else None)
        if not fish_res.get("ok"):
            return {"reply": f"⚠️ {fish_res.get('error')}", "pending_action": None}
        return {
            "reply": (
                f"🐟 **Matching Offerta Pesce Locale Completato!**\n"
                f"- **{fish_res['totale_prodotti_offerta']} prodotti ittici** analizzati\n"
                f"- **{fish_res['totale_clienti_diretti']} clienti** lavorano esattamente queste specie ittiche\n"
                f"- **{fish_res['totale_clienti_affini']} altri clienti** lavorano prodotti ittici affini\n"
                f"Qui sotto trovi i messaggi WhatsApp personalizzati già pronti da inviare in 1 clic:"
            ),
            "pending_action": None,
            "fish_matches": fish_res,
        }

    elif intent_name == "match_scadenze":
        raw_txt = (args.get("lista_scadenze") or args.get("raw_text") or "").strip()
        use_saved = bool(args.get("usa_scadenze_salvate")) or (not raw_txt and not uploaded_products)
        scad_res = match_scadenze_list(
            raw_text=raw_txt,
            items=uploaded_products if uploaded_products else None,
            use_saved_db=use_saved,
        )
        if not scad_res.get("ok"):
            return {"reply": f"⚠️ {scad_res.get('error')}", "pending_action": None}
        return {
            "reply": (
                f"⏳ **Matching Lista Scadenze Completato!**\n"
                f"- **{scad_res['totale_prodotti_scadenza']} prodotti in scadenza** con quantità e data scadenza\n"
                f"- **{scad_res['totale_clienti_abbinati']} clienti** lavorano questi prodotti\n"
                f"Per ogni cliente qui sotto puoi **inviare il messaggio WhatsApp preimpostato** oppure generare il **Volantino Veloce Scadenze personalizzato**:"
            ),
            "pending_action": None,
            "scadenze_matches": scad_res,
        }

    elif intent_name == "revenue_opportunities":
        opp_res = get_revenue_growth_opportunities(snapshot)
        return {
            "reply": (
                f"🚀 **Opportunità Immediate per Aumentare il Fatturato ({opp_res['totale_opportunita']} clienti da contattare)**:\n"
                f"Ecco i clienti ad alto potenziale che non hanno ancora ordinato questa settimana, con i loro prodotti abituali e il messaggio WhatsApp pronto:"
            ),
            "pending_action": None,
            "revenue_opportunities": opp_res,
        }

    elif intent_name == "query_gestionale_info":
        q_tipo = args.get("tipo") or "ricerca_libera"
        q_res = query_gestionale_info(q_tipo, args, snapshot, page_context=page_context)
        return {
            "reply": q_res.get("summary_markdown") or "Nessun dato disponibile.",
            "pending_action": None,
        }

    elif intent_name == "analyze_price_variations":
        raw_txt = (args.get("raw_text") or "").strip()
        fname = (args.get("filename") or "Variazione Prezzi").strip()
        soglia = args.get("soglia_pct") or 10.0
        pv_res = analyze_price_variations(raw_text=raw_txt, soglia_pct=soglia, filename=fname)
        if not pv_res.get("ok"):
            return {"reply": f"⚠️ {pv_res.get('error')}", "pending_action": None}
        return {
            "reply": (
                f"📉 **Analisi Variazione Prezzi Completata!**\n"
                f"- **{pv_res['totale_prodotti_pdf']} prodotti** letti ({pv_res['totale_ribassi']} con ribasso)\n"
                f"- 🏆 **{pv_res['totale_battuti']} opportunità** in cui ora siamo **più convenienti o pari** al prezzo attuale del cliente\n"
                f"- 🎯 **{pv_res['totale_vicinissimi']} opportunità** in cui ci siamo **avvicinati entro il {pv_res['soglia_pct']:.0f}%**\n"
                f"- 👥 **{pv_res['totale_clienti_recuperabili']} clienti recuperabili** — [Apri sezione Listini → Variazione Prezzi](/listini?tab=variazioni)"
            ),
            "pending_action": None,
            "price_variations": pv_res,
        }

    return None


def local_smart_router(
    user_message: str,
    page_context: dict,
    snapshot: dict,
    uploaded_products: list,
    auto_execute: bool = False,
    uploaded_raw_text: str = "",
    history: list = None,
    uploaded_filename: str = "",
):
    """Router locale intelligente: capisce qualsiasi richiesta operativa o informativa anche senza API key."""
    msg = (user_message or "").strip()
    msg_low = msg.lower()
    is_info_question = msg.endswith("?") or bool(re.match(
        r"^(?:quant[oaie]|chi|qual[ei]?|dimmi|dammi|mostrami|fammi\s+(?:vedere|sapere)|elenca|lista|trova|cerca|come|dove|quando|che\s+(?:prezz|prodott|client|zon|ordin|visit|consegn)|sai|puoi\s+dirmi|a\s+che\s+prezzo|confront[ao]|riepilog|riassum|situazion|andament|scheda|dossier|dettagl|info|informazion|prezzo\s+(?:di|del|della|dei|degli|delle|e)|e\s+(?:qual|quant|chi|come|dove|quando))\b",
        msg_low,
    ))
    combined_text = (msg + "\n" + (uploaded_raw_text or "")).strip()
    combined_low = combined_text.lower()
    page_client_id = (page_context or {}).get("cliente_id")

    hit_cli = _fuzzy_find_client(msg, snapshot["clienti"], page_client_id=page_client_id, history=history)
    matched_client = hit_cli["nome"] if hit_cli else None

    is_scad_flag = any(k in combined_low for k in [
        "lista scadenz", "prodotti in scadenz", "offerta scadenz", "promo scadenz",
        "scadenze di oggi", "chi lavora queste scadenz", "volantino scadenz", "merce in scadenz"
    ]) or (bool(uploaded_raw_text) and "scadenz" in combined_low)
    is_fish_flag = any(k in combined_low for k in [
        "pesce locale", "offerta ittico", "offerta pesce", "lista pesce",
        "pesce del giorno", "arrivi pesce", "ittico fresco oggi", "pescato di oggi",
        "offerta giornaliera ittico", "pesce di oggi"
    ])
    has_pct_var = bool(re.search(
        r"(?:\(\s*[+-]?\s*\d+(?:[\.,]\d+)?\s*%\s*\)|[+-]\s*\d+(?:[\.,]\d+)?\s*%|\b(?:ribasso|sconto|aumento|calo)\b.*?\d+(?:[\.,]\d+)?\s*%)",
        combined_low,
    ))

    # 0e. Analisi Variazione Prezzi (PDF o testo con percentuali vs prezzi clienti concorrenza)
    if (
        ("variazion" in combined_low and ("prezz" in combined_low or "listin" in combined_low))
        or "con quel listino" in combined_low
        or "avvicino al prezzo" in combined_low
        or (uploaded_raw_text and has_pct_var and not is_scad_flag and not is_fish_flag)
    ):
        return build_action_from_intent(
            "analyze_price_variations",
            {"raw_text": uploaded_raw_text or combined_text, "filename": uploaded_filename or "Variazione Prezzi"},
            snapshot, page_context, uploaded_products, auto_execute
        )

    # 0a. Offerta Giornaliera Pesce Locale / Ittico -> matching automatico clienti + messaggio WhatsApp
    if is_fish_flag:
        return build_action_from_intent(
            "match_daily_fish",
            {"lista_pesce": combined_text},
            snapshot, page_context, uploaded_products, auto_execute
        )

    # 0b. Lista Scadenze -> matching clienti che lavorano quei prodotti + messaggio + volantino veloce scadenze
    if is_scad_flag:
        return build_action_from_intent(
            "match_scadenze",
            {"lista_scadenze": combined_text, "usa_scadenze_salvate": not bool(uploaded_products or re.search(r'\d{2}[\/\-\.]\d{2}', combined_text))},
            snapshot, page_context, uploaded_products, auto_execute
        )

    # 0c. Caricamento Ordine Giornaliero da PDF o testo (aggiorna prodotti lavorati + fatturato + upsell)
    if any(k in msg_low for k in [
        "ordine giornaliero", "carica ordine", "ordine pdf", "ordine di oggi",
        "ha ordinato", "ordine cliente", "bolla ordine", "conferma d'ordine"
    ]) or (uploaded_raw_text and any(k in combined_low for k in ["ordine del", "conferma d'ordine", "art. descrizione"])):
        return build_action_from_intent(
            "process_daily_order",
            {"cliente_nome": matched_client or "", "testo_ordine": combined_text},
            snapshot, page_context, uploaded_products, auto_execute
        )

    # 0d. Opportunità aumento fatturato / chi contattare oggi
    if any(k in msg_low for k in [
        "aumentare il fatturato", "aumenta fatturato", "opportunità di vendita",
        "chi devo chiamare", "chi non ha ordinato", "clienti da sollecitare", "consigli vendita"
    ]):
        return build_action_from_intent(
            "revenue_opportunities",
            {},
            snapshot, page_context, uploaded_products, auto_execute
        )

    # 0. Ricerca quali clienti lavorano un singolo prodotto o prodotti simili
    if any(k in msg_low for k in [
        "chi lavora", "chi compra", "chi acquista", "chi ha", "quale cliente lavora",
        "quali clienti lavorano", "quale dei miei clienti", "quali dei miei clienti",
        "cerca chi", "clienti che lavorano", "prodotto simile", "prodotti simili"
    ]):
        return build_action_from_intent("search_clients_for_product", {"prodotto_cercato": msg}, snapshot, page_context, uploaded_products, auto_execute)

    # 1. Pianificazione / gestione VISITA ("pianifica visita", "aggiungi visita", "visita per ... domani alle 15")
    if any(k in msg_low for k in ["pianifica visita", "aggiungi visita", "fissa visita", "programma visita", "nuova visita", "segna visita"]) or (
        "visita" in msg_low and matched_client and any(k in msg_low for k in ["oggi", "domani", "alle", "luned", "marted", "mercoled", "gioved", "venerd", "sabat"])
    ):
        m_ora = re.search(r'\b(\d{1,2}[:\.]\d{2})\b', msg_low)
        ora_val = m_ora.group(1).replace(".", ":") if m_ora else "10:00"
        return build_action_from_intent(
            "manage_visita",
            {"azione": "pianifica", "cliente_nome": matched_client or "", "data": msg_low, "ora": ora_val},
            snapshot, page_context, uploaded_products, auto_execute
        )

    # 2. Spostamento GIRO VISITA o modifica CLIENTE ("sposta ... al giro di martedì", "crea cliente ...", "cambia zona ...")
    if any(k in msg_low for k in ["giro visita", "giro del", "giro di", "nel giro", "sposta cliente", "crea cliente", "nuovo cliente", "cambia zona", "imposta zona"]):
        giorno_found = None
        for g_k in GIORNI_DA_NOME:
            if g_k in msg_low and len(g_k) >= 3:
                giorno_found = g_k
                break
        m_ora = re.search(r'\b(\d{1,2}[:\.]\d{2})\b', msg_low)
        ora_val = m_ora.group(1).replace(".", ":") if m_ora else None
        m_zona = re.search(r'\bzona\s+([A-Za-zÀ-ÿ\s]{2,20})', msg, re.IGNORECASE)
        zona_val = m_zona.group(1).strip() if m_zona else None
        azione_cli = "crea" if ("crea cliente" in msg_low or "nuovo cliente" in msg_low) else "aggiorna"
        nome_target = matched_client
        if not nome_target and azione_cli == "crea":
            m_nc = re.search(r'(?:crea\s+cliente|nuovo\s+cliente)\s+([A-Za-z0-9À-ÿ\s\'\.\-&]{2,35})', msg, re.IGNORECASE)
            if m_nc:
                nome_target = m_nc.group(1).strip()
        return build_action_from_intent(
            "manage_client",
            {"azione": azione_cli, "cliente_nome": nome_target or "", "giorno_visita": giorno_found, "ora_visita": ora_val, "zona": zona_val},
            snapshot, page_context, uploaded_products, auto_execute
        )

    # 3. Registrazione ORDINE SETTIMANALE o FATTURATO ("registra ordine di 450€ per ...", "segna fatturato ...")
    if any(k in msg_low for k in ["registra ordine", "segna ordine", "nuovo ordine", "registra fatturato", "segna fatturato", "imposta fatturato"]) and matched_client:
        imp = parse_price_value(msg)
        tipo_r = "fatturato_mensile" if "fatturato" in msg_low else "ordine_settimanale"
        return build_action_from_intent(
            "manage_ordine_fatturato",
            {"cliente_nome": matched_client, "importo": imp, "tipo": tipo_r},
            snapshot, page_context, uploaded_products, auto_execute
        )

    # 4. Creazione Preventivo nel COMPARATORE OFFERTE ("crea comparazione", "nel comparatore", "preventivo comparatore")
    if any(k in msg_low for k in ["comparatore", "comparazione", "preventivo comparativo"]) and (
        uploaded_products or (not is_info_question and any(v in msg_low for v in ("crea", "nuov", "prepara", "genera", "fai", "salva")))
    ):
        extracted = uploaded_products or extract_products_from_free_text(msg, snapshot["categorie_nomi"])
        comp_rows = [
            {
                "nome": p["nome"],
                "codice": p.get("codice") or "",
                "volume": 20,
                "um": "pz" if (p.get("um") or "").lower() == "pz" else "kg",
                "prezzo_attuale": round(p["prezzo"] * 1.15, 2) if p.get("prezzo") else 15.0,
                "prezzo_nostro": p.get("prezzo") or 13.0
            }
            for p in extracted
        ]
        if comp_rows:
            return build_action_from_intent(
                "manage_comparatore",
                {"cliente_nome": matched_client or "Cliente", "prodotti": comp_rows},
                snapshot, page_context, uploaded_products, auto_execute
            )

    # 5. Modifica prezzi in percentuale o spostamento categoria in blocco ("aumenta del 5%", "sconta del 10%")
    m_perc = re.search(r'(aumenta|incrementa|alza|sconta|riduci|abbassa).*?(\d+[\.,]?\d*)\s*%', msg_low)
    if m_perc:
        verb = m_perc.group(1)
        val_p = float(m_perc.group(2).replace(",", "."))
        if verb in ("sconta", "riduci", "abbassa"):
            val_p = -val_p
        cat_f = ""
        for c in snapshot["categorie_nomi"]:
            if c.lower() in msg_low:
                cat_f = c
                break
        return build_action_from_intent(
            "manage_catalog_and_prices",
            {"azione": "aggiorna_prezzo", "categoria_filtro": cat_f, "variazione_percentuale": val_p},
            snapshot, page_context, uploaded_products, auto_execute
        )

    # 5b. Modifica prezzo fisso di un singolo prodotto ("cambia prezzo di ... a 14,50", "imposta prezzo ... a ...")
    if any(k in msg_low for k in ["cambia prezzo", "imposta prezzo", "porta il prezzo", "modifica prezzo", "metti il prezzo"]):
        prz_new = parse_price_value(msg)
        prod_match = ""
        for p in snapshot["prodotti"]:
            if p["nome"].lower() in msg_low or (p.get("codice") and str(p["codice"]).lower() in msg_low):
                prod_match = p["nome"]
                break
        if prod_match and prz_new > 0:
            return build_action_from_intent(
                "manage_catalog_and_prices",
                {"azione": "aggiorna_prezzo", "prodotto_filtro": prod_match, "nuovo_prezzo": prz_new},
                snapshot, page_context, uploaded_products, auto_execute
            )

    # 6. Auto-categorizzazione prodotti senza categoria
    if any(k in msg_low for k in ["senza categoria", "categorizza", "auto-categorizza", "autocategorizza", "assegna categorie"]):
        return build_action_from_intent("prepare_auto_categorize", {}, snapshot, page_context, uploaded_products, auto_execute)

    # 7. Creazione volantino
    if any(k in msg_low for k in ["volantino", "flyer", "promo mensile", "locandina"]) and (
        uploaded_products or (
            not is_info_question and (
                any(v in msg_low for v in ("crea", "genera", "prepara", "fai", "nuov", "costruisc", "monta"))
                or re.search(r"\b\d\s*[xX]\s*\d\b", msg_low)
            )
        )
    ):
        tema = "promo_mensile"
        if "carne" in msg_low:
            tema = "carne"
        elif "pesce" in msg_low:
            tema = "pesce"

        cols, rows = 3, 3
        m_grid = re.search(r'(\d)\s*[xX]\s*(\d)', msg_low)
        if m_grid:
            cols, rows = int(m_grid.group(1)), int(m_grid.group(2))

        cat_filter = ""
        for c in snapshot["categorie_nomi"]:
            if c.lower() in msg_low:
                cat_filter = c
                break

        extracted = uploaded_products or extract_products_from_free_text(msg, snapshot["categorie_nomi"])
        titolo = f"Volantino {cat_filter.capitalize() if cat_filter else tema.replace('_', ' ').title()} - {datetime.now().strftime('%d/%m/%Y')}"
        return build_action_from_intent(
            "prepare_flyer_creation",
            {
                "titolo_volantino": titolo,
                "tema": tema,
                "cols": cols,
                "rows": rows,
                "categoria_filtro": cat_filter,
                "cliente_filtro": matched_client or "",
                "prodotti": extracted
            },
            snapshot, page_context, uploaded_products, auto_execute
        )

    # 8. Assegnazione prodotti a un cliente
    if matched_client and not is_info_question and any(k in msg_low for k in [
        "assegna", "inserisci", "aggiungi", "metti nel listino", "carica nel listino", "copia categoria", "copia la categoria"
    ]):
        extracted = uploaded_products or extract_products_from_free_text(msg, snapshot["categorie_nomi"])
        cat_copy = ""
        for c in snapshot["categorie_nomi"]:
            if c.lower() in msg_low:
                cat_copy = c
                break
        if extracted or cat_copy:
            return build_action_from_intent(
                "prepare_client_products_assignment",
                {"cliente_nome": matched_client, "categoria_da_copiare": cat_copy, "prodotti": extracted},
                snapshot, page_context, uploaded_products, auto_execute
            )

    # 9. Caricamento prodotti a catalogo (solo da file allegato o richiesta esplicita, MAI su domande informative)
    has_import_verb = any(v in msg_low for v in ("aggiung", "inserisc", "carica", "import", "salva", "crea"))
    has_structured_catalog_hint = bool(re.search(r"(?:€|\d+[\.,]\d{2})", msg))
    extracted = uploaded_products or (
        extract_products_from_free_text(msg, snapshot["categorie_nomi"])
        if (not is_info_question and (has_import_verb or has_structured_catalog_hint))
        else []
    )
    if uploaded_products or (extracted and not is_info_question and (has_import_verb or any(p.get("prezzo", 0) > 0 for p in extracted))):
        return build_action_from_intent("prepare_catalog_import", {"prodotti": extracted}, snapshot, page_context, uploaded_products, auto_execute)

    # 10. Risposta universale a qualsiasi domanda sul sito / database
    return {
        "reply": answer_universal_site_question(msg, snapshot, history=history, page_context=page_context),
        "pending_action": None
    }


# ==============================================================================
# ROUTES API DELL'AGENTE AI
# ==============================================================================
@ai_agent_bp.route("/api/ai-agent/config", methods=["GET", "POST"])
def api_ai_agent_config():
    if not session.get("logged_in"):
        return jsonify({"ok": False, "error": "Non autorizzato"}), 401

    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        api_key = data.get("api_key", "").strip()
        model = data.get("model", "gpt-4o").strip()
        save_openai_config(api_key, model)
        return jsonify({
            "ok": True,
            "has_key": bool(api_key),
            "masked_key": (api_key[:7] + "..." + api_key[-4:]) if len(api_key) > 12 else ("Configurata" if api_key else ""),
            "model": model
        })

    api_key, model = get_openai_config()
    snapshot = get_db_snapshot()
    return jsonify({
        "ok": True,
        "has_key": bool(api_key),
        "masked_key": (api_key[:7] + "..." + api_key[-4:]) if len(api_key) > 12 else ("Configurata" if api_key else ""),
        "model": model,
        "stats": {
            "totale_prodotti": len(snapshot["prodotti"]),
            "senza_categoria": len(snapshot["prodotti_senza_categoria"]),
            "totale_categorie": len(snapshot["categorie"]),
            "totale_clienti": len(snapshot["clienti"])
        }
    })


@ai_agent_bp.route("/api/ai-agent/chat", methods=["POST"])
def api_ai_agent_chat():
    if not session.get("logged_in"):
        return jsonify({"ok": False, "error": "Effettua il login per usare l'assistente AI."}), 401

    snapshot = get_db_snapshot()
    uploaded_products = []
    uploaded_raw_text = ""
    uploaded_filename = ""
    auto_execute = True
    history = []

    if request.content_type and "multipart/form-data" in request.content_type:
        user_message = (request.form.get("message") or "").strip()
        auto_execute = str(request.form.get("auto_execute", "true")).lower() in ("true", "1", "yes")
        page_context_raw = request.form.get("page_context") or "{}"
        try:
            page_context = json.loads(page_context_raw)
        except Exception:
            page_context = {}
        try:
            history = json.loads(request.form.get("history") or "[]")
        except Exception:
            history = []

        file_obj = request.files.get("file")
        if file_obj and file_obj.filename:
            uploaded_filename = file_obj.filename
            uploaded_products, uploaded_raw_text = parse_uploaded_file(file_obj, snapshot["categorie_nomi"])
    else:
        data = request.get_json(silent=True) or {}
        user_message = (data.get("message") or "").strip()
        page_context = data.get("page_context") or {}
        history = data.get("history") or []
        if "auto_execute" in data:
            auto_execute = bool(data.get("auto_execute"))

    api_key, _ = get_openai_config()
    if api_key:
        choice, err = call_openai_agent(user_message, page_context, snapshot, uploaded_products, uploaded_raw_text, history=history)
        if choice:
            tool_calls = choice.get("tool_calls") or []
            if tool_calls:
                tc = tool_calls[0]["function"]
                fn_name = tc.get("name")
                try:
                    fn_args = json.loads(tc.get("arguments") or "{}")
                except Exception:
                    fn_args = {}
                if "raw_text" not in fn_args and uploaded_raw_text:
                    fn_args["raw_text"] = uploaded_raw_text
                if "filename" not in fn_args and uploaded_filename:
                    fn_args["filename"] = uploaded_filename
                result = build_action_from_intent(fn_name, fn_args, snapshot, page_context, uploaded_products, auto_execute)
                if result:
                    return jsonify({"ok": True, **result})
            content = choice.get("content")
            if content:
                return jsonify({"ok": True, "reply": content, "pending_action": None})

    result = local_smart_router(
        user_message,
        page_context,
        snapshot,
        uploaded_products,
        auto_execute,
        uploaded_raw_text=uploaded_raw_text,
        history=history,
        uploaded_filename=uploaded_filename,
    )
    return jsonify({"ok": True, **result})


@ai_agent_bp.route("/api/ai-agent/execute", methods=["POST"])
def api_ai_agent_execute():
    if not session.get("logged_in"):
        return jsonify({"ok": False, "error": "Non autorizzato"}), 401

    data = request.get_json(silent=True) or {}
    if not data.get("type"):
        return jsonify({"ok": False, "error": "Tipo di azione mancante."}), 400

    try:
        res = execute_batch_action_internal(data)
        return jsonify(res), (200 if res.get("ok") else 400)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"ok": False, "error": f"Errore durante l'esecuzione: {str(e)}"}), 500
