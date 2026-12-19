import os
import secrets
import uuid
import shutil
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional
from contextlib import asynccontextmanager

import stripe
from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, EmailStr
from starlette.background import BackgroundTask

from processor import run_batch
from db import (
    DEFAULT_FREE_ITEM_CREDITS,
    MONTHLY_FEE_GBP,
    PER_PART_RATE_GBP,
    compute_time_saved,
    consume_free_item_credits_up_to,
    consume_paid_batch_session,
    get_connection,
    get_paid_batch_session,
    grant_free_item_credits,
    init_db,
    record_batch_usage,
    upsert_paid_batch_session,
)
from auth import (
    create_access_token,
    get_current_user,
    hash_password,
    require_admin,
    seed_admin_if_configured,
    verify_password,
)
from mailer import send_verification_email, send_welcome_email


def _get_stripe_secret() -> str:
    return (os.getenv("STRIPE_SECRET_KEY") or "").strip()


def _get_price_per_part_gbp() -> float:
    raw = (os.getenv("PRICE_PER_PART_GBP") or "").strip()
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    return float(PER_PART_RATE_GBP)


def _get_frontend_url() -> str:
    raw = (
        os.getenv("APP_FRONTEND_URL")
        or os.getenv("FRONTEND_URL")
        or "https://msrii.autoaimachine.bid"
    )
    return raw.strip().rstrip("/")


def _get_backend_public_url(request: Optional[Request] = None) -> str:
    raw = (os.getenv("BACKEND_PUBLIC_URL") or "").strip().rstrip("/")
    if raw:
        return raw
    if request is not None:
        return str(request.base_url).rstrip("/")
    return "https://msrii-service.onrender.com"


def _issue_verification_token() -> tuple[str, datetime]:
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(hours=24)
    return token, expires_at


BATCH_JOBS: dict[str, dict] = {}
BATCH_JOBS_LOCK = threading.Lock()


def _update_job(job_id: str, **fields):
    with BATCH_JOBS_LOCK:
        job = BATCH_JOBS.get(job_id)
        if job is not None:
            job.update(fields)


def sync_admin_from_env():
    admin_email = (os.getenv("ADMIN_EMAIL") or "").strip().lower()
    admin_password = os.getenv("ADMIN_PASSWORD") or ""
    if not admin_email or not admin_password:
        return

    pw_hash = hash_password(admin_password)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM users WHERE LOWER(email) = %s", (admin_email,))
            existing = cur.fetchone()
            if existing:
                cur.execute(
                    """
                    UPDATE users
                    SET role = 'admin',
                        password_hash = %s,
                        email_verified = TRUE,
                        email_verification_token = NULL,
                        email_verification_expires_at = NULL
                    WHERE id = %s
                    """,
                    (pw_hash, existing["id"]),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO users (
                        email, password_hash, role, business_name, contact_name, phone,
                        email_verified, free_item_credits, monthly_fee_gbp
                    )
                    VALUES (%s, %s, 'admin', 'MSR Marketing', 'Super Admin', '', TRUE, 0, 0.0)
                    """,
                    (admin_email, pw_hash),
                )
        conn.commit()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    seed_admin_if_configured()
    sync_admin_from_env()
    yield


app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[
        "X-Parts-Processed",
        "X-Time-Saved-Range",
        "X-Batch-Charge-GBP",
    ],
)


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str
    business_name: str = ""
    contact_name: str = ""
    phone: str = ""


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class ResendVerificationRequest(BaseModel):
    email: EmailStr


class ProfileUpdateRequest(BaseModel):
    business_name: str = ""
    contact_name: str = ""
    phone: str = ""


class CheckoutBatchRequest(BaseModel):
    parts_count: int


class GrantCreditsRequest(BaseModel):
    credits: int


def _build_user_profile_payload(user_row: dict) -> dict:
    parts_count = int(user_row.get("parts_processed") or 0)
    batches_count = int(user_row.get("batches_processed") or 0)
    free_test_used = bool(user_row.get("free_test_used"))
    free_item_credits = int(user_row.get("free_item_credits") or 0)
    per_part_earned = float(user_row.get("per_part_earned_gbp") or 0.0)
    monthly_fee = float(user_row.get("monthly_fee_gbp") or MONTHLY_FEE_GBP)
    total_earned = float(user_row.get("total_earned_gbp") or per_part_earned)
    is_admin = (user_row.get("role") or "").lower() == "admin"

    return {
        "id": user_row["id"],
        "email": user_row["email"],
        "role": user_row["role"],
        "email_verified": bool(user_row.get("email_verified")) or is_admin,
        "business_name": user_row.get("business_name") or "",
        "contact_name": user_row.get("contact_name") or "",
        "phone": user_row.get("phone") or "",
        "stripe_customer_id": user_row.get("stripe_customer_id"),
        "has_payment_method": bool(user_row.get("has_payment_method")),
        "free_test_used": free_test_used,
        "free_test_eligible": (not is_admin) and free_item_credits > 0,
        "free_test_max_items": DEFAULT_FREE_ITEM_CREDITS,
        "free_item_credits": free_item_credits,
        "price_per_part_gbp": round(_get_price_per_part_gbp(), 2),
        "monthly_fee_gbp": round(monthly_fee, 2),
        "parts_processed": parts_count,
        "batches_processed": batches_count,
        "per_part_earned_gbp": round(per_part_earned, 2),
        "total_earned_gbp": round(total_earned, 2),
        "time_saved": compute_time_saved(parts_count),
    }


def _create_batch_checkout_session(
    user: dict,
    parts_count: int,
    billable_count: Optional[int] = None,
) -> dict:
    secret = _get_stripe_secret()
    if not secret:
        raise HTTPException(
            status_code=501,
            detail="Stripe is not configured on the server yet (missing STRIPE_SECRET_KEY).",
        )

    total_parts = int(parts_count)
    charge_qty = int(billable_count if billable_count is not None else parts_count)
    if total_parts < 1 or total_parts > 500 or charge_qty < 1 or charge_qty > 500:
        raise HTTPException(status_code=400, detail="Item count must be between 1 and 500.")

    unit_rate = _get_price_per_part_gbp()
    unit_amount_pence = int(round(unit_rate * 100))
    amount_gbp = round((unit_amount_pence * charge_qty) / 100, 2)
    frontend_url = _get_frontend_url()

    description = (
        f"Batch of {total_parts} items minus free credits ({charge_qty} billable)"
        if charge_qty != total_parts
        else "eBay CSV batch processing credit (consumed on download)"
    )

    stripe.api_key = secret
    params = {
        "mode": "payment",
        "customer_email": None if user.get("stripe_customer_id") else user["email"],
        "line_items": [
            {
                "price_data": {
                    "currency": "gbp",
                    "unit_amount": unit_amount_pence,
                    "product_data": {
                        "name": f"MSR Inventory Intelligence Batch ({charge_qty} billable items)",
                        "description": description,
                    },
                },
                "quantity": charge_qty,
            }
        ],
        "metadata": {
            "user_id": str(user["id"]),
            "parts_count": str(charge_qty),
            "batch_parts_count": str(total_parts),
            "amount_gbp": f"{amount_gbp:.2f}",
        },
        "success_url": f"{frontend_url}/?paid_session={{CHECKOUT_SESSION_ID}}",
        "cancel_url": f"{frontend_url}/?billing_cancelled=1",
    }
    if user.get("stripe_customer_id"):
        params["customer"] = user["stripe_customer_id"]

    session = stripe.checkout.Session.create(**params)
    return {
        "session_id": session.id,
        "checkout_url": session.url,
        "parts_count": total_parts,
        "billable_count": charge_qty,
        "amount_gbp": amount_gbp,
    }


@app.get("/health")
def health_check():
    return {"status": "ok"}


@app.post("/api/auth/register")
def register(payload: RegisterRequest, request: Request):
    email = payload.email.strip().lower()
    if len(payload.password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters.")

    clean_business = payload.business_name.strip()
    clean_contact = payload.contact_name.strip()
    verification_token, expires_at = _issue_verification_token()

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM users WHERE LOWER(email) = %s", (email,))
            if cur.fetchone():
                raise HTTPException(status_code=409, detail="An account with that email already exists.")

            cur.execute(
                """
                INSERT INTO users (
                    email, password_hash, role, business_name, contact_name, phone,
                    email_verified, email_verification_token, email_verification_expires_at,
                    free_item_credits, monthly_fee_gbp
                )
                VALUES (%s, %s, 'user', %s, %s, %s, FALSE, %s, %s, %s, %s)
                RETURNING id, email, role, email_verified, business_name, contact_name, phone,
                          stripe_customer_id, has_payment_method, free_test_used,
                          free_item_credits, monthly_fee_gbp, parts_processed,
                          batches_processed, per_part_earned_gbp, total_earned_gbp
                """,
                (
                    email,
                    hash_password(payload.password),
                    clean_business,
                    clean_contact,
                    payload.phone.strip(),
                    verification_token,
                    expires_at,
                    DEFAULT_FREE_ITEM_CREDITS,
                    MONTHLY_FEE_GBP,
                ),
            )
            created = cur.fetchone()
        conn.commit()

    verify_url = f"{_get_backend_public_url(request)}/api/auth/verify-email?token={verification_token}"
    sent = send_verification_email(
        to_email=email,
        verify_url=verify_url,
        contact_name=clean_contact,
        business_name=clean_business,
    )

    return {
        "requires_verification": True,
        "email_sent": bool(sent),
        "message": (
            "Account created. Please check your inbox and click the verification link "
            "(valid for 24 hours) before signing in."
        ),
        "user": _build_user_profile_payload(created),
    }


@app.get("/api/auth/verify-email")
def verify_email(token: str = ""):
    frontend_url = _get_frontend_url()
    clean_token = (token or "").strip()
    if not clean_token:
        return RedirectResponse(url=f"{frontend_url}/?verified=invalid", status_code=302)

    now = datetime.now(timezone.utc)
    welcome_payload = None

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, email, email_verified, email_verification_expires_at,
                       contact_name, business_name
                FROM users
                WHERE email_verification_token = %s
                """,
                (clean_token,),
            )
            user = cur.fetchone()
            if not user:
                return RedirectResponse(url=f"{frontend_url}/?verified=invalid", status_code=302)

            expires_at = user.get("email_verification_expires_at")
            if expires_at is not None:
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=timezone.utc)
                if expires_at < now:
                    return RedirectResponse(url=f"{frontend_url}/?verified=expired", status_code=302)

            already_verified = bool(user.get("email_verified"))
            cur.execute(
                """
                UPDATE users
                SET email_verified = TRUE,
                    email_verification_token = NULL,
                    email_verification_expires_at = NULL
                WHERE id = %s
                """,
                (user["id"],),
            )
            if not already_verified:
                welcome_payload = {
                    "email": user["email"],
                    "contact_name": user.get("contact_name") or "",
                    "business_name": user.get("business_name") or "",
                }
        conn.commit()

    if welcome_payload:
        send_welcome_email(
            to_email=welcome_payload["email"],
            contact_name=welcome_payload["contact_name"],
            business_name=welcome_payload["business_name"],
        )

    return RedirectResponse(url=f"{frontend_url}/?verified=1", status_code=302)


@app.post("/api/auth/resend-verification")
def resend_verification(payload: ResendVerificationRequest, request: Request):
    email = payload.email.strip().lower()
    verification_token, expires_at = _issue_verification_token()
    user_to_notify = None

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, email, role, email_verified, contact_name, business_name
                FROM users
                WHERE LOWER(email) = %s
                """,
                (email,),
            )
            user = cur.fetchone()
            if user and (user.get("role") or "").lower() != "admin" and not user.get("email_verified"):
                cur.execute(
                    """
                    UPDATE users
                    SET email_verification_token = %s,
                        email_verification_expires_at = %s
                    WHERE id = %s
                    """,
                    (verification_token, expires_at, user["id"]),
                )
                user_to_notify = user
        conn.commit()

    if user_to_notify:
        verify_url = f"{_get_backend_public_url(request)}/api/auth/verify-email?token={verification_token}"
        send_verification_email(
            to_email=user_to_notify["email"],
            verify_url=verify_url,
            contact_name=user_to_notify.get("contact_name") or "",
            business_name=user_to_notify.get("business_name") or "",
        )

    return {
        "message": "If an unverified account exists for that email, a new 24-hour verification link has been sent."
    }


@app.post("/api/auth/login")
def login(payload: LoginRequest):
    email = payload.email.strip().lower()
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM users WHERE LOWER(email) = %s", (email,))
            user = cur.fetchone()

    if not user or not verify_password(payload.password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid email or password.")

    is_admin = (user.get("role") or "").lower() == "admin"
    if not is_admin and not bool(user.get("email_verified")):
        raise HTTPException(
            status_code=403,
            detail="Please verify your email address before signing in. Use Resend Verification if needed.",
        )

    token = create_access_token(user["id"], user["role"])
    return {"token": token, "user": _build_user_profile_payload(user)}


@app.get("/api/auth/me")
def get_me(current_user: dict = Depends(get_current_user)):
    return {"user": _build_user_profile_payload(current_user)}


@app.put("/api/auth/me")
def update_me(payload: ProfileUpdateRequest, current_user: dict = Depends(get_current_user)):
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE users
                SET business_name = %s,
                    contact_name = %s,
                    phone = %s
                WHERE id = %s
                RETURNING id, email, role, email_verified, business_name, contact_name, phone,
                          stripe_customer_id, has_payment_method, free_test_used,
                          free_item_credits, monthly_fee_gbp, parts_processed,
                          batches_processed, per_part_earned_gbp, total_earned_gbp
                """,
                (
                    payload.business_name.strip(),
                    payload.contact_name.strip(),
                    payload.phone.strip(),
                    current_user["id"],
                ),
            )
            updated = cur.fetchone()
        conn.commit()

    return {"user": _build_user_profile_payload(updated)}


@app.post("/api/billing/checkout-batch")
def create_checkout_batch(
    payload: CheckoutBatchRequest,
    current_user: dict = Depends(get_current_user),
):
    is_admin = (current_user.get("role") or "").lower() == "admin"
    available_credits = 0 if is_admin else max(0, int(current_user.get("free_item_credits") or 0))
    billable_count = max(0, int(payload.parts_count) - available_credits)
    if billable_count == 0:
        return {
            "session_id": None,
            "checkout_url": None,
            "parts_count": int(payload.parts_count),
            "billable_count": 0,
            "amount_gbp": 0.0,
            "covered_by_credits": True,
        }
    return _create_batch_checkout_session(
        current_user,
        parts_count=payload.parts_count,
        billable_count=billable_count,
    )


@app.post("/api/billing/setup-intent")
def create_billing_setup(
    parts_count: int = 5,
    current_user: dict = Depends(get_current_user),
):
    return _create_batch_checkout_session(current_user, parts_count=parts_count)


@app.post("/api/billing/webhook")
async def stripe_webhook(request: Request):
    webhook_secret = (os.getenv("STRIPE_WEBHOOK_SECRET") or "").strip()
    if not webhook_secret:
        raise HTTPException(status_code=500, detail="STRIPE_WEBHOOK_SECRET is not configured.")

    payload = await request.body()
    sig_header = request.headers.get("stripe-signature", "")
    secret = _get_stripe_secret()
    if secret:
        stripe.api_key = secret

    try:
        event = stripe.Webhook.construct_event(payload, sig_header, webhook_secret)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid webhook signature: {exc}")

    event_type = event.get("type")
    if event_type in {"checkout.session.completed", "checkout.session.async_payment_succeeded"}:
        session = event["data"]["object"]
        if session.get("payment_status") == "paid":
            metadata = session.get("metadata") or {}
            user_id_raw = metadata.get("user_id")
            parts_raw = metadata.get("parts_count")
            if user_id_raw and parts_raw:
                try:
                    user_id = int(user_id_raw)
                    parts_count = int(parts_raw)
                except ValueError:
                    return {"received": True}

                amount_total = session.get("amount_total")
                amount_gbp = (
                    round(float(amount_total) / 100.0, 2)
                    if amount_total is not None
                    else round(parts_count * _get_price_per_part_gbp(), 2)
                )
                customer_id = session.get("customer")
                upsert_paid_batch_session(
                    session_id=session["id"],
                    user_id=user_id,
                    parts_count=parts_count,
                    amount_gbp=amount_gbp,
                    stripe_customer_id=customer_id,
                )

    return {"received": True}


@app.post("/api/admin/users/{user_id}/grant-credits")
def admin_grant_credits(
    user_id: int,
    payload: GrantCreditsRequest,
    current_user: dict = Depends(get_current_user),
):
    require_admin(current_user)
    if payload.credits < 1 or payload.credits > 10000:
        raise HTTPException(status_code=400, detail="credits must be between 1 and 10000.")

    updated = grant_free_item_credits(user_id, payload.credits)
    if not updated:
        raise HTTPException(status_code=404, detail="User not found.")

    return {
        "user_id": updated["id"],
        "email": updated["email"],
        "free_item_credits": int(updated["free_item_credits"]),
    }


@app.get("/api/admin/overview")
def admin_overview(current_user: dict = Depends(get_current_user)):
    require_admin(current_user)

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, email, role, email_verified, business_name, contact_name, phone,
                       stripe_customer_id, has_payment_method, free_test_used,
                       free_item_credits, monthly_fee_gbp, parts_processed,
                       batches_processed, per_part_earned_gbp, total_earned_gbp,
                       created_at
                FROM users
                WHERE role != 'admin'
                ORDER BY total_earned_gbp DESC, parts_processed DESC, id ASC
                """
            )
            users_rows = cur.fetchall()

            cur.execute(
                """
                SELECT user_id, make, model, engine, parts_count, batches_count, last_used_at
                FROM vehicle_usage
                ORDER BY parts_count DESC, last_used_at DESC
                """
            )
            vehicle_rows = cur.fetchall()

    vehicles_by_user: dict[int, list[dict]] = {}
    for v in vehicle_rows:
        uid = v["user_id"]
        vehicles_by_user.setdefault(uid, []).append({
            "make": v["make"],
            "model": v["model"],
            "engine": v["engine"] or "",
            "parts_count": int(v["parts_count"] or 0),
            "batches_count": int(v["batches_count"] or 0),
        })

    accounts = []
    total_parts = 0
    total_per_part_earned = 0.0
    total_monthly_fees = 0.0
    total_earned = 0.0

    for u in users_rows:
        parts_count = int(u.get("parts_processed") or 0)
        per_part_val = float(u.get("per_part_earned_gbp") or 0.0)
        monthly_val = float(u.get("monthly_fee_gbp") or MONTHLY_FEE_GBP)
        earned_val = float(u.get("total_earned_gbp") or per_part_val)

        total_parts += parts_count
        total_per_part_earned += per_part_val
        total_monthly_fees += monthly_val
        total_earned += earned_val

        accounts.append({
            "id": u["id"],
            "email": u["email"],
            "email_verified": bool(u.get("email_verified")),
            "business_name": u.get("business_name") or "",
            "contact_name": u.get("contact_name") or "",
            "phone": u.get("phone") or "",
            "has_payment_method": bool(u.get("has_payment_method")),
            "free_test_used": bool(u.get("free_test_used")),
            "free_item_credits": int(u.get("free_item_credits") or 0),
            "stripe_customer_id": u.get("stripe_customer_id"),
            "parts_processed": parts_count,
            "batches_processed": int(u.get("batches_processed") or 0),
            "time_saved": compute_time_saved(parts_count),
            "per_part_earned_gbp": round(per_part_val, 2),
            "monthly_fee_gbp": round(monthly_val, 2),
            "total_earned_gbp": round(earned_val, 2),
            "vehicles_used": vehicles_by_user.get(u["id"], []),
        })

    return {
        "summary": {
            "total_accounts": len(accounts),
            "total_parts_processed": total_parts,
            "total_time_saved": compute_time_saved(total_parts),
            "total_per_part_earned_gbp": round(total_per_part_earned, 2),
            "total_monthly_fees_gbp": round(total_monthly_fees, 2),
            "total_earned_gbp": round(total_earned, 2),
        },
        "accounts": accounts,
    }


def _run_batch_job_worker(job_id: str):
    with BATCH_JOBS_LOCK:
        job = BATCH_JOBS.get(job_id)
        if not job:
            return
        job_dir = Path(job["job_dir"])
        input_dir = Path(job["input_dir"])
        csv_path = Path(job["csv_path"])
        params = dict(job["params"])

    def on_progress(percent: int, stage: str, completed: int, total: int):
        _update_job(
            job_id,
            percent=percent,
            stage=stage,
            completed=completed,
            total=total,
        )

    try:
        _, parts_count = run_batch(
            input_dir=input_dir,
            output_csv=csv_path,
            make=params["make"],
            model=params["model"],
            engine=params["engine"],
            business_name=params["business_name"],
            shipping_policy=params["shipping_policy"],
            schedule_delay=params["schedule_delay"],
            auto_pricing=params["auto_pricing"],
            pricing_mode=params["pricing_mode"],
            log_callback=print,
            progress_callback=on_progress,
        )
        _update_job(
            job_id,
            status="completed",
            percent=100,
            stage="CSV ready for download.",
            parts_count=int(parts_count or 0),
        )
    except Exception as exc:
        shutil.rmtree(job_dir, ignore_errors=True)
        _update_job(
            job_id,
            status="failed",
            percent=100,
            stage="Batch processing failed.",
            error=str(exc),
        )


@app.post("/api/process-batch")
async def process_batch(
    background_tasks: BackgroundTasks,
    business_name: str = Form(""),
    shipping_policy: str = Form("GSP_AUTO"),
    schedule_delay: str = Form("2w"),
    auto_pricing: str = Form("false"),
    pricing_mode: str = Form("mid"),
    make: str = Form(...),
    model: str = Form(...),
    engine: Optional[str] = Form(None),
    paid_session_id: Optional[str] = Form(None),
    files: List[UploadFile] = File(...),
    current_user: dict = Depends(get_current_user),
):
    if not files:
        raise HTTPException(status_code=400, detail="No images uploaded.")

    uploaded_count = len(files)
    is_admin = (current_user.get("role") or "").lower() == "admin"
    available_credits = 0 if is_admin else max(0, int(current_user.get("free_item_credits") or 0))
    credits_to_use = min(uploaded_count, available_credits)
    billable_count = 0 if is_admin else max(0, uploaded_count - credits_to_use)
    clean_session_id = (paid_session_id or "").strip()

    if billable_count > 0:
        if not clean_session_id:
            checkout_info = None
            if _get_stripe_secret():
                try:
                    checkout_info = _create_batch_checkout_session(
                        current_user,
                        parts_count=uploaded_count,
                        billable_count=billable_count,
                    )
                except HTTPException:
                    checkout_info = None
            return JSONResponse(
                status_code=402,
                content={
                    "detail": (
                        f"Batch has {uploaded_count} items ({credits_to_use} covered by free credits, "
                        f"{billable_count} require payment)."
                    ),
                    "reason": "payment_required",
                    "parts_count": uploaded_count,
                    "credits_to_use": credits_to_use,
                    "billable_count": billable_count,
                    "free_item_credits": available_credits,
                    "checkout_url": checkout_info["checkout_url"] if checkout_info else None,
                    "session_id": checkout_info["session_id"] if checkout_info else None,
                },
            )

        paid_session = get_paid_batch_session(clean_session_id, current_user["id"])
        if not paid_session or paid_session.get("consumed"):
            raise HTTPException(
                status_code=402,
                detail="Paid checkout session was not confirmed by webhook or has already been used.",
            )
        if int(paid_session.get("parts_count") or 0) < billable_count:
            raise HTTPException(
                status_code=402,
                detail=f"Paid session covers {paid_session['parts_count']} billable items, but {billable_count} are needed.",
            )

    job_id = uuid.uuid4().hex
    job_dir = Path(tempfile.mkdtemp(prefix="msr_batch_"))
    input_dir = job_dir / "photos"
    input_dir.mkdir(parents=True, exist_ok=True)

    for idx, upload in enumerate(files):
        safe_name = f"{idx:04d}_{Path(upload.filename or 'photo.jpg').name}"
        dest = input_dir / safe_name
        with dest.open("wb") as out:
            shutil.copyfileobj(upload.file, out)

    csv_path = job_dir / "eBay_Scheduled_Listings_Upload.csv"
    use_auto_pricing = auto_pricing.strip().lower() in {"1", "true", "yes", "on"}
    effective_business_name = (business_name or "").strip() or (current_user.get("business_name") or "")

    with BATCH_JOBS_LOCK:
        BATCH_JOBS[job_id] = {
            "job_id": job_id,
            "user_id": int(current_user["id"]),
            "is_admin": is_admin,
            "available_credits": available_credits,
            "paid_session_id": clean_session_id,
            "job_dir": str(job_dir),
            "input_dir": str(input_dir),
            "csv_path": str(csv_path),
            "status": "running",
            "percent": 1,
            "stage": "Queued for processing...",
            "completed": 0,
            "total": uploaded_count,
            "parts_count": 0,
            "settled": False,
            "error": None,
            "params": {
                "make": make,
                "model": model,
                "engine": engine,
                "business_name": effective_business_name,
                "shipping_policy": shipping_policy,
                "schedule_delay": schedule_delay,
                "auto_pricing": use_auto_pricing,
                "pricing_mode": pricing_mode,
            },
        }

    background_tasks.add_task(_run_batch_job_worker, job_id)

    return JSONResponse(
        status_code=202,
        content={
            "job_id": job_id,
            "status": "running",
            "percent": 1,
            "stage": "Queued for processing...",
        },
    )


@app.get("/api/batch-jobs/{job_id}")
def get_batch_job_status(job_id: str, current_user: dict = Depends(get_current_user)):
    with BATCH_JOBS_LOCK:
        job = BATCH_JOBS.get(job_id)
        if not job or int(job["user_id"]) != int(current_user["id"]):
            raise HTTPException(status_code=404, detail="Batch job not found.")
        return {
            "job_id": job["job_id"],
            "status": job["status"],
            "percent": job["percent"],
            "stage": job["stage"],
            "completed": job["completed"],
            "total": job["total"],
            "parts_count": job["parts_count"],
            "error": job["error"],
        }


@app.get("/api/batch-jobs/{job_id}/download")
def download_batch_job_csv(job_id: str, current_user: dict = Depends(get_current_user)):
    with BATCH_JOBS_LOCK:
        job = BATCH_JOBS.get(job_id)
        if not job or int(job["user_id"]) != int(current_user["id"]):
            raise HTTPException(status_code=404, detail="Batch job not found.")
        status_val = job["status"]
        csv_path = Path(job["csv_path"])
        job_dir = Path(job["job_dir"])
        detected_parts = int(job["parts_count"] or 0)
        is_admin = bool(job["is_admin"])
        available_credits = int(job["available_credits"] or 0)
        clean_session_id = job["paid_session_id"]
        params = dict(job["params"])
        already_settled = bool(job["settled"])

    if status_val == "failed":
        raise HTTPException(status_code=500, detail=job.get("error") or "Batch processing failed.")
    if status_val != "completed" or not csv_path.exists():
        raise HTTPException(status_code=409, detail="Batch job is not finished yet.")

    actual_credits_to_use = 0 if is_admin else min(detected_parts, available_credits)
    actual_billable_parts = 0 if is_admin else max(0, detected_parts - actual_credits_to_use)
    paid_session = None

    if actual_billable_parts > 0 and not already_settled:
        if not clean_session_id:
            raise HTTPException(
                status_code=402,
                detail=(
                    f"Batch detected {detected_parts} parts ({actual_billable_parts} beyond your "
                    f"{available_credits} free credits), requiring payment."
                ),
            )
        paid_session = get_paid_batch_session(clean_session_id, current_user["id"])
        if not paid_session or paid_session.get("consumed"):
            raise HTTPException(
                status_code=402,
                detail="Paid checkout session was not confirmed by webhook or has already been used.",
            )
        if int(paid_session.get("parts_count") or 0) < actual_billable_parts:
            raise HTTPException(
                status_code=402,
                detail=(
                    f"Batch detected {detected_parts} parts ({actual_billable_parts} billable), "
                    f"which exceeds your paid session allowance of {paid_session['parts_count']}."
                ),
            )

    if not already_settled:
        credit_result = (
            {"used": 0, "remaining": available_credits}
            if is_admin
            else consume_free_item_credits_up_to(current_user["id"], detected_parts)
        )
        usage_result = record_batch_usage(
            user_id=current_user["id"],
            make=params["make"],
            model=params["model"],
            engine=params["engine"],
            parts_count=detected_parts,
            auto_pricing=params["auto_pricing"],
            pricing_mode=params["pricing_mode"],
            mark_free_test_used=(not is_admin and credit_result["used"] > 0),
            billable_parts_count=actual_billable_parts,
            waive_charge=is_admin,
        )
        if paid_session:
            consume_paid_batch_session(paid_session["session_id"], current_user["id"])
        time_saved_range = (
            usage_result["user_stats"]["time_saved"]["range_label"]
            .replace("\u2013", "-")
            .replace("\u2014", "-")
            .encode("ascii", "ignore")
            .decode("ascii")
        )
        charge_str = f"{usage_result['per_part_charge_gbp']:.2f}"
        _update_job(
            job_id,
            settled=True,
            time_saved_range=time_saved_range,
            charge_str=charge_str,
        )
    else:
        with BATCH_JOBS_LOCK:
            job = BATCH_JOBS.get(job_id) or {}
            time_saved_range = job.get("time_saved_range") or "0.0-0.0 mins"
            charge_str = job.get("charge_str") or "0.00"

    headers = {
        "X-Parts-Processed": str(detected_parts),
        "X-Time-Saved-Range": time_saved_range,
        "X-Batch-Charge-GBP": charge_str,
    }
    return FileResponse(
        path=csv_path,
        media_type="text/csv",
        filename="eBay_Scheduled_Listings_Upload.csv",
        headers=headers,
        background=BackgroundTask(shutil.rmtree, job_dir, ignore_errors=True),
    )
