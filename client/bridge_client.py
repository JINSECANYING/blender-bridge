"""Python client for Blender Bridge.

Usage:
    from bridge_client import BlenderBridge
    bridge = BlenderBridge(token="...")   # token optional
    print(bridge.eval("__result__ = bpy.app.version_string"))
    print(bridge.exec("import bpy; bpy.ops.wm.save_as_mainfile(filepath='/tmp/x.blend')"))
"""

import json
import socket
import uuid


class BridgeError(Exception):
    pass


class BlenderBridge:
    def __init__(self, host="127.0.0.1", port=9876, token="", timeout=300):
        self.host = host
        self.port = port
        self.token = token
        self.timeout = timeout

    def _connect(self):
        s = socket.create_connection((self.host, self.port), timeout=10)
        s.settimeout(self.timeout)
        # Handshake
        s.sendall((json.dumps({"token": self.token}) + "\n").encode("utf-8"))
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                s.close()
                raise BridgeError("handshake failed")
            buf += chunk
        resp = json.loads(buf.split(b"\n", 1)[0].decode("utf-8", errors="replace"))
        if not resp.get("ok"):
            s.close()
            raise BridgeError(resp.get("error", "unauthorized"))
        return s

    def _request(self, payload):
        s = self._connect()
        try:
            s.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            buf = b""
            while b"\n" not in buf:
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
            line = buf.split(b"\n", 1)[0].decode("utf-8", errors="replace")
            resp, _ = json.JSONDecoder().raw_decode(line)
            return resp
        finally:
            s.close()

    def exec(self, code, timeout=None):
        """Execute Python code in Blender. Returns dict with ok/stdout/result/error."""
        if timeout:
            old = self.timeout
            self.timeout = timeout
            try:
                return self._request({"id": uuid.uuid4().hex, "code": code})
            finally:
                self.timeout = old
        return self._request({"id": uuid.uuid4().hex, "code": code})

    def eval(self, expression):
        """Evaluate an expression; assign result to __result__ and return it."""
        code = "__result__ = (%s)" % expression
        resp = self.exec(code)
        if not resp.get("ok"):
            raise BridgeError(resp.get("error", "execution failed"))
        return resp.get("result")

    def ping(self):
        return self.eval("bpy.app.version_string")


if __name__ == "__main__":
    import sys
    code = sys.argv[1] if len(sys.argv) > 1 else sys.stdin.read()
    b = BlenderBridge()
    r = b.exec(code)
    print(r.get("stdout", ""), end="")
    if r.get("result") is not None:
        print("RESULT:", r["result"])
    if not r.get("ok"):
        print("ERROR:", r.get("error", ""))
        sys.exit(1)
