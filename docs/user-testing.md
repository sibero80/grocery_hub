# User-testing runbook

How to prove a Grocery Hub build works on a real Home Assistant instance, and how to
back out quickly when it does not. Everything here is read-only against the merchants:
no service in this integration places an order (INV-1) or changes a cart without an
explicit approval (INV-2).

## 0. Preconditions

- Home Assistant **2026.11 or newer** with the `http` and `panel_custom` integrations.
- Grocy reachable from HA, plus a Grocy API key (`Manage API keys` in Grocy).
- Merchant credentials in `<config>/grocery_hub/secrets/` (`login`, `sites`, …) or
  `exito.json` for the Éxito access-key handoff (see
  [ADR-005](decisions/ADR-005-owner-delegated-email-access-key.md)).
- For Éxito passwordless login: the n8n workflow reachable from HA, with the same
  `code_webhook_token` value in n8n and `exito.json`.

## 1. Deploy, upgrade, roll back

```bash
# Preview (no connection, no secrets printed)
python3 -m tools.ha_deploy --host homeassistant.local --user hassio --dry-run

# Deploy (backs up the previous component + exito.json, then runs `ha core check`)
python3 -m tools.ha_deploy --host homeassistant.local --user hassio \
    --secrets-file ~/exito.json --restart

# If the SSH add-on user lacks a Supervisor API token, pass --skip-check and validate via HA/OpenCode:
python3 -m tools.ha_deploy --host homeassistant.local --user hassio \
    --secrets-file ~/exito.json --skip-check

# If the config check fails, the tool restores the previous deployment automatically.
# To roll back manually later:
python3 -m tools.ha_deploy --host homeassistant.local --user hassio --rollback
```

Backups live in `<config>/.grocery_hub_backup/` (outside `custom_components`, so HA
never tries to load them). A rollback followed by `ha core check` is the fastest way
out of a broken release; the HACS route is *Redownload → previous version*.

## 2. Post-deploy smoke test

1. **Settings → Devices & Services → Grocery Hub** shows the entry as loaded, with no
   repair badges.
2. Entities exist for every enabled merchant: `sensor.<merchant>_status`,
   `sensor.<merchant>_last_success`, `sensor.<merchant>_circuit_state`,
   `sensor.<merchant>_daily_budget_used`, plus `sensor.last_quote_total` and
   `sensor.pending_questions`.
3. The **Grocery Hub** sidebar panel loads and lists Grocy products.
4. Run one read-only quote:

   ```yaml
   service: grocery_hub.quote_list
   data:
     items: "2 leche deslactosada 1L\narroz 1kg x3"
   response_variable: quote
   ```

   Expect a plan with integer COP centavos, a `basket_hash`, and no cart changes.
   Errors now surface as readable service errors instead of raw tracebacks.

## 3. Éxito access-key handoff (ADR-005)

1. Confirm the workflow answers:

   ```bash
   curl -sS -X POST http://192.168.1.211:5678/webhook/grocery-hub-exito-access-key \
     -H 'Content-Type: application/json' \
     -H "X-Grocery-Hub-Token: $GROCERY_EXITO_CODE_WEBHOOK_TOKEN" \
     -d '{"request_id":"smoke","merchant":"exito","login":"<account email>",
          "since":"2026-01-01T00:00:00Z","timeout_s":5}'
   ```

   Expect `{"status":"timeout"}` when no mail arrived, or `{"status":"ok","code":"…",
   "source":{"message_id":"…"}}` when one did.
2. Trigger a login (reload the entry, or call `grocery_hub.refresh_prices` with
   `force: true`) and confirm the entry stays loaded and `sensor.exito_status` becomes
   `healthy` after a canary.
3. **Replay check:** the same email must never be accepted twice. A replayed
   `message_id` surfaces as a warning with `access_key_webhook_stale` and does **not**
   count as a failed login.
4. **Token rotation:** create a new `httpHeaderAuth` credential in n8n, repoint the
   webhook node, activate, then update `exito.json` and redeploy. The old token must
   return HTTP 403 and the new one 200 before you delete the old credential.

## 4. INV-5 lockout drill

Lockouts are persisted (`grocery_hub.login_guard` storage key), so they survive
restarts, and a green canary cannot clear them.

1. Make the handoff fail twice (for example point `code_webhook_token` at a wrong
   value in `exito.json` and reload). The integration raises a Repair issue
   "authentication failed" and `sensor.exito_status` reports `auth_failed`; the
   `sensor` attributes expose `login_locked: true` and the lock reason.
2. Fix the cause (restore the token, confirm n8n is up).
3. Clear the lock explicitly:

   ```yaml
   service: grocery_hub.reset_login_lockout
   data:
     merchant_id: exito   # omit to clear every merchant
   ```

4. Reload the entry and confirm the next canary is green and the repair issue is gone.

Never work around a lockout by deleting the storage file or restarting HA: that is
exactly the behaviour INV-5 exists to prevent. Captcha/OTP/WAF challenges are never
solved automatically; they always escalate to the owner.

## 5. Failure triage

| Symptom | Where to look |
|---|---|
| `sensor.<merchant>_status: circuit_open` | Daily cap / repeated 5xx; check `daily_budget_used`, wait for the backoff window. |
| `auth_failed` + repair issue | Credentials, session cookies, or an INV-5 lockout; run the lockout drill above. |
| `schema_drift` repair issue | Merchant changed their payload; capture the canary error in Diagnostics. |
| Quote returns no offers | Products not mapped in Grocy, or the merchant search changed; check the panel's mapping manager. |
| `cannot_connect` / `invalid_auth` in the config flow | Grocy URL, network, SSL verification, or API key. |

When reporting a problem, attach **Settings → Devices & Services → Grocery Hub →
Download diagnostics** plus the relevant `home-assistant.log` lines. Diagnostics are
already redacted; do not paste `exito.json` or the webhook token anywhere.

## 6. What must never happen

- An order, checkout, or payment request anywhere in the logs (INV-1).
- A cart mutation without `basket_hash` + `max_total` approval (INV-2).
- A secret (webhook token, cookies, API key, account email) in logs, diagnostics, or
  the panel (INV-3).
- More requests than the configured per-merchant interval/daily cap (INV-4).
- An OTP, captcha, or 2FA prompt answered without the owner (INV-5).
- Any money value that is not an integer number of centavos (INV-8).
