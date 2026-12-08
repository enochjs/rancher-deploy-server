import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import rotate_rancher_token as cli


class LauncherTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.env = Path(tmp.name) / ".env"
        self.pins = self.env.with_name("pins.json")
        self.pins.write_text("{}")
        self.env.write_text(
            'SHANSHAN_RANCHER_TEST_URL=https://stage.example/\n'
            'SHANSHAN_RANCHER_TEST_USERNAME=operator\n'
            'SHANSHAN_RANCHER_TEST_PASSWORD="a#= $literal"\n'
            'SHANSHAN_RANCHER_PROD_PASSWORD=unrelated\n'
        )

    def test_send_exact_target_and_only_its_secrets_over_stdin(self):
        result = cli.build_request("vpn_shanshan", "stage", self.env, self.pins, False)
        self.assertEqual(result, dict(site="shanshan", env="test", check=False,
                                     url="https://stage.example/", username="operator",
                                     password="a#= $literal"))
        with patch.object(subprocess, "run") as run:
            reply = dict(status="updated", site="shanshan", env="test", tls="pinned",
                         file="configs/kubeconfig/shanshan.test.yml", container="vpn_shanshan",
                         unrelated="do not display raw remote fields")
            run.return_value = subprocess.CompletedProcess([], 0, json.dumps(reply).encode(), b'')
            report = cli.invoke(result)
            self.assertEqual(report["status"], "updated")
            self.assertNotIn("unrelated", report)
            args, kwargs = run.call_args
            self.assertNotIn(result["password"], " ".join(args[0]))
            self.assertEqual(json.loads(kwargs["input"]), result)
            self.assertNotIn("env", kwargs)

    def test_check_payload_never_contains_login(self):
        self.env.write_text("SHANSHAN_RANCHER_TEST_URL=https://stage.example\n")
        request = cli.build_request("shanshan", "test", self.env, self.pins, True)
        self.assertEqual(set(request), {"site", "env", "url", "check"})
        with self.assertRaisesRegex(ValueError, "SHANSHAN_RANCHER_TEST_USERNAME"):
            cli.build_request("shanshan", "test", self.env, self.pins, False)

    def test_selects_pin_for_one_target_and_accepts_main_alias(self):
        self.env.write_text("TANGSHI_RANCHER_PROD_URL=https://production.example\n")
        pin = "sha256//" + "A"*43 + "="
        self.pins.write_text(json.dumps({"tangshi.prod": pin}))
        request = cli.build_request("tangshi", "main", self.env, self.pins, True)
        self.assertEqual((request["env"], request["pin"]), ("prod", pin))

    def test_unknown_environment_and_ambiguous_credentials_fail_locally(self):
        for site, env in [("../prod", "test"), ("shanshan", "unknown")]:
            with self.assertRaises(ValueError):
                cli.build_request(site, env, self.env, self.pins, True)
        with self.env.open("a") as f:
            f.write("SHANSHAN_RANCHER_TEST_PASSWORD=conflict\n")
        with self.assertRaisesRegex(ValueError, "SHANSHAN_RANCHER_TEST_PASSWORD"):
            cli.build_request("shanshan", "test", self.env, self.pins, False)

    def test_only_sanitized_worker_diagnostic_reaches_caller(self):
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
            [], 1, b"response-contents", b"ssh banner\nrotation failed: probe failed (HTTP 403)\n"
        )):
            with self.assertRaisesRegex(RuntimeError, r"^probe failed \(HTTP 403\)$"):
                cli.invoke({})

    def test_remembers_verified_new_pin_without_overwriting_other_sites_or_edits(self):
        old, new, other = ("sha256//" + ch*43 + "=" for ch in "ABC")
        self.pins.write_text(json.dumps({"shanshan.test": old, "bettas.prod": other}))
        request = self.make_request_with_pin(old)
        self.assertTrue(cli.remember_pin(self.pins, request, new))
        stored = json.loads(self.pins.read_text())
        self.assertEqual(stored, {"shanshan.test": new, "bettas.prod": other})
        self.assertFalse(cli.remember_pin(self.pins, request, other))
        self.assertEqual(json.loads(self.pins.read_text()), stored)
        self.assertFalse(cli.remember_pin(self.pins, dict(request, check=True), other))

    def make_request_with_pin(self, pin):
        return dict(site="shanshan", env="test", pin=pin, check=False)

