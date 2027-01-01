#!/usr/bin/env python3
"""Tests unitarios de las funciones puras de pi-bitdrop-pro.

Ejecutar:  python3 -m unittest test_pi_bitdrop_pro -v
Sin red y sin token: solo lógica de decisión.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import caducadas
import comun_bitdrop
import listener_avisa

TS_PUBLICACION = 1_767_225_600  # 2026-01-01 00:00:00 UTC


def producto(precio_actual=120.0, actualizado=TS_PUBLICACION + 3600,
             **extra):
    base = {
        "producto": "Auriculares Ejemplo X200",
        "tienda": "Amazon",
        "url": "https://www.amazon.es/dp/B0EJEMPLO1?tag=bitdrop-21",
        "precio_actual": precio_actual,
        "minimo": 90.0,
        "media": 110.0,
        "muestras": 5,
        "actualizado": actualizado,
        "slug": "auriculares-ejemplo-x200",
    }
    base.update(extra)
    return base


class TestParseoCallback(unittest.TestCase):
    def test_valido_amazon(self):
        self.assertEqual(
            listener_avisa.parsear_callback_data("avisa:amazon:B0EJEMPLO1:9999"),
            ("amazon:B0EJEMPLO1", 9999))

    def test_valido_pcc(self):
        self.assertEqual(
            listener_avisa.parsear_callback_data("avisa:pcc:123456:2599"),
            ("pcc:123456", 2599))

    def test_clave_con_dos_puntos_extra(self):
        # La clave puede llevar más ':'; el precio va tras el último.
        self.assertEqual(
            listener_avisa.parsear_callback_data("avisa:pcc:/producto-x:1500"),
            ("pcc:/producto-x", 1500))

    def test_rechaza_otros_prefijos(self):
        self.assertIsNone(listener_avisa.parsear_callback_data("ver:amazon:X:1"))
        self.assertIsNone(listener_avisa.parsear_callback_data(""))
        self.assertIsNone(listener_avisa.parsear_callback_data(None))

    def test_rechaza_precio_invalido(self):
        for datos in ("avisa:amazon:B0EJEMPLO1:0",
                      "avisa:amazon:B0EJEMPLO1:-5",
                      "avisa:amazon:B0EJEMPLO1:99.99",
                      "avisa:amazon:B0EJEMPLO1:abc",
                      "avisa:amazon:B0EJEMPLO1:",
                      "avisa::9999"):
            self.assertIsNone(listener_avisa.parsear_callback_data(datos), datos)

    def test_rechaza_mas_de_64_bytes(self):
        datos = "avisa:pcc:/" + "a" * 60 + ":9999"
        self.assertGreater(len(datos.encode("utf-8")), 64)
        self.assertIsNone(listener_avisa.parsear_callback_data(datos))

    def test_exactamente_64_bytes_vale(self):
        clave = "pcc:" + "a" * 48  # 52 + len("avisa:") + len(":9999") = 63
        datos = "avisa:%s:9999" % clave
        self.assertLessEqual(len(datos.encode("utf-8")), 64)
        self.assertEqual(listener_avisa.parsear_callback_data(datos),
                         (clave, 9999))


class ClienteFalso:
    """Registra las llamadas a la Bot API sin red."""

    def __init__(self):
        self.llamadas = []

    def llamar(self, metodo, parametros=None, timeout=None):
        self.llamadas.append((metodo, parametros or {}))
        return {}

    def textos(self):
        return [p.get("text", "") for m, p in self.llamadas
                if m == "sendMessage"]


def mensaje_start(texto, tipo_chat="private", user_id=111):
    return {
        "message_id": 7,
        "text": texto,
        "from": {"id": user_id},
        "chat": {"id": user_id, "type": tipo_chat},
    }


class TestPayloadStart(unittest.TestCase):
    def setUp(self):
        self.cliente = ClienteFalso()
        self.almacen = listener_avisa.Almacen(":memory:")

    def activas(self):
        return self.almacen.activas()

    def test_parseo_valido_amazon_pcc_y_slug(self):
        self.assertEqual(
            listener_avisa.parsear_payload_start(
                "avisa_amazon-B0EJEMPLO1_9999"),
            ("amazon:B0EJEMPLO1", 9999))
        self.assertEqual(
            listener_avisa.parsear_payload_start(
                "avisa_pcc-auriculares-x200-123456_2599"),
            ("pcc:auriculares-x200-123456", 2599))
        self.assertEqual(
            listener_avisa.parsear_payload_start(
                "avisa_auriculares-ejemplo-x200_4999"),
            ("auriculares-ejemplo-x200", 4999))
        # Slug que empieza por amazon- sin ASIN detras: es slug.
        self.assertEqual(
            listener_avisa.parsear_payload_start("avisa_amazon-echo-dot_3999"),
            ("amazon-echo-dot", 3999))

    def test_start_valido_amazon_guarda_y_confirma(self):
        listener_avisa.atender_start(
            self.cliente, self.almacen,
            mensaje_start("/start avisa_amazon-B0EJEMPLO1_9999"))
        subs = self.activas()
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0]["clave"], "amazon:B0EJEMPLO1")
        self.assertEqual(subs[0]["precio_objetivo_centimos"], 9999)
        self.assertIsNone(subs[0]["titulo"])
        self.assertIn("✅ Te avisaré si baja de 99.99 €",
                      self.cliente.textos()[0])

    def test_start_valido_slug_guarda_por_slug(self):
        listener_avisa.atender_start(
            self.cliente, self.almacen,
            mensaje_start("/start avisa_auriculares-ejemplo-x200_4999"))
        subs = self.activas()
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0]["clave"], "auriculares-ejemplo-x200")
        self.assertEqual(subs[0]["precio_objetivo_centimos"], 4999)
        self.assertIn("✅ Te avisaré si baja de 49.99 €",
                      self.cliente.textos()[0])

    def test_start_valido_pcc_guarda_clave_reconstruida(self):
        listener_avisa.atender_start(
            self.cliente, self.almacen,
            mensaje_start("/start avisa_pcc-auriculares-x200-123456_2599"))
        subs = self.activas()
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0]["clave"], "pcc:auriculares-x200-123456")

    def test_start_invalido_no_guarda_nada(self):
        invalidos = (
            "/start avisa_amazon-B0EJEMPLO1_0",          # centimos 0
            "/start avisa_amazon-B0EJEMPLO1_10000001",   # sobre el techo
            "/start avisa_amazon-B0EJEMPLO1_abc",        # no numerico
            "/start avisa_amazon-B0EJEMPLO1",            # sin precio
            "/start avisa__9999",                        # sin clave
            "/start avisa_pcc-_9999",                    # pcc sin resto
            "/start avisa_clave/con/barras_9999",        # charset
            "/start avisa_clave.con.puntos_9999",        # charset
            "/start otro_payload_9999",                  # otro prefijo
            "/start avisa_" + "a" * 60 + "_9999",        # > 64 caracteres
        )
        for texto in invalidos:
            listener_avisa.atender_start(
                self.cliente, self.almacen, mensaje_start(texto))
            self.assertEqual(len(self.activas()), 0, texto)

    def test_start_sin_payload_responde_dos_lineas_y_no_guarda(self):
        listener_avisa.atender_start(
            self.cliente, self.almacen, mensaje_start("/start"))
        self.assertEqual(len(self.activas()), 0)
        textos = self.cliente.textos()
        self.assertEqual(len(textos), 1)
        self.assertEqual(textos[0].count("\n"), 1)  # dos lineas
        self.assertIn("canal", textos[0])
        self.assertIn("web", textos[0])

    def test_start_fuera_de_privado_o_no_start_se_ignora(self):
        listener_avisa.atender_start(
            self.cliente, self.almacen,
            mensaje_start("/start avisa_amazon-B0EJEMPLO1_9999",
                          tipo_chat="group"))
        listener_avisa.atender_start(
            self.cliente, self.almacen, mensaje_start("hola"))
        self.assertEqual(len(self.activas()), 0)
        self.assertEqual(self.cliente.llamadas, [])

    def test_modo_prueba_sin_payload_manda_boton_prueba(self):
        listener_avisa.atender_start(
            self.cliente, self.almacen, mensaje_start("/start"),
            modo_prueba_start=True)
        self.assertEqual(len(self.activas()), 0)
        parametros = self.cliente.llamadas[0][1]
        boton = parametros["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(boton["callback_data"],
                         "avisa:amazon:PRUEBA0000:9999")

    def test_buscar_para_suscripcion_por_clave_del_comparador(self):
        # El motor publica clave asin:/pcc:<slug>; la suscripcion web es
        # amazon:/pcc:<slug> y debe casar aunque la URL no lleve el id.
        p_amazon = producto(clave="asin:B0EJEMPLO1",
                            url="https://www.chollometro.com/o/1")
        encontrado, metodo = listener_avisa.buscar_para_suscripcion(
            [p_amazon], clave="amazon:B0EJEMPLO1")
        self.assertIs(encontrado, p_amazon)
        self.assertEqual(metodo, "clave_comparador")
        p_pcc = producto(clave="pcc:auriculares-x200-123456",
                         url="https://www.chollometro.com/o/2")
        encontrado, _ = listener_avisa.buscar_para_suscripcion(
            [p_pcc], clave="pcc:auriculares-x200-123456")
        self.assertIs(encontrado, p_pcc)
        # Suscripcion del canal pcc:<id> contra clave pcc:<slug>-<id>.
        encontrado, _ = listener_avisa.buscar_para_suscripcion(
            [p_pcc], clave="pcc:123456")
        self.assertIs(encontrado, p_pcc)
        # Slug tal cual.
        encontrado, metodo = listener_avisa.buscar_para_suscripcion(
            [producto()], clave="auriculares-ejemplo-x200")
        self.assertIsNotNone(encontrado)
        self.assertEqual(metodo, "slug")


class TestDebeAvisar(unittest.TestCase):
    def test_bajada(self):
        self.assertTrue(listener_avisa.debe_avisar(89.99, 9999))

    def test_igual_no_avisa(self):
        self.assertFalse(listener_avisa.debe_avisar(99.99, 9999))

    def test_subida_no_avisa(self):
        self.assertFalse(listener_avisa.debe_avisar(109.99, 9999))

    def test_un_centimo_basta(self):
        self.assertTrue(listener_avisa.debe_avisar(99.98, 9999))

    def test_sin_precio_no_avisa(self):
        self.assertFalse(listener_avisa.debe_avisar(None, 9999))
        self.assertFalse(listener_avisa.debe_avisar(0, 9999))
        self.assertFalse(listener_avisa.debe_avisar("abc", 9999))


class TestEsCaducada(unittest.TestCase):
    def test_subida_suficiente(self):
        caducada, motivo = caducadas.es_caducada(
            100.0, producto(precio_actual=115.0), TS_PUBLICACION)
        self.assertTrue(caducada)
        self.assertEqual(motivo, "subida_confirmada")

    def test_exactamente_10_por_ciento(self):
        caducada, _ = caducadas.es_caducada(
            100.0, producto(precio_actual=110.0), TS_PUBLICACION)
        self.assertTrue(caducada)

    def test_subida_insuficiente(self):
        caducada, motivo = caducadas.es_caducada(
            100.0, producto(precio_actual=109.99), TS_PUBLICACION)
        self.assertFalse(caducada)
        self.assertEqual(motivo, "subida_insuficiente")

    def test_precio_igual_o_menor(self):
        for actual in (100.0, 90.0):
            caducada, _ = caducadas.es_caducada(
                100.0, producto(precio_actual=actual), TS_PUBLICACION)
            self.assertFalse(caducada)

    def test_sin_datos_nunca_marca(self):
        caducada, motivo = caducadas.es_caducada(100.0, None, TS_PUBLICACION)
        self.assertFalse(caducada)
        self.assertEqual(motivo, "sin_datos")

    def test_dato_anterior_a_publicacion(self):
        caducada, motivo = caducadas.es_caducada(
            100.0,
            producto(precio_actual=150.0,
                     actualizado=TS_PUBLICACION - 60),
            TS_PUBLICACION)
        self.assertFalse(caducada)
        self.assertEqual(motivo, "dato_anterior_a_publicacion")

    def test_dato_en_el_mismo_instante_no_vale(self):
        caducada, _ = caducadas.es_caducada(
            100.0,
            producto(precio_actual=150.0, actualizado=TS_PUBLICACION),
            TS_PUBLICACION)
        self.assertFalse(caducada)

    def test_actualizado_en_texto_madrid(self):
        # Formato real del comparador, hora de Madrid (UTC+1 en enero):
        # 2026-01-01 02:00 Madrid = 01:00 UTC, posterior a la publicación.
        caducada, _ = caducadas.es_caducada(
            100.0,
            producto(precio_actual=150.0,
                     actualizado="2026-01-01 02:00:00"),
            TS_PUBLICACION)
        self.assertTrue(caducada)

    def test_sin_fecha_no_marca(self):
        caducada, motivo = caducadas.es_caducada(
            100.0, producto(precio_actual=150.0, actualizado=None),
            TS_PUBLICACION)
        self.assertFalse(caducada)
        self.assertEqual(motivo, "sin_fecha_actualizado")


class TestCaptionMarcado(unittest.TestCase):
    CAPTION = ("🔥 Auriculares Ejemplo X200\n"
               "💶 99,99 € (antes 149,99 €)\n"
               "Enlace de afiliado")

    def test_antepone_marca_y_conserva_todo(self):
        marcado = caducadas.construir_caption_marcado(self.CAPTION, 129.99)
        self.assertTrue(marcado.startswith("❌ Ya no está"))
        self.assertIn("129.99 €", marcado)
        self.assertTrue(marcado.endswith(self.CAPTION))
        self.assertIn("Enlace de afiliado", marcado)

    def test_sin_precio_actual(self):
        marcado = caducadas.construir_caption_marcado(self.CAPTION)
        self.assertTrue(marcado.startswith("❌ Ya no está\n\n"))

    def test_ya_marcado_devuelve_none(self):
        marcado = caducadas.construir_caption_marcado(self.CAPTION, 129.99)
        self.assertIsNone(caducadas.construir_caption_marcado(marcado, 139.99))

    def test_caption_vacio(self):
        self.assertIsNone(caducadas.construir_caption_marcado(""))
        self.assertIsNone(caducadas.construir_caption_marcado(None))

    def test_caption_largo_respeta_limite_y_afiliado(self):
        largo = ("🔥 Producto\n" + "descripcion larga " * 80
                 + "\nEnlace de afiliado")
        marcado = caducadas.construir_caption_marcado(largo, 129.99)
        self.assertLessEqual(len(marcado), caducadas.LIMITE_CAPTION)
        self.assertIn("Enlace de afiliado", marcado)
        self.assertTrue(marcado.startswith("❌ Ya no está"))


class TestEmparejamiento(unittest.TestCase):
    def test_por_clave_amazon(self):
        encontrado, metodo = comun_bitdrop.buscar_producto_exacto(
            [producto()], clave="amazon:B0EJEMPLO1")
        self.assertIsNotNone(encontrado)
        self.assertEqual(metodo, "clave")

    def test_por_clave_pcc(self):
        p = producto(url="https://www.pccomponentes.com/auriculares-x200-123456")
        encontrado, metodo = comun_bitdrop.buscar_producto_exacto(
            [p], clave="pcc:123456")
        self.assertIsNotNone(encontrado)
        self.assertEqual(metodo, "clave")

    def test_clave_distinta_no_empareja(self):
        encontrado, _ = comun_bitdrop.buscar_producto_exacto(
            [producto()], clave="amazon:B0OTRO0000")
        self.assertIsNone(encontrado)

    def test_por_titulo_exacto_normalizado(self):
        encontrado, metodo = comun_bitdrop.buscar_producto_exacto(
            [producto()], titulo="¡Auriculares   EJEMPLO x200!")
        self.assertIsNotNone(encontrado)
        self.assertEqual(metodo, "titulo")

    def test_titulo_parecido_no_empareja(self):
        encontrado, _ = comun_bitdrop.buscar_producto_exacto(
            [producto()], titulo="Auriculares Ejemplo X200 Pro")
        self.assertIsNone(encontrado)

    def test_titulo_ambiguo_no_empareja(self):
        otro = producto(url="https://www.amazon.es/dp/B0EJEMPLO2")
        encontrado, motivo = comun_bitdrop.buscar_producto_exacto(
            [producto(), otro], titulo="Auriculares Ejemplo X200")
        self.assertIsNone(encontrado)
        self.assertEqual(motivo, "titulo_ambiguo")

    def test_clave_ambigua_no_empareja(self):
        encontrado, motivo = comun_bitdrop.buscar_producto_exacto(
            [producto(), producto()], clave="amazon:B0EJEMPLO1")
        self.assertIsNone(encontrado)
        self.assertEqual(motivo, "clave_ambigua")


class TestMarkupEHistorial(unittest.TestCase):
    def test_markup_solo_historial_por_slug(self):
        markup = caducadas.construir_markup({}, producto())
        botones = markup["inline_keyboard"][0]
        self.assertEqual(len(botones), 1)
        self.assertEqual(
            botones[0]["url"],
            "https://tarasnk3.github.io/bitdrop-web/producto/"
            "auriculares-ejemplo-x200.html")

    def test_markup_sin_historial_quita_botones(self):
        markup = caducadas.construir_markup({}, {"producto": "X"})
        self.assertEqual(markup, {"inline_keyboard": []})

    def test_normalizar_publicaciones_formato_bot(self):
        historial = {"publicados": {"amazon:B0EJEMPLO1": {
            "message_id": 42, "caption": "texto", "enlace": "https://x",
            "titulo": "Auriculares", "precio": 99.99,
            "ts": TS_PUBLICACION}}}
        pubs = caducadas.normalizar_publicaciones(historial)
        self.assertEqual(len(pubs), 1)
        self.assertEqual(pubs[0]["clave_producto"], "amazon:B0EJEMPLO1")
        self.assertEqual(pubs[0]["enlace_tienda"], "https://x")
        self.assertEqual(pubs[0]["ts"], TS_PUBLICACION)


if __name__ == "__main__":
    unittest.main()
