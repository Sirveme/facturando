"""
Reintento de un cliente de la API con la MISMA referencia_externa.

GET /api/v1/comprobantes/buscar/referencia/{referencia_externa} debe devolver el comprobante
que ya existe (mismo id, mismo número, su total) y NO emitir otro. Antes fallaba con un 500
porque leía `comprobante.total`, un campo que no existe (el campo es `monto_total`).

No usa la base de datos real, ni Redis, ni SUNAT: todo son dobles en memoria. El comprobante
es una instancia REAL del modelo (sin guardar), para que leer un campo inexistente falle
igual que en producción.
"""
import re
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import inspect as sa_inspect

from src.api.dependencies import get_db
from src.api.v1 import comprobantes as v1
from src.api.v1.auth import verificar_api_key
from src.models.models import Comprobante

REF = "PAGOOK-PLAN-2026-000123"
RUTA = f"/api/v1/comprobantes/buscar/referencia/{REF}"


class _Consulta:
    def __init__(self, db, entidades):
        self._db, self._entidades = db, entidades

    def filter(self, *a, **k):
        return self

    filter_by = order_by = limit = filter

    def first(self):
        self._db.lecturas += 1
        for e in self._entidades:
            if e in self._db.objetos:
                return self._db.objetos[e]
        return None


class _DBFalsa:
    """Sesión en memoria: devuelve lo sembrado por modelo y registra toda ESCRITURA."""

    def __init__(self, objetos=None):
        self.objetos = objetos or {}
        self.escrituras = []
        self.lecturas = 0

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

    def close(self):
        pass


class _CeleryFalso:
    def __init__(self):
        self.enviadas = []

    def send_task(self, *a, **k):
        self.enviadas.append((a, k))


@pytest.fixture(autouse=True)
def celery(monkeypatch):
    """Ninguna prueba puede publicar en el broker real (el .env local puede apuntar a producción)."""
    import importlib
    modulo_celery = importlib.import_module("src.tasks.celery_app")  # el módulo, no la instancia
    doble = _CeleryFalso()
    monkeypatch.setattr(modulo_celery, "celery_app", doble)
    return doble


def _comprobante(**cambios):
    datos = dict(
        id="11111111-2222-3333-4444-555555555555", emisor_id="emisor-psp",
        tipo_documento="03", serie="B050", numero=11, estado="aceptado",
        monto_total=Decimal("35.00"), referencia_externa=REF,
    )
    datos.update(cambios)
    return Comprobante(**datos)


def _cliente(db):
    app = FastAPI()
    app.include_router(v1.router, prefix="/api/v1")
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[verificar_api_key] = lambda: SimpleNamespace(
        id="emisor-psp", ruc="20999999991", config_json={})
    return TestClient(app, raise_server_exceptions=False)


def test_reintento_con_la_misma_referencia_devuelve_el_comprobante_existente(celery):
    db = _DBFalsa({Comprobante: _comprobante()})
    r = _cliente(db).get(RUTA)
    assert r.status_code == 200, r.text
    assert r.json() == {
        "exito": True,
        "comprobante": {
            "id": "11111111-2222-3333-4444-555555555555",
            "numero_formato": "B050-00000011",
            "estado": "aceptado",
            "total": 35.0,
            "referencia_externa": REF,
        },
    }


def test_reintentar_varias_veces_devuelve_siempre_el_mismo_y_no_emite_otro(celery):
    db = _DBFalsa({Comprobante: _comprobante()})
    cliente = _cliente(db)
    respuestas = [cliente.get(RUTA) for _ in range(3)]
    assert [r.status_code for r in respuestas] == [200, 200, 200]
    assert len({r.json()["comprobante"]["id"] for r in respuestas}) == 1
    assert len({r.json()["comprobante"]["numero_formato"] for r in respuestas}) == 1
    # Solo lectura: no crea comprobantes, no guarda nada y no encola ningún envío a SUNAT.
    assert db.lecturas == 3
    assert db.escrituras == [] and celery.enviadas == []


def test_comprobante_sin_total_no_rompe_la_busqueda():
    r = _cliente(_DBFalsa({Comprobante: _comprobante(monto_total=None)})).get(RUTA)
    assert r.status_code == 200 and r.json()["comprobante"]["total"] == 0.0


def test_referencia_que_no_existe_responde_404_y_el_cliente_puede_emitir():
    db = _DBFalsa()
    r = _cliente(db).get(RUTA)
    assert r.status_code == 404
    assert r.json()["detail"]["codigo"] == "NOT_FOUND"
    assert db.escrituras == []


def test_la_api_v1_solo_lee_campos_que_existen_en_comprobante():
    """Red de seguridad contra el mismo error en otro lugar: todo `comprobante.<campo>` que se
    LEE en la API v1 debe existir en el modelo (así un nombre mal escrito falla aquí y no en
    producción con un 500)."""
    mapeo = sa_inspect(Comprobante)
    validos = set(mapeo.all_orm_descriptors.keys()) | set(mapeo.relationships.keys())
    validos |= {n for n in dir(Comprobante) if not n.startswith("_")}
    fuente = open(v1.__file__, encoding="utf-8").read()
    usados = set(re.findall(r"\bcomprobante\.([a-zA-Z_]\w*)\b(?!\s*\()", fuente))
    assert usados, "no se encontró ningún uso; revisar la expresión"
    assert usados - validos == set()
