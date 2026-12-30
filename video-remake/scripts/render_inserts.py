"""把已确认的干净素材制成静音 ProRes 4444 透明轨，按需合成保留主轨音频的预览。"""
import argparse
import csv
from fractions import Fraction
import json
from pathlib import Path
import subprocess
import sys
import tempfile

import host_review
import video_qc as qc


def check_voices(path, media, clips):
    """第三人原声已排入主轨。这里只核对禁用范围，不修改或重配声音。"""
    if not path:
        return
    seen = set()
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != host_review.VOICE_REVIEW:
            raise ValueError("--voices 需使用含实测成片位置的 voices.csv")
        for row in reader:
            if None in row or None in row.values():
                raise ValueError("原声复核表列数不符")
            key = row["voice_id"].strip()
            if not key or key in seen or row["picture"] not in ("仅排原声", "可保留画面"):
                raise ValueError(f"原声记录 {key} 编号无效或画面取舍未定")
            seen.add(key)
            for side in qc.SIDES:
                if not host_review.valid_voice_span(row, side, host_review.audio_end(media[side])):
                    raise ValueError(f"{key} 原声区间缺失或越界")
            if row["picture"] == "仅排原声":
                for clip in clips:
                    for side in qc.SIDES:
                        a, b = clip[side]
                        if a < int(row[side + "_out_ms"]) and b > int(row[side + "_in_ms"]):
                            raise ValueError(f"{clip['shot_id']} 与 {key} 的{qc.SIDES[side]}仅排原声区间冲突")
    if not seen:
        raise ValueError("原声复核表为空，请先核实")


def frame_rate(item, pts):
    rate = Fraction(item["video"]["avg_frame_rate"])
    if rate > 0 and all(abs(i * 1000 / float(rate) - t) <= 1 for i, t in enumerate(pts)):
        return rate
    return None


def plan(pts, clips, allow_retime):
    cuts = []
    last = 0
    for row in sorted(clips, key=lambda r: r["output"]):
        key = row["shot_id"]
        p, q = qc.frame_span(pts["source"], row["source"])
        left, right = qc.frame_span(pts["output"], row["output"])
        if p == q or left == right:
            raise ValueError(f"{key} 区间内没有实际帧")
        if row["output"][0] < last:
            raise ValueError(f"{key} 与前一段插入位置重叠")
        last = row["output"][1]
        a, b = row["source"]
        c, d = row["output"]
        # 两对独立的毫秒边界四舍五入可相差 1 ms，不据此变速。
        retime = abs((b - a) - (d - c)) > 1
        if retime and not allow_retime:
            raise ValueError(f"{key} 原片与成片区间长度不同，先修正时码或确认变速后传 --allow-retime")
        cuts.append(dict(shot_id=key, src=p, stop=q, start=left, end=right,
                         source_in_ms=a, source_out_ms=b, output_in_ms=c, output_out_ms=d,
                         retime=retime, note=row["note"]))
    return cuts


def clock_args(rate):
    # 所有片段使用同一 MOV 时间基，复用透明样本时按包号重新计时，避免拼接舍入误差。
    return ["-video_track_timescale", str(rate.numerator)]


def render_part(item, pts, source_rate, cut, rate, size, path):
    p, q = cut["src"], cut["stop"]
    count = cut["end"] - cut["start"]
    # 以相邻帧的时间中点作精确输入寻址，避免对 29.97 等帧率截断到前一帧。
    seek = []
    if p:
        target = float(item["video"].get("start_time", 0)) + (pts[p-1] + pts[p]) / 2000
        seek = ["-seek_timestamp", "1", "-ss", f"{target:.6f}"]
    if source_rate:
        spacing = Fraction(count, q - p) / rate if cut["retime"] else 1 / source_rate
        timing = f"settb=expr={spacing},setpts=N"
    else:
        duration = (pts[q] if q < len(pts) else item["duration_ms"]) - pts[p]
        ratio = 1000 * count / float(rate) / duration if cut["retime"] else 1
        timing = f"settb=AVTB,setpts=(PTS-STARTPTS)*{ratio:.14g}"
    width, height = size
    filters = (
        f"trim=end_frame={q-p},tpad=stop_mode=clone:stop=1,{timing},"
        f"fps={rate}:round=up:start_time=0,"
        f"scale='trunc(min({width},{height}*dar)/2)*2':'trunc(min({height},{width}/dar)/2)*2':flags=lanczos,"
        f"setsar=1,format=yuv444p10le,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,format=yuva444p10le"
    )
    qc.run(*qc.FFMPEG, *seek, "-i", item["path"], "-map", f'0:{item["video"]["index"]}',
           "-an", "-vf", filters, "-frames:v", str(count), *encode(rate), path)
    check_length(path, rate, count)


def encode(rate):
    return ["-c:v", "prores_ks", "-profile:v", "4", "-alpha_bits", "8", "-q:v", "10",
            "-threads", "4", "-fps_mode", "passthrough", *clock_args(rate)]


def check_length(path, rate, count):
    stream = json.loads(qc.run("ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                               "stream=avg_frame_rate,nb_frames", "-of", "json", path))["streams"][0]
    if int(stream.get("nb_frames", 0)) != count or Fraction(stream["avg_frame_rate"]) != rate:
        raise ValueError(f"{path.name} 帧数或帧率不符，应为 {count} 帧，{rate} fps")


def mux(work, dest, parts, rate, size):
    copy = ["-c:v", "copy", "-bsf:v", f"setts=ts=N*{rate.denominator}:duration={rate.denominator}",
            *clock_args(rate)]
    longest = max((n for name, n in parts if name is None), default=0)
    if longest:
        blank = work / "blank.mov"
        # 透明帧只编码一次，用流复制构造最长空档。其他空档只截取相应数量的帧。
        color = f"color=black@0:s={size[0]}x{size[1]}:r={rate},format=yuva444p10le"
        qc.run(*qc.FFMPEG, "-f", "lavfi", "-i", color, "-frames:v", "1", *encode(rate), blank)
        qc.run(*qc.FFMPEG, "-stream_loop", str(longest - 1), "-i", blank, *copy, work / "gap.mov")
    lines = []
    for name, length in parts:
        if name:
            lines.append("file " + name)
        else:
            lines.extend(["file gap.mov", f"outpoint {(length - 0.5) / float(rate):.9f}"])
    spec = work / "concat.txt"
    spec.write_text("\n".join(lines) + "\n", encoding="ascii")
    # concat 会将绝对路径中的 # 解释为 URL 片段，列表和分片都从临时目录相对读取。
    proc = subprocess.run([*qc.FFMPEG, "-f", "concat", "-i", spec.name, "-map", "0:v:0",
                           "-an", *copy, dest.resolve()], cwd=work, capture_output=True)
    if proc.returncode or proc.stderr:
        raise ValueError(proc.stderr.decode("utf-8", "replace")[-1200:] or "透明轨封装失败")


def verify_alpha(path, count, cuts):
    alpha = qc.run(*qc.FFMPEG, "-i", path, "-vf", "alphaextract,scale=1:1:flags=area,format=gray",
                   "-fps_mode", "passthrough", "-f", "rawvideo", "-")
    expected = bytearray(count)
    for cut in cuts:
        a, b = cut["start"], cut["end"]
        expected[a:b] = b"\xff" * (b - a)
    if alpha != expected:
        raise ValueError("逐帧透明度或帧数不符，请检查素材边界")


def audio_hash(path):
    return qc.run(*qc.FFMPEG, "-i", path, "-map", "0:a", "-c:a", "copy",
                  "-f", "streamhash", "-hash", "SHA256", "-")


def render(source, base, inserts, dest, preview=False, allow_retime=False, voices=None):
    if dest.exists() or dest.is_symlink():
        raise ValueError("目标已存在，请指定新目录")
    errors = []
    media = {"source": qc.probe(source.resolve(strict=True), "原片", errors if voices else []),
             "output": qc.probe(base.resolve(strict=True), "主轨", errors)}
    video = media["output"]["video"]
    clips = qc.read_shots(inserts, media, errors, inserts=True)
    if errors or not media["source"]["video"]:
        raise ValueError(" / ".join(errors) or "原片无视频轨")
    check_voices(voices, media, clips)
    pts = {side: qc.timestamps(item) for side, item in media.items()}
    source_rate = frame_rate(media["source"], pts["source"])
    rate = frame_rate(media["output"], pts["output"])
    count = len(pts["output"])
    size = video["width"], video["height"]
    if not rate or float(video.get("start_time", 0)) != 0 or any(v % 2 for v in size):
        raise ValueError("请先将确认主轨规范为起点 0、恒定帧率、偶数宽高")
    cuts = plan(pts, clips, allow_retime)
    dest.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as scratch:
        work = Path(scratch)
        stage = work / "out"
        stage.mkdir()
        overlay = stage / "overlay.mov"
        parts, cursor = [], 0
        for i, cut in enumerate(cuts):
            if cut["start"] > cursor:
                parts.append((None, cut["start"] - cursor))
            part = work / f"clip{i:04d}.mov"
            render_part(media["source"], pts["source"], source_rate, cut, rate, size, part)
            parts.append((part.name, cut["end"] - cut["start"]))
            cursor = cut["end"]
        if cursor < count:
            parts.append((None, count - cursor))
        mux(work, overlay, parts, rate, size)
        check_length(overlay, rate, count)
        verify_alpha(overlay, count, cuts)
        if preview:
            out = stage / "preview.mp4"
            filtergraph = f'[0:{video["index"]}][1:v:0]overlay=shortest=1:format=yuv420[out]'
            qc.run(*qc.FFMPEG, "-i", base, "-i", overlay, "-filter_complex", filtergraph,
                   "-map", "[out]", "-map", "0:a", "-c:a", "copy", "-c:v", "libx264", "-crf", "17",
                   "-preset", "veryfast", "-fps_mode", "passthrough", *clock_args(rate), out)
            check_length(out, rate, count)
            if audio_hash(out) != audio_hash(base):
                raise ValueError("预览音频与确认主轨不一致")
        (stage / "cuts.json").write_text(json.dumps(cuts, ensure_ascii=False, indent=2), encoding="utf-8")
        stage.rename(dest)
    print(f"透明轨 {len(cuts)} 段，{count} 帧，{rate} fps。人物、语义及原声仍需复检。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "base", "inserts", "dest"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--preview", action="store_true", help="另合成预览，逐轨复制并核对主轨音频")
    parser.add_argument("--allow-retime", action="store_true", help="允许对已确认时长不同的插入画面变速")
    parser.add_argument("--voices", type=Path, help="有第三人原声时提供含实测成片位置的 voices.csv")
    try:
        render(**vars(parser.parse_args()))
    except (OSError, KeyError, ValueError, csv.Error, ZeroDivisionError) as exc:
        sys.exit(f"插入中止，{exc}")
