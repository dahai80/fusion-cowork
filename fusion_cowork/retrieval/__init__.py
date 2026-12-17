"""fusion-retrieval adapter layer (issue #829).

Dual-source search with a privacy fence: public sources (web/arXiv) are
never fed attachment text or tenant-scoped queries; private sources
(fusion-rag KB) stay local. Offline deploys degrade to private-only.
"""

from .search import Searcher

__all__ = ["Searcher"]
