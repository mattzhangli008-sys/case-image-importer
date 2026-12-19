"""在项目根目录以 PYTHONPATH=. 运行。仅使用合成数据，显示当前决策与合并函数的行为。"""
from app.decisions import decide
from app.reports import reconcile_reports
from app.crf import field_index, build_changes
from app.ai import compact_ocr

snapshot = {"template": [{"code": "record", "name": "检查", "properties": [
    {"code": "site", "name": "检查部位", "data_type": "string"},
    {"code": "finding", "name": "检查所见", "data_type": "string"}]}]}
fields = field_index(snapshot)


def candidate(code, value, page, score, action="fill"):
    return dict(field_id=code, form_code="record", source_page=page, source_text=value,
                confidence=score, proposed_value=value, action=action)


def accept(items, page, text, current=None):
    proposal = {"primary_form_code": "record", "candidates": items}
    accepted, issues = decide(snapshot, current or {}, proposal, threshold=.75, pages={page: text})
    group = dict(id=f"p{page}", pages=[page], title=f"report {page}")
    return (group, proposal, accepted), [i["code"] for i in issues]


def demo():
    task, problems = accept([candidate("site", "甲", 1, .4, "review")], 1, "乙", {"values": {"site": "乙"}})
    print("复核、低分、引文不匹配、与已有值冲突", problems, "待写变更", build_changes(fields, task[2], {"values": {"site": "乙"}})[0])
    docs = [accept([candidate("site", s, n, x), candidate("finding", f, n, y)], n, s+f)[0]
            for n, s, f, x, y in [(1,"甲","结果A",.99,.91),(2,"乙","结果B",.92,.98)]]
    chosen, issues = reconcile_reports(fields, docs)
    print("独立报告 甲+A、乙+B", [i["code"] for i in issues], "待写变更", build_changes(fields, chosen, {})[0])
    report, problems = accept([candidate("site", "甲", 1, .99), candidate("site", "乙", 1, .98)], 1, "甲、乙")
    print("一份报告两个部位", problems, "待写变更", build_changes(fields, report[2], {})[0])
    print("进入模型的页面", compact_ocr({"pages":[{"page":1,"text":"项目 结果","boxes":[1,2,3,4]}]}))


if __name__ == "__main__":
    demo()
