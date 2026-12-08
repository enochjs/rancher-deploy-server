import codecs
import unittest

from scripts.rancher_kubeconfig import generated_token, inspect_config, replace_token


PROXY = "https://rancher.example/k8s/clusters/c-ab123"
ORIGINAL = "token-id:old.synthetic"
REPLACEMENT = "kubeconfig-user-test:new.synthetic"
CONFIG = """# 集群配置
apiVersion: v1
kind: Config
clusters:
- name: proxy
  cluster:
    server: https://rancher.example/k8s/clusters/c-ab123
    insecure-skip-tls-verify: true
- name: internal
  cluster: {server: 'https://direct.example'}
contexts:
- name: 正常
  context: {user: selected, cluster: proxy}
- name: direct
  context: {user: other, cluster: internal}
users:
- name: other
  user: {token: 'token-id:old.synthetic'}
- name: selected
  user:
    token: "token-id:old.synthetic"   # 中文 token-id:old.synthetic
current-context: 正常
"""


class KubeconfigTest(unittest.TestCase):
    def test_only_active_scalar_bytes_change(self):
        for quote in ('"', "'", ""):
            with self.subTest(quote=quote):
                configured = CONFIG.replace(f'"{ORIGINAL}"', f"{quote}{ORIGINAL}{quote}")
                raw = codecs.BOM_UTF8 + configured.replace("\n", "\r\n").encode()
                expected = raw.replace(f"token: {quote}{ORIGINAL}{quote}   #".encode(),
                                       f"token: {quote}{REPLACEMENT}{quote}   #".encode())
                target = inspect_config(raw)
                self.assertEqual((target.server, target.token, target.insecure),
                                 (PROXY, ORIGINAL, True))
                self.assertNotIn(ORIGINAL, repr(target))
                self.assertEqual(replace_token(raw, REPLACEMENT), expected)

    def test_generated_selects_proxy_instead_of_direct_current_context(self):
        raw = CONFIG.replace("current-context: 正常", "current-context: direct")
        raw = raw.replace(f'"{ORIGINAL}"', f'"{REPLACEMENT}"').encode()
        self.assertEqual(generated_token(raw, PROXY + "/"), REPLACEMENT)
        self.assertFalse(inspect_config(raw).insecure)
        with self.assertRaises(ValueError):
            generated_token(raw, PROXY + "-other")

    def test_generated_rejects_ambiguous_or_unreferenced_proxy(self):
        for config in (
            CONFIG.replace("user: other, cluster: internal", "user: other, cluster: proxy"),
            CONFIG.replace("user: selected, cluster: proxy", "user: selected, cluster: internal"),
            CONFIG.replace("https://direct.example", PROXY),
        ):
            with self.subTest():
                with self.assertRaises(ValueError):
                    generated_token(config.encode(), PROXY)

    def test_alternate_proxy_is_explicit_and_preserves_cluster_path(self):
        alternate = PROXY.replace("rancher.example", "vpn.example:9443")
        raw = CONFIG.replace(PROXY, alternate).replace(f'"{ORIGINAL}"', f'"{REPLACEMENT}"').encode()
        self.assertEqual(generated_token(raw, PROXY, alternate_server=alternate), REPLACEMENT)
        with self.assertRaises(ValueError):
            generated_token(raw, PROXY)
        wrong = alternate.replace("c-ab123", "c-other")
        with self.assertRaises(ValueError):
            generated_token(CONFIG.replace(PROXY, wrong).encode(), PROXY, alternate_server=wrong)

    def test_two_proxy_addresses_share_one_cluster_and_context_candidate_budget(self):
        alternate = PROXY.replace("rancher.example", "vpn.example:9443")
        for config in (
            CONFIG.replace("https://direct.example", alternate),
            CONFIG.replace(PROXY, alternate).replace("user: other, cluster: internal",
                                                      "user: other, cluster: proxy"),
        ):
            with self.subTest(), self.assertRaises(ValueError):
                generated_token(config.encode(), PROXY, alternate_server=alternate)

    def test_generated_matches_canonical_https_authority_and_exact_cluster_path(self):
        self.assertEqual(generated_token(CONFIG.encode(), PROXY.replace("rancher.example",
                                                                        "RANCHER.example:443")), ORIGINAL)
        for bad in (None, "rancher.example", PROXY + "?other", PROXY.replace("example", "example:444"),
                    PROXY.replace("rancher.", "attacker@rancher."), PROXY + "\n"):
            with self.subTest():
                with self.assertRaises(ValueError):
                    generated_token(CONFIG.encode(), bad)

    def test_ambiguous_and_malformed_source_rejected_without_leaking_tokens(self):
        for config in (
            CONFIG.replace("name: other", "name: selected"),
            CONFIG.replace("insecure-skip-tls-verify: true", "insecure-skip-tls-verify: 'false'"),
            CONFIG.replace("insecure-skip-tls-verify: true", "insecure-skip-tls-verify: !!bool invalid"),
            CONFIG.replace("current-context: 正常", "current-context: missing"),
            CONFIG.replace("  user:\n", "  user:\n    token: first\n"),
            CONFIG.replace("  user:\n", "  user:\n    exec: {command: anything}\n"),
            CONFIG.replace("  user:\n", "  user:\n    tokenFile: file\n"),
            CONFIG.replace(f"'{ORIGINAL}'", f"&secret '{ORIGINAL}'")
                  .replace(f'"{ORIGINAL}"', "*secret"),
            CONFIG.replace(f'"{ORIGINAL}"', f'!!str "{ORIGINAL}"'),
            CONFIG.replace(f'"{ORIGINAL}"', "|\n      token-id:old.synthetic"),
            CONFIG + "[malformed",
        ):
            with self.subTest():
                with self.assertRaises(ValueError) as raised:
                    replace_token(config.encode(), REPLACEMENT)
                self.assertNotIn(ORIGINAL, str(raised.exception))
                self.assertNotIn(REPLACEMENT, str(raised.exception))

    def test_dangerous_or_non_string_replacement_rejected(self):
        for token in ("", "bad\nconfig: value", "x' y", "x#comment", "\x00", None, "x" * 16384):
            with self.subTest():
                with self.assertRaises(ValueError):
                    replace_token(CONFIG.encode(), token)

    def test_plain_replacement_must_remain_a_yaml_string(self):
        raw = CONFIG.replace(f'"{ORIGINAL}"', ORIGINAL).encode()
        with self.assertRaises(ValueError):
            replace_token(raw, "false")
