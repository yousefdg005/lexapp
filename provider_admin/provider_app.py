import os
import sys
import time
import json
from collections import defaultdict, deque
from datetime import datetime, timedelta
from functools import wraps
from urllib.parse import urlparse

from flask import (
    Flask,
    render_template,
    redirect,
    url_for,
    request,
    flash,
    jsonify,
    session,
    send_file,
)
from werkzeug.middleware.proxy_fix import ProxyFix
from flask_wtf import CSRFProtect
from sqlalchemy import (
    create_engine,
    Column,
    Integer,
    String,
    Text,
    LargeBinary,
    DateTime,
    ForeignKey,
    func,
    inspect,
    text,
)
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import NullPool

import master_db as mdb

if getattr(sys, "frozen", False):
    _base_dir = sys._MEIPASS
    _exe_dir = os.path.dirname(sys.executable)
else:
    _base_dir = os.path.dirname(os.path.abspath(__file__))
    _exe_dir = _base_dir

app = Flask(
    __name__,
    template_folder=os.path.join(_base_dir, "templates"),
    static_folder=os.path.join(_base_dir, "static"),
)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
app.config["SECRET_KEY"] = os.environ.get("PROVIDER_SECRET_KEY") or "lexterm-provider-admin-secret-2026"
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("SESSION_COOKIE_SECURE", "false").lower() == "true"
app.config["WTF_CSRF_TIME_LIMIT"] = 3600 * 24

csrf = CSRFProtect(app)

_login_attempts = defaultdict(deque)


def _is_rate_limited(ip_addr, max_attempts=15, window_seconds=60):
    now = time.time()
    q = _login_attempts[ip_addr]
    while q and now - q[0] > window_seconds:
        q.popleft()
    if len(q) >= max_attempts:
        return True
    q.append(now)
    return False


# مخطط جداول قاعدة بيانات الوكالة (Tenant DB Schema Mirror) لتهيئتها تلقائياً
TenantSchemaBase = declarative_base()


class TenantUserModel(TenantSchemaBase):
    __tablename__ = "user"
    id = Column(Integer, primary_key=True)
    username = Column(String(50), unique=True, nullable=False)
    password = Column(String(255), nullable=False)
    role = Column(String(20), nullable=False, default="translator")
    created_at = Column(DateTime, default=datetime.utcnow)


class TenantTaskModel(TenantSchemaBase):
    __tablename__ = "task"
    id = Column(Integer, primary_key=True)
    title = Column(String(200), nullable=False)
    description = Column(Text, nullable=True)
    translator_id = Column(Integer, ForeignKey("user.id"), nullable=False)
    en_filename = Column(String(255), nullable=False)
    en_file_data = Column(LargeBinary, nullable=False)
    ar_filename = Column(String(255), nullable=False)
    ar_file_data = Column(LargeBinary, nullable=False)
    aligned_json = Column(Text, nullable=True)
    tmx_data = Column(LargeBinary, nullable=True)
    status = Column(String(40), default="pending_alignment")
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class TenantTermModel(TenantSchemaBase):
    __tablename__ = "term"
    id = Column(Integer, primary_key=True)
    en = Column(String(255), nullable=False)
    ar = Column(String(255), nullable=True)
    definition = Column(Text, nullable=True)
    subject_field = Column(String(150), nullable=True, default="قانون عام")
    source_text_en = Column(Text, nullable=True)
    source_text_ar = Column(Text, nullable=True)
    task_id = Column(Integer, ForeignKey("task.id", ondelete="SET NULL"), nullable=True)
    date = Column(DateTime, default=datetime.utcnow)
    status = Column(String(50), default="pending")
    created_at = Column(DateTime, default=datetime.utcnow)


class TenantSettingModel(TenantSchemaBase):
    __tablename__ = "setting"
    id = Column(Integer, primary_key=True)
    key = Column(String(50), unique=True, nullable=False)
    value = Column(Text, nullable=True)


def init_tenant_database(raw_db_url: str, pm_username: str | None = None, pm_password_hash: str | None = None) -> dict:
    """اختبار الاتصال بقاعدة بيانات الوكالة وتهيئة كافة جداولها وحساب مدير المشروع تلقائياً."""
    clean_url = mdb.normalize_db_url(raw_db_url)
    if not clean_url or not (clean_url.startswith("postgresql://") or clean_url.startswith("sqlite:///")):
        raise ValueError("رابط قاعدة بيانات الوكالة غير صالح. يجب أن يبدأ بـ postgresql:// أو sqlite:///")

    kwargs = (
        {"poolclass": NullPool, "connect_args": {"check_same_thread": False}}
        if clean_url.startswith("sqlite")
        else {"pool_pre_ping": True, "connect_args": {"connect_timeout": 15}}
    )
    engine = create_engine(clean_url, **kwargs)
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))

        TenantSchemaBase.metadata.create_all(bind=engine)

        if engine.name != "sqlite":
            inspector = inspect(engine)
            if "term" in inspector.get_table_names():
                cols = {c["name"] for c in inspector.get_columns("term")}
                alters = []
                if "subject_field" not in cols:
                    alters.append("ALTER TABLE term ADD COLUMN IF NOT EXISTS subject_field VARCHAR(150) DEFAULT 'قانون عام';")
                if "source_text_en" not in cols:
                    alters.append("ALTER TABLE term ADD COLUMN IF NOT EXISTS source_text_en TEXT;")
                if "source_text_ar" not in cols:
                    alters.append("ALTER TABLE term ADD COLUMN IF NOT EXISTS source_text_ar TEXT;")
                if "task_id" not in cols:
                    alters.append("ALTER TABLE term ADD COLUMN IF NOT EXISTS task_id INTEGER;")
                if "date" not in cols:
                    alters.append("ALTER TABLE term ADD COLUMN IF NOT EXISTS date TIMESTAMP DEFAULT CURRENT_TIMESTAMP;")
                if "created_at" not in cols:
                    alters.append("ALTER TABLE term ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP;")
                if alters:
                    with engine.begin() as conn:
                        for st in alters:
                            conn.execute(text(st))

        users_count = 0
        projects_count = 0
        rows_used = 0
        SessionCls = sessionmaker(bind=engine, autoflush=False, autocommit=False)
        tsess = SessionCls()
        try:
            if pm_username and pm_password_hash:
                pm_user = tsess.query(TenantUserModel).filter(
                    func.lower(TenantUserModel.username) == pm_username.lower()
                ).first()
                if not pm_user:
                    pm_user = tsess.query(TenantUserModel).filter_by(role="pm").first()
                if not pm_user:
                    tsess.add(TenantUserModel(username=pm_username, password=pm_password_hash, role="pm"))
                else:
                    pm_user.username = pm_username
                    pm_user.password = pm_password_hash
                    pm_user.role = "pm"
                tsess.commit()

            users_count = tsess.query(TenantUserModel).count()
            projects_count = tsess.query(TenantTaskModel).count()
            rows_used = projects_count + tsess.query(TenantTermModel).count()
        finally:
            tsess.close()

        return {
            "clean_url": clean_url,
            "users_count": users_count,
            "projects_count": projects_count,
            "rows_used": rows_used,
        }
    finally:
        engine.dispose()


def provider_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get("provider_logged_in"):
            return redirect(url_for("provider_login"))
        return f(*args, **kwargs)

    return wrapper


@app.after_request
def add_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response


@app.teardown_appcontext
def shutdown_master_session(exception=None):
    mdb.close_master_session()


@app.route("/healthz")
def healthz():
    return jsonify({"status": "ok", "app": "lexterm-provider", "version": mdb.CURRENT_APP_VERSION}), 200


@app.route("/", methods=["GET"])
def index():
    if session.get("provider_logged_in"):
        return redirect(url_for("provider_dashboard"))
    return redirect(url_for("provider_login"))


@app.route("/login", methods=["GET", "POST"])
def provider_login():
    if session.get("provider_logged_in"):
        return redirect(url_for("provider_dashboard"))

    master_ready = mdb.is_master_configured()
    if request.method == "POST":
        if _is_rate_limited(request.remote_addr or "127.0.0.1"):
            flash("تم تجاوز عدد المحاولات المسموح بها. يرجى الانتظار دقيقة.", "danger")
            return render_template(
                "provider_login.html",
                master_configured=master_ready,
                default_user=mdb.DEFAULT_PROVIDER_USERNAME,
            ), 429

        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""

        if not master_ready:
            # دخول مبدئي بالبيانات المؤقتة قبل ربط قاعدة بيانات المزود
            if username.lower() == mdb.DEFAULT_PROVIDER_USERNAME.lower() and password == mdb.DEFAULT_PROVIDER_PASSWORD:
                session["provider_logged_in"] = True
                session["provider_username"] = mdb.DEFAULT_PROVIDER_USERNAME
                session["provider_must_change"] = True
                return redirect(url_for("provider_dashboard"))
            flash("بيانات الدخول غير صحيحة. (لأول تشغيل استخدم الحساب المؤقت الظاهر أدناه)", "danger")
            return render_template(
                "provider_login.html",
                master_configured=False,
                default_user=mdb.DEFAULT_PROVIDER_USERNAME,
            )

        try:
            msess = mdb.get_master_session()
            admin = msess.query(mdb.ProviderAdmin).filter(
                func.lower(mdb.ProviderAdmin.username) == username.lower()
            ).first()
            if admin and mdb.verify_password(admin.password_hash, password):
                session["provider_logged_in"] = True
                session["provider_username"] = admin.username
                session["provider_must_change"] = bool(admin.must_change_password)
                return redirect(url_for("provider_dashboard"))
            flash("اسم مستخدم المزود أو كلمة المرور غير صحيحة.", "danger")
        except Exception as exc:
            flash(f"تعذر الاتصال بقاعدة بيانات المزود الرئيسية: {exc}", "danger")

    return render_template(
        "provider_login.html",
        master_configured=master_ready,
        default_user=mdb.DEFAULT_PROVIDER_USERNAME,
    )


@app.route("/logout", methods=["POST"])
@provider_required
def provider_logout():
    session.clear()
    return redirect(url_for("provider_login"))


@app.route("/dashboard", methods=["GET"])
@provider_required
def provider_dashboard():
    master_ready = mdb.is_master_configured()
    agencies = []
    releases = []
    latest_release = None
    admin_row = None
    stats = {
        "total": 0,
        "active": 0,
        "suspended": 0,
        "expired": 0,
        "updated_ota": 0,
        "outdated_ota": 0,
    }
    bootstrap_path = None

    if master_ready:
        try:
            msess = mdb.get_master_session()
            admin_row = msess.query(mdb.ProviderAdmin).first()
            if admin_row:
                session["provider_username"] = admin_row.username
                session["provider_must_change"] = bool(admin_row.must_change_password)

            now = datetime.utcnow()
            all_tenants = msess.query(mdb.Tenant).order_by(mdb.Tenant.created_at.desc()).all()
            status_changed = False
            for t in all_tenants:
                if t.status == "active" and t.subscription_expiry <= now:
                    t.status = "expired"
                    status_changed = True
            if status_changed:
                msess.commit()

            all_releases = msess.query(mdb.AppRelease).order_by(mdb.AppRelease.id.desc()).all()
            if all_releases:
                latest_release = max(
                    all_releases,
                    key=lambda r: (
                        tuple(int("".join(c for c in p if c.isdigit()) or 0) for p in (r.version or "0").lstrip("vV").split(".")),
                        r.id,
                    ),
                )
            releases = all_releases

            for t in all_tenants:
                telem = t.telemetry
                agencies.append({
                    "id": t.id,
                    "pm_username": t.pm_username,
                    "agency_name": t.agency_name,
                    "pm_full_name": t.pm_full_name,
                    "is_onboarded": t.is_onboarded,
                    "status": t.status,
                    "subscription_expiry": t.subscription_expiry,
                    "last_active_at": t.last_active_at,
                    "client_version": t.client_version or "غير متصل بعد",
                    "users_count": telem.total_users_count if telem else 0,
                    "projects_count": telem.total_projects_count if telem else 0,
                    "rows_used": telem.storage_or_rows_used if telem else 0,
                })
                stats["total"] += 1
                if t.status == "active":
                    stats["active"] += 1
                    if latest_release:
                        if t.client_version and mdb.compare_versions(t.client_version, latest_release.version) >= 0:
                            stats["updated_ota"] += 1
                        else:
                            stats["outdated_ota"] += 1
                elif t.status == "suspended":
                    stats["suspended"] += 1
                else:
                    stats["expired"] += 1

            bootstrap_path = mdb.get_primary_bootstrap_path()
        except Exception as exc:
            flash(f"خطأ في قراءة بيانات قاعدة بيانات المزود: {exc}", "danger")

    default_expiry = (datetime.utcnow() + timedelta(days=365)).strftime("%Y-%m-%d")
    return render_template(
        "provider_dashboard.html",
        master_configured=master_ready,
        provider_username=session.get("provider_username", mdb.DEFAULT_PROVIDER_USERNAME),
        must_change_password=bool(session.get("provider_must_change", True)),
        agencies=agencies,
        releases=releases,
        latest_release=latest_release,
        stats=stats,
        default_expiry=default_expiry,
        bootstrap_path=bootstrap_path,
        current_app_version=mdb.CURRENT_APP_VERSION,
        now_utc=datetime.utcnow(),
    )


@app.route("/provider/setup-master", methods=["POST"])
@provider_required
def provider_setup_master():
    raw_uri = (request.form.get("master_db_url") or "").strip()
    try:
        res = mdb.configure_and_migrate_master_db(raw_uri)
        msess = mdb.get_master_session()
        admin = msess.query(mdb.ProviderAdmin).first()
        if admin:
            session["provider_username"] = admin.username
            session["provider_must_change"] = bool(admin.must_change_password)
        paths_count = len(res.get("written_paths", []))
        flash(
            f"✅ تم الاتصال بقاعدة بيانات المزود الرئيسية وإنشاء الجداول وتوليد مفتاح التشفير AES-256 وحفظ ملف الربط في ({paths_count}) مسارات!",
            "success",
        )
    except Exception as exc:
        flash(f"❌ فشل ربط قاعدة بيانات المزود: {exc}", "danger")
    return redirect(url_for("provider_dashboard"))


@app.route("/provider/download-bootstrap", methods=["GET"])
@provider_required
def provider_download_bootstrap():
    path = mdb.get_primary_bootstrap_path()
    if not path or not os.path.isfile(path):
        flash("لم يتم إنشاء ملف master_bootstrap.json بعد. يرجى ربط قاعدة بيانات المزود أولاً.", "warning")
        return redirect(url_for("provider_dashboard"))
    return send_file(path, as_attachment=True, download_name="master_bootstrap.json")


@app.route("/provider/change-credentials", methods=["POST"])
@provider_required
def provider_change_credentials():
    if not mdb.is_master_configured():
        flash("يرجى ربط قاعدة بيانات المزود الرئيسية أولاً قبل تعديل بيانات الحساب.", "warning")
        return redirect(url_for("provider_dashboard"))

    current_password = request.form.get("current_password") or ""
    new_username = (request.form.get("new_username") or "").strip()
    new_password = request.form.get("new_password") or ""
    confirm_password = request.form.get("confirm_password") or ""

    msess = mdb.get_master_session()
    admin = msess.query(mdb.ProviderAdmin).filter(
        func.lower(mdb.ProviderAdmin.username) == session.get("provider_username", "").lower()
    ).first() or msess.query(mdb.ProviderAdmin).first()

    if not admin or not mdb.verify_password(admin.password_hash, current_password):
        flash("كلمة المرور الحالية غير صحيحة.", "danger")
        return redirect(url_for("provider_dashboard"))

    if len(new_username) < 3:
        flash("اسم المستخدم الجديد يجب أن يكون 3 أحرف على الأقل.", "danger")
        return redirect(url_for("provider_dashboard"))

    if new_password:
        if len(new_password) < 8:
            flash("كلمة المرور الجديدة يجب أن تكون 8 أحرف على الأقل.", "danger")
            return redirect(url_for("provider_dashboard"))
        if new_password != confirm_password:
            flash("كلمة المرور الجديدة وتأكيدها غير متطابقين.", "danger")
            return redirect(url_for("provider_dashboard"))
        admin.password_hash = mdb.hash_password(new_password)

    admin.username = new_username
    admin.must_change_password = False
    admin.updated_at = datetime.utcnow()
    msess.commit()

    session["provider_username"] = admin.username
    session["provider_must_change"] = False
    flash("✅ تم تحديث اسم المستخدم وكلمة المرور لحساب المزود بنجاح!", "success")
    return redirect(url_for("provider_dashboard"))


@app.route("/provider/test-tenant-db", methods=["POST"])
@provider_required
def provider_test_tenant_db():
    data = request.get_json(silent=True) or request.form
    raw_uri = (data.get("tenant_db_uri") or "").strip()
    init_tables = str(data.get("init_tables", "true")).lower() in ("true", "1", "yes", "on")

    try:
        clean_url = mdb.normalize_db_url(raw_uri)
        if init_tables:
            info = init_tenant_database(clean_url)
            return jsonify({
                "ok": True,
                "message": f"✅ الاتصال ناجح وتمت تهيئة جداول الوكالة بنجاح! (المستخدمون الحاليون: {info['users_count']}، المشاريع: {info['projects_count']})",
            })
        else:
            kwargs = (
                {"poolclass": NullPool, "connect_args": {"check_same_thread": False}}
                if clean_url.startswith("sqlite")
                else {"pool_pre_ping": True, "connect_args": {"connect_timeout": 12}}
            )
            eng = create_engine(clean_url, **kwargs)
            try:
                with eng.connect() as conn:
                    conn.execute(text("SELECT 1"))
            finally:
                eng.dispose()
            return jsonify({"ok": True, "message": "✅ الاتصال بقاعدة بيانات الوكالة ناجح!"})
    except Exception as exc:
        return jsonify({"ok": False, "error": f"❌ تعذر الاتصال: {exc}"}), 400


@app.route("/provider/create-agency", methods=["POST"])
@provider_required
def provider_create_agency():
    if not mdb.is_master_configured():
        flash("يرجى ربط قاعدة بيانات المزود الرئيسية أولاً.", "danger")
        return redirect(url_for("provider_dashboard"))

    pm_username = (request.form.get("pm_username") or "").strip()
    temp_password = request.form.get("temp_password") or ""
    tenant_db_uri = (request.form.get("tenant_db_uri") or "").strip()
    expiry_str = (request.form.get("subscription_expiry") or "").strip()
    init_db_now = request.form.get("init_db_now") is not None

    if len(pm_username) < 3 or len(temp_password) < 8:
        flash("يجب أن يكون اسم دخول مدير المشروع 3 أحرف على الأقل، وكلمة المرور المؤقتة 8 أحرف على الأقل.", "danger")
        return redirect(url_for("provider_dashboard"))

    try:
        expiry_dt = datetime.strptime(expiry_str, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
    except ValueError:
        flash("تاريخ انتهاء الاشتراك غير صالح (استخدم الصيغة YYYY-MM-DD).", "danger")
        return redirect(url_for("provider_dashboard"))

    msess = mdb.get_master_session()
    dup_tenant = msess.query(mdb.Tenant).filter(
        func.lower(mdb.Tenant.pm_username) == pm_username.lower()
    ).first()
    dup_user = msess.query(mdb.TenantUserIndex).filter(
        func.lower(mdb.TenantUserIndex.username) == pm_username.lower()
    ).first()
    if dup_tenant or dup_user:
        flash(f'اسم الدخول "{pm_username}" مستخدم مسبقاً في النظام.', "danger")
        return redirect(url_for("provider_dashboard"))

    try:
        clean_uri = mdb.normalize_db_url(tenant_db_uri)
        pw_hash = mdb.hash_password(temp_password)
        encrypted_uri = mdb.encrypt_db_uri(clean_uri)

        users_count = 1
        projects_count = 0
        rows_used = 0
        if init_db_now:
            db_info = init_tenant_database(clean_uri, pm_username=pm_username, pm_password_hash=pw_hash)
            users_count = db_info["users_count"]
            projects_count = db_info["projects_count"]
            rows_used = db_info["rows_used"]

        new_tenant = mdb.Tenant(
            pm_username=pm_username,
            pm_password_hash=pw_hash,
            encrypted_db_uri=encrypted_uri,
            is_onboarded=False,
            status="active" if expiry_dt > datetime.utcnow() else "expired",
            subscription_expiry=expiry_dt,
        )
        msess.add(new_tenant)
        msess.flush()

        msess.add(
            mdb.TelemetrySummary(
                tenant_id=new_tenant.id,
                total_users_count=users_count,
                total_projects_count=projects_count,
                storage_or_rows_used=rows_used,
            )
        )
        msess.commit()
        flash(f'✅ تم إنشاء حساب الوكالة لمدير المشروع "{pm_username}" وتشفير رابط قاعدة البيانات (AES-256) وتهيئة الجداول بنجاح!', "success")
    except Exception as exc:
        msess.rollback()
        flash(f"❌ فشل إنشاء حساب الوكالة: {exc}", "danger")

    return redirect(url_for("provider_dashboard"))


@app.route("/provider/agency/<string:tenant_id>/toggle-status", methods=["POST"])
@provider_required
def provider_toggle_agency_status(tenant_id):
    msess = mdb.get_master_session()
    tenant = msess.query(mdb.Tenant).filter_by(id=tenant_id).first()
    if not tenant:
        flash("الوكالة غير موجودة.", "danger")
        return redirect(url_for("provider_dashboard"))

    if tenant.status == "active":
        tenant.status = "suspended"
        flash(f'⏸️ تم تعليق حساب الوكالة ({tenant.agency_name or tenant.pm_username}) فوراً.', "warning")
    else:
        if tenant.subscription_expiry <= datetime.utcnow():
            flash("انتهت صلاحية اشتراك هذه الوكالة. يرجى تمديد الاشتراك أولاً قبل تفعيل الحساب.", "warning")
            return redirect(url_for("provider_dashboard"))
        tenant.status = "active"
        flash(f'▶️ تم تفعيل حساب الوكالة ({tenant.agency_name or tenant.pm_username}).', "success")

    msess.commit()
    return redirect(url_for("provider_dashboard"))


@app.route("/provider/agency/<string:tenant_id>/extend", methods=["POST"])
@provider_required
def provider_extend_agency(tenant_id):
    msess = mdb.get_master_session()
    tenant = msess.query(mdb.Tenant).filter_by(id=tenant_id).first()
    if not tenant:
        flash("الوكالة غير موجودة.", "danger")
        return redirect(url_for("provider_dashboard"))

    add_days = request.form.get("add_days", type=int)
    new_expiry_str = (request.form.get("new_expiry") or "").strip()

    if new_expiry_str:
        try:
            tenant.subscription_expiry = datetime.strptime(new_expiry_str, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
        except ValueError:
            flash("صيغة التاريخ غير صالحة.", "danger")
            return redirect(url_for("provider_dashboard"))
    elif add_days and add_days > 0:
        base_dt = max(datetime.utcnow(), tenant.subscription_expiry or datetime.utcnow())
        tenant.subscription_expiry = base_dt + timedelta(days=add_days)
    else:
        flash("يرجى تحديد مدة التمديد أو التاريخ الجديد.", "warning")
        return redirect(url_for("provider_dashboard"))

    if tenant.subscription_expiry > datetime.utcnow() and tenant.status == "expired":
        tenant.status = "active"

    msess.commit()
    flash(f'📅 تم تحديث تاريخ انتهاء اشتراك ({tenant.agency_name or tenant.pm_username}) إلى {tenant.subscription_expiry.strftime("%Y-%m-%d")}.', "success")
    return redirect(url_for("provider_dashboard"))


@app.route("/provider/agency/<string:tenant_id>/reset-password", methods=["POST"])
@provider_required
def provider_reset_pm_password(tenant_id):
    msess = mdb.get_master_session()
    tenant = msess.query(mdb.Tenant).filter_by(id=tenant_id).first()
    if not tenant:
        flash("الوكالة غير موجودة.", "danger")
        return redirect(url_for("provider_dashboard"))

    new_pass = request.form.get("new_password") or ""
    if len(new_pass) < 8:
        flash("كلمة المرور المؤقتة يجب أن تكون 8 أحرف على الأقل.", "danger")
        return redirect(url_for("provider_dashboard"))

    pw_hash = mdb.hash_password(new_pass)
    tenant.pm_password_hash = pw_hash
    msess.commit()

    # محاولة المزامنة الفورية مع قاعدة بيانات الوكالة إن كانت متصلة
    try:
        plain_uri = mdb.decrypt_db_uri(tenant.encrypted_db_uri)
        init_tenant_database(plain_uri, pm_username=tenant.pm_username, pm_password_hash=pw_hash)
    except Exception:
        pass

    flash(f'🔑 تم إعادة تعيين كلمة مرور مدير المشروع ({tenant.pm_username}) بنجاح.', "success")
    return redirect(url_for("provider_dashboard"))


@app.route("/provider/agency/<string:tenant_id>/update-db", methods=["POST"])
@provider_required
def provider_update_agency_db(tenant_id):
    msess = mdb.get_master_session()
    tenant = msess.query(mdb.Tenant).filter_by(id=tenant_id).first()
    if not tenant:
        flash("الوكالة غير موجودة.", "danger")
        return redirect(url_for("provider_dashboard"))

    raw_uri = (request.form.get("tenant_db_uri") or "").strip()
    init_now = request.form.get("init_db_now") is not None
    try:
        clean_uri = mdb.normalize_db_url(raw_uri)
        if init_now:
            init_tenant_database(clean_uri, pm_username=tenant.pm_username, pm_password_hash=tenant.pm_password_hash)
        tenant.encrypted_db_uri = mdb.encrypt_db_uri(clean_uri)
        msess.commit()
        flash(f'🗄️ تم تحديث وتشفير رابط قاعدة البيانات للوكالة ({tenant.agency_name or tenant.pm_username}) بنجاح.', "success")
    except Exception as exc:
        msess.rollback()
        flash(f"❌ فشل تحديث قاعدة البيانات: {exc}", "danger")

    return redirect(url_for("provider_dashboard"))


@app.route("/provider/agency/<string:tenant_id>/delete", methods=["POST"])
@provider_required
def provider_delete_agency(tenant_id):
    msess = mdb.get_master_session()
    tenant = msess.query(mdb.Tenant).filter_by(id=tenant_id).first()
    if tenant:
        name = tenant.agency_name or tenant.pm_username
        msess.delete(tenant)
        msess.commit()
        flash(f'🗑️ تم حذف الوكالة ({name}) من سجل المزود.', "warning")
    return redirect(url_for("provider_dashboard"))


@app.route("/provider/ota/publish", methods=["POST"])
@provider_required
def provider_publish_ota():
    if not mdb.is_master_configured():
        flash("يرجى ربط قاعدة بيانات المزود الرئيسية أولاً.", "danger")
        return redirect(url_for("provider_dashboard"))

    version = (request.form.get("version") or "").strip().lstrip("vV")
    release_notes = (request.form.get("release_notes") or "").strip()
    download_url = (request.form.get("download_url") or "").strip()
    is_mandatory = request.form.get("is_mandatory") is not None

    if not version or not download_url:
        flash("يرجى إدخال رقم الإصدار ورابط تنزيل الحزمة.", "danger")
        return redirect(url_for("provider_dashboard"))

    parsed = urlparse(download_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        flash("رابط التنزيل يجب أن يكون رابط URL صالحاً يبدأ بـ https:// أو http://.", "danger")
        return redirect(url_for("provider_dashboard"))

    msess = mdb.get_master_session()
    existing = msess.query(mdb.AppRelease).filter_by(version=version).first()
    if existing:
        existing.release_notes = release_notes
        existing.download_url = download_url
        existing.is_mandatory = is_mandatory
        existing.created_at = datetime.utcnow()
    else:
        msess.add(
            mdb.AppRelease(
                version=version,
                release_notes=release_notes,
                download_url=download_url,
                is_mandatory=is_mandatory,
            )
        )
    msess.commit()
    flash(f'🚀 تم نشر التحديث v{version} وإتاحته لجميع الوكالات تلقائياً!', "success")
    return redirect(url_for("provider_dashboard"))


@app.route("/provider/ota/<int:release_id>/delete", methods=["POST"])
@provider_required
def provider_delete_ota(release_id):
    msess = mdb.get_master_session()
    rel = msess.query(mdb.AppRelease).filter_by(id=release_id).first()
    if rel:
        v = rel.version
        msess.delete(rel)
        msess.commit()
        flash(f'تم حذف الإصدار v{v} من سجل التحديثات.', "warning")
    return redirect(url_for("provider_dashboard"))


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", 7870))
    app.run(host=host, port=port, debug=False)
