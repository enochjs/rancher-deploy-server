import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

ORIGINAL = b"""apiVersion: v1
kind: Config
clusters:
- name: proxy
  cluster:
    server: https://rancher.example:443/k8s/clusters/c-test
    insecure-skip-tls-verify: true
contexts:
- name: primary
  context: {cluster: proxy, user: deploy}
current-context: primary
users:
- name: deploy
  user:
    token: "kubeconfig-user-old:abc" # deployment credential
"""
UPDATED = ORIGINAL.replace(b"kubeconfig-user-old:abc", b"kubeconfig-user-new:xyz")


class WorkerTests(unittest.TestCase):
    def setUp(self):
        try:
            import rancher_rotate_worker as worker
        except ModuleNotFoundError as exc:
            self.fail(f"Token rotation worker unavailable: {exc.name}")
        self.worker = worker
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.directory = self.root / "configs" / "kubeconfig"
        self.directory.mkdir(parents=True)
        self.config = self.directory / "example.test.yml"
        self.config.write_bytes(ORIGINAL)
        self.config.chmod(0o640)
        (self.directory.parent / "config.json").write_text('{"vpns":[{"name":"vpn_example"}]}')
        self.request = {"site": "example", "env": "test", "url": "https://rancher.example/",
                        "username": "account", "password": "test-password", "check": False}
        self.api = Mock()
        self.api.generate.return_value = UPDATED
        self.api_class = self.enter_patch("RancherAPI")
        self.api_class.return_value = self.api
        self.real_mount_check = self.worker.check_mount
        self.mount = self.enter_patch("check_mount")
        if not hasattr(os, "listxattr"):
            # The worker runs on Linux. Darwin's os module lacks the fd-based API.
            p = patch.object(os, "listxattr", return_value=[], create=True)
            self.addCleanup(p.stop)
            p.start()

    def enter_patch(self, name):
        p = patch.object(self.worker, name)
        self.addCleanup(p.stop)
        return p.start()

    def run_request(self, **overrides):
        return self.worker.rotate(self.request | overrides, root=self.root)

    def test_rotates_only_after_verifying_new_token(self):
        before = self.config.stat()
        self.api.verify.side_effect = lambda *_: self.assertEqual(self.config.read_bytes(), ORIGINAL)
        result = self.run_request()
        self.assertEqual(result["status"], "updated")
        self.api.probe.assert_called_once_with()
        self.api_class.assert_called_once_with("vpn_example", "https://rancher.example", True, None)
        self.api.generate.assert_called_once_with("c-test", "account", "test-password")
        self.api.verify.assert_called_once_with("c-test", "kubeconfig-user-new:xyz", "web-cloud-test")
        self.assertEqual(self.config.read_bytes(), UPDATED)
        after = self.config.stat()
        self.assertEqual((after.st_mode, after.st_uid, after.st_gid),
                         (before.st_mode, before.st_uid, before.st_gid))
        self.assertEqual(list(self.directory.iterdir()), [self.config])

    def prepare_pin_renewal(self, *, register=True):
        old_pin = "sha256//" + "A" * 43 + "="
        self.request["pin"] = old_pin
        self.api.probe.side_effect = self.worker.RancherPinChanged("probe: pin mismatch")
        self.second_api = Mock()
        self.second_api.generate.return_value = UPDATED
        self.api_class.side_effect = [self.api, self.second_api]
        self.new_pin = "sha256//" + "B" * 43 + "="
        self.discover = self.enter_patch("discover_pin")
        self.discover.return_value = self.new_pin
        if register:
            directory = self.directory.parent / "rancher-ca"
            directory.mkdir()
            (directory / "example.test.pem").write_text("public test CA")

    def test_probe_pin_change_revalidates_ca_before_login(self):
        self.prepare_pin_renewal()
        result = self.run_request()
        self.discover.assert_called_once_with("public test CA", "https://rancher.example", "vpn_example")
        self.assertEqual(result["renewed_pin"], self.new_pin)
        self.assertEqual(result["status"], "updated")
        self.api.generate.assert_not_called()
        self.second_api.probe.assert_called_once_with()
        self.second_api.generate.assert_called_once_with("c-test", "account", "test-password")
        self.assertEqual(self.config.read_bytes(), UPDATED)

    def test_check_can_identify_renewed_pin_without_sending_credentials(self):
        self.prepare_pin_renewal()
        self.assertEqual(self.run_request(check=True)["renewed_pin"], self.new_pin)
        self.second_api.probe.assert_called_once_with()
        self.api.generate.assert_not_called()
        self.second_api.generate.assert_not_called()
        self.assertEqual(self.config.read_bytes(), ORIGINAL)

    def test_same_rediscovered_key_does_not_request_a_pin_update(self):
        self.prepare_pin_renewal()
        self.discover.return_value = self.request["pin"]
        self.assertNotIn("renewed_pin", self.run_request(check=True))
        self.second_api.probe.assert_called_once_with()

    def test_login_failure_cannot_trigger_trust_rediscovery(self):
        self.prepare_pin_renewal()
        self.api.probe.side_effect = None
        self.api.generate.side_effect = self.worker.RancherPinChanged("login: pin mismatch")
        with self.assertRaises(self.worker.RancherPinChanged):
            self.run_request()
        self.discover.assert_not_called()
        self.assertEqual(self.api_class.call_count, 1)
        self.assertEqual(self.config.read_bytes(), ORIGINAL)

    def test_repeated_pin_mismatch_stops_before_login(self):
        self.prepare_pin_renewal()
        self.second_api.probe.side_effect = self.worker.RancherPinChanged("probe: pin mismatch")
        with self.assertRaises(self.worker.RancherPinChanged):
            self.run_request()
        self.assertEqual(self.api_class.call_count, 2)
        self.second_api.generate.assert_not_called()
        self.assertEqual(self.config.read_bytes(), ORIGINAL)

    def test_probes_do_not_renew_for_general_tls_or_ca_failure(self):
        self.prepare_pin_renewal()
        self.api.probe.side_effect = self.worker.RancherAPIError("probe: TLS error")
        with self.assertRaises(self.worker.RancherAPIError):
            self.run_request()
        self.discover.assert_not_called()
        self.api.generate.assert_not_called()
        self.assertEqual(self.config.read_bytes(), ORIGINAL)

    def test_ca_mismatch_cannot_try_login(self):
        self.prepare_pin_renewal()
        self.discover.side_effect = RuntimeError("CA verification failed")
        with self.assertRaises(RuntimeError):
            self.run_request()
        self.api.generate.assert_not_called()
        self.assertEqual(self.api_class.call_count, 1)
        self.assertEqual(self.config.read_bytes(), ORIGINAL)

    def test_missing_registered_ca_preserves_mismatch_and_avoids_login(self):
        self.prepare_pin_renewal(register=False)
        with self.assertRaises(self.worker.RancherPinChanged):
            self.run_request()
        self.discover.assert_not_called()
        self.api.generate.assert_not_called()
        self.assertEqual(self.config.read_bytes(), ORIGINAL)

    def register_alias(self, login="https://login.example", deploy="https://rancher.example"):
        self.login, self.deploy = login, deploy
        configs = self.directory.parent
        (configs / "rancher-aliases.json").write_text(json.dumps({
            "example.test": {"login_origin": login, "deploy_origin": deploy}
        }))
        enrolled = configs / "rancher-ca"
        enrolled.mkdir()
        (enrolled / "example.test.pem").write_text("public registered CA")
        self.request.update(url=login, pin="sha256//" + "A" * 43 + "=")
        self.discover = self.enter_patch("discover_pin")
        self.discover.return_value = "sha256//" + "B" * 43 + "="

    def test_registered_dual_identity_alias_uses_only_deploy_address(self):
        self.register_alias()
        response = UPDATED.replace(b"https://rancher.example:443", self.login.encode())
        self.api.generate.return_value = response
        with patch.object(self.worker, "generated_token", wraps=self.worker.generated_token) as generated:
            self.assertEqual(self.run_request()["renewed_pin"], self.discover.return_value)
        self.discover.assert_called_once_with("public registered CA", self.deploy,
                                             "vpn_example", also_for=self.login)
        self.api_class.assert_called_once_with("vpn_example", self.deploy, True, self.discover.return_value)
        self.api.probe.assert_called_once_with()
        self.api.generate.assert_called_once_with("c-test", "account", "test-password")
        deploy_server = "https://rancher.example:443/k8s/clusters/c-test"
        generated.assert_called_once_with(response, deploy_server, self.login + "/k8s/clusters/c-test")
        self.assertEqual(self.config.read_bytes(), UPDATED)

    def test_alias_trust_failure_prevents_all_http(self):
        self.register_alias()
        self.discover.side_effect = self.worker.RancherAPIError("trust: site identity check failed")
        with self.assertRaises(self.worker.RancherAPIError):
            self.run_request()
        self.api_class.assert_not_called()
        self.assertEqual(self.config.read_bytes(), ORIGINAL)

    def test_alias_requires_matching_origins_ca_pin_and_same_port(self):
        self.register_alias()
        for overrides in ({"url": "https://other.example"}, {"pin": None}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.run_request(**overrides)
        (self.directory.parent / "rancher-ca" / "example.test.pem").unlink()
        with self.assertRaises(ValueError):
            self.run_request()
        (self.directory.parent / "rancher-ca" / "example.test.pem").write_text("public registered CA")
        (self.directory.parent / "rancher-aliases.json").write_text(json.dumps({
            "example.test": {"login_origin": self.login + ":8443", "deploy_origin": self.deploy}
        }))
        with self.assertRaises(ValueError):
            self.run_request(url=self.login + ":8443")
        self.discover.assert_not_called()
        self.api_class.assert_not_called()
        self.assertEqual(self.config.read_bytes(), ORIGINAL)

    def test_check_probes_only_and_accepts_missing_credentials(self):
        del self.request["password"], self.request["username"]
        (self.directory.parent / "config.json").write_text('{"vpns":[]}')
        before = self.config.stat()
        result = self.run_request(check=True)
        self.assertEqual(result["status"], "checked")
        self.assertEqual(result["container"], "docker-default-cli")
        self.api.probe.assert_called_once_with()
        self.api.generate.assert_not_called()
        self.api.verify.assert_not_called()
        self.assertEqual(before.st_mtime_ns, self.config.stat().st_mtime_ns)
        self.assertEqual(list(self.directory.iterdir()), [self.config])

    def test_url_mismatch_or_untrusted_url_stops_before_login(self):
        for url in ("https://wrong.example", "http://rancher.example",
                    "https://user@rancher.example", "https://rancher.example:444",
                    "https://rancher.example/#", "https://rancher.example/?",
                    "https://rancher.example/dashboard/"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.run_request(url=url)
        self.api.generate.assert_not_called()
        self.assertEqual(self.config.read_bytes(), ORIGINAL)

    def test_invalid_proxy_paths_fail_closed(self):
        for path in (b"/k8s/clusters/c-test/..", b"/k8s/clusters/",
                     b"/k8s/clusters/%2F", b"/api/status"):
            self.config.write_bytes(ORIGINAL.replace(b"/k8s/clusters/c-test", path))
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.run_request()
        self.api.generate.assert_not_called()

    def test_no_write_after_verification_failure(self):
        self.api.verify.side_effect = RuntimeError("Verification failed (HTTP 403)")
        with self.assertRaises(RuntimeError):
            self.run_request()
        self.assertEqual(self.config.read_bytes(), ORIGINAL)
        self.assertEqual(list(self.directory.iterdir()), [self.config])

    def test_unchanged_token_is_actually_verified(self):
        self.api.generate.return_value = ORIGINAL
        before = self.config.stat()
        self.assertEqual(self.run_request()["status"], "unchanged")
        self.api.verify.assert_called_once()
        self.assertEqual(self.config.stat().st_ino, before.st_ino)

    def test_interleaved_external_edit_is_preserved(self):
        foreign = ORIGINAL + b"# saved by operator\n"
        self.api.verify.side_effect = lambda *_: self.config.write_bytes(foreign)
        with self.assertRaises(RuntimeError):
            self.run_request()
        self.assertEqual(self.config.read_bytes(), foreign)

    def test_external_replacement_with_same_data_is_preserved(self):
        def replace(*_):
            new = self.directory / "edited"
            new.write_bytes(ORIGINAL)
            os.replace(new, self.config)
        self.api.verify.side_effect = replace
        with self.assertRaises(RuntimeError):
            self.run_request()
        self.assertEqual(self.config.read_bytes(), ORIGINAL)

    def test_rejects_linked_targets(self):
        other = self.root / "unrelated"
        self.config.rename(other)
        self.config.symlink_to(other)
        with self.assertRaises((OSError, ValueError)):
            self.run_request()
        self.config.unlink()
        os.link(other, self.config)
        with self.assertRaises(ValueError):
            self.run_request()
        self.api.generate.assert_not_called()
        self.assertEqual(other.read_bytes(), ORIGINAL)

    def test_missing_mount_fails_before_external_requests(self):
        self.mount.side_effect = RuntimeError("unexpected mount")
        with self.assertRaises(RuntimeError):
            self.run_request()
        self.api.probe.assert_not_called()
        self.api.generate.assert_not_called()

    def test_unreadable_extended_attributes_leave_original_intact(self):
        before = self.config.stat()
        with patch.object(os, "listxattr", side_effect=OSError("attribute error")), self.assertRaises(RuntimeError):
            self.run_request()
        self.assertEqual(self.config.stat().st_ino, before.st_ino)
        self.assertEqual(self.config.read_bytes(), ORIGINAL)
        self.assertEqual(list(self.directory.iterdir()), [self.config])

    @unittest.skipUnless(hasattr(os, "setxattr"), "requires Linux fd-based xattr support")
    def test_real_extended_attribute_survives_atomic_replacement(self):
        os.setxattr(self.config, "user.automation", b"acl metadata")
        self.assertEqual(self.run_request()["status"], "updated")
        self.assertEqual(os.getxattr(self.config, "user.automation"), b"acl metadata")

    def test_inspect_accepts_both_bind_mount_access_modes_and_rejects_wrong_source(self):
        real_check = self.real_mount_check
        for writable in ("true", "false"):
            output = f"true\nbind\t{self.directory}\t{writable}\n"
            result = subprocess.CompletedProcess([], 0, stdout=output)
            with patch.object(self.worker.subprocess, "run", return_value=result):
                real_check("vpn_example", self.directory)
        result = subprocess.CompletedProcess([], 0, stdout="true\nbind\t/somewhere/else\ttrue\n")
        with patch.object(self.worker.subprocess, "run", return_value=result), self.assertRaises(RuntimeError):
            real_check("vpn_example", self.directory)

    def test_invalid_target_and_missing_password_are_rejected(self):
        for overrides in ({"site": "../other"}, {"env": "../prod"}, {"check": "false"},
                          {"password": ""}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.run_request(**overrides)
        self.api.generate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
