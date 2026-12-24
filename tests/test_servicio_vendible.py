"""Tests del servicio vendible: todo real, cobro cerrado, aprobacion humana."""
import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from core.servicio_vendible import (
    PLANES, IAError, ServicioVendible, cobro_estado, validar_borrador,
)

TOKEN = "test-token-" + "x" * 32


def servicio(env=None, transport=None):
    return ServicioVendible(":memory:", env=env or {}, ia_transport=transport)


def interesado(svc):
    return svc.registrar_interesado(
        "Negocio Ejemplo", "hola@ejemplo.es", "quiero automatizar tareas",
        plan_id="profesional", consentimiento=True)


class PlanesYCobroTests(unittest.TestCase):
    def test_planes_reales_149_299_499(self):
        precios = {p["id"]: p["precio_mensual_eur"] for p in PLANES.values()}
        self.assertEqual(precios, {"esencial": 149, "profesional": 299, "premium": 499})

    def test_cobro_cerrado_por_defecto(self):
        estado = cobro_estado({})
        self.assertFalse(estado["cobro_abierto"])
        self.assertFalse(estado["procesa_pagos"])

    def test_cobro_solo_abre_con_alta_iae_y_renta(self):
        parcial = cobro_estado({"R3DM_ALTA_AUTONOMO": "1", "R3DM_IAE": "1"})
        self.assertFalse(parcial["cobro_abierto"])
        completo = cobro_estado({"R3DM_ALTA_AUTONOMO": "1", "R3DM_IAE": "1",
                                 "R3DM_RENTA_COMPATIBLE": "1"})
        self.assertTrue(completo["cobro_abierto"])

    def test_escala_3000_es_aritmetica_no_promesa(self):
        escala = servicio().escala_3000()
        self.assertEqual(escala["por_plan"]["esencial"]["clientes_para_3000"], 21)
        self.assertEqual(escala["por_plan"]["profesional"]["clientes_para_3000"], 11)
        self.assertEqual(escala["por_plan"]["premium"]["clientes_para_3000"], 7)
        for datos in escala["por_plan"].values():
            self.assertGreaterEqual(datos["ingreso_mensual_eur"], 3000)
        self.assertIn("no promesa", escala["nota"])


class InteresadoYBorradorTests(unittest.TestCase):
    def test_sin_consentimiento_no_se_registra(self):
        with self.assertRaises(ValueError):
            servicio().registrar_interesado("A", "a@b.es", "x", consentimiento=False)

    def test_borrador_plantilla_solo_precio_real_y_pendiente(self):
        svc = servicio()
        borrador = svc.crear_borrador(interesado(svc)["id"], "profesional")
        self.assertEqual(borrador["estado"], "pendiente_aprobacion")
        self.assertIn("299 €/mes", borrador["texto"])
        self.assertIn("soy Joan", borrador["texto"])
        self.assertEqual(validar_borrador(borrador["texto"], "profesional"), [])

    def test_barrera_rechaza_importes_y_promesas_inventadas(self):
        self.assertTrue(validar_borrador("Solo 99 €/mes, clientes satisfechos", "esencial"))
        self.assertTrue(validar_borrador("Plan por 149 € con descuento", "esencial"))
        self.assertTrue(validar_borrador("Sin precio citado", "esencial"))

    def test_no_marcar_enviado_sin_aprobacion_humana(self):
        svc = servicio()
        borrador = svc.crear_borrador(interesado(svc)["id"], "esencial")
        with self.assertRaises(PermissionError):
            svc.marcar_enviado(borrador["id"], "Joan", "email")
        svc.aprobar_borrador(borrador["id"], "Joan")
        enviado = svc.marcar_enviado(borrador["id"], "Joan", "email")
        self.assertEqual(enviado["estado"], "marcado_enviado_por_humano")

    def test_seguimiento_2_5_10_y_para_si_responde(self):
        svc = servicio()
        persona = interesado(svc)
        borrador = svc.crear_borrador(persona["id"], "esencial")
        svc.aprobar_borrador(borrador["id"], "Joan")
        inicio = datetime(2026, 12, 24, tzinfo=timezone.utc)
        svc.marcar_enviado(borrador["id"], "Joan", "email", enviado_en=inicio)
        self.assertEqual(svc.seguimientos_pendientes(inicio + timedelta(days=1)), [])
        vencidos = svc.seguimientos_pendientes(inicio + timedelta(days=5))
        self.assertEqual([s["dia"] for s in vencidos], [2, 5])
        svc.registrar_respuesta(persona["id"])
        self.assertEqual(svc.seguimientos_pendientes(inicio + timedelta(days=30)), [])


class IAGratuitaTests(unittest.TestCase):
    def test_sin_clave_error_honesto(self):
        svc = servicio(env={})
        with self.assertRaises(IAError):
            svc.crear_borrador(interesado(svc)["id"], "esencial", modo="ia")

    def test_openrouter_solo_modelos_free(self):
        env = {"SERVICIO_IA_PROVEEDOR": "openrouter",
               "SERVICIO_IA_MODELO": "algun/modelo-de-pago",
               "OPENROUTER_API_KEY": "no-es-una-clave-real"}
        svc = servicio(env=env)
        with self.assertRaises(IAError):
            svc.crear_borrador(interesado(svc)["id"], "esencial", modo="ia")

    def test_ia_con_transporte_inyectado_y_barrera(self):
        def transporte_ok(url, headers, payload):
            return {"choices": [{"message": {"content":
                    "Hola, soy Joan. Plan Esencial: 149 €/mes, IVA no incluido. "
                    "El cobro esta cerrado hasta el alta y el IAE."}}]}
        env = {"SERVICIO_IA_PROVEEDOR": "openrouter",
               "SERVICIO_IA_MODELO": "algun/modelo:free",
               "OPENROUTER_API_KEY": "no-es-una-clave-real"}
        svc = servicio(env=env, transport=transporte_ok)
        borrador = svc.crear_borrador(interesado(svc)["id"], "esencial", modo="ia")
        self.assertEqual(borrador["modo"], "ia")

        def transporte_inventa(url, headers, payload):
            return {"choices": [{"message": {"content":
                    "Solo 49 €/mes, garantizado para miles de clientes."}}]}
        svc2 = servicio(env=env, transport=transporte_inventa)
        with self.assertRaises(ValueError):
            svc2.crear_borrador(interesado(svc2)["id"], "esencial", modo="ia")


class CuentasTests(unittest.TestCase):
    def test_estado_inicial_es_cero_real(self):
        svc = servicio()
        self.assertEqual(svc.estado()["interesados_reales"], 0)
        cuentas = svc.resumen_cuentas()
        self.assertEqual(cuentas["ingresos_confirmados"], 0)
        self.assertEqual(cuentas["neto_disponible_eur"], 0)

    def test_ingreso_rechazado_con_cobro_cerrado(self):
        with self.assertRaises(PermissionError):
            servicio().registrar_ingreso_real("Plan", 299, confirmado_banco=True)

    def test_hacienda_primero_y_solo_neto(self):
        env = {"R3DM_ALTA_AUTONOMO": "1", "R3DM_IAE": "1", "R3DM_RENTA_COMPATIBLE": "1"}
        svc = servicio(env=env)
        with self.assertRaises(ValueError):  # sin confirmar en banco, no entra
            svc.registrar_ingreso_real("Plan Profesional", 299, confirmado_banco=False)
        ingreso = svc.registrar_ingreso_real("Plan Profesional", 299, confirmado_banco=True)
        self.assertEqual(ingreso["iva_apartado_eur"], 62.79)
        self.assertEqual(ingreso["irpf_reservado_eur"], 59.8)
        self.assertEqual(ingreso["neto_disponible_eur"], 239.2)
        cuentas = svc.resumen_cuentas()
        self.assertEqual(cuentas["neto_disponible_eur"], 239.2)
        self.assertEqual(cuentas["hacienda_apartado"]["iva_apartado_eur"], 62.79)


class ApiServicioTests(unittest.TestCase):
    def setUp(self):
        from api_server import build_server
        self.tmp = tempfile.TemporaryDirectory()
        db = str(Path(self.tmp.name) / "api.db")
        self.server = build_server("127.0.0.1", 0, database=db, api_token=TOKEN,
                                   servicio=ServicioVendible(db, env={}))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown(); self.server.server_close()
        self.thread.join(timeout=2); self.tmp.cleanup()

    def request(self, path, method="GET", body=None, token=TOKEN):
        headers = {"X-Multitareas-Token": token} if token else {}
        data = None
        if body is not None:
            data = json.dumps(body).encode(); headers["Content-Type"] = "application/json"
        return urlopen(Request(self.base + path, data=data, headers=headers, method=method), timeout=3)

    def test_rutas_servicio_protegidas_y_flujo_completo(self):
        with self.assertRaises(HTTPError) as error:
            self.request("/api/servicio/estado", token="")
        self.assertEqual(error.exception.code, 401)

        with self.request("/api/servicio/planes") as resp:
            planes = json.loads(resp.read())
        self.assertEqual([p["precio_mensual_eur"] for p in planes["planes"]], [149, 299, 499])
        self.assertFalse(planes["cobro"]["cobro_abierto"])

        with self.request("/api/servicio/interesados", "POST",
                          {"nombre": "Negocio Ejemplo", "contacto": "hola@ejemplo.es",
                           "necesidad": "automatizar tareas", "consentimiento": True}) as resp:
            persona = json.loads(resp.read()); self.assertEqual(resp.status, 201)

        with self.request("/api/servicio/borradores", "POST",
                          {"interesado_id": persona["id"], "plan_id": "esencial"}) as resp:
            borrador = json.loads(resp.read())

        # Sin aprobacion humana no se puede marcar enviado.
        with self.assertRaises(HTTPError) as error:
            self.request(f"/api/servicio/borradores/{borrador['id']}/marcar-enviado", "POST",
                         {"enviado_por": "Joan", "canal": "email"})
        self.assertEqual(error.exception.code, 403)

        with self.request(f"/api/servicio/borradores/{borrador['id']}/aprobar", "POST",
                          {"aprobado_por": "Joan"}) as resp:
            self.assertEqual(json.loads(resp.read())["estado"], "aprobado")
        with self.request(f"/api/servicio/borradores/{borrador['id']}/marcar-enviado", "POST",
                          {"enviado_por": "Joan", "canal": "email"}) as resp:
            self.assertEqual(json.loads(resp.read())["estado"], "marcado_enviado_por_humano")

        # Cobro cerrado por API: registrar ingreso devuelve 403.
        with self.assertRaises(HTTPError) as error:
            self.request("/api/servicio/cuentas/ingresos", "POST",
                         {"concepto": "Plan", "base_eur": 149, "confirmado_banco": True})
        self.assertEqual(error.exception.code, 403)

        with self.request("/api/servicio/estado") as resp:
            estado = json.loads(resp.read())
        self.assertEqual(estado["interesados_reales"], 1)
        self.assertFalse(estado["mensajes_automaticos"])


if __name__ == "__main__":
    unittest.main()
