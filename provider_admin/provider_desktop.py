import os
import sys
import socket
import threading
import time
import webview

if getattr(sys, "frozen", False):
    base_dir = sys._MEIPASS
else:
    base_dir = os.path.dirname(os.path.abspath(__file__))

os.environ.setdefault("PROVIDER_SECRET_KEY", "lexterm-provider-desktop-key-2026")

from provider_app import app
import master_db as mdb

app.template_folder = os.path.join(base_dir, "templates")
app.static_folder = os.path.join(base_dir, "static")


def get_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for_server(port, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                return True
        except OSError:
            time.sleep(0.05)
    return False


def warmup_master_db():
    try:
        if mdb.is_master_configured():
            mdb.get_master_engine()
    except Exception as exc:
        print(f"Master DB Warmup Note: {exc}")


def run_server(port):
    app.run(host="127.0.0.1", port=port, debug=False, use_reloader=False, threaded=True)


if __name__ == "__main__":
    port = get_free_port()
    threading.Thread(target=run_server, args=(port,), daemon=True).start()
    threading.Thread(target=warmup_master_db, daemon=True).start()
    wait_for_server(port, timeout=12.0)

    webview.settings["ALLOW_DOWNLOADS"] = True
    webview.create_window(
        title="LexTerm Provider Admin — لوحة إدارة المزود والوكالات",
        url=f"http://127.0.0.1:{port}",
        width=1420,
        height=900,
        min_size=(1024, 700),
        resizable=True,
        text_select=True,
    )
    webview.start()
