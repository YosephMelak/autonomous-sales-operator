"""Goal tracking, campaign forecasting, outcome scoring, and owner-feedback learning."""

from __future__ import annotations

from pydantic import BaseModel

from operator_desk.memory.store import ScopedMemoryStore
from operator_desk.registries.models import OwnerRecord


class GoalStatusReport(BaseModel):
    metric: str
    actual: int
    target: int
    secondary_metric: str
    secondary_actual: int
    secondary_target: int
    elapsed_weeks: int
    horizon_weeks: int
    expected_pace: float
    actual_pace_ratio: float
    at_risk: bool
    summary: str


class ForecastRecord(BaseModel):
    forecast_id: str
    week: int
    expected_replies: int
    expected_calls: int
    expected_pilots: int
    strategy_note: str


class OutcomeScore(BaseModel):
    forecast_id: str
    week: int
    actual_replies: int
    actual_calls: int
    actual_pilots: int
    reply_error: int
    call_error: int
    adjustment_applied: str


def compute_goal_status(
    *,
    owner: OwnerRecord,
    qualified_calls_booked: int,
    signed_pilots: int,
    elapsed_weeks: int,
) -> GoalStatusReport:
    target = owner.goal.target
    horizon = owner.goal.horizon_weeks
    expected_pace = (target / horizon) * max(1, elapsed_weeks)
    pace_ratio = qualified_calls_booked / expected_pace if expected_pace > 0 else 1.0
    at_risk = pace_ratio < owner.goal.at_risk_pace_ratio and qualified_calls_booked < target

    status_tag = "GOAL AT RISK" if at_risk else "ON TRACK"
    summary = (
        f"[{status_tag}] {owner.goal.metric}: {qualified_calls_booked}/{target} "
        f"(week {elapsed_weeks}/{horizon}, expected pace {expected_pace:.1f}, ratio {pace_ratio:.2f}); "
        f"{owner.goal.secondary_metric}: {signed_pilots}/{owner.goal.secondary_target}."
    )
    return GoalStatusReport(
        metric=owner.goal.metric,
        actual=qualified_calls_booked,
        target=target,
        secondary_metric=owner.goal.secondary_metric,
        secondary_actual=signed_pilots,
        secondary_target=owner.goal.secondary_target,
        elapsed_weeks=elapsed_weeks,
        horizon_weeks=horizon,
        expected_pace=round(expected_pace, 2),
        actual_pace_ratio=round(pace_ratio, 3),
        at_risk=at_risk,
        summary=summary,
    )


def record_and_score_forecast(
    *,
    memory: ScopedMemoryStore,
    forecast: ForecastRecord,
    actual_replies: int,
    actual_calls: int,
    actual_pilots: int,
    virtual_now: str,
) -> OutcomeScore:
    reply_error = actual_replies - forecast.expected_replies
    call_error = actual_calls - forecast.expected_calls
    if call_error < 0:
        adjustment = (
            "Calls trailed forecast: tighten follow-up targeting to decision-makers "
            "and surface pilot/evidence proof earlier in thread."
        )
    elif reply_error < 0:
        adjustment = "Replies trailed forecast: ask narrower operational constraint questions in first mail."
    else:
        adjustment = "Forecast met or exceeded: maintain current cadence and evidence framing."

    score = OutcomeScore(
        forecast_id=forecast.forecast_id,
        week=forecast.week,
        actual_replies=actual_replies,
        actual_calls=actual_calls,
        actual_pilots=actual_pilots,
        reply_error=reply_error,
        call_error=call_error,
        adjustment_applied=adjustment,
    )
    memory.append_entry(
        scope="system_work",
        subject_id="forecasts",
        key=f"week_{forecast.week}_forecast_score",
        value={"forecast": forecast.model_dump(), "outcome": score.model_dump()},
        source="lead-agent",
        created_at=virtual_now,
        replace_existing_key=True,
    )
    return score
