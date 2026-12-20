"""Read a single-round text export offline. Print counts only, never submit."""
import argparse
from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
import re

from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from unicodedata import normalize

from app.crf import canonical_json, field_index, validate_value
from app.db import Repository, now
from app.decisions import MESSAGES
from app.pipeline import Pipeline
from app.write_plan import candidate_key, row_key


def reason_code(value):
    # Model-provided free-form messages must not leak into audit outputs.
    return value if value in MESSAGES else "other_notice"


def sections(path):
    parts = re.split(r"\n=== ([^\n]+?) ===\n", path.read_text(encoding="utf-8-sig"))
    decoder = json.JSONDecoder()
    result = {}
    for title, body in zip(parts[1::2], parts[2::2]):
        key = title.split("（")[0]
        if key == "OCR 原文":
            offset = body.rfind('\n{\n  "task_id"')
            if offset < 0:
                raise ValueError("缺少逐页 OCR")
            result["ocr"] = json.loads(body[offset:])
        elif body.startswith("{"):
            result[key] = []
            pos = 0
            while pos < len(body):
                obj, pos = decoder.raw_decode(body, pos)
                result[key].append(obj)
                while pos < len(body) and body[pos].isspace():
                    pos += 1
    return result


def verify_cells(pages, fields, submitted):
    """Independently check each saved box against the header, row and readback."""
    indexed = {p["page"]: p for p in pages}
    seen, links = set(), {}
    for item in submitted:
        layout = item.get("layout") or {}
        if not layout.get("geometry"):
            continue
        n = item["source_page"]
        page = indexed[n]
        raw = page["details"][0]["res"]
        tokens, boxes = raw["rec_texts"], raw["rec_boxes"]
        if tokens != page["text"].splitlines():
            boxes = [b for t, b in zip(tokens, boxes) if t.strip()]
            tokens = [t for t in tokens if t.strip()]
        assert tokens == page["text"].splitlines()
        index = layout["ocr_index"]
        start = page["text"].count("\n", 0, layout["start"])
        end = page["text"].count("\n", 0, layout["end"])
        first = page["text"].count("\n", 0, layout["header_start"])
        header = first + layout["column"] - 1
        assert start <= index <= end and header < start
        assert int(tokens[start-1].strip()) == layout["number"]
        assert normalize("NFKC", tokens[header]).casefold().strip() == layout["header"]
        assert validate_value(fields[item["field_id"]], tokens[index].strip()) == (item["final_value"], None)
        left, top, right, bottom = boxes[index]
        a, _, c, y = boxes[header]
        assert max(left, a) < min(right, c) and top >= y
        assert all(max(top, b[1]) < min(bottom, b[3]) for b in boxes[start:end+1])
        assert (n, index) not in seen, "重复使用原文单元格"
        seen.add((n, index))
        key = (item["repeat_group"], item["audit_row"])
        assert links.setdefault(key, (n, start)) == (n, start), "同一业务行混入其他对象"
    assert len(set(links.values())) == len(links), "原文行重复追加"
    return len(seen)


def _reorder(pipeline, repo, state):
    """Seed model-only records, permute owned rows and pin expected targets."""
    with patch("app.row_mapping._row_transcripts", return_value=[]):
        pipeline.run(1, "saved")
    if pipeline.task(1)["status"] not in {"succeeded", "succeeded_with_issues"}:
        raise ValueError("初次模拟失败")
    positions = pipeline.current_occurrences(1)
    known = {}
    with repo.connection() as c:
        for record in c.execute("SELECT proposal_json FROM field_candidates WHERE decision='verified'"):
            item = json.loads(record[0])
            if item.get("row_anchor"):
                parent = item["repeat_group"]
                key = row_key(parent, item)
                known.setdefault(parent, {}).setdefault(key, set()).add(item["field_id"])
    expected = {}
    for parent, cells in known.items():
        rows = state["values"][parent]
        eligible = [k for k, ids in cells.items() if len(ids) >= 2]
        original = deepcopy(rows)
        for key, other in zip(eligible, reversed(eligible)):
            rows[positions[other]] = original[positions[key]]
            expected[key] = positions[other]
    return expected, deepcopy(state["values"])


def simulate(d, threshold, resume, details=None, *, reorder=False, checkpoint=None):
    snap = d["CRF 结构快照"][0]
    fields = field_index(snap)
    groups = d["任务信息与报告分组"][0]["report_groups"]
    writes = d["写入批次与回读核验"]
    state = deepcopy(writes[-1]["actual"] if resume else d["病例原值快照"][0])
    state.setdefault("case_status", writes[0]["case_status_before"])
    original = deepcopy(state["values"])
    business = Mock(spec=["match_disease","patient","crf_snapshot","current_case","link_image","save"])
    business.match_disease.return_value = {"code":snap["dr_code"]}
    business.patient.return_value = {"case_id":"test"}
    business.crf_snapshot.return_value = snap
    business.current_case.side_effect = lambda *args, **kwargs: deepcopy(state)

    def save(case_id, changes, *args, **kwargs):
        assert case_id == "test" and kwargs["case_status"] == str(state["case_status"])
        state["values"].update(deepcopy(changes))

    business.save.side_effect = save
    with TemporaryDirectory() as tmp:
        repo = Repository(str(Path(tmp)/"offline.sqlite3"))
        with repo.connection() as c:
            c.execute("""INSERT INTO files(id,path,disease_dir,patient_no,name,size,mtime_ns,first_seen_at,last_seen_at)
                         VALUES(1,'unused','project','folder','unused',1,1,'','')""")
            c.execute("""INSERT INTO tasks(id,file_id,status,stage,idempotency_key,created_at,updated_at,case_id,
                         disease_id,schema_hash,schema_version,report_groups_json) VALUES(1,1,'queued','queued','test','','','test',?,?,?,?)""",
                      (snap["dr_code"],snap["snapshot_hash"],snap["version_number"],canonical_json(groups)))
            pages = d["ocr"]["pages"]
            c.execute("INSERT INTO ocr_results(task_id,text,pages_json,created_at) VALUES(1,?,?,?)",
                      ("\n".join(p["text"] for p in pages), canonical_json(pages), now()))
            for p in pages:
                c.execute("INSERT INTO task_images(task_id,page,metadata_json,status) VALUES(1,?,'{}','stored')",(p["page"],))
            for run in d["AI 调用输入、输出与错误"]:
                if run["phase"] == "suggest" and run["status"] == "completed":
                    c.execute("""INSERT INTO ai_runs(task_id,phase,round_no,prompt_version,input_json,output_json,status,created_at)
                                 VALUES(1,'suggest',0,'previous',?,?,'completed','')""",
                              (canonical_json(run["input"]),canonical_json(run["output"])))
            for a in d["各轮候选与判定依据"]:
                c.execute("""INSERT INTO candidate_assessments(task_id,round_no,schema_version,schema_hash,disposition,candidate_json,created_at)
                             VALUES(1,1,?,?,?,?,?)""",(snap["version_number"],snap["snapshot_hash"],a["disposition"],canonical_json(a["candidate"]),now()))
            if resume:
                for batch in writes:
                    c.execute("""INSERT INTO write_batches(task_id,payload_json,occurrences_json,candidates_json,status,created_at,updated_at)
                                 VALUES(1,'{}',?,?,'verified','','')""",
                              (canonical_json(batch["occurrences"]),canonical_json(batch["candidates"])))
                    for item in batch["candidates"]:
                        c.execute("""INSERT OR REPLACE INTO field_candidates(task_id,field_id,report_id,occurrence_id,proposal_json,final_value_json,decision)
                                     VALUES(1,?,?,?,?,?,'verified')""",(*candidate_key(item),canonical_json(item),canonical_json(item["final_value"])))

        def update(task_id, status, stage, **kw):
            values = dict(status=status, stage=stage, **kw)
            with repo.connection() as c:
                c.execute("UPDATE tasks SET "+",".join(k+"=?" for k in values)+" WHERE id=1", tuple(values.values()))

        pipeline = Pipeline(repo,SimpleNamespace(confidence_threshold=threshold),business,None,update,Mock())
        initial = pipeline.verified_field_count(1)
        with patch("app.pipeline.LLMClient.propose", side_effect=AssertionError("不应调用模型")), \
                patch("app.pipeline.OCRAdapter.extract", side_effect=AssertionError("不应调用 OCR")):
            if reorder:
                expected, original = _reorder(pipeline, repo, state)
                initial = pipeline.verified_field_count(1)
                business.save.reset_mock()
            for attempt in range(2):
                pipeline.run(1, "saved")
                task = pipeline.task(1)
                if task["status"] not in {"succeeded","succeeded_with_issues"}:
                    raise ValueError("模拟补空失败 " + str(task["error_code"]))
                if not attempt:
                    after = deepcopy(state["values"])
                    calls = business.save.call_count
                elif after != state["values"] or calls != business.save.call_count:
                    raise ValueError("重复补空有新增写入")
        normalized_dates = 0
        for k,v in original.items():
            if isinstance(v,list) and all(isinstance(row,dict) for row in v):
                for i, row in enumerate(v):
                    for key, val in row.items():
                        actual = after[k][i].get(key)
                        if val in (None,"") or actual == val:
                            continue
                        field = fields.get(key, {})
                        assert field.get("show_type") == "date"
                        assert validate_value(field, val) == (actual, None)
                        normalized_dates += 1
            elif v not in (None,""):
                assert after[k] == v
        with repo.connection() as c:
            verified = [json.loads(row[0]) for row in c.execute("SELECT proposal_json FROM field_candidates WHERE decision='verified'")]
            holds = [json.loads(row[0]) for row in c.execute("SELECT candidate_json FROM candidate_assessments WHERE round_no=2 ORDER BY id")]
            submitted = [x for row in c.execute("SELECT candidates_json FROM write_batches WHERE status='verified' AND id>? ORDER BY id",
                                                (len(writes) if resume else 0,))
                         for x in json.loads(row[0])]
        positions = pipeline.current_occurrences(1)
        occupied = {}
        for x in submitted:
            parent = x.get("repeat_group")
            if not parent:
                continue
            key = row_key(parent, x)
            index = positions[key]
            assert occupied.setdefault((parent, index), key) == key, "重复实例指向同一业务行"
            assert validate_value(fields[x["field_id"]], after[parent][index][x["field_id"]]) == (x["final_value"], None)
            x["audit_row"] = index + 1
        checked = verify_cells(pages, fields, submitted)
        if reorder:
            assert all(len(after[k]) == len(v) for k, v in original.items() if isinstance(v, list))
            assert all(positions.get(k) == i for k, i in expected.items()), "回读位置与调换后的目标不一致"
            return dict(tracked_rows=len(expected), supplementary_cells=len(verified)-initial, checked_geometry=checked,
                        extra_rows=0, repeat_writes=0, batches=calls)
        if checkpoint is not None:
            checkpoint.update(actual=deepcopy(state), occurrences=positions, candidates=submitted, status="verified")
        if details is not None:
            # Assessment JSON predates the generated DB id. Only the first
            # accepted suggestion for an instance can have been submitted.
            written = {candidate_key(x): x for x in submitted}
            details[:] = [(x, written.pop(candidate_key(x), None) if x["disposition"] == "auto" else None)
                          for x in holds]
            assert not written and len(submitted) == len(verified) - initial
        reviews = [x for x in holds if x["disposition"] == "review"]
        return dict(initial=initial, added=len(verified)-initial, verified=len(verified),
                    checked_geometry=checked,
                    from_ocr_cells=sum(bool(x.get("ocr_cell")) for x in submitted),
                    added_distinct=len({x["field_id"] for x in submitted}),
                    source_cells=sum(x.get("mapped_by") == "source_row" for x in submitted),
                    reason_counts=Counter(reason_code(r) for x in reviews for r in x["reasons"]),
                    reason_combinations=Counter("|".join(sorted(map(reason_code, x["reasons"]))) for x in reviews),
                    verified_rows=len({(x["repeat_group"], candidate_key(x)[1:]) for x in verified if x.get("repeat_group")}),
                    distinct_field_ids=len({x["field_id"] for x in verified}),
                    located_rows=len({(x.get("repeat_group"),x["occurrence_id"]) for x in verified
                                      if x.get("mapped_by") == "source_row"}),
                    date_format_changes=normalized_dates, batches=calls, repeat_writes=0, previous_values_preserved=True,
                    dispositions=Counter(x["disposition"] for x in holds),
                    identity_blocks=sum("identity_uncertain" in x["reasons"] for x in holds))


def replay(path, threshold, details=None, fresh_details=None, checkpoint=None):
    data = sections(path)
    rows = data["各轮候选与判定依据"]
    batches = data["写入批次与回读核验"]
    if (len({x["round_no"] for x in rows}) != 1 or not batches or
            any(b["status"] != "verified" for b in batches) or
            any(i["status"]=="resolved" for i in data["复核问题与处理记录"])):
        raise ValueError("仅支持单轮、无历史人工裁决且已回读的导出")
    return dict(task=data["任务信息与报告分组"][0]["id"], threshold=threshold,
                original_candidates=len(rows), original_verified=len(data["字段建议、证据与实际保存值"]),
                fresh=simulate(data,threshold,False,fresh_details), resume=simulate(data,threshold,True,details,checkpoint=checkpoint))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("files", nargs="+", type=Path)
    parser.add_argument("--threshold", type=float, default=.75)
    parser.add_argument("--reorder", action="store_true", help="Exercise a remote permutation on model-only rows")
    args = parser.parse_args()
    if args.reorder:
        print(json.dumps([simulate(sections(p), args.threshold, True, reorder=True) for p in args.files], indent=2))
    else:
        print(json.dumps([replay(p,args.threshold) for p in args.files],indent=2))
