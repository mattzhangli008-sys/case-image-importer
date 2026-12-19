"""Local V3 acceptance fixture. No credentials, endpoints or patient inputs."""
from pathlib import Path
import json
import re

import openpyxl
from app.crf import build_snapshot, build_changes, field_index, canonical_json
from app.decisions import assess, outcomes
from app.reports import reconcile_candidates
from app.projection import compare_records


ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "outputs/import-template-v3-20261219"
OUT = ROOT / "outputs/v3-replay"
MANIFEST = json.loads((SOURCE / "support/发布清单.json").read_text())
BOOK = openpyxl.load_workbook(SOURCE / MANIFEST["workbook"])
ORIGINAL = openpyxl.load_workbook(ROOT / MANIFEST["source"])
# Only the two pilot workflows are exercised. Keys are scoped to one synthetic patient.
PILOT = {
    "S04": ([48, 49, 50, 46], [23], []),
    "S22": ([10, 11, 15, 18, 16, 5], [20, 21], [25]),
    "S07": ([3, 5], [3], []),
    "S16": ([10, 11, 12, 5], [17, 18, 19, 20, 21, 22], [3, 13]),
    "S08": ([3, 4, 52, 5], [52], [55]),
}


def key(group, number):
    return f"GI_EARLY_CIRR_{group}_F{number:03d}"


def check_book():
    assert len(BOOK.sheetnames) == 24 and BOOK.sheetnames[:15] == ORIGINAL.sheetnames
    changes = []
    for sheet in ORIGINAL:
        for row in sheet:
            for cell in row:
                if cell.value != BOOK[sheet.title][cell.coordinate].value:
                    assert cell.coordinate == "G2" or (cell.coordinate == "H2" and sheet.title == "实验室检查")
                    changes.append((sheet.title, cell.coordinate))
    def elements(book):
        rows = [row for sheet in book for row in sheet.values if re.search(r"_F\d+$", str(row[2]))]
        assert len(rows) == len({row[2] for row in rows})
        return {row[2]:row for row in rows}
    old, new = elements(ORIGINAL), elements(BOOK)
    assert len(old) == 538 and len(new) == 824
    assert all(new[k] == v for k, v in old.items())
    for group in MANIFEST["groups"]:
        sheet = BOOK[group["sheet"]]
        assert (sheet["C2"].value, sheet["G2"].value, sheet["H2"].value) == (group["groupId"],"组行自增",None)
    return new, changes


def pilot_snapshot(elements):
    rules = dict(version="pilot.1", dr_code="offline", version_number="3", records={}, fields={})
    groups = []
    for name, (keys, facts, extra) in PILOT.items():
        record = dict(match="explicit", keys=[key(name,k) for k in keys], facts=[key(name,k) for k in facts])
        if name == "S16":
            record.update(parent="S07", parent_link=key(name,3))
        rules["records"][name] = record
        children = []
        for number in sorted(set(keys + facts + extra)):
            element = key(name,number)
            row = elements[element]
            kind = {"字符型":"string", "数值型":"number"}[row[4]]
            role = "key" if number in keys else "link" if number in extra else "fact"
            spec = dict(record=name, role=role, data_type=kind, exact=True)
            if row[9]:
                spec["unit"] = row[9]
            rules["fields"][element] = spec
            children.append(dict(code=f"online_{name}_{number}", element_id=element, name=row[3],
                                 data_type=kind, unit=row[9]))
        groups.append(dict(code=name, data_type="array", show_type="row", properties=children))
    return build_snapshot(dict(code="offline", version_number="3"), {}, groups, [], rules=rules)


def verify():
    elements, changes = check_book()
    snap = pilot_snapshot(elements)
    fields = field_index(snap)
    mapping = snap["element_map"]
    def suggestions(group, row, page):
        parts = [row[k] for k in PILOT[group][0]]
        ref = canonical_json(parts)
        for number, value in row.items():
            field = mapping[key(group,number)]
            unit = fields[field].get("unit")
            quote = " ".join([*parts, field, str(value), unit or ""]).strip()
            yield dict(field_id=field, form_code=group, occurrence_id=ref, proposed_value=value,
                       raw_value=value, source_page=page, source_text=quote, unit=unit, confidence=.98, action="fill")

    def project(reports, current=None, positions=None):
        current = current or {}
        items = []
        for page, rows in reports:
            candidates = [item for group,row in rows for item in suggestions(group,row,page)]
            group = dict(id=f"doc-{page}", pages=[page])
            text = "\n".join(c["source_text"] for c in candidates)
            items.extend(assess(fields, {"values":current}, dict(candidates=candidates), .75, {page:text}, group, positions or {}))
        reconcile_candidates(fields, items)
        final, blocked = outcomes(items)
        assert not blocked, [(x["field_id"],x["code"]) for x in blocked]
        written, pos = build_changes(fields, final, {"values":current}, positions)
        return {**current, **written}, pos, final

    samples = {}
    for name in ("S04","S22"):
        def sample(n, tag="A"):
            return (name, {48:f"E{n}",49:tag,50:f"R{n}",46:"v1",23:10+n} if name == "S04" else
                    {10:f"E{n}",11:tag,15:f"R{n}",18:"I",16:"v1",5:f"rec{n}",20:10+n,25:"u"})
        batch = [(i,[sample(i)]) for i in range(1,22)]
        values, pos, _ = project(batch[:5])
        for stop in (6,21):
            values, pos, _ = project(batch[len(values[name]):stop], values, pos)
            assert len(values[name]) == stop
        assert project(batch, values, pos)[0] == values
        assert len(project([(1,[sample(1),sample(1,"B")])])[0][name]) == 2
        samples[name] = compare_records(snap, values)["details"][name]

    def specimen(tag, length, width):
        return ("S16",{3:"H1",10:tag,11:"P1",12:"v1",5:"rec"+tag,17:f"{length}×{width}×2–4 mm",
                       18:length,19:width,21:2,22:4})
    a, b = specimen("A",12,8), specimen("B",18,6)
    surgery = [("S07",{3:"H1",5:"op1"}), a, b]
    surgery.extend(("S08",{3:"H1",4:"L"+s,52:s,5:"eval"+s,55:"rec"+s}) for s in "AB")
    for ordered in (surgery, list(reversed(surgery))):
        values, pos, final = project([(1,ordered),(2,[a])])
        assert [len(values[g]) for g in ("S07","S16","S08")] == [1,2,2]
        comparison = compare_records(snap,values)
        rows = comparison["details"]["S16"]
        assert {r[key("S16",10)]:(r[key("S16",18)],r[key("S16",19)]) for r in rows} == {"A":(12,8),"B":(18,6)}
        assert all(key("S16",20) not in r and r[key("S16",21)] == 2 and r[key("S16",22)] == 4 for r in rows)
        assert all(r[key("S08",55)] == "rec"+r[key("S08",52)] for r in comparison["details"]["S08"])
        assert any(len(x["sources"]) == 2 for x in final)
        extra = ("S16",{**a[1],12:"v2",5:"revA",13:"recA"})
        amended = project([(3,[extra])],values,pos)[0]
        assert len(amended["S16"]) == 3
    OUT.mkdir(exist_ok=True)
    for name,payload in {
        "pilot-rules.json":{"offline":snap["import_rules"]},
        "pilot-map.json":mapping,
        "pilot-details.json":{**comparison["details"],**samples},
        "pilot-comparison.json":{"source":"S16","target":"S07","reason":"multiple_instances",
                                 "instances":len(rows),"scalar_projection":None},
        "pilot-result.json":dict(scope="offline", snapshot=snap["snapshot_hash"], differences=changes,
                                 original=538, elements=len(elements), groups=len(MANIFEST["groups"]),
                                 rows={g:len(r) for g,r in samples.items()}, surgery=1, specimens=len(rows),
                                 assessments=len(values["S08"]), with_amendment=len(amended["S16"]))
    }.items():
        (OUT/name).write_text(json.dumps(payload, ensure_ascii=False, indent=2)+"\n")
    print((OUT/"pilot-result.json").read_text())


if __name__ == "__main__":
    verify()
