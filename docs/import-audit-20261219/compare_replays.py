"""Compare offline saved-input replays. Only pseudonyms and codes leave memory."""
import argparse
from collections import Counter
import csv
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys

from replay_export import canonical_json, candidate_key, reason_code, replay, sections, simulate
from app.write_plan import row_key


def snapshot(paths, threshold, *, checkpoint=False):
    result = []
    for path in paths:
        details = {"fresh": [], "resume": []}
        seed = {} if checkpoint else None
        stats = replay(path, threshold, details["resume"], details["fresh"], seed)
        stats.pop("task")
        template = sections(path)["CRF 结构快照"][0]
        result.append((stats, template["snapshot_hash"], details, seed))
    return result


def compare(before, after, sample, mode):
    old, new = before[2][mode], after[2][mode]
    if before[1] != after[1]:
        raise ValueError("输入或模板不一致")
    aliases = {}

    def alias(kind, value):
        mapping = aliases.setdefault(kind, {})
        return mapping.setdefault(canonical_json(value), f"{kind}{len(mapping)+1:03}")

    def target(x):
        return alias("R", [x.get("repeat_group"), *candidate_key(x)[1:]]) if x.get("repeat_group") else "scalar"

    def signature(item):
        return [item.get(k) for k in ("field_id", "source_page", "source_text", "proposed_value")]

    def reasons(item):
        return "|".join(sorted(map(reason_code, item["reasons"])))

    # Compare actual writes by instance, even if the primary citation changed.
    prior = {candidate_key(x): x for _, x in old if x}
    current = {candidate_key(x): x for _, x in new if x}
    # Compare the fixed model suggestions one to one. Supplemental OCR
    # cells have no ordinal in the input and are matched by target identity.
    def split(rows):
        original, supplemental = [], {}
        for item, write in rows:
            if item.get("ocr_cell"):
                key = candidate_key(item)
                if key in supplemental:
                    raise ValueError("同一目标存在重复的坐标补录")
                supplemental[key] = (item, write)
            else:
                original.append((item, write))
        return original, supplemental

    left, previous = split(old)
    right, extra = split(new)
    if len(left) != len(right):
        raise ValueError("原始候选数量不一致")
    pairs = list(zip(left, right))
    pairs.extend((previous.get(k, ({}, None)), extra.get(k, ({}, None)))
                 for k in sorted(previous.keys() | extra.keys()))
    for n, ((a, x), (b, y)) in enumerate(pairs, 1):
        if n <= len(left) and signature(a) != signature(b):
            raise ValueError("候选顺序或内容不一致，禁止按位置对照")
        changes = []
        if x and candidate_key(x) not in current:
            changes.append("lost")
        if y and candidate_key(y) not in prior:
            changes.append("added")
        if y and candidate_key(y) in prior and prior[candidate_key(y)]["final_value"] != y["final_value"]:
            changes.append("value_changed")
        if x and y and candidate_key(x) != candidate_key(y):
            changes.append("moved")
        item = b or a
        layout = item.get("layout", {})
        yield dict(sample=sample, candidate=n if n <= len(left) else "", origin="model" if n <= len(left) else "ocr",
                   page=item["source_page"], field=alias("F", item["field_id"]),
                   old_object=target(a) if a else "", new_object=target(b) if b else "",
                   source_number=layout.get("number", ""), column=layout.get("column", ""),
                   old_row=(x or {}).get("audit_row", ""), new_row=(y or {}).get("audit_row", ""),
                   old_decision=a.get("disposition", ""), new_decision=b.get("disposition", ""),
                   old_verified=int(bool(x)), new_verified=int(bool(y)),
                   old_reasons=reasons(a) if a else "", new_reasons=reasons(b) if b else "",
                   change="|".join(changes) or "unchanged", manual_verdict="待核",
                   follow_up="复核写入归属" if changes else "核对证据" if b.get("reasons") else "")


def check_upgrade(path, threshold, baseline, candidate):
    """Carry V13's actual returned arrays and assigned slots into another mock run."""
    data = sections(path)
    seed = baseline[3]
    data["写入批次与回读核验"].append(seed)
    details = []
    stats = simulate(data, threshold, True, details)
    expected = {candidate_key(x): x["final_value"] for _, x in candidate[2]["resume"] if x}
    old = {candidate_key(x): x["final_value"] for x in seed["candidates"]}
    writes = [x for _, x in details if x]
    assert not any(candidate_key(x) in old for x in writes)
    assert {**old, **{candidate_key(x): x["final_value"] for x in writes}} == expected
    updated = set()
    for x in writes:
        if x.get("repeat_group"):
            key = row_key(x["repeat_group"], x)
            if key in seed["occurrences"]:
                assert seed["occurrences"][key] == x["audit_row"] - 1
                updated.add(key)
    return dict(initial=stats["initial"], added=stats["added"], verified=stats["verified"],
                prior_rows_filled=len(updated), repeat_writes=stats["repeat_writes"],
                previous_values_preserved=stats["previous_values_preserved"])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("files", nargs="+", type=Path)
    parser.add_argument("--baseline", type=Path, help="Directory containing an archived V12 app/")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--threshold", type=float, default=.75)
    parser.add_argument("--upgrade", action="store_true", help="Also resume after verified baseline writes")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        # This stream contains raw data. Send only through a private pipe.
        if sys.stdout.isatty():
            raise SystemExit("worker requires a private pipe")
        print(canonical_json(snapshot(args.files, args.threshold, checkpoint=args.upgrade)))
        return
    if not args.out or not args.baseline or not (args.baseline/"app"/"pipeline.py").is_file():
        parser.error("--baseline and --out are required")
    args.out.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(Path(__file__).resolve()), "--worker", "--threshold", str(args.threshold), *args.files]
    if args.upgrade:
        cmd.append("--upgrade")
    before = json.loads(subprocess.check_output(cmd, env={**os.environ, "PYTHONPATH": str(args.baseline.resolve())}))
    after = snapshot(args.files, args.threshold)
    rows, summary = {"resume": [], "fresh": []}, []
    for n, (path, a, b) in enumerate(zip(args.files, before, after), 1):
        sample = f"S{n:02}"
        changes = {}
        for mode in rows:
            diff = list(compare(a, b, sample, mode))
            rows[mode].extend(diff)
            delta = Counter(k for x in diff for k in x["change"].split("|"))
            assert delta["added"]-delta["lost"] == b[0][mode]["added"]-a[0][mode]["added"]
            changes[mode] = delta
        summary.append(dict(sample=sample, input_sha256=sha256(path.read_bytes()).hexdigest(),
                            template=b[1], baseline=a[0], candidate=b[0], changes=changes))
        if args.upgrade:
            summary[-1]["upgrade"] = check_upgrade(path, args.threshold, a, b)
    for mode, items in rows.items():
        with (args.out/f"{mode}.csv").open("x", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=items[0])
            writer.writeheader()
            writer.writerows(items)
    (args.out/"summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print([(s["sample"], s["changes"]) for s in summary])


if __name__ == "__main__":
    main()
