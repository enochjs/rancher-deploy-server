"""Rancher kubeconfig issuance and read-only checks through the deploy network."""

import json
import re
import subprocess
from urllib.parse import urlsplit


class RancherAPIError(RuntimeError):
    """A stage and reason that are safe to report to the operator."""


class RancherPinChanged(RancherAPIError):
    """The peer's TLS key differs from the configured SPKI pin."""


def _docker(args, stdin, stage):
    try:
        result = subprocess.run(
            ["docker", *args], input=stdin, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=40, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise RancherAPIError(f"{stage}: Docker or network unavailable") from None
    if result.returncode:
        if result.returncode == 60:
            raise RancherAPIError(f"{stage}: certificate verification failed (curl 60)")
        if result.returncode == 90 and args[0] in ("exec", "run"):
            raise RancherPinChanged(f"{stage}: public-key pin mismatch (curl 90)")
        raise RancherAPIError(f"{stage}: Docker/curl exited with code {result.returncode}")
    return result.stdout


def _valid_token(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9:._~+/=-]+", value))


def _validate_cluster(cluster_id):
    if not isinstance(cluster_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,252}", cluster_id):
        raise ValueError("Invalid cluster ID")


def _json_object(body, stage):
    try:
        obj = json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        obj = None
    if not isinstance(obj, dict):
        raise RancherAPIError(f"{stage}: unexpected JSON response")
    return obj


class RancherAPI:
    def __init__(self, container: str, origin: str, insecure: bool, pin: str | None = None):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", container):
            raise ValueError("Invalid deploy container name")
        if not re.fullmatch(r"https://(?:[a-zA-Z0-9.-]+|\[[a-fA-F0-9:]+\])(?::[0-9]+)?", origin):
            raise ValueError("Invalid Rancher HTTPS origin")
        try:
            parsed = urlsplit(origin)
            if parsed.port == 0:
                raise ValueError
        except ValueError:
            raise ValueError("Invalid Rancher HTTPS origin") from None
        if pin is not None and not re.fullmatch(r"sha256//[A-Za-z0-9+/]{43}=", pin):
            raise ValueError("Invalid Rancher TLS public-key pin")
        self.container = container
        self.origin = origin
        self.insecure = insecure
        self.pin = pin
        self._image = None

    def _curl(self, stage):
        if self.container == "docker-default-cli":
            return ["exec", "-i", self.container, "curl"]
        if self._image is None:
            # The VPN image has no curl. Share only its network with the locally
            # available default CLI image; Docker's .Image is the content ID.
            image = _docker(
                ["container", "inspect", "--format", "{{.Image}}", "docker-default-cli"],
                b"", stage,
            ).strip()
            if not re.fullmatch(rb"sha256:[0-9a-f]{64}", image):
                raise RancherAPIError(f"{stage}: local curl image unavailable")
            self._image = image.decode("ascii")
        return ["run", "--rm", "-i", "--pull=never", "--log-driver=none", "--network", "container:" + self.container,
                "--entrypoint", "curl", self._image]

    def _request(self, stage, path, *, token=None, payload=None):
        args = self._curl(stage) + [
            "-q", "--silent", "--noproxy", "*", "--proto", "=https", "--max-redirs", "0",
            "--connect-timeout", "8", "--max-time", "30", "--max-filesize", "8388608",
            "--write-out", "\\n%{http_code}", "--config", "-",
        ]
        if self.insecure and self.pin:
            args.append("--insecure")
        if self.pin:
            args.extend(["--pinnedpubkey", self.pin])
        config = []
        if token is not None:
            if not _valid_token(token):
                raise RancherAPIError(f"{stage}: invalid bearer token")
            config.append('header = "Authorization: Bearer ' + token + '"')
        if payload is not None:
            config.append('header = "Content-Type: application/json"')
            # curl's double-quoted config syntax unescapes the JSON body's quotes
            # and backslashes. The inner encoder makes the payload ASCII-only.
            config.append("data-binary = " + json.dumps(json.dumps(payload)))
        data = ("\n".join(config) + "\n").encode("ascii")
        output = _docker(args + ["--url", self.origin + path], data, stage)
        body, _, status = output.rpartition(b"\n")
        if not re.fullmatch(rb"[0-9]{3}", status):
            raise RancherAPIError(f"{stage}: missing HTTP status")
        if not status.startswith(b"2"):
            raise RancherAPIError(f"{stage}: HTTP {status.decode('ascii')}")
        return body

    def probe(self):
        if self._request("probe", "/ping").strip() != b"pong":
            raise RancherAPIError("probe: unexpected Rancher ping response")

    def login(self, username: str, password: str) -> str:
        result = self._request(
            "login", "/v3-public/localProviders/local?action=login",
            payload={"username": username, "password": password, "responseType": "json", "ttl": 60000},
        )
        session = _json_object(result, "login").get("token")
        if not _valid_token(session):
            raise RancherAPIError("login: missing or invalid session token")
        return session

    def generate(self, cluster_id: str, username: str, password: str) -> bytes:
        _validate_cluster(cluster_id)
        session = self.login(username, password)
        result = self._request(
            "generate", f"/v3/clusters/{cluster_id}?action=generateKubeconfig",
            token=session, payload={},
        )
        config = _json_object(result, "generate").get("config")
        if not isinstance(config, str) or not config.strip():
            raise RancherAPIError("generate: missing kubeconfig")
        try:
            return config.encode("utf-8")
        except UnicodeError:
            raise RancherAPIError("generate: invalid kubeconfig text") from None

    def verify(self, cluster_id: str, new_token: str, namespace: str):
        _validate_cluster(cluster_id)
        if not isinstance(namespace, str) or not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?", namespace):
            raise ValueError("Invalid Kubernetes namespace")
        result = self._request(
            "verify", f"/k8s/clusters/{cluster_id}/apis/apps/v1/namespaces/{namespace}/deployments?limit=1",
            token=new_token,
        )
        obj = _json_object(result, "verify")
        if (obj.get("kind") != "DeploymentList" or obj.get("apiVersion") != "apps/v1"
                or not isinstance(obj.get("items"), list)):
            raise RancherAPIError("verify: unexpected Kubernetes deployment list")
