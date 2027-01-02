#!/usr/bin/env python3
"""Other websites must not be able to make the local app do things. No model needed.

    python3 scripts/test_server_guard.py
"""
import os, sys, tempfile, threading, urllib.error, urllib.request
from http.server import ThreadingHTTPServer

os.environ.update(LOCAL_ONLY="true", LOCAL_LLM_MODEL="writer:1b", LOCAL_LLM_BASE_URL="http://localhost:1/v1")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import feedback_db as db  # noqa: E402
db.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="guard_"), "test.db")
db.init_db()
import server  # noqa: E402

srv = ThreadingHTTPServer(("localhost", 0), server.CORSRequestHandler)
threading.Thread(target=srv.serve_forever, daemon=True).start()


def post(path, origin=None, kind="application/json"):
    headers = {"Content-Type": kind, **({"Origin": origin} if origin else {})}
    req = urllib.request.Request(f"http://localhost:{srv.server_port}{path}", data=b"{}", headers=headers)
    try:
        return urllib.request.urlopen(req, timeout=10).status
    except urllib.error.HTTPError as e:
        return e.code


for path in ("/api/copies", "/api/publish", "/api/learning/use", "/api/agreement/check"):
    assert post(path, "https://evil.example") == 403, path
    assert post(path, "null") == 403, path
    assert post(path, kind="text/plain") == 415, path
    for ok in (None, "http://localhost:5173", "http://127.0.0.1:5174"):
        assert post(path, ok) == 400, (path, ok)     # let in, then refused for its empty body
    print(f"  ok  {path}")
assert post("/api/copies", "http://localhost.evil.example") == 403
assert post("/api/unknown") == 404
srv.shutdown()
print("all passed")
