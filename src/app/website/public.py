"""Optional visitor-only ASGI entry point. Run migrations from the main API."""

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from src.app.config import settings
from src.app.model_registry import import_all_models
from src.app.website.router import public_router
from src.app.tenancy.middleware import TenantGatewayMiddleware

import_all_models()
app = FastAPI(title="Flocki public website", docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(public_router)
app.add_middleware(CORSMiddleware, allow_origins=settings.flocki_cors_origins, allow_methods=["GET"])
app.add_middleware(TenantGatewayMiddleware)
