"""Behavioral checks across two unrelated, renumbered synthetic templates."""
from unittest.mock import patch

import pytest

from app import main
from app.crf import build_snapshot, build_changes, field_index
from app.decisions import assess, outcomes
from app.reports import reconcile_candidates
from test_ai_pipeline import runtime


def template(prefix="", *, change=None):
    record, concept = ("packet", "Width") if prefix else ("ticket", "Count")
    fields = {
        "tag": dict(record=record, role="key", data_type="string"),
        "context": dict(record=record, role="context", data_type="string"),
        "count": dict(record=record, role="fact", data_type="number", exact=True),
        "status": dict(record=record, role="fact", data_type="string"),
    }
    rules = dict(version="r1", dr_code="dr", version_number="3", fields=fields,
                 records={record: dict(match="explicit", keys=["tag"], facts=["count", "status"])},
                 topics={concept: dict(triggers=[concept], fields=["count"])})
    children = [dict(code=prefix+k, name=prefix+k, element_id=k, data_type=spec["data_type"])
                for k, spec in fields.items()]
    if change:
        change(rules)
    group = dict(code="g", data_type="array", show_type="row",
                 properties=children[::-1] if prefix else children)
    return build_snapshot(dict(code="dr", version_number="3"), {}, [group], [], rules=rules)


def candidate(code, value, ref="X", page=1, text=None, **kw):
    return dict(field_id=code, form_code="g", proposed_value=value, raw_value=value,
                occurrence_id=ref, source_page=page, source_text=text or f"{ref} {value}",
                confidence=.95, action="fill", **kw)


def evaluate(snapshot, reports, current=None):
    fields = field_index(snapshot)
    items = []
    for n, candidates in enumerate(reports, 1):
        group = dict(id=f"doc{n}", pages=[n])
        pages = {n: "\n".join(x["source_text"] for x in candidates)}
        items.extend(assess(fields, current or {}, dict(candidates=candidates), .75, pages, group, {}))
    reconcile_candidates(fields, items)
    return outcomes(items)


@pytest.mark.parametrize("prefix", ["", "renamed_"])
def test_identity_multi_source_and_conflicts(prefix):
    snap = template(prefix)
    assert snap["element_map"]["count"] == prefix+"count"
    a, b = prefix+"tag", prefix+"count"
    reports = [[candidate(a, k, k), candidate(b, 12, k)] for k in ("X", "Y")]
    second = [candidate(b, 12, page=2)]
    approved, blocked = evaluate(snap, [reports[1]+reports[0], second])
    assert not blocked
    assert len(approved) == 4
    assert len(approved[-1]["sources"]) == 2
    fields = field_index(snap)
    changes, _ = build_changes(fields, approved, {})
    assert changes == {"g": [{a: "Y", b: 12}, {a: "X", b: 12}]}
    approved, blocked = evaluate(snap, [reports[0]+reports[1], [candidate(b, 99, page=2)]])
    assert {x["occurrence_id"] for x in approved} == {"Y"}
    assert {x["candidate"]["occurrence_id"] for x in blocked} == {"X"}
    assert not evaluate(snap, [reports[0]], {"values": changes})[0]


def test_full_pipeline_persists_distinct_rows_and_reuses_on_write_retry(runtime):
    pipeline, task, business, state, llm = runtime
    business.crf_snapshot.return_value = template()
    items = [candidate(k, v, ref) for ref, number in [("X", 12), ("Y", 18)]
             for k, v in [("tag", ref), ("count", number)]]
    llm.return_value = dict(candidates=items, issues=[])
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text": "X X X 12 Y Y Y 18"}):
        pipeline.run(task)
    assert state["values"] == {"g": [{"tag": "X", "count": 12}, {"tag": "Y", "count": 18}]}
    pipeline.run(task, mode="write")
    assert business.save.call_count == 2
    saved = main.fetch_task(task)
    assert {(r["occurrence_id"], r["field_id"]) for r in saved["fields"]} == {
        (ref, k) for ref in ("X", "Y") for k in ("count", "tag")}
    assert all(x["decision"] == "verified" for x in saved["fields"])
    assert saved["coverage"][-1]["status"] == "no_evidence"


@pytest.mark.parametrize("prefix,topic", [("", "Count"), ("alt_", "Width")])
def test_partial_topic_recovery(runtime, prefix, topic):
    p, task, business, state, llm = runtime
    business.crf_snapshot.return_value = template(prefix)
    def propose(phase, inputs):
        if inputs.get("coverage_topic"):
            assert list(inputs["fields"]) == [prefix+"count"]
            return {"candidates": [candidate(prefix+"count", 12)]}
        return {"candidates": [candidate(prefix+"tag", "X"), candidate(prefix+"context", "today")]}
    llm.side_effect = propose
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text": topic+" X X X today X 12"}):
        p.run(task)
    assert state["values"]["g"][0][prefix+"count"] == 12
    assert main.fetch_task(task)["coverage"][0]["status"] == "covered"


def test_fact_gate_and_ambiguous_key():
    for item, reason in [(candidate("context", "today"), "missing_fact"),
                         (candidate("status", "ok", text="Y ok"), "missing_identity"),
                         (candidate("count", 8, text="X 18"), "semantic_mismatch")]:
        accepted, issues = evaluate(template(), [[candidate("tag", "X"), item]])
        assert not accepted
        assert reason in issues[-1]["candidate"]["reasons"]
    assert len(evaluate(template(), [[candidate("tag", "X"), candidate("status", "ok")]])[0]) == 2


@pytest.mark.parametrize("change", [
    lambda r: r.update(formula="1+1"),
    lambda r: r["fields"]["count"].update(data_type="string"),
    lambda r: r["fields"]["count"].update(raw_field="unknown"),
    lambda r: r["fields"]["count"].update(dependencies=[dict(field="count", value=1)]),
    lambda r: r.update(version_number="4"),
    lambda r: r["topics"]["Count"].update(fields=["unknown"]),
])
def test_bad_contract_never_falls_back(change):
    with pytest.raises(ValueError):
        template(change=change)


def test_cross_page_table_and_history(runtime):
    p, task, business, state, llm = runtime
    def configure(r):
        r["topics"]["Count"].update(fields=["tag", "count"], table=dict(
            separator="|", key_columns=["ID"], history_columns=["past"], value_columns={"ID":"tag", "Count":"count"}))
    snap = template(change=configure)
    from app.coverage import coverage_checks
    pages = [dict(page=i, text="ID|past|Count\nX|98|12\nY|98|12") for i in (1, 2)]
    result = {"candidates": []}
    fields = field_index(snap)
    group = {"id":"doc", "pages":[1, 2]}
    list(coverage_checks(snap, fields, group, pages, result, None))
    items = assess(fields, {}, result, .75, {p["page"]:p["text"] for p in pages}, group, {})
    reconcile_candidates(fields, items)
    approved, issues = outcomes(items)
    assert not issues and len(approved) == 4
    assert all(len(x["sources"]) == 2 for x in approved)
    assert {x["final_value"] for x in approved if x["field_id"] == "count"} == {12}


def test_notice_scope_and_unknown_risk():
    fields = {str(i): dict(field_id=str(i), form_code="g", data_type="number") for i in range(10)}
    items = [candidate(k, int(k), ref="") for k in fields]
    group = {"id":"doc", "pages":[1]}
    for notice, count in [("missing:unreported", 10), ("identity_uncertain", 0), ("unknown", 0)]:
        assessed = assess(fields, {}, dict(candidates=items, issues=[notice]), .75, None, group, {})
        accepted, _ = outcomes(assessed)
        assert len(build_changes(fields, accepted, {})[0]) == count


def test_readonly_projection_preserves_all_rows_and_limits_history():
    from app.projection import compare_records
    snap = template()
    rules = snap["import_rules"]
    rules["fields"]["old"] = dict(record="summary", role="fact", data_type="number")
    rules["records"]["summary"] = dict(match="scalar", facts=["old"])
    rules["projections"] = {"count":"old"}
    snap = build_snapshot(dict(code="dr", version_number="3"), {}, [
        *snap["template"], dict(code="summary", properties=[dict(code="old", data_type="number")])
    ], [], rules=rules)
    current = {"old":7, "g":[{"tag":"X", "count":8}, {"tag":"Y", "count":8}]}
    compared = compare_records(snap, current, {"count":5, "context":"old"})
    assert len(compared["details"]["ticket"]) == 2
    assert len(compared["migration_review"]) == 1
    assert compared["projections"][0]["reason"] == "multiple_instances"
    assert current["old"] == 7


def test_lost_reply_and_remote_reorder(runtime):
    from app.adapters import AdapterError
    p, task, business, state, llm = runtime
    business.crf_snapshot.return_value = template()
    llm.return_value = dict(candidates=[candidate("tag","X"),candidate("count",12)])
    save = business.save.side_effect
    def lost(*args, **kw):
        save(*args, **kw)
        raise AdapterError("business_api_failed", "lost")
    business.save.side_effect = lost
    with patch("app.pipeline.OCRAdapter.extract", return_value={"text":"X X X 12"}):
        p.run(task)
    p.run(task, mode="write")
    assert business.save.call_count == 1
    assert p.task(task)["verify_status"] == "verified"
    state["values"]["g"].insert(0, {"tag":"Y", "count":12})
    p.run(task, mode="write")
    assert business.save.call_count == 1
    assert p.task(task)["status"] == "needs_review"


def test_database_upgrade_retains_report_positions(tmp_path):
    import sqlite3
    from app.db import Repository
    db = tmp_path/"legacy.db"
    with sqlite3.connect(db) as conn:
        conn.execute("""CREATE TABLE field_candidates (id INTEGER PRIMARY KEY,
            task_id INTEGER, field_id TEXT, report_id TEXT, UNIQUE(task_id,field_id,report_id))""")
        conn.execute("INSERT INTO field_candidates VALUES(1,1,'tag','report')")
    repo = Repository(str(db))
    repo.init()
    with repo.connection() as conn:
        assert tuple(conn.execute("SELECT report_id,occurrence_id FROM field_candidates").fetchone()) == ("report","")
        for ref in ("X","Y"):
            conn.execute("INSERT INTO field_candidates (task_id,field_id,report_id,occurrence_id) VALUES(1,'tag','',?)",(ref,))


def test_semantics_and_scoped_notice():
    def policy(r):
        r["fields"]["count"].update(concept=["Count"], allowed_sources=["sheet"], assertion="given")
    snap = template(change=policy)
    fields = field_index(snap)
    c = candidate("count",12,text="X Count 12",source_kind="sheet",assertion="given")
    for change in [dict(raw_value=11), dict(source_kind="note"), dict(source_text="X Other 12")]:
        assert not evaluate(snap, [[candidate("tag","X"),{**c,**change}]])[0]
    for code, ok in [("missing",True),("identity_uncertain",False)]:
        items = assess(fields,{},dict(candidates=[candidate("tag","X"),c],
                        issues=[dict(code=code,field_id="status")]),.75,None,dict(id="doc",pages=[1]),{})
        assert bool(outcomes(items)[0]) == ok
