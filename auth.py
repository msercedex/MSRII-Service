import os
import hmac
import json
import base64
import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from fastapi import Header, HTTPException, status
from db import get_connection, MONTHLY_FEE_GBP

AUTH_SECRET_KEY = os.getenv("AUTH_SECRET_KEY", "").strip()
if not AUTH_SECRET_KEY:
    AUTH_SECRET_KEY = secrets.token_hex(32)

ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "").strip().lower()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
TOKEN_TTL_DAYS = 14


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return f"{salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        salt, hex_hash = stored_hash.split("$", 1)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
        return hmac.compare_digest(dk.hex(), hex_hash)
    except Exception:
        return False


def create_access_token(user_id: int, role: str) -> str:
    exp = int((datetime.now(timezone.utc) + timedelta(days=TOKEN_TTL_DAYS)).timestamp())
    payload = {"sub": user_id, "role": role, "exp": exp}
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii").rstrip("=")
    sig = hmac.new(AUTH_SECRET_KEY.encode("utf-8"), payload_b64.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload_b64}.{sig}"


def decode_access_token(token: str) -> dict | None:
    try:
        payload_b64, sig = token.split(".", 1)
        expected_sig = hmac.new(AUTH_SECRET_KEY.encode("utf-8"), payload_b64.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        padded = payload_b64 + "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(datetime.now(timezone.utc).timestamp()):
            return None
        return payload
    except Exception:
        return None


def seed_admin_if_configured():
    if not ADMIN_EMAIL or not ADMIN_PASSWORD:
        return
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, role FROM users WHERE LOWER(email) = %s", (ADMIN_EMAIL,))
            existing = cur.fetchone()
            if existing:
                if existing["role"] != "admin":
                    cur.execute("UPDATE users SET role = 'admin' WHERE id = %s", (existing["id"],))
            else:
                cur.execute(
                    """
                    INSERT INTO users (
                        email, password_hash, role, business_name, contact_name, monthly_fee_gbp
                    )
                    VALUES (%s, %s, 'admin', 'MSR Marketing', 'Matiss Sobolevskis', %s)
                    """,
                    (ADMIN_EMAIL, hash_password(ADMIN_PASSWORD), MONTHLY_FEE_GBP),
                )
        conn.commit()


def get_current_user(authorization: str | None = Header(default=None)) -> dict:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")
    token = authorization.split(" ", 1)[1].strip()
    claims = decode_access_token(token)
    if not claims or "sub" not in claims:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired session token.")

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, email, role, business_name, contact_name, phone,
                       stripe_customer_id, has_payment_method, free_test_used,
                       free_item_credits, monthly_fee_gbp, parts_processed,
                       batches_processed, per_part_earned_gbp, total_earned_gbp,
                       created_at
                FROM users
                WHERE id = %s
                """,
                (int(claims["sub"]),),
            )
            user = cur.fetchone()
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Account not found.")
    return dict(user)


def require_admin(current_user: dict) -> dict:
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required.")
    return current_user
