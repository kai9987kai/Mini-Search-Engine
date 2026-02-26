# Search Engines 101

Search engines discover, index, and rank information. A crawler fetches pages, an indexer extracts terms, and a ranking system orders results.

Modern search often uses an inverted index. Instead of scanning every document for every query, the engine stores a map from each term to the documents that contain it.

Ranking can start with TF-IDF or BM25. BM25 balances term frequency, document length, and inverse document frequency so common words do not dominate relevance.

Good search results also need snippets, highlighting, and query parsing. Even a small local search engine becomes much more useful when it shows where a match appears in a document.
