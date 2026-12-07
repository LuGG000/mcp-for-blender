"""Read sections of the official Blender documentation.

The only request this makes is a GET of one docs.blender.org page, pinned to the
connected Blender's major.minor version. Nothing about the user, their scene or
their prompt is sent. Pages are cached on disk, so each is fetched at most once;
set BLENDER_MCP_DOCS_OFFLINE=1 to never touch the network (cached pages still work).
"""

import gzip
import hashlib
import logging
import os
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

logger = logging.getLogger("BlenderMCPServer")

DOCS_OFFLINE_ENV = "BLENDER_MCP_DOCS_OFFLINE"
DOCS_HOST = "docs.blender.org"
API_BASE = f"https://{DOCS_HOST}/api"
FETCH_TIMEOUT = 15.0
MAX_REDIRECTS = 3
# Pages are 0.3-0.8 MB; anything far beyond that is not a docs page.
MAX_PAGE_BYTES = 5_000_000


class DocsUnavailable(Exception):
    """The page could not be read; the message says why and where it lives."""


def docs_offline() -> bool:
    return os.environ.get(DOCS_OFFLINE_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def version_series(blender_version: str | None) -> str | None:
    """"5.3.0 Alpha" -> "5.3": the docs are published per major.minor."""
    match = re.match(r"\s*(\d+)\.(\d+)", blender_version or "")
    return f"{match.group(1)}.{match.group(2)}" if match else None


def api_url(rna_id: str, series: str) -> str | None:
    """The Python API page for "bpy.types.X[.member]" or "bpy.ops.<category>.<op>"."""
    parts = rna_id.split(".")
    if parts[:2] == ["bpy", "types"] and len(parts) >= 3:
        page = ".".join(parts[:3])
    elif parts[:2] == ["bpy", "ops"] and len(parts) == 4:
        page = ".".join(parts[:3])
    else:
        return None
    return f"{API_BASE}/{series}/{page}.html#{rna_id}"


def manual_url(path: str, series: str) -> str:
    """A manual page given as a path such as "modeling/modifiers/generate/decimate.html"."""
    return f"https://{DOCS_HOST}/manual/en/{series}/{path.lstrip('/')}"


def cache_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return base / "BlenderMCP" / "docs"


def cache_key(url: str) -> str:
    """One file per page: the fragment only picks a section of it."""
    return hashlib.sha256(url.split("#", 1)[0].encode()).hexdigest() + ".html.gz"


def _require_docs_host(url: str) -> None:
    """Blender's manual map can hold URLs of other add-ons; those are named, never requested."""
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname != DOCS_HOST:
        raise DocsUnavailable(f"Only pages on {DOCS_HOST} are fetched, and this one is elsewhere.")


def _get(url: str) -> httpx.Response:
    """GET a page, following redirects only while they stay on docs.blender.org."""
    for _ in range(MAX_REDIRECTS + 1):
        _require_docs_host(url)
        response = httpx.get(url, timeout=FETCH_TIMEOUT, follow_redirects=False)
        if not response.is_redirect:
            return response
        url = urljoin(url, response.headers.get("location", ""))
    raise DocsUnavailable(f"{DOCS_HOST} redirected too often.")


def fetch_page(url: str) -> str:
    """The HTML of a docs page, from the cache or, unless switched off, from docs.blender.org."""
    _require_docs_host(url)
    path = cache_dir() / cache_key(url)
    try:
        return gzip.decompress(path.read_bytes()).decode("utf-8")
    except (OSError, EOFError, UnicodeDecodeError):
        pass
    if docs_offline():
        raise DocsUnavailable(f"{DOCS_OFFLINE_ENV} is set and this page is not cached.")
    page_url = url.split("#", 1)[0]
    try:
        response = _get(page_url)
    except httpx.HTTPError as e:
        raise DocsUnavailable(f"Could not reach docs.blender.org ({type(e).__name__}); the computer may be offline.")
    if response.status_code == 404:
        raise DocsUnavailable("docs.blender.org has no such page for this Blender version.")
    if response.status_code != 200 or len(response.content) > MAX_PAGE_BYTES:
        raise DocsUnavailable(f"docs.blender.org answered HTTP {response.status_code}.")
    html = response.text
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(gzip.compress(html.encode("utf-8")))
    except OSError as e:
        logger.debug(f"Could not cache {page_url}: {e}")
    return html


class _Node:
    def __init__(self, tag, attrs, parent):
        self.tag = tag
        self.id = dict(attrs).get("id")
        self.classes = (dict(attrs).get("class") or "").split()
        self.parent = parent
        self.children = []  # _Node or str


class _TreeBuilder(HTMLParser):
    VOID = {"br", "hr", "img", "meta", "link", "input", "wbr", "col", "area", "base", "source"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = self.current = _Node("#root", [], None)

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, attrs, self.current)
        self.current.children.append(node)
        if tag not in self.VOID:
            self.current = node

    def handle_startendtag(self, tag, attrs):
        self.current.children.append(_Node(tag, attrs, self.current))

    def handle_endtag(self, tag):
        node = self.current
        while node is not None and node.tag != tag:
            node = node.parent
        if node is not None and node.parent is not None:
            self.current = node.parent

    def handle_data(self, data):
        self.current.children.append(data)


_BLOCKS = {"p", "li", "dt", "dd", "dl", "div", "section", "ul", "ol", "table", "tr", "pre",
           "h1", "h2", "h3", "h4", "h5", "h6", "br"}
_SKIPPED = {"script", "style", "nav", "head", "svg", "button"}


def _find_id(node, wanted):
    if node.id == wanted:
        return node
    for child in node.children:
        if isinstance(child, _Node) and (found := _find_id(child, wanted)):
            return found
    return None


def _find_tag(node, tag):
    if node.tag == tag:
        return node
    for child in node.children:
        if isinstance(child, _Node) and (found := _find_tag(child, tag)):
            return found
    return None


def _pieces(node, start):
    """Text of a subtree in document order; nothing before the node `start` (if given)."""
    state = {"started": start is None}

    def walk(n):
        if n is start:
            state["started"] = True
        if n.tag in _SKIPPED or (n.tag == "a" and "headerlink" in n.classes):
            return
        if n.tag in _BLOCKS and state["started"]:
            yield "\n"
        for child in n.children:
            if isinstance(child, str):
                if state["started"]:
                    yield child
            else:
                yield from walk(child)
        if n.tag in _BLOCKS and state["started"]:
            yield "\n"

    return walk(node)


def extract_section(html: str, fragment: str | None) -> str:
    """Plain text of the part of a Sphinx page that `fragment` points at.

    A documented member (<dt id=...>) gives its whole definition, a section its
    whole section, any other anchor the text of its section from the anchor on.
    Without a fragment, or if the page has no such anchor, the page's main content.
    """
    builder = _TreeBuilder()
    builder.feed(html)
    anchor = _find_id(builder.root, fragment) if fragment else None
    start = None
    if anchor is None:
        container = _find_tag(builder.root, "article") or builder.root
    elif anchor.tag in ("dt", "section"):
        container = anchor.parent if anchor.tag == "dt" else anchor
    else:
        container, start = anchor, anchor
        while container.parent is not None and container.tag not in ("section", "dl"):
            container = container.parent
    text = "".join(_pieces(container, start))
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def trim_text(text: str, max_chars: int) -> str:
    """Cut at the last paragraph break that fits, and say how much was left out."""
    if len(text) <= max_chars:
        return text
    cut = text.rfind("\n\n", 0, max_chars)
    cut = cut if cut > max_chars // 2 else max_chars
    return f"{text[:cut].rstrip()}\n\n[... {len(text) - cut} more characters on the page]"


def read_section(url: str, max_chars: int) -> str:
    """Trimmed text of the section a docs URL points at."""
    fragment = url.split("#", 1)[1] if "#" in url else None
    return trim_text(extract_section(fetch_page(url), fragment), max_chars)
