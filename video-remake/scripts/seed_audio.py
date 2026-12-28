"""Seed-Audio 1.0 单段配音。默认只预检，提交前须另行取得用户的本次授权。"""

import argparse
import base64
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


def generate(args, record, receipt, target, payload):
    key = (json.loads(args.config.read_text(encoding="utf-8-sig")).get("api_key")
           if args.config else os.environ.get("SEED_AUDIO_API_KEY"))
    if not isinstance(key, str) or not key.strip():
        return dict(record, status="missing_key")
    key = key.strip()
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("text", type=Path, help="已确认单段 UTF-8 文案")
    parser.add_argument("reference", type=Path, help="用户指定的参考音频")
    parser.add_argument("directory", type=Path, help="本段唯一工作目录，恢复时沿用同一目录")
    parser.add_argument("--speed", type=float, default=1.0, help="本地 FFmpeg atempo 倍速，默认 1")
    parser.add_argument("--submit", metavar="FINGERPRINT", help="传入预检指纹后提交一次")
    parser.add_argument("--config", type=Path, help="本地 JSON 配置文件，默认从 SEED_AUDIO_API_KEY 取值")
    try:
        result = run(parser.parse_args())
    except Exception:
        result = {"status": "local_error_check_receipt"}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] in ("preflight", "wav_saved") else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
