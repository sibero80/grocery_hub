# ADR-005: Owner-delegated email access key through n8n for passwordless VTEX login

**Status:** Accepted (WP2.1 follow-up)  
**Date:** 2026-12-02  
**Scope:** `core/email_code.py`, `core/http_client.py`, `core/adapters/vtex.py`, `core/adapters/exito.py`, `coordinator.py`, `n8n/`, `tests/unit/test_email_code.py`, `tests/replay/test_exito_account_host.py`

## Context

The Éxito account has the VTEX password provider disabled (`showClassicAuthentication: false`, see [ADR-004](ADR-004-exito-vtex-account-host.md) and §6.1 of `research/exito/README.md`). The only usable login is the six-digit **email access key**: `POST …/accesskey/send` mails a code, `POST …/accesskey/validate` exchanges it for `VtexIdclientAutCookie_exitocol`.

Reading that email by hand every time defeats the point of an integration, and it also burns the INV-5 budget whenever the owner is away. The owner already runs **n8n** on the LAN (`n8n.local:5678`) with a Gmail OAuth credential and a Gmail rule that tags Éxito mail with the label `EXITO`. They asked for a workflow that the integration can call to get the key.

## Decision

Add an optional, owner-configured handoff instead of any browser/captcha work:

1. **n8n workflow** `Grocery Hub - Éxito email access key` (id `<WORKFLOW_ID>`, definition in [`n8n/exito-access-key.workflow.json`](../../n8n/exito-access-key.workflow.json)):
   - `POST /webhook/grocery-hub-exito-access-key`, `responseMode: responseNode`, protected by an `httpHeaderAuth` credential (`X-Grocery-Hub-Token`, 64 hex chars).
   - Body: `{request_id, merchant, login, since, timeout_s}`.
   - Gmail `getAll` with `q = label:EXITO after:<epoch>` (Gmail filters by receipt time, so an older key can never be replayed), newest first, limit 5.
   - Extracts the first `\d{6}` from subject/snippet/HTML, preferring the newest message whose `date` is at or after `since`.
   - Replies `{status:"ok", code, source:{message_id, subject, from}}`, or polls every 6 s until `timeout_s` and replies `{status:"timeout"}`. Never touches checkouts or account data.

2. **Integration provider** `core/email_code.py`:
   - `AccessKeyCodeProvider` protocol + `N8nCodeProvider` (`fetch_code(merchant_id, login, since, timeout_s)`).
   - Returns `None` on `{status:"timeout"}` so the caller escalates; raises `Unavailable` when the handoff is unreachable, non-200, or malformed. The code is never logged; only the correlation `request_id` is.
   - A mail already consumed by a previous login (`source.message_id` seen before) raises `Unavailable(detail="access_key_webhook_stale")` rather than returning `None`. `None` means "no mail arrived" and costs an INV-5 attempt; a replay means the workflow matched an old mail, which is a configuration fault and must not lock the merchant. The ID cache keeps the newest 64 entries so it cannot grow without bound.
   - `provider_from_env()` is the only opt-in switch: without `GROCERY_EXITO_CODE_WEBHOOK` there is no provider and behaviour is unchanged.

3. **Login path** `VtexAdapter.login()`:
   - When the account reports no password provider **and** `showAccessKeyAuthentication` **and** a provider/email are configured: `accesskey/send` → handoff → `accesskey/validate` with field `accesskey`, then the shared `_apply_auth_response()` stores the cookie and clears the INV-5 counter.
   - Otherwise the pre-existing escalation (`otp`/`oauth`) fires exactly as before, so Éxito, D1 and Euro are unaffected.

4. **Configuration**: `exito.json` in the secrets directory with `code_webhook_url`, `code_webhook_token` and `access_key_login` (the HA-friendly path), or the env vars `GROCERY_EXITO_CODE_WEBHOOK`, `GROCERY_EXITO_CODE_WEBHOOK_TOKEN`, `GROCERY_EXITO_ACCESS_KEY_LOGIN` (CLI/tests). The coordinator only builds a provider when the webhook URL is present.

   ```json
   {
     "code_webhook_url": "http://n8n.local:5678/webhook/grocery-hub-exito-access-key",
     "code_webhook_token": "<64 hex chars, same value as the n8n header credential>",
     "access_key_login": "<the account email that receives the key>"
   }
   ```

5. **Transport**: the handoff POST lives in `http_client.post_json_oneshot()` because `tests/unit/test_repo_security.py` allows `aiohttp.ClientSession` only there. It is deliberately outside the merchant limiter and daily cap: n8n is owner infrastructure on the LAN, not merchant traffic. Every merchant request still goes through `ManagedHttpSessionFactory` (INV-4).

## INV-5 boundary

INV-5 forbids solving captchas and unattended OTPs. This ADR reads that as protecting the *store's* anti-bot/2FA from automation, not the owner's own mailbox:

- The owner owns both ends (their Gmail, their n8n), configures the label rule, issues the webhook token, and can revoke it by deleting the credential or unsetting the URL.
- No captcha, WAF challenge, fingerprint or browser is involved; the Cloudflare storefront is still never contacted.
- The password is never used, the key is single-use, `since` prevents replaying an old mail, and a timeout/malformed reply escalates with `challenge_type="otp"`.
- Two consecutive failures still lock the merchant, so a broken handoff cannot be retried in a loop.
- If the owner wants the old behaviour back, removing `GROCERY_EXITO_CODE_WEBHOOK` restores pure escalation.

This is recorded explicitly because automating code retrieval is the one place where a literal reading of INV-5 would otherwise block an owner-requested capability.

## Alternatives considered

| Option | Why rejected |
|---|---|
| Owner pastes the code (status quo) | Burns INV-5 whenever the owner is unavailable, and blocks unattended P-1 refreshes |
| IMAP poll from the integration | Stores the mailbox password in HA, duplicates n8n's OAuth, and needs a second credential surface |
| Gmail push (Pub/Sub) into Home Assistant | Requires a public callback, Google Cloud project and topic; far more moving parts than a LAN webhook |
| n8n triggered by a Gmail *trigger* instead of a webhook | The integration would need an inbound HA endpoint and correlation state; a synchronous call is simpler and lets login fail fast |
| Browser/session-broker login | Contradicts API-first (NFR-2) and adds the Playwright add-on for something plain HTTP does |

## Consequences

- Live-verified end to end on 2026-12-02: `ExitoAdapter.login()` → `accesskey/send` → n8n returned a fresh key → `accesskey/validate` `Success` → `VtexIdclientAutCookie_exitocol` stored → authenticated `read_cart()` (0 items).
- Replay tests cover the happy path, the idempotent re-login, the missing-email escalation, and the provider's malformed/unreachable replies.
- The workflow is owner infrastructure: `n8n` must be reachable from HA, the Gmail credential must stay valid, and the `EXITO` label rule must keep matching. If any of that breaks, the adapter escalates instead of retrying.
- Rotating the token is done without downtime: create a new `httpHeaderAuth` credential, repoint the webhook node and re-activate the workflow, prove the new token is accepted while the old one is rejected, then delete the old credential and update `exito.json`/the env file (`0600`, kept outside the repo). Verified on 2026-12-02 after rotation (new token `200`, old token `403`, full login succeeded).
