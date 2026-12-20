"""Deterministic CRF catalog, serialization and verification. No model paths."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from .write_plan import row_key

IDENTITY_FIELDS = {"case_no", "id", "_id", "case_id", "case_status", "del_token", "create_id", "update_id", "create_time", "update_time", "uid"}


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def unwrap(payload: Any, key: str = "") -> Any:
    while isinstance(payload, dict):
        if payload.get("code") is not None and str(payload["code"]) not in {"0", "200"}:
            raise ValueError("业务接口返回错误码 " + str(payload["code"]))
        if payload.get("error") not in (None, "", [], {}):
            raise ValueError("业务接口返回错误")
        if "data" not in payload:
            break
        payload = payload["data"]
    return payload.get(key, payload) if key and isinstance(payload, dict) else payload


def build_snapshot(version: dict, schema: Any, template: Any, dictionary: Any, *, rules=None) -> dict:
    hashes = [digest(schema), digest(template), digest(dictionary)]
    snapshot = {
        "dr_code": str(version.get("code") or version.get("dr_code") or ""),
        "version_number": str(version.get("version_number") or version.get("version") or "unknown"),
        "form_id": version.get("form_id"), "crf_update_time": version.get("crf_update_time") or version.get("update_time"),
        "schema_hash": hashes[0], "template_hash": hashes[1], "dict_hash": hashes[2], "snapshot_hash": digest(hashes),
        "schema": schema, "template": template, "dict": dictionary,
    }
    if rules is None and isinstance(template, dict):
        rules = template.get("import_rules")
    if rules is not None:
        snapshot.update(import_rules=rules, snapshot_hash=digest([*hashes, digest(rules)]))
        snapshot["element_map"] = {f["element_id"]: f["field_id"] for f in normalize_fields(snapshot) if "policy" in f}
    return snapshot


def entries(node):
    if isinstance(node, list):
        return [x for x in node if isinstance(x, dict)]
    if isinstance(node, dict):
        return [{"code": k, **v} for k, v in node.items() if isinstance(v, dict)]
    return []


def normalize_fields(snapshot: dict) -> list[dict]:
    template = snapshot.get("template") or {}
    roots = entries(template.get("properties", []) if isinstance(template, dict) else template)
    # Support a standalone form node as well as the deployed list of forms.
    if isinstance(template, dict) and isinstance(template.get("properties"), dict) and template["properties"].get("code"):
        roots = [template["properties"]]
    dictionary = snapshot.get("dict") or []
    if isinstance(dictionary, dict):
        dictionary = dictionary.get("items", []) if "items" in dictionary else [{"dict_code": k, "items": v} for k, v in dictionary.items()]
    dictionaries = {}
    for item in dictionary:
        if not isinstance(item, dict) or not item.get("dict_code"):
            continue
        ref = str(item["dict_code"])
        # Later definitions overwrite earlier ones in API response order.
        dictionaries[ref] = item.get("items", [1])
    schema_nodes = {}
    def index_schema(node):
        if not isinstance(node, dict):
            return
        for code, definition in node.get("properties", {}).items():
            if code in schema_nodes and schema_nodes[code] != definition:
                raise ValueError("schema 字段 ID 歧义: " + str(code))
            schema_nodes[code] = definition
            index_schema(definition)
        if isinstance(node.get("items"), dict):
            index_schema(node["items"])
    index_schema(snapshot.get("schema"))
    result = []
    groups = {}
    def walk(nodes, form=None, path=(), parent=None):
        for node in nodes:
            code = str(node.get("code") or "")
            name = str(node.get("name") or node.get("label") or code)
            children = entries(node.get("properties") or node.get("children"))
            kind = node.get("data_type") or ""
            is_group = bool(children) or node.get("show_type") == "group" or node.get("is_group") == "Y"
            if is_group:
                group = {**node, "code": code, "name": name}
                groups[code] = group
                next_parent = group if kind == "array" else parent
                walk(children, form or group, (*path, name), next_parent)
                continue
            if not code or code in IDENTITY_FIELDS or code.endswith("_seq") or str(node.get("ref_code", "")).endswith("_seq") or node.get("formula_code") or node.get("dynamic_formula"):
                continue
            if node.get("show_type") in {"img", "file", "image"}:
                continue
            if schema_nodes and code not in schema_nodes:
                raise ValueError("模板字段未在 schema 中定义: " + code)
            schema = schema_nodes.get(code, {})
            form_code = str((form or {}).get("code") or node.get("form_code") or "")
            ref = str(node.get("ref_id") or node.get("dict_code") or code)
            # Deployed array templates store ref_id as parent.field, while
            # their dictionaries are keyed by the actual child code.
            if ref not in dictionaries and ref == str((parent or {}).get("code")) + "." + code:
                ref = code
            options = [{"key": str(x["key"]), "label": str(x.get("value", x.get("label", "")))} for x in dictionaries.get(ref, []) if isinstance(x, dict) and "key" in x]
            if kind == "enum" and not options:
                raise ValueError("枚举字典缺失: " + code)
            if kind == "enum" and schema.get("oneOf"):
                keys = {str(x["const"]) for x in schema["oneOf"] if "const" in x}
                if keys != {x["key"] for x in options}:
                    raise ValueError("schema 与字典选项不一致: " + code)
            result.append({**schema, **node, "field_id": code, "label": name, "form_code": form_code,
                           "form_path": [*path, *([str(node["item_belong"])] if node.get("item_belong") and str(node["item_belong"]) not in path else []), name], "schema": schema, "options": options,
                           "repeat_group": parent.get("code") if parent else None,
                           "repeat_mode": ("column_auto" if parent.get("show_type") == "coll" else "group_auto") if parent else "flat",
                           "parent_definition": parent})
    walk(roots)
    if not result:
        raise ValueError("CRF 未提供可写字段")
    ids = [x["field_id"] for x in result]
    if len(ids) != len(set(ids)):
        raise ValueError("CRF 模板包含重复字段 ID")
    if "import_rules" in snapshot:
        from .template_rules import compile_rules
        compile_rules(snapshot, result)
    return result


def field_index(snapshot: dict) -> dict[str, dict]:
    return {x["field_id"]: x for x in normalize_fields(snapshot)}


def plain_value(value):
    while isinstance(value, dict) and "value" in value:
        value = value["value"]
    return value


def is_null_value(value):
    value = plain_value(value)
    return value is None or isinstance(value, str) and value.strip().lower() == "null"


def validate_value(field: dict, value: Any, dictionary: Any = None) -> tuple[Any, str | None]:
    # Values read from the business API and values returned from a previous
    # validation pass can already use the CRF's {"value": ...} wrapper.
    # Unwrap before validating the underlying scalar, then serialize it once
    # below. This keeps repeated validation idempotent for unit-bearing fields.
    while isinstance(value, dict) and "value" in value:
        if field.get("options") and ("key" in value or "label" in value):
            return None, "enum_unmapped"
        if value.get("unit") is not None and str(value["unit"]) != str(field.get("unit")):
            return None, "type_invalid"
        value = value["value"]
    if is_null_value(value) or isinstance(value, str) and (not value.strip() or value.strip() in {"未提及", "未识别", "未知", "N/A"}):
        return None, "type_invalid"
    show = str(field.get("show_type") or "").lower()
    kind = field.get("data_type") or field.get("format") or field.get("type") or "string"
    # The deployed CRF metadata can describe a date picker as a string even
    # though the update API enforces a date. Prefer the concrete UI control.
    if show in {"date", "date-time"}:
        kind = show
    schema = field.get("schema", {})
    try:
        if kind == "enum" or field.get("options"):
            options = field.get("options", [])
            multi = show in {"checkbox", "multiselect", "multi_select", "select-multiple", "select_multiple", "multiple_select", "select-multi", "select_multiple"}
            if show not in {"radio", "select", "single_select", "select-single", "select_single"} and not multi:
                return None, "type_invalid"
            values = value if isinstance(value, list) else ([x.strip() for x in str(value).split(",")] if multi and isinstance(value, str) else [value])
            if not values or not multi and len(values) != 1:
                return None, "enum_unmapped"
            mapped = []
            for raw in values:
                # Models sometimes echo the catalog entry. Never trust a key
                # paired with another option's label, even for a multi-select.
                if isinstance(raw, dict):
                    if set(raw) != {"key", "label"} or type(raw["key"]) not in (str, int):
                        return None, "enum_unmapped"
                    matches = [x for x in options if str(raw["key"]) == x["key"]]
                    if len(matches) != 1 or raw["label"] != matches[0]["label"]:
                        return None, "enum_unmapped"
                    raw = matches[0]["key"]
                exact = [x["key"] for x in options if str(raw) == x["key"]]
                matches = exact or [x["key"] for x in options if str(raw).strip() == x["label"]]
                if len(matches) != 1:
                    return None, "enum_unmapped"
                mapped.append(matches[0])
            value = ",".join(dict.fromkeys(mapped)) if multi else mapped[0]
        elif kind in {"number", "integer", "float", "decimal"}:
            if isinstance(value, bool):
                return None, "type_invalid"
            number = Decimal(str(plain_value(value)))
            if not number.is_finite() or kind == "integer" and number % 1:
                return None, "type_invalid"
            constraints = field.get("input_constrains") or field.get("input_constraints") or {}
            if isinstance(constraints, str):
                constraints = json.loads(constraints)
            low, high = schema.get("minimum"), schema.get("maximum")
            if isinstance(constraints, list) and len(constraints) == 2:
                low, high = constraints
            if isinstance(constraints, dict):
                low, high = constraints.get("min", low), constraints.get("max", high)
                if constraints.get("precision") is not None and max(0, -number.as_tuple().exponent) > int(constraints["precision"]):
                    return None, "type_invalid"
            if low is not None and number < Decimal(str(low)) or high is not None and number > Decimal(str(high)):
                return None, "type_invalid"
            value = int(number) if number % 1 == 0 else float(number)
        elif kind in {"date", "date-time", "datetime"}:
            text = str(plain_value(value)).strip()
            if kind == "date":
                # Some form serializers encode a date picker as midnight ISO datetime.
                date_text = text[:10] if re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]00:00:00(?:\.0+)?", text) else text
                if datetime.strptime(date_text, "%Y-%m-%d").strftime("%Y-%m-%d") != date_text:
                    return None, "type_invalid"
                value = date_text
            else:
                fmt = "%Y-%m-%d %H:%M:%S"
                if datetime.strptime(text, fmt).strftime(fmt) != text:
                    return None, "type_invalid"
                value = text
        elif kind == "boolean":
            if not isinstance(value, bool):
                return None, "type_invalid"
        elif kind in {"string", "text"}:
            if not isinstance(value, str):
                return None, "type_invalid"
            if len(value) < schema.get("minLength", 0) or schema.get("maxLength") is not None and len(value) > schema["maxLength"]:
                return None, "type_invalid"
            if schema.get("pattern") and not re.search(schema["pattern"], value):
                return None, "type_invalid"
        else:
            return None, "type_invalid"
    except (ValueError, TypeError, InvalidOperation, OverflowError):
        return None, "type_invalid"
    return ({"value": value} if field.get("has_unit") in (True, "Y") else value), None


class FieldDependencyError(ValueError):
    def __init__(self, candidate, message):
        self.candidate = candidate
        super().__init__(message + ": " + candidate["field_id"])


def resolve_position(field, item, current, positions):
    """A configured key must also agree with the last verified array slot."""
    parent = field["repeat_group"]
    key = row_key(parent, item)
    index = positions.get(key)
    keys = field.get("key_fields")
    if not keys:
        return index
    ref = item.get("occurrence_id")
    if not ref:
        raise ValueError("缺少实例编号")
    rows = current.get("values", {}).get(parent) or []
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("实例列表结构无效")
    matches = []
    for i, row in enumerate(rows):
        parts = [plain_value(row.get(k)) for k in keys]
        if any(p is None or not str(p).strip() for p in parts):
            continue
        identity = str(parts[0]) if len(keys) == 1 else canonical_json(list(map(str, parts)))
        if identity == ref:
            matches.append(i)
    if len(matches) > 1 or index is not None and index < len(rows) and matches != [index]:
        raise ValueError("实例编号重复或原位置已变化")
    if matches and index is not None and matches[0] != index:
        raise ValueError("实例位置已变化")
    return matches[0] if matches else index


def build_changes(fields: dict, final: list[dict], current: dict, occurrences: dict | None = None, *, check_dependencies: bool = True) -> tuple[dict, dict]:
    """Append once per target/group; known task occurrences are edited in place."""
    changes, rows, positions = {}, {}, dict(occurrences or {})
    representatives = {}
    for candidate in final:
        definition = fields[candidate["field_id"]]
        if definition.get("projection_only") or definition.get("policy", {}).get("role") == "derived":
            raise FieldDependencyError(candidate, "只读字段禁止提交")
        value, error = validate_value(definition, candidate["final_value"])
        if error:
            raise ValueError("字段值写入前校验失败: " + candidate["field_id"])
        parent = definition.get("repeat_group")
        if parent:
            key = row_key(parent, candidate)
            representatives.setdefault(key, candidate)
            if definition.get("match") == "explicit" and not candidate.get("occurrence_id"):
                raise ValueError("未确定实例编号")
            index = resolve_position(definition, candidate, current, positions)
            if index is not None:
                positions[key] = index
            row = rows.setdefault(parent, {}).setdefault(key, {})
            code = definition["field_id"]
            if code in row and not same_value(definition, row[code], value):
                raise ValueError("同一实例存在冲突值: " + code)
            row[code] = value
        else:
            changes[definition["field_id"]] = value
    for parent, report_rows in rows.items():
        definition = next(x["parent_definition"] for x in fields.values() if x.get("repeat_group") == parent)
        existing = current.get("values", {}).get(parent)
        if existing in (None, ""):
            existing = []
        if not isinstance(existing, list) or any(not isinstance(x, dict) for x in existing):
            raise ValueError("自增组原值结构无效: " + parent)
        existing = [dict(x) for x in existing]
        # Legacy CRF records may store date pickers as midnight datetimes even
        # though the update API requires date-only strings. Normalize those
        # known child fields before preserving existing rows in a full-array
        # update; otherwise a new row can be rejected because of old values.
        for row in existing:
            for child in entries(definition.get("properties")):
                child_code = str(child.get("code") or "")
                field = fields.get(child_code)
                if not field or child_code not in row:
                    continue
                if str(field.get("show_type") or "").lower() not in {"date", "date-time"}:
                    continue
                normalized, error = validate_value(field, row[child_code])
                if not error:
                    row[child_code] = normalized
        for occurrence_key, row in report_rows.items():
            index = positions.get(occurrence_key, len(existing))
            if index < 0 or index > len(existing):
                raise ValueError("自增组实例位置已变化")
            if definition.get("show_type") == "coll" and index == len(existing):
                seq = next((x for x in entries(definition.get("properties")) if str(x.get("ref_code", "")).endswith("_seq")), None)
                if not seq:
                    raise ValueError("列自增缺少序号定义")
                key = str(seq["ref_code"]).split(".")[-1]
                used = {str(x.get(key)) for x in existing}
                option = next((x["key"] for x in sorted(seq.get("items", []), key=lambda item: int(item.get("sort", 0)) if str(item.get("sort", "0")).isdigit() else 0) if str(x.get("key")) not in used), None)
                if option is None:
                    raise ValueError("列自增没有可用序号")
                row[key] = option
            elif definition.get("show_type") != "coll":
                seq = next((x for x in entries(definition.get("properties")) if str(x.get("ref_code", "")).endswith("_seq")), None)
                if seq:
                    key = str(seq["ref_code"]).split(".")[-1]
                    used = {str(x.get(key)) for x in existing}
                    prior = existing[index].get(key) if index < len(existing) else None
                    option = prior if prior is not None else next((x["key"] for x in sorted(seq.get("items", []), key=lambda item: int(item.get("sort", 0)) if str(item.get("sort", "0")).isdigit() else 0) if str(x.get("key")) not in used), None)
                    if option is None:
                        raise ValueError("自增组没有可用序号")
                    row[key] = existing[index].get(key, option) if index < len(existing) else option
            representative = representatives[occurrence_key]
            config = fields[representative["field_id"]]
            if check_dependencies and representative.get("mapped_by") == "source_row":
                merged = {**(existing[index] if index < len(existing) else {}), **row}
                anchor = representative.get("row_anchor")
                if required_fields_missing(definition, merged) or (anchor and is_null_value(merged.get(anchor))):
                    raise FieldDependencyError(representative, "缺少必填字段或原文对象")
            if check_dependencies and config.get("match") == "explicit":
                merged = {**(existing[index] if index < len(existing) else {}), **row}
                keys = config["key_fields"]
                if keys:
                    parts = ["" if is_null_value(merged.get(k)) else str(plain_value(merged[k])) for k in keys]
                    ref = parts[0] if len(parts) == 1 else canonical_json(parts)
                    if not all(parts) or row_key(parent, {"occurrence_id": ref}) != occurrence_key:
                        raise FieldDependencyError(representative, "实例键不完整或不一致")
                link = config.get("parent_link")
                if (link and not plain_value(merged.get(link)) or
                        not any(validate_value(fields[k], merged.get(k))[1] is None for k in config["fact_fields"])):
                    raise FieldDependencyError(representative, "缺少有效事实或父关联")
            if index == len(existing):
                existing.append(row)
            else:
                existing[index].update(row)
            positions[occurrence_key] = index
        changes[parent] = existing
    if not check_dependencies:
        return changes, positions
    # Dependency checks use the candidate row for repeat groups, the merged
    # scalar values otherwise; absence never means permission to ignore one.
    for candidate in final:
        definition = fields[candidate["field_id"]]
        dependencies = definition.get("depend_on") or []
        if isinstance(dependencies, dict):
            dependencies = [dependencies]
        parent = definition.get("repeat_group")
        values = {**current.get("values", {}), **changes}
        if parent:
            occurrence_key = row_key(parent, candidate)
            values.update(changes[parent][positions[occurrence_key]])
        for condition in dependencies:
            if not isinstance(condition, dict) or not condition.get("field_code") or "value" not in condition:
                raise FieldDependencyError(candidate, "字段依赖配置无法确定")
            expected = condition["value"]
            actual = plain_value(values.get(condition["field_code"]))
            expected_values = expected if isinstance(expected, list) else [expected]
            if str(actual) not in {str(x) for x in expected_values}:
                raise FieldDependencyError(candidate, "字段依赖条件未满足")
    return changes, positions


def required_fields_missing(parent_definition: dict, row: dict) -> list[str]:
    """Return missing required children without making partial rows unwritable."""
    missing = []
    for child in entries(parent_definition.get("properties")):
        child_code = str(child.get("code", ""))
        system_sequence = str(child.get("ref_code", "")).endswith("_seq")
        if child.get("required") not in (True, "Y") or system_sequence or child_code.endswith("_seq"):
            continue
        value = plain_value(row.get(child_code))
        if (child_code not in row or value is None or isinstance(value, str) and
                value.strip() in {"", "未提及", "未识别", "未知", "N/A", "null"} or value in ([], {})):
            missing.append(child_code)
    return missing


def same_value(field: dict, expected, actual) -> bool:
    left, right = plain_value(expected), plain_value(actual)
    kind = str(field.get("show_type") or "").lower()
    if kind not in {"date", "date-time"}:
        kind = field.get("data_type") or field.get("format") or field.get("type")
    if kind in {"number", "integer", "float", "decimal"}:
        try:
            return not isinstance(right, bool) and Decimal(str(left)).is_finite() and Decimal(str(left)) == Decimal(str(right))
        except (ValueError, InvalidOperation, TypeError):
            return False
    if kind in {"date", "date-time", "datetime"}:
        converted, error = validate_value(field, right)
        if error:
            return False
        right = plain_value(converted)
    if field.get("options"):
        converted, error = validate_value(field, right)
        if error:
            return False
        right = plain_value(converted)
        if field.get("show_type") in {"checkbox", "multiselect", "multi_select", "select-multiple", "select_multiple", "multiple_select"}:
            return set(str(left).split(",")) == set(str(right).split(","))
    return left == right
