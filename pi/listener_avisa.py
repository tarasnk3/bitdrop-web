#!/usr/bin/env python3
"""Listener «Avísame si baja» de bitDrop para la Raspberry Pi.

Long polling de getUpdates atendiendo:
  - callback_query cuyo callback_data sea
    ``avisa:<clave>:<precio_centimos>`` (máx. 64 bytes, el límite de
    Telegram), el botón de las ofertas del canal;
  - mensajes privados ``/start avisa_<clave>_<precio_centimos>``, el
    enlace profundo del botón «🔔 Avísame si baja» de la web. En el
    payload la clave va con guiones en vez de dos puntos:
    ``amazon-<ASIN>``, ``pcc-<id/slug>`` o el slug del producto.
  - ``/start`` sin payload en privado: explica cómo crear una alerta.

Al tocar el botón (o abrir el enlace de la web y pulsar «Iniciar»):
  - se registra la suscripción en SQLite local (user_id, clave,
    precio_objetivo = precio en el momento de tocar, título si consta en
    el caption del mensaje; desde la web no consta y queda vacío);
  - se confirma con answerCallbackQuery y, si el usuario ya ha abierto el
    bot alguna vez, también con un sendMessage privado. Si nunca ha
    pulsado «Iniciar» en el bot, Telegram no deja escribirle (403): en ese
    caso el aviso emergente le pide abrir el bot y pulsar Iniciar, y la
    suscripción queda guardada igualmente. Desde la web el usuario ya
    está en el chat privado, así que la confirmación va por sendMessage.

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
MAX_PAYLOAD_START = 64  # límite del parámetro start de Telegram
PRECIO_CENTIMOS_MAX = 10_000_000  # 100.000 €: techo de cordura

# Payload de /start: solo el charset que admite Telegram en enlaces
# profundos (A-Za-z0-9_-). La clave codificada lleva guiones en vez de
# dos puntos; el precio va tras el ÚLTIMO '_' (la clave puede llevar
# guiones, pero nunca '_').
_RE_PAYLOAD_START = re.compile(r"avisa_([A-Za-z0-9][A-Za-z0-9-]*)_(\d+)")
_RE_ASIN = re.compile(r"[A-Za-z0-9]{10}")
_RE_RESTO_PCC = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_RE_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_RE_START = re.compile(r"/start(?:@[A-Za-z0-9_]+)?(?:\s+(\S+))?\s*")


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


def parsear_payload_start(payload):
    """``avisa_<clave>_<centimos>`` -> (clave, centimos) o None.

    La clave codificada usa guiones en vez de dos puntos y se reconstruye:
      - ``amazon-<ASIN>``  -> ``amazon:<ASIN>`` (ASIN de 10 caracteres)
      - ``pcc-<id/slug>``  -> ``pcc:<resto>``
      - cualquier otra     -> el slug tal cual (match por slug)

    Un slug que empiece por ``amazon-`` sin que lo siguiente sea un ASIN
    exacto (p. ej. ``amazon-echo-dot``) se trata como slug, no como
    Amazon. Validación estricta: payload de máximo 64 caracteres, charset
    de enlace profundo de Telegram, clave razonable y céntimos entre 1 y
    PRECIO_CENTIMOS_MAX. Si algo no encaja, None y no se guarda nada.
    """
    if not payload or not isinstance(payload, str):
        return None
    if len(payload) > MAX_PAYLOAD_START:
        return None
    m = _RE_PAYLOAD_START.fullmatch(payload)
    if not m:
        return None
    codificada, precio_txt = m.group(1), m.group(2)
    if len(precio_txt) > 8:  # 10_000_000 tiene 8 dígitos
        return None
    centimos = int(precio_txt)
    if not (1 <= centimos <= PRECIO_CENTIMOS_MAX):
        return None
    if codificada.startswith("amazon-"):
        resto = codificada[len("amazon-"):]
        if _RE_ASIN.fullmatch(resto):
            return "amazon:" + resto.upper(), centimos
        # No es un ASIN: puede ser un slug tipo «amazon-echo-dot».
    elif codificada.startswith("pcc-"):
        resto = codificada[len("pcc-"):].lower()
        if len(resto) >= 3 and _RE_RESTO_PCC.fullmatch(resto):
            return "pcc:" + resto, centimos
        return None
    slug = codificada.lower()
    if len(slug) >= 3 and _RE_SLUG.fullmatch(slug):
        return slug, centimos
    return None


def extraer_payload_start(texto):
    """Texto de un mensaje -> payload de /start, '' si no lleva, None si
    no es un /start. Acepta la forma ``/start@bot payload``."""
    if not texto or not isinstance(texto, str):
        return None
    m = _RE_START.fullmatch(texto.strip())
    if not m:
        return None
    return m.group(1) or ""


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

def _clave_normalizada(clave):
    """Clave comparable: el motor guarda ``asin:<ASIN>`` en el comparador
    y las suscripciones ``amazon:<ASIN>``; se unifican a ``amazon:``."""
    clave = (clave or "").strip().lower()
    if clave.startswith("asin:"):
        return "amazon:" + clave[len("asin:"):]
    return clave


def buscar_para_suscripcion(productos, clave, titulo=None):
    """Producto exacto para una suscripción: (producto, metodo).

    Primero la ``clave`` que el motor publica en comparador.json
    (``asin:``/``pcc:<slug>``/título normalizado), que es lo que permite
    que una alerta ``pcc:<slug>`` creada desde la web encuentre su
    producto aunque la URL del comparador no lleve el id numérico que
    extrae comun_bitdrop. Una suscripción ``pcc:<id numérico>`` (botón
    del canal) también casa con la clave ``pcc:<slug>-<id>`` del motor.
    Después, el slug (incluida la forma con guiones de la clave, por si
    un slug empezara por ``pcc-``) y por último el criterio conservador
    de comun_bitdrop (URL/título). Si un criterio da varios candidatos,
    no se empareja: ante la duda, no se avisa.
    """
    buscada = _clave_normalizada(clave)
    if buscada:
        candidatos = [
            p for p in productos
            if _clave_normalizada(p.get("clave")) == buscada
        ]
        if not candidatos and re.fullmatch(r"pcc:\d+", buscada):
            sufijo = "-" + buscada[len("pcc:"):]
            candidatos = [
                p for p in productos
                if _clave_normalizada(p.get("clave")).startswith("pcc:")
                and _clave_normalizada(p.get("clave")).endswith(sufijo)
            ]
        if len(candidatos) == 1:
            return candidatos[0], "clave_comparador"
        if len(candidatos) > 1:
            return None, "clave_ambigua"
        slugs = {buscada, buscada.replace(":", "-")}
        candidatos = [p for p in productos
                      if (p.get("slug") or "") in slugs]
        if len(candidatos) == 1:
            return candidatos[0], "slug"
        if len(candidatos) > 1:
            return None, "slug_ambiguo"
    return buscar_producto_exacto(productos, clave=clave, titulo=titulo)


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
        producto, metodo = buscar_para_suscripcion(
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


TEXTO_START_SIN_PAYLOAD = (
    "🔔 Para crear una alerta, toca «Avísame si baja» en una oferta del "
    "canal o en la ficha de un producto de la web de bitDrop.\n"
    "Al abrir este bot y pulsar «Iniciar», la alerta queda guardada y te "
    "avisaré aquí si el precio baja."
)
TEXTO_START_INVALIDO = (
    "No he podido crear esa alerta: el enlace no es válido.\n"
    "Créala desde el botón «🔔 Avísame si baja» de una oferta del canal "
    "o de la ficha del producto en la web."
)


def atender_start(cliente, almacen, mensaje, modo_prueba_start=False):
    """Atiende /start en chat privado (producción).

    - ``/start avisa_<clave>_<centimos>`` (botón de la web): guarda la
      suscripción con título vacío y confirma por privado igual que el
      callback del canal.
    - ``/start`` sin payload: explica en dos líneas cómo crear la alerta
      (en modo prueba, en su lugar manda el botón de prueba).
    - Payload inválido: no guarda nada y lo dice.
    Fuera de un chat privado, o si no es un /start, no hace nada.
    """
    chat = mensaje.get("chat") or {}
    if chat.get("type") != "private" or not chat.get("id"):
        return
    payload = extraer_payload_start(mensaje.get("text"))
    if payload is None:
        return
    chat_id = chat["id"]
    if not payload:
        if modo_prueba_start:
            atender_start_prueba(cliente, mensaje)
            return
        cliente.llamar("sendMessage", {
            "chat_id": chat_id,
            "text": TEXTO_START_SIN_PAYLOAD,
            "disable_web_page_preview": True,
        })
        return
    datos = parsear_payload_start(payload)
    if datos is None:
        log.info("Payload /start inválido descartado (sin guardar).")
        cliente.llamar("sendMessage", {
            "chat_id": chat_id,
            "text": TEXTO_START_INVALIDO,
            "disable_web_page_preview": True,
        })
        return
    clave, centimos = datos
    user_id = (mensaje.get("from") or {}).get("id") or chat_id
    almacen.guardar_suscripcion(
        user_id, clave, None, centimos,
        message_id=mensaje.get("message_id"), chat_id=chat_id)
    cliente.llamar("sendMessage", {
        "chat_id": chat_id,
        "text": (
            "✅ Te avisaré si baja de %s.\n"
            "Reviso el comparador de bitDrop cada hora; el aviso puede "
            "tardar un poco desde que baje en la tienda."
            % formatear_precio(centimos)),
        "disable_web_page_preview": True,
    })
    log.info("Suscripción guardada desde la web: user_id=%s clave=%s "
             "objetivo=%s.", user_id, clave, formatear_precio(centimos))


def atender_start_prueba(cliente, mensaje):
    """SOLO para la prueba de instalación (--modo-prueba-start).

    Responde a /start SIN payload en privado con un botón de prueba, para
    comprobar el circuito completo sin publicar nada en el canal. Con
    payload, /start se atiende como en producción también en modo prueba.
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
    # message siempre: el /start con payload del botón de la web es de
    # producción. Solo se atiende /start en privado; el resto se descarta.
    tipos = ["callback_query", "message"]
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
                elif "message" in update:
                    atender_start(cliente, almacen, update["message"],
                                  modo_prueba_start=args.modo_prueba_start)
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
                        help="SOLO instalación: responde a /start sin "
                             "payload con un botón de prueba en vez de la "
                             "explicación. No usar en producción.")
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
