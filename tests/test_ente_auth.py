import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from src import ente_auth, models
from src.ente_auth import EnteAuth
from src.models import AlfredOutputItemIcon, TotpAccount, TotpAccounts
from src.store_keychain import ente_export_to_keychain
from src.totp_accounts_manager import format_totp_result, parse_ente_export
from src.utils import fuzzy_search_accounts

SECRET = "JBSWY3DPEHPK3PXP"


class EnteAuthBinaryDiscoveryTests(unittest.TestCase):
    def test_check_ente_binary_uses_double_dash_version(self):
        with patch("src.ente_auth.subprocess.run") as mock_run:
            self.assertTrue(EnteAuth.check_ente_binary(Path("/opt/homebrew/bin/ente")))
        mock_run.assert_called_once_with(
            ["/opt/homebrew/bin/ente", "--version"],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def test_check_ente_binary_returns_false_on_missing_or_legacy_binary(self):
        for exc in [
            FileNotFoundError("not found"),
            PermissionError("denied"),
            subprocess.CalledProcessError(2, ["ente", "--version"]),
        ]:
            with self.subTest(exc=type(exc).__name__):
                with patch("src.ente_auth.subprocess.run", side_effect=exc):
                    self.assertFalse(EnteAuth.check_ente_binary(Path("/missing/ente")))

    def test_uses_configured_binary_path(self):
        with (
            patch.dict(os.environ, {"ENTE_AUTH_BINARY_PATH": "/custom/bin/ente"}),
            patch.object(
                EnteAuth, "check_ente_binary", return_value=True
            ) as mock_check,
        ):
            client = EnteAuth()
        self.assertEqual(client.ente_auth_binary_path, Path("/custom/bin/ente"))
        mock_check.assert_called_once_with(Path("/custom/bin/ente"))

    def test_raises_when_configured_binary_path_is_invalid(self):
        with (
            patch.dict(os.environ, {"ENTE_AUTH_BINARY_PATH": "/bad/ente"}),
            patch.object(EnteAuth, "check_ente_binary", return_value=False),
        ):
            with self.assertRaises(OSError):
                EnteAuth()

    def test_auto_detects_from_default_locations_when_not_on_path(self):
        expected = Path("/opt/homebrew/bin/ente")
        with (
            patch.dict(os.environ, {"ENTE_AUTH_BINARY_PATH": ""}, clear=False),
            patch("src.ente_auth.shutil.which", return_value=None),
            patch.object(
                ente_auth,
                "DEFAULT_ENTE_BINARY_PATHS",
                (expected, Path("/usr/local/bin/ente")),
            ),
            patch.object(
                EnteAuth,
                "check_ente_binary",
                side_effect=lambda p: p == expected,
            ),
        ):
            client = EnteAuth()
        self.assertEqual(client.ente_auth_binary_path, expected)

    def test_auto_detect_raises_when_no_binary_is_available(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("src.ente_auth.shutil.which", return_value=None),
            patch.object(EnteAuth, "check_ente_binary", return_value=False),
        ):
            with self.assertRaises(OSError):
                EnteAuth()


class EnteAuthExportTests(unittest.TestCase):
    def make_client(self) -> EnteAuth:
        with (
            patch.dict(os.environ, {"ENTE_AUTH_BINARY_PATH": "/opt/homebrew/bin/ente"}),
            patch.object(EnteAuth, "check_ente_binary", return_value=True),
        ):
            return EnteAuth()

    def test_export_streams_plaintext_to_stdout(self):
        client = self.make_client()
        sample = f"otpauth://totp/Example:user?secret={SECRET}&issuer=Example\n"
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=sample, stderr=""
        )
        with patch("src.ente_auth.subprocess.run", return_value=completed) as mock_run:
            output = client.export_ente_auth_accounts()

        self.assertEqual(output, sample)
        mock_run.assert_called_once_with(
            [
                "/opt/homebrew/bin/ente",
                "auth",
                "export",
                "--no-input",
                "--plaintext",
                "--output",
                "-",
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )

    def test_export_passes_account_option_when_configured(self):
        client = self.make_client()
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        with patch("src.ente_auth.subprocess.run", return_value=completed) as mock_run:
            client.export_ente_auth_accounts(account="personal")

        called_cmd = mock_run.call_args.args[0]
        self.assertEqual(called_cmd[-2:], ["--account", "personal"])

    def test_export_error_surfaces_stderr_without_leaking_stdout(self):
        client = self.make_client()
        err = subprocess.CalledProcessError(
            returncode=1,
            cmd=["/opt/homebrew/bin/ente", "auth", "export"],
            output=f"otpauth://totp/Secret:user?secret={SECRET}",
            stderr="Error: no accounts; use account login --app <APP>\n",
        )
        with patch("src.ente_auth.subprocess.run", side_effect=err):
            with self.assertRaises(RuntimeError) as ctx:
                client.export_ente_auth_accounts()

        self.assertIn("no accounts; use account login --app <APP>", str(ctx.exception))
        self.assertNotIn(SECRET, str(ctx.exception))


class ParseEnteExportTests(unittest.TestCase):
    def test_parses_plaintext_uris_and_skips_trashed(self):
        active_query = urlencode(
            {
                "secret": SECRET,
                "period": "30",
                "codeDisplay": json.dumps(
                    {"pinned": True, "lastUsedAt": 100, "tapCount": 3}
                ),
            }
        )
        trashed_query = urlencode(
            {
                "secret": SECRET,
                "period": "30",
                "codeDisplay": json.dumps({"trashed": True}),
            }
        )
        export_text = "\n".join(
            [
                f"otpauth://totp/GitHub:octocat?{active_query}",
                f"otpauth://totp/OldService:user?{trashed_query}",
            ]
        )

        accounts = parse_ente_export(export_text)

        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0].service_name, "GitHub")
        self.assertEqual(accounts[0].username, "octocat")
        self.assertEqual(accounts[0].period, 30)
        self.assertTrue(accounts[0].pinned)
        self.assertEqual(accounts[0].tap_count, 3)

    def test_parses_icon_src_and_icon_id_from_code_display(self):
        query = urlencode(
            {
                "secret": SECRET,
                "issuer": "Work Portal",
                "codeDisplay": json.dumps(
                    {"iconSrc": "customIcon", "iconID": "GitHub"}
                ),
            }
        )
        accounts = parse_ente_export(f"otpauth://totp/Work:user?{query}")
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0].icon_src, "customIcon")
        self.assertEqual(accounts[0].icon_id, "GitHub")

    def test_prefers_issuer_query_param_over_path_prefix(self):
        export_text = "\n".join(
            [
                f"otpauth://totp/VCA%20INC:user1@example.com?secret={SECRET}&issuer=Microsoft",
                f"otpauth://totp/Unif.io:user2@example.com?secret={SECRET}&issuer=Microsoft",
                f"otpauth://totp/Microsoft.com:user3@example.com?secret={SECRET}",
            ]
        )

        accounts = parse_ente_export(export_text)

        self.assertEqual(
            [(a.service_name, a.username) for a in accounts],
            [
                ("Microsoft", "user1@example.com"),
                ("Microsoft", "user2@example.com"),
                ("Microsoft.com", "user3@example.com"),
            ],
        )
        matches = fuzzy_search_accounts("microsoft", accounts)
        self.assertEqual(len(matches), 3)
        self.assertEqual(
            {a.username for a in matches},
            {"user1@example.com", "user2@example.com", "user3@example.com"},
        )

    def test_issuer_handles_single_part_empty_prefix_and_blank_issuer(self):
        export_text = "\n".join(
            [
                f"otpauth://totp/alice@example.com?secret={SECRET}&issuer=GitHub",
                f"otpauth://totp/Porkbun?secret={SECRET}&issuer=Porkbun",
                f"otpauth://totp/:bob@example.com?secret={SECRET}&issuer=Example",
                f"otpauth://totp/Fallback:%20carol@example.com?secret={SECRET}&issuer=%20%20",
            ]
        )

        accounts = parse_ente_export(export_text)

        self.assertEqual(
            [(a.service_name, a.username) for a in accounts],
            [
                ("GitHub", "alice@example.com"),
                ("Porkbun", ""),
                ("Example", "bob@example.com"),
                ("Fallback", "carol@example.com"),
            ],
        )

    def test_normalizes_whitespace_and_hyphens_in_secret(self):
        export_text = f"otpauth://totp/WhistleVPN:user?secret={SECRET[:8]}%0A{SECRET[8:12]}-{SECRET[12:]}&period=30"
        accounts = parse_ente_export(export_text)
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0].secret, SECRET)

    def test_missing_secret_raises_without_leaking_uri(self):
        uri = "otpauth://totp/Example:user?period=30&note=sensitive"
        with self.assertRaises(KeyError) as ctx:
            parse_ente_export(uri)
        self.assertNotIn("sensitive", str(ctx.exception))


class FormatTotpResultTests(unittest.TestCase):
    def test_formats_secret_with_embedded_newline_and_isolates_invalid_entries(self):
        accounts = TotpAccounts(
            [
                TotpAccount(
                    service_name="WhistleVPN",
                    username="user@example.com",
                    secret=f"{SECRET}\n",
                ),
                TotpAccount(
                    service_name="BrokenService",
                    username="broken@example.com",
                    secret="NOT!VALID!BASE32",
                ),
                TotpAccount(
                    service_name="GitHub",
                    username="octocat",
                    secret=SECRET,
                ),
            ]
        )

        output = format_totp_result(accounts, uid_seed="test")
        items_by_title = {item.title: item for item in output.items}

        self.assertEqual(len(output.items), 3)
        self.assertNotIn(
            "Unexpected error in format_totp_result function.", items_by_title
        )
        self.assertIn("Current TOTP:", items_by_title["WhistleVPN"].subtitle)
        self.assertIsNotNone(items_by_title["WhistleVPN"].arg)
        self.assertIn("Current TOTP:", items_by_title["GitHub"].subtitle)
        self.assertEqual(
            items_by_title["BrokenService"].subtitle,
            "Unable to generate TOTP code (invalid secret)",
        )
        self.assertFalse(items_by_title["BrokenService"].valid)
        self.assertIsNone(items_by_title["BrokenService"].arg)
        self.assertFalse(items_by_title["BrokenService"].to_dict()["valid"])


class ModelIconAndLegacyJsonTests(unittest.TestCase):
    def test_icon_from_account_prefers_icon_file_and_blocks_traversal(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            icons_dir = Path(tmpdir)
            cached = icons_dir / "custom-microsoft.svg"
            cached.write_text("<svg/>", encoding="utf-8")
            legacy = icons_dir / "github.svg"
            legacy.write_text("<svg/>", encoding="utf-8")

            with patch.object(models, "ICONS_FOLDER", icons_dir):
                acct = TotpAccount(
                    service_name="Microsoft",
                    username="u",
                    secret=SECRET,
                    icon_file="custom-microsoft.svg",
                )
                self.assertEqual(
                    AlfredOutputItemIcon.from_account(acct).path, str(cached)
                )

                traversal = TotpAccount(
                    service_name="GitHub",
                    username="u",
                    secret=SECRET,
                    icon_file="../custom-microsoft.svg",
                )
                self.assertEqual(
                    AlfredOutputItemIcon.from_account(
                        traversal, fallback_service_name="github"
                    ).path,
                    str(legacy),
                )

                missing = TotpAccount(
                    service_name="Unknown", username="u", secret=SECRET
                )
                self.assertEqual(
                    AlfredOutputItemIcon.from_account(missing).path, "icon.png"
                )

    def test_format_totp_result_uses_resolved_account_icon(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            icons_dir = Path(tmpdir)
            icon_path = icons_dir / "web-1234.png"
            icon_path.write_bytes(b"png")
            accounts = TotpAccounts(
                [
                    TotpAccount(
                        service_name="dnssimple.com",
                        username="u",
                        secret=SECRET,
                        icon_file="web-1234.png",
                    )
                ]
            )
            with patch.object(models, "ICONS_FOLDER", icons_dir):
                output = format_totp_result(accounts, uid_seed="seed")
            self.assertEqual(output.items[0].icon.path, str(icon_path))  # type: ignore[union-attr]

    def test_from_json_supports_legacy_keychain_formats_and_unknown_keys(self):
        # v2.0.0 - v2.2.2 dict format
        v2_json = json.dumps(
            {"GitHub": {"username": "octocat", "secret": SECRET, "period": 30}}
        )
        v2_accounts = TotpAccounts.from_json(v2_json)
        self.assertEqual(len(v2_accounts), 1)
        self.assertEqual(v2_accounts[0].service_name, "GitHub")
        self.assertEqual(v2_accounts[0].username, "octocat")

        # Pre-v2.0.0 list-of-pairs dict format
        v1_json = json.dumps({"GitHub": [["octocat", SECRET]]})
        v1_accounts = TotpAccounts.from_json(v1_json)
        self.assertEqual(len(v1_accounts), 1)
        self.assertEqual(v1_accounts[0].secret, SECRET)

        # Forward compatibility: ignores unknown fields
        extra_json = json.dumps(
            [
                {
                    "service_name": "GitHub",
                    "username": "octocat",
                    "secret": SECRET,
                    "future_field": True,
                }
            ]
        )
        extra_accounts = TotpAccounts.from_json(extra_json)
        self.assertEqual(extra_accounts[0].service_name, "GitHub")

        # Corrupt / unrecognized format raises helpful ValueError
        with self.assertRaises(ValueError) as ctx:
            TotpAccounts.from_json('"not-an-account-list"')
        self.assertIn("ente import", str(ctx.exception))


class StoreKeychainTests(unittest.TestCase):
    def test_ente_export_to_keychain_stores_parsed_accounts(self):
        sample = (
            f"otpauth://totp/GitHub:octocat?secret={SECRET}&issuer=GitHub&period=30\n"
        )
        with patch("keyring.set_password") as mock_set_password:
            result = ente_export_to_keychain(sample)

        self.assertEqual(result.count, 1)
        self.assertEqual(result.accounts[0].service_name, "GitHub")
        self.assertEqual(result.accounts[0].username, "octocat")
        mock_set_password.assert_called_once()


if __name__ == "__main__":
    unittest.main()
