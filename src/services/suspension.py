#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
suspension.py — Suspensión de EMISIÓN por emisor (decisión comercial, reversible).

El interruptor vive en emisor.config_json (sin DDL; se prende y apaga con un UPDATE,
sin deploy ni reinicio, porque el emisor se lee de la BD en cada petición):

    "emision_suspendida": true
    "emision_suspendida_mensaje": "texto que ve el cliente"      (opcional)

Bloquea SOLO lo que envía algo NUEVO a SUNAT: emisión (factura, boleta, NC, ND, guía),
comunicación de baja, resumen diario y reenvíos. Queda abierto: login, consulta y
descarga de PDF/XML/CDR (dashboard y API v1).

NO toca comprobantes existentes (no cancela, no reenvía, no reclasifica), ni
xml_generator, ni el envío SOAP. El chequeo va en el punto de ENTRADA de cada vía.

Mensaje, en orden de prioridad:
  1. emisor.config_json["emision_suspendida_mensaje"]
  2. variable de entorno MSG_EMISION_SUSPENDIDA
  3. MENSAJE_POR_DEFECTO
"""
import json
import logging
import os

logger = logging.getLogger(__name__)

CODIGO_SUSPENSION = "EMISION_SUSPENDIDA"
HTTP_SUSPENSION = 403
MENSAJE_POR_DEFECTO = ("EMISIÓN SUSPENDIDA POR FALTA DE PAGO. "
                       "Comuníquese con Perú Sistemas Pro al 967 317 946.")

_VERDADEROS = {"true", "1", "si", "sí", "yes", "on"}


def _config(emisor) -> dict:
    """config_json del emisor como dict. Cualquier cosa rara → {} (= NO suspendido)."""
    cfg = getattr(emisor, "config_json", None)
    if isinstance(cfg, str):
        try:
            cfg = json.loads(cfg)
        except Exception:
            return {}
    return cfg if isinstance(cfg, dict) else {}


def emision_suspendida(emisor) -> bool:
    """True solo si el emisor tiene el interruptor explícitamente encendido.
    Sin emisor, sin config o con un valor no reconocido → False (nadie más se ve afectado)."""
    if emisor is None:
        return False
    valor = _config(emisor).get("emision_suspendida")
    if isinstance(valor, bool):
        return valor
    if isinstance(valor, (int, float)):
        return valor == 1
    if isinstance(valor, str):
        return valor.strip().lower() in _VERDADEROS
    return False


def mensaje_suspension(emisor) -> str:
    """Texto que ve el cliente. Se cambia sin deploy (config del emisor o variable de entorno)."""
    propio = _config(emisor).get("emision_suspendida_mensaje")
    if isinstance(propio, str) and propio.strip():
        return propio.strip()
    return os.environ.get("MSG_EMISION_SUSPENDIDA", "").strip() or MENSAJE_POR_DEFECTO


def _registrar(emisor, via: str):
    logger.warning("[suspension] BLOQUEADO ruc=%s via=%s", getattr(emisor, "ruc", "?"), via)
    print(f"🚫 [suspension] BLOQUEADO ruc={getattr(emisor, 'ruc', '?')} via={via}")


def exigir_emision_habilitada(emisor, via: str = "api_v1") -> None:
    """API v1: si el emisor está suspendido, corta con 403 en el MISMO formato de error de
    la API v1 → {"detail": {"exito": false, "error": "<mensaje>", "codigo": "EMISION_SUSPENDIDA"}}."""
    if not emision_suspendida(emisor):
        return
    from fastapi import HTTPException
    _registrar(emisor, via)
    raise HTTPException(status_code=HTTP_SUSPENSION, detail={
        "exito": False,
        "error": mensaje_suspension(emisor),
        "codigo": CODIGO_SUSPENSION,
    })


def respuesta_suspension(emisor, via: str = "dashboard"):
    """Dashboard: devuelve la respuesta 403 lista para retornar, o None si el emisor NO está
    suspendido. El mensaje va en todas las claves que leen las pantallas del dashboard
    (`detail` como texto, `mensaje`, `error`), para que se muestre limpio en cualquiera."""
    if not emision_suspendida(emisor):
        return None
    from fastapi.responses import JSONResponse
    _registrar(emisor, via)
    msg = mensaje_suspension(emisor)
    return JSONResponse(status_code=HTTP_SUSPENSION, content={
        "exito": False,
        "error": msg,
        "mensaje": msg,
        "detail": msg,
        "codigo": CODIGO_SUSPENSION,
    })
