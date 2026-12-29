import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from src.constants import (
    ENTE_CUSTOM_ICONS_URL,
    ENTE_ICONS_DATABASE_URL,
    ENTE_SIMPLE_ICONS_DATABASE_URL,
    ENTE_SIMPLE_ICONS_URL,
    ENTE_WEBSITE_ICONS_URL,
)
from src.http_client import SystemTrustAdapter, get_icon_session
from src.icon_downloader import (
    CATALOG_CACHE_TTL_SECS,
    MAX_ICON_BYTES,
    IconCatalog,
    describe_download_error,
    detect_raster_icon_extension,
    download_icons_for_accounts,
    normalize_svg_path_data,
    parse_icon_host,
    render_icon_badge,
    render_website_icon_badge,
    simple_icon_slug,
)
from src.models import TotpAccount

SECRET = "JBSWY3DPEHPK3PXP"


def make_png_bytes(width: int = 32, height: int = 32) -> bytes:
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    ihdr = struct.pack(">I", len(ihdr_data)) + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"
    return b"\x89PNG\r\n\x1a\n" + ihdr


def make_gif_bytes(width: int = 32, height: int = 32) -> bytes:
    return b"GIF89a" + struct.pack("<HHBBB", width, height, 0, 0, 0) + b"\x3b"


def make_jpeg_bytes(width: int = 32, height: int = 32) -> bytes:
    sof0_payload = struct.pack(">BHHB", 8, height, width, 3) + (b"\x00" * 9)
    sof0 = b"\xff\xc0" + struct.pack(">H", len(sof0_payload) + 2) + sof0_payload
    return b"\xff\xd8" + sof0 + b"\xff\xd9"


def make_webp_vp8l_bytes(width: int = 32, height: int = 32) -> bytes:
    bits = (width - 1) | ((height - 1) << 14)
    payload = b"\x2f" + struct.pack("<I", bits)
    chunk = b"VP8L" + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        *,
        json_data=None,
        content: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self._json_data = json_data
        self.content = (
            json.dumps(json_data).encode("utf-8") if json_data is not None else content
        )
        self.headers = headers or {}

    def json(self):
        if self._json_data is None:
            return json.loads(self.content.decode("utf-8"))
        return self._json_data

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            err = requests.exceptions.HTTPError(f"HTTP {self.status_code}")
            err.response = self  # type: ignore[assignment]
            raise err


class ParseIconHostTests(unittest.TestCase):
    def test_accepts_and_normalizes_public_domains(self):
        self.assertEqual(parse_icon_host("GitHub.com"), "github.com")
        self.assertEqual(parse_icon_host("ente.io"), "ente.io")
        self.assertEqual(parse_icon_host("http://GitHub.com/login"), "github.com")
        self.assertEqual(
            parse_icon_host("https://Accounts.Google.com/signin?x=1"),
            "accounts.google.com",
        )
        self.assertEqual(parse_icon_host("bücher.example"), "xn--bcher-kva.example")

    def test_rejects_invalid_private_and_non_domain_values(self):
        invalid_hosts = [
            "",
            "   ",
            "ente",
            "example.c",
            "foo://GitHub.com",
            "ftp://example.com",
            "My Service",
            "alice@example.com",
            "https://user@example.com",
            "https://example.com:8443/login",
            "example.com:",
            "127.0.0.1",
            "[::1]",
            "service.local",
            "db.internal",
            "intranet.corp",
            "printer.lan",
            "hidden.onion",
            "host.123",
            "example.com.",
        ]
        for raw in invalid_hosts:
            with self.subTest(raw=raw):
                self.assertIsNone(parse_icon_host(raw))


class SimpleIconSlugTests(unittest.TestCase):
    def test_matches_ente_normalization_rules(self):
        self.assertEqual(simple_icon_slug(".NET"), "dotnet")
        self.assertEqual(simple_icon_slug("1&1"), "1and1")
        self.assertEqual(simple_icon_slug("C++"), "cplusplus")
        self.assertEqual(simple_icon_slug("/e/"), "e")
        self.assertEqual(simple_icon_slug("1.1.1.1"), "1dot1dot1dot1")
        self.assertEqual(
            simple_icon_slug("  áàâäãéèêëíìîïóòôöúùûüçñřšż-:!'_° "),
            "aaaaaeeeeiiiioooouuuucnrsz",
        )


class RasterValidationTests(unittest.TestCase):
    def test_accepts_supported_raster_formats(self):
        self.assertEqual(detect_raster_icon_extension(make_png_bytes(64, 64)), ".png")
        self.assertEqual(
            detect_raster_icon_extension(make_webp_vp8l_bytes(64, 64)), ".webp"
        )
        self.assertEqual(detect_raster_icon_extension(make_jpeg_bytes(64, 64)), ".jpg")
        self.assertEqual(detect_raster_icon_extension(make_gif_bytes(64, 64)), ".gif")

    def test_rejects_corrupt_html_oversized_and_bad_dimensions(self):
        self.assertIsNone(detect_raster_icon_extension(b""))
        self.assertIsNone(detect_raster_icon_extension(b"<html>404</html>"))
        self.assertIsNone(detect_raster_icon_extension(make_png_bytes(0, 32)))
        self.assertIsNone(detect_raster_icon_extension(make_png_bytes(2048, 32)))
        self.assertIsNone(
            detect_raster_icon_extension(
                make_png_bytes(32, 32) + b"\x00" * MAX_ICON_BYTES
            )
        )


class RenderIconBadgeTests(unittest.TestCase):
    def test_tinted_dark_brand_uses_white_glyph_and_dark_edge_ring(self):
        raw_svg = (
            '<svg role="img" viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg">'
            '<path d="M0 0h24v24H0z"/></svg>'
        )
        rendered = render_icon_badge(raw_svg, hex_color="181717", fill=False)
        self.assertIn('fill="#181717"', rendered)
        self.assertIn('fill="#FFFFFF"', rendered)
        self.assertIn('stroke="#8E8E93"', rendered)

    def test_tinted_light_brand_uses_black_glyph(self):
        raw_svg = (
            '<svg role="img" viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg">'
            '<path d="M0 0h24v24H0z"/></svg>'
        )
        rendered = render_icon_badge(raw_svg, hex_color="FF9900", fill=False)
        self.assertIn('fill="#FF9900"', rendered)
        self.assertIn('fill="#000000"', rendered)

    def test_tinted_svg_strips_embedded_style_and_recolors_child_fills(self):
        adobe_svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 10.22 16.86 14.94">'
            "<defs><style>.cls-1 { fill: #eb1000; }</style></defs>"
            '<path class="cls-1" fill="#eb1000" d="M0 0h10v10H0z"/></svg>'
        )
        rendered = render_icon_badge(adobe_svg, hex_color="EB1000", fill=False)
        self.assertNotIn("<style>", rendered)
        self.assertIn('fill="#EB1000"', rendered)
        self.assertIn('fill="#FFFFFF"', rendered)
        self.assertNotIn('fill="#eb1000"', rendered)

    def test_multicolor_without_hex_preserves_colors_on_white_badge(self):
        ms_svg = (
            '<svg width="500" height="500" viewBox="0 0 500 500" fill="none" '
            'xmlns="http://www.w3.org/2000/svg">'
            '<path d="M0 0H238V238H0Z" fill="#F35325"/></svg>'
        )
        rendered = render_icon_badge(ms_svg, hex_color=None, fill=False)
        self.assertIn('<circle cx="64" cy="64" r="60" fill="#FFFFFF"/>', rendered)
        self.assertIn('fill="#F35325"', rendered)

    def test_fill_true_clips_to_circle_and_preserves_colors(self):
        tile_svg = (
            '<?xml version="1.0"?>'
            '<svg viewBox="0 0 100 100" xmlns="http://www.w3.org/2000/svg">'
            '<rect width="100" height="100" fill="#007EBB"/></svg>'
        )
        rendered = render_icon_badge(tile_svg, hex_color="007EBB", fill=True)
        self.assertIn('id="__ente_badge_clip"', rendered)
        self.assertIn('fill="#007EBB"', rendered)

    def test_synthesizes_viewbox_from_width_and_height(self):
        svg_no_vb = (
            '<svg width="64px" height="64px" xmlns="http://www.w3.org/2000/svg">'
            '<circle cx="32" cy="32" r="20"/></svg>'
        )
        rendered = render_icon_badge(svg_no_vb, hex_color="123456", fill=False)
        self.assertIn('viewBox="0 0 64 64"', rendered)

    def test_normalizes_compact_svg_arc_flags_for_coresvg(self):
        # VMware-style concatenated flags + coordinate (`101.066` -> `1 0 1.066`)
        self.assertEqual(
            normalize_svg_path_data("M0 0a.535.535 0 101.066 0v-1.73"),
            "M0 0a .535 .535 0 1 0 1.066 0v-1.73",
        )
        # Discord-style implicit repeated arc tuples
        self.assertEqual(
            normalize_svg_path_data(
                "M20 4a19.79 19.79 0 00-4.88-1.51.07.07 0 00-.08.04z"
            ),
            "M20 4a 19.79 19.79 0 0 0 -4.88 -1.51 .07 .07 0 0 0 -.08 .04z",
        )
        # Unrelated commands remain unchanged
        self.assertEqual(
            normalize_svg_path_data("M0 0L10 10C1 2 3 4 5 6Z"),
            "M0 0L10 10C1 2 3 4 5 6Z",
        )
        # End-to-end inside render_icon_badge
        svg = '<svg viewBox="0 0 24 24"><path d="M0 0a1.1 1.1 0 01-.8-.2"/></svg>'
        rendered = render_icon_badge(svg, hex_color="049FD9", fill=False)
        self.assertIn('d="M0 0a 1.1 1.1 0 0 1 -.8 -.2"', rendered)

    def test_website_icon_badge_wraps_raster_in_white_circle(self):
        badge = render_website_icon_badge(make_png_bytes(32, 32), "image/png")
        self.assertIn('fill="#FFFFFF"', badge)
        self.assertIn('xlink:href="data:image/png;base64,', badge)
        self.assertIn('id="__ente_badge_clip"', badge)


class IconCatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = IconCatalog.from_data(
            simple_icons=[
                {"title": "GitHub", "hex": "181717"},
                {"title": "Slack", "hex": "4A154B"},
                {"title": ".NET", "hex": "512BD4"},
                {"title": "SharedBrand", "hex": "111111"},
            ],
            custom_icons=[
                {"title": "Microsoft", "slug": "microsoft"},
                {"title": "SharedBrand", "slug": "shared-custom", "hex": "222222"},
                {
                    "title": "X (Twitter)",
                    "slug": "x_custom",
                    "altNames": ["Twitter", "x.com"],
                },
            ],
        )

    def test_custom_icons_override_simple_icons(self):
        resolved = self.catalog.resolve_bundled("SharedBrand")
        assert resolved is not None
        self.assertEqual(resolved.source, "custom")
        self.assertEqual(resolved.slug, "shared-custom")

    def test_resolves_parentheses_domains_www_hyphens_and_altnames(self):
        self.assertEqual(
            self.catalog.resolve_bundled("github.com (Work)").slug, "github"
        )  # type: ignore[union-attr]
        self.assertEqual(self.catalog.resolve_bundled("www.slack.com").slug, "slack")  # type: ignore[union-attr]
        self.assertEqual(
            self.catalog.resolve_bundled("Microsoft - Personal").slug, "microsoft"
        )  # type: ignore[union-attr]
        self.assertEqual(self.catalog.resolve_bundled("Twitter").slug, "x_custom")  # type: ignore[union-attr]
        self.assertEqual(self.catalog.resolve_bundled(".NET").slug, "dotnet")  # type: ignore[union-attr]

    def test_respects_explicit_code_display_icon_selection(self):
        simple_pref = TotpAccount(
            service_name="Unrelated",
            username="u",
            secret=SECRET,
            icon_src="simpleIcon",
            icon_id="SharedBrand",
        )
        targets = self.catalog.resolve_account(simple_pref)
        self.assertEqual(len(targets), 1)
        assert targets[0].bundled is not None
        self.assertEqual(targets[0].bundled.source, "simple")

        website_pref = TotpAccount(
            service_name="GitHub",
            username="u",
            secret=SECRET,
            icon_src="website",
            icon_id="github.com",
        )
        web_targets = self.catalog.resolve_account(
            website_pref, fetch_website_icons=True
        )
        self.assertEqual([t.kind for t in web_targets], ["website", "simple"])
        self.assertEqual(web_targets[0].host, "github.com")

        no_web_targets = self.catalog.resolve_account(
            website_pref, fetch_website_icons=False
        )
        self.assertEqual([t.kind for t in no_web_targets], ["simple"])

    def test_unmatched_public_domain_uses_website_only_when_enabled(self):
        acct = TotpAccount(service_name="dnssimple.com", username="u", secret=SECRET)
        self.assertEqual(
            [
                t.kind
                for t in self.catalog.resolve_account(acct, fetch_website_icons=True)
            ],
            ["website"],
        )
        self.assertEqual(
            self.catalog.resolve_account(acct, fetch_website_icons=False),
            [],
        )

        internal = TotpAccount(
            service_name="vault.internal", username="u", secret=SECRET
        )
        self.assertEqual(
            self.catalog.resolve_account(internal, fetch_website_icons=True),
            [],
        )


class DownloadIconsForAccountsTests(unittest.TestCase):
    def _build_mock_session(self, responses: dict[str, FakeResponse | Exception]):
        calls: list[tuple[str, dict]] = []

        def fake_get(url: str, headers=None, timeout=None):
            calls.append((url, dict(headers or {})))
            entry = responses.get(url)
            if isinstance(entry, Exception):
                raise entry
            if entry is None:
                return FakeResponse(404)
            if callable(entry):
                return entry(headers or {})
            return entry

        session = MagicMock(spec=requests.Session)
        session.get.side_effect = fake_get
        return session, calls

    def test_cold_deduplicated_sync_then_warm_cache_and_etag_304(self):
        custom_db = {
            "icons": [
                {"title": "Microsoft", "slug": "microsoft"},
            ]
        }
        simple_db = [
            {"title": "GitHub", "hex": "181717"},
            {"title": "Slack", "hex": "4A154B"},
        ]
        svg_body = (
            b'<svg role="img" viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg">'
            b'<path d="M0 0h24v24H0z"/></svg>'
        )
        png_body = make_png_bytes(64, 64)

        responses = {
            ENTE_ICONS_DATABASE_URL: FakeResponse(
                200, json_data=custom_db, headers={"ETag": '"custom-v1"'}
            ),
            ENTE_SIMPLE_ICONS_DATABASE_URL: FakeResponse(
                200, json_data=simple_db, headers={"ETag": '"simple-v1"'}
            ),
            f"{ENTE_CUSTOM_ICONS_URL}microsoft.svg": FakeResponse(
                200, content=svg_body
            ),
            f"{ENTE_SIMPLE_ICONS_URL}icons/github.svg": FakeResponse(
                200, content=svg_body
            ),
            f"{ENTE_SIMPLE_ICONS_URL}icons/slack.svg": FakeResponse(
                200, content=svg_body
            ),
            f"{ENTE_WEBSITE_ICONS_URL}/v1/dnssimple.com": FakeResponse(
                200, content=png_body
            ),
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            icons_dir = Path(tmpdir)
            accounts = [
                TotpAccount(service_name="GitHub", username="a", secret=SECRET),
                TotpAccount(service_name="github.com", username="b", secret=SECRET),
                TotpAccount(service_name="Microsoft", username="c", secret=SECRET),
                TotpAccount(service_name="slack.com", username="d", secret=SECRET),
                TotpAccount(service_name="dnssimple.com", username="e", secret=SECRET),
                TotpAccount(service_name="Unmatched App", username="f", secret=SECRET),
            ]

            session, calls = self._build_mock_session(responses)
            cold = download_icons_for_accounts(
                accounts, icons_dir, fetch_website_icons=True, session=session
            )

            self.assertEqual(cold.total_count, 6)
            self.assertEqual(cold.ready_count, 5)
            self.assertEqual(cold.downloaded_count, 4)  # github deduplicated!
            self.assertEqual(cold.errors, [])
            self.assertEqual(accounts[0].icon_file, "simple-github.svg")
            self.assertEqual(accounts[1].icon_file, "simple-github.svg")
            self.assertEqual(accounts[2].icon_file, "custom-microsoft.svg")
            self.assertEqual(accounts[3].icon_file, "simple-slack.svg")
            self.assertTrue(accounts[4].icon_file.startswith("web-"))
            self.assertTrue(accounts[4].icon_file.endswith(".svg"))
            web_svg = (icons_dir / accounts[4].icon_file).read_text(encoding="utf-8")
            self.assertIn("data:image/png;base64,", web_svg)
            self.assertEqual(accounts[5].icon_file, "")

            # Only 2 catalog fetches + 4 unique icon downloads (not 5!)
            self.assertEqual(len(calls), 6)
            for acct in accounts[:5]:
                self.assertTrue((icons_dir / acct.icon_file).is_file())

            # Warm run within TTL makes ZERO HTTP calls.
            warm_accounts = [
                TotpAccount(service_name="GitHub", username="a", secret=SECRET),
                TotpAccount(service_name="dnssimple.com", username="e", secret=SECRET),
            ]
            session2, calls2 = self._build_mock_session({})
            warm = download_icons_for_accounts(
                warm_accounts, icons_dir, fetch_website_icons=True, session=session2
            )
            self.assertEqual(len(calls2), 0)
            self.assertEqual(warm.ready_count, 2)
            self.assertEqual(warm.cached_count, 2)
            self.assertEqual(warm_accounts[0].icon_file, "simple-github.svg")

            # Expire catalog TTL and verify ETag If-None-Match -> 304 Not Modified.
            meta_path = icons_dir / ".catalog_cache" / "meta.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["custom"]["fetched_at"] -= CATALOG_CACHE_TTL_SECS + 60
            meta["simple"]["fetched_at"] -= CATALOG_CACHE_TTL_SECS + 60
            meta_path.write_text(json.dumps(meta), encoding="utf-8")

            etag_responses = {
                ENTE_ICONS_DATABASE_URL: FakeResponse(304),
                ENTE_SIMPLE_ICONS_DATABASE_URL: FakeResponse(304),
            }
            session3, calls3 = self._build_mock_session(etag_responses)
            reval = download_icons_for_accounts(
                warm_accounts, icons_dir, fetch_website_icons=True, session=session3
            )
            self.assertEqual(reval.ready_count, 2)
            self.assertEqual(reval.errors, [])
            sent_headers = {url: hdrs for url, hdrs in calls3}
            self.assertEqual(
                sent_headers[ENTE_ICONS_DATABASE_URL].get("If-None-Match"),
                '"custom-v1"',
            )
            self.assertEqual(
                sent_headers[ENTE_SIMPLE_ICONS_DATABASE_URL].get("If-None-Match"),
                '"simple-v1"',
            )

            # Offline re-sync after TTL expiry still reuses stale catalog + cached icons.
            meta["custom"]["fetched_at"] = 0
            meta["simple"]["fetched_at"] = 0
            meta_path.write_text(json.dumps(meta), encoding="utf-8")
            offline_session, _ = self._build_mock_session(
                {
                    ENTE_ICONS_DATABASE_URL: requests.exceptions.ConnectionError(
                        "offline"
                    ),
                    ENTE_SIMPLE_ICONS_DATABASE_URL: requests.exceptions.ConnectionError(
                        "offline"
                    ),
                }
            )
            offline = download_icons_for_accounts(
                warm_accounts,
                icons_dir,
                fetch_website_icons=True,
                session=offline_session,
            )
            self.assertEqual(offline.ready_count, 2)
            self.assertEqual(offline.errors, [])

    def test_website_miss_falls_back_to_bundled_without_error(self):
        simple_db = [{"title": "GitHub", "hex": "181717"}]
        svg_body = (
            b'<svg role="img" viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg">'
            b'<path d="M0 0h24v24H0z"/></svg>'
        )
        responses = {
            ENTE_ICONS_DATABASE_URL: FakeResponse(200, json_data={"icons": []}),
            ENTE_SIMPLE_ICONS_DATABASE_URL: FakeResponse(200, json_data=simple_db),
            f"{ENTE_WEBSITE_ICONS_URL}/v1/github.com": FakeResponse(502),
            f"{ENTE_SIMPLE_ICONS_URL}icons/github.svg": FakeResponse(
                200, content=svg_body
            ),
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            acct = TotpAccount(
                service_name="GitHub",
                username="u",
                secret=SECRET,
                icon_src="website",
                icon_id="github.com",
            )
            session, _ = self._build_mock_session(responses)
            res = download_icons_for_accounts(
                [acct], Path(tmpdir), fetch_website_icons=True, session=session
            )
            self.assertEqual(res.ready_count, 1)
            self.assertEqual(res.errors, [])
            self.assertEqual(acct.icon_file, "simple-github.svg")

    def test_error_messages_are_concise_and_never_leak_urls(self):
        self.assertEqual(
            describe_download_error(
                requests.exceptions.SSLError("https://secret.example")
            ),
            "HTTPS certificate error while downloading icons.",
        )
        self.assertEqual(
            describe_download_error(requests.exceptions.ProxyError("proxy")),
            "Proxy connection failed while downloading icons.",
        )
        self.assertEqual(
            describe_download_error(requests.exceptions.ReadTimeout("timeout")),
            "Icon downloads timed out.",
        )
        http_err = requests.exceptions.HTTPError("fail")
        http_err.response = FakeResponse(503)  # type: ignore[assignment]
        self.assertEqual(
            describe_download_error(http_err),
            "Icon server returned HTTP 503.",
        )
        self.assertEqual(
            describe_download_error(requests.exceptions.ConnectionError("down")),
            "Could not connect to the icon server.",
        )


class HttpClientTests(unittest.TestCase):
    def test_system_trust_adapter_applies_ssl_context_only_for_default_verify(self):
        sentinel_ctx = object()
        adapter = SystemTrustAdapter(sentinel_ctx)  # type: ignore[arg-type]
        req = requests.Request("GET", "https://raw.githubusercontent.com/").prepare()

        _, default_kwargs = adapter.build_connection_pool_key_attributes(
            req, verify=True
        )
        self.assertIs(default_kwargs.get("ssl_context"), sentinel_ctx)

        _, custom_ca_kwargs = adapter.build_connection_pool_key_attributes(
            req, verify="/custom/ca.pem"
        )
        self.assertNotIn("ssl_context", custom_ca_kwargs)

    def test_get_icon_session_disables_cookie_persistence(self):
        get_icon_session.cache_clear()
        session = get_icon_session()
        self.assertIsNotNone(session.adapters.get("https://"))
        self.assertEqual(len(session.cookies), 0)
        with patch.dict(os.environ, {}, clear=False):
            self.assertIs(get_icon_session(), session)


if __name__ == "__main__":
    unittest.main()
