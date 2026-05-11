"""
main.py — FastAPI application entry point.

Endpoints
---------
POST /download        Download a file (including S3 inline-only links).
POST /json            Fetch JSON from a URL, bypassing Cloudflare if needed.
POST /screenshot-pdf  Render a full-page screenshot and export as PDF.

Outbound throttling per target domain is handled in rate_limiter.py.
"""

import io
import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

from models import ScrapeRequest
from scraper import Scraper

from config import HOST, PORT

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("=== Botasaurus scraping service starting ===")
    app.state.scraper = Scraper()
    yield
    logger.info("=== Shutting down ===")
    app.state.scraper.close()


app = FastAPI(
    title="Botasaurus Scraping API",
    description="Cloudflare-bypass web scraping service.\n\nEndpoints: `/download`, `/json`, `/screenshot-pdf`.",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["POST", "GET"],
    allow_headers=["*"],
)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error("Unhandled exception: %s", exc, exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"detail": f"Internal server error: {str(exc)}"},
    )


@app.get("/health", tags=["meta"])
async def health():
    return {"status": "ok"}


@app.post("/download", tags=["scraping"], summary="Download a file from any URL")
async def download_file(request: Request, body: ScrapeRequest):
    scraper: Scraper = request.app.state.scraper
    try:
        content, mime, filename = await scraper.download_file(str(body.url), timeout=body.timeout)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception as exc:
        logger.error("[/download] failed for %s: %s", body.url, exc, exc_info=True)
        raise HTTPException(status_code=500, detail=str(exc))

    return StreamingResponse(
        io.BytesIO(content),
        media_type=mime,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Length": str(len(content)),
        },
    )


@app.post("/json", tags=["scraping"], summary="Fetch JSON from a URL")
async def get_json(request: Request, body: ScrapeRequest):
    scraper: Scraper = request.app.state.scraper
    try:
        data = await scraper.get_json(str(body.url), timeout=body.timeout)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception as exc:
        logger.error("[/json] failed for %s: %s", body.url, exc, exc_info=True)
        raise HTTPException(status_code=500, detail=str(exc))

    return {"url": str(body.url), "status": "ok", "data": data}


@app.post("/screenshot-pdf", tags=["scraping"], summary="Render full page as PDF")
async def screenshot_pdf(request: Request, body: ScrapeRequest):
    scraper: Scraper = request.app.state.scraper
    try:
        pdf_bytes = await scraper.screenshot_to_pdf(str(body.url), timeout=body.timeout)
    except Exception as exc:
        logger.error("[/screenshot-pdf] failed for %s: %s", body.url, exc, exc_info=True)
        raise HTTPException(status_code=500, detail=str(exc))

    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": 'attachment; filename="page.pdf"'},
    )

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=HOST, port=PORT, reload=False)
