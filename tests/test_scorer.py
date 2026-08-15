"""Churn scoring engine."""

import pytest

from conftest import NOW
from scorer import (
    MAX_DAYS_RECENCY,
    MAX_FEATURE_TYPES,
    MAX_TICKETS,
    WEIGHT_BREADTH,
    WEIGHT_RECENCY,
    WEIGHT_SUPPORT,
    WEIGHT_TREND,
    _risk_level,
    _score_breadth,
    _score_recency,
    _score_support,
    compute_score,
    get_at_risk_customers,
)


def test_weights_sum_to_one():
    """The composite is only a 0-100 score if the weights are a partition."""
    total = WEIGHT_RECENCY + WEIGHT_TREND + WEIGHT_BREADTH + WEIGHT_SUPPORT
    assert total == pytest.approx(1.0)


class TestRiskLevel:
    @pytest.mark.parametrize(
        "score,expected",
        [
            (0, "low"),
            (39.9, "low"),
            (40, "medium"),
            (69.9, "medium"),
            (70, "high"),
            (84.9, "high"),
            (85, "critical"),
            (100, "critical"),
        ],
    )
    def test_boundaries(self, score, expected):
        assert _risk_level(score) == expected


class TestSubScores:
    def test_recency_never_seen_is_worst_case(self):
        days, sub = _score_recency(None, NOW)
        assert days == MAX_DAYS_RECENCY
        assert sub == 100.0

    def test_recency_is_clamped_at_100(self):
        _, sub = _score_recency((NOW.replace(year=NOW.year - 2)).isoformat(), NOW)
        assert sub == 100.0

    def test_recency_today_is_zero_risk(self):
        _, sub = _score_recency(NOW.isoformat(), NOW)
        assert sub == 0.0

    def test_breadth_zero_features_is_max_risk(self):
        assert _score_breadth(0)[1] == 100.0

    def test_breadth_saturates_and_never_goes_negative(self):
        assert _score_breadth(MAX_FEATURE_TYPES)[1] == 0.0
        assert _score_breadth(MAX_FEATURE_TYPES * 3)[1] == 0.0

    def test_support_zero_tickets_is_zero_risk(self):
        assert _score_support(0)[1] == 0.0

    def test_support_is_clamped_at_100(self):
        assert _score_support(MAX_TICKETS)[1] == 100.0
        assert _score_support(MAX_TICKETS * 10)[1] == 100.0


class TestComputeScore:
    def test_unknown_customer_raises(self, seeded_db):
        with pytest.raises(ValueError, match="not found"):
            compute_score("ghost", db_path=seeded_db, reference_time=NOW)

    def test_healthy_account_scores_lower_than_lapsing(self, seeded_db):
        healthy = compute_score("healthy", db_path=seeded_db, reference_time=NOW)
        lapsing = compute_score("lapsing", db_path=seeded_db, reference_time=NOW)
        assert healthy["score"] < lapsing["score"]

    def test_score_stays_within_bounds(self, seeded_db):
        for customer in ("healthy", "lapsing", "silent"):
            score = compute_score(customer, db_path=seeded_db, reference_time=NOW)["score"]
            assert 0.0 <= score <= 100.0

    def test_breakdown_exposes_every_weighted_signal(self, seeded_db):
        result = compute_score("lapsing", db_path=seeded_db, reference_time=NOW)
        assert set(result["breakdown"]) == {
            "days_since_last_login",
            "login_frequency_trend",
            "feature_breadth",
            "support_tickets",
        }
        for signal in result["breakdown"].values():
            assert 0.0 <= signal["sub_score"] <= 100.0
            assert signal["description"]

    def test_composite_matches_the_weighted_sum_of_its_parts(self, seeded_db):
        """Guards against a sub-score being computed but dropped from the total."""
        result = compute_score("lapsing", db_path=seeded_db, reference_time=NOW)
        expected = sum(
            signal["sub_score"] * signal["weight"] for signal in result["breakdown"].values()
        )
        assert result["score"] == pytest.approx(expected, abs=0.01)

    def test_customer_with_no_login_is_scored_as_maximum_recency_risk(self, seeded_db):
        result = compute_score("silent", db_path=seeded_db, reference_time=NOW)
        assert result["breakdown"]["days_since_last_login"]["sub_score"] == 100.0

    def test_reference_time_makes_scoring_deterministic(self, seeded_db):
        first = compute_score("lapsing", db_path=seeded_db, reference_time=NOW)
        second = compute_score("lapsing", db_path=seeded_db, reference_time=NOW)
        assert first["score"] == second["score"]


class TestAtRiskSweep:
    def test_returns_only_customers_above_threshold(self, seeded_db):
        results = get_at_risk_customers(threshold=60.0, db_path=seeded_db, reference_time=NOW)
        assert all(r["score"] >= 60.0 for r in results)

    def test_results_are_sorted_by_descending_score(self, seeded_db):
        results = get_at_risk_customers(threshold=0.0, db_path=seeded_db, reference_time=NOW)
        assert [r["score"] for r in results] == sorted(
            (r["score"] for r in results), reverse=True
        )

    def test_threshold_of_zero_returns_every_scorable_customer(self, seeded_db):
        results = get_at_risk_customers(threshold=0.0, db_path=seeded_db, reference_time=NOW)
        assert {r["customer_id"] for r in results} == {"healthy", "lapsing", "silent"}

    def test_impossible_threshold_returns_nothing(self, seeded_db):
        assert get_at_risk_customers(threshold=101.0, db_path=seeded_db, reference_time=NOW) == []

    def test_sweep_agrees_with_individual_scoring(self, seeded_db):
        """The single-connection sweep must not drift from compute_score."""
        sweep = {
            r["customer_id"]: r["score"]
            for r in get_at_risk_customers(threshold=0.0, db_path=seeded_db, reference_time=NOW)
        }
        for customer_id, score in sweep.items():
            individual = compute_score(customer_id, db_path=seeded_db, reference_time=NOW)
            assert individual["score"] == score
