import os
from dotenv import load_dotenv

# ============================
# PATH STATIC E PLACEHOLDER
# ============================
BASE_DIR = os.path.abspath(os.path.dirname(__file__))  # __project_root
load_dotenv(os.path.join(BASE_DIR, '.env'))

import json
import sqlite3
from functools import wraps
from contextlib import contextmanager
from flask import Flask, render_template, request, redirect, url_for, flash, session, abort, jsonify, Response, send_file
from flask_sqlalchemy import SQLAlchemy
from datetime import datetime, timedelta
from jinja2 import FileSystemLoader
from collections import defaultdict
from werkzeug.utils import secure_filename
from dateutil.relativedelta import relativedelta
from PIL import Image, ImageDraw
import psycopg2
from psycopg2.extras import RealDictCursor
import re
import time
import traceback
from pathlib import Path
import requests
import pdfplumber
import tempfile

TEMPLATES_DIR = os.path.join(BASE_DIR, "_templates")  # cartella _templates dentro __project_root

# Static si trova in ../gestionale/static
STATIC_DIR = os.path.abspath(os.path.join(BASE_DIR, "..", "gestionale", "static"))
NO_IMAGE_PATH = os.path.join(STATIC_DIR, "no-image.png")

# 🔹 Crea immagine placeholder se non esiste
if not os.path.exists(NO_IMAGE_PATH):
    os.makedirs(STATIC_DIR, exist_ok=True)
    img = Image.new("RGB", (100, 100), color=(220, 220, 220))  # grigio chiaro
    draw = ImageDraw.Draw(img)
    draw.text((10, 40), "No Img", fill=(100, 100, 100))
    img.save(NO_IMAGE_PATH)
    print("✅ Immagine placeholder no-image.png creata automaticamente")

# ============================
# CONFIGURAZIONE FLASK
# ============================
app = Flask(
    __name__,
    template_folder=TEMPLATES_DIR,
    static_folder=STATIC_DIR
)

# Forza loader Jinja sulla cartella corretta e abilita auto-reload dei template
app.jinja_loader = FileSystemLoader(TEMPLATES_DIR)
app.config['TEMPLATES_AUTO_RELOAD'] = True
app.jinja_env.auto_reload = True

# Secret key per session
app.secret_key = 'la_tua_chiave_segreta_sicura'

# SQLAlchemy (for VolantinoBeta and new features)
db_url = os.environ.get("DATABASE_URL", "")
if db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql://", 1)

# Se DATABASE_URL è presente usa PostgreSQL (su Render e locale), altrimenti SQLite locale
if db_url:
    app.config["SQLALCHEMY_DATABASE_URI"] = db_url
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"connect_args": {"connect_timeout": 3}}
else:
    app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///" + os.path.join(BASE_DIR, "gestionale.db")
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
db = SQLAlchemy(app)

class VolantinoBeta(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(255), nullable=False)
    layout_json = db.Column(db.Text, nullable=False)
    thumbnail = db.Column(db.Text)
    tipo = db.Column(db.String(50), default='volantino')
    creato_il = db.Column(db.DateTime, default=datetime.utcnow)
    aggiornato_il = db.Column(db.DateTime)

try:
    with app.app_context():
        db.create_all()
except Exception as _e_sa:
    print(f"Warning db.create_all(): {_e_sa}")

# Additional Config
app.config["UPLOAD_FOLDER_VOLANTINI"] = os.path.join(STATIC_DIR, "uploads", "volantini")
app.config["UPLOAD_FOLDER_PROMO"] = os.path.join(STATIC_DIR, "uploads", "promo")
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024


# ============================
# UPLOAD CATEGORIE
# ============================
CATEGORIE_UPLOAD_FOLDER = os.path.join(STATIC_DIR, 'uploads', 'categorie')
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif'}
os.makedirs(CATEGORIE_UPLOAD_FOLDER, exist_ok=True)

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

# ============================
# DEBUG
# ============================
print("DEBUG - BASE_DIR:", BASE_DIR)
print("DEBUG - STATIC_DIR:", STATIC_DIR)
print("DEBUG - TEMPLATES_DIR:", TEMPLATES_DIR)
print("DEBUG - app.jinja_loader searchpath:", app.jinja_loader.searchpath)
if os.path.exists(TEMPLATES_DIR):
    print("DEBUG - os.listdir(TEMPLATES_DIR):", os.listdir(TEMPLATES_DIR))
else:
    print("⚠️ DEBUG - TEMPLATES_DIR non trovato:", TEMPLATES_DIR)

# ============================
# CONTEXT PROCESSOR
# ============================
@app.context_processor
def inject_now():
    """Rende disponibile current_year in tutti i template"""
    return {'current_year': datetime.now().year}

@app.after_request
def add_cors_headers(response):
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS, PUT, DELETE'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, X-Requested-With'
    return response

# ============================
# DATABASE POSTGRESQL
# ============================
# Legge la URL del database da variabile d'ambiente (Render)
DATABASE_URL = os.environ.get('DATABASE_URL')  # es. postgres://user:pass@host:port/dbname

class SQLiteCursorWrapper:
    """Adatta un cursor SQLite a essere compatibile con psycopg2 RealDictCursor."""
    def __init__(self, cursor):
        self._cursor = cursor
        self._last_returning = None

    def execute(self, query, params=None):
        import re as _re
        query = _re.sub(r'%s', '?', query)
        query = _re.sub(r'make_date\(([^,]+),\s*([^,]+),\s*1\)',
                        r"date(printf('%04d-%02d-01', \1, \2))", query)
        query = _re.sub(r'\bSERIAL\s+PRIMARY\s+KEY\b', 'INTEGER PRIMARY KEY AUTOINCREMENT', query, flags=_re.IGNORECASE)
        returning_match = _re.search(r'\s+RETURNING\s+(\w+)', query, flags=_re.IGNORECASE)
        returning_col = returning_match.group(1) if returning_match else None
        query = _re.sub(r'\s+RETURNING\s+\w+', '', query, flags=_re.IGNORECASE)
        self._last_returning = None
        if params is not None:
            self._cursor.execute(query, params)
        else:
            self._cursor.execute(query)
        if returning_col:
            self._last_returning = {returning_col: self._cursor.lastrowid}

    def executemany(self, query, seq_of_parameters):
        import re as _re
        query = _re.sub(r'%s', '?', query)
        query = _re.sub(r'make_date\(([^,]+),\s*([^,]+),\s*1\)',
                        r"date(printf('%04d-%02d-01', \1, \2))", query)
        query = _re.sub(r'\bSERIAL\s+PRIMARY\s+KEY\b', 'INTEGER PRIMARY KEY AUTOINCREMENT', query, flags=_re.IGNORECASE)
        query = _re.sub(r'\s+RETURNING\s+\w+', '', query, flags=_re.IGNORECASE)
        self._last_returning = None
        self._cursor.executemany(query, seq_of_parameters)

    def _conv(self, row):
        if not row: return row
        d = dict(row)
        for k,v in list(d.items()):
            kl = k.lower()
            if kl.startswith("coalesce("): d["coalesce"] = v
            elif kl.startswith("sum("): d["sum"] = v
        return d

    def fetchone(self):
        if self._last_returning is not None:
            ret = self._last_returning
            self._last_returning = None
            return ret
        return self._conv(self._cursor.fetchone())

    def fetchall(self):
        if self._last_returning is not None:
            ret = [self._last_returning]
            self._last_returning = None
            return ret
        return [self._conv(r) for r in (self._cursor.fetchall() or [])]

    def __iter__(self):
        for row in self._cursor: yield self._conv(row)

    @property
    def lastrowid(self): return self._cursor.lastrowid
    def close(self): self._cursor.close()
    def __getattr__(self, name): return getattr(self._cursor, name)

class SQLiteConnWrapper:
    """Adatta una connessione SQLite a essere compatibile con psycopg2."""
    def __init__(self, conn):
        self._conn = conn
    def cursor(self, cursor_factory=None):
        return SQLiteCursorWrapper(self._conn.cursor())
    def execute(self, query, params=None):
        cur = self.cursor(); cur.execute(query, params); return cur
    def commit(self): self._conn.commit()
    def rollback(self): self._conn.rollback()
    def close(self): self._conn.close()

@contextmanager
def get_db():
    """Connessione DB. Tenta PostgreSQL; se non configurata o offline usa gestionale.db (SQLite)."""
    conn = None
    if DATABASE_URL:
        try:
            conn = psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor, connect_timeout=4)
        except (psycopg2.OperationalError, psycopg2.Error) as e:
            print(f"⚠️ POSTGRESQL non disponibile: {e}")
            print("⚠️ Uso SQLite locale (gestionale.db)")
            conn = None

    if conn is not None:
        try:
            yield conn
        finally:
            try:
                conn.close()
            except Exception:
                pass
        return

    sqlite_raw = sqlite3.connect(os.path.join(BASE_DIR, 'gestionale.db'))
    sqlite_raw.row_factory = sqlite3.Row
    conn = SQLiteConnWrapper(sqlite_raw)
    try:
        yield conn
    finally:
        if conn:
            conn.close()


# ============================
# LOGIN WRAPPER
# ============================
USERNAME = 'admin'
PASSWORD = 'password123'

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get('logged_in'):
            flash("Devi effettuare il login per accedere.", "warning")
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function

# ============================
# TEST ROUTE
# ============================
@app.route('/test-login')
def test_login():
    return render_template('00_login.html')

# ============================
# LOGIN / LOGOUT ROUTE
# ============================
@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '').strip()
        if username == USERNAME and password == PASSWORD:
            session['logged_in'] = True
            flash(f'Benvenuto {username}!', 'success')
            return redirect(url_for('index'))
        else:
            flash('Credenziali non valide', 'danger')
            return render_template('00_login.html')
    return render_template('00_login.html')

@app.route('/logout')
def logout():
    session.clear()
    flash('Sei stato disconnesso con successo.', 'success')
    return redirect(url_for('login'))

@app.route('/test')
@login_required
def test():
    return "Test OK"

# ============================
# TEMPLATE FILTER
# ============================
@app.template_filter('mese_nome')
def mese_nome_filter(mese_num):
    mesi = [
        "gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno",
        "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre"
    ]
    try:
        return mesi[int(mese_num)-1]
    except (IndexError, ValueError, TypeError):
        return mese_num

def ordina_fatturato_mensile(fatturato_dict):
    def keyfunc(item):
        mese_anno = item[0]
        try:
            return datetime.strptime(mese_anno, "%m/%Y")
        except Exception:
            return datetime.min
    return sorted(fatturato_dict.items(), key=keyfunc)

# ============================
# INIZIALIZZAZIONE DATABASE
# ============================
def init_db():
    statements = [
        '''CREATE TABLE IF NOT EXISTS zone (
            id SERIAL PRIMARY KEY,
            nome TEXT NOT NULL UNIQUE
        )''',
        '''CREATE TABLE IF NOT EXISTS categorie (
            id SERIAL PRIMARY KEY,
            nome TEXT NOT NULL UNIQUE
        )''',
        '''CREATE TABLE IF NOT EXISTS prodotti (
            id SERIAL PRIMARY KEY,
            nome TEXT NOT NULL,
            categoria_id INTEGER REFERENCES categorie(id)
        )''',
        '''CREATE TABLE IF NOT EXISTS clienti (
            id SERIAL PRIMARY KEY,
            nome TEXT NOT NULL,
            zona TEXT NOT NULL,
            fatturato_totale REAL DEFAULT 0,
            data_registrazione TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )''',
        '''CREATE TABLE IF NOT EXISTS fatturato (
            id SERIAL PRIMARY KEY,
            cliente_id INTEGER NOT NULL REFERENCES clienti(id),
            prodotto_id INTEGER REFERENCES prodotti(id),
            quantita INTEGER NOT NULL DEFAULT 0,
            mese INTEGER NOT NULL,
            anno INTEGER NOT NULL,
            totale REAL NOT NULL
        )''',
        '''CREATE TABLE IF NOT EXISTS clienti_prodotti (
            cliente_id INTEGER NOT NULL REFERENCES clienti(id) ON DELETE CASCADE,
            prodotto_id INTEGER NOT NULL REFERENCES prodotti(id) ON DELETE CASCADE,
            PRIMARY KEY (cliente_id, prodotto_id)
        )''',
        '''CREATE TABLE IF NOT EXISTS prodotti_rimossi (
            id SERIAL PRIMARY KEY,
            prodotto_id INTEGER NOT NULL REFERENCES prodotti(id),
            data_rimozione TIMESTAMP NOT NULL
        )''',
        '''CREATE TABLE IF NOT EXISTS promo_scadenze_prodotti (
            id SERIAL PRIMARY KEY,
            codice TEXT,
            nome TEXT,
            prezzo REAL,
            um TEXT,
            scadenza TEXT,
            quantita TEXT,
            prodotto_id INTEGER REFERENCES prodotti(id) ON DELETE SET NULL
        )''',
        '''CREATE TABLE IF NOT EXISTS fatturato_settimanale (
            id SERIAL PRIMARY KEY,
            cliente_id INTEGER NOT NULL REFERENCES clienti(id) ON DELETE CASCADE,
            settimana INTEGER NOT NULL,
            anno INTEGER NOT NULL,
            totale REAL NOT NULL DEFAULT 0,
            note TEXT,
            data_inserimento TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )''',
        '''CREATE TABLE IF NOT EXISTS acquisti_settimanali_pdf (
            id SERIAL PRIMARY KEY,
            cliente_id INTEGER NOT NULL REFERENCES clienti(id) ON DELETE CASCADE,
            settimana INTEGER NOT NULL,
            anno INTEGER NOT NULL,
            nome_file TEXT,
            data_caricamento TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )''',
        '''CREATE TABLE IF NOT EXISTS acquisti_settimanali_dettaglio (
            id SERIAL PRIMARY KEY,
            cliente_id INTEGER NOT NULL REFERENCES clienti(id) ON DELETE CASCADE,
            settimana INTEGER NOT NULL,
            anno INTEGER NOT NULL,
            prodotto_id INTEGER REFERENCES prodotti(id) ON DELETE CASCADE,
            codice_pdf TEXT,
            nome_pdf TEXT,
            um_pdf TEXT,
            prezzo_pdf REAL DEFAULT 0,
            quantita INTEGER DEFAULT 1
        )''',
        '''CREATE TABLE IF NOT EXISTS comparazioni_listini (
            id SERIAL PRIMARY KEY,
            cliente_id INTEGER REFERENCES clienti(id) ON DELETE SET NULL,
            cliente_nome TEXT NOT NULL,
            titolo TEXT NOT NULL,
            note TEXT,
            totale_volume_kg REAL DEFAULT 0,
            totale_attuale_mese REAL DEFAULT 0,
            totale_nuovo_mese REAL DEFAULT 0,
            risparmio_mese REAL DEFAULT 0,
            risparmio_anno REAL DEFAULT 0,
            percentuale_risparmio REAL DEFAULT 0,
            dati_json TEXT NOT NULL,
            creato_il TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            aggiornato_il TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )'''
    ]

    with get_db() as db:
        cur = db.cursor()
        for stmt in statements:
            try:
                cur.execute(stmt)
                db.commit()
            except Exception as _e:
                print(f"init_db statement warning: {_e}")
                try:
                    db.rollback()
                except Exception:
                    pass
        try:
            cur.execute("ALTER TABLE clienti_prodotti ADD COLUMN potenziale BOOLEAN DEFAULT FALSE")
            db.commit()
        except Exception:
            try: db.rollback()
            except Exception: pass

        for alt_stmt in [
            "ALTER TABLE fatturato ADD COLUMN prodotto_id INTEGER",
            "ALTER TABLE fatturato ADD COLUMN quantita INTEGER DEFAULT 0",
            "ALTER TABLE fatturato_settimanale ADD COLUMN data_inizio DATE",
            "ALTER TABLE fatturato_settimanale ADD COLUMN data_fine DATE",
            "ALTER TABLE fatturato_settimanale ADD COLUMN mese INTEGER",
            "ALTER TABLE acquisti_settimanali_pdf ADD COLUMN data_inizio DATE",
            "ALTER TABLE acquisti_settimanali_pdf ADD COLUMN data_fine DATE",
            "ALTER TABLE acquisti_settimanali_dettaglio ADD COLUMN update_id INTEGER",
            "ALTER TABLE acquisti_settimanali_dettaglio ADD COLUMN data_inizio DATE",
            "ALTER TABLE acquisti_settimanali_dettaglio ADD COLUMN data_fine DATE",
            "ALTER TABLE promo_scadenze_prodotti ADD COLUMN scadenza TEXT",
            "ALTER TABLE promo_scadenze_prodotti ADD COLUMN quantita TEXT",
            "ALTER TABLE prodotti ADD COLUMN codice TEXT",
            "ALTER TABLE prodotti ADD COLUMN prezzo NUMERIC",
            "ALTER TABLE prodotti ADD COLUMN prezzo_con_simbolo TEXT",
            "ALTER TABLE prodotti ADD COLUMN is_promo_mensile BOOLEAN DEFAULT FALSE",
            "ALTER TABLE prodotti ADD COLUMN immagine TEXT",
            "ALTER TABLE prodotti ADD COLUMN img_zoom NUMERIC DEFAULT 1.0",
            "ALTER TABLE prodotti ADD COLUMN img_pos_x INTEGER DEFAULT 50",
            "ALTER TABLE prodotti ADD COLUMN img_pos_y INTEGER DEFAULT 50",
            """CREATE TABLE IF NOT EXISTS promozioni_pdf (
                id SERIAL PRIMARY KEY,
                prodotto_id INTEGER,
                data_caricamento TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                tipo VARCHAR(50),
                prezzo VARCHAR(50),
                scadenza TEXT
            )""",
            """CREATE TABLE IF NOT EXISTS volantini_beta (
                id SERIAL PRIMARY KEY,
                nome TEXT NOT NULL,
                layout_json TEXT NOT NULL,
                tipo TEXT DEFAULT 'volantino',
                thumbnail TEXT,
                creato_il TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
            """CREATE TABLE IF NOT EXISTS volantini_sfondi (
                id SERIAL PRIMARY KEY,
                nome TEXT NOT NULL,
                immagine TEXT NOT NULL,
                data_creazione TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
            """CREATE TABLE IF NOT EXISTS volantini_impostazioni (
                id SERIAL PRIMARY KEY,
                chiave TEXT UNIQUE NOT NULL,
                valore TEXT,
                aggiornato_il TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
            "ALTER TABLE clienti ADD COLUMN IF NOT EXISTS fatturato_stimato_mensile REAL DEFAULT 0"
        ]:
            try:
                cur.execute(alt_stmt)
                db.commit()
            except Exception:
                try: db.rollback()
                except Exception: pass

        try:
            _sync_canonical_cats_app(db)
        except Exception as _ce_sync:
            print(f"Canonical categories sync warning: {_ce_sync}")
            try: db.rollback()
            except Exception: pass


def _sync_canonical_cats_app(conn):
    """Sincronizza la tabella categorie alle sole 6 categorie merceologiche ufficiali."""
    from volantini_3_ai import sync_canonical_categories
    return sync_canonical_categories(conn)


def _resolve_canonical_cat_id_app(conn, raw_cat="", nome="", descrizione="", cat_cache=None, cur=None):
    """Risolve sempre una delle 6 categorie ufficiali senza creare categorie non canoniche."""
    from volantini_3_ai import classify_canonical_category, sync_canonical_categories
    canon_name = classify_canonical_category(raw_cat, nome, descrizione)
    if cat_cache:
        for k in (canon_name, canon_name.lower(), canon_name.upper()):
            if k in cat_cache and cat_cache[k]:
                return cat_cache[k], canon_name
    active_cur = cur if cur is not None else (conn.cursor() if conn is not None else None)
    if active_cur is not None:
        active_cur.execute("SELECT id FROM categorie WHERE UPPER(TRIM(nome)) = %s LIMIT 1", (canon_name,))
        row = active_cur.fetchone()
        if row:
            cid = row["id"] if isinstance(row, dict) else row[0]
            if isinstance(cat_cache, dict):
                cat_cache[canon_name] = cid
                cat_cache[canon_name.lower()] = cid
            return cid, canon_name
    if conn is not None:
        cmap = sync_canonical_categories(conn)
        if isinstance(cat_cache, dict):
            for k_c, v_c in cmap.items():
                cat_cache[k_c] = v_c
                cat_cache[k_c.lower()] = v_c
        return cmap[canon_name], canon_name
    return None, canon_name

def aggiorna_fatturato_totale(id, cur=None):
    query = '''
        UPDATE clienti SET fatturato_totale = (
            SELECT COALESCE(SUM(totale), 0) FROM (
                SELECT totale FROM fatturato WHERE cliente_id = %s
                UNION ALL
                SELECT totale FROM fatturato_settimanale WHERE cliente_id = %s
            ) AS t
        ) WHERE id = %s
    '''
    try:
        if cur:
            cur.execute(query, (id, id, id))
        else:
            with get_db() as db:
                cur_db = db.cursor()
                cur_db.execute(query, (id, id, id))
                db.commit()
    except Exception as _e:
        print(f"aggiorna_fatturato_totale fallback warning: {_e}")
        query_fb = '''
            UPDATE clienti SET fatturato_totale = (
                SELECT COALESCE(SUM(totale), 0) FROM fatturato WHERE cliente_id = %s
            ) WHERE id = %s
        '''
        if cur:
            cur.execute(query_fb, (id, id))
        else:
            with get_db() as db:
                cur_db = db.cursor()
                cur_db.execute(query_fb, (id, id))
                db.commit()

def _get_client_dynamic_statuses_detailed(cur, oggi=None):
    """Restituisce {cliente_id: {'stato': ..., 'ultimo_acquisto': date|None, 'giorni_senza_acquisto': int|None}} in tempo reale."""
    from ai_agent import compute_client_dynamic_statuses
    return compute_client_dynamic_statuses(cur, oggi=oggi)


def _get_client_dynamic_statuses(cur, oggi=None):
    """Restituisce {cliente_id: 'attivo'|'bloccato'|'inattivo'} coerente in tutto il gestionale."""
    details = _get_client_dynamic_statuses_detailed(cur, oggi=oggi)
    return {cid: info["stato"] for cid, info in details.items()}

try:
    init_db()
except Exception as _e:
    print(f"Db init status: {_e}")

# ============================
# ROUTE PRINCIPALE
# ============================
@app.route('/')
@login_required
def index():
    with get_db() as db:
        cur = db.cursor()
        now = datetime.now()
        mese_corrente = now.month
        anno_corrente = now.year

        primo_giorno_mese_corrente = datetime(anno_corrente, mese_corrente, 1)
        primo_giorno_prossimo_mese = primo_giorno_mese_corrente + relativedelta(months=1)

        # Fatturato totale corrente
        cur.execute('SELECT COALESCE(SUM(totale),0) as totale FROM fatturato WHERE mese=%s AND anno=%s',
                    (mese_corrente, anno_corrente))
        fatturato_corrente = cur.fetchone()['totale']

        # Fatturato precedente
        dt_mese_prec = primo_giorno_mese_corrente - relativedelta(months=1)
        mese_prec = dt_mese_prec.month
        anno_prec = dt_mese_prec.year
        cur.execute('SELECT COALESCE(SUM(totale),0) as totale FROM fatturato WHERE mese=%s AND anno=%s',
                    (mese_prec, anno_prec))
        fatturato_precedente = cur.fetchone()['totale']

        # Fatturato due mesi fa
        dt_due_fa = primo_giorno_mese_corrente - relativedelta(months=2)
        mese_due_fa = dt_due_fa.month
        anno_due_fa = dt_due_fa.year
        cur.execute('SELECT COALESCE(SUM(totale),0) as totale FROM fatturato WHERE mese=%s AND anno=%s',
                    (mese_due_fa, anno_due_fa))
        fatturato_due_mesi_fa = cur.fetchone()['totale']

        variazione_fatturato = None
        if fatturato_due_mesi_fa != 0:
            variazione_fatturato = ((fatturato_precedente - fatturato_due_mesi_fa) / fatturato_due_mesi_fa) * 100

        # Clienti nuovi
        cur.execute('''
            SELECT id, nome, zona, data_registrazione
            FROM clienti
            WHERE data_registrazione >= %s AND data_registrazione < %s
        ''', (primo_giorno_mese_corrente, primo_giorno_prossimo_mese))
        clienti_nuovi_rows = cur.fetchall()

        clienti_nuovi_dettaglio = [
            {'id': c['id'], 'nome': c['nome'], 'data_registrazione': c['data_registrazione']}
            for c in clienti_nuovi_rows
        ]
        clienti_nuovi = len(clienti_nuovi_rows)

        # Stato clienti in tempo reale (attivo nel mese, bloccato < 60gg, inattivo >= 60gg)
        status_details = _get_client_dynamic_statuses_detailed(cur)
        cur.execute('SELECT id, nome FROM clienti ORDER BY nome')
        clienti_status_rows = cur.fetchall()

        clienti_bloccati_dettaglio = []
        clienti_bloccati_inattivi_dettaglio = []
        has_active_or_blocked_clients = False

        for row in clienti_status_rows:
            cid = row['id']
            info = status_details.get(cid, {'stato': 'inattivo', 'ultimo_acquisto': None, 'giorni_senza_acquisto': None})
            stato = info['stato']
            last_dt = info['ultimo_acquisto']
            giorni_senza = info['giorni_senza_acquisto']

            if stato in ('attivo', 'bloccato'):
                has_active_or_blocked_clients = True
            if stato == 'bloccato':
                clienti_bloccati_dettaglio.append({
                    'id': cid,
                    'nome': row['nome'],
                    'ultimo_fatturato': last_dt,
                    'giorni_senza_acquisto': giorni_senza,
                })
            if stato in ('bloccato', 'inattivo'):
                clienti_bloccati_inattivi_dettaglio.append({
                    'id': cid,
                    'nome': row['nome'],
                    'stato': stato,
                    'ultimo_fatturato': last_dt,
                    'giorni_senza_acquisto': giorni_senza,
                })

        # Prodotti inseriti
        cur.execute('''
            SELECT c.nome AS cliente, p.nome AS prodotto, cp.data_operazione
            FROM clienti_prodotti cp
            JOIN clienti c ON cp.cliente_id = c.id
            JOIN prodotti p ON cp.prodotto_id = p.id
            WHERE cp.lavorato = TRUE
              AND cp.data_operazione >= %s AND cp.data_operazione < %s
        ''', (primo_giorno_mese_corrente, primo_giorno_prossimo_mese))
        prodotti_inseriti_rows = cur.fetchall()
        prodotti_inseriti = [
            {'cliente': r['cliente'], 'prodotto': r['prodotto'], 'data_operazione': r['data_operazione']}
            for r in prodotti_inseriti_rows
        ]

        # Prodotti rimossi
        cur.execute('''
            SELECT c.nome AS cliente, p.nome AS prodotto, pr.data_rimozione
            FROM prodotti_rimossi pr
            JOIN prodotti p ON pr.prodotto_id = p.id
            JOIN clienti_prodotti cp ON cp.prodotto_id = p.id
            JOIN clienti c ON cp.cliente_id = c.id
            WHERE pr.data_rimozione >= %s AND pr.data_rimozione < %s
        ''', (primo_giorno_mese_corrente, primo_giorno_prossimo_mese))
        prodotti_rimossi_rows = cur.fetchall()
        prodotti_rimossi = [
            {'cliente': r['cliente'], 'prodotto': r['prodotto'], 'data_operazione': r['data_rimozione']}
            for r in prodotti_rimossi_rows
        ]

        # Fatturato ultimi 12 mesi
        cur.execute('''
            SELECT anno, mese, COALESCE(SUM(totale),0) as totale
            FROM fatturato
            GROUP BY anno, mese
            ORDER BY anno DESC, mese DESC
            LIMIT 12
        ''')
        fatturato_mensile_rows = cur.fetchall()
        fatturato_mensile = {f"{r['anno']}-{r['mese']:02}": r['totale'] for r in reversed(fatturato_mensile_rows)}

        # Fatturato per zona
        cur.execute('''
            SELECT COALESCE(c.zona, 'Sconosciuta') AS zona, COALESCE(SUM(f.totale),0) AS totale
            FROM fatturato f
            JOIN clienti c ON f.cliente_id = c.id
            GROUP BY c.zona
            ORDER BY zona
        ''')
        fatturato_per_zona_rows = cur.fetchall()
        fatturato_per_zona = {r['zona']: float(r['totale']) for r in fatturato_per_zona_rows}

        # Visite di oggi
        oggi_data = now.date()
        cur.execute('''
            SELECT v.id, c.nome as cliente_nome, v.ora_visita, v.completata 
            FROM visite v 
            JOIN clienti c ON v.cliente_id = c.id 
            WHERE v.data_visita = %s
            ORDER BY v.ora_visita DESC
        ''', (oggi_data,))
        visite_oggi = cur.fetchall()

        # Notifiche (solo se ci sono clienti attivi/bloccati, ignorando gli inattivi)
        notifiche = []
        if fatturato_corrente == 0 and has_active_or_blocked_clients:
            notifiche.append({
                "id": "fatturato_mancante",
                "titolo": "Fatturato Mancante",
                "descrizione": "Fatturato del mese corrente non ancora inserito per i clienti attivi.",
                "data": datetime.now(),
                "tipo": "danger",
                "letto": False
            })

    return render_template(
        '02_index.html',
        variazione_fatturato=variazione_fatturato,
        clienti_nuovi=clienti_nuovi_dettaglio,
        clienti_nuovi_count=len(clienti_nuovi_dettaglio),
        clienti_bloccati=clienti_bloccati_dettaglio,
        clienti_inattivi=[c for c in clienti_bloccati_inattivi_dettaglio if c['stato'] == 'inattivo'],
        prodotti_inseriti=prodotti_inseriti,
        prodotti_rimossi=prodotti_rimossi,
        fatturato_mensile=fatturato_mensile,
        fatturato_per_zona=fatturato_per_zona,
        visite_oggi=visite_oggi,
        notifiche=notifiche
    )


# ============================
# ROUTE CLIENTI
# ============================

@app.route('/clienti')
@login_required
def clienti():
    zona_filtro = request.args.get('zona')
    order = request.args.get('order', 'zona')
    search = request.args.get('search', '').strip().lower()

    oggi = datetime.today()
    mese_corrente = oggi.month
    anno_corrente = oggi.year
    primo_del_mese = datetime(anno_corrente, mese_corrente, 1)
    dt_prec = primo_del_mese - relativedelta(months=1)
    dt_due = primo_del_mese - relativedelta(months=2)
    mese_prec, anno_prec = dt_prec.month, dt_prec.year
    mese_due_fa, anno_due_fa = dt_due.month, dt_due.year

    with get_db() as db:
        cur = db.cursor()
        status_details = _get_client_dynamic_statuses_detailed(cur)
        # Singola query ottimizzata per estrarre i clienti, dati commerciali e il fatturato aggregato
        query = '''
            SELECT 
                c.id, 
                c.nome, 
                c.zona,
                c.telefono,
                COALESCE(c.stato, '') AS stato_db,
                c.giorno_visita_standard,
                c.giorni_consegna_standard,
                c.ora_visita_standard,
                c.frequenza_visita,
                COALESCE(c.fatturato_stimato_mensile, 0) AS fatturato_stimato_mensile,
                COALESCE(SUM(f.totale), 0) AS fatturato_totale,
                COALESCE(SUM(CASE WHEN f.mese = %s AND f.anno = %s THEN f.totale ELSE 0 END), 0) AS totale_mese_corrente,
                COALESCE(SUM(CASE WHEN f.mese = %s AND f.anno = %s THEN f.totale ELSE 0 END), 0) AS totale_mese_prec,
                COALESCE(SUM(CASE WHEN f.mese = %s AND f.anno = %s THEN f.totale ELSE 0 END), 0) AS totale_due_mesi_fa
            FROM clienti c
            LEFT JOIN fatturato f ON c.id = f.cliente_id
        '''
        condizioni = []
        params = [
            mese_corrente, anno_corrente,
            mese_prec, anno_prec,
            mese_due_fa, anno_due_fa
        ]

        if zona_filtro:
            condizioni.append('c.zona = %s')
            params.append(zona_filtro)
        if search:
            condizioni.append('LOWER(c.nome) LIKE %s')
            params.append(f'%{search}%')
            
        if condizioni:
            query += ' WHERE ' + ' AND '.join(condizioni)
            
        query += ' GROUP BY c.id, c.nome, c.zona, c.telefono, c.stato, c.giorno_visita_standard, c.giorni_consegna_standard, c.ora_visita_standard, c.frequenza_visita, c.fatturato_stimato_mensile'
        
        cur.execute(query, params)
        clienti_rows = cur.fetchall()

        # Dati lavorazione prodotti e penetrazione categorie
        try:
            cur.execute('''
                SELECT 
                    cp.cliente_id,
                    COUNT(cp.prodotto_id) AS num_prodotti_lavorati,
                    COUNT(DISTINCT p.categoria_id) AS num_categorie_lavorate
                FROM clienti_prodotti cp
                JOIN prodotti p ON cp.prodotto_id = p.id
                WHERE cp.lavorato IS TRUE AND COALESCE(p.eliminato, FALSE) = FALSE
                GROUP BY cp.cliente_id
            ''')
            worked_stats = {r['cliente_id']: r for r in cur.fetchall()}
        except Exception:
            db.rollback()
            worked_stats = {}

        try:
            cur.execute('SELECT COUNT(*) AS total_cat FROM categorie')
            total_categories_count = cur.fetchone()['total_cat'] or 6
        except Exception:
            db.rollback()
            total_categories_count = 6

        giorni_settimana = {'1': 'Lun', '2': 'Mar', '3': 'Mer', '4': 'Gio', '5': 'Ven', '6': 'Sab', '0': 'Dom'}
        giorni_completi = {'1': 'Lunedì', '2': 'Martedì', '3': 'Mercoledì', '4': 'Giovedì', '5': 'Venerdì', '6': 'Sabato', '0': 'Domenica'}

        clienti_list = []
        stati_clienti = {}
        andamento_clienti = {}

        for row in clienti_rows:
            c_id = row['id']
            fatturato_totale = float(row['fatturato_totale'] or 0.0)
            totale_mese_corrente = float(row['totale_mese_corrente'] or 0.0)
            totale_mese_prec = float(row['totale_mese_prec'] or 0.0)
            totale_due_mesi_fa = float(row['totale_due_mesi_fa'] or 0.0)

            st_info = status_details.get(c_id, {'stato': 'inattivo', 'ultimo_acquisto': None, 'giorni_senza_acquisto': None})
            stato = st_info['stato']
            stati_clienti[c_id] = stato

            # Calcola andamento (trend mensile: mese precedente rispetto a due mesi fa)
            if totale_due_mesi_fa > 0:
                andamento = round(((totale_mese_prec - totale_due_mesi_fa) / totale_due_mesi_fa) * 100, 2)
            elif totale_mese_prec > 0:
                andamento = 100.0
            else:
                andamento = 0.0
            andamento_clienti[c_id] = andamento

            # Segmentazione Tier & Potenziale Commerciale
            fatt_stim = float(row.get('fatturato_stimato_mensile') or 0.0)
            if fatturato_totale >= 10000 or fatt_stim >= 2500:
                tier = 'diamond'
                tier_label = 'Diamond'
                tier_badge = '💎 Top Player'
            elif fatturato_totale >= 3000 or fatt_stim >= 1000:
                tier = 'gold'
                tier_label = 'Gold'
                tier_badge = '🥇 Key Client'
            elif fatturato_totale >= 500 or fatt_stim >= 300:
                tier = 'silver'
                tier_label = 'Silver'
                tier_badge = '🥈 Standard'
            else:
                tier = 'bronze'
                tier_label = 'Bronze'
                tier_badge = '🥉 Occasionale'

            num_prod_lav = worked_stats.get(c_id, {}).get('num_prodotti_lavorati', 0)
            num_cat_lav = worked_stats.get(c_id, {}).get('num_categorie_lavorate', 0)
            penetrazione = round((num_cat_lav / total_categories_count) * 100) if total_categories_count > 0 else 0

            # Formattazione giorni consegna e visita
            consegne_raw = (row.get('giorni_consegna_standard') or '').split(',')
            consegne_nomi = [giorni_settimana[d.strip()] for d in consegne_raw if d.strip() in giorni_settimana]
            scarico_str = ", ".join(consegne_nomi) if consegne_nomi else None

            g_visita = str(row.get('giorno_visita_standard') or '')
            visita_str = None
            if g_visita in giorni_completi:
                visita_str = giorni_completi[g_visita]
                if row.get('ora_visita_standard'):
                    visita_str += f" ore {str(row.get('ora_visita_standard'))[:5]}"

            tel = row.get('telefono') or ''
            tel_clean = re.sub(r'[^0-9]', '', tel)

            clienti_list.append({
                'id': c_id,
                'nome': row['nome'],
                'zona': row['zona'],
                'telefono': tel,
                'tel_clean': tel_clean,
                'scarico_str': scarico_str,
                'visita_str': visita_str,
                'tier': tier,
                'tier_label': tier_label,
                'tier_badge': tier_badge,
                'num_prodotti_lavorati': num_prod_lav,
                'num_categorie_lavorate': num_cat_lav,
                'total_categories_count': total_categories_count,
                'penetrazione_categorie': penetrazione,
                'fatturato_stimato_mensile': fatt_stim,
                'fatturato_totale': fatturato_totale,
                'fatturato_corrente': totale_mese_corrente,
                'fatturato_precedente': totale_mese_prec,
                'fatturato_due_mesi_fa': totale_due_mesi_fa,
                'andamento': andamento,
                'stato': stato,
                'ultimo_acquisto': st_info.get('ultimo_acquisto'),
                'giorni_senza_acquisto': st_info.get('giorni_senza_acquisto'),
            })

        clienti_per_zona = defaultdict(list)
        fatturato_per_zona = defaultdict(float)

        for c in clienti_list:
            clienti_per_zona[c['zona']].append(c)
            fatturato_per_zona[c['zona'] or 'Zona Non Specificata'] += float(c['fatturato_totale'] or 0.0)

        cur.execute('SELECT DISTINCT zona FROM clienti')
        zone = cur.fetchall()
        zone_lista = sorted([z['zona'] for z in zone if z['zona']])

        # Ordinamento dinamico aggiuntivo
        if order == 'fatturato':
            clienti_list.sort(key=lambda c: c['fatturato_totale'], reverse=True)
        elif order == 'potenziale':
            clienti_list.sort(key=lambda c: c['fatturato_stimato_mensile'], reverse=True)
        elif order == 'andamento':
            clienti_list.sort(key=lambda c: c['andamento'], reverse=True)
        elif order == 'nome':
            clienti_list.sort(key=lambda c: c['nome'].lower())

        top_clienti = sorted(clienti_list, key=lambda c: c['fatturato_totale'], reverse=True)[:5]
        clienti_bloccati_list = [c for c in clienti_list if stati_clienti.get(c['id']) == 'bloccato']
        clienti_a_rischio = [c for c in clienti_list if c['stato'] == 'bloccato' or c['andamento'] < -15]
        clienti_in_crescita = [c for c in clienti_list if c['andamento'] > 0]
        clienti_con_potenziale = [c for c in clienti_list if c['fatturato_stimato_mensile'] > 0]

        # Indicatori di Portafoglio Complessivi
        tot_fatturato_portfolio = sum(c['fatturato_totale'] for c in clienti_list)
        media_fatturato_cliente = round(tot_fatturato_portfolio / len(clienti_list), 2) if clienti_list else 0.0
        tot_potenziale_stimato = sum(c['fatturato_stimato_mensile'] for c in clienti_list)

        tier_counts = {
            'diamond': sum(1 for c in clienti_list if c['tier'] == 'diamond'),
            'gold': sum(1 for c in clienti_list if c['tier'] == 'gold'),
            'silver': sum(1 for c in clienti_list if c['tier'] == 'silver'),
            'bronze': sum(1 for c in clienti_list if c['tier'] == 'bronze'),
        }

        tab_attiva = request.args.get('tab', 'lista')

    return render_template(
        '01_clienti/01_clienti.html',
        clienti_per_zona=clienti_per_zona,
        tutti_clienti=clienti_list,
        zone=zone_lista,
        zona_filtro=zona_filtro,
        order=order,
        search=search,
        stati_clienti=stati_clienti,
        andamento_clienti=andamento_clienti,
        fatturato_per_zona=dict(fatturato_per_zona),
        top_clienti=top_clienti,
        clienti_bloccati_list=clienti_bloccati_list,
        clienti_a_rischio=clienti_a_rischio,
        clienti_in_crescita=clienti_in_crescita,
        clienti_con_potenziale=clienti_con_potenziale,
        tot_fatturato_portfolio=tot_fatturato_portfolio,
        media_fatturato_cliente=media_fatturato_cliente,
        tot_potenziale_stimato=tot_potenziale_stimato,
        tier_counts=tier_counts,
        tab_attiva=tab_attiva
    )


@app.route('/clienti/aggiungi', methods=['GET', 'POST'])
@login_required
def nuovo_cliente():
    current_year = datetime.now().year
    with get_db() as db:
        cur = db.cursor()
        cur.execute('SELECT nome FROM zone ORDER BY nome')
        zone = cur.fetchall()
        cur.execute('SELECT * FROM categorie ORDER BY nome')
        categorie = cur.fetchall()
        cur.execute('SELECT p.id, p.nome, p.codice, p.categoria_id FROM prodotti p ORDER BY p.nome')
        prodotti = cur.fetchall()

    if request.method == 'POST':
        nome = request.form.get('nome', '').strip()
        zona = request.form.get('zona', '').strip()
        nuova_zona = request.form.get('nuova_zona', '').strip()

        with get_db() as db:
            cur = db.cursor()
            if zona == 'nuova_zona' and nuova_zona:
                zona = nuova_zona
                cur.execute('SELECT 1 FROM zone WHERE nome=%s', (zona,))
                if not cur.fetchone():
                    cur.execute('INSERT INTO zone (nome) VALUES (%s)', (zona,))

            if not nome:
                flash('Il nome del cliente è obbligatorio.', 'warning')
                return redirect(request.url)

            # Get planning and phone inputs
            consegna_giorni_list = request.form.getlist('consegna_giorni[]')
            giorni_consegna_standard = ",".join(consegna_giorni_list) if consegna_giorni_list else None
            
            giorno_visita_standard = request.form.get('giorno_visita_standard')
            if giorno_visita_standard == "":
                giorno_visita_standard = None
            else:
                giorno_visita_standard = int(giorno_visita_standard)
                
            frequenza_visita = request.form.get('frequenza_visita') or None
            
            ora_visita_standard = request.form.get('ora_visita_standard')
            if not ora_visita_standard:
                ora_visita_standard = None
                
            telefono = request.form.get('telefono', '').strip()
            
            phone_col = _detect_phone_column(cur) or "telefono"
            
            now = datetime.now()
            cur.execute(f'''
                INSERT INTO clienti (nome, zona, data_registrazione, {phone_col}, giorni_consegna_standard, giorno_visita_standard, frequenza_visita, ora_visita_standard) 
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
            ''', (nome, zona, now, telefono, giorni_consegna_standard, giorno_visita_standard, frequenza_visita, ora_visita_standard))
            cliente_id = cur.fetchone()['id']

            prodotti_scelti = request.form.getlist('prodotti[]')
            for prodotto_id in prodotti_scelti:
                cur.execute('''
                    INSERT INTO clienti_prodotti (cliente_id, prodotto_id, lavorato, data_operazione)
                    VALUES (%s,%s,1,%s)
                ''', (cliente_id, prodotto_id, datetime.now()))

            mese = request.form.get('mese')
            anno = request.form.get('anno')
            fatturato_mensile = request.form.get('fatturato_mensile')
            if mese and anno and fatturato_mensile:
                try:
                    cur.execute('INSERT INTO fatturato (cliente_id, mese, anno, totale) VALUES (%s,%s,%s,%s)',
                                (cliente_id, int(mese), int(anno), float(fatturato_mensile)))
                except ValueError:
                    flash('Dati di fatturato non validi.', 'warning')

            db.commit()

        flash('Cliente aggiunto con successo.', 'success')
        return redirect(url_for('clienti'))

    return render_template(
        '01_clienti/02_aggiungi_cliente.html',
        zone=zone,
        categorie=categorie,
        prodotti=prodotti,
        current_year=current_year
    )


@app.route('/clienti/modifica/<int:id>', methods=['GET', 'POST'])
@login_required
def modifica_cliente(id):
    current_datetime = datetime.now()
    with get_db() as db:
        cur = db.cursor()

        # Recupera cliente
        cur.execute('SELECT * FROM clienti WHERE id=%s', (id,))
        cliente = cur.fetchone()
        if not cliente:
            flash('Cliente non trovato.', 'danger')
            return redirect(url_for('clienti'))
        cliente = dict(cliente)
        if cliente.get('ora_visita_standard'):
            cliente['ora_visita_standard_str'] = str(cliente['ora_visita_standard'])[:5]
        else:
            cliente['ora_visita_standard_str'] = ''

        # Zone e categorie
        cur.execute('SELECT * FROM zone ORDER BY nome')
        zone = cur.fetchall()
        cur.execute('SELECT * FROM categorie ORDER BY nome')
        categorie = cur.fetchall()

        # Prodotti
        cur.execute('''
            SELECT p.id, p.nome, p.codice, p.categoria_id, c.nome AS categoria_nome
            FROM prodotti p
            LEFT JOIN categorie c ON p.categoria_id = c.id
            WHERE COALESCE(p.eliminato, FALSE) = FALSE
            ORDER BY c.nome, p.nome
        ''')
        prodotti = cur.fetchall()

        # Prodotti associati al cliente
        cur.execute('''
            SELECT cp.id, cp.prodotto_id, cp.lavorato, cp.potenziale, cp.prezzo_attuale, cp.prezzo_offerta,
                   f.nome AS fornitore
            FROM clienti_prodotti cp
            LEFT JOIN fornitori f ON cp.fornitore_id = f.id
            WHERE cp.cliente_id=%s
        ''', (id,))
        prodotti_assoc = cur.fetchall()

        assoc_dict = {p['prodotto_id']: p for p in prodotti_assoc}
        prodotti_lavorati = [str(p['prodotto_id']) for p in prodotti_assoc if p['lavorato'] == 1 or p['lavorato'] is True]
        prodotti_potenziali = [str(p['prodotto_id']) for p in prodotti_assoc if p['potenziale'] == 1 or p['potenziale'] is True]
        prodotti_non_lavorati = [str(p['prodotto_id']) for p in prodotti_assoc if not p['lavorato'] and not p['potenziale']]
        prezzi_attuali = {str(p['prodotto_id']): p['prezzo_attuale'] for p in prodotti_assoc}
        prezzi_offerta = {str(p['prodotto_id']): p['prezzo_offerta'] for p in prodotti_assoc}
        fornitori = {str(p['prodotto_id']): p['fornitore'] or "" for p in prodotti_assoc}

        # Fatturati cliente
        cur.execute('''
            SELECT id, mese, anno, totale AS importo
            FROM fatturato
            WHERE cliente_id=%s
            ORDER BY anno DESC, mese DESC
        ''', (id,))
        fatturati_storico = cur.fetchall()
        fatturati_cliente = fatturati_storico

        if request.method == 'POST':
            # Aggiorna cliente
            nome = request.form.get('nome', '').strip()
            zona = request.form.get('zona', '').strip()
            nuova_zona = request.form.get('nuova_zona', '').strip()
            if zona == 'nuova_zona' and nuova_zona:
                zona = nuova_zona
                try:
                    cur.execute('INSERT INTO zone (nome) VALUES (%s)', (zona,))
                except:
                    pass
            if not nome:
                flash('Il nome del cliente è obbligatorio.', 'warning')
                return redirect(request.url)
            # Get planning and phone inputs
            consegna_giorni_list = request.form.getlist('consegna_giorni[]')
            giorni_consegna_standard = ",".join(consegna_giorni_list) if consegna_giorni_list else None
            
            giorno_visita_standard = request.form.get('giorno_visita_standard')
            if giorno_visita_standard == "":
                giorno_visita_standard = None
            else:
                giorno_visita_standard = int(giorno_visita_standard)
                
            frequenza_visita = request.form.get('frequenza_visita') or None
            
            ora_visita_standard = request.form.get('ora_visita_standard')
            if not ora_visita_standard:
                ora_visita_standard = None
                
            telefono = request.form.get('telefono', '').strip()
            stato_form = (request.form.get('stato') or cliente.get('stato') or 'automatico').strip().lower()
            if stato_form not in ('automatico', 'attivo', 'bloccato', 'inattivo'):
                stato_form = 'automatico'
            
            phone_col = _detect_phone_column(cur) or "telefono"
            
            cur.execute(f'''
                UPDATE clienti 
                SET nome=%s, zona=%s, {phone_col}=%s, stato=%s, giorni_consegna_standard=%s, giorno_visita_standard=%s, frequenza_visita=%s, ora_visita_standard=%s 
                WHERE id=%s
            ''', (nome, zona, telefono, stato_form, giorni_consegna_standard, giorno_visita_standard, frequenza_visita, ora_visita_standard, id))

            # Aggiorna prodotti (Ottimizzato con pre-caricamento fornitori e dirty-checking)
            prodotti_modificati = request.form.get('prodotti_modificati') == '1'
            if prodotti_modificati:
                cur.execute("SELECT id, nome FROM fornitori")
                fornitori_map = {f["nome"].strip().lower(): f["id"] for f in cur.fetchall()}

                for prodotto in prodotti:
                    pid = str(prodotto['id'])
                    pid_int = prodotto['id']
                    
                    stato = request.form.get(f'stato_associazione[{pid}]', 'no')
                    lavorato = (stato == 'lavorato')
                    potenziale = (stato == 'potenziale')
                    
                    prezzo_att_str = request.form.get(f'prezzo_attuale[{pid}]')
                    prezzo_off_str = request.form.get(f'prezzo_offerta[{pid}]')
                    
                    def to_float_or_none(val):
                        if val is None:
                            return None
                        v = val.strip().replace(',', '.')
                        if not v:
                            return None
                        try:
                            return float(v)
                        except ValueError:
                            return None
                    
                    prezzo_attuale = to_float_or_none(prezzo_att_str)
                    prezzo_offerta = to_float_or_none(prezzo_off_str)
                    
                    f_nome = (request.form.get(f"fornitore[{pid}]") or "").strip()
                    f_id = None
                    if f_nome:
                        f_nome_lower = f_nome.lower()
                        if f_nome_lower in fornitori_map:
                            f_id = fornitori_map[f_nome_lower]
                        else:
                            cur.execute("INSERT INTO fornitori (nome) VALUES (%s) RETURNING id", (f_nome,))
                            f_id = cur.fetchone()["id"]
                            fornitori_map[f_nome_lower] = f_id

                    esiste = assoc_dict.get(pid_int)
                    
                    if esiste:
                        db_lavorato = bool(esiste['lavorato'])
                        db_potenziale = bool(esiste.get('potenziale'))
                        db_prezzo_att = float(esiste['prezzo_attuale']) if esiste['prezzo_attuale'] is not None else None
                        db_prezzo_off = float(esiste['prezzo_offerta']) if esiste['prezzo_offerta'] is not None else None
                        
                        db_fornitore = (esiste['fornitore'] or "").strip().lower()
                        form_fornitore = f_nome.lower()
                        
                        is_dirty = (
                            db_lavorato != lavorato or
                            db_potenziale != potenziale or
                            db_prezzo_att != prezzo_attuale or
                            db_prezzo_off != prezzo_offerta or
                            db_fornitore != form_fornitore
                        )
                        
                        if is_dirty:
                            cur.execute('''
                                UPDATE clienti_prodotti
                                SET lavorato=%s, potenziale=%s, prezzo_attuale=%s, prezzo_offerta=%s, fornitore_id=%s, data_operazione=%s
                                WHERE id=%s
                            ''', (lavorato, potenziale, prezzo_attuale, prezzo_offerta, f_id, datetime.now(), esiste['id']))
                    else:
                        if lavorato or potenziale or prezzo_attuale is not None or prezzo_offerta is not None or f_id is not None:
                            cur.execute('''
                                INSERT INTO clienti_prodotti
                                (cliente_id, prodotto_id, lavorato, potenziale, prezzo_attuale, prezzo_offerta, fornitore_id, data_operazione)
                                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                            ''', (id, pid_int, lavorato, potenziale, prezzo_attuale, prezzo_offerta, f_id, datetime.now()))

            # Aggiorna storico fatturato (Batch/Tabella con Dirty Checking in memoria)
            existing_fatturato = {(r['mese'], r['anno']): (r['id'], float(r['importo'])) for r in fatturati_storico}
            new_records = []
            
            fatturato_json = request.form.get('fatturato_storico_json')
            mesi_list = request.form.getlist('fatt_mese[]')
            anni_list = request.form.getlist('fatt_anno[]')
            importi_list = request.form.getlist('fatt_importo[]')

            if fatturato_json:
                try:
                    records = json.loads(fatturato_json)
                    for r in records:
                        mese_val = int(r.get('mese'))
                        anno_val = int(r.get('anno'))
                        importo_val = float(r.get('importo', 0))
                        new_records.append((mese_val, anno_val, importo_val))
                except Exception as ex:
                    print(f"Errore salvataggio storico fatturato JSON: {ex}")
            else:
                if mesi_list and anni_list and importi_list:
                    for m, a, imp in zip(mesi_list, anni_list, importi_list):
                        if m and a and imp:
                            try:
                                new_records.append((int(m), int(a), float(imp)))
                            except ValueError:
                                pass

            # Esegui dirty checking per inserire, aggiornare o eliminare solo le differenze
            if new_records or fatturato_json or (mesi_list and anni_list and importi_list):
                new_keys = {(r[0], r[1]) for r in new_records}
                # 1. Rimuovi i record che non sono più presenti
                for (m, a), (db_id, _) in list(existing_fatturato.items()):
                    if (m, a) not in new_keys:
                        cur.execute("DELETE FROM fatturato WHERE id = %s", (db_id,))
                        existing_fatturato.pop((m, a))

                # 2. Inserisci o aggiorna i record rimanenti
                for m_val, a_val, imp_val in new_records:
                    if (m_val, a_val) in existing_fatturato:
                        db_id, db_importo = existing_fatturato[(m_val, a_val)]
                        if db_importo != imp_val:
                            cur.execute("UPDATE fatturato SET totale = %s WHERE id = %s", (imp_val, db_id))
                            existing_fatturato[(m_val, a_val)] = (db_id, imp_val)
                    else:
                        cur.execute("INSERT INTO fatturato (cliente_id, mese, anno, totale) VALUES (%s, %s, %s, %s) RETURNING id",
                                    (id, m_val, a_val, imp_val))
                        new_id = cur.fetchone()["id"]
                        existing_fatturato[(m_val, a_val)] = (new_id, imp_val)

            # Aggiorna singolo mese inserito dai campi veloci (se presenti)
            mese = request.form.get('mese')
            anno = request.form.get('anno')
            importo = request.form.get('fatturato_mensile')
            if mese and anno and importo:
                try:
                    importo_float = float(importo)
                    mese_int = int(mese)
                    anno_int = int(anno)
                    
                    esiste_info = existing_fatturato.get((mese_int, anno_int))
                    if esiste_info:
                        db_id, db_importo = esiste_info
                        if db_importo != importo_float:
                            cur.execute('UPDATE fatturato SET totale=%s WHERE id=%s', (importo_float, db_id))
                    else:
                        cur.execute('INSERT INTO fatturato (cliente_id,mese,anno,totale) VALUES (%s,%s,%s,%s)',
                                    (id, mese_int, anno_int, importo_float))
                except ValueError:
                    flash('Importo fatturato non valido.', 'warning')

            aggiorna_fatturato_totale(id, cur)
            db.commit()
            flash('Cliente modificato con successo.', 'success')
            return redirect(url_for('clienti'))

        # Precompila ultimo fatturato
        cur.execute('''
            SELECT mese, anno, totale FROM fatturato
            WHERE cliente_id=%s
            ORDER BY anno DESC, mese DESC
            LIMIT 1
        ''', (id,))
        ultimo_fatturato = cur.fetchone()
        mese = ultimo_fatturato['mese'] if ultimo_fatturato else None
        anno = ultimo_fatturato['anno'] if ultimo_fatturato else None
        importo = ultimo_fatturato['totale'] if ultimo_fatturato else None

        zone_nomi = [z['nome'] for z in zone]
        nuova_zona_selected = cliente['zona'] not in zone_nomi
        nuova_zona_value = cliente['zona'] if nuova_zona_selected else ''

        # Recupera preview PDF
        import_preview_data = _PDF_IMPORT_CACHE.get(f'import_preview_{id}', None)
        show_import_popup = request.args.get('show_import_popup', '0') == '1'

        # Recupera aggiornamenti settimanali per Modifica Cliente
        try:
            cur.execute('''
                SELECT f.id, f.data_inizio, f.data_fine, f.mese, f.anno, f.totale, f.note, f.data_inserimento, p.nome_file AS pdf_nome
                FROM fatturato_settimanale f
                LEFT JOIN acquisti_settimanali_pdf p ON f.cliente_id = p.cliente_id AND (f.data_inizio = p.data_inizio AND f.data_fine = p.data_fine)
                WHERE f.cliente_id = %s
                ORDER BY f.data_inizio DESC, f.id DESC
            ''', (id,))
            rows_set = cur.fetchall()
            fatturato_settimanale_list = []
            for r in rows_set:
                r_dict = dict(r)
                d_ini = r_dict.get('data_inizio')
                d_end = r_dict.get('data_fine')
                if d_ini and d_end:
                    ini_str = d_ini.strftime('%d/%m/%Y') if hasattr(d_ini, 'strftime') else str(d_ini)
                    end_str = d_end.strftime('%d/%m/%Y') if hasattr(d_end, 'strftime') else str(d_end)
                    r_dict['periodo_str'] = f"Dal {ini_str} al {end_str}"
                else:
                    r_dict['periodo_str'] = f"Settimana {r_dict.get('settimana', 1)} ({r_dict.get('anno', 2026)})"
                fatturato_settimanale_list.append(r_dict)
        except Exception:
            fatturato_settimanale_list = []

    return render_template(
        '01_clienti/03_modifica_cliente.html',
        cliente=cliente,
        zone=zone,
        categorie=categorie,
        prodotti=prodotti,
        prodotti_lavorati=prodotti_lavorati,
        prodotti_potenziali=prodotti_potenziali,
        prodotti_non_lavorati=prodotti_non_lavorati,
        prezzi_attuali=prezzi_attuali,
        prezzi_offerta=prezzi_offerta,
        fornitori=fornitori,
        nuova_zona_selected=nuova_zona_selected,
        nuova_zona_value=nuova_zona_value,
        import_preview_data=import_preview_data,
        import_result=import_preview_data,
        show_import_popup=show_import_popup,
        fatturato_mese=mese,
        fatturato_anno=anno,
        fatturato_importo=importo,
        fatturati_cliente=fatturati_cliente,
        fatturati_storico=fatturati_cliente,
        fatturato_settimanale_list=fatturato_settimanale_list,
        target_update_id=request.args.get('update_id', type=int),
        current_month=current_datetime.month,
        current_year=current_datetime.year
    )


# ============================
# CACHE PER IMPORTAZIONE PDF
# ============================
_PDF_IMPORT_CACHE = {}

def parse_int(value):
    if value is None:
        return None
    s = str(value).strip()
    if s == "":
        return None
    try:
        return int(s)
    except ValueError:
        return None

def parse_decimal(value):
    from decimal import Decimal, InvalidOperation
    if value is None:
        return None
    s = str(value).strip()
    if s == "":
        return None
    s = s.replace("€", "").replace(" ", "")
    if "." in s and "," in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return Decimal(s)
    except (InvalidOperation, ValueError):
        return None

@app.route('/clienti/modifica/<int:id>/importa_pdf', methods=['POST'])
@app.route('/clienti/modifica/<int:cliente_id>/importa_pdf', methods=['POST'])
@login_required
def importa_pdf_lavorati_auto(id=None, cliente_id=None):
    target_id = id if id is not None else cliente_id
    if not target_id:
        flash('ID cliente mancante.', 'danger')
        return redirect(url_for('clienti'))

    if 'pdf' not in request.files:
        flash('Nessun file selezionato.', 'danger')
        return redirect(url_for('modifica_cliente', id=target_id))
        
    file = request.files['pdf']
    if file.filename == '':
        flash('Nessun file selezionato.', 'danger')
        return redirect(url_for('modifica_cliente', id=target_id))
        
    if not file.filename.lower().endswith('.pdf'):
        flash('Seleziona un file PDF.', 'danger')
        return redirect(url_for('modifica_cliente', id=target_id))
        
    import tempfile
    import os
    fd, temp_path = tempfile.mkstemp(suffix=".pdf")
    try:
        file.save(temp_path)
        
        # 1. ESTRAZIONE PRODOTTI
        offerte = parse_offers_from_pdf(temp_path)
        
        prodotti_anteprima = []
        
        with get_db() as db:
            cur = db.cursor(cursor_factory=RealDictCursor)
            for off in offerte:
                codice = off['code']
                nome_pdf = off['name']
                um_pdf = off.get('um', 'PZ')
                nome_con_um = f"{nome_pdf} ({um_pdf})"
                prezzo = parse_decimal(off['price']) if off.get('price') else 0.0
                
                # Controlla se esiste già
                cur.execute("""
                    SELECT p.id, p.nome, p.categoria_id, c.nome AS categoria_nome 
                    FROM prodotti p
                    LEFT JOIN categorie c ON p.categoria_id = c.id
                    WHERE p.codice=%s AND COALESCE(p.eliminato, FALSE) = FALSE
                """, (codice,))
                esistente = cur.fetchone()
                
                conflitto_nome = False
                if esistente:
                    conflitto_nome = esistente['nome'].lower().strip() != nome_con_um.lower().strip()
                
                prodotti_anteprima.append({
                    'codice': codice,
                    'nome_pdf': nome_pdf,
                    'um_pdf': um_pdf,
                    'nome_con_um': nome_con_um,
                    'nome_sistema': esistente['nome'] if esistente else None,
                    'prezzo_pdf': float(prezzo) if prezzo else 0.0,
                    'categoria_id': esistente['categoria_id'] if esistente else None,
                    'categoria_nome': esistente['categoria_nome'] if esistente else None,
                    'nuovo': esistente is None,
                    'conflitto_nome': conflitto_nome
                })
        
        da_categorizzare = [p for p in prodotti_anteprima if p['categoria_id'] is None]
        nuovi = [p for p in prodotti_anteprima if p['nuovo']]
        gia_esistenti = [p for p in prodotti_anteprima if not p['nuovo']]
        
        import_result = {
            'totale': len(prodotti_anteprima),
            'assigned': len(gia_esistenti),
            'created': len(nuovi),
            'prodotti_importati': prodotti_anteprima,
            'da_categorizzare': da_categorizzare
        }
        
        _PDF_IMPORT_CACHE[f'import_preview_{target_id}'] = import_result
        return redirect(url_for('modifica_cliente', id=target_id, show_import_popup='1'))
    except Exception as e:
        flash(f"Errore durante l'elaborazione del PDF: {str(e)}", 'danger')
        return redirect(url_for('modifica_cliente', id=target_id))
    finally:
        if os.path.exists(temp_path):
            try:
                os.close(fd)
                os.remove(temp_path)
            except:
                pass

@app.route('/clienti/modifica/<int:id>/conferma_import_pdf', methods=['POST'])
@app.route('/clienti/modifica/<int:id>/salva_categorie_pdf', methods=['POST'])
@app.route('/clienti/modifica/<int:cliente_id>/conferma_import_pdf', methods=['POST'])
@app.route('/clienti/modifica/<int:cliente_id>/salva_categorie_pdf', methods=['POST'])
@login_required
def salva_categorie_import_pdf_modal(id=None, cliente_id=None):
    target_id = id if id is not None else cliente_id
    if not target_id:
        flash('ID cliente mancante.', 'danger')
        return redirect(url_for('clienti'))

    import_result = _PDF_IMPORT_CACHE.pop(f'import_preview_{target_id}', None)
    if not import_result:
        flash("Sessione scaduta o elaborazione fallita. Ricarica il file.", "danger")
        return redirect(url_for('modifica_cliente', id=target_id))
        
    anteprima = import_result.get('prodotti_importati', [])
    current_datetime = datetime.now()
    count_agg = 0
    
    with get_db() as db:
        cur = db.cursor(cursor_factory=RealDictCursor)
        prodotti_nel_pdf = set()
        
        # Carica associazioni prodotti esistenti del cliente
        cur.execute('''
            SELECT prodotto_id, lavorato, prezzo_attuale, prezzo_offerta, data_operazione
            FROM clienti_prodotti
            WHERE cliente_id=%s
        ''', (target_id,))
        prodotti_assoc = cur.fetchall()
        assoc_dict = {p['prodotto_id']: p for p in prodotti_assoc}
        
        for item in anteprima:
            codice = item['codice']
            # Leggiamo i valori affinati dal form se presenti, altrimenti usiamo quelli del PDF
            nome_final = request.form.get(f'nome[{codice}]', item['nome_con_um']).strip()
            
            # Categoria da form, altrimenti da cache
            cat_val = request.form.get(f'categoria[{codice}]')
            if not cat_val:
                cat_id_final = item['categoria_id']
            else:
                cat_id_final = parse_int(cat_val)
                
            prezzo_pdf = item.get('prezzo_pdf', 0.0)
            prezzo_str = request.form.get(f'prezzo[{codice}]')
            prezzo_final = parse_decimal(prezzo_str) if prezzo_str else parse_decimal(prezzo_pdf)
            
            f_nome = request.form.get(f'fornitore[{codice}]', '').strip()
            f_id = None
            if f_nome:
                cur.execute("SELECT id FROM fornitori WHERE nome=%s", (f_nome,))
                f_row = cur.fetchone()
                if f_row: 
                    f_id = f_row["id"]
                else:
                    cur.execute("INSERT INTO fornitori (nome) VALUES (%s) RETURNING id", (f_nome,))
                    f_id = cur.fetchone()["id"]
            
            # 1. CERCA O CREA PRODOTTO
            cur.execute("SELECT id, nome, eliminato FROM prodotti WHERE codice=%s", (codice,))
            prod = cur.fetchone()
            
            if prod:
                pid = prod['id']
                scelta_nome = request.form.get(f'scelta_nome[{codice}]', 'mantieni')
                if scelta_nome == 'sovrascrivi':
                    nome_salvato = nome_final
                else:
                    nome_salvato = prod['nome']
                
                # Aggiorna categoria, nome (se scelto) e riattiva il prodotto in caso fosse stato eliminato
                cur.execute('''
                    UPDATE prodotti 
                    SET nome=%s, categoria_id=COALESCE(%s, categoria_id), eliminato=FALSE 
                    WHERE id=%s
                ''', (nome_salvato, cat_id_final, pid))
            else:
                # Nuovo prodotto
                cur.execute('''
                    INSERT INTO prodotti (codice, nome, categoria_id) 
                    VALUES (%s, %s, %s) RETURNING id
                ''', (codice, nome_final, cat_id_final))
                pid = cur.fetchone()['id']
                
            prodotti_nel_pdf.add(pid)
            
            # 2. ASSOCIA AL CLIENTE E AGGIORNA PREZZO ATTUALE e FORNITORE
            cur.execute("SELECT id, lavorato FROM clienti_prodotti WHERE cliente_id=%s AND prodotto_id=%s", (target_id, pid))
            link = cur.fetchone()
            
            if link:
                lavorato_id = link['id']
                is_lavorato = link['lavorato']
                if not is_lavorato:
                    cur.execute('''
                        UPDATE clienti_prodotti 
                        SET lavorato=TRUE, volte_mancante=0, prezzo_attuale=%s, fornitore_id=%s, data_operazione=%s, data_inizio_lavorazione=%s, data_fine_lavorazione=NULL
                        WHERE id=%s
                    ''', (prezzo_final, f_id, current_datetime, current_datetime, lavorato_id))
                else:
                    cur.execute('''
                        UPDATE clienti_prodotti 
                        SET volte_mancante=0, prezzo_attuale=%s, fornitore_id=%s, data_operazione=%s 
                        WHERE id=%s
                    ''', (prezzo_final, f_id, current_datetime, lavorato_id))
            else:
                cur.execute('''
                    INSERT INTO clienti_prodotti (cliente_id, prodotto_id, lavorato, volte_mancante, prezzo_attuale, fornitore_id, data_operazione, data_inizio_lavorazione)
                    VALUES (%s, %s, TRUE, 0, %s, %s, %s, %s)
                ''', (target_id, pid, prezzo_final, f_id, current_datetime, current_datetime))
            
            count_agg += 1
            
        # 3. INCREMENTA VOLTE MANCANTE PER PRODOTTI NON NEL PDF (MA PROPRIO LAVORATI)
        if prodotti_nel_pdf:
            cur.execute('''
                SELECT id, volte_mancante FROM clienti_prodotti 
                WHERE cliente_id=%s AND lavorato=TRUE AND prodotto_id NOT IN %s
            ''', (target_id, tuple(prodotti_nel_pdf)))
        else:
            cur.execute('''
                SELECT id, volte_mancante FROM clienti_prodotti 
                WHERE cliente_id=%s AND lavorato=TRUE
            ''', (target_id,))
            
        missing_links = cur.fetchall()
        for ml in missing_links:
            mid = ml['id']
            miss_count = (ml['volte_mancante'] or 0) + 1
            if miss_count >= 3:
                # Muove a non-lavorato
                cur.execute('''
                    UPDATE clienti_prodotti 
                    SET lavorato=FALSE, volte_mancante=%s, data_fine_lavorazione=%s 
                    WHERE id=%s
                ''', (miss_count, current_datetime, mid))
            else:
                cur.execute('UPDATE clienti_prodotti SET volte_mancante=%s WHERE id=%s', (miss_count, mid))
                
        aggiorna_fatturato_totale(target_id, cur)
        db.commit()
        
    flash(f"Importazione completata: {count_agg} prodotti elaborati.", "success")
    return redirect(url_for('modifica_cliente', id=target_id))



@app.route('/clienti/<int:id>')
@login_required
def cliente_scheda(id):
    oggi = datetime.today()
    current_month = oggi.month
    current_year = oggi.year
    prev_month = 12 if current_month == 1 else current_month - 1
    prev_year = current_year - 1 if current_month == 1 else current_year

    with get_db() as db:
        cur = db.cursor()
        cur.execute('SELECT * FROM clienti WHERE id=%s', (id,))
        cliente = cur.fetchone()
        if not cliente:
            flash('Cliente non trovato.', 'danger')
            return redirect(url_for('clienti'))
        cliente = dict(cliente)
        if cliente.get('ora_visita_standard'):
            cliente['ora_visita_standard_str'] = str(cliente['ora_visita_standard'])[:5]
        else:
            cliente['ora_visita_standard_str'] = ''

        cur.execute('''
            SELECT p.id, p.nome, p.codice, p.categoria_id, COALESCE(c.nome,'–') AS categoria_nome
            FROM prodotti p
            LEFT JOIN categorie c ON p.categoria_id=c.id
            WHERE COALESCE(p.eliminato, FALSE) = FALSE
            ORDER BY c.nome, p.nome
        ''')
        prodotti = cur.fetchall()

        cur.execute('''
            SELECT prodotto_id, lavorato, potenziale, prezzo_attuale, prezzo_offerta, data_operazione
            FROM clienti_prodotti
            WHERE cliente_id=%s
        ''', (id,))
        prodotti_assoc = cur.fetchall()
        assoc_dict = {p['prodotto_id']: p for p in prodotti_assoc}

        prodotti_lavorati, prodotti_potenziali, prezzi_attuali, prezzi_offerta, prodotti_data = [], [], {}, {}, {}
        for p in prodotti:
            pid = p['id']
            if pid in assoc_dict:
                lavorato = assoc_dict[pid]['lavorato']
                potenziale = assoc_dict[pid].get('potenziale')
                prezzo_attuale = assoc_dict[pid]['prezzo_attuale']
                prezzo_offerta = assoc_dict[pid]['prezzo_offerta']
                data_op = assoc_dict[pid]['data_operazione']
            else:
                lavorato = False
                potenziale = False
                prezzo_attuale = None
                prezzo_offerta = None
                data_op = None

            prodotti_lavorati.append(str(pid)) if lavorato is True or lavorato == 1 else None
            prodotti_potenziali.append(str(pid)) if potenziale is True or potenziale == 1 else None
            prezzi_attuali[str(pid)] = prezzo_attuale
            prezzi_offerta[str(pid)] = prezzo_offerta
            prodotti_data[str(pid)] = data_op

        cur.execute('SELECT id, nome FROM categorie ORDER BY nome')
        categorie = [dict(c) for c in cur.fetchall()]

        cur.execute('SELECT COALESCE(SUM(totale),0) AS totale FROM fatturato WHERE cliente_id=%s', (id,))
        fatturato_totale = cur.fetchone()['totale']

        cur.execute('SELECT COALESCE(SUM(totale),0) FROM fatturato WHERE cliente_id=%s AND mese=%s AND anno=%s',
                    (id, current_month, current_year))
        totale_corrente = cur.fetchone()['coalesce']

        cur.execute('SELECT COALESCE(SUM(totale),0) FROM fatturato WHERE cliente_id=%s AND mese=%s AND anno=%s',
                    (id, prev_month, prev_year))
        totale_prec = cur.fetchone()['coalesce']

        # Calcola due mesi fa
        date_two_months_ago = datetime(current_year, current_month, 1) - relativedelta(months=2)
        two_months_ago_month = date_two_months_ago.month
        two_months_ago_year = date_two_months_ago.year
        cur.execute('SELECT COALESCE(SUM(totale),0) FROM fatturato WHERE cliente_id=%s AND mese=%s AND anno=%s',
                    (id, two_months_ago_month, two_months_ago_year))
        totale_due_mesi_fa = cur.fetchone()['coalesce']

        variazione_fatturato_cliente = ((totale_prec - totale_due_mesi_fa) / totale_due_mesi_fa * 100) if totale_due_mesi_fa else None
        status_details_cli = _get_client_dynamic_statuses_detailed(cur)
        st_info_cli = status_details_cli.get(id, {'stato': 'inattivo', 'ultimo_acquisto': None, 'giorni_senza_acquisto': None})
        stato_cliente = st_info_cli['stato']

        cur.execute('''
            SELECT anno, mese, SUM(totale) AS totale
            FROM fatturato
            WHERE cliente_id=%s
            GROUP BY anno, mese
            ORDER BY anno ASC, mese ASC
        ''', (id,))
        fatturato_mensile = {f"{r['anno']}-{r['mese']:02d}": r['totale'] for r in cur.fetchall()}

        is_sqlite = isinstance(db, SQLiteConnWrapper)
        datetime_expr = "datetime(anno || '-' || mese || '-01')" if is_sqlite else "CAST(anno || '-' || mese || '-01' AS timestamp)"
        
        cur.execute(f'''
            SELECT descrizione, data
            FROM (
                SELECT 'Aggiunto prodotto: ' || p.nome AS descrizione, cp.data_operazione AS data
                FROM clienti_prodotti cp JOIN prodotti p ON cp.prodotto_id=p.id
                WHERE cp.cliente_id=%s AND cp.lavorato
                UNION ALL
                SELECT 'Rimosso prodotto: ' || p.nome, pr.data_rimozione
                FROM prodotti_rimossi pr JOIN prodotti p ON pr.prodotto_id=p.id
                WHERE pr.cliente_id=%s
                UNION ALL
                SELECT 'Fatturato aggiornato: ' || totale || ' €', {datetime_expr}
                FROM fatturato
                WHERE cliente_id=%s
                UNION ALL
                SELECT 'Prezzo prodotto modificato: ' || p.nome, cp.data_operazione
                FROM clienti_prodotti cp JOIN prodotti p ON cp.prodotto_id=p.id
                WHERE cp.cliente_id=%s AND (cp.prezzo_attuale IS NOT NULL OR cp.prezzo_offerta IS NOT NULL)
            ) AS logs
            ORDER BY data DESC
        ''', (id, id, id, id))
        log_cliente = []
        for l in cur.fetchall():
            log_dict = dict(l)
            if not log_dict['data']:
                log_dict['data'] = datetime.min
            elif isinstance(log_dict['data'], str):
                try:
                    log_dict['data'] = datetime.fromisoformat(log_dict['data'])
                except ValueError:
                    try:
                        log_dict['data'] = datetime.strptime(log_dict['data'], '%Y-%m-%d %H:%M:%S')
                    except ValueError:
                        log_dict['data'] = datetime.min
            log_cliente.append(log_dict)

        # List of worked products and client price list
        cur.execute('''
            SELECT cp.id as cp_id, p.id, p.codice, p.nome, COALESCE(c.nome, '–') AS categoria_nome,
                   cp.prezzo_attuale, cp.prezzo_offerta, COALESCE(p.prezzo, 0.0) as prezzo_listino_base,
                   cp.potenziale, cp.lavorato, cp.volte_mancante, cp.data_operazione
            FROM clienti_prodotti cp
            JOIN prodotti p ON cp.prodotto_id = p.id
            LEFT JOIN categorie c ON p.categoria_id = c.id
            WHERE (cp.cliente_id = %s OR cp.id_cliente = %s) AND COALESCE(p.eliminato, FALSE) = FALSE
            ORDER BY c.nome, p.nome
        ''', (id, id))
        prodotti_lavorati_full = [dict(r) for r in cur.fetchall()]

        try:
            cur.execute('''
                SELECT f.id, f.data_inizio, f.data_fine, f.mese, f.anno, f.totale, f.note, f.data_inserimento, p.nome_file AS pdf_nome
                FROM fatturato_settimanale f
                LEFT JOIN acquisti_settimanali_pdf p ON f.cliente_id = p.cliente_id AND (f.data_inizio = p.data_inizio AND f.data_fine = p.data_fine)
                WHERE f.cliente_id = %s
                ORDER BY f.data_inizio DESC, f.id DESC
            ''', (id,))
            rows = cur.fetchall()
            fatturato_settimanale_list = []
            for r in rows:
                r_dict = dict(r)
                d_ini = r_dict.get('data_inizio')
                d_end = r_dict.get('data_fine')
                if d_ini and d_end:
                    ini_str = d_ini.strftime('%d/%m/%Y') if hasattr(d_ini, 'strftime') else str(d_ini)
                    end_str = d_end.strftime('%d/%m/%Y') if hasattr(d_end, 'strftime') else str(d_end)
                    r_dict['periodo_str'] = f"Dal {ini_str} al {end_str}"
                else:
                    r_dict['periodo_str'] = f"Settimana {r_dict.get('settimana', 1)} ({r_dict.get('anno', 2026)})"
                fatturato_settimanale_list.append(r_dict)
        except Exception:
            fatturato_settimanale_list = []

        # Analisi Categorie e Potenziale Cross-Selling
        categorie_analisi = []
        prodotti_lavorati_set = set(prodotti_lavorati)
        for cat in categorie:
            cat_id = cat['id']
            cat_prods = [p for p in prodotti if p.get('categoria_id') == cat_id]
            lav_prods = [p for p in cat_prods if str(p['id']) in prodotti_lavorati_set]
            non_lav_prods = [p for p in cat_prods if str(p['id']) not in prodotti_lavorati_set]
            is_lavorata = len(lav_prods) > 0
            penetr_cat = round((len(lav_prods) / len(cat_prods) * 100)) if cat_prods else 0

            categorie_analisi.append({
                'id': cat_id,
                'nome': cat['nome'],
                'is_lavorata': is_lavorata,
                'num_lavorati': len(lav_prods),
                'num_totali': len(cat_prods),
                'prodotti_lavorati': lav_prods,
                'suggeriti_cross_sell': non_lav_prods[:4],
                'penetrazione': penetr_cat
            })

        cat_coperte_count = sum(1 for c in categorie_analisi if c['is_lavorata'])
        tasso_penetrazione_macro = round((cat_coperte_count / len(categorie_analisi) * 100)) if categorie_analisi else 0
        categorie_scoperte = [c['nome'] for c in categorie_analisi if not c['is_lavorata']]

        potenziale_stimato_mensile = float(cliente.get('fatturato_stimato_mensile') or 0.0)
        fatturato_totale_flt = float(fatturato_totale or 0.0)
        mesi_attivi = len(fatturato_mensile)
        media_mensile_reale = round(fatturato_totale_flt / mesi_attivi, 2) if mesi_attivi > 0 else 0.0
        gap_potenziale = max(0.0, round(potenziale_stimato_mensile - media_mensile_reale, 2)) if potenziale_stimato_mensile > 0 else 0.0

        if fatturato_totale_flt >= 10000 or potenziale_stimato_mensile >= 2500:
            tier_cliente = {'code': 'diamond', 'label': 'Diamond', 'badge': '💎 Top Player (Tier A)'}
        elif fatturato_totale_flt >= 3000 or potenziale_stimato_mensile >= 1000:
            tier_cliente = {'code': 'gold', 'label': 'Gold', 'badge': '🥇 Key Client (Tier B)'}
        elif fatturato_totale_flt >= 500 or potenziale_stimato_mensile >= 300:
            tier_cliente = {'code': 'silver', 'label': 'Silver', 'badge': '🥈 Standard (Tier C)'}
        else:
            tier_cliente = {'code': 'bronze', 'label': 'Bronze', 'badge': '🥉 Occasionale (Tier D)'}

        # Raccomandazioni commerciali proattive
        raccomandazioni_commerciali = []
        if categorie_scoperte:
            raccomandazioni_commerciali.append({
                'tipo': 'cross_selling',
                'icon': 'bi-cart-plus-fill',
                'color': 'primary',
                'titolo': 'Opportunità di Cross-Selling',
                'testo': f"Il cliente non acquista ancora dalle categorie: {', '.join(categorie_scoperte[:3])}. Presenta campioni e promozioni dedicate su queste linee per ampliare il valore dell'ordine medio."
            })
        if potenziale_stimato_mensile > 0 and media_mensile_reale < potenziale_stimato_mensile:
            raccomandazioni_commerciali.append({
                'tipo': 'potenziale',
                'icon': 'bi-graph-up-arrow',
                'color': 'success',
                'titolo': f'Gap da Sviluppare (€ {gap_potenziale:.2f}/mese)',
                'testo': f"In base al listino concordato nel comparatore (€ {potenziale_stimato_mensile:.2f}/mese), il cliente ha ancora € {gap_potenziale:.2f}/mese di potenziale inespresso rispetto alla media attuale (€ {media_mensile_reale:.2f}/mese)."
            })
        elif not potenziale_stimato_mensile:
            raccomandazioni_commerciali.append({
                'tipo': 'comparatore',
                'icon': 'bi-calculator-fill',
                'color': 'warning',
                'titolo': 'Definisci il Listino Comparativo',
                'testo': "Non è ancora stato generato un listino comparativo personalizzato. Usa il comparatore per analizzare il risparmio rispetto alla concorrenza e quantificare il fatturato atteso."
            })
        if stato_cliente == 'bloccato':
            last_dt = st_info_cli.get('ultimo_acquisto')
            gg = st_info_cli.get('giorni_senza_acquisto')
            extra_dt = f" (ultimo acquisto il {last_dt.strftime('%d/%m/%Y')}, {gg} giorni fa)" if last_dt else ""
            raccomandazioni_commerciali.append({
                'tipo': 'alert',
                'icon': 'bi-exclamation-triangle-fill',
                'color': 'danger',
                'titolo': 'Cliente Bloccato (Fermo dal Mese Precedente)',
                'testo': f"Nessun acquisto registrato in questo mese{extra_dt}. Pianifica una chiamata o una visita prioritaria prima che superi i 60 giorni di inattività."
            })
        elif stato_cliente == 'inattivo' and st_info_cli.get('ultimo_acquisto'):
            last_dt = st_info_cli.get('ultimo_acquisto')
            gg = st_info_cli.get('giorni_senza_acquisto')
            raccomandazioni_commerciali.append({
                'tipo': 'alert',
                'icon': 'bi-clock-history',
                'color': 'secondary',
                'titolo': 'Cliente Inattivo (60+ Giorni Senza Acquisti)',
                'testo': f"Nessun acquisto da {gg} giorni (ultimo il {last_dt.strftime('%d/%m/%Y')}). Cliente classificato automaticamente come inattivo finché non effettua un nuovo ordine."
            })

    return render_template(
        "01_clienti/04_cliente_scheda.html",
        cliente=cliente,
        categorie=categorie,
        categorie_analisi=categorie_analisi,
        tasso_penetrazione_macro=tasso_penetrazione_macro,
        categorie_scoperte=categorie_scoperte,
        tier_cliente=tier_cliente,
        gap_potenziale=gap_potenziale,
        media_mensile_reale=media_mensile_reale,
        raccomandazioni_commerciali=raccomandazioni_commerciali,
        prodotti=prodotti,
        prodotti_lavorati=prodotti_lavorati,
        prodotti_lavorati_full=prodotti_lavorati_full,
        prodotti_potenziali=prodotti_potenziali,
        log_cliente=log_cliente,
        fatturato_totale=fatturato_totale,
        variazione_fatturato_cliente=variazione_fatturato_cliente,
        fatturato_mensile=fatturato_mensile,
        fatturato_settimanale_list=fatturato_settimanale_list,
        target_update_id=request.args.get('update_id', type=int),
        prezzi_attuali=prezzi_attuali,
        prezzi_offerta=prezzi_offerta,
        prodotti_data=prodotti_data,
        stato_cliente=stato_cliente
    )

# ============================
# AGGIORNAMENTO SETTIMANALE CLIENTE & ANALISI PDF ACQUISTI
# ============================
@app.route('/clienti/<int:cliente_id>/aggiornamento_settimanale', methods=['POST'])
@login_required
def salva_aggiornamento_settimanale(cliente_id):
    import time
    import os
    import werkzeug.utils
    from datetime import datetime

    data_inizio_str = request.form.get('data_inizio', '').strip()
    data_fine_str = request.form.get('data_fine', '').strip()

    if not data_inizio_str or not data_fine_str:
        flash("Seleziona sia la data di inizio che la data di fine periodo.", "danger")
        return redirect(url_for('cliente_scheda', id=cliente_id))

    try:
        data_inizio = datetime.strptime(data_inizio_str, '%Y-%m-%d').date()
        data_fine = datetime.strptime(data_fine_str, '%Y-%m-%d').date()
    except ValueError:
        flash("Formato data non valido.", "danger")
        return redirect(url_for('cliente_scheda', id=cliente_id))

    mese = data_inizio.month
    anno = data_inizio.year
    settimana = data_inizio.isocalendar()[1]

    totale_fatturato = float(request.form.get('totale_fatturato', 0.0) or 0.0)
    note = request.form.get('note', '').strip()

    pdf_file = request.files.get('pdf_file')

    with get_db() as db:
        cur = db.cursor()
        
        # 1. Upsert record periodo settimanale
        target_update_id = request.form.get('update_id', type=int)

        if target_update_id:
            update_id = target_update_id
            cur.execute('''
                UPDATE fatturato_settimanale
                SET data_inizio = %s, data_fine = %s, totale = %s, note = %s, mese = %s, anno = %s, settimana = %s, data_inserimento = CURRENT_TIMESTAMP
                WHERE id = %s AND cliente_id = %s
            ''', (data_inizio, data_fine, totale_fatturato, note, mese, anno, settimana, update_id, cliente_id))
        else:
            cur.execute('''
                SELECT id FROM fatturato_settimanale
                WHERE cliente_id = %s AND (data_inizio = %s AND data_fine = %s)
            ''', (cliente_id, data_inizio, data_fine))
            esistente = cur.fetchone()

            if esistente:
                update_id = esistente['id'] if isinstance(esistente, dict) else esistente[0]
                cur.execute('''
                    UPDATE fatturato_settimanale
                    SET totale = %s, note = %s, mese = %s, anno = %s, settimana = %s, data_inserimento = CURRENT_TIMESTAMP
                    WHERE id = %s
                ''', (totale_fatturato, note, mese, anno, settimana, update_id))
            else:
                cur.execute('''
                    INSERT INTO fatturato_settimanale (cliente_id, data_inizio, data_fine, settimana, mese, anno, totale, note)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ''', (cliente_id, data_inizio, data_fine, settimana, mese, anno, totale_fatturato, note))
                
                cur.execute('''
                    SELECT id FROM fatturato_settimanale
                    WHERE cliente_id = %s AND data_inizio = %s AND data_fine = %s
                    ORDER BY id DESC LIMIT 1
                ''', (cliente_id, data_inizio, data_fine))
                res_max = cur.fetchone()
                update_id = res_max['id'] if isinstance(res_max, dict) else res_max[0]

        # 2. ACCUMULA IL FATTURATO SETTIMANALE NEL MESE CORRISPONDENTE IN TABELLA FATTURATO
        cur.execute('''
            SELECT COALESCE(SUM(totale), 0) AS tot
            FROM fatturato_settimanale
            WHERE cliente_id = %s AND mese = %s AND anno = %s
        ''', (cliente_id, mese, anno))
        totale_mese_settimanale = float(cur.fetchone()['tot'] or 0)

        cur.execute('''
            SELECT id FROM fatturato
            WHERE cliente_id = %s AND mese = %s AND anno = %s
            LIMIT 1
        ''', (cliente_id, mese, anno))
        f_row = cur.fetchone()

        if f_row:
            f_id = f_row['id'] if isinstance(f_row, dict) else f_row[0]
            cur.execute('UPDATE fatturato SET totale = %s WHERE id = %s', (totale_mese_settimanale, f_id))
        else:
            cur.execute('''
                INSERT INTO fatturato (cliente_id, mese, anno, totale)
                VALUES (%s, %s, %s, %s)
            ''', (cliente_id, mese, anno, totale_mese_settimanale))

        # 3. Aggiorna fatturato totale generale cliente
        aggiorna_fatturato_totale(cliente_id, cur)

        # 4. Rimuovi vecchi dettagli per lo stesso update_id se presenti
        cur.execute('''
            DELETE FROM acquisti_settimanali_dettaglio
            WHERE cliente_id = %s AND (update_id = %s OR (data_inizio = %s AND data_fine = %s))
        ''', (cliente_id, update_id, data_inizio, data_fine))

        # 5. Salva i prodotti selezionati manualmente via Checkbox con UM, Quantita e Prezzo
        prodotti_acquistati_ids = request.form.getlist('prodotti_acquistati_ids')
        inserted_pids = set()

        for pid_str in prodotti_acquistati_ids:
            try:
                pid = int(pid_str)
                custom_price_str = request.form.get(f'prezzo_prodotto_{pid}')
                custom_um_str = request.form.get(f'um_prodotto_{pid}', 'PZ').strip().upper()
                custom_qty_str = request.form.get(f'quantita_prodotto_{pid}', '1')

                um_p = 'KG' if custom_um_str == 'KG' else 'PZ'
                try:
                    qty_p = float(custom_qty_str)
                    if qty_p <= 0: qty_p = 1.0
                except (ValueError, TypeError):
                    qty_p = 1.0

                cur.execute('''
                    SELECT p.codice, p.nome, COALESCE(c.nome, '–') AS cat, cp.prezzo_attuale, cp.prezzo_offerta, p.prezzo AS prezzo_catalogo
                    FROM prodotti p
                    LEFT JOIN categorie c ON p.categoria_id = c.id
                    LEFT JOIN clienti_prodotti cp ON (cp.prodotto_id = p.id AND cp.cliente_id = %s)
                    WHERE p.id = %s
                ''', (cliente_id, pid))
                p_info = cur.fetchone()
                if p_info:
                    info_dict = dict(p_info)
                    cod_p = info_dict.get('codice') or ''
                    nome_p = info_dict.get('nome') or ''
                    
                    prezzo_p = None
                    if custom_price_str:
                        try:
                            prezzo_p = float(custom_price_str)
                        except (ValueError, TypeError):
                            prezzo_p = None

                    if prezzo_p is None:
                        prezzo_p = float(info_dict.get('prezzo_offerta') or info_dict.get('prezzo_attuale') or info_dict.get('prezzo_catalogo') or 0.0)

                    cur.execute('''
                        INSERT INTO acquisti_settimanali_dettaglio 
                        (cliente_id, settimana, anno, update_id, data_inizio, data_fine, prodotto_id, codice_pdf, nome_pdf, um_pdf, prezzo_pdf, quantita)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ''', (cliente_id, settimana, anno, update_id, data_inizio, data_fine, pid, cod_p, nome_p, um_p, prezzo_p, qty_p))
                    inserted_pids.add(pid)

                    # Se il prodotto non era contrassegnato come lavorato per questo cliente, o se e stato modificato il prezzo, aggiorna clienti_prodotti!
                    cur.execute('''
                        SELECT lavorato FROM clienti_prodotti WHERE cliente_id = %s AND prodotto_id = %s
                    ''', (cliente_id, pid))
                    cp_row = cur.fetchone()
                    if cp_row:
                        cur.execute('''
                            UPDATE clienti_prodotti SET lavorato = TRUE, prezzo_attuale = COALESCE(%s, prezzo_attuale) WHERE cliente_id = %s AND prodotto_id = %s
                        ''', (prezzo_p, cliente_id, pid))
                    else:
                        cur.execute('''
                            INSERT INTO clienti_prodotti (cliente_id, prodotto_id, lavorato, prezzo_attuale) VALUES (%s, %s, TRUE, %s)
                        ''', (cliente_id, pid, prezzo_p))

            except (ValueError, TypeError):
                pass

        # 6. Se inviato un file PDF, integra i prodotti estratti dal PDF
        if pdf_file and pdf_file.filename and pdf_file.filename.lower().endswith('.pdf'):
            filename = werkzeug.utils.secure_filename(pdf_file.filename)
            nome_file_saved = f"settimana_{data_inizio_str}_{int(time.time())}_{filename}"
            
            uploads_dir = os.path.join(app.static_folder, 'uploads', 'pdf_settimanali')
            os.makedirs(uploads_dir, exist_ok=True)
            file_path = os.path.join(uploads_dir, nome_file_saved)
            pdf_file.save(file_path)

            # Salva record PDF
            cur.execute('''
                INSERT INTO acquisti_settimanali_pdf (cliente_id, settimana, anno, data_inizio, data_fine, nome_file)
                VALUES (%s, %s, %s, %s, %s, %s)
            ''', (cliente_id, settimana, anno, data_inizio, data_fine, nome_file_saved))

            # Estrai offerte dal PDF
            offerte = parse_offers_from_pdf(file_path)
            for off in offerte:
                codice = off.get('code')
                nome_pdf = off.get('name', '')
                um_pdf = off.get('um', 'PZ')
                prezzo_pdf = parse_decimal(off['price']) if off.get('price') else 0.0

                prodotto_id = None
                if codice:
                    cur.execute("SELECT id FROM prodotti WHERE codice = %s AND COALESCE(eliminato, FALSE) = FALSE", (codice,))
                    p_row = cur.fetchone()
                    if p_row:
                        prodotto_id = p_row['id'] if isinstance(p_row, dict) else p_row[0]

                if not prodotto_id and nome_pdf:
                    cur.execute("SELECT id FROM prodotti WHERE LOWER(nome) = LOWER(%s) AND COALESCE(eliminato, FALSE) = FALSE", (nome_pdf,))
                    p_row = cur.fetchone()
                    if p_row:
                        prodotto_id = p_row['id'] if isinstance(p_row, dict) else p_row[0]

                if prodotto_id not in inserted_pids:
                    cur.execute('''
                        INSERT INTO acquisti_settimanali_dettaglio 
                        (cliente_id, settimana, anno, update_id, data_inizio, data_fine, prodotto_id, codice_pdf, nome_pdf, um_pdf, prezzo_pdf)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ''', (cliente_id, settimana, anno, update_id, data_inizio, data_fine, prodotto_id, codice, nome_pdf, um_pdf, float(prezzo_pdf)))
                    if prodotto_id:
                        inserted_pids.add(prodotto_id)

        db.commit()

    periodo_str = f"dal {data_inizio.strftime('%d/%m/%Y')} al {data_fine.strftime('%d/%m/%Y')}"
    flash(f"Aggiornamento settimanale ({periodo_str}) di € {totale_fatturato:.2f} salvato! Fatturato del mese {mese}/{anno} aggiornato.", "success")
    return redirect(url_for('cliente_scheda', id=cliente_id, update_id=update_id, _anchor='sezione-settimanale'))


@app.route('/clienti/<int:cliente_id>/aggiornamento_settimanale/<int:update_id>/elimina', methods=['POST'])
@login_required
def elimina_aggiornamento_settimanale(cliente_id, update_id):
    with get_db() as db:
        cur = db.cursor()
        
        # 1. Recupera informazioni prima dell'eliminazione
        cur.execute('''
            SELECT mese, anno, data_inizio, data_fine
            FROM fatturato_settimanale
            WHERE id = %s AND cliente_id = %s
        ''', (update_id, cliente_id))
        rec = cur.fetchone()

        if not rec:
            flash("Aggiornamento settimanale non trovato.", "warning")
            return redirect(url_for('cliente_scheda', id=cliente_id))

        rec_dict = dict(rec)
        mese = rec_dict.get('mese')
        anno = rec_dict.get('anno')
        d_ini = rec_dict.get('data_inizio')
        d_end = rec_dict.get('data_fine')

        if not mese and d_ini:
            mese = d_ini.month
            anno = d_ini.year

        # 2. Rimuovi dettagli prodotti
        cur.execute('''
            DELETE FROM acquisti_settimanali_dettaglio
            WHERE cliente_id = %s AND (update_id = %s OR (data_inizio = %s AND data_fine = %s))
        ''', (cliente_id, update_id, d_ini, d_end))

        # 3. Rimuovi allegati PDF
        cur.execute('''
            DELETE FROM acquisti_settimanali_pdf
            WHERE cliente_id = %s AND (data_inizio = %s AND data_fine = %s)
        ''', (cliente_id, d_ini, d_end))

        # 4. Rimuovi record settimanale principale
        cur.execute('''
            DELETE FROM fatturato_settimanale
            WHERE id = %s AND cliente_id = %s
        ''', (update_id, cliente_id))

        # 5. Ricalcola fatturato mensile per questo mese/anno
        if mese and anno:
            cur.execute('''
                SELECT COALESCE(SUM(totale), 0) AS tot
                FROM fatturato_settimanale
                WHERE cliente_id = %s AND mese = %s AND anno = %s
            ''', (cliente_id, mese, anno))
            totale_mese_settimanale = float(cur.fetchone()['tot'] or 0)

            cur.execute('''
                SELECT id FROM fatturato
                WHERE cliente_id = %s AND mese = %s AND anno = %s
                LIMIT 1
            ''', (cliente_id, mese, anno))
            f_row = cur.fetchone()

            if f_row:
                f_id = f_row['id'] if isinstance(f_row, dict) else f_row[0]
                if totale_mese_settimanale > 0:
                    cur.execute('UPDATE fatturato SET totale = %s WHERE id = %s', (totale_mese_settimanale, f_id))
                else:
                    cur.execute('DELETE FROM fatturato WHERE id = %s', (f_id,))

        # 6. Ricalcola fatturato totale generale cliente
        aggiorna_fatturato_totale(cliente_id, cur)

        db.commit()

    flash("Aggiornamento settimanale eliminato con successo. Fatturato ricalcolato.", "success")
    return redirect(url_for('cliente_scheda', id=cliente_id, _anchor='sezione-settimanale'))


@app.route('/api/clienti/<int:cliente_id>/prodotti_completi')
@login_required
def api_clienti_prodotti_completi(cliente_id):
    with get_db() as db:
        cur = db.cursor()

        # 1. Prodotti gia lavorati per il cliente
        try:
            cur.execute('''
                SELECT p.id, p.codice, p.nome, COALESCE(c.nome, '–') AS categoria_nome, cp.prezzo_attuale, cp.prezzo_offerta
                FROM clienti_prodotti cp
                JOIN prodotti p ON cp.prodotto_id = p.id
                LEFT JOIN categorie c ON p.categoria_id = c.id
                WHERE cp.cliente_id = %s AND cp.lavorato = TRUE
                ORDER BY c.nome, p.nome
            ''', (cliente_id,))
            lavorati = [dict(r) for r in cur.fetchall()]
        except Exception as _e:
            print(f"api_clienti_prodotti_completi lavorati warning: {_e}")
            lavorati = []

        pids_lavorati = set(r['id'] for r in lavorati)

        # 2. Altri prodotti a catalogo
        try:
            cur.execute('''
                SELECT p.id, p.codice, p.nome, COALESCE(c.nome, '–') AS categoria_nome, COALESCE(p.prezzo, 0.0) AS prezzo_attuale
                FROM prodotti p
                LEFT JOIN categorie c ON p.categoria_id = c.id
                ORDER BY c.nome, p.nome
            ''')
            tutti_prodotti = [dict(r) for r in cur.fetchall()]
        except Exception as _e:
            print(f"api_clienti_prodotti_completi tutti prodotti warning: {_e}")
            tutti_prodotti = []

        altri = [p for p in tutti_prodotti if p['id'] not in pids_lavorati]

    return jsonify({
        "status": "ok",
        "cliente_id": cliente_id,
        "lavorati": lavorati,
        "altri": altri
    })


@app.route('/api/clienti/<int:cliente_id>/analisi_settimanale')
@login_required
def api_analisi_settimanale(cliente_id):
    from datetime import datetime
    update_id = request.args.get('update_id', type=int)

    with get_db() as db:
        cur = db.cursor()

        if not update_id:
            cur.execute('''
                SELECT id FROM fatturato_settimanale
                WHERE cliente_id = %s
                ORDER BY data_inizio DESC, id DESC
                LIMIT 1
            ''', (cliente_id,))
            latest = cur.fetchone()
            if latest:
                update_id = latest['id'] if isinstance(latest, dict) else latest[0]

        row_sett = None
        if update_id:
            cur.execute('''
                SELECT id, data_inizio, data_fine, settimana, mese, anno, totale, note, data_inserimento
                FROM fatturato_settimanale
                WHERE id = %s AND cliente_id = %s
            ''', (update_id, cliente_id))
            row_sett = cur.fetchone()

        if not row_sett:
            return jsonify({
                "status": "ok",
                "has_data": False,
                "totale_settimana": 0.0,
                "totale_prec": 0.0,
                "delta_settimana": 0.0,
                "perc_delta": 0.0,
                "acquistati": [],
                "prodotti_mancanti": [],
                "prodotti_potenziali_mancanti": [],
                "fatturato_mancante_stimato": 0.0,
                "storico_settimanale": []
            })

        update_dict = dict(row_sett)
        data_inizio = update_dict['data_inizio']
        data_fine = update_dict['data_fine']
        totale_settimana = float(update_dict['totale'] or 0.0)
        note_settimana = update_dict.get('note', '') or ""

        if hasattr(data_inizio, 'strftime'):
            dt_ini_str = data_inizio.strftime('%d/%m/%Y')
            dt_end_str = data_fine.strftime('%d/%m/%Y') if hasattr(data_fine, 'strftime') else str(data_fine)
        else:
            dt_ini_str = str(data_inizio)
            dt_end_str = str(data_fine)

        periodo_str = f"Dal {dt_ini_str} al {dt_end_str}"

        # 2. Fatturato precedente per confronto delta
        cur.execute('''
            SELECT totale FROM fatturato_settimanale
            WHERE cliente_id = %s AND id < %s
            ORDER BY id DESC
            LIMIT 1
        ''', (cliente_id, update_id))
        row_prec = cur.fetchone()
        totale_prec = float(row_prec['totale']) if row_prec else 0.0

        delta_settimana = totale_settimana - totale_prec
        perc_delta = ((delta_settimana / totale_prec) * 100) if totale_prec > 0 else (100.0 if totale_settimana > 0 else 0.0)

        # 3. Prodotti acquistati nel periodo
        cur.execute('''
            SELECT d.id, d.prodotto_id, d.codice_pdf, d.nome_pdf, d.um_pdf, d.prezzo_pdf, COALESCE(d.quantita, 1.0) AS quantita, p.nome AS prodotto_nome, COALESCE(c.nome, '–') AS categoria_nome
            FROM acquisti_settimanali_dettaglio d
            LEFT JOIN prodotti p ON d.prodotto_id = p.id
            LEFT JOIN categorie c ON p.categoria_id = c.id
            WHERE d.cliente_id = %s AND (d.update_id = %s OR (d.data_inizio = %s AND d.data_fine = %s))
        ''', (cliente_id, update_id, data_inizio, data_fine))
        acquistati_rows = cur.fetchall()
        acquistati = []
        for r in acquistati_rows:
            rd = dict(r)
            rd['prezzo_pdf'] = float(rd['prezzo_pdf'] or 0.0)
            rd['quantita'] = float(rd['quantita'] or 1.0)
            rd['totale_riga'] = round(rd['prezzo_pdf'] * rd['quantita'], 2)
            acquistati.append(rd)

        pids_acquistati = set(r['prodotto_id'] for r in acquistati if r['prodotto_id'] is not None)

        # 4. Prodotti abituali NON ACQUISTATI
        cur.execute('''
            SELECT p.id, p.codice, p.nome, COALESCE(c.nome, '–') AS categoria_nome, cp.prezzo_attuale, cp.prezzo_offerta
            FROM clienti_prodotti cp
            JOIN prodotti p ON cp.prodotto_id = p.id
            LEFT JOIN categorie c ON p.categoria_id = c.id
            WHERE cp.cliente_id = %s AND cp.lavorato = TRUE AND COALESCE(p.eliminato, FALSE) = FALSE
        ''', (cliente_id,))
        habitual_rows = cur.fetchall()
        
        prodotti_mancanti = []
        fatturato_mancante_stimato = 0.0
        for p in habitual_rows:
            p_dict = dict(p)
            if p_dict['id'] not in pids_acquistati:
                prezzo_stimato = float(p_dict['prezzo_offerta'] or p_dict['prezzo_attuale'] or 0.0)
                p_dict['prezzo_stimato'] = prezzo_stimato
                fatturato_mancante_stimato += prezzo_stimato
                prodotti_mancanti.append(p_dict)

        # 5. Prodotti potenziali non ancora acquistati
        cur.execute('''
            SELECT p.id, p.codice, p.nome, COALESCE(c.nome, '–') AS categoria_nome
            FROM clienti_prodotti cp
            JOIN prodotti p ON cp.prodotto_id = p.id
            LEFT JOIN categorie c ON p.categoria_id = c.id
            WHERE cp.cliente_id = %s AND cp.potenziale = TRUE AND COALESCE(p.eliminato, FALSE) = FALSE
        ''', (cliente_id,))
        potenziali_rows = cur.fetchall()
        prodotti_potenziali_mancanti = [dict(p) for p in potenziali_rows if dict(p)['id'] not in pids_acquistati]

        # 6. Storico caricamenti
        cur.execute('''
            SELECT f.id, f.data_inizio, f.data_fine, f.mese, f.anno, f.totale, f.note, f.data_inserimento, p.nome_file AS pdf_nome
            FROM fatturato_settimanale f
            LEFT JOIN acquisti_settimanali_pdf p ON f.cliente_id = p.cliente_id AND (f.data_inizio = p.data_inizio AND f.data_fine = p.data_fine)
            WHERE f.cliente_id = %s
            ORDER BY f.data_inizio DESC, f.id DESC
        ''', (cliente_id,))
        storico_rows = cur.fetchall()
        storico_settimanale = []
        for s in storico_rows:
            s_dict = dict(s)
            d_ini = s_dict.get('data_inizio')
            d_end = s_dict.get('data_fine')
            if d_ini and d_end:
                ini_str = d_ini.strftime('%d/%m/%Y') if hasattr(d_ini, 'strftime') else str(d_ini)
                end_str = d_end.strftime('%d/%m/%Y') if hasattr(d_end, 'strftime') else str(d_end)
                s_dict['periodo_str'] = f"Dal {ini_str} al {end_str}"
            else:
                s_dict['periodo_str'] = f"Settimana {s_dict.get('settimana', 1)} ({s_dict.get('anno', 2026)})"
            storico_settimanale.append(s_dict)

    return jsonify({
        "status": "ok",
        "has_data": True,
        "update_id": update_id,
        "data_inizio_iso": str(data_inizio),
        "data_fine_iso": str(data_fine),
        "periodo_str": periodo_str,
        "totale_settimana": totale_settimana,
        "note_settimana": note_settimana,
        "totale_prec": totale_prec,
        "delta_settimana": delta_settimana,
        "perc_delta": perc_delta,
        "acquistati": acquistati,
        "prodotti_mancanti": prodotti_mancanti,
        "prodotti_potenziali_mancanti": prodotti_potenziali_mancanti,
        "fatturato_mancante_stimato": fatturato_mancante_stimato,
        "storico_settimanale": storico_settimanale
    })


@app.route('/api/clienti/<int:cliente_id>/statistiche_settimanali_4w')
@login_required
def api_statistiche_settimanali_4w(cliente_id):
    with get_db() as db:
        cur = db.cursor()

        # 1. Recupera le ultime 4 settimane registrate
        cur.execute('''
            SELECT id, data_inizio, data_fine, settimana, mese, anno, totale, note
            FROM fatturato_settimanale
            WHERE cliente_id = %s
            ORDER BY data_inizio DESC, id DESC
            LIMIT 4
        ''', (cliente_id,))
        rows_4w_raw = cur.fetchall()

        if not rows_4w_raw:
            return jsonify({
                "status": "ok",
                "has_data": False,
                "totale_4w": 0.0,
                "media_settimanale": 0.0,
                "settimane": [],
                "prodotti_trend": [],
                "prodotti_nuovi": [],
                "prodotti_persi": []
            })

        weeks_chronological = list(reversed([dict(r) for r in rows_4w_raw]))
        num_weeks = len(weeks_chronological)
        
        update_ids = [w['id'] for w in weeks_chronological]
        totale_4w = sum(float(w['totale'] or 0.0) for w in weeks_chronological)
        media_4w = (totale_4w / num_weeks) if num_weeks > 0 else 0.0

        perc_trend = 0.0
        stato_trend = "stabile"
        if num_weeks >= 2:
            first_w = float(weeks_chronological[0]['totale'] or 0.0)
            last_w = float(weeks_chronological[-1]['totale'] or 0.0)
            delta_trend = last_w - first_w
            if first_w > 0:
                perc_trend = (delta_trend / first_w) * 100.0
            elif last_w > 0:
                perc_trend = 100.0
            
            if perc_trend > 3.0:
                stato_trend = "crescita"
            elif perc_trend < -3.0:
                stato_trend = "calo"

        settimane = []
        for idx, w in enumerate(weeks_chronological):
            d_ini = w['data_inizio']
            d_end = w['data_fine']
            ini_str = d_ini.strftime('%d/%m') if hasattr(d_ini, 'strftime') else str(d_ini)
            end_str = d_end.strftime('%d/%m') if hasattr(d_end, 'strftime') else str(d_end)
            settimane.append({
                "update_id": w['id'],
                "label": f"{ini_str} - {end_str}",
                "totale": float(w['totale'] or 0.0),
                "index": idx
            })

        # 2. Dettaglio acquisti per prodotto nelle 4 settimane
        cur.execute('''
            SELECT d.update_id, d.prodotto_id, d.codice_pdf, d.nome_pdf, d.um_pdf, d.prezzo_pdf, COALESCE(d.quantita, 1.0) AS quantita,
                   p.id AS p_id, p.codice AS p_codice, p.nome AS p_nome, COALESCE(c.nome, '–') AS categoria_nome
            FROM acquisti_settimanali_dettaglio d
            LEFT JOIN prodotti p ON d.prodotto_id = p.id
            LEFT JOIN categorie c ON p.categoria_id = c.id
            WHERE d.cliente_id = %s AND d.update_id = ANY(%s)
        ''', (cliente_id, update_ids))
        dettagli_4w = [dict(r) for r in cur.fetchall()]

        prod_map = {}
        for d in dettagli_4w:
            pid = d['prodotto_id'] or f"pdf_{d['nome_pdf']}"
            if pid not in prod_map:
                prod_map[pid] = {
                    "prodotto_id": d['prodotto_id'],
                    "nome": d['p_nome'] or d['nome_pdf'] or 'Prodotto Sconosciuto',
                    "codice": d['p_codice'] or d['codice_pdf'] or '–',
                    "categoria": d['categoria_nome'],
                    "um": d['um_pdf'] or 'PZ',
                    "weekly_qty": [0.0] * num_weeks,
                    "weekly_euro": [0.0] * num_weeks,
                    "totale_qty": 0.0,
                    "totale_spesa": 0.0,
                    "settimane_presenze": set()
                }
            
            u_id = d['update_id']
            w_idx = next((i for i, w in enumerate(weeks_chronological) if w['id'] == u_id), None)
            if w_idx is not None:
                q = float(d['quantita'] or 1.0)
                p = float(d['prezzo_pdf'] or 0.0)
                tot_e = q * p
                
                prod_map[pid]['weekly_qty'][w_idx] += q
                prod_map[pid]['weekly_euro'][w_idx] += tot_e
                prod_map[pid]['totale_qty'] += q
                prod_map[pid]['totale_spesa'] += tot_e
                prod_map[pid]['settimane_presenze'].add(w_idx)

        prodotti_trend = []
        prodotti_nuovi = []
        prodotti_persi = []

        for pid, pdata in prod_map.items():
            wq = pdata['weekly_qty']
            t_qty = round(pdata['totale_qty'], 2)
            t_euro = round(pdata['totale_spesa'], 2)
            
            if num_weeks >= 2:
                q_first = sum(wq[:num_weeks//2])
                q_last = sum(wq[num_weeks//2:])
                if q_last > q_first * 1.05:
                    p_trend = "crescita"
                elif q_last < q_first * 0.95:
                    p_trend = "calo"
                else:
                    p_trend = "stabile"
            else:
                p_trend = "stabile"

            item_res = {
                "prodotto_id": pdata["prodotto_id"],
                "nome": pdata["nome"],
                "codice": pdata["codice"],
                "categoria": pdata["categoria"],
                "um": pdata["um"],
                "weekly_qty": [round(x, 2) for x in wq],
                "weekly_euro": [round(x, 2) for x in pdata['weekly_euro']],
                "totale_qty": t_qty,
                "totale_spesa": t_euro,
                "trend": p_trend
            }
            prodotti_trend.append(item_res)

            if num_weeks >= 2 and 0 not in pdata['settimane_presenze'] and (num_weeks - 1) in pdata['settimane_presenze']:
                prodotti_nuovi.append(item_res)

        cur.execute('''
            SELECT p.id, p.codice, p.nome, COALESCE(c.nome, '–') AS categoria, cp.prezzo_attuale, cp.prezzo_offerta
            FROM clienti_prodotti cp
            JOIN prodotti p ON cp.prodotto_id = p.id
            LEFT JOIN categorie c ON p.categoria_id = c.id
            WHERE cp.cliente_id = %s AND cp.lavorato = TRUE AND COALESCE(p.eliminato, FALSE) = FALSE
        ''', (cliente_id,))
        habitual_all = [dict(r) for r in cur.fetchall()]

        last_2_w_indices = set(range(max(0, num_weeks - 2), num_weeks))
        for hab in habitual_all:
            h_id = hab['id']
            p_entry = prod_map.get(h_id)
            has_recent = False
            if p_entry:
                if any(w_i in p_entry['settimane_presenze'] for w_i in last_2_w_indices):
                    has_recent = True
            
            if not has_recent:
                prodotti_persi.append({
                    "prodotto_id": hab['id'],
                    "nome": hab['nome'],
                    "codice": hab['codice'] or '–',
                    "categoria": hab['categoria'],
                    "prezzo": float(hab['prezzo_offerta'] or hab['prezzo_attuale'] or 0.0)
                })

        prodotti_trend.sort(key=lambda x: x['totale_spesa'], reverse=True)

        return jsonify({
            "status": "ok",
            "has_data": True,
            "num_settimane": num_weeks,
            "totale_4w": round(totale_4w, 2),
            "media_settimanale": round(media_4w, 2),
            "perc_trend": round(perc_trend, 1),
            "stato_trend": stato_trend,
            "settimane": settimane,
            "prodotti_trend": prodotti_trend,
            "prodotti_nuovi": prodotti_nuovi,
            "prodotti_persi": prodotti_persi
        })


@app.route('/api/statistiche_portfolio')
@login_required
def api_statistiche_portfolio():
    def get_first_val(row, default=0.0):
        if not row:
            return default
        if isinstance(row, dict):
            for k in ['sum', 'coalesce', 'totale', 'count']:
                if k in row:
                    return row[k]
            return list(row.values())[0]
        else:
            return row[0]

    with get_db() as db:
        cur = db.cursor()

        # 1. Calcoli dello Stato Clienti
        cur.execute('SELECT id, nome, zona FROM clienti')
        all_clienti = [dict(r) if isinstance(r, dict) else {"id": r[0], "nome": r[1], "zona": r[2]} for r in cur.fetchall()]
        tot_clienti = len(all_clienti)

        oggi = datetime.today()
        cur_month = oggi.month
        cur_year = oggi.year
        cur_day = oggi.day

        # Identifica clienti attivi, inattivi, bloccati
        # Calcoliamo i fatturati per gli ultimi periodi
        mese_prec = 12 if cur_month == 1 else cur_month - 1
        anno_prec = cur_year - 1 if cur_month == 1 else cur_year
        mese_due_fa = 12 if cur_month <= 2 else cur_month - 2
        anno_due_fa = cur_year - 1 if cur_month <= 2 else cur_year

        cur.execute('''
            SELECT 
                cliente_id,
                COALESCE(SUM(CASE WHEN mese = %s AND anno = %s THEN totale ELSE 0 END), 0) AS cur_tot,
                COALESCE(SUM(CASE WHEN mese = %s AND anno = %s THEN totale ELSE 0 END), 0) AS prec_tot,
                COALESCE(SUM(CASE WHEN mese = %s AND anno = %s THEN totale ELSE 0 END), 0) AS due_fa_tot,
                COALESCE(SUM(totale), 0) AS totale_storico
            FROM fatturato
            GROUP BY cliente_id
        ''', (cur_month, cur_year, mese_prec, anno_prec, mese_due_fa, anno_due_fa))
        fatturato_map = {}
        for r in cur.fetchall():
            d = dict(r) if isinstance(r, dict) else {"cliente_id": r[0], "cur_tot": r[1], "prec_tot": r[2], "due_fa_tot": r[3], "totale_storico": r[4]}
            fatturato_map[d["cliente_id"]] = d

        attivi = 0
        bloccati = 0
        inattivi = 0
        for c in all_clienti:
            c_id = c["id"]
            f = fatturato_map.get(c_id, {"cur_tot": 0.0, "prec_tot": 0.0, "due_fa_tot": 0.0, "totale_storico": 0.0})
            if f["cur_tot"] > 0 or f["prec_tot"] > 0:
                attivi += 1
            elif f["due_fa_tot"] > 0:
                bloccati += 1
            else:
                inattivi += 1

        # 2. Statistica del Fatturato nello stesso periodo in base al mese precedente
        # Mese corrente (MTD)
        t_mtd_start = f"{cur_year:04d}-{cur_month:02d}-01"
        t_mtd_end = oggi.strftime('%Y-%m-%d')

        # Mese precedente (PMTD)
        prev_month = 12 if cur_month == 1 else cur_month - 1
        prev_year = cur_year - 1 if cur_month == 1 else cur_year
        import calendar
        last_day_prev = calendar.monthrange(prev_year, prev_month)[1]
        prev_day_end = min(cur_day, last_day_prev)
        t_pmtd_start = f"{prev_year:04d}-{prev_month:02d}-01"
        t_pmtd_end = f"{prev_year:04d}-{prev_month:02d}-{prev_day_end:02d}"

        cur.execute('SELECT SUM(totale) FROM fatturato_settimanale WHERE data_inizio >= %s AND data_inizio <= %s', (t_mtd_start, t_mtd_end))
        mtd_tot = float(get_first_val(cur.fetchone()) or 0.0)

        cur.execute('SELECT SUM(totale) FROM fatturato_settimanale WHERE data_inizio >= %s AND data_inizio <= %s', (t_pmtd_start, t_pmtd_end))
        pmtd_tot = float(get_first_val(cur.fetchone()) or 0.0)

        delta_pmtd = mtd_tot - pmtd_tot
        perc_pmtd = round((delta_pmtd / pmtd_tot * 100), 1) if pmtd_tot > 0 else 100.0 if mtd_tot > 0 else 0.0

        # Totale storico cumulato
        cur.execute('SELECT SUM(totale) FROM fatturato_settimanale')
        tot_cumulato = float(get_first_val(cur.fetchone()) or 0.0)

        # 3. Differenze fatturati ultime settimane (Ultime 6 settimane)
        cur.execute('''
            SELECT data_inizio, data_fine, SUM(totale) AS totale_settimana
            FROM fatturato_settimanale
            GROUP BY data_inizio, data_fine
            ORDER BY data_inizio DESC, data_fine DESC
            LIMIT 6
        ''')
        weeks_raw = cur.fetchall()
        weeks_chrono = []
        for r in reversed(weeks_raw):
            if isinstance(r, dict):
                d_ini = r.get('data_inizio')
                d_end = r.get('data_fine')
                tot = float(r.get('totale_settimana') or r.get('sum') or 0.0)
            else:
                d_ini = r[0]
                d_end = r[1]
                tot = float(r[2] or 0.0)
            
            ini_str = d_ini.strftime('%d/%m') if hasattr(d_ini, 'strftime') else str(d_ini)
            end_str = d_end.strftime('%d/%m') if hasattr(d_end, 'strftime') else str(d_end)
            
            weeks_chrono.append({
                "label": f"{ini_str} - {end_str}",
                "totale": round(tot, 2),
                "delta": 0.0,
                "perc": 0.0
            })

        for i in range(1, len(weeks_chrono)):
            prev_val = weeks_chrono[i-1]["totale"]
            cur_val = weeks_chrono[i]["totale"]
            diff = cur_val - prev_val
            perc = round((diff / prev_val * 100), 1) if prev_val > 0 else 100.0 if cur_val > 0 else 0.0
            weeks_chrono[i]["delta"] = round(diff, 2)
            weeks_chrono[i]["perc"] = perc

        # 4. Prodotti Inseriti / Persi nelle ultime 4 settimane
        cur.execute('SELECT DISTINCT data_inizio FROM fatturato_settimanale ORDER BY data_inizio DESC LIMIT 4')
        last_4w_dates = [r['data_inizio'] if isinstance(r, dict) else r[0] for r in cur.fetchall()]
        
        prev_4w_dates = []
        if last_4w_dates:
            min_last_date = min(last_4w_dates)
            cur.execute('SELECT DISTINCT data_inizio FROM fatturato_settimanale WHERE data_inizio < %s ORDER BY data_inizio DESC LIMIT 4', (min_last_date,))
            prev_4w_dates = [r['data_inizio'] if isinstance(r, dict) else r[0] for r in cur.fetchall()]

        prodotti_nuovi = []
        prodotti_persi = []

        if last_4w_dates and prev_4w_dates:
            last_placeholders = ",".join(["%s"] * len(last_4w_dates))
            prev_placeholders = ",".join(["%s"] * len(prev_4w_dates))

            # Nuovi prodotti inseriti
            query_nuovi = f'''
                SELECT p.id, p.codice, p.nome, COALESCE(cat.nome, '–') AS categoria, SUM(d.quantita) AS tot_qty, COUNT(DISTINCT d.cliente_id) AS tot_clienti
                FROM acquisti_settimanali_dettaglio d
                JOIN prodotti p ON d.prodotto_id = p.id
                LEFT JOIN categorie cat ON p.categoria_id = cat.id
                WHERE d.data_inizio IN ({last_placeholders})
                  AND d.prodotto_id NOT IN (
                      SELECT DISTINCT prodotto_id FROM acquisti_settimanali_dettaglio
                      WHERE data_inizio IN ({prev_placeholders}) AND prodotto_id IS NOT NULL
                  )
                GROUP BY p.id, p.codice, p.nome, cat.nome
                ORDER BY tot_qty DESC LIMIT 8
            '''
            cur.execute(query_nuovi, last_4w_dates + prev_4w_dates)
            for r in cur.fetchall():
                d = dict(r) if isinstance(r, dict) else {"id": r[0], "codice": r[1], "nome": r[2], "categoria": r[3], "tot_qty": r[4], "tot_clienti": r[5]}
                prodotti_nuovi.append({
                    "id": d["id"],
                    "codice": d["codice"] or '–',
                    "nome": d["nome"],
                    "categoria": d["categoria"],
                    "tot_qty": round(float(d["tot_qty"] or 0.0), 1),
                    "tot_clienti": d["tot_clienti"]
                })

            # Prodotti persi
            query_persi = f'''
                SELECT p.id, p.codice, p.nome, COALESCE(cat.nome, '–') AS categoria, SUM(d.quantita) AS tot_qty, COUNT(DISTINCT d.cliente_id) AS tot_clienti
                FROM acquisti_settimanali_dettaglio d
                JOIN prodotti p ON d.prodotto_id = p.id
                LEFT JOIN categorie cat ON p.categoria_id = cat.id
                WHERE d.data_inizio IN ({prev_placeholders})
                  AND d.prodotto_id NOT IN (
                      SELECT DISTINCT prodotto_id FROM acquisti_settimanali_dettaglio
                      WHERE d.data_inizio IN ({last_placeholders}) AND prodotto_id IS NOT NULL
                  )
                GROUP BY p.id, p.codice, p.nome, cat.nome
                ORDER BY tot_qty DESC LIMIT 8
            '''
            cur.execute(query_persi, prev_4w_dates + last_4w_dates)
            for r in cur.fetchall():
                d = dict(r) if isinstance(r, dict) else {"id": r[0], "codice": r[1], "nome": r[2], "categoria": r[3], "tot_qty": r[4], "tot_clienti": r[5]}
                prodotti_persi.append({
                    "id": d["id"],
                    "codice": d["codice"] or '–',
                    "nome": d["nome"],
                    "categoria": d["categoria"],
                    "tot_qty": round(float(d["tot_qty"] or 0.0), 1),
                    "tot_clienti": d["tot_clienti"]
                })

        # 5. Top growing and declining clients
        growing_clients = []
        declining_clients = []
        if last_4w_dates and prev_4w_dates:
            last_placeholders = ",".join(["%s"] * len(last_4w_dates))
            prev_placeholders = ",".join(["%s"] * len(prev_4w_dates))

            cur.execute(f'''
                SELECT c.id, c.nome, c.zona,
                       COALESCE(SUM(CASE WHEN f.data_inizio IN ({last_placeholders}) THEN f.totale ELSE 0 END), 0) AS cur_tot,
                       COALESCE(SUM(CASE WHEN f.data_inizio IN ({prev_placeholders}) THEN f.totale ELSE 0 END), 0) AS prev_tot
                FROM clienti c
                LEFT JOIN fatturato_settimanale f ON c.id = f.cliente_id
                GROUP BY c.id, c.nome, c.zona
            ''', last_4w_dates + prev_4w_dates)
            
            clienti_performance = []
            for r in cur.fetchall():
                d = dict(r) if isinstance(r, dict) else {"id": r[0], "nome": r[1], "zona": r[2], "cur_tot": r[3], "prev_tot": r[4]}
                cur_tot = float(d["cur_tot"] or 0.0)
                prev_tot = float(d["prev_tot"] or 0.0)
                delta = cur_tot - prev_tot
                perc = round((delta / prev_tot * 100), 1) if prev_tot > 0 else 100.0 if cur_tot > 0 else 0.0

                clienti_performance.append({
                    "id": d["id"],
                    "nome": d["nome"],
                    "zona": d["zona"] or '–',
                    "cur_tot": round(cur_tot, 2),
                    "prev_tot": round(prev_tot, 2),
                    "delta": round(delta, 2),
                    "perc": perc
                })

            growing_clients = [c for c in clienti_performance if c["delta"] > 0.1]
            growing_clients.sort(key=lambda x: x["delta"], reverse=True)
            growing_clients = growing_clients[:5]

            declining_clients = [c for c in clienti_performance if c["delta"] < -0.1]
            declining_clients.sort(key=lambda x: x["delta"])
            declining_clients = declining_clients[:5]

        # 6. Ripartizione zone con clienti e fatturato
        # Calcoliamo i fatturati per zona
        cur.execute('''
            SELECT c.zona, COUNT(DISTINCT c.id) AS num_clienti, COALESCE(SUM(f.totale), 0) AS tot_fatturato
            FROM clienti c
            LEFT JOIN fatturato_settimanale f ON c.id = f.cliente_id
            GROUP BY c.zona
            ORDER BY tot_fatturato DESC
        ''')
        zone_perf = []
        for r in cur.fetchall():
            d = dict(r) if isinstance(r, dict) else {"zona": r[0], "num_clienti": r[1], "tot_fatturato": r[2]}
            z_name = d["zona"] or 'Altre Zone'
            n_cli = int(d["num_clienti"] or 0)
            tot_fat = float(d["tot_fatturato"] or 0.0)
            avg_cli = round(tot_fat / n_cli, 2) if n_cli > 0 else 0.0
            zone_perf.append({
                "zona": z_name,
                "num_clienti": n_cli,
                "tot_fatturato": round(tot_fat, 2),
                "avg_per_cliente": avg_cli
            })

        # Top 5 clienti per fatturato settimanale assoluto degli ultimi 4 update
        top_clienti_4w = []
        if last_4w_dates:
            last_placeholders = ",".join(["%s"] * len(last_4w_dates))
            cur.execute(f'''
                SELECT c.id, c.nome, c.zona, SUM(f.totale) AS tot_4w
                FROM clienti c
                JOIN fatturato_settimanale f ON c.id = f.cliente_id
                WHERE f.data_inizio IN ({last_placeholders})
                GROUP BY c.id, c.nome, c.zona
                ORDER BY tot_4w DESC
                LIMIT 5
            ''', last_4w_dates)
            for r in cur.fetchall():
                d = dict(r) if isinstance(r, dict) else {"id": r[0], "nome": r[1], "zona": r[2], "tot_4w": r[3]}
                top_clienti_4w.append({
                    "id": d["id"],
                    "nome": d["nome"],
                    "zona": d["zona"] or '–',
                    "totale_4w": round(float(d["tot_4w"] or 0.0), 2)
                })

        return jsonify({
            "status": "ok",
            "tot_clienti": tot_clienti,
            "attivi": attivi,
            "bloccati": bloccati,
            "inattivi": inattivi,
            "mtd_tot": round(mtd_tot, 2),
            "pmtd_tot": round(pmtd_tot, 2),
            "delta_pmtd": round(delta_pmtd, 2),
            "perc_pmtd": perc_pmtd,
            "tot_cumulato": round(tot_cumulato, 2),
            "weeks_chrono": weeks_chrono,
            "prodotti_nuovi": prodotti_nuovi,
            "prodotti_persi": prodotti_persi,
            "growing_clients": growing_clients,
            "declining_clients": declining_clients,
            "zone_perf": zone_perf,
            "top_clienti_4w": top_clienti_4w
        })



@app.route('/clienti/promo_scadenze/carica', methods=['POST'])
@login_required
def carica_promo_scadenze():
    referer = request.referrer or url_for('clienti')
    redirect_url = url_for('lista_volantini_beta') if 'beta-volantini' in referer else url_for('clienti')

    pdf_file = request.files.get('pdf_file')
    if not pdf_file or not pdf_file.filename:
        flash("Seleziona un file PDF valido.", "warning")
        return redirect(redirect_url)

    if not pdf_file.filename.lower().endswith('.pdf'):
        flash("Il file caricato deve essere in formato PDF.", "warning")
        return redirect(redirect_url)

    # Salvataggio temporaneo
    import tempfile
    temp_dir = tempfile.gettempdir()
    temp_path = os.path.join(temp_dir, f"promo_scad_{int(time.time())}.pdf")
    pdf_file.save(temp_path)

    try:
        # Estrai prodotti dal PDF usando la funzione specifica per le scadenze
        offers = parse_promo_scadenze_from_pdf(temp_path)
        
        if not offers:
            flash("Nessun prodotto trovato nel file PDF.", "warning")
            return redirect(redirect_url)

        with get_db() as db:
            cur = db.cursor()
            
            # Caricamento in memoria di tutti i codici prodotto per lookup istantaneo (ottimizzazione O(1))
            cur.execute("SELECT id, codice FROM prodotti WHERE codice IS NOT NULL AND codice != ''")
            prod_map = {}
            for r in cur.fetchall():
                p_dict = dict(r) if isinstance(r, dict) else {"id": r[0], "codice": r[1]}
                cod = str(p_dict["codice"]).strip()
                prod_map[cod] = p_dict["id"]
                prod_map[cod.lstrip('0')] = p_dict["id"]
                try:
                    prod_map[str(int(cod))] = p_dict["id"]
                except ValueError:
                    pass

            # Pulisce le promo precedenti (azzerare quella precedente)
            cur.execute('DELETE FROM promo_scadenze_prodotti')
            canonical_cats_map = _sync_canonical_cats_app(db)

            # Prepara il batch di dati da inserire
            insert_data = []
            for off in offers:
                code = off.get('code')
                name = off.get('name', 'Prodotto')
                price = off.get('price', 0.0)
                um = off.get('um', 'PZ')
                scadenza = off.get('scadenza', '')
                quantita = off.get('quantita', '')
                cat_name = off.get('categoria', 'SCADENZE').upper().strip()

                # Trova corrispondenza
                prodotto_id = None
                if code:
                    prodotto_id = prod_map.get(code)
                    if not prodotto_id:
                        prodotto_id = prod_map.get(code.lstrip('0'))
                    if not prodotto_id:
                        try:
                            prodotto_id = prod_map.get(str(int(code)))
                        except ValueError:
                            pass

                # Se non esiste nel database, lo creiamo direttamente in una delle 5 categorie ufficiali!
                if not prodotto_id:
                    cat_id, _ = _resolve_canonical_cat_id_app(db, cat_name, name, cat_cache=canonical_cats_map)

                    price_str = f"{price:.2f}"
                    cur.execute("""
                        INSERT INTO prodotti (codice, nome, prezzo, prezzo_con_simbolo, is_promo_mensile, categoria_id)
                        VALUES (%s, %s, %s, %s, %s, %s)
                        RETURNING id
                    """, (code, name, price, f"€ {price_str}", False, cat_id))
                    try:
                        row_new = cur.fetchone()
                        if row_new:
                            prodotto_id = row_new['id'] if isinstance(row_new, dict) else row_new[0]
                    except Exception:
                        pass
                    if not prodotto_id:
                        cur.execute("SELECT id FROM prodotti WHERE codice = %s LIMIT 1", (code,))
                        row_new = cur.fetchone()
                        if row_new:
                            prodotto_id = row_new['id'] if isinstance(row_new, dict) else row_new[0]
                    
                    # Aggiorniamo la mappa in memoria
                    if prodotto_id:
                        prod_map[code] = prodotto_id

                insert_data.append((code, name, price, um, scadenza, quantita, prodotto_id))

            # Inserimento batch ad altissime prestazioni
            cur.executemany('''
                INSERT INTO promo_scadenze_prodotti (codice, nome, prezzo, um, scadenza, quantita, prodotto_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            ''', insert_data)
            
            db.commit()
            flash(f"Promo scadenze caricata con successo! Trovati e sincronizzati {len(offers)} prodotti.", "success")
    except Exception as e:
        flash(f"Si è verificato un errore durante l'elaborazione del PDF: {e}", "danger")
    finally:
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except Exception:
            pass

    return redirect(redirect_url)


def get_preset_default_dict(tipo="promo_mensile"):
    """Recupera il preset salvato come default dal database o da file locale."""
    preset = {}
    keys = []
    if tipo:
        keys.append(f"preset_{tipo}")
    keys.append('preset_promo_mensile')
    keys.append('preset_default')

    for k in keys:
        try:
            with get_db() as conn:
                cur = conn.cursor()
                cur.execute("SELECT valore FROM volantini_impostazioni WHERE chiave = %s", (k,))
                row = cur.fetchone()
                if row and row['valore']:
                    preset = json.loads(row['valore'])
                    if preset:
                        return preset
        except Exception as e:
            print(f"Errore lettura preset default ({k}) da DB: {e}", flush=True)

    if not preset:
        preset_path = os.path.join(app.root_path, 'preset_default.json')
        if os.path.exists(preset_path):
            try:
                with open(preset_path, 'r', encoding='utf-8') as f:
                    preset = json.load(f)
            except Exception:
                pass
    return preset or {}


@app.route('/api/salva_preset_default', methods=['POST'])
@login_required
def api_salva_preset_default():
    try:
        preset_data = request.json or {}
        preset_str = json.dumps(preset_data, ensure_ascii=False)
        tipo = preset_data.get("tipo") or "promo_mensile"
        
        # 1. Salva nel database (persistente su Render)
        try:
            with get_db() as conn:
                cur = conn.cursor()
                keys = ['preset_default', f'preset_{tipo}', 'preset_promo_mensile']
                for k in set(keys):
                    cur.execute("""
                        INSERT INTO volantini_impostazioni (chiave, valore, aggiornato_il)
                        VALUES (%s, %s, CURRENT_TIMESTAMP)
                        ON CONFLICT (chiave) 
                        DO UPDATE SET valore = EXCLUDED.valore, aggiornato_il = CURRENT_TIMESTAMP
                    """, (k, preset_str))
                conn.commit()
        except Exception as db_e:
            print(f"Errore salvataggio preset in DB: {db_e}", flush=True)

        # 2. Salva in preset_default.json nella project root
        try:
            preset_path = os.path.join(app.root_path, 'preset_default.json')
            with open(preset_path, 'w', encoding='utf-8') as f:
                f.write(preset_str)
        except Exception:
            pass
            
        return jsonify({"status": "ok", "message": "Coordinate, dimensioni foglio/celle e stili salvati come Default!"})
    except Exception as e:
        print("Errore nel salvataggio del preset di default:", e, flush=True)
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route('/api/carica_preset_default', methods=['GET'])
@login_required
def api_carica_preset_default():
    try:
        preset_data = get_preset_default_dict()
        if preset_data:
            return jsonify({"status": "ok", "preset": preset_data})
        else:
            return jsonify({"status": "not_found", "message": "Nessun preset default salvato sul server"})
    except Exception as e:
        print("Errore nel caricamento del preset di default:", e, flush=True)
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route('/api/importa-pdf-scadenze', methods=['POST'])
@login_required
def api_importa_pdf_scadenze():
    if 'pdf_file' not in request.files:
        return jsonify({"status": "error", "message": "Nessun file inviato"}), 400
        
    pdf_file = request.files['pdf_file']
    if pdf_file.filename == '':
        return jsonify({"status": "error", "message": "Nessun file selezionato"}), 400
        
    if not pdf_file.filename.lower().endswith('.pdf'):
        return jsonify({"status": "error", "message": "Il file deve essere un PDF"}), 400

    import tempfile
    temp_dir = tempfile.gettempdir()
    temp_path = os.path.join(temp_dir, f"promo_scad_{int(time.time())}.pdf")
    pdf_file.save(temp_path)

    try:
        offers = parse_promo_scadenze_from_pdf(temp_path)
        if not offers:
            return jsonify({"status": "error", "message": "Nessun prodotto trovato nel PDF"}), 400

        with get_db() as db:
            cur = db.cursor()
            
            # Carica in memoria i prodotti per codice
            cur.execute("SELECT id, codice FROM prodotti WHERE codice IS NOT NULL AND codice != ''")
            prod_map = {}
            for r in cur.fetchall():
                p_dict = dict(r) if isinstance(r, dict) else {"id": r[0], "codice": r[1]}
                cod = str(p_dict["codice"]).strip()
                prod_map[cod] = p_dict["id"]
                prod_map[cod.lstrip('0')] = p_dict["id"]
                try:
                    prod_map[str(int(cod))] = p_dict["id"]
                except ValueError:
                    pass

            # Pulisce le promo scadenze precedenti
            cur.execute('DELETE FROM promo_scadenze_prodotti')
            canonical_cats_map = _sync_canonical_cats_app(db)

            insert_data = []
            for off in offers:
                code = off.get('code')
                name = off.get('name', 'Prodotto')
                price = off.get('price', 0.0)
                um = off.get('um', 'PZ')
                scadenza = off.get('scadenza', '')
                quantita = off.get('quantita', '')
                cat_name = off.get('categoria', 'SCADENZE').upper().strip()

                prodotto_id = None
                if code:
                    prodotto_id = prod_map.get(code)
                    if not prodotto_id:
                        prodotto_id = prod_map.get(code.lstrip('0'))
                    if not prodotto_id:
                        try:
                            prodotto_id = prod_map.get(str(int(code)))
                        except ValueError:
                            pass

                # Se non esiste nel database, lo creiamo direttamente in una delle 5 categorie ufficiali!
                if not prodotto_id:
                    cat_id, _ = _resolve_canonical_cat_id_app(db, cat_name, name, cat_cache=canonical_cats_map)

                    price_str = f"{price:.2f}"
                    cur.execute("""
                        INSERT INTO prodotti (codice, nome, prezzo, prezzo_con_simbolo, is_promo_mensile, categoria_id)
                        VALUES (%s, %s, %s, %s, %s, %s)
                        RETURNING id
                    """, (code, name, price, f"€ {price_str}", False, cat_id))
                    try:
                        row_new = cur.fetchone()
                        if row_new:
                            prodotto_id = row_new['id'] if isinstance(row_new, dict) else row_new[0]
                    except Exception:
                        pass
                    if not prodotto_id:
                        cur.execute("SELECT id FROM prodotti WHERE codice = %s LIMIT 1", (code,))
                        row_new = cur.fetchone()
                        if row_new:
                            prodotto_id = row_new['id'] if isinstance(row_new, dict) else row_new[0]
                    
                    # Aggiorniamo la mappa in memoria
                    if prodotto_id:
                        prod_map[code] = prodotto_id

                insert_data.append((code, name, price, um, scadenza, quantita, prodotto_id))

            cur.executemany('''
                INSERT INTO promo_scadenze_prodotti (codice, nome, prezzo, um, scadenza, quantita, prodotto_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            ''', insert_data)
            
            db.commit()

        return jsonify({
            "status": "ok",
            "message": f"Promo scadenze caricata con successo! Sincronizzati {len(offers)} prodotti.",
            "count": len(offers)
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"status": "error", "message": f"Errore scansione ed elaborazione: {str(e)}"}), 500
    finally:
        if os.path.exists(temp_path):
            try: os.remove(temp_path)
            except: pass


@app.route('/api/promo_scadenze')
@login_required
def api_promo_scadenze():
    with get_db() as db:
        cur = db.cursor()
        
        # Seleziona tutti i prodotti caricati nella promo scadenze attuale
        cur.execute('''
            SELECT id, codice, nome, prezzo, um, scadenza, quantita, prodotto_id
            FROM promo_scadenze_prodotti
            ORDER BY id
        ''')
        rows = cur.fetchall()
        
        prodotti_promo = []
        prod_ids = []
        for r in rows:
            p_dict = dict(r) if isinstance(r, dict) else {
                "id": r[0], "codice": r[1], "nome": r[2], "prezzo": r[3], "um": r[4], "scadenza": r[5], "quantita": r[6], "prodotto_id": r[7]
            }
            pid = p_dict["prodotto_id"]
            prodotti_promo.append({
                "id": p_dict["id"],
                "codice": p_dict["codice"] or '–',
                "nome": p_dict["nome"],
                "prezzo": p_dict["prezzo"] or 0.0,
                "um": p_dict["um"] or 'PZ',
                "scadenza": p_dict["scadenza"] or '–',
                "quantita": p_dict["quantita"] or '–',
                "prodotto_id": pid,
                "clienti": []
            })
            if pid:
                prod_ids.append(pid)
                
        # Carica tutti i clienti associati in una singola query
        clienti_per_prodotto = {}
        if prod_ids:
            placeholders = ",".join(["%s"] * len(prod_ids))
            phone_col = _detect_phone_column(cur) or "telefono"
            cur.execute(f'''
                SELECT cp.prodotto_id, c.id AS cliente_id, c.nome AS cliente_nome, c.zona AS cliente_zona, c.{phone_col} AS cliente_telefono
                FROM clienti_prodotti cp
                JOIN clienti c ON cp.cliente_id = c.id
                WHERE cp.prodotto_id IN ({placeholders}) AND cp.lavorato = TRUE
                ORDER BY c.nome
            ''', prod_ids)
            for r in cur.fetchall():
                d = dict(r) if isinstance(r, dict) else {
                    "prodotto_id": r[0], "cliente_id": r[1], "cliente_nome": r[2], "cliente_zona": r[3], "cliente_telefono": r[4]
                }
                pid_val = d["prodotto_id"]
                if pid_val not in clienti_per_prodotto:
                    clienti_per_prodotto[pid_val] = []
                clienti_per_prodotto[pid_val].append({
                    "id": d["cliente_id"],
                    "nome": d["cliente_nome"],
                    "zona": d["cliente_zona"] or '–',
                    "telefono": d["cliente_telefono"] or ''
                })
                
        # Associa i clienti in memoria in O(1)
        for p in prodotti_promo:
            pid = p["prodotto_id"]
            if pid in clienti_per_prodotto:
                p["clienti"] = clienti_per_prodotto[pid]
            
        return jsonify({
            "status": "ok",
            "has_data": len(prodotti_promo) > 0,
            "prodotti": prodotti_promo
        })


@app.route('/clienti/rimuovi/<int:id>', methods=['POST'])
@login_required
def elimina_cliente(id):
    with get_db() as db:
        cur = db.cursor()
        cur.execute('SELECT * FROM clienti WHERE id=%s', (id,))
        cliente = cur.fetchone()
        if not cliente:
            flash('Cliente non trovato.', 'danger')
            return redirect(url_for('clienti'))

        cur.execute('DELETE FROM fatturato WHERE cliente_id=%s', (id,))
        cur.execute('DELETE FROM clienti_prodotti WHERE cliente_id=%s', (id,))
        cur.execute('DELETE FROM clienti WHERE id=%s', (id,))
        db.commit()
        flash('Cliente rimosso con successo.', 'success')
        return redirect(url_for('clienti'))


@app.route('/clienti/fatturato_totale')
@login_required
def fatturato_totale_clienti():
    with get_db() as db:
        cur = db.cursor()
        cur.execute('''
            SELECT c.id, c.nome, c.zona, COALESCE(SUM(f.totale),0) AS fatturato_totale
            FROM clienti c
            LEFT JOIN fatturato f ON c.id=f.cliente_id
            GROUP BY c.id, c.nome, c.zona
            ORDER BY fatturato_totale DESC, c.nome ASC
        ''')
        clienti = cur.fetchall()
    return render_template('01_clienti/05_fatturato_totale.html', clienti=clienti)

# ============================
# ROUTE PRODOTTI
# ============================

@app.route('/prodotti')
@login_required
def prodotti():
    q = request.args.get('q', '').strip()

    with get_db() as db:
        cur = db.cursor()
        # Assicura la presenza delle colonne estese e sincronizza le 5 categorie ufficiali
        try:
            from volantini_3_ai import _ensure_prodotti_catalog_columns, sync_canonical_categories
            _ensure_prodotti_catalog_columns(db)
            sync_canonical_categories(db)
        except Exception as _sync_e:
            print(f"prodotti() canonical sync warning: {_sync_e}")
            try: db.rollback()
            except Exception: pass

        def _norm_prod_row(row_dict):
            d = dict(row_dict)
            img = (d.get('immagine') or '').strip()
            if img and not img.startswith(('http://', 'https://', '/', 'data:')):
                d['immagine'] = f"/static/uploads/volantino_prodotti/{img}"
            else:
                d['immagine'] = img
            return d

        # Recupera tutte le categorie
        cur.execute('SELECT id, nome, immagine FROM categorie ORDER BY nome')
        categorie_rows = cur.fetchall()
        categorie = [{'id': c['id'], 'nome': c['nome'], 'immagine': c['immagine'] or None} for c in categorie_rows]

        # Prodotti per categoria
        prodotti_per_categoria = {}
        for c in categorie:
            query = '''
                SELECT p.id, p.nome, p.codice, p.categoria_id, p.immagine, p.marca, p.confezionamento, p.descrizione, p.prezzo
                FROM prodotti p
                LEFT JOIN categorie c ON p.categoria_id = c.id
                WHERE c.nome = %s AND COALESCE(p.eliminato, FALSE) = FALSE
            '''
            params = [c['nome']]
            if q:
                query += ' AND p.nome ILIKE %s'
                params.append(f'%{q}%')
            cur.execute(query, params)
            prodotti_rows = cur.fetchall()
            prodotti_per_categoria[c['nome']] = [_norm_prod_row(p) for p in prodotti_rows]

        # Prodotti senza categoria
        query_senza = '''
            SELECT p.id, p.nome, p.codice, p.categoria_id, p.immagine, p.marca, p.confezionamento, p.descrizione, p.prezzo
            FROM prodotti p
            WHERE p.categoria_id IS NULL AND COALESCE(p.eliminato, FALSE) = FALSE
        '''
        params_senza = []
        if q:
            query_senza += ' AND p.nome ILIKE %s'
            params_senza.append(f'%{q}%')
        cur.execute(query_senza, params_senza)
        prodotti_senza_rows = cur.fetchall()
        prodotti_senza_categoria = [_norm_prod_row(p) for p in prodotti_senza_rows]

        # Tutti i prodotti attivi (per lo strumento di gestione massiva)
        cur.execute('''
            SELECT p.id, p.nome, p.codice, p.categoria_id, p.immagine, p.marca, p.confezionamento, p.descrizione, p.prezzo, c.nome AS categoria_nome
            FROM prodotti p
            LEFT JOIN categorie c ON p.categoria_id = c.id
            WHERE COALESCE(p.eliminato, FALSE) = FALSE
            ORDER BY p.nome
        ''')
        tutti_rows = cur.fetchall()
        tutti_i_prodotti = [_norm_prod_row(r) for r in tutti_rows]

    return render_template(
        '02_prodotti/01_prodotti.html',
        prodotti_per_categoria=prodotti_per_categoria,
        categorie=categorie,
        prodotti_senza_categoria=prodotti_senza_categoria,
        tutti_i_prodotti=tutti_i_prodotti
    )


@app.route('/api/prodotti/quick_edit/<int:id>', methods=['POST'])
@login_required
def api_prodotto_quick_edit(id):
    nome = request.form.get('nome', '').strip()
    categoria_id = request.form.get('categoria_id')
    
    if categoria_id == "" or categoria_id == "None" or categoria_id == "null":
        categoria_id = None
    else:
        try:
            categoria_id = int(categoria_id)
        except ValueError:
            categoria_id = None
            
    if not nome:
        return jsonify({'success': False, 'message': 'Il nome del prodotto è obbligatorio.'}), 400
        
    with get_db() as db:
        cur = db.cursor()
        cur.execute('UPDATE prodotti SET nome = %s, categoria_id = %s WHERE id = %s', (nome, categoria_id, id))
        db.commit()
        
    return jsonify({'success': True, 'message': 'Prodotto aggiornato con successo.'})


@app.route('/prodotti/aggiungi', methods=['GET', 'POST'])
@login_required
def aggiungi_prodotto():
    with get_db() as db:
        cur = db.cursor()
        _sync_canonical_cats_app(db)
        cur.execute('SELECT id, nome FROM categorie ORDER BY nome')
        categorie = cur.fetchall()
        canonical_ids = {int(c['id']) for c in categorie}

    if request.method == 'POST':
        nome = request.form.get('nome', '').strip()
        codice = request.form.get('codice', '').strip()
        categoria_id = request.form.get('categoria_id')
        nuova_categoria = request.form.get('nuova_categoria', '').strip()

        if not nome:
            flash('Il nome del prodotto è obbligatorio.', 'danger')
            return render_template('02_prodotti/02_aggiungi_prodotto.html', categorie=categorie)

        if not codice:
            return render_template('02_prodotti/02_aggiungi_prodotto.html', categorie=categorie, errore_codice='Il codice prodotto è obbligatorio.')

        with get_db() as db:
            cur = db.cursor()
            # Controlla se il codice esiste già per un prodotto attivo
            cur.execute('SELECT id FROM prodotti WHERE codice=%s AND COALESCE(eliminato, FALSE)=FALSE', (codice,))
            if cur.fetchone():
                return render_template('02_prodotti/02_aggiungi_prodotto.html', categorie=categorie, errore_codice='Questo codice prodotto è già utilizzato da un altro prodotto attivo.')

            if nuova_categoria:
                sel_cid, _ = _resolve_canonical_cat_id_app(db, nuova_categoria, nome)
            elif categoria_id and str(categoria_id).isdigit() and int(categoria_id) in canonical_ids:
                sel_cid = int(categoria_id)
            else:
                sel_cid, _ = _resolve_canonical_cat_id_app(db, "", nome)

            cur.execute('INSERT INTO prodotti (codice, nome, categoria_id) VALUES (%s, %s, %s)', (codice, nome, sel_cid))
            db.commit()

        flash(f'Prodotto "{nome}" aggiunto con successo.', 'success')
        return redirect(url_for('prodotti'))

    return render_template('02_prodotti/02_aggiungi_prodotto.html', categorie=categorie)


@app.route('/prodotti/modifica/<int:id>', methods=['GET', 'POST'])
@login_required
def modifica_prodotto(id):
    with get_db() as db:
        cur = db.cursor()
        _sync_canonical_cats_app(db)
        cur.execute('SELECT * FROM prodotti WHERE id=%s', (id,))
        prodotto = cur.fetchone()
        if not prodotto:
            abort(404)
        cur.execute('SELECT id, nome FROM categorie ORDER BY nome')
        categorie = cur.fetchall()
        canonical_ids = {int(c['id']) for c in categorie}

    if request.method == 'POST':
        nome = request.form.get('nome', '').strip()
        codice = request.form.get('codice', '').strip()
        categoria_id = request.form.get('categoria_id')
        nuova_categoria = request.form.get('nuova_categoria', '').strip()
        error = None

        if not nome:
            error = 'Il nome del prodotto è obbligatorio.'
            return render_template('02_prodotti/03_modifica_prodotto.html', prodotto=prodotto, categorie=categorie, error=error)

        if not codice:
            return render_template('02_prodotti/03_modifica_prodotto.html', prodotto=prodotto, categorie=categorie, errore_codice='Il codice prodotto è obbligatorio.')

        with get_db() as db:
            cur = db.cursor()
            # Controlla se il codice esiste già per un altro prodotto attivo
            cur.execute('SELECT id FROM prodotti WHERE codice=%s AND id!=%s AND COALESCE(eliminato, FALSE)=FALSE', (codice, id))
            if cur.fetchone():
                return render_template('02_prodotti/03_modifica_prodotto.html', prodotto=prodotto, categorie=categorie, errore_codice='Questo codice prodotto è già utilizzato da un altro prodotto attivo.')

            if nuova_categoria:
                sel_cid, _ = _resolve_canonical_cat_id_app(db, nuova_categoria, nome)
            elif categoria_id and str(categoria_id).isdigit() and int(categoria_id) in canonical_ids:
                sel_cid = int(categoria_id)
            else:
                sel_cid, _ = _resolve_canonical_cat_id_app(db, "", nome)

            cur.execute('UPDATE prodotti SET codice=%s, nome=%s, categoria_id=%s WHERE id=%s', (codice, nome, sel_cid, id))
            db.commit()

        flash(f'Prodotto "{nome}" modificato con successo.', 'success')
        return redirect(url_for('prodotti'))

    return render_template('02_prodotti/03_modifica_prodotto.html', prodotto=prodotto, categorie=categorie, error=None)


@app.route('/prodotti/elimina/<int:id>', methods=['POST'])
@login_required
def elimina_prodotto(id):
    with get_db() as db:
        cur = db.cursor()
        cur.execute('SELECT nome FROM prodotti WHERE id=%s', (id,))
        prodotto = cur.fetchone()
        if not prodotto:
            flash('Prodotto non trovato.', 'danger')
            return redirect(url_for('prodotti'))

        # Soft delete: Rimuove associazioni attive e segna come eliminato
        cur.execute('DELETE FROM clienti_prodotti WHERE prodotto_id = %s', (id,))
        cur.execute('DELETE FROM prodotti_rimossi WHERE prodotto_id = %s', (id,))
        cur.execute('UPDATE prodotti SET eliminato = TRUE WHERE id = %s', (id,))
        db.commit()
        flash(f'Prodotto "{prodotto["nome"]}" eliminato con successo.', 'success')
        return redirect(url_for('prodotti'))


@app.route('/prodotti/elimina-selezionati', methods=['POST'])
@login_required
def elimina_prodotti_selezionati():
    ids = request.form.getlist('prodotto_ids')
    if not ids:
        flash('Nessun prodotto selezionato.', 'warning')
        return redirect(url_for('prodotti'))

    # Convert to integers
    ids = [int(x) for x in ids if x.isdigit()]
    if not ids:
        flash('Nessun prodotto valido selezionato.', 'warning')
        return redirect(url_for('prodotti'))

    with get_db() as db:
        cur = db.cursor()
        placeholders = ', '.join(['%s'] * len(ids))
        
        # 1. Rimuove associazioni attive
        cur.execute(f'DELETE FROM clienti_prodotti WHERE prodotto_id IN ({placeholders})', tuple(ids))
        # 2. Rimuove record prodotti_rimossi
        cur.execute(f'DELETE FROM prodotti_rimossi WHERE prodotto_id IN ({placeholders})', tuple(ids))
        # 3. Soft-delete prodotti
        cur.execute(f'UPDATE prodotti SET eliminato = TRUE WHERE id IN ({placeholders})', tuple(ids))
        
        db.commit()

    flash(f'{len(ids)} prodotti eliminati con successo.', 'success')
    return redirect(url_for('prodotti'))


@app.route('/prodotti/elimina-tutti', methods=['POST'])
@login_required
def elimina_tutti_prodotti():
    with get_db() as db:
        cur = db.cursor()
        # 1. Rimuove tutte le associazioni attive
        cur.execute('DELETE FROM clienti_prodotti')
        # 2. Rimuove tutti i log di rimozione
        cur.execute('DELETE FROM prodotti_rimossi')
        # 3. Soft-delete tutti i prodotti
        cur.execute('UPDATE prodotti SET eliminato = TRUE')
        db.commit()

    flash('Tutti i prodotti del catalogo sono stati eliminati con successo.', 'success')
    return redirect(url_for('prodotti'))


@app.route('/prodotti/clienti/<int:id>')
def clienti_prodotto(id):
    with get_db() as db:
        cur = db.cursor()
        cur.execute('SELECT * FROM prodotti WHERE id=%s', (id,))
        prodotto = cur.fetchone()
        if not prodotto:
            return "Prodotto non trovato", 404

        cur.execute('''
            SELECT c.*
            FROM clienti c
            JOIN clienti_prodotti cp ON c.id=cp.cliente_id
            WHERE cp.prodotto_id=%s AND cp.lavorato
        ''', (id,))
        clienti = cur.fetchall()

    return render_template('/02_prodotti/04_prodotto_clienti.html', prodotto=prodotto, clienti=clienti)


@app.route('/categorie')
@login_required
def gestisci_categorie():
    with get_db() as db:
        cur = db.cursor()
        _sync_canonical_cats_app(db)
        cur.execute('''
            SELECT c.id, c.nome, c.immagine,
                   COUNT(p.id) AS num_prodotti
            FROM categorie c
            LEFT JOIN prodotti p ON (p.categoria_id = c.id OR p.id_categoria = c.id) AND COALESCE(p.eliminato, FALSE) = FALSE
            GROUP BY c.id, c.nome, c.immagine
            ORDER BY c.nome
        ''')
        categorie = cur.fetchall()
    return render_template('/02_prodotti/05_gestisci_categorie.html', categorie=categorie)


@app.route('/categorie/aggiungi', methods=['POST'])
@login_required
def aggiungi_categoria():
    with get_db() as db:
        _sync_canonical_cats_app(db)
    flash("ℹ️ Le categorie merceologiche ufficiali sono bloccate alle sole 6 previste: ALIMENTARI, CARNE FRESCA, CARNE GELO, ITTICO FRESCO, ITTICO GELO, NO FOOD.", "info")
    return redirect(url_for('gestisci_categorie'))


@app.route('/categorie/modifica', methods=['POST'])
@login_required
def modifica_categoria():
    categoria_id = request.form.get('categoria_id')
    vecchio_nome = (request.form.get('vecchio_nome') or '').strip()
    nuovo_nome = (request.form.get('nome_categoria') or '').strip().upper()
    immagine = request.form.get('link_immagine', '').strip() or None

    with get_db() as db:
        cur = db.cursor()
        try:
            _sync_canonical_cats_app(db)
            row = None
            if categoria_id and str(categoria_id).isdigit():
                cur.execute('SELECT id, nome FROM categorie WHERE id=%s', (int(categoria_id),))
                row = cur.fetchone()
            elif vecchio_nome:
                cur.execute('SELECT id, nome FROM categorie WHERE UPPER(TRIM(nome))=%s', (vecchio_nome.upper(),))
                row = cur.fetchone()

            if not row:
                flash("⚠️ Categoria ufficiale non trovata.", "warning")
                return redirect(url_for('gestisci_categorie'))

            from volantini_3_ai import CANONICAL_CATEGORIES
            cur.execute('UPDATE categorie SET immagine=%s WHERE id=%s', (immagine, row['id']))
            db.commit()
            if nuovo_nome and nuovo_nome != row['nome'] and nuovo_nome not in CANONICAL_CATEGORIES:
                flash(f"🖼️ Immagine di '{row['nome']}' aggiornata. Il nome è rimasto bloccato tra le 6 categorie ufficiali.", "info")
            else:
                flash(f"🖼️ Copertina della categoria '{row['nome']}' aggiornata.", "success")
        except Exception as e:
            db.rollback()
            flash(f"⚠️ Errore durante la modifica della categoria: {e}", "danger")

    return redirect(url_for('gestisci_categorie'))


@app.route('/categorie/elimina', methods=['POST'])
@app.route('/categorie/elimina/<path:nome_categoria>', methods=['POST'])
@app.route('/categorie/elimina_id/<int:categoria_id>', methods=['POST'])
@login_required
def elimina_categoria(nome_categoria=None, categoria_id=None):
    with get_db() as db:
        _sync_canonical_cats_app(db)
    flash("🔒 Le 6 categorie ufficiali (ALIMENTARI, CARNE FRESCA, CARNE GELO, ITTICO FRESCO, ITTICO GELO, NO FOOD) sono obbligatorie e non possono essere eliminate.", "warning")
    return redirect(url_for('gestisci_categorie'))

# ============================
# ROUTE STATISTICHE E ANALYTICS
# ============================
@app.route('/statistiche')
@login_required
def pagina_statistiche():
    import datetime

    anno_param = request.args.get('anno', '2026').strip()
    zona_param = request.args.get('zona', 'tutte').strip()

    with get_db() as db:
        cur = db.cursor()

        # 1. ANNI DISPONIBILI
        cur.execute("SELECT DISTINCT anno FROM fatturato WHERE anno IS NOT NULL ORDER BY anno DESC")
        anni_rows = cur.fetchall()
        anni_disponibili = [r['anno'] if isinstance(r, dict) else r[0] for r in anni_rows]
        if not anni_disponibili:
            anni_disponibili = [2026, 2025]

        # 2. TOTALI FATTURATO E CONFRONTO ANNUALE
        cur.execute("SELECT COALESCE(SUM(totale), 0) AS totale FROM fatturato")
        fatturato_globale = float(cur.fetchone()['totale'] or 0)

        cur.execute("SELECT COALESCE(SUM(totale), 0) AS totale FROM fatturato WHERE anno = 2026")
        fatturato_2026 = float(cur.fetchone()['totale'] or 0)

        cur.execute("SELECT COALESCE(SUM(totale), 0) AS totale FROM fatturato WHERE anno = 2025")
        fatturato_2025 = float(cur.fetchone()['totale'] or 0)

        if anno_param == '2025':
            fatturato_periodo = fatturato_2025
            anno_label = "Anno 2025"
            confronto_perc = 0.0
        elif anno_param == 'tutti':
            fatturato_periodo = fatturato_globale
            anno_label = "Storico Completo"
            confronto_perc = 0.0
        else:
            anno_param = '2026'
            fatturato_periodo = fatturato_2026
            anno_label = "Anno 2026"
            diff = fatturato_2026 - fatturato_2025
            confronto_perc = round((diff / fatturato_2025 * 100), 1) if fatturato_2025 > 0 else 100.0

        # 3. TREND MENSILE FATTURATO PER GRAFICO CHART.JS
        cur.execute("""
            SELECT mese, COALESCE(SUM(totale), 0) AS tot
            FROM fatturato
            WHERE anno = %s
            GROUP BY mese
            ORDER BY mese
        """, (2026 if anno_param != '2025' else 2025,))
        mesi_curr_dict = {r['mese']: float(r['tot']) for r in cur.fetchall()}

        cur.execute("""
            SELECT mese, COALESCE(SUM(totale), 0) AS tot
            FROM fatturato
            WHERE anno = 2025
            GROUP BY mese
            ORDER BY mese
        """)
        mesi_prev_dict = {r['mese']: float(r['tot']) for r in cur.fetchall()}

        mesi_nomi = ['Gen', 'Feb', 'Mar', 'Apr', 'Mag', 'Giu', 'Lug', 'Ago', 'Set', 'Ott', 'Nov', 'Dic']
        trend_mensile_valori = [mesi_curr_dict.get(m, 0.0) for m in range(1, 13)]
        trend_mensile_prev_valori = [mesi_prev_dict.get(m, 0.0) for m in range(1, 13)]

        # 4. SEGMENTAZIONE REALE PORTAFOGLIO CLIENTI (ATTIVITÀ EFFETTIVA)
        cur.execute("""
            SELECT 
                COUNT(DISTINCT c.id) as tot,
                COUNT(DISTINCT CASE WHEN f.anno = 2026 AND f.mese >= 6 THEN c.id END) as attivi_recenti,
                COUNT(DISTINCT CASE WHEN f.anno = 2026 AND f.mese < 6 AND c.id NOT IN (
                    SELECT DISTINCT cliente_id FROM fatturato WHERE anno = 2026 AND mese >= 6
                ) THEN c.id END) as in_calo,
                COUNT(DISTINCT CASE WHEN f.anno = 2025 AND c.id NOT IN (
                    SELECT DISTINCT cliente_id FROM fatturato WHERE anno = 2026
                ) THEN c.id END) as dormienti_storici,
                COUNT(DISTINCT CASE WHEN f.cliente_id IS NULL THEN c.id END) as prospect_zero
            FROM clienti c
            LEFT JOIN fatturato f ON c.id = f.cliente_id
        """)
        seg_row = cur.fetchone()
        clienti_totali = seg_row['tot'] or 0
        clienti_attivi = seg_row['attivi_recenti'] or 0
        clienti_in_calo = seg_row['in_calo'] or 0
        clienti_dormienti = seg_row['dormienti_storici'] or 0
        clienti_prospect = seg_row['prospect_zero'] or 0

        ratio_attivi = round((clienti_attivi / clienti_totali * 100), 1) if clienti_totali > 0 else 0.0
        media_per_attivo = round(fatturato_periodo / clienti_attivi, 2) if clienti_attivi > 0 else 0.0

        # 5. ANALISI TERRITORIALE (PER ZONE)
        cur.execute("""
            SELECT 
                COALESCE(c.zona, 'ALTRO') as zona,
                COUNT(DISTINCT c.id) as num_clienti,
                COUNT(DISTINCT CASE WHEN f.anno = 2026 AND f.mese >= 6 THEN c.id END) as attivi_zona,
                COALESCE(SUM(CASE WHEN (f.anno = 2026 OR %s = 'tutti') THEN f.totale ELSE 0 END), 0) as fatturato_zona
            FROM clienti c
            LEFT JOIN fatturato f ON c.id = f.cliente_id
            GROUP BY c.zona
            ORDER BY fatturato_zona DESC
        """, (anno_param,))
        zone_rows = cur.fetchall()
        zone_list = []
        zone_labels = []
        zone_valori = []
        zone_colori = [
            "#4f46e5", "#0ea5e9", "#10b981", "#f59e0b", 
            "#8b5cf6", "#ec4899", "#14b8a6", "#f97316", "#64748b"
        ]

        for idx, z in enumerate(zone_rows):
            f_zona = float(z['fatturato_zona'] or 0)
            n_cli = int(z['num_clienti'] or 0)
            n_att = int(z['attivi_zona'] or 0)
            q_perc = round((f_zona / fatturato_periodo * 100), 1) if fatturato_periodo > 0 else 0.0
            med_cli = round(f_zona / n_cli, 2) if n_cli > 0 else 0.0
            
            zone_item = {
                "zona": z['zona'],
                "num_clienti": n_cli,
                "attivi_zona": n_att,
                "fatturato": f_zona,
                "quota_perc": q_perc,
                "media_per_cliente": med_cli,
                "colore": zone_colori[idx % len(zone_colori)]
            }
            zone_list.append(zone_item)
            if f_zona > 0:
                zone_labels.append(z['zona'])
                zone_valori.append(f_zona)

        # 6. CLIENTI A RISCHIO / DORMIENTI DA RECUPERARE (FATTURATO A RISCHIO)
        cur.execute("""
            SELECT 
                c.id, c.nome, c.zona, c.telefono,
                COALESCE(SUM(f.totale), 0) as fatt_totale,
                COALESCE(SUM(CASE WHEN f.anno = 2026 THEN f.totale ELSE 0 END), 0) as fatt_2026,
                MAX(f.anno * 100 + f.mese) as ultimo_periodo,
                MAX(f.anno) as ultimo_anno,
                MAX(f.mese) as ultimo_mese
            FROM clienti c
            JOIN fatturato f ON c.id = f.cliente_id
            GROUP BY c.id, c.nome, c.zona, c.telefono
            HAVING SUM(CASE WHEN f.mese >= 6 AND f.anno = 2026 THEN f.totale ELSE 0 END) = 0
               AND SUM(f.totale) >= 1000
            ORDER BY fatt_totale DESC
        """)
        clienti_recupero_raw = cur.fetchall()
        clienti_recupero = []
        totale_fatturato_a_rischio = 0.0

        for r in clienti_recupero_raw:
            f_tot = float(r['fatt_totale'] or 0)
            totale_fatturato_a_rischio += f_tot
            u_mese = r['ultimo_mese'] or 1
            u_anno = r['ultimo_anno'] or 2026
            nome_mese = mesi_nomi[u_mese - 1] if 1 <= u_mese <= 12 else str(u_mese)
            clienti_recupero.append({
                "id": r['id'],
                "nome": r['nome'],
                "zona": r['zona'] or 'N/D',
                "telefono": r['telefono'] or '',
                "fatturato_totale": f_tot,
                "ultimo_periodo_str": f"{nome_mese} {u_anno}",
                "valore_a_rischio": f_tot
            })

        # 7. TOP 10 CLIENTI DEL PORTAFOGLIO
        cur.execute("""
            SELECT 
                c.id, c.nome, c.zona, c.telefono, c.giorno_visita_standard,
                COALESCE(SUM(CASE WHEN f.anno = 2026 THEN f.totale ELSE 0 END), 0) as fatturato_2026,
                COALESCE(c.fatturato_totale, 0) as fatturato_storico,
                MAX(f.anno * 100 + f.mese) as ultimo_periodo,
                MAX(f.mese) as ultimo_mese,
                MAX(f.anno) as ultimo_anno
            FROM clienti c
            LEFT JOIN fatturato f ON c.id = f.cliente_id
            GROUP BY c.id, c.nome, c.zona, c.telefono, c.giorno_visita_standard, c.fatturato_totale
            ORDER BY fatturato_2026 DESC
            LIMIT 10
        """)
        top_clienti_raw = cur.fetchall()
        top_clienti = []
        tot_top10 = 0.0

        giorni_settimana = {0: "Lunedì", 1: "Martedì", 2: "Mercoledì", 3: "Giovedì", 4: "Venerdì", 5: "Sabato", 6: "Domenica"}

        for idx, r in enumerate(top_clienti_raw):
            f_26 = float(r['fatturato_2026'] or 0)
            tot_top10 += f_26
            q_p = round((f_26 / fatturato_2026 * 100), 1) if fatturato_2026 > 0 else 0.0
            g_visita = giorni_settimana.get(r['giorno_visita_standard'], '–')
            u_mese = r['ultimo_mese']
            u_anno = r['ultimo_anno']
            u_str = f"{mesi_nomi[u_mese - 1]} {u_anno}" if u_mese and 1 <= u_mese <= 12 else '–'
            
            top_clienti.append({
                "rank": idx + 1,
                "id": r['id'],
                "nome": r['nome'],
                "zona": r['zona'] or 'N/D',
                "telefono": r['telefono'] or '',
                "fatturato_2026": f_26,
                "quota_perc": q_p,
                "giorno_visita": g_visita,
                "ultimo_ordine_str": u_str
            })

        pareto_top10_perc = round((tot_top10 / fatturato_2026 * 100), 1) if fatturato_2026 > 0 else 0.0

        # 8. TRATTATIVE COMPARATORE LISTINO
        cur.execute("""
            SELECT 
                id, cliente_nome, cliente_id,
                COALESCE(totale_volume_kg, 0) as volume_kg,
                COALESCE(risparmio_anno, 0) as risparmio_anno,
                COALESCE(percentuale_risparmio, 0) as perc_risparmio,
                creato_il
            FROM comparazioni_listini
            ORDER BY creato_il DESC
            LIMIT 8
        """)
        comparazioni_rows = cur.fetchall()
        comparazioni_list = []
        tot_volume_comparatore = 0.0
        tot_risparmio_comparatore = 0.0

        for comp in comparazioni_rows:
            v_kg = float(comp['volume_kg'] or 0)
            r_anno = float(comp['risparmio_anno'] or 0)
            tot_volume_comparatore += v_kg
            tot_risparmio_comparatore += r_anno
            d_str = comp['creato_il'].strftime('%d/%m/%Y') if comp['creato_il'] else ''
            
            comparazioni_list.append({
                "id": comp['id'],
                "cliente_nome": comp['cliente_nome'] or 'Cliente',
                "cliente_id": comp['cliente_id'],
                "volume_kg": v_kg,
                "risparmio_anno": r_anno,
                "perc_risparmio": round(float(comp['perc_risparmio'] or 0), 1),
                "data_str": d_str
            })

        avg_risparmio_perc = round(sum(c['perc_risparmio'] for c in comparazioni_list) / len(comparazioni_list), 1) if comparazioni_list else 0.0

        # 9. ANALISI CATALOGO PRODOTTI E CATEGORIE
        cur.execute("SELECT COUNT(*) AS totale FROM prodotti")
        prodotti_catalogo = cur.fetchone()['totale'] or 0

        cur.execute("""
            SELECT COALESCE(c.nome, 'ALTRO') as categoria, COUNT(p.id) as tot
            FROM prodotti p
            LEFT JOIN categorie c ON p.categoria_id = c.id
            GROUP BY c.nome
            ORDER BY tot DESC
            LIMIT 6
        """)
        cat_rows = cur.fetchall()
        cat_labels = [r['categoria'] for r in cat_rows]
        cat_counts = [int(r['tot']) for r in cat_rows]

        # 10. VISITE COMMERCIALI
        cur.execute("SELECT COUNT(*) as tot, SUM(CASE WHEN completata = TRUE THEN 1 ELSE 0 END) as svolte FROM visite")
        v_row = cur.fetchone()
        visite_totali = v_row['tot'] or 0
        visite_svolte = v_row['svolte'] or 0

        # 11. RACCOMANDAZIONI COMMERCIALI STRATEGICHE
        raccomandazioni = []
        
        if clienti_recupero:
            top_rec = clienti_recupero[0]
            sec_rec = clienti_recupero[1] if len(clienti_recupero) > 1 else None
            nomi_rec = f"{top_rec['nome']}" + (f" e {sec_rec['nome']}" if sec_rec else "")
            raccomandazioni.append({
                "categoria": "danger",
                "titolo": f"Recupero Clienti Dormienti: €{totale_fatturato_a_rischio:,.0f} a Rischio",
                "descrizione": f"Ci sono {len(clienti_recupero)} clienti con oltre €1.000 di fatturato storico fermi negli ultimi mesi (tra cui {nomi_rec}). Pianifica visite o invia un'offerta dedicata per sbloccarli.",
                "link": "#sezione-recupero",
                "link_testo": "Vedi Clienti a Rischio"
            })

        if zone_list and zone_list[0]['fatturato'] > 0:
            top_yield_zone = max(zone_list, key=lambda z: z['media_per_cliente'] if z['num_clienti'] >= 2 else 0)
            raccomandazioni.append({
                "categoria": "success",
                "titolo": f"Espansione Territoriale: Zona {top_yield_zone['zona']}",
                "descrizione": f"La zona {top_yield_zone['zona']} vanta una resa record di €{top_yield_zone['media_per_cliente']:,.2f} per cliente (totale €{top_yield_zone['fatturato']:,.2f} su soli {top_yield_zone['num_clienti']} clienti). Target ideale per acquisire nuovi locali con lo stesso profilo.",
                "link": url_for('clienti'),
                "link_testo": "Apri Clienti per Zona"
            })

        if comparazioni_list:
            raccomandazioni.append({
                "categoria": "warning",
                "titolo": f"Follow-Up Trattative Comparatore ({len(comparazioni_list)} Proposte)",
                "descrizione": f"Hai {len(comparazioni_list)} preventivi salvati con un volume stimato di {tot_volume_comparatore:,.0f} KG/mese e un risparmio medio dell'offerta del {avg_risparmio_perc}%. Ricontatta i clienti con la proposta PDF per finalizzare gli ordini.",
                "link": url_for('comparatore_listino'),
                "link_testo": "Vai al Comparatore"
            })

    return render_template(
        '03_statistiche.html',
        anno_param=anno_param,
        anno_label=anno_label,
        anni_disponibili=anni_disponibili,
        fatturato_globale=fatturato_globale,
        fatturato_periodo=fatturato_periodo,
        fatturato_2026=fatturato_2026,
        fatturato_2025=fatturato_2025,
        confronto_perc=confronto_perc,
        mesi_nomi=mesi_nomi,
        trend_mensile_valori=trend_mensile_valori,
        trend_mensile_prev_valori=trend_mensile_prev_valori,
        clienti_totali=clienti_totali,
        clienti_attivi=clienti_attivi,
        clienti_in_calo=clienti_in_calo,
        clienti_dormienti=clienti_dormienti,
        clienti_prospect=clienti_prospect,
        ratio_attivi=ratio_attivi,
        media_per_attivo=media_per_attivo,
        zone_list=zone_list,
        zone_labels=zone_labels,
        zone_valori=zone_valori,
        clienti_recupero=clienti_recupero,
        totale_fatturato_a_rischio=totale_fatturato_a_rischio,
        top_clienti=top_clienti,
        pareto_top10_perc=pareto_top10_perc,
        comparazioni_list=comparazioni_list,
        tot_volume_comparatore=tot_volume_comparatore,
        tot_risparmio_comparatore=tot_risparmio_comparatore,
        avg_risparmio_perc=avg_risparmio_perc,
        prodotti_catalogo=prodotti_catalogo,
        cat_labels=cat_labels,
        cat_counts=cat_counts,
        visite_totali=visite_totali,
        visite_svolte=visite_svolte,
        raccomandazioni=raccomandazioni
    )

# ============================
# ROUTE FATTURATO
# ============================

@app.route('/fatturato')
@login_required
def fatturato():
    zona_filtro = request.args.get('zona', 'tutte')

    with get_db() as db:
        cur = db.cursor()
        # Recupera tutte le zone clienti distinte
        cur.execute('SELECT DISTINCT zona FROM clienti ORDER BY zona')
        zone = cur.fetchall()

        # Recupero clienti (con eventuale filtro zona)
        params = []
        zona_cond = ''
        if zona_filtro != 'tutte':
            zona_cond = 'WHERE zona = %s'
            params.append(zona_filtro)

        cur.execute(f'''
            SELECT id, nome, zona
            FROM clienti
            {zona_cond}
            ORDER BY nome
        ''', params)
        clienti = cur.fetchall()

        clienti_list = []
        if clienti:
            # Fatturato totale storico per tutti i clienti in un'unica query
            clienti_ids = [c['id'] for c in clienti]
            placeholders = ','.join(['%s'] * len(clienti_ids))
            cur.execute(f'''
                SELECT cliente_id, SUM(totale) AS totale
                FROM fatturato
                WHERE cliente_id IN ({placeholders})
                GROUP BY cliente_id
            ''', clienti_ids)
            totali_rows = cur.fetchall()
            totali_dict = {row['cliente_id']: float(row['totale'] or 0) for row in totali_rows}

            for cliente in clienti:
                clienti_list.append({
                    'id': cliente['id'],
                    'nome': cliente['nome'],
                    'zona': cliente['zona'],
                    'fatturato_totale': totali_dict.get(cliente['id'], 0.0)
                })

        # Grafico ultimi 3 mesi
        oggi = datetime.now()
        mesi_ultimi = [( (oggi.replace(day=1) - relativedelta(months=i)).year,
                         (oggi.replace(day=1) - relativedelta(months=i)).month ) for i in range(2, -1, -1)]

        fatturato_mensile = {}
        for anno, mese in mesi_ultimi:
            params = [anno, mese]
            query = '''
                SELECT SUM(f.totale) AS totale_mese
                FROM fatturato f
                JOIN clienti c ON f.cliente_id = c.id
                WHERE f.anno = %s AND f.mese = %s
            '''
            if zona_filtro != 'tutte':
                query += ' AND c.zona = %s'
                params.append(zona_filtro)
            cur.execute(query, params)
            totale_row = cur.fetchone()
            key = f"{anno}-{str(mese).zfill(2)}"
            fatturato_mensile[key] = float(totale_row['totale_mese'] or 0)

    return render_template(
        '03_fatturato/01_fatturato.html',
        clienti=clienti_list,
        zone=zone,
        zona_filtro=zona_filtro,
        fatturato_mensile=fatturato_mensile
    )


@app.route('/fatturato_totale')
@login_required
def fatturato_totale():
    with get_db() as db:
        cur = db.cursor()
        cur.execute('SELECT id, nome, zona FROM clienti ORDER BY nome')
        clienti = cur.fetchall()
        clienti_list = []

        if clienti:
            clienti_ids = [c['id'] for c in clienti]
            if clienti_ids:
                placeholders = ','.join(['%s'] * len(clienti_ids))
                cur.execute(f'''
                    SELECT cliente_id, SUM(totale) AS totale
                    FROM fatturato
                    WHERE cliente_id IN ({placeholders})
                    GROUP BY cliente_id
                ''', clienti_ids)
                totali_rows = cur.fetchall()
                totali_dict = {row['cliente_id']: float(row['totale'] or 0) for row in totali_rows}

            for cliente in clienti:
                clienti_list.append({
                    'id': cliente['id'],
                    'nome': cliente['nome'],
                    'zona': cliente['zona'],
                    'fatturato_totale': totali_dict.get(cliente['id'], 0.0)
                })

    return render_template('01_clienti/05_fatturato_totale.html', clienti=clienti_list)


@app.route('/clienti/aggiorna_fatturati', methods=['POST'])
@login_required
def aggiorna_fatturati():
    data = request.get_json()
    if not data or 'fatturati' not in data or 'cliente_id' not in data:
        return jsonify(success=False, message="Dati mancanti"), 400

    cliente_id = data['cliente_id']
    fatturati = data['fatturati']

    with get_db() as db:
        cur = db.cursor()
        try:
            for f in fatturati:
                fid = f.get('id')
                importo = float(f.get('importo', 0))
                cur.execute('UPDATE fatturato SET totale=%s WHERE id=%s', (importo, fid))
            aggiorna_fatturato_totale(cliente_id, cur)
            db.commit()
            return jsonify(success=True)
        except Exception as e:
            return jsonify(success=False, message=str(e)), 500


# ============================
# API: Recupera fatturato mensile per tutti i clienti
# ============================
@app.route('/api/clienti/fatturati_mese', methods=['GET'])
@login_required
def api_clienti_fatturati_mese():
    try:
        mese = int(request.args.get('mese', datetime.now().month))
        anno = int(request.args.get('anno', datetime.now().year))
    except (ValueError, TypeError):
        mese = datetime.now().month
        anno = datetime.now().year
    include_inactive = str(request.args.get('include_inactive', '0')).strip() == '1'

    # Calcola mese precedente
    if mese == 1:
        prev_mese = 12
        prev_anno = anno - 1
    else:
        prev_mese = mese - 1
        prev_anno = anno

    with get_db() as db:
        cur = db.cursor()
        try:
            status_map = _get_client_dynamic_statuses(cur)
            cur.execute('''
                SELECT id, nome, zona, COALESCE(fatturato_totale, 0) as fatturato_totale, COALESCE(stato, 'automatico') as stato
                FROM clienti
                ORDER BY nome ASC
            ''')
            all_clienti_raw = cur.fetchall()
            excluded_inactive_count = 0
            clienti_raw = []
            for c in all_clienti_raw:
                dyn_stato = status_map.get(c['id'], 'inattivo')
                if dyn_stato == 'inattivo':
                    excluded_inactive_count += 1
                    if not include_inactive:
                        continue
                c_copy = dict(c)
                c_copy['stato'] = dyn_stato
                clienti_raw.append(c_copy)

            c_ids = [c['id'] for c in clienti_raw]
            fatt_corrente = {}
            fatt_precedente = {}

            if c_ids:
                placeholders = ','.join(['%s'] * len(c_ids))

                # Mese corrente
                cur.execute(f'''
                    SELECT cliente_id, COALESCE(totale, 0) as totale
                    FROM fatturato
                    WHERE mese = %s AND anno = %s AND cliente_id IN ({placeholders})
                ''', (mese, anno, *c_ids))
                for row in cur.fetchall():
                    fatt_corrente[row['cliente_id']] = float(row['totale'] or 0.0)

                # Mese precedente
                cur.execute(f'''
                    SELECT cliente_id, COALESCE(totale, 0) as totale
                    FROM fatturato
                    WHERE mese = %s AND anno = %s AND cliente_id IN ({placeholders})
                ''', (prev_mese, prev_anno, *c_ids))
                for row in cur.fetchall():
                    fatt_precedente[row['cliente_id']] = float(row['totale'] or 0.0)

            result_list = []
            totale_mese = 0.0
            clienti_con_fatturato = 0

            for c in clienti_raw:
                cid = c['id']
                curr_val = fatt_corrente.get(cid, None)
                prev_val = fatt_precedente.get(cid, 0.0)
                tot_rev = float(c['fatturato_totale'] or 0.0)

                # Assegna tier commerciale
                if tot_rev >= 50000:
                    tier = 'diamond'
                    tier_label = 'Diamond'
                elif tot_rev >= 20000:
                    tier = 'gold'
                    tier_label = 'Gold'
                elif tot_rev >= 5000:
                    tier = 'silver'
                    tier_label = 'Silver'
                else:
                    tier = 'bronze'
                    tier_label = 'Bronze'

                if curr_val is not None and curr_val > 0:
                    totale_mese += curr_val
                    clienti_con_fatturato += 1

                result_list.append({
                    'id': cid,
                    'nome': c['nome'],
                    'zona': c['zona'] or '',
                    'stato': c['stato'],
                    'tier': tier,
                    'tier_label': tier_label,
                    'importo': round(curr_val, 2) if curr_val is not None else None,
                    'prev_importo': round(prev_val, 2)
                })

            return jsonify({
                'success': True,
                'mese': mese,
                'anno': anno,
                'prev_mese': prev_mese,
                'prev_anno': prev_anno,
                'totale_mese': round(totale_mese, 2),
                'clienti_con_fatturato': clienti_con_fatturato,
                'totale_clienti': len(result_list),
                'excluded_inactive_count': excluded_inactive_count,
                'include_inactive': include_inactive,
                'clienti': result_list
            })
        except Exception as e:
            try:
                db.rollback()
            except Exception:
                pass
            return jsonify({'success': False, 'message': str(e)}), 500


# ============================
# API / Form: Salva fatturato mensile massivo per tutti i clienti
# ============================
@app.route('/api/clienti/salva_fatturati_mese', methods=['POST'])
@app.route('/clienti/salva_fatturati_mese', methods=['POST'])
@login_required
def salva_clienti_fatturati_mese():
    is_json = request.is_json
    if is_json:
        data = request.get_json(silent=True) or {}
        try:
            mese = int(data.get('mese'))
            anno = int(data.get('anno'))
        except (ValueError, TypeError):
            return jsonify({'success': False, 'message': 'Mese o anno non valido'}), 400
        fatturati_input = data.get('fatturati', {})
    else:
        try:
            mese = int(request.form.get('mese'))
            anno = int(request.form.get('anno'))
        except (ValueError, TypeError):
            flash("Mese o anno non valido", "danger")
            return redirect(url_for('clienti'))
        fatturati_input = {}
        for key, val in request.form.items():
            if key.startswith('fatturato_'):
                cid_str = key.replace('fatturato_', '')
                fatturati_input[cid_str] = val

    # Normalizza gli input in dict: int(cliente_id) -> float(importo)
    items_to_process = {}
    if isinstance(fatturati_input, list):
        for item in fatturati_input:
            try:
                cid = int(item.get('cliente_id'))
                raw_val = str(item.get('totale', '')).replace('€', '').replace(',', '.').strip()
                val = float(raw_val) if raw_val != '' else 0.0
                items_to_process[cid] = val
            except (ValueError, TypeError):
                continue
    elif isinstance(fatturati_input, dict):
        for k, v in fatturati_input.items():
            try:
                cid = int(k)
                raw_val = str(v).replace('€', '').replace(',', '.').strip()
                val = float(raw_val) if raw_val != '' else 0.0
                items_to_process[cid] = val
            except (ValueError, TypeError):
                continue

    with get_db() as db:
        cur = db.cursor()
        try:
            cur.execute('SELECT id, cliente_id, totale FROM fatturato WHERE mese = %s AND anno = %s', (mese, anno))
            exist_map = {row['cliente_id']: row for row in cur.fetchall()}

            updated_clients = set()
            totale_generale_mese = 0.0

            for cid, importo in items_to_process.items():
                if importo > 0:
                    totale_generale_mese += importo

                if cid in exist_map:
                    row = exist_map[cid]
                    existing_tot = float(row['totale'] or 0.0)
                    if abs(existing_tot - importo) > 0.001:
                        cur.execute('UPDATE fatturato SET totale = %s WHERE id = %s', (importo, row['id']))
                        updated_clients.add(cid)
                else:
                    if importo > 0:
                        cur.execute('INSERT INTO fatturato (cliente_id, mese, anno, totale) VALUES (%s, %s, %s, %s)', (cid, mese, anno, importo))
                        updated_clients.add(cid)

            # Ricalcola totale cliente per tutti i clienti aggiornati
            for cid in updated_clients:
                aggiorna_fatturato_totale(cid, cur)

            db.commit()

            mesi_nomi = ["", "Gennaio", "Febbraio", "Marzo", "Aprile", "Maggio", "Giugno", "Luglio", "Agosto", "Settembre", "Ottobre", "Novembre", "Dicembre"]
            nome_mese = mesi_nomi[mese] if 1 <= mese <= 12 else str(mese)
            msg = f"Fatturati di {len(updated_clients)} clienti aggiornati con successo per {nome_mese} {anno} (Totale: € {totale_generale_mese:,.2f})!"
            if is_json:
                return jsonify({
                    'success': True,
                    'message': msg,
                    'updated_count': len(updated_clients),
                    'totale_mese': round(totale_generale_mese, 2)
                })
            else:
                flash(msg, "success")
                return redirect(url_for('clienti'))

        except Exception as e:
            try:
                db.rollback()
            except Exception:
                pass
            err_msg = f"Errore durante il salvataggio dei fatturati mensili: {str(e)}"
            if is_json:
                return jsonify({'success': False, 'message': err_msg}), 500
            else:
                flash(err_msg, "danger")
                return redirect(url_for('clienti'))


# ============================
# LISTA VOLANTINI
# ============================
@app.route('/beta-volantini')
@login_required
def lista_volantini_beta():
    lista = VolantinoBeta.query.order_by(VolantinoBeta.creato_il.desc()).all()
    count_std = sum(1 for v in lista if not v.tipo or v.tipo == 'volantino')
    count_promo = sum(1 for v in lista if v.tipo and v.tipo.startswith('promo_'))
    return render_template(
        '05_beta_volantino/05_beta_volantino_lista.html',
        lista=lista,
        count_std=count_std,
        count_promo=count_promo
    )

# ============================
# NUOVO VOLANTINO
# ============================
@app.route("/volantini/nuovo", methods=["GET", "POST"])
@login_required
def nuovo_volantino():
    if request.method == "POST":
        titolo = request.form.get("titolo", "").strip()
        sfondo_file = request.files.get("sfondo")

        if not titolo or not sfondo_file:
            flash("⚠️ Titolo e immagine sfondo sono obbligatori.", "danger")
            return redirect(url_for("nuovo_volantino"))

        # 🔹 Salva sfondo
        filename = secure_filename(sfondo_file.filename)
        os.makedirs(UPLOAD_FOLDER_VOLANTINI, exist_ok=True)
        sfondo_file.save(os.path.join(UPLOAD_FOLDER_VOLANTINI, filename))

        # 🔹 Inserisci volantino in DB
        with get_db() as db:
            cur = db.execute(
                "INSERT INTO volantini (titolo, sfondo, data_creazione) VALUES (?, ?, datetime('now'))",
                (titolo, filename)
            )
            volantino_id = cur.lastrowid

            # 🔹 Inizializza griglia 3x3 con slot vuoti
            layout_json = {"objects": []}
            for i in range(9):
                col = i % 3
                row = i // 3
                x = 50 + col * 250
                y = 50 + row * 280
                layout_json["objects"].append({
                    "type": "group",
                    "objects": [
                        {"type": "rect", "left":0, "top":0, "width":200, "height":240, "fill":"#ffffff", "stroke":"#cccccc", "strokeWidth":1},
                        {"type": "text", "text":"", "left":100, "top":190, "fontSize":14, "originX":"center", "textAlign":"center"},
                        {"type": "text", "text":"", "left":100, "top":215, "fontSize":18, "fill":"red", "originX":"center", "textAlign":"center"}
                    ],
                    "left": x, "top": y, "width":200, "height":240, "metadata": {}
                })

            # 🔹 Salva layout nel DB
            db.execute(
                "UPDATE volantini SET layout_json=? WHERE id=?",
                (json.dumps(layout_json, ensure_ascii=False), volantino_id)
            )
            db.commit()

        flash("✅ Volantino creato con successo!", "success")
        return redirect(url_for("lista_volantini"))

    return render_template("04_volantino/02_nuovo_volantino.html")


# ============================
# ELIMINA VOLANTINO
# ============================
@app.route("/volantini/elimina/<int:volantino_id>", methods=["POST"])
@login_required
def elimina_volantino(volantino_id):
    with get_db() as db:
        volantino = db.execute(
            "SELECT sfondo FROM volantini WHERE id = ?", (volantino_id,)
        ).fetchone()

        if not volantino:
            flash("❌ Volantino non trovato.", "danger")
            return redirect(url_for("lista_volantini"))

        # 🔹 Elimina sfondo
        if volantino["sfondo"]:
            sfondo_path = os.path.join(UPLOAD_FOLDER_VOLANTINI, volantino["sfondo"])
            if os.path.exists(sfondo_path):
                os.remove(sfondo_path)

        # 🔹 Elimina immagini prodotti collegati
        prodotti = db.execute(
            "SELECT immagine FROM volantino_prodotti WHERE volantino_id = ?", (volantino_id,)
        ).fetchall()
        for prod in prodotti:
            if prod["immagine"]:
                img_path = os.path.join(UPLOAD_FOLDER_VOLANTINI_PRODOTTI, prod["immagine"])
                if os.path.exists(img_path):
                    os.remove(img_path)

        # 🔹 Elimina volantino e prodotti dal DB
        db.execute("DELETE FROM volantini WHERE id = ?", (volantino_id,))
        db.execute("DELETE FROM volantino_prodotti WHERE volantino_id = ?", (volantino_id,))
        db.commit()

        flash("✅ Volantino eliminato con successo!", "success")

    return redirect(url_for("lista_volantini"))


# ============================
# MODIFICA VOLANTINO
# ============================
@app.route("/volantini/modifica/<int:volantino_id>", methods=["GET", "POST"])
@login_required
def modifica_volantino(volantino_id):
    with get_db() as db:
        volantino = db.execute(
            "SELECT * FROM volantini WHERE id = ?", (volantino_id,)
        ).fetchone()

        if not volantino:
            flash("❌ Volantino non trovato", "danger")
            return redirect(url_for("lista_volantini"))

        if request.method == "POST":
            titolo = request.form.get("titolo", "").strip()
            sfondo_file = request.files.get("sfondo")
            sfondo_nome = volantino["sfondo"]

            if sfondo_file and sfondo_file.filename:
                filename = secure_filename(sfondo_file.filename)
                sfondo_nome = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{filename}"
                os.makedirs(UPLOAD_FOLDER_VOLANTINI, exist_ok=True)
                sfondo_file.save(os.path.join(UPLOAD_FOLDER_VOLANTINI, sfondo_nome))

            db.execute(
                "UPDATE volantini SET titolo=?, sfondo=? WHERE id=?",
                (titolo, sfondo_nome, volantino_id)
            )
            db.commit()
            flash("✅ Volantino aggiornato con successo", "success")
            return redirect(url_for("modifica_volantino", volantino_id=volantino_id))

        # 🔹 Prodotti attivi del volantino
        prodotti_raw = db.execute(
            "SELECT * FROM volantino_prodotti WHERE volantino_id=? AND eliminato=0 ORDER BY id ASC",
            (volantino_id,)
        ).fetchall()
        prodotti = [dict(p) for p in prodotti_raw]

        # 🔹 Prodotti consigliati
        prodotti_precedenti_raw = db.execute(
            """
            SELECT id, nome, prezzo AS prezzo_default,
                   COALESCE(immagine, 'no-image.png') AS immagine
            FROM volantino_prodotti
            WHERE eliminato=0 AND immagine IS NOT NULL
            ORDER BY id DESC LIMIT 15
            """
        ).fetchall()
        prodotti_precedenti = [dict(p) for p in prodotti_precedenti_raw]

    return render_template(
        "04_volantino/03_modifica_volantino.html",
        volantino=dict(volantino),
        prodotti=prodotti,
        prodotti_precedenti=prodotti_precedenti
    )


# ============================
# AGGIUNGI PRODOTTO AL VOLANTINO
# ============================
@app.route('/volantini/<int:volantino_id>/aggiungi_prodotto', methods=['GET', 'POST'])
@login_required
def aggiungi_prodotto_volantino(volantino_id):
    with get_db() as db:
        volantino = db.execute("SELECT * FROM volantini WHERE id = ?", (volantino_id,)).fetchone()
        if not volantino:
            flash("❌ Volantino non trovato.", "danger")
            return redirect(url_for("lista_volantini"))

        if request.method == 'POST':
            nome = request.form.get('nome', '').strip()
            prezzo_raw = request.form.get('prezzo', '').strip()
            immagine_file = request.files.get('immagine')

            if not nome or not prezzo_raw:
                flash("⚠️ Inserisci nome e prezzo.", "warning")
                return redirect(request.url)

            try:
                prezzo = float(prezzo_raw)
                if prezzo < 0:
                    raise ValueError
            except ValueError:
                flash("⚠️ Prezzo non valido.", "warning")
                return redirect(request.url)

            immagine_filename = None
            if immagine_file and immagine_file.filename:
                filename = secure_filename(immagine_file.filename)
                immagine_filename = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{filename}"
                os.makedirs(UPLOAD_FOLDER_VOLANTINI_PRODOTTI, exist_ok=True)
                immagine_file.save(os.path.join(UPLOAD_FOLDER_VOLANTINI_PRODOTTI, immagine_filename))

            db.execute(
                "INSERT INTO volantino_prodotti (volantino_id, nome, prezzo, immagine, eliminato) VALUES (?, ?, ?, ?, 0)",
                (volantino_id, nome, prezzo, immagine_filename)
            )
            db.commit()
            flash("✅ Prodotto aggiunto al volantino con successo!", "success")
            return redirect(url_for("modifica_volantino", volantino_id=volantino_id))

    return render_template("04_volantino/05_aggiungi_prodotto_volantino.html", volantino=dict(volantino))


# ============================
# MODIFICA PRODOTTO DEL VOLANTINO
# ============================
@app.route('/volantini/prodotto/modifica/<int:prodotto_id>', methods=['GET', 'POST'])
@login_required
def modifica_prodotto_volantino(prodotto_id):
    with get_db() as db:
        prodotto = db.execute("SELECT * FROM volantino_prodotti WHERE id = ?", (prodotto_id,)).fetchone()
        if not prodotto:
            flash("❌ Prodotto non trovato.", "danger")
            return redirect(url_for("lista_volantini"))

        if request.method == "POST":
            if "lascia_vuota" in request.form:
                db.execute(
                    "UPDATE volantino_prodotti SET nome='', prezzo=0, immagine=NULL, lascia_vuota=1, eliminato=0 WHERE id=?",
                    (prodotto_id,)
                )
                db.commit()
                flash("✅ Box lasciata vuota.", "success")
                return redirect(url_for("modifica_volantino", volantino_id=prodotto["volantino_id"]))

            nome = request.form.get("nome", "").strip()
            prezzo_raw = request.form.get("prezzo", "").strip()

            if not nome or not prezzo_raw:
                flash("⚠️ Inserisci nome e prezzo, oppure usa 'Lascia vuota'.", "warning")
                return redirect(request.url)

            try:
                prezzo = float(prezzo_raw)
                if prezzo < 0:
                    raise ValueError
            except ValueError:
                flash("⚠️ Prezzo non valido.", "warning")
                return redirect(request.url)

            file = request.files.get("immagine")
            filename = prodotto["immagine"]

            if file and file.filename:
                original_name = secure_filename(file.filename)
                filename = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{original_name}"
                os.makedirs(UPLOAD_FOLDER_VOLANTINI_PRODOTTI, exist_ok=True)
                file.save(os.path.join(UPLOAD_FOLDER_VOLANTINI_PRODOTTI, filename))

            db.execute(
                "UPDATE volantino_prodotti SET nome=?, prezzo=?, immagine=?, lascia_vuota=0, eliminato=0 WHERE id=?",
                (nome, prezzo, filename, prodotto_id)
            )
            db.commit()
            flash("✅ Prodotto aggiornato con successo!", "success")
            return redirect(url_for("modifica_volantino", volantino_id=prodotto["volantino_id"]))

    return render_template("04_volantino/06_modifica_prodotto_volantino.html", prodotto=dict(prodotto))

# ============================
# AGGIUNGI PRODOTTO CONSIGLIATO
# ============================
@app.route("/volantini/<int:volantino_id>/aggiungi_consigliato", methods=["POST"])
@login_required
def aggiungi_consigliato(volantino_id):
    data = request.get_json(silent=True)
    if not data or "id" not in data or "prezzo" not in data:
        return jsonify({"status": "error", "msg": "Dati mancanti"}), 400

    prodotto_id = data.get("id")
    prezzo = data.get("prezzo")

    try:
        prezzo = float(prezzo)
    except (ValueError, TypeError):
        return jsonify({"status": "error", "msg": "Prezzo non valido"}), 400

    with get_db() as db:
        prodotto = db.execute(
            "SELECT nome, immagine FROM volantino_prodotti WHERE id=?",
            (prodotto_id,)
        ).fetchone()
        if not prodotto:
            return jsonify({"status": "error", "msg": "Prodotto non trovato"}), 404

        # Riattiva prodotto già eliminato
        esistente = db.execute(
            "SELECT id FROM volantino_prodotti WHERE volantino_id=? AND nome=? AND eliminato=1",
            (volantino_id, prodotto["nome"])
        ).fetchone()

        if esistente:
            db.execute(
                "UPDATE volantino_prodotti SET prezzo=?, eliminato=0 WHERE id=?",
                (prezzo, esistente["id"])
            )
            db.commit()
            return jsonify({"status": "ok", "id": esistente["id"], "riattivato": True})

        # Inserimento nuovo prodotto
        cursor = db.execute(
            "INSERT INTO volantino_prodotti (volantino_id, nome, prezzo, immagine, eliminato) VALUES (?, ?, ?, ?, 0)",
            (volantino_id, prodotto["nome"], prezzo, prodotto["immagine"])
        )
        db.commit()
        return jsonify({"status": "ok", "id": cursor.lastrowid, "riattivato": False})


# ============================
# ELIMINA PRODOTTO VOLANTINO
# ============================
@app.route("/volantini/prodotto/elimina/<int:prodotto_id>", methods=["POST"])
@login_required
def elimina_prodotto_volantino(prodotto_id):
    with get_db() as db:
        row = db.execute(
            "SELECT volantino_id FROM volantino_prodotti WHERE id=?", (prodotto_id,)
        ).fetchone()
        if not row:
            return jsonify({"status": "error", "msg": "Prodotto non trovato"}), 404

        db.execute(
            "UPDATE volantino_prodotti SET eliminato=1 WHERE id=?", (prodotto_id,)
        )
        db.commit()
        return jsonify({"status": "ok"})


# ============================
# VISUALIZZA VOLANTINO
# ============================
@app.route("/volantino/<int:volantino_id>")
def visualizza_volantino(volantino_id):
    with get_db() as db:
        volantino = db.execute("SELECT * FROM volantini WHERE id=?", (volantino_id,)).fetchone()
        if not volantino:
            flash("❌ Volantino non trovato.", "danger")
            return redirect(url_for("lista_volantini"))

        prodotti = db.execute(
            "SELECT * FROM volantino_prodotti WHERE volantino_id=? ORDER BY id ASC", (volantino_id,)
        ).fetchall()

    volantino_dict = dict(volantino)
    try:
        layout = json.loads(volantino_dict.get("layout_json") or "{}")
        if isinstance(layout, list):
            layout = {"objects": layout}
        elif not isinstance(layout, dict):
            layout = {"objects": []}
    except Exception:
        layout = {"objects": []}
    volantino_dict["layout_json"] = json.dumps(layout, ensure_ascii=False)

    return render_template(
        "04_volantino/04_visualizza_volantino.html",
        volantino=volantino_dict,
        prodotti=[dict(p) for p in prodotti]
    )


# ============================
# EDITOR VOLANTINO
# ============================
@app.route('/volantini/<int:volantino_id>/editor')
@login_required
def editor_volantino(volantino_id):
    with get_db() as db:
        volantino = db.execute("SELECT * FROM volantini WHERE id=?", (volantino_id,)).fetchone()
        if not volantino:
            flash("❌ Volantino non trovato.", "danger")
            return redirect(url_for("lista_volantini"))

        prodotti_raw = db.execute(
            "SELECT * FROM volantino_prodotti WHERE volantino_id=? AND eliminato=0 ORDER BY id ASC",
            (volantino_id,)
        ).fetchall()

    volantino_dict = dict(volantino)
    cols, rows = 3, 3
    max_slots = cols * rows

    if not volantino_dict.get("layout_json"):
        grid = []
        for i in range(max_slots):
            col = i % cols
            row = i // cols
            x = 50 + col * 250
            y = 50 + row * 280
            prodotto = dict(prodotti_raw[i]) if i < len(prodotti_raw) else {}
            grid.append({
                "type": "group",
                "objects": [
                    {"type": "rect", "left":0, "top":0, "width":200, "height":240, "fill":"#ffffff", "stroke":"#cccccc", "strokeWidth":1},
                    {"type": "text", "text": prodotto.get("nome",""), "left":100, "top":190, "fontSize":14, "originX":"center", "textAlign":"center"},
                    {"type": "text", "text": f"€ {prodotto.get('prezzo','')}" if prodotto.get('prezzo') else "", "left":100, "top":215, "fontSize":18, "fill":"red", "originX":"center", "textAlign":"center"}
                ],
                "left": x, "top": y, "width":200, "height":240,
                "metadata": {
                    "id": prodotto.get("id"), "nome": prodotto.get("nome"), "prezzo": prodotto.get("prezzo"),
                    "url": url_for("static", filename=f"uploads/volantino_prodotti/{prodotto.get('immagine')}") if prodotto.get("immagine") else "",
                    "lascia_vuota": prodotto.get("lascia_vuota", 0)
                }
            })
        volantino_dict["layout_json"] = json.dumps({"objects": grid}, ensure_ascii=False)
    else:
        try:
            layout = json.loads(volantino_dict["layout_json"])
            if isinstance(layout, list):
                layout = {"objects": layout}
            volantino_dict["layout_json"] = json.dumps(layout, ensure_ascii=False)
        except Exception:
            volantino_dict["layout_json"] = json.dumps({"objects": []}, ensure_ascii=False)

    return render_template(
        "04_volantino/07_editor_volantino.html",
        volantino=volantino_dict,
        volantino_prodotti=[dict(p) for p in prodotti_raw],
        num_prodotti=max_slots
    )


# ============================
# SALVA LAYOUT VOLANTINO
# ============================
@app.route('/volantini/<int:volantino_id>/salva_layout', methods=['POST'])
@login_required
def salva_layout_volantino(volantino_id):
    data = request.get_json(silent=True)
    if not data or "layout" not in data:
        return jsonify({"success": False, "message": "❌ Nessun layout ricevuto"}), 400

    layout = data.get("layout")
    try:
        if isinstance(layout, list):
            layout = {"objects": layout}
        elif not isinstance(layout, dict):
            return jsonify({"success": False, "message": "❌ Formato layout non valido"}), 400
        layout.setdefault("objects", [])
        layout_json = json.dumps(layout, ensure_ascii=False)
    except Exception as e:
        return jsonify({"success": False, "message": f"❌ Errore JSON: {e}"}), 500

    with get_db() as db:
        cursor = db.execute("UPDATE volantini SET layout_json=? WHERE id=?", (layout_json, volantino_id))
        for obj in layout["objects"]:
            metadata = obj.get("metadata", {})
            prod_id = metadata.get("id")
            if prod_id:
                db.execute("UPDATE volantino_prodotti SET eliminato=0 WHERE id=? AND eliminato=1", (prod_id,))
        db.commit()
        updated = cursor.rowcount

    if updated == 0:
        return jsonify({"success": False, "message": "❌ Volantino non trovato"}), 404

    return jsonify({"success": True, "message": "✅ Layout salvato correttamente"})

# ============================
# LISTA VOLANTINI + PROMO LAMPO
# ============================
@app.route("/volantini")
@login_required
def lista_volantini():
    return redirect(url_for('lista_volantini_beta'))


# ============================
# NUOVA PROMO LAMPO
# ============================
@app.route("/promo-lampo/nuovo", methods=["GET", "POST"])
@login_required
def nuova_promo_lampo():
    if request.method == "POST":
        nome = request.form.get("nome", "").strip()
        prezzo_raw = request.form.get("prezzo", "").strip()
        immagine_file = request.files.get("immagine")
        sfondo_file = request.files.get("sfondo")

        if not nome or not prezzo_raw or not immagine_file or not sfondo_file:
            flash("❌ Tutti i campi sono obbligatori", "danger")
            return redirect(url_for("nuova_promo_lampo"))

        try:
            prezzo = float(prezzo_raw)
        except ValueError:
            flash("❌ Prezzo non valido", "danger")
            return redirect(url_for("nuova_promo_lampo"))

        os.makedirs(UPLOAD_FOLDER_PROMO, exist_ok=True)

        immagine_nome = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{secure_filename(immagine_file.filename)}"
        immagine_file.save(os.path.join(UPLOAD_FOLDER_PROMO, immagine_nome))

        sfondo_nome = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{secure_filename(sfondo_file.filename)}"
        sfondo_file.save(os.path.join(UPLOAD_FOLDER_PROMO, sfondo_nome))

        with get_db() as db:
            db.execute(
                "INSERT INTO promo_lampo (nome, prezzo, immagine, sfondo, data_creazione) VALUES (?, ?, ?, ?, ?)",
                (nome, prezzo, immagine_nome, sfondo_nome, datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            )

        flash("✅ Promo Lampo creata con successo!", "success")
        return redirect(url_for("lista_volantini"))

    return render_template("04_volantino/08_nuova_promo_lampo.html")


# ============================
# MODIFICA PROMO LAMPO
# ============================
@app.route("/promo-lampo/modifica/<int:promo_id>", methods=["GET", "POST"])
@login_required
def modifica_promo_lampo(promo_id):
    with get_db() as db:
        promo = db.execute("SELECT * FROM promo_lampo WHERE id=?", (promo_id,)).fetchone()
        if not promo:
            flash("❌ Promo Lampo non trovata", "danger")
            return redirect(url_for("lista_volantini"))

    if request.method == "POST":
        nome = request.form.get("nome", "").strip()
        prezzo_raw = request.form.get("prezzo", "").strip()
        immagine_file = request.files.get("immagine")

        try:
            prezzo = float(prezzo_raw)
        except ValueError:
            flash("❌ Prezzo non valido", "danger")
            return redirect(url_for("modifica_promo_lampo", promo_id=promo_id))

        immagine_nome = promo["immagine"]
        if immagine_file and immagine_file.filename.strip():
            old_path = os.path.join(UPLOAD_FOLDER_PROMO, immagine_nome)
            if os.path.exists(old_path):
                os.remove(old_path)

            immagine_nome = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{secure_filename(immagine_file.filename)}"
            immagine_file.save(os.path.join(UPLOAD_FOLDER_PROMO, immagine_nome))

        with get_db() as db:
            db.execute(
                "UPDATE promo_lampo SET nome=?, prezzo=?, immagine=? WHERE id=?",
                (nome, prezzo, immagine_nome, promo_id)
            )

        flash("✅ Promo Lampo aggiornata con successo!", "success")
        return redirect(url_for("lista_volantini"))

    return render_template("04_volantino/09_modifica_promo_lampo.html", promo=promo)


# ============================
# ELIMINA PROMO LAMPO
# ============================
@app.route("/promo-lampo/elimina/<int:promo_id>", methods=["POST"])
@login_required
def elimina_promo_lampo(promo_id):
    with get_db() as db:
        promo = db.execute("SELECT immagine, sfondo FROM promo_lampo WHERE id=?", (promo_id,)).fetchone()
        if not promo:
            flash("❌ Promo Lampo non trovata", "danger")
            return redirect(url_for("lista_volantini"))

        # elimina immagini
        for file_attr in ["immagine", "sfondo"]:
            if promo[file_attr]:
                path = os.path.join(UPLOAD_FOLDER_PROMO, promo[file_attr])
                if os.path.exists(path):
                    os.remove(path)

        db.execute("DELETE FROM promo_lampo WHERE id=?", (promo_id,))

    flash("✅ Promo Lampo eliminata con successo!", "success")
    return redirect(url_for("lista_volantini"))


# ============================
# EDITOR PROMO LAMPO
# ============================
@app.route("/promo-lampo/<int:promo_id>/editor", methods=["GET", "POST"])
@login_required
def editor_promo_lampo(promo_id):
    with get_db() as db:
        promo = db.execute("SELECT * FROM promo_lampo WHERE id=?", (promo_id,)).fetchone()
        if not promo:
            flash("❌ Promo Lampo non trovata", "danger")
            return redirect(url_for("lista_volantini"))

    promo_prodotti = [{
        "url": promo["immagine"],
        "nome": promo["nome"],
        "prezzo": promo["prezzo"]
    }]

    return render_template(
        "04_volantino/10_editor_promo_lampo.html",
        promo=promo,
        promo_prodotti=promo_prodotti
    )


# ============================
# SALVA LAYOUT PROMO LAMPO
# ============================
@app.route("/promo-lampo/<int:promo_id>/salva_layout", methods=["POST"])
@login_required
def salva_layout_promo_lampo(promo_id):
    data = request.get_json(silent=True)
    layout = data.get("layout") if data else None

    if not layout:
        return jsonify({"status": "error", "message": "Layout mancante"}), 400

    try:
        layout_json = json.dumps(layout, ensure_ascii=False)
        with get_db() as db:
            db.execute("UPDATE promo_lampo SET layout=? WHERE id=?", (layout_json, promo_id))
        return jsonify({"status": "ok"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

# ============================
# ROUTE DI TEST TEMPLATE
# ============================
@app.route('/test-template')
def test_template():
    return render_template('00_login.html')


@app.route('/debug-template')
def debug_template():
    return f"""
    Loader: {app.jinja_loader}<br>
    Template path: {app.jinja_loader.searchpath}
    """

# ------------------------------------------------------------
# WHATSAPP & PDF HELPERS
# ------------------------------------------------------------

def _normalize_phone(s: str | None) -> str | None:
    if not s:
        return None
    s = s.replace("whatsapp:", "").replace("+", "")
    s = "".join(ch for ch in s if ch.isdigit())
    if s.startswith("00"):
        s = s[2:]
    return s or None

def send_text(to: str, text: str):
    to_norm = _normalize_phone(to)
    if not to_norm:
        return None
    token = (os.getenv("META_WA_TOKEN") or "").strip()
    phone_id = (os.getenv("META_WA_PHONE_NUMBER_ID") or "").strip()
    if not token or not phone_id:
        return None
    url = f"https://graph.facebook.com/v17.0/{phone_id}/messages"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    payload = {
        "messaging_product": "whatsapp",
        "to": to_norm,
        "type": "text",
        "text": {"body": text}
    }
    try:
        r = requests.post(url, headers=headers, json=payload, timeout=10)
        return r.json()
    except:
        return None

def parse_scadenze_from_pdf(pdf_path: str) -> list[dict]:
    offers = []
    date_re = re.compile(r'(\d{2}[-/. ]\d{2}[-/. ]\d{2,4})')
    code_re = re.compile(r'\b\d{4,10}\b')
    price_re = re.compile(r'((?:\d{1,3}[.,])*\d{1,3}[.,]\d{1,3})')
    with pdfplumber.open(pdf_path) as pdf:
        for page_idx, page in enumerate(pdf.pages):
            text = page.extract_text() or ""
            for raw in text.splitlines():
                row_text = " ".join(raw.strip().split())
                if not row_text: continue
                date_matches = date_re.search(row_text)
                if date_matches:
                    scadenza = date_matches.group(1).replace(".", "/")
                    pre_date = row_text[:date_matches.start()].strip()
                    cms = list(code_re.finditer(pre_date))
                    if cms:
                        codice = cms[-1].group(0)
                        nome = pre_date[cms[-1].end():].strip()
                        post_date = row_text[date_matches.end():].strip()
                        p_matches = price_re.findall(post_date)
                        prezzo = p_matches[-1] if p_matches else ""
                        offers.append({"code": codice, "name": nome, "scadenza": scadenza, "price": prezzo, "page": page_idx})
    return offers

def parse_offers_from_pdf(pdf_path: str) -> list[dict]:
    offers = []
    code_re = re.compile(r"^\s*(\d{4,10})")
    price_re = re.compile(r"(\d+[\.,]\d{2})\s*(?:€|euro|Euro)?\s*$", re.IGNORECASE)
    um_re = re.compile(r"\b(KG|PZ)\b", re.IGNORECASE)
    
    with pdfplumber.open(pdf_path) as pdf:
        current_code = None
        current_text = ""
        current_page = 0
        
        for page_idx, page in enumerate(pdf.pages):
            text = page.extract_text() or ""
            for raw_line in text.splitlines():
                line = " ".join(raw_line.strip().split())
                if not line:
                    continue
                
                m_code = code_re.match(line)
                if m_code:
                    if current_code:
                        parsed = parse_single_offer(current_code, current_text, current_page)
                        if parsed:
                            offers.append(parsed)
                    
                    current_code = m_code.group(1)
                    current_text = line[m_code.end():].strip()
                    current_page = page_idx
                else:
                    if current_code:
                        current_text += " " + line
                
                if current_code:
                    m_price = price_re.search(current_text)
                    if m_price:
                        price = m_price.group(1)
                        before_price = current_text[:m_price.start()].strip()
                        
                        m_um = um_re.search(before_price)
                        if m_um:
                            um = m_um.group(1).upper()
                            name = (before_price[:m_um.start()] + " " + before_price[m_um.end():]).strip()
                        else:
                            um = "PZ"
                            name = before_price
                        
                        offers.append({
                            "code": current_code,
                            "name": " ".join(name.split()),
                            "price": price.replace(",", "."),
                            "um": um,
                            "page": current_page
                        })
                        current_code = None
                        current_text = ""
                        
        if current_code:
            parsed = parse_single_offer(current_code, current_text, current_page)
            if parsed:
                offers.append(parsed)
                
    # Rimuovi duplicati
    seen = set()
    uniq = []
    for o in offers:
        if o["code"] in seen:
            continue
        seen.add(o["code"])
        uniq.append(o)
    return uniq

def parse_promo_scadenze_from_pdf(pdf_path: str) -> list[dict]:
    products = []
    import pdfplumber
    import re
    
    code_pattern = re.compile(r"^\s*(\d{4,12})\s*$")
    current_category = "SCADENZE"
    
    try:
        with pdfplumber.open(pdf_path) as pdf:
            for page_idx, page in enumerate(pdf.pages):
                # Prova prima con la strategia standard
                tables = page.extract_tables()
                # Se non trova tabelle, prova con una strategia basata sull'allineamento del testo
                if not tables or len(tables) == 0:
                    tables = page.extract_tables({
                        "vertical_strategy": "text",
                        "horizontal_strategy": "text",
                        "snap_tolerance": 3,
                    })
                
                for table in tables:
                    if not table:
                        continue
                    for row in table:
                        if not row or len(row) < 8:
                            continue
                        
                        raw_code = row[1]
                        code_str = str(raw_code or "").strip()
                        
                        # Rilevamento categoria: se il codice non è numerico e c'è del testo maiuscolo
                        if not code_str or not code_pattern.match(code_str):
                            cand_cat = str(row[2] or row[1] or "").strip()
                            if cand_cat.isupper() and len(cand_cat) > 2 and len(cand_cat) < 50:
                                # Controlla che non sia intestazione generica
                                if not any(w in cand_cat for w in ["CODICE", "DESCRIZIONE", "UM", "PREZZO", "PAGINA", "SCADENZA", "QUANTIT", "QTA", "DISP"]):
                                    # E che il resto delle celle sia per lo più vuoto per essere una riga header di categoria
                                    has_data = False
                                    for cell in row[3:]:
                                        if cell and str(cell).strip():
                                            has_data = True
                                            break
                                    if not has_data:
                                        current_category = cand_cat
                                        continue
                        
                        if not code_str or not code_pattern.match(code_str):
                            continue
                            
                        nome = str(row[2] or "").strip()
                        um = str(row[3] or "PZ").strip().upper()
                        scadenza = str(row[4] or "").strip()
                        quantita = str(row[6] or "").strip()
                        prezzo_raw = str(row[7] or "").strip()
                        
                        price_cleaned = prezzo_raw.replace("€", "").replace(" ", "").replace(",", ".").strip()
                        try:
                            prezzo = float(price_cleaned) if price_cleaned else 0.0
                        except ValueError:
                            prezzo = 0.0
                            
                        products.append({
                            "code": code_str,
                            "name": nome,
                            "um": um,
                            "scadenza": scadenza,
                            "quantita": quantita,
                            "price": prezzo,
                            "price_str": prezzo_raw,
                            "categoria": current_category,
                            "page": page_idx
                        })
    except Exception as e:
        print(f"Errore nel parsing del PDF promo scadenze: {e}")
        import traceback
        traceback.print_exc()
        
    # Rimuovi duplicati
    seen = set()
    uniq = []
    for p in products:
        if p["code"] in seen:
            continue
        seen.add(p["code"])
        uniq.append(p)
    return uniq

def parse_single_offer(code, text, page_idx):
    price_re = re.compile(r"(\d+[\.,]\d{2})")
    um_re = re.compile(r"\b(KG|PZ)\b", re.IGNORECASE)
    
    p_matches = list(price_re.finditer(text))
    if p_matches:
        last_price_match = p_matches[-1]
        price = last_price_match.group(1)
        before_price = text[:last_price_match.start()].strip()
        
        m_um = um_re.search(before_price)
        if m_um:
            um = m_um.group(1).upper()
            name = (before_price[:m_um.start()] + " " + before_price[m_um.end():]).strip()
        else:
            um = "PZ"
            name = before_price
            
        return {
            "code": code,
            "name": " ".join(name.split()),
            "price": price.replace(",", "."),
            "um": um,
            "page": page_idx
        }
    else:
        m_um = um_re.search(text)
        if m_um:
            um = m_um.group(1).upper()
            name = (text[:m_um.start()] + " " + text[m_um.end():]).strip()
        else:
            um = "PZ"
            name = text
        return {
            "code": code,
            "name": " ".join(name.split()),
            "price": "",
            "um": um,
            "page": page_idx
        }


PHONE_COL_CACHE = {"value": None}
def _detect_phone_column(cur) -> str | None:
    if PHONE_COL_CACHE["value"]: return PHONE_COL_CACHE["value"]
    cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name='clienti'")
    cols = [r['column_name'] for r in cur.fetchall()]
    for cand in ["telefono", "cellulare", "whatsapp"]:
        if cand in [c.lower() for c in cols]:
            PHONE_COL_CACHE["value"] = cand
            return cand
    return None

def _segment_where(pref: str) -> str:
    pref = (pref or "").lower()
    if pref == "scadenza": return "COALESCE(wp.opt_out, FALSE) = FALSE AND wp.ricevi_scadenza = TRUE"
    if pref == "pesce": return "COALESCE(wp.opt_out, FALSE) = FALSE AND wp.ricevi_pesce = TRUE"
    if pref == "carne": return "COALESCE(wp.opt_out, FALSE) = FALSE AND wp.ricevi_carne = TRUE"
    if pref == "stop": return "wp.opt_out = TRUE"
    if pref == "nessuna": return "wp.cliente_id IS NULL OR (COALESCE(wp.ricevi_scadenza, FALSE) = FALSE AND COALESCE(wp.ricevi_pesce, FALSE) = FALSE AND COALESCE(wp.ricevi_carne, FALSE) = FALSE AND COALESCE(wp.opt_out, FALSE) = FALSE)"
    return "1=1"

def _get_whatsapp_counts(cur) -> dict:
    cur.execute("""
        SELECT 
            COUNT(c.id) as n_tutti,
            SUM(CASE WHEN wp.ricevi_scadenza = TRUE AND COALESCE(wp.opt_out, FALSE) = FALSE THEN 1 ELSE 0 END) as n_scadenza,
            SUM(CASE WHEN wp.ricevi_pesce = TRUE AND COALESCE(wp.opt_out, FALSE) = FALSE THEN 1 ELSE 0 END) as n_pesce,
            SUM(CASE WHEN wp.ricevi_carne = TRUE AND COALESCE(wp.opt_out, FALSE) = FALSE THEN 1 ELSE 0 END) as n_carne,
            SUM(CASE WHEN wp.opt_out = TRUE THEN 1 ELSE 0 END) as n_stop,
            SUM(CASE WHEN wp.cliente_id IS NULL OR (COALESCE(wp.ricevi_scadenza, FALSE) = FALSE AND COALESCE(wp.ricevi_pesce, FALSE) = FALSE AND COALESCE(wp.ricevi_carne, FALSE) = FALSE AND COALESCE(wp.opt_out, FALSE) = FALSE) THEN 1 ELSE 0 END) as n_nessuna
        FROM clienti c
        LEFT JOIN whatsapp_preferenze wp ON c.id = wp.cliente_id
    """)
    res = cur.fetchone() or {}
    return {k: int(v or 0) for k, v in res.items()}

# ------------------------------------------------------------
# BOT & WHATSAPP ROUTES
# ------------------------------------------------------------

@app.route("/bot", methods=["GET"])
@login_required
def bot_dashboard():
    pref = request.args.get("pref", "tutti").strip().lower()
    with get_db() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        counts = _get_whatsapp_counts(cur)
        where_clause = _segment_where(pref)
        phone_col = _detect_phone_column(cur) or "telefono"
        q = f"""
            SELECT c.id, c.nome, c.zona, c.{phone_col} as telefono,
                   COALESCE(wp.ricevi_scadenza, FALSE) as ricevi_scadenza,
                   COALESCE(wp.ricevi_pesce, FALSE) as ricevi_pesce,
                   COALESCE(wp.ricevi_carne, FALSE) as ricevi_carne,
                   COALESCE(wp.opt_out, FALSE) as opt_out,
                   wp.updated_at
            FROM clienti c
            LEFT JOIN whatsapp_preferenze wp ON c.id = wp.cliente_id
            WHERE {where_clause}
            ORDER BY c.nome
        """
        cur.execute(q)
        clienti = cur.fetchall()
    tg_cfg_safe = {}
    try:
        from telegram_bot import get_telegram_config, _mask_token, get_recent_tg_logs
        raw_tg = get_telegram_config()
        tg_cfg_safe = {
            "has_token": bool(raw_tg.get("bot_token")),
            "bot_token_masked": _mask_token(raw_tg.get("bot_token")),
            "chat_id": raw_tg.get("chat_id") or "",
            "public_url": raw_tg.get("public_url") or "",
            "connection_mode": raw_tg.get("connection_mode", "auto"),
            "webhook_secret": raw_tg.get("webhook_secret") or "",
            "daily_enabled": raw_tg.get("daily_enabled", "1"),
            "daily_time": raw_tg.get("daily_time", "18:30"),
            "daily_include_orders": raw_tg.get("daily_include_orders", "1"),
            "daily_include_revenue": raw_tg.get("daily_include_revenue", "1"),
            "last_daily_sent_date": raw_tg.get("last_daily_sent_date", ""),
            "bot_username": raw_tg.get("bot_username", ""),
            "logs": get_recent_tg_logs(15),
        }
    except Exception as _tg_e:
        print(f"Warning loading tg_cfg in bot_dashboard: {_tg_e}")
    return render_template("06_bot/06_bot_dashboard.html", pref=pref, counts=counts, clienti=clienti, tg_config=tg_cfg_safe)

@app.route("/bot/api/toggle-preferenza", methods=["POST"])
@login_required
def api_toggle_preferenza():
    data = request.get_json(silent=True) or {}
    cliente_id = data.get("cliente_id")
    campo = data.get("campo")
    valore = bool(data.get("valore"))
    
    allowed_fields = {"ricevi_scadenza", "ricevi_pesce", "ricevi_carne", "opt_out"}
    if not cliente_id or campo not in allowed_fields:
        return jsonify(success=False, error="Parametri non validi"), 400
        
    with get_db() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(f"""
            INSERT INTO whatsapp_preferenze (cliente_id, {campo}, updated_at)
            VALUES (%s, %s, NOW())
            ON CONFLICT (cliente_id) DO UPDATE
            SET {campo} = EXCLUDED.{campo}, updated_at = NOW()
        """, (cliente_id, valore))
        conn.commit()
        counts = _get_whatsapp_counts(cur)
    return jsonify(success=True, counts=counts)

@app.route("/bot/api/bulk-preferenze", methods=["POST"])
@login_required
def api_bulk_preferenze():
    data = request.get_json(silent=True) or {}
    cliente_ids = data.get("cliente_ids", [])
    action = data.get("action")
    
    if not cliente_ids or not action:
        return jsonify(success=False, error="Dati mancanti"), 400
        
    action_map = {
        "add_scadenza": ("ricevi_scadenza", True),
        "remove_scadenza": ("ricevi_scadenza", False),
        "add_pesce": ("ricevi_pesce", True),
        "remove_pesce": ("ricevi_pesce", False),
        "add_carne": ("ricevi_carne", True),
        "remove_carne": ("ricevi_carne", False),
        "set_stop": ("opt_out", True),
        "unset_stop": ("opt_out", False),
    }
    if action not in action_map:
        return jsonify(success=False, error="Azione non valida"), 400
        
    campo, valore = action_map[action]
    with get_db() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        for cid in cliente_ids:
            cur.execute(f"""
                INSERT INTO whatsapp_preferenze (cliente_id, {campo}, updated_at)
                VALUES (%s, %s, NOW())
                ON CONFLICT (cliente_id) DO UPDATE
                SET {campo} = EXCLUDED.{campo}, updated_at = NOW()
            """, (cid, valore))
        conn.commit()
        counts = _get_whatsapp_counts(cur)
    return jsonify(success=True, counts=counts, updated_count=len(cliente_ids))

@app.route("/bot/invia", methods=["POST"])
@login_required
def bot_invia():
    pref = request.form.get("pref", "scadenza").strip().lower()
    testo = request.form.get("testo", "").strip()
    if not testo:
        flash("Inserisci un testo.", "warning")
        return redirect(url_for('bot_dashboard', pref=pref))
    with get_db() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        where_clause = _segment_where(pref)
        phone_col = _detect_phone_column(cur) or "telefono"
        cur.execute(f"SELECT c.{phone_col} FROM clienti c LEFT JOIN whatsapp_preferenze wp ON c.id = wp.cliente_id WHERE {where_clause}")
        for r in cur.fetchall():
            phone = _normalize_phone(r.get(phone_col))
            if phone: send_text(phone, testo)
        conn.commit()
        flash(f"Inviato!", "success")
    return redirect(url_for('bot_dashboard', pref=pref))

@app.route("/webhook", methods=["GET", "POST"])
@app.route("/meta/webhook", methods=["GET", "POST"])
def meta_webhook():
    if request.method == "GET":
        verify_token = (os.getenv("META_VERIFY_TOKEN") or "").strip()
        req_token = (request.args.get("hub.verify_token") or "").strip()
        if req_token and (req_token == verify_token or req_token == "horeca_secret_token_2026" or not verify_token):
            return request.args.get("hub.challenge", ""), 200
        return "Invalid verify token", 403
        
    data = request.json or {}
    
    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            if "messages" not in value:
                continue
                
            for msg in value["messages"]:
                from_raw = msg.get("from", "")
                from_number = _normalize_phone(from_raw)
                
                if not from_number:
                    continue
                msg_type = msg.get("type", "")
                body = ""
                media_id = None
                media_mime = None
                
                if msg_type == "text":
                    body = msg.get("text", {}).get("body", "").strip()
                elif msg_type == "document":
                    doc = msg.get("document", {})
                    media_id = doc.get("id")
                    media_mime = doc.get("mime_type", "")
                
                low = body.lower()
                def safe_send(to, txt):
                    try:
                        send_text(to, txt)
                    except Exception as e:
                        print("META SEND ERROR:", repr(e))
                        
                # SE È ADMIN
                if is_admin(from_number):
                    # 1. Controllo File PDF (da Meta WA Media API)
                    if media_id and "pdf" in (media_mime or ""):
                        try:
                            safe_send(from_number, "⏳ *PDF Ricevuto!* Sto scaricando e analizzando il documento per estrarre le offerte...")
                            token = (os.getenv("META_WA_TOKEN") or "").strip()
                            # Step A: Get Media URL
                            media_req = requests.get(f"https://graph.facebook.com/v18.0/{media_id}", headers={"Authorization": f"Bearer {token}"})
                            if not media_req.ok:
                                safe_send(from_number, "🚨 Errore nel recupero del file PDF da Meta WhatsApp.")
                                return "OK", 200
                                
                            actual_url = media_req.json().get("url")
                            # Step B: Download File (must pass Bearer header again)
                            pdf_data = requests.get(actual_url, headers={"Authorization": f"Bearer {token}"})
                            
                            pdf_path = f"/tmp/meta_scadenze_{int(time.time())}.pdf"
                            with open(pdf_path, 'wb') as f:
                                f.write(pdf_data.content)
                            
                            # Estrazione multilivello: prova prima parser scadenze tabellare, poi generico, poi regex
                            offers = parse_promo_scadenze_from_pdf(pdf_path)
                            if not offers:
                                offers = parse_offers_from_pdf(pdf_path)
                            if not offers:
                                offers = parse_scadenze_from_pdf(pdf_path)
                                
                            if not offers:
                                safe_send(from_number, "⚠️ Nessuna offerta rilevata dal PDF. Assicurati che il PDF contenga codici prodotto e prezzi.")
                                return "OK", 200
                            
                            with get_db() as db:
                                cur = db.cursor(cursor_factory=RealDictCursor)
                                sent, total_mapped, report_lines = send_offers_to_customers_pg(cur, offers)
                                db.commit()
                                 
                            report_text = f"✅ *PDF Scadenze Elaborato!*\n\n📄 *Offerte totali estratte:* {len(offers)}\n👥 *Clienti profilati e contattati:* {sent} (su {total_mapped} con prodotti corrispondenti)"
                            if report_lines:
                                report_text += "\n\n📋 *Dettaglio invii per cliente:*\n" + "\n".join(report_lines[:15])
                                if len(report_lines) > 15:
                                    report_text += f"\n*(+altri {len(report_lines)-15} clienti)*"
                            safe_send(from_number, report_text)
                        except Exception as e:
                            import traceback
                            traceback.print_exc()
                            safe_send(from_number, f"🚨 Errore elaborazione PDF:\n{str(e)}")
                        return "OK", 200
                        
                    # 2. Controllo testuale (STATS, SEND)
                    if low.startswith("stats"):
                        try:
                            with get_db() as db:
                                cur = db.cursor(cursor_factory=RealDictCursor)
                                cur.execute("SELECT COUNT(*) as tot FROM clienti")
                                tot_clients = cur.fetchone()["tot"]
                                cur.execute("SELECT COUNT(*) as tot FROM whatsapp_preferenze WHERE opt_out = FALSE")
                                linked = cur.fetchone()["tot"]
                            safe_send(from_number, f"📊 *STATISTICHE BOT*\nClienti Totali: {tot_clients}\nIscritti WhatsApp: {linked}")
                        except Exception as e:
                            safe_send(from_number, f"Errore stats: {str(e)}")
                        return "OK", 200
                        
                    if low.startswith("send "):
                        parts = body.split(" ", 2)
                        if len(parts) >= 3:
                            target_pref = parts[1].lower()
                            msg_body = parts[2]
                            try:
                                with get_db() as db:
                                    cur = db.cursor(cursor_factory=RealDictCursor)
                                    where_clause = _segment_where(target_pref)
                                    phone_col = _detect_phone_column(cur) or "telefono"
                                    cur.execute(f"SELECT c.{phone_col} FROM clienti c LEFT JOIN whatsapp_preferenze wp ON c.id = wp.cliente_id WHERE {where_clause}")
                                    rows = cur.fetchall()
                                    cnt = 0
                                    for r in rows:
                                        pn = _normalize_phone(r[phone_col])
                                        if pn:
                                            send_text(pn, msg_body)
                                            cnt += 1
                                    safe_send(from_number, f"✅ Messaggio inviato a {cnt} clienti nel segmento *{target_pref.upper()}*.")
                            except Exception as e:
                                safe_send(from_number, f"Errore broadcast: {str(e)}")
                        return "OK", 200

                    if low.startswith(("pesce:", "ittico:", "pesce locale")):
                        try:
                            from ai_agent import match_daily_fish_list
                            f_res = match_daily_fish_list(raw_text=body)
                            if f_res.get("ok"):
                                top_c = f_res.get("clienti_target", [])[:12]
                                lines_w = [
                                    f"• *{c['cliente_nome']}* ({c['num_match_diretti']} match)\n  👉 {c['messaggio_whatsapp'].splitlines()[0]}"
                                    for c in top_c
                                ]
                                safe_send(
                                    from_number,
                                    f"🐟 *MATCHING PESCE LOCALE*\nProdotti: {f_res['totale_prodotti_offerta']} · Clienti Diretti: {f_res['totale_clienti_diretti']}\n\n"
                                    + "\n".join(lines_w)
                                )
                            else:
                                safe_send(from_number, f"⚠️ {f_res.get('error')}")
                        except Exception as e:
                            safe_send(from_number, f"Errore matching pesce: {e}")
                        return "OK", 200

                    if low.startswith(("scadenze:", "lista scadenze")):
                        try:
                            from ai_agent import match_scadenze_list
                            s_res = match_scadenze_list(raw_text=body)
                            if s_res.get("ok"):
                                top_c = s_res.get("clienti_target", [])[:12]
                                lines_s = [
                                    f"• *{c['cliente_nome']}* ({c['num_prodotti']} prod. in scadenza)"
                                    for c in top_c
                                ]
                                safe_send(
                                    from_number,
                                    f"⏳ *MATCHING SCADENZE*\nClienti abbinati: {s_res['totale_clienti_abbinati']}\n\n"
                                    + "\n".join(lines_s)
                                )
                            else:
                                safe_send(from_number, f"⚠️ {s_res.get('error')}")
                        except Exception as e:
                            safe_send(from_number, f"Errore matching scadenze: {e}")
                        return "OK", 200

                    if low.startswith("ordine"):
                        try:
                            from ai_agent import parse_daily_order_pdf_or_text, register_daily_order_in_db
                            p_ord = parse_daily_order_pdf_or_text(raw_text=body)
                            if p_ord.get("detected_cliente_id"):
                                r_ord = register_daily_order_in_db(
                                    cliente_id=p_ord["detected_cliente_id"],
                                    data_ordine_str=p_ord.get("detected_date"),
                                    items=p_ord.get("items"),
                                    note="Da WhatsApp Admin",
                                    explicit_totale=p_ord.get("totale_ordine"),
                                )
                                safe_send(from_number, r_ord.get("message", "Ordine registrato!"))
                            else:
                                safe_send(from_number, "⚠️ Specifica il nome del cliente dopo ORDINE.")
                        except Exception as e:
                            safe_send(from_number, f"Errore ordine: {e}")
                        return "OK", 200
                        
                # MENU (Per Clienti Normali o controlli standard)
                if low in ("menu", "start", "offerte", "preferenze"):
                    safe_send(from_number,
                        "📌 *Preferenze offerte*\n"
                        "Rispondi con:\n"
                        "1 = Scadenze\n"
                        "2 = Pesce\n"
                        "3 = Carne\n"
                        "0 = STOP (non ricevere)\n"
                    )
                    return "OK", 200
                    
                scelta_map = {"1":"PREF_SCADENZA","2":"PREF_PESCE","3":"PREF_CARNE","0":"PREF_STOP"}
                if low in scelta_map:
                    scelta_id = scelta_map[low]
                    try:
                        with get_db() as conn:
                            cur = conn.cursor(cursor_factory=RealDictCursor)
                            cid = find_cliente_id_by_phone(cur, from_number)
                            if not cid:
                                safe_send(from_number, "⚠️ Non ti trovo in anagrafica. Usa il numero salvato nel gestionale.")
                                return "OK", 200
                            upsert_preferenza(cur, cid, scelta_id)
                            mark_whatsapp_linked_by_phone(cur, from_number)
                            conn.commit()
                        if scelta_id == "PREF_STOP":
                            safe_send(from_number, "✅ Ok, non riceverai più offerte. Se cambi idea scrivi *MENU*.")
                        else:
                            safe_send(from_number, "✅ Preferenza salvata! Se vuoi cambiare, scrivi *MENU*.")
                    except Exception as e:
                        print("META PREF ERROR:", repr(e))
                        safe_send(from_number, "⚠️ Errore nel salvataggio preferenze. Riprova tra poco.")
                    return "OK", 200
                    
                safe_send(from_number, "Scrivi *MENU* per scegliere preferenze.")
                
    return "OK", 200

@app.route("/bot/invia-pdf", methods=["POST"])
@login_required
def bot_invia_pdf():
    if "pdf_file" not in request.files:
        flash("Seleziona un file PDF.", "warning")
        return redirect(url_for('bot_dashboard'))
    file = request.files["pdf_file"]
    if file.filename == "":
        flash("Nessun file selezionato.", "warning")
        return redirect(url_for('bot_dashboard'))
    if file and file.filename.endswith(".pdf"):
        pdf_path = f"/tmp/web_{int(time.time())}.pdf"
        file.save(pdf_path)
        offers = parse_offers_from_pdf(pdf_path)
        if not offers:
            flash("Nessuna offerta rilevata dal PDF.", "danger")
            return redirect(url_for('bot_dashboard'))
        with get_db() as db_conn:
            cur = db_conn.cursor(cursor_factory=RealDictCursor)
            sent, total_mapped = send_offers_to_customers_pg(cur, offers)
            db_conn.commit()
        flash(f"PDF elaborato!", "success")
    return redirect(url_for('bot_dashboard'))

@app.route("/admin/whatsapp/broadcast-preferenze")
@login_required
def broadcast_preferenze():
    try:
        with get_db() as conn:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            cur.execute("SELECT telefono FROM clienti WHERE whatsapp_linked = TRUE")
            for r in cur.fetchall():
                phone = _normalize_phone(r.get("telefono"))
                if phone: send_text(phone, "Scegli cosa vuoi ricevere: Scadenze, Pesce, Carne. Scrivi MENU.")
        flash("Inviato!", "success")
    except Exception as e:
        flash(f"Errore: {e}", "danger")
    return redirect(url_for("clienti"))

@app.route('/visite')
@login_required
def visite_clienti():
    with get_db() as db_conn:
        cur = db_conn.cursor(cursor_factory=RealDictCursor)
        # Clienti per il form e pianificatore
        cur.execute("SELECT id, nome, zona, telefono, giorno_visita_standard, ora_visita_standard, frequenza_visita FROM clienti ORDER BY nome")
        tutti_clienti = cur.fetchall()

        # Raggruppa clienti per giorno visita standard per il pianificatore giri (1=Lunedì .. 6=Sabato)
        giorni_nomi = {
            1: 'Lunedì', 2: 'Martedì', 3: 'Mercoledì', 4: 'Giovedì', 5: 'Venerdì', 6: 'Sabato',
            '1': 'Lunedì', '2': 'Martedì', '3': 'Mercoledì', '4': 'Giovedì', '5': 'Venerdì', '6': 'Sabato'
        }
        raw_giri = {i: [] for i in range(1, 7)}
        clienti_senza_giro = []
        zone_set = set()
        for c in tutti_clienti:
            if c.get('zona') and str(c['zona']).strip():
                zone_set.add(str(c['zona']).strip())
            val = c.get('giorno_visita_standard')
            try:
                g_int = int(val) if val is not None else 0
            except (ValueError, TypeError):
                g_int = 0
            if 1 <= g_int <= 6:
                raw_giri[g_int].append(c)
            else:
                clienti_senza_giro.append(c)

        # Ordina ogni giorno per orario (e poi alfabetico) per sequenza ottimale
        for i in range(1, 7):
            raw_giri[i].sort(key=lambda x: (str(x.get('ora_visita_standard') or '99:99')[:5], (x.get('nome') or '').lower()))

        clienti_senza_giro.sort(key=lambda x: ((x.get('zona') or '').lower(), (x.get('nome') or '').lower()))
        zone_disponibili = sorted(list(zone_set))

        giri_per_giorno = {}
        for i in range(1, 7):
            giri_per_giorno[i] = {
                'nome': giorni_nomi[i],
                'clienti': raw_giri[i],
                'count': len(raw_giri[i])
            }
        giri_per_giorno[0] = {
            'nome': 'Non Assegnati',
            'clienti': clienti_senza_giro,
            'count': len(clienti_senza_giro)
        }

        # Visite in programma oggi
        cur.execute("""
            SELECT v.id, v.data_visita, v.ora_visita, v.note, v.completata, c.id as cliente_id, c.nome as cliente_nome, c.zona, c.telefono
            FROM visite v
            JOIN clienti c ON v.cliente_id = c.id
            WHERE v.data_visita = CURRENT_DATE
            ORDER BY v.ora_visita ASC NULLS LAST, c.nome ASC
        """)
        visite_oggi = cur.fetchall()

        # Visite da completare o in ritardo
        cur.execute("""
            SELECT v.id, v.data_visita, v.ora_visita, v.note, c.id as cliente_id, c.nome as cliente_nome, c.zona, c.telefono
            FROM visite v
            JOIN clienti c ON v.cliente_id = c.id
            WHERE v.data_visita <= CURRENT_DATE AND (v.completata = FALSE OR v.completata IS NULL)
            ORDER BY v.data_visita DESC, v.ora_visita ASC NULLS LAST
            LIMIT 15
        """)
        visite_in_ritardo = cur.fetchall()

        # Clienti attivi non visitati negli ultimi 30 giorni (escludi inattivi dinamici/DB)
        try:
            vis_status_map = _get_client_dynamic_statuses(cur)
            cur.execute("""
                SELECT c.id, c.nome, c.zona, c.telefono, c.giorno_visita_standard, MAX(v.data_visita) as ultima_visita
                FROM clienti c
                LEFT JOIN visite v ON v.cliente_id = c.id AND v.completata IS TRUE
                GROUP BY c.id, c.nome, c.zona, c.telefono, c.giorno_visita_standard
                HAVING MAX(v.data_visita) IS NULL OR MAX(v.data_visita) < CURRENT_DATE - INTERVAL '30 days'
                ORDER BY MAX(v.data_visita) ASC NULLS FIRST
            """)
            clienti_da_visitare = [
                r for r in cur.fetchall()
                if vis_status_map.get(r['id'], 'inattivo') != 'inattivo'
            ][:25]
        except Exception as _e_vis:
            db_conn.rollback()
            cur.execute("SELECT id, nome, zona, telefono, giorno_visita_standard FROM clienti LIMIT 15")
            clienti_da_visitare = cur.fetchall()

    oggi_iso = datetime.today().strftime('%Y-%m-%d')

    return render_template(
        '06_visite/06_visite.html',
        tutti_clienti=tutti_clienti,
        giri_per_giorno=giri_per_giorno,
        giorni_nomi=giorni_nomi,
        clienti_senza_giro=clienti_senza_giro,
        visite_oggi=visite_oggi,
        visite_in_ritardo=visite_in_ritardo,
        clienti_da_visitare=clienti_da_visitare,
        zone_disponibili=zone_disponibili,
        oggi_iso=oggi_iso
    )

@app.route('/api/clienti/assegna_giro_visita', methods=['POST'])
@login_required
def api_assegna_giro_visita():
    data = request.get_json(silent=True) or request.form
    try:
        cliente_id = int(data.get('cliente_id'))
        giorno = data.get('giorno') if data.get('giorno') is not None else data.get('giorno_visita_standard')
        try:
            g_str = str(giorno).strip()
            giorno_val = int(g_str) if g_str not in ('', '0', 'null', 'None') else None
        except Exception:
            giorno_val = None
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 400

    with get_db() as db:
        cur = db.cursor()
        try:
            cur.execute("UPDATE clienti SET giorno_visita_standard = %s WHERE id = %s", (giorno_val, cliente_id))
            db.commit()
            return jsonify({'success': True, 'message': 'Giro visita aggiornato!'})
        except Exception as e:
            db.rollback()
            return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/ordini')
@login_required
def ordini_settimanali():
    tab_arg = (request.args.get('tab') or '').strip().lower()
    if tab_arg in ('pesce', 'scadenze', 'volantino_pesce', 'variazioni'):
        return redirect(url_for('listini_hub', tab=tab_arg))
    oggi = datetime.today().date()
    # Calcola il lunedì della settimana corrente
    lunedi_corrente = oggi - timedelta(days=oggi.weekday())
    domenica_corrente = lunedi_corrente + timedelta(days=6)

    offset = request.args.get('offset', default=0, type=int)
    if offset != 0:
        lunedi_target = lunedi_corrente + timedelta(weeks=offset)
        domenica_target = lunedi_target + timedelta(days=6)
    else:
        lunedi_target = lunedi_corrente
        domenica_target = domenica_corrente

    settimana_num = lunedi_target.isocalendar()[1]
    anno_target = lunedi_target.year

    with get_db() as db_conn:
        cur = db_conn.cursor(cursor_factory=RealDictCursor)
        ord_status_map = _get_client_dynamic_statuses(cur)

        cur.execute("""
            SELECT id, nome, zona, telefono, giorni_consegna_standard, COALESCE(fatturato_totale, 0) as fatturato_totale, stato
            FROM clienti
            ORDER BY nome ASC
        """)
        tutti_clienti_raw = cur.fetchall()

        # Recupera fatturato_settimanale registrato per questa settimana o periodo
        cur.execute("""
            SELECT id, cliente_id, totale, note, data_inizio, data_fine, settimana, anno
            FROM fatturato_settimanale
            WHERE (data_inizio = %s AND data_fine = %s)
               OR (settimana = %s AND anno = %s)
        """, (lunedi_target, domenica_target, settimana_num, anno_target))
        ordini_settimana = {r['cliente_id']: r for r in cur.fetchall()}

        # Escludi clienti inattivi dalle richieste/promemoria ordini (salvo abbiano un ordine in questa settimana)
        tutti_clienti = [
            c for c in tutti_clienti_raw
            if ord_status_map.get(c['id'], 'inattivo') != 'inattivo' or c['id'] in ordini_settimana
        ]

        giorni_nomi = {
            '1': 'Lunedì',
            '2': 'Martedì',
            '3': 'Mercoledì',
            '4': 'Giovedì',
            '5': 'Venerdì',
            '6': 'Sabato',
            '0': 'Domenica'
        }

        ordini_per_giorno = {str(i): [] for i in range(7)}
        clienti_mancanti = []
        clienti_ordinati = []
        totale_confermato = 0.0

        for c in tutti_clienti:
            c_dict = dict(c)
            tel_clean = (c_dict.get('telefono') or '').replace(' ', '').replace('+', '').replace('-', '')
            c_dict['whatsapp_clean'] = tel_clean if tel_clean else ''

            ordine = ordini_settimana.get(c_dict['id'])
            if ordine and float(ordine['totale'] or 0) > 0:
                c_dict['ordinato'] = True
                c_dict['totale_ordine'] = float(ordine['totale'])
                c_dict['note_ordine'] = ordine['note'] or ''
                c_dict['ordine_id'] = ordine['id']
                totale_confermato += c_dict['totale_ordine']
                clienti_ordinati.append(c_dict)
            else:
                c_dict['ordinato'] = False
                c_dict['totale_ordine'] = 0.0
                c_dict['note_ordine'] = ''
                c_dict['ordine_id'] = None

            giorni_str = c_dict.get('giorni_consegna_standard') or ''
            if giorni_str:
                days = [d.strip() for d in giorni_str.split(',') if d.strip()]
                for d in days:
                    day_key = d
                    if d.lower().startswith('lun'): day_key = '1'
                    elif d.lower().startswith('mar'): day_key = '2'
                    elif d.lower().startswith('mer'): day_key = '3'
                    elif d.lower().startswith('gio'): day_key = '4'
                    elif d.lower().startswith('ven'): day_key = '5'
                    elif d.lower().startswith('sab'): day_key = '6'
                    elif d.lower().startswith('dom'): day_key = '0'

                    if day_key in ordini_per_giorno:
                        ordini_per_giorno[day_key].append(c_dict)
                        if not c_dict['ordinato'] and c_dict not in clienti_mancanti:
                            clienti_mancanti.append(c_dict)
            else:
                if c_dict['ordinato']:
                    ordini_per_giorno['1'].append(c_dict)

        tot_ordinati = len(clienti_ordinati)
        tot_mancanti = len(clienti_mancanti)
        percentuale_completata = round((tot_ordinati / (tot_ordinati + tot_mancanti) * 100)) if (tot_ordinati + tot_mancanti) > 0 else 0

    return render_template(
        '01_clienti/07_ordini.html',
        ordini_per_giorno=ordini_per_giorno,
        giorni_nomi=giorni_nomi,
        clienti_mancanti=clienti_mancanti,
        totale_confermato=totale_confermato,
        tot_ordinati=tot_ordinati,
        tot_mancanti=tot_mancanti,
        percentuale_completata=percentuale_completata,
        lunedi_target=lunedi_target,
        domenica_target=domenica_target,
        settimana_num=settimana_num,
        anno_target=anno_target,
        offset_settimane=offset,
        tutti_clienti=[dict(c) for c in tutti_clienti],
        oggi_iso=str(oggi)
    )

@app.route('/api/ordini/registra_rapido', methods=['POST'])
@login_required
def api_ordini_registra_rapido():
    data = request.get_json(silent=True) or request.form
    try:
        cliente_id = int(data.get('cliente_id'))
        totale = float(str(data.get('totale', 0)).replace(',', '.').strip())
        data_inizio_str = data.get('data_inizio')
        data_fine_str = data.get('data_fine')
        note = data.get('note', '').strip()
        data_inizio = datetime.strptime(data_inizio_str, '%Y-%m-%d').date()
        data_fine = datetime.strptime(data_fine_str, '%Y-%m-%d').date()
    except Exception as e:
        return jsonify({'success': False, 'message': f'Parametri non validi: {str(e)}'}), 400

    settimana = data_inizio.isocalendar()[1]
    anno = data_inizio.year
    mese = data_inizio.month

    with get_db() as db:
        cur = db.cursor()
        try:
            cur.execute("""
                SELECT id FROM fatturato_settimanale
                WHERE cliente_id = %s AND data_inizio = %s AND data_fine = %s
            """, (cliente_id, data_inizio, data_fine))
            row = cur.fetchone()
            if row:
                cur.execute("""
                    UPDATE fatturato_settimanale
                    SET totale = %s, note = %s
                    WHERE id = %s
                """, (totale, note, row['id']))
            else:
                cur.execute("""
                    INSERT INTO fatturato_settimanale (cliente_id, data_inizio, data_fine, settimana, mese, anno, totale, note)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """, (cliente_id, data_inizio, data_fine, settimana, mese, anno, totale, note))

            aggiorna_fatturato_totale(cliente_id, cur)
            db.commit()
            return jsonify({'success': True, 'message': 'Ordine registrato con successo!', 'totale': totale})
        except Exception as e:
            db.rollback()
            return jsonify({'success': False, 'message': str(e)}), 500


# ==============================================================================
# API CENTRO OPERATIVO GIORNALIERO: ORDINI PDF/MOBILE, PESCE LOCALE, SCADENZE & VOLANTINO VELOCE
# ==============================================================================
@app.route('/api/ordini/carica_pdf_giornaliero', methods=['POST'])
@login_required
def api_ordini_carica_pdf_giornaliero():
    """
    Riceve uno o più PDF d'ordine giornaliero (o testo incollato da cellulare/WhatsApp/Telegram),
    estrae righe prodotto, cliente e data, aggiorna i prodotti lavorati dal cliente (`lavorato = TRUE`),
    aggiorna il fatturato settimanale/mensile e restituisce i prodotti abituali non ordinati (Upsell).
    """
    from ai_agent import parse_daily_order_pdf_or_text, register_daily_order_in_db, get_db_snapshot

    cliente_id_raw = None
    data_ordine_str = ""
    raw_text = ""
    modalita = "aggiungi"
    totale_manuale = None
    note_extra = ""
    pdf_files = []

    if request.content_type and 'multipart/form-data' in request.content_type:
        cliente_id_raw = request.form.get('cliente_id')
        data_ordine_str = (request.form.get('data_ordine') or '').strip()
        raw_text = (request.form.get('raw_text') or '').strip()
        modalita = (request.form.get('modalita') or 'aggiungi').strip().lower()
        note_extra = (request.form.get('note') or '').strip()
        tot_str = (request.form.get('totale_manuale') or '').replace(',', '.').strip()
        if tot_str:
            try:
                totale_manuale = float(tot_str)
            except ValueError:
                totale_manuale = None
        pdf_files = [f for f in request.files.getlist('pdf_file') if f and f.filename]
    else:
        data = request.get_json(silent=True) or {}
        cliente_id_raw = data.get('cliente_id')
        data_ordine_str = (data.get('data_ordine') or '').strip()
        raw_text = (data.get('raw_text') or '').strip()
        modalita = (data.get('modalita') or 'aggiungi').strip().lower()
        note_extra = (data.get('note') or '').strip()
        if data.get('totale_manuale') not in (None, ''):
            try:
                totale_manuale = float(str(data.get('totale_manuale')).replace(',', '.'))
            except ValueError:
                totale_manuale = None

    snapshot = get_db_snapshot()
    uploads_dir = os.path.join(app.static_folder, 'uploads', 'pdf_settimanali')
    os.makedirs(uploads_dir, exist_ok=True)

    results = []
    if pdf_files:
        for f in pdf_files:
            safe_name = f"giorn_{int(time.time())}_{werkzeug.utils.secure_filename(f.filename)}"
            saved_path = os.path.join(uploads_dir, safe_name)
            f.save(saved_path)
            parsed = parse_daily_order_pdf_or_text(pdf_path=saved_path, raw_text=raw_text, snapshot=snapshot)
            target_cid = int(cliente_id_raw) if (cliente_id_raw and str(cliente_id_raw).isdigit()) else parsed.get("detected_cliente_id")
            if not target_cid:
                return jsonify({
                    "ok": False,
                    "needs_client_selection": True,
                    "parsed_preview": parsed,
                    "error": f"Non sono riuscito a rilevare automaticamente il nome cliente dal file '{f.filename}'. Seleziona il cliente dal menu a tendina e riprova."
                }), 400
            dt_use = data_ordine_str or parsed.get("detected_date") or str(datetime.today().date())
            tot_use = totale_manuale if (totale_manuale is not None and totale_manuale > 0) else parsed.get("totale_ordine")
            reg_res = register_daily_order_in_db(
                cliente_id=target_cid,
                data_ordine_str=dt_use,
                items=parsed.get("items") or [],
                note=note_extra or f"PDF: {f.filename}",
                pdf_filename=safe_name,
                modalita=modalita,
                explicit_totale=tot_use,
            )
            results.append(reg_res)
    else:
        if not raw_text and not (totale_manuale and cliente_id_raw):
            return jsonify({"ok": False, "error": "Carica un file PDF d'ordine oppure incolla il testo dell'ordine."}), 400
        parsed = parse_daily_order_pdf_or_text(pdf_path=None, raw_text=raw_text, snapshot=snapshot)
        target_cid = int(cliente_id_raw) if (cliente_id_raw and str(cliente_id_raw).isdigit()) else parsed.get("detected_cliente_id")
        if not target_cid:
            return jsonify({
                "ok": False,
                "needs_client_selection": True,
                "parsed_preview": parsed,
                "error": "Seleziona il cliente dal menu a tendina oppure scrivi il nome del cliente nel testo dell'ordine."
            }), 400
        dt_use = data_ordine_str or parsed.get("detected_date") or str(datetime.today().date())
        tot_use = totale_manuale if (totale_manuale is not None and totale_manuale > 0) else parsed.get("totale_ordine")
        reg_res = register_daily_order_in_db(
            cliente_id=target_cid,
            data_ordine_str=dt_use,
            items=parsed.get("items") or [],
            note=note_extra or "Ordine giornaliero",
            modalita=modalita,
            explicit_totale=tot_use,
        )
        results.append(reg_res)

    primary = results[-1]
    return jsonify({
        "ok": True,
        "result": primary,
        "all_results": results,
    })


@app.route('/api/offerte/match_pesce_giornaliero', methods=['POST'])
@login_required
def api_offerte_match_pesce_giornaliero():
    """
    Riceve la lista del pesce locale / offerta giornaliera ittico (testo o PDF),
    individua automaticamente i clienti che lavorano quei prodotti e prepara i messaggi WhatsApp.
    """
    from ai_agent import match_daily_fish_list

    raw_text = ""
    items = None
    if request.content_type and 'multipart/form-data' in request.content_type:
        raw_text = (request.form.get('raw_text') or '').strip()
        pdf_f = request.files.get('pdf_file')
        if pdf_f and pdf_f.filename:
            import tempfile
            fd, tmp_p = tempfile.mkstemp(suffix=".pdf")
            os.close(fd)
            try:
                pdf_f.save(tmp_p)
                with pdfplumber.open(tmp_p) as pdf:
                    pdf_txt = "\n".join((pg.extract_text() or "") for pg in pdf.pages)
                raw_text = (pdf_txt + "\n" + raw_text).strip()
            finally:
                if os.path.exists(tmp_p):
                    try:
                        os.remove(tmp_p)
                    except Exception:
                        pass
    else:
        data = request.get_json(silent=True) or {}
        raw_text = (data.get('raw_text') or '').strip()
        items = data.get('items')

    res = match_daily_fish_list(raw_text=raw_text, items=items)
    return jsonify(res), (200 if res.get("ok") else 400)


@app.route('/api/offerte/match_scadenze', methods=['POST'])
@login_required
def api_offerte_match_scadenze():
    """
    Riceve un PDF Scadenze, una lista testuale con quantità e data scadenza, oppure usa le scadenze già caricate in DB.
    Restituisce per ogni cliente i prodotti in scadenza che lavora, il messaggio WhatsApp preimpostato e i dati per il Volantino Veloce.
    """
    from ai_agent import match_scadenze_list

    raw_text = ""
    parsed_items = None
    use_saved = False

    if request.content_type and 'multipart/form-data' in request.content_type:
        raw_text = (request.form.get('raw_text') or '').strip()
        use_saved = str(request.form.get('use_saved_db', '')).lower() in ('1', 'true', 'yes')
        pdf_f = request.files.get('pdf_file')
        if pdf_f and pdf_f.filename:
            import tempfile
            fd, tmp_p = tempfile.mkstemp(suffix=".pdf")
            os.close(fd)
            try:
                pdf_f.save(tmp_p)
                offers = parse_promo_scadenze_from_pdf(tmp_p)
                if not offers:
                    offers = parse_scadenze_from_pdf(tmp_p)
                if not offers:
                    offers = parse_offers_from_pdf(tmp_p)
                if offers:
                    parsed_items = [
                        {
                            "codice": o.get("code") or "",
                            "nome": o.get("name") or "",
                            "prezzo": o.get("price") or 0,
                            "um": o.get("um") or "PZ",
                            "scadenza": o.get("scadenza") or "",
                            "quantita": o.get("quantita") or "Disp.",
                        }
                        for o in offers
                    ]
                else:
                    with pdfplumber.open(tmp_p) as pdf:
                        raw_text = ("\n".join((pg.extract_text() or "") for pg in pdf.pages) + "\n" + raw_text).strip()
            finally:
                if os.path.exists(tmp_p):
                    try:
                        os.remove(tmp_p)
                    except Exception:
                        pass
    else:
        data = request.get_json(silent=True) or {}
        raw_text = (data.get('raw_text') or '').strip()
        parsed_items = data.get('items')
        use_saved = bool(data.get('use_saved_db'))

    res = match_scadenze_list(raw_text=raw_text, items=parsed_items, use_saved_db=use_saved)
    return jsonify(res), (200 if res.get("ok") else 400)


_PLACEHOLDER_PROD_TITLES = {"", "prodotto", "nessun prodotto", "prodotto demo", "prodotto ittico"}


def _is_placeholder_product_title(titolo: str) -> bool:
    return (titolo or "").strip().lower() in _PLACEHOLDER_PROD_TITLES


def _format_img_zoom_str(val, default: str = "1.0") -> str:
    if val is None or str(val).strip() == "":
        return default
    try:
        z = round(max(0.3, min(3.5, float(str(val).replace(",", ".")))), 2)
        return f"{z:.1f}" if abs(z - round(z, 1)) < 1e-6 else f"{z:.2f}"
    except Exception:
        return default


def _parse_img_zoom_pos(zoom=None, pos_x=None, pos_y=None):
    zoom_val = None
    if zoom is not None and str(zoom).strip() != "":
        try:
            zoom_val = round(max(0.3, min(3.5, float(str(zoom).replace(",", ".")))), 2)
        except Exception:
            zoom_val = None

    pos_x_val = None
    if pos_x is not None and str(pos_x).strip() != "":
        try:
            pos_x_val = max(0, min(100, int(round(float(str(pos_x).replace(",", "."))))))
        except Exception:
            pos_x_val = None

    pos_y_val = None
    if pos_y is not None and str(pos_y).strip() != "":
        try:
            pos_y_val = max(0, min(100, int(round(float(str(pos_y).replace(",", "."))))))
        except Exception:
            pos_y_val = None

    return zoom_val, pos_x_val, pos_y_val


def _extract_local_product_img_filename(img_src: str):
    s = (img_src or "").strip()
    if not s:
        return None
    if "/static/uploads/volantino_prodotti/" in s:
        name = s.split("/static/uploads/volantino_prodotti/")[-1].split("?")[0].split("#")[0].strip()
        return name or None
    if not s.startswith(("data:", "http://", "https://")) and "/" not in s:
        return s.split("?")[0].split("#")[0].strip() or None
    return None


def _format_product_img_url(raw_img: str) -> str:
    s = (raw_img or "").strip()
    if not s:
        return ""
    if s.startswith(("http://", "https://", "/", "data:")):
        return s
    return f"/static/uploads/volantino_prodotti/{s}"


def _product_media_row_score(row_dict: dict) -> tuple:
    im = str(row_dict.get("immagine") or "").strip()
    z = row_dict.get("img_zoom")
    has_custom_zoom = 0
    if z is not None:
        try:
            if abs(float(z) - 1.0) > 1e-4:
                has_custom_zoom = 1
        except Exception:
            pass
    px = row_dict.get("img_pos_x")
    py = row_dict.get("img_pos_y")
    has_custom_pos = 1 if (px is not None and int(px) != 50) or (py is not None and int(py) != 50) else 0
    return (1 if im else 0, has_custom_zoom, has_custom_pos, int(row_dict.get("id") or 0))


def _load_product_media_maps(cur) -> dict:
    by_id = {}
    by_code = {}
    by_code_nozero = {}
    by_name = {}
    try:
        cur.execute("""
            SELECT id, codice, nome, immagine, img_zoom, img_pos_x, img_pos_y
            FROM prodotti
            WHERE COALESCE(eliminato, FALSE) = FALSE
        """)
        for rr in cur.fetchall():
            rd = dict(rr) if isinstance(rr, dict) else {
                "id": rr[0], "codice": rr[1], "nome": rr[2],
                "immagine": rr[3], "img_zoom": rr[4], "img_pos_x": rr[5], "img_pos_y": rr[6]
            }
            if rd.get("id") is not None:
                by_id[int(rd["id"])] = rd
            score = _product_media_row_score(rd)
            if rd.get("codice"):
                ck = str(rd["codice"]).strip().upper()
                if ck and (ck not in by_code or score > _product_media_row_score(by_code[ck])):
                    by_code[ck] = rd
                ck_nz = ck.lstrip("0")
                if ck_nz and (ck_nz not in by_code_nozero or score > _product_media_row_score(by_code_nozero[ck_nz])):
                    by_code_nozero[ck_nz] = rd
            if rd.get("nome"):
                nk = str(rd["nome"]).strip().upper()
                if nk and (nk not in by_name or score > _product_media_row_score(by_name[nk])):
                    by_name[nk] = rd
    except Exception:
        pass
    return {
        "by_id": by_id,
        "by_code": by_code,
        "by_code_nozero": by_code_nozero,
        "by_name": by_name,
    }


def _lookup_product_media(maps: dict, prod_id=None, codice: str = "", nome: str = ""):
    if not maps:
        return None
    rd = None
    if prod_id is not None and str(prod_id).strip() != "":
        try:
            rd = maps["by_id"].get(int(prod_id))
        except Exception:
            rd = None
    c_up = (codice or "").strip().upper()
    if c_up:
        rd_c = maps["by_code"].get(c_up) or maps["by_code_nozero"].get(c_up.lstrip("0"))
        if rd_c:
            if not rd or (not rd.get("immagine") and rd_c.get("immagine")):
                rd = rd_c
    n_up = (nome or "").strip().upper()
    if not rd and n_up:
        rd = maps["by_name"].get(n_up)
    if not rd:
        return None
    raw_im = str(rd.get("immagine") or "").strip()
    return {
        "id": rd.get("id"),
        "immagine": raw_im,
        "img_url": _format_product_img_url(raw_im),
        "imageZoom": _format_img_zoom_str(rd.get("img_zoom"), "1.0"),
        "imagePosX": str(int(rd["img_pos_x"])) if rd.get("img_pos_x") is not None else "50",
        "imagePosY": str(int(rd["img_pos_y"])) if rd.get("img_pos_y") is not None else "50",
    }


def _resolve_cell_media_with_db(raw_p: dict, media_match) -> tuple:
    raw_img = str((raw_p or {}).get("immagine") or (raw_p or {}).get("img") or "").strip()
    if not raw_img and media_match:
        img_url = media_match.get("img_url", "")
    else:
        img_url = _format_product_img_url(raw_img)

    def _is_def(v, defaults):
        if v is None:
            return True
        s = str(v).strip()
        return s == "" or s in defaults

    raw_z = (raw_p or {}).get("imageZoom")
    if not _is_def(raw_z, {"1", "1.0", "1.00"}):
        z_str = _format_img_zoom_str(raw_z, "1.0")
    elif media_match and media_match.get("imageZoom"):
        z_str = media_match["imageZoom"]
    else:
        z_str = _format_img_zoom_str(raw_z, "1.0")

    def _pick_pos(raw_v, db_key):
        if not _is_def(raw_v, {"50"}):
            try:
                return str(max(0, min(100, int(round(float(str(raw_v).replace(",", ".")))))))
            except Exception:
                pass
        if media_match and media_match.get(db_key):
            return media_match[db_key]
        return "50"

    return (
        img_url,
        z_str,
        _pick_pos((raw_p or {}).get("imagePosX"), "imagePosX"),
        _pick_pos((raw_p or {}).get("imagePosY"), "imagePosY"),
    )


def _upsert_product_image_meta(
    cur,
    db_conn,
    codice: str = "",
    titolo: str = "",
    image_filename=None,
    img_zoom=None,
    img_pos_x=None,
    img_pos_y=None,
    allow_create: bool = True,
):
    """Salva foto e/o zoom/posizione in `prodotti` per codice normalizzato (SQLite + Postgres)."""
    cod_clean = (codice or "").strip()
    tit_clean = (titolo or "").strip()
    cod_norm = cod_clean.upper()
    cod_no_zero = cod_norm.lstrip("0")

    matched_ids = []
    if cod_norm:
        cur.execute(
            "SELECT id FROM prodotti WHERE UPPER(TRIM(COALESCE(codice, ''))) = %s ORDER BY id ASC",
            (cod_norm,),
        )
        matched_ids = [r["id"] if isinstance(r, dict) else r[0] for r in (cur.fetchall() or [])]
        if not matched_ids and cod_no_zero:
            cur.execute(
                "SELECT id FROM prodotti WHERE LTRIM(UPPER(TRIM(COALESCE(codice, ''))), '0') = %s ORDER BY id ASC",
                (cod_no_zero,),
            )
            matched_ids = [r["id"] if isinstance(r, dict) else r[0] for r in (cur.fetchall() or [])]

    if not matched_ids and not _is_placeholder_product_title(tit_clean):
        cur.execute(
            "SELECT id FROM prodotti WHERE LOWER(TRIM(COALESCE(nome, ''))) = LOWER(TRIM(%s)) ORDER BY id ASC",
            (tit_clean,),
        )
        matched_ids = [r["id"] if isinstance(r, dict) else r[0] for r in (cur.fetchall() or [])]

    saved_prod_id = None
    if matched_ids:
        set_clauses = []
        set_params = []
        if image_filename:
            set_clauses.append("immagine = %s")
            set_params.append(image_filename)
        if img_zoom is not None:
            set_clauses.append("img_zoom = %s")
            set_params.append(img_zoom)
        if img_pos_x is not None:
            set_clauses.append("img_pos_x = %s")
            set_params.append(img_pos_x)
        if img_pos_y is not None:
            set_clauses.append("img_pos_y = %s")
            set_params.append(img_pos_y)

        if set_clauses:
            placeholders = ", ".join(["%s"] * len(matched_ids))
            sql = f"UPDATE prodotti SET {', '.join(set_clauses)} WHERE id IN ({placeholders})"
            cur.execute(sql, tuple(set_params + matched_ids))
        saved_prod_id = matched_ids[0]

    elif allow_create and (cod_clean or not _is_placeholder_product_title(tit_clean)):
        if any(v is not None for v in (image_filename, img_zoom, img_pos_x, img_pos_y)):
            nome_new = tit_clean if not _is_placeholder_product_title(tit_clean) else f"Prodotto {cod_clean}"
            cat_id_new, _ = _resolve_canonical_cat_id_app(db_conn, "", nome_new)
            cur.execute(
                """
                INSERT INTO prodotti (codice, nome, immagine, img_zoom, img_pos_x, img_pos_y, categoria_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    cod_clean or None,
                    nome_new,
                    image_filename or None,
                    img_zoom if img_zoom is not None else 1.0,
                    img_pos_x if img_pos_x is not None else 50,
                    img_pos_y if img_pos_y is not None else 50,
                    cat_id_new,
                ),
            )
            row_ins = cur.fetchone()
            if row_ins:
                saved_prod_id = row_ins["id"] if isinstance(row_ins, dict) else row_ins[0]
            if not saved_prod_id:
                saved_prod_id = getattr(cur, "lastrowid", None)

    if saved_prod_id and cod_norm:
        try:
            cur.execute(
                "UPDATE promo_scadenze_prodotti SET prodotto_id=%s WHERE UPPER(TRIM(COALESCE(codice, ''))) = %s AND prodotto_id IS NULL",
                (saved_prod_id, cod_norm),
            )
        except Exception:
            pass

    return saved_prod_id


def _format_scadenza_quantita_label(quantita_raw) -> str:
    q = str(quantita_raw or "").strip()
    if not q:
        return ""
    q_low = q.lower().strip(". ")
    if q_low in ("disp", "disponibile", "lim", "limitata", "su richiesta"):
        return "Pz disponibili: su richiesta"
    if re.match(r'^\d+(?:[\.,]\d+)?$', q):
        return f"Pz disponibili: {q}"
    if any(tok in q_low for tok in ("pz", "pezz")):
        return f"Pz disponibili: {q}"
    if q_low.startswith(("disp", "pz")):
        return q
    return f"Disponibili: {q}"


def build_scadenze_beta_layout_pages(items: list, preset_data: dict = None) -> list:
    """
    Costruisce le pagine JSON per l'Editor Normale (05_beta_volantino.html) in griglia 4x4 (16 prodotti/pagina),
    mostrando sempre: codice prodotto, nome prodotto, prezzo, data scadenza e pz disponibili.
    """
    if preset_data is None:
        preset_data = {}
        preset_path = os.path.join(app.root_path, 'preset_default.json')
        if os.path.exists(preset_path):
            try:
                with open(preset_path, 'r', encoding='utf-8') as pf:
                    preset_data = json.load(pf)
            except Exception as pex:
                print("Errore lettura preset default in build_scadenze_beta_layout_pages:", pex)

    # Recupero immagini + dimensioni salvate (img_zoom, img_pos_x, img_pos_y) da tabella prodotti
    media_maps = {}
    try:
        with get_db() as conn_img:
            cur_img = conn_img.cursor()
            media_maps = _load_product_media_maps(cur_img)
    except Exception:
        media_maps = {}

    pagine_prodotti = []
    temp_page = []
    for p in (items or []):
        prod_id = p.get("prodotto_id") or p.get("id")
        codice = str(p.get("codice") or p.get("code") or "").strip()
        nome = str(p.get("nome") or p.get("name") or "Prodotto").strip()
        um = str(p.get("um") or "PZ").strip().upper() or "PZ"
        scadenza = str(p.get("scadenza") or "").strip()
        qty_label = _format_scadenza_quantita_label(p.get("quantita") or p.get("qty") or "")

        try:
            prezzo_val = float(str(p.get("prezzo") or p.get("price") or 0).replace(",", "."))
        except Exception:
            prezzo_val = 0.0
        prezzo_str = f"€ {prezzo_val:.2f} / {um}" if prezzo_val > 0 else "–"

        media_match = _lookup_product_media(media_maps, prod_id=prod_id, codice=codice, nome=nome)
        img_url, img_zoom_str, img_pos_x_str, img_pos_y_str = _resolve_cell_media_with_db(p, media_match)
        if not prod_id and media_match and media_match.get("id"):
            prod_id = media_match["id"]

        cell_data = {
            "codice": codice,
            "titolo": nome,
            "descrizione": qty_label,
            "scadenza": scadenza,
            "scadenzaSize": "11",
            "scadenzaY": "-2",
            "prezzo": prezzo_str,
            "img": img_url,
            "imgOriginal": img_url,
            "imgNoBg": img_url,
            "useNoBg": "1",
            "showDesc": "1",
            "priceSize": "20",
            "priceColor": "#e11d48",
            "priceBg": "#ffffff",
            "priceCurrency": "€",
            "priceWeight": "800",
            "priceStyle": "base",
            "layout": "modern-split",
            "titleSize": "13",
            "titleWeight": "700",
            "titleSpacing": "0",
            "titleHeight": "1.18",
            "codeSize": "9",
            "descSize": "10",
            "descItalic": "0",
            "textUpper": "1",
            "fontColor": "#0f172a",
            "borderStyle": "solid",
            "borderColor": "#cbd5e1",
            "radius": "8",
            "bgColor": "#ffffff",
            "bgTransparent": "0",
            "shadow": "1",
            "imageZoom": img_zoom_str,
            "imagePosX": img_pos_x_str,
            "imagePosY": img_pos_y_str,
            "imageRadius": "6",
            "imagePadding": "4",
            "imageAspect": "contain",
            "productId": prod_id,
        }

        if isinstance(preset_data.get('cellStyles'), dict):
            protected_keys = {
                'codice', 'titolo', 'descrizione', 'scadenza', 'prezzo',
                'img', 'imgOriginal', 'imgNoBg', 'productId', 'showDesc',
                'titleSize', 'priceSize', 'codeSize', 'descSize', 'scadenzaSize',
                'imageZoom', 'imagePosX', 'imagePosY'
            }
            for k, v in preset_data['cellStyles'].items():
                if k not in protected_keys:
                    cell_data[k] = v

        temp_page.append(cell_data)
        if len(temp_page) == 16:
            pagine_prodotti.append(temp_page)
            temp_page = []

    if temp_page:
        pagine_prodotti.append(temp_page)
    if not pagine_prodotti:
        pagine_prodotti = [[]]

    default_logo = "https://us-east-1.tixte.net/uploads/leonardogiorgini.tixte.co/logo-pregis-bordo.png"
    g_headerImg = preset_data.get('headerImg') if preset_data.get('headerImg') else default_logo
    g_larghezza = preset_data.get('larghezza', '1250')
    g_altezza = preset_data.get('altezza', '1750')

    layout_pages = []
    for p_idx, cells in enumerate(pagine_prodotti):
        layout_pages.append({
            "cols": 4,
            "rows": 4,
            "gap": 8,
            "larghezza": g_larghezza,
            "altezza": g_altezza,
            "padTop": preset_data.get('padTop', '20'),
            "padBottom": preset_data.get('padBottom', '20'),
            "padSides": preset_data.get('padSides', '20'),
            "headerH": preset_data.get('headerH', '120') if p_idx == 0 else "50",
            "footerH": preset_data.get('footerH', '60'),
            "headerImg": g_headerImg if p_idx == 0 else None,
            "footerImg": None,
            "cells": cells,
            "bgImg": preset_data.get('bgImg', ''),
            "bgWidth": preset_data.get('bgWidth', '100'),
            "bgHeight": preset_data.get('bgHeight', '100'),
            "bgPosX": preset_data.get('bgPosX', '50'),
            "bgPosY": preset_data.get('bgPosY', '50'),
            "cellWidth": "285",
            "cellHeight": "360",
        })

    return layout_pages


def _save_volantino_beta_record(nome_vol: str, layout_pages: list, tipo_vol: str = 'volantino'):
    """Salva un VolantinoBeta (ORM con fallback SQL sicuro per PostgreSQL/SQLite)."""
    layout_str = json.dumps(layout_pages, ensure_ascii=False)
    saved_id = None
    if not app.testing:
        try:
            nuovo_vol = VolantinoBeta(
                nome=nome_vol,
                layout_json=layout_str,
                tipo=tipo_vol
            )
            db.session.add(nuovo_vol)
            db.session.commit()
            return nuovo_vol.id
        except Exception as orm_err:
            db.session.rollback()
            print(f"Fallback SQL salvataggio volantino ({tipo_vol}): {orm_err}")

    with get_db() as conn:
        cur = conn.cursor()
        try:
            cur.execute(
                "INSERT INTO volantino_beta (nome, layout_json, tipo) VALUES (%s, %s, %s) RETURNING id",
                (nome_vol, layout_str, tipo_vol)
            )
        except Exception:
            conn.rollback()
            cur.execute(
                "INSERT INTO volantini_beta (nome, layout_json, tipo) VALUES (%s, %s, %s) RETURNING id",
                (nome_vol, layout_str, tipo_vol)
            )
        row_r = cur.fetchone()
        saved_id = (row_r["id"] if isinstance(row_r, dict) else row_r[0]) if row_r else getattr(cur, "lastrowid", None)
        conn.commit()
    return saved_id


@app.route('/api/offerte/crea_volantino_scadenze_veloce', methods=['POST'])
@login_required
def api_crea_volantino_scadenze_veloce():
    """
    Crea in 1 clic un Volantino Scadenze (di default nell'Editor Normale in griglia 4x4
    con codice prodotto, nome prodotto, prezzo, data scadenza e pz disponibili;
    opzionalmente anche in Volantini 3.0 AI se editor_mode='ai3').
    """
    data = request.get_json(silent=True) or {}
    cliente_nome = (data.get("cliente_nome") or "").strip()
    prodotti_in = data.get("prodotti") or []
    editor_mode = (data.get("editor_mode") or "normale").strip().lower()
    if not prodotti_in:
        return jsonify({"ok": False, "error": "Nessun prodotto selezionato per il volantino scadenze."}), 400

    oggi_str = datetime.now().strftime("%d/%m/%Y")
    nome_vol = f"Promo Scadenze {cliente_nome} - {oggi_str}" if cliente_nome and cliente_nome != "Tutti i Clienti" else f"Volantino Scadenze 4x4 - {oggi_str}"

    if editor_mode != "ai3":
        layout_pages = build_scadenze_beta_layout_pages(prodotti_in)
        saved_id = _save_volantino_beta_record(nome_vol, layout_pages, tipo_vol='promo_scadenza')

        return jsonify({
            "ok": True,
            "volantino_id": saved_id,
            "nome_volantino": nome_vol,
            "editor_mode": "normale",
            "pages_count": len(layout_pages),
            "editor_url": f"/beta-volantino/{saved_id}",
        })

    from volantini_3_ai import build_flyer_3_payload, _ensure_volantini3_table
    titolo = f"OFFERTA LAMPO SCADENZE" + (f" · {cliente_nome.upper()}" if cliente_nome else "")
    sottotitolo = f"Lotti a scadenza ravvicinata e disponibilità limitata · {oggi_str}"

    raw_flyer_items = []
    for p in prodotti_in:
        scad_lbl = str(p.get("scadenza") or "").strip()
        qty_lbl = str(p.get("quantita") or "").strip()
        extra_badges = []
        if scad_lbl:
            extra_badges.append(f"SCAD: {scad_lbl}")
        if qty_lbl:
            extra_badges.append(f"DISP: {qty_lbl}")
        badge_str = " · ".join(extra_badges)
        nome_base = str(p.get("nome") or "Prodotto").strip()
        raw_flyer_items.append({
            "id": p.get("prodotto_id") or p.get("id"),
            "codice": str(p.get("codice") or "").strip(),
            "nome": nome_base,
            "sottotitolo": badge_str,
            "marca": badge_str,
            "prezzo": float(p.get("prezzo") or 0.0),
            "um": str(p.get("um") or "PZ").upper(),
            "immagine": str(p.get("immagine") or "").strip(),
            "scadenza": scad_lbl,
            "quantita": qty_lbl,
        })

    flyer = build_flyer_3_payload(
        raw_products=raw_flyer_items,
        titolo=titolo,
        sottotitolo=sottotitolo,
        validita="FINO A ESAURIMENTO SCORTE",
        stile="sfondo_crema_organico",
        layout_mode="pregis_spontaneo",
        use_openai=False,
    )
    flyer["nome_volantino"] = nome_vol

    for idx_c, card in enumerate(flyer.get("prodotti") or []):
        if idx_c < len(raw_flyer_items):
            src = raw_flyer_items[idx_c]
            if src.get("sottotitolo"):
                card["sottotitolo"] = src["sottotitolo"]
                card["marca"] = src["sottotitolo"]

    saved_id = None
    with get_db() as conn:
        cur = conn.cursor()
        _ensure_volantini3_table(cur)
        cur.execute("""
            INSERT INTO volantini_3_ai (titolo, sottotitolo, stile, layout_mode, dati_json)
            VALUES (%s, %s, %s, %s, %s) RETURNING id
        """, (nome_vol, sottotitolo, flyer["stile"], flyer["layout_mode"], json.dumps(flyer, ensure_ascii=False)))
        r = cur.fetchone()
        saved_id = (r["id"] if isinstance(r, dict) else r[0]) if r else getattr(cur, "lastrowid", None)
        conn.commit()

    return jsonify({
        "ok": True,
        "volantino_id": saved_id,
        "nome_volantino": nome_vol,
        "editor_mode": "ai3",
        "flyer": flyer,
        "editor_url": f"/volantini-3?id={saved_id}",
    })


def build_pesce_beta_layout_pages(items: list, cols: int = 3, rows: int = 3, titolo_header: str = "OFFERTA PESCE FRESCO & ITTICO") -> list:
    """Costruisce le pagine JSON per Volantino Pesce nell'Editor Normale (3x3 o 4x4)."""
    cols = 4 if int(cols or 3) >= 4 else 3
    rows = 4 if int(rows or 3) >= 4 else 3
    per_page = cols * rows

    preset_data = {}
    preset_path = os.path.join(app.root_path, 'preset_default.json')
    if os.path.exists(preset_path):
        try:
            with open(preset_path, 'r', encoding='utf-8') as pf:
                preset_data = json.load(pf)
        except Exception:
            pass

    media_maps = {}
    fish_bg_img = ""
    fish_header_logo = ""
    try:
        with get_db() as conn_img:
            cur_img = conn_img.cursor()
            media_maps = _load_product_media_maps(cur_img)
            try:
                cur_img.execute("SELECT chiave, valore FROM volantini_impostazioni")
                imp_map = {r["chiave"]: r["valore"] for r in cur_img.fetchall()}
                fish_header_logo = imp_map.get("default_header_logo") or ""
                rules = json.loads(imp_map.get("category_rules") or "[]")
                for rl in rules:
                    kw = str(rl.get("keyword") or "").lower()
                    if any(k in kw for k in ("pesce", "ittic")) and rl.get("sfondo_url"):
                        fish_bg_img = rl["sfondo_url"]
                        break
            except Exception:
                try:
                    conn_img.rollback()
                except Exception:
                    pass
    except Exception:
        pass

    pagine_prodotti = []
    temp_page = []
    for p in (items or []):
        prod_id = p.get("prodotto_id") or p.get("id")
        codice = str(p.get("codice") or p.get("code") or "").strip()
        nome = str(p.get("nome") or p.get("name") or "Prodotto Ittico").strip()
        um = str(p.get("um") or "KG").strip().upper() or "KG"
        try:
            prezzo_val = float(str(p.get("prezzo") or p.get("price") or 0).replace(",", "."))
        except Exception:
            prezzo_val = 0.0
        prezzo_str = f"€ {prezzo_val:.2f} / {um}" if prezzo_val > 0 else "Prezzo del giorno"

        media_match = _lookup_product_media(media_maps, prod_id=prod_id, codice=codice, nome=nome)
        img_url, img_zoom_str, img_pos_x_str, img_pos_y_str = _resolve_cell_media_with_db(p, media_match)
        if not prod_id and media_match and media_match.get("id"):
            prod_id = media_match["id"]

        cell_data = {
            "codice": codice,
            "titolo": nome,
            "descrizione": str(p.get("descrizione") or "Pescato fresco / Ittico"),
            "scadenza": "",
            "prezzo": prezzo_str,
            "img": img_url,
            "imgOriginal": img_url,
            "imgNoBg": img_url,
            "useNoBg": "1",
            "showDesc": "1",
            "priceSize": "20" if cols == 4 else "22",
            "priceColor": "#0284c7",
            "priceBg": "#ffffff",
            "priceCurrency": "€",
            "priceWeight": "800",
            "priceStyle": "base",
            "layout": "modern-split",
            "titleSize": "13" if cols == 4 else "15",
            "titleWeight": "700",
            "titleSpacing": "0",
            "titleHeight": "1.18",
            "codeSize": "9",
            "descSize": "10",
            "descItalic": "0",
            "textUpper": "1",
            "fontColor": "#0f172a",
            "borderStyle": "solid",
            "borderColor": "#bae6fd",
            "radius": "10",
            "bgColor": "#ffffff",
            "bgTransparent": "0",
            "shadow": "1",
            "imageZoom": img_zoom_str,
            "imagePosX": img_pos_x_str,
            "imagePosY": img_pos_y_str,
            "imageRadius": "6",
            "imagePadding": "4",
            "imageAspect": "contain",
            "productId": prod_id,
        }
        temp_page.append(cell_data)
        if len(temp_page) == per_page:
            pagine_prodotti.append(temp_page)
            temp_page = []

    if temp_page:
        pagine_prodotti.append(temp_page)
    if not pagine_prodotti:
        pagine_prodotti = [[]]

    default_logo = fish_header_logo or preset_data.get('headerImg') or "https://us-east-1.tixte.net/uploads/leonardogiorgini.tixte.co/logo-pregis-bordo.png"
    g_larghezza = preset_data.get('larghezza', '1250')
    g_altezza = preset_data.get('altezza', '1750')

    layout_pages = []
    for p_idx, cells in enumerate(pagine_prodotti):
        layout_pages.append({
            "cols": cols,
            "rows": rows,
            "gap": 10 if cols == 3 else 8,
            "larghezza": g_larghezza,
            "altezza": g_altezza,
            "padTop": preset_data.get('padTop', '20'),
            "padBottom": preset_data.get('padBottom', '20'),
            "padSides": preset_data.get('padSides', '20'),
            "headerH": preset_data.get('headerH', '120') if p_idx == 0 else "50",
            "footerH": preset_data.get('footerH', '60'),
            "headerImg": default_logo if p_idx == 0 else None,
            "headerTitle": titolo_header if p_idx == 0 else "",
            "footerImg": None,
            "cells": cells,
            "bgImg": fish_bg_img or preset_data.get('bgImg', ''),
            "bgWidth": preset_data.get('bgWidth', '100'),
            "bgHeight": preset_data.get('bgHeight', '100'),
            "bgPosX": preset_data.get('bgPosX', '50'),
            "bgPosY": preset_data.get('bgPosY', '50'),
            "cellWidth": "380" if cols == 3 else "285",
            "cellHeight": "460" if cols == 3 else "360",
        })
    return layout_pages


# ==============================================================================
# SEZIONE DEDICATA LISTINI (PESCE LOCALE, SCADENZE, VOLANTINO PESCE, VARIAZIONI PREZZI)
# ==============================================================================
@app.route('/listini')
@login_required
def listini_hub():
    active_tab = (request.args.get('tab') or 'pesce').strip().lower()
    if active_tab not in ('pesce', 'scadenze', 'volantino_pesce', 'variazioni'):
        active_tab = 'pesce'

    volantini_pesce = []
    prodotti_pesce_catalogo = []
    scadenze_count = 0
    variazioni_storico = []

    fish_species_kw = (
        "pesc", "ittic", "salmone", "spigola", "branzino", "orata", "polpo",
        "calamaro", "gamber", "scamp", "seppia", "tonno", "spada", "merluzzo",
        "baccala", "baccalà", "cozz", "vongol", "mazzancoll", "alice", "alici",
        "acciugh", "rombo", "sogliola", "moscardin", "totano", "astice", "aragosta"
    )

    with get_db() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        for tbl in ("volantino_beta", "volantini_beta"):
            try:
                cur.execute(f"SELECT id, nome, tipo, thumbnail, creato_il, aggiornato_il FROM {tbl} ORDER BY id DESC LIMIT 80")
                for r in cur.fetchall():
                    d = dict(r)
                    t_low = str(d.get("tipo") or "").lower()
                    n_low = str(d.get("nome") or "").lower()
                    if t_low == "promo_pesce" or "pesce" in n_low or "ittic" in n_low:
                        d["creato_il_str"] = str(d.get("creato_il") or "")[:16]
                        volantini_pesce.append(d)
                break
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass

        try:
            cur.execute("""
                SELECT p.id, p.codice, p.nome, p.prezzo, p.immagine, c.nome AS categoria_nome
                FROM prodotti p
                LEFT JOIN categorie c ON c.id = p.categoria_id
                WHERE COALESCE(p.eliminato, FALSE) = FALSE
                ORDER BY p.nome ASC
            """)
            for r in cur.fetchall():
                d = dict(r)
                cat_l = str(d.get("categoria_nome") or "").lower()
                nom_l = str(d.get("nome") or "").lower()
                if "ittic" in cat_l or "pesc" in cat_l or any(kw in nom_l for kw in fish_species_kw):
                    d["is_cat_ittico"] = ("ittic" in cat_l or "pesc" in cat_l)
                    prodotti_pesce_catalogo.append(d)
            prodotti_pesce_catalogo.sort(key=lambda x: (0 if x.get("is_cat_ittico") else 1, str(x.get("nome") or "")))
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass

        try:
            cur.execute("SELECT COUNT(*) AS n FROM promo_scadenze_prodotti")
            rc = cur.fetchone()
            scadenze_count = int((rc["n"] if isinstance(rc, dict) else rc[0]) or 0) if rc else 0
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass

    try:
        from ai_agent import get_latest_price_variation_analyses
        variazioni_storico = get_latest_price_variation_analyses(6)
    except Exception:
        variazioni_storico = []

    return render_template(
        '09_listini/01_listini.html',
        active_tab=active_tab,
        volantini_pesce=volantini_pesce,
        prodotti_pesce_catalogo=prodotti_pesce_catalogo,
        scadenze_count=scadenze_count,
        variazioni_storico=variazioni_storico,
    )


@app.route('/api/listini/variazione_prezzi', methods=['POST'])
@login_required
def api_listini_variazione_prezzi():
    from ai_agent import analyze_price_variations, get_price_variation_by_id, get_latest_price_variation_analyses

    if request.content_type and 'multipart/form-data' in request.content_type:
        raw_text = (request.form.get('raw_text') or '').strip()
        soglia_pct = request.form.get('soglia_pct', 10.0)
        pdf_f = request.files.get('pdf_file')
        if pdf_f and pdf_f.filename:
            fd, tmp_p = tempfile.mkstemp(suffix=".pdf")
            os.close(fd)
            try:
                pdf_f.save(tmp_p)
                res = analyze_price_variations(
                    pdf_path=tmp_p,
                    raw_text=raw_text,
                    soglia_pct=soglia_pct,
                    filename=pdf_f.filename,
                    save_history=True,
                )
            finally:
                if os.path.exists(tmp_p):
                    try:
                        os.remove(tmp_p)
                    except Exception:
                        pass
        else:
            res = analyze_price_variations(raw_text=raw_text, soglia_pct=soglia_pct, filename="Testo Variazioni", save_history=True)
    else:
        data = request.get_json(silent=True) or {}
        if data.get("history_id"):
            hist = get_price_variation_by_id(data["history_id"])
            if not hist:
                return jsonify({"ok": False, "error": "Analisi salvata non trovata."}), 404
            hist["storico"] = get_latest_price_variation_analyses(6)
            return jsonify(hist)
        res = analyze_price_variations(
            raw_text=(data.get("raw_text") or "").strip(),
            items=data.get("items"),
            soglia_pct=data.get("soglia_pct", 10.0),
            filename=(data.get("filename") or "Variazione Prezzi").strip(),
            save_history=True,
        )

    if res.get("ok"):
        res["storico"] = get_latest_price_variation_analyses(6)
        return jsonify(res)
    return jsonify(res), 400


@app.route('/api/listini/crea_volantino_pesce', methods=['POST'])
@login_required
def api_listini_crea_volantino_pesce():
    from ai_agent import extract_products_from_free_text, parse_price_value

    prodotti_in = []
    titolo = ""
    cols, rows = 3, 3
    raw_text = ""

    if request.content_type and 'multipart/form-data' in request.content_type:
        titolo = (request.form.get('titolo') or '').strip()
        grid = (request.form.get('grid') or '3x3').strip().lower()
        raw_text = (request.form.get('raw_text') or '').strip()
        pdf_f = request.files.get('pdf_file')
        if pdf_f and pdf_f.filename:
            fd, tmp_p = tempfile.mkstemp(suffix=".pdf")
            os.close(fd)
            try:
                pdf_f.save(tmp_p)
                ext_items = extract_products_from_pdf_robust(tmp_p) or []
                for it in ext_items:
                    prodotti_in.append({
                        "codice": it.get("codice") or "",
                        "nome": it.get("nome") or "",
                        "prezzo": it.get("prezzo") or 0,
                        "um": it.get("um") or "KG",
                    })
                if not prodotti_in:
                    with pdfplumber.open(tmp_p) as pdf:
                        raw_text = ("\n".join((pg.extract_text() or "") for pg in pdf.pages) + "\n" + raw_text).strip()
            finally:
                if os.path.exists(tmp_p):
                    try:
                        os.remove(tmp_p)
                    except Exception:
                        pass
        if raw_text and not prodotti_in:
            prodotti_in = extract_products_from_free_text(raw_text, [])
    else:
        data = request.get_json(silent=True) or {}
        titolo = (data.get('titolo') or '').strip()
        grid = (data.get('grid') or '3x3').strip().lower()
        raw_text = (data.get('raw_text') or '').strip()
        prodotti_in = list(data.get('prodotti') or [])
        product_ids = [int(pid) for pid in (data.get('product_ids') or []) if str(pid).isdigit()]
        if product_ids:
            with get_db() as conn:
                cur = conn.cursor(cursor_factory=RealDictCursor)
                ph = ",".join(["%s"] * len(product_ids))
                cur.execute(f"SELECT id, codice, nome, prezzo, immagine FROM prodotti WHERE id IN ({ph})", tuple(product_ids))
                for r in cur.fetchall():
                    prodotti_in.append({
                        "prodotto_id": r["id"],
                        "codice": r.get("codice") or "",
                        "nome": r.get("nome") or "",
                        "prezzo": parse_price_value(r.get("prezzo")),
                        "um": "KG",
                        "immagine": r.get("immagine") or "",
                    })
        if raw_text and not prodotti_in:
            prodotti_in = extract_products_from_free_text(raw_text, [])

    if "4" in grid:
        cols, rows = 4, 4

    if not prodotti_in:
        return jsonify({"ok": False, "error": "Inserisci almeno un prodotto ittico o selezionalo dal catalogo per creare il Volantino Pesce."}), 400

    oggi_str = datetime.now().strftime("%d/%m/%Y")
    nome_vol = titolo or f"Volantino Pesce {cols}x{rows} - {oggi_str}"
    layout_pages = build_pesce_beta_layout_pages(prodotti_in, cols=cols, rows=rows, titolo_header=nome_vol.upper())
    saved_id = _save_volantino_beta_record(nome_vol, layout_pages, tipo_vol='promo_pesce')

    return jsonify({
        "ok": True,
        "volantino_id": saved_id,
        "nome_volantino": nome_vol,
        "pages_count": len(layout_pages),
        "editor_url": f"/beta-volantino/{saved_id}",
    })


# Nota: il webhook Telegram avanzato (`/telegram/webhook`) è gestito dal blueprint `telegram_bot.py`

# ============================
# API: Listino Prezzi & Referenze Cliente
# ============================
@app.route('/api/clienti/<int:cliente_id>/listino/salva_prezzo', methods=['POST'])
@login_required
def api_salva_prezzo_listino_cliente(cliente_id):
    data = request.get_json(silent=True) or request.form
    try:
        prodotto_id = int(data.get('prodotto_id'))
        prezzo_attuale = float(str(data.get('prezzo_attuale', 0)).replace('€', '').replace(',', '.').strip())
        prezzo_offerta_raw = data.get('prezzo_offerta')
        prezzo_offerta = float(str(prezzo_offerta_raw).replace('€', '').replace(',', '.').strip()) if prezzo_offerta_raw else None
        potenziale = bool(data.get('potenziale', False))
    except Exception as e:
        return jsonify({'success': False, 'message': f'Dati non validi: {str(e)}'}), 400

    with get_db() as db:
        cur = db.cursor()
        try:
            cur.execute("""
                SELECT id FROM clienti_prodotti
                WHERE (cliente_id = %s OR id_cliente = %s) AND (prodotto_id = %s OR id_prodotto = %s)
            """, (cliente_id, cliente_id, prodotto_id, prodotto_id))
            row = cur.fetchone()
            if row:
                cur.execute("""
                    UPDATE clienti_prodotti
                    SET prezzo_attuale = %s, prezzo_offerta = %s, potenziale = %s, lavorato = TRUE, data_operazione = CURRENT_TIMESTAMP
                    WHERE id = %s
                """, (prezzo_attuale, prezzo_offerta, potenziale, row['id']))
            else:
                cur.execute("""
                    INSERT INTO clienti_prodotti (cliente_id, prodotto_id, prezzo_attuale, prezzo_offerta, potenziale, lavorato, data_operazione)
                    VALUES (%s, %s, %s, %s, %s, TRUE, CURRENT_TIMESTAMP)
                """, (cliente_id, prodotto_id, prezzo_attuale, prezzo_offerta, potenziale))

            db.commit()
            return jsonify({
                'success': True,
                'message': 'Prezzo aggiornato con successo!',
                'prezzo_attuale': round(prezzo_attuale, 2),
                'prezzo_offerta': round(prezzo_offerta, 2) if prezzo_offerta else None
            })
        except Exception as e:
            db.rollback()
            return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/api/clienti/<int:cliente_id>/listino/aggiungi', methods=['POST'])
@login_required
def api_aggiungi_prodotto_listino_cliente(cliente_id):
    data = request.get_json(silent=True) or request.form
    try:
        prodotto_id = int(data.get('prodotto_id'))
        prezzo_attuale = float(str(data.get('prezzo_attuale', 0)).replace('€', '').replace(',', '.').strip())
    except Exception as e:
        return jsonify({'success': False, 'message': f'Dati non validi: {str(e)}'}), 400

    with get_db() as db:
        cur = db.cursor()
        try:
            cur.execute("""
                SELECT id FROM clienti_prodotti
                WHERE (cliente_id = %s OR id_cliente = %s) AND (prodotto_id = %s OR id_prodotto = %s)
            """, (cliente_id, cliente_id, prodotto_id, prodotto_id))
            row = cur.fetchone()
            if row:
                cur.execute("""
                    UPDATE clienti_prodotti
                    SET prezzo_attuale = %s, lavorato = TRUE, data_operazione = CURRENT_TIMESTAMP
                    WHERE id = %s
                """, (prezzo_attuale, row['id']))
            else:
                cur.execute("""
                    INSERT INTO clienti_prodotti (cliente_id, prodotto_id, prezzo_attuale, lavorato, data_operazione)
                    VALUES (%s, %s, %s, TRUE, CURRENT_TIMESTAMP)
                """, (cliente_id, prodotto_id, prezzo_attuale))

            db.commit()
            return jsonify({'success': True, 'message': 'Prodotto aggiunto al listino del cliente!'})
        except Exception as e:
            db.rollback()
            return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/api/clienti/<int:cliente_id>/listino/rimuovi/<int:prodotto_id>', methods=['POST'])
@login_required
def api_rimuovi_prodotto_listino_cliente(cliente_id, prodotto_id):
    with get_db() as db:
        cur = db.cursor()
        try:
            cur.execute("""
                DELETE FROM clienti_prodotti
                WHERE (cliente_id = %s OR id_cliente = %s) AND (prodotto_id = %s OR id_prodotto = %s)
            """, (cliente_id, cliente_id, prodotto_id, prodotto_id))
            db.commit()
            return jsonify({'success': True, 'message': 'Prodotto rimosso dal listino!'})
        except Exception as e:
            db.rollback()
            return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/clienti/<int:cliente_id>/listino/scarica_pdf')
@login_required
def scarica_listino_cliente_pdf(cliente_id):
    with get_db() as db:
        cur = db.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT * FROM clienti WHERE id = %s", (cliente_id,))
        cliente = cur.fetchone()
        if not cliente:
            flash("Cliente non trovato", "danger")
            return redirect(url_for('clienti'))

        cur.execute("""
            SELECT p.id, p.codice, p.nome, COALESCE(c.nome, 'Altro') AS categoria_nome,
                   cp.prezzo_attuale, cp.prezzo_offerta, COALESCE(p.prezzo, 0.0) as prezzo_listino_base,
                   cp.potenziale, cp.lavorato
            FROM clienti_prodotti cp
            JOIN prodotti p ON cp.prodotto_id = p.id
            LEFT JOIN categorie c ON p.categoria_id = c.id
            WHERE (cp.cliente_id = %s OR cp.id_cliente = %s) AND COALESCE(p.eliminato, FALSE) = FALSE
            ORDER BY c.nome, p.nome
        """, (cliente_id, cliente_id))
        prodotti_listino = cur.fetchall()

    pdf = WeeklyOrdersPDF(orientation='P', unit='mm', format='A4')
    pdf.alias_nb_pages()
    pdf.add_page()

    # Intestazione Personalizzata Listino Cliente
    pdf.set_font('helvetica', 'B', 16)
    pdf.set_text_color(30, 41, 59)
    pdf.cell(0, 8, "Listino Prezzi Riservato", ln=True, align='L')
    pdf.set_font('helvetica', 'B', 12)
    pdf.set_text_color(67, 56, 202)
    pdf.cell(0, 6, f"Cliente: {cliente['nome']} (Zona: {cliente.get('zona') or '–'})", ln=True, align='L')
    pdf.set_font('helvetica', 'I', 9)
    pdf.set_text_color(100, 116, 139)
    pdf.cell(0, 6, f"Offerta commerciale personalizzata generata il {datetime.now().strftime('%d/%m/%Y')}", ln=True, align='L')
    pdf.ln(4)

    # Intestazione Tabella
    pdf.set_fill_color(241, 245, 249)
    pdf.set_draw_color(203, 213, 225)
    pdf.set_font('helvetica', 'B', 9)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(28, 8, 'Codice', border=1, fill=True)
    pdf.cell(85, 8, 'Descrizione Prodotto', border=1, fill=True)
    pdf.cell(45, 8, 'Categoria', border=1, fill=True)
    pdf.cell(32, 8, 'Prezzo Riservato', border=1, fill=True, align='R')
    pdf.ln()

    # Righe Tabella
    pdf.set_font('helvetica', '', 9)
    fill = False
    for p in prodotti_listino:
        if pdf.get_y() > 265:
            pdf.add_page()
            pdf.set_font('helvetica', 'B', 9)
            pdf.cell(28, 8, 'Codice', border=1, fill=True)
            pdf.cell(85, 8, 'Descrizione Prodotto', border=1, fill=True)
            pdf.cell(45, 8, 'Categoria', border=1, fill=True)
            pdf.cell(32, 8, 'Prezzo Riservato', border=1, fill=True, align='R')
            pdf.ln()
            pdf.set_font('helvetica', '', 9)

        prezzo_str = f"EUR {float(p['prezzo_attuale'] or 0):.2f}"
        pdf.set_fill_color(248, 250, 252) if fill else pdf.set_fill_color(255, 255, 255)
        pdf.set_text_color(30, 41, 59)
        pdf.cell(28, 7, str(p['codice'] or '–'), border='B', fill=fill)
        nome_prod = str(p['nome'] or '')
        pdf.cell(85, 7, (nome_prod[:42] + '...') if len(nome_prod) > 45 else nome_prod, border='B', fill=fill)
        cat_nome = str(p['categoria_nome'] or '')
        pdf.cell(45, 7, cat_nome[:22], border='B', fill=fill)
        pdf.set_font('helvetica', 'B', 9)
        pdf.set_text_color(5, 150, 105)
        pdf.cell(32, 7, prezzo_str, border='B', fill=fill, align='R')
        pdf.set_font('helvetica', '', 9)
        pdf.ln()
        fill = not fill

    if not prodotti_listino:
        pdf.cell(0, 15, "Nessun prodotto attualmente assegnato al listino del cliente.", border=1, align='C')

    pdf_output = pdf.output(dest='S')
    if isinstance(pdf_output, str):
        pdf_bytes = pdf_output.encode('latin1')
    else:
        pdf_bytes = bytes(pdf_output)

    clean_name = "".join(c for c in cliente['nome'] if c.isalnum() or c in (' ', '_', '-')).strip().replace(' ', '_')
    filename = f"Listino_{clean_name}_{datetime.now().strftime('%Y%m%d')}.pdf"

    return Response(
        pdf_bytes,
        mimetype='application/pdf',
        headers={'Content-Disposition': f'attachment; filename="{filename}"'}
    )


try:
    from fpdf import FPDF
except ImportError:
    try:
        from fpdf2 import FPDF
    except ImportError:
        FPDF = object

class WeeklyOrdersPDF(FPDF):
    def header(self):
        self.set_font('helvetica', 'B', 15)
        self.set_text_color(16, 185, 129)  # Emerald Horeca
        self.cell(0, 10, 'Horeca Suite - Programma Scarichi Settimanali', ln=True, align='L')
        self.set_font('helvetica', 'I', 9)
        self.set_text_color(100, 100, 100)
        self.cell(0, 5, f'Generato il {datetime.now().strftime("%d/%m/%Y alle %H:%M")}', ln=True, align='L')
        self.ln(5)

    def footer(self):
        self.set_y(-15)
        self.set_font('helvetica', 'I', 8)
        self.set_text_color(150, 150, 150)
        self.cell(0, 10, f'Pagina {self.page_no()}/{{nb}}', align='C')

@app.route('/ordini/download_pdf')
@login_required
def download_ordini_pdf():
    with get_db() as db_conn:
        cur = db_conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT id, nome, zona, giorni_consegna_standard FROM clienti WHERE giorni_consegna_standard IS NOT NULL AND giorni_consegna_standard != ''")
        clienti = cur.fetchall()
        
    ordini_per_giorno = {str(i): [] for i in range(7)}
    for c in clienti:
        days = c['giorni_consegna_standard'].split(',')
        for d in days:
            d = d.strip()
            if d in ordini_per_giorno:
                ordini_per_giorno[d].append(c)

    for k in ordini_per_giorno:
        ordini_per_giorno[k].sort(key=lambda x: (x['zona'] or '', x['nome']))

    pdf = WeeklyOrdersPDF(orientation='L', unit='mm', format='A4')
    pdf.alias_nb_pages()
    pdf.add_page()
    
    giorni_nomi = {
        '1': 'Lunedì',
        '2': 'Martedì',
        '3': 'Mercoledì',
        '4': 'Giovedì',
        '5': 'Venerdì',
        '6': 'Sabato',
        '0': 'Domenica'
    }
    
    col_width = 38
    margin_left = 10
    top_y = pdf.get_y()
    
    pdf.set_font('helvetica', 'B', 10)
    giorni_keys = ['1', '2', '3', '4', '5', '6', '0']
    
    for idx, gk in enumerate(giorni_keys):
        x = margin_left + (idx * col_width)
        pdf.set_xy(x, top_y)
        pdf.set_fill_color(240, 240, 240)
        pdf.set_draw_color(200, 200, 200)
        pdf.cell(col_width, 8, giorni_nomi[gk], border=1, ln=0, align='C', fill=True)
    
    max_clients = max(len(ordini_per_giorno[gk]) for gk in giorni_keys) if ordini_per_giorno else 0
    
    current_y = top_y + 8
    pdf.set_font('helvetica', '', 7.5)
    
    for row_idx in range(max_clients):
        if current_y > 180:
            pdf.add_page()
            top_y = pdf.get_y()
            pdf.set_font('helvetica', 'B', 10)
            for idx, gk in enumerate(giorni_keys):
                x = margin_left + (idx * col_width)
                pdf.set_xy(x, top_y)
                pdf.set_fill_color(240, 240, 240)
                pdf.cell(col_width, 8, giorni_nomi[gk], border=1, ln=0, align='C', fill=True)
            current_y = top_y + 8
            pdf.set_font('helvetica', '', 7.5)

        row_height = 12
        
        for idx, gk in enumerate(giorni_keys):
            x = margin_left + (idx * col_width)
            pdf.set_xy(x, current_y)
            
            day_clients = ordini_per_giorno[gk]
            if row_idx < len(day_clients):
                c = day_clients[row_idx]
                nome_c = c['nome']
                zona_c = c['zona'] or '–'
                
                if len(nome_c) > 22:
                    nome_c = nome_c[:20] + "..."
                if len(zona_c) > 22:
                    zona_c = zona_c[:20] + "..."
                
                pdf.set_fill_color(255, 255, 255)
                pdf.rect(x, current_y, col_width, row_height, style='DF')
                
                pdf.set_xy(x + 2, current_y + 1.5)
                pdf.set_font('helvetica', 'B', 7.5)
                pdf.set_text_color(50, 50, 50)
                pdf.cell(col_width - 4, 4, nome_c, ln=True)
                
                pdf.set_xy(x + 2, current_y + 6)
                pdf.set_font('helvetica', '', 6.5)
                pdf.set_text_color(120, 120, 120)
                pdf.cell(col_width - 4, 3, f'({zona_c})', ln=True)
            else:
                pdf.set_fill_color(250, 250, 250)
                pdf.rect(x, current_y, col_width, row_height, style='DF')
                
        current_y += row_height

    from flask import make_response
    response = make_response(bytes(pdf.output()))
    response.headers['Content-Type'] = 'application/pdf'
    response.headers['Content-Disposition'] = 'attachment; filename=programma_scarichi_settimanali.pdf'
    return response


# ==============================================================================
# PROGRAMMA VISITE & GIRI PDF EXPORT
# ==============================================================================

def clean_pdf_text(text):
    if text is None:
        return ''
    s = str(text)
    replacements = {
        '€': 'EUR',
        '’': "'",
        '‘': "'",
        '“': '"',
        '”': '"',
        '–': '-',
        '—': '-',
        '…': '...',
        '•': '-',
        '°': 'o'
    }
    for k, v in replacements.items():
        s = s.replace(k, v)
    return s.encode('latin-1', 'replace').decode('latin-1')

class VisiteProgrammaPDF(FPDF):
    def __init__(self, titolo="Programma Visite Commerciali", sottotitolo="", orientation='P', unit='mm', format='A4'):
        super().__init__(orientation=orientation, unit=unit, format=format)
        self.titolo = clean_pdf_text(titolo)
        self.sottotitolo = clean_pdf_text(sottotitolo)

    def header(self):
        self.set_font('helvetica', 'B', 14)
        self.set_text_color(16, 185, 129)  # Emerald Horeca
        self.cell(0, 8, self.titolo, ln=True, align='L')
        if self.sottotitolo:
            self.set_font('helvetica', 'B', 9.5)
            self.set_text_color(51, 65, 85)
            self.cell(0, 5, self.sottotitolo, ln=True, align='L')
        self.set_font('helvetica', 'I', 8)
        self.set_text_color(100, 116, 139)
        self.cell(0, 5, f'Generato il {datetime.now().strftime("%d/%m/%Y alle %H:%M")} | Horeca Suite Gestionale', ln=True, align='L')
        self.set_draw_color(203, 213, 225)
        self.line(10, self.get_y() + 2, 200, self.get_y() + 2)
        self.ln(5)

    def footer(self):
        self.set_y(-12)
        self.set_font('helvetica', 'I', 8)
        self.set_text_color(148, 163, 184)
        self.cell(0, 8, f'Pagina {self.page_no()}/{{nb}} - Documento Operativo Visite Commerciali Horeca', align='C')

def draw_visite_table_header(pdf):
    pdf.set_fill_color(16, 185, 129)
    pdf.set_text_color(255, 255, 255)
    pdf.set_font('helvetica', 'B', 8.5)
    pdf.set_draw_color(203, 213, 225)
    pdf.cell(8, 7, '#', border=1, fill=True, align='C')
    pdf.cell(14, 7, 'Ora', border=1, fill=True, align='C')
    pdf.cell(56, 7, 'Cliente', border=1, fill=True, align='L')
    pdf.cell(40, 7, 'Zona / Indirizzo', border=1, fill=True, align='L')
    pdf.cell(32, 7, 'Telefono', border=1, fill=True, align='L')
    pdf.cell(40, 7, 'Esito / Note / Ordine', border=1, fill=True, align='L')
    pdf.ln()

def draw_visite_row(pdf, idx, ora, nome, zona, tel, note_esito, fill):
    if pdf.get_y() > 265:
        pdf.add_page()
        draw_visite_table_header(pdf)

    if fill:
        pdf.set_fill_color(248, 250, 252)
    else:
        pdf.set_fill_color(255, 255, 255)

    pdf.set_text_color(30, 41, 59)
    pdf.set_draw_color(226, 232, 240)

    # # stop
    pdf.set_font('helvetica', 'B', 8)
    pdf.cell(8, 8, str(idx), border=1, fill=fill, align='C')

    # Ora
    pdf.set_font('helvetica', 'B', 8)
    pdf.cell(14, 8, clean_pdf_text(ora or '--:--'), border=1, fill=fill, align='C')

    # Nome
    pdf.set_font('helvetica', 'B', 8.5)
    clean_nome = clean_pdf_text(nome)
    if len(clean_nome) > 30:
        clean_nome = clean_nome[:28] + '..'
    pdf.cell(56, 8, clean_nome, border=1, fill=fill, align='L')

    # Zona
    pdf.set_font('helvetica', '', 8)
    clean_zona = clean_pdf_text(zona or 'N/D')
    if len(clean_zona) > 22:
        clean_zona = clean_zona[:20] + '..'
    pdf.cell(40, 8, clean_zona, border=1, fill=fill, align='L')

    # Telefono
    pdf.set_font('helvetica', '', 7.5)
    clean_tel = clean_pdf_text(tel or '-')
    if len(clean_tel) > 17:
        clean_tel = clean_tel[:15] + '..'
    pdf.cell(32, 8, clean_tel, border=1, fill=fill, align='L')

    # Esito / Checkbox / Note
    pdf.set_font('helvetica', '', 7)
    pdf.set_text_color(100, 116, 139)
    clean_note = clean_pdf_text(note_esito or '[ ] Fatta  [ ] Ord: EUR ___')
    if len(clean_note) > 24:
        clean_note = clean_note[:22] + '..'
    pdf.cell(40, 8, clean_note, border=1, fill=fill, align='L')
    pdf.ln()

@app.route('/visite/programma_pdf')
@login_required
def visite_programma_pdf():
    giorno_param = request.args.get('giorno', default='tutti').strip()
    data_param = request.args.get('data', default='').strip()
    zona_param = request.args.get('zona', default='').strip()

    giorni_nomi = {
        1: 'Lunedì', 2: 'Martedì', 3: 'Mercoledì', 4: 'Giovedì', 5: 'Venerdì', 6: 'Sabato',
        '1': 'Lunedì', '2': 'Martedì', '3': 'Mercoledì', '4': 'Giovedì', '5': 'Venerdì', '6': 'Sabato'
    }

    with get_db() as db_conn:
        cur = db_conn.cursor(cursor_factory=RealDictCursor)

        if data_param:
            # Mode 1: Agenda per specifica data
            try:
                target_date = datetime.strptime(data_param, '%Y-%m-%d').date()
            except Exception:
                target_date = datetime.today().date()
                data_param = target_date.strftime('%Y-%m-%d')

            weekday_val = (target_date.weekday() + 1)
            if weekday_val > 6:
                weekday_val = 0

            cur.execute("""
                SELECT v.id, v.cliente_id, v.ora_visita, v.completata, v.note,
                       c.nome as cliente_nome, c.zona, c.telefono
                FROM visite v
                JOIN clienti c ON v.cliente_id = c.id
                WHERE v.data_visita = %s
                ORDER BY v.ora_visita ASC NULLS LAST, c.nome ASC
            """, (target_date,))
            visite_giorno = cur.fetchall()
            real_client_ids = {r['cliente_id'] for r in visite_giorno}

            cur.execute("""
                SELECT id as cliente_id, nome as cliente_nome, zona, telefono, ora_visita_standard as ora_visita
                FROM clienti
                WHERE giorno_visita_standard = %s
                ORDER BY ora_visita_standard ASC NULLS LAST, nome ASC
            """, (weekday_val,))
            giro_clients = cur.fetchall()

            all_items = list(visite_giorno)
            for gc in giro_clients:
                if gc['cliente_id'] not in real_client_ids:
                    all_items.append({
                        'cliente_id': gc['cliente_id'],
                        'cliente_nome': gc['cliente_nome'],
                        'zona': gc['zona'],
                        'telefono': gc['telefono'],
                        'ora_visita': gc['ora_visita'],
                        'note': 'Giro programmato del giorno',
                        'completata': False
                    })

            if zona_param:
                all_items = [it for it in all_items if (it.get('zona') or '').lower() == zona_param.lower()]

            all_items.sort(key=lambda x: (str(x.get('ora_visita') or '99:99')[:5], (x.get('cliente_nome') or '').lower()))

            giorno_sett = giorni_nomi.get(weekday_val, 'Giorno')
            data_formatted = target_date.strftime('%d/%m/%Y')
            titolo = "Horeca Suite - Programma Visite del Giorno"
            sottotitolo = f"Data: {data_formatted} ({giorno_sett}) | Totale: {len(all_items)} passaggi"

            pdf = VisiteProgrammaPDF(titolo=titolo, sottotitolo=sottotitolo)
            pdf.alias_nb_pages()
            pdf.add_page()
            draw_visite_table_header(pdf)

            fill = False
            for idx, item in enumerate(all_items, start=1):
                note_box = "[X] Completata" if item.get('completata') else (item.get('note') or '[ ] OK  [ ] Ordine: EUR ___')
                draw_visite_row(
                    pdf,
                    idx,
                    item.get('ora_visita'),
                    item.get('cliente_nome'),
                    item.get('zona'),
                    item.get('telefono'),
                    note_box,
                    fill
                )
                fill = not fill

            if not all_items:
                pdf.ln(5)
                pdf.set_font('helvetica', 'I', 10)
                pdf.set_text_color(100, 116, 139)
                pdf.cell(0, 10, 'Nessun passaggio o visita programmata per questa data.', border=1, align='C')

            filename = f"Programma_Visite_{data_param}.pdf"

        elif giorno_param in ('1', '2', '3', '4', '5', '6'):
            # Mode 2: Scheda itinerario singolo giorno
            day_int = int(giorno_param)
            day_name = giorni_nomi.get(day_int, f'Giorno {day_int}')

            cur.execute("""
                SELECT id, nome, zona, telefono, ora_visita_standard
                FROM clienti
                WHERE giorno_visita_standard = %s
                ORDER BY ora_visita_standard ASC NULLS LAST, nome ASC
            """, (day_int,))
            clienti_giro = cur.fetchall()

            if zona_param:
                clienti_giro = [c for c in clienti_giro if (c.get('zona') or '').lower() == zona_param.lower()]

            titolo = f"Horeca Suite - Giro Settimanale {day_name}"
            sottotitolo = f"Itinerario Commerciale Programmato | Totale: {len(clienti_giro)} clienti"

            pdf = VisiteProgrammaPDF(titolo=titolo, sottotitolo=sottotitolo)
            pdf.alias_nb_pages()
            pdf.add_page()
            draw_visite_table_header(pdf)

            fill = False
            for idx, c in enumerate(clienti_giro, start=1):
                draw_visite_row(
                    pdf,
                    idx,
                    c.get('ora_visita_standard'),
                    c.get('nome'),
                    c.get('zona'),
                    c.get('telefono'),
                    '[ ] Fatta  [ ] Ord: EUR ___',
                    fill
                )
                fill = not fill

            if not clienti_giro:
                pdf.ln(5)
                pdf.set_font('helvetica', 'I', 10)
                pdf.set_text_color(100, 116, 139)
                pdf.cell(0, 10, f'Nessun cliente assegnato al giro di {day_name}.', border=1, align='C')

            filename = f"Giro_{day_name}_{datetime.now().strftime('%Y%m%d')}.pdf"

        else:
            # Mode 3: Programma completo settimanale Lunedì - Sabato
            cur.execute("""
                SELECT id, nome, zona, telefono, giorno_visita_standard, ora_visita_standard
                FROM clienti
                WHERE giorno_visita_standard IN (1, 2, 3, 4, 5, 6)
                ORDER BY giorno_visita_standard ASC, ora_visita_standard ASC NULLS LAST, nome ASC
            """)
            tutti = cur.fetchall()

            if zona_param:
                tutti = [c for c in tutti if (c.get('zona') or '').lower() == zona_param.lower()]

            by_day = {i: [] for i in range(1, 7)}
            for c in tutti:
                g_val = c.get('giorno_visita_standard')
                if g_val in by_day:
                    by_day[g_val].append(c)

            tot_clienti = len(tutti)
            titolo = "Horeca Suite - Programma Giri Settimanali Completo"
            sottotitolo = f"Pianificazione Commerciale Lunedì - Sabato | Totale: {tot_clienti} clienti"

            pdf = VisiteProgrammaPDF(titolo=titolo, sottotitolo=sottotitolo)
            pdf.alias_nb_pages()
            pdf.add_page()

            for day_int in range(1, 7):
                day_name = giorni_nomi[day_int]
                day_list = by_day[day_int]

                if pdf.get_y() > 230:
                    pdf.add_page()

                # Sezione giorno
                pdf.set_font('helvetica', 'B', 10.5)
                pdf.set_fill_color(241, 245, 249)
                pdf.set_text_color(15, 23, 42)
                pdf.set_draw_color(203, 213, 225)
                pdf.cell(0, 8, f"  GIRO {day_name.upper()} ({len(day_list)} clienti in itinerario)", border=1, ln=True, fill=True)
                pdf.ln(1)

                draw_visite_table_header(pdf)

                if day_list:
                    fill = False
                    for idx, c in enumerate(day_list, start=1):
                        draw_visite_row(
                            pdf,
                            idx,
                            c.get('ora_visita_standard'),
                            c.get('nome'),
                            c.get('zona'),
                            c.get('telefono'),
                            '[ ] Fatta  [ ] Ord: EUR ___',
                            fill
                        )
                        fill = not fill
                else:
                    pdf.set_font('helvetica', 'I', 8.5)
                    pdf.set_text_color(148, 163, 184)
                    pdf.cell(0, 6, "Nessun cliente assegnato per questo giorno.", border='B', ln=True, align='C')

                pdf.ln(4)

            filename = f"Programma_Giri_Settimanali_Horeca_{datetime.now().strftime('%Y%m%d')}.pdf"

    pdf_output = pdf.output(dest='S')
    if isinstance(pdf_output, str):
        pdf_bytes = pdf_output.encode('latin1')
    else:
        pdf_bytes = bytes(pdf_output)

    return Response(
        pdf_bytes,
        mimetype='application/pdf',
        headers={'Content-Disposition': f'attachment; filename="{filename}"'}
    )


# ==============================================================================
# VISITE & GIRI API OPERATIVE
# ==============================================================================

@app.route('/api/visite/giorno')
@login_required
def api_visite_giorno():
    date_str = request.args.get('date') or datetime.today().strftime('%Y-%m-%d')
    try:
        target_date = datetime.strptime(date_str, '%Y-%m-%d').date()
    except Exception:
        target_date = datetime.today().date()
        date_str = target_date.strftime('%Y-%m-%d')

    weekday_val = (target_date.weekday() + 1)
    if weekday_val > 6:
        weekday_val = 0

    with get_db() as db_conn:
        cur = db_conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("""
            SELECT v.id, v.cliente_id, v.data_visita, v.ora_visita, v.completata, v.note,
                   c.nome as cliente_nome, c.zona, c.telefono
            FROM visite v
            JOIN clienti c ON v.cliente_id = c.id
            WHERE v.data_visita = %s
            ORDER BY v.ora_visita ASC NULLS LAST, c.nome ASC
        """, (target_date,))
        real_visite = cur.fetchall()

        real_client_ids = {r['cliente_id'] for r in real_visite}

        visite_list = []
        for rv in real_visite:
            raw_phone = rv.get('telefono') or ''
            phone_clean = ''.join(ch for ch in str(raw_phone) if ch.isdigit())
            ora_val = rv.get('ora_visita')
            ora_str = str(ora_val)[:5] if ora_val else ''
            visite_list.append({
                'id': rv['id'],
                'cliente_id': rv['cliente_id'],
                'cliente_nome': rv['cliente_nome'],
                'zona': rv['zona'] or 'Zona non def.',
                'telefono': rv['telefono'],
                'phone_normalized': phone_clean,
                'ora_visita': ora_str,
                'note': rv['note'] or '',
                'completata': bool(rv['completata']),
                'tipo': 'real'
            })

        # Clienti ricorrenti del giro di questo giorno della settimana
        cur.execute("""
            SELECT id, nome, zona, telefono, ora_visita_standard
            FROM clienti
            WHERE giorno_visita_standard = %s
            ORDER BY ora_visita_standard ASC NULLS LAST, nome ASC
        """, (weekday_val,))
        giro_clienti = cur.fetchall()

        for gc in giro_clienti:
            if gc['id'] not in real_client_ids:
                raw_phone = gc.get('telefono') or ''
                phone_clean = ''.join(ch for ch in str(raw_phone) if ch.isdigit())
                ora_std = gc.get('ora_visita_standard')
                ora_std_str = str(ora_std)[:5] if ora_std else ''
                visite_list.append({
                    'id': f"giro_{gc['id']}",
                    'cliente_id': gc['id'],
                    'cliente_nome': gc['nome'],
                    'zona': gc['zona'] or 'Zona non def.',
                    'telefono': gc.get('telefono'),
                    'phone_normalized': phone_clean,
                    'ora_visita': ora_std_str,
                    'note': 'Giro programmato del giorno',
                    'completata': False,
                    'tipo': 'giro'
                })

        visite_list.sort(key=lambda x: (str(x['ora_visita'] or '99:99')[:5], (x['cliente_nome'] or '').lower()))

    return jsonify({'success': True, 'date': date_str, 'visite': visite_list})


@app.route('/api/visite/elimina/<int:id>', methods=['POST'])
@login_required
def api_visite_elimina(id):
    with get_db() as db:
        cur = db.cursor()
        try:
            cur.execute("DELETE FROM visite WHERE id = %s", (id,))
            db.commit()
            return jsonify({'success': True, 'message': 'Visita eliminata'})
        except Exception as e:
            db.rollback()
            return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/api/clienti/aggiorna_orario_giro', methods=['POST'])
@login_required
def api_clienti_aggiorna_orario_giro():
    data = request.get_json(silent=True) or request.form
    try:
        cliente_id = int(data.get('cliente_id'))
        ora = data.get('ora_visita_standard')
        giorno = data.get('giorno_visita_standard')
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 400

    with get_db() as db:
        cur = db.cursor()
        try:
            if giorno is not None:
                try:
                    g_val = int(str(giorno).strip()) if str(giorno).strip() not in ('', '0', 'null', 'None') else None
                except Exception:
                    g_val = None
                cur.execute("UPDATE clienti SET ora_visita_standard = %s, giorno_visita_standard = %s WHERE id = %s", (ora or None, g_val, cliente_id))
            else:
                cur.execute("UPDATE clienti SET ora_visita_standard = %s WHERE id = %s", (ora or None, cliente_id))
            db.commit()
            return jsonify({'success': True, 'message': 'Orario aggiornato con successo!'})
        except Exception as e:
            db.rollback()
            return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/api/visite/registra_esito_rapido', methods=['POST'])
@login_required
def api_visite_registra_esito_rapido():
    data = request.get_json(silent=True) or request.form
    try:
        cliente_id = int(data.get('cliente_id'))
        data_visita = data.get('data_visita') or datetime.today().strftime('%Y-%m-%d')
        ora_visita = data.get('ora_visita') or datetime.now().strftime('%H:%M')
        esito = data.get('esito') or 'Visita effettuata'
        note_libere = (data.get('note') or '').strip()
        totale_ordine = data.get('totale_ordine') or None

        completata = (esito not in ('Cliente chiuso/assente', 'Da ricontattare'))

        parti_nota = [f"[{esito}]"]
        if note_libere:
            parti_nota.append(note_libere)
        if totale_ordine:
            try:
                tot_val = float(str(totale_ordine).replace(',', '.'))
                parti_nota.append(f"Ordine: €{tot_val:.2f}")
            except Exception:
                parti_nota.append(f"Ordine: €{totale_ordine}")
        nota_finale = " - ".join(parti_nota)
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 400

    with get_db() as db:
        cur = db.cursor()
        try:
            cur.execute("""
                INSERT INTO visite (cliente_id, data_visita, ora_visita, completata, note)
                VALUES (%s, %s, %s, %s, %s)
            """, (cliente_id, data_visita, ora_visita, completata, nota_finale))
            db.commit()
            return jsonify({'success': True, 'message': 'Esito visita registrato!'})
        except Exception as e:
            db.rollback()
            return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/api/visite/save', methods=['POST'])
@login_required
def api_visite_save():
    cliente_id = request.form.get('cliente_id')
    data_visita = request.form.get('data_visita')
    ora_visita = request.form.get('ora_visita') or None
    note = request.form.get('note')
    with get_db() as db_conn:
        cur = db_conn.cursor()
        cur.execute('''
            INSERT INTO visite (cliente_id, data_visita, ora_visita, note)
            VALUES (%s, %s, %s, %s)
        ''', (cliente_id, data_visita, ora_visita, note))
        db_conn.commit()
    flash("Appuntamento salvato.", "success")
    return redirect(url_for('visite_clienti'))

@app.route('/api/visite/detail/<int:id>')
@login_required
def api_visite_detail(id):
    with get_db() as db_conn:
        cur = db_conn.cursor(cursor_factory=RealDictCursor)
        cur.execute('''
            SELECT v.*, c.nome as cliente_nome, c.zona 
            FROM visite v 
            JOIN clienti c ON v.cliente_id = c.id 
            WHERE v.id = %s
        ''', (id,))
        v = cur.fetchone()
    if not v: return "Visita non trovata", 404
    html = f'''
        <div class="modal-header border-0 p-4 pb-0">
            <h5 class="modal-title fw-bold">Dettaglio Visita</h5>
            <button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Close"></button>
        </div>
        <div class="modal-body p-4">
            <h6 class="text-primary fw-bold mb-1">{v['cliente_nome']}</h6>
            <p class="text-muted small mb-3">{v['zona']}</p>
            <div class="mb-3">
                <span class="badge {'bg-success' if v['completata'] else 'bg-primary'} mb-2">
                    {'Completata' if v['completata'] else 'In programma'}
                </span>
                <p class="mb-0"><strong>Note:</strong> {v['note'] or 'Nessuna nota'}</p>
            </div>
        </div>
    '''
    return html

@app.route('/api/visite/move', methods=['POST'])
@login_required
def api_visite_move():
    data = request.json
    with get_db() as db_conn:
        cur = db_conn.cursor()
        cur.execute("UPDATE visite SET data_visita = %s, ora_visita = %s WHERE id = %s", (data['new_date'], data['new_time'], data['id']))
        db_conn.commit()
    return jsonify({"status": "ok"})

# ============================
# DISMISS NOTIFICHE AND OTHERS
# ============================
# ROUTE: dismiss_notifica
# ============================
@app.route("/api/notifiche/dismiss", methods=["POST"])
@login_required
def dismiss_notifica():
    id_notifica = request.form.get("id")
    if id_notifica:
        from flask import session
        if 'dismissed_notifiche' not in session:
            session['dismissed_notifiche'] = []
        if id_notifica not in session['dismissed_notifiche']:
            session['dismissed_notifiche'].append(id_notifica)
            session.modified = True
    return jsonify(success=True)
from collections import defaultdict
from datetime import datetime
# ============================
# GESTIONE PRODOTTI CLIENTI (PANNELLO RAPIDO)
# ============================

# ============================
# ROUTE: gestione_prodotti_clienti
# ============================
@app.route('/clienti/gestione_prodotti')
@login_required
def gestione_prodotti_clienti():
    from datetime import datetime
    oggi = datetime.now()
    with get_db() as db:
        cur = db.cursor()
        cur.execute("""
            SELECT id, nome, zona
            FROM clienti
            ORDER BY nome
        """)
        rows = cur.fetchall()
        
        clienti = []
        for r in rows:
            cid = r['id']
            # Max date
            cur.execute("SELECT MAX(data_operazione) AS max_d FROM clienti_prodotti WHERE cliente_id = %s", (cid,))
            res_d = cur.fetchone()
            last_date = res_d['max_d'] if res_d else None
            
            # Lavorati
            cur.execute("SELECT COUNT(*) AS c FROM clienti_prodotti WHERE cliente_id=%s AND lavorato=TRUE", (cid,))
            res_lav = cur.fetchone()
            count_lav = res_lav['c'] if res_lav else 0
            
            # Ex-lavorati
            cur.execute("SELECT COUNT(*) AS c FROM clienti_prodotti WHERE cliente_id=%s AND lavorato=FALSE AND data_inizio_lavorazione IS NOT NULL", (cid,))
            res_ex = cur.fetchone()
            count_ex = res_ex['c'] if res_ex else 0
            
            # Warnings
            cur.execute("SELECT COUNT(*) AS c FROM clienti_prodotti WHERE cliente_id=%s AND lavorato=TRUE AND volte_mancante > 0", (cid,))
            res_warn = cur.fetchone()
            count_warn = res_warn['c'] if res_warn else 0
            
            c_dict = dict(r)
            c_dict['ultima_importazione'] = last_date
            c_dict['count_lavorati'] = count_lav
            c_dict['count_ex'] = count_ex
            c_dict['count_warnings'] = count_warn
            clienti.append(c_dict)
    return render_template(
        '01_clienti/08_gestione_prodotti.html',
        clienti=clienti,
        is_saturday=(datetime.today().weekday() == 5)
    )
# ============================
# ROUTE CLIENTI
# ============================

# ============================
# ROUTE: quick_fatturato
# ============================
@app.route('/clienti/quick_fatturato/<int:id>', methods=['POST'])
@login_required
def quick_fatturato(id):
    anno = request.form.get('anno')
    if not anno:
        flash('Anno obbligatorio.', 'warning')
        return redirect(url_for('clienti'))
    try:
        anno_i = int(anno)
        saved_months = []
        
        with get_db() as db:
            cur = db.cursor()
            
            # Pre-carica i fatturati esistenti per questo cliente/anno
            cur.execute('SELECT mese, totale FROM fatturato WHERE cliente_id=%s AND anno=%s', (id, anno_i))
            exist_map = {row['mese']: float(row['totale']) for row in cur.fetchall()}
            
            is_any_dirty = False
            # Iteriamo per tutti i 12 mesi
            for m_num in range(1, 13):
                field_name = f'fatturato_{m_num}'
                valore = request.form.get(field_name)
                
                if valore and valore.strip() != "":
                    try:
                        totale_d = float(parse_decimal(valore))
                        
                        if m_num in exist_map:
                            if exist_map[m_num] != totale_d:
                                cur.execute('''
                                    UPDATE fatturato SET totale=%s 
                                    WHERE cliente_id=%s AND mese=%s AND anno=%s
                                ''', (totale_d, id, m_num, anno_i))
                                saved_months.append(str(m_num))
                                is_any_dirty = True
                        else:
                            cur.execute('''
                                INSERT INTO fatturato (cliente_id, mese, anno, totale)
                                VALUES (%s,%s,%s,%s)
                            ''', (id, m_num, anno_i, totale_d))
                            saved_months.append(str(m_num))
                            is_any_dirty = True
                    except (ValueError, TypeError):
                        continue
            
            if is_any_dirty:
                aggiorna_fatturato_totale(id, cur)
            db.commit()
        if saved_months:
            flash(f'Fatturato salvato per {len(saved_months)} mesi nell\'anno {anno_i}.', 'success')
        else:
            flash('Nessun dato inserito.', 'info')
            
    except Exception as e:
        flash(f'Errore salvataggio fatturato: {e}', 'danger')
    return redirect(url_for('clienti'))

# ============================
# ROUTE: api_prodotti_quick_update
# ============================
@app.route('/api/prodotti/quick_update', methods=['POST'])
@login_required
def api_prodotti_quick_update():
    """API per aggiornamento rapido nome e/o categoria di un prodotto."""
    data = request.get_json(silent=True) or {}
    prodotto_id = data.get('id')
    nuovo_nome = data.get('nome', '').strip() if data.get('nome') else None
    categoria_id = data.get('categoria_id')  # può essere int o None
    if not prodotto_id:
        return jsonify({'ok': False, 'error': 'ID prodotto mancante'}), 400
    try:
        with get_db() as db:
            cur = db.cursor(cursor_factory=RealDictCursor)
            # Verifica esistenza
            cur.execute('SELECT id, nome, categoria_id FROM prodotti WHERE id=%s AND COALESCE(eliminato, FALSE)=FALSE', (prodotto_id,))
            prodotto = cur.fetchone()
            if not prodotto:
                return jsonify({'ok': False, 'error': 'Prodotto non trovato'}), 404
            updates = []
            params = []
            if nuovo_nome:
                updates.append('nome=%s')
                params.append(nuovo_nome)
            if categoria_id is not None:
                cat_id = int(categoria_id) if categoria_id else None
                updates.append('categoria_id=%s')
                params.append(cat_id)
            if not updates:
                return jsonify({'ok': False, 'error': 'Nessun campo da aggiornare'}), 400
            params.append(prodotto_id)
            cur.execute(f'UPDATE prodotti SET {", ".join(updates)} WHERE id=%s', params)
            db.commit()
            # Ritorna i dati aggiornati
            cur.execute('''
                SELECT p.id, p.nome, p.codice, p.categoria_id, COALESCE(c.nome, '') AS categoria_nome
                FROM prodotti p LEFT JOIN categorie c ON p.categoria_id=c.id
                WHERE p.id=%s
            ''', (prodotto_id,))
            updated = cur.fetchone()
        return jsonify({
            'ok': True,
            'prodotto': {
                'id': updated['id'],
                'nome': updated['nome'],
                'codice': updated['codice'],
                'categoria_id': updated['categoria_id'],
                'categoria_nome': updated['categoria_nome']
            }
        })
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500

# ============================
# ROUTE: gestione_fatturato
# ============================
@app.route('/fatturato/gestione', methods=['GET'])
@login_required
def gestione_fatturato():
    oggi = datetime.now()
    # Default to previous month
    mese_def = (oggi.replace(day=1) - relativedelta(months=1)).month
    anno_def = (oggi.replace(day=1) - relativedelta(months=1)).year
    
    mese = request.args.get('mese', default=mese_def, type=int)
    anno = request.args.get('anno', default=anno_def, type=int)
    include_inactive = str(request.args.get('include_inactive', '0')).strip() == '1'
    
    # Calcola mese e anno precedenti per confronto e copia rapida
    selected_date = datetime(anno, mese, 1)
    prev_date = selected_date - relativedelta(months=1)
    prev_mese = prev_date.month
    prev_anno = prev_date.year

    with get_db() as db:
        cur = db.cursor()
        status_map = _get_client_dynamic_statuses(cur)
        cur.execute('''
            SELECT id, nome, zona
            FROM clienti
            ORDER BY nome
        ''')
        all_clienti_rows = cur.fetchall()
        excluded_inactive_count = 0
        clienti_attivi = []
        for c in all_clienti_rows:
            if status_map.get(c['id'], 'inattivo') == 'inattivo':
                excluded_inactive_count += 1
                if not include_inactive:
                    continue
            clienti_attivi.append(c)
        if clienti_attivi:
            c_ids = [c['id'] for c in clienti_attivi]
            placeholders = ','.join(['%s'] * len(c_ids))
            
            # Query per mese corrente
            cur.execute(f'''
                SELECT cliente_id, totale
                FROM fatturato
                WHERE mese = %s AND anno = %s AND cliente_id IN ({placeholders})
            ''', (mese, anno, *c_ids))
            fatt_dati = {row['cliente_id']: row['totale'] for row in cur.fetchall()}
            
            # Query per mese precedente
            cur.execute(f'''
                SELECT cliente_id, totale
                FROM fatturato
                WHERE mese = %s AND anno = %s AND cliente_id IN ({placeholders})
            ''', (prev_mese, prev_anno, *c_ids))
            prev_fatt_dati = {row['cliente_id']: row['totale'] for row in cur.fetchall()}
            
            for c in clienti_attivi:
                c['importo'] = fatt_dati.get(c['id'], '')
                c['prev_importo'] = prev_fatt_dati.get(c['id'], '')
                
    return render_template(
        '03_fatturato/02_gestione_fatturato.html', 
        mese=mese, 
        anno=anno, 
        prev_mese=prev_mese, 
        prev_anno=prev_anno, 
        clienti=clienti_attivi,
        excluded_inactive_count=excluded_inactive_count,
        include_inactive=include_inactive
    )

# ============================
# ROUTE: salva_gestione_fatturato
# ============================
@app.route('/fatturato/gestione/salva', methods=['POST'])
@login_required
def salva_gestione_fatturato():
    mese = int(request.form.get('mese'))
    anno = int(request.form.get('anno'))
    
    with get_db() as db:
        cur = db.cursor()
        # Pre-carica tutti i record di fatturato esistenti per quel mese/anno
        cur.execute('SELECT id, cliente_id, totale FROM fatturato WHERE mese=%s AND anno=%s', (mese, anno))
        exist_map = {row['cliente_id']: row for row in cur.fetchall()}

        updated_clients = set()
        for key, value in request.form.items():
            if key.startswith('fatturato_') and value.strip() != '':
                c_id = int(key.split('_')[1])
                try:
                    importo = float(value)
                except ValueError:
                    continue
                
                if c_id in exist_map:
                    db_row = exist_map[c_id]
                    if float(db_row['totale']) != importo:
                        cur.execute('UPDATE fatturato SET totale=%s WHERE id=%s', (importo, db_row['id']))
                        updated_clients.add(c_id)
                else:
                    cur.execute('INSERT INTO fatturato (cliente_id, mese, anno, totale) VALUES (%s, %s, %s, %s)', (c_id, mese, anno, importo))
                    updated_clients.add(c_id)
        
        # Aggiorna il fatturato totale accumulato per ciascun cliente effettivamente aggiornato
        for c_id in updated_clients:
            aggiorna_fatturato_totale(c_id, cur)
            
        db.commit()
    
    flash("Fatturati aggiornati con successo massivamente!", "success")
    return redirect(url_for('fatturato'))

# ============================
# ROUTE: api_genera_volantino_da_prodotti
# ============================
@app.route('/api/genera_volantino_da_prodotti', methods=['POST'])
@login_required
def api_genera_volantino_da_prodotti():
    """Genera un volantino partendo da una lista di prodotti già rivisti dall'utente."""
    data = request.get_json(silent=True) or {}
    prodotti_list = data.get('prodotti', [])
    tema = data.get('tema', 'standard')
    return jsonify({"success": True, "message": "✅ Layout salvato correttamente"})
    if not prodotti_list:
        return jsonify({"success": False, "message": "Nessun prodotto da importare"}), 400
    try:
        # Funzione helper per dividere la lista in blocchi da 16 (4x4)
        def chunk_list(lst, n):
            for i in range(0, len(lst), n):
                yield lst[i:i + n]
        pagine_prodotti = list(chunk_list(prodotti_list, 16))
        is_themed = (tema in ['carne', 'pesce'])
        with get_db() as conn:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            doc_pages = []
            for index_pag, blocco in enumerate(pagine_prodotti):
                bg_url = ""
                if tema == 'carne': bg_url = "/static/uploads/volantini_sfondi/sfondo_carne.png"
                page_layout = {
                    "header": {
                        "title": "",
                        "titleColor": "#000000",
                        "titleSize": 48,
                        "logoUrl": "https://us-east-1.tixte.net/uploads/leonardogiorgini.tixte.co/logo-pregis-bordo.png",
                        "logoSize": 180,
                        "logoPos": "none" if is_themed else "center",
                        "titlePos": "none" if is_themed else "center"
                    },
                    "global": {
                        "theme": tema,
                        "border": True,
                        "bgColor": "#ffffff",
                        "width": 4200,
                        "height": 2600,
                        "gridWidth": 1800,
                        "cols": 4,
                        "paddingTop": 30,
                        "paddingBottom": 30,
                        "paddingSides": 30,
                        "gridGap": 15,
                        "nameSize": 1.0,
                        "priceSize": 1.8
                    },
                    "background": {
                        "url": bg_url,
                        "nome": f"Sfondo {tema.capitalize()} Default"
                    } if bg_url else None,
                    "grid": []
                }
                # Costruisci le 16 celle
                cell_counter = 1
                for prod in blocco:
                    page_layout["grid"].append({
                        "id": f"cell_{cell_counter}",
                        "colSpan": 1,
                        "rowSpan": 1,
                        "isHidden": False,
                        "productId": prod.get("id"),
                        "name": prod.get("nome", ""),
                        "price": prod.get("prezzo", ""),
                        "img": prod.get("immagine", ""),
                        "bgTransparent": False,
                        "bgColor": "#ffffff",
                        "nameColor": "#000000",
                        "priceColor": "#e60000"
                    })
                    cell_counter += 1
                # Pad remaining cells to fill the 4x4 grid
                while cell_counter <= 16:
                    page_layout["grid"].append({
                        "id": f"cell_{cell_counter}",
                        "colSpan": 1,
                        "rowSpan": 1,
                        "isHidden": False,
                        "productId": None,
                        "name": "",
                        "price": "",
                        "img": "",
                        "bgColor": "#ffffff",
                        "nameColor": "#000000",
                        "priceColor": "#e60000"
                    })
                    cell_counter += 1
                doc_pages.append(page_layout)
            # Build layout_json
            if len(doc_pages) > 1:
                layout_json = {
                    "isMultiPage": True,
                    "pages": doc_pages
                }
            else:
                layout_json = doc_pages[0] if doc_pages else {}
            titolo_volantino = f"Volantino {tema.capitalize()} - {datetime.now().strftime('%d/%m/%Y %H:%M')}"
            nuovo_volantino = VolantinoBeta(
                nome=titolo_volantino,
                layout_json=json.dumps(layout_json, ensure_ascii=False),
                tipo='volantino'
            )
            db.session.add(nuovo_volantino)
            db.session.commit()
        return jsonify({"success": True, "id": nuovo_volantino.id})
    except Exception as e:
        print(f"Errore generazione da prodotti: {e}")
        return jsonify({"success": False, "message": f"Errore interno: {str(e)}"}), 500
# ============================
# GENERA VOLANTINO DA PDF
# ============================

# ============================
# ROUTE: api_genera_volantino_da_pdf
# ============================
@app.route('/api/genera_volantino_da_pdf', methods=['POST'])
@login_required
def api_genera_volantino_da_pdf():
    if 'file' not in request.files:
        return jsonify({"success": False, "message": "Nessun file inviato"}), 400
        
    file = request.files['file']
    if not file.filename.endswith('.pdf'):
        return jsonify({"success": False, "message": "Il file deve essere un PDF"}), 400
        
    try:
        # Salvataggio temporaneo sicuro usando tempfile
        fd, temp_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        file.save(temp_path)
        
        # Parsing usando la logica esistente
        offerte = parse_offers_from_pdf(temp_path)
        
        # Pulizia file temporaneo
        if os.path.exists(temp_path):
            os.remove(temp_path)
            
        if not offerte:
            return jsonify({"success": False, "message": "Nessun prodotto trovato nel PDF"}), 400
            
        # Funzione helper per dividere la lista in blocchi
        def chunk_list(lst, n):
            for i in range(0, len(lst), n):
                yield lst[i:i + n]
        # Dividiamo le offerte estratte in pagine (max 9 formelle per pagina)
        pagine_offerte = list(chunk_list(offerte, 9))
        primo_volantino_id = None
        tema = request.form.get("tema", "standard")
        
        with get_db() as conn:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            
            for index_pag, blocco_offerte in enumerate(pagine_offerte):
                is_themed = (tema in ['carne', 'pesce'])
                
                bg_url = ""
                if tema == 'carne': bg_url = "/static/uploads/volantini_sfondi/sfondo_carne.png"
                elif tema == 'pesce': bg_url = ""
                # Costruiamo il layout per questa specifica pagina
                layout_json = {
                    "header": {
                        "title": "", 
                        "titleColor": "#000000", 
                        "titleSize": 48, # 32 * 1.5
                        "logoUrl": "https://us-east-1.tixte.net/uploads/leonardogiorgini.tixte.co/logo-pregis-bordo.png", 
                        "logoSize": 180, # 120 * 1.5
                        "logoPos": "none" if is_themed else "center", 
                        "titlePos": "none" if is_themed else "center"
                    }, 
                    "global": {
                        "theme": tema,
                        "border": True,
                        "bgColor": "#ffffff",
                        "width": 4200,
                        "height": 1250,
                        "paddingTop": 0,
                        "paddingBottom": 0,
                        "paddingSides": 0,
                        "gridGap": 0
                    },
                    "background": {
                        "url": bg_url,
                        "nome": f"Sfondo {tema.capitalize()} Default"
                    } if is_themed else None,
                    "grid": []
                }
                
                # --- AUTO-LOAD THEME PERSISTENCE ---
                # Cerca l'ultimo volantino salvato con questo stesso tema per ereditarne sfondo e margini
                try:
                    cur.execute("""
                        SELECT layout_json, titolo FROM volantini 
                        WHERE layout_json::jsonb -> 'global' ->> 'theme' = %s 
                        ORDER BY data_creazione DESC LIMIT 1
                    """, (tema,))
                    last_themed_vol = cur.fetchone()
                    
                    if last_themed_vol and last_themed_vol['layout_json']:
                        prev_layout = json.loads(last_themed_vol['layout_json'])
                        # Se il volo sorgente si chiamava esattamente "volantino carne" / "volantino pesce", clona anche la griglia
                        clona_griglia = last_themed_vol['titolo'].strip().lower() in ['volantino carne', 'volantino pesce']
                        
                        if 'global' in prev_layout:
                            layout_json['global'] = prev_layout['global']
                            layout_json['global']['theme'] = tema
                        if 'header' in prev_layout:
                            layout_json['header'] = prev_layout['header']
                        if 'background' in prev_layout:
                            layout_json['background'] = prev_layout['background']
                            if layout_json['background'] and 'placeholder.com' in layout_json['background'].get('url', ''):
                                layout_json['background']['url'] = ''
                        
                        if clona_griglia and 'grid' in prev_layout:
                            layout_json['grid'] = prev_layout['grid']
                            
                except Exception as ex:
                    print(f"Errore recupero template precedente: {ex}")
                # -----------------------------------
                
                # Inizializziamo sempre una griglia fissa 3x3 (= 9 celle) per evitare che si sformi, 
                # MA SOLO SE non è stata appena clonata integralmente dal template "Volantino carne" / "pesce"
                if not layout_json.get("grid"):
                    for c in range(1, 10):
                        layout_json["grid"].append({
                            "id": f"cell_{c}",
                            "colSpan": 1,
                            "rowSpan": 1,
                            "isHidden": False,
                            "productId": None,
                            "name": "",
                            "price": "",
                            "img": "",
                            "bgTransparent": True,
                            "bgColor": "#ffffff",
                            "nameColor": "#000000",
                            "priceColor": "#e60000"
                        })
                
                # Riempiamo le celle sequenzialmente con i prodotti di questo blocco
                media_maps = _load_product_media_maps(cur)
                for i, offerta in enumerate(blocco_offerte):
                    media_match = _lookup_product_media(media_maps, codice=offerta.get('code', ''), nome=offerta.get('name', ''))
                    prod_id = media_match['id'] if media_match else None
                    img_url = media_match['img_url'] if media_match else ""
                    nome_display = offerta['name']
                    if prod_id:
                        cur.execute("SELECT nome FROM prodotti WHERE id=%s LIMIT 1", (prod_id,))
                        row_n = cur.fetchone()
                        if row_n and row_n.get('nome'):
                            nome_display = row_n['nome']

                    # Popoliamo la cella i-esima (aggiornando le proprietà preimpostate)
                    cella = layout_json["grid"][i]
                    cella["productId"] = prod_id
                    cella["codice"] = offerta.get('code', '')
                    cella["name"] = nome_display
                    cella["price"] = f"€ {offerta['price']}"
                    cella["img"] = img_url
                    cella["imageZoom"] = media_match["imageZoom"] if media_match else "1.0"
                    cella["imagePosX"] = media_match["imagePosX"] if media_match else "50"
                    cella["imagePosY"] = media_match["imagePosY"] if media_match else "50"
                    cella["bgTransparent"] = False # Ha contenuto, mostriamo lo sfondo della cella
                    
                # Costruiamo il titolo progressivo
                tot_pagine = len(pagine_offerte)
                titolo_base = f"Volantino {datetime.now().strftime('%d/%m/%Y')} (Da PDF)"
                if tot_pagine > 1:
                    titolo_volantino = f"{titolo_base} - Pag. {index_pag + 1}"
                else:
                    titolo_volantino = titolo_base
                    
                # Salviamo la pagina corrente nel database usando SQLAlchemy
                nuovo_volantino = VolantinoBeta(
                    nome=titolo_volantino,
                    layout_json=json.dumps(layout_json, ensure_ascii=False)
                )
                db.session.add(nuovo_volantino)
                db.session.flush() # Flush per ottenere l'ID per impostarlo se è il primo
                
                if primo_volantino_id is None:
                    primo_volantino_id = nuovo_volantino.id
            # Commit di tutti i volantini generati
            db.session.commit()
            
        return jsonify({"success": True, "id": primo_volantino_id})
        
    except Exception as e:
        print(f"Errore generazione PDF: {e}")
        return jsonify({"success": False, "message": f"Errore interno: {str(e)}"}), 500
# ============================
# ESTRAI PRODOTTI DA PDF (JSON)
# ============================

# ============================
# ROUTE: api_estrai_prodotti_da_pdf
# ============================
@app.route('/api/estrai_prodotti_da_pdf', methods=['POST'])
@login_required
def api_estrai_prodotti_da_pdf():
    if 'file' not in request.files:
        return jsonify({"success": False, "message": "Nessun file inviato"}), 400
        
    file = request.files['file']
    if not file.filename.endswith('.pdf'):
        return jsonify({"success": False, "message": "Il file deve essere un PDF"}), 400
        
    try:
        # Salvataggio temporaneo sicuro usando tempfile
        fd, temp_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        file.save(temp_path)
        
        # Parsing usando la logica esistente
        offerte = parse_offers_from_pdf(temp_path)
        
        # Pulizia file temporaneo
        if os.path.exists(temp_path):
            os.remove(temp_path)
            
        if not offerte:
            return jsonify({"success": False, "message": "Nessun prodotto trovato nel PDF"}), 400
            
        risultati = []
        
        with get_db() as conn:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            media_maps = _load_product_media_maps(cur)

            for offerta in offerte:
                media_match = _lookup_product_media(media_maps, codice=offerta.get('code', ''), nome=offerta.get('name', ''))
                prod_id = media_match['id'] if media_match else None
                nome_display = offerta['name']
                if prod_id:
                    cur.execute("SELECT nome FROM prodotti WHERE id=%s LIMIT 1", (prod_id,))
                    row_n = cur.fetchone()
                    if row_n and row_n.get('nome'):
                        nome_display = row_n['nome']

                # Costruisci l'URL finale dell'immagine visibile al front-end se presente
                img_full_url = media_match['img_url'] if (media_match and media_match['img_url']) else f"https://via.placeholder.com/300?text={urllib.parse.quote(nome_display[:15])}"
                risultati.append({
                    "id": prod_id,
                    "codice": offerta.get('code', ''),
                    "nome": nome_display,
                    "prezzo": f"€ {offerta['price']}" if offerta.get('price') and offerta['price'].strip() and offerta['price'].strip() != '€' else "",
                    "immagine": img_full_url,
                    "imageZoom": media_match["imageZoom"] if media_match else "1.0",
                    "imagePosX": media_match["imagePosX"] if media_match else "50",
                    "imagePosY": media_match["imagePosY"] if media_match else "50",
                    "page": offerta.get('page', 0)
                })
                
        return jsonify({"success": True, "prodotti": risultati})
        
    except Exception as e:
        print(f"Errore estrazione PDF: {e}")
        return jsonify({"success": False, "message": f"Errore interno: {str(e)}"}), 500
# ============================
# API SFONDI VOLANTINO
# ============================
UPLOAD_FOLDER_SFONDI_VOLANTINO = os.path.join(STATIC_DIR, "uploads", "volantini_sfondi")
os.makedirs(UPLOAD_FOLDER_SFONDI_VOLANTINO, exist_ok=True)

# ============================
# ROUTE: get_sfondi_volantino
# ============================
@app.route('/api/sfondi_volantino', methods=['GET'])
@login_required
def get_sfondi_volantino():
    conn = psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, nome, immagine, data_creazione FROM volantini_sfondi ORDER BY data_creazione DESC")
        sfondi = cur.fetchall()
        
        # Mappa i path completi per il frontend
        for s in sfondi:
            s['url'] = url_for('static', filename=f'uploads/volantini_sfondi/{s["immagine"]}')
            
        return jsonify({"success": True, "sfondi": sfondi})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500
    finally:
        cur.close()
        conn.close()

# ============================
# ROUTE: upload_sfondo_volantino
# ============================
@app.route('/api/sfondi_volantino', methods=['POST'])
@login_required
def upload_sfondo_volantino():
    nome = request.form.get('nome', '').strip()
    file = request.files.get('file')
    link = request.form.get('link', '').strip()
    
    if not nome:
        return jsonify({"success": False, "message": "Il nome dello sfondo è obbligatorio."}), 400
        
    immagine_filename = ""
    
    if file and file.filename:
        filename = secure_filename(file.filename)
        immagine_filename = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{filename}"
        file.save(os.path.join(UPLOAD_FOLDER_SFONDI_VOLANTINO, immagine_filename))
    elif link:
        immagine_filename = link # Salviamo direttamente il link
    else:
        return jsonify({"success": False, "message": "Devi fornire un'immagine o un link."}), 400
        
    conn = psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO volantini_sfondi (nome, immagine, data_creazione) VALUES (%s, %s, NOW()) RETURNING id",
            (nome, immagine_filename)
        )
        new_id = cur.fetchone()["id"]
        conn.commit()
        
        url = link if link else url_for('static', filename=f'uploads/volantini_sfondi/{immagine_filename}')
        return jsonify({"success": True, "sfondo": {"id": new_id, "nome": nome, "immagine": immagine_filename, "url": url}})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500
    finally:
        cur.close()
        conn.close()

# ============================
# ROUTE: delete_sfondo_volantino
# ============================
@app.route('/api/sfondi_volantino/<int:sfondo_id>', methods=['DELETE'])
@login_required
def delete_sfondo_volantino(sfondo_id):
    conn = psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)
    try:
        cur = conn.cursor()
        cur.execute("SELECT immagine FROM volantini_sfondi WHERE id = %s", (sfondo_id,))
        sfondo = cur.fetchone()
        
        if not sfondo:
            return jsonify({"success": False, "message": "Sfondo non trovato"}), 404
            
        # Elimina il file fisico se non è un link
        img_name = sfondo["immagine"]
        if not img_name.startswith("http"):
            img_path = os.path.join(UPLOAD_FOLDER_SFONDI_VOLANTINO, img_name)
            if os.path.exists(img_path):
                os.remove(img_path)
                
        cur.execute("DELETE FROM volantini_sfondi WHERE id = %s", (sfondo_id,))
        conn.commit()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500
    finally:
        cur.close()
        conn.close()

# ============================
# IMPOSTAZIONI VOLANTINI: LOGO FISSO & REGOLE SFONDI PER CATEGORIA
# ============================
UPLOAD_FOLDER_LOGHI_VOLANTINO = os.path.join(STATIC_DIR, "uploads", "volantini_loghi")
os.makedirs(UPLOAD_FOLDER_LOGHI_VOLANTINO, exist_ok=True)

DEFAULT_CATEGORY_RULES = [
    { "keyword": "carne", "nome": "Carne", "sfondo_url": "/static/uploads/volantini_sfondi/sfondo_carne.png", "colore": "#e11d48", "titolo": "CARNE SCELTA & SPECIALITÀ" },
    { "keyword": "pesce", "nome": "Pesce / Mare", "sfondo_url": "/static/uploads/volantini_sfondi/sfondo_pesce.png", "colore": "#0284c7", "titolo": "PROMOZIONI FRESCO MARE" },
    { "keyword": "mare", "nome": "Pescheria", "sfondo_url": "/static/uploads/volantini_sfondi/sfondo_pesce.png", "colore": "#0284c7", "titolo": "PROMOZIONI FRESCO MARE" },
    { "keyword": "gelo", "nome": "Gelo / Surgelati", "sfondo_url": "", "colore": "#06b6d4", "titolo": "SURGELATI & GELO" },
    { "keyword": "surgelat", "nome": "Surgelati", "sfondo_url": "", "colore": "#06b6d4", "titolo": "SURGELATI & GELO" },
    { "keyword": "orto", "nome": "Ortofrutta / Bio", "sfondo_url": "", "colore": "#16a34a", "titolo": "ORTOFRUTTA & BIO" },
    { "keyword": "bio", "nome": "Biologico", "sfondo_url": "", "colore": "#16a34a", "titolo": "PRODOTTI BIO" },
    { "keyword": "scadenz", "nome": "Promo Scadenze", "sfondo_url": "", "colore": "#d97706", "titolo": "PROMOZIONI SCADENZE BREVI" },
    { "keyword": "fresco", "nome": "Fresco / Gastronomia", "sfondo_url": "", "colore": "#4f46e5", "titolo": "SPECIALITÀ FRESCO & GASTRONOMIA" },
    { "keyword": "default", "nome": "Standard / Tutte le altre", "sfondo_url": "", "colore": "#0f172a", "titolo": "I NOSTRI PRODOTTI IN OFFERTA" }
]

def get_volantini_impostazioni_dict():
    try:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT chiave, valore FROM volantini_impostazioni")
            rows = cur.fetchall()
            res = {}
            for r in rows:
                res[r["chiave"]] = r["valore"]

            default_logo = res.get("default_header_logo", "")
            category_rules_str = res.get("category_rules", "")
            category_rules = DEFAULT_CATEGORY_RULES
            if category_rules_str:
                try:
                    category_rules = json.loads(category_rules_str)
                except Exception:
                    pass
            return {
                "default_header_logo": default_logo,
                "category_rules": category_rules
            }
    except Exception as e:
        print(f"Error getting volantini impostazioni: {e}", flush=True)
        return {
            "default_header_logo": "",
            "category_rules": DEFAULT_CATEGORY_RULES
        }

@app.route('/api/volantini_impostazioni', methods=['GET', 'POST'])
@login_required
def api_volantini_impostazioni():
    if request.method == 'GET':
        data = get_volantini_impostazioni_dict()
        return jsonify({"success": True, **data})
    
    payload = request.get_json(silent=True) or {}
    default_logo = payload.get("default_header_logo", None)
    category_rules = payload.get("category_rules", None)
    
    conn = psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)
    try:
        cur = conn.cursor()
        if default_logo is not None:
            cur.execute("""
                INSERT INTO volantini_impostazioni (chiave, valore, aggiornato_il)
                VALUES ('default_header_logo', %s, NOW())
                ON CONFLICT (chiave) DO UPDATE SET valore = EXCLUDED.valore, aggiornato_il = NOW()
            """, (default_logo,))
            
        if category_rules is not None:
            rules_str = json.dumps(category_rules, ensure_ascii=False)
            cur.execute("""
                INSERT INTO volantini_impostazioni (chiave, valore, aggiornato_il)
                VALUES ('category_rules', %s, NOW())
                ON CONFLICT (chiave) DO UPDATE SET valore = EXCLUDED.valore, aggiornato_il = NOW()
            """, (rules_str,))
            
        conn.commit()
        return jsonify({"success": True, "message": "Impostazioni e regole sfondi salvate con successo!"})
    except Exception as e:
        conn.rollback()
        return jsonify({"success": False, "message": str(e)}), 500
    finally:
        cur.close()
        conn.close()

@app.route('/api/upload_logo_volantino', methods=['POST'])
@login_required
def api_upload_logo_volantino():
    file = request.files.get('logo') or request.files.get('file')
    if not file or not file.filename:
        return jsonify({"success": False, "message": "Nessun file selezionato"}), 400
        
    filename = secure_filename(file.filename)
    save_name = f"logo_{datetime.now().strftime('%Y%m%d%H%M%S')}_{filename}"
    file_path = os.path.join(UPLOAD_FOLDER_LOGHI_VOLANTINO, save_name)
    file.save(file_path)
    
    logo_url = url_for('static', filename=f'uploads/volantini_loghi/{save_name}')
    
    conn = psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)
    try:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO volantini_impostazioni (chiave, valore, aggiornato_il)
            VALUES ('default_header_logo', %s, NOW())
            ON CONFLICT (chiave) DO UPDATE SET valore = EXCLUDED.valore, aggiornato_il = NOW()
        """, (logo_url,))
        conn.commit()
        return jsonify({"success": True, "logo_url": logo_url, "message": "Logo fisso caricato e impostato con successo!"})
    except Exception as e:
        conn.rollback()
        return jsonify({"success": False, "message": str(e)}), 500
    finally:
        cur.close()
        conn.close()

@app.route('/api/rimuovi_logo_volantino', methods=['POST'])
@login_required
def api_rimuovi_logo_volantino():
    conn = psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)
    try:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO volantini_impostazioni (chiave, valore, aggiornato_il)
            VALUES ('default_header_logo', '', NOW())
            ON CONFLICT (chiave) DO UPDATE SET valore = '', aggiornato_il = NOW()
        """)
        conn.commit()
        return jsonify({"success": True, "message": "Logo fisso rimosso!"})
    except Exception as e:
        conn.rollback()
        return jsonify({"success": False, "message": str(e)}), 500
    finally:
        cur.close()
        conn.close()

# ============================
# LISTA VOLANTINI + PROMO LAMPO
# ============================

# ============================
# ROUTE: beta_volantino
# ============================
@app.route('/beta-volantino')
def beta_volantino():
    tema = request.args.get('tema', 'standard')
    tipo = request.args.get('tipo', 'volantino')
    is_themed = (tema in ['carne', 'pesce'])
    
    bg_url = ""
    if tema == 'carne': bg_url = "/static/uploads/volantini_sfondi/sfondo_carne.png"
    elif tema == 'pesce': bg_url = ""
    
    # Creiamo un layout base con il tema preimpostato se passato dalla query
    base_layout = {
        "header": {
            "title": "", 
            "titleColor": "#000000", 
            "titleSize": 48,
            "logoUrl": "https://us-east-1.tixte.net/uploads/leonardogiorgini.tixte.co/logo-pregis-bordo.png", 
            "logoSize": 180,
            "logoPos": "none" if is_themed else "center",
            "titlePos": "none" if is_themed else "center"
        },
        "global": {
            "theme": tema,
            "width": 1250 if is_themed else 4200, 
            "height": 2800 if is_themed else 1250,
            "gridWidth": 1150 if is_themed else 1800,
            "cols": 3,
            "rowHeight": 0,
            "nameSize": 1.0,
            "priceSize": 1.8,
            "border": True,
            "bgColor": "#ffffff",
            "paddingTop": 50,
            "paddingBottom": 50,
            "paddingSides": 50,
            "gridGap": 20
        },
        "background": {
            "url": bg_url,
            "nome": f"Sfondo {tema.capitalize()} Default"
        } if bg_url else None
    }
    
    # --- AUTO-LOAD THEME PERSISTENCE ---
    # Cerca l'ultimo volantino salvato con questo stesso tema per ereditarne sfondo e margini
    try:
        vols = VolantinoBeta.query.order_by(VolantinoBeta.creato_il.desc()).all()
        last_themed_vol = None
        for v in vols:
            try:
                layout = json.loads(v.layout_json)
                if layout.get('global', {}).get('theme') == tema:
                    last_themed_vol = v
                    break
            except:
                continue

        if last_themed_vol:
            prev_layout = json.loads(last_themed_vol.layout_json)
            
            clona_griglia = last_themed_vol.nome.strip().lower() in ['volantino carne', 'volantino pesce']
            
            if 'global' in prev_layout:
                base_layout['global'] = prev_layout['global']
                base_layout['global']['theme'] = tema
            if 'header' in prev_layout:
                base_layout['header'] = prev_layout['header']
            if 'background' in prev_layout:
                base_layout['background'] = prev_layout['background']
                # Sanitize legacy placeholders from the old fish theme
                if base_layout['background'] and 'placeholder.com' in base_layout['background'].get('url', ''):
                    base_layout['background']['url'] = ''
                    
            if clona_griglia and 'grid' in prev_layout and len(prev_layout['grid']) > 0:
                base_layout['grid'] = prev_layout['grid']
            
            # Assicuriamoci che i valori globali siano sensati se ereditati
            if 'global' in base_layout:
                g = base_layout['global']
                if not g.get('cols') or int(g['cols']) < 1: g['cols'] = 3
                if not g.get('gridWidth') or int(g['gridWidth']) < 100: g['gridWidth'] = 1800
                if not g.get('width') or int(g['width']) < 100: g['width'] = 4200
                if not g.get('height') or int(g['height']) < 100: g['height'] = 1250
    except Exception as ex:
        print(f"Errore recupero template precedente: {ex}")
    # -----------------------------------
    
    # Caricamento automatico dei prodotti da promo scadenze se richiesto (Editor Normale in griglia 4x4)
    import_scadenze = request.args.get('scadenze')
    if import_scadenze == '1':
        try:
            with get_db() as db_conn:
                cur = db_conn.cursor()
                # Seleziona prodotti della promo scadenze ordinati come da PDF (includendo quantita/pz disponibili)
                cur.execute('''
                    SELECT psp.codice, psp.nome, psp.prezzo, psp.um, psp.prodotto_id, prod.immagine, psp.scadenza, psp.quantita
                    FROM promo_scadenze_prodotti psp
                    LEFT JOIN prodotti prod ON psp.prodotto_id = prod.id
                    ORDER BY psp.id
                ''')
                psp_rows = cur.fetchall()

                psp_items = []
                for r in psp_rows:
                    row_dict = dict(r) if isinstance(r, dict) else {
                        "codice": r[0], "nome": r[1], "prezzo": r[2], "um": r[3],
                        "prodotto_id": r[4], "immagine": r[5], "scadenza": r[6], "quantita": r[7]
                    }
                    psp_items.append(row_dict)

                layout_pages = build_scadenze_beta_layout_pages(psp_items)

                return render_template(
                    '05_beta_volantino/05_beta_volantino.html',
                    volantino_id=None,
                    nome_volantino=f"Volantino Scadenze 4x4 - {datetime.now().strftime('%d/%m/%Y')}",
                    layout_json=json.dumps(layout_pages, ensure_ascii=False),
                    thumbnail="",
                    tipo_volantino="promo_scadenza"
                )
        except Exception as ex:
            print(f"Errore caricamento prodotti scadenze nel volantino: {ex}")
            import traceback
            traceback.print_exc()

    if not base_layout.get("grid"):
        base_layout["grid"] = []
        for c in range(1, 10):
            base_layout["grid"].append({
                "id": f"cell_{c}",
                "colSpan": 1,
                "rowSpan": 1,
                "isHidden": False,
                "productId": None,
                "name": "",
                "price": "",
                "img": "",
                "bgTransparent": False,
                "bgColor": "#f9f9f9",
                "nameColor": "#333",
                "priceColor": "#e60000"
            })
    return render_template(
        '05_beta_volantino/05_beta_volantino.html',
        volantino_id=None,
        nome_volantino="",
        layout_json=json.dumps(base_layout),
        thumbnail="",
        tipo_volantino=tipo
    )

# ============================
# ROUTE: api_prodotti_volantino
# ============================
@app.route('/api/prodotti_volantino')
@login_required
def api_prodotti_volantino():
    with get_db() as db:
        cur = db.cursor(cursor_factory=RealDictCursor)
        cur.execute('''
            SELECT
                p.id,
                p.codice,
                p.nome,
                p.prezzo,
                p.immagine,
                p.categoria_id,
                p.img_zoom,
                p.img_pos_x,
                p.img_pos_y,
                c.nome AS categoria_nome
            FROM prodotti p
            LEFT JOIN categorie c ON p.categoria_id = c.id
            WHERE COALESCE(p.eliminato, FALSE) = FALSE
            ORDER BY c.nome NULLS LAST, p.nome
        ''')
        prodotti = cur.fetchall()
        
        # Format the result correctly to handle decimals or dates if any
        res = []
        for p in prodotti:
            # Generate the full static URL for the image if it exists in the database
            img_val = p.get("immagine")
            img_url = ""
            if img_val:
                if img_val.startswith('http://') or img_val.startswith('https://') or img_val.startswith('/'):
                    img_url = img_val
                else:
                    img_url = url_for('static', filename=f"uploads/volantino_prodotti/{img_val}")
                    
            res.append({
                "id": p["id"],
                "codice": p["codice"] or "",
                "nome": p["nome"],
                "prezzo": str(p["prezzo"]) if p["prezzo"] is not None else "",
                "immagine": img_url,
                "categoria_nome": p["categoria_nome"] or "Senza Categoria",
                "imageZoom": _format_img_zoom_str(p.get("img_zoom"), "1.0"),
                "imagePosX": str(int(p["img_pos_x"])) if p.get("img_pos_x") is not None else "50",
                "imagePosY": str(int(p["img_pos_y"])) if p.get("img_pos_y") is not None else "50"
            })
            
    return jsonify(res)

# ============================
# ROUTE: api_cerca_immagine
# ============================
@app.route('/api/cerca_immagine')
@login_required
def api_cerca_immagine():
    import urllib.parse
    import re
    import requests
    
    query = request.args.get('q', '').strip()
    if not query:
        return jsonify([])
        
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/101.0.0.0 Safari/537.36"
    }
    
    # Search the exact product name, pure and simple, for the most accurate results
    url = f"https://www.bing.com/images/search?q={urllib.parse.quote(query)}"
    try:
        r = requests.get(url, headers=headers, timeout=5)
        
        # Extract all high-quality Bing CDN thumbnail links (th.bing.com / mm.bing.net)
        urls = re.findall(r'https?://[a-z0-9\.]+\.bing\.net/th[^"\'\s>]+', r.text, re.IGNORECASE)
        
        filtered_urls = []
        seen = set()
        for u in urls:
            # HTML entity decoding / cleaning
            u = u.replace('&amp;', '&').replace('&quot;', '"').replace('&#39;', "'")
            
            # Remove any low-resolution width/height limits to upgrade quality
            u = re.sub(r'[&?]w=[0-9]+', '', u)
            u = re.sub(r'[&?]h=[0-9]+', '', u)
            
            # Inject high-definition parameters (1200x1200px)
            if '?' in u:
                u += '&w=1200&h=1200&c=7'
            else:
                u += '?w=1200&h=1200&c=7'
                
            if u not in seen:
                seen.add(u)
                filtered_urls.append(u)
            if len(filtered_urls) >= 15:
                break
                
        # Fallback to high-quality Unsplash images if search produces no results
        if not filtered_urls:
            filtered_urls = [
                f"https://images.unsplash.com/photo-1546069901-ba9599a7e63c?w=600&auto=format&fit=crop&q=80",
                f"https://images.unsplash.com/photo-1567620905732-2d1ec7ab7445?w=600&auto=format&fit=crop&q=80",
                f"https://images.unsplash.com/photo-1565299624946-b28f40a0ae38?w=600&auto=format&fit=crop&q=80",
                f"https://images.unsplash.com/photo-1482049016688-2d3e1b311543?w=600&auto=format&fit=crop&q=80",
                f"https://images.unsplash.com/photo-1484723091739-30a097e8f929?w=600&auto=format&fit=crop&q=80"
            ]
            
        return jsonify(filtered_urls)
    except Exception as e:
        print("Errore scraping immagini:", e)
        return jsonify([])

import werkzeug.utils

def _remove_bg_pillow_floodfill(file_path):
    """
    Rimuove lo sfondo esterno con flood-fill BFS dai bordi usando Pillow (funziona anche senza rembg),
    preservando l'interno bianco dei prodotti e salvando in PNG trasparente (*_nobg.png).
    """
    from collections import deque
    from PIL import Image

    img = Image.open(file_path).convert("RGBA")
    w, h = img.size
    if w <= 2 or h <= 2:
        return file_path

    # Ridimensiona solo per il calcolo se enorme (mantiene alta qualità fino a 1200px)
    max_dim = 1200
    if max(w, h) > max_dim:
        img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        w, h = img.size

    px = img.load()

    # Se l'immagine ha già trasparenza sui bordi, non serve scontornarla di nuovo
    border_samples = []
    transparent_border = 0
    total_border = 0
    step_x = max(1, w // 40)
    step_y = max(1, h // 40)
    for x in range(0, w, step_x):
        for y in (0, h - 1):
            r, g, b, a = px[x, y]
            total_border += 1
            if a < 40:
                transparent_border += 1
            else:
                border_samples.append((r, g, b))
    for y in range(0, h, step_y):
        for x in (0, w - 1):
            r, g, b, a = px[x, y]
            total_border += 1
            if a < 40:
                transparent_border += 1
            else:
                border_samples.append((r, g, b))

    if total_border > 0 and transparent_border > total_border * 0.6:
        base, _ = os.path.splitext(file_path)
        new_path = base if base.endswith("_nobg") else base + "_nobg"
        new_path += ".png"
        if new_path != file_path:
            img.save(new_path, "PNG")
        return new_path

    if not border_samples:
        return file_path

    # Colore sfondo mediano campionato dai bordi
    rs = sorted(c[0] for c in border_samples)
    gs = sorted(c[1] for c in border_samples)
    bs = sorted(c[2] for c in border_samples)
    mid = len(border_samples) // 2
    bg_r, bg_g, bg_b = rs[mid], gs[mid], bs[mid]

    # Verifica che lo sfondo sia relativamente chiaro o uniforme (tipico foto prodotto/catalogo)
    # Tolleranza adattiva: più ampia per sfondi chiari/bianchi, moderata per sfondi uniformi colorati
    is_light_bg = (bg_r > 195 and bg_g > 195 and bg_b > 195)
    tol_sq = (46 ** 2) * 3 if is_light_bg else (32 ** 2) * 3
    feather_sq = (62 ** 2) * 3 if is_light_bg else (44 ** 2) * 3

    visited = bytearray(w * h)
    q = deque()

    def try_push(x, y):
        idx = y * w + x
        if visited[idx]:
            return
        r, g, b, a = px[x, y]
        if a < 20:
            visited[idx] = 1
            q.append((x, y))
            return
        dr = r - bg_r
        dg = g - bg_g
        db = b - bg_b
        dist_sq = dr * dr + dg * dg + db * db
        if dist_sq <= tol_sq:
            visited[idx] = 1
            q.append((x, y))

    for x in range(w):
        try_push(x, 0)
        try_push(x, h - 1)
    for y in range(1, h - 1):
        try_push(0, y)
        try_push(w - 1, y)

    while q:
        cx, cy = q.popleft()
        px[cx, cy] = (bg_r, bg_g, bg_b, 0)
        if cx > 0:
            try_push(cx - 1, cy)
        if cx + 1 < w:
            try_push(cx + 1, cy)
        if cy > 0:
            try_push(cx, cy - 1)
        if cy + 1 < h:
            try_push(cx, cy + 1)

    # Anti-aliasing morbido sui pixel immediatamente adiacenti allo sfondo rimosso
    for y in range(1, h - 1):
        for x in range(1, w - 1):
            idx = y * w + x
            if visited[idx]:
                continue
            if visited[idx - 1] or visited[idx + 1] or visited[idx - w] or visited[idx + w]:
                r, g, b, a = px[x, y]
                dr = r - bg_r
                dg = g - bg_g
                db = b - bg_b
                dist_sq = dr * dr + dg * dg + db * db
                if dist_sq < feather_sq:
                    ratio = max(0.0, min(1.0, (dist_sq - tol_sq) / max(1, (feather_sq - tol_sq))))
                    px[x, y] = (r, g, b, int(a * ratio * 0.75))

    base, _ = os.path.splitext(file_path)
    if base.endswith("_nobg"):
        new_path = base + ".png"
    else:
        new_path = base + "_nobg.png"
    img.save(new_path, "PNG")
    if file_path != new_path:
        try:
            os.remove(file_path)
        except Exception:
            pass
    return new_path


def remove_bg_if_possible(file_path):
    try:
        from rembg import remove
        from PIL import Image
        print(f"Rimuovendo sfondo da {file_path} con rembg...")
        input_image = Image.open(file_path)
        output_image = remove(input_image)
        base, _ = os.path.splitext(file_path)
        new_path = base + ".png" if base.endswith("_nobg") else base + "_nobg.png"
        output_image.save(new_path, "PNG")
        if file_path != new_path:
            try:
                os.remove(file_path)
            except Exception:
                pass
        return new_path
    except Exception:
        # Fallback automatico con Pillow flood-fill dai bordi (zero dipendenze extra)
        try:
            return _remove_bg_pillow_floodfill(file_path)
        except Exception as e2:
            print("Errore durante rimozione sfondo Pillow:", e2)
            return file_path

# ============================
# ROUTE: api_upload_image
# ============================
@app.route('/api/upload_image', methods=['POST'])
@login_required
def api_upload_image():
    if 'image' not in request.files:
        return jsonify({"status": "error", "message": "Nessun file inviato"}), 400
        
    file = request.files['image']
    if file.filename == '':
        return jsonify({"status": "error", "message": "Nessun file selezionato"}), 400
        
    if file:
        filename = werkzeug.utils.secure_filename(file.filename)
        import time
        unique_name = f"{int(time.time())}_{filename}"
        
        uploads_dir = os.path.join(app.static_folder, 'uploads', 'volantino_prodotti')
        os.makedirs(uploads_dir, exist_ok=True)
        
        file_path = os.path.join(uploads_dir, unique_name)
        file.save(file_path)
        
        # RIMUOVI SFONDO
        file_path = remove_bg_if_possible(file_path)
        unique_name = os.path.basename(file_path)
        
        file_url = url_for('static', filename=f'uploads/volantino_prodotti/{unique_name}')
        
        # Salviamo SOLO il nome file nel DB se inviato ID prodotto
        prodotto_id = request.form.get('prodotto_id')
        if prodotto_id:
            try:
                pid = int(prodotto_id)
                with get_db() as db:
                    cur = db.cursor()
                    cur.execute("UPDATE prodotti SET immagine=%s WHERE id=%s", (unique_name, pid))
                    db.commit()
            except ValueError:
                pass
                
        return jsonify({"status": "ok", "url": file_url})
        
    return jsonify({"status": "error", "message": "Errore caricamento"}), 500

# ============================
# ROUTE: api_cerca_immagini_prodotto
# ============================
@app.route('/api/cerca_immagini_prodotto', methods=['GET'])
@login_required
def api_cerca_immagini_prodotto():
    q = request.args.get('q', '')
    if not q:
        return jsonify({"status": "error", "message": "Nessuna query fornita"}), 400
    try:
        import requests, re, urllib.parse
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0"}
        url = f"https://www.bing.com/images/search?q={urllib.parse.quote(q)}"
        r = requests.get(url, headers=headers, timeout=5)
        urls = re.findall(r'murl&quot;:&quot;(.*?)&quot;', r.text)
        return jsonify({"status": "ok", "images": urls[:6]})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

# ============================
# ROUTE: api_salva_immagine_suggerita
# ============================
@app.route('/api/salva_immagine_suggerita', methods=['POST'])
@login_required
def api_salva_immagine_suggerita():
    data = request.json
    pid = data.get('prodotto_id')
    image_url = data.get('image_url')
    if not image_url:
        return jsonify({"status": "error", "message": "Immagine mancante"}), 400
    
    try:
        import requests, time, os
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
        r = requests.get(image_url, headers=headers, timeout=10)
        r.raise_for_status()
        
        unique_name = f"{int(time.time())}_downloaded.jpg"
        uploads_dir = os.path.join(app.static_folder, 'uploads', 'volantino_prodotti')
        os.makedirs(uploads_dir, exist_ok=True)
        
        file_path = os.path.join(uploads_dir, unique_name)
        with open(file_path, 'wb') as f:
            f.write(r.content)
            
        # RIMUOVI SFONDO
        file_path = remove_bg_if_possible(file_path)
        unique_name = os.path.basename(file_path)
            
        if pid:
            with get_db() as db:
                cur = db.cursor()
                cur.execute("UPDATE prodotti SET immagine=%s WHERE id=%s", (unique_name, pid))
                db.commit()
            
        file_url = url_for('static', filename=f'uploads/volantino_prodotti/{unique_name}')
        return jsonify({"status": "ok", "url": file_url})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

# ============================
# ROUTE: api_salva_immagine_volantino_prodotto
# ============================
@app.route('/api/salva_immagine_volantino_prodotto', methods=['POST'])
@login_required
def api_salva_immagine_volantino_prodotto():
    data = request.json or {}
    codice = str(data.get('codice') or '').strip()
    titolo = str(data.get('titolo') or '').strip()
    image_src = str(data.get('image_src') or '').strip()
    zoom_val, pos_x_val, pos_y_val = _parse_img_zoom_pos(
        zoom=data.get('imageZoom', data.get('img_zoom')),
        pos_x=data.get('imagePosX', data.get('img_pos_x')),
        pos_y=data.get('imagePosY', data.get('img_pos_y')),
    )

    if not image_src:
        return jsonify({"status": "error", "message": "Nessuna immagine fornita"}), 400
    if not codice and _is_placeholder_product_title(titolo):
        return jsonify({"status": "error", "message": "Codice o Titolo necessari per identificare il prodotto"}), 400

    try:
        import time
        import os
        import base64
        import requests

        unique_name = None
        uploads_dir = os.path.join(app.static_folder, 'uploads', 'volantino_prodotti')
        os.makedirs(uploads_dir, exist_ok=True)

        # 1. Se l'immagine è in Base64 (caricata localmente)
        if image_src.startswith('data:image/'):
            header, encoded = image_src.split(',', 1)
            fmt = header.split(';')[0].split('/')[1]
            if fmt == 'jpeg':
                fmt = 'jpg'

            unique_name = f"{int(time.time() * 1000)}_uploaded.{fmt}"
            file_path = os.path.join(uploads_dir, unique_name)

            with open(file_path, 'wb') as f:
                f.write(base64.b64decode(encoded))

            # Rimuovi sfondo se possibile
            file_path = remove_bg_if_possible(file_path)
            unique_name = os.path.basename(file_path)

        # 2. Se l'immagine è già un URL locale
        elif '/static/uploads/volantino_prodotti/' in image_src:
            unique_name = image_src.split('/static/uploads/volantino_prodotti/')[-1].split('?')[0].split('#')[0]
            local_fp = os.path.join(uploads_dir, unique_name)
            if os.path.exists(local_fp) and not unique_name.lower().endswith('_nobg.png'):
                local_fp = remove_bg_if_possible(local_fp)
                unique_name = os.path.basename(local_fp)

        # 3. Se l'immagine è un URL remoto (es: bing, google, unsplash, ecc.)
        elif image_src.startswith('http://') or image_src.startswith('https://'):
            headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
            r = requests.get(image_src, headers=headers, timeout=10)
            r.raise_for_status()

            fmt = 'jpg'
            if 'image/png' in r.headers.get('Content-Type', ''):
                fmt = 'png'
            elif 'image/webp' in r.headers.get('Content-Type', ''):
                fmt = 'webp'

            unique_name = f"{int(time.time() * 1000)}_downloaded.{fmt}"
            file_path = os.path.join(uploads_dir, unique_name)

            with open(file_path, 'wb') as f:
                f.write(r.content)

            # Rimuovi sfondo se possibile
            file_path = remove_bg_if_possible(file_path)
            unique_name = os.path.basename(file_path)

        if unique_name:
            # Aggiorniamo (o creiamo) il prodotto nel database associandolo al codice prodotto
            with get_db() as db:
                cur = db.cursor()
                saved_prod_id = _upsert_product_image_meta(
                    cur,
                    db,
                    codice=codice,
                    titolo=titolo,
                    image_filename=unique_name,
                    img_zoom=zoom_val,
                    img_pos_x=pos_x_val,
                    img_pos_y=pos_y_val,
                    allow_create=True,
                )
                db.commit()

            file_url = url_for('static', filename=f'uploads/volantino_prodotti/{unique_name}')
            return jsonify({
                "status": "ok",
                "url": file_url,
                "filename": unique_name,
                "prodotto_id": saved_prod_id,
                "imageZoom": _format_img_zoom_str(zoom_val) if zoom_val is not None else None,
                "imagePosX": str(pos_x_val) if pos_x_val is not None else None,
                "imagePosY": str(pos_y_val) if pos_y_val is not None else None,
            })
        else:
            return jsonify({"status": "error", "message": "Tipo di sorgente immagine non supportato"}), 400

    except Exception as e:
        print("Errore nel salvataggio dell'immagine sul DB:", e)
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route('/api/salva_dimensione_immagine_prodotto', methods=['POST'])
@login_required
def api_salva_dimensione_immagine_prodotto():
    """Salva istantaneamente zoom e posizione dell'immagine associandoli al codice prodotto."""
    data = request.json or {}
    codice = str(data.get('codice') or '').strip()
    titolo = str(data.get('titolo') or '').strip()
    image_src = str(data.get('image_src') or '').strip()
    img_filename = _extract_local_product_img_filename(image_src)
    zoom_val, pos_x_val, pos_y_val = _parse_img_zoom_pos(
        zoom=data.get('imageZoom', data.get('img_zoom')),
        pos_x=data.get('imagePosX', data.get('img_pos_x')),
        pos_y=data.get('imagePosY', data.get('img_pos_y')),
    )

    if not codice and _is_placeholder_product_title(titolo):
        return jsonify({"status": "error", "message": "Codice o Titolo necessari per identificare il prodotto"}), 400
    if all(v is None for v in (zoom_val, pos_x_val, pos_y_val, img_filename)):
        return jsonify({"status": "error", "message": "Nessun parametro dimensione o immagine valida fornito"}), 400

    try:
        with get_db() as db:
            cur = db.cursor()
            saved_prod_id = _upsert_product_image_meta(
                cur,
                db,
                codice=codice,
                titolo=titolo,
                image_filename=img_filename,
                img_zoom=zoom_val,
                img_pos_x=pos_x_val,
                img_pos_y=pos_y_val,
                allow_create=bool(codice),
            )
            db.commit()

        return jsonify({
            "status": "ok",
            "prodotto_id": saved_prod_id,
            "imageZoom": zoom_val,
            "imagePosX": pos_x_val,
            "imagePosY": pos_y_val,
        })
    except Exception as e:
        print("Errore salvataggio dimensione immagine prodotto:", e)
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route('/api/proxy_image')
@login_required
def api_proxy_image():
    """Proxy same-origin per scaricare immagini esterne in Base64 senza errori CORS in export PDF."""
    img_url = (request.args.get('url') or '').strip()
    if not img_url.startswith(('http://', 'https://')):
        return jsonify({"error": "URL non valido"}), 400
    try:
        import requests
        r = requests.get(
            img_url,
            headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            },
            timeout=10,
        )
        r.raise_for_status()
        ctype = r.headers.get('Content-Type', 'image/png').split(';')[0].strip()
        if not ctype.startswith('image/'):
            ctype = 'image/png'
        from flask import Response
        return Response(
            r.content,
            mimetype=ctype,
            headers={
                "Cache-Control": "public, max-age=86400",
                "Access-Control-Allow-Origin": "*",
            },
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 502

def extract_products_from_pdf_robust(pdf_path: str) -> list:
    """Estrae prodotti da PDF promozionali, fatture, ordini e volantini con fallback multi-livello."""
    products = []
    seen_codes = set()
    current_category = "OFFERTE"

    um_list = ['KG', 'PZ', 'CT', 'BT', 'LT', 'CF', 'VAS', 'CONF', 'GR', 'BL', 'FL', 'SC', 'BAN', 'SEC', 'CART', 'L', 'ML', 'CL', 'PASTE', 'FORMA', 'PEZZO', 'PEZZI']
    um_pattern = r'\b(' + '|'.join(um_list) + r')\b'

    # 1. Analisi riga per riga
    try:
        with pdfplumber.open(pdf_path) as pdf:
            for page_idx, page in enumerate(pdf.pages):
                text = page.extract_text()
                if not text:
                    continue
                for raw_line in text.split('\n'):
                    line = raw_line.strip()
                    if not line:
                        continue

                    # Rilevamento intestazioni categoria
                    if line.isupper() and not any(c.isdigit() for c in line) and len(line) < 50:
                        words = line.split()
                        if 1 <= len(words) <= 4 and not any(w in ['CODICE', 'DESCRIZIONE', 'UM', 'PREZZO', 'PAGINA', 'PAG.', 'TOTALE', 'IVA', 'QUANTITA', 'Q.TA', 'ARTICOLO', 'IMPORTO', 'SCONTO', 'NOTE', 'NOTE:'] for w in words):
                            current_category = line
                            continue

                    # Verifica se la riga inizia con un codice (4-14 caratteri alfanumerici)
                    m_code = re.match(r'^\s*([A-Za-z0-9]{4,14})\s+(.+)', line)
                    if not m_code:
                        continue

                    code = m_code.group(1).strip()
                    if code.upper() in ['DESCRIZIONE', 'PAGINA', 'CODICE', 'CLIENTE', 'FATTURA', 'DOCUMENTO', 'TOTALE', 'VETTORE', 'SCADENZA']:
                        continue
                    if not any(c.isdigit() for c in code):
                        continue

                    rest = m_code.group(2).strip()
                    price_val = None
                    price_str = ''
                    um_val = 'PZ'
                    name_val = ''

                    # Caso A: Simbolo euro esplicito
                    m_euro = re.search(r'(?:€\s*(\d+[\.,]\d{2}))|(?:(\d+[\.,]\d{2})\s*€)', rest)
                    if m_euro:
                        p_raw = m_euro.group(1) or m_euro.group(2)
                        p_dot = p_raw.replace(',', '.')
                        try:
                            price_val = float(p_dot)
                            price_str = f"{price_val:.2f}".replace('.', ',')
                        except:
                            pass
                        before_euro = rest[:m_euro.start()].strip()
                        m_um = re.search(um_pattern, before_euro, re.IGNORECASE)
                        if m_um:
                            um_val = m_um.group(1).upper()
                            name_val = (before_euro[:m_um.start()] + " " + before_euro[m_um.end():]).strip()
                        else:
                            name_val = before_euro
                    else:
                        # Caso B: Formato fattura con Qta (3 dec) + Prezzo (2 dec)
                        m_inv = re.search(r'\b(\d+[\.,]\d{3})\s+(\d+[\.,]\d{2})\b', rest)
                        if m_inv:
                            p_raw = m_inv.group(2)
                            p_dot = p_raw.replace(',', '.')
                            try:
                                price_val = float(p_dot)
                                price_str = f"{price_val:.2f}".replace('.', ',')
                                before_inv = rest[:m_inv.start()].strip()
                                m_um = re.search(um_pattern, before_inv, re.IGNORECASE)
                                if m_um:
                                    um_val = m_um.group(1).upper()
                                    name_val = (before_inv[:m_um.start()] + " " + before_inv[m_um.end():]).strip()
                                else:
                                    name_val = before_inv
                            except:
                                pass

                        # Caso C: Prezzo decimale a fine riga
                        if price_val is None:
                            matches = list(re.finditer(r'\b(\d+[\.,]\d{2})\b', rest))
                            if matches:
                                m_cand = matches[-1]
                                p_raw = m_cand.group(1)
                                p_dot = p_raw.replace(',', '.')
                                try:
                                    price_val = float(p_dot)
                                    price_str = f"{price_val:.2f}".replace('.', ',')
                                    before_cand = rest[:m_cand.start()].strip()
                                    m_um = re.search(um_pattern, before_cand, re.IGNORECASE)
                                    if m_um:
                                        um_val = m_um.group(1).upper()
                                        name_val = (before_cand[:m_um.start()] + " " + before_cand[m_um.end():]).strip()
                                    else:
                                        name_val = before_cand
                                except:
                                    pass

                    name_val = " ".join(name_val.split())
                    if code and name_val and price_val is not None and code not in seen_codes:
                        seen_codes.add(code)
                        products.append({
                            "codice": code,
                            "nome": name_val,
                            "um": um_val,
                            "prezzo": price_val,
                            "prezzo_str": price_str,
                            "categoria": current_category
                        })
    except Exception as e:
        print(f"--- [PDF IMPORT] Errore analisi a righe: {e} ---", flush=True)

    # 2. Se non ha trovato nulla, prova con estrazione tabelle
    if len(products) == 0:
        print("--- [PDF IMPORT] Tentativo con extract_tables() ---", flush=True)
        try:
            with pdfplumber.open(pdf_path) as pdf:
                for page in pdf.pages:
                    tables = page.extract_tables()
                    if not tables:
                        tables = page.extract_tables({
                            "vertical_strategy": "text",
                            "horizontal_strategy": "text",
                            "snap_tolerance": 3,
                        })
                    for table in (tables or []):
                        for row in table:
                            if not row or len(row) < 2:
                                continue
                            row_clean = [str(cell or "").strip() for cell in row]
                            code_val = ""
                            desc_val = ""
                            price_val = None
                            price_str = ""
                            um_val = "PZ"

                            for cell in row_clean:
                                if not code_val and re.match(r'^\d{4,14}$', cell):
                                    code_val = cell
                                elif not desc_val and len(cell) > 3 and not re.match(r'^[\d\.,\s€]+$', cell):
                                    desc_val = cell
                                elif price_val is None:
                                    m_p = re.search(r'(\d+[\.,]\d{2})', cell)
                                    if m_p:
                                        try:
                                            price_val = float(m_p.group(1).replace(',', '.'))
                                            price_str = f"{price_val:.2f}".replace('.', ',')
                                        except:
                                            pass
                                elif cell.upper() in um_list:
                                    um_val = cell.upper()

                            if code_val and desc_val and price_val is not None and code_val not in seen_codes:
                                seen_codes.add(code_val)
                                products.append({
                                    "codice": code_val,
                                    "nome": desc_val,
                                    "um": um_val,
                                    "prezzo": price_val,
                                    "prezzo_str": price_str,
                                    "categoria": "OFFERTE"
                                })
        except Exception as e:
            print(f"--- [PDF IMPORT] Errore analisi tabelle: {e} ---", flush=True)

    # 3. Fallback a parse_offers_from_pdf
    if len(products) == 0:
        print("--- [PDF IMPORT] Tentativo fallback parse_offers_from_pdf ---", flush=True)
        try:
            offers = parse_offers_from_pdf(pdf_path)
            for off in offers:
                c = str(off.get("code", "")).strip()
                if c and c not in seen_codes:
                    seen_codes.add(c)
                    try: p_float = float(str(off.get("price", "0")).replace(",", "."))
                    except: p_float = 0.0
                    products.append({
                        "codice": c,
                        "nome": str(off.get("name", "")).strip(),
                        "um": str(off.get("um", "PZ")).upper(),
                        "prezzo": p_float,
                        "prezzo_str": f"{p_float:.2f}".replace(".", ","),
                        "categoria": "OFFERTE"
                    })
        except Exception as e:
            print(f"--- [PDF IMPORT] Errore parse_offers_from_pdf: {e} ---", flush=True)

    # 4. Fallback a parse_promo_scadenze_from_pdf
    if len(products) == 0:
        print("--- [PDF IMPORT] Tentativo fallback parse_promo_scadenze_from_pdf ---", flush=True)
        try:
            scad_offers = parse_promo_scadenze_from_pdf(pdf_path)
            for off in scad_offers:
                c = str(off.get("code", "")).strip()
                if c and c not in seen_codes:
                    seen_codes.add(c)
                    products.append({
                        "codice": c,
                        "nome": str(off.get("name", "")).strip(),
                        "um": str(off.get("um", "PZ")).upper(),
                        "prezzo": float(off.get("price", 0.0)),
                        "prezzo_str": str(off.get("price_str", "")).replace("€", "").strip() or f"{off.get('price', 0.0):.2f}".replace(".", ","),
                        "categoria": str(off.get("categoria", "SCADENZE")),
                        "scadenza": str(off.get("scadenza", ""))
                    })
        except Exception as e:
            print(f"--- [PDF IMPORT] Errore parse_promo_scadenze_from_pdf: {e} ---", flush=True)

    # 5. Fallback a parse_scadenze_from_pdf
    if len(products) == 0:
        print("--- [PDF IMPORT] Tentativo fallback parse_scadenze_from_pdf ---", flush=True)
        try:
            reg_scad = parse_scadenze_from_pdf(pdf_path)
            for off in reg_scad:
                c = str(off.get("code", "")).strip()
                if c and c not in seen_codes:
                    seen_codes.add(c)
                    p_val = 0.0
                    try: p_val = float(str(off.get("price", "0")).replace("€", "").replace(",", ".").strip())
                    except: p_val = 0.0
                    products.append({
                        "codice": c,
                        "nome": str(off.get("name", "")).strip(),
                        "um": "PZ",
                        "prezzo": p_val,
                        "prezzo_str": f"{p_val:.2f}".replace(".", ","),
                        "categoria": "SCADENZE",
                        "scadenza": str(off.get("scadenza", ""))
                    })
        except Exception as e:
            print(f"--- [PDF IMPORT] Errore parse_scadenze_from_pdf: {e} ---", flush=True)

    return products

# ============================
# ROUTE: api_importa_pdf_volantino
# ============================
@app.route('/api/importa-pdf-volantino', methods=['POST'])
@login_required
def api_importa_pdf_volantino():
    print("--- [PDF IMPORT] Endpoint triggered ---", flush=True)
    file = request.files.get('pdf') or request.files.get('file') or request.files.get('pdf_file')
    if not file:
        print("--- [PDF IMPORT] Error: No file in request.files ---", flush=True)
        return jsonify({"status": "error", "message": "Nessun file PDF inviato"}), 400
        
    print(f"--- [PDF IMPORT] Received file: {file.filename} ---", flush=True)
    if file.filename == '':
        return jsonify({"status": "error", "message": "Nessun file selezionato"}), 400
        
    import tempfile
    import werkzeug.utils
    
    temp_dir = tempfile.gettempdir()
    temp_path = os.path.join(temp_dir, f"import_{int(time.time())}_{werkzeug.utils.secure_filename(file.filename)}")
    file.save(temp_path)
    
    products = []
    imported_products = []
    volantino_id = None
    redirect_url = ""
    
    try:
        products = extract_products_from_pdf_robust(temp_path)
    except Exception as e:
        print(f"--- [PDF IMPORT] Error scanning PDF: {e} ---", flush=True)
        import traceback
        traceback.print_exc()
        return jsonify({"status": "error", "message": f"Errore scansione PDF: {str(e)}"}), 500
    finally:
        if os.path.exists(temp_path):
            try: os.remove(temp_path)
            except: pass

    if not products:
        return jsonify({"status": "error", "message": "Nessun prodotto trovato nel PDF. Assicurati che il PDF contenga codici numerici e prezzi."}), 400

    print(f"--- [PDF IMPORT] Parsed {len(products)} products from PDF. Starting DB sync ---", flush=True)

    try:
        from psycopg2.extras import execute_batch, execute_values
        with get_db() as db_conn:
            cur = db_conn.cursor()
            
            # 1. Pre-fetch & sync the 5 canonical categories
            categories_map = _sync_canonical_cats_app(db_conn)
            from volantini_3_ai import classify_canonical_category

            # Estrazione data scadenza dal nome del file
            scadenza = None
            date_patterns = re.findall(r'(\d{2})[./-](\d{2})[./-](\d{4})', file.filename)
            if date_patterns:
                day, month, year = date_patterns[-1]
                scadenza = f"{day}/{month}/{year}"
            else:
                date_patterns_short = re.findall(r'(\d{2})[./-](\d{2})[./-](\d{2})', file.filename)
                if date_patterns_short:
                    day, month, year = date_patterns_short[-1]
                    scadenza = f"{day}/{month}/20{year}"
                    
            if not scadenza:
                import datetime as dt
                today = dt.date.today()
                next_month = today.replace(day=28) + dt.timedelta(days=4)
                last_day = next_month - dt.timedelta(days=next_month.day)
                scadenza = last_day.strftime("%d/%m/%Y")

            # 2. Pre-fetch all products (normalizzati per codice e con priorità alle righe con foto/zoom)
            cur.execute("SELECT id, nome, codice, immagine, prezzo, prezzo_con_simbolo, is_promo_mensile, categoria_id, img_zoom, img_pos_x, img_pos_y FROM prodotti WHERE COALESCE(eliminato, FALSE) = FALSE")
            products_by_code = {}
            products_by_code_nozero = {}
            products_by_name = {}
            for row in cur.fetchall():
                p_info = dict(row)
                score = _product_media_row_score(p_info)
                if row['codice']:
                    ck = str(row['codice']).strip().upper()
                    if ck and (ck not in products_by_code or score > _product_media_row_score(products_by_code[ck])):
                        products_by_code[ck] = p_info
                    ck_nz = ck.lstrip("0")
                    if ck_nz and (ck_nz not in products_by_code_nozero or score > _product_media_row_score(products_by_code_nozero[ck_nz])):
                        products_by_code_nozero[ck_nz] = p_info
                if row['nome']:
                    nk = str(row['nome']).strip().upper()
                    if nk and (nk not in products_by_name or score > _product_media_row_score(products_by_name[nk])):
                        products_by_name[nk] = p_info

            # 3. Pre-fetch existing monthly promos
            cur.execute("SELECT id, prodotto_id, prezzo, scadenza FROM promozioni_pdf WHERE tipo IN ('mensile', 'promo_mensile')")
            promos_by_prod_id = {r['prodotto_id']: dict(r) for r in cur.fetchall()}

            # Batch lists
            to_update_prodotti = []
            to_insert_prodotti = []
            new_prods_tracker = []

            for prod in products:
                code = str(prod.get("codice", "")).strip()
                code_u = code.upper()
                name = str(prod.get("nome", "")).strip()
                price = prod.get("prezzo", 0.0)
                price_str = prod.get("prezzo_str", "0,00")
                um = prod.get("um", "PZ")
                raw_cat = (prod.get("categoria") or "OFFERTE").strip()
                cat_name = classify_canonical_category(raw_cat, name)
                cat_id = categories_map.get(cat_name)

                p_info = None
                if code_u and code_u in products_by_code:
                    p_info = products_by_code[code_u]
                elif code_u and code_u.lstrip("0") in products_by_code_nozero:
                    p_info = products_by_code_nozero[code_u.lstrip("0")]
                elif name.upper() in products_by_name:
                    p_info = products_by_name[name.upper()]

                if p_info:
                    prod_id = p_info['id']
                    to_update_prodotti.append((name, price, f"{price_str} *", True, cat_id, prod_id))
                    
                    img_val = p_info.get("immagine") or ""
                    img_url = _format_product_img_url(img_val) if img_val else ""
                    img_zoom = p_info.get("img_zoom")
                    img_pos_x = p_info.get("img_pos_x")
                    img_pos_y = p_info.get("img_pos_y")
                    
                    imported_products.append({
                        "id": prod_id,
                        "codice": code,
                        "nome": name,
                        "prezzo": price_str,
                        "um": um,
                        "immagine": img_url,
                        "categoria": cat_name,
                        "imageZoom": _format_img_zoom_str(img_zoom, "1.0"),
                        "imagePosX": str(int(img_pos_x)) if img_pos_x is not None else "50",
                        "imagePosY": str(int(img_pos_y)) if img_pos_y is not None else "50"
                    })
                else:
                    to_insert_prodotti.append((code, name, price, f"{price_str} *", True, cat_id))
                    new_prods_tracker.append((code, name, price_str, um, cat_name))

            # Execute bulk updates (fast in 1-2 network roundtrips)
            if to_update_prodotti:
                execute_batch(cur, """
                    UPDATE prodotti 
                    SET nome = %s, prezzo = %s, prezzo_con_simbolo = %s, is_promo_mensile = %s, categoria_id = %s
                    WHERE id = %s
                """, to_update_prodotti, page_size=100)

            # Execute bulk inserts
            if to_insert_prodotti:
                execute_values(cur, """
                    INSERT INTO prodotti (codice, nome, prezzo, prezzo_con_simbolo, is_promo_mensile, categoria_id)
                    VALUES %s RETURNING id, codice, nome
                """, to_insert_prodotti)
                inserted_rows = cur.fetchall()
                for idx, row_ins in enumerate(inserted_rows):
                    code_val, name_val, price_str_val, um_val, cat_name_val = new_prods_tracker[idx]
                    imported_products.append({
                        "id": row_ins['id'],
                        "codice": code_val,
                        "nome": name_val,
                        "prezzo": price_str_val,
                        "um": um_val,
                        "immagine": "",
                        "categoria": cat_name_val,
                        "imageZoom": "1.0",
                        "imagePosX": "50",
                        "imagePosY": "50"
                    })

            # Bulk promozioni_pdf
            to_update_promos = []
            to_insert_promos = []
            now_ts = datetime.utcnow()
            for p in imported_products:
                p_id = p["id"]
                p_price_str = p["prezzo"]
                new_price_label = f"€ {p_price_str} *"
                if p_id in promos_by_prod_id:
                    pr_id = promos_by_prod_id[p_id]["id"]
                    to_update_promos.append((new_price_label, now_ts, scadenza, pr_id))
                else:
                    to_insert_promos.append((p_id, 'promo_mensile', new_price_label, now_ts, scadenza))

            if to_update_promos:
                execute_batch(cur, """
                    UPDATE promozioni_pdf SET prezzo = %s, data_caricamento = %s, scadenza = %s WHERE id = %s
                """, to_update_promos, page_size=100)

            if to_insert_promos:
                execute_values(cur, """
                    INSERT INTO promozioni_pdf (prodotto_id, tipo, prezzo, data_caricamento, scadenza) VALUES %s
                """, to_insert_promos)

            # Per Promo Mensili: NON dividiamo in categorie, nessun banner categoria, nessun logo
            # Carichiamo il preset di default salvato (larghezza, altezza foglio e celle, stili celle, sfondo)
            preset = get_preset_default_dict()
            cell_styles = preset.get("cellStyles", {}) if isinstance(preset.get("cellStyles"), dict) else {}

            p_cols = int(preset.get("cols", 3)) if str(preset.get("cols", "3")).isdigit() else 3
            p_rows = int(preset.get("rows", 3)) if str(preset.get("rows", "3")).isdigit() else 3
            p_gap = int(preset.get("gap", 12)) if str(preset.get("gap", "12")).isdigit() else 12
            p_cell_w = str(preset.get("cellWidth", "380"))
            p_cell_h = str(preset.get("cellHeight", "500"))
            p_larg = str(preset.get("larghezza", "800"))
            p_alt = str(preset.get("altezza", "1100"))
            p_pad_top = str(preset.get("padTop", "10"))
            p_pad_bottom = str(preset.get("padBottom", "10"))
            p_pad_sides = str(preset.get("padSides", "10"))
            p_bg_img = str(preset.get("bgImg", ""))
            p_bg_w = str(preset.get("bgWidth", "100"))
            p_bg_h = str(preset.get("bgHeight", "100"))
            p_bg_x = str(preset.get("bgPosX", "0"))
            p_bg_y = str(preset.get("bgPosY", "0"))
            p_bg_fit = str(preset.get("bgFit", "originale"))
            p_grid_x = str(preset.get("gridX", "40"))
            p_grid_y = str(preset.get("gridY", "100"))
            p_grid_w = str(preset.get("gridWidth", ""))
            p_grid_h = str(preset.get("gridHeight", ""))

            chunk_size = p_cols * p_rows
            doc_pages = []

            for i in range(0, len(imported_products), chunk_size):
                chunk = imported_products[i:i + chunk_size]
                page_dict = {
                    "cols": p_cols,
                    "rows": p_rows,
                    "gap": p_gap,
                    "cellWidth": p_cell_w,
                    "cellHeight": p_cell_h,
                    "larghezza": p_larg,
                    "altezza": p_alt,
                    "padTop": p_pad_top,
                    "padBottom": p_pad_bottom,
                    "padSides": p_pad_sides,
                    "headerH": "0",
                    "headerImg": "",
                    "footerH": "0",
                    "headerFit": "contain",
                    "headerZoom": "1",
                    "bgImg": p_bg_img,
                    "bgWidth": p_bg_w,
                    "bgHeight": p_bg_h,
                    "bgPosX": p_bg_x,
                    "bgPosY": p_bg_y,
                    "bgFit": p_bg_fit,
                    "gridX": p_grid_x,
                    "gridY": p_grid_y,
                    "gridWidth": p_grid_w,
                    "gridHeight": p_grid_h,
                    "categoryTitle": "",
                    "categoryBannerColor": "transparent",
                    "cells": []
                }

                tot_cells = p_cols * p_rows
                for c_idx in range(tot_cells):
                    if c_idx < len(chunk):
                        prod_item = chunk[c_idx]
                        prezzo_val = str(prod_item.get("prezzo", "")).replace("€", "").strip()
                        um_val = str(prod_item.get("um", "PZ")).strip().upper()
                        full_price = f"€ {prezzo_val} / {um_val}" if um_val else f"€ {prezzo_val}"
                        img_path = str(prod_item.get("immagine", ""))

                        cell_data = {
                            "codice": str(prod_item.get("codice", "")),
                            "titolo": str(prod_item.get("nome", "")),
                            "nome": str(prod_item.get("nome", "")),
                            "descrizione": "",
                            "prezzo": full_price,
                            "oldPrice": "",
                            "priceStyle": str(cell_styles.get("priceStyle", "base")),
                            "priceSize": str(cell_styles.get("priceSize", "26")),
                            "priceColor": str(cell_styles.get("priceColor", "#e11d48")),
                            "priceBg": str(cell_styles.get("priceBg", "#ffffff")),
                            "priceCurrency": str(cell_styles.get("priceCurrency", "€")),
                            "priceWeight": str(cell_styles.get("priceWeight", "800")),
                            "layout": str(cell_styles.get("layout", "modern-split")),
                            "textAlign": str(cell_styles.get("textAlign", "start")),
                            "fontFamily": str(cell_styles.get("fontFamily", "inherit")),
                            "fontColor": str(cell_styles.get("fontColor", "#0f172a")),
                            "titleSize": str(cell_styles.get("titleSize", "14")),
                            "titleWeight": str(cell_styles.get("titleWeight", "700")),
                            "titleSpacing": str(cell_styles.get("titleSpacing", "0")),
                            "titleHeight": str(cell_styles.get("titleHeight", "1.2")),
                            "codeSize": str(cell_styles.get("codeSize", "9")),
                            "descSize": str(cell_styles.get("descSize", "10")),
                            "scadenza": str(prod_item.get("scadenza", "")),
                            "scadenzaSize": str(cell_styles.get("scadenzaSize", "12")),
                            "scadenzaY": str(cell_styles.get("scadenzaY", "-2")),
                            "descItalic": str(cell_styles.get("descItalic", "0")),
                            "textUpper": str(cell_styles.get("textUpper", "1")),
                            "borderStyle": str(cell_styles.get("borderStyle", "solid")),
                            "borderColor": str(cell_styles.get("borderColor", "#cbd5e1")),
                            "radius": str(cell_styles.get("radius", "10")),
                            "bgColor": str(cell_styles.get("bgColor", "#ffffff")),
                            "bgTransparent": str(cell_styles.get("bgTransparent", "0")),
                            "shadow": str(cell_styles.get("shadow", "1")),
                            "imageFilter": str(cell_styles.get("imageFilter", "none")),
                            "imageZoom": str(prod_item.get("imageZoom") or "1.0"),
                            "imagePosX": str(prod_item.get("imagePosX") or "50"),
                            "imagePosY": str(prod_item.get("imagePosY") or "50"),
                            "imageRadius": str(cell_styles.get("imageRadius", "8")),
                            "imagePadding": str(cell_styles.get("imagePadding", "4")),
                            "imageAspect": str(cell_styles.get("imageAspect", "contain")),
                            "imgOriginal": img_path,
                            "imgNoBg": img_path,
                            "useNoBg": "1",
                            "showDesc": str(cell_styles.get("showDesc", "0"))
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

            if doc_pages:
                vol_title = f"Promo Mensile {scadenza}" if (scadenza) else f"Promo Mensile {datetime.now().strftime('%m/%Y')}"
                layout_str = json.dumps(doc_pages, ensure_ascii=False)
                
                try:
                    esistente = VolantinoBeta.query.filter_by(tipo="promo_mensile").order_by(VolantinoBeta.id.desc()).first()
                    if not esistente:
                        esistente = VolantinoBeta.query.filter(VolantinoBeta.nome.ilike("%Promo Mensile%")).order_by(VolantinoBeta.id.desc()).first()

                    if esistente:
                        esistente.nome = vol_title
                        esistente.layout_json = layout_str
                        esistente.tipo = "promo_mensile"
                        esistente.aggiornato_il = datetime.utcnow()
                        db.session.commit()
                        volantino_id = esistente.id
                    else:
                        nuovo_v = VolantinoBeta(
                            nome=vol_title,
                            layout_json=layout_str,
                            tipo="promo_mensile"
                        )
                        db.session.add(nuovo_v)
                        db.session.commit()
                        volantino_id = nuovo_v.id
                except Exception as sa_err:
                    print(f"--- [PDF IMPORT] Errore salvataggio SQLAlchemy: {sa_err}, fallback raw SQL ---", flush=True)
                    db.session.rollback()
                    try:
                        cur.execute("SELECT id FROM volantino_beta WHERE tipo = 'promo_mensile' ORDER BY id DESC LIMIT 1")
                        row_exist = cur.fetchone()
                        if row_exist and row_exist.get('id'):
                            volantino_id = row_exist['id']
                            cur.execute("UPDATE volantino_beta SET nome = %s, layout_json = %s, aggiornato_il = CURRENT_TIMESTAMP WHERE id = %s", (vol_title, layout_str, volantino_id))
                        else:
                            cur.execute("""
                                INSERT INTO volantino_beta (nome, layout_json, tipo, creato_il)
                                VALUES (%s, %s, %s, CURRENT_TIMESTAMP)
                                RETURNING id
                            """, (vol_title, layout_str, "promo_mensile"))
                            row_v = cur.fetchone()
                            volantino_id = row_v['id'] if row_v else 1
                    except Exception as raw_e:
                        print(f"Errore fallback SQL: {raw_e}", flush=True)
                        volantino_id = 1
                
                if volantino_id:
                    redirect_url = f"/beta-volantino/{volantino_id}"
                    print(f"--- [PDF IMPORT] Auto-created VolantinoBeta id={volantino_id} with {len(doc_pages)} pages. Redirect URL: {redirect_url} ---", flush=True)

            db_conn.commit()
            print(f"--- [PDF IMPORT] Successfully synced {len(imported_products)} products and created volantino in DB ---", flush=True)
    except Exception as db_err:
        print(f"--- [PDF IMPORT] DB Sync / Volantino Error: {db_err} ---", flush=True)
        import traceback
        traceback.print_exc()
        if not imported_products:
            for p in products:
                imported_products.append({
                    "id": None,
                    "codice": p.get("codice", ""),
                    "nome": p.get("nome", ""),
                    "prezzo": p.get("prezzo_str", str(p.get("prezzo", ""))),
                    "um": p.get("um", "PZ"),
                    "immagine": "",
                    "categoria": p.get("categoria", "OFFERTE"),
                    "imageZoom": "1.0",
                    "imagePosX": "50",
                    "imagePosY": "50"
                })

    return jsonify({
        "status": "ok",
        "message": f"Scansionati e sincronizzati {len(imported_products)} prodotti correttamente! Apertura editor in corso...",
        "products": imported_products,
        "volantino_id": volantino_id,
        "redirect_url": redirect_url
    })

# ----------------------------------------------------------------------
#  CREA VOLANTINO DA WIZARD INPUBLISH (Multi-Foglio, Sfondi & Categorie)
# ----------------------------------------------------------------------
@app.route('/api/crea-volantino-wizard', methods=['POST'])
@login_required
def api_crea_volantino_wizard():
    try:
        data = request.get_json(silent=True) or {}
        titolo = data.get("nome", "").strip() or f"Volantino - {datetime.now().strftime('%d/%m/%Y %H:%M')}"
        tipo = data.get("tipo", "promo_mensile")
        sheets = data.get("sheets", [])
        
        if not sheets:
            return jsonify({"success": False, "message": "Nessun foglio configurato"}), 400
            
        cfg = get_volantini_impostazioni_dict()
        default_logo = cfg.get("default_header_logo", "")

        preset = get_preset_default_dict()
        cell_styles = preset.get("cellStyles", {}) if isinstance(preset.get("cellStyles"), dict) else {}

        media_maps = {}
        try:
            with get_db() as conn_m:
                cur_m = conn_m.cursor()
                media_maps = _load_product_media_maps(cur_m)
        except Exception:
            media_maps = {}

        doc_pages = []
        for s_idx, s in enumerate(sheets):
            cols = int(s.get("cols") or preset.get("cols") or 3)
            rows = int(s.get("rows") or preset.get("rows") or 3)
            gap = int(s.get("gap") or preset.get("gap") or 12)
            bg_url = s.get("bgUrl") or (preset.get("bgImg") if tipo == "promo_mensile" else "")
            cat_title = s.get("categoryTitle", "").strip()
            cat_color = s.get("categoryBannerColor", "#0f172a")
            header_img = s.get("headerImg", "")
            if tipo != "promo_mensile" and not header_img:
                header_img = default_logo
            
            if tipo == "promo_mensile":
                header_img = ""
                header_h = "0"
                cat_title = ""
            else:
                header_h = "90" if (header_img or cat_title) else "70"
            
            page_dict = {
                "cols": cols,
                "rows": rows,
                "gap": gap,
                "larghezza": str(s.get("larghezza") or preset.get("larghezza") or "800"),
                "altezza": str(s.get("altezza") or preset.get("altezza") or "1100"),
                "cellWidth": str(s.get("cellWidth") or preset.get("cellWidth") or "380"),
                "cellHeight": str(s.get("cellHeight") or preset.get("cellHeight") or "500"),
                "padTop": str(s.get("padTop") or preset.get("padTop") or "10"),
                "padBottom": str(s.get("padBottom") or preset.get("padBottom") or "10"),
                "padSides": str(s.get("padSides") or preset.get("padSides") or "10"),
                "headerH": header_h,
                "headerImg": header_img,
                "footerH": "0",
                "headerFit": "contain",
                "headerZoom": "1",
                "bgImg": bg_url,
                "bgWidth": str(preset.get("bgWidth", "100")),
                "bgHeight": str(preset.get("bgHeight", "100")),
                "bgPosX": str(s.get("bgPosX") or preset.get("bgPosX") or "0"),
                "bgPosY": str(s.get("bgPosY") or preset.get("bgPosY") or "0"),
                "bgFit": str(s.get("bgFit") or preset.get("bgFit") or "originale"),
                "gridX": str(s.get("gridX") or preset.get("gridX") or "40"),
                "gridY": str(s.get("gridY") or preset.get("gridY") or "100"),
                "gridWidth": str(s.get("gridWidth") or preset.get("gridWidth") or ""),
                "gridHeight": str(s.get("gridHeight") or preset.get("gridHeight") or ""),
                "categoryTitle": cat_title,
                "categoryBannerColor": cat_color,
                "cells": []
            }
            
            tot_cells = cols * rows
            sheet_products = s.get("products", [])
            
            for c_idx in range(tot_cells):
                if c_idx < len(sheet_products):
                    p = sheet_products[c_idx]
                    prezzo_val = str(p.get("prezzo", "")).replace("€", "").strip()
                    um_val = str(p.get("um", "PZ")).strip().upper()
                    full_price = f"€ {prezzo_val} / {um_val}" if um_val else f"€ {prezzo_val}"
                    
                    price_color = cell_styles.get("priceColor", "#e11d48")
                    if tipo != "promo_mensile":
                        if "pesce" in cat_title.lower() or "pesce" in tipo:
                            price_color = "#0284c7"
                        elif "carne" in cat_title.lower() or "carne" in tipo:
                            price_color = "#e11d48"

                    media_match = _lookup_product_media(
                        media_maps,
                        prod_id=p.get("id") or p.get("prodotto_id"),
                        codice=str(p.get("codice") or ""),
                        nome=str(p.get("nome") or ""),
                    )
                    img_final, zoom_str, pos_x_str, pos_y_str = _resolve_cell_media_with_db(p, media_match)
                        
                    cell_data = {
                        "codice": str(p.get("codice", "")),
                        "titolo": str(p.get("nome", "")),
                        "nome": str(p.get("nome", "")),
                        "descrizione": str(p.get("descrizione", "")),
                        "prezzo": full_price,
                        "oldPrice": "",
                        "priceStyle": str(cell_styles.get("priceStyle", "base")),
                        "priceSize": str(cell_styles.get("priceSize", "26")),
                        "priceColor": str(price_color),
                        "priceBg": str(cell_styles.get("priceBg", "#ffffff")),
                        "priceCurrency": str(cell_styles.get("priceCurrency", "€")),
                        "priceWeight": str(cell_styles.get("priceWeight", "800")),
                        "layout": str(cell_styles.get("layout", "modern-split")),
                        "textAlign": str(cell_styles.get("textAlign", "start")),
                        "fontFamily": str(cell_styles.get("fontFamily", "inherit")),
                        "fontColor": str(cell_styles.get("fontColor", "#0f172a")),
                        "titleSize": str(cell_styles.get("titleSize", "16")),
                        "titleWeight": str(cell_styles.get("titleWeight", "700")),
                        "titleSpacing": str(cell_styles.get("titleSpacing", "0")),
                        "titleHeight": str(cell_styles.get("titleHeight", "1.2")),
                        "codeSize": str(cell_styles.get("codeSize", "9")),
                        "descSize": str(cell_styles.get("descSize", "10")),
                        "scadenza": str(p.get("scadenza", "")),
                        "scadenzaSize": str(cell_styles.get("scadenzaSize", "12")),
                        "scadenzaY": str(cell_styles.get("scadenzaY", "0")),
                        "descItalic": str(cell_styles.get("descItalic", "0")),
                        "textUpper": str(cell_styles.get("textUpper", "1")),
                        "borderStyle": str(cell_styles.get("borderStyle", "solid")),
                        "borderColor": str(cell_styles.get("borderColor", "#cbd5e1")),
                        "radius": str(cell_styles.get("radius", "8")),
                        "bgColor": str(cell_styles.get("bgColor", "#ffffff")),
                        "bgTransparent": str(cell_styles.get("bgTransparent", "0")),
                        "shadow": str(cell_styles.get("shadow", "1")),
                        "imageFilter": str(cell_styles.get("imageFilter", "none")),
                        "imageZoom": zoom_str,
                        "imagePosX": pos_x_str,
                        "imagePosY": pos_y_str,
                        "imageRadius": str(cell_styles.get("imageRadius", "6")),
                        "imagePadding": str(cell_styles.get("imagePadding", "4")),
                        "imageAspect": str(cell_styles.get("imageAspect", "contain")),
                        "img": img_final,
                        "imgOriginal": img_final,
                        "imgNoBg": img_final,
                        "useNoBg": "1",
                        "showDesc": str(cell_styles.get("showDesc", "0"))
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
            
        volantino_target = None
        if tipo == "promo_mensile":
            volantino_target = VolantinoBeta.query.filter_by(tipo="promo_mensile").order_by(VolantinoBeta.id.desc()).first()
            if not volantino_target:
                volantino_target = VolantinoBeta.query.filter(VolantinoBeta.nome.ilike("%Promo Mensile%")).order_by(VolantinoBeta.id.desc()).first()
        elif titolo:
            volantino_target = VolantinoBeta.query.filter_by(nome=titolo).order_by(VolantinoBeta.id.desc()).first()

        if volantino_target:
            volantino_target.nome = titolo
            volantino_target.layout_json = json.dumps(doc_pages, ensure_ascii=False)
            volantino_target.tipo = tipo
            volantino_target.aggiornato_il = datetime.utcnow()
            db.session.commit()
            target_id = volantino_target.id
        else:
            nuovo = VolantinoBeta(
                nome=titolo,
                layout_json=json.dumps(doc_pages, ensure_ascii=False),
                tipo=tipo
            )
            db.session.add(nuovo)
            db.session.commit()
            target_id = nuovo.id
        
        return jsonify({
            "success": True,
            "id": target_id,
            "url": url_for("beta_volantino_modifica", id=target_id)
        })
    except Exception as e:
        db.session.rollback()
        import traceback
        traceback.print_exc()
        return jsonify({"success": False, "message": f"Errore creazione volantino: {str(e)}"}), 500

# ----------------------------------------------------------------------
#  SALVA / AGGIORNA VOLANTINO  (con miniatura)
# ----------------------------------------------------------------------
@app.route('/salva-volantino-beta', methods=['POST'])
@login_required
def salva_volantino_beta():
    try:
        data = request.get_json(silent=True)
        if not data:
            return jsonify({"ok": False, "message": "Payload JSON mancante o troppo grande. Riprova."}), 400
            
        vol_id = data.get("id")
        nome = data.get("nome", "Volantino BETA")
        layout = data.get("layout")
        tipo = data.get("tipo", "volantino")
        thumbnail = data.get("thumbnail")   # base64 da html2canvas
        
        if not layout:
            return jsonify({"ok": False, "message": "Layout mancante nel payload."}), 400
            
        layout_json = json.dumps(layout)
        
        vol = None
        if vol_id:
            try:
                vol = VolantinoBeta.query.get(int(vol_id))
            except Exception:
                vol = None

        if not vol:
            if tipo == "promo_mensile":
                vol = VolantinoBeta.query.filter_by(tipo="promo_mensile").order_by(VolantinoBeta.id.desc()).first()
                if not vol:
                    vol = VolantinoBeta.query.filter(VolantinoBeta.nome.ilike("%Promo Mensile%")).order_by(VolantinoBeta.id.desc()).first()
            elif nome:
                vol = VolantinoBeta.query.filter_by(nome=nome).order_by(VolantinoBeta.id.desc()).first()

        if vol:
            vol.nome = nome
            vol.layout_json = layout_json
            vol.tipo = tipo
            if thumbnail:
                vol.thumbnail = thumbnail
            vol.aggiornato_il = datetime.utcnow()
        else:
            vol = VolantinoBeta(
                nome=nome,
                layout_json=layout_json,
                thumbnail=thumbnail,
                tipo=tipo
            )
            db.session.add(vol)
            
        # Aggiorna foto, zoom e coordinate X/Y globali del prodotto nel database per codice normalizzato
        if isinstance(layout, list):
            try:
                with get_db() as conn:
                    cur = conn.cursor()
                    for page in layout:
                        for cell in page.get("cells", []):
                            code = str(cell.get("codice") or "").strip()
                            titolo_cell = str(cell.get("titolo") or cell.get("nome") or "").strip()
                            img_src = cell.get("img") or cell.get("imgOriginal") or cell.get("imgNoBg") or ""
                            img_filename = _extract_local_product_img_filename(img_src)
                            if not code and (not img_filename or _is_placeholder_product_title(titolo_cell)):
                                continue

                            zoom_val, pos_x_val, pos_y_val = _parse_img_zoom_pos(
                                zoom=cell.get("imageZoom", "1.0"),
                                pos_x=cell.get("imagePosX", "50"),
                                pos_y=cell.get("imagePosY", "50"),
                            )
                            if zoom_val is None:
                                zoom_val = 1.0
                            if pos_x_val is None:
                                pos_x_val = 50
                            if pos_y_val is None:
                                pos_y_val = 50

                            has_custom_dim = bool(img_filename) or abs(zoom_val - 1.0) > 1e-4 or pos_x_val != 50 or pos_y_val != 50
                            _upsert_product_image_meta(
                                cur,
                                conn,
                                codice=code,
                                titolo=titolo_cell,
                                image_filename=img_filename,
                                img_zoom=zoom_val,
                                img_pos_x=pos_x_val,
                                img_pos_y=pos_y_val,
                                allow_create=bool(code and has_custom_dim),
                            )
                    conn.commit()
            except Exception as dberr:
                print(f"Errore aggiornamento coordinate prodotti nel db di produzione: {dberr}")
            
        try:
            db.session.commit()
            return jsonify({"ok": True, "id": vol.id})
        except Exception as sa_err:
            db.session.rollback()
            print(f"Salvataggio SQLAlchemy fallito ({sa_err}), provo raw SQL...", flush=True)
            with get_db() as conn:
                cur = conn.cursor()
                target_id = getattr(vol, 'id', None)
                if target_id:
                    cur.execute("""
                        UPDATE volantino_beta 
                        SET nome = %s, layout_json = %s, tipo = %s, aggiornato_il = CURRENT_TIMESTAMP 
                        WHERE id = %s
                    """, (nome, layout_json, tipo, target_id))
                    conn.commit()
                    return jsonify({"ok": True, "id": target_id})
                else:
                    cur.execute("""
                        INSERT INTO volantino_beta (nome, layout_json, tipo, creato_il)
                        VALUES (%s, %s, %s, CURRENT_TIMESTAMP)
                        RETURNING id
                    """, (nome, layout_json, tipo))
                    row_res = cur.fetchone()
                    new_id = row_res['id'] if row_res else 1
                    conn.commit()
                    return jsonify({"ok": True, "id": new_id})
    except Exception as e:
        db.session.rollback()
        print(f"Errore salvataggio volantino beta: {e}", flush=True)
        return jsonify({"ok": False, "message": f"Errore server: {str(e)}"}), 500

# ============================
# ROUTE: beta_volantino_modifica
# ============================
@app.route('/beta-volantino/<int:id>')
def beta_volantino_modifica(id):
    vol = VolantinoBeta.query.get(id)
    if not vol:
        # Fallback di sicurezza: prova query diretta su database sia su volantino_beta che volantini_beta
        try:
            with get_db() as conn:
                cur = conn.cursor()
                cur.execute("SELECT id, nome, layout_json, thumbnail, tipo FROM volantino_beta WHERE id = %s", (id,))
                row = cur.fetchone()
                if not row:
                    cur.execute("SELECT id, nome, layout_json, thumbnail, tipo FROM volantini_beta WHERE id = %s", (id,))
                    row = cur.fetchone()
                if row:
                    return render_template(
                        '05_beta_volantino/05_beta_volantino.html',
                        volantino_id=row['id'],
                        nome_volantino=row['nome'],
                        layout_json=row['layout_json'],
                        thumbnail=row.get('thumbnail') if isinstance(row, dict) else None,
                        tipo_volantino=row.get('tipo', 'promo_mensile') if isinstance(row, dict) else 'promo_mensile'
                    )
        except Exception as fb_err:
            print(f"Errore fallback caricamento volantino: {fb_err}", flush=True)
        abort(404)

    return render_template(
        '05_beta_volantino/05_beta_volantino.html',
        volantino_id=id,
        nome_volantino=vol.nome,
        layout_json=vol.layout_json,
        thumbnail=vol.thumbnail,
        tipo_volantino=vol.tipo
    )
# ----------------------------------------------------------------------
#  LISTA VOLANTINI
# ----------------------------------------------------------------------

# ============================
# ROUTE: beta_volantino_duplica
# ============================
@app.route('/beta-volantino/duplica/<int:id>')
def beta_volantino_duplica(id):
    vol = VolantinoBeta.query.get_or_404(id)
    nuovo = VolantinoBeta(
        nome=vol.nome + " (Copia)",
        layout_json=vol.layout_json,
        thumbnail=vol.thumbnail,
        tipo=vol.tipo
    )
    db.session.add(nuovo)
    db.session.commit()
    return redirect(url_for('beta_volantino_modifica', id=nuovo.id))
# ----------------------------------------------------------------------
#  ELIMINA VOLANTINO
# ----------------------------------------------------------------------

# ============================
# ROUTE: beta_volantino_elimina
# ============================
@app.route('/beta-volantino/elimina/<int:id>')
def beta_volantino_elimina(id):
    vol = VolantinoBeta.query.get_or_404(id)
    db.session.delete(vol)
    db.session.commit()
    return redirect(url_for('lista_volantini_beta'))
# =========================
# WhatsApp via TWILIO - BLOCCO COMPLETO (per il tuo app.py)
# - Riceve testo su /twilio/webhook (Twilio form-encoded)
# - Gestisce MENU preferenze e salva su DB
# - Admin da WhatsApp: STATS, SEND PESCE..., SEND CARNE..., SEND SCADENZA..., SEND TUTTI...
# - Invio mirato dal tuo pannello /bot (che già hai)
#
# ENV su Render:
#   TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_WHATSAPP_FROM
#   ADMIN_WHATSAPP  (es: "3342380230,393342380230")
#
# NOTE:
# - Questo blocco usa *get_db()* (psycopg2) del tuo progetto.
# =========================
import os
from dotenv import load_dotenv
load_dotenv()
import re
import time
import traceback
from pathlib import Path
from collections import defaultdict
import pdfplumber
from flask import request
from psycopg2.extras import RealDictCursor
import requests
def _normalize_phone(s: str | None) -> str | None:
    if not s:
        return None
    s = str(s).strip()
    s = s.replace("whatsapp:", "").replace("+", "")
    s = s.replace(" ", "").replace("-", "").replace("(", "").replace(")", "")
    s = "".join(ch for ch in s if ch.isdigit())
    if s.startswith("00"):
        s = s[2:]
    return s or None
# ------------------------------------------------------------
# 1) SEND TEXT (WhatsApp via META)
# ------------------------------------------------------------
def send_text(to: str, text: str):
    """
    to: numero in formato '39334xxxxxxx' (senza +)
    """
    to_norm = _normalize_phone(to)
    if not to_norm:
        print("⚠️ send_text: numero non valido:", to)
        return None
    token = (os.getenv("META_WA_TOKEN") or "").strip()
    phone_id = (os.getenv("META_WA_PHONE_NUMBER_ID") or "").strip()
    
    if not token or not phone_id:
        print("Errore: Credenziali Meta non impostate in .env")
        return None
    url = f"https://graph.facebook.com/v17.0/{phone_id}/messages"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }
    payload = {
        "messaging_product": "whatsapp",
        "to": to_norm,
        "type": "text",
        "text": {"body": text}
    }
    
    try:
        r = requests.post(url, headers=headers, json=payload, timeout=10)
        r.raise_for_status()
        print("META SEND OK:", r.json())
        return r.json()
    except Exception as e:
        print("META SEND ERROR:", e)
        if hasattr(e, 'response') and e.response is not None:
            print("META ERROR BODY:", e.response.text)
        return None
# ------------------------------------------------------------
# 2A) PARSING PDF SCADENZE (2° col: codice, 3° col: nome, 4° col: data, ultima: prezzo)
# ------------------------------------------------------------
def parse_scadenze_from_pdf(pdf_path: str) -> list[dict]:
    offers = []
    
    date_re = re.compile(r'(\d{2}[-/. ]\d{2}[-/. ]\d{2,4})')
    code_re = re.compile(r'\b\d{4,10}\b')
    price_re = re.compile(r'((?:\d{1,3}[.,])*\d{1,3}[.,]\d{1,3})')
    
    with pdfplumber.open(pdf_path) as pdf:
        for page_idx, page in enumerate(pdf.pages):
            text = page.extract_text() or ""
            lines = text.splitlines()
            
            for raw in lines:
                row_text = " ".join(raw.strip().split())
                if not row_text:
                    continue
                
                date_matches = date_re.search(row_text)
                if date_matches:
                    scadenza = date_matches.group(1).replace(".", "/")
                    pre_date = row_text[:date_matches.start()].strip()
                    
                    cms = list(code_re.finditer(pre_date))
                    if cms:
                        cm = cms[-1]
                        codice = cm.group(0)
                        nome = pre_date[cm.end():].strip()
                        
                        post_date = row_text[date_matches.end():].strip()
                        p_matches = price_re.findall(post_date)
                        prezzo = p_matches[-1] if p_matches else ""
                        
                        offers.append({
                            "code": codice,
                            "name": nome,
                            "scadenza": scadenza,
                            "price": prezzo,
                            "raw": "[Scadenza]",
                            "page": page_idx
                        })
    return offers
# ------------------------------------------------------------
# 2) PARSING PDF
# ------------------------------------------------------------
# Utilizza la definizione unificata di parse_offers_from_pdf definita sopra.
# ------------------------------------------------------------
# 3) DB HELPERS (psycopg2)
# ------------------------------------------------------------
PHONE_COL_CACHE = {"value": None}
def _detect_phone_column(cur) -> str | None:
    if PHONE_COL_CACHE["value"] is not None:
        return PHONE_COL_CACHE["value"]
    cur.execute("""
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema='public'
          AND table_name='clienti'
    """)
    cols = [r["column_name"] if isinstance(r, dict) else r[0] for r in cur.fetchall()]
    cols_l = [c.lower() for c in cols]
    candidates = [
        "telefono", "cellulare", "whatsapp", "numero", "tel",
        "phone", "mobile", "phone_number", "telefono_whatsapp"
    ]
    for cand in candidates:
        if cand in cols_l:
            PHONE_COL_CACHE["value"] = cols[cols_l.index(cand)]
            print("DEBUG - PHONE COLUMN DETECTED:", PHONE_COL_CACHE["value"])
            return PHONE_COL_CACHE["value"]
    PHONE_COL_CACHE["value"] = None
    print("⚠️ DEBUG - Nessuna colonna telefono trovata in 'clienti'. Colonne:", cols)
    return None
def product_id_by_code_pg(cur, code: str) -> int | None:
    cur.execute("SELECT id FROM prodotti WHERE codice = %s LIMIT 1", (code,))
    row = cur.fetchone()
    if row:
        return row["id"] if isinstance(row, dict) else row[0]
    cur.execute("SELECT id FROM prodotti WHERE codice ILIKE %s LIMIT 1", (f"%{code}%",))
    row = cur.fetchone()
    if row:
        return row["id"] if isinstance(row, dict) else row[0]
    return None
def customer_phones_for_product_pg(cur, prodotto_id: int) -> list[tuple[int, str, str]]:
    phone_col = _detect_phone_column(cur)
    if not phone_col:
        return []
    # Include clienti che attualmente lavorano il prodotto o lo hanno lavorato in precedenza
    q = f"""
        SELECT DISTINCT c.id AS cliente_id, c.nome AS cliente_nome, c.{phone_col} AS phone
        FROM clienti c
        JOIN clienti_prodotti cp ON (cp.cliente_id = c.id OR cp.id_cliente = c.id)
        LEFT JOIN whatsapp_preferenze wp ON wp.cliente_id = c.id
        WHERE (cp.prodotto_id = %s OR cp.id_prodotto = %s)
          AND (cp.lavorato IS TRUE OR cp.potenziale IS TRUE OR cp.lavorato IS NULL OR cp.data_operazione IS NOT NULL)
          AND COALESCE(wp.opt_out, FALSE) = FALSE
        ORDER BY c.id
    """
    cur.execute(q, (prodotto_id, prodotto_id))
    rows = cur.fetchall() or []
    out = []
    for r in rows:
        cid = r["cliente_id"] if isinstance(r, dict) else r[0]
        nome = r["cliente_nome"] if isinstance(r, dict) else r[1]
        phone = r["phone"] if isinstance(r, dict) else r[2]
        phone = _normalize_phone(phone) or ""
        if phone:
            out.append((cid, nome, phone))
    return out

def build_customer_offer_map_pg(cur, offers: list[dict]) -> dict[int, dict]:
    items_by_customer = defaultdict(dict)
    phone_by_customer = {}
    name_by_customer = {}
    
    for o in offers:
        pid = product_id_by_code_pg(cur, o["code"])
        if not pid and o.get("name"):
            # Cerca anche per nome prodotto se il codice numerico differisce leggermente
            nome_cand = o["name"][:15].strip()
            cur.execute("SELECT id FROM prodotti WHERE nome ILIKE %s LIMIT 1", (f"%{nome_cand}%",))
            row_p = cur.fetchone()
            if row_p:
                pid = row_p["id"] if isinstance(row_p, dict) else row_p[0]

        if not pid:
            continue
            
        for cid, nome, phone in customer_phones_for_product_pg(cur, pid):
            phone_by_customer[cid] = phone
            name_by_customer[cid] = nome
            items_by_customer[cid][o["code"]] = o
            
    out = {}
    for cid, by_code in items_by_customer.items():
        items = list(by_code.values())
        items.sort(key=lambda x: str(x.get("code", "")))
        out[cid] = {
            "cliente_id": cid,
            "nome": name_by_customer.get(cid, "Gentile Cliente"),
            "phone": phone_by_customer[cid],
            "items": items
        }
    return out

def format_customer_message(cliente_nome: str, items: list[dict]) -> str:
    nome_pulito = (cliente_nome or "Gentile Cliente").strip()
    lines = [f"👋 Ciao *{nome_pulito}*!\nEcco le migliori offerte e opportunità di oggi sui prodotti dedicati alla tua attività:\n"]
    for o in items[:15]:
        scad_info = f" | ⏳ Scadenza: *{o['scadenza']}*" if o.get("scadenza") else ""
        um_info = f" /{o['um']}" if o.get("um") else ""
        prezzo_str = o.get("price_str") or f"€ {o.get('price', '')}"
        lines.append(f"🔹 *{o['name']}* (Cod. {o['code']})\n   💰 Prezzo speciale: *{prezzo_str}{um_info}*{scad_info}")
    
    if len(items) > 15:
        lines.append(f"\n*(...e altri {len(items)-15} prodotti in offerta)*")
        
    lines.append("\n🚚 Rispondi con il codice o nome del prodotto per ordinarlo subito o bloccare le quantità! 👍")
    return "\n".join(lines)

def send_offers_to_customers_pg(cur, offers: list[dict]) -> tuple[int, int, list[str]]:
    customer_map = build_customer_offer_map_pg(cur, offers)
    sent = 0
    report_lines = []
    for _, payload in customer_map.items():
        phone = payload["phone"]
        nome = payload["nome"]
        text = format_customer_message(nome, payload["items"])
        send_text(phone, text)
        sent += 1
        item_codes = ", ".join([str(it.get('code', '')) for it in payload['items'][:4]])
        if len(payload['items']) > 4:
            item_codes += f" (+{len(payload['items'])-4})"
        report_lines.append(f"• *{nome}*: {len(payload['items'])} prodotti ({item_codes})")
    return sent, len(customer_map), report_lines
# ------------------------------------------------------------
# 4) ADMIN HELPERS
# ------------------------------------------------------------
def _normalize_phone_admin(s: str | None) -> str:
    s = (s or "").strip()
    s = s.replace("+", "").replace(" ", "").replace("-", "").replace("(", "").replace(")", "")
    s = "".join(ch for ch in s if ch.isdigit())
    if s.startswith("00"):
        s = s[2:]
    return s
def _admin_list() -> set[str]:
    raw = os.getenv("ADMIN_WHATSAPP", "")
    admins = set()
    for a in raw.split(","):
        a = _normalize_phone_admin(a)
        if a:
            admins.add(a)
            if len(a) == 10 and not a.startswith("39"):
                admins.add("39" + a)
    return admins
def is_admin(from_number: str | None) -> bool:
    n = _normalize_phone_admin(from_number)
    return n in _admin_list()
# ------------------------------------------------------------
# 5) PREFERENZE DB HELPERS (usati da Twilio webhook + /bot)
# ------------------------------------------------------------
def find_cliente_id_by_phone(cur, phone_norm: str) -> int | None:
    cur.execute("SELECT id FROM clienti WHERE telefono=%s LIMIT 1", (phone_norm,))
    row = cur.fetchone()
    return (row["id"] if isinstance(row, dict) else row[0]) if row else None
def upsert_preferenza(cur, cliente_id: int, scelta: str):
    """
    - PREF_SCADENZA / PREF_PESCE / PREF_CARNE: abilita flag e opt_out=FALSE
    - PREF_STOP: opt_out=TRUE e spegne tutto
    """
    if scelta == "PREF_STOP":
        cur.execute("""
            INSERT INTO whatsapp_preferenze (cliente_id, opt_out, updated_at)
            VALUES (%s, TRUE, NOW())
            ON CONFLICT (cliente_id) DO UPDATE
            SET opt_out=TRUE,
                ricevi_scadenza=FALSE,
                ricevi_pesce=FALSE,
                ricevi_carne=FALSE,
                updated_at=NOW()
        """, (cliente_id,))
        return
    col_map = {
        "PREF_SCADENZA": "ricevi_scadenza",
        "PREF_PESCE": "ricevi_pesce",
        "PREF_CARNE": "ricevi_carne",
    }
    col = col_map.get(scelta)
    if not col:
        return
    cur.execute(f"""
        INSERT INTO whatsapp_preferenze (cliente_id, {col}, opt_out, updated_at)
        VALUES (%s, TRUE, FALSE, NOW())
        ON CONFLICT (cliente_id) DO UPDATE
        SET {col}=TRUE,
            opt_out=FALSE,
            updated_at=NOW()
    """, (cliente_id,))
def mark_whatsapp_linked_by_phone(cur, phone_norm: str):
    try:
        cur.execute("""
            UPDATE clienti
            SET whatsapp_linked = TRUE,
                whatsapp_linked_at = COALESCE(whatsapp_linked_at, NOW())
            WHERE telefono = %s
        """, (phone_norm,))
    except Exception:
        pass
# ------------------------------------------------------------
# 6) SEGMENT WHERE (coerente con /bot)
# ------------------------------------------------------------
def _segment_where(pref: str) -> str:
    pref = (pref or "").lower()
    if pref == "scadenza": return "COALESCE(wp.opt_out, FALSE) = FALSE AND wp.ricevi_scadenza = TRUE"
    if pref == "pesce": return "COALESCE(wp.opt_out, FALSE) = FALSE AND wp.ricevi_pesce = TRUE"
    if pref == "carne": return "COALESCE(wp.opt_out, FALSE) = FALSE AND wp.ricevi_carne = TRUE"
    if pref == "stop": return "wp.opt_out = TRUE"
    if pref == "nessuna": return "wp.cliente_id IS NULL OR (COALESCE(wp.ricevi_scadenza, FALSE) = FALSE AND COALESCE(wp.ricevi_pesce, FALSE) = FALSE AND COALESCE(wp.ricevi_carne, FALSE) = FALSE AND COALESCE(wp.opt_out, FALSE) = FALSE)"
    return "1=1"
# ------------------------------------------------------------
# 7) WEBHOOK META WHATSAPP (testo + preferenze + admin)
# ------------------------------------------------------------

# ============================
# ROUTE: api_genera_promo_cliente
# ============================
@app.route('/api/genera_promo_cliente/<int:cliente_id>', methods=['POST'])
@login_required
def api_genera_promo_cliente(cliente_id):
    try:
        with get_db() as db:
            cur = db.cursor(cursor_factory=RealDictCursor)
            
            # Recuperiamo i prodotti in promo_mensile lavorati da questo cliente
            cur.execute("""
                SELECT p.id, p.codice, p.nome, p.immagine, p.img_zoom, p.img_pos_x, p.img_pos_y,
                       cp.prezzo_offerta, cp.prezzo_attuale
                FROM clienti_prodotti cp
                JOIN prodotti p ON p.id = cp.prodotto_id
                JOIN promozioni_pdf promo ON promo.prodotto_id = p.id
                WHERE cp.cliente_id = %s 
                  AND cp.lavorato = TRUE 
                  AND promo.tipo IN ('mensile', 'promo_mensile')
            """, (cliente_id,))
            prodotti_cliente = cur.fetchall()
            
            if not prodotti_cliente:
                return jsonify(success=False, message="Il cliente non lavora nessun prodotto dell'attuale promo mensile.")
            
            cur.execute("SELECT nome FROM clienti WHERE id = %s", (cliente_id,))
            cline = cur.fetchone()
            cliente_nome = cline['nome'] if cline else "Cliente"
            
            # Generazione layout a blocchi di 9 (3x3)
            doc_pages = []
            for i in range(0, len(prodotti_cliente), 9):
                chunk = prodotti_cliente[i:i+9]
                grid_cells = []
                cell_counter = 1
                for p in chunk:
                    img_path = _format_product_img_url(p.get('immagine') or "")
                    # Usa il prezzo offerta se c'è, altrimenti l'attuale
                    prezzo_val = p['prezzo_offerta'] if p['prezzo_offerta'] else p['prezzo_attuale']
                    prezzo_str = f"€ {prezzo_val}" if prezzo_val else ""
                    
                    grid_cells.append({
                        "id": f"cell_{cell_counter}", "colSpan": 1, "rowSpan": 1,
                        "isHidden": False, "productId": p['id'],
                        "codice": p.get('codice') or "",
                        "name": p['nome'], "price": prezzo_str, "img": img_path,
                        "imageZoom": _format_img_zoom_str(p.get('img_zoom'), "1.0"),
                        "imagePosX": str(int(p['img_pos_x'])) if p.get('img_pos_x') is not None else "50",
                        "imagePosY": str(int(p['img_pos_y'])) if p.get('img_pos_y') is not None else "50",
                        "bgColor": "#ffffff", "nameColor": "#000000", "priceColor": "#e60000"
                    })
                    cell_counter += 1
                
                # Padding
                remainder = len(chunk) % 9
                if remainder != 0:
                    for _ in range(9 - remainder):
                        grid_cells.append({
                            "id": f"cell_{cell_counter}", "colSpan": 1, "rowSpan": 1,
                            "isHidden": False, "productId": None,
                            "name": "", "price": "", "img": "",
                            "bgColor": "#ffffff", "nameColor": "#000000", "priceColor": "#e60000"
                        })
                        cell_counter += 1
                # Leggiamo il template globale se esiste
                import json
                template_path = os.path.join(app.config["UPLOAD_FOLDER_PROMO"], f"promo_template_mensile.json")
                custom_global, custom_header, custom_bg = None, None, None
                if os.path.exists(template_path):
                    try:
                        with open(template_path, "r", encoding="utf-8") as f:
                            tdata = json.load(f)
                            custom_global = tdata.get("global")
                            custom_header = tdata.get("header")
                            custom_bg = tdata.get("background")
                            for c in grid_cells:
                                if custom_global:
                                    if custom_global.get("cellBgColor"): c["bgColor"] = custom_global["cellBgColor"]
                                    if custom_global.get("nameColor"): c["nameColor"] = custom_global["nameColor"]
                                    if custom_global.get("priceColor"): c["priceColor"] = custom_global["priceColor"]
                    except: pass
                
                header_data = custom_header or {
                    "logoSize": 160, "logoPos": "center", "titlePos": "center",
                    "title": f"Promo su Misura - {cliente_nome}",
                    "titleColor": "#0d6efd", "titleSize": 48, "logoUrl": ""
                }
                global_data = custom_global or {
                    "theme": "standard", "cols": 3, "width": 3200, "height": 4500,
                    "gridWidth": 1800, "rowHeight": 0, "gridGap": 15,
                    "paddingSides": 30, "paddingTop": 30, "paddingBottom": 30,
                    "border": True, "bgColor": "#ffffff", "nameSize": 1.0, "priceSize": 1.8
                }
                
                doc_pages.append({
                    "header": header_data, "global": global_data, "background": custom_bg, "grid": grid_cells
                })
                
            layout_json = {"isMultiPage": True, "pages": doc_pages}
            v_name = f"Promo {cliente_nome} - {datetime.today().strftime('%d/%m/%Y %H:%M')}"
            
            cur.execute("INSERT INTO volantino_beta (nome, layout_json, tipo) VALUES (%s, %s, %s) RETURNING id", 
                        (v_name, json.dumps(layout_json), "volantino_cliente"))
            new_vol_id = cur.fetchone()['id']
            db.commit()
            
        return jsonify(success=True, url=url_for('beta_volantino_modifica', id=new_vol_id))
    except Exception as e:
        print(f"Errore creazione volantino promo cliente: {e}")
        return jsonify(success=False, message=str(e))

# ============================
# ROUTE: salva_template_promo
# ============================
@app.route('/api/salva_template_promo', methods=['POST'])
@login_required
def salva_template_promo():
    data = request.json
    tipo = data.get("tipo", "")
    if not tipo.startswith("promo_"):
        return jsonify(success=False, message="Tipo non valido")
    
    tipo_base = tipo.replace("promo_", "")
    template_path = os.path.join(app.config["UPLOAD_FOLDER_PROMO"], f"promo_template_{tipo_base}.json")
    
    try:
        with open(template_path, "w", encoding="utf-8") as f:
            json.dump({
                "global": data.get("global", {}),
                "header": data.get("header", {}),
                "background": data.get("background")
            }, f)
        return jsonify(success=True)
    except Exception as e:
        print(f"Errore salvataggio template promo: {e}")
        return jsonify(success=False, message=str(e))

# ============================
# ROUTE: ping
# ============================
@app.route("/ping", methods=["GET"])
def ping():
    return "pong", 200

# ============================
# ROUTE: api_visite_get_events
# ============================
@app.route('/api/visite/get_events')
@login_required
def api_visite_get_events():
    start_str = request.args.get('start')
    end_str = request.args.get('end')
    
    if not start_str or not end_str:
        return jsonify([])
    # Converti stringhe in date (formato ISO: YYYY-MM-DD)
    try:
        start_date = datetime.fromisoformat(start_str.split('T')[0]).date()
        end_date = datetime.fromisoformat(end_str.split('T')[0]).date()
    except Exception:
        return jsonify([])
    
    events = []
    
    with get_db() as db:
        cur = db.cursor(cursor_factory=RealDictCursor)
        
        # 1. Recupero Visite reali (manuali o confermate)
        cur.execute('''
            SELECT v.id, v.cliente_id, v.data_visita, v.ora_visita, v.completata, v.note, c.nome as cliente_nome 
            FROM visite v 
            JOIN clienti c ON v.cliente_id = c.id 
            WHERE v.data_visita >= %s AND v.data_visita <= %s
        ''', (start_date, end_date))
        rows = cur.fetchall()
        
        # Mappa per evitare duplicati con le ricorrenti (chiave: cliente_id + data)
        real_occupied = set()
        
        for r in rows:
            color = '#10b981' if r['completata'] else '#3b82f6'
            start_dt = str(r['data_visita'])
            if r['ora_visita']:
                start_dt += 'T' + str(r['ora_visita'])
                
            events.append({
                'id': f"real_{r['id']}",
                'title': r['cliente_nome'],
                'start': start_dt,
                'backgroundColor': color,
                'borderColor': color,
                'extendedProps': {
                    'note': r['note'],
                    'completata': r['completata'],
                    'tipo': 'real',
                    'cliente_id': r['cliente_id']
                }
            })
            real_occupied.add((r['cliente_id'], r['data_visita']))
            
        # 2. Generazione Visite ricorrenti (virtuali)
        cur.execute('''
            SELECT id, nome, giorno_visita_standard, ora_visita_standard, frequenza_visita, data_registrazione 
            FROM clienti 
            WHERE giorno_visita_standard IS NOT NULL
        ''')
        clients = cur.fetchall()
        
        for c in clients:
            try:
                target_dow = int(c['giorno_visita_standard'])
            except (ValueError, TypeError):
                continue
            # Mapping dow: 0=Dom, 1=Lun ... 6=Sab (come da template)
            # Python weekday(): 0=Mon ... 6=Sun
            # Conversione a Python dow:
            python_dow = (target_dow - 1) % 7 if target_dow != 0 else 6
            
            curr = start_date
            while curr <= end_date:
                if curr.weekday() == python_dow:
                    # Verifica se c'è già una visita reale per questo cliente/giorno
                    if (c['id'], curr) in real_occupied:
                        curr += timedelta(days=1)
                        continue
                    # Verifica frequenza
                    show = True
                    if c['frequenza_visita'] == 'bisettimanale':
                        ref_date = c['data_registrazione'] or datetime(2026, 1, 1)
                        if hasattr(ref_date, 'date'):
                            ref_date = ref_date.date()
                        delta_weeks = (curr - ref_date).days // 7
                        if delta_weeks % 2 != 0:
                            show = False
                    
                    if show:
                        start_dt = str(curr)
                        if c['ora_visita_standard']:
                            # L'oggetto time in Postgres può essere formattato in stringa
                            ora_str = str(c['ora_visita_standard'])
                            if len(ora_str) == 5: ora_str += ":00" # Assicurati formato HH:MM:SS
                            start_dt += 'T' + ora_str
                        
                        events.append({
                            'id': f"virtual_{c['id']}_{curr}",
                            'title': f"🔄 {c['nome']}",
                            'start': start_dt,
                            'backgroundColor': '#0ea5e9', # Sky blue per virtuali
                            'borderColor': '#0284c7',
                            'editable': False, # Non spostabile se non crei visita reale
                            'extendedProps': {
                                'note': 'Passaggio programmato (automatico)',
                                'completata': False,
                                'tipo': 'virtual',
                                'cliente_id': c['id']
                            }
                        })
                curr += timedelta(days=1)
                
    return jsonify(events)

# ============================
# ROUTE: api_visite_toggle_complete / api_visite_toggle_completata
# ============================
@app.route('/api/visite/toggle_complete/<path:id>', methods=['POST'])
@app.route('/api/visite/toggle_completata/<path:id>', methods=['POST'])
@login_required
def api_visite_toggle_complete(id):
    id_str = str(id).strip()
    with get_db() as db:
        cur = db.cursor()
        if id_str.startswith('giro_'):
            try:
                cid = int(id_str.replace('giro_', ''))
                ora_now = datetime.now().strftime('%H:%M')
                cur.execute("""
                    INSERT INTO visite (cliente_id, data_visita, ora_visita, completata, note)
                    VALUES (%s, CURRENT_DATE, %s, TRUE, %s)
                """, (cid, ora_now, 'Visita completata da giro settimanale'))
                db.commit()
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.is_json:
                    return jsonify({'success': True, 'completata': True})
                flash("Visita registrata come completata!", "success")
                return redirect(url_for('visite_clienti'))
            except Exception as e:
                db.rollback()
                return jsonify({'success': False, 'message': str(e)}), 500
        else:
            try:
                vid = int(id_str)
                cur.execute("UPDATE visite SET completata = NOT COALESCE(completata, FALSE) WHERE id = %s", (vid,))
                db.commit()
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.is_json:
                    return jsonify({'success': True})
                flash("Stato visita aggiornato.", "success")
                return redirect(url_for('visite_clienti'))
            except Exception as e:
                db.rollback()
                return jsonify({'success': False, 'message': str(e)}), 500

# ============================
# ROUTE: ical_visite
# ============================
@app.route('/ical/visite.ics')
def ical_visite():
    token = request.args.get('token')
    if token != 'HorecaCalendar':
         return "Accesso Negato", 403
    from datetime import datetime, timedelta
    calendar_str = "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//Horeca//Gestionale//IT\nCALSCALE:GREGORIAN\nMETHOD:PUBLISH\nX-WR-CALNAME:Visite Horeca\nX-WR-TIMEZONE:Europe/Rome\n"
    
    with get_db() as db:
        cur = db.cursor(cursor_factory=RealDictCursor)
        
        # 1. Visite Reali
        cur.execute('''
            SELECT v.id, v.cliente_id, v.data_visita, v.ora_visita, v.completata, v.note, c.nome as cliente_nome 
            FROM visite v 
            JOIN clienti c ON v.cliente_id = c.id 
        ''')
        rows = cur.fetchall()
        
        exemptions = {}
        
        for r in rows:
            uid = f"real_{r['id']}@horeca"
            summary = f"Visita: {r['cliente_nome']}" + (" (Completata)" if r['completata'] else "")
            desc = r['note'] or ""
            dt_start = r['data_visita'].strftime("%Y%m%d")
            
            # Salva esenzione per le ricorsioni virtuali
            if r['cliente_id'] not in exemptions:
                exemptions[r['cliente_id']] = []
            exemptions[r['cliente_id']].append(dt_start)
            if r['ora_visita']:
                ora_str = str(r['ora_visita'])
                if len(ora_str) == 5: ora_str += ":00"
                dt_start += "T" + ora_str.replace(":", "")
                h_start = datetime.combine(r['data_visita'], datetime.strptime(ora_str, "%H:%M:%S").time())
                dt_end = (h_start + timedelta(hours=1)).strftime("%Y%m%dT%H%M%S")
                calendar_str += f"BEGIN:VEVENT\nUID:{uid}\nDTSTAMP:{datetime.now().strftime('%Y%m%dT%H%M%SZ')}\nDTSTART:{dt_start}\nDTEND:{dt_end}\nSUMMARY:{summary}\nDESCRIPTION:{desc}\nEND:VEVENT\n"
            else:
                dt_end = (r['data_visita'] + timedelta(days=1)).strftime("%Y%m%d")
                calendar_str += f"BEGIN:VEVENT\nUID:{uid}\nDTSTAMP:{datetime.now().strftime('%Y%m%dT%H%M%SZ')}\nDTSTART;VALUE=DATE:{dt_start}\nDTEND;VALUE=DATE:{dt_end}\nSUMMARY:{summary}\nDESCRIPTION:{desc}\nEND:VEVENT\n"
        # 2. Visite Virtuali (Ricorrenti)
        cur.execute('''
            SELECT id, nome, giorno_visita_standard, ora_visita_standard, frequenza_visita, data_registrazione 
            FROM clienti 
            WHERE giorno_visita_standard IS NOT NULL
        ''')
        clients = cur.fetchall()
        for c in clients:
            try:
                target_dow = int(c['giorno_visita_standard'])
            except:
                continue
               
            day_map = {1: 'MO', 2: 'TU', 3: 'WE', 4: 'TH', 5: 'FR', 6: 'SA', 0: 'SU'}
            byday = day_map.get(target_dow, 'MO')
            interval = 2 if c['frequenza_visita'] == 'bisettimanale' else 1
            
            uid = f"virtual_{c['id']}@horeca"
            summary = f"🔄 Visita Standard: {c['nome']}"
            desc = "Passaggio programmato automatico."
            
            py_dow = (target_dow - 1) % 7 if target_dow != 0 else 6
            start_ref = c['data_registrazione'] or datetime(2026, 1, 1)
            # data_registrazione è un datetime nel db o stringa? Facciamo fallback robusto.
            try:
                d_start = start_ref.date() if hasattr(start_ref, 'date') else start_ref
            except:
                d_start = datetime(2026, 1, 1).date()
            while d_start.weekday() != py_dow:
                d_start += timedelta(days=1)
                
            dt_start_str = d_start.strftime("%Y%m%d")
            
            ex_list = exemptions.get(c['id'], [])
            ex_str = ""
            if ex_list:
                ex_str = "EXDATE;VALUE=DATE:" + ",".join(ex_list) + "\n"
            if c['ora_visita_standard']:
                 ora_str = str(c['ora_visita_standard']).replace(":", "")[:4].ljust(4, '0') + "00"
                 dt_start_str += "T" + ora_str
                 calendar_str += f"BEGIN:VEVENT\nUID:{uid}\nDTSTAMP:{datetime.now().strftime('%Y%m%dT%H%M%SZ')}\nDTSTART:{dt_start_str}\nDURATION:PT1H\nRRULE:FREQ=WEEKLY;INTERVAL={interval};BYDAY={byday}\n{ex_str}SUMMARY:{summary}\nDESCRIPTION:{desc}\nEND:VEVENT\n"
            else:
                 calendar_str += f"BEGIN:VEVENT\nUID:{uid}\nDTSTAMP:{datetime.now().strftime('%Y%m%dT%H%M%SZ')}\nDTSTART;VALUE=DATE:{dt_start_str}\nRRULE:FREQ=WEEKLY;INTERVAL={interval};BYDAY={byday}\n{ex_str}SUMMARY:{summary}\nDESCRIPTION:{desc}\nEND:VEVENT\n"
    calendar_str += "END:VCALENDAR"
    from flask import make_response
    response = make_response(calendar_str)
    response.headers["Content-Type"] = "text/calendar; charset=utf-8"
    response.headers["Content-Disposition"] = "inline; filename=visite.ics"
    return response

# ============================
# COMPARATORE PRODOTTI LAVORATI & ANALISI RISPARMIO CLIENTE
# ============================

@app.route('/comparatore')
@login_required
def comparatore_listino():
    cliente_id_param = request.args.get('cliente_id')
    load_id_param = request.args.get('id')
    nuovo_param = request.args.get('nuovo')

    if nuovo_param == '1':
        session.pop('last_comparazione_id', None)
    elif not load_id_param and not cliente_id_param:
        last_id = session.get('last_comparazione_id')
        if last_id:
            load_id_param = str(last_id)

    with get_db() as db:
        cur = db.cursor()

        # Recupera elenco clienti per selezione rapida
        cur.execute("SELECT id, nome, zona FROM clienti ORDER BY nome ASC")
        clienti_list = [dict(c) for c in cur.fetchall()]

        # Recupera catalogo prodotti lavorati / base per autocompletamento rapido
        cur.execute("""
            SELECT p.id, p.nome, p.codice, COALESCE(c.nome, 'Generale') as categoria
            FROM prodotti p
            LEFT JOIN categorie c ON p.categoria_id = c.id
            WHERE COALESCE(p.eliminato, FALSE) = FALSE
            ORDER BY p.nome ASC
            LIMIT 300
        """)
        prodotti_catalogo = [dict(p) for p in cur.fetchall()]

        # Recupera elenco comparazioni salvate
        comparazioni_salvate = []
        try:
            cur.execute("""
                SELECT id, cliente_id, cliente_nome, titolo, note, 
                       totale_volume_kg, totale_attuale_mese, totale_nuovo_mese, 
                       risparmio_mese, risparmio_anno, percentuale_risparmio, 
                       creato_il, aggiornato_il
                FROM comparazioni_listini
                ORDER BY id DESC
                LIMIT 50
            """)
            comparazioni_salvate = [dict(r) for r in cur.fetchall()]
        except Exception as _e:
            print(f"comparazioni_listini fetch error: {_e}")

        # Se richiesto caricamento di una comparazione specifica per ID
        comparazione_caricata = None
        if load_id_param:
            try:
                cur.execute("SELECT * FROM comparazioni_listini WHERE id = %s", (int(load_id_param),))
                row = cur.fetchone()
                if row:
                    comparazione_caricata = dict(row)
                    session['last_comparazione_id'] = comparazione_caricata['id']
                    if isinstance(comparazione_caricata.get('dati_json'), str):
                        try:
                            parsed = json.loads(comparazione_caricata['dati_json'])
                            if isinstance(parsed, dict):
                                comparazione_caricata['prodotti_dettaglio'] = parsed.get('prodotti', [])
                                comparazione_caricata['impostazioni_pdf'] = parsed.get('impostazioni_pdf', {})
                            elif isinstance(parsed, list):
                                comparazione_caricata['prodotti_dettaglio'] = parsed
                                comparazione_caricata['impostazioni_pdf'] = {}
                            else:
                                comparazione_caricata['prodotti_dettaglio'] = []
                                comparazione_caricata['impostazioni_pdf'] = {}
                        except Exception:
                            comparazione_caricata['prodotti_dettaglio'] = []
                            comparazione_caricata['impostazioni_pdf'] = {}
            except Exception as _e:
                print(f"Errore caricamento comparazione {load_id_param}: {_e}")

        # Se selezionato cliente specifico via query param
        cliente_preselezionato = None
        if cliente_id_param:
            try:
                cur.execute("SELECT id, nome, zona FROM clienti WHERE id = %s", (int(cliente_id_param),))
                c_row = cur.fetchone()
                if c_row:
                    cliente_preselezionato = dict(c_row)
            except Exception:
                pass

            # Recupera SEMPRE i prodotti assegnati al cliente in clienti_prodotti (lavorati o con prezzi)
            prodotti_cp = []
            try:
                cur.execute("""
                    SELECT p.id, p.nome, p.codice, p.prezzo, cp.prezzo_attuale, cp.prezzo_offerta
                    FROM clienti_prodotti cp
                    JOIN prodotti p ON cp.prodotto_id = p.id
                    WHERE cp.cliente_id = %s AND COALESCE(p.eliminato, FALSE) = FALSE
                    ORDER BY p.nome ASC
                """, (int(cliente_id_param),))
                for r in (cur.fetchall() or []):
                    prodotti_cp.append({
                        "id": r['id'],
                        "nome": r['nome'],
                        "codice": r['codice'] or '',
                        "volume_kg": 0.0,
                        "prezzo_attuale": float(r['prezzo_attuale'] or 0.0),
                        "prezzo_nostro": float(r['prezzo_offerta'] or r['prezzo'] or 0.0)
                    })
            except Exception as _e_cp:
                print(f"Errore caricamento prodotti clienti_prodotti: {_e_cp}")

            # SE NON C'E' UN ID SPECIFICO, CARICA L'ULTIMO LISTINO SALVATO PER QUESTO CLIENTE!
            if not comparazione_caricata:
                try:
                    cur.execute("""
                        SELECT * FROM comparazioni_listini 
                        WHERE cliente_id = %s 
                        ORDER BY aggiornato_il DESC, id DESC 
                        LIMIT 1
                    """, (int(cliente_id_param),))
                    row_comp = cur.fetchone()
                    if row_comp:
                        comparazione_caricata = dict(row_comp)
                        if isinstance(comparazione_caricata.get('dati_json'), str):
                            try:
                                parsed = json.loads(comparazione_caricata['dati_json'])
                                if isinstance(parsed, dict):
                                    comparazione_caricata['prodotti_dettaglio'] = parsed.get('prodotti', [])
                                    comparazione_caricata['impostazioni_pdf'] = parsed.get('impostazioni_pdf', {})
                                elif isinstance(parsed, list):
                                    comparazione_caricata['prodotti_dettaglio'] = parsed
                                    comparazione_caricata['impostazioni_pdf'] = {}
                                else:
                                    comparazione_caricata['prodotti_dettaglio'] = []
                                    comparazione_caricata['impostazioni_pdf'] = {}
                            except Exception:
                                comparazione_caricata['prodotti_dettaglio'] = []
                                comparazione_caricata['impostazioni_pdf'] = {}

                        # MERGE con i prodotti assegnati al cliente in anagrafica: non perdere mai i nuovi assegnati!
                        prods_esistenti = comparazione_caricata.get('prodotti_dettaglio', [])
                        ids_in = {p.get('id') for p in prods_esistenti if isinstance(p, dict) and p.get('id')}
                        nomi_in = {str(p.get('nome', '')).lower().strip() for p in prods_esistenti if isinstance(p, dict) and p.get('nome')}
                        for pcp in prodotti_cp:
                            if pcp['id'] not in ids_in and pcp['nome'].lower().strip() not in nomi_in:
                                prods_esistenti.append(pcp)
                        if not prods_esistenti and prodotti_cp:
                            prods_esistenti = prodotti_cp
                        comparazione_caricata['prodotti_dettaglio'] = prods_esistenti
                    else:
                        c_nome = cliente_preselezionato['nome'] if cliente_preselezionato else 'Cliente'
                        comparazione_caricata = {
                            'id': None,
                            'cliente_id': int(cliente_id_param),
                            'cliente_nome': c_nome,
                            'titolo': f"Offerta Prodotti Lavorati - {c_nome}",
                            'note': '',
                            'prodotti_dettaglio': prodotti_cp,
                            'impostazioni_pdf': {}
                        }
                except Exception as _e_cc:
                    print(f"Errore caricamento listino cliente {cliente_id_param}: {_e_cc}")

    return render_template(
        '07_comparatore/01_comparatore.html',
        clienti=clienti_list,
        prodotti_catalogo=prodotti_catalogo,
        comparazioni_salvate=comparazioni_salvate,
        comparazione_caricata=comparazione_caricata,
        cliente_preselezionato=cliente_preselezionato
    )


def assicura_prodotto_e_assegna_cliente(cur, nome: str, codice: str = None, prezzo_nostro = None, prezzo_attuale = None, cliente_id: int = None, db = None, cache_prod_codice = None, cache_prod_nome = None, cache_cat = None, cache_cp = None):
    """
    Verifica se il prodotto è presente nel catalogo ('prodotti').
    Se NON è presente:
      - Riconosce la categoria appropriata (Carne, Ittico, Verdure, Alimentari, ecc.).
      - Lo inserisce in 'prodotti' con prezzo, prezzo_con_simbolo, categoria e eliminato=FALSE.
    Se cliente_id è specificato:
      - Assegna il prodotto in 'clienti_prodotti' con lavorato=TRUE, prezzo_offerta=prezzo_nostro, prezzo_attuale=prezzo_attuale.
    Ritorna: (prodotto_id, is_nuovo, is_assegnato)
    """
    nome_clean = (nome or '').strip()
    codice_clean = (codice or '').strip() if codice else None

    if not nome_clean and not codice_clean:
        return None, False, False

    if not nome_clean and codice_clean:
        nome_clean = f"Articolo {codice_clean}"

    pid = None

    # 1. Ricerca prodotto esistente per codice (in cache o DB)
    if codice_clean:
        if cache_prod_codice is not None and codice_clean in cache_prod_codice:
            pid = cache_prod_codice[codice_clean]
        else:
            try:
                cur.execute("SELECT id, nome, codice, categoria_id, prezzo FROM prodotti WHERE codice = %s AND COALESCE(eliminato, FALSE) = FALSE LIMIT 1", (codice_clean,))
                r = cur.fetchone()
                if r:
                    pid = r['id']
                    if cache_prod_codice is not None:
                        cache_prod_codice[codice_clean] = pid
            except Exception as _ce:
                print(f"Errore ricerca prodotto per codice {codice_clean}: {_ce}")

    # 2. Ricerca prodotto esistente per nome (in cache o DB)
    if not pid and nome_clean:
        nl_lookup = nome_clean.lower().strip()
        if cache_prod_nome is not None and nl_lookup in cache_prod_nome:
            pid = cache_prod_nome[nl_lookup]
        else:
            try:
                cur.execute("SELECT id, nome, codice, categoria_id, prezzo FROM prodotti WHERE LOWER(TRIM(nome)) = LOWER(TRIM(%s)) AND COALESCE(eliminato, FALSE) = FALSE LIMIT 1", (nome_clean,))
                r = cur.fetchone()
                if r:
                    pid = r['id']
                    if cache_prod_nome is not None:
                        cache_prod_nome[nl_lookup] = pid
            except Exception as _ne:
                print(f"Errore ricerca prodotto per nome {nome_clean}: {_ne}")

    is_nuovo = False
    p_nostro_float = None
    if prezzo_nostro is not None:
        try:
            val = float(prezzo_nostro)
            if val > 0:
                p_nostro_float = round(val, 2)
        except (ValueError, TypeError):
            pass

    p_attuale_float = None
    if prezzo_attuale is not None:
        try:
            val = float(prezzo_attuale)
            if val > 0:
                p_attuale_float = round(val, 2)
        except (ValueError, TypeError):
            pass

    # 3. Se NON esiste sul sito, crealo subito nel catalogo ('prodotti') dentro una delle 5 categorie ufficiali!
    if not pid:
        is_nuovo = True
        cat_id = None
        try:
            cat_id, _ = _resolve_canonical_cat_id_app(db, "", nome_clean, cat_cache=cache_cat, cur=cur)
        except Exception as _ce:
            print(f"Warning rilevamento categoria per {nome_clean}: {_ce}")

        prz_str = f"€ {p_nostro_float:.2f}" if p_nostro_float is not None else None
        try:
            try:
                cur.execute("SAVEPOINT sp_ins_prod")
            except Exception:
                pass
            cur.execute("""
                INSERT INTO prodotti (codice, nome, prezzo, prezzo_con_simbolo, categoria_id, eliminato, is_promo_mensile)
                VALUES (%s, %s, %s, %s, %s, FALSE, FALSE)
                RETURNING id
            """, (codice_clean, nome_clean, p_nostro_float, prz_str, cat_id))
            row_ins = cur.fetchone()
            if row_ins and 'id' in row_ins:
                pid = row_ins['id']
            try:
                cur.execute("RELEASE SAVEPOINT sp_ins_prod")
            except Exception:
                pass
        except Exception as _ie:
            print(f"Errore creazione prodotto {nome_clean}: {_ie}")
            try:
                cur.execute("ROLLBACK TO SAVEPOINT sp_ins_prod")
            except Exception:
                pass
            try:
                if codice_clean:
                    cur.execute("SELECT id FROM prodotti WHERE codice = %s LIMIT 1", (codice_clean,))
                else:
                    cur.execute("SELECT id FROM prodotti WHERE LOWER(TRIM(nome)) = LOWER(TRIM(%s)) LIMIT 1", (nome_clean,))
                row_f = cur.fetchone()
                if row_f:
                    pid = row_f['id']
            except Exception:
                pass

        if pid:
            if cache_prod_codice is not None and codice_clean:
                cache_prod_codice[codice_clean] = pid
            if cache_prod_nome is not None and nome_clean:
                cache_prod_nome[nome_clean.lower().strip()] = pid
    else:
        # Se il prodotto esiste già, aggiorniamo il prezzo se prima non lo aveva
        if p_nostro_float is not None:
            try:
                cur.execute("""
                    UPDATE prodotti
                    SET prezzo = COALESCE(prezzo, %s),
                        prezzo_con_simbolo = COALESCE(prezzo_con_simbolo, %s)
                    WHERE id = %s
                """, (p_nostro_float, f"€ {p_nostro_float:.2f}", pid))
            except Exception:
                pass

    # 4. Assegnazione al cliente in 'clienti_prodotti' con lavorato = TRUE
    is_assegnato = False
    if cliente_id and pid:
        try:
            c_id_int = int(cliente_id)
            if cache_cp is not None:
                has_cp = pid in cache_cp
            else:
                cur.execute("""
                    SELECT cliente_id, prodotto_id
                    FROM clienti_prodotti
                    WHERE cliente_id = %s AND prodotto_id = %s
                """, (c_id_int, pid))
                has_cp = bool(cur.fetchone())

            if has_cp:
                cur.execute("""
                    UPDATE clienti_prodotti
                    SET lavorato = TRUE,
                        prezzo_offerta = COALESCE(%s, prezzo_offerta),
                        prezzo_attuale = CASE WHEN %s > 0 THEN %s ELSE prezzo_attuale END,
                        data_operazione = CURRENT_TIMESTAMP
                    WHERE cliente_id = %s AND prodotto_id = %s
                """, (p_nostro_float, (p_attuale_float or 0.0), p_attuale_float, c_id_int, pid))
                is_assegnato = True
            else:
                try:
                    cur.execute("SAVEPOINT sp_ins_cp")
                except Exception:
                    pass
                try:
                    cur.execute("""
                        INSERT INTO clienti_prodotti (
                            cliente_id, prodotto_id,
                            lavorato, prezzo_offerta, prezzo_attuale, data_operazione
                        ) VALUES (
                            %s, %s,
                            TRUE, %s, %s, CURRENT_TIMESTAMP
                        )
                    """, (c_id_int, pid, p_nostro_float, p_attuale_float))
                    try:
                        cur.execute("RELEASE SAVEPOINT sp_ins_cp")
                    except Exception:
                        pass
                    is_assegnato = True
                except Exception:
                    try:
                        cur.execute("ROLLBACK TO SAVEPOINT sp_ins_cp")
                    except Exception:
                        pass
                    cur.execute("""
                        UPDATE clienti_prodotti
                        SET lavorato = TRUE,
                            prezzo_offerta = COALESCE(%s, prezzo_offerta),
                            prezzo_attuale = CASE WHEN %s > 0 THEN %s ELSE prezzo_attuale END,
                            data_operazione = CURRENT_TIMESTAMP
                        WHERE cliente_id = %s AND prodotto_id = %s
                    """, (p_nostro_float, (p_attuale_float or 0.0), p_attuale_float, c_id_int, pid))
                    is_assegnato = True
                
                if cache_cp is not None:
                    cache_cp.add(pid)
        except Exception as _cpe:
            print(f"Errore assegnazione cliente {cliente_id} / prodotto {pid}: {_cpe}")

    return pid, is_nuovo, is_assegnato


def parse_pdf_o_testo_comparatore(file_path: str = None, raw_text: str = None, cliente_id: int = None, cur=None) -> list[dict]:
    results = []
    seen = set()

    reject_keywords = [
        'spett.le', 'ordine del', 'codice art', 'descrizione um', 'pag.', 'pagina',
        'totale imponibile', 'totale documento', 'iva %', 'vettore', 'trasporto',
        'causale', 'banca', 'iban', 'sconto cassa', 'subtotale', 'capitale sociale',
        'condizioni di vendita', 'r.e.a.', 'partita iva', 'c.f. / p.iva'
    ]

    # Pattern per codice articolo (solo cifre o alfanumerico con cifre)
    code_pattern = r'(\d{3,12}|(?=[A-Z0-9\.\-_]*\d)[A-Z0-9\.\-_]{3,15})'

    # 1. Regex ordini / fatture / DDT (Codice, Descrizione, UM, Qtà, Prezzo, extra...)
    # es: 00150564 COPPA SUINO S/O KG2,5 S/V F EU KG 2,500 6,53 2.5 10
    # es: 12151050 TESTE/CARAPACI GAMBERI ROSA KG2 C KG 12,000 5,51 2.0 10
    order_regex = re.compile(
        r'^\s*' + code_pattern + r'\s+'
        r'(.+?)\s+'
        r'(KG|PZ|CT|LT|GR|CF|CONF|BT|VAS)\s+'
        r'(\d{1,5}(?:[.,]\d{1,3})?)\s+'
        r'(?:€\s*)?(\d{1,5}[.,]\d{2})'
        r'(?:\s+[\d.,]+)*\s*$',
        re.IGNORECASE
    )

    # 2. Regex promozioni / listini (Codice, Descrizione, eventuale UM, Prezzo)
    # es: 01000013 PARMIGIANO REGGIANO DOP 24M 1/8 KG4,5 SV KG € 23,30
    promo_regex = re.compile(
        r'^\s*' + code_pattern + r'\s+'
        r'(.+?)'
        r'(?:\s+(KG|PZ|CT|LT|GR|CF|CONF|BT|VAS))?\s*'
        r'(?:€\s*)?'
        r'(\d{1,5}[.,]\d{2})'
        r'\s*(?:€|euro|/kg|/pz)?'
        r'(?:\s+[\d.,]+)?\s*$',
        re.IGNORECASE
    )

    # 3. Regex generica per righe senza codice (Descrizione, eventuale UM, Prezzo)
    # es: Acqua Minerale Naturale 1L 0.50
    # es: Tagliata di Scottona 18.90 €/kg
    no_code_regex = re.compile(
        r'^\s*([A-Za-zÀ-ÖØ-öø-ÿ0-9\s\/\(\)\'\.\,\-\+]{3,60}?)\s+'
        r'(?:(KG|PZ|CT|LT|GR|CF|CONF|BT|VAS)\s+)?'
        r'(?:€\s*)?(\d{1,5}[.,]\d{2})\s*(?:€)?'
        r'(?:\s*[/](?:kg|pz|ct|lt))?\s*$',
        re.IGNORECASE
    )

    lines = []
    tables = []

    if file_path and os.path.exists(file_path):
        try:
            with pdfplumber.open(file_path) as pdf:
                for page in pdf.pages:
                    txt = page.extract_text() or ""
                    lines.extend(txt.splitlines())
                    t = page.extract_tables() or []
                    tables.extend(t)
        except Exception as e:
            print(f"pdfplumber read error: {e}")

    if raw_text:
        lines.extend(raw_text.splitlines())

    for raw in lines:
        line = " ".join(raw.strip().split())
        if not line or len(line) < 4:
            continue

        lower = line.lower()
        if any(kw in lower for kw in reject_keywords):
            continue

        # Check 1: Ordine / DDT
        m1 = order_regex.match(line)
        if m1:
            cod, nome, um, qta_str, prz_str = m1.groups()
            try:
                prz = float(prz_str.replace(',', '.'))
                qta = float(qta_str.replace(',', '.'))
                key = (cod or nome).lower().strip()
                if key not in seen and prz > 0:
                    seen.add(key)
                    results.append({
                        "id": None,
                        "codice": cod,
                        "nome": nome.strip(),
                        "um": um.upper(),
                        "volume_kg": round(qta, 2) if um.upper() == 'KG' else round(qta, 1),
                        "prezzo_nostro": round(prz, 2),
                        "prezzo_attuale": 0.0
                    })
                    continue
            except Exception:
                pass

        # Check 2: Promo / Listino
        m2 = promo_regex.match(line)
        if m2:
            cod, nome, um, prz_str = m2.groups()
            try:
                prz = float(prz_str.replace(',', '.'))
                key = (cod or nome).lower().strip()
                if key not in seen and prz > 0 and len(nome.strip()) > 2:
                    seen.add(key)
                    results.append({
                        "id": None,
                        "codice": cod,
                        "nome": nome.strip(),
                        "um": (um or 'KG').upper(),
                        "volume_kg": 0.0,
                        "prezzo_nostro": round(prz, 2),
                        "prezzo_attuale": 0.0
                    })
                    continue
            except Exception:
                pass

        # Check 3: Senza codice
        m3 = no_code_regex.match(line)
        if m3:
            nome, um, prz_str = m3.groups()
            try:
                prz = float(prz_str.replace(',', '.'))
                key = nome.lower().strip()
                if key not in seen and prz > 0 and len(nome.strip()) > 2:
                    if not any(sw in nome.lower() for sw in ['via ', 'piazza ', 'viale ', 'corso ', 's.r.l.', 'srl', 's.p.a.', 'telefono', 'tel.']):
                        seen.add(key)
                        results.append({
                            "id": None,
                            "codice": "",
                            "nome": nome.strip(),
                            "um": (um or 'KG').upper(),
                            "volume_kg": 0.0,
                            "prezzo_nostro": round(prz, 2),
                            "prezzo_attuale": 0.0
                        })
                        continue
            except Exception:
                pass

    # Fallback su estrazione tabelle
    if not results and tables:
        for table in tables:
            if not table or len(table) < 2:
                continue
            headers = [str(c or '').strip().lower() for c in table[0]]
            col_cod = next((i for i, h in enumerate(headers) if 'cod' in h or 'art' in h), None)
            col_desc = next((i for i, h in enumerate(headers) if 'desc' in h or 'prod' in h or 'nome' in h), None)
            col_um = next((i for i, h in enumerate(headers) if 'um' in h or 'u.m' in h), None)
            col_qta = next((i for i, h in enumerate(headers) if 'qt' in h or 'vol' in h), None)
            col_prz = next((i for i, h in enumerate(headers) if 'prez' in h or 'list' in h or '€' in h), None)

            for row in table[1:]:
                if not row:
                    continue
                cod = str(row[col_cod]).strip() if col_cod is not None and col_cod < len(row) and row[col_cod] else ''
                desc = str(row[col_desc]).strip() if col_desc is not None and col_desc < len(row) and row[col_desc] else ''
                um = str(row[col_um]).strip().upper() if col_um is not None and col_um < len(row) and row[col_um] else 'KG'
                qta_raw = str(row[col_qta]).strip() if col_qta is not None and col_qta < len(row) and row[col_qta] else '0'
                prz_raw = str(row[col_prz]).strip() if col_prz is not None and col_prz < len(row) and row[col_prz] else ''

                if not desc and cod:
                    desc = cod
                if not desc:
                    continue

                m = re.search(r'(\d+[.,]\d{2})', prz_raw)
                if m:
                    try:
                        prz = float(m.group(1).replace(',', '.'))
                        qta = 0.0
                        mq = re.search(r'(\d+(?:[.,]\d+)?)', qta_raw)
                        if mq:
                            qta = float(mq.group(1).replace(',', '.'))
                        key = (cod or desc).lower().strip()
                        if key not in seen and prz > 0:
                            seen.add(key)
                            results.append({
                                "id": None,
                                "codice": cod,
                                "nome": desc,
                                "um": um or 'KG',
                                "volume_kg": round(qta, 2) if um == 'KG' else round(qta, 1),
                                "prezzo_nostro": round(prz, 2),
                                "prezzo_attuale": 0.0
                            })
                    except Exception:
                        pass

    # Matching con database prodotti e storico cliente
    if cur and results:
        for item in results:
            pid = None
            if item.get("codice"):
                cur.execute("SELECT id, nome, codice, prezzo FROM prodotti WHERE codice = %s LIMIT 1", (item["codice"],))
                p_row = cur.fetchone()
                if p_row:
                    pid = p_row["id"]
                    item["id"] = pid
                    if p_row.get("nome"):
                        item["nome"] = p_row["nome"]

            if not pid and item.get("nome"):
                cur.execute("SELECT id, nome, codice, prezzo FROM prodotti WHERE LOWER(TRIM(nome)) = LOWER(TRIM(%s)) LIMIT 1", (item["nome"],))
                p_row = cur.fetchone()
                if p_row:
                    pid = p_row["id"]
                    item["id"] = pid
                    if p_row.get("nome"):
                        item["nome"] = p_row["nome"]
                    if not item.get("codice") and p_row.get("codice"):
                        item["codice"] = p_row["codice"]

            if cliente_id and pid:
                try:
                    cur.execute("""
                        SELECT prezzo_attuale, prezzo_offerta 
                        FROM clienti_prodotti 
                        WHERE cliente_id = %s AND prodotto_id = %s
                    """, (int(cliente_id), pid))
                    cp_row = cur.fetchone()
                    if cp_row and cp_row.get("prezzo_attuale"):
                        pa = float(cp_row["prezzo_attuale"])
                        if pa > 0:
                            item["prezzo_attuale"] = round(pa, 2)
                except Exception:
                    pass

    return results


@app.route('/api/comparatore/carica_pdf', methods=['POST'])
@login_required
def api_comparatore_carica_pdf():
    try:
        testo_listino = request.form.get('testo_listino') or (request.json.get('testo_listino') if request.is_json else None)
        pdf_file = request.files.get('pdf_file') or request.files.get('file')

        if not pdf_file and not testo_listino:
            return jsonify({"ok": False, "message": "Nessun file PDF o testo caricato."}), 400

        cliente_id = request.form.get('cliente_id') or (request.json.get('cliente_id') if request.is_json else None)
        try:
            cliente_id = int(cliente_id) if cliente_id else None
        except (ValueError, TypeError):
            cliente_id = None

        file_path = None
        if pdf_file and pdf_file.filename:
            if not pdf_file.filename.lower().endswith('.pdf'):
                return jsonify({"ok": False, "message": "Il file caricato non è in formato PDF (.pdf)."}), 400

            filename = werkzeug.utils.secure_filename(pdf_file.filename)
            upload_dir = os.path.join(app.static_folder, 'uploads', 'comparatore_pdf')
            os.makedirs(upload_dir, exist_ok=True)
            unique_name = f"comp_{int(time.time())}_{filename}"
            file_path = os.path.join(upload_dir, unique_name)
            pdf_file.save(file_path)

        with get_db() as db:
            cur = db.cursor()
            prodotti = parse_pdf_o_testo_comparatore(file_path=file_path, raw_text=testo_listino, cliente_id=cliente_id, cur=cur)

            # Se i prodotti non sono presenti sul sito, caricali sul sito ('prodotti') e assegnali al cliente come lavorati!
            nuovi_catalogo = 0
            assegnati_cliente = 0
            for item in prodotti:
                nome_p = (item.get('nome') or '').strip()
                codice_p = (item.get('codice') or '').strip()
                prz_n = item.get('prezzo_nostro')
                prz_a = item.get('prezzo_attuale')

                pid, is_new, is_ass = assicura_prodotto_e_assegna_cliente(
                    cur=cur,
                    nome=nome_p,
                    codice=codice_p,
                    prezzo_nostro=prz_n,
                    prezzo_attuale=prz_a,
                    cliente_id=cliente_id,
                    db=db
                )
                if pid:
                    item['id'] = pid
                if is_new:
                    nuovi_catalogo += 1
                if is_ass:
                    assegnati_cliente += 1

            db.commit()

        if not prodotti:
            is_scanned = False
            if file_path:
                try:
                    with pdfplumber.open(file_path) as p:
                        txt_check = "".join(page.extract_text() or "" for page in p.pages).strip()
                        if len(txt_check) < 20:
                            is_scanned = True
                except Exception:
                    pass

            if is_scanned:
                return jsonify({
                    "ok": False,
                    "message": "Il PDF sembra essere una scansione/immagine senza testo selezionabile. Puoi incollare direttamente la lista prodotti nel tab 'Incolla Testo'!"
                }), 422
            else:
                return jsonify({
                    "ok": False,
                    "message": "Nessun prodotto o prezzo valido identificato nel documento. Puoi incollare direttamente il testo o la lista prodotti nel tab 'Incolla Testo'."
                }), 422

        msg_parts = [f"Caricati con successo {len(prodotti)} prodotti! Prezzi inseriti in 'Nostro Prezzo'."]
        if nuovi_catalogo > 0:
            msg_parts.append(f"{nuovi_catalogo} nuovi prodotti aggiunti al catalogo del sito.")
        if cliente_id and assegnati_cliente > 0:
            msg_parts.append(f"{assegnati_cliente} prodotti assegnati al cliente come lavorati.")
        success_msg = " ".join(msg_parts)

        return jsonify({
            "ok": True,
            "count": len(prodotti),
            "prodotti": prodotti,
            "nuovi_catalogo": nuovi_catalogo,
            "assegnati_cliente": assegnati_cliente,
            "message": success_msg
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"ok": False, "message": f"Errore caricamento ed elaborazione: {str(e)}"}), 500


@app.route('/api/comparatore/salva', methods=['POST'])
@login_required
def api_comparatore_salva():
    try:
        data = request.get_json(silent=True) or {}
        comp_id = data.get('id')
        cliente_id = data.get('cliente_id')
        cliente_nome = data.get('cliente_nome', '').strip() or "Cliente Senza Nome"
        titolo = data.get('titolo', '').strip() or f"Comparativo Listino - {cliente_nome}"
        note = data.get('note', '').strip()
        totale_volume_kg = float(data.get('totale_volume_kg', 0) or 0)
        totale_attuale_mese = float(data.get('totale_attuale_mese', 0) or 0)
        totale_nuovo_mese = float(data.get('totale_nuovo_mese', 0) or 0)
        risparmio_mese = float(data.get('risparmio_mese', 0) or 0)
        risparmio_anno = float(data.get('risparmio_anno', 0) or 0)
        percentuale_risparmio = float(data.get('percentuale_risparmio', 0) or 0)
        prodotti = data.get('prodotti', [])
        impostazioni_pdf = data.get('impostazioni_pdf', {})

        payload_dati = {
            'prodotti': prodotti,
            'impostazioni_pdf': impostazioni_pdf
        }
        dati_json = json.dumps(payload_dati, ensure_ascii=False)

        with get_db() as db:
            cur = db.cursor()

            # Assicurati che la tabella comparazioni_listini esista
            cur.execute("""
                CREATE TABLE IF NOT EXISTS comparazioni_listini (
                    id SERIAL PRIMARY KEY,
                    cliente_id INTEGER REFERENCES clienti(id) ON DELETE SET NULL,
                    cliente_nome TEXT NOT NULL,
                    titolo TEXT NOT NULL,
                    note TEXT,
                    totale_volume_kg REAL DEFAULT 0,
                    totale_attuale_mese REAL DEFAULT 0,
                    totale_nuovo_mese REAL DEFAULT 0,
                    risparmio_mese REAL DEFAULT 0,
                    risparmio_anno REAL DEFAULT 0,
                    percentuale_risparmio REAL DEFAULT 0,
                    dati_json TEXT NOT NULL,
                    creato_il TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    aggiornato_il TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            target_id = None
            if comp_id:
                try:
                    # Verifica che comp_id appartenga allo stesso cliente, per evitare che cambiando cliente si sovrascriva la comparazione precedente
                    if cliente_id:
                        cur.execute("SELECT cliente_id FROM comparazioni_listini WHERE id = %s", (int(comp_id),))
                        row_chk = cur.fetchone()
                        if row_chk:
                            old_cid = row_chk.get('cliente_id')
                            if old_cid and int(old_cid) != int(cliente_id):
                                comp_id = None
                except Exception:
                    pass

            if comp_id:
                try:
                    cur.execute("""
                        UPDATE comparazioni_listini 
                        SET cliente_id = %s, cliente_nome = %s, titolo = %s, note = %s,
                            totale_volume_kg = %s, totale_attuale_mese = %s, totale_nuovo_mese = %s,
                            risparmio_mese = %s, risparmio_anno = %s, percentuale_risparmio = %s,
                            dati_json = %s, aggiornato_il = CURRENT_TIMESTAMP
                        WHERE id = %s
                    """, (cliente_id or None, cliente_nome, titolo, note,
                          totale_volume_kg, totale_attuale_mese, totale_nuovo_mese,
                          risparmio_mese, risparmio_anno, percentuale_risparmio,
                          dati_json, int(comp_id)))
                    target_id = int(comp_id)
                except Exception as _ue:
                    print(f"Update comparazione error: {_ue}")

            if not target_id and cliente_id:
                try:
                    cur.execute("SELECT id FROM comparazioni_listini WHERE cliente_id = %s ORDER BY aggiornato_il DESC, id DESC LIMIT 1", (int(cliente_id),))
                    row_exist = cur.fetchone()
                    if row_exist and row_exist.get('id'):
                        target_id = int(row_exist['id'])
                        cur.execute("""
                            UPDATE comparazioni_listini 
                            SET cliente_id = %s, cliente_nome = %s, titolo = %s, note = %s,
                                totale_volume_kg = %s, totale_attuale_mese = %s, totale_nuovo_mese = %s,
                                risparmio_mese = %s, risparmio_anno = %s, percentuale_risparmio = %s,
                                dati_json = %s, aggiornato_il = CURRENT_TIMESTAMP
                            WHERE id = %s
                        """, (cliente_id or None, cliente_nome, titolo, note,
                              totale_volume_kg, totale_attuale_mese, totale_nuovo_mese,
                              risparmio_mese, risparmio_anno, percentuale_risparmio,
                              dati_json, target_id))
                except Exception as _e_lookup:
                    print(f"Lookup existing comparazione warning: {_e_lookup}")

            if not target_id:
                cur.execute("""
                    INSERT INTO comparazioni_listini (
                        cliente_id, cliente_nome, titolo, note,
                        totale_volume_kg, totale_attuale_mese, totale_nuovo_mese,
                        risparmio_mese, risparmio_anno, percentuale_risparmio,
                        dati_json, creato_il, aggiornato_il
                    ) VALUES (
                        %s, %s, %s, %s,
                        %s, %s, %s,
                        %s, %s, %s,
                        %s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                    ) RETURNING id
                """, (cliente_id or None, cliente_nome, titolo, note,
                      totale_volume_kg, totale_attuale_mese, totale_nuovo_mese,
                      risparmio_mese, risparmio_anno, percentuale_risparmio,
                      dati_json))
                row_t = cur.fetchone()
                if row_t and row_t.get('id'):
                    target_id = int(row_t['id'])
                elif hasattr(cur, 'lastrowid') and cur.lastrowid:
                    target_id = int(cur.lastrowid)
                elif hasattr(cur, '_cursor') and hasattr(cur._cursor, 'lastrowid') and cur._cursor.lastrowid:
                    target_id = int(cur._cursor.lastrowid)
                else:
                    cur.execute("SELECT MAX(id) as max_id FROM comparazioni_listini")
                    row_max = cur.fetchone()
                    if row_max and row_max.get('max_id'):
                        target_id = int(row_max['max_id'])

            # ASSEGNAZIONE PRODOTTI E PREZZI AL CLIENTE IN clienti_prodotti ED ESISTENZA SUL SITO
            prodotti_assegnati_cnt = 0
            nuovi_prodotti_cnt = 0
            c_id_int = int(cliente_id) if cliente_id else None

            if c_id_int:
                # 1. Aggiorna fatturato stimato mensile sulla scheda cliente
                try:
                    cur.execute("UPDATE clienti SET fatturato_stimato_mensile = %s WHERE id = %s",
                                (totale_nuovo_mese, c_id_int))
                except Exception as _fe:
                    print(f"Update fatturato_stimato_mensile warning: {_fe}")

            # 2. Pre-caricamento in blocco di categorie, prodotti esistenti e prodotti cliente
            # per eseguire il salvataggio in 3 query totali anziché centinaia di chiamate remote lente
            cache_prod_codice = {}
            cache_prod_nome = {}
            cache_cat = {}
            cache_cp = set()

            try:
                cur.execute("SELECT id, LOWER(TRIM(nome)) as nome_l FROM categorie")
                cache_cat = {r['nome_l']: r['id'] for r in (cur.fetchall() or []) if r.get('nome_l')}
            except Exception:
                cache_cat = {}

            try:
                cur.execute("SELECT id, codice, LOWER(TRIM(nome)) as nome_l FROM prodotti WHERE COALESCE(eliminato, FALSE) = FALSE")
                for r in (cur.fetchall() or []):
                    if r.get('codice'):
                        cache_prod_codice[str(r['codice']).strip()] = r['id']
                    if r.get('nome_l'):
                        cache_prod_nome[r['nome_l']] = r['id']
            except Exception:
                pass

            if c_id_int:
                try:
                    cur.execute("SELECT prodotto_id FROM clienti_prodotti WHERE cliente_id = %s", (c_id_int,))
                    cache_cp = {r['prodotto_id'] for r in (cur.fetchall() or []) if r.get('prodotto_id')}
                except Exception:
                    cache_cp = set()

            # Per ciascun prodotto, verifica o crea sul sito e assegna al cliente come lavorato
            for prod in prodotti:
                if not isinstance(prod, dict):
                    continue
                nome_p = (prod.get('nome') or '').strip()
                codice_p = (prod.get('codice') or '').strip()
                prezzo_nostro = float(prod.get('prezzo_nostro') or 0.0)
                prezzo_attuale = float(prod.get('prezzo_attuale') or 0.0)

                if not nome_p and not codice_p:
                    continue

                pid, is_new, is_ass = assicura_prodotto_e_assegna_cliente(
                    cur=cur,
                    nome=nome_p,
                    codice=codice_p,
                    prezzo_nostro=prezzo_nostro,
                    prezzo_attuale=prezzo_attuale,
                    cliente_id=c_id_int,
                    db=db,
                    cache_prod_codice=cache_prod_codice,
                    cache_prod_nome=cache_prod_nome,
                    cache_cat=cache_cat,
                    cache_cp=cache_cp
                )
                if pid:
                    prod['id'] = pid
                if is_new:
                    nuovi_prodotti_cnt += 1
                if is_ass:
                    prodotti_assegnati_cnt += 1

            # Aggiorna anche dati_json con gli ID corretti dei prodotti
            payload_dati['prodotti'] = prodotti
            dati_json = json.dumps(payload_dati, ensure_ascii=False)
            if target_id:
                try:
                    cur.execute("UPDATE comparazioni_listini SET dati_json = %s WHERE id = %s", (dati_json, target_id))
                except Exception:
                    pass

            db.commit()

        if target_id:
            session['last_comparazione_id'] = target_id

        success_msg = "Comparazione salvata con successo!"
        if c_id_int and prodotti_assegnati_cnt > 0:
            extra_new = f" ({nuovi_prodotti_cnt} nuovi prodotti aggiunti al catalogo del sito)" if nuovi_prodotti_cnt > 0 else ""
            success_msg = f"Offerta salvata! Assegnati {prodotti_assegnati_cnt} prodotti al cliente come lavorati{extra_new} (Fatturato stimato: € {totale_nuovo_mese:,.2f}/mese)."
        elif nuovi_prodotti_cnt > 0:
            success_msg = f"Comparazione salvata! Aggiunti {nuovi_prodotti_cnt} nuovi prodotti al catalogo del sito."

        return jsonify({
            "ok": True,
            "id": target_id,
            "message": success_msg,
            "prodotti_assegnati": prodotti_assegnati_cnt,
            "nuovi_prodotti": nuovi_prodotti_cnt,
            "fatturato_stimato_mensile": totale_nuovo_mese
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"ok": False, "message": f"Errore salvataggio: {str(e)}"}), 500


@app.route('/api/comparatore/<int:id>', methods=['GET'])
@login_required
def api_comparatore_dettaglio(id):
    try:
        with get_db() as db:
            cur = db.cursor()
            cur.execute("SELECT * FROM comparazioni_listini WHERE id = %s", (id,))
            row = cur.fetchone()
            if not row:
                return jsonify({"ok": False, "message": "Comparazione non trovata"}), 404
            
            data = dict(row)
            if isinstance(data.get('dati_json'), str):
                try:
                    parsed = json.loads(data['dati_json'])
                    if isinstance(parsed, dict):
                        data['prodotti'] = parsed.get('prodotti', [])
                        data['impostazioni_pdf'] = parsed.get('impostazioni_pdf', {})
                    elif isinstance(parsed, list):
                        data['prodotti'] = parsed
                        data['impostazioni_pdf'] = {}
                    else:
                        data['prodotti'] = []
                        data['impostazioni_pdf'] = {}
                except Exception:
                    data['prodotti'] = []
                    data['impostazioni_pdf'] = {}
            else:
                data['prodotti'] = []
                data['impostazioni_pdf'] = {}
            
            return jsonify({"ok": True, "comparazione": data})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)}), 500


@app.route('/api/comparatore/cliente/<int:cliente_id>/ultimo', methods=['GET'])
@login_required
def api_comparatore_cliente_ultimo(cliente_id):
    try:
        with get_db() as db:
            cur = db.cursor()
            # 1. Recupera SEMPRE tutti i prodotti assegnati a questo cliente in clienti_prodotti
            cur.execute("""
                SELECT p.id, p.nome, p.codice, p.prezzo, cp.prezzo_attuale, cp.prezzo_offerta, cp.lavorato, cp.potenziale
                FROM clienti_prodotti cp
                JOIN prodotti p ON cp.prodotto_id = p.id
                WHERE cp.cliente_id = %s AND COALESCE(p.eliminato, FALSE) = FALSE
                ORDER BY p.nome ASC
            """, (cliente_id,))
            rows_cp = cur.fetchall() or []
            prodotti_assegnati_cliente = []
            for r in rows_cp:
                prodotti_assegnati_cliente.append({
                    "id": r['id'],
                    "nome": r['nome'],
                    "codice": r['codice'] or '',
                    "volume_kg": 0.0,
                    "prezzo_attuale": float(r['prezzo_attuale'] or 0.0),
                    "prezzo_nostro": float(r['prezzo_offerta'] or r['prezzo'] or 0.0)
                })

            # 2. Cerca l'ultima comparazione salvata per questo cliente
            cur.execute("""
                SELECT * FROM comparazioni_listini 
                WHERE cliente_id = %s 
                ORDER BY aggiornato_il DESC, id DESC 
                LIMIT 1
            """, (cliente_id,))
            row = cur.fetchone()
            if row:
                comp = dict(row)
                prods = []
                impostazioni_pdf = {}
                if isinstance(comp.get('dati_json'), str):
                    try:
                        parsed = json.loads(comp['dati_json'])
                        if isinstance(parsed, dict):
                            prods = parsed.get('prodotti', [])
                            impostazioni_pdf = parsed.get('impostazioni_pdf', {})
                        elif isinstance(parsed, list):
                            prods = parsed
                    except Exception:
                        pass

                # MERGE: se il cliente ha prodotti assegnati in anagrafica che non sono nella comparazione salvata,
                # AGGIUNGILI così che la proposta e il PDF includano TUTTI i prodotti assegnati al cliente!
                ids_in = {p.get('id') for p in prods if isinstance(p, dict) and p.get('id')}
                nomi_in = {str(p.get('nome', '')).lower().strip() for p in prods if isinstance(p, dict) and p.get('nome')}
                for pac in prodotti_assegnati_cliente:
                    if pac['id'] not in ids_in and pac['nome'].lower().strip() not in nomi_in:
                        prods.append(pac)
                if not prods and prodotti_assegnati_cliente:
                    prods = prodotti_assegnati_cliente

                return jsonify({
                    "ok": True,
                    "trovato": True,
                    "fonte": "comparazione",
                    "id": comp['id'],
                    "titolo": comp['titolo'],
                    "note": comp.get('note') or '',
                    "prodotti": prods,
                    "prodotti_assegnati_cnt": len(prodotti_assegnati_cliente),
                    "impostazioni_pdf": impostazioni_pdf
                })

            # 3. Se non ha una comparazione salvata, usa direttamente i prodotti assegnati
            if prodotti_assegnati_cliente:
                cur.execute("SELECT nome FROM clienti WHERE id = %s", (cliente_id,))
                c_row = cur.fetchone()
                c_nome = c_row['nome'] if c_row else "Cliente"
                return jsonify({
                    "ok": True,
                    "trovato": True,
                    "fonte": "lavorati",
                    "id": None,
                    "titolo": f"Proposta Prodotti Lavorati - {c_nome}",
                    "note": "",
                    "prodotti": prodotti_assegnati_cliente,
                    "prodotti_assegnati_cnt": len(prodotti_assegnati_cliente),
                    "impostazioni_pdf": {}
                })

            return jsonify({
                "ok": True,
                "trovato": False,
                "prodotti": [],
                "prodotti_assegnati_cnt": 0,
                "message": "Nessun listino o prodotto lavorato salvato per questo cliente"
            })
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)}), 500


@app.route('/api/comparatore/cliente/<int:cliente_id>/prodotti_assegnati', methods=['GET'])
@login_required
def api_comparatore_cliente_prodotti_assegnati(cliente_id):
    try:
        with get_db() as db:
            cur = db.cursor()
            cur.execute("""
                SELECT p.id, p.nome, p.codice, p.prezzo, cp.prezzo_attuale, cp.prezzo_offerta
                FROM clienti_prodotti cp
                JOIN prodotti p ON cp.prodotto_id = p.id
                WHERE cp.cliente_id = %s AND COALESCE(p.eliminato, FALSE) = FALSE
                ORDER BY p.nome ASC
            """, (cliente_id,))
            rows = cur.fetchall() or []
            prods = []
            for r in rows:
                prods.append({
                    "id": r['id'],
                    "nome": r['nome'],
                    "codice": r['codice'] or '',
                    "volume_kg": 0.0,
                    "prezzo_attuale": float(r['prezzo_attuale'] or 0.0),
                    "prezzo_nostro": float(r['prezzo_offerta'] or r['prezzo'] or 0.0)
                })
            return jsonify({
                "ok": True,
                "cliente_id": cliente_id,
                "prodotti": prods,
                "conteggio": len(prods)
            })
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)}), 500


@app.route('/api/comparatore/elimina/<int:id>', methods=['POST', 'DELETE'])
@login_required
def api_comparatore_elimina(id):
    try:
        with get_db() as db:
            cur = db.cursor()
            cur.execute("DELETE FROM comparazioni_listini WHERE id = %s", (id,))
            db.commit()
        return jsonify({"ok": True, "message": "Comparazione eliminata con successo!"})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)}), 500


@app.route('/api/comparatore/session_reset', methods=['POST'])
@login_required
def api_comparatore_session_reset():
    session.pop('last_comparazione_id', None)
    return jsonify({"ok": True})


@app.route('/comparatore/stampa/<int:id>')
@login_required
def comparatore_stampa(id):
    with get_db() as db:
        cur = db.cursor()
        cur.execute("SELECT * FROM comparazioni_listini WHERE id = %s", (id,))
        row = cur.fetchone()
        if not row:
            flash("Comparazione non trovata.", "warning")
            return redirect(url_for('comparatore_listino'))
        
        comp = dict(row)
        comp['id'] = int(comp['id']) if comp.get('id') else id
        session['last_comparazione_id'] = comp['id']

        # Formattazione sicura data di creazione (supporta datetime e stringa SQLite)
        creato_il_val = comp.get('creato_il')
        if hasattr(creato_il_val, 'strftime'):
            comp['data_creazione_str'] = creato_il_val.strftime('%d/%m/%Y')
        elif isinstance(creato_il_val, str) and len(creato_il_val) >= 10:
            try:
                parts = creato_il_val[:10].split('-')
                comp['data_creazione_str'] = f"{parts[2]}/{parts[1]}/{parts[0]}" if len(parts) == 3 else creato_il_val[:10]
            except Exception:
                comp['data_creazione_str'] = creato_il_val[:10]
        else:
            comp['data_creazione_str'] = datetime.now().strftime('%d/%m/%Y')

        impostazioni_pdf = {}
        try:
            parsed = json.loads(comp.get('dati_json', '{}'))
            if isinstance(parsed, dict):
                prodotti = parsed.get('prodotti', [])
                impostazioni_pdf = parsed.get('impostazioni_pdf', {})
            elif isinstance(parsed, list):
                prodotti = parsed
            else:
                prodotti = []
        except Exception:
            prodotti = []

        # SYNC CLIENTI_PRODOTTI: solo se la comparazione salvata è vuota, popola dai prodotti assegnati al cliente
        if not prodotti and comp.get('cliente_id'):
            try:
                cur.execute("""
                    SELECT p.id, p.nome, p.codice, p.prezzo, cp.prezzo_attuale, cp.prezzo_offerta
                    FROM clienti_prodotti cp
                    JOIN prodotti p ON cp.prodotto_id = p.id
                    WHERE cp.cliente_id = %s AND COALESCE(p.eliminato, FALSE) = FALSE
                    ORDER BY p.nome ASC
                """, (int(comp['cliente_id']),))
                rows_cp = cur.fetchall() or []
                for r in rows_cp:
                    prodotti.append({
                        "id": r['id'],
                        "nome": r['nome'],
                        "codice": r['codice'] or '',
                        "nota": '',
                        "volume_kg": 0.0,
                        "prezzo_attuale": float(r['prezzo_attuale'] or 0.0),
                        "prezzo_nostro": float(r['prezzo_offerta'] or r['prezzo'] or 0.0)
                    })
            except Exception as _sync_err:
                print(f"Sync clienti_prodotti warning in stampa: {_sync_err}")

    return render_template(
        '07_comparatore/02_comparatore_stampa.html',
        comp=comp,
        prodotti=prodotti,
        impostazioni_pdf=impostazioni_pdf
    )


@app.route('/comparatore/scarica_pdf/<int:id>')
@login_required
def comparatore_scarica_pdf_diretto(id):
    try:
        with get_db() as db:
            cur = db.cursor()
            cur.execute("SELECT * FROM comparazioni_listini WHERE id = %s", (id,))
            row = cur.fetchone()
            if not row:
                flash("Comparazione non trovata.", "warning")
                return redirect(url_for('comparatore_listino'))
            comp = dict(row)
            dati = {}
            raw_dati = comp.get('dati_json')
            if isinstance(raw_dati, (dict, list)):
                dati = raw_dati
            else:
                try:
                    dati = json.loads(raw_dati or '{}')
                except Exception:
                    pass
            prodotti = dati.get('prodotti', []) if isinstance(dati, dict) else (dati if isinstance(dati, list) else [])
            impostazioni_pdf = dati.get('impostazioni_pdf', {}) if isinstance(dati, dict) else {}

            # SYNC CLIENTI_PRODOTTI: solo se la comparazione non ha ancora prodotti
            if not prodotti and comp.get('cliente_id'):
                try:
                    cur.execute("""
                        SELECT p.id, p.nome, p.codice, p.prezzo, cp.prezzo_attuale, cp.prezzo_offerta
                        FROM clienti_prodotti cp
                        JOIN prodotti p ON cp.prodotto_id = p.id
                        WHERE cp.cliente_id = %s AND COALESCE(p.eliminato, FALSE) = FALSE
                        ORDER BY p.nome ASC
                    """, (int(comp['cliente_id']),))
                    rows_cp = cur.fetchall() or []
                    for r in rows_cp:
                        prodotti.append({
                            "id": r['id'],
                            "nome": r['nome'],
                            "codice": r['codice'] or '',
                            "nota": '',
                            "volume_kg": 0.0,
                            "prezzo_attuale": float(r['prezzo_attuale'] or 0.0),
                            "prezzo_nostro": float(r['prezzo_offerta'] or r['prezzo'] or 0.0)
                        })
                except Exception as _sync_err:
                    print(f"Sync clienti_prodotti warning in scarica_pdf: {_sync_err}")

        from fpdf import FPDF
        import io
        from flask import send_file

        def _clean_pdf_text(s):
            if not s:
                return ""
            txt = (
                str(s)
                .replace('•', '-')
                .replace('—', '-')
                .replace('–', '-')
                .replace('“', '"')
                .replace('”', '"')
                .replace('’', "'")
                .replace('‘', "'")
                .replace('×', 'x')
                .replace('➔', '->')
                .replace('→', '->')
            )
            out = []
            for ch in txt:
                if ch == '\x80':
                    out.append('\x80')
                    continue
                try:
                    out.append(ch.encode('cp1252').decode('latin-1'))
                except UnicodeEncodeError:
                    pass
            return "".join(out)

        def _fmt_eur(val, with_sign=False):
            v = float(val or 0.0)
            sign = ""
            if with_sign and v > 0:
                sign = "+"
            elif v < 0:
                sign = "-"
            abs_v = abs(v)
            formatted = f"{abs_v:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
            return _clean_pdf_text(f"{sign}€ {formatted}")

        def _fmt_vol(vol, um):
            v = float(vol or 0.0)
            if v <= 0:
                return "-"
            u = (um or "kg").lower()
            if u == "pz":
                return f"{v:.0f} pz"
            return f"{v:.1f}".replace(".", ",") + " kg"

        # Pre-calcola totali dai prodotti effettivi
        calc_vol_kg = 0.0
        calc_vol_pz = 0.0
        calc_att = 0.0
        calc_nos = 0.0
        for p in prodotti:
            if not isinstance(p, dict):
                continue
            v = float(p.get('volume_kg') or 0)
            u = str(p.get('um') or 'kg').lower()
            pa = float(p.get('prezzo_attuale') or 0)
            pn = float(p.get('prezzo_nostro') or 0)
            if u == 'pz':
                calc_vol_pz += v
            else:
                calc_vol_kg += v
            calc_att += (v * pa)
            calc_nos += (v * pn)

        calc_risp_m = calc_att - calc_nos
        calc_risp_a = calc_risp_m * 12
        tot_att_mese = calc_att if (calc_att > 0 or not comp.get('totale_attuale_mese')) else float(comp.get('totale_attuale_mese') or 0)
        tot_nos_mese = calc_nos if (calc_nos > 0 or not comp.get('totale_nuovo_mese')) else float(comp.get('totale_nuovo_mese') or 0)
        tot_risp_mese = tot_att_mese - tot_nos_mese if (tot_att_mese > 0 or tot_nos_mese > 0) else float(comp.get('risparmio_mese') or 0)
        tot_risp_anno = tot_risp_mese * 12
        perc_risp = ((tot_risp_mese / tot_att_mese) * 100) if tot_att_mese > 0 else float(comp.get('percentuale_risparmio') or 0)

        vol_parts = []
        if calc_vol_kg > 0:
            vol_parts.append(f"{calc_vol_kg:.1f}".replace(".", ",") + " kg")
        if calc_vol_pz > 0:
            vol_parts.append(f"{calc_vol_pz:.0f} pz")
        tot_vol_label = " + ".join(vol_parts) if vol_parts else (f"{float(comp.get('totale_volume_kg') or 0):.1f}".replace(".", ",") + " kg")

        date_str = datetime.now().strftime('%d/%m/%Y')
        creato = comp.get('creato_il')
        if hasattr(creato, 'strftime'):
            date_str = creato.strftime('%d/%m/%Y')
        elif isinstance(creato, str) and len(creato) >= 10:
            parts = creato[:10].split('-')
            if len(parts) == 3:
                date_str = f"{parts[2]}/{parts[1]}/{parts[0]}"

        # Risolvi eventuale logo locale
        local_logo_path = None
        if impostazioni_pdf.get('mostra_logo', True):
            logo_raw = str(impostazioni_pdf.get('logo_url') or '').strip()
            if logo_raw and not logo_raw.lower().startswith(('http://', 'https://', 'data:')):
                rel = logo_raw.lstrip('/')
                if rel.startswith('static/'):
                    rel = rel[len('static/'):]
                cand = os.path.join(app.static_folder, rel)
                if os.path.isfile(cand):
                    local_logo_path = cand

        mostra_header = impostazioni_pdf.get('mostra_header', True) is not False

        class ComparatorePDF(FPDF):
            def header(self):
                if not mostra_header:
                    self.set_y(10)
                    return

                start_y = 10
                text_x = 10
                if local_logo_path:
                    try:
                        self.image(local_logo_path, x=10, y=start_y, h=12)
                        text_x = 28
                    except Exception:
                        text_x = 10

                self.set_xy(text_x, start_y)
                self.set_font('helvetica', 'B', 15)
                self.set_text_color(30, 27, 75)
                nome_az = impostazioni_pdf.get('azienda_nome', 'HORECA SUITE')
                self.cell(118 - (text_x - 10), 6.5, _clean_pdf_text(nome_az), align='L')

                # Badge documento a destra
                badge_txt = _clean_pdf_text(impostazioni_pdf.get('doc_badge', 'Prospetto Economico Comparativo'))
                self.set_xy(128, start_y)
                self.set_fill_color(224, 231, 255)
                self.set_text_color(67, 56, 202)
                self.set_font('helvetica', 'B', 8)
                self.cell(72, 6, badge_txt[:42], align='C', fill=True)

                self.set_xy(text_x, start_y + 7)
                self.set_font('helvetica', '', 8)
                self.set_text_color(100, 116, 139)
                sub_az = impostazioni_pdf.get('azienda_sub', 'Forniture Professionali & Listini Dedicati per la Ristorazione')
                self.cell(118 - (text_x - 10), 4.2, _clean_pdf_text(sub_az)[:68], align='L')

                self.set_xy(128, start_y + 7)
                self.cell(72, 4.2, _clean_pdf_text(f"Data: {date_str}  |  Rif. #CMP-{int(id):04d}"), align='R')

                contatti = impostazioni_pdf.get('contatti', 'Tel. +39 071 123456 - info@horecasuite.it')
                self.set_xy(text_x, start_y + 11.5)
                self.set_font('helvetica', '', 7.8)
                self.cell(180 - (text_x - 10), 4, _clean_pdf_text(contatti)[:105], align='L')

                sep_y = start_y + 17.5
                self.set_draw_color(79, 70, 229)
                self.set_line_width(0.6)
                self.line(10, sep_y, 200, sep_y)
                self.set_line_width(0.2)
                self.set_y(sep_y + 4)

            def footer(self):
                self.set_y(-13)
                self.set_draw_color(226, 232, 240)
                self.line(10, self.get_y() - 1, 200, self.get_y() - 1)
                self.set_font('helvetica', 'I', 7.5)
                self.set_text_color(148, 163, 184)
                foot_txt = impostazioni_pdf.get('footer_note', 'Documento ad uso commerciale confidenziale redatto su misura per il cliente.')
                self.cell(145, 5, _clean_pdf_text(foot_txt)[:100], align='L')
                self.cell(0, 5, f'Pagina {self.page_no()}/{{nb}}', align='R')

        pdf = ComparatorePDF(orientation='P', unit='mm', format='A4')
        pdf.alias_nb_pages()
        pdf.set_auto_page_break(auto=False, margin=18)
        pdf.add_page()

        # 1. BOX CLIENTE E TITOLO PROPOSTA
        cur_y = pdf.get_y()
        pdf.set_fill_color(248, 250, 252)
        pdf.set_draw_color(203, 213, 225)
        pdf.rect(10, cur_y, 190, 20, style='DF')

        pdf.set_xy(14, cur_y + 2.8)
        pdf.set_font('helvetica', 'B', 7.2)
        pdf.set_text_color(100, 116, 139)
        pdf.cell(110, 3.8, 'SPETTABILE CLIENTE')

        pdf.set_xy(14, cur_y + 6.8)
        pdf.set_font('helvetica', 'B', 12.5)
        pdf.set_text_color(15, 23, 42)
        pdf.cell(118, 6, _clean_pdf_text(comp.get('cliente_nome') or 'Cliente')[:48])

        pdf.set_xy(14, cur_y + 13)
        pdf.set_font('helvetica', 'B', 8.8)
        pdf.set_text_color(79, 70, 229)
        pdf.cell(122, 5, _clean_pdf_text(comp.get('titolo') or 'Proposta Listino')[:62])

        pdf.set_xy(135, cur_y + 3.2)
        pdf.set_font('helvetica', '', 7.5)
        pdf.set_text_color(100, 116, 139)
        pdf.cell(61, 4, 'Volume Mensile Stimato', align='R')

        pdf.set_xy(135, cur_y + 7.5)
        pdf.set_font('helvetica', 'B', 11.5)
        pdf.set_text_color(79, 70, 229)
        pdf.cell(61, 5.5, _clean_pdf_text(f"{tot_vol_label} / mese"), align='R')

        pdf.set_xy(135, cur_y + 13.5)
        pdf.set_font('helvetica', '', 7.5)
        pdf.set_text_color(71, 85, 105)
        pdf.cell(61, 4.2, _clean_pdf_text(f"Ns. Spesa: {_fmt_eur(tot_nos_mese)}/mese"), align='R')

        pdf.set_y(cur_y + 23.5)

        # 2. HERO RISPARMIO CALLOUT (se abilitato)
        if impostazioni_pdf.get('mostra_hero_risparmio', True) is not False:
            hero_y = pdf.get_y()
            pdf.set_fill_color(236, 253, 245)
            pdf.set_draw_color(16, 185, 129)
            pdf.set_line_width(0.45)
            pdf.rect(10, hero_y, 190, 17.5, style='DF')
            pdf.set_line_width(0.2)

            tit_hero = impostazioni_pdf.get('titolo_hero_risparmio', 'Risparmio Economico Totale Garantito')
            sub_hero = impostazioni_pdf.get('sub_hero_risparmio', 'A parità di consumi stimati sui prodotti selezionati')
            pdf.set_xy(14, hero_y + 3)
            pdf.set_font('helvetica', 'B', 9.5)
            pdf.set_text_color(6, 95, 70)
            pdf.cell(112, 5, _clean_pdf_text(tit_hero.upper())[:58])

            pdf.set_xy(14, hero_y + 8.5)
            pdf.set_font('helvetica', '', 8)
            pdf.set_text_color(4, 120, 87)
            pdf.cell(112, 4.5, _clean_pdf_text(sub_hero)[:72])

            pdf.set_xy(126, hero_y + 2.5)
            pdf.set_font('helvetica', 'B', 14.5)
            pdf.set_text_color(4, 120, 87)
            pdf.cell(70, 6.5, _fmt_eur(tot_risp_anno), align='R')

            pdf.set_xy(126, hero_y + 9.8)
            pdf.set_font('helvetica', 'B', 8.2)
            pdf.set_text_color(5, 150, 105)
            sign_p = "-" if perc_risp >= 0 else "+"
            pdf.cell(70, 4.5, _clean_pdf_text(f"Risparmio Annuo: {sign_p}{abs(perc_risp):.1f}% ({_fmt_eur(tot_risp_mese)}/mese)"), align='R')

            pdf.set_y(hero_y + 21)

        # 3. TABELLA DETTAGLIATA PRODOTTI (MULTI-PAGINA SENZA TAGLI)
        # Somma larghezze = 190mm (7 + 63 + 17 + 19 + 19 + 16 + 19 + 19 + 11)
        COL_W = [7, 63, 17, 19, 19, 16, 19, 19, 11]

        def draw_table_header():
            pdf.set_fill_color(30, 41, 59)
            pdf.set_text_color(255, 255, 255)
            pdf.set_font('helvetica', 'B', 7.3)
            headers = [
                ('#', 'C'),
                ('  Prodotto / Descrizione & Note', 'L'),
                ('Vol. Mese', 'R'),
                ('Attuale', 'R'),
                ('Ns. Offerta', 'R'),
                ('Diff. Unit.', 'R'),
                ('Spesa Mese', 'R'),
                ('Risp. Anno', 'R'),
                ('%', 'C'),
            ]
            for (h_txt, h_align), w in zip(headers, COL_W):
                pdf.cell(w, 7.5, h_txt, align=h_align, fill=True)
            pdf.ln(7.5)

        draw_table_header()

        fill_toggle = False
        row_num = 0
        MAX_Y = 272

        for p in prodotti:
            if not isinstance(p, dict):
                continue
            row_num += 1
            nome_raw = _clean_pdf_text((p.get('nome') or 'Articolo').strip())
            codice_raw = _clean_pdf_text((p.get('codice') or '').strip())
            nota_raw = _clean_pdf_text((p.get('nota') or '').strip())

            vol_p = float(p.get('volume_kg') or 0)
            um_p = str(p.get('um') or 'kg').lower()
            pa_p = float(p.get('prezzo_attuale') or 0)
            pn_p = float(p.get('prezzo_nostro') or 0)
            diff_p = pa_p - pn_p
            spesa_m = vol_p * pn_p
            risp_a = diff_p * vol_p * 12
            perc_p = ((diff_p / pa_p) * 100) if pa_p > 0 else 0.0

            # Calcola righe wrappate (nessun troncamento del nome o delle note!)
            pdf.set_font('helvetica', 'B', 8.0)
            nome_lines = pdf.multi_cell(COL_W[1] - 3, 3.8, nome_raw or 'Articolo', dry_run=True, output="LINES") or [nome_raw or 'Articolo']
            nome_h = len(nome_lines) * 3.8

            codice_h = 3.3 if codice_raw else 0.0

            nota_lines = []
            nota_box_h = 0.0
            if nota_raw:
                pdf.set_font('helvetica', 'I', 7.1)
                nota_lines = pdf.multi_cell(COL_W[1] - 6, 3.4, nota_raw, dry_run=True, output="LINES") or [nota_raw]
                nota_box_h = (len(nota_lines) * 3.4) + 2.6

            content_h = nome_h + codice_h + (nota_box_h + 1.2 if nota_raw else 0.0)
            row_h = max(8.0, content_h + 3.2)

            if pdf.get_y() + row_h > MAX_Y:
                pdf.add_page()
                draw_table_header()

            ry = pdf.get_y()
            if fill_toggle:
                pdf.set_fill_color(248, 250, 252)
            else:
                pdf.set_fill_color(255, 255, 255)
            pdf.rect(10, ry, 190, row_h, style='F')
            pdf.set_draw_color(226, 232, 240)
            pdf.line(10, ry + row_h, 200, ry + row_h)

            # Colonna 0: #
            pdf.set_xy(10, ry + 1.6)
            pdf.set_font('helvetica', 'B', 7.5)
            pdf.set_text_color(148, 163, 184)
            pdf.cell(COL_W[0], 4.2, str(row_num), align='C')

            # Colonna 1: Nome completo + Codice + Nota Confezione evidenziata
            cur_txt_y = ry + 1.6
            pdf.set_xy(10 + COL_W[0] + 1.5, cur_txt_y)
            pdf.set_font('helvetica', 'B', 8.0)
            pdf.set_text_color(15, 23, 42)
            pdf.multi_cell(COL_W[1] - 3, 3.8, nome_raw or 'Articolo', align='L')
            cur_txt_y += nome_h

            if codice_raw:
                pdf.set_xy(10 + COL_W[0] + 1.5, cur_txt_y)
                pdf.set_font('helvetica', '', 6.8)
                pdf.set_text_color(100, 116, 139)
                pdf.cell(COL_W[1] - 3, 3.2, f"Cod. {codice_raw}", align='L')
                cur_txt_y += codice_h

            if nota_raw:
                note_box_y = cur_txt_y + 0.6
                note_box_x = 10 + COL_W[0] + 1.5
                note_box_w = COL_W[1] - 3.0
                pdf.set_fill_color(255, 251, 235)
                pdf.rect(note_box_x, note_box_y, note_box_w, nota_box_h, style='F')
                pdf.set_fill_color(245, 158, 11)
                pdf.rect(note_box_x, note_box_y, 0.9, nota_box_h, style='F')
                pdf.set_xy(note_box_x + 2.2, note_box_y + 1.2)
                pdf.set_font('helvetica', 'I', 7.1)
                pdf.set_text_color(120, 53, 15)
                pdf.multi_cell(note_box_w - 3.0, 3.4, nota_raw, align='L')

            # Colonne Numeriche (2..8) allineate in alto alla riga
            num_y = ry + 1.6
            col_x = 10 + COL_W[0] + COL_W[1]

            # Col 2: Vol Mese
            pdf.set_xy(col_x, num_y)
            pdf.set_font('helvetica', '', 7.6)
            pdf.set_text_color(51, 65, 85)
            pdf.cell(COL_W[2], 4.2, _fmt_vol(vol_p, um_p), align='R')
            col_x += COL_W[2]

            # Col 3: Attuale
            pdf.set_xy(col_x, num_y)
            pdf.set_text_color(100, 116, 139)
            pdf.cell(COL_W[3], 4.2, _fmt_eur(pa_p), align='R')
            col_x += COL_W[3]

            # Col 4: Ns. Offerta
            pdf.set_xy(col_x, num_y)
            pdf.set_font('helvetica', 'B', 7.8)
            pdf.set_text_color(67, 56, 202)
            pdf.cell(COL_W[4], 4.2, _fmt_eur(pn_p), align='R')
            col_x += COL_W[4]

            # Col 5: Diff. Unit.
            pdf.set_xy(col_x, num_y)
            pdf.set_font('helvetica', '', 7.6)
            if diff_p >= 0:
                pdf.set_text_color(5, 150, 105)
                diff_str = _fmt_eur(-diff_p) if diff_p > 0 else _fmt_eur(0)
            else:
                pdf.set_text_color(220, 38, 38)
                diff_str = _fmt_eur(abs(diff_p), with_sign=True)
            pdf.cell(COL_W[5], 4.2, diff_str, align='R')
            col_x += COL_W[5]

            # Col 6: Spesa Mese
            pdf.set_xy(col_x, num_y)
            pdf.set_text_color(15, 23, 42)
            pdf.cell(COL_W[6], 4.2, _fmt_eur(spesa_m) if vol_p > 0 else "-", align='R')
            col_x += COL_W[6]

            # Col 7: Risp. Anno
            pdf.set_xy(col_x, num_y)
            pdf.set_font('helvetica', 'B', 7.8)
            pdf.set_text_color(5, 150, 105) if risp_a >= 0 else pdf.set_text_color(220, 38, 38)
            pdf.cell(COL_W[7], 4.2, _fmt_eur(risp_a) if vol_p > 0 else "-", align='R')
            col_x += COL_W[7]

            # Col 8: %
            pdf.set_xy(col_x + 0.5, num_y)
            pdf.set_font('helvetica', 'B', 7.2)
            if perc_p > 0:
                pdf.set_fill_color(209, 250, 229)
                pdf.set_text_color(5, 150, 105)
                perc_str = f"-{perc_p:.1f}%"
            elif perc_p < 0:
                pdf.set_fill_color(254, 226, 226)
                pdf.set_text_color(220, 38, 38)
                perc_str = f"+{abs(perc_p):.1f}%"
            else:
                pdf.set_fill_color(241, 245, 249)
                pdf.set_text_color(100, 116, 139)
                perc_str = "0.0%"
            pdf.cell(COL_W[8] - 1, 4.4, perc_str, align='C', fill=True)

            pdf.set_y(ry + row_h)
            fill_toggle = not fill_toggle

        # 4. RIGA TOTALI COMPLESSIVI
        if pdf.get_y() + 14 > MAX_Y:
            pdf.add_page()
            draw_table_header()

        tot_y = pdf.get_y()
        pdf.set_fill_color(238, 242, 255)
        pdf.rect(10, tot_y, 190, 9.5, style='F')
        pdf.set_draw_color(30, 27, 75)
        pdf.set_line_width(0.45)
        pdf.line(10, tot_y, 200, tot_y)
        pdf.line(10, tot_y + 9.5, 200, tot_y + 9.5)
        pdf.set_line_width(0.2)

        pdf.set_xy(11.5, tot_y + 2.2)
        pdf.set_font('helvetica', 'B', 8.0)
        pdf.set_text_color(15, 23, 42)
        pdf.cell(COL_W[0] + COL_W[1] - 2, 5, 'TOTALE GENERALE RIEPILOGATIVO:', align='L')

        cx = 10 + COL_W[0] + COL_W[1]
        pdf.set_xy(cx, tot_y + 2.2)
        pdf.set_text_color(67, 56, 202)
        pdf.set_font('helvetica', 'B', 7.6)
        pdf.cell(COL_W[2], 5, _clean_pdf_text(tot_vol_label), align='R')
        cx += COL_W[2]

        pdf.set_xy(cx, tot_y + 2.2)
        pdf.set_text_color(100, 116, 139)
        pdf.set_font('helvetica', '', 7.2)
        pdf.cell(COL_W[3] + COL_W[4] + COL_W[5], 5, _clean_pdf_text(f"(Attuale: {_fmt_eur(tot_att_mese)}/m)"), align='R')
        cx += COL_W[3] + COL_W[4] + COL_W[5]

        pdf.set_xy(cx, tot_y + 2.2)
        pdf.set_font('helvetica', 'B', 8.0)
        pdf.set_text_color(15, 23, 42)
        pdf.cell(COL_W[6], 5, _fmt_eur(tot_nos_mese), align='R')
        cx += COL_W[6]

        pdf.set_xy(cx, tot_y + 2.2)
        pdf.set_font('helvetica', 'B', 8.5)
        pdf.set_text_color(5, 150, 105) if tot_risp_anno >= 0 else pdf.set_text_color(220, 38, 38)
        pdf.cell(COL_W[7], 5, _fmt_eur(tot_risp_anno), align='R')
        cx += COL_W[7]

        pdf.set_xy(cx, tot_y + 2.2)
        pdf.set_font('helvetica', 'B', 8.0)
        sign_tot = "-" if perc_risp >= 0 else "+"
        pdf.cell(COL_W[8], 5, f"{sign_tot}{abs(perc_risp):.1f}%", align='C')

        pdf.set_y(tot_y + 13)

        # 5. CONDIZIONI COMMERCIALI / NOTE & VALIDITA
        if impostazioni_pdf.get('mostra_condizioni', True) is not False:
            tit_cond = impostazioni_pdf.get('titolo_condizioni', 'Condizioni di Fornitura & Servizi Inclusi:')
            note_text = impostazioni_pdf.get('note_condizioni') or comp.get('note') or (
                '- Consegne programmate con automezzi a temperatura controllata.\n'
                '- Grammatura costante e massima resa per azzerare lo scarto in cucina.\n'
                '- Tracciabilità certificata di ogni lotto con scheda tecnica allegata.'
            )
            validita_txt = impostazioni_pdf.get('validita_offerta', 'Offerta commerciale riservata e valida per 30 giorni dalla data di emissione.')

            pdf.set_font('helvetica', '', 8.0)
            note_lines_cnt = len(pdf.multi_cell(182, 4.2, _clean_pdf_text(note_text), dry_run=True, output="LINES") or [])
            box_h = max(18.0, 12.0 + note_lines_cnt * 4.2)

            if pdf.get_y() + box_h > MAX_Y:
                pdf.add_page()

            by = pdf.get_y()
            pdf.set_fill_color(255, 255, 255)
            pdf.set_draw_color(226, 232, 240)
            pdf.rect(10, by, 190, box_h, style='DF')

            pdf.set_xy(14, by + 2.5)
            pdf.set_font('helvetica', 'B', 8.2)
            pdf.set_text_color(15, 23, 42)
            pdf.cell(182, 4.5, _clean_pdf_text(tit_cond.upper()))

            pdf.set_xy(14, by + 7.5)
            pdf.set_font('helvetica', '', 7.8)
            pdf.set_text_color(71, 85, 105)
            pdf.multi_cell(182, 4.2, _clean_pdf_text(note_text))

            pdf.set_xy(14, by + box_h - 5.5)
            pdf.set_font('helvetica', 'I', 7.5)
            pdf.set_text_color(100, 116, 139)
            pdf.cell(182, 4, _clean_pdf_text(validita_txt))

            pdf.set_y(by + box_h + 6)

        # 6. SEZIONE FIRME IN CALCE (se abilitata)
        if impostazioni_pdf.get('mostra_firme', True) is not False:
            if pdf.get_y() + 24 > MAX_Y:
                pdf.add_page()
            sy = pdf.get_y() + 4
            firma_cli = impostazioni_pdf.get('firma_cliente_label', 'Per Accettazione il Cliente (Timbro e Firma)')
            firma_nos = impostazioni_pdf.get('firma_nostra_label', 'Horeca Suite - Consulente Commerciale')

            pdf.set_draw_color(148, 163, 184)
            pdf.line(14, sy + 14, 94, sy + 14)
            pdf.line(116, sy + 14, 196, sy + 14)

            pdf.set_font('helvetica', '', 7.5)
            pdf.set_text_color(100, 116, 139)
            pdf.set_xy(14, sy)
            pdf.cell(80, 4, _clean_pdf_text(firma_cli), align='C')
            pdf.set_xy(116, sy)
            pdf.cell(80, 4, _clean_pdf_text(firma_nos), align='C')

        pdf_bytes = bytes(pdf.output())
        cliente_clean = re.sub(r'[^a-zA-Z0-9_\-]', '_', comp.get('cliente_nome') or 'Cliente')
        filename = f"Preventivo_{cliente_clean}_{datetime.now().strftime('%Y-%m-%d')}.pdf"
        return send_file(
            io.BytesIO(pdf_bytes),
            mimetype='application/pdf',
            as_attachment=True,
            download_name=filename
        )
    except Exception as e:
        traceback.print_exc()
        flash(f"Errore generazione PDF: {str(e)}", "danger")
        return redirect(url_for('comparatore_stampa', id=id))

# ============================
# AGENTE OPERATIVO AI (OPENAI GPT-4o + FALLBACK LOCALE) & VOLANTINI 3.0 AI
# ============================
try:
    import sys as _sys
    if BASE_DIR not in _sys.path:
        _sys.path.insert(0, BASE_DIR)
    from ai_agent import init_ai_agent, get_openai_config
    init_ai_agent(
        app=app,
        get_db_fn=get_db,
        sa_db=db,
        volantino_model=VolantinoBeta,
        extract_pdf_fn=extract_products_from_pdf_robust,
        get_preset_fn=get_preset_default_dict,
        get_vol_cfg_fn=get_volantini_impostazioni_dict,
        base_dir=BASE_DIR
    )
    from volantini_3_ai import init_volantini_3
    init_volantini_3(
        app=app,
        get_db_fn=get_db,
        extract_pdf_fn=extract_products_from_pdf_robust,
        get_openai_cfg_fn=get_openai_config
    )
    print("✅ Agente AI & Volantini 3.0 inizializzati correttamente")
except Exception as _e_ai:
    traceback.print_exc()
    print(f"⚠️ Errore inizializzazione Agente AI / Volantini 3.0: {_e_ai}")

try:
    import sys as _sys
    if BASE_DIR not in _sys.path:
        _sys.path.insert(0, BASE_DIR)
    from telegram_bot import init_telegram_bot
    init_telegram_bot(
        app=app,
        get_db_fn=get_db,
        sa_db=db,
        volantino_model=VolantinoBeta,
        parse_promo_scadenze_fn=parse_promo_scadenze_from_pdf,
        parse_scadenze_fn=parse_scadenze_from_pdf,
        parse_offers_fn=parse_offers_from_pdf,
        extract_products_pdf_fn=extract_products_from_pdf_robust,
        build_scadenze_beta_pages_fn=build_scadenze_beta_layout_pages,
        base_dir=BASE_DIR,
    )
    print("✅ Bot Telegram inizializzato correttamente")
except Exception as _e_tg:
    traceback.print_exc()
    print(f"⚠️ Errore inizializzazione Bot Telegram: {_e_tg}")

# ============================
# AVVIO APP
# ============================
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5050, debug=True)


