"""仅对本批历史审计材料离线回放。输出结构与定位信息，不导出原值和患者标识。
读取 xlsx 需要 openpyxl 和 lxml。子进程 python3 使用项目依赖，不启动应用或访问业务系统。
"""

import sys
from pathlib import Path

root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root))
import os

os.chdir(root)
import json, re, openpyxl as xl
from collections import Counter, defaultdict

p = Path("..")
doc = Path("docs/import-audit-20261215")
a, b, c = [
    xl.load_workbook(p / f, data_only=True)
    for f in [
        "病例列表 (3).xlsx",
        "病例列表_审核后漏提补充版.xlsx",
        "肝硬化合并消化道早癌.xlsx",
    ]
]
A, B = a.active, b.active
files = sorted((p / "logs").glob("*.txt"))
from lxml import html as lh

by_id = {f.stem.casefold(): f for f in files}
T = {
    i: lh.fromstring(by_id[str(A.cell(i, 2).value).casefold()].read_text())
    for i in range(4, 9)
}


def el(t, id):
    return t.get_element_by_id(id)


def txt(t):
    return t.text_content().strip()


def summ(d):
    return txt(d.find("summary"))


def getpre(d):
    v = txt(d.find("pre"))
    try:
        return json.loads(v)
    except:
        return v


def runs(t):
    return t.xpath("//details[@data-run-id]")


def issues(t):
    return [d for d in el(t, "reviewPanel").xpath("./details") if " · open" in summ(d)]


def sav(t):
    return [
        d
        for d in el(t, "reviewPanel").xpath("./details")
        if " / " in summ(d) and " · " in summ(d)
    ]


from types import SimpleNamespace as NS


def fid(r):
    return "gIEarlyCirr" + r[2].split("CIRR_")[1].replace("_", "")


meta = {(r[1], r[3]): r for s in list(c)[1:] for r in list(s.values)[2:]}
F = {fid(r): r for r in meta.values()}
D = []
H = {}
prior = json.loads(
    (doc / "差异清单.html").read_text().split("const rows=")[1].split(", $=s=>")[0]
)
P = {r[0]: r for r in prior}
for i, t in T.items():
    assert str(A.cell(i, 2).value).lower() == str(B.cell(i, 2).value).lower()
    G = {}
    rns = []
    IS = [getpre(d) for d in issues(t)]
    for d in runs(t):
        z = getpre(d)
        rid = int(d.get("data-run-id"))
        st = summ(d)
        if "routes" in z:
            for g in z["routes"]:
                gp = g["report_id"]
                G[gp] = NS(
                    **g,
                    id=gp,
                    rid=rid,
                    pages=list(map(int, gp.split("-")[1:])),
                    runs=[]
                )
        if "字段建议 /" in st or "candidates" in z:
            pages = list(
                map(int, re.search(r" / 第 ([\d、]+) 页 / ", st)[1].split("、"))
            )
            run = NS(
                id=rid,
                pages=pages,
                z=z,
                cs=z.get("candidates", []),
                msg=z.get("code", "ok"),
                desc=st,
            )
            rns.append(run)
            for g in G.values():
                if set(pages) <= set(g.pages):
                    g.runs.append(run)
                    run.g = g
    S = []
    for d in sav(t):
        x = summ(d)
        pp = [txt(q) for q in d.findall("p")]
        m = re.match(r"(\w+) · 第 (\d+) 页 · 置信度 ([\d.]+)%", pp[0])
        assert m, "无法解析保存记录"
        code, page, conf = m.groups()
        sv = NS(
            code=code,
            page=int(page),
            conf=float(conf),
            source=txt(d.find("pre")),
            st=x.split(" · ")[-1],
            pp=pp,
        )
        S.append(sv)
    H[i] = NS(i=i, t=t, G=G, rns=rns, iss=IS, S=S, ocr=txt(el(t, "ocr")))
    for j in range(3, 721):
        if A.cell(1, j).value or j == 3:
            gn = A.cell(1, j).value or "患者基本信息"
        h = A.cell(2, j).value
        form = gn.split("-第")[0]
        r = meta[(form, h)]
        code = fid(r)
        xx = A.cell(i, j)
        yy = B.cell(i, j)
        u = xx.value
        v = yy.value
        cell = xx.coordinate
        k = "=" if u == v else "~" if u != None else "+" if yy.comment else "?"
        assert (k == "=") == (cell not in P)
        pg = []
        if k == "+":
            assert re.search(r"\.pdf\s*第([^页]+)页", yy.comment.text)[1] == P[cell][5]
            for seg in P[cell][5].split("、"):
                nums = list(map(int, re.findall("[0-9]+", seg)))
                pg += list(range(min(nums), max(nums) + 1))
        D.append(
            NS(
                i=i,
                j=j,
                cell=cell,
                h=h,
                k=k,
                u=u,
                v=v,
                form=form,
                gn=gn,
                code=code,
                fc=code.split("F")[0] + "Group",
                pg=pg,
                H=H[i],
                rec=r,
                lab=form == "实验室检查",
            )
        )


def opt(r):
    return (
        dict(v.split(".", 1) for v in re.split(r"[；;](?=\d+\.)", r[7]) if "." in v)
        if r[4] == "枚举型"
        else {}
    )


def norm(code, v):
    if isinstance(v, dict):
        v = v.get("value")
    if isinstance(v, list):
        v = ",".join(map(str, v))
    r = F.get(code)
    v = str(v).replace("T00:00:00", "").replace(" 00:00:00", "").strip()
    if r and r[4] == "枚举型":
        opts = opt(r)
        v = ",".join(opts.get(u, u) for u in v.split(","))
    if re.fullmatch(r"-?\d+\.0+", v):
        v = v.split(".")[0]
    if r and r[4] == "数值型" and re.fullmatch(r"\d+", v):
        v = str(int(v))
    return v


def val(x):
    x = x.split("：", 1)[1]
    try:
        return json.loads(x)
    except:
        return x


def pgof(o, n):
    return next(g for g in o.G.values() if n in g.pages)


for i, o in H.items():
    o.C = defaultdict(list)
    o.I = defaultdict(list)
    o.V = defaultdict(list)
    o.block = {x["report_id"] for x in o.iss if "group" in x and x.get("write_blocked")}
    for g in o.G.values():
        g.all = (
            g.uncertain
            or bool(g.unresolved_evidence)
            or not g.form_codes
            or len(g.runs) >= 3
            and not g.runs[0].cs
            and g.runs[0].msg == "ok"
        )
    for r in o.rns:
        for q in r.cs:
            code = q["field_id"]
            n = q["source_page"]
            o.C[code].append(
                NS(
                    q=q,
                    r=r,
                    g=r.g,
                    page=n,
                    conf=q["confidence"],
                    v=norm(code, q["proposed_value"]),
                    src=q["source_text"],
                    act=q["action"],
                )
            )
    for d in o.iss:
        o.I[d.get("field_id")].append(d)
    for s in o.S:
        s.g = pgof(o, s.page)
        s.v = norm(s.code, val(s.pp[2]))
        s.actual = norm(s.code, val(s.pp[3]))
        s.cc = [
            q
            for q in o.C[s.code]
            if q.page == s.page and q.src.strip() == s.source and q.v == s.v
        ]
        if s.st == "verified":
            o.V[s.code].append(s)
    o.labs = list(
        dict.fromkeys(s.g.id for s in o.S if "S04" in s.code and s.st == "verified")
    )
for d in D:
    o = d.H
    d.ii = o.I[d.code]
    d.cc = o.C[d.code]
    d.vv = o.V[d.code]
    d.v = norm(d.code, d.v)
    d.exact = [q for q in d.cc if q.v == d.v]
    d.ss = [s for s in o.S if s.code == d.code and s.st == "skipped"]
    d.same = [s for s in d.ss if s.v == d.v]
    d.conflict = next(
        (z for z in d.ii if z.get("code") == "cross_report_conflict"), None
    )
    if d.u != None:
        slot = (d.j - 91) // 45 if d.lab else 0
        ds = [s for s in d.vv if not d.lab or s.g.id == o.labs[slot]]
        if len(ds) == 1:
            d.s = ds[0]
for d in D:
    if d.u != None:
        s = d.s
        assert norm(d.code, d.u) == s.actual == s.v
        assert s.cc, d.cell
        q = next((q for q in s.cc if q.q["reason"] == s.pp[-1]), s.cc[-1])
        d.q = q
        d.flags = set()
        for z in d.ii:
            x = z.get("candidate", {})
            if (
                x.get("source_page") == s.page
                and x.get("source_text", "").strip() == s.source
                and norm(d.code, x.get("proposed_value")) == s.v
            ):
                d.flags.add(z["code"])
        d.tie = d.conflict and any(
            q2.conf == q.conf and q2.v != q.v and q2.g != q.g for q2 in d.cc
        )
    if d.k == "+":
        d.hit = [s for s in d.same if s.page in d.pg]
        d.ve = [s for s in d.vv if s.v == d.v]
        d.stage = (
            "序号耗尽且同值同页"
            if d.hit
            else (
                "同值已在其他槽位"
                if d.ve
                else (
                    "同值候选需核查"
                    if d.exact
                    else "有异值候选" if d.cc else "无同字段候选"
                )
            )
        )
        d.gs = [g for g in d.H.G.values() if set(g.pages) & set(d.pg)]
        d.has_form = any(
            q["field_id"].split("F")[0] + "Group" == d.fc
            for g in d.gs
            for r in g.runs
            for q in r.cs
        )
        d.route = any(d.fc in g.form_codes for g in d.gs)
        d.expanded = any(g.all for g in d.gs)
        d.cover = any(d.fc in g.form_codes or g.all for g in d.gs)
V = [d for d in D if d.u != None]
W = [d for d in V if d.k == "~"]
U = [d for d in D if d.k == "+"]

# 以病例表还原最小字段目录。整例 OCR 仅用于宽松的引文存在性检查。
import subprocess


def definition(code, r):
    return dict(
        field_id=code,
        form_code=code.split("F")[0] + "Group",
        form_path=[r[1], r[3]],
        label=r[3],
        data_type={
            "枚举型": "enum",
            "字符型": "string",
            "数值型": "number",
            "日期型": "date",
        }[r[4]],
        options=[dict(key=k, label=v) for k, v in opt(r).items()],
        show_type="checkbox" if "复选" in r[6] else "radio" if r[4] == "枚举型" else "",
        unit=r[9],
        repeat_group="lab" if "S04" in code else None,
    )


fields = {code: definition(code, r) for code, r in F.items()}


def inputs(o):
    for g in o.G.values():
        uncertain = any(
            x.get("code") == "report_group_ambiguous"
            and x.get("report", {}).get("id") == g.id
            for x in o.iss
        )
        group = dict(id=g.id, pages=g.pages, uncertain=uncertain)
        cs = []
        for r in g.runs:
            for q in r.cs:
                c = q.copy()
                c["form_code"] = fields.get(c["field_id"], {}).get("form_code", "")
                if q.get("form_code") and q["form_code"] != c["form_code"]:
                    c["issue_codes"] = c["issue_codes"] + ["mapping_ambiguous"]
                cs.append(c)
        notes = list(dict.fromkeys(n for r in g.runs for n in r.z.get("issues", [])))
        yield group, cs, notes


runner = """
from app.decisions import assess
from app.reports import reconcile_candidates
import json,sys
from collections import Counter
F,H=json.load(sys.stdin)
results={}
for i,(ocr,rgs) in H.items():
 results[i]={}
 for mode in ['base','no_report_notes','no_notes_subgroups']:
  items=[]
  for g,cs,notes in rgs:
   prop=dict(candidates=cs,issues=notes if mode=='base' else [])
   items+=assess(F,{},prop,.75,{n:ocr for n in g['pages']},g,{})
  before=Counter(x['disposition'] for x in items)
  if mode=='no_notes_subgroups':
   fx={k:{**v,'form_path':[k,v['label']]}for k,v in F.items()}
  else:fx=F
  reconcile_candidates(fx,items)
  results[i][mode]=dict(pre=before,post=Counter(x['disposition'] for x in items),auto=[j for j,x in enumerate(items) if x['disposition']=='auto'],why=Counter(k for x in items for k in x['reasons'] if k in ['cross_report_conflict','report_group_ambiguous','multiple_objects','mapping_ambiguous','low_confidence','evidence_uncertain']))
json.dump(results,sys.stdout)
"""
data = [fields, {i: [o.ocr, list(inputs(o))] for i, o in H.items()}]
rr = subprocess.run(
    ["python3", "-B", "-c", runner],
    input=json.dumps(data, ensure_ascii=False),
    text=True,
    capture_output=True,
)
if rr.returncode:
    raise ValueError(rr.stderr[:450])
res = json.loads(rr.stdout)
for i, o in H.items():
    o.raw = [(g, r, q) for g in o.G.values() for r in g.runs for q in r.cs]
    for d in [x for x in V if x.i == i]:
        d.auto = []
        for mode, out in res[str(i)].items():
            if any(o.raw[j][2] in [qq.q for qq in d.s.cc] for j in out["auto"]):
                d.auto.append(mode)

# 用归档函数还原旧版选择结果，逐项核对建议值和页码。
import importlib.util

spec = importlib.util.spec_from_file_location("old", doc / "baseline.py")
old = importlib.util.module_from_spec(spec)
spec.loader.exec_module(old)
old.field_index = lambda _: fields
for i, o in H.items():
    results = []
    for g, cs, nt in inputs(o):
        proposal = dict(candidates=cs, issues=nt)
        ans, _ = old.decide({}, {}, proposal)
        results.append((dict(**g, title=""), proposal, ans))
    guesses, flag = old.reconcile_reports(fields, results)
    key = lambda x: (x["field_id"], x["report_id"])
    o.guesses = {key(x): x for x in guesses}
    o.checks = []
    for s in o.S:
        x = o.guesses.get((s.code, s.g.id if "S04" in s.code else ""))
        o.checks.append(
            (
                s.code,
                s.page,
                s.st,
                x is not None and norm(s.code, x["final_value"]) == s.v,
                x is not None and x["source_page"] == s.page,
            )
        )
    o.flag = flag

# 两项反事实实验只更改页码排序或组分配，不更改历史记录。
for i, o in H.items():
    allgroups = []
    for g, cs, nt in inputs(o):
        prop = dict(candidates=cs, issues=nt)
        ans, _ = old.decide({}, {}, prop)
        allgroups.append((dict(**g, title=""), prop, ans))
    desc = []
    for g, prop, ans in allgroups:
        desc.append(
            (g, prop, [dict(x, source_page=1000 - x["source_page"]) for x in ans])
        )
    counter, _ = old.reconcile_reports(fields, desc)
    bykey = {(x["field_id"], x["report_id"]): x for x in counter}
    for d in [d for d in V if d.i == i]:
        d.reverse = (
            norm(d.code, bykey[d.code, d.s.g.id if d.lab else ""]["final_value"])
            != d.s.v
        )
        assert not d.reverse or d.conflict
    rows = {
        g.id: [s for s in o.S if s.g == g and "S04" in s.code] for g in o.G.values()
    }
    rows = {k: v for k, v in rows.items() if v}
    assert list(rows)[:5] == o.labs

    def counts(v):
        return sum(F[s.code][4] == "数值型" for s in v)

    def hasval(v):
        return counts(v) or any(
            F[s.code][3] in {"乙肝标志物", "HBV-DNA", "HBV-DNA原始结果"} for s in v
        )

    plans = [
        list(rows)[:5],
        [k for k, v in rows.items() if hasval(v)][:5],
        sorted(rows, key=lambda k: -counts(rows[k]))[:5],
        list(rows),
    ]
    o.what = []
    for plan in plans:
        kept = [s for k in plan for s in rows[k]]

        def hits(s):
            return any(s is z for z in kept)

        o.what.append(
            (
                len(kept),
                counts(kept),
                sum(
                    1
                    for d in U
                    if d.i == i
                    and d.rec[4] == "数值型"
                    and d.lab
                    and any(hits(s) for s in d.hit)
                ),
                sum(
                    s.st == "verified" and F[s.code][4] == "数值型" and not hits(s)
                    for s in o.S
                    if "S04" in s.code
                ),
            )
        )
import csv

out = Path(__file__).resolve().parent


def ids(numbers):
    return "、".join(map(str, sorted(set(numbers)))) or "—"


def save(name, head, body):
    with (out / name).open("w", encoding="utf-8-sig", newline="") as fp:
        w = csv.writer(fp)
        w.writerow(head.split())
        w.writerows(body)


def yn(x):
    return "是" if x else "否"


def trace(d):
    kind = P[d.cell][3]
    base = [d.cell, d.gn, d.h, d.code, kind, P[d.cell][4]]
    if d.k == "~":
        reason = (
            ("跨报告同分异值" if d.tie else "跨报告冲突未同分")
            if d.conflict
            else ("仅一个候选" if len(d.cc) == 1 else "其他多候选")
        )
        return base + [
            reason,
            len(d.cc),
            d.q.r.id,
            d.s.page,
            str(round(d.s.conf)) + "%",
            d.q.act,
            yn(bool(d.q.q["issue_codes"])),
            yn("evidence_uncertain" in d.flags),
            yn(d.reverse),
            ids(x.r.id for x in d.cc),
            "—",
            "—",
            "—",
            "—",
            P[d.cell][7],
        ]
    if d.k == "?":
        return base + ["仅提示漏提", len(d.cc)] + ["—"] * 12 + [P[d.cell][7]]
    return base + [
        d.stage,
        len(d.cc),
        "—",
        "—",
        "—",
        "—",
        "—",
        "—",
        "—",
        ids(x.r.id for x in d.cc),
        P[d.cell][5],
        ids(r.id for g in d.gs for r in g.runs),
        ids(s.page for s in d.hit or d.ve),
        P[d.cell][6],
        P[d.cell][7],
    ]


rows = [trace(d) for d in D if d.k != "="]
assert len(rows) == 457 and all(len(row) == 21 for row in rows)
assert all(
    sum(len(g.pages) for g in o.G.values())
    == len(set(n for g in o.G.values() for n in g.pages))
    for o in H.values()
)
assert all(
    len(o.guesses) == len(o.S) and all(x[-1] and x[-2] for x in o.checks)
    for o in H.values()
)
assert all(len(o.V[d.code]) > 0 for i, o in H.items() for d in V if d.i == i)
assert all(
    "S04" in s.code and s.g.id in o.block
    for o in H.values()
    for s in o.S
    if s.st == "skipped"
)
assert all(d.s.page == d.conflict["source_page"] for d in V if d.conflict)
assert all(P[d.cell][8] == d.rec[2] for d in D if d.k != "=")
assert all(r[1] not in ("", "序") for r in rows)
save(
    "逐格日志追踪.csv",
    "格号 表单或槽位 字段 数据元代码 变化类型 审核主类 日志证据分类 同字段候选数 采纳调用 采纳页码 模型自评 动作 候选有问题码 引文未精确对应 反转平局后值改变 同字段全部调用 批注页码 对应文书建议调用 同值命中页码 字典基础校验 处理建议",
    rows,
)
lab = []
for i, o in H.items():
    for g in o.G.values():
        ss = [s for s in o.S if s.g == g and "S04" in s.code]
        if not ss:
            continue
        hit = [d.cell for d in U if d.i == i and any(s in d.hit for s in ss)]
        lab.append(
            [
                i,
                ids(g.pages),
                ids(r.id for r in g.runs),
                "序号耗尽" if g.id in o.block else "已核验",
                o.labs.index(g.id) + 1 if g.id in o.labs else "—",
                len(ss),
                sum(F[s.code][4] == "数值型" for s in ss),
                "、".join(F[s.code][3] for s in ss),
                "、".join(hit),
            ]
        )
save(
    "检验组去向.csv",
    "病例表行号 报告页码 建议调用 结果 原槽位 字段数 数值字段数 字段清单 同值且页码相符的补充格",
    lab,
)
print(
    "候选数、最终建议、已回读、审核加注、批注补充",
    sum(len(o.raw) for o in H.values()),
    sum(len(o.S) for o in H.values()),
    len(V),
    len(W),
    len(U),
)
print("日志分类", Counter(r[6] for r in rows))
print("逆转选页改变值", sum(d.reverse for d in V), sum(d.reverse for d in W))
for mode in ["base", "no_report_notes", "no_notes_subgroups"]:
    print(
        mode,
        sum((Counter(x[mode]["pre"]) for x in res.values()), Counter()),
        sum((Counter(x[mode]["post"]) for x in res.values()), Counter()),
        "重现加注候选",
        sum(mode in d.auto for d in W),
    )
print("槽位实验，依次为保留字段、保留数值、找回25项中的数量、挤掉的既有数值")
for j in range(4):
    print([sum(o.what[j][k] for o in H.values()) for k in range(4)])
