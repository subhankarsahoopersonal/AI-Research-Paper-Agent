"""Typed tool declarations and compact JSON wrappers for the research agent.

Every tool catches exceptions and returns compact JSON ({"ok": bool, ...})
instead of raising or dumping full raw abstracts into the LLM context.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
from typing import Any

from datasketch import MinHashLSH
from google.genai import types
import numpy as np

from agents.gap_agent import _rerank_by_relevance
from agents.llm import embed_texts
from agents.plagiarism import (
    MAX_EMBED_ITEMS,
    _sample_ref_chunks_round_robin,
    _verify_semantic_candidates,
    cosine_sim_matrix,
    make_minhash,
    split_into_chunks,
)
from agents.state import SessionState
from tools.papers import (
    canonical_paper_key,
    fetch_pdf_limitations,
    search_arxiv,
    search_openalex,
)

logger = logging.getLogger(__name__)


def _truncate(text: str | None, limit: int = 240) -> str:
    cleaned = " ".join((text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def _compact_paper(paper: dict, snippet_chars: int = 240) -> dict:
    return {
        "key": paper.get("canonical_key") or canonical_paper_key(paper.get("doi"), paper.get("title")),
        "doi": paper.get("doi"),
        "title": paper.get("title") or "Untitled",
        "year": paper.get("year"),
        "citations": paper.get("citations", 0),
        "has_pdf": bool(paper.get("pdf_url")),
        "relevance_score": paper.get("relevance_score"),
        "has_limitations_excerpt": bool(paper.get("limitations_excerpt")),
        "snippet": _truncate(paper.get("abstract"), snippet_chars),
    }


@dataclass
class ToolBudget:
    """Per-turn tool execution caps to protect rate limits and latency."""

    max_literature_searches: int = 2
    max_pdf_reads: int = 3
    max_embedding_scans: int = 1
    literature_searches_used: int = 0
    pdf_reads_used: int = 0
    embedding_scans_used: int = 0
    tool_calls_used: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "literature_searches": {
                "used": self.literature_searches_used,
                "max": self.max_literature_searches,
            },
            "pdf_reads": {
                "used": self.pdf_reads_used,
                "max": self.max_pdf_reads,
            },
            "embedding_scans": {
                "used": self.embedding_scans_used,
                "max": self.max_embedding_scans,
            },
            "by_tool": dict(self.tool_calls_used),
        }


def get_gemini_tools() -> list[types.Tool]:
    """Builds FunctionDeclaration schemas for google-genai tool calling."""
    declarations = [
        types.FunctionDeclaration(
            name="search_literature",
            description=(
                "Search OpenAlex and/or arXiv for academic papers on a concise query (3-6 words). "
                "Deduplicates and saves results into session memory, returning compact paper summaries."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Concise academic search query (3-6 words).",
                    },
                    "year_from": {
                        "type": "integer",
                        "description": "Earliest publication year to include (default 2022).",
                    },
                    "source": {
                        "type": "string",
                        "enum": ["both", "openalex", "arxiv"],
                        "description": "Literature index to query (default 'both').",
                    },
                    "limit_per_source": {
                        "type": "integer",
                        "description": "Max results per source between 1 and 8 (default 5).",
                    },
                },
                "required": ["query"],
            },
        ),
        types.FunctionDeclaration(
            name="rerank_stored_papers",
            description=(
                "Semantically rank papers already stored in session memory against a topic using "
                "embeddings, returning the most relevant papers."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "topic": {
                        "type": "string",
                        "description": "Research topic or question to rank stored papers against.",
                    },
                    "max_papers": {
                        "type": "integer",
                        "description": "Number of top papers to return (1-15, default 8).",
                    },
                    "min_similarity": {
                        "type": "number",
                        "description": "Minimum cosine similarity threshold (default 0.58).",
                    },
                },
                "required": ["topic"],
            },
        ),
        types.FunctionDeclaration(
            name="read_paper_limitations",
            description=(
                "Download and extract the Limitations, Future Work, or Conclusion section from an "
                "open-access PDF of a paper already stored in session memory."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "paper_key_or_doi": {
                        "type": "string",
                        "description": "Canonical key, DOI URL, or exact title substring of a stored paper.",
                    },
                },
                "required": ["paper_key_or_doi"],
            },
        ),
        types.FunctionDeclaration(
            name="inspect_draft_info",
            description=(
                "Inspect the manuscript draft attached to the current session (filename, total chunks, "
                "and short previews for a range of chunks)."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "start_index": {
                        "type": "integer",
                        "description": "0-based starting chunk index (default 0).",
                    },
                    "count": {
                        "type": "integer",
                        "description": "Number of chunk previews to return (1-10, default 5).",
                    },
                },
            },
        ),
        types.FunctionDeclaration(
            name="scan_draft_lexical",
            description=(
                "Run MinHash LSH lexical overlap detection comparing the session's uploaded draft chunks "
                "against abstracts of stored reference papers."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "lexical_threshold": {
                        "type": "number",
                        "description": "Jaccard similarity threshold in (0, 1] (default 0.40).",
                    },
                    "max_chunks": {
                        "type": "integer",
                        "description": "Max draft chunks to scan (1-40, default 40).",
                    },
                },
            },
        ),
        types.FunctionDeclaration(
            name="scan_draft_semantic",
            description=(
                "Run Gemini embedding cosine similarity and optional LLM paraphrase verification between "
                "the uploaded draft and stored reference paper abstracts."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "semantic_threshold": {
                        "type": "number",
                        "description": "Cosine similarity threshold in (0, 1] (default 0.80).",
                    },
                    "exclude_chunk_indices": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "Chunk indices already flagged by lexical scan to skip.",
                    },
                    "verify_with_judge": {
                        "type": "boolean",
                        "description": "Run fast reviewer model to separate paraphrases from original work (default true).",
                    },
                },
            },
        ),
        types.FunctionDeclaration(
            name="verify_report_citations",
            description=(
                "Verify a list of DOIs or paper identifiers against papers actually retrieved in session "
                "memory before writing your final response."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "dois": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of DOI URLs or paper keys to verify.",
                    },
                },
                "required": ["dois"],
            },
        ),
    ]
    return [types.Tool(function_declarations=declarations)]


async def _tool_search_literature(
    session: SessionState,
    args: dict[str, Any],
) -> dict[str, Any]:
    query = str(args.get("query") or "").strip()
    if len(query) < 2:
        return {"ok": False, "error": "Query must be at least 2 characters."}

    year_from = int(args.get("year_from") or 2022)
    year_from = max(1990, min(2026, year_from))
    source = str(args.get("source") or "both").strip().lower()
    if source not in ("both", "openalex", "arxiv"):
        source = "both"
    limit = int(args.get("limit_per_source") or 5)
    limit = max(1, min(8, limit))

    tasks: list[tuple[str, Any]] = []
    if source in ("both", "openalex"):
        tasks.append(("OpenAlex", search_openalex(query, year_from=year_from, limit=limit)))
    if source in ("both", "arxiv"):
        tasks.append(("arXiv", search_arxiv(query, limit=limit, year_from=year_from)))

    results = await asyncio.gather(*(t[1] for t in tasks), return_exceptions=True)

    warnings: list[str] = []
    fresh_papers: list[dict] = []
    seen_batch: set[str] = set()

    for (src_name, _), batch in zip(tasks, results):
        if isinstance(batch, Exception):
            warnings.append(f"{src_name} failed: {batch}")
            continue
        for p in batch:
            if p.get("year") and p["year"] < year_from:
                continue
            if not p.get("abstract"):
                continue
            key = canonical_paper_key(p.get("doi"), p.get("title"))
            if not key or key in seen_batch:
                continue
            seen_batch.add(key)
            fresh_papers.append(p)

    added_count, total_count = session.add_papers(fresh_papers)
    compact_list = [_compact_paper(p, snippet_chars=220) for p in fresh_papers[:10]]

    if not fresh_papers and warnings:
        return {
            "ok": False,
            "query": query,
            "error": "; ".join(warnings),
            "total_stored_papers": total_count,
        }

    return {
        "ok": True,
        "query": query,
        "returned_count": len(fresh_papers),
        "added_count": added_count,
        "total_stored_papers": total_count,
        "warnings": warnings,
        "papers": compact_list,
    }


async def _tool_rerank_stored_papers(
    session: SessionState,
    args: dict[str, Any],
) -> dict[str, Any]:
    topic = str(args.get("topic") or "").strip()
    if len(topic) < 3:
        return {"ok": False, "error": "Topic must be at least 3 characters."}
    if not session.papers_by_key:
        return {"ok": False, "error": "No papers stored in session yet. Call search_literature first."}

    max_papers = max(1, min(15, int(args.get("max_papers") or 8)))
    min_sim = float(args.get("min_similarity") if args.get("min_similarity") is not None else 0.58)
    min_sim = max(0.1, min(0.99, min_sim))

    candidates = list(session.papers_by_key.values())
    ranked = await _rerank_by_relevance(
        topic,
        candidates,
        max_papers=max_papers,
        min_similarity=min_sim,
    )
    session.add_papers(ranked)
    return {
        "ok": True,
        "topic": topic,
        "total_stored_papers": len(session.papers_by_key),
        "ranked_count": len(ranked),
        "papers": [_compact_paper(p, snippet_chars=220) for p in ranked],
    }


def _find_paper_in_session(session: SessionState, identifier: str) -> dict | None:
    ident = (identifier or "").strip()
    if not ident:
        return None
    norm_key = canonical_paper_key(ident, ident)
    if norm_key in session.papers_by_key:
        return session.papers_by_key[norm_key]

    ident_lower = ident.lower()
    for key, paper in session.papers_by_key.items():
        doi = (paper.get("doi") or "").lower()
        title = (paper.get("title") or "").lower()
        if ident_lower == key or ident_lower == doi or (doi and ident_lower in doi):
            return paper
        if title and ident_lower in title:
            return paper
    return None


async def _tool_read_paper_limitations(
    session: SessionState,
    args: dict[str, Any],
) -> dict[str, Any]:
    identifier = str(args.get("paper_key_or_doi") or "").strip()
    if not identifier:
        return {"ok": False, "error": "paper_key_or_doi is required."}

    paper = _find_paper_in_session(session, identifier)
    if paper is None:
        return {
            "ok": False,
            "error": f"Paper '{identifier}' not found in session memory. Call search_literature first.",
        }

    cached = paper.get("limitations_excerpt")
    if cached:
        return {
            "ok": True,
            "cached": True,
            "doi": paper.get("doi"),
            "title": paper.get("title"),
            "excerpt": _truncate(cached, 1800),
        }

    pdf_url = paper.get("pdf_url")
    if not pdf_url:
        return {
            "ok": False,
            "doi": paper.get("doi"),
            "title": paper.get("title"),
            "error": "No open-access PDF URL available for this paper.",
        }

    snippet = await fetch_pdf_limitations(pdf_url, max_chars=2400)
    if not snippet:
        return {
            "ok": False,
            "doi": paper.get("doi"),
            "title": paper.get("title"),
            "error": "Could not download or extract text from the PDF.",
        }

    paper["limitations_excerpt"] = snippet
    session.add_papers([paper])
    return {
        "ok": True,
        "cached": False,
        "doi": paper.get("doi"),
        "title": paper.get("title"),
        "excerpt": _truncate(snippet, 1800),
    }


async def _tool_inspect_draft_info(
    session: SessionState,
    args: dict[str, Any],
) -> dict[str, Any]:
    if not session.draft_chunks:
        return {
            "ok": False,
            "error": "No manuscript draft is attached to this session.",
        }

    total = len(session.draft_chunks)
    start = max(0, min(total - 1, int(args.get("start_index") or 0)))
    count = max(1, min(10, int(args.get("count") or 5)))
    end = min(total, start + count)

    previews = [
        {
            "chunk_index": i,
            "word_count": len(session.draft_chunks[i].split()),
            "preview": _truncate(session.draft_chunks[i], 220),
        }
        for i in range(start, end)
    ]
    return {
        "ok": True,
        "filename": session.draft_filename or "draft",
        "total_chunks": total,
        "range": [start, end - 1],
        "chunks": previews,
    }


def _build_ref_chunks(session: SessionState) -> list[dict]:
    ref_chunks: list[dict] = []
    for paper in session.papers_by_key.values():
        abstract = paper.get("abstract") or ""
        if not abstract:
            continue
        for ch in split_into_chunks(abstract, sentences_per_chunk=3):
            ref_chunks.append(
                {
                    "doi": paper.get("doi"),
                    "title": paper.get("title") or "Untitled",
                    "text": ch,
                    "full_abstract": abstract,
                }
            )
    return ref_chunks


async def _tool_scan_draft_lexical(
    session: SessionState,
    args: dict[str, Any],
) -> dict[str, Any]:
    if not session.draft_chunks:
        return {"ok": False, "error": "No manuscript draft is attached to this session."}
    if not session.papers_by_key:
        return {"ok": False, "error": "No reference papers stored in session. Call search_literature first."}

    threshold = float(args.get("lexical_threshold") if args.get("lexical_threshold") is not None else 0.40)
    if not (0.0 < threshold <= 1.0):
        return {"ok": False, "error": "lexical_threshold must be in (0.0, 1.0]."}

    max_chunks = max(1, min(40, int(args.get("max_chunks") or 40)))
    draft_chunks = session.draft_chunks[:max_chunks]
    ref_chunks = _build_ref_chunks(session)
    if not ref_chunks:
        return {"ok": False, "error": "Stored papers have no extractable abstracts."}

    lsh = MinHashLSH(threshold=threshold, num_perm=128)
    ref_mh_map: dict[str, tuple[dict, Any]] = {}
    for idx, ref in enumerate(ref_chunks):
        mh = make_minhash(ref["text"])
        if mh is None:
            continue
        key = f"r_{idx}"
        lsh.insert(key, mh)
        ref_mh_map[key] = (ref, mh)

    matches: list[dict] = []
    for i, chunk in enumerate(draft_chunks):
        q_mh = make_minhash(chunk)
        if q_mh is None:
            continue
        best_score, best_ref = 0.0, None
        for key in lsh.query(q_mh):
            ref, r_mh = ref_mh_map[key]
            score = q_mh.jaccard(r_mh)
            if score > best_score:
                best_score, best_ref = score, ref
        if best_ref and best_score >= threshold:
            matches.append(
                {
                    "chunk_index": i,
                    "similarity": round(float(best_score), 3),
                    "matched_title": best_ref["title"],
                    "matched_doi": best_ref["doi"],
                    "draft_snippet": _truncate(chunk, 180),
                    "source_snippet": _truncate(best_ref["text"], 180),
                }
            )

    return {
        "ok": True,
        "chunks_scanned": len(draft_chunks),
        "reference_papers_checked": len(session.papers_by_key),
        "matches_count": len(matches),
        "matches": matches[:12],
    }


async def _tool_scan_draft_semantic(
    session: SessionState,
    args: dict[str, Any],
) -> dict[str, Any]:
    if not session.draft_chunks:
        return {"ok": False, "error": "No manuscript draft is attached to this session."}
    if not session.papers_by_key:
        return {"ok": False, "error": "No reference papers stored in session. Call search_literature first."}

    threshold = float(args.get("semantic_threshold") if args.get("semantic_threshold") is not None else 0.80)
    if not (0.0 < threshold <= 1.0):
        return {"ok": False, "error": "semantic_threshold must be in (0.0, 1.0]."}

    raw_exclude = args.get("exclude_chunk_indices") or []
    excluded = {int(x) for x in raw_exclude if isinstance(x, (int, float))}
    verify_with_judge = bool(args.get("verify_with_judge", True))

    draft_chunks = session.draft_chunks[:40]
    remaining_indices = [i for i in range(len(draft_chunks)) if i not in excluded][:30]
    if not remaining_indices:
        return {
            "ok": True,
            "chunks_scanned": 0,
            "confirmed_paraphrases": [],
            "related_citations": [],
            "note": "All draft chunks were already excluded or flagged.",
        }

    ref_chunks = _build_ref_chunks(session)
    if not ref_chunks:
        return {"ok": False, "error": "Stored papers have no extractable abstracts."}

    ref_budget = max(10, MAX_EMBED_ITEMS - len(remaining_indices))
    sampled_refs = _sample_ref_chunks_round_robin(ref_chunks, max_chunks=ref_budget)
    draft_texts = [draft_chunks[i] for i in remaining_indices]
    ref_texts = [r["text"] for r in sampled_refs]

    all_vecs = np.array(
        await asyncio.to_thread(
            embed_texts,
            draft_texts + ref_texts,
            task_type="SEMANTIC_SIMILARITY",
        ),
        dtype=np.float32,
    )
    if all_vecs.ndim != 2 or all_vecs.shape[0] != len(draft_texts) + len(ref_texts):
        return {"ok": False, "error": "Embedding vector shape mismatch."}

    draft_vecs = all_vecs[: len(draft_texts)]
    ref_vecs = all_vecs[len(draft_texts) :]
    sim_matrix = cosine_sim_matrix(draft_vecs, ref_vecs)

    candidates: list[dict] = []
    for row_idx, chunk_idx in enumerate(remaining_indices):
        best_col = int(np.argmax(sim_matrix[row_idx]))
        best_sim = float(sim_matrix[row_idx, best_col])
        if best_sim >= threshold:
            ref = sampled_refs[best_col]
            candidates.append(
                {
                    "chunk_index": chunk_idx,
                    "match_type": "semantic_paraphrase",
                    "similarity": round(best_sim, 3),
                    "draft_excerpt": draft_chunks[chunk_idx],
                    "matched_source": ref["title"],
                    "matched_doi": ref["doi"],
                    "matched_excerpt": ref["text"],
                    "full_abstract": ref.get("full_abstract", ref["text"]),
                }
            )

    if verify_with_judge and candidates:
        confirmed, related = await _verify_semantic_candidates(candidates)
    else:
        confirmed = [{k: v for k, v in c.items() if k != "full_abstract"} for c in candidates]
        related = []

    def _compact_match(item: dict) -> dict:
        return {
            "chunk_index": item.get("chunk_index"),
            "similarity": item.get("similarity"),
            "matched_title": item.get("matched_source"),
            "matched_doi": item.get("matched_doi"),
            "reason": item.get("reason", ""),
            "draft_snippet": _truncate(item.get("draft_excerpt"), 180),
            "source_snippet": _truncate(item.get("matched_excerpt"), 180),
        }

    return {
        "ok": True,
        "chunks_scanned": len(remaining_indices),
        "reference_chunks_sampled": len(sampled_refs),
        "confirmed_paraphrases_count": len(confirmed),
        "related_citations_count": len(related),
        "confirmed_paraphrases": [_compact_match(c) for c in confirmed[:10]],
        "related_citations": [_compact_match(r) for r in related[:10]],
    }


async def _tool_verify_report_citations(
    session: SessionState,
    args: dict[str, Any],
) -> dict[str, Any]:
    raw_dois = args.get("dois")
    if not isinstance(raw_dois, list) or not raw_dois:
        return {"ok": False, "error": "Provide a non-empty list of DOI or paper key strings in 'dois'."}

    canonical_doi_map: dict[str, str] = {}
    for key, paper in session.papers_by_key.items():
        doi = paper.get("doi")
        if isinstance(doi, str) and doi.strip():
            canonical_doi_map[doi.strip().lower()] = doi
            canonical_doi_map[canonical_paper_key(doi, paper.get("title"))] = doi
        canonical_doi_map[key.lower()] = doi or key

    verified: list[str] = []
    invalid: list[str] = []
    for item in raw_dois:
        if not isinstance(item, str) or not item.strip():
            continue
        cleaned = item.strip()
        lowered = cleaned.lower()
        norm_key = canonical_paper_key(cleaned, cleaned)
        match = canonical_doi_map.get(lowered) or canonical_doi_map.get(norm_key)
        if match:
            verified.append(match)
        else:
            invalid.append(cleaned)

    available_sample = [
        p["doi"]
        for p in session.papers_by_key.values()
        if isinstance(p.get("doi"), str) and p["doi"].strip()
    ][:15]

    return {
        "ok": True,
        "all_valid": len(invalid) == 0 and len(verified) > 0,
        "verified_dois": verified,
        "invalid_dois": invalid,
        "stored_papers_count": len(session.papers_by_key),
        "available_dois_sample": available_sample,
    }


_TOOL_HANDLERS = {
    "search_literature": _tool_search_literature,
    "rerank_stored_papers": _tool_rerank_stored_papers,
    "read_paper_limitations": _tool_read_paper_limitations,
    "inspect_draft_info": _tool_inspect_draft_info,
    "scan_draft_lexical": _tool_scan_draft_lexical,
    "scan_draft_semantic": _tool_scan_draft_semantic,
    "verify_report_citations": _tool_verify_report_citations,
}


async def execute_tool(
    name: str,
    args: dict[str, Any] | None,
    session: SessionState,
    budget: ToolBudget,
) -> dict[str, Any]:
    """Executes a registered tool with budget enforcement and exception safety."""
    handler = _TOOL_HANDLERS.get(name)
    if handler is None:
        return {"ok": False, "error": f"Unknown tool '{name}'."}

    # Enforce per-turn caps before running
    if name == "search_literature":
        if budget.literature_searches_used >= budget.max_literature_searches:
            return {
                "ok": False,
                "cap_reached": True,
                "error": (
                    f"Per-turn cap of {budget.max_literature_searches} literature searches reached. "
                    "Use papers already stored in session memory."
                ),
            }
        budget.literature_searches_used += 1
    elif name == "read_paper_limitations":
        if budget.pdf_reads_used >= budget.max_pdf_reads:
            return {
                "ok": False,
                "cap_reached": True,
                "error": (
                    f"Per-turn cap of {budget.max_pdf_reads} PDF reads reached. "
                    "Synthesize using the abstracts and excerpts already retrieved."
                ),
            }
        budget.pdf_reads_used += 1
    elif name in ("scan_draft_semantic", "rerank_stored_papers"):
        if budget.embedding_scans_used >= budget.max_embedding_scans:
            return {
                "ok": False,
                "cap_reached": True,
                "error": (
                    f"Per-turn cap of {budget.max_embedding_scans} embedding scan reached. "
                    "Proceed with lexical results or already-ranked papers."
                ),
            }
        budget.embedding_scans_used += 1

    budget.tool_calls_used[name] = budget.tool_calls_used.get(name, 0) + 1

    try:
        safe_args = args if isinstance(args, dict) else {}
        return await handler(session, safe_args)
    except Exception as exc:
        logger.exception("Tool %s failed unexpectedly", name)
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
