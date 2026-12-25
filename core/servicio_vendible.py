"""Servicio vendible de Multitareas Autopilot: interesados, borradores,
seguimiento y cuentas honestas.

Reglas duras (no negociables en codigo):
- Todo real: sin clientes, ventas ni resultados inventados. Hoy el estado
  sale de la base de datos; si no hay registros, es cero.
- Cobro cerrado por codigo hasta que existan alta de autonomo, IAE y
  compatibilidad con la renta confirmadas por variables de entorno que
  solo pone Joan. Este modulo nunca procesa pagos ni guarda tarjetas.
- Ningun mensaje se envia desde aqui. Un borrador solo puede marcarse
  como enviado tras aprobacion humana, y lo envia una persona a mano.
- Precios unicos reales: los de PLANES. La barrera anti-invencion rechaza
  borradores con otros importes o con promesas/testimonios inventados.
- IA opcional y gratuita: Gemini, Groq u OpenRouter (solo modelos
  ``:free``) configurados por variables de entorno. Sin clave, error
  honesto; nunca hay claves en el codigo.
- Cuentas: primero Hacienda (IVA apartado y reserva de IRPF), solo el
  neto es disponible. El bruto nunca se presenta como ganancia.
"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

# No habia precios previos en el repositorio (verificado por busqueda de
# codigo y lectura de README/api_server): estos son los unicos planes.
PLANES = {
    "esencial": {
        "id": "esencial",
        "nombre": "Esencial",
        "precio_mensual_eur": 149,
        "iva_incluido": False,
        "incluye": [
            "Hasta 20 tareas locales al mes del catálogo real (81 tareas, 29 con ejecución local)",
            "Entrada y clasificación de interesados con seguimiento a 2, 5 y 10 dias",
            "Borradores de respuesta y presupuesto revisados por una persona antes de enviar",
        ],
    },
    "profesional": {
        "id": "profesional",
        "nombre": "Profesional",
        "precio_mensual_eur": 299,
        "iva_incluido": False,
        "incluye": [
            "Hasta 60 tareas locales al mes del catálogo real (81 tareas, 29 con ejecución local)",
            "Todo lo del plan Esencial",
            "Planificación de tareas propuesta por IA gratuita y aprobada por una persona",
            "Resumen mensual de cuentas con Hacienda apartado y neto disponible",
        ],
    },
    "premium": {
        "id": "premium",
        "nombre": "Premium",
        "precio_mensual_eur": 499,
        "iva_incluido": False,
        "incluye": [
            "Hasta 150 tareas locales al mes del catálogo real (81 tareas, 29 con ejecución local)",
            "Todo lo del plan Profesional",
            "Prioridad en la cola local de tareas",
            "Revisión mensual del seguimiento comercial pendiente",
        ],
    },
}

DIAS_SEGUIMIENTO = (2, 5, 10)
OBJETIVO_MENSUAL_EUR = 3000

_FRASES_PROHIBIDAS = (
    "garantiz", "clientes satisfechos", "caso de exito", "casos de exito",
    "testimonio", "descuento", "oferta limitada", "resultados asegurados",
    "multiplica tus ventas", "duplica tus ventas", "% de mejora",
    "miles de clientes", "cientos de clientes",
)


def _ahora() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _parse_iso(valor: str) -> datetime:
    dt = datetime.fromisoformat(valor)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def cobro_estado(env: dict | None = None) -> dict:
    """Cobro cerrado salvo que Joan confirme alta, IAE y renta por entorno."""
    env = os.environ if env is None else env
    requisitos = {
        "alta_autonomo": env.get("R3DM_ALTA_AUTONOMO") == "1",
        "iae": env.get("R3DM_IAE") == "1",
        "renta_compatible": env.get("R3DM_RENTA_COMPATIBLE") == "1",
    }
    abierto = all(requisitos.values())
    return {
        "cobro_abierto": abierto,
        "requisitos": requisitos,
        "motivo": None if abierto else (
            "Cobro cerrado: falta confirmar alta de autonomo, IAE y "
            "compatibilidad con la renta. No se cobra nada hasta entonces."
        ),
        "procesa_pagos": False,
        "nota": "Este modulo no procesa pagos; el cobro, cuando se abra, "
                "sera directo a la cuenta de Joan con su proveedor/banco.",
    }


def validar_borrador(texto: str, plan_id: str) -> list[str]:
    """Barrera anti-invencion. Devuelve la lista de problemas (vacia = ok)."""
    if plan_id not in PLANES:
        return [f"plan desconocido: {plan_id}"]
    if not isinstance(texto, str) or not texto.strip():
        return ["borrador vacio"]
    problemas: list[str] = []
    precio = PLANES[plan_id]["precio_mensual_eur"]
    # Todo importe en euros del texto debe ser el precio real del plan.
    for bruto in re.findall(r"(\d+(?:[.,]\d+)?)\s*(?:€|euros?\b)", texto, re.I):
        valor = float(bruto.replace(",", "."))
        if valor != precio:
            problemas.append(f"importe no real en el borrador: {bruto} (precio real: {precio})")
    if not re.search(rf"\b{precio}\s*(?:€|euros?\b)", texto, re.I):
        problemas.append(f"el borrador no cita el precio real del plan ({precio} €/mes)")
    bajo = texto.lower()
    for frase in _FRASES_PROHIBIDAS:
        if frase in bajo:
            problemas.append(f"promesa o prueba social no verificada: «{frase}»")
    if "pulpo" in bajo:
        problemas.append("nombre interno en texto para el cliente")
    return problemas


class IAError(RuntimeError):
    """Error honesto de configuracion/disponibilidad de la IA gratuita."""


def _ia_config(env: dict) -> tuple[str, str, str]:
    proveedor = (env.get("SERVICIO_IA_PROVEEDOR") or "").strip().lower()
    modelo = (env.get("SERVICIO_IA_MODELO") or "").strip()
    claves = {
        "gemini": env.get("GEMINI_API_KEY") or "",
        "groq": env.get("GROQ_API_KEY") or "",
        "openrouter": env.get("OPENROUTER_API_KEY") or "",
    }
    if proveedor not in claves:
        raise IAError(
            "IA no configurada: pon SERVICIO_IA_PROVEEDOR=gemini|groq|openrouter, "
            "SERVICIO_IA_MODELO y la clave gratuita correspondiente en el entorno. "
            "Sin clave no se genera borrador con IA; usa el borrador de plantilla.")
    if not modelo:
        raise IAError("Falta SERVICIO_IA_MODELO (modelo gratuito) en el entorno.")
    if proveedor == "openrouter" and not modelo.endswith(":free"):
        raise IAError("OpenRouter solo admite modelos :free en este servicio (gratis, sin gasto).")
    if not claves[proveedor]:
        raise IAError(f"Falta la clave gratuita de {proveedor} en el entorno; no hay claves en el codigo.")
    return proveedor, modelo, claves[proveedor]


def _llamar_ia(proveedor: str, modelo: str, clave: str, prompt: str, transport=None) -> str:
    """Llama al proveedor gratuito. ``transport`` inyectable para tests."""
    if proveedor == "gemini":
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent"
        headers = {"Content-Type": "application/json", "x-goog-api-key": clave}
        payload = {"contents": [{"parts": [{"text": prompt}]}]}
    elif proveedor == "groq":
        url = "https://api.groq.com/openai/v1/chat/completions"
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {clave}"}
        payload = {"model": modelo, "messages": [{"role": "user", "content": prompt}]}
    else:  # openrouter, modelo :free ya validado
        url = "https://openrouter.ai/api/v1/chat/completions"
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {clave}"}
        payload = {"model": modelo, "messages": [{"role": "user", "content": prompt}]}

    if transport is not None:
        data = transport(url, headers, payload)
    else:
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - URLs fijas de proveedor
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # sin filtrar la clave en el error
            raise IAError(f"La IA gratuita ({proveedor}) no respondio: {type(exc).__name__}") from None

    try:
        if proveedor == "gemini":
            return data["candidates"][0]["content"]["parts"][0]["text"]
        return data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise IAError(f"Respuesta inesperada de la IA gratuita ({proveedor}); borrador no generado.") from None


class ServicioVendible:
    """Interesados, borradores, seguimiento y cuentas sobre SQLite."""

    def __init__(self, database: str | None = None, env: dict | None = None, ia_transport=None):
        self.env = os.environ if env is None else env
        self.ia_transport = ia_transport
        ruta = database or self.env.get("MULTITAREAS_DATABASE", "data/multitareas.db")
        if ruta != ":memory:":
            Path(ruta).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(ruta, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._crear_tablas()

    def _crear_tablas(self) -> None:
        with self._db:
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS servicio_interesados (
                    id TEXT PRIMARY KEY, nombre TEXT NOT NULL, contacto TEXT NOT NULL,
                    necesidad TEXT NOT NULL, plan_id TEXT, origen TEXT NOT NULL,
                    estado TEXT NOT NULL, creado_en TEXT NOT NULL, respondio_en TEXT);
                CREATE TABLE IF NOT EXISTS servicio_borradores (
                    id TEXT PRIMARY KEY, interesado_id TEXT NOT NULL, plan_id TEXT NOT NULL,
                    modo TEXT NOT NULL, texto TEXT NOT NULL, estado TEXT NOT NULL,
                    aprobado_por TEXT, creado_en TEXT NOT NULL, enviado_en TEXT,
                    enviado_por TEXT, canal TEXT);
                CREATE TABLE IF NOT EXISTS servicio_seguimientos (
                    id TEXT PRIMARY KEY, interesado_id TEXT NOT NULL, borrador_id TEXT NOT NULL,
                    dia INTEGER NOT NULL, vence_en TEXT NOT NULL, estado TEXT NOT NULL,
                    creado_en TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS servicio_ingresos (
                    id TEXT PRIMARY KEY, concepto TEXT NOT NULL, base_eur REAL NOT NULL,
                    iva_apartado_eur REAL NOT NULL, irpf_reservado_eur REAL NOT NULL,
                    neto_disponible_eur REAL NOT NULL, confirmado_banco INTEGER NOT NULL,
                    creado_en TEXT NOT NULL);
                """
            )

    # -- planes y estado -------------------------------------------------
    def planes(self) -> dict:
        return {"planes": list(PLANES.values()), "cobro": cobro_estado(self.env)}

    def estado(self) -> dict:
        def cuenta(tabla: str, donde: str = "") -> int:
            return self._db.execute(f"SELECT COUNT(*) FROM {tabla} {donde}").fetchone()[0]
        try:
            _ia_config(self.env)
            ia = True
        except IAError:
            ia = False
        return {
            "servicio": "Multitareas Autopilot",
            "interesados_reales": cuenta("servicio_interesados"),
            "borradores_pendientes_aprobacion": cuenta(
                "servicio_borradores", "WHERE estado='pendiente_aprobacion'"),
            "seguimientos_pendientes": cuenta(
                "servicio_seguimientos", "WHERE estado='pendiente'"),
            "ingresos_reales_confirmados": cuenta(
                "servicio_ingresos", "WHERE confirmado_banco=1"),
            "cobro": cobro_estado(self.env),
            "ia_gratuita_configurada": ia,
            "mensajes_automaticos": False,
            "nota": "Estado real de la base de datos. Sin registros no hay "
                    "clientes ni ventas que contar; nada se simula.",
        }

    def escala_3000(self) -> dict:
        """Clientes necesarios por plan para 3.000 €/mes. Estimacion, no promesa."""
        por_plan = {}
        for plan in PLANES.values():
            precio = plan["precio_mensual_eur"]
            clientes = math.ceil(OBJETIVO_MENSUAL_EUR / precio)
            por_plan[plan["id"]] = {
                "precio_mensual_eur": precio,
                "clientes_para_3000": clientes,
                "ingreso_mensual_eur": clientes * precio,
            }
        return {
            "objetivo_mensual_eur": OBJETIVO_MENSUAL_EUR,
            "por_plan": por_plan,
            "mezcla_ejemplo": {"premium": 4, "profesional": 2, "esencial": 3,
                               "ingreso_mensual_eur": 4 * 499 + 2 * 299 + 3 * 149},
            "nota": "Estimacion aritmetica, no promesa. Hoy: 0 clientes, 0 ventas, 0 € "
                    "hasta que haya registros reales confirmados.",
        }

    # -- interesados ------------------------------------------------------
    def registrar_interesado(self, nombre, contacto, necesidad,
                             plan_id=None, origen="manual", consentimiento=False) -> dict:
        if consentimiento is not True:
            raise ValueError("Se requiere consentimiento del interesado para registrarlo y contactarle.")
        for campo, valor in (("nombre", nombre), ("contacto", contacto), ("necesidad", necesidad)):
            if not isinstance(valor, str) or not valor.strip():
                raise ValueError(f"{campo} es obligatorio")
        if plan_id is not None and plan_id not in PLANES:
            raise ValueError(f"plan desconocido: {plan_id}")
        interesado_id = str(uuid.uuid4())
        with self._db:
            self._db.execute(
                "INSERT INTO servicio_interesados VALUES (?,?,?,?,?,?,?,?,NULL)",
                (interesado_id, nombre.strip()[:200], contacto.strip()[:200],
                 necesidad.strip()[:2000], plan_id, str(origen)[:100],
                 "nuevo", _iso(_ahora())))
        return self.obtener_interesado(interesado_id)

    def obtener_interesado(self, interesado_id: str) -> dict:
        fila = self._db.execute(
            "SELECT * FROM servicio_interesados WHERE id=?", (interesado_id,)).fetchone()
        if fila is None:
            raise LookupError("interesado no encontrado")
        return dict(fila)

    def registrar_respuesta(self, interesado_id: str) -> dict:
        """El interesado respondio: se para todo el seguimiento pendiente."""
        self.obtener_interesado(interesado_id)
        with self._db:
            self._db.execute(
                "UPDATE servicio_interesados SET estado='respondio', respondio_en=? WHERE id=?",
                (_iso(_ahora()), interesado_id))
            self._db.execute(
                "UPDATE servicio_seguimientos SET estado='cancelado_por_respuesta' "
                "WHERE interesado_id=? AND estado='pendiente'", (interesado_id,))
        return self.obtener_interesado(interesado_id)

    # -- borradores --------------------------------------------------------
    def _texto_plantilla(self, interesado: dict, plan: dict) -> str:
        incluye = "\n".join(f"- {linea}" for linea in plan["incluye"])
        return (
            f"Hola {interesado['nombre']}, soy Joan.\n\n"
            f"Gracias por tu interés. Sobre lo que me cuentas "
            f"(«{interesado['necesidad']}»), el plan que encaja es "
            f"{plan['nombre']}: {plan['precio_mensual_eur']} €/mes, IVA no incluido.\n\n"
            f"Incluye:\n{incluye}\n\n"
            "Sin permanencia. Ahora mismo el cobro está cerrado hasta completar "
            "el alta y el IAE, así que no te cobraría nada hasta que eso esté "
            "hecho y lo acordemos por escrito.\n\n"
            "Si te encaja, dime y lo vemos con calma.\nJoan"
        )

    def crear_borrador(self, interesado_id: str, plan_id: str, modo: str = "plantilla") -> dict:
        interesado = self.obtener_interesado(interesado_id)
        if plan_id not in PLANES:
            raise ValueError(f"plan desconocido: {plan_id}")
        plan = PLANES[plan_id]
        if modo == "plantilla":
            texto = self._texto_plantilla(interesado, plan)
        elif modo == "ia":
            proveedor, modelo, clave = _ia_config(self.env)  # sin clave: error honesto
            prompt = (
                "Redacta en espanol, tono estrictamente profesional, un borrador breve "
                "de respuesta/presupuesto firmado «Joan». Usa SOLO estos hechos, no "
                "inventes clientes, resultados, descuentos ni otros precios:\n"
                f"- Interesado: {interesado['nombre']}\n"
                f"- Necesidad declarada: {interesado['necesidad']}\n"
                f"- Plan: {plan['nombre']}, {plan['precio_mensual_eur']} €/mes, IVA no incluido\n"
                f"- Incluye: {'; '.join(plan['incluye'])}\n"
                "- El cobro esta cerrado hasta completar alta e IAE; no se cobra nada hasta entonces.\n"
                "Cita el precio exacto una vez."
            )
            texto = _llamar_ia(proveedor, modelo, clave, prompt, self.ia_transport)
        else:
            raise ValueError("modo debe ser 'plantilla' o 'ia'")
        problemas = validar_borrador(texto, plan_id)
        if problemas:
            raise ValueError("Borrador rechazado por la barrera anti-invencion: "
                             + "; ".join(problemas))
        borrador_id = str(uuid.uuid4())
        with self._db:
            self._db.execute(
                "INSERT INTO servicio_borradores VALUES (?,?,?,?,?,'pendiente_aprobacion',NULL,?,NULL,NULL,NULL)",
                (borrador_id, interesado_id, plan_id, modo, texto, _iso(_ahora())))
        return self.obtener_borrador(borrador_id)

    def obtener_borrador(self, borrador_id: str) -> dict:
        fila = self._db.execute(
            "SELECT * FROM servicio_borradores WHERE id=?", (borrador_id,)).fetchone()
        if fila is None:
            raise LookupError("borrador no encontrado")
        return dict(fila)

    def aprobar_borrador(self, borrador_id: str, aprobado_por: str) -> dict:
        if not isinstance(aprobado_por, str) or not aprobado_por.strip():
            raise ValueError("aprobado_por es obligatorio: aprueba una persona, no el sistema")
        borrador = self.obtener_borrador(borrador_id)
        if borrador["estado"] != "pendiente_aprobacion":
            raise ValueError(f"el borrador no esta pendiente de aprobacion (estado: {borrador['estado']})")
        with self._db:
            self._db.execute(
                "UPDATE servicio_borradores SET estado='aprobado', aprobado_por=? WHERE id=?",
                (aprobado_por.strip()[:100], borrador_id))
        return self.obtener_borrador(borrador_id)

    def marcar_enviado(self, borrador_id: str, enviado_por: str, canal: str,
                       enviado_en: datetime | None = None) -> dict:
        """Marca un envio hecho a mano por una persona. Nunca envia nada.

        Exige aprobacion humana previa y crea el seguimiento 2/5/10 dias.
        """
        borrador = self.obtener_borrador(borrador_id)
        if borrador["estado"] != "aprobado":
            raise PermissionError(
                "No se puede marcar enviado sin aprobacion humana previa "
                f"(estado actual: {borrador['estado']}).")
        if not isinstance(enviado_por, str) or not enviado_por.strip():
            raise ValueError("enviado_por es obligatorio")
        if not isinstance(canal, str) or not canal.strip():
            raise ValueError("canal es obligatorio")
        momento = enviado_en or _ahora()
        with self._db:
            self._db.execute(
                "UPDATE servicio_borradores SET estado='marcado_enviado_por_humano', "
                "enviado_en=?, enviado_por=?, canal=? WHERE id=?",
                (_iso(momento), enviado_por.strip()[:100], canal.strip()[:100], borrador_id))
            self._db.execute(
                "UPDATE servicio_interesados SET estado='contactado' WHERE id=? AND estado='nuevo'",
                (borrador["interesado_id"],))
            for dia in DIAS_SEGUIMIENTO:
                self._db.execute(
                    "INSERT INTO servicio_seguimientos VALUES (?,?,?,?,?,'pendiente',?)",
                    (str(uuid.uuid4()), borrador["interesado_id"], borrador_id, dia,
                     _iso(momento + timedelta(days=dia)), _iso(_ahora())))
        return self.obtener_borrador(borrador_id)

    def seguimientos_pendientes(self, ahora: datetime | None = None) -> list[dict]:
        """Seguimientos vencidos y aun pendientes. Si respondio, no salen."""
        momento = ahora or _ahora()
        filas = self._db.execute(
            "SELECT s.* FROM servicio_seguimientos s "
            "JOIN servicio_interesados i ON i.id = s.interesado_id "
            "WHERE s.estado='pendiente' AND i.estado != 'respondio' "
            "ORDER BY s.vence_en").fetchall()
        return [dict(f) for f in filas if _parse_iso(f["vence_en"]) <= momento]

    # -- cuentas: Hacienda primero, solo neto ------------------------------
    def registrar_ingreso_real(self, concepto: str, base_eur: float,
                               confirmado_banco: bool = False) -> dict:
        estado = cobro_estado(self.env)
        if not estado["cobro_abierto"]:
            raise PermissionError(estado["motivo"])
        if confirmado_banco is not True:
            raise ValueError("Solo se registra un ingreso real confirmado en el banco de Joan.")
        if not isinstance(concepto, str) or not concepto.strip():
            raise ValueError("concepto es obligatorio")
        if not isinstance(base_eur, (int, float)) or isinstance(base_eur, bool) or base_eur <= 0:
            raise ValueError("base_eur debe ser un importe positivo (sin IVA)")
        tipo_iva = float(self.env.get("R3DM_TIPO_IVA", "0.21"))
        reserva_irpf = float(self.env.get("R3DM_RESERVA_IRPF", "0.20"))
        iva = round(base_eur * tipo_iva, 2)
        irpf = round(base_eur * reserva_irpf, 2)
        neto = round(base_eur - irpf, 2)
        ingreso_id = str(uuid.uuid4())
        with self._db:
            self._db.execute(
                "INSERT INTO servicio_ingresos VALUES (?,?,?,?,?,?,1,?)",
                (ingreso_id, concepto.strip()[:200], round(float(base_eur), 2),
                 iva, irpf, neto, _iso(_ahora())))
        return {"id": ingreso_id, "concepto": concepto.strip(), "base_eur": round(float(base_eur), 2),
                "iva_apartado_eur": iva, "irpf_reservado_eur": irpf,
                "neto_disponible_eur": neto, "confirmado_banco": True,
                "nota": "IVA apartado e IRPF reservado no son ganancia; "
                        "la reserva de IRPF es orientativa hasta que la asesora la confirme."}

    def resumen_cuentas(self) -> dict:
        fila = self._db.execute(
            "SELECT COALESCE(SUM(base_eur),0), COALESCE(SUM(iva_apartado_eur),0), "
            "COALESCE(SUM(irpf_reservado_eur),0), COALESCE(SUM(neto_disponible_eur),0), "
            "COUNT(*) FROM servicio_ingresos WHERE confirmado_banco=1").fetchone()
        return {
            "ingresos_confirmados": fila[4],
            "base_facturada_eur": round(fila[0], 2),
            "hacienda_apartado": {
                "iva_apartado_eur": round(fila[1], 2),
                "irpf_reservado_eur": round(fila[2], 2),
            },
            "neto_disponible_eur": round(fila[3], 2),
            "cobro": cobro_estado(self.env),
            "nota": "Primero Hacienda apartado; solo el neto es disponible. "
                    "El bruto nunca se cuenta como ganancia.",
        }
