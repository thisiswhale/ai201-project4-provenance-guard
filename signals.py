import os
import math
import json

from groq import Groq
from dotenv import load_dotenv

load_dotenv()

_client = None

def _get_client() -> Groq:
    global _client
    if _client is None:
        _client = Groq(api_key=os.environ["GROQ_API_KEY"])
    return _client


# ── Signal 1: Keyword Analyzer ────────────────────────────────────────────────

MEAL_KEYWORDS = {
    "breakfast": [
        "eggs", "toast", "bacon", "cereal", "oatmeal", "pancakes", "waffles",
        "orange juice", "coffee", "muffin", "bagel", "syrup", "jam", "yogurt",
        "granola", "hash browns", "biscuit",
    ],
    "lunch": [
        "sandwich", "salad", "soup", "wrap", "burger", "fries", "chips", "sub",
        "panini", "quesadilla", "taco", "sushi", "noodles", "deli", "club",
    ],
    "dinner": [
        "steak", "roast", "pasta", "pizza", "casserole", "salmon",
        "chicken breast", "risotto", "wine", "prime rib", "entree", "filet",
        "lamb", "braised",
    ],
    "snack": [
        "chips", "cookie", "cracker", "pretzel", "popcorn", "granola bar",
        "candy", "chocolate", "gummy", "dip", "string cheese", "trail mix",
    ],
}

def keyword_analyzer(text: str) -> dict:
    """
    Returns softmax probability distribution over {breakfast, lunch, dinner, snack}.
    Raw score per class = keyword hits / list size. Softmax normalizes to sum 1.0.
    """
    text_lower = text.lower()
    raw = {}
    for meal, keywords in MEAL_KEYWORDS.items():
        hits = sum(1 for kw in keywords if kw in text_lower)
        raw[meal] = hits / len(keywords)

    max_val = max(raw.values())
    exp_scores = {m: math.exp(s - max_val) for m, s in raw.items()}
    total = sum(exp_scores.values())
    return {m: round(v / total, 4) for m, v in exp_scores.items()}


# ── Signal 2: LLM Semantic Classifier ────────────────────────────────────────

_LLM_PROMPT = """\
You are a meal classifier. Given a text description of a food or meal, classify it \
as one of: breakfast, lunch, dinner, or snack.

Use these criteria:
- breakfast: morning meals, items typically eaten first thing in the day, wake-up foods
- lunch: midday meals, lighter than dinner, often portable or quick
- dinner: evening or main meal of the day, typically more substantial, often cooked/formal
- snack: small portions, between-meal eating, single food items not constituting a full meal

Respond ONLY with valid JSON in this exact format:
{{
  "label": "<breakfast|lunch|dinner|snack>",
  "probabilities": {{
    "breakfast": <float 0.0-1.0>,
    "lunch": <float 0.0-1.0>,
    "dinner": <float 0.0-1.0>,
    "snack": <float 0.0-1.0>
  }},
  "reasoning": "<1 sentence>"
}}
The four probabilities must sum to 1.0.

Text to classify:
\"\"\"
{text}
\"\"\"\
"""

VALID_LABELS = {"breakfast", "lunch", "dinner", "snack"}

def llm_classifier(text: str) -> dict:
    """
    Returns {"breakfast": float, "lunch": float, "dinner": float,
             "snack": float, "reasoning": str}.
    Probabilities sum to 1.0. Raises ValueError on unparseable response.
    """
    response = _get_client().chat.completions.create(
        model="llama-3.3-70b-versatile",
        messages=[{"role": "user", "content": _LLM_PROMPT.format(text=text)}],
        temperature=0.0,
    )

    raw = response.choices[0].message.content.strip()

    # Strip markdown code fences if the model wraps the JSON
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
        raw = raw.strip()

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ValueError(f"LLM returned non-JSON: {raw!r}") from e

    probs = parsed.get("probabilities", {})
    for key in VALID_LABELS:
        if key not in probs:
            raise ValueError(f"LLM response missing key '{key}': {parsed}")

    return {
        "breakfast": round(float(probs["breakfast"]), 4),
        "lunch":     round(float(probs["lunch"]),     4),
        "dinner":    round(float(probs["dinner"]),    4),
        "snack":     round(float(probs["snack"]),     4),
        "reasoning": parsed.get("reasoning", ""),
    }


# ── Manual test ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    tests = [
        ("BREAKFAST", "scrambled eggs, crispy bacon, buttered toast, and fresh orange juice"),
        ("DINNER",    "grilled salmon with risotto, braised lamb, and a glass of wine"),
        ("SNACK",     "a handful of pretzels and some trail mix"),
        ("AMBIGUOUS", "a bowl of rice"),
    ]

    print(f"{'CASE':<12} {'kw-top':>10} {'kw-conf':>8}  {'llm-top':>10} {'llm-conf':>9}  REASONING")
    print("-" * 90)
    for label, text in tests:
        kw  = keyword_analyzer(text)
        llm = llm_classifier(text)

        kw_top  = max(kw,  key=kw.get)
        llm_top = max({k: llm[k] for k in VALID_LABELS}, key=lambda k: llm[k])

        print(
            f"{label:<12} {kw_top:>10} {kw[kw_top]:>8.4f}  "
            f"{llm_top:>10} {llm[llm_top]:>9.4f}  {llm['reasoning']}"
        )
