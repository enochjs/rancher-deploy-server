"""Build-host side of the Rancher kubeconfig token update command."""
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
from urllib.parse import urlsplit

from rancher_api import RancherAPI, RancherAPIError, RancherPinChanged
from rancher_kubeconfig import generated_token, inspect_config, replace_token
from rancher_trust import discover_pin


ROOT = Path("/home/linkmore/workspace/rancher-deploy-server")
NAMESPACES = {"test": "web-cloud-test", "prod": "web-cloud",
              "pre": "web-cloud-pre", "dev": "web-cloud-dev"}
DIRECTORY_FLAGS = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
MAX_CONFIG = 2 * 1024 * 1024


class InputError(ValueError):
    """A fixed diagnostic safe for the CLI."""


class UpdateError(RuntimeError):
    """An operational failure safe for the CLI."""


def parse_url(value):
    if not isinstance(value, str) or not value.isascii() or any(
        c in value for c in ("?", "#", "\\")
    ) or re.search(r"[\x00-\x20\x7f]", value):
        raise InputError("invalid Rancher HTTPS URL")
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise InputError("invalid Rancher HTTPS URL") from None
    if (parts.scheme != "https" or not host or parts.username is not None
            or parts.password is not None or port == 0
            or not re.fullmatch(r"[a-z0-9.:\-]+", host)):
        raise InputError("invalid Rancher HTTPS URL")
    authority = f"[{host}]" if ":" in host else host
    if port and port != 443:
        authority += f":{port}"
    return "https://" + authority, parts.path


def registered_alias(configs, site_env, login_origin, deploy_origin):
    fd = os.open(configs, DIRECTORY_FLAGS)
    try:
        try:
            raw, _ = read_target(fd, "rancher-aliases.json")
        except FileNotFoundError:
            return False
    finally:
        os.close(fd)
    try:
        aliases = json.loads(raw)
    except (ValueError, RecursionError):
        raise InputError("invalid Rancher address alias configuration") from None
    expected = {"login_origin": login_origin, "deploy_origin": deploy_origin}
    return isinstance(aliases, dict) and aliases.get(site_env) == expected


def resolve_cluster(configs, site_env, login_url, server):
    login_origin, base = parse_url(login_url)
    deploy_origin, path = parse_url(server)
    cluster = re.fullmatch(r"/k8s/clusters/([a-z0-9][a-z0-9.-]{0,252})", path)
    if base not in ("", "/") or cluster is None:
        raise InputError("Rancher URL and active kubeconfig cluster do not match")
    if login_origin == deploy_origin:
        return deploy_origin, cluster[1], None
    if ((urlsplit(login_origin).port or 443) != (urlsplit(deploy_origin).port or 443)
            or not registered_alias(configs, site_env, login_origin, deploy_origin)):
        raise InputError("Rancher URL and active kubeconfig cluster do not match the registered alias")
    return deploy_origin, cluster[1], login_origin


def choose_container(configs, site):
    try:
        settings = json.loads((configs / "config.json").read_bytes())
        names = [vpn["name"] for vpn in settings["vpns"]]
        if not all(isinstance(name, str) for name in names):
            raise TypeError
    except (KeyError, TypeError, ValueError, OSError):
        raise UpdateError("unable to read deployment VPN routes") from None
    vpn_name = f"vpn_{site}"
    return vpn_name if vpn_name in names else "docker-default-cli"


def check_mount(container, directory):
    template = ('{{.State.Running}}\n{{range .Mounts}}{{if eq .Destination "/kubeconfig"}}'
                '{{.Type}}\t{{.Source}}\t{{.RW}}\n{{end}}{{end}}')
    try:
        result = subprocess.run(["docker", "inspect", "--type", "container", "--format",
                                 template, container], capture_output=True, text=True, timeout=15)
        lines = result.stdout.strip().splitlines()
        matches = [f"bind\t{directory}\ttrue", f"bind\t{directory}\tfalse"]
        if result.returncode == 0 and len(lines) == 2 and lines[0] == "true" and lines[1] in matches:
            return
    except (OSError, subprocess.SubprocessError, UnicodeError):
        pass
    raise UpdateError("deployment container is stopped or has an unexpected kubeconfig mount")


def registered_ca(directory, name):
    try:
        directory_fd = os.open(directory, DIRECTORY_FLAGS)
        try:
            fd = os.open(name, FILE_FLAGS, dir_fd=directory_fd)
        finally:
            os.close(directory_fd)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as file:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise InputError("invalid registered Rancher CA file")
        data = file.read(65537)
        if len(data) > 65536 or not data.isascii() or not data.strip():
            raise InputError("invalid registered Rancher CA data")
        if fingerprint(os.fstat(fd)) != fingerprint(before):
            raise UpdateError("registered Rancher CA changed during read")
        return data.decode("ascii")


def establish_api(configs, site_env, container, origin, insecure, pin, alias_origin):
    ca_dir = configs / "rancher-ca"
    ca_file = site_env + ".pem"
    if alias_origin:
        ca = registered_ca(ca_dir, ca_file) if pin else None
        if ca is None:
            raise InputError("registered Rancher address aliases require a site CA and public-key pin")
        # One live certificate presented by the deploy endpoint must cover both identities.
        trusted_pin = discover_pin(ca, origin, container, also_for=alias_origin)
    else:
        api = RancherAPI(container, origin, insecure, pin)
        try:
            api.probe()
            return api, pin
        except RancherPinChanged:
            ca = registered_ca(ca_dir, ca_file) if pin else None
            if ca is None:
                raise
        trusted_pin = discover_pin(ca, origin, container)
    api = RancherAPI(container, origin, insecure, trusted_pin)
    api.probe()
    return api, trusted_pin


def fingerprint(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def read_target(directory_fd, name):
    with os.fdopen(os.open(name, FILE_FLAGS, dir_fd=directory_fd), "rb") as file:
        before = os.fstat(file.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise InputError("target must be a regular kubeconfig with a single link")
        raw = file.read(MAX_CONFIG + 1)
        if len(raw) > MAX_CONFIG:
            raise InputError("kubeconfig exceeds size limit")
        if fingerprint(before) != fingerprint(os.fstat(file.fileno())):
            raise UpdateError("kubeconfig changed during read")
        return raw, before


def ensure_current(directory_fd, name, original, info):
    current, metadata = read_target(directory_fd, name)
    if current != original or fingerprint(metadata) != fingerprint(info):
        raise UpdateError("kubeconfig was edited concurrently; retry with its latest contents")


def attributes(fd):
    # Linux exposes POSIX access ACLs and SELinux labels as extended attributes.
    return {name: os.getxattr(fd, name) for name in os.listxattr(fd)}


def security_metadata(info):
    return info.st_mode, info.st_uid, info.st_gid


def preserve_attributes(directory_fd, name, original_info, destination_fd):
    try:
        with os.fdopen(os.open(name, FILE_FLAGS, dir_fd=directory_fd), "rb") as source:
            if fingerprint(os.fstat(source.fileno())) != fingerprint(original_info):
                raise UpdateError("kubeconfig changed before copying its file attributes")
            expected = attributes(source.fileno())
        inherited = attributes(destination_fd)
        for key in inherited.keys() - expected.keys():
            os.removexattr(destination_fd, key)
        for key, value in expected.items():
            if inherited.get(key) != value:
                os.setxattr(destination_fd, key, value)
        if (attributes(destination_fd) != expected or
                security_metadata(os.fstat(destination_fd)) != security_metadata(original_info)):
            raise UpdateError("unable to preserve kubeconfig permissions or extended attributes")
        return expected
    except (AttributeError, OSError):
        raise UpdateError("unable to preserve kubeconfig permissions or extended attributes") from None


def install(directory_fd, name, original, info, updated):
    # A rename in the mounted directory atomically publishes the complete file.
    temporary = ".rotate-" + secrets.token_hex(16)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
    fd = os.open(temporary, flags, 0o600, dir_fd=directory_fd)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(updated)
            file.flush()
            own = os.fstat(fd)
            if (own.st_uid, own.st_gid) != (info.st_uid, info.st_gid):
                os.fchown(fd, info.st_uid, info.st_gid)
            os.fchmod(fd, stat.S_IMODE(info.st_mode))
            expected_attrs = preserve_attributes(directory_fd, name, info, fd)
            os.fsync(fd)
        ensure_current(directory_fd, name, original, info)
        os.replace(temporary, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory_fd)
        except FileNotFoundError:
            pass
    try:
        os.fsync(directory_fd)
        saved, saved_info = read_target(directory_fd, name)
        with os.fdopen(os.open(name, FILE_FLAGS, dir_fd=directory_fd), "rb") as file:
            if (saved != updated or security_metadata(saved_info) != security_metadata(info) or
                    fingerprint(os.fstat(file.fileno())) != fingerprint(saved_info) or
                    attributes(file.fileno()) != expected_attrs):
                raise OSError
    except (AttributeError, OSError, ValueError, RuntimeError):
        raise UpdateError("token was written but final readback or directory sync failed") from None


def rotate(request, *, root=ROOT):
    if not isinstance(request, dict):
        raise InputError("invalid rotation request")
    site, env, check = (request.get(key) for key in ("site", "env", "check"))
    if not isinstance(site, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", site):
        raise InputError("invalid site")
    if not isinstance(env, str) or env not in NAMESPACES or not isinstance(check, bool):
        raise InputError("invalid environment or check mode")
    if not check and not all(isinstance(request.get(k), str) and request[k]
                             for k in ("username", "password")):
        raise InputError("missing Rancher credentials for this site and environment")
    pin = request.get("pin")
    if pin is not None and (not isinstance(pin, str) or not re.fullmatch(
            r"sha256//[a-zA-Z0-9+/]{43}=", pin)):
        raise InputError("invalid Rancher TLS public key pin")

    name = f"{site}.{env}.yml"
    configs = root / "configs"
    directory = configs / "kubeconfig"
    configs_fd = os.open(configs, DIRECTORY_FLAGS)
    try:
        directory_fd = os.open("kubeconfig", DIRECTORY_FLAGS, dir_fd=configs_fd)
    finally:
        os.close(configs_fd)
    try:
        # Lock the existing directory, so a check doesn't leave lockfiles alongside secrets.
        fcntl.flock(directory_fd, fcntl.LOCK_SH if check else fcntl.LOCK_EX)
        original, metadata = read_target(directory_fd, name)
        target = inspect_config(original)
        site_env = f"{site}.{env}"
        origin, cluster, alias_origin = resolve_cluster(configs, site_env, request.get("url"), target.server)
        container = choose_container(configs, site)
        check_mount(container, directory)
        api, active_pin = establish_api(configs, site_env, container, origin, target.insecure, pin, alias_origin)
        status = "checked"
        if not check:
            fresh = api.generate(cluster, request["username"], request["password"])
            if alias_origin:
                alternate_server = f"{alias_origin}/k8s/clusters/{cluster}"
                candidate = generated_token(fresh, target.server, alternate_server)
            else:
                candidate = generated_token(fresh, target.server)
            updated = replace_token(original, candidate)
            api.verify(cluster, candidate, NAMESPACES[env])
            if updated == original:
                ensure_current(directory_fd, name, original, metadata)
                status = "unchanged"
            else:
                install(directory_fd, name, original, metadata, updated)
                status = "updated"
        result = {"status": status, "site": site, "env": env, "file": f"configs/kubeconfig/{name}",
                  "container": container, "tls": "pinned" if active_pin else "verified"}
        if active_pin != pin:
            result["renewed_pin"] = active_pin
        return result
    finally:
        os.close(directory_fd)


def main():
    try:
        raw = sys.stdin.buffer.read(65537)
        if len(raw) > 65536:
            raise InputError("request exceeds size limit")
        try:
            request = json.loads(raw)
        except (ValueError, RecursionError):
            raise InputError("invalid rotation request JSON") from None
        result = rotate(request)
    except (InputError, UpdateError, RancherAPIError) as exc:
        message = str(exc)
    except ValueError:
        # External input and YAML parser errors can contain token-bearing source lines.
        message = "unable to validate target kubeconfig or generated credential"
    except OSError:
        message = "unable to access the target file, directory or required executable"
    except Exception:
        message = "unexpected rotation error"
    else:
        print(json.dumps(result))
        return 0
    print(f"rotation failed: {message}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
