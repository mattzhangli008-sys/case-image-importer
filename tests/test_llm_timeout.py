import copy
import json
from unittest.mock import patch

import httpx
import pytest

from app.ai import LLMClient, LLMError, compact_ocr
from app.config import Settings


def test_request_keeps_all_page_text_but_drops_duplicate_ocr_details():
    ocr = {"text": "第一页\n第二页", "pages": [
        {"page": 1, "text": "第一页", "details": [{"box": [1, 2], "text": "第一页"}]},
        {"page": 2, "text": "第二页", "details": [{"text": "第二页"}]},
    ]}
    inputs = {"ocr": ocr, "fields": [{"field_id": "age"}], "issues": ["conflict"]}
    original = copy.deepcopy(inputs)
    response = httpx.Response(200, request=httpx.Request("POST", "http://llm/v1/chat/completions"),
                              json={"choices": [{"message": {"content": '{"candidates": []}'}}]})
    with patch("app.ai.httpx.post", return_value=response) as post:
        LLMClient(Settings(llm_model="test")).propose("dispute", inputs)
    sent = json.loads(post.call_args.kwargs["json"]["messages"][1]["content"])
    assert sent["ocr"] == {"pages": [{"page": 1, "text": "第一页"}, {"page": 2, "text": "第二页"}]}
    assert sent["fields"] == inputs["fields"]
    assert sent["issues"] == inputs["issues"]
    assert inputs == original
    assert post.call_args.kwargs["timeout"].read == 600
    assert post.call_args.kwargs["timeout"].connect == 15


@pytest.mark.parametrize("ocr", [{"text": "only text"}, {"text": "fallback", "pages": [{"page": 1}]}])
def test_ocr_without_complete_page_text_retains_fallback(ocr):
    assert compact_ocr(ocr) == ocr


@pytest.mark.parametrize("timeout", [420, 1800, 3600])
def test_timeout_is_distinct_from_http_failure_and_honors_configuration(timeout):
    client = LLMClient(Settings(llm_model="test", llm_timeout_sec=timeout))
    with patch("app.ai.httpx.post", side_effect=httpx.ReadTimeout("private request details")) as post:
        with pytest.raises(LLMError) as error:
            client.propose("dispute", {})
    assert error.value.code == "ai_request_timeout"
    assert str(timeout) in str(error.value)
    assert "private request details" not in str(error.value)
    assert post.call_count == 1
    assert post.call_args.kwargs["timeout"].read == timeout
    response = httpx.Response(401, request=httpx.Request("POST", "http://llm/v1/chat/completions"))
    with patch("app.ai.httpx.post", return_value=response):
        with pytest.raises(LLMError) as error:
            client.propose("dispute", {})
    assert error.value.code == "ai_request_failed"


def test_http_error_keeps_provider_reason_without_echoing_response_body():
    response = httpx.Response(
        400,
        request=httpx.Request("POST", "http://llm/v1/chat/completions"),
        json={"error": {"code": "unsupported_parameter", "message": "bad model option"},
              "debug_prompt": "private patient data"},
    )
    with patch("app.ai.httpx.post", return_value=response):
        with pytest.raises(LLMError) as error:
            LLMClient(Settings(llm_model="test")).propose("dispute", {})
    assert "unsupported_parameter" in str(error.value)
    assert "bad model option" in str(error.value)
    assert "private patient data" not in str(error.value)


def test_extended_timeout_api_persists_and_rejects_out_of_range(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from app import main
    from app.db import Repository

    settings = Settings(root_path=str(tmp_path), db_path=str(tmp_path / "test.sqlite3"))
    repo = Repository(settings.db_path)
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "repo", repo)
    client = TestClient(main.app)
    for timeout in (5, 1800, 3600):
        response = client.put("/api/config", json={"llm_timeout_sec": timeout})
        assert response.status_code == 200
        assert client.get("/api/config").json()["llm_timeout_sec"] == timeout
        restored = Settings()
        restored.apply(repo.load_settings())
        assert restored.llm_timeout_sec == timeout
    for timeout in (4, 3601):
        assert client.put("/api/config", json={"llm_timeout_sec": timeout}).status_code == 422
        with pytest.raises(ValueError, match="5–3600"):
            settings.apply({"llm_timeout_sec": timeout})
        assert settings.llm_timeout_sec == 3600


def test_single_report_fills_omitted_source_page_before_contract_validation():
    response = httpx.Response(
        200,
        request=httpx.Request("POST", "http://llm/v1/chat/completions"),
        json={"choices": [{"message": {"content": json.dumps({
            "primary_form_code": "form",
            "candidates": [{
                "form_code": "form",
                "field_id": "age",
                "raw_value": "56",
                "proposed_value": 56,
                "action": "fill",
                "source_page": None,
                "source_text": "年龄 56",
                "confidence": 0.95,
                "reason": "OCR evidence",
                "issue_codes": [],
            }],
            "issues": [],
        }, ensure_ascii=False)}}]},
    )
    with patch("app.ai.httpx.post", return_value=response):
        result = LLMClient(Settings(llm_model="test")).propose(
            "suggest", {"report": {"pages": [7]}}
        )
    assert result["candidates"][0]["source_page"] == 7


def test_multi_report_does_not_guess_a_null_source_page():
    response = httpx.Response(
        200,
        request=httpx.Request("POST", "http://llm/v1/chat/completions"),
        json={"choices": [{"message": {"content": json.dumps({
            "primary_form_code": "form",
            "candidates": [{
                "form_code": "form",
                "field_id": "age",
                "raw_value": "56",
                "proposed_value": 56,
                "action": "review",
                "source_page": None,
                "source_text": "年龄 56",
                "confidence": 0.5,
                "reason": "ambiguous page",
                "issue_codes": [],
            }],
            "issues": [],
        }, ensure_ascii=False)}}]},
    )
    with patch("app.ai.httpx.post", return_value=response):
        with pytest.raises(LLMError) as error:
            LLMClient(Settings(llm_model="test")).propose(
                "suggest", {"reports": [{"pages": [1]}, {"pages": [2]}]}
            )
    assert error.value.code == "ai_output_invalid"

