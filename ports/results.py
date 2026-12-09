"""Result data generation shared in the result view as well as in the comparison view"""

from dataclasses import dataclass

from django.db.models import QuerySet

from ports.models import Grid
from ports.models import Result
from ports.models import ResultData


def summary(result: Result) -> dict[str, float]:
    pass


@dataclass
class SingleGridSummary:
    """Summary of a single grid
    Based on a Grid, QuerySet of ResultData, and the Grids of the same type
    """

    name: str
    type: str
    generation: float
    peak_power: float
    areas: list[str]
    is_root: bool
    gc_ts: list[float]
    percent: float | None = None


@dataclass
class GridTypeSummary:
    """Summarizes a set of SingleGridSummaries"""

    grids: list[SingleGridSummary]
    total_generation: float
    total_peak_power: float


def grid_summary(
    grid: Grid, result_data: QuerySet[ResultData], same_type_grid_ids
) -> SingleGridSummary:
    # find all sources for this grid type (electricity, oil, etc.)
    # sources are non grid nodes, e.g. converters like generator, solar, etc.
    sources = result_data.filter(attribute="flow", to_node=grid.internal_id).exclude(
        from_node__in=same_type_grid_ids
    )
    is_root = grid.connected_to is None
    gc_timeseries = None
    gc_peak_power = None
    if is_root:
        # grid as source / flow from grid connector
        from_gc = (
            result_data.filter(attribute="flow", from_node=None, to_node=grid.internal_id)
            .first()
            .value
        )

        # grid as sink / flow to grid connector
        to_gc = result_data.filter(
            attribute="flow", from_node=grid.internal_id, to_node=None
        ).first()
        if to_gc is not None:
            to_gc = to_gc.value
            gc_timeseries = [a - b for a, b in zip(to_gc, from_gc, strict=False)]
        else:
            gc_timeseries = from_gc
        gc_peak_power = max(gc_timeseries)
    return SingleGridSummary(
        name=grid.name,
        type=grid.carrier,
        generation=round(sum([sum(s.value) for s in sources])),
        peak_power=gc_peak_power,
        areas=", ".join([a.name for a in grid.areas.all()]),
        is_root=is_root,
        gc_ts=gc_timeseries,
    )


def merge_grid_summaries_and_add_percent(
    grids: list[SingleGridSummary],
) -> GridTypeSummary:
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
        total_peak_power = max(gc_sum_ts)
    except ValueError:
        # there may be no timeseries (no permission to view any)
        total_peak_power = 0
    return GridTypeSummary(
        grids=grids, total_generation=total_generation, total_peak_power=total_peak_power
    )
