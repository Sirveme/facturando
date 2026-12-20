"""
API v1 - Endpoints de Comprobantes
"""
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session
from uuid import uuid4
from datetime import timezone, timedelta, datetime, date, time as dt_time
from decimal import Decimal
import hashlib
import json
import time

from src.api.dependencies import get_db
from src.models.models import Emisor, Comprobante, LineaDetalle, Cliente, ApiLog, ResumenDiario, Certificado
from src.api.v1.auth import verificar_api_key
from src.services.suspension import exigir_emision_habilitada
from src.api.v1.schemas import (
    ComprobanteRequest, ComprobanteResponse, ErrorResponse,
    AnularRequest, ComprobanteData, ArchivosData
)
from pydantic import BaseModel
from typing import Optional
from src.api.v1.pdf_generator import generar_pdf_comprobante

PERU_TZ = timedelta(hours=-5)

router = APIRouter(prefix="/comprobantes", tags=["Comprobantes"])


async def verificar_api_key_emision(emisor: Emisor = Depends(verificar_api_key)) -> Emisor:
    """Igual que verificar_api_key y, ADEMÁS, exige que el emisor no tenga la emisión
    suspendida (config_json.emision_suspendida). Solo para lo que envía algo NUEVO a SUNAT:
    emitir, anular y resumen diario. Consultas y descargas siguen con verificar_api_key."""
    exigir_emision_habilitada(emisor, via="api_v1")
    return emisor


def log_api_call(db: Session, emisor_id: str, request: Request, 
                 endpoint: str, response_code: int, response_body: dict, 
                 duracion_ms: int):
    """Registra llamada a la API"""
    try:
        log = ApiLog(
            emisor_id=emisor_id,
            endpoint=endpoint,
            metodo=request.method,
            request_body=None,  # No guardar por seguridad
            response_code=response_code,
            response_body=json.dumps(response_body)[:1000],  # Limitar tamaño
            ip_origen=request.client.host if request.client else None,
            duracion_ms=duracion_ms
        )
        db.add(log)
        db.commit()
    except:
        pass  # No fallar por log


@router.post(
    "",
    response_model=ComprobanteResponse,
    responses={
        400: {"model": ErrorResponse},
        401: {"model": ErrorResponse},
        429: {"model": ErrorResponse},
        500: {"model": ErrorResponse}
    },
    summary="Emitir comprobante electrónico",
    description="""
Emite un comprobante electrónico (Factura, Boleta, NC, ND) y lo envía a SUNAT.

**Tipos de comprobante:**
- `01`: Factura (requiere cliente con RUC)
- `03`: Boleta de Venta
- `07`: Nota de Crédito
- `08`: Nota de Débito

**Tipos de documento cliente:**
- `0`: Sin documento (solo Boleta < S/700)
- `1`: DNI
- `4`: Carnet de Extranjería
- `6`: RUC
- `7`: Pasaporte

**Tipos de afectación IGV:**
- `10`: Gravado - Operación Onerosa
- `20`: Exonerado - Operación Onerosa
- `30`: Inafecto - Operación Onerosa
"""
)
async def emitir_comprobante(
    data: ComprobanteRequest,
    request: Request,
    emisor: Emisor = Depends(verificar_api_key_emision),
    db: Session = Depends(get_db)
):
    """Emite un comprobante electrónico"""
    inicio = time.time()

    # DEBUG - AGREGAR ESTO
    print(f"🔍 DEBUG RECIBIDO:")
    print(f"   fecha_emision: {data.fecha_emision}")
    print(f"   hora_emision: {getattr(data, 'hora_emision', 'NO EXISTE')}")
    print(f"🔍 NC DEBUG: ref_tipo={data.documento_ref_tipo}, ref_serie={data.documento_ref_serie}, ref_numero={data.documento_ref_numero}, motivo={data.motivo_nota}")
    print(f"🔍 ALL FIELDS: {data.model_dump()}")
    # FIN DEBUG
    
    try:
        # === VALIDACIONES ===

        # Defensa en profundidad: normaliza el nº de doc del receptor (quita espacios
        # inicio/fin/internos) ANTES de validar y guardar. Preferimos LIMPIAR y procesar
        # que rechazar al cliente (CCPL/Shevalche) por un espacio. Retrocompatible: un
        # valor ya limpio queda idéntico.
        if data.cliente and data.cliente.numero_documento is not None:
            data.cliente.numero_documento = ''.join(str(data.cliente.numero_documento).split())

        # Factura requiere RUC
        if data.tipo_comprobante == "01" and data.cliente.tipo_documento != "6":
            raise HTTPException(400, detail={
                "exito": False,
                "error": "Factura requiere cliente con RUC (tipo_documento: 6)",
                "codigo": "FACTURA_REQUIERE_RUC"
            })
        
        # Validar RUC
        if data.cliente.tipo_documento == "6" and len(data.cliente.numero_documento) != 11:
            raise HTTPException(400, detail={
                "exito": False,
                "error": "RUC debe tener 11 dígitos",
                "codigo": "RUC_INVALIDO"
            })
        
        # Validar DNI
        if data.cliente.tipo_documento == "1" and len(data.cliente.numero_documento) != 8:
            raise HTTPException(400, detail={
                "exito": False,
                "error": "DNI debe tener 8 dígitos",
                "codigo": "DNI_INVALIDO"
            })

        # === A4 — Validación de receptor contra padrón (Task A) ===
        # APAGADA por defecto (settings.VALIDAR_RECEPTOR=False → validar_receptor devuelve
        # 'pasa' sin tocar nada → comportamiento idéntico al actual). Solo actúa cuando el
        # receptor es RUC. No-fatal: un fallo del validador NUNCA bloquea la emisión.
        _receptor_no_validado = False
        _vr = None
        if data.cliente.tipo_documento == "6":
            try:
                from src.services.receptor_validator import validar_receptor, mensaje_rechazo
                _vr = validar_receptor(
                    data.cliente.numero_documento,
                    data.cliente.razon_social,
                    emisor_ruc=emisor.ruc,
                )
                if _vr.get("accion") == "rechazar":
                    raise HTTPException(422, detail={
                        "exito": False,
                        "codigo": "RECEPTOR_NO_COINCIDE",
                        **mensaje_rechazo(_vr),
                    })
                _receptor_no_validado = (_vr.get("accion") == "pasa_no_validado")
            except HTTPException:
                raise
            except Exception as _e:
                # No-fatal: ante cualquier fallo del validador se emite igual.
                print(f"[RECEPTOR] validación no-fatal falló: {_e}")
                _receptor_no_validado = False

        # NC/ND requiere referencia
        if data.tipo_comprobante in ["07", "08"]:
            if not all([data.documento_ref_tipo, data.documento_ref_serie, data.documento_ref_numero]):
                raise HTTPException(400, detail={
                    "exito": False,
                    "error": "Nota de Crédito/Débito requiere documento de referencia",
                    "codigo": "REFERENCIA_REQUERIDA"
                })
        
        # === DETERMINAR SERIE ===
        if data.serie:
            serie = data.serie.upper()
        else:
            if data.tipo_comprobante == "01":
                serie = "F001"
            elif data.tipo_comprobante == "03":
                serie = "B001"
            elif data.tipo_comprobante == "07":
                es_factura = data.documento_ref_serie and data.documento_ref_serie[0].upper() == "F"
                serie = "FC01" if es_factura else "BC01"
            elif data.tipo_comprobante == "08":
                es_factura = data.documento_ref_serie and data.documento_ref_serie[0].upper() == "F"
                serie = "FD01" if es_factura else "BD01"
            else:
                serie = "B001"
        
        # === OBTENER CORRELATIVO ===
        db.expire_all()
        
        ultimo = db.query(Comprobante).filter(
            Comprobante.emisor_id == emisor.id,
            Comprobante.serie == serie
        ).order_by(Comprobante.numero.desc()).first()
        
        numero = (ultimo.numero + 1) if ultimo else 1
        
        # === CALCULAR TOTALES ===
        subtotal = 0
        igv_total = 0
        items_data = []
        
        for item in data.items:
            base = round(item.cantidad * item.precio_unitario - (item.descuento or 0), 2)
            
            if item.tipo_afectacion_igv == "10":  # Gravado
                igv = round(base * 0.18, 2)
            else:
                igv = 0
            
            total_item = round(base + igv, 2)
            
            items_data.append({
                "descripcion": item.descripcion,
                "cantidad": item.cantidad,
                "unidad_medida": item.unidad_medida,
                "precio_unitario": item.precio_unitario,
                "valor_unitario": item.precio_unitario,
                "descuento": item.descuento or 0,
                "subtotal": base,
                "igv": igv,
                "total": total_item,
                "tipo_afectacion_igv": item.tipo_afectacion_igv,
                "codigo": getattr(item, "codigo", None),
            })
            
            subtotal += base
            igv_total += igv
        
        total = round(subtotal + igv_total, 2)
        
        # === CLIENTE ===
        cliente = db.query(Cliente).filter(
            Cliente.emisor_id == emisor.id,
            Cliente.numero_documento == data.cliente.numero_documento
        ).first()
        
        if not cliente:
            cliente = Cliente(
                id=str(uuid4()),
                emisor_id=emisor.id,
                tipo_documento=data.cliente.tipo_documento,
                numero_documento=data.cliente.numero_documento,
                razon_social=data.cliente.razon_social,
                direccion=data.cliente.direccion,
                email=data.cliente.email
            )
            db.add(cliente)
        else:
            if data.cliente.email:
                cliente.email = data.cliente.email
        
        # === CREAR COMPROBANTE ===
        comprobante_id = str(uuid4())

        # Hora actual de Perú
        peru_now = datetime.now(tz=timezone(timedelta(hours=-5))).replace(tzinfo=None)

        if data.fecha_emision:
            try:
                # Si viene con hora (formato: 2026-02-09T14:30:00)
                if 'T' in data.fecha_emision:
                    fecha_emision = datetime.fromisoformat(data.fecha_emision.replace('Z', ''))
                else:
                    # Solo fecha, usar hora actual de Perú
                    fecha_date = datetime.strptime(data.fecha_emision, "%Y-%m-%d")
                    fecha_emision = fecha_date.replace(hour=peru_now.hour, minute=peru_now.minute, second=peru_now.second)
            except:
                fecha_emision = peru_now
        else:
            # Sin fecha, usar fecha y hora actual de Perú
            fecha_emision = peru_now

        print(f"📅 Fecha emisión: {fecha_emision}")  # Debug

        numero_formato = f"{serie}-{numero:08d}"
        
        comprobante = Comprobante(
            id=comprobante_id,
            emisor_id=emisor.id,
            cliente_id=cliente.id,
            tipo_documento=data.tipo_comprobante,
            tipo_operacion="0101",
            serie=serie,
            numero=numero,
            numero_formato=numero_formato,
            fecha_emision=fecha_emision,
            moneda="PEN",
            forma_pago=data.forma_pago or "Contado",
            monto_base=subtotal,
            monto_igv=igv_total,
            monto_total=total,
            op_gravada=subtotal if igv_total > 0 else Decimal('0.00'),
            op_exonerada=subtotal if igv_total == 0 else Decimal('0.00'),
            op_inafecta=Decimal('0.00'),
            estado="encolado",
            cliente_tipo_documento=data.cliente.tipo_documento,
            cliente_numero_documento=data.cliente.numero_documento,
            cliente_razon_social=data.cliente.razon_social,
            cliente_direccion=data.cliente.direccion or "",
            observaciones=data.codigo_matricula or data.observaciones,
            referencia_externa=data.referencia_externa,
            codigo_establecimiento=(getattr(data, 'codigo_establecimiento', None) or None),
            #TODO: Guardar cuotas cuando se implemente tabla de cuotas
            #Por ahora solo se guarda forma_pago="Credito" que ya funciona
        )
        
        # Referencia para NC/ND
        if data.tipo_comprobante in ["07", "08"]:
            comprobante.doc_referencia_tipo = data.documento_ref_tipo
            comprobante.doc_referencia_numero = f"{data.documento_ref_serie}-{data.documento_ref_numero:08d}" if data.documento_ref_serie and data.documento_ref_numero else None
            comprobante.motivo_nota = data.motivo_nota
        
        # Marca de receptor no validado (fail-open). Solo se setea cuando aplica, para que
        # el INSERT normal NO referencie la columna (aunque el DDL debe existir por los SELECT).
        if _receptor_no_validado:
            comprobante.receptor_no_validado = True

        db.add(comprobante)

        # === CREAR ITEMS ===
        for i, item_data in enumerate(items_data, 1):
            item = LineaDetalle(
                id=str(uuid4()),
                comprobante_id=comprobante_id,
                orden=i,
                # codigo_interno del catálogo si vino explícito (habilita descuento
                # de stock); si no, el secuencial actual (compatibilidad QueVendi/API).
                codigo=item_data.get("codigo") or f"ITEM{i:03d}",
                descripcion=item_data["descripcion"],
                cantidad=item_data["cantidad"],
                unidad=item_data["unidad_medida"],
                precio_unitario=item_data["precio_unitario"],
                valor_unitario=item_data["valor_unitario"],
                descuento=item_data["descuento"],
                subtotal=item_data["subtotal"],
                igv=item_data["igv"],
                monto_linea=item_data["total"],
                tipo_afectacion_igv=item_data["tipo_afectacion_igv"]
            )
            db.add(item)
        
        # === INCREMENTAR CONTADOR ===
        emisor.docs_mes_usados = (emisor.docs_mes_usados or 0) + 1
        
        # === ÚNICO COMMIT ===
        db.commit()
        
        # === ENVIAR A SUNAT VÍA CELERY ===
        from src.tasks.celery_app import celery_app
        celery_app.send_task('enviar_comprobante_sunat', args=[comprobante_id])

        # Alerta Telegram (no-fatal) si el receptor quedó NO validado (fail-open).
        if _receptor_no_validado and _vr is not None:
            try:
                from src.services.receptor_validator import alertar_no_validado
                alertar_no_validado(
                    _vr,
                    serie_numero=numero_formato,
                    emisor_ruc=emisor.ruc,
                    receptor_ruc=data.cliente.numero_documento,
                )
            except Exception as _e:
                print(f"[RECEPTOR] alerta no-fatal falló: {_e}")
        
        # === RESPONSE ===
        response = {
            "exito": True,
            "comprobante": {
                "id": comprobante_id,
                "tipo": data.tipo_comprobante,
                "serie": serie,
                "numero": numero,
                "numero_formato": numero_formato,
                "fecha_emision": fecha_emision.strftime("%Y-%m-%d"),
                "cliente_documento": data.cliente.numero_documento,
                "cliente_nombre": data.cliente.razon_social,
                "subtotal": subtotal,
                "igv": igv_total,
                "total": total,
                "estado": "encolado",
                "hash_cpe": None,
                "codigo_sunat": None,
                "mensaje_sunat": "Comprobante encolado para envío a SUNAT"
            },
            "archivos": {
                "pdf_url": f"https://facturalo.pro/api/v1/comprobantes/{comprobante_id}/pdf",
                "xml_url": f"https://facturalo.pro/api/v1/comprobantes/{comprobante_id}/xml",
                "cdr_url": f"https://facturalo.pro/api/v1/comprobantes/{comprobante_id}/cdr"
            },
            "mensaje": "Comprobante encolado. Consulte estado con GET /api/v1/comprobantes/{id}"
        }
        
        # Log
        duracion = int((time.time() - inicio) * 1000)
        log_api_call(db, emisor.id, request, "/comprobantes", 200, response, duracion)
        
        return response
        
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        duracion = int((time.time() - inicio) * 1000)
        error_response = {
            "exito": False,
            "error": "Error interno del servidor",
            "codigo": "INTERNAL_ERROR",
            "detalle": str(e)
        }
        log_api_call(db, emisor.id, request, "/comprobantes", 500, error_response, duracion)
        raise HTTPException(500, detail=error_response)


@router.get(
    "/{comprobante_id}",
    summary="Consultar comprobante",
    description="Obtiene los datos de un comprobante emitido por su ID"
)
async def consultar_comprobante(
    comprobante_id: str,
    request: Request,
    emisor: Emisor = Depends(verificar_api_key),
    db: Session = Depends(get_db)
):
    """Consulta un comprobante por ID"""
    comprobante = db.query(Comprobante).filter(
        Comprobante.id == comprobante_id,
        Comprobante.emisor_id == emisor.id
    ).first()
    
    if not comprobante:
        raise HTTPException(404, detail={
            "exito": False,
            "error": "Comprobante no encontrado",
            "codigo": "NOT_FOUND"
        })
    
    cliente = db.query(Cliente).filter(Cliente.id == comprobante.cliente_id).first()
    
    items = db.query(LineaDetalle).filter(
        LineaDetalle.comprobante_id == comprobante_id
    ).order_by(LineaDetalle.orden).all()
    
    return {
        "exito": True,
        "comprobante": {
            "id": comprobante.id,
            "tipo": comprobante.tipo_documento,
            "serie": comprobante.serie,
            "numero": comprobante.numero,
            "numero_formato": f"{comprobante.serie}-{comprobante.numero:08d}",
            "fecha_emision": comprobante.fecha_emision.strftime("%Y-%m-%d") if comprobante.fecha_emision else None,
            "cliente": {
                "tipo_documento": cliente.tipo_documento if cliente else None,
                "numero_documento": cliente.numero_documento if cliente else None,
                "razon_social": cliente.razon_social if cliente else None,
                "email": cliente.email if cliente else None
            },
            "items": [
                {
                    "descripcion": item.descripcion,
                    "cantidad": float(item.cantidad),
                    "unidad_medida": item.unidad,
                    "precio_unitario": float(item.precio_unitario),
                    "subtotal": float(item.subtotal or 0),
                    "igv": float(item.igv or 0),
                    "total": float(item.monto_linea or 0)
                }
                for item in items
            ],
            "subtotal": float(comprobante.op_gravada or 0) + float(comprobante.op_exonerada or 0),
            "igv": float(comprobante.monto_igv or 0),
            "total": float(comprobante.monto_total or 0),
            "estado": comprobante.estado,
            "hash_cpe": comprobante.hash_cpe,
            "codigo_sunat": comprobante.respuesta.codigo_cdr if comprobante.respuesta else None,
            "mensaje_sunat": comprobante.respuesta.descripcion if comprobante.respuesta else None,
            "referencia_externa": comprobante.referencia_externa
        }
    }


"""
REEMPLAZA la función obtener_pdf en src/api/v1/comprobantes.py

También agrega este import al inicio del archivo:
from fastapi.responses import Response
from src.api.v1.pdf_generator import generar_pdf_comprobante
"""

"""
REEMPLAZA la función obtener_pdf en src/api/v1/comprobantes.py

Imports adicionales al inicio del archivo:
from fastapi.responses import Response
from src.api.v1.pdf_generator import generar_pdf_comprobante
"""

@router.get(
    "/{comprobante_id}/pdf",
    summary="Descargar PDF",
    description="Genera y descarga el PDF del comprobante"
)
async def obtener_pdf(
    comprobante_id: str,
    formato: str = "A4",
    codigo_matricula: str = None,
    emisor: Emisor = Depends(verificar_api_key),
    db: Session = Depends(get_db)
):
    """Genera y retorna el PDF del comprobante"""
    comprobante = db.query(Comprobante).filter(
        Comprobante.id == comprobante_id,
        Comprobante.emisor_id == emisor.id
    ).first()

    if not comprobante:
        raise HTTPException(404, detail={"exito": False, "error": "No encontrado", "codigo": "NOT_FOUND"})

    cliente = db.query(Cliente).filter(Cliente.id == comprobante.cliente_id).first()

    items = db.query(LineaDetalle).filter(
        LineaDetalle.comprobante_id == comprobante_id
    ).order_by(LineaDetalle.orden).all()

    fmt = formato.upper()
    if fmt not in ["A4", "A5", "TICKET"]:
        fmt = "A4"

    # Obtener matrícula de observaciones
    codigo_matricula = comprobante.observaciones if comprobante.observaciones and comprobante.observaciones.startswith("10-") else None

    # URL de consulta desde el emisor
    url_consulta = getattr(emisor, 'web', None)
    if url_consulta and not url_consulta.startswith("http"):
        url_consulta = url_consulta + "/consulta/habilidad"

    try:
        pdf_bytes = generar_pdf_comprobante(
            comprobante, emisor, cliente, items,
            formato=fmt,
            codigo_matricula=codigo_matricula,
            url_consulta=url_consulta,
        )
    except Exception as e:
        print(f"Error generando PDF: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(500, detail={"exito": False, "error": f"Error al generar PDF: {str(e)}"})

    # Cache en DB
    try:
        comprobante.pdf = pdf_bytes
        db.commit()
    except:
        pass

    fecha_str = comprobante.fecha_emision.strftime("%Y%m%d") if comprobante.fecha_emision else ""
    filename = f"{emisor.ruc}_{comprobante.serie}-{comprobante.numero:08d}_{fecha_str}.pdf"

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{filename}"'
        }
    )


@router.get(
    "/{comprobante_id}/xml",
    summary="Descargar XML",
    description="Descarga el XML firmado (CPE) del comprobante."
)
async def obtener_xml(
    comprobante_id: str,
    emisor: Emisor = Depends(verificar_api_key),
    db: Session = Depends(get_db)
):
    """Devuelve el XML firmado tal cual (application/xml). Antes retornaba una URL
    /storage/... inexistente (404); ahora sirve los bytes guardados en Comprobante.xml."""
    comprobante = db.query(Comprobante).filter(
        Comprobante.id == comprobante_id,
        Comprobante.emisor_id == emisor.id
    ).first()

    if not comprobante:
        raise HTTPException(404, detail={"exito": False, "error": "No encontrado", "codigo": "NOT_FOUND"})
    if not comprobante.xml:
        raise HTTPException(404, detail={"exito": False, "error": "XML aún no disponible (comprobante no enviado a SUNAT)", "codigo": "XML_NOT_READY"})

    filename = f"{emisor.ruc}-{comprobante.tipo_documento}-{comprobante.serie}-{comprobante.numero:08d}.xml"
    return Response(
        content=comprobante.xml if isinstance(comprobante.xml, (bytes, bytearray)) else comprobante.xml.encode(),
        media_type="application/xml",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


def _nombre_cdr(emisor, comprobante) -> str:
    """Nombre SUNAT del documento CDR: {ruc}-{tipo}-{serie}-{numero}."""
    return f"{emisor.ruc}-{comprobante.tipo_documento}-{comprobante.serie}-{comprobante.numero:08d}"


def _cdr_zip_bytes(emisor, comprobante, cdr_xml: bytes) -> bytes:
    """Re-empaqueta el CDR XML en el ZIP estándar de SUNAT (R-<nombre>.zip con
    R-<nombre>.xml dentro). El ZIP original de SUNAT no se persiste; el contenido
    (el ApplicationResponse) es idéntico."""
    import io as _io
    import zipfile as _zip
    base = _nombre_cdr(emisor, comprobante)
    buf = _io.BytesIO()
    with _zip.ZipFile(buf, "w", _zip.ZIP_DEFLATED) as zf:
        zf.writestr(f"R-{base}.xml",
                    cdr_xml if isinstance(cdr_xml, (bytes, bytearray)) else str(cdr_xml).encode("utf-8"))
    return buf.getvalue()


@router.get(
    "/{comprobante_id}/cdr",
    summary="Descargar CDR (ZIP)",
    description="Descarga el CDR de SUNAT re-empaquetado en el ZIP estándar R-<nombre>.zip."
)
async def obtener_cdr(
    comprobante_id: str,
    emisor: Emisor = Depends(verificar_api_key),
    db: Session = Depends(get_db)
):
    """Devuelve el CDR como application/zip (R-<ruc>-<tipo>-<serie>-<numero>.zip)."""
    comprobante = db.query(Comprobante).filter(
        Comprobante.id == comprobante_id,
        Comprobante.emisor_id == emisor.id
    ).first()
    if not comprobante:
        raise HTTPException(404, detail={"exito": False, "error": "No encontrado", "codigo": "NOT_FOUND"})

    cdr_xml = comprobante.respuesta.cdr_xml if comprobante.respuesta else None
    if not cdr_xml:
        raise HTTPException(404, detail={"exito": False, "error": "CDR aún no disponible", "codigo": "CDR_NOT_READY"})

    base = _nombre_cdr(emisor, comprobante)
    return Response(
        content=_cdr_zip_bytes(emisor, comprobante, cdr_xml),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="R-{base}.zip"'}
    )


@router.get(
    "/{comprobante_id}/enlace-publico",
    summary="Obtener enlace público del comprobante",
    description=(
        "Devuelve (y genera si no existe) el enlace público, con token aleatorio no "
        "adivinable, para compartir el comprobante: muestra datos básicos + estado y "
        "permite descargar PDF, XML y CDR sin API key."
    )
)
async def enlace_publico(
    comprobante_id: str,
    request: Request,
    emisor: Emisor = Depends(verificar_api_key),
    db: Session = Depends(get_db)
):
    """Genera perezosamente comprobante.share_token y retorna el enlace público."""
    import secrets as _secrets
    comprobante = db.query(Comprobante).filter(
        Comprobante.id == comprobante_id,
        Comprobante.emisor_id == emisor.id
    ).first()
    if not comprobante:
        raise HTTPException(404, detail={"exito": False, "error": "No encontrado", "codigo": "NOT_FOUND"})

    if not getattr(comprobante, "share_token", None):
        # token_urlsafe(32) ≈ 43 chars, ~256 bits de entropía → no adivinable.
        token = _secrets.token_urlsafe(32)
        comprobante.share_token = token
        try:
            db.commit()
        except Exception:
            db.rollback()
            raise HTTPException(500, detail={"exito": False, "error": "No se pudo generar el enlace", "codigo": "SHARE_TOKEN_ERROR"})
    else:
        token = comprobante.share_token

    base_url = "https://facturalo.pro"
    enlace = f"{base_url}/c/{token}"
    return {
        "exito": True,
        "enlace": enlace,
        "token": token,
        "descargas": {
            "pdf": f"{enlace}/pdf",
            "xml": f"{enlace}/xml",
            "cdr": f"{enlace}/cdr",
        },
    }


@router.post(
    "/anular",
    summary="Anular comprobante",
    description="Genera comunicación de baja para el comprobante"
)
async def anular_comprobante(
    data: AnularRequest,
    emisor: Emisor = Depends(verificar_api_key_emision),
    db: Session = Depends(get_db)
):
    """Anula un comprobante"""
    comprobante = db.query(Comprobante).filter(
        Comprobante.id == data.comprobante_id,
        Comprobante.emisor_id == emisor.id
    ).first()
    
    if not comprobante:
        raise HTTPException(404, detail={"exito": False, "error": "No encontrado", "codigo": "NOT_FOUND"})
    
    if comprobante.estado == "anulado":
        raise HTTPException(400, detail={"exito": False, "error": "Ya está anulado", "codigo": "ALREADY_VOIDED"})
    
    # TODO: Generar comunicación de baja real
    comprobante.estado = "anulado"
    comprobante.observaciones = f"ANULADO: {data.motivo}"
    db.commit()
    
    return {
        "exito": True,
        "comprobante_id": data.comprobante_id,
        "estado": "anulado",
        "mensaje": "Comprobante anulado correctamente"
    }


@router.get(
    "/buscar/referencia/{referencia_externa}",
    summary="Buscar por referencia externa",
    description="Busca un comprobante por su referencia en el sistema origen"
)
async def buscar_por_referencia(
    referencia_externa: str,
    emisor: Emisor = Depends(verificar_api_key),
    db: Session = Depends(get_db)
):
    """Busca comprobante por referencia externa"""
    comprobante = db.query(Comprobante).filter(
        Comprobante.emisor_id == emisor.id,
        Comprobante.referencia_externa == referencia_externa
    ).first()
    
    if not comprobante:
        raise HTTPException(404, detail={
            "exito": False,
            "error": f"No se encontró comprobante con referencia: {referencia_externa}",
            "codigo": "NOT_FOUND"
        })
    
    return {
        "exito": True,
        "comprobante": {
            "id": comprobante.id,
            "numero_formato": f"{comprobante.serie}-{comprobante.numero:08d}",
            "estado": comprobante.estado,
            "total": float(comprobante.monto_total or 0),
            "referencia_externa": comprobante.referencia_externa
        }
    }


# =========================================================================
# RESUMEN DIARIO DE BOLETAS (sendSummary)
# =========================================================================

class ResumenDiarioRequest(BaseModel):
    fecha: str  # YYYY-MM-DD — fecha de las boletas
    emisor_id: Optional[str] = None  # opcional, si no se da usa el del token


@router.post(
    "/resumen-diario",
    summary="Enviar Resumen Diario de Boletas a SUNAT",
    description="""
Genera y envía a SUNAT el Resumen Diario de Boletas (RC) de una fecha.

Flujo:
1. Reúne todas las boletas (tipo `03`) del emisor con fecha indicada
   y estado `aceptado` o `pendiente` que no hayan sido incluidas en un resumen aún.
2. Calcula el correlativo del día.
3. Genera el XML UBL `SummaryDocuments-1.1`, lo firma y lo envía.
4. Guarda el ticket en la tabla `resumen_diario`.
5. Lanza una tarea Celery que consulta el ticket cada 30 s hasta obtener el CDR.

Retorna `{ ok, ticket, zip_name, boletas_incluidas }`.
"""
)
async def enviar_resumen_diario_endpoint(
    data: ResumenDiarioRequest,
    request: Request,
    emisor: Emisor = Depends(verificar_api_key_emision),
    db: Session = Depends(get_db)
):
    from cryptography.fernet import Fernet
    from src.core.config import settings
    from src.services.xml_generator_summary import build_summary_xml
    from src.services.firma_digital import firmar_xml
    from src.services.sunat_client import enviar_resumen_diario as sunat_enviar_resumen
    from src.tasks.celery_app import celery_app

    inicio = time.time()

    try:
        # --- Validar fecha ---
        try:
            fecha_obj = datetime.strptime(data.fecha, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(400, detail={
                "exito": False, "error": "fecha debe ser YYYY-MM-DD",
                "codigo": "INVALID_DATE"
            })

        emisor_id = data.emisor_id or emisor.id

        # --- 1. Buscar boletas elegibles ---
        boletas = db.query(Comprobante).filter(
            Comprobante.emisor_id == emisor_id,
            Comprobante.tipo_documento == '03',
            Comprobante.fecha_emision >= datetime.combine(fecha_obj, dt_time.min),
            Comprobante.fecha_emision < datetime.combine(fecha_obj + timedelta(days=1), dt_time.min),
            Comprobante.estado.in_(['aceptado', 'pendiente'])
        ).order_by(Comprobante.serie, Comprobante.numero).all()

        if not boletas:
            return {
                "ok": False,
                "mensaje": f"No hay boletas elegibles para la fecha {data.fecha}",
                "boletas_incluidas": 0,
            }

        # --- 2. Correlativo del día ---
        correlativo = db.query(ResumenDiario).filter(
            ResumenDiario.emisor_id == emisor_id,
            ResumenDiario.fecha_referencia == fecha_obj,
        ).count() + 1

        # --- 3. Construir XML ---
        boletas_payload = []
        for b in boletas:
            boletas_payload.append({
                'serie': b.serie,
                'numero': b.numero,
                'tipo_documento': b.tipo_documento,
                'cliente_tipo_doc': b.cliente_tipo_documento or '1',
                'cliente_numero_doc': b.cliente_numero_documento or '',
                'total': float(b.monto_total or 0),
                'igv': float(b.monto_igv or 0),
                'base_imponible': float(b.op_gravada or 0),
                'exonerado': float(b.op_exonerada or 0),
                'inafecto': float(b.op_inafecta or 0),
            })

        xml_bytes = build_summary_xml(
            emisor_ruc=emisor.ruc,
            emisor_razon_social=emisor.razon_social,
            emisor_ubigeo=getattr(emisor, 'ubigeo', '') or '',
            fecha_referencia=fecha_obj,
            correlativo=correlativo,
            boletas=boletas_payload,
        )

        # --- 4. Firmar ---
        certificado = db.query(Certificado).filter_by(
            emisor_id=emisor_id, activo=True
        ).order_by(Certificado.creado_en.desc()).first()

        if not certificado:
            raise HTTPException(400, detail={
                "exito": False, "error": "Certificado digital no encontrado",
                "codigo": "NO_CERTIFICATE"
            })

        f = Fernet(settings.encryption_key.encode())
        pfx_bytes = f.decrypt(
            certificado.pfx_encriptado if isinstance(certificado.pfx_encriptado, bytes)
            else certificado.pfx_encriptado.encode()
        )
        password_pfx = f.decrypt(
            certificado.password_encriptado if isinstance(certificado.password_encriptado, bytes)
            else certificado.password_encriptado.encode()
        ).decode()

        signed_xml = firmar_xml(xml_bytes, pfx_bytes, password_pfx)

        # --- 5. Desencriptar SOL password ---
        sol_password_plain = None
        if emisor.sol_password:
            try:
                sol_password_plain = f.decrypt(emisor.sol_password.encode()).decode()
            except Exception:
                sol_password_plain = emisor.sol_password

        # --- 6. Enviar a SUNAT (sendSummary) ---
        result = sunat_enviar_resumen(
            xml_firmado=signed_xml,
            emisor_ruc=emisor.ruc,
            fecha=data.fecha,
            correlativo=correlativo,
            sol_usuario=emisor.sol_usuario or '',
            sol_password=sol_password_plain or '',
            use_production=getattr(emisor, 'produccion', False),
        )

        ticket = result['ticket']
        zip_name = result['zip_name']

        # --- 7. Persistir ResumenDiario ---
        resumen = ResumenDiario(
            emisor_id=emisor_id,
            fecha_referencia=fecha_obj,
            correlativo=correlativo,
            zip_name=zip_name,
            ticket=ticket,
            estado='enviado',
            boletas_incluidas=len(boletas),
        )
        db.add(resumen)

        # Marcar boletas para que un segundo envío no las reincluya
        for b in boletas:
            b.estado = 'en_resumen'

        db.commit()
        db.refresh(resumen)

        # --- 8. Lanzar tarea Celery de polling ---
        celery_app.send_task('consultar_ticket_resumen', args=[resumen.id])

        # --- 9. Response ---
        response = {
            "ok": True,
            "ticket": ticket,
            "zip_name": zip_name,
            "boletas_incluidas": len(boletas),
            "resumen_id": resumen.id,
            "fecha_referencia": data.fecha,
            "correlativo": correlativo,
            "mensaje": "Resumen Diario enviado. Consultando ticket en background.",
        }

        duracion = int((time.time() - inicio) * 1000)
        log_api_call(db, emisor_id, request, "/comprobantes/resumen-diario", 200, response, duracion)
        return response

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        duracion = int((time.time() - inicio) * 1000)
        error_response = {
            "exito": False,
            "error": "Error enviando Resumen Diario",
            "codigo": "RESUMEN_ERROR",
            "detalle": str(e),
        }
        log_api_call(db, emisor.id, request, "/comprobantes/resumen-diario", 500, error_response, duracion)
        raise HTTPException(500, detail=error_response)