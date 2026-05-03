from fastapi import FastAPI, APIRouter, HTTPException, Depends, UploadFile, File, Form, Header, Query, Request
from fastapi.responses import Response, StreamingResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
import os, logging, uuid, io, requests, hmac, hashlib, time
from pathlib import Path
from pydantic import BaseModel, Field, EmailStr
from typing import List, Optional, Literal
from datetime import datetime, timezone, timedelta
import bcrypt
import jwt as pyjwt
import razorpay

from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.units import mm
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_CENTER, TA_LEFT
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
from reportlab.pdfgen import canvas

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

MONGO_URL = os.environ['MONGO_URL']
DB_NAME = os.environ['DB_NAME']
JWT_SECRET = os.environ['JWT_SECRET']
JWT_ALG = os.environ['JWT_ALGORITHM']
JWT_EXPIRE_MINUTES = int(os.environ['JWT_EXPIRE_MINUTES'])
EMERGENT_LLM_KEY = os.environ.get('EMERGENT_LLM_KEY', '')
ADMIN_EMAIL = os.environ['ADMIN_EMAIL']
ADMIN_PASSWORD = os.environ['ADMIN_PASSWORD']
RAZORPAY_KEY_ID = os.environ.get('RAZORPAY_KEY_ID', '')
RAZORPAY_KEY_SECRET = os.environ.get('RAZORPAY_KEY_SECRET', '')
RAZORPAY_WEBHOOK_SECRET = os.environ.get('RAZORPAY_WEBHOOK_SECRET', '')

PHONEPE_CLIENT_ID = os.environ.get('PHONEPE_CLIENT_ID', '')
PHONEPE_CLIENT_SECRET = os.environ.get('PHONEPE_CLIENT_SECRET', '')
PHONEPE_CLIENT_VERSION = os.environ.get('PHONEPE_CLIENT_VERSION', '1')
PHONEPE_ENV = os.environ.get('PHONEPE_ENV', 'PRODUCTION').upper()
FRONTEND_URL = os.environ.get('FRONTEND_URL', '')

if PHONEPE_ENV == 'PRODUCTION':
    PHONEPE_AUTH_URL = 'https://api.phonepe.com/apis/identity-manager/v1/oauth/token'
    PHONEPE_BASE = 'https://api.phonepe.com/apis/pg'
else:
    PHONEPE_AUTH_URL = 'https://api-preprod.phonepe.com/apis/pg-sandbox/v1/oauth/token'
    PHONEPE_BASE = 'https://api-preprod.phonepe.com/apis/pg-sandbox'

razorpay_client = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET)) if RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET else None

STORAGE_URL = "https://integrations.emergentagent.com/objstore/api/v1/storage"
APP_NAME = "ahcct-ngo"

client = AsyncIOMotorClient(MONGO_URL)
db = client[DB_NAME]

app = FastAPI(title="AHCCT NGO API")
api_router = APIRouter(prefix="/api")
security = HTTPBearer(auto_error=False)

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

storage_key_cache: Optional[str] = None

# ---------- Helpers ----------
def now_iso() -> str: return datetime.now(timezone.utc).isoformat()
def hash_password(pw: str) -> str: return bcrypt.hashpw(pw.encode(), bcrypt.gensalt()).decode()
def verify_password(pw: str, hashed: str) -> bool:
    try: return bcrypt.checkpw(pw.encode(), hashed.encode())
    except Exception: return False

def create_token(payload: dict) -> str:
    data = payload.copy()
    data['exp'] = datetime.now(timezone.utc) + timedelta(minutes=JWT_EXPIRE_MINUTES)
    return pyjwt.encode(data, JWT_SECRET, algorithm=JWT_ALG)

def decode_token(token: str) -> dict: return pyjwt.decode(token, JWT_SECRET, algorithms=[JWT_ALG])

async def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security)):
    if not credentials: raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        payload = decode_token(credentials.credentials)
        user = await db.users.find_one({"id": payload['sub']}, {"_id": 0, "password_hash": 0})
        if not user: raise HTTPException(status_code=401, detail="User not found")
        return user
    except pyjwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Invalid token")

async def require_admin(user=Depends(get_current_user)):
    if user.get('role') != 'admin': raise HTTPException(status_code=403, detail="Admin access required")
    return user

# ---------- Storage ----------
def init_storage() -> Optional[str]:
    global storage_key_cache
    if storage_key_cache: return storage_key_cache
    try:
        resp = requests.post(f"{STORAGE_URL}/init", json={"emergent_key": EMERGENT_LLM_KEY}, timeout=20)
        resp.raise_for_status()
        storage_key_cache = resp.json()["storage_key"]
        logger.info("Storage initialized")
        return storage_key_cache
    except Exception as e:
        logger.warning(f"Storage init failed: {e}")
        return None

def put_object(path: str, data: bytes, content_type: str) -> dict:
    key = init_storage()
    if not key: raise HTTPException(status_code=503, detail="Storage unavailable")
    resp = requests.put(f"{STORAGE_URL}/objects/{path}",
        headers={"X-Storage-Key": key, "Content-Type": content_type}, data=data, timeout=120)
    resp.raise_for_status()
    return resp.json()

def get_object(path: str):
    key = init_storage()
    if not key: raise HTTPException(status_code=503, detail="Storage unavailable")
    resp = requests.get(f"{STORAGE_URL}/objects/{path}", headers={"X-Storage-Key": key}, timeout=60)
    resp.raise_for_status()
    return resp.content, resp.headers.get("Content-Type", "application/octet-stream")

# ---------- PhonePe v2 OAuth ----------
_phonepe_token: dict = {"access_token": None, "expires_at": 0}

def phonepe_token() -> str:
    """Fetch/refresh PhonePe OAuth token. Cached until ~60s before expiry."""
    now = int(time.time())
    if _phonepe_token["access_token"] and _phonepe_token["expires_at"] - 60 > now:
        return _phonepe_token["access_token"]
    if not PHONEPE_CLIENT_ID or not PHONEPE_CLIENT_SECRET:
        raise HTTPException(status_code=503, detail="PhonePe not configured")
    resp = requests.post(
        PHONEPE_AUTH_URL,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "client_id": PHONEPE_CLIENT_ID,
            "client_secret": PHONEPE_CLIENT_SECRET,
            "client_version": PHONEPE_CLIENT_VERSION,
            "grant_type": "client_credentials",
        },
        timeout=20,
    )
    if resp.status_code != 200:
        logger.error(f"PhonePe auth failed: {resp.status_code} {resp.text}")
        raise HTTPException(status_code=502, detail=f"PhonePe auth failed: {resp.text[:200]}")
    data = resp.json()
    _phonepe_token["access_token"] = data["access_token"]
    _phonepe_token["expires_at"] = int(data.get("expires_at", now + 3300))
    return _phonepe_token["access_token"]

def phonepe_pay(merchant_order_id: str, amount_paise: int, redirect_url: str) -> dict:
    token = phonepe_token()
    body = {
        "merchantOrderId": merchant_order_id,
        "amount": amount_paise,
        "expireAfter": 1200,
        "paymentFlow": {
            "type": "PG_CHECKOUT",
            "merchantUrls": {"redirectUrl": redirect_url},
        },
    }
    resp = requests.post(
        f"{PHONEPE_BASE}/checkout/v2/pay",
        headers={"Content-Type": "application/json", "Authorization": f"O-Bearer {token}"},
        json=body, timeout=30,
    )
    if resp.status_code >= 300:
        logger.error(f"PhonePe pay failed: {resp.status_code} {resp.text}")
        raise HTTPException(status_code=502, detail=f"PhonePe pay failed: {resp.text[:200]}")
    return resp.json()

def phonepe_status(merchant_order_id: str) -> dict:
    token = phonepe_token()
    resp = requests.get(
        f"{PHONEPE_BASE}/checkout/v2/order/{merchant_order_id}/status",
        headers={"Authorization": f"O-Bearer {token}"},
        timeout=20,
    )
    if resp.status_code >= 300:
        logger.error(f"PhonePe status failed: {resp.status_code} {resp.text}")
        raise HTTPException(status_code=502, detail=f"PhonePe status failed: {resp.text[:200]}")
    return resp.json()


# ---------- Models ----------
class RegisterIn(BaseModel):
    name: str; email: EmailStr; password: str; phone: Optional[str] = None
class LoginIn(BaseModel):
    email: EmailStr; password: str
class GoogleLoginIn(BaseModel):
    email: EmailStr; name: str; picture: Optional[str] = None

class DonationCreate(BaseModel):
    purpose: Literal["Education", "Healthcare", "Environment", "Women Empowerment", "Nutrition", "Disability Support"]
    amount: int = Field(ge=1)
    donor_name: str
    donor_email: EmailStr
    donor_phone: Optional[str] = None
    payment_method: Literal["razorpay", "phonepe", "upi", "bank_transfer", "card"]
    message: Optional[str] = None
    pan: Optional[str] = None
    address: Optional[str] = None

class DonationVerify(BaseModel):
    donation_id: str; gateway_payment_id: str; gateway_signature: Optional[str] = None

class ContactIn(BaseModel):
    name: str; email: EmailStr; phone: Optional[str] = None; subject: str; message: str
class CareerIn(BaseModel):
    name: str; email: EmailStr; phone: str; role: str; experience_years: int = 0; cover_letter: Optional[str] = None
class CSRInquiryIn(BaseModel):
    company_name: str; contact_person: str; email: EmailStr; phone: str; program_interest: str; message: Optional[str] = None
class NewsletterIn(BaseModel):
    email: EmailStr
class ChatIn(BaseModel):
    session_id: str; message: str
class BulkMessageIn(BaseModel):
    channel: Literal["twilio_whatsapp", "meta_whatsapp", "email"]
    recipients: List[str]
    subject: Optional[str] = None
    message: str

class VideoIn(BaseModel):
    title: str
    youtube_url: str
    thumbnail_url: Optional[str] = None
    description: Optional[str] = None

# ---------- Startup ----------
@app.on_event("startup")
async def startup():
    existing = await db.users.find_one({"email": ADMIN_EMAIL})
    if not existing:
        admin = {"id": str(uuid.uuid4()), "name": "AHCCT Admin", "email": ADMIN_EMAIL,
                "password_hash": hash_password(ADMIN_PASSWORD), "phone": None,
                "role": "admin", "provider": "local", "created_at": now_iso()}
        await db.users.insert_one(admin)
        logger.info(f"Seeded admin: {ADMIN_EMAIL}")
    init_storage()

# ---------- Routes ----------
@api_router.get("/")
async def root(): return {"message": "AHCCT NGO API", "status": "ok"}

@api_router.get("/health")
async def health(): return {"status": "healthy", "time": now_iso()}

# --- AUTH ---
@api_router.post("/auth/register")
async def register(body: RegisterIn):
    if await db.users.find_one({"email": body.email}):
        raise HTTPException(status_code=400, detail="Email already registered")
    user = {"id": str(uuid.uuid4()), "name": body.name, "email": body.email, "phone": body.phone,
            "password_hash": hash_password(body.password), "role": "user",
            "provider": "local", "created_at": now_iso()}
    await db.users.insert_one(user)
    token = create_token({"sub": user['id'], "email": user['email'], "role": user['role']})
    return {"token": token, "user": {"id": user['id'], "name": user['name'], "email": user['email'], "role": user['role']}}

@api_router.post("/auth/login")
async def login(body: LoginIn):
    user = await db.users.find_one({"email": body.email})
    if not user or not verify_password(body.password, user.get('password_hash', '')):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    token = create_token({"sub": user['id'], "email": user['email'], "role": user['role']})
    return {"token": token, "user": {"id": user['id'], "name": user['name'], "email": user['email'], "role": user['role']}}

@api_router.post("/auth/google")
async def google_login(body: GoogleLoginIn):
    user = await db.users.find_one({"email": body.email})
    if not user:
        user = {"id": str(uuid.uuid4()), "name": body.name, "email": body.email, "picture": body.picture,
                "password_hash": "", "role": "user", "provider": "google", "created_at": now_iso()}
        await db.users.insert_one(user)
    token = create_token({"sub": user['id'], "email": user['email'], "role": user['role']})
    return {"token": token, "user": {"id": user['id'], "name": user['name'], "email": user['email'], "role": user['role']}}

@api_router.get("/auth/me")
async def me(user=Depends(get_current_user)): return user

# --- DONATIONS ---
@api_router.post("/donations/create")
async def create_donation(body: DonationCreate):
    donation_id = str(uuid.uuid4())
    receipt_tag = f"AHCCT_{uuid.uuid4().hex[:12]}"  # Razorpay receipt ≤40 chars
    doc = {"id": donation_id, "order_id": None, **body.model_dump(),
           "status": "pending", "gateway": body.payment_method, "created_at": now_iso()}
    await db.donations.insert_one(doc)

    gateway_payload = {"donation_id": donation_id, "amount_paise": body.amount * 100, "currency": "INR"}

    try:
        if body.payment_method == "razorpay":
            if not razorpay_client:
                raise HTTPException(status_code=503, detail="Razorpay not configured")
            rp_order = razorpay_client.order.create({
                "amount": body.amount * 100, "currency": "INR",
                "receipt": receipt_tag, "payment_capture": 1,
                "notes": {"donation_id": donation_id, "purpose": body.purpose,
                          "donor_email": body.donor_email, "donor_name": body.donor_name},
            })
            order_id = rp_order["id"]
            await db.donations.update_one({"id": donation_id},
                {"$set": {"order_id": order_id, "razorpay_order_id": order_id}})
            gateway_payload.update({
                "provider": "razorpay", "key_id": RAZORPAY_KEY_ID,
                "razorpay_order_id": order_id, "order_id": order_id,
                "amount": rp_order["amount"], "currency": rp_order["currency"],
                "mocked": False,
            })
        elif body.payment_method == "phonepe":
            merchant_order_id = f"AHCCT{donation_id.replace('-','')[:26]}"
            redirect_url = f"{FRONTEND_URL or ''}/donate?donation_id={donation_id}&phonepe=1"
            resp = phonepe_pay(merchant_order_id, body.amount * 100, redirect_url)
            await db.donations.update_one({"id": donation_id},
                {"$set": {"order_id": merchant_order_id, "phonepe_order_id": resp.get("orderId"),
                          "phonepe_merchant_order_id": merchant_order_id}})
            gateway_payload.update({
                "provider": "phonepe",
                "redirect_url": resp.get("redirectUrl"),
                "order_id": merchant_order_id,
                "phonepe_order_id": resp.get("orderId"),
                "mocked": False,
            })
        else:
            # UPI / Bank transfer / Card fallback
            order_id = f"order_{uuid.uuid4().hex[:16]}"
            await db.donations.update_one({"id": donation_id}, {"$set": {"order_id": order_id}})
            gateway_payload.update({"provider": body.payment_method, "order_id": order_id,
                                    "mocked": True, "info": "UPI / Bank transfer instructions."})
    except HTTPException:
        await db.donations.update_one({"id": donation_id}, {"$set": {"status": "gateway_error"}})
        raise
    except Exception as e:
        logger.exception(f"Gateway create failed: {e}")
        await db.donations.update_one({"id": donation_id}, {"$set": {"status": "gateway_error"}})
        raise HTTPException(status_code=502, detail=f"Payment gateway error: {str(e)[:200]}")

    donation = await db.donations.find_one({"id": donation_id}, {"_id": 0})
    return {"donation": donation, "gateway": gateway_payload}

@api_router.post("/donations/verify")
async def verify_donation(body: DonationVerify):
    donation = await db.donations.find_one({"id": body.donation_id}, {"_id": 0})
    if not donation: raise HTTPException(status_code=404, detail="Donation not found")
    if donation.get("status") == "success":
        return {"donation": donation, "thank_you_message": "Already verified", "email_status": "SKIPPED",
                "receipt_url": f"/api/donations/{body.donation_id}/receipt"}

    method = donation.get("payment_method")
    verified = False

    if method == "razorpay":
        if not razorpay_client:
            raise HTTPException(status_code=503, detail="Razorpay not configured")
        try:
            razorpay_client.utility.verify_payment_signature({
                "razorpay_order_id": donation.get("razorpay_order_id") or donation.get("order_id"),
                "razorpay_payment_id": body.gateway_payment_id,
                "razorpay_signature": body.gateway_signature or "",
            })
            verified = True
        except razorpay.errors.SignatureVerificationError:
            await db.donations.update_one({"id": body.donation_id},
                {"$set": {"status": "signature_failed"}})
            raise HTTPException(status_code=400, detail="Signature verification failed")
    elif method == "phonepe":
        status_resp = phonepe_status(donation.get("phonepe_merchant_order_id") or donation.get("order_id"))
        state = (status_resp.get("state") or "").upper()
        if state == "COMPLETED":
            verified = True
            body.gateway_payment_id = (status_resp.get("paymentDetails") or [{}])[0].get("transactionId") or body.gateway_payment_id
        elif state in ("PENDING", "INITIATED"):
            return {"donation": donation, "status": "pending",
                    "message": "Payment still pending. Try again in a few seconds."}
        else:
            await db.donations.update_one({"id": body.donation_id},
                {"$set": {"status": "failed", "phonepe_state": state}})
            raise HTTPException(status_code=400, detail=f"Payment not completed: {state}")
    else:
        # card/upi/bank_transfer fallback — trust the client for dev; in prod use real gateway
        verified = True

    if not verified:
        raise HTTPException(status_code=400, detail="Payment not verified")

    receipt_no = f"AHCCT/{datetime.now().year}/{(await db.donations.count_documents({'status': 'success'}) + 1):05d}"
    await db.donations.update_one({"id": body.donation_id},
        {"$set": {"status": "success", "gateway_payment_id": body.gateway_payment_id,
                  "gateway_signature": body.gateway_signature, "verified_at": now_iso(),
                  "receipt_no": receipt_no}})
    try:
        ai_note = await generate_thank_you(donation['donor_name'], donation['amount'], donation['purpose'])
    except Exception as e:
        logger.warning(f"AI thank you failed: {e}")
        ai_note = (f"Dear {donation['donor_name']}, thank you for your generous ₹{donation['amount']} "
                   f"donation towards {donation['purpose']}. Your contribution is eligible for 80G tax deduction.\n— Team AHCCT")
    await db.emails_log.insert_one({"id": str(uuid.uuid4()), "to": donation['donor_email'],
        "subject": "Thank you for your donation | AHCCT", "body": ai_note,
        "provider": "resend_mock", "status": "sent_mock", "created_at": now_iso()})
    updated = await db.donations.find_one({"id": body.donation_id}, {"_id": 0})
    return {"donation": updated, "thank_you_message": ai_note, "email_status": "MOCKED_SENT",
            "receipt_url": f"/api/donations/{body.donation_id}/receipt"}

@api_router.get("/donations/{donation_id}/status")
async def donation_status(donation_id: str):
    d = await db.donations.find_one({"id": donation_id}, {"_id": 0})
    if not d: raise HTTPException(status_code=404, detail="Not found")
    # For PhonePe: refresh from gateway if still pending
    if d.get("status") == "pending" and d.get("payment_method") == "phonepe":
        try:
            st = phonepe_status(d.get("phonepe_merchant_order_id") or d.get("order_id"))
            state = (st.get("state") or "").upper()
            if state == "COMPLETED":
                return {"status": "gateway_completed", "hint": "Call /api/donations/verify"}
            return {"status": "pending", "gateway_state": state}
        except Exception:
            pass
    return {"status": d.get("status"), "receipt_no": d.get("receipt_no")}

# ----- Webhooks -----
@api_router.post("/webhooks/razorpay")
async def razorpay_webhook(req: Request):
    raw = await req.body()
    signature = req.headers.get("X-Razorpay-Signature", "")
    if RAZORPAY_WEBHOOK_SECRET:
        try:
            razorpay_client.utility.verify_webhook_signature(raw.decode(), signature, RAZORPAY_WEBHOOK_SECRET)
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid webhook signature")
    try:
        payload = await req.json()
    except Exception:
        payload = {}

    event = payload.get("event", "")
    entity = payload.get("payload", {}).get("payment", {}).get("entity", {}) or {}
    order_id = entity.get("order_id")
    payment_id = entity.get("id")

    await db.webhook_events.insert_one({"id": str(uuid.uuid4()), "provider": "razorpay",
        "event": event, "order_id": order_id, "payment_id": payment_id,
        "payload": payload, "received_at": now_iso()})

    if order_id:
        donation = await db.donations.find_one({"razorpay_order_id": order_id})
        if donation:
            if event == "payment.authorized":
                await db.donations.update_one({"id": donation['id']},
                    {"$set": {"auth_status": "authorized", "gateway_payment_id": payment_id,
                              "authorized_at": now_iso()}})
            elif event == "payment.captured":
                if donation.get("status") != "success":
                    receipt_no = f"AHCCT/{datetime.now().year}/{(await db.donations.count_documents({'status': 'success'}) + 1):05d}"
                    await db.donations.update_one({"id": donation['id']},
                        {"$set": {"status": "success", "auth_status": "captured",
                                  "gateway_payment_id": payment_id, "captured_at": now_iso(),
                                  "verified_at": now_iso(), "receipt_no": receipt_no}})
            elif event == "payment.failed":
                await db.donations.update_one({"id": donation['id']},
                    {"$set": {"status": "failed", "auth_status": "failed",
                              "failure_reason": entity.get("error_description", "")}})
    return {"ok": True, "event": event}

@api_router.post("/webhooks/phonepe")
async def phonepe_webhook(req: Request):
    payload = await req.json()
    await db.webhook_events.insert_one({"id": str(uuid.uuid4()), "provider": "phonepe",
        "payload": payload, "received_at": now_iso()})
    # Best-effort auto-update
    try:
        mo = payload.get("payload", {}).get("merchantOrderId") or payload.get("merchantOrderId")
        state = (payload.get("payload", {}).get("state") or payload.get("state") or "").upper()
        if mo and state == "COMPLETED":
            d = await db.donations.find_one({"phonepe_merchant_order_id": mo})
            if d and d.get("status") != "success":
                receipt_no = f"AHCCT/{datetime.now().year}/{(await db.donations.count_documents({'status': 'success'}) + 1):05d}"
                await db.donations.update_one({"id": d['id']},
                    {"$set": {"status": "success", "verified_at": now_iso(), "receipt_no": receipt_no,
                              "gateway_payment_id": payload.get("payload", {}).get("orderId", "")}})
    except Exception as e:
        logger.warning(f"PhonePe webhook processing warn: {e}")
    return {"ok": True}

@api_router.get("/donations/{donation_id}/receipt")
async def donation_receipt(donation_id: str):
    d = await db.donations.find_one({"id": donation_id}, {"_id": 0})
    if not d: raise HTTPException(status_code=404, detail="Donation not found")
    if d.get('status') != 'success':
        raise HTTPException(status_code=400, detail="Receipt available only for successful donations")
    pdf_bytes = build_receipt_pdf(d)
    return Response(content=pdf_bytes, media_type="application/pdf",
        headers={"Content-Disposition": f"inline; filename=AHCCT_Receipt_{d.get('receipt_no','').replace('/', '_')}.pdf"})

@api_router.get("/donations/mine")
async def my_donations(user=Depends(get_current_user)):
    return await db.donations.find({"donor_email": user['email']}, {"_id": 0}).sort("created_at", -1).to_list(500)

@api_router.get("/donations/stats")
async def donation_stats():
    pipeline = [{"$match": {"status": "success"}}, {"$group": {"_id": None, "total": {"$sum": "$amount"}, "count": {"$sum": 1}}}]
    result = await db.donations.aggregate(pipeline).to_list(1)
    total = result[0]['total'] if result else 0
    count = result[0]['count'] if result else 0
    return {"total_raised": total, "total_donors": count, "lives_impacted": count * 4}

def build_receipt_pdf(d: dict) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, topMargin=18*mm, bottomMargin=18*mm, leftMargin=18*mm, rightMargin=18*mm)
    styles = getSampleStyleSheet()
    NAVY = colors.HexColor("#000080"); SAFFRON = colors.HexColor("#FF9933"); GREEN = colors.HexColor("#138808")
    h_style = ParagraphStyle('h', parent=styles['Heading1'], textColor=NAVY, fontSize=20, alignment=TA_CENTER, spaceAfter=4)
    sub_style = ParagraphStyle('sub', parent=styles['Normal'], textColor=colors.HexColor("#4A4A4A"), fontSize=10, alignment=TA_CENTER, spaceAfter=2)
    body = ParagraphStyle('b', parent=styles['Normal'], fontSize=10, leading=14, textColor=colors.HexColor("#1A1A1A"))
    label_style = ParagraphStyle('l', parent=styles['Normal'], fontSize=9, textColor=colors.HexColor("#737373"))

    story = []
    story.append(Paragraph("ADOPT HELPLESS CHILDREN CHARITABLE TRUST", h_style))
    story.append(Paragraph("Reg. No: 250501328202 • NGO DARPAN: BR/2025/0867253 • 80G & 12A Certified", sub_style))
    story.append(Paragraph("Support@adopthelplesschildren.com • +91 8002485087", sub_style))
    story.append(Spacer(1, 8))

    # Tricolour strip
    strip = Table([["","",""]], colWidths=[60*mm, 60*mm, 60*mm], rowHeights=[4])
    strip.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (0,0), SAFFRON),
        ('BACKGROUND', (1,0), (1,0), colors.white),
        ('BACKGROUND', (2,0), (2,0), GREEN),
        ('LINEBELOW', (0,0), (-1,-1), 0.3, colors.HexColor("#eae5d9")),
    ]))
    story.append(strip)
    story.append(Spacer(1, 14))

    title_style = ParagraphStyle('t', parent=styles['Heading2'], textColor=NAVY, fontSize=14, alignment=TA_CENTER)
    story.append(Paragraph("OFFICIAL DONATION RECEIPT", title_style))
    story.append(Paragraph(f"Receipt No: <b>{d.get('receipt_no','—')}</b>", sub_style))
    story.append(Spacer(1, 16))

    data = [
        ["Donor Name", d.get('donor_name', '—')],
        ["Email", d.get('donor_email', '—')],
        ["Phone", d.get('donor_phone') or '—'],
        ["PAN", d.get('pan') or 'Not provided'],
        ["Donation Purpose", d.get('purpose', '—')],
        ["Payment Method", (d.get('payment_method','—') or '').replace('_',' ').title()],
        ["Payment Reference", d.get('gateway_payment_id','—')],
        ["Donation Date", (d.get('verified_at') or d.get('created_at','—'))[:10]],
        ["Amount (INR)", f"₹ {d.get('amount', 0):,}"],
    ]
    t = Table(data, colWidths=[55*mm, 120*mm])
    t.setStyle(TableStyle([
        ('FONT', (0,0), (-1,-1), 'Helvetica', 10),
        ('TEXTCOLOR', (0,0), (0,-1), colors.HexColor("#737373")),
        ('TEXTCOLOR', (1,0), (1,-1), colors.HexColor("#1A1A1A")),
        ('BACKGROUND', (0,-1), (-1,-1), colors.HexColor("#FFF2E2")),
        ('FONT', (0,-1), (-1,-1), 'Helvetica-Bold', 12),
        ('TEXTCOLOR', (1,-1), (1,-1), SAFFRON),
        ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
        ('BOTTOMPADDING', (0,0), (-1,-1), 7),
        ('TOPPADDING', (0,0), (-1,-1), 7),
        ('LINEBELOW', (0,0), (-1,-2), 0.3, colors.HexColor("#eae5d9")),
        ('BOX', (0,-1), (-1,-1), 0.5, SAFFRON),
    ]))
    story.append(t)
    story.append(Spacer(1, 18))

    story.append(Paragraph("<b>80G Tax Exemption:</b> This donation is eligible for deduction under Section 80G of the Income Tax Act, 1961.", body))
    story.append(Paragraph("80G Reg No: AAMTA0405BF2025101 • 12A Reg No: AAMTA0405BE2025101 • PAN: AAMTA0405B", label_style))
    story.append(Spacer(1, 10))
    story.append(Paragraph("Banking: State Bank of India, A/C: 44703110576, IFSC: SBIN0018600", label_style))
    story.append(Spacer(1, 26))

    thanks = ParagraphStyle('th', parent=styles['Normal'], fontSize=11, alignment=TA_CENTER, textColor=NAVY, leading=15)
    story.append(Paragraph("<i>\"The best way to find yourself is to lose yourself in the service of others.\"</i>", thanks))
    story.append(Spacer(1, 6))
    story.append(Paragraph("With gratitude,<br/><b>Team AHCCT</b>", thanks))

    doc.build(story)
    pdf = buf.getvalue(); buf.close()
    return pdf

# --- FORMS ---
@api_router.post("/contact")
async def contact(body: ContactIn):
    d = {"id": str(uuid.uuid4()), **body.model_dump(), "status": "new", "created_at": now_iso()}
    await db.contacts.insert_one(d); return {"ok": True, "id": d['id']}

@api_router.post("/career/apply")
async def career_apply(body: CareerIn):
    d = {"id": str(uuid.uuid4()), **body.model_dump(), "status": "submitted", "created_at": now_iso()}
    await db.career_applications.insert_one(d); return {"ok": True, "id": d['id']}

@api_router.post("/csr/inquire")
async def csr_inquire(body: CSRInquiryIn):
    d = {"id": str(uuid.uuid4()), **body.model_dump(), "status": "new", "created_at": now_iso()}
    await db.csr_inquiries.insert_one(d); return {"ok": True, "id": d['id']}

@api_router.post("/newsletter")
async def newsletter(body: NewsletterIn):
    await db.newsletter_subs.update_one({"email": body.email},
        {"$set": {"email": body.email, "subscribed_at": now_iso()}}, upsert=True)
    return {"ok": True}

# --- AI ---
async def generate_thank_you(name: str, amount: int, purpose: str) -> str:
    from emergentintegrations.llm.chat import LlmChat, UserMessage
    chat = LlmChat(api_key=EMERGENT_LLM_KEY, session_id=f"ty_{uuid.uuid4().hex[:8]}",
        system_message="Write a warm, concise 2-3 sentence thank-you for an Indian NGO donor. Mention 80G tax benefit briefly. Sign off as 'Team AHCCT'. No preamble."
    ).with_model("anthropic", "claude-sonnet-4-5-20250929")
    return await chat.send_message(UserMessage(text=f"Donor: {name}, Amount: ₹{amount}, Cause: {purpose}"))

@api_router.post("/chat")
async def chat_with_ai(body: ChatIn):
    try:
        from emergentintegrations.llm.chat import LlmChat, UserMessage
        chat = LlmChat(api_key=EMERGENT_LLM_KEY, session_id=body.session_id,
            system_message=(
                "You are Aasha, AI assistant for Adopt Helpless Children Charitable Trust (AHCCT). "
                "Reg 250501328202, NGO DARPAN BR/2025/0867253, 80G & 12A certified, CSR CSR00103199. "
                "Focus: education, healthcare, women empowerment, nutrition, environment, disability. "
                "Donations via Card/UPI/Bank are 80G tax-deductible. "
                "Contact: +91 8002485087, Support@adopthelplesschildren.com. "
                "SBI A/C 44703110576, IFSC SBIN0018600. Be warm and concise."
            )
        ).with_model("anthropic", "claude-sonnet-4-5-20250929")
        response = await chat.send_message(UserMessage(text=body.message))
        await db.chat_messages.insert_one({"id": str(uuid.uuid4()), "session_id": body.session_id,
            "user_message": body.message, "ai_response": response, "created_at": now_iso()})
        return {"response": response, "session_id": body.session_id}
    except Exception as e:
        logger.exception(f"Chat error: {e}")
        raise HTTPException(status_code=500, detail=f"AI error: {str(e)}")

# --- GALLERY & DOCUMENTS (PUBLIC) ---
@api_router.get("/gallery/photos")
async def list_photos():
    return await db.media.find({"kind": "photo", "is_deleted": False}, {"_id": 0}).sort("created_at", -1).to_list(500)

@api_router.get("/gallery/videos")
async def list_videos():
    return await db.media.find({"kind": "video", "is_deleted": False}, {"_id": 0}).sort("created_at", -1).to_list(200)

@api_router.get("/documents")
async def list_documents():
    return await db.media.find({"kind": "document", "is_deleted": False}, {"_id": 0}).sort("created_at", -1).to_list(200)

@api_router.get("/files/{path:path}")
async def serve_file(path: str):
    record = await db.media.find_one({"storage_path": path, "is_deleted": False}, {"_id": 0})
    if not record:
        raise HTTPException(status_code=404, detail="File not found")
    data, ct = get_object(path)
    return Response(content=data, media_type=record.get("content_type", ct))

# --- ADMIN ---
@api_router.get("/admin/overview")
async def admin_overview(user=Depends(require_admin)):
    donations_count = await db.donations.count_documents({})
    donations_success = await db.donations.count_documents({"status": "success"})
    contacts_count = await db.contacts.count_documents({})
    careers_count = await db.career_applications.count_documents({})
    csr_count = await db.csr_inquiries.count_documents({})
    newsletter_count = await db.newsletter_subs.count_documents({})
    media_count = await db.media.count_documents({"is_deleted": False})
    pipeline = [{"$match": {"status": "success"}}, {"$group": {"_id": None, "total": {"$sum": "$amount"}}}]
    result = await db.donations.aggregate(pipeline).to_list(1)
    total = result[0]['total'] if result else 0
    return {"donations_count": donations_count, "donations_success": donations_success,
            "total_raised": total, "contacts_count": contacts_count, "careers_count": careers_count,
            "csr_count": csr_count, "newsletter_count": newsletter_count, "media_count": media_count}

@api_router.get("/admin/donations")
async def admin_donations(user=Depends(require_admin)):
    return await db.donations.find({}, {"_id": 0}).sort("created_at", -1).to_list(1000)

@api_router.get("/admin/contacts")
async def admin_contacts(user=Depends(require_admin)):
    return await db.contacts.find({}, {"_id": 0}).sort("created_at", -1).to_list(1000)

@api_router.get("/admin/careers")
async def admin_careers(user=Depends(require_admin)):
    return await db.career_applications.find({}, {"_id": 0}).sort("created_at", -1).to_list(1000)

@api_router.get("/admin/csr")
async def admin_csr(user=Depends(require_admin)):
    return await db.csr_inquiries.find({}, {"_id": 0}).sort("created_at", -1).to_list(1000)

@api_router.get("/admin/newsletter")
async def admin_newsletter(user=Depends(require_admin)):
    return await db.newsletter_subs.find({}, {"_id": 0}).sort("subscribed_at", -1).to_list(5000)

@api_router.post("/admin/bulk-message")
async def admin_bulk_message(body: BulkMessageIn, user=Depends(require_admin)):
    if len(body.recipients) > 500:
        raise HTTPException(status_code=400, detail="Max 500 recipients per batch")
    sent = []
    for r in body.recipients:
        log = {"id": str(uuid.uuid4()), "channel": body.channel, "recipient": r,
               "subject": body.subject, "message": body.message, "status": "MOCKED_SENT",
               "sent_by": user['email'], "created_at": now_iso()}
        await db.bulk_messages.insert_one(log)
        sent.append({"recipient": r, "status": "MOCKED_SENT"})
    return {"channel": body.channel, "total": len(sent), "results": sent,
            "note": "INTEGRATION MOCKED. Provide API keys to activate."}

@api_router.get("/admin/bulk-messages")
async def admin_bulk_messages(user=Depends(require_admin)):
    return await db.bulk_messages.find({}, {"_id": 0}).sort("created_at", -1).to_list(500)

@api_router.get("/admin/webhooks")
async def admin_webhooks(user=Depends(require_admin)):
    return await db.webhook_events.find({}, {"_id": 0}).sort("received_at", -1).to_list(500)

@api_router.post("/admin/donations/{donation_id}/capture")
async def admin_capture(donation_id: str, user=Depends(require_admin)):
    """Manually capture a Razorpay authorized-but-not-captured payment. Normally not needed since auto-capture is on."""
    d = await db.donations.find_one({"id": donation_id}, {"_id": 0})
    if not d: raise HTTPException(status_code=404, detail="Not found")
    if d.get("payment_method") != "razorpay":
        raise HTTPException(status_code=400, detail="Not a Razorpay donation")
    payment_id = d.get("gateway_payment_id")
    if not payment_id:
        raise HTTPException(status_code=400, detail="No payment ID on record")
    try:
        res = razorpay_client.payment.capture(payment_id, d['amount'] * 100)
        await db.donations.update_one({"id": donation_id},
            {"$set": {"status": "success", "auth_status": "captured", "captured_at": now_iso()}})
        return {"ok": True, "razorpay_response": res}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Capture failed: {str(e)}")

@api_router.post("/admin/donations/{donation_id}/refund")
async def admin_refund(donation_id: str, amount: Optional[int] = None, user=Depends(require_admin)):
    """Refund a captured Razorpay payment. If amount not given, refunds full amount."""
    d = await db.donations.find_one({"id": donation_id}, {"_id": 0})
    if not d: raise HTTPException(status_code=404, detail="Not found")
    payment_id = d.get("gateway_payment_id")
    if d.get("payment_method") != "razorpay" or not payment_id:
        raise HTTPException(status_code=400, detail="Not a refundable Razorpay donation")
    refund_amt = (amount or d['amount']) * 100
    try:
        res = razorpay_client.payment.refund(payment_id, {"amount": refund_amt, "speed": "normal"})
        await db.donations.update_one({"id": donation_id},
            {"$set": {"status": "refunded", "refunded_at": now_iso(), "refund_id": res.get("id")}})
        return {"ok": True, "razorpay_response": res}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Refund failed: {str(e)}")

# Admin media upload / manage
@api_router.post("/admin/media/upload")
async def admin_media_upload(
    file: UploadFile = File(...),
    kind: str = Form(...),  # photo | document
    title: str = Form(""),
    description: str = Form(""),
    user=Depends(require_admin),
):
    if kind not in ("photo", "document"):
        raise HTTPException(status_code=400, detail="kind must be 'photo' or 'document'")
    ext = (file.filename or "bin").rsplit(".", 1)[-1].lower()
    content_type = file.content_type or "application/octet-stream"
    if kind == "photo" and content_type not in ("image/jpeg", "image/png", "image/webp", "image/gif"):
        raise HTTPException(status_code=400, detail="Only JPG/PNG/WEBP/GIF images allowed")
    if kind == "document" and content_type not in ("application/pdf",):
        raise HTTPException(status_code=400, detail="Only PDF documents allowed")

    data = await file.read()
    if len(data) > 25 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Max file size 25MB")
    path = f"{APP_NAME}/{kind}s/{uuid.uuid4()}.{ext}"
    result = put_object(path, data, content_type)

    rec = {"id": str(uuid.uuid4()), "kind": kind, "title": title or file.filename,
           "description": description, "storage_path": result["path"],
           "original_filename": file.filename, "content_type": content_type,
           "size": result.get("size", len(data)), "public_url": f"/api/files/{result['path']}",
           "is_deleted": False, "uploaded_by": user['email'], "created_at": now_iso()}
    await db.media.insert_one(rec)
    rec.pop('_id', None)
    return rec

@api_router.post("/admin/media/video")
async def admin_add_video(body: VideoIn, user=Depends(require_admin)):
    # Parse YouTube video ID for thumbnail fallback
    vid = extract_youtube_id(body.youtube_url)
    thumb = body.thumbnail_url or (f"https://img.youtube.com/vi/{vid}/hqdefault.jpg" if vid else None)
    rec = {"id": str(uuid.uuid4()), "kind": "video", "title": body.title,
           "description": body.description, "youtube_url": body.youtube_url,
           "youtube_id": vid, "thumbnail_url": thumb,
           "is_deleted": False, "uploaded_by": user['email'], "created_at": now_iso()}
    await db.media.insert_one(rec)
    rec.pop('_id', None)
    return rec

def extract_youtube_id(url: str) -> Optional[str]:
    import re
    patterns = [r"youtu\.be/([A-Za-z0-9_-]{11})", r"v=([A-Za-z0-9_-]{11})", r"embed/([A-Za-z0-9_-]{11})"]
    for p in patterns:
        m = re.search(p, url or "")
        if m: return m.group(1)
    return None

@api_router.get("/admin/media")
async def admin_media(user=Depends(require_admin)):
    return await db.media.find({"is_deleted": False}, {"_id": 0}).sort("created_at", -1).to_list(1000)

@api_router.delete("/admin/media/{media_id}")
async def admin_media_delete(media_id: str, user=Depends(require_admin)):
    result = await db.media.update_one({"id": media_id}, {"$set": {"is_deleted": True, "deleted_at": now_iso()}})
    if result.modified_count == 0:
        raise HTTPException(status_code=404, detail="Media not found")
    return {"ok": True}

# --- ACCOUNTING ERP ---
DEFAULT_ACCOUNTS = [
    # ASSETS
    ("1000", "Cash in Hand", "asset"),
    ("1010", "Bank - SBI Current A/C", "asset"),
    ("1020", "Razorpay Settlement", "asset"),
    ("1030", "PhonePe Settlement", "asset"),
    ("1100", "Donations Receivable", "asset"),
    ("1200", "Office Equipment", "asset"),
    ("1210", "Furniture & Fixtures", "asset"),
    # LIABILITIES
    ("2000", "Sundry Creditors", "liability"),
    ("2100", "Tax Deducted at Source", "liability"),
    # EQUITY / FUND
    ("3000", "Trust Corpus Fund", "equity"),
    ("3100", "Surplus / Deficit", "equity"),
    # INCOME
    ("4000", "Donations - Education", "income"),
    ("4001", "Donations - Healthcare", "income"),
    ("4002", "Donations - Environment", "income"),
    ("4003", "Donations - Women Empowerment", "income"),
    ("4004", "Donations - Nutrition", "income"),
    ("4005", "Donations - Disability Support", "income"),
    ("4100", "CSR Grants", "income"),
    ("4200", "Government Grants", "income"),
    ("4300", "Bank Interest", "income"),
    # EXPENSES
    ("5000", "Programme - Education Costs", "expense"),
    ("5001", "Programme - Healthcare Costs", "expense"),
    ("5002", "Programme - Nutrition Costs", "expense"),
    ("5003", "Programme - Other", "expense"),
    ("5100", "Salaries & Honorarium", "expense"),
    ("5200", "Office Rent", "expense"),
    ("5210", "Utilities (Electricity / Internet)", "expense"),
    ("5300", "Travel & Conveyance", "expense"),
    ("5400", "Printing & Stationery", "expense"),
    ("5500", "Bank Charges", "expense"),
    ("5600", "Audit Fees", "expense"),
    ("5700", "Legal & Professional", "expense"),
]

PURPOSE_TO_ACCOUNT = {
    "Education": "4000", "Healthcare": "4001", "Environment": "4002",
    "Women Empowerment": "4003", "Nutrition": "4004", "Disability Support": "4005",
}

GATEWAY_TO_ACCOUNT = {"razorpay": "1020", "phonepe": "1030"}

class AccountIn(BaseModel):
    code: str
    name: str
    type: Literal["asset", "liability", "income", "expense", "equity"]

class VoucherEntryIn(BaseModel):
    account_code: str
    debit: float = 0
    credit: float = 0

class VoucherIn(BaseModel):
    voucher_type: Literal["receipt", "payment", "contra", "journal"]
    date: str
    narration: str
    reference: Optional[str] = None
    entries: List[VoucherEntryIn]

async def seed_chart_of_accounts():
    if await db.accounts.count_documents({}) > 0: return
    docs = [{"id": str(uuid.uuid4()), "code": c, "name": n, "type": t,
             "is_default": True, "created_at": now_iso()} for c, n, t in DEFAULT_ACCOUNTS]
    await db.accounts.insert_many(docs)
    logger.info(f"Seeded {len(docs)} default accounts")

async def seed_accountant():
    acc_email = "accountant@adopthelplesschildren.com"
    if await db.users.find_one({"email": acc_email}): return
    user = {"id": str(uuid.uuid4()), "name": "AHCCT Accountant", "email": acc_email,
            "password_hash": hash_password("Accounts@2026"), "phone": None,
            "role": "accountant", "provider": "local", "created_at": now_iso()}
    await db.users.insert_one(user)
    logger.info(f"Seeded accountant user: {acc_email}")

async def require_finance(user=Depends(get_current_user)):
    if user.get('role') not in ('admin', 'accountant'):
        raise HTTPException(status_code=403, detail="Finance role required")
    return user

def fy_bounds(fy_start_year: int) -> tuple:
    """Indian FY: 1 April yyyy → 31 March yyyy+1"""
    return (f"{fy_start_year}-04-01", f"{fy_start_year+1}-03-31")

def current_fy() -> int:
    n = datetime.now()
    return n.year if n.month >= 4 else n.year - 1

@api_router.get("/accounting/accounts")
async def list_accounts(user=Depends(require_finance)):
    return await db.accounts.find({}, {"_id": 0}).sort("code", 1).to_list(500)

@api_router.post("/accounting/accounts")
async def create_account(body: AccountIn, user=Depends(require_finance)):
    if await db.accounts.find_one({"code": body.code}):
        raise HTTPException(status_code=400, detail="Account code already exists")
    doc = {"id": str(uuid.uuid4()), **body.model_dump(),
           "is_default": False, "created_at": now_iso()}
    await db.accounts.insert_one(doc)
    doc.pop('_id', None)
    return doc

@api_router.post("/accounting/vouchers")
async def create_voucher(body: VoucherIn, user=Depends(require_finance)):
    total_debit = round(sum(e.debit for e in body.entries), 2)
    total_credit = round(sum(e.credit for e in body.entries), 2)
    if total_debit != total_credit:
        raise HTTPException(status_code=400, detail=f"Debits ({total_debit}) ≠ Credits ({total_credit})")
    if total_debit == 0:
        raise HTTPException(status_code=400, detail="Voucher cannot be zero")
    # Validate accounts
    codes = list({e.account_code for e in body.entries})
    found = await db.accounts.find({"code": {"$in": codes}}, {"_id": 0, "code": 1}).to_list(500)
    if len(found) != len(codes):
        raise HTTPException(status_code=400, detail="Unknown account code")
    voucher_no = f"V{datetime.now().year}/{(await db.vouchers.count_documents({}) + 1):05d}"
    doc = {"id": str(uuid.uuid4()), "voucher_no": voucher_no,
           **body.model_dump(), "total": total_debit,
           "created_by": user['email'], "created_at": now_iso()}
    await db.vouchers.insert_one(doc)
    doc.pop('_id', None)
    return doc

@api_router.get("/accounting/vouchers")
async def list_vouchers(fy: Optional[int] = None, user=Depends(require_finance)):
    fy = fy or current_fy()
    start, end = fy_bounds(fy)
    rows = await db.vouchers.find({"date": {"$gte": start, "$lte": end}}, {"_id": 0}).sort("date", -1).to_list(2000)
    return rows

@api_router.delete("/accounting/vouchers/{vid}")
async def delete_voucher(vid: str, user=Depends(require_finance)):
    res = await db.vouchers.delete_one({"id": vid})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Not found")
    return {"ok": True}

async def _ledger_aggregate(fy: int) -> dict:
    """Return {account_code: {debit_sum, credit_sum}} from all vouchers + auto-pulled donations."""
    start, end = fy_bounds(fy)
    ledger: dict = {}
    # 1. From vouchers (manual)
    async for v in db.vouchers.find({"date": {"$gte": start, "$lte": end}}, {"_id": 0}):
        for e in v.get("entries", []):
            code = e["account_code"]
            row = ledger.setdefault(code, {"debit": 0.0, "credit": 0.0})
            row["debit"] += float(e.get("debit", 0))
            row["credit"] += float(e.get("credit", 0))
    # 2. From successful donations (auto-posted)
    async for d in db.donations.find({"status": "success",
        "verified_at": {"$gte": start + "T00:00:00", "$lte": end + "T23:59:59"}}, {"_id": 0}):
        amount = float(d.get("amount", 0))
        # Debit: Settlement / Bank account (asset increase)
        bank_code = GATEWAY_TO_ACCOUNT.get(d.get("payment_method"), "1010")
        # Credit: Donation income for the purpose
        income_code = PURPOSE_TO_ACCOUNT.get(d.get("purpose"), "4000")
        ledger.setdefault(bank_code, {"debit": 0.0, "credit": 0.0})["debit"] += amount
        ledger.setdefault(income_code, {"debit": 0.0, "credit": 0.0})["credit"] += amount
    return ledger

@api_router.get("/accounting/reports/trial-balance")
async def trial_balance(fy: Optional[int] = None, user=Depends(require_finance)):
    fy = fy or current_fy()
    ledger = await _ledger_aggregate(fy)
    accounts = {a['code']: a async for a in db.accounts.find({}, {"_id": 0})}
    rows = []
    total_debit = total_credit = 0.0
    for code, sums in sorted(ledger.items()):
        acc = accounts.get(code, {"name": code, "type": "?"})
        net = round(sums['debit'] - sums['credit'], 2)
        debit = max(net, 0); credit = max(-net, 0)
        rows.append({"code": code, "name": acc.get("name"), "type": acc.get("type"),
                     "debit_sum": round(sums['debit'], 2), "credit_sum": round(sums['credit'], 2),
                     "balance_debit": round(debit, 2), "balance_credit": round(credit, 2)})
        total_debit += debit; total_credit += credit
    return {"fy": fy, "fy_label": f"{fy}-{fy+1}", "rows": rows,
            "total_debit": round(total_debit, 2), "total_credit": round(total_credit, 2)}

@api_router.get("/accounting/reports/income-expenditure")
async def income_expenditure(fy: Optional[int] = None, user=Depends(require_finance)):
    fy = fy or current_fy()
    ledger = await _ledger_aggregate(fy)
    accounts = {a['code']: a async for a in db.accounts.find({}, {"_id": 0})}
    income = []; expense = []; total_income = total_expense = 0.0
    for code, sums in sorted(ledger.items()):
        acc = accounts.get(code, {})
        amount = round(sums['credit'] - sums['debit'], 2)
        if acc.get("type") == "income" and amount != 0:
            income.append({"code": code, "name": acc.get("name"), "amount": amount})
            total_income += amount
        elif acc.get("type") == "expense":
            exp_amount = round(sums['debit'] - sums['credit'], 2)
            if exp_amount != 0:
                expense.append({"code": code, "name": acc.get("name"), "amount": exp_amount})
                total_expense += exp_amount
    return {"fy": fy, "fy_label": f"{fy}-{fy+1}",
            "income": income, "expense": expense,
            "total_income": round(total_income, 2), "total_expense": round(total_expense, 2),
            "surplus": round(total_income - total_expense, 2)}

@api_router.get("/accounting/reports/balance-sheet")
async def balance_sheet(fy: Optional[int] = None, user=Depends(require_finance)):
    fy = fy or current_fy()
    ledger = await _ledger_aggregate(fy)
    accounts = {a['code']: a async for a in db.accounts.find({}, {"_id": 0})}
    assets = []; liabilities = []; equity = []
    total_assets = total_liabilities = total_equity = 0.0
    for code, sums in sorted(ledger.items()):
        acc = accounts.get(code, {})
        net = round(sums['debit'] - sums['credit'], 2)
        if acc.get("type") == "asset" and net != 0:
            assets.append({"code": code, "name": acc.get("name"), "amount": net})
            total_assets += net
        elif acc.get("type") == "liability":
            amt = -net
            if amt != 0:
                liabilities.append({"code": code, "name": acc.get("name"), "amount": amt})
                total_liabilities += amt
        elif acc.get("type") == "equity":
            amt = -net
            if amt != 0:
                equity.append({"code": code, "name": acc.get("name"), "amount": amt})
                total_equity += amt
    # Add I&E surplus into equity
    ie = await income_expenditure(fy=fy, user=user)
    surplus = ie["surplus"]
    if surplus != 0:
        equity.append({"code": "3100", "name": "Surplus (current FY)", "amount": surplus})
        total_equity += surplus
    return {"fy": fy, "fy_label": f"{fy}-{fy+1}",
            "assets": assets, "liabilities": liabilities, "equity": equity,
            "total_assets": round(total_assets, 2),
            "total_liabilities": round(total_liabilities, 2),
            "total_equity": round(total_equity, 2),
            "balanced": abs(round(total_assets - total_liabilities - total_equity, 2)) < 1.0}

@api_router.get("/accounting/dashboard")
async def accounting_dashboard(fy: Optional[int] = None, user=Depends(require_finance)):
    fy = fy or current_fy()
    start, end = fy_bounds(fy)
    # Monthly income vs expense from auto-posted donations + manual vouchers
    by_month: dict = {}
    async for d in db.donations.find({"status": "success",
        "verified_at": {"$gte": start + "T00:00:00", "$lte": end + "T23:59:59"}}, {"_id": 0}):
        m = d.get("verified_at", "")[:7]  # YYYY-MM
        by_month.setdefault(m, {"income": 0.0, "expense": 0.0})["income"] += float(d.get("amount", 0))
    async for v in db.vouchers.find({"date": {"$gte": start, "$lte": end}}, {"_id": 0}):
        m = v.get("date", "")[:7]
        for e in v.get("entries", []):
            code = e.get("account_code", "")
            if code.startswith("4"):  # income
                by_month.setdefault(m, {"income": 0.0, "expense": 0.0})["income"] += float(e.get("credit", 0)) - float(e.get("debit", 0))
            elif code.startswith("5"):  # expense
                by_month.setdefault(m, {"income": 0.0, "expense": 0.0})["expense"] += float(e.get("debit", 0)) - float(e.get("credit", 0))
    chart = [{"month": m, **by_month[m]} for m in sorted(by_month)]
    summary = {"total_income": round(sum(x["income"] for x in chart), 2),
               "total_expense": round(sum(x["expense"] for x in chart), 2),
               "surplus": round(sum(x["income"] - x["expense"] for x in chart), 2),
               "chart": chart, "fy_label": f"{fy}-{fy+1}"}
    return summary

@api_router.get("/accounting/reports/80g-summary")
async def report_80g_summary(fy: Optional[int] = None, user=Depends(require_finance)):
    fy = fy or current_fy()
    start, end = fy_bounds(fy)
    pipeline = [
        {"$match": {"status": "success", "verified_at": {"$gte": start + "T00:00:00", "$lte": end + "T23:59:59"}}},
        {"$group": {"_id": {"purpose": "$purpose", "method": "$payment_method"},
                    "count": {"$sum": 1}, "amount": {"$sum": "$amount"}}},
    ]
    rows = await db.donations.aggregate(pipeline).to_list(500)
    formatted = [{"purpose": r["_id"]["purpose"], "method": r["_id"]["method"],
                  "count": r["count"], "amount": r["amount"]} for r in rows]
    total = sum(r["amount"] for r in formatted)
    count = sum(r["count"] for r in formatted)
    return {"fy": fy, "fy_label": f"{fy}-{fy+1}",
            "rows": formatted, "total_amount": total, "total_count": count}

# Update startup to seed accounts
async def _seed_accounts_on_startup():
    await seed_chart_of_accounts()


app.include_router(api_router)
app.add_middleware(CORSMiddleware, allow_credentials=True,
    allow_origins=os.environ.get('CORS_ORIGINS', '*').split(','),
    allow_methods=["*"], allow_headers=["*"])

@app.on_event("startup")
async def _post_seed():
    await seed_chart_of_accounts()
    await seed_accountant()

@app.on_event("shutdown")
async def shutdown_db_client(): client.close()
