import os
from datetime import datetime, timezone
import psycopg
from psycopg.rows import dict_row

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
PER_PART_RATE_GBP = float(os.getenv("PER_PART_RATE_GBP", os.getenv("PRICE_PER_PART_GBP", "0.50")))
MONTHLY_FEE_GBP = float(os.getenv("MONTHLY_FEE_GBP", "0.00"))
DEFAULT_FREE_ITEM_CREDITS = int(os.getenv("DEFAULT_FREE_ITEM_CREDITS", "5"))


def get_connection():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL environment variable is not set.")
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)


def init_db():
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS users (
                    id SERIAL PRIMARY KEY,
                    email TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'user',
                    business_name TEXT NOT NULL DEFAULT '',
                    contact_name TEXT NOT NULL DEFAULT '',
                    phone TEXT NOT NULL DEFAULT '',
                    email_verified BOOLEAN NOT NULL DEFAULT FALSE,
                    email_verification_token TEXT,
                    email_verification_expires_at TIMESTAMPTZ,
                    stripe_customer_id TEXT,
                    has_payment_method BOOLEAN NOT NULL DEFAULT FALSE,
                    free_test_used BOOLEAN NOT NULL DEFAULT FALSE,
                    free_item_credits INTEGER NOT NULL DEFAULT {DEFAULT_FREE_ITEM_CREDITS},
                    monthly_fee_gbp NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
                    parts_processed INTEGER NOT NULL DEFAULT 0,
                    batches_processed INTEGER NOT NULL DEFAULT 0,
                    per_part_earned_gbp NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
                    total_earned_gbp NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
            """)

            cur.execute(f"""
                ALTER TABLE users
                    ADD COLUMN IF NOT EXISTS email_verified BOOLEAN NOT NULL DEFAULT FALSE,
                    ADD COLUMN IF NOT EXISTS email_verification_token TEXT,
                    ADD COLUMN IF NOT EXISTS email_verification_expires_at TIMESTAMPTZ,
                    ADD COLUMN IF NOT EXISTS stripe_customer_id TEXT,
                    ADD COLUMN IF NOT EXISTS has_payment_method BOOLEAN NOT NULL DEFAULT FALSE,
                    ADD COLUMN IF NOT EXISTS free_test_used BOOLEAN NOT NULL DEFAULT FALSE,
                    ADD COLUMN IF NOT EXISTS free_item_credits INTEGER NOT NULL DEFAULT {DEFAULT_FREE_ITEM_CREDITS};
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS batches (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    make TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    engine TEXT,
                    parts_count INTEGER NOT NULL DEFAULT 0,
                    per_part_charge_gbp NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
                    auto_pricing BOOLEAN NOT NULL DEFAULT FALSE,
                    pricing_mode TEXT NOT NULL DEFAULT 'mid',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS vehicle_usage (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    make TEXT NOT NULL,
                    model TEXT NOT NULL,
                    engine TEXT NOT NULL DEFAULT '',
                    parts_count INTEGER NOT NULL DEFAULT 0,
                    batches_count INTEGER NOT NULL DEFAULT 0,
                    last_used_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    UNIQUE (user_id, make, model, engine)
                );
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS paid_batch_sessions (
                    session_id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    parts_count INTEGER NOT NULL,
                    amount_gbp NUMERIC(10, 2) NOT NULL,
                    consumed BOOLEAN NOT NULL DEFAULT FALSE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    consumed_at TIMESTAMPTZ
                );
            """)
        conn.commit()


def compute_time_saved(parts_count: int) -> dict:
    count = max(0, int(parts_count or 0))
    min_seconds = count * 60
    max_seconds = count * 120
    avg_seconds = count * 90
    min_mins = round(min_seconds / 60, 1)
    max_mins = round(max_seconds / 60, 1)
    return {
        "min_seconds": min_seconds,
        "max_seconds": max_seconds,
        "avg_seconds": avg_seconds,
        "min_minutes": min_mins,
        "max_minutes": max_mins,
        "avg_minutes": round(avg_seconds / 60, 1),
        "avg_hours": round(avg_seconds / 3600, 2),
        "range_label": f"{min_mins}-{max_mins} mins",
    }


def grant_free_item_credits(user_id: int, credits: int) -> dict | None:
    amount = int(credits)
    if amount <= 0:
        raise ValueError("credits must be positive.")
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE users
                SET free_item_credits = free_item_credits + %s
                WHERE id = %s
                RETURNING id, email, free_item_credits
                """,
                (amount, int(user_id)),
            )
            row = cur.fetchone()
        conn.commit()
    return row


def consume_free_item_credits_up_to(user_id: int, count: int) -> dict:
    """Atomically deduct up to `count` free item credits and return exact usage."""
    needed = max(0, int(count or 0))
    if needed == 0:
        return {"used": 0, "remaining": 0}

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT free_item_credits
                FROM users
                WHERE id = %s
                FOR UPDATE
                """,
                (int(user_id),),
            )
            row = cur.fetchone()
            if not row:
                return {"used": 0, "remaining": 0}

            current_credits = max(0, int(row.get("free_item_credits") or 0))
            used = min(current_credits, needed)
            remaining = current_credits - used

            if used > 0:
                cur.execute(
                    """
                    UPDATE users
                    SET free_item_credits = %s
                    WHERE id = %s
                    """,
                    (remaining, int(user_id)),
                )
        conn.commit()

    return {"used": used, "remaining": remaining}


def consume_free_item_credits(user_id: int, count: int) -> int | None:
    """Backwards-compatible strict deduction (kept for callers expecting all-or-nothing)."""
    needed = int(count)
    if needed <= 0:
        return 0
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE users
                SET free_item_credits = free_item_credits - %s
                WHERE id = %s AND free_item_credits >= %s
                RETURNING free_item_credits
                """,
                (needed, int(user_id), needed),
            )
            row = cur.fetchone()
        conn.commit()
    return int(row["free_item_credits"]) if row else None


def upsert_paid_batch_session(
    session_id: str,
    user_id: int,
    parts_count: int,
    amount_gbp: float,
    stripe_customer_id: str | None = None,
):
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO paid_batch_sessions (session_id, user_id, parts_count, amount_gbp, consumed)
                VALUES (%s, %s, %s, %s, FALSE)
                ON CONFLICT (session_id) DO NOTHING
                """,
                (session_id, int(user_id), int(parts_count), round(float(amount_gbp), 2)),
            )
            cur.execute(
                """
                UPDATE users
                SET has_payment_method = TRUE,
                    stripe_customer_id = COALESCE(%s, stripe_customer_id)
                WHERE id = %s
                """,
                (stripe_customer_id, int(user_id)),
            )
        conn.commit()


def get_paid_batch_session(session_id: str, user_id: int) -> dict | None:
    if not session_id:
        return None
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT session_id, user_id, parts_count, amount_gbp, consumed, created_at, consumed_at
                FROM paid_batch_sessions
                WHERE session_id = %s AND user_id = %s
                """,
                (session_id.strip(), int(user_id)),
            )
            return cur.fetchone()


def consume_paid_batch_session(session_id: str, user_id: int) -> bool:
    if not session_id:
        return False
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE paid_batch_sessions
                SET consumed = TRUE,
                    consumed_at = NOW()
                WHERE session_id = %s AND user_id = %s AND consumed = FALSE
                RETURNING session_id
                """,
                (session_id.strip(), int(user_id)),
            )
            row = cur.fetchone()
        conn.commit()
    return row is not None


def record_batch_usage(
    user_id: int,
    make: str,
    model: str,
    engine: str | None,
    parts_count: int,
    auto_pricing: bool,
    pricing_mode: str,
    mark_free_test_used: bool = False,
    billable_parts_count: int | None = None,
    waive_charge: bool = False,
) -> dict:
    parts = max(0, int(parts_count or 0))
    clean_make = (make or "").strip() or "Unspecified"
    clean_model = (model or "").strip() or "Unspecified"
    clean_engine = (engine or "").strip()

    if waive_charge:
        billable_parts = 0
    elif billable_parts_count is not None:
        billable_parts = max(0, min(parts, int(billable_parts_count)))
    else:
        billable_parts = parts

    per_part_charge = round(billable_parts * PER_PART_RATE_GBP, 2)

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO batches (
                    user_id, make, model, engine, parts_count,
                    per_part_charge_gbp, auto_pricing, pricing_mode
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id, created_at
                """,
                (
                    user_id,
                    clean_make,
                    clean_model,
                    clean_engine or None,
                    parts,
                    per_part_charge,
                    bool(auto_pricing),
                    pricing_mode,
                ),
            )
            batch_row = cur.fetchone()

            cur.execute(
                """
                UPDATE users
                SET parts_processed = parts_processed + %s,
                    batches_processed = batches_processed + 1,
                    per_part_earned_gbp = per_part_earned_gbp + %s,
                    total_earned_gbp = total_earned_gbp + %s,
                    free_test_used = CASE WHEN %s THEN TRUE ELSE free_test_used END
                WHERE id = %s
                RETURNING parts_processed, batches_processed, per_part_earned_gbp,
                          total_earned_gbp, monthly_fee_gbp, free_test_used, free_item_credits
                """,
                (parts, per_part_charge, per_part_charge, bool(mark_free_test_used), user_id),
            )
            user_stats = cur.fetchone()

            cur.execute(
                """
                INSERT INTO vehicle_usage (user_id, make, model, engine, parts_count, batches_count, last_used_at)
                VALUES (%s, %s, %s, %s, %s, 1, NOW())
                ON CONFLICT (user_id, make, model, engine)
                DO UPDATE SET
                    parts_count = vehicle_usage.parts_count + EXCLUDED.parts_count,
                    batches_count = vehicle_usage.batches_count + 1,
                    last_used_at = NOW()
                """,
                (user_id, clean_make, clean_model, clean_engine, parts),
            )
        conn.commit()

    return {
        "batch_id": batch_row["id"],
        "parts_added": parts,
        "billable_parts_count": billable_parts,
        "per_part_charge_gbp": float(per_part_charge),
        "user_stats": {
            "parts_processed": user_stats["parts_processed"],
            "batches_processed": user_stats["batches_processed"],
            "free_test_used": bool(user_stats["free_test_used"]),
            "free_item_credits": int(user_stats["free_item_credits"] or 0),
            "per_part_earned_gbp": float(user_stats["per_part_earned_gbp"]),
            "monthly_fee_gbp": float(user_stats["monthly_fee_gbp"]),
            "total_earned_gbp": float(user_stats["total_earned_gbp"]),
            "time_saved": compute_time_saved(user_stats["parts_processed"]),
        },
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
