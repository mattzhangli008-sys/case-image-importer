"""Compare labels on fixed synthetic inputs. No patient files, database or writes."""
import argparse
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
        result.update({key+"_correct": len(hits), key+"_missing": len(expected)-len(hits),
                       key+"_wrong_or_extra": len(rows)-len(hits)})
    return result


def compare(client=None):
    total = {"original": Counter(), "revised": Counter()}
    for text, specs in CASES:
        for revised, key in enumerate(total):
            args = sample(text, specs, revised)
            _, _, inputs, expected = args
            if client is None:
                lines = text.splitlines()
                output = {"candidates": [dict(field_id=fid, proposed_value=v, source_page=1,
                    source_text=next(s for s in lines if s.endswith("："+str(v))),
                    action="fill", confidence=1) for fid, v in expected.items()]}
            else:
                output = client.propose("suggest", inputs)
            total[key].update(score(output, *args))
    if client is None:
        assert all(c["auto_correct"] == c["expected"] and not c["auto_wrong_or_extra"]
                   for c in total.values())
        return {"mode": "fixture_self_check", "samples": len(CASES)}
    return {"mode": "model", "samples": len(CASES), "scores": total}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", action="store_true", help="Use the configured model for synthetic text only")
    args = parser.parse_args()
    try:
        print(json.dumps(compare(LLMClient(Settings.from_env()) if args.model else None), indent=2))
    except LLMError as exc:
        raise SystemExit(f"{exc.code} {exc}") from exc
