---
doc_id: fusion-cowork/guide/shell-registration-bootstrap
product: fusion-cowork
class: platform
entry: service
doc_type: guide
title: {zh: "Shell 注册与模块密钥引导", en: "Shell registration and module key bootstrap"}
audience: engineer
status: draft
version: 0.5.187
updated: 2026-12-18
owner: "@dahai"
source_of_truth:
  - docs/shell-registration-bootstrap.md
---

# Shell Registration & Module Key Bootstrap

Operator runbook for keeping the fusion-gateway route and the cowork web module key in agreement
(issues #866, #867; key issuance contract #168, registration loop #97, observability #448).

## The contract

Three pieces must agree, or the gateway route is skipped and every module entry returns 401:

1. **Gateway route config** (`fusion-gateway/config.yaml`, backend `cowork`):
   `upstream_auth=inject`, `upstream_token_file=~/.fusion-cowork/web_module_key`.
   The gateway reads this file at startup; if it is absent or unreadable the route is **never mounted**
   (fail-closed: `service route skipped: upstream_token_file unreadable`).
2. **The module key file** `~/.fusion-cowork/web_module_key` (0600), written by cowork's shell
   registration loop when the gateway issues an `fm-` key in the registration response.
3. **Cowork shell registration**, which is **OFF by default**. It runs only when BOTH
   `FUSION_SHELL_GATEWAY_URL` and `FUSION_ADMIN_KEY` (resolved via `fusion_core.config.admin_key()`) are set.

Symptom of disagreement: the gateway registry reports `registered=true, status=online` (heartbeat
green) while every `/shell/fusion-cowork/` route returns 401 — the registry health and the route
mount are independent. The local `/health` endpoint tells you which side is broken:

```bash
curl -s http://127.0.0.1:11461/health | python3 -m json.tool
```

```json
"shell_registration": {
  "enabled": false,
  "registered": false,
  "gateway": "",
  "last_error": "",
  "module_key": {"path": "/home/op/.fusion-cowork/web_module_key", "provisioned": false}
}
```

- `enabled=false` → registration env vars are not configured; the key will never be provisioned
  until they are (see Bootstrap below). Cowork logs a WARNING at startup naming the missing file
  and this runbook.
- `enabled=true, registered=true, module_key.provisioned=false` → the gateway accepted the manifest
  but issued no key (old gateway, or a static-key deployment). Cowork logs a WARNING after each
  registration. Use the static-key path below, or upgrade the gateway.
- `module_key.provisioned=true` but gateway still 401s → the gateway started before the key file
  existed. Restart the gateway so it re-reads `upstream_token_file`.

## Bootstrap (first provision, or recovery after key loss)

1. Obtain the gateway admin key from the gateway operator (issued via the fusion-gateway admin
   API). Do not invent local credentials — the key must be the gateway's own admin key.
2. Export both variables into the cowork web service environment and restart:

   ```bash
   export FUSION_SHELL_GATEWAY_URL=http://127.0.0.1:11432
   export FUSION_ADMIN_KEY=<gateway-admin-key>
   ./start.sh restart
   ```

   On tx-sh production these live in `/etc/fusion-cowork/env` (sourced by the service unit).
3. Verify within one registration interval (15s):

   ```bash
   test -f ~/.fusion-cowork/web_module_key && echo provisioned
   curl -s http://127.0.0.1:11461/health | grep -o '"provisioned": *[a-z]*'
   ```

4. Restart the gateway if it started before the key file existed (it reads the token file at
   startup). Then verify through the gateway:

   ```bash
   curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:11432/shell/fusion-cowork/health
   ```

The issued key is persisted 0600 at `~/.fusion-cowork/web_module_key` and reused on subsequent
restarts; heartbeat authenticates with it. If the gateway rotates/revokes it (heartbeat 401),
cowork re-registers with the admin key automatically and persists the fresh key.

## Static-key alternative (no gateway key issuance)

For gateways without the K1 issuance endpoint, configure a static key instead:

1. Set `FUSION_COWORK_WEB_API_KEY` on the cowork web service (or let `start.sh` persist a generated
   one at `.fusion-cowork.web.key`).
2. Write the same value to the gateway's `upstream_token_file` (0600), or set `api_key_env` in
   `web/manifest.json` to the env var carrying it so registration sends it in the manifest body.
3. Restart cowork and the gateway. Registration still requires `FUSION_SHELL_GATEWAY_URL` +
   `FUSION_ADMIN_KEY` for the manifest/heartbeat plane; the static key only covers upstream auth.

## Disabling the route intentionally

If this instance should not serve through the gateway at all, remove (or comment out) the cowork
backend block in `fusion-gateway/config.yaml` instead of leaving a configured route with a missing
token file. A configured-but-unmounted route is indistinguishable from an outage in the gateway
logs. Then remove the module from the shell registry so navigation stops listing it.

## What NOT to do

- Do not create `web_module_key` with a self-generated random value while `upstream_auth=inject`
  expects a gateway-issued `fm-` key — cowork rejects keys it did not receive from the gateway
  issuance flow, and the mismatch surfaces as 401 again.
- Do not set `upstream_auth=none` (or bind `0.0.0.0` with the static key unset) to "fix" the 401;
  that bypasses authentication rather than provisioning it.
