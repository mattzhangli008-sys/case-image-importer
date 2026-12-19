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

from app.crf import canonical_json, field_index, validate_value
from app.db import Repository, now
from app.pipeline import Pipeline
from app.write_plan import candidate_key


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


def simulate(d, threshold, resume):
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
        with patch("app.pipeline.LLMClient.propose", side_effect=AssertionError("不应调用模型")):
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
            holds = [json.loads(row[0]) for row in c.execute("SELECT candidate_json FROM candidate_assessments WHERE round_no=2")]
        return dict(initial=initial, added=len(verified)-initial, verified=len(verified),
                    distinct_field_ids=len({x["field_id"] for x in verified}),
                    located_rows=len({(x.get("repeat_group"),x["occurrence_id"]) for x in verified
                                      if x.get("mapped_by") == "source_row"}),
                    date_format_changes=normalized_dates, batches=calls, repeat_writes=0, previous_values_preserved=True,
                    dispositions=Counter(x["disposition"] for x in holds),
                    identity_blocks=sum("identity_uncertain" in x["reasons"] for x in holds))


def replay(path, threshold):
    data = sections(path)
    rows = data["各轮候选与判定依据"]
    batches = data["写入批次与回读核验"]
    if (len({x["round_no"] for x in rows}) != 1 or not batches or
            any(b["status"] != "verified" for b in batches) or
            any(i["status"]=="resolved" for i in data["复核问题与处理记录"])):
        raise ValueError("仅支持单轮、无历史人工裁决且已回读的导出")
    return dict(task=data["任务信息与报告分组"][0]["id"], threshold=threshold,
                original_candidates=len(rows), original_verified=len(data["字段建议、证据与实际保存值"]),
                fresh=simulate(data,threshold,False), resume=simulate(data,threshold,True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("files", nargs="+", type=Path)
    parser.add_argument("--threshold", type=float, default=.75)
    args = parser.parse_args()
    print(json.dumps([replay(p,args.threshold) for p in args.files],indent=2))
