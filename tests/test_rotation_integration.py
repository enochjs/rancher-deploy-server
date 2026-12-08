"""Loopback-only integration tests. Requires curl, openssl and permission to bind localhost."""
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

if __package__:
    from .test_rancher_rotate_worker import ORIGINAL, UPDATED
else:
    from test_rancher_rotate_worker import ORIGINAL, UPDATED

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from rancher_api import RancherAPIError
from rancher_rotate_worker import rotate


LOGIN = "/v3-public/localProviders/local?action=login"
GENERATE = "/v3/clusters/c-test?action=generateKubeconfig"
VERIFY = "/k8s/clusters/c-test/apis/apps/v1/namespaces/web-cloud-test/deployments?limit=1"
SESSION = "token-session:synthetic"
NEW_TOKEN = "kubeconfig-user-new:xyz"
PASSWORD = '密码"\\$\n#\t@dummy'
IMAGE = "sha256:" + "a" * 64


class RancherHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, status, value):
        body = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain" if isinstance(value, bytes) else "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        authorization = self.headers.get("Authorization")
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append(("POST", self.path, authorization, body))
        if self.path == LOGIN and body.get("username") == "fixture" and body.get("password") == PASSWORD:
            return self.reply(201, {"token": SESSION})
        if self.path == GENERATE and authorization == "Bearer " + SESSION:
            return self.reply(200, {"config": self.server.generated.decode()})
        self.reply(403, {})

    def do_GET(self):
        authorization = self.headers.get("Authorization")
        self.server.calls.append(("GET", self.path, authorization, None))
        if self.path == "/ping" and authorization is None:
            return self.reply(200, b"pong")
        if self.path == VERIFY and authorization == "Bearer " + NEW_TOKEN:
            return self.reply(200, {"kind": "DeploymentList", "apiVersion": "apps/v1", "items": []})
        self.reply(403, {})


class LocalTlsRotationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name)

        def openssl(*args, data=None):
            return subprocess.run(["openssl", *args], cwd=root, input=data, capture_output=True,
                                  check=True).stdout

        for ca in ("trusted", "foreign"):
            openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=" + ca, "-keyout", ca + ".key", "-out", ca + ".pem",
                    "-addext", "basicConstraints=critical,CA:TRUE",
                    "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        cls.authority = (root / "trusted.pem").read_bytes()
        cls.contexts = {}
        cls.pins = {}
        for name, ca, san in [
            ("old", "trusted", "IP:127.0.0.1"), ("renewed", "trusted", "IP:127.0.0.1"),
            ("untrusted", "foreign", "IP:127.0.0.1"), ("wrong-host", "trusted", "DNS:other.invalid"),
        ]:
            openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=fixture",
                    "-keyout", name + ".key", "-out", name + ".csr")
            (root / "leaf.ext").write_text("basicConstraints=critical,CA:FALSE\n"
                                           "keyUsage=critical,digitalSignature,keyEncipherment\n"
                                           "extendedKeyUsage=serverAuth\nsubjectAltName=" + san + "\n")
            openssl("x509", "-req", "-in", name + ".csr", "-CA", ca + ".pem", "-CAkey",
                    ca + ".key", "-CAcreateserial", "-days", "1", "-extfile", "leaf.ext",
                    "-out", name + ".pem")
            public = openssl("x509", "-in", name + ".pem", "-noout", "-pubkey")
            der = openssl("pkey", "-pubin", "-outform", "DER", data=public)
            cls.pins[name] = "sha256//" + base64.b64encode(hashlib.sha256(der).digest()).decode()
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(root / (name + ".pem"), root / (name + ".key"))
            cls.contexts[name] = context

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.directory = self.root / "configs" / "kubeconfig"
        self.directory.mkdir(parents=True)
        (self.directory.parent / "config.json").write_text('{"vpns":[{"name":"vpn_example"}]}')
        self.config = self.directory / "example.test.yml"
        real_run = subprocess.run

        def local_docker(args, **kwargs):
            if args[0] == "openssl":
                self.assertNotIn("s_client", args)
                return real_run(args, **kwargs)
            if args[:2] == ["docker", "exec"] and "openssl" in args:
                self.assertIn("vpn_example", args[:args.index("openssl")])
                command = args[args.index("openssl"):]
                self.assertEqual(command[1], "s_client")
                self.assertEqual(command[command.index("-connect") + 1], self.origin.removeprefix("https://"))
                return real_run(command, **kwargs)
            if args[:5] == ["docker", "inspect", "--type", "container", "--format"]:
                self.assertEqual(args[-1], "vpn_example")
                return subprocess.CompletedProcess(args, 0, f"true\nbind\t{self.directory}\ttrue\n")
            if args == ["docker", "container", "inspect", "--format", "{{.Image}}", "docker-default-cli"]:
                return subprocess.CompletedProcess(args, 0, IMAGE.encode())
            self.assertEqual(args[:2], ["docker", "run"])
            self.assertIn("container:vpn_example", args)
            self.assertIn("--log-driver=none", args)
            start = args.index("--entrypoint")
            self.assertEqual(args[start:start + 3], ["--entrypoint", "curl", IMAGE])
            curl = args[start + 3:]
            self.assertEqual(curl[-2], "--url")
            self.assertIn(curl[-1], [self.origin + path for path in ("/ping", LOGIN, GENERATE, VERIFY)])
            self.assertNotIn(SESSION, str(curl))
            self.assertNotIn(NEW_TOKEN, str(curl))
            self.assertNotIn(PASSWORD, str(curl))
            return real_run(["curl", *curl], **kwargs)

        docker = patch.object(subprocess, "run", side_effect=local_docker)
        docker.start()
        self.addCleanup(docker.stop)
        if not hasattr(os, "listxattr"):
            # Production uses Linux fd-based xattr APIs, absent on macOS Python.
            xattrs = patch.object(os, "listxattr", return_value=[], create=True)
            xattrs.start()
            self.addCleanup(xattrs.stop)

    def serve(self, cert):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), RancherHandler)
        self.addCleanup(self.server.server_close)
        self.server.socket = self.contexts[cert].wrap_socket(self.server.socket, server_side=True)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.origin = f"https://127.0.0.1:{self.server.server_port}"
        old_origin = b"https://rancher.example:443"
        self.original = ORIGINAL.replace(old_origin, self.origin.encode())
        self.expected = UPDATED.replace(old_origin, self.origin.encode())
        self.config.write_bytes(self.original)
        self.server.generated = self.expected
        self.server.calls = []

    def install_ca(self):
        directory = self.directory.parent / "rancher-ca"
        directory.mkdir()
        (directory / "example.test.pem").write_bytes(self.authority)

    def rotate(self, pin):
        return rotate({"site": "example", "env": "test", "check": False, "url": self.origin,
                       "pin": pin, "username": "fixture", "password": PASSWORD}, root=self.root)

    def test_valid_pin_login_issue_verify_and_commit(self):
        self.serve("renewed")
        self.assertEqual(self.rotate(self.pins["renewed"])["status"], "updated")
        self.assertEqual([entry[:3] for entry in self.server.calls],
                         [("GET", "/ping", None), ("POST", LOGIN, None), ("POST", GENERATE, "Bearer " + SESSION),
                          ("GET", VERIFY, "Bearer " + NEW_TOKEN)])
        self.assertEqual(self.server.calls[1][3]["password"], PASSWORD)
        self.assertEqual(self.config.read_bytes(), self.expected)
        self.assertEqual(list(self.directory.iterdir()), [self.config])

    def test_wrong_pin_stops_before_http_and_preserves_file(self):
        self.serve("renewed")
        before = self.config.stat()
        wrong = "sha256//" + base64.b64encode(bytes(32)).decode()
        with self.assertRaisesRegex(RancherAPIError, "pin mismatch"):
            self.rotate(wrong)
        self.assertEqual(self.server.calls, [])
        self.assertEqual(self.config.read_bytes(), self.original)
        self.assertEqual(self.config.stat().st_ino, before.st_ino)
        self.assertEqual(list(self.directory.iterdir()), [self.config])

    def test_stale_pin_renews_with_scoped_ca_for_same_site_and_rotates(self):
        self.serve("renewed")
        self.install_ca()
        self.assertNotEqual(self.pins["old"], self.pins["renewed"])
        result = self.rotate(self.pins["old"])
        self.assertEqual((result["status"], result["renewed_pin"]), ("updated", self.pins["renewed"]))
        self.assertEqual([entry[:3] for entry in self.server.calls],
                         [("GET", "/ping", None), ("POST", LOGIN, None), ("POST", GENERATE, "Bearer " + SESSION),
                          ("GET", VERIFY, "Bearer " + NEW_TOKEN)])
        self.assertEqual(self.config.read_bytes(), self.expected)

    def assert_invalid_renewal(self, cert):
        self.serve(cert)
        self.install_ca()
        before = self.config.stat()
        with self.assertRaisesRegex(RancherAPIError, "peer certificate chain, validity or site identity"):
            self.rotate(self.pins["old"])
        self.assertEqual(self.server.calls, [])
        self.assertEqual(self.config.read_bytes(), self.original)
        self.assertEqual(self.config.stat().st_ino, before.st_ino)

    def test_foreign_ca_cannot_renew_pin(self):
        self.assert_invalid_renewal("untrusted")

    def test_same_ca_cert_for_wrong_address_cannot_renew_pin(self):
        self.assert_invalid_renewal("wrong-host")


if __name__ == "__main__":
    unittest.main()
