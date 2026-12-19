"""Offline projection of identical, reconstructed evidence through two policies."""
import csv
import json
import argparse
from pathlib import Path
from copy import deepcopy
from collections import Counter
import baseline
from app.crf import build_changes, field_index, digest
from app.decisions import assess, outcomes
from app.reports import reconcile_candidates
from app.write_plan import plan_write_batches

HERE = Path(__file__).resolve().parent
THRESHOLD = .75
# Each tuple is page, target, proposed value, score, action, evidence, adjudication.
# These are mechanism fixtures, not recovered historical model predictions.
CASES = {
    "D04": ({"DBIL": "38"}, [
        (9, "quit_years", "59", .55, "review", "无吸烟史", "应留空"),
        (15, "DBIL", "3.8", .98, "fill", "3.8", "已裁决")]),
    "D05": ({}, [
        (23, "site", "部位甲", .99, "fill", "部位甲", "待裁决"),
        (23, "depth", "500", .90, "fill", "500", "待裁决"),
        (25, "site", "部位乙", .90, "fill", "部位乙", "待裁决"),
        (25, "depth", "300", .99, "fill", "0.3", "待裁决"),
        (23, "margin", "阳性", .84, "review", "紧邻", "待裁决")]),
    "D06": ({}, [
        (18, "observation", "不染", .96, "fill", "不染", "已裁决"),
        (31, "score", "6", .97, "review", "6", "待裁决")]),
    "D07": ({}, [
        (20, "procedure", "ESTD", .60, "review", "STER", "应留空"),
        (38, "reported_hb", "153", .97, "fill", "153", "已裁决"),
        (39, "creatinine", "90.0", .95, "fill", "90.0", "已裁决"),
        (40, "creatinine", "90.0", .96, "fill", "90.0", "已裁决")]),
    "D08": ({}, [
        (7, "specimen", "甲", .96, "fill", "甲", "待裁决"),
        (7, "specimen", "乙", .99, "fill", "乙", "待裁决"),
        (17, "hb", "4.28", .65, "review", "4.28", "应留空")]),
}


class ReadOnlyBusiness:
    def __init__(self, current):
        self.current = current

    def current_case(self):
        return {"values": deepcopy(self.current)}

    def forbidden(self, *args, **kwargs):
        raise AssertionError("禁止真实业务操作")

    create_patient = attach_metadata = link_image = save = forbidden


def compare(current, rows):
    case = ReadOnlyBusiness(current)
    snapshot = {"template": [{"code": "record", "name": "只读投影", "properties": [
        {"code": code, "name": code, "data_type": "string"} for code in sorted({r[1] for r in rows})]}]}
    fields = field_index(snapshot)
    old, new, labels = [], [], {}
    for page in sorted({r[0] for r in rows}):
        candidates = []
        for number, code, value, score, action, quote, label in rows:
            if number != page:
                continue
            labels[code] = label
            candidates.append(dict(form_code="record", field_id=code, proposed_value=value,
                                   confidence=score, action=action, source_text=quote, source_page=page))
        pages = {page: " ".join(x["source_text"] for x in candidates)}
        group = {"id": f"p{page}", "pages": [page], "title": f"p{page}"}
        proposal = {"primary_form_code": "record", "candidates": candidates}
        accepted, _ = baseline.decide(snapshot, case.current_case(), proposal, threshold=THRESHOLD, pages=pages)
        old.append((group, proposal, accepted))
        new.extend(assess(fields, case.current_case(), proposal, THRESHOLD, pages, group, {}))
    reconcile_candidates(fields, new)
    before, _ = baseline.reconcile_reports(fields, old)
    after, _ = outcomes(new)

    def project(items):
        changes = {}
        for batch in plan_write_batches(fields, items):
            changes.update(build_changes(fields, batch, case.current_case())[0])
        return changes

    prior, revised = project(before), project(after)
    for code, label in labels.items():
        suggestions = [x for x in new if x["field_id"] == code]
        yield [code, label, current.get(code), prior.get(code), revised.get(code),
               " / ".join(f"p{x['source_page']} {x['proposed_value']} ({x['disposition']})" for x in suggestions),
               ", ".join(sorted({r for x in suggestions for r in x["reasons"]}))]


def replay(output):
    output.mkdir(exist_ok=True, parents=True)
    config = {"baseline": "20261215", "threshold": THRESHOLD, "input_hash": digest(CASES),
              "schema": "scalar-string-v1", "adapter": "read-only", "ocr": None, "model": None,
              "prompt": None, "cache": False, "input": "reconstructed", "cases": CASES}
    (output / "config.json").write_text(json.dumps(config, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    summary = ["| 匿名例 | 目标数 | 已裁决 | 应留空 | 待裁决 | 旧拟写 | 新拟写 |",
               "|---|---:|---:|---:|---:|---:|---:|"]
    with (output / "comparison.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["匿名例", "目标", "裁决状态", "模拟已有值", "旧拟写", "新拟写", "证据页与候选", "拦截原因"])
        for key, (current, rows) in CASES.items():
            detail = list(compare(current, rows))
            writer.writerows([[key, *line] for line in detail])
            counts = Counter(x[1] for x in detail)
            totals = [len(detail), *(counts[k] for k in ("已裁决", "应留空", "待裁决")),
                      *(sum(x[i] is not None for x in detail) for i in (3, 4))]
            summary.append("| " + " | ".join(map(str, [key, *totals])) + " |")
    (output / "summary.md").write_text("""# V01 只读对照

按[原图抽查记录](../审核分析与优化方案.md)重建五组固定输入。分数、动作、简化字段、报告边界和已有值均为模拟条件。每页视为一份报告，目标按单值文本投影。旧策略使用归档函数，新策略使用当前代码。仅在内存计算拟写请求，禁止业务调用。

""" + "\n".join(summary) + """

[逐目标明细](comparison.csv) · [运行配置与输入](config.json)

已裁决指本次机制测试中有原图抽查依据的直接事实。应留空指当前证据不能支持该目标，保留业务已有值。待裁决涉及对象选择或研究判定，不参与评分。空白拟写列表示没有提交该字段。重复证据按目标计一次。D04 的直接事实仍需核对已有值。D05 的旧拟写混用了两页的部位和深度。D08 的两个标本均保留待复核。

这些样本不代表原批次的实际输出或临床金标准，不能推算准确率和召回率。原批次日志、独立样本和研究裁决由后续验证补充。
""", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=HERE / "phase1")
    replay(parser.parse_args().output)
