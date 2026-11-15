import os
import sys
import csv
import io
import re
import json
import time
import shutil
import zipfile
import subprocess
import threading
import requests
from collections import defaultdict, deque
from datetime import datetime
from functools import wraps
from urllib.parse import urlparse, urljoin
from xml.sax.saxutils import escape
from flask import (
    Flask,
    render_template,
    redirect,
    url_for,
    request,
    flash,
    jsonify,
    send_file,
    session,
    g,
    has_request_context,
)
from werkzeug.middleware.proxy_fix import ProxyFix
from flask_sqlalchemy import SQLAlchemy
from flask_sqlalchemy.session import Session as FlaskSASession
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from flask_bcrypt import Bcrypt
from flask_wtf import CSRFProtect
from sqlalchemy import text, func, inspect, create_engine, event
from sqlalchemy.orm import Session as SASession
from sqlalchemy.pool import NullPool
from sqlalchemy.exc import OperationalError, IntegrityError
import master_db as mdb

from alignment_engine import (
    normalize_text,
    strip_ar_diacritics,
    term_key,
    pair_key,
    align_segments,
    extract_text_from_docx_bytes,
    process_docx_text_to_segments,
    parse_tmx_bytes,
    generate_tmx_file,
    extract_terms_via_ai,
)

# دعم تحميل ملف .env سواء في وضع التطوير أو داخل تطبيق Windows (.exe)
if getattr(sys, 'frozen', False):
    _base_dir = sys._MEIPASS
    _exe_dir = os.path.dirname(sys.executable)
else:
    _base_dir = os.path.dirname(os.path.abspath(__file__))
    _exe_dir = _base_dir

app = Flask(
    __name__,
    template_folder=os.path.join(_base_dir, 'templates'),
    static_folder=os.path.join(_base_dir, 'static'),
)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY') or 'lexterm-unified-enterprise-secret-2026'
app.config['USING_FALLBACK_SQLITE'] = False
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['MAX_CONTENT_LENGTH'] = 32 * 1024 * 1024  # 32MB لملفات Word الكبيرة
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {'pool_pre_ping': True}
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = os.environ.get('SESSION_COOKIE_SECURE', 'false').lower() == 'true'
app.config['WTF_CSRF_TIME_LIMIT'] = 3600 * 24


class TenantRoutingSession(FlaskSASession):
    """جلسة SQLAlchemy ذكية توجه الاستعلامات ديناميكياً لقاعدة بيانات الوكالة الحالية فقط في الذاكرة RAM."""

    def get_bind(self, mapper=None, clause=None, bind=None, **kwargs):
        if bind is not None:
            return bind
        if has_request_context():
            tenant_engine = getattr(g, 'tenant_engine', None)
            if tenant_engine is not None:
                return tenant_engine
        return super().get_bind(mapper=mapper, clause=clause, bind=bind, **kwargs)


db = SQLAlchemy(app, session_options={'class_': TenantRoutingSession})
bcrypt = Bcrypt(app)
login_manager = LoginManager(app)
login_manager.login_view = 'login'
csrf = CSRFProtect(app)

# محدد محاولات تسجيل الدخول (متوافق 100% مع PyInstaller بدون مكتبات خارجية تسبب تعطل .exe)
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


def is_safe_url(target):
    if not target:
        return False
    ref_url = urlparse(request.host_url)
    test_url = urlparse(urljoin(request.host_url, target))
    return test_url.scheme in ('http', 'https') and ref_url.netloc == test_url.netloc


@app.after_request
def add_security_headers(response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'SAMEORIGIN'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    return response


@app.errorhandler(OperationalError)
def handle_db_operational_error(err):
    db.session.rollback()
    if request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({
            "error": "تعذر الاتصال بقاعدة بيانات المنظمة. يرجى التحقق من اتصال الإنترنت والمحاولة مرة أخرى."
        }), 503
    return (
        render_template(
            'db_error.html',
            error_details="تعذر الاتصال بالخادم السحابي لقاعدة البيانات حالياً. يرجى التحقق من الاتصال بالإنترنت.",
        ),
        503,
    )


@app.route('/healthz')
def healthz():
    return jsonify({"status": "ok", "app": "lexterm-agency", "version": mdb.CURRENT_APP_VERSION}), 200


# =========================================================
# 1. الجداول (Database Models — Neon PostgreSQL Ready)
# =========================================================
class User(db.Model, UserMixin):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), unique=True, nullable=False)
    password = db.Column(db.String(255), nullable=False)
    # الأدوار الأربعة المعتمدة: pm | translator | reviewer | editor
    role = db.Column(db.String(20), nullable=False, default='translator')
    created_at = db.Column(db.DateTime, default=db.func.now())


class Task(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    translator_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    translator = db.relationship('User', backref=db.backref('assigned_tasks', lazy=True))

    # حفظ ملفات Word و TMX مباشرة داخل قاعدة البيانات Neon
    en_filename = db.Column(db.String(255), nullable=False)
    en_file_data = db.Column(db.LargeBinary, nullable=False)
    ar_filename = db.Column(db.String(255), nullable=False)
    ar_file_data = db.Column(db.LargeBinary, nullable=False)

    aligned_json = db.Column(db.Text, nullable=True)  # حفظ مسودة المحاذاة كـ JSON
    tmx_data = db.Column(db.LargeBinary, nullable=True)  # ملف الـ TMX المولد

    # الحالات: pending_alignment -> aligned -> pending_review -> completed
    status = db.Column(db.String(40), default='pending_alignment')
    created_at = db.Column(db.DateTime, default=db.func.now())
    updated_at = db.Column(db.DateTime, default=db.func.now(), onupdate=db.func.now())


class Term(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    en = db.Column(db.String(255), nullable=False)
    ar = db.Column(db.String(255), nullable=True)
    definition = db.Column(db.Text, nullable=True)
    subject_field = db.Column(db.String(150), nullable=True, default="قانون عام")
    source_text_en = db.Column(db.Text, nullable=True)
    source_text_ar = db.Column(db.Text, nullable=True)
    task_id = db.Column(db.Integer, db.ForeignKey('task.id', ondelete='SET NULL'), nullable=True)
    task = db.relationship('Task', backref=db.backref('extracted_terms', lazy=True))
    date = db.Column(db.DateTime, default=db.func.now())
    # الحالات: pending (عند المراجع) | approved (في القاموس المحفوظ لدى المحرر ومدير المشروع)
    status = db.Column(db.String(50), default='pending')
    created_at = db.Column(db.DateTime, server_default=db.func.now())


class Setting(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(50), unique=True, nullable=False)
    value = db.Column(db.Text, nullable=True)


_TENANT_ENGINES = {}
_INITIALIZED_TENANT_SCHEMAS = set()
_tenant_engine_lock = threading.Lock()


def init_tenant_db_schema(engine):
    """إنشاء وتحديث جداول قاعدة بيانات الوكالة (Tenant DB) دون الحاجة لأي تهيئة يدوية من العميل."""
    db.metadata.create_all(bind=engine)
    try:
        if engine.name != 'sqlite':
            inspector = inspect(engine)
            if 'term' in inspector.get_table_names():
                existing_cols = {col['name'] for col in inspector.get_columns('term')}
                alter_stmts = []
                if 'subject_field' not in existing_cols:
                    alter_stmts.append("ALTER TABLE term ADD COLUMN IF NOT EXISTS subject_field VARCHAR(150) DEFAULT 'قانون عام';")
                if 'source_text_en' not in existing_cols:
                    alter_stmts.append("ALTER TABLE term ADD COLUMN IF NOT EXISTS source_text_en TEXT;")
                if 'source_text_ar' not in existing_cols:
                    alter_stmts.append("ALTER TABLE term ADD COLUMN IF NOT EXISTS source_text_ar TEXT;")
                if 'task_id' not in existing_cols:
                    alter_stmts.append("ALTER TABLE term ADD COLUMN IF NOT EXISTS task_id INTEGER;")
                if 'date' not in existing_cols:
                    alter_stmts.append("ALTER TABLE term ADD COLUMN IF NOT EXISTS date TIMESTAMP DEFAULT CURRENT_TIMESTAMP;")
                if 'created_at' not in existing_cols:
                    alter_stmts.append("ALTER TABLE term ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP;")
                if alter_stmts:
                    with engine.begin() as conn:
                        for stmt in alter_stmts:
                            conn.execute(text(stmt))
    except Exception:
        pass


def get_tenant_engine(tenant_id: str, encrypted_db_uri: str):
    """فك تشفير رابط قاعدة بيانات الوكالة في الذاكرة RAM فقط وإنشاء/استرجاع تجمع الاتصالات (Pool)."""
    with _tenant_engine_lock:
        cached = _TENANT_ENGINES.get(tenant_id)
        if cached and cached[0] == encrypted_db_uri:
            engine = cached[1]
            if tenant_id not in _INITIALIZED_TENANT_SCHEMAS:
                init_tenant_db_schema(engine)
                _INITIALIZED_TENANT_SCHEMAS.add(tenant_id)
            return engine

        # إغلاق المحرك القديم إذا تم تحديث رابط قاعدة بيانات الوكالة من المزود
        if cached:
            try:
                cached[1].dispose()
            except Exception:
                pass
            _INITIALIZED_TENANT_SCHEMAS.discard(tenant_id)

        plain_uri = mdb.normalize_db_url(mdb.decrypt_db_uri(encrypted_db_uri))
        if plain_uri.startswith('sqlite'):
            engine = create_engine(
                plain_uri,
                poolclass=NullPool,
                connect_args={'check_same_thread': False},
            )
        elif plain_uri.startswith('postgresql'):
            engine = create_engine(
                plain_uri,
                pool_pre_ping=True,
                pool_recycle=240,
                pool_size=5,
                max_overflow=10,
                connect_args={
                    'connect_timeout': 15,
                    'keepalives': 1,
                    'keepalives_idle': 30,
                    'keepalives_interval': 10,
                    'keepalives_count': 5,
                },
            )
        else:
            engine = create_engine(plain_uri, pool_pre_ping=True)

        init_tenant_db_schema(engine)
        _TENANT_ENGINES[tenant_id] = (encrypted_db_uri, engine)
        _INITIALIZED_TENANT_SCHEMAS.add(tenant_id)
        return engine


def sync_tenant_telemetry_now(tenant_id: str | None = None, tenant_engine=None):
    """إرسال إحصاءات الاستخدام (أعداد فقط بدون أي نصوص) إلى قاعدة بيانات المزود."""
    tid = tenant_id or (getattr(g, 'current_tenant_id', None) if has_request_context() else None)
    eng = tenant_engine or (getattr(g, 'tenant_engine', None) if has_request_context() else None)
    if not tid or eng is None:
        return
    try:
        with SASession(bind=eng) as tsess:
            users_count = tsess.query(User).count()
            tasks_count = tsess.query(Task).count()
            terms_count = tsess.query(Term).count()
            rows_used = tasks_count + terms_count

        msess = mdb.get_master_session()
        summary = msess.query(mdb.TelemetrySummary).filter_by(tenant_id=tid).first()
        if not summary:
            summary = mdb.TelemetrySummary(
                tenant_id=tid,
                total_users_count=users_count,
                total_projects_count=tasks_count,
                storage_or_rows_used=rows_used,
            )
            msess.add(summary)
        else:
            summary.total_users_count = users_count
            summary.total_projects_count = tasks_count
            summary.storage_or_rows_used = rows_used
            summary.updated_at = datetime.utcnow()
        msess.commit()
    except Exception:
        pass


@event.listens_for(User, "after_insert")
def _sync_user_index_after_insert(mapper, connection, target):
    if target.role == 'pm':
        return
    if not (has_request_context() and getattr(g, 'current_tenant_id', None)):
        return
    try:
        msess = mdb.get_master_session()
        uname = (target.username or '').strip().lower()
        existing = msess.query(mdb.TenantUserIndex).filter(
            func.lower(mdb.TenantUserIndex.username) == uname
        ).first()
        if existing:
            existing.tenant_id = g.current_tenant_id
            existing.role = target.role
        else:
            msess.add(
                mdb.TenantUserIndex(
                    username=uname,
                    tenant_id=g.current_tenant_id,
                    role=target.role,
                )
            )
        msess.commit()
    except Exception:
        pass


@event.listens_for(User, "after_delete")
def _sync_user_index_after_delete(mapper, connection, target):
    if target.role == 'pm':
        return
    if not (has_request_context() and getattr(g, 'current_tenant_id', None)):
        return
    try:
        msess = mdb.get_master_session()
        uname = (target.username or '').strip().lower()
        msess.query(mdb.TenantUserIndex).filter(
            func.lower(mdb.TenantUserIndex.username) == uname,
            mdb.TenantUserIndex.tenant_id == g.current_tenant_id,
        ).delete(synchronize_session=False)
        msess.commit()
    except Exception:
        pass


@app.before_request
def bind_tenant_context_and_guard():
    g.tenant_engine = None
    g.current_tenant_id = None
    g.agency_name = ''
    g.pm_full_name = ''
    g.is_onboarded = True

    if request.endpoint in ('static', 'healthz', 'ota_check', 'ota_update', None):
        return

    tenant_id = session.get('tenant_id')
    if tenant_id and mdb.is_master_configured():
        try:
            msess = mdb.get_master_session()
            tenant = msess.query(mdb.Tenant).filter_by(id=tenant_id).first()
            now = datetime.utcnow()
            if not tenant or tenant.status != 'active' or tenant.subscription_expiry <= now:
                if tenant and tenant.status == 'active' and tenant.subscription_expiry <= now:
                    tenant.status = 'expired'
                    msess.commit()
                session.pop('tenant_id', None)
                logout_user()
                flash('تم تعليق الحساب أو انتهت صلاحية الاشتراك الخاص بالمنظمة. يرجى التواصل مع مزود الخدمة.', 'danger')
                if request.endpoint != 'login':
                    return redirect(url_for('login'))
                return

            engine = get_tenant_engine(tenant.id, tenant.encrypted_db_uri)
            g.tenant_engine = engine
            g.current_tenant_id = tenant.id
            g.agency_name = tenant.agency_name or ''
            g.pm_full_name = tenant.pm_full_name or ''
            g.is_onboarded = bool(tenant.is_onboarded)
            db.session.remove()

            if (
                tenant.last_active_at is None
                or (now - tenant.last_active_at).total_seconds() > 60
                or tenant.client_version != mdb.CURRENT_APP_VERSION
            ):
                tenant.last_active_at = now
                tenant.client_version = mdb.CURRENT_APP_VERSION
                msess.commit()
        except Exception:
            if request.endpoint != 'login':
                flash('تعذر التحقق من ترخيص المنظمة والاتصال بالخدمة السحابية.', 'danger')
                return redirect(url_for('login'))

    # منع تعارض أسماء المستخدمين عبر الوكالات قبل إنشاء أي حساب فرعي جديد
    if request.endpoint == 'pm_create_user' and request.method == 'POST':
        candidate = (request.form.get('username') or '').strip()
        if candidate and mdb.is_master_configured():
            try:
                msess = mdb.get_master_session()
                pm_conflict = msess.query(mdb.Tenant).filter(
                    func.lower(mdb.Tenant.pm_username) == candidate.lower()
                ).first()
                idx_conflict = msess.query(mdb.TenantUserIndex).filter(
                    func.lower(mdb.TenantUserIndex.username) == candidate.lower()
                ).first()
                if pm_conflict or idx_conflict:
                    flash('اسم المستخدم هذا مسجل مسبقاً في المنظومة. يرجى اختيار اسم مستخدم فريد.', 'danger')
                    return redirect(url_for('pm_dashboard'))
            except Exception:
                pass

    # إجبار مدير المشروع على إكمال شاشة الإعداد لأول مرة (Onboarding Lock)
    if (
        g.current_tenant_id
        and current_user.is_authenticated
        and current_user.role == 'pm'
        and not g.is_onboarded
        and request.endpoint not in ('onboarding', 'logout', 'login')
    ):
        return redirect(url_for('onboarding'))


@app.after_request
def sync_telemetry_after_mutation(response):
    if (
        request.method == 'POST'
        and response.status_code < 400
        and request.endpoint not in ('login', 'logout', 'ota_update', 'ota_check', None)
        and getattr(g, 'current_tenant_id', None)
        and getattr(g, 'tenant_engine', None) is not None
    ):
        if request.endpoint in ('pm_create_user', 'pm_delete_user'):
            try:
                with SASession(bind=g.tenant_engine) as tsess:
                    current_sub_users = {
                        (u.username or '').strip().lower(): u.role
                        for u in tsess.query(User).filter(User.role != 'pm').all()
                    }
                msess = mdb.get_master_session()
                existing_idx = msess.query(mdb.TenantUserIndex).filter_by(tenant_id=g.current_tenant_id).all()
                existing_map = {r.username.lower(): r for r in existing_idx}
                for uname, row in existing_map.items():
                    if uname not in current_sub_users:
                        msess.delete(row)
                for uname, urole in current_sub_users.items():
                    if uname and uname not in existing_map:
                        msess.add(mdb.TenantUserIndex(username=uname, tenant_id=g.current_tenant_id, role=urole))
                msess.commit()
            except Exception:
                pass
        sync_tenant_telemetry_now()
    return response


@app.teardown_appcontext
def cleanup_master_db_session(exception=None):
    mdb.close_master_session()


@app.context_processor
def inject_saas_context():
    return {
        'current_app_version': mdb.CURRENT_APP_VERSION,
        'agency_name': getattr(g, 'agency_name', '') if has_request_context() else '',
        'pm_full_name': getattr(g, 'pm_full_name', '') if has_request_context() else '',
        'is_onboarded': getattr(g, 'is_onboarded', True) if has_request_context() else True,
        'master_configured': mdb.is_master_configured(),
    }


@login_manager.user_loader
def load_user(user_id):
    if not (has_request_context() and getattr(g, 'tenant_engine', None) is not None):
        return None
    try:
        return db.session.get(User, int(user_id))
    except Exception:
        return None


def role_required(*roles):
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if not current_user.is_authenticated:
                return redirect(url_for('login'))
            if current_user.role not in roles:
                flash('غير مصرح لك بالوصول إلى هذه الصفحة.', 'danger')
                return redirect(url_for('index'))
            return f(*args, **kwargs)
        return decorated_function
    return decorator


def get_ai_config():
    api_key_setting = Setting.query.filter_by(key='ai_api_key').first()
    model_setting = Setting.query.filter_by(key='ai_model').first()
    api_key = (
        (api_key_setting.value if api_key_setting and api_key_setting.value else '')
        or os.getenv('OPENROUTER_API_KEY', '')
        or os.getenv('GROQ_API_KEY', '')
    )
    model = model_setting.value if model_setting and model_setting.value else 'google/gemini-2.5-flash'
    return api_key, model


def sanitize_excel_cell(value):
    if value is None:
        return ""
    val_str = str(value)
    if val_str and val_str[0] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + val_str
    return val_str


def clean_xml_text(value):
    if not value:
        return ""
    return re.sub(r'[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]', '', str(value))


def update_task_completion_status(task_id):
    if not task_id:
        return
    task = db.session.get(Task, int(task_id))
    if not task:
        return
    remaining_pending = Term.query.filter_by(task_id=task.id, status='pending').count()
    if remaining_pending == 0 and task.status == 'pending_review':
        task.status = 'completed'
        db.session.commit()


# =========================================================
# 2. التوجيه الموحد وتسجيل الدخول (Unified Auth & Routing)
# =========================================================
@app.route('/')
@login_required
def index():
    if current_user.role == 'pm':
        return redirect(url_for('pm_dashboard'))
    elif current_user.role == 'translator':
        return redirect(url_for('translator_workspace'))
    elif current_user.role == 'reviewer':
        return redirect(url_for('reviewer_dashboard'))
    elif current_user.role == 'editor':
        return redirect(url_for('editor_dashboard'))
    return redirect(url_for('dictionary'))


@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        if current_user.role == 'pm' and not getattr(g, 'is_onboarded', True):
            return redirect(url_for('onboarding'))
        return redirect(url_for('index'))

    master_ready = mdb.is_master_configured()
    if request.method == 'POST':
        client_ip = request.remote_addr or '127.0.0.1'
        if _is_rate_limited(client_ip):
            flash('تم تجاوز عدد محاولات الدخول المسموح بها. يرجى الانتظار دقيقة والمحاولة مجدداً.', 'danger')
            return render_template('login.html', master_configured=master_ready), 429

        if not master_ready:
            flash('هذه النسخة غير مربوطة بخادم المزود الرئيسي بعد. يرجى التواصل مع مزود الخدمة.', 'danger')
            return render_template('login.html', master_configured=False), 503

        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        if not username or not password:
            flash('يرجى إدخال اسم المستخدم وكلمة المرور.', 'danger')
            return render_template('login.html', master_configured=True)

        msess = mdb.get_master_session()
        now = datetime.utcnow()

        # 1. التحقق أولاً من حسابات مديري المشاريع (PM) في قاعدة بيانات المزود
        tenant = msess.query(mdb.Tenant).filter(func.lower(mdb.Tenant.pm_username) == username.lower()).first()
        if tenant:
            if not bcrypt.check_password_hash(tenant.pm_password_hash, password):
                flash('اسم المستخدم أو كلمة المرور غير صحيحة.', 'danger')
                return render_template('login.html', master_configured=True)

            if tenant.status == 'suspended':
                flash('تم تعليق حساب المنظمة مؤقتاً. يرجى التواصل مع مزود الخدمة.', 'danger')
                return render_template('login.html', master_configured=True), 403

            if tenant.status != 'active' or tenant.subscription_expiry <= now:
                if tenant.status == 'active' and tenant.subscription_expiry <= now:
                    tenant.status = 'expired'
                    msess.commit()
                flash('انتهت صلاحية اشتراك هذه المنظمة. يرجى التواصل مع مزود الخدمة لتجديد الاشتراك.', 'danger')
                return render_template('login.html', master_configured=True), 403

            tenant_engine = get_tenant_engine(tenant.id, tenant.encrypted_db_uri)
            g.tenant_engine = tenant_engine
            g.current_tenant_id = tenant.id
            g.agency_name = tenant.agency_name or ''
            g.pm_full_name = tenant.pm_full_name or ''
            g.is_onboarded = bool(tenant.is_onboarded)
            db.session.remove()

            # مزامنة حساب مدير المشروع داخل قاعدة بيانات الوكالة تلقائياً
            user = User.query.filter(func.lower(User.username) == tenant.pm_username.lower()).first()
            if not user:
                user = User.query.filter_by(role='pm').first()
            if not user:
                user = User(username=tenant.pm_username, password=tenant.pm_password_hash, role='pm')
                db.session.add(user)
            else:
                user.username = tenant.pm_username
                user.password = tenant.pm_password_hash
                user.role = 'pm'
            db.session.commit()

            session['tenant_id'] = tenant.id
            tenant.last_active_at = now
            tenant.client_version = mdb.CURRENT_APP_VERSION
            msess.commit()

            login_user(user)
            sync_tenant_telemetry_now(tenant.id, tenant_engine)
            if not tenant.is_onboarded:
                return redirect(url_for('onboarding'))
            return redirect(url_for('index'))

        # 2. التحقق من المستخدمين الفرعيين (مترجم / مراجع / محرر) عبر فهرس المزود
        user_idx = msess.query(mdb.TenantUserIndex).filter(
            func.lower(mdb.TenantUserIndex.username) == username.lower()
        ).first()
        if user_idx and user_idx.tenant:
            tenant = user_idx.tenant
            if tenant.status == 'suspended':
                flash('تم تعليق حساب المنظمة التابع لها هذا المستخدم. يرجى مراجعة مدير المشروع.', 'danger')
                return render_template('login.html', master_configured=True), 403

            if tenant.status != 'active' or tenant.subscription_expiry <= now:
                if tenant.status == 'active' and tenant.subscription_expiry <= now:
                    tenant.status = 'expired'
                    msess.commit()
                flash('انتهت صلاحية اشتراك المنظمة. يرجى تجديد الاشتراك لتتمكن من الدخول.', 'danger')
                return render_template('login.html', master_configured=True), 403

            tenant_engine = get_tenant_engine(tenant.id, tenant.encrypted_db_uri)
            g.tenant_engine = tenant_engine
            g.current_tenant_id = tenant.id
            g.agency_name = tenant.agency_name or ''
            g.pm_full_name = tenant.pm_full_name or ''
            g.is_onboarded = bool(tenant.is_onboarded)
            db.session.remove()

            user = User.query.filter(func.lower(User.username) == username.lower()).first()
            if user and bcrypt.check_password_hash(user.password, password):
                session['tenant_id'] = tenant.id
                tenant.last_active_at = now
                tenant.client_version = mdb.CURRENT_APP_VERSION
                msess.commit()

                login_user(user)
                sync_tenant_telemetry_now(tenant.id, tenant_engine)
                return redirect(url_for('index'))

        flash('اسم المستخدم أو كلمة المرور غير صحيحة.', 'danger')
    return render_template('login.html', master_configured=master_ready)


@app.route('/logout', methods=['GET', 'POST'])
@login_required
def logout():
    logout_user()
    session.pop('tenant_id', None)
    db.session.remove()
    return redirect(url_for('login'))


@app.route('/account/password', methods=['GET', 'POST'])
@login_required
def change_password():
    if request.method == 'POST':
        current_password = request.form.get('current_password', '')
        new_password = request.form.get('new_password', '')
        confirm_password = request.form.get('confirm_password', '')

        if not bcrypt.check_password_hash(current_user.password, current_password):
            flash('كلمة المرور الحالية غير صحيحة.', 'danger')
        elif len(new_password) < 8:
            flash('كلمة المرور الجديدة يجب أن تتكون من 8 أحرف على الأقل.', 'danger')
        elif new_password != confirm_password:
            flash('كلمة المرور الجديدة وتأكيدها غير متطابقين.', 'danger')
        else:
            new_hash = bcrypt.generate_password_hash(new_password).decode('utf-8')
            current_user.password = new_hash
            db.session.commit()
            if current_user.role == 'pm' and getattr(g, 'current_tenant_id', None):
                try:
                    msess = mdb.get_master_session()
                    tenant = msess.query(mdb.Tenant).filter_by(id=g.current_tenant_id).first()
                    if tenant:
                        tenant.pm_password_hash = new_hash
                        msess.commit()
                except Exception:
                    pass
            flash('تم تغيير كلمة المرور بنجاح!', 'success')
            return redirect(url_for('index'))
    return render_template('change_password.html')


# =========================================================
# 3. لوحة مدير المشروع (1- Project Manager)
# =========================================================
@app.route('/pm', methods=['GET'])
@login_required
@role_required('pm')
def pm_dashboard():
    translators = User.query.filter_by(role='translator').order_by(User.username).all()
    all_users = User.query.order_by(User.role, User.username).all()
    tasks = Task.query.order_by(Task.created_at.desc()).all()

    pending_tasks_count = Task.query.filter(Task.status != 'completed').count()
    completed_tasks_count = Task.query.filter_by(status='completed').count()
    pending_terms_count = Term.query.filter_by(status='pending').count()
    approved_terms_count = Term.query.filter_by(status='approved').count()

    api_key, current_model = get_ai_config()

    return render_template(
        'pm_dashboard.html',
        translators=translators,
        all_users=all_users,
        tasks=tasks,
        pending_tasks_count=pending_tasks_count,
        completed_tasks_count=completed_tasks_count,
        pending_terms_count=pending_terms_count,
        approved_terms_count=approved_terms_count,
        has_api_key=bool(api_key),
        current_model=current_model,
        using_fallback_sqlite=app.config.get('USING_FALLBACK_SQLITE', False),
    )


@app.route('/pm/create-task', methods=['POST'])
@login_required
@role_required('pm')
def pm_create_task():
    title = request.form.get('title', '').strip()
    description = request.form.get('description', '').strip()
    translator_id = request.form.get('translator_id', type=int)
    en_file = request.files.get('en_file')
    ar_file = request.files.get('ar_file')

    if not title or not translator_id or not en_file or not ar_file:
        flash('يرجى إدخال عنوان المهمة واختيار المترجم ورفع ملفي Word (الإنجليزي والعربي).', 'danger')
        return redirect(url_for('pm_dashboard'))

    if not en_file.filename.lower().endswith('.docx') or not ar_file.filename.lower().endswith('.docx'):
        flash('يجب أن يكون الملفان المرفوعان بصيغة Word (.docx).', 'danger')
        return redirect(url_for('pm_dashboard'))

    en_bytes = en_file.read()
    ar_bytes = ar_file.read()

    # التحقق من سلامة ملفي Word واستخراج النصوص
    text_en, notes_en = extract_text_from_docx_bytes(en_bytes)
    text_ar, notes_ar = extract_text_from_docx_bytes(ar_bytes)

    if any(n.startswith("ERROR:") for n in notes_en):
        flash(f'ملف Word الإنجليزي غير صالح: {notes_en[0]}', 'danger')
        return redirect(url_for('pm_dashboard'))
    if any(n.startswith("ERROR:") for n in notes_ar):
        flash(f'ملف Word العربي غير صالح: {notes_ar[0]}', 'danger')
        return redirect(url_for('pm_dashboard'))

    segs_en = process_docx_text_to_segments(text_en)
    segs_ar = process_docx_text_to_segments(text_ar)

    if not segs_en or not segs_ar:
        flash('أحد ملفي Word المرفوعين لا يحتوي على نصوص قابلة للقراءة والمحاذاة.', 'warning')
        return redirect(url_for('pm_dashboard'))

    initial_aligned = align_segments(segs_en, segs_ar)
    aligned_list = [{"en": e, "ar": a} for e, a in initial_aligned]

    new_task = Task(
        title=title,
        description=description,
        translator_id=translator_id,
        en_filename=en_file.filename,
        en_file_data=en_bytes,
        ar_filename=ar_file.filename,
        ar_file_data=ar_bytes,
        aligned_json=json.dumps(aligned_list, ensure_ascii=False),
        status='pending_alignment',
    )
    db.session.add(new_task)
    db.session.commit()
    flash(f'تم إرسال المهمة "{title}" ({len(aligned_list)} وحدة محاذاة أولية) إلى حساب المترجم بنجاح!', 'success')
    return redirect(url_for('pm_dashboard'))


@app.route('/pm/reassign-task/<int:task_id>', methods=['POST'])
@login_required
@role_required('pm')
def pm_reassign_task(task_id):
    task = db.session.get(Task, task_id)
    new_translator_id = request.form.get('translator_id', type=int)
    translator = db.session.get(User, new_translator_id) if new_translator_id else None
    if not task or not translator or translator.role != 'translator':
        flash('تعذر إعادة إسناد المهمة؛ يرجى اختيار مترجم صالح.', 'danger')
        return redirect(url_for('pm_dashboard'))
    task.translator_id = translator.id
    db.session.commit()
    flash(f'تم نقل المهمة "{task.title}" إلى المترجم "{translator.username}" بنجاح.', 'success')
    return redirect(url_for('pm_dashboard'))


@app.route('/pm/delete-task/<int:task_id>', methods=['POST'])
@login_required
@role_required('pm')
def pm_delete_task(task_id):
    task = db.session.get(Task, task_id)
    if task:
        # حذف المصطلحات المعلقة فقط، وفك ارتباط المصطلحات المعتمدة لكي تبقى محفوظة في القاموس دون خطأ ForeignKey
        Term.query.filter_by(task_id=task.id, status='pending').delete(synchronize_session=False)
        Term.query.filter_by(task_id=task.id, status='approved').update(
            {Term.task_id: None}, synchronize_session=False
        )
        db.session.delete(task)
        db.session.commit()
        flash('تم حذف المهمة بنجاح (مع الاحتفاظ بأي مصطلحات معتمدة سابقة في القاموس).', 'warning')
    return redirect(url_for('pm_dashboard'))


@app.route('/pm/create-user', methods=['POST'])
@login_required
@role_required('pm')
def pm_create_user():
    username = request.form.get('username', '').strip()
    password = request.form.get('password', '')
    role = request.form.get('role', 'translator').strip()

    if role not in ('translator', 'reviewer', 'editor'):
        flash('نوع الدور غير صالح (المسموح: مترجم، مراجع، محرر؛ مدير المشروع شخص واحد فقط).', 'danger')
        return redirect(url_for('pm_dashboard'))

    if len(username) < 3 or len(password) < 8:
        flash('اسم المستخدم 3 أحرف على الأقل وكلمة المرور 8 أحرف على الأقل.', 'danger')
        return redirect(url_for('pm_dashboard'))

    if User.query.filter(func.lower(User.username) == username.lower()).first():
        flash('اسم المستخدم موجود مسبقاً.', 'warning')
        return redirect(url_for('pm_dashboard'))

    pw_hash = bcrypt.generate_password_hash(password).decode('utf-8')
    db.session.add(User(username=username, password=pw_hash, role=role))
    db.session.commit()
    flash(f'تم إنشاء حساب "{username}" بدور ({role}) بنجاح!', 'success')
    return redirect(url_for('pm_dashboard'))


@app.route('/pm/reset-password/<int:user_id>', methods=['POST'])
@login_required
@role_required('pm')
def pm_reset_password(user_id):
    user = db.session.get(User, user_id)
    new_pw = request.form.get('new_password', '')
    if not user or len(new_pw) < 8:
        flash('كلمة المرور الجديدة يجب أن تكون 8 أحرف على الأقل.', 'danger')
        return redirect(url_for('pm_dashboard'))
    user.password = bcrypt.generate_password_hash(new_pw).decode('utf-8')
    db.session.commit()
    flash(f'تم تحديث كلمة مرور المستخدم "{user.username}" بنجاح.', 'success')
    return redirect(url_for('pm_dashboard'))


@app.route('/pm/delete-user/<int:user_id>', methods=['POST'])
@login_required
@role_required('pm')
def pm_delete_user(user_id):
    user = db.session.get(User, user_id)
    if not user or user.role == 'pm':
        flash('لا يمكن حذف حساب مدير المشروع الرئيسي.', 'danger')
        return redirect(url_for('pm_dashboard'))
    if Task.query.filter_by(translator_id=user.id).count() > 0:
        flash('لا يمكن حذف هذا المترجم لوجود مهام مسندة إليه. يمكنك نقل مهامه لمترجم آخر أو حذفها أولاً.', 'warning')
        return redirect(url_for('pm_dashboard'))
    db.session.delete(user)
    db.session.commit()
    flash(f'تم حذف حساب "{user.username}".', 'info')
    return redirect(url_for('pm_dashboard'))


@app.route('/pm/save-ai-settings', methods=['POST'])
@login_required
@role_required('pm')
def pm_save_ai_settings():
    api_key = request.form.get('ai_api_key', '').strip()
    selected_model = request.form.get('ai_model', 'google/gemini-2.5-flash').strip()

    if api_key:
        s_key = Setting.query.filter_by(key='ai_api_key').first()
        if not s_key:
            db.session.add(Setting(key='ai_api_key', value=api_key))
        else:
            s_key.value = api_key

    s_model = Setting.query.filter_by(key='ai_model').first()
    if not s_model:
        db.session.add(Setting(key='ai_model', value=selected_model))
    else:
        s_model.value = selected_model

    db.session.commit()
    flash('تم حفظ إعدادات الذكاء الاصطناعي للمنظومة بنجاح!', 'success')
    return redirect(url_for('pm_dashboard'))


def _write_env_database_url(clean_url: str):
    """تحديث أو إنشاء ملف .env مع الحفاظ على بقية المتغيرات الموجودة"""
    target_paths = [os.path.join(_exe_dir, '.env')]
    if os.path.abspath(_base_dir) != os.path.abspath(_exe_dir) and not getattr(sys, 'frozen', False):
        target_paths.append(os.path.join(_base_dir, '.env'))

    example_path = os.path.join(_base_dir, '.env.example')
    for env_path in target_paths:
        lines = []
        if os.path.exists(env_path):
            with open(env_path, 'r', encoding='utf-8') as f:
                lines = f.read().splitlines()
        elif os.path.exists(example_path):
            with open(example_path, 'r', encoding='utf-8') as f:
                lines = f.read().splitlines()

        updated = False
        new_lines = []
        for line in lines:
            if re.match(r'^\s*DATABASE_URL\s*=', line):
                new_lines.append(f'DATABASE_URL={clean_url}')
                updated = True
            else:
                new_lines.append(line)
        if not updated:
            new_lines.insert(0, f'DATABASE_URL={clean_url}')

        with open(env_path, 'w', encoding='utf-8') as f:
            f.write('\n'.join(new_lines) + '\n')


@app.route('/onboarding', methods=['GET', 'POST'])
@login_required
@role_required('pm')
def onboarding():
    msess = mdb.get_master_session()
    tenant = msess.query(mdb.Tenant).filter_by(id=g.current_tenant_id).first()
    if not tenant:
        logout_user()
        session.pop('tenant_id', None)
        return redirect(url_for('login'))

    if request.method == 'POST':
        agency_name = (request.form.get('agency_name') or '').strip()
        pm_full_name = (request.form.get('pm_full_name') or '').strip()
        new_password = request.form.get('new_password') or ''
        confirm_password = request.form.get('confirm_password') or ''

        if not agency_name or not pm_full_name:
            flash('يرجى إدخال اسم الوكالة/الشركة والاسم الكامل لمدير المشروع.', 'danger')
            return render_template('onboarding.html', tenant=tenant)

        if new_password:
            if len(new_password) < 8:
                flash('كلمة المرور الجديدة يجب أن تتكون من 8 أحرف على الأقل.', 'danger')
                return render_template('onboarding.html', tenant=tenant)
            if new_password != confirm_password:
                flash('كلمة المرور الجديدة وتأكيدها غير متطابقين.', 'danger')
                return render_template('onboarding.html', tenant=tenant)
            new_hash = bcrypt.generate_password_hash(new_password).decode('utf-8')
            tenant.pm_password_hash = new_hash
            current_user.password = new_hash
            db.session.commit()

        tenant.agency_name = agency_name
        tenant.pm_full_name = pm_full_name
        tenant.is_onboarded = True
        msess.commit()

        # حفظ بيانات هوية الوكالة محلياً في جدول إعدادات الوكالة
        for key, val in [('agency_name', agency_name), ('pm_full_name', pm_full_name)]:
            s = Setting.query.filter_by(key=key).first()
            if s:
                s.value = val
            else:
                db.session.add(Setting(key=key, value=val))
        db.session.commit()

        g.agency_name = agency_name
        g.pm_full_name = pm_full_name
        g.is_onboarded = True
        sync_tenant_telemetry_now(tenant.id, g.tenant_engine)

        flash(f'مرحباً بك يا {pm_full_name}! تم تجهيز مساحة العمل لـ «{agency_name}» بنجاح.', 'success')
        return redirect(url_for('pm_dashboard'))

    return render_template('onboarding.html', tenant=tenant)


@app.route('/api/ota-check', methods=['GET'])
def ota_check():
    if not mdb.is_master_configured():
        return jsonify({
            'update_available': False,
            'current_version': mdb.CURRENT_APP_VERSION,
            'master_configured': False,
        })
    try:
        msess = mdb.get_master_session()
        releases = msess.query(mdb.AppRelease).all()
        if not releases:
            return jsonify({
                'update_available': False,
                'current_version': mdb.CURRENT_APP_VERSION,
            })

        latest = max(
            releases,
            key=lambda r: (
                tuple(int(''.join(c for c in p if c.isdigit()) or 0) for p in (r.version or '0').lstrip('vV').split('.')),
                r.id,
            ),
        )
        if mdb.compare_versions(latest.version, mdb.CURRENT_APP_VERSION) > 0:
            return jsonify({
                'update_available': True,
                'current_version': mdb.CURRENT_APP_VERSION,
                'latest_version': latest.version,
                'release_notes': latest.release_notes or '',
                'download_url': latest.download_url,
                'is_mandatory': bool(latest.is_mandatory),
            })
        return jsonify({
            'update_available': False,
            'current_version': mdb.CURRENT_APP_VERSION,
        })
    except Exception as exc:
        return jsonify({
            'update_available': False,
            'current_version': mdb.CURRENT_APP_VERSION,
            'error': str(exc),
        })


@app.route('/api/ota-update', methods=['POST'])
@csrf.exempt
def ota_update():
    if not mdb.is_master_configured():
        return jsonify({'error': 'خادم التحديثات غير مهيأ بعد.'}), 400
    try:
        msess = mdb.get_master_session()
        releases = msess.query(mdb.AppRelease).all()
        if not releases:
            return jsonify({'error': 'لا توجد تحديثات منشورة حالياً.'}), 404

        latest = max(
            releases,
            key=lambda r: (
                tuple(int(''.join(c for c in p if c.isdigit()) or 0) for p in (r.version or '0').lstrip('vV').split('.')),
                r.id,
            ),
        )
        dl_url = (latest.download_url or '').strip()
        parsed = urlparse(dl_url)
        if parsed.scheme not in ('http', 'https') or not parsed.netloc:
            return jsonify({'error': 'رابط حزمة التحديث غير صالح.'}), 400

        staging_dir = os.path.join(_exe_dir, '_ota_staging')
        if os.path.exists(staging_dir):
            shutil.rmtree(staging_dir, ignore_errors=True)
        os.makedirs(staging_dir, exist_ok=True)

        filename = os.path.basename(parsed.path) or f'LexTerm_{latest.version}.exe'
        pkg_path = os.path.join(staging_dir, filename)

        with requests.get(dl_url, stream=True, timeout=60) as resp:
            resp.raise_for_status()
            with open(pkg_path, 'wb') as fh:
                for chunk in resp.iter_content(chunk_size=65536):
                    if chunk:
                        fh.write(chunk)

        updater_bat = os.path.join(staging_dir, 'apply_ota_update.bat')
        current_pid = os.getpid()
        is_zip = filename.lower().endswith('.zip')

        if is_zip:
            extract_dir = os.path.join(staging_dir, 'extracted')
            os.makedirs(extract_dir, exist_ok=True)
            with zipfile.ZipFile(pkg_path, 'r') as zf:
                zf.extractall(extract_dir)
            copy_cmd = f'xcopy /E /Y /Q "{extract_dir}\\*" "{_exe_dir}\\" >nul'
        else:
            target_exe = sys.executable if getattr(sys, 'frozen', False) else os.path.join(_exe_dir, 'LexTerm.exe')
            copy_cmd = f'copy /Y "{pkg_path}" "{target_exe}" >nul'

        relaunch_target = sys.executable if getattr(sys, 'frozen', False) else os.path.join(_exe_dir, 'desktop_app.py')
        bat_content = (
            '@echo off\n'
            'chcp 65001 >nul\n'
            'timeout /t 2 /nobreak >nul\n'
            f'taskkill /PID {current_pid} /F >nul 2>&1\n'
            'timeout /t 1 /nobreak >nul\n'
            f'{copy_cmd}\n'
            f'start "" "{relaunch_target}"\n'
            f'rmdir /S /Q "{staging_dir}" >nul 2>&1\n'
        )
        with open(updater_bat, 'w', encoding='utf-8') as bf:
            bf.write(bat_content)

        if getattr(sys, 'frozen', False):
            flags = getattr(subprocess, 'DETACHED_PROCESS', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
            subprocess.Popen(['cmd', '/c', updater_bat], creationflags=flags, close_fds=True)

            def _delayed_exit():
                time.sleep(1.2)
                os._exit(0)

            threading.Thread(target=_delayed_exit, daemon=True).start()
            return jsonify({
                'status': 'updating',
                'latest_version': latest.version,
                'message': f'تم تنزيل الإصدار {latest.version} وجاري إعادة تشغيل البرنامج لتطبيق التحديث...',
            })

        return jsonify({
            'status': 'staged',
            'latest_version': latest.version,
            'download_url': dl_url,
            'updater_script': updater_bat,
            'message': f'تم تنزيل حزمة الإصدار {latest.version} بنجاح إلى مجلد التحديث المؤقت.',
        })
    except Exception as exc:
        return jsonify({'error': f'فشل تنزيل أو تجهيز التحديث: {exc}'}), 500


# =========================================================
# 4. تحميل ملفات المهمة (Word & TMX) للمترجم ومدير المشروع
# =========================================================
@app.route('/task/<int:task_id>/download/<string:file_type>')
@login_required
def download_task_file(task_id, file_type):
    task = db.session.get(Task, task_id)
    if not task:
        return "Task Not Found", 404
    if current_user.role not in ('pm', 'reviewer') and task.translator_id != current_user.id:
        return "Access Denied", 403

    if file_type == 'en':
        return send_file(
            io.BytesIO(task.en_file_data),
            mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
            as_attachment=True,
            download_name=task.en_filename,
        )
    elif file_type == 'ar':
        return send_file(
            io.BytesIO(task.ar_file_data),
            mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
            as_attachment=True,
            download_name=task.ar_filename,
        )
    elif file_type == 'tmx' and task.tmx_data:
        return send_file(
            io.BytesIO(task.tmx_data),
            mimetype='application/x-tmx+xml',
            as_attachment=True,
            download_name=f'Task_{task.id}_Aligned_Memory.tmx',
        )
    return "File Not Available", 404


# =========================================================
# 5. مساحة عمل المترجم (2- Translators)
# =========================================================
@app.route('/translator')
@login_required
@role_required('translator')
def translator_workspace():
    my_tasks = Task.query.filter_by(translator_id=current_user.id).order_by(Task.created_at.desc()).all()
    active_task_id = request.args.get('task_id', type=int)
    active_task = None
    aligned_pairs = []

    if active_task_id:
        active_task = Task.query.filter_by(id=active_task_id, translator_id=current_user.id).first()
    elif my_tasks:
        # فتح أحدث مهمة غير مكتملة تلقائياً
        active_task = next((t for t in my_tasks if t.status in ('pending_alignment', 'aligned')), my_tasks[0])

    if active_task:
        if active_task.aligned_json:
            try:
                aligned_pairs = json.loads(active_task.aligned_json)
            except Exception:
                aligned_pairs = []
        else:
            text_en, _ = extract_text_from_docx_bytes(active_task.en_file_data)
            text_ar, _ = extract_text_from_docx_bytes(active_task.ar_file_data)
            segs_en = process_docx_text_to_segments(text_en)
            segs_ar = process_docx_text_to_segments(text_ar)
            aligned_pairs = [{"en": e, "ar": a} for e, a in align_segments(segs_en, segs_ar)]
            active_task.aligned_json = json.dumps(aligned_pairs, ensure_ascii=False)
            db.session.commit()

    api_key, current_model = get_ai_config()
    return render_template(
        'translator.html',
        tasks=my_tasks,
        active_task=active_task,
        aligned_pairs=aligned_pairs,
        has_system_api_key=bool(api_key),
        current_model=current_model,
    )


@app.route('/translator/task/<int:task_id>/realign', methods=['POST'])
@login_required
@role_required('translator')
def translator_realign_task(task_id):
    """إعادة قراءة ملفي Word المرفقين بالمهمة أو ملفين محدثين يضعهما المترجم للمحاذاة"""
    task = Task.query.filter_by(id=task_id, translator_id=current_user.id).first_or_404()
    en_upload = request.files.get('en_file')
    ar_upload = request.files.get('ar_file')

    if en_upload and en_upload.filename:
        if not en_upload.filename.lower().endswith('.docx'):
            flash('يجب أن يكون الملف الإنجليزي بصيغة Word (.docx).', 'danger')
            return redirect(url_for('translator_workspace', task_id=task.id))
        en_bytes = en_upload.read()
        _, notes_en = extract_text_from_docx_bytes(en_bytes)
        if any(n.startswith("ERROR:") for n in notes_en):
            flash(f'ملف Word الإنجليزي غير صالح: {notes_en[0]}', 'danger')
            return redirect(url_for('translator_workspace', task_id=task.id))
        task.en_filename = en_upload.filename
        task.en_file_data = en_bytes

    if ar_upload and ar_upload.filename:
        if not ar_upload.filename.lower().endswith('.docx'):
            flash('يجب أن يكون الملف العربي بصيغة Word (.docx).', 'danger')
            return redirect(url_for('translator_workspace', task_id=task.id))
        ar_bytes = ar_upload.read()
        _, notes_ar = extract_text_from_docx_bytes(ar_bytes)
        if any(n.startswith("ERROR:") for n in notes_ar):
            flash(f'ملف Word العربي غير صالح: {notes_ar[0]}', 'danger')
            return redirect(url_for('translator_workspace', task_id=task.id))
        task.ar_filename = ar_upload.filename
        task.ar_file_data = ar_bytes

    text_en, _ = extract_text_from_docx_bytes(task.en_file_data)
    text_ar, _ = extract_text_from_docx_bytes(task.ar_file_data)
    segs_en = process_docx_text_to_segments(text_en)
    segs_ar = process_docx_text_to_segments(text_ar)
    aligned_pairs = [{"en": e, "ar": a} for e, a in align_segments(segs_en, segs_ar)]
    task.aligned_json = json.dumps(aligned_pairs, ensure_ascii=False)
    db.session.commit()
    flash(f'تمت إعادة محاذاة الملفين بنجاح ({len(aligned_pairs)} وحدة)!', 'success')
    return redirect(url_for('translator_workspace', task_id=task.id))


@app.route('/translator/task/<int:task_id>/save-draft', methods=['POST'])
@login_required
@role_required('translator')
def translator_save_draft(task_id):
    """حفظ مسودة المحاذاة في قاعدة البيانات دون اشتراط توليد TMX فوري"""
    task = Task.query.filter_by(id=task_id, translator_id=current_user.id).first_or_404()
    data = request.get_json(silent=True) or {}
    pairs_raw = data.get('pairs', [])
    clean_pairs = []
    for item in pairs_raw:
        if isinstance(item, dict):
            clean_pairs.append({
                "en": str(item.get('en') or '').strip(),
                "ar": str(item.get('ar') or '').strip(),
            })
    task.aligned_json = json.dumps(clean_pairs, ensure_ascii=False)
    db.session.commit()
    return jsonify({
        "message": "تم حفظ مسودة المحاذاة بنجاح!",
        "saved_at": datetime.now().strftime("%H:%M:%S"),
    })


@app.route('/translator/task/<int:task_id>/save-tmx', methods=['POST'])
@login_required
@role_required('translator')
def translator_save_tmx(task_id):
    task = Task.query.filter_by(id=task_id, translator_id=current_user.id).first_or_404()
    data = request.get_json(silent=True) or {}
    pairs_raw = data.get('pairs', [])

    clean_pairs = []
    tuple_pairs = []
    for item in pairs_raw:
        if isinstance(item, dict):
            en_txt = str(item.get('en') or '').strip()
            ar_txt = str(item.get('ar') or '').strip()
            clean_pairs.append({"en": en_txt, "ar": ar_txt})
            if en_txt and ar_txt:
                tuple_pairs.append((en_txt, ar_txt))

    if not tuple_pairs:
        return jsonify({"error": "يرجى التأكد من وجود وحدات محاذاة صالحة (تحتوي على نص إنجليزي ومقابله العربي) لتوليد ملف TMX."}), 400

    task.aligned_json = json.dumps(clean_pairs, ensure_ascii=False)
    task.tmx_data = generate_tmx_file(tuple_pairs)
    if task.status == 'pending_alignment':
        task.status = 'aligned'
    db.session.commit()

    return jsonify({
        "message": f"تم اعتماد {len(tuple_pairs)} وحدة محاذاة وتوليد ملف الـ TMX بنجاح!",
        "units_count": len(tuple_pairs),
        "download_url": url_for('download_task_file', task_id=task.id, file_type='tmx'),
    })


@app.route('/translator/task/<int:task_id>/extract-ai', methods=['POST'])
@login_required
@role_required('translator')
def translator_extract_ai(task_id):
    """
    استخراج المصطلحات بالذكاء الاصطناعي فقط وإرسالها مباشرة إلى المراجع (Reviewer).
    """
    task = Task.query.filter_by(id=task_id, translator_id=current_user.id).first_or_404()
    data = request.get_json(silent=True) or {}
    custom_key = str(data.get('api_key') or '').strip()
    custom_model = str(data.get('model') or '').strip()

    sys_key, sys_model = get_ai_config()
    api_key = custom_key or sys_key
    model_id = custom_model or sys_model

    if not api_key:
        return jsonify({"error": "مفتاح الذكاء الاصطناعي (OpenRouter أو Groq) غير مضبوط. يرجى إدخاله في الحقل المخصص أو إبلاغ مدير المشروع."}), 400

    if not task.tmx_data:
        return jsonify({"error": "يجب اعتماد المحاذاة وتوليد ملف الـ TMX أولاً (الخطوة 1) قبل استخراج المصطلحات."}), 400

    try:
        aligned_units = parse_tmx_bytes(task.tmx_data)
    except Exception as e:
        return jsonify({"error": str(e)}), 400

    if not aligned_units:
        return jsonify({"error": "ملف الـ TMX فارغ ولا يحتوي على جمل متقابلة."}), 400

    try:
        extracted = extract_terms_via_ai(aligned_units, api_key=api_key, model_id=model_id)
    except RuntimeError as api_err:
        return jsonify({"error": str(api_err)}), 400
    except Exception as exc:
        return jsonify({"error": f"حدث خطأ غير متوقع أثناء الاستخراج: {exc}"}), 400

    if not extracted:
        return jsonify({"error": "لم يتم العثور على مصطلحات قانونية متخصصة جديدة في هذا النص."}), 400

    existing_rows = Term.query.all()
    existing_keys = {pair_key(r.en, r.ar) for r in existing_rows if pair_key(r.en, r.ar)}

    added_count = 0
    for item in extracted:
        k = pair_key(item['en'], item['ar'])
        if not k or k in existing_keys:
            continue
        existing_keys.add(k)
        new_term = Term(
            en=item['en'],
            ar=item['ar'],
            definition=item['definition'],
            subject_field=item['subject_field'] or 'قانون عام',
            source_text_en=item['source_text_en'],
            source_text_ar=item['source_text_ar'],
            task_id=task.id,
            status='pending',  # تذهب للمراجع (Reviewer)
        )
        db.session.add(new_term)
        added_count += 1

    db.session.flush()
    remaining_pending = Term.query.filter_by(task_id=task.id, status='pending').count()
    if remaining_pending > 0:
        task.status = 'pending_review'
    else:
        # إذا كانت كافة المصطلحات المستخرجة موجودة ومعتمدة مسبقاً في القاموس ولا يوجد أي مصطلح معلق
        task.status = 'completed'

    db.session.commit()

    if added_count > 0:
        msg = f"تم استخراج {len(extracted)} مصطلحاً بالذكاء الاصطناعي وإرسال {added_count} مصطلحاً جديداً إلى المراجع بنجاح!"
    else:
        msg = f"تم استخراج {len(extracted)} مصطلحاً بالذكاء الاصطناعي، وجميعها موجودة مسبقاً في القاموس؛ تم اعتبار المهمة مكتملة!"

    return jsonify({
        "message": msg,
        "extracted_terms": extracted,
        "added_count": added_count,
        "task_status": task.status,
    })


# =========================================================
# 6. شاشة المراجع (3- Reviewer)
# =========================================================
@app.route('/reviewer')
@login_required
@role_required('reviewer')
def reviewer_dashboard():
    task_filter = request.args.get('task_id', type=int)
    query = Term.query.filter_by(status='pending')
    if task_filter:
        query = query.filter_by(task_id=task_filter)
    pending_terms = query.order_by(Term.date.desc(), Term.id.desc()).all()
    tasks = Task.query.order_by(Task.created_at.desc()).all()
    return render_template(
        'reviewer.html',
        pending_terms=pending_terms,
        tasks=tasks,
        selected_task_id=task_filter,
    )


@app.route('/reviewer/update-and-approve/<int:term_id>', methods=['POST'])
@login_required
@role_required('reviewer')
def reviewer_update_and_approve(term_id):
    term = db.session.get(Term, term_id)
    if not term:
        return "Not Found", 404

    selected_task_id = request.form.get('selected_task_id', type=int)
    en_val = request.form.get('en', term.en).strip()
    if not en_val:
        flash('المصطلح الإنجليزي لا يمكن أن يكون فارغاً.', 'danger')
        return redirect(url_for('reviewer_dashboard', task_id=selected_task_id) if selected_task_id else url_for('reviewer_dashboard'))

    term.en = en_val
    term.ar = request.form.get('ar', term.ar or '').strip()
    term.subject_field = request.form.get('subject_field', term.subject_field or 'قانون عام').strip() or 'قانون عام'
    term.definition = request.form.get('definition', term.definition or '').strip()
    term.source_text_en = request.form.get('source_text_en', term.source_text_en or '').strip()
    term.source_text_ar = request.form.get('source_text_ar', term.source_text_ar or '').strip()

    action = request.form.get('decision', 'save')
    t_id = term.task_id
    if action == 'approve':
        term.status = 'approved'
        db.session.commit()
        update_task_completion_status(t_id)
        flash(f'تم حفظ التعديلات واعتماد المصطلح "{term.en}" في القاموس المحفوظ!', 'success')
    elif action == 'delete':
        db.session.delete(term)
        db.session.commit()
        update_task_completion_status(t_id)
        flash('تم حذف المصطلح المرفوض.', 'warning')
    else:
        db.session.commit()
        flash(f'تم حفظ تعديلات المصطلح "{term.en}".', 'info')

    if selected_task_id:
        return redirect(url_for('reviewer_dashboard', task_id=selected_task_id))
    return redirect(url_for('reviewer_dashboard'))


@app.route('/reviewer/bulk-action', methods=['POST'])
@login_required
@role_required('reviewer')
def reviewer_bulk_action():
    action = request.form.get('action')
    selected_task_id = request.form.get('selected_task_id', type=int)
    term_ids = request.form.getlist('term_ids')
    if not term_ids:
        flash('لم يتم تحديد أي مصطلحات.', 'warning')
        return redirect(url_for('reviewer_dashboard', task_id=selected_task_id) if selected_task_id else url_for('reviewer_dashboard'))

    term_ids_int = [int(x) for x in term_ids if str(x).isdigit()]
    terms_to_process = Term.query.filter(Term.id.in_(term_ids_int)).all()
    affected_tasks = {t.task_id for t in terms_to_process if t.task_id}

    if action == 'approve':
        # حفظ أي تعديلات نصية أجراها المراجع في الحقول قبل ضغط زر الاعتماد الجماعي
        for t in terms_to_process:
            en_edit = request.form.get(f'en_{t.id}')
            ar_edit = request.form.get(f'ar_{t.id}')
            subj_edit = request.form.get(f'subject_field_{t.id}')
            def_edit = request.form.get(f'definition_{t.id}')
            src_en_edit = request.form.get(f'source_text_en_{t.id}')
            src_ar_edit = request.form.get(f'source_text_ar_{t.id}')

            if en_edit is not None and en_edit.strip():
                t.en = en_edit.strip()
            if ar_edit is not None:
                t.ar = ar_edit.strip()
            if subj_edit is not None:
                t.subject_field = subj_edit.strip() or 'قانون عام'
            if def_edit is not None:
                t.definition = def_edit.strip()
            if src_en_edit is not None:
                t.source_text_en = src_en_edit.strip()
            if src_ar_edit is not None:
                t.source_text_ar = src_ar_edit.strip()
            t.status = 'approved'

        db.session.commit()
        flash(f'تم حفظ التعديلات واعتماد {len(terms_to_process)} مصطلحاً وترحيلها إلى القاموس المحفوظ!', 'success')
    elif action == 'delete':
        for t in terms_to_process:
            db.session.delete(t)
        db.session.commit()
        flash(f'تم حذف {len(terms_to_process)} مصطلحاً.', 'warning')

    for tid in affected_tasks:
        update_task_completion_status(tid)

    if selected_task_id:
        return redirect(url_for('reviewer_dashboard', task_id=selected_task_id))
    return redirect(url_for('reviewer_dashboard'))


# =========================================================
# 7. شاشة المحرر والقاموس المحفوظ (4- Editor & Dictionary)
# =========================================================
@app.route('/editor', methods=['GET', 'POST'])
@login_required
@role_required('editor')
def editor_dashboard():
    if request.method == 'POST':
        en_term = request.form.get('en', '').strip()
        ar_term = request.form.get('ar', '').strip()
        definition = request.form.get('definition', '').strip()
        subject_field = request.form.get('subject_field', 'قانون عام').strip() or 'قانون عام'
        source_text_en = request.form.get('source_text_en', '').strip()
        source_text_ar = request.form.get('source_text_ar', '').strip()

        if not en_term:
            flash('المصطلح الإنجليزي حقل إلزامي.', 'warning')
            return redirect(url_for('editor_dashboard'))

        # فحص عدم التكرار قبل الإضافة
        new_key = pair_key(en_term, ar_term)
        existing_approved = Term.query.filter_by(status='approved').all()
        if any(pair_key(t.en, t.ar) == new_key for t in existing_approved):
            flash(f'المصطلح "{en_term}" مع مقابله "{ar_term}" موجود مسبقاً في القاموس المحفوظ.', 'warning')
            return redirect(url_for('editor_dashboard'))

        new_term = Term(
            en=en_term,
            ar=ar_term,
            definition=definition,
            subject_field=subject_field,
            source_text_en=source_text_en,
            source_text_ar=source_text_ar,
            status='approved',  # المحرر يضيف مباشرة إلى القاموس المحفوظ
        )
        db.session.add(new_term)
        db.session.commit()
        flash(f'تمت إضافة المصطلح "{en_term}" إلى القاموس المحفوظ بنجاح!', 'success')
        return redirect(url_for('editor_dashboard'))

    approved_terms = Term.query.filter_by(status='approved').order_by(Term.en).all()
    subject_fields = sorted({t.subject_field for t in approved_terms if t.subject_field})
    return render_template('editor.html', approved_terms=approved_terms, subject_fields=subject_fields)


@app.route('/editor/edit/<int:term_id>', methods=['POST'])
@login_required
@role_required('editor')
def editor_edit_term(term_id):
    term = db.session.get(Term, term_id)
    if not term:
        return "Not Found", 404
    en_val = request.form.get('en', '').strip()
    if not en_val:
        flash('المصطلح الإنجليزي لا يمكن أن يكون فارغاً.', 'danger')
        return redirect(url_for('editor_dashboard'))
    term.en = en_val
    term.ar = request.form.get('ar', '').strip()
    term.subject_field = request.form.get('subject_field', '').strip() or 'قانون عام'
    term.definition = request.form.get('definition', '').strip()
    term.source_text_en = request.form.get('source_text_en', '').strip()
    term.source_text_ar = request.form.get('source_text_ar', '').strip()
    db.session.commit()
    flash(f'تم تحديث المصطلح "{term.en}" في القاموس المحفوظ.', 'success')
    return redirect(url_for('editor_dashboard'))


@app.route('/editor/delete/<int:term_id>', methods=['POST'])
@login_required
@role_required('editor')
def editor_delete_term(term_id):
    term = db.session.get(Term, term_id)
    if term:
        db.session.delete(term)
        db.session.commit()
        flash('تم حذف المصطلح من القاموس المحفوظ.', 'warning')
    return redirect(url_for('editor_dashboard'))


@app.route('/editor/bulk-delete', methods=['POST'])
@login_required
@role_required('editor')
def editor_bulk_delete():
    term_ids = request.form.getlist('approved_term_ids')
    if not term_ids:
        flash('لم يتم تحديد أي مصطلحات للحذف.', 'warning')
        return redirect(url_for('editor_dashboard'))
    term_ids_int = [int(t) for t in term_ids if str(t).isdigit()]
    deleted_count = Term.query.filter(Term.id.in_(term_ids_int), Term.status == 'approved').delete(synchronize_session=False)
    db.session.commit()
    flash(f'تم حذف {deleted_count} مصطلحاً من القاموس المحفوظ.', 'warning')
    return redirect(url_for('editor_dashboard'))


@app.route('/editor/deduplicate', methods=['POST'])
@login_required
@role_required('editor', 'pm')
def deduplicate_dictionary():
    approved = Term.query.filter_by(status='approved').order_by(Term.id).all()
    kept_keys = set()
    dup_approved = []
    for term in approved:
        key = pair_key(term.en, term.ar)
        if not key or key in kept_keys:
            dup_approved.append(term)
        else:
            kept_keys.add(key)
    for term in dup_approved:
        db.session.delete(term)
    db.session.commit()
    flash(f'تمت تصفية القاموس وحذف {len(dup_approved)} مصطلحاً مكرراً.', 'success')
    if request.referrer and is_safe_url(request.referrer):
        return redirect(request.referrer)
    return redirect(url_for('index'))


# =========================================================
# 8. صفحة تصفح القاموس وتصدير Excel / CSV / TBX
# =========================================================
@app.route('/dictionary')
@login_required
def dictionary():
    terms = Term.query.filter_by(status='approved').order_by(Term.en).all()
    subject_fields = sorted({t.subject_field for t in terms if t.subject_field})
    return render_template('dictionary.html', terms=terms, subject_fields=subject_fields)


@app.route('/export/excel')
@login_required
@role_required('pm', 'editor', 'reviewer')
def export_excel():
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter

    terms = Term.query.filter_by(status='approved').order_by(Term.en).all()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "LexTerm Dictionary"

    headers = [
        '#', 'ID', 'English Term (en)', 'Arabic Term (ar)',
        'Subject Field', 'Definition', 'Source Text EN', 'Source Text AR', 'Date Added'
    ]
    ws.append(headers)

    header_font = Font(name='Calibri', size=11, bold=True, color='FFFFFF')
    header_fill = PatternFill(start_color='16294A', end_color='16294A', fill_type='solid')
    header_align = Alignment(horizontal='center', vertical='center', wrap_text=True)

    for col_num in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_num)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_align

    for idx, term in enumerate(terms, start=1):
        ws.append([
            idx,
            term.id,
            sanitize_excel_cell(term.en),
            sanitize_excel_cell(term.ar or ''),
            sanitize_excel_cell(term.subject_field or ''),
            sanitize_excel_cell(term.definition or ''),
            sanitize_excel_cell(term.source_text_en or ''),
            sanitize_excel_cell(term.source_text_ar or ''),
            term.date.strftime('%Y-%m-%d') if term.date else ''
        ])

    align_left = Alignment(horizontal='left', vertical='top', wrap_text=True)
    align_right = Alignment(horizontal='right', vertical='top', wrap_text=True)
    align_center = Alignment(horizontal='center', vertical='top')

    for row in ws.iter_rows(min_row=2, max_row=ws.max_row, min_col=1, max_col=len(headers)):
        row[0].alignment = align_center
        row[1].alignment = align_center
        row[2].alignment = align_left
        row[3].alignment = align_right
        row[4].alignment = align_center
        row[5].alignment = align_right
        row[6].alignment = align_left
        row[7].alignment = align_right
        row[8].alignment = align_center

    col_widths = {1: 8, 2: 8, 3: 26, 4: 26, 5: 22, 6: 42, 7: 42, 8: 42, 9: 15}
    for col_idx, width in col_widths.items():
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    excel_output = io.BytesIO()
    wb.save(excel_output)
    excel_output.seek(0)

    return send_file(
        excel_output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f'LexTerm_Dictionary_{datetime.now().strftime("%Y-%m-%d")}.xlsx'
    )


@app.route('/export/csv')
@login_required
@role_required('pm', 'editor', 'reviewer')
def export_csv():
    terms = Term.query.filter_by(status='approved').order_by(Term.en).all()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['#', 'ID', 'English Term (en)', 'Arabic Term (ar)', 'Subject Field', 'Definition', 'Source Text EN', 'Source Text AR', 'Date Added'])
    for idx, term in enumerate(terms, start=1):
        writer.writerow([
            idx,
            term.id,
            sanitize_excel_cell(term.en),
            sanitize_excel_cell(term.ar or ''),
            sanitize_excel_cell(term.subject_field or ''),
            sanitize_excel_cell(term.definition or ''),
            sanitize_excel_cell(term.source_text_en or ''),
            sanitize_excel_cell(term.source_text_ar or ''),
            term.date.strftime('%Y-%m-%d') if term.date else ''
        ])
    data = output.getvalue()
    return send_file(
        io.BytesIO(data.encode('utf-8-sig')),
        mimetype='text/csv; charset=utf-8',
        as_attachment=True,
        download_name=f'LexTerm_Dictionary_{datetime.now().strftime("%Y-%m-%d")}.csv'
    )


@app.route('/export/tbx')
@login_required
@role_required('pm', 'editor', 'reviewer')
def export_tbx():
    terms = Term.query.filter_by(status='approved').order_by(Term.en).all()
    today = datetime.now().strftime('%Y-%m-%d')
    xml_entities = {'"': '&quot;', "'": '&apos;'}
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<!DOCTYPE martif PUBLIC "ISO 12200:1999A//DTD Martif plain//EN" "TBXcdv02.dtd">',
        '<martif type="TBX" xml:lang="en">',
        '  <martifHeader>',
        '    <fileDesc>',
        '      <titleStmt><title>LexTerm Legal Dictionary (EN-AR)</title></titleStmt>',
        f'      <sourceDesc><p>Exported from LexTerm Unified Platform on {today}</p></sourceDesc>',
        '    </fileDesc>',
        '  </martifHeader>',
        '  <text><body>',
    ]
    for term in terms:
        lines.append(f'      <termEntry id="c{term.id:06d}">')
        if term.subject_field:
            clean_sub = escape(clean_xml_text(term.subject_field), xml_entities)
            lines.append(f'        <descripGrp><descrip type="subjectField">{clean_sub}</descrip></descripGrp>')
        clean_en = escape(clean_xml_text(term.en), xml_entities)
        lines.append(f'        <langSet xml:lang="en"><tig><term>{clean_en}</term></tig></langSet>')
        if term.ar:
            clean_ar = escape(clean_xml_text(term.ar), xml_entities)
            lines.append('        <langSet xml:lang="ar">')
            if term.definition:
                clean_def = escape(clean_xml_text(term.definition), xml_entities)
                lines.append(f'          <descripGrp><descrip type="definition">{clean_def}</descrip></descripGrp>')
            lines.append(f'          <tig><term>{clean_ar}</term></tig>')
            lines.append('        </langSet>')
        lines.append('      </termEntry>')
    lines += ['  </body></text></martif>']
    return send_file(
        io.BytesIO('\n'.join(lines).encode('utf-8')),
        mimetype='application/xml',
        as_attachment=True,
        download_name=f'LexTerm_Dictionary_{today}.tbx'
    )


if __name__ == '__main__':
    host = os.environ.get('HOST', '127.0.0.1')
    port = int(os.environ.get('PORT', 7860))
    app.run(host=host, port=port, debug=False)
