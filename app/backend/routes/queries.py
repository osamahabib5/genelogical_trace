"""
API routes for genealogical queries and retrieval
"""

import logging
import time
import re
import asyncio
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from typing import List, Optional
from pydantic import BaseModel

from database import (
    AsyncSessionLocal,
    AzureAsyncSessionLocal,
    QueryHistory,
    ResearchApprovalState,
)
from config import settings
from embedding_service import embedding_service
from retrieval_service import RetrievalService
from llm_service import llm_service, classify_generation_policy
from rag_logging import rag_event_context, step_timer, estimate_llm_cost, deepseek_pricing_rate
from document_processor import DocumentProcessor
from answer_verifier import verify_answer
from idempotency import (
    IdempotencyClaim,
    claim_idempotency,
    complete_idempotency,
    fail_idempotency,
)

logger = logging.getLogger(__name__)
router = APIRouter()


class AskRequest(BaseModel):
    query: str
    include_context: bool = True


class SearchRequest(BaseModel):
    query: str
    include_documents: bool = True
    include_ancestry_data: bool = True


class ReviewFeedback(BaseModel):
    feedback: Optional[str] = None


async def get_db():
    async with AsyncSessionLocal() as db:
        yield db


async def _save_query_history(
    db: AsyncSession,
    query: str,
    results: dict,
    *,
    idempotency_claim: Optional[IdempotencyClaim] = None,
    response: Optional[dict] = None,
) -> None:
    db.add(QueryHistory(query_text=query, results=results))
    await complete_idempotency(
        db,
        idempotency_claim,
        response if response is not None else results,
        commit=False,
    )
    await db.commit()
    if AzureAsyncSessionLocal:
        try:
            async with AzureAsyncSessionLocal() as azure_db:
                azure_db.add(QueryHistory(query_text=query, results=results))
                await azure_db.commit()
        except Exception as exc:
            logger.warning("Could not save Azure query history (%s)", type(exc).__name__)


def extract_keywords(query: str) -> Optional[str]:
    """
    Extract capitalized names/places from query to use as keyword filter.
    e.g. "Tell me about Harriet Gowen" -> "Harriet Gowen"
    """
    # Find sequences of capitalized words (names, places)
    matches = re.findall(r'\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+\b', query)
    if matches:
        # Return the longest match (most specific name)
        keyword = max(matches, key=len)
        logger.info(f"Extracted keyword from query: '{keyword}'")
        return keyword

    # Single capitalized word fallback
    single = re.findall(r'\b[A-Z][a-z]{2,}\b', query)
    # Filter out common question words
    stopwords = {'Tell', 'Who', 'What', 'When', 'Where', 'Why', 'How',
                 'Did', 'Does', 'The', 'Was', 'Were', 'Are', 'Find',
                 'Give', 'Show', 'List', 'Describe', 'Explain'}
    single = [w for w in single if w not in stopwords]
    if single:
        logger.info(f"Extracted single keyword from query: '{single[0]}'")
        return single[0]

    return None


SMALL_TALK_PATTERNS = [
    r"^(hi|hello|hey|hiya|howdy|yo)( there)?[.! ]*$",
    r"^(?:(hi|hello|hey)[, ]+)?how are you( doing)?[.!? ]*$",
    r"^(hi|hello|hey)[, ]+how('s| is) it going[.!? ]*$",
    r"^what('s| is) (your|my) name[.!? ]*$",
    r"^who am i[.!? ]*$",
    r"^(thanks|thank you)[.! ]*$",
    r"^good (morning|afternoon|evening)[.! ]*$",
    r"^(bye|goodbye|see you)[.! ]*$",
    r"^what can you do[.!? ]*$",
]

# Clear non-archive intents that can be answered with one short LLM call.
# Ambiguous questions are kept on the research path so legitimate questions
# about unfamiliar uploaded material are not accidentally discarded.
OFF_TOPIC_PATTERNS = [
    r"\b(weather|forecast|temperature today)\b",
    r"\b(recipe|recipes|cook|cooking|bake|ingredients)\b",
    r"\b(nba|nfl|mlb|nhl|soccer|football scores?|sports scores?|playoffs?)\b",
    r"\b(stock price|stock market|crypto(currency)?|bitcoin|investment advice)\b",
    r"\b(write|draft) (me )?(an? )?(email|cover letter|resume|linkedin message)\b",
    r"\b(python|javascript|typescript|programming|debug (my )?code|write code|"
    r"fastapi|kubernetes|docker|azure|postgresql|sql query|gin index|langgraph)\b",
    r"\b(flight|hotel|vacation|travel itinerary|restaurant recommendation)\b",
    r"\b(medical advice|diagnose my|symptoms of|treatment for)\b",
    r"\b(current news|latest news|today's news|president of|election results)\b",
]

ARCHIVE_SCOPE_HINTS = re.compile(
    r"\b(genealog\w*|ancestr\w*|ancestor\w*|lineage|family tree|"
    r"african american|civil war|historical record\w*|archive\w*|"
    r"document\w*|uploaded|source\w*|footnote\w*|citation\w*|"
    r"journal\w*|article\w*|ledger\w*|military service|census|"
    r"enslav\w*|descendant\w*|birth record\w*|death record\w*)\b",
    re.IGNORECASE,
)

# Minimum similarity for a retrieved chunk to be considered relevant enough
# to show as a source.
RELEVANCE_THRESHOLD = 0.35

# Returned when the answer verifier rejects a draft as unsupported.
HONESTY_REFUSAL_MESSAGE = (
    "I could not verify this answer against the retrieved documents, so I "
    "am declining to state it. The information needed to answer this "
    "question may not be in the uploaded documents."
)


def is_small_talk(query: str) -> bool:
    """True for greetings and other off-topic chit-chat."""
    q = query.lower().strip()
    return any(re.search(pattern, q) for pattern in SMALL_TALK_PATTERNS)


def should_bypass_research(query: str) -> bool:
    """Skip retrieval/verification/review for greetings and obvious off-topic asks."""
    if is_small_talk(query):
        return True
    if ARCHIVE_SCOPE_HINTS.search(query):
        return False
    q = query.lower().strip()
    return any(re.search(pattern, q) for pattern in OFF_TOPIC_PATTERNS)


OUT_OF_SCOPE_REPLY_PROMPT = """You are a brief, courteous assistant for an African American genealogy and historical-document research application.
If the user is greeting you or making small talk, respond naturally in one short sentence, then invite a question about genealogy or uploaded documents.
For any other unrelated request, do not answer its factual or technical content. Briefly explain that you can help with African American genealogy and the uploaded documents, then invite a relevant question.
Keep the response to one or two short sentences. Do not claim to have searched documents."""


@router.post("/search")
async def search_ancestry(
    request: SearchRequest,
    db: AsyncSession = Depends(get_db),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    query = request.query
    include_documents = request.include_documents
    include_ancestry_data = request.include_ancestry_data
    idempotency_claim = None

    try:
        idempotency_claim = await claim_idempotency(
            db,
            scope="query-search",
            key=idempotency_key,
            payload=request.model_dump(),
        )
        if idempotency_claim and idempotency_claim.is_replay:
            return idempotency_claim.cached_response

        with rag_event_context("query", query_text=query) as event:
            with step_timer(event, "embed query"):
                query_embedding = await embedding_service.aembed_text(query)
            event["api_calls_made"].append(f"embedding ({settings.embedding_provider})")

            with step_timer(event, "keyword extraction"):
                keyword = extract_keywords(query)

            results = {
                "query": query,
                "document_chunks": [],
                "ancestry_records": [],
                "entities": {}
            }
            with step_timer(event, "vector retrieval"):
                if include_documents:
                    if settings.hybrid_search:
                        results["document_chunks"] = await RetrievalService.search_hybrid_chunks(
                            db, query_embedding, query, top_k=settings.max_results
                        )
                        event["tools_called"].append("RetrievalService.search_hybrid_chunks")
                    else:
                        results["document_chunks"] = await RetrievalService.search_similar_chunks(
                            db, query_embedding, keyword=keyword, top_k=settings.max_results
                        )
                        event["tools_called"].append("RetrievalService.search_similar_chunks")
                if include_ancestry_data:
                    if settings.hybrid_search:
                        results["ancestry_records"] = await RetrievalService.search_hybrid_ancestry(
                            db, query_embedding, query
                        )
                        event["tools_called"].append("RetrievalService.search_hybrid_ancestry")
                    else:
                        results["ancestry_records"] = await RetrievalService.search_ancestry_data(db, query_embedding)
                        event["tools_called"].append("RetrievalService.search_ancestry_data")
            with step_timer(event, "entity extraction"):
                results["entities"] = DocumentProcessor.extract_genealogical_entities(query)
            event["final_response"] = (
                f"Search returned {len(results['document_chunks'])} chunks and "
                f"{len(results['ancestry_records'])} ancestry records"
            )

        try:
            await _save_query_history(
                db,
                query,
                results,
                idempotency_claim=idempotency_claim,
                response=results,
            )
        except Exception as e:
            if idempotency_claim:
                raise
            logger.warning(f"Could not save query history: {e}")

        return results

    except HTTPException:
        await fail_idempotency(db, idempotency_claim)
        raise
    except Exception as e:
        await fail_idempotency(db, idempotency_claim)
        logger.error(f"Error searching ancestry: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/ask")
async def ask_chatbot(
    request: AskRequest,
    db: AsyncSession = Depends(get_db),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    query = request.query
    include_context = request.include_context
    idempotency_claim = None
    generation_policy = classify_generation_policy(
        query, short_reply=is_small_talk(query)
    )

    try:
        idempotency_claim = await claim_idempotency(
            db,
            scope="query-ask",
            key=idempotency_key,
            payload=request.model_dump(),
        )
        if idempotency_claim and idempotency_claim.is_replay:
            return idempotency_claim.cached_response

        start_time = time.time()
        context = []

        with rag_event_context("query", query_text=query) as event:
            if is_small_talk(query):
                # Chit-chat: skip embedding + retrieval entirely. No context
                # is fed to the LLM and no sources are shown for greetings.
                with step_timer(event, "skip embedding + retrieval (small talk)"):
                    pass
            else:
                with step_timer(event, "embed query"):
                    query_embedding = await embedding_service.aembed_text(query)
                event["api_calls_made"].append(f"embedding ({settings.embedding_provider})")

                # Extract keywords from query for smarter retrieval
                with step_timer(event, "keyword extraction"):
                    keyword = extract_keywords(query)
                logger.info(f"Query: '{query}' | Keyword extracted: '{keyword}'")

                if include_context:
                    with step_timer(event, "vector retrieval"):
                        if settings.hybrid_search:
                            document_chunks = await RetrievalService.search_hybrid_chunks(
                                db, query_embedding, query, top_k=settings.max_results
                            )
                            ancestry_records = await RetrievalService.search_hybrid_ancestry(
                                db, query_embedding, query, top_k=5
                            )
                            event["tools_called"].extend([
                                "RetrievalService.search_hybrid_chunks",
                                "RetrievalService.search_hybrid_ancestry",
                            ])
                        else:
                            document_chunks = await RetrievalService.search_similar_chunks(
                                db, query_embedding, top_k=settings.max_results, keyword=keyword
                            )
                            ancestry_records = await RetrievalService.search_ancestry_data(
                                db, query_embedding, top_k=5
                            )
                            event["tools_called"].extend([
                                "RetrievalService.search_similar_chunks",
                                "RetrievalService.search_ancestry_data",
                            ])
                    with step_timer(event, "context assembly"):
                        context.extend(document_chunks)
                        context.extend(ancestry_records)

            logger.info(f"Total context sources: {len(context)}")

            with step_timer(event, "llm answer generation") as llm_step:
                response, usage = llm_service.generate_response_with_usage(
                    query,
                    context,
                    thinking_mode=generation_policy.extended_reasoning,
                    reasoning_mode=generation_policy.reasoning_effort,
                    max_completion_tokens=generation_policy.completion_token_limit,
                    answer_instruction=generation_policy.answer_instruction,
                )
            generation_mode = getattr(llm_service, "last_reasoning_mode", None)
            event["response_time_seconds"] = llm_step["seconds"]
            event["api_calls_made"].append(f"llm ({settings.llm_provider})")
            event["input_tokens"] = (usage or {}).get("prompt_tokens")
            event["output_tokens"] = (usage or {}).get("completion_tokens")
            event["input_cache_hit_tokens"] = (usage or {}).get("prompt_cache_hit_tokens")
            event["input_cache_miss_tokens"] = (usage or {}).get("prompt_cache_miss_tokens")

            # Security guardrail: a second LLM pass audits the draft answer
            # against the retrieved context. A draft ruled "unsupported"
            # (hallucinated claims, or the model followed instructions
            # embedded in the documents) is replaced by an honest refusal —
            # the honesty rule enforced by the verifier agent.
            if (
                settings.verify_answers
                and response
                and not response.startswith("Error generating response")
                and not is_small_talk(query)
                and context
            ):
                with step_timer(event, "answer verification") as verify_step:
                    verification = await asyncio.to_thread(verify_answer, query, response, context)
                verify_step["verdict"] = verification.get("verdict")
                verify_step["reason"] = verification.get("reason")
                v_usage = verification.get("usage") or {}
                verify_step["input_tokens"] = v_usage.get("prompt_tokens")
                verify_step["output_tokens"] = v_usage.get("completion_tokens")
                verify_step["estimated_cost_usd"] = estimate_llm_cost(
                    provider=settings.llm_provider,
                    model=llm_service.get_active_model_name(),
                    input_tokens=v_usage.get("prompt_tokens"),
                    output_tokens=v_usage.get("completion_tokens"),
                    input_cache_hit_tokens=v_usage.get("prompt_cache_hit_tokens"),
                    input_cache_miss_tokens=v_usage.get("prompt_cache_miss_tokens"),
                )
                event["tools_called"].append("AnswerVerifier.verify_answer")
                event["api_calls_made"].append(f"llm verifier ({settings.llm_provider})")

                verdict = verification.get("verdict")
                if verdict == "unsupported":
                    logger.warning(
                        "Answer verifier REJECTED draft answer: %s",
                        verification.get("reason"),
                    )
                    response = HONESTY_REFUSAL_MESSAGE
                elif verdict not in {"supported", "partial"}:
                    # verifier_error -> fail open, keep the draft answer.
                    logger.warning(
                        "Answer verifier failed open: %s",
                        verification.get("reason"),
                    )
                else:
                    logger.info(
                        "Answer verifier verdict=%s: %s",
                        verdict,
                        verification.get("reason"),
                    )

            event["final_response"] = response
            event["pricing_rate"] = (
                deepseek_pricing_rate()
                if settings.llm_provider == "deepseek"
                else "flat"
            )
            event["reasoning_mode"] = generation_mode
            event["generation_policy"] = generation_policy.as_dict()
            event["completion_token_limit"] = generation_policy.completion_token_limit
            event["estimated_cost_usd"] = estimate_llm_cost(
                provider=settings.llm_provider,
                model=llm_service.get_active_model_name(),
                input_tokens=event["input_tokens"],
                output_tokens=event["output_tokens"],
                input_cache_hit_tokens=event["input_cache_hit_tokens"],
                input_cache_miss_tokens=event["input_cache_miss_tokens"],
            )

        elapsed = round(time.time() - start_time, 2)
        logger.info(f"Query answered in {elapsed}s")

        # Only show sources when the query is on-topic: skip greetings /
        # chit-chat and queries whose best retrieved chunk is below the
        # relevance threshold.
        best_score = max(
            (
                float(src.get("similarity_score") or 0)
                for src in context
                if isinstance(src, dict) and "similarity_score" in src
            ),
            default=0.0,
        )
        show_sources = not is_small_talk(query) and best_score >= RELEVANCE_THRESHOLD
        logger.info(f"Sources shown: {show_sources} | best similarity: {best_score:.3f}")

        # Enrich sources with page numbers
        enriched_sources = []
        if show_sources:
            for src in context[:3]:
                enriched = dict(src)
                if 'chunk_number' in enriched:
                    enriched['page_number'] = (enriched['chunk_number'] // 3) + 1
                enriched_sources.append(enriched)

        response_body = {
            "query": query,
            "response": response,
            "context_sources": len(context),
            "response_time_seconds": elapsed,
            "sources": enriched_sources
        }
        try:
            await _save_query_history(
                db,
                query,
                {"response": response, "context_count": len(context), "response_time": elapsed},
                idempotency_claim=idempotency_claim,
                response=response_body,
            )
        except Exception as e:
            if idempotency_claim:
                raise
            logger.warning(f"Could not save query history: {e}")

        return response_body

    except HTTPException:
        await fail_idempotency(db, idempotency_claim)
        raise
    except Exception as e:
        await fail_idempotency(db, idempotency_claim)
        logger.error(f"Error in chatbot query: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/research")
async def research_agent(
    request: AskRequest,
    db: AsyncSession = Depends(get_db),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    """
    Multi-step LangGraph research agent (classify -> retrieve -> generate ->
    verify -> approve). Falls back to the direct RAG path if the agent fails,
    so callers always get an answer.
    """
    query = request.query
    start_time = time.time()
    idempotency_claim = await claim_idempotency(
        db,
        scope="query-research",
        key=idempotency_key,
        payload=request.model_dump(),
    )
    if idempotency_claim and idempotency_claim.is_replay:
        return idempotency_claim.cached_response

    if should_bypass_research(query):
        # Save the costly retrieval, citation-verifier, and human-review stages
        # for genealogy/document questions. A single short, non-reasoning LLM
        # completion handles greetings and clearly unrelated requests.
        with rag_event_context("query", query_text=query) as event:
            with step_timer(event, "intent gate: bypass research workflow"):
                pass
            with step_timer(event, "brief out-of-scope response") as llm_step:
                try:
                    response, usage = llm_service.generate_response_with_usage(
                        query,
                        [],
                        system_prompt=OUT_OF_SCOPE_REPLY_PROMPT,
                        thinking_mode=False,
                        reasoning_mode="low",
                        max_completion_tokens=128,
                        answer_instruction="Reply briefly and directly in one or two sentences.",
                    )
                except Exception:
                    await fail_idempotency(db, idempotency_claim)
                    raise
            event["api_calls_made"].append(f"llm ({settings.llm_provider})")
            event["final_response"] = response
            event["reasoning_mode"] = getattr(
                llm_service, "last_reasoning_mode", "low"
            )
            event["generation_policy"] = classify_generation_policy(
                query, short_reply=True
            ).as_dict()
            event["completion_token_limit"] = 128
            event["input_tokens"] = (usage or {}).get("prompt_tokens")
            event["output_tokens"] = (usage or {}).get("completion_tokens")
            event["input_cache_hit_tokens"] = (usage or {}).get("prompt_cache_hit_tokens")
            event["input_cache_miss_tokens"] = (usage or {}).get("prompt_cache_miss_tokens")
            event["estimated_cost_usd"] = estimate_llm_cost(
                provider=settings.llm_provider,
                model=llm_service.get_active_model_name(),
                input_tokens=event["input_tokens"],
                output_tokens=event["output_tokens"],
                input_cache_hit_tokens=event["input_cache_hit_tokens"],
                input_cache_miss_tokens=event["input_cache_miss_tokens"],
            )
            event["response_time_seconds"] = llm_step["seconds"]

        logger.info("Research workflow bypassed for greeting/off-topic query")
        response_body = {
            "query": query,
            "response": response,
            "status": "complete",
            "agent": False,
            "research_bypassed": True,
            "bypass_reason": "greeting_or_off_topic",
            "reasoning_mode": getattr(llm_service, "last_reasoning_mode", "low"),
            "sources": [],
            "response_time_seconds": round(time.time() - start_time, 2),
        }
        try:
            await complete_idempotency(db, idempotency_claim, response_body)
        except Exception as exc:
            await fail_idempotency(db, idempotency_claim)
            raise HTTPException(
                status_code=503,
                detail="Could not cache the research response; retry with the same Idempotency-Key.",
            ) from exc
        return response_body

    print(f"\n=== LANGGRAPH RESEARCH RUN ===\nquery: {query}", flush=True)

    try:
        with rag_event_context("query", query_text=query) as event:
            from agent_orchestration import run_research  # lazy: langgraph optional

            result = await run_research(query, db)

            event["steps_taken"].extend(result.get("step_log", []))
            event["tools_called"].extend(result.get("tool_log", []))
            event["api_calls_made"].append(f"llm ({settings.llm_provider})")
            event["final_response"] = result.get("answer", "")
            event["reasoning_mode"] = result.get("mode")
            event["generation_policy"] = result.get("generation_policy")
            event["agent_diagnostics"] = {
                "generation_attempts": result.get("generation_attempts", []),
                "verification_status": result.get("verification_status"),
                "verification_note": result.get("verification_note"),
                "escalation_used": result.get("escalation_used", False),
                "escalation_reason": result.get("escalation_reason"),
                "retrieved_source_refs": result.get("retrieved_source_refs", {}),
                "privacy_note": "Draft and verifier text are capped; retrieved passage text is excluded.",
            }
            event["completion_token_limit"] = (
                (result.get("generation_policy") or {}).get("completion_token_limit")
            )
            usage = result.get("usage") or {}
            event["input_tokens"] = usage.get("prompt_tokens")
            event["output_tokens"] = usage.get("completion_tokens")
            event["input_cache_hit_tokens"] = usage.get("prompt_cache_hit_tokens")
            event["input_cache_miss_tokens"] = usage.get("prompt_cache_miss_tokens")
            event["pricing_rate"] = (
                deepseek_pricing_rate()
                if settings.llm_provider == "deepseek"
                else "flat"
            )
            event["estimated_cost_usd"] = estimate_llm_cost(
                provider=settings.llm_provider,
                model=llm_service.get_active_model_name(),
                input_tokens=event["input_tokens"],
                output_tokens=event["output_tokens"],
                input_cache_hit_tokens=event["input_cache_hit_tokens"],
                input_cache_miss_tokens=event["input_cache_miss_tokens"],
            )

        print(
            f"[LANGGRAPH] done: status={result.get('status')} mode={result.get('mode')} "
            f"verified={result.get('verified')} approved={result.get('approved')} "
            f"tools={len(result.get('tool_log', []))} steps={len(result.get('step_log', []))}",
            flush=True,
        )

        response_body = {
            "query": query,
            "response": result.get("answer", ""),
            "status": result.get("status", "complete"),
            "verified": result.get("verified"),
            "approved": result.get("approved"),
            "verification_note": result.get("verification_note"),
            "reasoning_mode": result.get("mode"),
            "thread_id": result.get("thread_id"),
            "approval_round": result.get("approval_round", 0),
            "sources": result.get("sources", []),
            "response_time_seconds": round(time.time() - start_time, 2),
            "agent": True,
        }
        if result.get("status") == "pending_approval" and result.get("thread_id"):
            db.add(ResearchApprovalState(
                thread_id=result["thread_id"],
                current_round=0,
                state="pending",
                updated_at=datetime.now(timezone.utc),
            ))
        try:
            await complete_idempotency(db, idempotency_claim, response_body)
            if idempotency_claim is None:
                await db.commit()
        except Exception as exc:
            await fail_idempotency(db, idempotency_claim)
            raise HTTPException(
                status_code=503,
                detail="Could not cache the research response; retry with the same Idempotency-Key.",
            ) from exc
        return response_body

    except HTTPException:
        await fail_idempotency(db, idempotency_claim)
        raise
    except Exception as e:
        print(f"[LANGGRAPH] agent failed ({e}) - falling back to direct RAG", flush=True)
        logger.warning(f"Research agent failed ({e}); falling back to direct RAG")
        try:
            embedding = await embedding_service.aembed_text(query)
            chunks = (
                await RetrievalService.search_hybrid_chunks(db, embedding, query, top_k=settings.max_results)
                if settings.hybrid_search
                else await RetrievalService.search_similar_chunks(
                    db, embedding, top_k=settings.max_results,
                    candidate_k=settings.retrieval_candidate_k,
                )
            )
            fallback_policy = classify_generation_policy(query)
            response, _ = llm_service.generate_response_with_usage(
                query,
                chunks,
                thinking_mode=fallback_policy.extended_reasoning,
                reasoning_mode=fallback_policy.reasoning_effort,
                max_completion_tokens=fallback_policy.completion_token_limit,
                answer_instruction=fallback_policy.answer_instruction,
            )
        except Exception:
            await fail_idempotency(db, idempotency_claim)
            raise
        response_body = {
            "query": query,
            "response": response,
            "status": "complete",
            "agent": False,
            "fallback": True,
            "sources": chunks[:3],
            "response_time_seconds": round(time.time() - start_time, 2),
        }
        try:
            await complete_idempotency(db, idempotency_claim, response_body)
        except Exception as exc:
            await fail_idempotency(db, idempotency_claim)
            raise HTTPException(
                status_code=503,
                detail="Could not cache the research response; retry with the same Idempotency-Key.",
            ) from exc
        return response_body


@router.post("/research/{thread_id}/approve")
async def research_approve(
    thread_id: str,
    decision: str = "approve",
    review: Optional[ReviewFeedback] = None,
    db: AsyncSession = Depends(get_db),
    approval_round: int = 0,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    """Resume a research run paused at the human-approval gate."""
    if decision not in {"approve", "revise"}:
        raise HTTPException(status_code=400, detail="decision must be 'approve' or 'revise'")
    feedback = review.feedback if review else None
    if decision == "revise" and not (feedback or "").strip():
        raise HTTPException(
            status_code=400,
            detail="feedback is required when requesting a revision",
        )
    if approval_round < 0:
        raise HTTPException(status_code=400, detail="approval_round must be non-negative")
    if not idempotency_key:
        raise HTTPException(
            status_code=400,
            detail="Idempotency-Key is required for approval and revision commands.",
        )
    command_key = idempotency_key.strip()
    if not command_key or len(command_key) > 200:
        raise HTTPException(status_code=400, detail="Invalid Idempotency-Key header")
    try:
        claim = await claim_idempotency(
            db,
            scope=f"research-approval:{thread_id}",
            key=f"round-{approval_round}",
            payload={
                "thread_id": thread_id,
                "approval_round": approval_round,
                "decision": decision,
                "feedback": feedback or "",
                "command_key": command_key,
            },
        )
        if claim and claim.is_replay:
            return claim.cached_response

        approval_state = (
            await db.execute(
                select(ResearchApprovalState)
                .where(ResearchApprovalState.thread_id == thread_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if approval_state is None or approval_state.state != "pending":
            raise HTTPException(
                status_code=409,
                detail="This research thread is not awaiting an approval decision.",
            )
        if approval_state.current_round != approval_round:
            raise HTTPException(
                status_code=409,
                detail="This approval round is no longer current.",
            )

        from agent_orchestration import resume_approval
        response_body = await resume_approval(
            thread_id,
            db,
            decision,
            feedback=feedback,
            approval_round=approval_round,
        )
        if response_body.get("status") == "pending_approval":
            approval_state.current_round = response_body.get(
                "approval_round", approval_round + 1
            )
        else:
            approval_state.state = "completed"
        approval_state.updated_at = datetime.now(timezone.utc)
        await complete_idempotency(db, claim, response_body)
        return response_body
    except Exception as e:
        if "claim" in locals():
            await fail_idempotency(db, claim)
        if isinstance(e, HTTPException):
            raise
        raise HTTPException(status_code=400, detail=f"Could not resume run: {e}")


@router.get("/person/{name}")
async def search_person(name: str, db: AsyncSession = Depends(get_db)):
    try:
        records = await RetrievalService.search_by_person_name(db, name)
        return {"person": name, "records_found": len(records), "records": records}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/family/{person_name}")
async def search_family_tree(person_name: str, db: AsyncSession = Depends(get_db)):
    try:
        connected_records = await RetrievalService.search_connected_ancestry(db, person_name)
        return {"anchor_person": person_name, "connected_records": len(connected_records), "family_tree": connected_records}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/documents/{doc_type}")
async def get_documents_by_type(doc_type: str, db: AsyncSession = Depends(get_db)):
    try:
        if doc_type.lower() not in ['journal', 'application']:
            raise HTTPException(status_code=400, detail="Invalid document type. Use 'journal' or 'application'")
        documents = await RetrievalService.get_documents_by_type(db, doc_type.lower())
        return {"document_type": doc_type, "count": len(documents), "documents": documents}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/history")
async def get_query_history(skip: int = 0, limit: int = 10, db: AsyncSession = Depends(get_db)):
    try:
        query_records = (await db.execute(
            select(QueryHistory)
            .order_by(QueryHistory.query_date.desc())
            .offset(skip)
            .limit(limit)
        )).scalars().all()
        return {
            "total": len(query_records),
            "queries": [
                {
                    "id": q.id,
                    "query": q.query_text,
                    "date": q.query_date.isoformat() if q.query_date else None,
                    "relevance_score": q.relevance_score
                }
                for q in query_records
            ]
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
