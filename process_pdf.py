#!/usr/bin/env python3
"""Process PDFs using Google Cloud Document AI, outputting Markdown and JSON."""

import io
import json
import os
import re
import shutil
import sys
import time
from collections import Counter
from pathlib import Path

from dotenv import load_dotenv
from google.api_core.client_options import ClientOptions
from google.cloud import documentai_v1
from google.protobuf.json_format import MessageToDict
from pypdf import PdfReader, PdfWriter

SCRIPT_DIR = Path(__file__).parent
IMPORT_DIR = SCRIPT_DIR / "import"
OUTPUT_DIR = SCRIPT_DIR / "output"
MAX_PAGES_PER_REQUEST = 15


def load_config():
    load_dotenv(SCRIPT_DIR / ".env")
    project_id = os.getenv("GCP_PROJECT_ID")
    location = os.getenv("GCP_LOCATION", "us")
    processor_id = os.getenv("GCP_PROCESSOR_ID")
    if not project_id or not processor_id:
        print("Error: GCP_PROJECT_ID and GCP_PROCESSOR_ID must be set in .env")
        sys.exit(1)
    return project_id, location, processor_id


API_TIMEOUT = 600  # seconds
MAX_RETRIES = 3


def send_to_documentai(content, client, processor_name):
    """Send PDF bytes to Document AI and return the raw response as a dict."""
    raw_document = documentai_v1.RawDocument(
        content=content, mime_type="application/pdf"
    )
    request = documentai_v1.ProcessRequest(
        name=processor_name, raw_document=raw_document
    )
    for attempt in range(MAX_RETRIES):
        try:
            result = client.process_document(request=request, timeout=API_TIMEOUT)
            return MessageToDict(type(result.document).pb(result.document))
        except Exception as e:
            err_str = str(e)
            if attempt < MAX_RETRIES - 1 and ("Deadline" in err_str or "504" in err_str or "503" in err_str):
                wait = (attempt + 1) * 10
                print(f"    Retrying in {wait}s (attempt {attempt + 2}/{MAX_RETRIES})...")
                time.sleep(wait)
            else:
                raise


def split_pdf(file_path, chunk_size):
    """Split a PDF into chunks, returning list of (start_page, pdf_bytes)."""
    reader = PdfReader(file_path)
    total_pages = len(reader.pages)
    chunks = []
    for start in range(0, total_pages, chunk_size):
        end = min(start + chunk_size, total_pages)
        writer = PdfWriter()
        for i in range(start, end):
            writer.add_page(reader.pages[i])
        buf = io.BytesIO()
        writer.write(buf)
        chunks.append((start, buf.getvalue()))
    return chunks, total_pages


MAX_REQUEST_SIZE = 40 * 1024 * 1024  # 40MB Document AI limit


def _make_chunk(reader, start, end):
    """Build PDF bytes for a page range from an existing PdfReader."""
    writer = PdfWriter()
    for i in range(start, end):
        writer.add_page(reader.pages[i])
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _compress_chunk(reader, start, end):
    """Build PDF bytes with image compression for oversized pages."""
    writer = PdfWriter()
    for i in range(start, end):
        writer.add_page(reader.pages[i])
    writer.compress_identical_objects(remove_identicals=True, remove_orphans=True)
    for page in writer.pages:
        page.compress_content_streams()
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def process_file(file_path, client, processor_name):
    """Process a PDF, returning list of (response_dict, page_offset) tuples.

    Adaptively reduces chunk size when individual chunks exceed the API size limit.
    """
    reader = PdfReader(file_path)
    total_pages = len(reader.pages)

    if total_pages <= MAX_PAGES_PER_REQUEST:
        with open(file_path, "rb") as f:
            content = f.read()
        if len(content) <= MAX_REQUEST_SIZE:
            doc = send_to_documentai(content, client, processor_name)
            return [(doc, 0)]
        # Small page count but large file — fall through to chunked processing

    print(f"  Large PDF ({total_pages} pages), processing adaptively...")

    # Build a work queue of (start_page, end_page) ranges
    queue = []
    for start in range(0, total_pages, MAX_PAGES_PER_REQUEST):
        end = min(start + MAX_PAGES_PER_REQUEST, total_pages)
        queue.append((start, end))

    results = []
    processed_pages = 0

    while queue:
        start, end = queue.pop(0)
        page_count = end - start
        pdf_bytes = _make_chunk(reader, start, end)
        size_mb = len(pdf_bytes) / (1024 * 1024)

        if len(pdf_bytes) > MAX_REQUEST_SIZE:
            if page_count > 1:
                # Too large — split this chunk in half and re-queue
                mid = start + page_count // 2
                print(f"  Pages {start + 1}-{end} too large ({size_mb:.1f}MB), splitting...")
                queue.insert(0, (mid, end))
                queue.insert(0, (start, mid))
                continue
            else:
                # Single page too large — try compression
                print(f"  Page {start + 1} too large ({size_mb:.1f}MB), compressing...")
                pdf_bytes = _compress_chunk(reader, start, end)
                size_mb = len(pdf_bytes) / (1024 * 1024)
                if len(pdf_bytes) > MAX_REQUEST_SIZE:
                    print(f"  Page {start + 1} still too large after compression ({size_mb:.1f}MB), skipping...")
                    processed_pages += 1
                    continue

        processed_pages += page_count
        print(f"  Pages {start + 1}-{end} ({size_mb:.1f}MB) [{processed_pages}/{total_pages}]...")
        doc = send_to_documentai(pdf_bytes, client, processor_name)
        results.append((doc, start))

    # Sort by page offset to maintain order
    results.sort(key=lambda x: x[1])
    return results


# --- Merge chunks ---

def _shift_page_spans(blocks, offset):
    """Recursively shift pageStart/pageEnd in all blocks by offset."""
    for block in blocks:
        if "pageSpan" in block:
            block["pageSpan"]["pageStart"] = block["pageSpan"].get("pageStart", 1) + offset
            block["pageSpan"]["pageEnd"] = block["pageSpan"].get("pageEnd", 1) + offset
        # Recurse into nested blocks
        if "textBlock" in block and "blocks" in block["textBlock"]:
            _shift_page_spans(block["textBlock"]["blocks"], offset)
        if "tableBlock" in block and "blocks" in block["tableBlock"]:
            _shift_page_spans(block["tableBlock"]["blocks"], offset)
        if "listBlock" in block and "blocks" in block["listBlock"]:
            _shift_page_spans(block["listBlock"]["blocks"], offset)


def merge_chunks(chunks):
    """Merge multiple Document AI response dicts into one."""
    if len(chunks) == 1:
        return chunks[0][0]

    merged = {"documentLayout": {"blocks": []}}

    for doc, page_offset in chunks:
        layout = doc.get("documentLayout", {})
        blocks = layout.get("blocks", [])
        if page_offset > 0:
            _shift_page_spans(blocks, page_offset)
        merged["documentLayout"]["blocks"].extend(blocks)

    return merged


# --- JSON output ---

def build_json(doc_dict):
    """Build the JSON output from the document layout dict."""
    return doc_dict


# --- Markdown output ---

TYPE_TO_HEADING = {
    "heading-1": "# ",
    "heading-2": "## ",
    "heading-3": "### ",
    "heading-4": "#### ",
    "heading-5": "##### ",
    "heading-6": "###### ",
}


HEADING_TYPES = set(TYPE_TO_HEADING.keys())


def _collect_all_text_blocks(blocks):
    """Recursively collect non-heading text strings from blocks for boilerplate detection."""
    texts = []
    for block in blocks:
        if "textBlock" in block:
            tb = block["textBlock"]
            text = tb.get("text", "").strip()
            block_type = tb.get("type", "paragraph")
            # Only consider non-heading text as potential boilerplate
            if text and block_type not in HEADING_TYPES:
                texts.append(text)
            if "blocks" in tb:
                texts.extend(_collect_all_text_blocks(tb["blocks"]))
        elif "listBlock" in block and "blocks" in block["listBlock"]:
            texts.extend(_collect_all_text_blocks(block["listBlock"]["blocks"]))
    return texts


def _detect_boilerplate(blocks, threshold=3):
    """Detect repeated text that appears across many pages (headers/footers/watermarks)."""
    all_texts = _collect_all_text_blocks(blocks)
    counts = Counter(all_texts)
    # Text appearing threshold+ times and shorter than 200 chars is likely boilerplate
    boilerplate = set()
    for text, count in counts.items():
        if count >= threshold and len(text) < 200:
            boilerplate.add(text)
    return boilerplate


def _blocks_to_markdown(blocks, boilerplate=None, depth=0):
    """Recursively convert document layout blocks to Markdown, skipping boilerplate."""
    if boilerplate is None:
        boilerplate = set()
    md_parts = []

    for block in blocks:
        if "textBlock" in block:
            tb = block["textBlock"]
            text = tb.get("text", "").strip()
            block_type = tb.get("type", "paragraph")

            if not text:
                if "blocks" in tb:
                    md_parts.append(_blocks_to_markdown(tb["blocks"], boilerplate, depth + 1))
                continue

            # Skip boilerplate
            if text in boilerplate:
                continue

            prefix = TYPE_TO_HEADING.get(block_type, "")
            if prefix:
                md_parts.append(f"{prefix}{text}\n")
            elif block_type == "list-item":
                md_parts.append(f"- {text}")
            else:
                md_parts.append(f"{text}\n")

            if "blocks" in tb:
                md_parts.append(_blocks_to_markdown(tb["blocks"], boilerplate, depth + 1))

        elif "tableBlock" in block:
            tb = block["tableBlock"]
            md_parts.append(_table_block_to_markdown(tb))

        elif "listBlock" in block:
            lb = block["listBlock"]
            if "blocks" in lb:
                md_parts.append(_blocks_to_markdown(lb["blocks"], boilerplate, depth))

    return "\n".join(md_parts)


def _table_block_to_markdown(table_block):
    """Convert a tableBlock to Markdown table syntax."""
    # Table blocks contain headerRows and bodyRows
    header_rows = table_block.get("headerRows", [])
    body_rows = table_block.get("bodyRows", [])

    def extract_row(row):
        cells = []
        for cell in row.get("cells", []):
            # Cell blocks contain nested blocks with text
            cell_blocks = cell.get("blocks", [])
            cell_text = _extract_text_from_blocks(cell_blocks).strip().replace("|", "\\|")
            cells.append(cell_text)
        return cells

    lines = []

    if header_rows:
        for row in header_rows:
            cells = extract_row(row)
            lines.append("| " + " | ".join(cells) + " |")
        if lines:
            col_count = len(lines[0].split("|")) - 2  # minus the empty ends
            lines.append("| " + " | ".join("---" for _ in extract_row(header_rows[0])) + " |")
    elif body_rows:
        # Use first body row as header
        cells = extract_row(body_rows[0])
        lines.append("| " + " | ".join(cells) + " |")
        lines.append("| " + " | ".join("---" for _ in cells) + " |")
        body_rows = body_rows[1:]

    for row in body_rows:
        cells = extract_row(row)
        lines.append("| " + " | ".join(cells) + " |")

    return "\n".join(lines) + "\n" if lines else ""


def _extract_text_from_blocks(blocks):
    """Recursively extract plain text from nested blocks."""
    parts = []
    for block in blocks:
        if "textBlock" in block:
            text = block["textBlock"].get("text", "")
            parts.append(text)
            if "blocks" in block["textBlock"]:
                parts.append(_extract_text_from_blocks(block["textBlock"]["blocks"]))
        elif "listBlock" in block and "blocks" in block["listBlock"]:
            parts.append(_extract_text_from_blocks(block["listBlock"]["blocks"]))
        elif "tableBlock" in block:
            parts.append("[table]")
    return " ".join(parts)


def _blocks_to_raw_text(blocks):
    """Recursively extract all text from blocks as plain text, preserving everything."""
    parts = []
    for block in blocks:
        if "textBlock" in block:
            text = block["textBlock"].get("text", "").strip()
            if text:
                parts.append(text)
            if "blocks" in block["textBlock"]:
                parts.append(_blocks_to_raw_text(block["textBlock"]["blocks"]))
        elif "tableBlock" in block:
            parts.append(_extract_text_from_blocks([block]))
        elif "listBlock" in block and "blocks" in block["listBlock"]:
            parts.append(_blocks_to_raw_text(block["listBlock"]["blocks"]))
    return "\n\n".join(p for p in parts if p)


def build_markdown(doc_dict):
    """Build clean Markdown output with boilerplate stripped."""
    layout = doc_dict.get("documentLayout", {})
    blocks = layout.get("blocks", [])

    boilerplate = _detect_boilerplate(blocks)
    clean_md = _blocks_to_markdown(blocks, boilerplate=boilerplate)
    clean_md = re.sub(r"\n{3,}", "\n\n", clean_md)

    parts = [clean_md.strip()]
    if boilerplate:
        parts.append("\n\n---\n\n*The following repeated text was automatically removed:*\n")
        for bp in sorted(boilerplate):
            parts.append(f"- {bp}")

    return "\n".join(parts)


def build_raw_text(doc_dict):
    """Build complete unprocessed text from the document layout."""
    layout = doc_dict.get("documentLayout", {})
    blocks = layout.get("blocks", [])
    return _blocks_to_raw_text(blocks)


# --- Chapter splitting ---

def _is_heading1(block):
    """Check if a top-level block is a heading-1."""
    if "textBlock" in block:
        return block["textBlock"].get("type") == "heading-1"
    return False


def split_into_chapters(blocks):
    """Split top-level blocks into chapters based on heading-1 boundaries.

    Returns list of (title, [blocks]) tuples.
    Content before the first heading-1 becomes ("Front Matter", [...]).
    """
    chapters = []
    current_title = "Front Matter"
    current_blocks = []

    for block in blocks:
        if _is_heading1(block):
            # Save previous chapter if it has content
            if current_blocks:
                chapters.append((current_title, current_blocks))
            current_title = block["textBlock"].get("text", "Untitled").strip()
            current_blocks = [block]
        else:
            current_blocks.append(block)

    # Save the last chapter
    if current_blocks:
        chapters.append((current_title, current_blocks))

    return chapters


def sanitize_filename(title, max_length=80):
    """Sanitize a string for use as a filename."""
    # Strip characters invalid in filenames
    cleaned = re.sub(r'[/\\:*?"<>|]', '', title)
    # Collapse whitespace
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    # Truncate
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length].rstrip()
    return cleaned or "Untitled"


def write_chapter_output(doc_dir, chapters, boilerplate, doc_dict):
    """Write per-chapter Markdown, raw text, and a combined index + JSON."""
    # Write full JSON
    json_path = doc_dir / "full.json"
    with open(json_path, "w") as f:
        json.dump(doc_dict, f, indent=2)
    print(f"  -> {json_path}")

    # Build index and write chapter files
    index_lines = []
    # Use the first heading-1 chapter title as the book title, if available
    book_title = None
    for title, _ in chapters:
        if title != "Front Matter":
            book_title = title
            break
    index_lines.append(f"# {book_title or 'Document'}\n")
    index_lines.append("## Table of Contents\n")

    chapter_num = 0
    for title, blocks in chapters:
        if title == "Front Matter":
            prefix = "00"
            display_name = "Front Matter"
        else:
            chapter_num += 1
            prefix = f"{chapter_num:02d}"
            display_name = title

        safe_name = sanitize_filename(display_name)
        filename = f"{prefix} - {safe_name}"

        # Write chapter markdown
        md_content = _blocks_to_markdown(blocks, boilerplate=boilerplate)
        md_content = re.sub(r"\n{3,}", "\n\n", md_content).strip()
        md_path = doc_dir / f"{filename}.md"
        with open(md_path, "w") as f:
            f.write(md_content)

        # Write chapter raw text
        raw_content = _blocks_to_raw_text(blocks)
        raw_path = doc_dir / f"{filename}.raw.txt"
        with open(raw_path, "w") as f:
            f.write(raw_content)

        # Add to index
        index_lines.append(f"{chapter_num if chapter_num else 0}. [{display_name}]({filename}.md)")

        print(f"  -> {md_path}")

    # Write index
    index_path = doc_dir / "00 - Index.md"
    with open(index_path, "w") as f:
        f.write("\n".join(index_lines))
    print(f"  -> {index_path}")


# --- Main ---

def main():
    project_id, location, processor_id = load_config()

    if len(sys.argv) > 1:
        pdf_files = []
        for arg in sys.argv[1:]:
            p = Path(arg)
            if not p.is_absolute():
                p = IMPORT_DIR / p
            if not p.exists():
                print(f"Error: File not found: {p}")
                sys.exit(1)
            pdf_files.append(p)
    else:
        pdf_files = sorted(IMPORT_DIR.glob("*.pdf"))

    if not pdf_files:
        print("No PDF files found in import/")
        sys.exit(0)

    opts = ClientOptions(api_endpoint=f"{location}-documentai.googleapis.com")
    client = documentai_v1.DocumentProcessorServiceClient(client_options=opts)
    processor_name = client.processor_path(project_id, location, processor_id)

    OUTPUT_DIR.mkdir(exist_ok=True)

    processed = []
    for pdf_path in pdf_files:
        stem = pdf_path.stem
        print(f"Processing: {pdf_path.name}...")

        try:
            chunks = process_file(pdf_path, client, processor_name)
        except Exception as e:
            print(f"  Error processing {pdf_path.name}: {e}")
            continue

        doc_dict = merge_chunks(chunks)
        blocks = doc_dict.get("documentLayout", {}).get("blocks", [])
        boilerplate = _detect_boilerplate(blocks)

        # Create document subfolder (clean reprocess if exists)
        doc_dir = OUTPUT_DIR / stem
        if doc_dir.exists():
            shutil.rmtree(doc_dir)
        doc_dir.mkdir(parents=True)

        # Check if this is a multi-chapter document
        heading1_count = sum(1 for b in blocks if _is_heading1(b))

        if heading1_count >= 3:
            # Multi-chapter: split into per-chapter files
            chapters = split_into_chapters(blocks)
            print(f"  Multi-chapter document: {len(chapters)} sections detected")
            write_chapter_output(doc_dir, chapters, boilerplate, doc_dict)
        else:
            # Short document: single-file output in subfolder
            json_path = doc_dir / f"{stem}.json"
            with open(json_path, "w") as f:
                json.dump(doc_dict, f, indent=2)

            md_path = doc_dir / f"{stem}.md"
            with open(md_path, "w") as f:
                f.write(build_markdown(doc_dict))

            raw_path = doc_dir / f"{stem}.raw.txt"
            with open(raw_path, "w") as f:
                f.write(build_raw_text(doc_dict))

            print(f"  -> {json_path}")
            print(f"  -> {md_path}")
            print(f"  -> {raw_path}")

        processed.append(stem)

    print(f"\nDone. Processed {len(processed)} file(s).")


if __name__ == "__main__":
    main()
