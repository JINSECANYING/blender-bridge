"""
Blender Bridge - remote control Blender over a local TCP socket.

Send Python code from an external process and receive stdout / result / error
as JSON. Code is executed on Blender's MAIN THREAD via bpy.app.timers, because
the bpy API is not thread-safe.

Works with Blender 4.2+ (legacy add-on and extension layout).
"""

bl_info = {
    "name": "Blender Bridge",
    "author": "WorkBuddy",
    "version": (1, 1, 0),
    "blender": (4, 2, 0),
    "location": "View3D > Sidebar > Bridge",
    "description": "Local TCP bridge for scripting Blender from external tools",
    "category": "Development",
}

import bpy
import contextlib
import io
import json
import queue
import secrets
import socket
import threading
import traceback
from bpy.props import BoolProperty, IntProperty, StringProperty
from bpy.types import AddonPreferences, Operator, Panel

# ---------------------------------------------------------------------------
# Globals
# ---------------------------------------------------------------------------
HOST = "127.0.0.1"
DEFAULT_PORT = 9876

_server_socket = None
_server_thread = None
_clients = set()
_clients_lock = threading.Lock()

# (conn, request_dict) handed from network threads to the main thread
_task_queue = queue.Queue()
_response_events = {}  # id -> threading.Event
_response_payloads = {}  # id -> dict
_response_lock = threading.Lock()

_namespace = {"bpy": bpy, "__name__": "__blender_bridge__"}
_timer_registered = False
_last_error = ""


def _log(msg):
    print("[BlenderBridge] %s" % msg)


def _prefs():
    try:
        return bpy.context.preferences.addons[__package__].preferences
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Execution on the main thread
# ---------------------------------------------------------------------------
def _execute(code):
    buf = io.StringIO()
    result = None
    ok = True
    error = ""
    try:
        with contextlib.redirect_stdout(buf):
            exec(compile(code, "<blender-bridge>", "exec"), _namespace)
        result = _namespace.get("__result__", None)
        _namespace.pop("__result__", None)
    except Exception:
        ok = False
        error = traceback.format_exc()
    try:
        if result is not None and not isinstance(result, (str, int, float, bool, list, dict, type(None))):
            result = repr(result)
    except Exception:
        result = repr(result)
    return {"ok": ok, "stdout": buf.getvalue(), "result": result, "error": error}


def _drain_tasks():
    """Runs on the main thread via bpy.app.timers. Handles at most N tasks per tick."""
    processed = 0
    while processed < 32:
        try:
            conn, req = _task_queue.get_nowait()
        except queue.Empty:
            break
        processed += 1
        rid = req.get("id")
        resp = _execute(req.get("code", ""))
        resp["id"] = rid
        with _response_lock:
            _response_payloads[rid] = resp
            ev = _response_events.pop(rid, None)
        if ev:
            ev.set()
        # Send from main thread (safe: just a socket write)
        try:
            conn.sendall((json.dumps(resp, ensure_ascii=False, default=str) + "\n").encode("utf-8"))
        except Exception:
            pass
    return 0.05  # 50 ms poll


# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------
def _client_loop(conn, addr, token):
    decoder = json.JSONDecoder()
    pending = ""
    conn.settimeout(None)
    try:
        # Auth handshake: first line must be {"token": "..."}
        raw = b""
        while b"\n" not in raw:
            chunk = conn.recv(4096)
            if not chunk:
                return
            raw += chunk
        hello = json.loads(raw.split(b"\n", 1)[0].decode("utf-8", errors="replace"))
        if token and hello.get("token") != token:
            conn.sendall((json.dumps({"ok": False, "error": "unauthorized"}) + "\n").encode())
            return
        conn.sendall((json.dumps({"ok": True, "message": "authenticated"}) + "\n").encode())

        while True:
            chunk = conn.recv(65536)
            if not chunk:
                break
            pending += chunk.decode("utf-8", errors="replace")
            while True:
                text = pending.strip()
                if not text:
                    pending = ""
                    break
                try:
                    obj, idx = decoder.raw_decode(text)
                except ValueError:
                    break  # incomplete JSON, wait for more bytes
                pending = text[idx:]
                code = obj.get("code", "")
                rid = obj.get("id", 0)
                ev = threading.Event()
                with _response_lock:
                    _response_events[rid] = ev
                _task_queue.put((conn, {"id": rid, "code": code}))
                # Wait for main thread to execute (with generous timeout)
                ev.wait(300)
                with _response_lock:
                    resp = _response_payloads.pop(rid, None)
                if resp is None:
                    resp = {"id": rid, "ok": False, "stdout": "", "result": None,
                            "error": "execution timeout"}
                    try:
                        conn.sendall((json.dumps(resp) + "\n").encode())
                    except Exception:
                        pass
    except Exception:
        pass
    finally:
        with _clients_lock:
            _clients.discard(conn)
        try:
            conn.close()
        except Exception:
            pass


def _server_loop(port, token):
    global _server_socket, _last_error
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind((HOST, port))
        s.listen(8)
    except Exception as e:
        _last_error = str(e)
        _log("bind failed: %s" % e)
        return
    _server_socket = s
    _log("listening on %s:%d" % (HOST, port))
    while True:
        try:
            conn, addr = s.accept()
        except OSError:
            break
        with _clients_lock:
            _clients.add(conn)
        t = threading.Thread(target=_client_loop, args=(conn, addr, token), daemon=True)
        t.start()


def _token(prefs):
    if not prefs:
        return ""
    return prefs.token if prefs.use_token else ""


# ---------------------------------------------------------------------------
# Operators
# ---------------------------------------------------------------------------
class BRIDGE_OT_start(Operator):
    bl_idname = "blender_bridge.start"
    bl_label = "Start Bridge Server"
    bl_description = "Start the local TCP bridge server"

    def execute(self, context):
        global _server_thread, _timer_registered, _last_error
        if _server_socket is not None:
            self.report({"INFO"}, "Bridge already running")
            return {"FINISHED"}
        prefs = _prefs()
        port = prefs.port if prefs else DEFAULT_PORT
        _last_error = ""
        _server_thread = threading.Thread(
            target=_server_loop, args=(port, _token(prefs)), daemon=True)
        _server_thread.start()
        if not _timer_registered:
            bpy.app.timers.register(_drain_tasks, persistent=True)
            _timer_registered = True
        self.report({"INFO"}, "Bridge on %s:%d" % (HOST, port))
        return {"FINISHED"}


class BRIDGE_OT_stop(Operator):
    bl_idname = "blender_bridge.stop"
    bl_label = "Stop Bridge Server"

    def execute(self, context):
        global _server_socket, _server_thread
        with _clients_lock:
            for c in list(_clients):
                try:
                    c.close()
                except Exception:
                    pass
            _clients.clear()
        if _server_socket:
            try:
                _server_socket.close()
            except Exception:
                pass
        _server_socket = None
        _server_thread = None
        self.report({"INFO"}, "Bridge stopped")
        return {"FINISHED"}


class BRIDGE_OT_new_token(Operator):
    bl_idname = "blender_bridge.new_token"
    bl_label = "Generate New Token"

    def execute(self, context):
        prefs = _prefs()
        if prefs:
            prefs.token = secrets.token_hex(16)
        self.report({"INFO"}, "Token regenerated")
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# Preferences + UI
# ---------------------------------------------------------------------------
class BRIDGE_Preferences(AddonPreferences):
    bl_idname = __package__

    port: IntProperty(name="Port", default=DEFAULT_PORT, min=1024, max=65535)
    use_token: BoolProperty(name="Require token", default=False,
                            description="Require clients to send a matching token")
    token: StringProperty(name="Token", default="", description="Shared secret for clients")
    autostart: BoolProperty(name="Auto-start when Blender loads", default=False)

    def draw(self, context):
        layout = self.layout
        layout.label(text="Local TCP bridge for external scripting", icon="INFO")
        layout.prop(self, "port")
        layout.prop(self, "use_token")
        if self.use_token:
            row = layout.row()
            row.prop(self, "token")
            row.operator("blender_bridge.new_token", icon="FILE_REFRESH", text="")
        layout.prop(self, "autostart")
        row = layout.row()
        row.operator("blender_bridge.start", icon="PLAY")
        row.operator("blender_bridge.stop", icon="STOP")
        layout.label(text="Status: %s" % ("running" if _server_socket else "stopped"),
                     icon="CHECKMARK" if _server_socket else "X")
        if _last_error:
            layout.label(text="Error: %s" % _last_error, icon="ERROR")


class BRIDGE_PT_panel(Panel):
    bl_label = "Blender Bridge"
    bl_idname = "BRIDGE_PT_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Bridge"

    def draw(self, context):
        layout = self.layout
        running = _server_socket is not None
        layout.label(text="Server: %s" % ("RUNNING" if running else "STOPPED"),
                     icon="CHECKMARK" if running else "X")
        prefs = _prefs()
        if running and prefs:
            layout.label(text="127.0.0.1:%d" % prefs.port)
        row = layout.row()
        row.operator("blender_bridge.start" if not running else "blender_bridge.stop",
                     icon="PLAY" if not running else "STOP",
                     text="Start" if not running else "Stop")
        layout.operator("preferences.addon_show", text="Preferences").module = __package__
        layout.separator()
        layout.label(text="Code runs on the main thread.", icon="INFO")


classes = (BRIDGE_Preferences, BRIDGE_OT_start, BRIDGE_OT_stop,
           BRIDGE_OT_new_token, BRIDGE_PT_panel)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    prefs = _prefs()
    if prefs and prefs.autostart:
        bpy.ops.blender_bridge.start()


def unregister():
    global _timer_registered
    bpy.ops.blender_bridge.stop()
    if _timer_registered:
        bpy.app.timers.unregister(_drain_tasks)
        _timer_registered = False
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
