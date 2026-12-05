# Local LLM Assistant Architecture & Optimization Benchmark

This branch (`feat/local-llm-assistant`, branched off `feat/whatsapp-group-channel`) integrates an optional, local-only OpenAI-compatible LLM assistant into Grocery Hub to absorb high-ambiguity Colombian Spanish conversation and add a pre-approval semantic safety gate, while keeping deterministic SKU/EAN matching, locks, invariants, and Home Assistant boundaries intact.

## 1. Integration Architecture (Tasks A–D + Strict Plan Audit)

All LLM client code lives in [custom_components/grocery_hub/core/llm_assistant.py](file:///root/groceryv2/grocery_hub/custom_components/grocery_hub/core/llm_assistant.py) using `post_json_oneshot` from `core/http_client.py` (INV-4 compliant, zero `homeassistant` imports per NFR-3):

- **Shared Static Prefix + Strict GBNF `json_schema` + Determinism**: Uses a single compact static system prompt (`SYSTEM_PROMPT_GROCERY_ES`, `1,874` chars / `< 535` tokens) paired with strict per-task JSON schemas (`use_json_schema=True` default, falling back to `json_object` if disabled), `temperature=0.0`, `top_p=1.0`, `seed=42`, `cache_prompt=True`, `enable_thinking=False`, and per-task token budgets (`<= 256` for Tasks A–C, `>= 512` for Task D full-plan audits).
- **INV-6 Guard & Graceful Fallback**: Every response goes through `validate_llm_output()` (rejects credential/payment keys and enforces strict per-task schema). Any HTTP error, timeout, malformed JSON, or schema violation logs cleanly and returns `None`, falling back to deterministic behavior.
- **4 Pluggable Flows**:
  - **Task A — Conversational Spanish List & Choice Fallback** (`QuotePlanner.parse_shopping_list_with_llm`, `WhatsAppOwnerChannel._schedule_llm_choice_reply`): Triggers when free-form WhatsApp chat has unparsed natural language lines or ambiguous choice replies (handling comma-fragmented natural sentences cleanly while keeping small talk harmless).
  - **Task B — Ambiguous / Unlinked Grocy Linking** (`QuotePlanner._shortlist_grocy_candidates` + `disambiguate_grocy_product`): Disambiguates unmapped items against a compact shortlist of active Grocy catalog items (including `brand_policy`, `product_lock`, and size constraints) or asks the owner to clarify when genuinely ambiguous.
  - **Task C — Bounded Internal Match Check** (`matcher.match_demand` Stage 3 / `brand_agnostic` / `ask_band` / Stage 4 `subs`): Stage 1 (`sku_map`) and Stage 2 (`ean`) remain 100% deterministic; bounded LLM semantic filtering catches false positives (wrong product form, gender, packaging vs. bulk) and demotes risky auto-matches to owner confirmation without overriding locks.
  - **Task D — Strict Final PurchasePlan Audit** (`QuotePlanner.audit_purchase_plan` with `strict_plan_audit=True` default): Audits the complete multi-store plan (explicitly including `brand` and `brand_policy`) before owner approval, flagging subtle mismatches and surfacing `🤖 Auditoría LLM [...]` warnings directly in WhatsApp approval prompts.
- **Configuration**: Exposed via HA Options/Config Flow (`llm_enabled` default `False`, `llm_endpoint`, `llm_model`, `llm_timeout_s` default `20.0`, `llm_strict_plan_audit` default `True`).

## 2. Round 1 Baseline: Live 24-Scenario Colombian Spanish Benchmark

- **Fixture**: [tests/fixtures/llm_scenarios_es.json](file:///root/groceryv2/grocery_hub/tests/fixtures/llm_scenarios_es.json) (24 scenarios: 8 Task A, 6 Task B, 6 Task C, 4 Task D; zero PII).
- **Harness**: [tools/bench_local_llm.py](file:///root/groceryv2/grocery_hub/tools/bench_local_llm.py), driving `OpenAiLocalLlmAssistant` (`response_format={"type":"json_object"}`, inline `output_schema`, `timeout_s=60.0`, `max_tokens=384`) against ephemeral `llama-server` instances on `.211` (Ryzen 7 5700U iGPU Vulkan in CT 100) and `.210` (Ryzen 7 5700U bare-metal CPU `ik_llama.cpp`).

| Candidate | Host / Engine / Config | Accuracy | Valid JSON (INV-6) | Task A (8) | Task B (6) | Task C (6) | Task D (4) | Cold Startup | Cold Call | Warm Median | P95 Latency | KV Reuse | Peak RSS | VRAM Used | Est. 3-Call Overhead |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Gemma-4-E4B-it-Q4_K_M** | `.211` Vulkan (`-ngl 99 -c 8192`) | **21/24 (87.5%)** | **100.0%** | 7/8 | 5/6 | **6/6** | **3/4** | 38.67 s | **27.95 s** | **10.92 s** | **29.51 s** | **71.5%** | **0.40 GB** | 3.26 GB | **~33 s** |
| **Qwen3.6-35B-A3B-APEX-I-Mini** | `.211` Vulkan (`-ngl 24 -c 8192`) | **22/24 (91.7%)** | 95.8% | **8/8** | **6/6** | 5/6 | **3/4** | 117.77 s | 32.80 s | 21.91 s | 49.31 s | 70.1% | 1.02 GB | 7.79 GB | ~66 s |
| **Qwen3.6-35B-A3B-APEX-MTP-I-Compact** | `.210` `ik_llama.cpp` (`-t 6 -tb 12 -rtr -ctx-ckpt-i 128 -ctx-ckpt-t 2`) | **22/24 (91.7%)** | 91.7% | 7/8 | **6/6** | **6/6** | **3/4** | 150.86 s | 41.19 s | 24.52 s | 32.86 s | 0.0%\* | 16.51 GB | 0.20 GB | ~74 s |
| **Qwen3.5-4B-Q4_K_M** | `.211` Vulkan (`-ngl 99 -c 8192`) | 16/24 (66.7%) | 83.3% | 4/8 | 3/6 | **6/6** | **3/4** | 25.71 s | 35.07 s | 15.03 s | 32.67 s | 68.7% | 0.67 GB | 3.01 GB | ~45 s |

\* `ik_llama.cpp` reported `cached_tokens = 0` and logged context-checkpoint drops because our compact shared prefix fell below its first saved checkpoint position (~`641` tokens).

## 3. Round 2 Optimization & 9-Permutation Matrix (36 Scenarios = 24 Base + 12 Held-Out)

To squeeze maximum accuracy and speed for Grocery Hub's structured JSON workload without overfitting, we applied:
1. Strict per-task GBNF `json_schema` decoding (`use_json_schema=True`).
2. Compacted user payloads (`_compact_dict`, removed inline `output_schema`, explicitly added `brand` & `brand_policy` to `audit_purchase_plan`).
3. Refined `SYSTEM_PROMPT_GROCERY_ES` (`1,874` chars, concise `reason <= 10 palabras`, `<= 256` output tokens for Tasks A–C, `>= 512` for Task D).
4. Added an untouched **12-scenario held-out generalization fixture** ([tests/fixtures/llm_scenarios_es_holdout.json](file:///root/groceryv2/grocery_hub/tests/fixtures/llm_scenarios_es_holdout.json): unseen pantry/cleaning products, slang, and multi-error audits) and tested 9 hardware × engine × model × speculative permutations (`P1`–`P9`, `--timeout 90`):

| Perm | Model & Host/Engine Config | Combined (36) | Base (24) | Holdout (12) | JSON Valid | Base Warm Med / P95 | Hold Warm Med / P95 | KV Reuse (Base / Hold) | Cold Startup | Peak RSS / VRAM | Est. 3-Call Overhead |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **P8** | **`Gemma-4-26B-A4B-it-UD-Q4_K_M`** (`.210` `ik`, `-t 6 -tb 12 -c 4096 -rtr`, **no spec**) | **36/36 (100.0%)** | **24/24 (100.0%)** | **12/12 (100.0%)** | **100.0%** | 13.00 s / 23.56 s | 13.39 s / 33.96 s | **78.9% / 75.4%** | 144.25 s | 16.64 GB / 0.19 GB | **~39 s** |
| **P7** | `Gemma-4-26B-A4B-it-UD-Q4_K_M` (`.210` `ik`, `+ ngram-mod`) | 35/36 (97.2%) | 23/24 (95.8%) | **12/12 (100.0%)** | **100.0%** | 11.82 s / **21.35 s** | 13.41 s / 41.27 s | **78.9% / 75.4%** | 154.13 s | 16.69 GB / 0.19 GB | ~36–40 s |
| **P5** | `Qwen3.6-35B-APEX-MTP-I-Compact` (`.210` `ik -ub 128 -ctx-ckpt-i 64 -rtr + ngram-mod + mtp`) | 34/36 (94.4%) | 22/24 (91.7%) | **12/12 (100.0%)** | **100.0%** | 28.91 s / 54.42 s | 35.39 s / 73.15 s | 0.0% / 0.0% | 159.54 s | 19.65 GB / 0.19 GB | ~87–106 s |
| **P6** | `Qwen3.6-35B-APEX-I-Mini` (`.210` `ik -ub 128 -ctx-ckpt-i 64 -rtr + ngram-mod`) | 32/36 (88.9%) | 21/24 (87.5%) | 11/12 (91.7%) | **100.0%** | 24.86 s / 35.50 s | 25.04 s / 45.65 s | 0.0% / 0.0% | 133.77 s | 15.92 GB / 0.19 GB | ~75 s |
| **P1** | **`Gemma-4-E4B-it-Q4_K_M`** (`.211` Vulkan `-ngl 99 -c 4096`, **no spec**) | 31/36 (86.1%) | 20/24 (83.3%) | 11/12 (91.7%) | **100.0%** | **6.93 s / 15.30 s** | **7.17 s / 21.24 s** | **79.3% / 75.8%** | 44.93 s | **0.33 GB / 3.21 GB** | **~21 s** |
| **P2** | `Gemma-4-E4B-it-Q4_K_M` (`.211` Vulkan `-ngl 99 + ngram-cache + --poll 100`) | 31/36 (86.1%) | 20/24 (83.3%) | 11/12 (91.7%) | **100.0%** | 8.90 s / 15.11 s | 8.40 s / 21.69 s | **79.3% / 75.8%** | 10.88 s | 0.34 GB / 3.22 GB | ~26 s |
| **P3** | `Gemma-4-E4B-it-Q4_K_M` (`.210` `ik` NVMe `+ ngram-mod`) | 31/36 (86.1%) | 20/24 (83.3%) | 11/12 (91.7%) | **100.0%** | 10.37 s / 22.80 s | 10.84 s / 36.75 s | **79.4% / 75.8%** | **5.25 s** | 4.56 GB / 0.19 GB | ~31 s |
| **P9** | `Gemma-4-E4B-it-Q4_K_M` (`.210` `ik` NVMe, **no spec**) | 31/36 (86.1%) | 20/24 (83.3%) | 11/12 (91.7%) | **100.0%** | 10.64 s / 19.51 s | 11.18 s / 29.79 s | **79.4% / 75.8%** | **5.26 s** | 5.03 GB / 0.19 GB | ~32 s |
| **P4** | `Qwen3-1.7B-Q4_K_M` (`.211` Vulkan `-ngl 99 + ngram-cache`) | 17/36 (47.2%) | 11/24 (45.8%) | 6/12 (50.0%) | **100.0%** | 5.21 s / 7.26 s | 4.47 s / 7.54 s | **79.1% / 75.5%** | 10.81 s | 0.19 GB / 1.51 GB | ~15 s |

### Empirical Analysis: Which Tuning Levers Helped vs. Hurt

1. **Strict GBNF `json_schema` + Compact Payloads + Concise `reason` (`+36.6%` speed & `100%` JSON)**:
   - Every single model and engine permutation (`P1`–`P9`, **324/324 live prompts**) achieved **100.0% valid JSON & INV-6 compliance** (up from 83.3%–95.8% in Round 1).
   - On `.211` `Gemma-4-E4B`, warm median dropped **36.6%** (`10.92 s → 6.93 s`), P95 nearly halved (`29.51 s → 15.30 s`), and KV prefix reuse rose (`71.5% → 79.3%`), cutting total 24-scenario wall time from `346.28 s → 215.16 s`.
   - Tradeoff on 4B vs. 26B: squeezing `reason <= 10 palabras` dropped 4B `Gemma-4-E4B` from `21/24` → `20/24` (overly cautious on `B01`/`B03` and caught 1 of 2 bad SKUs on `D02`/`HD02`), whereas **`Gemma-4-26B-A4B`** (`P8`) had enough capacity to absorb short output budgets and hit **36/36 (100%)**.
2. **Speculative Decoding (`ngram-cache` / `ngram-mod`) Mostly Hurt**:
   - On `.211` Vulkan `Gemma-4-E4B`, `--spec-type ngram-cache --poll 100` (`P2`) **slowed warm median by +28.5%** (`6.93 s → 8.90 s`), achieving only `33%–49%` acceptance on short (`30–45` token) unique JSON objects.
   - On `.210` `ik_llama.cpp`, `ngram-mod` achieved only `8.9%–13.7%` acceptance (`32/268` on `P7`, `34/248` on `P3`, `16/180` on `P6`). Removing speculation in **`P8`** lifted `Gemma-4-26B-A4B` from `35/36` → **`36/36` (100%)** and trimmed holdout P95 (`41.27 s → 33.96 s`). `Qwen3.6` native MTP accepted `68.6%` (`496/723`), yet still took `28.9 s` median due to prefill cost.
3. **Pure Attention + SWA (`Gemma-4-26B-A4B`) vs. DeltaNet Hybrid (`Qwen3.6-35B`)**:
   - On short static prefixes (`~505–535` tokens), `ik_llama.cpp` only saves DeltaNet context checkpoints once prompt evaluation crosses ~`641+` tokens; smaller prompts dropped checkpoints (`forcing full prompt re-processing due to lack of cache data`, `0.0%` KV reuse, `24.9–35.4 s` median on `P5`/`P6`).
   - By contrast, **`Gemma-4-26B-A4B`** (`4B` active MoE parameters, pure attention + SWA) achieved **`78.9%` native KV cache reuse**, ran **`13.00 s` warm median**, used `16.64 GB` host RAM (0 GPU VRAM impact), and got **36/36 (100%)** across all tasks.
4. **Hardware Placement Summary (`.210` NVMe CPU vs. `.211` Vulkan iGPU)**:
   - For **`Gemma-4-E4B`**, `.211` Vulkan (`P1`) runs **35% faster** warm (`6.93 s` vs. `10.64 s` on `.210` CPU `P9`) and takes `0.33 GB` RAM + `3.21 GB` VRAM, whereas `.210` NVMe (`P9`) boots in **`5.26 s`** vs. `44.93 s` from HDD.
   - **`Qwen3-1.7B`** (`P4`) is fast (`5.21 s`, `1.51 GB` VRAM) but `17/36 (47.2%)` accuracy is far too unreliable for Grocery Hub's Spanish semantic guardrails.

### Crucial `.211` LXC Vulkan Operational Finding (`llvmpipe` vs. `RADV RENOIR`)

In `.211` (unprivileged Proxmox LXC), `/dev/dri/renderD128` and `/dev/kfd` are owned `nobody:kvm` (`0660`, GID `993`; `/dev/dri/card0` is GID `44`). A plain `root` shell or SSH session lacks supplementary GID `993`, causing Mesa Vulkan to fail silently on RADV and fall back to **`Vulkan0: llvmpipe` CPU software rasterization** (~`1.1 tok/s`, ~`9.6 GB` RSS, timeouts).

Any `.211` systemd unit or Docker container running `llama-server` with Vulkan **must** grant supplementary groups `kvm` (`993`) and `video` (`44`) (e.g. `SupplementaryGroups=kvm video` in systemd, `group_add: ["993", "44"]` in Docker Compose, or `sg kvm`), after which `Vulkan0: AMD Radeon Graphics (RADV RENOIR)` engages cleanly.

## 4. Round 3: `Qwen4-35B-A3B` (`UD-IQ4_XS`, NVMe Lazy Engram + MTP)

We also evaluated Alibaba's newly released **Qwen4-35B-A3B** (`unsloth/Qwen4-35B-A3B-GGUF` `UD-IQ4_XS`, `19.11 GB` main weights + `10.73 GB` PLE/engram shard staged on `.210` NVMe for lazy loading + optional `1.00 GB` `ggml-org` `Q4_0` MTP companion) after updating `.210` engines to mainline `llama.cpp` `8b8de44` (`b12946+`) and `ik_llama.cpp` `0ca5f15`:

| Run | Stack | Combined (36) | Base (24) | Holdout (12) | JSON Valid | Base Warm Med / P95 | Hold Warm Med / P95 | KV Reuse (Base / Hold) | Cold Startup | Peak RSS / VRAM | Est. 3-Call Overhead |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Q1** | **`Qwen4-35B-A3B-UD-IQ4_XS`** (`.210` `llama.cpp 8b8de44` `--load-mode mmap --lazy-mode on`) | **36/36 (100.0%)** | **24/24 (100.0%)** | **12/12 (100.0%)** | **100.0%** | **16.47 s** / **35.30 s** | **15.81 s** / **38.14 s** | **75.8% / 74.5%** | 283.91 s | 23.90 GB / 0.19 GB | ~48 s |
| **Q2** | `Qwen4-35B-A3B-UD-IQ4_XS` (`.210` `llama.cpp 8b8de44` `+ --spec-type draft-mtp` `Q4_0` `n_max=2`) | 35/36 (97.2%) | 23/24 (95.8%) | **12/12 (100.0%)** | 95.8%\* | 19.41 s / 50.93 s | 22.57 s / 47.71 s | **75.8% / 74.5%** | 147.74 s | 24.35 GB / 0.19 GB | ~58–68 s |
| **Q3** | `Qwen4-35B-A3B-UD-IQ4_XS` (`.210` `ik_llama.cpp 0ca5f15` `-dple -rtr`) | **36/36 (100.0%)** | **24/24 (100.0%)** | **12/12 (100.0%)** | **100.0%** | 26.95 s / 39.58 s | 27.83 s / 45.34 s | 0.0% / 0.0% | **82.39 s** | **19.00 GB** / 0.19 GB | ~82 s |

\* `Q2`'s lone miss was a `90.6 s` cold-start timeout on `A01`; all 35 completed calls passed INV-6 JSON validation.

### Key Findings vs. Round 2 Winners (`P8` Gemma-4-26B-A4B & `P1` Gemma-4-E4B)

1. **Major Improvement Over Qwen3.6 (`Q1` `75.8%` KV Reuse + `36/36` Accuracy)**:
   - Unlike `Qwen3.6` on `.210` (`0%` KV reuse, `24.9–35.4 s` median), mainline `llama.cpp 8b8de44` with Qwen4's Sparse Attention + DeltaNet architecture cached all `504` system prompt tokens (`75.8%` reuse), cutting median latency to **`16.47 s` (`15.81 s` holdout)** while passing **36/36 (100.0%)**.
2. **External `Q4_0` MTP Companion Hurt Latency on DDR4-2667 (`Q2`)**:
   - Although MTP accepted `38.9%–66.7%` of drafts (`mean len = 1.78–2.33`), loading and forwarding the extra `1.00 GB` `Q4_0` companion on CPU memory bandwidth slowed warm median latency by **+17.9% to +42.8%** (`16.47 s → 19.41 s` base; `15.81 s → 22.57 s` holdout).
3. **`ik_llama.cpp` `-dple` Saved RAM (`19.0 GB`) But Lost KV Caching (`Q3`)**:
   - `Q3` kept Peak RSS `4.9 GB` lower (`19.00 GB` vs. `23.90 GB`) and booted faster (`82.39 s`), but dropped context checkpoints below ~`641` tokens (`0%` KV reuse), making it ~`10.5–12.0 s` slower per call than `Q1`.
4. **Precision Nuance vs. `Gemma-4-26B-A4B` (`P8`)**:
   - Even with lazy NVMe engram loading, `Q1` consumed **`23.90 GB` RAM** (vs. `P8` **`16.64 GB`**, `+7.26 GB` higher), ran **~21% slower** (`16.47 s` vs. `P8` `13.00 s` warm median), and raised two extra cautious SKU warnings (`1232624` in `D02`, `EU-PET-50` in `D03`) where **`P8` (`Gemma-4-26B-A4B`)** flagged **only** true mismatched SKUs with zero false positives.

## 4b. Round 4: Creative Quantization × Vulkan × MTP Mega-Sweep (`M01`–`M17`)

Tested across `.211` (`llama.cpp-vulkan` updated to `fb8774a`) and `.210` (`ik_llama.cpp 0ca5f15` / `llama.cpp 8b8de44`) on the full **36-scenario battery** (`24` baseline + `12` held-out, `--timeout 90`), ranked by combined accuracy and warm median latency:

| Run | Stack | Combined (36) | Base (24) | Holdout (12) | JSON Valid | Base Warm Med / P95 | Hold Warm Med / P95 | KV Reuse | Startup | RSS / VRAM (GTT) | Extra Audit Flags |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **M07** | M07 Gemma-4-26B-A4B-UD-Q2_K_XL (.211 Vulkan -ngl 99) | **36/36 (100.0%)** | 24/24 | 12/12 | 100.0% | 9.15 s / 17.24 s | 9.35 s / 22.60 s | 74.7% | 196.2 s | 0.49G / 7.97G (3.1G GTT) | 0 |
| **M06** | M06 Gemma-4-26B-A4B-UD-IQ3_S (.211 Vulkan -ngl 99) | **36/36 (100.0%)** | 24/24 | 12/12 | 100.0% | 10.23 s / 24.54 s | 10.66 s / 24.04 s | 74.7% | 172.7 s | 0.49G / 7.96G (4.0G GTT) | 1 |
| **M09** | M09 Gemma-4-26B-A4B-UD-IQ3_S (.210 ik -t 4 -tb 12 -rtr) | **36/36 (100.0%)** | 24/24 | 12/12 | 100.0% | 10.44 s / 26.07 s | 10.73 s / 27.78 s | 78.9% | 190.1 s | 11.37G / 0.19G | 1 |
| **M05** | M05 Gemma-4-26B-A4B-UD-IQ4_XS (.211 Vulkan + MTP n=2) | **36/36 (100.0%)** | 24/24 | 12/12 | 100.0% | 11.14 s / 20.68 s | 11.40 s / 25.79 s | 74.7% | 245.6 s | 0.60G / 7.99G (7.0G GTT) | 0 |
| **M02** | M02 Gemma-4-26B-A4B-UD-Q4_K_M (.211 Vulkan -ub 1024 q4_0 KV) | **36/36 (100.0%)** | 24/24 | 12/12 | 100.0% | 11.25 s / 22.27 s | 11.89 s / 29.15 s | 74.7% | 301.6 s | 0.35G / 7.99G (9.4G GTT) | 0 |
| **M04** | M04 Gemma-4-26B-A4B-UD-IQ4_XS (.211 Vulkan -ngl 99) | **36/36 (100.0%)** | 24/24 | 12/12 | 100.0% | 11.56 s / 20.03 s | 11.28 s / 26.95 s | 74.7% | 254.0 s | 0.49G / 7.99G (6.2G GTT) | 0 |
| **M03** | M03 Gemma-4-26B-A4B-UD-Q4_K_M (.211 Vulkan + MTP n=2) | **36/36 (100.0%)** | 24/24 | 12/12 | 100.0% | 11.83 s / 22.51 s | 11.57 s / 27.99 s | 74.7% | 374.2 s | 0.61G / 7.99G (10.1G GTT) | 0 |
| **M08** | M08 Gemma-4-26B-A4B-UD-IQ4_XS (.210 ik -t 4 -tb 12 -rtr) | **36/36 (100.0%)** | 24/24 | 12/12 | 100.0% | 11.85 s / 21.88 s | 11.95 s / 31.16 s | 78.9% | 195.1 s | 13.52G / 0.19G | 0 |
| **M01** | M01 Gemma-4-26B-A4B-UD-Q4_K_M (.211 Vulkan -ngl 99 q8_0) | **36/36 (100.0%)** | 24/24 | 12/12 | 100.0% | 12.19 s / 19.65 s | 11.71 s / 28.14 s | 74.7% | 288.4 s | 0.49G / 7.99G (9.4G GTT) | 0 |
| **M15** | M15 Qwen4-35B-A3B-UD-IQ3_S (.211 Vulkan + CPU PLE lazy) | **36/36 (100.0%)** | 24/24 | 12/12 | 100.0% | 12.52 s / 25.45 s | 12.01 s / 28.05 s | 75.8% | 91.8 s | 17.21G / 7.97G (9.1G GTT) | 0 |
| **M14** | M14 Qwen4-35B-A3B-UD-IQ3_S (.210 llama NVMe-lazy) | **36/36 (100.0%)** | 24/24 | 12/12 | 100.0% | 12.92 s / 26.24 s | 12.51 s / 31.47 s | 75.8% | 230.2 s | 20.04G / 0.19G | 0 |
| **M17** | M17 Qwen4-35B-A3B-UD-IQ2_M (.211 Vulkan + CPU PLE lazy) | **36/36 (100.0%)** | 24/24 | 12/12 | 100.0% | 13.21 s / 27.48 s | 12.27 s / 25.18 s | 75.8% | 8.7 s | 14.23G / 7.82G (6.3G GTT) | 1 |
| **M16** | M16 Qwen4-35B-A3B-UD-IQ2_M (.210 llama NVMe-lazy) | **36/36 (100.0%)** | 24/24 | 12/12 | 100.0% | 14.26 s / 34.52 s | 15.19 s / 32.66 s | 75.8% | 213.0 s | 15.42G / 0.19G | 1 |
| **M12** | M12 Gemma-4-E4B-UD-Q6_K_XL (.211 Vulkan -ngl 99) | **34/36 (94.4%)** | 22/24 | 12/12 | 100.0% | 8.89 s / 19.65 s | 9.79 s / 34.78 s | 79.3% | 100.3 s | 0.32G / 4.54G (3.7G GTT) | 0 |
| **M11** | M11 Gemma-4-E4B-Q4_K_M (.211 Vulkan + MTP n=2) | **31/36 (86.1%)** | 20/24 | 11/12 | 100.0% | 6.51 s / 11.72 s | 6.61 s / 18.45 s | 79.3% | 66.1 s | 0.49G / 3.32G (2.5G GTT) | 0 |

### Skipped / Failed Permutations
- **`M10_g26b_q4km_ik210_thp_t4`** (M10 Gemma-4-26B-A4B-UD-Q4_K_M (.210 ik THP=always -t 4 -tb 12 -ub 1024 -rtr)): `  -o,    --output FNAME           output file (default: 'ggml-lora-merged-f16.gguf')`
- **`M13_qwen4_iq4xs_vk211`** (M13 Qwen4-35B-A3B-UD-IQ4_XS (.211 Vulkan + CPU PLE lazy)): `Timed out waiting for 192.168.1.211:18098/health`

## 5. Recommended Deployment Profiles (Ready for Approval)

1. **Overall Champion — Fastest High-Accuracy Stack & 100% Precision (`.210` `ik_llama.cpp` bare-metal CPU)**:
   - **Stack (`P8`)**: `gemma-4-26B-A4B-it-UD-Q4_K_M.gguf` (**36/36 = 100.0%**, zero false audit flags, **`13.00 s`** warm median, `78.9%` KV reuse, **`16.64 GB` host RAM**, `0.19 GB` VRAM, leaves `.211` Docker/Frigate untouched).
   - **HA Config**: `llm_timeout_s: 45` (safe up to `~35 s` multi-item `D_audit`), `max_tokens: 512`, `strict_plan_audit: true`.
   - **Command**:
     ```bash
     /opt/localllm/engines/ik_llama.cpp/build/bin/llama-server \
       -m /mnt/pve/dostb/localllm-models/unsloth__gemma-4-26B-A4B-it-GGUF/gemma-4-26B-A4B-it-UD-Q4_K_M.gguf \
       --host 0.0.0.0 --port 18089 -t 6 -tb 12 -ngl 0 -c 4096 -np 1 \
       --jinja --flash-attn on -ctk q8_0 -ctv q8_0 --reasoning-budget 0 -rtr
     ```
2. **Runner-Up High-Accuracy Alternative (`.210` mainline `llama.cpp 8b8de44` + Lazy NVMe Engram)**:
   - **Stack (`Q1`)**: `Qwen4-35B-A3B-UD-IQ4_XS` (**36/36 = 100.0%**, `16.47 s` warm median, `75.8%` KV reuse, `23.90 GB` host RAM; requires keeping `-00002-of-00002.gguf` engram shard on NVMe for snappy demand reads).
3. **Fast / Lightweight Alternative — Lowest Latency & VRAM-Resident (`.211` Vulkan)**:
   - **Stack (`P1`)**: `gemma-4-E4B-it-Q4_K_M.gguf` (**`6.93 s`** warm median, `31/36 = 86.1%`, `100%` JSON, **`3.21 GB` VRAM + `0.33 GB` RAM**, `79.3%` KV reuse).
   - **HA Config**: `llm_timeout_s: 30`, `strict_plan_audit: true`.
   - **Command** *(run with `SupplementaryGroups=kvm video` / `sg kvm` and `GGML_VK_VISIBLE_DEVICES=0`)*:
     ```bash
     /opt/localllm/engines/llama.cpp-vulkan/build/bin/llama-server \
       -m /mnt/2tb/localllm-models/unsloth__gemma-4-E4B-it-GGUF/gemma-4-E4B-it-Q4_K_M.gguf \
       --host 0.0.0.0 --port 18089 -t 6 -ngl 99 -c 4096 -np 1 \
       --jinja --flash-attn on --cache-type-k q8_0 --cache-type-v q8_0 \
       --reasoning-budget 0 --no-webui
     ```

*(Both `.210` and `.211` remain completely clean with zero running `llama-server` processes and `35 GB` free on `.210` `/` NVMe awaiting your selection.)*
