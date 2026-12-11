import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import smtplib
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from email.message import EmailMessage
from email.utils import formatdate
from typing import Iterator, Literal, Optional

import jwt
from fastapi import APIRouter, Depends, Form, HTTPException, Query, status
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, field_validator

logger = logging.getLogger("MediGuide.auth")
router = APIRouter(prefix="/api/auth", tags=["authentication"])
bearer_scheme = HTTPBearer(auto_error=False)
Role = Literal["doctor", "patient"]
EMAIL_REGEX = re.compile(r"^[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}$")
PASSWORD_ITERATIONS = 600_000
RESET_TOKEN_TTL_SECONDS = 30 * 60
APPLE_HANDOFF_TTL_SECONDS = 2 * 60
GOOGLE_HANDOFF_TTL_SECONDS = 2 * 60


def database_path() -> str:
    configured_path = os.getenv("MEDIGUIDE_DB_PATH", "").strip()
    if not configured_path:
        return os.path.join(os.path.dirname(__file__), "mediguide.sqlite3")
    if os.path.isabs(configured_path):
        return configured_path
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", configured_path))


def connect_db() -> sqlite3.Connection:
    connection = sqlite3.connect(database_path(), timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


@contextmanager
def db_session() -> Iterator[sqlite3.Connection]:
    connection = connect_db()
    try:
        yield connection
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def initialize_database() -> None:
    path = database_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with db_session() as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                email TEXT NOT NULL UNIQUE COLLATE NOCASE,
                name TEXT NOT NULL,
                password_hash TEXT,
                role TEXT NOT NULL CHECK (role IN ('doctor', 'patient')),
                avatar TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                login_method TEXT NOT NULL DEFAULT 'password',
                google_sub TEXT
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS sessions_expiry_idx ON sessions(expires_at);
            CREATE TABLE IF NOT EXISTS reset_tokens (
                token_hash TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS apple_handoffs (
                token_hash TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS google_handoffs (
                token_hash TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS google_handoffs_expiry_idx ON google_handoffs(expires_at);
            CREATE TABLE IF NOT EXISTS oauth_states (
                state_hash TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                redirect_uri TEXT NOT NULL,
                expires_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS oauth_states_expiry_idx ON oauth_states(expires_at);
            CREATE TABLE IF NOT EXISTS report_history (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                filename TEXT NOT NULL,
                report_type TEXT NOT NULL,
                analyzed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                summary_json TEXT NOT NULL,
                test_results_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS report_history_user_idx
                ON report_history(user_id, analyzed_at DESC);
            CREATE TABLE IF NOT EXISTS chat_history (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                question TEXT NOT NULL,
                reply TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS chat_history_user_idx
                ON chat_history(user_id, created_at DESC);
            """
        )
        user_columns = {
            column["name"] for column in connection.execute("PRAGMA table_info(users)")
        }
        if "created_at" not in user_columns:
            connection.execute("ALTER TABLE users ADD COLUMN created_at TEXT NOT NULL DEFAULT ''")
            connection.execute(
                "UPDATE users SET created_at = CURRENT_TIMESTAMP WHERE created_at = ''"
            )
        if "login_method" not in user_columns:
            connection.execute(
                "ALTER TABLE users ADD COLUMN login_method TEXT NOT NULL DEFAULT 'password'"
            )
        if "google_sub" not in user_columns:
            connection.execute("ALTER TABLE users ADD COLUMN google_sub TEXT")
        connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS users_google_sub_idx
            ON users(google_sub) WHERE google_sub IS NOT NULL
            """
        )
        report_columns = {
            column["name"] for column in connection.execute("PRAGMA table_info(report_history)")
        }
        if "pdf_path" not in report_columns:
            connection.execute("ALTER TABLE report_history ADD COLUMN pdf_path TEXT NOT NULL DEFAULT ''")
        if "patient_info_json" not in report_columns:
            connection.execute("ALTER TABLE report_history ADD COLUMN patient_info_json TEXT NOT NULL DEFAULT '{}'")
        if "status" not in report_columns:
            connection.execute("ALTER TABLE report_history ADD COLUMN status TEXT NOT NULL DEFAULT 'completed'")
        if "file_size" not in report_columns:
            connection.execute("ALTER TABLE report_history ADD COLUMN file_size INTEGER NOT NULL DEFAULT 0")
        if "abnormal_count" not in report_columns:
            connection.execute("ALTER TABLE report_history ADD COLUMN abnormal_count INTEGER NOT NULL DEFAULT 0")


initialize_database()


def normalize_email(email: str) -> str:
    normalized = email.strip().lower()
    if len(normalized) > 254 or not EMAIL_REGEX.fullmatch(normalized):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please provide a valid email address.",
        )
    return normalized


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PASSWORD_ITERATIONS)
    return f"pbkdf2_sha256${PASSWORD_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded_hash: Optional[str]) -> bool:
    if not encoded_hash:
        return False
    try:
        algorithm, iterations, salt_hex, digest_hex = encoded_hash.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        expected = bytes.fromhex(digest_hex)
        actual = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            bytes.fromhex(salt_hex),
            int(iterations),
        )
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def digest_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def register_oauth_state(provider: str, state: str, redirect_uri: str) -> None:
    now = int(time.time())
    with db_session() as connection:
        connection.execute("DELETE FROM oauth_states WHERE expires_at <= ?", (now,))
        connection.execute(
            """
            INSERT INTO oauth_states(state_hash, provider, redirect_uri, expires_at)
            VALUES (?, ?, ?, ?)
            """,
            (digest_token(state), provider, redirect_uri, now + 10 * 60),
        )


def consume_oauth_state(provider: str, state: str, redirect_uri: str) -> bool:
    now = int(time.time())
    with db_session() as connection:
        connection.execute("BEGIN IMMEDIATE")
        saved = connection.execute(
            """
            SELECT redirect_uri, expires_at
            FROM oauth_states
            WHERE state_hash = ? AND provider = ?
            """,
            (digest_token(state), provider),
        ).fetchone()
        if not saved:
            return False
        connection.execute(
            "DELETE FROM oauth_states WHERE state_hash = ?",
            (digest_token(state),),
        )
        return saved["expires_at"] > now and hmac.compare_digest(
            saved["redirect_uri"],
            redirect_uri,
        )


def profile(user: sqlite3.Row) -> "UserProfile":
    return UserProfile(
        id=user["id"],
        email=user["email"],
        name=user["name"],
        avatar=user["avatar"],
        role=user["role"],
        created_at=user["created_at"],
        login_method=user["login_method"],
    )


def create_session_token(
    connection: sqlite3.Connection,
    user_id: str,
    remember_me: bool,
) -> str:
    token = secrets.token_urlsafe(32)
    expires_at = int(time.time()) + (30 * 24 * 60 * 60 if remember_me else 12 * 60 * 60)
    connection.execute(
        "INSERT INTO sessions(token_hash, user_id, expires_at) VALUES (?, ?, ?)",
        (digest_token(token), user_id, expires_at),
    )
    return token


def issue_session(user_id: str, remember_me: bool) -> str:
    with db_session() as connection:
        return create_session_token(connection, user_id, remember_me)


def get_user_by_email(email: str) -> Optional[sqlite3.Row]:
    with db_session() as connection:
        return connection.execute(
            "SELECT id, email, name, password_hash, role, avatar, created_at, login_method FROM users WHERE email = ? COLLATE NOCASE",
            (email,),
        ).fetchone()


def get_user_by_id(user_id: str) -> Optional[sqlite3.Row]:
    with db_session() as connection:
        return connection.execute(
            "SELECT id, email, name, password_hash, role, avatar, created_at, login_method FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()


def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
) -> sqlite3.Row:
    if not credentials or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    with db_session() as connection:
        user = connection.execute(
            """
            SELECT users.id, users.email, users.name, users.password_hash, users.role, users.avatar,
                   users.created_at, users.login_method
            FROM sessions JOIN users ON users.id = sessions.user_id
            WHERE sessions.token_hash = ? AND sessions.expires_at > ?
            """,
            (digest_token(credentials.credentials), int(time.time())),
        ).fetchone()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Your session is invalid or has expired. Please sign in again.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


class UserProfile(BaseModel):
    id: str
    email: str
    name: str
    avatar: Optional[str] = None
    role: Role
    created_at: str
    login_method: str


class ProfileUpdateRequest(BaseModel):
    name: str = Field(min_length=2, max_length=100)
    avatar: Optional[str] = Field(default=None, max_length=2048)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        normalized = value.strip()
        if len(normalized) < 2:
            raise ValueError("Please enter your full name.")
        return normalized

    @field_validator("avatar")
    @classmethod
    def validate_avatar(cls, value: Optional[str]) -> Optional[str]:
        if value is None or not value.strip():
            return None
        parsed = urllib.parse.urlparse(value.strip())
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("Profile picture must be an HTTPS image URL.")
        return value.strip()


class ReportHistoryRequest(BaseModel):
    id: Optional[str] = None
    filename: str = Field(min_length=1, max_length=255)
    report_type: str = Field(min_length=1, max_length=120)
    summary: dict[str, object]
    test_results: list[dict[str, object]] = Field(default_factory=list, max_length=100)
    patient_info: Optional[dict[str, object]] = None
    file_size: Optional[int] = 0


class ChatHistoryRequest(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    reply: str = Field(min_length=1, max_length=12000)


class AuthResponse(BaseModel):
    success: bool
    token: Optional[str] = None
    user: Optional[UserProfile] = None
    message: str


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=8, max_length=128)
    remember_me: bool = True
    expected_role: Optional[Role] = None


class SignupRequest(BaseModel):
    name: str = Field(min_length=2, max_length=100)
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=8, max_length=128)
    role: Role = "patient"
    medical_license: Optional[str] = Field(default=None, max_length=100)
    doctor_invite_code: Optional[str] = Field(default=None, max_length=256)


class ForgotPasswordRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=32, max_length=256)
    new_password: str = Field(min_length=8, max_length=128)


class OAuthStatusResponse(BaseModel):
    google_configured: bool
    apple_configured: bool
    google_client_id: Optional[str] = None
    apple_client_id: Optional[str] = None
    message: str


class OAuthUrlResponse(BaseModel):
    configured: bool
    auth_url: Optional[str] = None
    client_id: Optional[str] = None
    message: str
    required_env_vars: list[str] = Field(default_factory=list)
    redirect_uri: Optional[str] = None


class GoogleHandoffRequest(BaseModel):
    ticket: str = Field(min_length=32, max_length=256)
    remember_me: bool = True


class AppleHandoffRequest(BaseModel):
    ticket: str = Field(min_length=32, max_length=256)
    expected_role: Optional[Role] = None


def frontend_url() -> str:
    configured_url = os.getenv("FRONTEND_URL", "").strip().rstrip("/")
    return configured_url or "http://localhost:5173"


def google_redirect_uri() -> str:
    configured_uri = os.getenv("GOOGLE_REDIRECT_URI", "").strip()
    return configured_uri or "http://127.0.0.1:8000/api/auth/google/callback"


def apple_redirect_uri() -> str:
    return os.getenv("APPLE_REDIRECT_URI", "").strip()


def apple_redirect_uri_is_valid() -> bool:
    redirect_uri = apple_redirect_uri()
    parsed = urllib.parse.urlparse(redirect_uri)
    return parsed.scheme == "https" and bool(parsed.netloc)


def google_configuration() -> tuple[str, str]:
    return (
        os.getenv("GOOGLE_CLIENT_ID", "").strip(),
        os.getenv("GOOGLE_CLIENT_SECRET", "").strip(),
    )


def google_configuration_ready(client_id: str, client_secret: str) -> bool:
    return bool(
        client_id
        and client_secret
        and "your_" not in client_id.lower()
        and "your_" not in client_secret.lower()
    )


def apple_configuration() -> tuple[str, str, str, str]:
    return (
        os.getenv("APPLE_CLIENT_ID", "").strip(),
        os.getenv("APPLE_TEAM_ID", "").strip(),
        os.getenv("APPLE_KEY_ID", "").strip(),
        os.getenv("APPLE_PRIVATE_KEY", "").replace("\\n", "\n").strip(),
    )


@router.post("/login", response_model=AuthResponse)
async def login(request: LoginRequest) -> AuthResponse:
    email = normalize_email(request.email)
    try:
        user = get_user_by_email(email)
        if not user or not verify_password(request.password, user["password_hash"]):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid email or password.",
            )
        if request.expected_role and user["role"] != request.expected_role:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"This account is not registered for {request.expected_role.capitalize()} Login.",
            )
        with db_session() as connection:
            connection.execute(
                "UPDATE users SET login_method = 'password' WHERE id = ?",
                (user["id"],),
            )
        user = get_user_by_id(user["id"])
        assert user is not None
        token = issue_session(user["id"], request.remember_me)
    except sqlite3.Error:
        logger.exception("Authentication database operation failed during sign in.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Sign in is temporarily unavailable. Please try again later.",
        ) from None

    return AuthResponse(
        success=True,
        token=token,
        user=profile(user),
        message=f"Welcome back, {user['name']}! Signed in to your {user['role'].capitalize()} dashboard.",
    )


@router.post("/signup", response_model=AuthResponse)
async def signup(request: SignupRequest) -> AuthResponse:
    name = request.name.strip()
    email = normalize_email(request.email)
    if len(name) < 2:
        raise HTTPException(status_code=400, detail="Please enter your full name.")
    if request.role == "doctor":
        configured_invite = os.getenv("DOCTOR_SIGNUP_CODE", "")
        supplied_invite = request.doctor_invite_code or ""
        if not configured_invite:
            raise HTTPException(
                status_code=403,
                detail="Doctor registration is restricted. Contact the administrator to provision a verified account.",
            )
        if not hmac.compare_digest(supplied_invite, configured_invite):
            raise HTTPException(status_code=403, detail="Doctor authorization could not be verified.")
        if not request.medical_license or len(request.medical_license.strip()) < 5:
            raise HTTPException(status_code=400, detail="A valid physician license number is required.")

    user_id = f"usr_{uuid.uuid4().hex}"
    try:
        password_hash = hash_password(request.password)
        with db_session() as connection:
            connection.execute(
                """
                INSERT INTO users(id, email, name, password_hash, role)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, email, name, password_hash, request.role),
            )
            token = create_session_token(connection, user_id, remember_me=True)
            user = connection.execute(
                """
                SELECT id, email, name, password_hash, role, avatar, created_at, login_method
                FROM users WHERE id = ?
                """,
                (user_id,),
            ).fetchone()
    except sqlite3.IntegrityError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email address already exists.",
        ) from None
    except sqlite3.Error:
        logger.exception("Authentication database operation failed during registration.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Registration is temporarily unavailable. Please try again later.",
        ) from None

    assert user is not None
    return AuthResponse(
        success=True,
        token=token,
        user=profile(user),
        message=f"Account created successfully as {request.role.capitalize()}!",
    )


@router.get("/me", response_model=UserProfile)
async def current_session(user: sqlite3.Row = Depends(get_current_user)) -> UserProfile:
    return profile(user)


@router.patch("/me", response_model=UserProfile)
async def update_current_profile(
    request: ProfileUpdateRequest,
    user: sqlite3.Row = Depends(get_current_user),
) -> UserProfile:
    with db_session() as connection:
        connection.execute(
            "UPDATE users SET name = ?, avatar = ? WHERE id = ?",
            (request.name, request.avatar, user["id"]),
        )
    updated_user = get_user_by_id(user["id"])
    assert updated_user is not None
    return profile(updated_user)


@router.post("/logout")
async def logout(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
) -> dict[str, bool]:
    if credentials and credentials.scheme.lower() == "bearer":
        with db_session() as connection:
            connection.execute(
                "DELETE FROM sessions WHERE token_hash = ?",
                (digest_token(credentials.credentials),),
            )
    return {"success": True}


@router.get("/history")
async def get_history(user: sqlite3.Row = Depends(get_current_user)) -> dict[str, list[dict]]:
    with db_session() as connection:
        reports = connection.execute(
            """
            SELECT id, filename, report_type, analyzed_at, summary_json, test_results_json,
                   pdf_path, patient_info_json, status, file_size, abnormal_count
            FROM report_history WHERE user_id = ? ORDER BY analyzed_at DESC
            """,
            (user["id"],),
        ).fetchall()
        chats = connection.execute(
            """
            SELECT id, question, reply, created_at
            FROM chat_history WHERE user_id = ? ORDER BY created_at DESC
            """,
            (user["id"],),
        ).fetchall()
    return {
        "reports": [
            {
                "id": report["id"],
                "filename": report["filename"],
                "report_type": report["report_type"],
                "analyzed_at": report["analyzed_at"],
                "summary": json.loads(report["summary_json"]),
                "test_results": json.loads(report["test_results_json"]),
                "patient_info": json.loads(report["patient_info_json"] or "{}"),
                "status": report["status"] or "completed",
                "file_size": report["file_size"] or 0,
                "abnormal_count": report["abnormal_count"] or 0,
                "has_pdf": bool(report["pdf_path"] and os.path.exists(report["pdf_path"])),
            }
            for report in reports
        ],
        "chats": [dict(chat) for chat in chats],
    }


@router.post("/history/reports", status_code=status.HTTP_201_CREATED)
async def save_report_history(
    request: ReportHistoryRequest,
    user: sqlite3.Row = Depends(get_current_user),
) -> dict[str, str]:
    report_id = request.id or f"report_{uuid.uuid4().hex}"
    
    abnormal_count = 0
    for item in request.test_results:
        st = str(item.get("status", "")).lower()
        if st and st != "normal":
            abnormal_count += 1

    with db_session() as connection:
        existing = connection.execute(
            "SELECT id FROM report_history WHERE id = ? AND user_id = ?",
            (report_id, user["id"]),
        ).fetchone()
        if existing:
            return {"id": existing["id"]}

        connection.execute(
            """
            INSERT INTO report_history(
                id, user_id, filename, report_type, summary_json, test_results_json,
                patient_info_json, abnormal_count, file_size
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                report_id,
                user["id"],
                request.filename,
                request.report_type,
                json.dumps(request.summary, ensure_ascii=False),
                json.dumps(request.test_results, ensure_ascii=False),
                json.dumps(request.patient_info or {}, ensure_ascii=False),
                abnormal_count,
                request.file_size or 0,
            ),
        )
    return {"id": report_id}


@router.get("/history/reports/{report_id}/download")
async def download_report_pdf(
    report_id: str,
    user: sqlite3.Row = Depends(get_current_user),
):
    with db_session() as connection:
        report = connection.execute(
            """
            SELECT id, filename, report_type, analyzed_at, summary_json, test_results_json,
                   patient_info_json, pdf_path
            FROM report_history WHERE id = ? AND user_id = ?
            """,
            (report_id, user["id"]),
        ).fetchone()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found or access denied.")
    
    pdf_path = report["pdf_path"]
    if pdf_path and os.path.exists(pdf_path):
        safe_filename = re.sub(r'[^a-zA-Z0-9_.-]', '_', report["filename"])
        if not safe_filename.lower().endswith(".pdf"):
            safe_filename += ".pdf"
        return FileResponse(
            path=pdf_path,
            filename=safe_filename,
            media_type="application/pdf",
        )
    
    generated_pdf = generate_report_pdf(report)
    safe_filename = re.sub(r'[^a-zA-Z0-9_.-]', '_', report["filename"])
    if not safe_filename.lower().endswith(".pdf"):
        safe_filename += ".pdf"
    return Response(
        content=generated_pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{safe_filename}"'},
    )


@router.post("/history/chats", status_code=status.HTTP_201_CREATED)
async def save_chat_history(
    request: ChatHistoryRequest,
    user: sqlite3.Row = Depends(get_current_user),
) -> dict[str, str]:
    chat_id = f"chat_{uuid.uuid4().hex}"
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO chat_history(id, user_id, question, reply)
            VALUES (?, ?, ?, ?)
            """,
            (chat_id, user["id"], request.question, request.reply),
        )
    return {"id": chat_id}


@router.delete("/history/{record_type}/{record_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_history_record(
    record_type: str,
    record_id: str,
    user: sqlite3.Row = Depends(get_current_user),
) -> None:
    if record_type == "reports":
        table_name = "report_history"
    elif record_type == "chats":
        table_name = "chat_history"
    else:
        raise HTTPException(status_code=404, detail="History record was not found.")
    with db_session() as connection:
        result = connection.execute(
            f"DELETE FROM {table_name} WHERE id = ? AND user_id = ?",
            (record_id, user["id"]),
        )
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="History record was not found.")


def smtp_settings() -> tuple[str, int, str, str, str, bool]:
    host = os.getenv("SMTP_HOST", "").strip()
    sender = os.getenv("SMTP_FROM_EMAIL", "").strip()
    username = os.getenv("SMTP_USER", "").strip()
    password = os.getenv("SMTP_PASSWORD", "")
    use_ssl = os.getenv("SMTP_USE_SSL", "false").strip().lower() == "true"
    try:
        port = int(os.getenv("SMTP_PORT", "465" if use_ssl else "587"))
    except ValueError:
        port = 0
    if not host or not sender or not 1 <= port <= 65535 or bool(username) != bool(password):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Password recovery email is unavailable because SMTP is not configured correctly.",
        )
    return host, port, sender, username, password, use_ssl


def send_reset_email(email: str, token: str, settings: tuple[str, int, str, str, str, bool]) -> None:
    host, port, sender, username, password, use_ssl = settings
    reset_url = f"{frontend_url()}/#reset_token={urllib.parse.quote(token)}"
    message = EmailMessage()
    message["Subject"] = "MediGuide AI password reset"
    message["From"] = sender
    message["To"] = email
    message["Date"] = formatdate(localtime=False, usegmt=True)
    message.set_content(
        "A password reset was requested for this email address. "
        "If you requested it, use the following single-use link within 30 minutes:\n\n"
        f"{reset_url}\n\n"
        "If you did not request this, you can ignore this message."
    )
    try:
        client = (
            smtplib.SMTP_SSL(host, port, timeout=10)
            if use_ssl
            else smtplib.SMTP(host, port, timeout=10)
        )
        with client:
            if not use_ssl:
                client.starttls()
            if username:
                client.login(username, password)
            client.send_message(message)
    except (OSError, smtplib.SMTPException) as error:
        raise RuntimeError("Password reset email delivery failed.") from error


@router.post("/forgot-password")
async def forgot_password(request: ForgotPasswordRequest) -> dict[str, object]:
    email = normalize_email(request.email)
    settings = smtp_settings()
    user = get_user_by_email(email)
    token = secrets.token_urlsafe(32)
    if user:
        with db_session() as connection:
            connection.execute(
                "DELETE FROM reset_tokens WHERE user_id = ?",
                (user["id"],),
            )
            connection.execute(
                "INSERT INTO reset_tokens(token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                (
                    digest_token(token),
                    user["id"],
                    int(time.time()) + RESET_TOKEN_TTL_SECONDS,
                ),
            )
    try:
        send_reset_email(email, token, settings)
    except RuntimeError:
        if user:
            with db_session() as connection:
                connection.execute(
                    "DELETE FROM reset_tokens WHERE token_hash = ?",
                    (digest_token(token),),
                )
        logger.error("Password reset email delivery failed.")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Password recovery email could not be delivered. Please try again later.",
        ) from None
    return {
        "success": True,
        "message": "If an account exists for this email address, password recovery instructions have been sent.",
    }


@router.post("/reset-password")
async def reset_password(request: ResetPasswordRequest) -> dict[str, object]:
    now = int(time.time())
    with db_session() as connection:
        connection.execute("BEGIN IMMEDIATE")
        reset = connection.execute(
            "SELECT user_id FROM reset_tokens WHERE token_hash = ? AND expires_at > ?",
            (digest_token(request.token), now),
        ).fetchone()
        if not reset:
            raise HTTPException(status_code=400, detail="Invalid or expired password reset token.")
        connection.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (hash_password(request.new_password), reset["user_id"]),
        )
        connection.execute("DELETE FROM reset_tokens WHERE user_id = ?", (reset["user_id"],))
        connection.execute("DELETE FROM sessions WHERE user_id = ?", (reset["user_id"],))
    return {
        "success": True,
        "message": "Password updated successfully. Please sign in with your new password.",
    }


def http_json(url: str, data: Optional[bytes] = None, headers: Optional[dict[str, str]] = None) -> dict:
    request = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, json.JSONDecodeError) as error:
        raise RuntimeError("Identity provider request failed.") from error
    if not isinstance(payload, dict):
        raise RuntimeError("Identity provider returned an invalid response.")
    return payload


def verify_google_id_token(id_token: str, client_id: str) -> dict:
    header = jwt.get_unverified_header(id_token)
    if header.get("alg") != "RS256" or not header.get("kid"):
        raise ValueError("Google returned an invalid signing algorithm.")
    jwks = http_json("https://www.googleapis.com/oauth2/v3/certs")
    key_data = next(
        (item for item in jwks.get("keys", []) if item.get("kid") == header["kid"]),
        None,
    )
    if not key_data:
        raise ValueError("Google signing key was not found.")
    public_key = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(key_data))
    claims = jwt.decode(
        id_token,
        public_key,
        algorithms=["RS256"],
        audience=client_id,
        issuer=["accounts.google.com", "https://accounts.google.com"],
        options={"require": ["exp", "iat", "iss", "aud", "sub"]},
    )
    email_verified = str(claims.get("email_verified", "")).lower() == "true"
    if (
        not email_verified
        or not isinstance(claims.get("email"), str)
        or not isinstance(claims.get("sub"), str)
        or not claims["sub"].strip()
    ):
        raise ValueError("Google returned an invalid or unverified identity.")
    return claims


def create_google_user(
    email: str,
    name: str,
    avatar: Optional[str],
    google_sub: str,
) -> sqlite3.Row:
    if not google_sub:
        raise ValueError("Google identity did not include a subject.")
    if not isinstance(avatar, str):
        avatar = None
    if avatar:
        parsed_avatar = urllib.parse.urlparse(avatar)
        if parsed_avatar.scheme != "https" or not parsed_avatar.netloc:
            avatar = None

    user_name = name.strip()[:100] or "Google User"
    with db_session() as connection:
        connection.execute("BEGIN IMMEDIATE")
        linked_user = connection.execute(
            "SELECT id FROM users WHERE google_sub = ?",
            (google_sub,),
        ).fetchone()
        email_user = connection.execute(
            "SELECT id, google_sub FROM users WHERE email = ? COLLATE NOCASE",
            (email,),
        ).fetchone()

        if linked_user and email_user and linked_user["id"] != email_user["id"]:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This Google account conflicts with an existing user account.",
            )

        if linked_user:
            user_id = linked_user["id"]
            connection.execute(
                """
                UPDATE users
                SET email = ?, name = ?, avatar = COALESCE(?, avatar), login_method = 'google'
                WHERE id = ?
                """,
                (email, user_name, avatar, user_id),
            )
        elif email_user:
            if email_user["google_sub"] and email_user["google_sub"] != google_sub:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="This email address is linked to a different Google account.",
                )
            user_id = email_user["id"]
            connection.execute(
                """
                UPDATE users
                SET google_sub = ?, name = ?, avatar = COALESCE(?, avatar), login_method = 'google'
                WHERE id = ?
                """,
                (google_sub, user_name, avatar, user_id),
            )
        else:
            user_id = f"usr_{uuid.uuid4().hex}"
            connection.execute(
                """
                INSERT INTO users(
                    id, email, name, password_hash, role, avatar, login_method, google_sub
                )
                VALUES (?, ?, ?, NULL, 'patient', ?, 'google', ?)
                """,
                (user_id, email, user_name, avatar, google_sub),
            )

        user = connection.execute(
            """
            SELECT id, email, name, password_hash, role, avatar, created_at, login_method
            FROM users WHERE id = ?
            """,
            (user_id,),
        ).fetchone()
    assert user is not None
    return user


def create_oauth_user(
    email: str,
    name: str,
    avatar: Optional[str] = None,
    update_profile: bool = False,
) -> sqlite3.Row:
    user = get_user_by_email(email)
    if user:
        if update_profile:
            with db_session() as connection:
                connection.execute(
                    """
                    UPDATE users
                    SET name = ?, avatar = COALESCE(?, avatar), login_method = 'google'
                    WHERE id = ?
                    """,
                    (name[:100] or "Google User", avatar, user["id"]),
                )
            user = get_user_by_id(user["id"])
            assert user is not None
        return user
    user_id = f"usr_{uuid.uuid4().hex}"
    with db_session() as connection:
        connection.execute(
            "INSERT INTO users(id, email, name, password_hash, role, avatar, login_method) VALUES (?, ?, ?, NULL, 'patient', ?, 'google')",
            (user_id, email, name[:100] or "MediGuide User", avatar),
        )
    user = get_user_by_id(user_id)
    assert user is not None
    return user


@router.get("/oauth-status", response_model=OAuthStatusResponse)
async def oauth_status() -> OAuthStatusResponse:
    google_id, google_secret = google_configuration()
    apple_id, apple_team, apple_key, apple_private = apple_configuration()
    google_ready = google_configuration_ready(google_id, google_secret)
    apple_ready = bool(
        apple_id
        and apple_team
        and apple_key
        and apple_private
        and "your_" not in apple_id
        and apple_redirect_uri_is_valid()
    )
    return OAuthStatusResponse(
        google_configured=google_ready,
        apple_configured=apple_ready,
        google_client_id=google_id if google_ready else None,
        apple_client_id=apple_id if apple_ready else None,
        message="OAuth provider status retrieved.",
    )


@router.get("/google/url", response_model=OAuthUrlResponse)
async def google_auth_url(state: str = Query(min_length=32, max_length=256)) -> OAuthUrlResponse:
    client_id, client_secret = google_configuration()
    required = ["GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REDIRECT_URI"]
    if not google_configuration_ready(client_id, client_secret):
        return OAuthUrlResponse(
            configured=False,
            message="Google OAuth is not fully configured on the server.",
            required_env_vars=required,
            redirect_uri=google_redirect_uri(),
        )
    try:
        register_oauth_state("google", state, google_redirect_uri())
    except sqlite3.Error:
        logger.exception("Could not save Google OAuth state.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google sign-in is temporarily unavailable. Please try again later.",
        ) from None
    params = {
        "client_id": client_id,
        "redirect_uri": google_redirect_uri(),
        "response_type": "code",
        "scope": "openid email profile",
        "prompt": "select_account",
        "state": state,
    }
    return OAuthUrlResponse(
        configured=True,
        auth_url="https://accounts.google.com/o/oauth2/v2/auth?"
        + urllib.parse.urlencode(params),
        client_id=client_id,
        message="Google OAuth authorization URL generated successfully.",
        required_env_vars=required,
        redirect_uri=google_redirect_uri(),
    )


def google_frontend_redirect(
    oauth_error: str,
    state: Optional[str] = None,
) -> RedirectResponse:
    params = {"oauth_provider": "google", "oauth_error": oauth_error}
    if state:
        params["state"] = state
    return RedirectResponse(
        f"{frontend_url()}/#{urllib.parse.urlencode(params)}",
        status_code=303,
    )


@router.get("/google/callback")
async def google_auth_callback(
    state: Optional[str] = Query(default=None, max_length=256),
    code: Optional[str] = Query(default=None, max_length=4096),
    error: Optional[str] = Query(default=None, max_length=100),
) -> RedirectResponse:
    if not state or not 32 <= len(state) <= 256:
        return google_frontend_redirect("invalid_state")

    try:
        state_valid = consume_oauth_state(
            "google",
            state,
            google_redirect_uri(),
        )
    except sqlite3.Error:
        logger.exception("Could not validate Google OAuth state.")
        return google_frontend_redirect("temporarily_unavailable", state)
    if not state_valid:
        return google_frontend_redirect("invalid_state", state)
    if error:
        return google_frontend_redirect(
            "access_denied" if error == "access_denied" else "provider_error",
            state,
        )
    if not code:
        return google_frontend_redirect("invalid_response", state)

    client_id, client_secret = google_configuration()
    if not google_configuration_ready(client_id, client_secret):
        return google_frontend_redirect("not_configured", state)

    try:
        form_data = urllib.parse.urlencode(
            {
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": google_redirect_uri(),
                "grant_type": "authorization_code",
            }
        ).encode("utf-8")
        token_data = http_json(
            "https://oauth2.googleapis.com/token",
            data=form_data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        provider_token = token_data.get("id_token")
        if not provider_token:
            raise ValueError("Google did not return an ID token.")
        claims = verify_google_id_token(provider_token, client_id)
    except RuntimeError as error:
        logger.warning("Google OAuth provider request failed.")
        return google_frontend_redirect("temporarily_unavailable", state)
    except (ValueError, jwt.PyJWTError) as error:
        logger.warning("Google OAuth authentication failed.")
        return google_frontend_redirect("authentication_failed", state)

    try:
        email = normalize_email(claims["email"])
        user = create_google_user(
            email,
            str(claims.get("name") or "Google User"),
            claims.get("picture"),
            claims["sub"],
        )
        ticket = secrets.token_urlsafe(32)
        with db_session() as connection:
            connection.execute(
                "INSERT INTO google_handoffs(token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                (
                    digest_token(ticket),
                    user["id"],
                    int(time.time()) + GOOGLE_HANDOFF_TTL_SECONDS,
                ),
            )
    except HTTPException as error:
        if error.status_code == status.HTTP_409_CONFLICT:
            return google_frontend_redirect("account_conflict", state)
        return google_frontend_redirect("authentication_failed", state)
    except sqlite3.IntegrityError:
        return google_frontend_redirect("account_conflict", state)
    except sqlite3.Error:
        logger.exception("Authentication database operation failed during Google sign in.")
        return google_frontend_redirect("temporarily_unavailable", state)
    return RedirectResponse(
        f"{frontend_url()}/#"
        + urllib.parse.urlencode(
            {
                "oauth_provider": "google",
                "oauth_ticket": ticket,
                "state": state,
            }
        ),
        status_code=303,
    )


@router.post("/google/exchange", response_model=AuthResponse)
async def google_handoff_exchange(request: GoogleHandoffRequest) -> AuthResponse:
    now = int(time.time())
    try:
        with db_session() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM google_handoffs WHERE expires_at <= ?",
                (now,),
            )
            handoff = connection.execute(
                "SELECT user_id FROM google_handoffs WHERE token_hash = ? AND expires_at > ?",
                (digest_token(request.ticket), now),
            ).fetchone()
            if not handoff:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Google authentication ticket is invalid or expired.",
                )
            connection.execute(
                "DELETE FROM google_handoffs WHERE token_hash = ?",
                (digest_token(request.ticket),),
            )
            user = connection.execute(
                """
                SELECT id, email, name, password_hash, role, avatar, created_at, login_method
                FROM users WHERE id = ?
                """,
                (handoff["user_id"],),
            ).fetchone()
            if not user:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Google account is no longer available.",
                )
        token = issue_session(user["id"], remember_me=request.remember_me)
    except sqlite3.Error:
        logger.exception("Authentication database operation failed during Google handoff.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google sign-in is temporarily unavailable. Please try again later.",
        ) from None
    return AuthResponse(
        success=True,
        token=token,
        user=profile(user),
        message=f"Signed in successfully with Google as {user['name']}.",
    )


def apple_client_secret(client_id: str, team_id: str, key_id: str, private_key: str) -> str:
    return jwt.encode(
        {
            "iss": team_id,
            "iat": int(time.time()),
            "exp": int(time.time()) + 300,
            "aud": "https://appleid.apple.com",
            "sub": client_id,
        },
        private_key,
        algorithm="ES256",
        headers={"kid": key_id},
    )


def verify_apple_id_token(id_token: str, client_id: str) -> dict:
    header = jwt.get_unverified_header(id_token)
    if header.get("alg") != "RS256" or not header.get("kid"):
        raise ValueError("Apple returned an invalid signing algorithm.")
    jwks = http_json("https://appleid.apple.com/auth/keys")
    key_data = next(
        (item for item in jwks.get("keys", []) if item.get("kid") == header["kid"]),
        None,
    )
    if not key_data:
        raise ValueError("Apple signing key was not found.")
    public_key = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(key_data))
    claims = jwt.decode(
        id_token,
        public_key,
        algorithms=["RS256"],
        audience=client_id,
        issuer="https://appleid.apple.com",
        options={"require": ["exp", "iat", "iss", "aud", "sub"]},
    )
    if not claims.get("sub") or not claims.get("email"):
        raise ValueError("Apple did not return a verified identity.")
    if str(claims.get("email_verified", "")).lower() != "true":
        raise ValueError("Apple email address is not verified.")
    return claims


@router.get("/apple/url", response_model=OAuthUrlResponse)
async def apple_auth_url(state: str = Query(min_length=32, max_length=256)) -> OAuthUrlResponse:
    client_id, team_id, key_id, private_key = apple_configuration()
    required = [
        "APPLE_CLIENT_ID",
        "APPLE_TEAM_ID",
        "APPLE_KEY_ID",
        "APPLE_PRIVATE_KEY",
        "APPLE_REDIRECT_URI",
    ]
    if (
        not all((client_id, team_id, key_id, private_key))
        or "your_" in client_id
        or not apple_redirect_uri_is_valid()
    ):
        return OAuthUrlResponse(
            configured=False,
            message="Sign in with Apple is not fully configured on the server.",
            required_env_vars=required,
            redirect_uri=apple_redirect_uri(),
        )
    params = {
        "client_id": client_id,
        "redirect_uri": apple_redirect_uri(),
        "response_type": "code",
        "response_mode": "form_post",
        "scope": "name email",
        "state": state,
    }
    return OAuthUrlResponse(
        configured=True,
        auth_url="https://appleid.apple.com/auth/authorize?"
        + urllib.parse.urlencode(params),
        client_id=client_id,
        message="Apple authorization URL generated successfully.",
        required_env_vars=required,
        redirect_uri=apple_redirect_uri(),
    )


def frontend_oauth_redirect(**params: str) -> RedirectResponse:
    target = f"{frontend_url()}/?" + urllib.parse.urlencode(params)
    return RedirectResponse(target, status_code=303)


@router.post("/apple/callback")
async def apple_auth_callback(
    code: Optional[str] = Form(default=None),
    id_token: Optional[str] = Form(default=None),
    state: Optional[str] = Form(default=None),
    error: Optional[str] = Form(default=None),
) -> RedirectResponse:
    if error:
        return frontend_oauth_redirect(
            oauth_provider="apple",
            oauth_error="Apple sign-in was not completed.",
            state=state or "",
        )
    if not code or not state:
        return frontend_oauth_redirect(
            oauth_provider="apple",
            oauth_error="Apple returned an incomplete authentication response.",
            state=state or "",
        )
    client_id, team_id, key_id, private_key = apple_configuration()
    if not all((client_id, team_id, key_id, private_key)) or not apple_redirect_uri_is_valid():
        return frontend_oauth_redirect(
            oauth_provider="apple",
            oauth_error="Sign in with Apple is not configured on the server.",
            state=state,
        )
    try:
        form_data = urllib.parse.urlencode(
            {
                "client_id": client_id,
                "client_secret": apple_client_secret(client_id, team_id, key_id, private_key),
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": apple_redirect_uri(),
            }
        ).encode("utf-8")
        token_data = http_json(
            "https://appleid.apple.com/auth/token",
            data=form_data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        verified_token = token_data.get("id_token") or id_token
        if not verified_token:
            raise ValueError("Apple did not return an identity token.")
        claims = verify_apple_id_token(verified_token, client_id)
        email = normalize_email(claims["email"])
        user = create_oauth_user(email, email.split("@", 1)[0])
        ticket = secrets.token_urlsafe(32)
        with db_session() as connection:
            connection.execute(
                "INSERT INTO apple_handoffs(token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                (
                    digest_token(ticket),
                    user["id"],
                    int(time.time()) + APPLE_HANDOFF_TTL_SECONDS,
                ),
            )
    except (RuntimeError, ValueError, sqlite3.IntegrityError, jwt.PyJWTError):
        logger.warning("Apple OAuth authentication failed.")
        return frontend_oauth_redirect(
            oauth_provider="apple",
            oauth_error="Apple authentication could not be verified.",
            state=state,
        )
    fragment = urllib.parse.urlencode(
        {"oauth_provider": "apple", "oauth_ticket": ticket, "state": state}
    )
    return RedirectResponse(f"{frontend_url()}/#{fragment}", status_code=303)


@router.post("/apple/exchange", response_model=AuthResponse)
async def apple_handoff_exchange(request: AppleHandoffRequest) -> AuthResponse:
    now = int(time.time())
    with db_session() as connection:
        connection.execute("BEGIN IMMEDIATE")
        handoff = connection.execute(
            "SELECT user_id FROM apple_handoffs WHERE token_hash = ? AND expires_at > ?",
            (digest_token(request.ticket), now),
        ).fetchone()
        if not handoff:
            raise HTTPException(status_code=401, detail="Apple authentication ticket is invalid or expired.")
        connection.execute(
            "DELETE FROM apple_handoffs WHERE token_hash = ?",
            (digest_token(request.ticket),),
        )
        user = connection.execute(
            "SELECT id, email, name, password_hash, role, avatar, created_at, login_method FROM users WHERE id = ?",
            (handoff["user_id"],),
        ).fetchone()
        if not user:
            raise HTTPException(status_code=401, detail="Apple account is no longer available.")
        if request.expected_role and user["role"] != request.expected_role:
            raise HTTPException(
                status_code=403,
                detail=f"This account is not registered for {request.expected_role.capitalize()} Login.",
            )
    return AuthResponse(
        success=True,
        token=issue_session(user["id"], remember_me=True),
        user=profile(user),
        message=f"Signed in successfully with Apple as {user['name']}.",
    )


def get_user_from_raw_token(token: str) -> Optional[sqlite3.Row]:
    if not token or not token.strip():
        return None
    cleaned = token.strip()
    if cleaned.lower().startswith("bearer "):
        cleaned = cleaned[7:].strip()
    try:
        with db_session() as connection:
            return connection.execute(
                """
                SELECT users.id, users.email, users.name, users.password_hash, users.role, users.avatar,
                       users.created_at, users.login_method
                FROM sessions JOIN users ON users.id = sessions.user_id
                WHERE sessions.token_hash = ? AND sessions.expires_at > ?
                """,
                (digest_token(cleaned), int(time.time())),
            ).fetchone()
    except Exception:
        return None


def generate_report_pdf(report: sqlite3.Row) -> bytes:
    import io
    from reportlab.lib.pagesizes import letter
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib import colors

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=letter, rightMargin=36, leftMargin=36, topMargin=36, bottomMargin=36)
    styles = getSampleStyleSheet()
    
    title_style = ParagraphStyle(
        "ReportTitle",
        parent=styles["Heading1"],
        fontSize=16,
        leading=20,
        textColor=colors.HexColor("#1E3A8A"),
        spaceAfter=4,
    )
    normal_style = ParagraphStyle(
        "ReportNormal",
        parent=styles["Normal"],
        fontSize=9,
        leading=12,
        textColor=colors.HexColor("#334155"),
    )
    bold_style = ParagraphStyle(
        "ReportBold",
        parent=styles["Normal"],
        fontSize=9,
        leading=12,
        fontName="Helvetica-Bold",
        textColor=colors.HexColor("#1E293B"),
    )

    elements = []
    elements.append(Paragraph(f"MediGuide AI &mdash; Official Clinical Laboratory Record", title_style))
    elements.append(Paragraph(f"<b>Report File:</b> {report['filename']} &nbsp;|&nbsp; <b>Category:</b> {report['report_type']} &nbsp;|&nbsp; <b>Analyzed:</b> {report['analyzed_at']}", normal_style))
    elements.append(Spacer(1, 10))

    summary = json.loads(report["summary_json"] or "{}")
    test_results = json.loads(report["test_results_json"] or "[]")
    
    if summary.get("overview_en"):
        elements.append(Paragraph("<b>Clinical Overview:</b>", bold_style))
        elements.append(Paragraph(summary["overview_en"], normal_style))
        elements.append(Spacer(1, 10))

    if test_results:
        table_data = [
            [
                Paragraph("<b>Test Parameter</b>", bold_style),
                Paragraph("<b>Observed Value</b>", bold_style),
                Paragraph("<b>Unit</b>", bold_style),
                Paragraph("<b>Reference Range</b>", bold_style),
                Paragraph("<b>Status</b>", bold_style),
            ]
        ]
        for t in test_results:
            status_text = str(t.get("status", "normal")).upper()
            status_color = colors.HexColor("#15803D") if status_text == "NORMAL" else colors.HexColor("#B91C1C")
            p_status = Paragraph(f"<font color='{status_color}'><b>{status_text}</b></font>", normal_style)
            table_data.append([
                Paragraph(str(t.get("test_name", "")), normal_style),
                Paragraph(str(t.get("value", "")), bold_style),
                Paragraph(str(t.get("unit", "")), normal_style),
                Paragraph(str(t.get("reference_range", "N/A")), normal_style),
                p_status,
            ])
        t_style = TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F1F5F9")),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ])
        table = Table(table_data, colWidths=[180, 80, 70, 120, 80])
        table.setStyle(t_style)
        elements.append(table)
        elements.append(Spacer(1, 10))

    elements.append(Paragraph("<font size='8' color='#64748B'>Educational summary generated by MediGuide AI. For personal medical evaluation, consult a licensed healthcare professional.</font>", normal_style))

    doc.build(elements)
    buffer.seek(0)
    return buffer.getvalue()
