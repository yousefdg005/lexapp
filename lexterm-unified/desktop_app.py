import os
import sys
import socket
import threading
import time
import webview

# 1. ضبط المسارات لكي يتعرف ملف الـ .exe على مجلدي templates و static وبوتستراب المزود
if getattr(sys, 'frozen', False):
    base_dir = sys._MEIPASS
    exe_dir = os.path.dirname(sys.executable)
else:
    base_dir = os.path.dirname(os.path.abspath(__file__))
    exe_dir = base_dir

os.environ.setdefault("SECRET_KEY", "lexterm-desktop-secure-key-2026")

# استدعاء تطبيق Flask ووحدة قاعدة بيانات المزود بعد ضبط البيئة
from app import app
import master_db as mdb

app.template_folder = os.path.join(base_dir, 'templates')
app.static_folder = os.path.join(base_dir, 'static')


def get_free_port():
    """إيجاد منفذ محلي متاح تلقائياً لمنع تعارض البورتات على جهاز المستخدم"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def wait_for_server(port, timeout=15.0):
    """الانتظار الذكي حتى يصبح الخادم المحلي جاهزاً لاستقبال الطلبات قبل عرض النافذة"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=0.25):
                return True
        except OSError:
            time.sleep(0.05)
    return False


def warmup_database():
    """إيقاظ الاتصال بقاعدة بيانات المزود السحابية في الخلفية فور فتح البرنامج لتسريع تسجيل الدخول"""
    try:
        if mdb.is_master_configured():
            mdb.get_master_engine()
    except Exception as e:
        print(f"Master DB Warmup Note: {e}")


def run_server(port):
    app.run(host='127.0.0.1', port=port, debug=False, use_reloader=False, threaded=True)


if __name__ == '__main__':
    port = get_free_port()

    # تشغيل الخادم الداخلي فوراً في الخلفية
    server_thread = threading.Thread(target=run_server, args=(port,), daemon=True)
    server_thread.start()

    # إيقاظ قاعدة بيانات Neon بالتوازي دون تجميد فتح النافذة
    db_thread = threading.Thread(target=warmup_database, daemon=True)
    db_thread.start()

    # التأكد من جاهزية المنفذ المحلي قبل فتح النافذة لمنع الشاشة البيضاء
    wait_for_server(port, timeout=12.0)

    # تفعيل السماح بتنزيل ملفات Word و TMX و Excel من داخل نافذة البرنامج
    webview.settings['ALLOW_DOWNLOADS'] = True

    # فتح نافذة برنامج ويندوز المستقلة
    window = webview.create_window(
        title='LexTerm — المنظومة الموحدة للمصطلحات والمحاذاة',
        url=f'http://127.0.0.1:{port}',
        width=1400,
        height=880,
        min_size=(1024, 700),
        resizable=True,
        text_select=True,
    )

    webview.start()
