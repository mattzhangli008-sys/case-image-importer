from unittest.mock import Mock

import pytest

from app.adapters import AdapterError, BusinessAdapter
from app.config import Settings


def adapter_for(payload):
    adapter = BusinessAdapter(Settings())
    adapter._get_json = Mock(return_value=payload)
    return adapter


@pytest.mark.parametrize("container", [None, "items", "list", "records"])
def test_selects_latest_numeric_version_in_any_order(container):
    records = [
        {"code": "dr1", "version_number": "1.0.10", "form_id": "latest"},
        {"code": "dr1", "version_number": "1.0.2", "form_id": "old"},
        {"dr_code": "dr1", "version_number": "1.0.9"},
        {"code": "other", "version_number": "99.0.0"},
    ]
    for rows in (records, records[::-1]):
        payload = {container: rows} if container else rows
        adapter = adapter_for({"code": 200, "data": payload})
        result = adapter.crf_version({"code": "dr1"})
        assert result == {"code": "dr1", "version_number": "1.0.10", "form_id": "latest"}
        adapter._get_json.assert_called_once_with(
            "http://localhost:18000/api/sys/disease/list", params={"code": "dr1"}
        )


@pytest.mark.parametrize("versions, expected", [
    (["1.99.99", "2.0.0", "1.100.0"], "2.0.0"),
    (["1.9.99", "1.10.0"], "1.10.0"),
    (["1", "1.0.1", "1.0"], "1.0.1"),
])
def test_compares_each_version_component(versions, expected):
    adapter = adapter_for({"data": [{"code": "dr1", "version_number": v} for v in versions]})
    assert adapter.crf_version({"code": "dr1"})["version_number"] == expected


@pytest.mark.parametrize("record", [
    {"version_number": "1.0.2", "form_id": "form1"},
    {"version": "1.0.2", "form_id": "form1"},
])
def test_accepts_single_record_and_version_alias(record):
    result = adapter_for({"code": 200, "data": record}).crf_version({"code": "dr1"})
    assert result["version_number"] == "1.0.2"
    assert result["form_id"] == "form1"


def test_ignores_invalid_versions_when_valid_versions_exist():
    rows = [{"code": "dr1", "version_number": v} for v in [None, "", "bad", "2..0", "3.0-beta", " 1.0.2 "]]
    rows.append({"dr_code": "dr1", "version": "1.0.10", "form_id": "latest"})
    result = adapter_for({"data": rows}).crf_version({"code": "dr1"})
    assert result["version_number"] == "1.0.10"
    assert result["form_id"] == "latest"


@pytest.mark.parametrize("payload, message", [
    ({"data": []}, "当前专病库"),
    ({"data": [{"code": "other", "version_number": "9.0.0"}]}, "当前专病库"),
    ({"data": [{"code": "dr1", "version_number": "invalid"}]}, "有效数字版本号"),
    ({"data": [{"code": "dr1"}]}, "有效数字版本号"),
])
def test_reports_missing_or_invalid_versions(payload, message):
    with pytest.raises(AdapterError, match=message) as error:
        adapter_for(payload).crf_version({"code": "dr1"})
    assert error.value.code == "schema_fetch_failed"
