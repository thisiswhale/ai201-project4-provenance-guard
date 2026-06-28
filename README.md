# Provenance Guard

A meal-type classification API. Submit a text description of food and the system returns a structured label — Breakfast, Lunch, Dinner, or Snack — with a confidence score, a plain-English transparency label, and a full audit log. Creators can contest any classification through an appeals workflow.

---

## Architecture Overview

A submission takes this path from input to transparency label:

```
POST /submit
    │ text + creator_id
    ▼
[Rate Limiter] — 10/min, 100/day per IP
    │ allowed (or 429)
    ▼
[Signal 1: Keyword Analyzer] ─────────────────────────────────┐
    │ keyword_dist: {breakfast, lunch, dinner, snack} → 1.0    │
    ▼                                                           │
[Signal 2: LLM Semantic Classifier via Groq]                  │
    │ llm_dist: {breakfast, lunch, dinner, snack} → 1.0        │
    ▼                                                           │
[Confidence Scorer] ◄─────────────────────────────────────────┘
    │ combined = 0.35×keyword + 0.65×llm (per class)
    │ predicted_label = argmax(combined)
    │ confidence = combined[predicted_label]
    ▼
[Label Generator]
    │ variant: high_confidence | moderate_confidence | low_confidence
    │ label: { headline, body, action }
    ▼
[Audit Logger → audit_log.jsonl]
    ▼
JSON Response
```

Appeal path: `POST /appeal` → find record by content_id → update status to `under_review` → append appeal object → rewrite log → return confirmation. No signals rerun.

---

## Detection Signals

### Signal 1: Keyword Analyzer

**What it measures:** Presence and frequency of meal-type vocabulary in the text. Four lists of food keywords (one per meal category) are matched against the lowercased submission. Each list's hit count is divided by list size, then softmax converts the four raw scores into a probability distribution summing to 1.0.

**Why I chose it:** Fast, transparent, and fully local — no API calls. Its output is interpretable: you can read exactly which keywords fired. It provides an independent check on the LLM that doesn't share the same failure modes.

**What it misses:** No sentence-level understanding. It fires on the word "breakfast" in "I skipped breakfast," and it misses any food not in its four keyword lists (international foods, health-specific items like protein shakes). On short inputs (under 50 words), the statistical basis is thin enough that the distribution hovers near-uniform regardless of content.

### Signal 2: LLM Semantic Classifier (Groq, llama-3.3-70b-versatile)

**What it measures:** Contextual and occasion-based cues that keywords can't capture — the time of day implied, portion size, formality, food combinations, and pairings. The model is asked to return a probability distribution over four classes and a one-sentence reasoning string.

**Why I chose it:** Handles international foods, implicit context ("a post-run meal"), and social occasion cues that no keyword list can cover. It also catches negation, which Signal 1 cannot.

**What it misses:** The LLM tends toward overconfidence — it regularly returns distributions like `{breakfast: 0.9, snack: 0.05, ...}` even for ambiguous inputs, which can push combined confidence into high_confidence territory for genuinely borderline cases. It also carries Western cultural assumptions about when foods are eaten (rice as a dinner food, for example, rather than a common breakfast in many Asian cuisines).

### Why two signals instead of one

Neither signal is reliable alone. Signal 1 is precise about vocabulary but blind to context. Signal 2 understands context but can be overconfident. Together, when they disagree, the combined score drops — which is the correct behavior for genuinely ambiguous inputs. Greek yogurt with granola produces Signal 1 = breakfast (granola keyword hit), Signal 2 = snack (small, between-meal item), combined = 0.56 moderate_confidence. Neither alone would surface the ambiguity.

---

## Confidence Scoring

### Combination formula

```
combined[class] = 0.35 × keyword_dist[class] + 0.65 × llm_dist[class]
predicted_label = argmax(combined)
confidence      = combined[predicted_label]
```

Signal 2 (LLM) receives 65% weight because it captures occasion-based context that keyword matching structurally cannot. Signal 1 (keyword) receives 35% — enough to pull down a high-confidence LLM result when the vocabulary is ambiguous.

**Short text adjustment:** When the submission is under 50 words, keyword statistics are unreliable (too few sentences to measure variance meaningfully), so weights shift to 0.10 keyword / 0.90 LLM.

### Threshold mapping

| Confidence | Variant | Meaning |
|---|---|---|
| ≥ 0.70 | `high_confidence` | Both signals strongly agree |
| 0.45 – 0.69 | `moderate_confidence` | Signals lean one way but runner-up is plausible |
| < 0.45 | `low_confidence` | Signals disagree or input is too vague to classify |

### Why this scoring produces meaningful variation

A 0.84 and a 0.56 score are not accidents of rounding — they reflect a real difference in signal agreement. High confidence requires the LLM to assign ≥ ~0.77 to a class (since keyword distributions rarely exceed 0.33 on short texts, and the LLM carries 0.65 weight). Moderate confidence means the LLM was uncertain (0.60–0.70 range) or the signals pointed in different directions.

### Example submissions with different confidence scores

**High confidence — "golden pancakes drenched in maple syrup, crispy bacon strips, two sunny-side-up eggs, and a tall glass of freshly squeezed orange juice"**

```json
{
  "attribution": "breakfast",
  "confidence": 0.8409,
  "label_variant": "high_confidence",
  "keyword_score": 0.3091,
  "llm_score": 0.90,
  "runner_up": { "label": "lunch", "confidence": 0.068 }
}
```

Both signals agree strongly. Keyword hits: eggs, bacon, syrup, orange juice. LLM assigns 90% breakfast. Runner-up (lunch) at 6.8% — not a meaningful alternative.

**Lower confidence — "a cup of Greek yogurt with granola and honey"**

```json
{
  "attribution": "breakfast",
  "confidence": 0.6573,
  "label_variant": "moderate_confidence",
  "keyword_score": 0.2727,
  "llm_score": 0.70,
  "runner_up": { "label": "snack", "confidence": 0.2042 }
}
```

Signal 1 gives only a weak breakfast edge (granola keyword hit, but near-uniform distribution). Signal 2 assigns 70% breakfast but 20% snack — recognizing that yogurt with granola is commonly eaten as a snack too. Runner-up (snack) at 20.4% is meaningful, which is reflected in the moderate_confidence label showing both options to the user.

---

## Transparency Label

Three variants. Exact text at runtime:

### `high_confidence` (confidence ≥ 0.70)

> **Breakfast**
>
> This text describes a breakfast meal. Our system analyzed the food vocabulary and meal context with 84% confidence.
>
> *If this classification is incorrect, you can submit an appeal below.*

### `moderate_confidence` (confidence 0.45 – 0.69)

> **Likely Breakfast**
>
> This text most likely describes a breakfast meal (66% confidence), though it also shares characteristics with Snack (20%).
>
> *If this classification is incorrect, you can submit an appeal below.*

### `low_confidence` (confidence < 0.45)

> **Unclear**
>
> Our system could not confidently classify this meal. The top result is Lunch (38%), but the signals show mixed evidence.
>
> *If you know what type of meal this describes, you can submit an appeal with the correct label.*

The action text differs between `low_confidence` and the other two — it explicitly invites the user to provide the correct label, since the system is acknowledging it doesn't know.

---

## Rate Limiting

**Limit: 10 requests per minute, 100 requests per day — per IP address**

Applied to `POST /submit` only. `GET /log` and `POST /appeal` are not rate-limited.

**Reasoning:**

Every `/submit` call makes a synchronous Groq API request. Without rate limiting, a single caller can exhaust the API credit budget or trigger Groq's own rate limits, degrading the service for everyone.

- 10/minute: one request every 6 seconds — fast enough for a creator testing their own work, slow enough to prevent automated bulk submissions.
- 100/day: generous for manual use (100 submissions is a lot of work for one person), tight enough to prevent scripted scraping.

The per-IP approach is appropriate for a single-tenant deployment. A real multi-tenant platform would rate-limit per authenticated user, not IP.

**Rate limit test output** (12 rapid requests, limit = 10/minute):

```
200
200
200
200
200
200
200
200
200
200
429
429
```

Requests 11–12 receive 429 Too Many Requests.

---

## Audit Log

Every submission writes a structured JSON record to `audit_log.jsonl` (newline-delimited JSON). Appeals append to the record in place — the original signal scores are never modified.

Sample entry (formatted):

```json
{
  "content_id": "e7ad1120-2b0e-49b7-8298-625c97b38ec7",
  "creator_id": "alice",
  "timestamp": "2026-06-28T17:59:16.819986+00:00",
  "text": "golden pancakes drenched in maple syrup...",
  "attribution": "breakfast",
  "confidence": 0.8409,
  "keyword_score": 0.3091,
  "keyword_dist": { "breakfast": 0.3091, "lunch": 0.2303, "dinner": 0.2303, "snack": 0.2303 },
  "llm_score": 0.9,
  "llm_dist": { "breakfast": 0.9, "lunch": 0.05, "dinner": 0.0, "snack": 0.05 },
  "llm_reasoning": "The combination of pancakes, eggs, bacon, and orange juice is a typical morning meal.",
  "label_variant": "high_confidence",
  "runner_up": { "label": "lunch", "confidence": 0.068 },
  "short_text": true,
  "status": "classified",
  "appeals": []
}
```

After an appeal is filed, the same record updates to `"status": "under_review"` and `"appeals"` contains the appeal object:

```json
"appeals": [
  {
    "appeal_id": "999567d3-20a4-4874-a06c-b105020199bd",
    "timestamp": "2026-06-28T17:51:44.289685+00:00",
    "reasoning": "I wrote this myself from personal experience..."
  }
]
```

Retrieve the log: `GET /log` returns `{"entries": [...]}` with the 20 most recent records.

---

## Known Limitations

### Short descriptions with meal-agnostic vocabulary always produce overconfident results

The LLM is the dominant signal (0.90 weight on short texts, 0.65 on longer). When a short input like "a bowl of rice" or "some food" is submitted, the LLM returns an overconfident distribution despite having little information to work from — in testing, "food" alone returned `snack: 1.0`. This is not a calibration problem in the scoring formula; it's the LLM assigning near-certain probabilities based on the most common usage context of a word, not genuine evidence about what meal is being described. The combined score then produces a `high_confidence` result that is almost certainly wrong.

This is tied directly to a property of Signal 2: it cannot express "I don't have enough information" — it always sums to 1.0. A real fix would require either a five-class output (adding an "unknown/ambiguous" class the LLM can assign probability to) or a minimum-word-count rejection before any LLM call is made.

### International foods not in the keyword lists

Signal 1 returns a near-uniform distribution for foods like onigiri, shakshuka, congee, or injera — they match no keyword in any list. The keyword signal effectively abstains, leaving Signal 2 to carry the full weight. If the LLM is also uncertain (or biased toward Western meal associations), the result is either low_confidence or a culturally incorrect classification (e.g., rice classified as dinner when it's a common breakfast food in many East Asian cuisines). Expanding the keyword lists for common non-Western foods would partially address this, but the LLM bias is harder to fix without fine-tuning.

---

## Spec Reflection

### One way the spec helped

Having exact thresholds written down before any code existed — ≥0.70 for high_confidence, 0.45–0.69 for moderate, <0.45 for low — made the `label_generator` function trivial to implement. There was no ambiguity about where the boundaries fell, and verifying the function was correct was a matter of passing in a few values and checking the output. The spec also forced me to write out the exact label text for all three variants before implementation, which meant the code was transcribing a decision that had already been made rather than making decisions during implementation.

### One way implementation diverged from the spec

The planning document specified `POST /appeal/<content_id>` with `content_id` as a URL path parameter. The assignment's provided curl command used `POST /appeal` with `content_id` in the JSON body instead. I changed the endpoint signature to match the curl format, which meant removing the URL parameter and parsing `content_id` from the request body. This was the right call — matching the expected test format matters more than matching a planning document written before the test cases were known. In retrospect, the API surface section of the spec should have been verified against the assignment's test examples before implementation started.

---

## AI Usage

### Instance 1: Generating the LLM classifier function

I provided the AI tool with the Signal 2 section of planning.md (including the exact prompt template, the required JSON output format, and the four probability keys) and asked it to generate the `llm_classifier` function in `signals.py`. The tool produced a working implementation that correctly called the Groq client, parsed the JSON response, and extracted the probability values.

**What I revised:** The generated code used `json.loads` directly on the model response without handling the case where the model wraps its JSON in markdown code fences (` ```json ... ``` `). I added a code-fence stripping block before `json.loads` after observing in testing that Groq's model occasionally returns fenced JSON regardless of the prompt. I also added explicit validation that all four required keys are present in the response before returning, since the generated code silently returned whatever keys were present.

### Instance 2: Generating the confidence_scorer function

I provided the planning.md sections on confidence scoring (the combination formula, threshold table, and short-text flag) plus the architecture diagram, and asked the AI tool to implement `confidence_scorer(keyword_dist, llm_dist, word_count)` returning a dict with `predicted_label`, `confidence`, `label_variant`, `runner_up`, and `short_text`.

**What I revised:** The generated function returned `runner_up` as a string (just the label name) rather than the `{"label": str, "confidence": float}` dict that the spec required and that the label generator needed to fill in the runner-up percentage in the moderate_confidence body text. I changed the return type to match the spec. I also verified the threshold comparisons matched the spec exactly — the generated code used `confidence > 0.70` (strict greater-than) where the spec called for `confidence >= 0.70` (inclusive). One submission at exactly 0.70 would have been misclassified as moderate_confidence without that fix.

---

## Running Locally

```bash
# Install dependencies
pip install -r requirements.txt

# Set your Groq API key
echo "GROQ_API_KEY=your_key_here" > .env

# Start the server
python app.py

# Submit a meal description
curl -X POST http://localhost:5000/submit \
  -H "Content-Type: application/json" \
  -d '{"text": "scrambled eggs, crispy bacon, and orange juice", "creator_id": "user1"}'

# File an appeal
curl -X POST http://localhost:5000/appeal \
  -H "Content-Type: application/json" \
  -d '{"content_id": "<id from submit response>", "creator_reasoning": "This is actually a dinner dish in my culture."}'

# View audit log
curl http://localhost:5000/log
```

## Endpoints

| Method | Path | Description |
|---|---|---|
| `POST` | `/submit` | Submit text for meal classification. Rate limited: 10/min, 100/day. |
| `POST` | `/appeal` | Contest a classification. Body: `content_id`, `creator_reasoning`. |
| `GET` | `/log` | Return 20 most recent audit log entries. |
