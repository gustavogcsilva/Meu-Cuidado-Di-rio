from __future__ import annotations

import logging
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.schemas import MedicationCreate
from app.services.alert_automator import AlertAutomatorService

client = TestClient(app)


def _sample_med(**overrides) -> dict:
    base = {
        "profileId": 1,
        "perfilNome": "Mãe",
        "nome": "Dipirona",
        "dosagem": "500mg/ml",
        "unidade": "gotas",
        "quantidadePorDose": 15,
        "origemPrescricao": "emergencia",
        "condicaoTratamento": "Dor / Febre",
        "tipo": "temporario",
        "controlado": False,
        "tipoReceita": "simples",
        "intervaloHoras": 8,
        "horarios": ["08:00", "16:00", "23:00"],
        "duracaoDias": 5,
        "estoqueAtual": 20,
        "estoqueTotal": 200,
        "alertaEstoqueMinimo": 30,
        "dataInicio": "2026-12-02",
        "ativo": True,
    }
    base.update(overrides)
    return base


# --- TESTES FUNCIONAIS ---


def test_health_check_and_security_headers():
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("x-frame-options") == "DENY"
    assert resp.headers.get("cache-control") == "no-store"


def test_evaluate_alerts_multiprofile_and_low_stock():
    meds = [
        _sample_med(
            profileId=1,
            perfilNome="Mãe",
            nome="Donepezila",
            controlado=True,
            tipo="continuo",
            origemPrescricao="especializado",
            duracaoDias=None,
            estoqueAtual=5,
            alertaEstoqueMinimo=10,
            dataInicio="2026-08-01",
            horarios=["20:00"],
        ),
        _sample_med(
            profileId=2,
            perfilNome="Filho",
            nome="Dipirona",
            estoqueAtual=150,
            alertaEstoqueMinimo=30,
        ),
    ]
    resp = client.post(
        "/api/alerts/evaluate",
        json={"dataReferencia": "2026-12-02", "medicamentos": meds},
    )
    assert resp.status_code == 200
    data = resp.json()
    categorias_mae = {a["categoria"] for a in data["alertas"] if a["profileId"] == 1}
    categorias_filho = {a["categoria"] for a in data["alertas"] if a["profileId"] == 2}

    assert {"dose_horario", "estoque_baixo", "renovacao_receita", "reavaliacao_trimestral"}.issubset(
        categorias_mae
    )
    assert "estoque_baixo" not in categorias_filho
    assert "fim_tratamento_emergencia" in categorias_filho


def test_export_ics_rfc5545_timezone_and_rrule_count():
    resp = client.post(
        "/api/alerts/export-ics",
        json=[_sample_med(duracaoDias=5, horarios=["08:00", "16:00", "23:00"])],
    )
    assert resp.status_code == 200
    assert "text/calendar" in resp.headers["content-type"]
    body = resp.text
    assert body.startswith("BEGIN:VCALENDAR\r\n")
    assert body.endswith("\r\nEND:VCALENDAR")
    assert "TZID:America/Recife" in body
    assert "DTSTART;TZID=America/Recife:" in body
    assert "DURATION:PT15M" in body
    assert body.count("BEGIN:VEVENT") == 3
    assert "RRULE:FREQ=DAILY;COUNT=5\r\n" in body


def test_pharmacies_nearby_validation_and_fallback():
    bad = client.get("/api/pharmacies/nearby", params={"lat": 999, "lng": -34.87})
    assert bad.status_code == 422

    with patch("app.services.pharmacy_service.httpx.AsyncClient.post", side_effect=RuntimeError("timeout")):
        ok = client.get(
            "/api/pharmacies/nearby",
            params={"lat": -8.047562, "lng": -34.877002, "radius": 3000},
        )
    assert ok.status_code == 200
    payload = ok.json()
    assert len(payload["farmacias"]) >= 1
    distances = [f["distanciaMetros"] for f in payload["farmacias"]]
    assert distances == sorted(distances)


def test_ocr_unknown_image_returns_low_confidence_not_controlled_drug():
    resp = client.post(
        "/api/assistant/scan-box",
        files={"file": ("foto_borrada.jpg", b"\xff\xd8\xff\xe0\x00\x10JFIF_BORRADA", "image/jpeg")},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["identificado"] is False
    assert data["confianca"] == 0.0
    assert data["controlado"] is False
    assert data["nome"] == ""


# --- TESTES DE SEGURANÇA ---


def test_ics_crlf_injection_prevented():
    malicious_med = _sample_med(
        perfilNome="Maria\r\nBEGIN:VALARM\r\nACTION:DISPLAY\r\nDESCRIPTION:INJECTED\r\nEND:VALARM",
        nome="Dipirona;FAKE=1",
    )
    resp = client.post("/api/alerts/export-ics", json=[malicious_med])
    assert resp.status_code == 200
    assert "\r\nBEGIN:VALARM" not in resp.text
    assert "\r\nACTION:DISPLAY" not in resp.text
    assert "Dipirona\\;FAKE=1" in resp.text


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://127.0.0.1:8000/api/health",
        "http://localhost:8000/internal",
        "http://169.254.169.254/latest/meta-data/",
        "https://10.0.0.1/admin",
        "file:///etc/passwd",
    ],
)
def test_ssrf_webhook_blocked(blocked_url: str):
    with patch("app.services.alert_automator.httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
        resp = client.post(
            "/api/alerts/evaluate",
            json={"medicamentos": [_sample_med()], "webhookUrl": blocked_url},
        )
        assert resp.status_code == 422
        mock_post.assert_not_called()


def test_upload_rejects_oversized_and_spoofed_files():
    oversized = b"\xff\xd8\xff" + (b"A" * (6 * 1024 * 1024))
    resp_big = client.post(
        "/api/pharmacist/consult",
        files={"file": ("receita.jpg", oversized, "image/jpeg")},
    )
    assert resp_big.status_code == 413

    spoofed_pdf = b"MZ\x90\x00NOT_A_REAL_PDF_EXECUTABLE"
    resp_fake = client.post(
        "/api/pharmacist/consult",
        files={"file": ("receita.pdf", spoofed_pdf, "application/pdf")},
    )
    assert resp_fake.status_code == 415


def test_webhook_logs_do_not_leak_query_tokens(caplog):
    import asyncio

    svc = AlertAutomatorService()
    secret_url = "https://hooks.exemplo.com/notify?token=SUPER_SECRET_TOKEN_123"
    med = MedicationCreate(**_sample_med())
    res = svc.evaluate_medications([med], reference_date=date(2026, 12, 2))

    with caplog.at_level(logging.WARNING):
        with patch("app.services.alert_automator.httpx.AsyncClient.post", side_effect=RuntimeError("conn error")):
            asyncio.run(svc.dispatch_webhook(res.alertas, webhook_url=secret_url))

    assert "SUPER_SECRET_TOKEN_123" not in caplog.text
