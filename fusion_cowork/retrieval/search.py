# issue #829: dual-source retrieval with attachment privacy fence and
# offline degradation. Public sources are only queried when the fence is
# closed (no tenant scope, no attachments, not internal_only) and at least
# one public source is reachable (5s probe, cached). Every public query is
# audit-logged; attachment-derived text is stripped before any public call.

from __future__ import annotations

import logging
import os
import time
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

_PUBLIC_PROBE_URLS = ("https://www.bing.com", "https://cn.bing.com", "https://arxiv.org")
_PROBE_CACHE_TTL = 5.0
_HIT_CACHE_TTL = 3600.0
# Sentinel tenants issued by identity to unscoped/ordinary sessions. They
# attribute the request but carry no enterprise privacy scope, so they do
# NOT close the fence (2026-12-30: a site deck run with tenant "default"
# was fenced private-only into a local KB seeded with unrelated papers and
# produced a research dossier about evidence absence).
_UNSCOPED_TENANTS = frozenset({"default", "community"})


class Searcher:
    def __init__(
        self,
        public_search: Callable[[str], Awaitable[list[dict[str, Any]]]] | None = None,
        private_client: Any = None,
        prober: Any = None,
        cache_ttl: float = _HIT_CACHE_TTL,
    ):
        self._public_search = public_search
        self._private_client = private_client
        self._prober = prober
        # issue #935: deployment opt-in — when a tenant-scoped search finds
        # nothing in the private tier, fall back to public sources (the query
        # text only, never attachment content). Default off: fence stays hard.
        self._tenant_public_fallback = os.environ.get("FUSION_RETRIEVAL_TENANT_PUBLIC_FALLBACK", "") == "1"
        self._cache_ttl = cache_ttl
        self._hit_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._probe_cache: tuple[float, bool] | None = None

    async def search(
        self,
        query: str,
        mode: str = "both",
        tenant_id: str = "",
        internal_only: bool = False,
        attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        if mode not in ("public", "private", "both"):
            raise ValueError(f"invalid search mode: {mode}")
        attachments = [a for a in (attachments or []) if a]
        tenant_scoped = bool(tenant_id) and tenant_id not in _UNSCOPED_TENANTS
        fenced = tenant_scoped or internal_only or bool(attachments)
        effective_mode = "private" if fenced else mode
        if fenced:
            reason = "internal_only" if internal_only else ("tenant_scope" if tenant_id else "attachments_present")
            logger.info(f"retrieval privacy fence closed: reason={reason} tenant={tenant_id or '-'}")

        hits: list[dict[str, Any]] = []
        degraded = ""
        if effective_mode in ("public", "both"):
            reachable = await self._public_reachable()
            if not reachable:
                logger.warning("retrieval offline degradation: no public source reachable, falling back to private")
                degraded = "offline"
                effective_mode = "private"
            elif self._public_search is not None:
                public_query = self._redact(query, attachments) if attachments else query
                for hit in await self._public_cached(public_query):
                    hits.append({**hit, "source_tier": "public"})
                logger.info(f"retrieval public query audit: q={public_query!r} tenant={tenant_id or '-'}")
        if effective_mode in ("private", "both") and self._private_client is not None:
            for hit in await self._private_client.search(query):
                hits.append({**hit, "source_tier": "private"})
        if (
            effective_mode == "private"
            and not hits
            and self._tenant_public_fallback
            and not attachments
            and not internal_only
            and self._public_search is not None
        ):
            reachable = await self._public_reachable()
            if reachable:
                logger.info("retrieval tenant public fallback: private tier empty, querying public sources")
                for hit in await self._public_cached(self._redact(query, attachments)):
                    hits.append({**hit, "source_tier": "public"})
                degraded = degraded or "tenant_public_fallback"
        logger.info(
            f"retrieval search done: mode={mode} effective={effective_mode} degraded={degraded or '-'} hits={len(hits)}"
        )
        return {
            "query": query,
            "mode": mode,
            "effective_mode": effective_mode,
            "degraded_mode": degraded,
            "hits": hits,
            "count": len(hits),
        }

    def _redact(self, query: str, attachments: list[str]) -> str:
        # defensive: attachment text must never reach a public query, even
        # when a caller embeds it by mistake
        redacted = query
        for text in attachments:
            if text in redacted:
                redacted = redacted.replace(text, " ")
        return " ".join(redacted.split())

    async def _public_cached(self, query: str) -> list[dict[str, Any]]:
        now = time.monotonic()
        cached = self._hit_cache.get(query)
        if cached and now - cached[0] < self._cache_ttl:
            logger.info(f"retrieval cache hit: q={query!r}")
            return cached[1]
        hits = await self._public_search(query)
        self._hit_cache[query] = (now, hits)
        return hits

    async def _public_reachable(self) -> bool:
        now = time.monotonic()
        if self._probe_cache and now - self._probe_cache[0] < _PROBE_CACHE_TTL:
            return self._probe_cache[1]
        if self._prober is None:
            self._probe_cache = (now, True)
            return True
        reachable = False
        for url in _PUBLIC_PROBE_URLS:
            try:
                if bool(await self._prober.probe(url)):
                    reachable = True
                    break
            except Exception as exc:
                logger.warning(f"retrieval reachability probe failed url={url}: {exc}")
        self._probe_cache = (now, reachable)
        return reachable
