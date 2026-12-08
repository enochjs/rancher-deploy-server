"""Update one build-host Rancher kubeconfig using the selected local credentials."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile


ENV_FILE = Path.home() / "enochjs/ai/codex-skills/lm-devops-skill/.env"
PIN_FILE = Path(__file__).resolve().parents[1] / "configs/rancher-pins.json"
SSH = [
    "ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
    "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no", "-o", "ConnectTimeout=8",
    "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
    "linkmore-server",
    "python3 -B /home/linkmore/workspace/rancher-deploy-server/scripts/rancher_rotate_worker.py",
]


def build_request(site, env, env_file, pin_file, check):
    site = site.removeprefix("vpn_")
    env = {"main": "prod", "stage": "test"}.get(env, env)
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", site) or env not in {"dev", "test", "pre", "prod"}:
        raise ValueError("请指定站点标识和环境 dev/test/stage/pre/prod/main")
    prefix = f"{site.upper()}_RANCHER_{env.upper()}_"
    keys = {"URL": "url"}
    if not check:
        keys.update(USERNAME="username", PASSWORD="password")
    selected = {prefix + suffix: field for suffix, field in keys.items()}
    request = {"site": site, "env": env, "check": check}
    with env_file.open(encoding="utf-8-sig") as source:
        for line in source:
            name, separator, value = line.partition("=")
            name = name.strip()
            if not separator or name not in selected:
                continue
            field = selected[name]
            if field in request:
                raise ValueError(f"凭据文件里存在重复字段 {name}")
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
                value = value[1:-1]
            request[field] = value
    for suffix, field in keys.items():
        if not request.get(field):
            raise ValueError(f"凭据文件缺少 {prefix}{suffix}")
    pins = json.loads(pin_file.read_text(encoding="utf-8"))
    if not isinstance(pins, dict):
        raise ValueError("公钥指纹配置格式有误")
    if f"{site}.{env}" in pins:
        request["pin"] = pins[f"{site}.{env}"]
    if "pin" in request and (not isinstance(request["pin"], str)
                             or not re.fullmatch(r"sha256//[A-Za-z0-9+/]{43}=", request["pin"])):
        raise ValueError("公钥指纹配置格式有误")
    return request


def invoke(request):
    proc = subprocess.run(SSH, input=json.dumps(request).encode("ascii"), capture_output=True)
    if proc.returncode:
        if proc.returncode == 255:
            raise RuntimeError("打包机 SSH 连接失败或中断，请检查连接并核对目标状态")
        for line in proc.stderr.decode("utf-8", "replace").splitlines():
            if line.startswith("rotation failed: "):
                raise RuntimeError(line.removeprefix("rotation failed: "))
        raise RuntimeError("打包机上的 token 更新脚本未能返回结果")
    try:
        result = json.loads(proc.stdout)
        site, env = request["site"], request["env"]
        statuses = {"checked"} if request["check"] else {"updated", "unchanged"}
        if (not isinstance(result, dict) or result.get("status") not in statuses
                or result.get("site") != site or result.get("env") != env
                or result.get("file") != f"configs/kubeconfig/{site}.{env}.yml"
                or result.get("container") not in {"docker-default-cli", f"vpn_{site}"}
                or result.get("tls") not in {"pinned", "verified"}):
            raise ValueError
        report = {key: result[key] for key in ("status", "site", "env", "file", "container", "tls")}
        if "renewed_pin" in result:
            if not re.fullmatch(r"sha256//[A-Za-z0-9+/]{43}=", result["renewed_pin"]):
                raise ValueError
            report["renewed_pin"] = result["renewed_pin"]
    except (ValueError, TypeError):
        raise RuntimeError("无法确认打包机执行结果，请核对目标状态") from None
    return report


def remember_pin(path, request, new_pin):
    if request["check"]:
        return False
    key = f"{request['site']}.{request['env']}"
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        pins = json.loads(path.read_text(encoding="utf-8"))
        if pins.get(key) == new_pin:
            return True
        if pins.get(key) != request.get("pin"):
            return False
        pins[key] = new_pin
        descriptor, temporary_name = tempfile.mkstemp(dir=path.parent)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as out:
                out.write((json.dumps(pins, indent=2, sort_keys=True) + "\n").encode("ascii"))
                os.fchmod(out.fileno(), stat.S_IMODE(path.stat().st_mode))
                out.flush()
                os.fsync(out.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        return True
    finally:
        os.close(directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("site", help="配置文件的站点标识，例如 shanshan")
    parser.add_argument("env", help="dev/test/stage/pre/prod/main")
    parser.add_argument("--check", action="store_true", help="仅预检配置、路由和 Rancher 公钥")
    parser.add_argument("--env-file", type=Path, default=ENV_FILE, help="本机保存 Rancher 登录配置的文件")
    args = parser.parse_args()
    try:
        request = build_request(args.site, args.env, args.env_file, PIN_FILE, args.check)
        result = invoke(request)
    except UnicodeError:
        parser.exit(1, "读取配置失败，请检查文件编码\n")
    except (ValueError, RuntimeError, OSError) as error:
        parser.exit(1, f"更新命令失败：{error}\n")
    if new_pin := result.pop("renewed_pin", None):
        result["public_key"] = "verified-by-site-ca"
        if not args.check:
            try:
                saved = remember_pin(PIN_FILE, request, new_pin)
            except (ValueError, OSError, AttributeError):
                saved = False
            result["public_key_cache"] = "updated" if saved else "local-update-pending"
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
