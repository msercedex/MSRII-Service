import os
import shutil
import tempfile
from pathlib import Path
from typing import List, Optional
from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, EmailStr
from processor import run_batch
from db import (
    MONTHLY_FEE_GBP,
    compute_time_saved,
    get_connection,
    init_db,
    record_batch_usage,
)
from auth import (
    create_access_token,
    get_current_user,
    hash_password,
    require_admin,
    seed_admin_if_configured,
    verify_password,
)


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


def _build_user_profile_payload(user_row: dict) -> dict:
    parts_count = int(user_row.get("parts_processed") or 0)
    per_part_earned = float(user_row.get("per_part_earned_gbp") or 0.0)
    monthly_fee = float(user_row.get("monthly_fee_gbp") or MONTHLY_FEE_GBP)
    total_earned = float(user_row.get("total_earned_gbp") or per_part_earned)
    return {
        "id": user_row["id"],
        "email": user_row["email"],
        "role": user_row["role"],
        "business_name": user_row.get("business_name") or "",
        "contact_name": user_row.get("contact_name") or "",
        "phone": user_row.get("phone") or "",
        "stripe_customer_id": user_row.get("stripe_customer_id"),
        "has_payment_method": bool(user_row.get("has_payment_method")),
        "monthly_fee_gbp": round(monthly_fee, 2),
        "parts_processed": parts_count,
        "batches_processed": int(user_row.get("batches_processed") or 0),
        "per_part_earned_gbp": round(per_part_earned, 2),
        "total_earned_gbp": round(total_earned, 2),
        "time_saved": compute_time_saved(parts_count),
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
                          stripe_customer_id, has_payment_method, monthly_fee_gbp,
                          parts_processed, batches_processed, per_part_earned_gbp, total_earned_gbp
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
                          stripe_customer_id, has_payment_method, monthly_fee_gbp,
                          parts_processed, batches_processed, per_part_earned_gbp, total_earned_gbp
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


@app.post("/api/billing/setup-intent")
def create_billing_setup(current_user: dict = Depends(get_current_user)):
    stripe_secret = os.getenv("STRIPE_SECRET_KEY", "").strip()
    if not stripe_secret:
        raise HTTPException(
            status_code=501,
            detail="Stripe is not configured on the server yet (missing STRIPE_SECRET_KEY).",
        )
    raise HTTPException(
        status_code=501,
        detail="Stripe SetupIntent / Checkout session endpoint ready for STRIPE_SECRET_KEY wiring.",
    )


@app.get("/api/admin/overview")
def admin_overview(current_user: dict = Depends(get_current_user)):
    require_admin(current_user)

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, email, role, business_name, contact_name, phone,
                       stripe_customer_id, has_payment_method, monthly_fee_gbp,
                       parts_processed, batches_processed, per_part_earned_gbp,
                       total_earned_gbp, created_at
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
    files: List[UploadFile] = File(...),
    current_user: dict = Depends(get_current_user),
):
    if not files:
        raise HTTPException(status_code=400, detail="No images uploaded.")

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
        usage_result = record_batch_usage(
            user_id=current_user["id"],
            make=make,
            model=model,
            engine=engine,
            parts_count=parts_count,
            auto_pricing=use_auto_pricing,
            pricing_mode=pricing_mode,
        )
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
