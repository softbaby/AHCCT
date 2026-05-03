"""Tests for the new Accounting ERP module (iteration 3)."""
import os
import uuid
import pytest
import requests

BASE_URL = os.environ.get('REACT_APP_BACKEND_URL', 'https://ahcct-ngo-portal.preview.emergentagent.com').rstrip('/')
API = f"{BASE_URL}/api"
ADMIN_EMAIL = "admin@adopthelplesschildren.com"
ADMIN_PASSWORD = "AHCCT@Admin2026"


@pytest.fixture(scope="module")
def s():
    return requests.Session()


@pytest.fixture(scope="module")
def admin_headers(s):
    r = s.post(f"{API}/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}, timeout=15)
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['token']}"}


@pytest.fixture(scope="module")
def regular_user_headers(s):
    email = f"TEST_acct_user_{uuid.uuid4().hex[:8]}@example.com"
    r = s.post(f"{API}/auth/register", json={"name": "T", "email": email, "password": "pass123"}, timeout=15)
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


# ---------- Chart of Accounts ----------
def test_accounts_list_seeded(s, admin_headers):
    r = s.get(f"{API}/accounting/accounts", headers=admin_headers, timeout=15)
    assert r.status_code == 200
    data = r.json()
    assert isinstance(data, list)
    assert len(data) >= 32, f"Expected >=32 seeded accounts, got {len(data)}"
    # Verify required default codes exist
    codes = {a["code"] for a in data}
    for c in ["1010", "1020", "1030", "4000", "4001", "5200", "3000", "3100"]:
        assert c in codes, f"Missing default account {c}"
    # Verify type field exists
    types = {a["type"] for a in data}
    assert {"asset", "liability", "income", "expense", "equity"}.issubset(types)


def test_accounts_requires_finance_role(s, regular_user_headers):
    r = s.get(f"{API}/accounting/accounts", headers=regular_user_headers, timeout=15)
    assert r.status_code == 403, r.text


def test_accounts_unauth(s):
    r = s.get(f"{API}/accounting/accounts", timeout=10)
    assert r.status_code == 401


def test_create_account_admin_ok(s, admin_headers):
    code = f"99{uuid.uuid4().hex[:2]}"
    r = s.post(f"{API}/accounting/accounts", headers=admin_headers,
               json={"code": code, "name": f"TEST_{code}", "type": "expense"}, timeout=15)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["code"] == code and data["type"] == "expense"


def test_create_account_regular_user_403(s, regular_user_headers):
    r = s.post(f"{API}/accounting/accounts", headers=regular_user_headers,
               json={"code": "9999", "name": "X", "type": "asset"}, timeout=15)
    assert r.status_code == 403


# ---------- Vouchers ----------
def test_voucher_unbalanced_rejected(s, admin_headers):
    body = {
        "voucher_type": "payment", "date": "2026-04-15", "narration": "TEST unbalanced",
        "entries": [
            {"account_code": "5200", "debit": 1000, "credit": 0},
            {"account_code": "1010", "debit": 0, "credit": 500},
        ],
    }
    r = s.post(f"{API}/accounting/vouchers", headers=admin_headers, json=body, timeout=15)
    assert r.status_code == 400, r.text


def test_voucher_balanced_accepted(s, admin_headers):
    body = {
        "voucher_type": "payment", "date": "2026-04-15",
        "narration": f"TEST rent {uuid.uuid4().hex[:6]}",
        "entries": [
            {"account_code": "5200", "debit": 1000, "credit": 0},
            {"account_code": "1010", "debit": 0, "credit": 1000},
        ],
    }
    r = s.post(f"{API}/accounting/vouchers", headers=admin_headers, json=body, timeout=15)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["voucher_no"].startswith("V")
    assert data["total"] == 1000
    assert data["voucher_type"] == "payment"
    assert "id" in data


def test_voucher_zero_rejected(s, admin_headers):
    body = {
        "voucher_type": "journal", "date": "2026-04-15", "narration": "zero",
        "entries": [
            {"account_code": "5200", "debit": 0, "credit": 0},
            {"account_code": "1010", "debit": 0, "credit": 0},
        ],
    }
    r = s.post(f"{API}/accounting/vouchers", headers=admin_headers, json=body, timeout=15)
    assert r.status_code == 400


def test_voucher_unknown_account_rejected(s, admin_headers):
    body = {
        "voucher_type": "journal", "date": "2026-04-15", "narration": "unknown",
        "entries": [
            {"account_code": "9000999", "debit": 100, "credit": 0},
            {"account_code": "1010", "debit": 0, "credit": 100},
        ],
    }
    r = s.post(f"{API}/accounting/vouchers", headers=admin_headers, json=body, timeout=15)
    assert r.status_code == 400


def test_voucher_list_filters_fy(s, admin_headers):
    r = s.get(f"{API}/accounting/vouchers?fy=2026", headers=admin_headers, timeout=15)
    assert r.status_code == 200
    rows = r.json()
    assert isinstance(rows, list)
    # All dates should be within FY 2026 (2026-04-01 to 2027-03-31)
    for v in rows:
        assert "2026-04-01" <= v["date"] <= "2027-03-31"


def test_voucher_regular_user_403(s, regular_user_headers):
    r = s.get(f"{API}/accounting/vouchers", headers=regular_user_headers, timeout=10)
    assert r.status_code == 403


# ---------- Reports ----------
def test_dashboard(s, admin_headers):
    r = s.get(f"{API}/accounting/dashboard?fy=2026", headers=admin_headers, timeout=20)
    assert r.status_code == 200
    d = r.json()
    for k in ["total_income", "total_expense", "surplus", "chart", "fy_label"]:
        assert k in d
    assert isinstance(d["chart"], list)
    assert d["fy_label"] == "2026-2027"


def test_trial_balance_balanced(s, admin_headers):
    r = s.get(f"{API}/accounting/reports/trial-balance?fy=2026", headers=admin_headers, timeout=20)
    assert r.status_code == 200
    d = r.json()
    assert "rows" in d and "total_debit" in d and "total_credit" in d
    # Trial balance Dr must equal Cr
    assert round(d["total_debit"], 2) == round(d["total_credit"], 2), \
        f"TB unbalanced: {d['total_debit']} vs {d['total_credit']}"


def test_income_expenditure(s, admin_headers):
    r = s.get(f"{API}/accounting/reports/income-expenditure?fy=2026", headers=admin_headers, timeout=20)
    assert r.status_code == 200
    d = r.json()
    for k in ["income", "expense", "total_income", "total_expense", "surplus"]:
        assert k in d
    assert round(d["total_income"] - d["total_expense"], 2) == round(d["surplus"], 2)


def test_balance_sheet_flag(s, admin_headers):
    r = s.get(f"{API}/accounting/reports/balance-sheet?fy=2026", headers=admin_headers, timeout=20)
    assert r.status_code == 200
    d = r.json()
    for k in ["assets", "liabilities", "equity", "balanced",
              "total_assets", "total_liabilities", "total_equity"]:
        assert k in d
    assert isinstance(d["balanced"], bool)


def test_80g_summary(s, admin_headers):
    r = s.get(f"{API}/accounting/reports/80g-summary?fy=2026", headers=admin_headers, timeout=20)
    assert r.status_code == 200
    d = r.json()
    for k in ["rows", "total_amount", "total_count", "fy_label"]:
        assert k in d
    assert isinstance(d["rows"], list)
    if d["rows"]:
        row = d["rows"][0]
        for k in ["purpose", "method", "count", "amount"]:
            assert k in row


def test_reports_403_for_regular_user(s, regular_user_headers):
    for ep in ["dashboard", "reports/trial-balance", "reports/income-expenditure",
               "reports/balance-sheet", "reports/80g-summary"]:
        r = s.get(f"{API}/accounting/{ep}", headers=regular_user_headers, timeout=15)
        assert r.status_code == 403, f"{ep} should be 403, got {r.status_code}"


# ---------- Spiritual removal ----------
def test_spiritual_routes_gone(s):
    # No spiritual endpoints should exist
    for path in ["/spiritual", "/spiritual/quotes", "/spiritual/feeds"]:
        r = s.get(f"{API}{path}", timeout=10)
        assert r.status_code in (404, 405), f"{path} should be 404, got {r.status_code}"


# ---------- Integration: donation auto-posts to ledger ----------
def test_donation_autopost_into_trial_balance(s, admin_headers):
    """Create a donation, verify it, then check trial balance increases."""
    # Get TB before
    tb_before = s.get(f"{API}/accounting/reports/trial-balance", headers=admin_headers, timeout=20).json()
    before_total = tb_before["total_debit"]

    create = s.post(f"{API}/donations/create", json={
        "purpose": "Education", "amount": 777, "donor_name": "TEST AcctIntegration",
        "donor_email": "TEST_ai@example.com", "payment_method": "razorpay"
    }, timeout=15).json()
    did = create["donation"]["id"]
    v = s.post(f"{API}/donations/verify",
               json={"donation_id": did, "gateway_payment_id": "pay_mock_acct"}, timeout=60)
    assert v.status_code == 200

    tb_after = s.get(f"{API}/accounting/reports/trial-balance", headers=admin_headers, timeout=20).json()
    after_total = tb_after["total_debit"]
    # Auto-posted: razorpay settlement debit increased by 777
    assert after_total >= before_total + 777 - 0.01, f"TB did not auto-post donation: {before_total} -> {after_total}"
    # And TB still balanced
    assert round(tb_after["total_debit"], 2) == round(tb_after["total_credit"], 2)
