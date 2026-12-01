import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote_plus

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from . import backup, cleanup, conflict, holidays, models, notifications, schemas, settings_store
from .auth import (
    LoginRequiredException,
    PasswordChangeRequiredException,
    SESSION_COOKIE_NAME,
    get_client_ip,
    get_current_session,
    require_admin,
    require_manager_or_admin,
    require_user,
    verify_same_origin,
)
from .database import Base, SessionLocal, engine, get_db
from .models import (
    ALL_EQUIP_STATUSES,
    AdminCredential,
    AppSetting,
    BOOKING_TYPE_DEVICE,
    BOOKING_TYPE_POTENTIOSTAT,
    Booking,
    Device,
    EQUIP_STATUS_AVAILABLE,
    Holiday,
    Potentiostat,
    PotentiostatChannel,
    User,
)
from .security import (
    SESSION_TTL_SECONDS,
    check_and_record_booking_rate_limit,
    clear_failed_attempts,
    create_session_token,
    hash_password,
    is_rate_limited,
    record_failed_attempt,
    set_session_secret,
    validate_password_strength,
    verify_password,
    verify_password_constant_time,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("lab_scheduler")


def _auto_migrate_schema() -> None:
    """
    Safely creates new tables and adds new columns to existing SQLite tables
    in-place so future updates never delete or reset existing lab data.
    """
    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        cols = {
            row[1]
            for row in conn.execute(text("PRAGMA table_info(bookings)")).fetchall()
        }
        if "start_time" not in cols:
            conn.execute(text("ALTER TABLE bookings ADD COLUMN start_time VARCHAR(5)"))
            logger.info("Added start_time column to bookings table.")
        if "end_time" not in cols:
            conn.execute(text("ALTER TABLE bookings ADD COLUMN end_time VARCHAR(5)"))
            logger.info("Added end_time column to bookings table.")
        if "booking_type" not in cols:
            conn.execute(text("ALTER TABLE bookings ADD COLUMN booking_type VARCHAR(20) NOT NULL DEFAULT 'device'"))
            logger.info("Added booking_type column to bookings table.")
        if "potentiostat_name" not in cols:
            conn.execute(text("ALTER TABLE bookings ADD COLUMN potentiostat_name VARCHAR(120)"))
            logger.info("Added potentiostat_name column to bookings table.")
        if "channel_category" not in cols:
            conn.execute(text("ALTER TABLE bookings ADD COLUMN channel_category VARCHAR(20)"))
            logger.info("Added channel_category column to bookings table.")
        if "confirmed_at" not in cols:
            conn.execute(text("ALTER TABLE bookings ADD COLUMN confirmed_at DATETIME"))
            # Mark all pre-existing approved bookings as confirmed so upgrading never auto-deletes them.
            conn.execute(
                text(
                    "UPDATE bookings SET confirmed_at = CURRENT_TIMESTAMP "
                    "WHERE status = 'approved' AND confirmed_at IS NULL"
                )
            )
            logger.info("Added confirmed_at column to bookings table and grandfathered existing approved bookings.")
        if "confirm_token" not in cols:
            conn.execute(text("ALTER TABLE bookings ADD COLUMN confirm_token VARCHAR(64)"))
            logger.info("Added confirm_token column to bookings table.")
        if "reminder_sent_at" not in cols:
            conn.execute(text("ALTER TABLE bookings ADD COLUMN reminder_sent_at DATETIME"))
            logger.info("Added reminder_sent_at column to bookings table.")

        user_cols = {
            row[1]
            for row in conn.execute(text("PRAGMA table_info(users)")).fetchall()
        }
        if "is_manager" not in user_cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN is_manager BOOLEAN NOT NULL DEFAULT 0"))
            logger.info("Added is_manager column to users table.")
        if "email" not in user_cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN email VARCHAR(255) DEFAULT ''"))
            logger.info("Added email column to users table.")
        if "must_change_password" not in user_cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN must_change_password BOOLEAN NOT NULL DEFAULT 1"))
            logger.info("Added must_change_password column to users table.")
        if "reset_token_hash" not in user_cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN reset_token_hash VARCHAR(64)"))
            logger.info("Added reset_token_hash column to users table.")
        if "reset_token_expires_at" not in user_cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN reset_token_expires_at DATETIME"))
            logger.info("Added reset_token_expires_at column to users table.")

        holiday_cols = {
            row[1]
            for row in conn.execute(text("PRAGMA table_info(holidays)")).fetchall()
        }
        if "is_deleted" not in holiday_cols:
            conn.execute(text("ALTER TABLE holidays ADD COLUMN is_deleted BOOLEAN NOT NULL DEFAULT 0"))
            logger.info("Added is_deleted column to holidays table.")

        for tbl in ("devices", "potentiostats", "potentiostat_channels"):
            t_cols = {
                row[1]
                for row in conn.execute(text(f"PRAGMA table_info({tbl})")).fetchall()
            }
            if "status" not in t_cols:
                conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN status VARCHAR(20) NOT NULL DEFAULT 'available'"))
                logger.info("Added status column to %s table.", tbl)


_auto_migrate_schema()

# Disable public Swagger/OpenAPI endpoints (/docs, /redoc, /openapi.json).
app = FastAPI(
    title="Lab Experiment Scheduler",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

app.mount("/static", StaticFiles(directory="app/static"), name="static")
templates = Jinja2Templates(directory="app/templates")
templates.env.filters["fmtdate"] = settings_store.format_date_value


_CACHED_BASE_URL: str = ""
_SAFE_HOST_RE = re.compile(r"^[a-zA-Z0-9.-]+(?::\d{1,5})?$")


def _maybe_record_base_url(request: Request) -> None:
    """
    Auto-captures the public HTTPS URL (e.g. Tailscale Funnel hostname) once so
    background reminder emails automatically contain working confirmation links.
    """
    global _CACHED_BASE_URL
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    if not proto:
        proto = request.url.scheme.lower()
    raw_host = (
        request.headers.get("x-forwarded-host")
        or request.headers.get("host")
        or ""
    ).split(",")[0].strip()
    if not raw_host or not _SAFE_HOST_RE.match(raw_host):
        return
    host_only = raw_host.split(":")[0].lower()
    if host_only in ("localhost", "127.0.0.1", "testserver"):
        return
    # Prefer HTTPS public URLs; only store HTTP if nothing has been stored yet
    if proto != "https" and _CACHED_BASE_URL.startswith("https://"):
        return
    candidate = f"{proto}://{raw_host}"
    if candidate == _CACHED_BASE_URL:
        return
    db = SessionLocal()
    try:
        notifications.set_setting(db, notifications.SETTING_APP_BASE_URL, candidate)
        db.commit()
        _CACHED_BASE_URL = candidate
    except Exception:
        logger.debug("Could not persist app_base_url setting.")
    finally:
        db.close()


@app.middleware("http")
async def security_and_user_context_middleware(request: Request, call_next):
    request.state.user = get_current_session(request)
    request.state.unconfirmed_bookings = []
    request.state.all_day_confirm_time = "09:00"
    request.state.date_format = settings_store.DEFAULT_DATE_FORMAT

    path = request.url.path
    if not path.startswith(("/static", "/health", "/api/")):
        _maybe_record_base_url(request)
        user_ctx = request.state.user
        db = SessionLocal()
        try:
            request.state.all_day_confirm_time = settings_store.get_all_day_confirm_time_str(db)
            request.state.date_format = settings_store.get_date_format(db)
            if user_ctx and not user_ctx.get("must_change_password"):
                now_dt = datetime.now()
                today = now_dt.date()
                all_day_cutoff = settings_store.get_all_day_confirm_time_tuple(db)
                confirm_hours = settings_store.get_confirm_window_hours(db)
                lookahead_days = max(1, (confirm_hours + 23) // 24 + 1)
                horizon = today + timedelta(days=lookahead_days)
                candidates = (
                    db.query(models.Booking)
                    .filter(
                        models.Booking.user_name == user_ctx["username"],
                        models.Booking.status == models.STATUS_APPROVED,
                        models.Booking.confirmed_at.is_(None),
                        models.Booking.start_date <= horizon,
                        models.Booking.end_date >= today,
                    )
                    .order_by(models.Booking.start_date, models.Booking.start_time)
                    .all()
                )
                due_now = []
                for b in candidates:
                    opens_at, deadline_at = settings_store.booking_confirmation_bounds(
                        b, all_day_cutoff, confirm_hours
                    )
                    if opens_at <= now_dt < deadline_at:
                        due_now.append(b)
                request.state.unconfirmed_bookings = due_now
        except Exception:
            request.state.unconfirmed_bookings = []
        finally:
            db.close()

    response = await call_next(request)
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
        "script-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "media-src 'self'; "
        "frame-ancestors 'none'"
    )
    return response


@app.exception_handler(LoginRequiredException)
async def _login_redirect_handler(request: Request, exc: LoginRequiredException):
    return RedirectResponse(url="/login", status_code=303)


@app.exception_handler(PasswordChangeRequiredException)
async def _password_change_redirect_handler(
    request: Request, exc: PasswordChangeRequiredException
):
    return RedirectResponse(url="/account?first_login=1", status_code=303)


def _get_allowed_usernames(db: Session) -> list[str]:
    user_names = [u.username for u in db.query(User).order_by(User.username).all()]
    admin_names = [a.username for a in db.query(AdminCredential).order_by(AdminCredential.username).all()]
    return sorted(set(user_names + admin_names), key=str.lower)


SETTING_POT_CAT1 = "potentiostat_cat1_name"
SETTING_POT_CAT2 = "potentiostat_cat2_name"


def _get_potentiostat_category_labels(db: Session) -> dict[str, str]:
    c1 = db.query(AppSetting).filter(AppSetting.key == SETTING_POT_CAT1).first()
    c2 = db.query(AppSetting).filter(AppSetting.key == SETTING_POT_CAT2).first()
    return {
        "1": (c1.value.strip() if c1 and c1.value.strip() else "Category 1 (Standard)"),
        "2": (c2.value.strip() if c2 and c2.value.strip() else "Category 2 (High Current / EIS)"),
    }


def _get_potentiostats_payload(db: Session) -> list[dict]:
    pots = db.query(Potentiostat).order_by(Potentiostat.name).all()
    payload = []
    for p in pots:
        channels = (
            db.query(PotentiostatChannel)
            .filter(PotentiostatChannel.potentiostat_id == p.id)
            .order_by(PotentiostatChannel.category, PotentiostatChannel.name)
            .all()
        )
        payload.append(
            {
                "id": p.id,
                "name": p.name,
                "status": p.status or EQUIP_STATUS_AVAILABLE,
                "channels": [
                    {
                        "id": ch.id,
                        "name": ch.name,
                        "category": ch.category,
                        "status": ch.status or EQUIP_STATUS_AVAILABLE,
                    }
                    for ch in channels
                ],
            }
        )
    return payload


def _get_devices_payload(db: Session) -> list[dict]:
    devs = db.query(Device).order_by(Device.name).all()
    return [
        {"id": d.id, "name": d.name, "status": d.status or EQUIP_STATUS_AVAILABLE}
        for d in devs
    ]


def _seed_startup_state() -> None:
    """
    1. Ensures `admin_credentials` has an initial admin login seeded from env vars.
    2. Initializes persistent `session_secret` in `app_settings`.
    3. Seeds `devices` from existing bookings if `devices` is empty.
    4. Auto-imports open-access Israeli holidays for the current year if `holidays` is empty.
    """
    env_username = os.getenv("ADMIN_USERNAME", "admin").strip() or "admin"
    env_password = os.getenv("ADMIN_PASSWORD", "changeme")

    db = SessionLocal()
    try:
        records = db.query(AdminCredential).all()
        if not records:
            db.add(
                AdminCredential(
                    username=env_username,
                    password_hash=hash_password(env_password),
                )
            )
            db.commit()
            logger.info("Seeded initial admin credentials for user '%s'.", env_username)
        elif len(records) == 1:
            rec = records[0]
            if (
                rec.username == "admin"
                and verify_password("changeme", rec.password_hash)
                and (env_username != "admin" or env_password != "changeme")
            ):
                rec.username = env_username
                rec.password_hash = hash_password(env_password)
                db.commit()
                logger.info("Updated default admin credentials from environment for user '%s'.", env_username)

        secret_row = db.query(AppSetting).filter(AppSetting.key == "session_secret").first()
        if secret_row is None or not secret_row.value:
            secret_val = os.urandom(32).hex()
            if secret_row is None:
                db.add(AppSetting(key="session_secret", value=secret_val))
            else:
                secret_row.value = secret_val
            db.commit()
        else:
            secret_val = secret_row.value
        set_session_secret(secret_val)

        # If devices table is empty, migrate any distinct equipment names from existing bookings
        if db.query(Device).count() == 0:
            existing_eq = [
                row[0]
                for row in db.query(Booking.equipment).distinct().all()
                if row[0] and row[0].strip()
            ]
            for eq in sorted(set(existing_eq)):
                db.add(Device(name=eq.strip()))
            if existing_eq:
                db.commit()
                logger.info("Seeded %d device(s) from existing bookings.", len(existing_eq))

        # If holidays table is empty, pre-populate current year's open-access Israeli holidays
        if db.query(Holiday).count() == 0:
            added, _, src = holidays.sync_israeli_holidays_to_db(db, date.today().year)
            if added:
                logger.info("Auto-imported %d Israeli holidays for %d from %s.", added, date.today().year, src)
    finally:
        db.close()


@app.on_event("startup")
async def _on_startup() -> None:
    _seed_startup_state()
    asyncio.create_task(cleanup.cleanup_loop(SessionLocal))


# ---------------------------------------------------------------------------
# User & Admin Login / Logout / Self-Service Password Change
# ---------------------------------------------------------------------------
@app.get("/login")
def login_page(request: Request, reset: int = 0):
    if getattr(request.state, "user", None):
        return RedirectResponse(url="/", status_code=303)
    return templates.TemplateResponse(
        "login.html",
        {
            "request": request,
            "error": None,
            "success": "Your password has been reset. You can now sign in with your new password." if reset else None,
            "username": "",
        },
    )


@app.post("/login")
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    verify_same_origin(request)
    client_ip = get_client_ip(request)
    clean_user = username.strip()
    ip_key = f"ip:{client_ip}"
    user_key = f"user:{clean_user.lower()}"

    if is_rate_limited(ip_key) or (clean_user and is_rate_limited(user_key)):
        return templates.TemplateResponse(
            "login.html",
            {
                "request": request,
                "error": "Too many failed login attempts. Please wait 5 minutes and try again.",
                "username": clean_user,
            },
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    admin_rec = db.query(AdminCredential).filter(AdminCredential.username == clean_user).first()
    user_rec = db.query(User).filter(User.username == clean_user).first()

    admin_ok = verify_password_constant_time(
        password, admin_rec.password_hash if admin_rec else None
    )
    user_ok = verify_password_constant_time(
        password, user_rec.password_hash if user_rec else None
    )

    if not (admin_ok or user_ok):
        record_failed_attempt(ip_key)
        if clean_user:
            record_failed_attempt(user_key)
        return templates.TemplateResponse(
            "login.html",
            {
                "request": request,
                "error": "Invalid username or password.",
                "username": clean_user,
            },
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    clear_failed_attempts(ip_key)
    clear_failed_attempts(user_key)
    if admin_ok:
        role = "admin"
        matched_username = admin_rec.username
        matched_hash = admin_rec.password_hash
        needs_pw_change = False
    else:
        role = "manager" if user_rec.is_manager else "user"
        matched_username = user_rec.username
        matched_hash = user_rec.password_hash
        needs_pw_change = bool(user_rec.must_change_password)
    token = create_session_token(matched_username, role, matched_hash)

    is_https = request.headers.get("x-forwarded-proto", "").lower() == "https"
    redirect_target = "/account?first_login=1" if needs_pw_change else "/"
    resp = RedirectResponse(url=redirect_target, status_code=303)
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=is_https,
    )
    return resp


@app.post("/logout")
def logout(request: Request):
    verify_same_origin(request)
    resp = RedirectResponse(url="/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE_NAME)
    return resp


def _resolve_request_base_url(request: Request, db: Session) -> str:
    saved = notifications.get_app_base_url(db)
    if saved:
        return saved
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower() or request.url.scheme.lower()
    raw_host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    if raw_host and _SAFE_HOST_RE.match(raw_host):
        return f"{proto}://{raw_host}"
    return ""


@app.get("/forgot-password")
def forgot_password_page(request: Request):
    if getattr(request.state, "user", None):
        return RedirectResponse(url="/", status_code=303)
    return templates.TemplateResponse(
        "forgot_password.html",
        {"request": request, "error": None, "sent": False, "identifier": ""},
    )


@app.post("/forgot-password")
def forgot_password_submit(
    request: Request,
    identifier: str = Form(...),
    db: Session = Depends(get_db),
):
    verify_same_origin(request)
    client_ip = get_client_ip(request)
    clean_id = identifier.strip()

    if not check_and_record_booking_rate_limit(f"pwreset:{client_ip}"):
        return templates.TemplateResponse(
            "forgot_password.html",
            {
                "request": request,
                "error": "Too many password reset requests. Please wait a few minutes and try again.",
                "sent": False,
                "identifier": clean_id,
            },
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    notif_cfg = notifications.get_notification_config(db)
    if not notif_cfg.get("smtp_host"):
        return templates.TemplateResponse(
            "forgot_password.html",
            {
                "request": request,
                "error": "Email password reset is not configured on this server yet. Please ask the Lab Admin or Lab Manager to reset your password.",
                "sent": False,
                "identifier": clean_id,
            },
            status_code=503,
        )

    if clean_id:
        user = db.query(User).filter(User.username == clean_id).first()
        if user is None and "@" in clean_id:
            user = (
                db.query(User)
                .filter(func.lower(User.email) == clean_id.lower())
                .first()
            )
        if user is not None and (user.email or "").strip():
            raw_token = secrets.token_urlsafe(32)
            user.reset_token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
            user.reset_token_expires_at = datetime.utcnow() + timedelta(minutes=30)
            db.commit()
            base_url = _resolve_request_base_url(request, db)
            reset_url = f"{base_url}/reset-password/{raw_token}" if base_url else f"/reset-password/{raw_token}"
            notifications.notify_password_reset(user, reset_url, db)

    # Always return a generic success message to prevent username/email enumeration
    return templates.TemplateResponse(
        "forgot_password.html",
        {
            "request": request,
            "error": None,
            "sent": True,
            "identifier": clean_id,
        },
    )


def _lookup_valid_reset_user(db: Session, raw_token: str) -> User | None:
    clean_tok = (raw_token or "").strip()
    if not clean_tok or len(clean_tok) > 128:
        return None
    tok_hash = hashlib.sha256(clean_tok.encode("utf-8")).hexdigest()
    user = db.query(User).filter(User.reset_token_hash == tok_hash).first()
    if user is None or user.reset_token_expires_at is None:
        return None
    if datetime.utcnow() > user.reset_token_expires_at:
        return None
    return user


@app.get("/reset-password/{token}")
def reset_password_page(
    request: Request,
    token: str,
    db: Session = Depends(get_db),
):
    user = _lookup_valid_reset_user(db, token)
    pw_policy = settings_store.get_password_policy(db)
    return templates.TemplateResponse(
        "reset_password.html",
        {
            "request": request,
            "valid": user is not None,
            "username": user.username if user else None,
            "token": token.strip(),
            "pw_policy": pw_policy,
            "errors": None,
        },
    )


@app.post("/reset-password/{token}")
def reset_password_submit(
    request: Request,
    token: str,
    new_password: str = Form(...),
    confirm_password: str = Form(...),
    db: Session = Depends(get_db),
):
    verify_same_origin(request)
    pw_policy = settings_store.get_password_policy(db)
    user = _lookup_valid_reset_user(db, token)
    if user is None:
        return templates.TemplateResponse(
            "reset_password.html",
            {
                "request": request,
                "valid": False,
                "username": None,
                "token": token.strip(),
                "pw_policy": pw_policy,
                "errors": ["This password reset link is invalid or has expired. Please request a new one."],
            },
            status_code=400,
        )

    errors = list(
        validate_password_strength(
            new_password,
            min_length=pw_policy["min_length"],
            require_upper=pw_policy["require_upper"],
            require_special=pw_policy["require_special"],
        )
    )
    if new_password != confirm_password:
        errors.append("New password and confirmation do not match.")

    if errors:
        return templates.TemplateResponse(
            "reset_password.html",
            {
                "request": request,
                "valid": True,
                "username": user.username,
                "token": token.strip(),
                "pw_policy": pw_policy,
                "errors": errors,
            },
            status_code=422,
        )

    user.password_hash = hash_password(new_password)
    user.must_change_password = False
    user.reset_token_hash = None
    user.reset_token_expires_at = None
    db.commit()
    return RedirectResponse(url="/login?reset=1", status_code=303)


@app.get("/account")
def account_page(
    request: Request,
    first_login: int = 0,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_user),
):
    if current_user["role"] == "admin":
        return RedirectResponse(url="/admin/settings", status_code=303)
    record = db.query(User).filter(User.username == current_user["username"]).first()
    must_change = bool(record.must_change_password) if record else False
    pw_policy = settings_store.get_password_policy(db)
    return templates.TemplateResponse(
        "account.html",
        {
            "request": request,
            "username": current_user["username"],
            "user_email": (record.email or "") if record else "",
            "must_change_password": must_change,
            "first_login": bool(first_login) or must_change,
            "pw_policy": pw_policy,
            "errors": None,
            "success": None,
        },
    )


@app.post("/account")
def account_update_password(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_user),
):
    if current_user["role"] == "admin":
        return RedirectResponse(url="/admin/settings", status_code=303)

    record = db.query(User).filter(User.username == current_user["username"]).first()
    was_forced = bool(record.must_change_password) if record else False
    pw_policy = settings_store.get_password_policy(db)
    errors = []
    if record is None or not verify_password_constant_time(current_password, record.password_hash):
        errors.append("Current password is incorrect.")
    errors.extend(
        validate_password_strength(
            new_password,
            min_length=pw_policy["min_length"],
            require_upper=pw_policy["require_upper"],
            require_special=pw_policy["require_special"],
        )
    )
    if new_password != confirm_password:
        errors.append("New password and confirmation do not match.")
    if was_forced and new_password == current_password:
        errors.append("Your new password must be different from your temporary initial password.")

    if errors:
        return templates.TemplateResponse(
            "account.html",
            {
                "request": request,
                "username": current_user["username"],
                "user_email": (record.email or "") if record else "",
                "must_change_password": was_forced,
                "first_login": was_forced,
                "pw_policy": pw_policy,
                "errors": errors,
                "success": None,
            },
            status_code=422,
        )

    record.password_hash = hash_password(new_password)
    record.must_change_password = False
    db.commit()

    is_https = request.headers.get("x-forwarded-proto", "").lower() == "https"
    new_cookie = create_session_token(record.username, current_user["role"], record.password_hash)

    if was_forced:
        resp = RedirectResponse(url="/", status_code=303)
    else:
        resp = templates.TemplateResponse(
            "account.html",
            {
                "request": request,
                "username": current_user["username"],
                "user_email": record.email or "",
                "must_change_password": False,
                "first_login": False,
                "pw_policy": pw_policy,
                "errors": None,
                "success": "Your password has been updated.",
            },
        )
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=new_cookie,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=is_https,
    )
    return resp


@app.post("/account/email")
def account_update_email(
    request: Request,
    email: str = Form(""),
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_user),
):
    if current_user["role"] == "admin":
        return RedirectResponse(url="/admin/settings", status_code=303)
    record = db.query(User).filter(User.username == current_user["username"]).first()
    must_change = bool(record.must_change_password) if record else False
    pw_policy = settings_store.get_password_policy(db)
    clean_email = email.strip()
    errors = []
    if clean_email and ("@" not in clean_email or len(clean_email) > 255):
        errors.append("Please enter a valid email address.")
    if errors or record is None:
        return templates.TemplateResponse(
            "account.html",
            {
                "request": request,
                "username": current_user["username"],
                "user_email": clean_email,
                "must_change_password": must_change,
                "first_login": must_change,
                "pw_policy": pw_policy,
                "errors": errors or ["Account not found."],
                "success": None,
            },
            status_code=422,
        )
    record.email = clean_email
    db.commit()
    return templates.TemplateResponse(
        "account.html",
        {
            "request": request,
            "username": current_user["username"],
            "user_email": record.email or "",
            "must_change_password": must_change,
            "first_login": must_change,
            "pw_policy": pw_policy,
            "errors": None,
            "success": "Your email address has been saved.",
        },
    )


# ---------------------------------------------------------------------------
# Authenticated Lab Member: booking submission form & dashboard
# ---------------------------------------------------------------------------
def _booking_form_context(request: Request, db: Session, current_user: dict) -> dict:
    devices = db.query(Device).order_by(Device.name).all()
    devices_payload = _get_devices_payload(db)
    potentiostats = _get_potentiostats_payload(db)
    pot_cat_labels = _get_potentiostat_category_labels(db)
    if current_user["role"] in ("admin", "manager"):
        usernames = _get_allowed_usernames(db)
    else:
        usernames = [current_user["username"]]

    date_format = settings_store.get_date_format(db)
    max_advance_days = settings_store.get_max_booking_advance_days(db)
    max_allowed_date_obj = date.today() + timedelta(days=max_advance_days)
    max_allowed_date = max_allowed_date_obj.isoformat()
    max_allowed_date_display = settings_store.format_date_value(max_allowed_date_obj, date_format)
    pot_open_cfg = settings_store.get_pot_open_window_config(db)
    active_win = settings_store.get_active_pot_open_window(db)
    active_pot_window = (
        {
            "start_date": active_win[0].date().isoformat(),
            "start_min": active_win[0].hour * 60 + active_win[0].minute,
            "end_date": active_win[1].date().isoformat(),
            "end_min": active_win[1].hour * 60 + active_win[1].minute,
            "end_label": (
                f"{active_win[1].strftime('%a')} "
                f"{settings_store.format_date_value(active_win[1], date_format)} "
                f"{active_win[1].strftime('%H:%M')}"
            ),
        }
        if active_win
        else None
    )
    calendar_colors = settings_store.get_calendar_colors(db)
    booking_media = settings_store.get_booking_media_config(db)

    return {
        "request": request,
        "devices": devices,
        "devices_payload": devices_payload,
        "potentiostats": potentiostats,
        "pot_cat_labels": pot_cat_labels,
        "usernames": usernames,
        "date_format": date_format,
        "max_advance_days": max_advance_days,
        "max_allowed_date": max_allowed_date,
        "max_allowed_date_display": max_allowed_date_display,
        "pot_open_cfg": pot_open_cfg,
        "active_pot_window": active_pot_window,
        "calendar_colors": calendar_colors,
        "booking_media": booking_media,
    }


@app.get("/")
def booking_form(
    request: Request,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_user),
):
    ctx = _booking_form_context(request, db, current_user)
    ctx.update({"errors": None, "form_data": {}})
    return templates.TemplateResponse("index.html", ctx)


@app.post("/bookings")
def create_booking(
    request: Request,
    user_name: str = Form(...),
    equipment_selection: str = Form(...),
    channel_ids: list[int] = Form(default=[]),
    experiment_details: str = Form(""),
    start_date: date = Form(...),
    end_date: date = Form(...),
    use_hours: str = Form(""),
    start_time: str = Form(""),
    end_time: str = Form(""),
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_user),
):
    ctx = _booking_form_context(request, db, current_user)
    devices = ctx["devices"]
    device_names = {d.name for d in devices}
    pot_cat_labels = ctx["pot_cat_labels"]
    usernames = ctx["usernames"]
    if current_user["role"] in ("admin", "manager"):
        effective_user_name = user_name.strip()
    else:
        effective_user_name = current_user["username"]

    effective_start_time = start_time.strip() if use_hours else ""
    effective_end_time = end_time.strip() if use_hours else ""

    form_data = {
        "user_name": effective_user_name,
        "equipment_selection": equipment_selection,
        "channel_ids": channel_ids,
        "experiment_details": experiment_details,
        "start_date": start_date,
        "end_date": end_date,
        "use_hours": bool(use_hours),
        "start_time": effective_start_time,
        "end_time": effective_end_time,
    }

    errors: list[str] = []
    if not check_and_record_booking_rate_limit(current_user["username"]):
        errors.append("Too many booking requests submitted in a short period. Please wait a few minutes and try again.")
    if effective_user_name not in usernames:
        errors.append("Please select a valid user from the dropdown list.")

    # Enforce maximum advance booking horizon (default 60 days, configurable in Admin)
    max_advance_days = ctx["max_advance_days"]
    max_allowed_date_obj = date.today() + timedelta(days=max_advance_days)
    if start_date > max_allowed_date_obj or end_date > max_allowed_date_obj:
        errors.append(
            f"Bookings can only be scheduled up to {max_advance_days} days in advance "
            f"(latest allowed date: {max_allowed_date_obj.isoformat()})."
        )

    # Resolve whether the user picked a General Device or a Potentiostat + Channel(s)
    targets: list[dict] = []  # each: {"equipment": str, "booking_type": str, "pot_name": str|None, "cat": str|None}

    if equipment_selection.startswith("device::"):
        chosen_dev = equipment_selection[len("device::"):].strip()
        if chosen_dev not in device_names:
            errors.append("Please select a valid device from the dropdown list.")
        else:
            targets.append(
                {
                    "equipment": chosen_dev,
                    "booking_type": BOOKING_TYPE_DEVICE,
                    "pot_name": None,
                    "cat": None,
                }
            )
    elif equipment_selection.startswith("potentiostat::"):
        try:
            pot_id = int(equipment_selection[len("potentiostat::"):])
        except ValueError:
            pot_id = -1
        pot = db.query(Potentiostat).get(pot_id)
        if not pot:
            errors.append("Please select a valid potentiostat from the dropdown list.")
        else:
            valid_channels = (
                db.query(PotentiostatChannel)
                .filter(
                    PotentiostatChannel.potentiostat_id == pot.id,
                    PotentiostatChannel.id.in_(channel_ids),
                )
                .order_by(PotentiostatChannel.category, PotentiostatChannel.name)
                .all()
            ) if channel_ids else []
            if not valid_channels:
                errors.append(f"Please select at least one channel on {pot.name}.")
            else:
                for ch in valid_channels:
                    targets.append(
                        {
                            "equipment": f"{pot.name} — {ch.name}",
                            "booking_type": BOOKING_TYPE_POTENTIOSTAT,
                            "pot_name": pot.name,
                            "cat": ch.category,
                        }
                    )
    else:
        errors.append("Please select a device or potentiostat from the dropdown list.")

    validated_list: list[tuple[schemas.BookingCreate, dict]] = []
    if not errors:
        for t in targets:
            try:
                validated = schemas.BookingCreate(
                    user_name=effective_user_name,
                    equipment=t["equipment"],
                    experiment_details=experiment_details,
                    start_date=start_date,
                    end_date=end_date,
                    start_time=effective_start_time or None,
                    end_time=effective_end_time or None,
                )
                validated_list.append((validated, t))
            except ValidationError as exc:
                errors = [err["msg"] for err in exc.errors()]
                break

    if errors or not validated_list:
        ctx.update({"errors": errors, "form_data": form_data})
        return templates.TemplateResponse("index.html", ctx, status_code=422)

    active_pot_exempt_window = settings_store.get_active_pot_open_window(db)

    created_results: list[dict] = []
    any_conflict = False
    is_potentiostat_booking = False

    for validated, meta in validated_list:
        conflicts = conflict.find_conflicts(
            db,
            equipment=validated.equipment,
            start_date=validated.start_date,
            end_date=validated.end_date,
            start_time=validated.start_time,
            end_time=validated.end_time,
            exclude_id=None,
        )
        has_conflict = len(conflicts) > 0

        exceeds_pot_limit = False
        user_pot_overlaps: list[models.Booking] = []
        if meta["booking_type"] == BOOKING_TYPE_POTENTIOSTAT:
            is_potentiostat_booking = True
            exceeds_pot_limit, user_pot_overlaps, _ = conflict.check_user_potentiostat_channel_limit(
                db,
                user_name=validated.user_name,
                start_date=validated.start_date,
                end_date=validated.end_date,
                start_time=validated.start_time,
                end_time=validated.end_time,
                exclude_id=None,
                exempt_window=active_pot_exempt_window,
            )

        needs_approval = has_conflict or exceeds_pot_limit
        if needs_approval:
            any_conflict = True

        is_same_day_or_past = validated.start_date <= date.today()
        booking = models.Booking(
            user_name=validated.user_name,
            equipment=validated.equipment,
            experiment_details=validated.experiment_details,
            start_date=validated.start_date,
            end_date=validated.end_date,
            start_time=validated.start_time,
            end_time=validated.end_time,
            booking_type=meta["booking_type"],
            potentiostat_name=meta["pot_name"],
            channel_category=meta["cat"],
            status=models.STATUS_PENDING if needs_approval else models.STATUS_APPROVED,
            confirmed_at=(datetime.now() if (not needs_approval and is_same_day_or_past) else None),
            confirm_token=secrets.token_urlsafe(32),
        )
        db.add(booking)
        db.commit()
        db.refresh(booking)

        if has_conflict:
            notifications.notify_conflict(booking, conflicts, db=db)
        if exceeds_pot_limit:
            notifications.notify_potentiostat_limit(booking, user_pot_overlaps, db=db)

        created_results.append(
            {
                "booking": booking,
                "has_conflict": has_conflict,
                "conflicts": conflicts,
                "exceeds_pot_limit": exceeds_pot_limit,
                "user_pot_overlaps": user_pot_overlaps,
            }
        )

    return templates.TemplateResponse(
        "confirmation.html",
        {
            "request": request,
            "booking": created_results[0]["booking"],
            "has_conflict": any_conflict,
            "conflicts": created_results[0]["conflicts"],
            "results": created_results,
            "is_potentiostat_booking": is_potentiostat_booking,
            "pot_cat_labels": pot_cat_labels,
        },
    )


@app.get("/dashboard")
def dashboard(
    request: Request,
    db: Session = Depends(get_db),
    _user: dict = Depends(require_user),
):
    approved = (
        db.query(models.Booking)
        .filter(
            models.Booking.status == models.STATUS_APPROVED,
            models.Booking.booking_type == BOOKING_TYPE_DEVICE,
        )
        .order_by(models.Booking.start_date, models.Booking.start_time)
        .all()
    )
    bookings_json = [
        {
            "id": b.id,
            "equipment": b.equipment,
            "user_name": b.user_name,
            "experiment_details": b.experiment_details or "",
            "start_date": b.start_date.isoformat(),
            "end_date": b.end_date.isoformat(),
            "start_time": b.start_time,
            "end_time": b.end_time,
            "time_label": b.time_label,
        }
        for b in approved
    ]
    registered_devices = [d.name for d in db.query(Device).order_by(Device.name).all()]
    booked_devices = [b.equipment for b in approved]
    filter_devices = sorted(set(registered_devices + booked_devices), key=str.lower)

    return templates.TemplateResponse(
        "dashboard.html",
        {
            "request": request,
            "bookings": approved,
            "bookings_json": bookings_json,
            "filter_devices": filter_devices,
            "calendar_colors": settings_store.get_calendar_colors(db),
            "today": date.today(),
        },
    )


@app.get("/potentiostats")
def potentiostats_dashboard(
    request: Request,
    db: Session = Depends(get_db),
    _user: dict = Depends(require_user),
):
    approved = (
        db.query(models.Booking)
        .filter(
            models.Booking.status == models.STATUS_APPROVED,
            models.Booking.booking_type == BOOKING_TYPE_POTENTIOSTAT,
        )
        .order_by(models.Booking.start_date, models.Booking.start_time)
        .all()
    )
    potentiostats = _get_potentiostats_payload(db)
    pot_cat_labels = _get_potentiostat_category_labels(db)

    bookings_json = [
        {
            "id": b.id,
            "equipment": b.equipment,
            "potentiostat_name": b.potentiostat_name or b.equipment,
            "channel_name": b.channel_name,
            "channel_category": b.channel_category or "1",
            "category_label": pot_cat_labels.get(b.channel_category or "1", "Category 1"),
            "user_name": b.user_name,
            "experiment_details": b.experiment_details or "",
            "start_date": b.start_date.isoformat(),
            "end_date": b.end_date.isoformat(),
            "start_time": b.start_time,
            "end_time": b.end_time,
            "time_label": b.time_label,
        }
        for b in approved
    ]

    filter_potentiostats = sorted(
        set([p["name"] for p in potentiostats] + [b.potentiostat_name for b in approved if b.potentiostat_name]),
        key=str.lower,
    )

    return templates.TemplateResponse(
        "potentiostats_dashboard.html",
        {
            "request": request,
            "bookings": approved,
            "bookings_json": bookings_json,
            "potentiostats": potentiostats,
            "filter_potentiostats": filter_potentiostats,
            "pot_cat_labels": pot_cat_labels,
            "calendar_colors": settings_store.get_calendar_colors(db),
            "today": date.today(),
        },
    )


# ---------------------------------------------------------------------------
# Authenticated User: My Bookings (view & cancel own bookings)
# ---------------------------------------------------------------------------
def _booking_is_in_progress(b: models.Booking, now_dt: datetime) -> bool:
    if b.status != models.STATUS_APPROVED:
        return False
    b_start, b_end = conflict._to_interval(b.start_date, b.end_date, b.start_time, b.end_time)
    now_pt = (now_dt.date(), now_dt.hour * 60 + now_dt.minute)
    return b_start <= now_pt < b_end


@app.get("/my-bookings")
def my_bookings_page(
    request: Request,
    msg: str | None = None,
    err: str | None = None,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_user),
):
    uname = current_user["username"]
    now_dt = datetime.now()
    today = now_dt.date()
    my_active = (
        db.query(models.Booking)
        .filter(
            models.Booking.user_name == uname,
            models.Booking.status.in_((models.STATUS_APPROVED, models.STATUS_PENDING)),
            models.Booking.end_date >= today,
        )
        .order_by(models.Booking.start_date, models.Booking.start_time)
        .all()
    )
    my_past = (
        db.query(models.Booking)
        .filter(
            models.Booking.user_name == uname,
            models.Booking.status == models.STATUS_APPROVED,
            models.Booking.end_date < today,
        )
        .order_by(models.Booking.end_date.desc())
        .limit(20)
        .all()
    )
    in_progress_ids = {b.id for b in my_active if _booking_is_in_progress(b, now_dt)}
    ended_today_ids = {
        b.id
        for b in my_active
        if b.status == models.STATUS_APPROVED
        and conflict._to_interval(b.start_date, b.end_date, b.start_time, b.end_time)[1]
        <= (now_dt.date(), now_dt.hour * 60 + now_dt.minute)
    }
    pot_cat_labels = _get_potentiostat_category_labels(db)
    max_advance_days = settings_store.get_max_booking_advance_days(db)
    max_allowed_date = (today + timedelta(days=max_advance_days)).isoformat()
    all_day_cutoff = settings_store.get_all_day_confirm_time_tuple(db)
    confirm_window_hours = settings_store.get_confirm_window_hours(db)
    date_fmt = settings_store.get_date_format(db)
    confirmable_ids: set[int] = set()
    confirm_opens_labels: dict[int, str] = {}
    for b in my_active:
        if b.status == models.STATUS_APPROVED and b.confirmed_at is None:
            opens_at, _ = settings_store.booking_confirmation_bounds(
                b, all_day_cutoff, confirm_window_hours
            )
            if now_dt >= opens_at:
                confirmable_ids.add(b.id)
            else:
                confirm_opens_labels[b.id] = (
                    f"{settings_store.format_date_value(opens_at.date(), date_fmt)} "
                    f"{opens_at.strftime('%H:%M')}"
                )
    return templates.TemplateResponse(
        "my_bookings.html",
        {
            "request": request,
            "username": uname,
            "active_bookings": my_active,
            "past_bookings": my_past,
            "in_progress_ids": in_progress_ids,
            "ended_today_ids": ended_today_ids,
            "confirmable_ids": confirmable_ids,
            "confirm_opens_labels": confirm_opens_labels,
            "confirm_window_hours": confirm_window_hours,
            "pot_cat_labels": pot_cat_labels,
            "max_advance_days": max_advance_days,
            "max_allowed_date": max_allowed_date,
            "today": today,
            "msg": msg,
            "err": err,
        },
    )


@app.post("/my-bookings/{booking_id}/edit")
def edit_my_booking(
    booking_id: int,
    start_date: date = Form(...),
    end_date: date = Form(...),
    all_day: str = Form(""),
    start_time: str = Form(""),
    end_time: str = Form(""),
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_user),
):
    booking = db.query(models.Booking).get(booking_id)
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    if booking.user_name != current_user["username"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only edit your own bookings.",
        )
    if booking.status not in (models.STATUS_APPROVED, models.STATUS_PENDING):
        return RedirectResponse(
            url=f"/my-bookings?err={quote_plus('Only active bookings can be edited.')}",
            status_code=303,
        )

    fmt_code = settings_store.get_date_format(db)
    eff_start = None if all_day else (start_time.strip() or None)
    eff_end = None if all_day else (end_time.strip() or None)

    try:
        validated = schemas.BookingCreate(
            user_name=booking.user_name,
            equipment=booking.equipment,
            experiment_details=booking.experiment_details or "",
            start_date=start_date,
            end_date=end_date,
            start_time=eff_start,
            end_time=eff_end,
        )
    except ValidationError as exc:
        err_msg = "; ".join(err["msg"] for err in exc.errors())
        return RedirectResponse(url=f"/my-bookings?err={quote_plus(err_msg)}", status_code=303)

    max_advance_days = settings_store.get_max_booking_advance_days(db)
    max_allowed = date.today() + timedelta(days=max_advance_days)
    if validated.start_date > max_allowed or validated.end_date > max_allowed:
        max_lbl = settings_store.format_date_value(max_allowed, fmt_code)
        return RedirectResponse(
            url=f"/my-bookings?err={quote_plus(f'Bookings can only be scheduled up to {max_advance_days} days in advance (latest allowed date: {max_lbl}).')}",
            status_code=303,
        )

    old_start, old_end = conflict._to_interval(
        booking.start_date, booking.end_date, booking.start_time, booking.end_time
    )
    new_start, new_end = conflict._to_interval(
        validated.start_date, validated.end_date, validated.start_time, validated.end_time
    )
    is_pure_shorten = old_start <= new_start and new_end <= old_end

    # Check equipment availability (extending or shifting must not collide with another booking)
    overlaps = conflict.find_conflicts(
        db,
        equipment=booking.equipment,
        start_date=validated.start_date,
        end_date=validated.end_date,
        start_time=validated.start_time,
        end_time=validated.end_time,
        exclude_id=booking.id,
    )
    if overlaps and not is_pure_shorten:
        first = overlaps[0]
        span = settings_store.format_booking_span(
            first.start_date, first.end_date, first.start_time, first.end_time, fmt_code
        )
        return RedirectResponse(
            url=f"/my-bookings?err={quote_plus(f'Cannot extend/change booking: requested time overlaps with {first.user_name} ({span}).')}",
            status_code=303,
        )

    # Check 3-channel potentiostat limit if extending outside the previous interval
    if booking.booking_type == BOOKING_TYPE_POTENTIOSTAT and not is_pure_shorten:
        active_win = settings_store.get_active_pot_open_window(db)
        exceeds, _, peak = conflict.check_user_potentiostat_channel_limit(
            db,
            user_name=booking.user_name,
            start_date=validated.start_date,
            end_date=validated.end_date,
            start_time=validated.start_time,
            end_time=validated.end_time,
            exclude_id=booking.id,
            exempt_window=active_win,
        )
        if exceeds:
            return RedirectResponse(
                url=f"/my-bookings?err={quote_plus(f'Cannot extend: that would give you {peak} concurrent potentiostat channels (limit is 3). Submit a new booking request if you need Lab Manager approval.')}",
                status_code=303,
            )

    booking.start_date = validated.start_date
    booking.end_date = validated.end_date
    booking.start_time = validated.start_time
    booking.end_time = validated.end_time
    db.commit()

    new_span = settings_store.format_booking_span(
        booking.start_date, booking.end_date, booking.start_time, booking.end_time, fmt_code
    )
    return RedirectResponse(
        url=f"/my-bookings?msg={quote_plus(f'Updated booking for {booking.equipment}: {new_span}.')}",
        status_code=303,
    )


@app.post("/my-bookings/{booking_id}/end-now")
def end_my_booking_now(
    booking_id: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_user),
):
    booking = db.query(models.Booking).get(booking_id)
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    if booking.user_name != current_user["username"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only end your own bookings.",
        )
    if booking.status != models.STATUS_APPROVED:
        return RedirectResponse(
            url=f"/my-bookings?err={quote_plus('Only active approved bookings can be ended immediately.')}",
            status_code=303,
        )

    now_dt = datetime.now()
    now_pt = (now_dt.date(), now_dt.hour * 60 + now_dt.minute)
    b_start, b_end = conflict._to_interval(
        booking.start_date, booking.end_date, booking.start_time, booking.end_time
    )
    if now_pt >= b_end:
        return RedirectResponse(
            url=f"/my-bookings?msg={quote_plus('This booking has already finished.')}",
            status_code=303,
        )

    fmt_code = settings_store.get_date_format(db)
    eq = booking.equipment
    if now_pt <= b_start:
        booking.status = models.STATUS_DENIED
        db.commit()
        return RedirectResponse(
            url=f"/my-bookings?msg={quote_plus(f'Ended and released your booking for {eq} immediately.')}",
            status_code=303,
        )

    now_hhmm = now_dt.strftime("%H:%M")
    if not booking.start_time:
        booking.start_time = "00:00"
    booking.end_date = now_dt.date()
    booking.end_time = now_hhmm
    if booking.confirmed_at is None:
        booking.confirmed_at = now_dt
    db.commit()

    end_lbl = f"{settings_store.format_date_value(now_dt.date(), fmt_code)} {now_hhmm}"
    return RedirectResponse(
        url=f"/my-bookings?msg={quote_plus(f'Experiment ended for {eq} at {end_lbl}. Remaining time is now available for other lab members.')}",
        status_code=303,
    )


@app.post("/my-bookings/{booking_id}/cancel")
def cancel_my_booking(
    booking_id: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_user),
):
    booking = db.query(models.Booking).get(booking_id)
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    if booking.user_name != current_user["username"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only cancel your own bookings.",
        )
    if booking.status not in (models.STATUS_APPROVED, models.STATUS_PENDING):
        return RedirectResponse(
            url=f"/my-bookings?err={quote_plus('This booking is already cancelled or denied.')}",
            status_code=303,
        )

    eq = booking.equipment
    dates = (
        booking.start_date.isoformat()
        if booking.start_date == booking.end_date
        else f"{booking.start_date.isoformat()} to {booking.end_date.isoformat()}"
    )
    booking.status = models.STATUS_DENIED
    db.commit()
    return RedirectResponse(
        url=f"/my-bookings?msg={quote_plus(f'Cancelled your booking for {eq} ({dates}).')}",
        status_code=303,
    )


@app.post("/my-bookings/{booking_id}/confirm")
def confirm_my_booking(
    booking_id: int,
    next_url: str = Form(""),
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_user),
):
    booking = db.query(models.Booking).get(booking_id)
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found or already deleted")
    if booking.user_name != current_user["username"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only confirm your own bookings.",
        )
    if booking.status != models.STATUS_APPROVED:
        return RedirectResponse(
            url=f"/my-bookings?err={quote_plus('Only approved bookings can be confirmed.')}",
            status_code=303,
        )

    now_dt = datetime.now()
    all_day_cutoff = settings_store.get_all_day_confirm_time_tuple(db)
    confirm_window_hours = settings_store.get_confirm_window_hours(db)
    opens_at, _ = settings_store.booking_confirmation_bounds(
        booking, all_day_cutoff, confirm_window_hours
    )
    fmt_code = settings_store.get_date_format(db)
    if booking.confirmed_at is None and now_dt < opens_at:
        opens_lbl = f"{settings_store.format_date_value(opens_at.date(), fmt_code)} {opens_at.strftime('%H:%M')}"
        return RedirectResponse(
            url=f"/my-bookings?err={quote_plus(f'Too early to confirm {booking.equipment}. Confirmation opens at {opens_lbl} ({confirm_window_hours} hour(s) before start).')}",
            status_code=303,
        )

    if booking.confirmed_at is None:
        booking.confirmed_at = now_dt
        db.commit()

    eq = booking.equipment
    span = settings_store.format_booking_span(
        booking.start_date, booking.end_date, booking.start_time, booking.end_time, fmt_code
    )
    safe_next = next_url.strip()
    if safe_next and safe_next.startswith("/") and not safe_next.startswith("//") and safe_next != "/my-bookings":
        return RedirectResponse(url=safe_next, status_code=303)
    return RedirectResponse(
        url=f"/my-bookings?msg={quote_plus(f'Confirmed your booking for {eq} ({span}).')}",
        status_code=303,
    )


# ---------------------------------------------------------------------------
# Booking Confirmation Link (from night-before reminder email)
# Uses GET preview + POST confirm so email link scanners cannot auto-confirm.
# ---------------------------------------------------------------------------
@app.get("/bookings/confirm/{token}")
def confirm_booking_link_page(
    request: Request,
    token: str,
    db: Session = Depends(get_db),
):
    clean_tok = token.strip()
    booking = (
        db.query(models.Booking)
        .filter(models.Booking.confirm_token == clean_tok)
        .first()
        if clean_tok
        else None
    )
    can_confirm = True
    opens_at_label = ""
    confirm_window_hours = settings_store.get_confirm_window_hours(db)
    if booking and booking.status == models.STATUS_APPROVED and booking.confirmed_at is None:
        all_day_cutoff = settings_store.get_all_day_confirm_time_tuple(db)
        opens_at, _ = settings_store.booking_confirmation_bounds(
            booking, all_day_cutoff, confirm_window_hours
        )
        if datetime.now() < opens_at:
            can_confirm = False
            fmt_code = settings_store.get_date_format(db)
            opens_at_label = f"{settings_store.format_date_value(opens_at.date(), fmt_code)} {opens_at.strftime('%H:%M')}"

    return templates.TemplateResponse(
        "confirm_booking.html",
        {
            "request": request,
            "booking": booking,
            "token": clean_tok,
            "just_confirmed": False,
            "can_confirm": can_confirm,
            "opens_at_label": opens_at_label,
            "confirm_window_hours": confirm_window_hours,
        },
    )


@app.post("/bookings/confirm/{token}")
def confirm_booking_link_submit(
    request: Request,
    token: str,
    db: Session = Depends(get_db),
):
    verify_same_origin(request)
    clean_tok = token.strip()
    booking = (
        db.query(models.Booking)
        .filter(models.Booking.confirm_token == clean_tok)
        .first()
        if clean_tok
        else None
    )
    just_confirmed = False
    can_confirm = True
    opens_at_label = ""
    confirm_window_hours = settings_store.get_confirm_window_hours(db)
    if booking and booking.status == models.STATUS_APPROVED:
        if booking.confirmed_at is None:
            now_dt = datetime.now()
            all_day_cutoff = settings_store.get_all_day_confirm_time_tuple(db)
            opens_at, _ = settings_store.booking_confirmation_bounds(
                booking, all_day_cutoff, confirm_window_hours
            )
            if now_dt < opens_at:
                can_confirm = False
                fmt_code = settings_store.get_date_format(db)
                opens_at_label = f"{settings_store.format_date_value(opens_at.date(), fmt_code)} {opens_at.strftime('%H:%M')}"
            else:
                booking.confirmed_at = now_dt
                db.commit()
                db.refresh(booking)
                just_confirmed = True
        else:
            just_confirmed = True

    return templates.TemplateResponse(
        "confirm_booking.html",
        {
            "request": request,
            "booking": booking,
            "token": clean_tok,
            "just_confirmed": just_confirmed,
            "can_confirm": can_confirm,
            "opens_at_label": opens_at_label,
            "confirm_window_hours": confirm_window_hours,
        },
    )


# ---------------------------------------------------------------------------
# Admin: history of completed bookings
# ---------------------------------------------------------------------------
@app.get("/history")
def history(
    request: Request,
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    bookings = (
        db.query(models.Booking)
        .filter(
            models.Booking.status == models.STATUS_APPROVED,
            models.Booking.end_date < date.today(),
        )
        .order_by(models.Booking.end_date.desc())
        .all()
    )

    return templates.TemplateResponse(
        "history.html",
        {
            "request": request,
            "bookings": bookings,
        },
    )


# ---------------------------------------------------------------------------
# Admin: conflict resolution, devices, users, and notification settings
# ---------------------------------------------------------------------------
def _serialize_booking_for_modal(b: models.Booking) -> dict:
    return {
        "id": b.id,
        "equipment": b.equipment,
        "user_name": b.user_name,
        "start_date": b.start_date.isoformat(),
        "end_date": b.end_date.isoformat(),
        "time_label": b.time_label,
        "experiment_details": b.experiment_details or "",
        "status": b.status,
    }


@app.get("/admin")
def admin_panel(
    request: Request,
    msg: str | None = None,
    err: str | None = None,
    db: Session = Depends(get_db),
    actor: dict = Depends(require_manager_or_admin),
):
    conflicts_by_id = conflict.all_conflicting_bookings(db)
    pot_limit_by_id = conflict.all_potentiostat_limit_violations(db)

    pending = (
        db.query(models.Booking)
        .filter(models.Booking.status == models.STATUS_PENDING)
        .order_by(models.Booking.start_date, models.Booking.start_time)
        .all()
    )
    approved = (
        db.query(models.Booking)
        .filter(models.Booking.status == models.STATUS_APPROVED)
        .order_by(models.Booking.start_date, models.Booking.start_time)
        .all()
    )
    denied = (
        db.query(models.Booking)
        .filter(models.Booking.status == models.STATUS_DENIED)
        .order_by(models.Booking.updated_at.desc())
        .limit(25)
        .all()
    )

    # Also compute which denied bookings would collide with live bookings if re-approved
    denied_conflicts_by_id: dict[int, list[models.Booking]] = {}
    for b in denied:
        c_list = conflict.find_conflicts(
            db,
            equipment=b.equipment,
            start_date=b.start_date,
            end_date=b.end_date,
            start_time=b.start_time,
            end_time=b.end_time,
            exclude_id=b.id,
            statuses=(models.STATUS_PENDING, models.STATUS_APPROVED),
        )
        if c_list:
            denied_conflicts_by_id[b.id] = c_list

    # Build JSON options map for the interactive Conflict Resolution Popup Modal
    conflict_modal_options: dict[str, list[dict]] = {}
    for b in pending:
        if b.id in conflicts_by_id:
            group = [b] + conflicts_by_id[b.id]
            seen = set()
            unique_group = []
            for item in group:
                if item.id not in seen:
                    seen.add(item.id)
                    unique_group.append(_serialize_booking_for_modal(item))
            conflict_modal_options[str(b.id)] = unique_group

    for b in denied:
        if b.id in denied_conflicts_by_id:
            group = [b] + denied_conflicts_by_id[b.id]
            seen = set()
            unique_group = []
            for item in group:
                if item.id not in seen:
                    seen.add(item.id)
                    unique_group.append(_serialize_booking_for_modal(item))
            conflict_modal_options[str(b.id)] = unique_group

    # Clean summary for >3-channel potentiostat overbookings:
    # shows ONLY who is overbooking, for what date(s), and which channels are overbooked.
    date_fmt = settings_store.get_date_format(db)
    pot_overbook_summary: dict[int, dict] = {}
    for b in pending:
        if b.id in pot_limit_by_id:
            all_ch = [b.equipment] + [ob.equipment for ob in pot_limit_by_id[b.id]]
            unique_channels: list[str] = []
            seen_ch: set[str] = set()
            for ch in all_ch:
                if ch not in seen_ch:
                    seen_ch.add(ch)
                    unique_channels.append(ch)
            date_str = settings_store.format_booking_span(
                b.start_date, b.end_date, b.start_time, b.end_time, date_fmt
            )
            pot_overbook_summary[b.id] = {
                "user_name": b.user_name,
                "date_label": date_str,
                "time_label": b.time_label,
                "requested_channel": b.equipment,
                "channels": unique_channels,
            }

    users = db.query(User).order_by(User.username).all()
    devices = db.query(Device).order_by(Device.name).all()
    potentiostats = _get_potentiostats_payload(db)
    pot_cat_labels = _get_potentiostat_category_labels(db)
    reminder_time = settings_store.get_reminder_time_str(db)
    all_day_confirm_time = settings_store.get_all_day_confirm_time_str(db)
    confirm_window_hours = settings_store.get_confirm_window_hours(db)

    return templates.TemplateResponse(
        "admin.html",
        {
            "request": request,
            "pending": pending,
            "approved": approved,
            "denied": denied,
            "conflicts_by_id": conflicts_by_id,
            "pot_limit_by_id": pot_limit_by_id,
            "pot_overbook_summary": pot_overbook_summary,
            "denied_conflicts_by_id": denied_conflicts_by_id,
            "conflict_modal_options": conflict_modal_options,
            "users": users,
            "devices": devices,
            "potentiostats": potentiostats,
            "pot_cat_labels": pot_cat_labels,
            "reminder_time": reminder_time,
            "all_day_confirm_time": all_day_confirm_time,
            "confirm_window_hours": confirm_window_hours,
            "is_full_admin": actor["role"] == "admin",
            "actor_username": actor["username"],
            "admin_msg": msg,
            "admin_err": err,
        },
    )


@app.get("/admin/system")
def admin_system_panel(
    request: Request,
    msg: str | None = None,
    err: str | None = None,
    db: Session = Depends(get_db),
    admin_username: str = Depends(require_admin),
):
    return templates.TemplateResponse(
        "admin_system.html",
        {
            "request": request,
            "actor_username": admin_username,
            "is_full_admin": True,
            "notif_cfg": notifications.get_notification_config(db),
            "date_format": settings_store.get_date_format(db),
            "date_format_options": settings_store.DATE_FORMAT_OPTIONS,
            "calendar_colors": settings_store.get_calendar_colors(db),
            "pot_open_cfg": settings_store.get_pot_open_window_config(db),
            "weekday_options": settings_store.WEEKDAY_OPTIONS,
            "max_advance_days": settings_store.get_max_booking_advance_days(db),
            "pw_policy": settings_store.get_password_policy(db),
            "booking_media": settings_store.get_booking_media_config(db),
            "admin_msg": msg,
            "admin_err": err,
        },
    )


@app.post("/admin/settings/date-format")
def admin_save_date_format(
    date_format: str = Form("DD/MM/YY"),
    db: Session = Depends(get_db),
    _admin: str = Depends(require_admin),
):
    code = date_format.strip().upper()
    if code not in settings_store.DATE_FORMAT_MAP:
        return RedirectResponse(
            url=f"/admin/system?err={quote_plus('Please select a valid date format.')}",
            status_code=303,
        )
    settings_store.set_raw(db, settings_store.SETTING_DATE_FORMAT, code)
    db.commit()
    return RedirectResponse(
        url=f"/admin/system?msg={quote_plus(f'Date format updated to {code}.')}",
        status_code=303,
    )


@app.post("/admin/settings/reminder-time")
def admin_save_reminder_time(
    reminder_time: str = Form(...),
    all_day_confirm_time: str = Form("09:00"),
    confirm_window_hours: int = Form(24),
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    clean_t = reminder_time.strip()
    clean_all_day = all_day_confirm_time.strip()
    if not settings_store.is_valid_hhmm(clean_t) or not settings_store.is_valid_hhmm(clean_all_day):
        return RedirectResponse(
            url=f"/admin?err={quote_plus('Both reminder time and all-day confirmation cutoff must be in 24-hour HH:MM format.')}",
            status_code=303,
        )
    if not (1 <= confirm_window_hours <= 720):
        return RedirectResponse(
            url=f"/admin?err={quote_plus('Confirmation advance window must be between 1 and 720 hours.')}",
            status_code=303,
        )
    settings_store.set_raw(db, settings_store.SETTING_REMINDER_TIME, clean_t)
    settings_store.set_raw(db, settings_store.SETTING_ALL_DAY_CONFIRM_TIME, clean_all_day)
    settings_store.set_raw(db, settings_store.SETTING_CONFIRM_WINDOW_HOURS, str(confirm_window_hours))
    db.commit()
    return RedirectResponse(
        url=f"/admin?msg={quote_plus(f'Updated reminder time ({clean_t}), All-Day cutoff ({clean_all_day}), and confirmation window ({confirm_window_hours}h before start).')}",
        status_code=303,
    )


@app.post("/admin/settings/booking-horizon")
def admin_save_booking_horizon(
    max_advance_days: int = Form(...),
    db: Session = Depends(get_db),
    _admin: str = Depends(require_admin),
):
    if not (1 <= max_advance_days <= 3650):
        return RedirectResponse(
            url=f"/admin/system?err={quote_plus('Advance booking limit must be between 1 and 3650 days.')}",
            status_code=303,
        )
    settings_store.set_raw(db, settings_store.SETTING_MAX_BOOKING_ADVANCE_DAYS, str(max_advance_days))
    db.commit()
    return RedirectResponse(
        url=f"/admin/system?msg={quote_plus(f'Bookings are now allowed up to {max_advance_days} day(s) in advance.')}",
        status_code=303,
    )


@app.post("/admin/settings/password-policy")
def admin_save_password_policy(
    min_length: int = Form(8),
    require_upper: str = Form(""),
    require_special: str = Form(""),
    db: Session = Depends(get_db),
    _admin: str = Depends(require_admin),
):
    if not (4 <= min_length <= 64):
        return RedirectResponse(
            url=f"/admin/system?err={quote_plus('Minimum password length must be between 4 and 64 characters.')}",
            status_code=303,
        )
    upper_flag = "1" if require_upper else "0"
    special_flag = "1" if require_special else "0"
    settings_store.set_raw(db, settings_store.SETTING_PW_MIN_LENGTH, str(min_length))
    settings_store.set_raw(db, settings_store.SETTING_PW_REQUIRE_UPPER, upper_flag)
    settings_store.set_raw(db, settings_store.SETTING_PW_REQUIRE_SPECIAL, special_flag)
    db.commit()

    parts = [f"min {min_length} chars"]
    if upper_flag == "1":
        parts.append("capital letter required")
    if special_flag == "1":
        parts.append("special character required")
    return RedirectResponse(
        url=f"/admin/system?msg={quote_plus('Updated user password requirements: ' + ', '.join(parts) + '.')}",
        status_code=303,
    )


@app.post("/admin/settings/potentiostat-open-window")
def admin_save_pot_open_window(
    pot_open_enabled: str = Form(""),
    start_day: int = Form(3),
    start_time: str = Form("14:00"),
    end_day: int = Form(6),
    end_time: str = Form("08:00"),
    db: Session = Depends(get_db),
    _admin: str = Depends(require_admin),
):
    st = start_time.strip()
    et = end_time.strip()
    if not (0 <= start_day <= 6 and 0 <= end_day <= 6):
        return RedirectResponse(
            url=f"/admin/system?err={quote_plus('Please select valid days of the week.')}",
            status_code=303,
        )
    if not settings_store.is_valid_hhmm(st) or not settings_store.is_valid_hhmm(et):
        return RedirectResponse(
            url=f"/admin/system?err={quote_plus('Start and end times must be in HH:MM 24-hour format.')}",
            status_code=303,
        )
    enabled_flag = "1" if pot_open_enabled else "0"
    settings_store.set_raw(db, settings_store.SETTING_POT_OPEN_ENABLED, enabled_flag)
    settings_store.set_raw(db, settings_store.SETTING_POT_OPEN_START_DAY, str(start_day))
    settings_store.set_raw(db, settings_store.SETTING_POT_OPEN_START_TIME, st)
    settings_store.set_raw(db, settings_store.SETTING_POT_OPEN_END_DAY, str(end_day))
    settings_store.set_raw(db, settings_store.SETTING_POT_OPEN_END_TIME, et)
    db.commit()
    s_name = settings_store.WEEKDAY_NAMES[start_day]
    e_name = settings_store.WEEKDAY_NAMES[end_day]
    state = f"enabled ({s_name} {st} → {e_name} {et})" if enabled_flag == "1" else "disabled"
    return RedirectResponse(
        url=f"/admin/system?msg={quote_plus(f'Potentiostat unlimited-channel open window {state}.')}",
        status_code=303,
    )


@app.post("/admin/settings/calendar-colors")
def admin_save_calendar_colors(
    reset_defaults: str = Form(""),
    color_selected: str = Form("#0d6efd"),
    color_booked_full: str = Form("#dc3545"),
    color_booked_partial: str = Form("#f1aeb5"),
    color_my_booking: str = Form("#198754"),
    color_my_partial: str = Form("#a3cfbb"),
    color_approved_allday: str = Form("#28a745"),
    color_approved_partial: str = Form("#20c997"),
    color_approved_weekend: str = Form("#fd7e14"),
    color_weekend: str = Form("#dbe9f6"),
    color_holiday: str = Form("#e8daef"),
    db: Session = Depends(get_db),
    _admin: str = Depends(require_admin),
):
    if reset_defaults == "1":
        for name, default_hex in settings_store.DEFAULT_CALENDAR_COLORS.items():
            settings_store.set_raw(db, f"{settings_store.COLOR_SETTING_PREFIX}{name}", default_hex)
        db.commit()
        return RedirectResponse(
            url=f"/admin/system?msg={quote_plus('Calendar colors reset to defaults.')}",
            status_code=303,
        )

    submitted = {
        "selected": color_selected,
        "booked_full": color_booked_full,
        "booked_partial": color_booked_partial,
        "my_booking": color_my_booking,
        "my_partial": color_my_partial,
        "approved_allday": color_approved_allday,
        "approved_partial": color_approved_partial,
        "approved_weekend": color_approved_weekend,
        "weekend": color_weekend,
        "holiday": color_holiday,
    }
    for name, val in submitted.items():
        clean = val.strip().lower()
        if not settings_store.is_valid_hex_color(clean):
            return RedirectResponse(
                url=f"/admin/system?err={quote_plus(f'Invalid color value for {name}.')}",
                status_code=303,
            )
        settings_store.set_raw(db, f"{settings_store.COLOR_SETTING_PREFIX}{name}", clean)
    db.commit()
    return RedirectResponse(
        url=f"/admin/system?msg={quote_plus('Calendar colors updated.')}",
        status_code=303,
    )


@app.post("/admin/settings/booking-media")
async def admin_save_booking_media(
    media_enabled: str = Form(""),
    media_caption: str = Form(""),
    media_file: UploadFile | None = File(None),
    db: Session = Depends(get_db),
    _admin: str = Depends(require_admin),
):
    enabled_flag = "1" if media_enabled else "0"
    clean_caption = media_caption.strip()[:200]
    settings_store.set_raw(db, settings_store.SETTING_MEDIA_ENABLED, enabled_flag)
    settings_store.set_raw(db, settings_store.SETTING_MEDIA_CAPTION, clean_caption)

    uploaded_label = ""
    if media_file is not None and (media_file.filename or "").strip():
        ext = Path(media_file.filename).suffix.lower()
        spec = settings_store.ALLOWED_MEDIA_SPECS.get(ext)
        if spec is None:
            return RedirectResponse(
                url=f"/admin/system?err={quote_plus('Unsupported media type. Allowed: PNG, JPG, GIF, WEBP, MP4, WEBM, MOV.')}",
                status_code=303,
            )
        kind, mime = spec
        media_dir = settings_store.get_media_dir()
        tmp_path = media_dir / f"upload_{secrets.token_hex(8)}.tmp"
        total = 0
        header = b""
        try:
            with open(tmp_path, "wb") as out_f:
                while True:
                    chunk = await media_file.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > settings_store.MAX_MEDIA_BYTES:
                        raise ValueError("Media file is too large (maximum 25 MB).")
                    if len(header) < 32:
                        header += chunk[: 32 - len(header)]
                    out_f.write(chunk)
            if total == 0:
                raise ValueError("Uploaded media file is empty.")
            if not settings_store.detect_media_signature(header, ext):
                raise ValueError("Uploaded file content does not match its media format.")

            # Clean up any previous booking_media.* files
            for old_f in media_dir.glob("booking_media.*"):
                try:
                    old_f.unlink()
                except OSError:
                    pass

            final_name = f"booking_media{ext}"
            final_path = media_dir / final_name
            tmp_path.replace(final_path)
        except ValueError as exc:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            return RedirectResponse(
                url=f"/admin/system?err={quote_plus(str(exc))}",
                status_code=303,
            )
        except Exception as exc:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            logger.exception("Media upload failed.")
            return RedirectResponse(
                url=f"/admin/system?err={quote_plus(f'Could not save media file: {exc}')}",
                status_code=303,
            )

        settings_store.set_raw(db, settings_store.SETTING_MEDIA_FILENAME, final_name)
        settings_store.set_raw(db, settings_store.SETTING_MEDIA_MIME, mime)
        settings_store.set_raw(db, settings_store.SETTING_MEDIA_KIND, kind)
        settings_store.set_raw(db, settings_store.SETTING_MEDIA_VERSION, str(int(time.time())))
        uploaded_label = f" Uploaded new {kind} ({ext.lstrip('.').upper()})."

    db.commit()
    state = "enabled" if enabled_flag == "1" else "disabled"
    return RedirectResponse(
        url=f"/admin/system?msg={quote_plus(f'Booking page media bracket {state}.{uploaded_label}')}",
        status_code=303,
    )


@app.post("/admin/settings/booking-media/delete")
def admin_delete_booking_media(
    db: Session = Depends(get_db),
    _admin: str = Depends(require_admin),
):
    media_dir = settings_store.get_media_dir()
    for old_f in media_dir.glob("booking_media.*"):
        try:
            old_f.unlink()
        except OSError:
            pass
    settings_store.set_raw(db, settings_store.SETTING_MEDIA_ENABLED, "0")
    settings_store.set_raw(db, settings_store.SETTING_MEDIA_FILENAME, "")
    settings_store.set_raw(db, settings_store.SETTING_MEDIA_MIME, "")
    settings_store.set_raw(db, settings_store.SETTING_MEDIA_KIND, "")
    db.commit()
    return RedirectResponse(
        url=f"/admin/system?msg={quote_plus('Removed booking page media file and disabled media bracket.')}",
        status_code=303,
    )


@app.get("/media/booking-banner")
def serve_booking_media(
    db: Session = Depends(get_db),
    _user: dict = Depends(require_user),
):
    cfg = settings_store.get_booking_media_config(db)
    if not cfg["has_file"] or cfg["file_path"] is None:
        raise HTTPException(status_code=404, detail="No booking media configured")
    return FileResponse(
        path=str(cfg["file_path"]),
        media_type=cfg["mime"] or "application/octet-stream",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=300",
        },
    )


@app.post("/admin/notifications")
def admin_save_notifications(
    notify_email_to: str = Form(""),
    smtp_host: str = Form(""),
    smtp_port: str = Form("587"),
    smtp_user: str = Form(""),
    smtp_password: str = Form(""),
    smtp_from: str = Form(""),
    db: Session = Depends(get_db),
    _admin: str = Depends(require_admin),
):
    notifications.set_setting(db, notifications.SETTING_NOTIFY_EMAIL_TO, notify_email_to)
    notifications.set_setting(db, notifications.SETTING_SMTP_HOST, smtp_host)
    notifications.set_setting(db, notifications.SETTING_SMTP_PORT, smtp_port or "587")
    notifications.set_setting(db, notifications.SETTING_SMTP_USER, smtp_user)
    if smtp_password.strip():
        notifications.set_setting(db, notifications.SETTING_SMTP_PASSWORD, smtp_password)
    notifications.set_setting(db, notifications.SETTING_SMTP_FROM, smtp_from)
    db.commit()
    return RedirectResponse(
        url=f"/admin/system?msg={quote_plus('Collision email notification settings saved.')}",
        status_code=303,
    )


@app.post("/admin/notifications/test")
def admin_test_notification(
    db: Session = Depends(get_db),
    _admin: str = Depends(require_admin),
):
    ok, detail = notifications.send_test_email(db)
    param = "msg" if ok else "err"
    return RedirectResponse(url=f"/admin/system?{param}={quote_plus(detail)}", status_code=303)


@app.get("/admin/data/export")
def admin_export_data(
    db: Session = Depends(get_db),
    _admin: str = Depends(require_admin),
):
    data = backup.export_backup_dict(db)
    payload = json.dumps(data, indent=2, ensure_ascii=False)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    filename = f"lab-scheduler-backup-{ts}.json"
    return Response(
        content=payload.encode("utf-8"),
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.post("/admin/data/import")
async def admin_import_data(
    backup_file: UploadFile = File(...),
    import_mode: str = Form("replace"),
    db: Session = Depends(get_db),
    _admin: str = Depends(require_admin),
):
    raw_bytes = await backup_file.read(backup.MAX_IMPORT_BYTES + 1)
    if len(raw_bytes) > backup.MAX_IMPORT_BYTES:
        return RedirectResponse(
            url=f"/admin/system?err={quote_plus('Backup file is too large (maximum 25 MB).')}",
            status_code=303,
        )
    try:
        parsed = backup.validate_and_parse_backup(raw_bytes)
    except ValueError as exc:
        return RedirectResponse(
            url=f"/admin/system?err={quote_plus(str(exc))}",
            status_code=303,
        )

    mode = "merge" if import_mode.strip().lower() == "merge" else "replace"
    try:
        counts = backup.import_backup_dict(db, parsed, mode=mode)
    except Exception as exc:
        logger.exception("Data import failed.")
        return RedirectResponse(
            url=f"/admin/system?err={quote_plus(f'Import failed (database left unchanged): {exc}')}",
            status_code=303,
        )

    mode_label = "Replaced lab data with" if mode == "replace" else "Merged"
    summary = (
        f"{mode_label} backup: "
        f"{counts['devices']} device(s), "
        f"{counts['potentiostats']} potentiostat(s) ({counts['channels']} channel(s)), "
        f"{counts['users']} user(s), "
        f"{counts['bookings']} booking(s), "
        f"{counts['holidays']} holiday(s), "
        f"{counts['settings']} setting(s)."
    )
    return RedirectResponse(
        url=f"/admin/system?msg={quote_plus(summary)}",
        status_code=303,
    )


@app.post("/admin/devices/create")
def admin_create_device(
    name: str = Form(...),
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    clean_name = name.strip()
    if not clean_name or len(clean_name) > 120:
        return RedirectResponse(
            url=f"/admin?err={quote_plus('Device name must be 1 to 120 characters.')}",
            status_code=303,
        )
    if db.query(Device).filter(Device.name == clean_name).first():
        return RedirectResponse(
            url=f"/admin?err={quote_plus(f'Device \"{clean_name}\" already exists.')}",
            status_code=303,
        )
    db.add(Device(name=clean_name))
    db.commit()
    return RedirectResponse(
        url=f"/admin?msg={quote_plus(f'Added device \"{clean_name}\".')}",
        status_code=303,
    )


@app.post("/admin/devices/{device_id}/rename")
def admin_rename_device(
    device_id: int,
    new_name: str = Form(...),
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    device = db.query(Device).get(device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    clean_name = new_name.strip()
    if not clean_name or len(clean_name) > 120:
        return RedirectResponse(
            url=f"/admin?err={quote_plus('Device name must be 1 to 120 characters.')}",
            status_code=303,
        )
    if clean_name == device.name:
        return RedirectResponse(url="/admin", status_code=303)
    if db.query(Device).filter(Device.name == clean_name).first():
        return RedirectResponse(
            url=f"/admin?err={quote_plus(f'Device \"{clean_name}\" already exists.')}",
            status_code=303,
        )
    old_name = device.name
    device.name = clean_name
    # Cascade rename to existing device bookings so schedules and conflicts stay consistent
    db.query(Booking).filter(
        Booking.booking_type == BOOKING_TYPE_DEVICE,
        Booking.equipment == old_name,
    ).update({Booking.equipment: clean_name}, synchronize_session=False)
    db.commit()
    return RedirectResponse(
        url=f"/admin?msg={quote_plus(f'Renamed device \"{old_name}\" to \"{clean_name}\".')}",
        status_code=303,
    )


@app.post("/admin/devices/{device_id}/status")
def admin_device_status(
    device_id: int,
    status_value: str = Form(...),
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    device = db.query(Device).get(device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    st = status_value.strip().lower()
    if st not in ALL_EQUIP_STATUSES:
        st = EQUIP_STATUS_AVAILABLE
    device.status = st
    db.commit()
    labels = {"available": "Available", "service": "Down for Service", "broken": "Broken"}
    return RedirectResponse(
        url=f"/admin?msg={quote_plus(f'Marked device \"{device.name}\" as {labels[st]}.')}",
        status_code=303,
    )


@app.post("/admin/devices/{device_id}/delete")
def admin_delete_device(
    device_id: int,
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    device = db.query(Device).get(device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    dname = device.name
    db.delete(device)
    db.commit()
    return RedirectResponse(
        url=f"/admin?msg={quote_plus(f'Removed device \"{dname}\" from the list.')}",
        status_code=303,
    )


@app.post("/admin/potentiostats/categories")
def admin_update_pot_categories(
    cat1_name: str = Form(...),
    cat2_name: str = Form(...),
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    c1 = cat1_name.strip()
    c2 = cat2_name.strip()
    if not c1 or not c2 or len(c1) > 80 or len(c2) > 80:
        return RedirectResponse(
            url=f"/admin?err={quote_plus('Both category names must be 1 to 80 characters.')}",
            status_code=303,
        )
    notifications.set_setting(db, SETTING_POT_CAT1, c1)
    notifications.set_setting(db, SETTING_POT_CAT2, c2)
    db.commit()
    return RedirectResponse(
        url=f"/admin?msg={quote_plus(f'Updated potentiostat channel categories to \"{c1}\" and \"{c2}\".')}",
        status_code=303,
    )


@app.post("/admin/potentiostats/create")
def admin_create_potentiostat(
    name: str = Form(...),
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    clean_name = name.strip()
    if not clean_name or len(clean_name) > 120:
        return RedirectResponse(
            url=f"/admin?err={quote_plus('Potentiostat name must be 1 to 120 characters.')}",
            status_code=303,
        )
    if db.query(Potentiostat).filter(Potentiostat.name == clean_name).first():
        return RedirectResponse(
            url=f"/admin?err={quote_plus(f'Potentiostat \"{clean_name}\" already exists.')}",
            status_code=303,
        )
    db.add(Potentiostat(name=clean_name))
    db.commit()
    return RedirectResponse(
        url=f"/admin?msg={quote_plus(f'Added potentiostat \"{clean_name}\". You can now add its channels below.')}",
        status_code=303,
    )


@app.post("/admin/potentiostats/{pot_id}/rename")
def admin_rename_potentiostat(
    pot_id: int,
    new_name: str = Form(...),
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    pot = db.query(Potentiostat).get(pot_id)
    if not pot:
        raise HTTPException(status_code=404, detail="Potentiostat not found")
    clean_name = new_name.strip()
    if not clean_name or len(clean_name) > 120:
        return RedirectResponse(
            url=f"/admin?err={quote_plus('Potentiostat name must be 1 to 120 characters.')}",
            status_code=303,
        )
    if clean_name == pot.name:
        return RedirectResponse(url="/admin", status_code=303)
    if db.query(Potentiostat).filter(Potentiostat.name == clean_name).first():
        return RedirectResponse(
            url=f"/admin?err={quote_plus(f'Potentiostat \"{clean_name}\" already exists.')}",
            status_code=303,
        )
    old_name = pot.name
    pot.name = clean_name
    # Cascade rename to existing potentiostat bookings
    pot_bookings = (
        db.query(Booking)
        .filter(
            Booking.booking_type == BOOKING_TYPE_POTENTIOSTAT,
            Booking.potentiostat_name == old_name,
        )
        .all()
    )
    prefix = f"{old_name} — "
    for b in pot_bookings:
        ch_part = b.equipment[len(prefix):] if b.equipment.startswith(prefix) else b.channel_name
        b.potentiostat_name = clean_name
        b.equipment = f"{clean_name} — {ch_part}"
    db.commit()
    return RedirectResponse(
        url=f"/admin?msg={quote_plus(f'Renamed potentiostat \"{old_name}\" to \"{clean_name}\".')}",
        status_code=303,
    )


@app.post("/admin/potentiostats/{pot_id}/status")
def admin_potentiostat_status(
    pot_id: int,
    status_value: str = Form(...),
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    pot = db.query(Potentiostat).get(pot_id)
    if not pot:
        raise HTTPException(status_code=404, detail="Potentiostat not found")
    st = status_value.strip().lower()
    if st not in ALL_EQUIP_STATUSES:
        st = EQUIP_STATUS_AVAILABLE
    pot.status = st
    db.commit()
    labels = {"available": "Available", "service": "Down for Service", "broken": "Broken"}
    return RedirectResponse(
        url=f"/admin?msg={quote_plus(f'Marked potentiostat \"{pot.name}\" as {labels[st]}.')}",
        status_code=303,
    )


@app.post("/admin/potentiostats/{pot_id}/delete")
def admin_delete_potentiostat(
    pot_id: int,
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    pot = db.query(Potentiostat).get(pot_id)
    if not pot:
        raise HTTPException(status_code=404, detail="Potentiostat not found")
    pname = pot.name
    db.delete(pot)
    db.commit()
    return RedirectResponse(
        url=f"/admin?msg={quote_plus(f'Removed potentiostat \"{pname}\" and its channels.')}",
        status_code=303,
    )


@app.post("/admin/potentiostats/{pot_id}/channels/create")
def admin_create_potentiostat_channel(
    pot_id: int,
    channel_name: str = Form(...),
    category: str = Form("1"),
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    pot = db.query(Potentiostat).get(pot_id)
    if not pot:
        raise HTTPException(status_code=404, detail="Potentiostat not found")
    clean_ch = channel_name.strip()
    cat = "2" if category.strip() == "2" else "1"
    if not clean_ch or len(clean_ch) > 80:
        return RedirectResponse(
            url=f"/admin?err={quote_plus('Channel name must be 1 to 80 characters.')}",
            status_code=303,
        )
    existing = (
        db.query(PotentiostatChannel)
        .filter(
            PotentiostatChannel.potentiostat_id == pot.id,
            PotentiostatChannel.name == clean_ch,
        )
        .first()
    )
    if existing:
        return RedirectResponse(
            url=f"/admin?err={quote_plus(f'Channel \"{clean_ch}\" already exists on {pot.name}.')}",
            status_code=303,
        )
    db.add(PotentiostatChannel(potentiostat_id=pot.id, name=clean_ch, category=cat))
    db.commit()
    return RedirectResponse(
        url=f"/admin?msg={quote_plus(f'Added channel \"{clean_ch}\" to {pot.name}.')}",
        status_code=303,
    )


@app.post("/admin/potentiostats/channels/{channel_id}/rename")
def admin_rename_potentiostat_channel(
    channel_id: int,
    new_name: str = Form(...),
    category: str = Form("1"),
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    ch = db.query(PotentiostatChannel).get(channel_id)
    if not ch:
        raise HTTPException(status_code=404, detail="Channel not found")
    pot = db.query(Potentiostat).get(ch.potentiostat_id)
    clean_name = new_name.strip()
    cat = "2" if category.strip() == "2" else "1"
    if not clean_name or len(clean_name) > 80:
        return RedirectResponse(
            url=f"/admin?err={quote_plus('Channel name must be 1 to 80 characters.')}",
            status_code=303,
        )
    if clean_name != ch.name:
        dup = (
            db.query(PotentiostatChannel)
            .filter(
                PotentiostatChannel.potentiostat_id == ch.potentiostat_id,
                PotentiostatChannel.name == clean_name,
            )
            .first()
        )
        if dup:
            return RedirectResponse(
                url=f"/admin?err={quote_plus(f'Channel \"{clean_name}\" already exists on {pot.name}.')}",
                status_code=303,
            )
    old_name = ch.name
    ch.name = clean_name
    ch.category = cat
    if pot:
        old_eq = f"{pot.name} — {old_name}"
        new_eq = f"{pot.name} — {clean_name}"
        db.query(Booking).filter(
            Booking.booking_type == BOOKING_TYPE_POTENTIOSTAT,
            Booking.equipment == old_eq,
        ).update(
            {Booking.equipment: new_eq, Booking.channel_category: cat},
            synchronize_session=False,
        )
    db.commit()
    return RedirectResponse(
        url=f"/admin?msg={quote_plus(f'Updated channel \"{old_name}\" -> \"{clean_name}\".')}",
        status_code=303,
    )


@app.post("/admin/potentiostats/channels/{channel_id}/status")
def admin_potentiostat_channel_status(
    channel_id: int,
    status_value: str = Form(...),
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    ch = db.query(PotentiostatChannel).get(channel_id)
    if not ch:
        raise HTTPException(status_code=404, detail="Channel not found")
    st = status_value.strip().lower()
    if st not in ALL_EQUIP_STATUSES:
        st = EQUIP_STATUS_AVAILABLE
    ch.status = st
    db.commit()
    labels = {"available": "Available", "service": "Down for Service", "broken": "Broken"}
    return RedirectResponse(
        url=f"/admin?msg={quote_plus(f'Marked channel \"{ch.name}\" as {labels[st]}.')}",
        status_code=303,
    )


@app.post("/admin/potentiostats/channels/{channel_id}/delete")
def admin_delete_potentiostat_channel(
    channel_id: int,
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    ch = db.query(PotentiostatChannel).get(channel_id)
    if not ch:
        raise HTTPException(status_code=404, detail="Channel not found")
    cname = ch.name
    db.delete(ch)
    db.commit()
    return RedirectResponse(
        url=f"/admin?msg={quote_plus(f'Removed channel \"{cname}\".')}",
        status_code=303,
    )


@app.post("/admin/users/create")
def admin_create_user(
    username: str = Form(...),
    email: str = Form(""),
    default_password: str = Form(...),
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    clean_username = username.strip()
    clean_email = email.strip()
    if not clean_username or len(clean_username) > 120:
        return RedirectResponse(
            url=f"/admin?err={quote_plus('Username must be 1 to 120 characters.')}",
            status_code=303,
        )
    if clean_email and ("@" not in clean_email or len(clean_email) > 255):
        return RedirectResponse(
            url=f"/admin?err={quote_plus('Please enter a valid email address.')}",
            status_code=303,
        )
    if len(default_password) < 4:
        return RedirectResponse(
            url=f"/admin?err={quote_plus('Default password must be at least 4 characters.')}",
            status_code=303,
        )
    existing_user = db.query(User).filter(User.username == clean_username).first()
    existing_admin = db.query(AdminCredential).filter(AdminCredential.username == clean_username).first()
    if existing_user or existing_admin:
        return RedirectResponse(
            url=f"/admin?err={quote_plus(f'Username \"{clean_username}\" already exists.')}",
            status_code=303,
        )

    db.add(
        User(
            username=clean_username,
            email=clean_email,
            password_hash=hash_password(default_password),
            is_manager=False,
            must_change_password=True,
        )
    )
    db.commit()
    return RedirectResponse(
        url=f"/admin?msg={quote_plus(f'Added lab user \"{clean_username}\" (will be prompted to set a strong password on first login).')}",
        status_code=303,
    )


@app.post("/admin/users/{user_id}/update-email")
def admin_update_user_email(
    user_id: int,
    email: str = Form(""),
    db: Session = Depends(get_db),
    actor: dict = Depends(require_manager_or_admin),
):
    user = db.query(User).get(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if actor["role"] == "manager" and user.is_manager and user.username != actor["username"]:
        return RedirectResponse(
            url=f"/admin?err={quote_plus('Only the main Lab Admin can edit another Manager account.')}",
            status_code=303,
        )
    clean_email = email.strip()
    if clean_email and ("@" not in clean_email or len(clean_email) > 255):
        return RedirectResponse(
            url=f"/admin?err={quote_plus('Please enter a valid email address.')}",
            status_code=303,
        )
    user.email = clean_email
    db.commit()
    return RedirectResponse(
        url=f"/admin?msg={quote_plus(f'Updated email for \"{user.username}\".')}",
        status_code=303,
    )


@app.post("/admin/users/{user_id}/toggle-manager")
def admin_toggle_manager(
    user_id: int,
    db: Session = Depends(get_db),
    _admin: str = Depends(require_admin),
):
    user = db.query(User).get(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    user.is_manager = not bool(user.is_manager)
    db.commit()
    status_label = "promoted to Lab Manager" if user.is_manager else "removed from Lab Manager role"
    return RedirectResponse(
        url=f"/admin?msg={quote_plus(f'User \"{user.username}\" was {status_label}.')}",
        status_code=303,
    )


@app.post("/admin/users/{user_id}/reset-password")
def admin_reset_user_password(
    user_id: int,
    new_password: str = Form(...),
    db: Session = Depends(get_db),
    actor: dict = Depends(require_manager_or_admin),
):
    user = db.query(User).get(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if actor["role"] == "manager" and user.is_manager:
        return RedirectResponse(
            url=f"/admin?err={quote_plus('Only the main Lab Admin can reset another Manager password.')}",
            status_code=303,
        )
    if len(new_password) < 4:
        return RedirectResponse(
            url=f"/admin?err={quote_plus('Password must be at least 4 characters.')}",
            status_code=303,
        )
    user.password_hash = hash_password(new_password)
    user.must_change_password = True
    db.commit()
    return RedirectResponse(
        url=f"/admin?msg={quote_plus(f'Reset password for \"{user.username}\" (they will be required to choose a new strong password on next login).')}",
        status_code=303,
    )


@app.post("/admin/users/{user_id}/delete")
def admin_delete_user(
    user_id: int,
    db: Session = Depends(get_db),
    actor: dict = Depends(require_manager_or_admin),
):
    user = db.query(User).get(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if actor["role"] == "manager" and (user.is_manager or user.username == actor["username"]):
        return RedirectResponse(
            url=f"/admin?err={quote_plus('Only the main Lab Admin can delete a Lab Manager account.')}",
            status_code=303,
        )
    uname = user.username
    db.delete(user)
    db.commit()
    return RedirectResponse(
        url=f"/admin?msg={quote_plus(f'Deleted user \"{uname}\".')}",
        status_code=303,
    )


# ---------------------------------------------------------------------------
# Admin & Manager Holidays Tab (/admin/holidays) — supports future years!
# ---------------------------------------------------------------------------
@app.get("/admin/holidays")
def admin_holidays_page(
    request: Request,
    year: int | None = None,
    msg: str | None = None,
    err: str | None = None,
    db: Session = Depends(get_db),
    actor: dict = Depends(require_manager_or_admin),
):
    current_year = date.today().year
    selected_year = year if (year and 2020 <= year <= 2100) else current_year
    start_d = date(selected_year, 1, 1)
    end_d = date(selected_year, 12, 31)
    year_holidays = (
        db.query(Holiday)
        .filter(
            Holiday.date >= start_d,
            Holiday.date <= end_d,
            Holiday.is_deleted == False,  # noqa: E712
        )
        .order_by(Holiday.date)
        .all()
    )
    deleted_holidays = (
        db.query(Holiday)
        .filter(
            Holiday.date >= start_d,
            Holiday.date <= end_d,
            Holiday.is_deleted == True,  # noqa: E712
        )
        .order_by(Holiday.date)
        .all()
    )

    # Summarize all years that currently have active saved holidays
    all_dates = [
        row[0]
        for row in db.query(Holiday.date).filter(Holiday.is_deleted == False).all()  # noqa: E712
    ]
    year_counts: dict[int, int] = {}
    for d in all_dates:
        year_counts[d.year] = year_counts.get(d.year, 0) + 1
    loaded_years = sorted(year_counts.items())

    return templates.TemplateResponse(
        "admin_holidays.html",
        {
            "request": request,
            "current_year": current_year,
            "selected_year": selected_year,
            "holidays": year_holidays,
            "deleted_holidays": deleted_holidays,
            "loaded_years": loaded_years,
            "is_full_admin": actor["role"] == "admin",
            "msg": msg,
            "err": err,
        },
    )


@app.post("/admin/holidays/sync")
def admin_holidays_sync(
    year: int = Form(...),
    end_year: int | None = Form(None),
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    target_end = end_year if end_year is not None else year
    if not (2020 <= year <= 2100) or not (2020 <= target_end <= 2100):
        return RedirectResponse(
            url=f"/admin/holidays?err={quote_plus('Years must be between 2020 and 2100.')}",
            status_code=303,
        )
    if target_end < year:
        target_end = year
    if target_end - year >= 10:
        return RedirectResponse(
            url=f"/admin/holidays?year={year}&err={quote_plus('You can import at most 10 years at once.')}",
            status_code=303,
        )

    total_added = 0
    total_skipped = 0
    last_source = "unavailable"
    for y in range(year, target_end + 1):
        added, skipped, src = holidays.sync_israeli_holidays_to_db(db, y)
        total_added += added
        total_skipped += skipped
        if src != "unavailable":
            last_source = src

    if last_source == "unavailable":
        return RedirectResponse(
            url=f"/admin/holidays?year={year}&err={quote_plus('Could not reach the open-access Israeli holiday calendars. Check internet access or add holidays manually.')}",
            status_code=303,
        )

    year_label = f"{year}" if year == target_end else f"{year}–{target_end}"
    summary = (
        f"Imported {total_added} holiday(s) for {year_label} from {last_source}"
        + (f" ({total_skipped} existing date(s) kept unchanged)." if total_skipped else ".")
    )
    return RedirectResponse(
        url=f"/admin/holidays?year={year}&msg={quote_plus(summary)}",
        status_code=303,
    )


@app.post("/admin/holidays/add")
def admin_holidays_add(
    holiday_date: date = Form(...),
    name: str = Form(...),
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    clean_name = name.strip()
    year = holiday_date.year
    if not clean_name or len(clean_name) > 160:
        return RedirectResponse(
            url=f"/admin/holidays?year={year}&err={quote_plus('Holiday name must be 1 to 160 characters.')}",
            status_code=303,
        )
    existing = db.query(Holiday).filter(Holiday.date == holiday_date).first()
    if existing:
        existing.name = clean_name
        existing.source = "manual"
        existing.is_deleted = False
        action_msg = f"Updated holiday on {holiday_date.isoformat()} to '{clean_name}'."
    else:
        db.add(Holiday(date=holiday_date, name=clean_name, source="manual", is_deleted=False))
        action_msg = f"Added holiday '{clean_name}' on {holiday_date.isoformat()}."
    db.commit()
    return RedirectResponse(
        url=f"/admin/holidays?year={year}&msg={quote_plus(action_msg)}",
        status_code=303,
    )


def _parse_flexible_holiday_date(raw_date: str) -> date | None:
    s = raw_date.strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y", "%d.%m.%Y", "%d.%m.%y"):
        try:
            d = datetime.strptime(s, fmt).date()
            if 2020 <= d.year <= 2100:
                return d
        except ValueError:
            continue
    return None


@app.post("/admin/holidays/batch-add-range")
def admin_holidays_batch_add_range(
    start_date: date = Form(...),
    end_date: date = Form(...),
    name: str = Form(...),
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    clean_name = name.strip()
    year = start_date.year
    if not clean_name or len(clean_name) > 160:
        return RedirectResponse(
            url=f"/admin/holidays?year={year}&err={quote_plus('Holiday name must be 1 to 160 characters.')}",
            status_code=303,
        )
    if end_date < start_date:
        return RedirectResponse(
            url=f"/admin/holidays?year={year}&err={quote_plus('End date must be on or after start date.')}",
            status_code=303,
        )
    num_days = (end_date - start_date).days + 1
    if num_days > 60:
        return RedirectResponse(
            url=f"/admin/holidays?year={year}&err={quote_plus('You can add at most 60 consecutive days in one range.')}",
            status_code=303,
        )

    added = 0
    updated = 0
    cur = start_date
    while cur <= end_date:
        existing = db.query(Holiday).filter(Holiday.date == cur).first()
        if existing:
            existing.name = clean_name
            existing.source = "manual"
            existing.is_deleted = False
            updated += 1
        else:
            db.add(Holiday(date=cur, name=clean_name, source="manual", is_deleted=False))
            added += 1
        cur += timedelta(days=1)
    db.commit()

    df = settings_store.get_date_format(db)
    s_lbl = settings_store.format_date_value(start_date, df)
    e_lbl = settings_store.format_date_value(end_date, df)
    summary = f"Batch added '{clean_name}' ({s_lbl} to {e_lbl}): {added} added, {updated} updated."
    return RedirectResponse(
        url=f"/admin/holidays?year={year}&msg={quote_plus(summary)}",
        status_code=303,
    )


@app.post("/admin/holidays/batch-add-list")
def admin_holidays_batch_add_list(
    bulk_lines: str = Form(...),
    year: int = Form(...),
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    lines = [ln.strip() for ln in bulk_lines.splitlines() if ln.strip()]
    if not lines:
        return RedirectResponse(
            url=f"/admin/holidays?year={year}&err={quote_plus('Please enter at least one holiday line.')}",
            status_code=303,
        )
    if len(lines) > 200:
        return RedirectResponse(
            url=f"/admin/holidays?year={year}&err={quote_plus('You can batch-add at most 200 lines at once.')}",
            status_code=303,
        )

    added = 0
    updated = 0
    bad_lines: list[int] = []
    first_year = year

    for idx, line in enumerate(lines, start=1):
        # Match leading date token followed by separator (, ; - : or whitespace) and holiday name
        m = re.match(r"^(\d{4}-\d{2}-\d{2}|\d{1,2}[/.]\d{1,2}[/.]\d{2,4})\s*(?:[,;:\-–—\t]|\s)\s*(.+)$", line)
        if not m:
            bad_lines.append(idx)
            continue
        parsed_d = _parse_flexible_holiday_date(m.group(1))
        hname = m.group(2).strip()[:160]
        if parsed_d is None or not hname:
            bad_lines.append(idx)
            continue
        if added == 0 and updated == 0:
            first_year = parsed_d.year
        existing = db.query(Holiday).filter(Holiday.date == parsed_d).first()
        if existing:
            existing.name = hname
            existing.source = "manual"
            existing.is_deleted = False
            updated += 1
        else:
            db.add(Holiday(date=parsed_d, name=hname, source="manual", is_deleted=False))
            added += 1

    if added == 0 and updated == 0:
        return RedirectResponse(
            url=f"/admin/holidays?year={year}&err={quote_plus('Could not parse any valid lines. Use format: DD/MM/YY, Holiday Name (or YYYY-MM-DD, Holiday Name).')}",
            status_code=303,
        )

    db.commit()
    summary = f"Batch add complete: {added} added, {updated} updated."
    if bad_lines:
        skipped = ", ".join(str(n) for n in bad_lines[:8])
        summary += f" Skipped {len(bad_lines)} invalid line(s): #{skipped}."
    return RedirectResponse(
        url=f"/admin/holidays?year={first_year}&msg={quote_plus(summary)}",
        status_code=303,
    )


@app.post("/admin/holidays/batch-delete")
def admin_holidays_batch_delete(
    holiday_ids: list[int] = Form(default=[]),
    delete_all_year: str = Form(""),
    year: int = Form(...),
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    if delete_all_year == "1":
        start_d = date(year, 1, 1)
        end_d = date(year, 12, 31)
        rows = (
            db.query(Holiday)
            .filter(
                Holiday.date >= start_d,
                Holiday.date <= end_d,
                Holiday.is_deleted == False,  # noqa: E712
            )
            .all()
        )
    else:
        if not holiday_ids:
            return RedirectResponse(
                url=f"/admin/holidays?year={year}&err={quote_plus('Select at least one holiday to delete.')}",
                status_code=303,
            )
        rows = (
            db.query(Holiday)
            .filter(
                Holiday.id.in_(holiday_ids),
                Holiday.is_deleted == False,  # noqa: E712
            )
            .all()
        )

    count = len(rows)
    for r in rows:
        r.is_deleted = True
        r.source = "manual"
    db.commit()
    return RedirectResponse(
        url=f"/admin/holidays?year={year}&msg={quote_plus(f'Removed {count} holiday(s). Future imports will keep these dates excluded.')}",
        status_code=303,
    )


@app.post("/admin/holidays/batch-restore")
def admin_holidays_batch_restore(
    year: int = Form(...),
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    start_d = date(year, 1, 1)
    end_d = date(year, 12, 31)
    rows = (
        db.query(Holiday)
        .filter(
            Holiday.date >= start_d,
            Holiday.date <= end_d,
            Holiday.is_deleted == True,  # noqa: E712
        )
        .all()
    )
    count = len(rows)
    for r in rows:
        r.is_deleted = False
    db.commit()
    return RedirectResponse(
        url=f"/admin/holidays?year={year}&msg={quote_plus(f'Restored {count} removed holiday(s) in {year}.')}",
        status_code=303,
    )


@app.post("/admin/holidays/{holiday_id}/edit")
def admin_holidays_edit(
    holiday_id: int,
    name: str = Form(...),
    year: int = Form(...),
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    row = db.query(Holiday).get(holiday_id)
    if not row:
        raise HTTPException(status_code=404, detail="Holiday not found")
    clean_name = name.strip()
    if not clean_name or len(clean_name) > 160:
        return RedirectResponse(
            url=f"/admin/holidays?year={year}&err={quote_plus('Holiday name must be 1 to 160 characters.')}",
            status_code=303,
        )
    row.name = clean_name
    row.source = "manual"
    db.commit()
    return RedirectResponse(
        url=f"/admin/holidays?year={year}&msg={quote_plus(f'Renamed holiday on {row.date.isoformat()} to \"{clean_name}\".')}",
        status_code=303,
    )


@app.post("/admin/holidays/{holiday_id}/delete")
def admin_holidays_delete(
    holiday_id: int,
    year: int = Form(...),
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    row = db.query(Holiday).get(holiday_id)
    if not row:
        raise HTTPException(status_code=404, detail="Holiday not found")
    hdate = row.date.isoformat()
    hname = row.name
    # Soft-delete so future open-calendar imports never re-add this date
    row.is_deleted = True
    row.source = "manual"
    db.commit()
    return RedirectResponse(
        url=f"/admin/holidays?year={year}&msg={quote_plus(f'Removed holiday \"{hname}\" ({hdate}). Future imports will keep this date excluded.')}",
        status_code=303,
    )


@app.post("/admin/holidays/{holiday_id}/restore")
def admin_holidays_restore(
    holiday_id: int,
    year: int = Form(...),
    db: Session = Depends(get_db),
    _actor: dict = Depends(require_manager_or_admin),
):
    row = db.query(Holiday).get(holiday_id)
    if not row:
        raise HTTPException(status_code=404, detail="Holiday not found")
    row.is_deleted = False
    db.commit()
    return RedirectResponse(
        url=f"/admin/holidays?year={year}&msg={quote_plus(f'Restored holiday \"{row.name}\" ({row.date.isoformat()}).')}",
        status_code=303,
    )


@app.get("/admin/settings")
def admin_settings_form(
    request: Request,
    admin: str = Depends(require_admin),
):
    return templates.TemplateResponse(
        "admin_settings.html",
        {"request": request, "admin_username": admin, "errors": None, "success": False},
    )


@app.post("/admin/settings")
def admin_settings_update(
    request: Request,
    current_password: str = Form(...),
    new_username: str = Form(...),
    new_password: str = Form(""),
    confirm_password: str = Form(""),
    db: Session = Depends(get_db),
    admin: str = Depends(require_admin),
):
    record = db.query(AdminCredential).filter(AdminCredential.username == admin).first()

    errors = []
    if record is None or not verify_password_constant_time(
        current_password, record.password_hash if record else None
    ):
        errors.append("Current password is incorrect.")
    if not new_username.strip():
        errors.append("New username cannot be blank.")
    if new_password and new_password != confirm_password:
        errors.append("New password and confirmation do not match.")

    if errors:
        return templates.TemplateResponse(
            "admin_settings.html",
            {"request": request, "admin_username": admin, "errors": errors, "success": False},
            status_code=422,
        )

    record.username = new_username.strip()
    if new_password:
        record.password_hash = hash_password(new_password)
    db.commit()

    resp = templates.TemplateResponse(
        "admin_settings.html",
        {"request": request, "admin_username": record.username, "errors": None, "success": True},
    )
    if request.cookies.get(SESSION_COOKIE_NAME):
        is_https = request.headers.get("x-forwarded-proto", "").lower() == "https"
        resp.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=create_session_token(record.username, "admin", record.password_hash),
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            secure=is_https,
        )
    return resp


def _approve_and_deny_conflicts(
    db: Session,
    winner: models.Booking,
    actor_name: str,
) -> list[models.Booking]:
    """
    Approves `winner`, automatically denies every overlapping live booking
    (pending or approved) on the same device & overlapping date/time, and
    emails both the approved user and any denied/revoked users.
    """
    overlapping = conflict.find_conflicts(
        db,
        equipment=winner.equipment,
        start_date=winner.start_date,
        end_date=winner.end_date,
        start_time=winner.start_time,
        end_time=winner.end_time,
        exclude_id=winner.id,
        statuses=(models.STATUS_PENDING, models.STATUS_APPROVED),
    )
    prev_statuses = {other.id: other.status for other in overlapping}
    winner.status = models.STATUS_APPROVED
    if not winner.confirm_token:
        winner.confirm_token = secrets.token_urlsafe(32)
    if winner.start_date <= date.today() and winner.confirmed_at is None:
        winner.confirmed_at = datetime.now()
    for other in overlapping:
        other.status = models.STATUS_DENIED
    db.commit()

    notifications.notify_user_booking_status(winner, "approved", actor_name, db)
    for other in overlapping:
        action = "revoked" if prev_statuses.get(other.id) == models.STATUS_APPROVED else "denied"
        notifications.notify_user_booking_status(other, action, actor_name, db)

    return overlapping


@app.post("/admin/bookings/resolve-conflict")
def resolve_conflict_choice(
    winner_id: int = Form(...),
    db: Session = Depends(get_db),
    actor: dict = Depends(require_manager_or_admin),
):
    winner = db.query(models.Booking).get(winner_id)
    if not winner:
        raise HTTPException(status_code=404, detail="Chosen booking not found")
    denied_others = _approve_and_deny_conflicts(db, winner, actor["username"])
    if denied_others:
        denied_summary = ", ".join(f"#{b.id} ({b.user_name})" for b in denied_others)
        msg = (
            f"Conflict resolved: Approved #{winner.id} ({winner.user_name} on {winner.equipment}, "
            f"{winner.start_date}–{winner.end_date} {winner.time_label}) and automatically denied "
            f"conflicting booking(s): {denied_summary}."
        )
    else:
        msg = f"Approved #{winner.id} ({winner.user_name} on {winner.equipment})."
    return RedirectResponse(url=f"/admin?msg={quote_plus(msg)}", status_code=303)


@app.post("/admin/bookings/{booking_id}/approve")
def approve_booking(
    booking_id: int,
    db: Session = Depends(get_db),
    actor: dict = Depends(require_manager_or_admin),
):
    booking = db.query(models.Booking).get(booking_id)
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    denied_others = _approve_and_deny_conflicts(db, booking, actor["username"])
    if denied_others:
        denied_summary = ", ".join(f"#{b.id} ({b.user_name})" for b in denied_others)
        msg = (
            f"Approved #{booking.id} ({booking.user_name}) and automatically denied "
            f"conflicting booking(s): {denied_summary}."
        )
        return RedirectResponse(url=f"/admin?msg={quote_plus(msg)}", status_code=303)
    return RedirectResponse(
        url=f"/admin?msg={quote_plus(f'Approved #{booking.id} ({booking.user_name} on {booking.equipment}).')}",
        status_code=303,
    )


@app.post("/admin/bookings/{booking_id}/deny")
def deny_booking(
    booking_id: int,
    db: Session = Depends(get_db),
    actor: dict = Depends(require_manager_or_admin),
):
    booking = db.query(models.Booking).get(booking_id)
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    prev_status = booking.status
    booking.status = models.STATUS_DENIED
    db.commit()
    action = "revoked" if prev_status == models.STATUS_APPROVED else "denied"
    notifications.notify_user_booking_status(booking, action, actor["username"], db)
    verb = "Revoked / cancelled" if prev_status == models.STATUS_APPROVED else "Denied"
    return RedirectResponse(
        url=f"/admin?msg={quote_plus(f'{verb} #{booking.id} ({booking.user_name} on {booking.equipment}).')}",
        status_code=303,
    )


@app.post("/admin/bookings/{booking_id}/delete")
def delete_booking(
    booking_id: int,
    db: Session = Depends(get_db),
    actor: dict = Depends(require_manager_or_admin),
):
    booking = db.query(models.Booking).get(booking_id)
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    if booking.status != models.STATUS_DENIED:
        raise HTTPException(
            status_code=400,
            detail="Only denied bookings can be deleted. Deny it first, then delete.",
        )
    db.delete(booking)
    db.commit()
    return RedirectResponse(url="/admin", status_code=303)


@app.get("/api/equipment-bookings")
def get_equipment_bookings(
    equipment: list[str] = Query(default=[]),
    db: Session = Depends(get_db),
    _user: dict = Depends(require_user),
):
    """
    Returns live (approved/pending) bookings for one or more selected devices or
    potentiostat channels so the interactive booking calendar can display booked
    hours in Red (other users) or Green (current user) and available hours blank.
    """
    clean_eq = [e.strip() for e in equipment if e and e.strip()]
    if not clean_eq:
        return []
    rows = (
        db.query(models.Booking)
        .filter(
            models.Booking.equipment.in_(clean_eq),
            models.Booking.status.in_((models.STATUS_APPROVED, models.STATUS_PENDING)),
        )
        .order_by(models.Booking.start_date, models.Booking.start_time)
        .all()
    )
    return [
        {
            "id": b.id,
            "equipment": b.equipment,
            "user_name": b.user_name,
            "experiment_details": b.experiment_details or "",
            "start_date": b.start_date.isoformat(),
            "end_date": b.end_date.isoformat(),
            "start_time": b.start_time,
            "end_time": b.end_time,
            "time_label": b.time_label,
            "status": b.status,
        }
        for b in rows
    ]


@app.get("/api/user-potentiostat-bookings")
def get_user_potentiostat_bookings(
    user_name: str = Query(""),
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_user),
):
    """
    Returns all live (approved/pending) potentiostat bookings for a user across
    ALL potentiostats and channels so the booking form can accurately warn and
    require confirmation before submitting an overbooking (>3 concurrent channels).
    """
    if current_user["role"] in ("admin", "manager") and user_name.strip():
        target_user = user_name.strip()
    else:
        target_user = current_user["username"]
    rows = (
        db.query(models.Booking)
        .filter(
            models.Booking.user_name == target_user,
            models.Booking.booking_type == BOOKING_TYPE_POTENTIOSTAT,
            models.Booking.status.in_((models.STATUS_APPROVED, models.STATUS_PENDING)),
        )
        .order_by(models.Booking.start_date, models.Booking.start_time)
        .all()
    )
    return [
        {
            "id": b.id,
            "equipment": b.equipment,
            "user_name": b.user_name,
            "start_date": b.start_date.isoformat(),
            "end_date": b.end_date.isoformat(),
            "start_time": b.start_time,
            "end_time": b.end_time,
            "time_label": b.time_label,
            "status": b.status,
        }
        for b in rows
    ]


@app.get("/api/holidays")
def get_holidays(
    year: int | None = None,
    db: Session = Depends(get_db),
    _user: dict = Depends(require_user),
):
    target_year = year if year is not None else date.today().year
    if not (2020 <= target_year <= 2100):
        return {}
    return holidays.get_holidays_for_year(db, target_year)


@app.get("/health")
def health_check():
    return {"status": "ok"}
