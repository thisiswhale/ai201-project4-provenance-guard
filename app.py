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

    text = data.get("text", "").strip()
    creator_id = data.get("creator_id", "").strip()

    if not text:
        return jsonify({"error": "text is required."}), 400
    if not creator_id:
        return jsonify({"error": "creator_id is required."}), 400
    if len(text.split()) > 500:
        return jsonify({"error": "text exceeds 500 words — submit a single meal description."}), 400

    content_id = str(uuid.uuid4())
    word_count  = len(text.split())

    keyword_dist = keyword_analyzer(text)
    llm_dist     = llm_classifier(text)
    score        = confidence_scorer(keyword_dist, llm_dist, word_count)

    attribution   = score["predicted_label"]
    confidence    = score["confidence"]
    label_variant = score["label_variant"]

    log_event({
        "content_id":   content_id,
        "creator_id":   creator_id,
        "text":         text,
        "attribution":  attribution,
        "confidence":   confidence,
        "keyword_score": keyword_dist[attribution],
        "keyword_dist": keyword_dist,
        "llm_score":    llm_dist[attribution],
        "llm_dist":     {k: llm_dist[k] for k in ("breakfast", "lunch", "dinner", "snack")},
        "llm_reasoning": llm_dist["reasoning"],
        "label_variant": label_variant,
        "runner_up":    score["runner_up"],
        "short_text":   score["short_text"],
        "status":       "classified",
        "appeals":      [],
    })

    return jsonify({
        "content_id":  content_id,
        "attribution": attribution,
        "confidence":  confidence,
        "label_variant": label_variant,
        "runner_up":   score["runner_up"],
        "signals": {
            "keyword":        keyword_dist,
            "llm_classifier": {k: llm_dist[k] for k in ("breakfast", "lunch", "dinner", "snack")},
        },
    })


@app.route("/appeal/<content_id>", methods=["POST"])
def appeal(content_id):
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Request body must be JSON."}), 400

    creator_id = data.get("creator_id", "").strip()
    reasoning = data.get("reasoning", "").strip()
    claimed_label = data.get("claimed_label", "").strip()

    # Placeholder — full implementation in M5.
    return jsonify({
        "appeal_id": str(uuid.uuid4()),
        "content_id": content_id,
        "status": "under_review",
        "message": "Your appeal has been received and logged. A reviewer will examine your case.",
    })


@app.route("/log", methods=["GET"])
def get_log():
    return jsonify({"entries": read_log()})


if __name__ == "__main__":
    app.run(port=5000, debug=True)
