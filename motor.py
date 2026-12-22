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
import json
import os
import sqlite3
import statistics
import urllib.request
from datetime import datetime, timezone

BASE = os.path.expanduser("~/bitdrop-motor")
DB = os.path.join(BASE, "datos", "precios.db")
SALIDA = os.path.join(BASE, "datos", "comparador.json")
FUENTE = "https://tarasnk3.github.io/bitdrop-web/ofertas.json"


def descargar_ofertas():
    req = urllib.request.Request(FUENTE, headers={"User-Agent": "bitDrop-motor/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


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
    nuevos = guardar(con, ofertas)
    total = generar_comparador(con)
    con.close()
    print(f"OK ofertas={len(ofertas)} precios_nuevos={nuevos} productos={total}")


if __name__ == "__main__":
    main()
