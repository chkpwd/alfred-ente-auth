import plistlib
import unittest
from pathlib import Path

INFO_PLIST = Path(__file__).parent.parent / "info.plist"


class WorkflowPlistTests(unittest.TestCase):
    def load_plist(self):
        with open(INFO_PLIST, "rb") as f:
            return plistlib.load(f)

    def test_user_configuration_reflects_ente_cli_v0_4(self):
        plist = self.load_plist()
        configs = {item["variable"]: item for item in plist["userconfigurationconfig"]}
        self.assertNotIn("ENTE_EXPORT_DIR", configs)
        self.assertNotIn("OVERWRITE_EXPORT", configs)
        self.assertIn("ENTE_AUTH_BINARY_PATH", configs)
        self.assertFalse(configs["ENTE_AUTH_BINARY_PATH"]["config"]["required"])
        self.assertIn("ENTE_ACCOUNT", configs)
        self.assertFalse(configs["ENTE_ACCOUNT"]["config"]["required"])
        self.assertIn("FETCH_WEBSITE_ICONS", configs)
        self.assertTrue(configs["FETCH_WEBSITE_ICONS"]["config"]["default"])

    def test_import_keyword_triggers_import_script(self):
        plist = self.load_plist()
        objects_by_uid = {obj["uid"]: obj for obj in plist["objects"]}
        triggers = [
            obj
            for obj in plist["objects"]
            if obj["config"].get("keyword") == "ente import"
        ]
        self.assertEqual(len(triggers), 1)
        trigger = triggers[0]
        self.assertEqual(trigger["type"], "alfred.workflow.input.keyword")

        connections = plist["connections"].get(trigger["uid"], [])
        self.assertEqual(len(connections), 1)
        target = objects_by_uid[connections[0]["destinationuid"]]
        self.assertEqual(target["type"], "alfred.workflow.input.scriptfilter")
        self.assertIn("main.py import", target["config"]["script"])
        self.assertNotIn("keyword", target["config"])

    def test_readme_uses_ente_cli_v0_4_commands(self):
        readme = self.load_plist()["readme"]
        self.assertIn("ente --version", readme)
        self.assertIn("ente account login --app auth", readme)
        self.assertNotIn("ente version", readme)
        self.assertNotIn("ente account add", readme)


if __name__ == "__main__":
    unittest.main()
