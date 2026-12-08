#!/usr/bin/env python3
"""
Extract full actual chapters, paragraphs, blockquotes, headings, page folios,
and endnotes from any .epub or .pdf file into structured JSON for Book Viz Studio.
Never summarizes prose—preserves the complete text of the book.
"""

import html
import json
import os
import posixpath
import re
import sys
import zipfile
from html.parser import HTMLParser
from urllib.parse import unquote, urldefrag
import xml.etree.ElementTree as ET

try:
    import fitz  # PyMuPDF
except ImportError:
    fitz = None


ROMAN_NUMERALS = [
    "I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X",
    "XI", "XII", "XIII", "XIV", "XV", "XVI", "XVII", "XVIII", "XIX", "XX",
]

NUMBER_WORDS = [
    "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten",
    "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen", "Seventeen",
    "Eighteen", "Nineteen", "Twenty", "Twenty-One", "Twenty-Two", "Twenty-Three",
    "Twenty-Four", "Twenty-Five", "Twenty-Six", "Twenty-Seven", "Twenty-Eight",
    "Twenty-Nine", "Thirty",
]

SKIP_TOC_PATTERNS = re.compile(
    r"^((front|back)\s+)?cover\b|^(half[-\s]*title|title\s*page|copyright|dedication|contents|table\s+of\s+contents|"
    r"illustrations|list\s+of\s+figures|acknowledg(e)?ments|about\s+the\s+author|"
    r"also\s+by|index|colophon|frontispiece|praise\s+for|document\s+outline)\b",
    re.IGNORECASE,
)

NOTES_TOC_PATTERNS = re.compile(
    r"^(notes|endnotes|footnotes|references|bibliograph(y|ical))\b",
    re.IGNORECASE,
)


def clean_ebook_page_placeholders(text_html: str) -> str:
    """Strip unresolved EPUB-to-PDF print-page cross-reference placeholders like '(this page–this page)' or '(see Map 9, this page)'."""
    if "this page" not in (text_html or "").lower():
        return text_html
    s = re.sub(
        r"(\((?:see\s+)?(?:Map|Figure|Fig\.|Table|Chapter|Section|Plate)\s+\d+)\s*(?:,\s*|\s+on\s+)this\s+page(?:\s*[–—-]\s*this\s+page)?\)",
        r"\1)",
        text_html,
        flags=re.I,
    )
    s = re.sub(
        r"\s*\((?:see\s+|e\.g\.,\s*)?this\s+page(?:\s*(?:[–—-]|and|,)\s*this\s+page)*\)",
        "",
        s,
        flags=re.I,
    )
    return s


def is_standalone_italic_heading(plain: str) -> bool:
    t = clean_whitespace(plain)
    if len(t) < 3 or len(t) > 88:
        return False
    if not re.match(r'^[A-Z0-9“"\']', t):
        return False
    if t.startswith(('“', '"')) and not t.endswith("?"):
        return False
    if re.search(r"[.,;!]$", t) and not t.endswith("…") and not t.endswith("..."):
        return False
    if re.match(
        r"^(\d{1,2}:\d{2}|\(|copyright\b|foreword\s*©|all\s+rights|isbn\b|v\d+\.\d+|"
        r"examples?\s+of\b|worksheet\s+for\b|agenda$|messages$|apr|jan|feb|mar|may|jun|jul|aug|sep|oct|nov|dec)",
        t,
        re.I,
    ):
        return False
    # Exclude long lowercase-heavy caption sentences ("By peering through...", "An achiever will...")
    words = t.split()
    if len(words) >= 9 and any(w.lower() in {"will", "should", "can", "tend", "appears", "means"} for w in words):
        return False
    return True


def normalize_part_label(raw_part: str) -> str:
    t = clean_whitespace(raw_part)
    m = re.match(r"^(part|book|unit)\s+([0-9ivxlcdm]+)\s*[:.\-–—]+\s*(.+)$", t, re.I)
    if m:
        return f"{m.group(1).title()} {m.group(2).upper()} · {m.group(3).strip()}"
    return t


def chapter_word_label(n: int) -> str:
    if 1 <= n <= len(NUMBER_WORDS):
        return f"Chapter {NUMBER_WORDS[n - 1]}"
    return f"Chapter {n}"


def clean_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def strip_tags(raw_html: str) -> str:
    return clean_whitespace(html.unescape(re.sub(r"<[^>]+>", " ", raw_html or "")))


def count_words(text: str) -> int:
    t = strip_tags(text)
    if not t:
        return 0
    return len(t.split())


def make_short_title(title: str, fallback: str) -> str:
    t = clean_whitespace(title)
    t = re.sub(r"^(chapter|part|book|section)\s+([0-9ivxlcdm]+|[a-z-]+)\s*[:.\-–—]?\s*", "", t, flags=re.I)
    if not t:
        t = clean_whitespace(title) or fallback
    words = t.split()
    if len(words) > 5:
        return " ".join(words[:5]) + "…"
    return t


# ============================================================================
# EPUB XHTML Parser (Preserves <p>, <em>, <strong>, <blockquote>, <h2>, notes)
# ============================================================================

class EpubXHTMLConverter(HTMLParser):
    BLOCK_TAGS = {"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote"}
    INLINE_EM = {"em", "i"}
    INLINE_STRONG = {"strong", "b"}
    INLINE_PASSTHROUGH = {"sub", "sup", "code"}
    SKIP_CONTENT_TAGS = {"script", "style", "head", "title", "svg", "nav"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks = []
        self.footnotes_by_id = {}
        self.note_links = []
        self._skip_depth = 0
        self._in_blockquote = 0
        self._in_aside_note_id = None
        self._aside_buf = []
        self._in_figure = False
        self._figure_id = ""
        self._figure_img_src = ""
        self._figure_img_alt = ""
        self._figure_cap_buf = []
        self._in_table = False
        self._table_id = ""
        self._in_thead = False
        self._table_rows = []
        self._cur_row_cells = None
        self._cur_row_is_header = False
        self._cur_cell_buf = None
        self._list_stack = []  # [{"type": "ul"|"ol", "items": [str]}]
        self._in_pre = False
        self._pre_buf = []
        self._current_tag = None
        self._current_attrs = {}
        self._buf = []
        self._inline_stack = []
        self._pending_ids = []
        self.first_heading = ""

    def _push_buf(self, s: str):
        if self._skip_depth > 0:
            return
        if self._in_aside_note_id is not None:
            self._aside_buf.append(s)
        elif self._in_pre:
            self._pre_buf.append(s)
        elif self._in_table:
            if self._cur_cell_buf is not None:
                self._cur_cell_buf.append(s)
        elif self._in_figure:
            self._figure_cap_buf.append(s)
        elif self._current_tag is not None:
            self._buf.append(s)

    def _flush_block(self):
        if self._current_tag is None:
            return
        raw = "".join(self._buf).strip()
        raw = re.sub(r"\s+", " ", raw).strip()
        tag = self._current_tag
        attrs = self._current_attrs
        elem_id = attrs.get("id", "")
        collected_ids = []
        if elem_id:
            collected_ids.append(elem_id)
        for pid in self._pending_ids:
            if pid and pid not in collected_ids:
                collected_ids.append(pid)
        self._current_tag = None
        self._current_attrs = {}
        self._buf = []
        if not raw:
            # Keep collected_ids in self._pending_ids so the next non-empty block inherits the anchor!
            self._pending_ids = collected_ids
            return
        self._pending_ids = []
        has_folio_only = bool(re.search(r"\[\[FOLIO:[^\]]+\]\]", raw)) and not strip_tags(
            re.sub(r"\[\[FOLIO:[^\]]+\]\]", "", raw)
        )
        if not strip_tags(raw) and not has_folio_only:
            self._pending_ids = collected_ids
            return
        if has_folio_only:
            self.blocks.append({"type": "folio_only", "html": raw, "id": elem_id, "ids": collected_ids})
            return

        epub_type = attrs.get("epub:type", "") or attrs.get("role", "")
        cls = attrs.get("class", "").lower()

        # Detect footnote/endnote paragraphs inside the file
        if (
            "footnote" in epub_type
            or "endnote" in epub_type
            or "doc-endnote" in epub_type
            or "footnote" in cls
            or "endnote" in cls
        ) and elem_id:
            self.footnotes_by_id[elem_id] = raw
            return

        if self._list_stack:
            self._list_stack[-1]["items"].append(raw)
            return

        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            plain = clean_whitespace(strip_tags(re.sub(r"\[\[FOLIO:[^\]]+\]\]", "", raw)))
            folios_prefix = "".join(re.findall(r"\[\[FOLIO:[^\]]+\]\]", raw))
            if not plain:
                self._pending_ids = collected_ids
                return
            if not self.first_heading and tag in ("h1", "h2") and not collected_ids:
                self.first_heading = plain
                if folios_prefix:
                    self.blocks.append({"type": "folio_only", "html": folios_prefix, "id": "", "ids": collected_ids})
                return
            h_type = "subhead3" if tag in ("h4", "h5", "h6") or "int_niv2" in cls else "subhead"
            self.blocks.append({"type": h_type, "html": folios_prefix + html.escape(plain), "id": elem_id, "ids": collected_ids})
        elif self._in_blockquote > 0 or tag == "blockquote" or "quote" in cls or "extract" in cls:
            self.blocks.append({"type": "blockquote", "html": raw, "id": elem_id, "ids": collected_ids})
        else:
            # Check if this <p> is a figure caption right after an uncaptioned <img>, or a standalone italic section subhead
            no_folio_raw = re.sub(r"\[\[FOLIO:[^\]]+\]\]", "", raw).strip()
            folios_prefix = "".join(re.findall(r"\[\[FOLIO:[^\]]+\]\]", raw))
            m_pure_em = re.fullmatch(r"<em>([^<]+)</em>", no_folio_raw)
            if m_pure_em:
                em_plain = clean_whitespace(html.unescape(m_pure_em.group(1)))
                prev_blk = self.blocks[-1] if self.blocks else None
                if (
                    prev_blk
                    and prev_blk.get("type") == "figure"
                    and (not prev_blk.get("caption") or re.match(r"^image\s+\d+$", prev_blk.get("caption", ""), re.I))
                    and len(em_plain) <= 200
                ):
                    prev_blk["caption"] = em_plain
                    prev_blk["html"] = html.escape(em_plain)
                    for cid in collected_ids:
                        if cid not in prev_blk.setdefault("ids", []):
                            prev_blk["ids"].append(cid)
                    return
                if is_standalone_italic_heading(em_plain):
                    self.blocks.append({
                        "type": "subhead3",
                        "html": folios_prefix + html.escape(em_plain),
                        "id": elem_id,
                        "ids": collected_ids,
                    })
                    return
            self.blocks.append({"type": "p", "html": raw, "id": elem_id, "ids": collected_ids})

    def _handle_inline_start(self, tag, attr_map, epub_type):
        if tag == "br":
            self._push_buf("<br>" if self._in_table else " ")
            return True
        if tag == "span":
            if "pagebreak" in epub_type or "doc-pagebreak" in epub_type:
                pg = attr_map.get("title") or attr_map.get("aria-label") or ""
                pg_num = re.sub(r"[^0-9ivxlcdmIVXLCDM]", "", pg)
                if pg_num:
                    self._push_buf(f"[[FOLIO:{pg_num}]]")
                return True
            s_cls = attr_map.get("class", "").lower()
            if "mev1" in s_cls or "code" in s_cls or "mono" in s_cls:
                self._inline_stack.append("span_code")
                self._push_buf("<code>")
                return True
            self._inline_stack.append("span_plain")
            return True
        if tag in self.INLINE_EM:
            self._inline_stack.append("em")
            self._push_buf("<em>")
            return True
        if tag in self.INLINE_STRONG:
            self._inline_stack.append("strong")
            self._push_buf("<strong>")
            return True
        if tag in self.INLINE_PASSTHROUGH:
            self._inline_stack.append(tag)
            self._push_buf(f"<{tag}>")
            return True
        if tag == "a":
            href = attr_map.get("href", "")
            cls = attr_map.get("class", "").lower()
            is_noteref = (
                "noteref" in epub_type
                or "footnote" in cls
                or "endnote" in cls
                or bool(re.search(r"#(fn|note|en|ftn|ref)[-_]?\d+", href, re.I))
            )
            if is_noteref and href:
                self._inline_stack.append(("noteref", href))
                self._push_buf(f"[[NOTEREF:{href}::")
            elif href.startswith(("http://", "https://")):
                safe_href = html.escape(href, quote=True)
                self._inline_stack.append(("extlink", safe_href))
                self._push_buf(f'<a href="{safe_href}" target="_blank" rel="noopener noreferrer" class="prose-link">')
            else:
                self._inline_stack.append(("a", ""))
            return True
        return False

    def _handle_inline_end(self, tag):
        if tag == "span":
            if self._inline_stack and self._inline_stack[-1] in ("span_code", "span_plain"):
                kind = self._inline_stack.pop()
                if kind == "span_code":
                    self._push_buf("</code>")
            return True
        if tag in self.INLINE_EM:
            if self._inline_stack and self._inline_stack[-1] == "em":
                self._inline_stack.pop()
                self._push_buf("</em>")
            return True
        if tag in self.INLINE_STRONG:
            if self._inline_stack and self._inline_stack[-1] == "strong":
                self._inline_stack.pop()
                self._push_buf("</strong>")
            return True
        if tag in self.INLINE_PASSTHROUGH:
            if self._inline_stack and self._inline_stack[-1] == tag:
                self._inline_stack.pop()
                self._push_buf(f"</{tag}>")
            return True
        if tag == "a":
            if self._inline_stack and isinstance(self._inline_stack[-1], tuple):
                kind, _ = self._inline_stack.pop()
                if kind == "noteref":
                    self._push_buf("]]")
                elif kind == "extlink":
                    self._push_buf("</a>")
            return True
        return False

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if tag in self.SKIP_CONTENT_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return

        epub_type = attr_map.get("epub:type", "") + " " + attr_map.get("role", "")
        elem_id = attr_map.get("id", "")
        if elem_id and tag not in ("aside", "p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "div"):
            if elem_id not in self._pending_ids:
                self._pending_ids.append(elem_id)

        if tag == "aside" and ("note" in epub_type or elem_id):
            self._flush_block()
            self._in_aside_note_id = elem_id or f"aside_{len(self.footnotes_by_id)+1}"
            self._aside_buf = []
            return

        if tag == "pre":
            self._flush_block()
            self._in_pre = True
            self._pre_buf = []
            return

        if self._in_pre:
            if tag == "br":
                self._pre_buf.append("\n")
            return

        if tag == "table":
            self._flush_block()
            self._in_table = True
            self._table_id = elem_id
            self._in_thead = False
            self._table_rows = []
            self._cur_row_cells = None
            self._cur_cell_buf = None
            return

        if self._in_table:
            if tag == "thead":
                self._in_thead = True
            elif tag == "tr":
                self._cur_row_cells = []
                self._cur_row_is_header = self._in_thead
            elif tag in ("th", "td"):
                self._cur_cell_buf = []
                if tag == "th":
                    self._cur_row_is_header = True
            elif tag == "p":
                if self._cur_cell_buf and self._cur_cell_buf[-1].strip():
                    self._cur_cell_buf.append("<br>")
            else:
                self._handle_inline_start(tag, attr_map, epub_type)
            return

        if tag == "figure":
            self._flush_block()
            self._in_figure = True
            self._figure_id = elem_id
            self._figure_img_src = ""
            self._figure_img_alt = ""
            self._figure_cap_buf = []
            return

        if tag == "img":
            src = (attr_map.get("src") or "").strip()
            alt = clean_whitespace(attr_map.get("alt") or "")
            role = (attr_map.get("role") or "").lower()
            if not src or role == "doc-cover" or re.search(r"(^|/)cover\.(jpg|jpeg|png|webp)$", src, re.I):
                return
            if self._in_figure:
                if not self._figure_img_src:
                    self._figure_img_src = src
                    self._figure_img_alt = alt
            else:
                self._flush_block()
                fig_ids = [elem_id] if elem_id else []
                for pid in self._pending_ids:
                    if pid and pid not in fig_ids:
                        fig_ids.append(pid)
                self._pending_ids = []
                clean_alt = "" if re.match(r"^image\s+\d+$", alt, re.I) else alt
                self.blocks.append({
                    "type": "figure",
                    "raw_src": src,
                    "caption": clean_alt,
                    "html": html.escape(clean_alt),
                    "id": elem_id,
                    "ids": fig_ids,
                })
            return

        if self._in_figure:
            self._handle_inline_start(tag, attr_map, epub_type)
            return

        if tag in ("ul", "ol"):
            self._flush_block()
            self._list_stack.append({"type": tag, "items": []})
            return

        if tag == "blockquote":
            self._flush_block()
            self._in_blockquote += 1
            return

        if tag in ("p", "h1", "h2", "h3", "h4", "h5", "h6", "li"):
            self._flush_block()
            self._current_tag = tag
            self._current_attrs = attr_map
            return

        if tag == "div" and self._current_tag is None:
            self._current_tag = "div"
            self._current_attrs = attr_map
            return

        self._handle_inline_start(tag, attr_map, epub_type)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in self.SKIP_CONTENT_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return

        if tag == "aside" and self._in_aside_note_id is not None:
            raw = clean_whitespace("".join(self._aside_buf))
            if raw:
                self.footnotes_by_id[self._in_aside_note_id] = raw
            self._in_aside_note_id = None
            self._aside_buf = []
            return

        if tag == "pre" and self._in_pre:
            code_raw = "".join(self._pre_buf).strip("\r\n")
            self._in_pre = False
            self._pre_buf = []
            if code_raw.strip():
                self.blocks.append({"type": "code", "html": code_raw, "id": ""})
            return

        if self._in_pre:
            return

        if self._in_table:
            if tag == "thead":
                self._in_thead = False
            elif tag in ("th", "td"):
                if self._cur_cell_buf is not None and self._cur_row_cells is not None:
                    cell_h = re.sub(r"[ \t]+", " ", "".join(self._cur_cell_buf)).strip()
                    cell_h = re.sub(r"^(?:<br>\s*)+|(?:\s*<br>)+$", "", cell_h).strip()
                    self._cur_row_cells.append(cell_h)
                self._cur_cell_buf = None
            elif tag == "tr":
                if self._cur_row_cells and any(strip_tags(c) for c in self._cur_row_cells):
                    self._table_rows.append({
                        "header": self._cur_row_is_header,
                        "cells": self._cur_row_cells,
                    })
                self._cur_row_cells = None
            elif tag == "table":
                if self._table_rows:
                    has_explicit_hdr = any(r["header"] for r in self._table_rows)
                    if not has_explicit_hdr and len(self._table_rows) >= 2:
                        r0_non_empty = [c for c in self._table_rows[0]["cells"] if strip_tags(c)]
                        if r0_non_empty and all(
                            re.fullmatch(r"(?:\[\[FOLIO:[^\]]+\]\]\s*)*<strong>[\s\S]+</strong>", c.strip())
                            for c in r0_non_empty
                        ):
                            self._table_rows[0]["header"] = True
                    for r in self._table_rows:
                        if r["header"]:
                            r["cells"] = [
                                re.sub(r"^((?:\[\[FOLIO:[^\]]+\]\]\s*)*)<strong>([\s\S]+)</strong>$", r"\1\2", c.strip())
                                for c in r["cells"]
                            ]
                    flat_html = " | ".join(c for r in self._table_rows for c in r["cells"] if c)
                    self.blocks.append({
                        "type": "table",
                        "rows": self._table_rows,
                        "html": flat_html,
                        "id": self._table_id,
                    })
                self._in_table = False
                self._table_rows = []
                self._inline_stack.clear()
            else:
                self._handle_inline_end(tag)
            return

        if tag == "figure" and self._in_figure:
            raw_cap = re.sub(r"\s+", " ", "".join(self._figure_cap_buf)).strip()
            if self._figure_img_src:
                plain_cap = strip_tags(re.sub(r"\[\[(?:FOLIO|NOTEREF):[^\]]+\]\]", "", raw_cap)) or self._figure_img_alt
                self.blocks.append({
                    "type": "figure",
                    "raw_src": self._figure_img_src,
                    "caption": plain_cap,
                    "html": raw_cap,
                    "id": self._figure_id,
                })
            self._in_figure = False
            self._figure_id = ""
            self._figure_img_src = ""
            self._figure_img_alt = ""
            self._figure_cap_buf = []
            self._inline_stack.clear()
            return

        if self._in_figure:
            self._handle_inline_end(tag)
            return

        if tag in ("ul", "ol") and self._list_stack:
            if self._current_tag == "li":
                self._flush_block()
            lst = self._list_stack.pop()
            if lst["items"]:
                self.blocks.append({
                    "type": lst["type"],
                    "items": lst["items"],
                    "html": " ".join(lst["items"]),
                    "id": "",
                })
            return

        if tag == "blockquote":
            self._flush_block()
            self._in_blockquote = max(0, self._in_blockquote - 1)
            return

        if tag in ("p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "div"):
            if self._current_tag == tag:
                self._flush_block()
            return

        self._handle_inline_end(tag)

    def handle_data(self, data):
        if self._skip_depth > 0 or not data:
            return
        self._push_buf(html.escape(data))


def parse_epub_toc_data(zf: zipfile.ZipFile, opf_dir: str, manifest: dict, opf_root: ET.Element) -> tuple:
    """Returns (toc_map, toc_entries) where:
    - toc_map: dict of normalized zip href -> primary whole-doc TOC label
    - toc_entries: ordered list of {"doc": path, "frag": frag, "label": label, "partLabel": str, "isPartContainer": bool}
    """
    toc_map = {}
    toc_entries = []

    # 1. Check EPUB2 NCX item first for full hierarchical <navPoint> tree (preserves Part -> Chapter nesting!)
    ncx_entries = []
    for item_id, info in manifest.items():
        if "ncx" in info.get("media_type", "").lower() or info["path"].lower().endswith(".ncx"):
            ncx_path = info["path"]
            try:
                ncx_root = ET.fromstring(zf.read(ncx_path))
                nav_map = None
                for el in ncx_root.iter():
                    if el.tag.endswith("navMap"):
                        nav_map = el
                        break

                def walk_navpoints(parent_el, current_part=""):
                    for np in list(parent_el):
                        if not np.tag.endswith("navPoint"):
                            continue
                        label = ""
                        src = ""
                        child_nps = [c for c in list(np) if c.tag.endswith("navPoint")]
                        for child in list(np):
                            if child.tag.endswith("navLabel"):
                                for t in child.iter():
                                    if t.tag.endswith("text") and t.text:
                                        label = clean_whitespace(t.text)
                                        break
                            elif child.tag.endswith("content"):
                                src = child.attrib.get("src", "")
                        is_part = bool(child_nps) and bool(re.match(r"^(part|book|unit)\b", label, re.I))
                        if src and label:
                            doc_part, frag = urldefrag(unquote(src))
                            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(ncx_path), doc_part))
                            ncx_entries.append({
                                "doc": resolved,
                                "frag": frag,
                                "label": label,
                                "partLabel": current_part,
                                "isPartContainer": is_part,
                            })
                        next_part = normalize_part_label(label) if is_part else current_part
                        # Only descend into child navPoints when parent is a Part/Book/Unit container
                        # (prevents splitting a chapter at its internal 1.1 / 1.2 subsection navPoints!)
                        if child_nps and is_part:
                            walk_navpoints(np, next_part)

                if nav_map is not None:
                    walk_navpoints(nav_map, "")
            except Exception:
                pass

    # 2. Check EPUB3 nav item (strictly isolate toc nav, skipping page-list / landmarks)
    nav_entries = []
    for item_id, info in manifest.items():
        props = info.get("properties", "")
        if "nav" in props.split():
            nav_path = info["path"]
            try:
                raw = zf.read(nav_path).decode("utf-8", errors="replace")
                toc_nav_m = re.search(
                    r'<nav\b[^>]*(?:epub:type=["\'][^"\']*\btoc\b|role=["\']doc-toc["\'])[^>]*>([\s\S]*?)</nav>',
                    raw,
                    re.I,
                )
                scan_region = toc_nav_m.group(1) if toc_nav_m else re.sub(
                    r'<nav\b[^>]*(?:page-list|pagelist)[^>]*>[\s\S]*?</nav>', '', raw, flags=re.I
                )
                for m in re.finditer(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', scan_region, re.I | re.S):
                    href_raw, label_html = m.group(1), m.group(2)
                    doc_part, frag = urldefrag(unquote(href_raw))
                    if not doc_part:
                        continue
                    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(nav_path), doc_part))
                    label = clean_whitespace(strip_tags(label_html))
                    if not label or re.fullmatch(r"\d+", label):
                        continue
                    nav_entries.append({
                        "doc": resolved,
                        "frag": frag,
                        "label": label,
                        "partLabel": "",
                        "isPartContainer": False,
                    })
                    # Prefer whole-document TOC link (no #fragment) over nested subsection anchor
                    if resolved not in toc_map or (not frag and toc_map.get(f"__frag__{resolved}")):
                        toc_map[resolved] = label
                        toc_map[f"__frag__{resolved}"] = bool(frag)
            except Exception:
                pass
    for k in [k for k in toc_map if k.startswith("__frag__")]:
        del toc_map[k]

    for e in ncx_entries:
        if e["doc"] not in toc_map and not e["isPartContainer"]:
            toc_map[e["doc"]] = e["label"]

    toc_entries = ncx_entries if ncx_entries else nav_entries
    return toc_map, toc_entries


def extract_epub_native(epub_path: str, out_dir: str = None) -> dict:
    book_id = os.path.basename(os.path.abspath(out_dir)) if out_dir else ""
    parent_dir = os.path.basename(os.path.dirname(os.path.abspath(out_dir))) if out_dir else ""
    figures_dir = os.path.join(out_dir, "figures") if out_dir else ""
    fig_url_prefix = f"/api/books/{book_id}/figures" if (parent_dir == "books" or book_id.startswith("book_")) else "figures"

    with zipfile.ZipFile(epub_path, "r") as zf:
        namelist_set = set(zf.namelist())
        namelist_lower = {n.lower(): n for n in zf.namelist()}
        container_xml = zf.read("META-INF/container.xml")
        c_root = ET.fromstring(container_xml)
        opf_path = ""
        for elem in c_root.iter():
            if elem.tag.endswith("rootfile") and elem.attrib.get("full-path"):
                opf_path = elem.attrib["full-path"]
                break
        if not opf_path:
            raise ValueError("No OPF rootfile in EPUB container.xml")

        opf_dir = posixpath.dirname(opf_path)
        opf_root = ET.fromstring(zf.read(opf_path))

        title = ""
        author = ""
        publisher = ""
        pub_date = ""

        for elem in opf_root.iter():
            tag_local = elem.tag.split("}")[-1].lower()
            txt = clean_whitespace(elem.text or "")
            if not txt:
                continue
            if tag_local == "title" and not title:
                title = txt
            elif tag_local == "creator" and not author:
                author = txt
            elif tag_local == "publisher" and not publisher:
                publisher = txt
            elif tag_local == "date" and not pub_date:
                pub_date = txt[:10]

        manifest = {}
        for elem in opf_root.iter():
            if elem.tag.endswith("item"):
                item_id = elem.attrib.get("id", "")
                href = unquote(elem.attrib.get("href", ""))
                media_type = elem.attrib.get("media-type", "")
                props = elem.attrib.get("properties", "")
                if item_id and href:
                    norm_path = posixpath.normpath(posixpath.join(opf_dir, href)) if opf_dir else posixpath.normpath(href)
                    manifest[item_id] = {
                        "path": norm_path,
                        "media_type": media_type,
                        "properties": props,
                    }

        spine_paths = []
        for elem in opf_root.iter():
            if elem.tag.endswith("itemref"):
                idref = elem.attrib.get("idref", "")
                if idref in manifest:
                    mt = manifest[idref]["media_type"].lower()
                    if "html" in mt or "xml" in mt:
                        spine_paths.append(manifest[idref]["path"])

        toc_map, toc_entries = parse_epub_toc_data(zf, opf_dir, manifest, opf_root)

        # First pass: parse all spine XHTML files & collect global footnotes
        parsed_docs = []
        global_notes = {}  # (doc_path, frag_id) -> html

        for sp_path in spine_paths:
            try:
                raw_bytes = zf.read(sp_path)
            except KeyError:
                continue
            raw_html = raw_bytes.decode("utf-8", errors="replace")
            parser = EpubXHTMLConverter()
            parser.feed(raw_html)
            parser._flush_block()

            for fid, fhtml in parser.footnotes_by_id.items():
                global_notes[(sp_path, fid)] = fhtml
            # Also capture any block with id that looks like a note if referenced
            for b in parser.blocks:
                b["doc_path"] = sp_path
                if b.get("id"):
                    global_notes.setdefault((sp_path, b["id"]), b["html"])

            parsed_docs.append({
                "path": sp_path,
                "toc_title": toc_map.get(sp_path, ""),
                "heading": parser.first_heading,
                "blocks": parser.blocks,
            })

        # Check if multiple TOC entries target distinct #fragment anchors inside the SAME spine file
        # (common in Calibre / pdftohtml EPUBs like index_split_000.html, index_split_001.html)
        spine_set = {d["path"] for d in parsed_docs}
        frags_per_doc = {}
        for e in toc_entries:
            if e["doc"] in spine_set and e.get("frag") and not e.get("isPartContainer"):
                frags_per_doc.setdefault(e["doc"], set()).add(e["frag"])
        has_multi_anchor_splits = any(len(fset) >= 2 for fset in frags_per_doc.values())

        raw_chapters = []
        parsed_backmatter_notes = {}  # ch_num_str -> [html, ...]

        if has_multi_anchor_splits:
            global_blocks = []
            anchor_to_gidx = {}
            doc_first_gidx = {}
            for doc in parsed_docs:
                dp = doc["path"]
                doc_first_gidx.setdefault(dp, len(global_blocks))
                for b in doc["blocks"]:
                    gidx = len(global_blocks)
                    global_blocks.append(b)
                    for bid in b.get("ids") or ([b["id"]] if b.get("id") else []):
                        if bid:
                            anchor_to_gidx.setdefault((dp, bid), gidx)

            resolved_cuts = []
            for e in toc_entries:
                dp = e["doc"]
                if dp not in spine_set:
                    continue
                frag = e.get("frag") or ""
                if frag and (dp, frag) in anchor_to_gidx:
                    gidx = anchor_to_gidx[(dp, frag)]
                elif not frag and dp in doc_first_gidx:
                    gidx = doc_first_gidx[dp]
                else:
                    continue
                resolved_cuts.append((gidx, e))

            # Sort by block index while keeping parent Part container before same-index child
            resolved_cuts.sort(key=lambda x: (x[0], 0 if x[1].get("isPartContainer") else 1))

            def clean_anchor_chapter_blocks(slice_blocks: list, ch_title_raw: str) -> list:
                # 1. Strip trailing publisher promo blocks ("What's next on your reading list?")
                trimmed = []
                for blk in slice_blocks:
                    pl = strip_tags(re.sub(r"\[\[FOLIO:[^\]]+\]\]", "", blk.get("html", "")))
                    if re.search(r"what[’']?s\s+next\s+on\s+your\s+reading\s+list", pl, re.I) or "links.penguinrandomhouse.com" in blk.get("html", ""):
                        # Drop preceding promo image too if empty-captioned
                        if trimmed and trimmed[-1].get("type") == "figure" and not trimmed[-1].get("caption"):
                            trimmed.pop()
                        break
                    trimmed.append(blk)

                # 2. Strip leading redundant chapter number ("1", "16") and split-line chapter title blocks
                pure_title = re.sub(r"^(chapter|part|appendix|section)\s+([0-9ivxlcdm]+|[a-z-]+)\s*[:.\-–—]+\s*", "", ch_title_raw, flags=re.I).strip()
                norm_title = re.sub(r"[^a-z0-9]+", "", pure_title.lower())
                norm_raw = re.sub(r"[^a-z0-9]+", "", ch_title_raw.lower())

                k = 0
                acc_norm = ""
                while k < min(len(trimmed), 7):
                    b_cur = trimmed[k]
                    if b_cur.get("type") not in ("p", "subhead", "subhead3"):
                        break
                    pl = strip_tags(re.sub(r"\[\[FOLIO:[^\]]+\]\]", "", b_cur.get("html", ""))).strip()
                    pl_norm = re.sub(r"[^a-z0-9]+", "", pl.lower())
                    if not pl_norm:
                        k += 1
                        continue
                    # Standalone chapter number or Roman numeral ("1", "14", "II")
                    if k == 0 and re.fullmatch(r"[0-9ivxlcdmIVXLCDM]{1,4}", pl):
                        k += 1
                        continue
                    # Exact or prefix match of chapter title split across 1-4 short lines
                    cand_acc = acc_norm + pl_norm
                    if len(pl) <= 92 and (
                        (norm_title and norm_title.startswith(cand_acc))
                        or (norm_raw and norm_raw.startswith(cand_acc))
                        or (pl_norm == "forewordtothevintagebooksedition" and norm_raw == "foreword")
                    ):
                        acc_norm = cand_acc
                        k += 1
                        if acc_norm in (norm_title, norm_raw):
                            break
                        continue
                    # Handle "Foreword to the Vintage Books Edition I first read..." combined opener paragraph
                    if k == 0 and norm_raw == "foreword" and pl.lower().startswith("foreword to the "):
                        b_cur = dict(b_cur)
                        b_cur["html"] = re.sub(r"^(\s*(?:\[\[FOLIO:[^\]]+\]\]\s*)*)Foreword to the [A-Z][a-zA-Z\s]+ Edition\s+", r"\1", b_cur["html"])
                        trimmed[k] = b_cur
                    break
                trimmed = trimmed[k:]

                # 3. Rejoin pdftohtml mid-sentence page-break splits (<p>... B.</p> + <p><a id="pN"/>Kubicka...</p>)
                merged_blocks = []
                for blk in trimmed:
                    # Extract native page number from <a id="p42"> anchors when present
                    p_ids = [m_p.group(1) for bid in (blk.get("ids") or []) for m_p in [re.fullmatch(r"p(\d+)", bid)] if m_p]
                    folio_prefix = f"[[FOLIO:{p_ids[0]}]]" if p_ids and "[[FOLIO:" not in blk.get("html", "") else ""
                    blk_copy = dict(blk)
                    if folio_prefix and blk_copy.get("type") in ("p", "blockquote", "subhead", "subhead3"):
                        blk_copy["html"] = folio_prefix + blk_copy.get("html", "")
                    elif folio_prefix and blk_copy.get("type") == "figure":
                        merged_blocks.append({"type": "folio_only", "html": folio_prefix, "id": "", "ids": []})

                    if (
                        merged_blocks
                        and merged_blocks[-1].get("type") == "p"
                        and blk_copy.get("type") == "p"
                    ):
                        prev_plain = strip_tags(re.sub(r"\[\[FOLIO:[^\]]+\]\]", "", merged_blocks[-1]["html"])).strip()
                        curr_plain = strip_tags(re.sub(r"\[\[FOLIO:[^\]]+\]\]", "", blk_copy["html"])).strip()
                        if prev_plain and curr_plain:
                            prev_unfinished = not re.search(r'[.!?”"\')\]—:?]$', prev_plain)
                            prev_abbrev = bool(re.search(r"\b([A-Z]|Mr|Mrs|Ms|Dr|Prof|vs|pp|vol|no)\.$", prev_plain))
                            curr_cont = curr_plain[0].islower() or (prev_abbrev and bool(re.match(r"^[A-Z0-9]", curr_plain)))
                            if (prev_unfinished and curr_plain[0].islower()) or (prev_abbrev and curr_cont):
                                merged_blocks[-1]["html"] = merged_blocks[-1]["html"].rstrip() + " " + blk_copy["html"].lstrip()
                                continue
                    merged_blocks.append(blk_copy)
                return merged_blocks

            for idx_c, (start_i, entry) in enumerate(resolved_cuts):
                # Find next cut with strictly larger start_i (or end of spine before Document Outline)
                end_i = len(global_blocks)
                for nxt_i, _ in resolved_cuts[idx_c + 1 :]:
                    if nxt_i > start_i:
                        end_i = nxt_i
                        break
                lbl = entry["label"]
                if entry.get("isPartContainer"):
                    continue
                if SKIP_TOC_PATTERNS.search(lbl):
                    continue
                if NOTES_TOC_PATTERNS.search(lbl):
                    # Parse back-matter chapter notes (e.g., "2 MANAGING THE BREAKFAST FACTORY" -> "1 I learned...")
                    cur_target_ch = ""
                    cur_notes_list = []
                    for nb in global_blocks[start_i:end_i]:
                        n_plain = strip_tags(re.sub(r"\[\[FOLIO:[^\]]+\]\]", "", nb.get("html", ""))).strip()
                        if not n_plain or re.match(r"^(notes|part\s+[ivxlcdm0-9]+|document\s+outline)$", n_plain, re.I):
                            continue
                        if re.search(r"what[’']?s\s+next\s+on\s+your\s+reading\s+list", n_plain, re.I):
                            break
                        m_ch_hdr = re.match(r"^(\d+)\s+[A-Z]{2,}", n_plain)
                        if m_ch_hdr:
                            cur_target_ch = f"Chapter {m_ch_hdr.group(1)}"
                            continue
                        m_note_start = re.match(r"^(\d+)\s+(.+)$", n_plain)
                        if m_note_start and cur_target_ch:
                            n_html_clean = re.sub(r"^(?:\[\[FOLIO:[^\]]+\]\]\s*)*\d+\s+", "", nb.get("html", "")).strip()
                            parsed_backmatter_notes.setdefault(cur_target_ch, []).append(n_html_clean)
                        elif cur_target_ch and parsed_backmatter_notes.get(cur_target_ch):
                            parsed_backmatter_notes[cur_target_ch][-1] += " " + re.sub(r"\[\[FOLIO:[^\]]+\]\]", "", nb.get("html", "")).strip()
                    continue

                cleaned_slice = clean_anchor_chapter_blocks(global_blocks[start_i:end_i], lbl)
                if not cleaned_slice:
                    continue
                raw_chapters.append({
                    "path": entry["doc"],
                    "title": lbl,
                    "partLabel": entry.get("partLabel", ""),
                    "blocks": cleaned_slice,
                })
        else:
            # Group spine items into logical chapters (handling standalone chapter/appendix opener pages!)
            pending_opener_title = ""
            pending_opener_blocks = []

            for doc in parsed_docs:
                toc_t = clean_whitespace(doc["toc_title"])
                head_t = clean_whitespace(doc["heading"])
                label = toc_t or head_t
                non_folio_blocks = [b for b in doc["blocks"] if b["type"] != "folio_only"]
                fig_or_tbl_cnt = sum(1 for b in non_folio_blocks if b["type"] in ("figure", "table"))
                word_cnt = sum(count_words(b.get("html", "")) for b in non_folio_blocks if b["type"] != "figure")

                # Standalone chapter/part/appendix opener page (0-25 words, no figures/tables, has heading)
                if word_cnt < 25 and fig_or_tbl_cnt == 0:
                    if label and not SKIP_TOC_PATTERNS.search(label) and not NOTES_TOC_PATTERNS.search(label):
                        pending_opener_title = label
                        pending_opener_blocks.extend([b for b in doc["blocks"] if b["type"] == "folio_only"])
                    continue

                if label and SKIP_TOC_PATTERNS.search(label) and word_cnt < 900 and not pending_opener_title:
                    continue
                if label and NOTES_TOC_PATTERNS.search(label) and not pending_opener_title:
                    continue

                effective_blocks = pending_opener_blocks + list(doc["blocks"])
                pending_opener_blocks = []

                if pending_opener_title:
                    chosen_title = pending_opener_title
                    pending_opener_title = ""
                    raw_chapters.append({
                        "path": doc["path"],
                        "title": chosen_title,
                        "partLabel": "",
                        "blocks": effective_blocks,
                    })
                    continue

                if not raw_chapters:
                    if word_cnt < 120 and not label:
                        continue
                    raw_chapters.append({
                        "path": doc["path"],
                        "title": label or "Chapter 1",
                        "partLabel": "",
                        "blocks": effective_blocks,
                    })
                else:
                    prev_title = raw_chapters[-1].get("title", "")
                    is_prev_appendix = bool(re.match(r"^appendix\b", prev_title, re.I))
                    is_new_major = bool(
                        re.match(r"^(chapter|part|appendix|preface|introduction|acknowledg|epilogue|glossary)\b", label or "", re.I)
                    )
                    # Merge continuation spine splits OR sub-sections inside an Appendix (like Appendix B reading categories!)
                    if (not toc_t and (word_cnt < 250 or not head_t)) or (
                        is_prev_appendix and not is_new_major and word_cnt < 1200
                    ):
                        if head_t and head_t.lower() not in prev_title.lower():
                            raw_chapters[-1]["blocks"].append({
                                "type": "subhead",
                                "html": html.escape(head_t),
                                "id": "",
                                "doc_path": doc["path"],
                            })
                        raw_chapters[-1]["blocks"].extend(effective_blocks)
                    else:
                        if word_cnt < 90 and SKIP_TOC_PATTERNS.search(label or ""):
                            continue
                        raw_chapters.append({
                            "path": doc["path"],
                            "title": label or f"Chapter {len(raw_chapters) + 1}",
                            "partLabel": "",
                            "blocks": effective_blocks,
                        })

        # Filter tiny non-chapter front-matter remnants (< 45 words) if real chapters exist
        substantial = [
            c
            for c in raw_chapters
            if sum(count_words(b["html"]) for b in c["blocks"]) >= 45
            or not SKIP_TOC_PATTERNS.search(c.get("title") or "")
        ]
        if substantial:
            raw_chapters = substantial

        # Format chapters with synthetic or native folios + linked endnotes
        chapters = []
        synthetic_page = 1
        words_on_page = 0

        for idx, ch in enumerate(raw_chapters):
            ch_num = idx + 1
            slug = f"chapter-{ch_num}"
            ch_notes = []
            paragraphs = []
            ch_start_page = synthetic_page

            def replace_noteref(match, doc_path=ch["path"]):
                href = match.group(1)
                anchor_text = strip_tags(match.group(2)) or str(len(ch_notes) + 1)
                target_doc, frag = urldefrag(unquote(href))
                resolved_doc = (
                    posixpath.normpath(posixpath.join(posixpath.dirname(doc_path), target_doc))
                    if target_doc
                    else doc_path
                )
                note_body = global_notes.get((resolved_doc, frag), "")
                if not note_body:
                    return f"<sup>{html.escape(anchor_text)}</sup>"
                note_num = len(ch_notes) + 1
                clean_note = re.sub(r"\[\[NOTEREF:[^\]]+\]\]", "", note_body)
                clean_note = re.sub(r"\[\[FOLIO:[^\]]+\]\]", "", clean_note).strip()
                ch_notes.append({
                    "num": note_num,
                    "html": clean_note,
                    "page": synthetic_page,
                })
                return (
                    f'<sup class="note-ref">'
                    f'<a href="#ch{ch_num}-note-{note_num}" id="ch{ch_num}-ref-{note_num}" '
                    f'data-note="{note_num}" aria-label="Note {note_num}">{note_num}</a></sup>'
                )

            for b_idx, b in enumerate(ch["blocks"]):
                b_html = b.get("html", "")

                # Check native folio markers
                native_folios = re.findall(r"\[\[FOLIO:([^\]]+)\]\]", b_html)
                if native_folios:
                    try:
                        synthetic_page = int(re.sub(r"\D", "", native_folios[0]) or synthetic_page)
                    except ValueError:
                        pass

                if b["type"] == "folio_only":
                    continue

                if b["type"] == "figure":
                    raw_src = (b.get("raw_src") or "").strip()
                    if not raw_src:
                        continue
                    src_url = ""
                    if raw_src.startswith(("http://", "https://")):
                        src_url = raw_src
                    elif figures_dir:
                        doc_base = posixpath.dirname(b.get("doc_path") or ch["path"])
                        clean_rel, _ = urldefrag(unquote(raw_src))
                        cand = posixpath.normpath(posixpath.join(doc_base, clean_rel)) if doc_base else posixpath.normpath(clean_rel)
                        zip_entry = cand if cand in namelist_set else namelist_lower.get(cand.lower(), "")
                        if zip_entry:
                            os.makedirs(figures_dir, exist_ok=True)
                            base_name = re.sub(r"[^a-zA-Z0-9_.-]", "_", posixpath.basename(zip_entry))
                            out_path_img = os.path.join(figures_dir, base_name)
                            if not os.path.exists(out_path_img):
                                with open(out_path_img, "wb") as img_f:
                                    img_f.write(zf.read(zip_entry))
                            src_url = f"{fig_url_prefix}/{base_name}"
                    if src_url:
                        cap_clean = clean_whitespace(b.get("caption") or "")
                        paragraphs.append({
                            "type": "figure",
                            "src": src_url,
                            "caption": cap_clean,
                            "html": html.escape(cap_clean),
                            "page": synthetic_page,
                        })
                    continue

                def replace_folio(fm):
                    return ""

                if b["type"] == "table":
                    cleaned_rows = []
                    for r in b.get("rows", []):
                        c_cells = []
                        for cell in r.get("cells", []):
                            ch_clean = re.sub(r"\[\[FOLIO:[^\]]+\]\]", "", cell)
                            ch_clean = re.sub(r"\[\[NOTEREF:([^:]+)::(.*?)\]\]", replace_noteref, ch_clean).strip()
                            c_cells.append(ch_clean)
                        cleaned_rows.append({"header": bool(r.get("header")), "cells": c_cells})
                    flat_plain = " | ".join(strip_tags(c) for r in cleaned_rows for c in r["cells"] if strip_tags(c))
                    words_on_page += count_words(flat_plain)
                    paragraphs.append({
                        "type": "table",
                        "rows": cleaned_rows,
                        "html": html.escape(flat_plain),
                        "page": synthetic_page,
                    })
                    continue

                if b["type"] in ("ul", "ol"):
                    cleaned_items = []
                    for it in b.get("items", []):
                        it_clean = re.sub(r"\[\[FOLIO:[^\]]+\]\]", "", it)
                        it_clean = re.sub(r"\[\[NOTEREF:([^:]+)::(.*?)\]\]", replace_noteref, it_clean).strip()
                        if strip_tags(it_clean):
                            cleaned_items.append(it_clean)
                    if cleaned_items:
                        flat_plain = " ".join(strip_tags(x) for x in cleaned_items)
                        words_on_page += count_words(flat_plain)
                        paragraphs.append({
                            "type": b["type"],
                            "items": cleaned_items,
                            "html": html.escape(flat_plain),
                            "page": synthetic_page,
                        })
                    continue

                if b["type"] == "code":
                    paragraphs.append({
                        "type": "code",
                        "html": b_html,
                        "page": synthetic_page,
                    })
                    continue

                if b["type"] in ("subhead", "subhead3"):
                    clean_sub = re.sub(r"\[\[FOLIO:[^\]]+\]\]", "", b_html).strip()
                    paragraphs.append({
                        "type": b["type"],
                        "html": clean_sub,
                        "page": synthetic_page,
                    })
                    continue

                b_html = re.sub(r"\[\[FOLIO:([^\]]+)\]\]", replace_folio, b_html)
                b_html = re.sub(r"\[\[NOTEREF:([^:]+)::(.*?)\]\]", replace_noteref, b_html)

                w_cnt = count_words(b_html)
                words_on_page += w_cnt
                if not native_folios and (b_idx == 0 or words_on_page >= 310):
                    if b_idx > 0:
                        synthetic_page += max(1, words_on_page // 310)
                        words_on_page = words_on_page % 310

                paragraphs.append({
                    "type": b["type"],
                    "html": b_html,
                })

            for idx_p, p_item in enumerate(paragraphs):
                if p_item.get("page"):
                    if idx_p == 0:
                        ch_start_page = p_item["page"]
                    ch_end_page = max(ch_start_page, p_item["page"])
            if not paragraphs:
                ch_end_page = max(ch_start_page, synthetic_page)
            synthetic_page = ch_end_page + 1
            words_on_page = 0

            raw_title = clean_whitespace(ch["title"])
            # Preserve explicit book labels (Preface, Chapter 0, Chapter 1, Appendix A, Acknowledgements, Epilogue)
            ch_label = chapter_word_label(ch_num)
            clean_title = raw_title
            m_head = re.match(
                r"^(chapter|part|appendix|section)\s+([0-9ivxlcdm]+|[a-z-]+)\s*[:.\-–—]+\s*(.+)$",
                raw_title,
                re.I,
            )
            m_front = re.match(
                r"^(preface|foreword|introduction|prologue|epilogue|afterword|conclusion|acknowledgements?|acknowledgments?|glossary)(?:\s*[:.\-–—]+\s*(.+))?$",
                raw_title,
                re.I,
            )
            if m_head:
                kind_w = m_head.group(1).title()
                id_w = m_head.group(2).upper() if kind_w == "Appendix" and len(m_head.group(2)) == 1 else m_head.group(2)
                ch_label = f"{kind_w} {id_w}"
                clean_title = m_head.group(3).strip()
            elif m_front:
                ch_label = m_front.group(1).title()
                clean_title = (m_front.group(2) or m_front.group(1).title()).strip()
            elif re.match(r"^one\s+more\s+thing\b", raw_title, re.I):
                ch_label = "Epilogue"
                clean_title = raw_title

            if not ch_notes and ch_label in parsed_backmatter_notes:
                for n_idx, n_body in enumerate(parsed_backmatter_notes[ch_label]):
                    ch_notes.append({
                        "num": n_idx + 1,
                        "html": n_body,
                        "page": ch_end_page,
                        "anchored": False,
                    })

            chapters.append({
                "slug": slug,
                "num": ch_num,
                "partLabel": ch.get("partLabel", ""),
                "chapterLabel": ch_label,
                "title": clean_title or ch_label,
                "shortTitle": make_short_title(clean_title, ch_label),
                "folioStart": ch_start_page,
                "folioEnd": ch_end_page,
                "wordCount": sum(count_words(p.get("html", "")) for p in paragraphs if p.get("type") != "figure"),
                "paragraphs": paragraphs,
                "endnotes": ch_notes,
            })

        if not chapters:
            raise ValueError("No readable chapters found in EPUB spine")

        if not title:
            title = os.path.splitext(os.path.basename(epub_path))[0].replace("_", " ").replace("-", " ").title()

        # Split title: subtitle if colon present
        subtitle = ""
        if ":" in title:
            parts = title.split(":", 1)
            title = parts[0].strip()
            subtitle = parts[1].strip()

        return {
            "sourceFormat": "epub",
            "title": title,
            "subtitle": subtitle,
            "author": author or "Unknown Author",
            "publisherMeta": (publisher or "DIGITAL EDITION").upper(),
            "pubDate": pub_date or "",
            "totalPages": max(1, synthetic_page - 1),
            "wordCount": sum(c["wordCount"] for c in chapters),
            "chapters": chapters,
        }


# ============================================================================
# PDF Extractor via PyMuPDF (fitz) — Main Content Isolation + Inline Figures
# ============================================================================

PDF_PRINT_HEADER_RE = re.compile(
    r"^(\d{1,2}/\d{1,2}/\d{2,4},?\s+\d{1,2}:\d{2}\s*(AM|PM)\b|https?://\S+\s+\d+\s*/\s*\d+$)",
    re.I,
)

PDF_SOCIAL_WIDGET_RE = re.compile(
    r"^(\d+(\s+\d+)*(\s*(Share|Likes?|Restacks?|Comments?))?|Share|Restack|Subscribe|Listen|Paid|Free)$",
    re.I,
)

PDF_DATE_BYLINE_RE = re.compile(
    r"^((?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*\s+\d{1,2},?\s+20\d{2})(?:\s*[∙·•|\-–—]\s*(?:PAID|FREE|SUBSCRIBER[S\s]*ONLY|\d+\s*MIN\s*READ))?$",
    re.I,
)

PDF_TAIL_CUTOFF_RE = re.compile(
    r"^("
    r"Recommend\s+.+\s+to\s+your\s+readers\b|"
    r"Discussion\s+about\s+this\s+post\b|"
    r"Comments\s+Restacks\b|"
    r"Write\s+a\s+comment\.{2,}|"
    r"\d+\s+Likes?\s*[∙·•]\s*\d+\s+Restacks?\b|"
    r"Leave\s+a\s+(?:comment|reply)\b|"
    r"Ready\s+for\s+more\?|"
    r"Substack\s+is\s+the\s+home\s+for\s+writing\b|"
    r"©\s*(?:19|20)\d{2}\b.*(?:Privacy|Terms|Collection\s+notice)"
    r")",
    re.I,
)

PDF_CAPTION_PREFIX_RE = re.compile(
    r"^(Source|Sources|Figure|Fig\.|Chart|Exhibit|Table|Note|Notes|Credit|Image)s?\s*[:\-–—]",
    re.I,
)


def _save_pdf_xref_image(doc, xref: int, figures_dir: str, out_stem: str) -> tuple:
    """Extracts an image xref from PyMuPDF doc into figures_dir, handling alpha smasks cleanly."""
    try:
        info = doc.extract_image(xref)
        if not info or not info.get("image"):
            return ("", 0, 0)
        w = int(info.get("width") or 0)
        h = int(info.get("height") or 0)
        smask = int(info.get("smask") or 0)
        os.makedirs(figures_dir, exist_ok=True)

        if smask > 0:
            pix0 = fitz.Pixmap(doc, xref)
            mask = fitz.Pixmap(doc, smask)
            if pix0.alpha:
                pix0 = fitz.Pixmap(pix0, 0)
            pix = fitz.Pixmap(pix0, mask)
            fname = f"{out_stem}.png"
            pix.save(os.path.join(figures_dir, fname))
            return (fname, pix.width, pix.height)

        ext = (info.get("ext") or "png").lower()
        if ext == "jpeg":
            ext = "jpg"
        if ext not in ("png", "jpg", "webp"):
            pix = fitz.Pixmap(doc, xref)
            if pix.n - pix.alpha > 3:
                pix = fitz.Pixmap(fitz.csRGB, pix)
            fname = f"{out_stem}.png"
            pix.save(os.path.join(figures_dir, fname))
            return (fname, pix.width, pix.height)

        fname = f"{out_stem}.{ext}"
        with open(os.path.join(figures_dir, fname), "wb") as f:
            f.write(info["image"])
        return (fname, w, h)
    except Exception:
        return ("", 0, 0)


def _find_link_for_span_bbox(span_bbox, page_links: list) -> str:
    sx0, sy0, sx1, sy1 = span_bbox
    scx = (sx0 + sx1) * 0.5
    scy = (sy0 + sy1) * 0.5
    for r, uri in page_links:
        if r.x0 - 2 <= scx <= r.x1 + 2 and r.y0 - 2 <= scy <= r.y1 + 2:
            return uri
    return ""


def extract_pdf_with_fitz(pdf_path: str, out_dir: str = None) -> dict:
    if fitz is None:
        raise RuntimeError("PyMuPDF (fitz) is required for PDF extraction.")

    doc = fitz.open(pdf_path)
    total_pages = len(doc)
    if total_pages == 0:
        raise ValueError("Uploaded PDF has 0 pages.")

    book_id = os.path.basename(os.path.abspath(out_dir)) if out_dir else ""
    parent_dir = os.path.basename(os.path.dirname(os.path.abspath(out_dir))) if out_dir else ""
    figures_dir = os.path.join(out_dir, "figures") if out_dir else ""
    fig_url_prefix = f"/api/books/{book_id}/figures" if (parent_dir == "books" or book_id.startswith("book_")) else "figures"

    meta = doc.metadata or {}
    raw_title = clean_whitespace(meta.get("title") or "")
    author = clean_whitespace(meta.get("author") or "")
    subtitle_detected = ""
    publisher_detected = ""
    detected_source_url = ""
    pub_date = ""
    cdate = meta.get("creationDate") or ""
    m_yr = re.search(r"(19|20)\d{2}", cdate)
    if m_yr:
        pub_date = m_yr.group(0)

    # Determine chapter ranges [(title, start_page_1based, end_page_1based, part_label)]
    toc = doc.get_toc() or []
    chapter_ranges = []

    if toc:
        valid_toc = [(t[0], clean_whitespace(t[1]), t[2]) for t in toc if 1 <= t[2] <= total_pages and clean_whitespace(t[1])]
        lvl1 = [t for t in valid_toc if t[0] == 1]
        lvl2 = [t for t in valid_toc if t[0] == 2]
        # Expand Part I/II/III/IV containers into their nested Chapter 1..N children so all chapters appear in left index!
        has_part_chapter_hierarchy = any(
            re.match(r"^(part|book|unit)\b", t[1], re.I) for t in lvl1
        ) and bool(lvl2)

        notes_start_page = total_pages + 1
        raw_stops = []  # [(title, pg, part_label, is_part_divider, is_skipped)]

        if has_part_chapter_hierarchy or len(lvl1) < 3:
            current_part = ""
            for idx_t, (lvl, t_clean, pg) in enumerate(valid_toc):
                if lvl > 2:
                    continue
                if NOTES_TOC_PATTERNS.search(t_clean):
                    notes_start_page = min(notes_start_page, pg)
                    continue
                if SKIP_TOC_PATTERNS.search(t_clean):
                    raw_stops.append((t_clean, pg, "", False, True))
                    continue
                has_lvl2_children = (
                    lvl == 1
                    and idx_t + 1 < len(valid_toc)
                    and valid_toc[idx_t + 1][0] == 2
                )
                if lvl == 1 and has_lvl2_children and re.match(r"^(part|book|unit)\b", t_clean, re.I):
                    current_part = normalize_part_label(t_clean)
                    raw_stops.append((t_clean, pg, current_part, True, False))
                elif lvl == 1:
                    current_part = ""
                    raw_stops.append((t_clean, pg, "", False, False))
                elif lvl == 2:
                    raw_stops.append((t_clean, pg, current_part, False, False))
        else:
            for lvl, t_clean, pg in lvl1:
                if NOTES_TOC_PATTERNS.search(t_clean):
                    notes_start_page = min(notes_start_page, pg)
                    continue
                if SKIP_TOC_PATTERNS.search(t_clean):
                    raw_stops.append((t_clean, pg, "", False, True))
                    continue
                raw_stops.append((t_clean, pg, "", False, False))

        dedup_stops = []
        for t_clean, pg, p_lbl, is_div, is_skip in raw_stops:
            if dedup_stops and dedup_stops[-1][1] == pg:
                if dedup_stops[-1][4] and not is_skip:
                    dedup_stops[-1] = (t_clean, pg, p_lbl, is_div, False)
                elif dedup_stops[-1][3] and not is_div and not is_skip:
                    # Child chapter starts on exact same page as Part divider -> keep child chapter with partLabel!
                    dedup_stops[-1] = (t_clean, pg, p_lbl or dedup_stops[-1][2], False, False)
                elif not is_div and not is_skip and not dedup_stops[-1][4]:
                    dedup_stops[-1] = (f"{dedup_stops[-1][0]} — {t_clean}", pg, dedup_stops[-1][2], False, False)
            else:
                dedup_stops.append((t_clean, pg, p_lbl, is_div, is_skip))

        for i, (t_clean, start_pg, p_lbl, is_div, is_skip) in enumerate(dedup_stops):
            if is_div or is_skip or start_pg >= notes_start_page:
                continue
            next_pg = dedup_stops[i + 1][1] - 1 if i + 1 < len(dedup_stops) else min(total_pages, notes_start_page - 1)
            end_pg = max(start_pg, min(next_pg, notes_start_page - 1))
            chapter_ranges.append((t_clean, start_pg, end_pg, p_lbl))

    # Fallback 2: Scan pages for prominent "Chapter X" headings
    if not chapter_ranges:
        detected = []
        heading_re = re.compile(
            r"^(chapter|part|section|lecture|essay)\s+([0-9ivxlcdm]+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\b[:.\-–—\s]*(.*)$",
            re.I,
        )
        for pno in range(total_pages):
            page = doc[pno]
            first_lines = [clean_whitespace(ln) for ln in page.get_text("text").splitlines()[:6] if clean_whitespace(ln)]
            for idx_ln, ln in enumerate(first_lines[:3]):
                m = heading_re.match(ln)
                if m:
                    ch_head = f"{m.group(1).title()} {m.group(2)}"
                    rest = clean_whitespace(m.group(3))
                    if not rest and idx_ln + 1 < len(first_lines) and len(first_lines[idx_ln + 1]) < 90:
                        rest = first_lines[idx_ln + 1]
                    full_t = f"{ch_head}: {rest}" if rest else ch_head
                    if not detected or pno + 1 > detected[-1][1]:
                        detected.append((full_t, pno + 1))
                    break

        if len(detected) >= 2:
            for i, (t_clean, start_pg) in enumerate(detected):
                end_pg = detected[i + 1][1] - 1 if i + 1 < len(detected) else total_pages
                chapter_ranges.append((t_clean, start_pg, max(start_pg, end_pg), ""))

    # Fallback 3: Chunk by ~14 pages (or single chapter if <= 18 pages)
    if not chapter_ranges:
        if total_pages <= 18:
            chapter_ranges = [(raw_title or "Complete Text", 1, total_pages, "")]
        else:
            chunk = 14
            part_num = 1
            for start_pg in range(1, total_pages + 1, chunk):
                end_pg = min(total_pages, start_pg + chunk - 1)
                chapter_ranges.append((f"Part {part_num}", start_pg, end_pg, ""))
                part_num += 1

            if not raw_title:
                # Re-check with proper span concatenation
                pass

    # Detect page 1 title size cleanly with joined spans
    if not meta.get("title"):
        try:
            p0 = doc[0].get_text("dict")
            best = ("", 0.0)
            for b in p0.get("blocks", []):
                if b.get("type") != 0 or b["bbox"][1] < 32:
                    continue
                t = clean_whitespace(" ".join("".join(sp.get("text", "") for sp in ln.get("spans", [])) for ln in b.get("lines", [])))
                sz = max((sp.get("size", 0.0) for ln in b.get("lines", []) for sp in ln.get("spans", [])), default=0.0)
                if 2 <= len(t) <= 140 and sz > best[1]:
                    best = (t, sz)
            if best[0]:
                raw_title = best[0]
                if len(chapter_ranges) == 1:
                    chapter_ranges[0] = (raw_title, chapter_ranges[0][1], chapter_ranges[0][2], chapter_ranges[0][3])
        except Exception:
            pass

    chapters = []
    hit_article_end = False
    max_content_page = 1

    for idx, (ch_raw_title, start_pg, end_pg, part_lbl) in enumerate(chapter_ranges):
        if hit_article_end:
            break
        paragraphs = []
        ch_notes = []
        carry_para = None  # {"type": "p"|"blockquote", "html": str, "page": int, "by1": float, "pg": int}
        ch_last_page = start_pg

        for pg_1 in range(start_pg, end_pg + 1):
            if hit_article_end:
                break
            page = doc[pg_1 - 1]
            rect = page.rect
            page_h = rect.height or 792.0
            page_w = rect.width or 612.0
            pdict = page.get_text("dict")
            raw_blocks = [b for b in pdict.get("blocks", []) if b.get("type") == 0]

            # Collect clickable external links on this page
            page_links = []
            for lnk in page.get_links() or []:
                uri = (lnk.get("uri") or "").strip()
                from_rect = lnk.get("from")
                if uri.startswith(("http://", "https://")) and from_rect is not None:
                    if "substack.com/@" in uri or "substackcdn.com/image/" in uri:
                        continue
                    page_links.append((from_rect, uri))

            # Harvest sourceUrl from Print-to-PDF running footers before filtering margin chrome
            for b in raw_blocks:
                bx0, by0, bx1, by1 = b["bbox"]
                if by0 > page_h * 0.93 or by1 > page_h * 0.948:
                    ftxt = clean_whitespace(
                        " ".join("".join(sp.get("text", "") for sp in ln.get("spans", [])) for ln in b.get("lines", []))
                    )
                    if not detected_source_url:
                        m_url = re.search(r"https?://[^\s<>\"']+", ftxt)
                        if m_url:
                            candidate = m_url.group(0).rstrip(".,;)")
                            detected_source_url = candidate
                            try:
                                host = re.sub(r"^www\.", "", candidate.split("/")[2]).lower()
                                if "semianalysis" in host:
                                    publisher_detected = "SEMIANALYSIS"
                                elif not publisher_detected:
                                    publisher_detected = host.split(".")[0].upper()
                            except Exception:
                                pass

            # Filter out top/bottom running headers & footers, then sort visually by (y0, x0)
            blocks = []
            for b in raw_blocks:
                bx0, by0, bx1, by1 = b["bbox"]
                if by0 < page_h * 0.048 or by0 > page_h * 0.935 or by1 > page_h * 0.952:
                    continue
                blocks.append(b)
            blocks.sort(key=lambda b: (round(b["bbox"][1], 1), round(b["bbox"][0], 1)))

            # Estimate typical left margin, median font size, and line height on this page
            x0_samples = []
            size_samples = []
            lh_samples = []
            for b in blocks:
                for ln in b.get("lines", []):
                    x0_samples.append(ln["bbox"][0])
                    lh = ln["bbox"][3] - ln["bbox"][1]
                    if 8 <= lh <= 34:
                        lh_samples.append(lh)
                    for sp in ln.get("spans", []):
                        if sp.get("text", "").strip():
                            size_samples.append(sp.get("size", 11.0))

            base_x0 = min(x0_samples) if x0_samples else page_w * 0.075
            median_size = sorted(size_samples)[len(size_samples) // 2] if size_samples else 11.5
            median_lh = sorted(lh_samples)[len(lh_samples) // 2] if lh_samples else 18.0

            # Collect valid inline figures on this page (excluding small icons/avatars)
            page_figures = []
            if figures_dir:
                seen_fig_keys = set()
                fig_seq = 0
                for im in page.get_image_info(xrefs=True) or []:
                    xref = int(im.get("xref") or 0)
                    bx = im.get("bbox") or (0, 0, 0, 0)
                    bw = bx[2] - bx[0]
                    bh = bx[3] - bx[1]
                    iw = int(im.get("width") or 0)
                    ih = int(im.get("height") or 0)
                    if xref <= 0 or bw < 150 or bh < 65 or iw < 260 or ih < 110:
                        continue
                    if bx[1] < page_h * 0.04 or bx[1] > page_h * 0.93:
                        continue
                    dedup_key = (xref, int(round(bx[1] / 8.0)))
                    if dedup_key in seen_fig_keys:
                        continue
                    seen_fig_keys.add(dedup_key)
                    fig_seq += 1
                    page_figures.append({
                        "kind": "figure",
                        "y0": bx[1],
                        "x0": bx[0],
                        "y1": bx[3],
                        "x1": bx[2],
                        "xref": xref,
                        "seq": fig_seq,
                    })
                page_figures.sort(key=lambda f: (round(f["y0"], 1), round(f["x0"], 1)))

            # Build unified visual-order stream of text blocks + figures on this page
            parsed_text_items = []
            prose_started_on_page1 = len(paragraphs) > 0 or carry_para is not None
            for b in blocks:
                bx0, by0, bx1, by1 = b["bbox"]
                raw_block_txt = clean_whitespace(
                    " ".join("".join(sp.get("text", "") for sp in ln.get("spans", [])) for ln in b.get("lines", []))
                )
                if not raw_block_txt:
                    continue
                if PDF_PRINT_HEADER_RE.search(raw_block_txt):
                    continue
                if re.fullmatch(r"[0-9ivxlcdmIVXLCDM]+", raw_block_txt):
                    continue

                # Check end-of-article cutoff (Substack comments, recommendations, legal footer)
                if PDF_TAIL_CUTOFF_RE.search(raw_block_txt) and (pg_1 >= 2 or prose_started_on_page1):
                    hit_article_end = True
                    # Discard any figures situated at or below the cutoff y0 on this page
                    page_figures = [fg for fg in page_figures if fg["y1"] <= by0]
                    break

                # Opening page masthead & social bar cleanup before first prose paragraph
                if pg_1 == start_pg and not prose_started_on_page1 and by0 < page_h * 0.36:
                    max_sz_top = max(
                        (sp.get("size", median_size) for ln in b.get("lines", []) for sp in ln.get("spans", [])),
                        default=median_size,
                    )
                    # Skip main article title block on page 1
                    if max_sz_top >= median_size * 1.45 or (
                        raw_title and raw_block_txt.lower().startswith(raw_title.lower()[:24])
                    ):
                        continue
                    # Capture deck / subtitle directly below title
                    if (
                        not subtitle_detected
                        and by0 < page_h * 0.24
                        and len(raw_block_txt) <= 180
                        and not raw_block_txt.endswith(".")
                        and not PDF_DATE_BYLINE_RE.match(raw_block_txt)
                        and not PDF_SOCIAL_WIDGET_RE.match(raw_block_txt)
                        and not re.fullmatch(r"[A-Z][A-Z\s,.'&\-]+", raw_block_txt)
                    ):
                        subtitle_detected = raw_block_txt
                        continue
                    # Capture all-caps author byline
                    if (
                        re.fullmatch(r"[A-Z][A-Z\s,.'&\-]{5,95}", raw_block_txt)
                        and not PDF_DATE_BYLINE_RE.match(raw_block_txt)
                        and not PDF_SOCIAL_WIDGET_RE.match(raw_block_txt)
                    ):
                        if not author or author == "Uploaded Edition":
                            author = re.sub(r",\s*,+", ",", raw_block_txt.title().replace(" And ", " & "))
                        continue
                    # Capture date / PAID badge line
                    m_dt = PDF_DATE_BYLINE_RE.match(raw_block_txt)
                    if m_dt:
                        pub_date = m_dt.group(1).upper()
                        continue
                    # Skip social like/comment/share counters
                    if PDF_SOCIAL_WIDGET_RE.match(raw_block_txt):
                        continue

                if PDF_SOCIAL_WIDGET_RE.match(raw_block_txt) and len(raw_block_txt) <= 24:
                    continue

                # Format spans + inline hyperlinks
                line_htmls = []
                max_span_size = 0.0
                min_span_size = 999.0
                all_nonempty_bold = True
                has_nonempty_span = False
                raw_spans_for_sc = []
                first_line_x0 = b["lines"][0]["bbox"][0] if b.get("lines") else bx0

                for ln in b.get("lines", []):
                    sp_parts = []
                    cur_link_uri = ""
                    link_buf = []
                    sc_line_parts = []

                    def flush_link():
                        nonlocal cur_link_uri, link_buf
                        if not link_buf:
                            return
                        inner_h = "".join(link_buf)
                        if cur_link_uri:
                            safe_u = html.escape(cur_link_uri, quote=True)
                            sp_parts.append(
                                f'<a href="{safe_u}" target="_blank" rel="noopener noreferrer" class="prose-link">{inner_h}</a>'
                            )
                        else:
                            sp_parts.append(inner_h)
                        cur_link_uri = ""
                        link_buf = []

                    for sp in ln.get("spans", []):
                        txt = sp.get("text", "")
                        if not txt:
                            continue
                        sz = sp.get("size", median_size)
                        if txt.strip():
                            has_nonempty_span = True
                            max_span_size = max(max_span_size, sz)
                            min_span_size = min(min_span_size, sz)
                        flags = sp.get("flags", 0)
                        font_lower = (sp.get("font") or "").lower()
                        escaped = html.escape(txt)

                        is_italic = bool(flags & 2) or "italic" in font_lower or "oblique" in font_lower
                        is_bold = bool(flags & 16) or "bold" in font_lower
                        if txt.strip() and not is_bold:
                            all_nonempty_bold = False
                        sc_line_parts.append((txt, sz))

                        if is_bold and is_italic:
                            escaped = f"<strong><em>{escaped}</em></strong>"
                        elif is_italic:
                            escaped = f"<em>{escaped}</em>"
                        elif is_bold and sz <= median_size * 1.15:
                            escaped = f"<strong>{escaped}</strong>"

                        span_uri = _find_link_for_span_bbox(sp.get("bbox", b["bbox"]), page_links) if txt.strip() else cur_link_uri
                        if span_uri != cur_link_uri:
                            flush_link()
                            cur_link_uri = span_uri
                        link_buf.append(escaped)

                    flush_link()
                    if sc_line_parts:
                        raw_spans_for_sc.append(sc_line_parts)
                    ln_joined = "".join(sp_parts).strip()
                    if ln_joined:
                        line_htmls.append(ln_joined)

                if not line_htmls:
                    continue

                merged = line_htmls[0]
                for nxt in line_htmls[1:]:
                    if merged.endswith("-") and nxt and nxt[0].islower():
                        merged = merged[:-1] + nxt
                    else:
                        merged = merged + " " + nxt
                merged = clean_ebook_page_placeholders(re.sub(r"\s+", " ", merged).strip())
                plain_merged = strip_tags(merged)
                if not plain_merged:
                    continue

                smallcaps_title = ""
                if has_nonempty_span and all_nonempty_bold and min_span_size < max_span_size * 0.82:
                    sc_lines = []
                    for sc_ln in raw_spans_for_sc:
                        sc_lines.append(
                            "".join(
                                (t.lower() if sz < max_span_size * 0.82 else t)
                                for t, sz in sc_ln
                            ).strip()
                        )
                    smallcaps_title = clean_whitespace(" ".join(sc_lines))

                prose_started_on_page1 = True
                parsed_text_items.append({
                    "kind": "text",
                    "y0": by0,
                    "x0": bx0,
                    "y1": by1,
                    "x1": bx1,
                    "first_line_x0": first_line_x0,
                    "all_bold": bool(has_nonempty_span and all_nonempty_bold),
                    "smallcaps_title": smallcaps_title,
                    "html": merged,
                    "plain": plain_merged,
                    "max_size": max_span_size,
                })

            # Attach figure captions directly below each figure before merging
            consumed_text_indices = set()
            materialized_figures = []
            for fg in page_figures:
                fname, fw, fh = _save_pdf_xref_image(
                    doc, fg["xref"], figures_dir, f"fig_p{pg_1}_{fg['seq']}"
                )
                if not fname:
                    continue
                caption_txt = ""
                for t_idx, ti in enumerate(parsed_text_items):
                    if t_idx in consumed_text_indices or ti.get("all_bold"):
                        continue
                    gap = ti["y0"] - fg["y1"]
                    if -4 <= gap <= 28 and len(ti["plain"]) <= 185:
                        if ti["x0"] > base_x0 + 22 or PDF_CAPTION_PREFIX_RE.match(ti["plain"]):
                            caption_txt = ti["plain"]
                            consumed_text_indices.add(t_idx)
                            break
                materialized_figures.append({
                    "kind": "figure",
                    "y0": fg["y0"],
                    "x0": fg["x0"],
                    "y1": fg["y1"],
                    "src": f"{fig_url_prefix}/{fname}",
                    "caption": caption_txt,
                    "width": fw,
                    "height": fh,
                    "page": pg_1,
                })

            remaining_texts = [
                ti for idx_t, ti in enumerate(parsed_text_items) if idx_t not in consumed_text_indices
            ]
            combined_stream = sorted(
                remaining_texts + materialized_figures,
                key=lambda item: (round(item["y0"], 1), round(item["x0"], 1)),
            )

            # If a previous page ended mid-sentence AND this page starts with a top floating figure
            # followed immediately by the lowercase sentence continuation, let the sentence finish first!
            if (
                carry_para
                and len(combined_stream) >= 2
                and combined_stream[0]["kind"] == "figure"
                and combined_stream[1]["kind"] == "text"
                and not re.search(r'[.!?”"\')\]—:]$', strip_tags(carry_para["html"]))
                and combined_stream[1]["plain"][0].islower()
            ):
                combined_stream[0], combined_stream[1] = combined_stream[1], combined_stream[0]

            if combined_stream:
                ch_last_page = max(ch_last_page, pg_1)
                max_content_page = max(max_content_page, pg_1)

            folio_inserted_for_page = False

            for item in combined_stream:
                if item["kind"] == "figure":
                    if carry_para:
                        paragraphs.append({
                            "type": carry_para["type"],
                            "html": carry_para["html"],
                            "page": carry_para["page"],
                        })
                        carry_para = None
                    paragraphs.append({
                        "type": "figure",
                        "src": item["src"],
                        "caption": item["caption"],
                        "width": item["width"],
                        "height": item["height"],
                        "html": html.escape(item["caption"] or ""),
                        "page": pg_1,
                    })
                    continue

                plain_merged = item["plain"]
                merged = item["html"]
                max_span_size = item["max_size"]
                bx0, by0, by1 = item["x0"], item["y0"], item["y1"]
                bx1 = item.get("x1", bx0)
                first_line_x0 = item.get("first_line_x0", bx0)
                is_first_line_indented = (first_line_x0 - base_x0) >= 10.0

                is_centered_bold_subhead = (
                    bool(item.get("all_bold"))
                    and len(plain_merged) < 130
                    and bx0 > base_x0 + 3.0
                    and abs(((bx0 + bx1) * 0.5) - (page_w * 0.5)) <= page_w * 0.16
                    and (
                        not plain_merged.endswith(".")
                        or plain_merged.endswith(("...", "…"))
                        or bool(re.fullmatch(r"\d{1,3}\.", plain_merged))
                    )
                )
                is_subhead = is_centered_bold_subhead or (
                    max_span_size >= median_size * 1.13
                    and len(plain_merged) < 130
                    and not plain_merged.endswith(".")
                )
                is_italic_subhead = (
                    not is_subhead
                    and bool(re.fullmatch(r"<em>[^<]+</em>", merged))
                    and is_standalone_italic_heading(plain_merged)
                )
                is_bullet = bool(re.match(r"^[-•▪◦]\s+", plain_merged))
                is_blockquote = (
                    not is_subhead
                    and not is_italic_subhead
                    and not is_bullet
                    and (bx0 > base_x0 + 20)
                    and (median_size - max_span_size >= -0.5)
                )

                folio_tag = ""
                folio_inserted_for_page = True

                if is_subhead or is_italic_subhead:
                    if carry_para:
                        paragraphs.append({
                            "type": carry_para["type"],
                            "html": carry_para["html"],
                            "page": carry_para["page"],
                        })
                        carry_para = None
                    sub_display = item.get("smallcaps_title") or plain_merged
                    if (
                        not is_italic_subhead
                        and paragraphs
                        and paragraphs[-1].get("type") == "subhead"
                        and paragraphs[-1].get("page") == pg_1
                        and "_by1" in paragraphs[-1]
                        and -4.0 <= (by0 - paragraphs[-1]["_by1"]) <= 28.0
                        and not re.fullmatch(r"\d{1,3}\.?", strip_tags(paragraphs[-1]["html"]))
                    ):
                        paragraphs[-1]["html"] = paragraphs[-1]["html"] + " " + html.escape(sub_display)
                        paragraphs[-1]["_by1"] = by1
                    else:
                        paragraphs.append({
                            "type": "subhead3" if is_italic_subhead else "subhead",
                            "html": html.escape(sub_display),
                            "page": pg_1,
                            "_by1": by1,
                        })
                    continue

                if is_bullet and re.match(r"^[•▪◦]\s+", plain_merged):
                    if carry_para:
                        paragraphs.append({
                            "type": carry_para["type"],
                            "html": carry_para["html"],
                            "page": carry_para["page"],
                        })
                        carry_para = None
                    bullet_parts = [
                        clean_whitespace(part)
                        for part in re.split(r"(?:^|\s+)[•▪◦]\s+", merged)
                        if strip_tags(part)
                    ]
                    if bullet_parts:
                        if paragraphs and paragraphs[-1].get("type") == "ul":
                            paragraphs[-1]["items"].extend(bullet_parts)
                            paragraphs[-1]["html"] = " ".join(paragraphs[-1]["items"])
                        else:
                            paragraphs.append({
                                "type": "ul",
                                "items": bullet_parts,
                                "html": " ".join(bullet_parts),
                                "page": pg_1,
                            })
                        continue

                b_type = "blockquote" if is_blockquote else "p"

                # Merge soft-wrapped lines within the same paragraph on the same page,
                # OR across page boundaries when the previous page ended mid-sentence!
                same_page_soft_wrap = (
                    carry_para is not None
                    and carry_para["pg"] == pg_1
                    and carry_para["type"] == b_type
                    and not is_bullet
                    and not is_first_line_indented
                    and 0 <= (by0 - carry_para["by1"]) <= max(11.5, median_lh * 0.55)
                )
                cross_page_continuation = (
                    carry_para is not None
                    and carry_para["pg"] != pg_1
                    and carry_para["type"] == b_type
                    and not is_bullet
                    and not re.search(r'[.!?”"\')\]—:?]$', strip_tags(carry_para["html"]))
                    and (plain_merged[0].islower() or not is_first_line_indented)
                )

                if same_page_soft_wrap or cross_page_continuation:
                    joiner = "" if carry_para["html"].endswith("-") and plain_merged[0].islower() else " "
                    if joiner == "":
                        carry_para["html"] = carry_para["html"][:-1] + folio_tag + merged
                    else:
                        carry_para["html"] = carry_para["html"] + " " + folio_tag + merged
                    carry_para["by1"] = by1
                    carry_para["pg"] = pg_1
                else:
                    if carry_para:
                        paragraphs.append({
                            "type": carry_para["type"],
                            "html": carry_para["html"],
                            "page": carry_para["page"],
                        })
                    carry_para = {
                        "type": b_type,
                        "html": folio_tag + merged,
                        "page": pg_1,
                        "by1": by1,
                        "pg": pg_1,
                    }

        if carry_para:
            paragraphs.append({
                "type": carry_para["type"],
                "html": carry_para["html"],
                "page": carry_para["page"],
            })

        for p_blk in paragraphs:
            p_blk.pop("_by1", None)

        has_figs = any(p.get("type") == "figure" for p in paragraphs)
        word_cnt = sum(
            count_words(" ".join(p.get("items", [])) if p.get("type") in ("ul", "ol") and p.get("items") else p.get("html", ""))
            for p in paragraphs
            if p.get("type") != "figure"
        )
        if word_cnt < 25 and not has_figs and len(chapter_ranges) > 1:
            continue

        ch_num = len(chapters) + 1
        ch_label = chapter_word_label(ch_num)
        clean_title = ch_raw_title
        m_head = re.match(
            r"^(chapter|part|appendix|section)\s+([0-9ivxlcdm]+|[a-z-]+)\s*[:.\-–—]+\s*(.+)$",
            ch_raw_title,
            re.I,
        )
        m_num_head = re.match(
            r"^(\d{1,3})\s*[:.\-–—]+\s*(.+)$",
            ch_raw_title,
        )
        m_front = re.match(
            r"^(preface|foreword|introduction|prologue|epilogue|afterword|conclusion|acknowledgements?|acknowledgments?|glossary|photo\s+inserts?)(?:\s*[:.\-–—]+\s*(.+))?$",
            ch_raw_title,
            re.I,
        )
        if m_head:
            ch_label = f"{m_head.group(1).title()} {m_head.group(2)}"
            clean_title = m_head.group(3).strip()
        elif m_num_head:
            ch_label = chapter_word_label(int(m_num_head.group(1)))
            clean_title = m_num_head.group(2).strip()
        elif m_front:
            ch_label = m_front.group(1).title()
            clean_title = (m_front.group(2) or m_front.group(1).title()).strip()
        elif re.match(r"^one\s+more\s+thing\b", ch_raw_title, re.I):
            ch_label = "Epilogue"
            clean_title = ch_raw_title

        # Strip redundant leading chapter number ("1.", "Chapter 1") & split-line chapter title subheads
        while paragraphs and paragraphs[0].get("type") == "subhead":
            first_pl = strip_tags(paragraphs[0].get("html", "")).strip()
            if re.fullmatch(r"(?:chapter\s+)?(\d{1,3}|[ivxlcdm]+)\.?", first_pl, re.I):
                paragraphs.pop(0)
            else:
                break

        norm_ct = re.sub(r"[^a-z0-9]+", "", clean_title.lower())
        drop_k = 0
        acc_ct = ""
        while drop_k < min(len(paragraphs), 5) and paragraphs[drop_k].get("type") == "subhead":
            pl_s = re.sub(r"[^a-z0-9]+", "", strip_tags(paragraphs[drop_k].get("html", "")).lower())
            if norm_ct and pl_s and norm_ct.startswith(acc_ct + pl_s):
                acc_ct += pl_s
                drop_k += 1
                if acc_ct == norm_ct:
                    break
            else:
                break
        if drop_k > 0:
            paragraphs = paragraphs[drop_k:]
            word_cnt = sum(
                count_words(" ".join(p.get("items", [])) if p.get("type") in ("ul", "ol") and p.get("items") else p.get("html", ""))
                for p in paragraphs
                if p.get("type") != "figure"
            )

        chapters.append({
            "slug": f"chapter-{ch_num}",
            "num": ch_num,
            "partLabel": part_lbl,
            "chapterLabel": ch_label,
            "title": clean_title or ch_label,
            "shortTitle": make_short_title(clean_title, ch_label),
            "folioStart": start_pg,
            "folioEnd": ch_last_page,
            "wordCount": word_cnt,
            "paragraphs": paragraphs,
            "endnotes": ch_notes,
        })

    if not raw_title:
        raw_title = os.path.splitext(os.path.basename(pdf_path))[0].replace("_", " ").replace("-", " ").title()

    subtitle = subtitle_detected
    if ":" in raw_title:
        parts = raw_title.split(":", 1)
        raw_title = parts[0].strip()
        if not subtitle:
            subtitle = parts[1].strip()
        else:
            raw_title = f"{parts[0].strip()}: {parts[1].strip()}"

    doc.close()
    return {
        "sourceFormat": "pdf",
        "sourceUrl": detected_source_url,
        "title": raw_title,
        "subtitle": subtitle,
        "author": author or "Uploaded Edition",
        "publisherMeta": publisher_detected or "PDF DIGITAL EDITION",
        "pubDate": pub_date,
        "totalPages": max_content_page if hit_article_end else total_pages,
        "wordCount": sum(c["wordCount"] for c in chapters),
        "chapters": chapters,
    }


# ============================================================================
# Readability-Grade Main Content Extractor for Web / Blog / Essay Links
# ============================================================================

VOID_HTML_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}

DROP_SUBTREE_TAGS = {
    "script", "style", "noscript", "svg", "iframe", "canvas", "form",
    "button", "input", "select", "textarea", "nav", "footer", "aside",
    "dialog", "menu",
}

NOISE_ATTR_RE = re.compile(
    r"(^|[\s_-])("
    r"comment|comments|commentlist|comment-list|respond|reply|replies|disqus|utterances|giscus|pingback|trackback|"
    r"sidebar|widget|widgets|blogroll|related|recommended|popular|trending|more-posts|"
    r"share|sharing|sharedaddy|social|robots-nocontent|snap_nopreview|"
    r"navbar|menubar|breadcrumbs|breadcrumb|pagination|pager|post-navigation|nav-links|navigation|"
    r"site-header|site-footer|masthead|headerimg|subfooter|colophon|"
    r"postmetadata|entry-meta|post-meta|entry-footer|post-footer|cat-links|tags-links|taxonomy|"
    r"newsletter|subscribe|paywall|promo|advert|ad-slot|sponsor|cookie|popup|modal|author-bio"
    r")($|[\s_-])",
    re.I,
)

BOILERPLATE_PARA_RE = re.compile(
    r"^(this entry was posted\b|posted in\b.*leave a comment|you can follow any responses to this entry|"
    r"leave a reply|comments are closed|subscribe to our newsletter|share this:)",
    re.I,
)


class DomNode:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag: str, attrs: dict, parent=None):
        self.tag = tag
        self.attrs = attrs
        self.children = []  # DomNode | str
        self.parent = parent

    def attr_tokens(self) -> str:
        return " ".join(
            filter(
                None,
                [
                    self.attrs.get("id", ""),
                    self.attrs.get("class", ""),
                    self.attrs.get("role", ""),
                    self.attrs.get("aria-label", ""),
                ],
            )
        )

    def text_content(self) -> str:
        out = []
        for ch in self.children:
            if isinstance(ch, str):
                out.append(ch)
            else:
                out.append(ch.text_content())
        return clean_whitespace(" ".join(out))

    def link_text_len(self) -> int:
        if self.tag == "a":
            return len(self.text_content())
        return sum(ch.link_text_len() for ch in self.children if isinstance(ch, DomNode))

    def iter_nodes(self):
        yield self
        for ch in self.children:
            if isinstance(ch, DomNode):
                yield from ch.iter_nodes()

    def to_html(self) -> str:
        if self.tag == "root":
            return "".join(ch if isinstance(ch, str) else ch.to_html() for ch in self.children)
        attrs_str = "".join(
            f' {k}="{html.escape(v, quote=True)}"'
            for k, v in self.attrs.items()
            if k in ("id", "class", "href", "epub:type", "role") and v
        )
        if self.tag in VOID_HTML_TAGS:
            return f"<{self.tag}{attrs_str}/>"
        inner = "".join(ch if isinstance(ch, str) else ch.to_html() for ch in self.children)
        return f"<{self.tag}{attrs_str}>{inner}</{self.tag}>"


class DomTreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = DomNode("root", {})
        self.cur = self.root

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        node = DomNode(t, amap, self.cur)
        self.cur.children.append(node)
        if t not in VOID_HTML_TAGS:
            self.cur = node

    def handle_startendtag(self, tag, attrs):
        t = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        node = DomNode(t, amap, self.cur)
        self.cur.children.append(node)

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in VOID_HTML_TAGS:
            return
        p = self.cur
        while p is not None and p.tag != "root":
            if p.tag == t:
                self.cur = p.parent or self.root
                return
            p = p.parent

    def handle_data(self, data):
        if data:
            self.cur.children.append(html.escape(data))


def clean_page_title(raw_title: str, site_name: str = "") -> str:
    t = clean_whitespace(raw_title)
    if not t:
        return ""
    # Handle WordPress "Site Name » Blog Archive » Actual Title"
    if "»" in t:
        parts = [p.strip() for p in t.split("»") if p.strip()]
        t = parts[-1]
    # Strip trailing " | Site Name" or " — Site Name"
    for sep in (" | ", " — ", " – ", " - "):
        if sep in t:
            left, right = t.rsplit(sep, 1)
            if len(left) >= 6 and (not site_name or site_name.lower() in right.lower() or len(right) < 32):
                t = left.strip()
                break
    return t


def extract_web_metadata(root: DomNode) -> dict:
    og_title = ""
    og_site = ""
    doc_title = ""
    author = ""
    pub_date = ""

    for n in root.iter_nodes():
        if n.tag == "title" and not doc_title:
            doc_title = n.text_content()
        elif n.tag == "meta":
            prop = (n.attrs.get("property") or n.attrs.get("name") or "").lower()
            content = clean_whitespace(n.attrs.get("content") or "")
            if not content:
                continue
            if prop in ("og:title", "twitter:title") and not og_title:
                og_title = content
            elif prop == "og:site_name" and not og_site:
                og_site = content
            elif prop in ("author", "dc.creator", "dcterms.creator", "article:author") and not author:
                if not content.startswith("http"):
                    author = content
            elif prop in ("article:published_time", "date", "dc.date", "pubdate") and not pub_date:
                pub_date = content[:10]
        elif n.tag == "time" and not pub_date:
            dt = clean_whitespace(n.attrs.get("datetime") or n.text_content())
            if dt:
                pub_date = dt[:16]

    # Look for explicit article/post title heading in body before site header steals it
    post_heading = ""
    for n in root.iter_nodes():
        if n.tag in ("h1", "h2"):
            cls = n.attr_tokens().lower()
            p_cls = (n.parent.attr_tokens().lower() if n.parent else "")
            if (
                any(k in cls for k in ("entry-title", "post-title", "article-title", "headline"))
                or any(k in p_cls for k in ("post", "hentry", "article", "entry-header"))
                or any(
                    isinstance(c, DomNode) and c.tag == "a" and "bookmark" in c.attrs.get("rel", "").lower()
                    for c in n.children
                )
            ):
                cand = n.text_content()
                if cand:
                    post_heading = cand
                    break

    # Look for WordPress / blog date & author if meta tags were absent
    if not pub_date:
        full_txt = root.text_content()
        m_dt = re.search(
            r"\b(January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2}(?:st|nd|rd|th)?,\s+(19|20)\d{2}\b",
            full_txt,
        )
        if m_dt:
            pub_date = m_dt.group(0)

    if not og_site and "»" in doc_title:
        og_site = doc_title.split("»", 1)[0].strip()

    best_title = post_heading or og_title or clean_page_title(doc_title, og_site)
    return {
        "title": best_title,
        "site_name": og_site,
        "author": author,
        "pub_date": pub_date,
    }


def is_protected_main_container(node: DomNode) -> bool:
    if node.tag in ("html", "body", "main", "article"):
        return True
    cls_tokens = set(re.split(r"[\s]+", (node.attrs.get("class") or "").lower()))
    nid = (node.attrs.get("id") or "").lower()
    if nid in ("content", "main", "main-content", "primary") or nid.startswith("post-"):
        return True
    if cls_tokens & {"post", "hentry", "entry", "entry-content", "post-content", "article-content", "article-body"}:
        return True
    return False


def prune_noise_subtrees(node: DomNode):
    kept = []
    for ch in node.children:
        if isinstance(ch, str):
            kept.append(ch)
            continue

        if ch.tag in DROP_SUBTREE_TAGS:
            continue

        # Drop page-level <header> banners unless inside <article>/.post
        if ch.tag == "header":
            anc = node
            in_article = False
            while anc is not None:
                if anc.tag == "article" or "post" in anc.attr_tokens().lower():
                    in_article = True
                    break
                anc = anc.parent
            if not in_article:
                continue

        tokens = ch.attr_tokens()
        if tokens and not is_protected_main_container(ch) and NOISE_ATTR_RE.search(tokens):
            continue

        # Drop link-heavy navigation lists / blogrolls / category clouds
        if ch.tag in ("ul", "ol") and not is_protected_main_container(ch):
            txt = ch.text_content()
            tlen = len(txt)
            if 0 < tlen < 900:
                llen = ch.link_text_len()
                if llen / max(1, tlen) > 0.72:
                    continue

        prune_noise_subtrees(ch)
        kept.append(ch)

    node.children = kept


def select_main_content_node(root: DomNode) -> DomNode:
    # 1. Explicit article body class/itemprop selectors (cleanest prose-only containers)
    explicit_classes = (
        "entry-content",
        "post-content",
        "article-content",
        "article-body",
        "post-body",
        "story-body",
        "available-content",
        "entry",
    )
    matches = []
    for n in root.iter_nodes():
        itemprop = (n.attrs.get("itemprop") or "").lower()
        cls_set = set((n.attrs.get("class") or "").lower().split())
        if itemprop == "articlebody" or any(c in cls_set for c in explicit_classes):
            wc = len(n.text_content().split())
            if wc >= 60:
                matches.append((wc, n))
    if matches:
        # Pick the primary (longest) entry body
        matches.sort(key=lambda x: x[0], reverse=True)
        return matches[0][1]

    # 2. Semantic <article> or .post / .hentry / <main>
    for n in root.iter_nodes():
        cls_set = set((n.attrs.get("class") or "").lower().split())
        nid = (n.attrs.get("id") or "").lower()
        if n.tag == "article" or "post" in cls_set or "hentry" in cls_set or nid.startswith("post-"):
            if len(n.text_content().split()) >= 60:
                return n

    for n in root.iter_nodes():
        if n.tag == "main" or n.attrs.get("role", "").lower() == "main":
            if len(n.text_content().split()) >= 60:
                return n

    # 3. Readability paragraph-density scoring fallback
    best_node = root
    best_score = -1.0
    for n in root.iter_nodes():
        if n.tag not in ("div", "section", "td", "body"):
            continue
        p_words = 0
        commas = 0
        for ch in n.iter_nodes():
            if ch.tag in ("p", "blockquote"):
                t = ch.text_content()
                p_words += len(t.split())
                commas += t.count(",")
        if p_words < 50:
            continue
        total_len = max(1, len(n.text_content()))
        link_density = n.link_text_len() / total_len
        score = (p_words * 5.0 + commas * 4.0) * max(0.05, 1.0 - link_density * 1.3)
        if score > best_score:
            best_score = score
            best_node = n

    return best_node


def _preprocess_scientific_web_html(raw_html: str):
    """
    Normalize pre-rendered KaTeX spans (`<span class="katex">...<annotation encoding="application/x-tex">`)
    into `\\(...\\)` / `\\[...\\]`, strip `<noscript>` / toggle buttons, convert `N checkmarks` screenreader
    labels to `✓`, and extract inline Tufte/Distill sidenotes (`<span class="...sidenote...">`) into
    numbered endnote placeholders.
    """
    sidenotes = []

    s = re.sub(r"<noscript\b[^>]*>[\s\S]*?</noscript>", "", raw_html, flags=re.I)
    s = re.sub(r'<label\b[^>]*class="[^"]*sidenote-number[^"]*"[^>]*>[\s\S]*?</label>', "", s, flags=re.I)
    s = re.sub(r'<input\b[^>]*class="[^"]*margin-toggle[^"]*"[^>]*/?>', "", s, flags=re.I)
    s = re.sub(r'<span\b[^>]*class="[^"]*sidenote-citation-separator[^"]*"[^>]*>[\s\S]*?</span>', "", s, flags=re.I)

    def repl_checkmarks(m):
        cnt = int(m.group(1))
        return "✓" * cnt if cnt > 0 else "—"

    s = re.sub(
        r'<span\b[^>]*class="[^"]*priority-screenreader[^"]*"[^>]*>\s*(\d+)\s*checkmarks?\s*</span>',
        repl_checkmarks,
        s,
        flags=re.I,
    )

    # Convert <span class="katex-display"> and <span class="katex"> using <annotation encoding="application/x-tex">
    def repl_katex_math(m):
        block = m.group(0)
        is_disp = "katex-display" in block[:80]
        ann = re.search(r'<annotation\b[^>]*encoding="application/x-tex"[^>]*>([\s\S]*?)</annotation>', block, re.I)
        if not ann:
            return block
        tex = html.unescape(ann.group(1)).strip()
        return f"\\[{html.escape(tex)}\\]" if is_disp else f"\\({html.escape(tex)}\\)"

    s = re.sub(
        r'<span\b[^>]*class="[^"]*katex-display[^"]*"[^>]*>[\s\S]*?<span\b[^>]*class="[^"]*katex-html[^"]*"[\s\S]*?</span>\s*</span>\s*</span>',
        repl_katex_math,
        s,
        flags=re.I,
    )
    # Handle <math>...</math> + adjacent <span class="katex-html">...</span>
    def repl_math_and_katex_html(m):
        ann = re.search(r'<annotation\b[^>]*encoding="application/x-tex"[^>]*>([\s\S]*?)</annotation>', m.group(1), re.I)
        if not ann:
            return m.group(0)
        tex = html.unescape(ann.group(1)).strip()
        return f"\\({html.escape(tex)}\\)"

    s = re.sub(
        r"(<math\b[\s\S]*?</math>)\s*<span\b[^>]*class=\"[^\"]*katex-html[^\"]*\"[^>]*>(?:<span\b[^>]*>(?:<span\b[^>]*>[\s\S]*?</span>|[^<])*</span>|[^<])*</span>",
        repl_math_and_katex_html,
        s,
        flags=re.I,
    )

    # Extract simple inline <span ... class="...sidenote...">...</span> (without nested spans) into numbered endnotes
    def repl_sidenote(m):
        body = m.group(1).strip()
        if not strip_tags(body):
            return ""
        sidenotes.append(body)
        idx = len(sidenotes)
        return f"[[WEBNOTE:{idx}]]"

    s = re.sub(
        r'<span\b[^>]*class="[^"]*\bsidenote\b[^"]*"[^>]*>((?:(?!</?span\b)[\s\S])*)</span>',
        repl_sidenote,
        s,
        flags=re.I,
    )
    return s, sidenotes


def extract_html_document(html_path: str) -> dict:
    with open(html_path, "rb") as f:
        raw_html = f.read().decode("utf-8", errors="replace")

    # Strip Project Gutenberg outer license wrappers if present
    start_g = re.search(r"\*\*\*\s*START OF (?:THE|THIS) PROJECT GUTENBERG EBOOK[^*]*\*\*\*", raw_html, re.I)
    if start_g:
        raw_html = raw_html[start_g.end():]
    end_g = re.search(r"\*\*\*\s*END OF (?:THE|THIS) PROJECT GUTENBERG EBOOK[^*]*\*\*\*", raw_html, re.I)
    if end_g:
        raw_html = raw_html[:end_g.start()]

    raw_html, extracted_sidenotes = _preprocess_scientific_web_html(raw_html)

    tree = DomTreeBuilder()
    tree.feed(raw_html)

    meta = extract_web_metadata(tree.root)
    prune_noise_subtrees(tree.root)
    main_node = select_main_content_node(tree.root)

    cleaned_html = main_node.to_html()
    parser = EpubXHTMLConverter()
    parser.feed(cleaned_html)
    parser._flush_block()

    # Filter any residual post-footer boilerplate lines & duplicate title subhead
    raw_title = meta["title"] or parser.first_heading or "Imported Article"
    filtered_blocks = []
    for b in parser.blocks:
        plain = strip_tags(b["html"])
        if not plain:
            continue
        if BOILERPLATE_PARA_RE.search(plain):
            continue
        if len(filtered_blocks) == 0 and b["type"] == "subhead" and plain.lower() == raw_title.lower():
            continue
        # Stop if a trailing comment-section heading somehow survived inside the same container
        if b["type"] == "subhead" and re.match(r"^(\d+\s+responses?\s+to\b|comments?\b|leave\s+a\s+reply\b)", plain, re.I):
            break
        filtered_blocks.append(b)

    if not filtered_blocks:
        raise ValueError("No readable article or book text found at that URL.")

    grouped = []
    current_title = raw_title
    current_blocks = []

    for b in filtered_blocks:
        if (
            b["type"] == "subhead"
            and re.match(r"^(chapter|part|book|lecture|act)\s+([0-9ivxlcdm]+|[a-z-]+)\b", b["html"], re.I)
            and sum(count_words(x["html"]) for x in current_blocks) >= 180
        ):
            grouped.append((current_title, current_blocks))
            current_title = b["html"]
            current_blocks = []
        else:
            current_blocks.append(b)
    if current_blocks:
        grouped.append((current_title, current_blocks))

    chapters = []
    synthetic_page = 1
    for idx, (ch_t, blks) in enumerate(grouped):
        ch_num = idx + 1
        ch_start = synthetic_page
        words_on_page = 0
        paragraphs = []
        ch_notes = []

        def inject_webnotes(text_html: str) -> str:
            def _sub_wn(m):
                wn_idx = int(m.group(1)) - 1
                if 0 <= wn_idx < len(extracted_sidenotes):
                    num = len(ch_notes) + 1
                    uid = f"en_{ch_num}_{num}"
                    ch_notes.append({
                        "uid": uid,
                        "num": num,
                        "html": extracted_sidenotes[wn_idx],
                        "rawText": "",
                        "anchored": True,
                        "userAdded": False,
                    })
                    return (
                        f'<sup class="note-ref" data-note-uid="{uid}">'
                        f'<a href="#ch{ch_num}-note-{num}" id="ch{ch_num}-ref-{num}" '
                        f'data-note="{num}" aria-label="Note {num}">{num}</a></sup>'
                    )
                return ""

            return re.sub(r"\[\[WEBNOTE:(\d+)\]\]", _sub_wn, text_html)

        for b_idx, b in enumerate(blks):
            b_type = b["type"]
            b_html = inject_webnotes(re.sub(r"\[\[(?:NOTEREF|FOLIO):[^\]]+\]\]", "", b.get("html", "")).strip())
            if b_type == "table" and b.get("rows"):
                rows = [
                    {
                        "header": bool(r.get("header")),
                        "cells": [inject_webnotes(re.sub(r"\[\[(?:NOTEREF|FOLIO):[^\]]+\]\]", "", c).strip()) for c in r.get("cells", [])],
                    }
                    for r in b["rows"]
                ]
                paragraphs.append({"type": "table", "rows": rows, "html": b_html})
                continue
            if b_type in ("ul", "ol") and b.get("items"):
                items = [
                    inject_webnotes(re.sub(r"\[\[(?:NOTEREF|FOLIO):[^\]]+\]\]", "", it).strip())
                    for it in b["items"]
                    if strip_tags(it)
                ]
                if items:
                    paragraphs.append({"type": b_type, "items": items, "html": b_html})
                continue
            if b_type == "code":
                if b_html:
                    paragraphs.append({"type": "code", "html": b_html})
                continue
            if not strip_tags(b_html):
                continue
            w_cnt = count_words(b_html)
            words_on_page += w_cnt
            if b_idx == 0 or words_on_page >= 310:
                if b_idx > 0:
                    synthetic_page += max(1, words_on_page // 310)
                    words_on_page = words_on_page % 310
            paragraphs.append({"type": b_type, "html": b_html})

        if not paragraphs:
            continue
        ch_end = max(ch_start, synthetic_page)
        synthetic_page = ch_end + 1
        ch_label = chapter_word_label(ch_num)
        clean_t = clean_whitespace(ch_t)
        chapters.append({
            "slug": f"chapter-{ch_num}",
            "num": ch_num,
            "chapterLabel": ch_label,
            "title": clean_t or ch_label,
            "shortTitle": make_short_title(clean_t, ch_label),
            "folioStart": ch_start,
            "folioEnd": ch_end,
            "wordCount": sum(count_words(p["html"]) for p in paragraphs),
            "paragraphs": paragraphs,
            "endnotes": ch_notes,
        })

    if not chapters or sum(c["wordCount"] for c in chapters) < 30:
        raise ValueError("The linked web page did not contain enough readable text to build a book edition.")

    subtitle = ""
    if ":" in raw_title and len(raw_title) < 120:
        parts = raw_title.split(":", 1)
        raw_title, subtitle = parts[0].strip(), parts[1].strip()

    publisher_meta = (meta["site_name"] or "WEB LINK EDITION").upper()
    author = meta["author"] or meta["site_name"] or "Web Edition"

    return {
        "sourceFormat": "web",
        "title": raw_title,
        "subtitle": subtitle,
        "author": author,
        "publisherMeta": publisher_meta,
        "pubDate": meta["pub_date"] or "",
        "totalPages": max(1, synthetic_page - 1),
        "wordCount": sum(c["wordCount"] for c in chapters),
        "chapters": chapters,
    }


def verify_extraction_against_source(in_path: str, ext: str, result: dict, out_dir: str = None) -> dict:
    """
    Source-vs-Output Verification Directive:
    Compares the extracted book JSON against the raw source PDF / EPUB / HTML to
    prevent chapter mismatches, collapsed Part containers, missing prose pages, or
    broken figure files before the edition reaches the reader.
    """
    warnings = []
    chapters = result.get("chapters") or []
    extracted_ch_count = len(chapters)
    expected_ch_count = extracted_ch_count
    raw_source_words = result.get("wordCount") or 0

    if ext == ".pdf" and fitz is not None:
        try:
            doc = fitz.open(in_path)
            max_pg = min(len(doc), int(result.get("totalPages") or len(doc)))
            toc = doc.get_toc() or []
            body_end_pg = max_pg
            if toc:
                valid_toc = [
                    (t[0], clean_whitespace(t[1]), t[2])
                    for t in toc
                    if 1 <= t[2] <= max_pg and clean_whitespace(t[1])
                ]
                for lvl, title_t, pg in valid_toc:
                    if lvl == 1 and pg > max(5, int(max_pg * 0.45)) and (
                        NOTES_TOC_PATTERNS.search(title_t)
                        or re.match(r"^(bibliography|bibliographical|references|works\s+cited|index|acknowledg(e)?ments)\b", title_t, re.I)
                    ):
                        body_end_pg = min(body_end_pg, pg - 1)
                        break

                leaf_chapters = []
                parent_lvl1_is_part = False
                parent_lvl1_skipped = False
                for i, (lvl, title_t, pg) in enumerate(valid_toc):
                    if pg > body_end_pg or lvl > 2:
                        continue
                    if lvl == 1:
                        is_skip = bool(SKIP_TOC_PATTERNS.search(title_t) or NOTES_TOC_PATTERNS.search(title_t))
                        parent_lvl1_skipped = is_skip
                        parent_lvl1_is_part = (
                            not is_skip
                            and i + 1 < len(valid_toc)
                            and valid_toc[i + 1][0] == 2
                            and bool(re.match(r"^(part|book|unit)\b", title_t, re.I))
                        )
                        if not is_skip and not parent_lvl1_is_part:
                            leaf_chapters.append((title_t, pg))
                    elif lvl == 2:
                        if parent_lvl1_skipped or not parent_lvl1_is_part:
                            continue
                        if not SKIP_TOC_PATTERNS.search(title_t) and not NOTES_TOC_PATTERNS.search(title_t):
                            leaf_chapters.append((title_t, pg))
                if leaf_chapters:
                    dedup_pages = sorted({pg for _, pg in leaf_chapters})
                    expected_ch_count = len(dedup_pages)

            # Estimate raw words on narrative body pages (excluding back-matter Notes/Bibliography/Index)
            raw_words = 0
            for pno in range(max(1, body_end_pg)):
                raw_words += len(doc[pno].get_text("text").split())
            raw_source_words = max(1, raw_words)
            doc.close()
        except Exception as e:
            warnings.append(f"PDF source audit error: {e}")

    elif ext == ".epub":
        try:
            with zipfile.ZipFile(in_path, "r") as zf:
                c_root = ET.fromstring(zf.read("META-INF/container.xml"))
                opf_path = next(
                    (el.attrib["full-path"] for el in c_root.iter() if el.tag.endswith("rootfile") and el.attrib.get("full-path")),
                    "",
                )
                if opf_path:
                    opf_dir = posixpath.dirname(opf_path)
                    opf_root = ET.fromstring(zf.read(opf_path))
                    manifest = {}
                    for elem in opf_root.iter():
                        if elem.tag.endswith("item") and elem.attrib.get("id") and elem.attrib.get("href"):
                            href = unquote(elem.attrib["href"])
                            manifest[elem.attrib["id"]] = {
                                "path": posixpath.normpath(posixpath.join(opf_dir, href)) if opf_dir else posixpath.normpath(href),
                                "media_type": elem.attrib.get("media-type", ""),
                                "properties": elem.attrib.get("properties", ""),
                            }
                    _, toc_entries = parse_epub_toc_data(zf, opf_dir, manifest, opf_root)
                    leaf_entries = [
                        e
                        for e in toc_entries
                        if not e.get("isPartContainer")
                        and not SKIP_TOC_PATTERNS.search(e["label"])
                        and not NOTES_TOC_PATTERNS.search(e["label"])
                    ]
                    if leaf_entries:
                        expected_ch_count = len(leaf_entries)
        except Exception as e:
            warnings.append(f"EPUB source audit error: {e}")

    # Verify extracted figure files exist on disk and are non-empty
    figs_total = 0
    figs_verified = 0
    figures_dir = os.path.join(out_dir, "figures") if out_dir else ""
    for ch in chapters:
        if not ch.get("paragraphs"):
            warnings.append(f"Empty chapter detected: {ch.get('slug')} ({ch.get('title')})")
        for p in ch.get("paragraphs") or []:
            if p.get("type") == "figure":
                figs_total += 1
                src = (p.get("src") or "").split("?")[0]
                if src.startswith(("http://", "https://")):
                    figs_verified += 1
                elif figures_dir:
                    fpath = os.path.join(figures_dir, os.path.basename(src))
                    if os.path.exists(fpath) and os.path.getsize(fpath) > 128:
                        figs_verified += 1
                    else:
                        warnings.append(f"Missing or empty figure asset: {os.path.basename(src)}")

    if expected_ch_count > 1 and abs(extracted_ch_count - expected_ch_count) > 2:
        warnings.append(
            f"Chapter count mismatch vs. source TOC: extracted {extracted_ch_count}, source TOC had {expected_ch_count}"
        )

    extracted_words = int(result.get("wordCount") or 0)
    word_cov_pct = round(min(100.0, (extracted_words / max(1, raw_source_words)) * 100.0), 1)
    if ext in (".pdf", ".epub") and raw_source_words >= 500 and word_cov_pct < 65.0:
        warnings.append(f"Low prose word retention ({word_cov_pct}% of raw source text)")

    return {
        "status": "warning" if warnings else "verified",
        "sourceFormat": result.get("sourceFormat", ext.lstrip(".")),
        "expectedChapters": expected_ch_count,
        "extractedChapters": extracted_ch_count,
        "extractedWords": extracted_words,
        "rawSourceWords": raw_source_words,
        "wordCoveragePct": word_cov_pct,
        "figuresTotal": figs_total,
        "figuresVerified": figs_verified,
        "warnings": warnings,
    }


def main():
    if len(sys.argv) < 3:
        print("Usage: extract_book.py <input.epub|input.pdf|input.html> <output.json>", file=sys.stderr)
        sys.exit(1)

    in_path = sys.argv[1]
    out_path = sys.argv[2]
    out_dir = os.path.dirname(os.path.abspath(out_path))
    ext = os.path.splitext(in_path)[1].lower()

    if ext == ".epub":
        try:
            result = extract_epub_native(in_path, out_dir=out_dir)
        except Exception as epub_err:
            if fitz is not None:
                result = extract_pdf_with_fitz(in_path, out_dir=out_dir)
                result["sourceFormat"] = "epub"
            else:
                raise epub_err
    elif ext == ".pdf":
        result = extract_pdf_with_fitz(in_path, out_dir=out_dir)
    elif ext in (".html", ".htm", ".xhtml"):
        result = extract_html_document(in_path)
    else:
        raise ValueError(f"Unsupported file extension: {ext}. Please provide an .epub, .pdf, or readable web URL.")

    result["sourceAudit"] = verify_extraction_against_source(in_path, ext, result, out_dir=out_dir)

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    print(
        json.dumps({
            "ok": True,
            "title": result["title"],
            "chapters": len(result["chapters"]),
            "words": result["wordCount"],
            "audit": result["sourceAudit"]["status"],
            "warnings": result["sourceAudit"]["warnings"],
        })
    )


if __name__ == "__main__":
    main()
