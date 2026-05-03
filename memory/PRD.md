# AHCCT NGO Portal - PRD

## Original Problem Statement
Build a beautiful full-stack website for "Adopt Helpless Children Charitable Trust" — an Indian NGO working on child education, healthcare, women empowerment, environment, spirituality, and social causes. Must include tricolour scrolling header (with Reg No, NGO DARPAN, PAN, 80G, 12A, CSR, E-anudan, SBI bank details), top bar (phone/email/social/login/register), main nav, donation flow (purpose → amount → payment), AI chatbot, admin panel, bulk WhatsApp messaging, email, payment gateways (PhonePe + Razorpay). Later asks: **Auto-generate Donation Receipt**, **Gallery (photo + video)**, **Documents Live View**.

## Architecture
- **Backend**: FastAPI + MongoDB (Motor) — single `server.py`, all routes prefixed `/api`
- **Frontend**: React 19 + React Router 7 + Tailwind + shadcn/ui + sonner (toasts)
- **AI**: Claude Sonnet 4.5 via `emergentintegrations` + `EMERGENT_LLM_KEY`
- **Storage**: Emergent Object Storage (photos, PDF documents) via EMERGENT_LLM_KEY
- **PDF**: `reportlab` for 80G donation receipts
- **Auth**: JWT (bcrypt) + mocked Google social (Emergent Google Auth ready to plug in)

## User Personas
1. **Donor** — discovers AHCCT, reads programs, donates once/monthly, downloads 80G receipt, chats with Aasha AI, views gallery & public documents.
2. **Volunteer/Career applicant** — applies to 8 roles (Teacher, Doctor, Nurse, etc.).
3. **Corporate (CSR)** — requests partnership via form.
4. **Admin** — logs in, sees overview/dashboard, manages donations/contacts/careers/csr/newsletter, sends bulk WhatsApp/email (MOCKED), uploads gallery photos + documents + YouTube videos.

## Core Requirements (Static)
- Tricolour scrolling header (saffron/white-with-scroll/green)
- Top bar + main nav + footer with all Reg details
- Donation: 6 purposes × 4 preset amounts + custom × 3 payment methods
- 80G receipt auto-generated as PDF with receipt number AHCCT/YYYY/NNNNN
- Admin dashboard with 8 tabs
- AI chatbot floating widget
- Gallery (photos + YouTube videos) + Documents live-view
- All data-testids present

## Implemented (as of 2026-04-30)
- ✅ Auth (JWT register/login + Google mock + Accountant role)
- ✅ Donation 3-step flow with PAN field, AI thank-you via Claude, PDF receipt download
- ✅ **Razorpay LIVE wired** (real orders, all methods enabled: UPI/Card/Netbanking/Wallet/EMI/PayLater)
- ✅ PhonePe v2 OAuth wired (awaiting corrected client_secret from user)
- ✅ Razorpay webhook handler (payment.authorized / payment.captured / payment.failed)
- ✅ Auto-capture mode + manual capture/refund admin endpoints
- ✅ Contact / Career / CSR / Newsletter forms
- ✅ AI Chatbot (Aasha) with Claude Sonnet 4.5
- ✅ Admin dashboard: 8 tabs (Donations, Contacts, Careers, CSR, Newsletter, Bulk Message, Gallery, Documents)
- ✅ Bulk messaging (MOCKED Twilio / Meta / Resend) with history log
- ✅ PDF 80G receipt generation with tricolour strip & NGO details
- ✅ Gallery (photos + YouTube videos) public + admin upload
- ✅ Documents live-view PDF page + admin upload
- ✅ Emergent Object Storage integration (real)
- ✅ **Accounting ERP**: 32-account COA, vouchers (Receipt/Payment/Contra/Journal), Trial Balance, Income & Expenditure, Balance Sheet, 80G Summary — Indian FY (Apr-Mar)
- ✅ Spiritual page removed
- ✅ Tricolour header, top bar, main nav, footer
- ✅ All ~60 backend tests + full frontend E2E pass

## MOCKED Integrations (activate by adding real keys to /app/backend/.env)
- **Razorpay**: RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET
- **PhonePe**: PHONEPE_MERCHANT_ID, PHONEPE_SALT_KEY, PHONEPE_SALT_INDEX
- **Resend**: RESEND_API_KEY
- **Twilio WhatsApp**: TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_WHATSAPP_FROM
- **Meta WhatsApp Cloud**: WHATSAPP_ACCESS_TOKEN, WHATSAPP_PHONE_NUMBER_ID

## Backlog (Prioritised)
### P0 (block real launch)
- Wire real Razorpay order.create + signature verify
- Wire real PhonePe initiate + callback verification
- Wire real Resend email for receipts & campaigns
- Wire real Twilio / Meta WhatsApp for bulk

### P1
- Harden Google social login (verify Google ID token)
- Atomic receipt number counter (currently race-prone)
- Streaming response for large file download
- Recurring (monthly) donations via Razorpay subscriptions
- Rate-limit + CAPTCHA on public forms
- Email verification on register, password reset

### P2
- Donor dashboard (my donations, receipts history)
- CMS for program pages
- Volunteer shift scheduling
- Annual report autogen
- Multilingual (Hindi + English)

## Test Credentials
Admin: `admin@adopthelplesschildren.com` / `AHCCT@Admin2026` (seeded on startup).

## Next Tasks
1. Provide real API keys to activate Razorpay, PhonePe, Resend, Twilio, Meta
2. Upload initial set of gallery photos + compliance PDFs via admin
3. Optional: wire donor dashboard & recurring donations
