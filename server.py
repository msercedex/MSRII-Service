import os
import shutil
import tempfile
from pathlib import Path
from typing import List, Optional
from contextlib import asynccontextmanager

import stripe
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, EmailStr

from processor import run_batch
from db import (
    MONTHLY_FEE_GBP,
    PER_PART_RATE_GBP,
    compute_time_saved,
    consume_free_item_credits,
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

FREE_TEST_MAX_ITEMS = 5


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
    return (os.getenv("FRONTEND_URL") or "https://msrii.autoaimachine.bid").strip().rstrip("/")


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
                        password_hash = %s
                    WHERE id = %s
                    """,
                    (pw_hash, existing["id"]),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO users (
                        email, password_hash, role, business_name, contact_name, phone, monthly_fee_gbp
                    )
                    VALUES (%s, %s, 'admin', 'MSR Marketing', 'Super Admin', '', 0.0)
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
    free_test_eligible = (not is_admin) and (batches_count == 0) and (not free_test_used)

    return {
        "id": user_row["id"],
        "email": user_row["email"],
        "role": user_row["role"],
        "business_name": user_row.get("business_name") or "",
        "contact_name": user_row.get("contact_name") or "",
        "phone": user_row.get("phone") or "",
        "stripe_customer_id": user_row.get("stripe_customer_id"),
        "has_payment_method": bool(user_row.get("has_payment_method")),
        "free_test_used": free_test_used,
        "free_test_eligible": free_test_eligible,
        "free_test_max_items": FREE_TEST_MAX_ITEMS,
        "free_item_credits": free_item_credits,
        "price_per_part_gbp": round(_get_price_per_part_gbp(), 2),
        "monthly_fee_gbp": round(monthly_fee, 2),
        "parts_processed": parts_count,
        "batches_processed": batches_count,
        "per_part_earned_gbp": round(per_part_earned, 2),
        "total_earned_gbp": round(total_earned, 2),
        "time_saved": compute_time_saved(parts_count),
    }


def _create_batch_checkout_session(user: dict, parts_count: int) -> dict:
    secret = _get_stripe_secret()
    if not secret:
        raise HTTPException(
            status_code=501,
            detail="Stripe is not configured on the server yet (missing STRIPE_SECRET_KEY).",
        )

    count = int(parts_count)
    if count < 1 or count > 500:
        raise HTTPException(status_code=400, detail="parts_count must be between 1 and 500.")

    unit_rate = _get_price_per_part_gbp()
    unit_amount_pence = int(round(unit_rate * 100))
    amount_gbp = round((unit_amount_pence * count) / 100, 2)
    frontend_url = _get_frontend_url()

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
                        "name": f"MSR Inventory Intelligence Batch ({count} items)",
                        "description": "eBay CSV batch processing credit (consumed on download)",
                    },
                },
                "quantity": count,
            }
        ],
        "metadata": {
            "user_id": str(user["id"]),
            "parts_count": str(count),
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
        "parts_count": count,
        "amount_gbp": amount_gbp,
    }


@app.get("/health")
def health_check():
    return {"status": "ok"}


@app.post("/api/auth/register")
def register(payload: RegisterRequest):
    email = payload.email.strip().lower()
    if len(payload.password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters.")

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM users WHERE LOWER(email) = %s", (email,))
            if cur.fetchone():
                raise HTTPException(status_code=409, detail="An account with that email already exists.")

            cur.execute(
                """
                INSERT INTO users (
                    email, password_hash, role, business_name, contact_name, phone, monthly_fee_gbp
                )
                VALUES (%s, %s, 'user', %s, %s, %s, %s)
                RETURNING id, email, role, business_name, contact_name, phone,
                          stripe_customer_id, has_payment_method, free_test_used,
                          free_item_credits, monthly_fee_gbp, parts_processed,
                          batches_processed, per_part_earned_gbp, total_earned_gbp
                """,
                (
                    email,
                    hash_password(payload.password),
                    payload.business_name.strip(),
                    payload.contact_name.strip(),
                    payload.phone.strip(),
                    MONTHLY_FEE_GBP,
                ),
            )
            created = cur.fetchone()
        conn.commit()

    token = create_access_token(created["id"], created["role"])
    return {"token": token, "user": _build_user_profile_payload(created)}


@app.post("/api/auth/login")
def login(payload: LoginRequest):
    email = payload.email.strip().lower()
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM users WHERE LOWER(email) = %s", (email,))
            user = cur.fetchone()

    if not user or not verify_password(payload.password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid email or password.")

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
                RETURNING id, email, role, business_name, contact_name, phone,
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
    return _create_batch_checkout_session(current_user, payload.parts_count)


@app.post("/api/billing/setup-intent")
def create_billing_setup(
    parts_count: int = 5,
    current_user: dict = Depends(get_current_user),
):
    return _create_batch_checkout_session(current_user, parts_count)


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
                SELECT id, email, role, business_name, contact_name, phone,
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


@app.post("/api/process-batch")
async def process_batch(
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
    batches_count = int(current_user.get("batches_processed") or 0)
    free_test_used = bool(current_user.get("free_test_used"))
    free_item_credits = int(current_user.get("free_item_credits") or 0)

    is_free_test = (not is_admin) and (batches_count == 0) and (not free_test_used)
    used_gifted_credits = False
    paid_session = None

    if not is_admin:
        if is_free_test:
            if uploaded_count > FREE_TEST_MAX_ITEMS:
                checkout_info = None
                if _get_stripe_secret():
                    try:
                        checkout_info = _create_batch_checkout_session(current_user, uploaded_count)
                    except HTTPException:
                        checkout_info = None
                return JSONResponse(
                    status_code=402,
                    content={
                        "detail": f"Your first free test is limited to {FREE_TEST_MAX_ITEMS} items maximum. Payment is required for larger batches.",
                        "reason": "free_test_limit_exceeded",
                        "max_free_items": FREE_TEST_MAX_ITEMS,
                        "checkout_url": checkout_info["checkout_url"] if checkout_info else None,
                        "session_id": checkout_info["session_id"] if checkout_info else None,
                    },
                )
        elif free_item_credits >= uploaded_count:
            used_gifted_credits = True
        else:
            clean_session_id = (paid_session_id or "").strip()
            if not clean_session_id:
                checkout_info = None
                if _get_stripe_secret():
                    try:
                        checkout_info = _create_batch_checkout_session(current_user, uploaded_count)
                    except HTTPException:
                        checkout_info = None
                return JSONResponse(
                    status_code=402,
                    content={
                        "detail": "Payment is required before processing and downloading this batch.",
                        "reason": "payment_required",
                        "parts_count": uploaded_count,
                        "free_item_credits": free_item_credits,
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
            if int(paid_session.get("parts_count") or 0) < uploaded_count:
                raise HTTPException(
                    status_code=402,
                    detail=f"Paid session covers {paid_session['parts_count']} items, but {uploaded_count} were uploaded.",
                )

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

    try:
        _, parts_count = run_batch(
            input_dir=input_dir,
            output_csv=csv_path,
            make=make,
            model=model,
            engine=engine,
            business_name=effective_business_name,
            shipping_policy=shipping_policy,
            schedule_delay=schedule_delay,
            auto_pricing=use_auto_pricing,
            pricing_mode=pricing_mode,
            log_callback=print,
        )
        if used_gifted_credits and int(parts_count) > free_item_credits:
            raise HTTPException(
                status_code=402,
                detail=f"Batch detected {parts_count} parts, which exceeds your {free_item_credits} gifted free-item credits.",
            )
        if paid_session and int(parts_count) > int(paid_session.get("parts_count") or 0):
            raise HTTPException(
                status_code=402,
                detail=f"Batch detected {parts_count} parts, which exceeds your paid session allowance of {paid_session['parts_count']}.",
            )

        usage_result = record_batch_usage(
            user_id=current_user["id"],
            make=make,
            model=model,
            engine=engine,
            parts_count=parts_count,
            auto_pricing=use_auto_pricing,
            pricing_mode=pricing_mode,
            mark_free_test_used=is_free_test,
            waive_charge=(is_admin or is_free_test or used_gifted_credits),
        )
        if used_gifted_credits:
            consume_free_item_credits(current_user["id"], int(parts_count))
        elif paid_session:
            consume_paid_batch_session(paid_session["session_id"], current_user["id"])
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    time_saved_range = usage_result["user_stats"]["time_saved"]["range_label"]
    headers = {
        "X-Parts-Processed": str(parts_count),
        "X-Time-Saved-Range": time_saved_range,
        "X-Batch-Charge-GBP": f"{usage_result['per_part_charge_gbp']:.2f}",
    }
    return FileResponse(
        path=csv_path,
        media_type="text/csv",
        filename="eBay_Scheduled_Listings_Upload.csv",
        headers=headers,
    )
