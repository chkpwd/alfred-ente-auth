import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.ente_auth import EnteAuth

ROOT = Path(__file__).parent.parent
URI = "otpauth://totp/Example:person?secret=JBSWY3DPEHPK3PXP"

# Stand-ins for the Ente CLI, matching how v0.3.0 and v0.4.9 respond to the commands we use
LEGACY_CLI = f"""#!/bin/sh
case "$*" in
  version) echo "Version v0.3.0" ;;
  export)
    if [ -d "$EXPORT_DIR" ]; then echo '{URI}' > "$EXPORT_DIR/ente_auth.txt"
    else echo "error: path does not exist" >&2; fi ;;
  *) echo "Error: unknown command" >&2; exit 1 ;;
esac
"""
CURRENT_CLI = f"""#!/bin/sh
case "$*" in
  --version) echo "ente 0.4.9" ;;
  "auth export --plaintext --no-input --output "*)
    [ -z "$LOGGED_OUT" ] || {{ echo "Error: no accounts; use account login --app <APP>" >&2; exit 1; }}
    [ ! -e "$6" ] || {{ echo "Error: output already exists: $6" >&2; exit 1; }}
    [ -d "$(dirname "$6")" ] || {{ echo "Error: output parent directory does not exist" >&2; exit 1; }}
    echo '{URI}' > "$6" ;;
  *) echo "error: '$1' has been replaced" >&2; exit 2 ;;
esac
"""


class EnteAuthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.binary = Path(tmp.name) / "ente"
        self.export_path = Path(tmp.name) / "my exports" / "ente_auth.txt"
        env = patch.dict(
            os.environ,
            {
                "ENTE_AUTH_BINARY_PATH": str(self.binary),
                "ENTE_EXPORT_DIR": str(self.export_path.parent),
                "EXPORT_DIR": str(self.export_path.parent),
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def install(self, script: str) -> None:
        self.binary.write_text(script)
        self.binary.chmod(0o755)

    def test_exports_with_either_cli(self):
        for name, script in [("legacy", LEGACY_CLI), ("current", CURRENT_CLI)]:
            with self.subTest(name):
                self.install(script)
                ente_auth = EnteAuth()
                self.assertEqual(ente_auth.uses_legacy_cli, name == "legacy")

                # The first export creates the directory, the second replaces the file
                for _ in range(2):
                    ente_auth.export_ente_auth_accounts(self.export_path, True)
                    self.assertEqual(self.export_path.read_text().strip(), URI)

                ente_auth.delete_ente_export(self.export_path)
                self.export_path.parent.rmdir()

    def test_failed_export_reports_the_cli_message(self):
        self.install(CURRENT_CLI)
        with patch.dict(os.environ, {"LOGGED_OUT": "1"}):
            with self.assertRaisesRegex(OSError, "use account login"):
                EnteAuth().export_ente_auth_accounts(self.export_path, True)

    def test_missing_or_unusable_binary(self):
        with self.assertRaisesRegex(OSError, "not found"):
            EnteAuth()
        self.install("#!/bin/sh\nexit 1\n")
        with self.assertRaisesRegex(OSError, "not found"):
            EnteAuth()

    def test_import_shows_cli_problems_in_alfred(self):
        def run_import() -> dict:
            result = subprocess.run(
                [sys.executable, "main.py", "import"],
                cwd=ROOT,
                capture_output=True,
                text=True,
            )
            [item] = json.loads(result.stdout)["items"]
            return item

        self.assertEqual(run_import()["title"], "Failed to run the Ente CLI")

        self.install(CURRENT_CLI)
        with patch.dict(os.environ, {"LOGGED_OUT": "1"}):
            item = run_import()
        self.assertEqual(item["title"], "Failed to export TOTP data")
        self.assertIn("use account login", item["subtitle"])


if __name__ == "__main__":
    unittest.main()
