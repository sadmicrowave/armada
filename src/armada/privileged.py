"""The worker's side of root-level actions: ask the root helper (armada.helper) over its unix socket. The worker never runs these itself."""
import base64
import json
import os
import socket
import time


def call(sock_path, job_bytes, approval_text, timeout=60, connect=socket.socket):
    """Returns the helper's answer {status, note, exit_code, output}. A helper that is not there is an error answer, not an exception."""
    return ask(sock_path, {"job_b64": base64.b64encode(job_bytes).decode(), "approval": approval_text}, timeout, connect)


def ask_lockdown(sock_path, lock_path, held_file, request, wait=5, send=None):
    """`ask`, except that a `lock` goes first as a datagram, which has no reply: the root record appearing is the answer. Anything else, or no record, uses the stream socket."""
    if request.get("op") == "lock":
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
                s.settimeout(wait)
                s.connect(lock_path)                              # connected, so a full queue waits instead of spinning
                s.send(json.dumps(request.get("record")).encode())
            end = time.monotonic() + wait
            while time.monotonic() < end:
                if os.path.exists(held_file):
                    return {"status": "ok", "note": ""}
                time.sleep(0.05)
        except OSError:
            pass
    return (send or ask)(sock_path, request)


def ask(sock_path, request, timeout=20, connect=socket.socket):
    """One request to the root helper; the same answers as `call`."""
    body = json.dumps(request).encode()
    s = connect(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(timeout)
        s.connect(sock_path)
        s.sendall(body)
        s.shutdown(socket.SHUT_WR)
        data = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    except FileNotFoundError:
        return {"status": "error", "note": "the root helper is not running on this worker (the next registry sync starts it)", "output": ""}
    except (OSError, socket.timeout) as e:
        return {"status": "error", "note": f"the root helper could not be reached ({getattr(e, 'strerror', None) or type(e).__name__})", "output": ""}
    finally:
        s.close()
    try:
        out = json.loads(data.decode("utf-8", "replace"))
        return out if isinstance(out, dict) and "status" in out else {"status": "error", "note": "the root helper's answer was not understood", "output": ""}
    except ValueError:
        return {"status": "error", "note": "the root helper's answer was not understood", "output": ""}
