"""Result data generation shared in the result view as well as in the comparison view"""

import json
import random
from collections import defaultdict
from collections.abc import Callable
from collections.abc import Iterable
from dataclasses import dataclass

from django.contrib.auth.models import User
from django.core.exceptions import ObjectDoesNotExist
from django.db.models import QuerySet
from guardian.shortcuts import get_objects_for_user

from ports.models import Area
from ports.models import ElectricComponent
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


AREA_METRIC_CARRIERS: dict[str, Grid.CarrierChoices] = {
    "electricity_generation": Grid.CarrierChoices.ELECTRICITY,
    "heat_generation": Grid.CarrierChoices.HEAT,
}
"""Area metric name -> carrier of the grids the generated energy flows into"""


ExtraProperties = Callable[[list[Area]], dict[str, dict]]
"""Additional feature properties for a list of areas, as {area internal_id: properties}.
Called once for all areas, so implementations can query in bulk."""


def areas_feature_collection(
    areas: Iterable[Area], extra_properties: ExtraProperties | None = None
) -> dict:
    """GeoJSON FeatureCollection of areas with a geometry, for the read-only maps.

    Areas are identified by `internal_id`, which is stable across scenarios. When the same
    area occurs several times (e.g. areas of multiple scenarios), the first occurrence wins.
    `extra_properties` adds properties per area (e.g. its components).
    """
    unique: dict[str, Area] = {}
    for area in areas:
        if area.geom is not None:
            unique.setdefault(str(area.internal_id), area)
    extra = extra_properties(list(unique.values())) if extra_properties else {}
    features = {}
    for key, area in unique.items():
        features[key] = {
            "type": "Feature",
            "id": key,
            "geometry": json.loads(area.geom.json),
            "properties": {
                "internal_id": key,
                "name": area.name,
                "usage": area.usage,
                "usage_label": area.get_usage_display(),
                **extra.get(key, {}),
            },
        }
    return {"type": "FeatureCollection", "features": list(features.values())}


def area_generation(scenario: Scenario, areas: Iterable[Area]) -> dict[str, dict[str, float]]:
    """Generated energy per area in kWh, as {metric: {area internal_id: value}}.

    The generation of an area is the sum of all flows from its components (without storage)
    into the grids of the metric's carrier (see AREA_METRIC_CARRIERS), assuming hourly
    timesteps like `grid_summary`. Returns empty dicts per metric if the scenario has no result.
    """
    metrics: dict[str, dict[str, float]] = {metric: {} for metric in AREA_METRIC_CARRIERS}
    try:
        result = scenario.result
    except ObjectDoesNotExist:
        return metrics
    areas = list(areas)

    # component internal_id -> area internal_id, for all generating component types placed on
    # an area. Storage is excluded: its discharge was already counted when it was charged
    component_area = {}
    for relation in Area._meta.related_objects:
        if not issubclass(relation.related_model, ElectricComponent):
            continue
        fk_name = relation.field.name
        component_area.update(
            relation.related_model.objects.filter(**{f"{fk_name}__in": areas}).values_list(
                "internal_id", f"{fk_name}__internal_id"
            )
        )
    if not component_area:
        return metrics

    # Sum up all flows from components into a grid
    for metric, carrier in AREA_METRIC_CARRIERS.items():
        grid_ids = scenario.grid_set.filter(carrier=carrier).values("internal_id")
        # value is an iterable of values -> use sum(value)
        flows = result.resultdata_set.filter(
            attribute="flow", from_node__in=component_area.keys(), to_node__in=grid_ids
        ).values_list("from_node", "value")
        totals = defaultdict(float)
        for component_id, value in flows:
            totals[str(component_area[component_id])] += sum(value)
        metrics[metric] = {area_id: round(total) for area_id, total in totals.items()}
    return metrics


def areas_with_details(areas: list[Area], user: User) -> set[int]:
    """pks of the areas whose details (e.g. components) the user may see: managed areas and
    areas with the "details" permission. Like the editor (views.geometries), in two queries."""
    qs = Area.objects.filter(pk__in=[area.pk for area in areas])
    allowed = set(get_objects_for_user(user, "details", qs).values_list("pk", flat=True))
    return allowed | set(qs.filter(manager=user).values_list("pk", flat=True))


def area_components(areas: list[Area], user: User) -> dict[str, dict]:
    """Feature properties with the components of each area grouped by verbose type name,
    for `areas_feature_collection(extra_properties=partial(area_components, user=...))`.
    Areas without details permission (see areas_with_details) get no components.
    One query per component type."""
    key_by_pk = {area.pk: str(area.internal_id) for area in areas}
    # areas are identified by internal_id: duplicates would merge the components of different
    # areas, which points to a misconfiguration (e.g. areas of several scenarios)
    if len(set(key_by_pk.values())) != len(areas):
        raise ValueError("area_components: areas with duplicate internal_id")
    allowed = areas_with_details(areas, user)
    key_by_pk = {pk: key for pk, key in key_by_pk.items() if pk in allowed}
    components: dict[str, dict[str, list]] = {key: {} for key in key_by_pk.values()}
    for relation in Area._meta.related_objects:
        # e.g. Generator or Heatpump
        model = relation.related_model
        # only electric components: skips loads, grids (many-to-many) and storage (no power_kw)
        if not issubclass(model, ElectricComponent):
            continue
        # the component's foreign key to Area, currently "area" for all component types
        fk_name = relation.field.name
        # e.g. "Generator", "Wärmepumpe"
        verbose_name = str(model._meta.verbose_name)
        # all components of this type on one of the areas (by pk), only the needed fields
        rows = (
            model.objects.filter(**{f"{fk_name}__in": key_by_pk.keys()})
            .order_by("id")
            .values_list(f"{fk_name}_id", "name", "power_kw")
        )

        # group by area internal_id (rows contain the area pk) and verbose name:
        # components[area_internal_id]["Wärmepumpe"] =
        #     [{"name": "MyHeatpump", "power": 20}, {"name": "OtherHeatpump", ...}]
        for area_pk, name, power in rows:
            components[key_by_pk[area_pk]].setdefault(verbose_name, []).append(
                {"name": name, "power": power}
            )
    # wrap as feature properties:
    # {area_internal_id: {"components": {"Wärmepumpe": [...], ...}}}
    return {key: {"components": value} for key, value in components.items()}


def area_map_data(
    scenarios: Iterable[Scenario],
    *,
    colors: dict | None = None,
    base: Scenario | None = None,
    extra_properties: ExtraProperties | None = None,
) -> dict:
    """Data of the area map (`showAreaMap` in ports/static/ports/area_map.js), for one or more
    scenarios:

    {"features": GeoJSON FeatureCollection of the areas with a geometry of all scenarios,
     "scenarios": [{"id", "name", "color", "is_base", "areas": [area ids of this scenario],
                    "metrics": {metric: {area_id: kWh}}}]}

    colors: scenario internal_id -> color (None: the map colors by metric).
    """
    scenarios = list(scenarios)
    colors = colors or {}
    # all areas are shown, like in the editor. The views check the project permission,
    # details per area are restricted by extra_properties (e.g. area_components)
    areas = {
        scenario.internal_id: list(scenario.area_set.filter(geom__isnull=False))
        for scenario in scenarios
    }
    return {
        "features": areas_feature_collection(
            (area for scenario_areas in areas.values() for area in scenario_areas),
            extra_properties=extra_properties,
        ),
        "scenarios": [
            {
                "id": str(scenario.internal_id),
                "name": scenario.name,
                "color": colors.get(scenario.internal_id),
                "is_base": base is not None and scenario.internal_id == base.internal_id,
                "areas": [str(area.internal_id) for area in areas[scenario.internal_id]],
                "metrics": area_generation(scenario, areas[scenario.internal_id]),
            }
            for scenario in scenarios
        ],
    }
