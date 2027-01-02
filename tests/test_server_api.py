"""Integration tests for demo_ui/server.py's read-only API routes, run
against the actual committed data/ pipeline output -- the same output the
CI drift-check (.github/workflows/validate-bundles.yml) proves is
reproducible from data_gen/generate_synthetic_data.py onward. These tests
pin the aggregate numbers DEMO.md tells presenters to say out loud, so a
pipeline or aggregation regression fails loudly instead of surfacing as a
wrong number mid-pitch.

Deliberately does NOT exercise POST /api/review-decisions here: that route
rebuilds and overwrites data/patient_clusters.json and data/fhir_ready/*
in place, which would mutate committed repository files as a side effect of
running the test suite. matching/test coverage for the underlying decision
logic lives in test_match_patients.py and test_review_decisions.py instead.
"""
import pytest

from audit import audit_log
from demo_ui import server


@pytest.fixture(autouse=True)
def isolated_audit_log(tmp_path, monkeypatch):
    """/after and /audit write real AuditEvents; keep them out of the
    gitignored-but-shared data/audit_log.ndjson so test runs don't pollute it."""
    monkeypatch.setattr(audit_log, "AUDIT_LOG_PATH", tmp_path / "audit_log.ndjson")


@pytest.fixture
def client():
    server.app.testing = True
    return server.app.test_client()


def test_list_patients_returns_nine_synthetic_people(client):
    people = client.get("/api/patients").get_json()
    assert len(people) == 9
    assert all({"person_id", "display_name", "sources", "flagged_for_review"} <= p.keys() for p in people)


def test_list_patients_sorted_multi_source_first(client):
    people = client.get("/api/patients").get_json()
    source_counts = [len(p["sources"]) for p in people]
    assert source_counts == sorted(source_counts, reverse=True)


def test_before_view_returns_records_and_links_for_hero_patient(client):
    people = client.get("/api/patients").get_json()
    hero = next(p for p in people if p["display_name"] == "Grace Wanjiru Njeri")
    before = client.get(f"/api/patients/{hero['person_id']}/before").get_json()
    assert len(before["records"]) == 3
    assert {r["source"] for r in before["records"]} == {
        "NHIF (national insurer)",
        "Facility B - AKUH-style private hospital",
        "Facility C - independent clinic (no national ID captured)",
    }


def test_before_view_unknown_person_is_404(client):
    resp = client.get("/api/patients/does-not-exist/before")
    assert resp.status_code == 404


def test_after_view_unknown_person_is_404_and_does_not_log_audit(client):
    resp = client.get(
        "/api/patients/does-not-exist/after",
        headers={"X-Demo-Actor": "Data Steward (MPI review)"},
    )
    assert resp.status_code == 404
    assert resp.get_json() == {"error": "not found"}
    # the whole isolated log, not just this ID's trail: no event under any ID
    log = audit_log.AUDIT_LOG_PATH
    assert not log.exists() or log.read_text().strip() == ""


def test_audit_view_unknown_person_is_404(client):
    resp = client.get("/api/patients/does-not-exist/audit")
    assert resp.status_code == 404
    assert resp.get_json() == {"error": "not found"}


def test_audit_view_unknown_person_with_events_is_404(client):
    audit_log.record_view("does-not-exist", "Data Steward (MPI review)", [])
    resp = client.get("/api/patients/does-not-exist/audit")
    assert resp.status_code == 404
    assert resp.get_json() == {"error": "not found"}


def test_audit_view_cluster_store_failure_returns_500_not_404(monkeypatch):
    audit_log.record_view("some-patient", "Data Steward (MPI review)", [])
    monkeypatch.setattr(server.app, "testing", False)
    monkeypatch.setattr(server, "load_clusters", lambda: (_ for _ in ()).throw(FileNotFoundError("missing")))
    resp = server.app.test_client().get("/api/patients/some-patient/audit")
    assert resp.status_code == 500


def test_audit_view_keeps_history_reachable_after_merge(client, monkeypatch):
    clusters = server.load_clusters()
    clusters = {
        **clusters,
        "clusters": clusters["clusters"] + [{"person_id": "p_new", "members": []}],
        "merge_history": {"p_old_a": "p_new", "p_old_b": "p_new"},
    }
    monkeypatch.setattr(server, "load_clusters", lambda: clusters)

    view_a = audit_log.record_view("p_old_a", "Data Steward (MPI review)", [])
    view_b = audit_log.record_view("p_old_b", "Facility B Physician", [])
    view_new = audit_log.record_view("p_new", "NHIF Claims Officer", [])
    decision = audit_log.record_review_decision(
        ["p_old_a", "p_old_b", "p_new"], "Data Steward (MPI review)", "approve"
    )
    expected_ids = {e["id"] for e in (view_a, view_b, view_new, decision)}

    trail = client.get("/api/patients/p_new/audit").get_json()
    refs = {ref for e in trail for ref in (ent["what"]["reference"] for ent in e["entity"])}
    assert "Patient/p_old_a" in refs
    assert "Patient/p_old_b" in refs
    assert "Patient/p_new" in refs
    assert {e["id"] for e in trail} == expected_ids

    for old_id in ("p_old_a", "p_old_b"):
        resp = client.get(f"/api/patients/{old_id}/audit")
        assert resp.status_code == 200
        old_trail = resp.get_json()
        assert len(old_trail) == len(trail)
        assert {e["id"] for e in old_trail} == expected_ids


def test_after_view_unifies_identifiers_and_logs_audit_event(client):
    people = client.get("/api/patients").get_json()
    hero = next(p for p in people if p["display_name"] == "Grace Wanjiru Njeri")
    resp = client.get(
        f"/api/patients/{hero['person_id']}/after",
        headers={"X-Demo-Actor": "Data Steward (MPI review)"},
    )
    body = resp.get_json()
    patient_resource = next(e["resource"] for e in body["bundle"]["entry"] if e["resource"]["resourceType"] == "Patient")
    assert len(patient_resource["identifier"]) >= 3

    trail = client.get(f"/api/patients/{hero['person_id']}/audit").get_json()
    assert any(e["action"] == "R" and e["agent"][0]["who"]["display"] == "Data Steward (MPI review)" for e in trail)


def test_after_view_withholds_denied_source_for_susan(client):
    people = client.get("/api/patients").get_json()
    susan = next(p for p in people if p["display_name"] == "Susan Nyambura Kariuki")
    body = client.get(
        f"/api/patients/{susan['person_id']}/after",
        headers={"X-Demo-Actor": "Facility B Physician"},
    ).get_json()
    assert body["withheld"]
    assert body["withheld"][0]["organization"] == "Facility B - AKUH-style private hospital"


def test_dashboard_matches_known_synthetic_dataset_shape(client):
    d = client.get("/api/dashboard").get_json()
    assert d["total_people"] == 9
    assert d["multi_source_people"] == 5
    assert d["single_source_people"] == 4
    assert d["pending_review"] == 1
    assert d["risk_flagged_people"] == 3
    assert len(d["consent_denials"]) == 1
    assert d["consent_denials"][0]["display_name"] == "Susan Nyambura Kariuki"


def test_review_decision_rejects_invalid_json(client):
    resp = client.post("/api/review-decisions", data="not json", content_type="application/json")
    assert resp.status_code == 400
    assert resp.get_json() == {"error": "invalid JSON body"}


def test_review_decision_rejects_missing_person_ids(client):
    resp = client.post("/api/review-decisions", json={"decision": "approve", "person_id_a": "p1"})
    assert resp.status_code == 400
    assert resp.get_json() == {"error": "person_id_b is required"}


def test_review_decision_rejects_invalid_decision(client):
    resp = client.post("/api/review-decisions", json={"person_id_a": "p1", "person_id_b": "p2", "decision": "maybe"})
    assert resp.status_code == 400
    assert resp.get_json() == {"error": "decision must be 'approve' or 'reject'"}


def test_before_view_raw_loader_keeps_every_facility_c_visit(tmp_path, monkeypatch):
    """A Facility C patient with two visits must keep both events in the
    "before" view; overwriting the per-key entry per row would silently
    drop all but the last visit."""
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    monkeypatch.setattr(server, "RAW_DIR", raw_dir)
    (raw_dir / "nhif_claims.csv").write_text(
        "nhif_member_no,national_id,full_name,dob,phone,claim_id,facility_name,"
        "service_date,diagnosis_code,procedure_desc,amount_kes,claim_status,consent_to_share\n"
    )
    (raw_dir / "facility_b_akuh.json").write_text("[]")
    (raw_dir / "facility_c_clinic.txt").write_text(
        "patient_code|full_name|dob|phone|visit_date|diagnosis_text|consent\n"
        "CLX-1|Grace Wanjiru|14/05/1990|0722-100-001|2025-01-08|First visit|permit\n"
        "CLX-1|Grace Wanjiru|14/05/1990|0722-100-001|2025-03-01|Second visit|permit\n"
    )

    entry = server.load_raw_by_key()[("facility_c", "CLX-1")]

    assert [e["label"] for e in entry["events"]] == ["First visit", "Second visit"]


def test_dashboard_risk_breakdown_covers_all_four_risk_rules(client):
    d = client.get("/api/dashboard").get_json()
    outcomes = {r["outcome"] for r in d["risk_breakdown"]}
    assert outcomes == {
        "Type 2 diabetes mellitus",
        "Essential hypertension",
        "Breast cancer",
        "Coronary artery disease",
    }
    assert sum(r["count"] for r in d["risk_breakdown"]) >= d["risk_flagged_people"]


def test_after_view_scoped_role_hides_out_of_scope_types_and_audits_it(client):
    people = client.get("/api/patients").get_json()
    hero = next(p for p in people if p["display_name"] == "Grace Wanjiru Njeri")
    d = client.get(
        f"/api/patients/{hero['person_id']}/after",
        headers={"X-Demo-Actor": "NHIF Claims Officer"},
    ).get_json()

    kept_types = {e["resource"]["resourceType"] for e in d["bundle"]["entry"]}
    assert kept_types <= {"Patient", "Consent", "Encounter", "Claim"}
    assert {"Patient", "Encounter", "Claim"} <= kept_types
    hidden_types = {h["resource_type"] for h in d["role_hidden"]}
    assert "Condition" in hidden_types
    assert not hidden_types & kept_types

    trail = audit_log.get_trail(hero["person_id"])
    assert any("NHIF Claims Officer's role scope" in e["entity"][0]["description"] for e in trail)


def test_after_view_unknown_actor_sees_only_patient_and_consent(client):
    people = client.get("/api/patients").get_json()
    hero = next(p for p in people if p["display_name"] == "Grace Wanjiru Njeri")
    d = client.get(f"/api/patients/{hero['person_id']}/after").get_json()

    assert {e["resource"]["resourceType"] for e in d["bundle"]["entry"]} == {"Patient", "Consent"}


def test_after_view_unrestricted_role_hides_nothing(client):
    people = client.get("/api/patients").get_json()
    hero = next(p for p in people if p["display_name"] == "Grace Wanjiru Njeri")
    d = client.get(
        f"/api/patients/{hero['person_id']}/after",
        headers={"X-Demo-Actor": "Data Steward (MPI review)"},
    ).get_json()

    assert d["role_hidden"] == []
