import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.trace import StatusCode

from content_quality.config import get_settings
from content_quality.errors import unhandled_exception_handler
from content_quality.models.requests import ContentRequest  # noqa: TC001
from content_quality.models.responses import ImproveResult, ReviewResult, ScoreResult  # noqa: TC001
from content_quality.services.analyzer import ContentAnalyzer
from content_quality.services.llm import get_llm_client
from content_quality.telemetry import FASTAPI_TELEMETRY, setup_telemetry


logger = logging.getLogger(__name__)

settings = get_settings()

# Initialize OTel SDK before app creation
setup_telemetry(
    service_name=settings.service_name,
    otlp_endpoint=settings.otlp_endpoint,
)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    app.state.llm_client = get_llm_client()
    app.state.analyzer = ContentAnalyzer(app.state.llm_client)
    yield


app = FastAPI(title="AI Content Quality Agent", lifespan=lifespan, telemetry=FASTAPI_TELEMETRY)
app.add_exception_handler(Exception, unhandled_exception_handler)


def _record_error_on_span(exc: Exception) -> None:
    span = trace.get_current_span()
    if span.is_recording():
        span.record_exception(exc)
        span.set_attribute("error.type", type(exc).__name__)
        span.set_status(StatusCode.ERROR, str(exc))


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    _record_error_on_span(exc)
    logger.warning("Validation error on %s %s: %s", request.method, request.url.path, exc.errors())
    return JSONResponse(status_code=422, content={"detail": exc.errors()})


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "healthy", "service": settings.service_name}


@app.post("/review")
async def review_content(request: ContentRequest) -> ReviewResult:
    analyzer: ContentAnalyzer = app.state.analyzer
    try:
        return await asyncio.wait_for(
            analyzer.review(request.content, request.content_type),
            timeout=settings.request_timeout,
        )
    except TimeoutError as exc:
        _record_error_on_span(exc)
        raise HTTPException(status_code=504, detail="Analysis timed out") from None
    except Exception as exc:
        _record_error_on_span(exc)
        logger.exception("Review analysis failed")
        raise HTTPException(status_code=502, detail="Analysis failed") from None


@app.post("/improve")
async def improve_content(request: ContentRequest) -> ImproveResult:
    analyzer: ContentAnalyzer = app.state.analyzer
    try:
        return await asyncio.wait_for(
            analyzer.improve(request.content, request.content_type),
            timeout=settings.request_timeout,
        )
    except TimeoutError as exc:
        _record_error_on_span(exc)
        raise HTTPException(status_code=504, detail="Analysis timed out") from None
    except Exception as exc:
        _record_error_on_span(exc)
        logger.exception("Improve analysis failed")
        raise HTTPException(status_code=502, detail="Analysis failed") from None


@app.post("/score")
async def score_content(request: ContentRequest) -> ScoreResult:
    analyzer: ContentAnalyzer = app.state.analyzer
    try:
        return await asyncio.wait_for(
            analyzer.score(request.content, request.content_type),
            timeout=settings.request_timeout,
        )
    except TimeoutError as exc:
        _record_error_on_span(exc)
        raise HTTPException(status_code=504, detail="Analysis timed out") from None
    except Exception as exc:
        _record_error_on_span(exc)
        logger.exception("Score analysis failed")
        raise HTTPException(status_code=502, detail="Analysis failed") from None
