# Provenance Guard

A meal-type classification API. Submit a text description of food and the system returns a structured label — Breakfast, Lunch, Dinner, or Snack — with a confidence score, a plain-English transparency label, and a full audit log. Creators can contest any classification through an appeals workflow, request a "Verified Human Authorship" certificate, and view aggregate detection analytics.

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
[Signal 1: Keyword Analyzer] ─────────────────────────────────────────────┐
    │ keyword_dist: {breakfast, lunch, dinner, snack} → 1.0                │
    ▼                                                                       │
[Signal 2: LLM Semantic Classifier via Groq]                              │
    │ llm_dist: {breakfast, lunch, dinner, snack} → 1.0                    │
    ▼                                                                       │
[Signal 3: Temporal Language Detector]                                    │
    │ temporal_dist: {breakfast, lunch, dinner, snack} → 1.0               │
    │ temporal_active: bool (fires when ≥2 time-of-day cues match)         │
    ▼                                                                       │
[Ensemble Scorer] ◄───────────────────────────────────────────────────────┘
    │ weights shift based on text length and temporal activation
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

Certificate path: `POST /verify/<content_id>` → creator submits evidence → status=pending. `POST /verify/<content_id>/decision` → reviewer grants or denies → badge populated on grant. `GET /certificate/<content_id>` → retrieve current certificate state.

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

### Signal 3: Temporal Language Detector

**What it measures:** Time-of-day language in the text — phrases like "first thing in the morning," "lunch break," "tonight," or "late-night." Four lists of temporal cues (one per meal class) are matched against the lowercased text. Hits per class are softmax-normalized into a probability distribution. The signal is considered *active* when the maximum value in the distribution meets or exceeds 0.27, which corresponds to approximately two cue hits in a single class.

**Why I chose it:** Explicit time language is strong evidence for meal type that neither keywords nor the LLM reliably isolate. "Steak and wine for dinner tonight" and "steak and wine" should produce different scores — the temporal signal captures the distinction the other two signals would miss or blend together.

**What it misses:** Near-uniform output when no temporal cues match. In those cases the signal contributes near-zero information, so its weight is redistributed to the other two signals rather than injecting noise into the combined distribution.

### Why three signals, and how they interact

The ensemble is designed so no single signal dominates unconditionally. Signal 1 is local and transparent but vocabulary-limited. Signal 2 understands context but is overconfident. Signal 3 captures time cues that neither 1 nor 2 reliably handles. When all three agree, confidence is high. When they split — e.g., Signal 1 says breakfast, Signal 2 says snack, Signal 3 abstains — the combined distribution flattens and confidence drops, which is the correct behavior for genuinely ambiguous inputs.

---

## Ensemble Detection

The three signals are combined using conditional soft voting. Weights shift based on two properties of each submission:

| Condition | keyword weight | LLM weight | temporal weight |
|---|---|---|---|
| Temporal active (≥2 cue hits) | 0.20 | 0.55 | 0.25 |
| Short text (<50 words), no temporal | 0.10 | 0.90 | 0.00 |
| Normal text, no temporal | 0.25 | 0.75 | 0.00 |

**Why conditional weights:** When temporal is inactive it outputs a near-uniform distribution (0.25 ± noise per class), which would inject random signal if given weight. Its weight is fully redistributed to the LLM. When temporal fires, the LLM's weight drops from 0.75/0.90 to 0.55 — temporal provides a meaningful third vote and the LLM no longer dominates alone. The short-text rule pushes weight to the LLM because keyword statistics are unreliable when there are too few words to measure variance.

**Combination:**

```
combined[class] = kw_w × keyword_dist[class]
                + llm_w × llm_dist[class]
                + temp_w × temporal_dist[class]
predicted_label = argmax(combined)
confidence      = combined[predicted_label]
```

**Effect on confidence:** Temporal activation slightly lowers confidence relative to the 2-signal path. This is intentional — the temporal signal introduces a third vote that rarely matches the other two perfectly, flattening the combined distribution. "I grabbed this first thing in the morning — a bowl of yogurt and some granola" scores 0.62 (moderate_confidence) with temporal active, versus ~0.84 (high_confidence) without. The lower score is more honest: yogurt and granola can be either a breakfast or a snack, and the morning cue shifts the distribution but doesn't resolve the ambiguity.

The `/submit` response exposes all three signal distributions plus whether temporal was active:

```json
"signals": {
  "keyword":        { "breakfast": 0.27, "lunch": 0.24, "dinner": 0.24, "snack": 0.24 },
  "llm_classifier": { "breakfast": 0.90, "lunch": 0.05, "dinner": 0.00, "snack": 0.05 },
  "temporal":       { "breakfast": 0.29, "lunch": 0.24, "dinner": 0.24, "snack": 0.24, "active": true }
}
```

---

## Confidence Scoring

### Combination formula

See Ensemble Detection above for the full conditional weighting logic.

**Short text rule:** Under 50 words, keyword statistics are unreliable, so weights shift to 0.10 keyword / 0.90 LLM (or 0.20 / 0.55 / 0.25 if temporal fires).

### Threshold mapping

| Confidence | Variant | Meaning |
|---|---|---|
| ≥ 0.70 | `high_confidence` | Signals strongly agree |
| 0.45 – 0.69 | `moderate_confidence` | Signals lean one way but runner-up is plausible |
| < 0.45 | `low_confidence` | Signals disagree or input is too vague to classify |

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

Both signals agree strongly. Keyword hits: eggs, bacon, syrup, orange juice. LLM assigns 90% breakfast. No temporal cues — weights 0.10/0.90. Runner-up (lunch) at 6.8% not meaningful.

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

Applied to `POST /submit` only. `GET /log`, `POST /appeal`, and analytics/certificate endpoints are not rate-limited.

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

Every submission writes a structured JSON record to `audit_log.jsonl` (newline-delimited JSON). Appeals and certificate decisions append to the record in place — the original signal scores are never modified.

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
  "temporal_score": 0.25,
  "temporal_dist": { "breakfast": 0.25, "lunch": 0.25, "dinner": 0.25, "snack": 0.25 },
  "temporal_active": false,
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

## Analytics Dashboard

`GET /analytics` computes detection statistics on-demand from the full audit log. No separate storage — every call reads the current log state.

**Example response:**

```json
{
  "detection_patterns": {
    "breakfast": 8,
    "lunch": 0,
    "dinner": 2,
    "snack": 13,
    "total": 23
  },
  "appeal_rate": {
    "total_submissions": 23,
    "under_review": 1,
    "decided": 22,
    "appeal_rate_pct": 4.3
  },
  "signal_agreement": {
    "agree": 10,
    "disagree": 13,
    "agreement_rate_pct": 43.5,
    "by_variant": {
      "high_confidence":    { "agree": 6,  "disagree": 11 },
      "moderate_confidence": { "agree": 4, "disagree": 2  },
      "low_confidence":     { "agree": 0,  "disagree": 0  }
    }
  },
  "computed_from": 23
}
```

**Three metrics:**

- **Detection patterns** — count of submissions by attributed meal type. Shows which categories the system classifies most and least often. Useful for spotting keyword-list imbalances (a list heavily skewed to one class will inflate that class's count even on ambiguous inputs).

- **Appeal rate** — what fraction of classified submissions were contested. Low appeal rate can mean either the classifications are correct or creators aren't bothering to appeal. High appeal rate in a specific meal type (visible if you filter detection_patterns against under_review entries) often signals a signal bias or keyword-list gap.

- **Signal agreement rate** — whether the keyword analyzer and LLM classifier agreed on the top label, broken down by confidence variant. When high_confidence entries show low agreement, it means the LLM is dominating the combined score regardless of what Signal 1 says — a sign the keyword weight may be too low or the keyword lists too sparse for the submitted content.

---

## Provenance Certificate

Creators can request a "Verified Human Authorship" credential for any submission. The certificate goes through a three-state lifecycle: `pending` → `granted` or `denied`.

### Workflow

1. **Creator requests verification** — `POST /verify/<content_id>` with `creator_id` (must match the original submitter) and `evidence` (minimum 10 characters). Returns a `certificate_id` and status `pending`. A creator can only hold one active certificate per submission.

2. **Reviewer decides** — `POST /verify/<content_id>/decision` with `reviewer_id`, `decision` (`granted` or `denied`), and optional `notes`. On grant, the certificate's `display_badge` is set to `"Verified Human Authorship"` and `granted_at`/`granted_by` are recorded. On deny, those fields remain null.

3. **Public lookup** — `GET /certificate/<content_id>` returns the full certificate object.

### Certificate schema (stored in the audit log entry)

```json
{
  "certificate_id": "fe8a80ad-b965-47cf-bde2-97c2bd2a505c",
  "status":         "granted",
  "requested_at":   "2026-06-28T18:54:50.807670+00:00",
  "evidence":       "I personally wrote this description of my own breakfast this morning.",
  "granted_at":     "2026-06-28T18:54:54.127455+00:00",
  "granted_by":     "reviewer_01",
  "reviewer_notes": "Evidence is consistent with genuine human authorship.",
  "display_badge":  "Verified Human Authorship"
}
```

### Design decisions

Certificate state lives inside the existing audit log entry rather than a separate store. This keeps the audit record complete — a single log entry holds the submission text, signal scores, appeal history, and certificate status with no join required. The `display_badge` field is `null` until explicitly granted, so downstream consumers can gate on `certificate.display_badge != null` without knowing the internal state machine.

Authorization is minimal by design: the system checks that `creator_id` matches the original submitter, but reviewer identity is not authenticated — any caller can POST to `/decision`. A production deployment would add session tokens or API keys at both endpoints.

---

## Known Limitations

### Short descriptions with meal-agnostic vocabulary always produce overconfident results

The LLM is the dominant signal (0.90 weight on short texts without temporal, 0.55 with temporal). When a short input like "a bowl of rice" or "some food" is submitted, the LLM returns an overconfident distribution despite having little information to work from — in testing, "food" alone returned `snack: 1.0`. This is not a calibration problem in the scoring formula; it's the LLM assigning near-certain probabilities based on the most common usage context of a word, not genuine evidence about what meal is being described. The combined score then produces a `high_confidence` result that is almost certainly wrong.

This is tied directly to a property of Signal 2: it cannot express "I don't have enough information" — it always sums to 1.0. A real fix would require either a five-class output (adding an "unknown/ambiguous" class the LLM can assign probability to) or a minimum-word-count rejection before any LLM call is made.

### International foods not in the keyword lists

Signal 1 returns a near-uniform distribution for foods like onigiri, shakshuka, congee, or injera — they match no keyword in any list. The keyword signal effectively abstains, leaving Signal 2 to carry the full weight. If the LLM is also uncertain (or biased toward Western meal associations), the result is either low_confidence or a culturally incorrect classification (e.g., rice classified as dinner when it's a common breakfast food in many East Asian cuisines). Expanding the keyword lists for common non-Western foods would partially address this, but the LLM bias is harder to fix without fine-tuning.

### Temporal signal is sparse

The temporal cue lists cover common English phrases for each meal period, but many natural expressions are absent — "post-gym," "before the game," "after dropping the kids off." A submission that relies entirely on unlisted temporal language will have an inactive temporal signal, even if the time context is clear to a human reader. Expanding the cue lists or using a secondary LLM pass specifically for temporal extraction would improve coverage.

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

### Instance 3: Generating the ensemble scorer and temporal signal

I provided the planning.md Ensemble Detection and Temporal Signal sections and asked the AI tool to implement `temporal_analyzer(text)` in `signals.py` and extend `confidence_scorer` to accept a fourth `temporal_dist` argument with conditional weight logic.

**What I revised:** The initial `TEMPORAL_ACTIVE_THRESHOLD` was set to 0.35 based on intuition. Testing showed it never fired — softmax of two cue hits in one class against four classes produces a maximum of approximately 0.289, which never met 0.35. I derived the math manually and lowered the threshold to 0.27, which activates correctly at ≥2 cue hits. The threshold value is now documented in `signals.py` with the reason for that specific number.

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

# Request a provenance certificate
curl -X POST http://localhost:5000/verify/<content_id> \
  -H "Content-Type: application/json" \
  -d '{"creator_id": "user1", "evidence": "I wrote this description myself based on my own meal."}'

# Grant a certificate (reviewer action)
curl -X POST http://localhost:5000/verify/<content_id>/decision \
  -H "Content-Type: application/json" \
  -d '{"reviewer_id": "reviewer_01", "decision": "granted", "notes": "Evidence checks out."}'

# Retrieve a certificate
curl http://localhost:5000/certificate/<content_id>

# View detection analytics
curl http://localhost:5000/analytics

# View audit log
curl http://localhost:5000/log
```

## Endpoints

| Method | Path | Description |
|---|---|---|
| `POST` | `/submit` | Submit text for meal classification. Rate limited: 10/min, 100/day. |
| `POST` | `/appeal` | Contest a classification. Body: `content_id`, `creator_reasoning`. |
| `GET` | `/analytics` | Detection patterns, appeal rate, and signal agreement stats. |
| `POST` | `/verify/<content_id>` | Request a "Verified Human Authorship" certificate. Body: `creator_id`, `evidence`. |
| `POST` | `/verify/<content_id>/decision` | Grant or deny a pending certificate. Body: `reviewer_id`, `decision`, `notes`. |
| `GET` | `/certificate/<content_id>` | Retrieve certificate state for a submission. |
| `GET` | `/log` | Return 20 most recent audit log entries. |
