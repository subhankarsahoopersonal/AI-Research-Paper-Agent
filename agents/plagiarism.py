"""MinHash LSH (exact) + Gemini Embeddings (paraphrase)."""

import asyncio
import json
import logging
import re

import numpy as np
from datasketch import MinHash, MinHashLSH

from agents.llm import FAST_MODEL, embed_texts, generate_json
from tools.papers import canonical_paper_key, search_arxiv, search_openalex

logger = logging.getLogger(__name__)

MAX_EMBED_ITEMS = 85  # Leaves headroom under Gemini Free Tier's 100 items/min cap


def split_into_chunks(text: str, sentences_per_chunk: int = 3) -> list[str]:
    if not text:
        return []
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n+", text) if p.strip()]
    chunks: list[str] = []

    for para in paragraphs:
        normalized = re.sub(r"\s+", " ", para)
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", normalized) if len(s.strip().split()) >= 6]
        if not sentences:
            continue
        if len(sentences) <= sentences_per_chunk:
            if len(normalized.split()) >= 15:
                chunks.append(normalized)
            continue
        step = max(1, sentences_per_chunk - 1)
        for i in range(0, len(sentences), step):
            chunk = " ".join(sentences[i : i + sentences_per_chunk])
            if len(chunk.split()) >= 15:
                chunks.append(chunk)
            if i + sentences_per_chunk >= len(sentences):
                break
    return chunks


def make_minhash(text: str, k: int = 5, num_perm: int = 128) -> MinHash | None:
    tokens = re.findall(r"\w+", text.lower())
    if not tokens:
        return None
    m = MinHash(num_perm=num_perm)
    shingles = [" ".join(tokens[i : i + k]) for i in range(max(1, len(tokens) - k + 1))]
    for s in shingles:
        m.update(s.encode("utf-8"))
    return m


def cosine_sim_matrix(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    a_norm = a / (np.linalg.norm(a, axis=1, keepdims=True) + 1e-10)
    b_norm = b / (np.linalg.norm(b, axis=1, keepdims=True) + 1e-10)
    return np.dot(a_norm, b_norm.T)


def _sample_ref_chunks_round_robin(ref_chunks: list[dict], max_chunks: int = 120) -> list[dict]:
    """Samples up to max_chunks evenly across reference papers."""
    if len(ref_chunks) <= max_chunks:
        return ref_chunks

    grouped: dict[str, list[dict]] = {}
    for ch in ref_chunks:
        grouped.setdefault(ch["doi"] or ch["title"], []).append(ch)

    buckets = list(grouped.values())
    sampled: list[dict] = []
    depth = 0
    while len(sampled) < max_chunks:
        added = False
        for bucket in buckets:
            if depth < len(bucket):
                sampled.append(bucket[depth])
                added = True
                if len(sampled) >= max_chunks:
                    break
        if not added:
            break
        depth += 1
    return sampled


async def _verify_semantic_candidates(candidates: list[dict]) -> tuple[list[dict], list[dict]]:
    """Uses one batched FAST_MODEL call to separate real paraphrases from same-topic original writing."""
    if not candidates:
        return [], []

    payload = [
        {
            "id": idx,
            "draft_excerpt": c["draft_excerpt"],
            "source_title": c["matched_source"],
            "source_abstract": c.get("full_abstract", c["matched_excerpt"]),
        }
        for idx, c in enumerate(candidates)
    ]

    judge_prompt = f"""
    You are an academic integrity reviewer distinguishing paraphrase plagiarism from independent writing on the same topic.
    For each pair below, classify as:
    - "paraphrase_plagiarism": The draft rewords the same core claims, argument structure, or specific findings from the source without contributing substantially distinct technical details.
    - "same_topic_original": Both discuss the same research domain/topic, but the draft proposes distinct technical details, architecture, or claims not present in the source excerpt.

    Return strict JSON:
    {{
      "verdicts": [
        {{
          "id": 0,
          "verdict": "paraphrase_plagiarism | same_topic_original",
          "reason": "1-sentence explanation comparing specific claims"
        }}
      ]
    }}

    PAIRS:
    {json.dumps(payload, indent=2)}
    """

    try:
        result = json.loads(await asyncio.to_thread(generate_json, judge_prompt, FAST_MODEL))
        raw_verdicts = result.get("verdicts", []) if isinstance(result, dict) else []
        verdict_map = {
            v["id"]: v for v in raw_verdicts if isinstance(v, dict) and "id" in v
        }
    except Exception as exc:
        logger.warning("Semantic judge failed (%s); keeping raw embedding matches.", exc)
        return [{k: v for k, v in c.items() if k != "full_abstract"} for c in candidates], []

    confirmed_plagiarism: list[dict] = []
    related_citations: list[dict] = []

    for idx, cand in enumerate(candidates):
        verdict_info = verdict_map.get(idx, {})
        verdict = verdict_info.get("verdict", "paraphrase_plagiarism")
        enriched = {k: v for k, v in cand.items() if k != "full_abstract"}
        enriched["reason"] = verdict_info.get("reason", "")
        if verdict == "paraphrase_plagiarism":
            confirmed_plagiarism.append(enriched)
        else:
            enriched["match_type"] = "related_citation_suggestion"
            related_citations.append(enriched)

    return confirmed_plagiarism, related_citations


async def run_plagiarism_check(
    draft_text: str,
    lexical_threshold: float = 0.40,
    semantic_threshold: float = 0.80,
) -> dict:
    if not (0.0 < lexical_threshold <= 1.0):
        raise ValueError("lexical_threshold must be in (0.0, 1.0].")
    if not (0.0 < semantic_threshold <= 1.0):
        raise ValueError("semantic_threshold must be in (0.0, 1.0].")

    draft_chunks = split_into_chunks(draft_text)[:40]  # Cap chunks for fast beta testing
    if not draft_chunks:
        return {"error": "Draft text is too short to analyze."}

    # 1. Extract search queries from the beginning of the manuscript
    kw_prompt = f"""
    Extract 3 short academic search queries (4-6 words each) representing the exact topic and methods of this draft excerpt.
    Return strict JSON: {{"queries": ["q1", "q2", "q3"]}}

    DRAFT EXCERPT:
    {draft_text[:3000]}
    """
    raw_kw = await asyncio.to_thread(generate_json, kw_prompt, FAST_MODEL)
    kw_data = json.loads(raw_kw)
    raw_queries = kw_data.get("queries") if isinstance(kw_data, dict) else None
    queries = (
        [q.strip() for q in raw_queries if isinstance(q, str) and q.strip()][:3]
        if isinstance(raw_queries, list)
        else []
    )
    if not queries:
        fallback_q = " ".join(re.findall(r"[A-Za-z0-9]+", draft_chunks[0])[:6])
        queries = [fallback_q] if fallback_q else []

    # 2. Fetch candidate reference abstracts from OpenAlex & arXiv
    ref_chunks: list[dict] = []
    seen_keys: set[str] = set()

    for q in queries:
        oa, ax = await asyncio.gather(
            search_openalex(q, year_from=2018, limit=8),
            search_arxiv(q, limit=5, year_from=2018),
            return_exceptions=True,
        )
        for source_name, batch in (("OpenAlex", oa), ("arXiv", ax)):
            if isinstance(batch, Exception):
                logger.warning("%s search failed for query %r: %s", source_name, q, batch)
                continue
            for p in batch:
                key = canonical_paper_key(p.get("doi"), p.get("title"))
                if not key or key in seen_keys or not p.get("abstract"):
                    continue
                seen_keys.add(key)
                for ch in split_into_chunks(p["abstract"], sentences_per_chunk=3):
                    ref_chunks.append({
                        "doi": p.get("doi"),
                        "title": p.get("title") or "Untitled",
                        "text": ch,
                        "full_abstract": p["abstract"],
                    })

    if not ref_chunks:
        return {
            "queries_used": queries,
            "draft_chunks_analyzed": len(draft_chunks),
            "reference_papers_checked": len(seen_keys),
            "flagged_percentage": 0.0,
            "matches": [],
            "related_citations": [],
            "note": "No matching open-access papers found.",
        }

    # 3. TIER 1: Exact & Near-Copy Detection via MinHash LSH
    lsh = MinHashLSH(threshold=lexical_threshold, num_perm=128)
    ref_mh_map = {}
    for idx, ref in enumerate(ref_chunks):
        mh = make_minhash(ref["text"])
        if mh is None:
            continue
        key = f"r_{idx}"
        lsh.insert(key, mh)
        ref_mh_map[key] = (ref, mh)

    flagged_indices: set[int] = set()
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

        if best_ref and best_score >= lexical_threshold:
            flagged_indices.add(i)
            matches.append({
                "chunk_index": i,
                "match_type": "exact_or_patchwork",
                "similarity": round(float(best_score), 3),
                "draft_excerpt": chunk,
                "matched_source": best_ref["title"],
                "matched_doi": best_ref["doi"],
                "matched_excerpt": best_ref["text"],
            })

    # 4. TIER 2: Semantic Paraphrase Detection (candidate filter)
    remaining_indices = [i for i in range(len(draft_chunks)) if i not in flagged_indices][:30]
    semantic_candidates: list[dict] = []
    if remaining_indices and ref_chunks:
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
        if all_vecs.ndim == 2 and all_vecs.shape[0] == len(draft_texts) + len(ref_texts):
            draft_vecs = all_vecs[: len(draft_texts)]
            ref_vecs = all_vecs[len(draft_texts) :]
            sim_matrix = cosine_sim_matrix(draft_vecs, ref_vecs)

            for row_idx, chunk_idx in enumerate(remaining_indices):
                best_col = int(np.argmax(sim_matrix[row_idx]))
                best_sim = float(sim_matrix[row_idx, best_col])
                ref = sampled_refs[best_col]
                if best_sim >= semantic_threshold:
                    semantic_candidates.append({
                        "chunk_index": chunk_idx,
                        "match_type": "semantic_paraphrase",
                        "similarity": round(best_sim, 3),
                        "draft_excerpt": draft_chunks[chunk_idx],
                        "matched_source": ref["title"],
                        "matched_doi": ref["doi"],
                        "matched_excerpt": ref["text"],
                        "full_abstract": ref.get("full_abstract", ref["text"]),
                    })

    # 5. TIER 2.5: Batched LLM judge separating true paraphrases from same-topic original work
    confirmed_sem, related_citations = await _verify_semantic_candidates(semantic_candidates)
    for item in confirmed_sem:
        flagged_indices.add(item["chunk_index"])
        matches.append(item)

    matches.sort(key=lambda x: x["chunk_index"])
    related_citations.sort(key=lambda x: x["chunk_index"])
    flagged_ratio = round((len(flagged_indices) / len(draft_chunks)) * 100, 1)

    return {
        "queries_used": queries,
        "draft_chunks_analyzed": len(draft_chunks),
        "reference_papers_checked": len(seen_keys),
        "flagged_percentage": flagged_ratio,
        "matches": matches,
        "related_citations": related_citations,
    }
