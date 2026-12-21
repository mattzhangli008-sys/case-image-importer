import base64
from unittest.mock import patch
import httpx
import pytest
from app.ai import LLMClient, stage_profile
from app.config import Settings
from app.adapters import AdapterError
from app.pipeline import Pipeline
from app.adapters import OCRAdapter

@pytest.mark.parametrize("phase,budget,temp,thinking", [
    ("ocr_transcribe",16384,0.0,False), ("page_form_matching",4096,0.1,True),
    ("temporal_matching",10240,0.1,True), ("route_fields",4096,0.0,False),
    ("cross_form_review",10240,0.1,True), ("unknown",4096,0.0,False)])
def test_phase_contract(phase,budget,temp,thinking):
    profile=stage_profile(phase)
    assert profile["final_output_tokens"]+profile["thinking_budget_tokens"]==budget
    assert profile["temperature"]==temp and profile["enable_thinking"] is thinking

@pytest.mark.parametrize("provider,url", [("cloud","https://dashscope.aliyuncs.com/compatible-mode/v1"),("local","http://127.0.0.1:1234/v1")])
def test_qwen_serializes_stage_and_image(provider,url,tmp_path):
    image=tmp_path/"synthetic.png"; image.write_bytes(b"synthetic image bytes")
    settings=Settings(llm_provider=provider,llm_base_url=url,llm_model="qwen4-test",llm_api_key="key")
    response=httpx.Response(200,request=httpx.Request("POST",url),json={"choices":[{"message":{"content":"{}"}}]})
    with patch("app.ai.httpx.post",return_value=response) as post:
        LLMClient(settings).complete_json(system="transcribe",user={"image_id":"synthetic"},phase="page_form_matching",image_path=image)
    body=post.call_args.kwargs["json"]
    assert body["temperature"]==.1
    content=body["messages"][1]["content"]
    assert [x["type"] for x in content]==["text","image_url"]
    assert base64.b64decode(content[1]["image_url"]["url"].split(",",1)[1])==image.read_bytes()
    if provider=="cloud":
        assert body["enable_thinking"] and body["thinking_budget"]==2048 and "reasoning_effort" not in body
    else:
        assert body["chat_template_kwargs"]["enable_thinking"] and "thinking_budget" not in body

def test_unknown_cloud_phase_disables_reasoning():
    settings=Settings(llm_provider="cloud",llm_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",llm_model="qwen4-test",llm_api_key="key")
    response=httpx.Response(200,request=httpx.Request("POST",settings.llm_base_url),json={"choices":[{"message":{"content":"{}"}}]})
    with patch("app.ai.httpx.post",return_value=response) as post:
        LLMClient(settings).complete_json(system="x",user={},phase="unknown")
    body=post.call_args.kwargs["json"]
    assert body["enable_thinking"] is False and "thinking_budget" not in body and body["temperature"]==0

def test_analyze_mode_rejects_auto_business_write():
    pipeline=Pipeline(None,Settings(execution_mode="analyze"),None,None,None,None)
    with pytest.raises(AdapterError,match="禁止"):
        pipeline.save_verified(1,{}, {}, {}, [{"field_id":"x"}])


def test_qwen_ocr_adapter_uses_multimodal_client(tmp_path):
    image=tmp_path/"synthetic.png"; image.write_bytes(b"image")
    with patch("app.ai.LLMClient.complete_json",return_value={"text":"合成文字"}) as call:
        result=OCRAdapter(Settings(ocr_provider="qwen4_multimodal",llm_model="qwen4-test")).extract(image)
    assert result["text"]=="合成文字"
    assert call.call_args.kwargs["phase"]=="ocr_transcribe"
    assert call.call_args.kwargs["image_path"]==image


def test_nonempty_existing_scalar_is_protected():
    from app.crf import build_snapshot
    from app.decisions import decide
    snapshot = build_snapshot(
        {"code":"dr","version_number":"1","form_id":"f"},
        {"properties":{"age":{"type":"number"}}},
        {"properties":[{"code":"f","name":"Form","show_type":"group","properties":[
            {"code":"age","name":"Age","data_type":"number","show_type":"number"}]}]}, [])
    proposal={"primary_form_code":"f","issues":[],"candidates":[
        {"field_id":"age","form_code":"f","proposed_value":42,"source_page":1,
         "source_text":"Age 42","confidence":.99,"action":"fill"}]}
    selected, issues=decide(snapshot,{"values":{"age":0}},proposal)
    assert selected == []
    assert issues[0]["code"] == "existing_nonempty_protected"
    assert issues[0]["write_blocked"] is True


def test_analysis_mode_never_calls_auto_write():
    pipeline = Pipeline(None, Settings(execution_mode="analyze"), None, None, None, None)
    with pytest.raises(AdapterError, match="禁止") as error:
        pipeline.save_verified(1, {}, {}, {}, [{"field_id":"x"}])
    assert error.value.code == "analyze_mode_write_blocked"


def test_analysis_mode_rejects_write_retry_before_business_calls(monkeypatch):
    repo = __import__("unittest.mock", fromlist=["Mock"]).Mock()
    pipeline = Pipeline(repo, Settings(execution_mode="analyze"), None, None, None, None)
    monkeypatch.setattr(pipeline, "task", lambda task_id: {"id": task_id})
    pipeline.retry_write = __import__("unittest.mock", fromlist=["Mock"]).Mock()
    pipeline.issue = __import__("unittest.mock", fromlist=["Mock"]).Mock()
    pipeline.update = __import__("unittest.mock", fromlist=["Mock"]).Mock()
    pipeline.run(3, "write")
    pipeline.retry_write.assert_not_called()
    pipeline.issue.assert_called_once_with(3, "analyze_mode_write_blocked", {"message": "analyze 模式禁止重试病例写入"}, severity="error")
