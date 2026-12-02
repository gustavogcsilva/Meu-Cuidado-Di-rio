# Auditoria de Segurança, LGPD e QA — Meu Cuidado Diário

## Resumo das Correções Aplicadas

### Backend Python (`backend/app`)
1. **Proteção contra SSRF e Exfiltração em Webhooks (`alert_automator.py`, `main.py`):**
   - Validação estrita em `validate_webhook_url()`: exige `https://`, bloqueia `localhost`/`.local`/`.internal`, resolve DNS e rejeita qualquer IP não público (`is_global == False`, bloqueando `127.0.0.1`, `169.254.169.254`, redes privadas RFC 1918 e loopback IPv6).
   - `httpx.AsyncClient(follow_redirects=False)` e suporte a `ALLOWED_WEBHOOK_HOSTS`.
   - Logs de falha de webhook registram apenas o hostname (nunca query strings/tokens).
2. **Proteção de Endpoints com Estado (`main.py`, `config.py`):**
   - `/api/alerts/queue` e `/api/alerts/subscribe` protegidos por `Authorization: Bearer <API_AUTH_TOKEN>` (obrigatório quando `API_AUTH_TOKEN` está definido ou em `ENVIRONMENT=production`).
3. **Upload Seguro de Arquivos (`main.py`, `pharmacist_agent.py`):**
   - Leitura em chunks com teto rígido (`5 MB` imagens, `10 MB` PDF — HTTP `413`).
   - Validação de assinatura binária (magic bytes: JPEG, PNG, WebP, `%PDF-` — HTTP `415`).
   - Limite de páginas (`10`) e caracteres (`50.000`) na extração de PDF com `pypdf`.
4. **Segurança Clínica no OCR (`assistant_service.py`):**
   - Removido fallback perigoso que retornava `Clonazepam` (Tarja Preta) com 97% de confiança para imagens desconhecidas/ilegíveis. Agora retorna `identificado: false` e `confianca: 0.0` para acionar preenchimento manual.
5. **`.ics` RFC 5545 + Prevenção de CRLF Injection (`alert_automator.py`):**
   - Escape de `\`, `;`, `,` e quebras de linha (`_escape_ics_text`).
   - Inclusão de `X-WR-TIMEZONE:America/Recife`, `VTIMEZONE`, `DTSTART;TZID=America/Recife:...`, `DURATION:PT15M`.
   - Correção do bug de `RRULE`: `COUNT={duracaoDias}` em vez de `duracaoDias * len(horarios)`.
6. **Hardening Geral (`main.py`, `schemas.py`):**
   - Middleware de headers de segurança (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Permissions-Policy`, `Cache-Control: no-store` em `/api/*`).
   - Rate limiting por IP em janela deslizante para endpoints de OCR, farmácias e alertas.
   - OpenAPI (`/docs`, `/redoc`, `/openapi.json`) desabilitado em `ENVIRONMENT=production`.
   - CORS sem wildcards (`*`) em métodos/headers/origens.
   - Validação estrita de `PatientProfileContext`, `MedicationCreate.horarios` (`HH:MM`) e `q` (`max_length=120`).
   - Remoção do diretório legado duplicado `backend/services/`.

### Frontend React / TypeScript / PWA (`frontend/src`)
1. **Correção de DOM XSS no Mapa Leaflet (`PharmacyMiniMap.tsx`):**
   - Popup construído via DOM seguro (`document.createElement` + `textContent`) em vez de template string HTML.
   - Validação de protocolo `https://` em links externos (`PharmacyMiniMap.tsx` e `PharmacistChatModal.tsx`).
2. **Isolamento Multiperfil & LGPD (`App.tsx`, `storageRepository.ts`):**
   - Histórico de chat filtrado por `selectedProfileId` (`visibleChatHistory`).
   - `recordDoseTaken()` valida `med.profileId === profileId` e bloqueia decremento com estoque zerado.
   - Adicionado `clearAllLocalData()` no repositório para eliminação total de dados locais (LGPD Art. 18).
3. **`.ics` e OCR Offline (`api.ts`, `App.tsx`):**
   - Escape RFC 5545, `VTIMEZONE` (`America/Recife`), `DURATION` e `COUNT=duracaoDias` corrigidos no gerador offline.
   - Fallback offline de OCR retorna baixa confiança (`confianca: 0`) em vez de Clonazepam, abrindo o formulário manual.
4. **PWA & Higiene (`vite.config.ts`, `index.html`, `.gitignore`):**
   - `navigateFallbackDenylist: [/^\/api\//]` no Workbox.
   - `<meta name="referrer" content="strict-origin-when-cross-origin" />`.
   - `frontend/dev-dist/` adicionado ao `.gitignore`.

## Como Rodar os Testes

### Backend (`pytest`)
```powershell
cd backend
.\.venv\Scripts\pytest.exe -v
```

### Frontend (`Vitest`)
```powershell
cd frontend
npm test
npm run build
```
