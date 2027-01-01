#!/usr/bin/env python3
"""Listener «Avísame si baja» de bitDrop para la Raspberry Pi.

Long polling de getUpdates atendiendo SOLO callback_query cuyo
callback_data sea ``avisa:<clave>:<precio_centimos>`` (máx. 64 bytes, el
límite de Telegram). El bot de GitHub emitirá ese botón solo cuando
AVISAME_ACTIVO esté activo, cosa que se hará DESPUÉS de desplegar esto.

Al tocar el botón:
  - se registra la suscripción en SQLite local (user_id, clave,
    precio_objetivo = precio en el momento de tocar, título si consta en
    el caption del mensaje);
  - se confirma con answerCallbackQuery y, si el usuario ya ha abierto el
    bot alguna vez, también con un sendMessage privado. Si nunca ha
    pulsado «Iniciar» en el bot, Telegram no deja escribirle (403): en ese
    caso el aviso emergente le pide abrir el bot y pulsar Iniciar, y la
    suscripción queda guardada igualmente.

Cada hora se cruzan las suscripciones activas con el comparador público
(comparador.json). Si el producto exacto (ver criterio en
comun_bitdrop.buscar_producto_exacto) baja POR DEBAJO del precio objetivo,
se avisa una sola vez y la suscripción queda marcada como avisada.

Red: solo api.telegram.org y el comparador.json público.
Token: variable de entorno BITDROP_TELEGRAM_TOKEN o archivo --config con
permisos 600. Nunca en el código ni en los logs.
"""

import argparse
import logging
import os
import re
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from comun_bitdrop import (  # noqa: E402
    COMPARADOR_URL_DEFECTO,
    WEB_BASE_DEFECTO,
    ClienteTelegram,
    ErrorConfiguracion,
    ErrorTelegram,
    a_centimos,
    buscar_producto_exacto,
    descargar_comparador,
    formatear_precio,
    leer_token,
)

log = logging.getLogger("bitdrop-avisos")

MAX_CALLBACK_BYTES = 64
PRECIO_CENTIMOS_MAX = 10_000_000  # 100.000 €: techo de cordura


# ───────────────────────── Funciones puras ─────────────────────────

def parsear_callback_data(datos):
    """``avisa:<clave>:<precio_centimos>`` -> (clave, centimos) o None.

    La clave puede contener ':' (p. ej. ``amazon:B0XXXXXXXX``), así que el
    precio se separa por el ÚLTIMO ':'.
    """
    if not datos or not isinstance(datos, str):
        return None
    if len(datos.encode("utf-8")) > MAX_CALLBACK_BYTES:
        return None
    if not datos.startswith("avisa:"):
        return None
    resto = datos[len("avisa:"):]
    if ":" not in resto:
        return None
    clave, _, precio_txt = resto.rpartition(":")
    clave = clave.strip()
    if not clave or any(c.isspace() for c in clave):
        return None
    if not re.fullmatch(r"\d+", precio_txt):
        return None
    centimos = int(precio_txt)
    if not (0 < centimos <= PRECIO_CENTIMOS_MAX):
        return None
    return clave, centimos


def debe_avisar(precio_actual, precio_objetivo_centimos):
    """True solo si el precio actual está POR DEBAJO del objetivo."""
    actual_centimos = a_centimos(precio_actual)
    if actual_centimos is None or not precio_objetivo_centimos:
        return False
    return actual_centimos < precio_objetivo_centimos


def titulo_desde_caption(caption):
    """Primera línea del caption como título aproximado (si consta)."""
    if not caption:
        return None
    primera = caption.strip().splitlines()[0].strip()
    # Quita emojis/símbolos iniciales típicos del formato del canal.
    primera = re.sub(r"^[^\wÁÉÍÓÚÜÑáéíóúüñ]+", "", primera).strip()
    return primera[:200] or None


# ───────────────────────── Almacén SQLite ─────────────────────────

ESQUEMA = """
CREATE TABLE IF NOT EXISTS suscripciones (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    clave TEXT NOT NULL,
    titulo TEXT,
    precio_objetivo_centimos INTEGER NOT NULL,
    estado TEXT NOT NULL DEFAULT 'activa',
    creada_ts INTEGER NOT NULL,
    avisada_ts INTEGER,
    message_id INTEGER,
    chat_id INTEGER,
    UNIQUE (user_id, clave)
);
CREATE TABLE IF NOT EXISTS estado (
    clave TEXT PRIMARY KEY,
    valor TEXT
);
"""


class Almacen:
    def __init__(self, ruta_db):
        self.conexion = sqlite3.connect(ruta_db)
        self.conexion.row_factory = sqlite3.Row
        self.conexion.executescript(ESQUEMA)
        self.conexion.commit()

    def guardar_suscripcion(self, user_id, clave, titulo, centimos,
                            message_id=None, chat_id=None):
        """Una suscripción por usuario y producto: retocar el botón
        actualiza el objetivo y reactiva el aviso."""
        self.conexion.execute(
            """
            INSERT INTO suscripciones
                (user_id, clave, titulo, precio_objetivo_centimos, estado,
                 creada_ts, avisada_ts, message_id, chat_id)
            VALUES (?, ?, ?, ?, 'activa', ?, NULL, ?, ?)
            ON CONFLICT (user_id, clave) DO UPDATE SET
                titulo = excluded.titulo,
                precio_objetivo_centimos = excluded.precio_objetivo_centimos,
                estado = 'activa',
                creada_ts = excluded.creada_ts,
                avisada_ts = NULL,
                message_id = excluded.message_id,
                chat_id = excluded.chat_id
            """,
            (user_id, clave, titulo, centimos, int(time.time()),
             message_id, chat_id))
        self.conexion.commit()

    def activas(self):
        return self.conexion.execute(
            "SELECT * FROM suscripciones WHERE estado = 'activa'").fetchall()

    def marcar(self, suscripcion_id, estado):
        self.conexion.execute(
            "UPDATE suscripciones SET estado = ?, avisada_ts = ? WHERE id = ?",
            (estado, int(time.time()), suscripcion_id))
        self.conexion.commit()

    def leer_offset(self):
        fila = self.conexion.execute(
            "SELECT valor FROM estado WHERE clave = 'offset'").fetchone()
        return int(fila["valor"]) if fila else None

    def guardar_offset(self, offset):
        self.conexion.execute(
            "INSERT INTO estado (clave, valor) VALUES ('offset', ?) "
            "ON CONFLICT (clave) DO UPDATE SET valor = excluded.valor",
            (str(offset),))
        self.conexion.commit()


# ───────────────────────── Revisión de bajadas ─────────────────────────

def revisar_bajadas(almacen, cliente, comparador_url, web_base=WEB_BASE_DEFECTO,
                    dry_run=False):
    """Cruza suscripciones activas con el comparador. Devuelve nº de avisos."""
    suscripciones = almacen.activas()
    if not suscripciones:
        log.info("Revisión: sin suscripciones activas.")
        return 0
    productos = descargar_comparador(comparador_url)
    avisos = 0
    for sub in suscripciones:
        producto, metodo = buscar_producto_exacto(
            productos, clave=sub["clave"], titulo=sub["titulo"])
        if producto is None:
            log.info("Sin coincidencia exacta para %s (%s); se espera.",
                     sub["clave"], metodo)
            continue
        if not debe_avisar(producto.get("precio_actual"),
                           sub["precio_objetivo_centimos"]):
            continue
        actual_centimos = a_centimos(producto.get("precio_actual"))
        nombre = producto.get("producto") or sub["titulo"] or sub["clave"]
        lineas = [
            "📉 ¡Ha bajado!",
            nombre,
            "Antes: %s · Ahora: %s" % (
                formatear_precio(sub["precio_objetivo_centimos"]),
                formatear_precio(actual_centimos)),
        ]
        if producto.get("url"):
            lineas.append(producto["url"])
        if producto.get("slug"):
            lineas.append("%s/producto/%s.html" % (web_base, producto["slug"]))
        lineas.append("Precio visto en el comparador de bitDrop; "
                      "compruébalo en la tienda antes de pagar.")
        if dry_run:
            log.info("[dry-run] Avisaría a user_id=%s de %s a %s.",
                     sub["user_id"], sub["clave"],
                     formatear_precio(actual_centimos))
            avisos += 1
            continue
        try:
            cliente.llamar("sendMessage", {
                "chat_id": sub["user_id"],
                "text": "\n".join(lineas),
                "disable_web_page_preview": True,
            })
        except ErrorTelegram as e:
            if e.codigo == 403:
                # Nunca abrió el bot o lo bloqueó: no reintentar cada hora.
                log.warning("user_id=%s no admite mensajes (403); "
                            "suscripción %s marcada sin_contacto.",
                            sub["user_id"], sub["clave"])
                almacen.marcar(sub["id"], "sin_contacto")
            else:
                log.warning("No se pudo avisar a user_id=%s: %s",
                            sub["user_id"], e)
            continue
        almacen.marcar(sub["id"], "avisada")
        avisos += 1
        log.info("Avisado user_id=%s: %s bajó a %s (match %s).",
                 sub["user_id"], sub["clave"],
                 formatear_precio(actual_centimos), metodo)
    log.info("Revisión terminada: %d aviso(s), %d suscripción(es) activa(s).",
             avisos, len(suscripciones))
    return avisos


# ───────────────────────── Atención de callbacks ─────────────────────────

def atender_callback(cliente, almacen, callback, username_bot=None):
    datos = parsear_callback_data(callback.get("data"))
    callback_id = callback.get("id")
    if datos is None:
        # Otro botón (o datos inválidos): solo cerrar el relojito.
        try:
            cliente.llamar("answerCallbackQuery",
                           {"callback_query_id": callback_id})
        except ErrorTelegram:
            pass
        return
    clave, centimos = datos
    usuario = callback.get("from") or {}
    user_id = usuario.get("id")
    mensaje = callback.get("message") or {}
    titulo = titulo_desde_caption(mensaje.get("caption"))
    if not user_id:
        return
    almacen.guardar_suscripcion(
        user_id, clave, titulo, centimos,
        message_id=mensaje.get("message_id"),
        chat_id=(mensaje.get("chat") or {}).get("id"))
    texto_confirmacion = (
        "✅ Te avisaré si baja de %s.\n%s\n"
        "Reviso el comparador de bitDrop cada hora; el aviso puede tardar "
        "un poco desde que baje en la tienda."
        % (formatear_precio(centimos), titulo or clave))
    mensaje_enviado = False
    try:
        cliente.llamar("sendMessage", {
            "chat_id": user_id,
            "text": texto_confirmacion,
            "disable_web_page_preview": True,
        })
        mensaje_enviado = True
    except ErrorTelegram as e:
        log.info("Confirmación privada no entregada a user_id=%s (%s).",
                 user_id, e.codigo)
    try:
        if mensaje_enviado:
            cliente.llamar("answerCallbackQuery", {
                "callback_query_id": callback_id,
                "text": "✅ Te avisaré si baja de %s."
                        % formatear_precio(centimos),
            })
        else:
            destino = ("@%s" % username_bot) if username_bot else "el bot"
            cliente.llamar("answerCallbackQuery", {
                "callback_query_id": callback_id,
                "show_alert": True,
                "text": ("✅ Guardado: te avisaré si baja de %s.\n\n"
                         "Para poder escribirte, abre %s y pulsa "
                         "«Iniciar» una vez."
                         % (formatear_precio(centimos), destino)),
            })
    except ErrorTelegram as e:
        log.warning("answerCallbackQuery falló: %s", e)
    log.info("Suscripción guardada: user_id=%s clave=%s objetivo=%s.",
             user_id, clave, formatear_precio(centimos))


def atender_start_prueba(cliente, mensaje):
    """SOLO para la prueba de instalación (--modo-prueba-start).

    Responde a /start en privado con un botón de prueba, para comprobar
    el circuito completo sin publicar nada en el canal. En producción no
    se usa: el listener atiende solo callback_query.
    """
    chat_id = (mensaje.get("chat") or {}).get("id")
    if not chat_id or (mensaje.get("chat") or {}).get("type") != "private":
        return
    cliente.llamar("sendMessage", {
        "chat_id": chat_id,
        "text": "🧪 Prueba de bitDrop: toca el botón y deberías recibir "
                "la confirmación de aviso.",
        "reply_markup": {"inline_keyboard": [[{
            "text": "🔔 Avísame si baja (prueba)",
            "callback_data": "avisa:amazon:PRUEBA0000:9999",
        }]]},
    })


# ───────────────────────── Bucle principal ─────────────────────────

def bucle(cliente, almacen, args, username_bot=None):
    offset = almacen.leer_offset()
    ultima_revision = 0.0
    espera = 5
    tipos = ["callback_query"]
    if args.modo_prueba_start:
        tipos.append("message")
    log.info("Listener en marcha (offset=%s, prueba_start=%s).",
             offset, args.modo_prueba_start)
    while True:
        ahora = time.time()
        if ahora - ultima_revision >= args.intervalo_revision:
            try:
                revisar_bajadas(almacen, cliente, args.comparador_url,
                                web_base=args.web_base)
            except Exception as e:  # red/comparador: se reintenta a la hora
                log.warning("Revisión de bajadas falló: %s", e)
            ultima_revision = ahora
        parametros = {"timeout": 50, "allowed_updates": tipos}
        if offset is not None:
            parametros["offset"] = offset
        try:
            updates = cliente.llamar("getUpdates", parametros, timeout=65)
            espera = 5
        except ErrorTelegram as e:
            if e.codigo == 401:
                log.error("Token rechazado (401). Revisa el archivo de "
                          "configuración; saliendo.")
                return 2
            if e.codigo == 409:
                log.warning("Conflicto 409: otro getUpdates o un webhook "
                            "activo. Espero 60 s.")
                time.sleep(60)
                continue
            log.warning("getUpdates falló (%s); reintento en %d s.", e, espera)
            time.sleep(espera)
            espera = min(espera * 2, 300)
            continue
        for update in updates or []:
            offset = update["update_id"] + 1
            try:
                if "callback_query" in update:
                    atender_callback(cliente, almacen,
                                     update["callback_query"], username_bot)
                elif args.modo_prueba_start and "message" in update:
                    texto = (update["message"].get("text") or "").strip()
                    if texto.startswith("/start"):
                        atender_start_prueba(cliente, update["message"])
            except Exception as e:
                log.warning("Error atendiendo update %s: %s",
                            update.get("update_id"), e)
            # El offset se persiste tras atender (o descartar) cada update:
            # un reinicio no reprocesa botones ya atendidos.
            almacen.guardar_offset(offset)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Listener «Avísame si baja» de bitDrop (Pi).")
    parser.add_argument("--config", help="Archivo 600 con TELEGRAM_BOT_TOKEN=")
    parser.add_argument("--db", default="avisos.sqlite3",
                        help="Ruta de la base SQLite de suscripciones.")
    parser.add_argument("--comparador-url", default=COMPARADOR_URL_DEFECTO)
    parser.add_argument("--web-base", default=WEB_BASE_DEFECTO)
    parser.add_argument("--intervalo-revision", type=int, default=3600,
                        help="Segundos entre revisiones del comparador.")
    parser.add_argument("--solo-revision", action="store_true",
                        help="Revisa bajadas una vez y sale (sin escuchar).")
    parser.add_argument("--dry-run", action="store_true",
                        help="Con --solo-revision: no envía avisos.")
    parser.add_argument("--modo-prueba-start", action="store_true",
                        help="SOLO instalación: responde a /start con un "
                             "botón de prueba. No usar en producción.")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s")
    try:
        token = leer_token(args.config)
    except ErrorConfiguracion as e:
        log.error("%s", e)
        return 2
    cliente = ClienteTelegram(token)
    almacen = Almacen(args.db)

    if args.solo_revision:
        revisar_bajadas(almacen, cliente, args.comparador_url,
                        web_base=args.web_base, dry_run=args.dry_run)
        return 0

    username_bot = None
    try:
        yo = cliente.llamar("getMe")
        username_bot = (yo or {}).get("username")
        log.info("Bot identificado como @%s.", username_bot)
    except ErrorTelegram as e:
        log.warning("getMe falló (%s); sigo sin username.", e)
    return bucle(cliente, almacen, args, username_bot)


if __name__ == "__main__":
    sys.exit(main())
