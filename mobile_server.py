#!/usr/bin/env python3
"""
AntiRoute Mobile Gateway & Companion Server
Provides a mobile-first Web Chat PWA and standard OpenAI/Anthropic API endpoint
accessible directly from smartphones on local Wi-Fi, Hotspot, and Tailscale networks.
"""

import os
import sys
import ssl
import json
import time
import base64
import signal
import socket
import secrets
import shutil
import threading
import subprocess
import urllib.request
import urllib.error
import urllib.parse
import http.client
from http.server import HTTPServer, ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from typing import List, Dict, Tuple, Optional
import io

BASE_DIR = Path(__file__).resolve().parent
MOBILE_DIR = BASE_DIR / "mobile"
PID_PATH = BASE_DIR / "mobile.pid"
LOG_PATH = BASE_DIR / "mobile.log"
AUTH_DIR = BASE_DIR / ".auth"
TOKEN_PATH = AUTH_DIR / "mobile_token"
CERT_DIR = AUTH_DIR / "certs"
CA_CERT_PATH = CERT_DIR / "ca.crt"
CA_KEY_PATH = CERT_DIR / "ca.key"
SERVER_CERT_PATH = CERT_DIR / "server.crt"
SERVER_KEY_PATH = CERT_DIR / "server.key"

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8318
DEFAULT_HTTPS_PORT = 8319
PROXY_HOST = "127.0.0.1"
PROXY_PORT = 8317
API_KEY = "sk-antigravity-claude"

ACTIVE_HTTP_PORT: Optional[int] = DEFAULT_PORT
ACTIVE_HTTPS_PORT: Optional[int] = None
ACTIVE_CA_CERT_PATH: Path = CA_CERT_PATH


def get_or_create_mobile_token() -> str:
    """Return existing per-install mobile auth token or generate a secure new one with 0600 permissions."""
    env_token = os.environ.get("ANTIROUTE_MOBILE_TOKEN") or os.environ.get("MOBILE_TOKEN")
    if env_token and env_token.strip():
        return env_token.strip()

    AUTH_DIR.mkdir(parents=True, exist_ok=True)
    if TOKEN_PATH.exists():
        try:
            tok = TOKEN_PATH.read_text().strip()
            if tok and len(tok) >= 16:
                return tok
        except Exception:
            pass

    new_token = secrets.token_urlsafe(32)
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        mode = 0o600
        fd = os.open(str(TOKEN_PATH), flags, mode)
        with os.fdopen(fd, "w") as f:
            f.write(new_token + "\n")
        try:
            os.chmod(TOKEN_PATH, 0o600)
        except OSError:
            pass
    except Exception:
        pass
    return new_token


def get_mobile_url(
    ip: Optional[str] = None,
    port: int = DEFAULT_PORT,
    include_token: bool = True,
    https: bool = False,
) -> str:
    """Return the mobile gateway URL (HTTP or HTTPS) with optional authentication token parameter."""
    target_ip = ip or get_primary_ip()
    scheme = "https" if https else "http"
    base = f"{scheme}://{target_ip}:{port}"
    if include_token:
        token = get_or_create_mobile_token()
        return f"{base}?token={token}"
    return base


def _chmod_private_key(path: Path):
    """Restrict private key file permissions to owner read/write (0600)."""
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _build_san_entries(extra_ips: Optional[List[str]] = None) -> List[str]:
    """Collect deduplicated Subject Alternative Name entries for localhost and LAN IPs."""
    ips = ["127.0.0.1"]
    for _, ip in get_lan_ips():
        if ip and ip not in ips and ":" not in ip:
            ips.append(ip)
    if extra_ips:
        for candidate in extra_ips:
            c = (candidate or "").strip()
            if c and c not in ("0.0.0.0", "::") and c not in ips and ":" not in c:
                ips.append(c)

    entries = ["DNS:localhost"]
    for ip in ips:
        entries.append(f"IP:{ip}")
    return entries


def _run_openssl(args: List[str]) -> bool:
    """Execute openssl command quietly, returning True on success."""
    if not shutil.which("openssl"):
        return False
    res = subprocess.run(["openssl", *args], capture_output=True, text=True, timeout=15)
    return res.returncode == 0


def ensure_tls_certificates(
    cert_dir: Path = CERT_DIR,
    extra_ips: Optional[List[str]] = None,
) -> Tuple[Optional[Path], Optional[Path], Optional[Path]]:
    """
    Ensure a persistent local Root CA and SAN-matched server certificate exist.
    Returns (server_cert, server_key, ca_cert) or (None, None, None) if unavailable.
    """
    if not shutil.which("openssl"):
        return None, None, None

    cert_dir.mkdir(parents=True, exist_ok=True)
    ca_cert = cert_dir / "ca.crt"
    ca_key = cert_dir / "ca.key"
    server_cert = cert_dir / "server.crt"
    server_key = cert_dir / "server.key"
    san_file = cert_dir / "server.san"

    # 1. Generate persistent local Root CA if missing
    if not (ca_cert.exists() and ca_key.exists()):
        ca_key.unlink(missing_ok=True)
        ca_cert.unlink(missing_ok=True)
        if not _run_openssl(["genrsa", "-out", str(ca_key), "2048"]):
            return None, None, None
        _chmod_private_key(ca_key)
        ok = _run_openssl([
            "req", "-x509", "-new", "-nodes",
            "-key", str(ca_key),
            "-sha256", "-days", "3650",
            "-out", str(ca_cert),
            "-subj", "/CN=AntiRoute Local Mobile CA/O=AntiRoute",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,digitalSignature,keyCertSign,cRLSign",
        ])
        if not ok:
            return None, None, None

    _chmod_private_key(ca_key)

    # 2. Generate or refresh leaf server cert when missing or LAN IPs changed
    san_entries = _build_san_entries(extra_ips=extra_ips)
    san_line = ",".join(san_entries)
    existing_san = san_file.read_text().strip() if san_file.exists() else ""

    if not (server_cert.exists() and server_key.exists()) or existing_san != san_line:
        csr_path = cert_dir / "server.csr"
        ext_path = cert_dir / "server.ext"
        serial_path = cert_dir / "ca.srl"
        try:
            if not server_key.exists():
                if not _run_openssl(["genrsa", "-out", str(server_key), "2048"]):
                    return None, None, None
            _chmod_private_key(server_key)

            if not _run_openssl([
                "req", "-new",
                "-key", str(server_key),
                "-out", str(csr_path),
                "-subj", "/CN=antiroute-mobile/O=AntiRoute",
            ]):
                return None, None, None

            ext_path.write_text(
                "basicConstraints=CA:FALSE\n"
                "keyUsage=critical,digitalSignature,keyEncipherment\n"
                "extendedKeyUsage=serverAuth\n"
                f"subjectAltName={san_line}\n"
            )
            ok = _run_openssl([
                "x509", "-req",
                "-in", str(csr_path),
                "-CA", str(ca_cert),
                "-CAkey", str(ca_key),
                "-CAcreateserial",
                "-out", str(server_cert),
                "-days", "825",
                "-sha256",
                "-extfile", str(ext_path),
            ])
            if not ok:
                return None, None, None
            san_file.write_text(san_line + "\n")
        finally:
            csr_path.unlink(missing_ok=True)
            ext_path.unlink(missing_ok=True)
            serial_path.unlink(missing_ok=True)

    _chmod_private_key(server_key)
    return server_cert, server_key, ca_cert


def create_ssl_context(cert_path: Path, key_path: Path) -> ssl.SSLContext:
    """Create a hardened TLS server SSLContext using the provided cert and key."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    return ctx


def create_https_server(
    host: str,
    port: int,
    cert_dir: Path = CERT_DIR,
    extra_ips: Optional[List[str]] = None,
) -> Tuple[Optional[ThreadingHTTPServer], Optional[Path]]:
    """Create and TLS-wrap a ThreadingHTTPServer, returning (server, ca_cert_path)."""
    server_cert, server_key, ca_cert = ensure_tls_certificates(cert_dir=cert_dir, extra_ips=extra_ips)
    if not (server_cert and server_key and ca_cert):
        return None, None

    ssl_ctx = create_ssl_context(server_cert, server_key)
    httpd = ThreadingHTTPServer((host, port), MobileRequestHandler)
    httpd.socket = ssl_ctx.wrap_socket(httpd.socket, server_side=True)
    return httpd, ca_cert


def get_active_tunnel_url() -> Optional[str]:
    """Return active public HTTPS tunnel URL if tunnel.pid is alive and tunnel.url exists."""
    pid_file = BASE_DIR / "tunnel.pid"
    url_file = BASE_DIR / "tunnel.url"
    if not (pid_file.exists() and url_file.exists()):
        return None
    try:
        pid = int(pid_file.read_text().strip())
        os.kill(pid, 0)
        url = url_file.read_text().strip()
        return url if url.startswith("https://") else None
    except (ValueError, OSError):
        return None


def get_lan_ips() -> List[Tuple[str, str]]:
    """Detect LAN and interface IP addresses for smartphone connection."""
    ips = []
    # Primary default gateway route
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ips.append(("Wi-Fi / LAN", s.getsockname()[0]))
    except Exception:
        pass

    # Inspect network interfaces
    try:
        import subprocess
        res = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=2)
        for raw_ip in res.stdout.strip().split():
            ip = raw_ip.strip()
            if ip and not ip.startswith("127.") and ":" not in ip:
                if not any(ip == existing[1] for existing in ips):
                    label = "Hotspot / Network" if ip.startswith("192.168.43.") or ip.startswith("172.") else "Interface"
                    ips.append((label, ip))
    except Exception:
        pass

    if not ips:
        ips.append(("Local", "127.0.0.1"))
    return ips


def get_primary_ip() -> str:
    """Return the primary LAN IP or 127.0.0.1."""
    lan_ips = get_lan_ips()
    return lan_ips[0][1] if lan_ips else "127.0.0.1"


def print_ascii_qr(url: str):
    """Print ASCII QR Code directly to terminal for camera scanning."""
    try:
        import qrcode
        qr = qrcode.QRCode(box_size=1, border=2)
        qr.add_data(url)
        qr.make(fit=True)
        print("\n" + "=" * 60)
        print(f" 📱 SCAN QR CODE WITH SMARTPHONE CAMERA TO CHAT:")
        print(f"    URL: {url}")
        print("=" * 60)
        qr.print_ascii(invert=True)
        print("=" * 60 + "\n")
    except Exception as e:
        print(f"(QR generator unavailable: {e})")


class MobileRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler for AntiRoute Mobile Gateway."""

    server_version = "AntiRouteMobile/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        # Silence routine request logging unless needed for debug
        pass

    def send_cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS, PATCH")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, x-api-key, anthropic-version")
        self.send_header("Access-Control-Expose-Headers", "*")

    def send_error_response(self, code: int, message: str, content_type: str = "application/json"):
        """Send an error response with proper framing (Content-Length) for HTTP/1.1 keep-alive clients."""
        if content_type.startswith("application/json"):
            body = json.dumps({"error": message}).encode("utf-8")
        else:
            body = message.encode("utf-8")

        self.send_response(code)
        self.send_cors_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def is_authorized(self) -> bool:
        """Verify client authentication via Authorization header, x-api-key, or query parameter."""
        valid_tokens = {get_or_create_mobile_token(), API_KEY}

        # 1. Authorization header (Bearer <token> or raw <token>)
        auth_hdr = self.headers.get("Authorization", "")
        if auth_hdr.startswith("Bearer "):
            token = auth_hdr[7:].strip()
            if token in valid_tokens:
                return True
        elif auth_hdr.strip() in valid_tokens:
            return True

        # 2. Custom header variants
        for hdr_name in ["x-api-key", "X-Antiroute-Token", "X-API-Key"]:
            val = self.headers.get(hdr_name, "").strip()
            if val and val in valid_tokens:
                return True

        # 3. URL Query parameter ?token= or ?api_key=
        if "?" in self.path:
            query = urllib.parse.urlparse(self.path).query
            params = urllib.parse.parse_qs(query)
            for param_name in ["token", "api_key", "key"]:
                if param_name in params:
                    for t in params[param_name]:
                        if t.strip() in valid_tokens:
                            return True

        return False

    def send_unauthorized(self, message: str = "Unauthorized: Missing or invalid authentication token"):
        """Send 401 Unauthorized in OpenAI API error format."""
        body = json.dumps({
            "error": {
                "message": message,
                "type": "authentication_error",
                "code": 401
            }
        }).encode("utf-8")
        self.send_response(401)
        self.send_cors_headers()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):
        """Handle HEAD requests similarly to GET without body."""
        self.do_GET()

    def do_OPTIONS(self):
        """Handle CORS preflight requests."""
        self.send_response(204)
        self.send_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        parsed_path = self.path.split("?")[0]

        # 1. Root and Web Chat SPA
        if parsed_path in ["/", "/chat", "/index.html"]:
            self.serve_file(MOBILE_DIR / "index.html", "text/html; charset=utf-8")
            return

        # 2. Setup Guide
        if parsed_path in ["/setup", "/setup.html", "/guide"]:
            self.serve_file(MOBILE_DIR / "setup.html", "text/html; charset=utf-8")
            return

        # 3. PWA Manifest & Service Worker
        if parsed_path == "/manifest.json":
            self.serve_file(MOBILE_DIR / "manifest.json", "application/manifest+json")
            return

        if parsed_path in ["/sw.js", "/service-worker.js"]:
            self.serve_file(MOBILE_DIR / "sw.js", "application/javascript")
            return

        # 4. App Icon & Local CA Certificate
        if parsed_path == "/icon.svg":
            self.serve_file(MOBILE_DIR / "icon.svg", "image/svg+xml")
            return

        if parsed_path in ["/ca.crt", "/antiroute-ca.crt"]:
            self.serve_ca_cert()
            return

        # 5. Status API (sanitized health info only, no secrets)
        if parsed_path == "/api/status":
            self.handle_api_status()
            return

        # 6. QR Code Image Generator API (restricted to localhost or authenticated requests)
        if parsed_path == "/api/qr":
            client_ip = self.client_address[0] if self.client_address else "127.0.0.1"
            is_local = client_ip in ("127.0.0.1", "::1", "localhost")
            if not is_local and not self.is_authorized():
                self.send_error_response(403, "QR code generation is restricted to localhost or authenticated clients")
                return
            self.handle_api_qr()
            return

        # 7. Proxy API calls (/v1/...) to cli-proxy-api (authentication mandatory)
        if parsed_path.startswith("/v1/"):
            if not self.is_authorized():
                self.send_unauthorized()
                return
            self.proxy_request("GET")
            return

        # Not found fallback
        self.send_error_response(404, "Endpoint not found")

    def do_POST(self):
        parsed_path = self.path.split("?")[0]
        if parsed_path.startswith("/v1/"):
            if not self.is_authorized():
                self.send_unauthorized()
                return
            self.proxy_request("POST")
            return

        self.send_error_response(404, "Endpoint not found")

    def is_https_request(self) -> bool:
        """Return True if the current request arrived over TLS."""
        return isinstance(self.connection, ssl.SSLSocket)

    def get_ca_cert_path(self) -> Optional[Path]:
        """Return the active local CA certificate path, generating certs if needed."""
        server_ca = getattr(self.server, "ca_cert_path", None)
        if server_ca and Path(server_ca).exists():
            return Path(server_ca)
        if ACTIVE_CA_CERT_PATH.exists():
            return ACTIVE_CA_CERT_PATH
        _, _, ca_cert = ensure_tls_certificates()
        return ca_cert

    def serve_ca_cert(self):
        """Serve the public local Root CA certificate for smartphone installation."""
        ca_path = self.get_ca_cert_path()
        if not ca_path or not ca_path.exists():
            self.send_error_response(404, "Local CA certificate unavailable")
            return

        content = ca_path.read_bytes()
        self.send_response(200)
        self.send_cors_headers()
        self.send_header("Content-Type", "application/x-x509-ca-cert")
        self.send_header("Content-Disposition", 'attachment; filename="antiroute-ca.crt"')
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def serve_file(self, filepath: Path, content_type: str):
        if not filepath.exists():
            self.send_error_response(404, "File not found", content_type="text/plain; charset=utf-8")
            return

        content = filepath.read_bytes()
        self.send_response(200)
        self.send_cors_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def handle_api_status(self):
        lan_ips = get_lan_ips()
        primary_ip = lan_ips[0][1] if lan_ips else "127.0.0.1"

        # Check cli-proxy-api health
        proxy_healthy = False
        models = []
        try:
            req = urllib.request.Request(f"http://{PROXY_HOST}:{PROXY_PORT}/v1/models", headers={"Authorization": f"Bearer {API_KEY}"})
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                if resp.status == 200:
                    proxy_healthy = True
                    data = json.loads(resp.read().decode("utf-8"))
                    models = [m.get("id") for m in data.get("data", [])]
        except Exception:
            pass

        is_tls = self.is_https_request()
        bound_port = self.server.server_address[1] if hasattr(self.server, "server_address") else DEFAULT_PORT
        http_port = None if (is_tls and ACTIVE_HTTP_PORT is None) else (ACTIVE_HTTP_PORT or (DEFAULT_PORT if is_tls else bound_port))
        https_port = bound_port if is_tls else (getattr(self.server, "paired_https_port", None) or ACTIVE_HTTPS_PORT)
        ca_scheme = "https" if (is_tls or http_port is None) else "http"
        ca_port = bound_port if is_tls else (http_port or https_port or DEFAULT_PORT)

        info = {
            "status": "online" if proxy_healthy else "proxy_offline",
            "proxy_online": proxy_healthy,
            "primary_ip": primary_ip,
            "interfaces": lan_ips,
            "mobile_chat_url": get_mobile_url(primary_ip, http_port or DEFAULT_PORT, include_token=False),
            "mobile_setup_url": f"http://{primary_ip}:{http_port or DEFAULT_PORT}/setup",
            "api_endpoint": f"http://{primary_ip}:{http_port or DEFAULT_PORT}/v1",
            "https_enabled": bool(https_port),
            "https_port": https_port,
            "mobile_https_url": get_mobile_url(primary_ip, https_port, include_token=False, https=True) if https_port else None,
            "mobile_https_setup_url": f"https://{primary_ip}:{https_port}/setup" if https_port else None,
            "https_api_endpoint": f"https://{primary_ip}:{https_port}/v1" if https_port else None,
            "ca_cert_url": f"{ca_scheme}://{primary_ip}:{ca_port}/ca.crt",
            "tunnel_url": get_active_tunnel_url(),
            "direct_proxy_endpoint": f"http://127.0.0.1:{PROXY_PORT}/v1",
            "models": models or ["gemini-3.8-flash-high", "gemini-3.1-pro-preview"],
            "server_time": time.time()
        }
        data = json.dumps(info, indent=2).encode("utf-8")
        self.send_response(200)
        self.send_cors_headers()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def handle_api_qr(self):
        primary_ip = get_primary_ip()
        query = urllib.parse.urlparse(self.path).query
        params = urllib.parse.parse_qs(query)
        req_scheme = (params.get("scheme", [""])[0] or "").lower()
        want_https = self.is_https_request() or req_scheme == "https" or params.get("https", [""])[0] in ("1", "true", "yes")
        bound_port = self.server.server_address[1] if hasattr(self.server, "server_address") else DEFAULT_PORT
        https_port = bound_port if self.is_https_request() else (getattr(self.server, "paired_https_port", None) or ACTIVE_HTTPS_PORT)
        if want_https and https_port:
            url = get_mobile_url(primary_ip, https_port, include_token=True, https=True)
        else:
            url = get_mobile_url(primary_ip, bound_port, include_token=True, https=False)
        try:
            import qrcode
            qr = qrcode.QRCode(version=1, box_size=8, border=2)
            qr.add_data(url)
            qr.make(fit=True)
            img = qr.make_image(fill_color="#090d16", back_color="#ffffff")
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            png_bytes = buf.getvalue()
        except Exception:
            # Fallback 1x1 PNG image if qrcode or PIL is not installed
            png_bytes = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
            )

        self.send_response(200)
        self.send_cors_headers()
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(png_bytes)))
        self.send_header("Cache-Control", "private, no-cache")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(png_bytes)

    def proxy_request(self, method: str):
        """Proxy incoming request to cli-proxy-api with real-time SSE streaming support."""
        if not self.is_authorized():
            self.send_unauthorized()
            return

        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length) if content_length > 0 else None

        # Build forward headers
        forward_headers = {}
        for key, val in self.headers.items():
            k_low = key.lower()
            if k_low not in ["host", "content-length", "connection", "authorization"]:
                forward_headers[key] = val

        # Forward authenticated requests to internal daemon using backend API key
        forward_headers["Authorization"] = f"Bearer {API_KEY}"
        forward_headers["Host"] = f"{PROXY_HOST}:{PROXY_PORT}"

        conn = None
        try:
            conn = http.client.HTTPConnection(PROXY_HOST, PROXY_PORT, timeout=60)
            conn.request(method, self.path, body=body, headers=forward_headers)
            resp = conn.getresponse()

            # Send status code
            self.send_response(resp.status)
            self.close_connection = True

            # Send response headers
            is_event_stream = False
            for k, v in resp.getheaders():
                k_low = k.lower()
                if k_low == "content-type" and "text/event-stream" in v:
                    is_event_stream = True
                if k_low not in ["connection", "transfer-encoding", "access-control-allow-origin", "access-control-allow-headers"]:
                    self.send_header(k, v)

            self.send_header("Connection", "close")
            self.send_cors_headers()
            self.end_headers()

            # Stream body to client
            while True:
                chunk = resp.read(1024)
                if not chunk:
                    break
                self.wfile.write(chunk)
                if is_event_stream:
                    self.wfile.flush()
                    if b"data: [DONE]" in chunk or b"message_stop" in chunk:
                        break

            self.wfile.flush()
            if not self.is_https_request():
                try:
                    self.connection.shutdown(socket.SHUT_WR)
                except Exception:
                    pass

        except Exception as e:
            try:
                self.send_error_response(502, f"AntiRoute Mobile Gateway Proxy Error: {e}")
            except Exception:
                pass
        finally:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass


def get_mobile_pid() -> Optional[int]:
    """Return PID if mobile server process is running, else None."""
    if PID_PATH.exists():
        try:
            pid = int(PID_PATH.read_text().strip())
            os.kill(pid, 0)
            return pid
        except (ValueError, OSError):
            pass

    try:
        import subprocess
        res = subprocess.run(["pgrep", "-f", "mobile_server.py.*--serve"], capture_output=True, text=True)
        if res.returncode == 0 and res.stdout.strip():
            pids = [int(p) for p in res.stdout.strip().splitlines() if p.isdigit()]
            if pids:
                return pids[0]
    except Exception:
        pass
    return None


def run_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    https_port: Optional[int] = DEFAULT_HTTPS_PORT,
    https_only: bool = False,
    show_https_qr: bool = False,
):
    """Start the multi-threaded HTTP/HTTPS mobile gateway."""
    global ACTIVE_HTTP_PORT, ACTIVE_HTTPS_PORT, ACTIVE_CA_CERT_PATH

    PID_PATH.write_text(str(os.getpid()))

    def handle_signal(sig, frame):
        print("\nShutting down Mobile Gateway...")
        if PID_PATH.exists():
            PID_PATH.unlink(missing_ok=True)
        sys.exit(0)

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    extra_ips = [host] if host not in ("0.0.0.0", "::", "127.0.0.1") else None
    primary_ip = get_primary_ip()
    token = get_or_create_mobile_token()

    http_server = None
    https_server = None

    if https_only:
        ACTIVE_HTTP_PORT = None
        https_server, ca_cert = create_https_server(host, port, extra_ips=extra_ips)
        if not https_server:
            print("Failed to initialize TLS certificates for HTTPS-only mode.", file=sys.stderr)
            PID_PATH.unlink(missing_ok=True)
            sys.exit(1)
        ACTIVE_HTTPS_PORT = port
        if ca_cert:
            ACTIVE_CA_CERT_PATH = ca_cert
        qr_url = get_mobile_url(primary_ip, port, include_token=True, https=True)
    else:
        ACTIVE_HTTP_PORT = port
        http_server = ThreadingHTTPServer((host, port), MobileRequestHandler)
        if https_port and https_port > 0 and https_port != port:
            try:
                https_server, ca_cert = create_https_server(host, https_port, extra_ips=extra_ips)
                if https_server:
                    ACTIVE_HTTPS_PORT = https_port
                    http_server.paired_https_port = https_port
                    if ca_cert:
                        ACTIVE_CA_CERT_PATH = ca_cert
                else:
                    print("Warning: OpenSSL unavailable; continuing with HTTP only.", file=sys.stderr)
            except Exception as exc:
                print(f"Warning: Could not start HTTPS listener on port {https_port}: {exc}", file=sys.stderr)
                https_server = None
                ACTIVE_HTTPS_PORT = None
        else:
            ACTIVE_HTTPS_PORT = None

        use_https_qr = bool(show_https_qr and https_server)
        qr_port = ACTIVE_HTTPS_PORT if use_https_qr else port
        qr_url = get_mobile_url(primary_ip, qr_port, include_token=True, https=use_https_qr)

    print("==================================================================")
    print(" ✦ AntiRoute Mobile Gateway & Web Chat Cockpit ✦")
    print("==================================================================")
    if http_server:
        print(f"• HTTP Listening on:   http://{host}:{port}")
        print(f"• Smartphone Web Chat: {get_mobile_url(primary_ip, port, include_token=True)}")
        print(f"• Mobile OpenAI API:   http://{primary_ip}:{port}/v1")
    if https_server:
        active_tls_port = ACTIVE_HTTPS_PORT or port
        print(f"• HTTPS Listening on:  https://{host}:{active_tls_port}")
        print(f"• LAN HTTPS Web Chat:  {get_mobile_url(primary_ip, active_tls_port, include_token=True, https=True)}")
        print(f"• LAN HTTPS API:       https://{primary_ip}:{active_tls_port}/v1")
        ca_scheme = "http" if http_server else "https"
        ca_port = port if http_server else active_tls_port
        print(f"• Local CA Cert:       {ca_scheme}://{primary_ip}:{ca_port}/ca.crt")
    print(f"• Smartphone Setup:    {'https' if https_only else 'http'}://{primary_ip}:{port}/setup")
    print(f"• Access Token:        {token}")
    print(f"• Direct Proxy API:    http://127.0.0.1:{PROXY_PORT}/v1")
    print("==================================================================")

    print_ascii_qr(qr_url)

    https_thread = None
    if https_server and http_server:
        https_thread = threading.Thread(target=https_server.serve_forever, daemon=True)
        https_thread.start()

    main_server = http_server or https_server
    try:
        main_server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if https_server and https_server is not main_server:
            https_server.shutdown()
            https_server.server_close()
        main_server.server_close()
        if PID_PATH.exists():
            PID_PATH.unlink(missing_ok=True)


def start_daemon(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    https_port: Optional[int] = DEFAULT_HTTPS_PORT,
    https_only: bool = False,
) -> Tuple[bool, str]:
    """Start mobile server in background daemon mode."""
    existing_pid = get_mobile_pid()
    if existing_pid:
        primary_ip = get_primary_ip()
        scheme = "https" if https_only else "http"
        return True, f"Mobile Gateway is already running (PID {existing_pid}) at {scheme}://{primary_ip}:{port}"

    cmd = [sys.executable, str(Path(__file__).resolve()), "--serve", "--host", host, "--port", str(port)]
    if https_only:
        cmd.append("--https-only")
    elif https_port is None or https_port <= 0:
        cmd.append("--no-https")
    else:
        cmd.extend(["--https-port", str(https_port)])

    with open(LOG_PATH, "a") as log_f:
        proc = subprocess.Popen(cmd, stdout=log_f, stderr=log_f, start_new_session=True)

    time.sleep(1)
    if proc.poll() is None:
        PID_PATH.write_text(str(proc.pid))
        primary_ip = get_primary_ip()
        scheme = "https" if https_only else "http"
        https_note = f" and https://{primary_ip}:{https_port}" if (not https_only and https_port and https_port > 0) else ""
        return True, f"Mobile Gateway successfully started (PID {proc.pid}) at {scheme}://{primary_ip}:{port}{https_note}"
    else:
        return False, f"Failed to start Mobile Gateway. Check {LOG_PATH}"


def stop_daemon() -> Tuple[bool, str]:
    """Stop running mobile server daemon."""
    pid = get_mobile_pid()
    if not pid:
        return True, "Mobile Gateway is not running."

    try:
        os.kill(pid, signal.SIGTERM)
        for _ in range(15):
            time.sleep(0.2)
            try:
                os.kill(pid, 0)
            except OSError:
                PID_PATH.unlink(missing_ok=True)
                return True, f"Mobile Gateway (PID {pid}) stopped."
        # Force kill if still alive
        os.kill(pid, signal.SIGKILL)
        PID_PATH.unlink(missing_ok=True)
        return True, f"Mobile Gateway (PID {pid}) forcibly terminated."
    except Exception as e:
        PID_PATH.unlink(missing_ok=True)
        return False, f"Error stopping Mobile Gateway: {e}"


def _is_local_port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="AntiRoute Mobile Gateway & Web Chat")
    parser.add_argument("--serve", action="store_true", help="Run the server loop")
    parser.add_argument("--start", action="store_true", help="Start daemon in background")
    parser.add_argument("--stop", action="store_true", help="Stop background daemon")
    parser.add_argument("--status", action="store_true", help="Check gateway status")
    parser.add_argument("--qr", action="store_true", help="Print terminal ASCII QR Code")
    parser.add_argument("--lan", action="store_true", help="Bind to 0.0.0.0 for LAN smartphone access")
    parser.add_argument("--host", default=None, help="Host interface to bind")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="HTTP port to listen on (or HTTPS port with --https-only)")
    parser.add_argument("--https-port", type=int, default=DEFAULT_HTTPS_PORT, help="HTTPS port for local LAN TLS (0 to disable)")
    parser.add_argument("--no-https", action="store_true", help="Disable the local HTTPS listener")
    parser.add_argument("--https-only", action="store_true", help="Serve HTTPS only on --port")
    parser.add_argument("--https", action="store_true", help="Show HTTPS URL/QR code for --qr and --status")

    args = parser.parse_args()

    # Determine host interface
    if args.lan:
        bind_host = "0.0.0.0"
    elif args.host:
        bind_host = args.host
    else:
        bind_host = DEFAULT_HOST

    https_port = None if args.no_https or args.https_port <= 0 else args.https_port

    if args.stop:
        ok, msg = stop_daemon()
        print(msg)
        sys.exit(0 if ok else 1)

    if args.status:
        pid = get_mobile_pid()
        primary_ip = get_primary_ip()
        token = get_or_create_mobile_token()
        tunnel_url = get_active_tunnel_url()
        if pid:
            print(f"Mobile Gateway: RUNNING (PID {pid})")
            if not args.https_only:
                print(f"HTTP URL:       http://{primary_ip}:{args.port}?token={token}")
            if https_port and _is_local_port_open(args.port if args.https_only else https_port):
                tls_p = args.port if args.https_only else https_port
                print(f"HTTPS URL:      https://{primary_ip}:{tls_p}?token={token}")
                print(f"CA Cert:        http://{primary_ip}:{args.port}/ca.crt")
            if tunnel_url:
                print(f"Tunnel HTTPS:   {tunnel_url}/?token={token}")
        else:
            print("Mobile Gateway: STOPPED")
        sys.exit(0)

    if args.qr:
        primary_ip = get_primary_ip()
        use_https = args.https or args.https_only
        qr_port = (args.port if args.https_only else (https_port or args.port)) if use_https else args.port
        mobile_url = get_mobile_url(primary_ip, qr_port, include_token=True, https=use_https)
        print_ascii_qr(mobile_url)
        sys.exit(0)

    if args.start:
        ok, msg = start_daemon(host=bind_host, port=args.port, https_port=https_port, https_only=args.https_only)
        print(msg)
        if ok:
            primary_ip = get_primary_ip()
            use_https = args.https or args.https_only
            qr_port = (args.port if args.https_only else (https_port or args.port)) if use_https else args.port
            mobile_url = get_mobile_url(primary_ip, qr_port, include_token=True, https=use_https)
            print_ascii_qr(mobile_url)
        sys.exit(0 if ok else 1)

    # Default: Run foreground server
    run_server(
        host=bind_host,
        port=args.port,
        https_port=https_port,
        https_only=args.https_only,
        show_https_qr=args.https,
    )
