"""Gemini SDK wrapper + 429 retry backoff."""

import logging
import os
from pathlib import Path
import random
import time

from dotenv import load_dotenv
from google import genai
from google.genai import types

logger = logging.getLogger(__name__)

_ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
load_dotenv(dotenv_path=_ENV_PATH)

_client: genai.Client | None = None

FAST_MODEL = "gemini-3.5-flash-lite"   # Query planning, keyword extraction (15 RPM free)
REASON_MODEL = "gemini-3.8-flash"      # Batched gap synthesis (5 RPM free)
EMBED_MODEL = "gemini-embedding-001"   # 768-dim text embeddings

MODEL_FALLBACKS = {
    "gemini-3.8-flash": ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"],
    "gemini-3.5-flash-lite": ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.6-flash"],
}


def _get_client() -> genai.Client:
    global _client
    if _client is None:
        api_key = os.getenv("GEMINI_API_KEY")
        if not api_key:
            raise RuntimeError(
                "GEMINI_API_KEY is not set. Add it to research-agent/.env before calling Gemini."
            )
        _client = genai.Client(api_key=api_key)
    return _client


def _is_transient_error(exc: Exception) -> bool:
    err = str(exc).lower()
    return any(
        token in err
        for token in (
            "429",
            "503",
            "resource_exhausted",
            "quota",
            "unavailable",
            "high demand",
            "overloaded",
            "deadline_exceeded",
        )
    )


def _strip_json_fences(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[-1]
        if cleaned.endswith("```"):
            cleaned = cleaned.rsplit("```", 1)[0]
    return cleaned.strip()


def generate_json(prompt: str, model: str = FAST_MODEL, retries_per_model: int = 2) -> str:
    """Calls Gemini for strict JSON output with backoff and automatic model fallback on 429/503."""
    client = _get_client()
    candidates = MODEL_FALLBACKS.get(model, [model])
    last_error: Exception | None = None

    for candidate in candidates:
        for attempt in range(retries_per_model):
            try:
                resp = client.models.generate_content(
                    model=candidate,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.2,
                    ),
                )
                if not resp.text or not resp.text.strip():
                    raise ValueError(f"Empty response from {candidate}")
                return _strip_json_fences(resp.text)
            except Exception as e:
                last_error = e
                if _is_transient_error(e):
                    if attempt < retries_per_model - 1:
                        sleep_sec = (2 ** attempt) * 2 + random.uniform(0.3, 1.0)
                        logger.warning(
                            "%s returned transient error (%s). Retrying in %.1fs...",
                            candidate,
                            e,
                            sleep_sec,
                        )
                        time.sleep(sleep_sec)
                        continue
                    logger.warning("%s still unavailable; falling back to next model.", candidate)
                    break
                raise

    raise RuntimeError(f"All fallback models failed. Last error: {last_error}")


def embed_texts(texts: list[str], batch_size: int = 40, max_retries: int = 4) -> list[list[float]]:
    """Generates 768-dim embeddings in batches using gemini-embedding-001."""
    if not texts:
        return []
    client = _get_client()
    attempts = max(1, max_retries)
    step = max(1, batch_size)
    vectors: list[list[float]] = []

    for i in range(0, len(texts), step):
        batch = texts[i : i + step]
        for attempt in range(attempts):
            try:
                resp = client.models.embed_content(
                    model=EMBED_MODEL,
                    contents=batch,
                    config=types.EmbedContentConfig(output_dimensionality=768),
                )
                embeddings = resp.embeddings or []
                if len(embeddings) != len(batch):
                    raise RuntimeError(
                        f"Expected {len(batch)} embeddings from {EMBED_MODEL}, got {len(embeddings)}."
                    )
                for emb in embeddings:
                    if emb.values is None:
                        raise RuntimeError(f"{EMBED_MODEL} returned a null embedding vector.")
                    vectors.append(list(emb.values))
                break
            except Exception as e:
                if _is_transient_error(e) and attempt < attempts - 1:
                    sleep_sec = (2 ** attempt) * 3 + random.uniform(0.5, 1.5)
                    logger.warning(
                        "Gemini embedding transient error (%s); retrying in %.1fs",
                        e,
                        sleep_sec,
                    )
                    time.sleep(sleep_sec)
                else:
                    raise
    return vectors