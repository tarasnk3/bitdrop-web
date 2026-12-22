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
   veredicto por producto, y lo publica en la web si hay clave limitada.
4. Una vez por semana deja una copia de seguridad de la base de datos
   (se conservan las 4 ultimas).

Sin dependencias externas: solo la libreria estandar de Python 3.
El bot de GitHub sigue publicando; la Pi solo observa y recuerda.
"""
import base64
import glob
import json
import os
import re
import sqlite3
import statistics
import time
import unicodedata
import urllib.error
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


def clave_producto(titulo):
    """Clave de agrupacion: sin acentos, minusculas y sin puntuacion.

    Asi «Auriculares Sony» y «auriculares  sony» son el mismo producto,
    pero se conserva el titulo visible mas reciente para mostrarlo.
    """
    texto = unicodedata.normalize("NFD", titulo_visible(titulo).lower())
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", texto).strip()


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
            (clave_producto(producto), fila_id),
        )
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
        clave = clave_producto(titulo)
        tienda = titulo_visible(o.get("tienda"))
        enlace = (o.get("enlace") or "").strip()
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
        minimo, maximo = min(precios), max(precios)
        media = round(statistics.mean(precios), 2)
        productos.append({
            "producto": titulo,
            "tienda": tienda,
            "url": url,
            "precio_actual": actual,
            "minimo": minimo,
            "maximo": maximo,
            "media": media,
            "muestras": len(precios),
            "historial": precios[-30:],
            "puntuacion": max(0, min(100, round(50 + ((media - actual) / media * 200 if media else 0) + (15 if len(precios) >= 3 and actual <= minimo else 0)))),
            "es_minimo_historico": len(precios) >= 3 and actual <= minimo,
            "ahorro_vs_media_pct": round((media - actual) / media * 100, 1) if media else 0,
            "veredicto": veredicto(actual, minimo, media, len(precios)),
            "actualizado": visto,
        })
    productos.sort(key=lambda p: p["actualizado"], reverse=True)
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
    return len(productos)


def _peticion_github(api, cabeceras, cuerpo=None):
    ultimo_error = None
    for intento in range(REINTENTOS):
        try:
            req = urllib.request.Request(
                api,
                data=json.dumps(cuerpo).encode("utf-8") if cuerpo else None,
                headers=cabeceras,
                method="PUT" if cuerpo else "GET",
            )
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            ultimo_error = e
            if intento < REINTENTOS - 1:
                time.sleep(ESPERAS[min(intento, len(ESPERAS) - 1)])
    raise ultimo_error


def publicar_comparador():
    """Sube comparador.json al repo de la web si hay clave limitada guardada.

    La clave vive en ~/.config/bitdrop-motor/token (permisos 600), nunca en
    el codigo ni en el chat. Sin clave, el motor solo guarda en local.
    """
    ruta_token = os.path.expanduser("~/.config/bitdrop-motor/token")
    if not os.path.exists(ruta_token):
        return "sin clave: solo local"
    with open(ruta_token, encoding="utf-8") as f:
        token = f.read().strip()
    if not token:
        return "clave vacia: solo local"
    with open(SALIDA, "rb") as f:
        contenido = f.read()
    api = "https://api.github.com/repos/tarasnk3/bitdrop-web/contents/comparador.json"
    cabeceras = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "bitDrop-motor/1.0",
    }
    sha = None
    try:
        actual = json.loads(
            _peticion_github(api + "?ref=main", cabeceras).decode("utf-8")
        )
        sha = actual.get("sha")
        remoto = json.loads(base64.b64decode(actual.get("content", "")).decode("utf-8"))
        local = json.loads(contenido.decode("utf-8"))
        if remoto.get("productos") == local.get("productos"):
            return "comparador sin cambios"
    except Exception as e:
        log(f"no se pudo leer el comparador remoto: {e}")
    cuerpo = {
        "message": "Actualizar comparador desde la Raspberry Pi",
        "content": base64.b64encode(contenido).decode("ascii"),
        "branch": "main",
    }
    if sha:
        cuerpo["sha"] = sha
    _peticion_github(
        api, {**cabeceras, "Content-Type": "application/json"}, cuerpo
    )
    return "comparador publicado"


def main():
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
    total = generar_comparador(con)
    copia_semanal(con)
    con.close()
    try:
        estado = publicar_comparador()
    except Exception as e:
        estado = f"error al publicar: {e}"
    log(f"OK ofertas={len(ofertas)} precios_nuevos={nuevos} productos={total} {estado}")


if __name__ == "__main__":
    main()
