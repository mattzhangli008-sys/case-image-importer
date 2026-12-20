"""Compare labels on fixed synthetic inputs. No patient files, database or writes."""
import argparse
import csv
from copy import deepcopy
from pathlib import Path
import re
from collections import Counter
import json

from app.ai import LLMClient, LLMError
from app.config import Settings
from app.crf import build_snapshot, field_index, plain_value
from app.pipeline import Pipeline
from app.reports import reconcile_candidates
from app.row_mapping import assess_report

# (form, original label, revised label, type, expected value)
CASES = [
    ("术前病理检查\n病理号：X012\n内镜复查\n病理号：Y034", [
        ("术前病理检查", "病理号", "术前病理号", "string", "X012"),
        ("内镜复查", "病理号", "本次内镜复查的病理号", "string", "Y034"),
        ("术后评估", "病理号", "术后评估的病理号", "string", None),
    ]),
    ("实验室检查\n血小板计数：180\n白细胞计数：6.2", [
        ("实验室检查", "PLT", "血小板计数（PLT）", "number", 180),
        ("实验室检查", "WBC", "白细胞计数（WBC）", "number", 6.2),
    ]),
    ("本次住院\n入院日期：2025-01-02\n出院日期：2025-01-07", [
        ("患者住院记录", "入院日期", "本次住院的入院日期", "date", "2025-01-02"),
        ("患者住院记录", "出院日期", "本次住院的出院日期", "date", "2025-01-07"),
        ("患者住院记录", "住院天数", "本次住院天数", "number", None),
    ]),
]


def sample(text, specs, revised):
    forms, expected = {}, {}
    for i, (form, old, new, kind, value) in enumerate(specs):
        code = f"f{i}"
        fields = forms.setdefault(form, [])
        fields.append(dict(code=code, name=new if revised else old, data_type=kind))
        if value is not None:
            expected[code] = value
    nodes = [dict(code=f"g{i}", name=form, properties=fields)
             for i, (form, fields) in enumerate(forms.items())]
    snap = build_snapshot(dict(code="demo", version_number="1"), {}, nodes, [])
    pipeline = Pipeline(None, None, None, None, None, None)
    group = dict(id="document", pages=[1], title="示例", uncertain=False)
    units = [dict(report=group, fields=pipeline.compact_field_catalog(snap))]
    inputs = pipeline.suggest_inputs(units, [dict(page=1, text=text)], {}, snap)
    return pipeline, snap, inputs, expected


def dictionary_cases(book_path, changes_path):
    """Synthetic positives and distractors on the original field dictionary only."""
    book = json.loads(book_path.read_text(encoding="utf-8"))[0]
    with changes_path.open(encoding="utf-8-sig") as f:
        changes = list(csv.reader(f))[1:]
    names = {row[2]: (row[3], row[4]) for row in changes}
    if len(names) != len(changes):
        raise ValueError("改名对照含重复标识符")
    forms, dictionaries, targets = make_nodes(book, names)
    snapshots = []
    for revised in (False, True):
        nodes = deepcopy(forms)
        for node in nodes:
            for child in node["properties"]:
                if child["code"] in names:
                    child["name"] = names[child["code"]][revised]
        snapshots.append(build_snapshot(dict(code="demo", version_number="1"), {}, nodes, dictionaries))
    pipeline = Pipeline(None, None, None, None, None, None)
    old, new = [pipeline.compact_field_catalog(snap) for snap in snapshots]
    if (old.keys() != new.keys() or {k for k in old if old[k] != new[k]} != set(names)
            or any({**old[k], "label": new[k]["label"]} != new[k] for k in old)):
        raise ValueError("字段目录存在名称以外的变动")
    cases = []
    for form in forms:
        ids = targets.get(form["code"], [])
        if not ids:
            continue
        expected, quotes = {}, {}
        for i, fid in enumerate(ids, 1):
            meta = old[fid]
            kind = meta["data_type"]
            if kind == "enum":
                option = meta["options"][0]
                value, raw = option["key"], option["label"]
            else:
                value = {"number": 10+i, "string": f"TEST-{i}", "date": f"2025-01-{i:02}"}[kind]
                raw = str(value)
            expected[fid] = value
            quotes[fid] = meta["label"] + "：" + raw
        text = "\n".join([form["name"], *quotes.values()])
        group = dict(id="document", pages=[1], title="示例", uncertain=False)
        pair = []
        for snap, catalog in zip(snapshots, (old, new)):
            units = [dict(report=group, fields=catalog)]
            inputs = pipeline.suggest_inputs(units, [dict(page=1, text=text)], {}, snap)
            pair.append((pipeline, snap, inputs, expected, quotes))
        cases.append(pair)
    return cases, dict(sheets=len(book), fields=len(old), renamed=len(names))


def make_nodes(book, names):
    forms, dictionaries, targets = [], [], {}
    for sheet in book:
        values = sheet["values"]
        if not values[2:]:
            continue
        form = values[1]
        children = []
        for row in values[2:]:
            code = row[2]
            if not code:
                continue
            kind = {"字符型":"string", "数值型":"number", "日期型":"date", "枚举型":"enum"}[row[4]]
            show = {"图片":"img", "单选框":"radio", "复选框":"checkbox", "日期选择器":"date",
                    "下拉单选框":"select", "下拉复选框":"checkbox"}.get(row[6], "input")
            if kind == "enum":
                options = [dict(key=str(i), value=x.strip()) for i, x in
                           enumerate(re.split("[;；]", row[7] or "")) if x.strip()]
                dictionaries.append(dict(dict_code=code, items=options))
            children.append(dict(code=code, name=row[3], unit=row[9], data_type=kind, show_type=show))
            if code in names:
                if names[code][0] != row[3]:
                    raise ValueError("原名称与标识符不匹配")
                targets.setdefault(form[2], []).append(code)
        forms.append(dict(code=form[2], name=sheet["name"], properties=children,
                          data_type="array" if form[6] != "组平铺" else "",
                          show_type={"组行自增":"row", "组列自增":"coll", "组平铺":"group"}[form[6]]))
    return forms, dictionaries, targets


def score(output, pipeline, snap, inputs, expected):
    fields = field_index(snap)
    proposal = pipeline.enrich_candidate_forms(output, fields)
    pages = {1: inputs["ocr"]["pages"][0]["text"]}
    items = assess_report(fields, {}, proposal, .75, pages, inputs["report"], {})
    reconcile_candidates(fields, items)
    result = {"expected": len(expected), "proposed": len(items)}
    for key, rows in [("raw", items), ("auto", [x for x in items if x["disposition"] == "auto"])]:
        hits = {x["field_id"] for x in rows if x["field_id"] in expected
                and plain_value(x["final_value"]) == expected[x["field_id"]]}
        wrong = sum(x["field_id"] in expected and plain_value(x["final_value"]) != expected[x["field_id"]]
                    for x in rows)
        offered = {x["field_id"] for x in rows}
        result.update({key+"_correct": len(hits), key+"_missing": len(expected.keys()-offered),
                       key+"_wrong": wrong, key+"_extra": len(rows)-len(hits)-wrong})
    return result


def compare(client=None, book=None, changes=None):
    total = {"original": Counter(), "revised": Counter()}
    if book:
        cases, info = dictionary_cases(book, changes)
    else:
        cases, info = [], {}
        for text, specs in CASES:
            pair = []
            for revised in (False, True):
                args = sample(text, specs, revised)
                quotes = {fid: next(s for s in text.splitlines() if s.endswith("："+str(v)))
                          for fid, v in args[-1].items()}
                pair.append((*args, quotes))
            cases.append(pair)
    for pair in cases:
        for key, (*args, quotes) in zip(total, pair):
            _, _, inputs, expected = args
            if client is None:
                output = {"candidates": [dict(field_id=fid, proposed_value=v, source_page=1,
                    source_text=quotes[fid], action="fill", confidence=1) for fid, v in expected.items()]}
            else:
                output = client.propose("suggest", inputs)
            total[key].update(score(output, *args))
    if client is None:
        assert all(c["raw_correct"] == c["expected"] and not c["auto_wrong"] and not c["auto_extra"]
                   for c in total.values())
        if not book:
            assert all(c["auto_correct"] == c["expected"] for c in total.values())
    return {"mode": "model" if client else "fixture_self_check", **info,
            "samples": len(cases), "threshold": .75, "dispute_calls": 0, "scores": total}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", action="store_true", help="Use the configured model for synthetic text only")
    parser.add_argument("--book", type=Path, help="Local templates.json, original dictionary first")
    parser.add_argument("--changes", type=Path, help="Rename CSV keyed by original identifier")
    args = parser.parse_args()
    if bool(args.book) != bool(args.changes):
        parser.error("--book and --changes must be supplied together")
    try:
        print(json.dumps(compare(LLMClient(Settings.from_env()) if args.model else None, args.book, args.changes), indent=2))
    except LLMError as exc:
        raise SystemExit(f"{exc.code} {exc}") from exc
