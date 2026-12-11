"""Result data generation shared in the result view as well as in the comparison view"""

import random
from dataclasses import dataclass

from django.db.models import QuerySet

from ports.models import Grid
from ports.models import ResultData
from ports.models import Scenario


@dataclass
class ScenarioSummary:
    """Summary of Scenario used for results page and comparison page."""

    scenario: Scenario
    co2_annual: float
    """Annual CO2 emissions for this scenario in t/a"""
    costs_energy_annual: float
    """Annual costs for energy for this scenario in €/a"""
    self_sufficiency: float
    """Percent of self_sufficiency for electricity as sum(min(demand(t), generation_or_storage(t)))/sum(demand)"""
    costs_invest: float
    """Costs for invest for this scenario in €"""


def scenario_summary(scenario: Scenario, result_data: QuerySet[ResultData]) -> ScenarioSummary:
    """Get a ScenarioSummary from a scenario and a QuerySet of ResultData"""
    # costs = result_data.objects.filter(attribute="costs")
    # flows = result_data.objects.filter(attribute="flow")

    # placeholder values
    return ScenarioSummary(
        scenario,
        co2_annual=random.uniform(50, 200),
        costs_energy_annual=random.uniform(20_000, 100_000),
        self_sufficiency=random.uniform(0, 100),
        costs_invest=random.uniform(10_000_000, 100_000_000),
    )


@dataclass
class SingleGridSummary:
    """Summary of a single grid
    Based on a Grid, QuerySet of ResultData, and the Grids of the same type
    """

    name: str
    type: str
    # sum of all generated flows/sources over all components and the whole duration
    generation: float
    # sum of all load flows/sinks over all components and the whole duration
    demand: float
    peak_power: float | None
    areas: str
    is_root: bool
    # Grid Connector Timeseries as (from_gc - to_gc)
    # positive if more power is imported than exported
    gc_ts: list[float] | None
    percent: float | None = None


@dataclass
class GridTypeSummary:
    """Summarizes a set of SingleGridSummaries"""

    grids: list[SingleGridSummary]
    total_generation: float
    """Sum of `SingleGridSummary.generation` over all grids, i.e. the total generated
    energy of this grid type over all components and the whole duration."""
    total_peak_power: float
    """Max absolute value of the summed grid connector timeseries (`gc_ts`) of all root grids,
    i.e. the peak import/export power of this grid type. 0 if there are no
    timeseries."""


def grid_summary(
    grid: Grid, result_data: QuerySet[ResultData], same_type_grid_ids
) -> SingleGridSummary | None:
    # find all sources for this grid type (electricity, oil, etc.)
    # sources are non grid nodes, e.g. converters like generator, solar, etc.
    # when the grid is_root there can be import/ export flows from/to the grid connection (node Null). filter(..node__isnull=False) keeps them out
    sources = result_data.filter(
        attribute="flow", to_node=grid.internal_id, from_node__isnull=False
    ).exclude(from_node__in=same_type_grid_ids)
    # all sinks which are not grids or grid connections
    sinks = result_data.filter(
        attribute="flow", from_node=grid.internal_id, to_node__isnull=False
    ).exclude(to_node__in=same_type_grid_ids)
    is_root = grid.connected_to is None
    gc_timeseries = None
    gc_peak_power = None
    if is_root:
        # grid as source / flow from grid connector to grid
        # NOTE: from_gc can be None if the result_data is stale, e.g. a root grid exists which did not previously exist.
        from_gc = result_data.filter(
            attribute="flow", from_node=None, to_node=grid.internal_id
        ).first()
        # stale/outdated result_data
        if from_gc is None:
            return None
        from_gc = from_gc.value

        # grid as sink / flow to grid connector from grid
        to_gc = result_data.filter(
            attribute="flow", from_node=grid.internal_id, to_node=None
        ).first()
        if to_gc is not None:
            to_gc = to_gc.value
            gc_timeseries = [a - b for a, b in zip(from_gc, to_gc, strict=True)]
        else:
            gc_timeseries = from_gc
        gc_peak_power = max(abs(x) for x in gc_timeseries)
    return SingleGridSummary(
        name=grid.name or "",
        type=grid.carrier,
        generation=round(sum([sum(s.value) for s in sources])),
        demand=round(sum([sum(s.value) for s in sinks])),
        peak_power=gc_peak_power,
        areas=", ".join([a.name for a in grid.areas.all()]),
        is_root=is_root,
        gc_ts=gc_timeseries,
    )


def merge_grid_summaries_and_add_percent(
    grids: list[SingleGridSummary],
) -> GridTypeSummary:
    """Generates GridTypeSummary and adds values to the SingleGridSummaries which depend on
    the summary
    """
    total_generation = sum([g.generation for g in grids])
    for v in grids:
        if total_generation > 0:
            v.percent = round(v.generation * 100 / total_generation)
        else:
            v.percent = 0
    # total peak flow: max of aggregated GC power
    gc_all_ts = [grid.gc_ts for grid in grids if grid.is_root]
    gc_sum_ts = map(sum, zip(*gc_all_ts, strict=True))
    try:
        total_peak_power = max(abs(x) for x in gc_sum_ts)
    except ValueError:
        # there may be no timeseries (no permission to view any)
        total_peak_power = 0
    return GridTypeSummary(
        grids=grids, total_generation=total_generation, total_peak_power=total_peak_power
    )
