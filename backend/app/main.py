from __future__ import annotations

import hmac
import json
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.schemas import (
    BoxScanResponse,
    ChatMedicationContext,
    ChatRequest,
    ChatResponse,
    EvaluateAlertsRequest,
    EvaluateAlertsResponse,
    HealthResponse,
    MedicationCreate,
    MedicationMiniReportRequest,
    MedicationMiniReportResponse,
    NearbyPharmaciesResponse,
    PatientProfileContext,
    PharmacistConsultResponse,
    PushWebhookSubscriptionRequest,
    SchedulerStatusResponse,
)
from app.services.alert_automator import alert_automator, validate_webhook_url
from app.services.assistant_service import (
    answer_bula_chat,
    generate_medication_mini_report,
    scan_medication_box,
)
from app.services.pharmacist_agent import consult_pharmacist_agent
from app.services.pharmacy_service import (
    find_nearby_pharmacies,
    search_pharmacies_by_location_query,
)

settings = get_settings()

# Limites de rate limiting por IP (requisições por minuto)
_RATE_LIMIT_BUCKETS: dict[str, deque[float]] = defaultdict(deque)
_RATE_LIMIT_RULES: list[tuple[str, int]] = [
    ("/api/assistant/scan-box", 20),
    ("/api/pharmacist/consult", 20),
    ("/api/pharmacies/", 60),
    ("/api/alerts/", 60),
]

ALLOWED_IMAGE_MIME_TYPES = {"image/jpeg", "image/jpg", "image/png", "image/webp"}
ALLOWED_PDF_MIME_TYPES = {"application/pdf"}


def _detect_magic_mime(data: bytes) -> str | None:
    """Detecta o formato real do arquivo pelos magic bytes (previne spoofing de extensão/Content-Type)."""
    if len(data) < 4:
        return None
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


async def _read_and_validate_upload(
    upload: UploadFile,
    *,
    allow_pdf: bool,
) -> tuple[bytes, str, str]:
    """Lê upload em chunks respeitando teto de tamanho e valida assinatura binária (magic bytes)."""
    declared_mime = (upload.content_type or "").split(";")[0].strip().lower()
    filename = (upload.filename or "").strip()
    is_pdf_candidate = allow_pdf and (
        declared_mime in ALLOWED_PDF_MIME_TYPES or filename.lower().endswith(".pdf")
    )
    max_bytes = settings.max_pdf_upload_bytes if is_pdf_candidate else settings.max_image_upload_bytes

    chunks: list[bytes] = []
    total_size = 0
    chunk_size = 64 * 1024
    while True:
        chunk = await upload.read(chunk_size)
        if not chunk:
            break
        total_size += len(chunk)
        if total_size > max_bytes:
            limit_mb = max_bytes // (1024 * 1024)
            raise HTTPException(
                status_code=413,
                detail=f"Arquivo excede o limite máximo permitido ({limit_mb} MB).",
            )
        chunks.append(chunk)

    data = b"".join(chunks)
    if not data:
        raise HTTPException(status_code=400, detail="Arquivo enviado está vazio.")

    detected_mime = _detect_magic_mime(data)
    allowed_mimes = ALLOWED_IMAGE_MIME_TYPES | (ALLOWED_PDF_MIME_TYPES if allow_pdf else set())
    if detected_mime not in allowed_mimes:
        raise HTTPException(
            status_code=415,
            detail="Formato de arquivo não suportado ou assinatura binária inválida. Envie JPEG, PNG, WebP"
            + (" ou PDF." if allow_pdf else "."),
        )

    return data, filename, detected_mime


def _require_alerts_auth(authorization: str | None = Header(default=None)) -> None:
    """Protege endpoints com estado/assinaturas quando API_AUTH_TOKEN está configurado ou em produção."""
    expected = settings.api_auth_token
    if not expected:
        if settings.environment.lower() == "production":
            raise HTTPException(
                status_code=503,
                detail="API_AUTH_TOKEN não configurado em produção para endpoints protegidos.",
            )
        return

    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Autenticação Bearer obrigatória.")
    token = authorization.removeprefix("Bearer ").strip()
    if not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=403, detail="Token de autenticação inválido.")


@asynccontextmanager
async def lifespan(_: FastAPI):
    alert_automator.start()
    try:
        yield
    finally:
        alert_automator.shutdown()


is_prod = settings.environment.lower() == "production"

app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description=(
        "API do Meu Cuidado Diário — Suporte Multi-Perfil (Conta Família / Dependentes), "
        "Regras Clínicas de Prescrição, Scanner Multimodal de Caixa, Mini-Mapa de Farmácias (Overpass/Leaflet) "
        "e Motor de Alertas APScheduler."
    ),
    docs_url=None if is_prod else "/docs",
    redoc_url=None if is_prod else "/redoc",
    openapi_url=None if is_prod else "/openapi.json",
    lifespan=lifespan,
)

safe_cors_origins = [origin for origin in settings.cors_origins if origin.strip() != "*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=safe_cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-API-Key"],
)


@app.middleware("http")
async def security_headers_and_rate_limit(request: Request, call_next):
    path = request.url.path
    # Rate limiting simples em janela deslizante de 60s
    if settings.environment.lower() != "test":
        for prefix, limit in _RATE_LIMIT_RULES:
            if path.startswith(prefix):
                client_ip = request.client.host if request.client else "unknown"
                bucket_key = f"{client_ip}:{prefix}"
                now = time.monotonic()
                bucket = _RATE_LIMIT_BUCKETS[bucket_key]
                while bucket and now - bucket[0] > 60.0:
                    bucket.popleft()
                if len(bucket) >= limit:
                    return JSONResponse(
                        status_code=429,
                        content={"detail": "Limite de requisições excedido. Tente novamente em instantes."},
                    )
                bucket.append(now)
                break

    response: Response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(self), camera=(self), microphone=()"
    if path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/health", response_model=HealthResponse, tags=["health"])
def health_check() -> HealthResponse:
    return HealthResponse(
        status="ok",
        app=settings.app_name,
        version=settings.app_version,
        timestamp=datetime.now(timezone.utc),
    )


@app.post(
    "/api/assistant/scan-box",
    response_model=BoxScanResponse,
    tags=["assistant"],
    summary="Scanner Multimodal de Caixa de Medicamento com Contexto do Perfil",
)
async def assistant_scan_box(
    request: Request,
    file: UploadFile | None = File(default=None),
    hint: str = Form(default=""),
    outrosMedicamentos: str = Form(default=""),
    perfil: str = Form(default=""),
) -> BoxScanResponse:
    image_bytes = b""
    filename = ""
    mime_type = "image/jpeg"
    outros_list: list[str] = []
    perfil_ctx: PatientProfileContext | None = None

    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Payload JSON inválido.") from exc
        hint = str(body.get("hint") or body.get("nome") or hint)
        raw_outros = body.get("outrosMedicamentos") or []
        if isinstance(raw_outros, list):
            outros_list = [str(x) for x in raw_outros]
        elif isinstance(raw_outros, str) and raw_outros.strip():
            outros_list = [x.strip() for x in raw_outros.split(",") if x.strip()]
        if body.get("perfil"):
            perfil_ctx = PatientProfileContext.model_validate(body["perfil"])
    else:
        if file is not None:
            image_bytes, filename, mime_type = await _read_and_validate_upload(
                file, allow_pdf=False
            )

        if outrosMedicamentos.strip():
            try:
                parsed = json.loads(outrosMedicamentos)
                if isinstance(parsed, list):
                    outros_list = [str(x) for x in parsed]
                else:
                    outros_list = [x.strip() for x in outrosMedicamentos.split(",") if x.strip()]
            except Exception:
                outros_list = [x.strip() for x in outrosMedicamentos.split(",") if x.strip()]

        if perfil.strip():
            try:
                perfil_ctx = PatientProfileContext.model_validate(json.loads(perfil))
            except Exception as exc:
                raise HTTPException(status_code=422, detail="Campo 'perfil' inválido.") from exc

    return await scan_medication_box(
        filename=filename,
        hint_text=hint,
        image_bytes=image_bytes,
        mime_type=mime_type,
        outros_medicamentos=outros_list,
        perfil=perfil_ctx,
    )


@app.post(
    "/api/assistant/medication-report",
    response_model=MedicationMiniReportResponse,
    tags=["assistant"],
    summary="Gera Mini-Relatório Inteligente com Contexto do Perfil, Condição Clínica e Origem da Prescrição",
)
async def assistant_medication_report(
    payload: MedicationMiniReportRequest,
) -> MedicationMiniReportResponse:
    return await generate_medication_mini_report(payload)


@app.post(
    "/api/assistant/chat",
    response_model=ChatResponse,
    tags=["assistant"],
    summary="Chat Assistente de Bula contextualizado com idade, peso, parentesco e condição clínica do perfil",
)
async def assistant_bula_chat(payload: ChatRequest) -> ChatResponse:
    return await answer_bula_chat(payload)


@app.post(
    "/api/pharmacist/consult",
    response_model=PharmacistConsultResponse,
    tags=["pharmacist"],
    summary="Agente Virtual 'Meu Farmacêutico' (Chat Multimodal, Foto, Anexo de PDF e Onde Comprar)",
)
async def pharmacist_consult(
    request: Request,
    pergunta: str = Form(default=""),
    file: UploadFile | None = File(default=None),
    perfil: str = Form(default=""),
    medicamentosCadastrados: str = Form(default=""),
    lat: float | None = Form(default=None),
    lng: float | None = Form(default=None),
) -> PharmacistConsultResponse:
    file_bytes = b""
    filename = ""
    mime_type = ""
    perfil_ctx: PatientProfileContext | None = None
    meds_list: list[ChatMedicationContext] = []

    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Payload JSON inválido.") from exc
        pergunta = str(body.get("pergunta") or pergunta)
        if body.get("perfil"):
            perfil_ctx = PatientProfileContext.model_validate(body["perfil"])
        raw_meds = body.get("medicamentosCadastrados") or []
        for item in raw_meds:
            meds_list.append(ChatMedicationContext.model_validate(item))
        lat = body.get("lat", lat)
        lng = body.get("lng", lng)
    else:
        if file is not None:
            file_bytes, filename, mime_type = await _read_and_validate_upload(
                file, allow_pdf=True
            )

        if perfil.strip():
            try:
                perfil_ctx = PatientProfileContext.model_validate(json.loads(perfil))
            except Exception as exc:
                raise HTTPException(status_code=422, detail="Campo 'perfil' inválido.") from exc

        if medicamentosCadastrados.strip():
            try:
                parsed = json.loads(medicamentosCadastrados)
                if isinstance(parsed, list):
                    for item in parsed:
                        meds_list.append(ChatMedicationContext.model_validate(item))
            except Exception as exc:
                raise HTTPException(
                    status_code=422, detail="Campo 'medicamentosCadastrados' inválido."
                ) from exc

    return await consult_pharmacist_agent(
        pergunta=pergunta,
        file_bytes=file_bytes,
        filename=filename,
        mime_type=mime_type,
        perfil=perfil_ctx,
        medicamentos_cadastrados=meds_list,
        lat=lat,
        lng=lng,
    )


@app.get(
    "/api/pharmacies/nearby",
    response_model=NearbyPharmaciesResponse,
    tags=["pharmacies"],
    summary="Busca farmácias e drogarias próximas num raio de 3 km via Overpass API (OpenStreetMap)",
)
async def get_nearby_pharmacies(
    lat: float = Query(..., ge=-90.0, le=90.0, description="Latitude do usuário (GPS)"),
    lng: float = Query(..., ge=-180.0, le=180.0, description="Longitude do usuário (GPS)"),
    radius: int = Query(
        default=3000, ge=500, le=15000, description="Raio de busca em metros (padrão 3000m)"
    ),
) -> NearbyPharmaciesResponse:
    return await find_nearby_pharmacies(lat=lat, lng=lng, radius_meters=radius)


@app.get(
    "/api/pharmacies/search-location",
    response_model=NearbyPharmaciesResponse,
    tags=["pharmacies"],
    summary="Busca farmácias por bairro ou cidade quando a permissão de GPS é negada",
)
async def get_pharmacies_by_location_query(
    q: str = Query(..., min_length=2, max_length=120, description="Nome do bairro ou cidade"),
    radius: int = Query(default=3000, ge=500, le=15000),
) -> NearbyPharmaciesResponse:
    return await search_pharmacies_by_location_query(query=q, radius_meters=radius)


@app.post(
    "/api/alerts/evaluate",
    response_model=EvaluateAlertsResponse,
    tags=["alerts"],
    summary="Consolida alertas Multi-Perfil (doses, estoque baixo, receita, emergência e 90 dias)",
)
async def evaluate_alerts(payload: EvaluateAlertsRequest) -> EvaluateAlertsResponse:
    validated_webhook: str | None = None
    if payload.webhookUrl:
        try:
            validated_webhook = validate_webhook_url(payload.webhookUrl)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    result = alert_automator.evaluate_medications(
        medications=payload.medicamentos,
        reference_date=payload.dataReferencia,
    )
    if validated_webhook:
        await alert_automator.dispatch_webhook(result.alertas, webhook_url=validated_webhook)
    return result


@app.get(
    "/api/alerts/queue",
    response_model=SchedulerStatusResponse,
    tags=["alerts"],
    summary="Status do motor APScheduler e fila consolidada de alertas",
    dependencies=[Depends(_require_alerts_auth)],
)
def get_alert_queue() -> SchedulerStatusResponse:
    return alert_automator.get_status()


@app.post(
    "/api/alerts/subscribe",
    tags=["alerts"],
    summary="Registra inscrição de Web Push ou Webhook para envio automatizado de alertas",
    dependencies=[Depends(_require_alerts_auth)],
)
def subscribe_alerts(payload: PushWebhookSubscriptionRequest) -> dict[str, int | str]:
    try:
        total = alert_automator.register_subscription(payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"status": "registered", "totalSubscriptions": total}


@app.post(
    "/api/alerts/export-ics",
    tags=["alerts"],
    summary="Exporta arquivo .ics com lembretes prefixados por [Perfil] e marco de 90 dias",
)
def export_ics_calendar(medications: list[MedicationCreate]) -> Response:
    ics_content = alert_automator.generate_ics_calendar(medications)
    return Response(
        content=ics_content,
        media_type="text/calendar; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="meu-cuidado-diario.ics"',
        },
    )
