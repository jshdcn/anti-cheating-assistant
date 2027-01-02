"""HTML to Markdown conversion using only the Python standard library.

This is deliberately a small readability-style extractor rather than a full
browser engine: it strips scripts/styles/navigation, picks the main article
when one is obvious, and renders common structural and inline HTML as Markdown.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import urljoin

VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
}
SKIP_TAGS = {
    "script", "style", "noscript", "template", "svg", "canvas", "iframe",
    "form", "button", "select", "textarea", "input", "head", "meta", "link",
    "title", "nav", "header", "footer", "aside",
}
BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "details", "dialog", "dd",
    "div", "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form",
    "h1", "h2", "h3", "h4", "h5", "h6", "header", "hgroup", "hr", "li",
    "main", "nav", "ol", "p", "pre", "section", "table", "ul",
}


class Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag: str, attrs: dict[str, str] | None = None):
        self.tag = tag
        self.attrs = attrs or {}
        self.children: list[Node | str] = []
        self.parent: Node | None = None


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("#document")
        self.stack: list[Node] = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        node = Node(tag, {key.lower(): (value or "") for key, value in attrs})
        node.parent = self.stack[-1]
        self.stack[-1].children.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        node = Node(tag, {key.lower(): (value or "") for key, value in attrs})
        node.parent = self.stack[-1]
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data: str) -> None:
        if data:
            self.stack[-1].children.append(data)


def _text_content(node: Node | str) -> str:
    if isinstance(node, str):
        return node
    if node.tag in SKIP_TAGS:
        return ""
    return " ".join(
        part for part in (_text_content(child) for child in node.children) if part
    )


def _find_first(node: Node, tag: str) -> Node | None:
    if node.tag == tag:
        return node
    for child in node.children:
        if isinstance(child, Node):
            found = _find_first(child, tag)
            if found is not None:
                return found
    return None


def _best_content(root: Node) -> Node:
    candidates: list[Node] = []

    def walk(node: Node) -> None:
        if node.tag in ("article", "main"):
            candidates.append(node)
        for child in node.children:
            if isinstance(child, Node):
                walk(child)

    walk(root)
    if candidates:
        best = max(candidates, key=lambda n: len(re.sub(r"\s+", "", _text_content(n))))
        if len(re.sub(r"\s+", "", _text_content(best))) >= 200:
            return best
    body = _find_first(root, "body")
    return body or root


def _normalize_inline(text: str) -> str:
    return re.sub(r"[ \t\r\n\f\v]+", " ", text)


def _escape_table_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ").strip()


def _code_fence(text: str) -> str:
    longest = 0
    run = 0
    for char in text:
        run = run + 1 if char == "`" else 0
        longest = max(longest, run)
    return "`" * max(3, longest + 1)


class _MarkdownRenderer:
    def __init__(self, base_url: str):
        self.base_url = base_url

    def render_children(self, node: Node, *, inline: bool = False) -> str:
        return "".join(
            self.render(child, inline=inline) for child in node.children
        )

    def render(self, node: Node | str, *, inline: bool = False) -> str:
        if isinstance(node, str):
            if inline:
                return _normalize_inline(node)
            return _normalize_inline(node)
        tag = node.tag
        if tag in SKIP_TAGS or "hidden" in node.attrs or node.attrs.get("aria-hidden") == "true":
            return ""
        if tag in ("html", "body", "#document"):
            return self.render_children(node)
        if tag in ("strong", "b"):
            inner = self.render_children(node, inline=True).strip()
            return f"**{inner}**" if inner else ""
        if tag in ("em", "i"):
            inner = self.render_children(node, inline=True).strip()
            return f"*{inner}*" if inner else ""
        if tag in ("del", "s", "strike"):
            inner = self.render_children(node, inline=True).strip()
            return f"~~{inner}~~" if inner else ""
        if tag == "br":
            return "\n"
        if tag == "hr":
            return "\n\n---\n\n"
        if tag in ("code", "kbd", "samp", "tt"):
            text = "".join(
                child for child in node.children if isinstance(child, str)
            ) or _text_content(node)
            text = text.strip()
            if not text:
                return ""
            fence = "`" * (max(1, max((len(run) for run in re.findall(r"`+", text)), default=0) + 1))
            return f"{fence}{text}{fence}"
        if tag == "pre":
            code_node = _find_first(node, "code") or node
            text = _raw_text(code_node)
            language = ""
            classes = code_node.attrs.get("class", "").split()
            for item in classes:
                if item.startswith("language-"):
                    language = item[len("language-"):]
                    break
            fence = _code_fence(text)
            body = text.rstrip("\n")
            return f"\n\n{fence}{language}\n{body}\n{fence}\n\n"
        if tag == "a":
            inner = self.render_children(node, inline=True).strip()
            href = node.attrs.get("href", "").strip()
            if not href:
                return inner
            absolute = urljoin(self.base_url, href)
            title = node.attrs.get("title", "").strip()
            title_part = f' "{title.replace(chr(34), chr(39))}"' if title else ""
            return f"[{inner or absolute}]({absolute}{title_part})"
        if tag == "img":
            src = node.attrs.get("src", "").strip()
            if not src:
                return ""
            alt = node.attrs.get("alt", "").replace("[", "\\[").replace("]", "\\]")
            absolute = urljoin(self.base_url, src)
            title = node.attrs.get("title", "").strip()
            title_part = f' "{title.replace(chr(34), chr(39))}"' if title else ""
            return f"![{alt}]({absolute}{title_part})"
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            level = int(tag[1])
            inner = self.render_children(node, inline=True).strip()
            if not inner:
                return ""
            return f"\n\n{'#' * level} {inner}\n\n"
        if tag == "p":
            inner = self.render_children(node).strip()
            return f"\n\n{inner}\n\n" if inner else ""
        if tag == "blockquote":
            inner = self.render_children(node).strip()
            if not inner:
                return ""
            quoted = "\n".join(
                f"> {line}" if line else ">" for line in inner.split("\n")
            )
            return f"\n\n{quoted}\n\n"
        if tag in ("ul", "ol"):
            return self._render_list(node, ordered=(tag == "ol"))
        if tag == "li":
            inner = self.render_children(node).strip()
            return f"\n\n{inner}\n\n" if inner else ""
        if tag == "table":
            return self._render_table(node)
        if tag == "dl":
            parts = []
            for child in node.children:
                if not isinstance(child, Node):
                    continue
                if child.tag == "dt":
                    parts.append(self.render_children(child, inline=True).strip())
                elif child.tag == "dd":
                    parts.append("  " + self.render_children(child).strip())
            return "\n\n" + "\n".join(p for p in parts if p) + "\n\n"
        if tag in BLOCK_TAGS:
            inner = self.render_children(node).strip()
            if not inner:
                return ""
            # Avoid padding inline-only divs into loud paragraph breaks.
            has_block = any(
                isinstance(child, Node) and child.tag in BLOCK_TAGS
                for child in node.children
            )
            if tag == "div" and not has_block:
                return inner + "\n"
            return f"\n\n{inner}\n\n"
        return self.render_children(node, inline=inline)

    def _render_list(self, node: Node, *, ordered: bool, depth: int = 0) -> str:
        lines: list[str] = []
        index = 1
        for child in node.children:
            if not isinstance(child, Node):
                continue
            if child.tag == "li":
                marker = f"{index}. " if ordered else "- "
                index += 1
                parts: list[str] = []
                nested: list[str] = []
                for sub in child.children:
                    if isinstance(sub, Node) and sub.tag in ("ul", "ol"):
                        nested.append(
                            self._render_list(
                                sub, ordered=(sub.tag == "ol"), depth=depth + 1
                            ).strip("\n")
                        )
                    elif isinstance(sub, Node) and sub.tag in ("p", "div"):
                        text = self.render_children(sub).strip()
                        if text:
                            parts.append(text)
                    else:
                        text = self.render(sub).strip()
                        if text:
                            parts.append(text)
                body = "\n".join(parts).strip()
                if not body and nested:
                    body = ""
                indented = body.replace("\n", "\n" + " " * len(marker))
                lines.append((" " * (depth * 2)) + marker + indented)
                for inner in nested:
                    for line in inner.splitlines():
                        lines.append((" " * (depth * 2)) + "  " + line)
            elif child.tag in ("ul", "ol"):
                nested = self._render_list(
                    child, ordered=(child.tag == "ol"), depth=depth + 1
                )
                lines.extend(nested.splitlines())
        return "\n\n" + "\n".join(line for line in lines if line.strip()) + "\n\n"

    def _render_table(self, node: Node) -> str:
        rows: list[list[str]] = []
        header_rows = 0

        def collect_tr(container: Node) -> None:
            nonlocal header_rows
            for child in container.children:
                if not isinstance(child, Node):
                    continue
                if child.tag == "tr":
                    cells: list[str] = []
                    is_header = True
                    for cell in child.children:
                        if isinstance(cell, Node) and cell.tag in ("th", "td"):
                            text = self.render_children(cell, inline=True)
                            cells.append(_escape_table_cell(text))
                            if cell.tag != "th":
                                is_header = False
                    if cells:
                        rows.append(cells)
                        if is_header and len(rows) == 1:
                            header_rows = 1
                elif child.tag in ("thead", "tbody", "tfoot"):
                    collect_tr(child)

        collect_tr(node)
        if not rows:
            return ""
        width = max(len(row) for row in rows)
        normalized = [row + [""] * (width - len(row)) for row in rows]
        if not header_rows:
            normalized.insert(0, [""] * width)
        header = normalized[0]
        separator = ["---"] * width
        lines = [
            "| " + " | ".join(header) + " |",
            "| " + " | ".join(separator) + " |",
        ]
        for row in normalized[1:]:
            lines.append("| " + " | ".join(row) + " |")
        return "\n\n" + "\n".join(lines) + "\n\n"


def _raw_text(node: Node | str) -> str:
    if isinstance(node, str):
        return node
    if node.tag == "br":
        return "\n"
    return "".join(_raw_text(child) for child in node.children)


def extract_content_from_html(html: str, base_url: str = "") -> str:
    """Return a Markdown representation of *html*."""
    builder = _TreeBuilder()
    try:
        builder.feed(html)
        builder.close()
    except Exception:
        return "<error>Page failed to be simplified from HTML</error>"
    root = builder.root
    title_node = _find_first(root, "title")
    title = _normalize_inline(_raw_text(title_node)).strip() if title_node else ""
    content = _best_content(root)
    renderer = _MarkdownRenderer(base_url)
    markdown = renderer.render(content)
    markdown = re.sub(r"[ \t]+\n", "\n", markdown)
    markdown = re.sub(r"\n{3,}", "\n\n", markdown).strip()
    if title:
        title_heading = f"# {title}"
        if markdown.startswith(title_heading):
            return markdown
        markdown = f"{title_heading}\n\n{markdown}".strip()
    if not markdown:
        return "<error>Page failed to be simplified from HTML</error>"
    return markdown
