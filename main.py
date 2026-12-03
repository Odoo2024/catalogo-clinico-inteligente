from fastapi import FastAPI
from app.config import DB_PATH
from app.infrastructure.importers import CsvFileParser, ExcelFileParser
from app.infrastructure.sqlite_repo import SqliteCatalogRepository
from app.infrastructure.text_normalizer import SpanishTextNormalizer
from app.services.catalog_service import CatalogManagementService
from app.services.search_service import SearchService
from app.web.routes import create_router

app = FastAPI(title="Buscador Inteligente CIE-10 y Procedimientos")

# Variables globales para inicialización perezosa (lazy loading)
normalizer = None
repository = None
parsers = None
search_service = None
catalog_service = None
router = None

def get_services():
    """Inicializa los servicios solo cuando se necesiten por primera vez."""
    global normalizer, repository, parsers, search_service, catalog_service, router
    if repository is None:
        normalizer = SpanishTextNormalizer()
        repository = SqliteCatalogRepository(db_path=DB_PATH, normalizer=normalizer)
        parsers = [CsvFileParser(normalizer=normalizer), ExcelFileParser(normalizer=normalizer)]
        search_service = SearchService(repository=repository, usage_repository=repository)
        catalog_service = CatalogManagementService(repository=repository, parsers=parsers)
        router = create_router(search_service, catalog_service)
        app.include_router(router)
    return search_service, catalog_service

@app.get("/")
def root():
    # Forzar la inicialización en la primera petición
    get_services()
    # El router se encargará del resto
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="/publico")