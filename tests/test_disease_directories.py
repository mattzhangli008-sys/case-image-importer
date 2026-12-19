import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app.adapters import BusinessAdapter, AdapterError, _flatten_case_values, candidates, ensure_disease_directories, merge_crf_fields, order_recognition_forms, schema_fields_from_properties, system_candidates
from app import main
from app.main import comparable_value, is_empty_value, persisted_attachment, is_repeatable_definition, prepare_array_changes, prepare_repeatable_changes
from app.config import Settings


class DiseaseDirectoryTests(unittest.TestCase):
    def test_config_user_change_refreshes_auth_and_disease_directories(self):
        original = {
            key: getattr(main.settings, key)
            for key in ("root_path", "system_api_url", "auth_username", "auth_password", "auth_uid", "auth_token")
        }
        try:
            main.settings.auth_username = "old-user"
            main.settings.auth_password = "old-password"
            main.settings.auth_uid = "old-uid"
            main.settings.auth_token = "old-token"
            with patch.object(main, "sync_disease_directories") as sync, \
                    patch.object(main.repo, "save_settings"), \
                    patch.object(main.repo, "save_event"):
                main.put_config(main.ConfigPayload(auth_username="new-user"))

            self.assertEqual(main.settings.auth_username, "new-user")
            self.assertEqual(main.settings.auth_token, "")
            self.assertEqual(main.settings.auth_uid, "")
            sync.assert_called_once_with()
        finally:
            for key, value in original.items():
                setattr(main.settings, key, value)

    def test_config_scan_setting_change_does_not_refresh_disease_directories(self):
        original = main.settings.scan_interval_sec
        try:
            with patch.object(main, "sync_disease_directories") as sync, \
                    patch.object(main.repo, "save_settings"), \
                    patch.object(main.repo, "save_event"):
                main.put_config(main.ConfigPayload(scan_interval_sec=original + 1))
            sync.assert_not_called()
        finally:
            main.settings.scan_interval_sec = original

    def test_schema_uses_api_labels_and_excludes_only_case_number(self):
        fields = schema_fields_from_properties({
            "case_no": {"title": "病例编号"},
            "custom_text": {"title": "检查名称"},
            "custom_value": {},
        })

        self.assertEqual([field["id"] for field in fields], ["custom_text", "custom_value"])
        self.assertEqual([field["label"] for field in fields], ["检查名称", "custom_value"])

    def test_project_schema_normalizes_schema_info_properties(self):
        adapter = BusinessAdapter(Settings(system_api_url="http://system"))
        adapter._get_project_json = Mock(return_value={"data": {
            "version": "v3",
            "schema_info": {"properties": {
                "case_no": {"title": "病例编号"},
                "custom_text": {"title": "检查名称"},
                "custom_value": {"title": "检查结果"},
            }},
        }})

        schema = adapter.schema("LIB7", "Library", {"code": "LIB7"})

        self.assertEqual(schema["version"], "v3")
        self.assertEqual([field["id"] for field in schema["fields"]], ["custom_text", "custom_value"])

    def test_candidates_keep_real_ids_while_returning_schema_labels(self):
        result = candidates("检查名称：血常规\n检查结果：正常", {
            "fields": [
                {"id": "custom_text", "label": "检查名称"},
                {"id": "custom_value", "label": "检查结果"},
                {"id": "case_no", "label": "病例编号"},
            ],
        })

        self.assertEqual([item["field_id"] for item in result], ["custom_text", "custom_value"])
        self.assertEqual([item["field_label"] for item in result], ["检查名称", "检查结果"])
        self.assertEqual([item["normalized_value"] for item in result], ["血常规", "正常"])

    def test_candidates_scale_to_the_full_schema_without_external_model_calls(self):
        schema = {"fields": [{"id": f"field_{i}", "title": f"字段{i}"} for i in range(181)]}

        result = candidates("字段17：命中", schema)

        self.assertEqual(len(result), 181)
        self.assertEqual(result[17]["field_id"], "field_17")
        self.assertEqual(result[17]["normalized_value"], "命中")
        self.assertEqual(sum(item["normalized_value"] is not None for item in result), 1)

    def test_live_case_fields_are_merged_without_inventing_field_ids(self):
        merged = merge_crf_fields(
            {"version": "v1", "fields": [{"id": "schema_field", "label": "Schema 字段"}]},
            {"fields": [{"id": "live_field", "label": "实际字段"}]},
        )

        self.assertEqual([field["id"] for field in merged["fields"]], ["schema_field", "live_field"])

    def test_creates_only_safe_enabled_names_and_preserves_existing_dirs(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "Existing Library").mkdir()
            result = ensure_disease_directories(root, [
                {"name": "Existing Library"},
                {"name": "New Library"},
                {"name": "Disabled", "enabled": False},
                {"name": "../outside"},
                {"name": "New Library"},
            ])

            self.assertEqual(result["created"], ["New Library"])
            self.assertEqual(result["existing"], ["Existing Library"])
            self.assertFalse((root.parent / "outside").exists())

    @patch("app.adapters.httpx.get")
    def test_reads_project_center_list_with_system_auth(self, get):
        response = Mock()
        response.status_code = 200
        response.json.return_value = {
            "code": 200,
            "data": [
                {"name": "Enabled Library", "enabled": True},
                {"name": "Disabled Library", "enabled": False},
            ],
        }
        get.return_value = response
        adapter = BusinessAdapter(Settings(
            system_api_url="http://localhost:18000",
            auth_token="token-value",
            auth_uid="user-1",
        ))

        diseases = adapter.enabled_diseases()

        self.assertEqual([item["name"] for item in diseases], ["Enabled Library"])
        get.assert_called_once_with(
            "http://localhost:18000/api/sys/project/index/show/list",
            headers={"Authorization": "Bearer token-value", "uid": "user-1"},
            timeout=30,
        )

    @patch("app.adapters.httpx.get")
    def test_rejects_system_api_error_envelope(self, get):
        response = Mock()
        response.status_code = 200
        response.json.return_value = {"code": 401, "msg": "authentication required", "data": None}
        get.return_value = response
        adapter = BusinessAdapter(Settings(system_api_url="http://localhost:18000"))

        with self.assertRaises(AdapterError):
            adapter.enabled_diseases()

    @patch("app.adapters.httpx.post")
    @patch("app.adapters.httpx.get")
    def test_logs_in_with_configured_credentials_before_system_request(self, get, post):
        key_response = Mock(status_code=200)
        key_response.json.return_value = {
            "code": 200,
            "data": "MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQCRf7DpnGHK2qK79nhqh2B+pwrcAorUSb3Lxx318bXbvzPnajKWrCt98yBr7kXacxWu1ftluThjj+H1+ebRM0pozrVew4jz5xKPo0xQQCf9UcA5K8FabN792estU/q7OtE6IjIVoqiIWnhCoenvMb0GtSOYSPXXGxhxfwTCTp215QIDAQAB",
        }
        list_response = Mock(status_code=200)
        list_response.json.return_value = {"code": 200, "data": [{"name": "Library"}]}
        get.side_effect = [key_response, list_response]
        login_response = Mock(status_code=200)
        login_response.json.return_value = {"code": 200, "data": {"access_token": "new-token"}}
        post.return_value = login_response

        adapter = BusinessAdapter(Settings(
            system_api_url="http://localhost:18000",
            auth_username="admin",
            auth_password="secret",
        ))

        self.assertEqual(adapter.enabled_diseases()[0]["name"], "Library")
        post.assert_called_once()
        login_url, = post.call_args.args
        self.assertEqual(login_url, "http://localhost:18000/api/sys/auth/login")
        self.assertEqual(post.call_args.kwargs["json"]["username"], "admin")
        self.assertNotEqual(post.call_args.kwargs["json"]["password"], "secret")
        self.assertEqual(get.call_args_list[0].args[0], "http://localhost:18000/api/sys/auth/access/public/key")
        self.assertEqual(get.call_args_list[1].kwargs["headers"]["Authorization"], "Bearer new-token")

    @patch("app.adapters.httpx.post")
    @patch("app.adapters.httpx.get")
    def test_authentication_button_checks_credentials_and_keeps_token(self, get, post):
        key_response = Mock(status_code=200)
        key_response.json.return_value = {"code": 200, "data": "MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQCRf7DpnGHK2qK79nhqh2B+pwrcAorUSb3Lxx318bXbvzPnajKWrCt98yBr7kXacxWu1ftluThjj+H1+ebRM0pozrVew4jz5xKPo0xQQCf9UcA5K8FabN792estU/q7OtE6IjIVoqiIWnhCoenvMb0GtSOYSPXXGxhxfwTCTp215QIDAQAB"}
        get.return_value = key_response
        response = Mock(status_code=200)
        response.json.return_value = {"code": 200, "data": {"access_token": "checked-token"}}
        post.return_value = response

        adapter = BusinessAdapter(Settings(system_api_url="http://localhost:18000", auth_username="admin", auth_password="secret", auth_token="old-token"))
        adapter.test_authentication()

        self.assertEqual(adapter.s.auth_token, "checked-token")
        self.assertEqual(post.call_count, 1)

    @patch("app.adapters.httpx.get")
    def test_matches_project_center_project_to_business_disease(self, get):
        project_response = Mock(status_code=200)
        project_response.json.return_value = {
            "code": 200,
            "data": [{"projectId": "project-7", "projectName": "Library", "code": "LIB7", "uid": "uid-7"}],
        }
        get.return_value = project_response
        adapter = BusinessAdapter(Settings(
            system_api_url="http://system",
            business_api_url="http://business",
            auth_token="token",
        ))

        disease = adapter.match_disease("Library")

        self.assertEqual(disease["id"], "LIB7")
        self.assertEqual(disease["uid"], "uid-7")
        self.assertEqual(get.call_count, 1)

    def test_patient_list_uses_the_unique_patient_row(self):
        adapter = BusinessAdapter(Settings(business_api_url="http://business"))
        adapter._get_json = Mock(return_value=[{"id": "patient-1"}, {"id": "duplicate-from-bad-api"}])

        patient = adapter.patient("disease-1", "patient-1")

        self.assertEqual(patient, {"id": "patient-1"})

    def test_project_patient_lookup_uses_case_number_and_project_uid(self):
        adapter = BusinessAdapter(Settings(system_api_url="http://system", business_api_url="http://business"))
        adapter._get_project_json = Mock(return_value={"data": [{"id": "case-1", "case_no": "P-1"}]})
        project = {"code": "LIB7", "uid": "uid-7", "projectId": "project-7", "name": "Library"}

        patient = adapter.patient("LIB7", "P-1", project)

        self.assertEqual(patient["id"], "case-1")
        adapter._get_project_json.assert_called_once_with(
            project,
            "http://system/api/dr/LIB7/case/management/list",
            params={"case_no": "P-1"},
        )

    def test_project_patient_lookup_rejects_duplicate_active_cases(self):
        adapter = BusinessAdapter(Settings(system_api_url="http://system", business_api_url="http://business"))
        adapter._get_project_json = Mock(return_value={"data": [
            {"id": "new-case", "case_no": "P-1", "create_time": "2026-10-06T07:28:08"},
            {"id": "old-case", "case_no": "P-1", "create_time": "2026-10-05T20:37:21"},
        ]})
        project = {"code": "LIB7", "uid": "uid-7"}

        with self.assertRaises(AdapterError) as error:
            adapter.patient("LIB7", "P-1", project)
        self.assertEqual(error.exception.code, "patient_lookup_ambiguous")

    def test_project_current_case_flattens_grouped_properties(self):
        adapter = BusinessAdapter(Settings(system_api_url="http://system"))
        adapter._get_project_json = Mock(return_value={"data": [{
            "code": "patientInformation",
            "properties": [
                {"code": "case_no", "ref_id": "case_no", "value": "P-1"},
                {"code": "name", "ref_id": "name", "value": None},
            ],
        }]})

        current = adapter.current_case("case-1", {"code": "LIB7", "uid": "uid-7"})

        self.assertEqual(current["values"]["case_no"], {"value": "P-1"})
        self.assertEqual(current["values"]["name"], {"value": None})

    def test_project_current_case_exposes_live_crf_fields(self):
        adapter = BusinessAdapter(Settings(system_api_url="http://system"))
        adapter._get_project_json = Mock(return_value={"data": [
            {"code": "patientInformation", "properties": [
                {"code": "custom_field", "ref_id": "custom_field", "label": "实际字段", "value": "x"},
            ]},
        ]})

        current = adapter.current_case("case-1", {"code": "LIB7"})

        self.assertEqual(current["fields"], [{
            "code": "custom_field", "ref_id": "custom_field", "label": "实际字段", "value": "x",
            "id": "custom_field", "name": "custom_field",
        }])

    def test_project_current_case_merges_persisted_flat_values_for_readback(self):
        adapter = BusinessAdapter(Settings(system_api_url="http://system"))
        adapter._get_project_json = Mock(side_effect=[
            {"data": [{"code": "patientInformation", "properties": [
                {"code": "wBC", "ref_id": "wBC", "value": ""},
            ]}]},
            {"data": {"wBC": {"value": 9.6}, "detectedGene": "KRAS/NRAS/BRAF"}},
        ])

        current = adapter.current_case("case-1", {"code": "LIB7"})

        self.assertEqual(current["values"]["wBC"], {"value": 9.6})
        self.assertEqual(current["values"]["detectedGene"], "KRAS/NRAS/BRAF")

    @patch("app.adapters.httpx.post")
    def test_creates_patient_when_case_number_is_missing(self, post):
        response = Mock(status_code=200)
        response.json.return_value = {"code": 200, "data": {"id": "case-2", "case_no": "P-2"}}
        post.return_value = response
        adapter = BusinessAdapter(Settings(system_api_url="http://system"))
        project = {"code": "LIB7", "uid": "uid-7", "projectId": "project-7", "name": "Library"}

        patient = adapter.create_patient("P-2", project)

        self.assertEqual(patient["id"], "case-2")
        post.assert_called_once_with(
            "http://system/api/dr/LIB7/case/disease/add",
            json={
                "is_submit": False,
                "is_temporary": False,
                "disease_data": {"case_no": "P-2"},
                "channel_name": "Library",
            },
            headers={"uid": "uid-7"},
            timeout=60,
        )

    @patch("app.adapters.httpx.put")
    @patch("app.adapters.httpx.post")
    def test_project_attachment_uses_presigned_upload_and_relation(self, post, put):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "report.jpg"
            path.write_bytes(b"image-bytes")
            presigned = Mock(status_code=200)
            # Real OutUrlSchema includes the inherited null data field.
            presigned.json.return_value = {"code": 200, "data": None, "msg": "", "error": "", "url": "http://storage.local/signed/report.jpg"}
            relation = Mock(status_code=200)
            relation.json.return_value = {"code": 200, "data": {"id": "relation-1"}}
            post.side_effect = [presigned, relation]
            put.return_value = Mock(status_code=200)
            adapter = BusinessAdapter(Settings(system_api_url="http://system"))
            project = {"code": "LIB7", "uid": "uid-7", "form_id": 128}

            file_key = adapter.attach("case-1", path, "idem-1", project)

            self.assertEqual(len(file_key), 32)
            self.assertEqual(post.call_args_list[0].kwargs["json"]["file_type"], "jpg")
            self.assertEqual(put.call_args.args[0], "http://storage.local/signed/report.jpg")
            self.assertEqual(put.call_args.kwargs["headers"]["Content-Type"], "image/jpeg")
            relation_payload = post.call_args_list[1].kwargs["json"]["data"][0]
            self.assertEqual(relation_payload["case_id"], "case-1")
            self.assertEqual(relation_payload["form_code"], "128")
            self.assertEqual(relation_payload["file_name"], "report.jpg")









    def test_system_candidates_preserve_real_field_ids(self):
        result = system_candidates({"results": [{"form": {"code": "patientInformation"}, "gpt_result": {"name": "Zhang", "gender": "M"}}]}, {"fields": [{"id": "name", "label": "Patient name"}, {"id": "gender", "label": "Gender"}]})

        self.assertEqual({item["field_id"]: item["normalized_value"] for item in result}, {"name": "Zhang", "gender": "M"})

    def test_system_candidates_prefer_normalized_properties_from_recognizer(self):
        result = system_candidates({"results": [{
            "form": {"code": "patientInformation"},
            "properties": {"code": "patientInformation", "properties": [
                {"code": "name", "data_type": "string", "show_type": "input", "value": "Zhang"},
                {"code": "age", "data_type": "number", "show_type": "number", "value": 19},
                {"code": "visitDate", "data_type": "date", "show_type": "date", "value": "2024-12-31 00:00:00"},
            ]},
            "gpt_result": {"name": "wrong display label", "age": {"数值": 19}},
        }]}, {"fields": [
            {"id": "name", "label": "Patient name", "show_type": "input"},
            {"id": "age", "label": "Age", "show_type": "number", "has_unit": "Y"},
            {"id": "visitDate", "label": "Visit date", "show_type": "date"},
        ]})

        values = {item["field_id"]: item["normalized_value"] for item in result}
        self.assertEqual(values["name"], "Zhang")
        self.assertEqual(values["age"], {"value": 19})
        self.assertEqual(values["visitDate"], "2024-12-31")

    def test_system_candidates_do_not_submit_model_placeholders_when_properties_exist(self):
        result = system_candidates({"results": [{
            "form": {"code": "patientInformation"},
            "properties": {"code": "patientInformation", "properties": [
                {"code": "name", "value": "Zhang"},
            ]},
            "gpt_result": {"name": "Zhang", "hospitalizationTotalCost": "None"},
        }]}, {"fields": [
            {"id": "name", "label": "Patient name"},
            {"id": "hospitalizationTotalCost", "label": "Total cost"},
        ]})

        values = {item["field_id"]: item["normalized_value"] for item in result}
        self.assertEqual(values["name"], "Zhang")
        self.assertIsNone(values["hospitalizationTotalCost"])

    def test_system_candidates_do_not_submit_null_model_placeholders_without_properties(self):
        result = system_candidates({"results": [{
            "form": {"code": "patientInformation"},
            "gpt_result": {
                "name": "Zhang",
                "hospitalizationTotalCost": None,
                "outT4OfT4PocketAmountForHospitalization": "null",
            },
        }]}, {"fields": [
            {"id": "name", "label": "Patient name"},
            {"id": "hospitalizationTotalCost", "label": "Total cost"},
            {"id": "outT4OfT4PocketAmountForHospitalization", "label": "Out of pocket"},
        ]})

        values = {item["field_id"]: item["normalized_value"] for item in result}
        self.assertEqual(values["name"], "Zhang")
        self.assertIsNone(values["hospitalizationTotalCost"])
        self.assertIsNone(values["outT4OfT4PocketAmountForHospitalization"])

    def test_nested_case_value_is_empty_for_fill_empty_policy(self):
        self.assertTrue(is_empty_value({"value": {"value": None, "unit": "岁"}}))
        self.assertFalse(is_empty_value({"value": {"value": 19, "unit": "岁"}}))
        self.assertIsNone(comparable_value({"value": {"value": None, "unit": "岁"}}))
        self.assertEqual(comparable_value({"value": {"value": 19, "unit": "岁"}}), 19)

    def test_repeatable_crf_appends_after_existing_nonempty_occurrence(self):
        changes, decisions = prepare_repeatable_changes(
            {"lab_result": {"value": 8.1}},
            {"values": {"lab_result": {"value": {"value": 7.2}}}, "forms": []},
            {"fields": [{"id": "lab_result", "data_type": "array"}]},
        )

        self.assertEqual(changes["lab_result"], [7.2, {"value": 8.1}])
        self.assertEqual(decisions[0]["action"], "append")

    def test_array_form_packs_flat_children_into_one_new_row(self):
        changes, decisions = prepare_array_changes(
            {"wBC": 2.86, "hGB": 30.0},
            {"values": {"labTest": []}},
            {"fields": [{
                "id": "labTest",
                "type": ["array", "null"],
                "items": {"properties": {
                    "wBC": {"title": "White blood cells"},
                    "hGB": {"title": "Hemoglobin"},
                }},
            }]},
        )

        self.assertEqual(changes, {"labTest": [{"wBC": 2.86, "hGB": 30.0}]})
        self.assertEqual(decisions[0]["action"], "new")

    def test_array_form_appends_row_without_overwriting_existing_rows(self):
        changes, decisions = prepare_array_changes(
            {"wBC": 2.86},
            {"values": {"labTest": [{"wBC": 4.1}]}},
            {"fields": [{
                "id": "labTest",
                "type": ["array", "null"],
                "items": {"properties": {"wBC": {"title": "White blood cells"}}},
            }]},
        )

        self.assertEqual(changes, {"labTest": [{"wBC": 4.1}, {"wBC": 2.86}]})
        self.assertEqual(decisions[0]["action"], "append")

    def test_repeatable_crf_reuses_empty_occurrence_and_preserves_zero_false(self):
        changes, decisions = prepare_repeatable_changes(
            {"lab_result": 0, "flag": False},
            {"values": {"lab_result": None, "flag": False}, "forms": []},
            {"fields": [
                {"id": "lab_result", "repeatable": True},
                {"id": "flag", "repeatable": True},
            ]},
        )

        self.assertEqual(changes, {"lab_result": 0, "flag": False})
        self.assertEqual([item["action"] for item in decisions], ["reuse_empty", "reuse_existing"])
        self.assertFalse(is_empty_value(0))
        self.assertFalse(is_empty_value(False))

    def test_case_flatten_preserves_repeated_group_values(self):
        values = _flatten_case_values([
            {"code": "lab", "properties": [{"code": "result", "ref_id": "result", "value": 7}]},
            {"code": "lab", "properties": [{"code": "result", "ref_id": "result", "value": 8}]},
        ])

        self.assertEqual(values["result"], [{"value": 7}, {"value": 8}])

    def test_case_flatten_recurses_through_nested_groups(self):
        values = _flatten_case_values([
            {"code": "labTest", "properties": [{
                "code": "labTest", "properties": [
                    {"code": "wBC", "value": {"value": 9.6}},
                ],
            }]},
        ])

        self.assertEqual(values["wBC"], {"value": {"value": 9.6}})

    def test_repeatable_form_marks_all_child_fields_as_one_repeatable_group(self):
        changes, decisions = prepare_repeatable_changes(
            {"white_cells": 6, "platelets": 200},
            {"values": {"white_cells": 5, "platelets": 180}, "forms": []},
            {"forms": [{
                "code": "lab",
                "data_type": "array",
                "properties": [
                    {"code": "white_cells", "value": None},
                    {"code": "platelets", "value": None},
                ],
            }]},
        )

        self.assertEqual(changes["white_cells"], [5, 6])
        self.assertEqual(changes["platelets"], [180, 200])
        self.assertEqual(len([item for item in decisions if item["action"] == "append"]), 2)


    def test_nonrepeatable_definition_does_not_append(self):
        changes, decisions = prepare_repeatable_changes(
            {"name": "new"},
            {"values": {"name": "old"}, "forms": []},
            {"fields": [{"id": "name", "data_type": "string"}]},
        )

        self.assertEqual(changes, {"name": "new"})
        self.assertEqual(decisions, [])
        self.assertFalse(is_repeatable_definition({"id": "name", "data_type": "string"}))

    def test_persisted_attachment_is_reused_on_retry(self):
        path = Path("/tmp/original.jpg")
        attachment = persisted_attachment({
            "attachment_id": "file-key-1",
            "attachment_url": "http://storage/image.jpg",
            "attachment_file_name": "uploaded.jpg",
            "attachment_file_type": "jpg",
        }, path)

        self.assertEqual(attachment, {
            "file_key": "file-key-1",
            "url": "http://storage/image.jpg",
            "file_name": "uploaded.jpg",
            "file_type": "jpg",
        })
        self.assertIsNone(persisted_attachment({}, path))

    def test_persisted_project_attachment_without_url_is_reuploaded(self):
        path = Path("/tmp/original.jpg")
        task = {
            "attachment_id": "file-key-1",
            "attachment_url": None,
            "attachment_file_name": "uploaded.jpg",
            "attachment_file_type": "jpg",
        }

        self.assertIsNone(persisted_attachment(task, path, require_url=True))
        self.assertEqual(persisted_attachment(task, path, require_url=False)["file_key"], "file-key-1")

    def test_system_candidates_keep_structured_group_under_real_group_id(self):
        result = system_candidates({"results": [{"form": {"code": "labTest"}, "gpt_result": {"项目": {"白细胞": {"结果数值": 7.82}}}}]}, {"fields": [{"id": "labTest", "label": "Laboratory", "items": {"properties": {"wBC": {"title": "白细胞计数"}}}}]})

        item = result[0]
        self.assertEqual(item["field_id"], "labTest")
        self.assertIn('"wBC"', item["normalized_value"])
        self.assertEqual(item["confidence"], 0.55)

    def test_project_save_uses_required_update_envelope(self):
        response = Mock(status_code=200)
        response.raise_for_status.return_value = None
        response.json.return_value = {"code": 200}
        adapter = BusinessAdapter(Settings(system_api_url="http://system"))
        project = {"code": "LIB7", "uid": "uid-7"}
        changes = {"custom_text": "Blood test"}

        with patch("app.adapters.httpx.put", return_value=response) as put:
            adapter.save("case-1", changes, "v1", "idem-1", project)

        self.assertEqual(put.call_args.kwargs["json"], {
            "id": "case-1",
            "is_temporary": False,
            "disease_data": changes,
        })

    def test_project_save_includes_case_number_when_available(self):
        response = Mock(status_code=200)
        response.raise_for_status.return_value = None
        response.json.return_value = {"code": 200}
        adapter = BusinessAdapter(Settings(system_api_url="http://system"))

        with patch("app.adapters.httpx.put", return_value=response) as put:
            adapter.save("case-1", {"name": "Zhang"}, "v1", "idem-1", {"code": "LIB7"}, "P-1")

        self.assertEqual(put.call_args.kwargs["json"]["case_no"], "P-1")

    def test_project_save_preserves_server_validation_detail(self):
        response = Mock(status_code=422)
        response.raise_for_status.side_effect = __import__("httpx").HTTPStatusError(
            "422 Unprocessable Entity", request=Mock(), response=response
        )
        response.json.return_value = {"detail": [{"loc": ["body", "disease_data"], "msg": "field required"}]}
        adapter = BusinessAdapter(Settings(system_api_url="http://system"))

        with patch("app.adapters.httpx.put", return_value=response):
            with self.assertRaises(AdapterError) as raised:
                adapter.save("case-1", {"custom_text": "Blood test"}, "v1", "idem-1", {"code": "LIB7"})

        self.assertIn("disease_data", str(raised.exception))

    def test_project_save_rejects_business_error_in_http_200_response(self):
        response = Mock(status_code=200)
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "code": 422,
            "msg": "数据校验失败",
            "error": {"labTest": {"wBC": "枚举值校验失败"}},
        }
        adapter = BusinessAdapter(Settings(system_api_url="http://system"))

        with patch("app.adapters.httpx.put", return_value=response):
            with self.assertRaises(AdapterError) as raised:
                adapter.save("case-1", {"labTest": [{"wBC": "6.55"}]}, None, "idem-1", {"code": "LIB7"})

        self.assertEqual(raised.exception.code, "api_failed")
        self.assertIn("422", str(raised.exception))
        self.assertIn("枚举值校验失败", str(raised.exception))

    def test_verify_case_values_requires_each_submitted_field_to_be_visible(self):
        adapter = BusinessAdapter(Settings(system_api_url="http://system"))
        adapter._get_project_json = Mock(return_value={"data": [{
            "code": "patientInformation",
            "properties": [
                {"code": "name", "value": "Zhang"},
                {"code": "age", "value": 19},
            ],
        }]})

        result = adapter.verify_case_values("case-1", {"name": "Zhang", "age": 19}, {"code": "LIB7"}, attempts=1)

        self.assertEqual(result["verified"], ["name", "age"])
        self.assertEqual(result["missing"], [])

    def test_verify_case_values_rejects_accepted_but_unpersisted_update(self):
        adapter = BusinessAdapter(Settings(system_api_url="http://system"))
        adapter._get_project_json = Mock(return_value={"data": [{
            "code": "patientInformation",
            "properties": [{"code": "name", "value": None}],
        }]})

        with self.assertRaises(AdapterError) as raised:
            adapter.verify_case_values("case-1", {"name": "Zhang"}, {"code": "LIB7"}, attempts=1)

        self.assertEqual(raised.exception.code, "write_not_persisted")
        self.assertIn("name", str(raised.exception))

    def test_verify_case_values_ignores_null_like_expected_placeholders(self):
        adapter = BusinessAdapter(Settings(system_api_url="http://system"))
        adapter.current_case = Mock(side_effect=AssertionError("empty expectations must not trigger a read"))

        result = adapter.verify_case_values(
            "case-1",
            {"cost": None, "out_of_pocket": "null", "unit_value": {"value": None}},
            {"code": "LIB7"},
            attempts=1,
        )

        self.assertEqual(result, {"verified": [], "missing": [], "mismatched": [], "attempts": 0})
        adapter.current_case.assert_not_called()

    def test_verify_system_values_accepts_nonempty_display_labels(self):
        adapter = BusinessAdapter(Settings(system_api_url="http://system"))
        adapter._get_project_json = Mock(return_value={"data": [{
            "code": "patientInformation",
            "properties": [{"code": "gender", "value": "男"}],
        }]})

        result = adapter.verify_case_values(
            "case-1",
            {"gender": "0"},
            {"code": "LIB7"},
            attempts=1,
            allow_nonempty_mismatch=True,
        )

        self.assertEqual(result["verified"], ["gender"])
        self.assertEqual(result["mismatched"], [])


if __name__ == "__main__":
    unittest.main()
