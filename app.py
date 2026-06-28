import uuid
import json
from datetime import datetime, timezone

from flask import Flask, request, jsonify
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

from signals import keyword_analyzer, llm_classifier, confidence_scorer

app = Flask(__name__)

limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=[],
    storage_uri="memory://",
)

# ── Audit log ─────────────────────────────────────────────────────────────────

LOG_PATH = "audit_log.jsonl"

def log_event(entry):
    entry["timestamp"] = datetime.now(timezone.utc).isoformat()
    with open(LOG_PATH, "a") as f:
        f.write(json.dumps(entry) + "\n")

def read_log(limit=20):
    try:
        with open(LOG_PATH) as f:
            lines = f.readlines()
    except FileNotFoundError:
        return []
    return [json.loads(line) for line in lines[-limit:]]

def update_log_entry(content_id: str, updates: dict) -> bool:
    """Find record by content_id, apply updates dict, rewrite file. Returns False if not found."""
    try:
        with open(LOG_PATH) as f:
            entries = [json.loads(line) for line in f if line.strip()]
    except FileNotFoundError:
        return False

    found = False
    for entry in entries:
        if entry["content_id"] == content_id:
            entry.update(updates)
            found = True
            break

    if not found:
        return False

    with open(LOG_PATH, "w") as f:
        for entry in entries:
            f.write(json.dumps(entry) + "\n")
    return True

# ── Label generator ───────────────────────────────────────────────────────────

def label_generator(attribution: str, confidence: float, runner_up: dict, label_variant: str) -> dict:
    """
    Maps confidence score to exact label text per planning.md spec.
    Three variants: high_confidence / moderate_confidence / low_confidence.
    """
    label   = attribution.capitalize()
    score   = round(confidence * 100)
    action_appeal = "If this classification is incorrect, you can submit an appeal below."

    if label_variant == "high_confidence":
        return {
            "headline": label,
            "body": (
                f"This text describes a {attribution} meal. Our system analyzed the food "
                f"vocabulary and meal context with {score}% confidence."
            ),
            "action": action_appeal,
        }

    if label_variant == "moderate_confidence":
        ru_label = runner_up["label"].capitalize()
        ru_score = round(runner_up["confidence"] * 100)
        return {
            "headline": f"Likely {label}",
            "body": (
                f"This text most likely describes a {attribution} meal ({score}% confidence), "
                f"though it also shares characteristics with {ru_label} ({ru_score}%)."
            ),
            "action": action_appeal,
        }

    # low_confidence
    return {
        "headline": "Unclear",
        "body": (
            f"Our system could not confidently classify this meal. The top result is "
            f"{label} ({score}%), but the signals show mixed evidence."
        ),
        "action": "If you know what type of meal this describes, you can submit an appeal with the correct label.",
    }

# ── Routes ────────────────────────────────────────────────────────────────────

@app.route("/")
def home():
    return "Provenance Guard is running."


@app.route("/submit", methods=["POST"])
@limiter.limit("10 per minute; 100 per day")
def submit():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Request body must be JSON."}), 400

    text       = data.get("text", "").strip()
    creator_id = data.get("creator_id", "").strip()

    if not text:
        return jsonify({"error": "text is required."}), 400
    if not creator_id:
        return jsonify({"error": "creator_id is required."}), 400
    if len(text.split()) > 500:
        return jsonify({"error": "text exceeds 500 words — submit a single meal description."}), 400

    content_id  = str(uuid.uuid4())
    word_count  = len(text.split())

    keyword_dist = keyword_analyzer(text)
    llm_dist     = llm_classifier(text)
    score        = confidence_scorer(keyword_dist, llm_dist, word_count)

    attribution   = score["predicted_label"]
    confidence    = score["confidence"]
    label_variant = score["label_variant"]
    runner_up     = score["runner_up"]

    label = label_generator(attribution, confidence, runner_up, label_variant)

    log_event({
        "content_id":    content_id,
        "creator_id":    creator_id,
        "text":          text,
        "attribution":   attribution,
        "confidence":    confidence,
        "keyword_score": keyword_dist[attribution],
        "keyword_dist":  keyword_dist,
        "llm_score":     llm_dist[attribution],
        "llm_dist":      {k: llm_dist[k] for k in ("breakfast", "lunch", "dinner", "snack")},
        "llm_reasoning": llm_dist["reasoning"],
        "label_variant": label_variant,
        "runner_up":     runner_up,
        "short_text":    score["short_text"],
        "status":        "classified",
        "appeals":       [],
    })

    return jsonify({
        "content_id":    content_id,
        "attribution":   attribution,
        "confidence":    confidence,
        "label_variant": label_variant,
        "label":         label,
        "runner_up":     runner_up,
        "signals": {
            "keyword":        keyword_dist,
            "llm_classifier": {k: llm_dist[k] for k in ("breakfast", "lunch", "dinner", "snack")},
        },
    })


@app.route("/appeal", methods=["POST"])
def appeal():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Request body must be JSON."}), 400

    content_id = data.get("content_id", "").strip()
    reasoning  = (data.get("creator_reasoning") or data.get("reasoning") or "").strip()

    if not content_id:
        return jsonify({"error": "content_id is required."}), 400
    if len(reasoning) < 10:
        return jsonify({"error": "creator_reasoning must be at least 10 characters."}), 400

    try:
        with open(LOG_PATH) as f:
            entries = [json.loads(line) for line in f if line.strip()]
    except FileNotFoundError:
        return jsonify({"error": "Log file missing."}), 500

    found = False
    for entry in entries:
        if entry["content_id"] == content_id:
            entry["status"] = "under_review"
            if not isinstance(entry.get("appeals"), list):
                entry["appeals"] = []
            appeal_id        = str(uuid.uuid4())
            appeal_timestamp = datetime.now(timezone.utc).isoformat()
            entry["appeals"].append({
                "appeal_id": appeal_id,
                "timestamp": appeal_timestamp,
                "reasoning": reasoning,
            })
            found = True
            break

    if not found:
        return jsonify({"error": f"content_id '{content_id}' not found."}), 404

    with open(LOG_PATH, "w") as f:
        for entry in entries:
            f.write(json.dumps(entry) + "\n")

    return jsonify({
        "appeal_id":  appeal_id,
        "content_id": content_id,
        "status":     "under_review",
        "message":    "Your appeal has been received and logged. A reviewer will examine your case.",
    })


@app.route("/log", methods=["GET"])
def get_log():
    return jsonify({"entries": read_log()})


if __name__ == "__main__":
    app.run(port=5000, debug=True)
