# (Mantén los imports igual)
# ...

def create_router(search_service: SearchService, catalog_service: CatalogManagementService) -> APIRouter:
    router = APIRouter()

    @router.get("/", response_class=HTMLResponse)
    async def public_home(request: Request):
        # Ahora usamos 'await'
        stats = await search_service.get_stats()
        groups = await search_service.get_groups(tipo="CIE10")
        initial_items = await search_service.find(query="", limit=200)
        top_used = await search_service.get_top_used(limit=15)

        items_data = [
            {"tipo": item.tipo, "codigo": item.codigo, "descripcion": item.descripcion, "categoria": item.categoria}
            for item in initial_items
        ]

        return templates.TemplateResponse(
            request=request,
            name="publico.html",
            context={
                "stats": stats, "groups": groups, "items_json": items_data,
                "top_cie10": top_used["CIE10"], "top_cpms": top_used["PROCEDIMIENTO"],
                "his_manuals": [], "his_codes_json": [],
            },
        )

    @router.get("/api/buscar")
    async def api_search(q: str = Query(default="", max_length=120), tipo: str = Query(default="TODOS"), grupo: str = Query(default=""), limit: int = Query(default=200, ge=1, le=500)):
        items = await search_service.find(query=q, tipo=tipo, grupo=grupo, limit=limit)
        return {
            "total": len(items),
            "resultados": [{"tipo": i.tipo, "codigo": i.codigo, "descripcion": i.descripcion, "categoria": i.categoria} for i in items],
        }

    @router.post("/api/uso")
    async def api_register_usage(payload: UsagePayload):
        if payload.tipo not in ("CIE10", "PROCEDIMIENTO") or not payload.codigo.strip():
            raise HTTPException(status_code=400, detail="Datos de uso inválidos")
        usos = await search_service.register_usage(tipo=payload.tipo, codigo=payload.codigo)
        top_used = await search_service.get_top_used(limit=15)
        return {"usos": usos, "top_cie10": top_used["CIE10"], "top_cpms": top_used["PROCEDIMIENTO"]}

    @router.get("/admin", response_class=HTMLResponse)
    async def admin_home(request: Request, msg: str = "", error: str = "", tab: str = "maestros", _: str = Depends(verify_admin)):
        stats = await search_service.get_stats()
        # (Opcional) Aquí puedes seguir usando _list_uploaded_manuals sin problema
        from app.web.routes import _list_uploaded_manuals
        manuals = _list_uploaded_manuals(search_service=search_service)
        return templates.TemplateResponse(request=request, name="admin.html", context={"stats": stats, "msg": msg, "error": error, "active_tab": tab, "manuals": manuals})

    @router.post("/admin/subir")
    async def admin_upload(archivo_cie10: Optional[UploadFile] = File(default=None), archivo_cpms: Optional[UploadFile] = File(default=None), _: str = Depends(verify_admin)):
        # ... (usar await catalog_service.publish_catalogs(...))
        pass # (Mantén el resto igual, solo agrega await a publish_catalogs)

    # ... (Agrega await a clear_catalog y a los demás métodos que lo requieran)
    return router