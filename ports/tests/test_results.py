"""
Unit tests for ports.results: grid summaries and the area map data of the results and
comparison views.
"""

from functools import partial
from unittest import mock

from django.contrib.auth.models import Group
from django.contrib.auth.models import User
from django.contrib.gis.geos import GEOSGeometry
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from guardian.shortcuts import assign_perm

from ports.models import Area
from ports.models import Generator
from ports.models import Grid
from ports.models import Heating
from ports.models import Load
from ports.models import Project
from ports.models import Result
from ports.models import ResultData
from ports.models import Scenario
from ports.models import Storage
from ports.models import Timeseries
from ports.results import SingleGridSummary
from ports.results import area_components
from ports.results import area_generation
from ports.results import area_map_data
from ports.results import areas_feature_collection
from ports.results import grid_summary
from ports.results import merge_grid_summaries_and_add_percent

POLY = "SRID=4326;POLYGON((0 0, 1 0, 1 1, 0 1, 0 0))"


def create_result_scenario(user: User, project: Project, name="Scenario") -> dict:
    """Scenario with result data, all items managed by `user`:

    Area a1 ── Generator g1 (10 kW) ─ 6 kWh ─> el_child
            ├─ Generator g2 (5 kW)  ─ 3 kWh ─> el_root
            └─ Load l1 <─ 6 kWh ─ el_root
    Area a2 ── Heating h1 (8 kW) ─ 12 kWh ─> heat_root (no grid connection flow: stale)
            └─ Storage s1 ─ 1 kWh ─> el_root
    Area a3    no geometry
    el_child ─ 3 kWh ─> el_root (flow between grids of the same carrier)
    grid connection <-> el_root: from_gc [5, 0, 2], to_gc [0, 7, 0] -> gc_ts [5, -7, 2]
    """
    s = Scenario.objects.create(name=name, project=project, manager=user)

    def mk_area(area_name, geom: str | None = POLY):
        return Area.objects.create(
            scenario=s,
            name=area_name,
            manager=user,
            usage=Area.UsageChoices.OFFICE,
            geom=GEOSGeometry(geom) if geom else None,
        )

    d = {"scenario": s, "a1": mk_area("a1"), "a2": mk_area("a2"), "a3": mk_area("a3", None)}
    ts = Timeseries.objects.create(scenario=s, name="ts", timeseries=[1, 1, 1], spec_load=1)
    d["l1"] = Load.objects.create(scenario=s, name="l1", area=d["a1"], timeseries=ts, manager=user)
    d["g1"] = Generator.objects.create(
        scenario=s, name="g1", area=d["a1"], power_kw=10, manager=user
    )
    d["g2"] = Generator.objects.create(
        scenario=s, name="g2", area=d["a1"], power_kw=5, manager=user
    )
    d["h1"] = Heating.objects.create(scenario=s, name="h1", area=d["a2"], power_kw=8, manager=user)
    d["s1"] = Storage.objects.create(scenario=s, name="s1", area=d["a2"], manager=user)
    el, heat = Grid.CarrierChoices.ELECTRICITY, Grid.CarrierChoices.HEAT
    d["el_root"] = Grid.objects.create(scenario=s, name="el_root", carrier=el, manager=user)
    d["el_child"] = Grid.objects.create(
        scenario=s, name="el_child", carrier=el, connected_to=d["el_root"], manager=user
    )
    d["heat_root"] = Grid.objects.create(scenario=s, name="heat_root", carrier=heat, manager=user)
    d["el_root"].areas.set([d["a1"], d["a2"]])

    d["result"] = Result.objects.create(
        scenario=s, started_at=timezone.now(), finished_at=timezone.now()
    )

    def flow(from_item, to_item, value):
        ResultData.objects.create(
            result=d["result"],
            attribute="flow",
            from_node=from_item.internal_id if from_item else None,
            to_node=to_item.internal_id if to_item else None,
            value=value,
        )

    ResultData.objects.create(result=d["result"], attribute="timeindex", value=[0, 3600, 7200])
    flow(d["g1"], d["el_child"], [1, 2, 3])
    flow(d["g2"], d["el_root"], [1, 1, 1])
    flow(d["h1"], d["heat_root"], [4, 4, 4])
    flow(d["s1"], d["el_root"], [0, 1, 0])
    flow(d["el_child"], d["el_root"], [1, 1, 1])
    flow(d["el_root"], d["l1"], [2, 2, 2])
    flow(None, d["el_root"], [5, 0, 2])
    flow(d["el_root"], None, [0, 7, 0])
    return d


def summary(name="g", generation=0.0, is_root=False, gc_ts=None) -> SingleGridSummary:
    return SingleGridSummary(
        name=name,
        type="electricity",
        generation=generation,
        demand=0,
        peak_power=None,
        areas="",
        is_root=is_root,
        gc_ts=gc_ts,
    )


class ResultsTestBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("manager", password="pass")
        cls.project = Project.objects.create(name="Projekt", manager=cls.user)
        cls.d = create_result_scenario(cls.user, cls.project)
        cls.scenario = cls.d["scenario"]
        cls.result_data = cls.d["result"].resultdata_set.all()

    def same_type_ids(self, carrier):
        return self.scenario.grid_set.filter(carrier=carrier).values("internal_id")


class GridSummaryTest(ResultsTestBase):
    def test_root_grid(self):
        s = grid_summary(
            self.d["el_root"], self.result_data, self.same_type_ids(Grid.CarrierChoices.ELECTRICITY)
        )
        assert s is not None
        self.assertTrue(s.is_root)
        self.assertEqual(s.gc_ts, [5, -7, 2])
        # the largest absolute value, here a negative one (export)
        self.assertEqual(s.peak_power, 7)
        # g2 + s1, without the flow from el_child and the grid connection
        self.assertEqual(s.generation, 4)
        # l1, without the flow to the grid connection
        self.assertEqual(s.demand, 6)
        self.assertEqual(s.areas, "a1, a2")

    def test_child_grid(self):
        s = grid_summary(
            self.d["el_child"],
            self.result_data,
            self.same_type_ids(Grid.CarrierChoices.ELECTRICITY),
        )
        assert s is not None
        self.assertFalse(s.is_root)
        self.assertIsNone(s.gc_ts)
        self.assertIsNone(s.peak_power)
        self.assertEqual(s.generation, 6)
        # the flow into el_root is between grids of the same carrier
        self.assertEqual(s.demand, 0)

    def test_root_grid_without_grid_connection_flow_is_stale(self):
        s = grid_summary(
            self.d["heat_root"], self.result_data, self.same_type_ids(Grid.CarrierChoices.HEAT)
        )
        self.assertIsNone(s)

    def test_root_grid_without_export_uses_import_only(self):
        gas = Grid.objects.create(
            scenario=self.scenario, name="gas", carrier=Grid.CarrierChoices.GAS
        )
        ResultData.objects.create(
            result=self.d["result"], attribute="flow", to_node=gas.internal_id, value=[1, -3]
        )
        s = grid_summary(gas, self.result_data, self.same_type_ids(Grid.CarrierChoices.GAS))
        assert s is not None
        self.assertEqual(s.gc_ts, [1, -3])
        self.assertEqual(s.peak_power, 3)


class MergeGridSummariesTest(TestCase):
    def test_percent(self):
        grids = [summary("a", 30), summary("b", 10)]
        merged = merge_grid_summaries_and_add_percent(grids)
        self.assertEqual(merged.total_generation, 40)
        self.assertEqual([g.percent for g in grids], [75, 25])

    def test_zero_generation(self):
        grids = [summary("a", 0), summary("b", 0)]
        merge_grid_summaries_and_add_percent(grids)
        self.assertEqual([g.percent for g in grids], [0, 0])

    def test_peak_power_of_summed_root_timeseries(self):
        grids = [
            summary("a", is_root=True, gc_ts=[4, 0]),
            summary("b", is_root=True, gc_ts=[-4, 1]),
            # not a root: ignored
            summary("c", gc_ts=[100, 100]),
        ]
        # sum [0, 1], although the single peaks are 4
        self.assertEqual(merge_grid_summaries_and_add_percent(grids).total_peak_power, 1)

    def test_no_root_grids(self):
        merged = merge_grid_summaries_and_add_percent([summary("a", 5)])
        self.assertEqual(merged.total_peak_power, 0)


class AreaGenerationTest(ResultsTestBase):
    def test_generation_per_area_and_carrier(self):
        areas = [self.d["a1"], self.d["a2"]]
        a1, a2 = str(self.d["a1"].internal_id), str(self.d["a2"].internal_id)
        self.assertEqual(
            area_generation(self.scenario, areas),
            {
                # g1 + g2 on a1. The discharge of storage s1 on a2 is no generation
                "electricity_generation": {a1: 9},
                "heat_generation": {a2: 12},
            },
        )

    def test_only_given_areas(self):
        a2 = str(self.d["a2"].internal_id)
        metrics = area_generation(self.scenario, [self.d["a2"]])
        self.assertEqual(metrics, {"electricity_generation": {}, "heat_generation": {a2: 12}})

    def test_scenario_without_result(self):
        scenario = Scenario.objects.create(name="no result", project=self.project)
        self.assertEqual(
            area_generation(scenario, []),
            {"electricity_generation": {}, "heat_generation": {}},
        )


class AreaComponentsTest(ResultsTestBase):
    def test_components_grouped_by_verbose_name(self):
        a1, a2, a3 = (str(self.d[k].internal_id) for k in ("a1", "a2", "a3"))
        result = area_components([self.d["a1"], self.d["a2"], self.d["a3"]], self.user)
        self.assertEqual(
            result,
            {
                # ordered by id, loads are no components
                a1: {
                    "components": {
                        "Generator": [{"name": "g1", "power": 10}, {"name": "g2", "power": 5}]
                    }
                },
                # storage has no power and is skipped
                a2: {"components": {"Heizung": [{"name": "h1", "power": 8}]}},
                a3: {"components": {}},
            },
        )

    def test_number_of_queries_does_not_depend_on_number_of_areas(self):
        # warm up the content type and permission caches of guardian
        area_components([self.d["a1"]], self.user)
        with CaptureQueriesContext(connection) as one:
            area_components([self.d["a1"]], self.user)
        with CaptureQueriesContext(connection) as three:
            area_components([self.d["a1"], self.d["a2"], self.d["a3"]], self.user)
        self.assertEqual(len(one), len(three))

    def test_duplicate_internal_id_raises(self):
        other = create_result_scenario(self.user, self.project, name="Copy")
        duplicate = other["a1"]
        duplicate.internal_id = self.d["a1"].internal_id
        duplicate.save()
        with self.assertRaises(ValueError):
            area_components([self.d["a1"], duplicate], self.user)


class AreasFeatureCollectionTest(ResultsTestBase):
    def test_skips_areas_without_geometry(self):
        fc = areas_feature_collection([self.d["a1"], self.d["a3"]])
        self.assertEqual(fc["type"], "FeatureCollection")
        self.assertEqual([f["id"] for f in fc["features"]], [str(self.d["a1"].internal_id)])
        properties = fc["features"][0]["properties"]
        self.assertEqual(properties["name"], "a1")
        self.assertEqual(properties["usage"], Area.UsageChoices.OFFICE)

    def test_first_occurrence_of_internal_id_wins(self):
        other = create_result_scenario(self.user, self.project, name="Copy")
        duplicate = other["a1"]
        duplicate.internal_id = self.d["a1"].internal_id
        duplicate.name = "renamed"
        duplicate.save()
        fc = areas_feature_collection([self.d["a1"], duplicate])
        self.assertEqual([f["properties"]["name"] for f in fc["features"]], ["a1"])

    def test_extra_properties_called_once_with_unique_areas(self):
        a1 = str(self.d["a1"].internal_id)
        extra = mock.Mock(return_value={a1: {"extra": 1}})
        fc = areas_feature_collection(
            [self.d["a1"], self.d["a2"], self.d["a1"], self.d["a3"]], extra_properties=extra
        )
        extra.assert_called_once_with([self.d["a1"], self.d["a2"]])
        self.assertEqual([f["properties"].get("extra") for f in fc["features"]], [1, None])


class AreaMapDataTest(ResultsTestBase):
    def test_shape(self):
        other = create_result_scenario(self.user, self.project, name="Other")
        data = area_map_data(
            [self.scenario, other["scenario"]],
            colors={other["scenario"].internal_id: "#123456"},
            base=self.scenario,
            extra_properties=partial(area_components, user=self.user),
        )
        base, compared = data["scenarios"]
        self.assertEqual(base["id"], str(self.scenario.internal_id))
        self.assertTrue(base["is_base"])
        self.assertIsNone(base["color"])
        self.assertFalse(compared["is_base"])
        self.assertEqual(compared["color"], "#123456")
        self.assertEqual(
            sorted(base["areas"]), sorted(str(self.d[k].internal_id) for k in ("a1", "a2"))
        )
        self.assertEqual(base["metrics"]["heat_generation"], {str(self.d["a2"].internal_id): 12})
        # areas with a geometry of both scenarios
        self.assertEqual(len(data["features"]["features"]), 4)
        self.assertIn("components", data["features"]["features"][0]["properties"])

    def test_all_areas_components_only_with_details(self):
        """Like the editor: project members see all areas, components only of areas they
        manage or have the "details" permission for"""
        colleague = User.objects.create_user("colleague", password="pass")
        group, _ = Group.objects.get_or_create(name=self.project.group_name())
        group.user_set.add(colleague)
        assign_perm("details", group, self.project)
        assign_perm("details", group, self.d["a2"])
        data = area_map_data(
            [self.scenario], extra_properties=partial(area_components, user=colleague)
        )
        a1, a2 = (str(self.d[k].internal_id) for k in ("a1", "a2"))
        self.assertEqual(sorted(data["scenarios"][0]["areas"]), sorted([a1, a2]))
        features = {f["id"]: f["properties"] for f in data["features"]["features"]}
        self.assertNotIn("components", features[a1])
        self.assertEqual(features[a2]["components"], {"Heizung": [{"name": "h1", "power": 8}]})

    def test_components_of_managed_areas(self):
        colleague = User.objects.create_user("colleague", password="pass")
        Area.objects.filter(pk=self.d["a1"].pk).update(manager=colleague)
        a1, a2 = (str(self.d[k].internal_id) for k in ("a1", "a2"))
        result = area_components([self.d["a1"], self.d["a2"]], colleague)
        self.assertEqual(set(result), {a1})
