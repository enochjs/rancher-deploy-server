import base64
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from rancher_api import RancherAPI, RancherAPIError, RancherPinChanged


ORIGIN = "https://rancher.example:8443"
PIN = "sha256//" + base64.b64encode(b"x" * 32).decode()
IMAGE = "sha256:" + "a" * 64


def result(body, status=200):
    if not isinstance(body, bytes):
        body = json.dumps(body).encode()
    return subprocess.CompletedProcess([], 0, body + f"\n{status}".encode(), b"")


class RancherApiTests(unittest.TestCase):
    @patch("rancher_api.subprocess.run")
    def test_insecure_kubeconfig_alone_cannot_disable_login_peer_verification(self, run):
        api = RancherAPI("docker-default-cli", ORIGIN, True)
        run.side_effect = [result(b"pong"), result({"token": "session:test"}), result({"config": "yaml"})]
        api.probe()
        api.generate("local", "user", "private")
        for call in run.call_args_list:
            self.assertNotIn("--insecure", call.args[0])

    @patch("rancher_api.subprocess.run")
    def test_probe_reuses_default_network_or_vpn_namespace(self, run):
        for container in ("docker-default-cli", "vpn_shanshan"):
            with self.subTest(container=container):
                run.reset_mock()
                run.side_effect = (
                    [subprocess.CompletedProcess([], 0, IMAGE.encode(), b""), result(b"pong")]
                    if container.startswith("vpn_") else [result(b"pong")]
                )
                RancherAPI(container, ORIGIN, False).probe()
                args = run.call_args.args[0]
                if container.startswith("vpn_"):
                    self.assertIn("docker-default-cli", run.call_args_list[0].args[0])
                    self.assertIn("container:" + container, args)
                    self.assertIn("--pull=never", args)
                    self.assertIn("--log-driver=none", args)
                    self.assertIn(IMAGE, args)
                    self.assertNotIn("-v", args)
                else:
                    self.assertEqual(args[:6], ["docker", "exec", "-i", container, "curl", "-q"])
                self.assertIn(ORIGIN + "/ping", args)
                self.assertNotIn("--insecure", args)
                self.assertNotIn("--location", args)
                self.assertNotIn("--location-trusted", args)
                self.assertIn("--noproxy", args)

    @patch("rancher_api.subprocess.run")
    def test_login_only_performs_the_session_request(self, run):
        run.return_value = result({"token": "session:test"}, 201)
        api = RancherAPI("docker-default-cli", ORIGIN, True, PIN)
        self.assertEqual(api.login("sample", "private"), "session:test")
        run.assert_called_once()
        self.assertIn(ORIGIN + "/v3-public/localProviders/local?action=login", run.call_args.args[0])

    @patch("rancher_api.subprocess.run")
    def test_generate_uses_json_login_and_private_stdin(self, run):
        password = 'sample" tricky\\ password\nvalue'
        session = "session-example:private"
        expected = "users:\n- name: local\n"
        run.side_effect = [result({"token": session}, 201), result({"config": expected})]
        api = RancherAPI("docker-default-cli", ORIGIN, True, PIN)
        self.assertEqual(api.generate("c-m-abc", "name", password), expected.encode())
        first, second = run.call_args_list
        for call in (first, second):
            self.assertNotIn("private", str(call.args[0]))
            self.assertNotIn("sample", str(call.args[0]))
            self.assertIn("--insecure", call.args[0])
            self.assertIn(PIN, call.args[0])
        self.assertIn(ORIGIN + "/v3-public/localProviders/local?action=login", first.args[0])
        self.assertIn(ORIGIN + "/v3/clusters/c-m-abc?action=generateKubeconfig", second.args[0])
        payload_line = next(line for line in first.kwargs["input"].decode().splitlines()
                            if line.startswith("data-binary"))
        payload = json.loads(json.loads(payload_line.split("=", 1)[1].strip()))
        self.assertEqual((payload["username"], payload["password"]), ("name", password))
        self.assertEqual(payload["responseType"], "json")
        self.assertGreater(payload["ttl"], 0)
        self.assertLessEqual(payload["ttl"], 300_000)
        self.assertIn(session.encode(), second.kwargs["input"])

    @patch("rancher_api.subprocess.run")
    def test_verify_reads_bounded_deployment_list(self, run):
        api = RancherAPI("docker-default-cli", ORIGIN, False)
        run.return_value = result({"apiVersion": "apps/v1", "kind": "DeploymentList", "items": []})
        api.verify("local", "test-token:secret", "web-cloud-test")
        args = run.call_args.args[0]
        self.assertIn(ORIGIN + "/k8s/clusters/local/apis/apps/v1/namespaces/web-cloud-test/deployments?limit=1", args)
        self.assertNotIn("secret", str(args))
        self.assertIn(b"test-token:secret", run.call_args.kwargs["input"])
        run.return_value = result({"kind": "Status", "message": "fake-private"})
        with self.assertRaisesRegex(RuntimeError, "verify") as caught:
            api.verify("local", "test-token:secret", "web-cloud-test")
        self.assertNotIn("fake-private", str(caught.exception))

    @patch("rancher_api.subprocess.run")
    def test_http_and_shape_errors_never_include_response_or_token(self, run):
        api = RancherAPI("docker-default-cli", ORIGIN, False)
        for response, status in ((b"fake-secret", 302), (b"fake-secret", 401), (b"fake-secret", 200),
                                 ({"token": "fake-secret\nheader"}, 200)):
            with self.subTest(status=status):
                run.return_value = result(response, status)
                with self.assertRaisesRegex(RuntimeError, "login") as caught:
                    api.generate("local", "foo", "fake-secret")
                self.assertNotIn("fake-secret", str(caught.exception))
                if status != 200:
                    self.assertIn(str(status), str(caught.exception))
        for bad_result in (result(b"<html>"), result(b"pong", 302)):
            run.return_value = bad_result
            with self.assertRaisesRegex(RuntimeError, "probe"):
                api.probe()

    @patch("rancher_api.subprocess.run")
    def test_tls_errors_are_distinguishable_without_exposing_output(self, run):
        api = RancherAPI("docker-default-cli", ORIGIN, True, PIN)
        for code, message in [(60, "certificate verification failed"), (90, "public-key pin mismatch")]:
            with self.subTest(code=code):
                run.return_value = subprocess.CompletedProcess([], code, b"private", b"private")
                with self.assertRaisesRegex(RuntimeError, "probe: " + message) as caught:
                    api.probe()
                self.assertNotIn("private", str(caught.exception))
                self.assertIs(type(caught.exception), RancherPinChanged if code == 90 else RancherAPIError)

    @patch("rancher_api.subprocess.run")
    def test_bad_targets_cannot_change_request_destination(self, run):
        for origin in ("http://example.org", "https://user:password@example.org",
                       ORIGIN + "/prefix", ORIGIN + "?next=a", ORIGIN + "\nheader"):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                RancherAPI("docker-default-cli", origin, False)
        with self.assertRaises(ValueError):
            RancherAPI("docker-default-cli", ORIGIN, True, "/tmp/pin-file")
        api = RancherAPI("docker-default-cli", ORIGIN, False)
        for cluster, namespace in (("../elsewhere", "staging"), ("local", "../prod")):
            with self.assertRaises(ValueError):
                api.verify(cluster, "token:private", namespace)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
