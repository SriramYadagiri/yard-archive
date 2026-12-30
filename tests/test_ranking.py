import rerank


def hit(i, video_id="ep1"):
    return {
        "chunk_id": f"c{i}",
        "video_id": video_id,
        "title": f"Episode {video_id}",
        "text": f"[Chapter]\\nSpeaker 0: line {i}",
        "speakers": ["Slime"],
        "chapter": None,
        "speaker_confidence": 0.9,
    }


def judgment(index, answers, person=10, complete=7):
    return {"index": index, "answers_query": answers, "person_match": person, "complete_moment": complete}


class FakeCompletions:
    def __init__(self, content):
        self.content = content
        self.kwargs = None

    def create(self, **kwargs):
        self.kwargs = kwargs
        message = type("M", (), {"content": self.content})
        choice = type("C", (), {"message": message})
        return type("R", (), {"choices": [choice]})


class FakeClient:
    def __init__(self, content):
        self.chat = type("Chat", (), {"completions": FakeCompletions(content)})()


def run_rerank(monkeypatch, hits, content):
    monkeypatch.setattr(rerank, "hybrid_search", lambda *a, **k: hits)
    fake = FakeClient(content)
    monkeypatch.setattr(rerank, "get_client", lambda: fake)
    return rerank.rerank("airport"), fake


def test_irrelevant_candidates_are_dropped_even_when_weighted_score_passes(monkeypatch):
    # answers_query=0, person_match=10, complete_moment=7 -> 17.75 >= MIN_SCORE 15,
    # but the excerpt does not address the query.
    hits = [hit(0), hit(1, "ep2")]
    content = '[{"index": 0, "answers_query": 9, "person_match": 10, "complete_moment": 7},' \
              ' {"index": 1, "answers_query": 0, "person_match": 10, "complete_moment": 7}]'
    results, _ = run_rerank(monkeypatch, hits, content)
    assert [r["chunk_id"] for r in results] == ["c0"]


def test_results_sorted_by_score_and_limited_per_episode(monkeypatch):
    hits = [hit(0, "ep1"), hit(1, "ep1"), hit(2, "ep1"), hit(3, "ep2")]
    content = """[
      {"index": 0, "answers_query": 6, "person_match": 10, "complete_moment": 7},
      {"index": 1, "answers_query": 9, "person_match": 10, "complete_moment": 7},
      {"index": 2, "answers_query": 8, "person_match": 10, "complete_moment": 7},
      {"index": 3, "answers_query": 7, "person_match": 10, "complete_moment": 7}
    ]"""
    results, _ = run_rerank(monkeypatch, hits, content)
    assert [r["chunk_id"] for r in results] == ["c1", "c2", "c3"]
    assert results[0]["relevance_score"] == 35.8
    assert "[Chapter]" not in results[0]["text"]


def test_malformed_judgments_are_ignored(monkeypatch):
    hits = [hit(0), hit(1, "ep2")]
    content = """```json
    [{"index": 0, "answers_query": 8, "person_match": 10, "complete_moment": 7},
     {"index": 0, "answers_query": 8, "person_match": 10, "complete_moment": 7},
     {"index": 7, "answers_query": 8, "person_match": 10, "complete_moment": 7},
     {"index": 1, "answers_query": "high"},
     "junk"]
    ```"""
    results, _ = run_rerank(monkeypatch, hits, content)
    assert [r["chunk_id"] for r in results] == ["c0"]


def test_unparseable_response_falls_back_to_candidate_order(monkeypatch):
    hits = [hit(0), hit(1), hit(2), hit(3, "ep2")]
    results, _ = run_rerank(monkeypatch, hits, "sorry, I cannot do that")
    assert [r["chunk_id"] for r in results] == ["c0", "c1", "c3"]


def test_gpt6_requests_disable_reasoning(monkeypatch):
    monkeypatch.setattr(rerank, "CHAT_MODEL", "gpt-6-luna")
    _, fake = run_rerank(monkeypatch, [hit(0)], '[{"index": 0, "answers_query": 8, "person_match": 10, "complete_moment": 7}]')
    kwargs = fake.chat.completions.kwargs
    assert kwargs["model"] == "gpt-6-luna"
    assert kwargs["reasoning_effort"] == "none"


def test_no_api_key_uses_keyword_search(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    calls = []

    def fake_bm25(query, top_k, date_from, date_to):
        calls.append((query, date_from, date_to))
        return [hit(0), hit(1, "ep2")]

    monkeypatch.setattr(rerank, "bm25_search", fake_bm25)
    results, mode = rerank.search_moments("boston", date_from="2022-01-01")
    assert mode == "keyword"
    assert [r["chunk_id"] for r in results] == ["c0", "c1"]
    assert calls == [("boston", "2022-01-01", None)]


def test_openai_failure_falls_back_to_keyword_search(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    def boom(*a, **k):
        raise RuntimeError("openai down")

    monkeypatch.setattr(rerank, "hybrid_search", boom)
    monkeypatch.setattr(rerank, "bm25_search", lambda *a, **k: [hit(0)])
    results, mode = rerank.search_moments("boston")
    assert mode == "keyword"
    assert len(results) == 1


def test_reciprocal_rank_fusion_prefers_hits_found_by_both(monkeypatch):
    import hybrid_search

    monkeypatch.setattr(hybrid_search, "search", lambda *a, **k: [hit(0), hit(1), hit(2)])
    monkeypatch.setattr(hybrid_search, "bm25_search", lambda *a, **k: [hit(3), hit(2)])
    fused = hybrid_search.hybrid_search("anything", top_k=4)
    assert [h["chunk_id"] for h in fused] == ["c2", "c0", "c3", "c1"]
