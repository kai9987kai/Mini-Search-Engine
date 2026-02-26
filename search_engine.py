from __future__ import annotations

import argparse
import json
import math
import mimetypes
import re
import sys
import time
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from html import escape
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urljoin, urlparse
from urllib.request import Request, urlopen


TOKEN_RE = re.compile(r"[a-z0-9]+(?:'[a-z0-9]+)?")
QUERY_PART_RE = re.compile(r'"([^"]+)"|(\S+)')
WHITESPACE_RE = re.compile(r"\s+")
BLOCK_TAGS = {
    "p",
    "div",
    "section",
    "article",
    "header",
    "footer",
    "main",
    "aside",
    "li",
    "ul",
    "ol",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "br",
    "hr",
    "tr",
    "td",
    "th",
}


def now_ts() -> float:
    return time.time()


def normalize_space(text: str) -> str:
    return WHITESPACE_RE.sub(" ", text).strip()


def tokenize(text: str) -> list[str]:
    return TOKEN_RE.findall(text.lower())


def dedupe_preserve(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        ordered.append(item)
    return ordered


def contains_token_phrase(tokens: list[str], phrase_tokens: list[str]) -> bool:
    if not phrase_tokens or len(phrase_tokens) > len(tokens):
        return False
    target_len = len(phrase_tokens)
    first = phrase_tokens[0]
    for idx, token in enumerate(tokens):
        if token != first:
            continue
        if tokens[idx : idx + target_len] == phrase_tokens:
            return True
    return False


@dataclass
class ParsedQuery:
    raw: str
    optional_terms: list[str]
    required_terms: list[str]
    excluded_terms: list[str]
    phrases: list[list[str]]

    @property
    def positive_terms(self) -> list[str]:
        return dedupe_preserve(self.optional_terms + self.required_terms)

    @property
    def phrase_texts(self) -> list[str]:
        return [" ".join(tokens) for tokens in self.phrases]


def parse_search_query(query: str) -> ParsedQuery:
    optional_terms: list[str] = []
    required_terms: list[str] = []
    excluded_terms: list[str] = []
    phrase_tuples_seen: set[tuple[str, ...]] = set()
    phrases: list[list[str]] = []

    for match in QUERY_PART_RE.finditer(query):
        quoted, raw_part = match.groups()
        if quoted is not None:
            phrase_tokens = tokenize(quoted)
            if not phrase_tokens:
                continue
            phrase_tuple = tuple(phrase_tokens)
            if phrase_tuple not in phrase_tuples_seen:
                phrases.append(phrase_tokens)
                phrase_tuples_seen.add(phrase_tuple)
            optional_terms.extend(phrase_tokens)
            continue

        part = raw_part or ""
        if not part:
            continue
        sign = ""
        if len(part) > 1 and part[0] in {"+", "-"}:
            sign = part[0]
            part = part[1:]
        terms = tokenize(part)
        if not terms:
            continue
        if sign == "+":
            required_terms.extend(terms)
        elif sign == "-":
            excluded_terms.extend(terms)
        else:
            optional_terms.extend(terms)

    return ParsedQuery(
        raw=query,
        optional_terms=dedupe_preserve(optional_terms),
        required_terms=dedupe_preserve(required_terms),
        excluded_terms=dedupe_preserve(excluded_terms),
        phrases=phrases,
    )


def first_non_empty_line(text: str) -> str:
    for line in text.splitlines():
        cleaned = normalize_space(line)
        if cleaned:
            return cleaned
    return ""


def markdown_to_text(markdown: str) -> tuple[str, str]:
    title = ""
    for line in markdown.splitlines():
        m = re.match(r"^\s*#\s+(.+)$", line)
        if m:
            title = normalize_space(m.group(1))
            break
    text = markdown
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"`[^`]+`", " ", text)
    text = re.sub(r"!\[[^\]]*]\([^)]+\)", " ", text)
    text = re.sub(r"\[([^\]]+)]\([^)]+\)", r"\1", text)
    text = re.sub(r"^\s*#{1,6}\s*", "", text, flags=re.M)
    text = re.sub(r"[*_>~-]+", " ", text)
    return title, normalize_space(text)


class HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._chunks: list[str] = []
        self._title_chunks: list[str] = []
        self.links: list[str] = []
        self._skip_depth = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in {"script", "style", "noscript"}:
            self._skip_depth += 1
            return
        if t == "title":
            self._in_title = True
        if t == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)
        if t in BLOCK_TAGS:
            self._chunks.append(" ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in {"script", "style", "noscript"} and self._skip_depth:
            self._skip_depth -= 1
            return
        if t == "title":
            self._in_title = False
        if t in BLOCK_TAGS:
            self._chunks.append(" ")

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._in_title:
            self._title_chunks.append(data)
        self._chunks.append(data)

    def text(self) -> str:
        return normalize_space("".join(self._chunks))

    def title(self) -> str:
        return normalize_space("".join(self._title_chunks))


@dataclass
class SourceDocument:
    title: str
    location: str
    text: str
    source_kind: str


@dataclass
class IndexedDocument:
    doc_id: int
    title: str
    location: str
    text: str
    source_kind: str
    tokens: list[str]
    title_tokens: set[str]


def html_to_text_and_links(html_content: str) -> tuple[str, str, list[str]]:
    parser = HTMLTextExtractor()
    parser.feed(html_content)
    parser.close()
    return parser.title(), parser.text(), parser.links


def extract_local_document(path: Path, root: Path) -> SourceDocument | None:
    try:
        raw = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None

    suffix = path.suffix.lower()
    rel = str(path.relative_to(root)).replace("\\", "/")
    if suffix in {".html", ".htm"}:
        title, text, _ = html_to_text_and_links(raw)
        if not title:
            title = path.stem.replace("-", " ").replace("_", " ").title()
    elif suffix == ".md":
        title, text = markdown_to_text(raw)
        if not title:
            title = path.stem.replace("-", " ").replace("_", " ").title()
    else:
        text = normalize_space(raw)
        title = first_non_empty_line(raw)[:80] or path.stem.replace("-", " ").replace("_", " ").title()

    if not text:
        return None

    return SourceDocument(title=title, location=rel, text=text, source_kind="local")


def collect_local_documents(data_dir: Path) -> list[SourceDocument]:
    if not data_dir.exists():
        return []

    docs: list[SourceDocument] = []
    supported = {".txt", ".md", ".html", ".htm"}
    for path in sorted(data_dir.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in supported:
            continue
        doc = extract_local_document(path, data_dir)
        if doc:
            docs.append(doc)
    return docs


def normalize_url(url: str) -> str | None:
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    path = parsed.path or "/"
    parsed = parsed._replace(path=path, fragment="")
    return parsed.geturl()


def crawl_web(seed_url: str, max_pages: int, max_depth: int) -> list[SourceDocument]:
    seed = normalize_url(seed_url)
    if not seed:
        raise ValueError(f"Invalid seed URL: {seed_url}")

    seed_host = urlparse(seed).netloc.lower()
    queue: deque[tuple[str, int]] = deque([(seed, 0)])
    seen: set[str] = set()
    docs: list[SourceDocument] = []

    while queue and len(docs) < max_pages:
        url, depth = queue.popleft()
        if url in seen:
            continue
        seen.add(url)

        try:
            req = Request(
                url,
                headers={
                    "User-Agent": "MiniSearchEngine/1.0 (+local)",
                    "Accept": "text/html,text/plain;q=0.9,*/*;q=0.1",
                },
            )
            with urlopen(req, timeout=6) as response:
                content_type = (response.headers.get("Content-Type") or "").lower()
                charset = response.headers.get_content_charset() or "utf-8"
                raw_bytes = response.read(1_500_000)
                text = raw_bytes.decode(charset, errors="ignore")
        except (HTTPError, URLError, TimeoutError, OSError, UnicodeError):
            continue

        title = ""
        links: list[str] = []
        body_text = ""
        if "html" in content_type or "<html" in text[:500].lower():
            title, body_text, links = html_to_text_and_links(text)
            if not title:
                title = urlparse(url).path.rstrip("/").split("/")[-1] or urlparse(url).netloc
        elif "text/plain" in content_type:
            body_text = normalize_space(text)
            title = first_non_empty_line(text)[:80] or url
        else:
            continue

        if body_text:
            docs.append(SourceDocument(title=title or url, location=url, text=body_text, source_kind="web"))

        if depth >= max_depth:
            continue

        for href in links:
            absolute = normalize_url(urljoin(url, href))
            if not absolute:
                continue
            if urlparse(absolute).netloc.lower() != seed_host:
                continue
            if absolute not in seen:
                queue.append((absolute, depth + 1))

    return docs


class SearchIndex:
    def __init__(self, docs: Iterable[SourceDocument]) -> None:
        self.documents: list[IndexedDocument] = []
        self.postings: dict[str, list[tuple[int, int]]] = defaultdict(list)
        self.doc_lengths: list[int] = []
        self.doc_freq: dict[str, int] = {}
        self.avg_doc_length = 0.0
        self.term_counts: Counter[str] = Counter()
        self.built_at = now_ts()

        for doc in docs:
            tokens = tokenize(doc.text)
            if not tokens:
                continue
            self.documents.append(
                IndexedDocument(
                    doc_id=len(self.documents),
                    title=doc.title,
                    location=doc.location,
                    text=doc.text,
                    source_kind=doc.source_kind,
                    tokens=tokens,
                    title_tokens=set(tokenize(doc.title)),
                )
            )

        self._build()

    def _build(self) -> None:
        temp_postings: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for doc in self.documents:
            counts = Counter(doc.tokens)
            self.doc_lengths.append(len(doc.tokens))
            self.term_counts.update(counts)
            for term, tf in counts.items():
                temp_postings[term].append((doc.doc_id, tf))
        self.postings = dict(temp_postings)
        self.doc_freq = {term: len(rows) for term, rows in self.postings.items()}
        self.avg_doc_length = (sum(self.doc_lengths) / len(self.doc_lengths)) if self.doc_lengths else 0.0

    @property
    def document_count(self) -> int:
        return len(self.documents)

    @property
    def vocabulary_size(self) -> int:
        return len(self.postings)

    def stats(self) -> dict[str, object]:
        return {
            "documents": self.document_count,
            "vocabulary": self.vocabulary_size,
            "built_at": int(self.built_at),
            "top_terms": [term for term, _ in self.term_counts.most_common(10)],
        }

    def _snippet(self, text: str, terms: list[str], radius: int = 90) -> str:
        if not text:
            return ""
        lower = text.lower()
        positions = [lower.find(t) for t in terms if t]
        positions = [p for p in positions if p >= 0]
        if not positions:
            short = text[: radius * 2].strip()
            return short + ("..." if len(text) > radius * 2 else "")
        start = max(0, min(positions) - radius)
        end = min(len(text), min(positions) + radius)
        snippet = text[start:end].strip()
        if start > 0:
            snippet = "..." + snippet
        if end < len(text):
            snippet = snippet + "..."
        return snippet

    def _bm25_scores(self, terms: list[str]) -> dict[int, float]:
        if not terms or not self.documents:
            return {}

        n_docs = len(self.documents)
        k1 = 1.5
        b = 0.75
        avgdl = self.avg_doc_length or 1.0
        scores: dict[int, float] = defaultdict(float)

        for term in terms:
            postings = self.postings.get(term)
            if not postings:
                continue
            df = self.doc_freq.get(term, 0)
            if df == 0:
                continue
            idf = math.log(1 + ((n_docs - df + 0.5) / (df + 0.5)))
            for doc_id, tf in postings:
                dl = self.doc_lengths[doc_id]
                denom = tf + k1 * (1 - b + b * (dl / avgdl))
                scores[doc_id] += idf * ((tf * (k1 + 1)) / denom)
                if term in self.documents[doc_id].title_tokens:
                    scores[doc_id] += idf * 0.25
        return dict(scores)

    def _matches_phrases(self, doc: IndexedDocument, phrases: list[list[str]]) -> tuple[bool, int]:
        if not phrases:
            return True, 0
        hits = 0
        for phrase_tokens in phrases:
            if contains_token_phrase(doc.tokens, phrase_tokens):
                hits += 1
                continue
            return False, 0
        return True, hits

    def _doc_passes_term_filters(
        self, doc: IndexedDocument, required_terms: list[str], excluded_terms: list[str]
    ) -> bool:
        if not required_terms and not excluded_terms:
            return True
        token_set = set(doc.tokens)
        if required_terms and not all(term in token_set for term in required_terms):
            return False
        if excluded_terms and any(term in token_set for term in excluded_terms):
            return False
        return True

    def search(
        self,
        query: str,
        limit: int = 10,
        offset: int = 0,
        source: str = "all",
        sort: str = "relevance",
    ) -> dict[str, object]:
        parsed = parse_search_query(query)
        positive_terms = parsed.positive_terms
        source_filter = source if source in {"all", "local", "web"} else "all"
        sort_key = sort if sort in {"relevance", "title", "source"} else "relevance"
        safe_limit = max(1, min(50, int(limit)))
        safe_offset = max(0, int(offset))

        empty_payload = {
            "query_terms": positive_terms,
            "total": 0,
            "offset": safe_offset,
            "limit": safe_limit,
            "returned": 0,
            "has_more": False,
            "sort": sort_key,
            "source_filter": source_filter,
            "advanced_query": {
                "required_terms": parsed.required_terms,
                "excluded_terms": parsed.excluded_terms,
                "phrases": parsed.phrase_texts,
            },
            "facets": {"source_kind": {"local": 0, "web": 0}},
            "results": [],
        }
        if not positive_terms or not self.documents:
            return empty_payload

        scores = self._bm25_scores(positive_terms)
        if not scores:
            return empty_payload

        filtered: list[tuple[int, float, int]] = []
        source_counts: Counter[str] = Counter()

        for doc_id, base_score in scores.items():
            doc = self.documents[doc_id]
            if source_filter != "all" and doc.source_kind != source_filter:
                continue
            if not self._doc_passes_term_filters(doc, parsed.required_terms, parsed.excluded_terms):
                continue
            phrase_ok, phrase_hits = self._matches_phrases(doc, parsed.phrases)
            if not phrase_ok:
                continue

            final_score = base_score + (phrase_hits * 1.15)
            if phrase_hits and any((" ".join(p) in doc.title.lower()) for p in parsed.phrases):
                final_score += 0.5

            filtered.append((doc_id, final_score, phrase_hits))
            source_counts[doc.source_kind] += 1

        if sort_key == "title":
            filtered.sort(key=lambda row: (self.documents[row[0]].title.lower(), -row[1], row[0]))
        elif sort_key == "source":
            filtered.sort(key=lambda row: (self.documents[row[0]].source_kind, self.documents[row[0]].title.lower(), -row[1]))
        else:
            filtered.sort(key=lambda row: (-row[1], self.documents[row[0]].title.lower(), row[0]))

        total = len(filtered)
        window = filtered[safe_offset : safe_offset + safe_limit]

        results: list[dict[str, object]] = []
        for doc_id, score_value, phrase_hits in window:
            doc = self.documents[doc_id]
            link = doc.location if doc.source_kind == "web" else f"/doc/{doc_id}"
            title_hit = any(term in doc.title_tokens for term in positive_terms)
            results.append(
                {
                    "doc_id": doc_id,
                    "title": doc.title,
                    "location": doc.location,
                    "link": link,
                    "source_kind": doc.source_kind,
                    "score": round(score_value, 4),
                    "snippet": self._snippet(doc.text, positive_terms),
                    "title_hit": title_hit,
                    "phrase_hits": phrase_hits,
                }
            )

        return {
            "query_terms": positive_terms,
            "total": total,
            "offset": safe_offset,
            "limit": safe_limit,
            "returned": len(results),
            "has_more": safe_offset + len(results) < total,
            "sort": sort_key,
            "source_filter": source_filter,
            "advanced_query": {
                "required_terms": parsed.required_terms,
                "excluded_terms": parsed.excluded_terms,
                "phrases": parsed.phrase_texts,
            },
            "facets": {
                "source_kind": {
                    "local": int(source_counts.get("local", 0)),
                    "web": int(source_counts.get("web", 0)),
                }
            },
            "results": results,
        }

    def suggest(self, query: str, limit: int = 8) -> dict[str, object]:
        safe_limit = max(1, min(20, int(limit)))
        raw_query = query or ""
        query_trimmed = raw_query.strip()
        normalized = normalize_space(query_trimmed).lower()

        suffix_match = re.search(r"([A-Za-z0-9']+)$", raw_query)
        replacement_prefix = ""
        replacement_base = raw_query
        if suffix_match:
            replacement_prefix = suffix_match.group(1)
            replacement_base = raw_query[: suffix_match.start(1)]
            normalized_parts = tokenize(replacement_prefix)
            replacement_prefix = normalized_parts[0] if normalized_parts else ""

        suggestions: list[dict[str, str]] = []
        seen_values: set[str] = set()

        def add_suggestion(value: str, kind: str) -> None:
            cleaned = normalize_space(value)
            key = cleaned.lower()
            if not cleaned or key in seen_values:
                return
            seen_values.add(key)
            suggestions.append({"value": cleaned, "kind": kind})

        # Title suggestions (prioritize obvious document completions)
        if normalized:
            for doc in sorted(self.documents, key=lambda d: d.title.lower()):
                title_lower = doc.title.lower()
                if normalized in title_lower or any(tok.startswith(normalized) for tok in doc.title_tokens):
                    add_suggestion(doc.title, "title")
                    if len(suggestions) >= safe_limit:
                        break

        # Term suggestions for the current trailing token
        if len(suggestions) < safe_limit:
            if replacement_prefix:
                for term, _freq in self.term_counts.most_common():
                    if not term.startswith(replacement_prefix) or term == replacement_prefix:
                        continue
                    add_suggestion(f"{replacement_base}{term}", "term")
                    if len(suggestions) >= safe_limit:
                        break
            elif not normalized:
                for term, _freq in self.term_counts.most_common(safe_limit):
                    add_suggestion(term, "term")
                    if len(suggestions) >= safe_limit:
                        break

        return {"query": raw_query, "suggestions": suggestions[:safe_limit]}


def build_index(data_dir: Path, seed_url: str | None, max_pages: int, max_depth: int) -> SearchIndex:
    docs = collect_local_documents(data_dir)
    if seed_url:
        try:
            docs.extend(crawl_web(seed_url, max_pages=max_pages, max_depth=max_depth))
        except ValueError as exc:
            print(f"[warn] {exc}", file=sys.stderr)
    return SearchIndex(docs)


def render_local_doc_page(doc: IndexedDocument) -> bytes:
    html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{escape(doc.title)}</title>
  <style>
    body {{ font-family: Georgia, serif; margin: 0; background: #f6f4ef; color: #1f1d1a; }}
    main {{ max-width: 760px; margin: 0 auto; padding: 2rem 1rem 4rem; }}
    a {{ color: #7a2e0e; }}
    h1 {{ margin-bottom: .25rem; }}
    .meta {{ color: #6b6357; margin-bottom: 1rem; font-size: .95rem; }}
    .content {{ white-space: pre-wrap; line-height: 1.65; background: #fffdf7; border: 1px solid #e8e0cf; padding: 1rem; border-radius: 14px; }}
  </style>
</head>
<body>
  <main>
    <a href="/">Back to search</a>
    <h1>{escape(doc.title)}</h1>
    <div class="meta">{escape(doc.location)}</div>
    <div class="content">{escape(doc.text)}</div>
  </main>
</body>
</html>"""
    return html.encode("utf-8")


class SearchHTTPRequestHandler(BaseHTTPRequestHandler):
    server_version = "MiniSearchEngine/1.0"

    def _send_bytes(self, body: bytes, content_type: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, data: object, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send_bytes(body, "application/json; charset=utf-8", status=status)

    def _not_found(self) -> None:
        self._send_json({"error": "Not found"}, status=404)

    def log_message(self, format: str, *args: object) -> None:
        sys.stdout.write("%s - - [%s] %s\n" % (self.client_address[0], self.log_date_time_string(), format % args))

    @property
    def app_server(self) -> "SearchHTTPServer":
        return self.server  # type: ignore[return-value]

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)

        if path == "/api/search":
            query = (params.get("q") or [""])[0]
            try:
                limit = max(1, min(50, int((params.get("limit") or ["10"])[0])))
            except ValueError:
                limit = 10
            try:
                offset = max(0, int((params.get("offset") or ["0"])[0]))
            except ValueError:
                offset = 0
            source_filter = (params.get("source") or ["all"])[0].lower()
            sort = (params.get("sort") or ["relevance"])[0].lower()
            payload = self.app_server.index.search(
                query,
                limit=limit,
                offset=offset,
                source=source_filter,
                sort=sort,
            )
            payload["query"] = query
            payload["stats"] = self.app_server.index.stats()
            self._send_json(payload)
            return

        if path == "/api/suggest":
            query = (params.get("q") or [""])[0]
            try:
                limit = max(1, min(20, int((params.get("limit") or ["8"])[0])))
            except ValueError:
                limit = 8
            self._send_json(self.app_server.index.suggest(query, limit=limit))
            return

        if path == "/api/stats":
            self._send_json(self.app_server.index.stats())
            return

        if path.startswith("/doc/"):
            try:
                doc_id = int(path.split("/")[-1])
                doc = self.app_server.index.documents[doc_id]
            except (ValueError, IndexError):
                self._not_found()
                return
            if doc.source_kind != "local":
                self._send_json({"error": "Only local documents are viewable here."}, status=400)
                return
            self._send_bytes(render_local_doc_page(doc), "text/html; charset=utf-8")
            return

        if path == "/":
            path = "/index.html"

        file_path = self.app_server.static_dir / path.lstrip("/")
        if file_path.is_file():
            content_type, _ = mimetypes.guess_type(str(file_path))
            content_type = content_type or "application/octet-stream"
            try:
                body = file_path.read_bytes()
            except OSError:
                self._not_found()
                return
            if content_type.startswith("text/") or content_type in {"application/javascript", "application/json"}:
                content_type += "; charset=utf-8"
            self._send_bytes(body, content_type)
            return

        self._not_found()


class SearchHTTPServer(ThreadingHTTPServer):
    def __init__(self, server_address: tuple[str, int], handler_cls, index: SearchIndex, static_dir: Path):
        super().__init__(server_address, handler_cls)
        self.index = index
        self.static_dir = static_dir


def print_cli_results(index: SearchIndex, query: str, limit: int, offset: int, source: str, sort: str) -> None:
    print(json.dumps(index.search(query, limit=limit, offset=offset, source=source, sort=sort), indent=2))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Mini local search engine")
    parser.add_argument("--host", default="127.0.0.1", help="Host for the HTTP server")
    parser.add_argument("--port", type=int, default=8000, help="Port for the HTTP server")
    parser.add_argument("--data-dir", default="data", help="Directory of local documents to index")
    parser.add_argument("--seed-url", help="Optional URL to crawl and include in the index")
    parser.add_argument("--max-pages", type=int, default=20, help="Max crawled pages when using --seed-url")
    parser.add_argument("--max-depth", type=int, default=1, help="Max crawl depth from the seed URL")
    parser.add_argument("--query", help="Run a one-off search in the terminal instead of serving HTTP")
    parser.add_argument("--limit", type=int, default=10, help="Result limit for queries")
    parser.add_argument("--offset", type=int, default=0, help="Result offset for queries")
    parser.add_argument("--source", default="all", choices=["all", "local", "web"], help="Source filter for queries")
    parser.add_argument(
        "--sort",
        default="relevance",
        choices=["relevance", "title", "source"],
        help="Sort order for queries",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    project_root = Path(__file__).resolve().parent
    provided_data_dir = Path(args.data_dir)
    data_dir = provided_data_dir if provided_data_dir.is_absolute() else (project_root / provided_data_dir)
    static_dir = project_root / "static"

    index = build_index(data_dir=data_dir, seed_url=args.seed_url, max_pages=args.max_pages, max_depth=args.max_depth)

    if args.query:
        print_cli_results(index, args.query, limit=args.limit, offset=args.offset, source=args.source, sort=args.sort)
        return

    if not static_dir.exists():
        print("Missing static directory.", file=sys.stderr)
        sys.exit(1)

    server = SearchHTTPServer((args.host, args.port), SearchHTTPRequestHandler, index=index, static_dir=static_dir)
    print(f"Indexed {index.document_count} documents ({index.vocabulary_size} terms).")
    print(f"Serving on http://{args.host}:{args.port}")
    if args.seed_url:
        print(f"Including crawl seed: {args.seed_url}")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
