"""
Bot de WhatsApp de la ferretería + panel web para vendedores  (versión 22: "ok/gracias" no cuenta como pendiente y vuelve al bot a la hora. Versión 21: página nueva con logo grande, carrito arriba, ofertas semanales y descripciones; todo editable desde el panel)

VARIABLES DE ENTORNO (en Render: Environment)
  WHATSAPP_TOKEN   token permanente de Meta                          (obligatoria)
  PHONE_NUMBER_ID  Phone Number ID del número del bot                (obligatoria)
  VERIFY_TOKEN     la clave del webhook (la misma que pusiste en Meta) (obligatoria)
  PANEL_PASSWORD   clave para entrar al panel de vendedores          (obligatoria)
  APP_SECRET       "Clave secreta de la app" de Meta                 (muy recomendada)
                   Meta > tu app > Configuración de la app > Básica
  SECRET_KEY       texto largo al azar para las sesiones             (opcional)
  DATABASE_URL     dirección de Supabase (Session pooler)            (recomendada)
                   Con esto los mensajes y fotos NO se pierden cuando Render se reinicia.
                   Sin esto, usa una base temporal que se borra al reiniciar.
  DATA_DIR         carpeta donde se guardan mensajes y archivos      (opcional)
                   Con disco persistente de Render: /data

  ESPERA_JUNTAR    segundos que espera el bot por si el cliente manda varios mensajes (2.5)
  ESPERA_ARCHIVOS  segundos que espera cuando mandan fotos/archivos seguidos, para contestar una sola vez (4)

AJUSTES (⚙️ en el panel, solo el administrador)
  Horarios, dirección, medios de pago, envíos, saludo, feriados, respuestas rápidas y
  usuarios de los vendedores se cambian desde el panel y se aplican al instante.
  Los valores de abajo (sección 1) son solo los iniciales.

CATÁLOGO (dos formas, el bot lo reconoce solo)
  1) Desde el panel: botón 📦 Catálogo. Subís foto + nombre y ya funciona, sin tocar código.
  2) Carpeta catalogo/ en GitHub: cualquier foto cuyo nombre sea el producto
     (cemento portland.jpg, thinner.jpg). Opcional: un .txt con el mismo nombre = descripción.
"""

import base64
import functools
import hashlib
import hmac
import html
import io
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import unicodedata
import uuid
import zipfile
from contextlib import contextmanager
from urllib.parse import quote
from datetime import datetime, timedelta, timezone

import requests
from flask import Flask, abort, jsonify, redirect, request, send_file, session
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("ferreteria")


# =====================================================================
# 1) DATOS DE LA FERRETERÍA  ← esta es la parte que vas a editar
# =====================================================================
NOMBRE_NEGOCIO = "Ferretería O'Higgins"

# Días: 0 = lunes ... 6 = domingo. Horas en formato 24 hs.
TURNOS = [
    ("Lunes a Viernes", (0, 1, 2, 3, 4), "08:30", "19:30"),
    ("Sábados", (5,), "09:00", "13:00"),
]
DIAS_CERRADO = "Domingos y feriados"
FERIADOS = []  # fechas en que no abrís, formato "AAAA-MM-DD". Ej: ["2026-12-08", "2026-12-25"]

# Si los dejás vacíos, el bot deriva esas consultas a un vendedor.
DIRECCION = (
    "📍 *¡Te esperamos en nuestro local!* Estamos ubicados sobre Av. O'Higgins (Salta).\n\n"
    "🗺️ Podés ver la ubicación exacta y cómo llegar acá:\n"
    "https://www.google.com/maps/place/FERRETERIA+O'HIGGINS/@-24.7766477,-65.4036524,17z"
)
MEDIOS_DE_PAGO = (
    "💳 ¡Recibimos todos los medios de pago para tu comodidad!\n"
    "Podés abonar en efectivo, por transferencia o con tarjetas de débito y crédito."
)
TEXTO_ENVIO = (
    "🚚 *Sobre envíos a domicilio:*\n"
    "Por el momento no contamos con envíos a domicilio, ¡pero te esperamos en el local "
    "para retirarlo cuando gustes!"
)

# Productos con info y foto. La foto va en la carpeta "catalogo/" (jpg o png).
# Sin precios a propósito: los precios los pasa siempre una persona.
PRODUCTOS = {}  # los productos se cargan desde el panel (📦 Catálogo) o poniendo fotos en catalogo/

# Frases que los vendedores pueden insertar con un toque en el panel.
RESPUESTAS_RAPIDAS = [
    "Hola, ¿en qué te puedo ayudar?",
    "Un momento, lo consulto y te aviso.",
    "¿Querés que te pase una foto del producto?",
    "Gracias por escribirnos, ¡que tengas un buen día!",
]

# Si el cliente manda una foto, audio, documento o ubicación, ¿se deriva a un vendedor?
DERIVAR_ARCHIVOS = True

SALUDO = "¡Hola! 👋 Soy el asistente virtual de *{nombre}*. ¿En qué te puedo ayudar?"
MENU_ESCRITO = (
    "Escribí lo que necesites:\n"
    "• *HORARIOS* para ver cuándo abrimos\n"
    "• *PRODUCTOS* para ver info y fotos\n"
    "• *VENDEDOR* para hablar con una persona del equipo"
)
DERIVACION = "🔔 Listo, ya avisé a un vendedor. Te responde por acá."
DERIVACION_PRECIOS = "Los precios te los pasa un vendedor, así son siempre los actuales. 🔔 Ya lo avisé."
DERIVACION_ARCHIVO = "Recibido 📎 Se lo paso a un vendedor. 🔔"
DERIVACION_SIN_DATO = "Eso te lo confirma un vendedor. 🔔 Ya lo avisé."
DERIVACION_INSISTENCIA = "Mejor te ayuda una persona. 🔔 Ya avisé a un vendedor."
AVISO_FUERA_DE_HORARIO = "🌙 Ahora estamos fuera de horario: te responden apenas abramos."
MAX_FALLOS = 2  # después de tantos "no te entendí" seguidos se deriva a un vendedor


# =====================================================================
# 2) CONFIGURACIÓN TÉCNICA (no hace falta tocar)
# =====================================================================
WHATSAPP_TOKEN = os.environ.get("WHATSAPP_TOKEN", "")
PHONE_NUMBER_ID = os.environ.get("PHONE_NUMBER_ID", "")
VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "")
PANEL_PASSWORD = os.environ.get("PANEL_PASSWORD", "")
APP_SECRET = os.environ.get("APP_SECRET", "")
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
try:
    ESPERA_JUNTAR = float(os.environ.get("ESPERA_JUNTAR", "2.5"))
except ValueError:
    ESPERA_JUNTAR = 2.5
try:
    ESPERA_ARCHIVOS = float(os.environ.get("ESPERA_ARCHIVOS", "4"))  # espera extra cuando mandan fotos/archivos seguidos
except ValueError:
    ESPERA_ARCHIVOS = 4.0
GRAPH = "https://graph.facebook.com/" + os.environ.get("GRAPH_VERSION", "v21.0")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CATALOGO_DIR = os.path.join(BASE_DIR, "catalogo")


def _preparar_datos():
    pedida = os.environ.get("DATA_DIR", "").strip()
    for carpeta in (pedida, os.path.join(BASE_DIR, "datos")):
        if not carpeta:
            continue
        try:
            os.makedirs(os.path.join(carpeta, "media"), exist_ok=True)
            return carpeta
        except OSError as e:
            log.warning("No pude usar la carpeta %s: %s", carpeta, e)
    raise RuntimeError("No hay ninguna carpeta donde guardar los datos")


DATA_DIR = _preparar_datos()
MEDIA_DIR = os.path.join(DATA_DIR, "media")
DB_PATH = os.path.join(DATA_DIR, "ferreteria.db")

TZ_AR = timezone(timedelta(hours=-3))  # Argentina no usa horario de verano
QUITAR_9_ARGENTINA = True  # Meta manda 549..., pero para responder va sin el 9
VENTANA_SEGUNDOS = 24 * 3600  # WhatsApp solo deja escribir texto libre 24 hs después del último mensaje del cliente
MAX_BAJADA = 20 * 1024 * 1024
MAX_FOTO = 5 * 1024 * 1024
MAX_PDF = 16 * 1024 * 1024

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.secret_key = os.environ.get("SECRET_KEY") or hashlib.sha256(
    ("ferreteria|" + (PANEL_PASSWORD or secrets.token_hex(16))).encode()
).hexdigest()
app.permanent_session_lifetime = timedelta(hours=12)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=bool(os.environ.get("RENDER")),
    MAX_CONTENT_LENGTH=20 * 1024 * 1024,
)

if not APP_SECRET:
    log.warning(
        "⚠️ Falta APP_SECRET: cualquiera que conozca la dirección del webhook podría "
        "mandar mensajes falsos. Cargala en Render (Environment)."
    )
if not PANEL_PASSWORD:
    log.warning("⚠️ Falta PANEL_PASSWORD: el panel queda desactivado.")


# =====================================================================
# 3) BASE DE DATOS (Supabase/PostgreSQL, o SQLite si no hay DATABASE_URL)
# =====================================================================
USA_PG = False
_pool = None
_pool_sem = threading.BoundedSemaphore(8)
if DATABASE_URL:
    try:
        import psycopg2
        import psycopg2.extras
        import psycopg2.pool

        _pool = psycopg2.pool.ThreadedConnectionPool(1, 8, dsn=DATABASE_URL, connect_timeout=10)
        USA_PG = True
        log.info("Base de datos: Supabase (PostgreSQL) ✅")
    except Exception as e:
        log.error("❌ No pude conectar con DATABASE_URL (%s). Uso una base TEMPORAL que se borra al reiniciar.", e)

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversaciones (
    numero         TEXT PRIMARY KEY,
    nombre         TEXT NOT NULL DEFAULT '',
    perfil         TEXT NOT NULL DEFAULT '',
    humano         INTEGER NOT NULL DEFAULT 0,
    pide_vendedor  INTEGER NOT NULL DEFAULT 0,
    pide_desde     DOUBLE PRECISION NOT NULL DEFAULT 0,
    no_leidos      INTEGER NOT NULL DEFAULT 0,
    fallos         INTEGER NOT NULL DEFAULT 0,
    ultimo         DOUBLE PRECISION NOT NULL DEFAULT 0,
    ultimo_cliente DOUBLE PRECISION NOT NULL DEFAULT 0,
    ult_texto      TEXT NOT NULL DEFAULT '',
    creada         DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS mensajes (
    id             __ID__,
    numero         TEXT NOT NULL,
    quien          TEXT NOT NULL,
    tipo           TEXT NOT NULL DEFAULT 'text',
    texto          TEXT NOT NULL DEFAULT '',
    archivo        TEXT NOT NULL DEFAULT '',
    nombre_archivo TEXT NOT NULL DEFAULT '',
    ts             DOUBLE PRECISION NOT NULL,
    wamid          TEXT NOT NULL DEFAULT '',
    estado         TEXT NOT NULL DEFAULT '',
    error          TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_mensajes_numero ON mensajes (numero, id);
CREATE INDEX IF NOT EXISTS idx_mensajes_wamid ON mensajes (wamid);
CREATE TABLE IF NOT EXISTS vistos (wamid TEXT PRIMARY KEY, ts DOUBLE PRECISION NOT NULL);
CREATE TABLE IF NOT EXISTS eventos (
    id      __ID__,
    ts      DOUBLE PRECISION NOT NULL,
    tipo    TEXT NOT NULL,
    detalle TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_eventos_ts ON eventos (ts);
CREATE TABLE IF NOT EXISTS ajustes (clave TEXT PRIMARY KEY, valor TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS carrito (
    id       __ID__,
    numero   TEXT NOT NULL,
    clave    TEXT NOT NULL DEFAULT '',
    nombre   TEXT NOT NULL,
    cantidad TEXT NOT NULL DEFAULT '',
    ts       DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_carrito_numero ON carrito (numero);
CREATE TABLE IF NOT EXISTS pedidos (
    id     __ID__,
    numero TEXT NOT NULL,
    items  TEXT NOT NULL,
    ts     DOUBLE PRECISION NOT NULL
);
CREATE TABLE IF NOT EXISTS usuarios (
    usuario    TEXT PRIMARY KEY,
    nombre     TEXT NOT NULL DEFAULT '',
    clave_hash TEXT NOT NULL DEFAULT '',
    rol        TEXT NOT NULL DEFAULT 'vendedor',
    activo     INTEGER NOT NULL DEFAULT 1,
    creado     DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS productos (
    clave    TEXT PRIMARY KEY,
    nombre   TEXT NOT NULL,
    palabras TEXT NOT NULL DEFAULT '',
    texto    TEXT NOT NULL DEFAULT '',
    foto     TEXT NOT NULL DEFAULT '',
    ts       DOUBLE PRECISION NOT NULL DEFAULT 0
);
"""
SCHEMA_ARCHIVOS_PG = """
CREATE TABLE IF NOT EXISTS archivos (
    nombre TEXT PRIMARY KEY,
    mime   TEXT NOT NULL DEFAULT '',
    datos  BYTEA NOT NULL,
    ts     DOUBLE PRECISION NOT NULL
)
"""


class _PgCon:
    """Hace que PostgreSQL se use igual que SQLite: con ? en vez de %s."""

    def __init__(self, cur):
        self.cur = cur

    def execute(self, sql, params=()):
        self.cur.execute(sql.replace("?", "%s"), tuple(params))
        return self.cur


def _conexion_pg():
    """Pide una conexión y comprueba que siga viva (Supabase corta las que están quietas)."""
    for _ in range(3):
        con = _pool.getconn()
        try:
            if con.closed:
                raise RuntimeError("cerrada")
            c = con.cursor()
            c.execute("SELECT 1")
            c.close()
            con.rollback()
            return con
        except Exception:
            try:
                _pool.putconn(con, close=True)
            except Exception:
                pass
    raise RuntimeError("No hay conexión con la base de datos")


@contextmanager
def tx():
    """Abre la base, confirma los cambios al salir y la cierra siempre."""
    if USA_PG:
        _pool_sem.acquire()
        con = None
        try:
            con = _conexion_pg()
            cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            try:
                yield _PgCon(cur)
                con.commit()
            except Exception:
                try:
                    con.rollback()
                except Exception:
                    pass
                raise
            finally:
                try:
                    cur.close()
                except Exception:
                    pass
        finally:
            if con is not None:
                try:
                    _pool.putconn(con)
                except Exception:
                    pass
            _pool_sem.release()
    else:
        con = sqlite3.connect(DB_PATH, timeout=20)
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA busy_timeout=20000")
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()


def _agregar_columna(con, tabla, columna, definicion):
    """Agrega una columna a una tabla que ya existe (para bases creadas con versiones viejas)."""
    if USA_PG:
        con.execute(f"ALTER TABLE {tabla} ADD COLUMN IF NOT EXISTS {columna} {definicion}")
    elif not any(r["name"] == columna for r in con.execute(f"PRAGMA table_info({tabla})").fetchall()):
        con.execute(f"ALTER TABLE {tabla} ADD COLUMN {columna} {definicion}")


def iniciar_db():
    esquema = SCHEMA.replace("__ID__", "SERIAL PRIMARY KEY" if USA_PG else "INTEGER PRIMARY KEY AUTOINCREMENT")
    with tx() as con:
        if not USA_PG:
            try:
                con.execute("PRAGMA journal_mode=WAL")
            except sqlite3.DatabaseError:
                pass
        for sentencia in esquema.split(";"):
            if sentencia.strip():
                con.execute(sentencia)
        if USA_PG:
            con.execute(SCHEMA_ARCHIVOS_PG)
        _agregar_columna(con, "productos", "fotos", "TEXT NOT NULL DEFAULT ''")   # fotos extra, separadas por coma
        _agregar_columna(con, "productos", "oculto", "INTEGER NOT NULL DEFAULT 0")  # 1 = producto quitado del catálogo
        _agregar_columna(con, "productos", "categoria", "TEXT NOT NULL DEFAULT ''")
        _agregar_columna(con, "productos", "activo", "INTEGER NOT NULL DEFAULT 1")  # 0 = pausado (no lo tenemos)
        _agregar_columna(con, "mensajes", "autor", "TEXT NOT NULL DEFAULT ''")
        _agregar_columna(con, "conversaciones", "atiende", "TEXT NOT NULL DEFAULT ''")
        _agregar_columna(con, "conversaciones", "espera", "TEXT NOT NULL DEFAULT ''")
        _agregar_columna(con, "conversaciones", "etiquetas", "TEXT NOT NULL DEFAULT ''")  # "Arcilla|Cemento"
        _agregar_columna(con, "conversaciones", "no_avisos", "INTEGER NOT NULL DEFAULT 0")  # 1 = pidió no recibir avisos
        _agregar_columna(con, "conversaciones", "ocupados_ts", "DOUBLE PRECISION NOT NULL DEFAULT 0")  # hora del último "vendedores ocupados"
        _agregar_columna(con, "conversaciones", "cierre_aviso", "DOUBLE PRECISION NOT NULL DEFAULT 0")  # hora del "¿seguís ahí?" (-1 = ya cerrada)
        con.execute("DELETE FROM vistos WHERE ts < ?", (time.time() - 3 * 86400,))
        con.execute("DELETE FROM carrito WHERE ts < ?", (time.time() - 7 * 86400,))
    log.info("Base de datos lista (%s)", "Supabase" if USA_PG else DB_PATH)


iniciar_db()


# ---- archivos de clientes y fotos enviadas (en Supabase si hay, si no en disco)
def guardar_archivo(nombre, datos, mime=""):
    if USA_PG:
        with tx() as con:
            con.execute(
                "INSERT INTO archivos (nombre, mime, datos, ts) VALUES (?,?,?,?) ON CONFLICT (nombre) DO NOTHING",
                (nombre, mime, psycopg2.Binary(datos), time.time()),
            )
    else:
        with open(os.path.join(MEDIA_DIR, nombre), "wb") as f:
            f.write(datos)


def leer_archivo(nombre):
    if USA_PG:
        with tx() as con:
            fila = con.execute("SELECT datos FROM archivos WHERE nombre=?", (nombre,)).fetchone()
        return bytes(fila["datos"]) if fila else None
    ruta = os.path.join(MEDIA_DIR, nombre)
    if not os.path.isfile(ruta):
        return None
    with open(ruta, "rb") as f:
        return f.read()


def leer_catalogo(ruta):
    with open(ruta, "rb") as f:
        return f.read()


def borrar_archivo(nombre):
    try:
        if USA_PG:
            with tx() as con:
                con.execute("DELETE FROM archivos WHERE nombre=?", (nombre,))
        else:
            os.remove(os.path.join(MEDIA_DIR, nombre))
    except Exception:
        log.warning("No pude borrar el archivo %s", nombre)


def url_media(archivo):
    origen, _, nombre = archivo.partition("/")
    return f"/media/{origen}/{quote(nombre)}"


# =====================================================================
# 4) UTILIDADES
# =====================================================================
def ahora():
    return datetime.now(TZ_AR)


def fmt(ts):
    t = datetime.fromtimestamp(ts, TZ_AR)
    return t.strftime("%H:%M") if t.date() == ahora().date() else t.strftime("%d/%m %H:%M")


def numero_valido(numero):
    return bool(re.fullmatch(r"[0-9]{8,20}", numero or ""))


def normalizar(texto):
    """minúsculas, sin tildes ni signos: '¿Horários?' -> 'horarios'."""
    t = unicodedata.normalize("NFD", (texto or "").lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    t = re.sub(r"[^a-z0-9 ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def tiene(t, palabras):
    """True si alguna palabra o frase aparece COMPLETA en el texto ya normalizado."""
    envuelto = f" {t} "
    return any(f" {normalizar(p)} " in envuelto for p in palabras)


# ---- AJUSTES editables desde el panel (si no hay nada guardado, valen los de la sección 1)
DIAS_NOMBRES = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]


def _defaults():
    return {
        "nombre": NOMBRE_NEGOCIO,
        "saludo": SALUDO,
        "direccion": DIRECCION,
        "medios_pago": MEDIOS_DE_PAGO,
        "envios": TEXTO_ENVIO,
        "turnos": [{"nombre": n, "dias": list(d), "desde": a, "hasta": b} for n, d, a, b in TURNOS],
        "cerrado": DIAS_CERRADO,
        "feriados": list(FERIADOS),
        "fuera_horario": AVISO_FUERA_DE_HORARIO,
        "rapidas": list(RESPUESTAS_RAPIDAS),
        "link_resena": "",
        "web_activa": False,
        "web_whatsapp": "",
        "web_titular": WEB_TITULAR,
        "web_bajada": WEB_BAJADA,
        "web_direccion": WEB_DIRECCION,
        "web_portada": "",
        "web_logo": "",
        "web_aviso": WEB_AVISO,
        "web_ofertas": [],
    }


_aj_cache = [0.0, None]


def ajustes(forzar=False):
    if forzar or _aj_cache[1] is None or time.time() - _aj_cache[0] > 5:
        datos = _defaults()
        try:
            with tx() as con:
                for r in con.execute("SELECT clave, valor FROM ajustes").fetchall():
                    if r["clave"] in datos:
                        try:
                            datos[r["clave"]] = json.loads(r["valor"])
                        except ValueError:
                            pass
        except Exception:
            log.exception("No pude leer los ajustes: uso los valores del código")
        _aj_cache[0], _aj_cache[1] = time.time(), datos
    return _aj_cache[1]


def texto_resena():
    """Mensaje rápido para pedir la calificación (el link se carga en ⚙️ Ajustes)."""
    a = ajustes()
    t = f"¡Gracias por tu compra en {a['nombre']}! 🙌 Si quedaste conforme, ¿nos dejás tu calificación? ⭐⭐⭐⭐⭐ Nos ayuda muchísimo."
    link = (a.get("link_resena") or "").strip()
    return t + (f"\n{link}" if link else "")


def saludo_texto():
    a = ajustes()
    return a["saludo"].replace("{nombre}", a["nombre"])


def _hora_ok(h):
    return bool(re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", h or ""))


def _fecha_ok(txt):
    """Acepta 25/12/2026 o 2026-12-25 y devuelve 2026-12-25 (o None si no es una fecha)."""
    txt = txt.strip()
    for formato in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(txt, formato).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return None


def validar_ajustes(d):
    """Revisa lo que mandó el panel. Devuelve (datos_limpios, error)."""
    if not isinstance(d, dict):
        return None, "Datos inválidos."
    out = {}
    campos = {
        "nombre": (60, "El nombre del local", True),
        "saludo": (900, "El saludo", True),
        "direccion": (900, "La dirección", False),
        "medios_pago": (900, "Los medios de pago", False),
        "envios": (900, "El texto de envíos", False),
        "cerrado": (60, "Los días cerrados", False),
        "fuera_horario": (300, "El aviso fuera de horario", False),
        "link_resena": (300, "El link de calificación", False),
    }
    for clave, (maximo, etiqueta, obligatorio) in campos.items():
        if clave not in d:
            continue
        v = str(d[clave]).strip()
        if obligatorio and not v:
            return None, f"{etiqueta} no puede quedar vacío."
        if len(v) > maximo:
            return None, f"{etiqueta} es demasiado largo (máximo {maximo} letras)."
        out[clave] = v
    if "turnos" in d:
        ts = d["turnos"]
        if not isinstance(ts, list) or len(ts) > 8:
            return None, "Los horarios no son válidos."
        lista = []
        for t in ts:
            if not isinstance(t, dict):
                return None, "Los horarios no son válidos."
            nombre = str(t.get("nombre", "")).strip()[:40]
            dias = sorted({x for x in (t.get("dias") or []) if isinstance(x, int) and 0 <= x <= 6})
            desde, hasta = str(t.get("desde", "")), str(t.get("hasta", ""))
            if not nombre:
                return None, "Cada horario necesita un nombre (ej: Lunes a Viernes)."
            if not dias:
                return None, f"En el horario «{nombre}» elegí al menos un día."
            if not (_hora_ok(desde) and _hora_ok(hasta)):
                return None, f"En el horario «{nombre}» las horas no son válidas."
            if desde >= hasta:
                return None, f"En el horario «{nombre}» la hora de apertura tiene que ser anterior al cierre."
            lista.append({"nombre": nombre, "dias": dias, "desde": desde, "hasta": hasta})
        out["turnos"] = lista
    if "feriados" in d:
        crudo = d["feriados"]
        lineas = crudo.splitlines() if isinstance(crudo, str) else list(crudo or [])
        fechas = []
        for linea in lineas:
            linea = str(linea).strip()
            if not linea:
                continue
            f = _fecha_ok(linea)
            if f is None:
                return None, f"No entendí la fecha «{linea[:20]}». Escribila así: 25/12/2026."
            if f not in fechas:
                fechas.append(f)
        if len(fechas) > 100:
            return None, "Hay demasiados feriados cargados."
        out["feriados"] = sorted(fechas)
    if "rapidas" in d:
        crudo = d["rapidas"]
        lineas = crudo.splitlines() if isinstance(crudo, str) else list(crudo or [])
        frases = [str(x).strip() for x in lineas if str(x).strip()]
        if len(frases) > 12 or any(len(x) > 200 for x in frases):
            return None, "Las respuestas rápidas: máximo 12 frases de hasta 200 letras."
        out["rapidas"] = frases
    return out, ""


def guardar_ajustes(datos):
    with tx() as con:
        for clave, valor in datos.items():
            js = json.dumps(valor, ensure_ascii=False)
            con.execute(
                "INSERT INTO ajustes (clave, valor) VALUES (?,?) ON CONFLICT (clave) DO UPDATE SET valor=?",
                (clave, js, js),
            )
    ajustes(True)


def abierto_ahora():
    a = ajustes()
    t = ahora()
    if t.strftime("%Y-%m-%d") in a["feriados"]:
        return False
    hm = t.strftime("%H:%M")
    return any(t.weekday() in x["dias"] and x["desde"] <= hm < x["hasta"] for x in a["turnos"])


def texto_horarios(con_pregunta=False):
    a = ajustes()
    lineas = ["🕒 *¡Te esperamos en nuestro local!* 🛠️", ""]
    for x in a["turnos"]:
        lineas.append(f"📅 *{x['nombre']}:* {x['desde']} a {x['hasta']} hs")
    if a["cerrado"]:
        lineas.append(f"❌ *{a['cerrado']}:* Cerrado")
    lineas.append("")
    lineas.append("✅ ¡Ahora estamos abiertos!" if abierto_ahora() else "🌙 Ahora estamos cerrados.")
    if con_pregunta:
        lineas += ["", "¿Necesitás consultar por alguna herramienta o material en particular?"]
    return "\n".join(lineas)


# ---- CATÁLOGO: productos del código + fotos de la carpeta catalogo/ + productos cargados en el panel
EXT_FOTO = (".jpg", ".jpeg", ".png")
WEB_TITULAR = "Armá tu pedido y mandalo por WhatsApp"
WEB_BAJADA = "Elegí lo que necesitás y un vendedor te responde con precios y disponibilidad. Sin registrarte ni crear cuentas."
WEB_DIRECCION = "Av. O'Higgins, Salta"
WEB_AVISO = "Retirás en el local · Te respondemos el pedido por WhatsApp"
MAX_OFERTAS = 6
RE_IMG_WEB = re.compile(r"^web_[0-9a-f]{32}\.(jpg|png)$")
MAX_FOTOS_PRODUCTO = 6  # fotos por producto (la principal + 5)
PALABRAS_VACIAS = {"de", "del", "la", "el", "los", "las", "para", "con", "y", "en", "un", "una"}
_cat_cache = [0.0, []]


def raiz(w):
    return w[:-1] if len(w) > 3 and w.endswith("s") else w


def formas(t):
    """Todas las formas (singular/plural) de las palabras del mensaje."""
    out = set()
    for w in t.split():
        out.add(w)
        if len(w) > 3 and w.endswith("s"):
            out.add(w[:-1])
        if len(w) > 4 and w.endswith("es"):
            out.add(w[:-2])
    return out


def palabras_clave(termino):
    return [raiz(w) for w in normalizar(termino).split() if len(w) > 1 and w not in PALABRAS_VACIAS]


def _titulo(nombre):
    return nombre[:1].upper() + nombre[1:]


def _catalogo_base():
    """Productos que vienen de la carpeta catalogo/ y de PRODUCTOS (no editables desde el panel)."""
    cat = {}
    # 1) fotos sueltas en la carpeta catalogo/
    try:
        archivos = sorted(os.listdir(CATALOGO_DIR))
    except OSError:
        archivos = []
    for f in archivos:
        base, ext = os.path.splitext(f)
        if ext.lower() not in EXT_FOTO:
            continue
        nombre = re.sub(r"[_\-]+", " ", base).strip()
        clave = normalizar(nombre)
        if not clave:
            continue
        texto = ""
        try:
            with open(os.path.join(CATALOGO_DIR, base + ".txt"), encoding="utf-8") as fh:
                texto = fh.read().strip()[:900]
        except OSError:
            pass
        cat[clave] = {"clave": clave, "nombre": _titulo(nombre), "terms": [nombre], "texto": texto,
                      "origen": "c", "foto": f, "editable": False, "fuente": "carpeta"}
    # 2) productos escritos en este archivo (PRODUCTOS)
    for p in PRODUCTOS.values():
        clave = normalizar(p["nombre"])
        previo = cat.get(clave, {})
        foto = p.get("foto") or ""
        if not (foto and os.path.isfile(os.path.join(CATALOGO_DIR, foto))):
            foto = previo.get("foto", "")
        cat[clave] = {"clave": clave, "nombre": p["nombre"], "terms": [p["nombre"], *p.get("palabras", ())],
                      "texto": p.get("texto", ""), "origen": "c", "foto": foto, "editable": False,
                      "fuente": "código"}
    return cat


def _catalogo_armar():
    """Todos los productos (activos y pausados). El bot usa catalogo_actual(), que solo trae los activos."""
    cat = _catalogo_base()
    for p in cat.values():
        p.setdefault("categoria", "")
        p.setdefault("activo", True)
    # 3) productos cargados desde el panel (los más nuevos mandan). oculto=1: el vendedor lo quitó.
    #    Si el producto también viene de GitHub, lo del panel (categoría, pausa, texto) se suma a lo de GitHub.
    try:
        with tx() as con:
            filas = [dict(r) for r in con.execute(
                "SELECT clave, nombre, palabras, texto, foto, fotos, oculto, categoria, activo FROM productos").fetchall()]
        for r in filas:
            if r["oculto"]:
                cat.pop(r["clave"], None)
                continue
            base = cat.get(r["clave"])
            extras = [x.strip() for x in (r["palabras"] or "").split(",") if x.strip()]
            terms = [r["nombre"], *extras]
            if base:
                terms += [t for t in base["terms"] if normalizar(t) not in {normalizar(x) for x in terms}]
            propia = bool(r["foto"])
            cat[r["clave"]] = {
                "clave": r["clave"], "nombre": r["nombre"], "terms": terms,
                "texto": r["texto"] or (base["texto"] if base else ""),
                "origen": "m" if (propia or not base) else base["origen"],
                "foto": r["foto"] if (propia or not base) else base["foto"],
                "editable": True, "fuente": "panel" if not base else base["fuente"] + " + panel",
                "extras": [x for x in (r["fotos"] or "").split(",") if x],
                "categoria": (r["categoria"] or "").strip(), "activo": bool(r["activo"]),
                "foto_propia": propia,
            }
    except Exception:
        log.exception("No pude leer los productos del panel")
    return sorted(cat.values(), key=lambda p: p["nombre"].lower())


def catalogo_todo(forzar=False):
    """Todos los productos, también los pausados (lo usa el panel)."""
    if forzar or time.time() - _cat_cache[0] > 5:
        _cat_cache[1] = _catalogo_armar()
        _cat_cache[0] = time.time()
    return _cat_cache[1]


def catalogo_actual(forzar=False):
    """Solo los productos activos: lo que el bot ofrece a los clientes."""
    return [p for p in catalogo_todo(forzar) if p["activo"]]


def categorias_activas():
    """[(clave, título)] de las categorías con productos activos; los sin categoría van a 'Otros productos'."""
    vistas, hay_otros = {}, False
    for p in catalogo_actual():
        c = p.get("categoria") or ""
        if c:
            vistas.setdefault(normalizar(c), c)
        else:
            hay_otros = True
    lista = sorted(vistas.items(), key=lambda kv: kv[1].lower())
    if hay_otros and lista:
        lista.append(("_otros", "Otros productos"))
    return lista


def productos_de_categoria(clave):
    return [p for p in catalogo_actual()
            if (normalizar(p.get("categoria") or "") or "_otros") == clave]


def productos_en(t, pausados=False):
    """Productos del catálogo nombrados en el mensaje (ya normalizado). pausados=True busca solo entre los pausados."""
    f = formas(t)
    hallados = []
    for p in (catalogo_todo() if pausados else catalogo_actual()):
        if pausados and p["activo"]:
            continue
        mejor = None
        for term in p["terms"]:
            ws = palabras_clave(term)
            if ws and all(w in f for w in ws) and (mejor is None or len(ws) > len(mejor)):
                mejor = ws
        if mejor:
            hallados.append((p, set(mejor)))
    # si coincide "pintura latex", no mostramos también "pintura"
    return [p for p, ws in hallados if not any(ws < otro for _, otro in hallados)]


def productos_parciales(t):
    """Productos de los que el cliente nombró SOLO UNA PARTE (ej: 'cemento' para 'Cemento portland')."""
    f = formas(t)
    out = []
    for p in catalogo_actual():
        claves = {w for term in p["terms"] for w in palabras_clave(term) if len(w) >= 4}
        if claves & f:
            out.append(p)
    return out


def texto_productos():
    cat = catalogo_actual()
    if not cat:
        return "Para consultar por productos escribí *VENDEDOR*."
    if len(categorias_activas()) >= 2:
        partes = []
        for clave, titulo_c in categorias_activas():
            partes.append(f"*{titulo_c}*\n" + "\n".join(f"• {p['nombre']}" for p in productos_de_categoria(clave)[:15]))
        lista = "\n\n".join(partes)
    else:
        lista = "\n".join(f"• {p['nombre']}" for p in cat[:30])
    return (
        "🧰 Estos son los productos con info y foto:\n"
        f"{lista}\n\n"
        "Escribí el nombre del producto para verlo. Para cualquier otra consulta escribí *VENDEDOR*."
    )


_locks = {}
_locks_guardia = threading.Lock()


def lock_de(numero):
    """Un candado por cliente: sus mensajes se procesan de a uno, en orden."""
    with _locks_guardia:
        return _locks.setdefault(numero, threading.Lock())


# =====================================================================
# 5) GUARDAR Y LEER MENSAJES
# =====================================================================
def vista_previa(quien, tipo, texto):
    iconos = {
        "image": "📷 Foto", "document": "📄 Documento", "audio": "🎙️ Audio",
        "video": "🎬 Video", "sticker": "Sticker", "location": "📍 Ubicación",
    }
    base = iconos.get(tipo, "")
    if base and texto:
        base += ": " + texto
    cuerpo = (base or texto).replace("\n", " ")[:80]
    if quien == "bot":
        return "🤖 " + cuerpo
    if quien == "vendedor":
        return "Vos: " + cuerpo
    return cuerpo


def registrar(numero, quien, tipo="text", texto="", archivo="", nombre_archivo="",
              wamid="", estado="", error="", autor=""):
    t = time.time()
    with tx() as con:
        con.execute(
            "INSERT INTO conversaciones (numero, creada, ultimo) VALUES (?,?,?) ON CONFLICT (numero) DO NOTHING",
            (numero, t, t),
        )
        con.execute(
            "INSERT INTO mensajes (numero, quien, tipo, texto, archivo, nombre_archivo, ts, wamid, estado, error, autor) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (numero, quien, tipo, texto, archivo, nombre_archivo, t, wamid, estado, error, autor),
        )
        prev = vista_previa(quien, tipo, texto)
        if quien == "cliente":
            con.execute(
                "UPDATE conversaciones SET ultimo=?, ultimo_cliente=?, no_leidos=no_leidos+1, ult_texto=?, cierre_aviso=0 "
                "WHERE numero=?",
                (t, t, prev, numero),
            )
        else:
            con.execute(
                "UPDATE conversaciones SET ultimo=?, ult_texto=? WHERE numero=?", (t, prev, numero)
            )


def conv(numero):
    with tx() as con:
        return con.execute("SELECT * FROM conversaciones WHERE numero=?", (numero,)).fetchone()


def marcar(numero, **campos):
    claves = ", ".join(f"{k}=?" for k in campos)  # los nombres salen de este archivo, nunca del usuario
    with tx() as con:
        con.execute(f"UPDATE conversaciones SET {claves} WHERE numero=?", (*campos.values(), numero))


def evento(tipo, detalle=""):
    """Anota qué consultan los clientes (sin número de teléfono) para el reporte semanal."""
    try:
        with tx() as con:
            con.execute(
                "INSERT INTO eventos (ts, tipo, detalle) VALUES (?,?,?)",
                (time.time(), tipo, (detalle or "")[:200]),
            )
    except Exception:
        log.exception("No se pudo anotar el evento")


def marcar_visto(wamid):
    with tx() as con:
        cur = con.execute("INSERT INTO vistos (wamid, ts) VALUES (?,?) ON CONFLICT (wamid) DO NOTHING", (wamid, time.time()))
        return cur.rowcount == 1


def es_primer_mensaje(numero):
    with tx() as con:
        n = con.execute(
            "SELECT COUNT(*) AS n FROM mensajes WHERE numero=? AND quien!='cliente'", (numero,)
        ).fetchone()["n"]
    return n == 0


def sumar_fallo(numero):
    with tx() as con:
        con.execute("UPDATE conversaciones SET fallos=fallos+1 WHERE numero=?", (numero,))
        return con.execute("SELECT fallos FROM conversaciones WHERE numero=?", (numero,)).fetchone()["fallos"]


ORDEN_ESTADO = {"sent": 1, "delivered": 2, "read": 3, "failed": 9}


def actualizar_estado(st):
    """Meta avisa si un mensaje se entregó, se leyó o falló."""
    wamid = st.get("id")
    nuevo = st.get("status")
    if not wamid or nuevo not in ORDEN_ESTADO:
        return
    error = ""
    if nuevo == "failed":
        errs = st.get("errors") or [{}]
        e = errs[0]
        error = f"{e.get('title') or e.get('message') or 'No se pudo entregar'} ({e.get('code', '?')})"
        log.warning("WhatsApp no pudo entregar %s: %s", wamid, error)
    with tx() as con:
        fila = con.execute("SELECT id, estado FROM mensajes WHERE wamid=?", (wamid,)).fetchone()
        if fila is None:
            return
        if nuevo != "failed" and ORDEN_ESTADO.get(fila["estado"], 0) >= ORDEN_ESTADO[nuevo]:
            return
        con.execute("UPDATE mensajes SET estado=?, error=? WHERE id=?", (nuevo, error, fila["id"]))


# =====================================================================
# 6) ENVÍO A WHATSAPP (API de Meta)
# =====================================================================
def cabecera():
    return {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}


def a_destino(numero):
    if QUITAR_9_ARGENTINA and numero.startswith("549"):
        return "54" + numero[3:]
    return numero


def detalle_error(r):
    if r.status_code == 401:
        return "El token de WhatsApp venció o no es válido: hay que generar uno nuevo en Meta."
    try:
        return r.json()["error"]["message"]
    except Exception:
        return f"Meta respondió {r.status_code}"


def meta_post(payload):
    """Devuelve (ok, id_del_mensaje, error)."""
    try:
        r = requests.post(f"{GRAPH}/{PHONE_NUMBER_ID}/messages", headers=cabecera(), json=payload, timeout=15)
    except requests.RequestException as e:
        log.error("No se pudo conectar con WhatsApp: %r", e)
        return False, "", "No se pudo conectar con WhatsApp"
    log.info("ENVIO -> %s %s", r.status_code, r.text[:300])
    if r.ok:
        try:
            return True, r.json()["messages"][0]["id"], ""
        except Exception:
            return True, "", ""
    return False, "", detalle_error(r)


def enviar_texto(numero, texto):
    return meta_post({
        "messaging_product": "whatsapp", "to": a_destino(numero),
        "type": "text", "text": {"body": texto[:4000]},
    })


BTN_MENU = [("horarios", "🕒 Horarios"), ("productos", "🧱 Productos"), ("vendedor", "👤 Vendedor")]
BTN_AGREGADO = [("productos", "➕ Seguir agregando"), ("carrito", "🛒 Ver pedido"), ("pedir", "📋 Pedir presupuesto")]
BTN_PEDIDO = [("pedir", "📋 Pedir presupuesto"), ("productos", "➕ Seguir agregando"), ("vaciar", "🗑 Vaciar pedido")]
BTN_ARMAR = [("productos", "🧱 Ver productos"), ("otro", "✍️ Escribir pedido"), ("vendedor", "👤 Vendedor")]


def _payload_botones(numero, cuerpo, botones, imagen_id=None):
    inter = {
        "type": "button",
        "body": {"text": cuerpo[:1024]},
        "action": {"buttons": [
            {"type": "reply", "reply": {"id": i[:200], "title": t[:20]}} for i, t in botones[:3]
        ]},
    }
    if imagen_id:
        inter["header"] = {"type": "image", "image": {"id": imagen_id}}
    return {"messaging_product": "whatsapp", "to": a_destino(numero), "type": "interactive", "interactive": inter}


def enviar_botones(numero, cuerpo, botones=None, imagen_id=None):
    return meta_post(_payload_botones(numero, cuerpo, botones or BTN_MENU, imagen_id))


def enviar_lista(numero, cuerpo, boton, filas):
    """Lista desplegable de WhatsApp (hasta 10 filas)."""
    return meta_post({
        "messaging_product": "whatsapp", "to": a_destino(numero), "type": "interactive",
        "interactive": {
            "type": "list",
            "body": {"text": cuerpo[:1024]},
            "action": {"button": boton[:20], "sections": [
                {"title": "Productos", "rows": [{"id": f["id"][:200], "title": f["title"][:24]} for f in filas[:10]]}
            ]},
        },
    })


def subir_media(nombre, datos, mime):
    """Sube un archivo a Meta. Devuelve (id_del_archivo, error)."""
    try:
        r = requests.post(
            f"{GRAPH}/{PHONE_NUMBER_ID}/media", headers=cabecera(),
            data={"messaging_product": "whatsapp", "type": mime},
            files={"file": (nombre, datos, mime)}, timeout=40,
        )
        log.info("SUBIDA -> %s %s", r.status_code, r.text[:200])
        if r.ok:
            return r.json().get("id", ""), ""
        return "", detalle_error(r)
    except requests.RequestException as e:
        log.error("No se pudo subir el archivo: %r", e)
        return "", "No se pudo conectar con WhatsApp"
    except Exception as e:
        log.exception("Error subiendo archivo")
        return "", str(e)


def mime_por_extension(ruta):
    return {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}.get(
        os.path.splitext(ruta)[1].lower(), "")


MEDIA_IDS = {}  # fotos ya subidas a Meta: clave -> (id, hora). Meta las guarda ~30 días.


def _bytes_foto(origen, foto):
    if origen == "m":
        return leer_archivo(foto), mime_por_extension(foto)
    ruta = os.path.join(CATALOGO_DIR, foto)
    if not os.path.isfile(ruta):
        return None, ""
    return leer_catalogo(ruta), mime_por_extension(ruta)


def enviar_foto(numero, origen, foto, texto, botones=None):
    """Foto con texto. Si se pasan botones, va como tarjeta: foto arriba, texto y botones abajo."""
    datos, mime = _bytes_foto(origen, foto)
    if not datos or not mime:
        return False, "", "no hay foto"
    clave = f"{origen}/{foto}/{len(datos)}"  # si cambian la foto, cambia el tamaño y se vuelve a subir
    error = ""
    for intento in (1, 2):
        guardado = MEDIA_IDS.get(clave)
        if guardado and intento == 1 and time.time() - guardado[1] < 20 * 86400:
            media_id = guardado[0]
        else:
            media_id, error = subir_media(foto, datos, mime)
            if not media_id:
                return False, "", error
            MEDIA_IDS[clave] = (media_id, time.time())
        if botones:
            ok, wamid, error = meta_post(_payload_botones(numero, texto, botones, media_id))
        else:
            ok, wamid, error = meta_post({
                "messaging_product": "whatsapp", "to": a_destino(numero), "type": "image",
                "image": {"id": media_id, "caption": texto[:1024]},
            })
        if ok:
            return True, wamid, ""
        MEDIA_IDS.pop(clave, None)  # por si Meta ya la borró: la volvemos a subir
    return False, "", error


# ---- mensajes del bot (se envían Y se anotan en el panel) ------------
def decir(numero, texto, quien="bot"):
    ok, wamid, error = enviar_texto(numero, texto)
    registrar(numero, quien, "text", texto, wamid=wamid, estado="sent" if ok else "failed", error=error)
    return ok


def decir_menu(numero, intro):
    """Menú con 3 botones. Si Meta no lo acepta, manda el menú escrito."""
    ok, wamid, error = enviar_botones(numero, intro + "\n\nElegí una opción 👇")
    if ok:
        registrar(numero, "bot", "text", intro + "\n🔘 Menú: Horarios · Productos · Vendedor",
                  wamid=wamid, estado="sent")
        return
    log.warning("Los botones no funcionaron (%s): mando el menú escrito", error)
    decir(numero, intro + "\n\n" + MENU_ESCRITO)


def decir_botones(numero, cuerpo, botones, alternativa=""):
    """Mensaje con botones. Si Meta no los acepta, manda el texto solo."""
    ok, wamid, error = enviar_botones(numero, cuerpo, botones)
    if ok:
        registrar(numero, "bot", "text", cuerpo + "\n🔘 " + " · ".join(t for _, t in botones),
                  wamid=wamid, estado="sent")
        return True
    log.warning("Los botones no funcionaron (%s): mando solo el texto", error)
    return decir(numero, cuerpo + (("\n\n" + alternativa) if alternativa else ""))


def botones_producto(p):
    return [("add:" + p["clave"], "➕ Agregar al pedido"), ("productos", "🧱 Ver productos"), ("vendedor", "👤 Vendedor")]


def botones_producto_vendedor(p):
    """Botones del producto que manda un vendedor desde el panel: el cliente avisa que lo quiere o que tiene una duda."""
    return [("pq:" + p["clave"], "✅ Lo quiero"), ("pqduda", "💬 Tengo una duda")]


def enviar_fotos_extra(numero, p):
    """Las otras fotos del producto (si el vendedor cargó más de una), una detrás de otra."""
    for f in (p.get("extras") or [])[:MAX_FOTOS_PRODUCTO - 1]:
        ok, wamid, error = enviar_foto(numero, "m", f, "")
        if ok:
            registrar(numero, "bot", "image", "", archivo=f"m/{f}", wamid=wamid, estado="sent")
        else:
            log.warning("No pude mandar la foto extra %s (%s)", f, error)


def enviar_producto(numero, p):
    """Foto + descripción + botón para sumarlo al pedido (y las demás fotos del producto)."""
    enviar_producto_base(numero, p)
    if p.get("foto") and p.get("extras"):
        enviar_fotos_extra(numero, p)


def enviar_producto_base(numero, p):
    texto = p["texto"] or (
        f"🧰 *{p['nombre']}*\n\nPara consultar stock, medidas o precio, escribí *VENDEDOR*."
    )
    botones = botones_producto(p)
    alternativa = "Para armar tu pedido escribí *PEDIDO*."
    if p["foto"]:
        ok, wamid, error = enviar_foto(numero, p["origen"], p["foto"], texto, botones)
        if ok:
            registrar(numero, "bot", "image", texto + "\n🔘 " + " · ".join(t for _, t in botones),
                      archivo=f"{p['origen']}/{p['foto']}", wamid=wamid, estado="sent")
            return
        log.warning("La tarjeta con foto de %s falló (%s): pruebo con foto simple", p["foto"], error)
        ok, wamid, error = enviar_foto(numero, p["origen"], p["foto"], texto)
        if ok:
            registrar(numero, "bot", "image", texto, archivo=f"{p['origen']}/{p['foto']}",
                      wamid=wamid, estado="sent")
            decir_botones(numero, "¿Lo sumamos a tu pedido?", botones, alternativa)
            return
        log.warning("No pude mandar la foto %s (%s): mando solo el texto", p["foto"], error)
    decir_botones(numero, texto, botones, alternativa)


# =====================================================================
# 7) LÓGICA DEL BOT
# =====================================================================
PALABRAS_VENDEDOR = (
    "vendedor", "vendedora", "asesor", "asesora", "humano", "operador", "operadora", "persona",
    "hablar con alguien", "atencion personalizada",
)
PALABRAS_PRECIO = (
    "precio", "precios", "cuanto sale", "cuanto salen", "cuanto cuesta", "cuanto cuestan",
    "cuanto vale", "cuanto esta", "cuanto me sale", "costo",
)
PALABRAS_HORARIOS = ("horario", "horarios", "hora", "abren", "abre", "abierto", "abiertos",
                     "cierran", "cierra", "atienden")
PALABRAS_DIRECCION = ("direccion", "ubicacion", "donde estan", "donde queda", "donde quedan",
                      "donde esta", "como llego")
PALABRAS_ENVIO = ("envio", "envios", "delivery", "domicilio", "entregan", "mandan", "reparto")
PALABRAS_PAGO = ("medios de pago", "formas de pago", "pagar", "pago", "tarjeta", "tarjetas",
                 "efectivo", "transferencia", "cuotas", "mercado pago", "debito", "credito")
PALABRAS_PRODUCTOS = ("productos", "catalogo", "que venden", "que vende", "que tienen")
PALABRAS_MENU = ("menu", "opciones", "ayuda", "inicio", "info", "informacion")
PALABRAS_SALUDO = ("hola", "buenas", "buen dia", "buenos dias", "buenas tardes", "buenas noches", "hey")
PALABRAS_GRACIAS = ("gracias", "muchas gracias", "mil gracias")
# Mensajes de despedida: el bot NO contesta (ni "gracias", ni "igualmente", ni "ok", ni solo emojis).
CIERRE_FUERTES = {"gracias", "gracia", "ok", "oka", "okey", "okay", "okey", "dale", "listo", "perfecto",
                  "genial", "excelente", "buenisimo", "barbaro", "joya", "igualmente", "igual", "chau",
                  "chao", "adios", "saludos", "abrazo", "abrazos", "vale", "entendido", "gracais", "grax",
                  "gracias", "hablamos", "cuidate", "cuidense", "bueno", "bien", "ya", "tranqui", "tranquilo"}
CIERRE_RELLENO = {"muchas", "mil", "muchisimas", "muy", "buen", "buena", "buenas", "dia", "dias", "tarde",
                  "tardes", "noche", "noches", "finde", "semana", "tambien", "igual", "de", "nada", "por",
                  "todo", "la", "el", "lo", "te", "les", "se", "a", "vos", "ustedes", "hasta", "luego",
                  "manana", "nos", "vemos", "que", "descanses", "disfrutes", "estes", "esten", "bien",
                  "pasen", "pases", "lindo", "linda", "ahi", "estamos", "gracias", "y", "e", "un", "gran",
                  "saludo", "cordial", "cordiales", "atencion", "ayuda", "rapido", "rapida", "respuesta",
                  "info", "informacion", "entonces", "mas", "ahora", "despues", "paso", "pasamos", "voy",
                  "veo", "vemos", "avisamos", "aviso", "aviso", "ahi", "voy", "me", "mi"}


def es_cierre(texto):
    """True si el mensaje es solo una despedida/agradecimiento ('Ok, gracias', 'Igualmente', '👍').
    'Buenas tardes' solo NO es cierre (es un saludo); 'gracias, tienen cemento?' tampoco."""
    t = normalizar(texto)
    if not t:  # solo emojis o signos
        return True
    palabras = t.split()
    if len(palabras) > 8:
        return False
    if not all(w in CIERRE_FUERTES or w in CIERRE_RELLENO for w in palabras):
        return False
    return any(w in CIERRE_FUERTES for w in palabras)
BOTONES = {"horarios": "horarios", "productos": "productos", "vendedor": "vendedor"}
PALABRAS_PRESUPUESTO = ("presupuesto", "presupuestos", "cotizacion", "cotizar")
PALABRAS_PEDIDO = ("mi pedido", "ver pedido", "pedido", "carrito", "mi carrito")
PALABRAS_CANCELAR = ("no", "nada", "cancelar", "cancelo", "cancela", "olvidalo", "dejalo", "salir")
NUMEROS = {"un", "uno", "una", "dos", "tres", "cuatro", "cinco", "seis", "siete", "ocho", "nueve", "diez",
           "once", "doce", "quince", "veinte", "treinta", "cuarenta", "cincuenta", "cien", "medio", "media",
           "docena", "varios", "varias"}
UNIDADES = {"bolsa", "caja", "metro", "kilo", "litro", "unidad", "rollo", "par", "bidon", "lata", "m", "kg", "lt", "mt"}
NUM_PALABRAS = {"un": 1, "uno": 1, "una": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5, "seis": 6, "siete": 7,
                "ocho": 8, "nueve": 9, "diez": 10, "once": 11, "doce": 12, "quince": 15, "veinte": 20, "treinta": 30,
                "cuarenta": 40, "cincuenta": 50, "cien": 100, "docena": 12}
UNIDADES_EXTRA = {"gr", "grs", "gramo", "gramos", "g", "cc", "ml", "cm", "mm"}
SALUDOS_SUELTOS = {"hola", "holaa", "holaaa", "ola", "buenas", "buena", "buen", "buenos", "dia", "dias", "tarde", "tardes",
                   "noche", "noches", "hey", "hello", "que", "tal", "como", "estan", "esta", "estas", "andan", "anda",
                   "va", "todo", "bien", "ustedes", "saludos", "los", "les", "un", "gusto"}
SALUDOS_FUERTES = {"hola", "holaa", "holaaa", "ola", "buenas", "buenos", "buen", "hey", "hello"}
MAX_ITEMS_PEDIDO = 30
MAX_LINEAS_LISTA = 40


def es_solo_saludo(t):
    """'hola buenas tardes' -> True; 'hola, tienen cemento?' -> False (t ya normalizado)."""
    palabras = t.split()
    return bool(palabras) and all(w in SALUDOS_SUELTOS for w in palabras) and any(w in SALUDOS_FUERTES for w in palabras)


def partir_cantidad(seg):
    """'5 flexibles gris' -> ('flexibles gris', '5'); 'dos bolsas de cal' -> ('cal', '2 bolsas'); 'cemento' -> ('cemento', '')."""
    seg = " ".join(seg.split())
    cant, resto = "", seg
    m = re.match(r"^(\d+(?:[.,]\d+)?)(?![/\d])\s*(.*)$", seg)
    if m:
        cant, resto = m.group(1).replace(",", "."), m.group(2)
    else:
        mw = re.match(r"^([A-Za-zÁÉÍÓÚáéíóúñÑ]+)\s+(.+)$", seg)
        if mw and normalizar(mw.group(1)) in NUM_PALABRAS:
            cant, resto = str(NUM_PALABRAS[normalizar(mw.group(1))]), mw.group(2)
    if cant:
        mu = re.match(r"^([A-Za-zÁÉÍÓÚáéíóúñÑ]+)\b\s*(?:de\s+)?(.*)$", resto)
        if mu:
            w = normalizar(mu.group(1))
            if raiz(w) in UNIDADES or w in UNIDADES_EXTRA:
                cant, resto = cant + " " + mu.group(1), mu.group(2)
        resto = re.sub(r"^(?:x|de)\s+", "", resto, flags=re.I)
    resto = resto.strip(" .,;:-")
    if not resto:  # era solo un número: lo dejamos como nombre
        return seg[:80], ""
    return resto[:80], cant[:40]


def partir_items(texto):
    """Convierte lo que escribe el cliente en una lista de (producto, cantidad).
    Sirve para listas con varias líneas, viñetas, punto y coma o comas ('2 cal, 3 cemento')."""
    partes = re.split(r"[\r\n]+|;|•|·", texto or "")
    lineas = []
    for p in partes:
        p = re.sub(r"(?<=\d),(?=\d)", ".", p)  # 2,5 mm -> 2.5 mm (la coma decimal no separa productos)
        p = re.sub(r"^[\-\*–—]+\s*", "", p.strip())
        p = re.sub(r"^\d{1,2}\s*[\)\.]\s+", "", p)  # numeración "1) cemento", "2. cal"
        if not p:
            continue
        if "," in p:
            sub = [x.strip() for x in p.split(",") if x.strip()]
            if sum(1 for x in sub if partir_cantidad(x)[1]) >= 2:
                lineas.extend(sub)
                continue
        lineas.append(p)
    items = []
    for p in lineas[:MAX_LINEAS_LISTA]:
        t = normalizar(p)
        encabezado = p.rstrip().endswith(":") or (tiene(t, PALABRAS_PRESUPUESTO) and not re.search(r"\d", t))
        if not t or es_solo_saludo(t) or es_cierre(p) or encabezado:
            continue
        items.append(partir_cantidad(p))
    # frase de presentación antes de la lista ("y materiales q hay q comprar es"): no es un producto
    if sum(1 for _, c in items if c) >= 2:
        while items and not items[0][1] and len(items[0][0].split()) >= 4:
            items.pop(0)
    return items


def es_lista_pedido(items):
    """Varios productos con cantidad (al menos la mitad): es un pedido, no una consulta suelta."""
    con_cant = sum(1 for _, c in items if c)
    return len(items) >= 2 and con_cant >= 2 and con_cant * 2 >= len(items)


def termina_incompleto(texto):
    """'me podría hacer un presupuesto de' -> True: seguro sigue escribiendo, esperamos más."""
    t = (texto or "").strip()
    if not t:
        return False
    if t.endswith((":", ",", "...", "…", " -")):
        return True
    ult = normalizar(t).split()[-1:]
    return bool(ult) and ult[0] in {"de", "del", "con", "para", "y", "e", "o", "u", "que", "q", "los", "las", "el", "la",
                                    "un", "una", "unos", "unas", "por", "a", "en", "mi", "su", "sin", "pero"}


def agregar_lista(numero, items):
    """Suma cada línea como un producto del pedido y le muestra al cliente lo que anotamos."""
    agregados, sobran = [], 0
    for nombre, cant in items:
        if carrito_agregar(numero, "", nombre, cant):
            agregados.append({"nombre": nombre, "cantidad": cant})
            evento("pedido_item", "lista")
        else:
            sobran += 1
    if not agregados:
        decir(numero, "Tu pedido ya tiene muchos productos. Pedí el presupuesto y después seguimos 🙂")
        return mostrar_carrito(numero)
    mostrados = agregados[:12]
    resumen = texto_items(mostrados) + (f"\n…y {len(agregados) - 12} más" if len(agregados) > 12 else "")
    aviso = f"\n\n⚠️ Quedaron {sobran} sin anotar: el pedido tiene el máximo de {MAX_ITEMS_PEDIDO} productos." if sobran else ""
    decir_botones(numero, f"✅ Anoté {len(agregados)} producto{'s' if len(agregados) != 1 else ''} en tu pedido:\n{resumen}{aviso}",
                  BTN_AGREGADO, "Escribí *PEDIDO* para ver tu pedido o *PRESUPUESTO* para pedirlo.")
ESPERA_VENCE = 20 * 60  # si el cliente no contesta la cantidad en 20 minutos, se olvida


# ---- pedido (carrito) del cliente: no tiene precios; el presupuesto lo arma una persona
def tiene_cantidad(t):
    return bool(re.search(r"\d", t)) or any(w in NUMEROS or raiz(w) in UNIDADES for w in t.split())


def carrito_items(numero):
    with tx() as con:
        return [dict(r) for r in con.execute(
            "SELECT clave, nombre, cantidad FROM carrito WHERE numero=? ORDER BY id", (numero,)).fetchall()]


def carrito_agregar(numero, clave, nombre, cantidad):
    with tx() as con:
        n = con.execute("SELECT COUNT(*) AS n FROM carrito WHERE numero=?", (numero,)).fetchone()["n"]
        if n >= MAX_ITEMS_PEDIDO:
            return False
        con.execute("INSERT INTO carrito (numero, clave, nombre, cantidad, ts) VALUES (?,?,?,?,?)",
                    (numero, clave, nombre[:80], cantidad[:40], time.time()))
    return True


def carrito_vaciar(numero):
    with tx() as con:
        con.execute("DELETE FROM carrito WHERE numero=?", (numero,))


def texto_items(items):
    return "\n".join("• " + i["nombre"] + (f" — {i['cantidad']}" if i["cantidad"] else "") for i in items)


def buscar_producto(clave):
    return next((p for p in catalogo_actual() if p["clave"] == clave), None)


def poner_espera(numero, tipo):
    marcar(numero, espera=f"{tipo}@{int(time.time())}")


def espera_vigente(c):
    """Lo que el bot está esperando del cliente ('cant:clave' o 'libre'), o '' si no hay o venció."""
    crudo = (c["espera"] if c else "") or ""
    if "@" not in crudo:
        return ""
    tipo, _, ts = crudo.rpartition("@")
    try:
        return tipo if time.time() - int(ts) < ESPERA_VENCE else ""
    except ValueError:
        return ""


def mostrar_categorias(numero):
    """Primer menú de 'Ver productos' cuando hay 2 o más categorías: el cliente elige el rubro."""
    cats = categorias_activas()[:9]
    filas = [{"id": "cat:" + c, "title": t[:24]} for c, t in cats]
    filas.append({"id": "otro", "title": "✍️ Otro producto"})
    ok, wamid, error = enviar_lista(numero, "🧰 ¿Qué estás buscando? Elegí una categoría 👇", "Ver categorías", filas)
    if ok:
        registrar(numero, "bot", "text", "🧰 Lista de categorías: " + " · ".join(t for _, t in cats),
                  wamid=wamid, estado="sent")
        return True
    log.warning("La lista de categorías no funcionó (%s): mando los nombres escritos", error)
    return decir(numero, texto_productos())


def mostrar_productos(numero, pagina=0, categoria=""):
    """Lista desplegable: el cliente toca un producto y recibe su foto y detalle.
    Si hay varias categorías, primero elige la categoría (categoria='' = menú de categorías)."""
    if not categoria and len(categorias_activas()) >= 2:
        return mostrar_categorias(numero)
    cat = productos_de_categoria(categoria) if categoria else catalogo_actual()
    if not cat:
        return decir(numero, "Para consultar por productos escribí *VENDEDOR*.")
    con_cats = bool(categoria)
    sufijo = ":" + categoria if categoria else ""
    tope = 9 - (1 if con_cats else 0)          # filas libres para productos (el resto: otro, categorías)
    por_pagina = tope - 2                       # si hay que paginar: dejamos lugar para anterior/siguiente
    if len(cat) <= tope:
        visibles, pagina, hay_mas = cat, 0, False
    else:
        ultima = (len(cat) - 1) // por_pagina
        pagina = max(0, min(pagina, ultima))
        visibles = cat[pagina * por_pagina:(pagina + 1) * por_pagina]
        hay_mas = pagina < ultima
    filas = [{"id": "prod:" + p["clave"], "title": p["nombre"]} for p in visibles]
    if pagina > 0:
        filas.append({"id": f"pag:{pagina - 1}{sufijo}", "title": "⬅️ Anteriores"})
    if hay_mas:
        filas.append({"id": f"pag:{pagina + 1}{sufijo}", "title": "➡️ Ver más"})
    if con_cats:
        filas.append({"id": "cats", "title": "↩️ Categorías"})
    filas.append({"id": "otro", "title": "✍️ Otro producto"})
    titulo_c = dict(categorias_activas()).get(categoria, "")
    intro = f"🧰 *{titulo_c}*: elegí un producto para ver su foto y detalles 👇" if titulo_c else \
        "🧰 Elegí un producto para ver su foto y detalles 👇"
    ok, wamid, error = enviar_lista(numero, intro, "Ver productos", filas)
    if ok:
        registrar(numero, "bot", "text", f"🧰 Lista de productos ({len(cat)})\n🔘 Toca un producto para ver su foto",
                  wamid=wamid, estado="sent")
        return True
    log.warning("La lista no funcionó (%s): mando los nombres escritos", error)
    return decir(numero, texto_productos())


def mostrar_carrito(numero):
    items = carrito_items(numero)
    if not items:
        return decir_botones(numero, "🛒 Tu pedido está vacío todavía. Elegí productos o escribí lo que necesitás 👇",
                             BTN_ARMAR, "Escribí *PRODUCTOS* para ver el catálogo.")
    return decir_botones(
        numero,
        "🛒 *Tu pedido:*\n" + texto_items(items) +
        "\n\nCuando esté listo, pedí el presupuesto y un vendedor te pasa los precios.",
        BTN_PEDIDO, "Escribí *PRESUPUESTO* para pedirlo o *PRODUCTOS* para seguir agregando.")


def ofrecer_armar_pedido(numero):
    poner_espera(numero, "libre")  # lo próximo que escriba (aunque no toque el botón) se anota como su pedido
    return decir_botones(
        numero,
        "📋 ¡Claro! Para el presupuesto armá tu pedido: elegí productos del catálogo o escribí lo que "
        "necesitás. Un vendedor te pasa los precios.",
        BTN_ARMAR, "Escribí *PRODUCTOS* para ver el catálogo o *VENDEDOR* para hablar con una persona.")


def pedir_presupuesto(numero):
    items = carrito_items(numero)
    if not items:
        return mostrar_carrito(numero)
    resumen = texto_items(items)
    with tx() as con:
        con.execute("INSERT INTO pedidos (numero, items, ts) VALUES (?,?,?)",
                    (numero, json.dumps(items, ensure_ascii=False), time.time()))
    carrito_vaciar(numero)
    marcar(numero, espera="")
    derivar(numero, "presupuesto",
            "✅ ¡Listo! Este es tu pedido:\n" + resumen +
            "\n\n🔔 Se lo pasé a un vendedor, que te prepara el presupuesto con los precios actualizados "
            "y te lo envía por acá.")


def manejar_accion(numero, bid):
    """Toques en la lista de productos y en los botones del pedido. Devuelve True si era uno de los nuestros."""
    if bid.startswith("prod:"):
        p = buscar_producto(bid[5:])
        if p is None:
            decir(numero, "Ese producto ya no está disponible.")
            return mostrar_productos(numero) or True
        evento("producto", p["clave"])
        enviar_producto(numero, p)
    elif bid == "pqduda":  # botón del producto que mandó un vendedor (si el chat volvió al bot)
        derivar(numero, "consulta_producto", DERIVACION)
    elif bid.startswith("add:") or bid.startswith("pq:"):
        p = buscar_producto(bid.split(":", 1)[1])
        if p is None:
            decir(numero, "Ese producto ya no está disponible.")
            return mostrar_productos(numero) or True
        poner_espera(numero, "cant:" + p["clave"])
        decir(numero, f"¿Cuánto querés de *{p['nombre']}*? (ej: 2 bolsas, 10 unidades)")
    elif bid.startswith("cat:"):
        mostrar_productos(numero, 0, bid[4:])
    elif bid == "cats":
        mostrar_categorias(numero)
    elif bid.startswith("pag:"):
        num, _, cat_clave = bid[4:].partition(":")
        try:
            mostrar_productos(numero, int(num), cat_clave)
        except ValueError:
            mostrar_productos(numero)
    elif bid == "otro":
        poner_espera(numero, "libre")
        decir(numero, "✍️ Escribime qué necesitás y la cantidad (ej: 10 metros de cable).")
    elif bid == "carrito":
        mostrar_carrito(numero)
    elif bid == "vaciar":
        carrito_vaciar(numero)
        decir_botones(numero, "🗑 Listo, vaciaste tu pedido.", BTN_MENU, "Escribí *PRODUCTOS* si querés empezar de nuevo.")
    elif bid == "pedir":
        pedir_presupuesto(numero)
    elif bid == "consulta_si":
        marcar(numero, espera="")
        derivar(numero, "consulta", DERIVACION_NO_CARGADO)
    elif bid == "consulta_no":
        marcar(numero, espera="")
        decir_menu(numero, "Perfecto 👍")
    elif bid == "sigo":
        marcar(numero, cierre_aviso=0)
        decir_menu(numero, "¡Perfecto! ¿En qué te ayudo?")
    elif bid == "nosigo":
        marcar(numero, cierre_aviso=-1, espera="")
        decir(numero, TEXTO_NO_SIGO + (TEXTO_CIERRE_PEDIDO if carrito_items(numero) else ""))
        evento("cierre_cliente")
    else:
        return False
    return True


def manejar_espera(numero, texto, espera):
    """El cliente estaba por decirnos una cantidad (o un producto que no está en el catálogo).
    Devuelve True si este mensaje era esa respuesta; False si hay que atenderlo normalmente."""
    t = normalizar(texto)
    if espera == "consulta":  # le ofrecimos que un vendedor confirme algo: puede contestar escribiendo
        palabras = t.split()
        if palabras and len(palabras) <= 4 and palabras[0] in AFIRMA and "no" not in palabras:
            marcar(numero, espera="")
            derivar(numero, "consulta", DERIVACION_NO_CARGADO)
            return True
        if palabras and len(palabras) <= 4 and palabras[0] == "no":
            marcar(numero, espera="")
            decir_menu(numero, "Perfecto 👍")
            return True
        marcar(numero, espera="")  # escribió otra cosa: se atiende como cualquier mensaje
        return False
    if es_cierre(texto):  # "ok gracias": no es un producto ni una cantidad; se cierra en silencio
        marcar(numero, espera="", fallos=0)
        evento("cierre")
        return True
    if not t or tiene(t, PALABRAS_VENDEDOR):
        marcar(numero, espera="")
        return False
    if t in PALABRAS_CANCELAR:
        marcar(numero, espera="")
        decir_menu(numero, "Sin problema 👍")
        return True
    if espera.startswith("cant:"):
        if not tiene_cantidad(t):
            marcar(numero, espera="")  # no era una cantidad: lo atendemos como cualquier mensaje
            return False
        clave = espera[5:]
        p = buscar_producto(clave)
        nombre, cantidad = (p["nombre"] if p else clave), texto.strip()[:40]
    else:  # "libre": lo que el cliente escribe es su pedido (uno o varios productos, uno por línea)
        corto_de_consulta = (not tiene_cantidad(t) and len(t.split()) <= 4 and any(
            tiene(t, g) for g in (PALABRAS_PEDIDO, PALABRAS_PRESUPUESTO, PALABRAS_HORARIOS, PALABRAS_DIRECCION,
                                  PALABRAS_PAGO, PALABRAS_ENVIO, PALABRAS_PRECIO, PALABRAS_PRODUCTOS, PALABRAS_MENU)))
        if es_solo_saludo(t) or corto_de_consulta or (("?" in texto or "¿" in texto) and not tiene_cantidad(t)):
            marcar(numero, espera="")  # es una consulta o un saludo, no un producto
            return False
        if not tiene_cantidad(t) and (len(t.split()) >= 6 or tiene(t, MARCAS_DUDA)):
            # describe lo que busca ("cola para madera, no recuerdo el nombre..."): no es un ítem de pedido, lo ve un vendedor
            marcar(numero, espera="")
            derivar_no_cargado(numero, texto)
            return True
        items = partir_items(texto)
        if not items:
            if texto.strip().endswith(":") or (tiene(t, PALABRAS_PRESUPUESTO) and termina_incompleto(texto)):
                return True  # solo encabezado ("me podrías hacer un presupuesto de:"): esperamos la lista sin molestar
            marcar(numero, espera="")
            return False  # algo como "presupuesto" a secas: lo atiende el flujo normal
        
        marcar(numero, espera="")
        if len(items) > 1:
            agregar_lista(numero, items)
            return True
        clave, (nombre, cantidad) = "", items[0]
    marcar(numero, espera="")
    if not carrito_agregar(numero, clave, nombre, cantidad):
        decir(numero, "Tu pedido ya tiene muchos productos. Pedí el presupuesto y después seguimos 🙂")
        mostrar_carrito(numero)
        return True
    evento("pedido_item", clave or "libre")
    decir_botones(numero, f"✅ Agregué *{nombre}*" + (f" — {cantidad}" if cantidad else "") + " a tu pedido.",
                  BTN_AGREGADO, "Escribí *PEDIDO* para ver tu pedido o *PRESUPUESTO* para pedirlo.")
    return True


def esperando_vendedor(c):
    """Derivada pero todavía ningún vendedor la aceptó ni respondió: el bot sigue ayudando con lo básico."""
    return bool(c and c["humano"] and c["pide_vendedor"] and not c["atiende"])


def bot_callado(c):
    """True cuando ya la atiende una persona (la aceptó o respondió): el bot no dice nada."""
    return bool(c and c["humano"] and not esperando_vendedor(c))


_aviso_espera = {}  # numero -> hora del último "Ya avisamos"


def avisar_espera(numero):
    _aviso_espera[numero] = time.time()
    decir_botones(numero, "🔔 Ya avisé a un vendedor, te responde por acá. Mientras, podés ver 👇",
                  [("horarios", "🕒 Horarios"), ("productos", "🧱 Productos")],
                  "Mientras esperás podés escribir *HORARIOS* o *PRODUCTOS*.")


def derivar(numero, motivo, mensaje):
    """Pasa la conversación a una persona y el panel marca el 🔔. Mientras ningún vendedor la acepte,
    el bot sigue contestando horarios, productos, etc. (no vuelve a derivar ni dice 'no entendí')."""
    if esperando_vendedor(conv(numero)):
        evento("vendedor_repetido", motivo)
        if motivo == "archivo" and time.time() - _aviso_espera.get(numero, 0) < 120:
            return  # ya le dijimos "ya avisamos" hace un momento: no repetimos por cada foto
        return avisar_espera(numero)
    evento("vendedor", motivo)
    marcar(numero, humano=1, pide_vendedor=1, pide_desde=time.time(), fallos=0, atiende="")
    if not abierto_ahora():
        mensaje += "\n\n" + ajustes()["fuera_horario"]
    _aviso_espera[numero] = time.time()  # recién le avisamos: no repetirlo por cada foto que siga mandando
    decir(numero, mensaje)


# =====================================================================
# 7c) RECONOCIMIENTO MENOS RÍGIDO: ¿el cliente pide algo más específico de lo que tenemos cargado?
# =====================================================================
_SIN_VALOR_CRUDO = """
disculpa disculpe disculpen perdon perdona perdonen buenas buenos dias tardes noches hola
tenes tiene tienen tenia tenian tendra tendran tendras tenemos tengo tenga tengan hay venden vende vendes vendemos
necesito necesitas necesitaba necesitamos necesitan quiero queres quiere quieren quisiera quisiese queria queremos
busco buscas buscamos buscando buscaba consulta consultar consulto consultas pregunta preguntar preguntaba favor gracias
podes puedo pueden puede podria podrian podrias saber ver mostrar mostrame mandame pasame decime avisame fijate
stock disponible disponibles algun alguna algunos algunas alguno ahi aca aqui hoy ayer manana ahora tambien ademas
ustedes usted bien buen bueno buena cuanto cuantos cuantas cual cuales como cuando donde porque esto esta estos estas
ese esa eso esos esas aquel otro otra otros otras algo nada todo toda todos todas mismo misma cosa cosas tipo
marca modelo medida medidas grande grandes chico chica chicos chicas mediano mediana comprar compro llevar llevo
estoy estamos estan sera serian seria tanto tanta unos unas entre desde hasta sobre pero aunque solo solamente
cada mas menos muy todavia siempre nunca alguien nadie producto productos articulo articulos material materiales
casa obra trabajo local negocio cliente duda dudas tema ayuda info informacion atencion recuerdo nombre acuerdo
recomienden recomiendan recomendas recomendar sirve
blanco blanca negro negra gris rojo roja azul verde amarillo marron naranja celeste rosa violeta dorado plateado
metro metros mts centimetro centimetros milimetro milimetros litro litros kilo kilos kilogramos gramos pulgada pulgadas
bolsa bolsas caja cajas rollo rollos unidad unidades pieza piezas par pares juego juegos
"""
SIN_VALOR = set()
for _w in _SIN_VALOR_CRUDO.split():
    SIN_VALOR.add(_w)
    SIN_VALOR.add(raiz(_w))
CONSULTA_PRODUCTO = ("tenes", "tienen", "tiene", "tendran", "tendras", "venden", "vende", "hay", "busco", "buscando",
                     "necesito", "necesitaba", "quiero", "queria", "quisiera", "consulta", "consulto", "stock",
                     "disponible", "trabajan con", "manejan")
DERIVACION_NO_CARGADO = "Listo 👍 Un vendedor te lo confirma por acá. 🔔"
TEXTO_OFRECER_CONSULTA = "No estoy seguro de tener eso 🤔 ¿Querés que un vendedor te lo confirme?"
BTN_CONSULTA = [("consulta_si", "✅ Sí, consultar"), ("consulta_no", "❌ No, gracias")]
BTN_SEGUIS = [("sigo", "✅ Sí, sigo"), ("nosigo", "❌ No, gracias")]
AFIRMA = {"si", "sii", "siii", "sip", "dale", "ok", "okey", "oka", "bueno", "claro", "obvio", "listo", "porfa", "por"}
MARCAS_DUDA = ("no recuerdo", "no me acuerdo", "no se el nombre", "no se como se llama", "como se llama", "no se cual",
               "parecido", "algo para", "algo que", "para que sirve", "que me recomiendan", "que me recomendas",
               "me recomiendan", "me recomendas", "no se que")


def _vocabulario_conocido():
    voc = set()
    for pr in catalogo_todo():
        for term in pr["terms"]:
            voc.update(palabras_clave(term))
    for grupo in (PALABRAS_VENDEDOR, PALABRAS_PRECIO, PALABRAS_HORARIOS, PALABRAS_DIRECCION, PALABRAS_ENVIO,
                  PALABRAS_PAGO, PALABRAS_PRODUCTOS, PALABRAS_MENU, PALABRAS_SALUDO, PALABRAS_GRACIAS,
                  PALABRAS_PRESUPUESTO, PALABRAS_PEDIDO, PALABRAS_CANCELAR):
        for frase in grupo:
            voc.update(raiz(w) for w in normalizar(frase).split())
    return voc


def palabras_sin_conocer(t):
    """Palabras 'de contenido' del mensaje que no son del catálogo ni de las que el bot entiende
    (ej: 'lavarropas' en 'manguera para lavarropas'). Si hay, el cliente pide algo más específico."""
    voc = _vocabulario_conocido()
    extras = []
    for w in t.split():
        if len(w) < 4 or any(ch.isdigit() for ch in w):
            continue
        r = raiz(w)
        if w in PALABRAS_VACIAS or w in SIN_VALOR or r in SIN_VALOR or w in voc or r in voc:
            continue
        if len(w) > 4 and w.endswith("es") and w[:-2] in voc:
            continue
        extras.append(w)
    return extras


def derivar_no_cargado(numero, texto):
    """El cliente pidió algo que no tenemos cargado: le preguntamos con botones Sí/No si quiere que lo vea un vendedor."""
    evento("no_entendido", texto)       # queda en el reporte: son ideas de productos para cargar
    evento("producto_no_cargado", texto)
    if esperando_vendedor(conv(numero)):
        return avisar_espera(numero)    # ya hay un vendedor avisado: él lo va a leer
    poner_espera(numero, "consulta")
    return decir_botones(numero, TEXTO_OFRECER_CONSULTA, BTN_CONSULTA, "Respondé SI y te paso con un vendedor.")


# =====================================================================
# 7d) CIERRE DE CONVERSACIONES QUE QUEDARON SIN RESPUESTA
# =====================================================================
def _num_env(nombre, defecto):
    try:
        return float(os.environ.get(nombre, defecto))
    except ValueError:
        return float(defecto)


ESPERA_OCUPADOS_MIN = _num_env("ESPERA_OCUPADOS_MIN", "8")    # sin respuesta del vendedor a los 8 min: aviso al cliente (0 = apagado)
REAVISO_OCUPADOS_MIN = _num_env("REAVISO_OCUPADOS_MIN", "30")  # y no se repite antes de 30 min
VOLVER_BOT_HORAS = _num_env("VOLVER_BOT_HORAS", "1")           # el vendedor ya contestó y pasó 1 h: vuelve al bot (0 = apagado)
VOLVER_BOT_SIN_RESPUESTA_HORAS = _num_env("VOLVER_BOT_SIN_RESPUESTA_HORAS", "6")  # el cliente sigue sin respuesta a las 6 hs: vuelve al bot
TEXTO_OCUPADOS = "Nuestros vendedores están ocupados atendiendo a otros clientes 🙏 En breve te responden por acá."
TEXTO_DEMORA = "Disculpá la demora 🙏 Mientras tanto te sigo ayudando yo."
INACTIVIDAD_AVISO_MIN = _num_env("INACTIVIDAD_AVISO_MIN", "10")   # a los 10 min sin respuesta: "¿seguís ahí?"
INACTIVIDAD_CIERRE_MIN = _num_env("INACTIVIDAD_CIERRE_MIN", "5")  # 5 min después: se cierra (0 en AVISO = apagado)
TEXTO_SEGUIS_AHI = "¿Seguís ahí? 🙂 Si no respondés, cerramos la conversación."
TEXTO_CIERRE = "Cerramos la conversación por falta de respuesta 👋 Escribinos cuando quieras."
TEXTO_NO_SIGO = "¡Gracias por escribirnos! 👋 Cuando quieras, acá estamos."
TEXTO_CIERRE_PEDIDO = " Tu pedido quedó guardado: escribí *PEDIDO* para retomarlo."


def _bot_espera_respuesta(numero, c, ultimo):
    """¿El último mensaje del bot esperaba una contestación del cliente (menú, pregunta, pedido a medias)?"""
    if espera_vigente(c) or carrito_items(numero):
        return True
    txt = ultimo["texto"] or ""
    return "🔘" in txt or "?" in txt or "👇" in txt or "Lista de" in txt


def revisar_inactividad(ahora_ts=None):
    """Un paso del vigilante: avisa '¿seguís ahí?' y después cierra las conversaciones que el bot dejó esperando.
    Devuelve (avisos, cierres). Solo toca conversaciones atendidas por el bot (nunca las de un vendedor)."""
    if INACTIVIDAD_AVISO_MIN <= 0:
        return 0, 0
    ahora_ts = ahora_ts or time.time()
    t_aviso = INACTIVIDAD_AVISO_MIN * 60
    t_cierre = max(INACTIVIDAD_CIERRE_MIN, 0.5) * 60
    avisos = cierres = 0
    with tx() as con:
        cand = con.execute(
            "SELECT * FROM conversaciones WHERE humano=0 AND cierre_aviso>=0 AND ultimo_cliente>0 "
            "AND ultimo>ultimo_cliente AND ultimo>=?", (ahora_ts - t_aviso - 3600 - t_cierre,)).fetchall()
    for c in cand:
        numero = c["numero"]
        try:
            with tx() as con:
                ult = con.execute("SELECT quien, texto, ts FROM mensajes WHERE numero=? ORDER BY id DESC LIMIT 1",
                                  (numero,)).fetchone()
            if ult is None or ult["quien"] != "bot" or not ventana_abierta(c):
                continue
            if c["cierre_aviso"] == 0:
                if ahora_ts - ult["ts"] < t_aviso or ahora_ts - ult["ts"] > t_aviso + 3600:
                    continue  # todavía es pronto, o es una charla vieja que no vale la pena reabrir
                if not _bot_espera_respuesta(numero, c, ult):
                    continue
                with tx() as con:  # el UPDATE con condición evita avisar dos veces si hubiera dos procesos
                    cur = con.execute("UPDATE conversaciones SET cierre_aviso=? WHERE numero=? AND cierre_aviso=0",
                                      (ahora_ts, numero))
                    tomado = cur.rowcount == 1
                if tomado:
                    decir_botones(numero, TEXTO_SEGUIS_AHI, BTN_SEGUIS, "Respondé SI para seguir.")
                    evento("aviso_inactividad")
                    avisos += 1
            elif ahora_ts - c["cierre_aviso"] >= t_cierre:
                with tx() as con:
                    cur = con.execute("UPDATE conversaciones SET cierre_aviso=-1, espera='' WHERE numero=? AND cierre_aviso>0",
                                      (numero,))
                    tomado = cur.rowcount == 1
                if tomado:
                    decir(numero, TEXTO_CIERRE + (TEXTO_CIERRE_PEDIDO if carrito_items(numero) else ""))
                    evento("cierre_inactividad")
                    cierres += 1
        except Exception:
            log.exception("Error revisando la inactividad de un chat")
    return avisos, cierres


def _devolver_al_bot(numero, ultimo_visto):
    """Pasa el chat de vuelta al bot solo si nadie lo tocó mientras tanto. True si lo devolvió."""
    with tx() as con:
        cur = con.execute("UPDATE conversaciones SET humano=0, pide_vendedor=0, fallos=0, atiende='' "
                          "WHERE numero=? AND humano=1 AND ultimo=?", (numero, ultimo_visto))
        return cur.rowcount == 1


def revisar_atencion(ahora_ts=None):
    """Un paso del vigilante sobre los chats que están con un vendedor:
    1) si el cliente escribió y nadie le contestó, el bot le avisa que los vendedores están ocupados;
    2) si el chat quedó abandonado (el vendedor ya contestó, o el cliente sigue sin respuesta por horas), vuelve al bot.
    Devuelve (avisos, vueltas)."""
    ahora_ts = ahora_ts or time.time()
    avisos = vueltas = 0
    with tx() as con:
        cand = con.execute("SELECT * FROM conversaciones WHERE humano=1 AND ultimo_cliente>0").fetchall()
    for c in cand:
        numero = c["numero"]
        try:
            with tx() as con:
                fila = con.execute("SELECT MAX(ts) AS t FROM mensajes WHERE numero=? AND quien='vendedor'", (numero,)).fetchone()
            ult_vendedor = (fila["t"] or 0) if fila else 0
            sin_respuesta = c["ultimo_cliente"] > ult_vendedor
            if sin_respuesta:  # "ok", "gracias", "ahora voy"... no necesitan respuesta: no cuenta como pendiente
                with tx() as con:
                    f2 = con.execute("SELECT texto, tipo FROM mensajes WHERE numero=? AND quien='cliente' ORDER BY ts DESC LIMIT 1", (numero,)).fetchone()
                if f2 and f2["tipo"] == "text" and es_cierre(f2["texto"]):
                    sin_respuesta = False
            if sin_respuesta:
                espera = ahora_ts - c["ultimo_cliente"]
                if (ESPERA_OCUPADOS_MIN > 0 and espera >= ESPERA_OCUPADOS_MIN * 60 and ventana_abierta(c)
                        and c["ocupados_ts"] < c["ultimo_cliente"]
                        and ahora_ts - c["ocupados_ts"] >= REAVISO_OCUPADOS_MIN * 60):
                    with tx() as con:  # el UPDATE con condición evita avisar dos veces
                        cur = con.execute("UPDATE conversaciones SET ocupados_ts=? WHERE numero=? AND ocupados_ts=?",
                                          (ahora_ts, numero, c["ocupados_ts"]))
                        tomado = cur.rowcount == 1
                    if tomado:
                        decir(numero, TEXTO_OCUPADOS if abierto_ahora() else ajustes()["fuera_horario"])
                        evento("aviso_ocupados")
                        avisos += 1
                if VOLVER_BOT_SIN_RESPUESTA_HORAS > 0 and espera >= VOLVER_BOT_SIN_RESPUESTA_HORAS * 3600:
                    if not ventana_abierta(c):  # ya no se le puede escribir: queda libre para cuando escriba
                        if _devolver_al_bot(numero, c["ultimo"]):
                            evento("vuelta_al_bot", "sin_respuesta")
                            vueltas += 1
                    elif abierto_ahora() and _devolver_al_bot(numero, c["ultimo"]):
                        decir_menu(numero, TEXTO_DEMORA)
                        evento("vuelta_al_bot", "sin_respuesta")
                        vueltas += 1
            elif VOLVER_BOT_HORAS > 0 and ahora_ts - c["ultimo"] >= VOLVER_BOT_HORAS * 3600:
                if _devolver_al_bot(numero, c["ultimo"]):
                    evento("vuelta_al_bot", "olvidado")
                    vueltas += 1
        except Exception:
            log.exception("Error revisando la atención de un chat")
    return avisos, vueltas


def _vigilante():
    while True:
        time.sleep(30)
        try:
            revisar_inactividad()
        except Exception:
            log.exception("Falló el vigilante de inactividad")
        try:
            revisar_atencion()
        except Exception:
            log.exception("Falló el vigilante de atención")


_vigilante_iniciado = False


def iniciar_vigilante():
    global _vigilante_iniciado
    if _vigilante_iniciado or (INACTIVIDAD_AVISO_MIN <= 0 and ESPERA_OCUPADOS_MIN <= 0 and VOLVER_BOT_HORAS <= 0
                               and VOLVER_BOT_SIN_RESPUESTA_HORAS <= 0):
        return
    _vigilante_iniciado = True
    threading.Thread(target=_vigilante, daemon=True, name="vigilante-inactividad").start()


def responder(numero, texto, primer_mensaje):
    t = normalizar(texto)
    c = conv(numero)
    espera = espera_vigente(c)
    if espera and manejar_espera(numero, texto, espera):
        return
    if es_cierre(texto):  # despedida / agradecimiento: el bot no contesta
        marcar(numero, fallos=0)
        evento("cierre")
        return
    intro = False
    if primer_mensaje and not es_solo_saludo(t) and not tiene(t, PALABRAS_MENU):
        # el cliente fue directo al grano sin saludar: nos presentamos igual (somos un bot) y seguimos
        decir(numero, f"¡Hola! 👋 Soy el asistente virtual (un bot 🤖) de {ajustes()['nombre']}. "
                      "Te ayudo y, si hace falta, te paso con un vendedor.")
        intro = True
    items_lista = partir_items(texto)
    if es_lista_pedido(items_lista) and not tiene(t, PALABRAS_VENDEDOR):
        agregar_lista(numero, items_lista)  # una lista de productos va al pedido, no se busca palabra por palabra
        marcar(numero, fallos=0)
        if tiene(t, PALABRAS_PRESUPUESTO):
            pedir_presupuesto(numero)
        return
    prods = productos_en(t)
    aclarar = []
    no_cargado = False
    if not prods:
        parciales = productos_parciales(t)
        if parciales and palabras_sin_conocer(t):
            # nombró una parte ("manguera") pero pide algo más específico ("para lavarropas"): no adivinamos
            no_cargado, parciales = True, []
        if len(parciales) == 1:
            prods = parciales
        elif 2 <= len(parciales) <= 6:
            aclarar = parciales
    for p in prods:
        evento("producto", p["clave"])

    if tiene(t, PALABRAS_VENDEDOR):
        return derivar(numero, "pedido", DERIVACION)
    if tiene(t, PALABRAS_PEDIDO) and not prods:
        return mostrar_carrito(numero)
    if tiene(t, PALABRAS_PRESUPUESTO):
        if carrito_items(numero):
            return pedir_presupuesto(numero)
        if not prods:
            return ofrecer_armar_pedido(numero)
    if tiene(t, PALABRAS_PRECIO):
        return derivar(numero, "precio", DERIVACION_PRECIOS)

    # Si en el mismo mensaje preguntan varias cosas, se contestan todas.
    contesto = False
    if tiene(t, PALABRAS_HORARIOS):
        evento("horarios")
        decir(numero, texto_horarios(con_pregunta=not prods))
        contesto = True
    a = ajustes()
    if tiene(t, PALABRAS_DIRECCION):
        if not a["direccion"]:
            return derivar(numero, "direccion", DERIVACION_SIN_DATO)
        decir(numero, a["direccion"])
        contesto = True
    if tiene(t, PALABRAS_PAGO):
        if not a["medios_pago"]:
            return derivar(numero, "pago", DERIVACION_SIN_DATO)
        decir(numero, a["medios_pago"])
        contesto = True
    if tiene(t, PALABRAS_ENVIO):
        if not a["envios"]:
            return derivar(numero, "envio", DERIVACION_SIN_DATO)
        decir(numero, a["envios"])
        contesto = True
    for p in prods[:3]:
        enviar_producto(numero, p)
        contesto = True
    for p in (productos_en(t, pausados=True) if not prods else [])[:2]:
        evento("producto_pausado", p["clave"])
        decir_botones(numero, f"😕 Por el momento no tenemos *{p['nombre']}* disponible. "
                              "Si querés, un vendedor te recomienda una alternativa o te avisa cuando vuelva a haber.",
                      [("vendedor", "👤 Hablar con vendedor"), ("productos", "🧱 Ver productos")],
                      "Escribí *VENDEDOR* para consultar por una alternativa.")
        contesto = True
    if aclarar:
        lista = "\n".join(f"• {p['nombre']}" for p in aclarar)
        decir(numero, f"Tenemos estas opciones 🧰\n{lista}\n\nEscribime el nombre y te paso la foto.")
        contesto = True
    if contesto:
        marcar(numero, fallos=0)
        return
    if no_cargado:
        marcar(numero, fallos=0)
        return derivar_no_cargado(numero, texto)

    if tiene(t, PALABRAS_PRODUCTOS):
        mostrar_productos(numero)
    elif (tiene(t, PALABRAS_MENU) or tiene(t, PALABRAS_SALUDO)) and (es_solo_saludo(t) or not palabras_sin_conocer(t)):
        evento("saludo")
        if esperando_vendedor(c):
            avisar_espera(numero)
        else:
            decir_menu(numero, "¿Con qué te puedo ayudar? 👇" if intro else saludo_texto())
    elif tiene(t, CONSULTA_PRODUCTO) and palabras_sin_conocer(t):
        # pregunta por un producto que no tenemos cargado ("tenés manguera para lavarropas?"): lo ve un vendedor
        return derivar_no_cargado(numero, texto)
    elif palabras_sin_conocer(t):
        # palabra o producto que no conocemos (una marca, "fortex", "cola amarilla"...): ofrecemos que lo vea un vendedor
        return derivar_no_cargado(numero, texto)
    elif primer_mensaje:
        evento("no_entendido", texto)  # lo anotamos, pero primero lo saludamos
        decir_menu(numero, "¿Con qué te puedo ayudar? 👇" if intro else saludo_texto())
        return
    else:
        evento("no_entendido", texto)
        if esperando_vendedor(c):
            return  # ya lo va a leer un vendedor: no lo llenamos de mensajes
        if sumar_fallo(numero) >= MAX_FALLOS:
            return derivar(numero, "insistencia", DERIVACION_INSISTENCIA)
        decir_menu(numero, "Estas son las opciones disponibles:")  # solo el menú, sin "no entendí"
        return
    marcar(numero, fallos=0)


# ---- junta los mensajes seguidos del mismo cliente y contesta UNA sola vez
_pendientes = {}
_pend_lock = threading.Lock()
MAX_JUNTAR = 10.0  # aunque siga escribiendo, a los 10 s se le contesta
MAX_JUNTAR_ARCHIVOS = 30.0  # con fotos/archivos seguidos damos más margen (tardan en subir)
try:
    ESPERA_INCOMPLETO = float(os.environ.get("ESPERA_INCOMPLETO", "12"))  # si el mensaje quedó cortado ("...presupuesto de")
except ValueError:
    ESPERA_INCOMPLETO = 12.0
MAX_JUNTAR_INCOMPLETO = 40.0


def encolar(numero, texto="", archivos=0):
    """Junta lo que el cliente manda seguido (textos y/o fotos/archivos) para contestar UNA sola vez."""
    with _pend_lock:
        p = _pendientes.get(numero)
        nuevo = p is None
        if nuevo:
            p = _pendientes[numero] = {"textos": [], "archivos": 0, "desde": time.time(), "ultimo": 0.0, "incompleto": False}
        if texto:
            p["textos"].append(texto)
            p["incompleto"] = termina_incompleto(texto)
        p["archivos"] += archivos
        p["ultimo"] = time.time()
    if nuevo:
        threading.Thread(target=_esperar_y_responder, args=(numero,), daemon=True).start()


def texto_archivos(n):
    if n <= 1:
        return DERIVACION_ARCHIVO
    return f"Recibí lo que me mandaste ({n} archivos) 📎. Se lo paso a un vendedor para que lo revise. 🔔"


def responder_archivos(numero, n):
    if DERIVAR_ARCHIVOS:
        derivar(numero, "archivo", texto_archivos(n))
    else:
        decir_menu(numero, "Recibí tu archivo 🙂" if n <= 1 else f"Recibí tus {n} archivos 🙂")


def _esperar_y_responder(numero):
    try:
        while True:
            time.sleep(0.25)
            with _pend_lock:
                p = _pendientes[numero]
                ahora_ts = time.time()
                espera, tope = ESPERA_JUNTAR, MAX_JUNTAR
                if p["incompleto"]:
                    espera, tope = max(espera, ESPERA_INCOMPLETO), max(tope, MAX_JUNTAR_INCOMPLETO)
                if p["archivos"]:
                    espera, tope = max(espera, ESPERA_ARCHIVOS), max(tope, MAX_JUNTAR_ARCHIVOS)
                if ahora_ts - p["ultimo"] >= espera or ahora_ts - p["desde"] >= tope:
                    del _pendientes[numero]
                    textos, archivos = p["textos"], p["archivos"]
                    break
        with lock_de(numero):
            c = conv(numero)
            if bot_callado(c):
                return  # mientras tanto lo tomó un vendedor
            if archivos:
                responder_archivos(numero, archivos)  # una sola respuesta por tanda (si hubo texto, lo lee el vendedor)
            else:
                responder(numero, "\n".join(textos), es_primer_mensaje(numero))
    except Exception:
        log.exception("Error contestando a %s", numero)
        with _pend_lock:
            _pendientes.pop(numero, None)


EXT_POR_MIME = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
    "audio/ogg": ".ogg", "audio/mpeg": ".mp3", "audio/mp4": ".m4a", "audio/aac": ".aac",
    "audio/amr": ".amr", "video/mp4": ".mp4", "video/3gpp": ".3gp", "application/pdf": ".pdf",
}
MIME_POR_EXT = {v: k for k, v in EXT_POR_MIME.items()}
MEDIA_TIPOS = ("image", "document", "audio", "video", "sticker")


def bajar_media(media_id, nombre_original=""):
    """Baja el archivo del cliente y lo guarda en una carpeta privada. Devuelve 'm/archivo' o ''."""
    if not media_id:
        return ""
    try:
        r = requests.get(f"{GRAPH}/{media_id}", headers=cabecera(), timeout=15)
        r.raise_for_status()
        info = r.json()
        url = info.get("url")
        if not url:
            return ""
        mime = (info.get("mime_type") or "").split(";")[0].strip().lower()
        d = requests.get(url, headers=cabecera(), timeout=40)
        d.raise_for_status()
        if len(d.content) > MAX_BAJADA:
            raise ValueError("archivo demasiado grande")
        ext = EXT_POR_MIME.get(mime)
        if not ext:
            candidata = os.path.splitext(nombre_original or "")[1].lower()
            ext = candidata if re.fullmatch(r"\.[a-z0-9]{1,5}", candidata) else ".bin"
        nombre = uuid.uuid4().hex + ext
        guardar_archivo(nombre, d.content, mime)
        return "m/" + nombre
    except Exception as e:
        log.error("No se pudo bajar el archivo %s: %r", media_id, e)
        return ""


def procesar_mensaje(msg, perfil=""):
    numero = str(msg.get("from", ""))
    wamid = msg.get("id", "")
    if not numero_valido(numero):
        return
    if wamid and not marcar_visto(wamid):
        return  # Meta reenvió un mensaje que ya procesamos
    tipo = msg.get("type", "")
    if tipo == "reaction":
        return  # un 👍 del cliente no merece respuesta

    with lock_de(numero):
        texto, entrada, accion = "", "", ""
        archivo, nombre_archivo, es_archivo, tipo_guardado = "", "", False, "text"

        if tipo == "text":
            texto = entrada = (msg.get("text") or {}).get("body", "")
        elif tipo == "interactive":
            inter = msg.get("interactive") or {}
            resp = inter.get("button_reply") or inter.get("list_reply") or {}
            texto = resp.get("title", "")
            bid = resp.get("id", "")
            if bid in BOTONES:
                entrada = BOTONES[bid]
            elif bid.split(":")[0] in ("prod", "add", "pag", "cat", "pq") or bid in ("otro", "carrito", "vaciar", "pedir", "cats", "consulta_si", "consulta_no", "sigo", "nosigo", "pqduda"):
                accion = bid
                entrada = texto
            else:
                entrada = texto
        elif tipo in MEDIA_TIPOS:
            dato = msg.get(tipo) or {}
            texto = dato.get("caption", "")
            nombre_archivo = secure_filename(dato.get("filename", "") or "")[:80]
            archivo = bajar_media(dato.get("id", ""), nombre_archivo)
            if not archivo:
                texto = (texto + "\n" if texto else "") + "⚠️ No se pudo descargar el archivo."
            es_archivo, tipo_guardado = True, tipo
        elif tipo == "location":
            loc = msg.get("location") or {}
            partes = [loc.get("name") or "", loc.get("address") or "",
                      f"({loc.get('latitude')}, {loc.get('longitude')})"]
            texto = " ".join(p for p in partes if p).strip()
            es_archivo, tipo_guardado = True, "location"
        else:
            registrar(numero, "cliente", "text", "[Mensaje no compatible]")
            return

        registrar(numero, "cliente", tipo_guardado, texto, archivo=archivo, nombre_archivo=nombre_archivo)
        if perfil:
            marcar(numero, perfil=perfil[:60])

        if bot_callado(conv(numero)):
            return  # ya lo atiende una persona: el bot se queda callado

        if es_archivo:
            evento("archivo", tipo)
            if ESPERA_JUNTAR > 0:
                encolar(numero, "", archivos=1)  # si manda varios seguidos, se contesta una sola vez
            else:
                responder_archivos(numero, 1)
            return
        if accion:
            manejar_accion(numero, accion)  # toques de botones: se contestan al instante
            return
        if tipo == "text" and ESPERA_JUNTAR > 0:
            encolar(numero, entrada)  # espera un instante por si manda más mensajes
            return
        responder(numero, entrada, es_primer_mensaje(numero))


def procesar_valor(valor):
    perfiles = {
        c.get("wa_id"): (c.get("profile") or {}).get("name", "") for c in valor.get("contacts") or []
    }
    for st in valor.get("statuses") or []:
        try:
            actualizar_estado(st)
        except Exception:
            log.exception("Error actualizando estado")
    for msg in valor.get("messages") or []:
        try:
            procesar_mensaje(msg, perfiles.get(msg.get("from"), ""))
        except Exception:
            log.exception("Error procesando un mensaje")


# =====================================================================
# 8) WEBHOOK DE META
# =====================================================================
def firma_valida():
    """Comprueba que el aviso lo mandó realmente Meta (firma con la clave secreta de la app)."""
    if not APP_SECRET:
        return True
    enviada = request.headers.get("X-Hub-Signature-256", "")
    esperada = "sha256=" + hmac.new(APP_SECRET.encode(), request.get_data(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(enviada, esperada)


@app.route("/", methods=["GET"])
def inicio():
    if ajustes()["web_activa"]:
        return pagina_web(False)
    return "Bot activo", 200


@app.route("/web", methods=["GET"])
def web_vista():
    """La página pública. Si todavía no está publicada, solo la ve quien entró al panel (vista previa)."""
    if ajustes()["web_activa"]:
        return pagina_web(False)
    if session.get("ok"):
        return pagina_web(True)
    abort(404)


@app.route("/webhook", methods=["GET"])
def verificar():
    if (
        request.args.get("hub.mode") == "subscribe"
        and VERIFY_TOKEN
        and hmac.compare_digest(request.args.get("hub.verify_token", ""), VERIFY_TOKEN)
    ):
        return request.args.get("hub.challenge", ""), 200
    return "Token inválido", 403


@app.route("/webhook", methods=["POST"])
def recibir():
    if not firma_valida():
        log.warning("Webhook rechazado: la firma no coincide")
        return "firma inválida", 403
    body = request.get_json(silent=True) or {}
    try:
        for entrada in body.get("entry") or []:
            for cambio in entrada.get("changes") or []:
                valor = cambio.get("value") or {}
                if app.config.get("PROCESAR_SINCRONO"):
                    procesar_valor(valor)
                else:
                    threading.Thread(target=procesar_valor, args=(valor,), daemon=True).start()
    except Exception:
        log.exception("Error leyendo el webhook")
    return "ok", 200  # contestamos rápido: Meta reintenta si tardamos


# =====================================================================
# 9) ACCESO AL PANEL
# =====================================================================
INTENTOS = {}  # ip -> (fallos, desde)


def bloqueado(ip):
    fallos, desde = INTENTOS.get(ip, (0, 0))
    if time.time() - desde >= 300:
        INTENTOS.pop(ip, None)
        return False
    return fallos >= 5


def pagina_login(error=""):
    aviso = f'<p style="color:#b00020">{html.escape(error)}</p>' if error else ""
    return (
        '<!doctype html><html lang="es"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>Panel Ferretería</title></head>"
        '<body style="font-family:system-ui,sans-serif;background:#efeae2;'
        'display:flex;justify-content:center;padding:40px 16px">'
        '<form method="post" action="/login" style="background:#fff;padding:24px;'
        'border-radius:10px;max-width:340px;width:100%;box-shadow:0 1px 4px #0003">'
        '<h2 style="margin-top:0">📋 Panel de la ferretería</h2>'
        '<input type="text" name="usuario" placeholder="Usuario (vacío = administrador)" '
        'autocomplete="username" autocapitalize="none" '
        'style="width:100%;padding:10px;font-size:16px;box-sizing:border-box;margin-bottom:8px">'
        '<input type="password" name="clave" placeholder="Clave" autocomplete="current-password" '
        'autofocus required style="width:100%;padding:10px;font-size:16px;box-sizing:border-box">'
        '<button style="margin-top:12px;width:100%;padding:10px;border:0;'
        'border-radius:8px;background:#075e54;color:#fff;font-size:16px">Entrar</button>'
        f"{aviso}</form></body></html>"
    )


@app.route("/login", methods=["POST"])
def login():
    ip = request.remote_addr or "?"
    if bloqueado(ip):
        return pagina_login("Demasiados intentos. Probá de nuevo en unos minutos."), 429
    usuario = request.form.get("usuario", "").strip().lower() or "admin"
    clave = request.form.get("clave", "")
    datos = None
    if usuario == "admin":
        if not PANEL_PASSWORD:
            return pagina_login("Panel desactivado: falta cargar PANEL_PASSWORD en el servidor."), 503
        if hmac.compare_digest(clave.encode(), PANEL_PASSWORD.encode()):
            datos = ("admin", "Administrador", "admin")
    else:
        fila = None
        try:
            with tx() as con:
                fila = con.execute(
                    "SELECT usuario, nombre, clave_hash, rol, activo FROM usuarios WHERE usuario=?", (usuario,)
                ).fetchone()
        except Exception:
            log.exception("No pude consultar los usuarios")
        if fila and fila["activo"] and check_password_hash(fila["clave_hash"], clave):
            datos = (fila["usuario"], fila["nombre"] or fila["usuario"], fila["rol"])
    if datos:
        INTENTOS.pop(ip, None)
        session.clear()
        session.permanent = True
        session["ok"] = True
        session["usuario"], session["nombre"], session["rol"] = datos
        _activos.pop(datos[0], None)
        return redirect("/panel")
    fallos, desde = INTENTOS.get(ip, (0, time.time()))
    INTENTOS[ip] = (fallos + 1, desde)
    return pagina_login("Usuario o clave incorrectos."), 401


@app.route("/login", methods=["GET"])
def login_get():
    return redirect("/panel")


@app.route("/salir")
def salir():
    session.clear()
    return redirect("/panel")


_activos = {}  # usuario -> (hora, está_activo)


def usuario_activo(usuario):
    """Si desactivás a un vendedor, deja de poder usar el panel en menos de 30 segundos."""
    hit = _activos.get(usuario)
    if hit and time.time() - hit[0] < 30:
        return hit[1]
    activo = True  # si la base falla un instante, no dejamos a todos afuera
    try:
        with tx() as con:
            f = con.execute("SELECT activo FROM usuarios WHERE usuario=?", (usuario,)).fetchone()
        activo = bool(f and f["activo"])
    except Exception:
        log.exception("No pude comprobar el usuario")
    _activos[usuario] = (time.time(), activo)
    return activo


def requiere_login(f):
    @functools.wraps(f)
    def envoltura(*args, **kwargs):
        if not session.get("ok"):
            return jsonify({"error": "no autorizado"}), 401
        usuario = session.get("usuario", "admin")  # las sesiones anteriores a los usuarios eran del administrador
        if usuario != "admin" and not usuario_activo(usuario):
            session.clear()
            return jsonify({"error": "no autorizado"}), 401
        return f(*args, **kwargs)
    return envoltura


def requiere_admin(f):
    @requiere_login
    @functools.wraps(f)
    def envoltura(*args, **kwargs):
        if session.get("rol", "admin") != "admin":
            return jsonify({"ok": False, "error": "Esto lo puede hacer solo el administrador."}), 403
        return f(*args, **kwargs)
    return envoltura


def quien():
    return session.get("nombre") or "Administrador"


@app.after_request
def cabeceras_seguras(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    if request.path.startswith("/api/") or request.path == "/panel":
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.errorhandler(413)
def demasiado_grande(_e):
    return jsonify({"ok": False, "error": "El archivo es demasiado grande (máximo 20 MB)."}), 413


# =====================================================================
# 10) API DEL PANEL (todas exigen haber iniciado sesión)
# =====================================================================
def titulo(c):
    return c["nombre"] or c["perfil"] or "+" + c["numero"]


def ventana_abierta(c):
    return time.time() - c["ultimo_cliente"] < VENTANA_SEGUNDOS


MSG_VENTANA = (
    "Pasaron más de 24 hs desde el último mensaje del cliente. WhatsApp no deja escribirle "
    "primero con texto libre (haría falta una plantilla aprobada). Esperá a que él escriba."
)


@app.route("/api/config")
@requiere_login
def api_config():
    a = ajustes()
    return jsonify({
        "rapidas": a["rapidas"], "negocio": a["nombre"], "resena": texto_resena(), "db": "supabase" if USA_PG else "temporal",
        "usuario": session.get("usuario", "admin"), "nombre": quien(), "rol": session.get("rol", "admin"),
    })


@app.route("/api/conversaciones")
@requiere_login
def api_conversaciones():
    with tx() as con:
        filas = con.execute(
            "SELECT * FROM conversaciones ORDER BY pide_vendedor DESC, ultimo DESC LIMIT 300"
        ).fetchall()
    ahora_ts = time.time()
    return jsonify([{
        "numero": c["numero"],
        "titulo": titulo(c),
        "texto": c["ult_texto"],
        "hora": fmt(c["ultimo"]),
        "no_leidos": c["no_leidos"],
        "humano": bool(c["humano"]),
        "pide_vendedor": bool(c["pide_vendedor"]),
        "atiende": c["atiende"],
        "espera_min": int((ahora_ts - c["pide_desde"]) // 60) if c["pide_vendedor"] else 0,
    } for c in filas])


@app.route("/api/conversaciones/<numero>")
@requiere_login
def api_conversacion(numero):
    if not numero_valido(numero):
        return jsonify({"error": "número inválido"}), 400
    with tx() as con:
        c = con.execute("SELECT * FROM conversaciones WHERE numero=?", (numero,)).fetchone()
        if c is None:
            return jsonify({"error": "no existe"}), 404
        n_pedidos = con.execute("SELECT COUNT(*) AS n FROM pedidos WHERE numero=?", (numero,)).fetchone()["n"]
        con.execute("UPDATE conversaciones SET no_leidos=0 WHERE numero=?", (numero,))
        filas = con.execute(
            "SELECT * FROM (SELECT * FROM mensajes WHERE numero=? ORDER BY id DESC LIMIT 300) AS ult ORDER BY id",
            (numero,),
        ).fetchall()
    return jsonify({
        "numero": numero,
        "titulo": titulo(c),
        "nombre": c["nombre"],
        "humano": bool(c["humano"]),
        "pide_vendedor": bool(c["pide_vendedor"]),
        "atiende": c["atiende"],
        "ventana": ventana_abierta(c),
        "pedidos": n_pedidos,
        "mensajes": [{
            "id": m["id"], "quien": m["quien"], "tipo": m["tipo"], "texto": m["texto"],
            "archivo": url_media(m["archivo"]) if m["archivo"] else "",
            "nombre_archivo": m["nombre_archivo"], "hora": fmt(m["ts"]),
            "estado": m["estado"], "error": m["error"], "autor": m["autor"],
        } for m in filas],
    })


@app.route("/api/guardar_nombre", methods=["POST"])
@requiere_login
def api_guardar_nombre():
    data = request.get_json(silent=True) or {}
    numero = str(data.get("numero", ""))
    nombre = str(data.get("nombre", "")).strip()[:60]
    if not numero_valido(numero) or conv(numero) is None:
        return jsonify({"ok": False, "error": "Número inválido"}), 400
    marcar(numero, nombre=nombre)
    return jsonify({"ok": True})


def _despues_de_enviar(numero):
    marcar(numero, humano=1, pide_vendedor=0, fallos=0, atiende=quien())  # ya lo atiende una persona


@app.route("/api/enviar", methods=["POST"])
@requiere_login
def api_enviar():
    data = request.get_json(silent=True) or {}
    numero = str(data.get("numero", ""))
    texto = str(data.get("texto", "")).strip()
    if not numero_valido(numero) or not texto:
        return jsonify({"ok": False, "error": "Faltan datos"}), 400
    if len(texto) > 4000:
        return jsonify({"ok": False, "error": "Mensaje demasiado largo"}), 400
    c = conv(numero)
    if c is None:
        return jsonify({"ok": False, "error": "La conversación no existe"}), 404
    if not ventana_abierta(c):
        return jsonify({"ok": False, "error": MSG_VENTANA}), 409
    ok, wamid, error = enviar_texto(numero, texto)
    if not ok:
        return jsonify({"ok": False, "error": error}), 502
    registrar(numero, "vendedor", "text", texto, wamid=wamid, estado="sent", autor=quien())
    _despues_de_enviar(numero)
    return jsonify({"ok": True})


OFFICE_MODERNO = (  # carpeta interna del .zip -> (extensión, tipo MIME)
    ("xl/", ".xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    ("word/", ".docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    ("ppt/", ".pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
)
OFFICE_VIEJO = {  # Excel/Word/PowerPoint de antes de 2007 (se reconocen por el contenido y la extensión)
    ".xls": "application/vnd.ms-excel", ".doc": "application/msword", ".ppt": "application/vnd.ms-powerpoint",
}


def _tipo_office(datos):
    """Un .xlsx/.docx/.pptx de verdad es un zip con [Content_Types].xml y su carpeta. Sin macros."""
    try:
        with zipfile.ZipFile(io.BytesIO(datos)) as z:
            nombres = z.namelist()
    except (zipfile.BadZipFile, ValueError):
        return None
    if "[Content_Types].xml" not in nombres or any(n.lower().endswith("vbaproject.bin") for n in nombres):
        return None
    for carpeta, ext, mime in OFFICE_MODERNO:
        if any(n.startswith(carpeta) for n in nombres):
            return ext, mime
    return None


def detectar_tipo(datos, nombre=""):
    """Mira el contenido real del archivo (no solo el nombre)."""
    if datos.startswith(b"\xff\xd8\xff"):
        return "image", ".jpg", "image/jpeg"
    if datos.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image", ".png", "image/png"
    if datos.startswith(b"%PDF"):
        return "document", ".pdf", "application/pdf"
    if datos.startswith(b"PK\x03\x04"):
        t = _tipo_office(datos)
        if t:
            return "document", t[0], t[1]
    if datos.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        ext = os.path.splitext(nombre or "")[1].lower()
        if ext in OFFICE_VIEJO:
            return "document", ext, OFFICE_VIEJO[ext]
    return None, None, None


@app.route("/api/enviar_archivo", methods=["POST"])
@requiere_login
def api_enviar_archivo():
    numero = str(request.form.get("numero", ""))
    caption = str(request.form.get("texto", "")).strip()[:1000]
    archivo = request.files.get("archivo")
    if not numero_valido(numero) or archivo is None:
        return jsonify({"ok": False, "error": "Faltan datos"}), 400
    c = conv(numero)
    if c is None:
        return jsonify({"ok": False, "error": "La conversación no existe"}), 404
    if not ventana_abierta(c):
        return jsonify({"ok": False, "error": MSG_VENTANA}), 409

    datos = archivo.read()
    tipo, ext, mime = detectar_tipo(datos, archivo.filename or "")
    if not tipo:
        return jsonify({"ok": False, "error": "Solo se pueden enviar fotos JPG o PNG, PDF, Excel (.xlsx), Word (.docx) o PowerPoint (.pptx). "
                                               "Los archivos con macros no."}), 400
    if len(datos) > (MAX_FOTO if tipo == "image" else MAX_PDF):
        return jsonify({"ok": False, "error": "El archivo es demasiado pesado (fotos hasta 5 MB, documentos hasta 16 MB)."}), 400

    nombre = uuid.uuid4().hex + ext
    guardar_archivo(nombre, datos, mime)
    nombre_mostrado = secure_filename(archivo.filename or "")[:80] or ("documento" + ext if tipo == "document" else "foto" + ext)

    media_id, error = subir_media(nombre, datos, mime)
    if not media_id:
        return jsonify({"ok": False, "error": error or "No se pudo subir el archivo a WhatsApp"}), 502
    cuerpo = {"id": media_id}
    if tipo == "image":
        if caption:
            cuerpo["caption"] = caption
    else:
        cuerpo["filename"] = nombre_mostrado
        if caption:
            cuerpo["caption"] = caption
    ok, wamid, error = meta_post({
        "messaging_product": "whatsapp", "to": a_destino(numero), "type": tipo, tipo: cuerpo,
    })
    if not ok:
        return jsonify({"ok": False, "error": error}), 502
    registrar(numero, "vendedor", tipo, caption, archivo="m/" + nombre,
              nombre_archivo=nombre_mostrado if tipo == "document" else "", wamid=wamid, estado="sent",
              autor=quien())
    _despues_de_enviar(numero)
    return jsonify({"ok": True})


@app.route("/api/enviar_producto", methods=["POST"])
@requiere_login
def api_enviar_producto():
    """El vendedor, charlando, manda un producto del catálogo: foto con nombre y descripción (+ las otras fotos)."""
    datos = request.get_json(silent=True) or {}
    numero, clave = str(datos.get("numero", "")), str(datos.get("clave", ""))
    if not numero_valido(numero):
        return jsonify({"ok": False, "error": "Faltan datos"}), 400
    c = conv(numero)
    if c is None:
        return jsonify({"ok": False, "error": "La conversación no existe"}), 404
    if not ventana_abierta(c):
        return jsonify({"ok": False, "error": MSG_VENTANA}), 409
    p = next((x for x in catalogo_todo(True) if x["clave"] == clave), None)
    if p is None:
        return jsonify({"ok": False, "error": "No encontré ese producto."}), 404
    extra = str(datos.get("extra", "")).strip()[:300]  # texto o precio que el vendedor pone en la misma foto
    desc = p.get("texto") or ""
    cabeza = f"*{p['nombre']}*"
    if extra:
        desc = desc[:max(0, 1024 - len(cabeza) - len(extra) - 6)]  # el pie de foto de WhatsApp llega hasta 1024
    caption = cabeza + (f"\n{desc}" if desc else "") + (f"\n\n{extra}" if extra else "")
    botones = botones_producto_vendedor(p)
    pie_botones = "\n🔘 " + " · ".join(t for _, t in botones)
    if p.get("foto"):
        ok, wamid, error = enviar_foto(numero, p["origen"], p["foto"], caption, botones)
        mostrado = caption + pie_botones
        if not ok:  # si Meta no acepta la tarjeta con botones, va la foto sola
            ok, wamid, error = enviar_foto(numero, p["origen"], p["foto"], caption)
            mostrado = caption
        if not ok:
            return jsonify({"ok": False, "error": error or "No se pudo enviar la foto"}), 502
        registrar(numero, "vendedor", "image", mostrado, archivo=f"{p['origen']}/{p['foto']}",
                  wamid=wamid, estado="sent", autor=quien())
        for f in (p.get("extras") or [])[:MAX_FOTOS_PRODUCTO - 1]:
            ok2, wamid2, error2 = enviar_foto(numero, "m", f, "")
            if ok2:
                registrar(numero, "vendedor", "image", "", archivo=f"m/{f}", wamid=wamid2, estado="sent", autor=quien())
            else:
                log.warning("No pude mandar la foto extra %s (%s)", f, error2)
    else:
        ok, wamid, error = enviar_botones(numero, caption, botones)
        mostrado = caption + pie_botones
        if not ok:
            ok, wamid, error = enviar_texto(numero, caption)
            mostrado = caption
        if not ok:
            return jsonify({"ok": False, "error": error}), 502
        registrar(numero, "vendedor", "text", mostrado, wamid=wamid, estado="sent", autor=quien())
    evento("producto_enviado_vendedor", clave)
    _despues_de_enviar(numero)
    return jsonify({"ok": True})


def _limpiar_archivos_sueltos(nombres):
    """Borra de la base los archivos subidos desde el panel que ya no usa ningún mensaje ni producto."""
    for nombre in set(nombres):
        with tx() as con:
            ref = "m/" + nombre
            en_msg = con.execute("SELECT 1 FROM mensajes WHERE archivo=? LIMIT 1", (ref,)).fetchone()
            en_prod = con.execute(
                "SELECT 1 FROM productos WHERE foto=? OR fotos=? OR fotos LIKE ? OR fotos LIKE ? OR fotos LIKE ? LIMIT 1",
                (nombre, nombre, nombre + ",%", "%," + nombre, "%," + nombre + ",%")).fetchone()
        if not en_msg and not en_prod:
            borrar_archivo(nombre)


def _archivos_de(filas):
    return [f["archivo"][2:] for f in filas if (f["archivo"] or "").startswith("m/") and secure_filename(f["archivo"][2:]) == f["archivo"][2:]]


@app.route("/api/mensajes/borrar", methods=["POST"])
@requiere_admin
def api_mensaje_borrar():
    """Saca un mensaje del panel. OJO: en el WhatsApp del cliente NO se puede borrar (Meta no lo permite)."""
    d = request.get_json(silent=True) or {}
    numero, mid = str(d.get("numero", "")), d.get("id")
    if not numero_valido(numero) or not isinstance(mid, int):
        return jsonify({"ok": False, "error": "Faltan datos"}), 400
    with lock_de(numero):
        with tx() as con:
            m = con.execute("SELECT id, archivo FROM mensajes WHERE id=? AND numero=?", (mid, numero)).fetchone()
            if m is None:
                return jsonify({"ok": False, "error": "No encontré ese mensaje."}), 404
            con.execute("DELETE FROM mensajes WHERE id=? AND numero=?", (mid, numero))
            ult = con.execute("SELECT quien, tipo, texto, ts FROM mensajes WHERE numero=? ORDER BY id DESC LIMIT 1",
                              (numero,)).fetchone()
            if ult:
                con.execute("UPDATE conversaciones SET ult_texto=? WHERE numero=?",
                            (vista_previa(ult["quien"], ult["tipo"], ult["texto"]), numero))
            else:
                con.execute("UPDATE conversaciones SET ult_texto='' WHERE numero=?", (numero,))
        _limpiar_archivos_sueltos(_archivos_de([m]))
    return jsonify({"ok": True})


@app.route("/api/conversaciones/borrar", methods=["POST"])
@requiere_admin
def api_conversacion_borrar():
    """Borra el chat entero del panel (mensajes, pedido en curso y pedidos). El cliente no se entera.
    Si vuelve a escribir, empieza una conversación nueva."""
    numero = str((request.get_json(silent=True) or {}).get("numero", ""))
    if not numero_valido(numero):
        return jsonify({"ok": False, "error": "Número inválido"}), 400
    with lock_de(numero):
        with tx() as con:
            if con.execute("SELECT 1 FROM conversaciones WHERE numero=?", (numero,)).fetchone() is None:
                return jsonify({"ok": False, "error": "La conversación no existe."}), 404
            archivos = _archivos_de(con.execute("SELECT archivo FROM mensajes WHERE numero=?", (numero,)).fetchall())
            for tabla in ("mensajes", "carrito", "pedidos", "conversaciones"):
                con.execute(f"DELETE FROM {tabla} WHERE numero=?", (numero,))  # nombres fijos de este archivo
        _limpiar_archivos_sueltos(archivos)
    with _pend_lock:
        _pendientes.pop(numero, None)
    _aviso_espera.pop(numero, None)
    evento("chat_borrado")
    return jsonify({"ok": True})


@app.route("/api/aceptar", methods=["POST"])
@requiere_login
def api_aceptar():
    """El vendedor toma la conversación: desde acá el bot se calla del todo."""
    numero = str((request.get_json(silent=True) or {}).get("numero", ""))
    if not numero_valido(numero) or conv(numero) is None:
        return jsonify({"ok": False, "error": "Número inválido"}), 400
    evento("vendedor_acepto")
    _despues_de_enviar(numero)
    return jsonify({"ok": True})


@app.route("/api/devolver_bot", methods=["POST"])
@requiere_login
def api_devolver_bot():
    data = request.get_json(silent=True) or {}
    numero = str(data.get("numero", ""))
    if not numero_valido(numero) or conv(numero) is None:
        return jsonify({"ok": False, "error": "Número inválido"}), 400
    marcar(numero, humano=0, pide_vendedor=0, fallos=0, atiende="")
    return jsonify({"ok": True})


@app.route("/api/reporte")
@requiere_login
def api_reporte():
    try:
        dias = max(1, min(90, int(request.args.get("dias", 7))))
    except ValueError:
        dias = 7
    desde = time.time() - dias * 86400
    with tx() as con:
        nuevas = con.execute("SELECT COUNT(*) AS n FROM conversaciones WHERE creada>=?", (desde,)).fetchone()["n"]
        recibidos = con.execute(
            "SELECT COUNT(*) AS n FROM mensajes WHERE quien='cliente' AND ts>=?", (desde,)).fetchone()["n"]
        motivos = con.execute(
            "SELECT detalle, COUNT(*) AS n FROM eventos WHERE tipo='vendedor' AND ts>=? "
            "GROUP BY detalle ORDER BY n DESC", (desde,)).fetchall()
        prods = con.execute(
            "SELECT detalle, COUNT(*) AS n FROM eventos WHERE tipo='producto' AND ts>=? "
            "GROUP BY detalle ORDER BY n DESC LIMIT 10", (desde,)).fetchall()
        sin_entender = con.execute(
            "SELECT MIN(detalle) AS d, COUNT(*) AS n FROM eventos WHERE tipo='no_entendido' AND ts>=? "
            "GROUP BY lower(detalle) ORDER BY n DESC, MAX(ts) DESC LIMIT 15", (desde,)).fetchall()
        tiempos = [r["ts"] for r in con.execute(
            "SELECT ts FROM mensajes WHERE quien='cliente' AND ts>=? ORDER BY ts", (desde,)).fetchall()]
    por_dia = {}
    for ts in tiempos:
        d = datetime.fromtimestamp(ts, TZ_AR).strftime("%d/%m")
        por_dia[d] = por_dia.get(d, 0) + 1
    nombres_prod = {p["clave"]: p["nombre"] for p in catalogo_todo()}
    nombres_motivo = {
        "pedido": "Pidieron un vendedor", "precio": "Preguntaron precios", "archivo": "Mandaron foto/audio/archivo",
        "insistencia": "El bot no los entendió (2 veces)", "direccion": "Dirección (sin dato cargado)",
        "pago": "Medios de pago (sin dato cargado)", "presupuesto": "Pidieron presupuesto (pedido armado)", "envio": "Envíos (sin dato cargado)",
    }
    return jsonify({
        "dias": dias,
        "conversaciones_nuevas": nuevas,
        "mensajes_clientes": recibidos,
        "derivaciones": sum(m["n"] for m in motivos),
        "motivos": [{"texto": nombres_motivo.get(m["detalle"], m["detalle"]), "n": m["n"]} for m in motivos],
        "productos": [{"texto": nombres_prod.get(p["detalle"], p["detalle"]), "n": p["n"]} for p in prods],
        "sin_entender": [{"texto": x["d"], "n": x["n"]} for x in sin_entender],
        "por_dia": [{"texto": d, "n": n} for d, n in por_dia.items()],
    })


@app.route("/api/catalogo")
@requiere_login
def api_catalogo():
    salida = []
    for p in catalogo_todo(True):
        fotos = []
        if p["foto"]:
            fotos.append({"nombre": p["foto"], "url": url_media(f"{p['origen']}/{p['foto']}"),
                          "propia": p["origen"] == "m"})
        fotos += [{"nombre": f, "url": url_media(f"m/{f}"), "propia": True} for f in (p.get("extras") or [])]
        salida.append({
            "clave": p["clave"], "nombre": p["nombre"], "texto": p["texto"],
            "palabras": ", ".join(p["terms"][1:]), "editable": p["editable"], "fuente": p["fuente"],
            "foto": fotos[0]["url"] if fotos else "", "fotos": fotos,
            "categoria": p.get("categoria", ""), "activo": p.get("activo", True),
        })
    return jsonify(salida)


@app.route("/api/catalogo", methods=["POST"])
@requiere_login
def api_catalogo_guardar():
    nombre = " ".join(str(request.form.get("nombre", "")).split())[:60]
    palabras = str(request.form.get("palabras", "")).strip()[:200]
    texto = str(request.form.get("texto", "")).strip()[:900]
    categoria = " ".join(str(request.form.get("categoria", "")).split())[:24]
    clave = normalizar(nombre)
    if not clave:
        return jsonify({"ok": False, "error": "Poné el nombre del producto."}), 400
    try:
        quitar = {str(x) for x in json.loads(request.form.get("quitar") or "[]")}
    except ValueError:
        quitar = set()
    nuevas = []
    subidas = request.files.getlist("fotos") + request.files.getlist("foto")
    for archivo in subidas:
        datos = archivo.read()
        if not datos:
            continue
        tipo, ext, mime = detectar_tipo(datos)
        if tipo != "image":
            return jsonify({"ok": False, "error": "Las fotos tienen que ser JPG o PNG."}), 400
        if len(datos) > MAX_FOTO:
            return jsonify({"ok": False, "error": "Una foto pesa demasiado (máximo 5 MB)."}), 400
        nuevas.append((uuid.uuid4().hex + ext, datos, mime))
    with tx() as con:
        previo = con.execute("SELECT foto, fotos FROM productos WHERE clave=?", (clave,)).fetchone()
        viejas = ([previo["foto"]] if previo and previo["foto"] else []) + \
                 ([x for x in (previo["fotos"] or "").split(",") if x] if previo else [])
        quedan = [f for f in viejas if f not in quitar]
        if len(quedan) + len(nuevas) > MAX_FOTOS_PRODUCTO:
            return jsonify({"ok": False, "error": f"Máximo {MAX_FOTOS_PRODUCTO} fotos por producto."}), 400
        for nom, datos, mime in nuevas:
            guardar_archivo(nom, datos, mime)
        todas = quedan + [n[0] for n in nuevas]
        principal, extras = (todas[0] if todas else ""), ",".join(todas[1:])
        ahora_ts = time.time()
        con.execute(
            "INSERT INTO productos (clave, nombre, palabras, texto, foto, fotos, oculto, categoria, ts) VALUES (?,?,?,?,?,?,0,?,?) "
            "ON CONFLICT (clave) DO UPDATE SET nombre=?, palabras=?, texto=?, foto=?, fotos=?, oculto=0, categoria=?, ts=?",
            (clave, nombre, palabras, texto, principal, extras, categoria, ahora_ts,
             nombre, palabras, texto, principal, extras, categoria, ahora_ts),
        )
    for f in viejas:
        if f in quitar:
            borrar_archivo(f)
    catalogo_actual(True)  # el bot lo reconoce desde este mismo instante
    return jsonify({"ok": True})


@app.route("/api/catalogo/borrar", methods=["POST"])
@requiere_login
def api_catalogo_borrar():
    """Quita un producto. Si venía de GitHub (carpeta/código) se oculta; si era del panel se borra con sus fotos."""
    clave = str((request.get_json(silent=True) or {}).get("clave", ""))
    base = _catalogo_base().get(clave)
    with tx() as con:
        fila = con.execute("SELECT nombre, foto, fotos FROM productos WHERE clave=?", (clave,)).fetchone()
        if fila is None and base is None:
            return jsonify({"ok": False, "error": "No encontré ese producto."}), 404
        if base is not None:
            con.execute(
                "INSERT INTO productos (clave, nombre, palabras, texto, foto, fotos, oculto, ts) VALUES (?,?,?,?,?,?,1,?) "
                "ON CONFLICT (clave) DO UPDATE SET foto='', fotos='', oculto=1, ts=?",
                (clave, base["nombre"], "", "", "", "", time.time(), time.time()),
            )
        else:
            con.execute("DELETE FROM productos WHERE clave=?", (clave,))
    if fila:
        for f in ([fila["foto"]] if fila["foto"] else []) + [x for x in (fila["fotos"] or "").split(",") if x]:
            borrar_archivo(f)
    catalogo_actual(True)
    return jsonify({"ok": True})


@app.route("/api/catalogo/activo", methods=["POST"])
@requiere_login
def api_catalogo_activo():
    """Pausa (activo=false) o reactiva un producto sin borrarlo: el bot deja de ofrecerlo y avisa que no hay."""
    datos = request.get_json(silent=True) or {}
    clave, activo = str(datos.get("clave", "")), 1 if datos.get("activo") else 0
    base = _catalogo_base().get(clave)
    with tx() as con:
        fila = con.execute("SELECT clave FROM productos WHERE clave=?", (clave,)).fetchone()
        if fila is None and base is None:
            return jsonify({"ok": False, "error": "No encontré ese producto."}), 404
        if fila is None:
            con.execute("INSERT INTO productos (clave, nombre, palabras, texto, foto, fotos, oculto, activo, ts) "
                        "VALUES (?,?,?,?,?,?,0,?,?)", (clave, base["nombre"], "", "", "", "", activo, time.time()))
        else:
            con.execute("UPDATE productos SET activo=?, oculto=0, ts=? WHERE clave=?", (activo, time.time(), clave))
    catalogo_actual(True)
    return jsonify({"ok": True, "activo": bool(activo)})


def _celda_texto(ws, ref, valor):
    """Escribe texto del cliente SIEMPRE como texto (si empieza con '=' no se convierte en fórmula)."""
    c = ws[ref]
    c.value = str(valor)
    c.data_type = "s"
    return c


def _numero_de(cantidad):
    m = re.search(r"\d+(?:[.,]\d+)?", cantidad or "")
    if m:
        return float(m.group(0).replace(",", "."))
    for w in normalizar(cantidad or "").split():
        if w in NUM_PALABRAS:
            return float(NUM_PALABRAS[w])
    return None


@app.route("/api/pedidos/<numero>/excel")
@requiere_login
def api_pedido_excel(numero):
    """Excel del último pedido (o ?id=N) para que el vendedor complete los precios y arme el presupuesto."""
    if not numero_valido(numero):
        return jsonify({"error": "número inválido"}), 400
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
    except ImportError:
        return jsonify({"error": "Falta instalar openpyxl (agregalo a requirements.txt)."}), 500
    pid = request.args.get("id", type=int)
    with tx() as con:
        c = con.execute("SELECT * FROM conversaciones WHERE numero=?", (numero,)).fetchone()
        if pid:
            fila = con.execute("SELECT * FROM pedidos WHERE numero=? AND id=?", (numero, pid)).fetchone()
        else:
            fila = con.execute("SELECT * FROM pedidos WHERE numero=? ORDER BY id DESC LIMIT 1", (numero,)).fetchone()
    if c is None or fila is None:
        return jsonify({"error": "Este cliente todavía no armó ningún pedido."}), 404
    try:
        items = json.loads(fila["items"])
    except ValueError:
        items = []
    ordenados = []
    for it in items:  # pedidos viejos: una lista entera guardada como un solo producto -> la separamos
        if "\n" in str(it.get("nombre", "")):
            ordenados += [{"nombre": n, "cantidad": cant} for n, cant in partir_items(it["nombre"])] or [it]
        else:
            ordenados.append(it)
    items = ordenados
    wb = Workbook()
    ws = wb.active
    ws.title = "Presupuesto"
    _celda_texto(ws, "A1", ajustes()["nombre"]).font = Font(bold=True, size=14)
    _celda_texto(ws, "A2", "Cliente: " + titulo(c) + "  |  +" + numero)
    _celda_texto(ws, "A3", "Pedido del " + fmt(fila["ts"]))
    cab = ["N°", "Producto", "Cantidad pedida", "Cant.", "Precio unitario", "Subtotal"]
    for col, t in enumerate(cab, 1):
        x = ws.cell(row=5, column=col, value=t)
        x.font = Font(bold=True, color="FFFFFF")
        x.fill = PatternFill("solid", fgColor="075E54")
        x.alignment = Alignment(horizontal="center")
    r = 6
    for n, it in enumerate(items, 1):
        ws.cell(row=r, column=1, value=n)
        _celda_texto(ws, f"B{r}", it.get("nombre", ""))
        _celda_texto(ws, f"C{r}", it.get("cantidad", ""))
        cant = _numero_de(it.get("cantidad", ""))
        if cant is not None:
            ws.cell(row=r, column=4, value=cant)
        ws.cell(row=r, column=6, value=f'=IF(AND(ISNUMBER(D{r}),ISNUMBER(E{r})),D{r}*E{r},"")')
        ws.cell(row=r, column=5).number_format = '"$" #,##0.00'
        ws.cell(row=r, column=6).number_format = '"$" #,##0.00'
        r += 1
    ws.cell(row=r + 1, column=5, value="TOTAL").font = Font(bold=True)
    tot = ws.cell(row=r + 1, column=6, value=f"=SUM(F6:F{max(r - 1, 6)})")
    tot.font = Font(bold=True)
    tot.number_format = '"$" #,##0.00'
    _celda_texto(ws, f"A{r + 3}", "Completá la columna «Precio unitario» y el subtotal se calcula solo. "
                                  "Si la cantidad no es un número (ej: «una bolsa»), escribila en la columna «Cant.».")
    for col, ancho in zip("ABCDEF", (6, 38, 22, 9, 16, 16)):
        ws.column_dimensions[col].width = ancho
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    limpio = re.sub(r"[^A-Za-z0-9_-]+", "_", normalizar(titulo(c)))[:30] or numero
    return send_file(buf, as_attachment=True, download_name=f"pedido_{limpio}_{datetime.fromtimestamp(fila['ts'], ahora().tzinfo).strftime('%d-%m-%Y')}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ---- AJUSTES, USUARIOS, COPIA DE SEGURIDAD (solo administrador) y /salud
@app.route("/api/ajustes")
@requiere_admin
def api_ajustes():
    return jsonify(ajustes(True))


@app.route("/api/ajustes", methods=["POST"])
@requiere_admin
def api_ajustes_guardar():
    datos, error = validar_ajustes(request.get_json(silent=True))
    if error:
        return jsonify({"ok": False, "error": error}), 400
    guardar_ajustes(datos)
    log.info("Ajustes cambiados por %s", quien())
    return jsonify({"ok": True})


@app.route("/api/usuarios")
@requiere_admin
def api_usuarios():
    with tx() as con:
        filas = con.execute("SELECT usuario, nombre, rol, activo FROM usuarios ORDER BY usuario").fetchall()
    return jsonify([{"usuario": f["usuario"], "nombre": f["nombre"], "rol": f["rol"], "activo": bool(f["activo"])}
                    for f in filas])


@app.route("/api/usuarios", methods=["POST"])
@requiere_admin
def api_usuarios_crear():
    d = request.get_json(silent=True) or {}
    usuario = str(d.get("usuario", "")).strip().lower()
    nombre = str(d.get("nombre", "")).strip()[:40]
    clave = str(d.get("clave", ""))
    rol = str(d.get("rol", "vendedor"))
    if not re.fullmatch(r"[a-z0-9._-]{3,30}", usuario) or usuario == "admin":
        return jsonify({"ok": False, "error": "El usuario: 3 a 30 letras minúsculas, números, punto o guión (no puede ser «admin»)."}), 400
    if not nombre:
        return jsonify({"ok": False, "error": "Poné el nombre de la persona (es el que ve el cliente en el panel)."}), 400
    if not 6 <= len(clave) <= 100:
        return jsonify({"ok": False, "error": "La clave tiene que tener al menos 6 caracteres."}), 400
    if rol not in ("vendedor", "admin"):
        return jsonify({"ok": False, "error": "Rol inválido."}), 400
    with tx() as con:
        cur = con.execute(
            "INSERT INTO usuarios (usuario, nombre, clave_hash, rol, activo, creado) VALUES (?,?,?,?,1,?) "
            "ON CONFLICT (usuario) DO NOTHING",
            (usuario, nombre, generate_password_hash(clave), rol, time.time()),
        )
        creado = cur.rowcount == 1
    if not creado:
        return jsonify({"ok": False, "error": "Ese usuario ya existe."}), 409
    return jsonify({"ok": True})


@app.route("/api/usuarios/<usuario>/clave", methods=["POST"])
@requiere_admin
def api_usuarios_clave(usuario):
    clave = str((request.get_json(silent=True) or {}).get("clave", ""))
    if not 6 <= len(clave) <= 100:
        return jsonify({"ok": False, "error": "La clave tiene que tener al menos 6 caracteres."}), 400
    with tx() as con:
        cur = con.execute("UPDATE usuarios SET clave_hash=? WHERE usuario=?", (generate_password_hash(clave), usuario))
        n = cur.rowcount
    if n != 1:
        return jsonify({"ok": False, "error": "Ese usuario no existe."}), 404
    return jsonify({"ok": True})


@app.route("/api/usuarios/<usuario>/activo", methods=["POST"])
@requiere_admin
def api_usuarios_activo(usuario):
    activo = 1 if (request.get_json(silent=True) or {}).get("activo") else 0
    with tx() as con:
        cur = con.execute("UPDATE usuarios SET activo=? WHERE usuario=?", (activo, usuario))
        n = cur.rowcount
    _activos.pop(usuario, None)
    if n != 1:
        return jsonify({"ok": False, "error": "Ese usuario no existe."}), 404
    return jsonify({"ok": True})


@app.route("/api/backup")
@requiere_admin
def api_backup():
    """Descarga todo (chats, productos, ajustes, reportes) en un archivo. No incluye fotos ni claves."""
    datos = {}
    with tx() as con:
        for tabla in ("conversaciones", "mensajes", "eventos", "productos", "ajustes", "pedidos"):
            datos[tabla] = [dict(r) for r in con.execute(f"SELECT * FROM {tabla}").fetchall()]
        datos["usuarios"] = [dict(r) for r in con.execute(
            "SELECT usuario, nombre, rol, activo, creado FROM usuarios").fetchall()]
    nombre = "copia_ferreteria_" + ahora().strftime("%Y-%m-%d") + ".json"
    resp = app.response_class(json.dumps(datos, ensure_ascii=False, indent=1), mimetype="application/json")
    resp.headers["Content-Disposition"] = f'attachment; filename="{nombre}"'
    return resp


@app.route("/salud")
def salud():
    """Para un monitor externo (ej: UptimeRobot): mantiene despierto a Render y activa la base."""
    try:
        with tx() as con:
            con.execute("SELECT 1").fetchone()
        return jsonify({"ok": True, "db": "supabase" if USA_PG else "temporal"}), 200
    except Exception:
        log.exception("Chequeo de salud: falló la base")
        return jsonify({"ok": False}), 503


def servir_media(origen, nombre, publico=False):
    """Archivos de clientes y fotos del catálogo. publico=True solo para las fotos de la página web."""
    if origen == "m":
        if secure_filename(nombre) != nombre:
            abort(404)
        datos = leer_archivo(nombre)
    elif origen == "c":
        try:
            permitido = nombre in os.listdir(CATALOGO_DIR)  # solo archivos que realmente están en la carpeta
        except OSError:
            permitido = False
        datos = leer_catalogo(os.path.join(CATALOGO_DIR, nombre)) if permitido else None
    else:
        abort(404)
    if datos is None:
        abort(404)
    ext = os.path.splitext(nombre)[1].lower()
    mime = MIME_POR_EXT.get(ext) or {".jpeg": "image/jpeg"}.get(ext)
    resp = send_file(io.BytesIO(datos), mimetype=mime or "application/octet-stream",
                     as_attachment=not mime, download_name=nombre)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = ("public" if publico else "private") + ", max-age=3600"
    return resp


@app.route("/media/<origen>/<nombre>")
@requiere_login
def media(origen, nombre):
    """Archivos de clientes y fotos del catálogo: solo se ven con sesión iniciada."""
    return servir_media(origen, nombre)


# =====================================================================
# 10b) PÁGINA WEB PÚBLICA (catálogo sin precios + carrito que se manda por WhatsApp)
# =====================================================================
WEB_CLAVES = ("web_activa", "web_whatsapp", "web_titular", "web_bajada", "web_direccion", "web_portada", "web_logo", "web_aviso")


def web_fotos_publicas():
    """Fotos que la página puede mostrar: solo la principal de los productos activos y la portada.
    Cualquier otro archivo (chats de clientes, fotos pausadas) no se sirve sin sesión."""
    ok = {("m" if p["origen"] == "m" else "c", p["foto"]) for p in catalogo_actual() if p.get("foto")}
    a = ajustes()
    for nombre in [a.get("web_portada"), a.get("web_logo")] + [o.get("i") for o in (a.get("web_ofertas") or []) if isinstance(o, dict)]:
        if nombre:
            ok.add(("m", nombre))
    return ok


def descripcion_publica(texto):
    """La descripción del producto que se ve en la página: sin renglones con precios."""
    lineas = []
    for ln in str(texto or "").replace("\r", "").split("\n"):
        ln = ln.strip().replace("*", "")
        if not ln or "$" in ln or re.search(r"\bprecios?\b", normalizar(ln)):
            continue
        lineas.append(ln)
    return "\n".join(lineas)[:500]


def ofertas_publicas():
    """Ofertas que se ven hoy: activas y que no vencieron."""
    hoy = ahora().strftime("%Y-%m-%d")
    claves = {p["clave"] for p in catalogo_actual()}
    out = []
    for o in (ajustes().get("web_ofertas") or []):
        if not isinstance(o, dict) or not o.get("a", True) or (o.get("h") and o["h"] < hoy):
            continue
        if not (o.get("t") or o.get("x") or o.get("i")):
            continue
        out.append({"t": o.get("t", ""), "x": o.get("x", ""), "b": o.get("b", ""),
                    "i": f"/web/foto/m/{quote(o['i'])}" if o.get("i") else "",
                    "p": o["p"] if o.get("p") in claves else ""})
    return out[:MAX_OFERTAS]


@app.route("/web/foto/<origen>/<nombre>")
def web_foto(origen, nombre):
    if (origen, nombre) not in web_fotos_publicas():
        abort(404)
    return servir_media(origen, nombre, publico=True)


@app.route("/web/f/<nombre>")
def web_fuente(nombre):
    datos = WEB_FUENTES_B64.get(nombre)
    if not datos:
        abort(404)
    resp = app.response_class(base64.b64decode(datos), mimetype="font/woff2")
    resp.headers["Cache-Control"] = "public, max-age=2592000, immutable"
    return resp


def web_datos(vista_previa):
    a = ajustes()
    cats, otros, productos = {}, False, []
    for p in catalogo_actual():
        c = (p.get("categoria") or "").strip()
        if not c:
            c, otros = "Otros productos", True
        else:
            cats.setdefault(normalizar(c), c)
        foto = ""
        if p.get("foto"):
            foto = f"/web/foto/{'m' if p['origen'] == 'm' else 'c'}/{quote(p['foto'])}"
        productos.append({"id": p["clave"], "c": c, "n": p["nombre"], "f": foto, "d": descripcion_publica(p.get("texto"))})
    categorias = [v for _, v in sorted(cats.items(), key=lambda kv: kv[1].lower())]
    if otros:
        categorias.append("Otros productos")
    turnos = [{"nombre": t["nombre"], "dias": [(d + 1) % 7 for d in t["dias"]], "a": t["desde"], "c": t["hasta"]}
              for t in a["turnos"]]
    mapa = ""
    m = re.search(r"https://[^\s<>\"']+", a.get("direccion") or "")
    if m:
        mapa = m.group(0).rstrip(".,;)")
    portada = a.get("web_portada") or ""
    return {
        "nombre": a["nombre"], "titular": a["web_titular"] or WEB_TITULAR, "bajada": a["web_bajada"] or WEB_BAJADA,
        "direccion": a["web_direccion"] or WEB_DIRECCION, "mapa": mapa, "whatsapp": a["web_whatsapp"],
        "portada": f"/web/foto/m/{quote(portada)}" if portada else "",
        "logo": f"/web/foto/m/{quote(a['web_logo'])}" if a.get("web_logo") else "",
        "aviso": a.get("web_aviso") or "", "ofertas": ofertas_publicas(),
        "turnos": turnos, "feriados": a["feriados"], "cerrado": a["cerrado"],
        "categorias": categorias, "productos": productos, "max_items": MAX_ITEMS_PEDIDO,
        "vista_previa": bool(vista_previa),
    }


def pagina_web(vista_previa):
    d = web_datos(vista_previa)
    nonce = secrets.token_urlsafe(16)
    js = json.dumps(d, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026") \
        .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    titulo = f"{d['nombre']} · Armá tu pedido"
    desc = f"Elegí los productos que necesitás y mandá tu pedido por WhatsApp. {d['nombre']}."
    cuerpo = (WEB_HTML.replace("__NONCE__", nonce).replace("__TITULO__", html.escape(titulo))
              .replace("__DESC__", html.escape(desc, quote=True)).replace("__DATOS_JSON__", js))
    resp = app.response_class(cuerpo, mimetype="text/html")
    resp.headers["Content-Security-Policy"] = (
        f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
        "img-src 'self' data:; font-src 'self'; connect-src 'none'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    )
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/api/web")
@requiere_admin
def api_web():
    a = ajustes(True)
    salida = {k: a[k] for k in WEB_CLAVES}
    salida["portada_url"] = f"/web/foto/m/{quote(a['web_portada'])}" if a["web_portada"] else ""
    salida["logo_url"] = f"/web/foto/m/{quote(a['web_logo'])}" if a["web_logo"] else ""
    salida["ofertas"] = [dict(o, iurl=(f"/web/foto/m/{quote(o['i'])}" if o.get("i") else ""))
                         for o in (a["web_ofertas"] or []) if isinstance(o, dict)]
    return jsonify(salida)


@app.route("/api/web", methods=["POST"])
@requiere_admin
def api_web_guardar():
    d = request.get_json(silent=True)
    if not isinstance(d, dict):
        return jsonify({"ok": False, "error": "Datos inválidos."}), 400
    numero = re.sub(r"\D", "", str(d.get("web_whatsapp", "")))
    if numero and not 10 <= len(numero) <= 15:
        return jsonify({"ok": False, "error": "El número de WhatsApp tiene que tener entre 10 y 15 cifras, con código de país y sin +. Ejemplo: 5493874123456."}), 400
    activa = bool(d.get("web_activa"))
    if activa and not numero:
        return jsonify({"ok": False, "error": "Antes de publicar la página, cargá el número de WhatsApp del bot."}), 400
    out = {"web_activa": activa, "web_whatsapp": numero}
    for clave, maximo, etiqueta, defecto in (("web_titular", 80, "El título", WEB_TITULAR),
                                             ("web_bajada", 200, "El texto de abajo del título", WEB_BAJADA),
                                             ("web_direccion", 80, "La dirección", WEB_DIRECCION)):
        v = " ".join(str(d.get(clave, "")).split())
        if len(v) > maximo:
            return jsonify({"ok": False, "error": f"{etiqueta} es demasiado largo (máximo {maximo} letras)."}), 400
        out[clave] = v or defecto
    aviso = " ".join(str(d.get("web_aviso", "")).split())
    if len(aviso) > 100:
        return jsonify({"ok": False, "error": "La franja de arriba es demasiado larga (máximo 100 letras)."}), 400
    out["web_aviso"] = aviso
    guardar_ajustes(out)
    log.info("Página web guardada por %s (publicada: %s)", quien(), activa)
    return jsonify({"ok": True})


def _nombre_web_ok(n):
    return isinstance(n, str) and bool(RE_IMG_WEB.match(n))


@app.route("/api/web/imagen", methods=["POST"])
@requiere_admin
def api_web_imagen():
    """Logo y fotos de las ofertas. Los archivos se llaman web_<código> para no tocar nunca los de los clientes."""
    tipo = request.form.get("tipo", "")
    if tipo not in ("logo", "oferta"):
        return jsonify({"ok": False, "error": "Tipo inválido."}), 400
    viejo = ajustes(True).get("web_logo") or ""
    if tipo == "logo" and request.form.get("quitar"):
        guardar_ajustes({"web_logo": ""})
        if _nombre_web_ok(viejo):
            borrar_archivo(viejo)
        return jsonify({"ok": True})
    archivo = request.files.get("foto")
    datos = archivo.read() if archivo else b""
    if not datos:
        return jsonify({"ok": False, "error": "Elegí una imagen."}), 400
    kind, ext, mime = detectar_tipo(datos)
    if kind != "image":
        return jsonify({"ok": False, "error": "Tiene que ser una imagen JPG o PNG."}), 400
    if len(datos) > MAX_FOTO:
        return jsonify({"ok": False, "error": "La imagen pesa demasiado (máximo 5 MB)."}), 400
    nombre = "web_" + uuid.uuid4().hex + ext
    guardar_archivo(nombre, datos, mime)
    if tipo == "logo":
        guardar_ajustes({"web_logo": nombre})
        if _nombre_web_ok(viejo):
            borrar_archivo(viejo)
    return jsonify({"ok": True, "nombre": nombre, "url": f"/web/foto/m/{quote(nombre)}", "previa": f"/media/m/{quote(nombre)}"})


@app.route("/api/web/ofertas", methods=["POST"])
@requiere_admin
def api_web_ofertas():
    d = request.get_json(silent=True) or {}
    lista = d.get("ofertas")
    if not isinstance(lista, list) or len(lista) > MAX_OFERTAS:
        return jsonify({"ok": False, "error": f"Podés cargar hasta {MAX_OFERTAS} ofertas."}), 400
    nuevas = []
    for n, o in enumerate(lista, 1):
        if not isinstance(o, dict):
            continue
        t, x, b = (" ".join(str(o.get(k, "")).split()) for k in ("t", "x", "b"))
        for valor, maximo, nombre in ((t, 60, "El título"), (x, 160, "El texto"), (b, 24, "El texto del botón")):
            if len(valor) > maximo:
                return jsonify({"ok": False, "error": f"Oferta {n}: {nombre} es demasiado largo (máximo {maximo} letras)."}), 400
        imagen = o.get("i") if _nombre_web_ok(o.get("i")) and leer_archivo(o.get("i")) is not None else ""
        hasta = str(o.get("h") or "")
        if hasta:
            try:
                datetime.strptime(hasta, "%Y-%m-%d")
            except ValueError:
                return jsonify({"ok": False, "error": f"Oferta {n}: la fecha no es válida."}), 400
        if not (t or x or imagen):
            continue
        nuevas.append({"t": t, "x": x, "b": b, "i": imagen, "p": str(o.get("p") or "")[:120], "h": hasta, "a": bool(o.get("a", True))})
    usadas = {o["i"] for o in nuevas if o["i"]}
    for viejo in (ajustes(True).get("web_ofertas") or []):
        if isinstance(viejo, dict) and _nombre_web_ok(viejo.get("i")) and viejo["i"] not in usadas:
            borrar_archivo(viejo["i"])
    guardar_ajustes({"web_ofertas": nuevas})
    log.info("Ofertas de la web guardadas por %s (%d)", quien(), len(nuevas))
    return jsonify({"ok": True, "ofertas": [dict(o, iurl=(f"/web/foto/m/{quote(o['i'])}" if o["i"] else "")) for o in nuevas]})


@app.route("/api/web/portada", methods=["POST"])
@requiere_admin
def api_web_portada():
    viejo = ajustes(True).get("web_portada") or ""
    if request.form.get("quitar"):
        guardar_ajustes({"web_portada": ""})
        if viejo:
            borrar_archivo(viejo)
        return jsonify({"ok": True})
    archivo = request.files.get("foto")
    datos = archivo.read() if archivo else b""
    if not datos:
        return jsonify({"ok": False, "error": "Elegí una foto."}), 400
    tipo, ext, mime = detectar_tipo(datos)
    if tipo != "image":
        return jsonify({"ok": False, "error": "La portada tiene que ser una foto JPG o PNG."}), 400
    if len(datos) > MAX_FOTO:
        return jsonify({"ok": False, "error": "La foto pesa demasiado (máximo 5 MB)."}), 400
    nombre = uuid.uuid4().hex + ext
    guardar_archivo(nombre, datos, mime)
    guardar_ajustes({"web_portada": nombre})
    if viejo:
        borrar_archivo(viejo)
    return jsonify({"ok": True, "url": f"/web/foto/m/{quote(nombre)}"})


# =====================================================================
# 11) PANEL WEB  (se abre en /panel)
# =====================================================================
PANEL_HTML = r"""<!doctype html>
<html lang="es"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Panel Ferretería</title>
<style nonce="__NONCE__">
:root{--verde:#075e54;--gris:#667781;--borde:#e3e3e3;--fondo:#efeae2}
*{box-sizing:border-box}
body{margin:0;height:100vh;height:100dvh;display:flex;flex-direction:column;font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--fondo);color:#111}
header{background:var(--verde);color:#fff;padding:10px 14px;display:flex;justify-content:space-between;align-items:center;gap:10px}
header .der{display:flex;align-items:center;gap:8px}
header a{color:#fff;font-size:14px}
.modo{font-size:12px;opacity:.9}
header,header .der{flex-wrap:wrap}
#modalAj{position:fixed;inset:0;background:#0008;display:flex;align-items:center;justify-content:center;padding:16px;z-index:10}
.caja.ancha{max-width:720px}
.campo{display:flex;flex-direction:column;gap:4px;margin:8px 0}
.campo label{font-size:13px;color:var(--gris)}
.campo input[type=text],.campo input[type=password],.campo textarea,.campo select{padding:8px;border:1px solid #ccc;border-radius:8px;font:inherit}
.campo textarea{min-height:70px;resize:vertical}
.turno{border:1px solid var(--borde);border-radius:8px;padding:8px;margin:6px 0;display:flex;flex-direction:column;gap:6px}
.turno input[type=text],.turno input[type=time]{padding:6px;border:1px solid #ccc;border-radius:6px;font:inherit}
.dias,.horas{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.dias label{display:flex;align-items:center;gap:3px;font-size:13px}
.usr{display:flex;align-items:center;gap:8px;padding:6px 0;border-bottom:1px solid #eee;flex-wrap:wrap}
.usr .info{flex:1;min-width:150px}
.acciones{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}
button{border:0;border-radius:8px;padding:8px 14px;background:var(--verde);color:#fff;font:inherit;cursor:pointer}
button.sec{background:var(--gris)}
button.ghost{background:rgba(255,255,255,.18);padding:6px 10px;font-size:13px}
button:disabled{opacity:.5;cursor:default}
.oculto{display:none!important}
#main{flex:1;display:flex;min-height:0}
#colLista{width:340px;background:#fff;border-right:1px solid var(--borde);display:flex;flex-direction:column;min-height:0}
.filtros{padding:8px;border-bottom:1px solid var(--borde);display:flex;flex-direction:column;gap:6px}
.filtros input[type=search]{padding:8px;border:1px solid #ccc;border-radius:8px;font:inherit}
.chk{font-size:13px;color:var(--gris);display:flex;align-items:center;gap:6px}
#lista{overflow-y:auto;flex:1}
.item{padding:11px 14px;border-bottom:1px solid #f0f0f0;cursor:pointer}
.item:hover,.item.sel{background:#f0f2f5}
.item.pide{background:#fff4d6}
.fila{display:flex;justify-content:space-between;gap:8px}
.num{font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.hora{font-size:12px;color:var(--gris);white-space:nowrap}
.prev{font-size:13px;color:#555;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px}
.badge{background:#25d366;color:#fff;border-radius:10px;padding:0 7px;font-size:12px;margin-left:6px}
.vacio{padding:24px;text-align:center;color:var(--gris)}
#chat{flex:1;display:flex;flex-direction:column;min-width:0}
#vacio{margin:auto}
#panelChat{flex:1;display:flex;flex-direction:column;min-height:0}
#cab{background:#f0f2f5;padding:8px 12px;display:flex;align-items:center;gap:8px;border-bottom:1px solid var(--borde);flex-wrap:wrap}
#cab .atras{display:none}
#titulo{font-size:16px}
#nombreCaja{display:flex;gap:6px}
#inputNombre{padding:5px 8px;border:1px solid #ccc;border-radius:6px;font-size:13px;width:150px}
#estado{margin-left:auto;font-size:13px;color:var(--gris)}
#avisoVentana{background:#fff3cd;color:#664d03;padding:8px 12px;font-size:13px;border-bottom:1px solid #ffe69c}
#msgs{flex:1;overflow-y:auto;padding:14px;display:flex;flex-direction:column;gap:6px;background-color:#efeae2;background-size:cover;background-position:center;background-attachment:local}
.msg{max-width:78%;padding:7px 10px;border-radius:8px;box-shadow:0 1px 1px #0002;overflow-wrap:anywhere}
.msg .cuerpo{white-space:pre-wrap}
.etq{font-size:11px;font-weight:600;color:#555;display:block;margin-bottom:2px}
.cliente{background:#fff;align-self:flex-start}
.bot{background:#d9edff;align-self:flex-end}
.vendedor{background:#dcf8c6;align-self:flex-end}
.pie{display:block;font-size:11px;color:var(--gris);margin-top:3px;text-align:right}
.tick{font-weight:700;letter-spacing:-3px;margin-left:2px;color:#8696a0}
.tick.leido{color:#34b7f1}
.emojibtn{background:none;border:0;font-size:22px;padding:0 6px;cursor:pointer}
#emojis{display:flex;flex-wrap:wrap;gap:2px;padding:6px 10px;background:#fff;border-top:1px solid #e3e3e3;max-height:130px;overflow-y:auto}
#emojis button{background:none;border:0;font-size:22px;padding:2px 4px;cursor:pointer;border-radius:6px}
#emojis button:hover{background:#eee}
#catLista{max-height:300px;overflow-y:auto}
.filtrocat{display:flex;gap:8px;margin:6px 0}
.filtrocat input{flex:1;min-width:0}
.pausado .miniatura,.pausado .info{opacity:.5}
.filtrocat input,.filtrocat select{padding:8px;border:1px solid #ccc;border-radius:8px;font:inherit}
.etqcat{display:inline-block;background:#e7f3ef;color:#075e54;border-radius:10px;padding:1px 8px;font-size:11px;margin-right:4px}
.etqpausa{display:inline-block;background:#fff3cd;color:#664d03;border-radius:10px;padding:1px 8px;font-size:11px}
#selProd{background:#fff;border-top:1px solid #e3e3e3;padding:8px 10px}
#selProd input{width:100%;box-sizing:border-box;padding:7px;border:1px solid #ccc;border-radius:8px;font:inherit}
#prodLista{max-height:190px;overflow-y:auto;margin-top:6px}
.prodsel{display:flex;align-items:center;gap:8px;padding:4px 0;border-bottom:1px solid #f0f0f0}
.prodsel .miniatura{width:38px;height:38px;flex:none}
.prodsel .info{flex:1;min-width:0;font-size:14px}
button.peligro{background:#b00020;color:#fff;border:0;border-radius:8px;padding:8px 12px;font:inherit;cursor:pointer}
.borrarmsg{background:none;border:0;cursor:pointer;opacity:.6;font-size:13px;padding:0 3px}
.msg:hover .borrarmsg{opacity:.9}
.miniatura img,img.miniatura,.fotoed img,.prodsel img{cursor:zoom-in}
#visor{position:fixed;inset:0;background:#000d;display:flex;align-items:center;justify-content:center;z-index:50}
#visor.oculto{display:none}
#visorImg{max-width:90vw;max-height:84vh;object-fit:contain;border-radius:6px;background:#fff}
#visor button{position:absolute;background:#fff3;color:#fff;border:0;border-radius:50%;width:44px;height:44px;font-size:26px;cursor:pointer;line-height:40px}
#visorX{top:14px;right:14px}
#visorPrev{left:14px;top:50%}
#visorNext{right:14px;top:50%}
#visorPie{position:absolute;bottom:14px;left:0;right:0;text-align:center;color:#fff;font-size:14px}
#catFotos{display:flex;flex-wrap:wrap;gap:8px;margin:6px 0}
.fotoed{position:relative}
.fotoed img{width:64px;height:64px;object-fit:cover;border-radius:6px;display:block}
.fotoed button{position:absolute;top:-6px;right:-6px;width:20px;height:20px;border-radius:50%;padding:0;line-height:18px;font-size:12px;background:#b00020;color:#fff;border:0}
.fotoed .princ{position:absolute;bottom:0;left:0;right:0;background:#0008;color:#fff;font-size:10px;text-align:center;border-radius:0 0 6px 6px}
.falla{margin-top:4px;font-size:12px;color:#b00020}
img.foto{max-width:240px;max-height:260px;border-radius:8px;cursor:pointer;display:block;margin-bottom:4px}
video.video{max-width:260px;border-radius:8px;display:block;margin-bottom:4px}
audio{max-width:240px;display:block;margin-bottom:4px}
a.archivo{display:inline-block;padding:6px 10px;background:var(--verde);color:#fff;border-radius:6px;text-decoration:none;font-size:13px;margin-bottom:4px}
#rapidas{display:flex;gap:6px;overflow-x:auto;padding:6px 10px 0;background:#f0f2f5}
.chip{background:#fff;color:#111;border:1px solid #ccc;border-radius:14px;padding:4px 10px;font-size:12px;white-space:nowrap}
#form{display:flex;gap:8px;padding:10px;background:#f0f2f5;align-items:center}
#texto{flex:1;resize:none;border:1px solid #ccc;border-radius:8px;padding:8px;font:inherit;height:44px}
.adjuntar{cursor:pointer;font-size:22px;padding:0 6px;display:flex;align-items:center}
#toast{position:fixed;left:50%;bottom:78px;transform:translateX(-50%);background:#323232;color:#fff;padding:10px 16px;border-radius:8px;max-width:90vw;z-index:20;font-size:14px}
#toast.malo{background:#b00020}
#modal,#modalCat,#modalFondo,#modalFoto,#modalWeb{position:fixed;inset:0;background:#0008;display:flex;align-items:center;justify-content:center;padding:16px;z-index:10}
.caja{background:#fff;border-radius:10px;max-width:520px;width:100%;max-height:90vh;overflow-y:auto;padding:18px}
.caja h2{margin:0 0 6px}
.caja h3{margin:16px 0 4px;font-size:15px}
.caja ul{margin:0;padding-left:18px}
.caja li{margin:2px 0}
.cifras{display:flex;gap:10px;flex-wrap:wrap}
.cifra{background:#f0f2f5;border-radius:8px;padding:8px 12px;flex:1;min-width:110px}
.cifra b{display:block;font-size:22px}
.suave{color:var(--gris);font-size:13px}
.portadaprev{max-width:100%;max-height:200px;border-radius:8px;display:block;margin:6px 0;object-fit:cover}
.chk{display:flex;gap:8px;align-items:center;font-weight:600;margin:10px 0}
.logoprev{max-width:220px;max-height:90px;background:#f1f1f1;border-radius:8px;display:block;margin:6px 0;padding:6px;object-fit:contain}
.ofertaed{border:1px solid var(--borde);border-radius:10px;padding:10px;margin:8px 0;display:grid;gap:6px;background:#fafbfc}
.ofertaed .fila{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
.prodcat{display:flex;align-items:center;gap:10px;padding:6px 0;border-bottom:1px solid #eee}
.prodcat .info{flex:1;min-width:0}
.miniatura{width:48px;height:48px;border-radius:6px;object-fit:cover;background:#eee;display:flex;align-items:center;justify-content:center;flex:none}
.formcat{display:flex;flex-direction:column;gap:8px}
.formcat input[type=text],.formcat textarea{padding:8px;border:1px solid #ccc;border-radius:8px;font:inherit}
.formcat textarea{height:80px;resize:vertical}
button.mini{padding:4px 10px;font-size:13px}
@media(max-width:700px){
 #colLista{width:100%}
 #main.abierto #colLista{display:none}
 #main:not(.abierto) #chat{display:none}
 #cab .atras{display:inline-block}
 #inputNombre{width:110px}
 .msg{max-width:90%}
}
.cuentas{background:#f0f2f5;border-radius:8px;padding:8px 10px;font-size:14px;margin:8px 0}
.prevfoto{max-width:100%;max-height:260px;display:block;margin:8px auto;border-radius:8px}
.prevarch{background:#f0f2f5;border-radius:8px;padding:14px;margin:8px 0;text-align:center}
#fotoTexto{width:100%;box-sizing:border-box;height:90px;padding:8px;border:1px solid #ccc;border-radius:8px;font:inherit;resize:vertical}
#prodExtra{margin-bottom:6px}
.btnarchivo{padding:8px 14px;border-radius:8px;background:#667781;color:#fff;cursor:pointer;display:inline-block}
.fondos{display:flex;flex-wrap:wrap;gap:10px;margin:10px 0}
.fondo-op{width:64px;height:64px;border-radius:10px;border:2px solid #ccc;cursor:pointer;padding:0;background-size:cover}
.fondo-op.sel{border-color:#075e54;box-shadow:0 0 0 2px #075e5455}
#avCampos{display:flex;flex-direction:column;gap:8px}
#avCampos select,#avCampos textarea{padding:8px;border:1px solid #ccc;border-radius:8px;font:inherit;width:100%}
#avCampos textarea{height:110px;resize:vertical}
</style></head><body>
<header>
 <strong>📋 Panel de la ferretería</strong> <span class="modo" id="modoDb"></span> <span class="modo" id="quienSoy"></span>
 <span class="der">
  <button class="ghost" id="btnSonido">🔕 Sonido: no</button>
  <button class="ghost oculto" id="btnAjustes">⚙️ Ajustes</button>
  <button class="ghost oculto" id="btnWeb" title="Editar la página web de la ferretería">🌐 Página web</button>
  <button class="ghost" id="btnFondo" title="Cambiar el fondo del chat">🎨 Fondo</button>
  <button class="ghost" id="btnCatalogo">📦 Catálogo</button>
  <button class="ghost" id="btnReporte">📊 Reporte</button>
  <a href="/salir">Salir</a>
 </span>
</header>
<div id="main">
 <aside id="colLista">
  <div class="filtros">
   <input type="search" id="buscar" placeholder="Buscar por nombre o número...">
   <label class="chk"><input type="checkbox" id="soloPend"> Solo los que esperan vendedor <span id="cuentaPend"></span></label>
  </div>
  <div id="lista"></div>
 </aside>
 <section id="chat">
  <div id="vacio" class="vacio">Elegí una conversación de la lista.</div>
  <div id="panelChat" class="oculto">
   <div id="cab">
    <button class="sec atras" id="atras">←</button>
    <strong id="titulo"></strong>
    <span id="nombreCaja"><input type="text" id="inputNombre" placeholder="Nombre del cliente" maxlength="60"><button class="sec" id="guardarNombre">Guardar</button></span>
    <span id="estado"></span>
    <button class="oculto" id="btnAceptar" title="Tomar esta conversación: el bot deja de contestar">✋ Aceptar</button>
    <button class="sec oculto" id="btnExcel" title="Descargar el último pedido en Excel">📥 Pedido Excel</button>
    <button class="sec oculto" id="devolver">Devolver al bot</button>
    <button class="peligro oculto" id="btnBorrarChat" title="Borrar esta conversación del panel">🗑 Borrar chat</button>
   </div>
   <div id="avisoVentana" class="oculto">⏳ Pasaron más de 24 hs desde el último mensaje del cliente: WhatsApp no deja escribirle primero. Esperá a que él escriba.</div>
   <div id="msgs"></div>
   <div id="selProd" class="oculto">
    <input type="text" id="prodExtra" maxlength="300" placeholder="✏️ Texto o precio que sale junto con la foto (opcional)" autocomplete="off">
    <input type="search" id="prodBuscar" placeholder="🔎 Buscar producto para mandar..." autocomplete="off">
    <div id="prodLista"></div>
   </div>
   <div id="emojis" class="oculto"></div>
   <div id="rapidas"></div>
   <div id="form">
    <label class="adjuntar" title="Adjuntar foto, PDF, Excel o Word">📎<input type="file" id="inputArchivo" accept="image/*,.pdf,application/pdf,.xlsx,.xls,.docx,.doc,.pptx,.ppt" class="oculto"></label>
    <button type="button" class="emojibtn" id="btnProd" title="Mandar un producto del catálogo">📦</button>
    <button type="button" class="emojibtn" id="btnEmoji" title="Emojis">😀</button>
    <textarea id="texto" placeholder="Escribí tu respuesta..."></textarea>
    <button id="enviar">Enviar</button>
   </div>
  </div>
 </section>
</div>
<div id="visor" class="oculto">
 <button type="button" id="visorX" title="Cerrar (Esc)">✕</button>
 <button type="button" id="visorPrev" title="Anterior">‹</button>
 <img id="visorImg" alt="">
 <button type="button" id="visorNext" title="Siguiente">›</button>
 <div id="visorPie"></div>
</div>
<div id="modal" class="oculto"><div class="caja"><div id="reporteCuerpo"></div><p><button id="cerrarModal">Cerrar</button></p></div></div>
<div id="modalCat" class="oculto"><div class="caja">
 <h2>📦 Catálogo del bot</h2>
 <p class="suave">Subí una foto con el nombre del producto y el bot lo reconoce al instante, sin tocar el código. No pongas precios.</p>
 <div class="filtrocat">
  <input type="search" id="catBuscar" placeholder="🔎 Buscar producto o categoría..." autocomplete="off">
  <select id="catFiltro"><option value="">Todas las categorías</option></select>
 </div>
 <div id="catResumen" class="suave"></div>
 <div id="catLista"></div>
 <h3 id="catTitulo">Agregar producto</h3>
 <div class="formcat">
  <input type="text" id="catNombre" placeholder="Nombre (ej: Cemento portland)" maxlength="60">
  <input type="text" id="catCategoria" list="catCategorias" placeholder="Categoría (ej: Electricidad, Ferretería, Pinturas)" maxlength="24">
  <datalist id="catCategorias"></datalist>
  <input type="text" id="catPalabras" placeholder="También se busca como, separado por comas (ej: cemento, portland)" maxlength="200">
  <textarea id="catTexto" placeholder="Descripción que ve el cliente (opcional)" maxlength="900"></textarea>
  <div class="suave">Fotos del producto (hasta 6; la primera es la principal)</div>
  <div id="catFotos"></div>
  <input type="file" id="catFoto" accept="image/png,image/jpeg" multiple>
  <button id="catGuardar">Guardar producto</button>
 </div>
 <p><button class="sec" id="cerrarCat">Cerrar</button></p>
</div></div>
<div id="modalFoto" class="oculto"><div class="caja">
 <h2>📎 Enviar al cliente</h2>
 <div id="fotoVista"></div>
 <label for="fotoTexto">Texto que sale junto con el archivo (ej: el precio)</label>
 <textarea id="fotoTexto" maxlength="1000"></textarea>
 <div class="acciones"><button id="fotoEnviar">Enviar</button><button class="sec" id="fotoCancelar">Cancelar</button></div>
</div></div>
<div id="modalWeb" class="oculto"><div class="caja">
 <h2>🌐 Página web</h2>
 <p class="suave">Es la página donde tus clientes arman el pedido y lo mandan al bot por WhatsApp. Los productos y sus fotos se cargan en 📦 Catálogo (lo pausado no aparece). Los horarios salen de ⚙️ Ajustes.</p>
 <label class="chk"><input type="checkbox" id="webActiva"> Página publicada (la ve todo el mundo)</label>
 <div class="campo"><label for="webWhats">WhatsApp del bot (con código de país, sin + ni espacios)</label><input type="text" id="webWhats" maxlength="20" inputmode="numeric" placeholder="5493874123456"></div>
 <div class="campo"><label for="webTitular">Título grande</label><input type="text" id="webTitular" maxlength="80"></div>
 <div class="campo"><label for="webBajada">Texto debajo del título</label><textarea id="webBajada" maxlength="200"></textarea></div>
 <div class="campo"><label for="webDir">Dirección corta</label><input type="text" id="webDir" maxlength="80"></div>
 <div class="campo"><label for="webAviso">Franja de arriba (vacía = no se muestra)</label><input type="text" id="webAviso" maxlength="100"></div>
 <h3>Logo (se ve grande, arriba a la izquierda)</h3>
 <p class="suave">Lo mejor es un PNG con fondo transparente. Si no cargás logo, se muestra el nombre del local.</p>
 <img id="webLogoImg" class="logoprev oculto" alt="Logo actual">
 <p><label class="btnarchivo">🖼 Elegir logo<input type="file" id="webLogoArchivo" accept="image/png,image/jpeg" class="oculto"></label>
 <button class="sec oculto" id="webLogoQuitar">Quitar logo</button></p>
 <h3>Foto de portada (el frente de la ferretería)</h3>
 <img id="webPortadaImg" class="portadaprev oculto" alt="Portada actual">
 <p><label class="btnarchivo">📷 Elegir foto<input type="file" id="webPortadaArchivo" accept="image/png,image/jpeg" class="oculto"></label>
 <button class="sec oculto" id="webPortadaQuitar">Quitar portada</button></p>
 <h3>Ofertas de la semana</h3>
 <p class="suave">Salen en el carrusel de arriba. Imagen ideal: 1600 x 600 píxeles. Sin imagen se arma una tarjeta con tus textos. Con "hasta" la oferta se oculta sola ese día. Evitá poner precios que cambian seguido.</p>
 <div id="webOfertas"></div>
 <p><button class="sec" id="webOfertaNueva">＋ Agregar oferta</button> <button id="webOfertasGuardar">Guardar ofertas</button></p>
 <div class="acciones"><button id="webGuardar">Guardar textos y publicación</button><button class="sec" id="webVer">Ver mi página</button><button class="sec" id="webCerrar">Cerrar</button></div>
</div></div>
<div id="modalFondo" class="oculto"><div class="caja">
 <h2>🎨 Fondo del chat</h2>
 <p class="suave">Se guarda en este navegador (cada vendedor elige el suyo).</p>
 <div class="fondos" id="fondoOpciones"></div>
 <p><label class="btnarchivo">🖼 Usar mi foto<input type="file" id="fondoArchivo" accept="image/png,image/jpeg" class="oculto"></label>
 <button class="sec" id="fondoQuitar">Volver al fondo original</button></p>
 <p><button class="sec" id="fondoCerrar">Cerrar</button></p>
</div></div>
<div id="modalAj" class="oculto"><div class="caja ancha">
 <h2>⚙️ Ajustes del bot</h2>
 <p class="suave">Lo que cambies acá se aplica al instante, sin tocar el código. No pongas precios.</p>
 <h3>Datos del local</h3>
 <div class="campo"><label for="ajNombre">Nombre del local</label><input type="text" id="ajNombre" maxlength="60"></div>
 <div class="campo"><label for="ajDireccion">Dirección y cómo llegar (se envía cuando preguntan dónde están)</label><textarea id="ajDireccion" maxlength="900"></textarea></div>
 <div class="campo"><label for="ajPago">Medios de pago</label><textarea id="ajPago" maxlength="900"></textarea></div>
 <div class="campo"><label for="ajEnvios">Envíos a domicilio (qué responder)</label><textarea id="ajEnvios" maxlength="900"></textarea></div>
 <h3>Horarios de atención</h3>
 <div id="ajTurnos"></div>
 <button class="sec mini" id="ajAgregarTurno">+ Agregar horario</button>
 <div class="campo"><label for="ajCerrado">Días cerrados (como lo ve el cliente)</label><input type="text" id="ajCerrado" maxlength="60"></div>
 <div class="campo"><label for="ajFeriados">Feriados o días sin atención (uno por línea, ej: 25/12/2026)</label><textarea id="ajFeriados"></textarea></div>
 <h3>Mensajes</h3>
 <div class="campo"><label for="ajSaludo">Saludo del bot (escribí {nombre} donde va el nombre del local)</label><textarea id="ajSaludo" maxlength="900"></textarea></div>
 <div class="campo"><label for="ajFuera">Aviso cuando está fuera de horario</label><textarea id="ajFuera" maxlength="300"></textarea></div>
 <div class="campo"><label for="ajResena">Link para que te califiquen (Google Maps u otro). Lo usa el botón ⭐ Pedir calificación del chat</label><input type="text" id="ajResena" maxlength="300" placeholder="https://g.page/r/..."></div>
 <div class="campo"><label for="ajRapidas">Respuestas rápidas de los vendedores (una por línea)</label><textarea id="ajRapidas"></textarea></div>
 <p><button id="ajGuardar">Guardar ajustes</button></p>
 <h3>Equipo: un usuario por vendedor</h3>
 <p class="suave">Cada vendedor entra con su usuario y clave, y en el chat se ve quién contestó. Vos entrás con la clave del administrador (usuario vacío o «admin»).</p>
 <div id="ajUsuarios"></div>
 <div class="campo"><label for="usrUsuario">Usuario nuevo (minúsculas, sin espacios)</label><input type="text" id="usrUsuario" maxlength="30" autocapitalize="none"></div>
 <div class="campo"><label for="usrNombre">Nombre de la persona</label><input type="text" id="usrNombre" maxlength="40"></div>
 <div class="campo"><label for="usrClave">Clave (mínimo 6 caracteres)</label><input type="password" id="usrClave" maxlength="100" autocomplete="new-password"></div>
 <div class="campo"><label for="usrRol">Permisos</label><select id="usrRol"><option value="vendedor">Vendedor (solo chats y catálogo)</option><option value="admin">Administrador (también ajustes y equipo)</option></select></div>
 <button class="sec" id="usrCrear">Crear usuario</button>
 <h3>Copia de seguridad</h3>
 <p class="suave">Descarga todos los chats, productos y ajustes en un archivo. No incluye las fotos ni las claves. Conviene hacerlo de vez en cuando.</p>
 <button class="sec" id="btnBackup">💾 Descargar copia</button>
 <div class="acciones"><button class="sec" id="cerrarAj">Cerrar</button></div>
</div></div>
<div id="toast" class="oculto"></div>
<script nonce="__NONCE__">
(() => {
"use strict";
const $ = id => document.getElementById(id);
const el = (tag, cls, txt) => {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (txt !== undefined && txt !== null) e.textContent = txt;
  return e;
};
const vaciar = n => { while (n.firstChild) n.removeChild(n.firstChild); };
const norm = s => (s || "").toLowerCase().normalize("NFD").replace(/[̀-ͯ]/g, "");

let actual = null, datosLista = [], pintados = new Map(), previo = null, esAdmin = false;
let sonidoOn = false, audioCtx = null, ventanaAbierta = true, enviando = false, cargandoChat = false;
try { sonidoOn = localStorage.getItem("sonido") === "1"; } catch (e) {}

let toastTimer = null;
function toast(texto, malo) {
  const t = $("toast");
  t.textContent = texto;
  t.className = malo ? "malo" : "";
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.className = "oculto"; }, 6000);
}

async function api(url, opts) {
  const r = await fetch(url, opts);
  if (r.status === 401) { location.reload(); throw new Error("sin sesión"); }
  let data = null;
  try { data = await r.json(); } catch (e) { data = null; }
  return { ok: r.ok, status: r.status, data };
}

/* ---------- aviso sonoro ---------- */
function iniciarAudio() {
  if (audioCtx) return;
  try { audioCtx = new (window.AudioContext || window.webkitAudioContext)(); } catch (e) { audioCtx = null; }
}
function nota(freq, inicio, dur, vol) {
  const o = audioCtx.createOscillator(), g = audioCtx.createGain();
  o.type = "sine"; o.frequency.value = freq;
  const t0 = audioCtx.currentTime + inicio;
  g.gain.setValueAtTime(0.0001, t0);
  g.gain.exponentialRampToValueAtTime(vol, t0 + 0.012);
  g.gain.exponentialRampToValueAtTime(0.0001, t0 + dur);
  o.connect(g); g.connect(audioCtx.destination);
  o.start(t0); o.stop(t0 + dur + 0.02);
}
function pitido(tipo) {
  if (!sonidoOn || !audioCtx) return;
  try {
    if (audioCtx.state === "suspended") audioCtx.resume();
    if (tipo === "alerta") { nota(988, 0, 0.16, 0.3); nota(1319, 0.14, 0.16, 0.3); nota(1568, 0.28, 0.3, 0.3); }
    else { nota(1046, 0, 0.1, 0.25); nota(1397, 0.09, 0.22, 0.25); }
  } catch (e) {}
}
function pintarBotonSonido() { $("btnSonido").textContent = sonidoOn ? "🔔 Sonido: sí" : "🔕 Sonido: no"; }
$("btnSonido").addEventListener("click", () => {
  sonidoOn = !sonidoOn;
  try { localStorage.setItem("sonido", sonidoOn ? "1" : "0"); } catch (e) {}
  if (sonidoOn) { iniciarAudio(); pitido("mensaje"); }
  pintarBotonSonido();
});
document.addEventListener("click", iniciarAudio, { once: true });
pintarBotonSonido();

/* ---------- lista de conversaciones ---------- */
async function cargarLista() {
  const r = await api("/api/conversaciones");
  if (!r.ok || !Array.isArray(r.data)) return;
  datosLista = r.data;
  const pend = datosLista.filter(c => c.pide_vendedor).length;
  const aAtender = datosLista.filter(c => c.humano).reduce((s, c) => s + c.no_leidos, 0);
  document.title = (pend ? "(" + pend + ") 🔔 " : "") + "Panel Ferretería";
  if (previo) {
    if (pend > previo.pend) pitido("alerta");
    else if (aAtender > previo.aAtender) pitido("mensaje");
  }
  previo = { pend, aAtender };
  $("cuentaPend").textContent = pend ? "(" + pend + ")" : "";
  pintarLista();
}
function pintarLista() {
  const q = norm($("buscar").value.trim());
  const solo = $("soloPend").checked;
  const caja = $("lista");
  vaciar(caja);
  const filas = datosLista.filter(c => (!solo || c.pide_vendedor) && (!q || norm(c.titulo + " " + c.numero).includes(q)));
  if (!filas.length) {
    caja.appendChild(el("div", "vacio", datosLista.length ? "No hay resultados." : "Todavía no hay mensajes."));
    return;
  }
  filas.forEach(c => {
    const item = el("div", "item" + (c.pide_vendedor ? " pide" : "") + (c.numero === actual ? " sel" : ""));
    const f1 = el("div", "fila");
    const izq = el("span", "num", c.titulo);
    if (c.no_leidos) izq.appendChild(el("span", "badge", String(c.no_leidos)));
    f1.appendChild(izq);
    f1.appendChild(el("span", "hora", c.hora));
    item.appendChild(f1);
    let marca = "";
    if (c.pide_vendedor) marca = "🔔 Espera" + (c.espera_min ? " hace " + c.espera_min + " min" : "") + " · ";
    else if (c.humano) marca = "👤 " + (c.atiende ? c.atiende + ": " : "");
    item.appendChild(el("div", "prev", marca + c.texto));
    item.addEventListener("click", () => abrir(c.numero));
    caja.appendChild(item);
  });
}
$("buscar").addEventListener("input", pintarLista);
$("soloPend").addEventListener("change", pintarLista);

/* ---------- conversación abierta ---------- */
function abrir(numero) {
  actual = numero;
  pintados = new Map();
  vaciar($("msgs"));
  $("main").classList.add("abierto");
  $("vacio").classList.add("oculto");
  $("panelChat").classList.remove("oculto");
  cargarChat(true).catch(() => {});
  pintarLista();
}
function actualizarControles() {
  $("texto").disabled = !ventanaAbierta || enviando;
  $("enviar").disabled = !ventanaAbierta || enviando;
  $("inputArchivo").disabled = !ventanaAbierta || enviando;
  $("btnProd").disabled = !ventanaAbierta || enviando;
}
const NOMBRES = { cliente: "Cliente", bot: "Bot", vendedor: "Vendedor" };
/* ---------- visor para ampliar imágenes ---------- */
let visorUrls = [], visorPos = 0;
function abrirVisor(urls, pos, titulo) {
  visorUrls = urls.filter(Boolean);
  if (!visorUrls.length) return;
  visorPos = Math.max(0, Math.min(pos || 0, visorUrls.length - 1));
  $("visor").dataset.titulo = titulo || "";
  $("visor").classList.remove("oculto");
  pintarVisor();
}
function pintarVisor() {
  $("visorImg").src = visorUrls[visorPos];
  const varias = visorUrls.length > 1;
  $("visorPrev").classList.toggle("oculto", !varias);
  $("visorNext").classList.toggle("oculto", !varias);
  $("visorPie").textContent = ($("visor").dataset.titulo || "") + (varias ? "  (" + (visorPos + 1) + "/" + visorUrls.length + ")" : "");
}
function cerrarVisor() { $("visor").classList.add("oculto"); $("visorImg").removeAttribute("src"); }
function moverVisor(d) { if (visorUrls.length > 1) { visorPos = (visorPos + d + visorUrls.length) % visorUrls.length; pintarVisor(); } }
$("visorX").addEventListener("click", cerrarVisor);
$("visorPrev").addEventListener("click", e => { e.stopPropagation(); moverVisor(-1); });
$("visorNext").addEventListener("click", e => { e.stopPropagation(); moverVisor(1); });
$("visor").addEventListener("click", e => { if (e.target === $("visor") || e.target === $("visorPie")) cerrarVisor(); });
document.addEventListener("keydown", e => {
  if ($("visor").classList.contains("oculto")) return;
  if (e.key === "Escape") { cerrarVisor(); e.stopImmediatePropagation(); }  // Esc cierra solo la imagen, no la ventana de atrás
  else if (e.key === "ArrowLeft") moverVisor(-1);
  else if (e.key === "ArrowRight") moverVisor(1);
}, true);

function pintarMensaje(m, box) {
  const b = el("div", "msg " + m.quien);
  b.appendChild(el("span", "etq", (NOMBRES[m.quien] || m.quien) + (m.autor ? " · " + m.autor : "")));
  if (m.archivo) {
    if (m.tipo === "image" || m.tipo === "sticker") {
      const img = el("img", "foto");
      img.src = m.archivo; img.alt = "Imagen"; img.loading = "lazy";
      img.addEventListener("click", () => {
        const todas = Array.from(document.querySelectorAll("#msgs img.foto")).map(i => i.src);
        abrirVisor(todas, todas.indexOf(img.src), "");
      });
      b.appendChild(img);
    } else if (m.tipo === "audio") {
      const a = el("audio"); a.controls = true; a.preload = "none"; a.src = m.archivo; b.appendChild(a);
    } else if (m.tipo === "video") {
      const v = el("video", "video"); v.controls = true; v.preload = "metadata"; v.src = m.archivo; b.appendChild(v);
    } else {
      const a = el("a", "archivo", "📎 " + (m.nombre_archivo || "Archivo"));
      a.href = m.archivo; a.target = "_blank"; a.rel = "noopener";
      a.setAttribute("download", m.nombre_archivo || "archivo");
      b.appendChild(a);
    }
  }
  if (m.texto) b.appendChild(el("div", "cuerpo", m.texto));
  const pie = el("small", "pie");
  pie.appendChild(document.createTextNode(m.hora + " "));
  const tick = el("span", "tick");
  pie.appendChild(tick);
  if (m.quien === "vendedor" && m.tipo === "text" && m.texto) {
    const ed = el("button", "borrarmsg", "✏️"); ed.type = "button";
    ed.title = "Corregir: copia el texto al cuadro para que lo edites y lo mandes de nuevo";
    ed.addEventListener("click", () => {
      $("texto").value = m.texto; $("texto").focus();
      toast("Editá el texto y apretá Enviar. Sale como mensaje nuevo: WhatsApp no permite cambiar uno ya enviado.");
    });
    pie.appendChild(ed);
  }
  if (esAdmin) {
    const del = el("button", "borrarmsg", "🗑"); del.type = "button"; del.title = "Borrar del panel";
    del.addEventListener("click", async () => {
      if (!confirm("¿Borrar este mensaje del panel?\n\nOjo: en el WhatsApp del cliente va a seguir apareciendo (WhatsApp no deja borrarlo de su celular).")) return;
      const rr = await api("/api/mensajes/borrar", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ numero: actual, id: m.id }) });
      if (rr.ok && rr.data && rr.data.ok) { b.remove(); pintados.delete(m.id); cargarLista().catch(() => {}); }
      else toast((rr.data && rr.data.error) || "No se pudo borrar", true);
    });
    pie.appendChild(del);
  }
  b.appendChild(pie);
  const err = el("div", "falla oculto");
  b.appendChild(err);
  const refs = { tick, err, estado: null };
  actualizarMensaje(refs, m);
  pintados.set(m.id, refs);
  box.appendChild(b);
}
function actualizarMensaje(refs, m) {
  const clave = m.estado + "|" + m.error;
  if (refs.estado === clave) return;
  refs.estado = clave;
  if (m.quien === "cliente") return;
  refs.tick.className = "tick" + (m.estado === "read" ? " leido" : "");
  refs.tick.textContent = m.estado === "read" || m.estado === "delivered" ? "✓✓" : (m.estado === "sent" ? "✓" : "");
  if (m.estado === "failed") {
    refs.tick.textContent = "⚠️";
    refs.err.textContent = "No se entregó: " + (m.error || "error desconocido");
    refs.err.classList.remove("oculto");
  } else {
    refs.err.classList.add("oculto");
  }
}
async function cargarChat(bajar) {
  if (!actual || cargandoChat) return;
  cargandoChat = true;
  const num = actual;
  try {
    const r = await api("/api/conversaciones/" + num);
    if (!r.ok || num !== actual) return;
    const d = r.data;
    $("titulo").textContent = d.titulo;
    const inp = $("inputNombre");
    if (document.activeElement !== inp) inp.value = d.nombre || "";
    $("estado").textContent = d.humano
      ? (d.pide_vendedor && !d.atiende ? "🔔 Espera vendedor · el bot sigue con horarios y productos"
         : (d.atiende ? "👤 Atiende " + d.atiende : "👤 Atiende una persona"))
      : "🤖 Atiende el bot";
    $("btnAceptar").classList.toggle("oculto", !(d.humano && d.pide_vendedor));
    $("devolver").classList.toggle("oculto", !d.humano);
    $("btnExcel").classList.toggle("oculto", !d.pedidos);
    ventanaAbierta = d.ventana;
    $("avisoVentana").classList.toggle("oculto", d.ventana);
    actualizarControles();
    const box = $("msgs");
    const abajo = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
    let nuevos = false;
    d.mensajes.forEach(m => {
      const ya = pintados.get(m.id);
      if (ya) { actualizarMensaje(ya, m); } else { pintarMensaje(m, box); nuevos = true; }
    });
    if (nuevos && (abajo || bajar)) box.scrollTop = box.scrollHeight;
  } finally { cargandoChat = false; }
}

/* ---------- enviar ---------- */
async function enviar() {
  const t = $("texto").value.trim();
  if (!t || !actual || enviando) return;
  enviando = true; actualizarControles();
  try {
    const r = await api("/api/enviar", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ numero: actual, texto: t })
    });
    if (r.ok && r.data && r.data.ok) { $("texto").value = ""; }
    else { toast("No se pudo enviar: " + ((r.data && r.data.error) || "error desconocido"), true); }
  } catch (e) { if (e.message !== "sin sesión") toast("Error de conexión. Probá de nuevo.", true); }
  enviando = false; actualizarControles();
  cargarChat(true).catch(() => {}); cargarLista().catch(() => {});
}
function reducirImagen(file) {
  return new Promise(resolve => {
    if (!file.type.startsWith("image/")) return resolve(file);
    const img = new Image();
    const url = URL.createObjectURL(file);
    img.onload = () => {
      URL.revokeObjectURL(url);
      const esc = Math.min(1, 1600 / Math.max(img.width, img.height));
      const c = document.createElement("canvas");
      c.width = Math.max(1, Math.round(img.width * esc));
      c.height = Math.max(1, Math.round(img.height * esc));
      c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
      c.toBlob(b => resolve(b || file), "image/jpeg", 0.85);
    };
    img.onerror = () => { URL.revokeObjectURL(url); resolve(file); };
    img.src = url;
  });
}
let archivoPendiente = null, urlVista = "";
function cerrarVistaArchivo() {
  $("modalFoto").classList.add("oculto");
  if (urlVista) { URL.revokeObjectURL(urlVista); urlVista = ""; }
  archivoPendiente = null;
}
function prepararArchivo() {
  const inp = $("inputArchivo");
  if (!inp.files.length || !actual || enviando) return;
  archivoPendiente = inp.files[0];
  inp.value = "";
  const caja = $("fotoVista"); vaciar(caja);
  if (urlVista) URL.revokeObjectURL(urlVista);
  urlVista = "";
  if (archivoPendiente.type.startsWith("image/")) {
    urlVista = URL.createObjectURL(archivoPendiente);
    const im = el("img", "prevfoto"); im.src = urlVista; im.alt = "";
    caja.appendChild(im);
  } else {
    caja.appendChild(el("div", "prevarch", "📄 " + (archivoPendiente.name || "archivo")));
  }
  $("fotoTexto").value = $("texto").value.trim();
  $("modalFoto").classList.remove("oculto");
  $("fotoTexto").focus();
}
$("fotoCancelar").addEventListener("click", cerrarVistaArchivo);
$("fotoEnviar").addEventListener("click", () => { enviarArchivo().catch(() => {}); });
async function enviarArchivo() {
  const f = archivoPendiente;
  if (!f || !actual || enviando) return;
  const caption = $("fotoTexto").value.trim();
  const usaCuadro = caption && caption === $("texto").value.trim();
  cerrarVistaArchivo();
  enviando = true; actualizarControles();
  try {
    const blob = await reducirImagen(f);
    const fd = new FormData();
    fd.append("numero", actual);
    fd.append("texto", caption);
    fd.append("archivo", blob, f.type.startsWith("image/") ? "foto.jpg" : (f.name || "archivo.pdf"));
    const r = await api("/api/enviar_archivo", { method: "POST", body: fd });
    if (r.ok && r.data && r.data.ok) { if (usaCuadro) $("texto").value = ""; }
    else { toast("No se pudo enviar el archivo: " + ((r.data && r.data.error) || "error desconocido"), true); }
  } catch (e) { if (e.message !== "sin sesión") toast("Error de conexión al enviar el archivo.", true); }
  enviando = false; actualizarControles();
  cargarChat(true).catch(() => {}); cargarLista().catch(() => {});
}
async function guardarNombre() {
  if (!actual) return;
  const r = await api("/api/guardar_nombre", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ numero: actual, nombre: $("inputNombre").value.trim() })
  });
  if (r.ok) { toast("Nombre guardado"); cargarChat(false).catch(() => {}); cargarLista().catch(() => {}); }
  else { toast("No se pudo guardar el nombre.", true); }
}
async function devolver() {
  if (!actual) return;
  await api("/api/devolver_bot", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ numero: actual })
  });
  cargarChat(false).catch(() => {}); cargarLista().catch(() => {});
}
$("enviar").addEventListener("click", enviar);
$("inputArchivo").addEventListener("change", prepararArchivo);
$("guardarNombre").addEventListener("click", guardarNombre);
$("inputNombre").addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); guardarNombre(); } });
$("devolver").addEventListener("click", devolver);
/* ---------- mandar un producto del catálogo desde el chat ---------- */
let prodDatos = [];
function pintarProdSel() {
  const caja = $("prodLista");
  vaciar(caja);
  const q = normalizarJs($("prodBuscar").value);
  const lista = prodDatos.filter(p => !q || normalizarJs(p.nombre + " " + p.categoria + " " + p.palabras).includes(q));
  if (!lista.length) caja.appendChild(el("p", "suave", prodDatos.length ? "No hay productos con ese nombre." : "El catálogo está vacío."));
  lista.slice(0, 60).forEach(p => {
    const fila = el("div", "prodsel" + (p.activo ? "" : " pausado"));
    if (p.foto) {
      const im = el("img", "miniatura"); im.src = p.foto; im.alt = ""; im.title = "Ampliar";
      im.addEventListener("click", () => abrirVisor(p.fotos.map(f => f.url), 0, p.nombre));
      fila.appendChild(im);
    } else fila.appendChild(el("div", "miniatura", "—"));
    const info = el("div", "info");
    info.appendChild(el("b", "", p.nombre));
    const sub = el("div", "suave", (p.categoria || "") + (p.activo ? "" : " · ⏸ pausado"));
    info.appendChild(sub);
    fila.appendChild(info);
    const b = el("button", "sec mini", "Enviar");
    b.addEventListener("click", async () => {
      if (!actual || enviando) return;
      if (!p.activo && !confirm(p.nombre + " está pausado (no lo tenemos). ¿Mandarlo igual?")) return;
      enviando = true; actualizarControles(); b.disabled = true;
      try {
        const r = await api("/api/enviar_producto", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ numero: actual, clave: p.clave, extra: $("prodExtra").value.trim() }) });
        if (r.ok && r.data && r.data.ok) { toast("Enviado: " + p.nombre); $("prodExtra").value = ""; }
        else toast("No se pudo enviar: " + ((r.data && r.data.error) || "error"), true);
      } catch (e) { if (e.message !== "sin sesión") toast("Error de conexión.", true); }
      enviando = false; actualizarControles(); b.disabled = false;
      cargarChat(true).catch(() => {}); cargarLista().catch(() => {});
    });
    fila.appendChild(b);
    caja.appendChild(fila);
  });
}
$("btnProd").addEventListener("click", async () => {
  const abrir = $("selProd").classList.contains("oculto");
  $("selProd").classList.toggle("oculto", !abrir);
  if (!abrir) return;
  $("emojis").classList.add("oculto");
  const r = await api("/api/catalogo");
  if (r.ok && Array.isArray(r.data)) { prodDatos = r.data; pintarProdSel(); $("prodBuscar").focus(); }
  else toast("No se pudo cargar el catálogo.", true);
});
$("prodBuscar").addEventListener("input", pintarProdSel);
$("btnBorrarChat").addEventListener("click", async () => {
  if (!actual) return;
  if (!confirm("¿Borrar TODA esta conversación del panel?\n\nSe borran los mensajes y los pedidos de este cliente. No se puede deshacer. El cliente no se entera; si vuelve a escribir, empieza un chat nuevo.")) return;
  const num = actual;
  const rr = await api("/api/conversaciones/borrar", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ numero: num }) });
  if (!(rr.ok && rr.data && rr.data.ok)) { toast((rr.data && rr.data.error) || "No se pudo borrar", true); return; }
  actual = null; pintados = new Map(); previo = null;
  $("panelChat").classList.add("oculto"); $("vacio").classList.remove("oculto"); $("main").classList.remove("abierto");
  toast("Conversación borrada");
  cargarLista().catch(() => {});
});
$("btnAceptar").addEventListener("click", async () => {
  if (!actual) return;
  const r = await api("/api/aceptar", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ numero: actual }) });
  if (!(r.ok && r.data && r.data.ok)) { toast("No se pudo aceptar", true); return; }
  toast("Listo, ahora la atendés vos. El bot se calla.");
  await cargarChat(false).catch(() => {}); cargarLista().catch(() => {});
});
$("btnExcel").addEventListener("click", () => { if (actual) window.location.href = "/api/pedidos/" + actual + "/excel"; });
const EMOJIS = "😀 😃 😄 😁 😊 🙂 😉 😍 🤗 😎 🤝 🙌 👍 👌 👏 🙏 💪 ✅ ❌ ⚠️ ⭐ 🔥 ❤️ 💙 🎉 😅 😂 🤔 😢 🙁 😮 👋 👉 👇 📍 🕒 📞 📦 🧱 🛠️ 🔧 🔨 🪛 🪚 🧰 🔩 🚚 💳 💵 🏠".split(" ");
EMOJIS.forEach(e => {
  const b = el("button", "", e); b.type = "button";
  b.addEventListener("click", () => {
    const ta = $("texto"), a = ta.selectionStart ?? ta.value.length, z = ta.selectionEnd ?? a;
    ta.value = ta.value.slice(0, a) + e + ta.value.slice(z);
    ta.focus(); ta.selectionStart = ta.selectionEnd = a + e.length;
  });
  $("emojis").appendChild(b);
});
$("btnEmoji").addEventListener("click", () => { $("emojis").classList.toggle("oculto"); $("selProd").classList.add("oculto"); });
$("texto").addEventListener("keydown", e => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); enviar(); } });
$("atras").addEventListener("click", () => {
  actual = null;
  $("main").classList.remove("abierto");
  $("panelChat").classList.add("oculto");
  $("vacio").classList.remove("oculto");
  pintarLista();
});

/* ---------- reporte semanal ---------- */
function bloqueLista(cuerpo, titulo, filas, vacio) {
  cuerpo.appendChild(el("h3", "", titulo));
  if (!filas.length) { cuerpo.appendChild(el("p", "suave", vacio)); return; }
  const ul = el("ul");
  filas.forEach(f => ul.appendChild(el("li", "", f.texto + " — " + f.n)));
  cuerpo.appendChild(ul);
}
async function verReporte() {
  const cuerpo = $("reporteCuerpo");
  vaciar(cuerpo);
  const r = await api("/api/reporte?dias=7");
  if (!r.ok || !r.data) { cuerpo.appendChild(el("p", "", "No se pudo cargar el reporte.")); }
  else {
    const d = r.data;
    cuerpo.appendChild(el("h2", "", "📊 Últimos " + d.dias + " días"));
    const cifras = el("div", "cifras");
    [["Clientes nuevos", d.conversaciones_nuevas], ["Mensajes recibidos", d.mensajes_clientes], ["Derivados a vendedor", d.derivaciones]].forEach(([t, n]) => {
      const c = el("div", "cifra"); c.appendChild(el("b", "", String(n))); c.appendChild(document.createTextNode(t)); cifras.appendChild(c);
    });
    cuerpo.appendChild(cifras);
    bloqueLista(cuerpo, "Por qué se derivó a un vendedor", d.motivos, "Todavía no hubo derivaciones.");
    bloqueLista(cuerpo, "Productos más consultados", d.productos, "Todavía no consultaron productos del catálogo.");
    bloqueLista(cuerpo, "Lo que el bot no entendió (ideas para agregar)", d.sin_entender, "Nada por ahora.");
    bloqueLista(cuerpo, "Mensajes de clientes por día", d.por_dia, "Sin datos.");
  }
  $("modal").classList.remove("oculto");
}
$("btnReporte").addEventListener("click", () => { verReporte().catch(() => {}); });
$("cerrarModal").addEventListener("click", () => $("modal").classList.add("oculto"));
$("modal").addEventListener("click", e => { if (e.target === $("modal")) $("modal").classList.add("oculto"); });
document.addEventListener("keydown", e => { if (e.key === "Escape") { $("modal").classList.add("oculto"); $("modalCat").classList.add("oculto"); $("modalAj").classList.add("oculto"); } });

/* ---------- catálogo ---------- */
let fotosEd = [], quitarEd = new Set();
function pintarFotosEd() {
  const caja = $("catFotos");
  vaciar(caja);
  fotosEd.forEach((f, i) => {
    if (quitarEd.has(f.nombre)) return;
    const d = el("div", "fotoed");
    const im = el("img"); im.src = f.url; im.alt = ""; im.title = "Ampliar";
    im.addEventListener("click", () => {
      const vis = fotosEd.filter(g => !quitarEd.has(g.nombre));
      abrirVisor(vis.map(g => g.url), vis.indexOf(f), $("catNombre").value);
    });
    const x = el("button", "", "✕"); x.type = "button"; x.title = "Quitar esta foto";
    x.addEventListener("click", () => { quitarEd.add(f.nombre); pintarFotosEd(); });
    d.appendChild(im);
    if (f.propia !== false) d.appendChild(x);
    if (i === 0) d.appendChild(el("div", "princ", "principal"));
    caja.appendChild(d);
  });
}
function limpiarFormCat() {
  $("catNombre").value = ""; $("catPalabras").value = ""; $("catTexto").value = ""; $("catFoto").value = ""; $("catCategoria").value = "";
  $("catTitulo").textContent = "Agregar producto";
  fotosEd = []; quitarEd = new Set(); pintarFotosEd();
}
let catDatos = [];
function pintarCatalogo() {
  const caja = $("catLista");
  vaciar(caja);
  const q = normalizarJs($("catBuscar").value), filtro = $("catFiltro").value;
  const lista = catDatos.filter(p => {
    if (filtro === "__pausados") { if (p.activo) return false; }
    else if (filtro === "__sin") { if (p.categoria) return false; }
    else if (filtro && p.categoria !== filtro) return false;
    return !q || normalizarJs(p.nombre + " " + p.categoria + " " + p.palabras).includes(q);
  });
  $("catResumen").textContent = lista.length === catDatos.length
    ? catDatos.length + " productos" : lista.length + " de " + catDatos.length + " productos";
  if (!lista.length) caja.appendChild(el("p", "suave", catDatos.length ? "No hay productos con ese filtro." : "Todavía no hay productos."));
  lista.forEach(p => {
    const fila = el("div", "prodcat" + (p.activo ? "" : " pausado"));
    if (p.foto) {
      const im = el("img", "miniatura"); im.src = p.foto; im.alt = ""; im.title = "Ampliar";
      im.addEventListener("click", () => abrirVisor(p.fotos.map(f => f.url), 0, p.nombre));
      fila.appendChild(im);
    } else fila.appendChild(el("div", "miniatura", "—"));
    const info = el("div", "info");
    info.appendChild(el("b", "", p.nombre));
    const sub = el("div", "suave");
    if (p.categoria) sub.appendChild(el("span", "etqcat", p.categoria));
    if (!p.activo) sub.appendChild(el("span", "etqpausa", "⏸ Pausado: no lo ofrece el bot"));
    if (!p.categoria && p.activo) sub.appendChild(document.createTextNode(p.fuente === "panel" ? "Sin categoría" : "Sin categoría · viene de GitHub"));
    info.appendChild(sub);
    fila.appendChild(info);
    const ed = el("button", "sec mini", "Editar");
    ed.addEventListener("click", () => {
      $("catNombre").value = p.nombre; $("catPalabras").value = p.palabras; $("catTexto").value = p.texto;
      $("catCategoria").value = p.categoria || "";
      $("catTitulo").textContent = "Editando: " + p.nombre + " (podés sumar o quitar fotos)";
      fotosEd = p.fotos || []; quitarEd = new Set(); pintarFotosEd();
      $("catNombre").focus();
    });
    const pa = el("button", "sec mini", p.activo ? "Pausar" : "Activar");
    pa.title = p.activo ? "No lo tenemos por ahora: el bot deja de ofrecerlo (no se borra)" : "Volver a ofrecerlo";
    pa.addEventListener("click", async () => {
      const rr = await api("/api/catalogo/activo", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ clave: p.clave, activo: !p.activo }) });
      if (!(rr.ok && rr.data && rr.data.ok)) toast((rr.data && rr.data.error) || "No se pudo cambiar", true);
      cargarCatalogo().catch(() => {});
    });
    const bo = el("button", "sec mini", "Borrar");
    bo.addEventListener("click", async () => {
      if (!confirm("¿Borrar " + p.nombre + " del catálogo? (Si solo no tenés stock, usá Pausar.)")) return;
      const rr = await api("/api/catalogo/borrar", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ clave: p.clave }) });
      if (!(rr.ok && rr.data && rr.data.ok)) toast((rr.data && rr.data.error) || "No se pudo borrar", true);
      cargarCatalogo().catch(() => {});
    });
    fila.appendChild(ed); fila.appendChild(pa); fila.appendChild(bo);
    caja.appendChild(fila);
  });
}
function normalizarJs(t) { return (t || "").toLowerCase().normalize("NFD").replace(/[\u0300-\u036f]/g, ""); }
async function cargarCatalogo() {
  const r = await api("/api/catalogo");
  if (!r.ok || !Array.isArray(r.data)) { vaciar($("catLista")); $("catLista").appendChild(el("p", "suave", "No se pudo cargar el catálogo.")); return; }
  catDatos = r.data;
  const cats = [...new Set(catDatos.map(p => p.categoria).filter(Boolean))].sort((a, b) => a.localeCompare(b));
  const actual = $("catFiltro").value;
  vaciar($("catFiltro")); vaciar($("catCategorias"));
  [["", "Todas las categorías"], ...cats.map(c => [c, c]), ["__sin", "Sin categoría"], ["__pausados", "⏸ Pausados"]].forEach(([v, t]) => {
    const o = el("option", "", t); o.value = v; $("catFiltro").appendChild(o);
  });
  cats.forEach(c => { const o = el("option"); o.value = c; $("catCategorias").appendChild(o); });
  $("catFiltro").value = [...$("catFiltro").options].some(o => o.value === actual) ? actual : "";
  pintarCatalogo();
}
$("catBuscar").addEventListener("input", pintarCatalogo);
$("catFiltro").addEventListener("change", pintarCatalogo);
async function guardarProducto() {
  const nombre = $("catNombre").value.trim();
  if (!nombre) { toast("Poné el nombre del producto", true); return; }
  $("catGuardar").disabled = true;
  try {
    const fd = new FormData();
    fd.append("nombre", nombre);
    fd.append("palabras", $("catPalabras").value.trim());
    fd.append("categoria", $("catCategoria").value.trim());
    fd.append("texto", $("catTexto").value.trim());
    const archivos = Array.from($("catFoto").files);
    for (const f of archivos) fd.append("fotos", await reducirImagen(f), "foto.jpg");
    fd.append("quitar", JSON.stringify(Array.from(quitarEd)));
    const r = await api("/api/catalogo", { method: "POST", body: fd });
    if (r.ok && r.data && r.data.ok) { toast("Listo: el bot ya reconoce \"" + nombre + "\""); limpiarFormCat(); await cargarCatalogo(); }
    else toast("No se pudo guardar: " + ((r.data && r.data.error) || "error desconocido"), true);
  } catch (e) { if (e.message !== "sin sesión") toast("Error de conexión.", true); }
  $("catGuardar").disabled = false;
}
$("btnCatalogo").addEventListener("click", () => { $("modalCat").classList.remove("oculto"); cargarCatalogo().catch(() => {}); });
$("cerrarCat").addEventListener("click", () => $("modalCat").classList.add("oculto"));
$("catGuardar").addEventListener("click", guardarProducto);

/* ---------- ajustes, equipo y copia (solo administrador) ---------- */
const DIAS_CORTOS = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"];
let turnosEd = [];
function campoTexto(clase, valor, ph, max, tipo) {
  const i = el("input", clase); i.type = tipo || "text"; i.value = valor || ""; i.placeholder = ph || ""; i.maxLength = max || 100;
  return i;
}
function pintarTurnos() {
  const caja = $("ajTurnos"); vaciar(caja);
  turnosEd.forEach((t, idx) => {
    const fila = el("div", "turno");
    const nom = campoTexto("", t.nombre, "Nombre (ej: Lunes a Viernes)", 40);
    nom.addEventListener("input", () => { t.nombre = nom.value; });
    fila.appendChild(nom);
    const dias = el("div", "dias");
    DIAS_CORTOS.forEach((d, n) => {
      const l = el("label"); const c = el("input"); c.type = "checkbox"; c.checked = t.dias.includes(n);
      c.addEventListener("change", () => { t.dias = t.dias.filter(x => x !== n); if (c.checked) t.dias.push(n); });
      l.appendChild(c); l.appendChild(document.createTextNode(d)); dias.appendChild(l);
    });
    fila.appendChild(dias);
    const horas = el("div", "horas");
    const d1 = campoTexto("", t.desde, "", 5, "time"); d1.addEventListener("input", () => { t.desde = d1.value; });
    const h1 = campoTexto("", t.hasta, "", 5, "time"); h1.addEventListener("input", () => { t.hasta = h1.value; });
    horas.appendChild(document.createTextNode("Abre ")); horas.appendChild(d1);
    horas.appendChild(document.createTextNode(" cierra ")); horas.appendChild(h1);
    const q = el("button", "sec mini", "Quitar");
    q.addEventListener("click", () => { turnosEd.splice(idx, 1); pintarTurnos(); });
    horas.appendChild(q);
    fila.appendChild(horas);
    caja.appendChild(fila);
  });
}
function fechaLinda(iso) { const p = iso.split("-"); return p.length === 3 ? p[2] + "/" + p[1] + "/" + p[0] : iso; }
async function cargarAjustes() {
  const r = await api("/api/ajustes");
  if (!r.ok || !r.data) { toast("No se pudieron cargar los ajustes.", true); return; }
  const a = r.data;
  $("ajNombre").value = a.nombre || ""; $("ajDireccion").value = a.direccion || ""; $("ajPago").value = a.medios_pago || "";
  $("ajEnvios").value = a.envios || ""; $("ajCerrado").value = a.cerrado || ""; $("ajSaludo").value = a.saludo || "";
  $("ajFuera").value = a.fuera_horario || ""; $("ajResena").value = a.link_resena || ""; $("ajRapidas").value = (a.rapidas || []).join("\n");
  $("ajFeriados").value = (a.feriados || []).map(fechaLinda).join("\n");
  turnosEd = (a.turnos || []).map(t => ({ nombre: t.nombre, dias: t.dias.slice(), desde: t.desde, hasta: t.hasta }));
  pintarTurnos();
}
async function guardarAjustes() {
  $("ajGuardar").disabled = true;
  try {
    const r = await api("/api/ajustes", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        nombre: $("ajNombre").value, direccion: $("ajDireccion").value, medios_pago: $("ajPago").value,
        envios: $("ajEnvios").value, cerrado: $("ajCerrado").value, saludo: $("ajSaludo").value,
        fuera_horario: $("ajFuera").value, link_resena: $("ajResena").value, rapidas: $("ajRapidas").value, feriados: $("ajFeriados").value,
        turnos: turnosEd
      })
    });
    if (r.ok && r.data && r.data.ok) { toast("Guardado. El bot ya usa los datos nuevos."); await cargarAjustes(); refrescarRapidas().catch(() => {}); }
    else toast((r.data && r.data.error) || "No se pudo guardar.", true);
  } catch (e) { if (e.message !== "sin sesión") toast("Error de conexión.", true); }
  $("ajGuardar").disabled = false;
}
async function cargarUsuarios() {
  const caja = $("ajUsuarios"); vaciar(caja);
  const r = await api("/api/usuarios");
  if (!r.ok || !Array.isArray(r.data)) return;
  if (!r.data.length) caja.appendChild(el("p", "suave", "Todavía no hay vendedores cargados."));
  r.data.forEach(u => {
    const f = el("div", "usr");
    const info = el("div", "info");
    info.appendChild(el("b", "", u.nombre + " (" + u.usuario + ")"));
    info.appendChild(el("div", "suave", (u.rol === "admin" ? "Administrador" : "Vendedor") + (u.activo ? "" : " · desactivado")));
    f.appendChild(info);
    const cl = el("button", "sec mini", "Cambiar clave");
    cl.addEventListener("click", async () => {
      const nueva = prompt("Clave nueva para " + u.nombre + " (mínimo 6 caracteres):");
      if (!nueva) return;
      const rr = await api("/api/usuarios/" + encodeURIComponent(u.usuario) + "/clave", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ clave: nueva }) });
      toast(rr.ok && rr.data && rr.data.ok ? "Clave cambiada." : ((rr.data && rr.data.error) || "No se pudo cambiar."), !(rr.ok && rr.data && rr.data.ok));
    });
    const ac = el("button", "sec mini", u.activo ? "Desactivar" : "Activar");
    ac.addEventListener("click", async () => {
      await api("/api/usuarios/" + encodeURIComponent(u.usuario) + "/activo", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ activo: !u.activo }) });
      cargarUsuarios().catch(() => {});
    });
    f.appendChild(cl); f.appendChild(ac);
    caja.appendChild(f);
  });
}
async function crearUsuario() {
  const r = await api("/api/usuarios", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ usuario: $("usrUsuario").value, nombre: $("usrNombre").value, clave: $("usrClave").value, rol: $("usrRol").value })
  });
  if (r.ok && r.data && r.data.ok) {
    toast("Usuario creado."); $("usrUsuario").value = ""; $("usrNombre").value = ""; $("usrClave").value = "";
    cargarUsuarios().catch(() => {});
  } else toast((r.data && r.data.error) || "No se pudo crear el usuario.", true);
}
$("btnAjustes").addEventListener("click", () => { $("modalAj").classList.remove("oculto"); cargarAjustes().catch(() => {}); cargarUsuarios().catch(() => {}); });
$("cerrarAj").addEventListener("click", () => $("modalAj").classList.add("oculto"));
$("ajAgregarTurno").addEventListener("click", () => { turnosEd.push({ nombre: "", dias: [], desde: "09:00", hasta: "13:00" }); pintarTurnos(); });
$("ajGuardar").addEventListener("click", guardarAjustes);
$("usrCrear").addEventListener("click", () => { crearUsuario().catch(() => {}); });
$("btnBackup").addEventListener("click", () => { window.location.href = "/api/backup"; });

/* ---------- mensajes rápidos (se vuelven a cargar al guardar los ajustes, así el link de calificación se actualiza) ---------- */
function pintarRapidas(cfg) {
  const caja = $("rapidas");
  vaciar(caja);
  const frases = [cfg.resena, ...(cfg.rapidas || [])].filter(Boolean);
  frases.forEach((t, i) => {
    const b = el("button", "chip", i === 0 && cfg.resena ? "⭐ Pedir calificación" : (t.length > 30 ? t.slice(0, 30) + "…" : t));
    b.title = t;
    b.addEventListener("click", () => {
      const ta = $("texto");
      ta.value = (ta.value ? ta.value + " " : "") + t;
      ta.focus();
    });
    caja.appendChild(b);
  });
  caja.classList.toggle("oculto", !caja.children.length);
}
async function refrescarRapidas() {
  const r = await api("/api/config");
  if (r.ok && r.data) pintarRapidas(r.data);
}


/* ---------- fondo del chat ---------- */
const FONDOS = [
  ["Original", "#efeae2"], ["Verde suave", "#d9f0e3"], ["Celeste", "#dbeafe"], ["Rosa", "#fde4ec"],
  ["Gris", "#e5e7eb"], ["Arena", "#f5e6c8"], ["Blanco", "#ffffff"], ["Oscuro", "#0b141a"]
];
function aplicarFondo(f) {
  const m = $("msgs");
  m.style.backgroundImage = "none";
  m.style.backgroundColor = "#efeae2";
  if (f && f.tipo === "color") m.style.backgroundColor = f.v;
  else if (f && f.tipo === "img" && /^data:image\/(jpeg|png);base64,/.test(f.v)) { m.style.backgroundImage = "url(" + f.v + ")"; }
  document.querySelectorAll(".fondo-op").forEach(b => b.classList.toggle("sel", !!f && f.tipo === "color" && b.dataset.v === f.v));
}
function leerFondo() { try { return JSON.parse(localStorage.getItem("fondo") || "null"); } catch (e) { return null; } }
function guardarFondo(f) {
  try { if (f) localStorage.setItem("fondo", JSON.stringify(f)); else localStorage.removeItem("fondo"); return true; }
  catch (e) { toast("Este navegador no deja guardar el fondo (queda hasta que cierres la página).", true); return false; }
}
FONDOS.forEach(([nombre, color]) => {
  const b = el("button", "fondo-op"); b.type = "button"; b.title = nombre; b.dataset.v = color;
  b.style.backgroundColor = color;
  b.addEventListener("click", () => { const f = { tipo: "color", v: color }; aplicarFondo(f); guardarFondo(f); });
  $("fondoOpciones").appendChild(b);
});
$("btnFondo").addEventListener("click", () => { $("modalFondo").classList.remove("oculto"); aplicarFondo(leerFondo()); });
$("fondoCerrar").addEventListener("click", () => $("modalFondo").classList.add("oculto"));
$("fondoQuitar").addEventListener("click", () => { guardarFondo(null); aplicarFondo(null); });
$("fondoArchivo").addEventListener("change", ev => {
  const arch = ev.target.files && ev.target.files[0];
  ev.target.value = "";
  if (!arch) return;
  const url = URL.createObjectURL(arch);
  const img = new Image();
  img.onload = () => {
    const k = Math.min(1, 1280 / Math.max(img.width, img.height));
    const cv = document.createElement("canvas");
    cv.width = Math.round(img.width * k); cv.height = Math.round(img.height * k);
    cv.getContext("2d").drawImage(img, 0, 0, cv.width, cv.height);
    URL.revokeObjectURL(url);
    const f = { tipo: "img", v: cv.toDataURL("image/jpeg", 0.7) };
    aplicarFondo(f); guardarFondo(f);
  };
  img.onerror = () => { URL.revokeObjectURL(url); toast("No pude leer esa imagen.", true); };
  img.src = url;
});
aplicarFondo(leerFondo());

/* ---------- página web (solo administrador) ---------- */
function pintarPortada(url) {
  const im = $("webPortadaImg");
  if (url) { im.src = url + "?v=" + Date.now(); im.classList.remove("oculto"); $("webPortadaQuitar").classList.remove("oculto"); }
  else { im.removeAttribute("src"); im.classList.add("oculto"); $("webPortadaQuitar").classList.add("oculto"); }
}
async function cargarWeb() {
  const r = await api("/api/web");
  if (!r.ok || !r.data) return;
  const d = r.data;
  $("webActiva").checked = !!d.web_activa; $("webWhats").value = d.web_whatsapp || "";
  $("webTitular").value = d.web_titular || ""; $("webBajada").value = d.web_bajada || ""; $("webDir").value = d.web_direccion || "";
  $("webAviso").value = d.web_aviso || "";
  pintarPortada(d.portada_url); pintarLogo(d.logo_url);
  const rc = await api("/api/catalogo");
  productosWeb = (rc.ok && Array.isArray(rc.data)) ? rc.data.filter(p => p.activo) : [];
  ofertasEd = (d.ofertas || []).map(o => ({ t: o.t || "", x: o.x || "", b: o.b || "", i: o.i || "", iurl: o.iurl || "", p: o.p || "", h: o.h || "", a: o.a !== false }));
  pintarOfertas();
}
$("btnWeb").addEventListener("click", () => { $("modalWeb").classList.remove("oculto"); cargarWeb().catch(() => {}); });
$("webCerrar").addEventListener("click", () => $("modalWeb").classList.add("oculto"));
$("webVer").addEventListener("click", () => window.open("/web", "_blank", "noopener"));
$("webGuardar").addEventListener("click", async () => {
  const r = await api("/api/web", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({
    web_activa: $("webActiva").checked, web_whatsapp: $("webWhats").value, web_titular: $("webTitular").value,
    web_bajada: $("webBajada").value, web_direccion: $("webDir").value, web_aviso: $("webAviso").value }) });
  if (r.ok && r.data && r.data.ok) toast("Página guardada ✅"); else toast((r.data && r.data.error) || "No se pudo guardar.", true);
});
$("webPortadaArchivo").addEventListener("change", ev => {
  const arch = ev.target.files && ev.target.files[0];
  ev.target.value = "";
  if (!arch) return;
  const url = URL.createObjectURL(arch);
  const img = new Image();
  img.onload = () => {
    const k = Math.min(1, 1600 / Math.max(img.width, img.height));
    const cv = document.createElement("canvas");
    cv.width = Math.round(img.width * k); cv.height = Math.round(img.height * k);
    cv.getContext("2d").drawImage(img, 0, 0, cv.width, cv.height);
    URL.revokeObjectURL(url);
    cv.toBlob(async blob => {
      if (!blob) { toast("No pude preparar la foto.", true); return; }
      const fd = new FormData(); fd.append("foto", blob, "portada.jpg");
      const r = await api("/api/web/portada", { method: "POST", body: fd });
      if (r.ok && r.data && r.data.ok) { pintarPortada(r.data.url); toast("Portada guardada ✅"); }
      else toast((r.data && r.data.error) || "No se pudo guardar la foto.", true);
    }, "image/jpeg", 0.85);
  };
  img.onerror = () => { URL.revokeObjectURL(url); toast("No pude leer esa imagen.", true); };
  img.src = url;
});
let ofertasEd = [], productosWeb = [];
function pintarLogo(url) {
  const im = $("webLogoImg");
  if (url) { im.src = url + "?v=" + Date.now(); im.classList.remove("oculto"); $("webLogoQuitar").classList.remove("oculto"); }
  else { im.removeAttribute("src"); im.classList.add("oculto"); $("webLogoQuitar").classList.add("oculto"); }
}
function prepararImagenWeb(arch, maxLado, tipoSalida) {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(arch), img = new Image();
    img.onload = () => {
      const k = Math.min(1, maxLado / Math.max(img.width, img.height));
      const cv = document.createElement("canvas");
      cv.width = Math.round(img.width * k); cv.height = Math.round(img.height * k);
      cv.getContext("2d").drawImage(img, 0, 0, cv.width, cv.height);
      URL.revokeObjectURL(url);
      cv.toBlob(b => b ? resolve(b) : reject(new Error("blob")), tipoSalida, 0.88);
    };
    img.onerror = () => { URL.revokeObjectURL(url); reject(new Error("img")); };
    img.src = url;
  });
}
async function subirImagenWeb(arch, tipo) {
  const png = arch.type === "image/png";
  const blob = await prepararImagenWeb(arch, tipo === "logo" ? 700 : 1600, png && tipo === "logo" ? "image/png" : "image/jpeg");
  const fd = new FormData(); fd.append("foto", blob, png && tipo === "logo" ? "a.png" : "a.jpg"); fd.append("tipo", tipo);
  return api("/api/web/imagen", { method: "POST", body: fd });
}
$("webLogoArchivo").addEventListener("change", async ev => {
  const arch = ev.target.files && ev.target.files[0]; ev.target.value = ""; if (!arch) return;
  try {
    const r = await subirImagenWeb(arch, "logo");
    if (r.ok && r.data && r.data.ok) { pintarLogo(r.data.url); toast("Logo guardado ✅"); } else toast((r.data && r.data.error) || "No se pudo guardar el logo.", true);
  } catch (e) { toast("No pude leer esa imagen.", true); }
});
$("webLogoQuitar").addEventListener("click", async () => {
  const fd = new FormData(); fd.append("tipo", "logo"); fd.append("quitar", "1");
  const r = await api("/api/web/imagen", { method: "POST", body: fd });
  if (r.ok) { pintarLogo(""); toast("Logo quitado."); } else toast("No se pudo quitar.", true);
});
function campoOferta(rotulo, valor, max, alCambiar, tipo) {
  const wrap = document.createElement("div"); wrap.className = "campo";
  const lb = document.createElement("label"); lb.textContent = rotulo;
  const inp = document.createElement("input"); inp.type = tipo || "text"; inp.value = valor; if (max) inp.maxLength = max;
  inp.addEventListener("input", () => alCambiar(inp.value));
  wrap.appendChild(lb); wrap.appendChild(inp); return wrap;
}
function pintarOfertas() {
  const cont = $("webOfertas"); cont.textContent = "";
  if (!ofertasEd.length) cont.appendChild(el("p", "suave", "Todavía no cargaste ofertas: la página muestra el título grande con la portada."));
  ofertasEd.forEach((o, n) => {
    const caja = el("div", "ofertaed");
    const fila0 = el("div", "fila");
    const chk = document.createElement("label"); chk.className = "chk";
    const cb = document.createElement("input"); cb.type = "checkbox"; cb.checked = o.a; cb.addEventListener("change", () => { o.a = cb.checked; });
    chk.appendChild(cb); chk.appendChild(document.createTextNode(" Oferta " + (n + 1) + " activa"));
    fila0.appendChild(chk);
    [["↑", -1], ["↓", 1]].forEach(([t, d]) => {
      const b = el("button", "sec", t); b.type = "button"; b.disabled = n + d < 0 || n + d >= ofertasEd.length;
      b.addEventListener("click", () => { ofertasEd.splice(n + d, 0, ofertasEd.splice(n, 1)[0]); pintarOfertas(); });
      fila0.appendChild(b);
    });
    const del = el("button", "sec", "🗑 Quitar"); del.type = "button";
    del.addEventListener("click", () => { ofertasEd.splice(n, 1); pintarOfertas(); });
    fila0.appendChild(del); caja.appendChild(fila0);
    caja.appendChild(campoOferta("Título (ej: Pintura al látex 20 L)", o.t, 60, v => { o.t = v; }));
    caja.appendChild(campoOferta("Texto corto", o.x, 160, v => { o.x = v; }));
    caja.appendChild(campoOferta("Texto del botón (vacío = Lo quiero)", o.b, 24, v => { o.b = v; }));
    const wp = document.createElement("div"); wp.className = "campo";
    const lp = document.createElement("label"); lp.textContent = "Producto del catálogo que suma el botón (opcional)";
    const sel = document.createElement("select");
    const op0 = document.createElement("option"); op0.value = ""; op0.textContent = "— Ninguno —"; sel.appendChild(op0);
    productosWeb.forEach(p => { const op = document.createElement("option"); op.value = p.clave; op.textContent = p.nombre; if (p.clave === o.p) op.selected = true; sel.appendChild(op); });
    sel.addEventListener("change", () => { o.p = sel.value; });
    wp.appendChild(lp); wp.appendChild(sel); caja.appendChild(wp);
    caja.appendChild(campoOferta("Se muestra hasta el día (opcional)", o.h, 10, v => { o.h = v; }, "date"));
    if (o.iurl) { const im = document.createElement("img"); im.className = "portadaprev"; im.alt = "Imagen de la oferta"; im.src = o.iurl; caja.appendChild(im); }
    const fila = el("div", "fila");
    const lab = document.createElement("label"); lab.className = "btnarchivo"; lab.textContent = o.iurl ? "🖼 Cambiar imagen" : "🖼 Elegir imagen";
    const fi = document.createElement("input"); fi.type = "file"; fi.accept = "image/png,image/jpeg"; fi.className = "oculto";
    fi.addEventListener("change", async () => {
      const arch = fi.files && fi.files[0]; if (!arch) return;
      try {
        const r = await subirImagenWeb(arch, "oferta");
        if (r.ok && r.data && r.data.ok) { o.i = r.data.nombre; o.iurl = r.data.previa; pintarOfertas(); } else toast((r.data && r.data.error) || "No se pudo subir la imagen.", true);
      } catch (e) { toast("No pude leer esa imagen.", true); }
    });
    lab.appendChild(fi); fila.appendChild(lab);
    if (o.iurl) { const q = el("button", "sec", "Quitar imagen"); q.type = "button"; q.addEventListener("click", () => { o.i = ""; o.iurl = ""; pintarOfertas(); }); fila.appendChild(q); }
    caja.appendChild(fila); cont.appendChild(caja);
  });
  $("webOfertaNueva").disabled = ofertasEd.length >= 6;
}
$("webOfertaNueva").addEventListener("click", () => { if (ofertasEd.length < 6) { ofertasEd.push({ t: "", x: "", b: "", i: "", iurl: "", p: "", h: "", a: true }); pintarOfertas(); } });
$("webOfertasGuardar").addEventListener("click", async () => {
  const r = await api("/api/web/ofertas", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ofertas: ofertasEd }) });
  if (r.ok && r.data && r.data.ok) { ofertasEd = r.data.ofertas; pintarOfertas(); toast("Ofertas guardadas ✅"); }
  else toast((r.data && r.data.error) || "No se pudieron guardar las ofertas.", true);
});
$("webPortadaQuitar").addEventListener("click", async () => {
  const fd = new FormData(); fd.append("quitar", "1");
  const r = await api("/api/web/portada", { method: "POST", body: fd });
  if (r.ok) { pintarPortada(""); toast("Portada quitada."); } else toast("No se pudo quitar.", true);
});

/* ---------- arranque ---------- */
api("/api/config").then(r => {
  if (!r.ok || !r.data) return;
  $("quienSoy").textContent = "👤 " + (r.data.nombre || "");
  if (r.data.rol === "admin") { esAdmin = true; $("btnAjustes").classList.remove("oculto"); $("btnWeb").classList.remove("oculto"); $("btnBorrarChat").classList.remove("oculto"); }
  $("modoDb").textContent = r.data.db === "supabase" ? "🟢 Datos guardados en Supabase" : "⚠️ Base temporal: se borra al reiniciar";
  pintarRapidas(r.data);
}).catch(() => {});
cargarLista().catch(() => {});
setInterval(() => { cargarLista().catch(() => {}); cargarChat(false).catch(() => {}); }, 4000);
})();
</script>
</body></html>"""


@app.route("/panel", strict_slashes=False)
def panel():
    if not session.get("ok"):
        return pagina_login(), 200
    nonce = secrets.token_urlsafe(16)
    resp = app.response_class(PANEL_HTML.replace("__NONCE__", nonce), mimetype="text/html")
    resp.headers["Content-Security-Policy"] = (
        f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
        "img-src 'self' blob: data:; media-src 'self'; connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    )
    return resp


# =====================================================================
# 12) PÁGINA WEB: diseño (HTML) y tipografías. No hace falta tocar esto.
# =====================================================================
WEB_HTML = r"""<!DOCTYPE html>
<html lang="es-AR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITULO__</title>
<meta name="description" content="__DESC__">
<style nonce="__NONCE__">
@font-face{font-family:"Bricolage";src:url(/web/f/brico.woff2) format("woff2");font-weight:200 800;font-display:swap}
@font-face{font-family:"Figtree";src:url(/web/f/figtree.woff2) format("woff2");font-weight:300 900;font-display:swap}

:root{
  --papel:#F4F6F9; --blanco:#FFFFFF; --tinta:#0D2038; --suave:#58667A; --linea:#E0E5EC;
  --obra:#FFC400; --cian:#18B4E6; --tile:#ECF0F5;
  --wa:#12804A; --wa-hover:#0E6A3D; --burbuja:#DDF4D3; --fondo-chat:#EFEAE2;
  --r-chico:10px; --r-medio:16px; --r-grande:24px;
  --sombra:0 1px 2px rgba(13,32,56,.06), 0 8px 24px -12px rgba(13,32,56,.18);
  --display:"Bricolage","Segoe UI",system-ui,sans-serif;
  --texto:"Figtree","Segoe UI",system-ui,sans-serif;
  --alto-cab:76px;
}
*{box-sizing:border-box}
html{scroll-behavior:smooth;-webkit-text-size-adjust:100%;scroll-padding-top:calc(var(--alto-cab) + 12px)}
body{margin:0;background:var(--papel);color:var(--tinta);font-family:var(--texto);font-size:16px;line-height:1.5}
body.bloqueado{overflow:hidden}
button,input,select,textarea{font:inherit;color:inherit}
button{cursor:pointer}
[hidden]{display:none!important}
:focus-visible{outline:3px solid var(--tinta);outline-offset:2px;border-radius:6px}
.solo-lector{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
svg.ico{width:24px;height:24px;fill:none;stroke:currentColor;stroke-width:1.75;stroke-linecap:round;stroke-linejoin:round;flex:none}
svg.ico.ico-chico{width:20px;height:20px}
.contenedor{width:min(1280px,100% - 2*clamp(16px,3.5vw,40px));margin-inline:auto}

/* ---------- franja, cabecera y menú ---------- */
.aviso-vista{background:var(--obra);padding:8px 16px;text-align:center;font-weight:600;font-size:.9rem}
.franja{background:var(--tinta);color:#fff;text-align:center;font-weight:600;font-size:.88rem;padding:8px 16px}
.cabecera{position:sticky;top:0;z-index:30;background:var(--blanco);border-bottom:1px solid var(--linea)}
.cab-fila{display:flex;align-items:center;gap:clamp(12px,2.4vw,32px);min-height:var(--alto-cab);padding-block:8px}
.logo{display:flex;align-items:center;gap:10px;text-decoration:none;color:inherit;flex:none}
.logo img{display:block;height:58px;width:auto;max-width:230px;object-fit:contain}
.logo-marca{width:38px;height:38px;border-radius:11px;background:var(--obra);display:grid;place-items:center;flex:none}
.logo-marca svg{width:22px;height:22px}
.logo-texto{font-family:var(--display);font-weight:800;font-size:1.25rem;letter-spacing:-.025em;line-height:1.05}
.buscador-cab{flex:1;position:relative;min-width:0}
.buscador-cab svg{position:absolute;left:16px;top:50%;transform:translateY(-50%);color:var(--suave);width:21px;height:21px;pointer-events:none}
.buscador-cab input{width:100%;height:50px;padding:0 18px 0 46px;border:1.5px solid var(--linea);border-radius:14px;background:var(--papel);font-size:1rem}
.buscador-cab input::placeholder{color:#7C899B}
.buscador-cab input:focus{outline:none;border-color:var(--tinta);background:#fff;box-shadow:0 0 0 4px rgba(13,32,56,.1)}
.btn-carrito{position:relative;display:inline-flex;align-items:center;gap:10px;height:50px;padding:0 20px 0 16px;border:0;border-radius:14px;background:var(--tinta);color:#fff;font-weight:700;flex:none}
.btn-carrito:hover{background:#1B3556}
.btn-carrito .globo{min-width:24px;height:24px;border-radius:12px;background:var(--obra);color:var(--tinta);display:grid;place-items:center;font-size:.84rem;font-weight:800;padding:0 7px;font-variant-numeric:tabular-nums}
.globo.salto{animation:salto .3s}
.subnav{background:var(--blanco);border-bottom:1px solid var(--linea)}
.subnav-fila{display:flex;align-items:center;gap:4px;min-height:48px;overflow-x:auto;scrollbar-width:none}
.subnav-fila::-webkit-scrollbar{display:none}
.subnav a{padding:8px 14px;border-radius:999px;text-decoration:none;font-weight:600;font-size:.95rem;color:var(--suave);white-space:nowrap}
.subnav a:hover{background:var(--tile);color:var(--tinta)}
.subnav .relleno{flex:1}
.estado{display:inline-flex;align-items:center;gap:8px;padding:5px 14px 5px 10px;background:var(--papel);border:1px solid var(--linea);border-radius:999px;font-size:.88rem;font-weight:600;white-space:nowrap;flex:none}
.estado i{width:9px;height:9px;border-radius:50%;background:#9AA5B4;flex:none}
.estado.abierto i{background:#16A34A;box-shadow:0 0 0 4px rgba(22,163,74,.18)}

/* ---------- carrusel de ofertas ---------- */
.ofertas{padding:clamp(16px,2.5vw,28px) 0 8px}
.carrusel{position:relative;border-radius:var(--r-grande);overflow:hidden;background:var(--tinta);box-shadow:var(--sombra)}
.slides{position:relative;aspect-ratio:21/8;min-height:300px}
.slide{position:absolute;inset:0;display:flex;align-items:center;opacity:0;visibility:hidden;transition:opacity .55s ease,visibility .55s}
.slide.activa{opacity:1;visibility:visible}
.slide-fondo{position:absolute;inset:0}
.slide-fondo img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;display:block}
.velo{position:absolute;inset:0;background:linear-gradient(90deg,rgba(13,32,56,.86) 0%,rgba(13,32,56,.55) 45%,rgba(13,32,56,0) 80%)}
.slide-enlace{position:absolute;inset:0;border:0;background:transparent;border-radius:0}
.slide-texto{position:relative;z-index:2;padding:clamp(22px,4.5vw,64px);padding-bottom:clamp(44px,5vw,64px);max-width:min(640px,86%)}
.slide h1,.slide h2{font-family:var(--display);font-weight:800;font-size:clamp(1.9rem,4.6vw,3.7rem);line-height:1;letter-spacing:-.035em;margin:0 0 14px;text-wrap:balance}
.slide p{margin:0 0 22px;font-size:clamp(1rem,1.5vw,1.2rem);max-width:30em}
.btn-slide{height:50px;padding:0 26px;border-radius:14px;border:0;font-weight:800;font-size:1rem;display:inline-flex;align-items:center;gap:10px}
.btn-slide svg.ico{width:19px;height:19px;stroke-width:2.3}
.tono-0{background:var(--tinta);color:#fff}
.tono-0 .btn-slide{background:var(--obra);color:var(--tinta)}
.tono-1{background:var(--obra);color:var(--tinta)}
.tono-1 .btn-slide{background:var(--tinta);color:#fff}
.tono-2{background:var(--cian);color:var(--tinta)}
.tono-2 .btn-slide{background:var(--tinta);color:#fff}
.slide.con-imagen{color:#fff}
.slide.con-imagen .btn-slide{background:var(--obra);color:var(--tinta)}
.slide.sin-texto .velo{display:none}
.etiqueta-deco{position:absolute;right:clamp(8px,6vw,90px);top:50%;width:clamp(150px,26vw,340px);transform:translateY(-50%) rotate(8deg);opacity:.95;pointer-events:none}
.tono-0 .etiqueta-deco{color:var(--obra)}
.tono-1 .etiqueta-deco{color:var(--tinta)}
.tono-2 .etiqueta-deco{color:var(--blanco)}
.etiqueta-deco svg{display:block;width:100%;height:auto}
.foto-hero{position:absolute;right:0;top:0;bottom:0;width:46%;z-index:1}
.foto-hero img{width:100%;height:100%;object-fit:cover;display:block}
.foto-hero::before{content:"";position:absolute;inset:0;background:linear-gradient(90deg,var(--tinta),rgba(13,32,56,0) 40%);z-index:1}
.car-ctrl{position:absolute;left:0;right:0;bottom:14px;z-index:5;display:flex;justify-content:center;align-items:center;gap:8px;pointer-events:none}
.car-ctrl>*{pointer-events:auto}
.puntos{display:flex;gap:8px;padding:6px 10px;border-radius:999px;background:rgba(13,32,56,.55);backdrop-filter:blur(6px)}
.punto{width:10px;height:10px;border-radius:50%;border:0;padding:0;background:rgba(255,255,255,.5)}
.punto[aria-current="true"]{background:var(--obra);width:26px;border-radius:5px}
.car-flecha,.car-pausa{width:42px;height:42px;border-radius:50%;border:0;background:rgba(255,255,255,.92);color:var(--tinta);display:grid;place-items:center;box-shadow:var(--sombra)}
.car-flecha{position:absolute;top:50%;transform:translateY(-50%)}
.car-flecha.ant{left:14px}.car-flecha.sig{right:14px}
.car-pausa{position:absolute;top:14px;right:14px;width:36px;height:36px}
.car-pausa svg.ico,.car-flecha svg.ico{width:20px;height:20px;stroke-width:2.2}

/* ---------- catálogo ---------- */
.catalogo{padding:28px 0 56px}
.catalogo-cab{display:flex;align-items:baseline;justify-content:space-between;gap:16px;margin-bottom:14px}
.catalogo-cab h2{font-family:var(--display);font-weight:800;font-size:clamp(1.6rem,3vw,2.2rem);letter-spacing:-.03em;margin:0}
.catalogo-cab span{color:var(--suave);font-size:.92rem}
.categorias{display:flex;gap:8px;overflow-x:auto;padding:4px 2px 12px;margin:0 -2px;scrollbar-width:none}
.categorias::-webkit-scrollbar{display:none}
@media (min-width:1021px){.categorias{flex-wrap:wrap;overflow:visible}}
.chip{display:inline-flex;align-items:center;gap:8px;height:44px;padding:0 18px 0 13px;border:1.5px solid var(--linea);background:var(--blanco);border-radius:999px;font-weight:600;font-size:.95rem;white-space:nowrap;flex:none}
.chip svg.ico{width:19px;height:19px}
.chip:hover{border-color:#B9C3D1}
.chip[aria-pressed="true"]{background:var(--tinta);border-color:var(--tinta);color:#fff}
.chip.sin-ico{padding-left:20px}
.grilla{display:grid;grid-template-columns:repeat(auto-fill,minmax(232px,1fr));gap:18px;margin-top:6px}
.prod{display:flex;flex-direction:column;background:var(--blanco);border:1.5px solid var(--linea);border-radius:var(--r-medio);overflow:hidden;transition:border-color .2s}
.prod.en-pedido{border-color:var(--tinta)}
.prod-foto{position:relative;display:block;width:100%;aspect-ratio:4/3;border:0;padding:0;background:var(--tile);display:grid;place-items:center;cursor:zoom-in;color:var(--tinta)}
.prod-foto img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;display:block}
.prod-foto svg.ico{width:54px;height:54px;stroke-width:1.3;color:#8A98AB}
.en-pedido-marca{position:absolute;left:10px;top:10px;z-index:2;background:var(--obra);color:var(--tinta);font-weight:800;font-size:.8rem;padding:4px 10px;border-radius:999px}
.prod-cuerpo{padding:14px 16px 6px;flex:1}
.prod-cat{margin:0 0 4px;color:var(--suave);font-size:.82rem;font-weight:600}
.prod-nombre{margin:0;font-size:1.04rem;line-height:1.25;font-weight:700}
.enlace-nombre{border:0;background:none;padding:0;text-align:left;font-weight:inherit;font-size:inherit;line-height:inherit;color:inherit}
.enlace-nombre:hover{text-decoration:underline;text-underline-offset:3px}
.prod-desc{margin:6px 0 0;color:var(--suave);font-size:.9rem;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.prod-accion{padding:12px 16px 16px;display:flex;min-height:70px;align-items:flex-end}
.btn-agregar{flex:1;height:44px;border-radius:12px;border:1.5px solid var(--tinta);background:transparent;font-weight:700;display:inline-flex;align-items:center;justify-content:center;gap:8px}
.btn-agregar:hover{background:var(--tinta);color:#fff}
.btn-agregar svg.ico{width:18px;height:18px;stroke-width:2.2}
.cantidad{display:inline-flex;align-items:center;height:44px;border-radius:12px;background:var(--tile);padding:3px;gap:2px;flex:1;justify-content:space-between}
.cantidad button{width:38px;height:38px;border-radius:9px;border:0;background:var(--blanco);display:grid;place-items:center}
.cantidad button:hover{background:var(--obra)}
.cantidad button svg.ico{width:17px;height:17px;stroke-width:2.3}
.cantidad output{min-width:34px;text-align:center;font-weight:800;font-variant-numeric:tabular-nums}
.vacio{grid-column:1/-1;padding:32px 20px;background:var(--blanco);border:1.5px dashed #C5CEDA;border-radius:var(--r-medio);text-align:center}
.vacio p{margin:0 0 4px;font-weight:700;font-size:1.05rem}
.vacio small{display:block;color:var(--suave);margin-bottom:16px}
.libre{margin-top:28px;padding:22px;background:var(--blanco);border:1.5px solid var(--linea);border-radius:var(--r-medio);display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.4fr);gap:20px;align-items:center}
.libre h3{margin:0 0 4px;font-family:var(--display);font-size:1.2rem;letter-spacing:-.01em}
.libre p{margin:0;color:var(--suave);font-size:.94rem}
.libre form{display:flex;gap:10px}
.libre input{flex:1;min-width:0;height:48px;padding:0 16px;border:1.5px solid var(--linea);border-radius:12px;background:var(--papel)}
.libre input:focus{outline:none;border-color:var(--tinta);background:#fff}
.btn-solido{height:48px;padding:0 20px;border-radius:12px;border:0;background:var(--tinta);color:#fff;font-weight:700;white-space:nowrap}
.btn-solido:hover{background:#1B3556}

/* ---------- cajón del pedido ---------- */
.fondo-hoja{position:fixed;inset:0;z-index:40;background:rgba(13,32,56,.5);opacity:0;visibility:hidden;transition:opacity .25s,visibility .25s}
.fondo-hoja.visible{opacity:1;visibility:visible}
.pedido{position:fixed;top:0;right:0;bottom:0;z-index:50;width:min(450px,100%);background:var(--blanco);box-shadow:-20px 0 60px -20px rgba(13,32,56,.45);display:flex;flex-direction:column;transform:translateX(105%);visibility:hidden;transition:transform .28s cubic-bezier(.2,.8,.2,1),visibility .28s;border-radius:var(--r-grande) 0 0 var(--r-grande)}
.pedido.abierto{transform:none;visibility:visible}
.pedido-cabeza{display:flex;align-items:center;gap:12px;padding:20px 22px 12px}
.pedido-cabeza h2{font-family:var(--display);font-weight:800;font-size:1.5rem;letter-spacing:-.025em;margin:0;flex:1}
.contador{font-weight:700;font-size:.85rem;padding:4px 11px;border-radius:999px;background:var(--tile);font-variant-numeric:tabular-nums}
.contador.lleno{background:var(--obra)}
.cerrar-hoja{border:0;background:var(--tile);width:38px;height:38px;border-radius:50%;display:grid;place-items:center}
.pedido-cuerpo{overflow:auto;padding:0 22px;flex:1;min-height:0}
.lineas{list-style:none;margin:0;padding:0}
.linea{display:grid;grid-template-columns:1fr auto;gap:6px 12px;align-items:center;padding:12px 0;border-top:1px solid var(--linea)}
.linea:first-child{border-top:0}
.linea-nombre{font-weight:600;font-size:.96rem;line-height:1.25;min-width:0;overflow-wrap:anywhere}
.linea .cantidad{flex:none;height:36px;border-radius:10px;padding:2px;gap:0}
.linea .cantidad button{width:30px;height:30px;border-radius:8px}
.linea .cantidad output{min-width:30px;font-size:.95rem}
.pedido-vacio{padding:26px 0;color:var(--suave);text-align:center}
.pedido-vacio svg.ico{width:42px;height:42px;stroke-width:1.4;color:#A7B2C1;margin-bottom:6px}
.pedido-vacio b{display:block;color:var(--tinta);margin-bottom:2px}
.nombre-campo{margin:14px 0 4px}
.nombre-campo label{display:block;font-weight:600;font-size:.88rem;margin-bottom:6px}
.nombre-campo input{width:100%;height:46px;padding:0 14px;border:1.5px solid var(--linea);border-radius:12px;background:var(--papel)}
.nombre-campo input:focus{outline:none;border-color:var(--tinta);background:#fff}
.vista{margin:16px 0 8px}
.vista-titulo{font-weight:600;font-size:.88rem;margin:0 0 8px;color:var(--suave)}
.fondo-chat{background:var(--fondo-chat);border-radius:14px;padding:12px}
.burbuja{margin:0;max-width:100%;background:var(--burbuja);border-radius:12px 12px 12px 4px;padding:10px 12px;font-size:.9rem;line-height:1.4;white-space:pre-wrap;overflow-wrap:anywhere;box-shadow:0 1px 1px rgba(0,0,0,.08)}
.pedido-pie{padding:14px 22px 20px;border-top:1px solid var(--linea)}
.btn-wa{width:100%;height:56px;border:0;border-radius:14px;background:var(--wa);color:#fff;font-weight:800;font-size:1.04rem;display:flex;align-items:center;justify-content:center;gap:10px}
.btn-wa:hover:not(:disabled){background:var(--wa-hover)}
.btn-wa:disabled{background:#C9D1DB;color:#fff;cursor:not-allowed}
.btn-wa svg{width:22px;height:22px;fill:currentColor;stroke:none}
.nota{margin:10px 0 0;font-size:.84rem;color:var(--suave);text-align:center;text-wrap:balance}
.vaciar{display:block;margin:10px auto 0;border:0;background:none;color:var(--suave);font-size:.86rem;font-weight:600;text-decoration:underline;text-underline-offset:3px}
.vaciar:hover{color:var(--tinta)}
.barra-movil{display:none}
.toast{position:fixed;left:24px;bottom:24px;z-index:35;display:flex;align-items:center;gap:14px;max-width:min(420px,100% - 32px);background:var(--tinta);color:#fff;padding:12px 14px 12px 18px;border-radius:14px;box-shadow:0 18px 40px -12px rgba(13,32,56,.6);opacity:0;visibility:hidden;transform:translateY(10px);transition:opacity .2s,transform .2s,visibility .2s}
.toast.visible{opacity:1;visibility:visible;transform:none}
.toast span{font-weight:600;font-size:.94rem;overflow-wrap:anywhere}
.toast button{border:0;border-radius:10px;background:var(--obra);color:var(--tinta);font-weight:800;padding:8px 14px;flex:none}

/* ---------- cómo comprar y local ---------- */
.seccion{padding:56px 0;background:var(--blanco);border-top:1px solid var(--linea)}
.seccion h2{font-family:var(--display);font-weight:800;font-size:clamp(1.7rem,3.4vw,2.4rem);letter-spacing:-.03em;line-height:1.05;margin:0 0 28px}
.pasos{list-style:none;padding:0;margin:0;display:grid;grid-template-columns:repeat(3,1fr);gap:20px;counter-reset:paso}
.pasos li{counter-increment:paso;position:relative;padding-top:54px}
.pasos li::before{content:counter(paso);position:absolute;top:0;left:0;width:40px;height:40px;border-radius:50%;background:var(--obra);display:grid;place-items:center;font-family:var(--display);font-weight:800;font-size:1.2rem}
.pasos li::after{content:"";position:absolute;top:19px;left:52px;right:0;height:2px;background:var(--linea)}
.pasos li:last-child::after{display:none}
.pasos b{display:block;font-size:1.08rem;margin-bottom:4px}
.pasos p{margin:0;color:var(--suave);max-width:24em}
.local{display:grid;grid-template-columns:1fr 1fr;gap:28px;align-items:stretch}
.horarios{list-style:none;margin:0 0 22px;padding:0}
.horarios li{display:flex;justify-content:space-between;gap:16px;padding:14px 0;border-top:1px solid var(--linea);font-weight:600}
.horarios li:last-child{border-bottom:1px solid var(--linea)}
.horarios li span:last-child{font-variant-numeric:tabular-nums;color:var(--suave);font-weight:500}
.horarios li.hoy{background:linear-gradient(90deg,rgba(255,196,0,.22),rgba(255,196,0,0));margin:0 -12px;padding-inline:12px;border-radius:10px;border-top-color:transparent}
.horarios li.hoy span:last-child{color:var(--tinta);font-weight:700}
.direccion{font-size:1.1rem;margin:0 0 16px}
.btn-claro{display:inline-flex;align-items:center;gap:8px;height:48px;padding:0 20px;border-radius:12px;border:1.5px solid var(--tinta);text-decoration:none;font-weight:700}
.btn-claro:hover{background:var(--tinta);color:#fff}
.mapa{border-radius:var(--r-grande);background:var(--tile);border:1.5px solid var(--linea);min-height:280px;position:relative;overflow:hidden;display:grid;place-items:center}
.mapa svg.fondo{position:absolute;inset:0;width:100%;height:100%}
.mapa img.foto-local{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.mapa-pin{position:relative;display:flex;flex-direction:column;align-items:center;gap:8px;text-align:center;padding:16px}
.mapa-pin .pin{width:48px;height:48px;border-radius:50% 50% 50% 8px;transform:rotate(-45deg);background:var(--obra);display:grid;place-items:center;box-shadow:0 8px 18px -6px rgba(13,32,56,.45)}
.mapa-pin .pin svg{transform:rotate(45deg);width:22px;height:22px}
.mapa-pin b{background:var(--blanco);padding:6px 12px;border-radius:999px;font-size:.92rem;box-shadow:var(--sombra)}
.pie{padding:28px 0 36px;color:var(--suave);font-size:.9rem;background:var(--blanco);border-top:1px solid var(--linea)}

/* ---------- ficha de producto y ventana demo ---------- */
dialog{border:0;padding:0;border-radius:var(--r-grande);width:min(420px,100% - 24px);background:var(--blanco);color:var(--tinta);box-shadow:0 30px 80px -20px rgba(13,32,56,.5);overflow:hidden}
dialog::backdrop{background:rgba(13,32,56,.55)}
#ficha{width:min(900px,100% - 24px);max-height:92vh;overflow:auto}
.ficha-grid{display:grid;grid-template-columns:minmax(0,1.05fr) minmax(0,1fr)}
.ficha-foto{position:relative;background:var(--tile);min-height:320px;display:grid;place-items:center}
.ficha-foto img{position:absolute;inset:0;width:100%;height:100%;object-fit:contain;background:var(--tile)}
.ficha-foto svg.ico{width:84px;height:84px;stroke-width:1.2;color:#8A98AB}
.ficha-texto{padding:26px 26px 24px;display:flex;flex-direction:column;gap:6px}
.ficha-cerrar{position:absolute;top:12px;right:12px;z-index:3;width:42px;height:42px;border:0;border-radius:50%;background:rgba(255,255,255,.95);display:grid;place-items:center;box-shadow:var(--sombra)}
.ficha-cat{margin:0;color:var(--suave);font-weight:600;font-size:.9rem}
.ficha-texto h2{font-family:var(--display);font-weight:800;font-size:clamp(1.5rem,3vw,2rem);letter-spacing:-.03em;line-height:1.1;margin:0 0 8px;padding-right:36px}
.ficha-desc{margin:0 0 18px;color:#2C3E55;white-space:pre-line;overflow-wrap:anywhere}
.ficha-sin{color:var(--suave);font-style:italic}
.ficha-accion{margin-top:auto;display:flex}
.wa-cabeza{display:flex;align-items:center;gap:12px;padding:12px 16px;background:#0F6B3F;color:#fff}
.wa-avatar{width:38px;height:38px;border-radius:50%;background:var(--obra);display:grid;place-items:center;color:var(--tinta)}
.wa-avatar svg{width:20px;height:20px}
.wa-cabeza b{display:block;line-height:1.15}
.wa-cabeza small{opacity:.85}
.wa-cuerpo{background:var(--fondo-chat);padding:18px 14px;max-height:48vh;overflow:auto}
.wa-cuerpo .burbuja{margin-left:auto;max-width:92%;border-radius:12px 12px 4px 12px}
.wa-compositor{display:flex;align-items:center;gap:10px;padding:10px 12px;background:#F0F2F5}
.wa-compositor div{flex:1;background:#fff;border-radius:999px;padding:10px 16px;color:#8794A6;font-size:.95rem}
.wa-enviar{width:44px;height:44px;border-radius:50%;background:var(--wa);display:grid;place-items:center;color:#fff}
.wa-enviar svg{width:20px;height:20px;fill:currentColor;stroke:none}
.wa-pie{padding:16px 20px 20px}
.wa-pie p{margin:0 0 14px;color:var(--suave);font-size:.94rem}
.wa-pie .btn-solido{width:100%}

/* ---------- tablet y celular ---------- */
@media (max-width:1020px){
  .pasos{grid-template-columns:1fr;gap:26px}
  .pasos li::after{display:none}
  .local{grid-template-columns:1fr}
  .libre{grid-template-columns:1fr}
  .barra-movil{position:fixed;left:12px;right:12px;bottom:max(12px,env(safe-area-inset-bottom));z-index:25;height:60px;border:0;border-radius:18px;background:var(--obra);color:var(--tinta);box-shadow:0 12px 30px -10px rgba(13,32,56,.55);align-items:center;justify-content:space-between;padding:0 20px;font-weight:800;font-size:1.02rem}
  .barra-movil.visible{display:flex}
  .barra-movil .cuenta{display:flex;align-items:center;gap:10px}
  .barra-movil .globo{min-width:30px;height:30px;border-radius:15px;background:var(--tinta);color:#fff;display:grid;place-items:center;font-size:.92rem;padding:0 8px}
  body.con-barra{padding-bottom:92px}
  .toast{bottom:88px;left:16px}
}
@media (max-width:760px){
  :root{--alto-cab:64px}
  .cab-fila{flex-wrap:wrap;row-gap:10px;padding-block:10px}
  .logo img{height:46px;max-width:170px}
  .buscador-cab{order:3;flex:0 0 100%}
  .btn-carrito{margin-left:auto;height:46px;padding:0 14px}
  .btn-carrito .txt{display:none}
  .slides{aspect-ratio:auto;height:clamp(300px,82vw,380px)}
  .slide-texto{max-width:100%;padding-bottom:58px}
  .etiqueta-deco{display:none}
  .foto-hero{display:none}
  .car-flecha{display:none}
  .grilla{grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
  .prod-cuerpo{padding:10px 12px 4px}
  .prod-accion{padding:8px 12px 12px;min-height:60px}
  .prod-desc{display:none}
  .libre form{flex-direction:column}
  .btn-solido{width:100%}
  .pedido{top:auto;left:0;width:100%;max-height:90vh;border-radius:24px 24px 0 0;transform:translateY(105%);box-shadow:0 -20px 60px -20px rgba(13,32,56,.45)}
  .pedido.abierto{transform:none}
  .ficha-grid{grid-template-columns:1fr}
  .ficha-foto{min-height:240px;aspect-ratio:4/3}
}
@media (max-width:420px){
  .grilla{grid-template-columns:1fr}
  .prod{flex-direction:row}
  .prod-foto{width:116px;flex:none;aspect-ratio:auto;min-height:116px}
  .prod-cuerpo{display:flex;flex-direction:column;justify-content:center;padding:10px 12px}
  .prod{display:grid;grid-template-columns:116px 1fr;grid-template-rows:1fr auto}
  .prod-foto{grid-row:1/3}
  .prod-accion{grid-column:2;padding:0 12px 12px;min-height:0}
}
@keyframes salto{40%{transform:scale(1.25)}}
@media (prefers-reduced-motion:reduce){
  *{animation:none!important;transition:none!important;scroll-behavior:auto!important}
}
</style>
</head>
<body>
<div class="aviso-vista" id="avisoVista" hidden>Vista previa: la página todavía no está publicada. Publicala desde 🌐 Página web en el panel.</div>
<div class="franja" id="franja" hidden></div>

<header class="cabecera">
  <div class="contenedor cab-fila">
    <a class="logo" href="#inicio">
      <img id="logoImg" alt="" hidden>
      <span class="logo-marca" id="logoMarca"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="3" width="12" height="6" rx="1.5"/><path d="M10 9v12"/></svg></span>
      <span class="logo-texto" id="logoTexto"></span>
    </a>
    <form class="buscador-cab" id="formBuscar" role="search">
      <svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="M20 20l-4-4"/></svg>
      <label class="solo-lector" for="buscar">Buscar un producto</label>
      <input id="buscar" type="search" placeholder="Buscar un producto…" autocomplete="off" enterkeyhint="search">
    </form>
    <button class="btn-carrito" id="btnCarrito" type="button" aria-controls="pedido" aria-expanded="false">
      <svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M5 8h14l-1.2 11H6.2z"/><path d="M9 8V6a3 3 0 0 1 6 0v2"/></svg>
      <span class="txt">Mi pedido</span>
      <span class="globo" id="globoCab">0</span>
    </button>
  </div>
</header>
<nav class="subnav" aria-label="Secciones">
  <div class="contenedor subnav-fila">
    <a href="#productos">Productos</a>
    <a href="#inicio" id="navOfertas" hidden>Ofertas</a>
    <a href="#como">Cómo comprar</a>
    <a href="#local">Horarios y local</a>
    <span class="relleno"></span>
    <span class="estado" id="estado" role="status"><i></i><span id="estadoTexto">Calculando horario…</span></span>
  </div>
</nav>

<main id="inicio">
  <section class="ofertas" aria-label="Ofertas de la semana">
    <div class="contenedor">
      <div class="carrusel" id="carrusel" role="region" aria-roledescription="carrusel" aria-label="Ofertas de la semana">
        <div class="slides" id="slides" aria-live="off"></div>
        <button class="car-flecha ant" id="carAnt" type="button" aria-label="Oferta anterior"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M15 5l-7 7 7 7"/></svg></button>
        <button class="car-flecha sig" id="carSig" type="button" aria-label="Oferta siguiente"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M9 5l7 7-7 7"/></svg></button>
        <button class="car-pausa" id="carPausa" type="button" aria-label="Pausar el cambio automático"></button>
        <div class="car-ctrl"><div class="puntos" id="puntos"></div></div>
      </div>
    </div>
  </section>

  <section class="catalogo" id="productos" aria-labelledby="tituloCatalogo">
    <div class="contenedor">
      <div class="catalogo-cab">
        <h2 id="tituloCatalogo">Productos</h2>
        <span id="resultados"></span>
      </div>
      <div class="categorias" id="categorias" role="group" aria-label="Categorías"></div>
      <div class="grilla" id="grilla"></div>
      <div class="libre">
        <div>
          <h3>¿No ves lo que buscás?</h3>
          <p>Escribilo con tus palabras y lo sumamos a tu pedido. Podés pedir cosas que no están en la lista.</p>
        </div>
        <form id="formLibre">
          <label class="solo-lector" for="libreTexto">Producto que no está en la lista</label>
          <input id="libreTexto" type="text" maxlength="80" placeholder="Ej: cola para madera, envase amarillo" autocomplete="off">
          <button class="btn-solido" type="submit">Agregar a mi pedido</button>
        </form>
      </div>
    </div>
  </section>

  <section class="seccion" id="como" aria-labelledby="tituloComo">
    <div class="contenedor">
      <h2 id="tituloComo">Cómo comprar</h2>
      <ol class="pasos">
        <li><b>Elegí tus productos</b><p>Buscá o navegá por categoría y tocá “Agregar”. Podés sumar también lo que no figura en la lista.</p></li>
        <li><b>Mandá el pedido</b><p>Apretás el botón verde y se abre tu WhatsApp con la lista escrita. Solo tenés que enviar.</p></li>
        <li><b>Te respondemos</b><p>Un vendedor te pasa precios y disponibilidad por el mismo chat, y coordinan la compra desde ahí.</p></li>
      </ol>
    </div>
  </section>

  <section class="seccion" id="local" aria-labelledby="tituloLocal">
    <div class="contenedor local">
      <div>
        <h2 id="tituloLocal">Horarios y dónde estamos</h2>
        <ul class="horarios" id="horarios"></ul>
        <p class="direccion" id="direccion"></p>
        <a class="btn-claro" id="btnMapa" href="#" target="_blank" rel="noopener" hidden>
          <svg class="ico ico-chico" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 21s7-6.2 7-11.5A7 7 0 0 0 5 9.5C5 14.8 12 21 12 21z"/><circle cx="12" cy="9.5" r="2.5"/></svg>
          Abrir en Google Maps
        </a>
      </div>
      <div class="mapa" id="mapa">
        <svg class="fondo" id="mapaDeco" aria-hidden="true" viewBox="0 0 400 300" preserveAspectRatio="xMidYMid slice"><g fill="none" stroke="#D5DCE6" stroke-width="14" stroke-linecap="round"><path d="M-20 90 L420 60"/><path d="M-20 210 L420 240"/><path d="M110 -20 L140 320"/><path d="M300 -20 L270 320"/></g><g fill="none" stroke="#C3CCD9" stroke-width="3" stroke-linecap="round"><path d="M-20 150 L420 140"/><path d="M200 -20 L205 320"/></g><rect x="150" y="105" width="95" height="45" rx="8" fill="#E3E9F1"/><rect x="40" y="165" width="60" height="50" rx="8" fill="#E3E9F1"/><rect x="310" y="160" width="70" height="55" rx="8" fill="#E3E9F1"/></svg>
        <img class="foto-local" id="fotoLocal" alt="" hidden>
        <div class="mapa-pin" id="mapaPin"><span class="pin"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="3" width="12" height="6" rx="1.5"/><path d="M10 9v12"/></svg></span><b id="mapaTexto"></b></div>
      </div>
    </div>
  </section>
</main>

<footer class="pie"><div class="contenedor"><span id="pieNombre"></span></div></footer>

<div class="fondo-hoja" id="fondoHoja"></div>
<aside class="pedido" id="pedido" aria-labelledby="tituloPedido" role="dialog" aria-modal="true">
  <div class="pedido-cabeza">
    <h2 id="tituloPedido">Tu pedido</h2>
    <span class="contador" id="contador">0 de 30</span>
    <button class="cerrar-hoja" id="cerrarHoja" type="button" aria-label="Cerrar tu pedido"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg></button>
  </div>
  <div class="pedido-cuerpo">
    <div id="pedidoVacio" class="pedido-vacio">
      <svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M5 8h14l-1.2 11H6.2z"/><path d="M9 8V6a3 3 0 0 1 6 0v2"/></svg>
      <b>Todavía no agregaste nada</b>
      Tocá “Agregar” en un producto y aparece acá.
    </div>
    <ul class="lineas" id="lineas"></ul>
    <div id="bloqueEnvio" hidden>
      <div class="nombre-campo">
        <label for="nombre">Tu nombre (opcional)</label>
        <input id="nombre" type="text" maxlength="40" placeholder="Para saber cómo llamarte" autocomplete="given-name">
      </div>
      <div class="vista">
        <p class="vista-titulo">Así nos llega tu mensaje</p>
        <div class="fondo-chat"><p class="burbuja" id="burbuja"></p></div>
      </div>
    </div>
  </div>
  <div class="pedido-pie">
    <button class="btn-wa" id="enviar" type="button" disabled>
      <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12.04 2a9.9 9.9 0 0 0-8.5 14.9L2 22l5.25-1.38A9.9 9.9 0 1 0 12.04 2zm0 1.8a8.1 8.1 0 1 1-4.13 15.08l-.3-.17-3.1.82.83-3.02-.2-.31A8.1 8.1 0 0 1 12.04 3.8zM8.6 7.4c-.2 0-.5.07-.76.35-.26.28-1 .98-1 2.4s1.03 2.78 1.17 2.97c.14.2 2 3.2 4.95 4.36 2.45.96 2.95.77 3.48.72.53-.05 1.7-.7 1.94-1.37.24-.68.24-1.26.17-1.38-.07-.12-.26-.2-.55-.34-.29-.15-1.7-.84-1.96-.94-.27-.1-.46-.15-.65.14-.2.29-.75.94-.92 1.13-.17.2-.34.22-.63.07-.29-.14-1.22-.45-2.32-1.43-.86-.77-1.44-1.71-1.6-2-.17-.29-.02-.45.13-.6.13-.13.29-.34.43-.5.14-.17.2-.29.29-.48.1-.2.05-.36-.02-.5-.07-.15-.64-1.58-.9-2.16-.23-.5-.47-.5-.65-.51h-.55z"/></svg>
      Enviar pedido por WhatsApp
    </button>
    <p class="nota" id="nota">Se abre tu WhatsApp con el mensaje listo. Vos solo apretás enviar.</p>
    <button class="vaciar" id="vaciar" type="button" hidden>Vaciar pedido</button>
  </div>
</aside>
<button class="barra-movil" id="barraMovil" type="button" aria-controls="pedido">
  <span class="cuenta"><span class="globo" id="globo">0</span> Ver mi pedido</span>
  <svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 15l6-6 6 6"/></svg>
</button>
<div class="toast" id="toast" role="status"><span id="toastTxt"></span><button type="button" id="toastVer">Ver pedido</button></div>

<dialog id="ficha" aria-labelledby="fichaNombre">
  <button class="ficha-cerrar" id="fichaCerrar" type="button" aria-label="Cerrar"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg></button>
  <div class="ficha-grid">
    <div class="ficha-foto" id="fichaFoto"></div>
    <div class="ficha-texto">
      <p class="ficha-cat" id="fichaCat"></p>
      <h2 id="fichaNombre"></h2>
      <p class="ficha-desc" id="fichaDesc"></p>
      <div class="ficha-accion" id="fichaAccion"></div>
    </div>
  </div>
</dialog>

<script type="application/json" id="datos">__DATOS_JSON__</script>
<dialog id="demoWA" aria-labelledby="demoTitulo">
  <div class="wa-cabeza">
    <span class="wa-avatar"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="3" width="12" height="6" rx="1.5"/><path d="M10 9v12"/></svg></span>
    <div><b id="demoTitulo"></b><small>cuenta de empresa</small></div>
  </div>
  <div class="wa-cuerpo"><p class="burbuja" id="demoBurbuja"></p></div>
  <div class="wa-compositor"><div>Mensaje</div><span class="wa-enviar" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M3 20.5v-6.8l9-1.7-9-1.7V3.5L22 12z"/></svg></span></div>
  <div class="wa-pie">
    <p id="demoTexto"></p>
    <button class="btn-solido" id="demoCerrar" type="button">Entendido</button>
  </div>
</dialog>
<div class="solo-lector" id="anuncio" aria-live="polite"></div>

<script nonce="__NONCE__">
(function(){
"use strict";
var D = JSON.parse(document.getElementById("datos").textContent);
var NUMERO_WHATSAPP = D.whatsapp || "";
var MAX_PRODUCTOS = D.max_items || 30;
var HORARIOS = D.turnos || [];
var FERIADOS = D.feriados || [];
var ICONOS = {
  construccion:'<rect x="3" y="6" width="18" height="12" rx="1"/><path d="M3 10h18M3 14h18M9 6v4M15 10v4M9 14v4"/>',
  electricidad:'<path d="M13 2L4.5 13.5H11L10 22l9-12h-6.5z"/>',
  herramientas:'<rect x="4" y="3" width="12" height="6" rx="1.5"/><path d="M10 9v12"/>',
  jardin:'<path d="M5 19c0-8 5-13 14-14 0 9-5 14-13 14z"/><path d="M5 19l8-8"/>',
  diluyentes:'<path d="M12 3s6 6.5 6 11a6 6 0 0 1-12 0c0-4.5 6-11 6-11z"/>',
  lubricantes:'<rect x="8" y="9" width="8" height="12" rx="2"/><path d="M10 9V6h4v3M12 6V3h3"/>',
  manualidades:'<path d="M4 20l1-5L16 4l4 4L9 19z"/><path d="M14 6l4 4"/>',
  insecticidas:'<ellipse cx="12" cy="13.5" rx="4" ry="6"/><path d="M12 7.5V4M8 11H4M16 11h4M8 16H5M16 16h3M9 5l3 2.5L15 5"/>',
  general:'<path d="M4 8l8-4 8 4v8l-8 4-8-4z"/><path d="M4 8l8 4 8-4M12 12v8"/>'
};
var CLAVES_ICONO = [["construc","construccion"],["electric","electricidad"],["herram","herramientas"],["jard","jardin"],["diluy","diluyentes"],["lubric","lubricantes"],["manual","manualidades"],["insect","insecticidas"]];
var MAS = '<path d="M12 5v14M5 12h14"/>', MENOS = '<path d="M5 12h14"/>';
var ETIQUETA_SVG = '<svg viewBox="0 0 200 260" aria-hidden="true"><path fill="currentColor" fill-rule="evenodd" d="M30 0h140a20 20 0 0 1 20 20v178a20 20 0 0 1-6 14l-70 44a20 20 0 0 1-28 0l-70-44a20 20 0 0 1-6-14V20A20 20 0 0 1 30 0zm70 38a14 14 0 1 0 0 28 14 14 0 0 0 0-28z"/><path fill="none" stroke="currentColor" stroke-width="7" stroke-linecap="round" opacity=".55" d="M50 118h100M50 146h100M50 174h64"/></svg>';

var $ = function(id){return document.getElementById(id);};
function el(tag, attrs, hijos){
  var e = document.createElement(tag);
  Object.keys(attrs||{}).forEach(function(k){
    if(k==="class") e.className = attrs[k];
    else if(k==="text") e.textContent = attrs[k];
    else if(k==="html") e.innerHTML = attrs[k];   /* solo para iconos fijos de este archivo */
    else e.setAttribute(k, attrs[k]);
  });
  (hijos||[]).forEach(function(h){ e.appendChild(h); });
  return e;
}
function icono(cuerpo){ var s = el("span",{html:'<svg class="ico" viewBox="0 0 24 24" aria-hidden="true">'+cuerpo+'</svg>'}); return s.firstChild; }
function sinTildes(t){ return (t||"").toLowerCase().normalize("NFD").replace(/[\u0300-\u036f]/g,""); }
function anunciar(t){ $("anuncio").textContent = ""; setTimeout(function(){ $("anuncio").textContent = t; }, 30); }
function guardar(k,v){ try{ localStorage.setItem(k, v); }catch(e){} }
function leer(k){ try{ return localStorage.getItem(k); }catch(e){ return null; } }
function iconoDe(nombre){
  var n = sinTildes(nombre);
  for(var i=0;i<CLAVES_ICONO.length;i++) if(n.indexOf(CLAVES_ICONO[i][0])>=0) return ICONOS[CLAVES_ICONO[i][1]];
  return ICONOS.general;
}
var CATEGORIAS = (D.categorias||[]).map(function(n){return {id:n, n:n};});
var PRODUCTOS = (D.productos||[]).map(function(p){return {id:p.id, c:p.c, n:p.n, f:p.f||"", d:p.d||""};});
function productoPorId(id){ for(var i=0;i<PRODUCTOS.length;i++) if(PRODUCTOS[i].id===id) return PRODUCTOS[i]; return null; }

/* ===== Pedido ===== */
var pedido = [], filtroCat = "todas", texto = "";
try{ var g = JSON.parse(leer("pedido_web")||"[]"); if(Array.isArray(g)) pedido = g.filter(function(x){return x && typeof x.nombre==="string" && x.cant>0;}).slice(0,MAX_PRODUCTOS); }catch(e){}
function buscarLinea(clave){ for(var i=0;i<pedido.length;i++) if(pedido[i].clave===clave) return pedido[i]; return null; }
function cantidadDe(clave){ var l = buscarLinea(clave); return l ? l.cant : 0; }
function cambiar(clave, nombre, delta){
  var l = buscarLinea(clave), aviso = "";
  if(!l){
    if(delta<=0) return;
    if(pedido.length>=MAX_PRODUCTOS){ anunciar("Llegaste al máximo de "+MAX_PRODUCTOS+" productos por pedido."); mostrarToast("Llegaste al máximo de "+MAX_PRODUCTOS+" productos por pedido.", false); return; }
    pedido.push({clave:clave, nombre:nombre, cant:1}); aviso = "Agregaste "+nombre;
  }else{
    l.cant = Math.min(99, l.cant+delta);
    if(l.cant<=0){ pedido.splice(pedido.indexOf(l),1); anunciar("Sacaste "+nombre+"."); }
    else if(delta>0) aviso = "Sumaste otro: "+nombre;
  }
  guardar("pedido_web", JSON.stringify(pedido));
  pintar(clave);
  if(aviso){ anunciar(aviso+"."); if(!pedidoAbierto()) mostrarToast(aviso, true); }
}
function agregarLibre(t){
  t = (t||"").replace(/[;•·]/g," ").replace(/\s+/g," ").trim().slice(0,80);
  if(!t) return false;
  var clave = "x:"+sinTildes(t), l = buscarLinea(clave);
  cambiar(clave, l ? l.nombre : t, +1);
  return true;
}
function mensaje(){
  var nombre = $("nombre").value.replace(/\s+/g," ").trim();
  var cab = nombre ? "Hola, soy "+nombre+". Quiero pedir presupuesto de estos productos:" : "Hola, quiero pedir presupuesto de estos productos:";
  return cab+"\n"+pedido.map(function(l){ return "- "+l.cant+" x "+l.nombre; }).join("\n");
}
window.__mensaje = mensaje;

/* ===== Horarios y estado ===== */
function ahoraSalta(){
  var p = new Intl.DateTimeFormat("en-US",{timeZone:"America/Argentina/Salta",weekday:"short",year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hourCycle:"h23"}).formatToParts(new Date());
  var o = {}; p.forEach(function(x){o[x.type]=x.value;});
  var dia = {Sun:0,Mon:1,Tue:2,Wed:3,Thu:4,Fri:5,Sat:6}[o.weekday];
  return {dia:dia, min:parseInt(o.hour,10)*60+parseInt(o.minute,10), fecha:o.year+"-"+o.month+"-"+o.day};
}
function aMin(h){ var x=h.split(":"); return parseInt(x[0],10)*60+parseInt(x[1],10); }
function turnoDe(dia){ for(var i=0;i<HORARIOS.length;i++) if(HORARIOS[i].dias.indexOf(dia)>=0) return HORARIOS[i]; return null; }
function hhmm(h){ var x=h.split(":"); return parseInt(x[0],10)+":"+x[1]; }
function estadoLocal(){
  var n = ahoraSalta(), t = turnoDe(n.dia);
  if(FERIADOS.indexOf(n.fecha)>=0) return {abierto:false, texto:"Hoy no atendemos"};
  if(t && t.a && n.min>=aMin(t.a) && n.min<aMin(t.c)) return {abierto:true, texto:"Abierto ahora · cerramos a las "+hhmm(t.c)};
  if(t && t.a && n.min<aMin(t.a)) return {abierto:false, texto:"Cerrado ahora · abrimos hoy a las "+hhmm(t.a)};
  var nombres=["domingo","lunes","martes","miércoles","jueves","viernes","sábado"];
  for(var k=1;k<=7;k++){
    var d=(n.dia+k)%7, tt=turnoDe(d);
    if(tt && tt.a) return {abierto:false, texto:"Cerrado ahora · abrimos "+(k===1?"mañana":"el "+nombres[d])+" a las "+hhmm(tt.a)};
  }
  return {abierto:false, texto:"Cerrado ahora"};
}
function pintarEstado(){
  var e = estadoLocal();
  $("estadoTexto").textContent = e.texto;
  $("estado").classList.toggle("abierto", e.abierto);
  window.__abierto = e.abierto;
}
function pintarHorarios(){
  var hoy = ahoraSalta().dia, ul = $("horarios"); ul.textContent="";
  HORARIOS.forEach(function(h){
    ul.appendChild(el("li", {class: h.dias.indexOf(hoy)>=0 ? "hoy":""}, [
      el("span",{text:h.nombre}),
      el("span",{text: h.a ? hhmm(h.a)+" a "+hhmm(h.c)+" h" : "Cerrado"})
    ]));
  });
  if(D.cerrado) ul.appendChild(el("li",{},[el("span",{text:D.cerrado}), el("span",{text:"Cerrado"})]));
}

/* ===== Cantidades y tarjetas ===== */
var tarjetas = {};
function stepper(clave, nombre, etiqueta, pref){
  pref = pref||"t";
  var salida = el("output",{text:String(cantidadDe(clave)), "aria-label":"Cantidad de "+nombre});
  var menos = el("button",{type:"button","aria-label":"Sacar uno de "+nombre,"data-foco":pref+"|menos|"+clave});
  menos.appendChild(icono(MENOS));
  var mas = el("button",{type:"button","aria-label":"Sumar uno de "+nombre,"data-foco":pref+"|mas|"+clave});
  mas.appendChild(icono(MAS));
  menos.addEventListener("click", function(){ cambiar(clave, nombre, -1); });
  mas.addEventListener("click", function(){ cambiar(clave, nombre, +1); });
  return el("div",{class:"cantidad",role:"group","aria-label":etiqueta||nombre},[menos, salida, mas]);
}
function botonAgregar(p, pref){
  var b = el("button",{class:"btn-agregar",type:"button","aria-label":"Agregar "+p.n,"data-foco":pref+"|mas|"+p.id});
  b.appendChild(icono(MAS)); b.appendChild(document.createTextNode("Agregar"));
  b.addEventListener("click", function(){ cambiar(p.id, p.n, +1); });
  return b;
}
function mediaProducto(p, contenedor){
  contenedor.textContent = "";
  if(p.f){
    var im = el("img",{src:p.f, alt:"", loading:"lazy", decoding:"async"});
    im.addEventListener("error", function(){ p.f=""; contenedor.textContent=""; contenedor.appendChild(icono(iconoDe(p.c))); });
    contenedor.appendChild(im);
  }else contenedor.appendChild(icono(iconoDe(p.c)));
}
function crearTarjeta(p){
  var foto = el("button",{class:"prod-foto",type:"button",tabindex:"-1","aria-hidden":"true"});
  mediaProducto(p, foto);
  foto.addEventListener("click", function(){ abrirFicha(p); });
  var nombre = el("button",{class:"enlace-nombre",type:"button",text:p.n,"aria-label":"Ver detalle de "+p.n});
  nombre.addEventListener("click", function(){ abrirFicha(p); });
  var cuerpo = el("div",{class:"prod-cuerpo"},[el("p",{class:"prod-cat",text:p.c}), el("h3",{class:"prod-nombre"},[nombre])]);
  if(p.d) cuerpo.appendChild(el("p",{class:"prod-desc",text:p.d}));
  var accion = el("div",{class:"prod-accion"});
  var raiz = el("article",{class:"prod"},[foto, cuerpo, accion]);
  tarjetas[p.id] = {raiz:raiz, accion:accion, foto:foto, p:p};
  pintarTarjeta(p.id);
  return raiz;
}
function pintarTarjeta(id){
  var t = tarjetas[id]; if(!t) return;
  var cant = cantidadDe(id), marca = t.foto.querySelector(".en-pedido-marca");
  t.raiz.classList.toggle("en-pedido", cant>0);
  if(marca) marca.remove();
  if(cant>0) t.foto.appendChild(el("span",{class:"en-pedido-marca",text:"En tu pedido · "+cant}));
  t.accion.textContent = "";
  t.accion.appendChild(cant>0 ? stepper(id, t.p.n) : botonAgregar(t.p, "t"));
}
function visibles(){
  var q = sinTildes(texto).trim();
  return PRODUCTOS.filter(function(p){
    if(filtroCat!=="todas" && p.c!==filtroCat) return false;
    if(!q) return true;
    var pajar = sinTildes(p.n+" "+p.c+" "+p.d);
    return q.split(/\s+/).every(function(w){ return pajar.indexOf(w)>=0; });
  });
}
function pintarCatalogo(){
  var lista = visibles(), g = $("grilla"); g.textContent = "";
  lista.forEach(function(p){ g.appendChild(tarjetas[p.id].raiz); });
  if(!lista.length){
    var buscado = texto.trim();
    if(!buscado){
      g.appendChild(el("div",{class:"vacio"},[el("p",{text:"Todavía no hay productos cargados"}), el("small",{text:"Escribí lo que necesitás en el cuadro de abajo y lo sumamos a tu pedido."})]));
    }else{
      var b = el("button",{class:"btn-solido",type:"button",text:"Agregar a mi pedido"});
      b.addEventListener("click", function(){ agregarLibre(buscado); $("buscar").value=""; texto=""; pintarCatalogo(); });
      g.appendChild(el("div",{class:"vacio"},[
        el("p",{text:"No encontramos “"+buscado+"” en la lista"}),
        el("small",{text:"No pasa nada: lo podés agregar igual y un vendedor lo busca por vos."}), b
      ]));
    }
  }
  $("resultados").textContent = lista.length===PRODUCTOS.length ? PRODUCTOS.length+(PRODUCTOS.length===1?" producto":" productos") : (lista.length===1 ? "1 resultado" : lista.length+" resultados");
}
function pintarChips(){
  var cont = $("categorias"); cont.textContent = "";
  cont.hidden = CATEGORIAS.length===0;
  var todas = el("button",{class:"chip sin-ico",type:"button","aria-pressed":String(filtroCat==="todas"),text:"Todo"});
  todas.addEventListener("click", function(){ filtroCat="todas"; pintarChips(); pintarCatalogo(); });
  cont.appendChild(todas);
  CATEGORIAS.forEach(function(c){
    var b = el("button",{class:"chip",type:"button","aria-pressed":String(filtroCat===c.id)});
    b.appendChild(icono(iconoDe(c.n))); b.appendChild(document.createTextNode(c.n));
    b.addEventListener("click", function(){ filtroCat = (filtroCat===c.id ? "todas" : c.id); pintarChips(); pintarCatalogo(); });
    cont.appendChild(b);
  });
}

/* ===== Ficha de producto ===== */
var fichaProd = null;
function pintarFichaAccion(){
  if(!fichaProd) return;
  var a = $("fichaAccion"); a.textContent = "";
  a.appendChild(cantidadDe(fichaProd.id)>0 ? stepper(fichaProd.id, fichaProd.n, null, "f") : botonAgregar(fichaProd, "f"));
}
function abrirFicha(p){
  fichaProd = p;
  $("fichaNombre").textContent = p.n; $("fichaCat").textContent = p.c;
  var d = $("fichaDesc"); d.textContent = p.d || "Todavía no cargamos una descripción de este producto. Consultanos por WhatsApp y te contamos.";
  d.classList.toggle("ficha-sin", !p.d);
  var foto = $("fichaFoto"); foto.textContent = "";
  if(p.f){
    var im = el("img",{src:p.f, alt:p.n});
    im.addEventListener("error", function(){ foto.textContent=""; foto.appendChild(icono(iconoDe(p.c))); });
    foto.appendChild(im);
  }else foto.appendChild(icono(iconoDe(p.c)));
  pintarFichaAccion();
  $("ficha").showModal();
}

/* ===== Panel del pedido (cajón) ===== */
var foco_previo = null;
function pedidoAbierto(){ return $("pedido").classList.contains("abierto"); }
function abrirPedido(){
  foco_previo = document.activeElement;
  $("pedido").classList.add("abierto"); $("fondoHoja").classList.add("visible");
  $("btnCarrito").setAttribute("aria-expanded","true"); document.body.classList.add("bloqueado");
  $("barraMovil").classList.remove("visible"); $("toast").classList.remove("visible");
  $("cerrarHoja").focus();
}
function cerrarPedido(){
  $("pedido").classList.remove("abierto"); $("fondoHoja").classList.remove("visible");
  $("btnCarrito").setAttribute("aria-expanded","false"); document.body.classList.remove("bloqueado");
  pintarPanel(null);
  if(foco_previo && foco_previo.focus){ try{ foco_previo.focus(); }catch(e){} }
}
function pintarPanel(foco){
  var ul = $("lineas"), vacio = pedido.length===0;
  ul.textContent = "";
  pedido.forEach(function(l){
    ul.appendChild(el("li",{class:"linea"},[el("span",{class:"linea-nombre",text:l.nombre}), stepper(l.clave, l.nombre, l.nombre+" en tu pedido", "p")]));
  });
  $("pedidoVacio").hidden = !vacio; $("bloqueEnvio").hidden = vacio; $("vaciar").hidden = vacio; $("enviar").disabled = vacio;
  var c = $("contador"); c.textContent = pedido.length+" de "+MAX_PRODUCTOS; c.classList.toggle("lleno", pedido.length>=MAX_PRODUCTOS);
  if(!vacio) $("burbuja").textContent = mensaje();
  var cerrado = window.__abierto===false;
  $("nota").textContent = (!vacio && cerrado) ? "Ahora estamos cerrados: tu pedido queda en el chat y lo respondemos apenas abrimos." : "Se abre tu WhatsApp con el mensaje listo. Vos solo apretás enviar.";
  var total = pedido.length;
  $("globo").textContent = total; $("globoCab").textContent = total; $("globoCab").hidden = total===0;
  $("barraMovil").classList.toggle("visible", total>0 && !pedidoAbierto());
  document.body.classList.toggle("con-barra", total>0);
  if(foco){ var f = document.querySelector('[data-foco="'+foco+'"]'); if(f) f.focus(); }
}
function pintar(clave){
  var foco = document.activeElement && document.activeElement.getAttribute && document.activeElement.getAttribute("data-foco");
  if(foco){ var q = foco.split("|"); if(!buscarLinea(clave)) foco = (q[0]==="t"||q[0]==="f") ? q[0]+"|mas|"+clave : null; }
  if(clave && tarjetas[clave]) pintarTarjeta(clave);
  if(fichaProd && fichaProd.id===clave && $("ficha").open) pintarFichaAccion();
  pintarPanel(foco);
  [$("globoCab"), $("globo")].forEach(function(g){ if(g.offsetParent){ g.classList.remove("salto"); void g.offsetWidth; g.classList.add("salto"); } });
}
function pintarTodo(){ Object.keys(tarjetas).forEach(pintarTarjeta); pintarPanel(null); }
var temporizadorToast = null;
function mostrarToast(t, conVer){
  $("toastTxt").textContent = t; $("toastVer").hidden = !conVer; $("toast").classList.add("visible");
  clearTimeout(temporizadorToast); temporizadorToast = setTimeout(function(){ $("toast").classList.remove("visible"); }, 3500);
}

/* ===== Carrusel de ofertas ===== */
var diapositivas = [], actual = 0, temporizador = null, pausadoPorUsuario = false, pausadoPorFoco = false;
var reducido = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
function accionOferta(o){
  var p = o.p ? productoPorId(o.p) : null;
  if(p) cambiar(p.id, p.n, +1); else agregarLibre("Oferta: "+(o.t||"oferta de la semana"));
}
function armarDiapositivas(){
  var ofertas = D.ofertas || [];
  var cont = $("slides"); cont.textContent = "";
  diapositivas = [];
  if(!ofertas.length){
    var s = el("article",{class:"slide tono-0 activa"});
    var tx = el("div",{class:"slide-texto"},[el("h1",{text:D.titular}), el("p",{text:D.bajada})]);
    s.appendChild(el("span",{class:"etiqueta-deco",html:ETIQUETA_SVG}));
    if(D.portada){ var fh = el("div",{class:"foto-hero"}); fh.appendChild(el("img",{src:D.portada, alt:"Frente de "+D.nombre})); s.appendChild(fh); s.classList.add("con-foto"); s.querySelector(".etiqueta-deco").remove(); }
    s.appendChild(tx); cont.appendChild(s); diapositivas.push(s);
    return;
  }
  ofertas.forEach(function(o, i){
    var s = el("article",{class:"slide","role":"group","aria-roledescription":"diapositiva","aria-label":(i+1)+" de "+ofertas.length});
    var tieneTexto = !!(o.t || o.x || o.b);
    if(o.i){
      s.classList.add("con-imagen");
      var fondo = el("div",{class:"slide-fondo"}); fondo.appendChild(el("img",{src:o.i, alt: tieneTexto ? "" : (o.t||"Oferta de la semana"), decoding:"async"}));
      s.appendChild(fondo); s.appendChild(el("div",{class:"velo"}));
      if(!tieneTexto) s.classList.add("sin-texto");
    }else{
      s.classList.add("tono-"+(i%3));
      s.appendChild(el("span",{class:"etiqueta-deco",html:ETIQUETA_SVG}));
    }
    if(tieneTexto){
      var tx2 = el("div",{class:"slide-texto"});
      if(o.t) tx2.appendChild(el("h2",{text:o.t}));
      if(o.x) tx2.appendChild(el("p",{text:o.x}));
      var btn = el("button",{class:"btn-slide",type:"button"}); btn.appendChild(document.createTextNode(o.b || "Lo quiero")); btn.appendChild(icono(MAS));
      btn.addEventListener("click", function(){ accionOferta(o); });
      tx2.appendChild(btn); s.appendChild(tx2);
    }else if(o.p && productoPorId(o.p)){
      var enl = el("button",{class:"slide-enlace",type:"button","aria-label":"Ver "+productoPorId(o.p).n});
      enl.addEventListener("click", function(){ abrirFicha(productoPorId(o.p)); }); s.appendChild(enl);
    }
    cont.appendChild(s); diapositivas.push(s);
  });
  diapositivas[0].classList.add("activa");
}
function mostrarDiapositiva(i){
  if(!diapositivas.length) return;
  actual = (i + diapositivas.length) % diapositivas.length;
  diapositivas.forEach(function(s, k){ s.classList.toggle("activa", k===actual); s.setAttribute("aria-hidden", k===actual ? "false":"true"); });
  Array.prototype.forEach.call($("puntos").children, function(b, k){ b.setAttribute("aria-current", k===actual ? "true":"false"); });
}
function programar(){
  clearInterval(temporizador); temporizador = null;
  if(diapositivas.length<2 || reducido || pausadoPorUsuario || pausadoPorFoco || document.hidden) return;
  temporizador = setInterval(function(){ mostrarDiapositiva(actual+1); }, 6500);
}
function pintarPausa(){
  var b = $("carPausa"); b.textContent = "";
  b.appendChild(icono(pausadoPorUsuario ? '<path d="M8 5l11 7-11 7z"/>' : '<path d="M9 5v14M15 5v14"/>'));
  b.setAttribute("aria-label", pausadoPorUsuario ? "Reanudar el cambio automático" : "Pausar el cambio automático");
}
function iniciarCarrusel(){
  armarDiapositivas();
  var n = diapositivas.length, pts = $("puntos"); pts.textContent = "";
  var varias = n>1;
  $("carAnt").hidden = !varias; $("carSig").hidden = !varias; $("carPausa").hidden = !varias || reducido; pts.parentNode.hidden = !varias;
  for(var i=0;i<n && varias;i++){ (function(k){ var b = el("button",{class:"punto",type:"button","aria-label":"Ir a la oferta "+(k+1)}); b.addEventListener("click", function(){ mostrarDiapositiva(k); programar(); }); pts.appendChild(b); })(i); }
  mostrarDiapositiva(0); pintarPausa(); programar();
  $("navOfertas").hidden = !(D.ofertas && D.ofertas.length);
  $("carAnt").addEventListener("click", function(){ mostrarDiapositiva(actual-1); programar(); });
  $("carSig").addEventListener("click", function(){ mostrarDiapositiva(actual+1); programar(); });
  $("carPausa").addEventListener("click", function(){ pausadoPorUsuario = !pausadoPorUsuario; pintarPausa(); programar(); });
  var car = $("carrusel");
  car.addEventListener("mouseenter", function(){ pausadoPorFoco = true; programar(); });
  car.addEventListener("mouseleave", function(){ pausadoPorFoco = false; programar(); });
  car.addEventListener("focusin", function(){ pausadoPorFoco = true; programar(); });
  car.addEventListener("focusout", function(){ pausadoPorFoco = false; programar(); });
  document.addEventListener("visibilitychange", programar);
  var x0 = null;
  car.addEventListener("touchstart", function(e){ x0 = e.touches[0].clientX; }, {passive:true});
  car.addEventListener("touchend", function(e){ if(x0===null) return; var dx = e.changedTouches[0].clientX - x0; x0 = null; if(Math.abs(dx)>50){ mostrarDiapositiva(actual + (dx<0 ? 1 : -1)); programar(); } }, {passive:true});
}

/* ===== Textos de la página ===== */
function iniciarTextos(){
  $("logoTexto").textContent = D.nombre; $("direccion").textContent = D.direccion; $("mapaTexto").textContent = D.direccion;
  $("pieNombre").textContent = "© "+D.nombre; $("demoTitulo").textContent = D.nombre;
  if(D.logo){
    var im = $("logoImg"); im.src = D.logo; im.alt = D.nombre; im.hidden = false;
    im.addEventListener("error", function(){ im.hidden = true; $("logoMarca").hidden = false; $("logoTexto").hidden = false; });
    $("logoMarca").hidden = true; $("logoTexto").hidden = true;
  }
  if(D.aviso){ var f = $("franja"); f.textContent = D.aviso; f.hidden = false; }
  if(D.mapa){ var a = $("btnMapa"); a.href = D.mapa; a.hidden = false; }
  if(D.portada){ var fl = $("fotoLocal"); fl.src = D.portada; fl.alt = "Frente de "+D.nombre; fl.hidden = false; $("mapaDeco").hidden = true; $("mapaPin").hidden = true; }
  if(D.vista_previa) $("avisoVista").hidden = false;
}

/* ===== Eventos ===== */
$("buscar").addEventListener("input", function(e){
  texto = e.target.value; pintarCatalogo();
  if(texto.trim()){ var r = $("productos").getBoundingClientRect(); if(r.top > window.innerHeight*0.6 || r.bottom < 0) $("productos").scrollIntoView({behavior:"smooth", block:"start"}); }
});
$("formBuscar").addEventListener("submit", function(e){ e.preventDefault(); $("productos").scrollIntoView({behavior:"smooth", block:"start"}); $("buscar").blur(); });
$("formLibre").addEventListener("submit", function(e){ e.preventDefault(); var i=$("libreTexto"); if(agregarLibre(i.value)) i.value=""; i.focus(); });
$("nombre").value = leer("nombre_web")||"";
$("nombre").addEventListener("input", function(){ guardar("nombre_web", $("nombre").value); if(pedido.length) $("burbuja").textContent = mensaje(); });
$("vaciar").addEventListener("click", function(){ pedido = []; guardar("pedido_web","[]"); pintarTodo(); anunciar("Vaciaste tu pedido."); });
$("btnCarrito").addEventListener("click", function(){ pedidoAbierto() ? cerrarPedido() : abrirPedido(); });
$("barraMovil").addEventListener("click", abrirPedido);
$("cerrarHoja").addEventListener("click", cerrarPedido);
$("fondoHoja").addEventListener("click", cerrarPedido);
$("toastVer").addEventListener("click", abrirPedido);
document.addEventListener("keydown", function(e){ if(e.key==="Escape" && pedidoAbierto() && !$("ficha").open && !$("demoWA").open) cerrarPedido(); });
$("fichaCerrar").addEventListener("click", function(){ $("ficha").close(); });
$("ficha").addEventListener("click", function(e){ if(e.target===this) this.close(); });
$("enviar").addEventListener("click", function(){
  if(!pedido.length) return;
  var m = mensaje();
  if(!NUMERO_WHATSAPP){ $("demoBurbuja").textContent = m; $("demoTexto").textContent = "Todavía falta cargar el número de WhatsApp en el panel (🌐 Página web). Cuando esté, este botón abre el chat directo."; $("demoWA").showModal(); return; }
  window.location.href = "https://wa.me/"+encodeURIComponent(NUMERO_WHATSAPP)+"?text="+encodeURIComponent(m);
});
$("demoCerrar").addEventListener("click", function(){ $("demoWA").close(); });
$("demoWA").addEventListener("click", function(e){ if(e.target===this) this.close(); });

/* ===== Inicio ===== */
iniciarTextos();
PRODUCTOS.forEach(crearTarjeta);
iniciarCarrusel(); pintarEstado(); pintarHorarios(); pintarChips(); pintarCatalogo(); pintarPanel(null);
setInterval(function(){ pintarEstado(); pintarHorarios(); }, 60000);
})();
</script>
</body>
</html>
"""

WEB_FUENTES_B64 = {
    "brico.woff2": """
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
""",
    "figtree.woff2": """
d09GMgABAAAAAE68ABQAAAAAnJQAAE5KAAEAAAAAAAAAAAAAAAAAAAAAAAAAAAAAGoI0G6hGHIY4P0hWQVKFZAZgP1NUQVSBHCcqAIUEL2oRCA
r5BN8eC4QUADDgIgE2AiQDiCQEIAWHQgeIaAwHG0CMB2Ruzj+i9Gb12Xunc3hhwo2h9zgYGdxnFNJpPSqa/f9/TG6MoT2g2X9gpAglMo1quFjb
o3Y3vLua3qiN5u7gXYeNmV0Hh0HYYxGWsrICCUaXbQcyilFkrKowNteGqyLIQK7Y5SA4KLFTTmMcfNlhKjB3OnPjZ/W9r+FnEi98XGRkRUFX99
sH+lCCofinZEqmZMoLHnTG9R8OzxVvega4k6MRcsITj3P1Zn6SpmmqmGyxrohxJsqeen6xE1HO1VhYJT/w2+x9WkriQ0uVfEAMEBliIRZiFHON
te2UVVuX5VXtct0XrltX4fJc6FSooFUtsvqG95OPkiiMwPEbhdFohBHoJaoffuuZd5eFDYCRKcikvsNSXxFS+ZQlhdAUxiDUSbvD09z+WT/AmI
QSOZZ5t4ttt9t2q2RrxihxkhZoAwYqVgJ2gwFGYvzqGPzO+mCSgVofBGWO/HoUu3deshw017eV32SVbFVOYsaaUTxMQszQhw2DD6OV8yFn9X/a
+/ef3i1/bkIq95CasOJCXTITyKw42/Jc4Df8Vl2mfzf/O8Frck3bJ+Ksif3tl0mgz0S20ytWp4pZIWgESYgohJAgYe+L++XdLYWkL/CpA2BLbs
JOGLpa29AaqUKXEkiNLp5e3JG3vQO2wcbVQv6vpta1vjr9JGXImjzP9HIHtNsaVAbuiXb5BHwjfPdSVSut6rLGbdpIsp3IdkAOtmQnT3ZI1lA7
7CxlsuQB4grMvI6Hetge9ALQDRjfffZwuBFcDqfl4f+XObtvb6r81FlFk6tyIhwIhdAYM8ynTR6ld9W6R3MiUaIpThxFxRqEhv/nOZnu4gQHYp
0X/USj4kAgTTj/aW3VnX288sEnId7KxIjZxyTEpYpFEvHEWrx4qRyUk7TM6ns3JohDKM1p/Q9ZsxqQ0M8t1rOch5HGCCGGaRxCwBSpZb1/P4v9
fv8zu4Lac5WMU0hGSt7X54Vgdl0eytx7m1IE8dznq02tO4Kh4IVdzuT3wFENwf93naICQhUehBpyCC1MECZJhjCbA8JcWRDWkQthA0UQNlMLYV
cNELpMhXCwGRCOMgvCMRZC+MYVCEOGGJZZzrDaCCOIIuKKiyAI4CO4DFlmudVGCHAwPDAJ0A6ohAcUQYmdhyG5j7nzOAEC9+Ae2wgnkAJB1hiW
l+rqqqYb7U63Z1wqyoqq6SGeQAgqKCqllzFYHIFUgWK4RmcwBqsLEAx08gJK205CsvsuQMAYQbi1P+uPgLnka1sAEwcgjp096ryun00B12JyIH
7a9VAPKNfo0hveGTjuO1eXfFQ8cviCevdInHNuLToRVO76L+edNQz35GXYJXj6230Fdg2Cs2haHFhtijvrLryC8xk6B+04n/nK7Z8ZFWGciQ6c
Nj9kN2g+ZT4A2wr7i4M/ZM6ZA/jJ+BALEvLiU4rN+OP4cbyD1KHsdabS1MP4U6Z/TTv5a9b5mN7QE4zfhQvjQizIQi8uBXcx/CB8nIObYBp6CN
2ALrBjbH83tFGeS0x923stbDqskczYAow8O1e2FPEjMeQPl+A5sydR5Q3ArLfU2cXpp/FftB929wXA7Mz77Q7Bfb7J+5KWTWxu9UPdLhXmX9vt
j58yfzj9bqex1cksmpnEGKZvSrGcUr/5Ddln1bo3uyDuH6tTp3N/0NfexLJ6nAK7IuQz7KEf+kb1ktadfDzVU5CGK+fHdz8udQe1NqX84w2fnN
+/kid/QL9f+esS8Py6FGnfNJWL0y8I6jnYpKBv/QfDWCLZvH18arMuHzNu1PygPtCImpulU79hPpkuXy5OCPu072uO0oPr11bQhVU9CR4ak1Et
d8N4JDhEOMawJS1ca98/DzT3F5WsUHVXwqQDn9c6Ht/rRJ5l5wlaXXrmKpuFjHhW5hm3p1Oj822mKJ5yRsGj5bOIxXPL/mCEalvbEIHqG5Zn+U
+xPyme4jHvzdSdaDb10bD+CD3ReE7rgdICMiOPV7B3umZXJMr7R2dfy6QdXqKUxsdnnMijM6rXbfeNR4eMHVJsHU51R09dspVjnqo7G51FbI/7
GuqVEYqJmdujySJKrcXE1BPDGR9OESjYOHYloYURQeB0XMKikqqy/oRg+sG4s8R7gY1jQUyIxr6avHgDmRz+HLRtcMOpJ1heCyb7i8A7TjJ3FB
95v5VhbaAcN5afKwN+hefCST4c5KL5/DMvLnvEuzKxFDX1z0340MzoKL/IBvJcPjF4vGwrXpnXpnjoodun4dWxzbq+IP5EkrKLf7KUtk4GfEgL
i1j58GvtaOltO6eEG0JJk/ndNkZUpnBgS+Ui4uYjWe2ndIKvJd7ouWZjNME0L+0y0zxpgAlvAfA/I31LqWTjFo5ZHHTKAnfPA6Hz38eO/x1RbP
f+wNe5CEeaBc/RPZF+XukfUCHwUCHwWCHwYiHwciHwakt5w+HygdNnlOxMcWngWt3DM1VyO/D38azF9y+ozlohszskSY0goPyvCQh7ywZMBMgf
+bmOffbNiWOJHWQVSbQGvXK9czf/7NzWrX0t6OhbuG9dI/J8eXfCnYrgq7cIbiE46JDTzrjghtuohnNjlwy+F6++qtLoDHe9xO+5PD4sEIrEEh
1Z88sdGhmbeO+bXwiy2fDrkRBcPeDY92nKtBmz5swj51+2A7x6u2gMhMURiCQyhUqjM5jjFkiW2Zx0vfTgwwKhSJxJQprdkpmUKrVGz2SB0PRX
+AA1b4Hwy+ldHYLMUf3VD8A/1nE7wO3lrtAYCIsjEElkCpVGZzC5PD4sEIrE0tpg4xzoRjPhxCMVNAbC4ghEEplCpdEZzHFrWM9nc9L10oMPC4
QicSYJaXZLZlKq1Bq9Uy2IZh9DI+MyGXb+GTvDml3tojEQFkcgksgUKo3OYHJ5fFggFIml4y1wHX1DI+OTNxGPP3BH7AwigV3QGAiLIxBJZAqV
Rmcwxy2gA2xOusbjw4IMEYkzSUizWzKTUqXW6HXmG2eccca15KT7V4DKtyADERPOXy4AOR/qjDNYxZHoypQqtUbPpEO4zBcvG84NHUFjICyOQC
SRKVQanTE0W5oJ61CFk66XHnxYIBSJM0lIs1syk1Kl1uiNt0ACfUMj41OTQfQwIBFIMKA8h1qYMJ8xZ1cMjYyXAlIRCLHGoLJ7HImuTKlSa/RM
ngTq3gJhk3q4HXjdKKUZlqXRzK97GnQZoBkdqZ+GRsYtg6bO8zVAgio0BsLiCEQSmUKl0RnMsFY6bE64KwMeHxYIReJMEtLslsykVKk1eh+zMq
u1RLa1MI1C8KNKR4blAECLG+7zRTtjeGsXNAbC4ghEEplCpdEZzEvPgBxQaklPfFggFImlnaEGDBgw0PmGqHi6xULMsueQzvznQnmaArxlbQj6
9b7y02a+MrP2WqExEBZHIJLIFCqNzmByeXxYIBSJpRsAjUBCldxbOGo6+Co34vRTwPbMdUTv7xx0wQ1rXnL9soAF2BWwG2B/QBfgEMChgMMAhw
OOABwPEEyQeR6hgaZ/odFoNBqNRqPRaDQajUYbNKLRaDQajTY83LUAAAD4aKoRqnmoJf0t2M3+uixxiEMd5nBHOL79u7uCsMipBAEZBAABWgE5
CEPCVMgD8Xmz6/91mnSUFwuPRF7ji3CW0F30aApl333woNA99KLqoc7XWzbBg0KbBxqdnpQfXLqLR4Ik/uOjd/xm2iSnfD8R3g2Cvb7nFcx+XJ
Q5RLaNh6H+SYkzGL+SQj3Kn/XzBgIvXG/wvxo0BWS/ybhHTWsOoMCzKykpJSQHTFdDipA0ywNyd4R8TrW0rtrz5cykzwV/W+9Hv7A4n50G0VMK
N6Ayn7sXqxSh30eAB4tujwcoJVQMQgHCJDHPFA+d52vCh8apC6ErLAXpf6MmXstP+cQxKqHCBpplNz/JG1Dw4tCNcDQJIYWEgLcDIgJejdBMYS
tnSfm5qWoNyc3bkZlwNRKeHvAMxOZH4PghYZS+4rDSztLO/V3o3OU6t8jzSY86w02aKmK5ZdAJ/lMrW6hWJpWk71ZCxwEqJeetOjFU8kfjbfgk
j4pHJ7vvMQjk2Vl6SwoVtkpgwhW/gcl5U3jmyaaRjMpamCSyk1u74ueiiGFmRIAS6f61SKKUXrYLxigj5OSIrDaKg97PZ9yWG2VKLYqCMFfamh
HuO1eVNpU3l0izWFqopYhnJmeRiCVrUhMhiiMOjwhbPH0VGk15JtFWvXguowwjq1QoU4Uyb7KS0VKQwVEkEERkFhSFSs4wi6vBYBmf7w2dkAcd
ULTi60oJiRX07R/mObQ4fKSCyKwjSQ3wnm/JoOfhk0eHhkoEOoPeVp6lHE7Nb3Cz+WsCSs6SIsyX1VXL1R0LPk70AST+AJS9p8tW/zrtnB63ki
MEELj4nDiaRNASw/KCHFebLaPd6SHOlaNr0Q3Tx+agPL7gh2d5u+BLSuksDpcvEIokcghGUFxLGimz1WZ3+IOhcKQikayq+dfwzkjLrLZ59ej1
1aXrd7SQGRH09FUDNkrbZFf2Unly6AjsBzgQ+ZVo3iGwG6P1rdl4ozDv6wFcAEAGdTugCI/4EooGULbXDnfM76QlAP6tuCDBZzluz8wpW1CtRt
oMed1gihWVc4E6nT9XQhnM9s7o9s6ceO/CUbRWnk6vGVapASlZp/1nDACB4PbrfVte2KGI5NO4E6W6mdtMn45WEwqDVyogaYigh368zaNAoB6D
yVIttlxUJlMrW/cu7NJBjGP84ptifbG52FosFecV1y7e0UJvOa9lc2tGa1UcQ5oiG5cfrZSTS0NgzMTXxdpiY+y5f1b/ATYBALHcjgHsyMKRy0
cuG9Y6eofHZgHgm+evPHrlxSu/utK3d773N70rev4rxvK9gABzAFu7pB8g50teCOnrHZ+ud1jvlG2u+d/HTvvXf7a6bbXdVtlujbUeuK/PRmcg
BKRIk6USD5+AlIycgpJaPIyFlU3CBOF1pdlnh/2eeD4IC6YLIXfygGJBJaqba42ZMsw2mjyZH/ehFjPZbP/Pa75uPfZ67E4bXHHDVTf1Oh/gMw
sc88jFkPjSQ39ZFhz/+cTmkLnVQsf97jd/2ISE4uDjkiBJSAUWNg4JIRExJq30NLSMdO4ySGaXKImL2Wu8RvHIlC5DFp+iCc/tVylTroLfOOFJ
T1bfwj3hDBHTTDdXExlv0uAIPzA9HHkQAuS6CpXIBD0ImcmSOvYCBPHZB0lSAnauRKYkBBmcn5YM9OtMVnIPeCIyHweYYqgiFHrMqkqK4p7nEA
UgqIWf6QyQvQZU/QEcBV0FgKKYOCHsq5C0CeXwFjQc6xh5sjbkKZ8d6gtJKhG67q/6qu/QuBocucNSSoQVtVJqiAxizCvqpZlRgBJJTKNmdzvC
iWFaygQ69PJQklDt0MJU8+YuDgxjMQ2OUZAKjbwOkDsaJUcvnPIg1LpmcJPKAjrTxXBkqYBNasGIzjVOVLfqFgUNzGdNqSlAcgkicgULMiQMZ2
Q1bCg792WUx9o7FQXLAYa+w1McTcNpaPvOefRSWpiBLnu84dOiUx/ud/p22yLD4igIcfnats5OohwYpiSJldKyINXjtLv7rLs4ujBYPAZBJs3Y
7rCJoDA0jlNTrZsss5O+/LNx23f380nMYYwa2JE9CkrTD3TGfucVENUNpTwmD5nznGizHnM6MKlZSdRd6lEf+L38Lpp/tEDVRhwbWAUdbXt/5J
QLZ95miyABlMm7IWAyLKTQZxFB8/N5+hOrfOk/JTEzPSn9Pv5S//+6V7pmxZmZhn34JKL4Mfe1auU56hUYZc2vMfvSnhFNtojwN4JVkz4Z2/hP
0tCnffTGrOhCTBCJu56GbSLAZtBIZmAp6HHh/O1zlOTllKyIGA7Yn2vLSb+6cT0UFivJmDAaSvYdw9AwjzgEVG8MawTYGvKqZBv6zXljABA1yl
TyjmTNjpSI9fJkxe/4RUX/fvwMjGewYdot6RYcIt5dUPpbdS3XFRtRul0OuFO3qbA8ewCj0iWcKHubDoqNdtH+5kFoOYJkK6vUleoozWQsufA9
mTUulLq7w2KaKBg5gnY/dOSPAIc04TbtjdgQxyh60N37fBu6uKcL2kNUIxJlL2Kb2fYNUDxIE8WoLaRfBxMGLPiULzvbm1ekgToF6xQnqSQcRI
QG1QH8hn34bD6ctQqcUlw8EhAWoetn24CHtetVtfTU8Mmz9yinNc9VOmy5dT5rx2PULDnjwoPrlp4DAas4E4jSvMOX/tbc7MGlTuXqLyrvMWpx
K1bcPtwRr/N8mEywVd4sqKaspigQAO5xC17MqDu2VhhMp4DrxilcnaenFm98lmOw+WpOaMosrE1vD1xdN1/zh7+uO2ye+8JCIAGSIYrrXbS+Bk
f0bnzmUlN9zcWVfjjpRdna2KNvfY5UfzoziGFIihukpVQXkCOzxUrD3f2MjIWxiX7zqG7ZRaAmGRPiYopNS7epq/3Qz2b8Fi2aqa9nL9nToU+3
78KGx+g+MepuePUBTBG76MjRCDjbcHIBDrtbifDDqemiGsLojHRGHLIG/Yy+0DuLvb5DK8im6aIc6VuFjdbsp7nie9F1KnkGigXJFkO20GrP6w
T7zKxlZ/vOhiZpxg1iq2Iq8msKOj0vNSufeuO6jU3nzboFTKn3xzIEQEn9YZt7Mr/ofdnce7PU3nLWCqcqK9KcviaVho/h8wQy+t4HKK5xOvm+
ZgmGQ9gUpBgMCGYAJpSWynDYIET9KsWLtC2CW58ER4SGj822tHNPb6QMXQRvxnFKjb5Ja/mNqXIzHqYOlLyXVaefNZFk8RoS0faWbQ2zkGaq2e
dc7DB5gMTDKUG24OMldFfFOoaoyRaORVm5DWjkXKfFuzazYHiU6ss6AtCLkvLdMveoTMnIdQlmLdoZv2w4YdLsbGK2raEmCN21h5Zvd5u3OSm9
OMbETTPJM/Xg71LjnFnLzJbX9RPrVt0RqYliZsKY393JW368NN1zu9MWuRDcCqdxq6/JaDXWw7cu25a0e7M2kDP2Zua3R6TWSYkDEYVaL4x4ZI
sF28lML9tNpXpK/rqR093T2SHG13RXGv7vJphWTd/1Cf4eJI7O5vdeKYlTchyj8uRGuodTs85I1ofHumpO5ZowHNFgg0339Dndpda2UfoyNxqw
QJRojIlmim/bKGup/QcuJiVvVd87Q0n5JlLuaREJ12KqTTqr3Jb8bZ0sVnCKM3c1di+6BrImpvdF8HrJv/FHP/+FsV3GlIkhM1VIU6N8oLx1Pu
55wCbJo72WebhfP1yfTfkX7VP0EuJS8Glbjfrdgy8d2g0mEzrQbWUMZiG+A1GqvS/LqNcxRFfjr47YLnznHNL2Z3IsBHthvGTCWIIuY/LeGNOp
2aTbdChIGWKNv8FCs6TWAc633TPhrV/No2nIIycnPt/TgEYE2WxThfNuuGmXht2lPra5J/uHnuvzSCtklD11IrvQoxY0O8eCc03Ev55rlPm+Qh
iRsRiDML+HIPpP/v7d8hO4z3HlzWHDQnVJVdX+INR2PaGtS/+whn6zSVnjLePNM0I7fi50mfq0tNWsU+CcrtY0KL+6dWJLmeVlRhEJ+ZLVWSji
ETfvZ2Ww2Wjxe/YHk09FDao7VCrvsphTzuspx2KMNmF0hTNuWwiocyr/oA7olE6n2+EOJD2VCsvouvBaVYrXNXzIRJaex/oXNb6fXWm8NtUQHI
czFmM+EsXY48vqHCFbDIRrgSAlEzEhzIp1k7PbIwBMYmmL2DKNUROGerLxjogi/poajED3GhwJD/d1xjqyPl3c6RHCZ31B4NLgAPWLWLiu3icO
DHUoE4bk0AQx6FsnZpzg2BfSea+O830o2RwiJWdhl/Iq5iEa1Ij0+9htS6AxcHGfBUMYe1VBalZufOUhem1H+B7ikU7dzRZku1c3WO2FdWB2rO
FIrR4JOoNZH968uILs7c6Woh8UTApX7OMHhMS3nZ8WEsmn3pOZVZnKyJlFcl/iJ8476nnnjiRr+FbMp2FXYtEIIG/thBYVbx3w6PeCrVBQmTOw
b61uVnPUtZP2UemgAmuXYzf/uXkL6bZ3g7TiIXJUDKE3zKfTnJHXE8z9ZVG3z20rX9IG0ga2PUR9/2AoluFDN79ZuOKN45w/D0FBePh1UzVf6c
NgsWswhPhRTO6r5BvPoectHj1OJsyB7dh5gtLjGj/p2A6WpVfviAX2p1Ll+7fHqrAWXtTeQVitRJQhcc13GLvDEeOqhQ63NMqxmhzEloi3VQjC
wy8mNoa8/dPqgtvGcGIDshGKC0xu9nQcB444fZlCG4FLi2LoB9pCM2uGN5tQYYNfN1LPu6VLUakafJueOhCL7Z8+I+DoLaWcXhbSHB3rNSsDhY
LgCoe9OxIipuegpVVNNJnPYt9hIVf3WgeoGSagoxDhs/aj9g0+fJ+Kqy4Zn1lCa6NNnns6Zd1k2rTVWRZcKNnzbXwprdj1mPXabS8hFrGsDEm5
+RHxBcL26SBXHggP4+VWv1OE4ksdOQFCn6k22+lDX1Sw4P8FRJEXLP5/oXur7Zq/nJgaygOYq9HAgdQMT9ui1dXbY/79qZT/wNZoEnG1OwxQws
bueQR/mmEe1ft/p04fWNgWWdEGhNVDrpqhiYczJzmG28GGhvKD22LV8XV+14E5c4Jrjz+K2GdRuu6aGrJ7DmWXvNO4OhLhcSx0erhN+fN/nayF
VElCK0uGYPR8mvE8ZgtSpkjQtB1Ug2Fi/nbRE254vNwJZjS2vo6OAV7OLVkWTsxXWOMfDruwY10k6uaIXPlPNTVfaWz+g16vhU51f4YrVDG10V
NLZJ/mU0eKKic+uVoWPsohmGyST0a8pu1Ak46Fcv7uPTU4sZoyx2opVBUnrRnU5LedArFRXtFWP8tYLcINmw4HqnDKGjCpYT3USNGm57Q0aJTK
0AwleNh5A30K/aQTEpPsc0lyjn2EGMFk0YgcxQKODJufKbt+Tjspcun+fe6i8iWLgIQ5RD45Z3DVs4bAR68Pea+GB8LEufD13ss7Q75T7vNukP
a79yJc+ALreZY94iQOPCt6TgRIjL8vsb3g16RNlmUAO/qC6Tm0kH7KgdvpoSq32VrlCW0Z49K5DMI7yqDeoZvC0QeV/Bne8fBYY52NF5AYWGU2
VcFa8ycSESEHnReeDCbyvfOkEgPTGByXUGhrk+0LQi/cqKhlGL6430cKanY3hqFZqdV8cxOpmeNwqOc0kJSpyiBvd20ZW1FT70HdqoYixgNP8W
dKh5hN6dkioYMtMQEoHQlDz4+OIMN42fMPAULWksgchx2Z60UOpcKlEMbVakEcnQqJVcE947DYogCq9ENgdTOZGjWvYymvRAl5FaLY5yHFMZ8C
gnyQ2/ZOkxFMTK9OnWt3IHN2TiIR6EYZPoyMjtyIQPckFteAj4psUoVLIYjv3KIw7qp8hEm1+S2+8TElON6p41dmPfqmRrCeYK+SrFI25nY517
s0khQEeQ4siYxakGqO0uPxMbXoWgJO4A6j1UQbeuzdyU1nJaT4TnjnNfD0y0JbJrTFMziWmFim8HBFYRN8PaJEyFodMttmQ1prCRKJyK8H8ftB
YmYjLHnKuMIojnEjFnkTKRdEMFwY/dOkYBjPXu0RwmhIJKsFvqk4KGOVk0U8k6u+YhRw/YL/wvE5PrE+fc6uJ9za9gPx1BhX0RHvTiTNnpTjcr
vRBlivbRFtQ1z99Efn5jvPiR3Hx3oCp3O/H8PA9otqtKnezJNi5SqeyY2h3qpm0FqEgzJ6+W6mlqqvGJXRoqfvWOMRqkBXarS4Suoj3DgXZcXg
z/ZNPw+WOk/FI8POMZEWa5Jt+Y0qO/Bjuz0r80eWucuKz985UnYjQvu6MOkwDe//6L5rUM/+KRb8goeeS/AUsMBdJDdrc0A/EE8ps8831irgKy
18DiPuGE9ONhv4xog9xjfkTLhR+dv7MuUz3Clp44/TDAJLmVBIOEtBwZOIIhCT4HhUIi9XqcX+gQASwFG5u5JvlGASi0eHEm7KJDKNNdiK3+Ji
TotG47JhT4L/ITjMenUYDvfhfXvgPWrOO9zxdRVdZ1QAgIREsjrLjdMXcU3cruLVHhG4/NLPmounLpzSxlJw8djPeE/f2r4ut2vNLnx299Rren
t6Qdol3PHH5o6bnbvNR3+8OMqy9sV1x0HVy53FjqQVuobYlfs+4jQXTlw8of1lLVGqCcgUSDcKr5aiazQwuLOe0AuPPyvI/fk6n/Qlrk5noQ6s
f0K5ly/Yq6znB42y7M8LGLtZPy1Sm8GlbqGBzaJEIhYVOwV6f9DY9tCzBzk5QiHH8CRSAU+6qz1m2J9KeXx2urJSJ4LHHPLucFiwOPHgPyfwUW
2rm8dBM099MB8fBjhKb36Hv6f9QNKYy6ogmUKhvnRwHTHh6ihrXIjoq+RQSCWHKhfvmH2Ob2KnUEBOF9vyU4zfnyLbOLZwQCeH9bWlhjQkLd6q
xUphslRYWNyXOWCuNWTz8LhY6ZEpUDv1wBjVa9B4rRzMHCSlule0j7enbR+U/vB/ACXpbG+2VXz4/voavsReEbPZozErx1ka7i9saERlWT8/q8
+i62tVaC1JYjX1KmBMt1TCqsSUhcY4a62xIiFG5bUlCxt+s4kYzS2Xn7hybHGjxWqo34xqAmitSI9IbVyeTSrlWQX7pF3BmrTJqIGiyo4OdARN
dABZurlZogmgGmP8yGeQF1LB5dViQlclVpWroNz67EhJrEG1gSaJGfHUOTTaUOKBPPTvedzvW5EyagzqYXXQZjTQUsPpDIFxI9YEuKdovfxkUi
/TyK5WmSkL8UTIuYIuZAHyVmONSs3dUbpX7jZ9IH34NfbqwAci7TB4TJPaIV6S0PEqbZBUZoWioiN4ScFTYjRMmbCwWISAifqPBnRP7XLDB3eI
VJmz6usz9DwwiXw1c+rUSgfi/Cq7cEUZfXnd3zNarrF0diPECGNW+KveoS+kn32iAutoCr3g2brzUwuYx0qmLh3FmCyaJHMWvs5hBb4NvSScLE
4U5VaXZpN3jYcJWiHrZGkJ45YtVwiCPW8Nc6s+psv8XLgnvsSgOwiGaHktL74RmDKQw/qWyXyPme05tTD7g0+R9wOavI+6fnBlFaosFkTjcYCr
NISECqKwIsvf/wKn+Cc7XvhOBoxVjE4+fOlNLvdlIQdz235lfMtkfscYcT+MbwE29dbcj4emJ1NIkbQN3KGZvFoF7DWYJG2AFel9RCnYrOKSHA
4np6R4Cvsu/UJB0QCdPlBUcCGHsKqlMquWIKxamdSmBl/Tij/qoAuezVChuiJffoPL+VjE9qRDdXBBBJZn+ftvFb7C/J7B+I45RjGY/3H8g6GC
A0BiQubxzM8VCGZBD03Gh2DWTs4AWu/ufs2vN5ZPKHpurTf/Jl4VP1dk0+ck2++qC4MXBKaIW68tdxtkNuHtzYl1pJVIyuEIhsrDMcWd+cV3s3
ZmPbeCUixMBgIlu6unPQ1MHir9/Ur+1ZP5+Sev0HyYen8E8J74mgV1yx4wx0zrahjcK+T2I7+7R9wHAendfmcOqG0cUqDr8pGwLHxvJAu2PdwJ
mOibrNeSk8u0IOwz3LdFAmw8IkAAA2FRZK9yIhtEV6vfsa3j7wkE+buj13eI920b+X0+L7/ftkFIgNZqQkRYN2SW11ewWzd+T3xjXVdjBQO1OI
4WwLwMzuE0ODChWfulFK3cRktGjXk2quDOYMKX2gnNATjtsIFB5i55VipCq9pWCXRenalg9ZyM0UnJw5XonTXurZ35w5OqIlQVXnPoKtwxqK5e
1o2aaWYUnK3+vaUbbLMsH1ptDjZeZXB56h8TaX5lwt73cIj3kKmvx4HnEoSU77QB4suxH2pOrmDUK3XH9AsW6o/V1emPLliQPNbFd+lbF6iP1j
lFbT4DRFtluRZXYu/sODLDSCHT42josbjiephckLsks6y8MK4OKzYnGrpQV2gjmmpAN4fD6BZ42YiFuInM4utbmnN9hYa47ykdrsK41yB3CAUu
pULg4WcTIExEI0K5VykuM11hW+V3wtJi/iYhq5ZV7Lk9d93fUu9Hk1tWWghvIZ9LUmyB2Mbk60Vsrl6PpiyypV+8yoHtBlwVYxkoRhIlKjyb1n
nBx0+jIViW1BKyZAhC0fMlcRpBkwUvra+iOAqwMOotZfbfO5ctkWnwnuMw3+P3N9r1qDnuDsko+r217E88PL44yWV+Huq3Z3i9Em08WPmPzES/
vI62bPZWhup7FvNdwe56iRQqbKW/nHnxFT1PqtgH9NmDHRkenxD0ptk64eoquNNmo1VdnZgt37WqOlBVVWrfD/lk4hCKyl32yiBpUK565L/3aK
MCNjo0asoJl2z9Zmvno0gIFqamANRV4YhjVS4QWOmIViQsmC5AdQZOcs1mbhJWcSuBE6ZZyaqVKpibxCKYpU1AUFJLQJViaolaSWih5HuYYWbU
CTq5BX9fbpytVM9QNuxAsx9lT3krVwmCK9c8q9Ee1Hc/XLmfPKghfNoZXYgB6ZoBBm4xLqoZDPR8CNxGR6S+CxWdKSk+UVR4orjkDKh++yf0J6
rjl9HLCOIuSmDssGN4avLjjMukYcws4Jn5PB5l4Qk0zeNTo8U3L93u5dVR1HLXU+LpUnGdWMSPc+l0yxUTNc1s+lDaO7dX9+XyTLINMKeYKll7
bs/5I+gm3CG1TOLFiEnf7/JxuYTY31BRrwlxm9atEAWVasKqVkg3fkVMrMiuqVVJJK6EpHbRLGwWmJvuXhAznuHcrPkxlyTKM9t17r9UBMVg4H
GHAjdbsarCrmEa2SrqX3e2xRsRbpqgOKU42XV+7wI7WpD9ct4JF+Y6hkgDIQmCBMTSEPElZragqMWGHRvBRvqwSUEUaNji+0tMeSNuwv3wlsKv
8NUi9+itPbmFPCj7cChbSyHXfBu5/e8dpFfBnPHIQtuBBo9nmtcWsOo83rb8xtf2XKZsTONs9ACNLcgGZP3I7WsBn6c0T3SQFmutfSR49cvsAc
ePILeRW4j8tvyf03cgO0AHD6lHVMlepBdUfJPjGHlv/q8T815PQvTHZfRSt/Ldkoz8N9yw/K0xoGf2PkrfRy3YRZH9FBiV7kk2g9ZFo91RYbbX
rGANDePHR9NEI2OiO/BfqPlhyPnzUM8koYHLsoglLHM0hYFqlohZltJ7XLVYrOZyHKc32mFO7IFwsLuCWWu+zT33rzx/BOlBPvj93Cz/GMwSD7
3gR7KVtp7czf/IH/cDQPSD3pRjBgA2d0cgU92xuLx9MfhI/TlF6R9Llywc5W9bZBwt/6jnSMB+ldhS0svC6buEwtV0nLXGXALelufMnTs1oJxc
Xc7Uul1vFyabw2Rx2MCP5TNnKMdngCw4e35vfu6vJ1RMzBhNh6V/Y3hP+lH5YsZlwPt9ES3ju5yC1IoCw7NHxzyXx1xW3dHasjt7sB70s9tNjV
FwJUAAErziD/6iVlMPPvlz/n3yl5Q++RB7HmqHKTe0wCO6iKKxQ8PHjMUKxiINgp+D8beyL+MzILUD1KhyTHhD1UNHL9V4RbW+rVYG7zIBu5mA
S0zAZE0dM4jG3fO0+RwUZ3AH5/lRzkvjDB0uwy5yJGojzxlYHRs8oQHoxRe48rJjWKrIi3Wbrf2IN0EfGHw9YF/GRw1rKg6MxrbkN2P8iwEpsc
FTGjDwTWj801jSw+MBmtg82YSWFwODxAYPb6jBB6EWvxFzXgx8wfz50StZNCxLxklru7TXSkezdE6U13X/RjPgEgBnI78+mm/NL/xOv/f4g/5Y
60+wGTLA6/0b5uhU/MFov0YMSHBVngYeO/aarOH3nOgNzJQU64c/cZV3dT2CVTUGu0ntMZLWDFmU2flNBIc7YDoS9zwE90yR1ieSJ6zpe2ogbk
73vAd/uxy6v4q1WLmj04t8eMTgdzgccf8/jh8BGPX10M2VzsbR3+ELW07g8X9pud03j3PHUX4FgGFAAHrmqf/mdEbYMHk78rt9Ju337RMGMhxt
i5Fkw+1Bv+R5cVN+r++Q4sYoZt9woQPZ3eBOdLW+GWFDjVJoqjelDSOtFvpr6hSbwbZsu7iP3dzx3BupTuqlgg5lOMQhMxT4ABfX4G02gDS3nw
HJGR6Qkx9iu/0Wl6TpCiqo+XtY08f/lvfJ3f12SHPWDVhg1VsnJO+Tu3FUpcZX9iQB9pCxblmRdj9QKOPWUGOsxqayBcR2hYC28MDmhux39axo
RsthgJeyFA/I3JaxmvRDfcrhs/AK9CsVisgtZNpYxoP3wJ5m/LZ/a2PlYoi69g8sC3UvhTC5Uo/e2jKrdD7y7PPfmGwqGK7laQGSZOfU3Z4pAc
hZsDnTMpXQPOX8bmc3PofqZ0HuudJD7J3dzHUDXeRId0B6dQ5bIVU3rHj7wI8srdaCrp15i/7PYXy1f5EQQFDQMcUA6AQA5OlYOWXIV6bWAkvt
d9yDMKW55Dz5K2l87/ZNS1vbti53awQNtWXYvAuuZrP31X7e8m3YmfVSZ6bjtvjP4mfhvzA/mc+an1kEhKOEywk3ED5FqCA0E1qdM87Djm3FEY
UEiQeIU8QriJvW+zYGjZCcpMWkA7YTtgu267b7dqo4ijyO3ECOkOeSWxNPJV5KvJX4237H/tiBk1SpF+UblCrKZMp0ynxKh3/ef8p/yX/Ljzle
OF3Ws4t/4Chz4pAQoSjFKCmSJ7vJydInj8kbEhRctEZrb21a622zrdIaMGMSulDGQ3gS7+L/OIMlbCKEBLLAQUFAE1GlatrVpB5t0gE9q7iNmc
pKzNpD9rS9Yu/aJ3bK5s1jXvNa3ii3+7GbPNN38F4/6QuecCEsLGV1lpylZ9lZLlZmClOdcF7P+zkdT7zJhS/EBnthy9hWdho7p4GG+mf5c3D+
b9VJL9xrro2bxh33n77vVU7QTAqoIcxMvuBdTrNOEmKjPAnPyZu2zr0wzxIrrjZd8C/42RbZ5DTn2eaDfugJz7mi0XvDQLeNBHxqAeHqXw/29r
joT/N/Oah61wO/+GsNmw3HaQ34tABynYPFkf3CQBdMa36f6jDkfZ4qouJul8xL5GL/HvuK2GvEdvxVqGN+Jo1ogoTp8x2y+mHpDnQw6mjgcn7i
zVV/QUkHz7wr43f/GbZfApuunAskkb+E9hjS4akqUZSYNk7LJVsnPfr+Fe1Of2Hh6Xe73NfFSTDW9vSlWTOPw+HzGDMr30jFb8Bl0fUKUwh/nE
AIvPk2u86SdONUb0Kj0y27LyZ7B/Lr4LVAMqxEZ/+Y0qpYQLWn7f4/Hzyz7OUnoPk/BlSzp3cPF3mNUuqMEiBnIq2o4r0sWO11MUQimmSN1hCl
bz0hE55zaU+CTKVQwLpB9KS2m1ET03lw3/Pau7olkFNIUwwRhLnVvkJbZ7Rb8F22f2XZi4+nX/x4RS8X9Ftzb1rTW5qDCMU2Jbzjuw0a218y9C
3lwP8MkrxNhDRp8rG32GGHHXYi5d5lvRYGbHnwygbssGuIQMvoT7T7y8vHUE5zeDQa/xnXwhxiBDyXJDsmsekSUomoVa/M/A8WoCIbDeU0RdKN
otkufNl64tKzWXbEV4d7ms16EnwmI26PF/mfXiBJPM2Ac3AHQHrqhlR58W70c5CytJlfJD/hfOZy04hUnzE6961lrZb13SCkZxv/EIhBLvYdwG
X9OeD6km1Pa98OFtbU3Sd2/+8y5MrTNC5ZaEqyPzRXCQ1UfEqlpRk5XWUpaaNX8a5fnUFFzR7BMx2/Jp2Ghj2M34/S7p2MKNGN/FQMJ6mW+S21
JTlKkqCjN8MLneZwAwSt7hh7vJMmz5uCz7U2kQE7npUEHbfDVWNQBUrkCL9XcXk4dPKBe/jGYA0AsSPrAlMtiDL47BM4TYgBHJPE3UKZoZWIVS
BOlP4E+R1j41prHfhpRCzI37cjJ53dn47t8RUeiJHAIlVR8JOVr12iX+l9/5/rK25vjCwz8KFVPQmQ4u2fzQCcgRAjJGBBgBAZajUpIb3dcPC0
rq5YK2pNw2y3F8eyVc9lRVkEpF4mBgAVAZLgnTEC534/78wRtealSUMOBBBt+pd9LvxUF5Jb2yLHNZoDiFSA/cMZuIteakeqBVJrbJDt+Ug6Ok
cSOwPdUOdPouRcfX3AeTKn1ZIsfuEoEdSniSQpIXqQj51yaYHT6wOXTF6XuPLslUPJPeuWZ3D7Dc3C1PdPxE68+sYUdGvDcrhUA9u/rtIz1mNT
2UEP5Vsl+IexThNHWypTiXiBwwbffPJjYJeBEJVxNXJ/aS8bVyQYP57xMmc3FLAkwo81KkVQpK2v3r+ZoOreTPiXlwCNx/7T1hToUb1dhGkZMh
r10afrg7fCp6EJyJouUPc2KdYCj6lNiJYDQZSPnKiP8qBemh6JVKbHfnd+WBe99/+evRDtFX0R31OT5gtzU7bsoEaPrQv+Xc4J4nSFMlAM3gyt
fgkIWbc1TeN4LgHHfv4MAsCqSl7iSx9z9xyNyTOptt3cYCd/M1o9stwtGq/2XziaFlJSpWDI71+NGC0roFpRRxxpNDwFPILbJnA23Y9lNdSFR8
U9j29FYkWWU60Co68mMfcNdrRZ6ddhaoOCi2+7O6IFXCfO7Qkl9qyJ+biP+Mhykd1GjcvkEaJvaVycocryb+iIRsIAL6wTTYwGbX4De+1sq9b+
XGgaMK2C6eBaiwa540+Fbk6S9SWOSwyhZP/9pD8afqqp+PdaXw5xh0B+6AyDLrfVP18Mg7GHN+zq44NsyMxfnQOWqz/i7r6r5GzjRkDvVhyyTu
67vbFjSPQZxSJLw2CnTBz+NKxjuM1dQiZ6YWPkZJv9HyBbmiygWH7CEIl3ii5tGE7o9Lpf+UNzM1RVICKa35800FYnwUSQFsgfrDMan+ywl/Vl
0PdFT9Pud8/DpvNHHeWEClBQ3okAdAJiCFhrMmPrJBtOy3QDbwbkBlNfpWoEJAbMbLxJsYo+zFZRdanVLVCDgtlhDjwXgbwNQXCngouWur1koT
TeAo6+Fk5/ltGiIHV0jL1RId0r5XBEMVTp/qsPmK4iSMhA1NG/Evk90BupmvJPELgAY3Y4CwirEQi/LzjlK1GqpS5gsLRQArnr2SnVEE9FW9S5
HeZWfwswnfV/7os5rs64ORKuLkxixaQSgo38rnyh6+IHpYqUtXBNlkeibSOZhmOyhlpRSKcnTalCJU3FsAku3CrjKEanzMoVLYnSxcLrL20tIT
xTdU3M/GOrKd6mtsKQDeIyHgvALYWJcZe6jn64EAU6AoQrCuLFi/BlQTkfxMvlsXSIjMIYC0uYZrawDQ/FmfRDkQTZoYrcwusFTYVaHwmM8wvb
jvnGUejgPvb7jyrgLhbzYXRiGCNhDsfvZ90IfPy1TUxUPxPz7eUf+KsQlg1/2qC8FjzxO3Y0H6hwLpw91AdzGiFxtLF4IR4v0y4C54hY1Tglm5
0shcipYiEGYPuHUwtoTHX9CjK3VofhBM5hSpa/axgTIWxLK6kqv7ag3G1LTrLZkpLp23P0BYI2KS/CSFtBe0CobYDI1r2XlX4uO0qFvKhYArQK
o37VU1VIVhA2j/kypDy/YlrHAZotA6S38CC9sPRRaD4uAtWcGcdRmSpjDLoPzQ4gHOXb6CgiSiTdSwSZXVvcfmPS36tb+YGnwQvJfiEoqfpgA4
cZ1AOfWYujA5JrSdTQUXGZBZFDi/lPRu/NfYhFn6BAOcsjmzPGzKFqrnbX8Wzmox8/XPaun165jimOGRfQojxqxzA0RYy8nBkvWthT37wtBnPr
VOxjw3W4bfoFVUxuLOLtQGc851aueD5cqnd6WomTWaIspzpgSlcuped0djw7dpNlZjvrv3LkTulwUHmUvG62Na324V81atcSVevFXq+e1EAiE2
waNPzQL3EKCHtnQLo93aXyKnJXIO3XvdCVY5vbbPX1FlzNd16j5RJ+tfWDLcoiL5gIU5l1Ar0nhX4DgjJW+qG8b6L2CkJ/E0guqMsl1CRxE2iq
nAxUm5jkC5llMFAIMIugl2+Hh6oaGlXuvHn3x5nlALzUrY6muDGjAUmppB10SvxD2S2ZHijcW4XAPHm3aLyJnFfJJa8JPWAJzZg+o8YCClYz0t
Xa/Q319XXQlBlJhkPoldFzEd4S2WQVzPGY7t/mhnT40twn6DZXMutCc80FLFeTX/4powLpmamYxbJRjep+e+33GPJYGQrTXZoF5LL304sfPP5k
sq/T5FAR8Bljcs0v1C/HA1UulIrLWCnXGIWnJzjEpjjya+crta/IgEIaRnyKqcQe/WcdU4iaClHB1jOoQtP5Jino+v0AQGf9/SA1l9OVsCqKri
uM1jFw9mgs7P+JviTSQiJLPXdToNJtBcFIJfBem03dHJmGBc426SAxERSrcyQ2YWN79YFR/RewgUSU/o74cejFP2e1POgcvwaYZy0wxoLbMHLl
yRnEiLgJcAL+ZGnh+t3qmsri0sLC4qLsQFZ29iFTCTPPUozOqtywIjV0oyBhZUillkq+GBe4btuUNZID2xJlpVUFo7yOeLN5vbWHNdNWHnJeQz
8lrK4GQsT5GSf97JmEOo7riPF/ftdYf/xQs+F0+9Xi40s+QKJ6D4LOStvK+w7aODWhlk1Q9dLpEBFx9HyzQiPzotRe4/Vx0cgrDeN90RW6YhVU
YyDm8V4dcCSZ9qQHC699tzKY5tHn2NzlIdLeAm03ZJYrUZq5W0dQw388OFQihBwBgvLOgfZPn1zPdese256Nm5Jp9VgnjtVVfUljQ2NQD0pWOy
OHdp3Oc0Fle7Y7RbkSej+ZGZd7ZsaJrDG1ob6qqmEhsR1bh53T/c8ulmZ8rlwj7yQczyUvI11p4lLVqKk1KwVnhBAQciLhVVqW1VnQWAQYphaJ
OCS3HXvVtuuTPPCgje1gSBqpShlXxXBLK/jX4T3DN/1CLpdmkSThxMRnbY1nP5cuhYvvQl1Jo2hZqPNsg0xxMCmp1hpocuw2zIyJlRQgYnZssN
k9bs5HLzP7FZZJ7ZSrtQ2p9dT6GZbERXtSJJZIzk127NBQgyYUELxdZPB8kxs3LVysUX5vhsMRj0eiIIPd7qLjO4oWtVV6BohFpn+5XlkRXNom
4rD5XLrZqmyEkq+L/oeuVmUIF3mrcWPH+cGWq9PqFC01GZRfjjcYPI3PNBuMYk+mFFKZNZtNfrru3n6kv7FThMea0SQR9LbcrTTGEv1WzZfHUM
sFN6f8u+oJ0YM1IZ6xvL4N06dFsBduqWqiz7ATSxhbGENosMC6af9f46+mnh9NAr+1nKzsA+Nquw0PeWDWzE/7mI13TYe2FbZbJ/3doBMyqEWR
CMBLj4wBcpqMN3kvAr7OuE/aKjSp5nugkDQ6ueUBs31cMMeXmoAxGv9N7/93JvTSxbu6F2ZZ1mcGItMi9nmPr6K2dbLGmobYuH6ymoMjdNb/Iu
dMACGI4G0A15zRmc41MG01asn7DazfwcpDsevo+6Uyb/BMUflAUCG1kYUe8ILKZTKD8e4CooKixWIVMG3Ul6hmknBBq3LSJZ69PT8C8CNAZJWJ
o5lFVcGwUQgtSgUIYzi/rQgRpU5oY6pXDba7DMy4/Zy3fSTQnhL4qZ85xoRAgjBCmsSrSJvpwFnSmNFK9uveDMVn9xxtnpC5W2+GdjCCYGm8eK
cbUBY541lex1VvjmgKPXUDFVZzjWltWvu5SDTtxg5Kk2siM58r+ogqKb8cw3Zas2A9f7Ccr830EhCx6Ljfm1dTy6I0Kmjgg4+hfXN+GympcEcO
h/vWvXstlY2NZqE6F6Y1IuS2Y98pSJah988yijiUGOXTJ666JY2IzuErO/JV1saXWVKhJKcm2rapEYOU2SOxt9dNqDuzyCcw6c1zRBPqi1xw9p
s788brzzw1z7ioPF1Zo6gKrcZbKGaTPrQfWbpKd5GNr8UVpfccopytB+F7jfPcdLCwTWxmo4XfZHIG42+Ye7SObZ4T1X0iX252Rq7DqIZYyoJY
a0fZ8c7kYCOyKawbk7A3FiRg2rXzR+kOkSphCfeyEsK2qdAK07x4q5S0cJxK+0zt9mVMnlRYkKTXqpTQSGNNRSt/alZIU1xOyJ4TB0pmbdXCci
kcpVxqBPw68CJV+kqLEnWhmSBGYPzuhVqaHF7AEmFZ1RaOH0UD//a5Db/8wV4R74V9EYhnEXTlXBhsBoK8DW0tHJkuE7FOshjiyBT4H/4Wd1Ei
ld7JFeiOKVNo1WqRSMoefvmKzoHxuZLldxwtLla8cimm4ikjUgFamSUOwcXcnqKxpIcfPrQpAexrq28mURgTbVhuj5FuBUMT4tXCK2d37qQ43e
2Vg8QJuWviXGgmuuSE/LZr3gJKNjnKE3mJNMEqiEId4TvuUq/yTsZQxqXuddud3jWPn8rUjYRsLJXArGdO/TC5SqJWgDIzkVZAvoK7LfUcgjGx
qJlga1/IdfLjhtY3tTk6lZziHyCadpMyIBdkx55bGUSQAS73lln9XE75cw7s/bDzof1C4UaOKpC0jI21PNbSWOkpVgCufw8YaXja49SMqRGZLJ
FPOWSJHg/8DInYn1PwMXuKONlUAF3k9mMEBSQodl1QNDax919v0grT945/L6BFRwD3pLZP1MfKpbUxigaGbQR6XeQ/HEQMH8RCqlCRiI4eL5om
tvBehTYhoLckOweahi22sQE2Ed/jdSeteJnS6YBhW/kahcZsoZgTIuajJl9mZQfacUYs4WVbjGIATa8kA6BRNJ2oGfQoHw+VxRlN2VjP1SGybF
qy8KgfHRm5Ck3UsKInXdYhQQ+KmGrTAWLtRezEBJcdqpDcKOWRHqVpht4BT5KKyxPhryni9xUalsfdlCRINW6cwzWTn23ll7siuYjMHZEDGTvy
hqA3N0TXboHbN1Ao7PAaVYy8XIyouJeecMUdF15lrESXuQSlWQGtiU2FEIMha0cpu6QSQxIUCUXOl5aqEkv/6Otm4wrlTYJHsi66BVTmx3tg8H
+5WQKviXTdSDY7UFyCRaUSsGKHoEheLabUOgGjOwcY1lptWapS9RONJ6JBZBsRgUYRgRABWzcJSS5wtkzFNsNAeHuD4LvxwP/KOGcXHBaZP/kC
7IOR214hSmlqbjzdy7Ajz/E2hU8rDEm+8T2mZjdB2uslRkymWC2KQL/qHr5kSMZGpbWwUMqyXem9Cq4XTmbjm+QO2cSXIVDlOeshno3wOHQ+hz
Jsy+u4a4ij9AkxNTI5ynpVVgyfxh2hBoatiFZNFCWqZJqSE170bm+1VSAPGfUEtF4LOkMnozgFqRuqjguf/f0r7RMBFSiXFhnPDijrA7mnMgZC
BYZBepT3z9OL6IM7GJDl0pOFz03Za/U1inxQYVXOW1TF0zC72KmM4o2YN4D7o7jYCn6L8SA3ngfJpTJX1V6pSg1OFyXoUIwoRx2ByFYC0GKj75
05u5l/FeQ3Z9+DYEtXyQzOKnGpEc2gy+WH6IlU2noq5rhVPLLXpsJka5459SMPomMw4vnoLU2cDruXtxOWRk7eQ8FQkL8d+p6PXYtN0f2G/FUN
oGK4WDgAyGCHYsTtqWeNqTh8u5AukQdMa7652jdgyt3tuQ+sZW67iBwU20p5+aGHmxRyg9pAWV95R+PrrNA6fYECAVJUIAEWFGPAZ+kmIpV+EP
O8BE//X0wwLu5LGqOUhHg4yltVgWloDThVng0F7ZT6ehhXVlBoZqqh7astcUxLnIGWSAYjZpFbEeE5v5gDLNZ+pZJHLLJRYaglmfHcERcbT8an
9Rn3e/EXW3PvY8bcVt5OQLlE/QQwLTfc6OSKi6EN0YSKlILpLrgOHINj88tcm7JkBiySsUhtrihYfrerstqoJRY1wgSirr2kLxYyzA0twGLh+x
/TuQsX2Ww8bHtMwITchCQdvW4/zPzficMyoIegj73F0W8lxgHRdpsf3JR81Q3L7KgTRDkk1qwKQ409jWIYGUfbZSZUDYF8+QKQTsGl3eChkZ+z
UYAzKKmyphPXXBpb/Wb+RllPuCNdYinHUMEvVonAcwFZkIhIuQ3+ccj3Oi+ES0B5gXFlrQOxIBzXYcixCL07nrNSE5k5LRMdkli1T5Ybk6FgsP
SNe5dnwDkYPyIYBAdsrAyOiEhZOg8IyKMQjN6LI5RaT22QPVepWOywyqBGr/bP7p1zWdqBP4/yNs654KpNOvZ9y3DarfLQvpY7FpwLrvna8Aty
DUhviWw/KQNeAD875c1VKeDlDZjc38r7HMTdYrN3TV+DLHgB/AeqWRE5uQuTyS9B69LRoSaw+5Teb4C/nHhvySLYIw97YeR7aYK9ATB8bhtU22
NFx4ydq7KgWvpXzx2c3e0wrtp7AYhukXvwk4y0ZZwXnjOVpJZkwHNgV7S79nEPdRPmD6P8T17o0PWQsGcx6kXiiOdFdWf4lbKLyv3JJiB4FZh5
NwuadhxDFhxJgEATVp7WHXCGQgEmIYIhR+88rRjhmMR0FTfPuDteIftQOZ/SbRPxeEkKPimse1b78TYBj0gZi+VyMV5HE93sNBze3vIfGDdnIg
kh5NQYpJWlezf3uFEJsiY2mxoOruUBc3RWVo4PZX6vwsp9Ev9wN0gHwFCrjUVxvkpQu7OxLCUxqNIypUkCkzTRsHqpd2m3HxHZBhElZWowxrgy
KzRcA45Bkun0bakGCoixNXgzlTVXoKsXC+BhOTQLYYRgOtpjuPWv76TUIs1qHl0aJJrPeE9uWEnW/YljsLTfgK/XtZ6DIOngdAhw5D5IXQfIVl
dZXGmRFzp1bCBE3BeptMC+GeQvxcBq4eLvAqtnt7Y1NPjJx1RP+s+sOilc3faGEfS5H/w7JRVqOc3jaXEgHFk9vckCBn7wzX4FdT6+tGle7N19
NBLP4K/9tp4ku1A5TC1Gh5EAXfbuKJeE2kjnSElWchGOEmSuST80Ql5MvZz1JHqjKo1UJmD2+F+8lND7WRIV7EyoupAuYC+laVeBZE6WEj5eC8
r20jnqEHV5v4PetbO4qISXSRaW8RLJsPSjF80ydLVK079ZtcrZvrRzGaF7RXWJlmY9nqV7PMOTGc8pvI3XsmRDlxAPSBgNcARus3lGGxA9bHmY
EjC0suNy3DYgOFYHrgse//714hwD0F5000piAVVASh8DCx5/4kc3RASsdilfYEH7gpTCf22jpMYrKR0QE6IlYHBYVQSNkmxqRk+7Ms3zEFnT+D
j0mqyZ9nvOKDR4yEOYch8jSFasa3Vdk0ZaisiSBKalG5IoMBTdGEGsaWhNtdmUBYFj7zmSbCIqKaGa0/WDcZSqOgcCHE61GXLXo1ITDQuhhcpu
h0Qmdz7sABnd+Hn2eWEkOGeu4PsgHb2R5Odn4ATLWrhKk0kZrdxj4DNjKUyEiCNiKcclfwPAX4l52EVaGAa6zcrkojYcktDWnC8C6WeuLV4fZV
2fesz70FgbE7tLhnnTdOpbcyZGoif59A9unmaT0ZXG1oxS7xkZfW0Wpt84Mldx8565UGM7dm/FGMDvkQ5XOx/ux7Yu/H8X4WIdFx6huEEBcNts
DUc/vZDz/7809Dn6HCYKp1YZ1Tj5vSLp0ObT1ES0WCyREZI8w7XIV7fktAbZULWxV/Fxw7bF7e2DUrgPxyOQoPgMadWVFUnigUwknSnxvMqhSf
k1mYW/rjFEOlQ6qVzGIXSgIRdK8uPb8gYZuhlRU2aorv5le0Rrctc0YajQKKOONaD+LhzyPlenNcsdQaE9e+R5KbWy9tW/THablLMikcgEX4qc
RwFD9eKhqoVQGEJ+vN6kEvoiVkSBOsXrPfizHE6sZV1d3am01OsFAYsGtrGopflBxd2ezyq7+BGdF2KfSeIX/Mb607QPjs6rjHdIjxxSndDhIn
RwwaD+KeigTdKA5HhdQWsEFlqcUut1dyq3n5pbbyTtb86c6uh7f8u1A1JAHfSB8nO9fwOgIUJ/8vKzYHxB+EsQM4S78jQB/vc4+Td7sUHXx18C
KEvkVg5Lrx2U3XT/tR/9o8hGEKZYxE+mqDTdz4+P51NrNX7vTCY+yjGf3qzKIrm2uqk30KWl6cSDACAByGBBMUwrfdmQIAjN439HXBi/xksNgD
Lvz2vh+DXai25Bepp9NOv7WLL/Lkd7k17ITjtZf9XsG3fMDQF6/waU9APmJNkoPQAa6jGjvB087Kaem3ai0pGyBnt4O7OmpDg0utCfV/hcGUj0
TymAbXzP13w9sW+9x294TD+XwfrIyWewdOkNZ0JIvGoaimXHMmuVMpNKfI5cFH2yfMPIYF5ySP1mMOgAyp4nkLCoIWrOy/tUOev3y58x48/mv1
/I1PJsEGUStZotjqsvedvMmYB6ECACNRgiQYAS6ruJ+UDwSPhSnsdlsbuyAhifjwXq6wPIsNTo2NiPMxnRbzSy0zsKCKQ3VasZt2vgHg00A3qK
dJslS/cgBa+3AAkmnO9NehcPGOcO6j8oYj69DIoseufLS9qde+ix82duuKxAmxE8c13b14xPh3nN6iR4cwqUzaEXFIzGIuXHOf2ebrVMLvQ8s2
s4uojHXIeztUyXacmBLrpYF7xmXd1XDse4QVIqCzTtXit3+VyJLu9QX7srTpt0i3F0fLbDg35u5uILO3U3fTD0uYHznNWMv8wEoT3ZzmY3NFOD
tqG8A5bVGWKa4owQceb7CUDQ0fEdENtBY3jnmzmJ5Apgt4GXf1T+2kxjmBpNkbv7RAS1IUFVLYaCUKhAjdGSmKIrzAqGgun08v8eUhuhWSmFmq
r8lUJ5QxUKUR6b2jfcjXXUXkgeWUSQpnZaPsZQSfYvFZ2ifBK55+rljqCWrUh1UrVYiIs2z7BHpUJlNOK24xRrG7318zJJGGkpkBVkEkE6lCm0
6us16uxTLjEh1u97DbE3GjsgHRpdohvb4HsfDfEp8m839Rs8lx32JufJUShXtcVJWqbwDP5eWabAwet15pCSGFYeZ5JZMPcy430EHyhQuv8eOH
/uTHT/l/DmFwBf/FLWA/DDiZl225a3uis8HwE8FACBb+ZhOUeuBLOegXckX8KS1BeE24W6DJjvD6Z7CvcoO1uWzvsTNm+JMAEJi66jxw2hELRu
IMaDFCc0pR9PoxsLFwmuPJn01AlMyzKYGAZ2ZtbVVQ8uRiFM/kI3cVSKqi8KheqfqOahoG4ib/zK6mHPMyYGVsvB6lNQCQx8UPRo5B1pJBMVmh
S4xEcoRrbAvGxCzXcnixOHGSQaOa7AicAq2K2mp5UFMxUkuM40FwjCQe6IZCrICRYfz2sEWhN3qMkgga4KygtTroz+l2nJI09zXRcn8dcyqier
RFYb82DdIhtbObA2cDNezkxlDNAFfmiAJKiBAITAY3enizriPSiFvExkzZt5ZhpLmlyVUvK8xbReeEU0zo3CNZrlhK3WPsXbDWJ5t3R7wDPszs
Dc4/PExHrZoxG+8dxPWw5BDdk8T7g4PXydiSrwxY6InQHEN7SUuzrgbAzkEWjKuTHRnsXcIbdwYdB/sPDWaoxkV78ppTAtrlAFVUhaYCP3ulRC
7e3lkrl53XLkQ02HrSCyHMQeHHsvR1Q+rGLBOjj6NrSp7KUS6BJqQAXMTc1LoRm6Uu/ye7eXzV2JoN17LTLTukooXADin0jY+YTvZWAaHAVMfn
d+Y3cYCBHZAVUq2JMjqhMAbxFIXx8EJMk2SOyLjBByw2br41mv4CSBW3IpY1KS/w4rGXkgbJiSTqcjZq7Ik8GTg+EMsyKelEeV3P4EQnGcfsCT
cjrhgU6dhFM0uxUOCfksnKbRznCGnJXhLEUfhHMo9IXzhJrDBRy14QoqrnAlKlPCVcT4rJpyMPIaVGBLLV4zQbM8M00wVZNJfJo05D2nq1MHky
kwwTFlXVncnGMuwyaQtbRrCOcqFjd4R0iUL1PnNTGIwR6RolAE4WPM8lpWuQiUYuWzzMBLqCKENba1hWuyxD4yYgYXK2tJnXWa1StrLlKUaI7N
mJilsMXpGrSUq2KVeWi6GUS2UMHOwjY47evoNAHFAnKOqJK+wCsVmVLBs+CyecVEjmrUtWUUygXqKsqyoGRaTE58UuHmDLOQ4C3At6xgQKW5QZ
Ow6ywTWUxyJmYVonP+FGFTEILmcw+bx6qedhjhSF5QfCW7D7MkgXb7g+NlE60wyUof0dIJ07vLoM4+BxxkZBLP7JDDjjgKC/5bQt3+enbHHNfg
pI+tslqiB5Ikf7OozCmn9brPSOWSxu2+UbI1BWxye92v+VEOnxa57vGLYFE77RvQu50102xzQuAoRSGK8U2mPrxzlZpngYXm+8kia5R5qFyFSm
+rUm2xVm2WqBEyWq0+W43xne9xv9WV/o2i/jeWkIYsviQlkJSEkpaMZCUXO07c0HjxEyRMlDhJ0uKSJU+RMlXqNLbrt9RQtOnSw8uYjNhiaSKz
DIHrqfzsH29i4FGQHlPxWNZaJxONkF2N5+H1r/+st8FGm/zpLzvtQiSgTQynesO73vGeDuPc0WkHskzwuq5gmPztsUcoKMl9aqkJMmJBkcnZSs
heYkkll5IjZ6m5fCDL+8657LwLepL2dVLkN+EgXOgXHYpaQdQytUh2bmclzh490OY4LUvL6wJpzZz75duK2mi2LMKX+naYW/H5htbJaM79dI3E
hs7gaM9eZ0QreiGBNudCwp5Fp+DkW+TLUHNemogEvl8qJ6WZSq8QKVR9oeqniBRd8vEogSYCRYdKoZlCIdBJh6pDodDM58rTxG5GeWnMcjdE7e
MeHK7tJYUbuqEFPgEcenRii3T0wpyuQZncn720tLj6HI4H85qmHPYrkjTxQndbl6kNBq6THdjIh7jM/fVm3G9NIC+l1oZzQWTbyYJ5zErL0vqR
HnCVsg8QpwmPbg/SNlHWUotv4ssVuggAAAA=
""",
}


iniciar_vigilante()

if __name__ == "__main__":
    # Solo para probar en tu compu. En Render se usa gunicorn.
    app.run(port=5000, debug=True)