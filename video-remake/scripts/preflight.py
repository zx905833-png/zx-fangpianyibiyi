"""仿片开工检查。只查本地环境和 Seed TLS 连通性，MCP 实测由当前会话完成。"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

if __package__:
    from . import seed_audio
else:
    import seed_audio


def workspace_status(directory):
    try:
        # 只测试指定位置，不覆盖项目数据。
        with tempfile.TemporaryFile(dir=directory) as f:
            f.write(b"ok")
            f.seek(0)
            if f.read() != b"ok":
                return {"status": "io_error"}
        free = shutil.disk_usage(directory).free
        return {"status": "ok" if free else "disk_full", "free_bytes": free}
    except OSError:
        return {"status": "not_writable"}


def tool_status(name):
    binary = shutil.which(name)
    if not binary:
        return {"status": "not_found"}
    try:
        proc = subprocess.run([binary, "-version"], capture_output=True, timeout=10,
                              stdin=subprocess.DEVNULL, check=True)
        parts = proc.stdout.decode("utf-8", "replace").split()
        if len(parts) >= 3 and parts[:2] == [name, "version"]:
            return {"status": "ok", "version": parts[2][:40]}
    except (OSError, subprocess.SubprocessError):
        pass
    return {"status": "launch_error"}


def seed_transport():
    # 仅对生成脚本使用的服务端完成证书校验。不发送 HTTP 请求、凭据、文案或音频。
    endpoint = urlsplit(seed_audio.API)
    if endpoint.scheme != "https" or endpoint.hostname != "openspeech.bytedance.com":
        return {"status": "unexpected_endpoint"}
    try:
        context = ssl.create_default_context()
        with socket.create_connection((endpoint.hostname, 443), timeout=8) as sock:
            with context.wrap_socket(sock, server_hostname=endpoint.hostname) as secured:
                return {"status": "ok", "protocol": secured.version()}
    except socket.gaierror:
        return {"status": "dns_error"}
    except ssl.SSLError:
        return {"status": "tls_error"}
    except TimeoutError:
        return {"status": "timeout"}
    except OSError:
        return {"status": "connect_error"}


def link_seed(path):
    """显式首次设置，只记外部配置路径，绝不替换已有账号。"""
    try:
        path = path.expanduser().resolve(strict=True)
        if len(str(path).splitlines()) != 1 or not path.is_file():
            return "invalid_config"
        if seed_audio.credential_status(path)["status"] != "configured":
            return "invalid_config"
        pointer = seed_audio.config_pointer()
        current = seed_audio.credential_status()
        if current["source"] == "user_pointer" and current["status"] == "configured":
            saved = pointer.read_text(encoding="utf-8-sig").splitlines()[0]
            if Path(saved) == path:
                return "unchanged"
        if current["source"] != "none":
            return "already_configured_or_conflict"
        pointer.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with pointer.open("x", encoding="utf-8") as f:
            f.write(str(path) + "\n")
        if seed_audio.credential_status() == {"status": "configured", "source": "user_pointer"}:
            return "linked"
    except (OSError, ValueError, RuntimeError):
        pass
    return "link_failed"


def inspect(needs, workdir, config=None):
    checks = {"python": {"status": "ok" if sys.version_info >= (3, 10) else "upgrade",
                         "version": sys.version.split()[0]},
              "workspace": workspace_status(workdir)}
    if needs & {"media", "seed", "hifly", "jianying"}:
        for name in ("ffmpeg", "ffprobe"):
            checks[name] = tool_status(name)
    if "seed" in needs:
        checks["seed_config"] = seed_audio.credential_status(config)
        checks["seed_tls"] = seed_transport()
    if "jianying" in needs:
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        roots = {home / "skills", Path(__file__).resolve().parents[2]}
        found = any((root / "jianying-create" / "SKILL.md").is_file() for root in roots)
        checks["jianying_skill"] = {"status": "ok" if found else "not_found"}
    pending = sorted(needs & {"hifly", "jianying"})
    blockers = [name for name, item in checks.items() if item["status"] not in ("ok", "configured")]
    return {"checked_at": datetime.now(timezone.utc).isoformat(),
            "status": "blocked" if blockers else ("host_checks_required" if pending else "local_checks_ok"),
            "checks": checks, "blockers": blockers, "host_checks_required": pending,
            "seed_generation_auth": "untested" if "seed" in needs else "not_required"}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--needs", nargs="+", choices=("review", "media", "seed", "hifly", "jianying"),
                   default=["seed", "hifly", "jianying"], help="默认完整仿片，部分任务只列所需项目")
    p.add_argument("--workdir", type=Path, default=Path.cwd(), help="本次项目已有输出目录")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--config", type=Path, help="仅检查这次指定的 Seed 配置")
    group.add_argument("--link-seed", type=Path, help="首次关联已有本地 JSON 配置，只在个人目录保存路径")
    args = p.parse_args()
    needs = set(args.needs)
    if (args.link_seed or args.config) and "seed" not in needs:
        p.error("指定 Seed 配置时需要同时检查 seed")
    linked = link_seed(args.link_seed) if args.link_seed else None
    result = inspect(needs, args.workdir, args.config)
    if linked:
        result["link_seed"] = linked
        if linked not in ("linked", "unchanged"):
            result["status"] = "blocked"
            result["blockers"].append("link_seed")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(bool(result["blockers"]))


if __name__ == "__main__":
    sys.exit(main())
