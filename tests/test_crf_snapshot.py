import json
from unittest.mock import Mock

import pytest

from app.adapters import AdapterError, BusinessAdapter
from app.config import Settings
from app.crf import build_snapshot, canonical_json, digest, normalize_fields, unwrap


def test_hash_is_stable_for_object_key_order_but_preserves_array_order():
    assert digest({"a": 1, "b": 2}) == digest({"b": 2, "a": 1})
    assert digest([1, 2]) != digest([2, 1])
    assert canonical_json({"中文": "值"}) == '{"中文":"值"}'


def test_build_snapshot_and_normalize_form_fields():
    snapshot = build_snapshot(
        {"code": "dr1", "version_number": "3", "form_id": "form1"},
        {"properties": {"age": {"type": "number"}}},
        {"properties": {"code": "form1", "name": "基本信息", "children": [
            {"code": "age", "name": "年龄", "data_type": "number", "show_type": "number"}
        ]}},
        [],
    )
    assert snapshot["snapshot_hash"] == digest([snapshot["schema_hash"], snapshot["template_hash"], snapshot["dict_hash"]])
    fields = normalize_fields(snapshot)
    assert fields[0]["field_id"] == "age"
    assert fields[0]["form_path"] == ["基本信息", "年龄"]


def test_duplicate_field_ids_are_rejected():
    snapshot = build_snapshot({}, {}, {"properties": [{"code":"form1", "name":"Form", "children": [
        {"code": "x", "data_type": "string"}, {"code": "x", "data_type": "string"}
    ]}]}, [])
    with pytest.raises(ValueError, match="重复字段 ID"):
        normalize_fields(snapshot)


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("later_options", [
    [{"key": "0", "value": "不同含义"}],
    [{"key": "2", "value": "其他选项"}],
])
def test_duplicate_dictionary_uses_last_definition(wrapped, later_options):
    dictionaries = [
        {"dict_code": "pathMetastasisMark", "items": [{"key": "0", "value": "否"}]},
        {"dict_code": "other", "items": [{"key": "X", "value": "独立字典"}]},
        {"dict_code": "pathMetastasisMark", "items": later_options},
    ]
    snapshot = build_snapshot({}, {}, {"properties": [{
        "code": "form", "name": "病理", "children": [
            {"code": "mark", "ref_id": "pathMetastasisMark", "data_type": "enum"},
            {"code": "other", "data_type": "enum"},
        ],
    }]}, {"items": dictionaries} if wrapped else dictionaries)
    fields = normalize_fields(snapshot)
    assert fields[0]["options"] == [{"key": item["key"], "label": item["value"]} for item in later_options]
    assert fields[1]["options"] == [{"key": "X", "label": "独立字典"}]
    assert snapshot["dict"] == ({"items": dictionaries} if wrapped else dictionaries)


def test_last_dictionary_still_must_match_schema():
    snapshot = build_snapshot({}, {"properties": {"mark": {"oneOf": [{"const": "0"}]}}},
        {"properties": [{"code": "form", "children": [
            {"code": "mark", "ref_id": "pathMetastasisMark", "data_type": "enum"},
        ]}]}, [
            {"dict_code": "pathMetastasisMark", "items": [{"key": "0", "value": "否"}]},
            {"dict_code": "pathMetastasisMark", "items": [{"key": "1", "value": "是"}]},
        ])
    with pytest.raises(ValueError, match="schema 与字典选项不一致: mark"):
        normalize_fields(snapshot)


def test_unwrap_checks_business_code():
    assert unwrap({"code": 200, "data": {"schema_info": {"a": 1}}}, "schema_info") == {"a": 1}
    with pytest.raises(ValueError, match="错误码"):
        unwrap({"code": 500, "data": {}}, "")


@pytest.mark.parametrize("version_fields", [
    {"version_number": "v1.0.2", "version": "release-2"},
    {"version": "1.0-beta"},
])
def test_invalid_version_error_includes_raw_values_and_missing_fields(version_fields):
    adapter = BusinessAdapter(Settings())
    adapter._get_json = Mock(return_value={"code": 200, "data": [
        {"code": "dr1", **version_fields, "patient_name": "PRIVATE-PATIENT"},
    ]})
    with pytest.raises(AdapterError) as error:
        adapter.crf_version({"code": "dr1"})
    assert error.value.code == "schema_fetch_failed"
    message, detail = str(error.value).split("；", 1)
    assert "有效数字版本号" in message
    detail = json.loads(detail)
    assert detail["请求专病库code"] == "dr1"
    assert detail["返回版本记录"] == [{
        "code": "dr1", "dr_code": "<缺失>",
        "version_number": version_fields.get("version_number", "<缺失>"),
        "version": version_fields.get("version", "<缺失>"),
    }]
    assert "PRIVATE-PATIENT" not in str(error.value)


@pytest.mark.parametrize("version_fields", [
    {"version_number": None}, {"version_number": ""},
    {"version_number": "  "}, {},
])
def test_single_unversioned_record_can_load_live_snapshot(version_fields):
    adapter = BusinessAdapter(Settings())
    adapter._get_json = Mock(return_value={"code": 200, "data": [
        {"code": "gc", "form_id": "form1", **version_fields},
    ]})
    adapter._get_project_json = Mock(side_effect=[
        {"data": {"schema_info": {"properties": {"age": {"type": "number"}}}}},
        {"data": {"template_json": {"properties": []}}},
        {"data": {"dict": []}},
    ])
    snapshot = adapter.crf_snapshot({"code": "gc"})
    assert snapshot["dr_code"] == "gc"
    assert snapshot["version_number"] == "unknown"
    assert snapshot["form_id"] == "form1"
    assert snapshot["snapshot_hash"]


def test_unversioned_snapshots_detect_changes_by_content_hash():
    old = build_snapshot({"code": "gc", "version_number": None},
                         {"properties": {"age": {"type": "number"}}}, {}, [])
    new = build_snapshot({"code": "gc", "version_number": None},
                         {"properties": {"age": {"type": "string"}}}, {}, [])
    assert old["version_number"] == new["version_number"] == "unknown"
    assert old["snapshot_hash"] != new["snapshot_hash"]


def test_multiple_unversioned_records_remain_ambiguous():
    adapter = BusinessAdapter(Settings())
    adapter._get_json = Mock(return_value={"data": [
        {"code": "gc", "version_number": None, "form_id": "first"},
        {"code": "gc", "version_number": None, "form_id": "second"},
    ]})
    with pytest.raises(AdapterError, match="有效数字版本号"):
        adapter.crf_version({"code": "gc"})


def test_valid_numeric_version_is_preferred_to_unversioned_records():
    adapter = BusinessAdapter(Settings())
    adapter._get_json = Mock(return_value={"data": [
        {"code": "gc", "version_number": None},
        {"code": "gc", "version_number": "1.0.2"},
        {"code": "gc", "version_number": "1.0.10"},
    ]})
    assert adapter.crf_version({"code": "gc"})["version_number"] == "1.0.10"


def test_unmatched_version_error_shows_returned_codes_and_versions():
    adapter = BusinessAdapter(Settings())
    adapter._get_json = Mock(return_value={"data": {"records": [
        {"code": "other", "version_number": "1.0.2"},
        {"dr_code": "another", "version": "2.0.0"},
    ]}})
    with pytest.raises(AdapterError) as error:
        adapter.crf_version({"code": "dr1"})
    detail = json.loads(str(error.value).split("；", 1)[1])
    assert detail["返回版本记录"][0]["version_number"] == "1.0.2"
    assert detail["返回版本记录"][1]["dr_code"] == "another"


def test_version_selection_still_uses_numeric_components():
    adapter = BusinessAdapter(Settings())
    adapter._get_json = Mock(return_value={"data": [
        {"code": "dr1", "version_number": "1.0.2"},
        {"code": "dr1", "version_number": "1.0.10"},
        {"code": "other", "version_number": "9.0.0"},
    ]})
    assert adapter.crf_version({"code": "dr1"})["version_number"] == "1.0.10"


def test_snapshot_version_change_error_shows_before_and_after():
    adapter = BusinessAdapter(Settings())
    adapter.crf_version = Mock(side_effect=[
        {"version_number": "1.0.2", "form_id": "form1"},
        {"version_number": "1.0.3", "form_id": "form1"},
    ])
    adapter._get_project_json = Mock(side_effect=[
        {"data": {"schema_info": {"properties": {}}}},
        {"data": {"template_json": {"properties": []}}},
        {"data": {"dict": []}},
    ])
    with pytest.raises(AdapterError) as error:
        adapter.crf_snapshot({"code": "dr1"})
    assert error.value.code == "schema_changed"
    detail = json.loads(str(error.value).split("；", 1)[1])
    assert detail["下载前"]["version_number"] == "1.0.2"
    assert detail["下载后"]["version_number"] == "1.0.3"
