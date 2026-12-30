"""生成逐帧复查图，核验原主持人、其他人原声、原片素材遗漏及插入位置。"""
import argparse
import bisect
import csv
import hashlib
import json
from pathlib import Path
import sys
import tempfile

import material_audit
import video_qc as qc


COVER = "section first_frame end_frame start_ms end_ms".split()
REVIEW = COVER + ["visual", "audio", "note"]
CLIP = "shot_id source_in_ms source_out_ms output_in_ms output_out_ms note".split()
PLACEMENT = CLIP + "cue_in_ms cue_out_ms cue_text observed position evidence".split()
VOICE = "voice_id speaker source_in_ms source_out_ms content picture".split()
VOICE_REVIEW = VOICE + "output_in_ms output_out_ms status picture_check evidence".split()
TILE = 12


def digest(path):
    sha = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


def write_csv(path, fields, rows):
    with path.open("x", encoding="utf-8-sig", newline="") as f:
        out = csv.DictWriter(f, fieldnames=fields)
        out.writeheader()
        out.writerows(rows)


def sections(pts, duration, seconds, version):
    if seconds < 1 or duration <= pts[-1]:
        raise ValueError("分段秒数或末帧时长无效")
    start = 0
    rows = []
    while start < len(pts):
        end = bisect.bisect_left(pts, pts[start] + seconds * 1000, lo=start + 1)
        end_ms = pts[end] if end < len(pts) else duration
        rows.append(dict(section=f"{version[:10]}-{len(rows)+1:04d}", first_frame=start,
                         end_frame=end, start_ms=pts[start], end_ms=end_ms))
        start = end
    return rows


def load_clips(path, streams, pts):
    errors = []
    inserts = qc.read_shots(path, streams, errors, inserts=True)
    if errors:
        raise ValueError(" / ".join(errors))
    clips = []
    for item in inserts:
        a, b = qc.frame_span(pts, item["output"])
        if a == b:
            raise ValueError(f'{item["shot_id"]} 在成片中没有对应帧，请按实际帧时码核对')
        clips.append(dict(shot_id=item["shot_id"], note=item["note"],
                          source_in_ms=item["source"][0], source_out_ms=item["source"][1],
                          output_in_ms=item["output"][0], output_out_ms=item["output"][1]))
    return sorted(clips, key=lambda row: row["output_in_ms"])


def audio_end(media):
    # 音轨可能有起始偏移或片尾余音。声段与画面都相对首帧定位。
    start = float(media["video"].get("start_time", 0))
    ends = [round((float(a.get("start_time", start)) - start + float(a["duration"])) * 1000)
            if a.get("duration") else media["duration_ms"] for a in media["audio"]]
    return max(ends)


def valid_voice_span(row, side, limit):
    a, b = (row[f"{side}_{key}_ms"] for key in ("in", "out"))
    return a.isdecimal() and b.isdecimal() and 0 <= int(a) < int(b) <= limit


def load_voices(path, source):
    # 一人一段一编号。多人可同时出声，原画面被换掉也要单独追踪声音。
    limit = audio_end(source)
    voices = {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames != VOICE:
            raise ValueError("原声表头应为 " + ",".join(VOICE))
        for i, row in enumerate(reader, 2):
            if None in row or any(not (v or "").strip() for v in row.values()):
                raise ValueError(f"原声表第 {i} 行缺项或列数错误")
            key = row["voice_id"].strip()
            if key in voices or not valid_voice_span(row, "source", limit):
                raise ValueError(f"原声 {key} 编号重复或原片音轨时码无效")
            if row["picture"] not in {"仅排原声", "可保留画面", "待核实"}:
                raise ValueError(f"原声 {key} 的画面处理方式无效")
            voices[key] = row
    if not voices:
        raise ValueError("未登记任何原声段，确认确无其他人声后才可省略 --voices")
    return list(voices.values())


def make_sheets(dest, media, pts):
    folder = dest / "sheets"
    folder.mkdir()
    # 不按固定帧率重采样，按解码顺序保留每帧。并行解码全片音轨以发现解码错误。
    qc.run(*qc.FFMPEG, "-i", media["path"], "-map", f'0:{media["video"]["index"]}',
           "-vf", "scale=384:384:force_original_aspect_ratio=decrease:force_divisible_by=2,"
           "setsar=1,format=yuvj420p,tile=4x3", "-fps_mode", "passthrough", "-q:v", "3",
           folder / "%06d.jpg", "-map", "0:a", "-f", "null", "-")
    rows = []
    for i in range(0, len(pts), TILE):
        page = folder / f"{i // TILE + 1:06d}.jpg"
        if page.stat().st_size == 0:
            raise ValueError(f"逐帧图为空 {page.name}")
        end = min(len(pts), i + TILE)
        rows.append(dict(sheet="sheets/" + page.name, first_frame=i, end_frame=end,
                         start_ms=pts[i], end_ms=pts[end] if end < len(pts) else media["duration_ms"]))
    if len(list(folder.glob("*.jpg"))) != len(rows):
        raise ValueError("逐帧图数量与实际解码帧数不符")
    write_csv(dest / "sheets.csv", ["sheet", *COVER[1:]], rows)


def prepare(video, dest, seconds, inserts, source, voices=None, inventory=None):
    if dest.exists() or dest.is_symlink():
        raise ValueError("请使用新的终检目录，以保留原记录")
    if source and not (inserts or voices or inventory):
        raise ValueError("--source 需配合 --inventory、--inserts 或 --voices")
    if (voices or inventory) and not source:
        raise ValueError("核对其他人原声或清点素材时请用 --source 指定原片")
    video = video.resolve(strict=True)
    errors = []
    media = qc.probe(video, "成片", errors)
    streams = {"output": media}
    if source:
        streams["source"] = qc.probe(source.resolve(strict=True), "原片", errors)
    if errors:
        raise ValueError(" / ".join(errors))
    version = digest(video)
    pts = qc.timestamps(media)
    duration = media["duration_ms"]
    parts = sections(pts, duration, seconds, version)
    clips = load_clips(inserts, streams, pts) if inserts else []
    kept = load_voices(voices, streams["source"]) if voices else []
    manifest = dict(sha256=version, frames=len(pts), duration_ms=duration,
                    audio_streams=media["audio"], sections=parts, clips=clips,
                    voices=kept, voices_sha256=digest(voices) if voices else None,
                    audio_end_ms=audio_end(media) if voices else None,
                    inserts_sha256=digest(inserts) if inserts else None)
    if inventory:
        total = streams["source"]["duration_ms"]
        original = material_audit.load(inventory, total)
        report, issues = material_audit.compare(original, total, clips, kept)
        manifest.update(inventory_sha256=digest(inventory), source_sha256=digest(source),
                        source_duration_ms=total)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        stage = Path(temp) / "review"
        stage.mkdir()
        if inventory:
            manifest["material_errors"] = material_audit.evidence(stage, streams, pts, report)
            write_csv(stage / "素材去向.csv", material_audit.REPORT, report)
            print(f"原片清点 {len(original)} 项，发现 {len(issues)} 个疑点。请核对素材去向.csv 和两侧截图。")
        make_sheets(stage, media, pts)
        write_csv(stage / "review.csv", REVIEW,
                  (dict(s, visual="待核实", audio="待核实") for s in parts))
        if clips:
            write_csv(stage / "placements.csv", PLACEMENT,
                      (dict(c, position="待核实") for c in clips))
        if kept:
            write_csv(stage / "voices.csv", VOICE_REVIEW,
                      (dict(v, status="待核实", picture_check="待核实") for v in kept))
        (stage / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                             encoding="utf-8")
        stage.rename(dest)
    print(f"待复检 {len(pts)} 帧，{len(parts)} 段，{len(media['audio'])} 条音轨。"
          f"需核实插入素材 {len(clips)} 段，其他人原声 {len(kept)} 段。生成表格和缩略图不代表已检查内容。")


def read_records(path, fields, fixed, expected, problems):
    key = fixed[0]
    actual = {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames != fields:
            raise ValueError(f"{path.name} 表头不符")
        for i, row in enumerate(reader, 2):
            if None in row or None in row.values() or not row[key].strip():
                raise ValueError(f"{path.name} 第 {i} 行格式错误或缺少编号")
            if row[key] in actual:
                problems.append(f"重复编号 {row[key]}")
            actual[row[key]] = row
    for original in expected:
        name = original[key]
        row = actual.pop(name, None)
        if row is None:
            start, end = (("source_in_ms", "source_out_ms") if fixed == VOICE else fixed[3:5])
            problems.append(f"漏检 {name}，{original[start]}–{original[end]} ms")
        elif any(row[k] != str(original[k]) for k in fixed):
            problems.append(f"{name} 基础信息有变，需按实际版本重新核对")
        else:
            yield row
    problems.extend(f"未知编号 {name}" for name in actual)


def check_position(row, duration):
    if any(not row[k].strip() for k in ("cue_text", "observed", "evidence")):
        return "缺实际台词、画面描述或复核依据"
    if not all(row[k].isdecimal() for k in ("cue_in_ms", "cue_out_ms")):
        return "缺对应口播的成片时码"
    left, right = int(row["cue_in_ms"]), int(row["cue_out_ms"])
    if not 0 <= left < right <= duration:
        return "口播时码无效或越界"
    start, end = int(row["output_in_ms"]), int(row["output_out_ms"])
    if row["position"] == "已确认例外" and row["evidence"].startswith("用户确认：") and row["evidence"][5:].strip():
        return None
    if start >= right or end <= left:
        return f"与口播 {left}–{right} ms 完全错位"
    drift = []
    if start < left:
        drift.append(f"提前 {left - start} ms")
    if end > right:
        drift.append(f"拖尾 {end - right} ms")
    if drift:
        return "、".join(drift)
    if row["position"] != "对位":
        return "内容、顺序或位置尚未核实为对位"
    return None


def check_voice_picture(row, clips):
    if row["picture"] == "待核实":
        return "尚未确定画面中是否有原主持人"
    if row["picture"] == "可保留画面":
        return None if row["picture_check"] == "已核画面" else "需检查原主持人是否入画"
    if row["picture_check"] != "已剪除原画":
        return "未确认已剪掉有原主持人的画面，只排第三人原声"
    # 限制原片中被明确标记为含原主持人的区间，不能换个成片位置重新用。
    for clip in clips:
        for side, reason in (("source", "复用了应剪除的原画"), ("output", "在仅排原声段插入了画面")):
            a, b = f"{side}_in_ms", f"{side}_out_ms"
            if int(row[a]) < clip[b] and clip[a] < int(row[b]):
                return f'{clip["shot_id"]} {reason}'
    return None


def check(video, dest, inserts, voices=None, inventory=None, source=None):
    info = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
    if digest(video) != info["sha256"]:
        raise ValueError("成片已变化，请对当前文件重新做全片终检")
    if inserts and digest(inserts) != info["inserts_sha256"]:
        raise ValueError("保留素材表已变化，请重新确认各段位置")
    if voices and digest(voices) != info.get("voices_sha256"):
        raise ValueError("保留原声清单有变，请按本版原声重新复检")
    if inventory or info.get("inventory_sha256"):
        if not inventory or digest(inventory) != info.get("inventory_sha256"):
            raise ValueError("原片清点表缺失或已变化，请按同一版清单核验素材去向")
        if source and digest(source) != info["source_sha256"]:
            raise ValueError("原片已变化，请重新清点素材")
    kept = info.get("voices", [])
    if bool(kept) != bool(info.get("voices_sha256")):
        raise ValueError("原声清单不完整")
    parts, clips = info["sections"], info["clips"]
    if not parts or bool(clips) != bool(info["inserts_sha256"]):
        raise ValueError("终检清单不完整")
    frame = ms = 0
    for part in parts:
        if (part["first_frame"] != frame or part["start_ms"] != ms
                or part["end_frame"] <= frame or part["end_ms"] <= ms):
            raise ValueError("终检区间存在缺口或重叠")
        frame, ms = part["end_frame"], part["end_ms"]
    if (frame, ms) != (info["frames"], info["duration_ms"]):
        raise ValueError("终检未覆盖片尾")
    problems = []
    if inventory:
        total = info["source_duration_ms"]
        original = material_audit.load(inventory, total)
        report, issues = material_audit.compare(original, total, clips, kept)
        problems.extend(issues)
        problems.extend(info["material_errors"])
        required = sum(row["decision"] == "应保留" for row in original)
        matched = sum(r["result"] == "时段对应" for r in report)
        missing = sum(r["result"] == "整段漏用" for r in report)
        partial = sum(r["result"] == "部分漏用" for r in report)
        print(f"应保留 {required} 次，时段对应 {matched} 次，整段漏用 {missing} 次，"
              f"部分漏用 {partial} 次。已按原片独立清单核查，画面内容仍须对照。")
    else:
        print("未提供原片清点表，未检查素材遗漏，不可据此认定完整。")
    for row in read_records(dest / "review.csv", REVIEW, COVER, parts, problems):
        if row["visual"] != "未发现" or row["audio"] != "未发现" or not row["note"].strip():
            problems.append(f'{row["section"]} {row["start_ms"]}–{row["end_ms"]} ms，'
                            f'画面 {row["visual"]}，声音 {row["audio"]}，{row["note"] or "需补依据"}')
    if kept:
        for row in read_records(dest / "voices.csv", VOICE_REVIEW, VOICE, kept, problems):
            label = f'{row["voice_id"]} {row["speaker"]} 原片 {row["source_in_ms"]}–{row["source_out_ms"]} ms'
            if row["status"] != "完整保留" or not row["evidence"].strip():
                problems.append(f"{label}，未核实原声完整保留或缺少实听依据")
            elif not valid_voice_span(row, "output", info["audio_end_ms"]):
                problems.append(f"{label}，成片音轨中的位置缺失或越界")
            else:
                issue = check_voice_picture(row, clips)
                if issue:
                    problems.append(f"{label}，{issue}")
    exceptions = 0
    if clips:
        for row in read_records(dest / "placements.csv", PLACEMENT, CLIP, clips, problems):
            issue = check_position(row, ms)
            if issue:
                problems.append(f'{row["shot_id"]} {row["output_in_ms"]}–{row["output_out_ms"]} ms，{issue}')
            elif row["position"] == "已确认例外":
                exceptions += 1
    if problems:
        print("\n".join(problems))
        raise ValueError(f"终检未通过，尚有 {len(problems)} 个问题")
    print(f"原主持人复检记录完整，共 {len(parts)} 段，{frame} 帧。")
    if kept:
        audio_only = sum(v["picture"] == "仅排原声" for v in kept)
        print(f"其他人原声保留记录完整，共 {len(kept)} 段，其中仅排原声 {audio_only} 段。")
    else:
        print("未提供保留原声表，未核验其他人的声音。")
    if clips:
        print(f"素材位置记录 {len(clips)} 条，含已确认例外 {exceptions} 条。")
    else:
        print("未提供保留素材表，未核验插入位置。")
    print("仅校验记录和时码，人物、声音和语义以实际看听结果为准。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    for action in (prepare, check):
        sub = commands.add_parser(action.__name__)
        sub.set_defaults(action=action)
        sub.add_argument("video", type=Path)
        sub.add_argument("dest", type=Path)
        sub.add_argument("--inserts", type=Path, help="按成片实测的保留素材 CSV")
        sub.add_argument("--voices", type=Path, help="原片中须保留的其他人原声 CSV，与画面清单独立")
        sub.add_argument("--inventory", type=Path, help="剪前独立登记的全片素材清点表")
        sub.add_argument("--source", type=Path, help="原片，用于核对素材范围与视频版本")
        if action == prepare:
            sub.add_argument("--seconds", type=int, default=30)
    args = vars(parser.parse_args())
    try:
        args.pop("action")(**args)
    except (OSError, ValueError, KeyError, TypeError, csv.Error) as exc:
        sys.exit(f"检查中止，{exc}")
