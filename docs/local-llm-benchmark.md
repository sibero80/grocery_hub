# Local LLM Assistant Architecture & 4-Candidate Benchmark

This branch (`feat/local-llm-assistant`, branched off `feat/whatsapp-group-channel`) integrates an optional, local-only OpenAI-compatible LLM assistant into Grocery Hub to absorb high-ambiguity Colombian Spanish conversation and add a pre-approval semantic safety gate, while keeping deterministic SKU/EAN matching, locks, invariants, and Home Assistant boundaries intact.

## 1. Integration Architecture (Tasks A–D + Strict Plan Audit)

All LLM client code lives in [custom_components/grocery_hub/core/llm_assistant.py](file:///root/groceryv2/grocery_hub/custom_components/grocery_hub/core/llm_assistant.py) using `post_json_oneshot` from `core/http_client.py` (INV-4 compliant, zero `homeassistant` imports per NFR-3):

- **Shared Static Prefix + Determinism**: Uses a single compact static system prompt (`SYSTEM_PROMPT_GROCERY_ES`, `< 2000` chars / `< 500` tokens) with `temperature=0.0`, `seed=42`, `cache_prompt=True`, and `enable_thinking=False` to maximize KV prefix reuse on both Gemma 4 SWA and Qwen3.x DeltaNet architectures.
- **INV-6 Guard & Graceful Fallback**: Every response goes through `validate_llm_output()` (rejects credential/payment keys and enforces strict per-task schema). Any HTTP error, timeout, malformed JSON, or schema violation logs cleanly and returns `None`, falling back to deterministic behavior.
- **4 Pluggable Flows**:
  - **Task A — Conversational Spanish List & Choice Fallback** (`QuotePlanner.parse_shopping_list_with_llm`, `WhatsAppOwnerChannel._schedule_llm_choice_reply`): Triggers when free-form WhatsApp chat has unparsed natural language lines or ambiguous choice replies (also supports comma-fragmented natural sentences cleanly while keeping small talk harmless).
  - **Task B — Ambiguous / Unlinked Grocy Linking** (`QuotePlanner._shortlist_grocy_candidates` + `disambiguate_grocy_product`): Disambiguates unmapped items against a compact shortlist of active Grocy catalog items (including `brand_policy`, `product_lock`, and size constraints) or asks the owner to clarify when genuinely ambiguous.
  - **Task C — Bounded Internal Match Check** (`matcher.match_demand` Stage 3 / `brand_agnostic` / `ask_band` / Stage 4 `subs`): Stage 1 (`sku_map`) and Stage 2 (`ean`) remain 100% deterministic; bounded LLM semantic filtering catches false positives (wrong product form, scent/audience, packaging vs. bulk) and demotes risky auto-matches to owner confirmation without overriding locks.
  - **Task D — Strict Final PurchasePlan Audit** (`QuotePlanner.audit_purchase_plan` with `strict_plan_audit=True` default): Audits the complete multi-store plan before owner approval, flagging subtle mismatches and surfacing `🤖 Auditoría LLM [...]` warnings directly in WhatsApp approval prompts.
- **Configuration**: Exposed via HA Options/Config Flow (`llm_enabled` default `False`, `llm_endpoint`, `llm_model`, `llm_timeout_s` default `20.0`, `llm_strict_plan_audit` default `True`).

## 2. Live 24-Scenario Colombian Spanish Benchmark

- **Fixture**: [tests/fixtures/llm_scenarios_es.json](file:///root/groceryv2/grocery_hub/tests/fixtures/llm_scenarios_es.json) (24 scenarios: 8 Task A, 6 Task B, 6 Task C, 4 Task D; zero PII).
- **Harness**: [tools/bench_local_llm.py](file:///root/groceryv2/grocery_hub/tools/bench_local_llm.py), driving our real `OpenAiLocalLlmAssistant` (`timeout_s=60.0`, `max_tokens=384`, `temperature=0.0`, `strict_plan_audit=True`) sequentially against ephemeral `llama-server` instances on `.211` (Ryzen 7 5700U iGPU Vulkan in CT 100) and `.210` (Ryzen 7 5700U bare metal CPU `ik_llama.cpp`).
- Both hosts were cleaned immediately after each run (`pgrep -a llama-server` verified empty on `.210` and `.211`; no permanent deployment applied).

### Side-by-Side Results

| Candidate | Host / Engine / Config | Accuracy | Valid JSON (INV-6) | Task A (8) | Task B (6) | Task C (6) | Task D (4) | Cold Startup | Cold Call | Warm Median | P95 Latency | KV Reuse | Peak RSS | VRAM Used | Est. 3-Call Quote Overhead |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Gemma-4-E4B-it-Q4_K_M** | `.211` Vulkan (`-ngl 99 -c 8192`) | **21/24 (87.5%)** | **100.0%** | 7/8 | 5/6 | **6/6** | **3/4** | 38.67 s | **27.95 s** | **10.92 s** | **29.51 s** | **71.5%** | **0.40 GB** | 3.26 GB | **~33 s** |
| **Qwen3.6-35B-A3B-APEX-I-Mini** | `.211` Vulkan (`-ngl 24 -c 8192`) | **22/24 (91.7%)** | 95.8% | **8/8** | **6/6** | 5/6 | **3/4** | 117.77 s | 32.80 s | 21.91 s | 49.31 s | 70.1% | 1.02 GB | 7.79 GB | ~66 s |
| **Qwen3.6-35B-A3B-APEX-MTP-I-Compact** | `.210` `ik_llama.cpp` (`-t 6 -tb 12 -rtr -ctx-ckpt-i 128 -ctx-ckpt-t 2`) | **22/24 (91.7%)** | 91.7% | 7/8 | **6/6** | **6/6** | **3/4** | 150.86 s | 41.19 s | 24.52 s | 32.86 s | 0.0%* | 16.51 GB | 0.20 GB | ~74 s |
| **Qwen3.5-4B-Q4_K_M** | `.211` Vulkan (`-ngl 99 -c 8192`) | 16/24 (66.7%) | 83.3% | 4/8 | 3/6 | **6/6** | **3/4** | 25.71 s | 35.07 s | 15.03 s | 32.67 s | 68.7% | 0.67 GB | 3.01 GB | ~45 s |

\* `ik_llama.cpp` reported `cached_tokens = 0` in the OpenAI usage object during alternating per-task prompt schemas and logged context-checkpoint drops on schema switches.

### Failure Breakdown & Operational Notes

1. **Gemma-4-E4B-it-Q4_K_M (`.211` Vulkan `-ngl 99`)**:
   - **100% INV-6 / JSON compliance (24/24)** and the **only model that passed `D02`** (the multi-issue strict plan audit, completing in `35.5s` while catching both flagged IDs `3498744` and `892526`).
   - 3 misses were conservative rather than structural: `A01` tagged `cart_command` instead of `shopping_list` (still extracted all 3 items cleanly), `B02` chose `ask_owner` instead of Grocy ID `41`, and `D01` raised an overly cautious warning on a valid organic bin bag match.
2. **Qwen3.6-35B-A3B-APEX-I-Mini (`.211` Vulkan `-ngl 24`)**:
   - Highest overall reasoning profile across conversational parsing (`A`: 8/8) and Grocy linking (`B`: 6/6).
   - 2 misses: `C02` false-accepted a wrong brand offer, and `D02` timed out at `60.7s` under the `60s` benchmark cap while streaming a verbose multi-issue audit.
   - Uses `7.79 GB` VRAM out of `.211`'s ~7.8 GiB UMA pool, leaving near-zero GPU headroom for concurrent workloads.
3. **Qwen3.6-35B-A3B-APEX-MTP-I-Compact (`.210` `ik_llama.cpp` CPU)**:
   - Strong `6/6` on both Grocy linking (`B`) and semantic offer checking (`C`).
   - 2 misses: `A01` failed INV-6 validation (`Item attributes must be a list` — emitted string instead of array), and `D02` truncated at `max_tokens=384` (`JSONDecodeError`, `57.1s`).
   - Leaves `.211` VRAM untouched (`0.20 GB`), at the cost of `16.51 GB` host RAM on `.210` and `24.5s` warm median latency per call.
4. **Qwen3.5-4B-Q4_K_M (`.211` Vulkan `-ngl 99`)**:
   - Not recommended: emitted non-list `attributes` on `A01–A03`, mis-mapped numeric reply `2` on `A08`, struggled on Grocy disambiguation (`3/6`), truncated `D02`, and ran slower (`15.03s` warm median) than `Gemma-4-E4B` (`10.92s`).

### Crucial `.211` LXC Vulkan Operational Finding (`llvmpipe` vs. `RADV RENOIR`)

In `.211` (unprivileged Proxmox LXC), `/dev/dri/renderD128` and `/dev/kfd` are owned `nobody:kvm` (`0660`, GID `993`; `/dev/dri/card0` is GID `44`). A plain `root` shell or SSH session lacks supplementary GID `993`, causing Mesa Vulkan to fail silently on RADV and fall back to **`Vulkan0: llvmpipe` CPU software rasterization** (~`1.1 tok/s`, ~`9.6 GB` RSS, timeouts).

Any `.211` systemd unit or Docker container running `llama-server` with Vulkan **must** grant supplementary groups `kvm` (`993`) and `video` (`44`) (e.g. `SupplementaryGroups=kvm video` in systemd, `group_add: ["993", "44"]` in Docker Compose, or `sg kvm`), after which `Vulkan0: AMD Radeon Graphics (RADV RENOIR)` engages cleanly.

## 3. Recommendation

- **Recommended Default (`.211` Vulkan): `Gemma-4-E4B-it-Q4_K_M`** (`-ngl 99`):
  - **2x faster** per call than the 35B MoE stacks (`10.9s` warm median vs. `21.9–24.5s`), **100% INV-6 schema validity**, `71.5%` KV prefix reuse, and lightweight (`3.26 GB` VRAM / `0.40 GB` RSS), fitting comfortably alongside Frigate/Ollama on `.211` with recommended HA config `llm_timeout_s: 45` and `max_tokens >= 512`.
- **Alternative High-Accuracy Option (`.210` CPU or `.211` `-ngl 24`): `Qwen3.6-35B-A3B-APEX`** if you prefer `6/6` on Task B Grocy linking and can tolerate `~22–25s` per call (`llm_timeout_s: 75–90`, `max_tokens: 512`) plus either `16.5 GB` host RAM on `.210` or `7.8 GB` VRAM on `.211`.

*(No permanent daemon has been deployed on `.210` or `.211` yet; both hosts remain clean awaiting your choice of candidate.)*
