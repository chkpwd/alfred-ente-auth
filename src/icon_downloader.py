from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import ipaddress
import json
import logging
import os
import re
import struct
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import urljoin, urlsplit

import requests

from src.constants import (
    ENTE_CUSTOM_ICONS_URL,
    ENTE_ICONS_DATABASE_URL,
    ENTE_SIMPLE_ICONS_DATABASE_URL,
    ENTE_SIMPLE_ICONS_URL,
    ENTE_WEBSITE_ICONS_URL,
)
from src.http_client import get_icon_session
from src.models import TotpAccount

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT = 10
CATALOG_CACHE_TTL_SECS = 24 * 60 * 60
WEBSITE_ICON_TTL_SECS = 7 * 24 * 60 * 60
MAX_ICON_BYTES = 256 * 1024
MAX_ICON_DIMENSION = 1024
MAX_DOWNLOAD_WORKERS = 12
RENDER_VERSION = 1

RASTER_EXTENSIONS = (".png", ".webp", ".jpg", ".gif")
WEBSITE_ICON_EXTENSIONS = (".svg", ".webp", ".png", ".jpg", ".gif")
_BADGE_RASTER_MIMES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".gif": "image/gif",
}

# Reserved/internal TLDs blocked from remote website icon lookups,
# matching Ente Auth (rust/crates/auth/src/icons/mod.rs).
RESERVED_TLDS = frozenset(
    {
        "local",
        "localhost",
        "internal",
        "arpa",
        "lan",
        "home",
        "corp",
        "intranet",
        "invalid",
        "test",
        "localdomain",
        "onion",
    }
)

# Simple Icons title-to-slug mapping, matching Ente Auth
# (rust/crates/auth/src/icons/catalog.rs).
SIMPLE_ICONS_CHAR_MAP = {
    **dict.fromkeys("áàâäã", "a"),
    **dict.fromkeys("éèêë", "e"),
    **dict.fromkeys("íìîï", "i"),
    **dict.fromkeys("óòôö", "o"),
    **dict.fromkeys("úùûü", "u"),
    "ç": "c",
    "ñ": "n",
    "ř": "r",
    "š": "s",
    "ż": "z",
    ".": "dot",
    "&": "and",
    "+": "plus",
    **dict.fromkeys("-:'/!_°", ""),
}

_SAFE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_HEX_COLOR_RE = re.compile(r"^[0-9a-fA-F]{6}$")
_SVG_OPEN_RE = re.compile(r"<svg\b([^>]*)>", re.IGNORECASE | re.DOTALL)
_SVG_CLOSE_RE = re.compile(r"</svg\s*>", re.IGNORECASE)
_XML_PROLOG_RE = re.compile(
    r"^\s*(?:<\?xml\b[^?]*\?>\s*|<!DOCTYPE\b[^>]*>\s*)*", re.IGNORECASE
)
_STYLE_TAG_RE = re.compile(r"<style\b[^>]*>.*?</style>", re.IGNORECASE | re.DOTALL)
_ATTR_RE = re.compile(
    r"""([:\w-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""",
    re.DOTALL,
)
_NUMERIC_DIM_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(?:px)?\s*$", re.IGNORECASE)
_INLINE_FILL_RE = re.compile(
    r"(?i)(?<![a-z-])(fill\s*:\s*)(?!none\b|transparent\b|url\()([^;\"']+)"
)
_INLINE_STROKE_RE = re.compile(
    r"(?i)(?<![a-z-])(stroke\s*:\s*)(?!none\b|transparent\b|url\()([^;\"']+)"
)
_FILL_ATTR_RE = re.compile(
    r"""(?i)(?<![a-z-])(\bfill\s*=\s*)(["'])(?!none\2|transparent\2|url\()([^"']*)\2"""
)
_STROKE_ATTR_RE = re.compile(
    r"""(?i)(?<![a-z-])(\bstroke\s*=\s*)(["'])(?!none\2|transparent\2|url\()([^"']*)\2"""
)
_REMOVE_ROOT_ATTR_RE = re.compile(
    r"""(?i)\s+\b(?:x|y|width|height|preserveAspectRatio)\s*=\s*(?:"[^"]*"|'[^']*')"""
)
_REMOVE_FILL_ATTR_RE = re.compile(r"""(?i)\s+\bfill\s*=\s*(?:"[^"]*"|'[^']*')""")
_SVG_NS_RE = re.compile(r"""(?i)\bxmlns\s*=""")
_PATH_D_ATTR_RE = re.compile(r"""(?<![a-zA-Z0-9_:-])(d\s*=\s*)(["'])([^"']*)\2""")
_PATH_CMD_SPLIT_RE = re.compile(r"([MmZzLlHhVvCcSsQqTtAa])")
_SVG_NUM_RE = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")
_SVG_SEP_RE = re.compile(r"[\s,]*")


@dataclass(frozen=True)
class BundledIcon:
    source: Literal["custom", "simple"]
    slug: str
    hex_color: str | None = None
    fill: bool = False

    @property
    def url(self) -> str:
        if self.source == "custom":
            return urljoin(ENTE_CUSTOM_ICONS_URL, f"{self.slug}.svg")
        return urljoin(ENTE_SIMPLE_ICONS_URL, f"icons/{self.slug}.svg")

    @property
    def filename(self) -> str:
        safe = _safe_file_stem(self.slug)
        return f"{self.source}-{safe}.svg"


@dataclass(frozen=True)
class IconTarget:
    kind: Literal["custom", "simple", "website"]
    key: str
    bundled: BundledIcon | None = None
    host: str | None = None


@dataclass
class IconSyncResult:
    ready_count: int = 0
    total_count: int = 0
    downloaded_count: int = 0
    cached_count: int = 0
    errors: list[str] = field(default_factory=list)


def normalize_provider_title(raw: str) -> str:
    """Normalize an issuer/provider name the same way Ente Auth does."""
    return raw.replace(" ", "").lower()


def simple_icon_slug(title: str) -> str:
    """Derive a Simple Icons asset stem from a title, matching Ente Auth."""
    normalized = normalize_provider_title(title)
    return "".join(SIMPLE_ICONS_CHAR_MAP.get(c, c) for c in normalized).strip()


def normalize_hex_color(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lstrip("#")
    if _HEX_COLOR_RE.match(cleaned):
        return cleaned.upper()
    return None


def _safe_file_stem(slug: str) -> str:
    lowered = slug.lower()
    if _SAFE_SLUG_RE.match(lowered) and ".." not in lowered:
        return lowered
    return hashlib.sha256(slug.encode("utf-8")).hexdigest()[:16]


def website_icon_stem(host: str) -> str:
    return "web-" + hashlib.sha256(host.encode("utf-8")).hexdigest()[:16]


def _is_valid_ldh_label(label: str) -> bool:
    if not (1 <= len(label) <= 63):
        return False
    if not (label[0].isascii() and label[0].isalnum()):
        return False
    if not (label[-1].isascii() and label[-1].isalnum()):
        return False
    return all(ch.isascii() and (ch.isalnum() or ch == "-") for ch in label)


def parse_icon_host(raw: str) -> str | None:
    """
    Validate and normalize a public domain host for Ente's website icon service.

    Matches Ente Auth's IconHost::parse rules (rust/crates/auth/src/icons/mod.rs):
    rejects whitespace, emails, credentials, explicit ports, IP literals, single-label
    hosts, invalid DNS labels, numeric TLDs, and reserved/internal TLDs.
    """
    trimmed = raw.strip()
    if not trimmed or any(ch.isspace() for ch in trimmed) or "@" in trimmed:
        return None

    candidate = trimmed if "://" in trimmed else f"https://{trimmed}"
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None

    if parsed.scheme.lower() not in ("http", "https"):
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if ":" in parsed.netloc:
        return None

    hostname = parsed.hostname
    if not hostname:
        return None

    try:
        ipaddress.ip_address(hostname)
        return None
    except ValueError:
        pass

    try:
        ascii_host = hostname.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None

    if not ascii_host or len(ascii_host) > 253:
        return None

    labels = ascii_host.split(".")
    if len(labels) < 2:
        return None
    if not all(_is_valid_ldh_label(label) for label in labels):
        return None

    tld = labels[-1]
    if len(tld) < 2 or tld.isdigit() or tld in RESERVED_TLDS:
        return None

    return ascii_host


def _is_valid_dimension(width: int, height: int) -> bool:
    return 1 <= width <= MAX_ICON_DIMENSION and 1 <= height <= MAX_ICON_DIMENSION


def _is_valid_png(data: bytes) -> bool:
    if len(data) < 24 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return False
    if data[12:16] != b"IHDR":
        return False
    ihdr_len = struct.unpack(">I", data[8:12])[0]
    if ihdr_len < 13:
        return False
    width, height = struct.unpack(">II", data[16:24])
    return _is_valid_dimension(width, height)


def _is_valid_webp(data: bytes) -> bool:
    if len(data) < 24 or not data.startswith(b"RIFF") or data[8:12] != b"WEBP":
        return False
    chunk = data[12:16]
    if chunk == b"VP8 ":
        if len(data) < 30 or data[23:26] != b"\x9d\x01\x2a":
            return False
        width = struct.unpack("<H", data[26:28])[0] & 0x3FFF
        height = struct.unpack("<H", data[28:30])[0] & 0x3FFF
        return _is_valid_dimension(width, height)
    if chunk == b"VP8L":
        if len(data) < 25 or data[20] != 0x2F:
            return False
        bits = struct.unpack("<I", data[21:25])[0]
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
        return _is_valid_dimension(width, height)
    if chunk == b"VP8X":
        if len(data) < 30 or (data[20] & 0x02) != 0:
            return False
        width = 1 + (data[24] | (data[25] << 8) | (data[26] << 16))
        height = 1 + (data[27] | (data[28] << 8) | (data[29] << 16))
        return _is_valid_dimension(width, height)
    return False


def _is_valid_jpeg(data: bytes) -> bool:
    if len(data) < 4 or data[0:2] != b"\xff\xd8":
        return False
    pos = 2
    length = len(data)
    while pos < length:
        if data[pos] != 0xFF:
            return False
        while pos < length and data[pos] == 0xFF:
            pos += 1
        if pos >= length:
            return False
        marker = data[pos]
        pos += 1
        if marker == 0x00 or marker == 0x01 or 0xD0 <= marker <= 0xD7:
            continue
        if marker in (0xD9, 0xDA):
            return False
        if pos + 2 > length:
            return False
        seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
        if seg_len < 2 or pos + seg_len > length:
            return False
        if marker in (
            0xC0,
            0xC1,
            0xC2,
            0xC3,
            0xC5,
            0xC6,
            0xC7,
            0xC9,
            0xCA,
            0xCB,
            0xCD,
            0xCE,
            0xCF,
        ):
            if seg_len < 7:
                return False
            height, width = struct.unpack(">HH", data[pos + 3 : pos + 7])
            return _is_valid_dimension(width, height)
        pos += seg_len
    return False


def _is_valid_gif(data: bytes) -> bool:
    if len(data) < 13 or not (data.startswith(b"GIF87a") or data.startswith(b"GIF89a")):
        return False
    width, height = struct.unpack("<HH", data[6:10])
    return _is_valid_dimension(width, height)


def detect_raster_icon_extension(data: bytes) -> str | None:
    """Validate raster icon bytes and return the corresponding file extension."""
    if not data or len(data) > MAX_ICON_BYTES:
        return None
    if _is_valid_png(data):
        return ".png"
    if _is_valid_webp(data):
        return ".webp"
    if _is_valid_jpeg(data):
        return ".jpg"
    if _is_valid_gif(data):
        return ".gif"
    return None


def compute_luminance(hex_color: str) -> float:
    """Compute WCAG relative luminance (matching Flutter Color.computeLuminance)."""
    r = int(hex_color[0:2], 16)
    g = int(hex_color[2:4], 16)
    b = int(hex_color[4:6], 16)

    def _linearize(channel: int) -> float:
        c = channel / 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * _linearize(r) + 0.7152 * _linearize(g) + 0.0722 * _linearize(b)


def _parse_svg_attrs(attr_str: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for match in _ATTR_RE.finditer(attr_str):
        name = match.group(1)
        val = match.group(2) if match.group(2) is not None else match.group(3)
        attrs[name.lower()] = val
    return attrs


def _expand_arc_args(args: str) -> str | None:
    """Expand compact SVG elliptical arc flags (`01`, `101.5`) with spaces for CoreSVG."""
    tokens: list[str] = []
    pos = 0
    length = len(args)

    def _skip_sep() -> None:
        nonlocal pos
        match = _SVG_SEP_RE.match(args, pos)
        if match:
            pos = match.end()

    def _read_num() -> str | None:
        nonlocal pos
        _skip_sep()
        match = _SVG_NUM_RE.match(args, pos)
        if not match:
            return None
        pos = match.end()
        return match.group(0)

    def _read_flag() -> str | None:
        nonlocal pos
        _skip_sep()
        if pos < length and args[pos] in ("0", "1"):
            flag = args[pos]
            pos += 1
            return flag
        return None

    while True:
        _skip_sep()
        if pos >= length:
            break
        rx = _read_num()
        ry = _read_num()
        rot = _read_num()
        large_arc = _read_flag()
        sweep = _read_flag()
        x = _read_num()
        y = _read_num()
        if None in (rx, ry, rot, large_arc, sweep, x, y):
            return None
        tokens.extend((rx, ry, rot, large_arc, sweep, x, y))  # type: ignore[arg-type]

    return " ".join(tokens)


def normalize_svg_path_data(d: str) -> str:
    """
    Separate compact SVG elliptical arc (`A`/`a`) flag digits in path data.

    macOS CoreSVG misparses valid minified SVG arcs like `a.5.5 0 101 0` unless
    `large-arc-flag`, `sweep-flag`, and the following coordinate are separated by
    whitespace (`a .5 .5 0 1 0 1 0`).
    """
    if "a" not in d and "A" not in d:
        return d

    parts = _PATH_CMD_SPLIT_RE.split(d)
    out: list[str] = [parts[0]]
    for idx in range(1, len(parts), 2):
        cmd = parts[idx]
        args = parts[idx + 1] if idx + 1 < len(parts) else ""
        if cmd in ("A", "a"):
            expanded = _expand_arc_args(args)
            if expanded is not None:
                out.append(f"{cmd} {expanded}" if expanded else cmd)
                continue
        out.append(cmd + args)
    return "".join(out)


def normalize_svg_arc_paths(svg_fragment: str) -> str:
    """Normalize elliptical arc commands across all `d="..."` path attributes."""
    if "a" not in svg_fragment and "A" not in svg_fragment:
        return svg_fragment
    return _PATH_D_ATTR_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{normalize_svg_path_data(m.group(3))}{m.group(2)}",
        svg_fragment,
    )


def render_website_icon_badge(data: bytes, mime_type: str) -> str:
    """
    Wrap a validated raster favicon in an Ente-style circular white badge so dark
    transparent logos remain legible on dark Alfred themes.
    """
    b64 = base64.b64encode(data).decode("ascii")
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
        'viewBox="0 0 128 128" width="128" height="128">'
        '<defs><clipPath id="__ente_badge_clip"><circle cx="64" cy="64" r="60"/></clipPath></defs>'
        '<circle cx="64" cy="64" r="60" fill="#FFFFFF"/>'
        '<g clip-path="url(#__ente_badge_clip)">'
        '<image x="20" y="20" width="88" height="88" preserveAspectRatio="xMidYMid meet" '
        f'xlink:href="data:{mime_type};base64,{b64}"/>'
        "</g>"
        '<circle cx="64" cy="64" r="60" fill="none" stroke="#808080" stroke-opacity="0.28" stroke-width="2"/>'
        "</svg>"
    )


def _tint_svg_fragment(fragment: str, color: str) -> str:
    fragment = _STYLE_TAG_RE.sub("", fragment)
    fragment = _FILL_ATTR_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{color}{m.group(2)}", fragment
    )
    fragment = _STROKE_ATTR_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{color}{m.group(2)}", fragment
    )
    fragment = _INLINE_FILL_RE.sub(lambda m: f"{m.group(1)}{color}", fragment)
    fragment = _INLINE_STROKE_RE.sub(lambda m: f"{m.group(1)}{color}", fragment)
    return fragment


def render_icon_badge(
    svg: str,
    hex_color: str | None = None,
    fill: bool = False,
) -> str:
    """
    Wrap an Ente/Simple Icons SVG in an Ente-style circular badge so icons stay
    legible on both light and dark Alfred themes.

    Rendering rules mirror Ente Auth (mobile/apps/auth/lib/ui/utils/icon_utils.dart):
    - Tinted monochrome (`hex_color` set and `fill=False`): `#hex` circle background
      with WCAG-contrasting glyph (`#000000` if luminance > 0.30 else `#FFFFFF`) at 62%.
    - Multicolor / uncolored (`hex_color` absent and `fill=False`): `#FFFFFF` circle
      background with original SVG colors preserved at 62%.
    - Full tile/disc (`fill=True`): original SVG preserved at 100% clipped to the circle.
    """
    cleaned = svg.lstrip("\ufeff")
    cleaned = _XML_PROLOG_RE.sub("", cleaned).strip()

    open_match = _SVG_OPEN_RE.search(cleaned)
    if not open_match:
        return svg

    close_matches = list(_SVG_CLOSE_RE.finditer(cleaned))
    if not close_matches:
        return svg
    close_match = close_matches[-1]
    if close_match.start() < open_match.end():
        return svg

    raw_attrs = open_match.group(1)
    inner_body = normalize_svg_arc_paths(
        cleaned[open_match.end() : close_match.start()]
    )
    attrs_map = _parse_svg_attrs(raw_attrs)

    view_box = attrs_map.get("viewbox")
    if not view_box:
        w_match = _NUMERIC_DIM_RE.match(attrs_map.get("width", ""))
        h_match = _NUMERIC_DIM_RE.match(attrs_map.get("height", ""))
        if w_match and h_match:
            view_box = f"0 0 {w_match.group(1)} {h_match.group(1)}"
        else:
            norm_hex = normalize_hex_color(hex_color)
            if norm_hex and not fill and "fill" not in attrs_map:
                return (
                    cleaned[: open_match.start()]
                    + f'<svg fill="#{norm_hex}"{raw_attrs}>'
                    + cleaned[open_match.end() :]
                )
            return svg

    norm_hex = normalize_hex_color(hex_color)
    is_tinted = (not fill) and (norm_hex is not None)
    bg_color = "#FFFFFF" if (fill or norm_hex is None) else f"#{norm_hex}"
    edge_hex = norm_hex or "FFFFFF"
    if compute_luminance(edge_hex) < 0.04:
        stroke_attrs = 'stroke="#8E8E93" stroke-opacity="0.50"'
    else:
        stroke_attrs = 'stroke="#808080" stroke-opacity="0.28"'

    inner_attrs = _REMOVE_ROOT_ATTR_RE.sub("", raw_attrs)
    if "viewbox" not in attrs_map:
        inner_attrs = f'{inner_attrs} viewBox="{view_box}"'
    if not _SVG_NS_RE.search(inner_attrs):
        inner_attrs = f' xmlns="http://www.w3.org/2000/svg"{inner_attrs}'

    if is_tinted:
        assert norm_hex is not None
        fg_color = "#000000" if compute_luminance(norm_hex) > 0.30 else "#FFFFFF"
        root_fill = attrs_map.get("fill", "").strip().lower()
        inner_body = _tint_svg_fragment(inner_body, fg_color)
        inner_attrs = _tint_svg_fragment(inner_attrs, fg_color)
        if root_fill not in ("none", "transparent"):
            inner_attrs = _REMOVE_FILL_ATTR_RE.sub("", inner_attrs)
            inner_attrs = f'{inner_attrs} fill="{fg_color}"'

    if fill:
        return (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128" width="128" height="128">'
            '<defs><clipPath id="__ente_badge_clip"><circle cx="64" cy="64" r="60"/></clipPath></defs>'
            '<circle cx="64" cy="64" r="60" fill="#FFFFFF"/>'
            '<g clip-path="url(#__ente_badge_clip)">'
            f'<svg x="4" y="4" width="120" height="120" preserveAspectRatio="xMidYMid meet"{inner_attrs}>'
            f"{inner_body}</svg>"
            "</g>"
            f'<circle cx="64" cy="64" r="60" fill="none" {stroke_attrs} stroke-width="2"/>'
            "</svg>"
        )

    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128" width="128" height="128">'
        f'<circle cx="64" cy="64" r="60" fill="{bg_color}"/>'
        f'<svg x="26.8" y="26.8" width="74.4" height="74.4" preserveAspectRatio="xMidYMid meet"{inner_attrs}>'
        f"{inner_body}</svg>"
        f'<circle cx="64" cy="64" r="60" fill="none" {stroke_attrs} stroke-width="2"/>'
        "</svg>"
    )


class IconCatalog:
    """In-memory index of Ente custom icons and pinned Simple Icons."""

    def __init__(
        self,
        by_key: dict[str, BundledIcon],
        simple_by_key: dict[str, BundledIcon],
    ) -> None:
        self._by_key = by_key
        self._simple_by_key = simple_by_key

    @classmethod
    def empty(cls) -> IconCatalog:
        return cls(by_key={}, simple_by_key={})

    @classmethod
    def from_data(
        cls,
        simple_icons: list[dict],
        custom_icons: list[dict],
    ) -> IconCatalog:
        by_key: dict[str, BundledIcon] = {}
        simple_by_key: dict[str, BundledIcon] = {}

        for item in simple_icons:
            title = item.get("title")
            if not isinstance(title, str) or not title.strip():
                continue
            title_key = normalize_provider_title(title)
            slug = item.get("slug") or simple_icon_slug(title_key)
            if not isinstance(slug, str) or not slug:
                continue
            entry = BundledIcon(
                source="simple",
                slug=slug,
                hex_color=normalize_hex_color(item.get("hex")),
                fill=False,
            )
            by_key[title_key] = entry
            by_key[slug.lower()] = entry
            simple_by_key[title_key] = entry
            simple_by_key[slug.lower()] = entry

        # Ente custom icons take precedence over Simple Icons, matching Ente Auth.
        for item in custom_icons:
            title = item.get("title")
            if not isinstance(title, str) or not title.strip():
                continue
            title_key = normalize_provider_title(title)
            raw_slug = item.get("slug")
            slug = (
                raw_slug.strip()
                if isinstance(raw_slug, str) and raw_slug.strip()
                else title_key
            )
            entry = BundledIcon(
                source="custom",
                slug=slug,
                hex_color=normalize_hex_color(item.get("hex")),
                fill=bool(item.get("fill", False)),
            )
            by_key[title_key] = entry
            by_key[slug.lower()] = entry
            for alt in item.get("altNames") or ():
                if isinstance(alt, str) and alt.strip():
                    by_key[normalize_provider_title(alt)] = entry

        return cls(by_key=by_key, simple_by_key=simple_by_key)

    @staticmethod
    def _candidate_keys(raw: str) -> list[str]:
        normalized = normalize_provider_title(raw)
        if not normalized:
            return []

        candidates: list[str] = [normalized]

        def _add(val: str) -> None:
            if val and val not in candidates:
                candidates.append(val)

        # Match Ente Auth's resolve_bundled rules: prefix before '(' or '.'.
        for sep in ("(", "."):
            if sep in normalized:
                _add(normalized.split(sep, 1)[0])

        # Handle domain issuers prefixed with www. (e.g. www.github.com).
        if normalized.startswith("www."):
            rest = normalized[4:]
            _add(rest)
            if "." in rest:
                _add(rest.split(".", 1)[0])

        # Preserve legacy hyphen splitting (e.g. "GitHub - Work").
        if "-" in normalized:
            _add(normalized.split("-", 1)[0])

        return candidates

    def resolve_bundled(
        self,
        raw: str,
        prefer_source: Literal["custom", "simple"] | None = None,
    ) -> BundledIcon | None:
        if not raw or not raw.strip():
            return None

        tables = (
            (self._simple_by_key, self._by_key)
            if prefer_source == "simple"
            else (self._by_key,)
        )
        candidates = self._candidate_keys(raw)
        for table in tables:
            for cand in candidates:
                hit = table.get(cand)
                if hit is not None:
                    return hit
                slug_cand = simple_icon_slug(cand)
                if slug_cand != cand:
                    hit = table.get(slug_cand)
                    if hit is not None:
                        return hit
        return None

    def resolve_account(
        self,
        account: TotpAccount,
        fetch_website_icons: bool = True,
    ) -> list[IconTarget]:
        """
        Resolve ordered candidate icon targets for an account.

        Priority:
        1. Explicit icon choice from Ente `codeDisplay` (`iconSrc` + `iconID`).
        2. Bundled Ente Custom Icons / pinned Simple Icons matched from `service_name`.
        3. Ente website icon service (`https://icons.ente.com/v1/{host}`) for valid
           public domains when `fetch_website_icons` is enabled.
        """
        icon_src = (account.icon_src or "").strip()
        icon_id = (account.icon_id or "").strip()

        if icon_src == "website":
            host_source = icon_id or account.service_name
            bundled = (
                self.resolve_bundled(icon_id) if icon_id else None
            ) or self.resolve_bundled(account.service_name)
            targets: list[IconTarget] = []
            if fetch_website_icons:
                host = parse_icon_host(host_source)
                if host:
                    targets.append(IconTarget(kind="website", key=host, host=host))
            if bundled is not None:
                targets.append(_bundled_target(bundled))
            return targets

        if icon_src and icon_id:
            prefer: Literal["simple"] | None = (
                "simple" if icon_src == "simpleIcon" else None
            )
            chosen = self.resolve_bundled(icon_id, prefer_source=prefer)
            if chosen is not None:
                return [_bundled_target(chosen)]

        bundled = self.resolve_bundled(account.service_name)
        if bundled is not None:
            return [_bundled_target(bundled)]

        if fetch_website_icons:
            host = parse_icon_host(account.service_name)
            if host:
                return [IconTarget(kind="website", key=host, host=host)]

        return []


def _bundled_target(icon: BundledIcon) -> IconTarget:
    return IconTarget(
        kind=icon.source,
        key=f"{icon.source}:{icon.slug}",
        bundled=icon,
    )


def describe_download_error(exc: Exception) -> str:
    """Return a concise, sanitized description of an icon download error."""
    if isinstance(exc, requests.exceptions.SSLError):
        return "HTTPS certificate error while downloading icons."
    if isinstance(exc, requests.exceptions.ProxyError):
        return "Proxy connection failed while downloading icons."
    if isinstance(exc, requests.exceptions.Timeout):
        return "Icon downloads timed out."
    if isinstance(exc, requests.exceptions.HTTPError) and exc.response is not None:
        return f"Icon server returned HTTP {exc.response.status_code}."
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "Could not connect to the icon server."
    return "Icon server returned invalid data."


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    tmp_path = path.with_name(f".{path.name}.{threading.get_ident()}.tmp")
    try:
        tmp_path.write_bytes(data)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _read_json_file(path: Path) -> object | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _load_cached_catalog_json(
    url: str,
    cache_path: Path,
    meta_entry: dict,
    session: requests.Session,
    now: float,
) -> tuple[object | None, dict, str | None]:
    cached = _read_json_file(cache_path)
    fetched_at = meta_entry.get("fetched_at", 0)
    if (
        cached is not None
        and isinstance(fetched_at, (int, float))
        and (now - fetched_at) < CATALOG_CACHE_TTL_SECS
    ):
        return cached, meta_entry, None

    headers: dict[str, str] = {}
    etag = meta_entry.get("etag")
    if cached is not None and isinstance(etag, str) and etag:
        headers["If-None-Match"] = etag

    try:
        response = session.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
        if response.status_code == 304 and cached is not None:
            updated_meta = {**meta_entry, "fetched_at": now}
            return cached, updated_meta, None
        response.raise_for_status()
        data = response.json()
        _atomic_write_bytes(
            cache_path,
            json.dumps(data, separators=(",", ":")).encode("utf-8"),
        )
        updated_meta = {
            "etag": response.headers.get("ETag", ""),
            "fetched_at": now,
        }
        return data, updated_meta, None
    except (requests.RequestException, ValueError) as exc:
        logger.warning("Failed to fetch icon catalog %s: %s", cache_path.name, exc)
        err_msg = describe_download_error(exc)
        if cached is not None:
            return cached, meta_entry, None
        return None, meta_entry, err_msg


def load_icon_catalog(
    icons_dir: Path,
    session: requests.Session | None = None,
) -> tuple[IconCatalog, bool, list[str]]:
    """
    Load Ente's custom and Simple Icons catalogs using disk caching with ETag
    revalidation and parallel cold fetches.

    Returns `(catalog, force_refresh_bundled, errors)`.
    """
    cache_dir = icons_dir / ".catalog_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    meta_path = cache_dir / "meta.json"
    raw_meta = _read_json_file(meta_path)
    meta: dict = raw_meta if isinstance(raw_meta, dict) else {}

    force_refresh_bundled = meta.get("render_version") != RENDER_VERSION
    now = time.time()
    http = session or get_icon_session()

    specs = [
        ("custom", ENTE_ICONS_DATABASE_URL, cache_dir / "custom-icons.json"),
        ("simple", ENTE_SIMPLE_ICONS_DATABASE_URL, cache_dir / "simple-icons.json"),
    ]

    results: dict[str, object | None] = {}
    errors: list[str] = []
    updated_meta = dict(meta)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        futures = {
            executor.submit(
                _load_cached_catalog_json,
                url,
                path,
                meta.get(name, {}) if isinstance(meta.get(name), dict) else {},
                http,
                now,
            ): name
            for name, url, path in specs
        }
        for future in concurrent.futures.as_completed(futures):
            name = futures[future]
            data, entry_meta, err = future.result()
            results[name] = data
            updated_meta[name] = entry_meta
            if err and err not in errors:
                errors.append(err)

    custom_raw = results.get("custom")
    custom_icons = (
        custom_raw.get("icons", [])
        if isinstance(custom_raw, dict)
        else custom_raw
        if isinstance(custom_raw, list)
        else []
    )
    simple_raw = results.get("simple")
    simple_icons = (
        simple_raw
        if isinstance(simple_raw, list)
        else simple_raw.get("icons", [])
        if isinstance(simple_raw, dict)
        else []
    )

    if custom_icons or simple_icons:
        updated_meta["render_version"] = RENDER_VERSION
        try:
            _atomic_write_bytes(
                meta_path,
                json.dumps(updated_meta, separators=(",", ":")).encode("utf-8"),
            )
        except OSError as exc:
            logger.debug("Failed to save catalog cache metadata: %s", exc)

    return (
        IconCatalog.from_data(simple_icons, custom_icons),
        force_refresh_bundled,
        errors,
    )


def _find_cached_website_icon(
    icons_dir: Path,
    host: str,
    now: float,
) -> tuple[str | None, bool]:
    """Return `(filename, is_fresh)` if a cached website icon exists on disk."""
    stem = website_icon_stem(host)
    for ext in WEBSITE_ICON_EXTENSIONS:
        candidate = icons_dir / f"{stem}{ext}"
        if candidate.is_file():
            try:
                age = now - candidate.stat().st_mtime
                return candidate.name, age < WEBSITE_ICON_TTL_SECS
            except OSError:
                return candidate.name, False
    return None, False


def _download_single_target(
    target: IconTarget,
    icons_dir: Path,
    session: requests.Session,
    stale_fallback_file: str | None = None,
) -> tuple[IconTarget, str | None, str | None]:
    """Fetch, validate, render, and atomically write a single icon target."""
    if target.bundled is not None:
        icon = target.bundled
        try:
            response = session.get(icon.url, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            raw_bytes = response.content
            if not raw_bytes or len(raw_bytes) > MAX_ICON_BYTES:
                return target, stale_fallback_file, "Icon server returned invalid data."
            svg_text = raw_bytes.decode("utf-8")
            if "<svg" not in svg_text.lower():
                return target, stale_fallback_file, "Icon server returned invalid data."
            rendered = render_icon_badge(
                svg_text,
                hex_color=icon.hex_color,
                fill=icon.fill,
            )
            dest = icons_dir / icon.filename
            _atomic_write_bytes(dest, rendered.encode("utf-8"))
            return target, dest.name, None
        except requests.RequestException as exc:
            logger.debug("Failed to download bundled icon %s: %s", icon.slug, exc)
            return target, stale_fallback_file, describe_download_error(exc)
        except (UnicodeDecodeError, OSError) as exc:
            logger.debug("Invalid bundled icon payload for %s: %s", icon.slug, exc)
            return target, stale_fallback_file, "Icon server returned invalid data."

    if target.kind == "website" and target.host:
        url = f"{ENTE_WEBSITE_ICONS_URL.rstrip('/')}/v1/{target.host}"
        try:
            response = session.get(url, timeout=REQUEST_TIMEOUT)
            # 404 / 502 from icons.ente.com indicate the website has no usable favicon.
            if response.status_code in (404, 502):
                return target, stale_fallback_file, None
            response.raise_for_status()
            data = response.content
            ext = detect_raster_icon_extension(data)
            if not ext:
                return target, stale_fallback_file, None
            stem = website_icon_stem(target.host)
            mime_type = _BADGE_RASTER_MIMES.get(ext)
            if mime_type is not None:
                final_ext = ".svg"
                payload = render_website_icon_badge(data, mime_type).encode("utf-8")
            else:
                final_ext = ext
                payload = data
            dest = icons_dir / f"{stem}{final_ext}"
            _atomic_write_bytes(dest, payload)
            # Remove any older file with a different extension for this host.
            for other_ext in WEBSITE_ICON_EXTENSIONS:
                if other_ext != final_ext:
                    other = icons_dir / f"{stem}{other_ext}"
                    if other.is_file():
                        try:
                            other.unlink()
                        except OSError:
                            pass
            return target, dest.name, None
        except requests.RequestException as exc:
            logger.debug("Failed to download website icon for %s: %s", target.host, exc)
            return target, stale_fallback_file, describe_download_error(exc)
        except OSError as exc:
            logger.debug("Failed to store website icon for %s: %s", target.host, exc)
            return target, stale_fallback_file, None

    return target, stale_fallback_file, None


def _sync_target_batch(
    targets: list[IconTarget],
    icons_dir: Path,
    session: requests.Session,
    force_refresh_bundled: bool,
    now: float,
    resolved_files: dict[IconTarget, str | None],
    errors: list[str],
) -> tuple[int, int]:
    """Resolve a deduplicated batch of targets from cache or concurrent HTTP downloads."""
    to_fetch: list[tuple[IconTarget, str | None]] = []
    cached_hits = 0
    downloaded_hits = 0

    for target in targets:
        if target in resolved_files:
            continue
        if target.bundled is not None:
            path = icons_dir / target.bundled.filename
            if path.is_file() and not force_refresh_bundled:
                resolved_files[target] = path.name
                cached_hits += 1
            else:
                stale = path.name if path.is_file() else None
                to_fetch.append((target, stale))
        elif target.kind == "website" and target.host:
            cached_name, is_fresh = _find_cached_website_icon(
                icons_dir, target.host, now
            )
            if cached_name and is_fresh and not force_refresh_bundled:
                resolved_files[target] = cached_name
                cached_hits += 1
            else:
                to_fetch.append((target, cached_name))

    if not to_fetch:
        return downloaded_hits, cached_hits

    workers = min(MAX_DOWNLOAD_WORKERS, len(to_fetch))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [
            executor.submit(_download_single_target, target, icons_dir, session, stale)
            for target, stale in to_fetch
        ]
        for future in concurrent.futures.as_completed(futures):
            target, filename, err = future.result()
            resolved_files[target] = filename
            if filename is not None:
                downloaded_hits += 1
            if err and err not in errors:
                errors.append(err)

    return downloaded_hits, cached_hits


def download_icons_for_accounts(
    accounts: list[TotpAccount],
    icons_dir: Path,
    fetch_website_icons: bool = True,
    session: requests.Session | None = None,
) -> IconSyncResult:
    """
    Resolve and download icons for all imported accounts in a single deduplicated,
    concurrent pass, updating `account.icon_file` in place.
    """
    icons_dir.mkdir(parents=True, exist_ok=True)
    http = session or get_icon_session()
    now = time.time()

    catalog, force_refresh_bundled, errors = load_icon_catalog(icons_dir, session=http)

    account_targets: list[list[IconTarget]] = [
        catalog.resolve_account(account, fetch_website_icons=fetch_website_icons)
        for account in accounts
    ]

    primary_targets: list[IconTarget] = []
    seen_targets: set[IconTarget] = set()
    for targets in account_targets:
        if targets and targets[0] not in seen_targets:
            seen_targets.add(targets[0])
            primary_targets.append(targets[0])

    resolved_files: dict[IconTarget, str | None] = {}
    downloaded_count, cached_count = _sync_target_batch(
        primary_targets,
        icons_dir,
        http,
        force_refresh_bundled,
        now,
        resolved_files,
        errors,
    )

    # Fetch fallback targets only for accounts whose primary target did not resolve.
    fallback_targets: list[IconTarget] = []
    for targets in account_targets:
        if len(targets) > 1 and not resolved_files.get(targets[0]):
            for fb in targets[1:]:
                if fb not in seen_targets:
                    seen_targets.add(fb)
                    fallback_targets.append(fb)

    if fallback_targets:
        fb_dl, fb_cached = _sync_target_batch(
            fallback_targets,
            icons_dir,
            http,
            force_refresh_bundled,
            now,
            resolved_files,
            errors,
        )
        downloaded_count += fb_dl
        cached_count += fb_cached

    ready_count = 0
    for account, targets in zip(accounts, account_targets):
        chosen_file = ""
        for target in targets:
            filename = resolved_files.get(target)
            if filename:
                chosen_file = filename
                break
        account.icon_file = chosen_file
        if chosen_file:
            ready_count += 1

    return IconSyncResult(
        ready_count=ready_count,
        total_count=len(accounts),
        downloaded_count=downloaded_count,
        cached_count=cached_count,
        errors=errors,
    )
