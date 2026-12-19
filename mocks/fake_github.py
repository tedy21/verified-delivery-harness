"""A fake GitHub for tests: the few REST calls the harness uses, plus real git over http (`git http-backend`).

It checks what github.com documents: the App JWT (RS256, issuer, expiry), token expiry and scope, and Basic
authentication on push. It is written from the public docs, so passing against it does not show that the real
service accepts the same calls.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

ORG, CLIENT_ID, INSTALLATION = "acme-products", "Iv23fakeclientid", "4242"


def new_key() -> tuple[str, Any]:
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                          serialization.NoEncryption()).decode()
    return pem, k.public_key()


class FakeGitHub:
    def __init__(self, root: Path) -> None:
        self.root = root
        (root / ORG).mkdir(parents=True)
        self.pem, self.public = new_key()
        self.tokens: dict[str, dict[str, Any]] = {}
        self.requests: list[tuple[str, str]] = []  # method, path with query
        self.created: list[dict[str, Any]] = []
        self.fail: list[tuple[str, str, int]] = []  # one-shot failures: method, path prefix, status
        self.lose_create_answer = False  # create the repository, then answer 502
        self.deny_create = self.reject_push = self.drop_push = False
        self.wrong_sha = False  # accept a push, then point main at another commit
        self.hidden: set[str] = set()  # repositories that exist but the installation cannot see
        self.meta: dict[str, dict[str, Any]] = {}  # overrides for a repository's REST answer
        self.issues: list[dict[str, Any]] = []
        self.lose_issue_answer = False  # create the issue, then answer 502
        self.ttl = 3600
        self.url = ""

    def bare(self, name: str) -> Path:
        return self.root / ORG / f"{name}.git"

    def add_repo(self, name: str, **meta: Any) -> None:
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.bare(name))], check=True)
        self.meta[name] = meta

    def repo(self, name: str) -> dict[str, Any]:
        return {"name": name, "full_name": f"{ORG}/{name}", "private": True, "archived": False, **self.meta.get(name, {})}

    def move_main(self, name: str) -> None:
        g = ["git", "-C", str(self.bare(name)), "-c", "user.name=x", "-c", "user.email=x@x"]
        sha = subprocess.run([*g, "commit-tree", "main^{tree}", "-m", "other"], capture_output=True, text=True).stdout
        subprocess.run([*g, "update-ref", "refs/heads/main", sha.strip()], check=True)

    def revoke_all(self) -> None:
        for t in self.tokens.values():
            t["expires"] = 0

    def live(self, value: str) -> dict[str, Any] | None:
        t = self.tokens.get(value)
        return t if t and t["expires"] > time.time() else None

    # --- REST ---------------------------------------------------------------------------------------
    def api(self, method: str, path: str, auth: str, body: dict[str, Any], query: str = "") -> tuple[int, Any]:
        for f in self.fail:
            if f[0] == method and path.startswith(f[1]):
                self.fail.remove(f)
                return f[2], {"message": f"injected {f[2]}"}
        bearer = auth.removeprefix("Bearer ")
        if path.startswith("/app/installations/"):
            try:
                claims = jwt.decode(bearer, self.public, algorithms=["RS256"], issuer=CLIENT_ID)
                assert claims["exp"] - time.time() <= 600
            except (jwt.PyJWTError, AssertionError):
                return 401, {"message": "A JSON web token could not be decoded"}
            if path != f"/app/installations/{INSTALLATION}/access_tokens":
                return 404, {"message": "Not Found"}
            if any(n in self.hidden or not self.bare(n).exists() for n in body.get("repositories", [])):
                return 422, {"message": "There is at least one repository that does not exist"}
            value = f"ghs_123456_eyJhbGciOi.eyJpc3MiOi{len(self.tokens):04d}.c2ln-_{os.urandom(12).hex()}"
            exp = time.time() + self.ttl
            self.tokens[value] = {"expires": exp, "repositories": body.get("repositories"),
                                  "permissions": body.get("permissions")}
            return 201, {"token": value, "expires_at": datetime.fromtimestamp(exp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        tok = self.live(bearer)
        if tok is None:
            return 401, {"message": "Bad credentials"}
        if path.startswith(f"/repos/{ORG}/") and path.endswith("/issues"):
            if method == "GET":
                page = int(query.rpartition("page=")[2])
                return 200, self.issues[(page - 1) * 100: page * 100]
            self.issues.append({"number": len(self.issues) + 1, **body})
            if self.lose_issue_answer:
                self.lose_issue_answer = False
                return 502, {"message": "Bad gateway"}
            return 201, self.issues[-1]
        if method == "GET" and path.startswith(f"/repos/{ORG}/"):
            name = path.rsplit("/", 1)[1]
            seen = self.bare(name).exists() and name not in self.hidden
            return (200, self.repo(name)) if seen else (404, {"message": "Not Found"})
        if method == "POST" and path == f"/orgs/{ORG}/repos":
            if self.deny_create or tok["repositories"]:
                return 403, {"message": "Resource not accessible by integration"}
            if self.bare(body["name"]).exists():
                return 422, {"message": "Repository creation failed."}
            self.add_repo(body["name"], private=body["private"])
            self.created.append(body)
            if self.lose_create_answer:
                self.lose_create_answer = False
                return 502, {"message": "Bad gateway"}
            return 201, self.repo(body["name"])
        return 404, {"message": "Not Found"}

    # --- git over http --------------------------------------------------------------------------------
    def git_allowed(self, path: str, auth: str) -> bool:
        try:
            user, _, value = base64.b64decode(auth.removeprefix("Basic ")).decode().partition(":")
        except ValueError:
            return False
        tok, name = self.live(value), path.split("/")[2].removesuffix(".git")
        return bool(user == "x-access-token" and tok and (not tok["repositories"] or name in tok["repositories"]))

    def git(self, h: BaseHTTPRequestHandler, path: str, query: str, data: bytes) -> tuple[int, dict[str, str], bytes]:
        if self.reject_push and "receive-pack" in path + query:
            return 403, {}, b"denied"
        if self.drop_push and path.endswith("/git-receive-pack"):
            return 500, {}, b""
        env = {"PATH": os.environ["PATH"], "GIT_PROJECT_ROOT": str(self.root), "GIT_HTTP_EXPORT_ALL": "1",
               "REQUEST_METHOD": h.command, "PATH_INFO": path, "QUERY_STRING": query, "REMOTE_USER": "app",
               "CONTENT_TYPE": h.headers.get("Content-Type", ""), "CONTENT_LENGTH": str(len(data)),
               "HTTP_CONTENT_ENCODING": h.headers.get("Content-Encoding", ""),
               "GIT_PROTOCOL": h.headers.get("Git-Protocol", "")}
        out = subprocess.run(["git", "http-backend"], input=data, env=env, capture_output=True).stdout
        head, _, body = out.partition(b"\r\n\r\n")
        headers = dict(x.split(": ", 1) for x in head.decode().split("\r\n") if ": " in x)
        if self.wrong_sha and path.endswith("/git-receive-pack"):
            self.move_main(path.split("/")[2].removesuffix(".git"))
        return int(headers.pop("Status", "200").split()[0]), headers, body


@contextmanager
def fake_github(root: Path) -> Iterator[FakeGitHub]:
    gh = FakeGitHub(root)

    class Handler(BaseHTTPRequestHandler):
        def _handle(self) -> None:
            data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            gh.requests.append((self.command, self.path))
            path, _, query = self.path.partition("?")
            auth, headers = self.headers.get("Authorization", ""), {}
            if path.startswith(f"/{ORG}/"):
                if gh.git_allowed(path, auth):
                    status, headers, body = gh.git(self, path, query, data)
                else:
                    status, headers, body = 401, {"WWW-Authenticate": 'Basic realm="GitHub"'}, b""
            else:
                status, obj = gh.api(self.command, path, auth, json.loads(data or b"{}"), query)
                body = json.dumps(obj).encode()
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = _handle

        def log_message(self, *a: Any) -> None:
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    gh.url = f"http://127.0.0.1:{srv.server_port}"
    try:
        yield gh
    finally:
        srv.shutdown()
        srv.server_close()
