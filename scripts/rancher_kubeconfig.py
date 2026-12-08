"""Read the active Rancher credential and edit just its scalar in a kubeconfig."""

import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import yaml
from yaml.nodes import MappingNode, ScalarNode, SequenceNode


YAML = "tag:yaml.org,2002:"
TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._~+/:=-]{0,8191}", re.ASCII)


@dataclass(frozen=True)
class Target:
    server: str
    token: str = field(repr=False)
    insecure: bool


def _mapping(value):
    if not isinstance(value, dict):
        raise ValueError("Invalid kubeconfig mapping")
    return value


def _string(node):
    if not isinstance(node, ScalarNode) or node.tag != YAML + "str" or not node.value:
        raise ValueError("Missing or invalid kubeconfig string")
    return node.value


def _unpack(node, seen):
    # A reused node can refer to another user's token; a merge can override it.
    if node in seen:
        raise ValueError("YAML aliases are unsupported in kubeconfig")
    seen.add(node)
    if isinstance(node, MappingNode) and node.tag == YAML + "map":
        result = {}
        keys = set()
        for key_node, value in node.value:
            key = _string(_unpack(key_node, seen))
            if key.casefold() in keys:
                raise ValueError("Duplicate kubeconfig key")
            keys.add(key.casefold())
            result[key] = _unpack(value, seen)
        return result
    if isinstance(node, SequenceNode) and node.tag == YAML + "seq":
        return [_unpack(item, seen) for item in node.value]
    if isinstance(node, ScalarNode):
        return node
    raise ValueError("Invalid kubeconfig YAML node")


def _named(section, value_key):
    if not isinstance(section, list) or not section:
        raise ValueError("Missing kubeconfig entries")
    result = {}
    for entry in section:
        entry = _mapping(entry)
        name = _string(entry.get("name"))
        if name in result:
            raise ValueError("Duplicate kubeconfig entry name")
        result[name] = _mapping(entry.get(value_key))
    return result


class _Config:
    def __init__(self, raw):
        if not isinstance(raw, bytes) or len(raw) > 2 * 1024 * 1024:
            raise ValueError("Invalid kubeconfig input")
        try:
            self.text = raw.decode("utf-8")
            root = _mapping(_unpack(yaml.compose(self.text, Loader=yaml.SafeLoader), set()))
        except (UnicodeError, yaml.YAMLError, RecursionError):
            # Scanner and parser errors can contain whole lines of private input.
            raise ValueError("Invalid kubeconfig encoding or YAML") from None
        if _string(root.get("apiVersion")) != "v1" or _string(root.get("kind")) != "Config":
            raise ValueError("Expected a v1 kubeconfig")
        self.current = _string(root.get("current-context"))
        self.clusters = _named(root.get("clusters"), "cluster")
        self.contexts = _named(root.get("contexts"), "context")
        self.users = _named(root.get("users"), "user")

    def active(self):
        context = _mapping(self.contexts.get(self.current))
        cluster = _mapping(self.clusters.get(_string(context.get("cluster"))))
        tls = cluster.get("insecure-skip-tls-verify")
        insecure = False
        if tls is not None:
            if (not isinstance(tls, ScalarNode) or tls.tag != YAML + "bool" or
                    tls.value.lower() not in {"true", "yes", "on", "false", "no", "off"}):
                raise ValueError("Invalid kubeconfig TLS flag")
            insecure = tls.value.lower() in {"true", "yes", "on"}
        token = self.credential(context)
        return Target(_string(cluster.get("server")), token.value, insecure), token

    def credential(self, context):
        user = _mapping(self.users.get(_string(context.get("user"))))
        if user.keys() - {"token", "extensions"}:
            raise ValueError("Expected a token-only kubeconfig user")
        node = user.get("token")
        value = _string(node)
        if not TOKEN.fullmatch(value) or node.style not in (None, "'", '"'):
            raise ValueError("Unsupported kubeconfig token")
        # Reject explicit tags, anchors and multiline/escaped representations.
        # Checking the complete source span also protects the quote boundaries.
        quote = node.style or ""
        if self.text[node.start_mark.index:node.end_mark.index] != quote + value + quote:
            raise ValueError("Unsupported kubeconfig token representation")
        return node


def inspect_config(raw: bytes) -> Target:
    target, _ = _Config(raw).active()
    return target


def replace_token(raw: bytes, new_token: str) -> bytes:
    if not isinstance(new_token, str) or not TOKEN.fullmatch(new_token):
        raise ValueError("Invalid replacement token")
    config = _Config(raw)
    _, node = config.active()
    quote_size = int(bool(node.style))
    before = config.text[:node.start_mark.index + quote_size]
    after = config.text[node.end_mark.index - quote_size:]
    candidate = (before + new_token + after).encode("utf-8")
    if inspect_config(candidate).token != new_token:
        raise ValueError("Invalid replacement kubeconfig")
    return candidate


def _endpoint(url):
    if not isinstance(url, str) or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise ValueError("Invalid kubeconfig server URL")
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise ValueError("Invalid kubeconfig server URL") from None
    if (parsed.scheme != "https" or not host or parsed.username is not None or
            parsed.password is not None or "?" in url or "#" in url or "\\" in url):
        raise ValueError("Invalid kubeconfig server URL")
    return host, port if port is not None else 443, parsed.path.rstrip("/")


def generated_token(raw: bytes, expected_server: str, alternate_server: str | None = None) -> str:
    config = _Config(raw)
    expected = _endpoint(expected_server)
    endpoints = {expected}
    if alternate_server is not None:
        alternate = _endpoint(alternate_server)
        if alternate[2] != expected[2]:
            raise ValueError("Alternate Rancher endpoint must use the same cluster path")
        endpoints.add(alternate)
    cluster_names = [
        name for name, cluster in config.clusters.items()
        if _endpoint(_string(cluster.get("server"))) in endpoints
    ]
    if len(cluster_names) != 1:
        raise ValueError("Expected one matching Rancher proxy cluster")
    contexts = [context for context in config.contexts.values()
                if _string(context.get("cluster")) == cluster_names[0]]
    if len(contexts) != 1:
        raise ValueError("Expected one context for the Rancher proxy cluster")
    return config.credential(contexts[0]).value
