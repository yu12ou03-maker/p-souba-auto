import json
import unittest
from unittest.mock import patch

import ver2_private_outbox as outbox


class OutboxUnitTests(unittest.TestCase):
    def test_backup_is_synthetic_and_stable_keyed(self):
        record_id, raw = outbox.make_backup("33400001", "1")
        item = json.loads(raw)
        self.assertEqual(record_id, "outbox_33400001_1")
        self.assertEqual(item["kind"], "synthetic_restore_smoke")
        self.assertEqual(item["record"]["payload"]["fixture"], "synthetic")
        self.assertEqual(item["record"]["business_key"], item["business_key"])

    def test_immutable_write_reuses_identical_record(self):
        raw = b'{"fixture":"synthetic"}'
        with patch.object(outbox, "read_file", return_value=raw), patch.object(outbox, "api") as api:
            status = outbox.put_immutable("t" * 40, ".ver2-outbox/pending/a.json", raw, "test")
        self.assertEqual(status, "ALREADY_PRESENT")
        api.assert_not_called()

    def test_immutable_write_refuses_same_id_different_content(self):
        with patch.object(outbox, "read_file", return_value=b'{"fixture":"synthetic","v":1}'), patch.object(outbox, "api") as api:
            with self.assertRaises(outbox.SafeFailure) as caught:
                outbox.put_immutable("t" * 40, ".ver2-outbox/pending/a.json", b'{"v":2}', "test")
        self.assertEqual(caught.exception.code, "OUTBOX_IMMUTABLE_CONFLICT")
        api.assert_not_called()

    def test_target_path_is_pinned_to_private_repo(self):
        self.assertEqual(outbox.REPO, "yu12ou03-maker/pachinko-monitor")
        self.assertEqual(outbox.BRANCH, "ver2-outbox")

    def test_api_stage_is_safe_and_actionable(self):
        self.assertEqual(outbox.api_stage("/repos/yu12ou03-maker/pachinko-monitor/git/refs"), "branch_create")
        self.assertEqual(outbox.api_stage("/repos/yu12ou03-maker/pachinko-monitor/git/ref/heads/main"), "branch_read")
        self.assertEqual(outbox.api_stage("/repos/yu12ou03-maker/pachinko-monitor/contents/x"), "contents_read_or_write")


    def test_api_stage_separates_contents_operations(self):
        path = "/repos/yu12ou03-maker/pachinko-monitor/contents/.ver2-outbox/pending/test.json"
        self.assertEqual(outbox.api_stage(path, "GET", "contents_prewrite_read"), "contents_prewrite_read")
        self.assertEqual(outbox.api_stage(path, "PUT", "contents_write"), "contents_write")
        self.assertEqual(outbox.api_stage(path, "GET", "contents_postwrite_read"), "contents_postwrite_read")

    def test_403_diagnostic_is_safe_and_actionable(self):
        headers = {"X-Accepted-GitHub-Permissions": "contents=write"}
        body = b'{"message":"Resource not accessible by personal access token"}'
        error = outbox.APIError(403, headers, "contents_write", "PUT", body)
        self.assertEqual(error.status, 403)
        self.assertEqual(error.stage, "contents_write")
        self.assertEqual(error.method, "PUT")
        self.assertEqual(error.accepted_permissions, "contents=write")
        self.assertEqual(error.reason, "PERSONAL_ACCESS_TOKEN_PERMISSION_REQUIRED")
        opaque = outbox.APIError(403, {}, "contents_write", "PUT", b'{"message":"private diagnostic text"}')
        self.assertEqual(opaque.reason, "GITHUB_API_REASON_UNCLASSIFIED")
        self.assertNotIn("private diagnostic text", opaque.reason)


if __name__ == "__main__":
    unittest.main()
