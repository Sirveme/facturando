"""
Credenciales ADICIONALES de la API v1 (tabla emisor_api_credencial) y series nuevas.

Qué se garantiza aquí:
  1. La credencial principal del emisor (emisor.api_key / emisor.api_secret) sigue
     funcionando EXACTAMENTE igual: mismo resultado, mismos códigos de error.
  2. Una credencial adicional con etiqueta ("PagoOK") autentica al mismo emisor con SU
     propio secret; revocada o inactiva deja de servir; los secrets no se mezclan.
  3. Si la tabla nueva todavía no existe, una key desconocida recibe 401, nunca 500.
  4. Una serie nueva (FP50 / BP50) se acepta por API sin configurarla antes y su
     correlativo empieza en 1, sin mover el de las series que ya existen.

No usa la base de datos real, ni Redis, ni SUNAT: SQLite en memoria con los modelos reales
y un Celery falso. Las claves de este archivo son inventadas.
"""
import asyncio
import hashlib
import importlib
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.api.dependencies import get_db
from src.api.v1 import auth
from src.api.v1 import comprobantes as v1
from src.models.models import (
    ApiLog, Base, Cliente, Comprobante, Emisor, EmisorApiCredencial, LineaDetalle,
)

RUC_PSP = "20615446565"
KEY_PRINCIPAL, SECRET_PRINCIPAL = "fpl_principal_de_prueba", "secreto-principal-de-prueba"
KEY_PAGOOK, SECRET_PAGOOK = "fpl_pagook_de_prueba", "secreto-pagook-de-prueba"

TABLAS = [Emisor.__table__, EmisorApiCredencial.__table__, Cliente.__table__,
          Comprobante.__table__, LineaDetalle.__table__, ApiLog.__table__]


def _hash(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


def _motor(tablas):
    motor = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(motor, tables=tablas)
    return motor


def _sembrar(db, *, con_credencial=True, **campos_credencial):
    emisor = Emisor(
        id="emisor-psp", ruc=RUC_PSP, razon_social="PERU SISTEMAS PRO EIRL",
        api_key=KEY_PRINCIPAL, api_secret=_hash(SECRET_PRINCIPAL), api_activa=True, activo=True,
        docs_mes_usados=0, fecha_reset_contador=date.today(), config_json={"es_amazonia": True},
    )
    db.add(emisor)
    if con_credencial:
        datos = dict(id="cred-pagook", emisor_id="emisor-psp", etiqueta="PagoOK",
                     api_key=KEY_PAGOOK, api_secret_hash=_hash(SECRET_PAGOOK), activa=True)
        datos.update(campos_credencial)
        db.add(EmisorApiCredencial(**datos))
    db.commit()


@pytest.fixture
def db():
    motor = _motor(TABLAS)
    sesion = sessionmaker(bind=motor)()
    _sembrar(sesion)
    yield sesion
    sesion.close()


@pytest.fixture(autouse=True)
def celery(monkeypatch):
    """Ninguna prueba puede publicar en el broker real (el .env local puede apuntar a producción)."""
    modulo_celery = importlib.import_module("src.tasks.celery_app")  # el módulo, no la instancia
    doble = SimpleNamespace(enviadas=[])
    doble.send_task = lambda *a, **k: doble.enviadas.append((a, k))
    monkeypatch.setattr(modulo_celery, "celery_app", doble)
    return doble


def _autenticar(db, key, secret):
    request = SimpleNamespace(state=SimpleNamespace())
    emisor = asyncio.run(auth.verificar_api_key(request=request, x_api_key=key, x_api_secret=secret, db=db))
    return emisor, request


def _rechazo(db, key, secret):
    with pytest.raises(HTTPException) as error:
        _autenticar(db, key, secret)
    return error.value.status_code, error.value.detail["codigo"]


# ── 1) La credencial principal no cambia ─────────────────────────────────────

def test_la_credencial_principal_sigue_funcionando(db):
    emisor, request = _autenticar(db, KEY_PRINCIPAL, SECRET_PRINCIPAL)
    assert emisor.ruc == RUC_PSP
    assert request.state.emisor is emisor
    assert request.state.credencial_api is None


def test_la_credencial_principal_no_consulta_la_tabla_nueva(db, monkeypatch):
    def prohibido(*a, **k):
        raise AssertionError("la credencial principal no debe pasar por la tabla de credenciales")
    monkeypatch.setattr(auth, "_buscar_credencial_adicional", prohibido)
    assert _autenticar(db, KEY_PRINCIPAL, SECRET_PRINCIPAL)[0].ruc == RUC_PSP
    assert _rechazo(db, KEY_PRINCIPAL, "secreto-equivocado") == (401, "INVALID_API_SECRET")


def test_la_credencial_principal_funciona_aunque_la_tabla_nueva_no_exista():
    sesion = sessionmaker(bind=_motor([Emisor.__table__]))()
    _sembrar(sesion, con_credencial=False)
    assert _autenticar(sesion, KEY_PRINCIPAL, SECRET_PRINCIPAL)[0].ruc == RUC_PSP


def test_crear_la_credencial_adicional_no_toca_la_principal(db):
    _autenticar(db, KEY_PAGOOK, SECRET_PAGOOK)
    emisor = db.query(Emisor).filter(Emisor.ruc == RUC_PSP).one()
    assert (emisor.api_key, emisor.api_secret) == (KEY_PRINCIPAL, _hash(SECRET_PRINCIPAL))


# ── 2) La credencial adicional ───────────────────────────────────────────────

def test_la_credencial_pagook_autentica_al_mismo_emisor(db):
    emisor, request = _autenticar(db, KEY_PAGOOK, SECRET_PAGOOK)
    assert emisor.ruc == RUC_PSP
    assert request.state.credencial_api == "PagoOK"


def test_secret_equivocado_en_la_credencial_pagook(db):
    assert _rechazo(db, KEY_PAGOOK, "secreto-equivocado") == (401, "INVALID_API_SECRET")


def test_los_secrets_no_se_mezclan_entre_credenciales(db):
    assert _rechazo(db, KEY_PAGOOK, SECRET_PRINCIPAL) == (401, "INVALID_API_SECRET")
    assert _rechazo(db, KEY_PRINCIPAL, SECRET_PAGOOK) == (401, "INVALID_API_SECRET")


def test_key_desconocida(db):
    assert _rechazo(db, "fpl_no_existe", SECRET_PAGOOK) == (401, "INVALID_API_KEY")


@pytest.mark.parametrize("cambio", [
    {"activa": False},
    {"revocada_en": datetime(2026, 12, 1, tzinfo=timezone.utc)},
    {"activa": False, "revocada_en": datetime(2026, 12, 1, tzinfo=timezone.utc)},
])
def test_credencial_revocada_o_inactiva_deja_de_servir_y_la_principal_sigue(db, cambio):
    db.query(EmisorApiCredencial).update(cambio)
    db.commit()
    assert _rechazo(db, KEY_PAGOOK, SECRET_PAGOOK) == (401, "INVALID_API_KEY")
    assert _autenticar(db, KEY_PRINCIPAL, SECRET_PRINCIPAL)[0].ruc == RUC_PSP


@pytest.mark.parametrize("campo, codigo", [("api_activa", "API_DISABLED"), ("activo", "ACCOUNT_SUSPENDED")])
def test_la_credencial_adicional_respeta_los_bloqueos_del_emisor(db, campo, codigo):
    db.query(Emisor).update({campo: False})
    db.commit()
    assert _rechazo(db, KEY_PAGOOK, SECRET_PAGOOK) == (403, codigo)


def test_sin_la_tabla_nueva_una_key_desconocida_recibe_401_y_no_500():
    """Si el código llegara a producción antes que el DDL, nada se rompe."""
    sesion = sessionmaker(bind=_motor([Emisor.__table__]))()
    _sembrar(sesion, con_credencial=False)
    assert _rechazo(sesion, KEY_PAGOOK, SECRET_PAGOOK) == (401, "INVALID_API_KEY")
    # y la sesión queda utilizable
    assert _autenticar(sesion, KEY_PRINCIPAL, SECRET_PRINCIPAL)[0].ruc == RUC_PSP


# ── 3) Fecha de último uso ───────────────────────────────────────────────────

def _ultimo_uso(db):
    db.expire_all()
    return db.query(EmisorApiCredencial).one().ultimo_uso_en


def test_se_anota_el_ultimo_uso(db):
    assert _ultimo_uso(db) is None
    _autenticar(db, KEY_PAGOOK, SECRET_PAGOOK)
    assert _ultimo_uso(db) is not None


def test_el_ultimo_uso_no_se_reescribe_en_cada_llamada(db):
    _autenticar(db, KEY_PAGOOK, SECRET_PAGOOK)
    primero = _ultimo_uso(db)
    _autenticar(db, KEY_PAGOOK, SECRET_PAGOOK)
    assert _ultimo_uso(db) == primero


def test_el_ultimo_uso_se_refresca_pasado_el_intervalo(db):
    viejo = datetime.now(timezone.utc) - auth.REFRESCO_ULTIMO_USO - timedelta(minutes=1)
    db.query(EmisorApiCredencial).update({"ultimo_uso_en": viejo})
    db.commit()
    _autenticar(db, KEY_PAGOOK, SECRET_PAGOOK)
    nuevo = _ultimo_uso(db)
    assert nuevo.replace(tzinfo=None) > viejo.replace(tzinfo=None)


def test_un_secret_equivocado_no_cuenta_como_uso(db):
    _rechazo(db, KEY_PAGOOK, "secreto-equivocado")
    assert _ultimo_uso(db) is None


def test_si_no_se_puede_anotar_el_uso_igual_autentica(db, monkeypatch):
    real = db.commit

    def commit_que_falla():
        raise RuntimeError("sin conexión")
    monkeypatch.setattr(db, "commit", commit_que_falla)
    emisor, _ = _autenticar(db, KEY_PAGOOK, SECRET_PAGOOK)
    monkeypatch.setattr(db, "commit", real)
    assert emisor.ruc == RUC_PSP


# ── 4) De punta a punta por HTTP: series nuevas FP50 / BP50 ──────────────────

@pytest.fixture
def cliente(db, monkeypatch):
    validador = importlib.import_module("src.services.receptor_validator")
    monkeypatch.setattr(validador, "validar_receptor", lambda *a, **k: {"accion": "pasa"})
    app = FastAPI()
    app.include_router(v1.router, prefix="/api/v1")
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


PAGOOK = {"X-API-Key": KEY_PAGOOK, "X-API-Secret": SECRET_PAGOOK}
PRINCIPAL = {"X-API-Key": KEY_PRINCIPAL, "X-API-Secret": SECRET_PRINCIPAL}


def _boleta(serie=None, referencia=None):
    cuerpo = {
        "tipo_comprobante": "03",
        "cliente": {"tipo_documento": "1", "numero_documento": "12345678", "razon_social": "CLIENTE DE PRUEBA"},
        "items": [{"descripcion": "Plan PagoOK mensual", "cantidad": 1, "precio_unitario": 35.0,
                   "tipo_afectacion_igv": "20"}],
    }
    if serie:
        cuerpo["serie"] = serie
    if referencia:
        cuerpo["referencia_externa"] = referencia
    return cuerpo


def _factura(serie):
    cuerpo = _boleta(serie)
    cuerpo["tipo_comprobante"] = "01"
    cuerpo["cliente"] = {"tipo_documento": "6", "numero_documento": "20131312955", "razon_social": "EMPRESA DE PRUEBA SAC"}
    return cuerpo


def _emitir(cliente, cuerpo, cabeceras=PAGOOK):
    r = cliente.post("/api/v1/comprobantes", json=cuerpo, headers=cabeceras)
    assert r.status_code == 200, r.text
    return r.json()["comprobante"]


def test_una_serie_nueva_se_acepta_sin_configurarla_y_empieza_en_1(cliente, db, celery):
    assert db.query(Comprobante).count() == 0
    primera = _emitir(cliente, _boleta("BP50"))
    assert (primera["serie"], primera["numero"], primera["numero_formato"]) == ("BP50", 1, "BP50-00000001")
    segunda = _emitir(cliente, _boleta("BP50"))
    assert (segunda["numero"], segunda["numero_formato"]) == (2, "BP50-00000002")
    factura = _emitir(cliente, _factura("FP50"))
    assert (factura["serie"], factura["numero"], factura["numero_formato"]) == ("FP50", 1, "FP50-00000001")
    assert len(celery.enviadas) == 3


def test_la_serie_nueva_no_mueve_el_correlativo_de_las_que_ya_existen(cliente, db):
    db.add(Comprobante(id="b050-10", emisor_id="emisor-psp", tipo_documento="03", serie="B050", numero=10,
                       numero_formato="B050-00000010", fecha_emision=date(2026, 11, 13)))
    db.commit()
    assert _emitir(cliente, _boleta("BP50"))["numero"] == 1
    assert _emitir(cliente, _boleta("B050"), PRINCIPAL)["numero"] == 11
    assert _emitir(cliente, _boleta("BP50"))["numero"] == 2


def test_con_afectacion_20_el_comprobante_sale_sin_igv(cliente):
    comprobante = _emitir(cliente, _boleta("BP50"))
    assert (comprobante["igv"], comprobante["total"]) == (0, 35.0)


def test_sin_serie_ni_afectacion_la_api_usa_b001_y_gravado(cliente):
    """Por eso PagoOK debe enviar SIEMPRE `serie` y `tipo_afectacion_igv: "20"`."""
    cuerpo = _boleta()
    del cuerpo["items"][0]["tipo_afectacion_igv"]
    comprobante = _emitir(cliente, cuerpo)
    assert comprobante["serie"] == "B001"
    assert comprobante["igv"] == 6.3


def test_flujo_de_pagook_consultar_antes_de_emitir(cliente, db):
    """GET por referencia → 404 → emite → GET devuelve ese mismo comprobante (no se reemite)."""
    ref = "PAGOOK-PLAN-2026-000123"
    ruta = f"/api/v1/comprobantes/buscar/referencia/{ref}"
    assert cliente.get(ruta, headers=PAGOOK).status_code == 404
    emitido = _emitir(cliente, _boleta("BP50", ref))
    for _ in range(2):
        r = cliente.get(ruta, headers=PAGOOK)
        assert r.status_code == 200, r.text
        assert r.json()["comprobante"]["id"] == emitido["id"]
        assert r.json()["comprobante"]["numero_formato"] == "BP50-00000001"
    assert db.query(Comprobante).count() == 1


def test_por_http_una_credencial_revocada_recibe_401(cliente, db):
    db.query(EmisorApiCredencial).update({"activa": False, "revocada_en": datetime.now(timezone.utc)})
    db.commit()
    r = cliente.post("/api/v1/comprobantes", json=_boleta("BP50"), headers=PAGOOK)
    assert r.status_code == 401
    assert r.json()["detail"]["codigo"] == "INVALID_API_KEY"
    assert db.query(Comprobante).count() == 0


def test_la_suspension_de_emision_tambien_vale_para_la_credencial_adicional(cliente, db):
    db.query(Emisor).update({"config_json": {"emision_suspendida": True}})
    db.commit()
    r = cliente.post("/api/v1/comprobantes", json=_boleta("BP50"), headers=PAGOOK)
    assert r.status_code == 403
    assert r.json()["detail"]["codigo"] == "EMISION_SUSPENDIDA"
    assert db.query(Comprobante).count() == 0


# ── 5) El modelo coincide con el DDL que se ejecuta en producción ────────────

def test_el_modelo_tiene_las_mismas_columnas_que_el_ddl():
    import re
    from pathlib import Path
    ddl = (Path(__file__).resolve().parents[1] / "sql" / "zClaude-credenciales-api.sql").read_text(encoding="utf-8")
    cuerpo = ddl.split("CREATE TABLE IF NOT EXISTS emisor_api_credencial (", 1)[1].split("\n);", 1)[0]
    columnas_ddl = re.findall(r"^\s{2}(\w+)\s", cuerpo, flags=re.M)
    assert columnas_ddl == [c.name for c in EmisorApiCredencial.__table__.columns]
