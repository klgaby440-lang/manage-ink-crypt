import os
import hashlib
import base64
import gzip
import json
import re
import secrets
import uuid
import urllib.error
import urllib.request
from http.cookies import SimpleCookie
from urllib.parse import urlsplit
from datetime import datetime, timedelta, timezone
from typing import List, Optional
from fastapi import FastAPI, Depends, HTTPException, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from threading import Thread
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, Column, Integer, String, Float, DateTime, ForeignKey, UniqueConstraint, Index, Text, text, inspect
from sqlalchemy.orm import declarative_base, sessionmaker, Session, relationship
from passlib.context import CryptContext
from jose import JWTError, jwt

# ==========================================
# ⚙️ CONFIGURATION ET BASE DE DONNÉES POSTGRESQL
# ==========================================

# Variables d'environnement pour Render/Supabase
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://postgres:password@localhost:5432/manageink_db")

# Correctif pour la compatibilité URI avec SQLAlchemy (postgres:// -> postgresql://)
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

engine_options = {"pool_pre_ping": True}
if DATABASE_URL.startswith("postgresql"):
    engine_options.update({
        "pool_size": 5,
        "max_overflow": 10,
        "connect_args": {"connect_timeout": 5}
    })
engine = create_engine(DATABASE_URL, **engine_options)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

# Configuration Sécurité JWT & Hachage
SECRET_KEY = os.getenv("SECRET_KEY", "crypt_enterprise_ultra_secure_secret_key_2026")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24  # 24 heures

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# ==========================================
# 🗄️ MODÈLES DE DONNÉES (SQLALCHEMY)
# ==========================================

class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)
    username = Column(String, unique=True, index=True, nullable=False)
    password_hash = Column(String, nullable=False)
    role = Column(String, default="local")  # "admin" ou "local"
    created_at = Column(DateTime, default=datetime.utcnow)

class Product(Base):
    __tablename__ = "products"
    id = Column(Integer, primary_key=True, index=True)
    nom = Column(String, index=True, nullable=False)
    quantite = Column(Integer, default=0)
    p_a_u = Column(Float, nullable=False)  # Prix d'Achat Unitaire
    p_v_u = Column(Float, nullable=False)  # Prix de Vente Unitaire
    seuil_critique = Column(Integer, default=5)
    code_barre = Column(String, unique=True, index=True, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

class Sale(Base):
    __tablename__ = "sales"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    total_amount = Column(Float, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    
    items = relationship("SaleItem", back_populates="sale")

class SaleItem(Base):
    __tablename__ = "sale_items"
    id = Column(Integer, primary_key=True, index=True)
    sale_id = Column(Integer, ForeignKey("sales.id"))
    product_id = Column(Integer, ForeignKey("products.id"))
    quantite = Column(Integer, nullable=False)
    prix_unitaire = Column(Float, nullable=False)
    subtotal = Column(Float, nullable=False)

    sale = relationship("Sale", back_populates="items")
    product = relationship("Product")


# --- Identité CRYPT et gestion des boutiques ---
class ManageInkStore(Base):
    __tablename__ = "manageink_stores"
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    owner_crypt_id = Column(String(68), nullable=False, index=True)
    name = Column(String(120), nullable=False)
    phone = Column(String(32), nullable=True)
    address = Column(String(240), nullable=True)
    currency = Column(String(3), nullable=False, default="CDF")
    is_active = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime, default=datetime.utcnow)

class ManageInkStoreMember(Base):
    __tablename__ = "manageink_store_members"
    __table_args__ = (UniqueConstraint("store_id", "crypt_id", name="uq_manageink_store_crypt_member"),)
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    store_id = Column(String(36), ForeignKey("manageink_stores.id", ondelete="CASCADE"), nullable=False, index=True)
    crypt_id = Column(String(68), nullable=False, index=True)
    email = Column(String(320), nullable=False)
    full_name = Column(String(120), nullable=False)
    role = Column(String(32), nullable=False, default="cashier")
    status = Column(String(20), nullable=False, default="active")
    joined_at = Column(DateTime, default=datetime.utcnow)

class ManageInkStoreMessage(Base):
    __tablename__ = "manageink_store_messages"
    __table_args__ = (
        Index("ix_manageink_store_messages_store_id_id", "store_id", "id"),
        Index("ix_manageink_store_messages_recipient_id", "store_id", "recipient_crypt_id", "id"),
    )
    id = Column(Integer, primary_key=True, autoincrement=True)
    store_id = Column(String(36), ForeignKey("manageink_stores.id", ondelete="CASCADE"), nullable=False)
    sender_crypt_id = Column(String(68), nullable=False)
    sender_name = Column(String(120), nullable=False)
    sender_role = Column(String(32), nullable=False)
    recipient_crypt_id = Column(String(68), nullable=True)
    body_encrypted = Column(Text, nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class CryptDVRequest(Base):
    __tablename__ = "crypt_dv_requests"
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    request_code = Column(String(12), nullable=False, unique=True, index=True)
    contact_name = Column(String(120), nullable=False)
    company = Column(String(120), nullable=False)
    email = Column(String(320), nullable=False, index=True)
    phone = Column(String(40), nullable=True)
    project_kind = Column(String(80), nullable=False)
    purpose = Column(Text, nullable=False)
    features_json = Column(Text, nullable=False, default="[]")
    details = Column(Text, nullable=True)
    deadline = Column(String(20), nullable=True)
    budget = Column(String(80), nullable=True)
    sketch = Column(Text, nullable=True)
    status = Column(String(24), nullable=False, default="recue")
    notification_status = Column(String(24), nullable=False, default="pending")
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class ManageInkInvitation(Base):
    __tablename__ = "manageink_invitations"
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    store_id = Column(String(36), ForeignKey("manageink_stores.id", ondelete="CASCADE"), nullable=False, index=True)
    email = Column(String(320), nullable=False, index=True)
    role = Column(String(32), nullable=False)
    token_hash = Column(String(64), nullable=False, unique=True, index=True)
    expires_at = Column(DateTime, nullable=False)
    accepted_at = Column(DateTime, nullable=True)
    created_by_crypt_id = Column(String(68), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

class ManageInkWorkspace(Base):
    __tablename__ = "manageink_workspaces"
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    owner_crypt_id = Column(String(68), nullable=False, index=True)
    name = Column(String(100), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

class ManageInkWorkspaceStore(Base):
    __tablename__ = "manageink_workspace_stores"
    __table_args__ = (UniqueConstraint("workspace_id", "store_id", name="uq_manageink_workspace_store"),)
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    workspace_id = Column(String(36), ForeignKey("manageink_workspaces.id", ondelete="CASCADE"), nullable=False, index=True)
    store_id = Column(String(36), ForeignKey("manageink_stores.id", ondelete="CASCADE"), nullable=False, index=True)
    added_by_crypt_id = Column(String(68), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class ManageInkSchemaMigration(Base):
    __tablename__ = "manageink_schema_migrations"
    version = Column(Integer, primary_key=True)
    description = Column(String(200), nullable=False)
    applied_at = Column(DateTime, nullable=False, default=datetime.utcnow)


CURRENT_SCHEMA_VERSION = 10


# Initialisation des tables PostgreSQL
def initialize_database():
    Base.metadata.create_all(bind=engine)
    required_tables = {
        "manageink_stores", "manageink_store_members", "manageink_workspaces",
        "manageink_workspace_stores", "manageink_invitations", "manageink_store_messages",
        "manageink_sync_states", "manageink_sync_devices", "manageink_sync_events",
        "manageink_stock_leases", "manageink_sync_backups", "manageink_schema_migrations", "crypt_dv_requests"
    }
    missing = sorted(required_tables - set(inspect(engine).get_table_names()))
    if missing:
        raise RuntimeError("Tables PostgreSQL manquantes : " + ", ".join(missing))
    device_columns = {column["name"] for column in inspect(engine).get_columns("manageink_sync_devices")}
    if "approved_at" not in device_columns:
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE manageink_sync_devices ADD COLUMN approved_at TIMESTAMP NULL"))
            connection.execute(text(
                "UPDATE manageink_sync_devices SET approved_at = COALESCE(last_seen_at, created_at) "
                "WHERE revoked_at IS NULL AND approved_at IS NULL"
            ))
        print("ManageInk : approbation des appareils migrée · appareils existants conservés.", flush=True)
    message_columns = {column["name"] for column in inspect(engine).get_columns("manageink_store_messages")}
    if "recipient_crypt_id" not in message_columns:
        with engine.begin() as connection:
            connection.execute(text(
                "ALTER TABLE manageink_store_messages ADD COLUMN recipient_crypt_id VARCHAR(68) NULL"
            ))
        print("ManageInk : colonne des destinataires privés ajoutée · messages existants conservés.", flush=True)
    with engine.begin() as connection:
        connection.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_manageink_store_messages_recipient_id "
            "ON manageink_store_messages (store_id, recipient_crypt_id, id)"
        ))
    db = SessionLocal()
    try:
        marker = db.query(ManageInkSchemaMigration).filter_by(version=CURRENT_SCHEMA_VERSION).first()
        if not marker:
            db.add(ManageInkSchemaMigration(
                version=CURRENT_SCHEMA_VERSION,
                description="CRYPT SSO, messagerie employé, approbation appareils et demandes CRYPT Design and Vision"
            ))
            db.commit()
        print(f"ManageInk : schéma PostgreSQL vérifié · migration {CURRENT_SCHEMA_VERSION} enregistrée.", flush=True)
    finally:
        db.close()

# ==========================================
# 🔒 SCHÉMAS PYDANTIC & DEPENDANCIES
# ==========================================

class UserCreate(BaseModel):
    username: str
    password: str
    role: Optional[str] = "local"

class UserLogin(BaseModel):
    username: str
    password: str

class ProductCreate(BaseModel):
    nom: str
    quantite: int
    p_a_u: float
    p_v_u: float
    seuil_critique: int
    code_barre: Optional[str] = None

class ProductResponse(BaseModel):
    id: int
    nom: str
    quantite: int
    p_v_u: float
    seuil_critique: int
    
    class Config:
        from_attributes = True

class CartItemSchema(BaseModel):
    product_id: int
    quantite: int

class SaleCreate(BaseModel):
    items: List[CartItemSchema]

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

# Utilitaire de Hachage
def hash_password(password: str) -> str:
    return pwd_context.hash(password)

def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)

def create_access_token(data: dict):
    to_encode = data.copy()
    expire = datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)

# ==========================================
# 🚀 API FASTAPI & ENDPOINTS MANAGEINK
# ==========================================

MANAGEINK_PUBLIC_URL = os.getenv("MANAGEINK_PUBLIC_URL", "https://manageink.onrender.com").rstrip("/")
# Frontend Vercel et URL directe du backend Render. Garder ces origines
# autorisées même si la variable d'environnement n'est pas renseignée.
MANAGEINK_PRODUCTION_ORIGINS = {
    MANAGEINK_PUBLIC_URL,
    "https://manage-ink-crypt.vercel.app",
    "https://crypt-dv.vercel.app",
}
CHATINK_ALLOWED_ORIGINS = {
    item.strip().rstrip("/")
    for item in os.getenv("CHATINK_ALLOWED_ORIGINS", "").split(",")
    if item.strip()
}
MANAGEINK_ALLOWED_ORIGINS = MANAGEINK_PRODUCTION_ORIGINS | CHATINK_ALLOWED_ORIGINS | {
    item.strip().rstrip("/")
    for item in os.getenv("MANAGEINK_ALLOWED_ORIGINS", "").split(",")
    if item.strip()
}
LLINK_SERVER_URL = os.getenv("LLINK_SERVER_URL", "https://llink-usz9.onrender.com").strip().rstrip("/")
MANAGEINK_LLINK_SSO_SECRET = os.getenv("MANAGEINK_LLINK_SSO_SECRET", "").strip()
CRYPT_DV_INTERNAL_TOKEN = os.getenv("CRYPT_DV_INTERNAL_TOKEN", "").strip()

app = FastAPI(
    title="ManageInk API Core",
    description="CRYPT Enterprise Production Engine with PostgreSQL",
    version="3.0.0"
)


@app.on_event("startup")
def start_database_initialization():
    # Les tables des espaces doivent exister avant que l'API accepte les sessions.
    initialize_database()


app.add_middleware(
    CORSMiddleware,
    allow_origins=sorted(MANAGEINK_ALLOWED_ORIGINS),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-ManageInk-CSRF"],
)


LEGACY_UNSCOPED_PATHS = {
    "/api/auth/register", "/api/auth/login", "/api/stock", "/api/stock/add",
    "/api/sales/checkout", "/api/dashboard/stats", "/api/llink/query"
}


def _is_legacy_unscoped_path(path: str) -> bool:
    return path in LEGACY_UNSCOPED_PATHS or path.startswith("/api/stock/")


@app.middleware("http")
async def manageink_security_middleware(request: Request, call_next):
    if _is_legacy_unscoped_path(request.url.path):
        return Response(
            content=json.dumps({"detail": "Cette API globale est désactivée. Utilisez une boutique authentifiée CRYPT."}),
            status_code=410,
            media_type="application/json"
        )
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if request.url.scheme == "https":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


# --- AUTHENTIFICATION ---

@app.post("/api/auth/register", status_code=201)
def register(user: UserCreate, db: Session = Depends(get_db)):
    """Création d'un compte utilisateur (Admin / Vendeur)"""
    existing_user = db.query(User).filter(User.username == user.username).first()
    if existing_user:
        raise HTTPException(status_code=400, detail="Nom d'utilisateur déjà pris.")
    
    new_user = User(
        username=user.username,
        password_hash=hash_password(user.password),
        role=user.role
    )
    db.add(new_user)
    db.commit()
    return {"message": f"Utilisateur {user.username} créé avec succès en tant que {user.role}."}

@app.post("/api/auth/login")
def login(user: UserLogin, db: Session = Depends(get_db)):
    """Authentification et émission du Token JWT"""
    db_user = db.query(User).filter(User.username == user.username).first()
    if not db_user or not verify_password(user.password, db_user.password_hash):
        raise HTTPException(status_code=401, detail="Identifiants incorrects.")
    
    token = create_access_token({"sub": db_user.username, "role": db_user.role, "user_id": db_user.id})
    return {
        "access_token": token,
        "token_type": "bearer",
        "username": db_user.username,
        "role": db_user.role
    }


# --- Authentification centralisée CRYPT ---
CRYPT_API_URL = os.getenv("CRYPT_API_URL", "https://crypt-entreprise.onrender.com").rstrip("/")
CRYPT_COOKIE_NAME = "crypt_session"
MANAGEINK_COOKIE_NAME = "manageink_session"
MANAGEINK_CSRF_COOKIE = "manageink_csrf"
MANAGEINK_CSRF_HEADER = "x-manageink-csrf"
MANAGEINK_SESSION_MAX_AGE = 60 * 60 * 24 * 30
def _validate_request_origin(request: Request, require_csrf: bool = False):
    origin = request.headers.get("origin", "").rstrip("/")
    referer = request.headers.get("referer", "")
    if not origin and referer:
        parsed = urlsplit(referer)
        origin = f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
    if origin and origin not in MANAGEINK_ALLOWED_ORIGINS:
        raise HTTPException(status_code=403, detail="Origine de requête non autorisée.")
    if require_csrf:
        cookie_token = request.cookies.get(MANAGEINK_CSRF_COOKIE, "")
        header_token = request.headers.get(MANAGEINK_CSRF_HEADER, "")
        if not cookie_token or not header_token or not secrets.compare_digest(cookie_token, header_token):
            raise HTTPException(status_code=403, detail="Jeton CSRF invalide ou manquant.")

class CryptRegister(BaseModel):
    full_name: str
    email: str
    phone: str
    password: str
    country: str = "RDC"
    preferred_currency: str = "CDF"

class CryptLogin(BaseModel):
    identifier: str
    password: str

class CryptVerify(BaseModel):
    email: str
    code: str

class StoreCreate(BaseModel):
    name: str
    phone: Optional[str] = None
    address: Optional[str] = None
    currency: str = "CDF"

class StoreInvite(BaseModel):
    email: str
    role: str = "cashier"

class StoreMemberRoleUpdate(BaseModel):
    role: str


class StoreMemberStatusUpdate(BaseModel):
    status: str

class StoreMessageCreate(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    recipient_crypt_id: Optional[str] = Field(default=None, max_length=68)

class WorkspaceCreate(BaseModel):
    name: str = Field(min_length=2, max_length=100)

class WorkspaceStoreJoin(BaseModel):
    store_id: str = Field(min_length=8, max_length=64)


class CryptDVRequestCreate(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    company: str = Field(min_length=2, max_length=120)
    email: str = Field(min_length=5, max_length=320)
    phone: Optional[str] = Field(default=None, max_length=40)
    kind: str = Field(min_length=2, max_length=80)
    purpose: str = Field(min_length=5, max_length=1000)
    features: List[str] = Field(default_factory=list, max_length=20)
    details: Optional[str] = Field(default=None, max_length=3000)
    deadline: Optional[str] = Field(default=None, max_length=20)
    budget: Optional[str] = Field(default=None, max_length=80)
    sketch: Optional[str] = Field(default=None, max_length=2_000_000)


class LlinkChatTurn(BaseModel):
    role: str = Field(min_length=1, max_length=16)
    text: str = Field(min_length=1, max_length=12000)


class LlinkChatRequest(BaseModel):
    store_id: str = Field(min_length=8, max_length=64)
    message: str = Field(min_length=1, max_length=4000)
    context: str = Field(default="", max_length=20000)
    history: List[LlinkChatTurn] = Field(default_factory=list, max_length=12)

def crypt_request(path: str, payload: dict = None, token: str = None):
    if not CRYPT_API_URL.startswith("https://"):
        raise HTTPException(status_code=503, detail="CRYPT_API_URL doit utiliser HTTPS.")
    body = json.dumps(payload).encode() if payload is not None else None
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Cookie"] = f"{CRYPT_COOKIE_NAME}={token}"
    req = urllib.request.Request(
        CRYPT_API_URL + path, data=body, headers=headers,
        method="POST" if body is not None else "GET"
    )
    try:
        with urllib.request.urlopen(req, timeout=18) as response:
            raw = response.read()
            response_headers = response.headers
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode()).get("detail", "Demande refusée par CRYPT.")
        except Exception:
            detail = "Réponse invalide du serveur CRYPT."
        raise HTTPException(status_code=exc.code, detail=detail) from None
    except Exception:
        raise HTTPException(status_code=503, detail="Serveur CRYPT momentanément inaccessible.") from None
    try:
        return json.loads(raw.decode() or "{}"), response_headers
    except Exception:
        raise HTTPException(status_code=502, detail="Réponse illisible du serveur CRYPT.") from None

def current_crypt_identity(request: Request):
    token = request.cookies.get(MANAGEINK_COOKIE_NAME, "")
    if not token:
        raise HTTPException(status_code=401, detail="Connexion CRYPT requise.")
    _validate_request_origin(request, require_csrf=request.method not in ("GET", "HEAD", "OPTIONS"))
    data, _ = crypt_request("/api/v1/me", token=token)
    account = data.get("account")
    if not isinstance(account, dict) or not account.get("crypt_id"):
        raise HTTPException(status_code=502, detail="Identité CRYPT invalide.")
    return account


@app.post("/api/llink/chat")
def manageink_llink_chat(
    payload: LlinkChatRequest,
    identity: dict = Depends(current_crypt_identity),
    db: Session = Depends(get_db),
):
    """Relaye une demande ManageInk vers le vrai moteur Llink après contrôle boutique/employé."""
    if len(MANAGEINK_LLINK_SSO_SECRET) < 32:
        raise HTTPException(status_code=503, detail="La connexion sécurisée à Llink n'est pas configurée.")
    if not LLINK_SERVER_URL.startswith("https://"):
        raise HTTPException(status_code=503, detail="L'URL du serveur Llink doit utiliser HTTPS.")

    store = db.query(ManageInkStore).filter_by(id=payload.store_id, is_active=1).first()
    if not store:
        raise HTTPException(status_code=404, detail="Boutique introuvable ou inactive.")
    member = db.query(ManageInkStoreMember).filter_by(
        store_id=store.id, crypt_id=identity["crypt_id"], status="active"
    ).first()
    allowed_roles = {"owner", "admin", "manager_stock", "cashier"}
    if not member or member.role not in allowed_roles:
        raise HTTPException(status_code=403, detail="Tu n'as pas accès à l'assistant de cette boutique.")

    crypt_id = str(identity["crypt_id"]).strip().upper()
    now_epoch = int(datetime.now(timezone.utc).timestamp())
    uid = "manageink_" + crypt_id.lower()
    sso_claims = {
        "iss": "manageink-api", "aud": "llink-api", "sub": crypt_id,
        "uid": uid, "crypt_id": crypt_id, "store_id": store.id,
        "role": member.role, "scope": "llink:chat",
        "iat": now_epoch, "nbf": now_epoch, "exp": now_epoch + 180,
        "jti": secrets.token_urlsafe(24),
    }
    sso_token = jwt.encode(sso_claims, MANAGEINK_LLINK_SSO_SECRET, algorithm="HS256")
    history = [
        {"role": turn.role, "text": turn.text}
        for turn in payload.history[-12:]
        if turn.role in {"user", "assistant"} and turn.text.strip()
    ]
    upstream_payload = {
        "message": payload.message.strip(), "history": history,
        "model": "gemini-3.5-flash-lite", "level": "velora", "effort": "normal",
        "application_instructions": (
            "Tu es l'assistant IA intégré à ManageInk, un outil de gestion commerciale. "
            "Aide l'employé à comprendre les chiffres, surveiller les stocks et interpréter les ventes, "
            "achats et dettes. Réponds dans la langue de la question. "
            "N'invente jamais de données et ne demande ni ne révèle de données personnelles de clients."
        ),
        "context": payload.context, "mode": "chat", "source": "manageink",
        "data_collection_consent": False,
    }
    upstream_request = urllib.request.Request(
        LLINK_SERVER_URL + "/api/chat",
        data=json.dumps(upstream_payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + sso_token,
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(upstream_request, timeout=75) as upstream:
            reply = upstream.read(1_000_000).decode("utf-8", errors="replace").strip()
    except urllib.error.HTTPError as exc:
        try:
            upstream_error = json.loads(exc.read(16000).decode("utf-8", errors="replace"))
            detail = str(upstream_error.get("detail") or "La requête Llink a été refusée.")
        except Exception:
            detail = "Le serveur Llink a refusé la requête."
        if exc.code in {401, 402, 403, 422, 429, 503}:
            raise HTTPException(status_code=exc.code, detail=detail) from None
        raise HTTPException(status_code=502, detail=detail) from None
    except (urllib.error.URLError, TimeoutError):
        raise HTTPException(status_code=503, detail="Le serveur Llink est momentanément inaccessible.") from None
    except Exception:
        raise HTTPException(status_code=502, detail="La réponse du serveur Llink est illisible.") from None

    if not reply:
        raise HTTPException(status_code=502, detail="Llink n'a retourné aucune réponse.")
    return {"reply": reply, "model": "VELORA", "provider": "Llink"}




def _active_store_member(store_id: str, identity: dict, db: Session):
    store = db.query(ManageInkStore).filter_by(id=store_id, is_active=1).first()
    if not store:
        raise HTTPException(status_code=404, detail="Boutique introuvable ou inactive.")
    member = db.query(ManageInkStoreMember).filter_by(
        store_id=store_id, crypt_id=identity["crypt_id"], status="active"
    ).first()
    if not member:
        raise HTTPException(status_code=403, detail="Tu n'es pas membre actif de cette boutique.")
    return store, member


@app.get("/api/stores/{store_id}/staff")
def list_store_staff(
    store_id: str,
    identity: dict = Depends(current_crypt_identity),
    db: Session = Depends(get_db),
):
    _active_store_member(store_id, identity, db)
    rows = db.query(ManageInkStoreMember).filter_by(
        store_id=store_id, status="active"
    ).order_by(ManageInkStoreMember.full_name.asc()).all()
    return {"staff": [{
        "crypt_id": row.crypt_id,
        "full_name": row.full_name or row.email or "Employé",
        "role": row.role,
    } for row in rows if row.crypt_id != identity["crypt_id"]]}


@app.get("/api/stores/{store_id}/messages")
def list_store_messages(
    store_id: str,
    after_id: int = 0,
    limit: int = 60,
    identity: dict = Depends(current_crypt_identity),
    db: Session = Depends(get_db),
):
    _active_store_member(store_id, identity, db)
    limit = max(1, min(int(limit), 100))
    crypt_id = identity["crypt_id"]
    query = db.query(ManageInkStoreMessage).filter(
        ManageInkStoreMessage.store_id == store_id
    ).filter(
        ManageInkStoreMessage.recipient_crypt_id.is_(None)
        | (ManageInkStoreMessage.sender_crypt_id == crypt_id)
        | (ManageInkStoreMessage.recipient_crypt_id == crypt_id)
    )
    if after_id > 0:
        rows = query.filter(ManageInkStoreMessage.id > after_id).order_by(
            ManageInkStoreMessage.id.asc()
        ).limit(limit).all()
    else:
        rows = list(reversed(query.order_by(
            ManageInkStoreMessage.id.desc()
        ).limit(limit).all()))

    from sync_api import _decrypt_text
    return {"messages": [{
        "id": row.id,
        "sender_crypt_id": row.sender_crypt_id,
        "sender_name": row.sender_name,
        "sender_role": row.sender_role,
        "recipient_crypt_id": row.recipient_crypt_id,
        "text": _decrypt_text(row.body_encrypted),
        "created_at": row.created_at.isoformat() + "Z",
    } for row in rows]}


@app.post("/api/stores/{store_id}/messages", status_code=201)
def create_store_message(
    store_id: str,
    data: StoreMessageCreate,
    identity: dict = Depends(current_crypt_identity),
    db: Session = Depends(get_db),
):
    _, member = _active_store_member(store_id, identity, db)
    text_value = data.text.strip()
    if not text_value:
        raise HTTPException(status_code=422, detail="Le message ne peut pas être vide.")
    recipient_crypt_id = (data.recipient_crypt_id or "").strip() or None
    if recipient_crypt_id:
        if recipient_crypt_id == identity["crypt_id"]:
            raise HTTPException(status_code=422, detail="Choisissez un autre employé comme destinataire.")
        recipient = db.query(ManageInkStoreMember).filter_by(
            store_id=store_id,
            crypt_id=recipient_crypt_id,
            status="active",
        ).first()
        if not recipient:
            raise HTTPException(status_code=404, detail="Cet employé n'est pas un membre actif de cette boutique.")
    from sync_api import _encrypt_text
    row = ManageInkStoreMessage(
        store_id=store_id,
        sender_crypt_id=identity["crypt_id"],
        sender_name=member.full_name or member.email or "Employé",
        sender_role=member.role,
        recipient_crypt_id=recipient_crypt_id,
        body_encrypted=_encrypt_text(text_value),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {
        "message": {
            "id": row.id,
            "sender_crypt_id": row.sender_crypt_id,
            "sender_name": row.sender_name,
            "sender_role": row.sender_role,
            "recipient_crypt_id": row.recipient_crypt_id,
            "text": text_value,
            "created_at": row.created_at.isoformat() + "Z",
        }
    }

@app.post("/api/identity/register", status_code=201)
def crypt_register(data: CryptRegister, request: Request):
    _validate_request_origin(request)
    result, _ = crypt_request("/api/v1/auth/register", data.model_dump())
    return result

@app.post("/api/identity/verify-email")
def crypt_verify(data: CryptVerify, request: Request):
    _validate_request_origin(request)
    result, _ = crypt_request("/api/v1/auth/verify-email", data.model_dump())
    return result

@app.post("/api/identity/login")
def crypt_login(data: CryptLogin, response: Response, request: Request):
    _validate_request_origin(request)
    result, headers = crypt_request("/api/v1/auth/login", data.model_dump())
    cookies = SimpleCookie()
    cookies.load(headers.get("Set-Cookie", ""))
    morsel = cookies.get(CRYPT_COOKIE_NAME)
    if not morsel:
        raise HTTPException(status_code=502, detail="CRYPT n'a pas fourni de session.")
    csrf_token = secrets.token_urlsafe(32)
    # The ManageInk cookie must never outlive the CRYPT JWT it contains.
    try:
        upstream_max_age = int(morsel["max-age"] or 0)
    except (TypeError, ValueError):
        upstream_max_age = 0
    session_max_age = min(upstream_max_age, MANAGEINK_SESSION_MAX_AGE) if upstream_max_age > 0 else 0
    response.set_cookie(
        MANAGEINK_COOKIE_NAME, morsel.value, max_age=session_max_age,
        httponly=True, secure=True, samesite="lax", path="/"
    )
    response.set_cookie(
        MANAGEINK_CSRF_COOKIE, csrf_token, max_age=session_max_age,
        httponly=False, secure=True, samesite="lax", path="/"
    )
    return {"account": result.get("account"), "message": result.get("message", "Connexion réussie.")}

@app.post("/api/chatink/auth/login")
def chatink_crypt_login(data: CryptLogin, request: Request):
    """Échange des identifiants CRYPT vérifiés contre un ticket Llink à portée ChatInk."""
    _validate_request_origin(request)
    if len(MANAGEINK_LLINK_SSO_SECRET) < 32:
        raise HTTPException(status_code=503, detail="La connexion sécurisée ChatInk n'est pas configurée.")
    result, _ = crypt_request("/api/v1/auth/login", data.model_dump())
    account = result.get("account") or {}
    crypt_id = str(account.get("crypt_id") or "").strip().upper()
    email = str(account.get("email") or "").strip().lower()
    if not re.fullmatch(r"INK_[A-HJ-NP-Z2-9]{15}", crypt_id) or not email:
        raise HTTPException(status_code=502, detail="Le compte CRYPT retourné est incomplet.")
    now = int(datetime.now(timezone.utc).timestamp())
    claims = {
        "iss": "manageink-api", "aud": "llink-api",
        "sub": crypt_id, "uid": "chatink_" + crypt_id.lower(),
        "crypt_id": crypt_id, "email": email,
        "full_name": str(account.get("full_name") or account.get("name") or "").strip(),
        "auth_source": "crypt", "scope": "chatink",
        "iat": now, "nbf": now, "exp": now + 2592000,
        "jti": secrets.token_urlsafe(24),
    }
    return {
        "access_token": jwt.encode(claims, MANAGEINK_LLINK_SSO_SECRET, algorithm="HS256"),
        "token_type": "bearer",
        "expires_in": 2592000,
        "session_expires_at": now + 2592000,
        "user": {"uid": claims["uid"], "crypt_id": crypt_id, "email": email, "full_name": claims["full_name"]},
    }


@app.post("/api/identity/logout")
def crypt_logout(response: Response, request: Request):
    _validate_request_origin(request, require_csrf=bool(request.cookies.get(MANAGEINK_COOKIE_NAME)))
    response.delete_cookie(MANAGEINK_COOKIE_NAME, path="/", httponly=True, secure=True, samesite="lax")
    response.delete_cookie(MANAGEINK_CSRF_COOKIE, path="/", httponly=False, secure=True, samesite="lax")
    return {"ok": True}

def _workspace_owned_by(db: Session, workspace_id: str, crypt_id: str):
    workspace = db.query(ManageInkWorkspace).filter_by(
        id=workspace_id, owner_crypt_id=crypt_id
    ).first()
    if not workspace:
        raise HTTPException(status_code=404, detail="Espace de travail introuvable.")
    return workspace

@app.get("/api/identity/session")
def crypt_session(identity: dict = Depends(current_crypt_identity), db: Session = Depends(get_db)):
    crypt_id = identity["crypt_id"]
    workspaces = db.query(ManageInkWorkspace).filter_by(
        owner_crypt_id=crypt_id
    ).order_by(ManageInkWorkspace.created_at.asc()).all()

    # Migration douce : les boutiques créées avant l'arrivée des espaces sont
    # rattachées au premier espace, sans toucher aux données de la boutique.
    memberships = db.query(ManageInkStore, ManageInkStoreMember).join(
        ManageInkStoreMember, ManageInkStoreMember.store_id == ManageInkStore.id
    ).filter(
        ManageInkStoreMember.crypt_id == crypt_id,
        ManageInkStoreMember.status == "active",
        ManageInkStore.is_active == 1
    ).all()
    changed = False
    if memberships and not workspaces:
        default_workspace = ManageInkWorkspace(
            owner_crypt_id=crypt_id, name="Mon espace de travail"
        )
        db.add(default_workspace)
        db.flush()
        workspaces = [default_workspace]
        changed = True

    if workspaces:
        target_workspace = workspaces[0]
        for store, member in memberships:
            linked = db.query(ManageInkWorkspaceStore).filter_by(
                workspace_id=target_workspace.id, store_id=store.id
            ).first()
            if not linked:
                db.add(ManageInkWorkspaceStore(
                    workspace_id=target_workspace.id, store_id=store.id,
                    added_by_crypt_id=crypt_id
                ))
                changed = True
    if changed:
        db.commit()

    workspace_payload = []
    all_stores = []
    for workspace in workspaces:
        rows = db.query(ManageInkStore, ManageInkStoreMember).join(
            ManageInkWorkspaceStore,
            ManageInkWorkspaceStore.store_id == ManageInkStore.id
        ).join(
            ManageInkStoreMember,
            (ManageInkStoreMember.store_id == ManageInkStore.id) &
            (ManageInkStoreMember.crypt_id == crypt_id)
        ).filter(
            ManageInkWorkspaceStore.workspace_id == workspace.id,
            ManageInkStoreMember.status == "active",
            ManageInkStore.is_active == 1
        ).all()
        stores = [{
            "id": store.id, "name": store.name, "currency": store.currency,
            "role": member.role
        } for store, member in rows]
        all_stores.extend(stores)
        workspace_payload.append({
            "id": workspace.id, "name": workspace.name,
            "created_at": workspace.created_at.isoformat() if workspace.created_at else None,
            "stores": stores
        })
    return {"account": identity, "workspaces": workspace_payload, "stores": all_stores}

@app.post("/api/workspaces", status_code=201)
def create_manageink_workspace(
    data: WorkspaceCreate,
    identity: dict = Depends(current_crypt_identity),
    db: Session = Depends(get_db)
):
    name = data.name.strip()
    if len(name) < 2:
        raise HTTPException(status_code=422, detail="Le nom de l'espace est trop court.")
    workspace = ManageInkWorkspace(owner_crypt_id=identity["crypt_id"], name=name)
    db.add(workspace)
    db.commit()
    db.refresh(workspace)
    return {"workspace": {"id": workspace.id, "name": workspace.name, "stores": []}}

@app.post("/api/workspaces/{workspace_id}/stores", status_code=201)
def create_manageink_store_in_workspace(
    workspace_id: str,
    data: StoreCreate,
    identity: dict = Depends(current_crypt_identity),
    db: Session = Depends(get_db)
):
    workspace = _workspace_owned_by(db, workspace_id, identity["crypt_id"])
    name = data.name.strip()
    if len(name) < 2:
        raise HTTPException(status_code=422, detail="Le nom de la boutique est trop court.")
    currency = data.currency.strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise HTTPException(status_code=422, detail="Code devise invalide.")

    store = ManageInkStore(
        owner_crypt_id=identity["crypt_id"], name=name,
        phone=(data.phone or "").strip(), address=(data.address or "").strip(),
        currency=currency
    )
    db.add(store)
    db.flush()
    if not store.id:
        db.rollback()
        raise HTTPException(status_code=500, detail="Impossible de générer l'identifiant de la boutique.")

    # Le créateur initial devient l'administrateur de la boutique.
    db.add(ManageInkStoreMember(
        store_id=store.id, crypt_id=identity["crypt_id"],
        email=identity.get("email", ""), full_name=identity.get("full_name", ""),
        role="admin", status="active"
    ))
    db.add(ManageInkWorkspaceStore(
        workspace_id=workspace.id, store_id=store.id,
        added_by_crypt_id=identity["crypt_id"]
    ))
    db.commit()
    db.refresh(store)
    return {"store": {
        "id": store.id, "name": store.name, "currency": store.currency, "role": "admin"
    }}

@app.post("/api/workspaces/{workspace_id}/join", status_code=200)
def join_manageink_store(
    workspace_id: str,
    data: WorkspaceStoreJoin,
    identity: dict = Depends(current_crypt_identity),
    db: Session = Depends(get_db)
):
    workspace = _workspace_owned_by(db, workspace_id, identity["crypt_id"])
    try:
        store_id = str(uuid.UUID(data.store_id.strip()))
    except (ValueError, AttributeError):
        raise HTTPException(status_code=422, detail="Identifiant de boutique invalide.")
    store = db.query(ManageInkStore).filter_by(id=store_id, is_active=1).first()
    if not store:
        raise HTTPException(status_code=404, detail="Aucune boutique active ne correspond à cet identifiant.")

    member = db.query(ManageInkStoreMember).filter_by(
        store_id=store.id, crypt_id=identity["crypt_id"]
    ).first()
    if member and member.status == "left":
        if store.owner_crypt_id == identity["crypt_id"]:
            raise HTTPException(status_code=409, detail="Le propriétaire doit transférer la propriété avant de quitter la boutique.")
        member.status = "active"
        member.role = "cashier"
        member.email = identity.get("email", "")
        member.full_name = identity.get("full_name", "")
    elif member and member.status != "active":
        raise HTTPException(status_code=403, detail="Votre accès à cette boutique a été suspendu par un administrateur.")
    if not member:
        member = ManageInkStoreMember(
            store_id=store.id, crypt_id=identity["crypt_id"],
            email=identity.get("email", ""), full_name=identity.get("full_name", ""),
            role="cashier", status="active"
        )
        db.add(member)

    linked = db.query(ManageInkWorkspaceStore).filter_by(
        workspace_id=workspace.id, store_id=store.id
    ).first()
    if not linked:
        db.add(ManageInkWorkspaceStore(
            workspace_id=workspace.id, store_id=store.id,
            added_by_crypt_id=identity["crypt_id"]
        ))
    db.commit()
    return {"store": {
        "id": store.id, "name": store.name, "currency": store.currency,
        "role": member.role
    }, "message": "Boutique rattachée à votre espace de travail."}

# Ancienne route conservée pour compatibilité : toute nouvelle boutique doit
# désormais être créée depuis un espace de travail.
@app.post("/api/stores", status_code=410)
def legacy_create_store():
    raise HTTPException(
        status_code=410,
        detail="Créez d'abord un espace de travail, puis votre boutique depuis cet espace."
    )

@app.get("/api/stores/{store_id}/members")
def manageink_members(store_id: str, identity: dict = Depends(current_crypt_identity), db: Session = Depends(get_db)):
    actor = db.query(ManageInkStoreMember).filter_by(
        store_id=store_id, crypt_id=identity["crypt_id"], status="active"
    ).first()
    if not actor or actor.role not in ("owner", "admin"):
        raise HTTPException(status_code=403, detail="Accès réservé au propriétaire ou à un administrateur.")
    rows = db.query(ManageInkStoreMember).filter_by(store_id=store_id).order_by(
        ManageInkStoreMember.joined_at.asc()
    ).all()
    pending = db.query(ManageInkInvitation).filter(
        ManageInkInvitation.store_id == store_id,
        ManageInkInvitation.accepted_at.is_(None),
        ManageInkInvitation.expires_at > datetime.utcnow()
    ).order_by(ManageInkInvitation.created_at.desc()).all()
    return {
        "members": [{
            "crypt_id": row.crypt_id, "email": row.email,
            "full_name": row.full_name, "role": row.role,
            "status": row.status,
            "joined_at": row.joined_at.isoformat() if row.joined_at else None
        } for row in rows],
        "pending_invitations": [{
            "email": row.email, "role": row.role,
            "expires_at": row.expires_at.isoformat() if row.expires_at else None
        } for row in pending]
    }


@app.put("/api/stores/{store_id}/members/{crypt_id}")
def update_manageink_member_role(
    store_id: str,
    crypt_id: str,
    data: StoreMemberRoleUpdate,
    identity: dict = Depends(current_crypt_identity),
    db: Session = Depends(get_db)
):
    actor = db.query(ManageInkStoreMember).filter_by(
        store_id=store_id, crypt_id=identity["crypt_id"], status="active"
    ).first()
    if not actor or actor.role not in ("owner", "admin"):
        raise HTTPException(status_code=403, detail="Seul un administrateur peut modifier les rôles du personnel.")
    if crypt_id == identity["crypt_id"]:
        raise HTTPException(status_code=409, detail="Tu ne peux pas modifier ton propre rôle depuis cette page.")
    if data.role not in ("admin", "manager_stock", "cashier"):
        raise HTTPException(status_code=422, detail="Rôle invalide.")
    target = db.query(ManageInkStoreMember).filter_by(store_id=store_id, crypt_id=crypt_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="Membre introuvable.")
    if target.status != "active":
        raise HTTPException(status_code=409, detail="Ce membre est inactif. Réactive son accès avant de changer son rôle.")
    if target.role == "owner" and data.role != "admin":
        raise HTTPException(status_code=409, detail="Le rôle du propriétaire ne peut pas être abaissé ici.")
    if target.role in ("owner", "admin") and data.role not in ("owner", "admin"):
        admins = db.query(ManageInkStoreMember).filter(
            ManageInkStoreMember.store_id == store_id,
            ManageInkStoreMember.status == "active",
            ManageInkStoreMember.role.in_(("owner", "admin"))
        ).count()
        if admins <= 1:
            raise HTTPException(status_code=409, detail="La boutique doit conserver au moins un administrateur.")
    target.role = data.role
    db.commit()
    return {
        "ok": True, "crypt_id": target.crypt_id,
        "full_name": target.full_name, "role": target.role
    }


@app.post("/api/stores/{store_id}/invites", status_code=201)
def manageink_invite(store_id: str, data: StoreInvite, identity: dict = Depends(current_crypt_identity), db: Session = Depends(get_db)):
    member = db.query(ManageInkStoreMember).filter_by(
        store_id=store_id, crypt_id=identity["crypt_id"], status="active"
    ).first()
    if not member or member.role not in ("owner", "admin"):
        raise HTTPException(status_code=403, detail="Accès réservé au propriétaire ou à un administrateur.")
    if data.role not in ("admin", "manager_stock", "cashier"):
        raise HTTPException(status_code=422, detail="Rôle invalide.")
    code = secrets.token_urlsafe(32)
    invitation = ManageInkInvitation(
        store_id=store_id, email=data.email.strip().lower(), role=data.role,
        token_hash=hashlib.sha256(code.encode()).hexdigest(),
        expires_at=datetime.utcnow() + timedelta(days=7),
        created_by_crypt_id=identity["crypt_id"]
    )
    db.add(invitation)
    db.commit()
    return {"code": code, "email": invitation.email, "role": invitation.role, "expires_at": invitation.expires_at.isoformat()}

@app.post("/api/invitations/accept")
def accept_manageink_invite(code: str, identity: dict = Depends(current_crypt_identity), db: Session = Depends(get_db)):
    token_hash = hashlib.sha256(code.encode()).hexdigest()
    invitation = db.query(ManageInkInvitation).filter_by(token_hash=token_hash, accepted_at=None).first()
    if not invitation:
        raise HTTPException(status_code=404, detail="Invitation introuvable ou déjà utilisée.")
    if invitation.expires_at < datetime.utcnow():
        raise HTTPException(status_code=410, detail="Invitation expirée.")
    if invitation.email != identity.get("email", "").lower():
        raise HTTPException(status_code=403, detail="Connectez-vous avec l'adresse invitée.")
    existing = db.query(ManageInkStoreMember).filter_by(
        store_id=invitation.store_id, crypt_id=identity["crypt_id"]
    ).first()
    if existing:
        if existing.role == "owner":
            if invitation.role != "admin":
                raise HTTPException(status_code=409, detail="Le rôle propriétaire ne peut pas être remplacé par une invitation.")
        else:
            existing.status = "active"
            existing.role = invitation.role
    else:
        db.add(ManageInkStoreMember(
            store_id=invitation.store_id, crypt_id=identity["crypt_id"],
            email=identity["email"], full_name=identity["full_name"], role=invitation.role
        ))
    invitation.accepted_at = datetime.utcnow()
    db.commit()
    return {"message": "Invitation acceptée.", "role": existing.role if existing else invitation.role}


# Synchronisation hors ligne et contrôles des quotas multi-appareils.
import sync_api  # noqa: F401 (enregistre les routes et modèles avant create_all)




@app.post("/api/stores/{store_id}/leave")
def leave_manageink_store(
    store_id: str,
    identity: dict = Depends(current_crypt_identity),
    db: Session = Depends(get_db),
):
    """End this account's access to a shop without deleting shop or local device data."""
    member = db.query(ManageInkStoreMember).filter_by(
        store_id=store_id, crypt_id=identity["crypt_id"], status="active"
    ).first()
    if not member:
        raise HTTPException(status_code=404, detail="Vous n'êtes pas membre actif de cette boutique.")
    store = db.query(ManageInkStore).filter_by(id=store_id, is_active=1).first()
    if not store:
        raise HTTPException(status_code=404, detail="Boutique introuvable.")
    if store.owner_crypt_id == identity["crypt_id"] or member.role == "owner":
        raise HTTPException(status_code=409, detail="Le propriétaire ne peut pas quitter sa boutique. Transférez d'abord la propriété.")
    if member.role == "admin":
        remaining_admins = db.query(ManageInkStoreMember).filter(
            ManageInkStoreMember.store_id == store_id,
            ManageInkStoreMember.status == "active",
            ManageInkStoreMember.role.in_(("owner", "admin")),
            ManageInkStoreMember.crypt_id != identity["crypt_id"],
        ).count()
        if remaining_admins == 0:
            raise HTTPException(status_code=409, detail="Vous êtes le dernier administrateur actif. Attribuez d'abord le rôle administrateur à un autre membre.")

    # Membership status blocks all sync routes while the user has left.
    # Keep device IDs intact so a voluntary rejoin can resume on trusted devices;
    # administrative suspension and explicit device revocation still revoke them.
    member.status = "left"

    workspace_ids = [
        row.id for row in db.query(ManageInkWorkspace).filter_by(
            owner_crypt_id=identity["crypt_id"]
        ).all()
    ]
    if workspace_ids:
        links = db.query(ManageInkWorkspaceStore).filter(
            ManageInkWorkspaceStore.store_id == store_id,
            ManageInkWorkspaceStore.workspace_id.in_(workspace_ids),
        ).all()
        for link in links:
            db.delete(link)

    db.commit()
    return {
        "ok": True,
        "status": "left",
        "message": "Vous avez quitté la boutique. Les données de la boutique et les copies locales ne sont pas supprimées.",
    }

@app.put("/api/stores/{store_id}/members/{crypt_id}/status")
def update_manageink_member_status(
    store_id: str,
    crypt_id: str,
    data: StoreMemberStatusUpdate,
    identity: dict = Depends(current_crypt_identity),
    db: Session = Depends(get_db),
):
    actor = db.query(ManageInkStoreMember).filter_by(
        store_id=store_id, crypt_id=identity["crypt_id"], status="active"
    ).first()
    if not actor or actor.role not in ("owner", "admin"):
        raise HTTPException(status_code=403, detail="Seul un administrateur peut modifier l'accès du personnel.")
    if data.status not in ("active", "inactive"):
        raise HTTPException(status_code=422, detail="Statut invalide.")
    if crypt_id == identity["crypt_id"] and data.status != "active":
        raise HTTPException(status_code=409, detail="Tu ne peux pas désactiver ta propre session.")
    target = db.query(ManageInkStoreMember).filter_by(store_id=store_id, crypt_id=crypt_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="Membre introuvable.")
    if target.role == "owner" and data.status != "active":
        raise HTTPException(status_code=409, detail="Le propriétaire ne peut pas être désactivé ici.")
    if target.status == "active" and data.status == "inactive" and target.role in ("owner", "admin"):
        remaining_admins = db.query(ManageInkStoreMember).filter(
            ManageInkStoreMember.store_id == store_id,
            ManageInkStoreMember.status == "active",
            ManageInkStoreMember.role.in_(("owner", "admin")),
            ManageInkStoreMember.crypt_id != crypt_id,
        ).count()
        if remaining_admins == 0:
            raise HTTPException(status_code=409, detail="La boutique doit conserver au moins un administrateur actif.")
    target.status = data.status
    if data.status == "inactive":
        devices = db.query(sync_api.ManageInkSyncDevice).filter_by(
            store_id=store_id, crypt_id=crypt_id, revoked_at=None
        ).all()
        for device in devices:
            device.revoked_at = datetime.utcnow()
    db.commit()
    return {"ok": True, "crypt_id": target.crypt_id, "status": target.status}



# --- GESTION DU STOCK ---

@app.get("/api/stock", response_model=List[ProductResponse])
def get_stock(db: Session = Depends(get_db)):
    """Consultation globale de l'état du stock"""
    return db.query(Product).all()

@app.post("/api/stock/add", status_code=201)
def add_product(product: ProductCreate, db: Session = Depends(get_db)):
    """Ajout d'un nouveau produit au catalogue"""
    db_product = Product(**product.model_dump())
    db.add(db_product)
    db.commit()
    db.refresh(db_product)
    return {"message": "Produit ajouté avec succès !", "product": db_product.nom}

@app.put("/api/stock/{product_id}")
def update_product(product_id: int, product_data: ProductCreate, db: Session = Depends(get_db)):
    """Mise à jour d'un produit (quantités, prix)"""
    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(status_code=404, detail="Produit non trouvé.")
    
    for key, value in product_data.model_dump().items():
        setattr(product, key, value)
    
    db.commit()
    return {"message": "Produit mis à jour."}

# --- PROCESSUS DE VENTE (CAISSE & TRANSACTIONS ATOMIQUES) ---

@app.post("/api/sales/checkout")
def process_sale(sale_data: SaleCreate, user_id: int = 1, db: Session = Depends(get_db)):
    """Validation d'une vente : déduction de stock et enregistrement comptable sécurisé"""
    total_sale = 0.0
    sale_items_to_create = []

    # Vérification atomique des stocks
    for item in sale_data.items:
        product = db.query(Product).filter(Product.id == item.product_id).first()
        if not product:
            raise HTTPException(status_code=404, detail=f"Produit ID {item.product_id} inexistant.")
        if product.quantite < item.quantite:
            raise HTTPException(
                status_code=400, 
                detail=f"Stock insuffisant pour '{product.nom}'. Disponible: {product.quantite}"
            )
        
        # Déduction du stock
        product.quantite -= item.quantite
        subtotal = product.p_v_u * item.quantite
        total_sale += subtotal

        sale_items_to_create.append({
            "product_id": product.id,
            "quantite": item.quantite,
            "prix_unitaire": product.p_v_u,
            "subtotal": subtotal
        })

    # Enregistrement de la vente globale
    new_sale = Sale(user_id=user_id, total_amount=total_sale)
    db.add(new_sale)
    db.flush()  # Récupère l'ID généré de new_sale

    # Enregistrement des lignes du reçu
    for item_data in sale_items_to_create:
        sale_item = SaleItem(sale_id=new_sale.id, **item_data)
        db.add(sale_item)

    db.commit()
    return {
        "status": "success",
        "sale_id": new_sale.id,
        "total_paid": total_sale,
        "timestamp": new_sale.created_at
    }

# --- STATISTIQUES ET DASHBOARD CRYPT ---

@app.get("/api/dashboard/stats")
def get_dashboard_stats(db: Session = Depends(get_db)):
    """Moteur d'indicateurs de performance en temps réel pour l'administrateur"""
    today = datetime.utcnow().date()
    
    sales_today = db.query(Sale).filter(Sale.created_at >= today).all()
    total_revenue_today = sum(s.total_amount for s in sales_today)
    
    alert_products = db.query(Product).filter(Product.quantite <= Product.seuil_critique).count()
    total_products_count = db.query(Product).count()

    return {
        "ventes_du_jour_fc": total_revenue_today,
        "nombre_ventes_aujourdhui": len(sales_today),
        "alertes_stock_critique": alert_products,
        "total_references_en_catalogue": total_products_count
    }

# --- INTÉGRATION IA LLINK ---

@app.post("/api/llink/query")
def llink_business_assistant(query: str, db: Session = Depends(get_db)):
    """Endpoint dédié à l'agent IA Llink pour l'analyse prédictive du stock"""
    query_lower = query.lower()
    
    if "alerte" in query_lower or "rupture" in query_lower:
        critical_items = db.query(Product).filter(Product.quantite <= Product.seuil_critique).all()
        names = [p.nom for p in critical_items]
        return {"response": f"Llink IA : Vous avez {len(names)} produit(s) en alerte critique : {', '.join(names) if names else 'Aucun'}."}
    
    return {"response": "Llink IA : Analyse commerciale effectuée. Toutes les métriques système sont stables."}

APP_DIR = Path(__file__).resolve().parent / "app"
FRONTEND_PATH = APP_DIR / "index.html"

# Moteur commercial étape 3 : le fichier source est compressé dans le dépôt pour
# faciliter son transport, puis servi comme JavaScript classique au navigateur.
@app.get("/app-static/business.js", include_in_schema=False)
def business_engine():
    source_path = APP_DIR / "business.js.gz.b64"
    if not source_path.is_file():
        raise HTTPException(status_code=503, detail="Moteur commercial indisponible.")
    try:
        encoded = source_path.read_text(encoding="ascii").strip()
        source = gzip.decompress(base64.b64decode(encoded, validate=True))
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Impossible de charger le moteur commercial.") from exc
    return Response(
        content=source,
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache"}
    )

# Ressources PWA (manifest, script Offline First et icônes).
app.mount("/app-static", StaticFiles(directory=str(APP_DIR)), name="manageink-static")

@app.get("/sw.js", include_in_schema=False)
def service_worker():
    sw_path = APP_DIR / "sw.js"
    if not sw_path.is_file():
        raise HTTPException(status_code=503, detail="Service Worker indisponible.")
    return FileResponse(
        sw_path,
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"}
    )

@app.get("/", include_in_schema=False)
def root():
    if not FRONTEND_PATH.is_file():
        raise HTTPException(
            status_code=503,
            detail="Interface ManageInk indisponible."
        )
    return FileResponse(FRONTEND_PATH, media_type="text/html")


@app.get("/api/wake", include_in_schema=False)
def wake():
    # Liveness ping only: no database query, authentication or business side effect.
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@app.get("/api/health")
def health():
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except Exception:
        raise HTTPException(status_code=503, detail="Base de données indisponible.") from None
    return {
        "status": "ok",
        "application": "ManageInk",
        "database": "connected",
        "entreprise": "CRYPT Enterprise"
    }



# --- Demandes publiques CRYPT Design and Vision ---
CRYPT_DV_ADMIN_EMAIL = "klgaby440@gmail.com"
_crypt_dv_rate_window: dict[str, list[float]] = {}


def _crypt_dv_rate_limit(client_key: str) -> None:
    import time
    now = time.monotonic()
    hits = [stamp for stamp in _crypt_dv_rate_window.get(client_key, []) if now - stamp < 600]
    if len(hits) >= 5:
        raise HTTPException(status_code=429, detail="Trop de demandes. Réessayez dans quelques minutes.")
    hits.append(now)
    _crypt_dv_rate_window[client_key] = hits


def _send_crypt_dv_notification(entry: CryptDVRequest) -> bool:
    if len(CRYPT_DV_INTERNAL_TOKEN) < 32:
        return False
    payload = {
        "request_code": entry.request_code,
        "name": entry.contact_name,
        "company": entry.company,
        "email": entry.email,
        "phone": entry.phone or "",
        "kind": entry.project_kind,
        "purpose": entry.purpose,
        "features": json.loads(entry.features_json or "[]"),
        "details": entry.details or "",
        "deadline": entry.deadline or "",
        "budget": entry.budget or "",
        "created_at": entry.created_at.isoformat() if entry.created_at else "",
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        LLINK_SERVER_URL + "/api/internal/crypt-dv/notify",
        data=body,
        headers={
            "Authorization": "Bearer " + CRYPT_DV_INTERNAL_TOKEN,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=18) as response:
            return 200 <= response.status < 300
    except Exception:
        # La demande reste enregistrée même si le fournisseur de messagerie est temporairement indisponible.
        return False


@app.post("/api/public/crypt-dv/requests", status_code=201)
def create_crypt_dv_request(
    payload: CryptDVRequestCreate,
    request: Request,
    db: Session = Depends(get_db),
):
    _validate_request_origin(request)
    client_key = request.client.host if request.client else "unknown"
    _crypt_dv_rate_limit(client_key)
    email = payload.email.strip().lower()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise HTTPException(status_code=422, detail="Adresse e-mail invalide.")
    code = "CDV-" + secrets.token_hex(4).upper()
    entry = CryptDVRequest(
        request_code=code,
        contact_name=payload.name.strip(),
        company=payload.company.strip(),
        email=email,
        phone=(payload.phone or "").strip() or None,
        project_kind=payload.kind.strip(),
        purpose=payload.purpose.strip(),
        features_json=json.dumps(payload.features, ensure_ascii=False),
        details=(payload.details or "").strip() or None,
        deadline=(payload.deadline or "").strip() or None,
        budget=(payload.budget or "").strip() or None,
        sketch=(payload.sketch or "").strip() or None,
        status="recue",
        notification_status="pending",
    )
    db.add(entry)
    db.commit()
    db.refresh(entry)
    sent = _send_crypt_dv_notification(entry)
    entry.notification_status = "sent" if sent else "pending"
    db.commit()
    return {
        "accepted": True,
        "request_code": entry.request_code,
        "notification": "sent" if sent else "pending",
        "message": "Votre demande a bien été enregistrée.",
    }


@app.get("/api/public/crypt-dv/requests/{request_code}")
def get_public_crypt_dv_request(request_code: str, db: Session = Depends(get_db)):
    code = request_code.strip().upper()
    if not re.fullmatch(r"CDV-[A-F0-9]{8}", code):
        raise HTTPException(status_code=404, detail="Demande introuvable.")
    row = db.query(CryptDVRequest).filter_by(request_code=code).first()
    if not row:
        raise HTTPException(status_code=404, detail="Demande introuvable.")
    return {
        "request_code": row.request_code,
        "company": row.company,
        "kind": row.project_kind,
        "status": row.status,
        "delivery": None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


@app.get("/api/admin/crypt-dv/requests")
def list_crypt_dv_requests(
    limit: int = 50,
    identity: dict = Depends(current_crypt_identity),
    db: Session = Depends(get_db),
):
    if str(identity.get("email") or "").strip().lower() != CRYPT_DV_ADMIN_EMAIL:
        raise HTTPException(status_code=403, detail="Accès réservé à l'administrateur CRYPT Design and Vision.")
    safe_limit = max(1, min(int(limit), 100))
    rows = db.query(CryptDVRequest).order_by(CryptDVRequest.created_at.desc()).limit(safe_limit).all()
    return {"requests": [{
        "request_code": row.request_code,
        "name": row.contact_name,
        "company": row.company,
        "email": row.email,
        "phone": row.phone,
        "kind": row.project_kind,
        "purpose": row.purpose,
        "features": json.loads(row.features_json or "[]"),
        "details": row.details,
        "sketch": row.sketch,
        "deadline": row.deadline,
        "budget": row.budget,
        "status": row.status,
        "notification_status": row.notification_status,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    } for row in rows]}



@app.post("/api/admin/crypt-dv/requests/{request_code}/notify")
def retry_crypt_dv_notification(
    request_code: str,
    identity: dict = Depends(current_crypt_identity),
    db: Session = Depends(get_db),
):
    if str(identity.get("email") or "").strip().lower() != CRYPT_DV_ADMIN_EMAIL:
        raise HTTPException(status_code=403, detail="Accès réservé à l'administrateur CRYPT Design and Vision.")
    row = db.query(CryptDVRequest).filter_by(request_code=request_code.strip().upper()).first()
    if not row:
        raise HTTPException(status_code=404, detail="Demande introuvable.")
    sent = _send_crypt_dv_notification(row)
    row.notification_status = "sent" if sent else "pending"
    db.commit()
    return {"request_code": row.request_code, "notification": row.notification_status}
