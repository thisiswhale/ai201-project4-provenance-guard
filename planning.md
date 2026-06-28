# Provenance Guard — Planning Document

## What This System Does

A content submission API that accepts a text description of a meal and classifies it as one of four labels: **Breakfast**, **Lunch**, **Dinner**, or **Snack**. The system uses two independent signals to produce a confidence score and a plain-English transparency label. Creators can appeal a misclassification.

Example: submit "golden pancakes drenched in maple syrup, a side of crispy bacon, and a glass of fresh orange juice" → returns `Breakfast`, confidence 0.91, label "This text describes a breakfast meal."

---

## Architecture

### Submission Flow

```
POST /submit
    │ raw text + author_id
    ▼
[Rate Limiter]
    │ allowed (or 429)
    ▼
[Signal 1: Keyword Analyzer]──────────────────────────────┐
    │ keyword_distribution: {breakfast, lunch, dinner,     │
    │                        snack} summing to 1.0         │
    ▼                                                       │
[Signal 2: LLM Semantic Classifier via Groq]              │
    │ llm_distribution: {breakfast, lunch, dinner,         │
    │                    snack} summing to 1.0             │
    ▼                                                       │
[Confidence Scorer]◄──────────────────────────────────────┘
    │ combined = 0.35*keyword + 0.65*llm (per class)
    │ predicted_label = argmax(combined)
    │ confidence = combined[predicted_label]
    ▼
[Label Generator]
    │ label_variant: high_confidence | moderate_confidence | low_confidence
    │ transparency_label: { headline, body, action }
    ▼
[Audit Logger]
    │ writes record to audit_log.json
    ▼
JSON Response → caller
```

### Appeal Flow

```
POST /appeal/<content_id>
    │ creator_id + reasoning + claimed_label
    ▼
[Validate content_id + claimed_label]
    │ original record
    ▼
[Update status → "under_review"]
[Append appeal to record]
    │ updated record
    ▼
[Audit Logger — write to audit_log.json]
    ▼
JSON Response → caller
```

### Narrative

On the submission path, text passes through two independent signals in sequence — the keyword analyzer runs locally with no API call, then the LLM classifier calls Groq — and their probability distributions are combined by the confidence scorer before the result is labeled and logged. On the appeal path, no analysis reruns: the system only updates the existing audit record's status to `under_review` and appends the creator's reasoning, leaving the original signal scores and confidence intact for a human reviewer to evaluate. Both paths write to the same `audit_log.json`, which is the single source of truth for `GET /log`.

---

## Architecture Narrative

A single piece of text takes this path from submission to the label a user sees:

1. **POST /submit** receives `text` and `author_id`.
2. **Rate Limiter** (flask-limiter) checks whether the caller's IP has exceeded quota. If yes, returns 429. No analysis runs.
3. **Signal 1 — Keyword Analyzer** scans the text for meal-type keywords from four fixed lists. Returns a probability distribution over the four classes: `{"breakfast": 0.0–1.0, "lunch": 0.0–1.0, "dinner": 0.0–1.0, "snack": 0.0–1.0}` that sums to 1.0.
4. **Signal 2 — LLM Semantic Classifier** sends the text to Groq with a structured prompt. The model considers time-of-day context, portion size, formality, and food combinations. Returns a probability distribution over the same four classes plus a short reasoning string.
5. **Confidence Scorer** combines both distributions using a weighted average (Signal 1 weight: 0.35, Signal 2 weight: 0.65). Takes the argmax of the combined distribution as the predicted label. The confidence score is the combined probability for the predicted class.
6. **Label Generator** maps the confidence score to one of three presentation variants (high, moderate, low) and produces the exact text shown to the user.
7. **Audit Logger** writes a record to `audit_log.json`: content_id, author_id, timestamp, both signal distributions, combined confidence, predicted label, label variant, status, and any appeals.
8. JSON response is returned to the caller.

---

## Detection Signals

### Signal 1: Keyword Analyzer

**What it measures:** Presence and frequency of meal-type vocabulary in the text. Each of the four meal categories has a fixed keyword list. The signal counts how many keywords from each list appear in the text, normalizes by list size, and converts to a probability distribution using softmax.

**Keyword lists:**

| Meal | Example keywords |
|---|---|
| Breakfast | eggs, toast, bacon, cereal, oatmeal, pancakes, waffles, orange juice, coffee, muffin, bagel, syrup, jam, yogurt, granola, hash browns, biscuit |
| Lunch | sandwich, salad, soup, wrap, burger, fries, chips, sub, panini, quesadilla, taco, sushi, noodles, deli, club |
| Dinner | steak, roast, pasta, pizza, casserole, salmon, chicken breast, risotto, wine, prime rib, entrée, filet, lamb, braised |
| Snack | chips, cookie, cracker, pretzel, popcorn, granola bar, candy, chocolate, gummy, dip, string cheese, trail mix |

**Output format:** `{"breakfast": 0.62, "lunch": 0.18, "dinner": 0.11, "snack": 0.09}` — floats summing to 1.0.

**Why this signal:** Explicit food vocabulary is the fastest, cheapest, and most transparent signal available. It runs locally with no API calls. Its blind spots are well-defined and the keyword lists can be inspected and corrected.

**Blind spots:** International foods not in the lists (onigiri, biscotti, shakshuka) will score near-uniform distributions — the signal abstains rather than guessing. Foods that appear in multiple categories (coffee is breakfast; coffee is also an afternoon snack) create ambiguity that the second signal must resolve. Very short or abstract descriptions ("I ate something comforting") have no keywords to match.

---

### Signal 2: LLM Semantic Classifier (Groq)

**What it measures:** Contextual and occasion-based cues that keywords can't capture: the time of day implied by the description, the formality of the meal, the social context, portion size, and food pairings that suggest a specific meal occasion.

**Prompt structure sent to Groq:**

```
You are a meal classifier. Given a text description of a food or meal, classify it as one of: breakfast, lunch, dinner, or snack.

Use these criteria:
- breakfast: morning meals, items typically eaten first thing in the day, wake-up foods
- lunch: midday meals, lighter than dinner, often portable or quick
- dinner: evening or main meal of the day, typically more substantial, often cooked/formal
- snack: small portions, between-meal eating, single food items not constituting a full meal

Respond ONLY with valid JSON in this exact format:
{
  "label": "<breakfast|lunch|dinner|snack>",
  "probabilities": {
    "breakfast": <float 0.0-1.0>,
    "lunch": <float 0.0-1.0>,
    "dinner": <float 0.0-1.0>,
    "snack": <float 0.0-1.0>
  },
  "reasoning": "<1 sentence>"
}
The four probabilities must sum to 1.0.

Text to classify:
"""
{text}
"""
```

**Output format:** `{"label": "breakfast", "probabilities": {"breakfast": 0.81, "lunch": 0.08, "dinner": 0.07, "snack": 0.04}, "reasoning": "The description mentions pancakes and orange juice, which are strongly associated with morning meals."}`

**Why this signal:** The keyword signal can identify what foods are present but not what occasion they suggest. A text describing "a simple bowl of cereal" and "a lavish eggs benedict with hollandaise" would both score similarly on keywords (both breakfast), but the LLM can capture the difference in formality and portion context. The semantic signal also handles international foods the keyword lists miss.

**Blind spots:** The LLM may impose cultural assumptions (e.g., rice is a dinner food in Western training data but a breakfast food in many Asian cuisines). It can also be misled by figurative language ("a dinner of champions" in a sports context). Adversarial inputs with embedded instructions are a risk; the triple-quote delimiter in the prompt reduces but does not eliminate this.

---

## Confidence Scoring and Uncertainty Representation

### Combination formula

```
combined[class] = 0.35 * signal1[class] + 0.65 * signal2[class]
predicted_label = argmax(combined)
confidence = combined[predicted_label]
```

The LLM signal gets higher weight (0.65) because it captures occasion-based context that keyword matching misses. The keyword signal (0.35) provides an independent local check.

### What a confidence score means

`confidence` is the combined system probability for the predicted class.

- `0.91` → both signals strongly agree. The content is almost certainly that meal type.
- `0.62` → the signals agree on the top class but with moderate certainty. The runner-up class has non-trivial probability.
- `0.41` → the signals are split or uncertain. The predicted class is the best guess but two classes are close.

### Threshold mapping

| Confidence | Variant | What it means |
|---|---|---|
| ≥ 0.70 | `high_confidence` | Strong agreement between both signals |
| 0.45 – 0.69 | `moderate_confidence` | Signals lean toward one class but runner-up is plausible |
| < 0.45 | `low_confidence` | Signals disagree or content is ambiguous — system cannot confidently classify |

### Runner-up display

When `moderate_confidence`, the response also includes `runner_up_label` and `runner_up_confidence` so the label can say "but could also be a Snack (31%)." This is computed as the second-highest value in the combined distribution.

---

## Transparency Label Design

All three variants written out exactly as they appear at runtime. `{label}` is capitalized (e.g., "Breakfast"). `{score}` is an integer percentage (e.g., 87).

---

### `high_confidence` (confidence ≥ 0.70)

**Headline:** `{label}`

**Body:** `This text describes a {label.lower()} meal. Our system analyzed the food vocabulary and meal context with {score}% confidence.`

**Action:** `If this classification is incorrect, you can submit an appeal below.`

**Example rendered:**
> **Breakfast**
> This text describes a breakfast meal. Our system analyzed the food vocabulary and meal context with 87% confidence.
> *If this classification is incorrect, you can submit an appeal below.*

---

### `moderate_confidence` (confidence 0.45–0.69)

**Headline:** `Likely {label}`

**Body:** `This text most likely describes a {label.lower()} meal ({score}% confidence), though it also shares characteristics with {runner_up_label} ({runner_up_score}%).`

**Action:** `If this classification is incorrect, you can submit an appeal below.`

**Example rendered:**
> **Likely Breakfast**
> This text most likely describes a breakfast meal (58% confidence), though it also shares characteristics with Snack (31%).
> *If this classification is incorrect, you can submit an appeal below.*

---

### `low_confidence` (confidence < 0.45)

**Headline:** `Unclear`

**Body:** `Our system could not confidently classify this meal. The top result is {label} ({score}%), but the signals show mixed evidence.`

**Action:** `If you know what type of meal this describes, you can submit an appeal with the correct label.`

**Example rendered:**
> **Unclear**
> Our system could not confidently classify this meal. The top result is Snack (41%), but the signals show mixed evidence.
> *If you know what type of meal this describes, you can submit an appeal with the correct label.*

---

## API Surface

```
POST /submit
  Body:    { "text": "...", "author_id": "..." }
  Returns: {
    "content_id": "<uuid>",
    "label": "breakfast" | "lunch" | "dinner" | "snack",
    "confidence": <float 0.0–1.0>,
    "signals": {
      "keyword": { "breakfast": float, "lunch": float, "dinner": float, "snack": float },
      "llm_classifier": { "breakfast": float, "lunch": float, "dinner": float, "snack": float }
    },
    "label_variant": "high_confidence" | "moderate_confidence" | "low_confidence",
    "transparency_label": {
      "headline": "...",
      "body": "...",
      "action": "..."
    },
    "runner_up": { "label": "...", "confidence": float } | null
  }

POST /appeal/<content_id>
  Body:    { "creator_id": "...", "reasoning": "...", "claimed_label": "breakfast"|"lunch"|"dinner"|"snack" }
  Returns: {
    "appeal_id": "<uuid>",
    "content_id": "...",
    "status": "under_review",
    "message": "Your appeal has been received and logged. A reviewer will examine your case."
  }

GET /log
  Returns: list of audit entries (see Audit Log section)
```

Rate limiting applies to `POST /submit` only.

---

## Appeals Workflow

**Who can submit:** Any caller who provides a `creator_id`, a valid `content_id`, and a `claimed_label` (what they believe the correct classification is).

**Required fields:** `creator_id` (string), `reasoning` (string, min 10 characters), `claimed_label` (one of the four valid labels).

**What the system does on receipt:**
1. Validates `content_id` exists in the audit log.
2. Validates `claimed_label` is one of `breakfast`, `lunch`, `dinner`, `snack`.
3. Generates `appeal_id` (UUID).
4. Updates the content record's `status` from `"decided"` to `"under_review"`.
5. Appends to the record's `appeals` array: `{ appeal_id, creator_id, timestamp, reasoning, claimed_label }`.
6. Writes updated record to `audit_log.json`.
7. Returns confirmation.

No automated reclassification. Status stays `"under_review"` until a human acts.

**What a human reviewer sees (GET /log filtered by status: under_review):**
- Original submission text
- Both raw signal distributions (keyword + LLM)
- The combined confidence and the label that was shown
- The creator's claimed correct label
- The creator's reasoning verbatim
- Timestamps for the original decision and the appeal

---

## Audit Log Structure

Each entry written to `audit_log.json`:

```json
{
  "content_id": "<uuid>",
  "author_id": "...",
  "timestamp": "<ISO 8601>",
  "text": "...",
  "label": "breakfast",
  "confidence": 0.87,
  "label_variant": "high_confidence",
  "signals": {
    "keyword": { "breakfast": 0.71, "lunch": 0.14, "dinner": 0.09, "snack": 0.06 },
    "llm_classifier": { "breakfast": 0.91, "lunch": 0.04, "dinner": 0.03, "snack": 0.02 }
  },
  "runner_up": { "label": "lunch", "confidence": 0.08 },
  "status": "decided",
  "appeals": []
}
```

---

## Architecture

### Submission Flow

```
POST /submit
    │ raw text + author_id
    ▼
[Rate Limiter]
    │ allowed (or 429)
    ▼
[Signal 1: Keyword Analyzer]──────────────────────────────┐
    │ keyword_distribution: {breakfast, lunch, dinner,     │
    │                        snack} summing to 1.0         │
    ▼                                                       │
[Signal 2: LLM Semantic Classifier via Groq]              │
    │ llm_distribution: {breakfast, lunch, dinner,         │
    │                    snack} summing to 1.0             │
    ▼                                                       │
[Confidence Scorer]◄──────────────────────────────────────┘
    │ combined = 0.35*keyword + 0.65*llm (per class)
    │ predicted_label = argmax(combined)
    │ confidence = combined[predicted_label]
    ▼
[Label Generator]
    │ label_variant: high_confidence | moderate_confidence | low_confidence
    │ transparency_label: { headline, body, action }
    ▼
[Audit Logger]
    │ writes record to audit_log.json
    ▼
JSON Response → caller
```

### Appeal Flow

```
POST /appeal/<content_id>
    │ creator_id + reasoning + claimed_label
    ▼
[Validate content_id + claimed_label]
    │ original record
    ▼
[Update status → "under_review"]
[Append appeal to record]
    │ updated record
    ▼
[Audit Logger — write to audit_log.json]
    ▼
JSON Response → caller
```

---

## Anticipated Edge Cases

### 1. Brunch foods

A submission describing eggs benedict with hollandaise and a mimosa. Both breakfast and lunch keywords fire. The LLM may split its probability between breakfast (0.47) and lunch (0.41). Combined confidence lands around 0.46 — just barely `moderate_confidence`. The label correctly says "Likely Breakfast, but also shares characteristics with Lunch (41%)." This is the right answer — brunch genuinely is ambiguous. The system should not be forced into a hard decision here.

### 2. All-day breakfast ("I had pancakes for dinner")

The submission explicitly says dinner but describes pancakes, eggs, and syrup. Signal 1 fires heavily on breakfast keywords. Signal 2 reads the word "dinner" and may assign higher probability to dinner. The signals conflict. Combined confidence will be low (likely `low_confidence`). This is a genuine edge case where the text is intentionally describing a non-standard meal occasion. The system returns `low_confidence` and invites an appeal — the correct behavior given the ambiguity.

### 3. International foods not in keyword lists

A submission describing onigiri (Japanese rice ball — a common lunch or snack) or shakshuka (a savory egg dish common at breakfast or dinner in Middle Eastern cuisine). Signal 1 returns a near-uniform distribution (no keyword matches) and contributes almost no information. The system falls back nearly entirely on the LLM signal (effective weight shifts toward 1.0 for the LLM). Confidence will be lower than for culturally familiar foods. The system may classify incorrectly but will do so with lower confidence, often landing in `moderate_confidence` range.

### 4. Meal-agnostic foods (eggs, rice, bread, fruit, soup)

A submission describing a food that legitimately belongs to all four categories depending on context — "a bowl of rice," "two fried eggs," "sliced bread," "a bowl of soup," "a piece of fruit." Signal 1 either fires weakly across multiple lists (eggs hits breakfast but also appears in lunch salads and dinner entrées) or finds no discriminating keywords at all. Signal 2 has no occasion cues — the text says nothing about time of day, portion context, or what the meal was paired with. Both signals produce near-uniform distributions, e.g., `{breakfast: 0.27, lunch: 0.26, dinner: 0.25, snack: 0.22}`. Combined confidence will be around 0.26 — `low_confidence` every time.

This is the correct behavior. "A bowl of rice" genuinely could be any meal; the system is right to say it doesn't know. The `low_confidence` label tells the user the system needs more context. The mitigation is in the label's action text: "If you know what type of meal this describes, you can submit an appeal with the correct label" — which guides the user to provide the missing occasion context rather than leaving them confused about why no answer was given.

### 5. Non-food text submitted

A submission describing a sunset, a sports event, or an abstract emotion. Signal 1 returns near-uniform distribution (no food keywords). Signal 2 may output unpredictable probabilities. The system will return `low_confidence` with whatever the LLM guesses as the top class. This is a boundary the system is not designed to handle — the endpoint should validate that the text is food-related before running the pipeline. Add a pre-check: if Signal 1 total keyword matches = 0 AND LLM max probability < 0.50, return a 422 error: `"text does not appear to describe a meal."` This prevents nonsense classifications from polluting the audit log.

### 6. Negation ("I skipped breakfast")

A submission like "I skipped breakfast and just had a coffee" or "no dinner tonight, I wasn't hungry." Signal 1 reads the keyword `breakfast` or `dinner` and fires on that category regardless of the surrounding negation — keyword matching has no understanding of sentence-level meaning. The LLM will correctly interpret the negation, but the combined score will be pulled toward breakfast by Signal 1's misfiring weight (0.35). Result: an inflated confidence toward the wrong class, or at best a moderate-confidence result with the wrong label. **Mitigation:** This is a known Signal 1 blind spot with no clean fix at the keyword level. Document it. The LLM signal partially compensates (0.65 weight), but the audit log will show a higher keyword score than is warranted. A future improvement would be a negation pre-filter on Signal 1.

### 7. Text in another language

A submission written in Spanish, French, Chinese, or any non-English language. Signal 1 finds zero English keyword matches and outputs a perfectly uniform distribution `{0.25, 0.25, 0.25, 0.25}`. It contributes no information. The LLM (Groq) handles multilingual input reasonably well and will still classify, but with only the LLM signal contributing, the effective confidence is based on a single signal — violating the spirit of the two-signal requirement. **Mitigation:** Detect the submission language before running Signal 1. If non-English, flag `signal1_reliable: false` in the audit log and weight the confidence formula as 0.0 * keyword + 1.0 * llm, and note in the response that only one signal was available.

### 8. Dessert-only descriptions

A submission describing "a slice of tiramisu," "crème brûlée," or "a warm chocolate lava cake." Desserts follow dinner but also function as standalone snacks. Signal 1 has no dessert keywords in its current lists — they appear in neither the dinner nor snack lists explicitly. The LLM will likely lean toward dinner (desserts are culturally associated with dinner finales) but with meaningful snack probability. Combined confidence will typically land in `moderate_confidence` range. **Mitigation:** Add a dessert sub-list to Signal 1 that scores equally toward dinner and snack, so the keyword signal correctly abstains rather than outputting a uniform distribution. The LLM signal becomes the deciding factor.

### 9. Drinks-only descriptions

A submission of "a hot cup of coffee," "a glass of orange juice," or "an iced matcha latte." A drink without food context could accompany any meal. Coffee hits Signal 1's breakfast keyword list, which inflates the breakfast score even though coffee is equally an afternoon or after-dinner ritual. The LLM will split probability across breakfast and snack. Result: `moderate_confidence` for breakfast driven mostly by the keyword hit, which may be wrong. **Mitigation:** Flag single-item drink-only submissions in the audit log. A drink with no food mentioned alongside it is inherently lower-information than a full meal description — the confidence should be deflated. Consider adding a text length + food-item-count check: if the submission is under 10 words and describes only a beverage, note `limited_context: true` in the response.

### 10. Formal snack / charcuterie problem

A submission describing "an artisanal charcuterie board with aged manchego, prosciutto, cornichons, and water crackers." The ingredients are snack foods, but the formal vocabulary, ingredient specificity, and presentation language all push the LLM toward dinner. Signal 1 may find no snack keywords (charcuterie boards don't appear on the snack keyword list) and weak dinner matches (prosciutto, manchego). The LLM overweights formality of language over food type. Result: likely `moderate_confidence dinner` when the correct answer is snack or appetizer. **Mitigation:** Add charcuterie-adjacent items (prosciutto, manchego, cornichon, cracker, charcuterie, crudité, hummus, bruschetta) to the snack keyword list. Document that formal presentation language is a known LLM bias toward dinner classification.

### 11. Time of day conflicts ("3am pizza")

A submission like "at 3am I ate leftover pizza" or "grabbed a burger at midnight." The time cue (3am, midnight) implies a late-night snack; the food (pizza, burger) fires dinner keywords in Signal 1. The two cues point in opposite directions. Signal 1 scores dinner; the LLM may score snack (reading the time) or dinner (reading the food). Combined result is likely `moderate_confidence` for whichever signal wins, but the runner-up will be close. This is genuinely ambiguous — late-night pizza is both a snack occasion and a dinner food. The `moderate_confidence` label with a visible runner-up is the correct output.

### 12. Diet and health framing ("morning protein shake")

A submission like "my morning protein shake with 30g whey, a banana, and MCT oil" or "post-gym chicken and rice bowl." The word `morning` is a strong LLM signal for breakfast. Signal 1 finds `banana` (weak breakfast hit) but no other matches. However, pre-workout shakes and post-gym meals are consumed at any time of day — the health/fitness framing creates a context where time-of-day language does not reliably indicate meal type. The LLM will over-index on `morning` and classify as breakfast with moderate confidence. **Mitigation:** No clean fix — this is a semantic ambiguity the LLM cannot resolve without more context. Document it. The `moderate_confidence` label and the appeal mechanism handle the case where the user disagrees with the classification.

### 13. Very long text mentioning multiple meals

A blog post or essay that describes a full day of eating — breakfast in the morning, a lunch meeting, and a dinner party. Signal 1 accumulates keyword hits from all three categories and produces a distribution pulled toward the category with the most keyword matches (often dinner, since dinner vocabulary tends to be richer). The LLM has to summarize a long passage and may anchor on the last meal mentioned or the most prominent one, neither of which is a reliable strategy. **Mitigation:** Cap accepted text at 500 words and return a 400 error for longer submissions: `"text exceeds maximum length of 500 words — submit a single meal description."` This enforces the single-meal-per-submission design assumption and prevents multi-meal documents from producing meaningless aggregate scores.

---

## Rate Limiting Rationale

**Limit: 10 requests per minute per IP, 100 requests per day per IP**

- Every submission triggers a synchronous Groq API call. Without rate limiting, a single caller exhausts the API budget for all users.
- 10/minute is enough for interactive use (one submission every 6 seconds) but stops automated bulk submissions.
- 100/day allows a creator to test a reasonable number of submissions without running up Groq costs.
- `GET /log` and `POST /appeal` are not rate-limited — these are read/write operations that don't trigger API calls and should remain accessible even when the submission endpoint is throttled.

---

## AI Tool Plan

This section specifies exactly what to give an AI code generation tool at each milestone, what to ask it to produce, and how to verify the output before moving on. The Architecture diagram above travels with every prompt as the reference for how components connect.

---

### M3 — Flask skeleton + Signal 1 (Keyword Analyzer)

**Spec sections to provide:**
- `## Architecture` (full diagram, both flows)
- `## Detection Signals` → Signal 1 section only (keyword lists, sub-metrics, output format)
- `## API Surface` → `POST /submit` contract only

**What to ask the AI tool to generate:**
> "Using the architecture diagram and Signal 1 spec below, generate a Flask app with: (1) a POST /submit endpoint that accepts `text` and `author_id`, validates both fields are present, and returns a stub JSON response with a placeholder `content_id`; (2) a `keyword_analyzer(text)` function that counts keyword hits from the four meal lists, normalizes by list size, and returns a softmax probability distribution as a dict `{breakfast, lunch, dinner, snack}` summing to 1.0. Do not implement Signal 2 or the confidence scorer yet — return only the keyword distribution in the response for now."

**How to verify before wiring further:**
- Call the endpoint with an obvious breakfast description ("eggs and toast with orange juice") — keyword distribution should show breakfast dominant (>0.50).
- Call with an obvious dinner description ("grilled salmon with risotto and a glass of wine") — dinner should dominate.
- Call with a meal-agnostic input ("a bowl of rice") — distribution should be near-uniform (~0.25 each).
- Check that the output dict always sums to 1.0 and contains exactly four keys.
- Check that missing `text` or `author_id` returns a 400, not a 500.

---

### M4 — Signal 2 (LLM Classifier) + Confidence Scorer

**Spec sections to provide:**
- `## Architecture` (full diagram)
- `## Detection Signals` → Signal 2 section (full Groq prompt, output format)
- `## Confidence Scoring and Uncertainty Representation` (combination formula, threshold table, short-text flag)

**What to ask the AI tool to generate:**
> "Using the architecture diagram and the Signal 2 and confidence scoring specs below, add to the existing Flask app: (1) an `llm_classifier(text)` function that calls Groq with the exact prompt in the spec, parses the JSON response, and returns a probability distribution dict `{breakfast, lunch, dinner, snack}` plus a `reasoning` string; (2) a `confidence_scorer(keyword_dist, llm_dist, text)` function that applies the weighted combination formula (0.35 keyword + 0.65 llm per class), returns `predicted_label`, `confidence`, and `runner_up` as a dict; (3) wire both signals into POST /submit so the response includes `signals`, `label`, and `confidence` fields per the API Surface spec. Apply the short-text flag when word count < 50."

**How to verify before moving to M5:**
- Submit "scrambled eggs, crispy bacon, buttered toast, and freshly squeezed OJ" → confidence should be ≥ 0.75 for breakfast.
- Submit "a bowl of rice" → confidence should be < 0.45 (low_confidence territory) since both signals lack information.
- Submit a brunch description → confidence should land 0.45–0.69 and runner_up should be the other brunch-adjacent category.
- Submit a short input (under 10 words) → confirm `signal1_reliable: false` is flagged in the response or audit record.
- Check that the `signals` field in the response contains both distributions and both sum to 1.0.

---

### M5 — Production layer: Label Generator + Appeal endpoint + Audit Log

**Spec sections to provide:**
- `## Architecture` (full diagram, both flows)
- `## Transparency Label Design` (all three variants with exact text)
- `## Appeals Workflow` (full section)
- `## API Surface` → `POST /appeal` and `GET /log` contracts
- `## Audit Log Structure` (full JSON schema)

**What to ask the AI tool to generate:**
> "Using the architecture diagram, label design spec, appeals workflow spec, and audit log schema below, add to the existing Flask app: (1) a `label_generator(predicted_label, confidence, runner_up)` function that maps the confidence score to one of three variants using the thresholds in the spec and returns `{headline, body, action}` with the exact text strings from the spec; (2) a `POST /appeal/<content_id>` endpoint that validates the content_id exists, validates claimed_label, updates the record status to under_review, appends the appeal object, and writes to audit_log.json; (3) a `GET /log` endpoint that returns all audit records; (4) audit logging wired into POST /submit that writes the full record schema on every request."

**How to verify:**
- Submit a high-confidence breakfast description → confirm the response headline is exactly `"Breakfast"` (not "Likely Breakfast").
- Submit a brunch description that produces moderate confidence → confirm headline is `"Likely Breakfast"` and body mentions the runner-up percentage.
- Submit a meal-agnostic input that produces low confidence → confirm headline is `"Unclear"` and action text invites an appeal.
- Submit an appeal for the low-confidence result → call `GET /log`, confirm the record's status changed to `under_review` and the appeals array contains the new entry.
- Submit an appeal for a non-existent content_id → confirm a 404 is returned.
- Submit an appeal with a missing `reasoning` field → confirm a 400 is returned.

---

## Analytics Dashboard

### What it shows

A single `GET /analytics` endpoint that reads `audit_log.jsonl` and returns three computed metrics:

**1. Detection patterns** — attribution breakdown across all logged submissions.

```json
"detection_patterns": {
  "breakfast": 5,
  "lunch": 2,
  "dinner": 4,
  "snack": 3,
  "total": 14
}
```

Shows which meal types the system most frequently classifies. Useful for spotting distribution skew (e.g., if 80% of submissions land on breakfast, either users are submitting mostly breakfast content or the classifier is biased toward that label).

**2. Appeal rate** — what fraction of decisions have been contested, and the breakdown of appealed vs. decided records.

```json
"appeal_rate": {
  "total_submissions": 14,
  "under_review": 2,
  "decided": 12,
  "appeal_rate_pct": 14.3
}
```

A high appeal rate signals that users disagree with classifications frequently — useful as an early warning that signal calibration needs attention or that a particular content type is being misclassified systematically.

**3. Signal agreement rate** — how often Signal 1 (keyword) and Signal 2 (LLM) independently pick the same top class, broken down by label variant.

```json
"signal_agreement": {
  "agree": 10,
  "disagree": 4,
  "agreement_rate_pct": 71.4,
  "by_variant": {
    "high_confidence": { "agree": 9, "disagree": 1 },
    "moderate_confidence": { "agree": 1, "disagree": 3 },
    "low_confidence": { "agree": 0, "disagree": 0 }
  }
}
```

This is the additional metric. Signal disagreement is the primary driver of moderate_confidence results. If high_confidence results show frequent disagreement, it means the LLM is overriding a contradictory keyword signal with extreme probability — the overconfidence failure mode described in the Known Limitations section. Tracking this separately from confidence score makes that failure mode visible without having to inspect individual records.

### Endpoint contract

```
GET /analytics
  Returns: {
    "detection_patterns": {
      "breakfast": int, "lunch": int, "dinner": int, "snack": int, "total": int
    },
    "appeal_rate": {
      "total_submissions": int,
      "under_review": int,
      "decided": int,
      "appeal_rate_pct": float
    },
    "signal_agreement": {
      "agree": int,
      "disagree": int,
      "agreement_rate_pct": float,
      "by_variant": {
        "high_confidence":    { "agree": int, "disagree": int },
        "moderate_confidence": { "agree": int, "disagree": int },
        "low_confidence":     { "agree": int, "disagree": int }
      }
    },
    "computed_from": int   // number of log entries read
  }
```

### Implementation notes

All three metrics are computed on-demand from `audit_log.jsonl` — no separate aggregation store needed at this scale. Signal agreement is determined by comparing `argmax(keyword_dist)` vs `argmax(llm_dist)` for each record. Both dists are already stored in the log, so no re-running of signals is needed.

`GET /analytics` is not rate-limited (read-only, no API calls).

---

## Provenance Certificate

### What it is

A "Verified Human Authorship" credential stored in the audit log entry for a specific submission. A creator earns it by submitting supporting evidence and receiving a reviewer's explicit grant. It is not awarded automatically — it requires a human in the loop.

The certificate exists independently of the appeal workflow. A creator can request verification without filing an appeal (e.g., their submission was classified correctly as breakfast, but they want the verified-human badge displayed anyway). Conversely, an appeal can be resolved without issuing a certificate.

### How a creator earns it

**Step 1 — Request:** Creator submits `POST /verify/<content_id>` with their `creator_id` and `evidence` (a written description of their authorship: draft notes, timestamp references, personal context the system couldn't see). The record status updates to `"verification_pending"` and a `certificate` object is added to the log entry with `status: "pending"`.

**Step 2 — Review:** A human reviewer reads the evidence alongside the original signal scores and reasoning from the audit log. They have full context: what both signals saw, what confidence the system assigned, and what the creator says in their own words.

**Step 3 — Grant or deny:** Reviewer calls `POST /verify/<content_id>/decision` with their `reviewer_id`, a decision (`granted` or `denied`), and optional `notes`. On grant, `certificate.status` updates to `"granted"` and `certificate.display_badge` is populated. On denial, status becomes `"denied"` and the content's original classification label remains unchanged.

### Certificate data structure

Added to the log entry for the relevant `content_id`:

```json
"certificate": {
  "certificate_id": "<uuid>",
  "status": "pending" | "granted" | "denied",
  "requested_at": "<ISO 8601>",
  "evidence": "I wrote this over three sessions. The oatmeal is from my own kitchen — I add cardamom, which I didn't mention.",
  "granted_at": "<ISO 8601 | null>",
  "granted_by": "<reviewer_id | null>",
  "reviewer_notes": "<string | null>",
  "display_badge": "Verified Human Authorship | null"
}
```

`display_badge` is `null` until the reviewer grants the certificate. Once granted, it holds the exact string shown on the content.

### How it's displayed

When `certificate.status == "granted"`, the content entry carries the badge text. Any caller querying `GET /log` or the new `GET /certificate/<content_id>` endpoint sees the full certificate object. The display layer renders the badge using `display_badge`:

```
┌─────────────────────────────────────────────────────┐
│  Likely Breakfast  (65% confidence)                  │
│                                                      │
│  ✓ Verified Human Authorship                        │
│  Reviewed and confirmed by a human moderator.        │
└─────────────────────────────────────────────────────┘
```

The badge appears alongside the transparency label — not replacing it. The original classification and confidence score are still shown so readers understand what the system found; the certificate adds a separate human-verified layer on top.

If `status == "pending"`, the display shows: `"Verification in progress — a reviewer is examining this submission."`

If `status == "denied"`, no badge is displayed. The original transparency label stands.

### Endpoint contracts

```
POST /verify/<content_id>
  Body:    { "creator_id": "...", "evidence": "..." }
  Returns: {
    "certificate_id": "<uuid>",
    "content_id":     "<uuid>",
    "status":         "pending",
    "message":        "Your verification request has been received. A reviewer will examine your evidence."
  }

POST /verify/<content_id>/decision
  Body:    { "reviewer_id": "...", "decision": "granted"|"denied", "notes": "..." }
  Returns: {
    "certificate_id": "<uuid>",
    "content_id":     "<uuid>",
    "status":         "granted" | "denied",
    "display_badge":  "Verified Human Authorship" | null
  }

GET /certificate/<content_id>
  Returns: full certificate object from the log entry,
           or 404 if no certificate has been requested for this content_id
```

### Design constraints

- A content_id can only have one active certificate at a time. A second `POST /verify/<content_id>` on a content_id that already has `status: "pending"` or `"granted"` returns 409 Conflict.
- Only the original `creator_id` can request verification for a given `content_id` — matched against the log entry. Requests from other creator_ids return 403.
- Neither `POST /verify` endpoint is rate-limited at the individual level, but both require a valid `content_id` that exists in the log.
- The verification workflow does not modify the original classification, confidence score, or signal scores. Those fields are immutable after the initial `POST /submit`. The certificate is additive — it annotates, it doesn't overwrite.

---

## Ensemble Detection

Extending the pipeline from 2 signals to 3 by adding a **Temporal Language Detector** (Signal 3). Each signal captures a different dimension of the text, and the three are combined using soft voting with conditional weight redistribution when a signal abstains.

### Signal 3: Temporal Language Detector

**What it measures:** Explicit and implicit time-of-day language in the text — words and phrases that reference when the eating is happening rather than what is being eaten.

**Temporal cue lists (fixed, local, no API call):**

| Class | Cue phrases |
|---|---|
| breakfast | morning, first thing, wake up, breakfast time, before work, early, sunrise, just woke |
| lunch | noon, midday, lunch break, lunchtime, afternoon, midday, work lunch |
| dinner | evening, tonight, dinner time, after work, sundown, end of day, family dinner, supper |
| snack | between meals, afternoon snack, midnight, late night, quick bite, grab a snack, before bed |

**Output:** Same format as Signal 1 — softmax probability distribution over four classes, summing to 1.0. When no temporal cues match any list, all four raw scores are 0 and softmax returns `{0.25, 0.25, 0.25, 0.25}` (the abstention case).

**Why this signal:** Keyword (Signal 1) measures what foods are present. LLM (Signal 2) measures overall occasion context. Temporal language is a third independent dimension: when eating is happening. "A grilled steak" tells you the food; "after a long day at work" tells you the time. A submission can carry explicit temporal cues that neither keywords nor the LLM weigh strongly.

**Blind spots:** Most food descriptions don't include explicit time references — the abstention rate for this signal is expected to be high (>70% of submissions). Metaphorical time language ("morning person," "night owl") fires incorrectly. Short submissions have fewer words, so temporal cues are less likely to appear. This signal is most useful when present; when absent, its weight should drop to near zero (see weighting below).

---

### Weighting Approach: Soft Voting with Conditional Redistribution

Each signal produces a probability distribution. The combined distribution is a weighted sum:

```
combined[class] = w1 * keyword_dist[class]
               + w2 * llm_dist[class]
               + w3 * temporal_dist[class]
```

**Base weights:**

| Signal | Base weight | Rationale |
|---|---|---|
| Signal 1 (keyword) | 0.20 | Local, fast, interpretable — but near-uniform on short texts |
| Signal 2 (LLM) | 0.55 | Strongest single signal; captures context keywords miss |
| Signal 3 (temporal) | 0.25 | High value when present; meaningless when absent |

**Conditional redistribution when Signal 3 abstains:**

Signal 3's distribution is near-uniform when no temporal cues fire. A near-uniform distribution at 0.25 weight pulls every class toward 0.25 — reducing the effective signal from the other two. This is undesirable: an abstaining signal should not penalize a confident agreement between Signals 1 and 2.

Abstention detection: if `max(temporal_dist) < 0.35` (uniform threshold), Signal 3 is treated as abstaining. Its weight redistributes to Signal 2:

```
if max(temporal_dist) < 0.35:   # abstaining
    w1, w2, w3 = 0.25, 0.75, 0.00
else:                            # active
    w1, w2, w3 = 0.20, 0.55, 0.25
```

**Why redistribute to Signal 2 rather than Signal 1:** Signal 2 (LLM) already captures much of what Signal 3 would contribute — it reads time-of-day context holistically. Giving the abstained weight to Signal 1 (keyword) would amplify a signal that is also often near-uniform on short texts.

---

### Combined scoring with 3 signals

The `confidence_scorer` function extends to accept three distributions:

```python
def confidence_scorer(keyword_dist, llm_dist, temporal_dist, word_count):
    short_text = word_count < 50
    temporal_active = max(temporal_dist.values()) >= 0.35

    if temporal_active:
        kw_w, llm_w, temp_w = 0.20, 0.55, 0.25
    elif short_text:
        kw_w, llm_w, temp_w = 0.10, 0.90, 0.00
    else:
        kw_w, llm_w, temp_w = 0.25, 0.75, 0.00

    combined = {
        label: round(
            kw_w * keyword_dist[label] +
            llm_w * llm_dist[label] +
            temp_w * temporal_dist[label], 4
        )
        for label in VALID_LABELS
    }
    # ... rest unchanged (argmax, threshold mapping, runner_up)
```

**Short text + temporal active:** rare but valid (e.g., "morning coffee"). Both short_text and temporal_active can be true; temporal_active takes precedence since it has genuine information.

---

### What changes in the audit log

Three new fields per entry:

```json
"temporal_score": 0.71,
"temporal_dist": { "breakfast": 0.71, "lunch": 0.12, "dinner": 0.09, "snack": 0.08 },
"temporal_active": true
```

`temporal_active: false` means Signal 3 abstained — reviewer can see which mode the scorer used.

---

### Example: temporal signal changes the outcome

**Input:** "I grabbed this after my morning run — a bowl of yogurt and some granola"

Without temporal signal (2-signal):
- Signal 1: breakfast 0.27 (granola hit), near-uniform otherwise
- Signal 2: LLM 0.65 snack (small, quick), 0.25 breakfast
- Combined (0.35/0.65): snack 0.52 → `moderate_confidence snack`

With temporal signal (3-signal):
- Signal 3: "morning" fires → breakfast 0.75
- Combined (0.20/0.55/0.25): breakfast = 0.20×0.27 + 0.55×0.25 + 0.25×0.75 = 0.054 + 0.138 + 0.188 = 0.38 → wait, LLM said snack 0.65
- breakfast combined = 0.20×0.27 + 0.55×0.25 + 0.25×0.75 = 0.054 + 0.138 + 0.188 = 0.38
- snack combined = 0.20×0.24 + 0.55×0.65 + 0.25×0.08 = 0.048 + 0.358 + 0.020 = 0.426
- LLM still wins for snack but breakfast closes the gap. Combined confidence drops from snack 0.52 to snack 0.43 — pushing into `low_confidence`, which is the honest result: "morning yogurt after a run" is genuinely ambiguous between a post-workout snack and a breakfast.

The temporal signal did its job: it didn't override the LLM, but it forced the system to express its uncertainty rather than committing to snack with moderate confidence.

---

### Updated API surface

`POST /submit` response gains one new field:

```json
"signals": {
  "keyword":        { ... },
  "llm_classifier": { ... },
  "temporal":       { "breakfast": 0.71, ..., "active": true }
}
```

No new endpoints required — temporal signal is internal to the pipeline.
