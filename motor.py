#!/usr/bin/env python3
"""Motor de precios de bitDrop para Raspberry Pi.

Cada ejecucion:
1. Descarga las ultimas ofertas publicadas por el bot (ofertas.json) y los
   precios tech/gaming del feed publico de Chollometro. Cada fuente es
   independiente: si una falla, la otra se guarda igual.
2. Guarda en SQLite solo los precios nuevos o cambiados (historial
   comprimido: una fila por cambio, no por comprobacion), agrupando el
   mismo producto aunque el titulo cambie de capitalizacion o espacios.
3. Genera comparador.json de forma atomica con minimo, maximo, media y
   veredicto por producto, una pagina HTML fija por producto
   (producto/<slug>.html, para que Google indexe cada producto),
   sitemap.xml y feed.xml (RSS con los 30 productos mas recientes);
   publica en la web solo los archivos cambiados, en un
   unico commit, si hay clave limitada, y avisa a IndexNow (Bing y
   otros buscadores) de las URLs publicas cambiadas.
4. Una vez por semana deja una copia de seguridad de la base de datos
   (se conservan las 4 ultimas).
5. Vigilancia de productos populares (aprobada por Taras el 2026-12-27):
   reexamina TODO el historial, no solo el feed de hoy, buscando caidas
   excepcionales (minimo historico con 3+ muestras o mas del 40 % por
   debajo del precio habitual/media). Maximo una candidata al dia y sin
   repetir producto en 14 dias. La candidata se guarda SOLO en local
   (datos/alerta-candidata.json) y se registra en el log: la Pi no
   publica en Telegram (el token vive en el bot de GitHub) y nada sale
   solo hasta que Taras vea la primera prueba y apruebe la via de
   publicacion. Prueba sin consumir cupo:
   python3 motor.py --vigilancia-prueba

Sin dependencias externas: solo la libreria estandar de Python 3.
El bot de GitHub sigue publicando; la Pi solo observa y recuerda.
"""
import base64
import glob
import hashlib
import html
import json
import os
import re
import sqlite3
import statistics
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

BASE = os.path.expanduser("~/bitdrop-motor")
DB = os.path.join(BASE, "datos", "precios.db")
SALIDA = os.path.join(BASE, "datos", "comparador.json")
COPIAS = os.path.join(BASE, "datos", "copias")
FUENTE = "https://tarasnk3.github.io/bitdrop-web/ofertas.json"
FEED = "https://www.chollometro.com/rss/nuevos"
CATEGORIAS = ("gaming", "electr", "inform", "tecnolog", "audio", "móvil", "movil")
REINTENTOS = 3
ESPERAS = (2, 5, 10)  # segundos entre reintentos
SITIO = "https://tarasnk3.github.io/bitdrop-web/"
TELEGRAM = "https://t.me/bitdrop_es"
# Bot de alertas «Avísame si baja»: el boton de la ficha de producto
# enlaza aqui con ?start=avisa_<clave>_<centimos> (ver enlace_avisa).
BOT_TELEGRAM = "https://t.me/bitDrop_es_bot"
# Enlaces de invitacion por fuente (medicion de suscriptores, 2026-12-29).
TELEGRAM_COMPARADOR = "https://t.me/+W1N7kF4DdyQyYWQ0"
TELEGRAM_GUIAS = "https://t.me/+ZzpTSQPT1sVjMGU0"
OG_IMAGEN = SITIO + "og-image.png"
# Guias evergreen (carpeta guia/): el motor las regenera desde los datos
# actuales y las publica en el mismo commit cuando cambian.
GUIAS = (
    "guia/auriculares-calidad-precio.html",
    "guia/juegos-ps5-baratos.html",
    "guia/perifericos-gaming-oferta.html",
)
# Guias manuales de temporada: el motor no las regenera ni las borra
# (el diff nunca borra guia/*); solo las lista en el sitemap.
GUIAS_MANUALES = ("guia/rebajas-enero.html",)
# Paginas fijas que el motor lista en el sitemap (alertas.html es estatica).
PAGINAS_FIJAS = GUIAS + GUIAS_MANUALES + ("alertas.html",)
REPO = "tarasnk3/bitdrop-web"
# Clave IndexNow: publica por diseno (vive en <clave>.txt en la web),
# no es un secreto. Sirve para avisar a Bing y otros buscadores.
INDEXNOW_CLAVE = "b88a2dab249c7624838e770edd089d62"
INDEXNOW_HOST = "tarasnk3.github.io"
INDEXNOW_API = "https://api.indexnow.org/indexnow"


def log(mensaje):
    ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ahora}] {mensaje}", flush=True)


def descargar(url, cabeceras=None):
    """Descarga con reintentos y espera creciente ante fallos de red."""
    ultimo_error = None
    for intento in range(REINTENTOS):
        try:
            req = urllib.request.Request(url, headers=cabeceras or {})
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            ultimo_error = e
            if intento < REINTENTOS - 1:
                espera = ESPERAS[min(intento, len(ESPERAS) - 1)]
                log(f"descarga fallida ({e}); reintento en {espera}s")
                time.sleep(espera)
    raise ultimo_error


def descargar_ofertas():
    datos = descargar(FUENTE, {"User-Agent": "bitDrop-motor/1.0"})
    ofertas = json.loads(datos.decode("utf-8"))
    return ofertas if isinstance(ofertas, list) else []


def descargar_feed():
    """Precios tech/gaming del feed publico de Chollometro (tienda y precio)."""
    datos = descargar(FEED, {"User-Agent": "Mozilla/5.0 bitDrop-motor/1.0"})
    raiz = ET.fromstring(datos)
    ns = {"pepper": "http://www.pepper.com/rss"}
    ofertas = []
    for item in raiz.iter("item"):
        categoria = (item.findtext("category") or "").lower()
        if not any(c in categoria for c in CATEGORIAS):
            continue
        mercader = item.find("pepper:merchant", ns)
        if mercader is None:
            continue
        precio_txt = (mercader.get("price") or "").replace("€", "").strip()
        precio_txt = precio_txt.replace(".", "").replace(",", ".")
        try:
            precio = float(precio_txt)
        except ValueError:
            continue
        titulo = (item.findtext("title") or "").strip()
        enlace = (item.findtext("link") or "").split("?")[0]
        if titulo and precio > 0:
            ofertas.append({
                "titulo": titulo,
                "precio": precio,
                "tienda": mercader.get("name", ""),
                "enlace": enlace,
            })
    return ofertas


def titulo_visible(titulo):
    """Titulo limpio para mostrar: espacios colapsados, resto intacto."""
    return re.sub(r"\s+", " ", titulo or "").strip()


def _sin_acentos(texto):
    texto = unicodedata.normalize("NFD", (texto or "").lower())
    return "".join(c for c in texto if not unicodedata.combining(c))


def clave_titulo(titulo):
    """Clave por titulo: sin acentos, minusculas y sin puntuacion.

    Asi «Auriculares Sony» y «auriculares  sony» son el mismo producto,
    pero se conserva el titulo visible mas reciente para mostrarlo.
    Tambien es la base del slug (estable y legible, nunca el ASIN).
    """
    return re.sub(r"[^a-z0-9]+", " ", _sin_acentos(titulo_visible(titulo))).strip()


def id_externo(url):
    """Identificador estable de tienda desde la URL, si lo hay.

    Amazon: ASIN en /dp/XXXXXXXXXX o /gp/product/XXXXXXXXXX.
    PcComponentes: el slug final de la URL de producto (sin query),
    que es estable aunque el titulo cambie de redaccion.
    Devuelve None si la URL no trae identificador fiable (p. ej.
    enlaces de Chollometro, que no identifican el producto).
    """
    url = (url or "").strip()
    if not url:
        return None
    partes = urllib.parse.urlsplit(url)
    host = partes.netloc.lower()
    if "amazon." in host:
        m = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})(?:[/?]|$)",
                      partes.path, re.IGNORECASE)
        if m:
            return "asin:" + m.group(1).upper()
    if host == "pccomponentes.com" or host.endswith(".pccomponentes.com"):
        ruta = partes.path.strip("/")
        # URLs de producto: /<slug> o /<categoria>/<slug>; se descartan
        # secciones genericas sin producto concreto.
        if ruta and "/" not in ruta and len(ruta) >= 8:
            return "pcc:" + ruta.lower()
    return None


def clave_producto(titulo, url=None):
    """Clave de agrupacion: ASIN/ID de tienda si la URL lo trae.

    Asi el mismo producto con titulos distintos (variantes de funda,
    redacciones del feed) comparte historial. Sin identificador en la
    URL se agrupa por titulo normalizado, como antes.
    """
    return id_externo(url) or clave_titulo(titulo)


# --- Limpieza de titulos basura del feed ---
# Reglas conservadoras (titulares de Chollometro, no productos):
#  - precio dentro del titulo: «... por 19,99 €», «desde 1,69 €»,
#    «a mitad en Sudafrica: X 15,31 €, Y 7,93 €». Un «€» suelto sin
#    cifra delante no descarta (podria ser especificacion rara).
#  - region extranjera de tienda digital: «en Sudafrica», «en Turquia»,
#    «en Argentina»... (precios que no aplican a Espana).
#  - reclamo con exclamaciones: «¡VUELVEN!», «¡OFERTA!» al principio o
#    palabras de titular («chollo», «ganga», «rebajas» como reclamo).
#  - dos productos unidos con precios: «TMNT ... y WWE 2K26 ...» solo
#    se descarta si ademas lleva precio en el titulo (un «y» normal en
#    un nombre de producto no descarta nada).
_REGIONES_EXTRANJERAS = (
    "sudafrica", "turquia", "argentina", "brasil", "mexico", "colombia",
    "chile", "peru", "india", "ucrania", "rusia",
)
_RE_PRECIO_TITULO = re.compile(
    r"(\d+[.,]\d{2}|\d+)\s*€|€\s*\d|\bdesde\s+\d", re.IGNORECASE)
_RE_RECLAMO = re.compile(
    r"^\s*[¡!]|[¡!]\s*(vuelven|oferta|chollo|ganga|rebajas|corre|"
    r"ultimas unidades|precio minimo)", re.IGNORECASE)


def es_titulo_basura(titulo):
    """True si el titulo es un titular de oferta, no un producto."""
    texto = titulo_visible(titulo)
    if not texto:
        return True
    plano = _sin_acentos(texto)
    if _RE_PRECIO_TITULO.search(texto):
        return True
    if any(f" en {region}" in plano for region in _REGIONES_EXTRANJERAS):
        return True
    if _RE_RECLAMO.search(texto):
        return True
    return False


def limpiar_titulo(titulo, maximo=110):
    """Recorta titulos muy largos a lo esencial sin romper el nombre.

    Corta por el primer separador fuerte (— , | , ;) que deje un nombre
    razonable; si no hay, corta por palabra antes del limite.
    """
    texto = titulo_visible(titulo)
    if len(texto) <= maximo:
        return texto
    for sep in (" — ", " – ", " | ", "; "):
        corte = texto.find(sep, 40)
        if 40 <= corte <= maximo:
            return texto[:corte].strip()
    corte = texto.rfind(" ", 0, maximo)
    return (texto[:corte] if corte > 40 else texto[:maximo]).strip(" ,-")


# --- Menu comun de navegacion ---
MENU_CSS = (
    ".menu{display:flex;gap:6px;flex-wrap:wrap;margin:0 0 22px;"
    "font-size:15px;font-weight:700}"
    ".menu a{color:var(--muted);text-decoration:none;padding:7px 12px;"
    "border:1px solid var(--border);border-radius:999px}"
    ".menu a:hover{color:var(--text);border-color:#35507a}"
)


def menu_html(prefijo="", telegram=TELEGRAM):
    """Cabecera identica en todas las secciones.

    prefijo: '' en la raiz, '../' desde guia/ y producto/.
    """
    inicio = prefijo or "./"
    return (
        '<nav class="menu" aria-label="Secciones de bitDrop">'
        f'<a href="{inicio}">Inicio</a>'
        f'<a href="{prefijo}comparador.html">Comparador</a>'
        f'<a href="{prefijo}index.html#guias">Guías</a>'
        f'<a href="{prefijo}alertas.html">Sigue los precios</a>'
        f'<a href="{telegram}">Telegram</a>'
        "</nav>"
    )


def abrir_db():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    con = sqlite3.connect(DB, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA busy_timeout=10000")
    con.execute(
        "CREATE TABLE IF NOT EXISTS precios ("
        "id INTEGER PRIMARY KEY, producto TEXT NOT NULL, tienda TEXT, "
        "precio_eur REAL NOT NULL, url TEXT, "
        "visto_en TEXT NOT NULL DEFAULT (datetime('now')))"
    )
    columnas = [f[1] for f in con.execute("PRAGMA table_info(precios)")]
    if "clave" not in columnas:
        con.execute("ALTER TABLE precios ADD COLUMN clave TEXT")
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_precios_clave ON precios (clave, id)"
    )
    # Rellena la clave de filas antiguas creadas antes de esta version.
    for fila_id, producto in con.execute(
        "SELECT id, producto FROM precios WHERE clave IS NULL OR clave=''"
    ).fetchall():
        con.execute(
            "UPDATE precios SET clave=? WHERE id=?",
            (clave_titulo(producto), fila_id),
        )
    # Migracion segura a clave por ASIN/ID: las filas antiguas guardan la
    # URL, asi que se reagrupan sin perder historial. Idempotente: las
    # claves ya migradas empiezan por asin:/pcc: y se saltan.
    for fila_id, url in con.execute(
        "SELECT id, url FROM precios WHERE url IS NOT NULL AND url<>'' "
        "AND clave NOT LIKE 'asin:%' AND clave NOT LIKE 'pcc:%'"
    ).fetchall():
        ident = id_externo(url)
        if ident:
            con.execute(
                "UPDATE precios SET clave=? WHERE id=?", (ident, fila_id))
    con.commit()
    return con


def copia_semanal(con):
    """Copia de seguridad semanal de la BD; conserva las 4 ultimas."""
    try:
        os.makedirs(COPIAS, exist_ok=True)
        existentes = sorted(glob.glob(os.path.join(COPIAS, "precios-*.db")))
        if existentes:
            ultima = datetime.fromtimestamp(os.path.getmtime(existentes[-1]))
            if datetime.now() - ultima < timedelta(days=7):
                return
        destino = os.path.join(
            COPIAS, f"precios-{datetime.now().strftime('%Y%m%d')}.db"
        )
        if not os.path.exists(destino):
            copia = sqlite3.connect(destino)
            with copia:
                con.backup(copia)
            copia.close()
            log(f"copia de seguridad creada: {os.path.basename(destino)}")
        existentes = sorted(glob.glob(os.path.join(COPIAS, "precios-*.db")))
        for vieja in existentes[:-4]:
            os.remove(vieja)
    except Exception as e:
        log(f"copia de seguridad no realizada: {e}")


def _precio_valido(valor):
    return (
        isinstance(valor, (int, float))
        and not isinstance(valor, bool)
        and valor > 0
    )


def guardar(con, ofertas):
    nuevos = 0
    for o in ofertas:
        if not isinstance(o, dict):
            continue
        titulo = titulo_visible(o.get("titulo"))
        precio = o.get("precio")
        if not titulo or not _precio_valido(precio):
            continue
        if es_titulo_basura(titulo):
            continue  # titular del feed, no un producto
        titulo = limpiar_titulo(titulo)
        tienda = titulo_visible(o.get("tienda"))
        enlace = (o.get("enlace") or "").strip()
        clave = clave_producto(titulo, enlace)
        anterior = o.get("precio_anterior")
        if _precio_valido(anterior) and anterior > precio:
            ya = con.execute(
                "SELECT 1 FROM precios WHERE clave=? AND ABS(precio_eur-?)<0.005 LIMIT 1",
                (clave, float(anterior)),
            ).fetchone()
            if not ya:
                con.execute(
                    "INSERT INTO precios (producto, tienda, precio_eur, url, clave) "
                    "VALUES (?,?,?,?,?)",
                    (titulo, tienda, float(anterior), enlace, clave),
                )
                nuevos += 1
        fila = con.execute(
            "SELECT precio_eur FROM precios WHERE clave=? ORDER BY id DESC LIMIT 1",
            (clave,),
        ).fetchone()
        if fila and abs(fila[0] - precio) < 0.005:
            continue  # mismo precio que la ultima vez: no duplicar
        con.execute(
            "INSERT INTO precios (producto, tienda, precio_eur, url, clave) "
            "VALUES (?,?,?,?,?)",
            (titulo, tienda, float(precio), enlace, clave),
        )
        nuevos += 1
    con.commit()
    return nuevos


def veredicto(actual, minimo, media, muestras):
    if muestras < 3:
        return "pocos datos todavia"
    if actual <= minimo * 1.02:
        return "buen precio: cerca de su minimo"
    if actual < media:
        return "precio correcto: por debajo de su media"
    return "espera: por encima de su media"


def _fnv1a(texto):
    """Hash FNV-1a de 32 bits en hexadecimal (8 digitos).

    Se usa para desambiguar slugs porque el JavaScript de comparador.html
    puede replicarlo exactamente igual sin librerias.
    """
    h = 0x811C9DC5
    for b in texto.encode("utf-8"):
        h ^= b
        h = (h * 0x01000193) & 0xFFFFFFFF
    return format(h, "08x")


def slug_base(clave):
    """Slug seguro desde la clave del producto (maximo 80 caracteres)."""
    slug = (clave or "").replace(" ", "-").strip("-")[:80].strip("-")
    return slug or "producto"


def asignar_slugs(productos):
    """Asigna a cada producto su slug unico y determinista.

    Si dos productos distintos dan el mismo slug base (p. ej. titulos
    muy largos que se truncan igual), se anade a ambos un hash corto de
    su clave completa. La misma logica vive en comparador.html.
    """
    grupos = {}
    for p in productos:
        clave = clave_titulo(p.get("producto", ""))
        p["_clave"] = clave
        grupos.setdefault(slug_base(clave), []).append(p)
    for base, grupo in grupos.items():
        if len(grupo) == 1:
            grupo[0]["slug"] = base
        else:
            for p in grupo:
                p["slug"] = f"{base}-{_fnv1a(p['_clave'])}"
    # Ultimo recurso ante colisiones residuales: sufijo numerico estable.
    vistos = {}
    for p in sorted(
        productos,
        key=lambda x: (x["_clave"], x.get("url") or "", x.get("producto") or ""),
    ):
        slug = p["slug"]
        if slug in vistos:
            vistos[slug] += 1
            p["slug"] = f"{slug}-{vistos[slug]}"
        else:
            vistos[slug] = 1
    for p in productos:
        del p["_clave"]
    return productos


def url_valida(url):
    """Solo se enlazan URLs http/https con host."""
    try:
        partes = urllib.parse.urlsplit((url or "").strip())
    except ValueError:
        return None
    if partes.scheme in ("http", "https") and partes.netloc:
        return (url or "").strip()
    return None


def es_afiliado(url):
    """True solo si el enlace lleva afiliado propio demostrable.

    Amazon con tag= y PcComponentes directo. Los enlaces de Chollometro
    no son de afiliado nuestro aunque la tienda sea Amazon.
    """
    url = url_valida(url)
    if not url:
        return False
    partes = urllib.parse.urlsplit(url)
    host = partes.netloc.lower()
    if host == "pccomponentes.com" or host.endswith(".pccomponentes.com"):
        return True
    if "amazon." in host:
        return "tag=" in partes.query
    return False


def formato_eur(valor):
    texto = f"{float(valor):,.2f}"  # 1,234.56
    texto = texto.replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{texto} €"


_VEREDICTOS = {
    "pocos datos todavia": "Pocos datos todavía",
    "buen precio: cerca de su minimo": "Buen precio: cerca de su mínimo",
    "precio correcto: por debajo de su media":
        "Precio correcto: por debajo de su media",
    "espera: por encima de su media": "Espera: por encima de su media",
}


def veredicto_visible(p):
    """Veredicto con acentos para la pagina (en el JSON va sin acentos)."""
    return _VEREDICTOS.get(p.get("veredicto"), p.get("veredicto") or "")


def _grafica_svg(historial):
    precios = [float(x) for x in (historial or []) if _precio_valido(x)]
    if len(precios) < 2:
        return ""
    minimo, maximo = min(precios), max(precios)
    rango = (maximo - minimo) or 1
    puntos = " ".join(
        f"{i / (len(precios) - 1) * 100:.1f},{34 - (v - minimo) / rango * 30:.1f}"
        for i, v in enumerate(precios)
    )
    return (
        '<svg viewBox="0 0 100 38" width="100%" height="64" role="img" '
        'aria-label="Gráfico del historial de precios" '
        'style="display:block;margin:10px 0">'
        f'<polyline points="{puntos}" fill="none" stroke="#2dd4bf" '
        'stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round"/>'
        "</svg>"
    )


def enlace_avisa(p):
    """Enlace del boton «Avísame si baja»: (url, con_payload).

    Codificacion del payload de /start (la misma que parsea el listener
    de la Pi): ``avisa_<clave>_<centimos>`` con guiones en vez de dos
    puntos: ``asin:<ASIN>`` -> ``amazon-<ASIN>``, ``pcc:<resto>`` ->
    ``pcc-<resto>`` y, si la clave es el titulo normalizado, el slug.
    Solo se incluye payload si cabe en los 64 caracteres de Telegram, el
    charset es el de enlace profundo (A-Za-z0-9_-) y el precio entra en
    el rango que acepta el listener (1..10_000_000 centimos); si no,
    enlace al bot sin payload, que explica como crear la alerta.
    """
    clave = (p.get("clave") or "").strip()
    if not clave:
        # Productos construidos fuera de generar_comparador: se deriva la
        # clave de la URL como haria clave_producto; sin id, slug.
        clave = id_externo(p.get("url")) or ""
    if clave.startswith("asin:") or clave.startswith("amazon:"):
        resto = clave.split(":", 1)[1]
        codificada = "amazon-" + resto
        clave_valida = bool(re.fullmatch(r"[A-Za-z0-9]{10}", resto))
    elif clave.startswith("pcc:"):
        resto = clave[len("pcc:"):]
        codificada = "pcc-" + resto
        clave_valida = len(resto) >= 3 and bool(
            re.fullmatch(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", resto))
    else:
        codificada = p.get("slug") or ""
        clave_valida = len(codificada) >= 3 and bool(
            re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", codificada))
    actual = p.get("precio_actual")
    centimos = int(round(float(actual) * 100)) if _precio_valido(actual) else 0
    payload = f"avisa_{codificada}_{centimos}"
    if (clave_valida and 1 <= centimos <= 10_000_000 and len(payload) <= 64
            and re.fullmatch(r"[A-Za-z0-9_-]+", payload)):
        return f"{BOT_TELEGRAM}?start={payload}", True
    return BOT_TELEGRAM, False


def pagina_producto(p):
    """HTML estatico de un producto: precio hoy, minimo y veredicto."""
    nombre = titulo_visible(p.get("producto", "Producto"))
    slug = p["slug"]
    canonical = f"{SITIO}producto/{slug}.html"
    actual = float(p["precio_actual"])
    minimo = float(p["minimo"])
    maximo = float(p["maximo"])
    media = float(p["media"])
    muestras = int(p.get("muestras") or 0)
    puntuacion = p.get("puntuacion")
    tienda = titulo_visible(p.get("tienda", ""))
    enlace = url_valida(p.get("url"))
    afiliado = es_afiliado(enlace)
    actualizado = str(p.get("actualizado") or "")[:16]
    veredicto = veredicto_visible(p)
    esc = html.escape

    titulo = f"{nombre}: precio hoy y mínimo histórico | bitDrop"
    descripcion = (
        f"{nombre} cuesta hoy {formato_eur(actual)}"
        + (f" en {tienda}" if tienda else "")
        + f". Mínimo visto: {formato_eur(minimo)}; media: "
        f"{formato_eur(media)}. {veredicto}. Historial real de bitDrop."
    )
    if len(descripcion) > 300:
        descripcion = descripcion[:297].rstrip() + "…"

    oferta = {
        "@type": "Offer",
        "price": f"{actual:.2f}",
        "priceCurrency": "EUR",
        # Sin disponibilidad: no sabemos el stock en tiempo real.
    }
    if enlace:
        oferta["url"] = enlace
    datos_ld = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": nombre,
        "url": canonical,
        "description": descripcion,
        "offers": oferta,
    }
    json_ld = (
        json.dumps(datos_ld, ensure_ascii=False)
        .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    )

    url_avisa, avisa_con_payload = enlace_avisa(p)
    boton_avisa = (
        f'<a class="cta secondary" href="{esc(url_avisa, quote=True)}" '
        'rel="noopener">🔔 Avísame si baja</a>'
    )
    if avisa_con_payload:
        linea_avisa = (
            "Al pulsar «Iniciar» en el bot queda creada la alerta: te "
            f"avisaremos si baja de {formato_eur(actual)}."
        )
    else:
        linea_avisa = (
            "Abre el bot y pulsa «Iniciar»: te explicará cómo crear la "
            "alerta de bajada de este producto."
        )
    if enlace:
        rel = "nofollow sponsored noopener" if afiliado else "nofollow noopener"
        aviso = (
            "Enlace de afiliado: si compras a través de él, bitDrop puede "
            "recibir una comisión sin coste extra para ti. "
            if afiliado else ""
        ) + "Precio sujeto a cambios; comprueba el precio final en la tienda."
        boton = (
            f'<p style="margin-top:18px"><a class="cta" href="{esc(enlace, quote=True)}" '
            f'rel="{rel}">Ver oferta{(" en " + esc(tienda)) if tienda else ""}</a> '
            f"{boton_avisa}</p>"
            f'<p class="aviso">{esc(linea_avisa)}</p>'
            f'<p class="aviso">{esc(aviso)}</p>'
        )
    else:
        boton = (
            '<p class="aviso">Precio sujeto a cambios. Ahora mismo no tenemos '
            "un enlace directo válido a la tienda.</p>"
            f'<p style="margin-top:18px">{boton_avisa}</p>'
            f'<p class="aviso">{esc(linea_avisa)}</p>'
        )

    minimo_html = (
        ' <span class="badge">🔥 mínimo histórico</span>'
        if p.get("es_minimo_historico") else ""
    )
    puntuacion_html = (
        f" · <strong>Puntuación bitDrop: {int(puntuacion)}/100</strong>"
        if puntuacion is not None
        else " · <strong>Puntuación bitDrop: sin datos aún</strong>"
    )
    return f"""<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(titulo)}</title>
<meta name="description" content="{esc(descripcion, quote=True)}">
<meta name="theme-color" content="#0b1220">
<meta property="og:title" content="{esc(titulo, quote=True)}">
<meta property="og:description" content="{esc(descripcion, quote=True)}">
<meta property="og:type" content="product">
<meta property="og:url" content="{esc(canonical, quote=True)}">
<meta property="og:locale" content="es_ES">
<meta property="og:image" content="{OG_IMAGEN}">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:image" content="{OG_IMAGEN}">
<link rel="canonical" href="{esc(canonical, quote=True)}">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'%3E%3Crect width='100' height='100' rx='22' fill='%230b1220'/%3E%3Cpath d='M55 8 22 56h22l-8 36 42-52H54z' fill='%23ffb020'/%3E%3C/svg%3E">
<style>
:root{{color-scheme:dark;--bg:#0b1220;--card:#131c2e;--text:#eef3fb;--muted:#b8c6dc;--accent:#ffb020;--accent2:#2dd4bf;--border:#22365a}}
*{{box-sizing:border-box}}
body{{margin:0;font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:radial-gradient(900px 500px at 80% -10%,#1d3a5f,transparent),var(--bg);color:var(--text)}}
.wrap{{max-width:760px;margin:0 auto;padding:28px 18px 56px}}
.logo{{font-size:15px;letter-spacing:.14em;text-transform:uppercase;color:var(--accent2);font-weight:700}}
h1{{font-size:clamp(26px,5vw,40px);line-height:1.15;margin:12px 0}}
.card{{background:var(--card);border:1px solid var(--border);border-radius:18px;padding:22px;margin-top:22px}}
.card p{{color:var(--muted);line-height:1.6;margin:6px 0}}
.price{{font-size:34px;font-weight:800;color:var(--text)}}
.verdict{{display:inline-block;font-weight:800;border-radius:999px;padding:5px 12px;background:#0f2e2a;color:var(--accent2)}}
.badge{{display:inline-block;font-weight:800;border-radius:999px;padding:5px 12px;background:#3a2a00;color:var(--accent)}}
.cta{{display:inline-block;background:var(--accent);color:#1a1200;font-weight:800;padding:14px 22px;border-radius:999px;text-decoration:none}}
.cta.secondary{{background:transparent;color:var(--text);border:1px solid #35507a}}
.aviso{{font-size:14px}}
a{{color:var(--accent2)}}
footer{{color:var(--muted);margin-top:38px;line-height:1.6;font-size:14px}}
{MENU_CSS}
</style>
<script type="application/ld+json">{json_ld}</script>
</head>
<body>
<main class="wrap">
{menu_html("../", TELEGRAM_COMPARADOR)}
<header>
<div class="logo">bitDrop · Comparador</div>
<h1>{esc(nombre)}: precio hoy y mínimo histórico</h1>
</header>
<section class="card" aria-label="Precio e historial">
<p><span class="verdict">{esc(veredicto)}</span>{minimo_html}</p>
<p><span class="price">{esc(formato_eur(actual))}</span>{(" en " + esc(tienda)) if tienda else ""}</p>
<p>Mínimo visto: <strong>{esc(formato_eur(minimo))}</strong> · Media: {esc(formato_eur(media))} · Máximo: {esc(formato_eur(maximo))}</p>
{_grafica_svg(p.get("historial"))}
<p>{muestras} {"precio guardado" if muestras == 1 else "precios guardados"} en nuestro historial{puntuacion_html}.</p>
<p>Última actualización: {esc(actualizado)} (UTC). Nuestro motor revisa precios cada hora y guarda solo los cambios, sin precios inventados.</p>
{boton}
</section>
<section class="card" aria-label="Recibir chollos">
<h2 style="margin-top:0">¿Quieres que te avisemos de chollos así?</h2>
<p>En el canal de Telegram publicamos pocas ofertas al día, solo con descuento demostrado y foto de producto.</p>
<p style="margin-top:14px"><a class="cta" href="{TELEGRAM_COMPARADOR}">Unirme gratis en Telegram</a>
<a class="cta secondary" href="../comparador.html">Comparar otro precio</a></p>
</section>
<footer>
<p><a href="../">bitDrop</a> · <a href="../comparador.html">Comparador ¿es buen precio?</a> · <a href="../index.html#guias">Guías</a> · <a href="../alertas.html">Sigue los precios</a> · Canal de Telegram: <a href="{TELEGRAM}">@bitdrop_es</a></p>
</footer>
</main>
</body>
</html>
"""


def sitemap_xml(productos):
    """Sitemap con portada, comparador y una URL por producto."""
    fechas = [str(p.get("actualizado") or "")[:10] for p in productos]
    ultima = max(fechas) if fechas else datetime.now(timezone.utc).date().isoformat()
    lineas = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
        f"  <url><loc>{SITIO}</loc><lastmod>{ultima}</lastmod>"
        "<changefreq>daily</changefreq><priority>1.0</priority></url>",
        f"  <url><loc>{SITIO}comparador.html</loc><lastmod>{ultima}</lastmod>"
        "<changefreq>daily</changefreq><priority>0.9</priority></url>",
    ]
    for pagina in PAGINAS_FIJAS:
        lineas.append(
            f"  <url><loc>{SITIO}{pagina}</loc><lastmod>{ultima}</lastmod>"
            "<changefreq>weekly</changefreq><priority>0.8</priority></url>"
        )
    for p in sorted(productos, key=lambda x: x["slug"]):
        fecha = str(p.get("actualizado") or ultima)[:10]
        loc = html.escape(f"{SITIO}producto/{p['slug']}.html")
        lineas.append(
            f"  <url><loc>{loc}</loc><lastmod>{fecha}</lastmod>"
            "<changefreq>daily</changefreq><priority>0.7</priority></url>"
        )
    lineas.append("</urlset>")
    return "\n".join(lineas) + "\n"


def _fecha_rfc822(actualizado):
    """'2026-12-23 09:17:02' (UTC) -> fecha RFC 822 para RSS."""
    try:
        fecha = datetime.strptime(
            str(actualizado)[:19], "%Y-%m-%d %H:%M:%S"
        ).replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        fecha = datetime.now(timezone.utc)
    return fecha.strftime("%a, %d %b %Y %H:%M:%S +0000")


def feed_xml(productos):
    """RSS 2.0 con los 30 productos mas recientes del comparador.

    Sin marcas de tiempo propias: lastBuildDate es la actualizacion del
    producto mas reciente, asi el feed solo cambia cuando cambian los
    datos y no fuerza commits cada hora.
    """
    recientes = sorted(
        productos, key=lambda p: str(p.get("actualizado") or ""), reverse=True
    )[:30]
    esc = html.escape
    ultima = recientes[0].get("actualizado") if recientes else None
    lineas = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">',
        "<channel>",
        "<title>bitDrop | Chollos Tech — precios recientes</title>",
        f"<link>{SITIO}</link>",
        "<description>Productos tech vigilados por bitDrop: precio actual, "
        "mínimo histórico y veredicto de comprar o esperar, con historial "
        "real de precios en España.</description>",
        "<language>es-ES</language>",
        f'<atom:link href="{SITIO}feed.xml" rel="self" '
        'type="application/rss+xml"/>',
        f"<lastBuildDate>{_fecha_rfc822(ultima)}</lastBuildDate>",
    ]
    for p in recientes:
        nombre = titulo_visible(p.get("producto", "Producto"))
        enlace = f"{SITIO}producto/{p['slug']}.html"
        tienda = titulo_visible(p.get("tienda", ""))
        descripcion = (
            f"{formato_eur(float(p['precio_actual']))}"
            + (f" en {tienda}" if tienda else "")
            + f". Mínimo visto: {formato_eur(float(p['minimo']))}; "
            f"media: {formato_eur(float(p['media']))}. "
            f"{veredicto_visible(p)}."
        )
        lineas += [
            "<item>",
            f"<title>{esc(nombre)}: {esc(formato_eur(float(p['precio_actual'])))}</title>",
            f"<link>{esc(enlace)}</link>",
            f'<guid isPermaLink="true">{esc(enlace)}</guid>',
            f"<description>{esc(descripcion)}</description>",
            f"<pubDate>{_fecha_rfc822(p.get('actualizado'))}</pubDate>",
            "</item>",
        ]
    lineas += ["</channel>", "</rss>"]
    return "\n".join(lineas) + "\n"


# --- Guias evergreen regeneradas por el motor ---
# Mismos criterios que las guias estaticas originales: productos de la
# categoria ordenados por puntuacion (sin datos = -1), ahorro frente a
# la media y precio; maximo 12. Si una categoria baja de 5 productos,
# la guia no se genera y se conserva la publicada anteriormente.
GUIAS_DEF = (
    {
        "ruta": "guia/auriculares-calidad-precio.html",
        "titulo": "Mejores auriculares calidad-precio hoy según su historial de precios",
        "intro": "Auriculares que nuestro motor ha visto en oferta en España, "
                 "ordenados por puntuación bitDrop: precio de hoy frente a "
                 "su mínimo y su media reales, sin descuentos inventados. "
                 "Si el veredicto dice «pocos datos», es que aún estamos "
                 "acumulando historial de ese modelo.",
        "claves": ("auricular", "cascos", "freebuds", "earbuds", "airpods"),
        "excluir": (),
    },
    {
        "ruta": "guia/juegos-ps5-baratos.html",
        "titulo": "Juegos de PS5 baratos hoy según su historial de precios",
        "intro": "Juegos de PlayStation 5 que nuestro motor ha visto en "
                 "oferta en España, con precio de hoy, mínimo visto y "
                 "veredicto. Antes de comprar, entra en la ficha de cada "
                 "juego y comprueba si está cerca de su mínimo o si "
                 "compensa esperar.",
        "claves": ("ps5", "playstation 5"),
        "excluir": ("consola", "mando", "dualshock", "dualsense", "funda"),
    },
    {
        "ruta": "guia/perifericos-gaming-oferta.html",
        "titulo": "Periféricos gaming en oferta hoy: ratones, teclados y más",
        "intro": "Ratones, teclados y periféricos gaming que nuestro motor "
                 "ha visto en oferta en España, ordenados por puntuación "
                 "bitDrop frente a su historial real de precios. Sin "
                 "precios tachados inventados: solo lo que hemos visto.",
        "claves": ("raton", "teclado", "auricular", "microfono", "cascos"),
        "excluir": (),
    },
)
GUIA_MINIMO = 5
GUIA_MAXIMO = 12


def _en_categoria(p, definicion):
    plano = _sin_acentos(titulo_visible(p.get("producto", "")))
    if any(x in plano for x in definicion["excluir"]):
        return False
    return any(c in plano for c in definicion["claves"])


def seleccionar_guia(productos, definicion):
    elegidos = [p for p in productos if _en_categoria(p, definicion)]
    elegidos.sort(key=lambda p: (
        -(p["puntuacion"] if p.get("puntuacion") is not None else -1),
        -(p.get("ahorro_vs_media_pct") or 0),
        float(p["precio_actual"]),
    ))
    return elegidos[:GUIA_MAXIMO]


def pagina_guia(definicion, elegidos):
    """HTML de una guia con los datos actuales (misma estructura que
    las guias estaticas originales, con menu comun)."""
    esc = html.escape
    titulo = definicion["titulo"]
    intro = definicion["intro"]
    canonical = SITIO + definicion["ruta"]
    fecha = max(str(p.get("actualizado") or "")[:10] for p in elegidos)
    descripcion = intro[:297].rstrip() + "…" if len(intro) > 300 else intro
    datos_ld = {
        "@context": "https://schema.org",
        "@type": "ItemList",
        "name": titulo,
        "url": canonical,
        "itemListElement": [
            {"@type": "ListItem", "position": i + 1,
             "name": titulo_visible(p.get("producto", "")),
             "url": f"{SITIO}producto/{p['slug']}.html"}
            for i, p in enumerate(elegidos)
        ],
    }
    json_ld = (
        json.dumps(datos_ld, ensure_ascii=False)
        .replace("<", "\\u003c").replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    tarjetas = []
    for p in elegidos:
        nombre = titulo_visible(p.get("producto", "Producto"))
        tienda = titulo_visible(p.get("tienda", ""))
        puntuacion = p.get("puntuacion")
        puntuacion_txt = (
            f"<strong>{int(puntuacion)}/100</strong>"
            if puntuacion is not None else "<strong>sin datos aún</strong>"
        )
        aviso = "Precio sujeto a cambios" + (
            " · Enlace de afiliado en su ficha."
            if es_afiliado(p.get("url")) else "."
        )
        tarjetas.append(
            f'<article class="card"><h2><a href="../producto/{p["slug"]}.html">'
            f"{esc(nombre)}</a></h2>\n"
            f'<p><span class="price">{esc(formato_eur(float(p["precio_actual"])))}</span>'
            f'{(" en " + esc(tienda)) if tienda else ""}</p>\n'
            f"<p>Mínimo visto: <strong>{esc(formato_eur(float(p['minimo'])))}</strong>"
            f" · Media: {esc(formato_eur(float(p['media'])))}"
            f" · Puntuación bitDrop: {puntuacion_txt}</p>\n"
            f'<p><span class="verdict">{esc(veredicto_visible(p))}</span></p>\n'
            f'<p><a class="cta secondary" href="../producto/{p["slug"]}.html">'
            "Precio e historial</a></p>\n"
            f'<p class="aviso">{esc(aviso)}</p></article>'
        )
    return f"""<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(titulo)} | bitDrop</title>
<meta name="description" content="{esc(descripcion, quote=True)}">
<meta name="theme-color" content="#0b1220">
<meta property="og:title" content="{esc(titulo, quote=True)} | bitDrop">
<meta property="og:description" content="{esc(descripcion, quote=True)}">
<meta property="og:type" content="article">
<meta property="og:url" content="{esc(canonical, quote=True)}">
<meta property="og:locale" content="es_ES">
<meta property="og:image" content="{OG_IMAGEN}">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:image" content="{OG_IMAGEN}">
<link rel="canonical" href="{esc(canonical, quote=True)}">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'%3E%3Crect width='100' height='100' rx='22' fill='%230b1220'/%3E%3Cpath d='M55 8 22 56h22l-8 36 42-52H54z' fill='%23ffb020'/%3E%3C/svg%3E">
<style>
:root{{color-scheme:dark;--bg:#0b1220;--card:#131c2e;--text:#eef3fb;--muted:#b8c6dc;--accent:#ffb020;--accent2:#2dd4bf;--border:#22365a}}
*{{box-sizing:border-box}}
body{{margin:0;font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:radial-gradient(900px 500px at 80% -10%,#1d3a5f,transparent),var(--bg);color:var(--text)}}
.wrap{{max-width:860px;margin:0 auto;padding:28px 18px 56px}}
.logo{{font-size:15px;letter-spacing:.14em;text-transform:uppercase;color:var(--accent2);font-weight:700}}
h1{{font-size:clamp(28px,5vw,44px);line-height:1.15;margin:12px 0}}
.lead{{color:var(--muted);line-height:1.6;font-size:18px}}
.card{{background:var(--card);border:1px solid var(--border);border-radius:18px;padding:20px;margin-top:16px}}
.card h2{{margin:0 0 8px;font-size:20px;line-height:1.35}}
.card h2 a{{color:var(--text);text-decoration:none}}
.card p{{color:var(--muted);line-height:1.6;margin:6px 0}}
.price{{font-size:28px;font-weight:800;color:var(--text)}}
.verdict{{display:inline-block;font-weight:800;border-radius:999px;padding:5px 12px;background:#0f2e2a;color:var(--accent2)}}
.cta{{display:inline-block;background:var(--accent);color:#1a1200;font-weight:800;padding:14px 22px;border-radius:999px;text-decoration:none}}
.cta.secondary{{background:transparent;color:var(--text);border:1px solid #35507a;padding:10px 18px}}
.aviso{{font-size:14px}}
a{{color:var(--accent2)}}
footer{{color:var(--muted);margin-top:38px;line-height:1.6;font-size:14px}}
{MENU_CSS}
</style>
<script type="application/ld+json">{json_ld}</script>
</head>
<body>
<main class="wrap">
{menu_html("../", TELEGRAM_GUIAS)}
<header>
<div class="logo">bitDrop · Guías</div>
<h1>{esc(titulo)}</h1>
<p class="lead">{esc(intro)}</p>
<p class="lead">Datos del comparador bitDrop, actualizado el {esc(fecha)}. Nuestro motor revisa precios cada hora y regenera esta guía con los últimos precios vistos; pueden haber cambiado.</p>
</header>
{chr(10).join(tarjetas)}
<section class="card">
<h2>¿Quieres que te avisemos de chollos así?</h2>
<p>En el canal de Telegram publicamos pocas ofertas al día, solo con descuento demostrado y foto de producto.</p>
<p><a class="cta" href="{TELEGRAM_GUIAS}">Unirme gratis en Telegram</a> <a class="cta secondary" href="../comparador.html">Comparar un precio</a></p>
</section>
<footer>
<p><a href="../">bitDrop</a> · <a href="../comparador.html">Comparador ¿es buen precio?</a> · <a href="../alertas.html">Sigue los precios</a> · Canal de Telegram: <a href="{TELEGRAM}">@bitdrop_es</a></p>
</footer>
</main>
</body>
</html>
"""


def construir_guias(productos):
    """Ruta -> bytes de cada guia con productos suficientes.

    Si una categoria baja del minimo, su guia no se incluye en los
    archivos: la publicada anteriormente se conserva tal cual (el
    diff nunca borra guia/*).
    """
    asignar_slugs(productos)
    guias = {}
    for definicion in GUIAS_DEF:
        elegidos = seleccionar_guia(productos, definicion)
        if len(elegidos) >= GUIA_MINIMO:
            guias[definicion["ruta"]] = pagina_guia(
                definicion, elegidos).encode("utf-8")
    return guias


def construir_archivos(productos, comparador_bytes):
    """Archivos publicables: ruta en el repo -> contenido en bytes."""
    asignar_slugs(productos)
    archivos = {"comparador.json": comparador_bytes}
    for p in productos:
        archivos[f"producto/{p['slug']}.html"] = pagina_producto(p).encode("utf-8")
    archivos["sitemap.xml"] = sitemap_xml(productos).encode("utf-8")
    archivos["feed.xml"] = feed_xml(productos).encode("utf-8")
    archivos.update(construir_guias(productos))
    return archivos


def escribir_local(archivos):
    """Copia local en ~/bitdrop-motor/datos (comparador.json ya existe)."""
    destino = os.path.join(BASE, "datos")
    os.makedirs(os.path.join(destino, "producto"), exist_ok=True)
    os.makedirs(os.path.join(destino, "guia"), exist_ok=True)
    for ruta, contenido in archivos.items():
        if ruta == "comparador.json":
            continue
        completa = os.path.join(destino, ruta)
        temporal = completa + ".tmp"
        with open(temporal, "wb") as f:
            f.write(contenido)
        os.replace(temporal, completa)


def generar_comparador(con):
    productos = []
    claves = [f[0] for f in con.execute(
        "SELECT DISTINCT clave FROM precios WHERE clave IS NOT NULL AND clave<>''"
    )]
    for clave in claves:
        filas = con.execute(
            "SELECT producto, precio_eur, tienda, url, visto_en FROM precios "
            "WHERE clave=? ORDER BY id",
            (clave,),
        ).fetchall()
        precios = [f[1] for f in filas]
        titulo, actual, tienda, url, visto = filas[-1]
        if es_titulo_basura(titulo):
            continue  # titular antiguo del feed: fuera del comparador
        titulo = limpiar_titulo(titulo)
        minimo, maximo = min(precios), max(precios)
        media = round(statistics.mean(precios), 2)
        productos.append({
            "producto": titulo,
            # Clave de agrupacion (asin:/pcc:/titulo normalizado): la usa
            # el boton «Avísame si baja» de la ficha y el listener de la
            # Pi para casar la suscripcion con este producto exacto.
            "clave": clave,
            "tienda": tienda,
            "url": url,
            "precio_actual": actual,
            "minimo": minimo,
            "maximo": maximo,
            "media": media,
            "muestras": len(precios),
            "historial": precios[-30:],
            # Sin 3 muestras no hay puntuacion honesta: null, y la web
            # muestra «sin datos aun» en vez de un numero inventado.
            "puntuacion": (
                max(0, min(100, round(50 + ((media - actual) / media * 200 if media else 0) + (15 if actual <= minimo else 0))))
                if len(precios) >= 3 else None
            ),
            "es_minimo_historico": len(precios) >= 3 and actual <= minimo,
            "ahorro_vs_media_pct": round((media - actual) / media * 100, 1) if media else 0,
            "veredicto": veredicto(actual, minimo, media, len(precios)),
            "actualizado": visto,
        })
    productos.sort(key=lambda p: p["actualizado"], reverse=True)
    asignar_slugs(productos)
    datos = {
        "generado": datetime.now(timezone.utc).isoformat(),
        "productos": productos,
    }
    # Escritura atomica: nunca queda un comparador.json a medias.
    temporal = SALIDA + ".tmp"
    with open(temporal, "w", encoding="utf-8") as f:
        json.dump(datos, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temporal, SALIDA)
    return datos


def _peticion_github(api, cabeceras, cuerpo=None, metodo=None):
    ultimo_error = None
    for intento in range(REINTENTOS):
        try:
            req = urllib.request.Request(
                api,
                data=json.dumps(cuerpo).encode("utf-8") if cuerpo is not None else None,
                headers=cabeceras,
                method=metodo or ("PUT" if cuerpo is not None else "GET"),
            )
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            ultimo_error = e
            if intento < REINTENTOS - 1:
                time.sleep(ESPERAS[min(intento, len(ESPERAS) - 1)])
    raise ultimo_error


def blob_sha(contenido):
    """SHA de blob git de un contenido, para comparar sin descargar."""
    cabecera = f"blob {len(contenido)}\0".encode("ascii")
    return hashlib.sha1(cabecera + contenido).hexdigest()


def diff_archivos(archivos, remotos, productos_remotos=None):
    """Que hay que subir y borrar frente al arbol remoto.

    archivos: ruta -> bytes deseados. remotos: ruta -> sha de blob.
    Si solo cambio el timestamp de comparador.json (los productos son
    los mismos), no se publica. Las paginas de producto que ya no
    existen se borran para no dejar huerfanas.
    """
    cambiados = {}
    for ruta, contenido in archivos.items():
        if remotos.get(ruta) == blob_sha(contenido):
            continue
        if ruta == "comparador.json" and productos_remotos is not None:
            try:
                local = json.loads(contenido.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                local = {}
            if local.get("productos") == productos_remotos:
                continue
        cambiados[ruta] = contenido
    borrados = sorted(
        ruta for ruta in remotos
        if ruta.startswith("producto/") and ruta.endswith(".html")
        and ruta not in archivos
    )
    return cambiados, borrados


def urls_indexnow(cambiados):
    """URLs publicas a avisar a IndexNow segun los archivos cambiados.

    Paginas de producto nuevas/modificadas tal cual; si cambio
    comparador.json se avisa la pagina del comparador, y si cambio
    index.html, la portada. sitemap.xml no se avisa (no es contenido).
    """
    urls = []
    for ruta in sorted(cambiados):
        if (ruta.startswith("producto/") or ruta.startswith("guia/")) \
                and ruta.endswith(".html"):
            urls.append(SITIO + ruta)
        elif ruta == "comparador.json":
            urls.append(SITIO + "comparador.html")
        elif ruta == "index.html":
            urls.append(SITIO)
    return urls[:10000]  # limite de IndexNow por peticion


def _post_indexnow(cuerpo):
    """POST a la API de IndexNow; devuelve el codigo HTTP."""
    req = urllib.request.Request(
        INDEXNOW_API,
        data=json.dumps(cuerpo).encode("utf-8"),
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "bitDrop-motor/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status


def avisar_indexnow(cambiados):
    """Avisa a IndexNow de las URLs cambiadas; nunca rompe la ejecucion."""
    urls = urls_indexnow(cambiados)
    if not urls:
        return "IndexNow: sin URLs que avisar"
    cuerpo = {
        "host": INDEXNOW_HOST,
        "key": INDEXNOW_CLAVE,
        "keyLocation": f"{SITIO}{INDEXNOW_CLAVE}.txt",
        "urlList": urls,
    }
    try:
        estado = _post_indexnow(cuerpo)
    except Exception as e:
        log(f"IndexNow no avisado: {e}")
        return "IndexNow: fallo al avisar (ver log)"
    return f"IndexNow: {len(urls)} URLs avisadas (HTTP {estado})"


def publicar_archivos(archivos):
    """Publica los archivos cambiados en UN commit (Git Data API).

    La clave vive en ~/.config/bitdrop-motor/token (permisos 600), nunca
    en el codigo ni en los logs. Sin clave, el motor solo guarda en
    local. Si nada cambio, no se crea ningun commit.
    """
    ruta_token = os.path.expanduser("~/.config/bitdrop-motor/token")
    if not os.path.exists(ruta_token):
        return "sin clave: solo local"
    with open(ruta_token, encoding="utf-8") as f:
        token = f.read().strip()
    if not token:
        return "clave vacia: solo local"
    cabeceras = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "bitDrop-motor/1.0",
        "Content-Type": "application/json",
    }
    api = f"https://api.github.com/repos/{REPO}"

    def pedir(ruta, cuerpo=None, metodo=None):
        respuesta = _peticion_github(api + ruta, cabeceras, cuerpo, metodo)
        return json.loads(respuesta.decode("utf-8")) if respuesta else {}

    ref = pedir("/git/ref/heads/main")
    head = ref["object"]["sha"]
    commit = pedir(f"/git/commits/{head}")
    arbol = pedir(f"/git/trees/{commit['tree']['sha']}?recursive=1")
    if arbol.get("truncated"):
        raise RuntimeError("arbol remoto truncado; no se publica a ciegas")
    remotos = {
        e["path"]: e["sha"] for e in arbol.get("tree", []) if e.get("type") == "blob"
    }
    productos_remotos = None
    if "comparador.json" in remotos:
        try:
            blob = pedir(f"/git/blobs/{remotos['comparador.json']}")
            remoto = json.loads(
                base64.b64decode(blob.get("content", "")).decode("utf-8")
            )
            productos_remotos = remoto.get("productos")
        except Exception as e:
            log(f"no se pudo leer el comparador remoto: {e}")
    cambiados, borrados = diff_archivos(archivos, remotos, productos_remotos)
    if not cambiados and not borrados:
        return "sin cambios: nada que publicar"
    entradas = []
    for ruta in sorted(cambiados):
        blob = pedir("/git/blobs", {
            "content": base64.b64encode(cambiados[ruta]).decode("ascii"),
            "encoding": "base64",
        }, "POST")
        entradas.append({
            "path": ruta, "mode": "100644", "type": "blob", "sha": blob["sha"],
        })
    for ruta in borrados:
        entradas.append({
            "path": ruta, "mode": "100644", "type": "blob", "sha": None,
        })
    nuevo_arbol = pedir("/git/trees", {
        "base_tree": commit["tree"]["sha"], "tree": entradas,
    }, "POST")
    nuevo_commit = pedir("/git/commits", {
        "message": "Actualizar comparador y paginas de producto desde la Raspberry Pi",
        "tree": nuevo_arbol["sha"],
        "parents": [head],
    }, "POST")
    pedir("/git/refs/heads/main", {"sha": nuevo_commit["sha"]}, "PATCH")
    # Solo tras publicar de verdad se avisa a los buscadores.
    aviso = avisar_indexnow(cambiados)
    return (
        f"publicado en un commit: {len(cambiados)} archivos"
        + (f", {len(borrados)} borrados" if borrados else "")
        + f"; {aviso}"
    )


# ── Vigilancia de productos populares (2026-12-27) ──────────────────
# Lista acordada: Echo, AirPods, mandos PS5/Xbox, SSD y relojes
# inteligentes. Se busca sobre el titulo normalizado (sin acentos).
VIGILANCIA_POPULARES = (
    "echo dot", "echo spot", "echo pop", "echo show", "echo studio",
    "airpods", "dualsense", "mando ps5", "mando playstation",
    "mando xbox", "ssd", "smartwatch", "reloj inteligente",
)
VIGILANCIA_AHORRO_MINIMO_PCT = 40.0   # mas del 40 % bajo el habitual
VIGILANCIA_PRECIO_MINIMO = 15.0       # mismo ticket minimo que el bot
VIGILANCIA_DIAS_SIN_REPETIR = 14
VIGILANCIA_ESTADO = os.path.join(BASE, "datos", "vigilancia-estado.json")
VIGILANCIA_CANDIDATA = os.path.join(BASE, "datos", "alerta-candidata.json")


def es_popular(titulo):
    texto = _sin_acentos(titulo or "")
    return any(p in texto for p in VIGILANCIA_POPULARES)


def motivo_excepcional(p):
    """Motivo si la caida es excepcional, o None. Sin inventar datos:
    minimo historico exige 3+ muestras y precio por debajo de la media
    (una serie plana no es una caida); la via del 40 % compara contra
    la media guardada, que es el precio habitual que conocemos."""
    actual = p.get("precio_actual")
    media = p.get("media")
    if not _precio_valido(actual) or not _precio_valido(media):
        return None
    if actual < VIGILANCIA_PRECIO_MINIMO:
        return None
    ahorro = (media - actual) / media * 100
    if ahorro > VIGILANCIA_AHORRO_MINIMO_PCT:
        return f"{ahorro:.0f}% por debajo de su precio habitual"
    if (p.get("muestras", 0) >= 3 and p.get("es_minimo_historico")
            and actual < media):
        return "minimo historico en nuestro historial"
    return None


def seleccionar_candidata(productos, estado, hoy):
    """La mejor candidata de hoy o None. Respeta maximo una al dia y
    no repetir producto en 14 dias (estado: {ultima_fecha, productos})."""
    if (estado or {}).get("ultima_fecha") == hoy.isoformat():
        return None
    vistos = (estado or {}).get("productos") or {}
    candidatas = []
    for p in productos or []:
        if not es_popular(p.get("producto")):
            continue
        motivo = motivo_excepcional(p)
        if not motivo:
            continue
        clave = p.get("slug") or clave_titulo(p.get("producto", ""))
        ultima = vistos.get(clave)
        if ultima:
            try:
                dias = (hoy - datetime.strptime(ultima, "%Y-%m-%d").date()).days
            except ValueError:
                dias = VIGILANCIA_DIAS_SIN_REPETIR
            if dias < VIGILANCIA_DIAS_SIN_REPETIR:
                continue
        media = p.get("media") or p.get("precio_actual")
        ahorro = (media - p["precio_actual"]) / media * 100 if media else 0
        candidatas.append((ahorro, clave, motivo, p))
    if not candidatas:
        return None
    candidatas.sort(key=lambda c: c[0], reverse=True)
    ahorro, clave, motivo, p = candidatas[0]
    return {
        "fecha": hoy.isoformat(),
        "clave": clave,
        "producto": p.get("producto"),
        "tienda": p.get("tienda"),
        "url": p.get("url"),
        "precio_actual": p.get("precio_actual"),
        "precio_habitual_media": p.get("media"),
        "minimo": p.get("minimo"),
        "muestras": p.get("muestras"),
        "ahorro_vs_media_pct": round(ahorro, 1),
        "motivo": motivo,
        "slug": p.get("slug"),
        # La publicacion sigue necesitando foto valida y el filtro de
        # calidad del bot; la Pi solo detecta, no publica.
        "estado": "candidata_sin_publicar",
    }


def _leer_json(ruta, defecto):
    try:
        with open(ruta, encoding="utf-8") as f:
            datos = json.load(f)
        return datos if isinstance(datos, dict) else defecto
    except (OSError, ValueError):
        return defecto


def _escribir_json_atomico(ruta, datos):
    os.makedirs(os.path.dirname(ruta), exist_ok=True)
    temporal = ruta + ".tmp"
    with open(temporal, "w", encoding="utf-8") as f:
        json.dump(datos, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temporal, ruta)


def vigilancia(productos, hoy=None, prueba=False):
    """Evalua el historial completo. En modo prueba no consume el cupo
    del dia ni marca el producto: sirve para ensenar la primera prueba
    a Taras antes de que nada se publique solo."""
    hoy = hoy or datetime.now().date()
    estado = _leer_json(VIGILANCIA_ESTADO, {})
    candidata = seleccionar_candidata(productos, estado, hoy)
    populares = [p for p in (productos or []) if es_popular(p.get("producto"))]
    if candidata and not prueba:
        estado["ultima_fecha"] = hoy.isoformat()
        estado.setdefault("productos", {})[candidata["clave"]] = hoy.isoformat()
        _escribir_json_atomico(VIGILANCIA_ESTADO, estado)
        _escribir_json_atomico(VIGILANCIA_CANDIDATA, candidata)
    return {
        "prueba": prueba,
        "fecha": hoy.isoformat(),
        "productos_vigilados": len(populares),
        "candidata": candidata,
    }


def vigilancia_prueba():
    datos = _leer_json(SALIDA, {})
    resultado = vigilancia(datos.get("productos") or [], prueba=True)
    print(json.dumps(resultado, ensure_ascii=False, indent=1))
    return resultado


def main():
    if "--vigilancia-prueba" in sys.argv[1:]:
        vigilancia_prueba()
        return
    con = abrir_db()
    ofertas = []
    for nombre, fuente in (
        ("ofertas del bot", descargar_ofertas),
        ("feed de Chollometro", descargar_feed),
    ):
        try:
            recibidas = fuente()
            ofertas.extend(recibidas)
            log(f"{nombre}: {len(recibidas)} ofertas")
        except Exception as e:
            log(f"{nombre} no disponible: {e}")
    nuevos = guardar(con, ofertas)
    datos = generar_comparador(con)
    try:
        vig = vigilancia(datos["productos"])
        if vig["candidata"]:
            c = vig["candidata"]
            log(f"vigilancia: candidata SIN publicar {c['producto']} "
                f"{c['precio_actual']} EUR ({c['motivo']}); "
                f"guardada en datos/alerta-candidata.json")
        else:
            log(f"vigilancia: {vig['productos_vigilados']} populares, "
                "sin caida excepcional hoy")
    except Exception as e:
        log(f"vigilancia no evaluada: {e}")
    copia_semanal(con)
    con.close()
    total = len(datos["productos"])
    try:
        with open(SALIDA, "rb") as f:
            archivos = construir_archivos(datos["productos"], f.read())
        escribir_local(archivos)
    except Exception as e:
        log(f"error generando paginas de producto: {e}")
        archivos = None
    if archivos is None:
        estado = "sin publicar (fallo local)"
    else:
        try:
            estado = publicar_archivos(archivos)
        except Exception as e:
            estado = f"error al publicar: {e}"
    log(f"OK ofertas={len(ofertas)} precios_nuevos={nuevos} productos={total} {estado}")


if __name__ == "__main__":
    main()
