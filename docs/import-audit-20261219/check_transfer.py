"""Fixed synthetic observations on a second, locally supplied field dictionary."""
import argparse
import json
from pathlib import Path

from app.crf import build_snapshot, field_index
from compare_labels import make_nodes
from replay_export import simulate


# Fix targets first. All other fields are empty and unsupported in this example.
HEADER = ("住院自付金额", "实际住院天数", "住院总费用")
TARGETS = [(103, 6, 530), (70, 4, 890), (215, 8, 430)]
PROPOSED = [(103, 6, 103), (None, 4, None), (215, 8, 430)]


def check(snap):
    fields = field_index(snap)
    codes = []
    for label in HEADER:
        code, = (k for k, f in fields.items() if f["label"] == label)
        codes.append(code)
    group = dict(id="pages-1", title="demo", pages=[1], uncertain=False)
    lines = ["|".join(HEADER)]
    expected, rows = {}, []
    for values, guesses in zip(TARGETS, PROPOSED):
        line = "|".join(map(str, values))
        lines.append(line)
        expected.update({(line, fid): v for fid, v in zip(codes, values)})
        for fid, value in zip(codes, guesses):
            if value is None:
                continue
            rows.append(dict(field_id=fid, raw_value=str(value), proposed_value=value, source_page=1,
                             source_text=line, confidence=.96, action="fill"))
    pages = [dict(page=1, text="\n".join(lines))]
    schema = {k: snap[k] for k in ("snapshot_hash", "version_number")}
    inputs = dict(report=group, schema=schema, fields=codes, ocr=dict(pages=pages))
    batch = dict(case_status_before="2", actual={"values": {}}, occurrences={}, candidates=[])
    prior = [dict(disposition="review", candidate=dict(x, source_report=group["id"],
                  schema_hash=snap["snapshot_hash"], schema_version=snap["version_number"])) for x in rows]
    data = {"CRF 结构快照": [snap], "任务信息与报告分组": [dict(report_groups=[group])],
            "写入批次与回读核验": [batch], "ocr": {"pages": pages}, "各轮候选与判定依据": prior,
            "AI 调用输入、输出与错误": [dict(phase="suggest", status="completed", input=inputs,
                                  output=dict(candidates=rows, issues=[]))]}
    details = []
    result = simulate(data, .75, True, details)
    observed = {(x["source_text"], x["field_id"]): x["final_value"] for _, x in details if x}
    correct = sum(expected.get(k) == v for k, v in observed.items())
    assert len(observed) == result["added"]
    assert len({x["source_text"] for _, x in details if x}) == result["verified_rows"]
    return dict(fields=len(fields), expected=len(expected), verified=result["added"], correct=correct,
                missed=len(expected)-correct, wrong=len(observed)-correct, rows=result["verified_rows"],
                repeat_writes=result["repeat_writes"], model_calls=0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("dictionary", type=Path, help="Local sheets JSON for the transfer test")
    args = parser.parse_args()
    nodes, dictionaries, _ = make_nodes(json.loads(args.dictionary.read_text(encoding="utf-8")), {})
    print(json.dumps(check(build_snapshot(dict(code="demo", version_number="1"), {}, nodes, dictionaries))))
