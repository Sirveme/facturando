"""
Suspensión de EMISIÓN por emisor (config_json.emision_suspendida).

Qué se prueba:
  - El interruptor: solo un valor explícitamente verdadero suspende; todo lo demás NO.
  - API v1: emitir / anular / resumen diario → 403 con el mensaje, en el formato de error
    de la API v1, sin tocar la base de datos. Consultas y descargas siguen abiertas.
  - Dashboard: emitir, nota de crédito, reenvíos (individual y masivo) y guías → 403 con
    el mensaje, sin modificar ni encolar ningún comprobante.
  - Otro emisor (no suspendido) NO se ve afectado.
  - Vigilante: el emisor suspendido sale de "no emitió hoy" y del tablero /revisar.

No usa la base de datos real ni Redis ni SUNAT: todo son dobles en memoria.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import guias_ui, routes
from src.api.dependencies import get_db
from src.api.v1 import comprobantes as v1
from src.api.v1.auth import verificar_api_key
from src.models.models import Comprobante, Emisor
from src.services import suspension, watchdog
from src.services.suspension import (
    CODIGO_SUSPENSION, MENSAJE_POR_DEFECTO, emision_suspendida, mensaje_suspension,
)

MENSAJE_PEDIDO = ("EMISIÓN SUSPENDIDA POR FALTA DE PAGO. "
                  "Comuníquese con Perú Sistemas Pro al 967 317 946.")
RUC_SUSPENDIDO = "20999999991"
RUC_NORMAL = "20999999992"


def _emisor(suspendido, ruc=None, **extra):
    cfg = {"es_amazonia": True}
    if suspendido is not None:
        cfg["emision_suspendida"] = suspendido
    cfg.update(extra)
    return SimpleNamespace(id="emisor-1", ruc=ruc or RUC_SUSPENDIDO, razon_social="EMISOR DE PRUEBA",
                           config_json=cfg)


# ───────────────────────────── el interruptor ─────────────────────────────
@pytest.mark.parametrize("valor", [True, "true", "TRUE", " Si ", "sí", 1, "1"])
def test_valores_que_suspenden(valor):
    assert emision_suspendida(_emisor(valor)) is True


@pytest.mark.parametrize("valor", [None, False, "false", "", "no", 0, 2, [], {}, "pendiente"])
def test_valores_que_no_suspenden(valor):
    assert emision_suspendida(_emisor(valor)) is False


@pytest.mark.parametrize("config", [None, {}, [], "", "no-es-json", 7])
def test_config_ausente_o_rara_no_suspende(config):
    assert emision_suspendida(SimpleNamespace(ruc=RUC_NORMAL, config_json=config)) is False
    assert emision_suspendida(None) is False


def test_config_como_texto_json_tambien_se_entiende():
    assert emision_suspendida(SimpleNamespace(config_json='{"emision_suspendida": true}')) is True


def test_mensaje_por_defecto_es_el_pedido(monkeypatch):
    monkeypatch.delenv("MSG_EMISION_SUSPENDIDA", raising=False)
    assert MENSAJE_POR_DEFECTO == MENSAJE_PEDIDO
    assert mensaje_suspension(_emisor(True)) == MENSAJE_PEDIDO


def test_mensaje_se_cambia_sin_deploy(monkeypatch):
    monkeypatch.setenv("MSG_EMISION_SUSPENDIDA", "Texto por variable")
    assert mensaje_suspension(_emisor(True)) == "Texto por variable"
    # El del emisor manda sobre la variable.
    propio = _emisor(True, emision_suspendida_mensaje="Texto del emisor")
    assert mensaje_suspension(propio) == "Texto del emisor"
    # Vacío en el emisor → cae a la variable.
    assert mensaje_suspension(_emisor(True, emision_suspendida_mensaje="  ")) == "Texto por variable"


# ───────────────────────────── dobles ─────────────────────────────
class _Consulta:
    def __init__(self, db, entidades):
        self._db, self._entidades = db, entidades

    def filter(self, *a, **k):
        return self

    filter_by = order_by = limit = join = options = filter

    def first(self):
        for e in self._entidades:
            if e in self._db.objetos:
                return self._db.objetos[e]
        return None

    def all(self):
        return []

    def count(self):
        return 0

    def scalar(self):
        return 0


class _DBFalsa:
    """Sesión en memoria: devuelve los objetos sembrados por modelo y registra toda ESCRITURA."""

    def __init__(self, objetos=None):
        self.objetos = objetos or {}
        self.escrituras = []

    def query(self, *entidades):
        return _Consulta(self, entidades)

    def add(self, *a, **k):
        self.escrituras.append("add")

    def commit(self):
        self.escrituras.append("commit")

    def flush(self):
        self.escrituras.append("flush")

    def rollback(self):
        pass

    def refresh(self, *a, **k):
        pass

    def close(self):
        pass


class _CeleryProhibido:
    def __init__(self):
        self.enviadas = []

    def send_task(self, *a, **k):
        self.enviadas.append((a, k))


def _app(db, emisor_api=None):
    app = FastAPI()
    app.include_router(v1.router, prefix="/api/v1")
    app.include_router(routes.router, prefix="/api")
    app.include_router(guias_ui.router)
    app.dependency_overrides[get_db] = lambda: db
    if emisor_api is not None:
        app.dependency_overrides[verificar_api_key] = lambda: emisor_api
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def celery(monkeypatch):
    """Doble de Celery para TODAS las pruebas: ninguna puede publicar en el broker real
    (el .env local puede apuntar al Redis de producción). Los endpoints de reenvío importan
    celery_app dentro de la función, así que se reemplaza también en su módulo de origen."""
    import importlib
    modulo_celery = importlib.import_module("src.tasks.celery_app")  # el módulo, no la instancia
    doble = _CeleryProhibido()
    monkeypatch.setattr(modulo_celery, "celery_app", doble)
    monkeypatch.setattr(routes, "celery_app", doble)
    monkeypatch.setattr(routes, "CELERY_DISPONIBLE", True)
    return doble


@pytest.fixture(autouse=True)
def _sin_variable(monkeypatch):
    monkeypatch.delenv("MSG_EMISION_SUSPENDIDA", raising=False)


def _sesion_dashboard(monkeypatch, emisor):
    async def _actual(request, db):
        return emisor
    monkeypatch.setattr(routes, "obtener_emisor_actual", _actual)
    monkeypatch.setattr(guias_ui, "obtener_emisor_actual", _actual)


# ───────────────────────────── API v1 ─────────────────────────────
ENVIOS_V1 = ["/api/v1/comprobantes", "/api/v1/comprobantes/anular", "/api/v1/comprobantes/resumen-diario"]


@pytest.mark.parametrize("ruta", ENVIOS_V1)
def test_api_v1_bloquea_todo_envio_nuevo(ruta):
    db = _DBFalsa()
    r = _app(db, _emisor(True)).post(ruta, json={})
    assert r.status_code == 403
    assert r.json() == {"detail": {"exito": False, "error": MENSAJE_PEDIDO, "codigo": CODIGO_SUSPENSION}}
    assert db.escrituras == []


@pytest.mark.parametrize("ruta", ENVIOS_V1)
def test_api_v1_otro_emisor_no_se_ve_afectado(ruta):
    """Emisor NO suspendido: pasa el control y llega a la validación del cuerpo (422), no al 403."""
    r = _app(_DBFalsa(), _emisor(False, ruc=RUC_NORMAL)).post(ruta, json={})
    assert r.status_code == 422


@pytest.mark.parametrize("ruta", [
    "/api/v1/comprobantes/abc",
    "/api/v1/comprobantes/abc/pdf",
    "/api/v1/comprobantes/abc/xml",
    "/api/v1/comprobantes/abc/cdr",
])
def test_api_v1_consulta_y_descarga_siguen_abiertas(ruta):
    """Suspendido: consultar y descargar NO se bloquea (aquí 404 porque el doble no tiene datos)."""
    r = _app(_DBFalsa(), _emisor(True)).get(ruta)
    assert r.status_code == 404
    assert CODIGO_SUSPENSION not in r.text


def test_api_v1_todo_post_exige_emision_habilitada_y_ningun_get():
    """Red de seguridad: si mañana se agrega otro POST a la API v1 sin el control, esto falla."""
    def _usa_control(ruta):
        return any(d.call is v1.verificar_api_key_emision for d in ruta.dependant.dependencies)

    rutas = [r for r in v1.router.routes if hasattr(r, "dependant")]
    posts = [r for r in rutas if "POST" in r.methods]
    gets = [r for r in rutas if "GET" in r.methods]
    assert len(posts) == 3 and all(_usa_control(r) for r in posts)
    assert gets and not any(_usa_control(r) for r in gets)


# ───────────────────────────── dashboard ─────────────────────────────
FACTURA = {
    "tipo_documento": "01", "serie": "F001", "cliente_tipo_doc": "6",
    "cliente_numero_doc": "20100000001", "cliente_razon_social": "CLIENTE SAC",
    "items": [{"descripcion": "Servicio", "cantidad": 1, "precio_unitario": 1}],
}


def _es_bloqueo_dashboard(r):
    cuerpo = r.json()
    return (r.status_code == 403 and cuerpo["codigo"] == CODIGO_SUSPENSION
            and cuerpo["exito"] is False
            and cuerpo["detail"] == cuerpo["mensaje"] == cuerpo["error"] == MENSAJE_PEDIDO)


@pytest.mark.parametrize("ruta,cuerpo", [
    ("/api/comprobantes/emitir", FACTURA),
    ("/api/comprobantes/nota-credito", {"comprobante_ref_id": "comp-1", "motivo": "01"}),
    ("/guias/emitir", {}),
    ("/guias/guia-1/reintentar", {}),
])
def test_dashboard_bloquea_emision_nc_y_guias(monkeypatch, celery, ruta, cuerpo):
    _sesion_dashboard(monkeypatch, _emisor(True))
    db = _DBFalsa()
    r = _app(db).post(ruta, json=cuerpo)
    assert _es_bloqueo_dashboard(r), r.text
    assert db.escrituras == [] and celery.enviadas == []


def test_reenvio_individual_bloqueado_y_el_comprobante_queda_intacto(celery):
    comp = SimpleNamespace(id="comp-1", emisor_id="emisor-1", estado="rechazado")
    db = _DBFalsa({Comprobante: comp, Emisor: _emisor(True)})
    r = _app(db).post("/api/comprobantes/comp-1/reenviar")
    assert _es_bloqueo_dashboard(r), r.text
    assert comp.estado == "rechazado"
    assert db.escrituras == [] and celery.enviadas == []


def test_reenvio_masivo_bloqueado(celery):
    db = _DBFalsa({Emisor: _emisor(True)})
    r = _app(db).post("/api/comprobantes/reenviar-rechazados", json={"emisor_ruc": RUC_SUSPENDIDO})
    assert _es_bloqueo_dashboard(r), r.text
    assert db.escrituras == [] and celery.enviadas == []


def test_reenvio_de_otro_emisor_sigue_funcionando(celery):
    comp = SimpleNamespace(id="comp-2", emisor_id="emisor-1", estado="rechazado")
    db = _DBFalsa({Comprobante: comp, Emisor: _emisor(False, ruc=RUC_NORMAL)})
    cliente = _app(db)

    r = cliente.post("/api/comprobantes/comp-2/reenviar")
    assert r.status_code == 200 and r.json()["exito"] is True
    assert comp.estado == "enviando" and len(celery.enviadas) == 1

    r = cliente.post("/api/comprobantes/reenviar-rechazados", json={"emisor_ruc": RUC_NORMAL})
    assert r.status_code == 200 and r.json()["exito"] is True


def test_dashboard_otro_emisor_pasa_el_control(monkeypatch, celery):
    """Emisor NO suspendido: la nota de crédito sigue su curso normal (aquí 404 porque el
    doble no tiene el comprobante de referencia), nunca el 403 de suspensión."""
    _sesion_dashboard(monkeypatch, _emisor(False, ruc=RUC_NORMAL))
    r = _app(_DBFalsa()).post("/api/comprobantes/nota-credito", json={"comprobante_ref_id": "x"})
    assert r.status_code == 404
    assert CODIGO_SUSPENSION not in r.text


# ───────────────────────────── vigilante ─────────────────────────────
class _RedisFalso:
    def __init__(self):
        self.datos = {}

    def get(self, k):
        return self.datos.get(k)

    def set(self, k, v):
        self.datos[k] = v

    def delete(self, k):
        self.datos.pop(k, None)


@pytest.fixture
def de_noche(monkeypatch):
    """Después de la hora de control de 'no emitió hoy' (20:00 Lima) y sin Telegram real."""
    lima = timezone(timedelta(hours=-5))
    monkeypatch.setattr(watchdog, "_ahora_lima", lambda: datetime(2026, 12, 18, 21, 0, tzinfo=lima))
    enviados = []
    monkeypatch.setattr(watchdog, "enviar_telegram", lambda msg: enviados.append(msg) or True)
    return enviados


def test_vigilante_no_avisa_no_emitio_si_esta_suspendido(de_noche):
    r, report = _RedisFalso(), {}
    r.set(f"watchdog:alerted:noemision:{next(iter(watchdog.RUCS_VIGILADOS))}", "1")
    watchdog.check_no_emitio(_DBFalsa({Emisor: _emisor(True)}), r, True, report)
    assert de_noche == []
    assert report and all(v == {"alerta": False, "suspendido": True} for v in report.values())
    assert r.datos == {}  # también limpia la bandera anti-spam del aviso anterior


def test_vigilante_sigue_avisando_de_los_demas(de_noche):
    report = {}
    watchdog.check_no_emitio(_DBFalsa({Emisor: _emisor(False)}), _RedisFalso(), True, report)
    assert len(de_noche) == len(watchdog.RUCS_VIGILADOS)
    assert all(v["alerta"] is True for v in report.values())


def test_tablero_revisar_omite_suspendidos(de_noche):
    assert watchdog.construir_snapshot(_DBFalsa({Emisor: _emisor(True)}))["clientes"] == []
    normales = watchdog.construir_snapshot(_DBFalsa({Emisor: _emisor(False)}))["clientes"]
    assert len(normales) == len(watchdog.RUCS_VIGILADOS)


def test_modulo_no_depende_de_la_emision():
    """El control vive en la entrada de cada vía: no importa xml_generator ni el envío SOAP."""
    fuente = open(suspension.__file__, encoding="utf-8").read()
    for prohibido in ("xml_generator", "envio_sunat", "sunat_client"):
        assert f"import {prohibido}" not in fuente and f"from src.services.{prohibido}" not in fuente
