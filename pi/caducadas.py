#!/usr/bin/env python3
"""Marcado de ofertas caducadas de bitDrop para la Raspberry Pi.

Lee una copia de historial.json (publicaciones del bot) y el comparador
público, y antepone «❌ Ya no está» al caption de las ofertas cuyo precio
ya ha subido, editando el mensaje del canal con editMessageCaption.

Evidencia conservadora, TODAS a la vez:
  - producto exacto en el comparador (ver comun_bitdrop.buscar_producto_exacto);
  - precio_actual al menos un 10 % por encima del precio publicado;
  - dato del comparador actualizado DESPUÉS de la publicación;
  - publicación con al menos --edad-minima-horas (6 por defecto), para no
    marcar por un pico momentáneo.
Nunca se marca por ausencia de datos. Sin caption guardado (publicaciones
antiguas) se salta y se registra. El marcado es de un solo sentido: este
script nunca desmarca.

Modo dry-run POR DEFECTO: sin --aplicar no edita nada y ni siquiera
necesita el token. Estado local en JSON para no reeditar lo ya marcado y
límite de ediciones por pasada (--limite, 5 por defecto).

Cómo llega historial.json a la Pi: ver README.md (vía recomendada: el bot
publica una copia reducida en la web pública; alternativa: token de solo
lectura del repo privado guardado por Taras en la Pi).
"""

import argparse
import json
import logging
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from comun_bitdrop import (  # noqa: E402
    CANAL_DEFECTO,
    COMPARADOR_URL_DEFECTO,
    WEB_BASE_DEFECTO,
    ClienteTelegram,
    ErrorConfiguracion,
    ErrorTelegram,
    a_centimos,
    buscar_producto_exacto,
    cargar_comparador_archivo,
    descargar_comparador,
    formatear_precio,
    leer_token,
    parsear_ts,
)

log = logging.getLogger("bitdrop-caducadas")

MARCA = "❌ Ya no está"
LIMITE_CAPTION = 1024  # límite de Telegram para captions


# ───────────────────────── Funciones puras ─────────────────────────

def es_caducada(precio_publicado, producto, ts_publicacion, umbral=0.10):
    """Decide si hay evidencia conservadora de caducidad.

    Devuelve (True, "subida_confirmada") o (False, motivo). La comparación
    se hace en céntimos enteros: precio_actual >= publicado * (1 + umbral).
    """
    if producto is None:
        return False, "sin_datos"
    publicado_centimos = a_centimos(precio_publicado)
    actual_centimos = a_centimos(producto.get("precio_actual"))
    if publicado_centimos is None:
        return False, "precio_publicado_invalido"
    if actual_centimos is None:
        return False, "sin_precio_actual"
    ts_actualizado = parsear_ts(producto.get("actualizado"))
    if ts_actualizado is None:
        return False, "sin_fecha_actualizado"
    if ts_publicacion is None or ts_actualizado <= ts_publicacion:
        return False, "dato_anterior_a_publicacion"
    umbral_centimos = publicado_centimos * (100 + round(umbral * 100))
    if actual_centimos * 100 >= umbral_centimos:
        return True, "subida_confirmada"
    return False, "subida_insuficiente"


def construir_caption_marcado(caption, precio_actual=None):
    """Antepone la marca conservando el caption entero (afiliado incluido).

    Devuelve None si ya estaba marcado. Si el resultado supera el límite
    de Telegram (1024), recorta el cuerpo pero conserva la última línea
    que mencione el enlace de afiliado.
    """
    if not caption:
        return None
    if caption.lstrip().startswith(MARCA):
        return None
    if precio_actual is not None and a_centimos(precio_actual):
        cabecera = "%s a este precio (ahora %s)" % (
            MARCA, formatear_precio(a_centimos(precio_actual)))
    else:
        cabecera = MARCA
    marcado = "%s\n\n%s" % (cabecera, caption)
    if len(marcado) <= LIMITE_CAPTION:
        return marcado
    lineas = caption.splitlines()
    linea_afiliado = ""
    for linea in reversed(lineas):
        if "afiliado" in linea.lower():
            linea_afiliado = linea.strip()
            break
    hueco = LIMITE_CAPTION - len(cabecera) - len(linea_afiliado) - 8
    cuerpo = caption[:max(hueco, 0)].rstrip() + "…"
    partes = [cabecera, cuerpo]
    if linea_afiliado and linea_afiliado not in cuerpo:
        partes.append(linea_afiliado)
    return "\n\n".join(partes)[:LIMITE_CAPTION]


def url_historial(publicacion, producto, web_base=WEB_BASE_DEFECTO):
    """URL del botón «Historial de precio», si se puede construir."""
    for campo in ("url_historial", "enlace_historial", "boton_historial"):
        if publicacion.get(campo):
            return publicacion[campo]
    slug = (producto or {}).get("slug") or publicacion.get("slug")
    if slug:
        return "%s/producto/%s.html" % (web_base, slug)
    return None


def construir_markup(publicacion, producto, web_base=WEB_BASE_DEFECTO):
    """Solo el botón de historial; sin él, se quitan todos los botones
    (el de «Ver oferta» ya no debe llevar a un precio que no existe)."""
    url = url_historial(publicacion, producto, web_base)
    if url:
        return {"inline_keyboard": [[
            {"text": "📊 Historial de precio", "url": url}]]}
    return {"inline_keyboard": []}


def normalizar_publicaciones(historial):
    """Acepta {"publicados": {clave: {...}}} o una lista de publicaciones.

    Campos esperados por publicación (los que guardará el bot):
    message_id, caption, enlace_tienda, clave_producto, titulo, precio, ts.
    Se toleran los nombres actuales del bot (enlace en vez de
    enlace_tienda, clave como clave del diccionario).
    """
    publicaciones = []
    if isinstance(historial, dict):
        publicados = historial.get("publicados")
        if isinstance(publicados, dict):
            items = list(publicados.items())
        elif isinstance(publicados, list):
            items = [(None, p) for p in publicados]
        else:
            items = []
    elif isinstance(historial, list):
        items = [(None, p) for p in historial]
    else:
        items = []
    for clave_dict, datos in items:
        if not isinstance(datos, dict):
            continue
        pub = dict(datos)
        pub["clave_producto"] = datos.get("clave_producto") or clave_dict
        pub["enlace_tienda"] = datos.get("enlace_tienda") or datos.get("enlace")
        pub["ts"] = parsear_ts(datos.get("ts"))
        publicaciones.append(pub)
    return publicaciones


# ───────────────────────── Estado local ─────────────────────────

def cargar_estado(ruta):
    if ruta and os.path.exists(ruta):
        with open(ruta, "r", encoding="utf-8") as f:
            datos = json.load(f)
        return datos if isinstance(datos, dict) else {}
    return {}


def guardar_estado(ruta, estado):
    tmp = ruta + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(estado, f, ensure_ascii=False, indent=1)
    os.replace(tmp, ruta)


# ───────────────────────── Pasada principal ─────────────────────────

def procesar(publicaciones, productos, estado, args, cliente=None):
    """Una pasada. Devuelve dict con contadores. En dry-run no edita."""
    ahora = int(time.time())
    contadores = {"revisadas": 0, "marcadas": 0, "saltadas": 0}
    for pub in publicaciones:
        if contadores["marcadas"] >= args.limite:
            log.info("Límite de %d ediciones por pasada alcanzado.",
                     args.limite)
            break
        contadores["revisadas"] += 1
        message_id = pub.get("message_id")
        clave = pub.get("clave_producto")
        etiqueta = clave or pub.get("titulo") or message_id
        if not message_id:
            log.info("Saltada %s: sin message_id.", etiqueta)
            contadores["saltadas"] += 1
            continue
        if str(message_id) in estado:
            continue  # ya marcada en una pasada anterior
        if not pub.get("caption"):
            log.info("Saltada %s (msg %s): sin caption guardado "
                     "(publicación antigua).", etiqueta, message_id)
            contadores["saltadas"] += 1
            continue
        if pub["ts"] is None:
            log.info("Saltada %s (msg %s): sin ts de publicación.",
                     etiqueta, message_id)
            contadores["saltadas"] += 1
            continue
        edad_horas = (ahora - pub["ts"]) / 3600.0
        if edad_horas < args.edad_minima_horas:
            log.info("Saltada %s (msg %s): solo %.1f h desde la publicación.",
                     etiqueta, message_id, edad_horas)
            contadores["saltadas"] += 1
            continue
        if args.dias_max and edad_horas > args.dias_max * 24:
            log.info("Saltada %s (msg %s): publicación de hace %.0f días.",
                     etiqueta, message_id, edad_horas / 24)
            contadores["saltadas"] += 1
            continue
        producto, metodo = buscar_producto_exacto(
            productos, clave=clave, titulo=pub.get("titulo"),
            slug=pub.get("slug"))
        caducada, motivo = es_caducada(
            pub.get("precio"), producto, pub["ts"], umbral=args.umbral)
        if not caducada:
            log.info("No caducada %s (msg %s): %s.", etiqueta, message_id,
                     motivo)
            continue
        nuevo_caption = construir_caption_marcado(
            pub["caption"], producto.get("precio_actual"))
        if nuevo_caption is None:
            log.info("Saltada %s (msg %s): ya lleva la marca.",
                     etiqueta, message_id)
            estado[str(message_id)] = {"clave": clave, "motivo": "ya_marcada",
                                       "ts": ahora}
            contadores["saltadas"] += 1
            continue
        markup = construir_markup(pub, producto, args.web_base)
        if not args.aplicar:
            log.info("[dry-run] Marcaría %s (msg %s): publicado %s, ahora %s "
                     "(match %s).", etiqueta, message_id,
                     formatear_precio(a_centimos(pub.get("precio"))),
                     formatear_precio(a_centimos(producto.get("precio_actual"))),
                     metodo)
            contadores["marcadas"] += 1
            continue
        try:
            cliente.llamar("editMessageCaption", {
                "chat_id": args.canal,
                "message_id": message_id,
                "caption": nuevo_caption,
                "reply_markup": markup,
            })
        except ErrorTelegram as e:
            if "message is not modified" in e.descripcion.lower():
                estado[str(message_id)] = {"clave": clave,
                                           "motivo": "ya_marcada",
                                           "ts": ahora}
                contadores["saltadas"] += 1
                continue
            log.warning("No se pudo editar %s (msg %s): %s",
                        etiqueta, message_id, e)
            contadores["saltadas"] += 1
            continue
        estado[str(message_id)] = {
            "clave": clave,
            "precio_publicado": pub.get("precio"),
            "precio_actual": producto.get("precio_actual"),
            "match": metodo,
            "ts": ahora,
        }
        contadores["marcadas"] += 1
        log.info("Marcada caducada %s (msg %s): %s -> %s.",
                 etiqueta, message_id,
                 formatear_precio(a_centimos(pub.get("precio"))),
                 formatear_precio(a_centimos(producto.get("precio_actual"))))
    return contadores


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Marca ofertas caducadas de bitDrop (dry-run por defecto).")
    parser.add_argument("--historial", required=True,
                        help="Ruta de la copia local de historial.json.")
    parser.add_argument("--comparador-url", default=COMPARADOR_URL_DEFECTO)
    parser.add_argument("--comparador-archivo",
                        help="Copia local de comparador.json (en vez de la URL).")
    parser.add_argument("--estado", default="caducadas-estado.json",
                        help="JSON local con lo ya marcado (no reeditar).")
    parser.add_argument("--canal", default=CANAL_DEFECTO,
                        help="chat_id del canal (@bitdrop_es o -100...).")
    parser.add_argument("--config",
                        help="Archivo 600 con TELEGRAM_BOT_TOKEN= "
                             "(solo necesario con --aplicar).")
    parser.add_argument("--web-base", default=WEB_BASE_DEFECTO)
    parser.add_argument("--umbral", type=float, default=0.10,
                        help="Subida mínima para marcar (0.10 = 10 %%).")
    parser.add_argument("--limite", type=int, default=5,
                        help="Máximo de ediciones por pasada.")
    parser.add_argument("--edad-minima-horas", type=float, default=6)
    parser.add_argument("--dias-max", type=float, default=30,
                        help="No tocar publicaciones más viejas (0 = sin límite).")
    parser.add_argument("--aplicar", action="store_true",
                        help="Editar de verdad. Sin esto, dry-run.")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s")
    if not args.aplicar:
        log.info("Modo dry-run: no se edita nada (usa --aplicar para editar).")

    with open(args.historial, "r", encoding="utf-8") as f:
        publicaciones = normalizar_publicaciones(json.load(f))
    if args.comparador_archivo:
        productos = cargar_comparador_archivo(args.comparador_archivo)
    else:
        productos = descargar_comparador(args.comparador_url)
    estado = cargar_estado(args.estado)

    cliente = None
    if args.aplicar:
        try:
            cliente = ClienteTelegram(leer_token(args.config))
        except ErrorConfiguracion as e:
            log.error("%s", e)
            return 2

    contadores = procesar(publicaciones, productos, estado, args, cliente)
    if args.aplicar:
        guardar_estado(args.estado, estado)
    log.info("Pasada terminada: %s.", contadores)
    return 0


if __name__ == "__main__":
    sys.exit(main())
