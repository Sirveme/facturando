"""
API de Administración - facturalo.pro
"""
import hmac
import os
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy.orm import Session

from src.api.dependencies import get_db
from src.models.models import Emisor
from src.api.v1.auth import generar_api_credentials


def verificar_admin(x_admin_key: Optional[str] = Header(None, alias="X-Admin-Key")):
    """Exige la clave de administrador en la cabecera X-Admin-Key.

    La clave vive SOLO en la variable de entorno ADMIN_API_KEY (sin valor por defecto).
    Si la variable no está definida, el router queda cerrado: todo responde 401.
    La respuesta es la misma para clave ausente, incorrecta o no configurada.
    """
    esperada = os.environ.get("ADMIN_API_KEY", "")
    recibida = x_admin_key or ""
    # Comparar en bytes y en tiempo constante (compare_digest con str solo admite ASCII).
    ok = bool(esperada) and bool(recibida) and hmac.compare_digest(
        recibida.encode("utf-8"), esperada.encode("utf-8")
    )
    if not ok:
        raise HTTPException(status_code=401, detail="No autorizado")


# La dependencia va en el router: cubre todas las rutas /admin/*, actuales y futuras,
# y se evalúa antes de validar parámetros o consultar la base de datos.
router = APIRouter(
    prefix="/admin",
    tags=["Administración"],
    dependencies=[Depends(verificar_admin)],
)


@router.post("/emisor/{emisor_id}/activar-api")
async def activar_api_emisor(
    emisor_id: str,
    plan: str = "institucional",
    docs_limite: int = 500,
    db: Session = Depends(get_db)
):
    """Activa API para un emisor y genera credenciales. Acepta UUID o RUC."""
    # Buscar por UUID o por RUC
    if len(emisor_id) == 11 and emisor_id.isdigit():
        emisor = db.query(Emisor).filter(Emisor.ruc == emisor_id).first()
    else:
        emisor = db.query(Emisor).filter(Emisor.id == emisor_id).first()
    
    if not emisor:
        raise HTTPException(404, detail="Emisor no encontrado")
    
    # Generar credenciales
    api_key, api_secret, api_secret_hash = generar_api_credentials()
    
    # Guardar
    emisor.api_key = api_key
    emisor.api_secret = api_secret_hash
    emisor.api_activa = True
    emisor.plan = plan
    emisor.docs_mes_limite = docs_limite
    emisor.docs_mes_usados = 0
    
    db.commit()
    
    return {
        "exito": True,
        "mensaje": "API activada correctamente",
        "credenciales": {
            "api_key": api_key,
            "api_secret": api_secret,
            "plan": plan,
            "docs_mes_limite": docs_limite
        },
        "advertencia": "Guarde el api_secret, no se puede recuperar después"
    }


@router.get("/emisor/{emisor_id}/api-stats")
async def stats_api_emisor(
    emisor_id: str,
    db: Session = Depends(get_db)
):
    """Estadísticas de uso de API"""
    emisor = db.query(Emisor).filter(Emisor.id == emisor_id).first()
    if not emisor:
        raise HTTPException(404, detail="Emisor no encontrado")
    
    return {
        "emisor_id": emisor_id,
        "api_activa": emisor.api_activa,
        "plan": emisor.plan,
        "docs_mes_limite": emisor.docs_mes_limite,
        "docs_mes_usados": emisor.docs_mes_usados,
        "docs_disponibles": (emisor.docs_mes_limite or 0) - (emisor.docs_mes_usados or 0)
    }