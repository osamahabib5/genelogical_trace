"""
LangGraph agent orchestration for multi-step genealogy research.

Workflow:
    classify -> retrieve -> generate -> verify -> approve (HITL, optional)

The graph reuses the existing services (embedding, retrieval, LLM) and
records per-node timings and tool calls in the same shape used by
rag_logging, so agent runs appear in rag_summary.json like any query.

Settings (see config.py / .env):
    AGENT_TOKEN_BUDGET    cumulative completion-token budget per run
    REQUIRE_HUMAN_APPROVAL  True to pause before returning the answer
"""

import logging
import re
import time
import uuid
from typing import Any, Dict, List, Optional, TypedDict

from langgraph.graph import StateGraph, START, END
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command, interrupt
from langchain_core.runnables import RunnableConfig

from config import settings
from embedding_service import embedding_service
from retrieval_service import RetrievalService
from llm_service import (
    llm_service,
    classify_retrieval_approach,
    extract_keyword_target,
    classify_generation_policy,
    ReasoningMode,
)

logger = logging.getLogger(__name__)

TOTAL_STEPS = 6  # escalation is conditional; normal runs still use five nodes
DIAGNOSTIC_TEXT_MAX_CHARS = 1200
DIAGNOSTIC_SOURCE_MAX_ITEMS = 30


def _console(step: int, name: str, detail: str) -> None:
    """Print workflow progress and outputs to the backend console."""
    print(f"\n[LANGGRAPH {step}/{TOTAL_STEPS}] {name}", flush=True)
    print(f"    {detail}", flush=True)


class ResearchState(TypedDict, total=False):
    query: str
    final_chunk_count: int
    mode: str                 # disabled | low | high | max
    generation_policy: Dict[str, Any]
    generation_attempts: List[Dict[str, Any]]
    escalation_used: bool
    escalation_committed: bool
    escalation_reason: str
    pending_escalation_reason: str
    retrieval_approach: str   # keyword | similarity
    retrieval_keyword: str
    context: List[Dict[str, Any]]
    answer: str
    usage: Dict[str, int]
    budget_used: int
    note: str
    verified: bool
    verification_status: str
    verification_note: str
    revision_feedback: str
    approved: bool
    tool_log: List[str]
    step_log: List[Dict[str, Any]]
    call_log: List[Dict[str, Any]]
    approval_log: List[Dict[str, Any]]


VERIFY_PROMPT = """You are a strict evidence auditor for a genealogy archive.

Check the draft against the retrieved context. Reply with exactly one line in
one of these formats:
OK
UNSUPPORTED: citations=[117,118]; claims=no
UNSUPPORTED: citations=none; claims=yes
UNSUPPORTED: citations=[117]; claims=yes

List only citation IDs that are unsupported by the context. Set claims=yes
only when at least one factual answer claim is unsupported; otherwise use no.
Use citations=none when no citation reference is unsupported. If the answer is
unsupported but neither category can be determined, return MALFORMED. Do not
include explanation or any other text."""


def _capped_log_text(value: Any, limit: int = DIAGNOSTIC_TEXT_MAX_CHARS) -> Dict[str, Any]:
    """Return a control-character-cleaned diagnostic preview with truncation metadata."""
    text = str(value or "").replace("\x00", "")
    truncated = len(text) > limit
    return {"text": text[:limit], "truncated": truncated, "original_chars": len(text)}


def _retrieved_source_refs(context: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Expose retrieval identifiers only; never copy passage or footnote text to logs."""
    refs = []
    for item in context or []:
        if not isinstance(item, dict):
            continue
        ref = {}
        for key in ("chunk_id", "document_id", "chunk_number", "page_number", "person_id"):
            value = item.get(key)
            if isinstance(value, (str, int, uuid.UUID)):
                ref[key] = str(value) if isinstance(value, uuid.UUID) else value
        if not ref.get("chunk_id") and isinstance(item.get("id"), (str, int, uuid.UUID)):
            record_id = item["id"]
            ref["record_id"] = str(record_id) if isinstance(record_id, uuid.UUID) else record_id
        if ref:
            refs.append(ref)
    return {
        "items": refs[:DIAGNOSTIC_SOURCE_MAX_ITEMS],
        "total_count": len(refs),
        "truncated": len(refs) > DIAGNOSTIC_SOURCE_MAX_ITEMS,
    }


def _parse_verifier_response(raw: str) -> Dict[str, Any]:
    """Normalize the verifier's compact protocol without accepting ambiguity."""
    text = (raw or "").strip()
    if text == "OK":
        return {"status": "supported", "verified": True, "citation_ids": [], "unsupported_categories": [], "reason": "all cited claims supported"}

    structured = re.fullmatch(
        r"UNSUPPORTED:\s*citations\s*=\s*(none|\[\s*\d+(?:\s*,\s*\d+)*\s*\])\s*;\s*claims\s*=\s*(yes|no)",
        text,
        flags=re.IGNORECASE,
    )
    if structured:
        citation_payload, claims_value = structured.groups()
        ids = re.findall(r"\d+", citation_payload)
        ids = list(dict.fromkeys(ids))
        categories = []
        if ids:
            categories.append("unsupported_citations")
        if claims_value.lower() == "yes":
            categories.append("unsupported_content")
        if not categories:
            return {
                "status": "malformed", "verified": False, "citation_ids": [],
                "unsupported_categories": [], "reason": "unsupported verdict named no unsupported category",
            }
        reasons = []
        if ids:
            reasons.append("unsupported citation IDs: " + ", ".join(ids))
        if claims_value.lower() == "yes":
            reasons.append("one or more factual claims are unsupported")
        return {
            "status": "unsupported", "verified": False, "citation_ids": ids,
            "unsupported_categories": categories,
            "reason": "; ".join(reasons),
        }

    if text.upper() == "MALFORMED":
        return {"status": "malformed", "verified": False, "citation_ids": [], "unsupported_categories": [], "reason": "verifier explicitly reported malformed/ambiguous evidence"}

    match = re.fullmatch(r"UNSUPPORTED:\s*(.+)", text, flags=re.IGNORECASE)
    if not match:
        return {
            "status": "malformed", "verified": False, "citation_ids": [],
            "unsupported_categories": [],
            "reason": f"malformed verifier response: {text[:160]}",
        }

    payload = match.group(1).strip()
    if payload.lower() == "none":
        return {"status": "unsupported", "verified": False, "citation_ids": [], "unsupported_categories": ["unspecified_unsupported"], "reason": "legacy unsupported verdict did not identify a category"}

    ids = []
    for item in payload.split(","):
        item = item.strip()
        citation_match = re.fullmatch(r"(?:\[(\d+)\]|(\d+))", item)
        if not citation_match:
            return {
                "status": "malformed", "verified": False, "citation_ids": [],
                "unsupported_categories": [],
                "reason": f"malformed verifier response: {text[:160]}",
            }
        citation_id = citation_match.group(1) or citation_match.group(2)
        if citation_id not in ids:
            ids.append(citation_id)

    if not ids:
        return {
            "status": "malformed", "verified": False, "citation_ids": [],
            "unsupported_categories": [],
            "reason": f"malformed verifier response: {text[:160]}",
        }
    normalized = "UNSUPPORTED: " + ", ".join(f"[{citation_id}]" for citation_id in ids)
    return {"status": "unsupported", "verified": False, "citation_ids": ids, "unsupported_categories": ["unsupported_citations"], "reason": normalized}


def _db(config: RunnableConfig):
    return config["configurable"].get("db")


def _merge_usage(total: Dict[str, int], extra: Dict[str, int]) -> Dict[str, int]:
    for key, value in (extra or {}).items():
        total[key] = total.get(key, 0) + value
    return total


def _record(state: ResearchState, step: str, t0: float) -> None:
    state.setdefault("step_log", []).append(
        {"step": step, "seconds": round(time.perf_counter() - t0, 6)}
    )


def _call(state: ResearchState, name: str, arguments: Dict[str, Any], fn, summarize=None, *, node: str):
    """Run and record a service call without persisting query/document text."""
    t0 = time.perf_counter()
    node_iteration = 1 + sum(
        item.get("step") == f"agent:{node}"
        for item in state.get("step_log", [])
    )
    try:
        result = fn()
    except Exception as exc:
        state.setdefault("call_log", []).append(
            {
                "name": name,
                "node": node,
                "node_iteration": node_iteration,
                "arguments": arguments,
                "status": "error",
                "error_type": type(exc).__name__,
                "seconds": round(time.perf_counter() - t0, 6),
            }
        )
        raise
    entry = {
        "name": name,
        "node": node,
        "node_iteration": node_iteration,
        "arguments": arguments,
        "status": "ok",
        "seconds": round(time.perf_counter() - t0, 6),
    }
    if summarize:
        entry["result"] = summarize(result)
    if (
        isinstance(result, tuple)
        and result
        and isinstance(result[0], str)
        and result[0].startswith("Error generating response:")
    ):
        # llm_service currently reports provider failures as answer text instead
        # of raising. Preserve that distinction in the agent evaluation trace.
        entry["status"] = "error"
        entry["error_type"] = "LLMResponseError"
    state.setdefault("call_log", []).append(entry)
    return result


async def _call_async(
    state: ResearchState, name: str, arguments: Dict[str, Any], fn, summarize=None, *, node: str
):
    """Run and trace an async service call without storing document text."""
    t0 = time.perf_counter()
    node_iteration = 1 + sum(
        item.get("step") == f"agent:{node}" for item in state.get("step_log", [])
    )
    try:
        result = await fn()
    except Exception as exc:
        state.setdefault("call_log", []).append({
            "name": name,
            "node": node,
            "node_iteration": node_iteration,
            "arguments": arguments,
            "status": "error",
            "error_type": type(exc).__name__,
            "seconds": round(time.perf_counter() - t0, 6),
        })
        raise
    entry = {
        "name": name,
        "node": node,
        "node_iteration": node_iteration,
        "arguments": arguments,
        "status": "ok",
        "seconds": round(time.perf_counter() - t0, 6),
    }
    if summarize:
        entry["result"] = summarize(result)
    state.setdefault("call_log", []).append(entry)
    return result


def node_classify(state: ResearchState, config: RunnableConfig) -> ResearchState:
    """Classify generation policy and choose an appropriate retrieval approach."""
    t0 = time.perf_counter()
    policy = classify_generation_policy(state["query"])
    state["generation_policy"] = policy.as_dict()
    # Every on-topic first attempt uses low effort; preserve the query's
    # existing completion cap and answer-style instruction.
    state["generation_policy"].update({
        "profile": "low_first",
        "extended_reasoning": True,
        "reasoning_effort": ReasoningMode.LOW.value,
    })
    state["mode"] = ReasoningMode.LOW.value
    state["retrieval_approach"] = classify_retrieval_approach(state["query"])
    target = extract_keyword_target(state["query"])
    if target:
        state["retrieval_keyword"] = target
    state.setdefault("tool_log", []).append("rule_based_classify")
    _record(state, "agent:classify", t0)
    logger.info(
        "agent classify -> policy=%s reasoning=%s token_limit=%s retrieval=%s keyword=%s",
        policy.profile, state["mode"], policy.completion_token_limit,
        state["retrieval_approach"], target,
    )
    _console(
        1,
        "classify",
        f"query: '{state['query'][:120]}' -> policy: {policy.profile}, "
        f"reasoning: {state['mode']}, completion cap: {policy.completion_token_limit}; "
        f"retrieval: {state['retrieval_approach']}"
        + (f" (keyword: {target})" if target else ""),
    )
    return state


async def node_retrieve(state: ResearchState, config: RunnableConfig) -> ResearchState:
    """Embed the query and search chunks + person records (same as /ask)."""
    t0 = time.perf_counter()
    db = _db(config)
    query_chars = len(state["query"])
    final_chunk_count = int(state.get("final_chunk_count", settings.max_results))
    candidate_chunk_count = settings.retrieval_candidate_k
    embedding = await _call_async(
        state,
        "embedding_service.embed_text",
        {"query_chars": query_chars},
        lambda: embedding_service.aembed_text(state["query"]),
        lambda value: {"dimensions": len(value)},
        node="retrieve",
    )
    approach = state.get("retrieval_approach", "similarity")
    keyword = state.get("retrieval_keyword") or extract_keyword_target(state["query"])
    if approach == "keyword" and keyword:
        chunk_search = RetrievalService.search_similar_chunks
        ancestry_search = RetrievalService.search_by_person_name

        async def chunks_call():
            return await chunk_search(
                db, embedding, keyword=keyword, top_k=final_chunk_count,
                candidate_k=candidate_chunk_count,
            )

        async def ancestry_call():
            records = await ancestry_search(db, keyword)
            return records or await RetrievalService.search_ancestry_data(db, embedding, top_k=5)
        chunks_name = "RetrievalService.search_similar_chunks"
        ancestry_name = "RetrievalService.search_by_person_name"
        retrieval_arguments = {
            "top_k": final_chunk_count, "candidate_top_k": candidate_chunk_count,
            "query_chars": query_chars,
            "approach": "keyword", "keyword_chars": len(keyword),
        }
    elif settings.hybrid_search:
        chunk_search = RetrievalService.search_hybrid_chunks
        ancestry_search = RetrievalService.search_hybrid_ancestry

        async def chunks_call():
            return await chunk_search(db, embedding, state["query"], top_k=final_chunk_count)

        async def ancestry_call():
            return await ancestry_search(db, embedding, state["query"], top_k=5)
        chunks_name = "RetrievalService.search_hybrid_chunks"
        ancestry_name = "RetrievalService.search_hybrid_ancestry"
        retrieval_arguments = {
            "top_k": final_chunk_count, "candidate_top_k": candidate_chunk_count,
            "query_chars": query_chars,
            "approach": "similarity", "hybrid": True,
        }
    else:
        chunk_search = RetrievalService.search_similar_chunks
        ancestry_search = RetrievalService.search_ancestry_data

        async def chunks_call():
            return await chunk_search(
                db, embedding, top_k=final_chunk_count, candidate_k=candidate_chunk_count
            )

        async def ancestry_call():
            return await ancestry_search(db, embedding, top_k=5)
        chunks_name = "RetrievalService.search_similar_chunks"
        ancestry_name = "RetrievalService.search_ancestry_data"
        retrieval_arguments = {
            "top_k": final_chunk_count, "candidate_top_k": candidate_chunk_count,
            "query_chars": query_chars,
            "approach": "similarity", "hybrid": False,
        }
    chunks = await _call_async(
        state,
        chunks_name,
        retrieval_arguments,
        chunks_call,
        lambda rows: {"result_count": len(rows)},
        node="retrieve",
    )
    ancestry = await _call_async(
        state,
        ancestry_name,
        {**retrieval_arguments, "top_k": 5},
        ancestry_call,
        lambda rows: {"result_count": len(rows)},
        node="retrieve",
    )
    state["context"] = chunks + ancestry
    state.setdefault("tool_log", []).extend(
        [
            "embedding_service.embed_text",
            chunks_name,
            ancestry_name,
        ]
    )
    _record(state, "agent:retrieve", t0)
    logger.info("agent retrieved %d chunks + %d ancestry records", len(chunks), len(ancestry))
    _console(
        2,
        "retrieve",
        f"{state['retrieval_approach']} retrieval, embedded query, retrieved "
        f"{len(chunks)} document chunks + {len(ancestry)} ancestry records "
        f"({state['step_log'][-1]['seconds']:.3f}s)",
    )
    return state


def node_generate(state: ResearchState, config: RunnableConfig) -> ResearchState:
    """Generate the draft answer and enforce the token budget."""
    t0 = time.perf_counter()
    generation_query = state["query"]
    revision_feedback = (state.get("revision_feedback") or "").strip()
    if revision_feedback:
        generation_query = (
            f"{generation_query}\n\nHuman reviewer feedback for this revision:\n"
            f"{revision_feedback}"
        )
        state["revision_feedback"] = ""
    selected_mode = state.get("mode", ReasoningMode.LOW.value)
    attempt_number = len(state.get("generation_attempts", [])) + 1
    escalation_reason = state.get("escalation_reason") if selected_mode == ReasoningMode.HIGH.value else None
    attempt_started = time.perf_counter()
    answer, usage = _call(
        state,
        "llm_service.generate_response_with_usage",
        {
            "context_count": len(state["context"]),
            "query_chars": len(generation_query),
            "generation_policy": state.get("generation_policy", {}).get("profile"),
            "attempt_number": attempt_number,
            "escalation_reason": escalation_reason,
            "extended_reasoning": True,
            "reasoning_effort": selected_mode,
            "completion_token_limit": state.get("generation_policy", {}).get("completion_token_limit"),
        },
        lambda: llm_service.generate_response_with_usage(
            generation_query,
            state["context"],
            thinking_mode=True,
            reasoning_mode=selected_mode,
            max_completion_tokens=state.get("generation_policy", {}).get("completion_token_limit"),
            answer_instruction=state.get("generation_policy", {}).get("answer_instruction"),
        ),
        lambda output: {
            "answer_chars": len(output[0] or ""),
            "usage": output[1] or {},
            "retry_count": int((output[1] or {}).get("retry_count", 0)),
        },
        node="generate",
    )
    state["answer"] = answer
    attempt_usage = usage or {}
    attempt_error = (answer or "").startswith("Error generating response:")
    if (
        (not (answer or "").strip() or attempt_error)
        and selected_mode == ReasoningMode.LOW.value
        and settings.agent_high_reasoning_escalation
        and not state.get("escalation_used")
    ):
        state["pending_escalation_reason"] = "low_generation_empty_or_error"
    elif not (answer or "").strip() or attempt_error:
        state["answer"] = "I couldn't verify a reliable answer from the available documents. Please try again or consult the source records directly."
        state["verified"] = False
        state["verification_status"] = "generation_failed"
        state["verification_note"] = "high-reasoning generation produced no usable answer"
    state.setdefault("generation_attempts", []).append({
        "attempt": attempt_number,
        "reasoning_mode": selected_mode,
        "completion_token_limit": state.get("generation_policy", {}).get("completion_token_limit"),
        "elapsed_seconds": round(time.perf_counter() - attempt_started, 6),
        "total_elapsed_seconds": round(time.perf_counter() - attempt_started, 6),
        "usage": dict(attempt_usage),
        "empty_response": not bool((answer or "").strip()),
        "provider_error": attempt_error,
        "escalation_reason": escalation_reason,
        "draft_answer": _capped_log_text(answer),
        "verifier_status": None,
        "unsupported_citation_ids": [],
        "unsupported_categories": [],
        "verifier_response": None,
        "verifier_reason": None,
    })
    if state.get("pending_escalation_reason"):
        state["generation_attempts"][-1]["escalation_reason"] = state["pending_escalation_reason"]
    state["usage"] = _merge_usage(state.get("usage", {}), usage)
    state["budget_used"] = state.get("budget_used", 0) + (usage or {}).get("completion_tokens", 0)
    if state["budget_used"] > settings.agent_token_budget:
        state["note"] = (
            f"token budget exceeded ({state['budget_used']} > {settings.agent_token_budget}); "
            "returning best-effort answer"
        )
    state.setdefault("tool_log", []).append("llm_service.generate_response_with_usage")
    _record(state, "agent:generate", t0)
    logger.info("agent generated answer (%s completion tokens so far)", state["budget_used"])
    tokens = (usage or {}).get("completion_tokens", 0)
    preview = (answer or "")[:160].replace("\n", " ")
    _console(
        3,
        "generate",
        f"drafted answer ({tokens} completion tokens, {state['budget_used']} used of "
        f"{settings.agent_token_budget} budget):\n    '{preview}...'",
    )
    if state.get("note"):
        _console(3, "generate (budget)", state["note"])
    return state


def node_verify(state: ResearchState, config: RunnableConfig) -> ResearchState:
    """Second LLM pass: check every citation against the source context."""
    t0 = time.perf_counter()
    verification_input = (
        f"QUESTION: {state['query']}\n\nDRAFT ANSWER:\n{state.get('answer', '')}"
    )
    verdict = ""
    usage: Dict[str, Any] = {}
    try:
        verdict, usage = _call(
            state,
            "llm_service.citation_verifier",
            {
                "context_count": len(state["context"]),
                "answer_chars": len(state.get("answer", "")),
                "generation_policy": "citation_verifier",
                "extended_reasoning": False,
                "completion_token_limit": 96,
            },
            lambda: llm_service.generate_response_with_usage(
                verification_input,
                state["context"],
                system_prompt=VERIFY_PROMPT,
                thinking_mode=False,
                reasoning_mode=ReasoningMode.LOW.value,
                max_completion_tokens=96,
                answer_instruction="Return only the exact compact verifier format requested: OK or UNSUPPORTED: citations=[IDs|none]; claims=yes|no.",
            ),
            lambda output: {
                "verdict_chars": len(output[0] or ""),
                "usage": output[1] or {},
                "retry_count": int((output[1] or {}).get("retry_count", 0)),
            },
            node="verify",
        )
        state["usage"] = _merge_usage(state.get("usage", {}), usage)
        state["budget_used"] = state.get("budget_used", 0) + (usage or {}).get("completion_tokens", 0)
        parsed = _parse_verifier_response(verdict or "")
        state["verified"] = parsed["verified"]
        state["verification_status"] = parsed["status"]
        state["verification_note"] = parsed["reason"]
        attempt = (state.get("generation_attempts") or [{}])[-1]
        attempt["verifier_status"] = parsed["status"]
        attempt["verifier_elapsed_seconds"] = round(time.perf_counter() - t0, 6)
        attempt["total_elapsed_seconds"] = round(
            float(attempt.get("elapsed_seconds", 0)) + attempt["verifier_elapsed_seconds"], 6
        )
        attempt["verifier_usage"] = dict(usage or {})
        attempt["unsupported_citation_ids"] = parsed["citation_ids"]
        attempt["unsupported_categories"] = parsed.get("unsupported_categories", [])
        attempt["verifier_response"] = _capped_log_text(verdict)
        attempt["verifier_reason"] = parsed["reason"]
        if (
            parsed["status"] in {"unsupported", "malformed"}
            and state.get("mode") == ReasoningMode.LOW.value
            and settings.agent_high_reasoning_escalation
            and not state.get("escalation_used")
        ):
            state["pending_escalation_reason"] = f"low_verifier_{parsed['status']}"
            attempt["escalation_reason"] = state["pending_escalation_reason"]
        # Add the semantic verifier result beside the service-call status, so
        # evaluation distinguishes a successful API call from a valid verdict.
        for call in reversed(state.get("call_log", [])):
            if call.get("node") == "verify":
                call["verification_status"] = parsed["status"]
                call["verification_reason"] = parsed["reason"]
                call["citation_ids"] = parsed["citation_ids"]
                call["unsupported_categories"] = parsed.get("unsupported_categories", [])
                if parsed["status"] == "malformed":
                    logger.warning("citation verifier returned malformed output: %r", (verdict or "")[:200])
                break
    except Exception as exc:
        # _call records the verifier failure; the production path intentionally
        # fails open so evaluation can separately flag this as a verifier error.
        logger.warning("citation verifier failed: %s (failing open)", exc)
        state["verified"] = True
        state["verification_status"] = "error_fail_open"
        state["verification_note"] = f"verifier error: {exc}"
        attempt = (state.get("generation_attempts") or [{}])[-1]
        attempt["verifier_status"] = "verifier_error"
        attempt["verifier_elapsed_seconds"] = round(time.perf_counter() - t0, 6)
        attempt["total_elapsed_seconds"] = round(
            float(attempt.get("elapsed_seconds", 0)) + attempt["verifier_elapsed_seconds"], 6
        )
        attempt["verifier_usage"] = dict(usage or {})
        attempt["unsupported_citation_ids"] = []
        attempt["unsupported_categories"] = []
        attempt["verifier_response"] = _capped_log_text(verdict)
        attempt["verifier_reason"] = f"verifier call failed ({type(exc).__name__})"
        for call in reversed(state.get("call_log", [])):
            if call.get("node") == "verify":
                call["verification_status"] = "error_fail_open"
                call["verification_reason"] = str(exc)[:200]
                break
    state.setdefault("tool_log", []).append("llm_service.citation_verifier")
    _record(state, "agent:verify", t0)
    logger.info("agent verification: verified=%s note=%s", state["verified"], state["verification_note"])
    verdict = "OK - all citations supported" if state["verified"] else "UNSUPPORTED CITATIONS"
    _console(4, "verify", f"citation audit verdict: {verdict}\n    note: {state['verification_note']}")
    return state


def node_approve(state: ResearchState, config: RunnableConfig) -> ResearchState:
    """Human-in-the-loop gate (enabled via REQUIRE_HUMAN_APPROVAL=true)."""
    t0 = time.perf_counter()
    if settings.require_human_approval:
        review = interrupt(
            {
                "query": state["query"],
                "draft_answer": state["answer"],
                "verification": state.get("verification_note"),
            }
        )
        if isinstance(review, dict):
            decision = review.get("decision")
            feedback = str(review.get("feedback") or "").strip()
        else:
            # Keep compatibility with callers resuming with a string decision.
            decision = review
            feedback = ""
        state["approved"] = decision == "approve"
        if decision == "revise":
            state["revision_feedback"] = feedback
        approval = {"required": True, "human": True, "decision": decision}
    else:
        state["approved"] = True
        approval = {"required": False, "human": False, "decision": "auto_approve"}
    state.setdefault("approval_log", []).append(approval)
    _record(state, "agent:approve", t0)
    if settings.require_human_approval:
        if state["approved"]:
            _console(5, "approve", "human approval received: APPROVE")
        else:
            _console(5, "approve", "human approval received: REVISE -> regenerating answer")
    else:
        _console(5, "approve", "human approval disabled - auto-approved")
    return state


def route_after_generate(state: ResearchState) -> str:
    """Choose the next node from state already committed by generation."""
    answer = (state.get("answer") or "").strip()
    failed = not answer or answer.startswith("Error generating response:")
    if state.get("pending_escalation_reason"):
        return "escalate"
    if failed and state.get("mode") == ReasoningMode.HIGH.value:
        return "approve"
    if failed:
        return "approve"
    return "verify"


def route_after_verify(state: ResearchState) -> str:
    """Route a persisted escalation request through its state-update node."""
    return "escalate" if state.get("pending_escalation_reason") else "approve"


def node_escalate(state: ResearchState, config: RunnableConfig) -> ResearchState:
    """Commit the one allowed escalation as a normal graph state update."""
    t0 = time.perf_counter()
    reason = state.get("pending_escalation_reason")
    if settings.agent_high_reasoning_escalation and not state.get("escalation_used"):
        state["escalation_used"] = True
        state["escalation_committed"] = True
        state["escalation_reason"] = reason or "unspecified_low_effort_failure"
        state["mode"] = ReasoningMode.HIGH.value
        if state.get("generation_attempts"):
            state["generation_attempts"][-1]["escalation_reason"] = state["escalation_reason"]
        logger.info("Escalating research generation to high reasoning: %s", state["escalation_reason"])
    else:
        # Defensive terminal condition: routing should never send a used or
        # disabled escalation here; don't allow a graph cycle if it does.
        state["pending_escalation_reason"] = ""
        state["escalation_committed"] = False
        state["verification_status"] = "escalation_unavailable"
        state["verification_note"] = "High-reasoning escalation was already used or disabled."
    state["pending_escalation_reason"] = ""
    _record(state, "agent:escalate", t0)
    _console(3, "escalate", f"using high reasoning once; reason: {state.get('escalation_reason')}")
    return state


def route_after_escalate(state: ResearchState) -> str:
    """Only continue when the escalation node committed the high-mode state."""
    return "generate" if state.get("escalation_committed") else "approve"


def route_after_approve(state: ResearchState) -> str:
    """Loop back to regeneration when a researcher rejects the draft."""
    return "end" if state.get("approved") else "generate"


_graph = StateGraph(ResearchState)
_graph.add_node("classify", node_classify)
_graph.add_node("retrieve", node_retrieve)
_graph.add_node("generate", node_generate)
_graph.add_node("verify", node_verify)
_graph.add_node("escalate", node_escalate)
_graph.add_node("approve", node_approve)
_graph.add_edge(START, "classify")
_graph.add_edge("classify", "retrieve")
_graph.add_edge("retrieve", "generate")
_graph.add_conditional_edges(
    "generate", route_after_generate,
    {"escalate": "escalate", "verify": "verify", "approve": "approve"},
)
_graph.add_conditional_edges(
    "verify", route_after_verify,
    {"escalate": "escalate", "approve": "approve"},
)
_graph.add_conditional_edges(
    "escalate", route_after_escalate,
    {"generate": "generate", "approve": "approve"},
)
_graph.add_conditional_edges(
    "approve",
    route_after_approve,
    {"generate": "generate", "end": END},
)

# MemorySaver keeps per-run state (thread_id). Swap for a Postgres/SQLite
# checkpointer when runs must survive process restarts.
research_graph = _graph.compile(checkpointer=MemorySaver())


async def run_research(
    query: str,
    db,
    *,
    include_eval_data: bool = False,
    final_chunk_count: Optional[int] = None,
) -> Dict[str, Any]:
    """Run the research agent for one query. Returns the answer + audit info."""
    thread_id = str(uuid.uuid4())
    config: RunnableConfig = {
        "configurable": {"db": db, "thread_id": thread_id},
    }
    result = await research_graph.ainvoke(
        {
            "query": query,
            "final_chunk_count": final_chunk_count or settings.max_results,
            "usage": {},
            "budget_used": 0,
            "tool_log": [],
            "step_log": [],
            "call_log": [],
            "approval_log": [],
        },
        config=config,
    )

    eval_fields = {
        "call_trace": result.get("call_log", []),
        "approval_trace": result.get("approval_log", []),
    }
    if include_eval_data:
        eval_fields["eval_context"] = result.get("context") or []

    if "__interrupt__" in result:
        # Paused at the human-approval gate.
        eval_fields["approval_trace"] = [
            {"required": True, "human": True, "decision": "pending"}
        ]
        return {
            "query": query,
            "status": "pending_approval",
            "thread_id": thread_id,
            "approval_round": 0,
            "answer": result.get("answer", ""),
            "mode": result.get("mode"),
            "generation_policy": result.get("generation_policy"),
            "verified": result.get("verified"),
            "verification_status": result.get("verification_status"),
            "generation_attempts": result.get("generation_attempts", []),
            "retrieved_source_refs": _retrieved_source_refs(result.get("context") or []),
            "escalation_used": result.get("escalation_used", False),
            "escalation_reason": result.get("escalation_reason"),
            "verification_note": result.get("verification_note"),
            "sources": (result.get("context") or [])[:3],
            "tool_log": result.get("tool_log", []),
            "step_log": result.get("step_log", []),
            "usage": result.get("usage") or {},
            **eval_fields,
        }

    return {
        "query": query,
        "status": "complete",
        "thread_id": thread_id,
        "answer": result.get("answer", ""),
        "mode": result.get("mode"),
        "generation_policy": result.get("generation_policy"),
        "verified": result.get("verified"),
        "verification_status": result.get("verification_status"),
        "generation_attempts": result.get("generation_attempts", []),
        "retrieved_source_refs": _retrieved_source_refs(result.get("context") or []),
        "escalation_used": result.get("escalation_used", False),
        "escalation_reason": result.get("escalation_reason"),
        "approved": result.get("approved"),
        "note": result.get("note"),
        "verification_note": result.get("verification_note"),
        "sources": (result.get("context") or [])[:3],
        "tool_log": result.get("tool_log", []),
        "step_log": result.get("step_log", []),
        "usage": result.get("usage") or {},
        **eval_fields,
    }


async def resume_approval(
    thread_id: str,
    db,
    decision: str,
    feedback: Optional[str] = None,
    approval_round: int = 0,
) -> Dict[str, Any]:
    """Resume a run paused at the approval gate. decision: 'approve' | 'revise'."""
    config: RunnableConfig = {
        "configurable": {"db": db, "thread_id": thread_id},
    }
    result = await research_graph.ainvoke(
        Command(resume={"decision": decision, "feedback": feedback or ""}),
        config=config,
    )
    if "__interrupt__" in result:
        # A revised draft has passed through verification and needs a new
        # human decision before the workflow can finish.
        return {
            "thread_id": thread_id,
            "status": "pending_approval",
            "approval_round": approval_round + 1,
            "answer": result.get("answer", ""),
            "verified": result.get("verified"),
            "verification_note": result.get("verification_note"),
            "sources": (result.get("context") or [])[:3],
            "tool_log": result.get("tool_log", []),
            "step_log": result.get("step_log", []),
            "call_trace": result.get("call_log", []),
            "approval_trace": result.get("approval_log", []),
            "usage": result.get("usage") or {},
        }
    return {
        "thread_id": thread_id,
        "status": "complete",
        "approval_round": approval_round,
        "answer": result.get("answer", ""),
        "approved": result.get("approved"),
        "sources": (result.get("context") or [])[:3],
        "tool_log": result.get("tool_log", []),
        "step_log": result.get("step_log", []),
        "call_trace": result.get("call_log", []),
        "approval_trace": result.get("approval_log", []),
        "usage": result.get("usage") or {},
    }
