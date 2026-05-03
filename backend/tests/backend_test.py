"""Backend API tests for AHCCT NGO Portal."""
import os
import uuid
import pytest
import requests

BASE_URL = os.environ.get('REACT_APP_BACKEND_URL', 'https://ahcct-ngo-portal.preview.emergentagent.com').rstrip('/')
API = f"{BASE_URL}/api"
ADMIN_EMAIL = "admin@adopthelplesschildren.com"
ADMIN_PASSWORD = "AHCCT@Admin2026"


@pytest.fixture(scope="session")
def s():
    return requests.Session()


@pytest.fixture(scope="session")
def admin_token(s):
    r = s.post(f"{API}/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}, timeout=15)
    assert r.status_code == 200, r.text
    return r.json()["token"]


@pytest.fixture(scope="session")
def admin_headers(admin_token):
    return {"Authorization": f"Bearer {admin_token}"}


# ---------- Health & Auth ----------
def test_root(s):
    r = s.get(f"{API}/", timeout=10)
    assert r.status_code == 200
    assert r.json().get("status") == "ok"


def test_register(s):
    email = f"TEST_user_{uuid.uuid4().hex[:8]}@example.com"
    r = s.post(f"{API}/auth/register", json={"name": "T User", "email": email, "password": "pass123"}, timeout=15)
    assert r.status_code == 200, r.text
    data = r.json()
    assert "token" in data and data["user"]["email"] == email


def test_login_admin(admin_token):
    assert isinstance(admin_token, str) and len(admin_token) > 20


def test_google_login(s):
    email = f"TEST_g_{uuid.uuid4().hex[:8]}@example.com"
    r = s.post(f"{API}/auth/google", json={"email": email, "name": "G User", "picture": "x"}, timeout=15)
    assert r.status_code == 200
    assert r.json()["user"]["email"] == email


def test_auth_me(s, admin_headers):
    r = s.get(f"{API}/auth/me", headers=admin_headers, timeout=10)
    assert r.status_code == 200
    assert r.json()["email"] == ADMIN_EMAIL


# ---------- Donations ----------
@pytest.mark.parametrize("method", ["razorpay", "phonepe", "bank_transfer"])
def test_donation_create(s, method):
    body = {
        "purpose": "Education", "amount": 500, "donor_name": "TEST Donor",
        "donor_email": "TEST_donor@example.com", "donor_phone": "9999999999",
        "payment_method": method, "message": "test"
    }
    r = s.post(f"{API}/donations/create", json=body, timeout=15)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["donation"]["id"] and data["gateway"]["order_id"]


def test_donation_verify_and_ai(s):
    create = s.post(f"{API}/donations/create", json={
        "purpose": "Healthcare", "amount": 1000, "donor_name": "TEST Verify",
        "donor_email": "TEST_v@example.com", "payment_method": "razorpay"
    }, timeout=15).json()
    did = create["donation"]["id"]
    r = s.post(f"{API}/donations/verify", json={"donation_id": did, "gateway_payment_id": "pay_mock_1"}, timeout=60)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["donation"]["status"] == "success"
    assert isinstance(data.get("thank_you_message"), str) and len(data["thank_you_message"]) > 10


def test_donation_stats(s):
    r = s.get(f"{API}/donations/stats", timeout=10)
    assert r.status_code == 200
    d = r.json()
    assert "total_raised" in d and "total_donors" in d and "lives_impacted" in d


# ---------- Forms ----------
def test_contact(s):
    r = s.post(f"{API}/contact", json={"name": "T", "email": "TEST_c@example.com", "subject": "s", "message": "m"}, timeout=10)
    assert r.status_code == 200 and r.json().get("ok")


def test_career(s):
    r = s.post(f"{API}/career/apply", json={"name": "T", "email": "TEST_cr@example.com", "phone": "9", "role": "Vol"}, timeout=10)
    assert r.status_code == 200 and r.json().get("ok")


def test_csr(s):
    r = s.post(f"{API}/csr/inquire", json={"company_name": "X", "contact_person": "Y", "email": "TEST_csr@example.com", "phone": "9", "program_interest": "Edu"}, timeout=10)
    assert r.status_code == 200 and r.json().get("ok")


def test_newsletter(s):
    r = s.post(f"{API}/newsletter", json={"email": f"TEST_nl_{uuid.uuid4().hex[:6]}@example.com"}, timeout=10)
    assert r.status_code == 200 and r.json().get("ok")


# ---------- AI Chat ----------
def test_chat_ai(s):
    r = s.post(f"{API}/chat", json={"session_id": f"test_{uuid.uuid4().hex[:8]}", "message": "How can I donate?"}, timeout=90)
    assert r.status_code == 200, r.text
    assert isinstance(r.json().get("response"), str) and len(r.json()["response"]) > 5


# ---------- Admin ----------
def test_admin_unauth(s):
    r = s.get(f"{API}/admin/overview", timeout=10)
    assert r.status_code == 401


def test_admin_overview(s, admin_headers):
    r = s.get(f"{API}/admin/overview", headers=admin_headers, timeout=10)
    assert r.status_code == 200
    for k in ["donations_count", "contacts_count", "careers_count", "csr_count", "newsletter_count", "total_raised"]:
        assert k in r.json()


@pytest.mark.parametrize("path", ["donations", "contacts", "careers", "csr", "newsletter", "bulk-messages"])
def test_admin_lists(s, admin_headers, path):
    r = s.get(f"{API}/admin/{path}", headers=admin_headers, timeout=15)
    assert r.status_code == 200
    assert isinstance(r.json(), list)


@pytest.mark.parametrize("channel", ["twilio_whatsapp", "meta_whatsapp", "email"])
def test_bulk_message(s, admin_headers, channel):
    body = {"channel": channel, "recipients": ["TEST_r1@example.com", "TEST_r2@example.com"], "subject": "Hi", "message": "Hello"}
    r = s.post(f"{API}/admin/bulk-message", headers=admin_headers, json=body, timeout=15)
    assert r.status_code == 200
    d = r.json()
    assert d["total"] == 2 and d["channel"] == channel
