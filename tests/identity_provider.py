"""A stand-in for the sign-in of Microsoft, Google or a university, on this computer and over https.

It refuses what a real one refuses: a wrong secret, an unknown return address, a code that was
used before, and a code that somebody else's sign-in started.
"""

import base64
import json
import ssl
import threading
import time
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from secrets import token_urlsafe
from urllib.parse import parse_qs, unquote_plus, urlencode, urlsplit

import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID

CLIENT_ID = "thalven-test"
CLIENT_SECRET = "company secret/with+signs"  # Signs that must be encoded on the way.


def make_certificate(folder):
    """A certificate for 127.0.0.1 that only this test's service is told to trust."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "stand-in sign-in")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), False)
        .sign(key, hashes.SHA256())
    )
    public, private = folder / "provider.pem", folder / "provider.key"
    public.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    return public, private


class IdentityProvider(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, folder, people):
        super().__init__(("127.0.0.1", 0), _Pages)
        self.certificate, private = make_certificate(folder)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.certificate, private)
        # Each connection greets in its own thread, so an idle one cannot block the others.
        self.socket = context.wrap_socket(self.socket, server_side=True, do_handshake_on_connect=False)
        self.address = f"https://127.0.0.1:{self.server_port}"
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        # Who works here: a name and the groups, or None when the provider leaves them out.
        self.people = people
        self.returns_to = None  # The registered return address.
        self.down = False
        self.codes, self.id_tokens = {}, []
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def handle_error(self, *_):
        pass  # A refused certificate or a closed browser is part of the tests.

    def stop(self):
        self.shutdown()
        self.server_close()

    # --- what a real provider does ---

    def configuration(self):
        return {
            "issuer": self.address, "authorization_endpoint": self.address + "/authorize",
            "token_endpoint": self.address + "/token", "jwks_uri": self.address + "/keys",
            "token_endpoint_auth_methods_supported": ["client_secret_basic"],
        }

    def keys(self):
        public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
        return {"keys": [{**public, "kid": "key-1", "use": "sig"}]}

    def authorize(self, query):
        """The sign-in page, or the way back once the person has chosen."""
        asked = {name: values[0] for name, values in parse_qs(query).items()}
        if (
            asked.get("client_id") != CLIENT_ID or asked.get("redirect_uri") != self.returns_to
            or asked.get("response_type") != "code" or "openid" not in asked.get("scope", "").split()
            or asked.get("code_challenge_method") != "S256"
        ):
            return 400, "This service is not known here."
        person = asked.get("person")
        if person is None:
            links = "".join(
                f'<p><a href="/authorize?{escape(query)}&amp;person={name}">{name}</a></p>'
                for name in [*self.people, "cancel"]
            )
            return 200, f"<!doctype html><title>Company sign-in</title><h1>Who are you?</h1>{links}"
        back = {"state": asked["state"]}
        if person == "cancel":
            back["error"] = "access_denied"
        else:
            back["code"] = token_urlsafe(16)
            self.codes[back["code"]] = (person, asked["nonce"], asked["code_challenge"])
        return 302, f"{self.returns_to}?{urlencode(back)}"

    def token(self, form, authorization):
        sent = base64.b64decode(authorization.removeprefix("Basic ")).decode().split(":")
        if [unquote_plus(part) for part in sent] != [CLIENT_ID, CLIENT_SECRET]:
            return 401, {"error": "invalid_client"}
        # pop: a code works once.
        person, nonce, challenge = self.codes.pop(form.get("code"), (None, None, None))
        proof = base64.urlsafe_b64encode(sha256(form.get("code_verifier", "").encode()).digest())
        if person is None or proof.rstrip(b"=").decode() != challenge or form["redirect_uri"] != self.returns_to:
            return 400, {"error": "invalid_grant"}
        now = int(time.time())
        claims = {
            "iss": self.address, "aud": CLIENT_ID, "sub": person, "nonce": nonce, "iat": now, "exp": now + 300,
        }
        if self.people[person] is not None:
            claims["groups"] = self.people[person]
        self.id_tokens.append(jwt.encode(claims, self.key, algorithm="RS256", headers={"kid": "key-1"}))
        return 200, {"id_token": self.id_tokens[-1], "access_token": "not-used", "token_type": "Bearer"}


class _Pages(BaseHTTPRequestHandler):
    timeout = 30  # A browser may open a connection and never use it.

    def do_GET(self):
        path, query = urlsplit(self.path).path, urlsplit(self.path).query
        if self.server.down:
            return self.send(503, "down")
        if path == "/authorize":
            return self.send(*self.server.authorize(query))
        known = {"/.well-known/openid-configuration": self.server.configuration, "/keys": self.server.keys}
        return self.send(200, known[path]()) if path in known else self.send(404, "")

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        if self.server.down:
            return self.send(503, "down")
        form = {name: values[0] for name, values in parse_qs(body).items()}
        return self.send(*self.server.token(form, self.headers.get("Authorization", "")))

    def send(self, status, body):
        self.send_response(status)
        if status == 302:
            self.send_header("Location", body)
            body = ""
        kind = "text/html" if isinstance(body, str) else "application/json"
        content = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *_):
        pass
