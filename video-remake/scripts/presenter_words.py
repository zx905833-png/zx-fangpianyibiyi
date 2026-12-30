"""在本机对已确认主轨逐词转写。已有同一版逐词实录时直接复用。"""
import argparse
import json
import math
import os
from pathlib import Path
import sys

import video_qc as qc


def check_model(folder):
    # 缺本地 tokenizer 时部分引擎会尝试在线获取，进入引擎前即拦截。
    required = ("model.bin", "config.json", "tokenizer.json")
    missing = [k for k in required if not (folder / k).is_file() or not (folder / k).stat().st_size]
    if missing:
        raise ValueError("请提供完整的本地 faster-whisper 模型目录，缺少 " + "、".join(missing))


def load_tools():
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    try:
        import numpy
        from faster_whisper import WhisperModel
        from opencc import OpenCC
    except (ImportError, OSError) as exc:
        raise RuntimeError("请使用已有 numpy、faster_whisper 和 opencc 的本地 Python 环境。"
                           f"未下载或安装任何依赖。{exc}") from exc
    return numpy, WhisperModel, OpenCC("t2s")


def pcm(video):
    errors = []
    media = qc.probe(video, "主轨", errors)
    if errors:
        raise ValueError(" / ".join(errors))
    if len(media["audio"]) != 1:
        raise ValueError("主轨含多条音轨，请先确定最终混音，避免误转写")
    # 时间原点与 video_qc 一致。按时间戳补齐前导空白或截去首帧前的声音。
    start = float(media["video"].get("start_time", 0))
    filt = f"asetpts=PTS-({start:.9f})/TB,aresample=16000:async=1:first_pts=0"
    data = qc.run(*qc.FFMPEG, "-copyts", "-i", video, "-map", "0:a:0", "-vn",
                  "-af", filt, "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1")
    if not data:
        raise ValueError("主轨没有可解码的声音")
    return data


def span(item):
    a, b = item.start, item.end
    if not (math.isfinite(a) and math.isfinite(b) and 0 <= a <= b):
        raise ValueError("转写时间戳异常，请复查音轨")
    return round(a, 3), round(b, 3)


def transcribe(model, signal, convert):
    segments, _ = model.transcribe(
        signal, language="zh", beam_size=4, word_timestamps=True,
        condition_on_previous_text=False, temperature=0.0, vad_filter=True,
        vad_parameters=dict(min_silence_duration_ms=850, speech_pad_ms=320))
    rows = []
    for seg in segments:
        if not seg.text.strip():
            continue
        words = [[*span(w), convert(w.word)] for w in seg.words or () if w.word.strip()]
        if not words:
            raise ValueError(f"{seg.start:.3f} 秒附近未返回逐词时间戳，请复听")
        rows.append([*span(seg), convert(seg.text), words])
    if not rows:
        raise ValueError("未得到有效逐词实录，请复听音轨或使用已有逐词实录")
    return rows


def build(video, output, folder, device):
    if output.exists() or output.is_symlink():
        raise ValueError("目标文件已存在，请核对版本后复用或指定新路径")
    if not video.is_file():
        raise ValueError("找不到已确认主轨")
    check_model(folder)
    np, engine, converter = load_tools()
    signal = np.frombuffer(pcm(video.resolve()), dtype="<i2").astype(np.float32) / 32768
    model = engine(str(folder.resolve()), device=device, local_files_only=True,
                   compute_type="float16" if device == "cuda" else "int8", cpu_threads=6)
    rows = transcribe(model, signal, converter.convert)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as out:
        json.dump(rows, out, ensure_ascii=False, allow_nan=False)
    print(f"已离线转写 {len(rows)} 段，时间相对主轨首帧。实际读音及位置仍须复听。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("video", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--model", required=True, type=Path, dest="folder",
                        help="本机已缓存的 faster-whisper 模型目录")
    parser.add_argument("--device", choices=("cpu", "cuda"), default="cpu")
    try:
        build(**vars(parser.parse_args()))
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        sys.exit(f"本地转写中止，{exc}")
