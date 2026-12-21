from __future__ import annotations

import json
import base64
import mimetypes
import os
import re
import threading
import time
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx


class AdapterError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _response_error_detail(response) -> str:
    """Keep server validation details instead of reducing them to status text."""
    try:
        payload = response.json()
        if isinstance(payload, dict):
            code = payload.get("code")
            status = f"HTTP {response.status_code}"
            if code not in (None, response.status_code, str(response.status_code)):
                status += f" (业务码 {code})"
            detail = payload.get("detail") or payload.get("message") or payload.get("msg")
            error = payload.get("error")
            if error not in (None, "", [], {}):
                if detail:
                    return f"{status}: {detail}; {json.dumps(error, ensure_ascii=False)}"
                return f"{status}: {json.dumps(error, ensure_ascii=False)}"
            if detail:
                return f"{status}: {detail}"
        return f"HTTP {response.status_code}: {response.text[:1000]}"
    except (ValueError, AttributeError):
        return f"HTTP {response.status_code}: {response.text[:1000]}"


class BusinessAdapter:
    def __init__(self, settings):
        self.s = settings
        self._auth_lock = threading.Lock()
        self._projects: list[dict] | None = None
        self.authenticated = False
        # Retained only for compatibility helpers that are no longer called
        # by the task pipeline.
        self._recognition_locks: dict[tuple[str, str], threading.Lock] = {}
        self._recognition_locks_guard = threading.Lock()

    def _recognition_lock(self, case_id: str, project: dict):
        key = (str(project.get("code") or ""), str(case_id))
        with self._recognition_locks_guard:
            return self._recognition_locks.setdefault(key, threading.Lock())

    def _login_if_configured(self):
        if self.s.auth_token or not (self.s.auth_username and self.s.auth_password):
            return
        with self._auth_lock:
            if self.s.auth_token:
                return
            self._login()

    def _login(self):
        self.authenticated = False
        self._projects = None
        try:
            key_response = httpx.get(self._url(self.s.auth_public_key_path), timeout=30)
            key_response.raise_for_status()
            key_payload = key_response.json()
            public_key = _extract_value(key_payload, "public_key", "publicKey", "key")
            if not public_key and isinstance(key_payload, dict) and isinstance(key_payload.get("data"), str):
                public_key = key_payload["data"]
            if not public_key:
                raise ValueError("系统登录公钥接口未返回公钥")
            form = {"username": self.s.auth_username, "password": _rsa_encrypt(self.s.auth_password, public_key)}
            if self.s.auth_verify_code:
                form["verify_code"] = self.s.auth_verify_code
            response = httpx.post(self._url(self.s.auth_login_path), json=form, timeout=30)
            response.raise_for_status()
            payload = response.json()
            token = _extract_value(payload, "access_token", "accessToken", "token")
            if not token:
                raise ValueError(str(payload.get("msg") or payload.get("message") or "系统登录未返回 token"))
            self.s.auth_token = str(token)
            uid = _extract_value(payload, "uid", "user_uid", "userUid")
            self.s.auth_uid = str(uid) if uid else ""
            self.authenticated = True
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise AdapterError("auth_failed", str(exc)) from exc

    def test_authentication(self):
        if not self.s.auth_username or not self.s.auth_password:
            raise AdapterError("auth_not_configured", "请先配置系统用户名和密码")
        with self._auth_lock:
            self.s.auth_token = ""
            self.s.auth_uid = ""
            self.authenticated = False
            self._projects = None
            self._login()

    def _url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return f"{self.s.system_api_url.rstrip('/')}/{path.lstrip('/')}"

    def _headers(self):
        headers = {"Authorization": f"Bearer {self.s.auth_token}"} if self.s.auth_token else {}
        if self.s.auth_uid:
            headers["uid"] = self.s.auth_uid
        return headers

    def _project_headers(self, project: dict | None = None):
        headers = self._headers()
        if project and project.get("uid"):
            headers["uid"] = str(project["uid"])
        return headers

    def _get_json(self, url, **kwargs):
        try:
            self._login_if_configured()
            response = httpx.get(url, headers=self._headers(), timeout=30, **kwargs)
            if response.status_code in (401, 403) and self.s.auth_username and self.s.auth_password and self.s.auth_token:
                self.s.auth_token = ""
                self._login_if_configured()
                response = httpx.get(url, headers=self._headers(), timeout=30, **kwargs)
            if response.status_code == 404:
                return None
            if response.status_code in (401, 403):
                self.authenticated = False
                self.s.auth_token = ""
                self._projects = None
                raise AdapterError("auth_failed", "登录已失效，请重新登录")
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise AdapterError("business_api_failed", str(exc)) from exc

    def _get_project_json(self, project: dict, path: str, **kwargs):
        """Call the deployed dr-disease API in the project-center context."""
        try:
            self._login_if_configured()
            response = httpx.get(path, headers=self._project_headers(project), timeout=30, **kwargs)
            if response.status_code in (401, 403) and self.s.auth_username and self.s.auth_password and self.s.auth_token:
                self.s.auth_token = ""
                self._login_if_configured()
                response = httpx.get(path, headers=self._project_headers(project), timeout=30, **kwargs)
            if response.status_code == 404:
                return None
            if response.status_code in (401, 403):
                self.authenticated = False
                self.s.auth_token = ""
                self._projects = None
                raise AdapterError("auth_failed", "登录已失效，请重新登录")
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise AdapterError("business_api_failed", str(exc)) from exc

    def enabled_diseases(self):
        self._projects = None
        if not self.s.system_api_url:
            return []
        payload = self._get_json(f"{self.s.system_api_url}/api/sys/project/index/show/list")
        while isinstance(payload, dict) and "data" in payload:
            code = payload.get("code")
            if code is not None and str(code) not in {"0", "200", "None"}:
                if str(code) in {"401", "403"}:
                    self.authenticated = False
                    self.s.auth_token = ""
                    raise AdapterError("auth_failed", "登录已失效，请重新登录")
                raise AdapterError("disease_list_failed", str(payload.get("msg") or payload.get("error") or code))
            payload = payload["data"]
        if payload is None:
            raise AdapterError("disease_list_failed", "系统专病库列表接口未返回数据")
        if isinstance(payload, list):
            self.authenticated = bool(self.s.auth_token)
            self._projects = [item for item in payload if isinstance(item, dict) and _is_enabled(item)]
            return self._projects
        if isinstance(payload, dict):
            for key in ("items", "list", "records", "project_list", "projectList"):
                if isinstance(payload.get(key), list):
                    self.authenticated = bool(self.s.auth_token)
                    self._projects = [item for item in payload[key] if isinstance(item, dict) and _is_enabled(item)]
                    return self._projects
        raise AdapterError("disease_list_invalid", "系统专病库列表响应格式无法识别")

    @staticmethod
    def _project_name(item: dict) -> str | None:
        value = next((item.get(key) for key in ("name", "disease_name", "diseaseName", "project_name", "projectName", "title") if item.get(key)), None)
        return str(value).strip() if value is not None else None

    @staticmethod
    def _project_id(item: dict) -> str | None:
        value = next((item.get(key) for key in ("id", "project_id", "projectId", "disease_id", "diseaseId", "subject_id", "subjectId") if item.get(key) is not None), None)
        return str(value) if value is not None else None

    def diseases(self, name: str, project: dict | None = None):
        if not self.s.business_api_url:
            return {"id": self._project_id(project) if project else name, "name": name, "version": "local"}
        params = {"name": name}
        project_id = self._project_id(project) if project else None
        if project_id:
            params["project_id"] = project_id
        payload = self._get_json(f"{self.s.business_api_url}/api/diseases", params=params)
        if isinstance(payload, dict) and payload.get("data"):
            payload = payload["data"]
        if isinstance(payload, list):
            exact = next((x for x in payload if self._project_name(x) == name or (project_id and self._project_id(x) == project_id)), None)
            return exact or (payload[0] if len(payload) == 1 else None)
        return payload

    def match_disease(self, name: str):
        """Resolve a folder to the project-center record used by the disease service."""
        projects = self.enabled_diseases()
        matches = [item for item in projects if self._project_name(item) == name]
        if len(matches) > 1:
            raise AdapterError("patient_lookup_ambiguous", "存在多个同名专病库")
        project = matches[0] if matches else None
        if not project:
            return None
        # The project-center response is the authoritative disease registry. Its
        # code and uid are required by the deployed /api/dr/{code} endpoints.
        return {
            **project,
            "id": project.get("code") or project.get("project_code") or self._project_id(project) or name,
            "disease_id": project.get("code") or project.get("project_code") or self._project_id(project) or name,
            "name": self._project_name(project) or name,
        }

    def patient(self, disease_id: str, patient_no: str, project: dict | None = None):
        if not self.s.business_api_url and not (project and project.get("code")):
            return {"id": patient_no, "case_id": patient_no}
        if project and project.get("code"):
            payload = self._get_project_json(project, f"{self.s.system_api_url}/api/dr/{project['code']}/case/management/list", params={"case_no": patient_no})
            from .crf import unwrap
            try:
                payload = unwrap(payload)
            except ValueError as exc:
                raise AdapterError("patient_lookup_ambiguous", "病例查询返回业务错误") from exc
            if not isinstance(payload, list) or any(not isinstance(x, dict) or "case_no" not in x for x in payload):
                raise AdapterError("patient_lookup_ambiguous", "病例查询响应无法确认唯一号")
            active = [x for x in payload if str(x.get("case_no")) == str(patient_no) and str(x.get("del_token", "0")) == "0"]
            if len(active) > 1:
                raise AdapterError("patient_lookup_ambiguous", "同一唯一号对应多个活跃病例")
            return active[0] if active else None
        payload = self._get_json(f"{self.s.business_api_url}/api/patients", params={"disease_id": disease_id, "patient_no": patient_no})
        if isinstance(payload, dict) and "data" in payload:
            payload = payload["data"]
        if isinstance(payload, list):
            # patient_no is unique within a disease; the API should return at most one row.
            return payload[0] if payload else None
        return payload

    def create_patient(self, patient_no: str, project: dict | None = None):
        """Create the single patient/case identified by patient_no."""
        if not project or not project.get("code"):
            if not self.s.business_api_url:
                return {"id": patient_no, "case_id": patient_no, "case_no": patient_no}
            raise AdapterError("patient_create_failed", "创建患者需要匹配到项目中心专病库")
        try:
            self._login_if_configured()
            request = {
                "is_submit": False,
                "is_temporary": False,
                "disease_data": {"case_no": patient_no},
            }
            # ``projectId``/``project_id`` from the project-center response is
            # the project/institution id, not the user's institution-channel
            # id used by the case-management permission filter. Passing it as
            # ``channel_id`` creates a case that can be read by id but is
            # invisible in the management list. Only trust an explicitly
            # provided channel id; otherwise the API resolves the user's
            # default channel from the project uid and auth user.
            channel_id = project.get("channel_id") or project.get("channelId")
            channel_name = project.get("name") or project.get("projectName") or project.get("channel_name")
            if channel_id is not None:
                request["channel_id"] = channel_id
            if channel_name:
                request["channel_name"] = channel_name
            response = httpx.post(
                f"{self.s.system_api_url}/api/dr/{project['code']}/case/disease/add",
                json=request,
                headers=self._project_headers(project),
                timeout=60,
            )
            response.raise_for_status()
            payload = response.json()
            if isinstance(payload, dict) and payload.get("code") not in (None, 0, 200, "0", "200"):
                raise AdapterError("patient_create_failed", str(payload.get("msg") or payload.get("message") or payload.get("code")))
            value = payload.get("data", payload) if isinstance(payload, dict) else payload
            if isinstance(value, list):
                value = value[0] if value else None
            if not isinstance(value, dict):
                raise AdapterError("patient_create_failed", "创建患者接口未返回病例数据")
            if not (value.get("id") or value.get("case_id") or value.get("patient_id")):
                raise AdapterError("patient_create_failed", "创建患者接口未返回病例 id")
            return value
        except AdapterError:
            raise
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            raise AdapterError("patient_create_failed", str(exc)) from exc

    def schema(self, disease_id: str, disease_name: str, project: dict | None = None):
        if project and project.get("code"):
            payload = self._get_project_json(project, f"{self.s.system_api_url}/api/dr/{project['code']}/public/case_schema")
            payload = payload.get("data", payload) if isinstance(payload, dict) else payload
            if isinstance(payload, dict):
                info = payload.get("schema_info") or payload
                if isinstance(info, dict) and isinstance(info.get("properties"), (dict, list)):
                    return {
                        "version": str(payload.get("version") or project.get("update_time") or "remote"),
                        "fields": schema_fields_from_properties(info["properties"]),
                    }
            return payload or {"version": "remote", "fields": []}
        if self.s.business_api_url:
            payload = self._get_json(f"{self.s.business_api_url}/api/crf/schema", params={"disease_id": disease_id})
            if payload:
                return payload.get("data", payload)
        return {"version": "local", "fields": []}

    def crf_version(self, project: dict):
        from .crf import unwrap
        try:
            payload = unwrap(self._get_json(f"{self.s.system_api_url}/api/sys/disease/list", params={"code": project["code"]}))
            if isinstance(payload, dict) and "version_number" not in payload:
                payload = payload.get("items", payload.get("list", payload.get("records")))
            if isinstance(payload, list):
                matches = [x for x in payload if isinstance(x, dict) and str(x.get("code") or x.get("dr_code")) == str(project["code"])]
                payload = matches[0] if len(matches) == 1 else None
            if not isinstance(payload, dict) or payload.get("version_number") in (None, ""):
                raise ValueError("专病库版本接口未返回唯一版本记录")
            return {**payload, "code": str(project["code"])}
        except ValueError as exc:
            raise AdapterError("schema_fetch_failed", str(exc)) from exc

    def crf_snapshot(self, project: dict):
        """Fetch the live version, JSON schema, source template and dictionaries."""
        if not project or not project.get("code"):
            raise AdapterError("schema_fetch_failed", "获取 CRF 快照需要专病库 code")
        from .crf import build_snapshot, unwrap

        code = str(project["code"])
        try:
            version_data = self.crf_version(project)
            schema_payload = self._get_project_json(project, f"{self.s.system_api_url}/api/dr/{code}/public/case_schema")
            template_payload = self._get_project_json(project, f"{self.s.system_api_url}/api/dr/{code}/public/case_template")
            dict_payload = self._get_project_json(project, f"{self.s.system_api_url}/api/dr/{code}/public/dict")
            schema = unwrap(schema_payload, "schema_info")
            template = unwrap(template_payload, "template_json")
            dictionary = unwrap(dict_payload, "dict")
            if not isinstance(schema, dict) or not schema or not isinstance(template, (dict, list)) or not template:
                raise ValueError("CRF schema/template 为空或格式无效")
            if not isinstance(dictionary, (dict, list)):
                raise ValueError("CRF 字典格式无效")
            after = self.crf_version(project)
            if any(version_data.get(k) != after.get(k) for k in ("version_number", "form_id", "crf_update_time")):
                raise AdapterError("schema_changed", "下载 CRF 期间版本发生变化，请重新判断")
            version_data.setdefault("code", code)
            return build_snapshot(version_data, schema, template, dictionary)
        except (AdapterError, ValueError, TypeError, KeyError) as exc:
            if isinstance(exc, AdapterError):
                raise
            raise AdapterError("schema_fetch_failed", str(exc)) from exc

    def current_case(self, case_id: str, project: dict | None = None, strict: bool = False):
        if project and project.get("code"):
            payload = self._get_project_json(project, f"{self.s.system_api_url}/api/dr/{project['code']}/case/{case_id}")
            if strict:
                from .crf import unwrap
                try:
                    unwrap(payload)
                except ValueError as exc:
                    raise AdapterError("case_read_failed", "病例详情返回业务错误") from exc
            payload = payload.get("data", payload) if isinstance(payload, dict) else payload
            if isinstance(payload, list):
                result = {"version": None, "values": _flatten_case_values(payload), "fields": _case_fields(payload), "forms": _case_forms(payload)}
                return self._merge_authoritative_case_values(case_id, project, result, strict)
            if isinstance(payload, dict):
                # Deployments differ: some return the CRF groups directly in
                # ``data`` while others wrap them in ``properties``/``forms``.
                # Always flatten the groups before falling back to top-level
                # response keys, otherwise a successful update can look empty
                # on the next read.
                groups = payload.get("properties")
                if not isinstance(groups, list):
                    groups = payload.get("forms", payload.get("groups"))
                flattened = _flatten_case_values(groups) if isinstance(groups, list) else {}
                values = payload.get("values") if isinstance(payload.get("values"), dict) else {}
                if not values:
                    values = {key: value for key, value in payload.items() if key not in {"properties", "forms", "groups", "values"}}
                values = {**values, **flattened}
                result = {
                    "version": payload.get("update_time") or payload.get("version"),
                    "values": values,
                    "fields": _case_fields(groups or payload.get("properties", [])),
                    "forms": _case_forms(payload.get("forms", payload.get("groups", groups or []))),
                }
                return self._merge_authoritative_case_values(case_id, project, result, strict)
            if strict:
                raise AdapterError("case_read_failed", "病例详情响应格式无效")
            return {"version": None, "values": {}, "fields": [], "forms": []}
        if not self.s.business_api_url:
            return {"version": None, "values": {}}
        payload = self._get_json(f"{self.s.business_api_url}/api/cases/{case_id}")
        return payload.get("data", payload) if payload else {"version": None, "values": {}}

    def _merge_authoritative_case_values(self, case_id: str, project: dict, current: dict, strict: bool = False) -> dict:
        """Merge the persisted flat case record into the form-shaped detail.

        The deployed detail endpoint returns the CRF template with empty
        placeholders for many fields.  The disease search endpoint returns
        the actual Mongo record and is therefore the readback authority for
        verification.  Keep the detail response for forms/field metadata, but
        let non-empty persisted values replace template placeholders.
        """
        try:
            payload = self._get_project_json(
                project,
                f"{self.s.system_api_url}/api/dr/{project['code']}/case/disease/search",
                params={"id": str(case_id)},
            )
        except AdapterError:
            if strict:
                raise
            return current
        if strict:
            from .crf import unwrap
            try:
                data = unwrap(payload)
            except ValueError as exc:
                raise AdapterError("case_read_failed", "病例原值查询返回业务错误") from exc
        else:
            data = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(data, dict):
            if strict:
                raise AdapterError("case_read_failed", "病例原值响应无效")
            return current
        persisted = {key: value for key, value in data.items() if key not in {"id", "_id", "case_id"}}
        values = dict(current.get("values") or {})
        values.update(persisted)
        return {**current, "values": persisted if strict else values, "case_status": data.get("case_status")}

    def save(self, case_id: str, changes: dict, version, idempotency_key: str, project: dict | None = None, case_no: str | None = None, case_status: str | None = None):
        if project and project.get("code"):
            try:
                self._login_if_configured()
                payload = {
                    "id": case_id,
                    "is_temporary": False,
                    "disease_data": changes,
                }
                if case_status is not None:
                    if str(case_status) not in {"1", "2"}:
                        raise AdapterError("case_status_unknown", "无法保持当前病例提交状态")
                    payload["is_submit"] = str(case_status) == "2"
                # The deployed web form includes the case number in the
                # update envelope; some API versions use it to resolve the
                # case's unique-number field while applying disease_data.
                if case_no:
                    payload["case_no"] = case_no
                response = httpx.put(
                    f"{self.s.system_api_url}/api/dr/{project['code']}/case/v1/disease/update",
                    # The deployed disease API validates the update envelope and
                    # expects field values under disease_data (the same shape as
                    # the create endpoint), rather than as top-level keys.
                    json=payload,
                    headers=self._project_headers(project),
                    timeout=60,
                )
                if response.status_code == 409:
                    raise AdapterError("conflict", "病例已被其他用户修改")
                response.raise_for_status()
                result = response.json()
                if isinstance(result, dict):
                    code = result.get("code")
                    error = result.get("error")
                    if code not in (None, 0, 200, "0", "200") or error not in (None, "", [], {}):
                        raise AdapterError("api_failed", _response_error_detail(response))
                return result
            except AdapterError:
                raise
            except (httpx.HTTPError, ValueError) as exc:
                detail = _response_error_detail(response) if "response" in locals() else str(exc)
                raise AdapterError("api_failed", detail) from exc
        if not self.s.business_api_url:
            return {"request_id": f"local-{idempotency_key[:12]}", "version": version}
        try:
            self._login_if_configured()
            response = httpx.post(f"{self.s.business_api_url}/api/cases/{case_id}/crf", json={"changes": changes, "version": version, "idempotency_key": idempotency_key}, headers=self._headers(), timeout=60)
            if response.status_code == 409:
                raise AdapterError("conflict", "病例已被其他用户修改")
            response.raise_for_status()
            return response.json()
        except AdapterError:
            raise
        except (httpx.HTTPError, ValueError) as exc:
            detail = _response_error_detail(response) if "response" in locals() else str(exc)
            raise AdapterError("api_failed", detail) from exc

    def verify_case_values(
        self,
        case_id: str,
        expected: dict,
        project: dict | None = None,
        attempts: int = 5,
        allow_nonempty_mismatch: bool = False,
    ):
        """Read the case back and prove that every submitted field persisted.

        A 2xx update response only proves that the request was accepted. The
        importer must not report success until the authoritative case detail
        endpoint exposes matching values. A short retry window covers eventual
        consistency in the disease service.
        ``allow_nonempty_mismatch`` is for the system recognizer's delegated
        writes, where enum fields can legitimately read back as display labels
        instead of the submitted codes. Empty values are still failures.
        """
        # Model placeholders are not writable values, and an empty read-back
        # can never prove that an empty candidate was filled. Keep the final
        # verification boundary aligned with candidate filtering as defense
        # in depth for callers that supply expected values directly.
        expected = {
            field_id: wanted
            for field_id, wanted in expected.items()
            if _has_value(_unwrap_case_value(wanted))
        }
        if not expected:
            return {"verified": [], "missing": [], "mismatched": [], "attempts": 0}
        last = {"verified": [], "missing": list(expected), "mismatched": [], "attempts": 0}
        for attempt in range(1, max(1, attempts) + 1):
            current = self.current_case(case_id, project)
            actual = (current or {}).get("values", {}) if isinstance(current, dict) else {}
            missing, mismatched, verified = [], [], []
            for field_id, wanted in expected.items():
                if field_id not in actual or _is_empty_case_value(actual.get(field_id)):
                    missing.append(str(field_id))
                    continue
                if _case_values_equal(wanted, actual.get(field_id)):
                    verified.append(str(field_id))
                elif allow_nonempty_mismatch and not _is_empty_case_value(actual.get(field_id)):
                    # The system recognizer stores enum codes but the case
                    # detail endpoint returns their human-readable labels.
                    # A non-empty read-back is therefore authoritative for
                    # system-owned recognition writes even when the wire
                    # representations differ.
                    verified.append(str(field_id))
                else:
                    mismatched.append({"field_id": str(field_id), "actual": _safe_case_value(actual.get(field_id))})
            last = {"verified": verified, "missing": missing, "mismatched": mismatched, "attempts": attempt}
            if not missing and not mismatched:
                return last
            if attempt < attempts:
                time.sleep(0.5)
        raise AdapterError(
            "write_not_persisted",
            "写入接口已响应，但病例回读未发现全部字段："
            + json.dumps({"missing": last["missing"], "mismatched": last["mismatched"]}, ensure_ascii=False),
        )

    def attach(self, case_id: str, path: Path, idempotency_key: str, project: dict | None = None):
        if project and project.get("code"):
            return self._attach_project_file(case_id, path, project)
        if not self.s.attachment_endpoint:
            return None
        try:
            self._login_if_configured()
            with path.open("rb") as stream:
                response = httpx.post(self.s.attachment_endpoint, params={"case_id": case_id, "idempotency_key": idempotency_key}, files={"file": (path.name, stream, "application/octet-stream")}, headers=self._headers(), timeout=120)
            response.raise_for_status()
            value = response.json()
            return value.get("id") or value.get("attachment_id")
        except (OSError, httpx.HTTPError, ValueError) as exc:
            raise AdapterError("attachment_failed", str(exc)) from exc

    def attach_metadata(self, case_id: str, path: Path, project: dict | None = None, forms: list[dict] | None = None):
        """Upload/link an image and retain the public object URL for OCR recognition."""
        if project and project.get("code"):
            return self._attach_project_file_metadata(case_id, path, project, forms)
        attachment_id = self.attach(case_id, path, uuid.uuid4().hex, project)
        return {"file_key": attachment_id, "url": None, "file_name": path.name, "file_type": path.suffix.lower().lstrip(".") or "bin"}

    def _attach_project_file(self, case_id: str, path: Path, project: dict):
        """Upload a source image using the same presigned + relation flow as dr-disease-web."""
        return self._attach_project_file_metadata(case_id, path, project)["file_key"]

    def _attach_project_file_metadata(self, case_id: str, path: Path, project: dict, forms: list[dict] | None = None):
        """Upload/link an image and return its stable object metadata."""
        file_key = uuid.uuid4().hex
        upload_path = path
        temporary_dir = None
        file_type = path.suffix.lower().lstrip(".") or "bin"
        try:
            # The deployed object storage rejects WebP PUT signatures. Convert
            # only at the attachment boundary; OCR still receives the source.
            if path.suffix.lower() == ".webp":
                from PIL import Image

                temporary_dir = tempfile.TemporaryDirectory(prefix="case-image-upload-")
                upload_path = Path(temporary_dir.name) / f"{path.stem}.jpg"
                with Image.open(path) as image:
                    image.convert("RGB").save(upload_path, format="JPEG", quality=95)
                file_type = "jpg"
            self._login_if_configured()
            base = f"{self.s.system_api_url}/api/dr/{project['code']}"
            response = httpx.post(
                f"{base}/file_upload/presigned_url",
                json={"file_key": file_key, "file_type": file_type},
                headers=self._project_headers(project),
                timeout=30,
            )
            response.raise_for_status()
            payload = response.json()
            from .crf import unwrap
            # OutUrlSchema inherits data=None from RestModel while placing url
            # at the top level. Validate the envelope before reading either
            # shape, without losing that sibling field when data is null.
            unwrap(payload)
            upload_url = _extract_value(payload, "url")
            if not upload_url or "/None." in upload_url:
                raise AdapterError("attachment_failed", "业务接口未返回有效的原图上传地址")
            content_type = mimetypes.guess_type(upload_path.name)[0] or "application/octet-stream"
            with upload_path.open("rb") as stream:
                uploaded = httpx.put(upload_url, content=stream, headers={"Content-Type": content_type}, timeout=120)
            uploaded.raise_for_status()
            relation = {
                "case_id": case_id,
                "form_code": str(project.get("form_code") or project.get("form_id") or project.get("code")),
                "file_key": file_key,
                "file_name": upload_path.name,
                "file_size": upload_path.stat().st_size,
                "upload_method": "user",
                "file_type": file_type,
            }
            relations = [{**relation, "form_code": str(form["code"]), "form_code_zh": str(form.get("name") or form["code"])} for form in forms] if forms is not None else [relation]
            if relations:
                self.link_image(case_id, project, relation, [{"code": x["form_code"], "name": x.get("form_code_zh", x["form_code"])} for x in relations])
            # Never return or log the presigned query string.
            object_url = _without_query(upload_url)
            return {
                "file_key": file_key,
                "url": object_url,
                "file_name": upload_path.name,
                "file_type": file_type,
                "file_size": upload_path.stat().st_size,
                "form_codes": [item["form_code"] for item in relations],
            }
        except AdapterError:
            raise
        except (OSError, httpx.HTTPError, ValueError, ImportError) as exc:
            raise AdapterError("attachment_failed", "图片对象上传失败 (" + type(exc).__name__ + ")") from exc
        finally:
            if temporary_dir is not None:
                temporary_dir.cleanup()

    def link_image(self, case_id: str, project: dict, metadata: dict, forms: list[dict]):
        if not forms:
            return
        self._login_if_configured()
        relations = [{**{k: metadata[k] for k in ("file_key", "file_name", "file_size", "file_type")},
                      "case_id": str(case_id), "form_code": str(form["code"]), "form_code_zh": str(form.get("name") or form["code"]), "upload_method": "user"} for form in forms]
        try:
            response = httpx.post(f"{self.s.system_api_url}/api/dr/{project['code']}/ocr/case_img_relation", json={"data": relations}, headers=self._project_headers(project), timeout=60)
            response.raise_for_status()
            from .crf import unwrap
            unwrap(response.json())
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            raise AdapterError("attachment_failed", "图片表单关联失败，请检查项目 OCR 开关和 collection_id") from exc

    def recognize_project_image(self, *args, **kwargs):
        raise AdapterError("recognize_disabled", "旧系统识别接口已停用，请使用独立 OCR/LLM 流程")


def _extract_value(payload: object, *keys: str):
    """Find an auth value in the API's usual {data: {...}} envelope."""
    if isinstance(payload, dict):
        for key in keys:
            if payload.get(key):
                return payload[key]
        data = payload.get("data")
        if data is not payload:
            value = _extract_value(data, *keys)
            if value:
                return value
    return None


def _flatten_case_values(groups: list) -> dict:
    """Normalize the deployed case detail response into field-id -> field data."""
    values = {}
    def add_field(field):
        if not isinstance(field, dict) or "value" not in field:
            return
        normalized = {"value": field.get("value")}
        for key in {field.get("code"), field.get("ref_id")}:
            if not key:
                continue
            field_key = str(key)
            if field_key not in values:
                values[field_key] = normalized
            else:
                previous = values[field_key]
                if isinstance(previous, list):
                    previous.append(normalized)
                else:
                    values[field_key] = [previous, normalized]

    def walk(node):
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return
        add_field(node)
        children = node.get("properties", node.get("fields"))
        if children is not None:
            walk(children)

    walk(groups)
    return values


def _unwrap_case_value(value):
    while isinstance(value, dict) and "value" in value:
        value = value.get("value")
    return value


def _is_empty_case_value(value) -> bool:
    value = _unwrap_case_value(value)
    return value in (None, "", [])


def _case_values_equal(expected, actual) -> bool:
    expected = _unwrap_case_value(expected)
    actual = _unwrap_case_value(actual)
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return expected == actual
    if isinstance(expected, (int, float)) and isinstance(actual, str):
        try:
            return float(actual) == expected
        except ValueError:
            pass
    if isinstance(actual, (int, float)) and isinstance(expected, str):
        try:
            return float(expected) == actual
        except ValueError:
            pass
    return expected == actual or str(expected) == str(actual)


def _safe_case_value(value):
    """Keep verification diagnostics useful without logging nested secrets."""
    value = _unwrap_case_value(value)
    if isinstance(value, (dict, list)):
        return value
    return str(value)[:200]


def _case_forms(groups: object) -> list[dict]:
    """Expose the server's real CRF groups for compatibility callers."""
    if not isinstance(groups, list):
        return []
    forms = []
    seen = set()
    for group in groups:
        if not isinstance(group, dict):
            continue
        code = group.get("code") or group.get("form_code") or group.get("formCode") or group.get("id")
        if code is None:
            continue
        code = str(code)
        if code in seen:
            continue
        seen.add(code)
        name = next((group.get(key) for key in ("name", "form_code_zh", "formCodeZh", "title", "label") if group.get(key)), code)
        forms.append({**group, "code": code, "name": str(name)})
    return forms


def expand_recognition_forms(forms: list[dict]) -> list[dict]:
    """Expand array forms into the subgroup keys used by the system AI schema."""
    expanded = []
    for form in forms or []:
        if not isinstance(form, dict):
            continue
        code = str(form.get("code") or form.get("form_code") or form.get("id") or "")
        name = str(form.get("name") or form.get("title") or form.get("form_code_zh") or code)
        properties = form.get("properties", form.get("fields", [])) or []
        groups = []
        for prop in properties:
            if isinstance(prop, dict) and prop.get("item_belong") and prop.get("item_belong") not in groups:
                groups.append(str(prop["item_belong"]))
        if str(form.get("data_type", "")).lower() == "array" and groups:
            for group in groups:
                expanded.append({
                    **form,
                    "code": code,
                    "name": f"{name}&{group}",
                    "form_code_zh": f"{name}&{group}",
                    "group_code": group,
                    "properties": [prop for prop in properties if isinstance(prop, dict) and str(prop.get("item_belong")) == group],
                })
        else:
            expanded.append({**form, "code": code, "name": name, "form_code_zh": name, "group_code": code})
    return expanded


def _without_query(url: str) -> str:
    parts = urlsplit(str(url))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _json_value(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return value
    return value


def _gpt_value_count(value) -> int:
    """Count non-empty extracted values, including nested table results."""
    value = _json_value(value)
    if value in (None, "", [], {}):
        return 0
    if isinstance(value, dict):
        return sum(_gpt_value_count(item) for item in value.values())
    if isinstance(value, list):
        return sum(_gpt_value_count(item) for item in value)
    return 1


def _normalized_property_count(value) -> int:
    """Count actual ``properties`` values, ignoring form metadata wrappers."""
    value = _json_value(value)
    if isinstance(value, list):
        return sum(_normalized_property_count(item) for item in value)
    if not isinstance(value, dict):
        return 0
    if "value" in value:
        return 0 if value.get("value") in (None, "", [], {}) else 1
    if "properties" in value:
        return _normalized_property_count(value.get("properties"))
    return sum(_normalized_property_count(item) for key, item in value.items() if key not in {"code", "name", "label", "data_type", "show_type"})


def _serial_recognition(forms: list[dict], call) -> list[dict]:
    if not forms:
        return []
    # The recognizer persists its result into the case, so this is deliberately
    # serial even when the caller is processing a multi-page document.
    return [call(form) for form in forms]


def order_recognition_forms(forms: list[dict], text: str = "") -> tuple[list[dict], bool]:
    """Return hinted forms first; absence of a strong hint means all forms."""
    forms = [form for form in forms if isinstance(form, dict) and (form.get("code") or form.get("form_code") or form.get("id"))]
    if not forms:
        return [], False
    normalized_text = re.sub(r"\s+", "", str(text or "")).lower()
    hinted, rest = [], []
    for form in forms:
        primary_tokens = [form.get(key) for key in ("name", "form_code_zh", "formCodeZh", "title", "label")]
        tokens = [form.get(key) for key in ("code", "form_code", "formCode", "name", "form_code_zh", "formCodeZh", "title", "label")]
        for prop in form.get("properties", form.get("fields", [])) or []:
            if isinstance(prop, dict):
                tokens.extend(prop.get(key) for key in ("code", "ref_id", "field_id", "id", "name", "label", "title"))
        tokens = [re.sub(r"\s+", "", str(token)).lower() for token in tokens if token and len(str(token).strip()) >= 2]
        primary_tokens = [re.sub(r"\s+", "", str(token)).lower() for token in primary_tokens if token and len(str(token).strip()) >= 2]
        matches = {token for token in tokens if token in normalized_text}
        if matches:
            score = sum(4 if token in primary_tokens else 1 for token in matches)
            hinted.append((score, form))
        else:
            rest.append(form)
    hinted.sort(key=lambda item: item[0], reverse=True)
    return [form for _, form in hinted] + rest, bool(hinted)


def _rsa_encrypt(value: str, public_key: str) -> str:
    """RSA/PKCS#1 v1.5 encryption compatible with the web login form."""
    encoded_key = re.sub(r"-----[^-]+-----", "", public_key)
    der = base64.b64decode("".join(encoded_key.split()))
    modulus, exponent = _read_rsa_public_key(der)
    message = value.encode("utf-8")
    size = (modulus.bit_length() + 7) // 8
    if len(message) > size - 11:
        raise ValueError("登录密码过长")
    padding_len = size - len(message) - 3
    padding = bytearray()
    while len(padding) < padding_len:
        chunk = os.urandom(padding_len - len(padding))
        padding.extend(byte for byte in chunk if byte)
    encoded = b"\x00\x02" + bytes(padding[:padding_len]) + b"\x00" + message
    encrypted = pow(int.from_bytes(encoded, "big"), exponent, modulus).to_bytes(size, "big")
    return base64.b64encode(encrypted).decode("ascii")


def _read_rsa_public_key(der: bytes) -> tuple[int, int]:
    """Read modulus/exponent from a DER PKCS#1 or SubjectPublicKeyInfo key."""
    def tlv(offset):
        tag = der[offset]
        length = der[offset + 1]
        start = offset + 2
        if length & 0x80:
            count = length & 0x7f
            length = int.from_bytes(der[start:start + count], "big")
            start += count
        return tag, start, start + length

    def integers(offset, end):
        found = []
        while offset < end:
            tag, start, next_offset = tlv(offset)
            if tag == 0x02:
                found.append(int.from_bytes(der[start:next_offset], "big"))
            elif tag in (0x03, 0x30, 0x31):
                child = start + 1 if tag == 0x03 else start
                found.extend(integers(child, next_offset))
            offset = next_offset
        return found

    values = integers(0, len(der))
    if len(values) < 2:
        raise ValueError("系统登录公钥格式无法识别")
    return values[-2], values[-1]


def _is_enabled(item: dict) -> bool:
    """The project-center endpoint is already access-filtered; honor explicit disabled flags too."""
    for key in ("enabled", "is_enabled", "enable", "isEnable", "is_open", "isOpen"):
        if key in item:
            value = item[key]
            if isinstance(value, str):
                return value.strip().lower() not in {"0", "false", "no", "off", "disabled", "inactive", "停用", "禁用"}
            return bool(value)
    return True


def disease_directory_names(diseases: list[dict]) -> list[str]:
    names = []
    seen = set()
    reserved_names = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
    for disease in diseases:
        if not _is_enabled(disease):
            continue
        name = next((disease.get(key) for key in ("name", "disease_name", "diseaseName", "project_name", "projectName", "title") if disease.get(key)), None)
        if not name:
            continue
        name = str(name).strip()
        if (
            not name
            or name in {".", ".."}
            or name.endswith((" ", "."))
            or Path(name).stem.upper() in reserved_names
            or any(char in name for char in ("/", "\\", "<", ">", ":", '"', "|", "?", "*"))
        ):
            continue
        if name not in seen:
            seen.add(name)
            names.append(name)
    return names


def ensure_disease_directories(root: str | Path, diseases: list[dict]) -> dict:
    root_path = Path(root).expanduser().resolve()
    root_path.mkdir(parents=True, exist_ok=True)
    names = disease_directory_names(diseases)
    created = []
    existing = []
    for name in names:
        directory = root_path / name
        if directory.exists() and not directory.is_dir():
            continue
        if directory.exists():
            existing.append(name)
        else:
            directory.mkdir()
            created.append(name)
    return {"created": created, "existing": existing, "count": len(created) + len(existing)}


class OCRAdapter:
    def __init__(self, settings):
        self.s = settings

    def extract(self, path: Path):
        started = time.perf_counter()
        if getattr(self.s, "ocr_provider", "legacy") == "qwen4_multimodal":
            from .ai import LLMClient, LLMError
            try:
                result = LLMClient(self.s).complete_json(
                    system="忠实转录图片可见内容，保留换行、表格表头和行列关系，不猜测模糊文字。不可识别处使用 [UNREADABLE]。只返回 JSON 对象，包含 text 字符串和 structured 对象。structured 可包含 blocks、tables、metadata，原文单元格保留 cell_id、row、column、header_refs、readable。",
                    user={"task":"ocr_transcribe", "image_id":path.name},
                    phase="ocr_transcribe", image_path=path)
                text = result.get("text")
                if not isinstance(text, str):
                    raise AdapterError("ocr_output_invalid", "Qwen4 OCR 未返回文本字段")
                structured = result.get("structured") if isinstance(result.get("structured"), dict) else {}
                # Keep the raw, model-produced evidence separate from the
                # normalized page text. Missing geometry is explicit and never
                # synthesized into a coordinate.
                structured.setdefault("image_id", path.name)
                structured.setdefault("blocks", [])
                structured.setdefault("tables", [])
                structured.setdefault("metadata", {})
                structured["quality"] = validate_structured_ocr(structured)
                return {"model":self.s.llm_model, "text":text, "structured":structured,
                        "pages":[{"page":1,"text":text, "structured":structured}],
                        "elapsed_ms":int((time.perf_counter()-started)*1000)}
            except (LLMError, OSError) as exc:
                raise AdapterError(getattr(exc,"code","ocr_failed"), "Qwen4 OCR 请求失败") from exc
        if self.s.ocr_api_url:
            try:
                with path.open("rb") as stream:
                    response = httpx.post(self.s.ocr_api_url + self.s.ocr_endpoint, files={"file": (path.name, stream, "application/octet-stream")}, timeout=300)
                response.raise_for_status()
                payload = response.json()
                text = payload.get("text", "")
                pages = payload.get("pages", [])
                structured = payload.get("structured") if isinstance(payload.get("structured"), dict) else {}
                structured.setdefault("image_id", path.name)
                structured.setdefault("blocks", [])
                structured.setdefault("tables", [])
                structured.setdefault("metadata", {})
                structured["quality"] = validate_structured_ocr(structured)
                return {"model": payload.get("model", "paddleocr"), "text": text, "pages": pages, "structured": structured, "elapsed_ms": payload.get("elapsed_ms", int((time.perf_counter() - started) * 1000))}
            except (OSError, httpx.HTTPError, ValueError) as exc:
                raise AdapterError("ocr_failed", "OCR 请求失败 (" + type(exc).__name__ + ")") from exc
        raise AdapterError("ocr_not_configured", "未配置 OCR 服务地址")


def validate_structured_ocr(structured: dict) -> dict:
    """Validate model-produced table evidence without repairing its facts."""
    issues = []
    cells = []
    for table in structured.get("tables", []) if isinstance(structured, dict) else []:
        if not isinstance(table, dict):
            issues.append("table_invalid")
            continue
        table_cells = table.get("cells", [])
        if not isinstance(table_cells, list):
            issues.append("table_cells_invalid")
            continue
        seen = set()
        for cell in table_cells:
            if not isinstance(cell, dict):
                issues.append("cell_invalid")
                continue
            key = (cell.get("row"), cell.get("column"))
            if key in seen:
                issues.append("cell_duplicate_position")
            seen.add(key)
            if not cell.get("cell_id"):
                issues.append("cell_id_missing")
            if not cell.get("readable", True) or cell.get("text") == "[UNREADABLE]":
                issues.append("cell_unreadable")
            cells.append(cell)
    return {"status": "uncertain" if issues else "ok", "issues": sorted(set(issues)), "cell_count": len(cells)}


def schema_fields_from_properties(properties: dict | list) -> list[dict]:
    """Convert a JSON-schema property map to importer fields.

    ``case_no`` identifies the patient directory and is not an OCR CRF field.
    Keep the schema's real property ID for writes while exposing a human label
    for matching and task details.
    """
    fields = []
    entries = properties.items() if isinstance(properties, dict) else ((None, value) for value in properties)
    for key, value in entries:
        if key is None and isinstance(value, dict):
            key = value.get("code") or value.get("ref_id") or value.get("field_id") or value.get("id") or value.get("name")
        if key is None:
            continue
        if not isinstance(value, dict) or str(key) == "case_no":
            continue
        # The JSON-schema property name is the ID accepted by the case API.
        # Metadata-level ids, when present, may refer to a UI control instead.
        field_id = str(key)
        label = next((value.get(name) for name in ("label", "title", "name") if value.get(name)), None)
        label = str(label or field_id)
        fields.append({**value, "id": field_id, "name": field_id, "label": label})
    return fields


def _case_fields(groups: object) -> list[dict]:
    """Extract the fields actually present in a case detail response."""
    fields = []
    if not isinstance(groups, list):
        return fields
    if groups and all(isinstance(item, dict) and not any(key in item for key in ("properties", "fields")) for item in groups):
        groups = [{"properties": groups}]
    for group in groups:
        if not isinstance(group, dict):
            continue
        properties = group.get("properties", group.get("fields", []))
        if isinstance(properties, dict):
            properties = [dict(value, id=key) if isinstance(value, dict) else {"id": key} for key, value in properties.items()]
        for prop in properties or []:
            if not isinstance(prop, dict):
                continue
            field_id = prop.get("code") or prop.get("ref_id") or prop.get("field_id") or prop.get("id") or prop.get("name")
            if field_id is None or str(field_id) == "case_no":
                continue
            label = next((prop.get(key) for key in ("label", "title", "name") if prop.get(key)), None)
            fields.append({**prop, "id": str(field_id), "name": str(field_id), "label": str(label or field_id)})
    return fields


def merge_crf_fields(schema: dict, current: dict | None) -> dict:
    """Merge live case properties into the fetched schema without inventing IDs."""
    base = list(_schema_fields(schema))
    by_id = {str(field.get("id") or field.get("field_id") or field.get("name")): field for field in base}
    for field in (current or {}).get("fields", []) if isinstance(current, dict) else []:
        field_id = str(field.get("id") or field.get("field_id") or field.get("name") or "")
        if not field_id or field_id == "case_no":
            continue
        if field_id in by_id:
            by_id[field_id] = {**field, **by_id[field_id]}
        else:
            by_id[field_id] = field
    return {**(schema or {}), "fields": list(by_id.values())}


def _schema_fields(schema: dict) -> list[dict]:
    fields = schema.get("fields", schema.get("items", [])) if isinstance(schema, dict) else []
    if isinstance(fields, dict):
        fields = schema_fields_from_properties(fields)
    return [field for field in fields if isinstance(field, dict) and str(field.get("id") or field.get("field_id") or field.get("name")) != "case_no"]


def candidates(text: str, schema: dict, mappings: dict[str, str] | None = None):
    mappings = mappings or {}
    fields = _schema_fields(schema)
    result = []
    for field in fields:
        field_id = str(field.get("id") or field.get("field_id") or field.get("name"))
        label = str(field.get("label") or field.get("title") or field.get("name") or field_id)
        key = mappings.get(label, mappings.get(field_id, field_id))
        # Avoid prefix matches such as ``字段1`` matching ``字段17`` while
        # still accepting OCR text with or without a colon after the label.
        pattern = rf"{re.escape(label)}(?![A-Za-z0-9_])\s*[:：]?\s*([^\n，,;；]+)"
        match = re.search(pattern, text, re.IGNORECASE)
        raw = match.group(1).strip() if match else None
        result.append({"field_id": key, "field_label": label, "raw_value": raw, "normalized_value": raw, "confidence": 0.9 if raw else 0.0, "source_page": 1 if raw else None, "source_text": match.group(0) if match else None})
    return result


def system_candidates(recognition: dict, schema: dict, mappings: dict[str, str] | None = None):
    """Map system gpt_result labels back to the schema's real field IDs.

    The recognizer may return nested table-shaped objects. Exact label/ID
    matches are written as scalar candidates; unmatched structured values are
    retained as low-confidence JSON for review rather than being sent blindly
    to the case update API.
    """
    mappings = mappings or {}
    fields = _schema_fields(schema)
    result = []
    by_key = {}
    definitions_by_id = {}
    for field in fields:
        field_id = str(field.get("id") or field.get("field_id") or field.get("name"))
        label = str(field.get("label") or field.get("title") or field.get("name") or field_id)
        item = {"field_id": mappings.get(label, mappings.get(field_id, field_id)), "field_label": label, "raw_value": None, "normalized_value": None, "confidence": 0.0, "source_page": None, "source_text": None}
        result.append(item)
        definitions_by_id[field_id] = field
        for key in (field_id, label, field.get("name"), field.get("title")):
            if key:
                by_key[_match_key(key)] = item

    def walk(value, source):
        value = _json_value(value)
        if isinstance(value, dict):
            for key, child in value.items():
                target = by_key.get(_match_key(key))
                if target and target["normalized_value"] is None:
                    scalar = _extract_scalar_result(child)
                    raw = scalar if scalar is not None else child if isinstance(child, (dict, list)) else str(child)
                    # Older recognizer responses omit ``properties`` and put
                    # model placeholders directly in gpt_result.  Do not
                    # turn JSON null (or its string spelling) into a real
                    # candidate: the delegated writer cannot persist it and
                    # verification would report a misleading missing field.
                    if not _has_value(raw):
                        continue
                    target["raw_value"] = json.dumps(raw, ensure_ascii=False) if isinstance(raw, (dict, list)) else str(raw)
                    target["normalized_value"] = target["raw_value"]
                    target["confidence"] = 0.92 if scalar is not None or not isinstance(raw, (dict, list)) else 0.55
                    target["source_text"] = f"{source}.{key}" if source else str(key)
                walk(child, f"{source}.{key}" if source else str(key))
        elif isinstance(value, list):
            for index, child in enumerate(value):
                walk(child, f"{source}[{index}]")

    def set_property(key, value, source):
        """Apply one normalized system property using the web form rules."""
        target = by_key.get(_match_key(key))
        if not target or not _has_value(value) or target["normalized_value"] is not None:
            return False
        definition = definitions_by_id.get(str(key), {})
        value = _format_system_property(value, definition)
        target["raw_value"] = json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value)
        target["normalized_value"] = value
        target["confidence"] = 0.95
        target["source_text"] = source
        return True

    def walk_properties(value, source=""):
        """Walk the API's form-shaped properties without treating wrappers as fields."""
        value = _json_value(value)
        if isinstance(value, list):
            return sum(walk_properties(child, f"{source}[{index}]") for index, child in enumerate(value))
        if not isinstance(value, dict):
            return 0
        code = value.get("code") or value.get("field_id") or value.get("id")
        if code and "value" in value:
            return int(set_property(code, value.get("value"), f"{source}.{code}" if source else str(code)))
        children = value.get("properties")
        if children is not None:
            return walk_properties(children, f"{source}.{code}" if source and code else str(code or source))
        count = 0
        for key, child in value.items():
            if key not in {"code", "name", "label", "data_type", "show_type"}:
                count += walk_properties(child, f"{source}.{key}" if source else str(key))
        return count

    for item in (recognition or {}).get("results", []):
        if not isinstance(item, dict):
            continue
        form = item.get("form") or {}
        form_code = form.get("code", "")
        # This is the same normalized payload consumed by the deployed web
        # form before it serializes disease_data. Prefer it over model labels.
        property_count = walk_properties(item.get("properties"), str(form_code))
        gpt_result = _json_value(item.get("gpt_result"))
        form_target = by_key.get(_match_key(form_code)) or by_key.get(_match_key(form.get("name")))
        if form_target and isinstance(gpt_result, (dict, list)) and form_target["normalized_value"] is None:
            field_definition = definitions_by_id.get(str(form_code)) or definitions_by_id.get(form_target["field_id"], {})
            structured = _map_structured_result(gpt_result, field_definition)
            if _has_value(structured):
                form_target["raw_value"] = json.dumps(structured, ensure_ascii=False)
                form_target["normalized_value"] = form_target["raw_value"]
                form_target["confidence"] = 0.55
                form_target["source_text"] = str(form_code)
        # ``properties`` is the normalized payload consumed by the web form
        # and therefore the only reliable set of writable values. Use the
        # model result as a compatibility fallback only for older responses
        # that omit normalized properties entirely.
        if property_count == 0:
            walk(gpt_result, form_code)
    return result


def _has_value(value) -> bool:
    if value in (None, "", [], {}):
        return False
    if isinstance(value, str) and value.strip().lower() in {"none", "null", "nan"}:
        return False
    return True


def _format_system_property(value, definition: dict):
    """Match the web form's value serialization for a recognized property."""
    show_type = str((definition or {}).get("show_type") or "").lower()
    if show_type in {"date", "date-time"} and isinstance(value, str):
        # formatMatchResult parses date values into a date picker, and the
        # save serializer emits the corresponding canonical string.
        return value[:19] if show_type == "date-time" else value[:10]
    if show_type in {"checkbox", "multiselect"} and isinstance(value, list):
        # convertFormValueToValue joins checkbox/multiselect arrays on save.
        return ",".join(str(item) for item in value)
    if str((definition or {}).get("has_unit") or "").upper() == "Y":
        # Number fields with units are represented as {value: ...} by the
        # deployed form's O()/getFormValue serializer.
        if isinstance(value, dict) and "value" in value:
            return value
        return {"value": value}
    return value


def _match_key(value: object) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", str(value or "").strip().lower())


def _extract_scalar_result(value):
    if not isinstance(value, dict):
        return None
    for key in ("数值", "value", "结果数值", "测量值"):
        candidate = value.get(key)
        if candidate not in (None, "", [], {} ) and not isinstance(candidate, (dict, list)):
            return candidate
    return None


def _map_structured_result(value, definition: dict):
    """Translate nested display labels when the schema exposes child IDs."""
    properties = (((definition or {}).get("items") or {}).get("properties") or {}) if isinstance(definition, dict) else {}
    if not properties:
        return value

    def resolve(key):
        normalized = _match_key(key)
        exact = next((prop_id for prop_id, prop in properties.items() if normalized in {_match_key(prop_id), _match_key(prop.get("title")), _match_key(prop.get("label")), _match_key(prop.get("name"))}), None)
        if exact:
            return exact
        # The recognizer often shortens labels (e.g. "白细胞" for
        # "白细胞计数"). Only accept an unambiguous prefix match.
        matches = [prop_id for prop_id, prop in properties.items() if len(normalized) >= 2 and (_match_key(prop.get("title")) or "").startswith(normalized)]
        return matches[0] if len(matches) == 1 else None

    def convert(node):
        if isinstance(node, list):
            return [convert(item) for item in node]
        if not isinstance(node, dict):
            return node
        output = {}
        for key, child in node.items():
            mapped_key = resolve(key)
            converted = convert(child)
            if mapped_key:
                output[mapped_key] = converted
            elif isinstance(converted, dict):
                # Drop display-only wrapper labels such as "项目" while
                # retaining their mapped child fields in the row object.
                output.update(converted)
            else:
                output[key] = converted
        return output

    return convert(value)

