"""Seed-Audio 1.0 单段或批量配音。默认离线预检，批量最多同时生成 5 段。"""

import argparse
import base64
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import hashlib
import http.client
import io
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import re
import shutil
import subprocess
import sys
from urllib.parse import urlsplit
import uuid
import wave


API = "https://openspeech.bytedance.com/api/v3/tts/create"
MODEL = "seed-audio-1.0"
CONFIG = dict(format="wav", sample_rate=48000, speech_rate=0,
              loudness_rate=0, pitch_rate=0, enable_subtitle=True)
TRUSTED = ("bytedance.com", "volces.com", "volcengine.com")
MAX_WORKERS = 5


def digest(data):
    return hashlib.sha256(data).hexdigest()


def verify_pcm(wav):
    count = wav.getnframes()
    width = wav.getsampwidth()
    samples = wav.readframes(count)
    if not count or not wav.getframerate() or len(samples) != count * wav.getnchannels() * width:
        return "invalid_pcm"
    # 仅拦截整段数字静音，其他异常仍需实际试听。
    if samples.count(128 if width == 1 else 0) == len(samples):
        return "silent_pcm"
    return None


def check_reference(data):
    try:
        with wave.open(io.BytesIO(data), "rb") as wav:
            issue = verify_pcm(wav)
            if issue == "silent_pcm":
                return "silent_reference"
            return "invalid_reference" if issue else None
    except (wave.Error, EOFError):
        if not shutil.which("ffprobe"):
            return "need_pcm_wav_or_ffprobe"
    probe = subprocess.run(["ffprobe", "-v", "error", "-protocol_whitelist", "pipe",
                            "-select_streams", "a:0", "-show_entries", "stream=codec_name",
                            "-of", "csv=p=0", "pipe:0"], input=data, capture_output=True, timeout=30)
    if probe.returncode or not probe.stdout.strip():
        return "invalid_reference"
    return None


def wav_info(path):
    with wave.open(str(path), "rb") as wav:
        count, rate, channels = wav.getnframes(), wav.getframerate(), wav.getnchannels()
        if rate != CONFIG["sample_rate"] or wav.getcomptype() != "NONE" or verify_pcm(wav):
            raise ValueError
    return dict(file=path.name, sha256=digest(path.read_bytes()), frames=count,
                sample_rate=rate, channels=channels, seconds=round(count / rate, 4))


def request(url, payload=None, headers=None):
    # HTTPSConnection 不跟随重定向。下载时另建连接，永不传递 API 头。
    dest = urlsplit(url)
    host = dest.hostname or ""
    if (dest.scheme != "https" or dest.username is not None or dest.port not in (None, 443)
            or not re.fullmatch(r"[a-z0-9.-]+", host)
            or not any(host == h or host.endswith("." + h) for h in TRUSTED)
            or (payload is not None and url != API)):
        raise ValueError
    conn = http.client.HTTPSConnection(host, timeout=300)
    try:
        path = (dest.path or "/") + ("?" + dest.query if dest.query else "")
        conn.request("POST" if payload is not None else "GET", path, payload, headers or {})
        response = conn.getresponse()
        return response.status, response.getheader("X-Tt-Logid") or "", response.read()
    finally:
        conn.close()


def write_receipt(path, record, *, first=False):
    # 首次排他创建，防止两个进程同时提交。崩溃遗留的空回执也会阻止重提。
    target = path if first else path.with_suffix(".tmp")
    with target.open("x", encoding="utf-8") as out:
        json.dump(record, out, ensure_ascii=False, indent=2)
        out.flush()
        os.fsync(out.fileno())
    if not first:
        os.replace(target, path)


def config_pointer():
    """个人目录仅保存配置文件的路径，不复制密钥。"""
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    return home / "video-remake" / "seed-config.path"


def _credential(config=None):
    """固定选用最高优先级来源，遇到缺失或无效配置时不改用其他账号。"""
    source = "none"
    try:
        if config is not None:
            source = "explicit"
        elif "SEED_AUDIO_API_KEY" in os.environ:
            source = "environment"
            key = os.environ["SEED_AUDIO_API_KEY"]
        elif "SEED_AUDIO_CONFIG" in os.environ:
            source = "config_env"
            config = os.environ["SEED_AUDIO_CONFIG"]
        else:
            lines = config_pointer().read_text(encoding="utf-8-sig").splitlines()
            source = "user_pointer"
            if len(lines) != 1 or not Path(lines[0]).is_absolute():
                return "invalid", source, None
            config = lines[0]
        if source != "environment":
            data = json.loads(Path(config).read_text(encoding="utf-8-sig"))
            key = data.get("api_key") if isinstance(data, dict) else None
        if not isinstance(key, str) or not re.fullmatch(r"[!-~]+", key.strip(" ")):
            return "invalid", source, None
        return "configured", source, key.strip(" ")
    except FileNotFoundError:
        return "missing", source, None
    except (OSError, ValueError, TypeError, RuntimeError):
        return "invalid", source if source != "none" else "user_pointer", None


def credential_status(config=None):
    """只验证本地配置，结果不包含文件路径、凭据或远程鉴权结论。"""
    status, source, _ = _credential(config)
    return {"status": status, "source": source}


def generate(args, record, receipt, target, payload):
    status, _, key = _credential(args.config)
    if not key:
        return dict(record, status="missing_key" if status == "missing" else "invalid_key")
    record.update(status="request_started", request_id=str(uuid.uuid4()),
                  started_at=datetime.now(timezone.utc).isoformat())
    write_receipt(receipt, record, first=True)
    status = "outcome_unknown"
    try:
        http_status, log_id, raw = request(API, payload, {
            "X-Api-Key": key, "Content-Type": "application/json",
            "X-Api-Request-Id": record["request_id"]})
        record["http_status"] = http_status
        if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", log_id) and key not in log_id:
            record["log_id"] = log_id
        if 200 <= http_status < 300:
            body = json.loads(raw)
            code = body.get("code", 0)
            if type(code) is not int:
                raise ValueError
            record["provider_code"] = code
            if code not in (0, 20000000):
                status = "provider_error"
            else:
                status = "response_received_download_pending"
                write_receipt(receipt, dict(record, status=status))
                if body.get("audio"):
                    encoded = body["audio"]
                    if encoded.startswith("data:"):
                        encoded = encoded.split(",", 1)[1]
                    data = base64.b64decode(encoded, validate=True)
                else:
                    download_status, _, data = request(body["url"])
                    if download_status != 200:
                        raise ValueError
                status = "local_processing_error"
                original = target if args.speed == 1 else target.with_name("source.wav")
                with original.open("xb") as out:
                    out.write(data)
                if original != target:
                    wav_info(original)
                    subprocess.run(["ffmpeg", "-nostdin", "-n", "-v", "error", "-i",
                                    str(original), "-af", f"atempo={args.speed}",
                                    "-c:a", "pcm_s16le", str(target)],
                                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                record["wav"] = wav_info(target)
                status = "wav_saved"
        elif 400 <= http_status < 500 and http_status != 408:
            status = "provider_error"
    except Exception:
        # 不回显服务端响应、网络异常文本、密钥、音频内容或带签名的下载地址。
        pass
    record.update(status=status, updated_at=datetime.now(timezone.utc).isoformat())
    write_receipt(receipt, record)
    return record


def run(args):
    text = args.text.read_text(encoding="utf-8-sig")
    ref = args.reference.read_bytes()
    if not text.strip() or not ref or not 0.5 <= args.speed <= 100:
        return {"status": "invalid_input"}
    prompt = "使用参考音色，只朗读以下台词。逐字完整，不增删、不改写。\n【台词开始】\n" + text + "\n【台词结束】"
    params = dict(model=MODEL, text_prompt=prompt, audio_config=CONFIG)
    fingerprint = digest(json.dumps(dict(params, reference_sha256=digest(ref),
                                         speed=args.speed, api=API), sort_keys=True).encode())
    record = dict(status="preflight", fingerprint=fingerprint, model=MODEL,
                  chars=len(text), speed=args.speed, review="待听辨复核")
    receipt = args.directory / "receipt.json"
    target = args.directory / "voice.wav"
    if receipt.exists():
        try:
            saved = json.loads(receipt.read_text(encoding="utf-8"))
            if saved.get("fingerprint") != fingerprint:
                return dict(record, status="input_conflict")
            if saved["status"] == "wav_saved":
                if saved["wav"] != wav_info(target):
                    raise ValueError
            return dict(saved, reused=saved["status"] == "wav_saved")
        except Exception:
            return dict(record, status="receipt_or_wav_invalid")
    if any(p.exists() for p in [target, args.directory / "source.wav", receipt.with_suffix(".tmp")]):
        return dict(record, status="existing_files")
    error = check_reference(ref)
    if error:
        return dict(record, status=error)
    if args.speed != 1 and not shutil.which("ffmpeg"):
        return dict(record, status="missing_ffmpeg")
    if args.submit is None:
        return record
    if args.submit != fingerprint:
        return dict(record, status="fingerprint_mismatch")
    args.directory.mkdir(parents=True, exist_ok=True)
    params["references"] = [{"audio_data": base64.b64encode(ref).decode("ascii")}]
    return generate(args, record, receipt, target, json.dumps(params, ensure_ascii=False).encode())


def read_batch(manifest, config):
    """一段一个固定目录，与单段命令共用回执。路径相对于清单所在目录。"""
    root = manifest.resolve().parent
    spec = json.loads(manifest.read_text(encoding="utf-8-sig"))
    if not isinstance(spec, dict) or set(spec) != {"output", "segments"}:
        raise ValueError("清单需要 output 和 segments")
    if not isinstance(spec["segments"], list) or not spec["segments"]:
        raise ValueError("segments 不能为空")

    def local_path(name):
        if not isinstance(name, str) or not name.strip():
            raise ValueError("清单中的路径不能为空")
        return (root / name).resolve()

    output = local_path(spec["output"])
    seen = set()
    jobs = []
    for row in spec["segments"]:
        if (not isinstance(row, dict) or not {"id", "text", "reference"} <= row.keys()
                or row.keys() - {"id", "text", "reference", "speed"}):
            raise ValueError("每段需要 id、text、reference，可选 speed")
        name = row["id"]
        if (not isinstance(name, str) or not re.fullmatch(r"[\w-]{1,80}", name)
                or name.casefold() in seen or Path(name).is_reserved()):
            raise ValueError("段号无效或重复")
        seen.add(name.casefold())
        directory = output / name
        if directory.resolve() != directory or (directory.exists() and not directory.is_dir()):
            raise ValueError("段落目录无效")
        speed = row.get("speed", 1.0)
        if type(speed) not in (int, float) or not 0.5 <= speed <= 100:
            raise ValueError("语速无效")
        jobs.append(argparse.Namespace(text=local_path(row["text"]),
                                       reference=local_path(row["reference"]),
                                       directory=directory, speed=float(speed),
                                       config=config, submit=None))
    return jobs


def run_item(job):
    try:
        result = run(job)
    except Exception:
        # 包括另一进程已抢先创建回执的情况。保留其他在途段的结果。
        result = {"status": "local_error_check_receipt"}
    return dict(result, id=job.directory.name)


def run_batch(manifest, *, workers=MAX_WORKERS, submit=None, config=None):
    if type(workers) is not int or not 1 <= workers <= MAX_WORKERS:
        raise ValueError("并发数必须为 1 到 5")
    jobs = read_batch(manifest, config)
    # 先检查整批，防止后部段落输入错误时前部已产生费用。
    items = [run_item(job) for job in jobs]
    pending = [i for i, item in enumerate(items) if item["status"] == "preflight"]

    def report(status, fingerprint=None):
        return dict(status=status, workers=workers, fingerprint=fingerprint,
                    counts=dict(Counter(item["status"] for item in items)), items=items)

    if any(item["status"] not in ("preflight", "wav_saved") for item in items):
        return report("batch_blocked")
    if not pending:
        return report("wav_saved")

    # 锁定目录、顺序、每段输入、复用范围及并发数。派发时还会再验单段指纹。
    plan = [(str(job.directory), item["fingerprint"], item["status"])
            for job, item in zip(jobs, items)]
    fingerprint = digest(json.dumps([workers, plan]).encode())
    if submit is None:
        return report("preflight", fingerprint)
    if submit != fingerprint:
        return report("fingerprint_mismatch", fingerprint)

    for i in pending:
        jobs[i].submit = items[i]["fingerprint"]
        items[i]["status"] = "not_submitted"

    # 只派发当前能执行的段。遇到限流、超时等异常，停止补位并等在途任务收尾。
    active = {}
    cursor = 0
    stopped = False
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while active or (not stopped and cursor < len(pending)):
            while not stopped and cursor < len(pending) and len(active) < workers:
                i = pending[cursor]
                cursor += 1
                active[pool.submit(run_item, jobs[i])] = i
            done, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in done:
                i = active.pop(future)
                items[i] = future.result()
                if items[i]["status"] != "wav_saved":
                    stopped = True
    return report("batch_incomplete" if stopped else "wav_saved", fingerprint)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("text", nargs="?", type=Path, help="已确认单段 UTF-8 文案")
    parser.add_argument("reference", nargs="?", type=Path, help="用户指定的参考音频")
    parser.add_argument("directory", nargs="?", type=Path, help="本段唯一工作目录，恢复时沿用同一目录")
    parser.add_argument("--speed", type=float, help="本地 FFmpeg atempo 倍速，默认 1")
    parser.add_argument("--batch", type=Path, help="按定稿顺序排列的配音清单 JSON")
    parser.add_argument("--workers", type=int, choices=range(1, MAX_WORKERS + 1),
                        help="批量并发数，默认 5，最多 5")
    parser.add_argument("--submit", metavar="FINGERPRINT", help="传入预检指纹后提交一次")
    parser.add_argument("--config", type=Path, help="本地 JSON 配置文件，优先于环境变量和个人配置指针")
    args = parser.parse_args()
    single = (args.text, args.reference, args.directory)
    if args.batch is not None:
        if any(single) or args.speed is not None:
            parser.error("批量模式请在清单内逐段指定文本、参考音频和语速")
    elif not all(single) or args.workers is not None:
        parser.error("单段模式需要文本、参考音频和目录，--workers 只用于批量模式")
    try:
        if args.batch is not None:
            result = run_batch(args.batch, workers=args.workers or MAX_WORKERS,
                               submit=args.submit, config=args.config)
        else:
            if args.speed is None:
                args.speed = 1.0
            result = run(args)
    except (ValueError, OSError) as exc:
        result = {"status": "invalid_batch" if args.batch else "local_error_check_receipt",
                  "error_type": type(exc).__name__}
    except Exception:
        result = {"status": "local_error_check_receipt"}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] in ("preflight", "wav_saved") else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
