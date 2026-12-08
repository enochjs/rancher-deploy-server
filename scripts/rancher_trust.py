"""Derive a curl SPKI pin from a leaf verified against a registered Rancher CA."""

import base64
import hashlib
import ipaddress
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.parse import urlsplit

from rancher_api import RancherAPIError


CERTIFICATE = re.compile(
    rb"^-----BEGIN CERTIFICATE-----\r?\n(?:[a-zA-Z0-9+/=]+\r?\n)+"
    rb"-----END CERTIFICATE-----\r?$", re.MULTILINE
)


def _run(args, failure, data=b""):
    try:
        result = subprocess.run(args, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise RancherAPIError(f"trust: {failure}") from None
    if result.returncode:
        raise RancherAPIError(f"trust: {failure}")
    return result.stdout


def _endpoint(origin):
    if (not isinstance(origin, str)
            or not re.fullmatch(r"https://(?:[a-zA-Z0-9.-]+|\[[a-fA-F0-9:]+\])(?::[0-9]+)?", origin)):
        raise RancherAPIError("trust: invalid Rancher target")
    try:
        endpoint = urlsplit(origin)
        host = endpoint.hostname
        if not host or endpoint.port == 0:
            raise ValueError
        port = endpoint.port or 443
    except ValueError:
        raise RancherAPIError("trust: invalid Rancher target") from None
    try:
        ipaddress.ip_address(host)
        identity_option = "-verify_ip"
    except ValueError:
        identity_option = "-verify_hostname"
    return host, port, identity_option


def discover_pin(ca_pem: str, origin: str, container: str, *, also_for: str | None = None) -> str:
    if not isinstance(container, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", container):
        raise RancherAPIError("trust: invalid Rancher target")
    host, port, option = _endpoint(origin)
    identities = [(option, host)]
    if also_for is not None:
        alias, alias_port, alias_option = _endpoint(also_for)
        if alias_port != port:
            raise RancherAPIError("trust: Rancher endpoint ports differ")
        if alias != host:
            identities.append((alias_option, alias))
    if not isinstance(ca_pem, str) or not ca_pem.isascii() or len(ca_pem) > 128 * 1024:
        raise RancherAPIError("trust: invalid registered CA")
    ca = ca_pem.strip().encode("ascii")
    if not CERTIFICATE.fullmatch(ca):
        raise RancherAPIError("trust: invalid registered CA")

    address = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    command = ["docker", "exec", "-i", container, "openssl", "s_client", "-connect",
               address, "-showcerts"]
    if option == "-verify_hostname":
        command.extend(["-servername", host])
    peer = _run(command, "cannot read peer certificate chain")
    chain = CERTIFICATE.findall(peer)
    if not chain or len(chain) > 32:
        raise RancherAPIError("trust: invalid peer certificate chain")

    try:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            registered, leaf = root / "ca.pem", root / "leaf.pem"
            registered.write_bytes(ca + b"\n")
            leaf.write_bytes(chain[0] + b"\n")
            # The presented chain can contain a root. Every peer-supplied certificate
            # after the leaf is untrusted; the explicit local CA is the only anchor.
            verify = ["openssl", "verify", "-no-CAfile", "-no-CApath", "-no-CAstore",
                      "-trusted", str(registered), "-purpose", "sslserver"]
            if len(chain) > 1:
                intermediates = root / "untrusted.pem"
                intermediates.write_bytes(b"\n".join(chain[1:]) + b"\n")
                verify.extend(["-untrusted", str(intermediates)])
            for identity_option, name in identities:
                _run(verify + [identity_option, name, str(leaf)],
                     "peer certificate chain, validity or site identity check failed")
            pubkey = _run(["openssl", "x509", "-in", str(leaf), "-pubkey", "-noout"],
                          "cannot read verified leaf public key")
            der = _run(["openssl", "pkey", "-pubin", "-outform", "DER"],
                       "cannot encode verified leaf public key", pubkey)
    except OSError:
        raise RancherAPIError("trust: certificate verification workspace unavailable") from None
    return "sha256//" + base64.b64encode(hashlib.sha256(der).digest()).decode("ascii")
