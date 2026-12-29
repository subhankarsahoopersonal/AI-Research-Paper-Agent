"""Query Planner + Gap Synthesizer + DOI Verifier."""

import asyncio
import json
import logging

import numpy as np

from agents.llm import FAST_MODEL, REASON_MODEL, embed_texts, generate_json
from tools.papers import canonical_paper_key, fetch_pdf_limitations, search_arxiv, search_openalex

logger = logging.getLogger(__name__)

DEFAULT_PUBLISHERS = ["ieee", "springer", "elsevier"]


async def _rerank_by_relevance(
    topic: str,
    papers: list[dict],
    max_papers: int,
    min_similarity: float = 0.58,
) -> list[dict]:
    """Scores papers against the topic using Gemini embeddings and drops off-topic noise."""
    if not papers:
        return []

    texts = [topic] + [f"{p['title']}. {p.get('abstract', '')[:800]}" for p in papers]
    try:
        vectors = await asyncio.to_thread(embed_texts, texts)
        mat = np.array(vectors, dtype=np.float32)
        if mat.ndim != 2 or mat.shape[0] != len(texts):
            return papers[:max_papers]

        norms = np.linalg.norm(mat, axis=1, keepdims=True) + 1e-10
        mat = mat / norms
        topic_vec = mat[0]
        scores = mat[1:] @ topic_vec
    except Exception as exc:
        logger.warning("Relevance reranking failed (%s); falling back to default order.", exc)
        return papers[:max_papers]

    scored = []
    for paper, score in zip(papers, scores):
        item = dict(paper)
        item["relevance_score"] = round(float(score), 4)
        scored.append(item)

    scored.sort(key=lambda p: p["relevance_score"], reverse=True)

    # Keep only genuinely on-topic papers; fall back to top 5 if topic is very niche
    filtered = [p for p in scored if p["relevance_score"] >= min_similarity]
    selected = filtered[:max_papers] if len(filtered) >= 3 else scored[: min(max_papers, 5)]
    return selected


async def run_gap_finder(
    topic: str,
    year_from: int = 2022,
    max_papers: int = 15,
    publishers: list[str] | None = None,
) -> dict:
    topic = (topic or "").strip()
    if not topic:
        return {"error": "Research topic cannot be empty."}
    max_papers = max(1, max_papers)
    active_publishers = [
        p.strip().lower()
        for p in (publishers if publishers is not None else DEFAULT_PUBLISHERS)
        if isinstance(p, str) and p.strip()
    ]

    # 1. PLAN: Expand the user's topic into 3 focused academic search queries
    plan_prompt = f"""
    You are an academic research librarian.
    Given the research topic: "{topic}"
    Generate 3 concise, distinct academic search queries (3-6 words each) covering core methods, synonyms, and recent trends.
    Return strict JSON: {{"queries": ["query 1", "query 2", "query 3"]}}
    """
    raw_plan = await asyncio.to_thread(generate_json, plan_prompt, FAST_MODEL)
    plan_data = json.loads(raw_plan)
    raw_queries = plan_data.get("queries") if isinstance(plan_data, dict) else None
    queries = (
        [q.strip() for q in raw_queries if isinstance(q, str) and q.strip()][:3]
        if isinstance(raw_queries, list)
        else []
    )
    if not queries:
        queries = [topic]

    # 2. RETRIEVE: Fetch from OpenAlex and arXiv and deduplicate by DOI/title
    seen_keys: set[str] = set()
    papers: list[dict] = []

    for q in queries:
        if active_publishers:
            # Strict publisher mode: OpenAlex only, higher per-query limit to compensate for skipping arXiv
            oa_results = await asyncio.gather(
                search_openalex(q, year_from=year_from, limit=12, publishers=active_publishers),
                return_exceptions=True,
            )
            batches = (("OpenAlex", oa_results[0]),)
        else:
            oa_results, ax_results = await asyncio.gather(
                search_openalex(q, year_from=year_from, limit=8),
                search_arxiv(q, limit=5, year_from=year_from),
                return_exceptions=True,
            )
            batches = (("OpenAlex", oa_results), ("arXiv", ax_results))

        for source_name, batch in batches:
            if isinstance(batch, Exception):
                logger.warning("%s search failed for query %r: %s", source_name, q, batch)
                continue
            for p in batch:
                if p.get("year") and p["year"] < year_from:
                    continue
                key = canonical_paper_key(p.get("doi"), p.get("title"))
                if key and key not in seen_keys and p.get("abstract"):
                    seen_keys.add(key)
                    papers.append(p)

    # Score papers semantically against the topic and drop off-topic noise
    selected = await _rerank_by_relevance(topic, papers, max_papers=max_papers)

    if not selected:
        return {"topic": topic, "queries_used": queries, "papers_analyzed": 0, "error": "No papers found."}

    # 3. ENRICH: Pull Limitations/Future Work text from top 5 papers with direct PDF links
    top_for_pdf = [
        p for p in selected
        if p.get("pdf_url") and ("pdf" in p["pdf_url"].lower() or "download" in p["pdf_url"].lower())
    ][:5]
    pdf_snippets = await asyncio.gather(
        *(fetch_pdf_limitations(p.get("pdf_url")) for p in top_for_pdf),
        return_exceptions=True,
    )
    for paper, snippet in zip(top_for_pdf, pdf_snippets):
        if isinstance(snippet, Exception):
            logger.warning("PDF extraction failed for %s: %s", paper.get("pdf_url"), snippet)
        elif isinstance(snippet, str) and snippet:
            paper["limitations_excerpt"] = snippet

    # 4. SYNTHESIZE: Single batched call to Gemini 3.8 Flash
    canonical_dois = {
        p["doi"].strip().lower(): p["doi"]
        for p in selected
        if isinstance(p.get("doi"), str) and p["doi"].strip()
    }
    synth_prompt = f"""
    You are an expert peer reviewer analyzing research literature on: "{topic}".
    Using ONLY the retrieved papers below, identify concrete, publishable research gaps.

    STRICT RULES:
    - Cite ONLY exact "doi" strings present in the input JSON. NEVER invent or alter a DOI.
    - Prefer specific technical gaps (missing datasets, scaling bottlenecks, contradictory findings, untested edge cases) over generic statements like "more research is needed".

    Return strict JSON with this exact schema:
    {{
      "comparison_matrix": [
        {{
          "doi": "exact doi from input",
          "title": "paper title",
          "year": 2024,
          "methodology": "brief summary",
          "datasets_or_domain": "what it evaluated on",
          "key_limitation": "specific limitation or open issue"
        }}
      ],
      "research_gaps": [
        {{
          "gap_title": "short specific title",
          "gap_type": "Explicit Limitation | Method-Dataset Gap | Contradiction",
          "evidence_dois": ["exact doi 1", "exact doi 2"],
          "why_it_matters": "2-3 sentence concrete justification grounded in the papers",
          "proposed_research_question": "actionable RQ a student or researcher can tackle"
        }}
      ]
    }}

    RETRIEVED PAPERS:
    {json.dumps(selected, indent=2)}
    """
    raw_synth = await asyncio.to_thread(generate_json, synth_prompt, REASON_MODEL)
    parsed_report = json.loads(raw_synth)
    if isinstance(parsed_report, dict):
        raw_report = parsed_report
    elif isinstance(parsed_report, list) and parsed_report and isinstance(parsed_report[0], dict):
        first = parsed_report[0]
        if "research_gaps" in first or "comparison_matrix" in first:
            raw_report = first
        else:
            raw_report = {"comparison_matrix": [], "research_gaps": parsed_report}
    else:
        raise ValueError(
            f"Gap synthesizer returned unexpected JSON type ({type(parsed_report).__name__})."
        )

    # 5. DETERMINISTIC VERIFIER: Strip any hallucinated DOI before returning
    dropped_citations = 0
    gaps = raw_report.get("research_gaps")
    if isinstance(gaps, list):
        verified_gaps = []
        for gap in gaps:
            if not isinstance(gap, dict):
                continue
            original = gap.get("evidence_dois")
            if not isinstance(original, list):
                original = []
            verified = []
            for d in original:
                if isinstance(d, str) and d.strip().lower() in canonical_dois:
                    verified.append(canonical_dois[d.strip().lower()])
            dropped_citations += len(original) - len(verified)
            gap["evidence_dois"] = verified
            verified_gaps.append(gap)
        raw_report["research_gaps"] = verified_gaps
    else:
        raw_report["research_gaps"] = []

    matrix = raw_report.get("comparison_matrix")
    if isinstance(matrix, list):
        verified_matrix = []
        for row in matrix:
            if not isinstance(row, dict):
                continue
            doi = row.get("doi")
            if isinstance(doi, str) and doi.strip().lower() in canonical_dois:
                row["doi"] = canonical_dois[doi.strip().lower()]
                verified_matrix.append(row)
        raw_report["comparison_matrix"] = verified_matrix
    else:
        raw_report["comparison_matrix"] = []

    return {
        "topic": topic,
        "queries_used": queries,
        "publishers_used": active_publishers,
        "papers_analyzed": len(selected),
        "dropped_hallucinated_citations": dropped_citations,
        "report": raw_report,
        "sources": [
            {
                "doi": p["doi"],
                "title": p["title"],
                "year": p["year"],
                "publisher": p.get("publisher") or ("arXiv" if p.get("source") == "arxiv" else "Other"),
                "venue": p.get("venue", ""),
                "pdf_url": p["pdf_url"],
            }
            for p in selected
        ],
    }
