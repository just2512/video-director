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
single/double-quoted string literals, and template literals (``${...}``
interpolation expressions are treated as opaque template content).  Regex
literals are skipped with a previous-token heuristic.  Only these token
patterns produce references:

* static imports: ``import "m"`` and ``import ... from "m"``;
* re-exports: ``export { ... } from "m"``, ``export * from "m"`` and
  ``export * as ns from "m"``;
* dynamic imports: ``import("m")``;
* ``new URL("m", ...)`` (the first string argument).

Unsupported by design: computed/concatenated specifiers, ``require()``,
``import()`` with template literals, imports inside template interpolation
expressions, string-named import/export bindings, and regex/division
ambiguities the heuristic guesses wrong.  There is no JS rewriter; discovery
never modifies source bytes.
"""
from __future__ import annotations

import html
import posixpath
import re
from dataclasses import dataclass
from html.parser import HTMLParser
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
    """Tag-aware collector; excludes navigation, script text and comments."""

    def __init__(self, page_src: str):
        super().__init__(convert_charrefs=False)
        self.page_src = page_src
        self.references: list[Reference] = []
        self.base_href: str | None = None
        self._style_chunks: list[str] | None = None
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

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in _RCDATA_TAGS:
            self._suppressed += 1
            return
        if self._suppressed:
            # Raw-text content is not markup: a <style> lookalike inside
            # textarea/title/xmp must not open a stylesheet collector.
            return
        if tag == "style":
            self._style_chunks = []
            return
        self._add_tag(tag, attrs)

    def handle_startendtag(self, tag, attrs):
        tag = tag.lower()
        if tag in _RCDATA_TAGS or self._suppressed:
            return
        if tag == "style":
            self._style_chunks = None
            return
        self._add_tag(tag, attrs)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in _RCDATA_TAGS:
            if self._suppressed:
                self._suppressed -= 1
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
        if self._style_chunks is not None:
            self._style_chunks.append(data)

    def handle_entityref(self, name):
        if self._style_chunks is not None:
            self._style_chunks.append(f"&{name};")

    def handle_charref(self, name):
        if self._style_chunks is not None:
            self._style_chunks.append(f"&#{name};")


def discover_html(text: str, page_src: str) -> HtmlDiscovery:
    """Discover resource references in one HTML page (tag-aware)."""
    parser = _HtmlDiscoveryParser(page_src)
    parser.feed(text)
    parser.close()
    return HtmlDiscovery(tuple(parser.references), parser.base_href)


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


# --- JavaScript discovery -------------------------------------------------
# Lightweight lexer: comments are dropped and strings/templates/regexes become
# opaque tokens, so only real code tokens can match an import pattern.  This is
# deliberately not a full JS parser (see module docstring for the exact scope).


_JS_REGEX_KEYWORDS = frozenset({
    "await", "case", "delete", "do", "else", "extends", "in", "instanceof",
    "new", "of", "return", "throw", "typeof", "void", "yield",
})


@dataclass(frozen=True)
class _JsToken:
    kind: str
    value: str
    start: int
    end: int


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


def _read_js_string(text: str, start: int) -> tuple[str, int, bool]:
    """Read a single/double-quoted JS string; return raw value, end, closed."""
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
        if char in "\r\n":
            return "".join(chunks), index, False
        chunks.append(char)
        index += 1
    return "".join(chunks), length, False


def _skip_js_template(text: str, start: int) -> int:
    """Skip a template literal, including nested ``${...}`` interpolations."""
    index = start + 1
    length = len(text)
    while index < length:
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
            _, after, _closed = _read_js_string(text, index)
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


def _js_regex_allowed(tokens: list[_JsToken]) -> bool:
    if not tokens:
        return True
    last = tokens[-1]
    if last.kind == "ident":
        return last.value in _JS_REGEX_KEYWORDS
    if last.kind != "punct":
        return False
    if last.value in {")", "]", "}"}:
        return False
    if last.value in {"+", "-"} and len(tokens) >= 2:
        previous = tokens[-2]
        if previous.kind == "punct" and previous.value == last.value:
            return False
    return True


def _js_tokens(text: str) -> list[_JsToken]:
    tokens: list[_JsToken] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char in " \t\r\n\f\v":
            index += 1
            continue
        if char == "/" and index + 1 < length:
            next_char = text[index + 1]
            if next_char == "/":
                index = _skip_js_line_comment(text, index)
                continue
            if next_char == "*":
                index = _skip_js_block_comment(text, index)
                continue
            if _js_regex_allowed(tokens):
                regex_end = _read_js_regex(text, index)
                if regex_end is not None:
                    tokens.append(_JsToken(
                        "regex", text[index:regex_end], index, regex_end))
                    index = regex_end
                    continue
            tokens.append(_JsToken("punct", "/", index, index + 1))
            index += 1
            continue
        if char in {'"', "'"}:
            value, after, closed = _read_js_string(text, index)
            tokens.append(_JsToken(
                "string" if closed else "bad_string", value, index, after))
            index = after if after > index else index + 1
            continue
        if char == "`":
            after = _skip_js_template(text, index)
            tokens.append(_JsToken("template", text[index:after], index, after))
            index = after if after > index else index + 1
            continue
        if char.isalpha() or char in "_$" or ord(char) >= 128:
            end = index + 1
            while end < length and (
                    text[end].isalnum() or text[end] in "_$" or ord(text[end]) >= 128):
                end += 1
            tokens.append(_JsToken("ident", text[index:end], index, end))
            index = end
            continue
        if char.isdigit() or (
                char == "." and index + 1 < length and text[index + 1].isdigit()):
            end = index + 1
            while end < length and (text[end].isalnum() or text[end] in "._"):
                end += 1
            tokens.append(_JsToken("number", text[index:end], index, end))
            index = end
            continue
        tokens.append(_JsToken("punct", char, index, index + 1))
        index += 1
    return tokens


def _js_after_dot(tokens: list[_JsToken], index: int) -> bool:
    return index > 0 and tokens[index - 1].kind == "punct" \
        and tokens[index - 1].value == "."


def _js_target(token: _JsToken) -> str | None:
    if token.kind == "string" and token.value:
        return token.value
    return None


def _js_from_clause_target(tokens: list[_JsToken], index: int) -> str | None:
    """Find ``from "target"`` in a static import/re-export clause."""
    length = len(tokens)
    while index < length:
        token = tokens[index]
        if token.kind == "ident":
            if token.value == "from" and index + 1 < length:
                target = _js_target(tokens[index + 1])
                if target is not None:
                    return target
            index += 1
            continue
        if token.kind == "punct" and token.value in "{}*,":
            index += 1
            continue
        return None
    return None


def discover_js(text: str, page_src: str) -> list[Reference]:
    """Discover static/dynamic imports, re-exports and ``new URL`` targets."""
    tokens = _js_tokens(text)
    found: list[Reference] = []
    for index, token in enumerate(tokens):
        if token.kind != "ident" or _js_after_dot(tokens, index):
            continue
        if token.value == "import":
            if index + 1 >= len(tokens):
                continue
            next_token = tokens[index + 1]
            if next_token.kind == "punct" and next_token.value == "(":
                if index + 2 < len(tokens):
                    target = _js_target(tokens[index + 2])
                    if target is not None:
                        found.append(Reference(
                            value=target, kind="js_import", page_src=page_src))
                continue
            target = _js_target(next_token)
            if target is None:
                target = _js_from_clause_target(tokens, index + 1)
            if target is not None:
                found.append(Reference(
                    value=target, kind="js_import", page_src=page_src))
        elif token.value == "export":
            if index + 1 < len(tokens) and (
                (tokens[index + 1].kind == "punct"
                 and tokens[index + 1].value in "{}*")
                or (tokens[index + 1].kind == "ident"
                    and tokens[index + 1].value == "type")
            ):
                target = _js_from_clause_target(tokens, index + 1)
            else:
                target = None
            if target is not None:
                found.append(Reference(
                    value=target, kind="js_import", page_src=page_src))
        elif (token.value == "new" and index + 3 < len(tokens)
              and tokens[index + 1].kind == "ident"
              and tokens[index + 1].value == "URL"
              and tokens[index + 2].kind == "punct"
              and tokens[index + 2].value == "("):
            target = _js_target(tokens[index + 3])
            if target is not None:
                found.append(Reference(
                    value=target, kind="js_import", page_src=page_src))
    return found


def discover_json(text: str, page_src: str) -> list[Reference]:
    return [
        Reference(value=match.group(2), kind="json_path", page_src=page_src)
        for match in _JSON_PATH_RE.finditer(text)
    ]


def discover_references(ref: str, text: str) -> list[Reference]:
    """Suffix-dispatched discovery; ``Reference.page_src`` is ``ref``."""
    suffix = posixpath.splitext(ref)[1].lower()
    if suffix in {".html", ".htm"}:
        return list(discover_html(text, ref).references)
    if suffix == ".css":
        return discover_css(text, ref)
    if suffix in {".js", ".mjs"}:
        return discover_js(text, ref)
    if suffix == ".json":
        return discover_json(text, ref)
    return []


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
