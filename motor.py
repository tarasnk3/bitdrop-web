#!/usr/bin/env python3
"""Motor de precios de bitDrop para Raspberry Pi.

Cada ejecucion:
1. Descarga las ultimas ofertas publicadas por el bot (ofertas.json).
2. Guarda en SQLite solo los precios nuevos o cambiados (historial comprimido:
   una fila por cambio, no por comprobacion).
3. Genera comparador.json con minimo, maximo, media y veredicto por producto.

Sin dependencias externas: solo la libreria estandar de Python 3.
El bot de GitHub sigue publicando; la Pi solo observa y recuerda.
"""
import base64
import json
import os
import re
import sqlite3
import statistics
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

BASE = os.path.expanduser("~/bitdrop-motor")
DB = os.path.join(BASE, "datos", "precios.db")
SALIDA = os.path.join(BASE, "datos", "comparador.json")
FUENTE = "https://tarasnk3.github.io/bitdrop-web/ofertas.json"
FEED = "https://www.chollometro.com/rss/nuevos"
CATEGORIAS = ("gaming", "electr", "inform", "tecnolog", "audio", "móvil", "movil")


def descargar_ofertas():
    req = urllib.request.Request(FUENTE, headers={"User-Agent": "bitDrop-motor/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def descargar_feed():
    """Precios tech/gaming del feed publico de Chollometro (tienda y precio)."""
    req = urllib.request.Request(FEED, headers={"User-Agent": "Mozilla/5.0 bitDrop-motor/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raiz = ET.fromstring(r.read())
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


def guardar(con, ofertas):
    nuevos = 0
    for o in ofertas:
        titulo = (o.get("titulo") or "").strip()
        precio = o.get("precio")
        if not titulo or not isinstance(precio, (int, float)) or precio <= 0:
            continue
        anterior = o.get("precio_anterior")
        if isinstance(anterior, (int, float)) and anterior > precio:
            ya = con.execute(
                "SELECT 1 FROM precios WHERE producto=? AND ABS(precio_eur-?)<0.005 LIMIT 1",
                (titulo, float(anterior)),
            ).fetchone()
            if not ya:
                con.execute(
                    "INSERT INTO precios (producto, tienda, precio_eur, url) VALUES (?,?,?,?)",
                    (titulo, o.get("tienda", ""), float(anterior), o.get("enlace", "")),
                )
                nuevos += 1
        fila = con.execute(
            "SELECT precio_eur FROM precios WHERE producto=? ORDER BY id DESC LIMIT 1",
            (titulo,),
        ).fetchone()
        if fila and abs(fila[0] - precio) < 0.005:
            continue  # mismo precio que la ultima vez: no duplicar
        con.execute(
            "INSERT INTO precios (producto, tienda, precio_eur, url) VALUES (?,?,?,?)",
            (titulo, o.get("tienda", ""), float(precio), o.get("enlace", "")),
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
    for (titulo,) in con.execute("SELECT DISTINCT producto FROM precios"):
        filas = con.execute(
            "SELECT precio_eur, tienda, url, visto_en FROM precios "
            "WHERE producto=? ORDER BY id",
            (titulo,),
        ).fetchall()
        precios = [f[0] for f in filas]
        actual, tienda, url, visto = filas[-1]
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
            "veredicto": veredicto(actual, minimo, media, len(precios)),
            "actualizado": visto,
        })
    productos.sort(key=lambda p: p["actualizado"], reverse=True)
    datos = {
        "generado": datetime.now(timezone.utc).isoformat(),
        "productos": productos,
    }
    with open(SALIDA, "w", encoding="utf-8") as f:
        json.dump(datos, f, ensure_ascii=False, indent=1)
    return len(productos)


def publicar_comparador():
    """Sube comparador.json al repo de la web si hay clave limitada guardada.

    La clave vive en ~/.config/bitdrop-motor/token (permisos 600), nunca en
    el codigo ni en el chat. Sin clave, el motor solo guarda en local.
    """
    ruta_token = os.path.expanduser("~/.config/bitdrop-motor/token")
    if not os.path.exists(ruta_token):
        return "sin clave: solo local"
    token = open(ruta_token, encoding="utf-8").read().strip()
    if not token:
        return "clave vacia: solo local"
    contenido = open(SALIDA, "rb").read()
    api = "https://api.github.com/repos/tarasnk3/bitdrop-web/contents/comparador.json"
    cabeceras = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "bitDrop-motor/1.0",
    }
    sha = None
    try:
        req = urllib.request.Request(api + "?ref=main", headers=cabeceras)
        with urllib.request.urlopen(req, timeout=30) as r:
            actual = json.loads(r.read().decode("utf-8"))
        sha = actual.get("sha")
        remoto = json.loads(base64.b64decode(actual.get("content", "")).decode("utf-8"))
        local = json.loads(contenido.decode("utf-8"))
        if remoto.get("productos") == local.get("productos"):
            return "comparador sin cambios"
    except Exception:
        pass
    cuerpo = {
        "message": "Actualizar comparador desde la Raspberry Pi",
        "content": base64.b64encode(contenido).decode("ascii"),
        "branch": "main",
    }
    if sha:
        cuerpo["sha"] = sha
    req = urllib.request.Request(
        api,
        data=json.dumps(cuerpo).encode("utf-8"),
        headers={**cabeceras, "Content-Type": "application/json"},
        method="PUT",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        r.read()
    return "comparador publicado"


def main():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    con = sqlite3.connect(DB)
    con.execute(
        "CREATE TABLE IF NOT EXISTS precios ("
        "id INTEGER PRIMARY KEY, producto TEXT NOT NULL, tienda TEXT, "
        "precio_eur REAL NOT NULL, url TEXT, "
        "visto_en TEXT NOT NULL DEFAULT (datetime('now')))"
    )
    ofertas = descargar_ofertas()
    try:
        ofertas = ofertas + descargar_feed()
    except Exception as e:
        print(f"feed no disponible: {e}")
    nuevos = guardar(con, ofertas)
    total = generar_comparador(con)
    con.close()
    try:
        estado = publicar_comparador()
    except Exception as e:
        estado = f"error al publicar: {e}"
    print(f"OK ofertas={len(ofertas)} precios_nuevos={nuevos} productos={total} {estado}")


if __name__ == "__main__":
    main()
