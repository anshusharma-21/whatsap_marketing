# HB Stress Free Retire – WhatsApp Campaign & AI Assistant (PRD v2.1)

Production FastAPI + PostgreSQL + Google Gemini + Meta WhatsApp Cloud API system for **HB Stress Free Retire** (Sachin Pereira, IRDAI: `MBHMAN01187319`).

## Features
- **Module A – Outbound Campaigns**: `.xlsx`/`.csv` import, `91...` phone normalization, deduplication, 100-contact batching (`batch_1`, `batch_2`, ...), daily send cap (`100` Week 1 / max `250`), Day 1 (`health_unlimited_v1`) + Day 2 Nudge (`health_unlimited_nudge_v1`) strictly to non-responders, and one-click Meta template submission.
- **Module B – Conversational AI Assistant**: Meta Cloud API webhook (`/webhook`), code-level `STOP` opt-out blocking, 15–20 turn persistent `chatlog` memory, exact 9-question flow in order, dynamic `you/your` vs `anyone`, 1-time medical disclosure reminder, mid-flow FAQ support grounded strictly in the 2 KB files (`knowledge_base/`), ReAssure 1.0/2.0 & non-recommendation guardrails, Step 3 summary + 5% discount hand-off, and LLM error fallback.
- **Module C – CRM & Admin Dashboard**: Password-protected Operator Dashboard, exact 15-column `.xlsx`/`.csv` export, and an in-browser **WhatsApp QA Simulator** for testing before Meta credentials are connected.

## Local Development
```powershell
copy .env.example .env
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 8000
```
Open `http://127.0.0.1:8000`.

## Running QA Tests
```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

## Render Deployment
1. Connect your GitHub repository to Render (`render.yaml` Blueprint is included).
2. Add Environment Variables on Render when ready:
   - `GEMINI_API_KEY`
   - `ADVISOR_HANDOFF_NUMBER` (keep `[Advisor Hand-Off Number]` until confirmed by Sachin)
   - `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_WABA_ID`, `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_APP_SECRET`
3. In Meta Developer Portal → WhatsApp → Configuration:
   - Callback URL: `https://<your-render-service>.onrender.com/webhook`
   - Verify Token: value of `WHATSAPP_VERIFY_TOKEN`
