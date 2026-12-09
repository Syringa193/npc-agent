"""Studio 外显边界的脱敏投影测试。"""

import json
import unittest

from studio.redaction import REDACTED, Redactor


class RedactionTest(unittest.TestCase):
    """敏感字段与已知秘密值的递归脱敏。"""

    def test_redacts_sensitive_fields_and_known_secret_values(self):
        """secrets 字段整段替换，同一负载中出现的秘密文本也替换。"""
        payload = {
            "card": {"secrets": ["塔钥匙"]},
            "events": [{"text": "塔钥匙在钟楼"}],
            "auth": {"authorization": "Bearer secret"},
        }
        result = Redactor().redact(payload)
        self.assertEqual(result["card"]["secrets"], REDACTED)
        self.assertEqual(result["auth"]["authorization"], REDACTED)
        self.assertNotIn("塔钥匙", json.dumps(result, ensure_ascii=False))
        self.assertEqual(payload["card"]["secrets"], ["塔钥匙"])

    def test_short_secret_values_do_not_replace_all_text(self):
        """过短的敏感值不参与全文替换，避免误伤普通界面文本。"""
        payload = {"secrets": {"pin": "1"}, "events": [{"text": "第 1 回合"}]}
        result = Redactor().redact(payload)
        self.assertEqual(result["events"][0]["text"], "第 1 回合")
        self.assertEqual(result["secrets"], REDACTED)
