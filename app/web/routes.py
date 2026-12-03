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


def _sanitize_topic(topic: str) -> str:
    cleaned = re.sub(r"[^A-Z0-9_]", "_", (topic or "").strip().upper())
    if cleaned not in ALLOWED_TOPICS:
        raise HTTPException(status_code=400, detail="Etapa o área HIS no válida.")
    return cleaned


def _extract_text_from_pdf_bytes(pdf_bytes: bytes) -> str:
    """Extrae texto legible desde streams de un PDF (incluyendo FlateDecode)."""
    chunks: List[str] = []
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", pdf_bytes, re.DOTALL):
        raw_stream = match.group(1)
        data = raw_stream
        for wbits in (15, -15):
            try:
                data = zlib.decompress(raw_stream, wbits)
                break
            except zlib.error:
                continue

        # Texto entre paréntesis en operadores PDF: (texto) Tj / TJ
        for lit in re.findall(rb"\(([^()\\]*(?:\\.[^()\\]*)*)\)", data):
            try:
                txt = lit.decode("latin-1", errors="ignore")
                txt = re.sub(r"\\([()\\nrtbf])", " ", txt)
                chunks.append(txt)
            except Exception:
                pass

        # Respaldo ASCII imprimible por si el texto no está entre paréntesis
        ascii_only = re.sub(rb"[^\x20-\x7E\r\n]+", b" ", data).decode(
            "latin-1", errors="ignore"
        )
        chunks.append(ascii_only)

    return " ".join(chunks)


def _extract_codes_from_pdf(pdf_path: Path, topic_key: str, search_service: SearchService) -> List[dict]:
    """Extrae todos los códigos CIE-10 y CPMS encontrados en un PDF y los enlaza con el catálogo."""
    topic_label = TOPIC_LABELS.get(topic_key, topic_key)
    try:
        raw_bytes = pdf_path.read_bytes()
    except OSError:
        return []

    text = _extract_text_from_pdf_bytes(raw_bytes).upper()
    found: Dict[Tuple[str, str], dict] = {}

    for m in CIE10_CODE_RE.finditer(text):
        code = m.group(1).strip().upper()
        if len(code) < 3:
            continue
        key = ("CIE10", code)
        if key not in found:
            matches = search_service.find(query=code, tipo="CIE10", limit=5)
            exact = next((it for it in matches if it.codigo.upper() == code), None)
            desc = exact.descripcion if exact else "Código CIE-10 extraído del PDF HIS"
            found[key] = {
                "tipo": "CIE10",
                "codigo": code,
                "descripcion": desc,
                "categoria": topic_label,
                "topic_key": topic_key,
                "pdf_name": pdf_path.name,
            }

    for m in CPMS_CODE_RE.finditer(text):
        code = m.group(1).strip()
        if code.startswith("00") or int(code) >= 100:
            key = ("PROCEDIMIENTO", code)
            if key not in found:
                matches = search_service.find(query=code, tipo="PROCEDIMIENTO", limit=5)
                exact = next((it for it in matches if it.codigo.strip() == code), None)
                if exact:
                    found[key] = {
                        "tipo": "PROCEDIMIENTO",
                        "codigo": exact.codigo,
                        "descripcion": exact.descripcion,
                        "categoria": topic_label,
                        "topic_key": topic_key,
                        "pdf_name": pdf_path.name,
                    }

    return list(found.values())


def _list_uploaded_manuals(search_service: Optional[SearchService] = None) -> Dict[str, dict]:
    MANUAL_PDF_DIR.mkdir(parents=True, exist_ok=True)
    manuals: Dict[str, dict] = {}
    for entry in MANUAL_PDF_DIR.iterdir():
        if not entry.is_file() or not entry.suffix.lower() == ".pdf":
            continue
        topic_key = entry.stem.upper()
        if topic_key in ALLOWED_TOPICS:
            stat = entry.stat()
            codes_count = 0
            if search_service is not None:
                codes_count = len(_extract_codes_from_pdf(entry, topic_key, search_service))
            manuals[topic_key] = {
                "topic_key": topic_key,
                "label": TOPIC_LABELS.get(topic_key, topic_key),
                "filename": entry.name,
                "size_kb": round(stat.st_size / 1024, 1),
                "codes_count": codes_count,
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
        stats = search_service.get_stats()
        groups = search_service.get_groups(tipo="CIE10")
        initial_items = search_service.find(query="", limit=200)
        top_used = search_service.get_top_used(limit=15)
        manuals = _list_uploaded_manuals(search_service=search_service)

        his_codes: List[dict] = []
        for topic_key, m_info in manuals.items():
            pdf_path = MANUAL_PDF_DIR / f"{topic_key}.pdf"
            if pdf_path.exists():
                his_codes.extend(_extract_codes_from_pdf(pdf_path, topic_key, search_service))

        items_data = [
            {
                "tipo": item.tipo,
                "codigo": item.codigo,
                "descripcion": item.descripcion,
                "categoria": item.categoria,
            }
            for item in initial_items
        ]

        # ✅ SINTAXIS CORREGIDA PARA STARLETTE MODERNO
        return templates.TemplateResponse(
            request=request,
            name="publico.html",
            context={
                "stats": stats,
                "groups": groups,
                "items_json": items_data,
                "top_cie10": top_used["CIE10"],
                "top_cpms": top_used["PROCEDIMIENTO"],
                "his_manuals": list(manuals.values()),
                "his_codes_json": his_codes,
            },
        )

    @router.get("/api/buscar")
    async def api_search(
        q: str = Query(default="", max_length=120),
        tipo: str = Query(default="TODOS"),
        grupo: str = Query(default=""),
        limit: int = Query(default=200, ge=1, le=500),
    ):
        items = search_service.find(query=q, tipo=tipo, grupo=grupo, limit=limit)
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

    @router.post("/api/uso")
    async def api_register_usage(payload: UsagePayload):
        if payload.tipo not in ("CIE10", "PROCEDIMIENTO") or not payload.codigo.strip():
            raise HTTPException(status_code=400, detail="Datos de uso inválidos")
        usos = search_service.register_usage(tipo=payload.tipo, codigo=payload.codigo)
        top_used = search_service.get_top_used(limit=15)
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
        stats = search_service.get_stats()
        manuals = _list_uploaded_manuals(search_service=search_service)
        
        # ✅ SINTAXIS CORREGIDA PARA STARLETTE MODERNO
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
            summary = catalog_service.publish_catalogs(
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
        catalog_service.clear_catalog(tipo)  # type: ignore
        return RedirectResponse(
            url=f"/admin?msg=Catalogo+{tipo}+vaciado",
            status_code=303,
        )

    return router