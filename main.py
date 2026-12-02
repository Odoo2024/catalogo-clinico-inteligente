from fastapi import FastAPI
from app.config import DB_PATH
from app.infrastructure.importers import CsvFileParser, ExcelFileParser
from app.infrastructure.sqlite_repo import SqliteCatalogRepository
from app.infrastructure.text_normalizer import SpanishTextNormalizer
from app.services.catalog_service import CatalogManagementService
from app.services.search_service import SearchService
from app.web.routes import create_router

app = FastAPI(title="Buscador Inteligente CIE-10 y Procedimientos")

# Inyección de Dependencias (SOLID - D)
normalizer = SpanishTextNormalizer()
repository = SqliteCatalogRepository(db_path=DB_PATH, normalizer=normalizer)
parsers = [
    CsvFileParser(normalizer=normalizer),
    ExcelFileParser(normalizer=normalizer),
]

search_service = SearchService(repository=repository, usage_repository=repository)
catalog_service = CatalogManagementService(repository=repository, parsers=parsers)

app.include_router(create_router(search_service, catalog_service))
