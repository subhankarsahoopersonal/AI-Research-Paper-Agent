"""OpenAlex + arXiv search, PDF/DOCX extraction."""

import asyncio
import io
import os
import re

import arxiv
import fitz  # PyMuPDF
import httpx
from docx import Document

MAX_PDF_BYTES = 20 * 1024 * 1024  # 20 MB cap for open-access PDF downloads


def _normalize_doi(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.lower().startswith(("http://", "https://")):
        return cleaned
    return f"https://doi.org/{cleaned}"


def canonical_paper_key(doi: str | None, title: str | None) -> str:
    """Returns a canonical dedupe key, unifying arXiv URLs and 10.48550/arXiv DOIs."""
    raw = (doi or "").lower()
    m = re.search(r"arxiv(?:\.org/(?:abs|pdf)/|[./:])(\d{4}\.\d{4,5})", raw)
    if m:
        return f"arxiv:{m.group(1)}"
    return (doi or title or "").strip().lower()


def reconstruct_abstract(inverted_index: dict | None) -> str:
    if not inverted_index or not isinstance(inverted_index, dict):
        return ""
    pairs = [
        (pos, word)
        for word, positions in inverted_index.items()
        if isinstance(positions, list)
        for pos in positions
        if isinstance(pos, int)
    ]
    pairs.sort(key=lambda x: x[0])
    return " ".join(word for _, word in pairs)


PUBLISHER_IDS: dict[str, list[str]] = {
    "ieee": ["P4310319808"],
    "springer": ["P4310319965", "P4310319900"],
    "elsevier": ["P4310320990"],
}

PUBLISHER_DOI_PREFIXES: dict[str, tuple[str, ...]] = {
    "ieee": ("10.1109/",),
    "springer": ("10.1007/", "10.1038/", "10.1186/", "10.1057/"),
    "elsevier": ("10.1016/",),
}


def _detect_publisher(work: dict) -> str | None:
    primary_source = (work.get("primary_location") or {}).get("source") or {}
    lineage = {
        str(org).rsplit("/", 1)[-1]
        for org in (primary_source.get("host_organization_lineage") or [])
    }
    for pub_key, ids in PUBLISHER_IDS.items():
        if lineage.intersection(ids):
            return pub_key.upper() if pub_key == "ieee" else pub_key.capitalize()

    # Fallback check by canonical DOI prefix
    doi = (work.get("doi") or "").lower()
    for pub_key, prefixes in PUBLISHER_DOI_PREFIXES.items():
        if any(p in doi for p in prefixes):
            return pub_key.upper() if pub_key == "ieee" else pub_key.capitalize()
    return None


def _pick_best_pdf_url(work: dict) -> str | None:
    """Prefer legal green/gold OA PDFs (e.g., repository copies) over paywalled publisher pages."""
    best_oa = work.get("best_oa_location") or {}
    if best_oa.get("pdf_url"):
        return best_oa["pdf_url"]

    for loc in work.get("locations") or []:
        if loc.get("is_oa") and loc.get("pdf_url"):
            return loc["pdf_url"]

    primary = work.get("primary_location") or {}
    if primary.get("pdf_url"):
        return primary["pdf_url"]
    return (work.get("open_access") or {}).get("oa_url")


async def search_openalex(
    query: str,
    year_from: int = 2022,
    limit: int = 10,
    publishers: list[str] | None = None,
) -> list[dict]:
    if not query or not query.strip() or limit <= 0:
        return []

    filters = [
        f"from_publication_date:{year_from}-01-01",
        "has_abstract:true",
        "type:article|conference-paper|review",  # Skip raw datasets, errata, and editorials
    ]

    allowed_pubs: set[str] = set()
    if publishers:
        org_ids: list[str] = []
        for p in publishers:
            key = p.strip().lower()
            if key in PUBLISHER_IDS:
                allowed_pubs.add(key)
                org_ids.extend(PUBLISHER_IDS[key])
        if org_ids:
            filters.append(
                f"primary_location.source.host_organization_lineage:{'|'.join(org_ids)}"
            )

    url = "https://api.openalex.org/works"
    params = {
        "search.title_abstract_keywords": query.strip(),
        "filter": ",".join(filters),
        "per_page": min(max(limit, 1), 100),
        # Omit sort so OpenAlex uses default relevance_score:desc
    }
    api_key = os.getenv("OPENALEX_API_KEY")
    if api_key:
        params["api_key"] = api_key

    headers = {"User-Agent": "FolioResearchAgent/0.2"}
    async with httpx.AsyncClient(timeout=20.0, headers=headers) as client:
        resp = await client.get(url, params=params)
        resp.raise_for_status()
        results = resp.json().get("results", [])

    papers = []
    for w in results:
        pub_name = _detect_publisher(w)
        # Hard guard: drop any misindexed record outside requested publishers
        if allowed_pubs and (not pub_name or pub_name.lower() not in allowed_pubs):
            continue

        primary_source = (w.get("primary_location") or {}).get("source") or {}
        papers.append({
            "doi": _normalize_doi(w.get("doi")) or w.get("id"),
            "title": (w.get("title") or "Untitled").strip(),
            "year": w.get("publication_year"),
            "citations": w.get("cited_by_count") or 0,
            "publisher": pub_name or "Other",
            "venue": primary_source.get("display_name") or "",
            "abstract": reconstruct_abstract(w.get("abstract_inverted_index")),
            "pdf_url": _pick_best_pdf_url(w),
            "source": "openalex",
        })
    return papers


async def search_arxiv(query: str, limit: int = 6, year_from: int | None = None) -> list[dict]:
    """Runs arXiv search in a thread and respects arXiv's polite delay."""
    if not query or not query.strip() or limit <= 0:
        return []

    def _fetch() -> list[dict]:
        fetch_limit = min(limit * 3, 25) if year_from is not None else limit
        search = arxiv.Search(
            query=query.strip(),
            max_results=fetch_limit,
            sort_by=arxiv.SortCriterion.Relevance,
        )
        client = arxiv.Client(page_size=fetch_limit, delay_seconds=3.0, num_retries=2)
        items = []
        for r in client.results(search):
            if year_from is not None and r.published and r.published.year < year_from:
                continue
            doi = _normalize_doi(r.doi) or r.entry_id
            items.append({
                "doi": doi,
                "title": " ".join((r.title or "Untitled").split()),
                "year": r.published.year if r.published else None,
                "citations": 0,
                "abstract": " ".join((r.summary or "").split()),
                "pdf_url": r.pdf_url,
                "source": "arxiv",
            })
            if len(items) >= limit:
                break
        return items

    return await asyncio.to_thread(_fetch)


async def fetch_pdf_limitations(pdf_url: str | None, max_chars: int = 3500) -> str:
    """Downloads an open-access PDF and extracts Limitations / Future Work / Conclusion snippets."""
    if not pdf_url or max_chars <= 0:
        return ""
    if not pdf_url.lower().startswith(("http://", "https://")):
        return ""

    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(pdf_url, headers={"User-Agent": "ResearchGapBeta/0.1"})
            if resp.status_code != 200:
                return ""
            content_length = resp.headers.get("content-length")
            if content_length and content_length.isdigit() and int(content_length) > MAX_PDF_BYTES:
                return ""
            pdf_bytes = resp.content
            if len(pdf_bytes) > MAX_PDF_BYTES:
                return ""
            content_type = resp.headers.get("content-type", "").lower()
            if "pdf" not in content_type and not pdf_bytes.startswith(b"%PDF-"):
                return ""
    except Exception:
        return ""

    def _parse(data: bytes) -> str:
        try:
            with fitz.open(stream=data, filetype="pdf") as doc:
                full_text = "\n".join(page.get_text("text") for page in doc)
        except Exception:
            return ""

        cleaned = strip_references(full_text)
        # Prioritize Limitations / Discussion / Future Work / Conclusion sections
        match = re.search(
            r"(?im)^(?:\d+\.?\s*)?(limitations?|future\s+work|discussion|conclusions?)\b",
            cleaned,
        )
        if match:
            return cleaned[match.start() : match.start() + max_chars].strip()
        # Fallback: take the last portion before references
        return cleaned[-max_chars:].strip()

    return await asyncio.to_thread(_parse, pdf_bytes)


def strip_references(text: str) -> str:
    """Removes the References/Bibliography tail to avoid false plagiarism matches."""
    pattern = re.compile(r"(?im)^\s*(?:\d+\.?\s*)?(references|bibliography|works\s+cited)\s*$")
    matches = list(pattern.finditer(text))
    if matches:
        # Cut at the last occurrence in the latter half of the document
        last_match = matches[-1]
        if last_match.start() > len(text) * 0.4:
            return text[: last_match.start()].strip()
    return text.strip()


def extract_uploaded_draft(filename: str, file_bytes: bytes) -> str:
    """Extracts clean text from an uploaded .pdf, .docx, or .txt manuscript."""
    if not filename:
        raise ValueError("Missing filename.")
    if not file_bytes:
        raise ValueError("Uploaded file is empty.")

    ext = os.path.splitext(filename)[1].lower()
    if ext == ".pdf":
        with fitz.open(stream=file_bytes, filetype="pdf") as doc:
            text = "\n".join(page.get_text("text") for page in doc)
    elif ext == ".docx":
        doc = Document(io.BytesIO(file_bytes))
        text = "\n".join(p.text for p in doc.paragraphs if p.text.strip())
    elif ext == ".txt":
        text = file_bytes.decode("utf-8-sig", errors="ignore")
    else:
        raise ValueError("Unsupported file format. Please upload .pdf, .docx, or .txt.")

    normalized = text.replace("\r\n", "\n")
    normalized = re.sub(r"[ \t]+\n", "\n", normalized)
    normalized = re.sub(r"\n{3,}", "\n\n", normalized)
    return strip_references(normalized)
