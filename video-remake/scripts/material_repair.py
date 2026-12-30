"""从原片补出遗漏片段和残段替换件。仅生成普通 MP4 与剪映排位，不覆盖原工程。"""
import argparse
import csv
from pathlib import Path
import sys
import tempfile

import host_review
import material_audit
import render_inserts as track
import video_qc as qc


OPERATIONS = "shot_id layer action output_in_ms output_out_ms previous_in_ms previous_out_ms detail".split()


def read_clips(path, media):
    errors = []
    rows = qc.read_shots(path, media, errors, inserts=True, allow_empty=True)
    if errors:
        raise ValueError(" / ".join(errors))
    return {r["shot_id"]: r for r in rows}


def overlap(a, b):
    return a[0] < b[1] and b[0] < a[1]


def choose(row, target, prior, used, planned, layers, limits, pts, retime):
    key = row["shot_id"]
    if not row["note"] or row["decision"] != "应保留":
        raise ValueError("未确认应保留或缺少画面依据")
    if not target:
        raise ValueError("缺少已确认的台词位置，请先对齐")
    if target["source"] != [row["source_in_ms"], row["source_out_ms"]]:
        raise ValueError("原片取舍与插入清单不一致")
    if prior:
        a, b = prior["source"]
        c, d = target["source"]
        if [a, b] == [c, d]:
            if prior["output"] == target["output"]:
                return None
            raise ValueError("素材已存在但位置有变化，请核实位置，不重复插入")
        if not c <= a < b <= d or not overlap(prior["output"], target["output"]):
            raise ValueError("素材来源或落点不符，无法安全替换原段")
    for group in (used, planned):
        for other, clip in group.items():
            if other != key and overlap(target["output"], clip["output"]):
                if other not in layers or layers[other] == row["layer"]:
                    raise ValueError(f"与 {other} 的成片区间冲突，不能覆盖或挤动其他素材")
    track.check_voices(limits, [target])
    return track.plan(pts, [target], retime)[0]


def repair(source, base, inventory, confirmed, actual, dest, voices=None, allow_retime=False):
    if dest.exists() or dest.is_symlink():
        raise ValueError("输出目录已存在，保留已有补回记录")
    context = track.load_media(source, base, voices)
    media = context[0]
    duration = media["source"]["duration_ms"]
    rows = material_audit.load(inventory, duration)
    layers = {r["shot_id"]: r["layer"] for r in rows}
    planned, used = read_clips(confirmed, media), read_clips(actual, media)
    limits = track.voice_limits(voices, media)
    revised, operations, changes = used.copy(), [], []
    blocked = set()
    protected, unknown_voice = [], set()
    for r in rows:
        if r["decision"] == "仅排原声":
            protected.append([r["source_in_ms"], r["source_out_ms"]])
            span = limits.get(r["voice_id"], {}).get("source")
            if not span or not span[0] <= r["source_in_ms"] < r["source_out_ms"] <= span[1]:
                unknown_voice.add(r["shot_id"])

    def log(key, action, detail):
        if action == "待核实":
            blocked.add(key)
        a, b = planned.get(key, {}).get("output", ("", ""))
        last, end = used.get(key, {}).get("output", ("", ""))
        operations.append(dict(shot_id=key, layer=layers.get(key, ""), action=action, detail=detail,
                               output_in_ms=a, output_out_ms=b, previous_in_ms=last, previous_out_ms=end))

    coverage = list(material_audit.coverage(rows, duration))
    for a, b, reason in coverage:
        log(f"原片{a}–{b}ms", "待核实", reason)
    for key in sorted((used.keys() | planned.keys()) - layers.keys()):
        log(key, "待核实", "未在原片清点表登记，不自动增删")
    for r in rows:
        key, decision = r["shot_id"], r["decision"]
        if decision != "应保留":
            if decision == "待核实" or not r["note"] or key in planned or key in used:
                log(key, "待核实", f"原片取舍为{decision}，请核实范围和已有画面")
            elif key in unknown_voice:
                log(key, "待核实", "缺少第三人原声表或关联编号")
            continue
        try:
            target, prior = planned.get(key), used.get(key)
            if unknown_voice:
                raise ValueError("需先核实第三人原声在主轨的位置")
            if target and any(overlap(target["source"], span) for span in protected):
                raise ValueError("原片含仅排原声画面，不得补入")
            if target and any(overlap(target["source"], (a, b)) for a, b, _ in coverage):
                raise ValueError("取用范围有未清点或重叠区间")
            change = choose(r, target, prior, used, planned, layers, limits, context[1], allow_retime)
        except ValueError as exc:
            log(key, "待核实", str(exc))
            continue
        if change is None:
            continue
        changes.append(change)
        revised[key] = target
        log(key, "替换残段" if prior else "补入",
            "同编号原位替换，移除残段，禁止叠放或联动音轨" if prior else "按确认入点补到对应视频轨，保持主轨不动")

    dest.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        stage = Path(temp) / "patch"
        stage.mkdir()
        track.save_clips(stage, context, sorted(changes, key=lambda c: c["start"]))
        host_review.write_csv(stage/"补回操作.csv", OPERATIONS, operations)
        with (stage/"修后排位.csv").open("x", encoding="utf-8-sig", newline="") as out:
            writer = csv.writer(out)
            writer.writerow(qc.FIELDS)
            for clip in sorted(revised.values(), key=lambda c: c["output"]):
                writer.writerow([clip["shot_id"], *clip["source"], *clip["output"], "保留", clip["note"]])
        stage.rename(dest)
    print(f"生成补回视频 {len(changes)} 段，待核实 {len(blocked)} 项。"
          "请按补回操作在剪映工作副本落轨，再从实际成片重新核验。")
    return int(bool(blocked))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "base", "inventory", "confirmed", "actual", "dest"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--voices", type=Path, help="含原片与主轨实测位置的原声表")
    parser.add_argument("--allow-retime", action="store_true", help="允许已获确认的非等长画面变速")
    try:
        sys.exit(repair(**vars(parser.parse_args())))
    except (OSError, ValueError, KeyError, csv.Error, ZeroDivisionError) as exc:
        sys.exit(f"补回中止，{exc}")
