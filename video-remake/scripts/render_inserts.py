"""生成可在剪映普通视频轨逐段摆放的独立无声 MP4 和排位表，按需预览。"""
import argparse
import csv
from fractions import Fraction
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile

import host_review
import video_qc as qc


def voice_limits(path, media):
    """读取原片和主轨上只能保留第三人原声的时段。"""
    if not path:
        return {}
    seen, limits = set(), {}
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
                limits[key] = {side: (int(row[side+"_in_ms"]), int(row[side+"_out_ms"])) for side in qc.SIDES}
    if not seen:
        raise ValueError("原声复核表为空，请先核实")
    return limits


def check_voices(limits, clips):
    for key, spans in limits.items():
        for clip in clips:
            for side in qc.SIDES:
                a, b = clip[side]
                if a < spans[side][1] and b > spans[side][0]:
                    raise ValueError(f"{clip['shot_id']} 与 {key} 的{qc.SIDES[side]}仅排原声区间冲突")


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


TRACK_FIELDS = "shot_id file start_frame end_frame output_in_ms output_out_ms source_in_ms source_out_ms note".split()


def clock_args(rate):
    return ["-video_track_timescale", str(math.lcm(1000, rate.numerator))]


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
        f"setsar=1,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,format=yuv420p"
    )
    qc.run(*qc.FFMPEG, *seek, "-i", item["path"], "-map", f'0:{item["video"]["index"]}',
           "-an", "-vf", filters, "-frames:v", str(count), *encode(rate), path)
    check_length(path, rate, count)


def encode(rate):
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-pix_fmt", "yuv420p",
            "-threads", "4", "-fps_mode", "passthrough", "-movflags", "+faststart", *clock_args(rate)]


def check_length(path, rate, count):
    stream = json.loads(qc.run("ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                               "stream=avg_frame_rate,nb_frames", "-of", "json", path))["streams"][0]
    if int(stream.get("nb_frames", 0)) != count or Fraction(stream["avg_frame_rate"]) != rate:
        raise ValueError(f"{path.name} 帧数或帧率不符，应为 {count} 帧，{rate} fps")


def write_track(stage, cuts):
    with (stage / "track.csv").open("x", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=TRACK_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for cut in cuts:
            writer.writerow(dict(cut, start_frame=cut["start"], end_frame=cut["end"]))
    (stage / "cuts.json").write_text(json.dumps(cuts, ensure_ascii=False, indent=2), encoding="utf-8")


def make_preview(base, video, stage, rate, cuts, count):
    # 每个片段独立对准主轨的帧号。空档始终读取主轨，不生成占位素材。
    clock = f"{rate.denominator}/{rate.numerator}"
    inputs = ["-i", str(base.resolve())]
    graph = [f'[0:{video["index"]}]settb=expr={clock},setpts=N[v0]']
    for i, cut in enumerate(cuts, 1):
        a, b = cut["start"], cut["end"]
        inputs.extend(["-threads", "1", "-i", cut["file"]])
        graph.extend([f"[{i}:v:0]settb=expr={clock},setpts=N+{a}[p{i}]",
                      f"[v{i-1}][p{i}]overlay=eof_action=pass:repeatlast=0:"
                      f"enable='between(n,{a},{b-1})'[v{i}]"])
    spec = stage.parent / "preview.txt"
    spec.write_text(";\n".join(graph), encoding="ascii")
    out = stage / "preview.mp4"
    proc = subprocess.run([*qc.FFMPEG, *inputs, "-filter_complex_threads", "1",
                           "-/filter_complex", str(spec.resolve()), "-map", f"[v{len(cuts)}]",
                           "-map", "0:a", "-c:a", "copy", *encode(rate), out.name],
                          cwd=stage, capture_output=True)
    if proc.returncode or proc.stderr:
        raise ValueError(proc.stderr.decode("utf-8", "replace")[-1200:] or "合成预览失败")
    check_length(out, rate, count)
    if audio_hash(out) != audio_hash(base):
        raise ValueError("预览音频与确认主轨不一致")


def audio_hash(path):
    return qc.run(*qc.FFMPEG, "-i", path, "-map", "0:a", "-c:a", "copy",
                  "-f", "streamhash", "-hash", "SHA256", "-")


def load_media(source, base, voices):
    errors = []
    media = {"source": qc.probe(source.resolve(strict=True), "原片", errors if voices else []),
             "output": qc.probe(base.resolve(strict=True), "主轨", errors)}
    video = media["output"]["video"]
    if errors or not media["source"]["video"]:
        raise ValueError(" / ".join(errors) or "原片无视频轨")
    pts = {side: qc.timestamps(item) for side, item in media.items()}
    source_rate = frame_rate(media["source"], pts["source"])
    rate = frame_rate(media["output"], pts["output"])
    size = video["width"], video["height"]
    if not rate or float(video.get("start_time", 0)) != 0 or any(v % 2 for v in size):
        raise ValueError("请先将确认主轨规范为起点 0、恒定帧率、偶数宽高")
    return media, pts, source_rate, rate, size


def save_clips(stage, context, cuts):
    media, pts, source_rate, rate, size = context
    (stage / "clips").mkdir()
    for i, cut in enumerate(cuts, 1):
        cut["file"] = f"clips/{i:04d}.mp4"
        render_part(media["source"], pts["source"], source_rate, cut, rate, size, stage / cut["file"])
    write_track(stage, cuts)


def render(source, base, inserts, dest, preview=False, allow_retime=False, voices=None):
    if dest.exists() or dest.is_symlink():
        raise ValueError("目标已存在，请指定新目录")
    context = load_media(source, base, voices)
    media, pts, _, rate, _ = context
    errors = []
    clips = qc.read_shots(inserts, media, errors, inserts=True)
    if errors:
        raise ValueError(" / ".join(errors))
    check_voices(voice_limits(voices, media), clips)
    cuts = plan(pts, clips, allow_retime)
    count = len(pts["output"])
    dest.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as scratch:
        work = Path(scratch)
        stage = work / "out"
        stage.mkdir()
        save_clips(stage, context, cuts)
        if preview:
            make_preview(base, media["output"]["video"], stage, rate, cuts, count)
        stage.rename(dest)
    print(f"已生成 {len(cuts)} 个普通视频片段及 track.csv，主轨 {count} 帧，{rate} fps。"
          "需在剪映按起止帧放置并复查。")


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
