"""从原片独立清点每次素材出现，逐项与成片实测记录比对。"""
import argparse
import csv
from pathlib import Path
import sys

import video_qc as qc


FIELDS = "shot_id source_in_ms source_out_ms layer decision note voice_id".split()
REPORT = FIELDS + "actual_source_in_ms actual_source_out_ms output_in_ms output_out_ms result detail sheet".split()
DECISIONS = {"应保留", "原主持段", "确认不留", "仅排原声", "待核实"}


def load(path, duration):
    rows, names = [], set()
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames != FIELDS:
            raise ValueError("原片清点表表头应为 " + ",".join(FIELDS))
        for n, row in enumerate(reader, 2):
            if None in row or None in row.values():
                raise ValueError(f"原片清点表第 {n} 行列数错误")
            row = {k: v.strip() for k, v in row.items()}
            name = row["shot_id"]
            if not name or name in names or not row["layer"]:
                raise ValueError(f"原片清点表第 {n} 行缺编号、缺图层或编号重复")
            names.add(name)
            if row["decision"] not in DECISIONS:
                raise ValueError(f"{name} 的素材取舍无效")
            a, b = row["source_in_ms"], row["source_out_ms"]
            if not a.isdecimal() or not b.isdecimal() or not 0 <= int(a) < int(b) <= duration:
                raise ValueError(f"{name} 的原片时码为空、倒置或越界")
            rows.append(dict(row, source_in_ms=int(a), source_out_ms=int(b)))
    if not rows:
        raise ValueError("原片清点表为空")
    return sorted(rows, key=lambda r: (r["source_in_ms"], r["source_out_ms"]))


def coverage(rows, duration):
    """主画面逐毫秒覆盖全片。小窗、图卡等另计，不能拿来填补主画面缺口。"""
    cursor = 0
    for row in rows:
        if row["layer"] != "主画面":
            continue
        a, b = row["source_in_ms"], row["source_out_ms"]
        if a > cursor:
            yield cursor, a, "原片未清点"
        if a < cursor:
            yield a, min(cursor, b), "主画面重复覆盖，请区分叠层"
        cursor = max(cursor, b)
    if cursor < duration:
        yield cursor, duration, "原片未清点"


def compare(rows, duration, clips, kept):
    actual = {c["shot_id"]: c for c in clips}
    voices = {v["voice_id"]: v for v in kept}
    placed = {}
    report, problems = [], []

    def add(row, result, detail="", clip=None):
        rec = dict(row, result=result, detail=detail)
        if clip:
            rec.update(actual_source_in_ms=clip["source_in_ms"], actual_source_out_ms=clip["source_out_ms"],
                       output_in_ms=clip["output_in_ms"], output_out_ms=clip["output_out_ms"])
        if detail:
            problems.append(f'{row["shot_id"]} 原片 {row["source_in_ms"]}–{row["source_out_ms"]} ms，'
                            f'{result}，{detail}')
        report.append(rec)

    for a, b, error in coverage(rows, duration):
        add(dict(shot_id="清点范围", source_in_ms=a, source_out_ms=b, layer="主画面"), "待核实", error)
    for row in rows:
        name, decision = row["shot_id"], row["decision"]
        clip = actual.pop(name, None)
        a, b = row["source_in_ms"], row["source_out_ms"]
        issues = []
        result = decision
        if decision == "待核实":
            issues.append("尚未决定是否需要保留")
        elif not row["note"]:
            issues.append("缺画面说明或排除依据")
        if decision == "应保留":
            if not clip:
                result = "整段漏用"
                issues.append("未找到该次出现的成片记录")
            else:
                slot = row["layer"], clip["output_in_ms"], clip["output_out_ms"]
                if slot in placed:
                    issues.append(f"与 {placed[slot]} 共用同一层的同一成片位置，需核查是否少放一次")
                placed[slot] = name
                x, y = clip["source_in_ms"], clip["source_out_ms"]
                if (x, y) == (a, b):
                    result = "时段对应"
                elif y <= a or x >= b:
                    result = "取错原片段"
                    issues.append(f"实际取用原片 {x}–{y} ms")
                else:
                    result = "部分漏用" if x > a or y < b else "超出范围"
                    if x > a:
                        issues.append(f"漏开头 {a}–{x} ms")
                    if y < b:
                        issues.append(f"漏结尾 {y}–{b} ms")
                    if x < a or y > b:
                        issues.append("混入计划范围外的原画")
        elif clip:
            issues.append("成片使用了不应直接保留的画面")
        if decision == "仅排原声":
            voice = voices.get(row["voice_id"])
            if not (voice and voice["picture"] == "仅排原声"
                    and int(voice["source_in_ms"]) <= a and int(voice["source_out_ms"]) >= b):
                issues.append("未关联覆盖该段的第三人原声")
        elif row["voice_id"]:
            issues.append("请只在仅排原声段填写 voice_id")
        add(row, result, "、".join(issues), clip)
    for name, clip in actual.items():
        add(dict(shot_id=name, source_in_ms=clip["source_in_ms"], source_out_ms=clip["source_out_ms"]),
            "成片多出", "原片清点表无此出现编号", clip)
    return report, problems


def evidence(dest, streams, output_pts, report):
    """给应留、未决和异常项附两侧首中尾图。原片无对应成片时不编造位置。"""
    shots = []
    for i, row in enumerate(report, 1):
        if row.get("decision") != "应保留" and not row["detail"]:
            continue
        shot = dict(row=i, source=[row["source_in_ms"], row["source_out_ms"]])
        if "output_in_ms" in row:
            shot["output"] = [row["output_in_ms"], row["output_out_ms"]]
        shots.append(shot)
    errors = []
    if shots:
        clocks = {"source": qc.timestamps(streams["source"]), "output": output_pts}
        qc.sheets(streams, clocks, shots, dest / "materials", errors)
        for shot in shots:
            if "sheet" in shot:
                report[shot["row"]-1]["sheet"] = f'materials/{shot["row"]:05d}.png'
    return errors


def windows(source, inventory, output):
    """剪前从独立清点表提取应保留窗口，确保与剪后终检沿用同一编号。"""
    media = qc.probe(source.resolve(strict=True), "原片", [])
    if not media["video"]:
        raise ValueError("原片缺视频轨")
    rows = load(inventory, media["duration_ms"])
    issues = [f"{a}–{b} ms {msg}" for a, b, msg in coverage(rows, media["duration_ms"])]
    for r in rows:
        if r["decision"] == "待核实" or not r["note"] or (r["decision"] == "仅排原声") != bool(r["voice_id"]):
            issues.append(f'{r["shot_id"]} 请核对取舍、说明或原声编号')
    if issues:
        raise ValueError("\n".join(issues))
    selected = [r for r in rows if r["decision"] == "应保留"]
    with output.open("x", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS[:3]+["note"], extrasaction="ignore")
        writer.writeheader()
        writer.writerows(selected)
    print(f"已清点 {len(rows)} 项，需保留 {len(selected)} 次画面。")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("source", "inventory", "output"):
        p.add_argument(key, type=Path)
    try:
        windows(**vars(p.parse_args()))
    except (OSError, ValueError, KeyError, csv.Error) as exc:
        sys.exit(f"原片清点未完成，{exc}")
