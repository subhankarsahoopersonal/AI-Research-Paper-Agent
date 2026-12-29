"""Targeted academic remediation, local self-verification, and clean document export."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
import io
import json
import logging
import os
import re
from typing import Any
import uuid

from docx import Document
from docx.shared import Inches, Pt
import fitz  # PyMuPDF
import numpy as np

from agents.llm import REASON_MODEL, generate_json
from agents.plagiarism import make_minhash
from tools.papers import strip_references

logger = logging.getLogger(__name__)

MAX_STORED_SCANS = 20
_REF_HEADING_RE = re.compile(r"(?im)^\s*(?:\d+\.?\s*)?(references|bibliography|works\s+cited)\s*$")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


@dataclass
class ChunkLocation:
    chunk_index: int
    text: str
    para_index: int | None
    start_char: int
    end_char: int
    sentence_spans: list[tuple[int, int, str]]
    context_before: str = ""
    context_after: str = ""


@dataclass
class StoredScan:
    scan_id: str
    filename: str
    ext: str
    file_bytes: bytes
    raw_text: str
    body_text: str
    references_tail: str
    paragraph_texts: list[str]
    paragraph_doc_indices: list[int | None]
    chunks: list[ChunkLocation]
    scan_result: dict[str, Any]
    revisions: dict[int, dict[str, Any]] = field(default_factory=dict)


class ScanStore:
    """In-memory LRU store holding the last N plagiarism scans for instant remediation/export."""

    def __init__(self, max_items: int = MAX_STORED_SCANS) -> None:
        self._items: OrderedDict[str, StoredScan] = OrderedDict()
        self._max_items = max(1, max_items)
        self._lock = asyncio.Lock()

    async def put(self, scan: StoredScan) -> None:
        async with self._lock:
            self._items[scan.scan_id] = scan
            self._items.move_to_end(scan.scan_id)
            while len(self._items) > self._max_items:
                self._items.popitem(last=False)

    async def get(self, scan_id: str) -> StoredScan | None:
        async with self._lock:
            scan = self._items.get(scan_id)
            if scan is not None:
                self._items.move_to_end(scan_id)
            return scan


scan_store = ScanStore()


def _split_body_and_references(text: str) -> tuple[str, str]:
    matches = list(_REF_HEADING_RE.finditer(text))
    if matches:
        last_match = matches[-1]
        if last_match.start() > len(text) * 0.4:
            body = text[: last_match.start()].rstrip()
            tail = text[last_match.start() :].strip()
            return body, tail
    return text.strip(), ""


def _sentence_spans_in_text(paragraph: str, base_offset: int) -> list[tuple[int, int, str]]:
    """Splits a paragraph into sentence spans (relative to base_offset) matching split_into_chunks."""
    # Map normalized whitespace spans back to raw paragraph positions so character edits stay lossless.
    tokens_or_gaps = list(re.finditer(r"\S+", paragraph))
    if not tokens_or_gaps:
        return []

    norm_words: list[str] = []
    word_raw_bounds: list[tuple[int, int]] = []
    for m in tokens_or_gaps:
        norm_words.append(m.group(0))
        word_raw_bounds.append((m.start(), m.end()))

    normalized = " ".join(norm_words)
    raw_sentences = _SENTENCE_SPLIT_RE.split(normalized)

    spans: list[tuple[int, int, str]] = []
    word_cursor = 0
    for s in raw_sentences:
        s_clean = s.strip()
        if not s_clean:
            continue
        s_words = s_clean.split()
        count = len(s_words)
        if word_cursor + count > len(word_raw_bounds):
            break
        raw_start = base_offset + word_raw_bounds[word_cursor][0]
        raw_end = base_offset + word_raw_bounds[word_cursor + count - 1][1]
        word_cursor += count
        if count >= 6:
            spans.append((raw_start, raw_end, s_clean))
    return spans


def _build_chunks_from_paragraphs(
    paragraphs: list[tuple[int | None, int, str]],
    sentences_per_chunk: int = 3,
) -> list[ChunkLocation]:
    chunks: list[ChunkLocation] = []
    step = max(1, sentences_per_chunk - 1)

    for doc_para_idx, base_offset, para_text in paragraphs:
        sent_spans = _sentence_spans_in_text(para_text, base_offset)
        if not sent_spans:
            continue

        normalized = re.sub(r"\s+", " ", para_text).strip()
        if len(sent_spans) <= sentences_per_chunk:
            if len(normalized.split()) >= 15:
                chunks.append(
                    ChunkLocation(
                        chunk_index=len(chunks),
                        text=normalized,
                        para_index=doc_para_idx,
                        start_char=sent_spans[0][0],
                        end_char=sent_spans[-1][1],
                        sentence_spans=list(sent_spans),
                    )
                )
            continue

        for i in range(0, len(sent_spans), step):
            window = sent_spans[i : i + sentences_per_chunk]
            chunk_text = " ".join(w[2] for w in window)
            if len(chunk_text.split()) >= 15:
                ctx_before = sent_spans[i - 1][2] if i > 0 else ""
                ctx_after = (
                    sent_spans[i + sentences_per_chunk][2]
                    if i + sentences_per_chunk < len(sent_spans)
                    else ""
                )
                chunks.append(
                    ChunkLocation(
                        chunk_index=len(chunks),
                        text=chunk_text,
                        para_index=doc_para_idx,
                        start_char=window[0][0],
                        end_char=window[-1][1],
                        sentence_spans=list(window),
                        context_before=ctx_before,
                        context_after=ctx_after,
                    )
                )
            if i + sentences_per_chunk >= len(sent_spans):
                break

    return chunks[:40]


def prepare_scan_document(filename: str, file_bytes: bytes) -> StoredScan:
    """Extracts text and builds exact paragraph/character mappings for remediation & export."""
    if not filename:
        raise ValueError("Missing filename.")
    if not file_bytes:
        raise ValueError("Uploaded file is empty.")

    ext = os.path.splitext(filename)[1].lower()
    if ext not in (".pdf", ".docx", ".txt"):
        raise ValueError("Unsupported file format. Please upload .pdf, .docx, or .txt.")

    para_entries: list[tuple[int | None, int, str]] = []
    paragraph_texts: list[str] = []
    paragraph_doc_indices: list[int | None] = []

    if ext == ".txt":
        raw_text = file_bytes.decode("utf-8-sig", errors="ignore")
        normalized_newlines = raw_text.replace("\r\n", "\n")
        body_text, references_tail = _split_body_and_references(normalized_newlines)

        # Preserve exact offsets inside normalized_newlines for lossless export.
        cursor = 0
        for m in re.finditer(r"[^\n]+(?:\n(?!\s*\n)[^\n]+)*", body_text):
            p_raw = m.group(0).strip()
            if p_raw:
                para_entries.append((None, m.start(), m.group(0)))
                paragraph_texts.append(m.group(0))
                paragraph_doc_indices.append(None)
            cursor = m.end()
        _ = cursor
        raw_store_text = normalized_newlines
        clean_draft_text = strip_references(
            re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+\n", "\n", normalized_newlines))
        )

    elif ext == ".docx":
        doc = Document(io.BytesIO(file_bytes))
        non_empty = [(idx, p.text) for idx, p in enumerate(doc.paragraphs) if p.text.strip()]
        joined = "\n\n".join(text for _, text in non_empty)
        body_joined, references_tail = _split_body_and_references(joined)
        body_cutoff = len(body_joined)

        offset = 0
        for doc_idx, p_text in non_empty:
            if offset >= body_cutoff and references_tail:
                break
            para_entries.append((doc_idx, 0, p_text))
            paragraph_texts.append(p_text)
            paragraph_doc_indices.append(doc_idx)
            offset += len(p_text) + 2

        raw_store_text = joined
        body_text = body_joined
        clean_draft_text = body_joined

    else:  # .pdf
        with fitz.open(stream=file_bytes, filetype="pdf") as doc:
            raw_pdf_text = "\n".join(page.get_text("text") for page in doc)
        normalized = raw_pdf_text.replace("\r\n", "\n")
        normalized = re.sub(r"[ \t]+\n", "\n", normalized)
        normalized = re.sub(r"\n{3,}", "\n\n", normalized)
        body_text, references_tail = _split_body_and_references(normalized)

        for m in re.finditer(r"[^\n]+(?:\n(?!\s*\n)[^\n]+)*", body_text):
            p_raw = m.group(0).strip()
            if p_raw:
                para_entries.append((None, m.start(), m.group(0)))
                paragraph_texts.append(m.group(0))
                paragraph_doc_indices.append(None)

        raw_store_text = normalized
        clean_draft_text = body_text

    chunks = _build_chunks_from_paragraphs(para_entries, sentences_per_chunk=3)
    return StoredScan(
        scan_id=uuid.uuid4().hex[:12],
        filename=filename,
        ext=ext,
        file_bytes=file_bytes,
        raw_text=raw_store_text,
        body_text=clean_draft_text,
        references_tail=references_tail,
        paragraph_texts=paragraph_texts,
        paragraph_doc_indices=paragraph_doc_indices,
        chunks=chunks,
        scan_result={},
    )


def _find_shared_ngrams(text_a: str, text_b: str, n: int = 4) -> list[str]:
    tokens_a = re.findall(r"\w+", text_a.lower())
    tokens_b = re.findall(r"\w+", text_b.lower())
    if len(tokens_a) < n or len(tokens_b) < n:
        return []
    shingles_b = {" ".join(tokens_b[i : i + n]) for i in range(len(tokens_b) - n + 1)}
    found: list[str] = []
    seen: set[str] = set()
    for i in range(len(tokens_a) - n + 1):
        gram = " ".join(tokens_a[i : i + n])
        if gram in shingles_b and gram not in seen:
            seen.add(gram)
            found.append(gram)
    return found


def _local_ngram_cosine(text_a: str, text_b: str) -> float:
    """Computes local 0-API-cost cosine similarity over word 1-2 grams and char 4-grams."""
    def _features(txt: str) -> dict[str, float]:
        counts: dict[str, float] = {}
        words = re.findall(r"\w+", txt.lower())
        for w in words:
            counts[f"w1:{w}"] = counts.get(f"w1:{w}", 0.0) + 1.0
        for i in range(len(words) - 1):
            bg = f"w2:{words[i]}_{words[i + 1]}"
            counts[bg] = counts.get(bg, 0.0) + 1.4
        compact = " ".join(words)
        for i in range(max(0, len(compact) - 3)):
            cg = f"c4:{compact[i : i + 4]}"
            counts[cg] = counts.get(cg, 0.0) + 0.6
        return counts

    fa = _features(text_a)
    fb = _features(text_b)
    if not fa or not fb:
        return 0.0

    vocab = list(set(fa) | set(fb))
    va = np.array([fa.get(k, 0.0) for k in vocab], dtype=np.float32)
    vb = np.array([fb.get(k, 0.0) for k in vocab], dtype=np.float32)
    denom = float(np.linalg.norm(va) * np.linalg.norm(vb))
    if denom <= 1e-10:
        return 0.0
    return float(np.dot(va, vb) / denom)


def verify_rewrite_locally(revised_text: str, matched_excerpt: str) -> dict[str, Any]:
    """Scores a rewritten passage locally at $0 API cost using MinHash LSH + n-gram cosine."""
    mh_rev = make_minhash(revised_text)
    mh_src = make_minhash(matched_excerpt)
    lexical_sim = float(mh_rev.jaccard(mh_src)) if (mh_rev is not None and mh_src is not None) else 0.0
    ngram_cos = _local_ngram_cosine(revised_text, matched_excerpt)
    shared_4grams = _find_shared_ngrams(revised_text, matched_excerpt, n=4)

    # Combined conservative local score for before->after comparison
    combined = max(lexical_sim, ngram_cos * 0.85)
    needs_retry = lexical_sim >= 0.32 or ngram_cos >= 0.68 or len(shared_4grams) > 0
    return {
        "post_lexical_sim": round(lexical_sim, 3),
        "post_semantic_sim": round(ngram_cos, 3),
        "after_similarity": round(combined, 3),
        "remaining_shared_4grams": shared_4grams[:6],
        "needs_retry": needs_retry,
    }


def _assign_non_overlapping_targets(
    scan: StoredScan,
    target_indices: list[int],
    match_by_idx: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Prepares target passages, trimming leading sentence overlap when adjacent chunks are both targeted."""
    selected_set = set(target_indices)
    targets: list[dict[str, Any]] = []
    owned_sentences: dict[int, set[tuple[int, int]]] = {}

    for idx in sorted(target_indices):
        loc = scan.chunks[idx] if 0 <= idx < len(scan.chunks) else None
        match = match_by_idx.get(idx)
        if not loc or not match:
            continue

        para_key = loc.para_index if loc.para_index is not None else -1
        owned = owned_sentences.setdefault(para_key, set())

        # If an earlier selected chunk in the same paragraph already owns leading sentences,
        # only ask the LLM to rewrite the unowned tail sentences so export won't duplicate text.
        unowned_spans = [s for s in loc.sentence_spans if (s[0], s[1]) not in owned]
        if not unowned_spans:
            continue

        for s in unowned_spans:
            owned.add((s[0], s[1]))

        target_text = " ".join(s[2] for s in unowned_spans)
        ctx_before = loc.context_before
        if len(unowned_spans) < len(loc.sentence_spans):
            # The trimmed overlapping sentence serves as immediate context_before.
            first_owned_idx = len(loc.sentence_spans) - len(unowned_spans) - 1
            if first_owned_idx >= 0:
                ctx_before = loc.sentence_spans[first_owned_idx][2]

        targets.append({
            "chunk_index": idx,
            "original_text": target_text,
            "full_chunk_text": loc.text,
            "context_before": ctx_before,
            "context_after": loc.context_after,
            "matched_excerpt": match.get("matched_excerpt", ""),
            "matched_source": match.get("matched_source", ""),
            "matched_doi": match.get("matched_doi"),
            "before_similarity": match.get("similarity", 0.0),
            "para_index": loc.para_index,
            "start_char": unowned_spans[0][0],
            "end_char": unowned_spans[-1][1],
            "is_partial_tail": len(unowned_spans) < len(loc.sentence_spans) and (idx - 1) in selected_set,
        })
    return targets


def _build_remediation_prompt(targets: list[dict[str, Any]], intensity: str, retry_hints: dict[int, list[str]] | None = None) -> str:
    style_rule = (
        "Balanced Academic: Preserve natural scholarly register while changing sentence syntax, "
        "active/passive framing, clause order, and non-technical vocabulary."
        if intensity == "balanced"
        else "Deep Restructure: Substantially reorganize clause order, lead with mechanism or implication "
        "instead of setup, merge or split sentences cleanly, and maximize structural divergence."
    )

    items_payload = []
    for t in targets:
        entry: dict[str, Any] = {
            "chunk_index": t["chunk_index"],
            "original_text": t["original_text"],
            "context_before": t["context_before"],
            "context_after": t["context_after"],
            "avoid_source_phrasing": t["matched_excerpt"],
        }
        if retry_hints and t["chunk_index"] in retry_hints:
            entry["must_eliminate_these_4grams"] = retry_hints[t["chunk_index"]]
        items_payload.append(entry)

    return f"""
You are an expert academic manuscript editor performing surgical originality remediation.

TASK:
Rewrite ONLY the "original_text" of each item below so it expresses the exact same scientific meaning while eliminating overlap with "avoid_source_phrasing".

STRICT RULES:
1. Style: {style_rule}
2. Negative constraint: NEVER reuse phrasing, clause order, or ANY 4-word sequence from "avoid_source_phrasing" or "original_text".
3. Technical term locking: Preserve all numbers, metrics (e.g., 94.2%, N=1,305), equations, dataset/model names, acronyms (e.g., LSH, XAI, DOM), and any existing citations already present in "original_text" verbatim.
4. No fabricated citations: Do NOT invent or inject new citations ([1], (Author, Year), etc.) that were not already in "original_text".
5. Flow: Ensure the rewritten passage reads smoothly between "context_before" and "context_after" without repeating "context_before" or "context_after".

Return strict JSON:
{{
  "revisions": [
    {{
      "chunk_index": 0,
      "revised_text": "clean rewritten passage"
    }}
  ]
}}

ITEMS TO REWRITE:
{json.dumps(items_payload, indent=2)}
"""


async def remediate_scan(
    scan: StoredScan,
    intensity: str = "balanced",
    chunk_indices: list[int] | None = None,
) -> dict[str, Any]:
    """Runs 1-call batched Gemini remediation + local self-verification (+ at most 1 retry)."""
    matches = scan.scan_result.get("matches") or []
    if not matches:
        return {
            "scan_id": scan.scan_id,
            "source_format": scan.ext.lstrip("."),
            "before_flagged_percentage": float(scan.scan_result.get("flagged_percentage") or 0.0),
            "after_flagged_percentage": float(scan.scan_result.get("flagged_percentage") or 0.0),
            "retried_count": 0,
            "revisions": [],
        }

    match_by_idx = {
        m["chunk_index"]: m for m in matches if isinstance(m, dict) and isinstance(m.get("chunk_index"), int)
    }

    if chunk_indices is not None:
        requested = sorted({idx for idx in chunk_indices if idx in match_by_idx})
    else:
        requested = sorted(match_by_idx.keys())

    if not requested:
        raise ValueError("No valid flagged chunk indices were provided.")

    targets = _assign_non_overlapping_targets(scan, requested, match_by_idx)
    if not targets:
        raise ValueError("Unable to map the selected passages back to document locations.")

    # Stage 2: Batched Gemini call
    prompt = _build_remediation_prompt(targets, intensity=intensity)
    raw_json = await asyncio.to_thread(generate_json, prompt, REASON_MODEL)
    parsed = json.loads(raw_json)
    rev_list = parsed.get("revisions", []) if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])
    revised_map = {
        r["chunk_index"]: str(r.get("revised_text", "")).strip()
        for r in rev_list
        if isinstance(r, dict) and isinstance(r.get("chunk_index"), int) and str(r.get("revised_text", "")).strip()
    }

    # Stage 3: Local self-verification ($0 API cost)
    verified: dict[int, dict[str, Any]] = {}
    stubborn_targets: list[dict[str, Any]] = []
    retry_hints: dict[int, list[str]] = {}

    for t in targets:
        idx = t["chunk_index"]
        rev_text = revised_map.get(idx, t["original_text"])
        check = verify_rewrite_locally(rev_text, t["matched_excerpt"])
        verified[idx] = {**t, "revised_text": rev_text, **check}
        if check["needs_retry"]:
            stubborn_targets.append(t)
            if check["remaining_shared_4grams"]:
                retry_hints[idx] = check["remaining_shared_4grams"]

    retried_count = 0
    if stubborn_targets:
        retried_count = len(stubborn_targets)
        retry_prompt = _build_remediation_prompt(stubborn_targets, intensity="deep", retry_hints=retry_hints)
        try:
            raw_retry = await asyncio.to_thread(generate_json, retry_prompt, REASON_MODEL)
            parsed_retry = json.loads(raw_retry)
            retry_list = (
                parsed_retry.get("revisions", [])
                if isinstance(parsed_retry, dict)
                else (parsed_retry if isinstance(parsed_retry, list) else [])
            )
            for r in retry_list:
                if not isinstance(r, dict) or not isinstance(r.get("chunk_index"), int):
                    continue
                idx = r["chunk_index"]
                new_text = str(r.get("revised_text", "")).strip()
                if not new_text or idx not in verified:
                    continue
                new_check = verify_rewrite_locally(new_text, verified[idx]["matched_excerpt"])
                # Keep the retry only if it improved (or matched) the similarity score
                if new_check["after_similarity"] <= verified[idx]["after_similarity"]:
                    verified[idx].update({"revised_text": new_text, **new_check})
        except Exception as exc:
            logger.warning("Stubborn-chunk retry failed (%s); keeping first-pass revisions.", exc)

    # Persist latest revisions on the scan so export & partial per-card fixes combine seamlessly
    for idx, item in verified.items():
        scan.revisions[idx] = item

    total_chunks = max(1, int(scan.scan_result.get("draft_chunks_analyzed") or len(scan.chunks) or 1))
    still_flagged = 0
    for idx in match_by_idx:
        rev = scan.revisions.get(idx)
        if rev is None:
            still_flagged += 1
        elif rev.get("needs_retry"):
            still_flagged += 1

    before_pct = float(scan.scan_result.get("flagged_percentage") or 0.0)
    after_pct = round((still_flagged / total_chunks) * 100, 1)

    revisions_out = [
        {
            "chunk_index": idx,
            "original_text": verified[idx]["original_text"],
            "revised_text": verified[idx]["revised_text"],
            "before_similarity": verified[idx]["before_similarity"],
            "after_similarity": verified[idx]["after_similarity"],
            "post_lexical_sim": verified[idx]["post_lexical_sim"],
            "post_semantic_sim": verified[idx]["post_semantic_sim"],
            "remaining_shared_4grams": verified[idx]["remaining_shared_4grams"],
            "matched_source": verified[idx]["matched_source"],
            "matched_doi": verified[idx]["matched_doi"],
        }
        for idx in sorted(verified.keys())
    ]

    return {
        "scan_id": scan.scan_id,
        "source_format": scan.ext.lstrip("."),
        "before_flagged_percentage": before_pct,
        "after_flagged_percentage": after_pct,
        "retried_count": retried_count,
        "revisions": revisions_out,
    }


def _apply_span_edits(text: str, spans: list[tuple[int, int, str]]) -> str:
    """Applies non-overlapping (start, end, replacement) edits in reverse offset order."""
    ordered = sorted(spans, key=lambda x: (x[0], x[1]), reverse=True)
    result = text
    prev_start = len(result) + 1
    for start, end, repl in ordered:
        if end > prev_start:
            # Clamp overlapping boundary safely so text never duplicates
            end = prev_start
        if start >= end:
            continue
        result = result[:start] + repl + result[end:]
        prev_start = start
    return result


def _patch_docx_paragraph_preserving_font(paragraph: Any, new_text: str) -> None:
    """Replaces paragraph text while copying the dominant run's font styling."""
    dominant_font = None
    max_len = -1
    for run in paragraph.runs:
        if len(run.text) > max_len:
            max_len = len(run.text)
            dominant_font = {
                "name": run.font.name,
                "size": run.font.size,
                "bold": run.bold if all(r.bold for r in paragraph.runs if r.text.strip()) else None,
                "italic": run.italic if all(r.italic for r in paragraph.runs if r.text.strip()) else None,
                "color": run.font.color.rgb if run.font.color and run.font.color.rgb else None,
            }

    for run in list(paragraph.runs):
        run._element.getparent().remove(run._element)

    new_run = paragraph.add_run(new_text)
    if dominant_font:
        if dominant_font["name"]:
            new_run.font.name = dominant_font["name"]
        if dominant_font["size"]:
            new_run.font.size = dominant_font["size"]
        if dominant_font["bold"] is not None:
            new_run.bold = dominant_font["bold"]
        if dominant_font["italic"] is not None:
            new_run.italic = dominant_font["italic"]
        if dominant_font["color"]:
            new_run.font.color.rgb = dominant_font["color"]


def build_clean_text(scan: StoredScan, approved_edits: dict[int, str]) -> str:
    """Reconstructs the full cleaned manuscript text with approved edits applied."""
    spans: list[tuple[int, int, str]] = []

    if scan.ext == ".docx":
        # Reconstruct paragraph by paragraph
        by_para: dict[int, list[tuple[int, int, str]]] = {}
        for idx, new_text in approved_edits.items():
            rev = scan.revisions.get(idx)
            loc = scan.chunks[idx] if 0 <= idx < len(scan.chunks) else None
            p_idx = rev["para_index"] if rev else (loc.para_index if loc else None)
            s_char = rev["start_char"] if rev else (loc.start_char if loc else 0)
            e_char = rev["end_char"] if rev else (loc.end_char if loc else 0)
            if p_idx is not None:
                by_para.setdefault(p_idx, []).append((s_char, e_char, new_text.strip()))

        doc = Document(io.BytesIO(scan.file_bytes))
        paras = []
        for idx, p in enumerate(doc.paragraphs):
            if idx in by_para:
                paras.append(_apply_span_edits(p.text, by_para[idx]))
            elif p.text.strip():
                paras.append(p.text)
        return "\n\n".join(paras)

    for idx, new_text in approved_edits.items():
        rev = scan.revisions.get(idx)
        loc = scan.chunks[idx] if 0 <= idx < len(scan.chunks) else None
        if rev:
            spans.append((rev["start_char"], rev["end_char"], new_text.strip()))
        elif loc:
            spans.append((loc.start_char, loc.end_char, new_text.strip()))

    return _apply_span_edits(scan.raw_text, spans)


def export_clean_document(
    scan: StoredScan,
    approved_edits: dict[int, str],
    export_format: str = "docx",
) -> tuple[bytes, str, str]:
    """Returns (file_bytes, media_type, download_filename) for the cleaned document."""
    stem = os.path.splitext(scan.filename)[0] or "manuscript"
    fmt = export_format.lower().strip()

    if fmt in ("txt", "md"):
        clean_str = build_clean_text(scan, approved_edits)
        media = "text/markdown; charset=utf-8" if fmt == "md" else "text/plain; charset=utf-8"
        return clean_str.encode("utf-8"), media, f"{stem}_cleaned.{fmt}"

    if fmt == "docx":
        if scan.ext == ".docx":
            doc = Document(io.BytesIO(scan.file_bytes))
            by_para: dict[int, list[tuple[int, int, str]]] = {}
            for idx, new_text in approved_edits.items():
                rev = scan.revisions.get(idx)
                loc = scan.chunks[idx] if 0 <= idx < len(scan.chunks) else None
                p_idx = rev["para_index"] if rev else (loc.para_index if loc else None)
                s_char = rev["start_char"] if rev else (loc.start_char if loc else 0)
                e_char = rev["end_char"] if rev else (loc.end_char if loc else 0)
                if p_idx is not None and 0 <= p_idx < len(doc.paragraphs):
                    by_para.setdefault(p_idx, []).append((s_char, e_char, new_text.strip()))

            for p_idx, p_spans in by_para.items():
                updated = _apply_span_edits(doc.paragraphs[p_idx].text, p_spans)
                _patch_docx_paragraph_preserving_font(doc.paragraphs[p_idx], updated)
        else:
            # Reconstruct a clean, editable .docx for .pdf or .txt uploads
            clean_str = build_clean_text(scan, approved_edits)
            doc = Document()
            for section in doc.sections:
                section.top_margin = Inches(1.0)
                section.bottom_margin = Inches(1.0)
                section.left_margin = Inches(1.0)
                section.right_margin = Inches(1.0)

            normal_style = doc.styles["Normal"]
            normal_style.font.name = "Georgia"
            normal_style.font.size = Pt(11)

            for block in re.split(r"\n\s*\n+", clean_str):
                trimmed = block.strip()
                if not trimmed:
                    continue
                if _REF_HEADING_RE.match(trimmed):
                    doc.add_heading(trimmed, level=2)
                else:
                    p = doc.add_paragraph(re.sub(r"\s+", " ", trimmed))
                    p.paragraph_format.space_after = Pt(8)

        buf = io.BytesIO()
        doc.save(buf)
        return (
            buf.getvalue(),
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            f"{stem}_cleaned.docx",
        )

    raise ValueError(f"Unsupported export format: {export_format}")
