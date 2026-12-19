"""Compile a versioned template attachment into the live CRF field catalog."""
from __future__ import annotations

from graphlib import TopologicalSorter
import json
import os
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Names = Annotated[list[Name], Field(min_length=1)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Condition(Strict):
    field: Name
    value: str | int | bool | float


class Element(Strict):
    record: Name
    role: Literal["fact", "key", "date", "source", "raw", "link", "context", "derived"]
    data_type: Name
    concept: list[Name] = []
    exclude: list[Name] = []
    allowed_sources: list[Name] = []
    assertion: Name | None = None
    date_role: Name | None = None
    unit: Name | None = None
    raw_field: Name | None = None
    dependencies: list[Condition] = []
    shared_evidence: Name | None = None
    conflict_group: Name | None = None
    exact: bool = False


class Record(Strict):
    match: Literal["scalar", "explicit"]
    facts: Names
    keys: list[Name] = []
    parent: Name | None = None
    parent_link: Name | None = None


class Table(Strict):
    separator: Literal["\t", "|", ","]
    key_columns: Names
    value_columns: dict[Name, Name] = Field(min_length=1)
    history_columns: list[Name] = []


class Topic(Strict):
    triggers: Names
    fields: Names
    table: Table | None = None


class Rules(Strict):
    version: Name
    dr_code: Name
    version_number: Name
    records: dict[Name, Record] = Field(min_length=1)
    fields: dict[Name, Element] = Field(min_length=1)
    topics: dict[Name, Topic] = {}
    # Source element -> scalar destination. Only single-instance projection is supported.
    projections: dict[Name, Name] = {}


def attachment(template, code):
    embedded = template.get("import_rules") if isinstance(template, dict) else None
    path = os.getenv("IMPORT_RULES_FILE")
    if not path:
        return embedded
    try:
        registry = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError("模板规则附件无法读取") from exc
    if not isinstance(registry, dict):
        raise ValueError("模板规则附件应按专病库代码索引")
    if code not in registry:
        return embedded
    if embedded is not None and embedded != registry[code]:
        raise ValueError("平台规则与模板附件不一致")
    if not isinstance(registry[code], dict):
        raise ValueError("模板规则缺失")
    return registry[code]


def compile_rules(snapshot, catalog):
    from .crf import validate_value, plain_value
    rules = Rules.model_validate(snapshot["import_rules"])
    if (rules.dr_code, rules.version_number) != (snapshot["dr_code"], snapshot["version_number"]):
        raise ValueError("模板规则与项目或版本不匹配")
    elements = {}
    for field in catalog:
        key = field.get("element_id") or field.get("data_element_id") or field["field_id"]
        if key in elements:
            raise ValueError(f"数据元标识符重复 {key}")
        elements[key] = field
        field["element_id"] = key
        field["rules_version"] = rules.version
    if set(rules.fields) - elements.keys():
        raise ValueError(f"模板规则引用未知数据元 {sorted(set(rules.fields) - elements.keys())}")

    def lookup(key, record=None):
        spec = rules.fields.get(key)
        if not spec or record and spec.record != record:
            raise ValueError(f"未定义或跨记录引用 {key}")
        return elements[key]["field_id"]

    parents = {}
    graph = {}
    for key, spec in rules.fields.items():
        field = elements[key]
        record = rules.records.get(spec.record)
        parent = field.get("repeat_group")
        if (not record or bool(parent) != (record.match == "explicit")
                or parents.setdefault(spec.record, parent) != parent):
            raise ValueError(f"记录类型或重复组不匹配 {key}")
        if spec.data_type != (field.get("data_type") or field.get("type") or "string"):
            raise ValueError(f"数据元类型不匹配 {key}")
        if spec.unit and field.get("unit") != spec.unit:
            raise ValueError(f"单位不匹配 {key}")
        policy = spec.model_dump(exclude_none=True, exclude_defaults=True)
        if spec.raw_field:
            policy["raw_field"] = lookup(spec.raw_field, spec.record)
            raw = rules.fields[spec.raw_field]
            if raw.role != "raw" or raw.data_type not in {"string", "text"}:
                raise ValueError(f"原文引用不兼容 {key}")
        deps = field.get("depend_on") or []
        if not isinstance(deps, (dict, list)):
            raise ValueError(f"依赖配置不合法 {key}")
        deps = [deps] if isinstance(deps, dict) else list(deps)
        if any(not isinstance(d, dict) or not isinstance(d.get("field_code"), str)
               or "value" not in d for d in deps):
            raise ValueError(f"依赖配置不合法 {key}")
        for dep in spec.dependencies:
            lookup(dep.field)
            if elements[dep.field].get("repeat_group") and rules.fields[dep.field].record != spec.record:
                raise ValueError("条件依赖不能跨实例")
            value, error = validate_value(elements[dep.field], dep.value)
            if error:
                raise ValueError("依赖条件值与字段类型不匹配")
            deps.append({"field_code": lookup(dep.field), "value": plain_value(value)})
        field.update(policy=policy, depend_on=deps)
        graph[field["field_id"]] = [d["field_code"] for d in deps]
    tuple(TopologicalSorter(graph).static_order())
    tuple(TopologicalSorter({name: [r.parent] if r.parent else [] for name, r in rules.records.items()}).static_order())
    used = set()
    for name, record in rules.records.items():
        if len(set(record.keys)) != len(record.keys):
            raise ValueError(f"实例键重复 {name}")
        if record.match == "explicit" and not record.keys:
            raise ValueError(f"缺少稳定实例键 {name}")
        if name not in parents or parents[name] and parents[name] in used:
            raise ValueError(f"记录与重复组对应不唯一 {name}")
        used.add(parents[name])
        if bool(record.parent) != bool(record.parent_link) or record.parent and record.parent not in parents:
            raise ValueError(f"父记录配置错误 {name}")
        if record.parent_link:
            lookup(record.parent_link, name)
            if rules.fields[record.parent_link].role != "link":
                raise ValueError("父记录引用类型错误")
        facts = [lookup(k, name) for k in record.facts]
        keys = [lookup(k, name) for k in record.keys]
        if any(rules.fields[k].role != "key" for k in record.keys) or keys and not parents[name]:
            raise ValueError(f"实例键不合法 {name}")
        for field in catalog:
            if field.get("policy", {}).get("record") == name:
                field.update(fact_fields=facts, key_fields=keys, match=record.match)
                if record.parent_link:
                    field["parent_link"] = lookup(record.parent_link)
            elif parents[name] and field.get("repeat_group") == parents[name]:
                raise ValueError(f"重复组缺少字段规则 {field['element_id']}")
    for topic in rules.topics.values():
        for key in topic.fields:
            lookup(key)
        if topic.table:
            table = topic.table
            columns = [*table.value_columns, *table.history_columns]
            if len(set(table.key_columns)) != len(table.key_columns) or set(table.key_columns).intersection(table.history_columns):
                raise ValueError("表格键列不能重复或来自历史列")
            if len(columns) != len(set(columns)) or not set(table.value_columns.values()) <= set(topic.fields):
                raise ValueError("表格列冲突或目标不在主题范围")
    for src, dst in rules.projections.items():
        lookup(src)
        lookup(dst)
        if (not elements[src].get("repeat_group") or elements[dst].get("repeat_group") or rules.fields[src].data_type != rules.fields[dst].data_type
                or elements[src].get("unit") != elements[dst].get("unit")):
            raise ValueError("兼容投影类型不匹配")
        elements[dst]["projection_only"] = True
    if len(set(rules.projections.values())) != len(rules.projections):
        raise ValueError("多个来源不能同时投影到同一字段")
