# 8-Hour Deep Optimization Report: Final 4 Recommended Profiles

This report documents **104 live benchmark runs** (`93` rapid screening runs on the 10-scenario `S10` probe + `7` full **80-scenario** validation runs across the `44`-scenario Local Assistant and `36`-scenario Grocery Hub suites + `4` multi-app KV/warmup UX experiments) iterating on our Final 4 recommended profiles across `.211` (AMD Ryzen 7 5700U iGPU Vulkan/RADV) and `.210` (bare-metal Ryzen 7 5700U CPU).

Both engines were updated at Stage 0 (`llama.cpp-vulkan` `2ed8d09 → 6606b17`, `ik_llama.cpp` `0ca5f15 → d4d74c5`) and 6 additional Gemma-4 GGUF quantizations were downloaded and evaluated (`UD-IQ2_M`, `UD-IQ2_XXS`, Google official `QAT-Q4_0`, `E4B-UD-Q4_K_XL`, `E4B-UD-Q5_K_XL`, `E4B-UD-Q8_K_XL`).

---

## 1. Before vs. After Scorecard (Full 80 Scenarios: 44 Local Control + 36 Grocery Hub)

| Tier | Baseline Profile | After Optimization | Accuracy (Before → After) | Local Warm Med | Local P95 | TTFT Med | MT Med | Grocery Base / Hold Med | Memory (`RSS / VRAM / GTT`) |
|---|---|---|---|---:|---:|---:|---:|---|---|
| **Profile A (`.211` Overall #1)** | **`E02`** `26B-UD-Q2_K_XL + MTP n=2` | **`F4_01`**: `GGML_VK_DISABLE_FA_FLIP=1`, `NODES=500`, `FORCE_MMVQ=1`, `-t 4 -ub 256`, `MTP n=2 p=0.7` | **80/80 → 80/80 (100%)** | `4.91 s →` **`4.78 s`** (`-2.7%`) | `9.32 s → 10.35 s` | `1,534 → 1,620 ms` | `5.49 s → 5.71 s` | `9.33 / 9.21 s →` **`9.06 / 9.00 s`** (`-2.9%`) | `1.31G / 7.94G / 3.86G` |
| **Profile B (`.211` 3-Bit Twin)** | **`I05`** `26B-UD-IQ3_S + MTP n=2` | **`F4_02`**: Same stacked Vulkan + `MTP n=2 p=0.7` | **80/80 → 80/80 (100%)** | `4.95 s →` **`4.94 s`** | `10.27 s →` **`10.01 s`** (`-2.5%`) | `1,650 → 1,654 ms` | `5.77 s → 6.30 s` | `9.64 / 9.66 s →` **`9.51 / 9.63 s`** | `1.23G / 7.98G / 4.60G` (`-0.14G` GTT) |
| **Profile C (`.211` Fast / Low-VRAM)** | **`I01`** `E4B-UD-Q6_K_XL + MTP n=2` | **`F4_03`**: `GGML_VK_DISABLE_FA_FLIP=1`, `NODES=500`, `-t 4 -ub 256`, `MTP n=4 p=0.7` | **76/80 → `77/80 (96.3%)`** (`35/36` GH!) | `3.56 s →` **`3.55 s`** (`11.41 t/s`) | `7.71 s → 8.25 s` | `663 → 695 ms` | `3.76 s →` **`3.63 s`** (`-3.5%`) | `6.77 / 7.10 s → 7.72 / 8.23 s` | `0.52G / 4.57G / 3.75G` |
| **Profile D1 (`.210` CPU `80/80`)** | **`I03`** `26B-UD-IQ4_XS` (`ik_llama`, `THP=always`) | **`F4_07`**: **`26B-UD-IQ2_M`** (`ik -t 6 -tb 12 -rtr -thp`) | **80/80 → 80/80 (100%)** | `6.13 s →` **`5.86 s`** (`-4.4%`) | `14.55 s →` **`12.93 s`** (`-11.2%`) | `894 → 1,128 ms` | `6.13 s → 6.24 s` | **New on `.210`**: `11.31 / 10.49 s` | **`13.36G → 10.35G` RAM** (**`-22.5%`**), `0.20G` GPU |
| **Profile D2 (`.210` CPU QAT)** | **`I03`** `26B-UD-IQ4_XS` | **`F4_05`**: **`Google 26B QAT Q4_0`** (`ik -t 6 -tb 12 -rtr -thp`) | `80/80 →` **`78/80`** (`36/36` GH, `42/44` LA\*) | `6.13 s →` **`4.90 s`** (`-20.1%`!) | `14.55 s →` **`10.87 s`** (`-25.3%`!) | `894 →` **`858 ms`** (`1.9× < .211`) | `6.13 s →` **`5.10 s`** (`-16.8%`!) | **Fastest 26B GH**: **`8.71 / 9.83 s`** | `14.47G` RAM, `0.20G` GPU |

\* `F4_05` (`Google 26B QAT Q4_0`) scored `36/36 (100%)` on Grocery Hub and `42/44` on Local Assistant — its only 2 misses (`MU08`, `MT02 T1`) were guessing a default room instead of asking when the user omitted the music room. `F4_04` (`E4B-UD-Q4_K_XL + MTP n=2`, `3.33 s` local med / `658 ms` TTFT) dropped to `72/80` (`31/36` GH), confirming `E4B-UD-Q6_K_XL` (`F4_03`, **`77/80`**) as the clear 4B quality+speed winner.

---

## 2. Systematic Ablation Findings (`S10` Micro-Probe: 93 Screening Runs)

### Stage 1: Isolated `.211` Vulkan / RADV / MTP / Memory Probing (`40` runs on `E02` `26B-Q2_K_XL`)

vs. Stage 1 baseline `S1_00_base` (`6606b17`, `10/10`, `5.589 s` med, `10.906 s` P95, `1,705.9 ms` TTFT, `10.30 t/s`):

| Category | Setting Tested | S10 | Med (s) | P95 (s) | TTFT (ms) | Decode (`t/s`) | Verdict |
|---|---|---:|---:|---:|---:|---:|---|
| **Baseline** | `E02` (`-t 6 -ngl 99 -c 4096 -ub 512 -fa on -ctk/v q8_0 MTP n=2`) | 10/10 | `5.589` | `10.906` | `1,705.9` | `10.30` | Reference |
| **Vulkan Env** | **`GGML_VK_DISABLE_FA_FLIP=1`** | 10/10 | **`5.156`** (`-7.7%`) | `10.828` | `1,671.8` | `10.43` | **Strong Winner** (`FORCE_FA_FLIP` hurt: `5.756 s`) |
| **Vulkan Env** | **`GGML_VK_MAX_NODES_PER_SUBMIT=500`** | 10/10 | **`5.374`** (`-3.8%`) | `10.527` | `1,574.4` | `10.43` | **Winner** (`25` nodes also slightly faster at `5.433 s`) |
| **Vulkan Env** | **`GGML_VK_FORCE_MMVQ=1`** | 10/10 | **`5.434`** (`-2.8%`) | `11.337` | `1,666.0` | `10.39` | **Winner** (`DISABLE_MMVQ` regressed to `5.653 s`) |
| **Vulkan Env** | `GGML_VK_DISABLE_STREAM_K=1` / `RADV_PERFTEST=nogttspill` | 10/10 | `5.511` / `5.549` | `10.335` / `11.045` | `1,598` / `1,632` | `10.52` / `10.53` | Slight positive / neutral |
| **Batch / Threads** | **`-ub 256`** | 10/10 | **`5.185`** (`-7.2%`) | `10.803` | `1,659.0` | `10.60` | **Strong Winner** (`-ub 128`: `5.705 s`, `-ub 1024`: `5.920 s`) |
| **Threads / STAPM** | **`-t 4`** | 10/10 | **`5.259`** (`-5.9%`) | `10.562` | **`1,459.9`** | **`11.12`** | **Strong Winner** (less CPU contention with RADV on shared APU) |
| **KV Precision** | `-ctk f16 -ctv f16 -c 3072` | 10/10 | `5.459` | `10.629` | `1,806.6` | **`10.99`** | Fastest MT followup (`6.965 s`), `+0.75G` RSS (`q8_0` KV lighter) |
| **MTP Scaling** | `n_max=2` (`88.6%` acc) vs `n=3..8` (`p-min 0.0..0.85`) | 10/10 | **`5.589`** vs `5.94..7.10` | `10.91` vs `11.1..13.1` | — | `10.30` vs `7.94..9.95` | `n_max=2` crushed `3..8` on `26B`; `--spec-draft-ngl 0` hurt (`6.70 s`) |
| **MoE Offload Split** | `-ncmoe 4` / `-ncmoe 8` / `-cmoe --moe-cache-mib 4096` | 10/10 | `6.005` / `6.375` / `6.975` | `12.2..13.7` | `1,744..1,926` | `8.49..8.78` | Hurt decisively vs `-ngl 99`; `--swa-full` failed (`S1_28`), `-fa off` requires `f16` KV |

### Stage 2 & 3B: Stacking & New Quants (`32` runs on `.211` Vulkan)

- **Profile A Stacking (`S2_A02` / `S3B_A_mmvq_p70`)**: Combining `DISABLE_FA_FLIP=1 + MAX_NODES=500 + FORCE_MMVQ=1 + -t 4 -ub 256 + MTP n=2 --spec-draft-p-min 0.7` cut `S10` median from `5.589 s →` **`5.157 s`** (`-7.7%`, `91.8%` MTP acceptance, `10.67 t/s`), and held **`4.775 s`** (`80/80`) on Full-80 (`F4_01`).
- **Extreme 2-Bit & QAT `26B` Quants on Vulkan**: `UD-IQ2_M` (`5.834 s`), `UD-IQ2_XXS` (`5.876 s`), and `QAT-Q4_0` (`6.202 s`, `7.59G` GTT) all trailed `UD-Q2_K_XL` (`5.157 s`) and `UD-IQ3_S` (`5.652 s`) on Vulkan.
- **`-fa off + f16 KV` on Vulkan**: Properly paired with `-ctk f16 -ctv f16`, disabling Flash Attention severely hurt both `26B` (`7.127 s`) and `E4B` (`7/10` S10). Always keep `--flash-attn on`.
- **`E4B` Optimization & Quantization (`S2_C*`, `S3B_C*`)**: Unlike `26B`, dense `4B` (`E4B`) accelerated further with **`--spec-draft-n-max 4 --spec-draft-p-min 0.7`**: `E4B-Q6_K_XL` improved from `4.392 s →` **`4.088 s`** (`S10`, `85.3%` MTP, `11.75 t/s`), and `E4B-Q4_K_M + stack_mmvq + MTP n=4 p=0.7` hit **`3.194 s`** (`S10`, `11.96 t/s`, `88.3%` MTP). Between new `E4B` quants on Full-80, `UD-Q6_K_XL` (`F4_03`, `77/80`) strongly beat `UD-Q4_K_XL` (`F4_04`, `72/80`).

### Stage 3 & 3B: `.210` Bare-Metal CPU Optimization (`ik_llama.cpp d4d74c5` & Mainline `8b8de44`)

vs. Stage 3 baseline `S3_00_base` (`UD-IQ4_XS`, `-t 6 -tb 12 -ptcall -rtr -thp`, `7.108 s` med, `16.16 s` P95, `974 ms` TTFT, `6.04 t/s`):

- **`Google Gemma-4-26B-A4B-it QAT Q4_0` (`S3_16` / `F4_05`)**: Leveraging `ik_llama.cpp`'s native AVX2 row-interleaved `-rtr` `Q4_0` kernels slashed warm median by **`-35.1%`** on `S10` (**`4.614 s`**, `705 ms` TTFT, `9.23 t/s`) and ran **`4.897 s`** (`858 ms` TTFT, **`8.71 s` Grocery Hub base**) on Full-80 (`78/80`).
- **`26B-UD-IQ2_M` (`S3_19` / `F4_07`)**: Hit **`4.890 s`** on `S10` and **`80/80 (100%)`** on Full-80 (`5.859 s` med, `12.93 s` P95, **`10.35 GB` RAM** — saving `3.0 GB` RAM vs `UD-IQ4_XS`).
- **Flag Levers on `UD-IQ4_XS` (`10/10`)**: `-amb 128` (`6.535 s`, `-8.1%`), `-ser 4,0.05` (`6.529 s`, `-8.1%`), `-mqkv -muge` (`6.783 s`, `-4.6%`), `--spec-type suffix:n_max=8,n_min=2` (`P95 16.16 → 13.64 s`, `-15.6%`). Caution: stacking `-amb 128 -mqkv -muge` or `-ser 5,0.05` onto `QAT Q4_0` regressed (`4.614 s → 5.00–5.28 s`), showing `QAT Q4_0` prefers clean `-t 6 -tb 12 -rtr -thp`.
- **Two Crucial Negative Results**:
  1. **`--swa-compress` on `ik_llama.cpp`**: Broke prefix KV cache reuse (`35,985 ms` TTFT, **`41.19 s`** median). Never enable.
  2. **Mainline `llama.cpp` CPU + MTP (`S3_20`)**: `8.096 s` med (`57.9 s` cold) vs `ik_llama.cpp` `-rtr` `Q2_K_XL` `5.367 s`.

---

## 3. Stage 4B: Real-World UX Experiments (Warmup Ping + Multi-App Switching)

Alternating between **Grocery Hub** (`~60`–`550` tok JSON tasks) and **Local Assistant** (`~1,520`-tok OpenAI `tools` prompt) exposes a huge UX cliff if only 1 slot is active without RAM prompt caching:

| Experiment (`26B-UD-Q2_K_XL` on `.211`) | Startup Warmup | Turn-1 (`HA01`) After Warmup | `LA → GH` Call | `GH → LA` Switch #1 | `LA → GH` Switch #2 | `GH → LA` Switch #2 | Switch KV Reuse |
|---|---:|---:|---:|---:|---:|---:|---:|
| **`-np 1 --cache-ram 0`** (No slot/RAM cache) | `30.84 s` | `4.84 s` | `12.98 s` | **`34.25 s`** *(evicted!)* | `10.41 s` | **`32.66 s`** *(evicted!)* | **0.0%** |
| **`-np 1 --cache-ram 4096`** | `30.43 s` | `4.83 s` | `12.73 s` | **`4.29 s`** (`1.75 s` TTFT) | `9.71 s` | **`5.05 s`** (`2.09 s` TTFT) | **98.6–98.9%** |
| **`-np 2 -c 6144`** (Dual concurrent slots) | `32.17 s` | **`4.79 s`** | `13.04 s` | **`4.04 s`** (**`1.41 s`** TTFT) | `9.81 s` | **`3.91 s`** (**`1.52 s`** TTFT) | **98.8–99.0%** |
| **`E4B-UD-Q4_K_XL -np 2 -c 6144`** | `14.14 s` | **`3.67 s`** | `5.17 s` | **`2.83 s`** (**`723 ms`** TTFT) | `5.81 s` | **`2.81 s`** (**`724 ms`** TTFT) | **99.0–99.2%** |

**Takeaways**:
1. Sending one `max_tokens=1` warmup request containing the Local Assistant system prompt + `tools` right after boot eliminates the `~31 s` Turn-1 wait (`4.79 s` for user's first command on `26B`, `3.67 s` on `E4B`).
2. Never disable `--cache-ram`; better yet, running **`-np 2 -c 6144`** keeps both apps hot in GPU KV cache simultaneously (**`3.9–4.0 s`** switch latency = **`8.5×` faster** than `--cache-ram 0`).

---

## 4. Upgraded Ready-to-Deploy Commands

### #1 Overall (`80/80 = 100%`, Best Unified Quality + Multi-App Speed): Profile A (`F4_01` on `.211`)

Requires `SupplementaryGroups=kvm video` (`993`/`44`):

```bash
GGML_VK_VISIBLE_DEVICES=0 \
GGML_VK_DISABLE_FA_FLIP=1 \
GGML_VK_MAX_NODES_PER_SUBMIT=500 \
GGML_VK_FORCE_MMVQ=1 \
/opt/localllm/engines/llama.cpp-vulkan/build/bin/llama-server \
  -m /mnt/2tb/localllm-models/unsloth__gemma-4-26B-A4B-it-GGUF/gemma-4-26B-A4B-it-UD-Q2_K_XL.gguf \
  --spec-type draft-mtp \
  --spec-draft-model /mnt/2tb/localllm-models/unsloth__gemma-4-26B-A4B-it-GGUF/mtp-gemma-4-26B-A4B-it.gguf \
  --spec-draft-n-max 2 --spec-draft-p-min 0.7 \
  --host 0.0.0.0 --port 18089 -t 4 -ub 256 -ngl 99 -c 6144 -np 2 \
  --jinja --flash-attn on -ctk q8_0 -ctv q8_0 --reasoning-budget 0 --no-webui
```

### #2 Ultra-Fast Voice / Low-Memory (`77/80 = 96.3%`): Profile C (`F4_03` on `.211`)

```bash
GGML_VK_VISIBLE_DEVICES=0 \
GGML_VK_DISABLE_FA_FLIP=1 \
GGML_VK_MAX_NODES_PER_SUBMIT=500 \
/opt/localllm/engines/llama.cpp-vulkan/build/bin/llama-server \
  -m /mnt/2tb/localllm-models/unsloth__gemma-4-E4B-it-GGUF/gemma-4-E4B-it-UD-Q6_K_XL.gguf \
  --spec-type draft-mtp \
  --spec-draft-model /mnt/2tb/localllm-models/unsloth__gemma-4-E4B-it-GGUF/mtp-gemma-4-E4B-it.gguf \
  --spec-draft-n-max 4 --spec-draft-p-min 0.7 \
  --host 0.0.0.0 --port 18089 -t 4 -ub 256 -ngl 99 -c 6144 -np 2 \
  --jinja --flash-attn on -ctk q8_0 -ctv q8_0 --reasoning-budget 0 --no-webui
```

### #3 Zero-iGPU `.210` CPU Host (`80/80 = 100%` `F4_07` `UD-IQ2_M`, or `F4_05` `QAT Q4_0` at `4.90 s` / `78/80`)

Set `THP=always` on `.210` when running:

```bash
/opt/localllm/engines/ik_llama.cpp/build/bin/llama-server \
  -m /mnt/pve/dostb/localllm-models/unsloth__gemma-4-26B-A4B-it-GGUF/gemma-4-26B-A4B-it-UD-IQ2_M.gguf \
  --host 0.0.0.0 --port 18089 -t 6 -tb 12 -ngl 0 -c 6144 -np 2 \
  --jinja --parallel-tool-calls --flash-attn on -ctk q8_0 -ctv q8_0 \
  --reasoning-budget 0 -rtr -thp
```
*(Swap `-m` to `google__gemma-4-26B-A4B-it-qat-q4_0-gguf/gemma-4-26B_q4_0-it.gguf` for **`F4_05`**: `4.90 s` local median, `858 ms` TTFT, `8.71 s` Grocery Hub `36/36`, `14.47 GB` RAM, `78/80` overall.)*
