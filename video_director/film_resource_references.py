"""Canonical resource-reference grammar shared by every film resource consumer.

This module is the single source of truth for:

* which HTML attributes reference project-local resources (and which do not);
* how ``srcset``, CSS ``url()``/``@import``, ``image-set()`` and
  ``-webkit-image-set()`` are parsed and rewritten;
* how a reference is resolved to a project-relative key, classified as
  external/unsafe/unresolved, and rewritten to a renderer route.

Consumers (``film_scene_runtime``, ``film_resource_snapshot``,
``film_dependency_closure``, ``history_render_snapshot``) must not implement a
second parser or resolver.  Consumers may apply their own *policy* to the
classification (for example, the historical materializer rejects
protocol-relative references) but the grammar and local-key resolution are
identical everywhere.

Classification contract for :func:`classify_reference`:

``("local", key)``
    A project-relative resource key (``source_key`` form, fragment stripped).
``("external", raw)``
    ``http(s)``, ``data:``, ``blob:`` and other non-``file`` schemes, plus
    protocol-relative URLs when ``protocol_relative="external"`` (default).
``("unsafe", raw)``
    Backslash/UNC spellings, drive-letter paths, ``file:`` URIs, and
    protocol-relative URLs when ``protocol_relative="unsafe"``.
``("unresolved", raw)``
    A relative value that cannot be resolved inside the project (traversal,
    empty path, malformed URI).
``None``
    A non-resource fragment (empty, ``#id``); it is neither a dependency nor a
    diagnostic.

CSS scanning is comment- and string-aware, but is not a full CSS parser:
``/* ... */`` comments and quoted strings outside ``url()``/``@import``/
``image-set()`` are opaque (their contents are neither discovered nor
rewritten).  ``@import "x.css"`` and ``@import url(...)`` are consumed as one
import reference; nested parentheses, escaped quotes, and comments inside
function arguments are tracked.  CSS escape sequences are preserved verbatim
(not decoded), and unquoted ``url()`` values are kept verbatim.

JS discovery is a lightweight lexical scan, not a complete JavaScript parser.
A tokenizer skips ``//`` line comments, ``/* ... */`` block comments,
single/double-quoted string literals, and template literals.  Regex literals
are skipped with a previous-token heuristic.  Only these token patterns
produce references:

* static imports: ``import "m"`` and ``import ... from "m"``;
* re-exports: ``export { ... } from "m"``, ``export * from "m"`` and
  ``export * as ns from "m"``;
* dynamic imports with a complete literal argument, including
  ``import("m", { with: { type: "json" } })``;
* literal ``new URL("m", ...)`` (the first argument, when it is a complete
  literal rather than part of a larger expression).

Computed dynamic specifiers are never partially scanned into a fake target.
``import(modulePath)``, ``import(`./m/${name}.js`)``,
``import("./m/" + name + ".js")`` and computed ``new URL(...)`` forms emit
explicit :class:`DiscoveryDiagnostic` records with a bounded reason and
location instead.  Imports inside template interpolation expressions,
``require()``, and string-named import/export bindings remain unsupported.
There is no JS rewriter; discovery never modifies source bytes.

HTML discovery also covers two JavaScript-bearing script elements:

* inline ``<script type="module">`` text is scanned with the JS grammar and
  resolved against the HTML page location;
* ``<script type="importmap">`` JSON ``imports`` and ``scopes`` mapping values
  (never specifier keys) become references, while malformed or unsupported
  import-map structures emit explicit diagnostics instead of being skipped.

``<script src>`` references are discovered only as attributes, unchanged, and
script text is never treated as HTML markup.  Diagnostics are carried beside
references so consumers can surface unresolved truthfulness without inventing
static dependencies.
"""
from __future__ import annotations

import html
import json
import posixpath
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import NamedTuple
from urllib.parse import parse_qs, quote, unquote, urlsplit

# Real resource-bearing attributes per tag.  Navigation tags (``a``, ``area``,
# ``form``) and ``<base>`` are deliberately absent: a navigation target is not a
# render dependency and a base element changes resolution semantics.
TAG_RESOURCE_ATTRS: dict[str, tuple[str, ...]] = {
    "audio": ("src",),
    "embed": ("src",),
    "iframe": ("src",),
    "image": ("href", "xlink:href"),
    "img": ("src", "data-src"),
    "input": ("src",),
    "link": ("href",),
    "object": ("data",),
    "script": ("src",),
    "source": ("src",),
    "track": ("src",),
    "use": ("href", "xlink:href"),
    "video": ("src", "poster"),
}
SRCSET_TAGS = frozenset({"img", "source"})
IMAGESRCSET_TAGS = frozenset({"link"})
# HTMLParser only treats script/style as CDATA; browsers also treat these as
# raw text (RCDATA), so markup inside them must not be discovered or rewritten.
_RCDATA_TAGS = frozenset({"textarea", "title", "xmp"})

_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_ATTR_RE = re.compile(
    r"(?P<lead>\s+)(?P<name>[^\s=/>]+)(?P<eq>\s*=\s*)"
    r"(?P<value>\"[^\"]*\"|'[^']*'|[^\s>]+)")
_STYLE_BLOCK_RE = re.compile(
    r"""(<style\b(?:[^>"']|"[^"]*"|'[^']*')*>)(.*?)(</style\s*>)""",
    re.IGNORECASE | re.DOTALL)
_RAW_TEXT_OPEN_RE = re.compile(
    r"<(script|textarea|title|xmp)\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*>", re.IGNORECASE)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_JSON_PATH_RE = re.compile(r'"([^"]+)"\s*:\s*"(\.[^"\r\n]+)"')


# --------------------------------------------------------------- data model


@dataclass(frozen=True)
class Reference:
    """One discovered resource reference, before classification."""

    value: str
    kind: str
    page_src: str
    attribute: str | None = None
    descriptors: str = ""


@dataclass(frozen=True)
class HtmlDiscovery:
    """Resource references found in one HTML page plus its ``<base>`` value."""

    references: tuple[Reference, ...]
    base_href: str | None = None
    diagnostics: tuple[DiscoveryDiagnostic, ...] = ()


@dataclass(frozen=True)
class DiscoveryDiagnostic:
    """An explicitly unresolved JavaScript/import-map dependency location.

    ``location`` is bounded, human-readable and never contains a raw absolute
    path or the computed expression text: only script/line/column and mapping
    slot indices are emitted.  ``specifier`` is populated only for an
    unresolvable bare module specifier so inline HTML can consult a static
    import map; consumers must never turn it into a path/node blindly.
    """

    page_src: str
    kind: str
    reason: str
    location: str = ""
    specifier: str = ""


@dataclass(frozen=True)
class JsDiscovery:
    """References and unresolved computed-form diagnostics for one JS text."""

    references: tuple[Reference, ...]
    diagnostics: tuple[DiscoveryDiagnostic, ...]


# ----------------------------------------------------------- path resolution


def _decoded_forms(value: str, limit: int = 3) -> list[str]:
    """Every distinct percent-decoding of ``value`` up to ``limit`` rounds."""
    forms = [value]
    current = value
    for _ in range(limit):
        decoded = unquote(current)
        if decoded == current:
            break
        forms.append(decoded)
        current = decoded
    return forms


def _unsafe_key_path(value: str) -> bool:
    """True when any decoding of a project key smuggles a platform escape.

    Nested encoding such as ``%255C`` or ``%252E%252E`` decodes to a backslash,
    drive prefix or ``..`` segment only after a second round; checking a single
    decode would let it through as a "local" key.
    """
    for form in _decoded_forms(value):
        if "\\" in form or _DRIVE_PREFIX.match(form):
            return True
        normalized = form.replace("\\", "/")
        if normalized.startswith("/"):
            return True
        for part in normalized.split("/"):
            if part == ".." or _DRIVE_PREFIX.match(part):
                return True
    return False


def asset_url(value: str, project_id: str, page_src: str, route: str) -> str | None:
    """Rewrite one project-local reference to ``route``; None when not local."""
    value = html.unescape(str(value or "").strip())
    if not value or value.startswith(("#", "\\", "//")):
        return None
    # A value already in renderer-route form is not a raw project reference;
    # rewriting it again would corrupt the route (``rewrite_css`` must be
    # idempotent even when a consumer applies it twice).
    if route and (value == route or value.startswith((route + "?", route + "#"))):
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        # A malformed URI ("http://[", bad IPv6) is not a local reference and
        # must not escape as an uncaught ValueError.
        return None
    if parts.scheme or parts.netloc or not parts.path:
        return None
    page_path = unquote(page_src.split("#", 1)[0].split("?", 1)[0]).replace("\\", "/")
    source_path = unquote(parts.path)
    # Reject encoded backslash / drive-letter spellings: percent-decoding must
    # not smuggle a platform path separator or absolute drive into a local key.
    if "\\" in source_path or _DRIVE_PREFIX.match(source_path):
        return None
    # A root-relative scene URL is still project-local. Resolve it from the
    # project root instead of letting it fall through to the WebUI origin.
    if source_path.startswith("/"):
        joined = posixpath.normpath(source_path.lstrip("/"))
    else:
        joined = posixpath.normpath(posixpath.join(posixpath.dirname(page_path), source_path))
    if joined in ("", ".") or joined == ".." or joined.startswith(("../", "/")):
        return None
    if _unsafe_key_path(joined):
        return None
    url = route + "?project_id=" + quote(project_id, safe="") + "&src=" + quote(joined, safe="")
    if parts.query:
        url += "&resource_query=" + quote(parts.query, safe="")
    if parts.fragment:
        url += "#" + parts.fragment
    return url


def source_key(value: str) -> str:
    """Renderer-facing canonical key: URL query/fragment separated before decoding.

    The raw URL delimiters are removed *before* percent-decoding the path, so
    an encoded ``%3F``/``%23`` remains part of a filename instead of becoming a
    delimiter.  Redundant ``./`` and internal ``..`` path segments are folded
    using POSIX project-relative semantics; traversal above the project root is
    left untouched so callers can reject it fail-closed.
    """
    raw = str(value or "").strip()
    cut = len(raw)
    for separator in ("?", "#"):
        index = raw.find(separator)
        if index != -1 and index < cut:
            cut = index
    return _normalize_decoded_key(unquote(raw[:cut]))


def _normalize_decoded_key(decoded: str) -> str:
    """Normalize an already percent-decoded project-relative path key.

    Literal ``?``/``#`` characters in the decoded value are filename bytes,
    not URL delimiters; only raw URL delimiters were separated by the caller.
    """
    decoded = str(decoded or "").strip()
    if not decoded:
        return ""
    if "\\" in decoded or decoded.startswith("//"):
        return decoded
    normalized = posixpath.normpath(decoded)
    if normalized == ".":
        return ""
    return normalized


def resolve_local_reference(
    value: str, project_id: str, page_src: str, route: str,
) -> str | None:
    """Return the project-relative key for a local reference, else None."""
    result = classify_reference(value, project_id, page_src, route)
    if result and result[0] == "local":
        return result[1]
    return None


def classify_reference(
    value: str,
    project_id: str,
    page_src: str,
    route: str,
    *,
    protocol_relative: str = "external",
) -> tuple[str, str] | None:
    """Classify one reference into exactly one bucket (see module docstring)."""
    if protocol_relative not in {"external", "unsafe"}:
        raise ValueError("protocol_relative must be 'external' or 'unsafe'")
    raw = html.unescape(str(value or "")).strip()
    if not raw or raw.startswith("#"):
        return None
    if "\\" in raw:
        return ("unsafe", raw)
    if _DRIVE_PREFIX.match(raw):
        return ("unsafe", raw)
    decoded = unquote(raw)
    if "\\" in decoded:
        return ("unsafe", raw)
    if _DRIVE_PREFIX.match(decoded):
        return ("unsafe", raw)
    try:
        urlsplit(raw)
    except ValueError:
        # A malformed URI is unresolved, not an uncaught ValueError and not a
        # silently accepted external reference.
        return ("unresolved", raw)
    try:
        rewritten = asset_url(raw, project_id, page_src, route)
    except ValueError:
        return ("unresolved", raw)
    if rewritten:
        sources = parse_qs(urlsplit(rewritten).query).get("src") or []
        if sources:
            key = _normalize_decoded_key(sources[0])
            if key:
                return ("local", key)
    scheme = _SCHEME.match(raw)
    if scheme:
        if raw.split(":", 1)[0].lower() == "file":
            return ("unsafe", raw)
        return ("external", raw)
    if raw.startswith("//"):
        return ("unsafe", raw) if protocol_relative == "unsafe" else ("external", raw)
    return ("unresolved", raw)


# -------------------------------------------------------------- srcset/image


def parse_srcset(value: str) -> list[tuple[str, str]]:
    """Parse ``srcset`` into ``(url, descriptors)`` candidates.

    Candidates are whitespace tokenized so a ``data:`` URL containing commas is
    never split, but a comma inside a *descriptor* token still terminates the
    current candidate (``"a.png 1x,b.png 2x"`` is two candidates, as browsers
    parse it).  Descriptor text is preserved (normalized to single spaces).
    """
    tokens = str(value or "").strip().split()
    candidates: list[tuple[str, str]] = []
    index = 0
    pending_url: str | None = None
    while pending_url is not None or index < len(tokens):
        if pending_url is not None:
            candidate_url, pending_url = pending_url, None
        else:
            candidate_url = tokens[index]
            index += 1
        descriptors: list[str] = []
        terminated = False
        if candidate_url.endswith(","):
            candidate_url = candidate_url.rstrip(",")
            terminated = True
        while not terminated and index < len(tokens):
            token = tokens[index]
            comma = token.find(",")
            if comma < 0:
                index += 1
                descriptors.append(token)
                continue
            head, rest = token[:comma], token[comma + 1:].lstrip(",")
            index += 1
            if head:
                descriptors.append(head)
            if rest:
                pending_url = rest
            terminated = True
        candidate_url = candidate_url.strip()
        if candidate_url:
            candidates.append((candidate_url, " ".join(part for part in descriptors if part)))
    return candidates


def rewrite_srcset(value: str, project_id: str, page_src: str, route: str) -> str:
    """Rewrite every local candidate URL, preserving its descriptors."""
    candidates = parse_srcset(value)
    if not candidates:
        return value
    rewritten: list[str] = []
    changed = False
    for candidate_url, descriptors in candidates:
        target = asset_url(candidate_url, project_id, page_src, route)
        if target is None:
            output = candidate_url
        else:
            output = target.replace("'", "%27")
            changed = True
        if descriptors:
            output += " " + descriptors
        rewritten.append(output)
    if not changed:
        return value
    return ", ".join(rewritten)


_CSS_WS = " \t\r\n\f"


def _skip_css_comment(text: str, start: int) -> int:
    end = text.find("*/", start + 2)
    return len(text) if end < 0 else end + 2


def _read_css_string(text: str, start: int) -> tuple[str, int, bool]:
    """Read a CSS quoted string; return ``(raw_value, end, closed)``."""
    quote_char = text[start]
    index = start + 1
    length = len(text)
    chunks: list[str] = []
    while index < length:
        char = text[index]
        if char == "\\":
            if index + 1 < length and text[index + 1] == "\r" \
                    and index + 2 < length and text[index + 2] == "\n":
                chunks.append(text[index:index + 3])
                index += 3
            elif index + 1 < length:
                chunks.append(text[index:index + 2])
                index += 2
            else:
                index += 1
            continue
        if char == quote_char:
            return "".join(chunks), index + 1, True
        if char in "\r\n\f":
            return "".join(chunks), index, False
        chunks.append(char)
        index += 1
    return "".join(chunks), length, False


def _skip_css_ws_comments(text: str, index: int) -> int:
    length = len(text)
    while index < length:
        if text[index] in _CSS_WS:
            index += 1
        elif text.startswith("/*", index):
            index = _skip_css_comment(text, index)
        else:
            break
    return index


def _is_css_ident_char(char: str) -> bool:
    return char.isalnum() or char in "_-" or ord(char) >= 128


def _read_function(text: str, open_index: int) -> tuple[str, int] | None:
    """Return ``(inside, index_after_close)`` for the paren at ``open_index``.

    Comments, quoted strings (including escaped quotes and escaped newlines)
    and nested parentheses are tracked so an inner ``)`` or quote cannot close
    the function early.
    """
    if open_index < 0 or open_index >= len(text) or text[open_index] != "(":
        return None
    depth = 0
    index = open_index
    length = len(text)
    while index < length:
        char = text[index]
        if char == "/" and index + 1 < length and text[index + 1] == "*":
            index = _skip_css_comment(text, index)
            continue
        if char in {'"', "'"}:
            _, after, _closed = _read_css_string(text, index)
            index = after if after > index else index + 1
            continue
        if char == "\\":
            index += 2
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return text[open_index + 1:index], index + 1
        index += 1
    return None


def _read_css_url(text: str, open_index: int) -> tuple[str, int] | None:
    """Read one ``url(...)`` call; return ``(value, index_after_close)``."""
    if open_index < 0 or open_index >= len(text) or text[open_index] != "(":
        return None
    length = len(text)
    index = _skip_css_ws_comments(text, open_index + 1)
    if index >= length:
        return None
    if text[index] in {'"', "'"}:
        value, after, closed = _read_css_string(text, index)
        if not closed:
            return None
        index = _skip_css_ws_comments(text, after)
        if index < length and text[index] == ")":
            return value, index + 1
        return None
    depth = 0
    chunks: list[str] = []
    while index < length:
        char = text[index]
        if char == "/" and index + 1 < length and text[index + 1] == "*":
            index = _skip_css_comment(text, index)
            continue
        if char == "\\":
            if index + 1 < length:
                chunks.append(text[index:index + 2])
                index += 2
            else:
                index += 1
            continue
        if char == "(":
            depth += 1
            chunks.append(char)
            index += 1
            continue
        if char == ")":
            if depth == 0:
                return "".join(chunks).strip(), index + 1
            depth -= 1
            chunks.append(char)
            index += 1
            continue
        if char in {'"', "'"}:
            return None
        chunks.append(char)
        index += 1
    return None


def _split_top_level(value: str, separator: str = ",") -> list[str]:
    parts: list[str] = []
    depth = 0
    start = 0
    index = 0
    length = len(value)
    while index < length:
        char = value[index]
        if char == "/" and index + 1 < length and value[index + 1] == "*":
            index = _skip_css_comment(value, index)
            continue
        if char in {'"', "'"}:
            _, after, _closed = _read_css_string(value, index)
            index = after if after > index else index + 1
            continue
        if char == "\\":
            index += 2
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        elif char == separator and depth == 0:
            parts.append(value[start:index])
            start = index + 1
        index += 1
    parts.append(value[start:])
    return parts


def _image_option_parts(value: str) -> tuple[str, str, str] | None:
    """Return ``(leading_comments, image_value, descriptors)`` for one option."""
    text = value.strip()
    lead_end = _skip_css_ws_comments(text, 0)
    prefix = text[:lead_end].strip()
    text = text[lead_end:]
    if not text:
        return None
    if text[:4].lower() == "url(":
        parsed = _read_css_url(text, 3)
        if parsed is None:
            return None
        inner, end = parsed
        return prefix, inner, text[end:].strip()
    if text[0] in {'"', "'"}:
        inner, after, closed = _read_css_string(text, 0)
        if not closed:
            return None
        return prefix, inner, text[after:].strip()
    return None


def _image_option(value: str) -> tuple[str, str] | None:
    """Return ``(image_value, descriptors)`` for one image-set option."""
    parts = _image_option_parts(value)
    if parts is None or not parts[1]:
        return None
    return parts[1], parts[2]


def parse_image_set(value: str) -> list[tuple[str, str]]:
    """Parse the argument text of ``image-set(...)`` into ``(url, descriptors)``."""
    candidates: list[tuple[str, str]] = []
    for option in _split_top_level(value):
        parsed = _image_option(option)
        if parsed and parsed[0]:
            candidates.append(parsed)
    return candidates


def rewrite_image_set(value: str, project_id: str, page_src: str, route: str) -> str:
    """Rewrite local images inside an ``image-set(...)`` argument string."""
    options = _split_top_level(value)
    rewritten: list[str] = []
    changed = False
    for option in options:
        parts = _image_option_parts(option)
        target = None
        if parts is not None and parts[1]:
            target = asset_url(parts[1], project_id, page_src, route)
        if parts is None or target is None:
            rewritten.append(option)
            continue
        prefix, _image_value, descriptors = parts
        escaped = target.replace("'", "%27")
        output = "url('" + escaped + "')"
        if prefix:
            output = prefix + " " + output
        if descriptors:
            output += " " + descriptors
        rewritten.append(output)
        changed = True
    if not changed:
        return value
    return ", ".join(part.strip() for part in rewritten)


# ------------------------------------------------------------------ discovery


class _HtmlDiscoveryParser(HTMLParser):
    """Tag-aware collector; excludes navigation, ordinary script text and comments."""

    def __init__(self, page_src: str):
        super().__init__(convert_charrefs=False)
        self.page_src = page_src
        self.references: list[Reference] = []
        self.diagnostics: list[DiscoveryDiagnostic] = []
        self.base_href: str | None = None
        self._style_chunks: list[str] | None = None
        self._script_type: str | None = None
        self._script_chunks: list[str] | None = None
        self._script_pos: tuple[int, int] | None = None
        self._import_mappings: dict[str, dict[str, str]] = {"exact": {}, "prefix": {}}
        self._suppressed = 0

    def _add_tag(self, tag: str, attrs) -> None:
        attributes = {name.lower(): value for name, value in attrs
                      if value is not None}
        if tag == "base":
            if self.base_href is None and attributes.get("href") is not None:
                self.base_href = attributes["href"]
            return
        for name in TAG_RESOURCE_ATTRS.get(tag, ()):
            value = attributes.get(name)
            if value is not None:
                self.references.append(Reference(
                    value=value, kind="attribute", page_src=self.page_src,
                    attribute=name))
        if tag in SRCSET_TAGS:
            srcset = attributes.get("srcset")
            if srcset is not None:
                for candidate_url, descriptors in parse_srcset(srcset):
                    self.references.append(Reference(
                        value=candidate_url, kind="srcset", page_src=self.page_src,
                        attribute="srcset", descriptors=descriptors))
        elif tag in IMAGESRCSET_TAGS:
            srcset = attributes.get("imagesrcset")
            if srcset is not None:
                for candidate_url, descriptors in parse_srcset(srcset):
                    self.references.append(Reference(
                        value=candidate_url, kind="srcset", page_src=self.page_src,
                        attribute="imagesrcset", descriptors=descriptors))
        style = attributes.get("style")
        if style is not None:
            self.references.extend(discover_css(style, self.page_src))

    def _script_location(self, pos: tuple[int, int] | None) -> str:
        line, column = pos if pos else (1, 0)
        return f"script.importmap:{line}:{column}"

    def _resolve_bare_specifier(self, specifier: str) -> str | None:
        if not specifier:
            return None
        exact = self._import_mappings["exact"].get(specifier)
        if exact:
            return exact
        best_prefix = ""
        best_target: str | None = None
        for prefix, target in self._import_mappings["prefix"].items():
            if not specifier.startswith(prefix) or len(prefix) <= len(best_prefix):
                continue
            remainder = specifier[len(prefix):]
            if (not remainder or remainder.startswith("/")
                    or "\\" in remainder
                    or any(part == ".." for part in remainder.split("/"))):
                continue
            best_prefix, best_target = prefix, target + remainder
        return best_target

    def _start_script(self, attrs, *, has_content: bool) -> None:
        attributes = {name.lower(): value for name, value in attrs
                      if value is not None}
        raw_type = attributes.get("type")
        script_type = raw_type.strip().lower() if isinstance(raw_type, str) else ""
        if script_type not in {"module", "importmap"}:
            return
        has_src = attributes.get("src") is not None
        if script_type == "importmap" and has_src:
            self.diagnostics.append(DiscoveryDiagnostic(
                page_src=self.page_src,
                kind="importmap",
                reason="IMPORTMAP_EXTERNAL_SRC_UNSUPPORTED",
                location=self._script_location(self.getpos()),
            ))
            return
        if has_src or not has_content:
            # A src script executes its external file; inline text is ignored.
            return
        self._script_type = script_type
        self._script_chunks = []
        self._script_pos = self.getpos()

    def _finish_script(self) -> None:
        script_type = self._script_type
        chunks = self._script_chunks
        position = self._script_pos
        self._script_type = None
        self._script_chunks = None
        self._script_pos = None
        if script_type is None or chunks is None:
            return
        text = "".join(chunks)
        if script_type == "module":
            discovered = discover_js_details(text, self.page_src)
            self.references.extend(discovered.references)
            for diagnostic in discovered.diagnostics:
                location = (
                    "script.module:" + diagnostic.location
                    if diagnostic.location else "script.module")
                if diagnostic.kind == "js_bare_import":
                    resolved = self._resolve_bare_specifier(diagnostic.specifier)
                    if resolved and not _importmap_target_is_prefix(resolved):
                        if not any(item.value == resolved for item in self.references):
                            self.references.append(Reference(
                                value=resolved, kind="importmap_import",
                                page_src=self.page_src, attribute="imports"))
                        continue
                self.diagnostics.append(DiscoveryDiagnostic(
                    page_src=self.page_src, kind=diagnostic.kind,
                    reason=diagnostic.reason, location=location,
                    specifier=diagnostic.specifier))
            return
        base_location = self._script_location(position)
        references, diagnostics, mappings = _discover_importmap(
            text, self.page_src, base_location)
        self.references.extend(references)
        self.diagnostics.extend(diagnostics)
        for key in ("exact", "prefix"):
            self._import_mappings[key].update(mappings[key])

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in _RCDATA_TAGS:
            self._suppressed += 1
            return
        if self._suppressed:
            # Raw-text content is not markup: a <style> or <script> lookalike
            # inside textarea/title/xmp must not open a collector.
            return
        if tag == "style":
            self._style_chunks = []
            return
        if tag == "script":
            self._add_tag(tag, attrs)
            self._start_script(attrs, has_content=True)
            return
        self._add_tag(tag, attrs)

    def handle_startendtag(self, tag, attrs):
        tag = tag.lower()
        if tag in _RCDATA_TAGS or self._suppressed:
            return
        if tag == "style":
            self._style_chunks = None
            return
        if tag == "script":
            self._add_tag(tag, attrs)
            self._start_script(attrs, has_content=False)
            return
        self._add_tag(tag, attrs)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in _RCDATA_TAGS:
            if self._suppressed:
                self._suppressed -= 1
            return
        if tag == "script":
            self._finish_script()
            return
        if tag != "style" or self._style_chunks is None:
            return
        chunks, self._style_chunks = self._style_chunks, None
        if chunks:
            # Style text and style attributes share one reference grammar, so
            # character references are decoded here too.
            self.references.extend(
                discover_css(html.unescape("".join(chunks)), self.page_src))

    def handle_data(self, data):
        if self._script_chunks is not None:
            self._script_chunks.append(data)
        elif self._style_chunks is not None:
            self._style_chunks.append(data)

    def handle_entityref(self, name):
        if self._script_chunks is not None:
            self._script_chunks.append(f"&{name};")
        elif self._style_chunks is not None:
            self._style_chunks.append(f"&{name};")

    def handle_charref(self, name):
        if self._script_chunks is not None:
            self._script_chunks.append(f"&#{name};")
        elif self._style_chunks is not None:
            self._style_chunks.append(f"&#{name};")


def discover_html(text: str, page_src: str) -> HtmlDiscovery:
    """Discover resource references in one HTML page (tag-aware)."""
    parser = _HtmlDiscoveryParser(page_src)
    parser.feed(text)
    parser.close()
    parser._finish_script()
    return HtmlDiscovery(
        tuple(parser.references), parser.base_href, tuple(parser.diagnostics))


@dataclass(frozen=True)
class _CssMatch:
    """One syntactic CSS resource location found by the shared scanner."""

    kind: str
    start: int
    end: int
    value: str = ""
    descriptors: str = ""
    candidates: tuple[tuple[str, str], ...] = ()
    split: int = 0


def _read_css_import(text: str, at_index: int) -> _CssMatch | None:
    """Read ``@import "x"`` or ``@import url(x)`` as one match."""
    target_index = _skip_css_ws_comments(text, at_index + 7)
    # CSS requires whitespace or a comment between the at-keyword and target.
    if target_index <= at_index + 7 or target_index >= len(text):
        return None
    if text[target_index] in {'"', "'"}:
        value, after, closed = _read_css_string(text, target_index)
        if not closed:
            return None
        return _CssMatch("css_import", at_index, after, value=value,
                         split=target_index)
    if (text[target_index:target_index + 3].lower() == "url"
            and (target_index + 3 >= len(text)
                 or not _is_css_ident_char(text[target_index + 3]))):
        open_index = target_index + 3
        if open_index < len(text) and text[open_index] == "(":
            parsed = _read_css_url(text, open_index)
            if parsed is not None:
                value, after = parsed
                return _CssMatch("css_import", at_index, after, value=value,
                                 split=target_index)
    return None


def _scan_css(text: str) -> list[_CssMatch]:
    """Lex CSS well enough to find resource locations outside comments/strings."""
    matches: list[_CssMatch] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "/" and index + 1 < length and text[index + 1] == "*":
            index = _skip_css_comment(text, index)
            continue
        if char in {'"', "'"}:
            _, after, _closed = _read_css_string(text, index)
            index = after if after > index else index + 1
            continue
        if (char == "@" and text[index:index + 7].lower() == "@import"
                and (index + 7 >= length
                     or not _is_css_ident_char(text[index + 7]))):
            parsed = _read_css_import(text, index)
            if parsed is not None:
                matches.append(parsed)
                index = parsed.end
                continue
            index += 7
            continue
        if _is_css_ident_char(char):
            end = index + 1
            while end < length and _is_css_ident_char(text[end]):
                end += 1
            token = text[index:end].lower()
            if token == "url" and end < length and text[end] == "(":
                parsed = _read_css_url(text, end)
                if parsed is not None:
                    value, after = parsed
                    matches.append(_CssMatch("css_url", index, after, value=value))
                    index = after
                    continue
            elif token in {"image-set", "-webkit-image-set"}:
                open_index = end
                while open_index < length and text[open_index] in _CSS_WS:
                    open_index += 1
                if open_index < length and text[open_index] == "(":
                    parsed = _read_function(text, open_index)
                    if parsed is not None:
                        inside, after = parsed
                        matches.append(_CssMatch(
                            "image_set", index, after,
                            candidates=tuple(parse_image_set(inside)),
                            split=open_index + 1))
                        index = after
                        continue
            index = end
            continue
        index += 1
    return matches


def discover_css(text: str, page_src: str) -> list[Reference]:
    """Discover CSS ``url()``, ``@import`` and ``image-set`` references."""
    found: list[Reference] = []
    for match in _scan_css(text):
        if match.kind == "image_set":
            for candidate_url, descriptors in match.candidates:
                found.append(Reference(
                    value=candidate_url, kind="image_set", page_src=page_src,
                    descriptors=descriptors))
        else:
            found.append(Reference(
                value=match.value, kind=match.kind, page_src=page_src))
    return found


# --- Import map discovery ------------------------------------------------
# Mapping values are URL-like resource targets; specifier keys and scope
# prefixes are keys, never dependencies.  Unsupported or malformed structures
# produce diagnostics rather than being silently ignored.

_IMPORTMAP_TOP_LEVEL_KEYS = frozenset({"imports", "scopes", "integrity"})
_IMPORTMAP_KINDS = {"imports": "importmap_import", "scopes": "importmap_scope"}


def _importmap_diagnostic(page_src: str, reason: str, location: str) -> DiscoveryDiagnostic:
    return DiscoveryDiagnostic(
        page_src=page_src, kind="importmap", reason=reason, location=location)


def _importmap_target_is_prefix(value: str) -> bool:
    """True for a trailing-slash prefix mapping target (directory, not a file)."""
    path = value.split("?", 1)[0].split("#", 1)[0]
    return path.endswith("/")


def _discover_importmap(
    text: str, page_src: str, base_location: str,
) -> tuple[list[Reference], list[DiscoveryDiagnostic], dict[str, dict[str, str]]]:
    mappings: dict[str, dict[str, str]] = {"exact": {}, "prefix": {}}
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        return [], [_importmap_diagnostic(
            page_src, "IMPORTMAP_JSON_INVALID", base_location)], mappings
    if not isinstance(payload, dict):
        return [], [_importmap_diagnostic(
            page_src, "IMPORTMAP_STRUCTURE_INVALID", base_location)], mappings

    references: list[Reference] = []
    diagnostics: list[DiscoveryDiagnostic] = []
    seen_targets: set[str] = set()

    def add_target(target, kind: str, location: str) -> None:
        if not isinstance(target, str) or not target.strip():
            diagnostics.append(_importmap_diagnostic(
                page_src, "IMPORTMAP_TARGET_INVALID", location))
            return
        value = target.strip()
        if _importmap_target_is_prefix(value):
            # A trailing-slash target is a directory prefix, not a file
            # dependency.  Prefix specifiers resolve to concrete files only
            # when a module actually imports one.
            return
        if value in seen_targets:
            return
        seen_targets.add(value)
        references.append(Reference(
            value=value, kind=kind, page_src=page_src,
            attribute="imports" if kind == _IMPORTMAP_KINDS["imports"] else "scopes"))

    for key_index, (key, value) in enumerate(payload.items()):
        if key not in _IMPORTMAP_TOP_LEVEL_KEYS:
            diagnostics.append(_importmap_diagnostic(
                page_src, "IMPORTMAP_UNSUPPORTED_KEY",
                f"{base_location}:top[{key_index}]"))
            continue
        if key == "imports":
            if not isinstance(value, dict):
                diagnostics.append(_importmap_diagnostic(
                    page_src, "IMPORTMAP_IMPORTS_INVALID",
                    f"{base_location}:imports"))
                continue
            for entry_index, (specifier, target) in enumerate(value.items()):
                location = f"{base_location}:imports[{entry_index}]"
                if not isinstance(specifier, str) or not specifier.strip():
                    diagnostics.append(_importmap_diagnostic(
                        page_src, "IMPORTMAP_SPECIFIER_INVALID", location))
                    continue
                if not isinstance(target, str) or not target.strip():
                    diagnostics.append(_importmap_diagnostic(
                        page_src, "IMPORTMAP_TARGET_INVALID", location))
                    continue
                target_value = target.strip()
                if specifier.endswith("/"):
                    if not _importmap_target_is_prefix(target_value):
                        diagnostics.append(_importmap_diagnostic(
                            page_src, "IMPORTMAP_PREFIX_TARGET_INVALID", location))
                        continue
                    mappings["prefix"][specifier] = target_value
                    continue
                if _importmap_target_is_prefix(target_value):
                    diagnostics.append(_importmap_diagnostic(
                        page_src, "IMPORTMAP_PREFIX_TARGET_INVALID", location))
                    continue
                mappings["exact"][specifier] = target_value
                add_target(target_value, _IMPORTMAP_KINDS["imports"], location)
        elif key == "scopes":
            if not isinstance(value, dict):
                diagnostics.append(_importmap_diagnostic(
                    page_src, "IMPORTMAP_SCOPES_INVALID",
                    f"{base_location}:scopes"))
                continue
            for scope_index, (scope_key, mapping) in enumerate(value.items()):
                scope_location = f"{base_location}:scopes[{scope_index}]"
                if not isinstance(scope_key, str) or not scope_key.strip():
                    diagnostics.append(_importmap_diagnostic(
                        page_src, "IMPORTMAP_SCOPE_PREFIX_INVALID",
                        scope_location))
                    continue
                if not isinstance(mapping, dict):
                    diagnostics.append(_importmap_diagnostic(
                        page_src, "IMPORTMAP_SCOPE_INVALID", scope_location))
                    continue
                for entry_index, (specifier, target) in enumerate(mapping.items()):
                    location = f"{scope_location}[{entry_index}]"
                    if not isinstance(specifier, str) or not specifier.strip():
                        diagnostics.append(_importmap_diagnostic(
                            page_src, "IMPORTMAP_SPECIFIER_INVALID", location))
                        continue
                    if not isinstance(target, str) or not target.strip():
                        diagnostics.append(_importmap_diagnostic(
                            page_src, "IMPORTMAP_TARGET_INVALID", location))
                        continue
                    target_value = target.strip()
                    if specifier.endswith("/"):
                        if not _importmap_target_is_prefix(target_value):
                            diagnostics.append(_importmap_diagnostic(
                                page_src, "IMPORTMAP_PREFIX_TARGET_INVALID", location))
                        continue
                    if _importmap_target_is_prefix(target_value):
                        diagnostics.append(_importmap_diagnostic(
                            page_src, "IMPORTMAP_PREFIX_TARGET_INVALID", location))
                        continue
                    add_target(target_value, _IMPORTMAP_KINDS["scopes"], location)
        else:  # integrity: hash metadata, not a resource mapping
            if not isinstance(value, dict):
                diagnostics.append(_importmap_diagnostic(
                    page_src, "IMPORTMAP_INTEGRITY_INVALID",
                    f"{base_location}:integrity"))
            else:
                for entry_index, (specifier, hashes) in enumerate(value.items()):
                    if (not isinstance(specifier, str)
                            or not specifier.strip()
                            or not isinstance(hashes, str)
                            or not hashes.strip()):
                        diagnostics.append(_importmap_diagnostic(
                            page_src, "IMPORTMAP_INTEGRITY_INVALID",
                            f"{base_location}:integrity[{entry_index}]"))
    return references, diagnostics, mappings


# --- JavaScript discovery -------------------------------------------------
# Lightweight lexer: comments are dropped and strings/templates/regexes become
# opaque tokens, so only real code tokens can match an import pattern.  This is
# deliberately not a full JS parser (see module docstring for the exact scope).


_JS_REGEX_KEYWORDS = frozenset({
    "await", "case", "delete", "do", "else", "extends", "in", "instanceof",
    "new", "of", "return", "throw", "typeof", "void", "yield",
})


class _JsToken(NamedTuple):
    kind: str
    value: str
    start: int
    end: int


# Quoted-string bodies are matched in one C-level scan per ordinary run.
# A single ``(?:ordinary|escape)*`` alternation is deliberately avoided:
# CPython's regex engine keeps backtracking state per repetition, so a
# multi-megabyte string literal allocates ~150x its size.  Runs split by the
# quote, backslash and raw line breaks stay linear with constant state.
_JS_STRING_RUN_RE = {
    '"': re.compile(r'[^"\\\r\n]+'),
    "'": re.compile(r"[^'\\\r\n]+"),
}


def _skip_js_line_comment(text: str, start: int) -> int:
    end = len(text)
    for newline in ("\n", "\r"):
        found = text.find(newline, start + 2)
        if 0 <= found < end:
            end = found
    return len(text) if end == len(text) else end + 1


def _skip_js_block_comment(text: str, start: int) -> int:
    end = text.find("*/", start + 2)
    return len(text) if end < 0 else end + 2


def _read_js_string(
    text: str, start: int, *, collect: bool = True,
) -> tuple[str, int, bool]:
    """Read a single/double-quoted JS string; return raw value, end, closed.

    ``collect=False`` skips materializing the raw value for callers that only
    need the token extent (skipping and identifier-only streaming).
    """
    quote_char = text[start]
    run_pattern = _JS_STRING_RUN_RE[quote_char]
    index = start + 1
    length = len(text)
    chunks: list[str] = []
    while index < length:
        run = run_pattern.match(text, index)
        if run is not None:
            if collect:
                chunks.append(run.group(0))
            index = run.end()
            continue
        char = text[index]
        if char == "\\":
            if index + 1 < length and text[index + 1] == "\r" \
                    and index + 2 < length and text[index + 2] == "\n":
                end = index + 3
            elif index + 1 < length:
                end = index + 2
            else:
                # A lone trailing backslash at EOF contributes no raw value.
                index += 1
                continue
            if collect:
                chunks.append(text[index:end])
            index = end
            continue
        if char == quote_char:
            return "".join(chunks), index + 1, True
        # An unescaped line break terminates an unterminated string.
        return "".join(chunks), index, False
    return "".join(chunks), length, False


_JS_TEMPLATE_RUN_RE = re.compile(r"[^`\\$]+")
_JS_BRACED_RUN_RE = re.compile(r"""[^/"'`{}]+""")


def _skip_js_template(text: str, start: int) -> int:
    """Skip a template literal, including nested ``${...}`` interpolations."""
    index = start + 1
    length = len(text)
    while index < length:
        run = _JS_TEMPLATE_RUN_RE.match(text, index)
        if run is not None:
            index = run.end()
            continue
        char = text[index]
        if char == "\\":
            if index + 1 < length and text[index + 1] == "\r" \
                    and index + 2 < length and text[index + 2] == "\n":
                index += 3
            else:
                index += 2
            continue
        if char == "`":
            return index + 1
        if char == "$" and index + 1 < length and text[index + 1] == "{":
            index = _skip_js_braced(text, index + 2)
            continue
        index += 1
    return length


def _skip_js_braced(text: str, index: int) -> int:
    """Skip a template interpolation expression after its opening ``${``."""
    length = len(text)
    depth = 1
    while index < length and depth > 0:
        run = _JS_BRACED_RUN_RE.match(text, index)
        if run is not None:
            index = run.end()
            continue
        char = text[index]
        if char == "/" and index + 1 < length:
            next_char = text[index + 1]
            if next_char == "/":
                index = _skip_js_line_comment(text, index)
                continue
            if next_char == "*":
                index = _skip_js_block_comment(text, index)
                continue
        if char in {'"', "'"}:
            _, after, _closed = _read_js_string(text, index, collect=False)
            index = after if after > index else index + 1
            continue
        if char == "`":
            after = _skip_js_template(text, index)
            index = after if after > index else index + 1
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
        index += 1
    return index


def _read_js_regex(text: str, start: int) -> int | None:
    """Read a regex literal starting at ``start``; None if unterminated."""
    index = start + 1
    length = len(text)
    in_class = False
    while index < length:
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char in "\r\n":
            return None
        if char == "[":
            in_class = True
        elif char == "]":
            in_class = False
        elif char == "/" and not in_class:
            index += 1
            while index < length and (text[index].isalnum() or text[index] in "_$"):
                index += 1
            return index
        index += 1
    return None


def _js_regex_allowed(
    prev_kind: str | None, prev_value: str | None,
    prev2_kind: str | None, prev2_value: str | None,
) -> bool:
    if prev_kind is None:
        return True
    if prev_kind == "ident":
        return prev_value in _JS_REGEX_KEYWORDS
    if prev_kind != "punct":
        return False
    if prev_value in {")", "]", "}"}:
        return False
    return not (
        prev_value in {"+", "-"} and prev2_kind == "punct"
        and prev2_value == prev_value)


# Compiled scanners mirror the original token grammar: any non-ASCII
# character is an identifier character (``ord >= 128``), and identifier
# continuation includes unicode alphanumerics, ``_`` and ``$``.
_JS_IDENT_START_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_$")
_JS_WHITESPACE_CHARS = frozenset(" \t\r\n\f\v")
_JS_IDENT_RE = re.compile(r"[A-Za-z_$\u0080-\U0010ffff][\w$\u0080-\U0010ffff]*")
_JS_NUMBER_RE = re.compile(r"[0-9][\w.]*|\.[0-9][\w.]*")


def _js_token_stream(
    text: str,
    start: int = 0,
    previous: _JsToken | None = None,
    before_previous: _JsToken | None = None,
    *,
    idents_only: bool = False,
):
    """Yield JS tokens lazily without retaining previous tokens.

    ``idents_only`` yields only identifier tokens that do not follow ``.``
    (the tokens discovery acts on) while keeping the full token grammar and
    regex-literal context internally.
    """
    index = start
    length = len(text)
    prev_kind = previous.kind if previous is not None else None
    prev_value = previous.value if previous is not None else None
    prev2_kind = before_previous.kind if before_previous is not None else None
    prev2_value = before_previous.value if before_previous is not None else None
    while index < length:
        char = text[index]
        if char in _JS_WHITESPACE_CHARS:
            index += 1
            while index < length and text[index] in _JS_WHITESPACE_CHARS:
                index += 1
            continue
        token_start = index
        if char == "/" and index + 1 < length:
            next_char = text[index + 1]
            if next_char == "/":
                index = _skip_js_line_comment(text, index)
                continue
            if next_char == "*":
                index = _skip_js_block_comment(text, index)
                continue
            if _js_regex_allowed(
                    prev_kind, prev_value, prev2_kind, prev2_value):
                regex_end = _read_js_regex(text, index)
                if regex_end is not None:
                    kind = "regex"
                    index = regex_end
                    value = "" if idents_only else text[token_start:index]
                else:
                    kind = "punct"
                    value = "/"
                    index += 1
            else:
                kind = "punct"
                value = "/"
                index += 1
        elif char == '"' or char == "'":
            string_value, after, closed = _read_js_string(
                text, index, collect=not idents_only)
            kind = "string" if closed else "bad_string"
            value = "" if idents_only else string_value
            index = after if after > index else index + 1
        elif char == "`":
            after = _skip_js_template(text, index)
            kind = "template"
            value = "" if idents_only else text[token_start:after]
            index = after if after > index else index + 1
        elif char in _JS_IDENT_START_CHARS or char >= "\u0080":
            match = _JS_IDENT_RE.match(text, index)
            index = match.end()
            kind = "ident"
            value = text[token_start:index]
        elif "0" <= char <= "9":
            match = _JS_NUMBER_RE.match(text, index)
            index = match.end()
            kind = "number"
            value = "" if idents_only else text[token_start:index]
        elif char == "." and index + 1 < length \
                and text[index + 1].isdigit():
            match = _JS_NUMBER_RE.match(text, index)
            if match is not None:
                index = match.end()
            else:
                end = index + 2
                while end < length and (
                        text[end].isalnum() or text[end] in "._"):
                    end += 1
                index = end
            kind = "number"
            value = "" if idents_only else text[token_start:index]
        else:
            kind = "punct"
            value = char
            index += 1
        if idents_only and (
                kind != "ident"
                or (prev_kind == "punct" and prev_value == ".")):
            prev2_kind, prev2_value = prev_kind, prev_value
            prev_kind, prev_value = kind, value
            continue
        token = _JsToken(kind, value, token_start, index)
        prev2_kind, prev2_value = prev_kind, prev_value
        prev_kind, prev_value = kind, value
        yield token


def _js_tokens(text: str) -> list[_JsToken]:
    """Materialize all tokens (diagnostics/tests); discovery streams instead."""
    return list(_js_token_stream(text))


class _JsTokenStream:
    """Bounded-lookahead cursor over the lazy JS token stream.

    ``peek(index)`` reads tokens starting at ``index`` relative to the first
    token after the keyword that created the cursor.  Only lookahead tokens
    stay buffered, so memory is bounded by the lookahead (or a single
    import/export clause), not by the source file size.
    """

    __slots__ = ("_buffer", "_exhausted", "_iterator")

    def __init__(self, text: str, start: int = 0,
                 previous: _JsToken | None = None):
        self._iterator = _js_token_stream(
            text, start, previous, None)
        self._buffer: list[_JsToken] = []
        self._exhausted = False

    def peek(self, index: int = 0) -> _JsToken | None:
        buffer = self._buffer
        while len(buffer) <= index and not self._exhausted:
            try:
                buffer.append(next(self._iterator))
            except StopIteration:
                self._exhausted = True
        return buffer[index] if index < len(buffer) else None


def _js_target(token: _JsToken) -> str | None:
    if token.kind == "string" and token.value:
        return token.value
    return None


def _js_from_clause_target(
    stream: _JsTokenStream, start_offset: int,
) -> str | None:
    """Find ``from "target"`` in a static import/re-export clause."""
    offset = start_offset
    while True:
        token = stream.peek(offset)
        if token is None:
            return None
        if token.kind == "ident":
            if token.value == "from":
                following = stream.peek(offset + 1)
                if following is not None:
                    target = _js_target(following)
                    if target is not None:
                        return target
            offset += 1
            continue
        if token.kind == "punct" and token.value in "{}*,":
            offset += 1
            continue
        return None


def _js_line_column(text: str, index: int) -> tuple[int, int]:
    position = max(0, min(index, len(text)))
    line = text.count("\n", 0, position) + 1
    last_newline = text.rfind("\n", 0, position)
    column = position - last_newline
    return line, column


def _js_diagnostic(
    page_src: str, kind: str, reason: str, text: str, index: int,
) -> DiscoveryDiagnostic:
    line, column = _js_line_column(text, index)
    return DiscoveryDiagnostic(
        page_src=page_src, kind=kind, reason=reason, location=f"{line}:{column}")


def _js_argument_complete(following: _JsToken | None) -> bool:
    return (
        following is not None
        and following.kind == "punct"
        and following.value in {",", ")"}
    )


def _js_next_is_plus(following: _JsToken | None) -> bool:
    return (
        following is not None
        and following.kind == "punct"
        and following.value == "+"
    )


def _js_template_has_expression(raw: str) -> bool:
    index = 1
    while index < len(raw):
        char = raw[index]
        if char == "\\":
            index += 2
            continue
        if char == "$" and index + 1 < len(raw) and raw[index + 1] == "{":
            return True
        index += 1
    return False


def _js_template_literal_value(token: _JsToken) -> str | None:
    """Return the literal body of a complete template without ``${...}``."""
    raw = token.value
    if len(raw) < 2 or not raw.startswith("`"):
        return None
    index = 1
    while index < len(raw):
        char = raw[index]
        if char == "\\":
            index += 2
            continue
        if char == "`":
            if index != len(raw) - 1:
                return None
            if _js_template_has_expression(raw):
                return None
            return raw[1:index]
        index += 1
    return None


def _is_bare_module_specifier(value: str) -> bool:
    """Module specifiers without a relative/root/scheme prefix need a map."""
    raw = str(value or "").strip()
    if not raw:
        return False
    if raw.startswith(("./", "../", "/", "//", "#")):
        return False
    return not ("\\" in raw or _DRIVE_PREFIX.match(raw) or _SCHEME.match(raw))


def _js_bare_diagnostic(
    page_src: str, specifier: str, text: str, index: int,
) -> DiscoveryDiagnostic:
    line, column = _js_line_column(text, index)
    return DiscoveryDiagnostic(
        page_src=page_src,
        kind="js_bare_import",
        reason="BARE_IMPORT_SPECIFIER",
        location=f"{line}:{column}",
        specifier=str(specifier or "")[:200],
    )


def _discover_dynamic_import(
    stream: _JsTokenStream,
    keyword: _JsToken,
    text: str,
    page_src: str,
    found: list[Reference],
    diagnostics: list[DiscoveryDiagnostic],
) -> None:
    argument = stream.peek(1)
    if argument is None or (
        argument.kind == "punct"
        and argument.value == ")"
    ):
        diagnostics.append(_js_diagnostic(
            page_src, "js_computed_import", "DYNAMIC_IMPORT_EMPTY",
            text, keyword.start))
        return
    following = stream.peek(2)
    if argument.kind == "string":
        if _js_argument_complete(following):
            if argument.value:
                if _is_bare_module_specifier(argument.value):
                    diagnostics.append(_js_bare_diagnostic(
                        page_src, argument.value, text, keyword.start))
                else:
                    found.append(Reference(
                        value=argument.value, kind="js_import", page_src=page_src))
            else:
                diagnostics.append(_js_diagnostic(
                    page_src, "js_computed_import", "DYNAMIC_IMPORT_EMPTY",
                    text, keyword.start))
            return
        reason = (
            "DYNAMIC_IMPORT_CONCATENATION"
            if _js_next_is_plus(following)
            else "DYNAMIC_IMPORT_COMPUTED")
        diagnostics.append(_js_diagnostic(
            page_src, "js_computed_import", reason, text, keyword.start))
        return
    if argument.kind == "template":
        template_value = _js_template_literal_value(argument)
        if template_value is not None and _js_argument_complete(following):
            if template_value:
                if _is_bare_module_specifier(template_value):
                    diagnostics.append(_js_bare_diagnostic(
                        page_src, template_value, text, keyword.start))
                else:
                    found.append(Reference(
                        value=template_value, kind="js_import", page_src=page_src))
            else:
                diagnostics.append(_js_diagnostic(
                    page_src, "js_computed_import", "DYNAMIC_IMPORT_EMPTY",
                    text, keyword.start))
            return
        if _js_template_has_expression(argument.value):
            reason = "DYNAMIC_IMPORT_TEMPLATE"
        elif _js_next_is_plus(following):
            reason = "DYNAMIC_IMPORT_CONCATENATION"
        else:
            reason = "DYNAMIC_IMPORT_COMPUTED"
        diagnostics.append(_js_diagnostic(
            page_src, "js_computed_import", reason, text, keyword.start))
        return
    diagnostics.append(_js_diagnostic(
        page_src, "js_computed_import", "DYNAMIC_IMPORT_COMPUTED",
        text, keyword.start))


def _discover_new_url(
    stream: _JsTokenStream,
    keyword: _JsToken,
    text: str,
    page_src: str,
    found: list[Reference],
    diagnostics: list[DiscoveryDiagnostic],
) -> None:
    argument = stream.peek(2)
    if argument is None:
        diagnostics.append(_js_diagnostic(
            page_src, "js_computed_url", "COMPUTED_URL", text, keyword.start))
        return
    following = stream.peek(3)
    if argument.kind == "string":
        if _js_argument_complete(following):
            if argument.value:
                found.append(Reference(
                    value=argument.value, kind="js_import", page_src=page_src))
            else:
                diagnostics.append(_js_diagnostic(
                    page_src, "js_computed_url", "COMPUTED_URL",
                    text, keyword.start))
            return
        reason = (
            "COMPUTED_URL_CONCATENATION"
            if _js_next_is_plus(following)
            else "COMPUTED_URL")
        diagnostics.append(_js_diagnostic(
            page_src, "js_computed_url", reason, text, keyword.start))
        return
    if argument.kind == "template":
        template_value = _js_template_literal_value(argument)
        if template_value is not None and _js_argument_complete(following):
            if template_value:
                found.append(Reference(
                    value=template_value, kind="js_import", page_src=page_src))
            else:
                diagnostics.append(_js_diagnostic(
                    page_src, "js_computed_url", "COMPUTED_URL",
                    text, keyword.start))
            return
        if _js_template_has_expression(argument.value):
            reason = "COMPUTED_URL_TEMPLATE"
        elif _js_next_is_plus(following):
            reason = "COMPUTED_URL_CONCATENATION"
        else:
            reason = "COMPUTED_URL"
        diagnostics.append(_js_diagnostic(
            page_src, "js_computed_url", reason, text, keyword.start))
        return
    diagnostics.append(_js_diagnostic(
        page_src, "js_computed_url", "COMPUTED_URL", text, keyword.start))


def discover_js_details(text: str, page_src: str) -> JsDiscovery:
    """Discover JS imports/re-exports/``new URL`` plus unresolved diagnostics."""
    found: list[Reference] = []
    diagnostics: list[DiscoveryDiagnostic] = []
    for token in _js_token_stream(text, idents_only=True):
        if token.value == "import":
            stream = _JsTokenStream(text, token.end, token)
            next_token = stream.peek(0)
            if next_token is not None:
                if next_token.kind == "punct" and next_token.value == "(":
                    _discover_dynamic_import(
                        stream, token, text, page_src, found, diagnostics)
                else:
                    target = _js_target(next_token)
                    if target is None:
                        target = _js_from_clause_target(stream, 0)
                    if target is not None:
                        if _is_bare_module_specifier(target):
                            diagnostics.append(_js_bare_diagnostic(
                                page_src, target, text, token.start))
                        else:
                            found.append(Reference(
                                value=target, kind="js_import",
                                page_src=page_src))
        elif token.value == "export":
            stream = _JsTokenStream(text, token.end, token)
            next_token = stream.peek(0)
            target = None
            if next_token is not None and (
                (next_token.kind == "punct"
                 and next_token.value in "{}*")
                or (next_token.kind == "ident"
                    and next_token.value == "type")
            ):
                target = _js_from_clause_target(stream, 0)
            if target is not None:
                if _is_bare_module_specifier(target):
                    diagnostics.append(_js_bare_diagnostic(
                        page_src, target, text, token.start))
                else:
                    found.append(Reference(
                        value=target, kind="js_import",
                        page_src=page_src))
        elif token.value == "new":
            stream = _JsTokenStream(text, token.end, token)
            next_token = stream.peek(0)
            call_token = stream.peek(1)
            if (stream.peek(2) is not None
                    and next_token is not None
                    and next_token.kind == "ident"
                    and next_token.value == "URL"
                    and call_token is not None
                    and call_token.kind == "punct"
                    and call_token.value == "("):
                _discover_new_url(
                    stream, token, text, page_src, found, diagnostics)
    return JsDiscovery(tuple(found), tuple(diagnostics))


def discover_js(text: str, page_src: str) -> list[Reference]:
    """Discover static/dynamic imports, re-exports and ``new URL`` targets."""
    return list(discover_js_details(text, page_src).references)


def discover_json(text: str, page_src: str) -> list[Reference]:
    return [
        Reference(value=match.group(2), kind="json_path", page_src=page_src)
        for match in _JSON_PATH_RE.finditer(text)
    ]


def discover_references_with_diagnostics(
    ref: str, text: str,
) -> tuple[list[Reference], list[DiscoveryDiagnostic]]:
    """Suffix-dispatched discovery returning references plus diagnostics."""
    suffix = posixpath.splitext(ref)[1].lower()
    if suffix in {".html", ".htm"}:
        discovery = discover_html(text, ref)
        return list(discovery.references), list(discovery.diagnostics)
    if suffix == ".css":
        return discover_css(text, ref), []
    if suffix in {".js", ".mjs"}:
        discovery = discover_js_details(text, ref)
        return list(discovery.references), list(discovery.diagnostics)
    if suffix == ".json":
        return discover_json(text, ref), []
    return [], []


def discover_references(ref: str, text: str) -> list[Reference]:
    """Suffix-dispatched discovery; ``Reference.page_src`` is ``ref``."""
    references, _diagnostics = discover_references_with_diagnostics(ref, text)
    return references


# ------------------------------------------------------------------ rewriting


def rewrite_css(source: str, project_id: str, page_src: str, route: str) -> str:
    """Rewrite every local CSS reference exactly once; leave the rest verbatim."""
    replacements: list[tuple[int, int, str]] = []
    for match in _scan_css(source):
        if match.kind == "image_set":
            inside = source[match.split:match.end - 1]
            rewritten = rewrite_image_set(inside, project_id, page_src, route)
            if rewritten != inside:
                replacements.append((
                    match.start, match.end,
                    source[match.start:match.split] + rewritten + ")"))
            continue
        target = asset_url(match.value, project_id, page_src, route)
        if target is None:
            continue
        if match.kind == "css_import":
            prefix = source[match.start:match.split]
            replacements.append((
                match.start, match.end,
                prefix + "url('" + target.replace("'", "%27") + "')"))
        else:
            replacements.append((
                match.start, match.end,
                "url('" + target.replace("'", "%27") + "')"))
    if not replacements:
        return source
    replacements.sort(key=lambda item: item[0], reverse=True)
    result = source
    for start, end, replacement in replacements:
        result = result[:start] + replacement + result[end:]
    return result


def _escape_attribute(value: str, quote_char: str) -> str:
    escaped = html.escape(value, quote=False)
    if quote_char == '"':
        return escaped.replace('"', "&quot;")
    if quote_char == "'":
        return escaped.replace("'", "&#x27;")
    return escaped.replace('"', "&quot;")


def _rewrite_start_tag(raw: str, tag: str, project_id: str,
                       page_src: str, route: str) -> str:
    allowed = TAG_RESOURCE_ATTRS.get(tag, ())

    def replace(match: re.Match) -> str:
        name = match.group("name")
        lower = name.lower()
        quoted = match.group("value")
        if quoted[:1] in {'"', "'"}:
            quote_char = quoted[0]
            value = quoted[1:-1]
        else:
            quote_char = ""
            value = quoted
        rewritten: str | None = None
        if lower in allowed:
            target = asset_url(value, project_id, page_src, route)
            if target is None:
                return match.group(0)
            rewritten = html.escape(target, quote=True)
        elif lower == "style":
            decoded = html.unescape(value)
            new_css = rewrite_css(decoded, project_id, page_src, route)
            if new_css == decoded:
                return match.group(0)
            rewritten = _escape_attribute(new_css, quote_char)
        elif lower == "srcset" and tag in SRCSET_TAGS or lower == "imagesrcset" and tag in IMAGESRCSET_TAGS:
            decoded = html.unescape(value)
            new_set = rewrite_srcset(decoded, project_id, page_src, route)
            if new_set == decoded:
                return match.group(0)
            rewritten = _escape_attribute(new_set, quote_char)
        else:
            return match.group(0)
        if quote_char:
            return (match.group("lead") + name + match.group("eq")
                    + quote_char + rewritten + quote_char)
        return match.group("lead") + name + match.group("eq") + rewritten

    return _ATTR_RE.sub(replace, raw)


class _HtmlRewriteParser(HTMLParser):
    """Collect tag spans, then rewrite the original text in one pass."""

    def __init__(self, source: str, project_id: str, page_src: str, route: str):
        super().__init__(convert_charrefs=False)
        self.project_id = project_id
        self.page_src = page_src
        self.route = route
        line_starts = [0]
        for match in re.finditer("\n", source):
            line_starts.append(match.end())
        self._line_starts = line_starts
        self.replacements: list[tuple[int, int, str]] = []
        self._suppressed = 0

    def _offset(self) -> int:
        line, column = self.getpos()
        return self._line_starts[line - 1] + column

    def _record(self, tag: str) -> None:
        raw = self.get_starttag_text()
        if raw is None:
            return
        rewritten = _rewrite_start_tag(
            raw, tag, self.project_id, self.page_src, self.route)
        if rewritten != raw:
            start = self._offset()
            self.replacements.append((start, start + len(raw), rewritten))

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in _RCDATA_TAGS:
            self._suppressed += 1
            return
        if self._suppressed:
            return
        self._record(tag)

    def handle_startendtag(self, tag, attrs):
        tag = tag.lower()
        if tag in _RCDATA_TAGS or self._suppressed:
            return
        self._record(tag)

    def handle_endtag(self, tag):
        if tag.lower() in _RCDATA_TAGS and self._suppressed:
            self._suppressed -= 1


def _overlaps(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    for span_start, span_end in spans:
        if start < span_end and end > span_start:
            return True
    return False


def _opaque_spans(source: str) -> list[tuple[int, int]]:
    """Spans whose text is not markup: comments and raw-text element content."""
    spans = [(match.start(), match.end()) for match in _COMMENT_RE.finditer(source)]
    for match in _RAW_TEXT_OPEN_RE.finditer(source):
        close = re.compile(r"</" + match.group(1) + r"\s*>", re.IGNORECASE).search(
            source, match.end())
        spans.append((match.start(), close.end() if close else len(source)))
    return spans


def rewrite_html(source: str, project_id: str, page_src: str, route: str) -> str:
    """Rewrite resource attributes/styles only; script/navigation stays intact."""
    replacements: list[tuple[int, int, str]] = []
    opaque = _opaque_spans(source)
    for match in _STYLE_BLOCK_RE.finditer(source):
        # A ``<style>`` lookalike inside a comment or script string is text, not
        # a stylesheet: never rewrite it.
        if _overlaps(match.start(), match.end(), opaque):
            continue
        decoded = html.unescape(match.group(2))
        rewritten = rewrite_css(decoded, project_id, page_src, route)
        if rewritten != decoded:
            replacements.append((match.start(2), match.end(2), rewritten))
    parser = _HtmlRewriteParser(source, project_id, page_src, route)
    parser.feed(source)
    parser.close()
    replacements.extend(parser.replacements)
    if not replacements:
        return source
    replacements.sort(key=lambda item: item[0], reverse=True)
    result = source
    for start, end, replacement in replacements:
        result = result[:start] + replacement + result[end:]
    return result
