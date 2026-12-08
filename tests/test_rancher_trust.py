import base64
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from rancher_api import RancherAPIError
from rancher_trust import discover_pin


OPENSSL = subprocess.run


class RancherTrustTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)

        def openssl(*args, data=None):
            return OPENSSL(["openssl", *args], cwd=cls.root, input=data, check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout

        # Generate an independent private PKI with a real intermediate and a
        # second root that can be injected into the system's default trust file.
        def issue(name, issuer=None, extensions=()):
            openssl("req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                    "-nodes", "-subj", "/CN=" + name, "-keyout", name + ".key", "-out", name + ".csr")
            extfile = cls.root / (name + ".ext")
            extfile.write_text("\n".join(extensions) + "\n")
            signer = (["-signkey", name + ".key"] if issuer is None
                      else ["-CA", issuer + ".pem", "-CAkey", issuer + ".key", "-CAcreateserial"])
            openssl("x509", "-req", "-days", "2", "-in", name + ".csr", *signer,
                    "-extfile", str(extfile), "-out", name + ".pem")

        ca_ext = ("basicConstraints=critical,CA:TRUE", "keyUsage=critical,keyCertSign,cRLSign")
        issue("registered", extensions=ca_ext)
        issue("another", extensions=ca_ext)
        issue("intermediate", "registered", ca_ext)
        identity = "subjectAltName=DNS:rancher.example,IP:10.0.0.3,IP:2001:db8::3"
        issue("leaf", "intermediate", ("basicConstraints=critical,CA:FALSE",
                                       "extendedKeyUsage=serverAuth", identity))
        issue("client", "intermediate", ("basicConstraints=critical,CA:FALSE",
                                         "extendedKeyUsage=clientAuth", identity))
        (cls.root / "ca.cnf").write_text(
            "[ca]\ndefault_ca=issuer\n[issuer]\n"
            "database=index\nnew_certs_dir=.\nserial=serial\ndefault_md=sha256\n"
            "certificate=intermediate.pem\nprivate_key=intermediate.key\n"
            "policy=subject\n[subject]\ncommonName=supplied\n"
        )
        (cls.root / "index").touch()
        (cls.root / "serial").write_text("20\n")
        openssl("ca", "-batch", "-config", "ca.cnf", "-in", "leaf.csr", "-extfile", "leaf.ext",
                "-notext", "-startdate", "200101000000Z", "-enddate", "210101000000Z",
                "-out", "expired.pem")
        cls.leaf = (cls.root / "leaf.pem").read_bytes()
        cls.intermediate = (cls.root / "intermediate.pem").read_bytes()
        cls.registered = (cls.root / "registered.pem").read_text()
        cls.other = (cls.root / "another.pem").read_text()
        der = openssl("pkey", "-in", "leaf.key", "-pubout", "-outform", "DER")
        cls.pin = "sha256//" + base64.b64encode(hashlib.sha256(der).digest()).decode()

    def discover(self, *, origin="https://rancher.example:8443", ca=None, chain=None, also_for=None):
        self.commands = []
        def run(command, **kwargs):
            self.commands.append(command)
            if command[0] == "docker":
                self.docker_args = command
                return subprocess.CompletedProcess(command, 0, chain if chain is not None else
                                                   self.leaf + self.intermediate, b"")
            return OPENSSL(command, **kwargs)
        with patch("rancher_trust.subprocess.run", side_effect=run):
            return discover_pin(self.registered if ca is None else ca, origin, "vpn_example",
                                also_for=also_for)

    def test_chain_validates_site_and_returns_actual_leaf_spki(self):
        self.assertEqual(self.discover(), self.pin)
        self.assertEqual(self.docker_args[:6], ["docker", "exec", "-i", "vpn_example", "openssl", "s_client"])
        self.assertIn("-servername", self.docker_args)
        self.assertIn("rancher.example:8443", self.docker_args)
        verify = next(cmd for cmd in self.commands if cmd[:2] == ["openssl", "verify"])
        for opt in ("-no-CAfile", "-no-CApath", "-no-CAstore", "-trusted", "-untrusted", "-verify_hostname"):
            self.assertIn(opt, verify)
        for ip, address in (("10.0.0.3", "10.0.0.3:443"), ("[2001:db8::3]", "[2001:db8::3]:443")):
            self.assertEqual(self.discover(origin="https://" + ip), self.pin)
            self.assertIn(address, self.docker_args)
            self.assertNotIn("-servername", self.docker_args)

    def test_peer_supplied_and_system_trusted_root_cannot_replace_registered_ca(self):
        chain = self.leaf + self.intermediate + self.registered.encode()
        with patch.dict(os.environ, {"SSL_CERT_FILE": str(self.root / "registered.pem")}):
            with self.assertRaisesRegex(RancherAPIError, "trust"):
                self.discover(ca=self.other, chain=chain)

    def test_alias_identity_is_verified_on_same_peer_certificate_without_connecting_to_alias(self):
        self.assertEqual(self.discover(origin="https://10.0.0.3", also_for="https://rancher.example:443"), self.pin)
        connections = [cmd for cmd in self.commands if cmd[0] == "docker"]
        self.assertEqual(len(connections), 1)
        self.assertIn("10.0.0.3:443", connections[0])
        self.assertNotIn("rancher.example", str(connections[0]))
        for first, second in (("rancher.example", "10.0.0.9"), ("10.0.0.9", "rancher.example")):
            with self.subTest(first=first), self.assertRaisesRegex(RancherAPIError, "identity"):
                self.discover(origin="https://" + first, also_for="https://" + second)

    def test_alias_rejects_non_origin_or_different_port_before_network_access(self):
        for alias in ("https://10.0.0.3:443", "https://10.0.0.3:8443/path", "http://10.0.0.3:8443"):
            with self.subTest(alias=alias), self.assertRaisesRegex(RancherAPIError, "trust"):
                self.discover(also_for=alias)
            self.assertEqual(self.commands, [])

    def test_identity_server_purpose_intermediate_and_malformed_inputs(self):
        cases = [
            {"origin": "https://different.example"},
            {"origin": "https://10.0.0.9"},
            {"chain": self.leaf},
            {"chain": (self.root / "client.pem").read_bytes() + self.intermediate},
            {"chain": (self.root / "expired.pem").read_bytes() + self.intermediate},
            {"ca": "broken CA"},
            {"chain": b"non-certificate data"},
        ]
        for case in cases:
            with self.subTest(keys=list(case)), self.assertRaisesRegex(RancherAPIError, "trust"):
                self.discover(**case)


if __name__ == "__main__":
    unittest.main()
