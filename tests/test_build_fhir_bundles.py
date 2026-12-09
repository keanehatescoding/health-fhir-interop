"""Regression tests for deterministic Patient.link output in
matching/build_fhir_bundles.py.

build_fhir_bundles.main() collects possible-match pairs into sets of person
ids, so the order in which linked patients are visited depends on
PYTHONHASHSEED. CI regenerates the whole pipeline and requires the output to
match what is committed byte-for-byte; with more than one flagged pair for a
patient, an unsorted link list makes that drift check fail intermittently.
"""
import csv
import json

from matching import build_fhir_bundles
from matching.build_fhir_bundles import build_patient


def member():
    return [{
        "source": "nhif", "key": "N1", "name": "Grace Wanjiru Njeri",
        "dob": "1990-05-14", "phone": "0722100001", "national_id": "23456789",
    }]


def link_refs(patient):
    return [link.other.reference for link in patient.link]


def test_patient_links_are_sorted_in_the_order_given():
    ids = ["p-ccc", "p-aaa", "p-bbb"]
    patient = build_patient("p1", member(), "23456789", ids)
    assert link_refs(patient) == ["Patient/p-aaa", "Patient/p-bbb", "Patient/p-ccc"]


def test_patient_links_are_sorted_when_source_is_a_set():
    ids = {"p-ccc", "p-aaa", "p-bbb"}
    patient = build_patient("p1", member(), "23456789", ids)
    assert link_refs(patient) == ["Patient/p-aaa", "Patient/p-bbb", "Patient/p-ccc"]


def test_patient_without_links_has_no_link_element():
    patient = build_patient("p1", member(), "23456789", None)
    assert patient.link is None


def test_facility_c_first_visit_reuses_legacy_resource_id():
    """A store populated by the pre-visit-index revision holds Facility C
    resources under the patient_code-only id. The first visit must keep
    that id so re-importing into the reused store updates it in place
    instead of duplicating the visit; later visits get indexed ids."""
    legacy_encounter = build_fhir_bundles.resource_id("encounter", "facility_c", "CLX-1")
    legacy_condition = build_fhir_bundles.resource_id("condition", "facility_c", "CLX-1")
    assert build_fhir_bundles.facility_c_resource_id("encounter", "CLX-1", 0) == legacy_encounter
    assert build_fhir_bundles.facility_c_resource_id("condition", "CLX-1", 0) == legacy_condition
    assert build_fhir_bundles.facility_c_resource_id("encounter", "CLX-1", 1) == \
        build_fhir_bundles.resource_id("encounter", "facility_c", "CLX-1", "1")
    assert build_fhir_bundles.facility_c_resource_id("condition", "CLX-1", 1) == \
        build_fhir_bundles.resource_id("condition", "facility_c", "CLX-1", "1")


def test_facility_c_patient_with_multiple_visits_gets_unique_resource_ids(tmp_path, monkeypatch):
    """Two Facility C rows for the same patient are two visits. Their
    Encounter/Condition ids must differ -- identical ids would collide on
    HealthLake import and silently drop one visit from the timeline (NHIF
    avoids this via claim_id, Facility B via visit index)."""
    data_dir = tmp_path / "data"
    raw_dir = data_dir / "raw"
    raw_dir.mkdir(parents=True)
    monkeypatch.setattr(build_fhir_bundles, "DATA_DIR", data_dir)
    monkeypatch.setattr(build_fhir_bundles, "RAW_DIR", raw_dir)
    monkeypatch.setattr(build_fhir_bundles, "OUT_DIR", data_dir / "fhir_ready")

    with (raw_dir / "nhif_claims.csv").open("w", newline="") as f:
        csv.writer(f).writerow(
            ["nhif_member_no", "national_id", "full_name", "dob", "phone", "claim_id",
             "facility_name", "service_date", "diagnosis_code", "procedure_desc",
             "amount_kes", "claim_status", "consent_to_share"])
    (raw_dir / "facility_b_akuh.json").write_text("[]")
    (raw_dir / "facility_c_clinic.txt").write_text(
        "patient_code|full_name|dob|phone|visit_date|diagnosis_text|consent\n"
        "CLX-1|Grace Wanjiru|14/05/1990|0722-100-001|2025-01-08|First visit|permit\n"
        "CLX-1|Grace Wanjiru|14/05/1990|0722-100-001|2025-03-01|Second visit|permit\n"
    )
    (data_dir / "patient_clusters.json").write_text(json.dumps({
        "clusters": [{
            "person_id": "p1",
            "members": [{"source": "facility_c", "key": "CLX-1", "name": "Grace Wanjiru",
                         "dob": "14/05/1990", "phone": "0722-100-001", "national_id": None}],
        }],
        "possible_links": [],
    }))

    build_fhir_bundles.main()

    out_dir = data_dir / "fhir_ready"
    encounters = [json.loads(line) for line in (out_dir / "Encounter.ndjson").read_text().splitlines()]
    conditions = [json.loads(line) for line in (out_dir / "Condition.ndjson").read_text().splitlines()]
    assert len(encounters) == 2
    assert len({e["id"] for e in encounters}) == 2
    assert len(conditions) == 2
    assert len({c["id"] for c in conditions}) == 2
    assert {c["encounter"]["reference"] for c in conditions} == {
        f"Encounter/{e['id']}" for e in encounters}
    assert {c["code"]["text"] for c in conditions} == {"First visit", "Second visit"}
    # First visit keeps the legacy patient_code-only id already in stores
    # from the earlier revision; the repeat visit gets the indexed id.
    assert encounters[0]["id"] == build_fhir_bundles.resource_id("encounter", "facility_c", "CLX-1")
    assert conditions[0]["id"] == build_fhir_bundles.resource_id("condition", "facility_c", "CLX-1")
