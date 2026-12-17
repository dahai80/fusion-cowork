---
doc_id: fusion-cowork/guide
product: fusion-cowork
class: platform
entry: service
doc_type: guide
title: {zh: "交付物客户端", en: "Artifacts Client"}
audience: engineer
status: draft
version: 0.5.184
updated: 2026-12-15
owner: "@dahai"
source_of_truth:
  - docs/artifacts-client.md
  - fusion_cowork/artifacts_client.py
---

# Artifacts Client

`fusion_cowork.artifacts_client` provides the stateless HTTP boundary for document
ingest and deliverable rendering. It targets fusion-artifacts-engine or the
compatible fusion-office conversion API:

- `ingest_document()` posts `IngestRequest` to `/v1/convert/ingest`.
- `render_deliverable()` posts `RenderRequest` to `/v1/convert/render`.
- `compute_spec_hash(prd_markdown, arch_markdown)` anchors both specifications in
  one SHA-256 fingerprint, separated by a fixed boundary and ignoring outer
  whitespace.

Each call creates a short-lived `httpx.AsyncClient` with a configurable timeout.
The client keeps no persistent connection or resident document state.

## Markdown fallback

Rendering falls back to local Markdown on an HTTP transport or status failure by
default. Files are written to `~/.fusion/artifacts/{order_id}/{artifact_kind}.md`
and returned as `file://` references. Set `allow_markdown_fallback=False` to
propagate the original `httpx` error instead. Response validation errors are not
silently converted into fallback artifacts.

Order IDs are restricted to safe path components, preventing fallback writes from
escaping the configured directory.

## Test

```bash
python -m pytest tests/test_artifacts_client.py -q
```
