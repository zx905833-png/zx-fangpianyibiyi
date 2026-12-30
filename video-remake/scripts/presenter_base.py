"""按已确认的口播 CSV 顺序拼接恒定帧率主轨，逐段记录帧和采样位置。"""
import argparse
import csv
from fractions import Fraction
import json
import math
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory


RATE = 48000


def run(*cmd):
    result = subprocess.run(cmd, capture_output=True)
    if result.returncode or result.stderr:
        raise ValueError(result.stderr.decode("utf-8", "replace")[-1200:] or f"{cmd[0]} 执行失败")
    return result.stdout


def probe(path):
    streams = json.loads(run("ffprobe", "-v", "error", "-of", "json", "-show_streams", path))["streams"]
    videos = [s for s in streams if s["codec_type"] == "video" and not s["disposition"]["attached_pic"]]
    audio = [s for s in streams if s["codec_type"] == "audio"]
    if len(videos) != 1 or len(audio) != 1 or audio[0]["channels"] not in (1, 2):
        raise ValueError(f"{path.name} 需要一条视频轨和一条已确认的单声道或双声道混音轨")
    v, a = videos[0], audio[0]
    if v.get("start_pts") != 0 or a.get("start_pts") != 0:
        raise ValueError(f"{path.name} 音视频起点需均为 0，先核对原始偏移")
    if v.get("sample_aspect_ratio", "1:1") not in ("1:1", "N/A"):
        raise ValueError(f"{path.name} 需先转换为方形像素")
    try:
        fps = Fraction(v["avg_frame_rate"])
        frames = int(v["nb_frames"])
        video_time = int(v["duration_ts"]) * Fraction(v["time_base"])
        audio_time = int(a["duration_ts"]) * Fraction(a["time_base"])
        audio_samples = audio_time * int(a["sample_rate"])
        if (fps <= 0 or frames <= 0 or fps != Fraction(v["r_frame_rate"])
                or frames != fps * video_time or audio_samples <= 0 or audio_samples.denominator != 1):
            raise ValueError
    except (KeyError, ValueError, ZeroDivisionError) as exc:
        raise ValueError(f"{path.name} 帧率不恒定，或帧数、音频采样时长无法精确核实") from exc
    return v, a, fps, frames, audio_time


def plan(sheet, fps):
    records, ids, files = [], set(), set()
    start = 0
    with sheet.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        if next(reader, None) != ["id", "path"]:
            raise ValueError("清单表头必须为 id,path")
        for i, row in enumerate(reader, 2):
            if len(row) != 2 or not all(x.strip() for x in row):
                raise ValueError(f"清单第 {i} 行需要编号和文件路径")
            key, name = (x.strip() for x in row)
            path = (sheet.parent / name).resolve(strict=True)
            if not path.is_file() or key in ids or path in files:
                raise ValueError(f"第 {i} 行不是文件，或编号、文件重复，请先核实")
            ids.add(key)
            files.add(path)
            v, a, source_fps, frames, audio_time = probe(path)
            end = start + math.ceil(frames * fps / source_fps)
            # 用累计边界作差，避免分数帧率下逐段四舍五入的误差叠加。
            first = round(start * RATE / fps)
            samples = round(end * RATE / fps) - first
            if round(audio_time * RATE) > samples:
                raise ValueError(f"{key} 原声超出该段画面，需先确认尾音处理，未截断")
            records.append(dict(id=key, file=str(path), in_frames=frames, out_frames=end-start,
                                start=start, end=end, samples=samples, start_sample=first,
                                fps=f"{fps.numerator}/{fps.denominator}",
                                source_fps=f"{source_fps.numerator}/{source_fps.denominator}",
                                source_audio_s=float(audio_time), source_samples=int(audio_time*int(a["sample_rate"])),
                                video_stream=v["index"], audio_stream=a["index"], channels=a["channels"]))
            start = end
    if not records:
        raise ValueError("口播清单为空")
    return records


def render(records, fps, width, height, dest):
    inputs, filters = [], []
    layout = "stereo" if any(s["channels"] == 2 for s in records) else "mono"
    for i, row in enumerate(records):
        inputs += ["-threads", "2", "-i", row["file"]]
        frames, samples = row["out_frames"], row["samples"]
        filters.append(f"[{i}:{row['video_stream']}]setpts=PTS-STARTPTS,"
                       f"scale={width}:{height}:flags=lanczos:force_original_aspect_ratio=decrease:"
                       f"force_divisible_by=2,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
                       f"format=yuv420p,fps={fps}:round=near:eof_action=pass,"
                       f"tpad=stop_mode=clone:stop=1,trim=end_frame={frames},setpts=N[v{i}]")
        # 按音轨声明的有效采样数去掉编码尾部填充，重采样后只在尾部补齐静音。
        filters.append(f"[{i}:{row['audio_stream']}]atrim=end_sample={row['source_samples']},"
                       f"asetpts=PTS-STARTPTS,aresample={RATE},aformat=channel_layouts={layout},"
                       f"apad=whole_len={samples},atrim=end_sample={samples},asetpts=N/SR/TB[a{i}]")
    n = len(records)
    filters.append("".join(f"[v{i}]" for i in range(n)) +
                   f"concat=n={n}:v=1:a=0,settb=expr={1/fps},setpts=N[vout]")
    filters.append("".join(f"[a{i}]" for i in range(n)) +
                   f"concat=n={n}:v=0:a=1,asettb=expr=1/{RATE},asetpts=N[aout]")
    script, movie = dest / "filter.txt", dest / "base.mp4"
    script.write_text(";\n".join(filters), encoding="ascii")
    run("ffmpeg", "-nostdin", "-v", "error", "-xerror", "-n", *inputs, "-filter_complex_threads", "4",
        "-/filter_complex", script, "-map", "[vout]", "-map", "[aout]", "-fps_mode", "cfr", "-r", str(fps),
        "-c:v", "libx264", "-preset", "fast", "-crf", "17", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-ar", str(RATE), "-movflags", "+faststart",
        "-video_track_timescale", str(math.lcm(1000, fps.numerator)), "-movie_timescale", str(RATE), movie)
    v, a, got_fps, frames, duration = probe(movie)
    if ((v["width"], v["height"], got_fps, frames) != (width, height, fps, records[-1]["end"])
            or int(a["sample_rate"]) != RATE or duration * RATE != sum(r["samples"] for r in records)):
        raise ValueError("主轨画幅、帧率、帧数或音轨采样数与计划不一致")


def build(sheet, dest, fps, size, plan_only=False):
    if dest.exists() or dest.is_symlink():
        raise ValueError("输出目录已存在，请使用新目录")
    if not 0 < fps <= 240 or not re.fullmatch(r"[0-9]+x[0-9]+", size):
        raise ValueError("帧率需大于 0 且不超过 240，尺寸格式为 1280x720")
    width, height = map(int, size.split("x"))
    if any(d <= 0 or d % 2 for d in (width, height)):
        raise ValueError("宽和高需为正偶数")
    records = plan(sheet.resolve(strict=True), fps)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=dest.parent) as tmp:
        stage = Path(tmp) / "track"
        stage.mkdir()
        (stage / "sources.json").write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
        if not plan_only:
            render(records, fps, width, height, stage)
        stage.rename(dest)
    print(f"{'仅计划' if plan_only else '主轨技术核验通过'}，{len(records)} 段，共 {records[-1]['end']} 帧，"
          f"{sum(r['samples'] for r in records)} 个采样。内容和接缝需另行核实。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sheet", type=Path, help="UTF-8 清单 id,path，按行拼接，路径相对清单目录")
    parser.add_argument("dest", type=Path, help="新的输出目录")
    parser.add_argument("--fps", type=Fraction, default=Fraction(30), help="目标帧率，如 30 或 30000/1001")
    parser.add_argument("--size", default="1280x720", help="保持画面比例，必要时补黑边")
    parser.add_argument("--plan-only", action="store_true", help="只核实输入并输出 sources.json")
    try:
        build(**vars(parser.parse_args()))
    except (OSError, ValueError, KeyError, csv.Error, ZeroDivisionError) as exc:
        sys.exit(f"主轨生成中止，{exc}")
