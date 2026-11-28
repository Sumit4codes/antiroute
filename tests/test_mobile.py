#!/usr/bin/env python3
"""
Unit and integration tests for AntiRoute Mobile Gateway & Smartphone API
"""

import os
import sys
import ssl
import json
import time
import shutil
import socket
import tempfile
import threading
import subprocess
import http.server
import unittest
import urllib.request
import urllib.error
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

import proxy_manager as pm
import mobile_server


def is_port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


class MockProxyHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in ("/", "/health"):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"CLI Proxy API Server")
        elif self.path.startswith("/v1/models"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            payload = {
                "object": "list",
                "data": [
                    {"id": "gemini-3.8-flash-high", "object": "model"},
                    {"id": "gemini-3.1-pro-preview", "object": "model"}
                ]
            }
            self.wfile.write(json.dumps(payload).encode("utf-8"))
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"choices": [{"message": {"content": "ok"}}]}')

    def log_message(self, format, *args):
        pass  # Quiet during tests


class TestMobileGateway(unittest.TestCase):
    _proxy_server = None
    _mobile_server = None

    @classmethod
    def setUpClass(cls):
        # 1. Start mock proxy on 8317 if not already running
        if not is_port_open(8317):
            cls._proxy_server = http.server.HTTPServer(("127.0.0.1", 8317), MockProxyHandler)
            t_proxy = threading.Thread(target=cls._proxy_server.serve_forever, daemon=True)
            t_proxy.start()

        # 2. Start mobile server on 8318 if not already running
        if not is_port_open(8318):
            cls._mobile_server = http.server.ThreadingHTTPServer(("127.0.0.1", 8318), mobile_server.MobileRequestHandler)
            t_mobile = threading.Thread(target=cls._mobile_server.serve_forever, daemon=True)
            t_mobile.start()

        # Wait up to 3 seconds for ports to become ready
        for _ in range(30):
            if is_port_open(8318):
                break
            time.sleep(0.1)

    @classmethod
    def tearDownClass(cls):
        if cls._mobile_server:
            cls._mobile_server.shutdown()
            cls._mobile_server.server_close()
        if cls._proxy_server:
            cls._proxy_server.shutdown()
            cls._proxy_server.server_close()
    def test_lan_ips_detection(self):
        ips = pm.get_lan_ips()
        self.assertIsInstance(ips, list)
        self.assertTrue(len(ips) > 0)
        label, ip = ips[0]
        self.assertIsInstance(label, str)
        self.assertIsInstance(ip, str)
        # Should be a valid IPv4
        parts = ip.split(".")
        self.assertEqual(len(parts), 4)

    def test_mobile_assets_exist(self):
        mobile_dir = BASE_DIR / "mobile"
        self.assertTrue((mobile_dir / "index.html").exists())
        self.assertTrue((mobile_dir / "setup.html").exists())
        self.assertTrue((mobile_dir / "manifest.json").exists())
        self.assertTrue((mobile_dir / "sw.js").exists())
        self.assertTrue((mobile_dir / "icon.svg").exists())

        # Check manifest is valid JSON
        manifest_data = json.loads((mobile_dir / "manifest.json").read_text())
        self.assertIn("name", manifest_data)
        self.assertIn("icons", manifest_data)

    def test_mobile_agent_connection_info(self):
        info = pm.get_agent_connection_info("mobile")
        self.assertIn("name", info)
        self.assertIn("env", info)
        self.assertIn("MOBILE_CHAT_URL", info["env"])
        self.assertIn("OPENAI_BASE_URL", info["env"])
        self.assertTrue(len(info["env"]["OPENAI_API_KEY"]) > 0)
        self.assertIn("gemini-3.8-flash-high", info["env"]["DEFAULT_MODEL"])

    def test_mobile_server_status_endpoint(self):
        url = "http://127.0.0.1:8318/api/status"
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Content-Type"), "application/json")
            data = json.loads(resp.read().decode("utf-8"))
            self.assertIn("status", data)
            self.assertIn("primary_ip", data)
            self.assertIn("mobile_chat_url", data)
            self.assertIn("api_endpoint", data)
            self.assertNotIn("api_key", data)
            self.assertTrue(data.get("proxy_online"))

    def test_status_endpoint_never_leaks_api_key(self):
        """Security: Verify /api/status never returns api_key in payload."""
        url = "http://127.0.0.1:8318/api/status"
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            self.assertNotIn("api_key", data)

    def test_unauthenticated_proxy_request_rejected(self):
        """Security: Verify unauthenticated requests to /v1/ endpoints are rejected with 401."""
        import urllib.error
        url = "http://127.0.0.1:8318/v1/models"
        req = urllib.request.Request(url)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=3.0)
        self.assertEqual(ctx.exception.code, 401)
        err_body = json.loads(ctx.exception.read().decode("utf-8"))
        self.assertIn("error", err_body)
        self.assertEqual(err_body["error"]["code"], 401)

    def test_invalid_token_rejected(self):
        """Security: Verify invalid token requests to /v1/ endpoints are rejected with 401."""
        import urllib.error
        url = "http://127.0.0.1:8318/v1/models"
        req = urllib.request.Request(url, headers={"Authorization": "Bearer fake_token_999"})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=3.0)
        self.assertEqual(ctx.exception.code, 401)

    def test_mobile_token_authentication(self):
        """Security: Verify per-install mobile token successfully authenticates."""
        token = mobile_server.get_or_create_mobile_token()
        self.assertTrue(len(token) >= 20)
        url = "http://127.0.0.1:8318/v1/models"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertIn("data", data)

    def test_query_param_token_authentication(self):
        """Security: Verify query param ?token= successfully authenticates."""
        token = mobile_server.get_or_create_mobile_token()
        url = f"http://127.0.0.1:8318/v1/models?token={token}"
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertIn("data", data)

    def test_token_file_permissions(self):
        """Security: Verify .auth/mobile_token has strict 0600 file permissions."""
        token_path = BASE_DIR / ".auth" / "mobile_token"
        self.assertTrue(token_path.exists())
        mode = token_path.stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_default_host_is_all_interfaces(self):
        """Verify default host interface binds to 0.0.0.0 so smartphones on LAN can connect."""
        self.assertEqual(mobile_server.DEFAULT_HOST, "0.0.0.0")

    def test_mobile_server_qr_endpoint(self):
        url = "http://127.0.0.1:8318/api/qr"
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Content-Type"), "image/png")
            content = resp.read()
            # PNG file magic bytes: \x89PNG\r\n\x1a\n
            self.assertTrue(content.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_mobile_server_chat_page(self):
        url = "http://127.0.0.1:8318/"
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            self.assertEqual(resp.status, 200)
            html = resp.read().decode("utf-8")
            self.assertIn("AntiRoute Gemini Mobile", html)
            self.assertIn("PWA Mobile App", html)
            self.assertIn("gemini-3.8-flash-high", html)
            self.assertNotIn("Voice Talk Mode", html)
            self.assertNotIn("mic-btn", html)
            self.assertNotIn("auto-tts-toggle", html)

    def test_mobile_chat_markdown_interface(self):
        """Verify chat UI includes markdown rendering for code blocks, quotes, tables, and typography."""
        url = "http://127.0.0.1:8318/"
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            self.assertEqual(resp.status, 200)
            html = resp.read().decode("utf-8")
            # CSS styling checks
            self.assertIn(".bubble blockquote", html)
            self.assertIn(".code-block-wrapper", html)
            self.assertIn(".code-header", html)
            self.assertIn(".copy-btn", html)
            self.assertIn(".table-wrapper", html)
            # JS parser checks
            self.assertIn("function renderMarkdown", html)
            self.assertIn("function copyCodeBlock", html)
            self.assertIn("blockquote", html)
            self.assertIn("CODEBLOCK", html)

    def test_mobile_proxy_models_endpoint(self):
        url = "http://127.0.0.1:8318/v1/models"
        req = urllib.request.Request(url, headers={"Authorization": "Bearer sk-antigravity-claude"})
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertIn("data", data)
            model_ids = [m["id"] for m in data["data"]]
            self.assertIn("gemini-3.8-flash-high", model_ids)

    def test_404_keepalive_content_length(self):
        """Verify 404 responses include Content-Length so HTTP/1.1 keep-alive clients do not hang."""
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", 8318, timeout=2.0)

        # 1. Unknown GET (e.g. /favicon.ico)
        conn.request("GET", "/favicon.ico")
        resp = conn.getresponse()
        self.assertEqual(resp.status, 404)
        content_length = resp.getheader("Content-Length")
        self.assertIsNotNone(content_length)
        body = resp.read()
        self.assertEqual(len(body), int(content_length))
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(data.get("error"), "Endpoint not found")

        # 2. Unknown POST outside /v1/ on the same keep-alive connection
        conn.request("POST", "/nonexistent")
        resp = conn.getresponse()
        self.assertEqual(resp.status, 404)
        content_length = resp.getheader("Content-Length")
        self.assertIsNotNone(content_length)
        body = resp.read()
        self.assertEqual(len(body), int(content_length))
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(data.get("error"), "Endpoint not found")

        conn.close()


class TestMobileHTTPS(unittest.TestCase):
    def setUp(self):
        self.cert_dir = Path(tempfile.mkdtemp(prefix="antiroute_certs_"))

    def tearDown(self):
        shutil.rmtree(self.cert_dir, ignore_errors=True)

    def test_tls_certificate_generation_and_san_refresh(self):
        """Verify local CA + SAN-matched server cert creation and 0600 key permissions."""
        server_cert, server_key, ca_cert = mobile_server.ensure_tls_certificates(cert_dir=self.cert_dir)
        self.assertIsNotNone(server_cert)
        self.assertTrue(server_cert.exists())
        self.assertTrue(server_key.exists())
        self.assertTrue(ca_cert.exists())

        self.assertEqual(server_key.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.cert_dir / "ca.key").stat().st_mode & 0o777, 0o600)

        san_out = subprocess.run(
            ["openssl", "x509", "-in", str(server_cert), "-noout", "-ext", "subjectAltName"],
            capture_output=True, text=True, check=True,
        ).stdout
        self.assertIn("127.0.0.1", san_out)
        self.assertIn("localhost", san_out)

        # Adding a new IP should regenerate leaf cert while preserving the existing Root CA
        ca_before = ca_cert.read_bytes()
        server_cert2, _, ca_cert2 = mobile_server.ensure_tls_certificates(
            cert_dir=self.cert_dir, extra_ips=["10.255.255.42"]
        )
        self.assertEqual(ca_before, ca_cert2.read_bytes())
        san_out2 = subprocess.run(
            ["openssl", "x509", "-in", str(server_cert2), "-noout", "-ext", "subjectAltName"],
            capture_output=True, text=True, check=True,
        ).stdout
        self.assertIn("10.255.255.42", san_out2)

    def test_https_gateway_endpoints_and_proxy(self):
        """Verify HTTPS server responds over TLS verified by local CA, serves /ca.crt, and proxies /v1/models."""
        proxy_server = None
        if not is_port_open(8317):
            proxy_server = http.server.HTTPServer(("127.0.0.1", 8317), MockProxyHandler)
            threading.Thread(target=proxy_server.serve_forever, daemon=True).start()

        https_server, ca_cert = mobile_server.create_https_server("127.0.0.1", 0, cert_dir=self.cert_dir)
        self.assertIsNotNone(https_server)
        https_server.ca_cert_path = ca_cert
        https_port = https_server.server_address[1]
        t_https = threading.Thread(target=https_server.serve_forever, daemon=True)
        t_https.start()

        try:
            ssl_ctx = ssl.create_default_context(cafile=str(ca_cert))

            # 1. /api/status over verified HTTPS
            with urllib.request.urlopen(f"https://127.0.0.1:{https_port}/api/status", context=ssl_ctx, timeout=3.0) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data.get("https_enabled"))
                self.assertEqual(data.get("https_port"), https_port)
                self.assertTrue(data.get("https_api_endpoint", "").startswith("https://"))
                self.assertIn("/ca.crt", data.get("ca_cert_url", ""))

            # 2. /ca.crt download
            with urllib.request.urlopen(f"https://127.0.0.1:{https_port}/ca.crt", context=ssl_ctx, timeout=3.0) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers.get("Content-Type"), "application/x-x509-ca-cert")
                self.assertEqual(resp.read(), ca_cert.read_bytes())

            # 3. Unauthenticated /v1/models rejected over HTTPS
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"https://127.0.0.1:{https_port}/v1/models", context=ssl_ctx, timeout=3.0)
            self.assertEqual(ctx.exception.code, 401)

            # 4. Authenticated /v1/models and POST /v1/chat/completions over HTTPS
            token = mobile_server.get_or_create_mobile_token()
            req = urllib.request.Request(
                f"https://127.0.0.1:{https_port}/v1/models",
                headers={"Authorization": f"Bearer {token}"},
            )
            with urllib.request.urlopen(req, context=ssl_ctx, timeout=4.0) as resp:
                self.assertEqual(resp.status, 200)
                models_data = json.loads(resp.read().decode("utf-8"))
                self.assertIn("data", models_data)

            post_req = urllib.request.Request(
                f"https://127.0.0.1:{https_port}/v1/chat/completions",
                data=b'{"model":"gemini-3.8-flash-high","messages":[{"role":"user","content":"hi"}]}',
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(post_req, context=ssl_ctx, timeout=4.0) as resp:
                self.assertEqual(resp.status, 200)
                chat_data = json.loads(resp.read().decode("utf-8"))
                self.assertIn("choices", chat_data)

            # 5. /api/qr over HTTPS returns PNG
            with urllib.request.urlopen(f"https://127.0.0.1:{https_port}/api/qr", context=ssl_ctx, timeout=3.0) as resp:
                self.assertEqual(resp.status, 200)
                self.assertTrue(resp.read().startswith(b"\x89PNG\r\n\x1a\n"))
        finally:
            https_server.shutdown()
            https_server.server_close()
            if proxy_server:
                proxy_server.shutdown()
                proxy_server.server_close()


if __name__ == "__main__":
    unittest.main()
