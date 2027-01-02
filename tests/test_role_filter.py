"""Unit tests for query_api.healthlake_query.apply_role_filter -- the
role-based access gate that restricts the unified record to the FHIR
resource types the viewing actor's role is scoped to see. Like the consent
filter, a regression here is a privacy bug: the properties pinned below are
that scoped roles only see their allowed types, that Patient and Consent are
always visible, and that an unrecognized actor fails closed rather than open."""
from query_api.healthlake_query import DEFAULT_ROLE_SCOPE, ROLE_SCOPES, apply_role_filter


def resource(resource_type):
    return {"resourceType": resource_type, "subject": {"reference": "Patient/p1"}}


def bundle(*resources):
    return {"resourceType": "Bundle", "type": "searchset", "total": len(resources),
            "entry": [{"resource": r} for r in resources]}


def full_record():
    return bundle(
        {"resourceType": "Patient", "id": "p1"},
        resource("Consent"),
        resource("Encounter"),
        resource("Encounter"),
        resource("Condition"),
        resource("Observation"),
        resource("Observation"),
        resource("Observation"),
        resource("MedicationRequest"),
        resource("Claim"),
        resource("FamilyMemberHistory"),
        resource("RiskAssessment"),
    )


def kept_types(filtered):
    return [e["resource"]["resourceType"] for e in filtered["entry"]]


def test_unrestricted_role_sees_everything_and_hides_nothing():
    b = full_record()

    filtered, hidden = apply_role_filter(b, "Data Steward (MPI review)")

    assert kept_types(filtered) == kept_types(b)
    assert hidden == []


def test_scoped_role_sees_only_its_resource_types():
    filtered, hidden = apply_role_filter(full_record(), "NHIF Claims Officer")

    assert sorted(set(kept_types(filtered))) == ["Claim", "Consent", "Encounter", "Patient"]
    assert kept_types(filtered).count("Encounter") == 2
    assert filtered["total"] == len(filtered["entry"])


def test_scoped_role_reports_hidden_types_with_counts_sorted_by_type():
    _, hidden = apply_role_filter(full_record(), "NHIF Claims Officer")

    assert hidden == [
        {"resource_type": "Condition", "count": 1},
        {"resource_type": "FamilyMemberHistory", "count": 1},
        {"resource_type": "MedicationRequest", "count": 1},
        {"resource_type": "Observation", "count": 3},
        {"resource_type": "RiskAssessment", "count": 1},
    ]


def test_unknown_actor_fails_closed_to_patient_and_consent_only():
    filtered, hidden = apply_role_filter(full_record(), "Someone Not In The Role Map")

    assert sorted(set(kept_types(filtered))) == ["Consent", "Patient"]
    assert {h["resource_type"] for h in hidden} == {
        "Encounter", "Condition", "Observation", "MedicationRequest", "Claim",
        "FamilyMemberHistory", "RiskAssessment",
    }


def test_every_scoped_role_and_the_default_can_see_patient_and_consent():
    scopes = [s for s in ROLE_SCOPES.values() if s is not None] + [DEFAULT_ROLE_SCOPE]
    for scope in scopes:
        assert {"Patient", "Consent"} <= scope


def test_empty_bundle_returns_empty_bundle_and_nothing_hidden():
    filtered, hidden = apply_role_filter(bundle(), "Facility C Nurse")

    assert filtered["entry"] == []
    assert hidden == []
