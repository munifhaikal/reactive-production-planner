# Model Cost Estimate (S5, D7)

The LLM costs well under RM 1 per 25-day scenario and about RM 0.60 a month at a busy factory's message volume. Hosting the app (about RM 45 to 70 a month) costs far more than the model.

## 1. Model and prices

| Model | Input (USD / 1M tokens) | Cached input | Output | Source, checked 9 Dec 2026 |
| --- | ---: | ---: | ---: | --- |
| `gpt-6-luna` (used for all live results) | $0.10 | $0.01 | $0.50 | [OpenAI model page](https://developers.openai.com/docs/models/gpt-6-luna) |
| `gemini-3.5-flash-lite` (supported, not measured end to end) | $0.30 | $0.03 | $2.50 (includes thinking tokens) | [Google DeepMind Flash-Lite page](https://deepmind.google/models/gemini/flash-lite/) for input and output; cached price from [eesel.ai](https://eesel.ai/blog/gemini-3-5-flash-lite-pricing) |

- Exchange rate: 1 USD = RM 4.45. This is an assumption; check the day's rate before submitting.
- OpenAI also lists a cache-write price ($0.125 / 1M). It is ignored here because the cacheable prefix is about 1,500 tokens.

## 2. Measured tokens (live `gpt-6-luna`, from API `usage`)

From `eval/results/20261209T065636Z_planner-live_*.json` and `20261209T070127Z_planner-live_*.json`. Each message is one LLM call. Explanations use code templates and cost 0 tokens.

| Scenario | Calls per 25 days | Input tokens | Output tokens (run 1 / run 2) |
| --- | ---: | ---: | ---: |
| practice1 | 14 | 42,166 | 3,259 / 3,479 |
| practice2 | 19 | 56,954 | 4,387 / 4,267 |
| custom_cancel_conflict | 17 | 51,090 | 3,698 / 4,060 |
| custom_malay_hostile | 24 | 72,025 | 5,259 / 5,243 |
| custom_burst_ecn | 17 | 51,222 | 4,049 / 3,967 |
| **Average** | **18.2** | **54,691** | **4,167** |

- Per call: about 3,005 input tokens (system prompt, JSON schema, master-data context and the message) and 229 output tokens.
- Prompt caching varied between runs: 47% to 100% of input tokens were billed as cached. The estimates below give both ends.
- Retries: 0 in 182 live calls. One call's facts were rejected by the evidence check and rescued by the keyword rules; it cost no extra tokens.

## 3. Cost

```latex
\text{cost per call} = \text{uncached input} \times P_{in} + \text{cached input} \times P_{cached} + \text{output} \times P_{out}
```

| Unit | gpt-6-luna, no caching | gpt-6-luna, fully cached | gemini-3.5-flash-lite, no caching (estimate) |
| --- | ---: | ---: | ---: |
| One message | $0.00042 (RM 0.0018) | $0.00014 (RM 0.0006) | $0.0015 (RM 0.0066) |
| One working day at practice volume (0.73 messages average) | $0.00030 (RM 0.0014) | $0.00010 (RM 0.0005) | $0.00108 (RM 0.0048) |
| One 25-day scenario (18.2 messages) | $0.0076 (RM 0.034) | $0.0026 (RM 0.012) | $0.027 (RM 0.12) |
| One month, practice volume (about 16 messages) | $0.0067 (RM 0.030) | $0.0023 (RM 0.010) | $0.024 (RM 0.11) |
| One month, busy factory (15 messages a day x 22 days = 330) | $0.14 (RM 0.61) | $0.047 (RM 0.21) | $0.49 (RM 2.16) |

- The Gemini column reuses the OpenAI token counts. Gemini tokenises differently and bills thinking tokens as output, so treat it as an estimate.
- More planners do not add LLM cost. Each message is extracted once and cached by `(text_hash, prompt_version, model)`; every browser reads the same saved draft.

## 4. Hosting
The app (FastAPI, SQLite, Jinja2) runs on one small VM with 2 vCPU and 2 GB RAM, about USD 10 to 15 a month (RM 45 to 67). That is roughly 100 times the busy-month LLM cost.
