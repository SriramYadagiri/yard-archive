"""
rerank.py — takes the top-N hybrid (vector + BM25) search hits and asks
an LLM to judge each candidate on structured signals, then does scoring,
sorting, and per-episode diversity filtering in Python.

The public entry point is search_moments(), which picks the best mode
that is available:
  - "hybrid":  vector + BM25 candidates, reranked by the LLM (needs
               OPENAI_API_KEY and the ChromaDB index)
  - "keyword": BM25 only, used when no API key is configured or when an
               OpenAI call fails, so search keeps working (without
               semantic matching or LLM reranking) instead of erroring.
"""

import json
import os
import re
import sys
from dotenv import load_dotenv
from openai import OpenAI

from bm25_search import bm25_search
from hybrid_search import hybrid_search

load_dotenv()

# gpt-4o-mini shuts down on Jan 14, 2027; OpenAI's recommended replacement
# is gpt-6-luna. Override with OPENAI_CHAT_MODEL if needed.
CHAT_MODEL = os.getenv("OPENAI_CHAT_MODEL", "gpt-6-luna")
CANDIDATE_K = 30
MAX_PER_EPISODE = 2
MIN_SCORE = 15
# The weighted score alone lets irrelevant excerpts through: when the query
# names no person, person_match is 10, so a candidate with answers_query=0
# and complete_moment=7 still scores 17.75, above MIN_SCORE. Require the
# excerpt to actually address the query as well.
MIN_ANSWERS_QUERY = float(os.getenv("MIN_ANSWERS_QUERY", "4"))
KEYWORD_TOP_K = 20

client = None


def openai_configured():
    return bool(os.getenv("OPENAI_API_KEY", "").strip())


def get_client():
    global client
    if client is None:
        client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"), timeout=45.0, max_retries=1)
    return client


def build_prompt(query, hits):
    candidates = []
    for i, hit in enumerate(hits):
        candidates.append({
            "index": i,
            "episode": hit["title"],
            "chapter": hit["chapter"],
            "speakers": hit["speakers"],
            "speaker_confidence": hit["speaker_confidence"],
            "text": hit["text"],
        })

    return f"""You are judging podcast transcript excerpts for a search query.

Query: "{query}"

Candidates:
{json.dumps(candidates, indent=2)}

Each candidate's text may include multiple speakers' lines in order, and
may be tagged with a chapter title in brackets if the episode has chapters.
Treat the chapter title as supporting context only -- base answers_query
and complete_moment on what the actual dialogue says, not on whether the
chapter title sounds topically related.

For EVERY candidate, judge these signals honestly:
- answers_query: how directly this excerpt addresses the query (0-10)
- person_match: if the query names/implies a specific person, how clearly
  that person is a speaker here (0-10; use 10 if the query names no one)
- complete_moment: whether this captures a full moment/exchange rather
  than a cut-off fragment (0-10)

Be skeptical of person_match when speaker_confidence is low, since the
speaker attribution itself may be wrong in that case.

Respond with ONLY a JSON array, one object per candidate, in this exact
shape (no prose, no markdown fences):
[
  {{"index": 0, "answers_query": 8, "person_match": 10, "complete_moment": 7}},
  ...
]"""


def remove_chapter_brackets(text):
    return re.sub(r'\[.*?\]', '', text, count=1).strip()


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def score_candidate(judgment):
    return (
        judgment["answers_query"] * 2
        + judgment["person_match"] * 1.25
        + judgment["complete_moment"] * 0.75
    )


def _chat_params():
    """GPT-6 models reject temperature=0 while reasoning is on, and spend
    reasoning tokens (cost and latency) by default. Reranking is a
    structured judging task, so turn reasoning off and keep temperature 0."""
    if CHAT_MODEL.startswith("gpt-6"):
        return {"reasoning_effort": "none", "temperature": 0}
    return {"temperature": 0}


def parse_judgments(raw, hit_count):
    """Return a list of validated judgments, or None if unusable."""
    raw = (raw or "").strip()
    raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if isinstance(data, dict):
        # tolerate {"results": [...]} style wrappers
        lists = [v for v in data.values() if isinstance(v, list)]
        data = lists[0] if len(lists) == 1 else None
    if not isinstance(data, list):
        return None

    parsed = []
    seen = set()
    for j in data:
        if not isinstance(j, dict):
            continue
        idx = j.get("index")
        if isinstance(idx, str) and idx.isdigit():
            idx = int(idx)
        if not isinstance(idx, int) or isinstance(idx, bool) or not 0 <= idx < hit_count or idx in seen:
            continue
        values = {k: _number(j.get(k)) for k in ("answers_query", "person_match", "complete_moment")}
        if any(v is None for v in values.values()):
            continue
        seen.add(idx)
        parsed.append({**values, "index": idx})
    return parsed or None


def _fallback_order(hits, limit=10):
    """Hybrid/BM25 order, lightly diversified, used when reranking is unavailable."""
    per_episode_count = {}
    final = []
    for hit in hits:
        count = per_episode_count.get(hit["video_id"], 0)
        if count >= MAX_PER_EPISODE:
            continue
        hit = dict(hit)
        hit["text"] = remove_chapter_brackets(hit["text"])
        final.append(hit)
        per_episode_count[hit["video_id"]] = count + 1
        if len(final) >= limit:
            break
    return final


def keyword_only(query, date_from=None, date_to=None):
    hits = bm25_search(query, top_k=CANDIDATE_K, date_from=date_from, date_to=date_to)
    return _fallback_order(hits, limit=KEYWORD_TOP_K)


def rerank(query, min_score=MIN_SCORE, max_per_episode=MAX_PER_EPISODE, date_from=None, date_to=None):
    hits = hybrid_search(query, top_k=CANDIDATE_K, date_from=date_from, date_to=date_to)

    if not hits:
        return []

    response = get_client().chat.completions.create(
        model=CHAT_MODEL,
        messages=[{"role": "user", "content": build_prompt(query, hits)}],
        **_chat_params(),
    )

    raw = response.choices[0].message.content or ""
    judgments = parse_judgments(raw, len(hits))

    if judgments is None:
        print(f"Warning: could not parse rerank response, falling back to raw order.\nRaw: {raw[:500]}")
        return _fallback_order(hits)

    scored = [(score_candidate(j), j["answers_query"], hits[j["index"]]) for j in judgments]
    scored.sort(key=lambda item: item[0], reverse=True)

    per_episode_count = {}
    final = []
    for score, answers_query, hit in scored:
        if score < min_score:
            break
        if answers_query < MIN_ANSWERS_QUERY:
            continue
        count = per_episode_count.get(hit["video_id"], 0)
        if count >= max_per_episode:
            continue
        hit["relevance_score"] = round(score, 1)
        hit["text"] = remove_chapter_brackets(hit["text"])
        final.append(hit)
        per_episode_count[hit["video_id"]] = count + 1

    return final


def search_moments(query, date_from=None, date_to=None):
    """Run the best available search. Returns (results, mode)."""
    if not openai_configured():
        return keyword_only(query, date_from=date_from, date_to=date_to), "keyword"

    try:
        return rerank(query, date_from=date_from, date_to=date_to), "hybrid"
    except Exception as exc:  # OpenAI outage/quota/auth, or vector index problems
        print(f"Hybrid search failed ({type(exc).__name__}: {exc}); falling back to keyword search.")
        return keyword_only(query, date_from=date_from, date_to=date_to), "keyword"


if __name__ == "__main__":
    query = " ".join(sys.argv[1:])
    if not query:
        print("Usage: python rerank.py <your natural language query>")
        sys.exit(1)

    from search import print_results
    reranked, mode = search_moments(query)
    print(f"\n{len(reranked)} result(s) ({mode}).")
    print_results(reranked)
