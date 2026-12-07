# Expanded Multi-Domain Local LLM Benchmark (HA, Music, To-Do, Notes + Grocery Hub)

This study expands our local LLM evaluation beyond structured Grocery Hub JSON tasks ([docs/local-llm-benchmark.md](file:///root/groceryv2/grocery_hub/docs/local-llm-benchmark.md)) to cover **everyday short 1–3 turn local assistant control** prioritizing **low latency + accuracy** using native OpenAI `tools` function calling.

> [!TIP]
> For the follow-up **104-run 8-hour deep optimization pass** (engine updates, `GGML_VK_DISABLE_FA_FLIP=1`, `-t 4 -ub 256`, `MTP p-min=0.7`, `.210` Google `QAT-Q4_0` & `UD-IQ2_M`, plus multi-app KV slot switching UX), see [docs/local-llm-8h-optimization.md](file:///root/groceryv2/grocery_hub/docs/local-llm-8h-optimization.md).

## 1. Suite Architecture (80 Total Scenarios = 44 Local Control + 36 Grocery Hub)

- **Fixture**: [tests/fixtures/llm_local_assistant_suite_es.json](file:///root/groceryv2/grocery_hub/tests/fixtures/llm_local_assistant_suite_es.json) (`44` Spanish scenarios, `54` assistant inference turns, `12` OpenAI function-calling tools, compact static prefix `~1,522–1,526` tokens on Gemma-4 / `~1,833` tokens on Qwen4, zero PII).
- **Harness**: [tools/bench_local_assistant.py](file:///root/groceryv2/grocery_hub/tools/bench_local_assistant.py), calling `/v1/chat/completions` sequentially with `tool_choice="auto"`, `parallel_tool_calls=True`, `temperature=0.0`, `seed=42`, `max_tokens=320`, `cache_prompt=True`, `chat_template_kwargs={"enable_thinking": False}`.
- **Composite Score (`0–100`)**:
  - **Accuracy (`65 pts`)**: `30 * scenario_pass_rate + 15 * tool_f1 + 10 * multiturn_acc + 10 * restraint_acc`
  - **Short-Turn Speed (`35 pts`)**: `20 * clamp((18 - warm_med)/16) + 10 * clamp((30 - warm_p95)/26) + 5 * clamp((15 - mt_med)/13.5)`

| Track | Count | Scope Tested |
|---|---:|---|
| **`ha`** (`HA01`–`HA10`) | 10 | Lights (area/brightness/color), AC (`temperatura`/`modo`), blinds, scenes (`cine`), door status, 2- & 3-tool parallel HA commands, missing-room clarification (`0` tools) |
| **`music`** (`MU01`–`MU08`) | 8 | Artist/genre/playlist playback, speaker routing (`toda_la_casa`), pause/volume, speaker transfer (`cocina -> sala`), 2-tool parallel play + volume, missing-room clarification |
| **`todo`** (`TD01`–`TD08`) | 8 | Named lists (`compras`, `casa`, `trabajo`), due dates/priority, 2-item parallel split (`eggs` + `milk`), cross-list parallel adds, complete/delete/list |
| **`notes`** (`NT01`–`NT07`) | 7 | Create titled notes with tags, append content, search by topic or tag, parallel note + todo, missing-content clarification (`0` tools) |
| **`multiturn`** (`MT01`–`MT06`) | 6 | 2–3 turn conversations: clarification follow-ups, simulated `role: "tool"` JSON responses + natural summary (`0` tools) + implicit context carry-over (room/note/AC) |
| **`cross_domain`** (`XD01`–`XD02`) | 2 | Single-turn 3-tool parallel commands spanning Music + HA + To-Do / Notes simultaneously |
| **`restraint`** (`RS01`–`RS03`) | 3 | Greetings, casual music remarks, and venting with **zero** false tool calls |

All `.211` Vulkan runs used `llama.cpp-vulkan` @ `2ed8d09` with `kvm`/`video` GIDs (`993`/`44`) and `GGML_VK_VISIBLE_DEVICES=0`; `.210` CPU runs used `ik_llama.cpp` @ `0ca5f15` with `--parallel-tool-calls` (`-ptcall`). Both hosts were verified clean (`CLEAN_210`, `CLEAN_211`, `THP=[madvise]`, `35 GB` free on `.210` `/`) after all sweeps.

---

## 2. Unified Leaderboard (Phase 1 Recommended Profiles + Phase 2 Iterations)

Sorted by **Unified Practicality** (weighting `44/44` + `36/36 = 80/80` accuracy alongside `Composite` short-turn speed/accuracy):

| ID | Model & Runtime Stack | Local (44) | Tool F1 | Par / Rest / MT | Warm Med | Warm P95 | TTFT Med | MT Med | Decode | KV Reuse | RSS / VRAM (GTT) | Grocery (36) | Composite |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|
| **`E02 (F04)`** | **`Gemma-4-26B-A4B-UD-Q2_K_XL + MTP n=2`** (`.211` Vulkan) | **44/44 (100%)** | **1.0000** | 100% / 100% / 100% | **4.91 s** | **9.32 s** | 1,534 ms | **5.49 s** | **10.50 t/s** | 98.3% | `1.31G` / `7.97G` (`3.92G`) | **36/36 (100%)** | **92.84** |
| **`I05`** | **`Gemma-4-26B-A4B-UD-IQ3_S + MTP n=2`** (`.211` Vulkan) | **44/44 (100%)** | **1.0000** | 100% / 100% / 100% | **4.95 s** | **10.27 s** | 1,650 ms | **5.77 s** | 10.15 t/s | 98.3% | `1.29G` / `7.95G` (`4.74G`) | **36/36 (100%)** | **92.31** |
| **`I02`** | `Gemma-4-26B-A4B-UD-Q2_K_XL + MTP n=3 -ub 1024 q4_0 KV` (`.211` Vulkan) | **44/44 (100%)** | **1.0000** | 100% / 100% / 100% | 5.02 s | 10.05 s | 1,477 ms | 5.85 s | 9.81 t/s | 98.3% | `0.86G` / `7.99G` (`4.00G`) | **36/36 (100%)** | 92.29 |
| **`E01 (M07)`** | `Gemma-4-26B-A4B-UD-Q2_K_XL` (`.211` Vulkan, no MTP) | **44/44 (100%)** | **1.0000** | 100% / 100% / 100% | 5.34 s | 10.85 s | 1,552 ms | 6.08 s | 8.72 t/s | 98.3% | `1.19G` / `7.97G` (`3.15G`) | **36/36 (100%)** | 91.49 |
| **`E03 (M05)`** | `Gemma-4-26B-A4B-UD-IQ4_XS + MTP n=2` (`.211` Vulkan) | **44/44 (100%)** | **1.0000** | 100% / 100% / 100% | 5.62 s | 11.48 s | 1,622 ms | 6.16 s | 8.73 t/s | 98.3% | `1.28G` / `7.99G` (`7.00G`) | **36/36 (100%)** | 90.88 |
| **`I03`** | **`Gemma-4-26B-A4B-UD-IQ4_XS`** (`.210` `ik`, `THP=always -t 6 -tb 12 -ptcall -rtr`) | **44/44 (100%)** | **1.0000** | 100% / 100% / 100% | **6.13 s** | **14.55 s** | **894 ms** | **6.13 s** | 6.24 t/s | 98.3% | `13.36G` / `0.18G` (`0.14G`) | *(36/36 prev.)* | **89.07** |
| **`E04 (M08)`** | `Gemma-4-26B-A4B-UD-IQ4_XS` (`.210` `ik`, `-t 4 -tb 12 -ptcall -rtr`) | **44/44 (100%)** | **1.0000** | 100% / 100% / 100% | 6.53 s | 15.78 s | **816 ms** | 6.71 s | 5.76 t/s | 98.3% | `13.36G` / `0.17G` (`0.13G`) | 36/36 (100%) | 87.89 |
| **`E08 (M11)`** | **`Gemma-4-E4B-Q4_K_M + MTP n=2`** (`.211` Vulkan) | 41/44 (93.2%) | 0.9720 | 100% / 100% / 100% | **3.03 s** | **7.48 s** | **581 ms** | **3.26 s** | **12.39 t/s** | **98.7%** | **`0.44G` / `3.32G` (`2.47G`)** | 31/36 (86.1%) | **94.25** |
| **`I01`** | **`Gemma-4-E4B-UD-Q6_K_XL + MTP n=2`** (`.211` Vulkan) | **42/44 (95.5%)** | **0.9815** | 100% / 100% / 100% | **3.56 s** | **7.71 s** | **663 ms** | **3.76 s** | **11.19 t/s** | **98.7%** | `0.50G` / `4.64G` (`3.78G`) | **34/36 (94.4%)** | **94.14** |
| **`E07 (M12)`** | `Gemma-4-E4B-UD-Q6_K_XL` (`.211` Vulkan, no MTP) | 42/44 (95.5%) | 0.9815 | 100% / 100% / 100% | 5.65 s | 13.79 s | 592 ms | 5.83 s | 6.11 t/s | **98.7%** | `0.34G` / `4.54G` (`3.68G`) | 34/36 (94.4%) | 88.43 |
| **`I04`** | `Qwen4-35B-A3B-UD-IQ3_S` (`.211` Vulkan + CPU PLE lazy, `--timeout 120`) | **44/44 (100%)** | **1.0000** | 100% / 100% / 100% | 9.95 s | 21.50 s | 2,051 ms | 9.95 s | 6.97 t/s | **98.7%** | `12.11G` / `7.95G` (`9.03G`) | *(36/36 prev.)* | 80.20 |
| **`E05 (M15)`** | `Qwen4-35B-A3B-UD-IQ3_S` (`.211` Vulkan + CPU PLE lazy, `60 s` timeout) | 43/44 (97.7%) | 0.9908 | 100% / 100% / 100% | 10.18 s | 22.07 s | 1,980 ms | 9.80 s | 6.72 t/s | **98.7%** | `11.11G` / `7.96G` (`9.03G`) | 36/36 (100%) | 78.93 |
| **`E06 (F05)`** | `Qwen4-35B-A3B-APEX-I-Nano` (`.211` Vulkan + CPU PLE lazy, `60 s` timeout) | 39/44 (88.6%) | 0.9273 | 96% / 100% / 83% | 9.10 s | 19.47 s | 2,069 ms | 9.14 s | 7.76 t/s | **98.7%** | `10.93G` / `7.92G` (`3.57G`) | 36/36 (100%) | 76.17 |

*(Every profile achieved `100.0%` valid JSON tool arguments and `0` leaked `<think>` turns; multi-turn KV cache reuse reached `96.9%–98.5%` across every configuration.)*

---

## 3. Signal-Driven Iterations & Key Findings

1. **Pre-Flight Smoke Signal (`todo_agregar` single-item wording)**:
   - On the initial pre-flight smoke run (`E07`), `"Apunta en la lista de compras huevos y leche deslactosada"` produced a single combined string (`"huevos y leche deslactosada"`). Clarifying `todo_agregar`'s schema description (`"haz una llamada aparte por cada ítem"`) resolved multi-item splitting cleanly (`TD03` and `TD08` passed `100%` across all 13 runs).
2. **`UD-Q2_K_XL` and `UD-IQ3_S` vs. 4-bit on Real OpenAI Tool Calling (`Gemma-4-26B-A4B`)**:
   - Contrary to intuition, Unsloth's dynamic `UD-Q2_K_XL` (`E02`) and `UD-IQ3_S` (`I05`) lost **zero** accuracy compared to `UD-IQ4_XS` (`E03`/`E04`): all five `26B-A4B` configurations achieved **44/44 (100%)** on multi-domain OpenAI tools + multi-turn carry-over AND **36/36 (100%)** on Grocery Hub (`80/80 = 100%`).
   - Adding **`I05` (`UD-IQ3_S + MTP n=2`)** turned out nearly identical in speed to `E02` (`4.95 s` vs. `4.91 s` warm median, `10.15` vs. `10.50 tok/s`) with 3-bit MoE weights and `4.74 GB` GTT.
   - `I02` (`MTP n=3`, `-ub 1024`, `q4_0` KV) lowered MTP draft acceptance (`71.4% → 51.1%` in logged multi-tool sequences) and slowed median/P95 slightly (`4.91 s → 5.02 s`, P95 `9.32 s → 10.05 s`), confirming **`n_max=2` + `q8_0` KV** as optimal.
3. **Dense `4B` (`Gemma-4-E4B + MTP n=2`) Speed Breakthrough (`3.03–3.56 s`) vs. Over-Caution**:
   - Pairing `E4B-UD-Q6_K_XL` with `MTP n=2` (`I01`) slashed warm median **-37.0%** (`5.65 s → 3.56 s`), P95 **-44.1%** (`13.79 s → 7.71 s`), and boosted decode **+83%** (`6.11 → 11.19 tok/s`), fitting entirely inside `4.64 GB` VRAM + `3.78 GB` GTT (`0.50 GB` RAM) with `592–663 ms` TTFT!
   - Why didn't `E4B` hit `44/44`? Every miss (`MU07`, `NT02`, plus `TD02` on `Q4_K_M`) was **zero syntax/arg error** — the 4B model asked for confirmation instead of acting (`"¿Quieres agregar...?"`).
   - **Rule-2 Prompt-Calibration Ablation** (Phase 3 scratch test instructing Rule 2 to act directly when destination/title is given): lifted `E08` (`41/44 → 42/44`, **`3.05 s`**, `7.27 s` P95, `100%` restraint), nudged `I01` (`42/44 → 41/44` as `MT04 T3` hesitated, `3.21 s`), while `E02` (`26B-Q2_K_XL + MTP`) remained **44/44 (100%)** at **`4.88 s`**.
4. **Qwen4-35B-A3B Under 1,833-Token OpenAI Tool Prefixes**:
   - Mainline `llama.cpp-vulkan` cached `98.7%` of prompt tokens on warm calls (`98.5%` on multi-turn!).
   - However, on a cold start with an `1,833`-token tool schema prefix + lazy CPU PLE loading, `HA01` took **`76.15 s`**, tripping a `60 s` timeout on `E05` and `E06`. Raising timeout to `120 s` (`I04`) lifted `UD-IQ3_S` cleanly to **44/44 (100%)** — confirming `E05`'s sole miss was cold-prefill timeout, whereas `APEX-I-Nano` (`E06`, `39/44`) hallucinated a 2025 date on `TD02`, emitted a redundant light call on `HA08`, and called `nota_buscar` instead of `nota_guardar` on `NT02`/`MT03`.
   - Warm speed of `Qwen4-UD-IQ3_S` (`9.95 s` median, `21.50 s` P95, `12.11 GB` RSS + `9.03 GB` GTT) remains ~`2×` slower and ~`2.3–9×` heavier in RAM/GTT than `Gemma-4-26B + MTP` (`4.91 s`).
5. **`.210` Bare-Metal CPU (`ik_llama.cpp`) Still Rocks Half-Second TTFT (`I03`)**:
   - Upgrading `.210` `ik_llama.cpp` to `-t 6 -tb 12 -rtr -thp` with `THP=always` (`I03`) improved `UD-IQ4_XS` from `6.53 s → 6.13 s` warm median, P95 `15.78 s → 14.55 s`, **`894 ms` TTFT** (`~45%` faster prompt evaluation than `.211` Vulkan `26B`), **44/44 (100%)**, and `0.18 GB` GPU impact.

---

## 4. Final Deployment Recommendations

| Tier | Profile | Local (44) | Grocery (36) | Combined (80) | Speed (Med / P95) | Footprint | Best When |
|---|---|---:|---:|---:|---|---|---|
| **#1 Best Overall (`80/80`)** | **`E02 (F04)`** `Gemma-4-26B-A4B-UD-Q2_K_XL + MTP n=2` (`.211` Vulkan) | **44/44** | **36/36** | **80/80 (100%)** | **`4.91 s` / `9.32 s`** (`10.50 t/s`) | `1.31G` RAM, `7.97G` VRAM, `3.92G` GTT | Default unified local assistant + Grocery Hub |
| **#1B 3-Bit Safety Twin (`80/80`)** | **`I05`** `Gemma-4-26B-A4B-UD-IQ3_S + MTP n=2` (`.211` Vulkan) | **44/44** | **36/36** | **80/80 (100%)** | **`4.95 s` / `10.27 s`** (`10.15 t/s`) | `1.29G` RAM, `7.95G` VRAM, `4.74G` GTT | Same speed within `40 ms` if you prefer 3-bit MoE precision (`+0.8G` GTT) |
| **#2 Ultra-Fast Voice / Low Memory** | **`I01`** `Gemma-4-E4B-UD-Q6_K_XL + MTP n=2` (`.211` Vulkan) | **42/44** *(95.5%)* | **34/36** *(94.4%)* | **76/80 (95.0%)** | **`3.56 s` / `7.71 s`** (`663 ms` TTFT) | **`0.50G` RAM, `4.64G` VRAM, `3.78G` GTT** | Sub-`4 s` voice loop or tighter memory budget (`E08` `Q4_K_M + MTP` runs `3.03 s` / `3.32G` VRAM) |
| **#3 Zero-iGPU `.210` CPU Host** | **`I03`** `Gemma-4-26B-A4B-UD-IQ4_XS` (`.210` `ik_llama.cpp`, `-t 6 -tb 12 -ptcall -rtr`, `THP=always`) | **44/44** | **36/36** | **80/80 (100%)** | **`6.13 s` / `14.55 s`** (**`894 ms` TTFT**) | `13.36G` host RAM, `0.18G` GPU | Keep `.211` iGPU untouched for Frigate/media |

### Ready-to-Run Winner Command (`E02`: `Gemma-4-26B-A4B-UD-Q2_K_XL + MTP n=2` on `.211`)

Requires `SupplementaryGroups=kvm video` (`993`/`44`) and `GGML_VK_VISIBLE_DEVICES=0` (use `--parallel-tool-calls` / `-ptcall` if launching on `.210` `ik_llama.cpp`):

```bash
/opt/localllm/engines/llama.cpp-vulkan/build/bin/llama-server \
  -m /mnt/2tb/localllm-models/unsloth__gemma-4-26B-A4B-it-GGUF/gemma-4-26B-A4B-it-UD-Q2_K_XL.gguf \
  --spec-type draft-mtp \
  --spec-draft-model /mnt/2tb/localllm-models/unsloth__gemma-4-26B-A4B-it-GGUF/mtp-gemma-4-26B-A4B-it.gguf \
  --spec-draft-n-max 2 \
  --host 0.0.0.0 --port 18089 -t 6 -ngl 99 -c 4096 -np 1 \
  --jinja --flash-attn on --cache-type-k q8_0 --cache-type-v q8_0 \
  --reasoning-budget 0 --no-webui
```
