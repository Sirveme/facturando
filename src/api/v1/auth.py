"""
Autenticación API v1
"""
from fastapi import Header, HTTPException, Depends, Request
from sqlalchemy.orm import Session
import hashlib
import logging
from datetime import date, datetime, timedelta, timezone

from src.api.dependencies import get_db
from src.models.models import Emisor, EmisorApiCredencial

logger = logging.getLogger(__name__)

# Cada cuánto se refresca emisor_api_credencial.ultimo_uso_en (evita un UPDATE por llamada).
REFRESCO_ULTIMO_USO = timedelta(minutes=10)


class APIAuthError(HTTPException):
    """Error de autenticación API"""
    def __init__(self, codigo: str, mensaje: str, status_code: int = 401):
        super().__init__(
            status_code=status_code,
            detail={
                "exito": False,
                "error": mensaje,
                "codigo": codigo
            }
        )


def _buscar_credencial_adicional(db: Session, api_key: str):
    """Credencial ADICIONAL vigente (tabla emisor_api_credencial) para esa API Key, o None.

    Solo se consulta cuando la key NO es la principal de ningún emisor, así que el camino
    de las credenciales de siempre no cambia. Tolerante a fallos: si la tabla todavía no
    existe o la consulta falla, se responde 'key inválida' (401), nunca un 500.
    """
    try:
        return db.query(EmisorApiCredencial).filter(
            EmisorApiCredencial.api_key == api_key,
            EmisorApiCredencial.activa.is_(True),
            EmisorApiCredencial.revocada_en.is_(None),
        ).first()
    except Exception as e:
        db.rollback()
        logger.warning("[API_AUTH] no se pudo consultar emisor_api_credencial: %s", type(e).__name__)
        return None


def _registrar_uso(db: Session, credencial_id: str, ultimo_uso) -> None:
    """Anota ultimo_uso_en de la credencial adicional. No-fatal y espaciado en el tiempo."""
    try:
        ahora = datetime.now(timezone.utc)
        if ultimo_uso is not None:
            if ultimo_uso.tzinfo is None:
                ultimo_uso = ultimo_uso.replace(tzinfo=timezone.utc)
            if ahora - ultimo_uso < REFRESCO_ULTIMO_USO:
                return
        db.query(EmisorApiCredencial).filter(EmisorApiCredencial.id == credencial_id).update(
            {"ultimo_uso_en": ahora}, synchronize_session=False)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.warning("[API_AUTH] no se pudo anotar el uso de la credencial: %s", type(e).__name__)


async def verificar_api_key(
    request: Request,
    x_api_key: str = Header(..., description="API Key del cliente"),
    x_api_secret: str = Header(..., description="API Secret del cliente"),
    db: Session = Depends(get_db)
) -> Emisor:
    """
    Verifica las credenciales de API y retorna el emisor.
    """
    if not x_api_key or not x_api_secret:
        raise APIAuthError("AUTH_REQUIRED", "Credenciales API requeridas")
    
    # Buscar emisor por API Key
    emisor = db.query(Emisor).filter(Emisor.api_key == x_api_key).first()
    
    # Credencial adicional del emisor (ej. "PagoOK"): solo si la key no es la principal
    # de ningún emisor. Cada credencial valida contra SU propio secret.
    credencial = None
    if not emisor:
        credencial = _buscar_credencial_adicional(db, x_api_key)
        if credencial:
            emisor = db.query(Emisor).filter(Emisor.id == credencial.emisor_id).first()
    
    if not emisor:
        raise APIAuthError("INVALID_API_KEY", "API Key inválida")
    
    # Verificar API Secret (comparar hash)
    secret_hash = hashlib.sha256(x_api_secret.encode()).hexdigest()
    secret_esperado = credencial.api_secret_hash if credencial else emisor.api_secret
    if secret_esperado != secret_hash:
        raise APIAuthError("INVALID_API_SECRET", "API Secret inválido")
    
    # Datos de la credencial adicional, leídos antes de cualquier commit
    credencial_id = credencial.id if credencial else None
    credencial_etiqueta = credencial.etiqueta if credencial else None
    credencial_ultimo_uso = credencial.ultimo_uso_en if credencial else None
    
    # Verificar que API esté activa
    if not emisor.api_activa:
        raise APIAuthError("API_DISABLED", "API no activada para esta cuenta", 403)
    
    # Verificar que el emisor esté activo
    if not emisor.activo:
        raise APIAuthError("ACCOUNT_SUSPENDED", "Cuenta suspendida", 403)
    
    # Reset contador mensual si es nuevo mes
    hoy = date.today()
    if emisor.fecha_reset_contador and emisor.fecha_reset_contador.month != hoy.month:
        emisor.docs_mes_usados = 0
        emisor.fecha_reset_contador = hoy
        db.commit()
    
    # Verificar límite de documentos
    #if emisor.docs_mes_usados >= emisor.docs_mes_limite:
    #    raise APIAuthError(
    #        "LIMIT_EXCEEDED",
    #        f"Límite mensual alcanzado ({emisor.docs_mes_limite} docs). Contacte soporte.",
    #        429
    #    )
    
    # Guardar emisor en request para logging
    request.state.emisor = emisor
    # Etiqueta de la credencial usada (None = la principal del emisor)
    request.state.credencial_api = credencial_etiqueta
    if credencial_id:
        _registrar_uso(db, credencial_id, credencial_ultimo_uso)
        logger.info("[API_AUTH] ruc=%s credencial=%s", emisor.ruc, credencial_etiqueta)
    
    return emisor


def generar_api_credentials() -> tuple:
    """Genera nuevas credenciales API (key, secret)"""
    import secrets
    
    api_key = f"fpl_{secrets.token_hex(24)}"  # fpl = facturalo pro live
    api_secret = secrets.token_hex(32)
    api_secret_hash = hashlib.sha256(api_secret.encode()).hexdigest()
    
    return api_key, api_secret, api_secret_hash