from __future__ import annotations

import os
import json
from dataclasses import dataclass, asdict
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv


load_dotenv(Path(__file__).resolve().parent.parent / ".env")


def _bool(value: str | bool | None, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    root_path: str = "./data/inbox"
    db_path: str = "./data/importer.sqlite3"
    scan_interval_sec: int = 60
    stability_seconds: int = 5
    concurrency: int = 1
    confidence_threshold: float = 0.75
    fill_empty_only: bool = True
    replace_existing: bool = False
    move_after_success: bool = False
    archive_dir: str = "_processed"
    system_api_url: str = "http://localhost:18000"
    business_api_url: str = "http://localhost:18002"
    ocr_api_url: str = "http://localhost:8868"
    ocr_endpoint: str = "/ocr"
    llm_provider: str = "local"
    llm_base_url: str = "http://host.docker.internal:1234/v1"
    llm_model: str = ""
    llm_api_key: str = ""
    llm_dispute_rounds: int = 1
    llm_timeout_sec: int = 600
    llm_context_length: int = 262144
    llm_enable_thinking: bool = False
    # Per-request stage policy.  It is frozen into a task at execution time.
    llm_unknown_phase_thinking: bool = False
    llm_policy_version: str = "qwen4-stages-v1"
    llm_stage_profiles: dict = None
    execution_mode: str = "write"
    ocr_provider: str = "legacy"
    attachment_endpoint: str = ""
    auth_token: str = ""
    auth_uid: str = ""
    auth_username: str = ""
    auth_password: str = ""
    auth_login_path: str = "/api/sys/auth/login"
    auth_public_key_path: str = "/api/sys/auth/access/public/key"
    auth_verify_code: str = ""

    @classmethod
    def from_env(cls) -> "Settings":
        stage_profiles = None
        raw_profiles = os.getenv("IMPORT_LLM_STAGE_PROFILES", "").strip()
        if raw_profiles:
            try:
                parsed = json.loads(raw_profiles)
                if isinstance(parsed, dict):
                    stage_profiles = parsed
            except json.JSONDecodeError:
                # Invalid optional policy is rejected by the normal config API
                # when explicitly supplied, while startup remains diagnosable.
                stage_profiles = None
        return cls(
            root_path=os.getenv("IMPORT_ROOT", cls.root_path),
            db_path=os.getenv("IMPORT_DB", cls.db_path),
            scan_interval_sec=max(5, int(os.getenv("IMPORT_SCAN_INTERVAL", cls.scan_interval_sec))),
            stability_seconds=max(0, int(os.getenv("IMPORT_STABILITY_SECONDS", cls.stability_seconds))),
            concurrency=min(5, max(1, int(os.getenv("IMPORT_CONCURRENCY", cls.concurrency)))),
            confidence_threshold=float(os.getenv("IMPORT_CONFIDENCE_THRESHOLD", cls.confidence_threshold)),
            fill_empty_only=_bool(os.getenv("IMPORT_FILL_EMPTY_ONLY"), cls.fill_empty_only),
            replace_existing=_bool(os.getenv("IMPORT_REPLACE_EXISTING"), cls.replace_existing),
            move_after_success=_bool(os.getenv("IMPORT_MOVE_AFTER_SUCCESS"), cls.move_after_success),
            archive_dir=os.getenv("IMPORT_ARCHIVE_DIR", cls.archive_dir),
            system_api_url=os.getenv("SYSTEM_API_URL", cls.system_api_url).rstrip("/"),
            business_api_url=os.getenv("BUSINESS_API_URL", cls.business_api_url).rstrip("/"),
            ocr_api_url=os.getenv("OCR_API_URL", cls.ocr_api_url).rstrip("/"),
            ocr_endpoint=os.getenv("OCR_ENDPOINT", cls.ocr_endpoint),
            llm_provider=os.getenv("IMPORT_LLM_PROVIDER", cls.llm_provider),
            llm_base_url=os.getenv("IMPORT_LLM_BASE_URL", cls.llm_base_url).rstrip("/"),
            llm_model=os.getenv("IMPORT_LLM_MODEL", cls.llm_model),
            llm_api_key=os.getenv("IMPORT_LLM_API_KEY", cls.llm_api_key),
            llm_dispute_rounds=int(os.getenv("IMPORT_LLM_DISPUTE_ROUNDS", cls.llm_dispute_rounds)),
            llm_timeout_sec=int(os.getenv("IMPORT_LLM_TIMEOUT_SEC", cls.llm_timeout_sec)),
            llm_context_length=int(os.getenv("IMPORT_LLM_CONTEXT_LENGTH", cls.llm_context_length)),
            llm_enable_thinking=_bool(os.getenv("IMPORT_LLM_ENABLE_THINKING"), cls.llm_enable_thinking),
            llm_unknown_phase_thinking=_bool(os.getenv("IMPORT_LLM_UNKNOWN_PHASE_THINKING"), cls.llm_unknown_phase_thinking),
            llm_policy_version=os.getenv("IMPORT_LLM_POLICY_VERSION", cls.llm_policy_version),
            llm_stage_profiles=stage_profiles,
            execution_mode=os.getenv("IMPORT_EXECUTION_MODE", cls.execution_mode),
            ocr_provider=os.getenv("IMPORT_OCR_PROVIDER", cls.ocr_provider),
            attachment_endpoint=os.getenv("ATTACHMENT_ENDPOINT", cls.attachment_endpoint),
            auth_token=os.getenv("IMPORT_AUTH_TOKEN", cls.auth_token),
            auth_uid=os.getenv("IMPORT_AUTH_UID", cls.auth_uid),
            auth_username=os.getenv("IMPORT_AUTH_USERNAME", cls.auth_username),
            auth_password=os.getenv("IMPORT_AUTH_PASSWORD", cls.auth_password),
            auth_login_path=os.getenv("IMPORT_AUTH_LOGIN_PATH", cls.auth_login_path),
            auth_public_key_path=os.getenv("IMPORT_AUTH_PUBLIC_KEY_PATH", cls.auth_public_key_path),
            auth_verify_code=os.getenv("IMPORT_AUTH_VERIFY_CODE", cls.auth_verify_code),
        )

    def public(self) -> dict:
        value = asdict(self)
        from .ai import STAGE_PROFILES, stage_profile
        configured = self.llm_stage_profiles or {}
        value["llm_stage_profiles"] = {phase: stage_profile(phase, configured.get(phase)) for phase in STAGE_PROFILES}
        value["llm_stage_profiles_configured"] = bool(configured)
        value.pop("auth_token", None)
        value.pop("auth_uid", None)
        value["auth_password_configured"] = bool(self.auth_password)
        value.pop("auth_password", None)
        value.pop("llm_api_key", None)
        value["llm_api_key_configured"] = bool(self.llm_api_key)
        value.pop("db_path", None)
        return value

    def storage(self) -> dict:
        """Persist settings locally; API keys are omitted from public responses."""
        value = asdict(self)
        value.pop("auth_token", None)
        value.pop("db_path", None)
        return value

    def apply(self, payload: dict) -> None:
        # Validate a copy so a rejected update cannot mutate live configuration.
        from copy import copy
        candidate = copy(self)
        candidate._apply(payload)
        self.__dict__.update(candidate.__dict__)

    def _apply(self, payload: dict) -> None:
        allowed = set(asdict(self)) | {"auth_password", "auth_uid", "auth_login_path", "auth_public_key_path", "auth_verify_code"}
        for key, value in payload.items():
            if key not in allowed:
                continue
            if key in {"llm_dispute_rounds", "llm_timeout_sec", "llm_context_length"}:
                value = int(value)
            elif key in {"scan_interval_sec", "stability_seconds", "concurrency"}:
                value = max(0 if key == "stability_seconds" else 1, int(value))
                if key == "concurrency":
                    value = min(5, value)
            elif key == "confidence_threshold":
                value = min(1.0, max(0.0, float(value)))
            elif key in {"fill_empty_only", "replace_existing", "move_after_success", "llm_enable_thinking", "llm_unknown_phase_thinking"}:
                value = _bool(value, False)
            elif key == "llm_stage_profiles":
                if isinstance(value, str):
                    try:
                        value = json.loads(value)
                    except json.JSONDecodeError as exc:
                        raise ValueError("llm_stage_profiles 必须是有效 JSON") from exc
                if value is not None and not isinstance(value, dict):
                    raise ValueError("llm_stage_profiles 必须是对象")
                value = dict(value or {})
            setattr(self, key, value)
        if self.execution_mode not in {"analyze", "write"}:
            raise ValueError("execution_mode 只能是 analyze 或 write")
        if self.ocr_provider not in {"legacy", "qwen4_multimodal"}:
            raise ValueError("ocr_provider 只能是 legacy 或 qwen4_multimodal")
        if self.llm_provider not in {"local", "cloud"}:
            raise ValueError("llm_provider 只能是 local 或 cloud")
        self.llm_base_url = self.llm_base_url.strip().rstrip("/")
        self.llm_model = self.llm_model.strip()
        self.llm_api_key = self.llm_api_key.strip()
        url = urlsplit(self.llm_base_url)
        if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password or url.query or url.fragment:
            raise ValueError("LLM Base URL 必须是无凭据/查询参数的 HTTP(S) 地址")
        if not 1 <= self.llm_dispute_rounds <= 3 or not 5 <= self.llm_timeout_sec <= 3600:
            raise ValueError("复核轮数范围 1–3，超时范围 5–3600 秒")
        if not isinstance(self.llm_policy_version, str) or not self.llm_policy_version.strip():
            raise ValueError("llm_policy_version 不能为空")
        if self.llm_stage_profiles is not None:
            from .ai import STAGE_PROFILES
            unknown = set(self.llm_stage_profiles) - set(STAGE_PROFILES)
            if unknown:
                raise ValueError("未知 LLM 阶段: " + ", ".join(sorted(unknown)))
            for phase, profile in self.llm_stage_profiles.items():
                if not isinstance(profile, dict):
                    raise ValueError(f"{phase} 阶段配置必须是对象")
                if "temperature" in profile and not 0 <= float(profile["temperature"]) <= 2:
                    raise ValueError(f"{phase} 温度范围 0–2")
                if "thinking_budget_tokens" in profile and int(profile["thinking_budget_tokens"]) < 0:
                    raise ValueError(f"{phase} 推理预算不能为负数")
        if not 4096 <= self.llm_context_length <= 1048576:
            raise ValueError("LLM 上下文长度范围 4096–1048576")
        self.root_path = str(Path(self.root_path).expanduser().resolve())
        self.db_path = str(Path(self.db_path).expanduser().resolve())
        archive = Path(self.archive_dir)
        if archive.is_absolute() or ".." in archive.parts or len(archive.parts) != 1:
            raise ValueError("archive_dir 必须是根目录下的单级目录名")

