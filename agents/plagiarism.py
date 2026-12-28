"""MinHash LSH (exact) + Gemini Embeddings (paraphrase)."""

import asyncio
import json
import logging
import re

import numpy as np
from datasketch import MinHash, MinHashLSH

from agents.llm import FAST_MODEL, embed_texts, generate_json
from tools.papers import search_arxiv, search_openalex

logger = logging.getLogger(__name__)


def split_into_chunks(text: str, sentences_per_chunk: int = 3) -> list[str]:
    normalized = " ".join((text or "").split())
    if not normalized:
        return []
    sentences_per_chunk = max(1, sentences_per_chunk)
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", normalized) if len(s.strip().split()) >= 8]
    chunks = []
    for i in range(0, len(sentences), max(1, sentences_per_chunk - 1)):
        chunk = " ".join(sentences[i : i + sentences_per_chunk])
        if len(chunk.split()) >= 15:
            chunks.append(chunk)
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


async def run_plagiarism_check(
    draft_text: str,
    lexical_threshold: float = 0.40,
    semantic_threshold: float = 0.85,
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
                key = (p.get("doi") or p.get("title") or "").strip().lower()
                if not key or key in seen_keys or not p.get("abstract"):
                    continue
                seen_keys.add(key)
                for ch in split_into_chunks(p["abstract"], sentences_per_chunk=2):
                    ref_chunks.append({"doi": p.get("doi"), "title": p.get("title") or "Untitled", "text": ch})

    if not ref_chunks:
        return {
            "queries_used": queries,
            "draft_chunks_analyzed": len(draft_chunks),
            "reference_papers_checked": len(seen_keys),
            "flagged_percentage": 0.0,
            "matches": [],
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

    # 4. TIER 2: Semantic Paraphrase Detection via Gemini Embeddings
    remaining_indices = [i for i in range(len(draft_chunks)) if i not in flagged_indices]
    sampled_refs = _sample_ref_chunks_round_robin(ref_chunks, max_chunks=120)
    if remaining_indices and sampled_refs:
        draft_vec_list, ref_vec_list = await asyncio.gather(
            asyncio.to_thread(embed_texts, [draft_chunks[i] for i in remaining_indices]),
            asyncio.to_thread(embed_texts, [r["text"] for r in sampled_refs]),
        )
        draft_vecs = np.array(draft_vec_list, dtype=float)
        ref_vecs = np.array(ref_vec_list, dtype=float)

        if draft_vecs.ndim == 2 and ref_vecs.ndim == 2 and draft_vecs.size > 0 and ref_vecs.size > 0:
            sim_matrix = cosine_sim_matrix(draft_vecs, ref_vecs)

            for row_idx, chunk_idx in enumerate(remaining_indices):
                best_col = int(np.argmax(sim_matrix[row_idx]))
                best_sim = float(sim_matrix[row_idx, best_col])
                if best_sim >= semantic_threshold:
                    flagged_indices.add(chunk_idx)
                    ref = sampled_refs[best_col]
                    matches.append({
                        "chunk_index": chunk_idx,
                        "match_type": "semantic_paraphrase",
                        "similarity": round(best_sim, 3),
                        "draft_excerpt": draft_chunks[chunk_idx],
                        "matched_source": ref["title"],
                        "matched_doi": ref["doi"],
                        "matched_excerpt": ref["text"],
                    })

    matches.sort(key=lambda x: x["chunk_index"])
    flagged_ratio = round((len(flagged_indices) / len(draft_chunks)) * 100, 1)

    return {
        "queries_used": queries,
        "draft_chunks_analyzed": len(draft_chunks),
        "reference_papers_checked": len(seen_keys),
        "flagged_percentage": flagged_ratio,
        "matches": matches,
    }
