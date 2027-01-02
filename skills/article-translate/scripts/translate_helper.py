#!/usr/bin/env python3
"""Cross-platform deterministic helper for the article-translate skill.

Subcommands:
  init    Initialize a temporary translation working directory with a safety marker.
  stats   Compute word/CJK counts, Markdown structure stats, route and delivery mode.
  split   Split a Markdown article at safe block boundaries into chunk-NN.src.md files.
  next    Return the next untranslated chunk with bidirectional context and matched glossary.
  impact  Validate translated chunks individually to pinpoint affected chunk-NN.t2.md files.
  merge   Concatenate optional frontmatter and chunk-NN.t2.md files (optionally bilingual).
  verify  Validate headings, code blocks, math, footnotes, placeholders, URLs, paragraphs, and glossary.
  cleanup Safely remove a verified temporary translation working directory.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import tempfile

MARKER_NAME = ".translate-work-marker"


def techne_home() -> Path:
    env = os.environ.get("TECHNE_HOME")
    return Path(env).expanduser() if env else Path.home() / ".techne"


def article_translate_home() -> Path:
    env = os.environ.get("ARTICLE_TRANSLATE_HOME")
    return Path(env).expanduser() if env else techne_home() / "article-translate"


def _allocate_work_dir() -> Path:
    root = article_translate_home()
    root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return Path(tempfile.mkdtemp(prefix=f"work-{stamp}-{os.getpid()}-", dir=root))

FRONTMATTER_RE = re.compile(r"\A(---[ \t]*\r?\n.*?\r?\n---[ \t]*(?:\r?\n|\Z))", re.S)
FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")
HEADING_RE = re.compile(r"^[ \t]*(#{1,6})[ \t]+\S")
TABLE_LINE_RE = re.compile(r"^[ \t]*\|.*\|[ \t]*$")
RAW_HTML_OPEN_RE = re.compile(r"^[ \t]*(?:(<!--)|<(pre|script|style)(?=[\s>/]|$))", re.I)
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
WORD_RE = re.compile(r"\b[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*\b")
SENTENCE_SPLIT_RE = re.compile(r"[.!?。！？]+(?:\s|$)")
PLACEHOLDER_RE = re.compile(
    r"\{\{[^{}\s]+\}\}|\{[A-Za-z_][A-Za-z0-9_.-]*\}|%\([A-Za-z_][A-Za-z0-9_]*\)[sdif]|%[sdif]"
)
MD_LINK_URL_RE = re.compile(r"\]\((https?://[^)\s]+)\)")
BARE_URL_RE = re.compile(r"(?<![(\w])(https?://[^\s<>)\"']+)")
MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]+\)")
WIKI_IMAGE_RE = re.compile(r"!\[\[[^\]]+\]\]")
DISPLAY_MATH_RE = re.compile(r"(?<!\\)\$\$(.+?)(?<!\\)\$\$", re.S)
INLINE_MATH_RE = re.compile(r"(?<!\\)(?<!\$)\$(?!\$)(?!\s)([^$\n]+?)(?<!\s)(?<!\\)\$(?!\$)")
FOOTNOTE_DEF_RE = re.compile(r"^[ \t]*(\[\^[^\s\]]+\]):", re.M)
FOOTNOTE_REF_RE = re.compile(r"(\[\^[^\s\]]+\])(?!:)")
CHUNK_FILE_RE = re.compile(r"^chunk-(\d+)\.t2\.md$")
SRC_CHUNK_FILE_RE = re.compile(r"^chunk-(\d+)\.src\.md$")


def _atomic_write_text(path: Path, content: str) -> None:
    """Write UTF-8 text atomically via same-directory temp file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _raw_html_close_token(line: str) -> str | None:
    """Return closing marker for a raw HTML block line, '' if closed on same line, or None."""
    match = RAW_HTML_OPEN_RE.match(line)
    if not match:
        return None
    if match.group(1):
        return "" if "-->" in line[match.end():] else "-->"
    tag = match.group(2).lower()
    close_pat = f"</{tag}"
    if close_pat in line[match.end():].lower():
        return ""
    return close_pat


def split_frontmatter(text: str) -> tuple[str, str]:
    """Separate optional leading YAML frontmatter from Markdown body."""
    match = FRONTMATTER_RE.match(text)
    if not match:
        return "", text
    return match.group(1), text[match.end():]


def _is_likely_inline_math(inner: str) -> bool:
    """Filter out currency pairs like '$10 and $20' from inline LaTeX math."""
    stripped = inner.strip()
    if not stripped:
        return False
    # Currency pair pattern: starts with digits/amount followed by prose words.
    if re.match(r"^\d[\d,]*(?:\.\d+)?\s+[A-Za-z\u4e00-\u9fff]", stripped):
        return False
    # Pure prose sentence accidentally caught between two '$' signs.
    if len(re.findall(r"[A-Za-z]{2,}", stripped)) >= 3 and not re.search(r"[\\^_=+\-*/<>()\[\]{}]", stripped):
        return False
    return True


def _normalize_math(expr: str) -> str:
    return re.sub(r"\s+", " ", expr.strip())


def parse_markdown_structure(text: str) -> dict:
    """Split Markdown into prose lines and structural metadata without external deps."""
    _, body = split_frontmatter(text)
    lines = body.splitlines()
    in_fence = False
    fence_char = ""
    fence_len = 0
    raw_html_close: str | None = None

    headings: list[int] = []
    code_langs: list[str] = []
    prose_lines: list[str] = []
    paragraph_count = 0
    in_paragraph = False

    for line in lines:
        if raw_html_close is not None:
            if raw_html_close in line.lower():
                raw_html_close = None
            continue

        fence_match = FENCE_RE.match(line)
        if not in_fence and fence_match:
            in_fence = True
            fence_token = fence_match.group(1)
            fence_char = fence_token[0]
            fence_len = len(fence_token)
            lang = fence_match.group(2).strip().split()[0].lower() if fence_match.group(2).strip() else ""
            code_langs.append(lang)
            in_paragraph = False
            continue
        if in_fence:
            if fence_match:
                fence_close = fence_match.group(1)
                rest = fence_match.group(2).strip()
                if fence_close[0] == fence_char and len(fence_close) >= fence_len and not rest:
                    in_fence = False
            continue

        html_close = _raw_html_close_token(line)
        if html_close is not None:
            in_paragraph = False
            if html_close:
                raw_html_close = html_close
            continue

        heading_match = HEADING_RE.match(line)
        if heading_match:
            headings.append(len(heading_match.group(1)))
            prose_lines.append(line)
            in_paragraph = False
            continue

        if line.strip():
            if not in_paragraph:
                paragraph_count += 1
                in_paragraph = True
            prose_lines.append(line)
        else:
            in_paragraph = False

    prose_text = "\n".join(prose_lines)
    # Strip inline code spans before counting math, footnotes, placeholders, URLs, and images in prose.
    prose_no_inline_code = re.sub(r"`[^`\n]+`", "", prose_text)

    display_math = Counter()
    def _collect_display(match: re.Match) -> str:
        norm = _normalize_math(match.group(1))
        if norm:
            display_math[norm] += 1
        return " "

    prose_no_display_math = DISPLAY_MATH_RE.sub(_collect_display, prose_no_inline_code)

    inline_math = Counter()
    def _collect_inline(match: re.Match) -> str:
        inner = match.group(1)
        if _is_likely_inline_math(inner):
            inline_math[_normalize_math(inner)] += 1
            return " "
        return match.group(0)

    prose_no_math = INLINE_MATH_RE.sub(_collect_inline, prose_no_display_math)

    footnote_defs = Counter(FOOTNOTE_DEF_RE.findall(prose_no_math))
    prose_without_fn_defs = FOOTNOTE_DEF_RE.sub("", prose_no_math)
    footnote_refs = Counter(FOOTNOTE_REF_RE.findall(prose_without_fn_defs))

    placeholders = Counter(PLACEHOLDER_RE.findall(prose_no_math))
    urls = Counter()
    for url in MD_LINK_URL_RE.findall(prose_no_math):
        urls[url.rstrip(".,;:")] += 1
    prose_without_md_links = MD_LINK_URL_RE.sub("]()", prose_no_math)
    for url in BARE_URL_RE.findall(prose_without_md_links):
        urls[url.rstrip(".,;:")] += 1

    images = MD_IMAGE_RE.findall(prose_no_math) + WIKI_IMAGE_RE.findall(prose_no_math)

    return {
        "headings": headings,
        "code_langs": code_langs,
        "paragraph_count": paragraph_count,
        "prose_text": prose_text,
        "display_math": display_math,
        "inline_math": inline_math,
        "footnote_defs": footnote_defs,
        "footnote_refs": footnote_refs,
        "placeholders": placeholders,
        "urls": urls,
        "images": images,
    }


def _block_counts(block: str) -> tuple[int, int]:
    return len(WORD_RE.findall(block)), len(CJK_RE.findall(block))


def split_markdown_blocks(body: str, attach_headings: bool = True) -> list[str]:
    """Group Markdown body into indivisible blocks (code fences, tables, paragraphs).

    When `attach_headings` is True, headings are merged with the immediately following
    block so a heading is never orphaned at the end of a chunk.
    """
    lines = body.splitlines()
    raw_blocks: list[tuple[bool, str]] = []  # (is_heading, content)
    buf: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    raw_html_close: str | None = None
    in_table = False

    def flush(is_heading: bool = False) -> None:
        if buf:
            text = "\n".join(buf).strip("\n")
            if text.strip():
                raw_blocks.append((is_heading, text))
            buf.clear()

    for line in lines:
        if raw_html_close is not None:
            buf.append(line)
            if raw_html_close in line.lower():
                raw_html_close = None
                flush()
            continue

        fence_match = FENCE_RE.match(line)
        if not in_fence and fence_match:
            flush()
            in_table = False
            in_fence = True
            fence_seq = fence_match.group(1)
            fence_char = fence_seq[0]
            fence_len = len(fence_seq)
            buf.append(line)
            continue
        if in_fence:
            buf.append(line)
            if fence_match:
                fence_close = fence_match.group(1)
                rest = fence_match.group(2).strip()
                if fence_close[0] == fence_char and len(fence_close) >= fence_len and not rest:
                    in_fence = False
                    flush()
            continue

        html_close = _raw_html_close_token(line)
        if html_close is not None:
            flush()
            in_table = False
            buf.append(line)
            if html_close:
                raw_html_close = html_close
            else:
                flush()
            continue

        if TABLE_LINE_RE.match(line):
            if not in_table:
                flush()
                in_table = True
            buf.append(line)
            continue
        if in_table:
            flush()
            in_table = False

        if HEADING_RE.match(line):
            flush()
            buf.append(line)
            flush(is_heading=True)
            continue

        if not line.strip():
            flush()
            continue

        buf.append(line)

    flush()

    if not attach_headings:
        return [block for _, block in raw_blocks]

    # Attach each heading block to the following block so headings are never orphaned.
    grouped: list[str] = []
    pending_headings: list[str] = []
    for is_heading, block in raw_blocks:
        if is_heading:
            pending_headings.append(block)
        elif pending_headings:
            grouped.append("\n\n".join([*pending_headings, block]))
            pending_headings.clear()
        else:
            grouped.append(block)
    if pending_headings:
        if grouped:
            grouped[-1] = grouped[-1] + "\n\n" + "\n\n".join(pending_headings)
        else:
            grouped.append("\n\n".join(pending_headings))
    return grouped


def pack_chunks(blocks: list[str], max_words: int = 700, max_cjk: int = 1000) -> list[str]:
    """Pack indivisible blocks into chunks without exceeding target word/CJK budgets."""
    chunks: list[str] = []
    current: list[str] = []
    cur_words = 0
    cur_cjk = 0

    for block in blocks:
        b_words, b_cjk = _block_counts(block)
        if current and (cur_words + b_words > max_words or cur_cjk + b_cjk > max_cjk):
            chunks.append("\n\n".join(current) + "\n")
            current = [block]
            cur_words = b_words
            cur_cjk = b_cjk
        else:
            current.append(block)
            cur_words += b_words
            cur_cjk += b_cjk

    if current:
        chunks.append("\n\n".join(current) + "\n")
    return chunks


def compute_stats(text: str) -> dict:
    frontmatter, _ = split_frontmatter(text)
    structure = parse_markdown_structure(text)
    prose = structure["prose_text"]
    cjk_count = len(CJK_RE.findall(prose))
    word_count = len(WORD_RE.findall(prose))
    non_empty_chunks = [s.strip() for s in SENTENCE_SPLIT_RE.split(prose.strip()) if s.strip()]
    sentence_count = len(non_empty_chunks) if prose.strip() else 0

    if (
        sentence_count <= 3
        and word_count <= 120
        and cjk_count <= 200
        and len(structure["headings"]) == 0
        and len(structure["code_langs"]) == 0
        and not frontmatter
    ):
        route = "short"
    elif word_count > 2000 or cjk_count > 3000:
        route = "chunked"
    else:
        route = "standard"

    delivery = "file" if (word_count > 3500 or cjk_count > 5000) else "inline"

    return {
        "word_count": word_count,
        "cjk_count": cjk_count,
        "sentence_count": sentence_count,
        "paragraph_count": structure["paragraph_count"],
        "heading_count": len(structure["headings"]),
        "code_block_count": len(structure["code_langs"]),
        "image_count": len(structure["images"]),
        "has_frontmatter": bool(frontmatter),
        "route": route,
        "delivery": delivery,
    }


def parse_glossary(path: Path) -> list[dict]:
    entries: list[dict] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(("- ", "* ")):
            line = line[2:].strip()
        parts = [p.strip() for p in line.split("|")]
        mapping_part = parts[0]
        extra_parts = parts[1:]
        sep = "→" if "→" in mapping_part else ("->" if "->" in mapping_part else None)
        if not sep:
            continue
        src, dst = (part.strip().strip("`") for part in mapping_part.split(sep, 1))
        if not src or not dst:
            continue
        aliases: list[str] = []
        forbidden: list[str] = []
        for seg in extra_parts:
            if not seg:
                continue
            if re.match(r"^(?:别名|aliases?|aka)\s*[:：]", seg, flags=re.I):
                clean = re.sub(r"^(?:别名|aliases?|aka)\s*[:：]\s*", "", seg, flags=re.I)
                aliases.extend(
                    item.strip().strip("`") for item in re.split(r"[,，、/]", clean) if item.strip()
                )
            else:
                clean = re.sub(r"^(?:禁用|forbid|avoid)\s*[:：]?\s*", "", seg, flags=re.I)
                forbidden.extend(
                    item.strip().strip("`") for item in re.split(r"[,，、/]", clean) if item.strip()
                )
        entries.append({"source": src, "target": dst, "aliases": aliases, "forbidden": forbidden})
    return entries


def term_present(term: str, text: str) -> bool:
    if re.fullmatch(r"[A-Za-z0-9_ .-]+", term):
        pattern = r"(?<![A-Za-z0-9_])" + re.escape(term) + r"(?![A-Za-z0-9_])"
        return bool(re.search(pattern, text, flags=re.I))
    return term in text


def entry_matches_source(entry: dict, text: str) -> bool:
    if term_present(entry["source"], text):
        return True
    return any(term_present(alias, text) for alias in entry.get("aliases", []))


def _is_subsequence(sub: list, seq: list) -> bool:
    it = iter(seq)
    return all(item in it for item in sub)


def verify_translation(
    source_text: str,
    translated_text: str,
    glossary_entries: list[dict] | None = None,
    strict_paragraphs: bool = False,
    bilingual: bool = False,
) -> dict:
    src_fm, _ = split_frontmatter(source_text)
    dst_fm, _ = split_frontmatter(translated_text)
    src = parse_markdown_structure(source_text)
    dst = parse_markdown_structure(translated_text)
    errors: list[str] = []
    warnings: list[str] = []

    if not translated_text.strip():
        errors.append("Translated output is empty.")

    if src_fm and not dst_fm:
        errors.append("YAML frontmatter missing in translation.")

    if bilingual:
        src_h, dst_h = src["headings"], dst["headings"]
        src_h_counts = Counter(src_h)
        dst_h_counts = Counter(dst_h)
        if (
            not _is_subsequence(src_h, dst_h)
            or len(dst_h) > 2 * len(src_h)
            or any(dst_h_counts[lvl] > 2 * cnt for lvl, cnt in src_h_counts.items())
            or set(dst_h_counts) - set(src_h_counts)
        ):
            errors.append(
                f"Heading mismatch (bilingual): source has {len(src_h)} headings {src_h}, "
                f"translated has {len(dst_h)} headings {dst_h}."
            )
    elif src["headings"] != dst["headings"]:
        errors.append(
            f"Heading mismatch: source has {len(src['headings'])} headings {src['headings']}, "
            f"translated has {len(dst['headings'])} headings {dst['headings']}."
        )

    if bilingual:
        src_c, dst_c = src["code_langs"], dst["code_langs"]
        if len(dst_c) < len(src_c) or len(dst_c) > 2 * len(src_c) or not _is_subsequence(src_c, dst_c):
            errors.append(
                f"Fenced code block mismatch (bilingual): source={len(src_c)} {src_c}, "
                f"translated={len(dst_c)} {dst_c}."
            )
    elif len(src["code_langs"]) != len(dst["code_langs"]):
        errors.append(
            f"Fenced code block count mismatch: source={len(src['code_langs'])}, "
            f"translated={len(dst['code_langs'])}."
        )
    elif src["code_langs"] != dst["code_langs"]:
        warnings.append(
            f"Code block language tags differ: source={src['code_langs']}, translated={dst['code_langs']}."
        )

    if bilingual:
        if len(dst["images"]) < len(src["images"]) or len(dst["images"]) > 2 * len(src["images"]):
            errors.append(
                f"Image count mismatch (bilingual): source={len(src['images'])}, "
                f"translated={len(dst['images'])}."
            )
    elif len(src["images"]) != len(dst["images"]):
        errors.append(
            f"Image count mismatch: source={len(src['images'])}, translated={len(dst['images'])}."
        )

    for placeholder, count in src["placeholders"].items():
        if dst["placeholders"].get(placeholder, 0) < count:
            errors.append(
                f"Placeholder missing or reduced: {placeholder} (source={count}, "
                f"translated={dst['placeholders'].get(placeholder, 0)})."
            )

    for url, count in src["urls"].items():
        dst_count = dst["urls"].get(url, 0)
        if dst_count < count:
            errors.append(
                f"URL missing or reduced in translation: {url} (source={count}, translated={dst_count})."
            )

    for expr, count in src["display_math"].items():
        dst_count = dst["display_math"].get(expr, 0)
        if dst_count < count:
            errors.append(
                f"Display math formula missing or altered: $${expr}$$ (source={count}, translated={dst_count})."
            )

    for expr, count in src["inline_math"].items():
        dst_count = dst["inline_math"].get(expr, 0)
        if dst_count < count:
            errors.append(
                f"Inline math formula missing or altered: ${expr}$ (source={count}, translated={dst_count})."
            )

    if bilingual:
        src_fd, dst_fd = src["footnote_defs"], dst["footnote_defs"]
        if (
            set(dst_fd) - set(src_fd)
            or any(not (cnt <= dst_fd.get(fn_id, 0) <= 2 * cnt) for fn_id, cnt in src_fd.items())
        ):
            errors.append(
                f"Footnote definition mismatch (bilingual): source={dict(src_fd)}, "
                f"translated={dict(dst_fd)}."
            )
    elif src["footnote_defs"] != dst["footnote_defs"]:
        errors.append(
            f"Footnote definition mismatch: source={dict(src['footnote_defs'])}, "
            f"translated={dict(dst['footnote_defs'])}."
        )

    for fn_id, count in src["footnote_refs"].items():
        dst_count = dst["footnote_refs"].get(fn_id, 0)
        if dst_count < count:
            errors.append(
                f"Footnote reference missing or reduced: {fn_id} (source={count}, translated={dst_count})."
            )

    src_p = src["paragraph_count"]
    dst_p = dst["paragraph_count"]
    if not bilingual:
        if strict_paragraphs:
            if src_p != dst_p:
                errors.append(f"Paragraph count mismatch (strict): source={src_p}, translated={dst_p}.")
        else:
            tolerance = max(2, int(src_p * 0.25))
            if abs(src_p - dst_p) > tolerance:
                warnings.append(
                    f"Paragraph count differs noticeably: source={src_p}, translated={dst_p}."
                )

    if glossary_entries:
        for entry in glossary_entries:
            src_term = entry["source"]
            dst_term = entry["target"]
            if entry_matches_source(entry, src["prose_text"]):
                if not term_present(dst_term, dst["prose_text"]):
                    errors.append(
                        f"Glossary term missing: '{src_term}' expected '{dst_term}' in translation."
                    )
            for bad in entry["forbidden"]:
                check_text = dst["prose_text"]
                if bad != dst_term and bad in dst_term:
                    check_text = check_text.replace(dst_term, "")
                if term_present(bad, check_text):
                    errors.append(
                        f"Forbidden glossary variant found: '{bad}' (expected '{dst_term}' for '{src_term}')."
                    )

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "images": dst["images"],
        "summary": {
            "source_headings": len(src["headings"]),
            "translated_headings": len(dst["headings"]),
            "source_paragraphs": src_p,
            "translated_paragraphs": dst_p,
            "source_code_blocks": len(src["code_langs"]),
            "translated_code_blocks": len(dst["code_langs"]),
            "image_count": len(dst["images"]),
        },
    }


def _ensure_work_dir(work_dir: Path) -> Path:
    resolved = work_dir.resolve()
    resolved.mkdir(parents=True, exist_ok=True)
    marker = resolved / MARKER_NAME
    if not marker.exists():
        _atomic_write_text(marker, "article-translate work directory\n")
    return resolved


def cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.work_dir) if args.work_dir else _allocate_work_dir()
    work_dir = _ensure_work_dir(target)
    print(json.dumps({"ok": True, "work_dir": str(work_dir)}, ensure_ascii=False))
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    src_path = Path(args.source_file)
    if not src_path.is_file():
        print(json.dumps({"ok": False, "error": f"Source file not found: {src_path}"}, ensure_ascii=False))
        return 1
    result = compute_stats(src_path.read_text(encoding="utf-8"))
    result["ok"] = True
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_split(args: argparse.Namespace) -> int:
    src_path = Path(args.source_file)
    if not src_path.is_file():
        print(json.dumps({"ok": False, "error": f"Source file not found: {src_path}"}, ensure_ascii=False))
        return 1
    target = Path(args.work_dir) if args.work_dir else _allocate_work_dir()
    work_dir = _ensure_work_dir(target)
    raw = src_path.read_text(encoding="utf-8")
    frontmatter, body = split_frontmatter(raw)

    if frontmatter:
        _atomic_write_text(work_dir / "frontmatter.md", frontmatter)

    blocks = split_markdown_blocks(body)
    chunks = pack_chunks(blocks, max_words=args.max_words, max_cjk=args.max_cjk)
    if not chunks:
        print(json.dumps({"ok": False, "error": "Source body is empty."}, ensure_ascii=False))
        return 1

    manifest_lines = ["# Chunks Manifest", ""]
    chunk_meta: list[dict] = []
    width = max(2, len(str(len(chunks))))
    for idx, content in enumerate(chunks, start=1):
        fname = f"chunk-{idx:0{width}d}.src.md"
        _atomic_write_text(work_dir / fname, content)
        words, cjk = _block_counts(content)
        first_line = next((ln.strip() for ln in content.splitlines() if ln.strip()), "")[:60]
        manifest_lines.append(f"- `{fname}`: {words} words / {cjk} CJK — {first_line}")
        chunk_meta.append({"index": idx, "file": fname, "words": words, "cjk": cjk, "preview": first_line})

    _atomic_write_text(work_dir / "chunks.md", "\n".join(manifest_lines) + "\n")
    print(
        json.dumps(
            {
                "ok": True,
                "work_dir": str(work_dir),
                "has_frontmatter": bool(frontmatter),
                "chunk_count": len(chunks),
                "chunks": chunk_meta,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def tail_sentences(text: str, count: int = 3, max_chars: int = 600) -> str:
    """Extract the last `count` prose sentences for lightweight cross-chunk continuity."""
    prose = parse_markdown_structure(text)["prose_text"].strip()
    if not prose:
        return ""
    parts = [s.strip() for s in re.split(r"(?<=[.!?。！？])\s+|\n+", prose) if s.strip()]
    snippet = " ".join(parts[-max(1, count):]) if parts else prose
    if len(snippet) > max_chars:
        snippet = "..." + snippet[-max_chars:]
    return snippet


def head_sentences(text: str, count: int = 3, max_chars: int = 600) -> str:
    """Extract the first `count` prose sentences for read-only lookahead context."""
    prose = parse_markdown_structure(text)["prose_text"].strip()
    if not prose:
        return ""
    parts = [s.strip() for s in re.split(r"(?<=[.!?。！？])\s+|\n+", prose) if s.strip()]
    snippet = " ".join(parts[:max(1, count)]) if parts else prose
    if len(snippet) > max_chars:
        snippet = snippet[:max_chars] + "..."
    return snippet


def cmd_next(args: argparse.Namespace) -> int:
    work_dir = Path(args.work_dir)
    if not work_dir.is_dir():
        print(json.dumps({"ok": False, "error": f"Work directory not found: {work_dir}"}, ensure_ascii=False))
        return 1
    src_items: list[tuple[int, Path]] = []
    for item in work_dir.iterdir():
        if not item.is_file():
            continue
        match = SRC_CHUNK_FILE_RE.match(item.name)
        if match:
            src_items.append((int(match.group(1)), item))
    if not src_items:
        print(json.dumps({"ok": False, "error": "No chunk-NN.src.md files found."}, ensure_ascii=False))
        return 1
    src_items.sort(key=lambda pair: pair[0])

    pending_frontmatter = (work_dir / "frontmatter.md").is_file() and not (work_dir / "frontmatter.t2.md").is_file()
    total = len(src_items)
    done = 0
    next_pos = None
    for pos, (_, src_path) in enumerate(src_items):
        t2_path = work_dir / src_path.name.replace(".src.md", ".t2.md")
        if t2_path.is_file() and t2_path.read_text(encoding="utf-8").strip():
            done += 1
        elif next_pos is None:
            next_pos = pos

    if next_pos is None:
        print(
            json.dumps(
                {
                    "ok": True,
                    "completed": True,
                    "pending_frontmatter": pending_frontmatter,
                    "done": done,
                    "total": total,
                    "remaining": 0,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    idx, src_path = src_items[next_pos]
    t2_name = src_path.name.replace(".src.md", ".t2.md")
    content = src_path.read_text(encoding="utf-8")

    prev_context = None
    if next_pos > 0:
        prev_idx, prev_src_path = src_items[next_pos - 1]
        prev_t2_path = work_dir / prev_src_path.name.replace(".src.md", ".t2.md")
        prev_context = {
            "index": prev_idx,
            "source_tail": tail_sentences(prev_src_path.read_text(encoding="utf-8"), args.context_sentences),
            "translated_tail": (
                tail_sentences(prev_t2_path.read_text(encoding="utf-8"), args.context_sentences)
                if prev_t2_path.is_file()
                else ""
            ),
        }

    next_context = None
    if next_pos + 1 < total:
        next_idx, next_src_path = src_items[next_pos + 1]
        next_context = {
            "index": next_idx,
            "source_head": head_sentences(next_src_path.read_text(encoding="utf-8"), args.context_sentences),
        }

    glossary_path = Path(args.glossary) if args.glossary else (work_dir / "glossary.md")
    matched_glossary: list[dict] = []
    if glossary_path.is_file():
        for entry in parse_glossary(glossary_path):
            if entry_matches_source(entry, content):
                matched_glossary.append(entry)

    print(
        json.dumps(
            {
                "ok": True,
                "completed": False,
                "pending_frontmatter": pending_frontmatter,
                "done": done,
                "total": total,
                "remaining": total - done,
                "index": idx,
                "src_file": src_path.name,
                "t2_file": t2_name,
                "prev_context": prev_context,
                "next_context": next_context,
                "matched_glossary": matched_glossary,
                "content": content,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _is_plain_paragraph(block: str) -> bool:
    stripped = block.lstrip()
    if not stripped:
        return False
    if re.match(r"^(?:#{1,6}\s|`{3,}|~{3,}|\||[-*+]\s|\d+\.\s|>\s|\$\$|<)", stripped):
        return False
    if "```" in block or "~~~" in block or "\n|" in block or "\n#" in block:
        return False
    return True


def _format_bilingual_pair(src_block: str, dst_block: str) -> str:
    src_s = src_block.strip()
    dst_s = dst_block.strip()
    if not src_s:
        return dst_s
    if not dst_s or src_s == dst_s:
        return dst_s or src_s
    if _is_plain_paragraph(src_s):
        quoted = "\n".join(f"> {line}" if line.strip() else ">" for line in src_s.splitlines())
        return f"{quoted}\n\n{dst_s}"
    return f"{src_s}\n\n{dst_s}"


def _render_bilingual_chunk(src_text: str, dst_text: str) -> str:
    src_blocks = split_markdown_blocks(src_text, attach_headings=False)
    dst_blocks = split_markdown_blocks(dst_text, attach_headings=False)
    if src_blocks and len(src_blocks) == len(dst_blocks):
        return "\n\n".join(
            _format_bilingual_pair(s_blk, d_blk) for s_blk, d_blk in zip(src_blocks, dst_blocks)
        )
    return _format_bilingual_pair(src_text, dst_text)


def cmd_impact(args: argparse.Namespace) -> int:
    work_dir = Path(args.work_dir)
    if not work_dir.is_dir():
        print(json.dumps({"ok": False, "error": f"Work directory not found: {work_dir}"}, ensure_ascii=False))
        return 1
    src_items: list[tuple[int, Path]] = []
    for item in work_dir.iterdir():
        if not item.is_file():
            continue
        match = SRC_CHUNK_FILE_RE.match(item.name)
        if match:
            src_items.append((int(match.group(1)), item))
    if not src_items:
        print(json.dumps({"ok": False, "error": "No chunk-NN.src.md files found."}, ensure_ascii=False))
        return 1
    src_items.sort(key=lambda pair: pair[0])

    glossary_entries = None
    glossary_path = Path(args.glossary) if args.glossary else (work_dir / "glossary.md")
    if args.glossary and not glossary_path.is_file():
        print(json.dumps({"ok": False, "error": f"Glossary file not found: {glossary_path}"}, ensure_ascii=False))
        return 1
    if glossary_path.is_file():
        glossary_entries = parse_glossary(glossary_path)

    checked = 0
    untranslated: list[str] = []
    affected: list[dict] = []
    for idx, src_path in src_items:
        t2_name = src_path.name.replace(".src.md", ".t2.md")
        t2_path = work_dir / t2_name
        if not t2_path.is_file() or not t2_path.read_text(encoding="utf-8").strip():
            untranslated.append(src_path.name)
            continue
        checked += 1
        res = verify_translation(
            src_path.read_text(encoding="utf-8"),
            t2_path.read_text(encoding="utf-8"),
            glossary_entries=glossary_entries,
            strict_paragraphs=args.strict_paragraphs,
        )
        if not res["ok"]:
            affected.append(
                {
                    "index": idx,
                    "src_file": src_path.name,
                    "t2_file": t2_name,
                    "errors": res["errors"],
                    "warnings": res["warnings"],
                }
            )

    payload = {
        "ok": len(affected) == 0,
        "checked_chunks": checked,
        "untranslated_chunks": untranslated,
        "affected_count": len(affected),
        "affected_chunks": affected,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload["ok"] else 1


def cmd_merge(args: argparse.Namespace) -> int:
    work_dir = Path(args.work_dir)
    if not work_dir.is_dir():
        print(json.dumps({"ok": False, "error": f"Work directory not found: {work_dir}"}, ensure_ascii=False))
        return 1
    chunk_items: list[tuple[int, Path]] = []
    for item in work_dir.iterdir():
        if not item.is_file():
            continue
        match = CHUNK_FILE_RE.match(item.name)
        if match:
            chunk_items.append((int(match.group(1)), item))
    if not chunk_items:
        print(json.dumps({"ok": False, "error": "No chunk-NN.t2.md files found."}, ensure_ascii=False))
        return 1
    chunk_items.sort(key=lambda pair: pair[0])

    frontmatter_prefix = ""
    frontmatter_source = None
    for candidate in ("frontmatter.t2.md", "frontmatter.md"):
        fm_path = work_dir / candidate
        if fm_path.is_file():
            frontmatter_prefix = fm_path.read_text(encoding="utf-8").strip() + "\n\n"
            frontmatter_source = candidate
            break

    rendered_chunks: list[str] = []
    for _, t2_path in chunk_items:
        dst_text = t2_path.read_text(encoding="utf-8").strip()
        if args.bilingual:
            src_path = work_dir / t2_path.name.replace(".t2.md", ".src.md")
            if not src_path.is_file():
                print(
                    json.dumps(
                        {"ok": False, "error": f"Source chunk not found for bilingual merge: {src_path.name}"},
                        ensure_ascii=False,
                    )
                )
                return 1
            rendered_chunks.append(_render_bilingual_chunk(src_path.read_text(encoding="utf-8"), dst_text))
        else:
            rendered_chunks.append(dst_text)

    merged = frontmatter_prefix + "\n\n".join(rendered_chunks) + "\n"
    out_path = Path(args.output_file)
    _atomic_write_text(out_path, merged)
    print(
        json.dumps(
            {
                "ok": True,
                "chunks_merged": len(chunk_items),
                "bilingual": bool(args.bilingual),
                "frontmatter_source": frontmatter_source,
                "output_file": str(out_path.resolve()),
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    src_path = Path(args.source_file)
    dst_path = Path(args.translated_file)
    if not src_path.is_file() or not dst_path.is_file():
        print(json.dumps({"ok": False, "error": "Source or translated file not found."}, ensure_ascii=False))
        return 1
    glossary_entries = None
    if args.glossary:
        glossary_path = Path(args.glossary)
        if not glossary_path.is_file():
            print(json.dumps({"ok": False, "error": f"Glossary file not found: {glossary_path}"}, ensure_ascii=False))
            return 1
        glossary_entries = parse_glossary(glossary_path)
    result = verify_translation(
        src_path.read_text(encoding="utf-8"),
        dst_path.read_text(encoding="utf-8"),
        glossary_entries=glossary_entries,
        strict_paragraphs=args.strict_paragraphs,
        bilingual=args.bilingual,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


def cmd_cleanup(args: argparse.Namespace) -> int:
    work_dir = Path(args.work_dir).resolve()
    if not work_dir.is_dir():
        print(json.dumps({"ok": False, "error": f"Work directory not found: {work_dir}"}, ensure_ascii=False))
        return 1
    has_marker = (work_dir / MARKER_NAME).is_file()
    if not has_marker and work_dir.name != ".translate-work":
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": f"Refusing to remove unverified directory without {MARKER_NAME}: {work_dir}",
                },
                ensure_ascii=False,
            )
        )
        return 1
    shutil.rmtree(work_dir)
    print(json.dumps({"ok": True, "removed": str(work_dir)}, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Helper CLI for article-translate skill.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize a temporary working directory.")
    p_init.add_argument("work_dir", nargs="?", default=None, help="Optional work dir (default: ~/.techne/article-translate/work-*)")
    p_init.set_defaults(func=cmd_init)

    p_stats = sub.add_parser("stats", help="Analyze source file length and structure.")
    p_stats.add_argument("source_file")
    p_stats.set_defaults(func=cmd_stats)

    p_split = sub.add_parser("split", help="Split Markdown into safe block-boundary chunks.")
    p_split.add_argument("source_file")
    p_split.add_argument("work_dir", nargs="?", default=None, help="Optional work dir (default: ~/.techne/article-translate/work-*)")
    p_split.add_argument("--max-words", type=int, default=700)
    p_split.add_argument("--max-cjk", type=int, default=1000)
    p_split.set_defaults(func=cmd_split)

    p_next = sub.add_parser("next", help="Get next untranslated chunk with minimal context and matched glossary.")
    p_next.add_argument("work_dir")
    p_next.add_argument("--glossary", default=None, help="Optional glossary path (defaults to <work_dir>/glossary.md)")
    p_next.add_argument("--context-sentences", type=int, default=3)
    p_next.set_defaults(func=cmd_next)

    p_impact = sub.add_parser("impact", help="Validate chunks individually to locate affected chunk-NN.t2.md files.")
    p_impact.add_argument("work_dir")
    p_impact.add_argument("--glossary", default=None)
    p_impact.add_argument("--strict-paragraphs", action="store_true")
    p_impact.set_defaults(func=cmd_impact)

    p_merge = sub.add_parser("merge", help="Merge optional frontmatter and chunk-NN.t2.md files.")
    p_merge.add_argument("work_dir")
    p_merge.add_argument("output_file")
    p_merge.add_argument("--bilingual", action="store_true", help="Output bilingual source/translation Markdown.")
    p_merge.set_defaults(func=cmd_merge)

    p_verify = sub.add_parser("verify", help="Verify translation structure and glossary.")
    p_verify.add_argument("source_file")
    p_verify.add_argument("translated_file")
    p_verify.add_argument("--glossary", default=None)
    p_verify.add_argument("--strict-paragraphs", action="store_true")
    p_verify.add_argument("--bilingual", action="store_true", help="Allow paired source/translation structure.")
    p_verify.set_defaults(func=cmd_verify)

    p_clean = sub.add_parser("cleanup", help="Safely remove a temporary working directory.")
    p_clean.add_argument("work_dir")
    p_clean.set_defaults(func=cmd_cleanup)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
