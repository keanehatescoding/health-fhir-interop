"""Minimal Flask backend for the demo UI.

Serves:
  GET  /api/patients             -> list of resolved people (for the picker)
  GET  /api/patients/<id>/before -> raw siloed records for that person, as they
                                     exist in each original source (mismatched
                                     ID schemes, on purpose), plus any pending
                                     or already-reviewed "possible match" links
  GET  /api/patients/<id>/after  -> the unified timeline from the query layer
                                     (query_api.healthlake_query), mock or real
                                     depending on HEALTHLAKE_MODE; also logs a
                                     FHIR AuditEvent for this view
  GET  /api/patients/<id>/audit  -> that person's audit trail (who viewed the
                                     unified record and when, plus any review
                                     decisions made about them)
  GET  /api/dashboard            -> population-level aggregates across all
                                     resolved people (matching, consent, risk)
  POST /api/review-decisions     -> approve (merge) or reject (keep separate)
                                     a flagged pair; rebuilds the whole
                                     matching+FHIR pipeline in-process so the
                                     decision is reflected immediately, and
                                     logs a FHIR AuditEvent for the decision
  GET  /                         -> the static demo page

"Who did this" comes from the X-Demo-Actor header the UI's "Viewing as"
selector sends -- there's no real auth in this demo, but every view/decision
is still attributable and logged, which is the property that matters for a
health-data audit trail.

Run: python -m demo_ui.server
"""
import csv
import json
import os
import pathlib

from flask import Flask, jsonify, request, send_from_directory

from audit import audit_log
from matching.rebuild import rebuild
from matching.review_decisions import load as load_review_decisions
from matching.review_decisions import save_decision
from query_api.healthlake_query import apply_consent_filter, get_patient_everything

ROOT = pathlib.Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
RAW_DIR = DATA_DIR / "raw"
FHIR_READY_DIR = DATA_DIR / "fhir_ready"
STATIC_DIR = pathlib.Path(__file__).resolve().parent / "static"

app = Flask(__name__, static_folder=None)


def load_clusters():
    return json.loads((DATA_DIR / "patient_clusters.json").read_text())


def load_fhir(resource_type):
    path = FHIR_READY_DIR / f"{resource_type}.ndjson"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def load_raw_by_key():
    raw = {}
    with (RAW_DIR / "nhif_claims.csv").open() as f:
        for row in csv.DictReader(f):
            key = ("nhif", row["nhif_member_no"])
            entry = raw.setdefault(key, {
                "source": "NHIF (national insurer)",
                "identity": {k: row[k] for k in ("nhif_member_no", "national_id", "full_name", "dob", "phone")},
                "consent": row["consent_to_share"],
                "events": [],
            })
            entry["events"].append({
                "date": row["service_date"], "label": row["procedure_desc"],
                "detail": f"Claim {row['claim_id']} · KES {row['amount_kes']} · {row['claim_status']}",
            })

    facb = json.loads((RAW_DIR / "facility_b_akuh.json").read_text())
    for p in facb:
        d = p["demographics"]
        raw[("facility_b", p["mrn"])] = {
            "source": "Facility B - AKUH-style private hospital",
            "identity": {"mrn": p["mrn"], "national_id": d.get("nationalIdNumber"),
                         "name": d["name"], "dob": d["dateOfBirth"], "phone": d["contactPhone"]},
            "consent": d["consentToShare"],
            "events": [
                {"date": v["visitDate"], "label": v["diagnosis"]["text"], "detail": v["notes"]}
                for v in p["visits"]
            ],
        }

    with (RAW_DIR / "facility_c_clinic.txt").open() as f:
        for row in csv.DictReader(f, delimiter="|"):
            # One row per visit: a patient with several visits keeps every
            # event (like the NHIF loader above), instead of each later row
            # overwriting the earlier ones.
            entry = raw.setdefault(("facility_c", row["patient_code"]), {
                "source": "Facility C - independent clinic (no national ID captured)",
                "identity": {"patient_code": row["patient_code"], "name": row["full_name"],
                             "dob": row["dob"], "phone": row["phone"]},
                "consent": row["consent"],
                "events": [],
            })
            entry["events"].append(
                {"date": row["visit_date"], "label": row["diagnosis_text"], "detail": ""})
    return raw


def _known_historical_person_id(person_id):
    # Historical merged-away IDs are only those that participated in a recorded
    # review decision (real cluster IDs from the UI), not arbitrary IDs.
    for decision in load_review_decisions():
        if person_id in (decision.get("person_id_a"), decision.get("person_id_b")):
            return True
    return False


@app.get("/api/patients")
def list_patients():
    clusters = load_clusters()
    review_ids = set()
    for link in clusters.get("possible_links", []):
        review_ids.add(link["person_id_a"])
        review_ids.add(link["person_id_b"])

    people = []
    for c in clusters["clusters"]:
        people.append({
            "person_id": c["person_id"],
            "display_name": c["members"][0]["name"],
            "sources": sorted({m["source"] for m in c["members"]}),
            "flagged_for_review": c["person_id"] in review_ids,
        })
    people.sort(key=lambda p: (-len(p["sources"]), p["display_name"]))
    return jsonify(people)


@app.get("/api/patients/<person_id>/before")
def patient_before(person_id):
    clusters = load_clusters()
    raw_by_key = load_raw_by_key()
    cluster = next((c for c in clusters["clusters"] if c["person_id"] == person_id), None)
    if not cluster:
        return jsonify({"error": "not found"}), 404

    records = [raw_by_key[(m["source"], m["key"])] for m in cluster["members"]]

    def links_for(pool):
        return [
            {"person_id_a": l["person_id_a"], "person_id_b": l["person_id_b"],
             "other_person_id": (l["person_id_b"] if l["person_id_a"] == person_id else l["person_id_a"]),
             "score": l["score"]}
            for l in clusters.get(pool, [])
            if person_id in (l["person_id_a"], l["person_id_b"])
        ]

    return jsonify({
        "records": records,
        "possible_links": links_for("possible_links"),
        "reviewed_links": links_for("reviewed_links"),
    })


@app.post("/api/review-decisions")
def review_decision():
    data = request.get_json(force=True)
    person_id_a, person_id_b, decision = data["person_id_a"], data["person_id_b"], data["decision"]
    actor = request.headers.get("X-Demo-Actor", "Unknown viewer")

    # figure out where person_id_a's records end up after the merge, so the
    # frontend can reselect the right (possibly new, merged) person_id
    clusters_before = load_clusters()
    known_ids = {c["person_id"] for c in clusters_before["clusters"]}
    if person_id_a not in known_ids or person_id_b not in known_ids:
        existing = next(
            (d for d in load_review_decisions()
             if frozenset((d.get("person_id_a"), d.get("person_id_b"))) == frozenset((person_id_a, person_id_b))),
            None,
        )
        # Allow reversal of an approved merge after rebuild removed the original
        # cluster IDs; reject unrelated unknown IDs.
        if not (existing and existing.get("decision") == "approve" and decision == "reject"):
            return jsonify({"error": "not found"}), 404
    cluster_a = next((c for c in clusters_before["clusters"] if c["person_id"] == person_id_a), None)
    member_keys = {(m["source"], m["key"]) for m in (cluster_a["members"] if cluster_a else [])}

    save_decision(person_id_a, person_id_b, decision)
    rebuild()

    new_person_id = person_id_a
    if decision == "approve":
        clusters_after = load_clusters()
        for c in clusters_after["clusters"]:
            if any((m["source"], m["key"]) in member_keys for m in c["members"]):
                new_person_id = c["person_id"]
                break

    # log against both pre-decision ids and (if merged) the resulting
    # canonical id, so the decision shows up in whichever id gets viewed next
    audit_ids = {person_id_a, person_id_b, new_person_id}
    audit_log.record_review_decision(list(audit_ids), actor, decision)

    return jsonify({"decision": decision, "person_id": new_person_id})


@app.get("/api/patients/<person_id>/after")
def patient_after(person_id):
    clusters = load_clusters()
    if not any(c["person_id"] == person_id for c in clusters["clusters"]):
        return jsonify({"error": "not found"}), 404

    actor = request.headers.get("X-Demo-Actor", "Unknown viewer")
    bundle = get_patient_everything(person_id)
    filtered_bundle, withheld = apply_consent_filter(bundle)
    audit_log.record_view(person_id, actor, withheld)
    return jsonify({"bundle": filtered_bundle, "withheld": withheld})


@app.get("/api/patients/<person_id>/audit")
def patient_audit(person_id):
    trail = audit_log.get_trail(person_id)
    if not trail:
        if not any(c["person_id"] == person_id for c in load_clusters()["clusters"]):
            return jsonify({"error": "not found"}), 404
        return jsonify(trail)

    # Non-empty trail: do not trust the trail alone. Validate against current
    # or historical (merged-away) patient identity.
    if _known_historical_person_id(person_id):
        return jsonify(trail)
    try:
        in_current = any(c["person_id"] == person_id for c in load_clusters()["clusters"])
    except (FileNotFoundError, json.JSONDecodeError, KeyError):
        in_current = False
    if in_current:
        return jsonify(trail)
    return jsonify({"error": "not found"}), 404


@app.get("/api/dashboard")
def dashboard():
    clusters_data = load_clusters()
    clusters = clusters_data["clusters"]
    people_by_id = {c["person_id"]: c for c in clusters}

    multi_source = sum(1 for c in clusters if len({m["source"] for m in c["members"]}) > 1)

    denials = []
    for consent in load_fhir("Consent"):
        if consent.get("provision", {}).get("type") != "deny":
            continue
        person_id = consent["patient"]["reference"].split("/")[-1]
        person = people_by_id.get(person_id)
        denials.append({
            "person_id": person_id,
            "display_name": person["members"][0]["name"] if person else person_id,
            "organization": consent["organization"][0]["display"],
        })

    risk_flagged_people = set()
    risk_counts = {}
    for ra in load_fhir("RiskAssessment"):
        risk_flagged_people.add(ra["subject"]["reference"].split("/")[-1])
        for prediction in ra.get("prediction", []):
            key = (prediction["outcome"]["text"], prediction["qualitativeRisk"]["coding"][0]["code"])
            risk_counts[key] = risk_counts.get(key, 0) + 1
    risk_breakdown = sorted(
        [{"outcome": outcome, "risk": risk, "count": count} for (outcome, risk), count in risk_counts.items()],
        key=lambda r: (-r["count"], r["outcome"]),
    )

    return jsonify({
        "total_people": len(clusters),
        "multi_source_people": multi_source,
        "single_source_people": len(clusters) - multi_source,
        "pending_review": len(clusters_data.get("possible_links", [])),
        "reviewed_matches": len(clusters_data.get("reviewed_links", [])),
        "consent_denials": denials,
        "risk_flagged_people": len(risk_flagged_people),
        "risk_breakdown": risk_breakdown,
    })


@app.get("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/<path:filename>")
def static_files(filename):
    return send_from_directory(STATIC_DIR, filename)


if __name__ == "__main__":
    # The Werkzeug debugger allows remote code execution; keep it opt-in for local use only.
    debug = os.environ.get("DEBUG", "").strip().lower() in ("1", "true", "yes")
    app.run(debug=debug, port=int(os.environ.get("PORT", "5000")))
