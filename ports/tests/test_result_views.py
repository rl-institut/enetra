"""
Tests for the results view (ports:ergebnisse) and the scenario comparison view
(ports:vergleich).
"""

import json
import re
from urllib.parse import parse_qs
from urllib.parse import urlparse

from django.contrib.auth.models import Group
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from guardian.shortcuts import assign_perm

from ports.models import Grid
from ports.models import Project
from ports.models import Scenario
from ports.results import ScenarioSummary
from ports.tests.test_results import create_result_scenario
from ports.views import COMPARISON_COLORS
from ports.views import ScenarioSummaryDisplay


def area_map_json(response) -> dict:
    """The area map data rendered by c-flaechen-uebersicht"""
    match = re.search(
        r'<script id="area-map-data" type="application/json">(.*?)</script>',
        response.content.decode(),
        re.S,
    )
    assert match, "area-map-data not rendered"
    return json.loads(match.group(1))


class ResultViewsTestBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = User.objects.create_user("member", password="pass")
        cls.outsider = User.objects.create_user("outsider", password="pass")
        cls.project = Project.objects.create(name="Projekt")
        group, _ = Group.objects.get_or_create(name=cls.project.group_name())
        group.user_set.add(cls.member)
        assign_perm("details", group, cls.project)


class ScenarioResultsViewTest(ResultViewsTestBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.d = create_result_scenario(cls.member, cls.project)
        cls.scenario = cls.d["scenario"]

    def url(self, scenario=None):
        return reverse("ports:ergebnisse", args=[(scenario or self.scenario).internal_id])

    def test_outsider_is_forbidden(self):
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(self.url()).status_code, 403)

    def test_scenario_without_result_is_not_found(self):
        scenario = Scenario.objects.create(name="no result", project=self.project)
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(self.url(scenario)).status_code, 404)

    def test_grid_type_summaries(self):
        self.client.force_login(self.member)
        response = self.client.get(self.url())
        self.assertEqual(response.status_code, 200)
        summaries = response.context["grid_type_summaries"]
        # the heat grid has stale result data (no grid connection flow) and is left out
        self.assertEqual(set(summaries), {Grid.CarrierChoices.ELECTRICITY})
        electricity = summaries[Grid.CarrierChoices.ELECTRICITY]
        self.assertEqual({g.name for g in electricity.grids}, {"el_root", "el_child"})
        self.assertEqual(electricity.total_generation, 10)
        self.assertEqual(electricity.total_peak_power, 7)
        self.assertEqual([g["name"] for g in response.context["root_grids"]], ["el_root"])

    def test_area_map_data(self):
        self.client.force_login(self.member)
        response = self.client.get(self.url())
        data = area_map_json(response)
        self.assertEqual(data, response.context["area_map_data"])
        self.assertEqual([s["id"] for s in data["scenarios"]], [str(self.scenario.internal_id)])
        features = {f["properties"]["name"]: f for f in data["features"]["features"]}
        self.assertEqual(set(features), {"a1", "a2"})
        self.assertEqual(
            features["a1"]["properties"]["components"]["Generator"][0], {"name": "g1", "power": 10}
        )
        # popup template for the area with components
        self.assertContains(response, f'data-feature-popup="{features["a1"]["id"]}"')

    def test_areas_without_details_have_no_components(self):
        colleague = User.objects.create_user("colleague", password="pass")
        group, _ = Group.objects.get_or_create(name=self.project.group_name())
        group.user_set.add(colleague)
        self.client.force_login(colleague)
        response = self.client.get(self.url())
        features = area_map_json(response)["features"]["features"]
        self.assertEqual({f["properties"]["name"] for f in features}, {"a1", "a2"})
        self.assertFalse(any("components" in f["properties"] for f in features))
        self.assertNotContains(response, "data-feature-popup=")


class ScenarioComparisonViewTest(ResultViewsTestBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.baseline = Scenario.objects.create(name="Ist-Zustand", project=cls.project)
        cls.tech = [
            Scenario.objects.create(name=f"Technologie {i}", project=cls.project) for i in range(5)
        ]
        cls.other_project = Project.objects.create(name="Anderes Projekt")
        cls.other_scenario = Scenario.objects.create(name="Fremd", project=cls.other_project)

    def url(self, project=None, **query):
        return reverse("ports:vergleich", args=[(project or self.project).internal_id], query=query)

    def get(self, project=None, **query):
        self.client.force_login(self.member)
        return self.client.get(self.url(project, **query))

    def compared(self, response) -> list[Scenario]:
        return [row.scenario for row in response.context["rows"]]

    def test_outsider_is_forbidden(self):
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(self.url()).status_code, 403)

    def test_outsider_is_forbidden_for_project_without_scenarios(self):
        empty = Project.objects.create(name="Leer")
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(self.url(empty)).status_code, 403)

    def test_defaults_are_made_explicit(self):
        response = self.get()
        self.assertEqual(response.status_code, 302)
        query = parse_qs(urlparse(response["Location"]).query)
        self.assertEqual(query["base"], [str(self.baseline.internal_id)])
        self.assertEqual(query["scenario"], [str(s.internal_id) for s in self.tech[:4]])

    def test_project_with_only_a_baseline_does_not_redirect_forever(self):
        project = Project.objects.create(name="Nur Basis")
        group, _ = Group.objects.get_or_create(name=project.group_name())
        group.user_set.add(self.member)
        assign_perm("details", group, project)
        Scenario.objects.create(name="Basis", project=project)
        self.client.force_login(self.member)
        response = self.client.get(self.url(project), follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.redirect_chain), 1)
        self.assertEqual(self.compared(response), [])

    def test_selected_scenarios(self):
        response = self.get(base=self.baseline.internal_id, scenario=[self.tech[4].internal_id])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["base"].scenario, self.baseline)
        self.assertEqual(self.compared(response), [self.tech[4]])

    def test_scenarios_of_other_projects_are_ignored(self):
        response = self.get(
            base=self.baseline.internal_id,
            scenario=[self.tech[0].internal_id, self.other_scenario.internal_id],
        )
        self.assertEqual(self.compared(response), [self.tech[0]])

    def test_base_of_other_project_is_not_found(self):
        response = self.get(base=self.other_scenario.internal_id)
        self.assertEqual(response.status_code, 404)

    def test_malformed_base_is_not_found(self):
        self.assertEqual(self.get(base="not-a-uuid").status_code, 404)

    def test_malformed_scenarios_are_ignored(self):
        response = self.get(
            base=self.baseline.internal_id, scenario=["not-a-uuid", self.tech[1].internal_id]
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.compared(response), [self.tech[1]])

    def test_empty_selection_with_base_stays_empty(self):
        # e.g. after removing the last compared scenario
        response = self.get(base=self.baseline.internal_id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.compared(response), [])

    def test_base_is_not_compared_against_itself(self):
        response = self.get(
            base=self.tech[0].internal_id,
            scenario=[self.tech[0].internal_id, self.tech[1].internal_id],
        )
        self.assertEqual(self.compared(response), [self.tech[1]])
        ids = [s["id"] for s in area_map_json(response)["scenarios"]]
        self.assertEqual(ids, [str(self.tech[0].internal_id), str(self.tech[1].internal_id)])

    def test_colors_are_stable_across_selections(self):
        def colors(*scenarios):
            response = self.get(
                base=self.baseline.internal_id, scenario=[s.internal_id for s in scenarios]
            )
            return {row.scenario: row.color for row in response.context["rows"]}

        self.assertEqual(colors(self.tech[2])[self.tech[2]], COMPARISON_COLORS[2])
        self.assertEqual(colors(*self.tech[:4])[self.tech[2]], COMPARISON_COLORS[2])

    def test_area_map_data(self):
        response = self.get(
            base=self.baseline.internal_id,
            scenario=[self.tech[0].internal_id, self.tech[3].internal_id],
        )
        data = area_map_json(response)
        self.assertEqual(
            [(s["id"], s["is_base"], s["color"]) for s in data["scenarios"]],
            [
                (str(self.baseline.internal_id), True, "#94A3B8"),
                (str(self.tech[0].internal_id), False, COMPARISON_COLORS[0]),
                (str(self.tech[3].internal_id), False, COMPARISON_COLORS[3]),
            ],
        )


class MarkBestValuesTest(TestCase):
    def display(self, co2, costs, self_sufficiency, invest) -> ScenarioSummaryDisplay:
        summary = ScenarioSummary(
            scenario=None,  # type: ignore[arg-type]
            co2_annual=co2,
            costs_energy_annual=costs,
            self_sufficiency=self_sufficiency,
            costs_invest=invest,
        )
        return ScenarioSummaryDisplay(scenario=None, summary=summary)  # type: ignore[arg-type]

    def test_lower_or_higher_is_better(self):
        a = self.display(co2=10, costs=200, self_sufficiency=50, invest=1000)
        b = self.display(co2=20, costs=100, self_sufficiency=80, invest=2000)
        ScenarioSummaryDisplay.mark_best_values([a, b])
        self.assertEqual(a.best, {"co2_annual", "costs_invest"})
        self.assertEqual(b.best, {"costs_energy_annual", "self_sufficiency"})

    def test_ties_mark_all(self):
        a = self.display(co2=10, costs=100, self_sufficiency=50, invest=1000)
        b = self.display(co2=10, costs=200, self_sufficiency=50, invest=2000)
        ScenarioSummaryDisplay.mark_best_values([a, b])
        self.assertIn("co2_annual", a.best)
        self.assertIn("co2_annual", b.best)
        self.assertIn("self_sufficiency", b.best)

    def test_missing_values_are_skipped(self):
        a = self.display(co2=None, costs=None, self_sufficiency=None, invest=None)
        b = self.display(co2=5, costs=None, self_sufficiency=None, invest=None)
        ScenarioSummaryDisplay.mark_best_values([a, b])
        self.assertEqual(a.best, set())
        self.assertEqual(b.best, {"co2_annual"})
