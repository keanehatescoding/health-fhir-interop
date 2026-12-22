"""Unit tests for matching/match_patients.py's scoring and clustering logic --
the code that decides whether two records from different sources are the same
person, need human review, or are distinct. This is the part of the pipeline
the CI drift-check (.github/workflows/validate-bundles.yml) can't protect:
drift-check only proves a code change produces the SAME output as before, not
that the scoring is CORRECT. These tests pin the actual matching behavior."""
import uuid

from matching import match_patients
from matching.match_patients import (
    FUZZY_AUTO_LINK_THRESHOLD,
    FUZZY_REVIEW_THRESHOLD,
    PERSON_ID_NAMESPACE,
    IdentityRecord,
    UnionFind,
    apply_review_decisions,
    pair_score,
)


def rec(source, key, name, dob, phone, national_id=None):
    return IdentityRecord(source, key, name, dob, phone, national_id)


def test_pair_score_same_national_id_is_deterministic_full_match():
    a = rec("nhif", "N1", "Grace Wanjiru Njeri", "1990-05-14", "0722100001", "23456789")
    b = rec("facility_b", "F1", "Grace W. Njeri", "1990-05-14", "+254722100002", "234-56-789")
    method, score = pair_score(a, b)
    assert method == "deterministic"
    assert score == 1.0


def test_pair_score_conflicting_national_ids_are_distinct_despite_matching_other_fields():
    # Same phone, DOB and name would fuzzy-score 1.0, but two different
    # national IDs are the strongest signal either record carries. Stage 2
    # must not override it and merge two distinct people.
    a = rec("nhif", "N1", "Grace Wanjiru Njeri", "1990-05-14", "0722100001", "11111111")
    b = rec("facility_b", "F1", "Grace Wanjiru Njeri", "1990-05-14", "0722100001", "22222222")
    method, score = pair_score(a, b)
    assert method == "distinct"
    assert score < FUZZY_REVIEW_THRESHOLD


def test_match_keeps_conflicting_national_ids_in_separate_clusters(monkeypatch):
    a = rec("nhif", "N1", "Grace Wanjiru Njeri", "1990-05-14", "0722100001", "11111111")
    b = rec("facility_b", "F1", "Grace Wanjiru Njeri", "1990-05-14", "0722100001", "22222222")
    monkeypatch.setattr(match_patients, "load_nhif", lambda: [a])
    monkeypatch.setattr(match_patients, "load_facility_b", lambda: [b])
    monkeypatch.setattr(match_patients, "load_facility_c", list)
    monkeypatch.setattr(match_patients, "load_decisions_map", dict)

    result = match_patients.match()

    assert len(result["clusters"]) == 2
    assert all(len(c["members"]) == 1 for c in result["clusters"])
    assert result["possible_links"] == []


def test_match_keeps_conflicting_ids_apart_when_no_id_record_matches_both(monkeypatch):
    # A no-id record C fuzzy-matches both A and B, but A and B carry different
    # national IDs. C may join at most one of them; the other link must not
    # bridge the two IDs into a single cluster.
    a = rec("nhif", "N1", "Grace Wanjiru Njeri", "1990-05-14", "0722100001", "11111111")
    b = rec("facility_b", "F1", "Grace Wanjiru Njeri", "1990-05-14", "0722100001", "22222222")
    c = rec("facility_c", "C1", "Grace Wanjiru Njeri", "1990-05-14", "0722100001", None)
    monkeypatch.setattr(match_patients, "load_nhif", lambda: [a])
    monkeypatch.setattr(match_patients, "load_facility_b", lambda: [b])
    monkeypatch.setattr(match_patients, "load_facility_c", lambda: [c])
    monkeypatch.setattr(match_patients, "load_decisions_map", dict)

    result = match_patients.match()

    person_of = {}
    for cluster in result["clusters"]:
        for member in cluster["members"]:
            person_of[(member["source"], member["key"])] = cluster["person_id"]

    assert person_of[("nhif", "N1")] != person_of[("facility_b", "F1")]
    # C joins exactly one of the two ID-bearing records, never both.
    assert person_of[("facility_c", "C1")] in {
        person_of[("nhif", "N1")], person_of[("facility_b", "F1")],
    }
    assert len(result["clusters"]) == 2
    assert sorted(len(cluster["members"]) for cluster in result["clusters"]) == [1, 2]
    # The link that could not be applied is surfaced for human review.
    assert len(result["possible_links"]) == 1


def test_match_still_merges_equal_ids_through_no_id_record(monkeypatch):
    # The conflict guard must not block a no-id record from joining records
    # that share the same national ID.
    a = rec("nhif", "N1", "Grace Wanjiru Njeri", "1990-05-14", "0722100001", "23456789")
    b = rec("facility_b", "F1", "Grace Wanjiru Njeri", "1990-05-14", "0722100001", "234-56-789")
    c = rec("facility_c", "C1", "Grace Wanjiru Njeri", "1990-05-14", "0722100001", None)
    monkeypatch.setattr(match_patients, "load_nhif", lambda: [a])
    monkeypatch.setattr(match_patients, "load_facility_b", lambda: [b])
    monkeypatch.setattr(match_patients, "load_facility_c", lambda: [c])
    monkeypatch.setattr(match_patients, "load_decisions_map", dict)

    result = match_patients.match()

    assert len(result["clusters"]) == 1
    assert len(result["clusters"][0]["members"]) == 3
    assert result["possible_links"] == []


def test_pair_score_matching_phone_dob_name_is_auto_link():
    a = rec("nhif", "N1", "Grace Wanjiru Njeri", "1990-05-14", "0722100001")
    b = rec("facility_c", "C1", "Grace Wanjiru", "14/05/1990", "+254722100001")
    method, score = pair_score(a, b)
    assert method == "fuzzy"
    assert score >= FUZZY_AUTO_LINK_THRESHOLD


def test_pair_score_only_name_similarity_falls_below_review_band():
    a = rec("nhif", "N1", "Grace Wanjiru Njeri", "1990-05-14", "0722100001")
    b = rec("facility_c", "C1", "Grace Wanjiru Njeri", "1985-01-01", "0733999999")
    method, score = pair_score(a, b)
    assert method == "fuzzy"
    # name matches exactly (0.3) but phone and dob both differ -> 0.3, below the 0.5 review floor
    assert score < FUZZY_REVIEW_THRESHOLD


def test_pair_score_completely_different_people_scores_below_review_band():
    a = rec("nhif", "N1", "Grace Wanjiru Njeri", "1990-05-14", "0722100001")
    b = rec("facility_c", "C2", "James Otieno", "1975-03-02", "0700000000")
    _, score = pair_score(a, b)
    # negligible incidental name-character overlap, not a real match signal
    assert score < FUZZY_REVIEW_THRESHOLD


def test_union_find_merges_transitively():
    uf = UnionFind(["a", "b", "c", "d"])
    uf.union("a", "b")
    uf.union("b", "c")
    assert uf.find("a") == uf.find("c")
    assert uf.find("a") != uf.find("d")


def make_cluster(person_id, *members):
    return {"person_id": person_id, "members": [{"source": s, "key": k} for s, k in members]}


def test_apply_review_decisions_approve_merges_clusters():
    clusters = [make_cluster("p1", ("nhif", "N1")), make_cluster("p2", ("facility_c", "C1"))]
    links = [{"person_id_a": "p1", "person_id_b": "p2", "record_a": "nhif:N1",
              "record_b": "facility_c:C1", "method": "fuzzy", "score": 0.6}]
    decisions = {frozenset(("p1", "p2")): "approve"}

    new_clusters, remaining, reviewed, merge_history = apply_review_decisions(clusters, links, decisions)

    assert remaining == []
    assert reviewed == []
    assert len(new_clusters) == 1
    merged_keys = {(m["source"], m["key"]) for m in new_clusters[0]["members"]}
    assert merged_keys == {("nhif", "N1"), ("facility_c", "C1")}


def test_apply_review_decisions_reject_moves_link_to_reviewed_not_remaining():
    clusters = [make_cluster("p1", ("nhif", "N1")), make_cluster("p2", ("facility_c", "C1"))]
    links = [{"person_id_a": "p1", "person_id_b": "p2", "record_a": "nhif:N1",
              "record_b": "facility_c:C1", "method": "fuzzy", "score": 0.6}]
    decisions = {frozenset(("p1", "p2")): "reject"}

    new_clusters, remaining, reviewed, merge_history = apply_review_decisions(clusters, links, decisions)

    assert remaining == []
    assert len(reviewed) == 1
    assert reviewed[0]["review_decision"] == "reject"
    assert {c["person_id"] for c in new_clusters} == {"p1", "p2"}


def test_apply_review_decisions_no_decision_stays_pending():
    clusters = [make_cluster("p1", ("nhif", "N1")), make_cluster("p2", ("facility_c", "C1"))]
    links = [{"person_id_a": "p1", "person_id_b": "p2", "record_a": "nhif:N1",
              "record_b": "facility_c:C1", "method": "fuzzy", "score": 0.6}]

    new_clusters, remaining, reviewed, merge_history = apply_review_decisions(clusters, links, {})

    assert remaining == links
    assert reviewed == []
    assert len(new_clusters) == 2


def test_apply_review_decisions_finds_decision_saved_under_intermediate_canonical_id():
    # A-B merges into M, M-D merges into N before A-C is processed; a reject
    # saved against M-C must still apply when A-C is replayed as N-C.
    clusters = [
        make_cluster("A", ("s1", "a")),
        make_cluster("B", ("s2", "b")),
        make_cluster("C", ("s3", "c")),
        make_cluster("D", ("s4", "d")),
    ]
    links = [
        {"person_id_a": "A", "person_id_b": "B", "record_a": "s1:a", "record_b": "s2:b", "method": "fuzzy", "score": 0.6},
        {"person_id_a": "A", "person_id_b": "D", "record_a": "s1:a", "record_b": "s4:d", "method": "fuzzy", "score": 0.6},
        {"person_id_a": "A", "person_id_b": "C", "record_a": "s1:a", "record_b": "s3:c", "method": "fuzzy", "score": 0.6},
    ]
    m_members = [{"source": "s1", "key": "a"}, {"source": "s2", "key": "b"}]
    m_seed = ",".join(sorted(f"{m['source']}:{m['key']}" for m in m_members))
    m_id = str(uuid.uuid5(PERSON_ID_NAMESPACE, m_seed))

    decisions = {
        frozenset(("A", "B")): "approve",
        frozenset((m_id, "D")): "approve",
        frozenset((m_id, "C")): "reject",
    }

    new_clusters, remaining, reviewed, merge_history = apply_review_decisions(clusters, links, decisions)

    assert remaining == []
    assert len(reviewed) == 1
    assert reviewed[0]["review_decision"] == "reject"
    assert reviewed[0]["record_a"] == "s1:a"
    assert reviewed[0]["record_b"] == "s3:c"
    assert {c["person_id"] for c in new_clusters} == {
        str(uuid.uuid5(PERSON_ID_NAMESPACE, ",".join(sorted(["s1:a", "s2:b", "s4:d"])))),
        "C",
    }


def test_apply_review_decisions_normalizes_stale_endpoints_after_later_merge():
    clusters = [
        make_cluster("A", ("s1", "a")),
        make_cluster("B", ("s2", "b")),
        make_cluster("C", ("s3", "c")),
    ]
    links = [
        {"person_id_a": "A", "person_id_b": "C", "record_a": "s1:a", "record_b": "s3:c", "method": "fuzzy", "score": 0.6},
        {"person_id_a": "A", "person_id_b": "B", "record_a": "s1:a", "record_b": "s2:b", "method": "fuzzy", "score": 0.6},
    ]
    decisions = {frozenset(("A", "B")): "approve"}

    new_clusters, remaining, reviewed, merge_history = apply_review_decisions(clusters, links, decisions)

    merged_id = str(uuid.uuid5(PERSON_ID_NAMESPACE, ",".join(sorted(["s1:a", "s2:b"]))))
    assert reviewed == []
    assert len(remaining) == 1
    assert remaining[0]["person_id_a"] == merged_id
    assert remaining[0]["person_id_b"] == "C"
    assert remaining[0]["record_a"] == "s1:a"
    assert remaining[0]["record_b"] == "s3:c"
    assert {c["person_id"] for c in new_clusters} == {merged_id, "C"}


def test_apply_review_decisions_drops_links_folded_into_same_cluster():
    clusters = [
        make_cluster("A", ("s1", "a")),
        make_cluster("B", ("s2", "b")),
        make_cluster("C", ("s3", "c")),
    ]
    links = [
        {"person_id_a": "B", "person_id_b": "C", "record_a": "s2:b", "record_b": "s3:c", "method": "fuzzy", "score": 0.6},
        {"person_id_a": "A", "person_id_b": "B", "record_a": "s1:a", "record_b": "s2:b", "method": "fuzzy", "score": 0.6},
        {"person_id_a": "A", "person_id_b": "C", "record_a": "s1:a", "record_b": "s3:c", "method": "fuzzy", "score": 0.6},
    ]
    decisions = {
        frozenset(("A", "B")): "approve",
        frozenset(("A", "C")): "approve",
    }

    new_clusters, remaining, reviewed, merge_history = apply_review_decisions(clusters, links, decisions)

    assert remaining == []
    assert reviewed == []
    assert len(new_clusters) == 1


def test_apply_review_decisions_applies_approval_saved_for_later_canonical_id():
    # A-C is visited before A-B creates M; an approval saved as M-C must apply
    # once M exists, not remain pending forever.
    clusters = [
        make_cluster("A", ("s1", "a")),
        make_cluster("B", ("s2", "b")),
        make_cluster("C", ("s3", "c")),
    ]
    links = [
        {"person_id_a": "A", "person_id_b": "C", "record_a": "s1:a", "record_b": "s3:c", "method": "fuzzy", "score": 0.6},
        {"person_id_a": "A", "person_id_b": "B", "record_a": "s1:a", "record_b": "s2:b", "method": "fuzzy", "score": 0.6},
    ]
    m_id = str(uuid.uuid5(PERSON_ID_NAMESPACE, ",".join(sorted(["s1:a", "s2:b"]))))
    decisions = {
        frozenset(("A", "B")): "approve",
        frozenset((m_id, "C")): "approve",
    }

    new_clusters, remaining, reviewed, merge_history = apply_review_decisions(clusters, links, decisions)

    assert remaining == []
    assert reviewed == []
    assert len(new_clusters) == 1
    assert {c["person_id"] for c in new_clusters} == {
        str(uuid.uuid5(PERSON_ID_NAMESPACE, ",".join(sorted(["s1:a", "s2:b", "s3:c"])))),
    }


def test_apply_review_decisions_applies_rejection_saved_for_later_canonical_id():
    clusters = [
        make_cluster("A", ("s1", "a")),
        make_cluster("B", ("s2", "b")),
        make_cluster("C", ("s3", "c")),
    ]
    links = [
        {"person_id_a": "A", "person_id_b": "C", "record_a": "s1:a", "record_b": "s3:c", "method": "fuzzy", "score": 0.6},
        {"person_id_a": "A", "person_id_b": "B", "record_a": "s1:a", "record_b": "s2:b", "method": "fuzzy", "score": 0.6},
    ]
    m_id = str(uuid.uuid5(PERSON_ID_NAMESPACE, ",".join(sorted(["s1:a", "s2:b"]))))
    decisions = {
        frozenset(("A", "B")): "approve",
        frozenset((m_id, "C")): "reject",
    }

    new_clusters, remaining, reviewed, merge_history = apply_review_decisions(clusters, links, decisions)

    assert remaining == []
    assert len(reviewed) == 1
    assert reviewed[0]["review_decision"] == "reject"
    assert reviewed[0]["person_id_a"] == m_id
    assert reviewed[0]["person_id_b"] == "C"
    assert {c["person_id"] for c in new_clusters} == {m_id, "C"}
