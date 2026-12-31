"""Web UI router aggregator (pages split by domain)."""
from fastapi import APIRouter

from app.web import (action_pages, auth_pages, dashboard_pages, font_pages,
                     platform_pages, public_pages,
                     settings_pages)

router = APIRouter(tags=["web"])
router.include_router(auth_pages.router)
router.include_router(dashboard_pages.router)
router.include_router(action_pages.router)
router.include_router(settings_pages.router)
router.include_router(font_pages.router)
router.include_router(public_pages.router)
router.include_router(platform_pages.router)
