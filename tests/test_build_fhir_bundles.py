"""Regression tests for deterministic Patient.link output in
matching/build_fhir_bundles.py.

build_fhir_bundles.main() collects possible-match pairs into sets of person
ids, so the order in which linked patients are visited depends on
PYTHONHASHSEED. CI regenerates the whole pipeline and requires the output to
match what is committed byte-for-byte; with more than one flagged pair for a
patient, an unsorted link list makes that drift check fail intermittently.
"""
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
