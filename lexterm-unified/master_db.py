import os
import sys
import json
import uuid
import base64
import threading
from datetime import datetime
from urllib.parse import urlparse

from flask_bcrypt import Bcrypt
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import (
    create_engine,
    Column,
    Integer,
    String,
    Text,
    Boolean,
    DateTime,
    ForeignKey,
    text,
)
from sqlalchemy.orm import declarative_base, sessionmaker, scoped_session, relationship
from sqlalchemy.pool import NullPool

CURRENT_APP_VERSION = "1.0.0"

DEFAULT_PROVIDER_USERNAME = "provider_admin"
DEFAULT_PROVIDER_PASSWORD = "Provider@2026"

_BOOTSTRAP_XOR_KEY = b"LexTerm-SaaS-Master-Bootstrap-2026-Key!"
_bcrypt = Bcrypt()
_engine_lock = threading.Lock()
_MASTER_ENGINE = None
_MASTER_SESSION_FACTORY = None
_CUSTOM_BOOTSTRAP_PATH = None

MasterBase = declarative_base()


class ProviderAdmin(MasterBase):
    __tablename__ = "provider_admin"

    id = Column(Integer, primary_key=True)
    username = Column(String(120), unique=True, nullable=False)
    password_hash = Column(String(255), nullable=False)
    must_change_password = Column(Boolean, default=True, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Tenant(MasterBase):
    __tablename__ = "tenants"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    pm_username = Column(String(150), unique=True, nullable=False)
    pm_password_hash = Column(String(255), nullable=False)
    encrypted_db_uri = Column(Text, nullable=False)
    agency_name = Column(String(200), nullable=True)
    pm_full_name = Column(String(200), nullable=True)
    is_onboarded = Column(Boolean, default=False, nullable=False)
    status = Column(String(30), default="active", nullable=False)  # active, suspended, expired
    subscription_expiry = Column(DateTime, nullable=False)
    last_active_at = Column(DateTime, nullable=True)
    client_version = Column(String(40), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    telemetry = relationship(
        "TelemetrySummary",
        back_populates="tenant",
        uselist=False,
        cascade="all, delete-orphan",
    )
    user_indices = relationship(
        "TenantUserIndex",
        back_populates="tenant",
        cascade="all, delete-orphan",
    )


class TenantUserIndex(MasterBase):
    __tablename__ = "tenant_users_index"

    id = Column(Integer, primary_key=True)
    username = Column(String(150), unique=True, nullable=False)
    tenant_id = Column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    role = Column(String(30), nullable=False, default="translator")
    created_at = Column(DateTime, default=datetime.utcnow)

    tenant = relationship("Tenant", back_populates="user_indices")


class TelemetrySummary(MasterBase):
    """Privacy-preserving counters only; never stores translation text or terms."""
    __tablename__ = "telemetry_summary"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), unique=True, nullable=False)
    total_users_count = Column(Integer, default=0, nullable=False)
    total_projects_count = Column(Integer, default=0, nullable=False)
    storage_or_rows_used = Column(Integer, default=0, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    tenant = relationship("Tenant", back_populates="telemetry")


class AppRelease(MasterBase):
    __tablename__ = "app_releases"

    id = Column(Integer, primary_key=True)
    version = Column(String(40), unique=True, nullable=False)
    release_notes = Column(Text, nullable=False, default="")
    download_url = Column(Text, nullable=False)
    is_mandatory = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


def hash_password(raw_password: str) -> str:
    return _bcrypt.generate_password_hash(raw_password).decode("utf-8")


def verify_password(password_hash: str, raw_password: str) -> bool:
    if not password_hash or not raw_password:
        return False
    return _bcrypt.check_password_hash(password_hash, raw_password)


def normalize_db_url(raw_url: str) -> str:
    """Normalize PostgreSQL/Neon connection URLs (supports psql '...' paste and sqlite:/// URLs)."""
    import re
    url = (raw_url or "").strip()
    if not url:
        return ""
    if not url.startswith("sqlite:"):
        m = re.search(r'(postgres(?:ql)?://[^\s\'"`]+)', url)
        if m:
            url = m.group(1)
    url = url.strip().strip("'").strip('"')
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        parsed = urlparse(url)
        if parsed.hostname and ("neon.tech" in parsed.hostname or "neon" in parsed.hostname) and "sslmode=" not in url.lower():
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}sslmode=require"
    return url


def _build_engine_kwargs(db_url: str) -> dict:
    if db_url.startswith("sqlite"):
        return {
            "poolclass": NullPool,
            "connect_args": {"check_same_thread": False},
        }
    if db_url.startswith("postgresql"):
        return {
            "pool_pre_ping": True,
            "pool_recycle": 240,
            "pool_size": 5,
            "max_overflow": 10,
            "connect_args": {
                "connect_timeout": 15,
                "keepalives": 1,
                "keepalives_idle": 30,
                "keepalives_interval": 10,
                "keepalives_count": 5,
            },
        }
    return {"pool_pre_ping": True}


def _runtime_dirs():
    if getattr(sys, "frozen", False):
        base_dir = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
        exe_dir = os.path.dirname(sys.executable)
    else:
        base_dir = os.path.dirname(os.path.abspath(__file__))
        exe_dir = base_dir
    return base_dir, exe_dir


def set_bootstrap_override(path: str | None):
    """Used by automated tests to isolate bootstrap config without touching app files."""
    global _CUSTOM_BOOTSTRAP_PATH, _MASTER_ENGINE, _MASTER_SESSION_FACTORY
    _CUSTOM_BOOTSTRAP_PATH = path
    reset_master_engine()


def _candidate_bootstrap_read_paths() -> list[str]:
    if _CUSTOM_BOOTSTRAP_PATH:
        return [_CUSTOM_BOOTSTRAP_PATH]

    base_dir, exe_dir = _runtime_dirs()
    parent1 = os.path.dirname(exe_dir)
    parent2 = os.path.dirname(parent1)
    candidates = [
        os.path.join(exe_dir, "master_bootstrap.json"),
        os.path.join(parent1, "master_bootstrap.json"),
        os.path.join(parent2, "master_bootstrap.json"),
        os.path.join(parent1, "provider_admin", "master_bootstrap.json"),
        os.path.join(parent1, "lexterm-unified", "master_bootstrap.json"),
        os.path.join(parent2, "provider_admin", "master_bootstrap.json"),
        os.path.join(parent2, "lexterm-unified", "master_bootstrap.json"),
        os.path.join(parent2, "lexterm-unified", "dist", "master_bootstrap.json"),
        os.path.join(parent2, "provider_admin", "dist", "master_bootstrap.json"),
        os.path.join(base_dir, "master_bootstrap.json"),
    ]
    seen = set()
    unique = []
    for p in candidates:
        norm = os.path.normpath(p)
        if norm not in seen:
            seen.add(norm)
            unique.append(norm)
    return unique


def _candidate_bootstrap_write_paths() -> list[str]:
    if _CUSTOM_BOOTSTRAP_PATH:
        return [_CUSTOM_BOOTSTRAP_PATH]

    base_dir, exe_dir = _runtime_dirs()
    parent1 = os.path.dirname(exe_dir)
    parent2 = os.path.dirname(parent1)
    targets = [
        os.path.join(exe_dir, "master_bootstrap.json"),
        os.path.join(parent1, "master_bootstrap.json"),
    ]
    # Sync into existing workspace folders / dist directories if present
    optional_dirs = [
        base_dir if not getattr(sys, "frozen", False) else "",
        os.path.join(parent1, "lexterm-unified"),
        os.path.join(parent1, "provider_admin"),
        os.path.join(parent2, "lexterm-unified"),
        os.path.join(parent2, "provider_admin"),
        os.path.join(parent2, "lexterm-unified", "dist"),
        os.path.join(parent2, "provider_admin", "dist"),
    ]
    for d in optional_dirs:
        if d and os.path.isdir(d):
            targets.append(os.path.join(d, "master_bootstrap.json"))

    seen = set()
    unique = []
    for p in targets:
        norm = os.path.normpath(p)
        if norm not in seen:
            seen.add(norm)
            unique.append(norm)
    return unique


def _xor_bytes(data: bytes) -> bytes:
    key = _BOOTSTRAP_XOR_KEY
    key_len = len(key)
    return bytes(b ^ key[i % key_len] for i, b in enumerate(data))


def _decode_bootstrap_obj(raw) -> dict:
    if isinstance(raw, dict) and "payload" in raw:
        obfuscated = base64.b64decode(raw["payload"])
        plain_json = _xor_bytes(obfuscated).decode("utf-8")
        data = json.loads(plain_json)
    elif isinstance(raw, dict):
        data = raw
    else:
        return {}
    if data.get("master_db_url") and data.get("aes_key_b64"):
        return {
            "master_db_url": normalize_db_url(data["master_db_url"]),
            "aes_key_b64": data["aes_key_b64"],
        }
    return {}


def load_bootstrap_config() -> dict:
    # Support cloud hosting environment variables when not overridden by automated test path
    if not _CUSTOM_BOOTSTRAP_PATH:
        env_db = (os.environ.get("LEXTERM_MASTER_DB_URL") or "").strip()
        env_key = (os.environ.get("LEXTERM_AES_KEY_B64") or "").strip()
        if env_db and env_key:
            return {
                "master_db_url": normalize_db_url(env_db),
                "aes_key_b64": env_key,
                "source_path": "env:LEXTERM_MASTER_DB_URL",
            }
        env_json = (os.environ.get("LEXTERM_BOOTSTRAP_JSON") or "").strip()
        if env_json:
            try:
                parsed = _decode_bootstrap_obj(json.loads(env_json))
                if parsed:
                    parsed["source_path"] = "env:LEXTERM_BOOTSTRAP_JSON"
                    return parsed
            except Exception:
                pass

    for path in _candidate_bootstrap_read_paths():
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                parsed = _decode_bootstrap_obj(json.load(f))
            if parsed:
                parsed["source_path"] = path
                return parsed
        except Exception:
            continue
    return {}


def save_bootstrap_config(master_db_url: str, aes_key_b64: str | None = None) -> tuple[str, list[str]]:
    clean_url = normalize_db_url(master_db_url)
    if not aes_key_b64:
        existing = load_bootstrap_config()
        if existing.get("aes_key_b64"):
            aes_key_b64 = existing["aes_key_b64"]
        else:
            aes_key_b64 = base64.b64encode(os.urandom(32)).decode("ascii")

    inner = json.dumps(
        {
            "master_db_url": clean_url,
            "aes_key_b64": aes_key_b64,
            "updated_at": datetime.utcnow().isoformat(),
        },
        ensure_ascii=False,
    ).encode("utf-8")
    encoded_payload = base64.b64encode(_xor_bytes(inner)).decode("ascii")
    wrapper = {
        "schema": "lexterm-saas-bootstrap-v1",
        "payload": encoded_payload,
    }

    written_paths = []
    for target in _candidate_bootstrap_write_paths():
        try:
            os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
            with open(target, "w", encoding="utf-8") as f:
                json.dump(wrapper, f, indent=2)
            written_paths.append(target)
        except Exception:
            continue
    return aes_key_b64, written_paths


def get_primary_bootstrap_path() -> str | None:
    cfg = load_bootstrap_config()
    return cfg.get("source_path")


def is_master_configured() -> bool:
    cfg = load_bootstrap_config()
    return bool(cfg.get("master_db_url") and cfg.get("aes_key_b64"))


def _get_aes_key() -> bytes:
    cfg = load_bootstrap_config()
    key_b64 = cfg.get("aes_key_b64")
    if not key_b64:
        raise RuntimeError("لم يتم تهيئة مفتاح التشفير (AES Key) بعد. قم بإعداد قاعدة بيانات المزود أولاً.")
    key = base64.b64decode(key_b64)
    if len(key) != 32:
        raise ValueError("Invalid AES-256 key length")
    return key


def encrypt_db_uri(plain_uri: str, aes_key_b64: str | None = None) -> str:
    clean_uri = normalize_db_url(plain_uri)
    if not clean_uri:
        raise ValueError("Database URI cannot be empty")
    key = base64.b64decode(aes_key_b64) if aes_key_b64 else _get_aes_key()
    nonce = os.urandom(12)
    aesgcm = AESGCM(key)
    ciphertext = aesgcm.encrypt(nonce, clean_uri.encode("utf-8"), None)
    return base64.b64encode(nonce + ciphertext).decode("ascii")


def decrypt_db_uri(token: str, aes_key_b64: str | None = None) -> str:
    if not token:
        raise ValueError("Encrypted DB URI is empty")
    key = base64.b64decode(aes_key_b64) if aes_key_b64 else _get_aes_key()
    raw = base64.b64decode(token)
    if len(raw) < 13:
        raise ValueError("Invalid encrypted DB URI token")
    nonce, ciphertext = raw[:12], raw[12:]
    aesgcm = AESGCM(key)
    plain_bytes = aesgcm.decrypt(nonce, ciphertext, None)
    return plain_bytes.decode("utf-8")


def reset_master_engine():
    global _MASTER_ENGINE, _MASTER_SESSION_FACTORY
    with _engine_lock:
        if _MASTER_ENGINE is not None:
            try:
                _MASTER_ENGINE.dispose()
            except Exception:
                pass
        _MASTER_ENGINE = None
        _MASTER_SESSION_FACTORY = None


def init_master_db_schema(engine):
    MasterBase.metadata.create_all(bind=engine)
    SessionCls = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    session = SessionCls()
    try:
        admin_count = session.query(ProviderAdmin).count()
        if admin_count == 0:
            default_admin = ProviderAdmin(
                username=DEFAULT_PROVIDER_USERNAME,
                password_hash=hash_password(DEFAULT_PROVIDER_PASSWORD),
                must_change_password=True,
            )
            session.add(default_admin)
            session.commit()
    finally:
        session.close()


def get_master_engine(force_reload: bool = False):
    global _MASTER_ENGINE, _MASTER_SESSION_FACTORY
    with _engine_lock:
        if _MASTER_ENGINE is not None and not force_reload:
            return _MASTER_ENGINE

        cfg = load_bootstrap_config()
        master_url = cfg.get("master_db_url")
        if not master_url:
            raise RuntimeError("لم يتم ربط قاعدة بيانات المزود (Master Database) حتى الآن.")

        if _MASTER_ENGINE is not None:
            try:
                _MASTER_ENGINE.dispose()
            except Exception:
                pass

        kwargs = _build_engine_kwargs(master_url)
        engine = create_engine(master_url, **kwargs)
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))

        init_master_db_schema(engine)
        _MASTER_ENGINE = engine
        _MASTER_SESSION_FACTORY = scoped_session(
            sessionmaker(bind=engine, autoflush=False, autocommit=False)
        )
        return _MASTER_ENGINE


def get_master_session():
    if _MASTER_SESSION_FACTORY is None:
        get_master_engine()
    return _MASTER_SESSION_FACTORY()


def close_master_session():
    if _MASTER_SESSION_FACTORY is not None:
        _MASTER_SESSION_FACTORY.remove()


def configure_and_migrate_master_db(new_master_uri: str) -> dict:
    """Validate Master DB URI, initialize schema + default Provider admin, and save bootstrap config."""
    clean_uri = normalize_db_url(new_master_uri)
    if not clean_uri or not (
        clean_uri.startswith("postgresql://")
        or clean_uri.startswith("postgres://")
        or clean_uri.startswith("sqlite:///")
    ):
        raise ValueError("صيغة رابط قاعدة بيانات المزود غير صالحة. يجب أن تبدأ بـ postgresql:// أو sqlite:///")

    kwargs = _build_engine_kwargs(clean_uri)
    test_engine = create_engine(clean_uri, **kwargs)
    try:
        with test_engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        init_master_db_schema(test_engine)
    finally:
        test_engine.dispose()

    aes_key_b64, written_paths = save_bootstrap_config(clean_uri)
    reset_master_engine()
    get_master_engine(force_reload=True)
    return {
        "master_db_url": clean_uri,
        "aes_key_b64": aes_key_b64,
        "written_paths": written_paths,
    }


def compare_versions(v1: str, v2: str) -> int:
    """Compare semantic version strings. Returns 1 if v1 > v2, -1 if v1 < v2, 0 if equal."""
    def _parse(v: str):
        parts = []
        for token in (v or "0").strip().lstrip("vV").split("."):
            digits = "".join(ch for ch in token if ch.isdigit())
            parts.append(int(digits) if digits else 0)
        while len(parts) < 3:
            parts.append(0)
        return parts

    p1 = _parse(v1)
    p2 = _parse(v2)
    length = max(len(p1), len(p2))
    p1.extend([0] * (length - len(p1)))
    p2.extend([0] * (length - len(p2)))
    if p1 > p2:
        return 1
    if p1 < p2:
        return -1
    return 0
