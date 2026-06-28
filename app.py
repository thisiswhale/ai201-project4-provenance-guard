import uuid
import json
from datetime import datetime, timezone

from flask import Flask, request, jsonify
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

from signals import (
    keyword_analyzer, llm_classifier, temporal_analyzer,
    confidence_scorer, VALID_LABELS,
)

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

def _load_all_entries():
    try:
        with open(LOG_PATH) as f:
            return [json.loads(line) for line in f if line.strip()]
    except FileNotFoundError:
        return []

def _save_all_entries(entries):
    with open(LOG_PATH, "w") as f:
        for entry in entries:
            f.write(json.dumps(entry) + "\n")

def _find_entry(entries, content_id):
    for e in entries:
        if e["content_id"] == content_id:
            return e
    return None

# ── Label generator ───────────────────────────────────────────────────────────

def label_generator(attribution, confidence, runner_up, label_variant):
    label   = attribution.capitalize()
    score   = round(confidence * 100)
    appeal  = "If this classification is incorrect, you can submit an appeal below."

    if label_variant == "high_confidence":
        return {
            "headline": label,
            "body": (
                f"This text describes a {attribution} meal. Our system analyzed the food "
                f"vocabulary and meal context with {score}% confidence."
            ),
            "action": appeal,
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
            "action": appeal,
        }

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

    content_id = str(uuid.uuid4())
    word_count = len(text.split())

    keyword_dist  = keyword_analyzer(text)
    llm_dist      = llm_classifier(text)
    temporal_dist = temporal_analyzer(text)
    score         = confidence_scorer(keyword_dist, llm_dist, temporal_dist, word_count)

    attribution   = score["predicted_label"]
    confidence    = score["confidence"]
    label_variant = score["label_variant"]
    runner_up     = score["runner_up"]

    label = label_generator(attribution, confidence, runner_up, label_variant)

    llm_dist_clean = {k: llm_dist[k] for k in ("breakfast", "lunch", "dinner", "snack")}

    log_event({
        "content_id":      content_id,
        "creator_id":      creator_id,
        "text":            text,
        "attribution":     attribution,
        "confidence":      confidence,
        "keyword_score":   keyword_dist[attribution],
        "keyword_dist":    keyword_dist,
        "llm_score":       llm_dist[attribution],
        "llm_dist":        llm_dist_clean,
        "llm_reasoning":   llm_dist["reasoning"],
        "temporal_score":  temporal_dist[attribution],
        "temporal_dist":   temporal_dist,
        "temporal_active": score["temporal_active"],
        "label_variant":   label_variant,
        "runner_up":       runner_up,
        "short_text":      score["short_text"],
        "status":          "classified",
        "appeals":         [],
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
            "llm_classifier": llm_dist_clean,
            "temporal":       {**temporal_dist, "active": score["temporal_active"]},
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

    entries = _load_all_entries()
    entry   = _find_entry(entries, content_id)
    if not entry:
        return jsonify({"error": f"content_id '{content_id}' not found."}), 404

    appeal_id = str(uuid.uuid4())
    entry["status"] = "under_review"
    if not isinstance(entry.get("appeals"), list):
        entry["appeals"] = []
    entry["appeals"].append({
        "appeal_id": appeal_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "reasoning": reasoning,
    })
    _save_all_entries(entries)

    return jsonify({
        "appeal_id":  appeal_id,
        "content_id": content_id,
        "status":     "under_review",
        "message":    "Your appeal has been received and logged. A reviewer will examine your case.",
    })


# ── Analytics dashboard ───────────────────────────────────────────────────────

@app.route("/analytics", methods=["GET"])
def analytics():
    entries = _load_all_entries()
    total   = len(entries)

    patterns     = {"breakfast": 0, "lunch": 0, "dinner": 0, "snack": 0}
    under_review = 0
    decided      = 0
    agree        = 0
    disagree     = 0
    by_variant   = {
        "high_confidence":    {"agree": 0, "disagree": 0},
        "moderate_confidence": {"agree": 0, "disagree": 0},
        "low_confidence":     {"agree": 0, "disagree": 0},
    }

    for e in entries:
        attr = e.get("attribution")
        if attr in patterns:
            patterns[attr] += 1

        if e.get("status") == "under_review":
            under_review += 1
        else:
            decided += 1

        kd = e.get("keyword_dist", {})
        ld = e.get("llm_dist", {})
        if kd and ld:
            kw_top  = max(kd, key=kd.get)
            llm_top = max(ld, key=ld.get)
            variant = e.get("label_variant", "high_confidence")
            bv      = by_variant.setdefault(variant, {"agree": 0, "disagree": 0})
            if kw_top == llm_top:
                agree += 1
                bv["agree"] += 1
            else:
                disagree += 1
                bv["disagree"] += 1

    patterns["total"] = total
    appeal_rate_pct   = round(under_review / total * 100, 1) if total else 0
    agreement_rate    = round(agree / total * 100, 1) if total else 0

    return jsonify({
        "detection_patterns": patterns,
        "appeal_rate": {
            "total_submissions": total,
            "under_review":      under_review,
            "decided":           decided,
            "appeal_rate_pct":   appeal_rate_pct,
        },
        "signal_agreement": {
            "agree":              agree,
            "disagree":           disagree,
            "agreement_rate_pct": agreement_rate,
            "by_variant":         by_variant,
        },
        "computed_from": total,
    })


# ── Provenance certificate ────────────────────────────────────────────────────

@app.route("/verify/<content_id>", methods=["POST"])
def request_verification(content_id):
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Request body must be JSON."}), 400

    creator_id = data.get("creator_id", "").strip()
    evidence   = data.get("evidence", "").strip()

    if not creator_id:
        return jsonify({"error": "creator_id is required."}), 400
    if len(evidence) < 10:
        return jsonify({"error": "evidence must be at least 10 characters."}), 400

    entries = _load_all_entries()
    entry   = _find_entry(entries, content_id)
    if not entry:
        return jsonify({"error": f"content_id '{content_id}' not found."}), 404

    if entry.get("creator_id") != creator_id:
        return jsonify({"error": "Only the original creator can request verification."}), 403

    existing = entry.get("certificate")
    if existing and existing.get("status") in ("pending", "granted"):
        return jsonify({"error": "A certificate request already exists for this content."}), 409

    certificate_id = str(uuid.uuid4())
    entry["certificate"] = {
        "certificate_id": certificate_id,
        "status":         "pending",
        "requested_at":   datetime.now(timezone.utc).isoformat(),
        "evidence":       evidence,
        "granted_at":     None,
        "granted_by":     None,
        "reviewer_notes": None,
        "display_badge":  None,
    }
    _save_all_entries(entries)

    return jsonify({
        "certificate_id": certificate_id,
        "content_id":     content_id,
        "status":         "pending",
        "message":        "Your verification request has been received. A reviewer will examine your evidence.",
    })


@app.route("/verify/<content_id>/decision", methods=["POST"])
def verification_decision(content_id):
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Request body must be JSON."}), 400

    reviewer_id = data.get("reviewer_id", "").strip()
    decision    = data.get("decision", "").strip()
    notes       = data.get("notes", "").strip()

    if not reviewer_id:
        return jsonify({"error": "reviewer_id is required."}), 400
    if decision not in ("granted", "denied"):
        return jsonify({"error": "decision must be 'granted' or 'denied'."}), 400

    entries = _load_all_entries()
    entry   = _find_entry(entries, content_id)
    if not entry:
        return jsonify({"error": f"content_id '{content_id}' not found."}), 404

    cert = entry.get("certificate")
    if not cert:
        return jsonify({"error": "No pending certificate request for this content."}), 404
    if cert["status"] != "pending":
        return jsonify({"error": f"Certificate is already '{cert['status']}', not pending."}), 409

    now = datetime.now(timezone.utc).isoformat()
    cert["status"]         = decision
    cert["granted_at"]     = now if decision == "granted" else None
    cert["granted_by"]     = reviewer_id if decision == "granted" else None
    cert["reviewer_notes"] = notes or None
    cert["display_badge"]  = "Verified Human Authorship" if decision == "granted" else None
    _save_all_entries(entries)

    return jsonify({
        "certificate_id": cert["certificate_id"],
        "content_id":     content_id,
        "status":         decision,
        "display_badge":  cert["display_badge"],
    })


@app.route("/certificate/<content_id>", methods=["GET"])
def get_certificate(content_id):
    entries = _load_all_entries()
    entry   = _find_entry(entries, content_id)
    if not entry:
        return jsonify({"error": f"content_id '{content_id}' not found."}), 404
    cert = entry.get("certificate")
    if not cert:
        return jsonify({"error": "No certificate found for this content."}), 404
    return jsonify(cert)


@app.route("/log", methods=["GET"])
def get_log():
    return jsonify({"entries": read_log()})


if __name__ == "__main__":
    app.run(port=5000, debug=True)
