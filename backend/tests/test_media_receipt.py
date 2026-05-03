"""Tests for new features: PDF receipts, gallery (photos/videos), documents, file proxy."""
import io
import os
import uuid
import struct
import zlib
import pytest
import requests

BASE_URL = os.environ.get('REACT_APP_BACKEND_URL', 'https://ahcct-ngo-portal.preview.emergentagent.com').rstrip('/')
API = f"{BASE_URL}/api"
ADMIN_EMAIL = "admin@adopthelplesschildren.com"
ADMIN_PASSWORD = "AHCCT@Admin2026"


def _png_1x1() -> bytes:
    """Build a valid 1x1 PNG."""
    sig = b'\x89PNG\r\n\x1a\n'
    def chunk(t, d):
        return struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d) & 0xffffffff)
    ihdr = chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0))
    raw = b'\x00\xff\x00\x00'  # filter byte + RGB
    idat = chunk(b'IDAT', zlib.compress(raw))
    iend = chunk(b'IEND', b'')
    return sig + ihdr + idat + iend


@pytest.fixture(scope="module")
def s():
    return requests.Session()


@pytest.fixture(scope="module")
def admin_headers(s):
    r = s.post(f"{API}/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}, timeout=15)
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['token']}"}


# ---------- Donation receipt PDF ----------
class TestDonationReceipt:
    def test_receipt_assigns_number_and_returns_pdf(self, s):
        c = s.post(f"{API}/donations/create", json={
            "purpose": "Education", "amount": 250, "donor_name": "TEST Receipt",
            "donor_email": "TEST_rcpt@example.com", "payment_method": "bank_transfer",
            "pan": "ABCDE1234F"
        }, timeout=15).json()
        did = c["donation"]["id"]

        v = s.post(f"{API}/donations/verify",
                   json={"donation_id": did, "gateway_payment_id": "pay_test_rcpt"}, timeout=90)
        assert v.status_code == 200, v.text
        body = v.json()
        rno = body["donation"].get("receipt_no")
        assert rno and rno.startswith(f"AHCCT/"), f"receipt_no missing/invalid: {rno}"
        # Format AHCCT/YYYY/NNNNN
        parts = rno.split("/")
        assert len(parts) == 3 and parts[0] == "AHCCT" and parts[1].isdigit() and len(parts[2]) == 5
        assert body.get("receipt_url") == f"/api/donations/{did}/receipt"

        # PDF bytes
        r = s.get(f"{API}/donations/{did}/receipt", timeout=30)
        assert r.status_code == 200
        assert r.headers.get("content-type", "").startswith("application/pdf")
        assert r.content[:4] == b"%PDF", "Response is not a PDF"
        assert len(r.content) > 1000

    def test_receipt_404_when_not_found(self, s):
        r = s.get(f"{API}/donations/{uuid.uuid4()}/receipt", timeout=10)
        assert r.status_code == 404

    def test_receipt_400_when_pending(self, s):
        c = s.post(f"{API}/donations/create", json={
            "purpose": "Healthcare", "amount": 100, "donor_name": "TEST Pending",
            "donor_email": "TEST_p@example.com", "payment_method": "razorpay"
        }, timeout=15).json()
        r = s.get(f"{API}/donations/{c['donation']['id']}/receipt", timeout=10)
        assert r.status_code == 400


# ---------- Admin media upload (photo & document) ----------
class TestAdminMediaUpload:
    def test_upload_requires_admin(self, s):
        r = s.post(f"{API}/admin/media/upload",
                   files={"file": ("a.png", _png_1x1(), "image/png")},
                   data={"kind": "photo"}, timeout=20)
        assert r.status_code == 401

    def test_photo_rejects_non_image(self, s, admin_headers):
        r = s.post(f"{API}/admin/media/upload", headers=admin_headers,
                   files={"file": ("a.txt", b"not an image", "text/plain")},
                   data={"kind": "photo"}, timeout=20)
        assert r.status_code == 400

    def test_document_rejects_non_pdf(self, s, admin_headers):
        r = s.post(f"{API}/admin/media/upload", headers=admin_headers,
                   files={"file": ("a.png", _png_1x1(), "image/png")},
                   data={"kind": "document"}, timeout=20)
        assert r.status_code == 400

    def test_invalid_kind(self, s, admin_headers):
        r = s.post(f"{API}/admin/media/upload", headers=admin_headers,
                   files={"file": ("a.png", _png_1x1(), "image/png")},
                   data={"kind": "blah"}, timeout=20)
        assert r.status_code == 400

    def test_photo_upload_persists_and_serves(self, s, admin_headers):
        png = _png_1x1()
        r = s.post(f"{API}/admin/media/upload", headers=admin_headers,
                   files={"file": ("TEST_pix.png", png, "image/png")},
                   data={"kind": "photo", "title": "TEST Photo", "description": "t"}, timeout=60)
        if r.status_code == 503:
            pytest.skip("Object storage unavailable in this environment")
        assert r.status_code == 200, r.text
        rec = r.json()
        assert rec["kind"] == "photo" and rec["public_url"].startswith("/api/files/")
        assert rec["is_deleted"] is False
        assert rec["content_type"] == "image/png"

        # Public list
        photos = s.get(f"{API}/gallery/photos", timeout=15).json()
        assert any(p["id"] == rec["id"] for p in photos)

        # Proxy serves bytes (public)
        path = rec["public_url"].replace("/api/files/", "")
        f = s.get(f"{API}/files/{path}", timeout=30)
        assert f.status_code == 200
        assert f.content == png
        assert f.headers.get("content-type", "").startswith("image/png")

        # Soft delete
        d = s.delete(f"{API}/admin/media/{rec['id']}", headers=admin_headers, timeout=15)
        assert d.status_code == 200
        photos2 = s.get(f"{API}/gallery/photos", timeout=15).json()
        assert all(p["id"] != rec["id"] for p in photos2)

    def test_document_upload(self, s, admin_headers):
        pdf = b"%PDF-1.4\n%TEST\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"
        r = s.post(f"{API}/admin/media/upload", headers=admin_headers,
                   files={"file": ("TEST_d.pdf", pdf, "application/pdf")},
                   data={"kind": "document", "title": "TEST Doc"}, timeout=60)
        if r.status_code == 503:
            pytest.skip("Object storage unavailable")
        assert r.status_code == 200, r.text
        rec = r.json()
        assert rec["kind"] == "document"
        docs = s.get(f"{API}/documents", timeout=15).json()
        assert any(d["id"] == rec["id"] for d in docs)
        s.delete(f"{API}/admin/media/{rec['id']}", headers=admin_headers, timeout=15)


# ---------- Admin video (YouTube) ----------
class TestAdminVideo:
    def test_add_youtube_video(self, s, admin_headers):
        r = s.post(f"{API}/admin/media/video", headers=admin_headers, json={
            "title": "TEST AHCCT Intro",
            "youtube_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "description": "x"
        }, timeout=15)
        assert r.status_code == 200, r.text
        rec = r.json()
        assert rec["kind"] == "video"
        assert rec["youtube_id"] == "dQw4w9WgXcQ"
        assert rec["thumbnail_url"] and "dQw4w9WgXcQ" in rec["thumbnail_url"]

        videos = s.get(f"{API}/gallery/videos", timeout=15).json()
        assert any(v["id"] == rec["id"] for v in videos)

        # Cleanup
        s.delete(f"{API}/admin/media/{rec['id']}", headers=admin_headers, timeout=15)

    def test_youtube_short_url(self, s, admin_headers):
        r = s.post(f"{API}/admin/media/video", headers=admin_headers, json={
            "title": "TEST short", "youtube_url": "https://youtu.be/abcdefghijk"
        }, timeout=15)
        assert r.status_code == 200
        assert r.json()["youtube_id"] == "abcdefghijk"
        s.delete(f"{API}/admin/media/{r.json()['id']}", headers=admin_headers, timeout=15)


# ---------- Misc ----------
class TestMisc:
    def test_admin_overview_has_media_count(self, s, admin_headers):
        r = s.get(f"{API}/admin/overview", headers=admin_headers, timeout=10)
        assert r.status_code == 200
        assert "media_count" in r.json()

    def test_admin_media_delete_404(self, s, admin_headers):
        r = s.delete(f"{API}/admin/media/{uuid.uuid4()}", headers=admin_headers, timeout=10)
        assert r.status_code == 404

    def test_files_404_for_unknown_path(self, s):
        r = s.get(f"{API}/files/ahcct-ngo/photos/nonexistent.png", timeout=10)
        assert r.status_code == 404

    def test_public_lists_return_arrays(self, s):
        for path in ("gallery/photos", "gallery/videos", "documents"):
            r = s.get(f"{API}/{path}", timeout=10)
            assert r.status_code == 200
            assert isinstance(r.json(), list)
