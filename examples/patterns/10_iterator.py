"""
PURPOSE:    Standalone demo of the Iterator pattern: walk a large order history page by page (keyset pagination)
            without the caller knowing about pages, cursors or queries. Run:
                uv run python examples/patterns/10_iterator.py
LAYER:      examples
DEPENDS ON: stdlib only
USED BY:    docs/PATTERNS.md, tests/unit/test_pattern_demos_core.py.
            Real usage: app/modules/media/chunks.py (ChunkIterator: request-body chunks -> fixed-size parts).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

Page = list[int]


class OrderHistory:
    """
    PATTERN: Iterator. Traverses a sequence without exposing how it is produced (here: keyset pages).
    WHY: the caller writes `for order_id in history`; page size, the cursor ("after id N") and when to stop are the
        iterator's business. Memory stays bounded by one page, whatever the history size.
    HOW TO EXTEND: another source (a Kafka topic, an S3 listing) = another iterable with the same `for` loop.
    USED BY: this demo; real: ChunkIterator (any body chunking -> exact 10 MB multipart parts).
    """

    def __init__(self, fetch_page: Callable[[int, int], Page], page_size: int = 3) -> None:
        self.fetch_page = fetch_page
        self.page_size = page_size
        self.pages_fetched = 0

    def __iter__(self) -> Iterator[int]:
        after = 0
        while True:
            page = self.fetch_page(after, self.page_size)
            self.pages_fetched += 1
            yield from page
            if len(page) < self.page_size:
                return
            after = page[-1]  # keyset: "WHERE id > :after ORDER BY id LIMIT :n", never OFFSET


def fake_db(ids: list[int]) -> Callable[[int, int], Page]:
    return lambda after, n: [i for i in ids if i > after][:n]


if __name__ == "__main__":
    history = OrderHistory(fake_db(list(range(1, 8))))
    print(list(history), "pages:", history.pages_fetched)
