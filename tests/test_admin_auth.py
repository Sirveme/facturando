"""
El router /admin exige la clave de administrador (cabecera X-Admin-Key, variable de
entorno ADMIN_API_KEY). Sin clave válida: 401, sin tocar la base de datos y sin revelar nada.

No usa la base de datos real: get_db se reemplaza por un doble que registra si lo llamaron.
"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.admin import router as admin_router
from src.api.dependencies import get_db

CLAVE = "clave-de-prueba-solo-para-tests-0123456789"
RUC = "20123456789"
RUTAS = [
    ("post", f"/admin/emisor/{RUC}/activar-api"),
    ("get", f"/admin/emisor/{RUC}/api-stats"),
]


class _DBFalsa:
    """Doble de la sesión: toda consulta devuelve 'no encontrado' y deja constancia del uso."""

    def __init__(self, registro):
        self._registro = registro

    def query(self, *a, **k):
        self._registro.append("query")
        return self

    def filter(self, *a, **k):
        return self

    def first(self):
        return None

    def commit(self):
        self._registro.append("commit")


@pytest.fixture
def cliente():
    usos_db = []
    app = FastAPI()
    app.include_router(admin_router)
    app.dependency_overrides[get_db] = lambda: _DBFalsa(usos_db)
    c = TestClient(app)
    c.usos_db = usos_db
    return c


def _pedir(cliente, metodo, ruta, **kw):
    return getattr(cliente, metodo)(ruta, **kw)


@pytest.mark.parametrize("metodo,ruta", RUTAS)
def test_sin_clave_responde_401(cliente, monkeypatch, metodo, ruta):
    monkeypatch.setenv("ADMIN_API_KEY", CLAVE)
    r = _pedir(cliente, metodo, ruta)
    assert r.status_code == 401
    assert r.json() == {"detail": "No autorizado"}
    assert cliente.usos_db == []          # no llegó a consultar la base de datos


@pytest.mark.parametrize("metodo,ruta", RUTAS)
def test_clave_incorrecta_responde_401(cliente, monkeypatch, metodo, ruta):
    monkeypatch.setenv("ADMIN_API_KEY", CLAVE)
    r = _pedir(cliente, metodo, ruta, headers={"X-Admin-Key": CLAVE + "x"})
    assert r.status_code == 401
    assert r.json() == {"detail": "No autorizado"}
    assert cliente.usos_db == []


@pytest.mark.parametrize("metodo,ruta", RUTAS)
def test_sin_variable_de_entorno_todo_queda_cerrado(cliente, monkeypatch, metodo, ruta):
    """Sin ADMIN_API_KEY no hay clave por defecto: ni una cabecera vacía ni cualquier valor entra."""
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    for cabeceras in ({}, {"X-Admin-Key": ""}, {"X-Admin-Key": "cualquiera"}):
        r = _pedir(cliente, metodo, ruta, headers=cabeceras)
        assert r.status_code == 401
    monkeypatch.setenv("ADMIN_API_KEY", "")
    assert _pedir(cliente, metodo, ruta, headers={"X-Admin-Key": ""}).status_code == 401
    assert cliente.usos_db == []


def test_el_401_no_revela_credenciales_ni_si_el_emisor_existe(cliente, monkeypatch):
    monkeypatch.setenv("ADMIN_API_KEY", CLAVE)
    r = cliente.post(f"/admin/emisor/{RUC}/activar-api")
    cuerpo = r.text.lower()
    for palabra in ("api_key", "api_secret", "credenciales", "emisor"):
        assert palabra not in cuerpo


def test_el_401_gana_a_la_validacion_de_parametros(cliente, monkeypatch):
    """Un parámetro inválido no debe dar 422 a quien no trae la clave."""
    monkeypatch.setenv("ADMIN_API_KEY", CLAVE)
    r = cliente.post(f"/admin/emisor/{RUC}/activar-api?docs_limite=no-es-numero")
    assert r.status_code == 401


@pytest.mark.parametrize("metodo,ruta", RUTAS)
def test_con_clave_valida_pasa_la_autenticacion(cliente, monkeypatch, metodo, ruta):
    """Con la clave correcta la petición llega al endpoint (404: el doble no tiene emisores)."""
    monkeypatch.setenv("ADMIN_API_KEY", CLAVE)
    r = _pedir(cliente, metodo, ruta, headers={"X-Admin-Key": CLAVE})
    assert r.status_code == 404
    assert "query" in cliente.usos_db
    assert "commit" not in cliente.usos_db
