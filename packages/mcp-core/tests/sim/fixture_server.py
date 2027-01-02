"""A loopback-only HTTPS fixture origin, not a forwarding proxy.

START_MODULE_CONTRACT
PURPOSE: Serve unchanged committed connector fixtures by method/host/path with scripted statuses and stalls.
SCOPE: Committed search/refusal fixtures, response sequences, Refresh/redirect headers, cancellable signal gates/hangs
       and an in-page API's POST with its CORS preflight (an empty-body OPTIONS answer).
DEPENDS: cryptography (a throwaway certificate); stdlib http.server,ssl,tempfile,threading,collections,dataclasses,datetime,pathlib,urllib.parse.
LINKS: M-CDP-SIM, R-CDP-SIM-INFRA.fixtures, R-CDP-SIM-S1, R-CDP-SIM-S2, R-CDP-SIM-S3, R-CDP-SIM-S4, R-CDP-SIM-S5, R-CDP-SIM-S6, R-CDP-SIM-S7, R-CDP-SIM-S9, R-CIAN-NATIVE-FETCH.
END_MODULE_CONTRACT
START_MODULE_MAP
  Reply: Describe a fixture response, including a status, headers or an intentional stall.
  Request: Record what the real browser requested and which scripted response it received.
  FixtureServer: Bind HTTPS to 127.0.0.1, select replies under a lock and stop held requests on reset/exit.
  fixture_bytes: Read only a fixture in the fixed committed-fixture inventory.
END_MODULE_MAP
"""

from __future__ import annotations

import ssl
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

# START_BLOCK_FIXTURE_INVENTORY
ROOT = Path(__file__).resolve().parents[4]
# No capture, generated page or arbitrary filesystem path can be registered.
FIXTURES = {
    "ozon_search": ("packages/ozon-connector/tests/fixtures/search_composer_live.json", "application/json"),
    "dns_search": ("packages/dns-connector/tests/fixtures/search_grid.html", "text/html"),
    "citilink_search": ("packages/citilink-connector/tests/fixtures/search_grid.html", "text/html"),
    "avito_search": ("packages/avito-connector/tests/fixtures/js_items_live.json", "application/json"),
    "refusal": ("packages/lamoda-connector/tests/fixtures/refusal_page_live.html", "text/html"),
    "cian_home_wrapped_fetch": ("packages/cian-connector/tests/fixtures/home_wrapped_fetch.html", "text/html"),
    "cian_captcha": ("packages/cian-connector/tests/fixtures/api_captcha_required.json", "application/json"),
}


def fixture_bytes(name: str | None) -> bytes:
    """A committed fixture's bytes; ``None`` is an empty body (a CORS preflight answer)."""
    return b"" if name is None else (ROOT / FIXTURES[name][0]).read_bytes()


@dataclass(frozen=True)
class Reply:
    fixture: str | None
    status: int = 200
    headers: tuple[tuple[str, str], ...] = ()
    hang: bool = False
    stall_body: bool = False
    wait_for: threading.Event | None = None
    arrived: threading.Event | None = None


@dataclass(frozen=True)
class Request:
    host: str
    target: str
    status: int | None
    fixture: str | None
    peer: str
    stalled: bool = False
    method: str = "GET"

    @property
    def path(self) -> str:
        return urlsplit(self.target).path


# END_BLOCK_FIXTURE_INVENTORY


@dataclass(slots=True)
class _Arrival:
    method: str
    stamp: float
    refusal_at: float | None = None


# START_BLOCK_HTTPS_SERVER


def _load_throwaway_cert(context: ssl.SSLContext) -> None:
    """A self-signed certificate made for this run only, so no private key is committed.

    Chrome runs with --ignore-certificate-errors, so the certificate only has to exist.
    """
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "cdp-sim.localhost")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    with tempfile.TemporaryDirectory(prefix="cdp-sim-tls-") as folder:
        cert_path, key_path = Path(folder, "cert.pem"), Path(folder, "key.pem")
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
        )
        context.load_cert_chain(cert_path, key_path)


class FixtureServer:
    """Replies repeat their last step; unregistered host/path pairs get an empty 404.

    The PEM key is public test material for this local server, not a credential.
    No handler resolves a host, fetches a URL, or serves a caller-supplied path.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._routes: dict[tuple[str, str, str], deque[Reply]] = {}
        self._requests: list[Request] = []
        self._arrivals: list[_Arrival] = []
        self._release = threading.Event()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self) -> None:
                self.request.settimeout(3.0)
                super().setup()

            def do_GET(self) -> None:
                owner._respond(self, owner._arrival(self))

            def do_POST(self) -> None:
                arrival = owner._arrival(self)
                self.rfile.read(int(self.headers.get("Content-Length") or 0))  # The query itself is not checked.
                owner._respond(self, arrival)

            def do_OPTIONS(self) -> None:
                owner._respond(self, owner._arrival(self))

            def log_message(self, format: str, *args: object) -> None:
                # No raw page, URL query or machine detail goes into pytest logs.
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2  # No TLS 1.0/1.1, even on loopback (CodeQL).
        _load_throwaway_cert(context)
        self._httpd.socket = context.wrap_socket(self._httpd.socket, server_side=True, do_handshake_on_connect=False)
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)

    @property
    def port(self) -> int:
        return self._httpd.server_address[1]

    @property
    def address(self) -> tuple[str, int]:
        return self._httpd.server_address

    @property
    def requests(self) -> tuple[Request, ...]:
        with self._lock:
            return tuple(self._requests)

    def route(self, host: str, path: str, *replies: Reply, method: str = "GET") -> None:
        if not replies or not path.startswith("/") or urlsplit(path).query:
            raise ValueError("a route needs a host, query-free path and at least one reply")
        for reply in replies:
            fixture_bytes(reply.fixture)  # Validate the fixed inventory before a request arrives.
            if not 200 <= reply.status <= 599:
                raise ValueError("unsupported scripted status")
        with self._lock:
            self._routes[(method.upper(), host.lower(), path)] = deque(replies)

    def reset(self) -> None:
        """Release the previous scenario's hangs and forget its routes and ledger."""
        with self._lock:
            self._release.set()
            self._release = threading.Event()
            self._routes.clear()
            self._requests.clear()
            self._arrivals.clear()

    def _arrival(self, handler: BaseHTTPRequestHandler) -> _Arrival:
        # Chrome maps background traffic to this same loopback listener. Keep all raw request
        # evidence in _requests, but time only explicitly routed arrivals, even before the POST body.
        host = (urlsplit("https://" + handler.headers.get("Host", "")).hostname or "").lower()
        path = urlsplit(handler.path).path
        with self._lock:
            arrival = _Arrival(handler.command, time.monotonic())
            if (handler.command, host, path) in self._routes:
                self._arrivals.append(arrival)
        return arrival

    def timing(self, started: float, elapsed: float) -> dict[str, int]:
        """Summarize routed arrivals within this call. Never infer delivery from a selected reply."""
        result = {"total_ms": round(elapsed * 1000), "posts": 0, "scripted_post_403": 0}
        with self._lock:
            for arrival in self._arrivals:
                delta = arrival.stamp - started
                if not 0 <= delta <= elapsed:
                    continue
                if arrival.method == "POST":
                    result["posts"] += 1
                    if arrival.refusal_at is not None and arrival.refusal_at - started <= elapsed:
                        result["scripted_post_403"] += 1
                key = f"first_{arrival.method.lower()}_ms"
                result.setdefault(key, round(delta * 1000))
        return result

    # START_CONTRACT: _respond
    # PURPOSE: Select one scripted reply without any upstream I/O, then write fixture bytes or hold the connection.
    # INPUTS: A local GET, OPTIONS or POST and its arrival marker. Host and path select the route.
    # OUTPUTS: Scripted status/body/headers, empty 404, or no response until reset/shutdown.
    # SIDE_EFFECTS: Append a request record; waiting never holds the route lock.
    # END_CONTRACT: _respond
    def _respond(self, handler: BaseHTTPRequestHandler, arrival: _Arrival) -> None:
        host = (urlsplit("https://" + handler.headers.get("Host", "")).hostname or "").lower()
        path = urlsplit(handler.path).path
        with self._lock:
            steps = self._routes.get((handler.command, host, path))
            reply = steps[0] if steps else None
            if reply is not None and reply.status == 403:
                arrival.refusal_at = time.monotonic()
            if steps and len(steps) > 1:
                steps.popleft()
            release = self._release
            self._requests.append(
                Request(
                    host,
                    handler.path,
                    None if reply and reply.hang else reply.status if reply else 404,
                    reply.fixture if reply else None,
                    handler.client_address[0],
                    bool(reply and (reply.hang or reply.stall_body)),
                    handler.command,
                )
            )
        if reply and reply.arrived:
            reply.arrived.set()
        if reply and reply.wait_for:
            # A real Refresh navigation waits here until the test signals that
            # the fixture origin has cleared the challenge. Reset also cancels
            # this gate, so a failed/cancelled test cannot strand a server thread.
            while not reply.wait_for.wait(0.05):
                if release.is_set():
                    handler.close_connection = True
                    return
        if reply and reply.hang:
            release.wait()
            return
        body = fixture_bytes(reply.fixture) if reply else b""
        try:
            handler.send_response(reply.status if reply else 404)
            handler.send_header(
                "Content-Type",
                (FIXTURES[reply.fixture][1] if reply and reply.fixture else "text/plain") + "; charset=utf-8",
            )
            handler.send_header("Content-Length", str(len(body)))
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Connection", "close")
            handler.send_header("X-Content-Type-Options", "nosniff")
            if reply:
                for name, value in reply.headers:
                    handler.send_header(name, value)
            handler.end_headers()
            if reply and reply.stall_body:
                # A prefix of the committed bytes commits the document, but never
                # completes parsing or fires DOMContentLoaded/load. No invented HTML.
                handler.wfile.write(body[: min(128, len(body) - 1)])
                handler.wfile.flush()
                release.wait()
            else:
                handler.wfile.write(body)
        except (ConnectionError, ssl.SSLError, TimeoutError):
            # Chrome closes a refused/timed-out owned tab before the held reply ends.
            pass
        finally:
            handler.close_connection = True

    def __enter__(self) -> FixtureServer:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.reset()
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)
        assert not self._thread.is_alive(), "simulator HTTPS thread did not stop"


# END_BLOCK_HTTPS_SERVER
