"""本地提取、校稿和分段。所有修改都由操作者在校稿副本内明确填写。"""
import argparse
import hashlib
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from zipfile import ZipFile, BadZipFile


def extract_docx(path):
    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with ZipFile(path) as z:
        if z.getinfo("word/document.xml").file_size > 64_000_000:
            raise ValueError("文档正文过大，请先按章节提取并核对。")
        doc = ET.fromstring(z.read("word/document.xml"))
    notes = ["提取范围为正文与表格的段落。另核对页眉页脚、脚注、批注、图片、文本框及分栏顺序。"]
    if any(t.tag in {w+"del", w+"ins", w+"moveFrom", w+"moveTo"} for t in doc.iter()):
        notes.append("含修订，须对照原文确认采用版本，不能将提取结果直接作为定稿。")
    if any(t.tag in {w+"drawing", w+"pict", w+"object", w+"altChunk"} for t in doc.iter()):
        notes.append("有嵌入内容，需另做视觉核对。")
    lines = []
    def visit(node):
        if node.tag in {w+"del", w+"moveFrom", w+"txbxContent", w+"drawing", w+"pict"}:
            return
        if node.tag == w+"p":
            parts = []
            def collect(elem):
                if elem.tag in {w+"del", w+"moveFrom", w+"txbxContent", w+"drawing", w+"pict"}:
                    return
                if elem.tag == w+"t":
                    parts.append(elem.text or "")
                if elem.tag in {w+"tab", w+"br", w+"cr"}:
                    parts.append("\t" if elem.tag == w+"tab" else "\n")
                for sub in elem:
                    collect(sub)
            collect(node)
            lines.extend("".join(parts).splitlines())
            return
        for child in node:
            visit(child)
    visit(doc)
    return lines, notes


def extract(path):
    ext = path.suffix.lower()
    notes = []
    if ext == ".docx":
        lines, notes = extract_docx(path)
    elif ext in {".md", ".txt", ".srt"}:
        content = path.read_text(encoding="utf-8-sig")
        if ext == ".srt":
            lines = []
            for block in re.split(r"\n[ \t]*\n+", content.strip()):
                fields = block.splitlines()
                i = 1 if fields and fields[0].strip().isdigit() else 0
                if len(fields) <= i+1 or "-->" not in fields[i]:
                    raise ValueError("存在不能解析的字幕块，请先核对字幕文件。")
                lines.append("\n".join(fields[i+1:]))
            notes.append("每条字幕单列，保留原 SRT 以核对时码和样式标记。")
        else:
            lines = content.splitlines()
    else:
        raise ValueError("请先将稿件按原顺序核实并转为 UTF-8 TXT。")
    lines = [s for s in lines if s.strip()]
    if not lines:
        raise ValueError("未提取到可核对文字，请检查附件或扫描件。")
    return lines, notes


CHECKS = {
    "数字、金额或单位": r"\d|[一二三四五六七八九十百千万亿两]+(?:元|克|片|天|盒|次|支|斤|岁)|[%％￥¥]",
    "称呼或身份": r"老师|医生|教授|主任|博士|主持人|嘉宾|观众|我是|欢迎收看",
    "链接或联系方式": r"https?://|电话|微信|扫码|二维码|热线|下单",
    "待填或非口播": r"待定|待补|待填|[xX]{2,}|[【】\[\]<>（）()#]|镜头|画外音|字幕|旁白|音效|转场|[:：]",
    "可能需核实的承诺": r"百分之百|保证|根治|绝对|第一|最强|永久|零风险",
}


def prepare(args):
    lines, notes = extract(args.source)
    rows = []
    for i, line in enumerate(lines, 1):
        flags = [name for name, pattern in CHECKS.items() if re.search(pattern, line)]
        rows.append(dict(id=f"P{i:04d}", original=line, flags=flags, final=line,
                         role="", use="待确认", reason=""))
    result = dict(source_sha256=digest(args.source), notes=notes, rows=rows)
    with args.review.open("x", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"已提取 {len(rows)} 段，{sum(bool(r['flags']) for r in rows)} 段有规则提示。所有段落仍须人工核查。")
    for note in notes:
        print(note)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def without_role(text, role):
    """只处理已知说话人标签，保留正文中的称呼和引语。"""
    if not role.strip():
        return text
    name = re.escape(role.strip())
    prefix = rf"^\s*(?:{name}\s*[:：]|(?:【{name}】|\[{name}\])\s*[:：]?)\s*"
    return re.sub(prefix, "", text, count=1)


def lock(args):
    lines, notes = extract(args.source)
    data = json.loads(args.review.read_text(encoding="utf-8-sig"))
    if data.get("source_sha256") != digest(args.source):
        raise ValueError("原件已变，请重新提取核对。")
    rows = data["rows"]
    if len(rows) != len(lines):
        raise ValueError("段落数变化。删除请标记用途并保留原段。")
    jobs = {}
    for n, (row, original) in enumerate(zip(rows, lines), 1):
        key = f"P{n:04d}"
        if row["original"] != original or row["id"] != key:
            raise ValueError(f"{key} 原文或顺序已变，请只改 final、role、use、reason。")
        text, use = row["final"], row["use"]
        if use not in {"配音", "保留原声", "非口播", "删除"}:
            raise ValueError(f"{key} 还未确定用途。")
        if not isinstance(text, str) or (use != "删除" and not text.strip()):
            raise ValueError(f"{key} 缺确认文本。")
        if (text != original or use == "删除") and not row.get("reason", "").strip():
            raise ValueError(f"{key} 需记录用户确认的修改或删除依据。")
        if use in {"配音", "保留原声"} and not row["role"].strip():
            raise ValueError(f"{key} 需明确说话人。")
        if use == "配音":
            if without_role(text, row["role"]) != text:
                raise ValueError(f"{key} 送读文字仍含说话人标签。请核对并将角色名移到 role。")
            jobs[key] = text
    args.out.mkdir(parents=True, exist_ok=False)
    data["notes"] = notes
    (args.out/"locked.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    (args.out/"定稿.txt").write_text("\n".join(r["final"] for r in rows if r["use"] != "删除"), encoding="utf-8")
    speech = args.out/"speech"
    speech.mkdir()
    for key, text in jobs.items():
        (speech/f"{key}.txt").write_text(text, encoding="utf-8", newline="")
    print(f"定稿共 {len(rows)} 个原段，导出 {len(jobs)} 个配音文本。未提交生成。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    for name, handler in [("prepare", prepare), ("lock", lock)]:
        command = commands.add_parser(name)
        command.add_argument("source", type=Path, help="UTF-8 TXT、MD、SRT 或 DOCX")
        command.add_argument("review", type=Path, help="校稿 JSON")
        if name == "lock":
            command.add_argument("out", type=Path, help="新定稿目录")
        command.set_defaults(handler=handler)
    args = parser.parse_args()
    args.handler(args)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, TypeError, KeyError, AttributeError, ET.ParseError, BadZipFile) as exc:
        sys.exit(f"校稿中止，{exc}")
