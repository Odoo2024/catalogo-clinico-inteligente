import os
import re
import zlib
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from app.services.catalog_service import CatalogManagementService
from app.services.search_service import SearchService
from app.services.ai_service import GeminiService
from app.web.auth import verify_admin

templates = Jinja2Templates(directory="templates")

MANUAL_PDF_DIR = Path("data/manuales_his")
TOPIC_LABELS: Dict[str, str] = {
    "ADOLESCENTE": "Adolescente",
    "JOVEN": "Joven",
    "ADULTO": "Adulto",
    "ADULTO_MAYOR": "Adulto Mayor",
    "ATENCION_EN_EMERGENCIAS": "Atención en Emergencias",
    "ATENCION_DE_PARTO": "Atención de Parto",
    "ATENCION_INMEDIATA_DEL_RN": "Atención Inmediata del RN",
    "INMUNIZACIONES": "Inmunizaciones",
    "CRED": "CRED",
    "PLANIFICACION_FAMILIAR": "Planificación Familiar",
    "PROMSA": "PROMSA",
}
ALLOWED_TOPICS = set(TOPIC_LABELS.keys())

CIE10_CODE_RE = re.compile(r"\b([A-Z]\d{2}[A-Z0-9]{0,3}(?:\.\d+)?)\b")
CPMS_CODE_RE = re.compile(r"\b(\d{5})\b")


class UsagePayload(BaseModel):
    tipo: str
    codigo: str


class IASearchPayload(BaseModel):
    q: str


def _sanitize_topic(topic: str) -> str:
    cleaned = re.sub(r"[^A-Z0-9_]", "_", (topic or "").strip().upper())
    if cleaned not in ALLOWED_TOPICS:
        raise HTTPException(status_code=400, detail="Etapa o área HIS no válida.")
    return cleaned


def _list_uploaded_manuals_simple() -> Dict[str, dict]:
    MANUAL_PDF_DIR.mkdir(parents=True, exist_ok=True)
    manuals: Dict[str, dict] = {}
    for entry in MANUAL_PDF_DIR.iterdir():
        if not entry.is_file() or not entry.suffix.lower() == ".pdf":
            continue
        topic_key = entry.stem.upper()
        if topic_key in ALLOWED_TOPICS:
            stat = entry.stat()
            manuals[topic_key] = {
                "topic_key": topic_key,
                "label": TOPIC_LABELS.get(topic_key, topic_key),
                "filename": entry.name,
                "size_kb": round(stat.st_size / 1024, 1),
                "codes_count": 0,
                "url": f"/admin/manuales/ver/{topic_key}",
            }
    return manuals


def create_router(
    search_service: SearchService, catalog_service: CatalogManagementService
) -> APIRouter:
    router = APIRouter()

    # ---------------- PANEL PÚBLICO ----------------
    @router.get("/", response_class=HTMLResponse)
    async def public_home(request: Request):
        stats = await search_service.get_stats()
        groups = await search_service.get_groups(tipo="CIE10")
        initial_items = await search_service.find(query="", limit=200)
        top_used = await search_service.get_top_used(limit=15)

        items_data = [
            {
                "tipo": item.tipo,
                "codigo": item.codigo,
                "descripcion": item.descripcion,
                "categoria": item.categoria,
            }
            for item in initial_items
        ]

        return templates.TemplateResponse(
            request=request,
            name="publico.html",
            context={
                "stats": stats,
                "groups": groups,
                "items_json": items_data,
                "top_cie10": top_used["CIE10"],
                "top_cpms": top_used["PROCEDIMIENTO"],
                "his_manuals": [],
                "his_codes_json": [],
            },
        )

    @router.get("/api/buscar")
    async def api_search(
        q: str = Query(default="", max_length=120),
        tipo: str = Query(default="TODOS"),
        grupo: str = Query(default=""),
        limit: int = Query(default=200, ge=1, le=500),
    ):
        items = await search_service.find(query=q, tipo=tipo, grupo=grupo, limit=limit)
        return {
            "total": len(items),
            "resultados": [
                {
                    "tipo": i.tipo,
                    "codigo": i.codigo,
                    "descripcion": i.descripcion,
                    "categoria": i.categoria,
                }
                for i in items
            ],
        }

    @router.post("/api/buscar-ia")
    async def api_search_ia(payload: IASearchPayload):
        query = payload.q.strip()
        if not query:
            return {"resultados": []}

        # 1. Búsqueda tradicional rápida (pool de 20 candidatos)
        candidatos_raw = await search_service.find(query=query, limit=20)
        
        candidatos_dict = [
            {"codigo": c.codigo, "descripcion": c.descripcion, "tipo": c.tipo}
            for c in candidatos_raw
        ]

        # 2. Llamar a Gemini (con caché y timeout internos)
        gemini = GeminiService()
        codigos_elegidos = await gemini.buscar_con_ia(query, candidatos_dict)

        # 3. Si la IA eligió códigos, filtramos los resultados
        resultados_finales = []
        if codigos_elegidos:
            for codigo in codigos_elegidos:
                for original in candidatos_raw:
                    if original.codigo == codigo:
                        resultados_finales.append({
                            "tipo": original.tipo,
                            "codigo": original.codigo,
                            "descripcion": original.descripcion,
                            "categoria": original.categoria,
                        })
                        break

        # 4. SI LA IA FALLÓ O NO ELIGIÓ NADA, DEVOLVEMOS LOS CANDIDATOS NORMALES
        if not resultados_finales:
            resultados_finales = [
                {
                    "tipo": c.tipo, "codigo": c.codigo, 
                    "descripcion": c.descripcion, "categoria": c.categoria
                } for c in candidatos_raw
            ]

        return {"resultados": resultados_finales}

    @router.post("/api/uso")
    async def api_register_usage(payload: UsagePayload):
        if payload.tipo not in ("CIE10", "PROCEDIMIENTO") or not payload.codigo.strip():
            raise HTTPException(status_code=400, detail="Datos de uso inválidos")
        usos = await search_service.register_usage(tipo=payload.tipo, codigo=payload.codigo)
        top_used = await search_service.get_top_used(limit=15)
        return {
            "usos": usos,
            "top_cie10": top_used["CIE10"],
            "top_cpms": top_used["PROCEDIMIENTO"],
        }

    # ---------------- PANEL ADMIN ----------------
    @router.get("/admin", response_class=HTMLResponse)
    async def admin_home(
        request: Request,
        msg: str = "",
        error: str = "",
        tab: str = "maestros",
        _: str = Depends(verify_admin),
    ):
        stats = await search_service.get_stats()
        manuals = _list_uploaded_manuals_simple()

        return templates.TemplateResponse(
            request=request,
            name="admin.html",
            context={
                "stats": stats,
                "msg": msg,
                "error": error,
                "active_tab": tab if tab in ("maestros", "usuarios", "manual") else "maestros",
                "manuals": manuals,
            },
        )

    @router.post("/admin/subir")
    async def admin_upload(
        archivo_cie10: Optional[UploadFile] = File(default=None),
        archivo_cpms: Optional[UploadFile] = File(default=None),
        _: str = Depends(verify_admin),
    ):
        cie_payload: Optional[Tuple[str, bytes]] = None
        cpms_payload: Optional[Tuple[str, bytes]] = None

        if archivo_cie10 and archivo_cie10.filename:
            cie_payload = (archivo_cie10.filename, await archivo_cie10.read())

        if archivo_cpms and archivo_cpms.filename:
            cpms_payload = (archivo_cpms.filename, await archivo_cpms.read())

        try:
            summary = await catalog_service.publish_catalogs(
                cie10_file=cie_payload,
                cpms_file=cpms_payload,
            )
            partes = []
            if "CIE10" in summary:
                partes.append(f"CIE-10 reemplazado ({summary['CIE10']} registros)")
            if "PROCEDIMIENTO" in summary:
                partes.append(f"CPMS reemplazado ({summary['PROCEDIMIENTO']} registros)")
            mensaje = " y ".join(partes) + " correctamente."
            return RedirectResponse(
                url=f"/admin?msg={mensaje}",
                status_code=303,
            )
        except Exception as exc:
            return RedirectResponse(
                url=f"/admin?error={str(exc)}",
                status_code=303,
            )

    @router.post("/admin/manuales/subir")
    async def admin_upload_manual_pdf(
        topic_key: str = Form(...),
        archivo_pdf: UploadFile = File(...),
        _: str = Depends(verify_admin),
    ):
        key = _sanitize_topic(topic_key)
        filename = (archivo_pdf.filename or "").strip()
        if not filename.lower().endswith(".pdf"):
            return RedirectResponse(
                url="/admin?tab=manual&error=Solo+se+permiten+archivos+PDF+(.pdf).",
                status_code=303,
            )

        content = await archivo_pdf.read()
        if not content:
            return RedirectResponse(
                url="/admin?tab=manual&error=El+archivo+PDF+está+vacío.",
                status_code=303,
            )

        if not content.startswith(b"%PDF"):
            return RedirectResponse(
                url="/admin?tab=manual&error=El+archivo+no+es+un+PDF+válido.",
                status_code=303,
            )

        MANUAL_PDF_DIR.mkdir(parents=True, exist_ok=True)
        target_path = MANUAL_PDF_DIR / f"{key}.pdf"
        target_path.write_bytes(content)

        return RedirectResponse(
            url=f"/admin?tab=manual&msg=PDF+guardado+correctamente+para+{key.replace('_', '+')}.",
            status_code=303,
        )

    @router.get("/admin/manuales/ver/{topic_key}")
    async def admin_view_manual_pdf(
        topic_key: str,
        _: str = Depends(verify_admin),
    ):
        key = _sanitize_topic(topic_key)
        pdf_path = MANUAL_PDF_DIR / f"{key}.pdf"
        if not pdf_path.exists() or not pdf_path.is_file():
            raise HTTPException(status_code=404, detail="No hay PDF cargado para este rubro.")
        return FileResponse(
            path=str(pdf_path),
            media_type="application/pdf",
            filename=f"{key}.pdf",
            content_disposition_type="inline",
        )

    @router.post("/admin/manuales/eliminar")
    async def admin_delete_manual_pdf(
        topic_key: str = Form(...),
        _: str = Depends(verify_admin),
    ):
        key = _sanitize_topic(topic_key)
        pdf_path = MANUAL_PDF_DIR / f"{key}.pdf"
        if pdf_path.exists() and os.path.isfile(pdf_path):
            pdf_path.unlink()
        return RedirectResponse(
            url=f"/admin?tab=manual&msg=PDF+eliminado+de+{key.replace('_', '+')}.",
            status_code=303,
        )

    @router.post("/admin/limpiar")
    async def admin_clear(
        tipo: str = Form(...),
        _: str = Depends(verify_admin),
    ):
        if tipo not in ("CIE10", "PROCEDIMIENTO"):
            raise HTTPException(status_code=400, detail="Tipo inválido")
        await catalog_service.clear_catalog(tipo)  # type: ignore
        return RedirectResponse(
            url=f"/admin?msg=Catalogo+{tipo}+vaciado",
            status_code=303,
        )

    return router