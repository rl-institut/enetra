import unittest

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from ports import create_placeholder_scenario
from ports import models
from ports import tasks


class TestTasks(TestCase):
    def test_empty_scenario(self):
        project = models.Project.objects.create(name="empty project")
        scenario = models.Scenario.objects.create(name="empty scenario", project=project)
        tasks.oemof_task(scenario_id=scenario.id)
        project.delete()

    def test_placeholder_scenario(self):
        # test the whole oemof chain for the basic placeholder scenario
        scenario = create_placeholder_scenario.create_scenario()
        # pre-task: result does not exist
        self.assertFalse(models.Result.objects.filter(scenario=scenario).exists())
        # run task
        tasks.oemof_task(scenario_id=scenario.id, days=1, ts=60)
        # post-task: result exists
        self.assertTrue(models.Result.objects.filter(scenario=scenario).exists())
        # result has data
        self.assertTrue(scenario.result.resultdata_set.count() > 0)
        # timeindex: 24 hours (inclusive at both ends)
        time = scenario.result.resultdata_set.get(attribute="timeindex").value
        self.assertEqual(len(time), 25)
        scenario.project.delete()

    def test_placeholder_scenario_finer_timestep_than_profiles(self):
        # hourly solar radiation in a 15 min simulation must not produce NaN flows
        scenario = create_placeholder_scenario.create_scenario()
        self.assertTrue(scenario.solar_set.filter(profile__timestep=60).exists())
        tasks.oemof_task(scenario_id=scenario.id, days=1, ts=15)
        time = scenario.result.resultdata_set.get(attribute="timeindex").value
        self.assertEqual(len(time), 97)
        scenario.project.delete()

    def test_db_to_energysystem(self):
        # test model creation for placeholder scenario
        scenario = create_placeholder_scenario.create_scenario()
        tasks.db_to_energysystem(scenario=scenario, started_at=timezone.now())
        scenario.project.delete()

    def test_store_results(self):
        # has already been part of oemof chain
        pass

    def test_placeholder_scenario_with_storage(self):
        # the storage content is stored per storage
        scenario = create_placeholder_scenario.create_scenario()
        storage = models.Storage.objects.create(
            scenario=scenario,
            name="battery",
            area=scenario.area_set.first(),
            carrier=models.Grid.CarrierChoices.ELECTRICITY,
            capacity_installed=10,
            efficiency_store=0.95,
            efficiency_load=0.95,
        )
        tasks.oemof_task(scenario_id=scenario.id, days=1, ts=60)
        content = scenario.result.resultdata_set.get(
            attribute="storage", from_node=storage.internal_id
        )
        self.assertEqual(len(content.value), 25)
        scenario.project.delete()


# Dispatch tests: one scenario per converter type with one area, a root grid per carrier the
# converter needs (each with a grid connection to buy energy) and a constant load on the
# converter's output carrier of half its power. The prices come from the scenario's EnergyCost.
# - "large" output price: producing with the converter is cheaper than buying the output
#   carrier from the grid, the converter covers the whole load = half of its power
# - "low" output price: buying from the grid is cheaper, the converter is not used

CARRIER_PRICE_FIELDS = {
    models.Grid.CarrierChoices.ELECTRICITY: "electricity_price",
    models.Grid.CarrierChoices.HEAT: "heat_price",
    models.Grid.CarrierChoices.DIESEL: "diesel_price",
    models.Grid.CarrierChoices.OIL: "oil_price",
    models.Grid.CarrierChoices.H2: "hydrogen_price",
}
INPUT_PRICE = 1.0
# far from the production costs INPUT_PRICE / efficiency, also with unit conversions
# (€/l, €/kg -> €/kWh)
LARGE_PRICE = 100.0
LOW_PRICE = 0.01
POWER_KW = 10.0
LOAD_KW = POWER_KW / 2

EL = models.Grid.CarrierChoices.ELECTRICITY
HEAT = models.Grid.CarrierChoices.HEAT

# converter type: model, extra fields, input carrier, output carrier (with the load),
# other output carriers (dumped via feed-in)
CONVERTERS = {
    "generator": (models.Generator, {"carrier": "diesel", "efficiency": 0.5}, "diesel", EL, []),
    "heating": (models.Heating, {"carrier": "oil", "efficiency": 0.5}, "oil", HEAT, []),
    "fuelcell": (models.FuelCell, {"efficiency": 0.5}, "h2", EL, []),
    "electrolyzer": (models.Electrolyzer, {"efficiency": 0.5}, EL, "h2", []),
    "heatpump": (models.Heatpump, {"efficiency": 3.0}, EL, HEAT, []),
    "chp": (
        models.CHP,
        {"carrier": "diesel", "efficiency": 0.5, "power_to_heat_ratio": 1.0},
        "diesel",
        EL,
        [HEAT],
    ),
}


def create_converter_scenario(converter: str, output_price: float, load_kw: float = LOAD_KW):
    """Scenario with one area for the converter type, see CONVERTERS.
    Returns (scenario, converter component, output grid)."""
    model, fields, carrier_in, carrier_out, other_outputs = CONVERTERS[converter]
    user, _ = User.objects.get_or_create(username="dispatch")
    project = models.Project.objects.create(name=f"Dispatch {converter}", manager=user)
    scenario = models.Scenario.objects.create(
        name=f"{converter} {output_price}", project=project, manager=user
    )
    cost, _ = models.EnergyCost.get_or_create_for_scenario(scenario)
    # all other carriers are cheap, so other outputs (CHP heat) do not pay for the converter
    for field in CARRIER_PRICE_FIELDS.values():
        setattr(cost, field, LOW_PRICE)
    setattr(cost, CARRIER_PRICE_FIELDS[carrier_in], INPUT_PRICE)
    setattr(cost, CARRIER_PRICE_FIELDS[carrier_out], output_price)
    cost.save()

    area = models.Area.objects.create(scenario=scenario, name=converter, manager=user)
    grids = {}
    for carrier in [carrier_in, carrier_out, *other_outputs]:
        grid = models.Grid.objects.create(
            scenario=scenario,
            name=f"{carrier} grid",
            carrier=carrier,
            # other outputs need a sink
            feed_in=carrier in other_outputs,
            manager=user,
        )
        grid.areas.add(area)
        grids[carrier] = grid
    timeseries = models.Timeseries.objects.create(
        scenario=scenario,
        name="constant",
        timeseries={"values": [1.0], "timestep_minutes": 60},
        spec_load=1,
        manager=user,
    )
    models.Load.objects.create(
        scenario=scenario,
        name="load",
        area=area,
        carrier=carrier_out,
        timeseries=timeseries,
        factor=load_kw,
        manager=user,
    )
    component = model.objects.create(
        scenario=scenario,
        name=converter,
        area=area,
        power_kw=POWER_KW,
        manager=user,
        **fields,
    )
    return scenario, component, grids[carrier_out]


class ConverterDispatchTest(TestCase):
    """Expected failures: db_to_energysystem does not use the EnergyCost prices yet, every
    grid connection costs 1 per kWh. So converters with efficiency < 1 are never used and
    the heat pump (COP 3) is always used, independent of the prices.
    The converters have no capacity yet: power_kw does not limit their output."""

    def output_flow(
        self, converter: str, output_price: float, load_kw: float = LOAD_KW
    ) -> list[float]:
        scenario, component, grid_out = create_converter_scenario(converter, output_price, load_kw)
        tasks.oemof_task(scenario_id=scenario.id, days=1, ts=60)
        self.assertTrue(
            models.Result.objects.filter(scenario=scenario).exists(), "simulation failed"
        )
        return scenario.result.resultdata_set.get(
            attribute="flow", from_node=component.internal_id, to_node=grid_out.internal_id
        ).value

    def assert_large_price(self, converter: str):
        """the converter covers the load: half of its power"""
        for value in self.output_flow(converter, LARGE_PRICE):
            self.assertAlmostEqual(value, LOAD_KW, places=3)

    def assert_power_limited(self, converter: str):
        """the load is twice the power: the converter runs at its power (output side), the
        grid covers the rest"""
        for value in self.output_flow(converter, LARGE_PRICE, load_kw=2 * POWER_KW):
            self.assertAlmostEqual(value, POWER_KW, places=3)

    def assert_low_price(self, converter: str):
        """the grid covers the load, the converter is not used"""
        for value in self.output_flow(converter, LOW_PRICE):
            self.assertAlmostEqual(value, 0, places=3)

    @unittest.expectedFailure  # prices of EnergyCost are not used yet
    def test_generator_large_price(self):
        self.assert_large_price("generator")

    def test_generator_low_price(self):
        self.assert_low_price("generator")

    @unittest.expectedFailure  # prices of EnergyCost are not used yet
    def test_heating_large_price(self):
        self.assert_large_price("heating")

    def test_heating_low_price(self):
        self.assert_low_price("heating")

    @unittest.expectedFailure  # prices of EnergyCost are not used yet
    def test_fuelcell_large_price(self):
        self.assert_large_price("fuelcell")

    def test_fuelcell_low_price(self):
        self.assert_low_price("fuelcell")

    @unittest.expectedFailure  # prices of EnergyCost are not used yet
    def test_electrolyzer_large_price(self):
        self.assert_large_price("electrolyzer")

    def test_electrolyzer_low_price(self):
        self.assert_low_price("electrolyzer")

    def test_heatpump_large_price(self):
        self.assert_large_price("heatpump")

    @unittest.expectedFailure  # prices of EnergyCost are not used yet
    def test_heatpump_low_price(self):
        self.assert_low_price("heatpump")

    @unittest.expectedFailure  # prices of EnergyCost are not used yet
    def test_chp_large_price(self):
        self.assert_large_price("chp")

    def test_chp_low_price(self):
        self.assert_low_price("chp")

    @unittest.expectedFailure  # power_kw is not used as capacity yet
    def test_generator_power_limit(self):
        self.assert_power_limited("generator")

    @unittest.expectedFailure  # power_kw is not used as capacity yet
    def test_heating_power_limit(self):
        self.assert_power_limited("heating")

    @unittest.expectedFailure  # power_kw is not used as capacity yet
    def test_fuelcell_power_limit(self):
        self.assert_power_limited("fuelcell")

    @unittest.expectedFailure  # power_kw is not used as capacity yet
    def test_electrolyzer_power_limit(self):
        self.assert_power_limited("electrolyzer")

    @unittest.expectedFailure  # power_kw is not used as capacity yet
    def test_heatpump_power_limit(self):
        self.assert_power_limited("heatpump")

    @unittest.expectedFailure  # power_kw is not used as capacity yet
    def test_chp_power_limit(self):
        self.assert_power_limited("chp")
