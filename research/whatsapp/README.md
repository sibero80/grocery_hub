# Home Assistant WhatsApp Discovery (WP-WA0)

> **Audit mode**: Strictly read-only via the Home Assistant OpenCode add-on (`home-assistant-read-only` agent).  
> **Safety**: No files or HA settings were modified, no WhatsApp messages were sent, and all phone numbers, JIDs, API keys, webhook URLs/tokens, and admin numbers are omitted or redacted as `<REDACTED>`.

---

## 1. Installed Add-on & Integration Status

### 1.1 FaserF `ha-whatsapp` Add-on (Target)

| Field | Value | Status | Source |
|---|---|---|---|
| Supervisor slug | `605cee21_whatsapp` | Verified | `supervisor_app_inspect`, `update.whatsapp_gateway_update` |
| Name / Version | `WhatsApp Gateway` / `2.2.0` (latest) | Verified | Supervisor inspect |
| State | **`started`** | Verified | Supervisor inspect |
| Internal port | `8066` (`DEFAULT_PORT` in integration) | Verified | `custom_components/whatsapp/const.py:16` |
| Internal hostname | **Not directly exposed by `supervisor_app_inspect`** (`605cee21-whatsapp.local.hass.io` expected by Supervisor naming convention; `config_flow.py` references `http://localhost:8066` and legacy `7da084a7-whatsapp`) | `UNVERIFIED` | `config_flow.py:110-118,751-773` |
| Non-secret options | `log_level: "info"`, `reset_session: false`, `send_message_timeout: 25000`, `keep_alive_interval: 30000`, `mask_sensitive_data: false`, `webhook_enabled: false`, `ui_auth_enabled: false`, `mark_online: false`, `welcome_message_enabled: false`, `admin_notifications_enabled: true`, `message_send_interval: 1000`, `group_fetch_interval: 300000`, `group_fetch_cooldown_on_error: 60000`, `group_fetch_cooldown_on_rate_limit: 900000`, `sync_full_history: false`, `reject_unauthorized: true`, `auto_install_integration: true` | Verified | `supervisor_app_inspect` (`option_states`) |
| Secret/withheld options | `webhook_url`, `webhook_token`, `ui_auth_password`, `media_folder`, `admin_numbers`, `github_token` | Redacted | `supervisor_app_inspect` |

> **Note**: Another unrelated WhatsApp add-on (`4864be01_whatsapp_addon`, DeepPurple77 v1.5.6) is installed in `stopped` state, and `/config/custom_components/wapi/` (v0.2.0) is also present on disk. Neither is `FaserF/ha-whatsapp`.

### 1.2 Custom Integration (`/config/custom_components/whatsapp/`)

| Field | Value | Status | Source |
|---|---|---|---|
| Domain / Name | `whatsapp` / `WhatsApp Integration` | Verified | `whatsapp/manifest.json` |
| Version | `2.2.0` | Verified | `whatsapp/manifest.json` |
| `iot_class` / `config_flow` | `local_push` / `true` (`after_dependencies: ["hassio"]`) | Verified | `whatsapp/manifest.json` |
| Runtime status | Loaded and connected (`binary_sensor.whatsapp_<REDACTED>` is `on`, `notify.whatsapp_<REDACTED>` registered) | Verified | HA entity registry / state |

---

## 2. Notify & `whatsapp.*` Services and Exact Schemas

### 2.1 Available Service Names

1. **Legacy Notify Service**: `notify.whatsapp`
   - Registered in `custom_components/whatsapp/notify.py:73-104` (only if not already registered).
   - Schema:
     ```yaml
     message: string (required)
     target: list[string] (optional)
     data: dict (optional)
     account: string (optional)
     ```
2. **Notify Entity**: `notify.whatsapp_<REDACTED>` (`WhatsAppNotificationEntity`, `notify.py:57-259`, unique id `<entry_id>_notify`).
   - Supports `notify.send_message` with `message` and `data` (`attachment`/`attachments`, `quote`/`reply_to`, `buttons`/`inline_keyboard`, `poll`).
3. **Domain Services (`whatsapp.*`)**: Registered in `custom_components/whatsapp/__init__.py:697+` with `SupportsResponse.OPTIONAL`, returning:
   ```json
   {
     "success": true,
     "message_id": "<msg_id>",
     "message_ids": ["<msg_id>"],
     "errors": []
   }
   ```

### 2.2 Plain Text Message Schema

**Primary service**: `whatsapp.send_message` (`services.yaml:1-72`, `__init__.py:1210-1232`)

```yaml
account: string          # optional; phone number or config entry_id (omit if single account)
target: string | list    # required; phone number, group JID, comma-separated string, or YAML list
message: string          # required; supports *bold*, _italic_, ~strike~, ```mono```, \n
quote: string            # optional; message ID to quote/reply (takes precedence over reply_to)
reply_to: string         # optional; legacy alias for quote
expiration: int          # optional; disappearing message TTL in seconds (0 .. 7776000)
```

Via `notify.whatsapp`: `message` (required), `target` (optional `list[str]`), `data.quote` / `data.reply_to` / `data.expiration` (optional).

### 2.3 Interactive Buttons Schema

**Primary service**: `whatsapp.send_buttons` (`services.yaml:745-838`, `__init__.py:1444-1457`, `api.py:2028-2203`)

```yaml
account: string          # optional
target: string | list    # required
message: string          # required; body text above buttons
buttons: list[dict]      # required; non-empty list of {id|buttonId: str, displayText|text: str}
                         # services.yaml documents max 3 buttons
footer: string           # optional
quote: string            # optional
reply_to: string         # optional
expiration: int          # optional (0 .. 7776000)
```

Via `notify.whatsapp`: pass `data.buttons` (or Telegram-style `data.inline_keyboard`) and optional `data.footer` (`notify.py:356-389`).

> **CRITICAL FINDING — Interactive Button Deprecation & `buttons_as_polls` Emulation**:  
> The integration logs a warning that WhatsApp deprecated native interactive buttons on standard Multi-Device/Web accounts (mobile clients may render plain text without clickable buttons).  
> When the integration option `buttons_as_polls` is enabled, `send_buttons` **automatically emulates buttons via `send_poll`** (appending a placeholder option if only 1 button is given to satisfy WhatsApp's 2-option minimum) and maps the resulting poll vote back to a `whatsapp_button_pressed` event (`api.py:2028-2120`, `__init__.py:521-557`).  
> Whether `buttons_as_polls` is currently enabled in this HA instance's config entry options was not printed (`UNVERIFIED`); **`whatsapp.send_poll` or `send_buttons` with `buttons_as_polls` + numeric text reply fallback ("1", "2", "sí", "no") is the reliable path for `WhatsAppOwnerChannel` (§12.2)**.

### 2.4 Poll Schema

**Primary service**: `whatsapp.send_poll` (`services.yaml:73-160`, `__init__.py:1234-1263`, `api.py:1011-1110`)

```yaml
account: string                    # optional
target: string | list              # required
question: string                   # required
options: list[string]              # required; 2 to 12 unique non-empty strings
allow_multiple_responses: boolean  # optional, default false (maps to selectableCount: 1 vs 0)
quote: string                      # optional
reply_to: string                   # optional
expiration: int                    # optional (0 .. 7776000)
```

Via `notify.whatsapp`: pass `data.poll = {"question": ..., "options": [...], "allow_multiple_responses": false}` (`notify.py:276-293`).

---

## 3. Incoming Message Mechanism & Reply Event Schemas

### 3.1 Mechanism (Polling vs Webhook)

- **Active mechanism**: The integration polls the add-on's REST endpoint `GET {host}/events?session_id=...` (authenticated with `X-Auth-Token`, 10s HTTP timeout) via `WhatsAppApiClient._poll_loop()` (`api.py:335-452`).
- **Webhook status**: `webhook_enabled` is **`false`** in add-on `605cee21_whatsapp` options. Although `whatsapp.configure_webhook` exists to instruct the add-on to POST events to an external URL (`/settings/webhook`), the HA integration itself receives incoming events through its REST polling loop and fires HA bus events.
- **Loop guard & filtering** (`__init__.py:315-519`):
  - Echoes of HA-sent messages (tracked in `client._sent_message_ids`) are dropped.
  - `fromMe` messages fire `whatsapp_message_sent` and only also fire `whatsapp_message_received` if `CONF_SELF_MESSAGES` is enabled.
  - Non-whitelisted senders/groups are filtered if a whitelist is configured.

### 3.2 HA Bus Event Names & Schemas

Constants in `const.py:47-48` and runtime firing in `__init__.py:315-557`:

1. **`whatsapp_message_received`** (incoming messages & non-button-filtered poll updates):
   ```yaml
   # Original addon event fields preserved via {**data} passthrough, plus:
   type: string                # lowercased for internal checks (e.g., message/config/state)
   sender: string              # full sender JID (or "me" if fromMe with self_messages)
   raw_sender: string          # original sender JID
   sender_number: string       # cleaned phone number / JID localpart
   person_number: string       # same as sender_number
   entry_id: string            # HA config entry id
   session_id: string          # integration session id (default "default")
   raw: dict                   # original raw message object from addon (if present)
   # Addon payload fields such as id/message_id/text/message/vote pass through
   ```

2. **`whatsapp_message_sent`** (outgoing / `fromMe` messages):
   ```yaml
   from: "me"
   to: string                  # remote JID
   sender: "me"
   sender_number: string
   recipient: string           # remote JID
   recipient_number: string
   is_group: bool
   entry_id: string
   session_id: string
   from_me: true
   group_id: string            # present when is_group is true
   ```

3. **`whatsapp_button_pressed`** (button replies & `buttons_as_polls` emulated replies):
   ```yaml
   # Spread of enriched incoming event fields above, plus:
   button_id: string           # selected button ID
   ```
   Extracted from:
   - `raw.message.buttonsResponseMessage.selectedButtonId`
   - `raw.message.listResponseMessage.singleSelectReply.selectedRowId`
   - `raw.message.templateButtonReplyMessage.selectedId`
   - Or emulated poll vote: matches `raw.message.pollUpdateMessage.pollCreationMessageKey.id` against active button-emulation map and maps `vote` text back to `button_id` (ignoring single-button placeholder).

4. **Poll vote replies**:
   - **There is NO dedicated `whatsapp_poll_vote` event** in the integration (`__init__.py:521-557`).
   - Poll updates arrive via `/events` polling and fire `whatsapp_message_received` (with `vote` list and `raw.message.pollUpdateMessage`), while *also* firing `whatsapp_button_pressed` if the poll ID matches an active emulated button poll.
   - Exact addon-level raw fields inside `vote` / `pollUpdateMessage` when a real non-emulated poll is voted on were not observed live (`UNVERIFIED` — no test messages triggered).

---

## 4. Polling Intervals, Limits, & Rate-Limit Behavior

| Parameter | Value / Behavior | Status | Source |
|---|---|---|---|
| Integration event poll interval (`polling_interval`) | Default **`5s`** (min `5s` in options flow); `api.py` client default `2s`; stalled watchdog `max(60, interval*4)` | Verified | `const.py:34`, `config_flow.py:1241-1244`, `__init__.py:597-599`, `api.py:356-385` |
| Coordinator `update_interval` | Default **`30s`** (exponential backoff `5s * 2^n`, cap `300s` when unreachable) | Verified | `coordinator.py:94-129` |
| Add-on `message_send_interval` | **`1000` ms** | Verified | `supervisor_app_inspect` |
| Add-on `send_message_timeout` | **`25000` ms** | Verified | `supervisor_app_inspect` |
| Add-on `keep_alive_interval` | **`30000` ms** | Verified | `supervisor_app_inspect` |
| Add-on group fetch intervals | `group_fetch_interval: 300000` ms, error cooldown `60000` ms, rate-limit cooldown `900000` ms | Verified | `supervisor_app_inspect` |
| Text message size limit | **No explicit limit enforced in custom component code** (WhatsApp protocol limits apply upstream) | Verified (in code) | `api.py`, `notify.py` |
| Media size notes (docs only) | Image `16 MB`, Audio `16 MB`, Video `16 MB`/`64 MB`, Document `100 MB` | Verified | `services.yaml:161-414` |
| Poll options limit | **`2` to `12` unique non-empty strings** (strictly validated) | Verified | `__init__.py:1234-1248`, `api.py:1027-1043` |
| Buttons count limit | `services.yaml` states **max `3` buttons** (not strictly enforced in `api.py` Python validation) | Verified | `services.yaml:788-790`, `api.py:2038-2051` |
| Send retry & 429 backoff | `retry_attempts` default `2` (0–10); backoff `2^attempt`s; on HTTP 429 waits `15 * (attempt + 1)`s; poll loop sleeps `15s` on 429 | Verified | `api.py:100,430-436,957-1002` |
| Integration HTTP timeouts | Send text/poll/buttons/etc.: `30s`; video/audio: `60s`; document: `300s`; events poll: `10s`; health/connect: `20s` | Verified | `api.py` |

---

## 5. Unverified Items (`UNVERIFIED`)

1. **`UNVERIFIED`**: Exact resolved internal Supervisor hostname of `605cee21_whatsapp` (not returned by `supervisor_app_inspect`; expected `605cee21-whatsapp.local.hass.io` or `localhost:8066` if host-networked, only needed if bypassing the HA integration—which `WhatsAppOwnerChannel` does **not** need to do since it can call HA `whatsapp.*` services and listen to `whatsapp_message_received` / `whatsapp_button_pressed`).
2. **`UNVERIFIED`**: Exact live `vote` / `pollUpdateMessage` JSON payload structure in `whatsapp_message_received` (not triggered in read-only audit).
3. **`UNVERIFIED`**: Whether `buttons_as_polls` and `self_messages` options are currently enabled on the active HA config entry (not dumped to avoid exposing entry data).
