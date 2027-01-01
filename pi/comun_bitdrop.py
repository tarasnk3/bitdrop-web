#!/usr/bin/env python3
"""Utilidades compartidas por listener_avisa.py y caducadas.py (bitDrop, Pi).

Solo biblioteca estándar de Python 3. Sin dependencias que instalar.

Criterio de emparejamiento de productos (conservador, en este orden):
  1. Clave exacta: la clave del producto (``amazon:<ASIN>`` o ``pcc:<id>``,
     el mismo formato que usa el bot) coincide con la clave extraída de la
     URL de tienda del producto del comparador.
  2. Slug exacto: la clave o el slug buscado coincide con el ``slug`` del
     comparador.
  3. Título exacto normalizado: minúsculas, sin acentos ni puntuación,
     espacios colapsados; solo vale si hay UN único producto con ese título.

Si un criterio da más de un candidato, se considera ambiguo y NO se
empareja: ante la duda, ni se avisa ni se marca nada como caducado.

Límites conocidos del criterio:
  - Si el comparador no tiene el producto (o su URL no contiene ASIN/SKU),
    no habrá emparejamiento por clave y solo quedaría el título exacto.
  - Variantes (capacidad, color) con títulos idénticos en el comparador
    quedan fuera por ambiguas; con títulos distintos no se confunden.
  - El precio del comparador puede venir de otro vendedor o estar
    desactualizado: por eso caducadas.py exige además que el dato sea
    posterior a la publicación y la subida sea de al menos un 10 %.
"""

import json
import os
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

try:
    from zoneinfo import ZoneInfo

    ZONA_MADRID = ZoneInfo("Europe/Madrid")
except Exception:  # pragma: no cover - en la Pi (Debian) zoneinfo existe
    ZONA_MADRID = timezone.utc

COMPARADOR_URL_DEFECTO = "https://tarasnk3.github.io/bitdrop-web/comparador.json"
WEB_BASE_DEFECTO = "https://tarasnk3.github.io/bitdrop-web"
CANAL_DEFECTO = "@bitdrop_es"


# ───────────────────────── Token (nunca en el código) ─────────────────────────

class ErrorConfiguracion(Exception):
    """Falta el token o el archivo de configuración no es seguro."""


def leer_token(ruta_config=None, variable_entorno="BITDROP_TELEGRAM_TOKEN"):
    """Lee el token de Telegram de la variable de entorno o de un archivo 600.

    El archivo de configuración es texto plano con líneas CLAVE=VALOR; se
    acepta la clave TELEGRAM_BOT_TOKEN o BITDROP_TELEGRAM_TOKEN. Si el
    archivo es legible por grupo u otros, se rechaza: el token no debe
    quedar expuesto a otros usuarios de la Pi.
    """
    token = (os.environ.get(variable_entorno) or "").strip()
    if token:
        return token
    if not ruta_config:
        raise ErrorConfiguracion(
            "Sin token: define %s o pasa --config con un archivo 600."
            % variable_entorno)
    if not os.path.exists(ruta_config):
        raise ErrorConfiguracion("No existe el archivo de configuración: %s"
                                 % ruta_config)
    permisos = os.stat(ruta_config).st_mode & 0o777
    if permisos & 0o077:
        raise ErrorConfiguracion(
            "El archivo %s tiene permisos %03o; debe ser 600 "
            "(chmod 600 %s)." % (ruta_config, permisos, ruta_config))
    with open(ruta_config, "r", encoding="utf-8") as f:
        for linea in f:
            linea = linea.strip()
            if not linea or linea.startswith("#") or "=" not in linea:
                continue
            clave, valor = linea.split("=", 1)
            if clave.strip() in ("TELEGRAM_BOT_TOKEN", "BITDROP_TELEGRAM_TOKEN"):
                token = valor.strip().strip('"').strip("'")
                if token:
                    return token
    raise ErrorConfiguracion(
        "El archivo %s no contiene TELEGRAM_BOT_TOKEN=..." % ruta_config)


# ───────────────────────── Cliente Telegram mínimo ─────────────────────────

class ErrorTelegram(Exception):
    def __init__(self, codigo, descripcion):
        super().__init__("Telegram %s: %s" % (codigo, descripcion))
        self.codigo = codigo
        self.descripcion = descripcion


class ClienteTelegram:
    """Llamadas a la Bot API. El token va en la URL, así que ningún mensaje
    de error ni log de esta clase incluye la URL completa."""

    def __init__(self, token, timeout=70):
        self._token = token
        self._timeout = timeout

    def llamar(self, metodo, parametros=None, timeout=None):
        url = "https://api.telegram.org/bot%s/%s" % (self._token, metodo)
        datos = json.dumps(parametros or {}).encode("utf-8")
        peticion = urllib.request.Request(
            url, data=datos,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(
                    peticion, timeout=timeout or self._timeout) as respuesta:
                cuerpo = json.load(respuesta)
        except urllib.error.HTTPError as e:
            try:
                cuerpo = json.load(e)
            except Exception:
                raise ErrorTelegram(e.code, "respuesta no válida")
            raise ErrorTelegram(
                cuerpo.get("error_code", e.code),
                cuerpo.get("description", "error desconocido"))
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            # Sin la URL (lleva el token): solo el motivo de red.
            raise ErrorTelegram(0, "red: %s" % getattr(e, "reason", e))
        if not cuerpo.get("ok"):
            raise ErrorTelegram(cuerpo.get("error_code", 0),
                                cuerpo.get("description", "error desconocido"))
        return cuerpo.get("result")


# ───────────────────────── Comparador público ─────────────────────────

def descargar_comparador(url=COMPARADOR_URL_DEFECTO, timeout=30):
    """Descarga comparador.json y devuelve la lista de productos."""
    peticion = urllib.request.Request(
        url, headers={"User-Agent": "bitdrop-pi/1.0"})
    with urllib.request.urlopen(peticion, timeout=timeout) as respuesta:
        datos = json.load(respuesta)
    return extraer_productos(datos)


def cargar_comparador_archivo(ruta):
    with open(ruta, "r", encoding="utf-8") as f:
        return extraer_productos(json.load(f))


def extraer_productos(datos):
    if isinstance(datos, dict):
        productos = datos.get("productos") or []
    elif isinstance(datos, list):
        productos = datos
    else:
        productos = []
    return [p for p in productos if isinstance(p, dict)]


# ───────────────────────── Claves y emparejamiento ─────────────────────────

def extraer_clave_producto(url_tienda):
    """Misma clave que usa el bot: ASIN en Amazon, id numérico en PcComponentes."""
    if not url_tienda:
        return None
    m = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})", url_tienda)
    if m:
        return "amazon:%s" % m.group(1)
    host = (urllib.parse.urlparse(url_tienda).hostname or "").lower()
    if "pccomponentes." in host:
        path = urllib.parse.urlparse(url_tienda).path.rstrip("/")
        m = re.search(r"-(\d{4,})$", path)
        if m:
            return "pcc:%s" % m.group(1)
        return "pcc:%s" % path
    return None


def normalizar_titulo(titulo):
    """Minúsculas, sin acentos, sin puntuación, espacios colapsados."""
    texto = unicodedata.normalize("NFKD", titulo or "")
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    texto = re.sub(r"[^a-z0-9]+", " ", texto.lower())
    return " ".join(texto.split())


def buscar_producto_exacto(productos, clave=None, titulo=None, slug=None):
    """Busca UN producto exacto en el comparador.

    Devuelve (producto, metodo) o (None, motivo). Ver el criterio y sus
    límites en la cabecera del módulo.
    """
    if clave:
        clave_norm = clave.strip().lower()
        candidatos = [
            p for p in productos
            if (extraer_clave_producto(p.get("url")) or "").lower() == clave_norm
        ]
        if len(candidatos) == 1:
            return candidatos[0], "clave"
        if len(candidatos) > 1:
            return None, "clave_ambigua"
    slug_buscado = slug or clave
    if slug_buscado:
        candidatos = [p for p in productos
                      if (p.get("slug") or "") == slug_buscado]
        if len(candidatos) == 1:
            return candidatos[0], "slug"
        if len(candidatos) > 1:
            return None, "slug_ambiguo"
    if titulo:
        titulo_norm = normalizar_titulo(titulo)
        if titulo_norm:
            candidatos = [
                p for p in productos
                if normalizar_titulo(p.get("producto")) == titulo_norm
            ]
            if len(candidatos) == 1:
                return candidatos[0], "titulo"
            if len(candidatos) > 1:
                return None, "titulo_ambiguo"
    return None, "sin_coincidencia"


# ───────────────────────── Fechas y precios ─────────────────────────

def parsear_ts(valor):
    """Convierte a epoch (segundos) un ts numérico o una fecha en texto.

    Acepta ISO 8601 (con o sin zona) y el formato del comparador
    "2026-12-22 09:15:18", que se interpreta en hora de Europe/Madrid.
    Devuelve None si no se puede interpretar.
    """
    if valor is None:
        return None
    if isinstance(valor, (int, float)):
        return int(valor)
    texto = str(valor).strip()
    if not texto:
        return None
    if texto.isdigit():
        return int(texto)
    try:
        fecha = datetime.fromisoformat(texto.replace("Z", "+00:00"))
    except ValueError:
        return None
    if fecha.tzinfo is None:
        fecha = fecha.replace(tzinfo=ZONA_MADRID)
    return int(fecha.timestamp())


def a_centimos(precio):
    """Precio en euros (float o texto) a céntimos enteros; None si no vale."""
    try:
        valor = float(str(precio).replace(",", "."))
    except (TypeError, ValueError):
        return None
    if valor <= 0:
        return None
    return int(round(valor * 100))


def formatear_precio(centimos):
    return "%.2f €" % (centimos / 100.0)
