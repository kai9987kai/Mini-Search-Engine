# Mini Search Engine

A small local search engine built with Python's standard library.

It indexes `.txt`, `.md`, and `.html` files from `data/`, ranks results with BM25, and serves a browser UI plus JSON API.

## Features

- BM25 relevance ranking with snippets and highlighting
- Advanced query syntax: `"exact phrase"`, `+required`, `-excluded`
- Filtering by source (`local` / `web`)
- Sorting (`relevance`, `title`, `source`)
- Pagination (`limit`, `offset`)
- Autocomplete suggestions via `/api/suggest`

## Run

```bash
python search_engine.py
```

Open `http://127.0.0.1:8000`.

## CLI Query (no server)

```bash
python search_engine.py --query "ranking algorithm"
```

## Optional Web Crawl

You can include a same-domain crawl in the index:

```bash
python search_engine.py --seed-url https://example.com --max-pages 15 --max-depth 1
```

## API

- `GET /api/search?q=python`
- `GET /api/search?q=%22machine%20learning%22%20-ranking&source=local&sort=title&limit=5&offset=0`
- `GET /api/stats`
- `GET /api/suggest?q=mach`

Local results link to `/doc/<id>` for a readable preview page.
