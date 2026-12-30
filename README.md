# Yard Search

A semantic and keyword search engine for moments from [The Yard](https://www.youtube.com/@TheYardPodcast) podcast. Search results include transcript excerpts, speaker attribution, episode metadata, relevance scores, and timestamped YouTube links.

This is an independent fan project and is not affiliated with The Yard.

## How it works

1. Podcast audio is downloaded and transcribed with Deepgram.
2. Transcripts are split into searchable chunks and embedded with OpenAI.
3. Semantic results from ChromaDB and keyword results from BM25 are combined using Reciprocal Rank Fusion.
4. An OpenAI model reranks the strongest candidates for relevance and completeness.
5. A FastAPI service returns the results to the React frontend.

## Tech stack

- React 18 and Vite
- FastAPI and Uvicorn
- ChromaDB for vector search
- `rank-bm25` for keyword search
- OpenAI embeddings and result reranking
- Deepgram transcription

## Repository layout

```text
frontend/                 React search interface
src/api.py                FastAPI HTTP API
src/search.py             ChromaDB vector search
src/bm25_search.py        BM25 keyword search
src/hybrid_search.py      Reciprocal Rank Fusion
src/rerank.py             LLM-based candidate reranking
src/pipeline*.py          Download and transcription pipeline
src/transcript_chunker.py Transcript chunk generation
src/stats_generator.py    Speaker statistics generator
data/speaker_stats.json   Generated aggregate speaker statistics
```

## Prerequisites

- Python 3.11 or newer
- Node.js 18 or newer
- FFmpeg if you plan to download and process new episodes
- An OpenAI API key
- A Deepgram API key if you plan to transcribe new episodes

The search corpus is not stored in Git because it is too large. To run search locally, you need these generated artifacts:

```text
data/chroma/              ChromaDB vector index
data/transcripts/         Transcript and chunk JSON files
src/bm25_index.pkl        BM25 index
```

## Local setup

Clone the repository and install the backend dependencies:

```bash
git clone https://github.com/SriramYadagiri/yard-archive.git
cd yard-archive
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Create `src/.env` from the template in `.env.example`:

```bash
cp .env.example src/.env
```

```dotenv
OPENAI_API_KEY=your_openai_api_key
DEEPGRAM_API_KEY=your_deepgram_api_key
```

If `OPENAI_API_KEY` is not set, the API still starts and serves keyword-only (BM25) search. Responses then include `"mode": "keyword"`, and the frontend shows a note that semantic search is unavailable.

Install the frontend dependencies:

```bash
cd frontend
npm install
```

## Run locally

Start the API from the `src` directory so its relative data paths resolve correctly:

```bash
cd src
uvicorn api:app --reload --host 0.0.0.0 --port 8000
```

In a second terminal, start the frontend:

```bash
cd frontend
npm run dev
```

Open <http://localhost:5173>. The frontend sends search requests to `http://localhost:8000/search`.

The API accepts requests in this form:

```json
{
  "query": "Slime talking about airports",
  "date_from": "2021-07-01",
  "date_to": "2026-12-31"
}
```

## Build the search data

The scripts in `src/` use paths relative to that directory. Run pipeline commands from `src` unless a command below says otherwise.

After adding or updating transcript files, generate chunks, embeddings, and the BM25 index:

```bash
cd src
python chunk_all.py
python embed_all.py
python build_bm25_index.py
```

Generate aggregate speaker statistics from the repository root:

```bash
python src/stats_generator.py
```

Generated indexes, transcripts, downloaded audio, environment files, and browser session cookies are intentionally excluded from Git.

## Production build

Build the frontend with:

```bash
cd frontend
npm run build
```

The repository includes a Render Blueprint that creates a static frontend and a FastAPI web service. The API uses a persistent disk because the search corpus is too large for Git and Render's normal filesystem is ephemeral.

First, create a gzip-compressed archive with this layout:

```text
chroma/
transcripts/
bm25_index.pkl
```

From the repository root, the following command creates it from the local search data:

```bash
tar -czf yard-search-data.tar.gz \
  -C data chroma transcripts \
  -C ../src bm25_index.pkl
```

Upload the archive to private object storage and create a download URL. Then create a new Blueprint in Render from this repository and provide these values when prompted:

- `OPENAI_API_KEY`
- `DATA_ARCHIVE_URL` — a private or signed URL for `yard-search-data.tar.gz`
- `ALLOWED_ORIGINS` — the frontend origin, such as `https://yard-search.onrender.com`
- `VITE_API_URL` — the full search endpoint, such as `https://yard-search-api.onrender.com/search`

On its first boot, the API streams the archive directly into `/var/data`. Later deploys reuse the restored corpus on the persistent disk.

## Notes

- Search requests are limited to 10 per minute per IP (`SEARCH_RATE_LIMIT`), and to `SEARCH_DAILY_LIMIT` searches per UTC day across all visitors (default 500) while an OpenAI key is configured. Past the daily cap the API returns 429.
- Behind a reverse proxy, set `TRUST_PROXY_HEADERS=true` so the per-IP limit sees the visitor's address rather than the proxy's.
- Query text is limited to 300 characters, request bodies to 4 KB, and dates must be `YYYY-MM-DD`.
- Invalid input returns 422 instead of 500. If OpenAI fails, the API falls back to keyword search instead of returning an error.
- The reranker model defaults to `gpt-6-luna` (`OPENAI_CHAT_MODEL`), because `gpt-4o-mini` shuts down on January 14, 2027. Embeddings still use `text-embedding-3-small`, which the existing index depends on.
- The frontend stores recent search metadata in local storage and result payloads in per-tab session storage.

## Azure deployment

For a lower-cost student deployment, the project can run as:

- An Azure Static Web App for the React frontend
- An Azure Container App for the FastAPI backend
- An Azure Files share mounted at `/var/data`
- A private Blob containing `yard-search-data.tar.gz` for the first restore

The root `Dockerfile` builds only the API dependencies from `requirements-api.txt`. The Container App must receive `OPENAI_API_KEY`, `DATA_ARCHIVE_URL`, and `ALLOWED_ORIGINS`; it should expose port `8000` and mount its Azure Files volume at `/var/data`.

The Static Web App build settings are:

```text
App location: frontend
API location: (empty)
Output location: dist
```

Set `VITE_API_URL` during the frontend build to the Container App's full `/search` URL.

## Tests

```bash
pip install pytest httpx
pytest
```

The tests use fakes instead of OpenAI and do not need the search data or an API key.

## Free hosting notes

The search corpus (`data/chroma`, `data/transcripts`, `bm25_index.pkl`) is not in Git, so any host needs a copy of it, either baked into the image or downloaded at boot from `DATA_ARCHIVE_URL`.

- **Render free** gives 512 MB of RAM and no persistent disk. `render.yaml` currently asks for the paid `1c-2g` plan plus a 5 GB disk. On the free plan the disk has to be removed and the data restored to ephemeral storage on every cold start.
- **Azure for Students** can run the API on Azure Container Apps (consumption plan, scales to zero) and the frontend on Azure Static Web Apps, as described above. Whether that stays within the free grant depends on traffic and on how long the API stays awake.
