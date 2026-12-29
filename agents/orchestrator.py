"""Autonomous Research Agent orchestrator with bounded Observe -> Think -> Act loop."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import logging
from typing import Any

from google.genai import types

from agents.llm import FAST_MODEL, REASON_MODEL, generate_content_with_retry
from agents.state import SessionState
from agents.tools_registry import ToolBudget, execute_tool, get_gemini_tools

logger = logging.getLogger(__name__)

MAX_STEPS = 6
MAX_HISTORY_TURNS = 16

AGENT_SYSTEM_PROMPT = """
You are Folio Research Agent, an autonomous academic research assistant.
You help researchers find grounded literature gaps, inspect open-access PDFs, and check manuscript drafts for lexical/paraphrase overlap and missing citations.

OPERATING RULES:
1. Observe -> Think -> Act: Inspect the session state first. Use tools to gather real papers, PDF limitations, or manuscript scan results before making factual claims.
2. Tool discipline:
   - Keep search queries concise (3-6 words).
   - You have strict per-turn caps (max 2 literature searches, max 3 PDF reads, max 1 embedding scan). Plan calls carefully.
   - If a tool returns {"ok": false, ...}, adapt your strategy (e.g., broaden the query, skip unavailable PDFs, or work with stored abstracts) instead of repeating the same failing call.
3. Grounding & Verification:
   - NEVER invent, guess, or alter a DOI, paper title, or similarity percentage.
   - Whenever you cite DOIs in a literature review or research gap analysis, call verify_report_citations first to confirm every cited DOI is in session memory.
4. Response format:
   - Be clear, structured, and concise. Use Markdown headings and bullet points.
   - Include clickable DOI/URL links for retrieved papers and clearly separate verified facts from open questions.
""".strip()

SYNTHESIS_INSTRUCTION = """
Now synthesize a clear, well-structured, strictly grounded final response for the user based ONLY on the conversation and the tool observations above.
- Cite ONLY exact DOIs and figures observed in tool outputs.
- If any requested action hit a tool cap or unavailable PDF, state that transparently.
- Use clean Markdown sections (e.g., Summary, Key Findings / Research Gaps, Methodology & Limitations, Verified Sources).
""".strip()


def _build_session_context_note(session: SessionState) -> str:
    papers = list(session.papers_by_key.values())
    lines = [f"[SESSION CONTEXT] session_id={session.session_id}"]
    lines.append(f"- Stored reference papers in memory: {len(papers)}")
    if papers:
        sample = papers[:12]
        lines.append("- Sample stored DOIs/titles:")
        for p in sample:
            lines.append(f"  * {p.get('doi') or p.get('canonical_key')} — {p.get('title', 'Untitled')} ({p.get('year') or 'n.d.'})")
    if session.draft_chunks:
        lines.append(
            f"- Attached manuscript draft: '{session.draft_filename or 'draft'}' ({len(session.draft_chunks)} chunks)"
        )
    else:
        lines.append("- Attached manuscript draft: none")
    return "\n".join(lines)


def _build_initial_contents(session: SessionState, user_message: str) -> list[types.Content]:
    contents: list[types.Content] = []
    recent_history = session.history[-MAX_HISTORY_TURNS:]
    for turn in recent_history:
        role = "model" if turn.get("role") == "model" else "user"
        text = str(turn.get("text") or "").strip()
        if text:
            contents.append(types.Content(role=role, parts=[types.Part.from_text(text=text)]))

    context_note = _build_session_context_note(session)
    prompt_text = f"{context_note}\n\nUSER REQUEST:\n{user_message.strip()}"
    contents.append(types.Content(role="user", parts=[types.Part.from_text(text=prompt_text)]))
    return contents


def _extract_text(response: types.GenerateContentResponse) -> str:
    if response.text:
        return response.text.strip()
    if not response.candidates:
        return ""
    parts = response.candidates[0].content.parts or []
    chunks = [p.text for p in parts if getattr(p, "text", None)]
    return "\n".join(chunks).strip()


def _extract_function_calls(response: types.GenerateContentResponse) -> list[types.FunctionCall]:
    if not response.candidates:
        return []
    parts = response.candidates[0].content.parts or []
    return [p.function_call for p in parts if getattr(p, "function_call", None) is not None]


def _serialize_sources(session: SessionState, limit: int = 20) -> list[dict]:
    papers = list(session.papers_by_key.values())
    papers.sort(
        key=lambda p: (
            p.get("relevance_score") if isinstance(p.get("relevance_score"), (int, float)) else -1.0,
            p.get("citations") or 0,
        ),
        reverse=True,
    )
    return [
        {
            "doi": p.get("doi"),
            "title": p.get("title") or "Untitled",
            "year": p.get("year"),
            "pdf_url": p.get("pdf_url"),
            "relevance_score": p.get("relevance_score"),
            "has_limitations": bool(p.get("limitations_excerpt")),
        }
        for p in papers[:limit]
    ]


async def stream_agent_turn(
    message: str,
    session: SessionState,
    max_steps: int = MAX_STEPS,
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """Runs one autonomous agent turn, yielding (event_name, payload) pairs for SSE."""
    clean_message = (message or "").strip()
    if not clean_message:
        yield ("error", {"detail": "Message cannot be empty."})
        yield ("done", {})
        return

    bounded_steps = max(1, min(MAX_STEPS, max_steps))
    budget = ToolBudget()
    tools = get_gemini_tools()
    contents = _build_initial_contents(session, clean_message)
    tool_trace: list[dict[str, Any]] = []
    tool_calls_made = 0
    fast_reply_text = ""

    yield (
        "session",
        {
            "session_id": session.session_id,
            "has_draft": bool(session.draft_chunks),
            "draft_filename": session.draft_filename,
            "draft_chunks": len(session.draft_chunks),
            "papers_count": len(session.papers_by_key),
        },
    )

    try:
        for step in range(1, bounded_steps + 1):
            yield (
                "thinking",
                {
                    "step": step,
                    "max_steps": bounded_steps,
                    "model": FAST_MODEL,
                    "message": (
                        "Planning next action…" if step == 1 else "Evaluating tool observations…"
                    ),
                },
            )

            resp, model_used = await asyncio.to_thread(
                generate_content_with_retry,
                contents,
                FAST_MODEL,
                AGENT_SYSTEM_PROMPT,
                tools,
                0.2,
            )

            candidate_content = resp.candidates[0].content
            function_calls = _extract_function_calls(resp)

            if not function_calls:
                fast_reply_text = _extract_text(resp)
                break

            contents.append(candidate_content)
            response_parts: list[types.Part] = []

            for fc in function_calls:
                tool_name = fc.name or ""
                tool_args = dict(fc.args) if fc.args else {}
                call_id = getattr(fc, "id", None)

                yield (
                    "tool_call",
                    {
                        "step": step,
                        "id": call_id,
                        "name": tool_name,
                        "args": tool_args,
                        "model": model_used,
                    },
                )

                result = await execute_tool(tool_name, tool_args, session, budget)
                tool_calls_made += 1

                trace_entry = {
                    "step": step,
                    "id": call_id,
                    "name": tool_name,
                    "args": tool_args,
                    "ok": bool(result.get("ok")),
                    "result": result,
                }
                tool_trace.append(trace_entry)

                yield (
                    "tool_result",
                    {
                        "step": step,
                        "id": call_id,
                        "name": tool_name,
                        "result": result,
                        "papers_count": len(session.papers_by_key),
                        "caps": budget.as_dict(),
                    },
                )

                # Always match function_call.id on every FunctionResponse
                response_parts.append(
                    types.Part.from_function_response(
                        id=call_id,
                        name=tool_name,
                        response=result,
                    )
                )

            contents.append(types.Content(role="user", parts=response_parts))

        # Split FAST_MODEL (tool loop) and REASON_MODEL (grounded final synthesis)
        if tool_calls_made > 0:
            yield (
                "thinking",
                {
                    "step": bounded_steps,
                    "max_steps": bounded_steps,
                    "model": REASON_MODEL,
                    "message": "Synthesizing verified findings with reasoning model…",
                },
            )
            synth_contents = list(contents)
            synth_contents.append(
                types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=SYNTHESIS_INSTRUCTION)],
                )
            )
            synth_resp, synth_model = await asyncio.to_thread(
                generate_content_with_retry,
                synth_contents,
                REASON_MODEL,
                AGENT_SYSTEM_PROMPT,
                None,
                0.2,
            )
            final_reply = _extract_text(synth_resp) or fast_reply_text
            final_model = synth_model
        else:
            final_reply = fast_reply_text
            final_model = FAST_MODEL

        if not final_reply:
            final_reply = "I completed the tool checks, but could not generate a summary response."

        session.history.append({"role": "user", "text": clean_message})
        session.history.append(
            {
                "role": "model",
                "text": final_reply,
                "model": final_model,
                "tool_count": tool_calls_made,
            }
        )
        if len(session.history) > MAX_HISTORY_TURNS * 2:
            session.history = session.history[-(MAX_HISTORY_TURNS * 2) :]

        yield (
            "final",
            {
                "session_id": session.session_id,
                "reply": final_reply,
                "model": final_model,
                "tool_trace": tool_trace,
                "papers_count": len(session.papers_by_key),
                "has_draft": bool(session.draft_chunks),
                "draft_filename": session.draft_filename,
                "sources": _serialize_sources(session),
                "caps": budget.as_dict(),
            },
        )
    except Exception as exc:
        logger.exception("Agent turn failed")
        yield ("error", {"detail": str(exc)})
    finally:
        yield ("done", {})


async def run_agent_turn(
    message: str,
    session: SessionState,
    max_steps: int = MAX_STEPS,
) -> dict[str, Any]:
    """Non-streaming wrapper returning the final payload or raising RuntimeError."""
    final_payload: dict[str, Any] | None = None
    error_detail: str | None = None

    async for event_name, payload in stream_agent_turn(message, session, max_steps=max_steps):
        if event_name == "final":
            final_payload = payload
        elif event_name == "error":
            error_detail = payload.get("detail") or "Agent execution failed."

    if error_detail is not None:
        raise RuntimeError(error_detail)
    if final_payload is None:
        raise RuntimeError("Agent finished without producing a response.")
    return final_payload
