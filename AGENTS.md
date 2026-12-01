# Imprint — Edition Fidelity & Verification Directives

Every book or document ingested, structured, or modified in Imprint (`scripts/extract_book.py`, `server.js`, `public/app.js`, `public/static-engine.js`) MUST satisfy all three directives below without exception.

---

## Directive 1 — Source PDF / EPUB vs. Output Alignment (Pre-Render Audit)
1. **Complete Chapter & Part Hierarchy**:
   - Nested `Part` / `Book` / `Unit` containers in PDF outlines (`doc.get_toc()`) or EPUB navigation (`toc.ncx` / `<nav>`) MUST be expanded into their child chapters (`Chapter 1..N`) while preserving `partLabel` headers in the Left Index (`#leftTocNav`).
   - Multi-chapter spine XHTML files with `#fragment` anchors (such as Calibre `index_split_*.html` conversions) MUST be split at chapter-level TOC anchors, never lumped into a single chapter.
2. **Author Section Fidelity**:
   - Standalone subheadings (including italicized section subheads in PDFs/EPUBs) MUST be extracted as `subhead` / `subhead3` blocks rather than merged into adjacent body paragraphs, and `buildInitialSections()` MUST align section boundaries to real author subheads.
3. **Automated Source Audit (`verify_extraction_against_source` & `verifyAndRepairBookEdition`)**:
   - Every extraction writes `sourceAudit` into `extracted.json` checking expected TOC leaf chapters vs. extracted chapters, prose word retention (`wordCoveragePct`), and non-empty on-disk figure files (`figuresVerified === figuresTotal`).
   - `server.js` runs `verifyAndRepairBookEdition(book)` at extraction and completion (and via `/api/books/:id/verify`), storing `book.verification`.

---

## Directive 2 — Mandatory Pre-Chapter Bullet-Point Summary (Always Present)
1. **Every Chapter Must Open With a Bullet-Point Summary**:
   - Every chapter in `book.chapters` MUST have a populated `summaryBullets` array (`3`–`5` concise, prose-grounded takeaways) rendered inside `.chapter-summary` immediately below `.chapter-header` and before Section I.
2. **Zero-Gap Fallback & Auto-Repair**:
   - `buildInitialSummaryBullets()` populates `summaryBullets` immediately upon extraction (before Gemini enrichment runs or when offline).
   - Gemini chapter enrichment refines `summaryBullets` into sharp analytical bullets, and `verifyAndRepairBookEdition()` + `verifyRenderedBookDOM()` automatically synthesize and inject `.chapter-summary` if any chapter ever lacks one.

---

## Directive 3 — Post-Render Live DOM Double-Check (`verifyRenderedBookDOM`)
1. **Automatic Post-Render Verification**:
   - Immediately after `renderBookDOM(book)` paints (and after live background visual diffs), `verifyRenderedBookDOM(book)` MUST audit the actual rendered DOM in the browser:
     - **Left Index Parity**: `#leftTocNav [data-toc-group]` count equals `book.chapters.length`, and every TOC section link (`#chX-section-Y`) resolves to a live `<section>` in `#chaptersContainer`.
     - **Pre-Chapter Summary Presence**: Every `<article class="chapter">` contains `.chapter-summary` with rendered `<li>` items (`100%` chapter coverage, auto-injecting if absent).
     - **Block & Prose Parity**: Rendered `[data-para-idx]` block count across chapters equals total `ch.paragraphs.length` (no dropped paragraphs, tables, lists, or figures).
     - **Live Image Decode Check**: Every rendered inline figure (`img.pdf-figure__img`) and active Story Comic (`img.nb-frame`) loads with `naturalWidth > 0`.
2. **Surface Status & Persist Audit**:
   - Display live verification status in `#verifyEditionBtn` / `#verifyPanel` in the reader toolbar and record the post-render DOM report via `POST /api/books/:id/verify-dom`.
